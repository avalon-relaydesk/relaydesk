#!/usr/bin/env python3
"""Safely install or update the thin Avalon Antigravity plugin locally.

Copies `plugin.json`, `scripts/avalon_hook.py`, `README.md`, and generates `hooks.json`
with the resolved absolute Python interpreter path so Windows `cmd /c` hook execution
works reliably even when `python` is not on the global PATH.

Never overwrites or removes sibling plugins in `~/.gemini/config/plugins/`.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile


PLUGIN_SRC_DIR = Path(__file__).resolve().parent
DEFAULT_TARGET_DIR = Path.home() / ".gemini" / "config" / "plugins" / "avalon"


def _atomic_write_text(dest: Path, content: str) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(dest.parent), prefix=f".{dest.name}-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, dest)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _resolve_python_executable(explicit: str | None = None) -> Path:
    if explicit:
        cand = Path(explicit).expanduser()
        if cand.is_file():
            return cand.resolve()
        found = shutil.which(explicit)
        if found:
            return Path(found).resolve()
        raise ValueError(f"指定的 Python 解释器不存在：{explicit}")
    exe = Path(sys.executable)
    if exe.is_file():
        return exe.resolve()
    raise ValueError(f"无法解析当前 Python 解释器路径：{sys.executable}")


def _format_hook_command(python_exe: Path) -> str:
    exe_str = str(python_exe)
    if " " in exe_str or os.name == "nt":
        return f'"{exe_str}" scripts/avalon_hook.py'
    return f"{exe_str} scripts/avalon_hook.py"


def build_installed_hooks_config(src_hooks_path: Path, python_exe: Path) -> dict:
    raw = json.loads(src_hooks_path.read_text(encoding="utf-8"))
    cmd = _format_hook_command(python_exe)
    updated: dict = {}
    for hook_name, spec in raw.items():
        if not isinstance(spec, dict):
            updated[hook_name] = spec
            continue
        new_spec = dict(spec)
        for event_name in ("SessionStart", "PreInvocation", "Stop"):
            handlers = new_spec.get(event_name)
            if isinstance(handlers, list):
                new_handlers = []
                for handler in handlers:
                    if isinstance(handler, dict):
                        item = dict(handler)
                        item["command"] = cmd
                        new_handlers.append(item)
                    else:
                        new_handlers.append(handler)
                new_spec[event_name] = new_handlers
        updated[hook_name] = new_spec
    return updated


def install_plugin(
    *,
    target_dir: Path | str = DEFAULT_TARGET_DIR,
    python_executable: str | None = None,
    dry_run: bool = False,
) -> dict:
    src_dir = PLUGIN_SRC_DIR
    dest_dir = Path(target_dir).expanduser().resolve()
    if dest_dir.name != "avalon" and dest_dir.parent.name == "plugins":
        raise ValueError("目标目录名必须为 avalon，防止误覆盖其他插件")

    python_exe = _resolve_python_executable(python_executable)
    hooks_cfg = build_installed_hooks_config(src_dir / "hooks.json", python_exe)

    plan = [
        ("plugin.json", (src_dir / "plugin.json").read_text(encoding="utf-8")),
        ("hooks.json", json.dumps(hooks_cfg, ensure_ascii=False, indent=2) + "\n"),
        ("scripts/avalon_hook.py", (src_dir / "scripts" / "avalon_hook.py").read_text(encoding="utf-8")),
    ]
    readme_src = src_dir / "README.md"
    if readme_src.is_file():
        plan.append(("README.md", readme_src.read_text(encoding="utf-8")))

    written_files = [str(dest_dir / rel) for rel, _ in plan]
    if not dry_run:
        dest_dir.mkdir(parents=True, exist_ok=True)
        for rel, content in plan:
            _atomic_write_text(dest_dir / rel, content)

    return {
        "ok": True,
        "dry_run": bool(dry_run),
        "source_dir": str(src_dir),
        "target_dir": str(dest_dir),
        "python_executable": str(python_exe),
        "hook_command": _format_hook_command(python_exe),
        "files": written_files,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="安装或更新 Avalon Antigravity 本地极薄插件")
    parser.add_argument(
        "--target-dir",
        type=Path,
        default=DEFAULT_TARGET_DIR,
        help="目标插件目录（默认 ~/.gemini/config/plugins/avalon）",
    )
    parser.add_argument(
        "--python",
        dest="python_executable",
        default=None,
        help="显式指定写入 hooks.json 的 Python 绝对路径（默认当前运行解释器）",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="仅预览安装计划与生成的命令，不写入任何文件",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="以纯 JSON 输出安装结果",
    )
    args = parser.parse_args(argv)
    try:
        report = install_plugin(
            target_dir=args.target_dir,
            python_executable=args.python_executable,
            dry_run=args.dry_run,
        )
    except (OSError, ValueError) as exc:
        sys.stderr.write(f"安装失败：{exc}\n")
        return 2

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        mode = "[DRY-RUN] " if report["dry_run"] else ""
        print(f"{mode}Avalon Antigravity 插件目标目录：{report['target_dir']}")
        print(f"{mode}Hook 命令：{report['hook_command']}")
        for path in report["files"]:
            print(f"  - {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
