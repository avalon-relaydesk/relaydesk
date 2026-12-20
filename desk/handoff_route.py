"""Resolve a handoff using this machine's authorized project catalog and Codex metadata."""
import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import unicodedata

from . import chat_window, codex_reader, owner_chat
from .cloud_actor import canonical_id, read_json
from .worker import Catalog


class Undecided(ValueError):
    """Local evidence does not identify one project, repository, or session."""


def mentions(text, name):
    """Compare local labels literally, including Chinese labels in unspaced text."""
    label = unicodedata.normalize("NFKC", name).casefold().strip()
    if not label:
        return False
    left = r"(?<![a-z0-9_])" if label[0].isascii() and label[0].isalnum() else ""
    right = r"(?![a-z0-9_])" if label[-1].isascii() and label[-1].isalnum() else ""
    return bool(re.search(left + re.escape(label) + right, text))


def select_project(catalog, scope, text, bound_session, *, only_binding=False):
    matches = []
    other_scope_match = False
    for project in catalog.projects:
        names = [name for name in (project.alias, *project.hints) if mentions(text, name)]
        if names and project.scope == scope:
            matches.append((project, names))
        elif names:
            other_scope_match = True
    if not matches:
        explicit_location = re.search(r"(?:^|[\s（(=：:])(?:[a-z]:[\\/]|/\w|\\\\)"
                                      r"|(?:https?://(?:github\.com|gitlab\.com)/|git@)\S+", text)
        if bound_session and only_binding and not other_scope_match and not explicit_location:
            # A short conversational reply need not repeat the project name. The
            # sole post binding and an explicit local project pin must agree.
            pinned = [p for p in catalog.projects if p.scope == scope and p.codex_session == bound_session]
            if len(pinned) == 1:
                return pinned[0], [], local_thread(pinned[0], bound_session)
        raise Undecided("任务没有匹配到该范围内已登记的项目名称或线索")
    if len(matches) == 1:
        project, names = matches[0]
        return project, names, None
    labels = {frozenset(unicodedata.normalize("NFKC", n).casefold() for n in names) for _, names in matches}
    if len(labels) == 1 and bound_session:
        thread = native_thread(matches[0][0].path, bound_session)
        owners = [(p, names) for p, names in matches if codex_reader.same_project(thread["cwd"], p.path)]
        if len(owners) == 1:
            project, names = owners[0]
            return project, names, thread
    raise Undecided("任务同时指向多个本机项目：" + "、".join(p.alias for p, _ in matches))


def repository(directory):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    proc = subprocess.run(
        ["git", "-C", str(directory), "rev-parse", "--show-toplevel"], env=env,
        capture_output=True, timeout=10, check=False,
    )
    if proc.returncode:
        raise Undecided("本机所选项目没有可核实的 Git 工作树")
    root = Path(os.fsdecode(proc.stdout.rstrip(b"\r\n"))).resolve(strict=True)
    if not directory.is_relative_to(root):
        raise Undecided("Git 返回的工作树不包含所选项目")
    return root


def post_bindings(post, state, home, scope):
    """Read hashes from the same local binding used by owner_chat or chat_window."""
    if home:
        path = home / "chat-window.sqlite"
        fingerprint = chat_window.digest
        device = read_json(home / "device.json", 4096)
        if device.get("scope") != scope:
            raise Undecided("本机保存的设备授权范围与所选范围不符或尚未续接")
    else:
        path = state / "owner-chats" / "bindings.sqlite"
        def fingerprint(session):
            return owner_chat.digest(["owner-chat", session])
    if not path.is_file():
        return set(), fingerprint
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        if home:
            row = db.execute("SELECT window,device,post FROM binding WHERE slot=1").fetchone()
            if not row:
                return set(), fingerprint
            key = device.get("device")
            if not isinstance(key, str) or not key or row[1] != chat_window.digest(key):
                raise Undecided("本机窗口绑定的设备已变更")
            if row[2] != post:
                raise Undecided("本机成员窗口已绑定到另一个原帖")
            return {row[0]}, fingerprint
        rows = db.execute("SELECT chat FROM bindings WHERE thread=?", (post,)).fetchall()
        return {r[0] for r in rows}, fingerprint


def native_thread(directory, session):
    canonical_id(session)
    result = codex_reader._rpc(directory, "thread/read", {"threadId": session, "includeTurns": False})
    thread = result.get("result", {}).get("thread", {})
    if (thread.get("id") != session or not thread.get("cwd") or thread.get("ephemeral") or thread.get("archived")):
        raise Undecided("无法核实该本机会话的标识和目录")
    return thread


def local_thread(project, session):
    thread = native_thread(project.path, session)
    if not codex_reader.same_project(thread["cwd"], project.path):
        raise Undecided("原生会话的目录与所选本机项目不同")
    return thread


def project_threads(directory):
    params = {"cwd": str(directory), "archived": False, "limit": 100,
              "sourceKinds": ["cli", "vscode", "appServer", "exec"]}
    candidates, cursors = {}, set()
    while True:
        page = codex_reader._rpc(directory, "thread/list", params.copy()).get("result", {})
        if not isinstance(page.get("data"), list):
            raise Undecided("本机 Codex 未返回完整的项目会话清单")
        for thread in page["data"]:
            if (not thread.get("ephemeral") and not thread.get("archived")
                    and codex_reader.same_project(thread.get("cwd"), directory)):
                candidates[canonical_id(thread.get("id"))] = thread
        cursor = page.get("nextCursor")
        if cursor is None:
            return list(candidates.values())
        if not isinstance(cursor, str) or not cursor or cursor in cursors:
            raise Undecided("项目会话清单的分页无法核实")
        cursors.add(cursor)
        params["cursor"] = cursor


def select_thread(project, text, current_bound, bound, fingerprint):
    if current_bound:
        thread = native_thread(project.path, current_bound)
        if codex_reader.same_project(thread["cwd"], project.path):
            return thread, "current-chat-bound-to-post"
    if project.codex_session:
        return local_thread(project, project.codex_session), "catalog-session"

    candidates = project_threads(project.path)
    matches = [t for t in candidates if fingerprint(t["id"]) in bound]
    source = "chat-bound-to-post"
    if not matches:
        matches = [t for t in candidates if t.get("name") and mentions(text, t["name"])]
        source = "chat-title"
        if not matches and len(candidates) == 1:
            matches, source = candidates, "only-project-chat"
    if len(matches) != 1:
        raise Undecided("无法在所选项目唯一确定接收会话，请核对原帖绑定或指定本机会话")
    return local_thread(project, matches[0]["id"]), source


def route(catalog, scope, task, post, state, home=None):
    canonical_id(post)
    if not task.strip() or len(task) > 16384:
        raise ValueError("请输入 1 至 16384 字的交接任务")
    text = unicodedata.normalize("NFKC", task).casefold()
    bound, fingerprint = post_bindings(post, state, home, scope)
    current = os.environ.get("CODEX_THREAD_ID")
    current_bound = current if current and fingerprint(current) in bound else None
    # A login service has no caller chat. Its local catalog and the original
    # post binding must agree before a stored session can disambiguate checkouts.
    known = {p.codex_session for p in catalog.projects if p.scope == scope
             and p.codex_session and fingerprint(p.codex_session) in bound}
    bound_session = current_bound or (next(iter(known)) if len(known) == 1 else None)
    project, names, thread = select_project(catalog, scope, text, bound_session, only_binding=len(bound) == 1)
    directory = project.path.resolve(strict=True)
    repo = repository(directory)
    if thread:
        source = "current-chat-bound-to-post" if current_bound else "registered-chat-bound-to-post"
    else:
        thread, source = select_thread(project, text, current_bound, bound, fingerprint)
    return {"status": "selected", "post": post, "scope": scope, "project": project.alias,
            "matched": names, "project_dir": str(directory), "repo_root": str(repo),
            "session": thread["id"], "session_source": source, "title": thread.get("name"),
            "current_chat": thread["id"] == os.environ.get("CODEX_THREAD_ID")}


def checked_route(catalog, scope, task, post, state=None, home=None):
    try:
        return route(catalog, scope, task, post, state, home)
    except (Undecided, codex_reader.CodexReadError, codex_reader.CodexOutcomeUnknown) as exc:
        return {"status": "needs-context", "reason": str(exc)}
    except (OSError, sqlite3.Error, subprocess.SubprocessError):
        return {"status": "needs-context", "reason": "无法读取或核实该本机项目、仓库或会话绑定"}


def attach_routes(result, catalog_path, home):
    catalog = Catalog(catalog_path)
    scope = read_json(home / "device.json", 4096).get("scope")
    for request in result["requests"]:
        if isinstance(scope, str) and scope:
            request["local_route"] = checked_route(catalog, scope, request["prompt"], result["post"], home=home)
        else:
            request["local_route"] = {"status": "needs-context", "reason": "请用新版接单进程续接以取得成员项目范围"}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--catalog", type=Path, required=True, help="本机授权的项目目录表")
    parser.add_argument("--scope", required=True)
    parser.add_argument("--post", required=True)
    paths = parser.add_mutually_exclusive_group()
    paths.add_argument("--state", type=Path, default=owner_chat.STATE, help="Linux 机主状态目录")
    paths.add_argument("--home", type=Path, help="本机接单设备目录")
    args = parser.parse_args(argv)
    try:
        result = checked_route(Catalog(args.catalog), args.scope, sys.stdin.read(16385),
                               args.post, args.state, args.home)
    except (ValueError, OSError, sqlite3.Error, subprocess.SubprocessError, KeyError, TypeError) as exc:
        parser.exit(2, f"无法核实本机交接配置：{exc}\n")
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["status"] == "selected" else 2


if __name__ == "__main__":
    raise SystemExit(main())
