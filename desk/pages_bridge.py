"""默认关闭的可选实验连接器（Optional experimental connector — disabled by default）.

Poll a dedicated private Pages inbox using the operator's authenticated Codex
app-server. Disabled by default; requires explicit operator opt-in via
``AVALON_ENABLE_EXPERIMENTAL_BRIDGES=1``.
"""
import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import queue
import secrets
import sqlite3
import subprocess
import sys
import threading
import time

from . import cloud_pages as proof
from .cloud_actor import ExpiredRequest, Mailbox, MailboxError, canonical_id
from .codex_reader import codex_command
from .public_text import PRIVATE_MATERIAL


EXPERIMENTAL_BRIDGE_ENV = "AVALON_ENABLE_EXPERIMENTAL_BRIDGES"
OPTIONAL_EXPERIMENTAL_CONNECTOR = True
TOOLS = ("get_page_sharing", "read_page", "list_page_comments", "manage_page_comment")
MAX_RPC = 32 * 1024 * 1024
CAPABILITY_BACKOFF_SECONDS = (300, 600, 900)


class BridgeError(ValueError):
    pass


class ExperimentalBridgeDisabledError(BridgeError):
    """Raised when an optional experimental bridge connector is invoked while disabled."""


class TransportError(BridgeError):
    pass


class CapabilityUnavailableError(BridgeError):
    """App Server currently lacks the required Pages connector or tools."""


class RetryableNonCommit(BridgeError):
    """Provider explicitly confirmed a retryable write never committed."""


def is_experimental_bridge_enabled(environ=None) -> bool:
    """Return True only when ``AVALON_ENABLE_EXPERIMENTAL_BRIDGES=1`` is explicitly set."""
    env = os.environ if environ is None else environ
    raw = str(env.get(EXPERIMENTAL_BRIDGE_ENV, "")).strip().lower()
    return raw in {"1", "true", "yes", "on"}


def require_experimental_bridge(environ=None) -> None:
    """Guard live entrypoints for this default-off optional experimental connector."""
    if not is_experimental_bridge_enabled(environ):
        raise ExperimentalBridgeDisabledError(
            "Pages 实验性桥接属于默认关闭的可选实验连接器；如需在本机受控启用，请显式设置 AVALON_ENABLE_EXPERIMENTAL_BRIDGES=1"
        )


def capability_backoff_seconds(failures: int) -> int:
    """Gentle backoff schedule (300s, 600s, capped at 900s) for missing connector capabilities."""
    if failures <= 0:
        return 0
    return CAPABILITY_BACKOFF_SECONDS[min(failures - 1, len(CAPABILITY_BACKOFF_SECONDS) - 1)]


class AppServer:
    """One local app-server connection, one ephemeral thread, zero model turns."""
    def __init__(self, proxy=False):
        self.proxy = proxy
        self.proc = None
        self.responses = queue.Queue(maxsize=8)
        self.seq = 0
        self.names = {}
        self.environment = None

    def __enter__(self):
        require_experimental_bridge()
        args = ["app-server", "proxy"] if self.proxy else ["app-server", "--listen", "stdio://"]
        self.proc = subprocess.Popen([*codex_command(), *args], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                                     stderr=subprocess.DEVNULL, env={k: v for k, v in os.environ.items()
                                                                    if not k.startswith("RELAY_")})
        self.reader = threading.Thread(target=self._drain, daemon=True)
        self.reader.start()
        try:
            self.rpc("initialize", {"clientInfo": {"name": "relaydesk", "title": "RelayDesk Pages", "version": "1"},
                                    "capabilities": {"experimentalApi": True}})
            self.send({"method": "initialized"})
            result = self.rpc("thread/start", {"cwd": str(Path.cwd()), "ephemeral": True, "sandbox": "read-only",
                                               "approvalPolicy": "never"})
            self.thread = proof.ident(result.get("thread", {}).get("id"))
            cursor = None
            matches = []
            for _ in range(8):
                params = {"threadId": self.thread, "serverName": "codex_apps", "detail": "toolsAndAuthOnly"}
                if cursor:
                    params["cursor"] = cursor
                result = self.rpc("mcpServerStatus/list", params)
                matches.extend(row for row in result.get("data", []) if row.get("name") == "codex_apps")
                cursor = result.get("nextCursor")
                if not cursor:
                    break
            if cursor or len(matches) != 1:
                raise CapabilityUnavailableError("这个 App Server 的临时线程没有唯一的 codex_apps 注册")
            row = matches[0]
            if row.get("httpOrigin") != "https://chatgpt.com" or not isinstance(row.get("tools"), dict):
                raise CapabilityUnavailableError("连接器注册并非已核对的 ChatGPT HTTPS 来源")
            for name in TOOLS:
                options = [key for key in ("chatgpt_space." + name, "chatgpt_space_" + name, "chatgpt_space__" + name)
                           if key in row["tools"]]
                if len(options) != 1:
                    raise CapabilityUnavailableError("该 App Server 没有提供要求的 Pages 工具 " + name)
                advertised = row["tools"][options[0]]
                if advertised.get("_meta", {}).get("connector_id") != "connector_openai_pages":
                    raise CapabilityUnavailableError("同名工具未由已绑定的 OpenAI Pages 连接器提供")
                self.names[name] = options[0]
            self.environment = row.get("environmentId")
            return self
        except BaseException:
            self.__exit__(None, None, None)
            raise

    def _drain(self):
        try:
            while True:
                raw = self.proc.stdout.readline(MAX_RPC + 1)
                if not raw or len(raw) > MAX_RPC:
                    break
                value = json.loads(raw)
                if isinstance(value, dict) and "id" in value:
                    self.responses.put(value, timeout=1)
        except (OSError, ValueError, queue.Full, RecursionError):
            pass
        finally:
            try:
                self.responses.put(None, timeout=1)
            except queue.Full:
                pass

    def send(self, message):
        try:
            self.proc.stdin.write(json.dumps(message, ensure_ascii=False).encode("utf-8") + b"\n")
            self.proc.stdin.flush()
        except OSError:
            raise TransportError("本机 App Server 已断开连接") from None

    def rpc(self, method, params):
        self.seq += 1
        self.send({"id": self.seq, "method": method, "params": params})
        until = time.monotonic() + 60
        while True:
            try:
                message = self.responses.get(timeout=max(0, until - time.monotonic()))
            except queue.Empty:
                raise TransportError("App Server 响应超时，请检查连接器授权") from None
            if message is None:
                raise TransportError("App Server 已关闭连接或返回超限数据")
            if "method" in message:
                # Never grant permissions or impersonate the operator to satisfy an elicitation.
                self.send({"id": message["id"], "error": {"code": -32601, "message": "User interaction required"}})
                raise BridgeError("连接器要求用户交互，请在机主的 Codex 中核对授权")
            if message.get("id") == self.seq:
                if not isinstance(message.get("result"), dict) or "error" in message:
                    error = message.get("error", {})
                    code = error.get("code") if isinstance(error, dict) else None
                    raise BridgeError(f"App Server 无法完成 {method}（{code}）")
                return message["result"]

    def call(self, name, args):
        params = {"threadId": self.thread, "server": "codex_apps", "tool": self.names[name], "arguments": args}
        if self.environment is not None:
            params["environmentId"] = self.environment
        result = self.rpc("mcpServer/tool/call", params)
        data = result.get("structuredContent")
        error = data.get("error") if isinstance(data, dict) else None
        if (name == "manage_page_comment" and isinstance(error, dict) and error.get("retryable") is True
                and error.get("commit_status") == "not_committed"):
            raise RetryableNonCommit("提供方确认此次评论操作未提交，将在下一轮重试")
        if result.get("isError") is True or not isinstance(data, dict) or "error" in data:
            raise BridgeError("Pages 未返回成功的原生结构化结果 " + name)
        return data

    def __exit__(self, *exc):
        if self.proc:
            try:
                self.proc.stdin.close()
            except BrokenPipeError:
                pass
            if self.proc.poll() is None:
                self.proc.terminate()
            try:
                self.proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
            self.proc.stdout.close()
            self.reader.join(timeout=2)


def owner_only(api, target):
    page, block, owner = target
    share = api.call("get_page_sharing", {"page_id": page})
    if (share.get("page_id") != page or share.get("scope") != "page_and_backing_library_folder"
            or share.get("sharing_available") is not True or share.get("shares") != []
            or "next_cursor" not in share or share["next_cursor"] is not None
            or share.get("page_owner", {}).get("principal_id") != owner
            or share.get("owner", {}).get("principal_id") != owner):
        raise BridgeError("页面的所有者、直接授权或共享可见范围不符合绑定")
    for field in ("inherited_access", "inherited_access_summary", "inherited_workspace_link_access"):
        record = share.get(field)
        if not isinstance(record, dict) or record.get("complete") is not True or record.get("sources") != []:
            raise BridgeError("页面存在继承访问，或连接器无法确认完整的访问范围")
    result = api.call("read_page", {"page_id": page, "block_ids": [block]})
    meta, selection = result.get("metadata", {}), result.get("selection", {})
    if (meta.get("page_id") != page or meta.get("drive_scope") != "personal" or meta.get("deleted_at") is not None
            or meta.get("access", {}).get("can_comment") is not True or selection.get("selection_complete") is not True
            or not any(b.get("id") == block for b in result.get("content", {}).get("blocks", []))):
        raise BridgeError("专属个人页面或留言区块无法确认")


def snapshot(api, target):
    page, block, _ = target
    value = api.call("list_page_comments", {"page_id": page, "block_id": block, "state": "open", "limit": 100})
    if value.get("page_id") != page or value.get("truncated") is not False or not isinstance(value.get("threads"), list):
        raise BridgeError("问题区块的评论缺失或截断，请核对专用收件区块")
    return value


def setup(db):
    db.execute("""CREATE TABLE IF NOT EXISTS pages_outbox(
        actor TEXT NOT NULL, task TEXT NOT NULL, mailbox TEXT NOT NULL, request_hash TEXT NOT NULL,
        page TEXT NOT NULL, block TEXT NOT NULL, owner TEXT NOT NULL, marker TEXT NOT NULL UNIQUE,
        attempted INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(actor,task))""")
    db.execute("""CREATE TABLE IF NOT EXISTS pages_resolution(
        actor TEXT NOT NULL, task TEXT NOT NULL, sent INTEGER NOT NULL DEFAULT 0,
        done INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(actor,task))""")


def reserve(db, box, request, target, *, marker=None):
    key = (box.actor, request["task"])
    fields = (*key, str(box.root.resolve()), proof.request_hash(request), *target)
    with db:
        db.execute("""INSERT OR IGNORE INTO pages_outbox(actor,task,mailbox,request_hash,page,block,owner,marker)
                    VALUES(?,?,?,?,?,?,?,?)""", (*fields, marker or secrets.token_hex(16)))
        row = db.execute("SELECT * FROM pages_outbox WHERE actor=? AND task=?", key).fetchone()
        if not row or tuple(row[k] for k in ("actor", "task", "mailbox", "request_hash", "page", "block", "owner")) != fields:
            raise BridgeError("任务已绑定到其他页面、邮箱或挑战")
    return row


def question_body(request, marker):
    prompt = request["prompt"]
    if request["challenge"] in prompt or PRIVATE_MATERIAL.search(prompt):
        raise BridgeError("问题中含私人标识或凭据，停止投递")
    return f"RelayDesk 留言 {marker}\n请 dot 在此评论串直接回答下面的问题。\n\n{prompt}"


def anchor(source, target, body):
    page, block, owner = target
    refs = []
    for thread in source["threads"]:
        messages = thread.get("messages") if isinstance(thread, dict) else None
        if not messages or not isinstance(messages[0], dict) or messages[0].get("body") != body:
            continue
        first = messages[0]
        ref = dict(page=page, block=block, owner=owner, comment=proof.ident(thread.get("id")),
                   anchor=proof.ident(first.get("id")))
        proof.messages_for(source, ref)
        refs.append(ref)
    if len(refs) > 1:
        raise BridgeError("发现重复问题锚点，无法唯一绑定")
    return refs[0] if refs else None


def close_delivered(api, db, box, task, target):
    key = (box.actor, task)
    with db:
        db.execute("""INSERT OR IGNORE INTO pages_resolution(actor,task) SELECT o.actor,o.task
            FROM pages_outbox o JOIN pages_ticket t USING(actor,task)
            WHERE o.actor=? AND o.task=? AND t.delivered_at IS NOT NULL""", key)
    row = db.execute("SELECT sent,done FROM pages_resolution WHERE actor=? AND task=?", key).fetchone()
    if not row or row["done"]:
        return "already-submitted"
    owner_only(api, target)
    source = snapshot(api, target)
    bound = proof.ticket(db, box, task)
    if not any(t.get("id") == bound["comment"] for t in source["threads"]):
        # No open thread to close. This also reconciles a lost successful resolve response.
        with db:
            db.execute("UPDATE pages_resolution SET done=1 WHERE actor=? AND task=?", key)
        return "already-submitted"
    # Validate the original provider-authenticated reply again before altering its thread state.
    proof.deliver(db, box, task, source)
    with db:
        claimed = db.execute("UPDATE pages_resolution SET sent=1 WHERE actor=? AND task=? AND sent=0", key).rowcount
    if not claimed:
        return "awaiting-resolution-confirmation"
    try:
        result = api.call("manage_page_comment",
                          {"action": "resolve", "page_id": target[0], "thread_id": bound["comment"]})
    except RetryableNonCommit:
        with db:
            db.execute("UPDATE pages_resolution SET sent=0 WHERE actor=? AND task=?", key)
        raise
    thread = result.get("thread") or {}
    if result.get("page_id") == target[0] and thread.get("id") == bound["comment"] and thread.get("state") == "resolved":
        with db:
            db.execute("UPDATE pages_resolution SET done=1 WHERE actor=? AND task=?", key)
    return "already-submitted"


def refresh_bound_task(api, db, box, task, target):
    key = (box.actor, task)
    with db:
        db.execute("""INSERT INTO pages_observed_poll VALUES(?,?,1) ON CONFLICT(actor,task) DO UPDATE
            SET generation=generation+1""", key)
        generation = db.execute("SELECT generation FROM pages_observed_poll WHERE actor=? AND task=?", key).fetchone()[0]
    observed = []
    try:
        row = proof.ticket(db, box, task)
        if tuple(row[k] for k in ("page", "block", "owner")) != target:
            raise BridgeError("来源日志与配置的页面、区块或机主不同")
        if row["delivered_at"]:
            return close_delivered(api, db, box, task, target)
        if not row["message"] and proof.request_hash(box.request(task)) != row["request_hash"]:
            raise proof.SourceError("邮箱任务或挑战已变化，请核对原绑定")
        owner_only(api, target)
        source = snapshot(api, target)
        status = proof.deliver(db, box, task, source)["status"]
        if status == "pending" and not proof.source_pin(db, row):
            observed = proof.observed_replies(row, source)
        return status
    finally:
        # Compare the poll generation while holding the write lock. A delayed poll
        # cannot restore a reply hidden by a newer edit, removal or sharing change.
        with db:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute("SELECT generation FROM pages_observed_poll WHERE actor=? AND task=?", key).fetchone()[0]
            if current == generation:
                saved = db.execute("SELECT reference,text,at FROM pages_observed_reply WHERE actor=? AND task=?", key)
                row = proof.ticket(db, box, task)
                pinned = db.execute("SELECT 1 FROM pages_source_pin WHERE actor=? AND page=?", (box.actor, row["page"]))
                if row["message"] or row["delivered_at"] or pinned.fetchone():
                    observed = []
                if observed:
                    try:
                        if proof.request_hash(box.request(task)) != row["request_hash"]:
                            observed = []
                    except (MailboxError, OSError):
                        observed = []
                if set(map(tuple, saved)) != set(observed):
                    db.execute("DELETE FROM pages_observed_reply WHERE actor=? AND task=?", key)
                    db.executemany("INSERT INTO pages_observed_reply VALUES(?,?,?,?,?)",
                                   ((*key, *reply) for reply in observed))


def sync_task(api, db, box, task, target):
    existing = db.execute("SELECT * FROM pages_ticket WHERE actor=? AND task=?", (box.actor, task)).fetchone()
    if existing:
        return refresh_bound_task(api, db, box, task, target)

    request = box.request(task)
    if os.path.lexists(box.replies / (task + ".json")):
        raise BridgeError("邮箱已有未经本页面绑定的回执，请核对成员来源")
    row = reserve(db, box, request, target)
    body = question_body(request, row["marker"])
    owner_only(api, target)
    source = snapshot(api, target)
    ref = anchor(source, target, body)
    if ref is None:
        if row["attempted"]:
            return "awaiting-publication-confirmation"
        if len(source["threads"]) >= 100:
            raise BridgeError("该收件区已达到 100 条开放评论，待现有评论收束后继续投递")
        owner_only(api, target)
        if box.request(task) != request:
            raise BridgeError("问题在投递前已改变")
        # Commit the send intent first. A lost response must only be reconciled by
        # reading the provider. A blind second POST could create a duplicate.
        with db:
            sent = db.execute("UPDATE pages_outbox SET attempted=1 WHERE actor=? AND task=? AND attempted=0",
                              (box.actor, task)).rowcount
        if not sent:
            return "awaiting-publication-confirmation"
        try:
            api.call("manage_page_comment", {"action": "add", "page_id": target[0], "block_id": target[1], "body": body})
        except RetryableNonCommit:
            with db:
                db.execute("UPDATE pages_outbox SET attempted=0 WHERE actor=? AND task=?", (box.actor, task))
            raise
        source = snapshot(api, target)
        ref = anchor(source, target, body)
        if ref is None:
            return "awaiting-publication-confirmation"
    proof.bind(db, box, task, ref, source)
    return refresh_bound_task(api, db, box, task, target)


def outstanding(db, box):
    # Include incomplete delivery intents even after the worker consumed the request.
    tasks = {r[0] for r in db.execute("""SELECT task FROM pages_ticket WHERE actor=? AND mailbox=?
              AND message IS NOT NULL AND delivered_at IS NULL""", (box.actor, str(box.root.resolve())))}
    tasks.update(row[0] for row in db.execute("""SELECT t.task FROM pages_ticket t JOIN pages_outbox o USING(actor,task)
        LEFT JOIN pages_resolution r USING(actor,task) WHERE t.actor=? AND t.mailbox=?
        AND t.delivered_at IS NOT NULL AND COALESCE(r.done,0)=0""", (box.actor, str(box.root.resolve()))))
    tasks.update(path.stem for path in box.requests.glob("*.json"))
    tasks.update(row[0] for row in db.execute("""SELECT o.task FROM pages_observed_reply o
        JOIN pages_ticket t USING(actor,task) WHERE o.actor=? AND t.mailbox=?""", (box.actor, str(box.root.resolve()))))
    return tasks


def sweep(api, db, box, target):
    counts = {}
    for task in sorted(outstanding(db, box)):
        try:
            canonical_id(task)
            result = sync_task(api, db, box, task, target)
        except (ExpiredRequest, FileNotFoundError):
            result = "withdrawn-or-expired"
        except TransportError:
            raise
        except (proof.SourceError, BridgeError, MailboxError, OSError, ValueError, sqlite3.Error) as exc:
            # A bad task cannot hold up unrelated conversations. Do not log any account IDs or text.
            result = "needs-attention"
            if isinstance(exc, (proof.SourceError, BridgeError, MailboxError)):
                print(str(exc), file=sys.stderr)
        counts[result] = counts.get(result, 0) + 1
    return counts


def main(argv=None, *, enforce_experimental_flag=False):
    parser = argparse.ArgumentParser(
        description="[默认关闭的可选实验连接器 · 需设置 AVALON_ENABLE_EXPERIMENTAL_BRIDGES=1] " + (__doc__ or "")
    )
    parser.add_argument("--mailbox", type=Path)
    parser.add_argument("--private-dir", type=Path)
    parser.add_argument("--actor", default="dot")
    parser.add_argument("--from-ticket", help="复用机主已核对的专属页面、区块与账户")
    parser.add_argument("--page")
    parser.add_argument("--block")
    parser.add_argument("--owner")
    parser.add_argument("--proxy", action="store_true", help="使用 codex app-server proxy 连接现有 daemon")
    parser.add_argument("--interval", type=int, default=45)
    parser.add_argument("--message", help="原问题评论串里待机主核认的准确回复 ID")
    parser.add_argument("--review", help="机主独立确认后使用 describe-source 输出的核对值")
    parser.add_argument("mode", choices=("probe", "check", "once", "run", "describe-source", "confirm-source", "confirm-reply"))
    args = parser.parse_args(argv)
    if enforce_experimental_flag and not is_experimental_bridge_enabled():
        print(
            "Pages 实验性桥接属于默认关闭的可选实验连接器；如需在本机受控启用，请显式设置 AVALON_ENABLE_EXPERIMENTAL_BRIDGES=1",
            file=sys.stderr,
        )
        return 2
    source_mode = args.mode in {"describe-source", "confirm-source", "confirm-reply"}
    if source_mode and (not args.from_ticket or not args.message):
        parser.error("核对个人来源需要 --from-ticket 与 --message")
    if bool(args.review) != (args.mode in {"confirm-source", "confirm-reply"}) or bool(args.message) != source_mode:
        parser.error("--message 用于原生来源核对，--review 用于已由机主核认的来源或单条回信")
    if not 10 <= args.interval <= 3600:
        parser.error("轮询间隔须在 10 到 3600 秒之间")
    if args.mode != "probe" and (not args.mailbox or not args.private_dir):
        parser.error("请指定成员邮箱和机主独占的日志目录")
    try:
        if args.mode == "probe":
            with AppServer(args.proxy):
                print('{"pages_tools":4}')
            return 0
        box = Mailbox(args.mailbox, args.actor)
        with closing(proof.journal(args.private_dir, box, readonly=args.mode == "describe-source")) as db:
            if not source_mode:
                setup(db)
            explicit = (args.page, args.block, args.owner)
            if args.from_ticket and not any(explicit):
                row = proof.ticket(db, box, canonical_id(args.from_ticket))
                target = tuple(row[k] for k in ("page", "block", "owner"))
            elif not args.from_ticket and all(explicit):
                target = tuple(proof.ident(value) for value in explicit)
            else:
                parser.error("请选择 --from-ticket 或同时提供 --page、--block 与 --owner")
            if source_mode:
                with AppServer(args.proxy) as api:
                    owner_only(api, target)
                    result = proof.review_source(db, box, args.from_ticket, snapshot(api, target),
                                                 args.message, args.review, one_reply=args.mode == "confirm-reply")
                    print(json.dumps(result, ensure_ascii=False))
                return 0
            capability_failures = 0
            last_capability_error = None
            while True:
                wait_seconds = args.interval
                try:
                    if args.mode != "check" and not outstanding(db, box):
                        if args.mode == "once":
                            print("{}")
                            return 0
                        time.sleep(args.interval)
                        continue
                    with AppServer(args.proxy) as api:
                        capability_failures = 0
                        last_capability_error = None
                        if args.mode == "check":
                            owner_only(api, target)
                            snapshot(api, target)
                            print('{"status":"private-inbox-confirmed"}')
                            return 0
                        while True:
                            counts = sweep(api, db, box, target)
                            print(json.dumps(counts), flush=True)
                            if args.mode == "once":
                                return 2 if "needs-attention" in counts else 0
                            time.sleep(args.interval)
                except CapabilityUnavailableError as exc:
                    if args.mode != "run":
                        raise
                    capability_failures += 1
                    wait_seconds = max(args.interval, capability_backoff_seconds(capability_failures))
                    message = str(exc)
                    if message != last_capability_error:
                        print(f"{message}（将降频重试，当前等待 {wait_seconds} 秒）", file=sys.stderr, flush=True)
                        last_capability_error = message
                except (BridgeError, OSError) as exc:
                    if args.mode != "run":
                        raise
                    capability_failures = 0
                    last_capability_error = None
                    print(str(exc) if isinstance(exc, BridgeError) else "本机 Pages 连接中断", file=sys.stderr,
                          flush=True)
                time.sleep(wait_seconds)
    except (proof.SourceError, BridgeError, MailboxError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except (OSError, ValueError, sqlite3.Error):
        print("无法读取机主日志、成员邮箱或本机 Codex。", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main(enforce_experimental_flag=True))
