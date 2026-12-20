"""Read one member's file mailbox and deliver the exact text supplied by its personal agent.

python -m desk.cloud_actor --mailbox DIR --actor guest read
python -m desk.cloud_actor --mailbox DIR --actor guest reply --task UUID --challenge VALUE < answer.txt
"""
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
import uuid

from .fs_compat import ensure_private_dir
from .public_text import PRIVATE_MATERIAL


REQUEST_FIELDS = {"v", "actor", "thread", "task", "challenge", "expires_at", "prompt", "stage"}
STAGES = {"ask", "answer", "summary", "direct"}
MAX_REQUEST = 262144
MAX_REPLY = 32768


class MailboxError(ValueError):
    pass


class ExpiredRequest(MailboxError):
    pass


def canonical_id(value):
    try:
        if isinstance(value, str) and str(uuid.UUID(value)) == value:
            return value
    except ValueError:
        pass
    raise MailboxError("任务或原帖标识格式无效")


def plain(path, expected):
    st = path.lstat()
    if not expected(st.st_mode) or getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise MailboxError("邮箱只接受普通目录和普通文件")
    return st


def read_bytes(path, maximum):
    before = plain(path, stat.S_ISREG)
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
                 | getattr(os, "O_BINARY", 0))
    with os.fdopen(fd, "rb") as stream:
        if not os.path.samestat(before, os.fstat(fd)):
            raise MailboxError("文件已变更，请重新读取当前问题")
        raw = stream.read(maximum + 1)
    if len(raw) > maximum:
        raise MailboxError("邮箱文件超过大小上限")
    return raw


def read_json(path, maximum):
    def unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise MailboxError("邮箱 JSON 有重复字段")
        return result

    try:
        data = json.loads(read_bytes(path, maximum).decode("utf-8"), object_pairs_hook=unique)
    except (UnicodeError, json.JSONDecodeError, RecursionError) as exc:
        raise MailboxError("邮箱 JSON 无效") from exc
    if not isinstance(data, dict):
        raise MailboxError("邮箱记录必须是 JSON 对象")
    return data


class Mailbox:
    def __init__(self, directory, actor):
        if not re.fullmatch("[a-z][a-z0-9-]{0,47}", actor):
            raise MailboxError("成员名称无效")
        self.root = Path(directory).absolute()
        self.actor = actor
        metadata = plain(self.root, stat.S_ISDIR)
        if os.name == "posix" and (metadata.st_uid != os.getuid() or metadata.st_mode & 0o077):
            raise MailboxError("请使用当前用户独占的邮箱目录（0700）")
        self.requests = self.root / "requests"
        self.replies = self.root / "replies"
        marker = self.root / ".relaydesk-member.json"
        plain(marker, stat.S_ISREG)
        for folder in (self.requests, self.replies):
            try:
                plain(folder, stat.S_ISDIR)
            except FileNotFoundError:
                pass  # Git checkouts omit empty directories. Reading never creates them.
        if os.name == "nt":
            # Nonempty directories are checked against the current user's Windows ACL.
            from .pair_client import private_directory
            private_directory(self.root)
        member = read_json(marker, 1024)
        if type(member.get("v")) is not int or member != {"v": 1, "actor": actor}:
            raise MailboxError("该邮箱登记给其他成员，或版本不受支持")

    def request_record(self, task):
        data = read_json(self.requests / (canonical_id(task) + ".json"), MAX_REQUEST)
        if (set(data) != REQUEST_FIELDS or type(data["v"]) is not int or data["v"] != 1
                or data["actor"] != self.actor or data["task"] != task
                or not isinstance(data["challenge"], str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", data["challenge"])
                or not isinstance(data["stage"], str) or data["stage"] not in STAGES
                or not isinstance(data["prompt"], str) or not data["prompt"].strip()):
            raise MailboxError("问题记录与指定成员、任务或协议不符")
        canonical_id(data["thread"])
        try:
            expires = datetime.fromisoformat(data["expires_at"].replace("Z", "+00:00"))
            if expires.utcoffset() is None:
                raise ValueError
        except (AttributeError, TypeError, ValueError) as exc:
            raise MailboxError("问题的到期时间无效") from exc
        return data, expires

    def request(self, task):
        data, expires = self.request_record(task)
        if expires <= datetime.now(timezone.utc):
            raise ExpiredRequest("任务已过期，请读取当前问题")
        return data

    def pending(self):
        result = []
        for path in sorted(self.requests.glob("*.json")):
            try:
                data = self.request(path.stem)
            except (ExpiredRequest, FileNotFoundError):
                continue
            try:
                answer = read_json(self.replies / path.name, MAX_REPLY)
            except FileNotFoundError:
                result.append(data)
            else:
                envelope = {k: data[k] for k in ("v", "actor", "thread", "task", "challenge")}
                if (type(answer.get("v")) is not int or not isinstance(answer.get("text"), str)
                        or not answer["text"].strip() or len(answer["text"]) > 4000
                        or answer != envelope | {"text": answer["text"]}):
                    raise MailboxError("同一文件名已有无效或其他轮次回执，请由桥接端核对")
        return result

    def answer_file(self, filename):
        path = self.root / filename
        if path.parent != self.root or not path.name or path.name.startswith("."):
            raise MailboxError("答复文件须位于该成员邮箱根目录")
        return read_bytes(path, MAX_REPLY)

    def reply(self, task, challenge, text):
        data = self.request(task)
        if data["challenge"] != challenge:
            raise MailboxError("当前任务的挑战值与所读问题不匹配")
        if not isinstance(text, str) or not text.strip() or len(text) > 4000:
            raise MailboxError("答复须为 1 到 4000 字的非空原文")
        if challenge in text or PRIVATE_MATERIAL.search(text):
            raise MailboxError("请由原作者移除答复中的私人标识或凭据，再提交原文")
        answer = {key: data[key] for key in ("v", "actor", "thread", "task", "challenge")}
        answer["text"] = text
        raw = json.dumps(answer, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(raw) > MAX_REPLY:
            raise MailboxError("答复记录超过大小上限")
        output = self.replies / (task + ".json")
        ensure_private_dir(self.replies, parents=False, exist_ok=True)
        plain(self.replies, stat.S_ISDIR)
        fd, name = tempfile.mkstemp(prefix=".answer-", dir=self.replies)
        staged = Path(name)
        try:
            with os.fdopen(fd, "wb") as temp:
                temp.write(raw)
                temp.flush()
                os.fsync(temp.fileno())
            if self.request(task) != data:
                raise MailboxError("问题已更新，请重新读取后回答")
            try:
                # Link the fully written file atomically, without ever replacing a winner.
                os.link(staged, output)
            except FileExistsError:
                previous = read_json(output, MAX_REPLY)
                if type(previous.get("v")) is not int or previous != answer:
                    raise MailboxError("该任务已有不同答复，保留先到的回执") from None
                return "already-submitted"
            return "submitted"
        finally:
            staged.unlink(missing_ok=True)


def main(argv=None):
    if sys.stderr is not None and hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mailbox", type=Path, required=True)
    parser.add_argument("--actor", required=True)
    commands = parser.add_subparsers(dest="operation", required=True)
    commands.add_parser("read").add_argument("--task")
    commands.add_parser("receipt").add_argument("--task", required=True)
    send = commands.add_parser("reply")
    send.add_argument("--task", required=True)
    send.add_argument("--challenge", required=True)
    send.add_argument("--file", help="邮箱根目录中的 UTF-8 原文文件；省略时从标准输入读取")
    arguments = list(sys.argv[1:] if argv is None else argv)
    # A valid base64url challenge may begin with a dash. argparse treats it as an
    # option in the two-argument form; normalize only a full-size challenge value.
    for index in range(len(arguments) - 1, 0, -1):
        if arguments[index - 1] == "--challenge" and re.fullmatch(r"-[A-Za-z0-9_-]{42}", arguments[index]):
            arguments[index - 1:index + 1] = ["--challenge=" + arguments[index]]
    args = parser.parse_args(arguments)
    try:
        box = Mailbox(args.mailbox, args.actor)
        if args.operation == "receipt":
            from .local_receipt import mailbox_receipt
            result = mailbox_receipt(box, args.task)
        elif args.operation == "read":
            result = box.request(args.task) if args.task is not None else box.pending()
        else:
            raw = box.answer_file(args.file) if args.file else sys.stdin.buffer.read(MAX_REPLY + 4)
            if raw.startswith(b"\xef\xbb\xbf"):
                raw = raw[3:]
            if len(raw) > MAX_REPLY:
                raise MailboxError("答复超过大小上限")
            result = {"status": box.reply(args.task, args.challenge, raw.decode("utf-8"))}
        # A UTF-8 pipe preserves Chinese and multiline prompts regardless of Windows code page.
        sys.stdout.buffer.write((json.dumps(result, ensure_ascii=False) + "\n").encode("utf-8"))
        return 0
    except MailboxError as exc:
        parser.exit(2, f"{exc}\n")
    except FileNotFoundError:
        parser.exit(2, "当前问题或专属邮箱文件不存在，请核对交接状态。\n")
    except (OSError, UnicodeError):
        parser.exit(2, "邮箱读写失败，请核对权限、UTF-8 编码和文件系统对原子硬链接的支持。\n")


if __name__ == "__main__":
    raise SystemExit(main())
