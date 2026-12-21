"""Owner-operated import of a trusted list_page_comments result. No network client or signature verification.

Pipe the connector's structured result directly to bind/deliver. A file supplied by a
Page collaborator is not an authenticated connector result. The local journal is private.
"""
import argparse
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import sys

from .cloud_actor import ExpiredRequest, Mailbox, MailboxError, MAX_REPLY, canonical_id, plain, read_json
from .cloud_host import check_paths
from .pair_client import private_directory
from .public_text import PRIVATE_MATERIAL


class SourceError(ValueError):
    pass


class Pending(Exception):
    """Observed comments do not yet establish authorship of one exact answer."""


def digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def stamp():
    return datetime.now(timezone.utc).isoformat()


def ident(value):
    if not isinstance(value, str) or not 0 < len(value) <= 512 or any(c.isspace() or ord(c) < 32 for c in value):
        raise SourceError("来源标识缺失或无效")
    return value


def created(message):
    try:
        value = datetime.fromisoformat(message["createdAt"].replace("Z", "+00:00"))
        if value.utcoffset() is None:
            raise ValueError
        return value
    except (KeyError, TypeError, ValueError, AttributeError):
        raise SourceError("来源记录没有带时区的创建时间") from None


def author(message):
    profile = message.get("author")
    return profile.get("id") if isinstance(profile, dict) else None


def visible(message):
    return message.get("deletedAt") is None and message.get("editedAt") is None


def comments(stream):
    def unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise SourceError("连接器结果包含重复字段")
        return result
    raw = stream.read(8 * 1024 * 1024 + 1)
    if len(raw) > 8 * 1024 * 1024:
        raise SourceError("评论结果过大，请通过连接器按块筛选")
    try:
        result = json.loads(raw.decode("utf-8"), object_pairs_hook=unique)
    except (ValueError, UnicodeError, RecursionError):
        raise SourceError("请直接提供 list_page_comments 的结构化 JSON 结果") from None
    if isinstance(result, dict) and result.get("isError") is True:
        raise SourceError("连接器未返回成功结果")
    if isinstance(result, dict) and "structuredContent" in result:
        result = result["structuredContent"]
    if not isinstance(result, dict) or "error" in result or result.get("truncated") is not False:
        raise SourceError("无法核对完整评论，请通过连接器按块获取无截断的结果")
    return result


def messages_for(source, ref):
    if (source.get("page_id") != ref["page"] or source.get("truncated") is not False
            or not isinstance(source.get("threads"), list)):
        raise SourceError("页面与绑定来源不符")
    selected = [t for t in source["threads"] if isinstance(t, dict) and t.get("id") == ref["comment"]]
    if len(selected) != 1:
        raise SourceError("绑定的评论线程缺失或重复")
    thread = selected[0]
    target = thread.get("target")
    if (not isinstance(target, dict) or target.get("kind") != "block" or target.get("blockId") != ref["block"]
            or thread.get("state") != "open" or thread.get("resolvedAt") is not None
            or thread.get("deletedAt") is not None or author(thread) != ref["owner"]):
        raise SourceError("评论已关闭、迁移或归属不符，请机主核对")
    messages = thread.get("messages")
    if not isinstance(messages, list) or not messages or not all(isinstance(m, dict) for m in messages):
        raise SourceError("该锚点缺少有效的消息列表")
    ids = [ident(m.get("id")) for m in messages]
    first = messages[0]
    if (len(ids) != len(set(ids)) or ids[0] != ref["anchor"] or author(first) != ref["owner"]
            or not visible(first) or not isinstance(first.get("body"), str) or not first["body"].strip()):
        raise SourceError("起始留言的作者、位置或消息状态已改变")
    created(first)
    return first, messages[1:]


def anchor_hash(message):
    # Include provenance and creation time, as well as the exact original invitation.
    fields = ["id", "authorType", "agent_kind", "conversation_id", "createdAt", "body"]
    return digest(json.dumps([message.get(f) for f in fields], ensure_ascii=False))


def reply_origin(first, reply):
    if not visible(reply):
        raise SourceError("候选回复已编辑或删除，需机主核对")
    if not isinstance(reply.get("conversation_id"), str) or not reply["conversation_id"].strip():
        raise Pending("尚未取得该成员的原生对话元数据")
    if created(reply) <= created(first):
        raise SourceError("候选回复的时间未晚于起始留言")
    if not isinstance(reply.get("body"), str) or not reply["body"].strip():
        raise Pending("该成员的回复正文为空")
    return (ident(reply["id"]), ident(author(reply)), ident(reply["conversation_id"]), reply["createdAt"],
            digest(reply["body"])), reply["body"]


def candidate(first, replies, row, pin):
    kind = pin["kind"] if pin else "dot"
    matching = [r for r in replies if r.get("authorType") == "agent" and r.get("agent_kind") == kind
                and author(r) == row["owner"] and (not pin or r.get("conversation_id") == pin["conversation"])]
    if pin and row["task"] == pin["task"]:
        matching = [r for r in matching if r.get("id") == pin["message"]]
        if matching and review_hash(row, matching[0]) != pin["review"]:
            raise SourceError("首次确认的原生消息发生变化，请核对机主来源")
    if not matching:
        raise Pending("等待已绑定的成员在这条评论中的原生回复")
    if len(matching) != 1:
        raise SourceError("该锚点有多条符合来源的回复，无法唯一交付")
    return reply_origin(first, matching[0])


SCHEMA = """
CREATE TABLE IF NOT EXISTS pages_ticket (
    actor TEXT NOT NULL, task TEXT NOT NULL, thread TEXT NOT NULL, challenge TEXT NOT NULL,
    request_hash TEXT NOT NULL, mailbox TEXT NOT NULL, page TEXT NOT NULL, comment TEXT NOT NULL,
    block TEXT NOT NULL, anchor TEXT NOT NULL, owner TEXT NOT NULL, anchor_hash TEXT NOT NULL,
    bound_at TEXT NOT NULL, message TEXT, provider_author TEXT, conversation TEXT, created TEXT,
    reply_hash TEXT, delivered_at TEXT, PRIMARY KEY(actor,task), UNIQUE(page,comment)
);
CREATE TABLE IF NOT EXISTS pages_source_pin(
    actor TEXT NOT NULL, page TEXT NOT NULL, block TEXT NOT NULL, owner TEXT NOT NULL, mailbox TEXT NOT NULL,
    kind TEXT NOT NULL, conversation TEXT NOT NULL, task TEXT NOT NULL, message TEXT NOT NULL, review TEXT NOT NULL,
    confirmed_at TEXT NOT NULL, PRIMARY KEY(actor,page), UNIQUE(page,owner,kind,conversation)
);
CREATE TABLE IF NOT EXISTS pages_observed_reply(
    actor TEXT NOT NULL, task TEXT NOT NULL, reference TEXT NOT NULL,
    text TEXT NOT NULL, at TEXT NOT NULL, PRIMARY KEY(actor,task,reference)
);
CREATE TABLE IF NOT EXISTS pages_observed_poll(
    actor TEXT NOT NULL, task TEXT NOT NULL, generation INTEGER NOT NULL, PRIMARY KEY(actor,task)
);
CREATE TABLE IF NOT EXISTS pages_reply_confirmation(
    actor TEXT NOT NULL, task TEXT NOT NULL, kind TEXT NOT NULL, conversation TEXT NOT NULL,
    message TEXT NOT NULL, review TEXT NOT NULL, confirmed_at TEXT NOT NULL, PRIMARY KEY(actor,task)
);
"""


def journal(directory, box, *, readonly=False):
    check_paths(box.root, directory)
    if readonly:
        plain(directory, stat.S_ISDIR)
    private_directory(directory)
    path = directory / "pages.sqlite"
    if readonly:
        plain(path, stat.S_ISREG)
        db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)
        db.row_factory = sqlite3.Row
        return db
    try:
        plain(path, stat.S_ISREG)
    except FileNotFoundError:
        pass
    fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    os.close(fd)
    db = sqlite3.connect(path, timeout=10)
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    return db


def request_hash(request):
    return digest(json.dumps(request, ensure_ascii=False, sort_keys=True, separators=(",", ":")))


def bind(db, box, task, ref, source):
    for value in ref.values():
        ident(value)
    first, _ = messages_for(source, ref)
    request = box.request(task)
    values = (box.actor, task, request["thread"], request["challenge"], request_hash(request), str(box.root.resolve()),
              ref["page"], ref["comment"], ref["block"], ref["anchor"], ref["owner"], anchor_hash(first))
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""INSERT OR IGNORE INTO pages_ticket(actor,task,thread,challenge,request_hash,mailbox,page,comment,
                      block,anchor,owner,anchor_hash,bound_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""", (*values, stamp()))
        row = db.execute("""SELECT actor,task,thread,challenge,request_hash,mailbox,page,comment,block,anchor,owner,
                          anchor_hash FROM pages_ticket WHERE actor=? AND task=?""", values[:2]).fetchone()
        if row is None or tuple(row) != values:
            raise SourceError("这项任务或原评论已绑定其他来源")
    return {"status": "bound"}


ORIGIN = ("message", "provider_author", "conversation", "created", "reply_hash")


def ticket(db, box, task):
    row = db.execute("SELECT * FROM pages_ticket WHERE actor=? AND task=?", (box.actor, task)).fetchone()
    if not row or row["mailbox"] != str(box.root.resolve()):
        raise SourceError("任务没有绑定到这个邮箱与机主日志")
    return row


def bound_messages(source, row):
    first, replies = messages_for(source, row)
    if anchor_hash(first) != row["anchor_hash"]:
        raise SourceError("锚点原文或原生元数据已变化")
    return first, replies


def review_hash(row, reply):
    return digest(json.dumps([row[k] for k in ("actor", "task", "page", "block", "comment", "owner", "anchor_hash")]
                             + [author(reply), anchor_hash(reply)], ensure_ascii=False))


def source_pin(db, row):
    pin = db.execute("SELECT * FROM pages_source_pin WHERE actor=? AND page=?", (row["actor"], row["page"])).fetchone()
    if pin and any(pin[k] != row[k] for k in ("block", "mailbox", "owner")):
        raise SourceError("既有个人来源的区块、邮箱或所有者不符")
    return pin


def shareable(row, origin, text):
    private_ids = [row[k] for k in ("page", "comment", "block", "anchor", "owner")] + list(origin[:3])
    if (any(len(value) >= 8 and value in text for value in private_ids) or row["challenge"] in text
            or PRIVATE_MATERIAL.search(text) or len(text) > 4000):
        raise SourceError("回信包含私人标识或超过可共享长度，请核对来源")


def observed_replies(row, source):
    """Return shareable, unverified replies in this exact private task thread."""
    first, replies = bound_messages(source, row)
    observed = []
    for reply in replies:
        if reply.get("authorType") != "agent" or author(reply) != row["owner"]:
            continue
        try:
            kind = ident(reply.get("agent_kind"))
            origin, text = reply_origin(first, reply)
            if origin[2] == first.get("conversation_id") or kind == "dot":
                continue
            shareable(row, origin, text)
        except (Pending, SourceError):
            continue
        observed.append((digest(origin[0]), text, created(reply).astimezone(timezone.utc).isoformat()))
    return observed


def review_source(db, box, task, source, message, confirmed_review=None, *, one_reply=False):
    """Only the authenticated bridge's local operator command may establish this association."""
    ident(message)
    with db:
        db.execute("BEGIN" if confirmed_review is None else "BEGIN IMMEDIATE")
        row = ticket(db, box, task)
        first, replies = bound_messages(source, row)
        selected = next((r for r in replies if r.get("id") == message), None)
        if not selected or selected.get("authorType") != "agent" or author(selected) != row["owner"]:
            raise SourceError("这条回复缺少已绑定账户的原生 Agent 作者")
        kind = ident(selected.get("agent_kind"))
        try:
            origin, text = reply_origin(first, selected)
        except Pending as exc:
            raise SourceError(str(exc)) from None
        if (kind, origin[2]) == (first.get("agent_kind"), first.get("conversation_id")):
            raise SourceError("发出邀请的同一来源无法认领接收方身份")
        shareable(row, origin, text)
        review = review_hash(row, selected)
        preview = {"status": "candidate", "message": message, "created": origin[3], "review": review}
        if confirmed_review is None:
            return preview
        if confirmed_review != review:
            raise SourceError("机主核对值与此刻的完整原生回复不符")
        pin = source_pin(db, row)
        confirmation = db.execute("SELECT * FROM pages_reply_confirmation WHERE actor=? AND task=?",
                                  (box.actor, task)).fetchone()
        if confirmation:
            if (confirmation["message"], confirmation["review"]) != (message, review):
                raise SourceError("本题已核认另一条原生消息")
            if one_reply:
                return {"status": "already-confirmed-reply", "message": message}
        if pin:
            if (pin["task"], pin["message"], pin["review"]) != (task, message, review):
                raise SourceError("该页面已有已确认的成员来源，请保留原绑定")
            return {"status": "already-confirmed", "message": message}
        if request_hash(box.request(task)) != row["request_hash"]:
            raise SourceError("首次确认需要仍然有效的原任务和挑战")
        if row["message"] is not None and tuple(row[k] for k in ORIGIN) != origin:
            raise SourceError("本题已经登记另一条回执")
        if one_reply:
            if db.execute("""SELECT 1 FROM pages_source_pin WHERE page=? AND owner=? AND kind=?
                          AND conversation=? AND actor<>?""",
                          (row["page"], row["owner"], kind, origin[2], box.actor)).fetchone():
                raise SourceError("此原生来源已绑定到该页的其他成员")
            db.execute("INSERT INTO pages_reply_confirmation VALUES(?,?,?,?,?,?,?)",
                       (box.actor, task, kind, origin[2], message, review, stamp()))
            db.execute("DELETE FROM pages_observed_reply WHERE actor=? AND task=?", (box.actor, task))
            return {"status": "confirmed-reply", "message": message}
        if db.execute("""SELECT 1 FROM pages_ticket WHERE actor=? AND page=? AND task<>?
            AND message IS NOT NULL AND delivered_at IS NULL LIMIT 1""",
                      (box.actor, row["page"], task)).fetchone():
            raise SourceError("请先完成同页已登记的其他在途交付")
        try:
            db.execute("INSERT INTO pages_source_pin VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                       (box.actor, row["page"], row["block"], row["owner"], row["mailbox"], kind,
                        origin[2], task, message, review, stamp()))
            db.execute("""DELETE FROM pages_observed_reply WHERE actor=? AND task IN
                (SELECT task FROM pages_ticket WHERE actor=? AND page=?)""", (box.actor, box.actor, row["page"]))
        except sqlite3.IntegrityError:
            raise SourceError("这个原生来源已绑定到该页的其他成员") from None
        return {"status": "confirmed", "message": message}


def deliver(db, box, task, source, *, select=candidate):

    # Persist intent before the independent mailbox write. A stopped process can
    # recognize a previously published matching file even after the bridge withdrew its request.
    with db:
        db.execute("BEGIN IMMEDIATE")
        row = ticket(db, box, task)
        first, replies = bound_messages(source, row)
        pin = (db.execute("SELECT * FROM pages_reply_confirmation WHERE actor=? AND task=?", (box.actor, task)).fetchone()
               or source_pin(db, row))
        try:
            # The private desktop adapter also journals verified follow-ups in
            # this transaction. The general mailbox still requires one answer.
            origin, text = select(first, replies, row, pin)
        except Pending as pending:
            if row["message"] is not None:
                raise SourceError("已登记的回复来源与当前连接器结果不一致") from None
            return {"status": "pending", "reason": str(pending)}
        if not pin and db.execute("""SELECT 1 FROM pages_source_pin WHERE page=? AND owner=? AND kind='dot'
            AND conversation=? AND actor<>?""", (row["page"], row["owner"], origin[2], box.actor)).fetchone():
            raise SourceError("这份原生回复所属的个人来源已登记给该页其他成员")
        shareable(row, origin, text)
        if row["message"] is not None and tuple(row[k] for k in ORIGIN) != origin:
            raise SourceError("同一任务已登记另一条提供方回执")
        try:
            request = box.request(task)
        except (FileNotFoundError, ExpiredRequest):
            # Only absence or expiry can follow a successful prior submission. A different
            # active request or malformed mailbox must never be accepted as the old ticket.
            if row["message"] is None:
                raise
            request = None
        if request and request_hash(request) != row["request_hash"]:
            raise SourceError("邮箱任务或挑战已变化，请核对原绑定")
        expected = {"v": 1, "actor": box.actor, "thread": row["thread"], "task": task,
                    "challenge": row["challenge"], "text": text}
        try:
            prior = read_json(box.replies / (task + ".json"), MAX_REPLY)
        except FileNotFoundError:
            prior = None
        if prior is not None and (row["message"] is None or type(prior.get("v")) is not int or prior != expected):
            raise SourceError("邮箱已有未经此次来源登记或内容不匹配的回执")
        if row["delivered_at"] is not None:
            return {"status": "already-submitted", "sha256": row["reply_hash"]}
        if not request and not prior:
            raise SourceError("原问题已过期或撤回，未找到先前发布的匹配回执")
        if row["message"] is None:
            db.execute("""UPDATE pages_ticket SET message=?,provider_author=?,conversation=?,created=?,reply_hash=?
                          WHERE actor=? AND task=?""", (*origin, box.actor, task))
        db.execute("DELETE FROM pages_observed_reply WHERE actor=? AND task=?", (box.actor, task))

    outcome = "already-submitted" if prior is not None else box.reply(task, row["challenge"], text)
    with db:
        db.execute("UPDATE pages_ticket SET delivered_at=COALESCE(delivered_at,?) WHERE actor=? AND task=?",
                   (stamp(), box.actor, task))
    return {"status": outcome, "sha256": origin[-1]}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--private-dir", type=Path, required=True)
    parser.add_argument("--mailbox", type=Path, required=True)
    parser.add_argument("--actor", required=True)
    parser.add_argument("--task", required=True)
    actions = parser.add_subparsers(dest="operation", required=True)
    setup = actions.add_parser("bind")
    for arg in ("page-id", "comment-thread", "block-id", "anchor-message", "owner"):
        setup.add_argument("--" + arg, required=True)
    actions.add_parser("deliver")
    actions.add_parser("status")
    args = parser.parse_args(argv)
    try:
        task = canonical_id(args.task)
        box = Mailbox(args.mailbox, args.actor)
        with closing(journal(args.private_dir, box)) as db:
            if args.operation == "bind":
                ref = dict(page=args.page_id, comment=args.comment_thread, block=args.block_id,
                           anchor=args.anchor_message, owner=args.owner)
                result = bind(db, box, task, ref, comments(sys.stdin.buffer))
            elif args.operation == "deliver":
                result = deliver(db, box, task, comments(sys.stdin.buffer))
            else:
                row = ticket(db, box, task)
                result = {"status": "submitted" if row["delivered_at"] else "publishing" if row["message"] else "bound",
                          "sha256": row["reply_hash"]}
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except (SourceError, MailboxError) as exc:
        parser.exit(2, f"{exc}\n")
    except (OSError, ValueError, sqlite3.Error):
        parser.exit(2, "本机日志、任务或来源读取失败，请核对机主目录、有效任务及连接器结果。\n")


if __name__ == "__main__":
    raise SystemExit(main())
