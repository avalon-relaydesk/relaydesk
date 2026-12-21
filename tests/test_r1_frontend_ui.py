"""Frontend R1-R4 unit, strict-CSP, static-allowlist, and headless Chrome CDP tests."""
from __future__ import annotations

from contextlib import ExitStack
import http.client
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest

from desk.admin import init
from desk.server import Relay, STATIC
from desk.store import Store

REPO_ROOT = Path(__file__).resolve().parents[1]
WEB_DIR = REPO_ROOT / "web"
CDP_PROBE = REPO_ROOT / "tests_e2e" / "cdp_probe.mjs"
TEMP_DIR_BASE = "/dev/shm" if Path("/dev/shm").is_dir() else None

CSP_HAZARD_RE = re.compile(
    r"\.style\.|\bstyle\s*=|\.(?:innerHTML|outerHTML)\b|insertAdjacentHTML\s*\(|\beval\s*\(|new\s+Function\s*\("
    r"|setAttribute\s*\(\s*['\"]style['\"]|\bcssText\b|\bcreateContextualFragment\b|\bdocument\.write(?:ln)?\s*\(|javascript\s*:",
    re.I,
)
HTML_INLINE_EVENT_RE = re.compile(r"<[^>]+\s+on[a-z]+\s*=", re.I)
EXTERNAL_CDN_RE = re.compile(
    r"""(?:src|href|url)\s*[=(]\s*["']?https?://(?!127\.0\.0\.1|localhost)|@import\s+["']https?://""",
    re.I,
)


def _strip_comments_for_scan(text: str, suffix: str) -> str:
    if suffix in {".html", ".svg"}:
        text = re.sub(r"<!--[\s\S]*?-->", " ", text)
        return re.sub(r"/\*[\s\S]*?\*/", " ", text)
    if suffix == ".css":
        return re.sub(r"/\*[\s\S]*?\*/", " ", text)
    # Preserve string literals while removing JS // and /* */ comments
    out: list[str] = []
    i = 0
    n = len(text)
    quote: str | None = None
    while i < n:
        ch = text[i]
        nxt = text[i + 1] if i + 1 < n else ""
        if quote:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(nxt)
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in ("'", '"', "`"):
            quote = ch
            out.append(ch)
            i += 1
            continue
        if ch == "/" and nxt == "/":
            while i < n and text[i] != "\n":
                i += 1
            continue
        if ch == "/" and nxt == "*":
            i += 2
            while i < n and not (text[i] == "*" and i + 1 < n and text[i + 1] == "/"):
                i += 1
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


class FrontendR1ToR4Tests(unittest.TestCase):
    def test_css_consolidated_and_tokens_intact(self) -> None:
        css = (WEB_DIR / "style.css").read_text(encoding="utf-8")
        self.assertTrue(
            css.split("}", 1)[0].strip().startswith(":root"),
            "web/style.css must begin with :root for desk/owner_snapshot.py compatibility",
        )
        lines = css.splitlines()
        self.assertLess(len(lines), 10200, f"Expected consolidated style.css < 10200 lines, got {len(lines)}")
        self.assertEqual(css.count("{"), css.count("}"), "web/style.css braces must remain balanced")
        non_vendor_css = sorted(WEB_DIR.glob("*.css"))
        total_css_lines = 0
        for css_path in non_vendor_css:
            txt = css_path.read_text(encoding="utf-8")
            self.assertEqual(txt.count("{"), txt.count("}"), f"{css_path.name} braces must remain balanced")
            total_css_lines += len(txt.splitlines())
        self.assertLess(
            total_css_lines,
            10800,
            f"Expected total non-vendor web/*.css < 10800 lines, got {total_css_lines}",
        )
        root_blocks = len(re.findall(r"(?m)^:root\s*[,{]", css))
        self.assertLessEqual(root_blocks, 2, f"Expected <= 2 :root blocks, found {root_blocks}")
        self.assertIn('[data-color-scheme="light"]', css)
        for token in ("--bg", "--card", "--card-2", "--pane", "--fg", "--muted", "--faint", "--ed-gold-ink"):
            self.assertIn(token, css)
        self.assertIn("14px", css)
        self.assertIn("68ch", css)
        self.assertIn("prefers-reduced-motion", css)
        self.assertNotIn("slice(0, 5)", (WEB_DIR / "saber-stage.js").read_text(encoding="utf-8"))

    def test_reading_measure_fallback_and_token(self) -> None:
        css = (WEB_DIR / "style.css").read_text(encoding="utf-8")
        self.assertRegex(css, r"--measure\s*:\s*68ch\s*;")

        body_match = re.search(
            r"\.event-text[^{]*\.md-body[^{]*\.team-deliverable-body\s*\{([^}]+)\}",
            css,
        )
        self.assertIsNotNone(body_match, "Reading body selector rule not found in web/style.css")
        body_decl = body_match.group(1)
        self.assertRegex(body_decl, r"max-width\s*:\s*68ch\s*;[^}]*max-width\s*:\s*var\(--measure\)\s*;")

        goal_match = re.search(r"\.team-run-goal\s*\{([^}]+)\}", css)
        self.assertIsNotNone(goal_match, ".team-run-goal selector rule not found in web/style.css")
        goal_decl = goal_match.group(1)
        self.assertRegex(goal_decl, r"max-width\s*:\s*68ch\s*;[^}]*max-width\s*:\s*var\(--measure\)\s*;")

    def test_mobile_pet_composer_lift_is_scoped_away_from_hero_curtain(self) -> None:
        css = (WEB_DIR / "style.css").read_text(encoding="utf-8")
        media_match = re.search(
            r"@media\s*\(\s*max-width\s*:\s*760px\s*\)\s*\{([\s\S]*?)@media\s*\(\s*max-width\s*:\s*600px\s*\)",
            css,
        )
        self.assertIsNotNone(media_match, "@media (max-width: 760px) block not found in web/style.css")
        mobile_block = media_match.group(1)
        self.assertNotRegex(
            mobile_block,
            r"bottom\s*:\s*196px",
            "bottom: 196px on .saber-pet-root fails to clear expanded mobile .compose",
        )
        self.assertRegex(
            mobile_block,
            r"html:not\(\[data-pet-standalone=\"1\"\]\)\s+\.layout:has\(#discussion-view:not\(\[hidden\]\)\s+#thread-view:not\(\[hidden\]\)\s+\.compose:not\(\[hidden\]\)\)\s*~\s*\.saber-pet-root\s*\{[^}]*display\s*:\s*none",
        )
        self.assertRegex(
            mobile_block,
            r"html:not\(\[data-pet-standalone=\"1\"\]\)\s+\.layout:has\(\.wide-view:not\(\[hidden\]\)\)\s*~\s*\.saber-pet-root\s*\{[^}]*display\s*:\s*none",
        )
        self.assertRegex(
            mobile_block,
            r"html:not\(\[data-pet-standalone=\"1\"\]\)\s+\.layout:is\(\[data-drawer=\"nav\"\],\s*\[data-drawer=\"detail\"\]\)\s*~\s*\.saber-pet-root\s*\{[^}]*display\s*:\s*none",
        )
        self.assertRegex(mobile_block, r"\.saber-pet-root\s*\{[^}]*bottom\s*:\s*12px")
        self.assertRegex(mobile_block, r"#open-sidebar\s*\{[^}]*background\s*:[^}]*border\s*:")

        short_match = re.search(
            r"@media\s*\(\s*max-height\s*:\s*560px\s*\)\s*\{([\s\S]*?)@media\s*\(",
            css,
        )
        self.assertIsNotNone(short_match, "@media (max-height: 560px) block not found in web/style.css")
        self.assertRegex(
            short_match.group(1),
            r"html:not\(\[data-pet-standalone=\"1\"\]\)\s+#saber-pet-root\s*\{[^}]*display\s*:\s*none",
        )

    def test_cdp_screenshot_dir_outside_repo_and_cli_alias(self) -> None:
        from unittest.mock import patch
        from tests_e2e.harness import resolve_cdp_screenshot_dir

        default_dir = Path("/dev/shm/avalon-default-shots")
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AVALON_CDP_SCREENSHOT_DIR", None)
            self.assertEqual(resolve_cdp_screenshot_dir(default_dir), default_dir)

        with patch.dict(os.environ, {"AVALON_CDP_SCREENSHOT_DIR": str(REPO_ROOT / "web")}):
            with self.assertRaises(ValueError):
                resolve_cdp_screenshot_dir(default_dir)

        with patch.dict(os.environ, {"AVALON_CDP_SCREENSHOT_DIR": str(REPO_ROOT)}):
            with self.assertRaises(ValueError):
                resolve_cdp_screenshot_dir(default_dir)

        outside_dir = Path("/dev/shm/avalon-test-shots")
        with patch.dict(os.environ, {"AVALON_CDP_SCREENSHOT_DIR": str(outside_dir)}):
            self.assertEqual(resolve_cdp_screenshot_dir(default_dir), outside_dir.resolve())

        probe_src = CDP_PROBE.read_text(encoding="utf-8")
        self.assertIn("arg === '--screenshot'", probe_src)
        self.assertIn("#saber-pet-root", probe_src)
        self.assertIn(".hero-pill", probe_src)
        self.assertIn(".compose-capsule", probe_src)
        self.assertIn(".compose select", probe_src)
        self.assertIn(".compose textarea", probe_src)
        self.assertIn("--check-active-composer", probe_src)
        for marker in (
            ".wide-view:not([hidden]) button",
            ".wide-view:not([hidden]) select",
            ".wide-view:not([hidden]) input",
            ".wide-view:not([hidden]) textarea",
            ".wide-view:not([hidden]) summary",
            ".wide-view:not([hidden]) .team-stage-col",
            ".wide-view:not([hidden]) .team-step-item",
            ".wide-view:not([hidden]) .agent-row",
            ".wide-view:not([hidden]) .allow-card",
            ".wide-view:not([hidden]) .exchange-row",
            ".wide-view:not([hidden]) .persona-row",
            ".wide-view:not([hidden]) .gw-kpi-card",
            ".wide-view:not([hidden]) #team-dag-wrap",
            "inspectViewLayoutWithScroll",
            "clickableSelfOrChild",
            "#open-sidebar",
            "#close-sidebar",
        ):
            self.assertIn(marker, probe_src)

    def test_responsive_drawer_z_index_and_narrow_sanctuary_resize(self) -> None:
        css = (WEB_DIR / "style.css").read_text(encoding="utf-8")
        scrim_match = re.search(r"#nav-scrim\s*\{[^}]*z-index\s*:\s*(\d+)", css)
        self.assertIsNotNone(scrim_match)
        scrim_z = int(scrim_match.group(1))
        self.assertEqual(scrim_z, 25)

        self.assertNotRegex(
            css,
            r"\.layout[^\n{]*\[data-drawer[^\n{]*\.(left|right)\s*\{[^}]*z-index\s*:\s*6\b",
        )
        for pattern in (
            r"\.sanctuary-scrim\s*\{[^}]*z-index\s*:\s*27\b",
            r"\.sanctuary-stage\s*\{[^}]*position\s*:\s*fixed[^}]*z-index\s*:\s*28\b",
            r"@media\s*\(max-width:\s*1120px\)[\s\S]*?\.layout\[data-drawer=detail\]\s+\.right\s*\{[^}]*z-index\s*:\s*26\b",
            r"@media\s*\(max-width:\s*760px\)[\s\S]*?\.layout\[data-drawer=nav\]\s+\.left\s*\{[^}]*z-index\s*:\s*26\b",
        ):
            self.assertRegex(css, pattern)

        stage_js = (WEB_DIR / "saber-stage.js").read_text(encoding="utf-8")
        self.assertIn("matchMedia('(max-width: 1120px)')", stage_js)
        self.assertIn("setMode('focus', false)", stage_js)

        app_js = (WEB_DIR / "app.js").read_text(encoding="utf-8")
        self.assertIn("collapseNarrowSanctuaryIfOpen", app_js)
        self.assertIn("window.avalonSanctuary?.setMode?.('focus', false)", app_js)

    def test_v34_layout_peeking_mascot_and_desktop_chrome_polish(self) -> None:
        html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        css = (WEB_DIR / "style.css").read_text(encoding="utf-8")
        native_js = (WEB_DIR / "native-bridge.js").read_text(encoding="utf-8")
        island_js = (WEB_DIR / "dynamic-island.js").read_text(encoding="utf-8")
        pet_js = (WEB_DIR / "saber-pet.js").read_text(encoding="utf-8")
        mascot_js = (WEB_DIR / "composer-mascot.js").read_text(encoding="utf-8")

        # 1. Retired permanent right column & main-window corner pet; added top actions + scrim
        self.assertIn('<script src="/composer-mascot.js" defer></script>', html)
        self.assertIn('id="top-pair-btn"', html)
        self.assertIn('id="sanctuary-scrim"', html)
        self.assertIn('id="hero-prompt-shell"', html)
        self.assertRegex(html, r'<div[^>]*id="saber-pet-root"[^>]*\bhidden\b')
        self.assertNotIn('id="pet-toggle-btn"', html)
        self.assertIn("frameless: false", native_js)
        self.assertIn("auto_island_on_minimize: true", native_js)
        self.assertIn("createStandaloneCloseButton", island_js)
        self.assertIn("toggleDesktopIsland", island_js)
        self.assertIn("if (!standalone)", pet_js)

        # 2. Windows typography, structural hairlines, clean .event cards & z-index sandwich
        for marker in (
            "Segoe UI Variable Text",
            "Microsoft YaHei UI",
            "Cascadia Mono",
            'font-family: "InterVariable"',
            'font-family: "JetBrainsMono"',
        ):
            self.assertIn(marker, css)
        self.assertNotIn("html.is-desktop-shell body", css)
        self.assertRegex(css, r"\.left\s*\{[^}]*border:\s*0;\s*border-right:\s*1px solid var\(--line\)")
        self.assertRegex(css, r"\.right\s*\{[^}]*border:\s*0;\s*border-left:\s*1px solid var\(--line\)")
        self.assertNotRegex(css, r"\.event:hover\s*\{[^}]*background:\s*transparent")
        self.assertRegex(css, r"\.composer-mascot-back\s*\{[^}]*z-index:\s*6\b")
        self.assertRegex(css, r"\.compose-capsule\s*\{[^}]*z-index:\s*8\b")
        self.assertRegex(css, r"\.composer-mascot-front\s*\{[^}]*z-index:\s*10\b")

        # 3. Mascot dual-layer SVG + 5-form runtime smoke test in Node VM
        self.assertIn("window.avalonComposerMascot", mascot_js)
        if shutil.which("node"):
            smoke = r"""
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

function makeNode(tag) {
  const el = {
    tagName: String(tag || '').toUpperCase(),
    className: '',
    textContent: '',
    hidden: false,
    children: [],
    dataset: {},
    attributes: {},
    firstChild: null,
    isConnected: true,
    setAttribute(k, v) { this.attributes[k] = String(v); },
    getAttribute(k) { return this.attributes[k] ?? null; },
    addEventListener() {},
    closest() { return null; },
    contains(t) { return t === this || this.children.some(c => c.contains?.(t)); },
    getBoundingClientRect() { return { left: 400, top: 600, width: 92, height: 69 }; },
    animate() { return {}; },
    insertBefore(node, ref) {
      const idx = ref ? this.children.indexOf(ref) : -1;
      if (idx >= 0) this.children.splice(idx, 0, node);
      else this.children.unshift(node);
      this.firstChild = this.children[0] || null;
      return node;
    },
    append(...items) {
      for (const item of items) {
        if (item !== null && item !== undefined) this.children.push(item);
      }
      this.firstChild = this.children[0] || null;
    },
    replaceChildren(...items) {
      this.children = [];
      this.append(...items);
    },
  };
  return el;
}

const composeHost = makeNode('section');
const composeCapsule = makeNode('form');
composeHost.append(composeCapsule);
const bodyInput = makeNode('textarea');
const heroShell = makeNode('div');
const heroForm = makeNode('form');
heroShell.append(heroForm);
const heroInput = makeNode('input');

const doc = {
  readyState: 'complete',
  hidden: false,
  documentElement: makeNode('html'),
  createElement: tag => makeNode(tag),
  createElementNS: (_ns, tag) => makeNode(tag),
  getElementById: id => ({
    body: bodyInput,
    'hero-prompt-shell': heroShell,
    'hero-prompt-form': heroForm,
    'hero-topic-input': heroInput,
  }[id] || null),
  querySelector: sel => (sel === '#thread-view .compose' ? composeHost : null),
  addEventListener() {},
};

const ctx = {
  window: null,
  document: doc,
  URL,
  Element: Object,
  localStorage: { getItem: () => 'knight', setItem() {} },
  matchMedia: () => ({ matches: true }),
  requestAnimationFrame: () => 0,
  setTimeout: () => 0,
  clearTimeout() {},
  addEventListener() {},
  console,
  Object, Array, String, Number, Boolean, Math, Set, Map,
};
ctx.window = ctx;
ctx.globalThis = ctx;
ctx.location = { href: 'http://127.0.0.1:8080/' };
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(path.join(process.argv[1], 'composer-mascot.js'), 'utf8'), ctx);
ctx.avalonComposerMascot.setForm('explorer', { fromStage: true });
ctx.avalonComposerMascot.setTelemetry({ me: { is_owner: true } }, { id: 'collaborating', label: '协作中', detail: 'ok' });
ctx.avalonComposerMascot.triggerCheer();
console.log(JSON.stringify({
  count: ctx.avalonComposerMascot.getInstanceCount(),
  form: ctx.avalonComposerMascot.getForm(),
  state: ctx.avalonComposerMascot.getState(),
  composeKids: composeHost.children.map(c => c.className || c.tagName),
  heroKids: heroShell.children.map(c => c.className || c.tagName),
}));
"""
            proc = subprocess.run(
                ["node", "-e", smoke, str(WEB_DIR)],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            res = json.loads(proc.stdout)
            self.assertEqual(res["count"], 2)
            self.assertEqual(res["form"], "explorer")
            self.assertEqual(res["state"], "success")
            self.assertEqual(res["composeKids"][0], "composer-mascot-back is-compose")
            self.assertEqual(res["composeKids"][1], "FORM")
            self.assertEqual(res["composeKids"][2], "composer-mascot-front is-compose")
            self.assertEqual(res["heroKids"][0], "composer-mascot-back is-hero")
            self.assertEqual(res["heroKids"][1], "FORM")
            self.assertEqual(res["heroKids"][2], "composer-mascot-front is-hero")

    def test_v34_phase3_star_ring_presences_and_3d_svg_mascot_dual_engine(self) -> None:
        html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        css = (WEB_DIR / "style.css").read_text(encoding="utf-8")
        stage_js = (WEB_DIR / "saber-stage.js").read_text(encoding="utf-8")
        mascot_js = (WEB_DIR / "composer-mascot.js").read_text(encoding="utf-8")

        # 1. Sidebar Mini Star Ring + Hero Centered Large Star Ring markup & styles
        for marker in (
            'id="sidebar-star-ring"',
            'id="sidebar-star-ring-canvas"',
            'id="sidebar-star-ring-status"',
            'id="hero-star-ring"',
            'id="hero-star-ring-canvas"',
            'id="hero-star-ring-stage"',
            'id="hero-star-ring-status-btn"',
            'id="hero-star-ring-pair-btn"',
        ):
            self.assertIn(marker, html)
        for css_marker in (
            ".sidebar-star-ring",
            ".hero-star-ring",
            '[data-mascot-renderer="3d"]',
            ".cm-3d-back-img",
            ".cm-3d-paws-img",
        ):
            self.assertIn(css_marker, css)
        stage_bundle = stage_js
        for extra_stage in ("star-ring-canvas.js", "sanctuary-commander.js"):
            ep = WEB_DIR / extra_stage
            if ep.is_file():
                stage_bundle += "\n" + ep.read_text(encoding="utf-8")
        for stage_marker in ("class StarRingCanvas", "function openOrbit()", "syncStarRingWidgets"):
            self.assertIn(stage_marker, stage_bundle)

        # 2. All 9 Blender 3D mascot URLs registered in composer-mascot.js
        for name in (
            "saber-mascot-knight.webp",
            "saber-mascot-knight-blink.webp",
            "saber-mascot-knight-happy.webp",
            "saber-mascot-knight-thinking.webp",
            "saber-mascot-scholar.webp",
            "saber-mascot-traveler.webp",
            "saber-mascot-explorer.webp",
            "saber-mascot-poet.webp",
            "saber-mascot-paws.webp",
        ):
            self.assertIn(f"{name}", mascot_js)

        # 3. Node VM verification: 0 Image loads when available=false (SVG fallback),
        #    and seamless 3D dual-layer + expression/form switching when available=true.
        if shutil.which("node"):
            vm_script = r"""
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

function makeNode(tag) {
  const el = {
    tagName: String(tag || '').toUpperCase(),
    className: '',
    textContent: '',
    hidden: false,
    children: [],
    dataset: {},
    attributes: {},
    firstChild: null,
    isConnected: true,
    setAttribute(k, v) { this.attributes[k] = String(v); },
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attributes, k) ? this.attributes[k] : null; },
    addEventListener() {},
    closest() { return null; },
    contains(t) { return t === this || this.children.some(c => c.contains?.(t)); },
    getBoundingClientRect() { return { left: 400, top: 600, width: 92, height: 69 }; },
    animate() { return {}; },
    insertBefore(node, ref) {
      const idx = ref ? this.children.indexOf(ref) : -1;
      if (idx >= 0) this.children.splice(idx, 0, node);
      else this.children.unshift(node);
      this.firstChild = this.children[0] || null;
      return node;
    },
    append(...items) {
      for (const item of items) {
        if (item !== null && item !== undefined) this.children.push(item);
      }
      this.firstChild = this.children[0] || null;
    },
    replaceChildren(...items) { this.children = []; this.append(...items); },
  };
  return el;
}

function findByClass(root, cls) {
  if (String(root.className || '').split(/\s+/).includes(cls)) return root;
  for (const ch of root.children || []) {
    const hit = findByClass(ch, cls);
    if (hit) return hit;
  }
  return null;
}

const ALL_URLS = [
  '/brand/mascot/saber-mascot-knight.webp',
  '/brand/mascot/saber-mascot-knight-blink.webp',
  '/brand/mascot/saber-mascot-knight-happy.webp',
  '/brand/mascot/saber-mascot-knight-thinking.webp',
  '/brand/mascot/saber-mascot-scholar.webp',
  '/brand/mascot/saber-mascot-traveler.webp',
  '/brand/mascot/saber-mascot-explorer.webp',
  '/brand/mascot/saber-mascot-poet.webp',
  '/brand/mascot/saber-mascot-paws.webp',
];

async function run() {
  let manifestFlag = false;
  const loadedUrls = [];

  class FakeImage {
    constructor() { this._src = ''; this.naturalWidth = 0; }
    set src(val) {
      this._src = val;
      loadedUrls.push(val);
      this.naturalWidth = 256;
      if (typeof this.onload === 'function') this.onload();
    }
    get src() { return this._src; }
  }

  const composeHost = makeNode('section');
  composeHost.append(makeNode('form'));
  const heroShell = makeNode('div');
  heroShell.append(makeNode('form'));

  const doc = {
    readyState: 'complete',
    hidden: false,
    documentElement: makeNode('html'),
    createElement: tag => makeNode(tag),
    createElementNS: (_ns, tag) => makeNode(tag),
    getElementById: id => ({
      body: makeNode('textarea'),
      'hero-prompt-shell': heroShell,
      'hero-topic-input': makeNode('input'),
    }[id] || null),
    querySelector: sel => (sel === '#thread-view .compose' ? composeHost : null),
    addEventListener() {},
  };

  const ctx = {
    window: null,
    document: doc,
    URL,
    Element: Object,
    Image: FakeImage,
    localStorage: { getItem: () => 'knight', setItem() {} },
    matchMedia: () => ({ matches: true }),
    requestAnimationFrame: () => 0,
    setTimeout: () => 0,
    clearTimeout() {},
    addEventListener() {},
    AvalonAssetManifest: {
      ready: () => Promise.resolve(),
      refresh: () => Promise.resolve(),
      isAvailable: () => null,
      getManifest: () => ({
        mascot_assets: ALL_URLS.map(u => ({ web_url: u, available: manifestFlag })),
      }),
    },
    console, Object, Array, String, Number, Boolean, Math, Set, Map, Promise,
  };
  ctx.window = ctx;
  ctx.globalThis = ctx;
  ctx.location = { href: 'http://127.0.0.1:8080/' };
  vm.createContext(ctx);
  vm.runInContext(fs.readFileSync(path.join(process.argv[1], 'composer-mascot.js'), 'utf8'), ctx);
  await Promise.resolve();
  await Promise.resolve();

  const backImg = findByClass(composeHost, 'cm-3d-back-img');
  const pawsImg = findByClass(composeHost, 'cm-3d-paws-img');
  const svgPhase = {
    renderer: ctx.avalonComposerMascot.getRendererMode(),
    backRendererAttr: composeHost.children[0].dataset.mascotRenderer,
    loadedCount: loadedUrls.length,
    backSrc: backImg.getAttribute('src'),
    pawsSrc: pawsImg.getAttribute('src'),
  };

  // Flip all 9 sprites available=true and refresh -> must cleanly activate 3D dual-layer
  manifestFlag = true;
  await ctx.avalonComposerMascot.refreshAssets();
  const idleSrc = backImg.getAttribute('src');
  const pawsSrc3d = pawsImg.getAttribute('src');

  ctx.avalonComposerMascot.setTelemetry({ me: { is_owner: true } }, { id: 'thinking', label: '推演中', detail: 'ok' });
  const thinkingSrc = backImg.getAttribute('src');

  ctx.avalonComposerMascot.triggerCheer();
  const happySrc = backImg.getAttribute('src');

  ctx.avalonComposerMascot.setForm('scholar', { fromStage: true });
  const scholarSrc = backImg.getAttribute('src');

  ctx.avalonComposerMascot.setForm('poet', { fromStage: true });
  const poetSrc = backImg.getAttribute('src');

  console.log(JSON.stringify({
    svgPhase,
    phase3d: {
      renderer: ctx.avalonComposerMascot.getRendererMode(),
      backRendererAttr: composeHost.children[0].dataset.mascotRenderer,
      frontRendererAttr: composeHost.children[2].dataset.mascotRenderer,
      loadedCount: loadedUrls.length,
      idleSrc,
      pawsSrc3d,
      thinkingSrc,
      happySrc,
      scholarSrc,
      poetSrc,
    },
  }));
}
run().catch(e => { console.error(e); process.exit(1); });
"""
            proc = subprocess.run(
                ["node", "-e", vm_script, str(WEB_DIR)],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            out = json.loads(proc.stdout)
            self.assertEqual(out["svgPhase"]["renderer"], "svg")
            self.assertEqual(out["svgPhase"]["backRendererAttr"], "svg")
            self.assertEqual(out["svgPhase"]["loadedCount"], 0)
            self.assertIsNone(out["svgPhase"]["backSrc"])
            self.assertIsNone(out["svgPhase"]["pawsSrc"])
            self.assertEqual(out["phase3d"]["renderer"], "3d")
            self.assertEqual(out["phase3d"]["backRendererAttr"], "3d")
            self.assertEqual(out["phase3d"]["frontRendererAttr"], "3d")
            self.assertEqual(out["phase3d"]["loadedCount"], 9)
            self.assertEqual(out["phase3d"]["idleSrc"], "/brand/mascot/saber-mascot-knight.webp")
            self.assertEqual(out["phase3d"]["pawsSrc3d"], "/brand/mascot/saber-mascot-paws.webp")
            self.assertEqual(out["phase3d"]["thinkingSrc"], "/brand/mascot/saber-mascot-knight-thinking.webp")
            self.assertEqual(out["phase3d"]["happySrc"], "/brand/mascot/saber-mascot-knight-happy.webp")
            self.assertEqual(out["phase3d"]["scholarSrc"], "/brand/mascot/saber-mascot-scholar.webp")
            self.assertEqual(out["phase3d"]["poetSrc"], "/brand/mascot/saber-mascot-poet.webp")

    def test_v34_phase4_trust_tiers_patch_delete_and_saber_native_lite(self) -> None:
        html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        css = (WEB_DIR / "style.css").read_text(encoding="utf-8")
        app_js = (WEB_DIR / "app.js").read_text(encoding="utf-8")
        stage_js = (WEB_DIR / "saber-stage.js").read_text(encoding="utf-8")
        saber_js = (WEB_DIR / "saber.js").read_text(encoding="utf-8")

        # 1. Pairing dialog dual trust-tier selector & SAS confirmation trust bar
        for marker in (
            'id="pair-trust-section"',
            'id="pair-trust-picker"',
            'id="pair-trust-owner"',
            'data-trust-tier="owner_self"',
            'id="pair-trust-external"',
            'data-trust-tier="external_peer"',
            'id="pair-sas-trust-bar"',
            'id="pair-sas-trust-badge"',
            'id="pair-sas-trust-toggle"',
        ):
            self.assertIn(marker, html)
        self.assertRegex(html, r'id="pair-trust-external"[^>]*aria-checked="true"')
        self.assertRegex(html, r'id="pair-trust-owner"[^>]*aria-checked="false"')

        # 2. pairing-dialog.js + app.js contract wiring: start/join/confirm trust_tier, PATCH trust, DELETE node, /saber/health, policy_denied
        pairing_js = (WEB_DIR / "pairing-dialog.js").read_text(encoding="utf-8")
        for marker in ("saberApi('/saber/health'", "policy_denied", "buildPolicyDeniedError"):
            self.assertIn(marker, app_js)
        for marker in (
            "trust_tier: pairSelectedTrustTier",
            "`/nodes/${encodeURIComponent(cleanId)}/trust`, {trust_tier: tier}, 10000, 'PATCH'",
            "`/nodes/${encodeURIComponent(cleanId)}`, undefined, 10000, 'DELETE'",
            "pair-trust-toggle-btn",
            "pair-unbind-btn",
            "pair-node-confirm-bar",
            "pair-unbind-confirm-btn",
            "setTrustTier: updateNodeTrustTier",
            "unbindNode: unbindFederatedNode",
        ):
            self.assertIn(marker, pairing_js)

        # 3. CSS styles for trust tiers, native-lite runtime pill, remote handoff & dark-safe .saber-guide
        for css_marker in (
            ".pair-trust-section",
            ".pair-trust-option",
            ".pair-trust-pill.is-owner",
            ".pair-trust-pill.is-external",
            ".pair-node-confirm-bar",
            '.saber-cmd-runtime[data-state="native-lite"]',
            ".saber-remote-handoff",
            ".saber-trust-tag",
        ):
            self.assertIn(css_marker, css)
        self.assertNotIn("linear-gradient(135deg, var(--card-2) 0%, #ffffff 100%)", css)
        self.assertRegex(css, r"\.saber-hero-headline\s+h1\s*\{[^}]*text-wrap:\s*balance")
        self.assertRegex(css, r"\.saber-cmd-footer:has\(\.saber-cmd-target-select:not\(\[hidden\]\)\)\s+\.saber-cmd-hint\s*\{[^}]*flex:\s*1\s+0\s+100%")
        self.assertIn("img.dataset.form = formKey", saber_js)
        self.assertIn("refreshAssets:", stage_js)

        # 4. Node VM behavioral check on saber-stage.js:
        #    ADK vs native-lite badges, offline -> owner_self handoff button, external_peer policy banner & star-ring trust mix
        if shutil.which("node"):
            vm_script = r"""
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const idRegistry = new Map();

function makeClassList(el) {
  const set = new Set();
  const sync = () => { el._className = [...set].join(' '); };
  return {
    add(...items) { for (const c of items) if (c) set.add(c); sync(); },
    remove(...items) { for (const c of items) set.delete(c); sync(); },
    toggle(c, force) {
      const next = force === undefined ? !set.has(c) : Boolean(force);
      if (next) set.add(c); else set.delete(c);
      sync();
      return next;
    },
    contains(c) { return set.has(c); },
    _replace(str) {
      set.clear();
      for (const tok of String(str || '').split(/\s+/)) if (tok) set.add(tok);
      sync();
    },
  };
}

function makeNode(tag, id = '') {
  const listeners = new Map();
  const el = {
    tagName: String(tag || 'DIV').toUpperCase(),
    _id: '',
    _className: '',
    textContent: '',
    value: '',
    hidden: false,
    disabled: false,
    width: 240,
    height: 160,
    children: [],
    parentElement: null,
    parentNode: null,
    dataset: {},
    attributes: {},
    isConnected: true,
    get id() { return this._id; },
    set id(val) {
      if (this._id && idRegistry.get(this._id) === this) idRegistry.delete(this._id);
      this._id = String(val || '');
      if (this._id) idRegistry.set(this._id, this);
    },
    get className() { return this._className; },
    set className(val) { this.classList._replace(val); },
    get childElementCount() { return this.children.length; },
    get firstChild() { return this.children[0] || null; },
    setAttribute(k, v) { this.attributes[k] = String(v); },
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attributes, k) ? this.attributes[k] : null; },
    removeAttribute(k) { delete this.attributes[k]; },
    addEventListener(type, fn) {
      const arr = listeners.get(type) || [];
      arr.push(fn);
      listeners.set(type, arr);
    },
    removeEventListener() {},
    dispatchEvent(ev) {
      const event = ev || { type: '' };
      if (!event.preventDefault) event.preventDefault = () => {};
      for (const fn of (listeners.get(event.type) || [])) fn(event);
    },
    click() { this.dispatchEvent({ type: 'click', preventDefault() {} }); },
    focus() {},
    closest() { return null; },
    getBoundingClientRect() { return { left: 0, top: 0, width: this.width || 240, height: this.height || 160 }; },
    getContext() { return null; },
    querySelector(sel) {
      if (sel === 'span') return this.children.find(c => c.tagName === 'SPAN') || null;
      return null;
    },
    querySelectorAll() { return []; },
    append(...items) {
      for (const item of items) {
        if (!item) continue;
        item.parentNode = this;
        item.parentElement = this;
        this.children.push(item);
      }
    },
    insertBefore(item) { this.append(item); return item; },
    replaceChildren(...items) {
      this.children = [];
      this.append(...items);
    },
    replaceWith(next) {
      if (next && this.parentNode) {
        const idx = this.parentNode.children.indexOf(this);
        if (idx >= 0) this.parentNode.children[idx] = next;
        next.parentNode = this.parentNode;
        next.parentElement = this.parentNode;
      }
    },
  };
  el.classList = makeClassList(el);
  if (id) el.id = id;
  return el;
}

class FakeOption {
  constructor(text, value) {
    this.tagName = 'OPTION';
    this.textContent = text;
    this.value = value;
  }
}

const layoutEl = makeNode('div');
layoutEl.className = 'layout';
const stageHost = makeNode('aside', 'sanctuary-stage');
const sidebarRing = makeNode('button', 'sidebar-star-ring');
const sidebarForm = makeNode('span', 'sidebar-star-ring-form');
const sidebarStatus = makeNode('span', 'sidebar-star-ring-status');
const heroRing = makeNode('div', 'hero-star-ring');
const heroStatus = makeNode('span', 'hero-star-ring-status');

const doc = {
  readyState: 'complete',
  hidden: false,
  documentElement: makeNode('html'),
  createElement: tag => makeNode(tag),
  createElementNS: (_ns, tag) => makeNode(tag),
  getElementById: id => idRegistry.get(id) || null,
  querySelector: sel => (sel === '.layout' ? layoutEl : null),
  querySelectorAll: () => [],
  addEventListener() {},
};

const ctx = {
  window: null,
  document: doc,
  URL,
  Option: FakeOption,
  Event: class FakeEvent { constructor(type) { this.type = type; } preventDefault() {} },
  performance: { now: () => 1000 },
  localStorage: { getItem: () => null, setItem() {} },
  matchMedia: () => ({ matches: true }),
  requestAnimationFrame: () => 0,
  cancelAnimationFrame() {},
  setTimeout: () => 0,
  clearTimeout() {},
  addEventListener() {},
  console, Object, Array, String, Number, Boolean, Math, Set, Map, Promise,
};
ctx.window = ctx;
ctx.globalThis = ctx;
ctx.location = { href: 'http://127.0.0.1:8080/' };
vm.createContext(ctx);
for (const extra of ['star-ring-canvas.js', 'sanctuary-commander.js']) {
  const fp = path.join(process.argv[1], extra);
  if (fs.existsSync(fp)) vm.runInContext(fs.readFileSync(fp, 'utf8'), ctx);
}
vm.runInContext(fs.readFileSync(path.join(process.argv[1], 'saber-stage.js'), 'utf8'), ctx);

const nodes = [
  { node_id: 'win-hub', display_name: 'Windows 本机', role: 'hub', status: 'online', trust_tier: 'owner_self', local_agent_count: 2 },
  { node_id: 'demo-linux', display_name: 'Linux 示例主机', role: 'peer', status: 'online', trust_tier: 'owner_self', active_transport: 'lan_direct', local_agent_count: 5 },
  { node_id: 'partner-box', display_name: '伙伴协作机', role: 'peer', status: 'online', trust_tier: 'external_peer', active_transport: 'e2ee_relay', local_agent_count: 1 },
];

// 1. ADK online
ctx.avalonSanctuary.updateCommanderState(
  { running: true, runtime_mode: 'google-adk', framework: 'google-adk', mode: 'llm' },
  [],
  { enabled: true, nodes, localNodeId: 'win-hub' },
);
const adkSnap = {
  label: idRegistry.get('saber-cmd-runtime-label').textContent,
  state: idRegistry.get('saber-cmd-runtime').dataset.state,
  rtMode: idRegistry.get('saber-cmd-runtime').dataset.runtimeMode,
};

// 2. native-lite online
ctx.avalonSanctuary.updateCommanderState(
  { running: true, runtime_mode: 'native-lite', framework: 'native-lite', mode: 'native-lite' },
  [],
  { enabled: true, nodes, localNodeId: 'win-hub' },
);
const nativeSnap = {
  label: idRegistry.get('saber-cmd-runtime-label').textContent,
  state: idRegistry.get('saber-cmd-runtime').dataset.state,
  rtMode: idRegistry.get('saber-cmd-runtime').dataset.runtimeMode,
};

// 3. Offline local + online owner_self remote -> one-click switch
ctx.avalonSanctuary.updateCommanderState(
  { running: false, runtime_mode: 'offline', mode: 'offline' },
  [],
  { enabled: true, nodes, localNodeId: 'win-hub' },
);
const handoffBefore = {
  runtimeLabel: idRegistry.get('saber-cmd-runtime-label').textContent,
  handoffHidden: idRegistry.get('saber-remote-handoff').hidden,
  handoffTone: idRegistry.get('saber-remote-handoff').dataset.tone,
  switchTarget: idRegistry.get('saber-switch-remote-btn')?.dataset?.targetNodeId || '',
  sidebarMix: sidebarRing.dataset.trustMix,
  sidebarStatus: sidebarStatus.textContent,
  chipTrusts: idRegistry.get('saber-federated-nodes-ring').children.map(c => c.dataset.trustTier),
};

idRegistry.get('saber-switch-remote-btn').click();
const handoffAfter = {
  selectedNode: idRegistry.get('saber-cmd-target-node').value,
  handoffHidden: idRegistry.get('saber-remote-handoff').hidden,
  sendDisabled: idRegistry.get('saber-cmd-send').disabled,
  sendText: idRegistry.get('saber-cmd-send').querySelector('span').textContent,
};

// 4. Select external_peer -> policy banner + submit policy_denied rejection
const selectEl = idRegistry.get('saber-cmd-target-node');
selectEl.value = 'partner-box';
selectEl.dispatchEvent({ type: 'change' });
const policyBannerTone = idRegistry.get('saber-remote-handoff').dataset.tone;

ctx.avalonSaberCommand = {
  async submit() {
    const err = new Error('权限策略已拦截：对端节点「partner-box」为外部受控节点（external_peer）');
    err.policyDenied = true;
    err.targetNodeId = 'partner-box';
    throw err;
  },
};
idRegistry.get('saber-cmd-input').value = '请执行跨机巡检';
idRegistry.get('saber-cmd-form').dispatchEvent({ type: 'submit', preventDefault() {} });
Promise.resolve().then(() => Promise.resolve()).then(() => {
  console.log(JSON.stringify({
    adkSnap,
    nativeSnap,
    handoffBefore,
    handoffAfter,
    policyBannerTone,
    policyReplyTone: idRegistry.get('saber-cmd-reply').dataset.tone,
    policyFeedbackTone: idRegistry.get('saber-cmd-feedback').dataset.tone,
    policyFeedbackText: idRegistry.get('saber-cmd-feedback').textContent,
  }));
});
"""
            proc = subprocess.run(
                ["node", "-e", vm_script, str(WEB_DIR)],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            out = json.loads(proc.stdout)
            self.assertEqual(out["adkSnap"]["label"], "ADK 引擎在线")
            self.assertEqual(out["adkSnap"]["state"], "online")
            self.assertEqual(out["adkSnap"]["rtMode"], "google-adk")
            self.assertEqual(out["nativeSnap"]["label"], "原生内核在线")
            self.assertEqual(out["nativeSnap"]["state"], "native-lite")
            self.assertEqual(out["nativeSnap"]["rtMode"], "native-lite")
            self.assertEqual(out["handoffBefore"]["runtimeLabel"], "Sidecar 待机")
            self.assertFalse(out["handoffBefore"]["handoffHidden"])
            self.assertEqual(out["handoffBefore"]["handoffTone"], "handoff")
            self.assertEqual(out["handoffBefore"]["switchTarget"], "demo-linux")
            self.assertEqual(out["handoffBefore"]["sidebarMix"], "mixed")
            self.assertIn("1 自有 / 1 外部", out["handoffBefore"]["sidebarStatus"])
            self.assertEqual(out["handoffBefore"]["chipTrusts"], ["owner_self", "owner_self", "external_peer"])
            self.assertEqual(out["handoffAfter"]["selectedNode"], "demo-linux")
            self.assertTrue(out["handoffAfter"]["handoffHidden"])
            self.assertFalse(out["handoffAfter"]["sendDisabled"])
            self.assertEqual(out["handoffAfter"]["sendText"], "跨机下达")
            self.assertEqual(out["policyBannerTone"], "policy")
            self.assertEqual(out["policyReplyTone"], "policy")
            self.assertEqual(out["policyFeedbackTone"], "warn")
            self.assertIn("external_peer", out["policyFeedbackText"])

    def test_owner_snapshot_export_with_root_theme(self) -> None:
        try:
            from desk.owner_snapshot import export as export_owner_snapshot
        except Exception as exc:
            if "ZoneInfoNotFoundError" in type(exc).__name__ or "No time zone found" in str(exc):
                self.skipTest(f"Host timezone database unavailable: {exc}")
            raise
        with tempfile.TemporaryDirectory(dir=TEMP_DIR_BASE) as tmp_dir:
            state = init(Path(tmp_dir) / "relay", seed_demo=True)
            identities = json.loads((state / "identities.json").read_text(encoding="utf-8"))
            Store(state / "central.sqlite", identities)
            out_html = Path(tmp_dir) / "snapshot.html"
            counts = export_owner_snapshot(state, out_html)
            self.assertIsInstance(counts, dict)
            self.assertTrue(out_html.is_file())
            html_text = out_html.read_text(encoding="utf-8")
            self.assertIn(":root", html_text)
            self.assertIn("color: var(--ink);", html_text)

    def test_markdown_prototype_and_nested_link_safety(self) -> None:
        if not shutil.which("node"):
            self.skipTest("Node unavailable")
        node_script = r"""
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

function makeNode(tag) {
  const el = {
    tagName: String(tag || '').toUpperCase(),
    nodeType: 1,
    className: '',
    textContent: '',
    children: [],
    dataset: {},
    attributes: {},
    setAttribute(k, v) { this.attributes[k] = String(v); },
    addEventListener() {},
    append(...items) {
      for (const item of items) {
        if (item === null || item === undefined) continue;
        if (typeof item === 'string') {
          this.children.push({ nodeType: 3, textContent: item, children: [] });
        } else {
          this.children.push(item);
        }
      }
    },
    replaceChildren(...items) {
      this.children = [];
      this.append(...items);
    },
  };
  return el;
}

function walk(node, fn) {
  fn(node);
  for (const ch of (node.children || [])) walk(ch, fn);
}

function getText(node) {
  if (!node) return '';
  if (node.nodeType === 3) return String(node.textContent || '');
  if (node.children && node.children.length) return node.children.map(getText).join('');
  return String(node.textContent || '');
}

const doc = {
  readyState: 'complete',
  createElement: tag => makeNode(tag),
  createTextNode: text => ({ nodeType: 3, textContent: String(text ?? ''), children: [] }),
  getElementsByTagName: () => [],
  querySelectorAll: () => [],
  addEventListener() {},
};

const ctx = {
  window: null,
  document: doc,
  URL,
  navigator: {},
  requestAnimationFrame: () => 0,
  setTimeout,
  clearTimeout,
  console,
  Object,
  Array,
  String,
  Number,
  Boolean,
  RegExp,
  Map,
  Set,
};
ctx.window = ctx;
ctx.globalThis = ctx;
vm.createContext(ctx);

const webDir = process.argv[1];
for (const rel of [
  'vendor/marked.umd.js',
  'vendor/prism-core.js',
  'vendor/prism-clike.min.js',
  'vendor/prism-javascript.min.js',
  'vendor/prism-python.min.js',
  'vendor/prism-bash.min.js',
  'vendor/prism-json.min.js',
  'vendor/prism-diff.min.js',
  'markdown.js',
]) {
  vm.runInContext(fs.readFileSync(path.join(webDir, rel), 'utf8'), ctx, { filename: rel });
}

const host = makeNode('div');
const payload = [
  '```constructor\nvar x = 1;\n```',
  '```__proto__\nvar y = 2;\n```',
  '```extend\nvar z = 3;\n```',
  'Plain autolink https://example.com/path(1).',
  'Titled [https://example.com](https://example.com)',
  'Formatted [**https://a.com** ~~https://b.com~~](https://c.example)',
  'Image [![img](https://img.example/a.png)](https://target.example)',
  'Blocked [xss](javascript:alert(1))',
].join('\n\n');

ctx.AvalonMarkdown.render(payload, host);

const langs = [];
let nestedLinks = 0;
let totalLinks = 0;
let strongCount = 0;
let delCount = 0;

function scanLinks(node, insideA) {
  const isA = node.tagName === 'A';
  if (isA) {
    totalLinks += 1;
    if (insideA) nestedLinks += 1;
  }
  if (node.tagName === 'STRONG') strongCount += 1;
  if (node.tagName === 'DEL') delCount += 1;
  if (String(node.className || '').split(/\s+/).includes('md-code-lang')) {
    langs.push(getText(node));
  }
  for (const ch of (node.children || [])) {
    scanLinks(ch, insideA || isA);
  }
}
scanLinks(host, false);

console.log(JSON.stringify({ langs, nestedLinks, totalLinks, strongCount, delCount }));
"""
        proc = subprocess.run(
            ["node", "-e", node_script, str(WEB_DIR)],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        res = json.loads(proc.stdout)
        self.assertEqual(res["langs"], ["constructor", "__proto__", "extend"])
        self.assertEqual(res["nestedLinks"], 0)
        self.assertEqual(res["totalLinks"], 4)
        self.assertGreaterEqual(res["strongCount"], 1)
        self.assertGreaterEqual(res["delCount"], 1)

    def test_strict_csp_and_js_syntax_across_web(self) -> None:
        for path in sorted(WEB_DIR.rglob("*")):
            if not path.is_file():
                continue
            if path.suffix.lower() == ".js":
                chk = subprocess.run(["node", "--check", str(path)], capture_output=True, text=True, check=False)
                self.assertEqual(chk.returncode, 0, f"node --check failed on {path.name}: {chk.stderr}")
            if path.suffix.lower() in {".html", ".js", ".css", ".svg"}:
                raw = path.read_text(encoding="utf-8")
                scanned = _strip_comments_for_scan(raw, path.suffix.lower())
                self.assertIsNone(CSP_HAZARD_RE.search(scanned), f"CSP hazard in {path.relative_to(REPO_ROOT)}")
                self.assertIsNone(EXTERNAL_CDN_RE.search(scanned), f"External CDN URL in {path.relative_to(REPO_ROOT)}")
                if path.suffix.lower() in {".html", ".svg"}:
                    self.assertIsNone(
                        HTML_INLINE_EVENT_RE.search(scanned),
                        f"Inline on* event handler in {path.relative_to(REPO_ROOT)}",
                    )
        prism_core = (WEB_DIR / "vendor" / "prism-core.js").read_text(encoding="utf-8")
        self.assertIn("manual:!0", prism_core)

    def test_static_allowlist_serves_all_vendor_assets(self) -> None:
        vendor_files = [p.name for p in sorted((WEB_DIR / "vendor").iterdir()) if p.is_file()]
        self.assertGreaterEqual(len(vendor_files), 14)
        self.assertNotIn("/team.js", STATIC)
        self.assertIn("/composer-mascot.js", STATIC)
        for name in vendor_files:
            self.assertIn(f"/vendor/{name}", STATIC)

        with ExitStack() as stack:
            tmp_dir = stack.enter_context(tempfile.TemporaryDirectory(dir=TEMP_DIR_BASE))
            state = init(Path(tmp_dir) / "relay", seed_demo=True)
            relay = stack.enter_context(Relay(("127.0.0.1", 0), state))
            thread = threading.Thread(target=relay.serve_forever, daemon=True)
            thread.start()
            stack.callback(thread.join)
            stack.callback(relay.shutdown)

            conn = http.client.HTTPConnection("127.0.0.1", relay.server_port, timeout=5)
            stack.callback(conn.close)

            targets = ["/", "/style.css", "/markdown.js", "/composer-mascot.js", "/app.js"] + [
                f"/vendor/{name}" for name in vendor_files
            ]
            for route in targets:
                conn.request("GET", route)
                res = conn.getresponse()
                body = res.read()
                self.assertEqual(res.status, 200, f"GET {route} failed with {res.status}")
                self.assertGreater(len(body), 0, f"GET {route} returned empty body")
                csp = res.getheader("Content-Security-Policy") or ""
                self.assertIn("default-src 'self'", csp, f"Missing strict CSP on {route}")
                self.assertEqual(res.getheader("X-Content-Type-Options"), "nosniff")
                self.assertEqual(res.getheader("Referrer-Policy"), "no-referrer")

    def test_live_cdp_desktop_and_mobile_dark_light_r1_to_r4(self) -> None:
        chrome_bin = os.environ.get("RELAY_CHROME") or shutil.which("google-chrome") or "/usr/bin/google-chrome"
        if not Path(chrome_bin).exists() or not shutil.which("node") or not CDP_PROBE.is_file():
            self.skipTest("Headless Chrome / Node CDP environment unavailable")

        with ExitStack() as stack:
            tmp_dir = stack.enter_context(tempfile.TemporaryDirectory(dir=TEMP_DIR_BASE))
            state = init(Path(tmp_dir) / "relay", seed_demo=True)
            relay = stack.enter_context(Relay(("127.0.0.1", 0), state))
            thread = threading.Thread(target=relay.serve_forever, daemon=True)
            thread.start()
            stack.callback(thread.join)
            stack.callback(relay.shutdown)

            tok_file = state / "tokens" / "owner"
            tok = tok_file.read_text(encoding="utf-8").strip()
            base_url = f"http://127.0.0.1:{relay.server_port}"

            def api_post(path: str, payload: dict) -> dict:
                conn = http.client.HTTPConnection("127.0.0.1", relay.server_port, timeout=5)
                try:
                    conn.request(
                        "POST",
                        path,
                        body=json.dumps(payload).encode("utf-8"),
                        headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
                    )
                    res = conn.getresponse()
                    raw = res.read().decode("utf-8")
                    self.assertEqual(res.status, 200, f"POST {path} -> {res.status}: {raw}")
                    return json.loads(raw)
                finally:
                    conn.close()

            # Seed 7 custom members (verifying >5 sanctuary ceiling lift)
            for idx in range(1, 8):
                api_post(
                    "/api/members",
                    {
                        "id": f"ui-seat-{idx}",
                        "display_name": f"自定义席位 {idx}",
                        "role_title": f"协同工程师 {idx}",
                        "persona_prompt": "参与结构化协作",
                        "visual_preset": ("knight", "scholar", "traveler", "explorer", "poet")[idx % 5],
                        "execution_mode": "local_cli",
                        "adapter": "codex",
                        "scopes": ["demo"],
                    },
                )

            # Seed thread with rich GFM markdown + XSS vector + Prism code
            th = api_post("/api/threads", {"scope": "demo", "title": "R1-R4 综合界面测试", "key": "r1r4-thread-1"})
            api_post(
                f"/api/threads/{th['id']}/messages",
                {
                    "key": "r1r4-msg-1",
                    "text": (
                        "| 指标 | 结果 |\n| --- | --- |\n| GFM | **通过** |\n\n"
                        "- [x] 纯 DOM\n~~legacy~~\n\n"
                        "[bad](javascript:alert(1)) <script>alert(2)</script>\n\n"
                        "```python\ndef check_ui(ok: bool) -> int:\n    return 0 if ok else 1\n```"
                    ),
                },
            )

            for viewport, scheme in [("1440x900", "dark"), ("1440x900", "light"), ("390x844", "dark"), ("390x844", "light")]:
                proc = subprocess.run(
                    [
                        "node",
                        str(CDP_PROBE),
                        "--url",
                        base_url,
                        "--token-file",
                        str(tok_file),
                        "--mode",
                        "full",
                        "--viewport",
                        viewport,
                        "--scheme",
                        scheme,
                        "--min-sanctuary-members",
                        "7",
                        "--check-markdown",
                        "--require-rich-markdown",
                    ],
                    cwd=REPO_ROOT,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(proc.returncode, 0, f"CDP {viewport}/{scheme} failed:\n{proc.stdout}\n{proc.stderr}")
                report = json.loads(proc.stdout)
                self.assertTrue(report["ok"], report)
                self.assertEqual(report["contrastFailures"], [])
                self.assertEqual(report["overflows"], [])
                self.assertEqual(report["missingViews"], [])
                self.assertEqual(report["missingDialogs"], [])
                self.assertEqual(report["gatewayCatalog"], {"custom": True, "filtered": True, "requests": 0})
                self.assertEqual(report["catalogGatewayReads"], 0)
                self.assertGreaterEqual(report["sanctuary"]["memberCards"], 7)
                self.assertEqual(report["markdownCheck"]["alerts"], 0)
                self.assertEqual(report["markdownCheck"]["jsLinks"], 0)
                self.assertGreaterEqual(report["markdownCheck"]["tables"], 1)
                self.assertGreaterEqual(report["markdownCheck"]["codeTokens"], 1)

    def test_live_cdp_markdown_team_and_member_regressions(self) -> None:
        chrome_bin = os.environ.get("RELAY_CHROME") or shutil.which("google-chrome") or "/usr/bin/google-chrome"
        if not Path(chrome_bin).exists() or not shutil.which("node"):
            self.skipTest("Headless Chrome / Node CDP environment unavailable")

        with ExitStack() as stack:
            tmp_dir = stack.enter_context(tempfile.TemporaryDirectory(dir=TEMP_DIR_BASE))
            state = init(Path(tmp_dir) / "relay", seed_demo=True)
            relay = stack.enter_context(Relay(("127.0.0.1", 0), state))
            thread = threading.Thread(target=relay.serve_forever, daemon=True)
            thread.start()
            stack.callback(thread.join)
            stack.callback(relay.shutdown)

            tok_file = state / "tokens" / "owner"
            tok = tok_file.read_text(encoding="utf-8").strip()
            base_url = f"http://127.0.0.1:{relay.server_port}"

            def api_post(path: str, payload: dict) -> dict:
                conn = http.client.HTTPConnection("127.0.0.1", relay.server_port, timeout=5)
                try:
                    conn.request(
                        "POST",
                        path,
                        body=json.dumps(payload).encode("utf-8"),
                        headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
                    )
                    res = conn.getresponse()
                    raw = res.read().decode("utf-8")
                    self.assertEqual(res.status, 200, f"POST {path} -> {res.status}: {raw}")
                    return json.loads(raw)
                finally:
                    conn.close()

            api_post(
                "/api/members",
                {
                    "id": "ui-seat-1",
                    "display_name": "协同席位 1",
                    "role_title": "协同工程师",
                    "persona_prompt": "参与结构化协作",
                    "visual_preset": "knight",
                    "execution_mode": "local_cli",
                    "adapter": "codex",
                    "scopes": ["demo"],
                },
            )
            api_post(
                "/api/members",
                {
                    "id": "arch.dot",
                    "display_name": "点号架构师",
                    "role_title": "架构师",
                    "persona_prompt": "验证含点号成员标识",
                    "visual_preset": "scholar",
                    "execution_mode": "local_cli",
                    "adapter": "codex",
                    "scopes": ["demo"],
                },
            )
            api_post(
                "/api/members",
                {
                    "id": "qa_reviewer",
                    "display_name": "QA 守望者",
                    "role_title": "质检官",
                    "persona_prompt": "验证编辑后立即归档",
                    "visual_preset": "explorer",
                    "execution_mode": "local_cli",
                    "adapter": "codex",
                    "scopes": ["demo"],
                },
            )

            cdp_runner = r"""
import { spawn } from 'node:child_process';
import { mkdtemp, readFile, rm } from 'node:fs/promises';
import path from 'node:path';
import { setTimeout as delay } from 'node:timers/promises';

const [url, tokenFile, chromeBin, shmBase] = process.argv.slice(2);
const token = (await readFile(tokenFile, 'utf8')).trim();
const temp = await mkdtemp(path.join(shmBase, 'r1r4-cdp-'));

const chrome = spawn(
  chromeBin,
  [
    '--headless=new',
    '--remote-debugging-pipe',
    '--disable-sync',
    '--no-first-run',
    '--disable-background-networking',
    '--disable-dev-shm-usage',
    '--no-sandbox',
    '--user-data-dir=' + path.join(temp, 'profile'),
    'about:blank',
  ],
  { stdio: ['ignore', 'ignore', 'ignore', 'pipe', 'pipe'], env: { ...process.env, TMPDIR: temp } },
);

const pending = new Map();
const events = new Map();
let nextId = 1;
let buf = '';
chrome.stdio[4].setEncoding('utf8');
chrome.stdio[4].on('data', chunk => {
  buf += chunk;
  for (let i; (i = buf.indexOf('\0')) >= 0;) {
    const raw = buf.slice(0, i);
    buf = buf.slice(i + 1);
    if (!raw) continue;
    const msg = JSON.parse(raw);
    if (msg.id && pending.has(msg.id)) {
      const { resolve, reject } = pending.get(msg.id);
      pending.delete(msg.id);
      if (msg.error) reject(new Error(msg.error.message || JSON.stringify(msg.error)));
      else resolve(msg.result);
    } else if (msg.method && events.has(msg.method)) {
      for (const fn of events.get(msg.method)) fn(msg.params || {});
    }
  }
});

const send = (method, params = {}, sessionId = undefined) => new Promise((resolve, reject) => {
  const id = nextId++;
  pending.set(id, { resolve, reject });
  const payload = sessionId ? { id, method, params, sessionId } : { id, method, params };
  chrome.stdio[3].write(JSON.stringify(payload) + '\0');
});

try {
  const targets = await send('Target.getTargets');
  const page = targets.targetInfos.find(t => t.type === 'page') || (await send('Target.createTarget', { url: 'about:blank' }));
  const { sessionId } = await send('Target.attachToTarget', { targetId: page.targetId, flatten: true });
  await send('Page.enable', {}, sessionId);
  await send('Runtime.enable', {}, sessionId);
  await send('Emulation.setDeviceMetricsOverride', { width: 1440, height: 900, deviceScaleFactor: 1, mobile: false }, sessionId);

  const evalJs = async expr => {
    const r = await send('Runtime.evaluate', { expression: expr, awaitPromise: true, returnByValue: true }, sessionId);
    if (r.exceptionDetails) throw new Error(JSON.stringify(r.exceptionDetails));
    return r.result?.value;
  };
  const waitFor = async (expr, timeoutMs = 8000) => {
    const start = Date.now();
    while (Date.now() - start < timeoutMs) {
      if (await evalJs(expr)) return true;
      await delay(50);
    }
    throw new Error('Timeout waiting for: ' + expr);
  };

  await send('Page.navigate', { url }, sessionId);
  await waitFor("document.readyState === 'complete' && Boolean(document.getElementById('token') && document.getElementById('signin'))");
  await evalJs(`(() => {
    const inp = document.getElementById('token');
    inp.value = ${JSON.stringify(token)};
    document.getElementById('signin').requestSubmit();
    return true;
  })()`);
  await waitFor("Boolean(document.getElementById('workspace') && !document.getElementById('workspace').hidden)");
  await waitFor("Boolean(window.avalonSanctuary && window.avalonPet)");

  // 1. Markdown DOM check in live Chrome
  const mdRes = await evalJs(`(() => {
    const host = document.createElement('div');
    const txt = [
      '\`\`\`constructor\\nvar x=1;\\n\`\`\`',
      '\`\`\`extend\\nvar y=2;\\n\`\`\`',
      '\`\`\`__proto__\\nvar z=3;\\n\`\`\`',
      'https://example.com/path(1).',
      '[https://example.com](https://example.com)',
      '[**https://a.com** ~~https://b.com~~](https://c.example)',
      '[![img](https://img.example/a.png)](https://target.example)',
    ].join('\\n\\n');
    window.AvalonMarkdown.render(txt, host);
    return {
      nestedLinks: host.querySelectorAll('a a').length,
      links: host.querySelectorAll('a').length,
      langs: [...host.querySelectorAll('.md-code-lang')].map(el => el.textContent),
    };
  })()`);

  // 2. Grants view: edit qa_reviewer and immediately click 归档 without waiting for /personas
  await evalJs("document.getElementById('grants-nav')?.click()");
  await waitFor("[...document.querySelectorAll('#custom-members-list .member-row')].some(r => r.textContent.includes('qa_reviewer'))");
  await evalJs(`(() => {
    const row = [...document.querySelectorAll('#custom-members-list .member-row')].find(r => r.textContent.includes('qa_reviewer'));
    const editBtn = [...row.querySelectorAll('button')].find(b => b.textContent.trim() === '编辑');
    editBtn.click();
    return true;
  })()`);
  await waitFor("document.getElementById('member-editor-dialog')?.open === true");
  await evalJs(`(() => {
    document.getElementById('member-display-name').value = 'QA 守望者_已编辑';
    document.getElementById('member-editor-form').requestSubmit();
    return true;
  })()`);
  await waitFor("[...document.querySelectorAll('#custom-members-list .member-row')].some(r => r.textContent.includes('QA 守望者_已编辑'))");
  await evalJs(`(() => {
    const row = [...document.querySelectorAll('#custom-members-list .member-row')].find(r => r.textContent.includes('qa_reviewer'));
    const archBtn = [...row.querySelectorAll('button')].find(b => b.textContent.trim() === '归档');
    archBtn.click();
    return true;
  })()`);
  await waitFor("![...document.querySelectorAll('#custom-members-list .member-row')].some(r => r.textContent.includes('qa_reviewer'))");

  // 4. arch.dot stage/pet sync + reload persistence
  await waitFor("Boolean(document.querySelector('.sanctuary-form-pill[data-form=\"arch.dot\"]'))");
  await evalJs("document.querySelector('.sanctuary-form-pill[data-form=\"arch.dot\"]').click()");
  const beforeReload = await evalJs(`(() => ({
    stage: window.avalonSanctuary.getForm(),
    pet: window.avalonPet.getForm(),
    title: document.getElementById('sanctuary-form-title')?.textContent || '',
  }))()`);

  await send('Page.reload', {}, sessionId);
  await waitFor("Boolean(!document.getElementById('login')?.offsetParent && window.avalonSanctuary && window.avalonPet)");
  await waitFor("(document.getElementById('sanctuary-form-title')?.textContent || '').includes('点号架构师')");
  const afterReload = await evalJs(`(() => ({
    stage: window.avalonSanctuary.getForm(),
    pet: window.avalonPet.getForm(),
    title: document.getElementById('sanctuary-form-title')?.textContent || '',
  }))()`);

  console.log(JSON.stringify({
    mdRes,
    archivedImmediately: true,
    beforeReload,
    afterReload,
  }));
} finally {
  if (chrome.exitCode === null) {
    await new Promise(res => {
      chrome.once('exit', res);
      chrome.kill('SIGKILL');
      setTimeout(res, 1500);
    });
  }
  await rm(temp, { recursive: true, force: true, maxRetries: 5, retryDelay: 60 });
}
"""
            proc = subprocess.run(
                ["node", "--input-type=module", "-", base_url, str(tok_file), chrome_bin, TEMP_DIR_BASE or tmp_dir],
                input=cdp_runner,
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                check=False,
                timeout=60,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            out = json.loads(proc.stdout)
            self.assertEqual(out["mdRes"]["nestedLinks"], 0)
            self.assertEqual(out["mdRes"]["links"], 4)
            self.assertEqual(out["mdRes"]["langs"], ["constructor", "extend", "__proto__"])
            self.assertTrue(out["archivedImmediately"])
            self.assertEqual(out["beforeReload"]["stage"], "arch.dot")
            self.assertEqual(out["beforeReload"]["pet"], "arch.dot")
            self.assertEqual(out["afterReload"]["stage"], "arch.dot")
            self.assertEqual(out["afterReload"]["pet"], "arch.dot")
            self.assertIn("点号架构师", out["afterReload"]["title"])

    def test_v35_wave_a_fe_p0_01_asset_cache_busting_and_onerror_fallback(self) -> None:
        if not shutil.which("node"):
            self.skipTest("Node unavailable")
        manifest_path = REPO_ROOT / "assets" / "brand" / "avalon" / "asset-manifest.json"
        self.assertTrue(manifest_path.is_file(), "asset-manifest.json missing")
        vm_script = r"""
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const webDir = process.argv[1];
const manifestRaw = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
for (const sec of ['mascot_assets', 'character_assets', 'scene_assets', 'typography_assets']) {
  for (const item of (manifestRaw[sec] || [])) item.available = true;
}

let currentManifest = JSON.parse(JSON.stringify(manifestRaw));
const loadedSrcs = [];

function makeNode(tag) {
  const listeners = new Map();
  const el = {
    tagName: String(tag || 'DIV').toUpperCase(),
    className: '',
    textContent: '',
    hidden: false,
    width: 180,
    height: 180,
    children: [],
    dataset: {},
    attributes: {},
    firstChild: null,
    isConnected: true,
    setAttribute(k, v) { this.attributes[k] = String(v); },
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attributes, k) ? this.attributes[k] : null; },
    removeAttribute(k) { delete this.attributes[k]; },
    addEventListener(t, fn) {
      const a = listeners.get(t) || [];
      a.push(fn);
      listeners.set(t, a);
    },
    dispatchEvent(ev) {
      for (const fn of (listeners.get(ev.type) || [])) fn(ev);
    },
    closest() { return null; },
    contains(t) { return t === this || this.children.some(c => c.contains?.(t)); },
    getBoundingClientRect() { return { left: 100, top: 200, width: 112, height: 84 }; },
    getContext() {
      return {
        save() {}, restore() {}, setTransform() {}, clearRect() {}, scale() {},
        translate() {}, rotate() {}, setLineDash() {},
        beginPath() {}, arc() {}, ellipse() {}, moveTo() {}, lineTo() {}, closePath() {},
        clip() {}, fillRect() {}, drawImage() {}, fill() {}, stroke() {},
        createRadialGradient() { return { addColorStop() {} }; },
        createLinearGradient() { return { addColorStop() {} }; },
      };
    },
    animate() { return {}; },
    insertBefore(n, ref) {
      const idx = ref ? this.children.indexOf(ref) : -1;
      if (idx >= 0) this.children.splice(idx, 0, n);
      else this.children.unshift(n);
      this.firstChild = this.children[0] || null;
      return n;
    },
    append(...items) {
      for (const it of items) if (it) this.children.push(it);
      this.firstChild = this.children[0] || null;
    },
    replaceChildren(...items) { this.children = []; this.append(...items); },
  };
  return el;
}

function findByClass(root, cls) {
  if (String(root.className || '').split(/\s+/).includes(cls)) return root;
  for (const ch of root.children || []) {
    const hit = findByClass(ch, cls);
    if (hit) return hit;
  }
  return null;
}

class FakeImage {
  constructor() { this._src = ''; this.naturalWidth = 0; }
  set src(val) {
    this._src = val;
    loadedSrcs.push(val);
    this.naturalWidth = 512;
    this.naturalHeight = 384;
    if (typeof this.onload === 'function') this.onload();
  }
  get src() { return this._src; }
}

const composeHost = makeNode('section');
composeHost.append(makeNode('form'));
const heroShell = makeNode('div');
heroShell.append(makeNode('form'));
const doc = {
  readyState: 'complete',
  hidden: false,
  documentElement: makeNode('html'),
  createElement: tag => makeNode(tag),
  createElementNS: (_ns, tag) => makeNode(tag),
  getElementById: id => ({
    body: makeNode('textarea'),
    'hero-prompt-shell': heroShell,
    'hero-topic-input': makeNode('input'),
  }[id] || null),
  querySelector: sel => (sel === '#thread-view .compose' ? composeHost : null),
  addEventListener() {},
};

const ctx = {
  window: null,
  document: doc,
  URL,
  Element: Object,
  Image: FakeImage,
  fetch: async () => ({ ok: true, json: async () => currentManifest }),
  localStorage: { getItem: () => 'knight', setItem() {} },
  matchMedia: () => ({ matches: true }),
  performance: { now: () => 1000 },
  requestAnimationFrame: () => 0,
  cancelAnimationFrame() {},
  setTimeout: () => 0,
  clearTimeout() {},
  addEventListener() {},
  console, Object, Array, String, Number, Boolean, Math, Set, Map, Promise, RegExp,
};
ctx.window = ctx;
ctx.globalThis = ctx;
ctx.location = { href: 'http://127.0.0.1:8080/' };
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(path.join(webDir, 'live2d-bridge.js'), 'utf8'), ctx);
vm.runInContext(fs.readFileSync(path.join(webDir, 'composer-mascot.js'), 'utf8'), ctx);

async function run() {
  await ctx.AvalonAssetManifest.ready();
  await Promise.resolve();
  await Promise.resolve();

  const mascotItem = currentManifest.mascot_assets.find(m => m.web_url.endsWith('saber-mascot-knight.webp'));
  const charItem = currentManifest.character_assets[0];
  const sceneItem = currentManifest.scene_assets[0];
  const fontItem = currentManifest.typography_assets[0];

  const urls = {
    mascot: ctx.AvalonAssetUrl(mascotItem.web_url),
    mascotDedup: ctx.AvalonAssetUrl(ctx.AvalonAssetUrl(mascotItem.web_url)),
    char: ctx.AvalonAssetUrl(charItem.web_url),
    scene: ctx.AvalonAssetUrl(sceneItem.web_url),
    font: ctx.AvalonAssetUrl(fontItem.web_url),
    unknown: ctx.AvalonAssetUrl('/brand/unknown.webp'),
  };

  const backImg = findByClass(composeHost, 'cm-3d-back-img');
  const pawsImg = findByClass(composeHost, 'cm-3d-paws-img');
  const initialBackSrc = backImg.getAttribute('src');
  const initialPawsSrc = pawsImg.getAttribute('src');

  // Update knight sha256 & refresh -> must cache-bust to new ?v= hash
  mascotItem.sha256 = 'abcdef0123456789abcdef0123456789abcdef0123456789abcdef0123456789';
  await ctx.avalonComposerMascot.refreshAssets();
  const refreshedBackSrc = backImg.getAttribute('src');

  // Trigger runtime error on pawsImg -> must safely degrade to SVG renderer
  pawsImg.dispatchEvent({ type: 'error' });
  const afterErrorRenderer = ctx.avalonComposerMascot.getRendererMode();
  const afterErrorAttr = composeHost.children[0].dataset.mascotRenderer;

  // Verify LayeredRigRenderer LRU feather cache avoids thrashing across alternating keys
  const rigCanvas = makeNode('canvas');
  const rig = new ctx.AvalonAvatarPipeline.LayeredRigRenderer(rigCanvas, { formId: 'knight' });
  const r1 = rig._acquireFeatherEntry('kA', 128, 128);
  const r2 = rig._acquireFeatherEntry('kB', 128, 128);
  const r3 = rig._acquireFeatherEntry('kA', 128, 128);
  const r4 = rig._acquireFeatherEntry('kB', 128, 128);

  console.log(JSON.stringify({
    expectedMascotTag: manifestRaw.mascot_assets.find(m => m.web_url.endsWith('saber-mascot-knight.webp')).sha256.slice(0, 10),
    expectedCharTag: charItem.sha256.slice(0, 10),
    expectedSceneTag: sceneItem.sha256.slice(0, 10),
    expectedFontTag: fontItem.sha256.slice(0, 10),
    urls,
    initialBackSrc,
    initialPawsSrc,
    refreshedBackSrc,
    afterErrorRenderer,
    afterErrorAttr,
    featherFresh: [r1.fresh, r2.fresh, r3.fresh, r4.fresh],
  }));
}
run().catch(e => { console.error(e); process.exit(1); });
"""
        proc = subprocess.run(
            ["node", "-e", vm_script, str(WEB_DIR), str(manifest_path)],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        out = json.loads(proc.stdout)
        self.assertEqual(
            out["urls"]["mascot"],
            f"/brand/mascot/saber-mascot-knight.webp?v={out['expectedMascotTag']}",
        )
        self.assertEqual(out["urls"]["mascotDedup"], out["urls"]["mascot"])
        self.assertTrue(out["urls"]["char"].endswith(f"?v={out['expectedCharTag']}"))
        self.assertTrue(out["urls"]["scene"].endswith(f"?v={out['expectedSceneTag']}"))
        self.assertTrue(out["urls"]["font"].endswith(f"?v={out['expectedFontTag']}"))
        self.assertEqual(out["urls"]["unknown"], "/brand/unknown.webp")
        self.assertEqual(out["initialBackSrc"], out["urls"]["mascot"])
        self.assertIn("?v=", out["initialPawsSrc"])
        self.assertEqual(out["refreshedBackSrc"], "/brand/mascot/saber-mascot-knight.webp?v=abcdef0123")
        self.assertEqual(out["afterErrorRenderer"], "svg")
        self.assertEqual(out["afterErrorAttr"], "svg")
        self.assertEqual(out["featherFresh"], [True, True, False, False])

    def test_v35_wave_a_fe_p0_02_webgl2_recovery_star_ring_reflow_and_reduced_motion(self) -> None:
        stage_src = (WEB_DIR / "saber-stage.js").read_text(encoding="utf-8")
        self.assertNotIn("WEBGL_lose_context", stage_src)
        self.assertNotIn("loseContext(", stage_src)
        self.assertIn("webglcontextrestored", stage_src)
        if not shutil.which("node"):
            self.skipTest("Node unavailable")
        vm_script = r"""
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

let loseContextCalls = 0;
let glCreateCount = 0;
let contextCurrentlyLost = false;
let starRectReads = 0;
const starDrawCalls = [];
let reducedMatches = false;
let fakeNow = 1000;

function makeGl() {
  glCreateCount += 1;
  return {
    VERTEX_SHADER: 1, FRAGMENT_SHADER: 2, COMPILE_STATUS: 3, LINK_STATUS: 4,
    TEXTURE_2D: 5, TEXTURE_WRAP_S: 6, TEXTURE_WRAP_T: 7, CLAMP_TO_EDGE: 8,
    TEXTURE_MIN_FILTER: 9, TEXTURE_MAG_FILTER: 10, LINEAR: 11, RGBA: 12,
    UNSIGNED_BYTE: 13, UNPACK_FLIP_Y_WEBGL: 14, TEXTURE0: 15, TEXTURE1: 16,
    TEXTURE2: 17, TEXTURE3: 18, TRIANGLES: 19,
    isContextLost: () => contextCurrentlyLost,
    createShader: () => ({}),
    shaderSource() {},
    compileShader() {},
    getShaderParameter: () => true,
    deleteShader() {},
    createProgram: () => ({}),
    attachShader() {},
    linkProgram() {},
    getProgramParameter: () => true,
    deleteProgram() {},
    createVertexArray: () => ({}),
    deleteVertexArray() {},
    getUniformLocation: (_p, n) => n,
    createTexture: () => ({}),
    deleteTexture() {},
    bindTexture() {},
    texParameteri() {},
    texImage2D() {},
    pixelStorei() {},
    viewport() {},
    useProgram() {},
    bindVertexArray() {},
    activeTexture() {},
    uniform1i() {}, uniform1f() {}, uniform2f() {}, uniform3f() {},
    drawArrays() {},
    getExtension: name => name === 'WEBGL_lose_context' ? { loseContext() { loseContextCalls++; } } : null,
  };
}

function make2dCtx(logArr) {
  return {
    save() {}, restore() {}, setTransform() {}, clearRect() {}, translate() {}, rotate() {}, scale() {},
    beginPath() {}, arc(x, y, r) { if (logArr) logArr.push(Math.round(r * 100) / 100); },
    ellipse() {}, roundRect() {}, rect() {}, fillRect() {}, fillText() {},
    measureText: s => ({ width: String(s || '').length * 7 }),
    moveTo() {}, lineTo() {}, closePath() {}, stroke() {}, fill() {}, setLineDash() {},
    createRadialGradient() { return { addColorStop() {} }; },
    createLinearGradient() { return { addColorStop() {} }; },
    fillStyle: '', strokeStyle: '', lineWidth: 1, lineCap: 'butt', globalAlpha: 1, font: '', textAlign: '', textBaseline: '',
  };
}

const idMap = new Map();
function makeEl(tag, id = '') {
  const listeners = new Map();
  const el = {
    tagName: String(tag || 'DIV').toUpperCase(),
    _id: '',
    className: '',
    textContent: '',
    hidden: false,
    width: 640,
    height: 360,
    clientWidth: 1280,
    clientHeight: 720,
    naturalWidth: 1376,
    naturalHeight: 768,
    complete: true,
    isConnected: true,
    dataset: {},
    attributes: {},
    children: [],
    parentElement: null,
    parentNode: null,
    classList: {
      add() {}, remove() {}, toggle() {}, contains: () => false,
    },
    get id() { return this._id; },
    set id(v) { this._id = v; if (v) idMap.set(v, this); },
    setAttribute(k, v) { this.attributes[k] = String(v); },
    getAttribute(k) { return this.attributes[k] ?? null; },
    removeAttribute(k) { delete this.attributes[k]; },
    addEventListener(t, fn) { const a = listeners.get(t) || []; a.push(fn); listeners.set(t, a); },
    removeEventListener() {},
    dispatchEvent(ev) {
      if (!ev.preventDefault) ev.preventDefault = () => {};
      for (const fn of (listeners.get(ev.type) || [])) fn(ev);
    },
    closest: () => null,
    querySelector: () => null,
    querySelectorAll: () => [],
    getBoundingClientRect() {
      if (this._id === 'sidebar-star-ring-canvas') starRectReads += 1;
      return { left: 0, top: 0, width: 184, height: 94 };
    },
    getContext(kind) {
      if (kind === 'webgl2') return makeGl();
      if (kind === '2d') return make2dCtx(this._id === 'sidebar-star-ring-canvas' ? starDrawCalls : null);
      return null;
    },
    insertBefore(n) { n.parentElement = this; n.parentNode = this; this.children.unshift(n); return n; },
    append(...items) { for (const n of items) if (n) { n.parentElement = this; n.parentNode = this; this.children.push(n); } },
    replaceChildren(...items) { this.children = []; this.append(...items); },
    remove() {},
  };
  if (id) el.id = id;
  return el;
}

const world = makeEl('div', 'sanctuary-world');
const shaderCanvas = makeEl('canvas', 'sanctuary-shader-bg');
world.append(shaderCanvas);
const stageAside = makeEl('aside', 'sanctuary-stage');
const sidebarBtn = makeEl('button', 'sidebar-star-ring');
const sidebarCanvas = makeEl('canvas', 'sidebar-star-ring-canvas');
sidebarBtn.append(sidebarCanvas);
const doc = {
  readyState: 'complete',
  hidden: false,
  documentElement: makeEl('html'),
  createElement: tag => makeEl(tag),
  createElementNS: (_ns, tag) => makeEl(tag),
  getElementById: id => idMap.get(id) || null,
  querySelector: () => null,
  querySelectorAll: () => [],
  addEventListener() {},
  removeEventListener() {},
};
doc.documentElement.dataset.stageCurtain = 'hero';

const rmListeners = [];
const ctx = {
  window: null,
  document: doc,
  URL,
  Uint8Array,
  Option: class { constructor(t, v) { this.tagName = 'OPTION'; this.textContent = t; this.value = v; } },
  Image: class { set src(v) { this._src = v; } get src() { return this._src; } addEventListener() {} },
  performance: { now: () => fakeNow },
  localStorage: { getItem: () => null, setItem() {} },
  matchMedia: q => {
    const isRm = String(q || '').includes('prefers-reduced-motion');
    return {
      get matches() { return isRm ? reducedMatches : false; },
      addEventListener(_t, fn) { if (isRm) rmListeners.push(fn); },
      removeEventListener() {},
    };
  },
  ResizeObserver: class { observe() {} disconnect() {} },
  IntersectionObserver: class { observe() {} disconnect() {} },
  requestAnimationFrame: () => 1,
  cancelAnimationFrame() {},
  setTimeout: () => 1,
  clearTimeout() {},
  addEventListener() {},
  removeEventListener() {},
  AvalonAssetManifest: {
    isLoaded: () => true,
    isBlocked: () => false,
    isAvailable: () => true,
    ready: () => Promise.resolve(),
  },
  console, Object, Array, String, Number, Boolean, Math, Set, Map, Promise,
};
ctx.window = ctx;
ctx.globalThis = ctx;
ctx.location = { href: 'http://127.0.0.1:8080/' };
vm.createContext(ctx);
for (const extra of ['star-ring-canvas.js', 'sanctuary-commander.js']) {
  const fp = path.join(process.argv[1], extra);
  if (fs.existsSync(fp)) vm.runInContext(fs.readFileSync(fp, 'utf8'), ctx);
}
vm.runInContext(fs.readFileSync(path.join(process.argv[1], 'saber-stage.js'), 'utf8'), ctx);

const s0 = ctx.avalonSanctuary.getCompositorState();
ctx.avalonSanctuary.setCurtain('reading');
const sReading = ctx.avalonSanctuary.getCompositorState();
ctx.avalonSanctuary.setCurtain('hero');
const sHeroAgain = ctx.avalonSanctuary.getCompositorState();
ctx.avalonSanctuary.setWindowVisible(false);
ctx.avalonSanctuary.setWindowVisible(true);
const sAfterHide = ctx.avalonSanctuary.getCompositorState();

// Simulate system GPU context loss followed by webglcontextrestored
contextCurrentlyLost = true;
shaderCanvas.dispatchEvent({ type: 'webglcontextlost' });
const sLost = ctx.avalonSanctuary.getCompositorState();
contextCurrentlyLost = false;
shaderCanvas.dispatchEvent({ type: 'webglcontextrestored' });
const sRestored = ctx.avalonSanctuary.getCompositorState();

// Mount workspace to instantiate StarRingCanvas on #sidebar-star-ring-canvas
ctx.avalonSanctuary.mountWorkspaceSanctuary();
// Actually bind sidebar star ring by invoking updateTelemetry or boot? Mount only runs if sanctuary-stage exists;
// instead verify reduced-motion static draw & zero getBoundingClientRect calls on redraw after mount.
reducedMatches = true;
for (const fn of rmListeners) fn({ matches: true });
const rectReadsBefore = starRectReads;
starDrawCalls.length = 0;
fakeNow = 1000;
ctx.avalonSanctuary.setColorScheme('dark');
const draw1 = starDrawCalls.slice();
starDrawCalls.length = 0;
fakeNow = 9500;
ctx.avalonSanctuary.setColorScheme('dark');
const draw2 = starDrawCalls.slice();
const rectReadsAfter = starRectReads;

console.log(JSON.stringify({
  loseContextCalls,
  glCreateCount,
  s0: { active: s0.active, gov: s0.governorTripped },
  sReading: { active: sReading.active, gov: sReading.governorTripped },
  sHeroAgain: { active: sHeroAgain.active, gov: sHeroAgain.governorTripped },
  sAfterHide: { active: sAfterHide.active, gov: sAfterHide.governorTripped },
  sLost: { active: sLost.active, gov: sLost.governorTripped, lost: sLost.contextLost },
  sRestored: { active: sRestored.active, gov: sRestored.governorTripped, lost: sRestored.contextLost },
  rectReadsDelta: rectReadsAfter - rectReadsBefore,
  drawCount: draw1.length,
  reducedDrawsIdentical: JSON.stringify(draw1) === JSON.stringify(draw2),
}));
"""
        proc = subprocess.run(
            ["node", "-e", vm_script, str(WEB_DIR)],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        out = json.loads(proc.stdout)
        self.assertEqual(out["loseContextCalls"], 0)
        self.assertTrue(out["s0"]["active"])
        self.assertFalse(out["sReading"]["active"])
        self.assertFalse(out["sReading"]["gov"])
        self.assertTrue(out["sHeroAgain"]["active"])
        self.assertFalse(out["sHeroAgain"]["gov"])
        self.assertTrue(out["sAfterHide"]["active"])
        self.assertFalse(out["sLost"]["active"])
        self.assertTrue(out["sLost"]["lost"])
        self.assertFalse(out["sLost"]["gov"])
        self.assertTrue(out["sRestored"]["active"])
        self.assertFalse(out["sRestored"]["lost"])
        self.assertFalse(out["sRestored"]["gov"])
        self.assertEqual(out["rectReadsDelta"], 0)
        self.assertGreater(out["drawCount"], 0)
        self.assertTrue(out["reducedDrawsIdentical"])

    def test_v35_wave_a_fe_p0_03_sse_aggregation_reconnect_drafts_and_markdown(self) -> None:
        app_src = (WEB_DIR / "app.js").read_text(encoding="utf-8")
        rt_src = (WEB_DIR / "roundtable.js").read_text(encoding="utf-8")
        md_src = (WEB_DIR / "markdown.js").read_text(encoding="utf-8")
        allow_src = (WEB_DIR / "allowances.js").read_text(encoding="utf-8")

        # SSE Set aggregation, last_event_id replay, backoff, 401 stop, watchdog, lowered polling
        for marker in (
            "pendingSseTopics = new Set()",
            "flushPendingSseTopics",
            "last_event_id=",
            "nextSseBackoffMs",
            "resetSseWatchdog",
            "handleSseDisconnectAndProbeAuth",
            "res.status === 401",
            "document.hidden ? 45000 : (sseConnected ? 30000 : 5000)",
        ):
            self.assertIn(marker, app_src)

        # Draft preservation & non-destructive refresh markers
        for marker in ("signoffDissentDrafts", "batchDirty", "expandedTurnIds", "lastTurnsSig"):
            self.assertIn(marker, rt_src)
        self.assertIn("showingCustomAnatomy", allow_src)
        self.assertIn("MAX_BLOCK_DEPTH", md_src)
        self.assertIn("MAX_PRISM_CHARS", md_src)

        if not shutil.which("node"):
            self.skipTest("Node unavailable")

        # Node VM behavioral test: Markdown O(N) scan + deep list recursion cap + huge code block guard
        md_script = r"""
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

function makeNode(tag) {
  return {
    tagName: String(tag || '').toUpperCase(),
    nodeType: 1,
    className: '',
    textContent: '',
    children: [],
    dataset: {},
    attributes: {},
    setAttribute(k, v) { this.attributes[k] = String(v); },
    addEventListener() {},
    append(...items) {
      for (const item of items) {
        if (item == null) continue;
        this.children.push(typeof item === 'string' ? { nodeType: 3, textContent: item, children: [] } : item);
      }
    },
    replaceChildren(...items) { this.children = []; this.append(...items); },
  };
}
const doc = {
  readyState: 'complete',
  createElement: t => makeNode(t),
  createTextNode: s => ({ nodeType: 3, textContent: String(s ?? ''), children: [] }),
  getElementsByTagName: () => [],
  querySelectorAll: () => [],
  addEventListener() {},
};
let prismCalls = 0;
const ctx = {
  window: null,
  document: doc,
  URL,
  navigator: {},
  performance: { now: () => Date.now() },
  setTimeout, clearTimeout,
  console, Object, Array, String, Number, Boolean, RegExp, Map, Set, Date,
};
ctx.window = ctx;
ctx.globalThis = ctx;
vm.createContext(ctx);
for (const rel of ['vendor/marked.umd.js', 'vendor/prism-core.js', 'vendor/prism-json.min.js', 'markdown.js']) {
  vm.runInContext(fs.readFileSync(path.join(process.argv[1], rel), 'utf8'), ctx, { filename: rel });
}
const origTokenize = ctx.Prism.tokenize.bind(ctx.Prism);
ctx.Prism.tokenize = (...args) => { prismCalls++; return origTokenize(...args); };

// 1. Deeply nested list (16 levels) -> must cap list nesting <= 8
const deepList = Array.from({ length: 16 }, (_, i) => `${'  '.repeat(i)}- level-${i}`).join('\n');
const h1 = makeNode('div');
ctx.AvalonMarkdown.render(deepList, h1);
function maxListDepth(n, d = 0) {
  const next = (n.tagName === 'UL' || n.tagName === 'OL') ? d + 1 : d;
  let best = next;
  for (const ch of (n.children || [])) best = Math.max(best, maxListDepth(ch, next));
  return best;
}

// 2. Huge single line (60KB) with mentions & URL -> linear scan completes quickly
const hugeText = ('logline '.repeat(7500)) + ' @saber https://example.com/ok(1). user@notmention.io';
const t0 = Date.now();
const h2 = makeNode('div');
ctx.AvalonMarkdown.render(hugeText, h2);
const elapsedMs = Date.now() - t0;
let mentionCount = 0;
let linkCount = 0;
function countNodes(n) {
  if (n.className === 'md-mention') mentionCount++;
  if (n.tagName === 'A') linkCount++;
  for (const ch of (n.children || [])) countNodes(ch);
}
countNodes(h2);

// 3. Huge JSON code block (>25KB) -> skips Prism.tokenize
const bigCode = '```json\n' + '{"a":1},'.repeat(4000) + '\n```';
const h3 = makeNode('div');
ctx.AvalonMarkdown.render(bigCode, h3);

console.log(JSON.stringify({
  maxDepth: maxListDepth(h1, 0),
  elapsedMs,
  mentionCount,
  linkCount,
  prismCalls,
}));
"""
        proc = subprocess.run(
            ["node", "-e", md_script, str(WEB_DIR)],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        out = json.loads(proc.stdout)
        self.assertLessEqual(out["maxDepth"], 8)
        self.assertLess(out["elapsedMs"], 2000)
        self.assertEqual(out["mentionCount"], 1)
        self.assertEqual(out["linkCount"], 1)
        self.assertEqual(out["prismCalls"], 0)

        # Node VM behavioral test: SSE Set aggregation (multi-topic in 260ms), last_event_id replay, backoff & 401 stop
        sse_script = r"""
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const appSrc = fs.readFileSync(path.join(process.argv[1], 'app.js'), 'utf8');
// Extract the SSE section between `let sseSource = null;` and `function syncSaberStatus`
const startIdx = appSrc.indexOf('let sseSource = null;');
const endIdx = appSrc.indexOf('function syncSaberStatus(');
if (startIdx < 0 || endIdx < 0) throw new Error('SSE block boundaries not found');
const sseSnippet = appSrc.slice(startIdx, endIdx);

const createdStreams = [];
const timers = new Map();
let nextTid = 1;
let refreshCalls = 0;
let rtQuietCalls = 0;
let allowQuietCalls = 0;
let loggedOutCalls = 0;
let fetchStatus = 503;

class FakeEventSource {
  constructor(url) {
    this.url = url;
    this.readyState = FakeEventSource.OPEN;
    this.closed = false;
    this.listeners = new Map();
    this.onerror = null;
    createdStreams.push(this);
  }
  addEventListener(type, fn) {
    const arr = this.listeners.get(type) || [];
    arr.push(fn);
    this.listeners.set(type, arr);
  }
  emit(type, ev = {}) {
    for (const fn of (this.listeners.get(type) || [])) fn(ev);
  }
  close() { this.closed = true; this.readyState = FakeEventSource.CLOSED; }
}
FakeEventSource.CONNECTING = 0;
FakeEventSource.OPEN = 1;
FakeEventSource.CLOSED = 2;

const ctx = {
  window: null,
  document: { hidden: false },
  EventSource: FakeEventSource,
  // Intentionally omit AbortSignal.timeout to verify defensive guard never blocks 401 detection
  AbortSignal: {},
  fetch: async () => ({ status: fetchStatus, ok: fetchStatus === 200 }),
  setTimeout(fn, ms) { const id = nextTid++; timers.set(id, { fn, ms }); return id; },
  clearTimeout(id) { timers.delete(id); },
  IS_STANDALONE_OVERLAY: false,
  me: { id: 'owner', is_owner: true, features: { realtime_sse: true } },
  view: 'discussion',
  generation: 1,
  saberSseTimer: null,
  byId: () => ({ textContent: '' }),
  name: id => id,
  isSaberCommanderEnabled: () => false,
  probeSaberCommander() {},
  syncSaberStatus() {},
  updateDynamicIsland() {},
  refresh() { refreshCalls += 1; },
  loggedOut() { loggedOutCalls += 1; ctx.me = null; ctx.disconnectEventStream(); },
  avalonRoundtable: { probeQuiet: async () => { rtQuietCalls += 1; } },
  avalonAllowances: { probeQuiet: async () => { allowQuietCalls += 1; } },
  Math, Set, Array, String, Number, Boolean, Object, Promise, JSON, encodeURIComponent,
};
ctx.window = ctx;
ctx.globalThis = ctx;
ctx.__avalonWindowVisible = true;
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(path.join(process.argv[1], 'origin-inbox.js'), 'utf8'), ctx);
vm.runInContext(sseSnippet, ctx);

function fireTimers(pred) {
  let count = 0;
  for (const [id, t] of [...timers.entries()]) {
    if (pred(t)) {
      timers.delete(id);
      t.fn();
      count += 1;
    }
  }
  return count;
}

async function run() {
  ctx.connectEventStream();
  const s1 = createdStreams[0];
  for (const topic of ['origin.changed', 'origin.arrived']) {
    if (s1.listeners.get(topic)?.length !== 1) throw new Error('Missing receipt event: ' + topic);
  }
  s1.emit('hello', { data: JSON.stringify({ boot_id: 'boot-1', server_seq: 40, resync_required: false }) });

  // 1. Multi-topic burst within 260ms: ALL distinct topics must dispatch
  s1.emit('governance.updated', { lastEventId: 'boot-1:41', data: '{}' });
  s1.emit('roundtable.turn', { lastEventId: 'boot-1:42', data: '{"roundtable_id":"r1"}' });
  s1.emit('allowance.updated', { lastEventId: 'boot-1:43', data: '{}' });
  s1.emit('message.created', { lastEventId: 'boot-1:44', data: '{}' });
  fireTimers(t => t.ms === 260);
  await Promise.resolve();

  // 2. Idle healthy OPEN stream with comment-based keepalive: firing 45s watchdog MUST NOT kill s1!
  const wdFiredIdle = fireTimers(t => t.ms === 45000);
  const s1ClosedAfterIdleWatchdog = s1.closed;
  const streamsAfterIdleWatchdog = createdStreams.length;

  // 3. Reconnect preserving cursor + hello without resync_required MUST NOT overwrite existing cursor
  fetchStatus = 503;
  s1.onerror();
  await new Promise(r => setImmediate(r));
  const backoffEntry = [...timers.entries()].find(([, t]) => t.ms >= 1000 && t.ms <= 30000);
  if (!backoffEntry) throw new Error('Expected exponential backoff timer after disconnect');
  timers.delete(backoffEntry[0]);
  backoffEntry[1].fn();
  const s2 = createdStreams[1];
  s2.emit('hello', { data: JSON.stringify({ boot_id: 'boot-1', server_seq: 50, resync_required: false }) });
  const cursorAfterNormalHello = ctx.avalonSseState.getDiagnostics().lastEventId;

  // 4. hello with resync_required: true MUST trigger refresh AND update cursor to new boot_id:server_seq
  const refreshBeforeHelloResync = refreshCalls;
  s2.emit('hello', { data: JSON.stringify({ boot_id: 'boot-2', server_seq: 99, resync_required: true }) });
  fireTimers(t => t.ms === 260);
  const refreshAfterHelloResync = refreshCalls;
  const cursorAfterHelloResync = ctx.avalonSseState.getDiagnostics().lastEventId;

  // 5. stream.resync with new boot_id/server_seq (no id:) MUST update cursor & trigger refresh
  s2.emit('stream.resync', { data: JSON.stringify({ boot_id: 'boot-3', server_seq: 120 }) });
  fireTimers(t => t.ms === 260);
  const cursorAfterStreamResync = ctx.avalonSseState.getDiagnostics().lastEventId;
  const refreshAfterStreamResync = refreshCalls;

  // 6. Watchdog MUST detect silently CLOSED stream and reconnect with updated boot-3:120 cursor
  s2.readyState = FakeEventSource.CLOSED;
  fireTimers(t => t.ms === 45000);
  const reconnectAfterClosed = [...timers.entries()].find(([, t]) => t.ms >= 1000 && t.ms <= 30000);
  if (!reconnectAfterClosed) throw new Error('Expected reconnect timer when watchdog finds CLOSED stream');
  timers.delete(reconnectAfterClosed[0]);
  reconnectAfterClosed[1].fn();
  const s3 = createdStreams[2];

  // 7. Disconnect when session expired (/api/me -> 401) without AbortSignal.timeout MUST stop reconnecting & call loggedOut
  fetchStatus = 401;
  s3.onerror();
  await new Promise(r => setImmediate(r));

  console.log(JSON.stringify({
    refreshCalls,
    rtQuietCalls,
    allowQuietCalls,
    wdFiredIdle,
    s1ClosedAfterIdleWatchdog,
    streamsAfterIdleWatchdog,
    s1Url: s1.url,
    s2Url: s2.url,
    s3Url: s3.url,
    backoffMs: backoffEntry[1].ms,
    cursorAfterNormalHello,
    refreshDeltaHelloResync: refreshAfterHelloResync - refreshBeforeHelloResync,
    cursorAfterHelloResync,
    cursorAfterStreamResync,
    refreshDeltaStreamResync: refreshAfterStreamResync - refreshAfterHelloResync,
    loggedOutCalls,
    streamsAfter401: createdStreams.length,
    pendingTimersAfter401: timers.size,
  }));
}
run().catch(e => { console.error(e); process.exit(1); });
"""
        sse_proc = subprocess.run(
            ["node", "-e", sse_script, str(WEB_DIR)],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(sse_proc.returncode, 0, sse_proc.stdout + sse_proc.stderr)
        sse_out = json.loads(sse_proc.stdout)
        self.assertEqual(sse_out["rtQuietCalls"], 1)
        self.assertEqual(sse_out["allowQuietCalls"], 1)
        self.assertEqual(sse_out["wdFiredIdle"], 1)
        self.assertFalse(sse_out["s1ClosedAfterIdleWatchdog"])
        self.assertEqual(sse_out["streamsAfterIdleWatchdog"], 1)
        self.assertEqual(sse_out["s1Url"], "/api/events/stream")
        self.assertEqual(sse_out["s2Url"], "/api/events/stream?last_event_id=boot-1%3A44")
        self.assertEqual(sse_out["cursorAfterNormalHello"], "boot-1:44")
        self.assertEqual(sse_out["refreshDeltaHelloResync"], 1)
        self.assertEqual(sse_out["cursorAfterHelloResync"], "boot-2:99")
        self.assertEqual(sse_out["cursorAfterStreamResync"], "boot-3:120")
        self.assertEqual(sse_out["refreshDeltaStreamResync"], 1)
        self.assertEqual(sse_out["s3Url"], "/api/events/stream?last_event_id=boot-3%3A120")
        self.assertGreaterEqual(sse_out["backoffMs"], 1000)
        self.assertLessEqual(sse_out["backoffMs"], 30000)
        self.assertEqual(sse_out["loggedOutCalls"], 1)
        self.assertEqual(sse_out["streamsAfter401"], 3)
        self.assertEqual(sse_out["pendingTimersAfter401"], 0)

    def test_v35_wave_a_fe_p0_04_wcag_aa_mobile_contrast_and_gaze(self) -> None:
        html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        css = (WEB_DIR / "style.css").read_text(encoding="utf-8")
        app_src = (WEB_DIR / "app.js").read_text(encoding="utf-8")
        rt_src = (WEB_DIR / "roundtable.js").read_text(encoding="utf-8")
        allow_src = (WEB_DIR / "allowances.js").read_text(encoding="utf-8")
        stage_src = (WEB_DIR / "saber-stage.js").read_text(encoding="utf-8")

        # 1. Style line budget strictly < 10160
        self.assertLess(len(css.splitlines()), 10160)

        # 2. Zero role="tab" elements with illegal aria-pressed; all carry aria-selected & aria-controls
        tab_tags = re.findall(r"<button\b[^>]*role=\"tab\"[^>]*>", html)
        self.assertGreaterEqual(len(tab_tags), 12)
        for tag in tab_tags:
            self.assertNotIn("aria-pressed", tag, f"Illegal aria-pressed on role=tab: {tag}")
            self.assertIn("aria-selected=", tag, f"Missing aria-selected on role=tab: {tag}")
            self.assertIn("aria-controls=", tag, f"Missing aria-controls on role=tab: {tag}")
        self.assertNotIn("tabCmd.setAttribute('aria-pressed'", stage_src)
        self.assertNotIn("tabOrbit.setAttribute('aria-pressed'", stage_src)
        self.assertIn("b.setAttribute('aria-selected', String(sel))", rt_src)
        self.assertIn("b.setAttribute('aria-selected', String(sel))", allow_src)
        gw_src = (WEB_DIR / "gateway.js").read_text(encoding="utf-8")
        self.assertIn("b.setAttribute('aria-selected', String(sel))", gw_src)
        self.assertIn("b.removeAttribute('aria-pressed')", gw_src)
        self.assertNotIn("MutationObserver", app_src)

        # 3. label-content-name-mismatch fixes
        self.assertIn('<kbd class="cmd-kbd" aria-hidden="true">Ctrl K</kbd>', html)
        self.assertNotRegex(html, r'<button\s+id="sidebar-star-ring"[^>]*aria-label=')

        # 4. Mobile <=600px sidebar theme toggle & pairing entry + mobile login form order
        self.assertIn('id="side-theme-toggle"', html)
        self.assertIn('id="side-pair-btn"', html)
        self.assertRegex(css, r"@media\s*\(max-width:\s*600px\)[\s\S]*?\.side-quick-bar\s*\{\s*display:\s*flex;")
        self.assertRegex(css, r"@media\s*\(max-width:\s*760px\)[\s\S]*?\.sign\s*\{[^}]*order:\s*-1")

        # 5. Keyboard :focus-visible rings on #thread-search and #body
        self.assertIn("#thread-search:focus-visible", css)
        self.assertIn(".compose textarea#body:focus-visible", css)

        # 6. WCAG AA contrast >= 4.6:1 for light --green, dark shortcut strip, and selected drawer node meta
        def hex_lum(h: str) -> float:
            h = h.lstrip("#")
            vals = []
            for ch in (int(h[0:2], 16) / 255.0, int(h[2:4], 16) / 255.0, int(h[4:6], 16) / 255.0):
                vals.append(ch / 12.92 if ch <= 0.03928 else ((ch + 0.055) / 1.055) ** 2.4)
            return 0.2126 * vals[0] + 0.7152 * vals[1] + 0.0722 * vals[2]

        def contrast(c1: str, c2: str) -> float:
            l1, l2 = hex_lum(c1), hex_lum(c2)
            hi, lo = max(l1, l2), min(l1, l2)
            return (hi + 0.05) / (lo + 0.05)

        light_block = re.search(r'\[data-color-scheme="light"\]\s*\{([^}]+)\}', css)
        self.assertIsNotNone(light_block)
        green_m = re.search(r"--green:\s*(#[0-9a-fA-F]{6})", light_block.group(1))
        green_soft_m = re.search(r"--green-soft:\s*(#[0-9a-fA-F]{6})", light_block.group(1))
        self.assertIsNotNone(green_m)
        self.assertIsNotNone(green_soft_m)
        self.assertGreaterEqual(contrast(green_m.group(1), green_soft_m.group(1)), 4.6)

        strip_m = re.search(r"\.compose-stats-strip\s*\{([^}]+)\}", css)
        kbd_m = re.search(r"\.compose-stat-kbd\s*\{([^}]+)\}", css)
        self.assertIsNotNone(strip_m)
        self.assertIsNotNone(kbd_m)
        self.assertNotIn("opacity:", strip_m.group(1))
        self.assertNotIn("opacity:", kbd_m.group(1))
        self.assertIn("color: var(--ctl-fg)", strip_m.group(1))
        self.assertIn(".saber-node-chip.is-selected .saber-node-meta { color: var(--fg-2); }", css)

        # 7. Mascot 3D gaze X/Y non-overwriting custom properties & paws transform-origin
        self.assertIn("transform: translate(var(--cm-gx), var(--cm-gy)) rotate(var(--cm-rot));", css)
        self.assertIn('[data-gaze-y="-1"] .cm-3d-back-stage { --cm-gy: -1.5px; }', css)
        self.assertIn('[data-gaze-y="1"] .cm-3d-back-stage { --cm-gy: 1.5px; }', css)
        paws_m = re.search(r"\.composer-mascot-front\[data-mascot-renderer=\"3d\"\]\s+\.cm-3d-paws-img\s*\{([^}]+)\}", css)
        self.assertIsNotNone(paws_m)
        self.assertIn("transform-origin: 50% 88%", paws_m.group(1))

    def test_v35_wave_b_ui_css_assets_qr_and_style_budget(self) -> None:
        html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        style_css = (WEB_DIR / "style.css").read_text(encoding="utf-8")
        v35_css = (WEB_DIR / "v35-ui.css").read_text(encoding="utf-8")
        mascot_css = (WEB_DIR / "v35-mascot.css").read_text(encoding="utf-8")
        combined_ui_css = style_css + "\n" + v35_css
        qr_js = (WEB_DIR / "qr-svg.js").read_text(encoding="utf-8")

        # 1. Revised ADR-04: whole-site non-vendor CSS total < 10,800 lines, style+v35-ui <= 10,350, style < 10,150
        style_lines = len(style_css.splitlines())
        v35_lines = len(v35_css.splitlines())
        mascot_lines = len(mascot_css.splitlines())
        self.assertLess(style_lines, 10150)
        self.assertLessEqual(style_lines + v35_lines, 10350)
        self.assertLess(style_lines + v35_lines + mascot_lines, 10800)
        self.assertEqual(v35_css.count("{"), v35_css.count("}"), "web/v35-ui.css braces must balance")
        self.assertNotIn(".v35-fleet-chip.is-ok", combined_ui_css)
        self.assertIn('<link rel="stylesheet" href="/v35-ui.css">', html)
        self.assertIn('<link rel="stylesheet" href="/v35-mascot.css">', html)

        # Lazy-load qr-svg.js on demand; register split modules in dependency order
        self.assertNotIn('<script src="/qr-svg.js" defer></script>', html)
        star_pos = html.find('<script src="/star-ring-canvas.js" defer></script>')
        cmdr_pos = html.find('<script src="/sanctuary-commander.js" defer></script>')
        stage_pos = html.find('<script src="/saber-stage.js" defer></script>')
        app_pos = html.find('<script src="/app.js" defer></script>')
        pair_pos = html.find('<script src="/pairing-dialog.js" defer></script>')
        pal_pos = html.find('<script src="/command-palette.js" defer></script>')
        prefs_pos = html.find('<script src="/desktop-prefs-ui.js" defer></script>')
        for name, pos in (
            ("star-ring-canvas.js", star_pos),
            ("sanctuary-commander.js", cmdr_pos),
            ("saber-stage.js", stage_pos),
            ("app.js", app_pos),
            ("pairing-dialog.js", pair_pos),
            ("command-palette.js", pal_pos),
            ("desktop-prefs-ui.js", prefs_pos),
        ):
            self.assertGreater(pos, 0, f"{name} must be registered in web/index.html")
        self.assertLess(star_pos, stage_pos)
        self.assertLess(cmdr_pos, stage_pos)
        self.assertLess(app_pos, pair_pos)
        self.assertLess(app_pos, pal_pos)
        self.assertLess(app_pos, prefs_pos)

        # 2. Consolidated theme polish, track fix, CJK wrap fix, scroll isolation, reduced motion
        for marker in (
            'font-feature-settings: "cv02", "cv03", "cv04", "cv11"',
            "letter-spacing: 0.012em;",
            ".appearance-popover .appearance-seg",
            "grid-auto-columns: minmax(0, 1fr);",
            "word-break: keep-all;",
            "overscroll-behavior: contain;",
            ".v35-trace-details",
            ".v35-route-badge",
            ".v35-fleet-dock",
            ".v35-telemetry-pill",
            ".v35-qr-stage",
            ".v35-sas-grid",
            ".v35-conflict-diff",
            ".pair-sas-verify-gate",
            ".desktop-prefs-group",
            "@media (max-width: 600px)",
            "@media (prefers-reduced-motion: reduce)",
        ):
            self.assertIn(marker, combined_ui_css)

        # 3. Verify all 12 dark/light SAS visual tile token pairs meet WCAG AA >= 4.5:1
        def hex_lum(h: str) -> float:
            h = h.lstrip("#")
            vals = []
            for ch in (int(h[0:2], 16) / 255.0, int(h[2:4], 16) / 255.0, int(h[4:6], 16) / 255.0):
                vals.append(ch / 12.92 if ch <= 0.03928 else ((ch + 0.055) / 1.055) ** 2.4)
            return 0.2126 * vals[0] + 0.7152 * vals[1] + 0.0722 * vals[2]

        def contrast(c1: str, c2: str) -> float:
            l1, l2 = hex_lum(c1), hex_lum(c2)
            return (max(l1, l2) + 0.05) / (min(l1, l2) + 0.05)

        dark_block = re.search(r'html\[data-color-scheme="dark"\]\s*\{([^}]+)\}', style_css)
        light_block = re.search(r'html\[data-color-scheme="light"\]\s*\{([^}]+)\}', style_css)
        self.assertIsNotNone(dark_block)
        self.assertIsNotNone(light_block)
        for label, blk in (("dark", dark_block.group(1)), ("light", light_block.group(1))):
            for sw in ("a", "b", "c", "d", "e", "f"):
                bg_m = re.search(rf"--v35-sas-{sw}-chip:\s*(#[0-9a-fA-F]{{6}})", blk)
                fg_m = re.search(rf"--v35-sas-{sw}-accent:\s*(#[0-9a-fA-F]{{6}})", blk)
                self.assertIsNotNone(bg_m, f"Missing SAS {label} chip {sw}")
                self.assertIsNotNone(fg_m, f"Missing SAS {label} accent {sw}")
                ratio = contrast(fg_m.group(1), bg_m.group(1))
                self.assertGreaterEqual(ratio, 4.5, f"SAS {label} swatch {sw} contrast {ratio:.2f} < 4.5")

        # 4. Pure-JS QR SVG generator functional & structural validation in Node VM
        self.assertIn("window.AvalonQR", qr_js)
        self.assertIn("createElementNS", qr_js)
        if shutil.which("node"):
            qr_vm = r"""
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

function makeSvgNode(ns, tag) {
  return {
    ns,
    tagName: tag,
    attributes: {},
    children: [],
    setAttribute(k, v) { this.attributes[k] = String(v); },
    getAttribute(k) { return this.attributes[k] ?? null; },
    append(...items) { this.children.push(...items); },
  };
}

const ctx = {
  window: null,
  document: { createElementNS: (ns, tag) => makeSvgNode(ns, tag) },
  TextEncoder, Uint8Array, Map, Math, Number, String, Array, Object, RangeError, Infinity,
};
ctx.window = ctx;
ctx.globalThis = ctx;
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(path.join(process.argv[1], 'qr-svg.js'), 'utf8'), ctx);

const payloads = [
  'avalon-pair://v1/' + 'A'.repeat(260),
  'avalon-pair://v1/' + 'B'.repeat(420),
];
const results = payloads.map(text => {
  const qr = ctx.AvalonQR.encode(text, { ecc: 'M' });
  const svg = ctx.AvalonQR.renderSvg(text, { ecc: 'M', size: 152 });
  const s = qr.size;
  const finderOk = qr.get(0, 0) && qr.get(6, 0) && qr.get(0, 6) && qr.get(3, 3) && !qr.get(1, 1)
    && qr.get(s - 1, 0) && qr.get(s - 4, 3)
    && qr.get(0, s - 1) && qr.get(3, s - 4);
  const timingOk = qr.get(6, 8) && !qr.get(6, 9) && qr.get(8, 6) && !qr.get(9, 6);
  const darkModOk = qr.get(8, 4 * qr.version + 9);
  const rectNode = svg.children.find(c => c.tagName === 'rect');
  const pathNode = svg.children.find(c => c.tagName === 'path');
  return {
    len: text.length,
    version: qr.version,
    ecc: qr.ecc,
    size: s,
    finderOk,
    timingOk,
    darkModOk,
    svgTag: svg.tagName,
    svgNs: svg.ns,
    crisp: svg.getAttribute('shape-rendering'),
    viewBox: svg.getAttribute('viewBox'),
    rectFill: rectNode ? rectNode.getAttribute('fill') : null,
    pathFill: pathNode ? pathNode.getAttribute('fill') : null,
    pathStartsM: Boolean(pathNode && /^M\d+/.test(pathNode.getAttribute('d') || '')),
    pathLen: pathNode ? (pathNode.getAttribute('d') || '').length : 0,
  };
});

let overflowThrew = false;
try {
  ctx.AvalonQR.encode('X'.repeat(950), { ecc: 'M' });
} catch (err) {
  overflowThrew = err instanceof RangeError;
}

console.log(JSON.stringify({ results, overflowThrew, capV15M: ctx.AvalonQR.getCapacity(15, 'M') }));
"""
            proc = subprocess.run(
                ["node", "-e", qr_vm, str(WEB_DIR)],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            out = json.loads(proc.stdout)
            self.assertTrue(out["overflowThrew"])
            self.assertGreaterEqual(out["capV15M"], 400)
            for item in out["results"]:
                self.assertEqual(item["svgTag"], "svg")
                self.assertEqual(item["svgNs"], "http://www.w3.org/2000/svg")
                self.assertEqual(item["crisp"], "crispEdges")
                self.assertTrue(item["finderOk"])
                self.assertTrue(item["timingOk"])
                self.assertTrue(item["darkModOk"])
                self.assertEqual(item["rectFill"], "#FFFFFF")
                self.assertEqual(item["pathFill"], "#11131A")
                self.assertTrue(item["pathStartsM"])
                self.assertGreater(item["pathLen"], 500)

    def test_v35_wave_b_workbench_trace_fleet_diagnostics_sync_and_pairing_ux(self) -> None:
        html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        app_js = (WEB_DIR / "app.js").read_text(encoding="utf-8")
        saber_js = (WEB_DIR / "saber.js").read_text(encoding="utf-8")
        rt_js = (WEB_DIR / "roundtable.js").read_text(encoding="utf-8")
        peer_js = (WEB_DIR / "peer-links.js").read_text(encoding="utf-8")
        allow_js = (WEB_DIR / "allowances.js").read_text(encoding="utf-8")

        # 1. Key DOM mounts in index.html
        for dom_id in (
            'id="active-fleet-dock"',
            'id="rt-fleet-dock"',
            'id="rt-quote-preview"',
            'id="compose-stat-telemetry"',
            'id="inline-telemetry-popover"',
            'id="pair-qr-stage"',
            'id="pair-qr-wrap"',
            'id="pair-sas-visual-grid"',
            'id="pair-sas-digits"',
            'id="pair-abort-btn"',
            'id="pair-diag-fold"',
            'id="pair-diag-run-btn"',
            'id="pair-sync-fold"',
            'id="pair-sync-trigger-btn"',
            'id="pair-sync-conflicts-btn"',
        ):
            self.assertIn(dom_id, html)

        # 2. Contract wiring across split app.js / pairing-dialog.js / command-palette.js / desktop-prefs-ui.js / roundtable.js / peer-links.js / allowances.js
        pairing_js = (WEB_DIR / "pairing-dialog.js").read_text(encoding="utf-8")
        palette_js = (WEB_DIR / "command-palette.js").read_text(encoding="utf-8")
        for marker in (
            "cancelSingleTask",
            "retrySingleTask",
            "/cancel",
            "/retry",
            "renderActiveFleetDock",
            "maybeRefreshAmbientTelemetry",
            "isRoundtableOnlyUser(me)",
            "enhanceSanctuaryRunsWithTraces",
            "run.tool_trace",
            "run.latency_ms",
            "preservedReplyId",
            "avalon:select-node-target",
            "avalon:run-diagnostics",
            "avalon:sync-pulse",
        ):
            self.assertIn(marker, app_js)
        for marker in ("sas_code: verifiedSasCode", "renderPairQrCode", "pingNode: pingFederatedNode", "avalon:open-trust-config", "loadFeatureScript"):
            self.assertIn(marker, pairing_js)
        for marker in ("isActionMode = raw.startsWith('>')", "isMentionMode = raw.startsWith('@')"):
            self.assertIn(marker, palette_js)

        self.assertIn("window.avalonV35Ui", saber_js)
        self.assertIn("setRtQuoteTurn", rt_js)
        self.assertIn("dispatchTurnFromRoundtable", rt_js)
        self.assertIn("renderRtFleetDock", rt_js)
        self.assertIn("window.avalonMeshOps", peer_js)
        for endpoint in ("/nodes/diagnostics", "/nodes/sync/status", "/nodes/sync/trigger", "/nodes/sync/conflicts"):
            self.assertIn(endpoint, peer_js)
        self.assertIn("buildStackedBar,", allow_js)

        # 3. Node VM behavioral check: saber.js avalonV35Ui & peer-links.js avalonMeshOps
        if shutil.which("node"):
            vm_script = r"""
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const idMap = new Map();
function makeNode(tag, id = '') {
  const listeners = new Map();
  const el = {
    tagName: String(tag || 'DIV').toUpperCase(),
    _id: '',
    className: '',
    textContent: '',
    title: '',
    hidden: false,
    disabled: false,
    open: false,
    dataset: {},
    attributes: {},
    children: [],
    get id() { return this._id; },
    set id(v) { this._id = String(v || ''); if (this._id) idMap.set(this._id, this); },
    get childElementCount() { return this.children.length; },
    get lastElementChild() { return this.children[this.children.length - 1] || null; },
    setAttribute(k, v) { this.attributes[k] = String(v); },
    getAttribute(k) { return this.attributes[k] ?? null; },
    addEventListener(t, fn) { const a = listeners.get(t) || []; a.push(fn); listeners.set(t, a); },
    append(...items) {
      for (const it of items) {
        if (!it) continue;
        if (it.tagName === 'FRAGMENT') this.children.push(...it.children);
        else this.children.push(it);
      }
    },
    replaceChildren(...items) { this.children = []; this.append(...items); },
    querySelectorAll() { return []; },
  };
  if (id) el.id = id;
  return el;
}

for (const id of [
  'peer-list', 'peer-existing', 'peer-first', 'peer-second', 'peer-thread', 'peer-consent',
  'peer-eligible', 'peer-dismiss', 'peer-enable', 'peer-stop-cancel', 'peer-stop-confirm',
  'peer-stop-box', 'peer-form', 'peer-stop-text', 'peer-dialog', 'peer-state', 'peer-feedback',
  'manage-peers', 'thread-peers', 'peer-area',
  'pair-diag-host', 'pair-diag-summary-pill', 'pair-diag-run-btn', 'pair-diag-fold',
  'pair-sync-host', 'pair-sync-summary-pill', 'pair-sync-hlc', 'pair-sync-trigger-btn',
  'pair-sync-conflicts-btn', 'pair-sync-conflicts-host', 'pair-sync-fold',
  'v35-sanctuary-ops-summary', 'v35-sanctuary-ops-pill',
]) {
  makeNode('div', id);
}

const doc = {
  readyState: 'complete',
  documentElement: makeNode('html'),
  createElement: t => makeNode(t),
  createElementNS: (_ns, t) => makeNode(t),
  createDocumentFragment: () => makeNode('FRAGMENT'),
  getElementById: id => idMap.get(id) || null,
  addEventListener() {},
};

const apiCalls = [];
const ctx = {
  window: null,
  document: doc,
  URL,
  localStorage: { getItem: () => null, setItem() {} },
  me: { id: 'owner', is_owner: true, features: {}, members: [] },
  threads: [],
  byId: id => idMap.get(id) || null,
  el: (t, txt, cls) => { const n = makeNode(t); if (txt) n.textContent = txt; if (cls) n.className = cls; return n; },
  button: (txt) => { const n = makeNode('button'); n.textContent = txt || ''; return n; },
  name: id => id,
  time: v => String(v || ''),
  statusLine() {},
  notice() {},
  saberApi: async (p, body) => {
    apiCalls.push({ p, body });
    if (p === '/nodes/diagnostics') {
      return {
        summary_zh: '本机 LAN 与 Tailscale P2P 均已就绪',
        overall_status: 'healthy',
        checks: [{ id: 'port', label: ':8768 监听正常', status: 'ok', detail: 'listening' }],
        tailscale: { installed: true, running: true, backend_state: 'Running', relay_mode: 'P2P 直连' },
        firewall: { checked: true, profile: 'Private', port_8768_ok: true, note: '规则已放行' },
        peers: [{ node_id: 'win-desk', route_kind: 'lan_direct', ewma_rtt_ms: 4.2, health_score: 98, circuit_open: false }],
      };
    }
    if (p === '/nodes/sync/status') {
      return {
        enabled: true,
        local_hlc: '2026-12-12T12:00:00Z-0001',
        pending_outbox: 0,
        conflict_count: 1,
        peers: [
          { node_id: 'win-desk', trust_tier: 'owner_self', scope: 'owner_full', cursor_seq: 42, pending_outbox: 0, status: 'synced' },
          { node_id: 'partner-node', trust_tier: 'external_peer', scope: 'shared_room', cursor_seq: 7, pending_outbox: 0, status: 'synced' },
        ],
      };
    }
    if (p === '/nodes/sync/conflicts') {
      return {
        conflicts: [{
          conflict_id: 'c-1',
          entity_type: 'memory',
          entity_id: 'mem-1',
          peer_node_id: 'win-desk',
          local_hlc: 'h1',
          remote_hlc: 'h2',
          winner_snapshot: { title: '本地决策版本', content: '保留严格 CSP 策略' },
          loser_snapshot: { title: '远端旧版本', content: '待同步草稿' },
        }],
      };
    }
    if (p === '/nodes/sync/trigger') return { ok: true };
    return {};
  },
  console, Object, Array, String, Number, Boolean, Math, Set, Map, Promise, RegExp, JSON, encodeURIComponent,
};
ctx.window = ctx;
ctx.globalThis = ctx;
ctx.location = { href: 'http://127.0.0.1:8080/' };
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(path.join(process.argv[1], 'saber.js'), 'utf8'), ctx);
vm.runInContext(fs.readFileSync(path.join(process.argv[1], 'peer-links.js'), 'utf8'), ctx);

async function run() {
  const ui = ctx.avalonV35Ui;
  const badge = ui.buildRouteProvenanceBadge({
    node_label: 'Win主机',
    transport: 'tailscale_p2p',
    trust_tier: 'external_peer',
    rtt_ms: 19,
  });
  const trace = ui.buildExecutionTraceDetails([
    { label: 'read_file', status: 'ok', duration_ms: 45, detail: 'web/app.js' },
    { label: 'verify', status: 'ok', duration_ms: 120 },
  ], { statusLabel: '完成', totalMs: 165 });
  const sas1 = ui.deriveSasVisualTokens('482-917 · A7F2-9C41');
  const sas2 = ui.deriveSasVisualTokens('482-917 · A7F2-9C41');
  const cleaned = ui.sanitizeDisplayCopy('LayeredRig · Live2D/Spine 就绪');

  await ctx.avalonMeshOps.runDiagnostics(false);
  await ctx.avalonMeshOps.refreshSyncStatus();
  await ctx.avalonMeshOps.toggleConflicts();

  function collectText(n) {
    return [n.textContent || '', ...(n.children || []).map(collectText)].join(' ');
  }

  console.log(JSON.stringify({
    badgeClass: badge.className,
    badgeTrust: badge.dataset.trust,
    badgeText: collectText(badge).trim(),
    traceTag: trace.tagName,
    traceClass: trace.className,
    traceSteps: trace.children[1].children.length,
    sasCount: sas1.tokens.length,
    sasDeterministic: JSON.stringify(sas1) === JSON.stringify(sas2),
    sasDigits: sas1.digits,
    cleaned,
    diagSummaryPill: idMap.get('pair-diag-summary-pill').textContent,
    diagHostText: collectText(idMap.get('pair-diag-host')),
    syncHostText: collectText(idMap.get('pair-sync-host')),
    conflictsText: collectText(idMap.get('pair-sync-conflicts-host')),
    apiPaths: apiCalls.map(c => c.p),
  }));
}
run().catch(e => { console.error(e); process.exit(1); });
"""
            proc = subprocess.run(
                ["node", "-e", vm_script, str(WEB_DIR)],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            out = json.loads(proc.stdout)
            self.assertIn("tone-ts", out["badgeClass"])
            self.assertEqual(out["badgeTrust"], "external_peer")
            self.assertIn("Win主机", out["badgeText"])
            self.assertIn("TS", out["badgeText"])
            self.assertEqual(out["traceTag"], "DETAILS")
            self.assertIn("v35-trace-details", out["traceClass"])
            self.assertEqual(out["traceSteps"], 2)
            self.assertEqual(out["sasCount"], 4)
            self.assertTrue(out["sasDeterministic"])
            self.assertEqual(out["sasDigits"], "482-917")
            self.assertNotIn("LayeredRig", out["cleaned"])
            self.assertNotIn("Live2D", out["cleaned"])
            self.assertEqual(out["diagSummaryPill"], "网络健康")
            self.assertIn("本机 LAN 与 Tailscale P2P 均已就绪", out["diagHostText"])
            self.assertIn("owner_self · 全量同步", out["syncHostText"])
            self.assertIn("external_peer · 受限房间同步", out["syncHostText"])
            self.assertIn("保留本机版本", out["conflictsText"])
            self.assertIn("本地决策版本", out["conflictsText"])
            self.assertIn("远端旧版本", out["conflictsText"])
            self.assertEqual(out["apiPaths"], ["/nodes/diagnostics", "/nodes/sync/status", "/nodes/sync/conflicts"])

    def test_v35_r2_frontend_app_hardening_and_real_linkages(self) -> None:
        html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        app_js = (WEB_DIR / "app.js").read_text(encoding="utf-8")
        saber_js = (WEB_DIR / "saber.js").read_text(encoding="utf-8")
        native_js = (WEB_DIR / "native-bridge.js").read_text(encoding="utf-8")
        pairing_js = (WEB_DIR / "pairing-dialog.js").read_text(encoding="utf-8")
        prefs_js = (WEB_DIR / "desktop-prefs-ui.js").read_text(encoding="utf-8")
        sprite_svg = (WEB_DIR / "vendor" / "tabler-sprite.svg").read_text(encoding="utf-8")
        sprite_ids = set(re.findall(r'id="(icon-[^"]+)"', sprite_svg))

        # 1. Zero monkey-patch MutationObservers in app.js & net slimming >= 1,500 lines from 7,220L
        self.assertNotIn("MutationObserver", app_js)
        self.assertLessEqual(len(app_js.splitlines()), 5700, f"app.js must shrink by >=1500 lines, got {len(app_js.splitlines())}")

        # 2. Native bridge version 3.5.4 & desktop-prefs methods + DOM mounts in index.html
        self.assertIn("version: '3.5.4'", native_js)
        for fn_name in ("getDesktopPrefs", "setDesktopPrefs", "toggleDesktopIsland"):
            self.assertIn(fn_name, native_js)
        for dom_id in (
            'id="appearance-desktop-prefs"',
            'id="desktop-pref-island-btn"',
            'id="desktop-pref-quiet-btn"',
            'id="desktop-pref-close-tray-btn"',
            'id="desktop-pref-auto-island-btn"',
            'id="pair-sas-verified-check"',
            'id="pair-sas-confirm-input"',
            'id="pair-sas-verify-hint"',
        ):
            self.assertIn(dom_id, html)

        # 3. Dynamic island pulse passes `topic` & SSE sync.applied dispatches avalon:sync-pulse
        self.assertRegex(app_js, r"avalonIsland\?\.pulse\(\{[\s\S]{0,260}\btopic\b")
        self.assertIn("'sync.applied'", app_js)
        self.assertIn("new CustomEvent('avalon:sync-pulse'", app_js)
        self.assertIn("me.is_owner || me.is_coordinator || task.actor === me.id", app_js)
        self.assertNotIn("'revoked', 'revoked_in_flight'", app_js)

        # 4. Behavioral Node VM checks: 32-word SAS lexicon vs tabler-sprite, hideLocal,
        #    pairing anti-blind-click + focusNodeId + pingNode, desktop-prefs bidirectional sync
        if shutil.which("node"):
            vm_script = r"""
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const idMap = new Map();
const winListeners = new Map();
function makeNode(tag, id = '') {
  const listeners = new Map();
  const classSet = new Set();
  const el = {
    tagName: String(tag || 'DIV').toUpperCase(),
    _id: '',
    textContent: '',
    value: '',
    checked: false,
    title: '',
    hidden: false,
    disabled: false,
    open: false,
    tabIndex: 0,
    scrolledIntoView: false,
    focused: false,
    dataset: {},
    attributes: {},
    children: [],
    get id() { return this._id; },
    set id(v) { this._id = String(v || ''); if (this._id) idMap.set(this._id, this); },
    get className() { return [...classSet].join(' '); },
    set className(v) { classSet.clear(); String(v || '').split(/\s+/).filter(Boolean).forEach(c => classSet.add(c)); },
    classList: {
      add(...cs) { cs.forEach(c => c && classSet.add(c)); },
      remove(...cs) { cs.forEach(c => classSet.delete(c)); },
      toggle(c, f) { const on = f === undefined ? !classSet.has(c) : Boolean(f); if (on) classSet.add(c); else classSet.delete(c); return on; },
      contains(c) { return classSet.has(c); },
    },
    setAttribute(k, v) { this.attributes[k] = String(v); },
    getAttribute(k) { return this.attributes[k] ?? null; },
    removeAttribute(k) { delete this.attributes[k]; },
    addEventListener(t, fn) { const a = listeners.get(t) || []; a.push(fn); listeners.set(t, a); },
    dispatchEvent(ev) {
      ev.target = ev.target || this;
      for (const fn of (listeners.get(ev.type) || [])) fn(ev);
      return true;
    },
    click() { if (!this.disabled) this.dispatchEvent({ type: 'click', target: this, preventDefault() {} }); },
    showModal() { this.open = true; },
    close() { this.open = false; },
    focus() { this.focused = true; },
    scrollIntoView() { this.scrolledIntoView = true; },
    append(...items) { items.forEach(it => it && this.children.push(it)); },
    replaceChildren(...items) { this.children = []; this.append(...items); },
    querySelector(sel) {
      const m = this.querySelectorAll(sel);
      return m[0] || null;
    },
    querySelectorAll(sel) {
      const out = [];
      const walk = n => {
        for (const ch of (n.children || [])) {
          if (sel.startsWith('.') && ch.classList?.contains(sel.slice(1))) out.push(ch);
          else if (sel === 'button[data-trust-tier]' && ch.dataset?.trustTier) out.push(ch);
          else if (sel === 'button[data-pair-tab]' && ch.dataset?.pairTab) out.push(ch);
          walk(ch);
        }
      };
      walk(this);
      return out;
    },
  };
  if (id) el.id = id;
  return el;
}

for (const id of [
  'rendezvous-pair-dialog', 'pair-dialog-close', 'pair-mode-tabs', 'pair-pane-start', 'pair-pane-join',
  'pair-trust-picker', 'pair-trust-active-pill', 'pair-sas-trust-badge', 'pair-sas-trust-toggle',
  'pair-sas-box', 'pair-sas-value', 'pair-sas-digits', 'pair-sas-visual-grid', 'pair-sas-transport',
  'pair-peer-summary', 'pair-sas-status', 'pair-confirm-btn', 'pair-abort-btn',
  'pair-sas-verified-check', 'pair-sas-confirm-input', 'pair-sas-verify-hint',
  'pair-nodes-list', 'pair-nodes-count', 'pair-nodes-refresh', 'pair-feedback', 'pair-relay-fold',
  'pair-code-box', 'pair-qr-stage', 'pair-qr-wrap', 'pair-join-code', 'pair-join-form', 'pair-join-btn',
  'pair-input-detect', 'pair-input-detect-badge', 'pair-input-detect-text', 'pair-join-progress', 'pair-join-progress-text',
  'appearance-desktop-prefs', 'desktop-pref-island-btn', 'desktop-pref-quiet-btn',
  'desktop-pref-close-tray-btn', 'desktop-pref-auto-island-btn', 'desktop-prefs-status',
]) {
  makeNode('div', id);
}

const confirmCalls = [];
const pingCalls = [];
const validPong = {
  ok: true, node_id: 'linux-box', status: 'replied', latency_ms: 17, active_transport: 'tailscale_direct',
  routed: 'tailscale_direct', verified_signature: true, reply: {pong: true, node_id: 'linux-box'}, envelope_id: 'e1',
  receipt: {protocol: 'avalon.federation.reply.v1', node_id:'linux-box', envelope_id:'e1', at:'2026-12-12T05:06:07Z'},
};
let pingResponse = validPong;
let tauriPrefs = { island_enabled: false, island_quiet_mode: true, close_to_tray: false, auto_launch_island_on_minimize: false };
let tauriPrefsCb = null;

class FakeCustomEvent {
  constructor(type, opts = {}) {
    this.type = type;
    this.detail = opts.detail;
    this.cancelable = Boolean(opts.cancelable);
    this.defaultPrevented = false;
  }
  preventDefault() { if (this.cancelable) this.defaultPrevented = true; }
}

const doc = {
  readyState: 'complete',
  documentElement: makeNode('html'),
  body: makeNode('body'),
  createElement: t => makeNode(t),
  createElementNS: (_ns, t) => makeNode(t),
  getElementById: id => idMap.get(id) || null,
  querySelector: () => null,
  addEventListener() {},
};

let nodesList = [
  { node_id: 'win-local', display_name: 'Windows本机', role: 'hub', status: 'online', trust_tier: 'owner_self' },
  { node_id: 'linux-box', display_name: 'Linux主机', role: 'peer', status: 'online', trust_tier: 'external_peer', active_transport: 'tailscale_direct' },
];

const ctx = {
  window: null,
  document: doc,
  URL,
  URLSearchParams,
  CustomEvent: FakeCustomEvent,
  localStorage: { getItem: () => null, setItem() {} },
  performance: { now: () => 100 },
  setTimeout: () => 0,
  clearTimeout() {},
  setInterval: () => 0,
  clearInterval() {},
  addEventListener(t, fn) { const a = winListeners.get(t) || []; a.push(fn); winListeners.set(t, a); },
  dispatchEvent(ev) { for (const fn of (winListeners.get(ev.type) || [])) fn(ev); return true; },
  __TAURI__: {
    core: {
      invoke: async (cmd, args) => {
        if (cmd === 'get_desktop_prefs') return { ...tauriPrefs };
        if (cmd === 'set_desktop_prefs') {
          const patch = args?.prefs || args || {};
          tauriPrefs = { ...tauriPrefs, ...patch };
          return { ...tauriPrefs };
        }
        return null;
      },
    },
    event: {
      listen: async (name, cb) => {
        if (name === 'avalon://desktop-prefs') tauriPrefsCb = cb;
        return () => {};
      },
    },
  },
  avalonAppBridge: {
    getMe: () => ({ id: 'owner', is_owner: true }),
    getFederatedNodes: () => nodesList,
    setFederatedNodes: list => { nodesList = list; },
    getLocalNodeId: () => 'win-local',
    setLocalNodeId() {},
    getCommanderStatus: () => null,
    getCommanderRuns: () => [],
    getGeneration: () => 1,
    isSaberCommanderEnabled: () => true,
    probeSaberCommander() {},
    ensureMeshOpsLoaded: async () => null,
    saberApi: async (p, body) => {
      if (p === '/nodes') return { nodes: nodesList, local_node: { node_id: 'win-local' } };
      if (p === '/nodes/network') return { lan_ready: true, lan_ips: ['192.168.1.5'], tailscale: { installed: false, online: false } };
      if (p === '/edge/config') return { relay_profile: 'direct_only', node_id: 'win-local' };
      if (p === '/nodes/pair/join') {
        return {
          code: '482917',
          status: 'peer_joined',
          sas_fingerprint: '482-917 · A7F2-9C41',
          sas_visual: {
            digits: '482-917',
            digits_raw: '482917',
            hex: 'A7F2-9C41',
            badges: [
              { id: 'star', icon: 'icon-star-pet', label: '星辰', tone: 'gold' },
              { id: 'compass', icon: 'icon-preset-traveler', label: '罗盘', tone: 'cyan' },
              { id: 'seal', icon: 'icon-verify-shield', label: '印玺', tone: 'emerald' },
              { id: 'scroll', icon: 'icon-preset-scholar', label: '典籍', tone: 'violet' },
            ],
          },
          peer: { node_id: 'linux-box', display_name: 'Linux主机' },
        };
      }
      if (p === '/nodes/pair/confirm') {
        confirmCalls.push(body);
        return { status: 'confirmed', sas_fingerprint: '482-917 · A7F2-9C41', creator_confirmed: true, joiner_confirmed: true };
      }
      if (p.endsWith('/command')) {
        pingCalls.push({ p, body });
        return pingResponse;
      }
      return {};
    },
    notice() {},
    statusLine() {},
    time: v => String(v || ''),
  },
  avalonV35Runtime: { getLocalNodeId: () => 'win-local' },
  console, Object, Array, String, Number, Boolean, Math, Set, Map, Promise, RegExp, JSON, encodeURIComponent,
};
ctx.window = ctx;
ctx.globalThis = ctx;
ctx.location = { href: 'http://127.0.0.1:8765/' };
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(path.join(process.argv[1], 'native-bridge.js'), 'utf8'), ctx);
vm.runInContext(fs.readFileSync(path.join(process.argv[1], 'saber.js'), 'utf8'), ctx);
vm.runInContext(fs.readFileSync(path.join(process.argv[1], 'pairing-dialog.js'), 'utf8'), ctx);
vm.runInContext(fs.readFileSync(path.join(process.argv[1], 'desktop-prefs-ui.js'), 'utf8'), ctx);

async function run() {
  const ui = ctx.avalonV35Ui;
  const localHidden = ui.buildRouteProvenanceBadge({ node_id: 'win-local', node_label: 'Windows本机', transport: 'local', is_local: true }, { hideLocal: true });
  const remoteShown = ui.buildRouteProvenanceBadge({ node_id: 'linux-box', node_label: 'Linux主机', transport: 'tailscale_direct', is_local: false }, { hideLocal: true });

  // Open pairing via cancelable avalon:open-trust-config targeting linux-box (must preventDefault to avoid double-open)
  const trustEv = new FakeCustomEvent('avalon:open-trust-config', { detail: { focusNodeId: 'linux-box' }, cancelable: true });
  ctx.dispatchEvent(trustEv);
  await new Promise(r => setTimeout(r, 0));
  const focusedRow = idMap.get('pair-nodes-list').children.find(r => r.dataset.nodeId === 'linux-box');

  // Test pingNode formal export
  const pingRes = await ctx.avalonPairing.pingNode('linux-box');
  const invalidResponses = [
    null, {}, ...['dispatched', 'pending', 'failed', 'rejected', 'timeout'].map(status => ({...validPong, status})),
    {...validPong, node_id:'win-local'}, {...validPong, reply:{pong:true, node_id:'other'}},
    {...validPong, reply:{pong:false, node_id:'linux-box'}}, {...validPong, verified_signature:false},
    {...validPong, routed:'local'}, {...validPong, receipt:null}, {...validPong, ok:false},
    {...validPong, receipt:{...validPong.receipt, node_id:'other'}},
    {...validPong, receipt:{...validPong.receipt, envelope_id:'other'}},
  ];
  const refused = [];
  for (pingResponse of invalidResponses) refused.push(await ctx.avalonPairing.pingNode('linux-box'));
  pingResponse = validPong;
  const attempted = pingCalls.length;
  for (const id of ['auto','AUTO','win-local','..','a/b','/bad']) refused.push(await ctx.avalonPairing.pingNode(id));
  const guarded = attempted === pingCalls.length && refused.length > 0 &&
    refused.every(r => !r.ok && !('latency_ms' in r) && !('rtt_ms' in r));

  // Test SAS verification gate: join -> disabled before verify -> wrong digits blocked -> check enables & confirms
  idMap.get('pair-join-code').value = '482917';
  await idMap.get('pair-join-form').dispatchEvent({ type: 'submit', preventDefault() {} });
  await new Promise(r => setTimeout(r, 0));
  const disabledBeforeVerify = idMap.get('pair-confirm-btn').disabled;
  const sasTiles = idMap.get('pair-sas-visual-grid').children.map(c => ({ id: c.dataset.sasToken, tone: c.dataset.tone }));

  // Wrong digits must stay disabled
  idMap.get('pair-sas-confirm-input').value = '999999';
  idMap.get('pair-sas-confirm-input').dispatchEvent({ type: 'input', target: idMap.get('pair-sas-confirm-input') });
  const disabledWrongDigits = idMap.get('pair-confirm-btn').disabled;

  // Matching digits enable confirm
  idMap.get('pair-sas-confirm-input').value = '482917';
  idMap.get('pair-sas-confirm-input').dispatchEvent({ type: 'input', target: idMap.get('pair-sas-confirm-input') });
  const disabledMatchingDigits = idMap.get('pair-confirm-btn').disabled;
  idMap.get('pair-confirm-btn').click();
  await new Promise(r => setTimeout(r, 0));

  // Desktop prefs UI checks
  await ctx.avalonDesktopPrefs.refresh();
  const prefsVisibleInShell = !idMap.get('appearance-desktop-prefs').hidden;
  await ctx.avalonDesktopPrefs.updatePrefs({ close_to_tray: true });
  const afterToggle = ctx.avalonDesktopPrefs.getPrefs();
  if (tauriPrefsCb) tauriPrefsCb({ payload: { island_enabled: true, island_quiet_mode: false, close_to_tray: true, auto_launch_island_on_minimize: true } });
  const afterEvent = ctx.avalonDesktopPrefs.getPrefs();

  console.log(JSON.stringify({
    lexiconLen: ui.SAS_VISUAL_LEXICON.length,
    lexiconIcons: ui.SAS_VISUAL_LEXICON.map(x => x.icon),
    lexiconIds: ui.SAS_VISUAL_LEXICON.map(x => x.id),
    localHiddenIsNull: localHidden === null,
    remoteShownClass: remoteShown ? remoteShown.className : '',
    trustEvPrevented: trustEv.defaultPrevented,
    focusedRowHighlighted: Boolean(focusedRow && focusedRow.classList.contains('is-focused-target')),
    focusedRowScrolled: Boolean(focusedRow && focusedRow.scrolledIntoView),
    pingRes,
    guarded,
    disabledBeforeVerify,
    disabledWrongDigits,
    disabledMatchingDigits,
    sasTiles,
    confirmCalls,
    nativeVersion: ctx.__AVALON_NATIVE__?.info?.version,
    prefsVisibleInShell,
    afterToggle,
    afterEvent,
    islandBtnLabelAfterEvent: idMap.get('desktop-pref-island-btn').textContent,
  }));
}
run().catch(e => { console.error(e); process.exit(1); });
"""
            proc = subprocess.run(
                ["node", "-e", vm_script, str(WEB_DIR)],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            out = json.loads(proc.stdout)
            self.assertEqual(out["lexiconLen"], 32)
            self.assertEqual(len(set(out["lexiconIds"])), 32)
            self.assertEqual(len(set(out["lexiconIcons"])), 32)
            for ico in out["lexiconIcons"]:
                self.assertIn(ico, sprite_ids, f"SAS lexicon icon {ico} missing from tabler-sprite.svg")
            self.assertTrue(out["localHiddenIsNull"])
            self.assertIn("tone-ts", out["remoteShownClass"])
            self.assertTrue(out["trustEvPrevented"])
            self.assertTrue(out["focusedRowHighlighted"])
            self.assertRegex(app_js, r"addEventListener\('avalon:run-diagnostics',\s*ev\s*=>\s*\{\s*if\s*\(typeof ev\?\.preventDefault === 'function'\)\s*ev\.preventDefault\(\);")
            self.assertIn("new CustomEvent('avalon:diagnostics-result'", app_js)
            self.assertTrue(out["focusedRowScrolled"])
            self.assertTrue(out["pingRes"]["ok"])
            self.assertEqual(out["pingRes"]["latency_ms"], 17)
            self.assertTrue(out["guarded"])
            self.assertTrue(out["pingRes"]["verified_signature"])
            self.assertTrue(out["disabledBeforeVerify"])
            self.assertTrue(out["disabledWrongDigits"])
            self.assertFalse(out["disabledMatchingDigits"])
            self.assertEqual(
                out["sasTiles"],
                [
                    {"id": "star", "tone": "gold"},
                    {"id": "compass", "tone": "cyan"},
                    {"id": "seal", "tone": "emerald"},
                    {"id": "scroll", "tone": "violet"},
                ],
            )
            self.assertEqual(len(out["confirmCalls"]), 1)
            self.assertEqual(out["confirmCalls"][0]["sas_code"], "482-917")
            self.assertEqual(out["nativeVersion"], "3.5.4")
            self.assertTrue(out["prefsVisibleInShell"])
            self.assertTrue(out["afterToggle"]["close_to_tray"])
            self.assertTrue(out["afterEvent"]["island_enabled"])
            self.assertFalse(out["afterEvent"]["island_quiet_mode"])
            self.assertEqual(out["islandBtnLabelAfterEvent"], "隐藏灵动岛")


if __name__ == "__main__":
    unittest.main()
