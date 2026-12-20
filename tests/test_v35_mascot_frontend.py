"""Avalon v3.5 Wave B frontend mascot, interactive star-ring topology, and Dynamic Island tests.

Verifies via Node VM and static security/aesthetic gates:
1. Strict-CSP 0-violation scan, 0-emoji scan, and syntax check on all owned files.
2. 25-sprite 3D Saber asset catalog, AvalonAssetUrl ?v=<sha256[:10]> cache-busting, live2d-bridge
   indexing & cache invalidation, on-demand 5-sprite form preloading, 5-form paws mapping & graceful
   fallback chain (expression -> neutral, form paws -> knight paws -> SVG).
3. Continuous spring-damped gaze tracking (+-12px deadzone, +-3.5deg clamp, head/paws differential),
   Head-Pat click interaction (non-focus-stealing, 2.8s 5-form speech bubble, 3-pat easter egg),
   form stardust transition, sync pulse state, reduced-motion hot reset, and hidden/blur 0-rAF idle.
4. Interactive star-ring topology (Hero / Sidebar / Orbit node hit-testing, 1-hop Focus & Isolate,
   4-tier RTT color-temperature mapping, directional data pulses, actionable node popover with 3
   quick actions, keyboard access) and window.AvalonMotion closed-form spring bus (<300ms budget).
5. Dynamic Island double-rAF island_renderer_ready Tauri handshake, get_desktop_prefs /
   set_desktop_prefs / set_island_ignore_cursor IPC alignment, quiet collapsed mode, 5 high-value
   event 3.6s pulse filtering, 200ms/320ms hover debounce, double-click focus main, and retired
   saber-pet O(1) short-circuit.
"""
from __future__ import annotations

import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
WEB_DIR = REPO_ROOT / "web"

OWNED_FRONTEND_FILES = (
    "v35-mascot.css",
    "composer-mascot.js",
    "star-ring-canvas.js",
    "sanctuary-commander.js",
    "saber-stage.js",
    "saber-pet.js",
    "dynamic-island.js",
    "live2d-bridge.js",
)

CSP_HAZARD_RE = re.compile(
    r"\.style\.|\bstyle\s*=|\.(?:innerHTML|outerHTML)\b|insertAdjacentHTML\s*\(|\beval\s*\(|new\s+Function\s*\("
    r"|setAttribute\s*\(\s*['\"]style['\"]|\bcssText\b|\bcreateContextualFragment\b|\bdocument\.write(?:ln)?\s*\(|javascript\s*:",
    re.I,
)

EMOJI_RE = re.compile(
    "["
    "\U0001F300-\U0001F6FF"
    "\U0001F900-\U0001FAFF"
    "\u2600-\u26FF"
    "\u2702-\u270D"
    "\u2728"
    "\u274C\u274E"
    "\u2753-\u2757"
    "\u2763-\u2764"
    "\u2B50\u2B55"
    "\uFE0F"
    "]"
)


def _strip_comments(text: str, suffix: str) -> str:
    if suffix == ".css":
        return re.sub(r"/\*[\s\S]*?\*/", " ", text)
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


def _run_node(script: str, *args: str) -> dict:
    proc = subprocess.run(
        ["node", "-e", script, *args],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(f"Node VM failed (rc={proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
    return json.loads(proc.stdout)


class V35MascotFrontendTests(unittest.TestCase):
    def test_01_owned_files_strict_csp_syntax_and_emoji(self) -> None:
        for rel_name in OWNED_FRONTEND_FILES:
            path = WEB_DIR / rel_name
            self.assertTrue(path.is_file(), f"Missing owned frontend file: {rel_name}")
            raw = path.read_text(encoding="utf-8")
            stripped = _strip_comments(raw, path.suffix.lower())

            m_csp = CSP_HAZARD_RE.search(stripped)
            self.assertIsNone(m_csp, f"Strict-CSP violation in web/{rel_name}: {m_csp.group(0) if m_csp else ''}")
            m_emoji = EMOJI_RE.search(stripped)
            self.assertIsNone(m_emoji, f"UI emoji detected in web/{rel_name}: {m_emoji.group(0) if m_emoji else ''}")

            if path.suffix == ".js" and shutil.which("node"):
                chk = subprocess.run(["node", "--check", str(path)], capture_output=True, text=True, check=False)
                self.assertEqual(chk.returncode, 0, f"node --check failed on web/{rel_name}: {chk.stderr}")

        css_text = (WEB_DIR / "v35-mascot.css").read_text(encoding="utf-8")
        self.assertEqual(css_text.count("{"), css_text.count("}"), "Unbalanced braces in web/v35-mascot.css")
        self.assertLessEqual(
            len(css_text.splitlines()),
            350,
            f"web/v35-mascot.css must stay <= 350 lines (got {len(css_text.splitlines())})",
        )
        self.assertIn("@media (prefers-reduced-motion: reduce)", css_text)

        # Verify saber-stage.js pragmatic split (net slimming >= 2,000 lines from 6,544L)
        stage_text = (WEB_DIR / "saber-stage.js").read_text(encoding="utf-8")
        self.assertLessEqual(
            len(stage_text.splitlines()),
            4500,
            f"web/saber-stage.js must shed >= 2,000 lines (got {len(stage_text.splitlines())})",
        )
        self.assertIn("window.AvalonStarRing", (WEB_DIR / "star-ring-canvas.js").read_text(encoding="utf-8"))
        self.assertIn("window.AvalonSanctuaryCommander", (WEB_DIR / "sanctuary-commander.js").read_text(encoding="utf-8"))
        self.assertNotIn("LayeredRig", stage_text)

    def test_02_25_assets_versioning_lazy_preload_paws_mapping_and_fallback(self) -> None:
        if not shutil.which("node"):
            self.skipTest("Node unavailable")

        script = r"""
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const webDir = process.argv[1];

const FORMS = ['knight', 'scholar', 'traveler', 'explorer', 'poet'];
const EXPS = ['neutral', 'blink', 'happy', 'thinking'];
const manifestItems = [];
let hashCounter = 1000;
for (const f of FORMS) {
  for (const e of EXPS) {
    const u = e === 'neutral'
      ? `/brand/mascot/saber-mascot-${f}.webp`
      : `/brand/mascot/saber-mascot-${f}-${e}.webp`;
    const hex = (hashCounter++).toString(16).padStart(64, 'a');
    manifestItems.push({ web_url: u, available: true, sha256: hex, form: f, expression: e });
  }
  const pawsUrl = f === 'knight'
    ? '/brand/mascot/saber-mascot-paws.webp'
    : `/brand/mascot/saber-mascot-paws-${f}.webp`;
  const hex = (hashCounter++).toString(16).padStart(64, 'b');
  manifestItems.push({ web_url: pawsUrl, available: true, sha256: hex, form: f, expression: 'paws' });
}

let currentManifest = { mascot_assets: manifestItems };
const loadedUrls = [];

function makeNode(tag) {
  const listeners = new Map();
  const node = {
    tagName: String(tag || 'DIV').toUpperCase(),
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
    removeAttribute(k) { delete this.attributes[k]; },
    addEventListener(t, fn) { const a = listeners.get(t) || []; a.push(fn); listeners.set(t, a); },
    removeEventListener() {},
    dispatchEvent(ev) {
      const event = ev || { type: '' };
      if (!event.preventDefault) event.preventDefault = () => {};
      if (!event.stopPropagation) event.stopPropagation = () => {};
      for (const fn of (listeners.get(event.type) || [])) fn(event);
    },
    closest: () => null,
    contains(t) { return t === this || this.children.some(c => c.contains?.(t)); },
    getBoundingClientRect() { return { left: 320, top: 480, width: 112, height: 84 }; },
    animate() { return { cancel() {} }; },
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
  return node;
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
    loadedUrls.push(val);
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

const pendingTimers = [];
let timerSeq = 1;
function flushTimers() {
  while (pendingTimers.length) {
    const fn = pendingTimers.shift();
    if (typeof fn === 'function') fn();
  }
}

const ctx = {
  window: null,
  document: doc,
  URL,
  Element: Object,
  Image: FakeImage,
  CustomEvent: class CustomEvent { constructor(type, init) { this.type = type; this.detail = init?.detail; } },
  fetch: async () => ({ ok: true, json: async () => currentManifest }),
  localStorage: { getItem: () => 'knight', setItem() {} },
  matchMedia: () => ({ matches: true, addEventListener() {} }),
  performance: { now: () => 1000 },
  requestAnimationFrame: () => 0,
  cancelAnimationFrame() {},
  setTimeout: fn => { pendingTimers.push(fn); return timerSeq++; },
  clearTimeout() {},
  addEventListener() {},
  dispatchEvent() {},
  console, Object, Array, String, Number, Boolean, Math, Set, Map, Promise, RegExp, Date,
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

  const allCatalog = ctx.AvalonAssetManifest.getAllMascotUrls();
  const versionedAll = allCatalog.map(u => ctx.AvalonAssetUrl(u));
  const initialLoadedCount = loadedUrls.length;
  const backImg = findByClass(composeHost, 'cm-3d-back-img');
  const pawsImg = findByClass(composeHost, 'cm-3d-paws-img');

  const formSnapshots = {};
  for (const f of FORMS) {
    flushTimers();
    ctx.avalonComposerMascot.setTelemetry({ me: { is_owner: true } }, { id: 'idle', label: '待机', detail: '' });
    ctx.avalonComposerMascot.setForm(f, { fromStage: true });
    const neutralSrc = backImg.getAttribute('src');
    const pawsSrc = pawsImg.getAttribute('src');
    ctx.avalonComposerMascot.setTelemetry({ me: { is_owner: true } }, { id: 'thinking', label: '思考', detail: '' });
    const thinkingSrc = backImg.getAttribute('src');
    ctx.avalonComposerMascot.triggerCheer();
    const happySrc = backImg.getAttribute('src');
    const blinkRaw = ctx.avalonComposerMascot.resolve3dBackUrl(f, 'idle', true);
    formSnapshots[f] = { neutralSrc, thinkingSrc, happySrc, pawsSrc, blinkRaw };
  }
  flushTimers();

  // Test cache-busting refresh on poet neutral sha256 update
  const poetItem = manifestItems.find(m => m.web_url.endsWith('saber-mascot-poet.webp'));
  poetItem.sha256 = 'deadbeef0123456789abcdef0123456789abcdef0123456789abcdef01234567';
  await ctx.avalonComposerMascot.refreshAssets();
  const poetRefreshed = ctx.AvalonAssetUrl('/brand/mascot/saber-mascot-poet.webp');

  // Test graceful fallback 1: poet-thinking fails -> stays 3d using poet neutral
  ctx.avalonComposerMascot.setForm('poet', { fromStage: true });
  ctx.avalonComposerMascot.setTelemetry({ me: { is_owner: true } }, { id: 'thinking', label: '思考', detail: '' });
  // Simulate cheer off by checking direct thinking fallback after error
  backImg.dataset.rawUrl = '/brand/mascot/saber-mascot-poet-thinking.webp';
  backImg.dispatchEvent({ type: 'error' });
  const afterThinkingErr = {
    renderer: ctx.avalonComposerMascot.getRendererMode(),
    resolvedThinking: ctx.avalonComposerMascot.resolve3dBackUrl('poet', 'thinking', false),
  };

  // Test graceful fallback 2: paws-poet fails -> degrades to default saber-mascot-paws.webp while staying 3d
  pawsImg.dataset.rawUrl = '/brand/mascot/saber-mascot-paws-poet.webp';
  pawsImg.dispatchEvent({ type: 'error' });
  const afterPoetPawsErr = {
    renderer: ctx.avalonComposerMascot.getRendererMode(),
    pawsSrc: pawsImg.getAttribute('src'),
  };

  // Test graceful fallback 3: default knight paws fails -> degrades to svg
  pawsImg.dataset.rawUrl = '/brand/mascot/saber-mascot-paws.webp';
  pawsImg.dispatchEvent({ type: 'error' });
  const afterDefaultPawsErr = {
    renderer: ctx.avalonComposerMascot.getRendererMode(),
  };

  console.log(JSON.stringify({
    catalogCount: allCatalog.length,
    mascot3dKeysCount: Object.keys(ctx.avalonComposerMascot.get3dUrls()).length,
    allVersionedHaveV: versionedAll.every(u => /\?v=[0-9a-f]{10}$/.test(u)),
    initialLoadedCount,
    totalLoadedAfterAllForms: loadedUrls.length,
    formSnapshots,
    poetRefreshed,
    afterThinkingErr,
    afterPoetPawsErr,
    afterDefaultPawsErr,
  }));
}
run().catch(e => { console.error(e); process.exit(1); });
"""
        out = _run_node(script, str(WEB_DIR))
        self.assertEqual(out["catalogCount"], 25)
        self.assertEqual(out["mascot3dKeysCount"], 25)
        self.assertTrue(out["allVersionedHaveV"])
        # On-demand preload: initial boot loads only active form (knight) = 5 sprites
        self.assertEqual(out["initialLoadedCount"], 5)
        # After visiting all 5 forms, all 25 unique sprites loaded lazily
        self.assertGreaterEqual(out["totalLoadedAfterAllForms"], 25)

        for form in ("knight", "scholar", "traveler", "explorer", "poet"):
            snap = out["formSnapshots"][form]
            self.assertIn(f"saber-mascot-{form}.webp?v=", snap["neutralSrc"])
            self.assertIn(f"saber-mascot-{form}-thinking.webp?v=", snap["thinkingSrc"])
            self.assertIn(f"saber-mascot-{form}-happy.webp?v=", snap["happySrc"])
            self.assertEqual(snap["blinkRaw"], f"/brand/mascot/saber-mascot-{form}-blink.webp")
            expected_paws = "saber-mascot-paws.webp?v=" if form == "knight" else f"saber-mascot-paws-{form}.webp?v="
            self.assertIn(expected_paws, snap["pawsSrc"])

        self.assertEqual(out["poetRefreshed"], "/brand/mascot/saber-mascot-poet.webp?v=deadbeef01")
        self.assertEqual(out["afterThinkingErr"]["renderer"], "3d")
        self.assertEqual(out["afterThinkingErr"]["resolvedThinking"], "/brand/mascot/saber-mascot-poet.webp")
        self.assertEqual(out["afterPoetPawsErr"]["renderer"], "3d")
        self.assertIn("saber-mascot-paws.webp?v=", out["afterPoetPawsErr"]["pawsSrc"])
        self.assertEqual(out["afterDefaultPawsErr"]["renderer"], "svg")

    def test_03_continuous_damped_gaze_head_pat_and_reduced_motion_lifecycle(self) -> None:
        if not shutil.which("node"):
            self.skipTest("Node unavailable")

        script = r"""
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const webDir = process.argv[1];

let rafIdSeq = 0;
const rafQueue = new Map();
const winListeners = new Map();
const docListeners = new Map();
const rmListeners = [];
let reducedMatches = false;
let fakeNow = 1000;
const dispatchedEvents = [];
const backStageAnims = [];
const pawsRigAnims = [];
let backKeyframeUpdates = 0;
let pawsKeyframeUpdates = 0;
let animCancels = 0;

function makeNode(tag) {
  const listeners = new Map();
  const node = {
    tagName: String(tag || 'DIV').toUpperCase(),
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
    removeAttribute(k) { delete this.attributes[k]; },
    addEventListener(t, fn) { const a = listeners.get(t) || []; a.push(fn); listeners.set(t, a); },
    removeEventListener() {},
    dispatchEvent(ev) {
      const event = ev || { type: '' };
      if (!event.preventDefault) event.preventDefault = () => { event.defaultPrevented = true; };
      if (!event.stopPropagation) event.stopPropagation = () => {};
      for (const fn of (listeners.get(event.type) || [])) fn(event);
      return event;
    },
    closest: () => null,
    contains(t) { return t === this || this.children.some(c => c.contains?.(t)); },
    getBoundingClientRect() { return { left: 400, top: 500, width: 112, height: 84 }; },
    animate(kf, opts) {
      const isBack = this.className.includes('cm-3d-back-stage');
      const isPaws = this.className.includes('cm-3d-paws-rig');
      if (isBack) backStageAnims.push({ kf, opts });
      if (isPaws) pawsRigAnims.push({ kf, opts });
      return {
        currentTime: 0,
        effect: {
          setKeyframes(nextKf) {
            if (isBack) backKeyframeUpdates++;
            if (isPaws) pawsKeyframeUpdates++;
            return nextKf;
          },
        },
        play() {},
        cancel() { animCancels++; },
      };
    },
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
  return node;
}

function findByClass(root, cls) {
  if (String(root.className || '').split(/\s+/).includes(cls)) return root;
  for (const ch of root.children || []) {
    const hit = findByClass(ch, cls);
    if (hit) return hit;
  }
  return null;
}

const composeHost = makeNode('section');
composeHost.append(makeNode('form'));
const bodyInput = makeNode('textarea');
const doc = {
  readyState: 'complete',
  hidden: false,
  documentElement: makeNode('html'),
  createElement: tag => makeNode(tag),
  createElementNS: (_ns, tag) => makeNode(tag),
  getElementById: id => (id === 'body' ? bodyInput : null),
  querySelector: sel => (sel === '#thread-view .compose' ? composeHost : null),
  addEventListener(t, fn) { const a = docListeners.get(t) || []; a.push(fn); docListeners.set(t, a); },
};

const ctx = {
  window: null,
  document: doc,
  URL,
  Element: Object,
  CustomEvent: class CustomEvent { constructor(type, init) { this.type = type; this.detail = init?.detail; } },
  localStorage: { getItem: () => 'scholar', setItem() {} },
  matchMedia: () => ({
    get matches() { return reducedMatches; },
    addEventListener(_t, fn) { rmListeners.push(fn); },
  }),
  performance: { now: () => fakeNow },
  requestAnimationFrame: fn => { const id = ++rafIdSeq; rafQueue.set(id, fn); return id; },
  cancelAnimationFrame: id => { rafQueue.delete(id); },
  setTimeout: () => 1,
  clearTimeout() {},
  addEventListener(t, fn) { const a = winListeners.get(t) || []; a.push(fn); winListeners.set(t, a); },
  dispatchEvent(ev) {
    dispatchedEvents.push({ type: ev.type, detail: ev.detail });
    for (const fn of (winListeners.get(ev.type) || [])) fn(ev);
  },
  console, Object, Array, String, Number, Boolean, Math, Set, Map, Promise, Date,
};
ctx.window = ctx;
ctx.globalThis = ctx;
ctx.location = { href: 'http://127.0.0.1:8080/' };
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(path.join(webDir, 'composer-mascot.js'), 'utf8'), ctx);

function stepRaf(frames = 12) {
  for (let i = 0; i < frames; i++) {
    fakeNow += 16;
    const entries = [...rafQueue.entries()];
    rafQueue.clear();
    for (const [, fn] of entries) fn(fakeNow);
  }
}

// 1. Deadzone check (+-12px)
const dzInside = ctx.avalonComposerMascot.applyDeadzone(8);
const dzOutside = ctx.avalonComposerMascot.applyDeadzone(32);

// 2. Continuous spring gaze far to top-right -> yaw clamped <= 3.5deg, persistent single WAAPI slot
for (const fn of (winListeners.get('pointermove') || [])) {
  fn({ clientX: 1600, clientY: 100 });
}
stepRaf(18);
const gazeFar = ctx.avalonComposerMascot.getGazeState();

// Let spring settle completely -> must reach 0 rAF and 0 additional WAAPI allocations when idle
stepRaf(80);
const rafAfterSettle = rafQueue.size;
const animCountBeforeIdle = backStageAnims.length + pawsRigAnims.length;
const kfBeforeIdle = backKeyframeUpdates + pawsKeyframeUpdates;
stepRaf(20);
const animCountAfterIdle = backStageAnims.length + pawsRigAnims.length;
const kfAfterIdle = backKeyframeUpdates + pawsKeyframeUpdates;
const rafAfterIdle = rafQueue.size;

// Tiny jitter inside threshold must NOT allocate any new WAAPI animations
for (const fn of (winListeners.get('pointermove') || [])) {
  fn({ clientX: 1602, clientY: 101 });
}
stepRaf(12);
const animCountAfterTinyJitter = backStageAnims.length + pawsRigAnims.length;
const gazeConfig = ctx.avalonComposerMascot.getGazeConfig();

// 3. Head-Pat click preserves focus (pointerdown preventDefault) + 3-pat easter egg
const triggerBtn = findByClass(composeHost, 'composer-mascot-trigger');
const menuBadge = findByClass(composeHost, 'cm-menu-badge');
const patBubble = findByClass(composeHost, 'cm-pat-bubble');
const popover = findByClass(composeHost, 'composer-mascot-popover');

const pdEv = triggerBtn.dispatchEvent({ type: 'pointerdown', button: 0 });
const pat1 = ctx.avalonComposerMascot.triggerHeadPat(null, 5000);
const pat2 = ctx.avalonComposerMascot.triggerHeadPat(null, 5400);
const pat3 = ctx.avalonComposerMascot.triggerHeadPat(null, 5800);
const bubbleAfterPat3 = {
  hidden: patBubble.hidden,
  easter: patBubble.dataset.easter,
  text: patBubble.children[0].textContent,
  stateAfterPat3: ctx.avalonComposerMascot.getState(),
  penguinBadgeAttr: composeHost.children[0].dataset.cheerPenguin,
};

// 4. Menu badge opens popover cleanly (separate from Head-Pat)
const popHiddenBefore = popover.hidden;
menuBadge.dispatchEvent({ type: 'click' });
const popHiddenAfterBadge = popover.hidden;

// 5. Cross-machine sync pulse event
ctx.dispatchEvent(new ctx.CustomEvent('avalon:sync-pulse', { detail: { nodeId: 'linux-node' } }));
const syncPulseAttr = composeHost.children[0].dataset.syncPulse;

// 6. Blur / hidden -> 0 rAF idle
for (const fn of (winListeners.get('blur') || [])) fn();
const rafAfterBlur = rafQueue.size;
for (const fn of (winListeners.get('pointermove') || [])) fn({ clientX: 900, clientY: 200 });
const rafWhileBlurred = rafQueue.size;

// 7. Restore focus then dynamically enable prefers-reduced-motion -> instant zero reset
for (const fn of (winListeners.get('focus') || [])) fn();
reducedMatches = true;
for (const fn of rmListeners) fn({ matches: true });
const gazeAfterReduced = ctx.avalonComposerMascot.getGazeState();
const rafAfterReduced = rafQueue.size;

console.log(JSON.stringify({
  dzInside,
  dzOutside,
  gazeFar,
  gazeConfig,
  backStageAnimCount: backStageAnims.length,
  pawsRigAnimCount: pawsRigAnims.length,
  backKeyframeUpdates,
  pawsKeyframeUpdates,
  rafAfterSettle,
  rafAfterIdle,
  idleAnimDelta: animCountAfterIdle - animCountBeforeIdle,
  idleKfDelta: kfAfterIdle - kfBeforeIdle,
  tinyJitterAnimDelta: animCountAfterTinyJitter - animCountBeforeIdle,
  pointerDownPrevented: Boolean(pdEv.defaultPrevented),
  pat1,
  pat2,
  pat3,
  bubbleAfterPat3,
  popHiddenBefore,
  popHiddenAfterBadge,
  syncPulseAttr,
  rafAfterBlur,
  rafWhileBlurred,
  gazeAfterReduced,
  rafAfterReduced,
  animCancels,
  patEvents: dispatchedEvents.filter(e => e.type === 'avalon:mascot-pat').length,
}));
"""
        out = _run_node(script, str(WEB_DIR))
        self.assertEqual(out["dzInside"], 0)
        self.assertEqual(out["dzOutside"], 20)
        self.assertGreater(out["gazeFar"]["yaw"], 0.5)
        self.assertLessEqual(abs(out["gazeFar"]["yaw"]), 3.5)
        # Persistent KeyframeEffect slot: exactly 1 allocation per layer (zero 120 anim/s storm)
        self.assertEqual(out["backStageAnimCount"], 1)
        self.assertEqual(out["pawsRigAnimCount"], 1)
        self.assertGreaterEqual(out["backKeyframeUpdates"], 1)
        self.assertLess(out["backKeyframeUpdates"], 12)
        self.assertEqual(out["rafAfterSettle"], 0)
        self.assertEqual(out["rafAfterIdle"], 0)
        self.assertEqual(out["idleAnimDelta"], 0)
        self.assertEqual(out["idleKfDelta"], 0)
        self.assertEqual(out["tinyJitterAnimDelta"], 0)
        self.assertGreaterEqual(out["gazeConfig"]["intervalMs"], 65)
        self.assertAlmostEqual(out["gazeConfig"]["posThresholdPx"], 0.25)
        self.assertAlmostEqual(out["gazeConfig"]["yawThresholdDeg"], 0.15)
        self.assertTrue(out["pointerDownPrevented"])
        self.assertFalse(out["pat1"]["isEasterEgg"])
        self.assertFalse(out["pat2"]["isEasterEgg"])
        self.assertTrue(out["pat3"]["isEasterEgg"])
        self.assertEqual(out["pat3"]["form"], "scholar")
        self.assertFalse(out["bubbleAfterPat3"]["hidden"])
        self.assertEqual(out["bubbleAfterPat3"]["easter"], "1")
        self.assertIn("学者", out["bubbleAfterPat3"]["text"])
        self.assertEqual(out["bubbleAfterPat3"]["stateAfterPat3"], "success")
        self.assertEqual(out["bubbleAfterPat3"]["penguinBadgeAttr"], "1")
        self.assertTrue(out["popHiddenBefore"])
        self.assertFalse(out["popHiddenAfterBadge"])
        self.assertEqual(out["syncPulseAttr"], "1")
        self.assertEqual(out["rafAfterBlur"], 0)
        self.assertEqual(out["rafWhileBlurred"], 0)
        self.assertEqual(out["gazeAfterReduced"]["yaw"], 0)
        self.assertEqual(out["gazeAfterReduced"]["tx"], 0)
        self.assertEqual(out["gazeAfterReduced"]["ty"], 0)
        self.assertEqual(out["rafAfterReduced"], 0)
        self.assertGreater(out["animCancels"], 0)
        self.assertEqual(out["patEvents"], 3)

    def test_04_star_ring_hit_testing_rtt_palette_popover_and_avalon_motion(self) -> None:
        if not shutil.which("node"):
            self.skipTest("Node unavailable")

        script = r"""
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const webDir = process.argv[1];

const idMap = new Map();
const dispatchedEvents = [];
const fetchCalls = [];
let pairingOpenPayload = null;

function make2dCtx() {
  return {
    save() {}, restore() {}, setTransform() {}, clearRect() {}, translate() {}, rotate() {}, scale() {},
    beginPath() {}, arc() {}, ellipse() {}, roundRect() {}, rect() {}, fillRect() {}, fillText() {},
    measureText: s => ({ width: String(s || '').length * 6 }),
    moveTo() {}, lineTo() {}, quadraticCurveTo() {}, bezierCurveTo() {}, closePath() {}, stroke() {}, fill() {}, setLineDash() {},
    createRadialGradient() { return { addColorStop() {} }; },
    createLinearGradient() { return { addColorStop() {} }; },
    fillStyle: '', strokeStyle: '', lineWidth: 1, lineCap: 'butt', globalAlpha: 1, font: '', textAlign: '', textBaseline: '',
  };
}

function makeEl(tag, id = '') {
  const listeners = new Map();
  const node = {
    tagName: String(tag || 'DIV').toUpperCase(),
    _id: '',
    className: '',
    textContent: '',
    value: '',
    hidden: false,
    disabled: false,
    width: 184,
    height: 184,
    children: [],
    parentElement: null,
    parentNode: null,
    dataset: {},
    attributes: {},
    isConnected: true,
    classList: { add() {}, remove() {}, toggle() {}, contains: () => false },
    get id() { return this._id; },
    set id(v) { this._id = v; if (v) idMap.set(v, this); },
    get childElementCount() { return this.children.length; },
    get firstChild() { return this.children[0] || null; },
    setAttribute(k, v) { this.attributes[k] = String(v); },
    getAttribute(k) { return this.attributes[k] ?? null; },
    removeAttribute(k) { delete this.attributes[k]; },
    addEventListener(t, fn) { const a = listeners.get(t) || []; a.push(fn); listeners.set(t, a); },
    removeEventListener() {},
    dispatchEvent(ev) {
      const event = ev || { type: '' };
      if (!event.preventDefault) event.preventDefault = () => {};
      if (!event.stopPropagation) event.stopPropagation = () => {};
      for (const fn of (listeners.get(event.type) || [])) fn(event);
    },
    click() { this.dispatchEvent({ type: 'click' }); },
    focus() {},
    closest: () => null,
    contains(t) { return t === this || this.children.some(c => c.contains?.(t)); },
    getBoundingClientRect() { return { left: 0, top: 0, width: this.width || 184, height: this.height || 184 }; },
    getContext(kind) { return kind === '2d' ? make2dCtx() : null; },
    animate() { return { cancel() {} }; },
    querySelector(sel) {
      if (sel === 'span') return this.children.find(c => c.tagName === 'SPAN') || null;
      return null;
    },
    querySelectorAll: () => [],
    append(...items) {
      for (const n of items) if (n) { n.parentElement = this; n.parentNode = this; this.children.push(n); }
    },
    insertBefore(n) { this.append(n); return n; },
    replaceChildren(...items) { this.children = []; this.append(...items); },
    replaceWith() {},
    remove() {
      if (this.parentNode) {
        const i = this.parentNode.children.indexOf(this);
        if (i >= 0) this.parentNode.children.splice(i, 1);
      }
    },
  };
  if (id) node.id = id;
  return node;
}

const layoutEl = makeEl('div');
layoutEl.className = 'layout';
const stageAside = makeEl('aside', 'sanctuary-stage');
const heroRing = makeEl('div', 'hero-star-ring');
const heroStage = makeEl('button', 'hero-star-ring-stage');
const heroCanvas = makeEl('canvas', 'hero-star-ring-canvas');
heroStage.append(heroCanvas);
heroRing.append(heroStage);
const sidebarBtn = makeEl('button', 'sidebar-star-ring');
const sidebarCanvas = makeEl('canvas', 'sidebar-star-ring-canvas');
sidebarCanvas.width = 184;
sidebarCanvas.height = 94;
sidebarBtn.append(sidebarCanvas);
const bodyEl = makeEl('body');

const doc = {
  readyState: 'complete',
  hidden: false,
  body: bodyEl,
  documentElement: makeEl('html'),
  createElement: tag => makeEl(tag),
  createElementNS: (_ns, tag) => makeEl(tag),
  getElementById: id => idMap.get(id) || null,
  querySelector: sel => (sel === '.layout' ? layoutEl : null),
  querySelectorAll: () => [],
  addEventListener() {},
  removeEventListener() {},
};

const winListeners = new Map();
const traceBuilds = [];
const pingNodeCalls = [];
const ctx = {
  window: null,
  document: doc,
  URL,
  Element: Object,
  Option: class { constructor(t, v) { this.tagName = 'OPTION'; this.textContent = t; this.value = v; } },
  CustomEvent: class CustomEvent { constructor(type, init) { this.type = type; this.detail = init?.detail; this.cancelable = Boolean(init?.cancelable); this.defaultPrevented = false; } preventDefault() { this.defaultPrevented = true; } },
  fetch: async url => {
    fetchCalls.push(url);
    return {
      ok: true,
      json: async () => ({
        summary_zh: 'Tailscale 直连畅通',
        overall_status: 'healthy',
        peers: [{ node_id: 'linux-peer', route_kind: 'tailscale_direct', ewma_rtt_ms: 19 }],
      }),
    };
  },
  avalonPairing: {
    open: payload => { pairingOpenPayload = payload; },
    pingNode: async nodeId => { pingNodeCalls.push(nodeId); return { rtt_ms: 44, active_transport: 'tailscale_direct' }; },
  },
  avalonV35Ui: {
    buildExecutionTraceDetails: (steps, opts) => {
      traceBuilds.push({ steps, opts });
      const d = makeEl('details');
      d.className = 'v35-trace-details';
      return d;
    },
    buildRouteProvenanceBadge: () => null,
  },
  performance: { now: () => 2000 },
  localStorage: { getItem: () => null, setItem() {} },
  matchMedia: () => ({ matches: true, addEventListener() {}, removeEventListener() {} }),
  ResizeObserver: class { observe() {} disconnect() {} },
  IntersectionObserver: class { observe() {} disconnect() {} },
  requestAnimationFrame: () => 0,
  cancelAnimationFrame() {},
  setTimeout: () => 0,
  clearTimeout() {},
  addEventListener(t, fn) { const a = winListeners.get(t) || []; a.push(fn); winListeners.set(t, a); },
  removeEventListener(t, fn) {
    const a = winListeners.get(t);
    if (!a) return;
    const idx = a.indexOf(fn);
    if (idx >= 0) a.splice(idx, 1);
  },
  dispatchEvent(ev) {
    dispatchedEvents.push({ type: ev.type, detail: ev.detail });
    for (const fn of (winListeners.get(ev.type) || [])) fn(ev);
  },
  console, Object, Array, String, Number, Boolean, Math, Set, Map, Promise, Date,
};
ctx.window = ctx;
ctx.globalThis = ctx;
ctx.location = { href: 'http://127.0.0.1:8080/' };
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(path.join(webDir, 'star-ring-canvas.js'), 'utf8'), ctx);
vm.runInContext(fs.readFileSync(path.join(webDir, 'sanctuary-commander.js'), 'utf8'), ctx);
vm.runInContext(fs.readFileSync(path.join(webDir, 'saber-stage.js'), 'utf8'), ctx);

async function run() {
  // 1. AvalonMotion closed-form spring bus checks
  const s0 = ctx.AvalonMotion.solveSpring({ response: 0.24, dampingFraction: 0.8 }, 1, 0, 0);
  const sEnd = ctx.AvalonMotion.solveSpring({ response: 0.24, dampingFraction: 0.8 }, 1, 0, 1.0);
  const motionBudgets = {
    tap: ctx.AvalonMotion.getPreset('tap').duration,
    badge: ctx.AvalonMotion.getPreset('badge').duration,
    popover: ctx.AvalonMotion.getPreset('popover').duration,
    pulse: ctx.AvalonMotion.getPreset('pulse').duration,
  };

  // 2. Perceptual RTT color temperature mapping (dark)
  const rttMap = {
    ultra: ctx.avalonSanctuary.resolveRttStyle(12, true, false),
    healthy: ctx.avalonSanctuary.resolveRttStyle(52, true, false),
    elevated: ctx.avalonSanctuary.resolveRttStyle(118, true, false),
    degraded: ctx.avalonSanctuary.resolveRttStyle(210, true, false),
    offline: ctx.avalonSanctuary.resolveRttStyle(10, false, false),
  };

  // 3. Populate federated nodes & verify Hero StarRing hit-testing + 1-hop hover + popover
  const nodes = [
    { node_id: 'win-hub', display_name: 'Windows 主节点', role: 'hub', status: 'online', trust_tier: 'owner_self', active_transport: 'lan_direct', ewma_rtt_ms: 2, local_agent_count: 2 },
    { node_id: 'linux-peer', display_name: 'Linux 协同机', role: 'peer', status: 'online', trust_tier: 'owner_self', active_transport: 'e2ee_relay', ewma_rtt_ms: 112, local_agent_count: 3 },
    { node_id: 'partner-peer', display_name: '外部协作节点', role: 'peer', status: 'online', trust_tier: 'external_peer', active_transport: 'e2ee_relay', ewma_rtt_ms: 185, local_agent_count: 1 },
  ];
  const sampleRuns = [{
    id: 'run-v35-1',
    status: 'completed',
    prompt: '诊断双机同步',
    summary: '双机直连已验证',
    latency_ms: 482,
    tool_trace: [
      { tool: 'list_federated_nodes', status: 'ok', duration_ms: 45, args_summary: '{}' },
      { tool: 'run_net_diagnostics', status: 'ok', duration_ms: 410, args_summary: '{"peer":"linux-peer"}' },
    ],
  }];
  ctx.avalonSanctuary.updateCommanderState({ running: true, runtime_mode: 'native-lite' }, sampleRuns, { enabled: true, nodes, localNodeId: 'win-hub' });
  ctx.avalonSanctuary.setColorScheme('dark');

  const renderedHeroNodes = ctx.avalonSanctuary.getStarRingNodes('hero');
  const linuxPos = renderedHeroNodes.find(n => n.nodeId === 'linux-peer');
  const rttBeforeDiag = linuxPos?.rttMs ?? null;
  const hitSelf = ctx.avalonSanctuary.hitTestStarRing(linuxPos.x + 2, linuxPos.y - 2, 'hero');
  const hitMiss = ctx.avalonSanctuary.hitTestStarRing(2, 2, 'hero');

  // Pointermove over linux-peer sets nodeHover='1'
  heroCanvas.dispatchEvent({ type: 'pointermove', clientX: linuxPos.x, clientY: linuxPos.y });
  const hoverAttrOnHit = heroCanvas.dataset.nodeHover;

  // Click over linux-peer opens actionable Node Popover
  heroCanvas.dispatchEvent({ type: 'click', clientX: linuxPos.x, clientY: linuxPos.y });
  const pop = idMap.get('star-ring-node-popover');
  const popOpenId = ctx.avalonSanctuary.getActiveNodePopover();

  // Trigger diagnostics action inside popover -> updates RTT color temperature from 112ms to 19ms
  const actionBtns = [];
  (function walk(n) {
    if (n.dataset?.srAction) actionBtns.push(n);
    for (const c of n.children || []) walk(c);
  })(pop);
  const diagBtn = actionBtns.find(b => b.dataset.srAction === 'diagnose');
  const trustBtn = actionBtns.find(b => b.dataset.srAction === 'trust');
  const chatBtn = actionBtns.find(b => b.dataset.srAction === 'chat');
  diagBtn.click();
  await new Promise(resolve => setImmediate(resolve));
  const rttAfterDiag = ctx.avalonSanctuary.getStarRingNodes('hero').find(n => n.nodeId === 'linux-peer')?.rttMs ?? null;

  // Click chat button -> switches target node & dispatches avalon:select-node-target with displayName
  chatBtn.click();
  const selectedTargetAfterChat = idMap.get('saber-cmd-target-node')?.value || '';

  // Reopen on partner-peer (absent from /api/nodes/diagnostics peers) -> exercises pingNode fallback + trust button
  ctx.avalonSanctuary.openNodePopover('partner-peer', heroCanvas, 'hero');
  const pop2 = idMap.get('star-ring-node-popover');
  const pop2Btns = [];
  (function walk2(n) {
    if (n.dataset?.srAction) pop2Btns.push(n);
    for (const c of n.children || []) walk2(c);
  })(pop2);
  pop2Btns.find(b => b.dataset.srAction === 'diagnose').click();
  await new Promise(resolve => setImmediate(resolve));
  const partnerRttAfterPing = ctx.avalonSanctuary.getStarRingNodes('hero').find(n => n.nodeId === 'partner-peer')?.rttMs ?? null;

  // Dispatch avalon:sync-pulse and external avalon:diagnostics-result writeback
  ctx.dispatchEvent(new ctx.CustomEvent('avalon:sync-pulse', { detail: { nodeId: 'linux-peer', direction: 'inbound', count: 2 } }));
  ctx.dispatchEvent(new ctx.CustomEvent('avalon:diagnostics-result', { detail: { nodeId: 'partner-peer', rtt_ms: 36, active_transport: 'tailscale_direct' } }));
  const partnerRttAfterEvent = ctx.avalonSanctuary.getStarRingNodes('hero').find(n => n.nodeId === 'partner-peer')?.rttMs ?? null;

  // Verify single-flight deduplication when app.js calls ev.preventDefault() on avalon:run-diagnostics
  const fetchCountBeforeDedup = fetchCalls.length;
  const externalDiagHandler = ev => {
    ev.preventDefault();
    Promise.resolve().then(() => {
      ctx.dispatchEvent(new ctx.CustomEvent('avalon:diagnostics-result', {
        detail: {
          summary_zh: '单通道诊断完成',
          peers: [{ node_id: 'partner-peer', route_kind: 'lan_direct', ewma_rtt_ms: 11 }],
        },
      }));
    });
  };
  ctx.addEventListener('avalon:run-diagnostics', externalDiagHandler);
  pop2Btns.find(b => b.dataset.srAction === 'diagnose').click();
  await new Promise(resolve => setImmediate(resolve));
  ctx.removeEventListener('avalon:run-diagnostics', externalDiagHandler);
  const fetchDeltaOnExternalDiag = fetchCalls.length - fetchCountBeforeDedup;
  const partnerRttAfterExternalDiag = ctx.avalonSanctuary.getStarRingNodes('hero').find(n => n.nodeId === 'partner-peer')?.rttMs ?? null;

  pop2Btns.find(b => b.dataset.srAction === 'trust').click();

  const a11yBar = idMap.get('hero-star-ring-nodes');
  const selectEvt = dispatchedEvents.find(e => e.type === 'avalon:select-node-target')?.detail || null;
  const diagEvt = dispatchedEvents.find(e => e.type === 'avalon:run-diagnostics')?.detail || null;
  const trustEvt = dispatchedEvents.find(e => e.type === 'avalon:open-trust-config')?.detail || null;

  console.log(JSON.stringify({
    hasStarRingGlobal: Boolean(ctx.AvalonStarRing?.StarRingCanvas),
    hasCommanderGlobal: Boolean(ctx.AvalonSanctuaryCommander?.createController),
    hasSanctuaryOpsBlock: Boolean(idMap.get('v35-sanctuary-ops')),
    traceBuild: traceBuilds[0] ? { stepCount: traceBuilds[0].steps.length, firstTool: traceBuilds[0].steps[0]?.tool, totalMs: traceBuilds[0].opts?.totalMs } : null,
    springStart: s0.x,
    springSettled: Math.abs(sEnd.x) < 0.05,
    motionBudgets,
    rttMap,
    renderedNodeCount: renderedHeroNodes.length,
    rttBeforeDiag,
    rttAfterDiag,
    pingNodeCalls,
    partnerRttAfterPing,
    partnerRttAfterEvent,
    fetchDeltaOnExternalDiag,
    partnerRttAfterExternalDiag,
    hitNodeId: hitSelf?.nodeId || null,
    hitMiss: hitMiss === null,
    hoverAttrOnHit,
    popOpenId,
    actionTypes: actionBtns.map(b => b.dataset.srAction),
    fetchCalls,
    selectedTargetAfterChat,
    pairingOpenPayload,
    selectEvt,
    diagEvt,
    trustEvt,
    a11yNodeCount: a11yBar ? a11yBar.children.length : 0,
    eventTypes: dispatchedEvents.map(e => e.type),
  }));
}
run().catch(e => { console.error(e); process.exit(1); });
"""
        out = _run_node(script, str(WEB_DIR))
        self.assertTrue(out["hasStarRingGlobal"])
        self.assertTrue(out["hasCommanderGlobal"])
        self.assertTrue(out["hasSanctuaryOpsBlock"])
        self.assertIsNotNone(out["traceBuild"])
        self.assertEqual(out["traceBuild"]["stepCount"], 2)
        self.assertEqual(out["traceBuild"]["firstTool"], "list_federated_nodes")
        self.assertEqual(out["traceBuild"]["totalMs"], 482)
        self.assertEqual(out["springStart"], 1)
        self.assertTrue(out["springSettled"])
        for name, dur in out["motionBudgets"].items():
            self.assertLess(dur, 300, f"Micro-interaction preset {name} exceeded 300ms budget")

        self.assertEqual(out["rttMap"]["ultra"]["color"], "#58d5e8")
        self.assertFalse(out["rttMap"]["ultra"]["dashed"])
        self.assertEqual(out["rttMap"]["healthy"]["color"], "#6fd99b")
        self.assertEqual(out["rttMap"]["elevated"]["color"], "#f2b544")
        self.assertEqual(out["rttMap"]["degraded"]["color"], "#f28b82")
        self.assertTrue(out["rttMap"]["degraded"]["dashed"])
        self.assertTrue(out["rttMap"]["offline"]["dashed"])

        self.assertEqual(out["renderedNodeCount"], 3)
        self.assertEqual(out["rttBeforeDiag"], 112)
        self.assertEqual(out["rttAfterDiag"], 19)
        self.assertEqual(out["pingNodeCalls"], ["partner-peer"])
        self.assertEqual(out["partnerRttAfterPing"], 44)
        self.assertEqual(out["partnerRttAfterEvent"], 36)
        # Deduplication when app.js claims avalon:run-diagnostics via preventDefault()
        self.assertEqual(out["fetchDeltaOnExternalDiag"], 0)
        self.assertEqual(out["partnerRttAfterExternalDiag"], 11)
        self.assertEqual(out["hitNodeId"], "linux-peer")
        self.assertTrue(out["hitMiss"])
        self.assertEqual(out["hoverAttrOnHit"], "1")
        self.assertEqual(out["popOpenId"], "linux-peer")
        self.assertEqual(set(out["actionTypes"]), {"chat", "diagnose", "trust"})
        self.assertIn("/api/nodes/diagnostics", out["fetchCalls"])
        self.assertEqual(out["selectedTargetAfterChat"], "linux-peer")
        self.assertEqual(out["pairingOpenPayload"], {"focusNodeId": "partner-peer"})
        self.assertEqual(out["selectEvt"]["nodeId"], "linux-peer")
        self.assertEqual(out["selectEvt"]["displayName"], "Linux 协同机")
        self.assertEqual(out["diagEvt"]["nodeId"], "linux-peer")
        self.assertEqual(out["trustEvt"]["focusNodeId"], "partner-peer")
        self.assertEqual(out["a11yNodeCount"], 3)
        for ev_name in ("avalon:run-diagnostics", "avalon:select-node-target", "avalon:open-trust-config"):
            self.assertIn(ev_name, out["eventTypes"])

    def test_05_dynamic_island_double_raf_tauri_handshake_quiet_events_and_pet_shortcircuit(self) -> None:
        if not shutil.which("node"):
            self.skipTest("Node unavailable")

        script = r"""
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const webDir = process.argv[1];

const tauriInvokes = [];
const rafCallbacks = [];
const timers = [];
let timerSeq = 1;
let intervalSeq = 1;
let activeIntervals = new Set();
let clearIntervalCount = 0;
let toggleDesktopIslandCalls = 0;
let hostVisibilityHookCalls = [];
const idMap = new Map();

function makeEl(tag, id = '') {
  const listeners = new Map();
  const node = {
    tagName: String(tag || 'DIV').toUpperCase(),
    _id: '',
    className: '',
    textContent: '',
    hidden: false,
    disabled: false,
    children: [],
    dataset: {},
    attributes: {},
    isConnected: true,
    get id() { return this._id; },
    set id(v) { this._id = v; if (v) idMap.set(v, this); },
    get childElementCount() { return this.children.length; },
    setAttribute(k, v) { this.attributes[k] = String(v); },
    getAttribute(k) { return this.attributes[k] ?? null; },
    removeAttribute(k) { delete this.attributes[k]; },
    addEventListener(t, fn) { const a = listeners.get(t) || []; a.push(fn); listeners.set(t, a); },
    removeEventListener() {},
    dispatchEvent(ev) {
      const event = ev || { type: '' };
      if (!event.preventDefault) event.preventDefault = () => {};
      if (!event.stopPropagation) event.stopPropagation = () => {};
      for (const fn of (listeners.get(event.type) || [])) fn(event);
    },
    closest: () => null,
    contains(t) { return t === this || this.children.some(c => c.contains?.(t)); },
    getBoundingClientRect() { return { left: 100, top: 6, right: 320, bottom: 44, width: 220, height: 38 }; },
    hasAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attributes, k); },
    animate() { return { cancel() {} }; },
    querySelector: () => null,
    querySelectorAll: () => [],
    append(...items) { for (const n of items) if (n) this.children.push(n); },
    replaceChildren(...items) { this.children = []; this.append(...items); },
  };
  if (id) node.id = id;
  return node;
}

const islandRoot = makeEl('div', 'dynamic-island');
const doc = {
  readyState: 'complete',
  hidden: false,
  documentElement: makeEl('html'),
  createElement: tag => makeEl(tag),
  createElementNS: (_ns, tag) => makeEl(tag),
  getElementById: id => idMap.get(id) || null,
  querySelector: () => null,
  addEventListener() {},
};

  // Verify default Telemetry Rail standalone takeover (commit 876190e):
  // when avalon:telemetry_rail:island_takeover is unset (not '0'), dynamic-island.js yields cleanly without registering rAF.
  const railRafs = [];
  const railRoot = makeEl('div', 'dynamic-island-takeover-check');
  const railCtx = {
    window: null,
    document: {
      readyState: 'complete',
      hidden: false,
      documentElement: makeEl('html'),
      createElement: tag => makeEl(tag),
      createElementNS: (_ns, tag) => makeEl(tag),
      getElementById: id => (id === 'dynamic-island' ? railRoot : null),
      querySelector: () => null,
      addEventListener() {},
    },
    URL,
    Element: Object,
    CustomEvent: class CustomEvent { constructor(type, init) { this.type = type; this.detail = init?.detail; } },
    localStorage: { getItem: () => null, setItem() {} },
    matchMedia: () => ({ matches: true, addEventListener() {} }),
    performance: { now: () => 1000 },
    requestAnimationFrame: fn => { railRafs.push(fn); return railRafs.length; },
    cancelAnimationFrame() {},
    setTimeout: () => 0,
    clearTimeout() {},
    setInterval: () => 0,
    clearInterval() {},
    addEventListener() {},
    dispatchEvent() {},
    console, Object, Array, String, Number, Boolean, Math, Set, Map, Promise, Date, JSON,
  };
  railCtx.window = railCtx;
  railCtx.globalThis = railCtx;
  railCtx.location = { href: 'http://127.0.0.1:8765/?island=1&dock=top' };
  vm.createContext(railCtx);
  vm.runInContext(fs.readFileSync(path.join(webDir, 'dynamic-island.js'), 'utf8'), railCtx);
  const telemetryTakeoverSuppressedRaf = railRafs.length === 0 && railRoot.children.length === 0;

const ctx = {
  window: null,
  document: doc,
  URL,
  Element: Object,
  CustomEvent: class CustomEvent { constructor(type, init) { this.type = type; this.detail = init?.detail; } },
  __AVALON_NATIVE__: {
    toggleDesktopIsland: () => { toggleDesktopIslandCalls++; return true; },
  },
  __TAURI__: {
    core: {
      invoke: async (cmd, args) => {
        tauriInvokes.push({ cmd, args: args === undefined ? null : args });
        if (cmd === 'get_desktop_prefs') {
          return { island_enabled: true, island_quiet_mode: true, close_to_tray: true, auto_launch_island_on_minimize: false };
        }
        if (cmd === 'set_desktop_prefs') {
          return { island_enabled: true, island_quiet_mode: false, close_to_tray: true, auto_launch_island_on_minimize: false, ...(args?.prefs || {}) };
        }
        return true;
      },
    },
  },
  // Explicitly disable Telemetry Rail standalone takeover to exercise standalone dynamic-island double-rAF & IPC path.
  localStorage: { getItem: k => (k === 'avalon:telemetry_rail:island_takeover' ? '0' : null), setItem() {} },
  matchMedia: () => ({ matches: true, addEventListener() {} }),
  performance: { now: () => 1000 },
  requestAnimationFrame: fn => { rafCallbacks.push(fn); return rafCallbacks.length; },
  cancelAnimationFrame() {},
  setTimeout: (fn, ms) => { const id = timerSeq++; timers.push({ id, fn, ms }); return id; },
  clearTimeout() {},
  setInterval: () => { const id = intervalSeq++; activeIntervals.add(id); return id; },
  clearInterval: id => { if (activeIntervals.delete(id)) clearIntervalCount++; },
  addEventListener() {},
  dispatchEvent() {},
  console, Object, Array, String, Number, Boolean, Math, Set, Map, Promise, Date, JSON,
};
ctx.window = ctx;
ctx.globalThis = ctx;
ctx.location = { href: 'http://127.0.0.1:8765/?island=1&dock=top' };
// Opt into the legacy island being tested. The default rail has separate v3.6 coverage.
ctx.localStorage.getItem = key => key === 'avalon:telemetry_rail:island_takeover' ? '0' : null;
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(path.join(webDir, 'dynamic-island.js'), 'utf8'), ctx);

async function run() {
  // Double-rAF handshake check: must NOT fire before 2nd rAF
  const readyBeforeRaf = tauriInvokes.filter(i => i.cmd === 'island_renderer_ready').length;
  const firstRaf = rafCallbacks.shift();
  firstRaf();
  const readyAfterFirstRaf = tauriInvokes.filter(i => i.cmd === 'island_renderer_ready').length;
  const secondRaf = rafCallbacks.shift();
  secondRaf();
  const readyAfterSecondRaf = tauriInvokes.filter(i => i.cmd === 'island_renderer_ready').length;

  await Promise.resolve();
  await Promise.resolve();

  // Quiet mode stays collapsed idle even when agents are online
  ctx.avalonIsland.update({
    me: { id: 'owner', members: [{ id: 'codex', name: 'Codex', role: 'agent', recent: true }] },
    sseConnected: true,
    gateway: { running: true },
  });
  const modeInQuiet = ctx.avalonIsland.getMode();
  const quietAttr = islandRoot.dataset.diQuiet;

  // Low-value noise pulse must be silently filtered in quiet mode
  const noiseRes = ctx.avalonIsland.pulse({ title: '常规心跳同步', tone: 'info', kind: 'heartbeat' });

  // All 5 high-value event categories must trigger 3600ms breathing pulse
  const highValueResults = {
    cross_machine_receipt: ctx.avalonIsland.pulse({ kind: 'cross_machine_receipt', title: 'Linux 回执抵达' }),
    task_completed: ctx.avalonIsland.pulse({ topic: 'task.completed', title: '代码审计任务完成' }),
    pairing_request: ctx.avalonIsland.pulse({ kind: 'pairing_request', title: '新设备 SAS 配对请求' }),
    owner_gate: ctx.avalonIsland.pulse({ kind: 'byoa_draft', title: 'BYOA 草稿待审批' }),
    alert_crit: ctx.avalonIsland.pulse({ tone: 'crit', title: '远端节点失联告警' }),
  };

  // Double-click collapsed pill restores main window via focus_main_window
  const surface = idMap.get('di-surface');
  ctx.avalonIsland.close(false);
  surface.dispatchEvent({ type: 'dblclick' });

  // Source-level WCAG 2.5.3 #di-surface accessible name: collapsed button with visible text has NO aria-label;
  // expanded region restores aria-label.
  const collapsedRole = surface.getAttribute('role');
  const collapsedAriaLabel = surface.getAttribute('aria-label');
  ctx.avalonIsland.open('agents', { pin: true });
  const expandedRole = surface.getAttribute('role');
  const expandedAriaLabel = surface.getAttribute('aria-label');
  ctx.avalonIsland.close(false);

  // Bidirectional click-through: default transparent shell starts with ignore:true,
  // pointerenter over interactive capsule switches to ignore:false, sliding to splitPill
  // must NOT flicker to ignore:true, and pointerleave outside restores ignore:true.
  const ignoreTrueBeforeEnter = tauriInvokes.filter(i => i.cmd === 'set_island_ignore_cursor' && i.args?.ignore === true).length;
  surface.dispatchEvent({ type: 'pointerenter' });
  const lastIgnoreOnEnter = tauriInvokes.filter(i => i.cmd === 'set_island_ignore_cursor').slice(-1)[0]?.args?.ignore;
  const splitPillEl = idMap.get('di-split-pill');
  splitPillEl.hidden = false;
  const ignoreBeforeSlide = tauriInvokes.filter(i => i.cmd === 'set_island_ignore_cursor').length;
  surface.dispatchEvent({ type: 'pointerleave', relatedTarget: splitPillEl });
  splitPillEl.dispatchEvent({ type: 'pointerenter' });
  const ignoreDeltaOnSlide = tauriInvokes.filter(i => i.cmd === 'set_island_ignore_cursor').length - ignoreBeforeSlide;
  splitPillEl.hidden = true;
  const shell = islandRoot.children[1];
  shell.dispatchEvent({ type: 'pointerleave', relatedTarget: null });
  const lastIgnoreAfterLeave = tauriInvokes.filter(i => i.cmd === 'set_island_ignore_cursor').slice(-1)[0]?.args?.ignore;
  const ignoreTrueAfterLeave = tauriInvokes.filter(i => i.cmd === 'set_island_ignore_cursor' && i.args?.ignore === true).length;

  // Standalone close 'x' button: serialized atomic single IPC (set_desktop_prefs(false) ONLY, zero toggleDesktopIsland race)
  function findByClass(root, cls) {
    if (String(root.className || '').split(/\s+/).includes(cls)) return root;
    for (const c of root.children || []) {
      const h = findByClass(c, cls);
      if (h) return h;
    }
    return null;
  }
  const closeBtn = findByClass(surface, 'di-standalone-close-btn');
  const prefsBeforeClose = tauriInvokes.filter(i => i.cmd === 'set_desktop_prefs').length;
  closeBtn.dispatchEvent({ type: 'click' });
  // Immediate second click while in-flight must be serialized / deduplicated
  closeBtn.dispatchEvent({ type: 'click' });
  await Promise.resolve();
  await Promise.resolve();
  const prefsCallsOnClose = tauriInvokes.filter(i => i.cmd === 'set_desktop_prefs').slice(prefsBeforeClose);

  // setDesktopPrefs sends nested { prefs: { ... } } per Tauri contract
  const updatedPrefs = await ctx.avalonIsland.setDesktopPrefs({ island_quiet_mode: false });

  // Rust broadcast hook window.__avalonApplyDesktopPrefs updates live state
  ctx.__avalonApplyDesktopPrefs({ island_quiet_mode: true });
  const quietAfterHook = ctx.avalonIsland.getDesktopPrefs().island_quiet_mode;

  // Host window.__avalonSetWindowVisible(false/true) pauses & resumes clock polling, and chains cleanly with app.js
  ctx.__avalonSetWindowVisible = v => { hostVisibilityHookCalls.push(v); };
  const pollingBeforeHide = ctx.avalonIsland.hasClockPolling();
  ctx.__avalonSetWindowVisible(false);
  const pollingWhileHidden = ctx.avalonIsland.hasClockPolling();
  const visibleFlagHidden = ctx.__avalonWindowVisible;
  ctx.__avalonSetWindowVisible(true);
  const pollingAfterShow = ctx.avalonIsland.hasClockPolling();
  const visibleFlagShown = ctx.__avalonWindowVisible;

  // Verify saber-pet.js O(1) retired short-circuit in non-standalone main window
  let petStorageReads = 0;
  const petCtx = {
    window: null,
    document: {
      readyState: 'complete',
      hidden: false,
      documentElement: makeEl('html'),
      createElement: tag => makeEl(tag),
      createElementNS: (_ns, tag) => makeEl(tag),
      getElementById: id => (id === 'saber-pet-root' ? makeEl('div', 'saber-pet-root') : null),
      addEventListener() {},
    },
    URL,
    localStorage: { getItem: () => { petStorageReads++; return null; }, setItem() {} },
    matchMedia: () => ({ matches: true }),
    performance: { now: () => 1000 },
    requestAnimationFrame: () => 0,
    setTimeout: () => 0,
    clearTimeout() {},
    addEventListener() {},
    console, Object, Array, String, Number, Boolean, Math, Set, Map, Promise, Date,
  };
  petCtx.window = petCtx;
  petCtx.globalThis = petCtx;
  petCtx.location = { href: 'http://127.0.0.1:8765/' };
  vm.createContext(petCtx);
  vm.runInContext(fs.readFileSync(path.join(webDir, 'saber-pet.js'), 'utf8'), petCtx);
  const readsAfterBoot = petStorageReads;
  for (let i = 0; i < 10; i++) {
    petCtx.avalonPet.setTelemetry({ me: { id: 'owner' }, activeTasks: i });
    petCtx.avalonPet.pulse({ title: 'hi', tone: 'info' });
  }
  const readsAfterTelemetryLoop = petStorageReads;

  console.log(JSON.stringify({
    telemetryTakeoverSuppressedRaf,
    readyBeforeRaf,
    readyAfterFirstRaf,
    readyAfterSecondRaf,
    modeInQuiet,
    quietAttr,
    noiseRes,
    highValueResults,
    hoverOpenMs: ctx.avalonIsland.HOVER_OPEN_DELAY_MS,
    hoverCloseMs: ctx.avalonIsland.HOVER_CLOSE_DELAY_MS,
    pulseDurationMs: ctx.avalonIsland.PULSE_DURATION_MS,
    tauriInvokes,
    collapsedRole,
    collapsedAriaLabel,
    expandedRole,
    expandedAriaLabel,
    ignoreTrueBeforeEnter,
    lastIgnoreOnEnter,
    ignoreDeltaOnSlide,
    lastIgnoreAfterLeave,
    ignoreTrueAfterLeave,
    prefsCallsOnClose,
    toggleDesktopIslandCalls,
    pollingBeforeHide,
    pollingWhileHidden,
    pollingAfterShow,
    visibleFlagHidden,
    visibleFlagShown,
    clearIntervalCount,
    hostVisibilityHookCalls,
    updatedPrefs,
    quietAfterHook,
    petRetired: petCtx.avalonPet.isRetired(),
    petReadsDelta: readsAfterTelemetryLoop - readsAfterBoot,
  }));
}
run().catch(e => { console.error(e); process.exit(1); });
"""
        out = _run_node(script, str(WEB_DIR))
        self.assertTrue(out["telemetryTakeoverSuppressedRaf"])
        self.assertEqual(out["readyBeforeRaf"], 0)
        self.assertEqual(out["readyAfterFirstRaf"], 0)
        self.assertEqual(out["readyAfterSecondRaf"], 1)
        self.assertEqual(out["modeInQuiet"], "idle")
        self.assertEqual(out["quietAttr"], "1")
        self.assertFalse(out["noiseRes"]["triggered"])
        self.assertEqual(out["noiseRes"]["reason"], "quiet_filtered")

        for kind, res in out["highValueResults"].items():
            self.assertTrue(res["triggered"], f"High-value event {kind} did not trigger pulse")
            self.assertEqual(res["category"], kind)
            self.assertEqual(res["durationMs"], 3600)

        self.assertEqual(out["hoverOpenMs"], 200)
        self.assertEqual(out["hoverCloseMs"], 320)
        self.assertEqual(out["pulseDurationMs"], 3600)

        cmds = [entry["cmd"] for entry in out["tauriInvokes"]]
        self.assertIn("island_renderer_ready", cmds)
        self.assertIn("get_desktop_prefs", cmds)
        self.assertIn("set_desktop_prefs", cmds)
        self.assertIn("focus_main_window", cmds)
        self.assertIn("set_island_ignore_cursor", cmds)
        # Source-level WCAG 2.5.3 #di-surface A11y label check
        self.assertEqual(out["collapsedRole"], "button")
        self.assertIsNone(out["collapsedAriaLabel"])
        self.assertEqual(out["expandedRole"], "region")
        self.assertEqual(out["expandedAriaLabel"], "Avalon 实时状态灵动岛")
        # Bidirectional click-through checks (including zero flicker when sliding surface -> splitPill)
        self.assertGreaterEqual(out["ignoreTrueBeforeEnter"], 1)
        self.assertFalse(out["lastIgnoreOnEnter"])
        self.assertEqual(out["ignoreDeltaOnSlide"], 0)
        self.assertTrue(out["lastIgnoreAfterLeave"])
        self.assertGreater(out["ignoreTrueAfterLeave"], out["ignoreTrueBeforeEnter"])
        # Serialized atomic standalone 'x' close: 1 IPC, island_enabled:false, 0 toggleDesktopIsland race
        self.assertEqual(len(out["prefsCallsOnClose"]), 1)
        self.assertEqual(out["prefsCallsOnClose"][0]["args"], {"prefs": {"island_enabled": False}})
        self.assertEqual(out["toggleDesktopIslandCalls"], 0)
        # Window visibility power-saving pause + chaining check
        self.assertTrue(out["pollingBeforeHide"])
        self.assertFalse(out["pollingWhileHidden"])
        self.assertFalse(out["visibleFlagHidden"])
        self.assertTrue(out["pollingAfterShow"])
        self.assertTrue(out["visibleFlagShown"])
        self.assertGreaterEqual(out["clearIntervalCount"], 1)
        self.assertEqual(out["hostVisibilityHookCalls"], [False, True])

        set_prefs_calls = [entry for entry in out["tauriInvokes"] if entry["cmd"] == "set_desktop_prefs"]
        self.assertTrue(any(c["args"] == {"prefs": {"island_quiet_mode": False}} for c in set_prefs_calls))
        self.assertFalse(out["updatedPrefs"]["island_quiet_mode"])
        self.assertTrue(out["quietAfterHook"])

        self.assertTrue(out["petRetired"])
        self.assertEqual(out["petReadsDelta"], 0)


if __name__ == "__main__":
    unittest.main()
