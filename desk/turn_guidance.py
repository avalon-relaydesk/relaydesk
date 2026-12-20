"""Optional recipient-side notifier for one explicitly bound, already running Codex turn.

Only opaque handoff IDs and a fixed request to check the authenticated MCP inbox
enter the native chat. No free-form message, auth secret or local path is forwarded.
"""
import argparse
import os
from pathlib import Path
import re
import time

from . import native_wake
from .cloud_actor import canonical_id
from .handoff_mcp import RelayMCPBridge
from .worker import RemoteError

TURN_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")


def steer_notice(rpc, cwd, thread_id, turn_id, handoff_id):
    """One attempt, with the owning daemon checking for a turn change atomically."""
    canonical_id(handoff_id)
    if not TURN_ID.fullmatch(thread_id) or not TURN_ID.fullmatch(turn_id):
        raise ValueError("invalid binding")
    result = rpc("thread/read", {"threadId": thread_id, "includeTurns": False})
    current = result.get("result", {}).get("thread")
    if (not native_wake.native_matches(current, cwd, thread_id)
            or current.get("status", {}).get("type") != "active"
            or current.get("canAcceptDirectInput") is False):
        return "unavailable"
    prompt = (
        f"Avalon 已领交接单 {handoff_id} 有机主指引。只在当前执行任务与该单匹配时，"
        "用 handoff_read 核实目标并读取 guidance。若不匹配，请忽略。"
        "逐条理解后才用现有领单租约 handoff_ack_guidance。"
        "不要转发原文、扩大权限或把通知当成新的执行授权。"
    )
    response = rpc("turn/steer", {"threadId": thread_id, "expectedTurnId": turn_id,
                                   "input": [{"type": "text", "text": prompt}]})
    if "error" in response:
        return "refused"
    return "accepted" if response.get("result", {}).get("turnId") == turn_id else "unknown"


def notify_pending(bridge, cwd, thread_id, turn_id, handoff_id, project, seen):
    packet = bridge.call("handoff_read", {"handoff_id": handoff_id})
    if (packet.get("id") != handoff_id or packet.get("to_actor") != bridge.actor
            or packet.get("project") != project or packet.get("archived")
            or packet.get("status") != "taken"):
        return "inactive"
    pending = {canonical_id(n["id"]) for n in packet.get("guidance", []) if not n.get("acknowledged_at")}
    if not pending.difference(seen):
        return "waiting"
    # Do not send twice when the daemon accepted input but its response was lost.
    seen.update(pending)
    with native_wake.daemon_channel() as rpc:
        return steer_notice(rpc, cwd, thread_id, turn_id, handoff_id)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:8765")
    parser.add_argument("--actor", required=True)
    parser.add_argument("--token-file", type=Path, required=True)
    parser.add_argument("--project", required=True, help="exact Avalon project label")
    parser.add_argument("--project-dir", type=Path, required=True, help="local project directory on this executor")
    parser.add_argument("--handoff-id", required=True)
    parser.add_argument("--thread-id", required=True, help="exact local Codex thread, never auto-selected")
    parser.add_argument("--turn-id", required=True, help="running turn from turn/started")
    args = parser.parse_args()
    try:
        cwd = args.project_dir.resolve(strict=True)
        if not cwd.is_dir() or args.token_file.is_symlink() or not args.token_file.is_file():
            return 2
        if os.name != "nt" and args.token_file.stat().st_mode & 0o077:
            return 2
        token = args.token_file.read_text(encoding="utf-8").strip()
        bridge = RelayMCPBridge(args.url, token, args.actor)
        bridge.call("relay_whoami", {})
        hid = canonical_id(args.handoff_id)
        seen = set()
        stop = time.monotonic() + 1800
        print("Watching one handoff for up to 30 minutes. Press Ctrl+C to stop.", flush=True)
        while time.monotonic() < stop:
            result = notify_pending(bridge, cwd, args.thread_id, args.turn_id, hid, args.project, seen)
            if result != "waiting":
                print("Native notice:", result, flush=True)
            if result not in {"waiting", "accepted"}:
                return 0 if result == "inactive" else 1
            time.sleep(2)
        return 0
    except KeyboardInterrupt:
        return 0
    except (OSError, ValueError, KeyError, AttributeError, TypeError, RemoteError,
            native_wake.codex_reader.CodexReadError, native_wake.codex_reader.CodexOutcomeUnknown):
        print("Stopped without retrying. Check this handoff in Avalon.")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
