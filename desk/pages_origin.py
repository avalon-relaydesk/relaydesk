"""Return authenticated private Pages replies to the originating desktop Codex thread.

The operator supplies native connector results over stdin, never copied page text.
No sign-in, remote write, thread creation, notification or background model call.
"""
import argparse
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import secrets
import socket
import sqlite3
import stat
import sys
import time
import uuid

from . import cloud_pages as proof, cloud_worker as worker, pages_bridge as bridge
from .cloud_actor import Mailbox, canonical_id, plain
from .pair_client import private_directory
from .secret_patterns import COMBINED_SECRET_RE


SCHEMA = """
CREATE TABLE IF NOT EXISTS pages_origin(
    label TEXT PRIMARY KEY, actor TEXT NOT NULL, task TEXT UNIQUE NOT NULL, host TEXT NOT NULL,
    session TEXT NOT NULL, journal TEXT NOT NULL, target TEXT NOT NULL, marker TEXT UNIQUE NOT NULL,
    recovered INTEGER NOT NULL, request TEXT NOT NULL, registered TEXT NOT NULL,
    nonce TEXT, start_offset INTEGER, opened TEXT, received TEXT
);
CREATE TABLE IF NOT EXISTS pages_origin_extra(
    task TEXT NOT NULL, seq INTEGER NOT NULL CHECK(seq >= 2), message TEXT NOT NULL,
    provider_author TEXT NOT NULL, conversation TEXT NOT NULL, created TEXT NOT NULL,
    reply_hash TEXT NOT NULL, body TEXT NOT NULL, delivered_at TEXT NOT NULL,
    nonce TEXT, start_offset INTEGER, opened TEXT, received TEXT,
    PRIMARY KEY(task,seq), UNIQUE(task,message)
);
CREATE TABLE IF NOT EXISTS pages_outgoing_view(
    task TEXT PRIMARY KEY, posts TEXT NOT NULL, checked TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS pages_contact(
    actor TEXT NOT NULL, page TEXT NOT NULL, conversation TEXT NOT NULL, name TEXT NOT NULL,
    PRIMARY KEY(actor,page,conversation)
);
CREATE TABLE IF NOT EXISTS pages_owner_post(
    task TEXT NOT NULL, ref TEXT PRIMARY KEY, text TEXT NOT NULL, wire TEXT NOT NULL,
    saved TEXT NOT NULL, attempted TEXT, posted TEXT, message TEXT, confirmed TEXT
);
CREATE TABLE IF NOT EXISTS pages_origin_route(
    task TEXT PRIMARY KEY, message TEXT NOT NULL, review TEXT NOT NULL,
    conversation TEXT NOT NULL, approved TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS pages_origin_review(
    task TEXT PRIMARY KEY, pending INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS pages_origin_once(task TEXT PRIMARY KEY);
"""


def desktop():
    """Only the active, existing desktop session in its own project may collect."""
    sid = canonical_id(os.environ.get("CODEX_THREAD_ID"))
    return desktop_binding(sid, Path.cwd())


def desktop_binding(sid, workspace):
    """Match the registered host and journal header. The owner UI never consumes a receipt."""
    canonical_id(sid)
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").resolve(strict=True)
    paths = list((home / "sessions").glob("*/*/*/rollout-*-" + sid + ".jsonl"))
    if len(paths) != 1:
        raise ValueError("无法唯一核实桌面原会话")
    path, = paths
    plain(path, stat.S_ISREG)
    with path.open("rb") as f:
        header = json.loads(f.readline(1024 * 1024))
    meta = header["payload"]
    if (header["type"] != "session_meta" or meta["id"] != sid
            or not os.path.isabs(meta["cwd"]) or not os.path.isdir(meta["cwd"])
            or (workspace is not None and not os.path.samefile(meta["cwd"], workspace))):
        raise ValueError("原会话工作区不符")
    device = [proof.ident(socket.gethostname()), str(home), str((workspace or Path(meta["cwd"])).resolve())]
    host = proof.digest(json.dumps(device, ensure_ascii=False))
    return host, sid, path


class Capture:
    """Adapter for direct, structured results from the three authenticated read tools."""
    def __init__(self, data):
        self.data = data

    def call(self, name, args):
        result = self.data[name]
        if not isinstance(result, dict) or "error" in result or result.get("isError"):
            raise ValueError("连接器读取失败")
        return result


def observe(data, target):
    api = Capture(data)
    bridge.owner_only(api, target)
    return bridge.snapshot(api, target)


def route(db, box, label, origin):
    host, sid, path = origin
    row = db.execute("SELECT * FROM pages_origin WHERE label=?", (label,)).fetchone()
    if row and (row["actor"], row["host"], row["session"], row["journal"]) != (
            box.actor, host, sid, proof.digest(str(path))):
        raise ValueError("禁止跨设备、邮箱或会话收件")
    return row


def question(row):
    return bridge.question_body(json.loads(row["request"]), row["marker"])


def start(db, box, label, origin, data, recover):
    target = [proof.ident(data[k]) for k in ("page", "block", "owner")]
    source = observe(data, target)
    host, sid, path = origin
    prompt = data["prompt"]
    if not isinstance(prompt, str) or label not in prompt or any(
            len(v) >= 8 and v in prompt for v in target + [sid]):
        raise ValueError("需给出带单号、无私人标识的任务")
    marker = data["marker"] if recover else secrets.token_hex(16)
    if not re.fullmatch("[a-f0-9]{32}", marker):
        raise ValueError("无效留言号")
    request = dict(v=1, actor=box.actor, task=str(uuid.uuid4()), thread=sid,
                   challenge=secrets.token_urlsafe(32), prompt=prompt, stage="direct",
                   expires_at=(datetime.now(timezone.utc) + timedelta(days=7)).isoformat())
    worker.validate_request(request, box.actor)
    body = bridge.question_body(request, marker)
    if recover:
        ref = checked_anchor(source, target, body, sid)
        if not ref or (ref["comment"], ref["anchor"]) != (data["comment"], data["anchor"]):
            raise ValueError("无法核实待补绑的原留言")
    elif len(source["threads"]) >= 100 or any(
            label in m.get("body", "") for t in source["threads"] for m in t["messages"]):
        raise ValueError("已出现相同单号或收件区已满")
    with db:
        db.execute("BEGIN IMMEDIATE")
        row = route(db, box, label, origin)
        if row:
            if (json.loads(row["target"]) != target or json.loads(row["request"])["prompt"] != prompt
                    or row["recovered"] != recover or (recover and row["marker"] != marker)):
                raise ValueError("单号已有其他绑定")
        else:
            db.execute("""INSERT INTO pages_origin(label,actor,task,host,session,journal,target,marker,
                       recovered,request,registered) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                       (label, box.actor, request["task"], host, sid, proof.digest(str(path)),
                        json.dumps(target), marker, int(recover), worker.encode(request), proof.stamp()))
    row = route(db, box, label, origin)
    request = json.loads(row["request"])
    worker.publish_once(box.requests / (row["task"] + ".json"), request)
    if box.request(row["task"]) != request:
        raise ValueError("交接请求已变化")
    out = bridge.reserve(db, box, request, target, marker=row["marker"])
    if out["marker"] != row["marker"]:
        raise ValueError("出站留言号不符")
    with db:
        first = db.execute("UPDATE pages_outbox SET attempted=1 WHERE actor=? AND task=? AND attempted=0",
                           (box.actor, row["task"])).rowcount
    if recover:
        return collect(db, box, row, data)
    if not first:
        return {"status": "check-existing"}
    return {"status": "post-once", "body": question(row)}


def checked_anchor(source, target, body, sid):
    ref = bridge.anchor(source, target, body)
    if ref:
        first, _ = proof.messages_for(source, ref)
        if (first.get("authorType"), first.get("agent_kind"), first.get("conversation_id")) != (
                "agent", "chatgpt", sid):
            raise ValueError("原留言并非这个 Codex 会话发出")
    return ref


def check_followup(ticket, origin, text, previous):
    """Only a literal UUID citing an earlier verified answer on this private ticket
    can be a cross-reference. Never relax the shared mailbox's disclosure rules.
    The private journal and matching transcript retain the exact original text.
    """
    if (len(text) > 4000 or COMBINED_SECRET_RE.search(text)
            or any(len(value) >= 8 and value in text for value in
                   [ticket[k] for k in ("page", "block", "comment", "owner", "anchor", "challenge", "thread", "task")]
                   + list(origin[:3]))):
        raise ValueError("补充回复包含私人标识或超过长度限制")
    checked = re.sub(r"\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b",
                     lambda m: "#" if m[0] in previous else m[0], text)
    proof.shareable(ticket, origin, checked)


def followups(db, task):
    return db.execute("SELECT * FROM pages_origin_extra WHERE task=? ORDER BY seq", (task,)).fetchall()


def routes(db, row, ticket, pin):
    """Additional peer sessions only for this desktop, actor and verified private page."""
    result = {pin["conversation"]: pin}
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='pages_origin_route'").fetchone():
        return result
    limited = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='pages_origin_once'").fetchone()
    scope = (" AND (r.task=? OR NOT EXISTS(SELECT 1 FROM pages_origin_once l WHERE l.task=r.task))"
             if limited else "")
    records = db.execute("""SELECT r.* FROM pages_origin_route r
        JOIN pages_origin o ON o.task=r.task JOIN pages_ticket t ON t.task=r.task AND t.actor=o.actor
        WHERE o.host=? AND o.session=? AND o.journal=? AND o.actor=? AND o.target=?
        AND t.mailbox=? AND t.page=? AND t.owner=? AND t.block=?
        AND t.message=r.message AND t.conversation=r.conversation""" + scope,
        (*[row[k] for k in ("host", "session", "journal", "actor", "target")],
         *[ticket[k] for k in ("mailbox", "page", "owner", "block")], *((row["task"],) if limited else ())))
    for route in records:
        result[route["conversation"]] = dict(pin) | dict(route)
    return result


def select_route(db, row, first, replies, ticket, pin, approval):
    known = routes(db, row, ticket, pin)
    peers = {}
    for m in replies:
        if (m.get("authorType") == "agent" and m.get("agent_kind") == pin["kind"]
                and proof.author(m) == ticket["owner"] and m.get("conversation_id")
                and m.get("conversation_id") != first.get("conversation_id")):
            peers.setdefault(m["conversation_id"], []).append(m)
    match = set(peers).intersection(known)
    if ticket["message"]:
        match = {ticket["conversation"]}
    fresh = []
    for remote in peers.keys() - known.keys():
        try:
            m = min(peers[remote], key=proof.created)
            origin, text = proof.reply_origin(first, m)
            proof.shareable(ticket, origin, text)
        except (proof.SourceError, proof.Pending):
            continue
        if text.startswith(row["label"] + "｜") and not COMBINED_SECRET_RE.search(text):
            fresh.append(m)
    if approval:
        if match or len(fresh) != 1 or proof.review_hash(ticket, fresh[0]) != approval:
            raise ValueError("未找到唯一、未经更改的待核认来源")
        m, = fresh
        remote = m["conversation_id"]
        if db.execute("""SELECT 1 FROM pages_source_pin WHERE page=? AND owner=? AND kind=?
                      AND conversation=? AND actor<>?""",
                      (ticket["page"], ticket["owner"], pin["kind"], remote, row["actor"])).fetchone() or db.execute(
                """SELECT 1 FROM pages_origin_route r JOIN pages_ticket t ON r.task=t.task
                WHERE t.page=? AND r.conversation=? AND t.actor<>?""",
                (ticket["page"], remote, row["actor"])).fetchone():
            raise ValueError("此来源已属于其他成员")
        db.execute("INSERT INTO pages_origin_route VALUES(?,?,?,?,?)",
                   (row["task"], m["id"], approval, remote, proof.stamp()))
        known[remote] = dict(pin, task=row["task"], message=m["id"], review=approval, conversation=remote)
        match, fresh = {remote}, []
    pending = len(fresh) if not match else int(len(match) > 1)
    db.execute("INSERT OR REPLACE INTO pages_origin_review VALUES(?,?)", (row["task"], pending))
    if len(match) != 1:
        raise proof.Pending("会话来源待核认" if pending else "等待已确认成员的回复")
    remote, = match
    if remote not in known:
        raise ValueError("原回信的来源绑定缺失")
    return known[remote]


def select_series(db, box, row, first, replies, ticket, pin, approval=None):
    """Validate the whole snapshot before extending the append-only inbox.
    The original answer keeps the existing single-use mailbox protocol.
    """
    if not pin or "page" not in pin.keys() or pin["page"] != ticket["page"]:
        raise ValueError("缺少已确认的个人来源")
    pin = select_route(db, row, first, replies, ticket, pin, approval)
    matches = [m for m in replies if m.get("authorType") == "agent" and proof.author(m) == ticket["owner"]
               and m.get("agent_kind") == pin["kind"] and m.get("conversation_id") == pin["conversation"]]
    if not matches:
        raise proof.Pending("等待已确认成员的回复")
    # Stable sort preserves the provider's order when timestamps are tied.
    matches.sort(key=proof.created)
    if pin["task"] == ticket["task"] and (pin["message"] != matches[0]["id"]
                                          or proof.review_hash(ticket, matches[0]) != pin["review"]):
        raise ValueError("首次核认的主回复与原帖不一致")
    prior = followups(db, row["task"])
    if len(matches) < 1 + len(prior):
        raise ValueError("已登记的补充回复缺失")
    seen = set()
    for seq, message in enumerate(matches, 1):
        try:
            origin, text = proof.reply_origin(first, message)
        except proof.Pending as exc:
            raise ValueError("回复来源或正文不完整") from exc
        if not text.startswith(row["label"] + "｜"):
            raise ValueError("回复单号不符")
        if seq == 1:
            primary = origin, text
            proof.shareable(ticket, origin, text)
        else:
            check_followup(ticket, origin, text, seen)
            if seq <= len(prior) + 1:
                saved = prior[seq - 2]
                if (saved["seq"] != seq or tuple(saved[k] for k in proof.ORIGIN) != origin
                        or saved["body"] != text):
                    raise ValueError("已登记的补充回复发生变化")
            else:
                if seq == len(prior) + 2 and proof.request_hash(box.request(row["task"])) != ticket["request_hash"]:
                    raise ValueError("任务已变更")
                db.execute("""INSERT INTO pages_origin_extra(task,seq,message,provider_author,
                           conversation,created,reply_hash,body,delivered_at) VALUES(?,?,?,?,?,?,?,?,?)""",
                           (row["task"], seq, *origin, text, proof.stamp()))
        seen.add(origin[0])
    return primary


def record_outgoing(db, box, row, source, contact):
    """Project verified outbound posts only. Do not change delivery or read receipts."""
    with db:
        db.execute("BEGIN IMMEDIATE")
        ticket = proof.ticket(db, box, row["task"])
        first, replies = proof.bound_messages(source, ticket)
        pin = proof.source_pin(db, ticket)
        if not pin:
            return
        if contact:
            db.execute("INSERT OR REPLACE INTO pages_contact VALUES (?,?,?,?)",
                       (box.actor, ticket["page"], pin["conversation"], contact))
        known = routes(db, row, ticket, pin)
        peer = ticket["conversation"] or pin["conversation"]
        # Match only an exact, unique echo of an owner-submitted note. An agent
        # acknowledging a reference must be the registered recipient on this ticket.
        for note in db.execute("SELECT * FROM pages_owner_post WHERE task=? AND attempted IS NOT NULL",
                               (row["task"],)).fetchall():
            hits = [m for m in replies if proof.visible(m) and proof.author(m) == ticket["owner"]
                    and m.get("body") == note["wire"] and m.get("conversation_id") not in known
                    and m.get("agent_kind") != pin["kind"]
                    and proof.created(m) > proof.created(first)]
            if len(hits) != 1 or (note["message"] and hits[0]["id"] != note["message"]):
                continue
            sent = hits[0]
            expected = row["label"] + "｜已收到指引 " + note["ref"][:12]
            acknowledged = next((m["createdAt"] for m in replies
                                 if m.get("authorType") == "agent" and proof.author(m) == ticket["owner"]
                                 and m.get("agent_kind") == pin["kind"]
                                 and m.get("conversation_id") == peer and proof.visible(m)
                                 and proof.created(m) > proof.created(sent)
                                 and (m.get("body") or "").splitlines()[:1] == [expected]), None)
            db.execute("UPDATE pages_owner_post SET posted=?,message=?,confirmed=? WHERE ref=?",
                       (sent["createdAt"], sent["id"], acknowledged, note["ref"]))
        posts = [{"at": first["createdAt"], "text": json.loads(row["request"])["prompt"]}]
        for m in replies:
            if (proof.visible(m) and m.get("authorType") == "agent" and m.get("agent_kind") == "chatgpt"
                    and m.get("conversation_id") == row["session"] and proof.author(m) == ticket["owner"]
                    and isinstance(m.get("body"), str) and m["body"].strip()
                    and proof.created(m) > proof.created(first)):
                posts.append({"at": m["createdAt"], "text": m["body"]})
        db.execute("INSERT OR REPLACE INTO pages_outgoing_view VALUES (?,?,?)",
                   (row["task"], json.dumps(posts, ensure_ascii=False), proof.stamp()))


def collect(db, box, row, data, *, contact=None, api=None):
    target, task = json.loads(row["target"]), row["task"]
    if api is None:
        source = observe(data, target)
    else:
        bridge.owner_only(api, target)
        source = bridge.snapshot(api, target)
    ref = checked_anchor(source, target, question(row), row["session"])
    ticket = db.execute("SELECT * FROM pages_ticket WHERE task=? AND actor=?", (task, box.actor)).fetchone()
    if not ref:
        if ticket:
            raise ValueError("原留言已变化或消失")
        return {"status": "awaiting-publication-confirmation"}
    if not ticket:
        if api is not None:
            raise ValueError("仅原会话能登记新交接")
        if box.request(task) != json.loads(row["request"]):
            raise ValueError("交接请求已变化")
        proof.bind(db, box, task, ref, source)
    ticket = proof.ticket(db, box, task)
    proof.bound_messages(source, ticket)
    if (ref["comment"], ref["anchor"]) != (ticket["comment"], ticket["anchor"]):
        raise ValueError("原评论绑定不符")
    pin = proof.source_pin(db, ticket)
    if not pin:
        if not data.get("message"):
            return {"status": "source-review-required"}
        result = proof.review_source(db, box, task, source, data["message"], data.get("confirmed_review"))
        if result["status"] == "candidate":
            return result

    # The original CLI alone can explicitly authorize a changed session, after
    # independent corroboration. Workbench checks cannot enroll a contact.
    if pin and data.get("review_peer") and api is None:
        return proof.review_source(db, box, task, source, data["review_peer"])

    def select(first, replies, ticket, pin):
        once = data.get("approve_once") if api is None else None
        approval = (once or data.get("approve_peer")) if api is None else None
        answer = select_series(db, box, row, first, replies, ticket, pin, approval)
        if once:
            db.execute("INSERT INTO pages_origin_once VALUES(?)", (row["task"],))
        return answer

    outcome = proof.deliver(db, box, task, source, select=select)
    record_outgoing(db, box, row, source, contact)
    row = db.execute("SELECT * FROM pages_origin WHERE task=?", (task,)).fetchone()
    return status(db, box, row) | {"mailbox": outcome["status"]}


def current(db, row):
    if row["received"]:
        return db.execute("""SELECT * FROM pages_origin_extra WHERE task=? AND received IS NULL
                          ORDER BY seq LIMIT 1""", (row["task"],)).fetchone()
    return row


def status(db, box, row):
    ticket = db.execute("SELECT bound_at,created,delivered_at,reply_hash FROM pages_ticket WHERE actor=? AND task=?",
                        (box.actor, row["task"])).fetchone()
    state = "awaiting-publication-confirmation"
    if ticket:
        state = "bound"
        if ticket["delivered_at"]:
            state = "mailbox-received"
        if row["opened"]:
            state = "awaiting-transcript"
        if row["received"]:
            state = "origin-received"
    result = {"status": state, "key": row["label"], "recovered": bool(row["recovered"]),
              "registered": row["registered"], **(dict(ticket) if ticket else {}),
              "opened": row["opened"], "received": row["received"]}
    if ticket and ticket["delivered_at"]:
        extra = followups(db, row["task"])
        pending = current(db, row)
        result.update(total=1 + len(extra), confirmed=int(bool(row["received"])) +
                      sum(bool(r["received"]) for r in extra))
        if row["received"] and extra:
            focus = pending or extra[-1]
            for k in ("opened", "received", "created", "delivered_at", "reply_hash"):
                result[k] = focus[k]
            if pending:
                result["status"] = "awaiting-transcript" if pending["opened"] else "mailbox-received"
    return result


def envelope(db, box, row, item):
    ticket = proof.ticket(db, box, row["task"])
    request = json.loads(row["request"])
    if (not ticket["delivered_at"] or ticket["thread"] != row["session"]
            or proof.request_hash(request) != ticket["request_hash"]):
        raise ValueError("交接单未收到可核验正文")
    answer = worker.load_message(box.replies / (row["task"] + ".json"))
    # Expiry limits new submissions, not reading an answer already accepted on time.
    text = worker.validate_reply(answer, request, now=datetime.fromisoformat(row["registered"]).timestamp())
    if proof.digest(text) != ticket["reply_hash"]:
        raise ValueError("正文与原始回信摘要不符")
    if "seq" in item.keys():
        origin = tuple(item[k] for k in proof.ORIGIN)
        text = item["body"]
        previous = {ticket["message"]} | {r["message"] for r in followups(db, row["task"])
                                         if r["seq"] < item["seq"] and r["received"]}
        if (item["provider_author"] != ticket["provider_author"] or item["conversation"] != ticket["conversation"]
                or len(previous) + 1 != item["seq"] or proof.digest(text) != item["reply_hash"]
                or not text.startswith(row["label"] + "｜")):
            raise ValueError("补充回信与主回复或摘要不符")
        check_followup(ticket, origin, text, previous)
    return {"type": "relaydesk.pages.reply", "key": row["label"], "receipt": item["nonce"],
            "sha256": proof.digest(text), "body": text}


def evidence(path, row, expected):
    """Read only records appended after this pull. A notice or a quoted prompt is not proof."""
    with path.open("rb") as f:
        f.seek(row["start_offset"])
        for line in f:
            if row["nonce"].encode("ascii") not in line or not line.endswith(b"\n"):
                continue
            record = json.loads(line)
            payload = record.get("payload", {})
            if (record.get("type") != "response_item" or not payload.get("call_id")
                    or payload.get("type") not in ("custom_tool_call_output", "function_call_output")):
                continue
            out = payload.get("output")
            if isinstance(out, str):
                out = [{"type": "input_text", "text": out}]
            if not isinstance(out, list):
                continue
            for item in out:
                if not isinstance(item, dict) or item.get("type") not in ("input_text", "text"):
                    continue
                try:
                    value = json.loads(item["text"], object_pairs_hook=worker.strict_object)
                except (ValueError, TypeError, KeyError):
                    continue
                if value == expected:
                    seen = proof.created({"createdAt": record["timestamp"]})
                    if seen >= datetime.fromisoformat(row["opened"]):
                        return seen.astimezone(timezone.utc).isoformat()
    return None


def receive(db, box, label, origin, action):
    with db:
        db.execute("BEGIN IMMEDIATE")
        row = route(db, box, label, origin)
        if not row:
            raise ValueError("未找到已登记的原会话")
        item = current(db, row)
        if action == "status" or item is None:
            return status(db, box, row)
        if "seq" in item.keys():
            table, where, args = "pages_origin_extra", "task=? AND seq=?", (row["task"], item["seq"])
        else:
            table, where, args = "pages_origin", "label=?", (label,)
        if action == "read" and not item["nonce"]:
            db.execute(f"UPDATE {table} SET nonce=?,start_offset=?,opened=? WHERE {where}",
                       (secrets.token_hex(16), origin[2].stat().st_size, proof.stamp(), *args))
            row = route(db, box, label, origin)
            item = current(db, row)
        value = envelope(db, box, row, item)
        if action == "read":
            return value
        if not item["nonce"]:
            raise ValueError("请先在原会话读取正文")
        seen = evidence(origin[2], item, value)
        if seen:
            db.execute(f"UPDATE {table} SET received=? WHERE {where}", (seen, *args))
        return status(db, box, route(db, box, label, origin))


def _inbox_signal(root, channel="inbox"):
    """Windows auto-reset event in this logon session. No payload or authority."""
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateEventW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
    kernel.CreateEventW.restype = wintypes.HANDLE
    kernel.SetEvent.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    name = "Local\\Avalon." + channel + "." + proof.digest(os.path.normcase(str(root.resolve())))
    handle = kernel.CreateEventW(None, False, False, name)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    return kernel, handle


def notify_inbox(root, label=None):
    if os.name == "nt":
        for channel in (("inbox", "return." + proof.digest(label)) if label else ("inbox",)):
            try:
                kernel, handle = _inbox_signal(root, channel)
                try:
                    kernel.SetEvent(handle)
                finally:
                    kernel.CloseHandle(handle)
            except (ImportError, AttributeError, OSError):
                pass  # A missed hint must not invalidate a committed receipt.


def wait_return(root, actor, label, timeout=600):
    """Wait inside an active desktop tool call. No polling, prompt injection or model launch."""
    if os.name != "nt" or not 0 < timeout <= 600:
        raise ValueError("仅支持 Windows 活跃会话的限时等待")
    import _winapi
    bridge.require_experimental_bridge()
    desktop()
    kernel, handle = _inbox_signal(root, "return." + proof.digest(label))
    until = time.monotonic() + timeout
    try:
        while True:
            state = run(root, actor, label, "status", {})
            if state["status"] in ("mailbox-received", "awaiting-transcript"):
                return run(root, actor, label, "read", {})
            remaining = until - time.monotonic()
            if remaining <= 0 or _winapi.WaitForSingleObject(handle, int(remaining * 1000)) != 0:
                return {"status": "timeout", "key": label}
    finally:
        kernel.CloseHandle(handle)


def transfers(previous, current):
    """Only verified, newly journaled traffic. Never broadcast message text or IDs."""
    if previous is None:
        return
    for k, item in current.items():
        old = previous.get(k, {})
        for field, direction in (("outbound", "out"), ("owner_sent", "owner"), ("total", "in")):
            if item[field] > old.get(field, 0):
                yield k, direction


def watch_inbox(root, bus, stopping, active=None):
    """Block on local commits only. A wake hint must be corroborated by the ledger."""
    import _winapi
    import threading

    def snapshot():
        try:
            return {i["key"]: i for i in desktop_inbox(root)["items"]}
        except (ValueError, OSError, KeyError, TypeError, sqlite3.Error):
            return None

    kernel, handle = _inbox_signal(root)
    baseline = snapshot()
    if active and baseline is not None:
        active.observe(baseline)

    def listen():
        previous = baseline
        try:
            while not stopping.is_set():
                if _winapi.WaitForSingleObject(handle, _winapi.INFINITE) != 0 or stopping.is_set():
                    break
                current = snapshot()
                if current is None or current == previous:
                    continue
                if active:
                    active.observe(current)
                changes = list(transfers(previous, current))
                arrived = any(d == "in" and current[k]["total"] > current[k]["confirmed"] for k, d in changes)
                previous = current
                bus.publish("origin.arrived" if arrived else "origin.changed", {}, owner_only=True)
                for _, direction in changes:
                    bus.publish("origin.transfer", {"direction": direction}, owner_only=True)
        finally:
            kernel.CloseHandle(handle)
    thread = threading.Thread(target=listen, name="avalon-local-inbox", daemon=True)
    thread.start()
    return thread


def run(root, actor, label, action, data, *, contact=None):
    bridge.require_experimental_bridge()
    if contact is not None and (action != "collect" or not re.fullmatch(r"[\w .-]{1,32}", contact)
                                or not contact.strip()):
        raise ValueError("本机联系人备注仅适用于查收")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{2,79}", label):
        raise ValueError("无效交接单号")
    origin = desktop()
    private_directory(root)
    folder = root / "mailbox"
    if action in ("prepare", "recover"):
        worker.prepare_mailbox(folder, actor)
    box = Mailbox(folder, actor)
    with closing(proof.journal(root / "proof", box)) as db:
        bridge.setup(db)
        db.executescript(SCHEMA)
        if action in ("prepare", "recover"):
            result = start(db, box, label, origin, data, action == "recover")
        elif action == "collect":
            row = route(db, box, label, origin)
            if not row:
                raise ValueError("单号未登记")
            result = collect(db, box, row, data, contact=contact)
        else:
            result = receive(db, box, label, origin, action)
    if action in ("collect", "recover", "ack"):
        notify_inbox(root, label)
    return result


def desktop_inbox(root, key=None):
    """Read-only local owner view. Never collect, open a receipt or read Codex logs here."""
    path = root / "proof" / "pages.sqlite"
    if not path.exists():
        return {"items": []}
    for folder in (root, path.parent):
        plain(folder, stat.S_ISDIR)
    plain(path, stat.S_ISREG)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN")
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='pages_origin'").fetchone():
            return {"items": []}
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='pages_outgoing_view'").fetchone():
            return {"items": [], "needs_collect": True}
        items = []
        has_notes = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='pages_owner_post'").fetchone()
        has_review = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='pages_origin_review'").fetchone()
        sql = "SELECT * FROM pages_origin"
        rows = db.execute(sql if key is None else sql + " WHERE label=?", () if key is None else (key,))
        for row in rows:
            task = canonical_id(row["task"])
            ticket = db.execute("SELECT * FROM pages_ticket WHERE task=? AND actor=?", (task, row["actor"])).fetchone()
            request = json.loads(row["request"])
            if ticket and (ticket["thread"] != row["session"] or ticket["request_hash"] != proof.request_hash(request)
                           or ticket["mailbox"] != str((root / "mailbox").resolve())):
                raise ValueError("交接来源不符")
            pin = proof.source_pin(db, ticket) if ticket else None
            name = db.execute("SELECT name FROM pages_contact WHERE actor=? AND page=? AND conversation=?",
                              (row["actor"], pin["page"], pin["conversation"])).fetchone() if pin else None
            view = db.execute("SELECT * FROM pages_outgoing_view WHERE task=?", (task,)).fetchone()
            posts = json.loads(view["posts"]) if view else []
            if not posts:
                posts = [{"at": row["registered"], "text": request["prompt"]}]
            entries = []
            if ticket and ticket["delivered_at"]:
                if not pin or ticket["conversation"] not in routes(db, row, ticket, pin) or ticket["provider_author"] != pin["owner"]:
                    raise ValueError("回信来源不符")
                entries = [ticket, *followups(db, task)]
            events = [{"at": post["at"], "side": "out"} for post in posts]
            for seq, reply in enumerate(entries, 1):
                origin = row if seq == 1 else reply
                if seq > 1 and (reply["seq"] != seq or reply["conversation"] != ticket["conversation"]
                                or reply["provider_author"] != ticket["provider_author"]):
                    raise ValueError("补充回信来源不符")
                events.append({"at": reply["created"], "side": "in", "seq": seq, "local": reply["delivered_at"],
                               "opened": origin["opened"], "received": origin["received"]})
            def moment(event):
                return proof.created({"createdAt": event["at"]})
            notes = db.execute("SELECT * FROM pages_owner_post WHERE task=? ORDER BY saved", (task,)).fetchall() if has_notes else []
            for note in notes:
                events.append({"at": note["posted"] or note["saved"], "side": "owner", "posted": note["posted"],
                               "attempted": note["attempted"], "confirmed": note["confirmed"]})
            waiting = db.execute("SELECT pending FROM pages_origin_review WHERE task=?", (task,)).fetchone() if has_review else None
            item = {"key": row["label"], "contact": name[0] if name else "Dot",
                    "review": bool(waiting and waiting[0]), "outbound": len(posts) if view and ticket else 0,
                    "owner_sent": sum(bool(n["posted"]) for n in notes),
                    "last_sent": max([post["at"] for post in posts] + [n["posted"] for n in notes if n["posted"]],
                                     key=lambda at: proof.created({"createdAt": at})) if view and ticket else None,
                    "last_reply": entries[-1]["created"] if entries else None,
                    "owner_status": [(bool(n["attempted"]), bool(n["posted"]), bool(n["confirmed"])) for n in notes],
                    "at": max(events, key=moment)["at"], "checked": view["checked"] if view else None,
                    "bound": ticket["bound_at"] if ticket else None, "total": len(entries),
                    "confirmed": sum(bool(e.get("received")) for e in events)}
            if key is not None:
                def display(text):
                    for value in (row["marker"], row["host"], row["session"], row["task"], request["challenge"],
                                  *json.loads(row["target"]), *(ticket[k] for k in ("comment", "anchor") if ticket)):
                        if len(value) >= 8:
                            text = text.replace(value, "〔已隐藏〕")
                    return proof.PRIVATE_MATERIAL.sub("〔已隐藏〕", COMBINED_SECRET_RE.sub("〔已隐藏〕", text))
                for event, post in zip(events, posts):
                    event["text"] = display(post["text"])
                if entries:
                    mailbox = root / "mailbox"
                    plain(mailbox, stat.S_ISDIR)
                    plain(mailbox / "replies", stat.S_ISDIR)
                    raw = proof.read_json(mailbox / "replies" / (task + ".json"), proof.MAX_REPLY)
                    main = worker.validate_reply(raw, request, now=datetime.fromisoformat(row["registered"]).timestamp())
                    for event, reply in zip(events[len(posts):], entries):
                        text = main if reply is ticket else reply["body"]
                        if proof.digest(text) != reply["reply_hash"] or not text.startswith(key + "｜"):
                            raise ValueError("回信内容不符")
                        event["text"] = display(text)
                for event, note in zip(events[len(posts) + len(entries):], notes):
                    event["text"] = display(note["text"])
                item["events"] = sorted(events, key=moment)
            items.append(item)
        return {"items": sorted(items, key=lambda x: proof.created({"createdAt": x["at"]}), reverse=True)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--actor", required=True)
    parser.add_argument("--key", required=True)
    parser.add_argument("--contact", help="已核认来源的本机显示名，仅用于 collect")
    parser.add_argument("action", choices=["prepare", "recover", "collect", "status", "read", "ack", "wait"])
    parser.add_argument("--timeout", type=int, default=600, help="原会话等待正文的最长秒数（1–600）")
    args = parser.parse_args()
    try:
        data = {}
        if args.action in ("prepare", "recover", "collect"):
            raw = sys.stdin.buffer.read(8 * 1024 * 1024 + 1)
            if len(raw) > 8 * 1024 * 1024:
                raise ValueError("连接器数据过大")
            data = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=worker.strict_object)
        if args.action == "wait":
            result = wait_return(args.state, args.actor, args.key, args.timeout)
        else:
            result = run(args.state, args.actor, args.key, args.action, data, contact=args.contact)
        print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    except (ValueError, OSError, KeyError, TypeError, AttributeError, RecursionError, sqlite3.Error):
        parser.exit(2, "未通过原会话、来源或私有记录核验，请检查授权、绑定和结构化回执。请勿重发。\n")


if __name__ == "__main__":
    main()
