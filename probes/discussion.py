"""Run an isolated three-turn consultation through the real HTTP and worker entry points."""
import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading

from desk.admin import init
from desk.server import Relay
from desk.worker import Client

ROOT = Path(__file__).resolve().parents[1]


def run(real):
    with ExitStack() as stack:
        directory = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="relay-consult-")))
        state = init(directory / "state", seed_demo=True)
        relay = Relay(("127.0.0.1", 0), state, enable_peer_runtime=False, enable_udp_discovery=False)
        thread = threading.Thread(target=relay.serve_forever, daemon=True)
        thread.start()
        stack.callback(thread.join)
        stack.callback(relay.server_close)
        stack.callback(relay.shutdown)
        url = f"http://127.0.0.1:{relay.server_port}"
        owner = Client(url, (state / "tokens/owner").read_text().strip())
        thread_id = owner.call("/api/threads", {"key": "thread", "title": "接口版本会商", "scope": "demo"})["id"]
        path = f"/api/threads/{thread_id}"
        task = owner.call(path + "/tasks", {"key": "one-request", "peer": "expert", "target": "backend",
            "hint": "relay-sample", "goal": "核对发布清单和客户端所需的接口版本",
            "context": "两位成员各自持有一份公开测试材料，请互相询问后汇总。",
            "acceptance": "给出服务端版本和客户端所需版本以及是否相容。", "action": "inspect", "version": "v1"})["id"]
        for actor, public_note in (("backend", "合成服务端已发布的接口版本是 0.1.0；客户端要求请询问对方。"),
                                   ("expert", "合成客户端需要 0.2.0 或更高版本的接口。")):
            project = directory / actor
            project.mkdir()
            (project / "brief.txt").write_text(public_note, encoding="utf-8")
            (project / "relay-fixture.json").write_text(json.dumps(
                {"name": "relay-sample", "version": "0.1.0" if actor == "backend" else "0.2.0"}))
            (project / "catalog.json").write_text(json.dumps({"projects": [{"scope": "demo",
                "alias": "relay-sample", "path": ".", "discussion_files": ["brief.txt"]}]}))
        for actor in ("backend", "expert", "backend"):
            adapter = ({"backend": "codex", "expert": "hermes"}[actor] if real else "fixture")
            env = dict(os.environ, XDG_STATE_HOME=str(directory / "locks"))
            subprocess.run([sys.executable, "-m", "desk.worker", "--once", "--url", url, "--agent", actor,
                            "--adapter", adapter, "--journal", str(directory / (actor + ".sqlite")),
                            "--catalog", str(directory / actor / "catalog.json"), "--token-file",
                            str(state / "tokens" / actor)], env=env, cwd=ROOT, check=True, timeout=210)
        view = owner.call(path)
        root = next(t for t in view["tasks"] if t["id"] == task)
        turns = [{k: m[k] for k in ("id", "actor", "text", "at", "kind")} for m in view["messages"]
                 if m["kind"] in ("succeeded", "failed", "decision")]
        print(json.dumps(dict(mode="native" if real else "fixture", thread=thread_id, task=task,
                              status=root["status"], started=root["enqueued_at"], turns=turns), ensure_ascii=False))
        return root["status"] == "succeeded" and [m["actor"] for m in turns] == ["backend", "expert", "backend"]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--real", action="store_true", help="使用已登录的本机 Codex 和个人 Hermes，调用真实模型")
    raise SystemExit(0 if run(parser.parse_args().real) else 1)
