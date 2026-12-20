"""One synthetic Relaydesk task for the local personal Hermes. No gateway chat forwarding."""
import argparse
import json
import os
from pathlib import Path
import subprocess
from urllib import request
import uuid

from desk.worker import Catalog, Client, Heartbeat, Journal, NoRedirect, RemoteError, Worker, event, read_manifest, sha256
from desk.runtime import worker_owner
from desk.owner import installation_owner

ROOT = Path(__file__).resolve().parents[1]
URL = "http://127.0.0.1:8765"
TITLE = "Expert / Hermes · 独立身份验收"
DISPATCH = dict(target="expert", action="inspect", goal="读取测试项目版本", hint="relay-sample",
                context="只读版本核验", acceptance="返回版本及校验摘要", version="hermes-oneshot-v1")
LABEL = "个人 Hermes（单轮只读）"


def client_for(state, actor):
    token = (state / "tokens" / actor).read_text(encoding="utf-8").strip()
    client = Client(URL, token)
    client.opener = request.build_opener(request.ProxyHandler({}), NoRedirect())
    if client.call("/api/me")["id"] != actor:
        raise ValueError("本地凭证对应的身份不正确")
    return client


def dispatch(client, run_id):
    key = "expert-check-" + str(run_id)
    thread = client.call("/api/threads", {"key": key + "/thread", "scope": "demo", "title": TITLE})["id"]
    task = client.call(f"/api/threads/{thread}/tasks", {"key": key + "/task", **DISPATCH})["id"]
    return {"thread": thread, "task": task}


def uncertain(reason):
    return event("decision", reason + "。请核对此单的本地 Hermes 记录后决定是否关闭。", {
        "action": "product", "version": DISPATCH["version"], "adapter": LABEL, "blockers": reason})


def decode_result(completed, expected, *, journal=None):
    # All subprocess output is private until reduced to these fixed fields.
    try:
        rows = [json.loads(line) for line in completed.stdout.splitlines() if line.strip()]
        if any(not isinstance(row, dict) for row in rows):
            raise ValueError()
    except (ValueError, UnicodeError):
        return uncertain("Hermes 标准输出缺少可核对的结构化回执")
    result = [row for row in rows if row.get("type") == "result"]
    if len(result) != 1 or result[0] != rows[-1]:
        return uncertain("Hermes 未返回唯一的末尾 result 记录")
    final = result[0]
    session = final.get("session_id")
    if isinstance(session, str) and 0 < len(session) <= 256 and journal is not None:
        with journal:
            journal.execute("INSERT OR REPLACE INTO native_checks(task_id,returned) VALUES(?,?)",
                            (expected["task"], session))
    if completed.returncode or final.get("exit_code") != 0 or final.get("error"):
        reason = f"Hermes 回合失败（进程码 {completed.returncode}）"
        diagnostic = (str(final.get("error", "")) + str(final.get("text", "")) + completed.stderr).casefold()
        if (completed.returncode == 130 or final.get("exit_code") == 130
                or any(fragment in diagnostic for fragment in
                       ("gateway connection/read failed", "timed out", "interrupted", "detached"))):
            return uncertain("与 Hermes 网关的交互中断，已提交的回合状态待核对")
        for match, detail in (("unsupported gateway cli options", "本机网关拒绝会话启动参数"),
                              ("credentials or agent init failed", "个人配置凭证或模型初始化失败"),
                              ("401", "模型服务鉴权失败"), ("403", "服务拒绝访问"), ("429", "模型服务限流"),
                              ("503", "模型服务暂不可用"), ("connection refused", "连接被拒绝"),
                              ("gateway connection", "本机 Hermes 网关连接失败")):
            if match in diagnostic:
                reason += "，" + detail
                break
        return event("failed", reason, {"adapter": LABEL, "blockers": reason})
    if any(row.get("type") in {"tool_use", "tool_result"} for row in rows):
        return event("failed", "本次 Hermes 回合出现了工具调用，验收未通过。")
    if not isinstance(session, str) or not 0 < len(session) <= 256:
        return uncertain("Hermes 回执没有可关联的会话标识")
    try:
        reply = json.loads(final["text"])
    except (KeyError, TypeError, ValueError):
        reply = None
    if reply != expected:
        return event("failed", "Hermes 的结构化回复与本单标识或版本清单不匹配。")
    body = json.dumps(reply, ensure_ascii=False, indent=2) + "\n"
    conclusion = f"{reply['name']} 的版本为 {reply['version']}。"
    return event("succeeded", conclusion, {
        "adapter": LABEL, "project": reply["name"], "conclusion": conclusion, "blockers": "无",
        "session": "hermes-" + sha256(session.encode())[:16], "session_mode": "new",
        "verification": "个人 Hermes 的单轮 result 已核对名称、版本和本单标识，未观察到工具调用。",
        "artifact": "sha256:" + sha256(body.encode()), "artifact_name": "expert-result.json", "artifact_body": body,
    })


class Hermes:
    name = "hermes-personal"

    def inspect(self, project, job, db):
        name, version = read_manifest(project.path)
        expected = {"name": name, "version": version, "task": job["id"]}
        prompt = ("这是 Relaydesk 发给 Expert 的只读测试单。请从下面合成清单读出项目名与版本，并带上本单编号。"
                  "只输出一个合法 JSON 对象，字段为 name、version、task，值均为字符串。无需工具、Markdown 或说明。\n"
                  f"清单：{json.dumps({'name': name, 'version': version})}\n本单编号：{job['id']}")
        env = {k: os.environ[k] for k in ("HOME", "USER", "LOGNAME", "LANG", "XDG_RUNTIME_DIR",
                                           "DBUS_SESSION_BUS_ADDRESS") if k in os.environ}
        home = Path.home()
        env.update(PATH=f"{home}/.local/bin:/usr/local/bin:/usr/bin:/bin", HERMES_HOME=str(home / ".hermes"))
        cmd = [str(home / ".local/bin/hermes"), "-p", "default", "chat", "--query-file", "-", "--oneshot",
               "--format", "stream-json", "--source", "tool", "--ignore-rules", "--toolsets", "",
               "--max-turns", "1", "--in", str(project.path)]
        try:
            completed = subprocess.run(cmd, cwd=project.path, env=env, input=prompt, capture_output=True,
                                       text=True, encoding="utf-8", errors="replace", timeout=120)
        except subprocess.TimeoutExpired:
            return uncertain("Hermes 未在 120 秒内返回，执行结果待核对")
        except OSError:
            return event("failed", "无法启动个人 Hermes CLI，请核对本机安装状态。")
        return decode_result(completed, expected, journal=db)


class ExpertCheck(Worker):
    def running(self, task, job):
        self.send(task, event("running", "Expert 已定位合成项目，正在向个人 Hermes 提交测试单。",
                              {"adapter": LABEL, "project": job["alias"]}), per_lease=True)


def select_task(snapshot, task_id, owner):
    task = next((t for t in snapshot["tasks"] if t["id"] == task_id), None)
    if (snapshot["title"] != TITLE or snapshot["scope"] != "demo" or not task or task["actor"] != owner
            or any(task.get(k) != v for k, v in DISPATCH.items() if k != "action")
            or not (task["action"] == "inspect" or (task["action"] == "product" and task["started_at"]))):
        raise ValueError("指定帖子或任务与 Expert 合成验收单不符")
    return task


def receive(client, state, thread, task_id, *, owner="owner"):
    task = select_task(client.call("/api/threads/" + thread), task_id, owner)
    if task["status"] not in {"queued", "accepted", "running"}:
        return
    journal = Journal(state / "expert-check.sqlite", "expert", URL)
    try:
        with journal.exclusive() as owned:
            if not owned:
                raise RuntimeError("已有 Expert 验收进程正在工作")
            journal.reconcile(client)
            held = client.call(f"/api/tasks/{task_id}/claim", {"instance": journal.instance}).get("task")
            if not held:
                raise RuntimeError("指定任务尚有租约或不可领取，请稍后核对原帖")
            if held["id"] != task_id or held["target"] != "expert" or held["thread_id"] != thread:
                raise ValueError("中继返回的任务与指定验收单不符")
            worker = ExpertCheck(client, "expert", Catalog(ROOT / "fixtures/catalog.json"), journal, Hermes())
            with Heartbeat(client, held) as heartbeat:
                worker.process(held, heartbeat)
    finally:
        journal.db.close()


def verify(client, thread, task_id, *, owner="owner"):
    snapshot = client.call("/api/threads/" + thread)
    task = select_task(snapshot, task_id, owner)
    trail = [m for m in snapshot["messages"] if m["task_id"] == task_id]
    last = trail[-1]
    details = last["details"]
    kinds = [m["kind"] for m in trail]
    chain = (kinds[0] == "dispatch" and trail[0]["actor"] == owner and trail[0]["target"] == "expert"
             and all(m["actor"] == "expert" and m["target"] == owner and m["parent_id"] == previous["id"]
                     for previous, m in zip(trail, trail[1:])))
    name, version = read_manifest(ROOT / "fixtures/sample")
    artifact = details.get("artifact_body", "")
    passed = (chain and "accepted" in kinds and "running" in kinds and kinds[-1] == task["status"] == "succeeded"
              and details.get("adapter") == LABEL and details.get("artifact") == "sha256:" + sha256(artifact.encode())
              and json.loads(artifact) == {"name": name, "version": version, "task": task_id})
    return dict(thread=thread, task=task_id, status=task["status"], events=kinds, authors=[m["actor"] for m in trail],
                result=last["id"], session_ref=details.get("session"), conclusion=details.get("conclusion"),
                blockers=details.get("blockers"), finished_at=task["finished_at"], verified=passed)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--state", type=Path, default=ROOT / ".relay")
    actions = p.add_subparsers(dest="command", required=True)
    actions.add_parser("dispatch").add_argument("--run-id", default=None, type=uuid.UUID)
    for action in ("receive", "verify"):
        sub = actions.add_parser(action)
        sub.add_argument("thread", type=uuid.UUID)
        sub.add_argument("task", type=uuid.UUID)
    args = p.parse_args()
    try:
        owner = installation_owner(args.state)
        if args.command == "dispatch":
            result = dispatch(client_for(args.state, owner), args.run_id or "gateway-v1")
        else:
            thread, task_id = str(args.thread), str(args.task)
            client = client_for(args.state, "expert" if args.command == "receive" else owner)
            if args.command == "receive":
                with worker_owner("expert", client.url, client.token):
                    receive(client, args.state, thread, task_id, owner=owner)
            result = verify(client, thread, task_id, owner=owner)
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result.get("verified", True) else 1
    except (OSError, RuntimeError, RemoteError, ValueError) as error:
        p.exit(2, f"{error}\n")


if __name__ == "__main__":
    raise SystemExit(main())
