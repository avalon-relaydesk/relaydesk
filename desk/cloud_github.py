"""Carry one member's read-only question and exact reply through a dedicated private GitHub repository."""

import argparse
import base64
import binascii
from contextlib import closing
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys
import time
from urllib import error, parse, request
from uuid import UUID

from .cloud_worker import (
    MEMBER_FILE,
    deadline,
    load_message,
    strict_object,
    publish_once,
    validate_reply,
    validate_request,
)
from .runtime import OwnerBusy, owner_file

MAX_BYTES = 32 * 1024
INBOX_PAGE = 20
API = "https://api.github.com"


class Refused(ValueError):
    """Fixed diagnostic; callers never print credentials, prompts, filenames from GitHub or HTTP bodies."""


class ApiError(RuntimeError):
    def __init__(self, status):
        self.status = status
        super().__init__(f"GitHub HTTP {status}")


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ApiError(code)


def limited_text(path, limit, *, secret=False):
    if not stat.S_ISREG(Path(path).lstat().st_mode):
        raise Refused("本地文件必须为普通文件")
    with open(
        path,
        "rb",
        opener=lambda p, flags: os.open(
            p, flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        ),
    ) as stream:
        meta = os.fstat(stream.fileno())
        if not stat.S_ISREG(meta.st_mode) or (
            secret and os.name == "posix" and (meta.st_uid != os.getuid() or meta.st_mode & 0o077)
        ):
            raise Refused("本地文件类型或权限无效")
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise Refused("文件超过传输上限")
    return data.decode("utf-8")


def encoded(data):
    out = json.dumps(
        data, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")
    if len(out) > MAX_BYTES:
        raise Refused("JSON 超过收件箱传输上限")
    return out


def task_id(value):
    if not isinstance(value, str) or str(UUID(value)) != value:
        raise Refused("任务标识无效")
    return value


@dataclass(frozen=True)
class Config:
    repository: str
    repository_id: int
    actor: str
    branch: str = "main"
    token_env: str = "RELAY_CLOUD_GITHUB_TOKEN"
    token_file: str = ""

    def validate(self):
        if not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}", self.repository
        ) or self.repository.split("/")[1] in {".", ".."}:
            raise Refused("请绑定精确的 GitHub OWNER/REPO")
        if (
            type(self.repository_id) is not int
            or self.repository_id <= 0
            or not re.fullmatch(r"[a-z][a-z0-9-]{0,47}", self.actor)
        ):
            raise Refused("仓库数字 ID 或成员身份无效")
        if (
            not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_./-]{0,180}", self.branch)
            or ".." in self.branch
            or any(
                part in {"", ".", ".."} or part.endswith((".lock", ".")) for part in self.branch.split("/")
            )
        ):
            raise Refused("分支名无效")
        if self.token_file:
            if not Path(self.token_file).is_absolute():
                raise Refused("凭据文件须使用绝对路径")
        elif not re.fullmatch(r"[A-Z][A-Z0-9_]{1,100}", self.token_env):
            raise Refused("凭据环境变量名无效")
        return self

    def token(self):
        token = (
            limited_text(self.token_file, 8192, secret=True).strip()
            if self.token_file
            else os.environ.get(self.token_env, "")
        )
        if not token or not re.fullmatch(r"[A-Za-z0-9_.-]{1,8192}", token):
            raise Refused("缺少有效的 GitHub 私有凭据")
        return token

    def member(self):
        return {"v": 1, "actor": self.actor}


class GitHub:
    def __init__(self, cfg):
        self.cfg = cfg.validate()
        self.opener = request.build_opener(NoRedirect())
        self.token = cfg.token()

    def call(self, method, path="", payload=None):
        url = f"{API}/repos/{self.cfg.repository}{path}"
        req = request.Request(
            url,
            method=method,
            data=json.dumps(payload).encode() if payload is not None else None,
            headers={
                "Accept": "application/vnd.github+json",
                "Content-Type": "application/json",
                "X-GitHub-Api-Version": "2026-03-10",
                "Authorization": "Bearer " + self.token,
                "User-Agent": "RelayDesk-GitHub",
            },
        )
        try:
            with self.opener.open(req, timeout=12) as response:
                if response.geturl() != url:
                    raise Refused("拒绝 GitHub 重定向或目标变化")
                data = response.read(96 * 1024 + 1)
                if len(data) > 96 * 1024:
                    raise Refused("GitHub 响应超过上限")
                return json.loads(data, object_pairs_hook=strict_object)
        except error.HTTPError as exc:
            exc.close()
            raise ApiError(exc.code) from None
        except (error.URLError, OSError) as exc:
            raise RuntimeError("GitHub 连接中断；下一轮核对已有结果") from exc

    def private(self):
        repo = self.call("GET")
        if (
            repo.get("id") != self.cfg.repository_id
            or repo.get("full_name") != self.cfg.repository
            or repo.get("private") is not True
            or repo.get("visibility") != "private"
            or repo.get("archived")
            or repo.get("disabled")
        ):
            raise Refused("仓库身份、私有状态或可用性与配置不符")

    def entry(self, path):
        try:
            return self.call("GET", "/contents/" + path + "?" + parse.urlencode({"ref": self.cfg.branch}))
        except ApiError as exc:
            if exc.status == 404:
                return None
            raise

    def contents(self, path):
        data = self.entry(path)
        if data is None:
            return None
        if (
            not isinstance(data, dict)
            or data.get("type") != "file"
            or data.get("path") != path
            or data.get("encoding") != "base64"
            or not isinstance(data.get("content"), str)
            or not re.fullmatch(r"[0-9a-f]{40}", data.get("sha", ""))
        ):
            raise Refused("远端记录类型、路径或版本不符")
        try:
            raw = base64.b64decode("".join(data["content"].splitlines()), validate=True)
            if len(raw) > MAX_BYTES or data.get("size") != len(raw):
                raise Refused("远端记录大小不符")
            value = json.loads(raw.decode("utf-8"), object_pairs_hook=strict_object)
        except (ValueError, TypeError, binascii.Error, RecursionError) as exc:
            raise Refused("远端文件不是受限 JSON") from exc
        if not isinstance(value, dict):
            raise Refused("远端记录须为 JSON 对象")
        return value, data["sha"]

    def bound(self):
        self.private()
        marker = self.contents(MEMBER_FILE)
        if marker is None or encoded(marker[0]) != encoded(self.cfg.member()):
            raise Refused("私库成员绑定标记缺失或不符")

    def put_once(self, path, value, *, initializing=False, before_create=None):
        if initializing:
            self.private()
        else:
            self.bound()
        raw = encoded(value)
        prior = self.contents(path)
        if prior is None:
            payload = {
                "message": "RelayDesk mailbox entry",
                "content": base64.b64encode(raw).decode(),
                "branch": self.cfg.branch,
            }
            if before_create is not None:
                before_create()
            try:
                self.call("PUT", "/contents/" + path, payload)
            except ApiError as exc:
                if exc.status not in {409, 422}:
                    raise
            prior = self.contents(path)
        if prior is None or encoded(prior[0]) != raw:
            raise Refused("远端已有不同内容或写入未确认")
        return prior[1]

    def withdraw(self, path, digest):
        self.bound()
        prior = self.contents(path)
        if prior is None:
            return
        if hashlib.sha256(encoded(prior[0])).hexdigest() != digest:
            raise Refused("远端请求已被更改，拒绝撤回他人改动")
        self.call(
            "DELETE",
            "/contents/" + path,
            {"message": "Close RelayDesk request", "branch": self.cfg.branch, "sha": prior[1]},
        )


def check_request(value, cfg, tid):
    validate_request(value, cfg.actor)
    if value["task"] != tid:
        raise Refused("请求与文件标识不符")
    return value


def fetch(repo, tid):
    repo.bound()
    doc = repo.contents(f"requests/{task_id(tid)}.json")
    if doc is None:
        raise Refused("远端没有该待办")
    return check_request(doc[0], repo.cfg, tid)


def inbox(repo, after=None):
    if after is not None:
        task_id(after)
    repo.bound()
    entries = repo.entry("requests")
    if entries is None:
        entries = []
    if not isinstance(entries, list) or len(entries) >= 1000:
        raise Refused("远端 requests 目录无效或超过 GitHub 完整枚举上限")
    candidates = {}
    rejected = 0
    for item in entries:
        try:
            name = item["name"]
            tid = task_id(name.removesuffix(".json"))
            if (
                name != tid + ".json"
                or item.get("path") != "requests/" + name
                or item.get("type") != "file"
                or item.get("submodule_git_url")
                or item.get("target")
                or not isinstance(item.get("sha"), str)
                or not re.fullmatch(r"[0-9a-f]{40}", item["sha"])
                or type(item.get("size")) is not int
                or not 0 <= item["size"] <= MAX_BYTES
            ):
                raise Refused("目录项无效")
        except (KeyError, ValueError, TypeError, AttributeError):
            rejected += 1
            continue
        if tid in candidates:
            raise Refused("目录返回重复任务")
        candidates[tid] = item["sha"]
    ids = sorted(t for t in candidates if after is None or t > after)
    selected = ids[:INBOX_PAGE]
    tasks = []
    for tid in selected:
        try:
            doc = repo.contents("requests/" + tid + ".json")
            if doc is None:  # The gateway may have withdrawn it since the listing.
                continue
            req, sha = doc
            if sha != candidates[tid]:
                raise Refused("目录与当前请求版本不一致")
            if deadline(req.get("expires_at")) <= time.time():
                continue
            check_request(req, repo.cfg, tid)
            reply = repo.contents("replies/" + tid + ".json")
            if reply is not None:
                validate_reply(reply[0], req)
                continue
            tasks.append({k: req[k] for k in ("task", "stage", "expires_at")})
        except (ValueError, KeyError):
            rejected += 1
    return {
        "actor": repo.cfg.actor,
        "tasks": tasks,
        "rejected": rejected,
        "next_after": selected[-1] if len(ids) > INBOX_PAGE else None,
    }


def respond(repo, source, text):
    req = load_message(source)
    check_request(req, repo.cfg, req["task"])
    reply = {k: req[k] for k in ("v", "actor", "thread", "task", "challenge")}
    reply["text"] = text
    validate_reply(reply, req)

    def still_open():
        if encoded(req) != encoded(fetch(repo, req["task"])):
            raise Refused("原答题文件与当前远端请求不一致")

    repo.put_once(f"replies/{req['task']}.json", reply, before_create=still_open)


def sync_one(repo, folder, db, tid):
    path = folder / "requests" / (tid + ".json")
    tracked = db.execute("SELECT digest FROM sent WHERE task=?", (tid,)).fetchone()
    remote_path = f"requests/{tid}.json"
    try:
        req = load_message(path)
    except FileNotFoundError:
        req = None
    if req is not None:
        try:
            check_request(req, repo.cfg, tid)
        except ValueError:
            if tracked:
                repo.withdraw(remote_path, tracked[0])
                with db:
                    db.execute("DELETE FROM sent WHERE task=?", (tid,))
            raise
    if req is None:
        if tracked:
            repo.withdraw(remote_path, tracked[0])
            with db:
                db.execute("DELETE FROM sent WHERE task=?", (tid,))
        return "closed"
    local_reply = folder / "replies" / (tid + ".json")
    try:
        existing = load_message(local_reply)
    except FileNotFoundError:
        existing = None
    if existing is not None:
        validate_reply(existing, req)
        if tracked:
            repo.withdraw(remote_path, tracked[0])
            with db:
                db.execute("DELETE FROM sent WHERE task=?", (tid,))
        return "closed"
    key = hashlib.sha256(encoded(req)).hexdigest()
    if tracked and tracked[0] != key:
        raise Refused("已发布任务发生变化，请核对本机收件箱")
    # Record intent before network I/O so even a lost PUT response can later be withdrawn.
    with db:
        db.execute("INSERT OR IGNORE INTO sent VALUES(?,?)", (tid, key))

    def still_open():
        if encoded(check_request(load_message(path), repo.cfg, tid)) != encoded(req):
            raise Refused("发送前本机请求已变化")

    repo.put_once(remote_path, req, before_create=still_open)
    remote_reply = repo.contents(f"replies/{tid}.json")
    if remote_reply is None:
        return "waiting"
    current = check_request(load_message(path), repo.cfg, tid)
    if encoded(current) != encoded(req):
        raise Refused("回传时本机请求已变化")
    validate_reply(remote_reply[0], current)
    publish_once(local_reply, remote_reply[0])
    return "received"


def sync(repo, folder, db):
    # Re-check the mount and member binding before treating missing requests as withdrawals.
    for directory in (folder, folder / "requests", folder / "replies"):
        meta = directory.lstat()
        if (
            not stat.S_ISDIR(meta.st_mode)
            or directory.is_symlink()
            or getattr(meta, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or (os.name == "posix" and (meta.st_uid != os.getuid() or meta.st_mode & 0o077))
        ):
            raise Refused("本机收件箱目录未通过独占性核对")
    if encoded(load_message(folder / MEMBER_FILE)) != encoded(repo.cfg.member()):
        raise Refused("本机收件箱的成员标记不符")
    repo.bound()
    bound = encoded(
        {
            "actor": repo.cfg.actor,
            "repository": repo.cfg.repository,
            "id": repo.cfg.repository_id,
            "branch": repo.cfg.branch,
            "mailbox": str(folder.resolve()),
        }
    )
    db.execute("CREATE TABLE IF NOT EXISTS binding(id INTEGER PRIMARY KEY CHECK(id=1),config BLOB NOT NULL)")
    db.execute("CREATE TABLE IF NOT EXISTS sent(task TEXT PRIMARY KEY,digest TEXT NOT NULL)")
    with db:
        db.execute("INSERT OR IGNORE INTO binding VALUES(1,?)", (bound,))
    if db.execute("SELECT config FROM binding").fetchone()[0] != bound:
        raise Refused("传输状态属于另一成员、收件箱或仓库")
    ids = {r[0] for r in db.execute("SELECT task FROM sent")}
    ids.update(path.stem for path in (folder / "requests").glob("*.json"))
    summary = {"waiting": 0, "received": 0, "closed": 0, "rejected": 0}
    for item in sorted(ids):
        try:
            result = sync_one(repo, folder, db, task_id(item))
        except (ValueError, FileNotFoundError, FileExistsError, KeyError):
            result = "rejected"
        summary[result] += 1
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--mailbox", type=Path)
    parser.add_argument("--state", type=Path, help="本机传输日志 SQLite，默认放在配置旁边")
    parser.add_argument("--interval", type=int, default=60)
    op = parser.add_mutually_exclusive_group()
    op.add_argument("--once", action="store_true")
    op.add_argument("--check", action="store_true")
    op.add_argument("--init", action="store_true", help="在已核实的私库分支创建单成员绑定标记")
    op.add_argument("--inbox", action="store_true", help="列出本成员尚可作答的任务")
    parser.add_argument("--after", metavar="TASK_UUID", help="接着上一页 next_after 列举待办")
    op.add_argument("--fetch", metavar="TASK_UUID")
    op.add_argument("--reply", type=Path, metavar="ORIGINAL_REQUEST_JSON")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--text-file", type=Path)
    args = parser.parse_args()
    if args.after is not None and not args.inbox:
        parser.error("--after 与 --inbox 一同使用")
    os.umask(0o077)
    try:
        cfg = Config(
            **json.loads(limited_text(args.config, 16384), object_pairs_hook=strict_object)
        ).validate()
        repo = GitHub(cfg)
        if args.init:
            repo.put_once(MEMBER_FILE, cfg.member(), initializing=True)
        elif args.check:
            repo.bound()
        elif args.inbox:
            print(json.dumps(inbox(repo, args.after), ensure_ascii=False))
            return 0
        elif args.fetch:
            if args.output is None:
                parser.error("--fetch 需要 --output 私有文件")
            publish_once(args.output, fetch(repo, args.fetch))
        elif args.reply:
            if args.text_file is None:
                parser.error("--reply 需要 --text-file 原文文件")
            respond(repo, args.reply, limited_text(args.text_file, MAX_BYTES))
        else:
            if args.mailbox is None or args.interval < 5:
                parser.error("同步需要 --mailbox；轮询间隔至少 5 秒")
            folder = args.mailbox.absolute()
            state = args.state or args.config.with_suffix(".github-state.sqlite")
            protected = [args.config, state]
            if cfg.token_file:
                protected.append(Path(cfg.token_file))
            if any(path.resolve().is_relative_to(folder.resolve()) for path in protected):
                raise Refused("配置、传输日志和凭据须放在本机成员邮箱之外")
            with owner_file(str(state) + ".lock"), closing(sqlite3.connect(state)) as db:
                while True:
                    try:
                        summary = sync(repo, folder, db)
                        if args.once or summary["received"] or summary["rejected"]:
                            print(json.dumps(summary), flush=True)
                        if args.once:
                            return int(bool(summary["rejected"]))
                    except (RuntimeError, ValueError, OSError) as exc:
                        if args.once:
                            raise
                        print(f"同步待核对（{type(exc).__name__}），保留原任务", file=sys.stderr, flush=True)
                    time.sleep(args.interval)
            return 0
        print("已核对并完成本次操作。")
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, sqlite3.Error, OwnerBusy) as exc:
        print(
            f"操作未完成（{exc if isinstance(exc, (Refused, ApiError)) else type(exc).__name__}）。",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
