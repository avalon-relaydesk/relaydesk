"""Launch a local relay, an outbound backend worker, and one repeatable sample thread."""
import argparse
from pathlib import Path
import subprocess
import sys
import threading

from .owner import installation_owner
from .admin import init
from .server import Relay
from .worker import Client

ROOT = Path(__file__).resolve().parents[1]


def seed(client):
    thread = client.call("/api/threads", {
        "title": "核对测试项目版本", "scope": "demo", "key": "demo-v1-thread"})
    client.call(f"/api/threads/{thread['id']}/tasks", {
        "key": "demo-v1-version", "target": "backend", "goal": "读取测试项目版本",
        "hint": "relay-sample", "context": "只读版本核验", "acceptance": "返回版本及校验摘要",
        "action": "inspect", "version": "v1"})
    return thread["id"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, default=Path(".relay"))
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--adapter", choices=("fixture", "codex"), default="fixture")
    args = parser.parse_args()
    state = init(args.state.resolve(), seed_demo=True)
    relay = Relay(("127.0.0.1", args.port), state)
    url = f"http://127.0.0.1:{relay.server_port}"
    server = threading.Thread(target=relay.serve_forever, daemon=True)
    server.start()
    try:
        client = Client(url, (state / "tokens" / installation_owner(state)).read_text().strip())
        seed(client)
        worker = [sys.executable, "-m", "desk.worker", "--agent", "backend", "--url", url,
                  "--token-file", str(state / "tokens" / "backend"), "--catalog", str(ROOT / "fixtures/catalog.json"),
                  "--journal", str(state / "backend.sqlite"), "--adapter", args.adapter]
        with subprocess.Popen(worker, cwd=ROOT) as proc:
            try:
                print(f"打开 {url}/  ·  backend 适配器 {args.adapter}", flush=True)
                print(f"登录口令在本机文件 {state}/tokens/{installation_owner(state)} （仅用于本地开发）。", flush=True)
                return proc.wait()
            except KeyboardInterrupt:
                proc.terminate()
                proc.wait()
                return 0
    finally:
        relay.shutdown()
        relay.server_close()
        server.join()


if __name__ == "__main__":
    raise SystemExit(main())
