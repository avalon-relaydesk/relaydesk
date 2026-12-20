"""Read a single member's evidence from their own device, without contacting a relay."""
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import re
import sqlite3
import stat

from .cloud_actor import MAX_REPLY, MailboxError, canonical_id, plain, read_json
from .public_text import PRIVATE_MATERIAL


def readonly(path):
    plain(path, stat.S_ISREG)
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)


def shareable_text(text, challenge=None):
    if (not isinstance(text, str) or not text.strip() or len(text) > 4000
            or (challenge and challenge in text) or PRIVATE_MATERIAL.search(text)
            or re.search(r"[A-Za-z0-9_-]{40,}", text)):
        raise MailboxError("本地答复包含无效或可能私密的字段，无法导出原文")
    return text


def mailbox_receipt(box, task, *, expected_post=None, expected_envelope=None):
    task = canonical_id(task)
    result = {"source": "member-mailbox", "actor": box.actor, "thread": None, "task": task,
              "local_status": "no-local-record", "text": None, "submitted_at": None,
              "reply_file_modified_at": None, "relay_receipt": None}
    try:
        request, _ = box.request_record(task)
    except FileNotFoundError:
        request = None
    if request:
        if expected_envelope:
            from .chat_window import envelope_hash
            if envelope_hash(request) != expected_envelope:
                raise MailboxError("本机问题与原窗口登记的收题摘要不符")
        if expected_post and request["thread"] != expected_post:
            raise MailboxError("本机问题与已绑定原帖不符")
        result.update(thread=request["thread"], local_status="request-on-device")
    path = box.replies / (task + ".json")
    try:
        stamp = plain(path, stat.S_ISREG)
        reply = read_json(path, MAX_REPLY)
    except FileNotFoundError:
        return result
    now = plain(path, stat.S_ISREG)
    if (now.st_ino, now.st_dev, now.st_mtime_ns, now.st_size) != (stamp.st_ino, stamp.st_dev, stamp.st_mtime_ns, stamp.st_size):
        raise MailboxError("本机答复在读取时变化，请重试")
    keys = {"v", "actor", "thread", "task", "challenge", "text"}
    if (set(reply) != keys or type(reply["v"]) is not int or reply["v"] != 1
            or reply["actor"] != box.actor or reply["task"] != task
            or not isinstance(reply["challenge"], str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", reply["challenge"])
            or (expected_post and reply["thread"] != expected_post)
            or (request and any(reply[key] != request[key] for key in keys - {"text"}))):
        raise MailboxError("本机邮箱回执与登记的成员、原帖或任务不符")
    text = shareable_text(reply["text"], reply["challenge"])
    result.update(thread=canonical_id(reply["thread"]), text=text, local_status="local-reply-file",
                  reply_file_modified_at=datetime.fromtimestamp(stamp.st_mtime, timezone.utc).isoformat())
    return result


def peer_progress(home, box, task, post):
    try:
        connection = readonly(home / "peer-mailbox.sqlite")
    except FileNotFoundError:
        return None
    with closing(connection) as db:
        row = db.execute("SELECT status,answer,receipt FROM peer_mail WHERE task=? AND thread=? AND actor=? AND folder=?",
                         (task, post, box.actor, str(box.root.resolve()))).fetchone()
    if not row:
        return None
    status, answer, saved = row
    if status not in {"open", "withdrawn", "expired", "finished-elsewhere", "delivered", "unavailable", "local-conflict"}:
        raise MailboxError("设备互通日志状态无效")
    receipt = None
    if status == "delivered" and saved:
        item = json.loads(saved)
        if (not isinstance(item, dict) or item.get("thread_id") != post or item.get("task_id") != task
                or item.get("status") != "succeeded"):
            raise MailboxError("本机保存的原帖回执与任务不符")
        receipt = {"id": canonical_id(item.get("id")), "thread_id": post, "task_id": task, "status": "succeeded"}
    return {"peer_work_status": status}, answer, receipt


def bridge_progress(home, box, task, post):
    try:
        connection = readonly(home / "worker.sqlite")
    except FileNotFoundError:
        return None, None
    with closing(connection) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='cloud_exchange'").fetchone():
            return None, None
        row = db.execute("SELECT published,event,closed FROM cloud_exchange WHERE task=? AND thread=? AND actor=? AND folder=?",
                         (task, post, box.actor, str(box.root.resolve()))).fetchone()
    if not row:
        return None, None
    event = json.loads(row[1]) if row[1] else {}
    if not isinstance(event, dict):
        raise MailboxError("本机工作日志记录无效")
    status = event.get("status")
    if status not in {None, "succeeded", "failed", "decision"}:
        raise MailboxError("本机工作日志状态无法识别")
    progress = {"request_published": bool(row[0]), "event_status": status, "closed_locally": bool(row[2])}
    return progress, event.get("text") if status == "succeeded" else None


def window_receipt(home, box, keys, task):
    task = canonical_id(task)
    with closing(readonly(home / "chat-window.sqlite")) as db:
        db.execute("BEGIN")
        record = db.execute("SELECT window,device,mailbox,post FROM binding WHERE slot=1").fetchone()
        if not record or record[:3] != (*keys, str(box.root.resolve())):
            raise MailboxError("请在原先绑定的聊天、设备及邮箱内查回回执")
        post = canonical_id(record[3])
        answer = db.execute("SELECT answer,envelope FROM received WHERE task=?", (task,)).fetchone()
        if not answer:
            raise MailboxError("这个绑定聊天没有该任务的收题记录")
        stamped = None
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='local_submissions'").fetchone():
            stamped = db.execute("SELECT submitted_at FROM local_submissions WHERE task=?", (task,)).fetchone()
    result = mailbox_receipt(box, task, expected_post=post, expected_envelope=answer[1])
    peer = peer_progress(home, box, task, post)
    if peer:
        bridge, bridge_text, receipt = peer
        if answer[0] and receipt:
            result["relay_receipt"] = receipt
    else:
        bridge, bridge_text = bridge_progress(home, box, task, post)
    result.update(source="bound-chat", thread=post, local_bridge=bridge)
    if not answer[0]:
        result.update(text=None, local_status="received-no-window-submission")
        return result
    body = result["text"]
    if body is None and bridge_text is not None:
        body = shareable_text(bridge_text)
    if body is not None and hashlib.sha256(body.encode()).hexdigest() != answer[0]:
        raise MailboxError("本机答复原文与原窗口登记的摘要不符")
    submitted_at = None
    if stamped:
        try:
            saved = datetime.fromisoformat(stamped[0])
            if saved.utcoffset() is None:
                raise ValueError
            submitted_at = saved.astimezone(timezone.utc).isoformat()
        except (ValueError, TypeError, OverflowError) as exc:
            raise MailboxError("本机提交记录时间无效") from exc
    result.update(text=body, submitted_at=submitted_at,
                  local_status="window-submitted" if body is not None else "window-submitted-digest-only")
    return result


def verify_verifiable_receipt(bundle_or_path, *, relay_public_key=None, device_public_key=None,
                              expected_task=None, expected_text=None):
    """Offline-verify a verifiable receipt dict or JSON file without contacting a relay."""
    from pathlib import Path
    from .binding_proof import answer_digest, verify_receipt

    if isinstance(bundle_or_path, (str, Path)):
        path = Path(bundle_or_path)
        plain(path, stat.S_ISREG)
        raw = read_json(path, 262144)
    else:
        raw = bundle_or_path
    bundle = (
        raw["verifiable_receipt"]
        if isinstance(raw, dict) and isinstance(raw.get("verifiable_receipt"), dict)
        else raw
    )
    if not isinstance(bundle, dict):
        raise MailboxError("可验证回执必须是 JSON 对象")
    if expected_task is not None and bundle.get("task_id") != canonical_id(expected_task):
        raise MailboxError("可验证回执与预期的任务标识不符")
    if expected_text is not None:
        if not isinstance(expected_text, str) or answer_digest(expected_text) != bundle.get("answer_sha256"):
            raise MailboxError("可验证回执与预期答复正文摘要不符")
    return verify_receipt(bundle, relay_public_key=relay_public_key, device_public_key=device_public_key)
