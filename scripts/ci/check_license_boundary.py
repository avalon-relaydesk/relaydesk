#!/usr/bin/env python3
"""AST License Boundary Enforcer for Stage 0+ Apache-2.0 Packages (#19 Roadmap).

Verifies that standalone Apache-2.0 packages under `packages/` (starting with
`packages/avalon-protocol` and `packages/avalon-plugin-sdk`):
1. Exist as physically decoupled packages with independent `pyproject.toml` and Apache-2.0 `LICENSE`.
2. Have ZERO direct or transitive imports of AGPL-3.0 modules (`desk.*`, `saber_agent.*`,
   `probes.*`, `scripts.*`, `desktop.*`) via static `import` / `from ... import` or dynamic
   `importlib.import_module` / `__import__` calls.
"""
from __future__ import annotations

import argparse
import ast
import json
from pathlib import Path
import sys
from typing import Any


REQUIRED_STAGE0_PACKAGES: tuple[str, ...] = (
    "avalon-protocol",
    "avalon-plugin-sdk",
)

FORBIDDEN_AGPL_ROOT_MODULES: frozenset[str] = frozenset({
    "desk",
    "saber_agent",
    "probes",
    "scripts",
    "desktop",
    "saber",
    "integrations",
})


def _is_forbidden_module(module_name: str) -> bool:
    clean = (module_name or "").strip().lstrip(".")
    if not clean:
        return False
    root = clean.split(".", 1)[0]
    return root in FORBIDDEN_AGPL_ROOT_MODULES


def _scan_file_imports(py_path: Path, rel_display: str) -> list[str]:
    violations: list[str] = []
    try:
        source = py_path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=rel_display)
    except (OSError, UnicodeDecodeError, SyntaxError) as exc:
        return [f"{rel_display}: parse error: {exc}"]

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if _is_forbidden_module(alias.name):
                    violations.append(f"{rel_display}:{node.lineno}: forbidden AGPL import '{alias.name}'")
        elif isinstance(node, ast.ImportFrom):
            # Relative imports inside the Apache-2.0 package itself (`level > 0` with no forbidden root) are OK.
            if node.level == 0 and node.module and _is_forbidden_module(node.module):
                violations.append(f"{rel_display}:{node.lineno}: forbidden AGPL from-import '{node.module}'")
            elif node.level == 0:
                for alias in node.names:
                    if _is_forbidden_module(alias.name):
                        violations.append(f"{rel_display}:{node.lineno}: forbidden AGPL import '{alias.name}'")
        elif isinstance(node, ast.Call):
            func_name = ""
            if isinstance(node.func, ast.Name):
                func_name = node.func.id
            elif isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name):
                func_name = f"{node.func.value.id}.{node.func.attr}"
            if func_name in {"__import__", "importlib.import_module", "import_module"} and node.args:
                arg0 = node.args[0]
                if isinstance(arg0, ast.Constant) and isinstance(arg0.value, str):
                    if _is_forbidden_module(arg0.value):
                        violations.append(
                            f"{rel_display}:{node.lineno}: forbidden dynamic AGPL import '{arg0.value}'"
                        )
    return violations


def check_license_boundaries(
    repo_root: Path,
    *,
    required_packages: tuple[str, ...] = REQUIRED_STAGE0_PACKAGES,
) -> dict[str, Any]:
    root = Path(repo_root).resolve()
    packages_dir = root / "packages"
    violations: list[str] = []
    checked_packages: list[str] = []
    checked_files = 0

    if not packages_dir.is_dir():
        return {
            "ok": False,
            "checked_packages": [],
            "checked_files": 0,
            "violations": ["Missing packages/ directory for Stage 0 Apache-2.0 packages"],
        }

    # Ensure required Stage 0 packages exist
    for req_pkg in required_packages:
        if not (packages_dir / req_pkg).is_dir():
            violations.append(f"Missing required Stage 0 Apache-2.0 package: packages/{req_pkg}")

    # Inspect every subdirectory under packages/
    for pkg_dir in sorted(p for p in packages_dir.iterdir() if p.is_dir() and not p.name.startswith(".")):
        pkg_rel = pkg_dir.relative_to(root).as_posix()
        checked_packages.append(pkg_rel)

        pyproject = pkg_dir / "pyproject.toml"
        license_file = pkg_dir / "LICENSE"
        if not pyproject.is_file():
            violations.append(f"{pkg_rel}: missing independent pyproject.toml")
        else:
            pyproj_text = pyproject.read_text(encoding="utf-8", errors="replace")
            if "Apache-2.0" not in pyproj_text:
                violations.append(f"{pkg_rel}/pyproject.toml: missing Apache-2.0 license declaration")

        if not license_file.is_file():
            violations.append(f"{pkg_rel}: missing Apache-2.0 LICENSE file")
        else:
            lic_text = license_file.read_text(encoding="utf-8", errors="replace")
            if "Apache License" not in lic_text:
                violations.append(f"{pkg_rel}/LICENSE: does not appear to contain Apache License 2.0 text")

        py_files = sorted(p for p in pkg_dir.rglob("*.py") if not p.is_symlink())
        if not py_files:
            violations.append(f"{pkg_rel}: contains no Python source files")
        for py_path in py_files:
            checked_files += 1
            rel_display = py_path.relative_to(root).as_posix()
            violations.extend(_scan_file_imports(py_path, rel_display))

    return {
        "ok": not violations,
        "checked_packages": checked_packages,
        "checked_files": checked_files,
        "violations": violations,
    }


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass

    parser = argparse.ArgumentParser(description="Verify Stage 0+ Apache-2.0 package AST license boundaries.")
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=Path(__file__).resolve().parents[2],
        help="Repository root path.",
    )
    parser.add_argument("--json", action="store_true", help="Output machine-readable JSON.")
    args = parser.parse_args(argv)

    result = check_license_boundaries(args.repo_root)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        for v in result["violations"]:
            print(f"[BOUNDARY-FAIL] {v}")
        status = "PASS" if result["ok"] else "FAIL"
        print(
            f"[{status}] Checked {len(result['checked_packages'])} Apache-2.0 package(s) "
            f"({result['checked_files']} Python files), {len(result['violations'])} boundary violation(s)."
        )
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
