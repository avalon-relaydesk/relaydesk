"""Autonomous N-Party Round Table Orchestrator, Project Context Loader & Read-Only Sandbox Verifier.

Provides:
- TurnDriver interface with LocalCLIDriver, ModelGatewayDriver, CallableDriver, and MockDriver.
- Safe project catalog resolution & read-only git + project_memory context loader (<= 16 KiB, PRIVATE_MATERIAL filtered).
- Strict allowlisted read-only sandbox verification runner (no shell=True, no metacharacters, <= 8 KiB scrubbed output).
- Bounded multi-round debate loop with cross-critique, early convergence detection, human pause/steer reactivity,
  and consensus proposal synthesis (never auto-signing on behalf of the human owner).
"""
from collections import deque
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
from urllib import error, request
import uuid

from . import gateway_bridge, handoff_ledger
from .fs_compat import (
    ProcessJobObject,
    augmented_path_env,
    private_tempdir,
    terminate_process_tree,
    which_cross_platform,
)
from .public_text import PRIVATE_MATERIAL
from .store import Fault, timestamp
from .worker import Catalog


MAX_CONTEXT_BYTES = 16 * 1024
MAX_VERIFY_STDOUT_BYTES = 8 * 1024
MAX_TURN_CHARS = 4000
MAX_DRIVER_OUTPUT_BYTES = 64 * 1024
DEFAULT_VERIFY_TIMEOUT = 25
MAX_VERIFY_TIMEOUT = 60
DEFAULT_CLI_TIMEOUT = 45
MAX_CLI_TIMEOUT = 120
DEFAULT_GATEWAY_TIMEOUT = 30

ALLOWED_AI_STANCES = frozenset({"analysis", "agree", "disagree", "proposal", "question"})

# Shell metacharacters and control bytes strictly forbidden in sandbox commands.
FORBIDDEN_SHELL_CHARS = frozenset(";|&`$><\n\r\x00()[]{}\\'\"*?~!")

SAFE_UNITTEST_TARGET_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_./-]{0,180}$")
SAFE_JS_TARGET_RE = re.compile(r"^[A-Za-z0-9_./-]{1,180}\.(?:m|c)?js$")
SAFE_GIT_COUNT_RE = re.compile(r"^-([1-9]|1[0-9]|20)$")
SAFE_GIT_MAX_COUNT_RE = re.compile(r"^--max-count=([1-9]|1[0-9]|20)$")
TEAM_STEP_KEY_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")

SEAT_ROLE_GUIDANCE = {
    "architect": "聚焦系统架构边界、模块解耦、扩展性与长期演化取舍。",
    "engineer": "聚焦工程落地细节、数据结构、向后兼容、边界条件与实现复杂度。",
    "reviewer": "聚焦代码与方案审查、潜在回归、隐含假设与反例挑刺。",
    "security": "聚焦权限边界、隐私防泄漏、注入面、只读沙箱隔离与最小披露原则。",
    "researcher": "聚焦证据核查、基线对比、外部先例与可验证指标。",
    "domain": "聚焦业务场景、用户体验、操作流顺畅度与机主可控性。",
    "participant": "聚焦议题核心问题，给出清晰立场、可执行建议与对他人观点的回应。",
}

# Read-only ephemeral command templates for supported local CLIs (prompt delivered via stdin, or -p=<prompt> for agy).
CLI_PROFILES = {
    "codex": ("codex", ["exec", "--sandbox", "read-only", "--ephemeral", "-"]),
    "claude": ("claude", ["-p", "--output-format", "text", "--permission-mode", "plan"]),
    "hermes": (
        "hermes",
        ["-p", "default", "chat", "--query-file", "-", "--oneshot", "--format", "text",
         "--source", "tool", "--ignore-rules", "--toolsets", "", "--max-turns", "1"],
    ),
    "opencode": ("opencode", ["run", "--readonly"]),
    "agy": (
        "agy",
        ["--output-format", "text", "--disable-slash-commands", "--sandbox", "--print-timeout", "120s"],
    ),
}

# Hardened zero-tool / no-user-config / no-rules profiles enforced for multi-human roundtables
# (mirrors desk/discussion.py:132-170; hermes receives --in <private_tempdir> at execution time).
ISOLATED_CLI_PROFILES = {
    "codex": (
        "codex",
        [
            "-a", "never", "exec",
            "--ignore-user-config", "--ignore-rules",
            "--disable", "shell_tool", "--disable", "apps",
            "--disable", "hooks", "--disable", "multi_agent",
            "-c", 'web_search="disabled"',
            "--ephemeral", "--sandbox", "read-only", "--skip-git-repo-check", "-",
        ],
    ),
    "claude": (
        "claude",
        ["-p", "--output-format", "text", "--permission-mode", "plan", "--tools", "", "--no-session-persistence"],
    ),
    "hermes": (
        "hermes",
        [
            "-p", "default", "chat", "--query-file", "-", "--oneshot", "--format", "text",
            "--source", "tool", "--ignore-rules", "--toolsets", "", "--max-turns", "1",
        ],
    ),
    "opencode": ("opencode", ["run", "--readonly"]),
    "agy": (
        "agy",
        ["--output-format", "text", "--disable-slash-commands", "--sandbox", "--print-timeout", "120s"],
    ),
}

ACTOR_CLI_HINTS = {
    "codex": "codex",
    "backend": "codex",
    "claude": "claude",
    "hermes": "hermes",
    "opencode": "opencode",
    "antigravity": "agy",
    "agy": "agy",
}


class DriverError(RuntimeError):
    """Raised when a turn driver fails to produce a response."""


class DriverUnavailableError(DriverError):
    """Raised when no configured/installed turn driver is available."""


@dataclass
class TurnOutput:
    stance: str
    text: str
    agree_to_conclude: bool = False
    suggested_verify: dict | str | None = None
    reply_to: str | None = None
    driver_meta: dict = field(default_factory=dict)


def _creationflags():
    return getattr(subprocess, "CREATE_NO_WINDOW", 0)


def truncate_utf8(text, max_bytes, suffix="\n...[truncated]"):
    if not isinstance(text, str):
        text = str(text or "")
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    suffix_bytes = suffix.encode("utf-8")
    keep = max(0, max_bytes - len(suffix_bytes))
    trimmed = raw[:keep].decode("utf-8", errors="ignore")
    return trimmed + (suffix if max_bytes >= len(suffix_bytes) else "")


def scrub_private_text(text, extra_paths=()):
    """Remove local filesystem paths and any PRIVATE_MATERIAL matches from untrusted output."""
    if not isinstance(text, str):
        text = str(text or "")
    cleaned = text
    for path in extra_paths:
        if path:
            raw = str(path)
            if len(raw) >= 4:
                cleaned = cleaned.replace(raw, "<repo>")
                cleaned = cleaned.replace(raw.replace("\\", "/"), "<repo>")
    try:
        home_str = str(Path.home())
        if len(home_str) >= 4:
            cleaned = cleaned.replace(home_str, "<home>")
            cleaned = cleaned.replace(home_str.replace("\\", "/"), "<home>")
    except RuntimeError:
        pass
    # Run redaction until stable so overlapping or multi-line matches never survive.
    for _ in range(3):
        updated = PRIVATE_MATERIAL.sub("[REDACTED]", cleaned)
        if updated == cleaned:
            break
        cleaned = updated
    return cleaned


def _clean_env(extra=None):
    keep = {
        "PATH", "HOME", "USERPROFILE", "SYSTEMROOT", "COMSPEC", "PATHEXT",
        "LANG", "LC_ALL", "LC_CTYPE", "TMP", "TEMP", "TMPDIR",
        "VIRTUAL_ENV", "CONDA_PREFIX", "NODE_PATH", "NVM_DIR",
    }
    env = {
        k: v for k, v in os.environ.items()
        if k in keep and not k.upper().startswith(("RELAY_", "RELAYDESK_", "FEISHU_"))
    }
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"
    if extra:
        for k, v in extra.items():
            if not str(k).upper().startswith(("RELAY_", "RELAYDESK_", "FEISHU_")):
                env[k] = v
    return augmented_path_env(env)


def _normalize_command_tokens(command):
    if isinstance(command, str):
        stripped = command.strip()
        if not stripped or len(stripped) > 512:
            raise Fault(400, "核验命令须为 1-512 字字符串")
        if PRIVATE_MATERIAL.search(stripped):
            raise Fault(400, "核验命令包含敏感信息或私人路径")
        if any(ch in FORBIDDEN_SHELL_CHARS for ch in stripped):
            raise Fault(400, "核验命令禁止包含 Shell 元字符、重定向或管道")
        tokens = stripped.split()
    elif isinstance(command, list) and command and all(isinstance(x, str) for x in command):
        tokens = [x.strip() for x in command]
        joined = " ".join(tokens)
        if not joined or len(joined) > 512:
            raise Fault(400, "核验命令长度无效")
        if PRIVATE_MATERIAL.search(joined):
            raise Fault(400, "核验命令包含敏感信息或私人路径")
        if any(not t or any(ch in FORBIDDEN_SHELL_CHARS for ch in t) for t in tokens):
            raise Fault(400, "核验命令禁止包含空参数或 Shell 元字符")
    else:
        raise Fault(400, "command 须为非空命令字符串或参数数组")
    if not tokens or len(tokens) > 24:
        raise Fault(400, "核验命令参数数量无效")
    return tokens


def _validate_relative_path(raw_path, project_dir=None, *, pattern=None):
    if not raw_path or raw_path.startswith(("/", "\\", "-", "~")) or ":" in raw_path:
        raise Fault(400, f"核验路径不允许绝对路径或危险前缀：{raw_path}")
    if pattern and not pattern.fullmatch(raw_path):
        raise Fault(400, f"核验路径格式不在允许范围内：{raw_path}")
    p = Path(raw_path)
    if p.is_absolute() or ".." in p.parts:
        raise Fault(400, f"核验路径不允许目录穿越：{raw_path}")
    if project_dir is not None:
        base = Path(project_dir).resolve()
        candidate = base / p
        if candidate.is_symlink():
            resolved = candidate.resolve()
            if not resolved.is_relative_to(base):
                raise Fault(400, "核验路径符号链接超出绑定项目目录")
        resolved = candidate.resolve()
        if not resolved.is_relative_to(base):
            raise Fault(400, "核验路径超出绑定项目目录")
    return raw_path


_SAFE_GIT_PREFIX = (
    "git",
    "-c", "core.fsmonitor=false",
    "-c", "core.hooksPath=/dev/null",
    "-c", "diff.external=",
    "-c", "core.pager=cat",
)


def _run_subprocess_bounded(argv, *, cwd=None, env=None, input_bytes=None, timeout=25, creationflags=0):
    """Run a child process with timeout + guaranteed process-tree cleanup on timeout."""
    job = ProcessJobObject() if os.name == "nt" else None
    proc = None
    try:
        proc = subprocess.Popen(
            argv,
            cwd=cwd,
            env=env,
            stdin=subprocess.PIPE if input_bytes is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            shell=False,
            start_new_session=(os.name == "posix"),
            creationflags=creationflags if os.name == "nt" else 0,
        )
        if job is not None:
            job.assign(proc)
        try:
            stdout_data, stderr_data = proc.communicate(input=input_bytes, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            terminate_process_tree(proc, force=True)
            try:
                out_tail, err_tail = proc.communicate(timeout=2)
            except Exception:
                out_tail, err_tail = b"", b""
            raise subprocess.TimeoutExpired(
                cmd=argv,
                timeout=timeout,
                output=(exc.output or b"") + (out_tail or b""),
                stderr=(exc.stderr or b"") + (err_tail or b""),
            ) from None
        return subprocess.CompletedProcess(argv, proc.returncode, stdout_data, stderr_data)
    finally:
        if proc is not None and proc.poll() is None:
            terminate_process_tree(proc, force=True)
            try:
                proc.wait(timeout=2)
            except Exception:
                pass
        if job is not None:
            job.close()


def validate_verify_command(command, project_dir=None):
    """Validate an allowlisted read-only sandbox verification command.

    Returns (exec_argv, display_command). Raises Fault(400, ...) for any disallowed command.
    """
    tokens = _normalize_command_tokens(command)
    head = tokens[0]
    display = " ".join(tokens)

    if head == "git":
        if len(tokens) < 2:
            raise Fault(400, "git 只读核验缺少子命令")
        sub = tokens[1]
        rest = tokens[2:]
        if sub == "status":
            allowed_flags = {"--short", "-s", "--porcelain", "--branch", "-b", "-sb", "--untracked-files=no", "--untracked-files=normal"}
            if any(arg not in allowed_flags for arg in rest):
                raise Fault(400, "git status 仅允许只读摘要参数（如 --short / --branch）")
            return [*_SAFE_GIT_PREFIX, "status", *rest], display
        if sub == "log":
            idx = 0
            while idx < len(rest):
                arg = rest[idx]
                if arg == "-n":
                    if idx + 1 >= len(rest) or not rest[idx + 1].isdigit():
                        raise Fault(400, "git log -n 须后接 1-20 的整数")
                    count = int(rest[idx + 1])
                    if not 1 <= count <= 20:
                        raise Fault(400, "git log -n 数量须在 1 至 20 之间")
                    idx += 2
                    continue
                if (arg in {"--oneline", "--stat", "--no-decorate", "--decorate=short", "--abbrev-commit"}
                        or SAFE_GIT_COUNT_RE.fullmatch(arg)
                        or SAFE_GIT_MAX_COUNT_RE.fullmatch(arg)):
                    idx += 1
                    continue
                raise Fault(400, f"git log 不允许参数：{arg}")
            return [*_SAFE_GIT_PREFIX, "log", *rest], display
        if sub == "diff":
            allowed_flags = {"--stat", "--name-only", "--name-status", "--cached", "--staged"}
            if not rest or any(arg not in allowed_flags for arg in rest):
                raise Fault(400, "git diff 仅允许只读摘要参数（--stat / --name-only / --name-status）")
            return [*_SAFE_GIT_PREFIX, "diff", *rest], display
        if sub == "branch" and rest == ["--show-current"]:
            return [*_SAFE_GIT_PREFIX, "branch", "--show-current"], display
        if sub == "rev-parse" and rest in (["--abbrev-ref", "HEAD"], ["--short", "HEAD"]):
            return [*_SAFE_GIT_PREFIX, "rev-parse", *rest], display
        raise Fault(400, f"仅允许只读 git 子命令（status/log/diff --stat/branch --show-current），拒绝：git {sub}")

    if head in {"python3", "python"}:
        if len(tokens) < 3 or tokens[1] != "-m":
            raise Fault(400, "python3 只读沙箱仅允许 -m unittest 或 -m probes.publication_check")
        mod = tokens[2]
        rest = tokens[3:]
        if mod == "probes.publication_check":
            if rest:
                raise Fault(400, "python3 -m probes.publication_check 不接受额外参数")
            return [sys.executable, "-m", "probes.publication_check"], display
        if mod == "unittest":
            if not rest:
                raise Fault(400, "python3 -m unittest 须指定至少一个测试模块或文件目标")
            allowed_flags = {"-v", "--verbose", "-q", "--quiet", "-f", "--failfast"}
            targets = 0
            for arg in rest:
                if arg in allowed_flags:
                    continue
                if arg.startswith("-"):
                    raise Fault(400, f"unittest 不允许该参数：{arg}")
                _validate_relative_path(arg, project_dir if "/" in arg else None, pattern=SAFE_UNITTEST_TARGET_RE)
                targets += 1
            if targets == 0 or targets > 16:
                raise Fault(400, "unittest 须提供 1 至 16 个合法测试目标")
            return [sys.executable, "-m", "unittest", *rest], display
        raise Fault(400, f"python3 只读沙箱不允许执行模块：{mod}")

    if head == "node":
        if len(tokens) < 3 or tokens[1] != "--check":
            raise Fault(400, "node 只读沙箱仅允许 node --check <相对js文件>")
        files = tokens[2:]
        if len(files) > 16:
            raise Fault(400, "node --check 单次最多核验 16 个文件")
        for f in files:
            _validate_relative_path(f, project_dir, pattern=SAFE_JS_TARGET_RE)
        return ["node", "--check", *files], display

    raise Fault(
        400,
        "仅允许白名单只读沙箱核验命令（git status/log、python3 -m unittest、node --check、python3 -m probes.publication_check）",
    )


def discover_catalog_path(state=None, catalog_path=None):
    """Locate the machine-local authorized project catalog if configured."""
    if catalog_path is not None:
        p = Path(catalog_path)
        return p if p.is_file() else None
    if state is not None:
        base = Path(state)
        for rel in (Path("handoff") / "linux-projects.json", Path("projects.json")):
            candidate = base / rel
            if candidate.is_file():
                return candidate
    return None


def resolve_project_dir(scope, alias, *, state=None, catalog_path=None):
    """Resolve a bound logical project alias from the authorized local project catalog."""
    cat_file = discover_catalog_path(state=state, catalog_path=catalog_path)
    if cat_file is None:
        return None, None
    try:
        catalog = Catalog(cat_file)
    except (OSError, ValueError, KeyError, TypeError):
        return None, None
    needle = alias.strip().casefold()
    for proj in catalog.projects:
        if proj.scope != scope:
            continue
        names = [proj.alias.casefold(), *(h.casefold() for h in proj.hints)]
        if needle in names:
            if proj.path.is_dir():
                return proj, proj.path.resolve()
            return proj, None
    return None, None


def validate_project_dir_in_catalog(project_dir, *, state=None, catalog_path=None, scope=None):
    """Strictly verify that `project_dir` is non-symlink and inside an authorized Catalog project root."""
    if not isinstance(project_dir, (str, Path)) or not str(project_dir).strip():
        raise Fault(400, "project_dir 不能为空")
    raw_str = str(project_dir).strip()
    raw_path = Path(raw_str)
    if ".." in raw_path.parts:
        raise Fault(400, "project_dir 禁止包含上级路径穿越段")
    if raw_path.is_symlink():
        raise Fault(403, "project_dir 禁止指向符号链接")
    try:
        resolved = raw_path.resolve(strict=True)
    except OSError:
        raise Fault(403, "project_dir 不在已授权项目目录白名单内") from None
    if not resolved.is_dir():
        raise Fault(403, "project_dir 不在已授权项目目录白名单内")
    cat_file = discover_catalog_path(state=state, catalog_path=catalog_path)
    if cat_file is None:
        raise Fault(403, "本机未配置授权项目目录白名单，拒绝任意 project_dir")
    try:
        catalog = Catalog(cat_file)
    except (OSError, ValueError, KeyError, TypeError):
        raise Fault(403, "本机授权项目目录白名单无效，拒绝任意 project_dir") from None
    for proj in catalog.projects:
        if scope and proj.scope != scope:
            continue
        try:
            allowed_root = proj.path.resolve(strict=True)
        except OSError:
            continue
        if resolved.is_relative_to(allowed_root):
            return resolved
    raise Fault(403, "project_dir 不在已授权项目目录白名单内")


def run_sandbox_verify(
    project_alias,
    project_dir,
    command,
    *,
    timeout=DEFAULT_VERIFY_TIMEOUT,
    state=None,
    catalog_path=None,
    scope=None,
    require_catalog=False,
):
    """Execute an allowlisted read-only verification command inside project_dir.

    Returns dict: {project, command, exit_code, summary, stdout_excerpt}.
    """
    raw_path = Path(project_dir)
    if ".." in raw_path.parts or raw_path.is_symlink():
        raise Fault(403, "绑定项目目录非法或包含符号链接逃逸")
    if require_catalog or state is not None or catalog_path is not None:
        proj_path = validate_project_dir_in_catalog(
            raw_path, state=state, catalog_path=catalog_path, scope=scope
        )
    else:
        proj_path = raw_path.resolve()
        if not proj_path.is_dir():
            raise Fault(400, f"绑定项目 {project_alias} 的本机目录不存在")
    argv, display_cmd = validate_verify_command(command, project_dir=proj_path)
    bounded_timeout = max(1, min(int(timeout or DEFAULT_VERIFY_TIMEOUT), MAX_VERIFY_TIMEOUT))
    try:
        proc = _run_subprocess_bounded(
            argv,
            cwd=str(proj_path),
            env=_clean_env(),
            input_bytes=None,
            timeout=bounded_timeout,
            creationflags=_creationflags(),
        )
        exit_code = int(proc.returncode)
        out = proc.stdout.decode("utf-8", errors="replace")
        err = proc.stderr.decode("utf-8", errors="replace")
        combined = out if not err.strip() else (out.rstrip() + ("\n--- stderr ---\n" if out.strip() else "") + err)
    except FileNotFoundError:
        exit_code = 127
        combined = f"executable not found: {argv[0]}"
    except subprocess.TimeoutExpired as exc:
        exit_code = 124
        partial = ""
        if exc.stdout:
            partial += exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else str(exc.stdout)
        if exc.stderr:
            partial += "\n" + (exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else str(exc.stderr))
        combined = (partial.strip() + f"\n[timed out after {bounded_timeout}s]").strip()

    scrubbed = scrub_private_text(combined, extra_paths=(proj_path,))
    excerpt = truncate_utf8(scrubbed.strip(), MAX_VERIFY_STDOUT_BYTES)
    # Final guarantee: zero PRIVATE_MATERIAL in stored verification evidence.
    excerpt = scrub_private_text(excerpt, extra_paths=(proj_path,))
    status_tag = "PASS" if exit_code == 0 else "FAIL"
    first_line = next((ln.strip() for ln in excerpt.splitlines() if ln.strip()), "")
    tail_note = f" — {first_line[:140]}" if first_line else ""
    summary = scrub_private_text(
        f"[{status_tag}] {project_alias}: {display_cmd} (exit {exit_code}){tail_note}",
        extra_paths=(proj_path,),
    )[:400]
    return {
        "project": project_alias,
        "command": display_cmd,
        "exit_code": exit_code,
        "summary": summary,
        "stdout_excerpt": excerpt,
    }


def _git_readonly(project_dir, args, timeout=5):
    try:
        proc = _run_subprocess_bounded(
            [*_SAFE_GIT_PREFIX, "-C", str(project_dir), *args],
            env=_clean_env(),
            input_bytes=None,
            timeout=timeout,
            creationflags=_creationflags(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.decode("utf-8", errors="replace").strip()


def load_project_context(
    store,
    scope,
    project_bindings,
    *,
    state=None,
    catalog_path=None,
    max_bytes=MAX_CONTEXT_BYTES,
    rt=None,
    share_host_git=None,
    share_project_memory=None,
):
    """Collect safe read-only git summaries + project_memory for bound projects (<= 16 KiB, PRIVATE_MATERIAL filtered).

    Honors per-roundtable opt-in switches `share_host_git` and `share_project_memory`
    (defaulting to False for `visibility == 'multi_human'`, True for legacy `owner_only`).
    """
    default_share = 0 if (isinstance(rt, dict) and rt.get("visibility") == "multi_human") else 1
    if share_host_git is not None:
        allow_git = bool(share_host_git)
    elif isinstance(rt, dict):
        raw_git = rt.get("share_host_git")
        allow_git = bool(default_share if raw_git is None else raw_git)
    else:
        allow_git = True

    if share_project_memory is not None:
        allow_memory = bool(share_project_memory)
    elif isinstance(rt, dict):
        raw_mem = rt.get("share_project_memory")
        allow_memory = bool(default_share if raw_mem is None else raw_mem)
    else:
        allow_memory = True

    bindings = project_bindings or []
    aliases = []
    for item in bindings:
        alias = item["alias"] if isinstance(item, dict) else str(item)
        if alias and alias not in aliases:
            aliases.append(alias)

    projects_info = []
    if allow_git:
        for item in bindings:
            alias = item["alias"] if isinstance(item, dict) else str(item)
            req_branch = item.get("branch", "") if isinstance(item, dict) else ""
            _, proj_dir = resolve_project_dir(scope, alias, state=state, catalog_path=catalog_path)
            entry = {
                "alias": alias,
                "requested_branch": req_branch,
                "resolved": bool(proj_dir),
                "git": None,
            }
            if proj_dir is not None:
                branch = _git_readonly(proj_dir, ["rev-parse", "--abbrev-ref", "HEAD"])
                head = _git_readonly(proj_dir, ["rev-parse", "--short", "HEAD"])
                status_raw = _git_readonly(proj_dir, ["status", "--short"])
                log_raw = _git_readonly(proj_dir, ["log", "-n", "5", "--oneline"])
                if branch is not None or head is not None:
                    status_lines = [
                        scrub_private_text(ln, extra_paths=(proj_dir,))[:140]
                        for ln in (status_raw or "").splitlines() if ln.strip()
                    ]
                    commit_lines = [
                        scrub_private_text(ln, extra_paths=(proj_dir,))[:160]
                        for ln in (log_raw or "").splitlines() if ln.strip()
                    ]
                    entry["git"] = {
                        "branch": scrub_private_text(branch or "", extra_paths=(proj_dir,))[:120],
                        "head": scrub_private_text(head or "", extra_paths=(proj_dir,))[:32],
                        "dirty_count": len(status_lines),
                        "status_excerpt": status_lines[:15],
                        "recent_commits": commit_lines[:5],
                    }
            projects_info.append(entry)

    # Pull relevant project_memory items from handoff_ledger only when explicitly allowed.
    memory_items = []
    if allow_memory and aliases and store is not None:
        handoff_ledger.setup(store)
        placeholders = ",".join("?" for _ in aliases)
        with closing(store._connect()) as conn:
            rows = conn.execute(
                f"SELECT id,scope,project,author,kind,summary,ref,created_at "
                f"FROM project_memory WHERE scope=? AND project IN ({placeholders}) "
                f"ORDER BY created_at DESC LIMIT 40",
                [scope, *aliases],
            ).fetchall()
        for r in rows:
            summary = r["summary"] or ""
            ref = r["ref"] or ""
            if PRIVATE_MATERIAL.search(summary) or (ref and PRIVATE_MATERIAL.search(ref)):
                continue
            memory_items.append({
                "project": r["project"],
                "kind": r["kind"],
                "summary": summary[:600],
                "ref": ref[:200],
                "author": r["author"],
                "created_at": r["created_at"],
            })

    # Enforce strict <= max_bytes (16 KiB) budget across the full snapshot.
    truncated = False
    snapshot = {"projects": projects_info, "project_memory": []}
    budget = max(512, int(max_bytes))

    def _encoded_len(obj):
        return len(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))

    # First ensure projects_info itself fits within budget.
    if _encoded_len(snapshot) > budget:
        truncated = True
        for p in snapshot["projects"]:
            if p.get("git"):
                p["git"]["status_excerpt"] = p["git"]["status_excerpt"][:5]
                p["git"]["recent_commits"] = p["git"]["recent_commits"][:3]

    for mem in memory_items:
        snapshot["project_memory"].append(mem)
        if _encoded_len(snapshot) > budget:
            snapshot["project_memory"].pop()
            truncated = True
            break

    total_bytes = _encoded_len(snapshot)
    return {
        "projects": snapshot["projects"],
        "project_memory": snapshot["project_memory"],
        "share_host_git": allow_git,
        "share_project_memory": allow_memory,
        "total_bytes": total_bytes,
        "truncated": truncated,
    }


def _extract_json_object(raw_text):
    text = raw_text.strip()
    if not text:
        return None
    # Strip markdown code fences if present.
    fence = re.search(r"```(?:json)?\s*(\{[\s\S]*?\})\s*```", text, re.I)
    candidates = [fence.group(1)] if fence else []
    candidates.append(text)
    brace_start = text.find("{")
    brace_end = text.rfind("}")
    if brace_start != -1 and brace_end > brace_start:
        candidates.append(text[brace_start:brace_end + 1])
    for cand in candidates:
        try:
            parsed = json.loads(cand)
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            continue
    return None


def _normalize_suggested_verify(raw):
    if raw is None or raw == "":
        return None
    if isinstance(raw, str):
        cleaned = scrub_private_text(raw.strip())[:300]
        return cleaned or None
    if isinstance(raw, dict):
        cmd = raw.get("command")
        if not isinstance(cmd, str) or not cmd.strip():
            return None
        proj = raw.get("project")
        entry = {"command": scrub_private_text(cmd.strip())[:300]}
        if isinstance(proj, str) and proj.strip():
            entry["project"] = scrub_private_text(proj.strip())[:80]
        return entry
    return None


def parse_structured_turn(raw):
    """Parse driver output (TurnOutput, dict, JSON string, or plain text) into a safe TurnOutput."""
    if isinstance(raw, TurnOutput):
        stance = raw.stance if raw.stance in ALLOWED_AI_STANCES else "analysis"
        text = scrub_private_text(raw.text).strip()[:MAX_TURN_CHARS] or "（无正文）"
        return TurnOutput(
            stance=stance,
            text=text,
            agree_to_conclude=bool(raw.agree_to_conclude) and stance != "disagree",
            suggested_verify=_normalize_suggested_verify(raw.suggested_verify),
            reply_to=raw.reply_to,
            driver_meta=dict(raw.driver_meta or {}),
        )
    if isinstance(raw, dict):
        stance = str(raw.get("stance") or "analysis").strip().lower()
        if stance not in ALLOWED_AI_STANCES:
            stance = "analysis"
        text = scrub_private_text(str(raw.get("text") or "")).strip()[:MAX_TURN_CHARS]
        if not text:
            raise DriverError("驱动返回的发言正文为空")
        agree = bool(raw.get("agree_to_conclude", False)) and stance != "disagree"
        reply_to = raw.get("reply_to")
        if not isinstance(reply_to, str) or not reply_to.strip():
            reply_to = None
        return TurnOutput(
            stance=stance,
            text=text,
            agree_to_conclude=agree,
            suggested_verify=_normalize_suggested_verify(raw.get("suggested_verify")),
            reply_to=reply_to,
            driver_meta=dict(raw.get("driver_meta") or {}) if isinstance(raw.get("driver_meta"), dict) else {},
        )
    if isinstance(raw, str):
        parsed = _extract_json_object(raw)
        if parsed and isinstance(parsed.get("text"), str) and parsed["text"].strip():
            return parse_structured_turn(parsed)
        plain = scrub_private_text(raw).strip()[:MAX_TURN_CHARS]
        if not plain:
            raise DriverError("驱动返回了空输出")
        return TurnOutput(stance="analysis", text=plain, agree_to_conclude=False)
    raise DriverError(f"不支持的驱动输出类型：{type(raw).__name__}")


def _is_prompt_eligible_turn(turn):
    if not isinstance(turn, dict):
        return False
    if turn.get("excluded_from_context"):
        return False
    if turn.get("redacted"):
        return False
    if turn.get("approval_state", "published") != "published":
        return False
    return True


def _is_active_card(card):
    if not isinstance(card, dict):
        return False
    if card.get("withdrawn_at") or card.get("withdrawn"):
        return False
    return True


def _format_participant_label(p):
    role = p.get("role")
    removed = "（已退席）" if p.get("status", "active") != "active" else ""
    if role == "moderator":
        return f"[主持人]{removed}"
    if role == "human":
        return f"[人类协作者：{p.get('actor', '')}]{removed}"
    principal = p.get("principal_actor") or p.get("belongs_to")
    owner_label = principal if principal else "公共项目池"
    seat_r = p.get("seat_role", "participant")
    mode_tag = " · BYOA" if p.get("agent_mode") == "byoa_mcp" else ""
    return f"[AI 席位/{seat_r}{mode_tag}（归属：{owner_label}）]{removed}"


def build_debate_prompt(
    rt,
    *,
    actor,
    seat_role,
    project_context=None,
    verifications=None,
    store=None,
    dry_run=False,
    total_budget_bytes=None,
    state=None,
):
    """Build a structured multi-party debate prompt using 3-tier layered context compaction."""
    effective_state = state
    if effective_state is None and store is not None:
        effective_state = getattr(store, "state_dir", None)
        if effective_state is None:
            db_path = getattr(store, "db_path", None)
            if db_path and str(db_path) != ":memory:":
                effective_state = Path(db_path).parent

    effective_total_budget = total_budget_bytes
    if effective_total_budget is None:
        effective_total_budget = 48000
        if effective_state is not None:
            try:
                from .context_inspector import load_context_settings

                ctx_cfg = load_context_settings(effective_state)
                cfg_total = ctx_cfg.get("roundtable_total_budget_bytes")
                if isinstance(cfg_total, int) and not isinstance(cfg_total, bool) and 8192 <= cfg_total <= 524288:
                    effective_total_budget = cfg_total
            except Exception:
                effective_total_budget = 48000

    lines = [
        "你是 Avalon 多方圆桌讨论中的一位受邀 AI 席位，请基于以下只读材料与历史发言给出简洁、专业、可验证的回应。",
        f"议题：{rt['topic']}",
        f"当前轮次：第 {rt['round_number']} / {rt.get('max_rounds', 4)} 轮",
        f"你的身份：{actor}（席位角色：{seat_role}）",
        f"角色职责：{SEAT_ROLE_GUIDANCE.get(seat_role, SEAT_ROLE_GUIDANCE['participant'])}",
        "",
        "【参会席位】",
    ]
    participants = rt.get("participants") or []
    part_map = {p["actor"]: p for p in participants if isinstance(p, dict) and p.get("actor")}
    for p in participants:
        if not isinstance(p, dict) or not p.get("actor"):
            continue
        lines.append(f"- {p['actor']}: {_format_participant_label(p)}")

    materials = [m for m in (rt.get("materials") or []) if isinstance(m, dict) and not m.get("withdrawn")]
    if materials:
        lines.append("")
        lines.append("【共享只读材料】")
        for m in materials:
            meta_parts = []
            if m.get("submitted_by"):
                meta_parts.append(f"提交者:{m['submitted_by']}")
            if m.get("source_node"):
                meta_parts.append(f"节点:{m['source_node']}")
            if m.get("branch_ref"):
                meta_parts.append(f"分支:{m['branch_ref']}")
            meta = f"（{' / '.join(meta_parts)}）" if meta_parts else ""
            lines.append(f"- [{m.get('source', '材料')}]{meta} {m.get('text', '')}")

    # Trigger rolling compaction before layered assembly when turns exceed window/budget.
    compactions = list(rt.get("compactions") or [])
    active_cards = [c for c in (rt.get("context_cards") or []) if _is_active_card(c)]
    safe_turns = [t for t in (rt.get("turns") or []) if _is_prompt_eligible_turn(t)]

    try:
        from . import roundtable_compaction
    except ImportError:
        roundtable_compaction = None

    if roundtable_compaction is not None and store is not None and rt.get("id"):
        try:
            with closing(store._connect()) as conn:
                if not dry_run:
                    compacted = roundtable_compaction.maybe_compact_turns(
                        conn,
                        rt["id"],
                        state_dir=effective_state,
                    )
                    if compacted is not None:
                        if getattr(conn, "in_transaction", False):
                            conn.commit()
                        rows = conn.execute(
                            "SELECT id,roundtable_id,seq_from,seq_to,summary_json,source_bytes,"
                            "compacted_bytes,strategy,created_at FROM roundtable_compactions "
                            "WHERE roundtable_id=? ORDER BY seq_from ASC, created_at ASC",
                            (rt["id"],),
                        ).fetchall()
                        compactions = []
                        for cr in rows:
                            try:
                                s_obj = json.loads(cr["summary_json"])
                            except ValueError:
                                s_obj = {}
                            compactions.append({
                                "id": cr["id"],
                                "roundtable_id": cr["roundtable_id"],
                                "seq_from": cr["seq_from"],
                                "seq_to": cr["seq_to"],
                                "summary": s_obj,
                                "summary_json": cr["summary_json"],
                                "source_bytes": cr["source_bytes"],
                                "compacted_bytes": cr["compacted_bytes"],
                                "strategy": cr["strategy"],
                                "created_at": cr["created_at"],
                            })
                # Hydrate lossless full text for pinned cards when index-only metadata was passed.
                pinned_ids = [
                    c["id"] for c in active_cards
                    if c.get("pinned")
                    and c.get("id")
                    and "content" not in c
                    and "content_text" not in c
                    and "content_gzip" not in c
                ]
                if pinned_ids:
                    placeholders = ",".join("?" for _ in pinned_ids)
                    card_rows = conn.execute(
                        f"SELECT id, content_text, content_gzip FROM roundtable_context_cards "
                        f"WHERE roundtable_id=? AND withdrawn_at IS NULL AND id IN ({placeholders})",
                        [rt["id"], *pinned_ids],
                    ).fetchall()
                    by_id = {r["id"]: r for r in card_rows}
                    if by_id:
                        enriched_cards = []
                        for c in active_cards:
                            rc = by_id.get(c.get("id"))
                            if rc is not None:
                                merged = dict(c)
                                merged["content_text"] = rc["content_text"]
                                merged["content_gzip"] = rc["content_gzip"]
                                enriched_cards.append(merged)
                            else:
                                enriched_cards.append(c)
                        active_cards = enriched_cards
        except Exception:
            pass

    card_manifest_text = ""
    pinned_cards_text = ""
    compaction_text = ""
    recent_turns = safe_turns[-30:]

    if roundtable_compaction is not None:
        layered = roundtable_compaction.assemble_layered_prompt_context(
            rt,
            active_cards,
            compactions,
            safe_turns,
            total_budget_bytes=effective_total_budget,
            state_dir=effective_state,
        )
        card_manifest_text = (layered.get("card_manifest_text") or "").strip()
        pinned_cards_text = (layered.get("pinned_cards_text") or "").strip()
        compaction_text = (layered.get("compaction_text") or "").strip()
        layered_turns = layered.get("recent_turns")
        if isinstance(layered_turns, list):
            recent_turns = [t for t in layered_turns if _is_prompt_eligible_turn(t)]

    if card_manifest_text:
        lines.append("")
        lines.append("【上下文卡片索引（Layer 1，可按 card_id 通过 roundtable_read_card 读取全文）】")
        lines.append(card_manifest_text)

    if pinned_cards_text:
        lines.append("")
        lines.append("【置顶上下文卡片原文（Layer 2）】")
        lines.append(pinned_cards_text)

    if project_context:
        projects = project_context.get("projects") or []
        memories = project_context.get("project_memory") or []
        if projects:
            lines.append("")
            lines.append("【绑定项目只读快照】")
            for p in projects:
                git = p.get("git")
                if git:
                    lines.append(
                        f"- {p['alias']}: branch={git.get('branch') or '?'} head={git.get('head') or '?'} "
                        f"dirty={git.get('dirty_count', 0)}"
                    )
                    if git.get("recent_commits"):
                        lines.append("  最近提交: " + " | ".join(git["recent_commits"][:3]))
                else:
                    branch_hint = f" (branch={p['requested_branch']})" if p.get("requested_branch") else ""
                    lines.append(f"- {p['alias']}{branch_hint}: 未挂载本机 Git 摘要")
        if memories:
            lines.append("")
            lines.append("【项目库历史记忆（project_memory）】")
            for mem in memories[:24]:
                ref_part = f" ({mem['ref']})" if mem.get("ref") else ""
                lines.append(f"- [{mem['project']}/{mem['kind']}] {mem['summary']}{ref_part}")

    ver_list = verifications if verifications is not None else (rt.get("verifications") or [])
    if ver_list:
        lines.append("")
        lines.append("【只读沙箱核验证据】")
        for v in ver_list[-8:]:
            lines.append(f"- {v['summary']}")
            if v.get("stdout_excerpt"):
                lines.append("  输出节选: " + v["stdout_excerpt"][:300].replace("\n", " / "))

    if compaction_text:
        lines.append("")
        lines.append("【历史讨论滚动压缩摘要（Layer 3）】")
        lines.append(compaction_text)

    lines.append("")
    lines.append("【圆桌发言记录】")
    if not recent_turns:
        lines.append("（尚无发言，你是首位发言者。）")
    else:
        for t in recent_turns:
            t_actor = t.get("actor", "")
            p_info = part_map.get(t_actor, {})
            removed_tag = "（已退席）" if p_info and p_info.get("status", "active") != "active" else ""
            t_role = t.get("role")
            if t_role == "moderator":
                if t.get("stance") == "verification":
                    tag = "[沙箱核验]"
                elif t.get("stance") == "arbitration":
                    tag = "[统筹裁决]"
                else:
                    tag = "[主持人插话]"
            elif t_role == "human":
                tag = f"[人类协作者：{t_actor}]"
            else:
                principal = t.get("on_behalf_of") or p_info.get("principal_actor") or p_info.get("belongs_to")
                owner_label = principal if principal else "公共项目池"
                seat_r = t.get("seat_role") or p_info.get("seat_role") or "participant"
                tag = f"[AI 席位/{seat_r}（归属：{owner_label}）/{t.get('stance', 'analysis')}]"
            lines.append(f"#{t['seq']} R{t['round_number']} {t_actor}{removed_tag} {tag}: {t['text']}")

    lines.extend([
        "",
        "【输出要求】",
        "请严格返回一个 JSON 对象，不要包含私人路径、真实凭据或 UUID：",
        '{"stance": "analysis|agree|disagree|proposal|question", "text": "你的核心观点与交叉评议", '
        '"agree_to_conclude": false, "suggested_verify": null}',
        "若你认为各方已充分回应核心分歧、可整理方案交由人类主持人签收，请将 agree_to_conclude 设为 true；"
        "若仍有未解决风险或分歧，请设 stance 为 disagree 或 question 且 agree_to_conclude 设为 false。",
    ])
    return "\n".join(lines)


class TurnDriver:
    """Base interface for autonomous roundtable participant drivers."""

    name = "base"

    def is_available(self, actor=None):
        return True

    def generate_turn(self, *, actor, seat_role, prompt, context):
        raise NotImplementedError


class CallableDriver(TurnDriver):
    """Wraps a Python callable fn(actor, seat_role, prompt, context) -> TurnOutput | dict | str."""

    name = "callable"

    def __init__(self, fn):
        if not callable(fn):
            raise TypeError("CallableDriver requires a callable")
        self.fn = fn

    def generate_turn(self, *, actor, seat_role, prompt, context):
        result = self.fn(actor, seat_role, prompt, context)
        return parse_structured_turn(result)


class MockDriver(TurnDriver):
    """Deterministic driver for fast tests and offline dry-run previews."""

    name = "mock"

    def __init__(self, responses=None, *, converge_on_round=2):
        self.responses = responses
        self.converge_on_round = max(1, int(converge_on_round))
        self.calls = []
        self._actor_counts = {}
        self._global_index = 0

    def generate_turn(self, *, actor, seat_role, prompt, context):
        round_no = context.get("round_number", 1)
        self.calls.append({
            "actor": actor,
            "seat_role": seat_role,
            "round_number": round_no,
            "prompt": prompt,
            "turn_count": len(context.get("turns") or []),
            "verification_count": len(context.get("verifications") or []),
        })
        if isinstance(self.responses, dict) and actor in self.responses:
            entry = self.responses[actor]
            if callable(entry):
                return parse_structured_turn(entry(actor, seat_role, prompt, context))
            if isinstance(entry, list) and entry:
                idx = self._actor_counts.get(actor, 0)
                self._actor_counts[actor] = idx + 1
                chosen = entry[min(idx, len(entry) - 1)]
                return parse_structured_turn(chosen)
            return parse_structured_turn(entry)
        if isinstance(self.responses, list) and self.responses:
            chosen = self.responses[min(self._global_index, len(self.responses) - 1)]
            self._global_index += 1
            return parse_structured_turn(chosen)

        # Deterministic role-aware debate progression.
        topic = context.get("topic", "当前议题")
        bound = [p["alias"] for p in (context.get("project_context") or {}).get("projects") or []]
        bound_note = f"（绑定项目：{', '.join(bound)}）" if bound else ""
        ver_count = len(context.get("verifications") or [])
        ver_note = f" 结合已执行的 {ver_count} 条只读核验证据，" if ver_count else ""
        prior_turns = context.get("turns") or []
        last_mod = next((t for t in reversed(prior_turns) if t.get("role") == "moderator" and t.get("stance") != "verification"), None)
        mod_note = f" 已响应主持人指引「{last_mod['text'][:60]}」。" if last_mod else ""

        if round_no < self.converge_on_round:
            stance = "proposal" if seat_role in {"architect", "engineer", "domain"} else "analysis"
            text = (
                f"[{seat_role}] 针对「{topic[:80]}」{bound_note}：{ver_note}"
                f"建议按最小权限、向后兼容与可核验验收标准分步推进。{mod_note}"
            ).strip()
            return TurnOutput(stance=stance, text=text, agree_to_conclude=False, driver_meta={"driver": self.name})

        text = (
            f"[{seat_role}] 交叉评议各席位提案后认同收敛方案{bound_note}：{ver_note}"
            f"关键约束与边界均已对齐，建议汇总共识与保留意见提交机主签收。{mod_note}"
        ).strip()
        return TurnOutput(stance="agree", text=text, agree_to_conclude=True, driver_meta={"driver": self.name})


class _NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise DriverError("unexpected redirect from local model gateway")


class ModelGatewayDriver(TurnDriver):
    """Calls Avalon's local loopback model_gateway (/v1/chat/completions) with roundtable correlation."""

    name = "gateway"

    def __init__(self, *, state=None, port=None, key=None, model=None, timeout=DEFAULT_GATEWAY_TIMEOUT,
                 server=None, environ=None):
        if port is None or key is None:
            resolved_port, resolved_key, _ = gateway_bridge.gateway_settings(
                state or Path(".relay"), environ=environ, server=server
            )
            port = resolved_port if port is None else port
            key = resolved_key if key is None else key
        self.port = int(port)
        self.key = key.strip() if isinstance(key, str) and key.strip() else None
        self.model = model or gateway_bridge.DEFAULT_MODEL
        self.timeout = max(1, min(int(timeout or DEFAULT_GATEWAY_TIMEOUT), 120))

    def is_available(self, actor=None):
        if not self.key:
            return False
        try:
            with socket.create_connection(("127.0.0.1", self.port), timeout=0.6):
                return True
        except OSError:
            return False

    def generate_turn(self, *, actor, seat_role, prompt, context):
        if not self.key:
            raise DriverUnavailableError("本地模型网关未配置 RELAYDESK_MODEL_KEY")
        url = f"http://127.0.0.1:{self.port}/v1/chat/completions"
        rt_id = str(context.get("roundtable_id") or "")
        payload = {
            "model": self.model,
            "temperature": 0.3,
            "messages": [
                {
                    "role": "system",
                    "content": (
                        f"You are Avalon roundtable participant '{actor}' acting as '{seat_role}'. "
                        "Reply ONLY with a valid JSON object: "
                        '{"stance":"analysis|agree|disagree|proposal|question","text":"...","agree_to_conclude":false,"suggested_verify":null}. '
                        "Never include private file paths, secrets, tokens, or UUIDs."
                    ),
                },
                {"role": "user", "content": prompt},
            ],
        }
        body = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
        headers = {
            "Authorization": "Bearer " + self.key,
            "Content-Type": "application/json",
            "Accept": "application/json",
            "X-Avalon-Agent": actor,
        }
        if rt_id:
            headers["X-Avalon-Roundtable"] = rt_id
        req = request.Request(url, data=body, headers=headers, method="POST")
        opener = request.build_opener(request.ProxyHandler({}), _NoRedirect())
        try:
            with closing(opener.open(req, timeout=self.timeout)) as resp:
                raw = resp.read(MAX_DRIVER_OUTPUT_BYTES + 1)
                if len(raw) > MAX_DRIVER_OUTPUT_BYTES:
                    raise DriverError("模型网关返回体超过上限")
                parsed = json.loads(raw.decode("utf-8"))
        except error.HTTPError as exc:
            code = exc.code
            exc.close()
            raise DriverError(f"模型网关返回 HTTP {code}") from None
        except (error.URLError, HTTPException, OSError, TimeoutError, ValueError) as exc:
            raise DriverUnavailableError(f"无法连接本地模型网关（{type(exc).__name__}）") from None

        choices = parsed.get("choices") if isinstance(parsed, dict) else None
        if not isinstance(choices, list) or not choices:
            raise DriverError("模型网关响应缺少 choices")
        msg = choices[0].get("message") if isinstance(choices[0], dict) else None
        content = msg.get("content") if isinstance(msg, dict) else None
        if isinstance(content, list):
            content = "\n".join(
                part.get("text", "") for part in content if isinstance(part, dict) and isinstance(part.get("text"), str)
            )
        if not isinstance(content, str) or not content.strip():
            raise DriverError("模型网关响应正文为空")
        turn = parse_structured_turn(content)
        turn.driver_meta.update({"driver": self.name, "model": parsed.get("model", self.model)})
        return turn


class LocalCLIDriver(TurnDriver):
    """Invokes an available local agent CLI in read-only ephemeral mode.

    When `isolated=True` (automatically enforced for `visibility == 'multi_human'` roundtables),
    uses `ISOLATED_CLI_PROFILES` (zero-tool, no-user-config, no-rules), strips `RELAY_*`/`FEISHU_*`
    environment variables, and executes inside an empty private temporary directory.
    """

    name = "cli"

    def __init__(self, *, cli_profiles=None, actor_cli_map=None, timeout=DEFAULT_CLI_TIMEOUT,
                 cwd=None, which_fn=None, runner=None, isolated=False):
        self.isolated = bool(isolated)
        self._custom_cli_profiles = dict(cli_profiles) if cli_profiles else {}
        self.cli_profiles = dict(ISOLATED_CLI_PROFILES if self.isolated else CLI_PROFILES)
        if self._custom_cli_profiles:
            self.cli_profiles.update(self._custom_cli_profiles)
        self.actor_cli_map = dict(ACTOR_CLI_HINTS)
        if actor_cli_map:
            self.actor_cli_map.update(actor_cli_map)
        self.timeout = max(1, min(int(timeout or DEFAULT_CLI_TIMEOUT), MAX_CLI_TIMEOUT))
        self.cwd = Path(cwd) if cwd else None
        self._which = which_fn or which_cross_platform
        self._runner = runner or subprocess.run

    def _profiles_for(self, use_isolated):
        if use_isolated == self.isolated:
            return self.cli_profiles
        profiles = dict(ISOLATED_CLI_PROFILES if use_isolated else CLI_PROFILES)
        if self._custom_cli_profiles:
            profiles.update(self._custom_cli_profiles)
        return profiles

    def available_clis(self, *, isolated=None):
        use_isolated = self.isolated if isolated is None else bool(isolated)
        profiles = self._profiles_for(use_isolated)
        found = {}
        for name, (exe, _) in profiles.items():
            resolved = self._which(exe)
            if resolved:
                found[name] = resolved
        return found

    def resolve_cli(self, actor, *, isolated=None):
        use_isolated = self.isolated if isolated is None else bool(isolated)
        profiles = self._profiles_for(use_isolated)
        available = self.available_clis(isolated=use_isolated)
        if not available:
            return None, None, None
        preferred = self.actor_cli_map.get(actor) or self.actor_cli_map.get(actor.lower())
        if preferred and preferred in available:
            _, args = profiles[preferred]
            return preferred, available[preferred], list(args)
        for name in ("codex", "claude", "hermes", "opencode", "agy"):
            if name in available:
                _, args = profiles[name]
                return name, available[name], list(args)
        first = next(iter(available))
        _, args = profiles[first]
        return first, available[first], list(args)

    def is_available(self, actor=None):
        if actor:
            cli_name, _, _ = self.resolve_cli(actor)
            return cli_name is not None
        return bool(self.available_clis())

    def generate_turn(self, *, actor, seat_role, prompt, context):
        ctx = context if isinstance(context, dict) else {}
        effective_isolated = (
            self.isolated
            or bool(ctx.get("isolated"))
            or ctx.get("visibility") == "multi_human"
        )
        cli_name, exe_path, base_args = self.resolve_cli(actor, isolated=effective_isolated)
        if not cli_name:
            raise DriverUnavailableError(f"未检测到可用于 {actor} 的本机只读 CLI")

        def _invoke(run_cwd):
            from .discussion import _wrap_windows_shim

            run_env = _clean_env()
            if cli_name == "agy" or Path(exe_path).name == "agy":
                if os.name == "nt" or len(prompt) > 2048:
                    argv = _wrap_windows_shim([exe_path, *base_args, "-p", "-"], run_env)
                    run_input = prompt.encode("utf-8")
                else:
                    argv = [exe_path, *base_args, f"-p={prompt}"]
                    run_input = b""
            else:
                args = list(base_args)
                if effective_isolated and cli_name == "hermes" and run_cwd and "--in" not in args:
                    args.extend(["--in", run_cwd])
                argv = _wrap_windows_shim([exe_path, *args], run_env)
                run_input = prompt.encode("utf-8")
            try:
                if self._runner is subprocess.run:
                    return _run_subprocess_bounded(
                        argv,
                        cwd=run_cwd,
                        env=run_env,
                        input_bytes=run_input,
                        timeout=self.timeout,
                        creationflags=_creationflags(),
                    )
                return self._runner(
                    argv,
                    input=run_input,
                    cwd=run_cwd,
                    env=run_env,
                    capture_output=True,
                    timeout=self.timeout,
                    shell=False,
                    check=False,
                    creationflags=_creationflags(),
                )
            except subprocess.TimeoutExpired:
                raise DriverError(f"本机 CLI ({cli_name}) 执行超时（{self.timeout}s）") from None
            except OSError as exc:
                raise DriverUnavailableError(f"启动本机 CLI ({cli_name}) 失败：{type(exc).__name__}") from None

        if effective_isolated:
            with private_tempdir(tempfile.gettempdir(), prefix="relay-rt-") as temp_path:
                proc = _invoke(str(temp_path))
        else:
            run_cwd = str(self.cwd) if (self.cwd and self.cwd.is_dir()) else None
            proc = _invoke(run_cwd)

        if proc.returncode != 0:
            raise DriverError(f"本机 CLI ({cli_name}) 返回非零退出码 {proc.returncode}")
        raw_out = proc.stdout[:MAX_DRIVER_OUTPUT_BYTES] if isinstance(proc.stdout, bytes) else str(proc.stdout).encode("utf-8")[:MAX_DRIVER_OUTPUT_BYTES]
        text_out = raw_out.decode("utf-8", errors="replace").strip()
        if not text_out:
            raise DriverError(f"本机 CLI ({cli_name}) 未输出任何正文")
        turn = parse_structured_turn(text_out)
        turn.driver_meta.update({"driver": self.name, "cli": cli_name, "isolated": effective_isolated})
        return turn


def synthesize_consensus_proposal(rt, seat_agreement, suggested_verifications=()):
    """Build a structured owner sign-off proposal without ever auto-signing."""
    ai_seats = [
        p["actor"] for p in rt.get("participants", [])
        if p.get("role") == "participant" and p.get("status", "active") == "active"
    ]
    turns = [t for t in (rt.get("turns") or []) if _is_prompt_eligible_turn(t)]
    verifications = rt.get("verifications") or []

    agreed_seats = [a for a in ai_seats if seat_agreement.get(a)]
    pending_seats = [a for a in ai_seats if not seat_agreement.get(a)]
    consensus_reached = bool(ai_seats) and not pending_seats

    consensus_points = []
    seen_cons = set()
    dissents = []
    seen_dissents = set()
    proposals = []

    for t in turns:
        if t.get("role") != "participant":
            continue
        stance = t.get("stance")
        body = scrub_private_text(t.get("text", "")).strip()
        if not body:
            continue
        short = body[:480]
        if stance == "proposal":
            proposals.append(short)
            if short not in seen_cons and len(consensus_points) < 20:
                seen_cons.add(short)
                consensus_points.append(short)
        elif stance == "agree":
            if short not in seen_cons and len(consensus_points) < 20:
                seen_cons.add(short)
                consensus_points.append(short)
        elif stance == "disagree":
            key = (t["actor"], short)
            if key not in seen_dissents and len(dissents) < 20:
                seen_dissents.add(key)
                dissents.append({"actor": t["actor"], "point": short})
        elif stance == "question" and not seat_agreement.get(t["actor"]):
            key = (t["actor"], short)
            if key not in seen_dissents and len(dissents) < 20:
                seen_dissents.add(key)
                dissents.append({"actor": t["actor"], "point": short})

    if proposals:
        lead = proposals[-1]
    elif consensus_points:
        lead = consensus_points[-1]
    elif turns:
        lead = scrub_private_text(turns[-1].get("text", "")).strip()[:480]
    else:
        lead = f"议题「{rt['topic']}」尚待继续讨论"

    ver_pass = sum(1 for v in verifications if v.get("exit_code") == 0)
    ver_fail = len(verifications) - ver_pass
    status_prefix = "多方已达成收敛建议（待机主最终签收）" if consensus_reached else "阶段性汇总建议（尚有未完全收敛席位，待机主裁决）"
    ev_suffix = f"；只读核验 {ver_pass} 通过 / {ver_fail} 失败" if verifications else ""
    decision = scrub_private_text(f"{status_prefix}：{lead}{ev_suffix}")[:2000]

    return {
        "ready_for_signoff": bool(turns),
        "consensus_reached": consensus_reached,
        "decision": decision,
        "consensus": consensus_points[:20],
        "dissents": dissents[:20],
        "evidence_count": len(verifications),
        "verifications": [
            {"id": v["id"], "project": v["project"], "command": v["command"],
             "exit_code": v["exit_code"], "summary": v["summary"]}
            for v in verifications
        ],
        "agreed_seats": agreed_seats,
        "pending_seats": pending_seats,
        "suggested_verifications": list(suggested_verifications)[:10],
        "auto_signed": False,
    }


def select_driver(driver_choice="auto", *, driver=None, server=None, state=None, dry_run=False, isolated=False):
    if driver is not None:
        return driver
    injected = getattr(server, "roundtable_driver", None) if server is not None else None
    if injected is not None:
        return injected
    if dry_run or driver_choice == "mock":
        return MockDriver()
    if driver_choice == "gateway":
        gw = ModelGatewayDriver(state=state, server=server)
        if not gw.is_available():
            raise Fault(503, "本地模型网关未就绪，无法以 gateway 驱动执行自主圆桌")
        return gw
    if driver_choice == "cli":
        cli = LocalCLIDriver(isolated=isolated)
        if not cli.is_available():
            raise Fault(503, "未检测到可用的本机只读 CLI（codex/claude/hermes/opencode/agy）")
        return cli
    # auto: prefer local model gateway when live, then local CLI.
    gw = ModelGatewayDriver(state=state, server=server)
    if gw.is_available():
        return gw
    cli = LocalCLIDriver(isolated=isolated)
    if cli.is_available():
        return cli
    raise Fault(
        503,
        "未检测到运行中的本地模型网关或本机只读 CLI；请启动模型网关，或传入 dry_run=true / driver='mock' 预览",
    )


def _active_local_ai_participants(participants, target_set=None):
    items = []
    for p in (participants or ()):
        if not isinstance(p, dict):
            continue
        if p.get("role") != "participant":
            continue
        if p.get("status", "active") != "active":
            continue
        if p.get("agent_mode", "host_local") != "host_local":
            continue
        if target_set is not None and p.get("actor") not in target_set:
            continue
        items.append(p)
    return items


def _latest_human_turn_seq(turns):
    return max(
        (
            t["seq"]
            for t in (turns or ())
            if isinstance(t, dict)
            and t.get("role") in ("moderator", "human")
            and t.get("stance") != "verification"
            and t.get("approval_state", "published") == "published"
            and not t.get("excluded_from_context")
            and not t.get("redacted")
        ),
        default=0,
    )


def _active_event_actors(roundtable_mod, rt, server=None):
    active_parts = [p for p in (rt.get("participants") or []) if p.get("status", "active") == "active"]
    return roundtable_mod._event_actors(
        active_parts,
        scope=rt.get("scope"),
        server=server,
    )


def orchestrate_roundtable(
    store,
    actor,
    rt_id,
    data=None,
    *,
    driver=None,
    server=None,
    state=None,
    catalog_path=None,
    isolated=False,
    _allow_command_human=False,
    _allow_mention_trigger=False,
    _allow_beyond_max_rounds=False,
):
    """Run a bounded autonomous multi-round debate loop on an existing roundtable.

    Never auto-signs conclusions on behalf of the human moderator.
    Stops immediately if human pauses (`status == 'paused'`), all active local seats agree,
    `round_number > max_rounds`, `steps_run >= max_steps`, or no active `host_local` AI seats exist.
    """
    from . import roundtable

    data = data or {}
    allowed_fields = {
        "max_steps",
        "verify_commands",
        "auto_conclude_proposal",
        "dry_run",
        "driver",
        "target_actors",
        "key",
    }
    if data.keys() - allowed_fields:
        raise Fault(400, "自主编排参数包含未允许字段")

    dry_run = bool(data.get("dry_run", False))
    auto_proposal = bool(data.get("auto_conclude_proposal", True))
    driver_choice = data.get("driver", "auto")
    if not isinstance(driver_choice, str) or driver_choice not in {"auto", "gateway", "cli", "mock"}:
        raise Fault(400, "driver 须为 auto、gateway、cli 或 mock")

    raw_max_steps = data.get("max_steps")
    if raw_max_steps is not None:
        if type(raw_max_steps) is not int or not 1 <= raw_max_steps <= 48:
            raise Fault(400, "max_steps 须为 1 至 48 的整数")

    verify_commands = data.get("verify_commands") or []
    if not isinstance(verify_commands, list) or len(verify_commands) > 6:
        raise Fault(400, "verify_commands 须为最多 6 条只读核验指令列表")

    raw_targets = data.get("target_actors")
    target_set = None
    if raw_targets is not None:
        if not isinstance(raw_targets, list) or len(raw_targets) > 32 or not all(
            isinstance(x, str) and x.strip() for x in raw_targets
        ):
            raise Fault(400, "target_actors 须为非空字符串数组（最多 32 项）")
        cleaned_targets = [x.strip() for x in raw_targets if x.strip()]
        if cleaned_targets:
            target_set = set(cleaned_targets)

    rt = roundtable.get_roundtable(store, actor, rt_id)
    can_run = roundtable._can_facilitate(store, actor, rt)
    if not can_run and (_allow_command_human or _allow_mention_trigger):
        seat = next(
            (
                p for p in (rt.get("participants") or [])
                if p.get("actor") == actor and p.get("status", "active") == "active"
            ),
            None,
        )
        can_run = bool(
            seat
            and (
                seat.get("role") == "moderator"
                or (seat.get("role") == "human" and (_allow_mention_trigger or seat.get("can_command_ai")))
                or actor == store.owner_id
            )
        )
    if not can_run:
        raise Fault(403, "仅圆桌主持人或授权统筹官可启动圆桌自主编排")
    if rt["status"] in {"converged", "closed"}:
        raise Fault(409, f"本圆桌已结束（{rt['status']}），无法继续自主编排")

    effective_state = state if state is not None else (getattr(server, "state", None) if server is not None else None)
    effective_catalog = catalog_path if catalog_path is not None else (
        getattr(server, "project_catalog_path", None) if server is not None else None
    )

    # Validate verify_commands upfront against the strict read-only sandbox allowlist.
    parsed_verifies = []
    bound_aliases = [b["alias"] for b in (rt.get("project_bindings") or [])]
    for idx, item in enumerate(verify_commands):
        if isinstance(item, str):
            if len(bound_aliases) != 1:
                raise Fault(400, f"verify_commands[{idx}] 缺少 project 且当前圆桌未唯一绑定项目")
            proj = bound_aliases[0]
            cmd = item
        elif isinstance(item, dict) and not (item.keys() - {"project", "command"}):
            cmd = item.get("command")
            proj = item.get("project") or (bound_aliases[0] if len(bound_aliases) == 1 else "")
            if not isinstance(proj, str) or not proj.strip():
                raise Fault(400, f"verify_commands[{idx}] 须指定绑定项目 project")
            proj = proj.strip()
        else:
            raise Fault(400, f"verify_commands[{idx}] 格式无效")
        if proj not in bound_aliases:
            raise Fault(400, f"verify_commands[{idx}] 的项目 {proj} 不在本圆桌绑定列表中")
        validate_verify_command(cmd)
        parsed_verifies.append({"project": proj, "command": cmd})

    # Filter strictly to active host_local AI seats; never raise IndexError when none exist!
    ai_participants = _active_local_ai_participants(rt.get("participants", []), target_set=target_set)
    ai_seats = [p["actor"] for p in ai_participants]
    seat_roles = {p["actor"]: p.get("seat_role", "participant") for p in ai_participants}

    if not ai_seats:
        proposal = synthesize_consensus_proposal(rt, {}) if auto_proposal else None
        return {
            "roundtable": rt,
            "dry_run": dry_run,
            "driver": driver.name if driver is not None else "none",
            "steps_run": 0,
            "stopped_reason": "no_local_ai_seats",
            "consensus_reached": False,
            "verifications_run": [],
            "planned_verifications": parsed_verifies if dry_run else [],
            "simulated_turns": [],
            "project_context": None,
            "consensus_proposal": proposal,
        }

    is_isolated = bool(isolated) or (rt.get("visibility") == "multi_human")
    active_driver = select_driver(
        driver_choice,
        driver=driver,
        server=server,
        state=effective_state,
        dry_run=dry_run,
        isolated=is_isolated,
    )

    max_rounds = int(rt.get("max_rounds") or 4)
    step_limit = raw_max_steps if raw_max_steps is not None else min(48, max(1, len(ai_seats) * max_rounds))

    # Immediate check if already paused.
    if rt["status"] == "paused":
        proposal = synthesize_consensus_proposal(rt, {}) if auto_proposal else None
        return {
            "roundtable": rt,
            "dry_run": dry_run,
            "driver": active_driver.name,
            "steps_run": 0,
            "stopped_reason": "paused",
            "consensus_reached": False,
            "verifications_run": [],
            "planned_verifications": parsed_verifies if dry_run else [],
            "simulated_turns": [],
            "project_context": None,
            "consensus_proposal": proposal,
        }

    # Execute requested allowlisted sandbox verifications before debate so seats see real evidence.
    verifications_run = []
    if parsed_verifies and not dry_run:
        for spec in parsed_verifies:
            res = roundtable.verify_roundtable(
                store,
                actor,
                rt_id,
                {"project": spec["project"], "command": spec["command"]},
                server=server,
                state=effective_state,
                catalog_path=effective_catalog,
            )
            verifications_run.append(res["verification"])
        rt = roundtable.get_roundtable(store, actor, rt_id)

    project_context = load_project_context(
        store,
        rt["scope"],
        rt.get("project_bindings") or [],
        state=effective_state,
        catalog_path=effective_catalog,
        rt=rt,
    )

    seat_agreement = {}
    suggested_verifications = []
    simulated_turns = []
    steps_run = 0
    dry_round_steps = 0
    stopped_reason = "max_steps"
    last_human_seq = _latest_human_turn_seq(rt.get("turns", []))
    last_ai_speaker = None

    # Working copy for dry_run simulation (zero DB writes).
    working_rt = json.loads(json.dumps(rt)) if dry_run else rt
    req_prefix = str(data.get("key") or f"orch-{rt_id[:8]}")[:120]

    while steps_run < step_limit:
        if not dry_run:
            working_rt = roundtable.get_roundtable(store, actor, rt_id)
        if working_rt["status"] == "paused":
            stopped_reason = "paused"
            break
        if working_rt["status"] in {"converged", "closed"}:
            stopped_reason = working_rt["status"]
            break
        if not _allow_beyond_max_rounds and int(working_rt["round_number"]) > max_rounds:
            stopped_reason = "max_rounds"
            break

        # Re-evaluate active host_local seats each iteration in case seats changed mid-run.
        cur_ai_participants = _active_local_ai_participants(working_rt.get("participants", []), target_set=target_set)
        ai_seats = [p["actor"] for p in cur_ai_participants]
        seat_roles = {p["actor"]: p.get("seat_role", "participant") for p in cur_ai_participants}
        if not ai_seats:
            stopped_reason = "no_local_ai_seats"
            break

        # Detect any new human (moderator OR collaborator) published interjection and reset prior convergence flags.
        cur_human_seq = _latest_human_turn_seq(working_rt.get("turns", []))
        if cur_human_seq > last_human_seq:
            seat_agreement.clear()
            last_human_seq = cur_human_seq

        speaker = working_rt.get("next_speaker")
        if not speaker or speaker not in seat_roles:
            if last_ai_speaker in ai_seats:
                speaker = ai_seats[(ai_seats.index(last_ai_speaker) + 1) % len(ai_seats)]
            else:
                speaker = ai_seats[0]
        # Enforce allow_repeated_speaker=False whenever >= 2 active local AI seats exist.
        if len(ai_seats) >= 2 and speaker == last_ai_speaker:
            speaker = ai_seats[(ai_seats.index(speaker) + 1) % len(ai_seats)]
        seat_role = seat_roles[speaker]

        prompt = build_debate_prompt(
            working_rt,
            actor=speaker,
            seat_role=seat_role,
            project_context=project_context,
            verifications=working_rt.get("verifications") or [],
            store=None if dry_run else store,
            dry_run=dry_run,
            state=effective_state,
        )
        ctx = {
            "roundtable_id": rt_id,
            "scope": working_rt["scope"],
            "topic": working_rt["topic"],
            "visibility": working_rt.get("visibility", "owner_only"),
            "isolated": is_isolated,
            "round_number": working_rt["round_number"],
            "max_rounds": max_rounds,
            "turns": [t for t in (working_rt.get("turns") or []) if _is_prompt_eligible_turn(t)],
            "materials": [m for m in (working_rt.get("materials") or []) if not (isinstance(m, dict) and m.get("withdrawn"))],
            "context_cards": [c for c in (working_rt.get("context_cards") or []) if _is_active_card(c)],
            "compactions": working_rt.get("compactions") or [],
            "verifications": working_rt.get("verifications") or [],
            "project_context": project_context,
            "participants": working_rt.get("participants") or [],
        }

        try:
            turn_out = active_driver.generate_turn(
                actor=speaker, seat_role=seat_role, prompt=prompt, context=ctx
            )
        except DriverError as exc:
            stopped_reason = "driver_error"
            if steps_run == 0:
                raise Fault(502, f"圆桌自主发言驱动失败：{exc}") from None
            break

        if turn_out.suggested_verify:
            suggested_verifications.append({
                "actor": speaker,
                "round_number": working_rt["round_number"],
                "suggestion": turn_out.suggested_verify,
            })

        if dry_run:
            seq = (working_rt["turns"][-1]["seq"] + 1) if working_rt.get("turns") else 1
            sim_turn = {
                "id": f"dryrun-{seq}",
                "seq": seq,
                "round_number": working_rt["round_number"],
                "actor": speaker,
                "role": "participant",
                "seat_role": seat_role,
                "stance": turn_out.stance,
                "text": turn_out.text,
                "reply_to": turn_out.reply_to,
                "agree_to_conclude": turn_out.agree_to_conclude,
                "approval_state": "published",
                "created_at": working_rt["updated_at"],
            }
            working_rt.setdefault("turns", []).append(sim_turn)
            simulated_turns.append(sim_turn)
            idx = ai_seats.index(speaker)
            next_idx = (idx + 1) % len(ai_seats)
            working_rt["next_speaker"] = ai_seats[next_idx]
            dry_round_steps += 1
            if dry_round_steps >= len(ai_seats):
                working_rt["round_number"] = int(working_rt["round_number"]) + 1
                dry_round_steps = 0
        else:
            # Re-check pause state right before persisting in case human paused while driver ran!
            latest = roundtable.get_roundtable(store, actor, rt_id)
            if latest["status"] == "paused":
                stopped_reason = "paused"
                working_rt = latest
                break
            if latest["status"] in {"converged", "closed"}:
                stopped_reason = latest["status"]
                working_rt = latest
                break
            turn_payload = {
                "text": turn_out.text,
                "stance": turn_out.stance,
                "key": f"{req_prefix}-s{steps_run + 1}-{speaker}"[:160],
            }
            if turn_out.reply_to:
                turn_payload["reply_to"] = turn_out.reply_to
            try:
                working_rt = roundtable.add_turn(store, speaker, rt_id, turn_payload, server=server)
            except Fault as exc:
                if exc.status == 409:
                    working_rt = roundtable.get_roundtable(store, actor, rt_id)
                    stopped_reason = working_rt["status"]
                    break
                raise

        steps_run += 1
        last_ai_speaker = speaker
        if turn_out.agree_to_conclude and turn_out.stance != "disagree":
            seat_agreement[speaker] = True
        else:
            seat_agreement[speaker] = False

        # Re-check human interjections that may have landed while the driver was running.
        post_human_seq = _latest_human_turn_seq(working_rt.get("turns", []))
        if post_human_seq > last_human_seq:
            seat_agreement.clear()
            last_human_seq = post_human_seq

        if ai_seats and all(seat_agreement.get(seat) for seat in ai_seats):
            stopped_reason = "consensus"
            break

        if not _allow_beyond_max_rounds and int(working_rt["round_number"]) > max_rounds:
            stopped_reason = "max_rounds"
            break

    final_rt = roundtable.get_roundtable(store, actor, rt_id) if not dry_run else working_rt
    consensus_reached = bool(ai_seats) and all(seat_agreement.get(seat) for seat in ai_seats)
    proposal = (
        synthesize_consensus_proposal(final_rt, seat_agreement, suggested_verifications)
        if auto_proposal else None
    )

    if not dry_run:
        roundtable._emit_event(
            "roundtable.orchestrated",
            {
                "roundtable_id": rt_id,
                "steps_run": steps_run,
                "stopped_reason": stopped_reason,
                "consensus_reached": consensus_reached,
                "evidence_count": len(final_rt.get("verifications") or []),
            },
            server=server,
            actors=_active_event_actors(roundtable, final_rt, server=server),
        )

    return {
        "roundtable": final_rt if not dry_run else roundtable.get_roundtable(store, actor, rt_id),
        "dry_run": dry_run,
        "driver": active_driver.name,
        "steps_run": steps_run,
        "stopped_reason": stopped_reason,
        "consensus_reached": consensus_reached,
        "verifications_run": verifications_run,
        "planned_verifications": parsed_verifies if dry_run else [],
        "simulated_turns": simulated_turns,
        "project_context": project_context,
        "consensus_proposal": proposal,
    }


MAX_QUEUED_JOBS_PER_RT = 8
_MENTION_SUPPRESS = threading.local()


@contextmanager
def _suppress_mention_hook():
    depth = getattr(_MENTION_SUPPRESS, "depth", 0)
    _MENTION_SUPPRESS.depth = depth + 1
    try:
        yield
    finally:
        _MENTION_SUPPRESS.depth = max(0, getattr(_MENTION_SUPPRESS, "depth", 1) - 1)


def _is_mention_hook_suppressed():
    return getattr(_MENTION_SUPPRESS, "depth", 0) > 0


class RoundtableExecutor:
    """Per-roundtable serialized async & sync job executor preventing overlapping AI runs."""

    def __init__(self, *, max_queued_per_rt=MAX_QUEUED_JOBS_PER_RT):
        self._guard = threading.Lock()
        self._cond = threading.Condition(self._guard)
        self._locks = {}
        self._queues = {}
        self._workers = {}
        self._status = {}
        self._mention_triggers = {}
        self._max_queued = max(1, int(max_queued_per_rt))

    def _lock_for(self, rt_id):
        with self._guard:
            lock = self._locks.get(rt_id)
            if lock is None:
                lock = threading.Lock()
                self._locks[rt_id] = lock
            return lock

    def _ensure_status_locked(self, rt_id):
        st = self._status.get(rt_id)
        if st is None:
            st = {
                "roundtable_id": rt_id,
                "state": "idle",
                "running": False,
                "queued": 0,
                "active_job": None,
                "last_job": None,
                "last_error": None,
                "updated_at": None,
            }
            self._status[rt_id] = st
        return st

    def status(self, rt_id):
        with self._guard:
            st = self._status.get(rt_id)
            if st is None:
                return {
                    "roundtable_id": rt_id,
                    "state": "idle",
                    "running": False,
                    "queued": 0,
                    "active_job": None,
                    "last_job": None,
                    "last_error": None,
                    "updated_at": None,
                }
            return {
                "roundtable_id": rt_id,
                "state": st["state"],
                "running": st["running"],
                "queued": st["queued"],
                "active_job": dict(st["active_job"]) if st["active_job"] else None,
                "last_job": dict(st["last_job"]) if st["last_job"] else None,
                "last_error": st["last_error"],
                "updated_at": st["updated_at"],
            }

    def try_consume_mention_budget(self, rt_id, actor, turn_id, budget_limit):
        """Atomically check & consume per-human mention budget for a roundtable."""
        limit = max(0, int(budget_limit))
        key = (rt_id, actor)
        marker = str(turn_id or uuid.uuid4().hex)
        with self._guard:
            seen = self._mention_triggers.setdefault(key, set())
            if marker in seen:
                return False, len(seen), limit
            if len(seen) >= limit:
                return False, len(seen), limit
            seen.add(marker)
            return True, len(seen), limit

    def run_sync(self, rt_id, fn, *, job_meta=None):
        """Execute a callable synchronously while holding the per-roundtable serialization lock."""
        rt_lock = self._lock_for(rt_id)
        meta = dict(job_meta or {})
        meta.setdefault("job_id", uuid.uuid4().hex[:12])
        meta.setdefault("started_at", timestamp())
        with rt_lock:
            with self._guard:
                st = self._ensure_status_locked(rt_id)
                st["state"] = "running"
                st["running"] = True
                st["active_job"] = dict(meta)
                st["updated_at"] = timestamp()
            err_msg = None
            try:
                return fn()
            except Exception as exc:
                err_msg = scrub_private_text(str(exc))[:300]
                raise
            finally:
                done_meta = dict(meta)
                done_meta["finished_at"] = timestamp()
                if err_msg:
                    done_meta["error"] = err_msg
                with self._guard:
                    st = self._ensure_status_locked(rt_id)
                    q = self._queues.get(rt_id)
                    q_len = len(q) if q else 0
                    st["queued"] = q_len
                    st["active_job"] = None
                    st["last_job"] = done_meta
                    st["last_error"] = err_msg
                    if q_len == 0 and rt_id not in self._workers:
                        st["state"] = "idle"
                        st["running"] = False
                    st["updated_at"] = timestamp()
                    self._cond.notify_all()

    def submit(self, rt_id, fn, *, job_meta=None):
        """Enqueue a callable to run asynchronously & serially on this roundtable's worker thread."""
        meta = dict(job_meta or {})
        meta.setdefault("job_id", uuid.uuid4().hex[:12])
        meta.setdefault("queued_at", timestamp())
        with self._guard:
            q = self._queues.setdefault(rt_id, deque())
            if len(q) >= self._max_queued:
                raise Fault(429, "该圆桌排队中的 AI 研讨任务过多，请稍候再试")
            q.append((fn, meta))
            st = self._ensure_status_locked(rt_id)
            st["queued"] = len(q)
            st["state"] = "running"
            st["running"] = True
            st["updated_at"] = timestamp()
            worker = self._workers.get(rt_id)
            if worker is None or not worker.is_alive():
                t = threading.Thread(
                    target=self._worker_loop,
                    args=(rt_id,),
                    name=f"rt-exec-{str(rt_id)[:8]}",
                    daemon=True,
                )
                self._workers[rt_id] = t
                t.start()
        return meta["job_id"]

    def _worker_loop(self, rt_id):
        rt_lock = self._lock_for(rt_id)
        while True:
            with self._guard:
                q = self._queues.get(rt_id)
                if not q:
                    self._workers.pop(rt_id, None)
                    st = self._ensure_status_locked(rt_id)
                    st["running"] = False
                    st["state"] = "idle"
                    st["queued"] = 0
                    st["active_job"] = None
                    st["updated_at"] = timestamp()
                    self._cond.notify_all()
                    return
                fn, meta = q.popleft()
                st = self._ensure_status_locked(rt_id)
                st["queued"] = len(q)
                st["running"] = True
                st["state"] = "running"
                meta = dict(meta)
                meta["started_at"] = timestamp()
                st["active_job"] = dict(meta)
                st["updated_at"] = timestamp()

            err_msg = None
            with rt_lock:
                try:
                    fn()
                except Exception as exc:
                    err_msg = scrub_private_text(str(exc))[:300]

            done_meta = dict(meta)
            done_meta["finished_at"] = timestamp()
            if err_msg:
                done_meta["error"] = err_msg
            with self._guard:
                st = self._ensure_status_locked(rt_id)
                q = self._queues.get(rt_id)
                st["queued"] = len(q) if q else 0
                st["active_job"] = None
                st["last_job"] = done_meta
                st["last_error"] = err_msg
                st["updated_at"] = timestamp()
                self._cond.notify_all()

    def wait_idle(self, rt_id, timeout=5.0):
        """Block until all queued and active jobs for `rt_id` finish (primarily for tests)."""
        import time as _time
        deadline = _time.monotonic() + max(0.0, float(timeout))
        with self._cond:
            while True:
                st = self._status.get(rt_id)
                q = self._queues.get(rt_id)
                worker = self._workers.get(rt_id)
                idle = (
                    (not st or not st.get("running"))
                    and (not q or len(q) == 0)
                    and (worker is None or not worker.is_alive())
                )
                if idle:
                    return True
                remaining = deadline - _time.monotonic()
                if remaining <= 0:
                    return False
                self._cond.wait(timeout=min(remaining, 0.2))


_EXECUTOR_LOCK = threading.Lock()
_EXECUTOR = None


def get_executor():
    global _EXECUTOR
    with _EXECUTOR_LOCK:
        if _EXECUTOR is None:
            _EXECUTOR = RoundtableExecutor()
        return _EXECUTOR


def get_executor_status(rt_id):
    return get_executor().status(rt_id)


def command_discuss(
    store,
    actor,
    rt_id,
    data=None,
    *,
    server=None,
    driver=None,
    state=None,
    catalog_path=None,
):
    """Explicit human command to trigger bounded AI discussion (A1.5 quiet-listen + command-discuss).

    Validates active moderator, active human with `can_command_ai == 1`, or active owner.
    Optionally posts a directive anchor turn, emits SSE `roundtable.command_discuss` to active seats
    (including listening BYOA agents), and executes `host_local` seats via `RoundtableExecutor`.
    """
    from . import roundtable
    from .cloud_actor import canonical_id

    roundtable.setup(store)
    store.check_access(actor)
    try:
        rt_id = canonical_id(rt_id)
    except Exception as exc:
        raise Fault(400, "roundtable_id 格式无效") from exc

    data = data or {}
    allowed_fields = {
        "directive",
        "target_actors",
        "rounds",
        "async_run",
        "driver",
        "dry_run",
        "verify_commands",
        "auto_conclude_proposal",
        "key",
    }
    if data.keys() - allowed_fields:
        raise Fault(400, "指挥 AI 研讨参数包含未允许字段")

    raw_directive = data.get("directive")
    if raw_directive is None:
        directive = ""
    elif isinstance(raw_directive, str):
        directive = raw_directive.strip()
        if len(directive) > MAX_TURN_CHARS:
            raise Fault(400, f"directive 不能超过 {MAX_TURN_CHARS} 字符")
        if directive and PRIVATE_MATERIAL.search(directive):
            raise Fault(400, "directive 含私人凭据或敏感标记，不能进入圆桌共享空间")
    else:
        raise Fault(400, "directive 须为字符串")

    raw_rounds = data.get("rounds", 1)
    if type(raw_rounds) is not int or not (1 <= raw_rounds <= 6):
        raise Fault(400, "rounds 须为 1 至 6 的整数")
    rounds = raw_rounds

    raw_async = data.get("async_run", True)
    if not isinstance(raw_async, bool):
        raise Fault(400, "async_run 须为布尔值")
    async_run = raw_async

    raw_targets = data.get("target_actors")
    requested_targets = None
    if raw_targets is not None:
        if not isinstance(raw_targets, list) or len(raw_targets) > 32 or not all(
            isinstance(x, str) and x.strip() for x in raw_targets
        ):
            raise Fault(400, "target_actors 须为非空字符串数组（最多 32 项）")
        cleaned = list(dict.fromkeys(x.strip() for x in raw_targets if x.strip()))
        if cleaned:
            requested_targets = cleaned

    raw_key = data.get("key")
    if raw_key is None or raw_key == "":
        req_key = uuid.uuid4().hex[:16]
    elif isinstance(raw_key, str) and raw_key.strip() and len(raw_key.strip()) <= 160:
        req_key = raw_key.strip()
    else:
        raise Fault(400, "key 须为 1-160 字字符串")

    rt = roundtable.get_roundtable(store, actor, rt_id)
    if rt["status"] in {"converged", "closed"}:
        raise Fault(409, f"本圆桌已结束（{rt['status']}），无法指挥 AI 研讨")
    if rt["status"] == "paused":
        raise Fault(409, "本圆桌当前已暂停，请先恢复后再指挥 AI 研讨")

    seat = next(
        (
            p for p in (rt.get("participants") or [])
            if p.get("actor") == actor and p.get("status", "active") == "active"
        ),
        None,
    )
    authorized = False
    if seat is not None:
        if seat.get("role") == "moderator":
            authorized = True
        elif seat.get("role") == "human" and bool(seat.get("can_command_ai")):
            authorized = True
        elif actor == store.owner_id:
            authorized = True
    elif actor == store.owner_id and rt.get("moderator") == actor:
        authorized = True
    elif roundtable._can_facilitate(store, actor, rt):
        authorized = True

    if not authorized:
        raise Fault(403, "仅圆桌主持人或获授指挥权限（can_command_ai）的在席人类可指挥 AI 展开讨论")

    all_active_ai = [
        p for p in (rt.get("participants") or [])
        if p.get("role") == "participant" and p.get("status", "active") == "active"
    ]
    active_ai_ids = {p["actor"] for p in all_active_ai}
    if requested_targets is not None:
        invalid = [t for t in requested_targets if t not in active_ai_ids]
        if invalid:
            raise Fault(400, f"以下目标不是本圆桌在席 AI 成员：{', '.join(invalid)}")
        target_set = set(requested_targets)
        selected_ai = [p for p in all_active_ai if p["actor"] in target_set]
    else:
        selected_ai = list(all_active_ai)

    selected_local = [p["actor"] for p in selected_ai if p.get("agent_mode", "host_local") == "host_local"]
    selected_byoa = [p["actor"] for p in selected_ai if p.get("agent_mode", "host_local") == "byoa_mcp"]

    # Post human directive anchor turn so BOTH host_local and BYOA agents see the exact instruction.
    anchor_turn_id = None
    if directive:
        anchor_stance = "moderation" if (seat is None or seat.get("role") == "moderator") else "analysis"
        anchor_key = f"cmd-anchor-{req_key}"[:160]
        with _suppress_mention_hook():
            rt = roundtable.add_turn(
                store,
                actor,
                rt_id,
                {"text": directive, "stance": anchor_stance, "key": anchor_key},
                server=server,
            )
        anchor_turn = next(
            (t for t in reversed(rt.get("turns") or []) if t.get("actor") == actor),
            None,
        )
        if anchor_turn is not None:
            anchor_turn_id = anchor_turn.get("id")

    job_id = f"cmd-{req_key[:16]}"
    roundtable._emit_event(
        "roundtable.command_discuss",
        {
            "roundtable_id": rt_id,
            "job_id": job_id,
            "commanded_by": actor,
            "directive": directive[:400],
            "rounds": rounds,
            "target_actors": [*selected_local, *selected_byoa],
            "local_targets": selected_local,
            "byoa_targets": selected_byoa,
            "async_run": async_run,
            "anchor_turn_id": anchor_turn_id,
        },
        server=server,
        actors=_active_event_actors(roundtable, rt, server=server),
    )

    if not selected_local:
        return {
            "ok": True,
            "roundtable_id": rt_id,
            "job_id": job_id,
            "async_run": async_run,
            "status": "byoa_notified" if selected_byoa else "no_local_ai_seats",
            "stopped_reason": "no_local_ai_seats",
            "steps_run": 0,
            "consensus_reached": False,
            "local_targets": [],
            "byoa_targets": selected_byoa,
            "anchor_turn_id": anchor_turn_id,
            "roundtable": rt,
            "executor_status": get_executor_status(rt_id),
        }

    max_steps = min(48, rounds * max(1, len(selected_local)))
    is_isolated = rt.get("visibility") == "multi_human"
    orch_data = {
        "max_steps": max_steps,
        "target_actors": selected_local,
        "driver": data.get("driver", "auto"),
        "dry_run": bool(data.get("dry_run", False)),
        "auto_conclude_proposal": bool(data.get("auto_conclude_proposal", True)),
        "key": f"cmd-{req_key}"[:120],
    }
    if data.get("verify_commands"):
        orch_data["verify_commands"] = data["verify_commands"]

    executor = get_executor()
    job_meta = {
        "job_id": job_id,
        "kind": "command_discuss",
        "actor": actor,
        "rounds": rounds,
        "local_targets": list(selected_local),
    }

    def _execute_orchestration():
        try:
            res = orchestrate_roundtable(
                store,
                actor,
                rt_id,
                orch_data,
                driver=driver,
                server=server,
                state=state,
                catalog_path=catalog_path,
                isolated=is_isolated,
                _allow_command_human=True,
                _allow_beyond_max_rounds=True,
            )
            if async_run:
                latest_rt = res.get("roundtable") or rt
                roundtable._emit_event(
                    "roundtable.command_discuss_completed",
                    {
                        "roundtable_id": rt_id,
                        "job_id": job_id,
                        "steps_run": res.get("steps_run", 0),
                        "stopped_reason": res.get("stopped_reason"),
                        "consensus_reached": res.get("consensus_reached", False),
                    },
                    server=server,
                    actors=_active_event_actors(roundtable, latest_rt, server=server),
                )
            return res
        except Exception as exc:
            if async_run:
                roundtable._emit_event(
                    "roundtable.command_discuss_failed",
                    {
                        "roundtable_id": rt_id,
                        "job_id": job_id,
                        "error": scrub_private_text(str(exc))[:300],
                    },
                    server=server,
                    actors=_active_event_actors(roundtable, rt, server=server),
                )
            raise

    if not async_run:
        orch_res = executor.run_sync(rt_id, _execute_orchestration, job_meta=job_meta)
        return {
            "ok": True,
            "roundtable_id": rt_id,
            "job_id": job_id,
            "async_run": False,
            "status": "completed",
            "local_targets": selected_local,
            "byoa_targets": selected_byoa,
            "anchor_turn_id": anchor_turn_id,
            "executor_status": get_executor_status(rt_id),
            **orch_res,
        }

    executor.submit(rt_id, _execute_orchestration, job_meta=job_meta)
    return {
        "ok": True,
        "accepted": True,
        "roundtable_id": rt_id,
        "job_id": job_id,
        "async_run": True,
        "status": "queued",
        "local_targets": selected_local,
        "byoa_targets": selected_byoa,
        "anchor_turn_id": anchor_turn_id,
        "roundtable": rt,
        "executor_status": get_executor_status(rt_id),
    }


def schedule_mention_response(
    store,
    actor,
    rt_id,
    turn_id,
    mentions,
    *,
    server=None,
    driver=None,
    state=None,
    catalog_path=None,
    async_run=True,
):
    """Evaluate `@mention` policy gating after a committed turn and optionally enqueue a 1-step AI response.

    Enforces:
    - Hard Agent-to-Agent block (AI turns can NEVER auto-trigger other AIs via @mention).
    - Room `mention_trigger_policy`: `moderator_only` | `allowlisted_humans` (with `mention_budget_per_human`)
      | `manual_confirm` (emits `roundtable.mention_pending_confirm` SSE to moderator without burning compute).
    - Non-blocking serialized execution on `RoundtableExecutor` (`max_steps=1`) for `host_local` targets.
    """
    from . import roundtable

    if _is_mention_hook_suppressed():
        return {"triggered": False, "reason": "suppressed"}

    cleaned_mentions = []
    for m in (mentions or ()):
        if isinstance(m, str) and m.strip():
            tok = m.strip().lstrip("@")
            if tok and tok not in cleaned_mentions:
                cleaned_mentions.append(tok)
    if not cleaned_mentions:
        return {"triggered": False, "reason": "no_mentions"}

    try:
        rt = roundtable.get_roundtable(store, actor, rt_id)
    except Exception:
        return {"triggered": False, "reason": "inaccessible"}

    if rt.get("status") in {"paused", "converged", "closed"}:
        return {"triggered": False, "reason": f"status_{rt.get('status')}"}

    participants = rt.get("participants") or []
    sender_seat = next(
        (p for p in participants if p.get("actor") == actor and p.get("status", "active") == "active"),
        None,
    )
    sender_ident = store.identities.get(actor, {}) if hasattr(store, "identities") else {}

    # HARD BLOCK: Never allow an AI seat or agent identity to auto-trigger another AI via @mention!
    if (
        (sender_seat is not None and (sender_seat.get("role") == "participant" or sender_seat.get("actor_kind") == "agent"))
        or sender_ident.get("role") == "agent"
    ):
        return {"triggered": False, "reason": "agent_to_agent_blocked"}

    active_ai_map = {
        p["actor"]: p
        for p in participants
        if p.get("role") == "participant" and p.get("status", "active") == "active"
    }
    local_targets = [
        m for m in cleaned_mentions
        if m in active_ai_map and active_ai_map[m].get("agent_mode", "host_local") == "host_local"
    ]
    byoa_targets = [
        m for m in cleaned_mentions
        if m in active_ai_map and active_ai_map[m].get("agent_mode", "host_local") == "byoa_mcp"
    ]
    if not local_targets:
        return {
            "triggered": False,
            "reason": "no_local_targets",
            "byoa_targets": byoa_targets,
        }

    policy = rt.get("mention_trigger_policy") or "moderator_only"
    is_moderator = bool(
        (sender_seat is not None and sender_seat.get("role") == "moderator")
        or actor == rt.get("moderator")
    )

    if policy == "manual_confirm":
        mod_actor = rt.get("moderator")
        confirm_targets = [mod_actor] if mod_actor else []
        roundtable._emit_event(
            "roundtable.mention_pending_confirm",
            {
                "roundtable_id": rt_id,
                "turn_id": turn_id,
                "requested_by": actor,
                "target_actors": local_targets,
                "mentions": cleaned_mentions,
            },
            server=server,
            actors=confirm_targets,
        )
        return {
            "triggered": False,
            "reason": "manual_confirm_pending",
            "pending_confirm": True,
            "target_actors": local_targets,
            "byoa_targets": byoa_targets,
        }

    if policy == "moderator_only":
        if not is_moderator:
            return {
                "triggered": False,
                "reason": "moderator_only_policy",
                "target_actors": local_targets,
                "byoa_targets": byoa_targets,
            }
    elif policy == "allowlisted_humans":
        if not is_moderator:
            if sender_seat is None or sender_seat.get("role") != "human":
                return {"triggered": False, "reason": "not_active_human"}
            budget_raw = rt.get("mention_budget_per_human")
            budget_limit = 6 if budget_raw is None else int(budget_raw)
            allowed, used, limit = get_executor().try_consume_mention_budget(
                rt_id, actor, turn_id, budget_limit
            )
            if not allowed:
                return {
                    "triggered": False,
                    "reason": "mention_budget_exceeded",
                    "budget_used": used,
                    "budget_limit": limit,
                    "target_actors": local_targets,
                }
    else:
        # Unknown policy fails closed to moderator_only.
        if not is_moderator:
            return {"triggered": False, "reason": "policy_denied"}

    executor = get_executor()
    is_isolated = rt.get("visibility") == "multi_human"
    job_id = f"mention-{str(turn_id or uuid.uuid4().hex)[:12]}"
    orch_data = {
        "max_steps": 1,
        "target_actors": [local_targets[0]],
        "auto_conclude_proposal": False,
        "key": f"mention-{str(turn_id or uuid.uuid4().hex)[:24]}"[:120],
    }
    job_meta = {
        "job_id": job_id,
        "kind": "mention_response",
        "actor": actor,
        "turn_id": turn_id,
        "local_targets": [local_targets[0]],
    }

    def _run_mention_step():
        try:
            return orchestrate_roundtable(
                store,
                actor,
                rt_id,
                orch_data,
                driver=driver,
                server=server,
                state=state,
                catalog_path=catalog_path,
                isolated=is_isolated,
                _allow_mention_trigger=True,
                _allow_beyond_max_rounds=True,
            )
        except Fault:
            # Never crash background thread when offline tests have no live model gateway/CLI.
            return None

    if not async_run:
        res = executor.run_sync(rt_id, _run_mention_step, job_meta=job_meta)
        return {
            "triggered": True,
            "job_id": job_id,
            "async_run": False,
            "target_actors": [local_targets[0]],
            "byoa_targets": byoa_targets,
            "result": res,
        }

    try:
        executor.submit(rt_id, _run_mention_step, job_meta=job_meta)
    except Fault as exc:
        return {"triggered": False, "reason": "queue_full", "error": str(exc)}
    return {
        "triggered": True,
        "job_id": job_id,
        "async_run": True,
        "target_actors": [local_targets[0]],
        "byoa_targets": byoa_targets,
    }


def _validate_gateway_team_steps(raw_items, valid_ids, *, default_reviewer=""):
    if not isinstance(raw_items, list) or not (1 <= len(raw_items) <= 12):
        return None
    allowed_fields = {
        "step_key",
        "stage_index",
        "title",
        "assigned_actor",
        "reviewer_actor",
        "role_label",
        "goal",
        "acceptance",
        "depends_on",
        "verify_commands",
        "max_attempts",
        "project",
        "hint",
    }
    cleaned_steps = []
    seen_keys = set()
    for item in raw_items:
        if not isinstance(item, dict) or (item.keys() - allowed_fields):
            return None
        raw_key = item.get("step_key")
        if not isinstance(raw_key, str) or not TEAM_STEP_KEY_RE.fullmatch(raw_key.strip()):
            return None
        step_key = raw_key.strip()
        if step_key in seen_keys:
            return None
        seen_keys.add(step_key)

        stage_index = item.get("stage_index", 0)
        if type(stage_index) is not int or not (0 <= stage_index <= 100):
            return None

        title = item.get("title")
        goal = item.get("goal")
        acceptance = item.get("acceptance")
        assigned_actor = item.get("assigned_actor")
        if (
            not isinstance(title, str) or not (1 <= len(title.strip()) <= 240)
            or not isinstance(goal, str) or not (1 <= len(goal.strip()) <= 2000)
            or not isinstance(acceptance, str) or not (1 <= len(acceptance.strip()) <= 1000)
            or not isinstance(assigned_actor, str) or assigned_actor.strip() not in valid_ids
        ):
            return None
        title = title.strip()
        goal = goal.strip()
        acceptance = acceptance.strip()
        assigned_actor = assigned_actor.strip()
        if PRIVATE_MATERIAL.search(title) or PRIVATE_MATERIAL.search(goal) or PRIVATE_MATERIAL.search(acceptance):
            return None

        role_label = item.get("role_label", "participant")
        if role_label is None:
            role_label = "participant"
        if not isinstance(role_label, str) or len(role_label.strip()) > 64 or PRIVATE_MATERIAL.search(role_label):
            return None
        role_label = role_label.strip() or "participant"

        rev = item.get("reviewer_actor")
        clean_rev = None
        if rev not in (None, ""):
            if not isinstance(rev, str):
                return None
            clean_rev = rev.strip()
            if not clean_rev or clean_rev == assigned_actor or (
                clean_rev not in valid_ids and clean_rev != default_reviewer
            ):
                return None

        raw_deps = item.get("depends_on")
        if raw_deps is None:
            raw_deps = []
        if not isinstance(raw_deps, list):
            return None
        deps = []
        for dep in raw_deps:
            if not isinstance(dep, str) or not dep.strip():
                return None
            d = dep.strip()
            if d == step_key:
                return None
            if d not in deps:
                deps.append(d)

        raw_cmds = item.get("verify_commands")
        if raw_cmds is None:
            raw_cmds = []
        if not isinstance(raw_cmds, list) or len(raw_cmds) > 6:
            return None
        verify_commands = []
        for cmd in raw_cmds:
            try:
                _, display_cmd = validate_verify_command(cmd)
            except Fault:
                return None
            verify_commands.append(display_cmd)

        max_attempts = item.get("max_attempts")
        if max_attempts is not None and (type(max_attempts) is not int or not (1 <= max_attempts <= 5)):
            return None

        step_out = {
            "step_key": step_key,
            "stage_index": stage_index,
            "title": title,
            "assigned_actor": assigned_actor,
            "role_label": role_label,
            "goal": goal,
            "acceptance": acceptance,
            "depends_on": deps,
        }
        if clean_rev:
            step_out["reviewer_actor"] = clean_rev
        if verify_commands:
            step_out["verify_commands"] = verify_commands
        if max_attempts is not None:
            step_out["max_attempts"] = max_attempts
        if item.get("project") not in (None, ""):
            proj = item.get("project")
            if not isinstance(proj, str) or len(proj.strip()) > 80 or PRIVATE_MATERIAL.search(proj):
                return None
            step_out["project"] = proj.strip()
        if item.get("hint") not in (None, ""):
            hint = item.get("hint")
            if not isinstance(hint, str) or len(hint.strip()) > 200 or PRIVATE_MATERIAL.search(hint):
                return None
            step_out["hint"] = hint.strip()
        cleaned_steps.append(step_out)

    # Verify all depends_on exist and DAG is acyclic (Kahn topological sort).
    in_degree = {s["step_key"]: 0 for s in cleaned_steps}
    children = {s["step_key"]: [] for s in cleaned_steps}
    for s in cleaned_steps:
        for dep in s["depends_on"]:
            if dep not in in_degree:
                return None
            in_degree[s["step_key"]] += 1
            children[dep].append(s["step_key"])
    queue = [k for k, deg in in_degree.items() if deg == 0]
    visited = 0
    while queue:
        cur = queue.pop(0)
        visited += 1
        for nxt in children[cur]:
            in_degree[nxt] -= 1
            if in_degree[nxt] == 0:
                queue.append(nxt)
    if visited != len(cleaned_steps):
        return None
    return cleaned_steps


def plan_team_steps(
    goal,
    roster,
    *,
    title="",
    roundtable_row=None,
    participants=None,
    state=None,
    server=None,
    use_gateway=False,
    reviewer_actor="",
):
    """Decompose a team collaboration goal into dependency-gated TeamStep specifications.

    Uses ModelGatewayDriver only when `use_gateway=True` and reachable; falls back cleanly
    to deterministic rule-based decomposition over active scope members so offline runs succeed.
    """
    clean_goal = scrub_private_text(str(goal or "").strip())[:1600]
    clean_title = scrub_private_text(str(title or "").strip())[:200]
    eligible = [
        item for item in (roster or ())
        if isinstance(item, dict) and item.get("id") and item.get("role", "agent") == "agent" and not item.get("archived")
    ]
    if not eligible:
        raise Fault(400, "当前范围没有可用于拆解团队任务的活跃 Agent 成员")

    seat_roles = {}
    rt_participants = []
    if isinstance(participants, list):
        for p in participants:
            if isinstance(p, dict) and p.get("actor"):
                if (p.get("role") == "participant" or "role" not in p) and p.get("status", "active") == "active":
                    rt_participants.append(p["actor"])
                    seat_roles[p["actor"]] = str(p.get("seat_role") or "participant")

    eligible_by_id = {m["id"]: m for m in eligible}
    ordered_actors = [a for a in rt_participants if a in eligible_by_id]
    for m in eligible:
        if m["id"] not in ordered_actors:
            ordered_actors.append(m["id"])

    if use_gateway:
        try:
            # Always execute external gateway LLM planning outside any SQLite write lock with a bounded timeout.
            gw = ModelGatewayDriver(state=state, server=server, timeout=min(DEFAULT_GATEWAY_TIMEOUT, 20))
            if gw.is_available():
                roster_desc = ", ".join(
                    f"{aid} ({seat_roles.get(aid) or eligible_by_id[aid].get('role_title') or 'agent'})"
                    for aid in ordered_actors[:12]
                )
                prompt = (
                    f"Decompose goal into 1..6 team steps as JSON array of objects "
                    f"{{step_key, stage_index, title, assigned_actor, role_label, goal, acceptance, depends_on}}. "
                    f"Available actors: {roster_desc}. Title: {clean_title}. Goal: {clean_goal}"
                )
                turn = gw.generate_turn(
                    actor=ordered_actors[0],
                    seat_role="architect",
                    prompt=prompt,
                    context={"roundtable_id": (roundtable_row or {}).get("id", "")},
                )
                raw_json = json.loads(turn.text) if turn.text.strip().startswith("[") else None
                validated = _validate_gateway_team_steps(
                    raw_json,
                    set(eligible_by_id),
                    default_reviewer=reviewer_actor,
                )
                if validated:
                    return validated
        except Exception:
            pass

    # Deterministic rule-based decomposition over active scope members.
    conclusion_note = ""
    if isinstance(roundtable_row, dict):
        rt_topic = scrub_private_text(str(roundtable_row.get("topic") or "").strip())[:160]
        if rt_topic and rt_topic not in clean_goal:
            conclusion_note = f"（关联圆桌：{rt_topic}）"

    if len(ordered_actors) == 1:
        only_actor = ordered_actors[0]
        role_lbl = seat_roles.get(only_actor) or eligible_by_id[only_actor].get("role_title") or "engineer"
        eff_reviewer = reviewer_actor if reviewer_actor and reviewer_actor != only_actor else ""
        step = {
            "step_key": "execute",
            "stage_index": 0,
            "title": (clean_title or "协同执行")[:200],
            "assigned_actor": only_actor,
            "role_label": str(role_lbl)[:64],
            "goal": f"{clean_goal}{conclusion_note}"[:1800],
            "acceptance": "提交完整可核验结果与执行摘要",
            "depends_on": [],
        }
        if eff_reviewer:
            step["reviewer_actor"] = eff_reviewer
        return [step]

    lead = ordered_actors[0]
    executors = ordered_actors[1:-1] if len(ordered_actors) >= 3 else ordered_actors[1:]
    verifier = ordered_actors[-1] if len(ordered_actors) >= 3 else ""

    steps = [
        {
            "step_key": "plan",
            "stage_index": 0,
            "title": "方案拆解与边界确认",
            "assigned_actor": lead,
            "role_label": str(seat_roles.get(lead) or eligible_by_id[lead].get("role_title") or "architect")[:64],
            "goal": f"针对目标制定执行方案与接口契约：{clean_goal}{conclusion_note}"[:1800],
            "acceptance": "明确分步输出、边界条件与验收标准",
            "depends_on": [],
        }
    ]
    exec_keys = []
    for idx, actor_id in enumerate(executors[:8], start=1):
        s_key = f"exec_{idx}"
        exec_keys.append(s_key)
        role_lbl = seat_roles.get(actor_id) or eligible_by_id[actor_id].get("role_title") or "engineer"
        item = {
            "step_key": s_key,
            "stage_index": 1,
            "title": f"并行执行 #{idx}（{eligible_by_id[actor_id].get('display_name') or actor_id}）"[:200],
            "assigned_actor": actor_id,
            "role_label": str(role_lbl)[:64],
            "goal": f"基于方案输出完成分配子任务：{clean_goal}"[:1800],
            "acceptance": "交付结构化产出并附校验依据",
            "depends_on": ["plan"],
        }
        if reviewer_actor and reviewer_actor != actor_id:
            item["reviewer_actor"] = reviewer_actor
        elif verifier and verifier != actor_id:
            item["reviewer_actor"] = verifier
        steps.append(item)

    if verifier:
        v_role = seat_roles.get(verifier) or eligible_by_id[verifier].get("role_title") or "reviewer"
        v_step = {
            "step_key": "verify",
            "stage_index": 2,
            "title": "汇总校验与交付把关",
            "assigned_actor": verifier,
            "role_label": str(v_role)[:64],
            "goal": f"汇总各阶段产出并对照目标核验：{clean_goal}"[:1800],
            "acceptance": "所有上游产出满足验收标准且无遗留阻塞",
            "depends_on": exec_keys,
        }
        if reviewer_actor and reviewer_actor != verifier:
            v_step["reviewer_actor"] = reviewer_actor
        elif lead != verifier:
            v_step["reviewer_actor"] = lead
        steps.append(v_step)

    return steps

