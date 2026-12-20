"""AI operations & reliability toolkit for Avalon / RelayDesk.

Provides:
- `doctor`: non-destructive health & readiness diagnostics (grants expiry, Windows bundle,
  MCP SDK, publication gate, registered local actors).
- `retry-exec`: quota-window / rate-limit aware command retry wrapper with status journal.
- `pr-check`: pre-PR quality gate enforcing publication_check and unit tests (human merge gate 1A).
"""
import argparse
from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import time

from .fs_compat import resolve_venv_python, windows_creationflags
from .pair_registry import UNTIL_REVOKED


ROOT = Path(__file__).resolve().parents[1]


def check_grants(state):
    db_path = Path(state) / "pairing" / "registry.sqlite"
    if not db_path.is_file():
        return []
    now = time.time()
    out = []
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        for row in conn.execute(
            "SELECT actor, scope, revoked, device_until, follow_after FROM grants ORDER BY actor"
        ).fetchall():
            device_until = row["device_until"]
            hours_left = round((device_until - now) / 3600.0, 1) if device_until else None
            is_long_term = bool(device_until is not None and device_until >= UNTIL_REVOKED and not row["revoked"])
            is_expired = bool(device_until is not None and device_until <= now and not row["revoked"])
            out.append({
                "actor": row["actor"],
                "scope": row["scope"],
                "revoked": bool(row["revoked"]),
                "follow_owner": row["follow_after"] is not None,
                "long_term_trusted": is_long_term,
                "expired": is_expired,
                "hours_until_expiry": hours_left,
                "expiring_soon": (hours_left is not None and 0 < hours_left < 72 and not row["revoked"]),
            })
    return out


def check_local_actors(state):
    id_path = Path(state) / "identities.json"
    if not id_path.is_file():
        return []
    data = json.loads(id_path.read_text(encoding="utf-8"))
    return [
        {"actor": k, "role": v.get("role"), "location": v.get("location"), "scopes": v.get("scopes", [])}
        for k, v in sorted(data.items())
    ]


def doctor(root=ROOT, state=None):
    root = Path(root).resolve()
    state = Path(state).resolve() if state else (root / ".relay")
    from probes.publication_check import check as pub_check
    from . import windows_package

    checked, problems = pub_check(root)
    grants = check_grants(state)
    windows_ready = {}
    for g in grants:
        if not g["revoked"]:
            windows_ready[g["actor"]] = windows_package.release_exists(state, g["actor"])

    mcp_python = resolve_venv_python(root, ".mcp-venv")
    mcp_ready = False
    if mcp_python is not None and mcp_python.is_file():
        probe = subprocess.run(
            [str(mcp_python), "-c", "import mcp"],
            capture_output=True, text=True, timeout=10,
            creationflags=windows_creationflags(),
        )
        mcp_ready = probe.returncode == 0

    git_head = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "--short", "HEAD"],
        capture_output=True, text=True, timeout=5,
    )
    warnings = []
    if problems:
        warnings.append(f"publication_check 发现 {len(problems)} 项拦截")
    for g in grants:
        if g["expiring_soon"]:
            warnings.append(f"配对成员 {g['actor']} 授权将在 {g['hours_until_expiry']} 小时后到期")
    if not mcp_ready:
        warnings.append(".mcp-venv 缺少官方 mcp SDK")

    return {
        "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "git_head": git_head.stdout.strip() if git_head.returncode == 0 else None,
        "publication_check": {"files_checked": len(checked), "issues": len(problems)},
        "mcp_venv_ready": mcp_ready,
        "local_actors": check_local_actors(state),
        "pairing_grants": grants,
        "windows_receivers_ready": windows_ready,
        "warnings": warnings,
        "healthy": not problems,
    }


def retry_exec(command, *, max_attempts=4, base_delay=5.0, max_delay=300.0,
               quota_markers=("quota", "rate limit", "429", "resource_exhausted", "capacity"),
               journal_path=None, sleep_fn=time.sleep):
    """Run a command with exponential backoff when hitting quota/rate-limit windows."""
    if not command:
        raise ValueError("command must not be empty")
    attempts = []
    for attempt in range(1, max_attempts + 1):
        started = time.monotonic()
        proc = subprocess.run(command, capture_output=True, text=True)
        elapsed = round(time.monotonic() - started, 2)
        combined = ((proc.stdout or "") + "\n" + (proc.stderr or "")).lower()
        quota_hit = any(marker in combined for marker in quota_markers)
        entry = {
            "attempt": attempt,
            "returncode": proc.returncode,
            "elapsed_s": elapsed,
            "quota_hit": quota_hit,
            "at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        }
        attempts.append(entry)
        if journal_path:
            Path(journal_path).parent.mkdir(parents=True, exist_ok=True)
            with Path(journal_path).open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
        if proc.returncode == 0:
            return {"ok": True, "returncode": 0, "attempts": attempts,
                    "stdout": proc.stdout, "stderr": proc.stderr}
        if attempt < max_attempts and quota_hit:
            delay = min(max_delay, base_delay * (2 ** (attempt - 1)))
            sleep_fn(delay)
            continue
        return {"ok": False, "returncode": proc.returncode, "attempts": attempts,
                "stdout": proc.stdout, "stderr": proc.stderr}
    return {"ok": False, "returncode": 1, "attempts": attempts, "stdout": "", "stderr": ""}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    doc_cmd = sub.add_parser("doctor", help="输出 Avalon / RelayDesk 运维健康诊断 JSON")
    doc_cmd.add_argument("--state", type=Path, default=ROOT / ".relay")

    retry_cmd = sub.add_parser("retry-exec", help="带额度撞墙退避重试的运维任务执行器")
    retry_cmd.add_argument("--max-attempts", type=int, default=4)
    retry_cmd.add_argument("--base-delay", type=float, default=5.0)
    retry_cmd.add_argument("--max-delay", type=float, default=300.0)
    retry_cmd.add_argument("--journal", type=Path)
    retry_cmd.add_argument("target_cmd", nargs=argparse.REMAINDER)

    pr_cmd = sub.add_parser("pr-check", help="提交 PR 前门禁：隐私检查 + 核心单测")
    pr_cmd.add_argument("--quick", action="store_true", help="仅跑核心快速单测与隐私检查")

    args = parser.parse_args()
    if args.cmd == "doctor":
        report = doctor(ROOT, args.state)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        raise SystemExit(0 if report["healthy"] else 1)
    if args.cmd == "retry-exec":
        cmd = args.target_cmd
        if cmd and cmd[0] == "--":
            cmd = cmd[1:]
        res = retry_exec(cmd, max_attempts=args.max_attempts, base_delay=args.base_delay,
                         max_delay=args.max_delay, journal_path=args.journal)
        print(json.dumps({k: v for k, v in res.items() if k not in {"stdout", "stderr"}}, ensure_ascii=False, indent=2))
        if res["stdout"]:
            sys.stdout.write(res["stdout"])
        if res["stderr"]:
            sys.stderr.write(res["stderr"])
        raise SystemExit(res["returncode"])
    if args.cmd == "pr-check":
        pub = subprocess.run([sys.executable, "-m", "probes.publication_check"], cwd=ROOT)
        if pub.returncode != 0:
            raise SystemExit(pub.returncode)
        if args.quick:
            test_cmd = [sys.executable, "-m", "unittest",
                        "tests.test_store", "tests.test_handoff_ledger", "tests.test_roundtable",
                        "tests.test_handoff_mcp", "tests.test_model_gateway", "tests.test_model_plugins",
                        "tests.test_model_config", "tests.test_ops", "tests.test_publication_check"]
        else:
            test_cmd = [sys.executable, "-m", "unittest", "discover", "-s", "tests"]
        raise SystemExit(subprocess.run(test_cmd, cwd=ROOT).returncode)


if __name__ == "__main__":
    main()
