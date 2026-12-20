"""Run an isolated handoff with a synthetic recipient. No model or real accounts required."""
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
import tempfile
import threading
import time

from .admin import init
from .handoff_mcp import RelayMCPBridge
from .server import Relay


@contextmanager
def sample():
    """Each run has new identities, a random loopback port and a disposable ledger."""
    with tempfile.TemporaryDirectory(prefix="avalon-sample-") as folder:
        state = init(Path(folder) / ".relay", seed_demo=True)
        relay = Relay(("127.0.0.1", 0), state, enable_peer_runtime=False, enable_udp_discovery=False)
        # No community account connection or issue creation on the demo relay.
        relay.community.repo = relay.community.client = ""
        url = f"http://127.0.0.1:{relay.server_port}"
        thread = threading.Thread(target=relay.serve_forever, daemon=True)
        thread.start()
        try:
            def bridge(actor):
                local = (state / "tokens" / actor).read_text(encoding="utf-8").strip()
                return RelayMCPBridge(url, local, actor)

            sender, receiver = bridge("backend"), bridge("frontend")
            packet = sender.call("handoff_create", {
                "to_actor": "frontend", "project": "Atlas",
                "goal": "【演示】修复窄屏按钮错位。示例接手方只确认收到指引，不运行命令、不修改文件。",
                "gave": [{"kind": "status", "summary": "用虚构订单即可复现，接口返回正常。"},
                         {"kind": "files", "summary": "检查详情页工具栏的布局。", "ref": "ui/detail.css"}],
                "withheld": [{"item": "真实订单", "reason": "合成数据足够复现。"}],
                "next_steps": ["明确复现条件和允许修改的范围"], "key": "sample-atlas",
            })
            item = receiver.call("handoff_take", {"handoff_id": packet["id"]})
            with relay.event_bus.subscribe(actor="frontend", is_owner=False,
                                           event_types=["handoff.updated"]) as events:
                yield url, state, receiver, item, events
        finally:
            relay.shutdown()
            relay.server_close()
            thread.join()


def read_sample(receiver, item):
    """Only called by the isolated simulator for the handoff it created."""
    args = {"handoff_id": item["id"]}
    current = receiver.call("handoff_read", args)
    if current["status"] != "taken":
        return False
    pending = [n for n in current["guidance"] if not n["acknowledged_at"]]
    if pending:
        if datetime.fromisoformat(item["lease_until"]).timestamp() - datetime.now(timezone.utc).timestamp() < 5:
            item.update(receiver.call("handoff_take", args))
        for note in pending:
            receiver.call("handoff_ack_guidance", {**args, "note_id": note["id"], "lease": item["lease"]})
    return True


def main():
    with sample() as (url, state, receiver, item, events):
        print(f"本地模拟演示 / Local simulation    {url}/", flush=True)
        print('在另一个终端查看本次演示口令 / Run in a second terminal', flush=True)
        print(f'python -m desk.admin login --state "{state}"', flush=True)
        print("打开 Atlas 交接单的执行窗口。仅使用示例数据。Ctrl+C 退出。", flush=True)
        while True:
            event = events.get(timeout=1)
            if not event or event["data"].get("actor") == receiver.actor:
                continue
            if event["data"].get("id") != item["id"]:
                continue
            time.sleep(1)  # Make the pending state visible during the walkthrough.
            if not read_sample(receiver, item):
                break


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
