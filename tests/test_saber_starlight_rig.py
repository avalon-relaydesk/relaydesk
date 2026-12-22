"""Regression & deep runtime tests for Milestone 4B:
Avalon 2.5D Starlight Rig Engine, host integration (live2d-bridge + saber-pet),
Standalone Showcase (/saber-showcase), strict CSP, WebGL2 budget <= 2, and 5-layer facial stack.
"""
from __future__ import annotations

from contextlib import ExitStack
import http.client
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading
import unittest

from desk.admin import init
from desk.server import BRAND_ASSETS, Relay, STATIC

try:
    from scripts.build_saber_25d_assets import has_webp_exif_or_xmp
except ModuleNotFoundError:
    def has_webp_exif_or_xmp(raw: bytes) -> bool:
        """Pure-stdlib fallback matching build_saber_25d_assets.has_webp_exif_or_xmp."""
        if len(raw) < 12 or raw[:4] != b"RIFF" or raw[8:12] != b"WEBP":
            return True
        pos = 12
        total = len(raw)
        while pos + 8 <= total:
            fourcc = raw[pos : pos + 4]
            chunk_size = int.from_bytes(raw[pos + 4 : pos + 8], "little")
            if fourcc in {b"EXIF", b"XMP "}:
                return True
            step = chunk_size + (chunk_size & 1)
            if step < 0 or pos + 8 + step <= pos:
                break
            pos += 8 + step
        return False

REPO_ROOT = Path(__file__).resolve().parents[1]
WEB_DIR = REPO_ROOT / "web"

MILESTONE_4B_WEB_FILES = (
    "starlight-rig.js",
    "live2d-bridge.js",
    "saber-pet.js",
    "saber-director.js",
    "saber-showcase.html",
    "saber-showcase.css",
    "saber-showcase.js",
)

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
    if suffix in {".html", ".svg"}:
        text = re.sub(r"<!--[\s\S]*?-->", " ", text)
        return re.sub(r"/\*[\s\S]*?\*/", " ", text)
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


class SaberStarlightRigTests(unittest.TestCase):
    def assert_omitted_image(self, path, max_bytes):
        from desk.server import minimal_brand_fallback
        document = json.loads((REPO_ROOT / "assets/brand/avalon/asset-manifest.json").read_bytes())
        entries = {entry["path"]: entry for key in ("character_assets", "mascot_assets") for entry in document[key]}
        meta = entries[path.relative_to(REPO_ROOT).as_posix()]
        self.assertIs(meta["distributed"], False)
        self.assertFalse(path.exists())
        self.assertLessEqual(meta["bytes"], max_bytes)
        svg, mime = minimal_brand_fallback(meta["web_url"])
        self.assertEqual(mime, "image/svg+xml")
        self.assertTrue(svg.startswith(b"<svg"))
        self.assertLess(len(svg), max_bytes)
        self.assertNotIn(b"<script", svg)

    def test_01_strict_csp_zero_emoji_syntax_and_glsl_sanity(self) -> None:
        for rel in MILESTONE_4B_WEB_FILES:
            path = WEB_DIR / rel
            self.assertTrue(path.is_file(), f"Missing web/{rel}")
            raw = path.read_text(encoding="utf-8")
            stripped = _strip_comments(raw, path.suffix.lower())

            m_csp = CSP_HAZARD_RE.search(stripped)
            self.assertIsNone(m_csp, f"Strict-CSP hazard in web/{rel}: {m_csp.group(0) if m_csp else ''}")
            m_cdn = EXTERNAL_CDN_RE.search(stripped)
            self.assertIsNone(m_cdn, f"External CDN URL in web/{rel}: {m_cdn.group(0) if m_cdn else ''}")
            m_emoji = EMOJI_RE.search(stripped)
            self.assertIsNone(m_emoji, f"Emoji detected in web/{rel}: {m_emoji.group(0) if m_emoji else ''}")
            if path.suffix.lower() == ".html":
                m_ev = HTML_INLINE_EVENT_RE.search(stripped)
                self.assertIsNone(m_ev, f"Inline event handler in web/{rel}: {m_ev.group(0) if m_ev else ''}")
                self.assertNotIn("<style", stripped.lower(), f"Inline <style> in web/{rel}")
            if path.suffix.lower() == ".js" and shutil.which("node"):
                chk = subprocess.run(["node", "--check", str(path)], capture_output=True, text=True, check=False)
                self.assertEqual(chk.returncode, 0, f"node --check failed on web/{rel}: {chk.stderr}")

        rig_js = (WEB_DIR / "starlight-rig.js").read_text(encoding="utf-8")
        # GLSL ES 3.00 must use mix(), never HLSL lerp(), and must never force WEBGL_lose_context
        glsl_blocks = re.findall(r"`(#version 300 es[\s\S]*?)`", rig_js)
        self.assertGreaterEqual(len(glsl_blocks), 6, "Expected 6 GLSL ES 3.00 shader blocks")
        for idx, block in enumerate(glsl_blocks):
            self.assertNotIn("lerp(", block, f"Invalid GLSL lerp() in shader block #{idx}")
            for sm in re.finditer(r"smoothstep\(\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*,", block):
                e0, e1 = float(sm.group(1)), float(sm.group(2))
                self.assertLess(e0, e1, f"GLSL ES 3.00 undefined smoothstep({e0}, {e1}, ...) in shader #{idx}")
        self.assertNotIn("WEBGL_lose_context", rig_js)
        self.assertNotIn("loseContext(", rig_js)
        self.assertIn("UNPACK_PREMULTIPLY_ALPHA_WEBGL", rig_js)
        self.assertIn("gl.blendFunc(gl.ONE, gl.ONE_MINUS_SRC_ALPHA)", rig_js)

        # index.html loads /starlight-rig.js strictly before /live2d-bridge.js and mounts #saber-stage-actor + /saber-director.js
        idx_html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        p_star = idx_html.find('<script src="/starlight-rig.js" defer></script>')
        p_live = idx_html.find('<script src="/live2d-bridge.js" defer></script>')
        p_dir = idx_html.find('<script src="/saber-director.js" defer></script>')
        self.assertGreater(p_star, 0)
        self.assertGreater(p_live, 0)
        self.assertGreater(p_dir, 0)
        self.assertLess(p_star, p_live)
        self.assertLess(p_live, p_dir)
        self.assertRegex(idx_html, r'<aside[^>]*id="saber-stage-actor"[^>]*\bhidden\b')
        dir_src = _strip_comments((WEB_DIR / "saber-director.js").read_text(encoding="utf-8"), ".js")
        self.assertNotIn("saber-pet-root", dir_src, "saber-director.js must NEVER reuse #saber-pet-root")
        self.assertNotIn("deriveState", dir_src, "saber-director.js must NEVER rely on SaberStatus.deriveState")

        # Community-source routes are functional with zero original artwork.
        from desk.server import brand_assets_mode, minimal_brand_fallback
        self.assertEqual(brand_assets_mode(), "minimal")
        for route in ("/brand/saber-knight-reference.webp", "/brand/saber-knight-actions-atlas.webp",
                      "/brand/mascot/saber-mascot-paws.webp"):
            rel, _ = BRAND_ASSETS[route]
            self.assertFalse((REPO_ROOT / "assets/brand/avalon" / rel).exists())
            svg, media = minimal_brand_fallback(route)
            self.assertEqual(media, "image/svg+xml")
            self.assertIn(b"<svg", svg)
            self.assertNotIn(b"<script", svg)

    def test_02_real_http_server_routes_mime_and_strict_csp(self) -> None:
        for route in (
            "/starlight-rig.js",
            "/saber-director.js",
            "/saber-showcase",
            "/saber-showcase.html",
            "/saber-showcase.css",
            "/saber-showcase.js",
            "/rig/saber-knight-rig.json",
        ):
            self.assertIn(route, STATIC)
        self.assertIn("/brand/saber-knight-reference.webp", BRAND_ASSETS)
        self.assertIn("/brand/saber-knight-actions-atlas.webp", BRAND_ASSETS)

        with ExitStack() as stack:
            tmp_dir = stack.enter_context(tempfile.TemporaryDirectory(prefix="avalon-4b-http-"))
            state = init(Path(tmp_dir) / "relay", seed_demo=True)
            relay = stack.enter_context(Relay(("127.0.0.1", 0), state, enable_peer_runtime=False))
            th = threading.Thread(target=relay.serve_forever, daemon=True)
            th.start()
            stack.callback(th.join, 5.0)
            stack.callback(relay.shutdown)

            conn = http.client.HTTPConnection("127.0.0.1", relay.server_port, timeout=5)
            stack.callback(conn.close)

            expected_routes = [
                ("/", "text/html"),
                ("/saber-showcase", "text/html"),
                ("/saber-showcase.html", "text/html"),
                ("/saber-showcase.css", "text/css"),
                ("/saber-showcase.js", "application/javascript"),
                ("/starlight-rig.js", "application/javascript"),
                ("/saber-director.js", "application/javascript"),
                ("/live2d-bridge.js", "application/javascript"),
                ("/saber-pet.js", "application/javascript"),
                ("/rig/saber-knight-rig.json", "application/json"),
                ("/brand/saber-knight-reference.webp", "image/webp"),
                ("/brand/saber-knight-rig-atlas.webp", "image/webp"),
                ("/brand/saber-knight-poses-atlas.webp", "image/webp"),
                ("/brand/saber-knight-actions-atlas.webp", "image/webp"),
                ("/brand/saber-penguin-rig-atlas.webp", "image/webp"),
                ("/brand/mascot/saber-mascot-paws.webp", "image/webp"),
                ("/brand/asset-manifest.json", "application/json"),
            ]
            for route, mime_prefix in expected_routes:
                if route.endswith(".webp"):
                    mime_prefix = "image/svg+xml"
                conn.request("GET", route)
                res = conn.getresponse()
                body = res.read()
                self.assertEqual(res.status, 200, f"GET {route} returned {res.status}")
                self.assertGreater(len(body), 0, f"GET {route} returned empty body")
                ctype = res.getheader("Content-Type") or ""
                self.assertTrue(ctype.startswith(mime_prefix), f"{route} Content-Type={ctype}, want {mime_prefix}")
                csp = res.getheader("Content-Security-Policy") or ""
                self.assertIn("default-src 'self'", csp, f"Missing strict CSP on {route}")
                self.assertEqual(res.getheader("X-Content-Type-Options"), "nosniff")
                self.assertEqual(res.getheader("Referrer-Policy"), "no-referrer")

                if route == "/rig/saber-knight-rig.json":
                    rig_doc = json.loads(body.decode("utf-8"))
                    self.assertEqual(rig_doc.get("schema"), "avalon.saber.25d.rig/v1")
                    self.assertIn("penguin", rig_doc)
                    self.assertIn("facialStack", rig_doc)
                    self.assertIn("actions", rig_doc.get("atlases", {}))
                    self.assertEqual(
                        rig_doc["atlases"]["actions"].get("web_url"),
                        "/brand/saber-knight-actions-atlas.webp",
                    )
                    poses_doc = rig_doc.get("poses", {})
                    for pk in ("wave", "read", "sword", "sleep", "leap", "command", "note", "guard"):
                        self.assertIn(pk, poses_doc, f"Missing pose '{pk}' in rig poses")
                        sr = poses_doc[pk].get("src", {})
                        self.assertGreater(sr.get("w", 0), 100)
                        self.assertGreater(sr.get("h", 0), 100)
                        self.assertIn("penguinSync", poses_doc[pk])
                elif route == "/brand/asset-manifest.json":
                    man = json.loads(body.decode("utf-8"))
                    chars = {c["id"]: c for c in man.get("character_assets", [])}
                    for cid in (
                        "saber-knight-rig-atlas",
                        "saber-knight-poses-atlas",
                        "saber-knight-actions-atlas",
                        "saber-penguin-rig-atlas",
                        "saber-knight-reference",
                    ):
                        self.assertIn(cid, chars)
                        self.assertTrue(chars[cid]["available"], f"{cid} should be available=True")
                    mascots = {m["id"]: m for m in man.get("mascot_assets", [])}
                    self.assertEqual(mascots["saber-mascot-paws"].get("asset_kind"), "2d-master-foreground-paws")
                    self.assertTrue(mascots["saber-mascot-paws"]["available"])

    def test_03_starlight_rig_webgl2_budget_5stack_order_freeze_and_host_tiers(self) -> None:
        if not shutil.which("node"):
            self.skipTest("Node unavailable")
        rig_json_path = WEB_DIR / "rig" / "saber-knight-rig.json"
        script = r"""
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const webDir = process.argv[1];
const rigSpec = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));

let glCreateCount = 0;
const glDrawLog = [];
const glUniforms = {};
let premulUploads = 0;
let premulBlendSet = false;
let rafCount = 0;
let reducedMatches = false;

function makeGl() {
  glCreateCount++;
  const state = { curProg: null };
  return {
    VERTEX_SHADER: 1, FRAGMENT_SHADER: 2, COMPILE_STATUS: 3, LINK_STATUS: 4,
    TEXTURE_2D: 5, TEXTURE_WRAP_S: 6, TEXTURE_WRAP_T: 7, CLAMP_TO_EDGE: 8,
    TEXTURE_MIN_FILTER: 9, TEXTURE_MAG_FILTER: 10, LINEAR: 11, RGBA: 12,
    UNSIGNED_BYTE: 13, UNPACK_FLIP_Y_WEBGL: 14, UNPACK_PREMULTIPLY_ALPHA_WEBGL: 15,
    TEXTURE0: 16, TRIANGLES: 17, UNSIGNED_SHORT: 18, BLEND: 19, ONE: 20,
    ONE_MINUS_SRC_ALPHA: 21, COLOR_BUFFER_BIT: 22, ARRAY_BUFFER: 23,
    ELEMENT_ARRAY_BUFFER: 24, STATIC_DRAW: 25, DYNAMIC_DRAW: 26, FLOAT: 27,
    isContextLost: () => false,
    createShader: t => ({ t }),
    shaderSource() {},
    compileShader() {},
    getShaderParameter: () => true,
    deleteShader() {},
    createProgram: () => ({ id: Math.random(), uniforms: {} }),
    attachShader() {},
    linkProgram() {},
    getProgramParameter: () => true,
    deleteProgram() {},
    createVertexArray: () => ({}),
    deleteVertexArray() {},
    bindVertexArray() {},
    createBuffer: () => ({}),
    deleteBuffer() {},
    bindBuffer() {},
    bufferData() {},
    enableVertexAttribArray() {},
    vertexAttribPointer() {},
    getUniformLocation: (_p, n) => n,
    createTexture: () => ({}),
    deleteTexture() {},
    bindTexture() {},
    texParameteri() {},
    texImage2D() {},
    pixelStorei(k, v) { if (k === 15 && v === true) premulUploads++; },
    viewport() {},
    clearColor() {},
    clear() {},
    enable() {},
    blendFunc(a, b) { if (a === 20 && b === 21) premulBlendSet = true; },
    useProgram(p) { state.curProg = p; },
    activeTexture() {},
    uniform1i(loc, v) { if (state.curProg) state.curProg.uniforms[loc] = v; },
    uniform1f(loc, v) { if (state.curProg) state.curProg.uniforms[loc] = v; glUniforms[loc] = v; },
    uniform2f(loc, a, b) { if (state.curProg) state.curProg.uniforms[loc] = [a, b]; },
    uniform4f(loc, a, b, c, d) { if (state.curProg) state.curProg.uniforms[loc] = [a, b, c, d]; },
    drawElements(_mode, count) {
      const u = state.curProg ? state.curProg.uniforms : {};
      glDrawLog.push({
        kind: 'elements',
        count,
        mode: u.uDeformMode,
        src: u.uSrcRect ? u.uSrcRect.slice() : null,
        scleraSrc: u.uScleraSrc ? u.uScleraSrc.slice() : null,
        creaseTrim: u.uCreaseTrimPx || 0,
        blink: u.uBlink,
      });
    },
    drawArrays(_mode, _first, count) {
      glDrawLog.push({ kind: 'fx', count });
    },
  };
}

function make2dCtx() {
  return {
    save() {}, restore() {}, setTransform() {}, clearRect() {}, scale() {},
    translate() {}, rotate() {}, setLineDash() {}, beginPath() {}, arc() {},
    ellipse() {}, moveTo() {}, lineTo() {}, quadraticCurveTo() {}, closePath() {},
    clip() {}, fillRect() {}, drawImage() {}, fill() {}, stroke() {},
    createRadialGradient() { return { addColorStop() {} }; },
    createLinearGradient() { return { addColorStop() {} }; },
  };
}

function makeCanvas(w = 480, h = 480) {
  const listeners = new Map();
  let ctxKind = null;
  let ctxObj = null;
  return {
    tagName: 'CANVAS',
    width: w,
    height: h,
    clientWidth: w,
    clientHeight: h,
    hidden: false,
    isConnected: true,
    dataset: {},
    parentElement: {
      clientWidth: w,
      clientHeight: h,
      hidden: false,
      isConnected: true,
      closest: () => null,
      getBoundingClientRect: () => ({ left: 0, top: 0, width: w, height: h }),
    },
    closest: () => null,
    getBoundingClientRect: () => ({ left: 0, top: 0, width: w, height: h }),
    addEventListener(t, fn) { const a = listeners.get(t) || []; a.push(fn); listeners.set(t, a); },
    removeEventListener() {},
    getContext(kind) {
      if (ctxKind && ctxKind !== kind) return null;
      ctxKind = kind;
      if (!ctxObj) ctxObj = kind === 'webgl2' ? makeGl() : make2dCtx();
      return ctxObj;
    },
  };
}

class FakeImage {
  constructor() { this._src = ''; this.naturalWidth = 0; this.naturalHeight = 0; }
  set src(val) {
    this._src = val;
    if (val.includes('rig-atlas')) { this.naturalWidth = 1280; this.naturalHeight = 1280; }
    else if (val.includes('poses-atlas')) { this.naturalWidth = 1024; this.naturalHeight = 1024; }
    else if (val.includes('penguin-rig-atlas')) { this.naturalWidth = 1024; this.naturalHeight = 768; }
    else { this.naturalWidth = 512; this.naturalHeight = 512; }
    if (typeof this.onload === 'function') this.onload();
  }
  get src() { return this._src; }
}

const bgCanvas = { id: 'sanctuary-shader-bg', hidden: false, isConnected: true };
const doc = {
  readyState: 'complete',
  hidden: false,
  documentElement: { dataset: {} },
  createElement: tag => (tag === 'canvas' ? makeCanvas(320, 320) : { dataset: {}, style: undefined, append() {}, setAttribute() {} }),
  createElementNS: () => ({ setAttribute() {}, append() {} }),
  getElementById: id => (id === 'sanctuary-shader-bg' ? bgCanvas : null),
  addEventListener() {},
  removeEventListener() {},
};

const ctx = {
  window: null,
  document: doc,
  URL,
  Image: FakeImage,
  Float32Array, Uint16Array,
  fetch: async url => {
    if (String(url).includes('saber-knight-rig.json')) {
      return { ok: true, json: async () => rigSpec };
    }
    return { ok: true, json: async () => ({ character_assets: [], mascot_assets: [] }) };
  },
  localStorage: { getItem: () => null, setItem() {} },
  matchMedia: q => ({
    get matches() { return String(q || '').includes('prefers-reduced-motion') ? reducedMatches : false; },
    addEventListener() {},
    removeEventListener() {},
  }),
  performance: { now: () => 5000 },
  requestAnimationFrame: () => { rafCount++; return rafCount; },
  cancelAnimationFrame() {},
  setTimeout: () => 1,
  clearTimeout() {},
  addEventListener() {},
  removeEventListener() {},
  avalonSanctuary: { getCompositorState: () => ({ active: true }) },
  console, Object, Array, String, Number, Boolean, Math, Set, Map, Promise, RegExp, Date,
};
ctx.window = ctx;
ctx.globalThis = ctx;
ctx.location = { href: 'http://127.0.0.1:8765/' };
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(path.join(webDir, 'starlight-rig.js'), 'utf8'), ctx);
vm.runInContext(fs.readFileSync(path.join(webDir, 'live2d-bridge.js'), 'utf8'), ctx);

async function run() {
  await ctx.AvalonStarlightRig.loadResources();

  // 1. Global WebGL2 budget test: host bg=1 + rig1(prio 10)=1 -> total=2; rig2(prio 4) MUST fall back to canvas2d!
  const c1 = makeCanvas(512, 512);
  const c1_2d = makeCanvas(512, 512);
  const rig1 = ctx.AvalonStarlightRig.create(c1, { canvas2d: c1_2d, mountMode: 'direct', priority: 10, autoRun: false });
  const c2 = makeCanvas(320, 320);
  const rig2 = ctx.AvalonStarlightRig.create(c2, { mountMode: 'direct', priority: 4, autoRun: false });
  const d1 = rig1.getDiagnostics();
  const d2 = rig2.getDiagnostics();
  const totalWithTwoRigs = ctx.AvalonStarlightRig.getActiveWebGL2ContextCount();

  // Higher priority rig3 (prio 20) preempts rig1 -> rig1 yields to canvas2d, total STILL <= 2!
  const c3 = makeCanvas(640, 640);
  const c3_2d = makeCanvas(640, 640);
  const rig3 = ctx.AvalonStarlightRig.create(c3, { canvas2d: c3_2d, mountMode: 'direct', priority: 20, autoRun: false });
  const d1AfterPreempt = rig1.getDiagnostics();
  const d3 = rig3.getDiagnostics();
  const totalAfterPreempt = ctx.AvalonStarlightRig.getActiveWebGL2ContextCount();

  // 2. Verify 5-layer zOrder draw sequence & half-blink crease trim on WebGL2!
  rig3.setExpression('angry');
  rig3.setBlinkOverride(0.5);
  rig3.setGazeOverride(1, 0);
  glDrawLog.length = 0;
  rig3.renderOnce(5000);

  const srcKeyOf = rect => {
    if (!rect) return null;
    for (const [k, v] of Object.entries(rigSpec.sprites)) {
      if (v.src && v.src.x === rect[0] && v.src.y === rect[1] && v.src.w === rect[2] && v.src.h === rect[3]) return k;
    }
    return null;
  };
  const drawSeq = glDrawLog.map(d => {
    if (d.kind === 'fx') return 'FX';
    if (d.scleraSrc) return `EYE:${srcKeyOf(d.scleraSrc)}`;
    return srcKeyOf(d.src) || `mode:${d.mode}`;
  });
  const halfBlinkLashTrims = glDrawLog.filter(d => d.creaseTrim === 8).length;

  // 3. Full blink (100%) uses eye_closed_left/right; Happy uses eye_closed_smile + mouth_4 + brow_happy
  rig3.setExpression('calm');
  rig3.setBlinkOverride(1.0);
  glDrawLog.length = 0;
  rig3.renderOnce(5100);
  const fullBlinkSeq = glDrawLog.map(d => srcKeyOf(d.src)).filter(Boolean);

  rig3.setBlinkOverride(null);
  rig3.setExpression('happy');
  glDrawLog.length = 0;
  rig3.renderOnce(5200);
  const happySeq = glDrawLog.map(d => srcKeyOf(d.src)).filter(Boolean);

  // 4. 120ms deterministic pose transition & pat freeze + hit testing
  glDrawLog.length = 0;
  rig3.triggerPoseTransitionFreeze('wave', 120);
  const frozenPoseDiag = rig3.getDiagnostics();
  const frozenPoseHasFx = glDrawLog.some(d => d.kind === 'fx' && d.count > 20);
  rig3.clearFreeze(true);
  const afterPoseClear = rig3.getDiagnostics().pose;

  rig3.triggerPat('head', { freezeAtMs: 120 });
  const frozenPatDiag = rig3.getDiagnostics();
  rig3.clearFreeze(true);

  const hits = {
    penguin: rig3.hitTestCanonical(744, 830, true),
    head: rig3.hitTestCanonical(508, 280, true),
    body: rig3.hitTestCanonical(508, 650, true),
    empty: rig3.hitTestCanonical(20, 20, true),
  };

  // 5. Switch renderer preference to canvas2d -> releases WebGL2 slot
  rig3.setRendererPreference('canvas2d');
  const rigGlAfter2d = ctx.AvalonStarlightRig.getRigWebGL2ContextCount();
  rig3.destroy();
  rig2.destroy();
  rig1.destroy();

  // 6. Host live2d-bridge Tier-A (knight) vs Tier-B (scholar) delegation & diagnostics
  const hostCanvas = makeCanvas(280, 280);
  const bridgeRig = ctx.AvalonAvatarPipeline.createAvatarRig(hostCanvas, { formId: 'knight', variant: 'stage', autoDiscover: false });
  const diagKnight = bridgeRig.getDiagnostics();
  bridgeRig.setForm('scholar');
  const diagScholar = bridgeRig.getDiagnostics();
  const rigGlAfterScholar = ctx.AvalonStarlightRig.getRigWebGL2ContextCount();
  bridgeRig.destroy();

  // 7. Reduced-motion keeps 0 continuous rAF while still rendering explicit manual overrides
  reducedMatches = true;
  const rafBeforeRm = rafCount;
  const cRm = makeCanvas(400, 400);
  const rigRm = ctx.AvalonStarlightRig.create(cRm, { mountMode: 'direct', renderer: 'canvas2d', autoRun: true });
  rigRm.setBlinkOverride(0.5);
  rigRm.setPose('sword');
  const rmDiag = rigRm.getDiagnostics();
  const rafDeltaRm = rafCount - rafBeforeRm;
  rigRm.destroy();

  console.log(JSON.stringify({
    premulUploads,
    premulBlendSet,
    d1: { mode: d1.rendererMode, activeGl: d1.activeWebGL2Contexts },
    d2: { mode: d2.rendererMode, activeGl: d2.activeWebGL2Contexts },
    totalWithTwoRigs,
    d1AfterPreempt: d1AfterPreempt.rendererMode,
    d3: { mode: d3.rendererMode, activeGl: d3.activeWebGL2Contexts },
    totalAfterPreempt,
    drawSeq,
    halfBlinkLashTrims,
    fullBlinkSeq,
    happySeq,
    frozenPoseDiag: { frozen: frozenPoseDiag.frozen, label: frozenPoseDiag.frozenLabel },
    frozenPoseHasFx,
    afterPoseClear,
    frozenPatDiag: { frozen: frozenPatDiag.frozen, label: frozenPatDiag.frozenLabel },
    hits,
    rigGlAfter2d,
    diagKnight: { rigTier: diagKnight.rigTier, supportsBlinkGaze: diagKnight.supportsBlinkGaze, rendererMode: diagKnight.rendererMode },
    diagScholar: { rigTier: diagScholar.rigTier, supportsBlinkGaze: diagScholar.supportsBlinkGaze },
    rigGlAfterScholar,
    rmDiag: { reducedMotion: rmDiag.reducedMotion, blink: rmDiag.blink, pose: rmDiag.pose, fps: rmDiag.fps },
    rafDeltaRm,
  }));
}
run().catch(e => { console.error(e); process.exit(1); });
"""
        out = _run_node(script, str(WEB_DIR), str(rig_json_path))
        self.assertGreaterEqual(out["premulUploads"], 3)
        self.assertTrue(out["premulBlendSet"])
        self.assertEqual(out["d1"]["mode"], "webgl2")
        self.assertEqual(out["d2"]["mode"], "canvas2d")
        self.assertEqual(out["totalWithTwoRigs"], 2)
        self.assertEqual(out["d1AfterPreempt"], "canvas2d")
        self.assertEqual(out["d3"]["mode"], "webgl2")
        self.assertEqual(out["totalAfterPreempt"], 2)

        seq = out["drawSeq"]
        self.assertIn("ribbon_tails", seq)
        self.assertIn("body_base", seq)
        self.assertIn("EYE:eye_white_left", seq)
        self.assertIn("front_bangs_overlay", seq)
        self.assertIn("brow_angry", seq)
        self.assertIn("ahoge", seq)
        # Strict 5-layer zOrder invariants:
        self.assertLess(seq.index("ribbon_tails"), seq.index("body_base"))
        self.assertLess(seq.index("body_base"), seq.index("EYE:eye_white_left"))
        self.assertLess(seq.index("EYE:eye_white_left"), seq.index("front_bangs_overlay"))
        self.assertLess(seq.index("front_bangs_overlay"), seq.index("brow_angry"))
        self.assertLess(seq.index("brow_angry"), seq.index("ahoge"))
        # Zero double-brow ghosting: only brow_angry drawn, never brow_normal simultaneously
        self.assertNotIn("brow_normal", seq)
        # 50% half-blink trims upper lid crease on both eyes (zero double-lid ghosting)
        self.assertEqual(out["halfBlinkLashTrims"], 2)

        self.assertIn("eye_closed_left", out["fullBlinkSeq"])
        self.assertIn("eye_closed_right", out["fullBlinkSeq"])
        self.assertIn("eye_closed_smile_left", out["happySeq"])
        self.assertIn("eye_closed_smile_right", out["happySeq"])
        self.assertIn("mouth_4", out["happySeq"])
        self.assertIn("brow_happy", out["happySeq"])

        self.assertTrue(out["frozenPoseDiag"]["frozen"])
        self.assertIn("120ms", out["frozenPoseDiag"]["label"])
        self.assertTrue(out["frozenPoseHasFx"])
        self.assertEqual(out["afterPoseClear"], "wave")
        self.assertTrue(out["frozenPatDiag"]["frozen"])
        self.assertIn("pat:head@120ms", out["frozenPatDiag"]["label"])

        self.assertEqual(out["hits"], {"penguin": "penguin", "head": "head", "body": "body", "empty": None})
        self.assertEqual(out["rigGlAfter2d"], 0)
        self.assertEqual(out["diagKnight"]["rigTier"], "tier-a")
        self.assertTrue(out["diagKnight"]["supportsBlinkGaze"])
        self.assertEqual(out["diagKnight"]["rendererMode"], "layered-rig")
        self.assertEqual(out["diagScholar"]["rigTier"], "tier-b")
        self.assertFalse(out["diagScholar"]["supportsBlinkGaze"])
        self.assertEqual(out["rigGlAfterScholar"], 0)

        self.assertTrue(out["rmDiag"]["reducedMotion"])
        self.assertEqual(out["rmDiag"]["blink"], 0.5)
        self.assertEqual(out["rmDiag"]["pose"], "sword")
        self.assertEqual(out["rmDiag"]["fps"], 0)
        self.assertEqual(out["rafDeltaRm"], 0)

    def test_04_standalone_pet_canvas2d_zero_webgl2_and_showcase_api(self) -> None:
        if not shutil.which("node"):
            self.skipTest("Node unavailable")
        rig_json_path = WEB_DIR / "rig" / "saber-knight-rig.json"
        script = r"""
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const webDir = process.argv[1];
const rigSpec = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));

let glAttempts = 0;
let drawImageCalls = 0;

function make2dCtx() {
  return {
    save() {}, restore() {}, setTransform() {}, clearRect() {}, scale() {},
    translate() {}, rotate() {}, setLineDash() {}, beginPath() {}, arc() {},
    ellipse() {}, moveTo() {}, lineTo() {}, quadraticCurveTo() {}, closePath() {},
    clip() {}, fillRect() {}, fill() {}, stroke() {},
    drawImage() { drawImageCalls++; },
    createRadialGradient() { return { addColorStop() {} }; },
    createLinearGradient() { return { addColorStop() {} }; },
  };
}

function makeEl(tag, id = '') {
  const listeners = new Map();
  const node = {
    tagName: String(tag || 'DIV').toUpperCase(),
    id,
    className: '',
    textContent: '',
    value: '0',
    hidden: false,
    width: 196,
    height: 196,
    clientWidth: 196,
    clientHeight: 196,
    children: [],
    dataset: {},
    attributes: {},
    isConnected: true,
    classList: { toggle() {}, add() {}, remove() {}, contains: () => false },
    setAttribute(k, v) { this.attributes[k] = String(v); },
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attributes, k) ? this.attributes[k] : null; },
    addEventListener(t, fn) { const a = listeners.get(t) || []; a.push(fn); listeners.set(t, a); },
    removeEventListener() {},
    dispatchEvent(ev) { for (const fn of (listeners.get(ev.type) || [])) fn(ev); },
    closest: () => null,
    contains: () => false,
    getBoundingClientRect: () => ({ left: 0, top: 0, width: 196, height: 196 }),
    getContext(kind) {
      if (kind === 'webgl2') { glAttempts++; return null; }
      return make2dCtx();
    },
    animate: () => ({ cancel() {} }),
    append(...items) { for (const it of items) if (it) { it.parentElement = this; this.children.push(it); } },
    replaceChildren(...items) { this.children = []; this.append(...items); },
  };
  return node;
}

class FakeImage {
  constructor() { this._src = ''; this.naturalWidth = 0; this.naturalHeight = 0; }
  set src(val) {
    this._src = val;
    this.naturalWidth = 1024;
    this.naturalHeight = 1024;
    if (typeof this.onload === 'function') this.onload();
  }
  get src() { return this._src; }
}

const petRoot = makeEl('div', 'saber-pet-root');
const doc = {
  readyState: 'complete',
  hidden: false,
  body: makeEl('body'),
  documentElement: makeEl('html'),
  createElement: tag => makeEl(tag),
  createElementNS: (_ns, tag) => makeEl(tag),
  getElementById: id => (id === 'saber-pet-root' ? petRoot : null),
  querySelectorAll: () => [],
  addEventListener() {},
  removeEventListener() {},
};

const ctx = {
  window: null,
  document: doc,
  URL,
  Image: FakeImage,
  Float32Array, Uint16Array,
  fetch: async () => ({ ok: true, json: async () => rigSpec }),
  localStorage: { getItem: () => null, setItem() {} },
  matchMedia: () => ({ matches: true, addEventListener() {}, removeEventListener() {} }),
  performance: { now: () => 2000 },
  requestAnimationFrame: () => 0,
  cancelAnimationFrame() {},
  setTimeout: () => 1,
  clearTimeout() {},
  setInterval: () => 1,
  clearInterval() {},
  addEventListener() {},
  removeEventListener() {},
  console, Object, Array, String, Number, Boolean, Math, Set, Map, Promise, RegExp, Date,
};
ctx.window = ctx;
ctx.globalThis = ctx;
ctx.location = { href: 'http://127.0.0.1:8765/?pet=1' };
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(path.join(webDir, 'starlight-rig.js'), 'utf8'), ctx);
vm.runInContext(fs.readFileSync(path.join(webDir, 'saber-pet.js'), 'utf8'), ctx);

async function run() {
  await ctx.AvalonStarlightRig.loadResources();
  ctx.avalonPet.setTelemetry({ me: { id: 'owner' }, activeTasks: 1 });
  ctx.avalonPet.pulse({ tone: 'ok', message: '完成' });
  const petRigGl = ctx.AvalonStarlightRig.getRigWebGL2ContextCount();
  const petForm = ctx.avalonPet.getForm();
  ctx.avalonPet.destroy();
  console.log(JSON.stringify({
    glAttempts,
    petRigGl,
    petForm,
    drawImageCalls,
  }));
}
run().catch(e => { console.error(e); process.exit(1); });
"""
        out = _run_node(script, str(WEB_DIR), str(rig_json_path))
        self.assertEqual(out["glAttempts"], 0, "?pet=1 MUST NOT even attempt WebGL2 context creation")
        self.assertEqual(out["petRigGl"], 0)
        self.assertEqual(out["petForm"], "knight")
        self.assertGreater(out["drawImageCalls"], 5)

    def test_05_canvas2d_5stack_clipping_and_showcase_controller(self) -> None:
        if not shutil.which("node"):
            self.skipTest("Node unavailable")
        rig_json_path = WEB_DIR / "rig" / "saber-knight-rig.json"
        script = r"""
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const webDir = process.argv[1];
const rigSpec = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));

const compositeOps = [];
const c2dDrawSprites = [];

function srcKeyOf(sx, sy, sw, sh) {
  for (const [k, v] of Object.entries(rigSpec.sprites)) {
    if (v.src && v.src.x === sx && v.src.y === sy && v.src.w === sw && v.src.h === sh) return k;
  }
  return null;
}

function make2dCtx(isMain) {
  let gco = 'source-over';
  return {
    get globalCompositeOperation() { return gco; },
    set globalCompositeOperation(v) { gco = v; compositeOps.push(v); },
    save() {}, restore() {}, setTransform() {}, clearRect() {}, scale() {},
    translate() {}, rotate() {}, setLineDash() {}, beginPath() {}, arc() {},
    ellipse() {}, moveTo() {}, lineTo() {}, quadraticCurveTo() {}, closePath() {},
    clip() {}, fillRect() {}, fill() {}, stroke() {},
    drawImage(_img, sx, sy, sw, sh) {
      if (isMain && typeof sx === 'number' && typeof sh === 'number') {
        const key = srcKeyOf(sx, sy, sw, sh);
        if (key) c2dDrawSprites.push(key);
      }
    },
    createRadialGradient() { return { addColorStop() {} }; },
    createLinearGradient() { return { addColorStop() {} }; },
  };
}

const idMap = new Map();
function makeEl(tag, id = '') {
  const listeners = new Map();
  const node = {
    tagName: String(tag || 'DIV').toUpperCase(),
    id,
    className: '',
    textContent: '',
    value: '0',
    hidden: false,
    width: 640,
    height: 640,
    clientWidth: 640,
    clientHeight: 640,
    children: [],
    dataset: {},
    attributes: {},
    isConnected: true,
    classList: { toggle() {}, add() {}, remove() {}, contains: () => false },
    setAttribute(k, v) { this.attributes[k] = String(v); },
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attributes, k) ? this.attributes[k] : null; },
    addEventListener(t, fn) { const a = listeners.get(t) || []; a.push(fn); listeners.set(t, a); },
    removeEventListener() {},
    dispatchEvent(ev) { for (const fn of (listeners.get(ev.type) || [])) fn(ev); },
    closest: () => null,
    contains: () => false,
    getBoundingClientRect: () => ({ left: 0, top: 0, width: 640, height: 640 }),
    getContext(kind) {
      if (kind === '2d') return make2dCtx(id === 'showcase-2d-canvas');
      return null;
    },
    append(...items) { for (const it of items) if (it) { it.parentElement = this; this.children.push(it); } },
    replaceChildren(...items) { this.children = []; this.append(...items); },
  };
  if (id) idMap.set(id, node);
  return node;
}

class FakeImage {
  constructor() { this._src = ''; this.naturalWidth = 0; this.naturalHeight = 0; }
  set src(val) {
    this._src = val;
    this.naturalWidth = 1024;
    this.naturalHeight = 1024;
    if (typeof this.onload === 'function') this.onload();
  }
  get src() { return this._src; }
}

const ids = [
  'sc-tier-badge', 'hud-fps', 'hud-gl', 'hud-backend', 'hud-tier', 'hud-rm',
  'sc-stage-deck', 'sc-live-frame', 'sc-live-label', 'sc-live-state-pill',
  'sc-stage-viewport', 'sc-live-zoom-layer', 'showcase-webgl-canvas', 'showcase-2d-canvas',
  'sc-freeze-banner', 'sc-interaction-toast', 'sc-zoom-readout', 'sc-ref-frame',
  'sc-ref-img', 'sc-ref-zoom-readout', 'sc-form-sub', 'sc-tier-note',
  'sc-panel-expression', 'sc-panel-pose', 'sc-panel-blink', 'sc-panel-mouth',
  'btn-gaze-follow', 'btn-blink-auto', 'slider-blink', 'out-blink',
  'btn-speak-demo', 'slider-mouth', 'out-mouth', 'btn-compare-ref',
  'btn-pat-saber', 'btn-pat-penguin', 'btn-freeze-pat', 'btn-freeze-pose', 'btn-resume-live',
];
for (const id of ids) makeEl(id.includes('canvas') ? 'canvas' : 'div', id);
idMap.get('sc-live-zoom-layer').append(idMap.get('showcase-webgl-canvas'), idMap.get('showcase-2d-canvas'));

const doc = {
  readyState: 'complete',
  hidden: false,
  body: makeEl('body'),
  documentElement: makeEl('html'),
  createElement: tag => makeEl(tag),
  createElementNS: (_ns, tag) => makeEl(tag),
  getElementById: id => idMap.get(id) || null,
  querySelectorAll: () => [],
  addEventListener() {},
  removeEventListener() {},
};

const ctx = {
  window: null,
  document: doc,
  URL,
  Image: FakeImage,
  Float32Array, Uint16Array,
  fetch: async url => {
    if (String(url).includes('saber-knight-rig.json')) return { ok: true, json: async () => rigSpec };
    return { ok: true, json: async () => ({ character_assets: [], mascot_assets: [] }) };
  },
  localStorage: { getItem: () => null, setItem() {} },
  matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }),
  performance: { now: () => 3000 },
  requestAnimationFrame: () => 1,
  cancelAnimationFrame() {},
  setTimeout: () => 1,
  clearTimeout() {},
  setInterval: () => 1,
  clearInterval() {},
  addEventListener() {},
  removeEventListener() {},
  console, Object, Array, String, Number, Boolean, Math, Set, Map, Promise, RegExp, Date,
};
ctx.window = ctx;
ctx.globalThis = ctx;
ctx.location = { href: 'http://127.0.0.1:8765/saber-showcase' };
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(path.join(webDir, 'starlight-rig.js'), 'utf8'), ctx);
vm.runInContext(fs.readFileSync(path.join(webDir, 'live2d-bridge.js'), 'utf8'), ctx);
vm.runInContext(fs.readFileSync(path.join(webDir, 'saber-showcase.js'), 'utf8'), ctx);

async function run() {
  await ctx.AvalonStarlightRig.loadResources();
  const api = ctx.__SABER_SHOWCASE__;

  // Exercise Canvas 2D fallback 5-layer stack + half-blink clipping
  api.setExpression('angry');
  c2dDrawSprites.length = 0;
  compositeOps.length = 0;
  api.setBlink(0.5);
  const halfBlinkSprites = c2dDrawSprites.slice();
  const usedSourceAtop = compositeOps.includes('source-atop');
  const usedDestOut = compositeOps.includes('destination-out');

  // Exercise all showcase controls cleanly
  api.setBackground('white');
  api.setZoom(2);
  api.setCompare(true);
  api.setGazePreset('right');
  api.setMouth(3);
  api.setSpeakingDemo(true);
  api.setSpeakingDemo(false);
  api.freezePat120();
  const patFrozen = api.getDiagnostics().frozen;
  api.freezePoseTransition120('sword');
  const poseFrozen = api.getDiagnostics().frozen;
  api.resumeLive();
  const afterResumePose = api.getDiagnostics().pose;

  // Switch to Tier-B scholar and verify honest diagnostics
  api.setForm('scholar');
  const scholarDiag = api.getDiagnostics();
  api.setForm('knight');
  const knightDiag = api.getDiagnostics();

  console.log(JSON.stringify({
    halfBlinkSprites,
    usedSourceAtop,
    usedDestOut,
    bgAttr: idMap.get('sc-stage-deck').dataset.stageBg,
    zoomAttr: idMap.get('sc-stage-deck').dataset.zoom,
    compareAttr: idMap.get('sc-stage-deck').dataset.compare,
    refHidden: idMap.get('sc-ref-frame').hidden,
    patFrozen,
    poseFrozen,
    afterResumePose,
    scholarTier: scholarDiag.rigTier,
    scholarBlinkGaze: scholarDiag.supportsBlinkGaze,
    knightTier: knightDiag.rigTier,
    knightBlinkGaze: knightDiag.supportsBlinkGaze,
  }));
}
run().catch(e => { console.error(e); process.exit(1); });
"""
        out = _run_node(script, str(WEB_DIR), str(rig_json_path))
        self.assertTrue(out["usedSourceAtop"], "Canvas 2D must clip iris via source-atop inside L2 sclera")
        self.assertTrue(out["usedDestOut"], "Canvas 2D must apply destination-out curved blink & crease trim")
        sp = out["halfBlinkSprites"]
        self.assertIn("ribbon_tails", sp)
        self.assertIn("front_bangs_overlay", sp)
        self.assertIn("brow_angry", sp)
        self.assertIn("ahoge", sp)
        self.assertLess(sp.index("ribbon_tails"), sp.index("front_bangs_overlay"))
        self.assertLess(sp.index("front_bangs_overlay"), sp.index("brow_angry"))
        self.assertLess(sp.index("brow_angry"), sp.index("ahoge"))
        self.assertEqual(out["bgAttr"], "white")
        self.assertEqual(out["zoomAttr"], "2")
        self.assertEqual(out["compareAttr"], "on")
        self.assertFalse(out["refHidden"])
        self.assertTrue(out["patFrozen"])
        self.assertTrue(out["poseFrozen"])
        self.assertEqual(out["afterResumePose"], "sword")
        self.assertEqual(out["scholarTier"], "tier-b")
        self.assertFalse(out["scholarBlinkGaze"])
        self.assertEqual(out["knightTier"], "tier-a")
        self.assertTrue(out["knightBlinkGaze"])

    def test_06_showcase_hidden_layout_sleep_bounds_and_compare_align(self) -> None:
        css = (WEB_DIR / "saber-showcase.css").read_text(encoding="utf-8")
        self.assertRegex(
            css,
            r"\[hidden\]\s*\{\s*display\s*:\s*none\s*!important\s*;",
            "saber-showcase.css must enforce [hidden] { display: none !important; } so flex/block rules never leak hidden frames or paired canvases",
        )
        self.assertRegex(
            css,
            r"\.sc-stage-canvas\s*\{[^}]*position\s*:\s*absolute\s*;[^}]*inset\s*:\s*0\s*;",
            ".sc-stage-canvas must stack paired WebGL2 and Canvas 2D surfaces cleanly via position:absolute; inset:0",
        )

        if not shutil.which("node"):
            self.skipTest("Node unavailable")
        rig_json_path = WEB_DIR / "rig" / "saber-knight-rig.json"
        script = r"""
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const webDir = process.argv[1];
const rigSpec = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));

let lastPoseDst = null;
function makeGl() {
  const state = { curProg: null };
  return {
    VERTEX_SHADER: 1, FRAGMENT_SHADER: 2, COMPILE_STATUS: 3, LINK_STATUS: 4,
    TEXTURE_2D: 5, TEXTURE_WRAP_S: 6, TEXTURE_WRAP_T: 7, CLAMP_TO_EDGE: 8,
    TEXTURE_MIN_FILTER: 9, TEXTURE_MAG_FILTER: 10, LINEAR: 11, RGBA: 12,
    UNSIGNED_BYTE: 13, UNPACK_FLIP_Y_WEBGL: 14, UNPACK_PREMULTIPLY_ALPHA_WEBGL: 15,
    TEXTURE0: 16, TRIANGLES: 17, UNSIGNED_SHORT: 18, BLEND: 19, ONE: 20,
    ONE_MINUS_SRC_ALPHA: 21, COLOR_BUFFER_BIT: 22, ARRAY_BUFFER: 23,
    ELEMENT_ARRAY_BUFFER: 24, STATIC_DRAW: 25, DYNAMIC_DRAW: 26, FLOAT: 27,
    isContextLost: () => false,
    createShader: t => ({ t }), shaderSource() {}, compileShader() {},
    getShaderParameter: () => true, deleteShader() {},
    createProgram: () => ({ uniforms: {} }), attachShader() {}, linkProgram() {},
    getProgramParameter: () => true, deleteProgram() {},
    createVertexArray: () => ({}), deleteVertexArray() {}, bindVertexArray() {},
    createBuffer: () => ({}), deleteBuffer() {}, bindBuffer() {}, bufferData() {},
    enableVertexAttribArray() {}, vertexAttribPointer() {},
    getUniformLocation: (_p, n) => n,
    createTexture: () => ({}), deleteTexture() {}, bindTexture() {},
    texParameteri() {}, texImage2D() {}, pixelStorei() {},
    viewport() {}, clearColor() {}, clear() {}, enable() {}, blendFunc() {},
    useProgram(p) { state.curProg = p; }, activeTexture() {},
    uniform1i(loc, v) { if (state.curProg) state.curProg.uniforms[loc] = v; },
    uniform1f(loc, v) { if (state.curProg) state.curProg.uniforms[loc] = v; },
    uniform2f(loc, a, b) { if (state.curProg) state.curProg.uniforms[loc] = [a, b]; },
    uniform4f(loc, a, b, c, d) { if (state.curProg) state.curProg.uniforms[loc] = [a, b, c, d]; },
    drawElements() {
      const u = state.curProg?.uniforms || {};
      if (u.uDeformMode === 5 && u.uDstRect) lastPoseDst = u.uDstRect.slice();
    },
    drawArrays() {},
  };
}
function make2dCtx() {
  return {
    save() {}, restore() {}, setTransform() {}, clearRect() {}, scale() {},
    translate() {}, rotate() {}, setLineDash() {}, beginPath() {}, arc() {},
    ellipse() {}, moveTo() {}, lineTo() {}, quadraticCurveTo() {}, closePath() {},
    clip() {}, fillRect() {}, drawImage() {}, fill() {}, stroke() {},
    createRadialGradient() { return { addColorStop() {} }; },
    createLinearGradient() { return { addColorStop() {} }; },
  };
}
function makeCanvas(w, h, hasCompanionBadge = false) {
  let ctxKind = null;
  let ctxObj = null;
  return {
    tagName: 'CANVAS', width: w, height: h, clientWidth: w, clientHeight: h,
    hidden: false, isConnected: true, dataset: {},
    parentElement: {
      clientWidth: w, clientHeight: h, hidden: false, isConnected: true,
      closest: () => null,
      querySelector: sel => (hasCompanionBadge && sel === '.sanctuary-companion-badge' ? {} : null),
      getBoundingClientRect: () => ({ left: 0, top: 0, width: w, height: h }),
    },
    closest: () => null,
    getBoundingClientRect: () => ({ left: 0, top: 0, width: w, height: h }),
    addEventListener() {}, removeEventListener() {},
    getContext(kind) {
      if (ctxKind && ctxKind !== kind) return null;
      ctxKind = kind;
      if (!ctxObj) ctxObj = kind === 'webgl2' ? makeGl() : make2dCtx();
      return ctxObj;
    },
  };
}
class FakeImage {
  constructor() { this._src = ''; this.naturalWidth = 0; this.naturalHeight = 0; }
  set src(val) {
    this._src = val;
    this.naturalWidth = val.includes('rig-atlas') ? 1280 : 1024;
    this.naturalHeight = val.includes('penguin-rig-atlas') ? 768 : (val.includes('rig-atlas') ? 1280 : 1024);
    if (typeof this.onload === 'function') this.onload();
  }
  get src() { return this._src; }
}
const doc = {
  readyState: 'complete', hidden: false, documentElement: { dataset: {} },
  createElement: tag => (tag === 'canvas' ? makeCanvas(320, 320) : { dataset: {}, append() {}, setAttribute() {} }),
  createElementNS: () => ({ setAttribute() {}, append() {} }),
  getElementById: () => null, addEventListener() {}, removeEventListener() {},
};
const ctx = {
  window: null, document: doc, URL, Image: FakeImage, Float32Array, Uint16Array,
  devicePixelRatio: 1,
  fetch: async url => ({ ok: true, json: async () => (String(url).includes('saber-knight-rig.json') ? rigSpec : { character_assets: [], mascot_assets: [] }) }),
  localStorage: { getItem: () => null, setItem() {} },
  matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }),
  performance: { now: () => 5000 },
  requestAnimationFrame: () => 1, cancelAnimationFrame() {},
  setTimeout: () => 1, clearTimeout() {},
  addEventListener() {}, removeEventListener() {},
  console, Object, Array, String, Number, Boolean, Math, Set, Map, Promise, RegExp, Date,
};
ctx.window = ctx; ctx.globalThis = ctx;
ctx.location = { href: 'http://127.0.0.1:8765/' };
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(path.join(webDir, 'starlight-rig.js'), 'utf8'), ctx);
vm.runInContext(fs.readFileSync(path.join(webDir, 'live2d-bridge.js'), 'utf8'), ctx);

async function run() {
  await ctx.AvalonStarlightRig.loadResources();

  // 1. Sleep pose bottom must be clamped inside canonical safe framing (no flat bottom clip!)
  const c = makeCanvas(600, 600);
  const rig = ctx.AvalonStarlightRig.create(c, { mountMode: 'direct', priority: 20, autoRun: false });
  rig.setPose('sleep', { instant: true });
  rig.renderOnce(5000);
  const sleepBottom = lastPoseDst ? lastPoseDst[1] + lastPoseDst[3] : 9999;

  // 2. Compare align maps canonical 1024x1024 concentrically (origin 512,512; penguin suppressed) & dprBoost=2 raises pixel buffer
  rig.setCompareAlign(true);
  rig.setDprBoost(2);
  const compareMap = rig._computeStageMapping();
  const boostedDpr = rig.dpr;
  rig.destroy();

  // 3. Host hero canvas with HTML .sanctuary-companion-badge suppresses duplicate in-canvas penguin
  const heroCanvas = makeCanvas(290, 290, true);
  const heroRig = new ctx.AvalonAvatarPipeline.LayeredRigRenderer(heroCanvas, { formId: 'knight', variant: 'hero' });
  const heroShowsPenguin = heroRig._starlightRig ? heroRig._starlightRig.showPenguin : null;
  heroRig.destroy();

  const stageCanvas = makeCanvas(256, 248, false);
  const stageRig = new ctx.AvalonAvatarPipeline.LayeredRigRenderer(stageCanvas, { formId: 'knight', variant: 'stage' });
  const stageShowsPenguin = stageRig._starlightRig ? stageRig._starlightRig.showPenguin : null;
  stageRig.destroy();

  console.log(JSON.stringify({
    sleepBottom,
    compareMap,
    boostedDpr,
    heroShowsPenguin,
    stageShowsPenguin,
  }));
}
run().catch(e => { console.error(e); process.exit(1); });
"""
        out = _run_node(script, str(WEB_DIR), str(rig_json_path))
        self.assertLessEqual(out["sleepBottom"], 956.0, f"Sleep pose bottom {out['sleepBottom']} risks clipping")
        self.assertEqual(out["compareMap"]["originX"], 512)
        self.assertEqual(out["compareMap"]["originY"], 512)
        self.assertFalse(out["compareMap"]["effPenguin"])
        self.assertEqual(out["boostedDpr"], 2)
        self.assertFalse(out["heroShowsPenguin"], "Hero with HTML .sanctuary-companion-badge should not draw duplicate penguin")
        self.assertTrue(out["stageShowsPenguin"], "Stage without HTML companion badge should render interactive penguin")

    def test_07_starlight_rig_nine_poses_actions_atlas_penguin_sync_and_bridge_unlock(self) -> None:
        if not shutil.which("node"):
            self.skipTest("Node unavailable")
        rig_json_path = WEB_DIR / "rig" / "saber-knight-rig.json"
        script = r"""
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const webDir = process.argv[1];
const rigSpec = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));

let premulUploads = 0;
const glBoundTextures = [];
const glFxCounts = [];
const c2dDrawnImages = [];

function makeGl() {
  const state = { curProg: null, boundTex: null };
  let texSeq = 0;
  return {
    VERTEX_SHADER: 1, FRAGMENT_SHADER: 2, COMPILE_STATUS: 3, LINK_STATUS: 4,
    TEXTURE_2D: 5, TEXTURE_WRAP_S: 6, TEXTURE_WRAP_T: 7, CLAMP_TO_EDGE: 8,
    TEXTURE_MIN_FILTER: 9, TEXTURE_MAG_FILTER: 10, LINEAR: 11, RGBA: 12,
    UNSIGNED_BYTE: 13, UNPACK_FLIP_Y_WEBGL: 14, UNPACK_PREMULTIPLY_ALPHA_WEBGL: 15,
    TEXTURE0: 16, TRIANGLES: 17, UNSIGNED_SHORT: 18, BLEND: 19, ONE: 20,
    ONE_MINUS_SRC_ALPHA: 21, COLOR_BUFFER_BIT: 22, ARRAY_BUFFER: 23,
    ELEMENT_ARRAY_BUFFER: 24, STATIC_DRAW: 25, DYNAMIC_DRAW: 26, FLOAT: 27,
    isContextLost: () => false,
    createShader: t => ({ t }), shaderSource() {}, compileShader() {},
    getShaderParameter: () => true, deleteShader() {},
    createProgram: () => ({ uniforms: {} }), attachShader() {}, linkProgram() {},
    getProgramParameter: () => true, deleteProgram() {},
    createVertexArray: () => ({}), deleteVertexArray() {}, bindVertexArray() {},
    createBuffer: () => ({}), deleteBuffer() {}, bindBuffer() {}, bufferData() {},
    enableVertexAttribArray() {}, vertexAttribPointer() {},
    getUniformLocation: (_p, n) => n,
    createTexture: () => ({ id: ++texSeq, src: '' }),
    deleteTexture() {},
    bindTexture(_t, tex) { state.boundTex = tex; },
    texParameteri() {},
    texImage2D(_a, _b, _c, _d, _e, img) { if (state.boundTex && img) state.boundTex.src = img.src || ''; },
    pixelStorei(k, v) { if (k === 15 && v === true) premulUploads++; },
    viewport() {}, clearColor() {}, clear() {}, enable() {}, blendFunc() {},
    useProgram(p) { state.curProg = p; }, activeTexture() {},
    uniform1i(loc, v) { if (state.curProg) state.curProg.uniforms[loc] = v; },
    uniform1f(loc, v) { if (state.curProg) state.curProg.uniforms[loc] = v; },
    uniform2f(loc, a, b) { if (state.curProg) state.curProg.uniforms[loc] = [a, b]; },
    uniform4f(loc, a, b, c, d) { if (state.curProg) state.curProg.uniforms[loc] = [a, b, c, d]; },
    drawElements() {
      const u = state.curProg?.uniforms || {};
      if (u.uDeformMode === 5 && state.boundTex) glBoundTextures.push(state.boundTex.src);
    },
    drawArrays(_m, _f, count) { glFxCounts.push(count); },
  };
}

function make2dCtx() {
  return {
    save() {}, restore() {}, setTransform() {}, clearRect() {}, scale() {},
    translate() {}, rotate() {}, setLineDash() {}, beginPath() {}, arc() {},
    ellipse() {}, moveTo() {}, lineTo() {}, quadraticCurveTo() {}, closePath() {},
    clip() {}, fillRect() {}, fill() {}, stroke() {},
    drawImage(img) { if (img && img.src) c2dDrawnImages.push(img.src); },
    createRadialGradient() { return { addColorStop() {} }; },
    createLinearGradient() { return { addColorStop() {} }; },
  };
}

function makeCanvas(w = 480, h = 480) {
  let ctxKind = null;
  let ctxObj = null;
  return {
    tagName: 'CANVAS', width: w, height: h, clientWidth: w, clientHeight: h,
    hidden: false, isConnected: true, dataset: {},
    parentElement: {
      clientWidth: w, clientHeight: h, hidden: false, isConnected: true,
      closest: () => null, querySelector: () => null,
      getBoundingClientRect: () => ({ left: 0, top: 0, width: w, height: h }),
    },
    closest: () => null,
    getBoundingClientRect: () => ({ left: 0, top: 0, width: w, height: h }),
    addEventListener() {}, removeEventListener() {},
    getContext(kind) {
      if (ctxKind && ctxKind !== kind) return null;
      ctxKind = kind;
      if (!ctxObj) ctxObj = kind === 'webgl2' ? makeGl() : make2dCtx();
      return ctxObj;
    },
  };
}

class FakeImage {
  constructor() { this._src = ''; this.naturalWidth = 0; this.naturalHeight = 0; }
  set src(val) {
    this._src = val;
    this.naturalWidth = val.includes('rig-atlas') ? 1280 : 1024;
    this.naturalHeight = val.includes('penguin-rig-atlas') ? 768 : (val.includes('rig-atlas') ? 1280 : 1024);
    if (typeof this.onload === 'function') this.onload();
  }
  get src() { return this._src; }
}

const doc = {
  readyState: 'complete', hidden: false, documentElement: { dataset: {} },
  createElement: tag => (tag === 'canvas' ? makeCanvas(320, 320) : { dataset: {}, append() {}, setAttribute() {} }),
  createElementNS: () => ({ setAttribute() {}, append() {} }),
  getElementById: () => null, addEventListener() {}, removeEventListener() {},
};

const ctx = {
  window: null, document: doc, URL, Image: FakeImage, Float32Array, Uint16Array,
  fetch: async url => ({ ok: true, json: async () => (String(url).includes('saber-knight-rig.json') ? rigSpec : { character_assets: [], mascot_assets: [] }) }),
  localStorage: { getItem: () => null, setItem() {} },
  matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }),
  performance: { now: () => 6000 },
  requestAnimationFrame: () => 1, cancelAnimationFrame() {},
  setTimeout: () => 1, clearTimeout() {},
  addEventListener() {}, removeEventListener() {},
  console, Object, Array, String, Number, Boolean, Math, Set, Map, Promise, RegExp, Date,
};
ctx.window = ctx; ctx.globalThis = ctx;
ctx.location = { href: 'http://127.0.0.1:8765/' };
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(path.join(webDir, 'starlight-rig.js'), 'utf8'), ctx);
vm.runInContext(fs.readFileSync(path.join(webDir, 'live2d-bridge.js'), 'utf8'), ctx);

async function run() {
  await ctx.AvalonStarlightRig.loadResources();
  const poses = [...ctx.AvalonStarlightRig.POSES];
  const cGl = makeCanvas(480, 480);
  const c2d = makeCanvas(480, 480);
  const rig = ctx.AvalonStarlightRig.create(cGl, { canvas2d: c2d, mountMode: 'direct', priority: 20, autoRun: false });

  const newPoses = ['leap', 'command', 'note', 'guard'];
  const glCheck = {};
  const pengSyncCheck = {};
  for (const pk of newPoses) {
    glBoundTextures.length = 0;
    glFxCounts.length = 0;
    rig.setPose(pk, { instant: true });
    const frame = rig._stepSimulation(6500, 0.016);
    rig._dispatchRender(frame);
    glCheck[pk] = {
      usedActionsAtlas: glBoundTextures.some(s => s.includes('saber-knight-actions-atlas.webp')),
      fxVertCount: glFxCounts.reduce((a, b) => a + b, 0),
    };
    pengSyncCheck[pk] = {
      scaleY: Number(frame.penguin.scaleY.toFixed(3)),
      offsetX: frame.penguin.offsetX,
      eyeMode: frame.penguin.eyeMode,
      hopY: Number(frame.penguin.hopY.toFixed(2)),
    };
  }

  // Switch to Canvas 2D backend and verify all 4 new poses render from actions atlas
  rig.setRendererPreference('canvas2d');
  const c2dCheck = {};
  for (const pk of newPoses) {
    c2dDrawnImages.length = 0;
    rig.setPose(pk, { instant: true });
    rig.renderWithDt(7000, 0.016);
    c2dCheck[pk] = c2dDrawnImages.some(s => s.includes('saber-knight-actions-atlas.webp'));
  }
  const diag = rig.getDiagnostics();
  // Narrow corridor width (164px at 1160px viewport) still renders penguin companion
  rig.cssW = 164;
  rig.cssH = 194;
  const narrowCorridorPenguin = rig._computeStageMapping().effPenguin;
  rig.destroy();

  // Verify live2d-bridge LayeredRigRenderer.setState no longer overrides explicit non-idle poses
  const hostC = makeCanvas(300, 300);
  const bridge = ctx.AvalonAvatarPipeline.createAvatarRig(hostC, { formId: 'knight', variant: 'stage', autoDiscover: false });
  bridge.setPose('command', { instant: true });
  bridge.setState('thinking');
  const poseAfterThinking = bridge.getDiagnostics().pose;
  bridge.setPose('guard', { instant: true });
  bridge.setState('idle');
  const poseAfterIdle = bridge.getDiagnostics().pose;
  bridge.destroy();

  // Verify missing actions atlas falls back safely to idle instead of slicing knight_poses with wrong coords
  const c2dMissing = [];
  const cMissing = makeCanvas(320, 320);
  cMissing.getContext = kind => kind === '2d' ? {
    save() {}, restore() {}, setTransform() {}, clearRect() {}, scale() {},
    translate() {}, rotate() {}, setLineDash() {}, beginPath() {}, arc() {},
    ellipse() {}, moveTo() {}, lineTo() {}, quadraticCurveTo() {}, closePath() {},
    clip() {}, fillRect() {}, fill() {}, stroke() {},
    drawImage(img) { if (img && img.src) c2dMissing.push(img.src); },
    createRadialGradient() { return { addColorStop() {} }; },
    createLinearGradient() { return { addColorStop() {} }; },
  } : null;
  const ctxFail = {
    ...ctx,
    window: null,
    Image: class FailActionsImg {
      constructor() { this._src = ''; this.naturalWidth = 0; this.naturalHeight = 0; }
      set src(val) {
        this._src = val;
        if (val.includes('actions-atlas')) { if (this.onerror) this.onerror(); }
        else { this.naturalWidth = 1024; this.naturalHeight = 1024; if (this.onload) this.onload(); }
      }
      get src() { return this._src; }
    },
  };
  ctxFail.window = ctxFail;
  ctxFail.globalThis = ctxFail;
  vm.createContext(ctxFail);
  vm.runInContext(fs.readFileSync(path.join(webDir, 'starlight-rig.js'), 'utf8'), ctxFail);
  await ctxFail.AvalonStarlightRig.loadResources();
  const rigFail = ctxFail.AvalonStarlightRig.create(cMissing, { mountMode: 'direct', renderer: 'canvas2d', autoRun: false, showPenguin: false });
  rigFail.setPose('command', { instant: true });
  rigFail.renderOnce(7200);
  const usedWrongPosesAtlasOnMissingActions = c2dMissing.some(s => s.includes('saber-knight-poses-atlas.webp'));
  const fellBackToKnightRigOnMissingActions = c2dMissing.some(s => s.includes('saber-knight-rig-atlas.webp'));
  rigFail.destroy();

  console.log(JSON.stringify({
    poses,
    premulUploads,
    actionsAtlasReady: diag.actionsAtlasReady,
    narrowCorridorPenguin,
    glCheck,
    pengSyncCheck,
    c2dCheck,
    poseAfterThinking,
    poseAfterIdle,
    usedWrongPosesAtlasOnMissingActions,
    fellBackToKnightRigOnMissingActions,
  }));
}
run().catch(e => { console.error(e); process.exit(1); });
"""
        out = _run_node(script, str(WEB_DIR), str(rig_json_path))
        self.assertEqual(
            out["poses"],
            ["idle", "wave", "read", "sword", "sleep", "leap", "command", "note", "guard"],
        )
        self.assertGreaterEqual(out["premulUploads"], 4)
        self.assertTrue(out["actionsAtlasReady"])
        self.assertTrue(out["narrowCorridorPenguin"], "Penguin companion must stay visible at 164px corridor width")
        for pk in ("leap", "command", "note", "guard"):
            self.assertTrue(out["glCheck"][pk]["usedActionsAtlas"], f"WebGL2 pose '{pk}' did not sample actions atlas")
            self.assertGreater(out["glCheck"][pk]["fxVertCount"], 0, f"WebGL2 pose '{pk}' missing procedural FX")
            self.assertTrue(out["c2dCheck"][pk], f"Canvas 2D pose '{pk}' did not draw from actions atlas")
        self.assertLess(out["pengSyncCheck"]["guard"]["scaleY"], 0.96, "guard penguinSync must crouch")
        self.assertLess(out["pengSyncCheck"]["note"]["offsetX"], 0, "note penguinSync must lean left")
        self.assertEqual(out["pengSyncCheck"]["leap"]["eyeMode"], "smile", "leap penguinSync must smile")
        self.assertGreater(out["pengSyncCheck"]["command"]["scaleY"], 1.0, "command penguinSync must stand tall")
        self.assertEqual(out["poseAfterThinking"], "command", "live2d-bridge setState must not reset explicit command pose")
        self.assertEqual(out["poseAfterIdle"], "guard", "live2d-bridge setState must not reset explicit guard pose")
        self.assertFalse(out["usedWrongPosesAtlasOnMissingActions"], "Missing actions atlas must never slice knight_poses")
        self.assertTrue(out["fellBackToKnightRigOnMissingActions"], "Missing actions atlas must safely fall back to idle rig")

    def test_08_saber_director_11_states_anti_double_body_cooldown_and_suppression(self) -> None:
        if not shutil.which("node"):
            self.skipTest("Node unavailable")
        rig_json_path = WEB_DIR / "rig" / "saber-knight-rig.json"
        script = r"""
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const webDir = process.argv[1];
const rigSpec = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));

let fakeNow = 100000;
let timerSeq = 0;
const timers = new Map();
function setFakeTimeout(fn, ms = 0) {
  const id = ++timerSeq;
  timers.set(id, { fn, at: fakeNow + Math.max(0, Number(ms) || 0) });
  return id;
}
function clearFakeTimeout(id) { timers.delete(id); }
function advanceTime(deltaMs) {
  const target = fakeNow + deltaMs;
  while (true) {
    let nextId = null;
    let nextAt = Infinity;
    for (const [id, t] of timers.entries()) {
      if (t.at <= target && t.at < nextAt) { nextAt = t.at; nextId = id; }
    }
    if (nextId === null) break;
    const item = timers.get(nextId);
    timers.delete(nextId);
    fakeNow = item.at;
    item.fn();
  }
  fakeNow = target;
}

function make2dCtx() {
  return {
    save() {}, restore() {}, setTransform() {}, clearRect() {}, scale() {},
    translate() {}, rotate() {}, setLineDash() {}, beginPath() {}, arc() {},
    ellipse() {}, moveTo() {}, lineTo() {}, quadraticCurveTo() {}, closePath() {},
    clip() {}, fillRect() {}, drawImage() {}, fill() {}, stroke() {},
    createRadialGradient() { return { addColorStop() {} }; },
    createLinearGradient() { return { addColorStop() {} }; },
  };
}
function makeGl() {
  const state = { curProg: null };
  return {
    VERTEX_SHADER: 1, FRAGMENT_SHADER: 2, COMPILE_STATUS: 3, LINK_STATUS: 4,
    TEXTURE_2D: 5, TEXTURE_WRAP_S: 6, TEXTURE_WRAP_T: 7, CLAMP_TO_EDGE: 8,
    TEXTURE_MIN_FILTER: 9, TEXTURE_MAG_FILTER: 10, LINEAR: 11, RGBA: 12,
    UNSIGNED_BYTE: 13, UNPACK_FLIP_Y_WEBGL: 14, UNPACK_PREMULTIPLY_ALPHA_WEBGL: 15,
    TEXTURE0: 16, TRIANGLES: 17, UNSIGNED_SHORT: 18, BLEND: 19, ONE: 20,
    ONE_MINUS_SRC_ALPHA: 21, COLOR_BUFFER_BIT: 22, ARRAY_BUFFER: 23,
    ELEMENT_ARRAY_BUFFER: 24, STATIC_DRAW: 25, DYNAMIC_DRAW: 26, FLOAT: 27,
    isContextLost: () => false,
    createShader: t => ({ t }), shaderSource() {}, compileShader() {},
    getShaderParameter: () => true, deleteShader() {},
    createProgram: () => ({ uniforms: {} }), attachShader() {}, linkProgram() {},
    getProgramParameter: () => true, deleteProgram() {},
    createVertexArray: () => ({}), deleteVertexArray() {}, bindVertexArray() {},
    createBuffer: () => ({}), deleteBuffer() {}, bindBuffer() {}, bufferData() {},
    enableVertexAttribArray() {}, vertexAttribPointer() {},
    getUniformLocation: (_p, n) => n,
    createTexture: () => ({}), deleteTexture() {}, bindTexture() {},
    texParameteri() {}, texImage2D() {}, pixelStorei() {},
    viewport() {}, clearColor() {}, clear() {}, enable() {}, blendFunc() {},
    useProgram(p) { state.curProg = p; }, activeTexture() {},
    uniform1i() {}, uniform1f() {}, uniform2f() {}, uniform4f() {},
    drawElements() {}, drawArrays() {},
  };
}

const idMap = new Map();
const actorAnims = [];
function makeNode(tag, id = '') {
  const listeners = new Map();
  let ctxKind = null;
  let ctxObj = null;
  const node = {
    tagName: String(tag || 'DIV').toUpperCase(),
    id, className: '', textContent: '', hidden: false, children: [],
    width: 200, height: 236, clientWidth: 200, clientHeight: 236,
    dataset: {}, attributes: {}, firstChild: null, isConnected: true, parentElement: null,
    classList: { add() {}, remove() {}, toggle() {}, contains: () => false },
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
    getBoundingClientRect: () => ({ left: 960, top: 480, width: 200, height: 236 }),
    animate(kf, opt) {
      const a = { kf, opt, cancelled: false, cancel() { this.cancelled = true; }, effect: { setKeyframes() {} }, play() {} };
      if (id === 'saber-stage-actor') actorAnims.push(a);
      return a;
    },
    getContext(kind) {
      if (ctxKind && ctxKind !== kind) return null;
      ctxKind = kind;
      if (!ctxObj) ctxObj = kind === 'webgl2' ? makeGl() : make2dCtx();
      return ctxObj;
    },
    insertBefore(n, ref) {
      n.parentElement = this;
      const idx = ref ? this.children.indexOf(ref) : -1;
      if (idx >= 0) this.children.splice(idx, 0, n);
      else this.children.unshift(n);
      this.firstChild = this.children[0] || null;
      return n;
    },
    append(...items) {
      for (const it of items) if (it) { it.parentElement = this; this.children.push(it); }
      this.firstChild = this.children[0] || null;
    },
    replaceChildren(...items) { this.children = []; this.append(...items); },
  };
  if (id) idMap.set(id, node);
  return node;
}

const layoutEl = makeNode('div');
layoutEl.className = 'layout';
layoutEl.dataset.sanctuary = 'focus';
const workspaceEl = makeNode('div', 'workspace');
workspaceEl.hidden = false;
const discussionViewEl = makeNode('main', 'discussion-view');
discussionViewEl.hidden = false;
const sanctuaryAsideEl = makeNode('aside', 'sanctuary-stage');
sanctuaryAsideEl.hidden = true;
const taskRailEl = makeNode('aside', 'task-rail');
taskRailEl.hidden = true;
const composeHost = makeNode('section');
composeHost.append(makeNode('form'));
const bodyInput = makeNode('textarea', 'body');

const actorEl = makeNode('aside', 'saber-stage-actor');
actorEl.hidden = true;
const bubbleEl = makeNode('div', 'saber-stage-bubble');
bubbleEl.hidden = true;
const bubbleTextEl = makeNode('span', 'saber-stage-bubble-text');
bubbleEl.append(bubbleTextEl);
const hitEl = makeNode('div', 'saber-stage-actor-hit');
const glCanvas = makeNode('canvas', 'saber-stage-actor-canvas');
const c2dCanvas = makeNode('canvas', 'saber-stage-actor-2d');
c2dCanvas.hidden = true;
hitEl.append(glCanvas, c2dCanvas);
const captionEl = makeNode('span', 'saber-stage-actor-caption');
const toggleBtn = makeNode('button', 'saber-stage-actor-toggle');
actorEl.append(bubbleEl, hitEl, captionEl, toggleBtn);

const winListeners = new Map();
const docListeners = new Map();
const doc = {
  readyState: 'complete', hidden: false,
  documentElement: makeNode('html'),
  createElement: tag => makeNode(tag),
  createElementNS: (_ns, tag) => makeNode(tag),
  getElementById: id => idMap.get(id) || null,
  querySelector: sel => {
    if (sel === '#thread-view .compose') return composeHost;
    if (sel === '.layout') return layoutEl;
    if (sel === 'dialog[open]') return null;
    return null;
  },
  addEventListener(t, fn) { const a = docListeners.get(t) || []; a.push(fn); docListeners.set(t, a); },
  removeEventListener() {},
};

class FakeImage {
  constructor() { this._src = ''; this.naturalWidth = 0; this.naturalHeight = 0; }
  set src(val) { this._src = val; this.naturalWidth = 1024; this.naturalHeight = 1024; if (this.onload) this.onload(); }
  get src() { return this._src; }
}

const FakeDate = class extends Date {
  static now() { return fakeNow; }
};

let viewportW = 1440;
let curThread = { id: 't1', tasks: [] };

const ctx = {
  window: null, document: doc, URL, Image: FakeImage, Float32Array, Uint16Array, Element: Object,
  Date: FakeDate,
  CustomEvent: class CustomEvent { constructor(type, init) { this.type = type; this.detail = init?.detail; } },
  navigator: { onLine: true },
  get innerWidth() { return viewportW; },
  fetch: async url => ({ ok: true, json: async () => (String(url).includes('saber-knight-rig.json') ? rigSpec : { mascot_assets: [] }) }),
  localStorage: { getItem: () => 'knight', setItem() {} },
  matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }),
  performance: { now: () => fakeNow },
  requestAnimationFrame: () => 1, cancelAnimationFrame() {},
  setTimeout: setFakeTimeout, clearTimeout: clearFakeTimeout,
  addEventListener(t, fn) { const a = winListeners.get(t) || []; a.push(fn); winListeners.set(t, a); },
  removeEventListener() {},
  dispatchEvent(ev) { for (const fn of (winListeners.get(ev.type) || [])) fn(ev); },
  avalonAppBridge: { getMe: () => ({ id: 'owner' }), getThread: () => curThread, getCommanderRuns: () => [] },
  console, Object, Array, String, Number, Boolean, Math, Set, Map, Promise, RegExp,
};
ctx.window = ctx; ctx.globalThis = ctx;
ctx.location = { href: 'http://127.0.0.1:8765/' };
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(path.join(webDir, 'starlight-rig.js'), 'utf8'), ctx);
vm.runInContext(fs.readFileSync(path.join(webDir, 'composer-mascot.js'), 'utf8'), ctx);
vm.runInContext(fs.readFileSync(path.join(webDir, 'saber-director.js'), 'utf8'), ctx);

async function run() {
  await ctx.AvalonStarlightRig.loadResources();
  const dir = ctx.AvalonSaberDirector;
  const mascot = ctx.avalonComposerMascot;

  // 1. Initial idle: docked on composer rim, actor hidden, mascot NOT deployed
  const stInit = dir.getState();

  // Open/paused rooms count in the room list but must not start an animation.
  const room = {id:'still-open',status:'open',executor_status:{running:false}};
  ctx.me = {id:'owner'};
  ctx.testRooms = [room, {id:'paused',status:'paused',executor_status:{running:true}},
                   {id:'old',status:'open'}, {id:'closed',status:'closed',executor_status:{running:true}}];
  vm.runInContext(fs.readFileSync(path.join(webDir, 'roundtable.js'), 'utf8')
    .replace('let cachedRts = [];', 'let cachedRts = window.testRooms;'), ctx);
  const rt = ctx.avalonRoundtable.getSnapshot();
  if (rt.openRoundtables !== 3 || rt.runningRoundtables !== 0 || dir.evaluateNow().deployed)
    throw new Error('Dormant rooms appeared busy');
  room.executor_status.running = true;
  dir.evaluateNow();
  advanceTime(350);
  if (!dir.getState().deployed || !dir.getState().caption.includes('1 场')) throw new Error('Live room missing');
  toggleBtn.dispatchEvent({type:'click'});
  for (const topic of ['sync.updated', 'sync.applied', 'allowance.updated', 'saber.updated', 'refresh', 'ui.layout']) {
    dir.emitSignal({topic, payload:{kind:'heartbeat'}});
    advanceTime(100);
    dir.evaluateNow();
  }
  advanceTime(4000);
  if (dir.getState().deployed || dir.getState().scenario !== 'idle' || !actorEl.hidden)
    throw new Error('Background event undid manual return');
  room.executor_status.running = false;
  dir.emitSignal({topic:'roundtable.signoff_requested', payload:{}});
  if (!dir.getState().deployed) throw new Error('Real owner gate suppressed');
  toggleBtn.dispatchEvent({type:'click'});
  advanceTime(450);
  ctx.testRooms.length = 0;

  // 2. Typing stands Saber up above composer in note (quill-writing) pose + live semantic bubble, then docks after hold + cooldown
  dir.emitSignal({ kind: 'user.typing', length: 6 });
  const stTypingRise = dir.getState();
  advanceTime(340);
  const stTyping = dir.getState();
  const bubbleHiddenOnTyping = bubbleEl.hidden;
  const bubbleDotsOnTyping = bubbleEl.dataset.dots;
  dir.emitSignal({ kind: 'user.typing', length: 24 });
  const stTypingMid = dir.getState();
  dir.emitSignal({ kind: 'user.typing', length: 56 });
  const stTypingLong = dir.getState();
  // Clearing composer (length: 0) ends typing immediately rather than pretending to take notes for 2.2s
  dir.emitSignal({ kind: 'user.typing', length: 0 });
  const stTypingCleared = dir.getState();
  // Sending composer message clears typingUntil so short request.end (1800ms) never reverts to stale typing bubble
  dir.emitSignal({ kind: 'user.typing', length: 56 });
  dir.emitSignal({ kind: 'request.start', key: 'composer-send', scenario: 'note', label: '正在发送…' });
  dir.emitSignal({ kind: 'request.end', key: 'composer-send', ok: true, doneScenario: 'note', holdMs: 1800 });
  advanceTime(1860);
  const stAfterSendNoTypingGhost = dir.getState();
  advanceTime(2600); // cooldown expires -> leap back
  advanceTime(360);  // leap back completes -> docked
  const stTypingDocked = dir.getState();
  const bubbleHiddenAfterDock = bubbleEl.hidden;

  // 2b. Peer agent message.created triggers command (star-ring) + named bubble; system noise ignored; receipt -> report; participant_added -> command
  dir.emitSignal({ topic: 'message.created', payload: { actor: 'muse', actor_name: 'Muse（大白）', kind: 'chat' } });
  advanceTime(340);
  const stPeerDiscuss = dir.getState();
  const peerBubbleText = bubbleTextEl.textContent;
  advanceTime(3600); // still alive inside 4200ms command window!
  const stPeerDiscussAlive = dir.getState();
  dir.emitSignal({ topic: 'message.created', payload: { actor: 'relay', kind: 'system' } });
  const stAfterSystemNoise = dir.getState();
  dir.emitSignal({ topic: 'message.created', payload: { actor: 'antigravity', actor_name: 'Antigravity', kind: 'receipt' } });
  advanceTime(700); // command pulse expires -> report pulse takes over
  const stPeerReceipt = dir.getState();
  advanceTime(2800);
  dir.emitSignal({ topic: 'thread.participant_added', payload: { target_actor: 'coder', actor_name: 'Coder', already_joined: false } });
  const stPartAddedCmd = dir.getState();
  advanceTime(4300);
  advanceTime(2600);
  advanceTime(360);

  // 3. 90s idle -> nap mode; interaction wakes her immediately
  advanceTime(91000);
  const stNap = dir.getState();
  const mascotNapDuringIdle = mascot.isNapMode();
  dir.markInteraction();
  const stWoken = dir.getState();

  // 4. Cross-thread SSE task.created -> immediate anti-double-body + 320ms leap -> command pulse -> sword!
  dir.emitSignal({ topic: 'task.created', payload: { task_id: 'task-cross-1', status: 'running' } });
  const stLeapOut = dir.getState();
  const actorHiddenOnLeap = actorEl.hidden;
  advanceTime(330);
  const stAfterLeapCommand = dir.getState();
  advanceTime(2200); // command pulse expires -> seamlessly falls into sustained sword!
  const stAfterLeapSword = dir.getState();

  // 5. Higher priority task.decided (gate) overrides sword, then allowance.critical (guard) overrides gate
  dir.emitSignal({ topic: 'task.decided', payload: { task_id: 'task-cross-1', kind: 'decision' } });
  const stGate = dir.getState();
  dir.emitSignal({ topic: 'allowance.critical', payload: {} });
  const stGuard = dir.getState();
  dir.emitSignal({ topic: 'allowance.updated', payload: {} });
  advanceTime(4000); // expire guard/gate/command pulses; active task-cross-1 keeps sword alive!
  const stBackToSword = dir.getState();

  // 6. Task completed -> report (wave 2.6s), then 2.5s cooldown hysteresis (must survive evaluateNow()!)
  dir.emitSignal({ topic: 'task.completed', payload: { task_id: 'task-cross-1' } });
  const stReport = dir.getState();
  advanceTime(2700); // report pulse expired -> enters 2.5s cooldown (still deployed!)
  const stInCooldown = dir.getState();
  dir.evaluateNow(); // simulating app.js syncSaberStatus() during cooldown MUST NOT break 2.5s hysteresis!
  const stCooldownAfterEvalNow = dir.getState();
  advanceTime(1000); // 1s into cooldown -> still deployed (no thrashing!)
  const stMidCooldown = dir.getState();
  // Send a fresh note signal during cooldown -> cancels return!
  dir.emitSignal({ topic: 'envelope.ready', payload: { summary: '交接完成' } });
  const stRenewedNote = dir.getState();
  advanceTime(2500); // note pulse expires -> starts fresh 2.5s cooldown
  advanceTime(2600); // cooldown finishes -> starts 320ms leap back
  const leapBackAnimRef = actorAnims[actorAnims.length - 1];
  advanceTime(100); // interrupt leaping-back mid-flight!
  dir.emitSignal({ topic: 'roundtable.turn', payload: { approval_state: 'pending_principal' } });
  const leapBackCancelledOnInterrupt = Boolean(leapBackAnimRef && leapBackAnimRef.cancelled);
  const stByoaGate = dir.getState();
  advanceTime(3700); // gate expires -> cooldown
  advanceTime(2600); // cooldown finishes -> leap back
  advanceTime(340);  // leap back finishes -> docked & WebGL2 released!
  const stBackDocked = dir.getState();

  // 7. Commander runs, roundtable.concluded, memory update & request error
  dir.emitSignal({ topic: 'saber.updated', payload: { kind: 'memory' } });
  const stMemNote = dir.getState();
  advanceTime(2500);
  advanceTime(3000);
  dir.emitSignal({ kind: 'commander.busy', busy: true });
  const stCmdRead = dir.getState();
  dir.emitSignal({ kind: 'commander.busy', busy: false, error: true });
  const stCmdErrGuard = dir.getState();
  advanceTime(3400);
  advanceTime(3000);

  // 8. Manual pin standby + Docked Commander Tab (NOT suppressed!) + 960px desktop (NOT suppressed!) + Overlay Drawer & 720px Narrow suppression + narrow typing & 90s nap
  dir.setPinned(true);
  advanceTime(340);
  const stPinned = dir.getState();
  layoutEl.dataset.sanctuary = 'docked';
  sanctuaryAsideEl.hidden = false;
  sanctuaryAsideEl.dataset.docked = '1';
  sanctuaryAsideEl.dataset.sanctuaryTab = 'commander';
  dir.evaluateNow();
  const stDockedCommander = dir.getState();
  viewportW = 960;
  dir.evaluateNow();
  const stAt960 = dir.getState();
  viewportW = 1440;
  advanceTime(95000); // expire any prior napTimer while deployed
  layoutEl.dataset.sanctuary = 'sanctuary';
  sanctuaryAsideEl.hidden = false;
  sanctuaryAsideEl.dataset.docked = '0';
  dir.evaluateNow();
  const stDrawerSuppressed = dir.getState();
  layoutEl.dataset.sanctuary = 'focus';
  sanctuaryAsideEl.hidden = true;
  viewportW = 720;
  dir.evaluateNow();
  const stNarrowSuppressed = dir.getState();
  dir.emitSignal({ kind: 'user.typing', length: 12 });
  const stNarrowTyping = dir.getState();
  advanceTime(2400);
  dir.markInteraction();
  advanceTime(92000);
  const stNarrowNap = dir.getState();
  viewportW = 1440;
  dir.setPinned(false);
  advanceTime(400);

  // 9. Popover Knight-First check on composer-mascot.js
  mascot.openPopover();
  const popEl = composeHost.children[3];
  const findAllByClass = (root, cls, out = []) => {
    if (String(root.className || '').split(/\s+/).includes(cls)) out.push(root);
    for (const c of root.children || []) findAllByClass(c, cls, out);
    return out;
  };
  const popFormBtns = findAllByClass(popEl, 'cm-pop-form-btn').map(b => ({
    form: b.dataset.form,
    hidden: Boolean(b.hidden),
    folded: b.dataset.knightFirstFolded === '1',
  }));
  mascot.closePopover();

  console.log(JSON.stringify({
    scenariosCount: dir.getScenarios().length,
    stInit,
    stTypingRise,
    stTyping,
    bubbleHiddenOnTyping,
    bubbleDotsOnTyping,
    stTypingMid,
    stTypingLong,
    stTypingCleared,
    stAfterSendNoTypingGhost,
    stTypingDocked,
    bubbleHiddenAfterDock,
    stPeerDiscuss,
    peerBubbleText,
    stPeerDiscussAlive,
    stAfterSystemNoise,
    stPeerReceipt,
    stPartAddedCmd,
    stNap,
    mascotNapDuringIdle,
    stWoken,
    stLeapOut,
    actorHiddenOnLeap,
    stAfterLeapCommand,
    stAfterLeapSword,
    stGate,
    stGuard,
    stBackToSword,
    stReport,
    stInCooldown,
    stCooldownAfterEvalNow,
    stMidCooldown,
    stRenewedNote,
    leapBackCancelledOnInterrupt,
    stByoaGate,
    stBackDocked,
    stMemNote,
    stCmdRead,
    stCmdErrGuard,
    stPinned,
    stDockedCommander,
    stAt960,
    stDrawerSuppressed,
    stNarrowSuppressed,
    stNarrowTyping,
    stNarrowNap,
    suppressedAttrOnNarrow: doc.documentElement.dataset.directorSuppressed,
    popFormBtns,
  }));
}
run().catch(e => { console.error(e); process.exit(1); });
"""
        out = _run_node(script, str(WEB_DIR), str(rig_json_path))
        self.assertEqual(out["scenariosCount"], 11)
        self.assertEqual(out["stInit"]["phase"], "docked")
        self.assertFalse(out["stInit"]["deployed"])
        self.assertFalse(out["stInit"]["mascotDeployed"])

        # Typing deploys Saber above composer in note (quill) pose with dynamic semantic bubble, then docks smoothly
        self.assertTrue(out["stTypingRise"]["deployed"])
        self.assertTrue(out["stTypingRise"]["mascotDeployed"])
        self.assertEqual(out["stTyping"]["scenario"], "typing")
        self.assertTrue(out["stTyping"]["deployed"])
        self.assertEqual(out["stTyping"]["pose"], "note")
        self.assertEqual(out["stTyping"]["bubble"], "认真记笔记中…")
        self.assertFalse(out["bubbleHiddenOnTyping"])
        self.assertEqual(out["bubbleDotsOnTyping"], "1")
        self.assertEqual(out["stTypingMid"]["bubble"], "正在整理要点…")
        self.assertEqual(out["stTypingLong"]["bubble"], "思路记好啦，随时发送！")
        self.assertEqual(out["stTypingCleared"]["scenario"], "standby", "Clearing input (length=0) must exit typing into smooth cooldown")
        self.assertNotEqual(out["stAfterSendNoTypingGhost"]["scenario"], "typing", "Sending message must clear typingUntil so stale typing bubble never resurfaces")
        self.assertEqual(out["stTypingDocked"]["phase"], "docked")
        self.assertFalse(out["stTypingDocked"]["deployed"])
        self.assertTrue(out["bubbleHiddenAfterDock"])

        # Peer agent discussion -> command (4200ms) + named bubble; system noise ignored; receipt -> report; invite -> command
        self.assertEqual(out["stPeerDiscuss"]["scenario"], "command")
        self.assertEqual(out["stPeerDiscuss"]["pose"], "command")
        self.assertEqual(out["peerBubbleText"], "指挥 Muse（大白） 讨论中…")
        self.assertEqual(out["stPeerDiscussAlive"]["scenario"], "command")
        self.assertEqual(out["stAfterSystemNoise"]["scenario"], "command")
        self.assertEqual(out["stPeerReceipt"]["scenario"], "report")
        self.assertEqual(out["stPeerReceipt"]["pose"], "wave")
        self.assertEqual(out["stPartAddedCmd"]["scenario"], "command")
        self.assertIn("Coder", out["stPartAddedCmd"]["bubble"])

        self.assertTrue(out["stNap"]["napActive"])
        self.assertTrue(out["mascotNapDuringIdle"])
        self.assertFalse(out["stWoken"]["napActive"])

        # Anti-double-body + 320ms leap out -> command pulse -> sustained sword
        self.assertEqual(out["stLeapOut"]["phase"], "leaping-out")
        self.assertTrue(out["stLeapOut"]["deployed"])
        self.assertTrue(out["stLeapOut"]["mascotDeployed"], "Composer mascot must hide immediately when corridor deploys")
        self.assertFalse(out["actorHiddenOnLeap"])
        self.assertLessEqual(out["stLeapOut"]["activeWebGL2Contexts"], 2)
        self.assertEqual(out["stAfterLeapCommand"]["phase"], "active")
        self.assertEqual(out["stAfterLeapCommand"]["scenario"], "command")
        self.assertEqual(out["stAfterLeapCommand"]["pose"], "command")
        self.assertEqual(out["stAfterLeapSword"]["scenario"], "sword")
        self.assertEqual(out["stAfterLeapSword"]["pose"], "sword")

        # Strict priority: guard > gate > command > sword > report
        self.assertEqual(out["stGate"]["scenario"], "gate")
        self.assertEqual(out["stGate"]["expression"], "surprised")
        self.assertEqual(out["stGuard"]["scenario"], "guard")
        self.assertEqual(out["stGuard"]["pose"], "guard")
        self.assertEqual(out["stBackToSword"]["scenario"], "sword")
        self.assertEqual(out["stReport"]["scenario"], "report")
        self.assertEqual(out["stReport"]["pose"], "wave")

        # 2.5s cooldown hysteresis survives evaluateNow(), renewal & mid-flight leap-back interrupt cancels WAAPI
        self.assertTrue(out["stInCooldown"]["deployed"])
        self.assertTrue(out["stCooldownAfterEvalNow"]["deployed"], "evaluateNow() MUST NOT bypass 2.5s cooldown hysteresis")
        self.assertTrue(out["stMidCooldown"]["deployed"])
        self.assertEqual(out["stRenewedNote"]["scenario"], "note")
        self.assertTrue(out["leapBackCancelledOnInterrupt"], "Interrupting leaping-back must cancel previous WAAPI fade-out")
        self.assertEqual(out["stByoaGate"]["scenario"], "gate")
        self.assertEqual(out["stBackDocked"]["phase"], "docked")
        self.assertFalse(out["stBackDocked"]["deployed"])
        self.assertFalse(out["stBackDocked"]["mascotDeployed"])
        self.assertEqual(out["stBackDocked"]["activeWebGL2Contexts"], 0)

        # Commander & memory hooks
        self.assertTrue(out["stMemNote"]["deployed"])
        self.assertTrue(out["stCmdRead"]["deployed"])
        self.assertEqual(out["stCmdErrGuard"]["scenario"], "guard")

        # Manual pin, Docked Commander Tab (allowed!), 960px desktop (allowed!), Drawer/Narrow suppression & narrow typing/nap
        self.assertTrue(out["stPinned"]["deployed"])
        self.assertEqual(out["stPinned"]["scenario"], "standby")
        self.assertFalse(out["stDockedCommander"]["suppressed"], "Docked right rail (even commander tab) must NOT suppress composer-top stage")
        self.assertTrue(out["stDockedCommander"]["deployed"])
        self.assertFalse(out["stAt960"]["suppressed"], "960px minimum desktop window must NOT suppress composer-top stage")
        self.assertTrue(out["stAt960"]["deployed"])
        self.assertTrue(out["stDrawerSuppressed"]["suppressed"])
        self.assertFalse(out["stDrawerSuppressed"]["deployed"])
        self.assertFalse(out["stDrawerSuppressed"]["mascotDeployed"])
        self.assertTrue(out["stNarrowSuppressed"]["suppressed"])
        self.assertFalse(out["stNarrowSuppressed"]["deployed"])
        self.assertFalse(out["stNarrowTyping"]["deployed"])
        self.assertEqual(out["stNarrowTyping"]["scenario"], "typing")
        self.assertEqual(out["stNarrowTyping"]["caption"], "双手稳抓窗沿 · 专注看着你输入")
        self.assertTrue(out["stNarrowNap"]["napActive"], "90s nap must still trigger on narrow screen after returning from stage")

        # Composer mascot popover Knight-First folding
        pop_by_form = {b["form"]: b for b in out["popFormBtns"]}
        self.assertFalse(pop_by_form["knight"]["hidden"])
        for wip in ("scholar", "traveler", "explorer", "poet"):
            self.assertTrue(pop_by_form[wip]["folded"])
            self.assertTrue(pop_by_form[wip]["hidden"])

    def test_09_knight_first_focus_custom_members_and_showcase_11_workflow(self) -> None:
        idx_html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        # Topbar #appearance-popover: knight visible, 4 WIP built-in forms folded/hidden
        self.assertRegex(idx_html, r'<button[^>]*data-appearance-form="knight"[^>]*>')
        for wip in ("scholar", "traveler", "explorer", "poet"):
            self.assertRegex(
                idx_html,
                rf'<button[^>]*data-appearance-form="{wip}"[^>]*data-knight-first-folded="1"[^>]*\bhidden\b',
                f"Expected built-in form '{wip}' folded in #appearance-popover",
            )

        sc_html = (WEB_DIR / "saber-showcase.html").read_text(encoding="utf-8")
        for pose_id in ("idle", "wave", "read", "sword", "sleep", "leap", "command", "note", "guard"):
            self.assertIn(f'data-pose="{pose_id}"', sc_html)
        for wf_id in ("idle", "typing", "nap", "leap", "note", "read", "command", "sword", "gate", "report", "guard"):
            self.assertIn(f'data-wf="{wf_id}"', sc_html)
        self.assertIn('id="sc-mini-composer-dock"', sc_html)
        self.assertIn('id="btn-wf-autoloop"', sc_html)

        if not shutil.which("node"):
            self.skipTest("Node unavailable")
        rig_json_path = WEB_DIR / "rig" / "saber-knight-rig.json"
        script = r"""
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const webDir = process.argv[1];
const rigSpec = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));

function make2dCtx() {
  return {
    save() {}, restore() {}, setTransform() {}, clearRect() {}, scale() {},
    translate() {}, rotate() {}, setLineDash() {}, beginPath() {}, arc() {},
    ellipse() {}, moveTo() {}, lineTo() {}, quadraticCurveTo() {}, closePath() {},
    clip() {}, fillRect() {}, drawImage() {}, fill() {}, stroke() {},
    createRadialGradient() { return { addColorStop() {} }; },
    createLinearGradient() { return { addColorStop() {} }; },
  };
}
const idMap = new Map();
function makeEl(tag, id = '') {
  const listeners = new Map();
  const node = {
    tagName: String(tag || 'DIV').toUpperCase(),
    id, className: '', textContent: '', value: '0', hidden: false,
    width: 640, height: 640, clientWidth: 640, clientHeight: 640,
    children: [], dataset: {}, attributes: {}, isConnected: true,
    classList: { toggle() {}, add() {}, remove() {}, contains: () => false },
    setAttribute(k, v) { this.attributes[k] = String(v); },
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attributes, k) ? this.attributes[k] : null; },
    addEventListener(t, fn) { const a = listeners.get(t) || []; a.push(fn); listeners.set(t, a); },
    removeEventListener() {},
    dispatchEvent(ev) { for (const fn of (listeners.get(ev.type) || [])) fn(ev); },
    closest: () => null, contains: () => false,
    getBoundingClientRect: () => ({ left: 0, top: 0, width: 640, height: 640 }),
    getContext: kind => (kind === '2d' ? make2dCtx() : null),
    animate: () => ({ cancel() {} }),
    append(...items) { for (const it of items) if (it) { it.parentElement = this; this.children.push(it); } },
    replaceChildren(...items) { this.children = []; this.append(...items); },
  };
  if (id) idMap.set(id, node);
  return node;
}

class FakeImage {
  constructor() { this._src = ''; this.naturalWidth = 0; this.naturalHeight = 0; }
  set src(val) { this._src = val; this.naturalWidth = 1024; this.naturalHeight = 1024; if (this.onload) this.onload(); }
  get src() { return this._src; }
}

const ids = [
  'sc-tier-badge', 'hud-fps', 'hud-gl', 'hud-backend', 'hud-tier', 'hud-rm',
  'sc-stage-deck', 'sc-live-frame', 'sc-live-label', 'sc-live-state-pill',
  'sc-stage-viewport', 'sc-live-zoom-layer', 'showcase-webgl-canvas', 'showcase-2d-canvas',
  'sc-mini-composer-dock', 'sc-mini-head-img', 'sc-mini-paws-img', 'sc-mini-composer-text', 'sc-mini-composer-pill',
  'sc-wf-status-pill', 'btn-wf-autoloop', 'btn-wf-exit',
  'sc-freeze-banner', 'sc-interaction-toast', 'sc-zoom-readout', 'sc-ref-frame',
  'sc-ref-img', 'sc-ref-zoom-readout', 'sc-form-sub', 'sc-tier-note',
  'sc-panel-expression', 'sc-panel-pose', 'sc-panel-blink', 'sc-panel-mouth',
  'btn-gaze-follow', 'btn-blink-auto', 'slider-blink', 'out-blink',
  'btn-speak-demo', 'slider-mouth', 'out-mouth', 'btn-compare-ref',
  'btn-pat-saber', 'btn-pat-penguin', 'btn-freeze-pat', 'btn-freeze-pose', 'btn-resume-live',
];
for (const id of ids) makeEl(id.includes('canvas') ? 'canvas' : 'div', id);
idMap.get('sc-live-zoom-layer').append(idMap.get('showcase-webgl-canvas'), idMap.get('showcase-2d-canvas'));

const doc = {
  readyState: 'complete', hidden: false, body: makeEl('body'), documentElement: makeEl('html'),
  createElement: tag => makeEl(tag),
  createElementNS: (_ns, tag) => makeEl(tag),
  getElementById: id => idMap.get(id) || null,
  querySelectorAll: () => [],
  addEventListener() {}, removeEventListener() {},
};

const ctx = {
  window: null, document: doc, URL, Image: FakeImage, Float32Array, Uint16Array,
  fetch: async url => ({ ok: true, json: async () => (String(url).includes('saber-knight-rig.json') ? rigSpec : { character_assets: [], mascot_assets: [] }) }),
  localStorage: { getItem: () => null, setItem() {} },
  matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }),
  performance: { now: () => 4000 },
  requestAnimationFrame: () => 1, cancelAnimationFrame() {},
  setTimeout: () => 1, clearTimeout() {}, setInterval: () => 1, clearInterval() {},
  addEventListener() {}, removeEventListener() {},
  console, Object, Array, String, Number, Boolean, Math, Set, Map, Promise, RegExp, Date,
};
ctx.window = ctx; ctx.globalThis = ctx;
ctx.location = { href: 'http://127.0.0.1:8765/saber-showcase' };
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(path.join(webDir, 'starlight-rig.js'), 'utf8'), ctx);
vm.runInContext(fs.readFileSync(path.join(webDir, 'live2d-bridge.js'), 'utf8'), ctx);
vm.runInContext(fs.readFileSync(path.join(webDir, 'saber-showcase.js'), 'utf8'), ctx);

async function run() {
  await ctx.AvalonStarlightRig.loadResources();
  const api = ctx.__SABER_SHOWCASE__;

  api.triggerWorkflow('nap', { instant: true });
  const napSnap = {
    wf: api.getWorkflowState(),
    zoomDocked: idMap.get('sc-live-zoom-layer').dataset.wfDocked,
    dockHidden: idMap.get('sc-mini-composer-dock').hidden,
    dockMode: idMap.get('sc-mini-composer-dock').dataset.dockMode,
    dockSub: idMap.get('sc-mini-composer-dock').dataset.dockSub,
    headSrc: idMap.get('sc-mini-head-img').getAttribute('src'),
    pawsSrc: idMap.get('sc-mini-paws-img').getAttribute('src'),
  };

  api.triggerWorkflow('command', { instant: true });
  const cmdSnap = {
    wf: api.getWorkflowState(),
    zoomDocked: idMap.get('sc-live-zoom-layer').dataset.wfDocked,
    dockMode: idMap.get('sc-mini-composer-dock').dataset.dockMode,
    pose: api.getDiagnostics().pose,
  };

  api.triggerWorkflow('guard', { instant: true });
  const guardPose = api.getDiagnostics().pose;
  // Manual setPose while docked must reveal stage canvas & stop any auto-loop!
  api.toggleAutoLoop();
  api.triggerWorkflow('idle', { instant: true, fromLoop: true });
  api.setPose('sword', { instant: true });
  const afterManualPoseFromDocked = {
    zoomDocked: idMap.get('sc-live-zoom-layer').dataset.wfDocked,
    autoLooping: api.getWorkflowState().autoLooping,
    pose: api.getDiagnostics().pose,
  };
  api.exitWorkflow(false);
  const afterExit = {
    active: api.getWorkflowState().active,
    dockHidden: idMap.get('sc-mini-composer-dock').hidden,
    zoomDocked: idMap.get('sc-live-zoom-layer').dataset.wfDocked,
  };

  // Knight-First check on saber-stage.js + command-palette.js: custom member arch.dot remains visible & clickable!
  const stageCtx = {
    window: null, document: null, URL, Image: FakeImage, CustomEvent: class CustomEvent { constructor(t, i) { this.type = t; this.detail = i?.detail; } },
    localStorage: { getItem: () => 'knight', setItem() {} },
    matchMedia: () => ({ matches: true, addEventListener() {}, removeEventListener() {} }),
    performance: { now: () => 1000 },
    requestAnimationFrame: () => 0, cancelAnimationFrame() {},
    setTimeout: () => 1, clearTimeout() {},
    addEventListener() {}, removeEventListener() {}, dispatchEvent() {},
    console, Object, Array, String, Number, Boolean, Math, Set, Map, Promise, RegExp, Date,
  };
  const stageAside = makeEl('aside', 'sanctuary-stage');
  const stageDoc = {
    readyState: 'complete', hidden: false, body: makeEl('body'), documentElement: makeEl('html'),
    createElement: tag => makeEl(tag),
    createElementNS: (_ns, tag) => makeEl(tag),
    getElementById: id => (id === 'sanctuary-stage' ? stageAside : null),
    querySelector: sel => (sel === '.layout' ? makeEl('div') : null),
    querySelectorAll: sel => {
      if (sel === '.sanctuary-form-switcher') {
        const res = [];
        const walk = n => { if (String(n.className).includes('sanctuary-form-switcher')) res.push(n); for (const c of n.children || []) walk(c); };
        walk(stageAside);
        return res;
      }
      return [];
    },
    addEventListener() {}, removeEventListener() {},
  };
  stageCtx.document = stageDoc;
  stageCtx.window = stageCtx;
  stageCtx.globalThis = stageCtx;
  stageCtx.location = { href: 'http://127.0.0.1:8765/' };
  stageCtx.fetch = async () => ({ ok: true, json: async () => ({ character_assets: [], mascot_assets: [] }) });
  vm.createContext(stageCtx);
  vm.runInContext(fs.readFileSync(path.join(webDir, 'live2d-bridge.js'), 'utf8'), stageCtx);
  vm.runInContext(fs.readFileSync(path.join(webDir, 'saber-stage.js'), 'utf8'), stageCtx);
  stageCtx.avalonSanctuary.updateTelemetry({
    me: {
      id: 'owner',
      is_owner: true,
      members: [{ id: 'arch.dot', name: '点号架构师', is_custom: true, visual_preset: 'scholar' }],
    },
  });
  const switchers = stageDoc.querySelectorAll('.sanctuary-form-switcher');
  const pills = (switchers[0]?.children || []).map(b => ({
    form: b.dataset.form,
    hidden: Boolean(b.hidden),
    folded: b.dataset.knightFirstFolded === '1',
  }));
  // Programmatic setForm('scholar') still works!
  stageCtx.avalonSanctuary.setForm('scholar', { announce: false });
  const formAfterApiSwitch = stageCtx.avalonSanctuary.getForm();
  // Verify command-palette.js Knight-First form list (knight + custom arch.dot, zero WIP builtins)
  vm.runInContext(fs.readFileSync(path.join(webDir, 'command-palette.js'), 'utf8'), stageCtx);
  const palFormTitles = stageCtx.avalonCommandPalette.collect('>切换形态').map(it => it.title);

  console.log(JSON.stringify({
    napSnap,
    cmdSnap,
    guardPose,
    afterManualPoseFromDocked,
    afterExit,
    pills,
    formAfterApiSwitch,
    palFormTitles,
  }));
}
run().catch(e => { console.error(e); process.exit(1); });
"""
        out = _run_node(script, str(WEB_DIR), str(rig_json_path))
        self.assertEqual(len(out["napSnap"]["wf"]["availableIds"]), 11)
        self.assertEqual(out["napSnap"]["zoomDocked"], "1")
        self.assertFalse(out["napSnap"]["dockHidden"])
        self.assertEqual(out["napSnap"]["dockMode"], "docked")
        self.assertEqual(out["napSnap"]["dockSub"], "nap")
        self.assertIn("saber-mascot-knight-blink.webp", out["napSnap"]["headSrc"])
        self.assertIn("saber-mascot-paws.webp", out["napSnap"]["pawsSrc"])
        self.assertEqual(out["cmdSnap"]["zoomDocked"], "0")
        self.assertEqual(out["cmdSnap"]["dockMode"], "deployed")
        self.assertEqual(out["cmdSnap"]["pose"], "command")
        self.assertEqual(out["guardPose"], "guard")
        self.assertEqual(out["afterManualPoseFromDocked"]["zoomDocked"], "0", "Manual pose selection from docked workflow must reveal canvas")
        self.assertFalse(out["afterManualPoseFromDocked"]["autoLooping"], "Manual pose selection must stop workflow auto-loop")
        self.assertEqual(out["afterManualPoseFromDocked"]["pose"], "sword")
        self.assertFalse(out["afterExit"]["active"])
        self.assertTrue(out["afterExit"]["dockHidden"])

        by_form = {p["form"]: p for p in out["pills"]}
        self.assertIn("knight", by_form)
        self.assertFalse(by_form["knight"]["hidden"])
        self.assertIn("arch.dot", by_form, "Custom member arch.dot must stay in .sanctuary-form-switcher")
        self.assertFalse(by_form["arch.dot"]["hidden"], "Custom member arch.dot must stay directly visible & clickable")
        for wip in ("scholar", "traveler", "explorer", "poet"):
            self.assertTrue(by_form[wip]["folded"])
            self.assertTrue(by_form[wip]["hidden"])
        self.assertEqual(out["formAfterApiSwitch"], "scholar")
        self.assertIn("切换形态：圣光骑士", out["palFormTitles"])
        self.assertIn("切换形态：点号架构师", out["palFormTitles"])
        for wip_zh in ("智慧学者", "星海旅人", "未来探索者", "梦境诗人"):
            self.assertNotIn(f"切换形态：{wip_zh}", out["palFormTitles"])

    def test_10_unified_scale_grounded_articulated_parts_and_steady_grip_paws(self) -> None:
        # 1. Verify unified 9-pose head height (<= 3% error), ground locks, 7 articulated parts & atlas budgets
        rig_json_path = WEB_DIR / "rig" / "saber-knight-rig.json"
        rig_spec = json.loads(rig_json_path.read_text(encoding="utf-8"))
        coord = rig_spec.get("coordinateSpace", {})
        target_head = float(coord.get("targetHeadH", 0))
        self.assertGreater(target_head, 280.0, "Rig spec must declare coordinateSpace.targetHeadH")

        atlases = rig_spec.get("atlases", {})
        for a_key, rel_path in (
            ("knight_poses", "assets/brand/avalon/characters/saber/saber-knight-poses-atlas.webp"),
            ("actions", "assets/brand/avalon/characters/saber/saber-knight-actions-atlas.webp"),
        ):
            wp = REPO_ROOT / rel_path
            self.assert_omitted_image(wp, 500 * 1024)
            self.assertIn(a_key, atlases)

        idle_head = float(rig_spec.get("idleMetrics", {}).get("scaledHeadH", target_head))
        self.assertLessEqual(abs(idle_head - target_head) / target_head, 0.03)

        expected_parts = {
            "wave": ["wave_arm"],
            "read": ["read_eyes_closed"],
            "sword": ["sword_arm"],
            "sleep": [],
            "leap": [],
            "command": ["command_arm", "command_ring"],
            "note": ["note_quill_hand"],
            "guard": ["guard_shield"],
        }
        poses_doc = rig_spec.get("poses", {})
        for pk, part_ids in expected_parts.items():
            self.assertIn(pk, poses_doc)
            p_doc = poses_doc[pk]
            metrics = p_doc.get("metrics", {})
            scaled_h = float(metrics.get("scaledHeadH", 0))
            err = abs(scaled_h - target_head) / target_head
            self.assertLessEqual(err, 0.03, f"Pose '{pk}' scaledHeadH={scaled_h} deviates >3% from {target_head}")
            chin_uv = float(metrics.get("chinUvY", 0))
            self.assertGreaterEqual(chin_uv, 0.36, f"Pose '{pk}' missing valid chinUvY")
            self.assertLessEqual(chin_uv, 0.85, f"Pose '{pk}' chinUvY out of bounds")
            if pk == "leap":
                self.assertTrue(metrics.get("airborne"), "leap must be marked airborne=True")
            else:
                self.assertFalse(metrics.get("airborne"), f"Grounded pose '{pk}' must have airborne=False")
                lock_uv = float(metrics.get("footLockUvY", 1.0))
                self.assertGreaterEqual(lock_uv, 0.55)
                self.assertLessEqual(lock_uv, 0.90)

            parts = p_doc.get("parts", [])
            found_ids = [p.get("id") for p in parts]
            self.assertEqual(found_ids, part_ids, f"Pose '{pk}' parts mismatch: {found_ids} vs {part_ids}")
            for part in parts:
                a_meta = atlases[part["atlas"]]
                aw, ah = int(a_meta["width"]), int(a_meta["height"])
                sr = part["src"]
                self.assertGreaterEqual(sr["x"], 0)
                self.assertGreaterEqual(sr["y"], 0)
                self.assertGreater(sr["w"], 20)
                self.assertGreater(sr["h"], 20)
                self.assertLessEqual(sr["x"] + sr["w"], aw, f"Part '{part['id']}' overflows atlas width")
                self.assertLessEqual(sr["y"] + sr["h"], ah, f"Part '{part['id']}' overflows atlas height")
                self.assertIn("localDst", part)
                self.assertIn("pivotLocal", part)
                self.assertIn("zOrder", part)

        # 2. Static copy & CSS checks: zero typing-tap animation, updated "02 专注看字" copy
        sc_html = (WEB_DIR / "saber-showcase.html").read_text(encoding="utf-8")
        sc_js = (WEB_DIR / "saber-showcase.js").read_text(encoding="utf-8")
        sc_css = (WEB_DIR / "saber-showcase.css").read_text(encoding="utf-8")
        v35_css = (WEB_DIR / "v35-mascot.css").read_text(encoding="utf-8")
        dir_js = (WEB_DIR / "saber-director.js").read_text(encoding="utf-8")
        self.assertIn("专注看字", sc_html)
        self.assertNotIn("打字敲窗", sc_html)
        self.assertIn("02 专注看字", sc_js)
        self.assertIn("双手稳抓窗沿 · 专注看着你输入", sc_js)
        self.assertIn("双手稳抓窗沿 · 专注看着你输入", dir_js)
        self.assertNotIn("打字敲窗", sc_js)
        self.assertNotIn("scMiniTypeTap", sc_css)
        self.assertNotIn("cmPawTypeTap", v35_css)

        if not shutil.which("node"):
            self.skipTest("Node unavailable")

        # 3. Node VM verification: WebGL2 + Canvas 2D dual-backend limb motion, grounded 0-float,
        #    refined stage framing (~68%-74%), reduced-motion safety, and composer-mascot steady-grip paws!
        script = r"""
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const webDir = process.argv[1];
const rigSpec = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));

let reducedMatches = false;
const glDraws = [];
const glFxVerts = [];
const c2dDraws = [];
let curC2dRot = 0;

function makeGl() {
  const state = { curProg: null };
  return {
    VERTEX_SHADER: 1, FRAGMENT_SHADER: 2, COMPILE_STATUS: 3, LINK_STATUS: 4,
    TEXTURE_2D: 5, TEXTURE_WRAP_S: 6, TEXTURE_WRAP_T: 7, CLAMP_TO_EDGE: 8,
    TEXTURE_MIN_FILTER: 9, TEXTURE_MAG_FILTER: 10, LINEAR: 11, RGBA: 12,
    UNSIGNED_BYTE: 13, UNPACK_FLIP_Y_WEBGL: 14, UNPACK_PREMULTIPLY_ALPHA_WEBGL: 15,
    TEXTURE0: 16, TRIANGLES: 17, UNSIGNED_SHORT: 18, BLEND: 19, ONE: 20,
    ONE_MINUS_SRC_ALPHA: 21, COLOR_BUFFER_BIT: 22, ARRAY_BUFFER: 23,
    ELEMENT_ARRAY_BUFFER: 24, STATIC_DRAW: 25, DYNAMIC_DRAW: 26, FLOAT: 27,
    isContextLost: () => false,
    createShader: t => ({ t }), shaderSource() {}, compileShader() {},
    getShaderParameter: () => true, deleteShader() {},
    createProgram: () => ({ uniforms: {} }), attachShader() {}, linkProgram() {},
    getProgramParameter: () => true, deleteProgram() {},
    createVertexArray: () => ({}), deleteVertexArray() {}, bindVertexArray() {},
    createBuffer: () => ({}), deleteBuffer() {}, bindBuffer() {}, bufferData() {},
    enableVertexAttribArray() {}, vertexAttribPointer() {},
    getUniformLocation: (_p, n) => n,
    createTexture: () => ({}), deleteTexture() {}, bindTexture() {},
    texParameteri() {}, texImage2D() {}, pixelStorei() {},
    viewport() {}, clearColor() {}, clear() {}, enable() {}, blendFunc() {},
    useProgram(p) { state.curProg = p; }, activeTexture() {},
    uniform1i(loc, v) { if (state.curProg) state.curProg.uniforms[loc] = v; },
    uniform1f(loc, v) { if (state.curProg) state.curProg.uniforms[loc] = v; },
    uniform2f(loc, a, b) { if (state.curProg) state.curProg.uniforms[loc] = [a, b]; },
    uniform4f(loc, a, b, c, d) { if (state.curProg) state.curProg.uniforms[loc] = [a, b, c, d]; },
    drawElements() {
      const u = state.curProg?.uniforms || {};
      glDraws.push({
        mode: u.uDeformMode,
        src: u.uSrcRect ? u.uSrcRect.slice() : null,
        localXform: u.uLocalXform ? u.uLocalXform.slice() : null,
        parallax: u.uParallax ? u.uParallax.slice() : null,
        opacity: u.uOpacity,
      });
    },
    drawArrays(_m, _f, count) { glFxVerts.push(count); },
  };
}

function make2dCtx() {
  const rotStack = [];
  return {
    save() { rotStack.push(curC2dRot); },
    restore() { curC2dRot = rotStack.length ? rotStack.pop() : 0; },
    setTransform() { curC2dRot = 0; }, clearRect() {}, scale() {},
    translate() {},
    rotate(a) { curC2dRot += a; },
    setLineDash() {}, beginPath() {}, arc() {}, ellipse() {},
    moveTo() {}, lineTo() {}, quadraticCurveTo() {}, closePath() {},
    clip() {}, fillRect() {}, fill() {}, stroke() {},
    drawImage(_img, sx, sy, sw, sh, dx, dy) {
      c2dDraws.push({ sx, sy, sw, sh, dx, dy, rot: curC2dRot });
    },
    createRadialGradient() { return { addColorStop() {} }; },
    createLinearGradient() { return { addColorStop() {} }; },
  };
}

function makeCanvas(w = 600, h = 600) {
  let ctxKind = null;
  let ctxObj = null;
  return {
    tagName: 'CANVAS', width: w, height: h, clientWidth: w, clientHeight: h,
    hidden: false, isConnected: true, dataset: {},
    parentElement: {
      clientWidth: w, clientHeight: h, hidden: false, isConnected: true,
      closest: () => null, querySelector: () => null,
      getBoundingClientRect: () => ({ left: 0, top: 0, width: w, height: h }),
    },
    closest: () => null,
    getBoundingClientRect: () => ({ left: 0, top: 0, width: w, height: h }),
    addEventListener() {}, removeEventListener() {},
    getContext(kind) {
      if (ctxKind && ctxKind !== kind) return null;
      ctxKind = kind;
      if (!ctxObj) ctxObj = kind === 'webgl2' ? makeGl() : make2dCtx();
      return ctxObj;
    },
  };
}

class FakeImage {
  constructor() { this._src = ''; this.naturalWidth = 0; this.naturalHeight = 0; }
  set src(val) {
    this._src = val;
    this.naturalWidth = val.includes('rig-atlas') ? 1280 : 1024;
    this.naturalHeight = val.includes('penguin-rig-atlas') ? 768 : (val.includes('rig-atlas') ? 1280 : 1024);
    if (typeof this.onload === 'function') this.onload();
  }
  get src() { return this._src; }
}

const doc = {
  readyState: 'complete', hidden: false, documentElement: { dataset: {} },
  createElement: tag => (tag === 'canvas' ? makeCanvas(320, 320) : { dataset: {}, append() {}, setAttribute() {} }),
  createElementNS: () => ({ setAttribute() {}, append() {} }),
  getElementById: () => null, addEventListener() {}, removeEventListener() {},
};

const ctx = {
  window: null, document: doc, URL, Image: FakeImage, Float32Array, Uint16Array,
  devicePixelRatio: 1,
  fetch: async url => ({ ok: true, json: async () => (String(url).includes('saber-knight-rig.json') ? rigSpec : { character_assets: [], mascot_assets: [] }) }),
  localStorage: { getItem: () => null, setItem() {} },
  matchMedia: q => ({
    get matches() { return String(q || '').includes('prefers-reduced-motion') ? reducedMatches : false; },
    addEventListener() {}, removeEventListener() {},
  }),
  performance: { now: () => 5000 },
  requestAnimationFrame: () => 1, cancelAnimationFrame() {},
  setTimeout: () => 1, clearTimeout() {},
  addEventListener() {}, removeEventListener() {},
  console, Object, Array, String, Number, Boolean, Math, Set, Map, Promise, RegExp, Date,
};
ctx.window = ctx; ctx.globalThis = ctx;
ctx.location = { href: 'http://127.0.0.1:8765/' };
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(path.join(webDir, 'starlight-rig.js'), 'utf8'), ctx);

async function run() {
  await ctx.AvalonStarlightRig.loadResources();
  const cGl = makeCanvas(600, 600);
  const c2d = makeCanvas(600, 600);
  const rig = ctx.AvalonStarlightRig.create(cGl, { canvas2d: c2d, mountMode: 'direct', priority: 20, autoRun: false });

  // A. Check refined framing ratio (~68%-74% of stage height for full character height 888px)
  const normalMap = rig._computeStageMapping();
  const charHeightRatio = (888 * normalMap.stageScale) / 600;
  rig.setCompareAlign(true);
  const compareMap = rig._computeStageMapping();
  rig.setCompareAlign(false);

  // B. Verify grounded poses have ZERO whole-body float/tilt/stretch while leap is airborne
  const groundedZeroFloat = {};
  for (const pk of ['wave', 'read', 'sword', 'sleep', 'command', 'note', 'guard']) {
    rig.setPose(pk, { instant: true });
    const f = rig._stepSimulation(5400, 0.05);
    groundedZeroFloat[pk] = (f.poseAnim.dy === 0 && f.poseAnim.rot === 0 && f.poseAnim.sx === 1 && f.poseAnim.sy === 1);
  }
  rig.setPose('leap', { instant: true });
  const fLeap = rig._stepSimulation(5500, 0.05);
  const leapIsAirborne = fLeap.poseAnim.dy !== 0;

  // B2. Grounded pose-to-pose transition keeps dy === 0 (no vertical foot lift); leap transition lifts vertically
  rig.setPose('idle', { instant: true });
  rig.triggerPoseTransitionFreeze('wave', 120);
  const fGroundedSwap = rig._stepSimulation(rig.frozenNowMs, 0);
  const groundedSwapZeroDy = Math.abs(fGroundedSwap.poseFx.dy) < 1e-6;
  rig.clearFreeze(false);
  rig.triggerPoseTransitionFreeze('leap', 120);
  const fLeapSwap = rig._stepSimulation(rig.frozenNowMs, 0);
  const leapSwapHasDy = Math.abs(fLeapSwap.poseFx.dy) > 0.5;
  rig.clearFreeze(false);

  // C. WebGL2 articulated parts verification at two distinct timestamps (t1 vs t2)
  const findPartDraw = (draws, part) => draws.find(
    d => d.mode === 0 && d.src && d.src[0] === part.src.x && d.src[1] === part.src.y && d.src[2] === part.src.w && d.src[3] === part.src.h,
  );
  const glPartMotion = {};
  const glFootLocks = {};
  const glChinLocks = {};
  const glExtraFx = {};
  for (const pk of ['wave', 'sword', 'note', 'command', 'guard']) {
    rig.setPose(pk, { instant: true });
    rig.simTimeSec = 0.15;
    glDraws.length = 0; glFxVerts.length = 0;
    rig.renderWithDt(6000, 0.016);
    const snap1 = glDraws.slice();
    const bodyDraw = snap1.find(d => d.mode === 5);
    glFootLocks[pk] = bodyDraw?.parallax ? bodyDraw.parallax[0] : 1;
    glChinLocks[pk] = bodyDraw?.localXform ? bodyDraw.localXform[0] : 0;
    if (pk === 'sword') glExtraFx.sword = glFxVerts.reduce((a, b) => a + b, 0);

    rig.simTimeSec = 0.55;
    glDraws.length = 0;
    rig.renderWithDt(6400, 0.016);
    const snap2 = glDraws.slice();

    for (const part of rigSpec.poses[pk].parts) {
      const d1 = findPartDraw(snap1, part);
      const d2 = findPartDraw(snap2, part);
      const changed = Boolean(d1 && d2) && (
        Math.abs((d1.localXform[2] || 0) - (d2.localXform[2] || 0)) > 1e-4
        || Math.abs((d1.localXform[3] || 1) - (d2.localXform[3] || 1)) > 1e-4
        || Math.abs((d1.parallax[0] || 0) - (d2.parallax[0] || 0)) > 1e-4
        || Math.abs((d1.parallax[1] || 0) - (d2.parallax[1] || 0)) > 1e-4
      );
      glPartMotion[part.id] = { drawn1: Boolean(d1), drawn2: Boolean(d2), animated: changed };
    }
  }

  // Read pose blink patch toggles cleanly with blinkOverride + emits page motes FX
  rig.setPose('read', { instant: true });
  const readPart = rigSpec.poses.read.parts[0];
  rig.setBlinkOverride(0.0);
  glDraws.length = 0; glFxVerts.length = 0;
  rig.renderWithDt(6500, 0.016);
  const readOpenDrawn = Boolean(findPartDraw(glDraws, readPart));
  glExtraFx.read = glFxVerts.reduce((a, b) => a + b, 0);
  rig.setBlinkOverride(1.0);
  glDraws.length = 0;
  rig.renderWithDt(6550, 0.016);
  const readClosedDraw = findPartDraw(glDraws, readPart);
  const readClosedOpacity = readClosedDraw ? readClosedDraw.opacity : 0;
  rig.setBlinkOverride(null);

  // D. Canvas 2D backend renders all 7 parts with real limb animation
  rig.setRendererPreference('canvas2d');
  const findC2dPart = (draws, part) => draws.find(
    d => d.sx === part.src.x && d.sy === part.src.y && d.sw === part.src.w && d.sh === part.src.h,
  );
  const c2dPartDrawn = {};
  for (const pk of ['wave', 'sword', 'note', 'command', 'guard', 'read']) {
    rig.setPose(pk, { instant: true });
    if (pk === 'read') rig.setBlinkOverride(1.0);
    rig.simTimeSec = 0.25;
    c2dDraws.length = 0;
    rig.renderWithDt(7000, 0.016);
    const s1 = c2dDraws.slice();
    rig.simTimeSec = 0.65;
    c2dDraws.length = 0;
    rig.renderWithDt(7400, 0.016);
    const s2 = c2dDraws.slice();
    for (const part of rigSpec.poses[pk].parts) {
      const p1 = findC2dPart(s1, part);
      const p2 = findC2dPart(s2, part);
      c2dPartDrawn[part.id] = {
        drawn: Boolean(p1 && p2),
        rotChanged: Boolean(p1 && p2) && Math.abs(p1.rot - p2.rot) > 1e-4,
      };
    }
    rig.setBlinkOverride(null);
  }

  // E. Reduced motion freezes articulated limb angle/offset cleanly at 0
  reducedMatches = true;
  rig.setRendererPreference('webgl2');
  rig.setPose('wave', { instant: true });
  glDraws.length = 0;
  rig.renderOnce(8000);
  const rmWavePart = findPartDraw(glDraws, rigSpec.poses.wave.parts[0]);
  const rmWaveAngle = rmWavePart ? Math.abs(rmWavePart.localXform[2]) : 99;
  rig.destroy();

  // F. Composer mascot steady-grip paws: zero tapping animate() calls on typing input!
  const pawsImgAnims = [];
  const handSvgAnims = [];
  const pawsRigKeyframes = [];
  function makeDomNode(tag, id = '') {
    const listeners = new Map();
    const node = {
      tagName: String(tag || 'DIV').toUpperCase(),
      id, className: '', textContent: '', value: '', hidden: false,
      children: [], dataset: {}, attributes: {}, firstChild: null, isConnected: true, parentElement: null,
      classList: { add() {}, remove() {}, toggle() {}, contains: () => false },
      setAttribute(k, v) { this.attributes[k] = String(v); },
      getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attributes, k) ? this.attributes[k] : null; },
      removeAttribute(k) { delete this.attributes[k]; },
      addEventListener(t, fn) { const a = listeners.get(t) || []; a.push(fn); listeners.set(t, a); },
      removeEventListener() {},
      dispatchEvent(ev) { for (const fn of (listeners.get(ev.type) || [])) fn(ev); },
      closest: () => null,
      contains(t) { return t === this || this.children.some(c => c.contains?.(t)); },
      getBoundingClientRect: () => ({ left: 400, top: 520, width: 112, height: 84 }),
      animate(kf, opt) {
        const cls = String(this.className || '') + ' ' + String(this.attributes.class || '');
        if (cls.includes('cm-3d-paws-img')) pawsImgAnims.push({ kf, opt });
        if (cls.includes('cm-hand-left') || cls.includes('cm-hand-right')) handSvgAnims.push({ kf, opt });
        if (cls.includes('cm-3d-paws-rig')) pawsRigKeyframes.push(kf);
        return {
          playState: 'running',
          cancel() {},
          play() {},
          effect: {
            setKeyframes(nextKf) {
              if (cls.includes('cm-3d-paws-rig')) pawsRigKeyframes.push(nextKf);
            },
          },
        };
      },
      insertBefore(n, ref) {
        n.parentElement = this;
        const idx = ref ? this.children.indexOf(ref) : -1;
        if (idx >= 0) this.children.splice(idx, 0, n); else this.children.unshift(n);
        this.firstChild = this.children[0] || null;
        return n;
      },
      append(...items) {
        for (const it of items) if (it) { it.parentElement = this; this.children.push(it); }
        this.firstChild = this.children[0] || null;
      },
      replaceChildren(...items) { this.children = []; this.append(...items); },
    };
    return node;
  }
  const composeHost = makeDomNode('section');
  composeHost.append(makeDomNode('form'));
  const bodyInput = makeDomNode('textarea', 'body');
  const mDoc = {
    readyState: 'complete', hidden: false,
    documentElement: makeDomNode('html'),
    createElement: tag => makeDomNode(tag),
    createElementNS: (_ns, tag) => makeDomNode(tag),
    getElementById: id => (id === 'body' ? bodyInput : null),
    querySelector: sel => (sel === '#thread-view .compose' ? composeHost : null),
    addEventListener() {}, removeEventListener() {},
  };
  let mRafCb = null;
  const mCtx = {
    window: null, document: mDoc, URL, Image: FakeImage,
    CustomEvent: class CustomEvent { constructor(t, i) { this.type = t; this.detail = i?.detail; } },
    fetch: async () => ({ ok: true, json: async () => ({ mascot_assets: [] }) }),
    localStorage: { getItem: () => 'knight', setItem() {} },
    matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }),
    performance: { now: () => 9000 },
    requestAnimationFrame: cb => { mRafCb = cb; return 1; },
    cancelAnimationFrame() {},
    setTimeout: () => 1, clearTimeout() {},
    addEventListener() {}, removeEventListener() {}, dispatchEvent() {},
    console, Object, Array, String, Number, Boolean, Math, Set, Map, Promise, RegExp, Date,
  };
  mCtx.window = mCtx; mCtx.globalThis = mCtx;
  mCtx.location = { href: 'http://127.0.0.1:8765/' };
  vm.createContext(mCtx);
  vm.runInContext(fs.readFileSync(path.join(webDir, 'composer-mascot.js'), 'utf8'), mCtx);
  bodyInput.dispatchEvent({ type: 'focus' });
  bodyInput.value = '测试专注看字';
  bodyInput.dispatchEvent({ type: 'input' });
  bodyInput.value = '测试专注看字，手稳抓窗沿';
  bodyInput.dispatchEvent({ type: 'input' });
  if (typeof mRafCb === 'function') mRafCb(9016);
  const lastPawsTransform = pawsRigKeyframes.length
    ? String(pawsRigKeyframes[pawsRigKeyframes.length - 1][1]?.transform || '')
    : '';

  console.log(JSON.stringify({
    charHeightRatio,
    compareOrigin: [compareMap.originX, compareMap.originY],
    groundedZeroFloat,
    leapIsAirborne,
    groundedSwapZeroDy,
    leapSwapHasDy,
    glPartMotion,
    glFootLocks,
    glChinLocks,
    glExtraFx,
    readOpenDrawn,
    readClosedOpacity,
    c2dPartDrawn,
    rmWaveAngle,
    pawsImgTapAnimCount: pawsImgAnims.length,
    handSvgTapAnimCount: handSvgAnims.length,
    lastPawsTransform,
  }));
}
run().catch(e => { console.error(e); process.exit(1); });
"""
        out = _run_node(script, str(WEB_DIR), str(rig_json_path))
        self.assertGreaterEqual(out["charHeightRatio"], 0.66, f"Character ratio too small: {out['charHeightRatio']}")
        self.assertLessEqual(out["charHeightRatio"], 0.75, f"Character ratio too large: {out['charHeightRatio']}")
        self.assertEqual(out["compareOrigin"], [512, 512])
        for pk, ok in out["groundedZeroFloat"].items():
            self.assertTrue(ok, f"Grounded pose '{pk}' must have zero whole-body float/tilt/stretch")
        self.assertTrue(out["leapIsAirborne"], "Airborne leap pose must maintain arc motion")
        self.assertTrue(out["groundedSwapZeroDy"], "Grounded pose-to-pose transition must keep dy=0 (no floating)")
        self.assertTrue(out["leapSwapHasDy"], "Leap pose transition should preserve vertical jump displacement")

        for pid in ("wave_arm", "sword_arm", "note_quill_hand", "command_arm", "command_ring", "guard_shield"):
            info = out["glPartMotion"][pid]
            self.assertTrue(info["drawn1"] and info["drawn2"], f"WebGL2 did not draw articulated part '{pid}'")
            self.assertTrue(info["animated"], f"WebGL2 articulated part '{pid}' did not animate between t1 and t2")
            self.assertTrue(out["c2dPartDrawn"][pid]["drawn"], f"Canvas 2D did not draw articulated part '{pid}'")
        for pid in ("wave_arm", "sword_arm", "command_arm", "command_ring", "guard_shield"):
            self.assertTrue(out["c2dPartDrawn"][pid]["rotChanged"], f"Canvas 2D part '{pid}' rotation did not animate")
        self.assertTrue(out["c2dPartDrawn"]["read_eyes_closed"]["drawn"])

        for pk, lock_val in out["glFootLocks"].items():
            self.assertLess(lock_val, 0.90, f"WebGL2 pose '{pk}' did not pass grounded footLockUvY")
            self.assertGreaterEqual(out["glChinLocks"][pk], 0.36, f"WebGL2 pose '{pk}' did not pass rigid chinUvY")
        self.assertGreater(out["glExtraFx"]["sword"], 0, "Sword pose must emit dynamic blade gleam FX")
        self.assertGreater(out["glExtraFx"]["read"], 0, "Read pose must emit floating book motes FX")
        self.assertFalse(out["readOpenDrawn"], "read_eyes_closed must stay hidden when eyes are open")
        self.assertGreaterEqual(out["readClosedOpacity"], 0.95, "read_eyes_closed must appear at full opacity on blink")
        self.assertLess(out["rmWaveAngle"], 1e-4, "Reduced motion must freeze limb swing angle at 0")

        self.assertEqual(out["pawsImgTapAnimCount"], 0, "Foreground 2D paws MUST NOT run typing tap WAAPI animations")
        self.assertEqual(out["handSvgTapAnimCount"], 0, "Foreground SVG hands MUST NOT run typing tap WAAPI animations")
        self.assertEqual(out["lastPawsTransform"], "translate3d(0.00px, 0.38px, 0px) rotate(0.00deg)")
        self.assertNotIn("transform: translateY(0.35px)", v35_css, "Do not double-stack translateY on pawsImg over pawsRig")

    def test_11_discussion_task_rail_css_hidden_vs_open_and_corridor_layout(self) -> None:
        v35_css = (WEB_DIR / "v35-mascot.css").read_text(encoding="utf-8")
        self.assertRegex(
            v35_css,
            r"\.saber-stage-actor\s*\{[^}]*bottom\s*:\s*22px\s*;",
            "Default >=1420px corridor stage should anchor cleanly at bottom: 22px below telemetry rail",
        )
        self.assertNotIn(
            "max-width: 1459px",
            v35_css,
            "1440x900 must NOT fall into the mid-width lift query that collides with the tok/s telemetry rail",
        )
        self.assertRegex(
            v35_css,
            r"@media\s*\(\s*min-width:\s*1160px\s*\)\s*and\s*\(\s*max-width:\s*1419px\s*\)\s*\{[^}]*\.saber-stage-actor\s*\{[^}]*bottom:\s*20px;\s*width:\s*162px;",
            "1160..1419px corridor stage (incl. 1280x800) must sit at bottom: 20px with width >= 156px for penguin",
        )
        self.assertIn(
            "#discussion-stage:has(> #saber-stage-actor:not([hidden])) .compose { right: 184px; }",
            v35_css,
            "1160..1419px corridor stage must shift .compose right edge clear of #saber-stage-actor & #send",
        )
        self.assertIn(
            "body:has(#saber-stage-actor:not([hidden])) .tr-launcher { bottom: 280px; }",
            v35_css,
            "Collapsed .tr-launcher pill must shift clear above deployed #saber-stage-actor",
        )
        self.assertRegex(
            v35_css,
            r"@media\s*\(\s*min-width:\s*1160px\s*\)\s*and\s*\(\s*max-height:\s*760px\s*\)\s*\{[^}]*\.saber-stage-actor\s*\{[^}]*bottom:\s*12px;\s*width:\s*162px;",
            "Short desktop viewports (e.g. 1440x720 / 1280x720) must compact stage height to stay clear of 5-agent tok/s rail",
        )

        if not shutil.which("node"):
            self.skipTest("Node unavailable")
        rig_json_path = WEB_DIR / "rig" / "saber-knight-rig.json"
        script = r"""
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const webDir = process.argv[1];
const rigSpec = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));

let fakeNow = 200000;
let timerSeq = 0;
const timers = new Map();
function setFakeTimeout(fn, ms = 0) {
  const id = ++timerSeq;
  timers.set(id, { fn, at: fakeNow + Math.max(0, Number(ms) || 0) });
  return id;
}
function clearFakeTimeout(id) { timers.delete(id); }
function advanceTime(deltaMs) {
  const target = fakeNow + deltaMs;
  while (true) {
    let nextId = null;
    let nextAt = Infinity;
    for (const [id, t] of timers.entries()) {
      if (t.at <= target && t.at < nextAt) { nextAt = t.at; nextId = id; }
    }
    if (nextId === null) break;
    const item = timers.get(nextId);
    timers.delete(nextId);
    fakeNow = item.at;
    item.fn();
  }
  fakeNow = target;
}

function make2dCtx() {
  return {
    save() {}, restore() {}, setTransform() {}, clearRect() {}, scale() {},
    translate() {}, rotate() {}, setLineDash() {}, beginPath() {}, arc() {},
    ellipse() {}, moveTo() {}, lineTo() {}, quadraticCurveTo() {}, closePath() {},
    clip() {}, fillRect() {}, drawImage() {}, fill() {}, stroke() {},
    createRadialGradient() { return { addColorStop() {} }; },
    createLinearGradient() { return { addColorStop() {} }; },
  };
}
function makeGl() {
  return {
    VERTEX_SHADER: 1, FRAGMENT_SHADER: 2, COMPILE_STATUS: 3, LINK_STATUS: 4,
    TEXTURE_2D: 5, TEXTURE_WRAP_S: 6, TEXTURE_WRAP_T: 7, CLAMP_TO_EDGE: 8,
    TEXTURE_MIN_FILTER: 9, TEXTURE_MAG_FILTER: 10, LINEAR: 11, RGBA: 12,
    UNSIGNED_BYTE: 13, UNPACK_FLIP_Y_WEBGL: 14, UNPACK_PREMULTIPLY_ALPHA_WEBGL: 15,
    TEXTURE0: 16, TRIANGLES: 17, UNSIGNED_SHORT: 18, BLEND: 19, ONE: 20,
    ONE_MINUS_SRC_ALPHA: 21, COLOR_BUFFER_BIT: 22, ARRAY_BUFFER: 23,
    ELEMENT_ARRAY_BUFFER: 24, STATIC_DRAW: 25, DYNAMIC_DRAW: 26, FLOAT: 27,
    isContextLost: () => false,
    createShader: t => ({ t }), shaderSource() {}, compileShader() {},
    getShaderParameter: () => true, deleteShader() {},
    createProgram: () => ({ uniforms: {} }), attachShader() {}, linkProgram() {},
    getProgramParameter: () => true, deleteProgram() {},
    createVertexArray: () => ({}), deleteVertexArray() {}, bindVertexArray() {},
    createBuffer: () => ({}), deleteBuffer() {}, bindBuffer() {}, bufferData() {},
    enableVertexAttribArray() {}, vertexAttribPointer() {},
    getUniformLocation: (_p, n) => n,
    createTexture: () => ({}), deleteTexture() {}, bindTexture() {},
    texParameteri() {}, texImage2D() {}, pixelStorei() {},
    viewport() {}, clearColor() {}, clear() {}, enable() {}, blendFunc() {},
    useProgram() {}, activeTexture() {},
    uniform1i() {}, uniform1f() {}, uniform2f() {}, uniform4f() {},
    drawElements() {}, drawArrays() {},
  };
}

const idMap = new Map();
function makeNode(tag, id = '') {
  const listeners = new Map();
  let ctxKind = null;
  let ctxObj = null;
  const node = {
    tagName: String(tag || 'DIV').toUpperCase(),
    id, className: '', textContent: '', hidden: false, children: [],
    width: 200, height: 236, clientWidth: 200, clientHeight: 236,
    dataset: {}, attributes: {}, firstChild: null, isConnected: true, parentElement: null,
    _rect: { left: 960, top: 480, right: 1160, bottom: 716, width: 200, height: 236 },
    classList: { add() {}, remove() {}, toggle() {}, contains: () => false },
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
    getBoundingClientRect() { return this._rect; },
    animate: () => ({ cancel() {}, effect: { setKeyframes() {} }, play() {} }),
    getContext(kind) {
      if (ctxKind && ctxKind !== kind) return null;
      ctxKind = kind;
      if (!ctxObj) ctxObj = kind === 'webgl2' ? makeGl() : make2dCtx();
      return ctxObj;
    },
    insertBefore(n, ref) {
      n.parentElement = this;
      const idx = ref ? this.children.indexOf(ref) : -1;
      if (idx >= 0) this.children.splice(idx, 0, n); else this.children.unshift(n);
      this.firstChild = this.children[0] || null;
      return n;
    },
    append(...items) {
      for (const it of items) if (it) { it.parentElement = this; this.children.push(it); }
      this.firstChild = this.children[0] || null;
    },
    replaceChildren(...items) { this.children = []; this.append(...items); },
  };
  if (id) idMap.set(id, node);
  return node;
}

const layoutEl = makeNode('div');
layoutEl.className = 'layout';
layoutEl.dataset.view = 'discussion';
layoutEl.dataset.sanctuary = 'focus';
layoutEl.dataset.drawer = '';
layoutEl.dataset.details = 'false';

const workspaceEl = makeNode('div', 'workspace');
workspaceEl.hidden = false;
const discussionViewEl = makeNode('main', 'discussion-view');
discussionViewEl.hidden = false;
const sanctuaryAsideEl = makeNode('aside', 'sanctuary-stage');
sanctuaryAsideEl.hidden = true;
// Exact real discussion view state from app.js: byId('task-rail').hidden = view !== 'discussion' -> false!
const taskRailEl = makeNode('aside', 'task-rail');
taskRailEl.hidden = false;
taskRailEl._rect = { left: 0, top: 0, right: 0, bottom: 0, width: 0, height: 0 };

const composeHost = makeNode('section');
composeHost.append(makeNode('form'));
makeNode('textarea', 'body');

const actorEl = makeNode('aside', 'saber-stage-actor');
actorEl.hidden = true;
const bubbleEl = makeNode('div', 'saber-stage-bubble');
bubbleEl.hidden = true;
const bubbleTextEl = makeNode('span', 'saber-stage-bubble-text');
bubbleEl.append(bubbleTextEl);
const hitEl = makeNode('div', 'saber-stage-actor-hit');
const glCanvas = makeNode('canvas', 'saber-stage-actor-canvas');
const c2dCanvas = makeNode('canvas', 'saber-stage-actor-2d');
c2dCanvas.hidden = true;
hitEl.append(glCanvas, c2dCanvas);
const captionEl = makeNode('span', 'saber-stage-actor-caption');
const toggleBtn = makeNode('button', 'saber-stage-actor-toggle');
actorEl.append(bubbleEl, hitEl, captionEl, toggleBtn);

// Track MutationObserver registrations so we can prove real attribute mutations trigger auto-avoidance
const observerEntries = [];
class FakeMutationObserver {
  constructor(cb) { this.cb = cb; this.targets = []; }
  observe(target, opts) {
    this.targets.push({ target, opts });
    observerEntries.push({ observer: this, target, opts });
  }
  disconnect() { this.targets = []; }
}
function emitLayoutAttrMutation(attrName) {
  for (const entry of observerEntries) {
    if (entry.target === layoutEl && entry.opts?.attributes) {
      const filter = entry.opts.attributeFilter;
      if (!filter || filter.includes(attrName)) {
        entry.observer.cb([{ type: 'attributes', target: layoutEl, attributeName: attrName }]);
      }
    }
  }
}

let taskRailStyle = { display: 'none', visibility: 'visible' };
let viewportW = 1440;
let viewportH = 900;
const winListeners = new Map();
const doc = {
  readyState: 'complete', hidden: false,
  body: makeNode('body'),
  documentElement: makeNode('html'),
  createElement: tag => makeNode(tag),
  createElementNS: (_ns, tag) => makeNode(tag),
  getElementById: id => idMap.get(id) || null,
  querySelector: sel => {
    if (sel === '#thread-view .compose') return composeHost;
    if (sel === '.layout') return layoutEl;
    if (sel === 'dialog[open]') return null;
    return null;
  },
  querySelectorAll: () => [],
  addEventListener() {}, removeEventListener() {},
};

class FakeImage {
  constructor() { this._src = ''; this.naturalWidth = 0; this.naturalHeight = 0; }
  set src(val) { this._src = val; this.naturalWidth = 1024; this.naturalHeight = 1024; if (this.onload) this.onload(); }
  get src() { return this._src; }
}
const FakeDate = class extends Date { static now() { return fakeNow; } };

const ctx = {
  window: null, document: doc, URL, Image: FakeImage, Float32Array, Uint16Array, Element: Object,
  Date: FakeDate,
  MutationObserver: FakeMutationObserver,
  CustomEvent: class CustomEvent { constructor(type, init) { this.type = type; this.detail = init?.detail; } },
  navigator: { onLine: true },
  get innerWidth() { return viewportW; },
  get innerHeight() { return viewportH; },
  getComputedStyle: el => (el === taskRailEl ? taskRailStyle : { display: 'block', visibility: 'visible' }),
  fetch: async url => ({ ok: true, json: async () => (String(url).includes('saber-knight-rig.json') ? rigSpec : { mascot_assets: [] }) }),
  localStorage: { getItem: () => 'knight', setItem() {} },
  matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }),
  performance: { now: () => fakeNow },
  requestAnimationFrame: () => 1, cancelAnimationFrame() {},
  setTimeout: setFakeTimeout, clearTimeout: clearFakeTimeout,
  addEventListener(t, fn) { const a = winListeners.get(t) || []; a.push(fn); winListeners.set(t, a); },
  removeEventListener() {},
  dispatchEvent(ev) { for (const fn of (winListeners.get(ev.type) || [])) fn(ev); },
  avalonAppBridge: { getMe: () => ({ id: 'owner' }), getThread: () => ({ id: 't1', tasks: [] }), getCommanderRuns: () => [] },
  console, Object, Array, String, Number, Boolean, Math, Set, Map, Promise, RegExp,
};
ctx.window = ctx; ctx.globalThis = ctx;
ctx.location = { href: 'http://127.0.0.1:8765/?view=discussion&thread=t1' };
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(path.join(webDir, 'starlight-rig.js'), 'utf8'), ctx);
vm.runInContext(fs.readFileSync(path.join(webDir, 'composer-mascot.js'), 'utf8'), ctx);
vm.runInContext(fs.readFileSync(path.join(webDir, 'saber-director.js'), 'utf8'), ctx);

async function run() {
  await ctx.AvalonStarlightRig.loadResources();
  const dir = ctx.AvalonSaberDirector;

  const layoutObs = observerEntries.find(e => e.target === layoutEl);
  const observedAttrs = layoutObs?.opts?.attributeFilter || [];

  // 1. Real discussion page: taskRail.hidden=false, CSS display:none, data-details='false', data-drawer='' -> NOT suppressed!
  const stInit = dir.getState();
  const initSuppressedAttr = doc.documentElement.dataset.directorSuppressed;

  // 2. Clicking "唤出驻场" (setPinned(true)) deploys Saber to corridor stage and immediately syncs button label!
  dir.setPinned(true);
  const toggleTextOnLeapStart = toggleBtn.textContent;
  advanceTime(340);
  const stPinned = dir.getState();
  const actorHiddenWhenPinned = actorEl.hidden;

  // 3. Opening desktop detail rail (data-details='true', display:block, visible rect) -> MutationObserver auto-avoids!
  layoutEl.dataset.details = 'true';
  taskRailStyle = { display: 'block', visibility: 'visible' };
  taskRailEl._rect = { left: 1136, top: 46, right: 1440, bottom: 900, width: 304, height: 854 };
  emitLayoutAttrMutation('data-details');
  const stDetailsOpen = dir.getState();
  const actorHiddenWhenDetailsOpen = actorEl.hidden;
  const suppressedAttrWhenDetailsOpen = doc.documentElement.dataset.directorSuppressed;

  // 4. Closing desktop detail rail (data-details='false', display:none, 0 rect) -> MutationObserver auto-restores!
  layoutEl.dataset.details = 'false';
  taskRailStyle = { display: 'none', visibility: 'visible' };
  taskRailEl._rect = { left: 0, top: 0, right: 0, bottom: 0, width: 0, height: 0 };
  emitLayoutAttrMutation('data-details');
  advanceTime(340);
  const stDetailsClosed = dir.getState();
  const actorHiddenWhenDetailsClosed = actorEl.hidden;

  // 5. Opening drawer mode (data-drawer='detail') -> MutationObserver auto-avoids; closing restores!
  layoutEl.dataset.drawer = 'detail';
  taskRailStyle = { display: 'block', visibility: 'visible' };
  taskRailEl._rect = { left: 1115, top: 46, right: 1440, bottom: 900, width: 325, height: 854 };
  emitLayoutAttrMutation('data-drawer');
  const stDrawerOpen = dir.getState();
  layoutEl.dataset.drawer = '';
  taskRailStyle = { display: 'none', visibility: 'visible' };
  taskRailEl._rect = { left: 0, top: 0, right: 0, bottom: 0, width: 0, height: 0 };
  emitLayoutAttrMutation('data-drawer');
  advanceTime(340);
  const stDrawerClosed = dir.getState();

  // 6. Unpin and verify dispatching a real task deploys cleanly at 1280x800 too!
  dir.setPinned(false);
  advanceTime(400);
  viewportW = 1280;
  viewportH = 800;
  dir.emitSignal({ topic: 'task.created', payload: { task_id: 'task-real-1', status: 'running' } });
  advanceTime(340);
  const stTaskAt1280 = dir.getState();
  const actorHiddenAt1280 = actorEl.hidden;

  // 7. Edge cases: CSS visibility:hidden / collapse / opacity:0, off-screen rect, null rect, and visible-over-stale-attr
  delete layoutEl.dataset.details;
  taskRailStyle = { display: 'block', visibility: 'hidden' };
  taskRailEl._rect = { left: 976, top: 46, right: 1280, bottom: 800, width: 304, height: 754 };
  dir.evaluateNow();
  const stVisHidden = dir.getState();

  taskRailStyle = { display: 'block', visibility: 'collapse' };
  dir.evaluateNow();
  const stVisCollapse = dir.getState();

  taskRailStyle = { display: 'block', visibility: 'visible', opacity: '0' };
  dir.evaluateNow();
  const stOpacityZero = dir.getState();

  taskRailStyle = { display: 'block', visibility: 'visible', opacity: '1' };
  taskRailEl._rect = { left: 1400, top: 46, right: 1704, bottom: 800, width: 304, height: 754 };
  dir.evaluateNow();
  const stOffscreen = dir.getState();

  // Null rect + unset data-details must NOT falsely suppress just because getComputedStyle exists
  taskRailEl._rect = null;
  dir.evaluateNow();
  const stNullRectUnsetDetails = dir.getState();

  // Truly rendered visible in-viewport rail MUST suppress even if data-details attribute is stale ('false')
  layoutEl.dataset.details = 'false';
  taskRailStyle = { display: 'block', visibility: 'visible', opacity: '1' };
  taskRailEl._rect = { left: 976, top: 46, right: 1280, bottom: 800, width: 304, height: 754 };
  dir.evaluateNow();
  const stVisibleDespiteStaleDetails = dir.getState();

  // Restore clean collapsed state
  taskRailStyle = { display: 'none', visibility: 'visible', opacity: '1' };
  taskRailEl._rect = { left: 0, top: 0, right: 0, bottom: 0, width: 0, height: 0 };
  dir.evaluateNow();

  console.log(JSON.stringify({
    observedAttrs,
    stInit,
    initSuppressedAttr,
    toggleTextOnLeapStart,
    stPinned,
    actorHiddenWhenPinned,
    stDetailsOpen,
    actorHiddenWhenDetailsOpen,
    suppressedAttrWhenDetailsOpen,
    stDetailsClosed,
    actorHiddenWhenDetailsClosed,
    stDrawerOpen,
    stDrawerClosed,
    stTaskAt1280,
    actorHiddenAt1280,
    stVisHidden,
    stVisCollapse,
    stOpacityZero,
    stOffscreen,
    stNullRectUnsetDetails,
    stVisibleDespiteStaleDetails,
  }));
}
run().catch(e => { console.error(e); process.exit(1); });
"""
        out = _run_node(script, str(WEB_DIR), str(rig_json_path))
        self.assertIn("data-details", out["observedAttrs"], "MutationObserver must watch .layout data-details")
        self.assertIn("data-drawer", out["observedAttrs"], "MutationObserver must watch .layout data-drawer")
        self.assertIn("class", out["observedAttrs"], "MutationObserver must watch class toggles on layout/rail")

        # Real discussion page with taskRail.hidden=false but collapsed in CSS must NOT suppress
        self.assertFalse(out["stInit"]["suppressed"], "Collapsed #task-rail must NOT suppress corridor stage")
        self.assertEqual(out["initSuppressedAttr"], "0")
        self.assertEqual(out["toggleTextOnLeapStart"], "取消驻场", "Pin button label must update on leap start")

        # Manual pin deploys cleanly
        self.assertFalse(out["stPinned"]["suppressed"])
        self.assertTrue(out["stPinned"]["deployed"])
        self.assertTrue(out["stPinned"]["mascotDeployed"])
        self.assertFalse(out["actorHiddenWhenPinned"])

        # Opening desktop detail rail auto-suppresses via MutationObserver
        self.assertTrue(out["stDetailsOpen"]["suppressed"])
        self.assertFalse(out["stDetailsOpen"]["deployed"])
        self.assertFalse(out["stDetailsOpen"]["mascotDeployed"])
        self.assertTrue(out["actorHiddenWhenDetailsOpen"])
        self.assertEqual(out["suppressedAttrWhenDetailsOpen"], "1")

        # Closing desktop detail rail auto-restores via MutationObserver
        self.assertFalse(out["stDetailsClosed"]["suppressed"])
        self.assertTrue(out["stDetailsClosed"]["deployed"])
        self.assertFalse(out["actorHiddenWhenDetailsClosed"])

        # Drawer mode open/close auto-avoids and auto-restores
        self.assertTrue(out["stDrawerOpen"]["suppressed"])
        self.assertFalse(out["stDrawerOpen"]["deployed"])
        self.assertFalse(out["stDrawerClosed"]["suppressed"])
        self.assertTrue(out["stDrawerClosed"]["deployed"])

        # Real task dispatch deploys cleanly at 1280x800
        self.assertFalse(out["stTaskAt1280"]["suppressed"])
        self.assertTrue(out["stTaskAt1280"]["deployed"])
        self.assertEqual(out["stTaskAt1280"]["scenario"], "command")
        self.assertFalse(out["actorHiddenAt1280"])

        # visibility:hidden/collapse, opacity:0, offscreen, and null rect do not falsely suppress
        self.assertFalse(out["stVisHidden"]["suppressed"])
        self.assertFalse(out["stVisCollapse"]["suppressed"])
        self.assertFalse(out["stOpacityZero"]["suppressed"])
        self.assertFalse(out["stOffscreen"]["suppressed"])
        self.assertFalse(out["stNullRectUnsetDetails"]["suppressed"])
        # Genuinely visible in-viewport rail MUST suppress even if data-details is stale
        self.assertTrue(out["stVisibleDespiteStaleDetails"]["suppressed"])

    def test_12_peeking_5layer_live_face_typing_gaze_and_refined_paws(self) -> None:
        # 1. One-master two-segment split asset checks:
        #    - saber-knight-rig-atlas.webp <= 450 KiB (contains peeking_torso, 0 new atlas files)
        #    - saber-knight-rig.json carries valid peekingTorso atlas rect, dst512, neckPivot & headAlign
        #    - saber-mascot-paws.webp <= 100 KiB, zero EXIF/XMP, 512x384, strictly transparent above y=304
        #      (ZERO sleeves/cuffs/glove-backs in foreground; ONLY curved half-fingertips crossing rim_y=311!)
        rig_atlas_path = REPO_ROOT / "assets" / "brand" / "avalon" / "characters" / "saber" / "saber-knight-rig-atlas.webp"
        self.assert_omitted_image(rig_atlas_path, 450 * 1024)
        rig_doc = json.loads((WEB_DIR / "rig" / "saber-knight-rig.json").read_text(encoding="utf-8"))
        pt_spec = rig_doc.get("peekingTorso")
        self.assertIsInstance(pt_spec, dict, "Missing peekingTorso metadata in saber-knight-rig.json")
        self.assertIn("peeking_torso", rig_doc.get("sprites", {}), "Missing peeking_torso in rig sprites")
        pt_src = pt_spec.get("src", {})
        self.assertGreaterEqual(pt_src.get("x", -1), 0)
        self.assertGreaterEqual(pt_src.get("y", -1), 0)
        self.assertGreater(pt_src.get("w", 0), 300)
        self.assertGreater(pt_src.get("h", 0), 140)
        self.assertLessEqual(pt_src["x"] + pt_src["w"], 1280)
        self.assertLessEqual(pt_src["y"] + pt_src["h"], 1280)
        self.assertEqual(pt_spec.get("rimY"), 311)
        pt_dst = pt_spec.get("dst512", {})
        self.assertLess(pt_dst.get("y", 999), 220)
        self.assertGreaterEqual(pt_dst.get("y", 0) + pt_dst.get("h", 0), 313.5, "peeking_torso must carry >=2.5px safety skirt behind rim_y=311")
        self.assertEqual(len(pt_spec.get("neckPivot512", [])), 2)
        self.assertEqual(pt_spec.get("neckPivot"), pt_spec.get("neckPivot512"))
        head_align = pt_spec.get("headAlign", {})
        self.assertGreater(head_align.get("scale", 0), 0.45)
        self.assertLessEqual(head_align.get("maxHeadTiltDeg", 99), 3.6)
        self.assertGreaterEqual(len(head_align.get("headClipPolyCanon", [])), 10)

        paws_path = REPO_ROOT / "assets" / "brand" / "avalon" / "mascot" / "saber-mascot-paws.webp"
        self.assert_omitted_image(paws_path, 100 * 1024)

        # 1b. Every svgGlyph referenced by composer-mascot.js must exist in tabler-sprite.svg (no empty badge circles!)
        sprite_txt = (WEB_DIR / "vendor" / "tabler-sprite.svg").read_text(encoding="utf-8")
        mascot_js_txt = (WEB_DIR / "composer-mascot.js").read_text(encoding="utf-8")
        for sym_id in re.findall(r"svgGlyph\(\s*'([^']+)'", mascot_js_txt):
            self.assertIn(f'id="{sym_id}"', sprite_txt, f"Missing SVG sprite symbol #{sym_id} referenced by composer-mascot.js")
        v35_css_txt = (WEB_DIR / "v35-mascot.css").read_text(encoding="utf-8")
        self.assertIn(".composer-mascot-trigger:hover", v35_css_txt)
        self.assertIn("background: transparent", v35_css_txt)

        # 2. Strict CSP, zero emoji, and site-wide CSS/JS line-count budgets
        for rel in ("composer-mascot.js", "starlight-rig.js", "saber-showcase.js", "saber-showcase.html", "saber-showcase.css", "v35-mascot.css"):
            p = WEB_DIR / rel
            raw_txt = p.read_text(encoding="utf-8")
            stripped = _strip_comments(raw_txt, p.suffix.lower())
            self.assertIsNone(CSP_HAZARD_RE.search(stripped), f"Strict-CSP hazard in web/{rel}")
            self.assertIsNone(EMOJI_RE.search(stripped), f"Emoji detected in web/{rel}")
            if p.suffix.lower() == ".js" and shutil.which("node"):
                chk = subprocess.run(["node", "--check", str(p)], capture_output=True, text=True, check=False)
                self.assertEqual(chk.returncode, 0, f"node --check failed on web/{rel}: {chk.stderr}")

        total_css_lines = sum(len(f.read_text(encoding="utf-8").splitlines()) for f in WEB_DIR.glob("*.css"))
        self.assertLess(total_css_lines, 10800, f"web/*.css total lines must stay < 10,800 (got {total_css_lines})")
        self.assertLessEqual(len((WEB_DIR / "v35-mascot.css").read_text(encoding="utf-8").splitlines()), 350)
        self.assertLessEqual(len((WEB_DIR / "app.js").read_text(encoding="utf-8").splitlines()), 5700)
        self.assertLessEqual(len((WEB_DIR / "v36-roster-bar.js").read_text(encoding="utf-8").splitlines()), 420)

        sc_html = (WEB_DIR / "saber-showcase.html").read_text(encoding="utf-8")
        self.assertIn('id="sc-mini-live-face"', sc_html)

        if not shutil.which("node"):
            self.skipTest("Node unavailable")

        # 3. Node VM deep runtime verification:
        #    - 5-layer Canvas 2D peeking face mouse gaze tracking (left/right/leave)
        #    - Typing caret horizontal left->right gaze sweep, backspace/newline sweep-back, >1.8s lift-up
        #    - Ahoge spring bounce, curious tilt, blush, mouth_1 reading rhythm, send cheer smile+mouth_4
        #    - Zero extra WebGL2, 0 fps when deployed/hidden/reduced-motion, non-knight fallback
        #    - Preserves [backWrap, FORM, frontWrap, popover] order & single-slot WAAPI contract
        rig_json_path = WEB_DIR / "rig" / "saber-knight-rig.json"
        script = r"""
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const webDir = process.argv[1];
const rigSpec = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));

let glAttempts = 0;
let drawImageCalls = 0;
let sourceAtopCount = 0;
let clipCalls = 0;
let fakeNow = 10000;
let reducedMatches = false;
let rafSeq = 0;
const rafMap = new Map();
const winListeners = new Map();
const docListeners = new Map();
const backAnims = [];
const pawsAnims = [];
const torsoDrawRecords = [];
const headBodyDrawRecords = [];

function make2dCtx() {
  let gco = 'source-over';
  const stack = [];
  let cur = { tx: 0, ty: 0, rot: 0, sx: 1, sy: 1 };
  const ptSrc = rigSpec.peekingTorso?.src;
  const bodySrc = rigSpec.sprites?.body_base?.src;
  return {
    get globalCompositeOperation() { return gco; },
    set globalCompositeOperation(v) { gco = v; if (v === 'source-atop') sourceAtopCount++; },
    globalAlpha: 1,
    fillStyle: '#000',
    strokeStyle: '#000',
    save() { stack.push({ ...cur }); },
    restore() { if (stack.length) cur = stack.pop(); },
    setTransform() { cur = { tx: 0, ty: 0, rot: 0, sx: 1, sy: 1 }; },
    clearRect() {},
    scale(x, y) { cur.sx *= x; cur.sy *= y; },
    translate(x, y) { cur.tx += x; cur.ty += y; },
    rotate(a) { cur.rot += a; },
    beginPath() {}, moveTo() {}, lineTo() {},
    quadraticCurveTo() {}, closePath() {},
    clip() { clipCalls++; },
    fill() {}, stroke() {}, fillRect() {},
    drawImage(_img, sx, sy, sw, sh, dx, dy, dw, dh) {
      drawImageCalls++;
      if (ptSrc && sx === ptSrc.x && sy === ptSrc.y && sw === ptSrc.w && sh === ptSrc.h) {
        torsoDrawRecords.push({ dx, dy, dw, dh, tx: cur.tx, ty: cur.ty, rot: cur.rot });
      }
      if (bodySrc && sx === bodySrc.x && sy === bodySrc.y && sw === bodySrc.w) {
        headBodyDrawRecords.push({ sh, tx: cur.tx, ty: cur.ty, rot: cur.rot });
      }
    },
    createLinearGradient() { return { addColorStop() {} }; },
    createImageData(w, h) { return { width: w, height: h, data: new Uint8ClampedArray(w * h * 4) }; },
    putImageData() {},
  };
}

function makeNode(tag, id = '') {
  const listeners = new Map();
  let ctx2d = null;
  const node = {
    tagName: String(tag || 'DIV').toUpperCase(),
    id, className: '', textContent: '', value: '', selectionStart: 0,
    hidden: false, width: 224, height: 168, clientWidth: 360, clientHeight: 48,
    children: [], dataset: {}, attributes: {}, firstChild: null, isConnected: true, parentElement: null,
    classList: { add() {}, remove() {}, toggle() {}, contains: () => false },
    setAttribute(k, v) { this.attributes[k] = String(v); },
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attributes, k) ? this.attributes[k] : null; },
    removeAttribute(k) { delete this.attributes[k]; },
    addEventListener(t, fn) { const a = listeners.get(t) || []; a.push(fn); listeners.set(t, a); },
    removeEventListener() {},
    dispatchEvent(ev) {
      const e = ev || { type: '' };
      if (!e.preventDefault) e.preventDefault = () => {};
      if (!e.stopPropagation) e.stopPropagation = () => {};
      for (const fn of (listeners.get(e.type) || [])) fn(e);
    },
    closest: () => null,
    contains(t) { return t === this || this.children.some(c => c.contains?.(t)); },
    getBoundingClientRect() {
      if (this.tagName === 'TEXTAREA') return { left: 100, top: 600, width: 360, height: 48 };
      return { left: 400, top: 520, width: 112, height: 84 };
    },
    getContext(kind) {
      if (kind === 'webgl2') { glAttempts++; return null; }
      if (!ctx2d) ctx2d = make2dCtx();
      return ctx2d;
    },
    animate(kf, opts) {
      const rec = { kf, opts };
      if (this.className.includes('cm-3d-back-stage')) backAnims.push(rec);
      if (this.className.includes('cm-3d-paws-rig')) pawsAnims.push(rec);
      return {
        currentTime: 0,
        effect: { setKeyframes(nextKf) { rec.kf = nextKf; } },
        play() {},
        cancel() {},
      };
    },
    insertBefore(n, ref) {
      n.parentElement = this;
      const idx = ref ? this.children.indexOf(ref) : -1;
      if (idx >= 0) this.children.splice(idx, 0, n); else this.children.unshift(n);
      this.firstChild = this.children[0] || null;
      return n;
    },
    append(...items) {
      for (const it of items) if (it) { it.parentElement = this; this.children.push(it); }
      this.firstChild = this.children[0] || null;
    },
    replaceChildren(...items) { this.children = []; this.append(...items); },
  };
  return node;
}

class FakeImage {
  constructor() { this._src = ''; this.naturalWidth = 0; this.naturalHeight = 0; }
  set src(val) {
    this._src = val;
    this.naturalWidth = val.includes('rig-atlas') ? 1280 : 512;
    this.naturalHeight = val.includes('rig-atlas') ? 1280 : 384;
    if (typeof this.onload === 'function') this.onload();
  }
  get src() { return this._src; }
}

const composeHost = makeNode('section');
const composeForm = makeNode('form', 'composer');
composeHost.append(composeForm);
const bodyInput = makeNode('textarea', 'body');
bodyInput.form = composeForm;

const manifestItems = [
  { web_url: '/brand/mascot/saber-mascot-knight.webp', available: true, sha256: '1'.repeat(64) },
  { web_url: '/brand/mascot/saber-mascot-knight-blink.webp', available: true, sha256: '2'.repeat(64) },
  { web_url: '/brand/mascot/saber-mascot-knight-happy.webp', available: true, sha256: '3'.repeat(64) },
  { web_url: '/brand/mascot/saber-mascot-knight-thinking.webp', available: true, sha256: '4'.repeat(64) },
  { web_url: '/brand/mascot/saber-mascot-paws.webp', available: true, sha256: '5'.repeat(64) },
  { web_url: '/brand/mascot/saber-mascot-scholar.webp', available: true, sha256: '6'.repeat(64) },
  { web_url: '/brand/mascot/saber-mascot-paws-scholar.webp', available: true, sha256: '7'.repeat(64) },
];

const doc = {
  readyState: 'complete',
  hidden: false,
  documentElement: makeNode('html'),
  createElement: tag => makeNode(tag),
  createElementNS: (_ns, tag) => makeNode(tag),
  getElementById: id => (id === 'body' ? bodyInput : null),
  querySelector: sel => (sel === '#thread-view .compose' ? composeHost : null),
  addEventListener(t, fn) { const a = docListeners.get(t) || []; a.push(fn); docListeners.set(t, a); },
  removeEventListener() {},
};

const ctx = {
  window: null, document: doc, URL, Image: FakeImage, Float32Array, Uint16Array, Uint8ClampedArray, Element: Object,
  devicePixelRatio: 2,
  CustomEvent: class CustomEvent { constructor(t, i) { this.type = t; this.detail = i?.detail; } },
  fetch: async url => ({
    ok: true,
    json: async () => (String(url).includes('saber-knight-rig.json') ? rigSpec : { mascot_assets: manifestItems }),
  }),
  localStorage: { getItem: () => 'knight', setItem() {} },
  matchMedia: q => ({
    get matches() { return String(q || '').includes('prefers-reduced-motion') ? reducedMatches : false; },
    addEventListener() {}, removeEventListener() {},
  }),
  performance: { now: () => fakeNow },
  requestAnimationFrame: fn => { const id = ++rafSeq; rafMap.set(id, fn); return id; },
  cancelAnimationFrame: id => { rafMap.delete(id); },
  setTimeout: () => 1, clearTimeout() {},
  addEventListener(t, fn) { const a = winListeners.get(t) || []; a.push(fn); winListeners.set(t, a); },
  removeEventListener() {},
  dispatchEvent() {},
  console, Object, Array, String, Number, Boolean, Math, Set, Map, Promise, RegExp, Date,
};
ctx.window = ctx; ctx.globalThis = ctx;
ctx.location = { href: 'http://127.0.0.1:8765/' };
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(path.join(webDir, 'starlight-rig.js'), 'utf8'), ctx);
vm.runInContext(fs.readFileSync(path.join(webDir, 'live2d-bridge.js'), 'utf8'), ctx);
vm.runInContext(fs.readFileSync(path.join(webDir, 'composer-mascot.js'), 'utf8'), ctx);

function stepLive(frames = 25, stepMs = 16) {
  for (let i = 0; i < frames; i++) {
    fakeNow += stepMs;
    ctx.avalonComposerMascot.stepLiveFaceForTest(fakeNow, stepMs / 1000);
  }
}

async function run() {
  await ctx.AvalonAssetManifest.ready();
  await ctx.AvalonStarlightRig.loadPeekingResources();
  await Promise.resolve();
  await Promise.resolve();

  const hostChildOrder = composeHost.children.map(c => c.className || c.tagName);
  const backWrap = composeHost.children[0];
  const liveFaceAttrOnKnight = backWrap.dataset.liveFace;

  // 1. Mouse gaze tracking: pointer far left -> negative gazeX, pointer far right -> positive gazeX
  for (const fn of (winListeners.get('pointermove') || [])) fn({ clientX: 60, clientY: 420 });
  stepLive(32);
  const diagLeft = ctx.avalonComposerMascot.getLiveFaceDiagnostics();

  for (const fn of (winListeners.get('pointermove') || [])) fn({ clientX: 960, clientY: 420 });
  stepLive(36);
  const diagRight = ctx.avalonComposerMascot.getLiveFaceDiagnostics();

  // Trigger outer gaze WAAPI frame to verify single-slot WAAPI contract still holds
  for (const [, fn] of [...rafMap.entries()]) fn(fakeNow);

  // 2. Typing caret sweep: short text -> gazeX near left (-0.85), longer text -> gazeX shifts right,
  //    newline -> sweeps back left; ahoge spring bounces; blush & mouth_1 react!
  bodyInput.dispatchEvent({ type: 'focus' });
  bodyInput.value = '你';
  bodyInput.selectionStart = 1;
  bodyInput.dispatchEvent({ type: 'input' });
  stepLive(24);
  const diagTypeStart = ctx.avalonComposerMascot.getLiveFaceDiagnostics();

  let maxAhogeAbs = Math.abs(diagTypeStart.ahogeAngle);
  const sentence = '你好阿瓦隆，正在测试五层活人趴窗逐字追看与呆毛弹性摇曳效果！';
  for (let i = 2; i <= 18; i++) {
    fakeNow += 65;
    bodyInput.value = sentence.slice(0, i);
    bodyInput.selectionStart = i;
    bodyInput.dispatchEvent({ type: 'input' });
    ctx.avalonComposerMascot.stepLiveFaceForTest(fakeNow, 0.016);
    const d = ctx.avalonComposerMascot.getLiveFaceDiagnostics();
    if (Math.abs(d.ahogeAngle) > maxAhogeAbs) maxAhogeAbs = Math.abs(d.ahogeAngle);
  }
  stepLive(24);
  const diagTypeMid = ctx.avalonComposerMascot.getLiveFaceDiagnostics();

  // Newline sweeps eyes smoothly back to left start of new line
  fakeNow += 80;
  bodyInput.value = bodyInput.value + '\n新';
  bodyInput.selectionStart = bodyInput.value.length;
  bodyInput.dispatchEvent({ type: 'input' });
  stepLive(26);
  const diagTypeNewline = ctx.avalonComposerMascot.getLiveFaceDiagnostics();

  // Stop typing for > 1.8s -> eyes lift back up from caret reading to follow pointer!
  fakeNow += 1950;
  stepLive(28);
  const diagAfterTypingHold = ctx.avalonComposerMascot.getLiveFaceDiagnostics();

  // Regression A: Non-keystroke focus/click/arrow caret navigation must NOT bounce ahoge or trigger fake typing!
  bodyInput.dispatchEvent({ type: 'blur' });
  stepLive(18);
  const beforeFocusClick = ctx.avalonComposerMascot.getLiveFaceDiagnostics();
  bodyInput.dispatchEvent({ type: 'focus' });
  bodyInput.selectionStart = 4;
  bodyInput.dispatchEvent({ type: 'click' });
  bodyInput.dispatchEvent({ type: 'keyup', key: 'ArrowLeft' });
  stepLive(3);
  const afterFocusClick = ctx.avalonComposerMascot.getLiveFaceDiagnostics();

  // Regression B: Wide 740px composer must NOT prematurely soft-wrap at char 36!
  const wide38 = ctx.avalonComposerMascot.computeTypingCaretGaze({
    value: '测'.repeat(38),
    selectionStart: 38,
    clientWidth: 740,
    tagName: 'TEXTAREA',
  });
  const wide10 = ctx.avalonComposerMascot.computeTypingCaretGaze({
    value: '测'.repeat(10),
    selectionStart: 10,
    clientWidth: 740,
    tagName: 'TEXTAREA',
  });

  // Regression C: IME compositionupdate tracks smoothly without error
  fakeNow += 120;
  bodyInput.value = '拼音输入中';
  bodyInput.selectionStart = 5;
  bodyInput.dispatchEvent({ type: 'compositionstart' });
  bodyInput.dispatchEvent({ type: 'compositionupdate', data: 'pinyin' });
  bodyInput.dispatchEvent({ type: 'compositionend', data: '拼音输入中' });
  stepLive(8);
  const diagAfterIme = ctx.avalonComposerMascot.getLiveFaceDiagnostics();

  // 3. Submit triggers INSTANT send cheer BEFORE saber-director deploys (0ms smile + mouth_4!)
  composeForm.dispatchEvent({ type: 'submit' });
  const diagSendInstant = ctx.avalonComposerMascot.getLiveFaceDiagnostics();
  stepLive(16);
  const diagSendCheer = ctx.avalonComposerMascot.getLiveFaceDiagnostics();

  // 4. 90s Nap closes eyes to 100% peacefully
  fakeNow += 1200;
  ctx.avalonComposerMascot.setNapMode(true);
  stepLive(45);
  const diagNap = ctx.avalonComposerMascot.getLiveFaceDiagnostics();
  ctx.avalonComposerMascot.setNapMode(false);

  // Regression D: triggerHeadPat() without nowOverride uses real Date.now() instead of Number(null)===0
  ctx.avalonComposerMascot.triggerHeadPat();
  const pat2 = ctx.avalonComposerMascot.triggerHeadPat(undefined, Date.now() + 5000);
  const patNotFalseCombo = !pat2.isEasterEgg;

  // 5. Power & a11y guards: deployed=true -> 0 fps (running=false); hidden -> 0 fps; non-knight -> liveFace='0'
  ctx.avalonComposerMascot.setDeployed(true);
  const diagDeployed = ctx.avalonComposerMascot.getLiveFaceDiagnostics();
  ctx.avalonComposerMascot.setDeployed(false);

  doc.hidden = true;
  for (const fn of (docListeners.get('visibilitychange') || [])) fn();
  const diagHidden = ctx.avalonComposerMascot.getLiveFaceDiagnostics();
  doc.hidden = false;
  for (const fn of (docListeners.get('visibilitychange') || [])) fn();

  ctx.avalonComposerMascot.setForm('scholar', { fromStage: true });
  const liveFaceAttrOnScholar = backWrap.dataset.liveFace;
  const diagScholar = ctx.avalonComposerMascot.getLiveFaceDiagnostics();

  // Regression E: knight -> scholar (gaze deflects outer WAAPI) -> knight MUST snap BOTH kf[0] & kf[1]
  // immediately to 0px/0deg (zero 120ms asymmetric slide!) while preserving single-slot WAAPI count === 1!
  for (const fn of (winListeners.get('pointermove') || [])) fn({ clientX: 40, clientY: 160 });
  for (let i = 0; i < 16; i++) {
    fakeNow += 16;
    const entries = [...rafMap.entries()];
    rafMap.clear();
    for (const [, fn] of entries) fn(fakeNow);
  }
  const scholarBackKfEnd = backAnims.length ? backAnims[backAnims.length - 1].kf[1]?.transform : null;
  ctx.avalonComposerMascot.setForm('knight', { fromStage: true });
  const knightBackKfAfterReturn = backAnims.length ? backAnims[backAnims.length - 1].kf.map(k => k.transform) : null;
  const knightPawsKfAfterReturn = pawsAnims.length ? pawsAnims[pawsAnims.length - 1].kf.map(k => k.transform) : null;

  // Regression F: setNapMode(true) during active typing immediately clears typing state (no typing+nap clash)
  bodyInput.value = '正在输入时切入小憩';
  bodyInput.selectionStart = bodyInput.value.length;
  bodyInput.dispatchEvent({ type: 'input' });
  ctx.avalonComposerMascot.setNapMode(true);
  const stateAfterNapDuringTyping = ctx.avalonComposerMascot.getState();
  const stateAttrAfterNapDuringTyping = backWrap.dataset.mascotState;
  const napAttrAfterNapDuringTyping = backWrap.dataset.mascotNap;
  ctx.avalonComposerMascot.setNapMode(false);

  console.log(JSON.stringify({
    glAttempts,
    rigGlCount: ctx.AvalonStarlightRig.getRigWebGL2ContextCount(),
    drawImageCalls,
    sourceAtopCount,
    clipCalls,
    torsoDrawCount: torsoDrawRecords.length,
    torsoMaxDrift: torsoDrawRecords.reduce((m, r) => Math.max(m, Math.abs(r.tx), Math.abs(r.ty), Math.abs(r.rot)), 0),
    torsoAllSameDst: torsoDrawRecords.length > 0 && torsoDrawRecords.every(
      r => r.dx === torsoDrawRecords[0].dx && r.dy === torsoDrawRecords[0].dy
        && r.dw === torsoDrawRecords[0].dw && r.dh === torsoDrawRecords[0].dh,
    ),
    headBodyRotSpan: headBodyDrawRecords.length
      ? (Math.max(...headBodyDrawRecords.map(r => r.rot)) - Math.min(...headBodyDrawRecords.map(r => r.rot)))
      : 0,
    hostChildOrder,
    liveFaceAttrOnKnight,
    liveFaceAttrOnScholar,
    backStageAnimCount: backAnims.length,
    pawsRigAnimCount: pawsAnims.length,
    backStageLastTf: backAnims.length ? backAnims[backAnims.length - 1].kf[1]?.transform : null,
    pawsRigLastTf: pawsAnims.length ? pawsAnims[pawsAnims.length - 1].kf[1]?.transform : null,
    diagLeft,
    diagRight,
    diagTypeStart,
    diagTypeMid,
    diagTypeNewline,
    diagAfterTypingHold,
    beforeFocusClick,
    afterFocusClick,
    wide10,
    wide38,
    diagAfterIme,
    diagSendInstant,
    diagSendCheer,
    patNotFalseCombo,
    diagNap,
    diagDeployed,
    diagHidden,
    diagScholar,
    scholarBackKfEnd,
    knightBackKfAfterReturn,
    knightPawsKfAfterReturn,
    stateAfterNapDuringTyping,
    stateAttrAfterNapDuringTyping,
    napAttrAfterNapDuringTyping,
    maxAhogeAbs,
  }));
}
run().catch(e => { console.error(e); process.exit(1); });
"""
        out = _run_node(script, str(WEB_DIR), str(rig_json_path))
        self.assertEqual(out["glAttempts"], 0, "Peeking live face MUST use zero WebGL2 contexts")
        self.assertEqual(out["rigGlCount"], 0)
        self.assertGreater(out["drawImageCalls"], 20)
        self.assertGreater(out["sourceAtopCount"], 4, "L2 eye-white source-atop mask must clip iris")
        self.assertGreater(out["clipCalls"], 4, "Head draw must clip away standing collar via headClipPolyCanon")
        self.assertGreater(out["torsoDrawCount"], 10, "Locked peeking_torso must render every frame")
        self.assertEqual(out["torsoMaxDrift"], 0, "peeking_torso must stay 0.00px / 0deg locked on rim_y=311")
        self.assertTrue(out["torsoAllSameDst"], "peeking_torso dst512 rect must never drift across frames")
        self.assertGreater(out["headBodyRotSpan"], 0.04, "Head above neckPivot must smoothly tilt across gaze sweeps")
        self.assertEqual(
            out["hostChildOrder"],
            ["composer-mascot-back is-compose", "FORM", "composer-mascot-front is-compose", "composer-mascot-popover is-compose"],
        )
        self.assertEqual(out["liveFaceAttrOnKnight"], "1")
        self.assertEqual(out["liveFaceAttrOnScholar"], "0")
        # Exact persistent single-slot WAAPI contract + 0px/0deg outer lock in liveFace mode!
        self.assertEqual(out["backStageAnimCount"], 1)
        self.assertEqual(out["pawsRigAnimCount"], 1)
        self.assertEqual(out["backStageLastTf"], "translate3d(0px, 0px, 0px) rotate(0deg)")
        self.assertEqual(out["pawsRigLastTf"], "translate3d(0px, 0px, 0px) rotate(0deg)")

        # Mouse tracking: left < -0.5, right > +0.5, head tilts smoothly within +/-3.5deg around neckPivot
        self.assertTrue(out["diagLeft"]["hasPeekingTorso"])
        self.assertTrue(out["diagLeft"]["torsoLocked"])
        self.assertLess(out["diagLeft"]["gazeX"], -0.55)
        self.assertGreater(out["diagRight"]["gazeX"], 0.55)
        self.assertLess(out["diagLeft"]["headRotDeg"], -1.0)
        self.assertGreater(out["diagRight"]["headRotDeg"], 1.0)
        self.assertLessEqual(abs(out["diagLeft"]["headRotDeg"]), 3.5)
        self.assertLessEqual(abs(out["diagRight"]["headRotDeg"]), 3.5)

        # Typing caret gaze sweep: starts left, sweeps right as characters grow, sweeps back on newline, lifts after 1.8s
        self.assertTrue(out["diagTypeStart"]["typingCaretActive"])
        self.assertGreaterEqual(out["diagTypeStart"]["gazeY"], 0.65)
        self.assertLess(out["diagTypeStart"]["gazeX"], out["diagTypeMid"]["gazeX"] - 0.35)
        self.assertGreater(out["diagTypeMid"]["blushAlpha"], 0.32)
        self.assertGreater(out["maxAhogeAbs"], 0.12, "Typing keystrokes must excite ahoge spring bounce")
        self.assertLess(out["diagTypeNewline"]["gazeX"], out["diagTypeMid"]["gazeX"] - 0.30)
        self.assertFalse(out["diagAfterTypingHold"]["typingCaretActive"])
        self.assertLess(out["diagAfterTypingHold"]["gazeY"], 0.25)

        # Regressions A-D: non-keystroke click/arrow, wide composer soft-wrap, IME, instant 0ms send cheer, headPat clock
        self.assertFalse(out["afterFocusClick"]["typingCaretActive"], "Focus/click/arrow must not fake active typing")
        self.assertEqual(out["afterFocusClick"]["mouthIndex"], 0, "Focus/click/arrow must not move mouth")
        self.assertLess(abs(out["afterFocusClick"]["ahogeAngle"] - out["beforeFocusClick"]["ahogeAngle"]), 0.15)
        self.assertEqual(out["wide38"]["wrappedRows"], 0, "38 CJK chars in 740px composer must stay on row 0")
        self.assertGreater(out["wide38"]["gazeX"], out["wide10"]["gazeX"] + 0.40)
        self.assertTrue(out["diagAfterIme"]["typingCaretActive"], "IME composition must drive typing gaze")
        self.assertGreaterEqual(out["diagSendInstant"]["smileEyeMix"], 0.90, "Send must render crescent smile immediately (0ms)")
        self.assertEqual(out["diagSendInstant"]["mouthIndex"], 4, "Send must render mouth_4 immediately (0ms)")
        self.assertTrue(out["patNotFalseCombo"], "Head pat after 5s gap must not falsely trigger 3s combo")

        # Send cheer & 90s nap
        self.assertGreater(out["diagSendCheer"]["smileEyeMix"], 0.65)
        self.assertEqual(out["diagSendCheer"]["mouthIndex"], 4)
        self.assertGreater(out["diagNap"]["napSleepMix"], 0.85)
        self.assertGreater(out["diagNap"]["blink"], 0.85)

        # Power guards & non-knight deactivation
        self.assertFalse(out["diagDeployed"]["active"])
        self.assertFalse(out["diagDeployed"]["running"])
        self.assertEqual(out["diagDeployed"]["fps"], 0)
        self.assertFalse(out["diagHidden"]["running"])
        self.assertEqual(out["diagHidden"]["fps"], 0)
        self.assertFalse(out["diagScholar"]["active"])
        # Regressions E & F: scholar->knight 0ms zero-lock snap & setNapMode clears typing clash
        self.assertIsNotNone(out["scholarBackKfEnd"])
        self.assertNotEqual(out["scholarBackKfEnd"], "translate3d(0px, 0px, 0px) rotate(0deg)")
        self.assertEqual(
            out["knightBackKfAfterReturn"],
            ["translate3d(0px, 0px, 0px) rotate(0deg)", "translate3d(0px, 0px, 0px) rotate(0deg)"],
            "Returning to knight must snap outer back-stage keyframes immediately to 0px/0deg (zero 120ms drift)",
        )
        self.assertEqual(
            out["knightPawsKfAfterReturn"],
            ["translate3d(0px, 0px, 0px) rotate(0deg)", "translate3d(0px, 0px, 0px) rotate(0deg)"],
            "Returning to knight must snap outer paws-rig keyframes immediately to 0px/0deg",
        )
        self.assertNotEqual(out["stateAfterNapDuringTyping"], "typing")
        self.assertNotEqual(out["stateAttrAfterNapDuringTyping"], "typing")
        self.assertEqual(out["napAttrAfterNapDuringTyping"], "1")

        # 4. /saber-showcase mini composer dock: 01 idle / 02 typing auto-scroll / 03 nap live 5-layer Canvas 2D
        sc_script = r"""
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const webDir = process.argv[1];
const rigSpec = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
let fakeNow = 20000;
let timerSeq = 0;
const timers = new Map();
function fakeSetTimeout(fn, ms = 0) {
  const id = ++timerSeq;
  timers.set(id, { fn, at: fakeNow + Math.max(0, Number(ms) || 0) });
  return id;
}
function fakeClearTimeout(id) { timers.delete(id); }
function advanceTimers(deltaMs) {
  const target = fakeNow + deltaMs;
  while (true) {
    let pickId = null;
    let pickAt = Infinity;
    for (const [id, t] of timers.entries()) {
      if (t.at <= target && t.at < pickAt) { pickAt = t.at; pickId = id; }
    }
    if (pickId === null) break;
    const item = timers.get(pickId);
    timers.delete(pickId);
    fakeNow = item.at;
    item.fn();
  }
  fakeNow = target;
}

let miniGlAttempts = 0;
function make2dCtx() {
  return {
    globalCompositeOperation: 'source-over', globalAlpha: 1, fillStyle: '#000', strokeStyle: '#000',
    lineWidth: 1, lineCap: 'butt', lineJoin: 'miter',
    save() {}, restore() {}, setTransform() {}, clearRect() {}, scale() {},
    translate() {}, rotate() {}, beginPath() {}, arc() {}, ellipse() {}, clip() {},
    moveTo() {}, lineTo() {}, quadraticCurveTo() {}, closePath() {}, fill() {}, stroke() {},
    fillRect() {}, drawImage() {}, setLineDash() {},
    createLinearGradient() { return { addColorStop() {} }; },
    createRadialGradient() { return { addColorStop() {} }; },
    createImageData(w, h) { return { width: w, height: h, data: new Uint8ClampedArray(w * h * 4) }; },
    putImageData() {},
  };
}
const idMap = new Map();
function makeNode(tag, id = '') {
  const node = {
    tagName: String(tag || 'DIV').toUpperCase(), id, className: '', textContent: '', value: '0',
    hidden: false, width: 224, height: 168, clientWidth: 112, clientHeight: 84,
    children: [], dataset: {}, attributes: {}, isConnected: true, parentElement: null,
    classList: { toggle() {}, add() {}, remove() {}, contains: () => false },
    setAttribute(k, v) { this.attributes[k] = String(v); },
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attributes, k) ? this.attributes[k] : null; },
    addEventListener() {}, removeEventListener() {}, closest: () => null,
    getBoundingClientRect: () => ({ left: 200, top: 300, width: 112, height: 84 }),
    animate: () => ({ cancel() {} }),
    getContext(kind) {
      if (kind === 'webgl2') {
        if (this.id === 'sc-mini-live-face') miniGlAttempts++;
        return null;
      }
      return make2dCtx();
    },
  };
  if (id) idMap.set(id, node);
  return node;
}
for (const cid of [
  'showcase-webgl-canvas', 'showcase-2d-canvas', 'sc-stage-deck', 'sc-stage-viewport',
  'sc-live-zoom-layer', 'sc-mini-composer-dock', 'sc-mini-head-img', 'sc-mini-live-face',
  'sc-mini-paws-img', 'sc-mini-composer-text', 'sc-mini-composer-pill', 'sc-wf-status-pill',
  'btn-wf-exit', 'btn-wf-autoloop', 'sc-interaction-toast', 'sc-freeze-banner', 'sc-ref-img',
  'sc-live-label', 'sc-live-state-pill', 'sc-tier-badge', 'sc-form-sub', 'sc-tier-note',
  'hud-fps', 'hud-gl', 'hud-backend', 'hud-tier', 'hud-rm',
]) {
  makeNode(cid.includes('canvas') || cid === 'sc-mini-live-face' ? 'canvas' : 'div', cid);
}
class FakeImage {
  constructor() { this._src = ''; this.naturalWidth = 0; this.naturalHeight = 0; }
  set src(val) { this._src = val; this.naturalWidth = 1024; this.naturalHeight = 1024; if (this.onload) this.onload(); }
  get src() { return this._src; }
}
const doc = {
  readyState: 'complete', hidden: false, body: makeNode('body'), documentElement: makeNode('html'),
  createElement: tag => makeNode(tag),
  getElementById: id => idMap.get(id) || null,
  querySelectorAll: () => [],
  addEventListener() {}, removeEventListener() {},
};
let scRafSeq = 0;
const scRafQueue = new Map();
function stepScRaf(frames = 20, stepMs = 16) {
  for (let i = 0; i < frames; i++) {
    fakeNow += stepMs;
    const entries = [...scRafQueue.entries()];
    scRafQueue.clear();
    for (const [, fn] of entries) fn(fakeNow);
  }
}
const scCtx = {
  window: null, document: doc, URL, Image: FakeImage, Float32Array, Uint16Array, Uint8ClampedArray,
  devicePixelRatio: 2,
  fetch: async url => ({ ok: true, json: async () => (String(url).includes('saber-knight-rig.json') ? rigSpec : { character_assets: [], mascot_assets: [] }) }),
  localStorage: { getItem: () => null, setItem() {} },
  matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }),
  performance: { now: () => fakeNow },
  requestAnimationFrame: fn => { const id = ++scRafSeq; scRafQueue.set(id, fn); return id; },
  cancelAnimationFrame: id => { scRafQueue.delete(id); },
  setTimeout: fakeSetTimeout, clearTimeout: fakeClearTimeout,
  setInterval: () => 1, clearInterval() {},
  addEventListener() {}, removeEventListener() {},
  console, Object, Array, String, Number, Boolean, Math, Set, Map, Promise, RegExp, Date,
};
scCtx.window = scCtx; scCtx.globalThis = scCtx;
scCtx.location = { href: 'http://127.0.0.1:8765/saber-showcase' };
vm.createContext(scCtx);
vm.runInContext(fs.readFileSync(path.join(webDir, 'starlight-rig.js'), 'utf8'), scCtx);
vm.runInContext(fs.readFileSync(path.join(webDir, 'saber-showcase.js'), 'utf8'), scCtx);

async function runSc() {
  await scCtx.AvalonStarlightRig.loadResources();
  scCtx.__SABER_SHOWCASE__.triggerWorkflow('typing');
  stepScRaf(14);
  const dockLiveAttr = idMap.get('sc-mini-composer-dock').dataset.liveFace;
  const text1 = idMap.get('sc-mini-composer-text').textContent;
  const diag1 = scCtx.__SABER_SHOWCASE__.getMiniPeekingDiagnostics();
  advanceTimers(1400);
  stepScRaf(24);
  const text2 = idMap.get('sc-mini-composer-text').textContent;
  const diag2 = scCtx.__SABER_SHOWCASE__.getMiniPeekingDiagnostics();

  scCtx.__SABER_SHOWCASE__.triggerWorkflow('leap', { instant: true });
  const diagAfterDeploy = scCtx.__SABER_SHOWCASE__.getMiniPeekingDiagnostics();

  console.log(JSON.stringify({
    miniGlAttempts,
    dockLiveAttr,
    text1,
    text2,
    gazeX1: diag1.gazeX,
    gazeX2: diag2.gazeX,
    targetGx1: diag1.targetGazeX,
    targetGx2: diag2.targetGazeX,
    targetGy2: diag2.targetGazeY,
    activeAfterDeploy: diagAfterDeploy.active,
  }));
}
runSc().catch(e => { console.error(e); process.exit(1); });
"""
        sc_out = _run_node(sc_script, str(WEB_DIR), str(rig_json_path))
        self.assertEqual(sc_out["miniGlAttempts"], 0, "Showcase mini live face MUST use zero WebGL2")
        self.assertEqual(sc_out["dockLiveAttr"], "1")
        self.assertGreater(len(sc_out["text2"]), len(sc_out["text1"]), "Showcase 02 typing must auto-type progressively")
        self.assertGreater(sc_out["targetGx2"], sc_out["targetGx1"] + 0.30, "Mini live face target gaze must track typed text left->right")
        self.assertGreater(sc_out["gazeX2"], sc_out["gazeX1"] + 0.25, "Mini live face spring gaze must track typed text left->right")
        self.assertGreaterEqual(sc_out["targetGy2"], 0.70)
        self.assertFalse(sc_out["activeAfterDeploy"], "Mini live face must stop when deployed to corridor")


if __name__ == "__main__":
    unittest.main()
