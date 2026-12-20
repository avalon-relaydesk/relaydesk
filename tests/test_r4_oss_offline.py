"""Offline, strict-CSP, license manifest, and audit verification for R4 MIT OSS vendoring."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET

from desk import windows_avalon_bundle
from probes import publication_check

REPO_ROOT = Path(__file__).resolve().parents[1]
WEB_VENDOR = REPO_ROOT / "web" / "vendor"
MANIFEST_PATH = REPO_ROOT / "docs" / "oss-licenses-manifest.md"
TAURI_CONF = REPO_ROOT / "desktop" / "src-tauri" / "tauri.conf.json"

UUID_RE = re.compile(
    r"(?<![a-fA-F0-9])[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}(?![a-fA-F0-9])"
)

EXISTING_ICON_IDS = (
    "icon-chat",
    "icon-tasks",
    "icon-roundtable",
    "icon-allowances",
    "icon-agents",
    "icon-gateway",
    "icon-users",
    "icon-activity",
    "icon-sidebar",
    "icon-detail",
    "icon-search",
    "icon-down",
    "icon-sun",
    "icon-moon",
    "icon-sliders",
    "icon-star-pet",
    "icon-logout",
    "icon-plus",
    "icon-send",
    "icon-chevron",
    "icon-shield",
    "icon-brain",
    "icon-pause",
    "icon-play",
    "icon-trash",
    "icon-layers",
    "icon-refresh",
    "icon-copy",
    "icon-check",
    "icon-reply",
    "icon-link",
)

R2_ICON_IDS = (
    "icon-user-plus",
    "icon-user-edit",
    "icon-user-cog",
    "icon-edit",
    "icon-archive",
    "icon-restore",
    "icon-preset-knight",
    "icon-preset-scholar",
    "icon-preset-traveler",
    "icon-preset-explorer",
    "icon-preset-poet",
    "icon-crown",
    "icon-palette",
    "icon-devices",
    "icon-cloud-sync",
    "icon-key",
)

R3_ICON_IDS = (
    "icon-team-dag",
    "icon-git-branch",
    "icon-git-fork",
    "icon-run-stop",
    "icon-step-ready",
    "icon-step-blocked",
    "icon-step-wait",
    "icon-verify-shield",
    "icon-approve",
    "icon-reject",
    "icon-rework",
    "icon-retry",
    "icon-deliver",
    "icon-flag-finish",
    "icon-alert",
    "icon-terminal",
    "icon-eye",
    "icon-file-check",
    "icon-close",
)


class R4OssOfflineTests(unittest.TestCase):
    def test_oss_manifest_and_vendored_files_bidirectional_coverage(self) -> None:
        self.assertTrue(MANIFEST_PATH.is_file(), "Missing docs/oss-licenses-manifest.md")
        manifest = MANIFEST_PATH.read_text(encoding="utf-8")
        self.assertIsNone(UUID_RE.search(manifest))

        required_entries = [
            ("https://github.com/markedjs/marked", "18.4.1", "MIT"),
            ("https://github.com/PrismJS/prism", "1.30.0", "MIT"),
            ("https://github.com/tabler/tabler-icons", "3.56.0", "MIT"),
            ("https://github.com/sindresorhus/modern-normalize", "3.0.1", "MIT"),
            ("https://github.com/yetone/magpie", "v0.1.5197", "MIT"),
            ("https://github.com/microsoft/fluentui-system-icons", "MIT", "MIT"),
        ]
        for repo_url, ver, lic in required_entries:
            self.assertIn(repo_url, manifest)
            self.assertIn(ver, manifest)
            self.assertIn(lic, manifest)

        web_files = [p for p in sorted(WEB_VENDOR.rglob("*")) if p.is_file()]
        self.assertGreaterEqual(len(web_files), 14)
        for path in web_files:
            rel = path.relative_to(REPO_ROOT).as_posix()
            self.assertIn(rel, manifest, f"Vendored file {rel} missing from manifest")

    def test_web_vendor_strict_csp_and_offline_compliance(self) -> None:
        forbidden_csp = re.compile(
            r"(?:eval\(|new Function\s*\(|\.style\.|\bstyle\s*=|innerHTML|outerHTML|insertAdjacentHTML)"
        )
        forbidden_net = re.compile(
            r"(?:<script[^>]+https?://|<link[^>]+https?://|@import\b|\bfetch\s*\(|\bXMLHttpRequest\b|url\(\s*['\"]?https?://)",
            re.IGNORECASE,
        )
        js_files = sorted(WEB_VENDOR.glob("*.js"))
        self.assertGreaterEqual(len(js_files), 10)

        for path in sorted(WEB_VENDOR.rglob("*")):
            if not path.is_file():
                continue
            raw = path.read_bytes()
            self.assertLessEqual(len(raw), 4 * 1024 * 1024, f"{path.name} exceeds 4 MiB")
            text = raw.decode("utf-8")
            self.assertIsNone(UUID_RE.search(text), f"UUID found in {path.name}")
            if path.suffix.lower() in {".js", ".css", ".svg"}:
                self.assertIsNone(forbidden_csp.search(text), f"CSP hazard in {path.name}")
                self.assertIsNone(forbidden_net.search(text), f"Network hazard in {path.name}")

        for js_file in js_files:
            proc = subprocess.run(
                ["node", "--check", str(js_file)],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, f"node --check failed on {js_file.name}: {proc.stderr}")

    def test_tabler_sprite_svg_inventory_and_stroke_width(self) -> None:
        sprite_path = WEB_VENDOR / "tabler-sprite.svg"
        self.assertTrue(sprite_path.is_file())
        tree = ET.parse(sprite_path)
        root = tree.getroot()
        self.assertEqual(root.attrib.get("stroke-width"), "1.5")
        for elem in root.iter():
            self.assertNotIn("style", elem.attrib)

        symbols = {
            elem.attrib["id"]: elem
            for elem in root.iter("{http://www.w3.org/2000/svg}symbol")
            if "id" in elem.attrib
        }
        expected_ids = EXISTING_ICON_IDS + R2_ICON_IDS + R3_ICON_IDS
        self.assertEqual(len(expected_ids), 66)
        self.assertEqual(len(symbols), 66)
        for icon_id in expected_ids:
            self.assertIn(icon_id, symbols, f"Missing symbol {icon_id}")
            sym = symbols[icon_id]
            self.assertEqual(sym.attrib.get("viewBox"), "0 0 24 24")
            self.assertEqual(sym.attrib.get("stroke-width"), "1.5")
            self.assertEqual(sym.attrib.get("fill"), "none")
            self.assertGreater(len(list(sym)), 0, f"Empty symbol {icon_id}")

    def test_vendored_js_libs_execute_offline_in_node(self) -> None:
        script = r"""
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const vendorDir = process.argv[1];

const ctx = { console, setTimeout, clearTimeout, structuredClone };
ctx.window = ctx;
ctx.self = ctx;
ctx.globalThis = ctx;

vm.runInNewContext(fs.readFileSync(path.join(vendorDir, 'marked.umd.js'), 'utf8'), ctx);
const mdTokens = ctx.marked.lexer('# Avalon\n\n| Step | State |\n|---|---|\n| plan | verified |\n\n- [x] shipped\n');
if (!mdTokens.some((t) => t.type === 'table')) throw new Error('marked table missing');
if (!mdTokens.some((t) => t.type === 'list' && t.items && t.items[0].task && t.items[0].checked)) {
  throw new Error('marked task list missing');
}

vm.runInNewContext(fs.readFileSync(path.join(vendorDir, 'prism-core.js'), 'utf8'), ctx);
for (const lang of ['clike', 'javascript', 'typescript', 'python', 'bash', 'json', 'css', 'diff']) {
  vm.runInNewContext(fs.readFileSync(path.join(vendorDir, `prism-${lang}.min.js`), 'utf8'), ctx);
}
if (ctx.Prism.manual !== true) throw new Error('Prism.manual must default to true');
const samples = {
  clike: 'int main() { return 0; }',
  javascript: 'const step = (id) => id.trim();',
  typescript: 'interface TeamRun { id: string; status: "running" | "completed"; }',
  python: 'def verify_step(ok: bool) -> int:\n    return 0 if ok else 1',
  bash: 'python3 -m probes.publication_check',
  json: '{"roundtable": "ok", "verified": true}',
  css: '.panel-node { color: var(--fg); }',
  diff: '@@ -1 +1 @@\n-old\n+new',
};
for (const [lang, sample] of Object.entries(samples)) {
  const toks = ctx.Prism.tokenize(sample, ctx.Prism.languages[lang]);
  if (!Array.isArray(toks) || toks.length === 0) throw new Error(`Prism.tokenize empty for ${lang}`);
}
let cspBlocked = false;
try {
  ctx.Prism.highlightElement({
    className: 'language-python',
    textContent: 'x = 1',
    parentElement: null,
    getAttribute: () => null,
    hasAttribute: () => false,
    classList: { add() {}, contains() { return false; } },
  });
} catch (err) {
  cspBlocked = /CSP/.test(String(err));
}
if (!cspBlocked) throw new Error('Prism.highlightElement must throw under strict CSP');
"""
        proc = subprocess.run(
            ["node", "-e", script, str(WEB_VENDOR)],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)

    def test_tauri_resource_globs_and_windows_bundle_include_vendors(self) -> None:
        conf = json.loads(TAURI_CONF.read_text(encoding="utf-8"))
        resources = conf["bundle"]["resources"]
        self.assertEqual(resources.get("../../desk/"), "desk/")
        self.assertEqual(resources.get("../../web/"), "web/")

        collected = windows_avalon_bundle._collect_source_files(REPO_ROOT)
        expected_collected = [
            "assets/brand/avalon/ASSETS_LICENSE.md",
            "assets/brand/avalon/asset-manifest.json",
            "assets/brand/avalon/fonts/InterVariable.woff2",
            "assets/brand/avalon/fonts/JetBrainsMono-Variable.woff2",
            "web/vendor/modern-normalize.css",
            "web/vendor/marked.umd.js",
            "web/vendor/prism-core.js",
            "web/vendor/prism-avalon.css",
            "web/vendor/tabler-sprite.svg",
            "web/vendor/LICENSES.txt",
        ]
        for rel in expected_collected:
            self.assertIn(rel, collected, f"{rel} missing from Windows bundle source tree")

    def test_publication_check_passes_cleanly(self) -> None:
        _, problems = publication_check.check(REPO_ROOT)
        self.assertEqual(problems, set(), f"Unexpected publication issues: {problems}")

    def test_mascot_brand_routes_and_manifest_availability_injection(self) -> None:
        from desk import server as relay_server

        expected_urls = (
            "/brand/mascot/saber-mascot-knight.webp",
            "/brand/mascot/saber-mascot-knight-blink.webp",
            "/brand/mascot/saber-mascot-knight-happy.webp",
            "/brand/mascot/saber-mascot-knight-thinking.webp",
            "/brand/mascot/saber-mascot-scholar.webp",
            "/brand/mascot/saber-mascot-scholar-blink.webp",
            "/brand/mascot/saber-mascot-scholar-happy.webp",
            "/brand/mascot/saber-mascot-scholar-thinking.webp",
            "/brand/mascot/saber-mascot-traveler.webp",
            "/brand/mascot/saber-mascot-traveler-blink.webp",
            "/brand/mascot/saber-mascot-traveler-happy.webp",
            "/brand/mascot/saber-mascot-traveler-thinking.webp",
            "/brand/mascot/saber-mascot-explorer.webp",
            "/brand/mascot/saber-mascot-explorer-blink.webp",
            "/brand/mascot/saber-mascot-explorer-happy.webp",
            "/brand/mascot/saber-mascot-explorer-thinking.webp",
            "/brand/mascot/saber-mascot-poet.webp",
            "/brand/mascot/saber-mascot-poet-blink.webp",
            "/brand/mascot/saber-mascot-poet-happy.webp",
            "/brand/mascot/saber-mascot-poet-thinking.webp",
            "/brand/mascot/saber-mascot-paws.webp",
            "/brand/mascot/saber-mascot-paws-scholar.webp",
            "/brand/mascot/saber-mascot-paws-traveler.webp",
            "/brand/mascot/saber-mascot-paws-explorer.webp",
            "/brand/mascot/saber-mascot-paws-poet.webp",
        )
        for url in expected_urls:
            self.assertIn(url, relay_server.BRAND_ASSETS)
            rel_sub, mime = relay_server.BRAND_ASSETS[url]
            self.assertEqual(mime, "image/webp")
            self.assertTrue(rel_sub.startswith("mascot/"))

        rendered = json.loads(relay_server.render_brand_asset_manifest().decode("utf-8"))
        mascot_by_url = {item["web_url"]: item for item in rendered.get("mascot_assets", [])}
        self.assertEqual(set(mascot_by_url.keys()), set(expected_urls))
        for url, item in mascot_by_url.items():
            self.assertIsInstance(item.get("available"), bool)
            disk_exists = (REPO_ROOT / item["path"]).is_file()
            self.assertFalse(disk_exists, url)
            self.assertTrue(item["minimal_fallback"], url)
            self.assertTrue(item["available"], url)
            self.assertEqual(relay_server.minimal_brand_fallback(url)[1], "image/svg+xml")


if __name__ == "__main__":
    unittest.main()
