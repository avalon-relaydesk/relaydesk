"""Tier 1 — R4: High-Star MIT OSS Offline Vendoring & License Manifest (6 tests)."""
from __future__ import annotations

import importlib
import json
import re
import unittest

from tests_e2e.harness import EphemeralAvalonEnv, ROOT, make_synthetic_uuid

_FORBIDDEN_ROW_LICENSES = (
    "AGPL",
    "GPL-3",
    "GPL-2",
    "GPL 3",
    "GPL 2",
    "GPLV3",
    "GPLV2",
    "LGPL",
    "APACHE",
    "BSD",
    "ISC",
    "MPL",
)
_FORBIDDEN_SPDX_MARKERS = (
    "AGPL",
    "GPL-3",
    "GPL-2",
    "GPL 3",
    "GPL 2",
    "GPLV3",
    "GPLV2",
    "GPL",
    "LGPL",
    "MPL",
    "APACHE",
    "BSD",
    "ISC",
)
_FORBIDDEN_LICENSE_RE = re.compile(
    r"\b(?:AGPL|LGPL|GPL)(?:[- _]?[23]|V[23])?\b"
    r"|\b(?:APACHE(?:[- _]?\d+(?:\.\d+)?)?|BSD\d*|ISC|MPL\d*|EPL|CDDL|WTFPL|PROPRIETARY|UNLICENSED)\b"
    r"|\b(?:NON[- ]MIT|DUAL[- ]LICENS\w*|COMMERCIAL)\b",
    re.IGNORECASE,
)
_TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-{1,}:?(?:\s*\|\s*:?-{1,}:?)+\s*\|?\s*$")
_FENCE_OPEN_RE = re.compile(r"^\s{0,3}(`{3,}|~{3,})")
_COMPONENT_LICENSE_RE = re.compile(
    r"^\s*(?:[-*]|\d+\.)\s*(?:\*\*|__)?License"
    r"(?:\s*(?:\*\*|__)\s*[:：]|\s*[:：]\s*(?:\*\*|__)?)\s*(.+)$",
    re.IGNORECASE | re.MULTILINE,
)


def _strip_fenced_code_blocks(text: str) -> str:
    kept: list[str] = []
    fence_char: str | None = None
    fence_len = 0
    for line in text.splitlines():
        m = _FENCE_OPEN_RE.match(line)
        if fence_char is None:
            if m:
                marker = m.group(1)
                fence_char = marker[0]
                fence_len = len(marker)
                continue
            kept.append(line)
        else:
            if m:
                marker = m.group(1)
                rest = line[m.end():].strip()
                if marker[0] == fence_char and len(marker) >= fence_len and not rest:
                    fence_char = None
                    fence_len = 0
            continue
    return "\n".join(kept)


def _split_gfm_row(line: str) -> list[str]:
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|") and not s.endswith("\\|"):
        s = s[:-1]
    return [c.strip().replace("\\|", "|") for c in re.split(r"(?<!\\)\|", s)]


def _extract_oss_inventory_tables(text: str) -> list[tuple[list[str], list[list[str]]]]:
    lines = _strip_fenced_code_blocks(text).splitlines()
    tables: list[tuple[list[str], list[list[str]]]] = []
    idx = 0
    while idx < len(lines):
        if idx + 1 < len(lines) and "|" in lines[idx] and _TABLE_SEP_RE.match(lines[idx + 1]):
            headers = _split_gfm_row(lines[idx])
            sep_cols = _split_gfm_row(lines[idx + 1])
            if len(headers) >= 2 and len(headers) == len(sep_cols):
                idx += 2
                rows: list[list[str]] = []
                while idx < len(lines):
                    raw_line = lines[idx]
                    stripped = raw_line.strip()
                    if not stripped or "|" not in stripped or stripped.startswith("#"):
                        break
                    if idx + 1 < len(lines) and _TABLE_SEP_RE.match(lines[idx + 1]):
                        break
                    row = _split_gfm_row(raw_line)
                    if any(cell for cell in row):
                        rows.append(row)
                    idx += 1
                headers_lower = [h.lower() for h in headers]
                if any("spdx" in h or "license" in h for h in headers_lower):
                    tables.append((headers, rows))
                continue
        idx += 1
    return tables


class TestTier1R4OSS(unittest.TestCase):
    def test_t1_r4_01_vendored_assets_exist_and_served_locally(self):
        vendor_dir = ROOT / "web" / "vendor"
        self.assertTrue(vendor_dir.is_dir(), f"Missing web/vendor/ directory: {vendor_dir}")
        required_patterns = [
            "modern-normalize.css",
            "marked",
            "prism",
            "tabler-sprite.svg",
        ]
        found_names = [p.name for p in vendor_dir.rglob("*") if p.is_file()]
        for needle in required_patterns:
            self.assertTrue(any(needle in name for name in found_names), f"Missing vendored asset matching {needle}")

        with EphemeralAvalonEnv() as env:
            env.start_relay()
            for fname in ("modern-normalize.css", "tabler-sprite.svg"):
                st, hdrs, raw, _ = env.http_request(f"/vendor/{fname}", actor=None)
                self.assertEqual(st, 200, f"/vendor/{fname} returned {st}")
                self.assertGreater(len(raw), 100)
                self.assertIn("default-src 'self'", hdrs.get("content-security-policy", ""))

    def _assert_oss_manifest_mit_pure(self, text: str) -> None:
        self.assertIn("https://github.com/", text)
        self.assertIn("MIT", text)

        stripped_text = _strip_fenced_code_blocks(text)
        inventory_tables = _extract_oss_inventory_tables(text)
        self.assertTrue(inventory_tables, "Manifest missing third-party OSS inventory markdown table")

        all_rows: list[list[str]] = []
        for headers, rows in inventory_tables:
            headers_lower = [h.lower() for h in headers]
            lic_indices = [i for i, h in enumerate(headers_lower) if "spdx" in h or "license" in h]
            self.assertTrue(lic_indices, f"Inventory table missing SPDX/License column: {headers}")
            strict_lic_indices = [
                i
                for i in lic_indices
                if not any(
                    tok in headers_lower[i]
                    for tok in ("note", "comment", "detail", "evidence", "url", "link", "path")
                )
            ]
            enforce_exact_indices = set(strict_lic_indices or lic_indices)
            repo_indices = [
                i for i, h in enumerate(headers_lower) if "repo" in h or "github" in h or "url" in h
            ]
            for row in rows:
                self.assertEqual(len(row), len(headers), f"Malformed inventory table row: {row}")
                for lic_idx in lic_indices:
                    spdx_val = row[lic_idx].strip().strip("`*_").strip()
                    spdx_upper = spdx_val.upper()
                    forbidden_match = _FORBIDDEN_LICENSE_RE.search(spdx_val)
                    self.assertIsNone(
                        forbidden_match,
                        f"Forbidden non-MIT license marker {forbidden_match.group(0) if forbidden_match else ''} in inventory license column {headers[lic_idx]!r}: {row}",
                    )
                    if lic_idx in enforce_exact_indices:
                        self.assertEqual(
                            spdx_upper,
                            "MIT",
                            f"Third-party OSS inventory row must declare MIT in {headers[lic_idx]!r}, got {spdx_val!r}: {row}",
                        )
                for repo_idx in repo_indices:
                    self.assertIn(
                        "https://github.com/",
                        row[repo_idx],
                        f"Third-party OSS inventory row missing GitHub URL: {row}",
                    )
                row_text = " | ".join(row)
                self.assertIn(
                    "https://github.com/",
                    row_text,
                    f"Third-party OSS inventory row missing GitHub URL: {row}",
                )
                row_forbidden = _FORBIDDEN_LICENSE_RE.search(row_text)
                self.assertIsNone(
                    row_forbidden,
                    f"Forbidden non-MIT license marker {row_forbidden.group(0) if row_forbidden else ''} in OSS inventory row: {row}",
                )
                all_rows.append(row)

        self.assertGreaterEqual(len(all_rows), 4, f"Expected >= 4 OSS inventory rows, got {len(all_rows)}")
        rows_blob_lower = "\n".join(" | ".join(r) for r in all_rows).lower()
        for lib in ("marked", "prism", "tabler", "modern-normalize"):
            self.assertIn(lib, rows_blob_lower, f"OSS inventory table missing required library: {lib}")

        component_licenses = _COMPONENT_LICENSE_RE.findall(stripped_text)
        self.assertGreaterEqual(
            len(component_licenses),
            4,
            f"Expected >= 4 per-component License entries in manifest, got {len(component_licenses)}",
        )
        for lic in component_licenses:
            lic_clean = lic.strip().strip("`*_").strip()
            lic_upper = lic_clean.upper()
            lic_forbidden = _FORBIDDEN_LICENSE_RE.search(lic_clean)
            self.assertIsNone(
                lic_forbidden,
                f"Forbidden non-MIT license marker {lic_forbidden.group(0) if lic_forbidden else ''} in per-component License entry: {lic!r}",
            )
            self.assertEqual(lic_upper, "MIT", f"Per-component License entry must declare MIT, got {lic!r}")

    def test_t1_r4_02_oss_licenses_manifest_mit_completeness(self):
        manifest = ROOT / "docs" / "oss-licenses-manifest.md"
        self.assertTrue(manifest.is_file(), f"Missing {manifest}")
        text = manifest.read_text(encoding="utf-8")
        self._assert_oss_manifest_mit_pure(text)

    def test_t1_r4_03_marked_lexer_pure_dom_gfm_rendering(self):
        with EphemeralAvalonEnv() as env:
            env.start_relay()
            st_t, th = env.http_json(
                "/api/threads",
                method="POST",
                body={"key": make_synthetic_uuid(), "scope": "demo", "title": "GFM 渲染测试"},
                actor="owner",
            )
            self.assertEqual(st_t, 200)
            md_sample = (
                "| ColA | ColB |\n| --- | --- |\n| 1 | 2 |\n\n"
                "- [x] Checked Task\n\n"
                "~~deprecated~~\n\n"
                "> Quoted line\n\n"
                "[safe](https://example.org)\n\n"
                "```python\ndef hello():\n    return 42\n```\n"
            )
            st_m, _ = env.http_json(
                f"/api/threads/{th['id']}/messages",
                method="POST",
                body={"key": make_synthetic_uuid(), "text": md_sample},
                actor="owner",
            )
            self.assertEqual(st_m, 200)

            rc, report = env.run_cdp(
                mode="baseline",
                viewport="1440x900",
                scheme="dark",
                screenshots=False,
                extra_args=["--check-markdown"],
            )
            self.assertEqual(rc, 0, report)
            md_info = report.get("markdownCheck") or {}
            self.assertGreaterEqual(md_info.get("tables", 0), 1)
            self.assertGreaterEqual(md_info.get("checks", 0), 1)
            self.assertGreaterEqual(md_info.get("dels", 0), 1)

    def test_t1_r4_04_prism_tokenize_offline_syntax_highlighting(self):
        with EphemeralAvalonEnv() as env:
            env.start_relay()
            st_t, th = env.http_json(
                "/api/threads",
                method="POST",
                body={"key": make_synthetic_uuid(), "scope": "demo", "title": "Prism 语法高亮"},
                actor="owner",
            )
            self.assertEqual(st_t, 200)
            env.http_json(
                f"/api/threads/{th['id']}/messages",
                method="POST",
                body={
                    "key": make_synthetic_uuid(),
                    "text": "```python\ndef greet(name: str) -> str:\n    return f'hi {name}'\n```\n\n```javascript\nconst x = 10;\n```",
                },
                actor="owner",
            )
            rc, report = env.run_cdp(
                mode="baseline",
                viewport="1440x900",
                scheme="dark",
                screenshots=False,
                extra_args=["--check-markdown"],
            )
            self.assertEqual(rc, 0, report)
            md_info = report.get("markdownCheck") or {}
            self.assertGreaterEqual(md_info.get("codeTokens", 0), 1, f"Expected Prism .token spans: {md_info}")

    def test_t1_r4_06_tauri_recursive_glob_and_csp(self):
        tauri_conf = json.loads((ROOT / "desktop" / "src-tauri" / "tauri.conf.json").read_text(encoding="utf-8"))
        resources = tauri_conf.get("bundle", {}).get("resources", {})
        web_globs = [k for k in resources if "web" in k]
        self.assertTrue(
            any("**" in g or g.endswith("web/") for g in web_globs),
            f"tauri.conf.json must include web/vendor assets: {web_globs}",
        )
        csp = tauri_conf.get("app", {}).get("security", {}).get("csp", "")
        self.assertIn("default-src 'self'", csp)
        self.assertNotIn("https://", csp)
