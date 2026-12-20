#!/usr/bin/env python3
"""Pure FOSS Build Mode (`AVALON_FOSS_BRAND=1`) packager and zero-proprietary-asset verifier.

Guarantees that downstream distributors (Linux distros, F-Droid/Nix/Homebrew, pure AGPL forks)
can build and redistribute RelayDesk / Avalon with ZERO proprietary brand artwork while keeping
all open-source SVG marks, SIL OFL 1.1 fonts, and full functionality intact.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import posixpath
import shutil
import sys
from typing import Any
import zipfile


MANIFEST_REL = Path("assets/brand/avalon/asset-manifest.json")
PROJECT_ICON = "assets/brand/avalon/identity/logo/avalon.png"
ROOT_READMES = ("README.md", "README.zh-CN.md")
PROPRIETARY_ASSET_DIRS: tuple[str, ...] = (
    "assets/brand/avalon/characters/saber",
    "assets/brand/avalon/scenes",
    "assets/brand/avalon/mascot",
)
PROPRIETARY_MANIFEST_SECTIONS: tuple[str, ...] = (
    "project_icons",
    "character_assets",
    "scene_assets",
    "mascot_assets",
)
OPEN_SOURCE_REQUIRED_FILES: tuple[str, ...] = (
    "LICENSE",
    "assets/brand/avalon/identity/logo/avalon-star.svg",
    "web/mark.svg",
)
FOSS_INCLUDE_TREES: tuple[str, ...] = (
    "desk",
    "saber_agent",
    "web",
    "packages",
    "fixtures",
    "assets/brand/avalon/identity",
    "assets/brand/avalon/fonts",
)
FOSS_INCLUDE_ROOT_FILES: tuple[str, ...] = (
    "LICENSE",
    "LICENSES/LicenseRef-Avalon-Logo.txt",
    "NOTICE",
    "TRADEMARKS.md",
    "TRADEMARK_POLICY.md",
    "assets/brand/avalon/ASSETS_LICENSE.md",
    "assets/brand/avalon/community-edition.json",
    # Keep the guides linked from both READMEs without including build directories.
    "CONTRIBUTING.md",
    "LEGAL_AND_COMPLIANCE.md",
    "SECURITY.md",
    "SUPPORT.md",
    "desktop/README.md",
    "docs/agent-ecosystem.md",
    "docs/agent-quickstart.md",
    "docs/architecture.md",
    "docs/avalon-mcp-handoff.md",
    "docs/cloud-handoff.md",
    "docs/community.md",
    "docs/GOVERNANCE.md",
    "docs/LICENSE_OVERVIEW.md",
    "docs/LICENSING_FAQ.md",
    "docs/mobile-access.md",
    "docs/model-fingerprint.md",
    "docs/model-gateway.md",
    "docs/oss-licenses-manifest.md",
    "docs/pairing.md",
    "docs/PLUGIN_START.md",
    "docs/protocol.md",
    "docs/service.md",
    "docs/SPONSORS.md",
    "docs/vision.md",
    # Include the offline checks linked from the quickstarts and model guide.
    "tests/test_handoff_ledger.py",
    "tests/test_plugin_contract.py",
    "tests/test_gateway_keys_and_compat.py",
    "tests/test_model_quality.py",
    "tests/test_gateway_fingerprint.py",
    "tests_e2e/fingerprint_browser.cjs",
    "tests_e2e/fingerprint_fixture.py",
    "REUSE.toml",
    *ROOT_READMES,
    "requirements-binding.txt",
    "requirements-saber.txt",
    "requirements-feishu.txt",
    "requirements-binding.lock",
    "requirements-saber.lock",
    "requirements-release.lock",
)
EXCLUDED_DIR_NAMES = frozenset({
    "__pycache__", ".git", ".relay", ".venv", ".saber-venv", ".mcp-venv",
    "node_modules", "target", ".release-private",
})


def is_proprietary_asset_path(rel_posix: str) -> bool:
    norm = posixpath.normpath(rel_posix.replace("\\", "/")).lstrip("/").casefold()
    if norm == PROJECT_ICON:
        return True
    if any(norm.startswith(prefix + "/") for prefix in PROPRIETARY_ASSET_DIRS):
        return True
    if norm.startswith("assets/brand/avalon/") and norm.endswith(".webp"):
        return True
    return False


def check_foss_readiness(repo_root: Path) -> dict[str, Any]:
    """Verify the repository supports Pure FOSS Build Mode (`AVALON_FOSS_BRAND=1`) cleanly."""
    root = Path(repo_root).resolve()
    issues: list[str] = []
    manifest_path = root / MANIFEST_REL

    for req in OPEN_SOURCE_REQUIRED_FILES:
        if not (root / req).is_file():
            issues.append(f"Missing required open-source asset or license file: {req}")

    if not manifest_path.is_file():
        issues.append(f"Missing brand manifest: {MANIFEST_REL.as_posix()}")
        return {"ok": False, "issues": issues, "proprietary_entries": 0, "optional_proprietary_entries": 0}

    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {"ok": False, "issues": [f"Invalid asset-manifest.json: {exc}"], "proprietary_entries": 0, "optional_proprietary_entries": 0}

    # Verify typography fonts are SIL OFL open-source fonts
    font_count = 0
    for font in manifest.get("typography_assets") or []:
        if not isinstance(font, dict):
            continue
        font_count += 1
        lic = str(font.get("license") or "")
        if "SIL" not in lic and "OFL" not in lic and "Apache" not in lic and "MIT" not in lic:
            issues.append(f"Non-FOSS typography asset license: {font.get('path')} ({lic})")
        rel = str(font.get("path") or "").replace("\\", "/")
        if rel and not (root / rel).is_file():
            issues.append(f"Missing open-source font file: {rel}")

    if font_count == 0:
        issues.append("No open-source typography assets declared in asset-manifest.json")

    # Verify ALL proprietary brand artwork entries are marked `optional_local_asset: true`
    proprietary_total = 0
    optional_total = 0
    for section in PROPRIETARY_MANIFEST_SECTIONS:
        for entry in manifest.get(section) or []:
            if not isinstance(entry, dict):
                issues.append(f"Invalid artwork entry in {section}")
                continue
            if section == "project_icons" and entry.get("path") != PROJECT_ICON:
                issues.append(f"Unexpected project icon path: {entry.get('path')}")
            proprietary_total += 1
            if entry.get("optional_local_asset") is True:
                optional_total += 1
            else:
                issues.append(
                    f"Proprietary asset {entry.get('path') or entry.get('id')} has optional_local_asset != true "
                    "(breaks Pure FOSS AGPL redistribution)"
                )

    return {
        "ok": not issues,
        "issues": issues,
        "open_source_fonts": font_count,
        "proprietary_entries": proprietary_total,
        "optional_proprietary_entries": optional_total,
        "foss_env_active": os.environ.get("AVALON_FOSS_BRAND", "").strip().lower() in {"1", "true", "yes", "on"},
    }


def strip_manifest_for_foss(manifest: dict[str, Any]) -> dict[str, Any]:
    """Produce a Pure FOSS `asset-manifest.json` with zero proprietary artwork entries."""
    out = json.loads(json.dumps(manifest))
    out["foss_mode"] = True
    for section in PROPRIETARY_MANIFEST_SECTIONS:
        if section == "project_icons":
            out.pop(section, None)
        else:
            out[section] = []
    return out


def _without_logo_image(raw: bytes) -> bytes:
    """Remove only the logo embed from the exported README, preserving its line endings."""
    return b"".join(
        line for line in raw.splitlines(keepends=True)
        if not (b"<img" in line.lower() and b"avalon.png" in line.lower())
    )


def _verify_manifest(raw: bytes, violations: list[str]) -> None:
    try:
        manifest = json.loads(raw)
    except ValueError:
        violations.append("Invalid asset-manifest.json in FOSS bundle")
        return
    if not isinstance(manifest, dict) or manifest.get("foss_mode") is not True:
        violations.append("Expected a stripped FOSS asset manifest")
        return
    for section in PROPRIETARY_MANIFEST_SECTIONS:
        if manifest.get(section) or (section == "project_icons" and section in manifest):
            violations.append(f"Unstripped brand manifest section in FOSS bundle: {section}")


def verify_foss_bundle(bundle_path: Path) -> dict[str, Any]:
    """Audit a Pure FOSS directory or archive for proprietary artwork and stale metadata."""
    target = Path(bundle_path).resolve()
    violations: list[str] = []
    file_count = 0

    if target.is_dir():
        for item in sorted(target.rglob("*")):
            if item.is_symlink():
                violations.append(f"Symlink forbidden in FOSS bundle: {item.relative_to(target).as_posix()}")
                continue
            if not item.is_file():
                continue
            file_count += 1
            rel = item.relative_to(target).as_posix()
            if is_proprietary_asset_path(rel):
                violations.append(f"Proprietary brand asset leaked into FOSS bundle: {rel}")
            elif rel == MANIFEST_REL.as_posix():
                _verify_manifest(item.read_bytes(), violations)
            elif rel in ROOT_READMES:
                raw = item.read_bytes()
                if _without_logo_image(raw) != raw:
                    violations.append(f"Broken project logo reference in FOSS directory: {rel}")
        if not (target / "LICENSE").is_file():
            violations.append("Missing root LICENSE in FOSS bundle")
        if not (target / MANIFEST_REL).is_file():
            violations.append("Missing asset manifest in FOSS bundle")
    elif target.is_file() and target.suffix.lower() == ".zip":
        with zipfile.ZipFile(target, "r") as zf:
            names = set()
            for info in zf.infolist():
                if info.is_dir():
                    continue
                file_count += 1
                rel = posixpath.normpath(info.filename.replace("\\", "/"))
                names.add(rel)
                if is_proprietary_asset_path(rel):
                    violations.append(f"Proprietary brand asset leaked into FOSS zip: {rel}")
                elif rel == MANIFEST_REL.as_posix():
                    _verify_manifest(zf.read(info), violations)
                elif rel in ROOT_READMES:
                    raw = zf.read(info)
                    if _without_logo_image(raw) != raw:
                        violations.append(f"Broken project logo reference in FOSS zip: {rel}")
            if "LICENSE" not in names:
                violations.append("Missing root LICENSE in FOSS zip")
            if MANIFEST_REL.as_posix() not in names:
                violations.append("Missing asset manifest in FOSS zip")
    else:
        return {"ok": False, "file_count": 0, "violations": [f"Bundle path not found: {target}"]}

    return {"ok": not violations, "file_count": file_count, "violations": violations}


def build_foss_bundle(repo_root: Path, output_path: Path) -> dict[str, Any]:
    """Build a Pure FOSS bundle (directory or `.zip`) with zero proprietary artwork and verify it."""
    root = Path(repo_root).resolve()
    out = Path(output_path).resolve()
    readiness = check_foss_readiness(root)
    if not readiness["ok"]:
        return {"ok": False, "stage": "readiness", "issues": readiness["issues"]}

    manifest = json.loads((root / MANIFEST_REL).read_text(encoding="utf-8"))
    foss_manifest_bytes = (json.dumps(strip_manifest_for_foss(manifest), ensure_ascii=False, indent=2) + "\n").encode("utf-8")

    collected: dict[str, bytes] = {
        MANIFEST_REL.as_posix(): foss_manifest_bytes,
    }

    for fname in FOSS_INCLUDE_ROOT_FILES:
        src = root / fname
        if src.is_file() and not src.is_symlink():
            raw = src.read_bytes()
            if fname in ROOT_READMES:
                raw = _without_logo_image(raw)
            collected[fname] = raw

    for tree in FOSS_INCLUDE_TREES:
        base = root / tree
        if not base.is_dir():
            continue
        for item in sorted(base.rglob("*")):
            if item.is_symlink() or not item.is_file():
                continue
            rel = item.relative_to(root)
            if any(part in EXCLUDED_DIR_NAMES for part in rel.parts):
                continue
            rel_posix = rel.as_posix()
            if is_proprietary_asset_path(rel_posix):
                continue
            if item.suffix.lower() in {".pyc", ".pyo", ".sqlite", ".db", ".log"}:
                continue
            collected[rel_posix] = item.read_bytes()

    if out.suffix.lower() == ".zip":
        out.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for rel_posix in sorted(collected):
                zf.writestr(rel_posix, collected[rel_posix])
    else:
        if out.exists():
            shutil.rmtree(out)
        out.mkdir(parents=True, exist_ok=True)
        for rel_posix, raw in sorted(collected.items()):
            dest = out / rel_posix
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(raw)

    verification = verify_foss_bundle(out)
    return {
        "ok": verification["ok"],
        "output": str(out),
        "files_written": len(collected),
        "verification": verification,
    }


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass

    parser = argparse.ArgumentParser(description="Build and verify Pure FOSS (`AVALON_FOSS_BRAND=1`) bundles.")
    parser.add_argument("--repo-root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--check", action="store_true", help="Read-only check of Pure FOSS readiness.")
    parser.add_argument("--out", type=Path, default=None, help="Output directory or .zip path for Pure FOSS bundle.")
    parser.add_argument("--verify-bundle", type=Path, default=None, help="Verify an existing FOSS bundle dir or .zip.")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    if args.verify_bundle is not None:
        res = verify_foss_bundle(args.verify_bundle)
    elif args.out is not None:
        res = build_foss_bundle(args.repo_root, args.out)
    else:
        res = check_foss_readiness(args.repo_root)

    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        status = "PASS" if res.get("ok") else "FAIL"
        print(f"[{status}] Pure FOSS check/build result: {json.dumps(res, ensure_ascii=False)}")
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
