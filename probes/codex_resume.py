"""Run two bounded read-only Codex CLI turns against synthetic conversation data."""

import json
import secrets
import subprocess
import sys
import tempfile
from pathlib import Path
from uuid import UUID


def run_turn(project, arguments):
    command = ["codex", "exec", "--sandbox", "read-only", "--json", *arguments]
    result = subprocess.run(
        command, cwd=project, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=90,
    )
    thread, answer, complete = None, None, False
    for line in result.stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        kind = event.get("type")
        if kind == "thread.started":
            thread = str(UUID(event["thread_id"]))
        if kind == "turn.completed":
            complete = True
        item = event.get("item", {})
        if kind == "item.completed" and item.get("type") == "agent_message":
            answer = item.get("text", "").strip()
    if result.returncode or not complete:
        diagnostics = (result.stderr + result.stdout).lower()
        reason = next((hint for hint in (
            "read-only file system", "permission denied", "not logged in",
            "unauthorized", "connection refused", "stream disconnected",
            "could not resolve", "failed to connect", "active writer",
        ) if hint in diagnostics), "turn did not complete")
        raise ValueError(f"CLI exit={result.returncode}, reason={reason}")
    return thread, answer


def main():
    marker = secrets.token_hex(6)
    with tempfile.TemporaryDirectory(prefix="relaydesk-probe-") as directory:
        project = Path(directory)
        subprocess.run(["git", "init", "-q", str(project)], check=True)
        thread, answer = run_turn(project, [
            f"Relaydesk synthetic continuity check. Remember {marker} in this conversation. "
            "Use no tools or files. Reply exactly READY.",
        ])
        if not thread or answer != "READY":
            raise ValueError("first reply or thread ID failed validation")
        print(f"new_turn=passed synthetic_thread={thread}", flush=True)
        resumed_thread, answer = run_turn(project, [
            "resume", thread, "Use no tools. Reply with only the marker from my previous turn.",
        ])
        if resumed_thread != thread or answer != marker:
            raise ValueError("resume did not preserve both the ID and synthetic marker")
        print("resume=passed same_thread=true recalled_marker=true", flush=True)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        # Timeout messages from subprocess include the command; only print our own safe errors.
        print(str(error) if isinstance(error, ValueError) else type(error).__name__, file=sys.stderr)
        sys.exit(1)
