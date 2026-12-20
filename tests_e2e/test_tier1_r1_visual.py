"""Tier 1 — R1: Visual Comfort, Magpie CSS Consolidation, Typography & Audit (6 tests)."""
from __future__ import annotations

import re
import subprocess
import unittest

from tests_e2e.harness import EphemeralAvalonEnv, PYTHON_EXE, ROOT


def _strip_comments_preserve_lines(text: str, ext: str) -> str:
    """Strip HTML/SVG/CSS/JS comments while preserving string literals and line numbers."""
    if ext in {".html", ".htm", ".svg"}:
        def _blank(match: re.Match[str]) -> str:
            return re.sub(r"[^\n]", " ", match.group(0))

        text = re.sub(r"<!--[\s\S]*?-->", _blank, text)
        text = re.sub(r"/\*[\s\S]*?\*/", _blank, text)
        return text

    if ext == ".css":
        return re.sub(
            r"/\*[\s\S]*?\*/",
            lambda m: re.sub(r"[^\n]", " ", m.group(0)),
            text,
        )

    out: list[str] = []
    i = 0
    n = len(text)
    in_quote: str | None = None
    while i < n:
        ch = text[i]
        nxt = text[i + 1] if i + 1 < n else ""

        if in_quote is not None:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(nxt)
                i += 2
                continue
            if ch == in_quote:
                in_quote = None
            i += 1
            continue

        if ch in ("'", '"', "`"):
            in_quote = ch
            out.append(ch)
            i += 1
            continue

        if ch == "/" and nxt == "/":
            while i < n and text[i] != "\n":
                out.append(" ")
                i += 1
            continue

        if ch == "/" and nxt == "*":
            out.append("  ")
            i += 2
            while i < n:
                if text[i] == "*" and i + 1 < n and text[i + 1] == "/":
                    out.append("  ")
                    i += 2
                    break
                out.append("\n" if text[i] == "\n" else " ")
                i += 1
            continue

        out.append(ch)
        i += 1
    return "".join(out)

BANNED_FONTS_RE = re.compile(
    r"Ma\s*Shan\s*Zheng|ZCOOL\s*KuaiLe|ZCOOL\s*QingKe|Comic\s*Sans|Papyrus|Brush\s*Script",
    re.I,
)
CSP_UNSAFE_DOM_RE = re.compile(
    r"\.style\.|\bstyle\s*=|\.(?:innerHTML|outerHTML)\b|insertAdjacentHTML\s*\(|\beval\s*\(|new\s+Function\s*\("
)
EXTERNAL_NET_RE = re.compile(
    r"""(?:src|href|url)\s*[=(]\s*["']?https?://(?!127\.0\.0\.1|localhost)|@import\s+["']https?://""",
    re.I,
)


class TestTier1R1Visual(unittest.TestCase):
    def test_t1_r1_02_consolidated_css_tokens_and_surface_ladder(self):
        with EphemeralAvalonEnv() as env:
            env.start_relay()
            st, hdrs, raw, _ = env.http_request("/style.css", actor=None)
            self.assertEqual(st, 200)
            css = raw.decode("utf-8")
            self.assertIn("default-src 'self'", hdrs.get("content-security-policy", ""))
            # Consolidated CSS should not retain 6 separate :root blocks or 16k+ historical bloat
            root_blocks = len(re.findall(r"(?m)^:root\s*\{", css))
            self.assertLessEqual(root_blocks, 2, f"Expected consolidated :root blocks, found {root_blocks}")
            self.assertLess(len(css.splitlines()), 12000, "Historical CSS bloat not yet consolidated")
            self.assertIn('[data-color-scheme="light"]', css)
            for token in ("--bg", "--card", "--card-2", "--fg", "--muted", "--faint"):
                self.assertIn(token, css, f"Missing CSS token {token}")
            self.assertRegex(css, r"14px")
            self.assertRegex(css, r"68ch")

    def test_t1_r1_03_static_csp_and_zero_slop_dom_hygiene(self):
        web_dir = ROOT / "web"
        files = [
            p for p in sorted(web_dir.rglob("*"))
            if p.is_file() and p.suffix.lower() in {".html", ".js", ".css", ".svg"}
        ]
        self.assertTrue(files, "No web assets found")
        violations: list[str] = []
        for path in files:
            rel = path.relative_to(ROOT).as_posix()
            text = path.read_text(encoding="utf-8")
            scan_text = _strip_comments_preserve_lines(text, path.suffix.lower())
            if CSP_UNSAFE_DOM_RE.search(scan_text):
                violations.append(f"{rel}: CSP-unsafe DOM/eval pattern found")
            if EXTERNAL_NET_RE.search(scan_text):
                violations.append(f"{rel}: external http(s) asset/CDN reference found")
            if BANNED_FONTS_RE.search(scan_text):
                violations.append(f"{rel}: banned font referenced")
        self.assertEqual(violations, [], "\n".join(violations))

    def test_t1_r1_04_http_csp_and_security_headers(self):
        with EphemeralAvalonEnv() as env:
            env.start_relay()
            for path in ("/", "/style.css", "/app.js"):
                st, hdrs, raw, _ = env.http_request(path, actor=None)
                self.assertEqual(st, 200, f"GET {path} returned {st}")
                self.assertGreater(len(raw), 0)
                csp = hdrs.get("content-security-policy", "")
                for directive in (
                    "default-src 'self'",
                    "object-src 'none'",
                    "base-uri 'none'",
                    "frame-ancestors 'none'",
                    "form-action 'self'",
                ):
                    self.assertIn(directive, csp, f"{path} missing CSP directive {directive}")
                self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")
                self.assertEqual(hdrs.get("referrer-policy"), "no-referrer")

    def test_t1_r1_05_dark_and_light_wcag_aa_contrast(self):
        with EphemeralAvalonEnv() as env:
            env.start_relay()
            for scheme in ("dark", "light"):
                rc, report = env.run_cdp(
                    mode="baseline",
                    viewport="1440x900",
                    scheme=scheme,
                    screenshots=False,
                    extra_args=["--check-contrast"],
                )
                self.assertEqual(rc, 0, f"Contrast check failed in {scheme}: {report}")
                self.assertEqual(report.get("contrastFailures"), [], f"{scheme} contrast failures: {report.get('contrastFailures')}")
                faint_checks = [c for c in report.get("contrastChecks", []) if c["fg"] == "--faint"]
                self.assertTrue(faint_checks, f"No --faint contrast measurements in {scheme}")
                for chk in faint_checks:
                    self.assertGreaterEqual(chk["ratio"], 4.5, f"{scheme} {chk}")

    def test_t1_r1_06_system_ui_completeness_preserved(self):
        with EphemeralAvalonEnv() as env:
            env.start_relay()
            rc, report = env.run_cdp(mode="full", viewport="1440x900", scheme="dark", screenshots=False)
            self.assertEqual(rc, 0, f"System UI completeness failed: {report}")
            self.assertEqual(report.get("missingViews"), [])
            self.assertEqual(report.get("missingDialogs"), [])
            self.assertIn("roundtable", report.get("viewsChecked", []))
            self.assertTrue(report["sanctuary"]["hasStage"])
            self.assertTrue(report["sanctuary"]["hasIsland"])
            self.assertTrue(report["sanctuary"]["hasPopover"])
            self.assertTrue(report["sanctuary"]["hasPet"])
