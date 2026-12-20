#!/usr/bin/env python3
"""Isolated-mode (`python -I`) service launcher for Avalon RelayDesk desktop shells.

When Tauri or Windows Task Scheduler launches Python with `-I` (isolated mode),
Python omits the script directory and CWD from `sys.path` and ignores `PYTHONPATH`,
`PYTHONSTARTUP`, `PYTHONINSPECT`, and user site-packages, causing `python -I -m desk.service`
to raise `ModuleNotFoundError: No module named 'desk'`.

This pure-stdlib wrapper validates and injects ONLY the single canonical `repo_root`
containing `desk/service.py` before delegating to `desk.service.main()`.
"""
from __future__ import annotations

import importlib
from pathlib import Path
import sys


def resolve_validated_repo_root(entry_file: str | Path | None = None) -> Path:
    """Resolve and validate the canonical RelayDesk repository root for this entry script."""
    script_path = Path(__file__ if entry_file is None else entry_file).resolve(strict=True)
    if script_path.parent.name != "desktop":
        raise RuntimeError(f"Unexpected entry parent directory: {script_path.parent}")
    repo_root = script_path.parent.parent.resolve(strict=True)
    desk_dir = repo_root / "desk"
    if not desk_dir.is_dir() or desk_dir.is_symlink():
        raise RuntimeError(f"Invalid or symlinked desk directory: {desk_dir}")
    service_py = desk_dir / "service.py"
    init_py = desk_dir / "__init__.py"
    if not init_py.is_file() or init_py.is_symlink() or not service_py.is_file() or service_py.is_symlink():
        raise RuntimeError(f"Missing required desk service modules under {repo_root}")
    return repo_root


def bootstrap_repo_path(entry_file: str | Path | None = None) -> Path:
    """Strip unsafe CWD/empty entries from sys.path and insert ONLY the validated repo_root."""
    repo_root = resolve_validated_repo_root(entry_file)
    repo_str = str(repo_root)
    cleaned = [p for p in sys.path if p not in {"", "."} and p != repo_str]
    sys.path[:] = [repo_str, *cleaned]
    return repo_root


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    repo_root = bootstrap_repo_path()
    if raw_argv == ["--check-import"]:
        desk_mod = importlib.import_module("desk")
        service_mod = importlib.import_module("desk.service")
        print(f"OK repo_root={repo_root} desk={getattr(desk_mod, '__file__', '')} service={getattr(service_mod, '__file__', '')}")
        return 0
    service_mod = importlib.import_module("desk.service")
    return int(service_mod.main(raw_argv) or 0)


if __name__ == "__main__":
    raise SystemExit(main())
