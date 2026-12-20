"""Exercise a temporary loopback relay and independent CLI worker processes.

Run in the repository with python3 -m probes.roundtrip. Pass --linux-adapter
codex for two real, read-only Codex turns using the installed CLI and login.
Only synthetic files and a summary of public thread fields enter the trace.
"""
import argparse
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import uuid

from desk.admin import init
from desk.server import Relay
from desk.worker import Client


ROOT = Path(__file__).resolve().parents[1]


def node(base, agent):
    local = base / agent
    project = local / "sample"
    project.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(project)], check=True)
    (local / "catalog.json").write_text(json.dumps({"projects": [
        {"scope": "demo", "alias": "relay-sample", "path": "sample", "hints": ["示例仓库"]}
    ]}), encoding="utf-8")
    return local


def milliseconds(start, stop):
    if not start or not stop:
        return None
    return round((datetime.fromisoformat(stop.replace("Z", "+00:00"))
                  - datetime.fromisoformat(start.replace("Z", "+00:00"))).total_seconds() * 1000, 1)


def run_job(client, thread, state, agent, local, adapter, version):
    fixture = {"name": "relay-sample", "version": version}
    data = json.dumps(fixture, ensure_ascii=False, indent=2) + "\n"
    (local / "sample" / "relay-fixture.json").write_bytes(data.encode())
    task_id = client.call(thread + "/tasks", {
        "key": str(uuid.uuid4()), "target": agent, "action": "inspect", "version": "v1",
        "goal": "读取测试项目版本", "hint": "示例仓库", "context": "只读版本核验",
        "acceptance": "返回版本及校验摘要",
    })["id"]
    queued = [t for t in client.call(thread)["tasks"] if t["id"] == task_id][0]
    if queued["status"] != "queued" or queued["claimed_at"] is not None:
        raise RuntimeError("worker took task before its startup")
    command = [
        sys.executable, "-m", "desk.worker", "--once", "--adapter", adapter,
        "--agent", agent, "--url", client.url, "--token-file", str(state / "tokens" / agent),
        "--journal", str(local / "worker.sqlite"), "--catalog", str(local / "catalog.json"),
    ]
    proc = subprocess.run(command, cwd=ROOT, timeout=215, capture_output=True)
    snapshot = client.call(thread)
    published = json.dumps(snapshot, ensure_ascii=False)
    if str(local.parent) in published or (state / "tokens" / agent).read_text(encoding="utf-8-sig").strip() in published:
        raise RuntimeError("private worker data appeared in relay thread")
    task = next(t for t in snapshot["tasks"] if t["id"] == task_id)
    trail = [m for m in snapshot["messages"] if m["task_id"] == task_id]
    last = trail[-1]
    result = last["details"]
    expected = "sha256:" + hashlib.sha256(data.encode()).hexdigest()
    kinds = [m["kind"] for m in trail]
    body = result.get("artifact_body", "")
    good = (
        proc.returncode == 0 and task["status"] == "succeeded"
        and kinds == ["dispatch", "accepted", "running", "succeeded"]
        and [m["actor"] for m in trail] == ["owner", agent, agent, agent]
        and all(m["parent_id"] == p["id"] for p, m in zip(trail, trail[1:]))
        and body == data and result.get("artifact") == expected
        and result.get("conclusion") == f"relay-sample 的版本为 {version}。"
    )
    trace = dict(agent=agent, adapter=adapter, task_id=task_id, status=task["status"],
                 observed_offline_queue=True, cli_exit=proc.returncode, kinds=kinds,
                 conclusion=result.get("conclusion", last["text"]), artifact=result.get("artifact"),
                 session_mode=result.get("session_mode"), passed=good)
    for field in ("enqueued_at", "claimed_at", "started_at", "finished_at"):
        trace[field] = task[field]
    trace["queue_ms"] = milliseconds(task["enqueued_at"], task["claimed_at"])
    trace["prepare_ms"] = milliseconds(task["claimed_at"], task["started_at"])
    trace["run_ms"] = milliseconds(task["started_at"], task["finished_at"])
    print(json.dumps(trace, ensure_ascii=False), flush=True)
    return good, result


def probe(linux_adapter, verify_metadata=False):
    with tempfile.TemporaryDirectory(prefix="relaydesk-wire-") as tmp:
        base = Path(tmp)
        state = init(base / "relay", seed_demo=True)
        backend = node(base, "backend")
        frontend = node(base, "frontend")
        with Relay(("127.0.0.1", 0), state, enable_peer_runtime=False, enable_udp_discovery=False) as relay:
            serving = threading.Thread(target=relay.serve_forever, daemon=True)
            serving.start()
            try:
                user = Client(f"http://127.0.0.1:{relay.server_port}",
                              (state / "tokens" / "owner").read_text(encoding="utf-8-sig").strip())
                thread_id = user.call("/api/threads", {
                    "title": "新建与续接 · 本机 HTTP 联调", "scope": "demo", "key": "open",
                })["id"]
                thread = "/api/threads/" + thread_id
                print(json.dumps({"thread_id": thread_id, "utc": datetime.now(timezone.utc).isoformat(),
                                  "transport": "loopback-http", "linux_adapter": linux_adapter}), flush=True)
                linux_ok, first = run_job(user, thread, state, "backend", backend, linux_adapter, "0.1.0")
                # A client can validate the second agent even when the model is unavailable.
                front_ok, _ = run_job(user, thread, state, "frontend", frontend, "fixture", "2.0.0")
                if not linux_ok:
                    print("linux_resume=skipped first_turn_unsuccessful", flush=True)
                    return False
                second_ok, second = run_job(user, thread, state, "backend", backend, linux_adapter, "0.1.1")
                with closing(sqlite3.connect(backend / "worker.sqlite")) as journal:
                    rows = journal.execute(
                        "SELECT s.provider_id, count(*) FROM turns t JOIN sessions s ON s.id=t.session "
                        "GROUP BY s.id"
                    ).fetchall()
                same = (second_ok and first.get("session") == second.get("session")
                        and first.get("session_mode") == "new" and second.get("session_mode") == "resume"
                        and len(rows) == 1 and rows[0][1] == 2)
                provider = same and linux_adapter == "codex" and bool(rows[0][0])
                print(json.dumps({"same_local_session_two_turns": same, "two_turns_bound_to_provider": provider,
                                  "independent_frontend_process_verified": front_ok}), flush=True)
                if verify_metadata and provider:
                    from desk.codex_reader import session_belongs_to
                    provider_id = rows[0][0]
                    metadata = {
                        "matches_original_cwd": session_belongs_to(backend / "sample", provider_id),
                        "rejects_other_cwd": not session_belongs_to(frontend / "sample", provider_id),
                        "rejects_absent_uuid": not session_belongs_to(backend / "sample", str(uuid.uuid4())),
                    }
                    print(json.dumps(metadata), flush=True)
                    if not all(metadata.values()):
                        return False
                return front_ok and same and (provider or linux_adapter == "fixture")
            finally:
                relay.shutdown()
                serving.join()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--linux-adapter", choices=["fixture", "codex"], default="fixture")
    parser.add_argument("--verify-metadata", action="store_true",
                        help="Also query the synthetic thread via local App Server after the two Codex turns")
    args = parser.parse_args()
    if args.verify_metadata and args.linux_adapter != "codex":
        parser.error("--verify-metadata requires --linux-adapter codex")
    raise SystemExit(0 if probe(args.linux_adapter, args.verify_metadata) else 1)
