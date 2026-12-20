"""SIGKILL the real relay and two workers at distinct delivery boundaries (Linux, isolated state)."""
from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid

from desk.admin import init
from desk.fs_compat import terminate_pid_tree, terminate_process_tree
from desk.service import ROOT, command
from desk.worker import Client, RemoteError


def stamp():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def wait_for(description, check, timeout=55):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            result = check()
            if result:
                return result
        except (RemoteError, FileNotFoundError):
            pass
        time.sleep(.1)
    raise RuntimeError("等待超时：" + description)


def setup(tmp):
    state = init(tmp / "state", seed_demo=True)
    projects = []
    for label in ("unknown", "ready"):
        path = tmp / label
        path.mkdir()
        (path / "relay-fixture.json").write_text('{"name":"sample","version":"0.1.0"}', encoding="ascii")
        projects.append(dict(scope="demo", alias=label, path=label))
    catalog = tmp / "catalog.json"
    catalog.write_text(json.dumps({"projects": projects}), encoding="ascii")
    # Count actual adapter invocations independently of the worker journal. Stand in for a
    # model only at the executable boundary so the real worker, HTTP and SQLite paths run.
    stub_body = '''
import json, os, time, uuid
from pathlib import Path
with Path("invocations").open("a", encoding="utf-8") as log:
    log.write("invoked\\n")
    log.flush()
    os.fsync(log.fileno())
while not Path("finish").exists():
    time.sleep(.025)
for event in ({"type": "thread.started", "thread_id": str(uuid.uuid4())},
              {"type": "item.completed", "item": {"type": "agent_message", "text": '{"version":"0.1.0"}'}},
              {"type": "turn.completed"}):
    print(json.dumps(event))
'''
    if os.name == "nt":
        stub_py = tmp / "synthetic_codex.py"
        stub_py.write_text(stub_body.lstrip(), encoding="utf-8")
        stub = tmp / "synthetic-codex.cmd"
        stub.write_text(f'@echo off\r\n"{sys.executable}" "{stub_py}" %*\r\n', encoding="utf-8")
    else:
        stub = tmp / "synthetic-codex"
        stub.write_text(f"#!{sys.executable}\n" + stub_body, encoding="utf-8")
        stub.chmod(0o700)
    return state, catalog, stub


def phase(state, journal, task):
    with closing(sqlite3.connect(state / journal)) as db:
        return db.execute("SELECT phase FROM jobs WHERE id=?", (task,)).fetchone()[0]


def dispatch(user, actor, label):
    thread = user.call("/api/threads", dict(title=label, scope="demo", key=uuid.uuid4().hex))["id"]
    task = user.call(f"/api/threads/{thread}/tasks", dict(target=actor, goal="读取测试项目版本",
                     hint=label, context="只读版本核验", acceptance="返回版本及校验摘要", action="inspect",
                     version="v1", key=uuid.uuid4().hex))["id"]
    return thread, task


def snapshot(user, thread, status):
    view = user.call("/api/threads/" + thread)
    return view if view["tasks"][0]["status"] == status else None


def check(proc, state, tmp, port, env):
    url = f"http://127.0.0.1:{port}"
    user = Client(url, (state / "tokens/owner").read_text(encoding="utf-8-sig").strip())
    wait_for("中继启动", lambda: user.call("/api/me"))
    tasks = {label: dispatch(user, actor, label) for label, actor in (("unknown", "backend"), ("ready", "expert"))}
    wait_for("两个适配器均已执行", lambda: all((tmp / label / "invocations").exists() for label in tasks))
    duplicate = subprocess.run(command("desk.worker", "--once", "--agent", "backend", "--url", url,
                               "--token-file", state / "tokens/backend", "--journal", state / "other.sqlite",
                               "--catalog", tmp / "catalog.json"), env=env, cwd=ROOT, capture_output=True, timeout=8)
    dup_stderr = duplicate.stderr.decode("utf-8", errors="replace")
    if (duplicate.returncode != 2 or "同一身份或常驻实例已在运行" not in dup_stderr
            or (state / "other.sqlite").exists()):
        raise RuntimeError("第二个日志未触发身份锁")
    # An independent account has a separate OS lock directory. Only the relay can reject it.
    other_env = env | {"XDG_STATE_HOME": str(tmp / "other-account")}
    if os.name == "nt":
        other_env["LOCALAPPDATA"] = str(tmp / "other-account")
    other_machine = subprocess.run(command("desk.worker", "--once", "--agent", "backend", "--url", url,
                                   "--token-file", state / "tokens/backend", "--journal", tmp / "new-machine.sqlite",
                                   "--catalog", tmp / "catalog.json"), cwd=ROOT, capture_output=True, timeout=8,
                                   env=other_env)
    if other_machine.returncode != 1 or b"HTTP 403" not in other_machine.stderr:
        raise RuntimeError("中继未拒绝持不同日志的同身份客户端")
    if phase(state, "backend.sqlite", tasks["unknown"][1]) != "executing":
        raise RuntimeError("未观测到执行中断点")
    with closing(sqlite3.connect(state / "central.sqlite")) as db:
        # Hold the central write transaction so a locally durable receipt cannot be submitted yet.
        db.execute("BEGIN IMMEDIATE")
        (tmp / "ready/finish").touch()
        wait_for("回执已落盘", lambda: phase(state, "expert-check.sqlite", tasks["ready"][1]) == "ready", timeout=6)
        log = (tmp / "supervisor.log").read_text(encoding="utf-8", errors="replace")
        pids = {name: int(pid) for name, pid in re.findall(r"^(relay|backend|expert) pid=(\d+) started$", log, re.M)}
        if set(pids) != {"relay", "backend", "expert"} or proc.poll() is not None:
            raise RuntimeError("未确认私有测试栈进程")
        for name in ("backend", "expert", "relay"):
            terminate_pid_tree(pids[name], force=True)
        killed_at = stamp()
    recovered = wait_for("待人核对", lambda: snapshot(user, tasks["unknown"][0], "decision"))
    receipt = wait_for("已有回执补发", lambda: snapshot(user, tasks["ready"][0], "succeeded"))
    pending = recovered["tasks"][0]
    if pending["action"] != "product" or pending["version"] != "v1":
        raise RuntimeError("待决策动作或版本与中断任务不符")
    user.call(f"/api/tasks/{pending['id']}/decision", dict(action="product", version="v1", approve=True,
                                                        key=uuid.uuid4().hex))
    closed = wait_for("记录模拟用户关闭未知结果", lambda: snapshot(user, tasks["unknown"][0], "failed"))
    report = dict(sigkill_at=killed_at, old_pids=pids, duplicate_worker_exit=duplicate.returncode,
                  other_machine_claim=403, cases={})
    for label, view in (("unknown", closed), ("ready", receipt)):
        task = view["tasks"][0]
        terminal = [m for m in view["messages"] if m["kind"] in ("succeeded", "failed")]
        calls = len((tmp / label / "invocations").read_text(encoding="utf-8").splitlines())
        if len(terminal) != 1 or calls != 1 or (label == "ready" and not any(
                "补发已有回执" in m["text"] for m in view["messages"])):
            raise RuntimeError("执行次数、终态数或补发记录未通过")
        report["cases"][label] = dict(thread=tasks[label][0], task=task["id"], event=terminal[0]["id"],
                                     executions=calls, terminal_events=len(terminal), status=task["status"],
                                     claimed_at=task["claimed_at"], finished_at=task["finished_at"],
                                     events=[m["kind"] for m in view["messages"]])
    return report


def main():
    with tempfile.TemporaryDirectory(prefix="relaydesk-crash-") as directory:
        tmp = Path(directory)
        state, catalog, stub = setup(tmp)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        env = dict(
            os.environ,
            XDG_STATE_HOME=str(tmp / "local-state"),
            RELAY_CODEX_EXE=str(stub),
            PYTHONUTF8="1",
        )
        if os.name == "nt":
            env["LOCALAPPDATA"] = str(tmp / "local-state")
        argv = command("desk.service", "run", "--state", state, "--catalog", catalog, "--port", port,
                       "--worker", "backend=codex", "--worker", "expert=codex")
        with (tmp / "supervisor.log").open("w", encoding="utf-8") as log, subprocess.Popen(
                argv, cwd=ROOT, env=env, stdout=log, stderr=log) as proc:
            try:
                report = check(proc, state, tmp, port, env)
            finally:
                terminate_process_tree(proc, force=True)
                try:
                    proc.wait(timeout=12)
                except subprocess.TimeoutExpired:
                    pass
        print(json.dumps(report, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
