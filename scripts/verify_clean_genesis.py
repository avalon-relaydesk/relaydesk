#!/usr/bin/env python3
"""Clean Public Genesis 5-Check Automated Acceptance Gate.

Verifies all 5 mandatory pre-public-flip checks before switching a clean Organization repo public:
  1. `git rev-list --all --count == 1` (single orphan commit, zero legacy history)
  2. `git tag -l` is empty OR every tag strictly points to the unique clean commit (0 resurrected legacy tags)
  3. `git log --all` has 0 hits for operator-supplied private markers (`--forbidden-marker` /
     `GENESIS_FORBIDDEN_MARKERS` / salted blind hashes `PUBLICATION_DENY_HASHES`)
  4. Isolated `python -I probes/publication_check.py --repo-root <repo>` reports 0 issues
  5. Secret scan (`gitleaks detect` when installed) reports 0 hits
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from typing import Any, Iterable


# Strictly empty by default: zero plaintext private identifiers are ever stored in public source.
# Supply private checks via `--forbidden-marker`, `GENESIS_FORBIDDEN_MARKERS`, or `PUBLICATION_DENY_HASHES`.
DEFAULT_FORBIDDEN_HISTORY_MARKERS: tuple[str, ...] = ()

LEGACY_TAG_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^v3\.[0-5]\."),
    re.compile(r"^v3\.6\.0-rc[12]$"),
    re.compile(r"^archive/"),
)

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_LOG_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9._@-]{1,63}|[\u4e00-\u9fff]{2,12}")


def _run_git(repo: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(repo), *args],
        stderr=subprocess.STDOUT,
    ).decode("utf-8", errors="replace")


def collect_forbidden_markers(
    cli_markers: Iterable[str] = (),
    *,
    env_var: str | None = None,
) -> tuple[str, ...]:
    """Collect plaintext forbidden history markers ONLY from explicit CLI args or env vars."""
    raw_env = os.environ.get("GENESIS_FORBIDDEN_MARKERS", "") if env_var is None else env_var
    merged: list[str] = []
    for item in DEFAULT_FORBIDDEN_HISTORY_MARKERS:
        val = str(item).strip()
        if val and val not in merged:
            merged.append(val)
    for part in raw_env.split(","):
        val = part.strip()
        if val and val not in merged:
            merged.append(val)
    for item in cli_markers:
        val = str(item).strip()
        if val and val not in merged:
            merged.append(val)
    return tuple(merged)


def _parse_blind_deny_hashes(spec: str | None = None) -> tuple[bytes, frozenset[str]]:
    raw = os.environ.get("PUBLICATION_DENY_HASHES", "") if spec is None else spec
    text = (raw or "").strip()
    if not text or ";" not in text:
        return b"", frozenset()
    salt_hex, hashes_csv = text.split(";", 1)
    salt_hex = salt_hex.strip()
    try:
        salt = bytes.fromhex(salt_hex)
    except ValueError:
        salt = salt_hex.encode("utf-8")
    hashes = frozenset(
        h.strip().lower()
        for h in hashes_csv.split(",")
        if _SHA256_RE.fullmatch(h.strip().lower())
    )
    if not salt or not hashes:
        return b"", frozenset()
    return salt, hashes


def _matches_blind_hashes(text: str, salt: bytes, hashes: frozenset[str]) -> bool:
    if not salt or not hashes or not text:
        return False
    folded = text.casefold()
    seen: set[str] = set()
    for m in _LOG_TOKEN_RE.finditer(folded):
        tok = m.group(0)
        candidates = [tok]
        if "@" in tok:
            local_part, _, domain_part = tok.partition("@")
            if local_part:
                candidates.append(local_part)
            if domain_part:
                candidates.append(domain_part)
                # Also test domain labels preserving hyphens (e.g. `corp-name` from `corp-name.com`)
                for lbl in domain_part.split("."):
                    if len(lbl) >= 2:
                        candidates.append(lbl)
        if any(sep in tok for sep in ("@", ".", "-", "_")):
            candidates.extend(p for p in re.split(r"[@._-]+", tok) if len(p) >= 2)
        for cand in candidates:
            if cand not in seen:
                seen.add(cand)
                if hashlib.sha256(salt + cand.encode("utf-8")).hexdigest() in hashes:
                    return True
    return False


def verify_clean_genesis(
    repo_root: Path,
    *,
    forbidden_markers: Iterable[str] | None = None,
    deny_hashes_spec: str | None = None,
    probe_script: Path | None = None,
    require_gitleaks: bool = False,
) -> dict[str, Any]:
    root = Path(repo_root).resolve()
    markers = (
        collect_forbidden_markers()
        if forbidden_markers is None
        else collect_forbidden_markers(forbidden_markers, env_var="")
    )
    blind_salt, blind_hashes = _parse_blind_deny_hashes(deny_hashes_spec)
    checks: dict[str, dict[str, Any]] = {}

    # Check 1: Single clean orphan commit (`rev-list --all --count == 1`)
    try:
        rev_count_raw = _run_git(root, "rev-list", "--all", "--count").strip()
        rev_count = int(rev_count_raw)
        head_sha = _run_git(root, "rev-parse", "HEAD").strip() if rev_count > 0 else ""
        checks["1_single_orphan_commit"] = {
            "ok": rev_count == 1,
            "commit_count": rev_count,
            "head_sha": head_sha,
        }
    except Exception as exc:
        head_sha = ""
        checks["1_single_orphan_commit"] = {"ok": False, "error": str(exc)}

    # Check 2: No legacy resurrected tags (tag list empty or every tag points to unique HEAD)
    try:
        tags = [t.strip() for t in _run_git(root, "tag", "-l").splitlines() if t.strip()]
        bad_tags: list[str] = []
        for tag in tags:
            if any(pat.search(tag) for pat in LEGACY_TAG_PATTERNS):
                bad_tags.append(f"legacy-tag:{tag}")
                continue
            if head_sha:
                target = _run_git(root, "rev-list", "-n", "1", tag).strip()
                if target != head_sha:
                    bad_tags.append(f"tag-points-outside-genesis:{tag}->{target[:12]}")
        checks["2_clean_tags"] = {
            "ok": not bad_tags,
            "tags": tags,
            "bad_tags": bad_tags,
        }
    except Exception as exc:
        checks["2_clean_tags"] = {"ok": False, "error": str(exc)}

    # Check 3: Commit author/committer/subject identity scrub (explicit markers + salted blind hashes)
    try:
        log_text = _run_git(root, "log", "--all", "--format=%H %an <%ae> | %cn <%ce> | %s")
        folded = log_text.casefold()
        matched_count = sum(1 for m in markers if m.casefold() in folded)
        blind_hit = _matches_blind_hashes(log_text, blind_salt, blind_hashes)
        checks["3_clean_git_identity"] = {
            "ok": (matched_count == 0) and (not blind_hit),
            "checked_marker_count": len(markers),
            "checked_blind_hash_count": len(blind_hashes),
            "matched_marker_count": matched_count,
            "blind_hash_hit": blind_hit,
        }
    except Exception as exc:
        checks["3_clean_git_identity"] = {"ok": False, "error": str(exc)}

    # Check 4: Isolated `python -I probes/publication_check.py --repo-root <root>`
    is_bare = _run_git(root, "rev-parse", "--is-bare-repository").strip().lower() == "true"
    probe = probe_script or (root / "probes" / "publication_check.py")
    if is_bare:
        with tempfile.TemporaryDirectory(prefix="avalon-genesis-wt-") as tmp_wt:
            try:
                subprocess.run(
                    ["git", "clone", "--quiet", str(root), tmp_wt],
                    check=True,
                    capture_output=True,
                )
                wt_path = Path(tmp_wt)
                probe_to_run = probe if probe.is_file() else (wt_path / "probes" / "publication_check.py")
                proc = subprocess.run(
                    [sys.executable, "-I", str(probe_to_run), "--repo-root", str(wt_path)],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                )
                checks["4_publication_check"] = {
                    "ok": proc.returncode == 0,
                    "returncode": proc.returncode,
                    "output_tail": (proc.stdout + proc.stderr).strip().splitlines()[-10:],
                }
            except Exception as exc:
                checks["4_publication_check"] = {"ok": False, "error": str(exc)}
    else:
        if not probe.is_file():
            checks["4_publication_check"] = {"ok": False, "error": f"Probe script not found: {probe}"}
        else:
            proc = subprocess.run(
                [sys.executable, "-I", str(probe), "--repo-root", str(root)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            checks["4_publication_check"] = {
                "ok": proc.returncode == 0,
                "returncode": proc.returncode,
                "output_tail": (proc.stdout + proc.stderr).strip().splitlines()[-10:],
            }

    # Check 5: gitleaks secret scan (real binary when installed; never fakes pass if required)
    gitleaks_bin = shutil.which("gitleaks")
    if gitleaks_bin:
        proc = subprocess.run(
            [gitleaks_bin, "detect", "--source", str(root), "--no-banner"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        checks["5_gitleaks_scan"] = {
            "ok": proc.returncode == 0,
            "tool": gitleaks_bin,
            "returncode": proc.returncode,
            "output_tail": (proc.stdout + proc.stderr).strip().splitlines()[-5:],
        }
    else:
        checks["5_gitleaks_scan"] = {
            "ok": not require_gitleaks,
            "tool": None,
            "status": "skipped-not-installed" if not require_gitleaks else "missing-required-binary",
        }

    overall_ok = all(item.get("ok") is True for item in checks.values())
    return {
        "ok": overall_ok,
        "repo_root": str(root),
        "checks": checks,
    }


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass

    parser = argparse.ArgumentParser(description="Clean Public Genesis 5-Check Automated Acceptance Gate.")
    parser.add_argument("--repo-root", type=Path, default=Path.cwd(), help="Target Git repo or --mirror path.")
    parser.add_argument(
        "--forbidden-marker",
        action="append",
        default=[],
        help="Private identity/domain marker to forbid in git history (repeatable; or set GENESIS_FORBIDDEN_MARKERS / PUBLICATION_DENY_HASHES).",
    )
    parser.add_argument("--probe-script", type=Path, default=None, help="Optional trusted publication_check.py path.")
    parser.add_argument("--require-gitleaks", action="store_true", help="Fail if gitleaks binary is not installed.")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    markers = collect_forbidden_markers(args.forbidden_marker)
    result = verify_clean_genesis(
        args.repo_root,
        forbidden_markers=markers,
        probe_script=args.probe_script,
        require_gitleaks=args.require_gitleaks,
    )
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        for name, detail in result["checks"].items():
            badge = "PASS" if detail.get("ok") else "FAIL"
            print(f"[{badge}] {name}: {json.dumps(detail, ensure_ascii=False)}")
        print(f"Overall Clean Genesis Gate: {'PASS' if result['ok'] else 'FAIL'}")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
