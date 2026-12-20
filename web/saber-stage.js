'use strict';

/* Avalon Starlight Sanctuary (阿瓦隆星海理想乡) v2.3 Interactive World & Multi-Form Stage
 * Powers:
 *   Layer 0: SanctuaryOpticalCompositor — Single-pass WebGL2 GLSL ES 3.00
 *            2.5D Stereoscopic Depth + Optical Cinema shader (<=960x540):
 *            3 asymmetric 24mm key-art scenes (knight / orbital / poet) crossfaded via
 *            4 sampler slots (uTexA/uDepthA -> uTexB/uDepthB), 4-step Depth-Map 2.5D
 *            relief parallax with 1.045 safe overscan + autonomous breath + graceful
 *            analytic depth fallback, HDR dual-tone film halation, depth-gated foreground
 *            RGB chromatic dispersion (pow(depth, 1.5)), animated rainbow specular
 *            caustics, scene-calibrated breathing volumetric light shafts, event pulse
 *            boost, Pure FOSS procedural fallback (zero 404 / zero broken images),
 *            and adaptive FPS governor (>28ms rolling 12-frame avg -> native fallback).
 *   Layer 1: SanctuarySkyCanvas — Unified transparent full-viewport Canvas 2D painting
 *            twinkling stars, counter-rotating astrolabe arcs, form-reactive crystal
 *            shards / iridescent petals, event shockwave ripples, and behind-glass
 *            prismatic cursor spotlight clipped to cached [data-glass-spot="1"] rects.
 *   Stage:   Login Sanctuary hero + frameless floating Workspace Saber Stage (default
 *            sanctuary mode) + live Agent Orbit Constellation + focus companion orb.
 *
 * Strict CSP compliant: WebGL2 + Canvas 2D + DOM APIs only. Zero inline styles,
 * zero raw HTML injection, zero external URLs.
 */
(() => {
  const STORAGE_MODE_KEY = 'avalon.sanctuary.mode.v5';
  const STORAGE_FORM_KEY = 'avalon.sanctuary.form';
  const STORAGE_SCENE_KEY = 'avalon.sanctuary.scene';
  const STORAGE_TAB_KEY = 'avalon.sanctuary.tab';

  function getStarRingApi() {
    return window.AvalonStarRing || null;
  }

  function getCommanderApi() {
    return window.AvalonSanctuaryCommander || null;
  }

  const SCENE_KEYS = Object.freeze(['knight', 'orbital', 'poet']);
  const SCENE_META = Object.freeze({
    knight: {
      id: 0,
      label: '逆光碎晶',
      backdropUrl: '/brand/sanctuary-backdrop-knight.webp',
      depthUrl: '/brand/sanctuary-depth-knight.webp',
      pulseTone: 'cyan',
    },
    orbital: {
      id: 1,
      label: '镜面星台',
      backdropUrl: '/brand/sanctuary-backdrop-orbital.webp',
      depthUrl: '/brand/sanctuary-depth-orbital.webp',
      pulseTone: 'gold',
    },
    poet: {
      id: 2,
      label: '月蚀水晶',
      backdropUrl: '/brand/sanctuary-backdrop-poet.webp',
      depthUrl: '/brand/sanctuary-depth-poet.webp',
      pulseTone: 'violet',
    },
  });
  const FORM_TO_SCENE = Object.freeze({
    knight: 'knight',
    explorer: 'knight',
    traveler: 'orbital',
    poet: 'poet',
    scholar: 'poet',
  });

  const reducedMotion = typeof window.matchMedia === 'function'
    ? window.matchMedia('(prefers-reduced-motion: reduce)')
    : {matches: false};

  /* ==========================================================================
   * 0. Shared Lightweight Spring Motion Bus (window.AvalonMotion, <300ms budget)
   *    Strict-CSP: closed-form damped harmonic spring + WAAPI fill:'none' only.
   * ========================================================================== */
  const SUPPORTS_LINEAR_EASING = typeof CSS !== 'undefined'
    && typeof CSS.supports === 'function'
    && CSS.supports('animation-timing-function', 'linear(0, 0.5, 1)');
  const MOTION_FALLBACK_EASING = 'cubic-bezier(0.22, 1, 0.36, 1)';

  function solveClosedSpring(cfg, x0 = 1, v0 = 0, t = 0) {
    const response = Math.max(0.05, Number(cfg?.response || 0.24));
    const zeta = Math.max(0.15, Number(cfg?.dampingFraction || 0.78));
    const omega = (2 * Math.PI) / response;
    if (t <= 0) return {x: x0, v: v0};
    if (zeta < 0.9999) {
      const wd = omega * Math.sqrt(1 - zeta * zeta);
      const decay = Math.exp(-zeta * omega * t);
      const a = x0;
      const b = (v0 + zeta * omega * x0) / wd;
      const cosT = Math.cos(wd * t);
      const sinT = Math.sin(wd * t);
      return {
        x: decay * (a * cosT + b * sinT),
        v: decay * ((b * wd - a * zeta * omega) * cosT - (a * wd + b * zeta * omega) * sinT),
      };
    }
    if (Math.abs(zeta - 1) <= 0.0001) {
      const decay = Math.exp(-omega * t);
      const c2 = v0 + omega * x0;
      return {
        x: decay * (x0 + c2 * t),
        v: decay * (v0 - omega * c2 * t),
      };
    }
    const sq = Math.sqrt(zeta * zeta - 1);
    const r1 = -omega * (zeta - sq);
    const r2 = -omega * (zeta + sq);
    const c1 = (v0 - r2 * x0) / (r1 - r2);
    const c2 = x0 - c1;
    const e1 = Math.exp(r1 * t);
    const e2 = Math.exp(r2 * t);
    return {x: c1 * e1 + c2 * e2, v: c1 * r1 * e1 + c2 * r2 * e2};
  }

  function sampleClosedSpringLinear(cfg, durationMs = 220, samples = 48) {
    if (!SUPPORTS_LINEAR_EASING) return MOTION_FALLBACK_EASING;
    const durSec = Math.max(0.08, Number(durationMs || 220) / 1000);
    const count = Math.max(8, Math.min(64, Math.round(samples || 48)));
    const pts = [];
    for (let i = 0; i <= count; i++) {
      if (i === 0) pts.push('0');
      else if (i === count) pts.push('1');
      else {
        const t = (i / count) * durSec;
        pts.push((1 - solveClosedSpring(cfg, 1, 0, t).x).toFixed(4));
      }
    }
    return `linear(${pts.join(', ')})`;
  }

  const MOTION_PRESETS = Object.freeze({
    tap: Object.freeze({cfg: Object.freeze({response: 0.20, dampingFraction: 0.72}), duration: 160}),
    badge: Object.freeze({cfg: Object.freeze({response: 0.22, dampingFraction: 0.78}), duration: 180}),
    popover: Object.freeze({cfg: Object.freeze({response: 0.24, dampingFraction: 0.80}), duration: 220}),
    pulse: Object.freeze({cfg: Object.freeze({response: 0.26, dampingFraction: 0.74}), duration: 240}),
    morph: Object.freeze({cfg: Object.freeze({response: 0.38, dampingFraction: 0.80}), duration: 380}),
  });

  const MOTION_EASINGS = Object.freeze(
    Object.fromEntries(
      Object.entries(MOTION_PRESETS).map(([k, v]) => [k, sampleClosedSpringLinear(v.cfg, v.duration, 48)]),
    ),
  );

  function getMotionPreset(name = 'popover') {
    const key = MOTION_PRESETS[name] ? name : 'popover';
    return {
      name: key,
      cfg: MOTION_PRESETS[key].cfg,
      duration: MOTION_PRESETS[key].duration,
      easing: MOTION_EASINGS[key] || MOTION_FALLBACK_EASING,
    };
  }

  function runSpringAnimate(target, keyframes, presetOrOpts = 'popover') {
    if (!target || reducedMotion.matches || typeof target.animate !== 'function') return null;
    const isStr = typeof presetOrOpts === 'string';
    const preset = getMotionPreset(isStr ? presetOrOpts : (presetOrOpts?.preset || 'popover'));
    const opts = isStr ? {} : (presetOrOpts || {});
    return target.animate(keyframes, {
      duration: Number(opts.duration || preset.duration),
      easing: opts.easing || preset.easing,
      delay: Number(opts.delay || 0),
      fill: opts.fill || 'none',
    });
  }

  function onReducedMotionChange(cb) {
    if (typeof cb !== 'function' || typeof reducedMotion.addEventListener !== 'function') {
      return () => {};
    }
    const handler = () => cb(Boolean(reducedMotion.matches));
    reducedMotion.addEventListener('change', handler);
    return () => {
      if (typeof reducedMotion.removeEventListener === 'function') {
        reducedMotion.removeEventListener('change', handler);
      }
    };
  }

  if (!window.AvalonMotion) {
    window.AvalonMotion = Object.freeze({
      solveSpring: solveClosedSpring,
      sampleSpringLinear: sampleClosedSpringLinear,
      PRESETS: MOTION_PRESETS,
      EASINGS: MOTION_EASINGS,
      getPreset: getMotionPreset,
      animate: runSpringAnimate,
      isReducedMotion: () => Boolean(reducedMotion.matches),
      onReducedMotionChange,
    });
  }

  function extractNodeRttMs(nd) {
    const api = getStarRingApi();
    if (typeof api?.extractNodeRttMs === 'function') return api.extractNodeRttMs(nd);
    return {rttMs: null, inferred: true};
  }

  function resolveRttStyle(rttMs, online = true, isLight = false) {
    const api = getStarRingApi();
    if (typeof api?.resolveRttStyle === 'function') return api.resolveRttStyle(rttMs, online, isLight);
    return {tier: online ? 'healthy' : 'offline', label: online ? '在线' : '离线', color: online ? '#6fd99b' : '#f28b82', rgb: online ? '111, 217, 155' : '242, 139, 130', dashed: !online, pulseSpeed: online ? 0.42 : 0};
  }

  function mergeFederatedOrbitAgents(localMembers, nodes, localNodeId) {
    const api = getStarRingApi();
    if (typeof api?.mergeFederatedOrbitAgents === 'function') {
      return api.mergeFederatedOrbitAgents(localMembers, nodes, localNodeId);
    }
    return (Array.isArray(localMembers) ? localMembers : []).filter(m => m && m.role === 'agent');
  }

  function formatAgentPresence(agent) {
    const api = getStarRingApi();
    if (typeof api?.formatAgentPresence === 'function') return api.formatAgentPresence(agent);
    return agent?.recent ? '在线' : '待机';
  }

  const FORM_THEMES = Object.freeze({
    knight: {
      scene: 'knight',
      particles: 'shards',
      starTint: '#f6e1b2',
      arcPrimary: 'rgba(243, 223, 176, 0.20)',
      arcSecondary: 'rgba(88, 213, 232, 0.18)',
      spotInner: 'rgba(122, 186, 255, 0.19)',
      spotMid: 'rgba(243, 223, 176, 0.11)',
      pulseRgb: [0.95, 0.84, 0.58],
    },
    traveler: {
      scene: 'orbital',
      particles: 'shards',
      starTint: '#b9d8ff',
      arcPrimary: 'rgba(122, 180, 255, 0.22)',
      arcSecondary: 'rgba(243, 223, 176, 0.17)',
      spotInner: 'rgba(110, 176, 255, 0.19)',
      spotMid: 'rgba(155, 224, 255, 0.10)',
      pulseRgb: [0.48, 0.72, 1.0],
    },
    explorer: {
      scene: 'knight',
      particles: 'shards',
      starTint: '#9cf1ff',
      arcPrimary: 'rgba(88, 213, 232, 0.24)',
      arcSecondary: 'rgba(130, 172, 255, 0.19)',
      spotInner: 'rgba(88, 213, 232, 0.21)',
      spotMid: 'rgba(148, 176, 255, 0.11)',
      pulseRgb: [0.35, 0.85, 0.92],
    },
    poet: {
      scene: 'poet',
      particles: 'petals',
      starTint: '#e3c8ff',
      arcPrimary: 'rgba(198, 164, 255, 0.22)',
      arcSecondary: 'rgba(255, 168, 214, 0.18)',
      spotInner: 'rgba(198, 164, 255, 0.20)',
      spotMid: 'rgba(255, 174, 218, 0.11)',
      pulseRgb: [0.80, 0.65, 1.0],
    },
    scholar: {
      scene: 'poet',
      particles: 'petals',
      starTint: '#ffd99e',
      arcPrimary: 'rgba(240, 184, 110, 0.22)',
      arcSecondary: 'rgba(178, 140, 255, 0.19)',
      spotInner: 'rgba(240, 184, 110, 0.18)',
      spotMid: 'rgba(178, 140, 255, 0.11)',
      pulseRgb: [0.94, 0.73, 0.45],
    },
  });

  const PULSE_COLORS = Object.freeze({
    gold: {css: 'rgba(245, 220, 160, 0.72)', rgb: [0.96, 0.86, 0.62]},
    cyan: {css: 'rgba(88, 213, 232, 0.74)', rgb: [0.35, 0.84, 0.92]},
    ok: {css: 'rgba(84, 232, 168, 0.72)', rgb: [0.33, 0.90, 0.66]},
    warn: {css: 'rgba(248, 192, 92, 0.74)', rgb: [0.97, 0.75, 0.36]},
    crit: {css: 'rgba(255, 122, 146, 0.74)', rgb: [1.0, 0.48, 0.58]},
    violet: {css: 'rgba(198, 164, 255, 0.74)', rgb: [0.78, 0.64, 1.0]},
    info: {css: 'rgba(122, 172, 255, 0.74)', rgb: [0.48, 0.68, 1.0]},
  });

  const SVG_NS = 'http://www.w3.org/2000/svg';

  function el(tag, text = '', cls = '') {
    const node = document.createElement(tag);
    if (text !== undefined && text !== null && text !== '') node.textContent = text;
    if (cls) node.className = cls;
    return node;
  }

  function svgIcon(symbolId, cls = 'glyph saber-cmd-glyph') {
    const svg = document.createElementNS(SVG_NS, 'svg');
    svg.setAttribute('class', cls);
    svg.setAttribute('aria-hidden', 'true');
    svg.setAttribute('focusable', 'false');
    const use = document.createElementNS(SVG_NS, 'use');
    const ref = String(symbolId || '');
    use.setAttribute('href', ref.includes('#') ? ref : `/vendor/tabler-sprite.svg#${ref}`);
    svg.append(use);
    return svg;
  }

  function storageGet(key) {
    try { return window.localStorage.getItem(key); } catch { return null; }
  }

  function storageSet(key, val) {
    try { window.localStorage.setItem(key, val); } catch { /* ignore */ }
  }

  function clamp(v, lo, hi) {
    return Math.max(lo, Math.min(hi, v));
  }

  function isStandaloneIsland() {
    if (document.documentElement.dataset.islandStandalone === '1') return true;
    try {
      return new URL(window.location.href).searchParams.get('island') === '1';
    } catch {
      return false;
    }
  }

  function isStandalonePet() {
    if (document.documentElement.dataset.petStandalone === '1') return true;
    try {
      return new URL(window.location.href).searchParams.get('pet') === '1';
    } catch {
      return false;
    }
  }

  function isStandaloneOverlay() {
    return isStandaloneIsland() || isStandalonePet();
  }

  function createVectorFormBadge(formKey, cls, alt = '') {
    const resolvedKey = window.AvalonAssetManifest?.inferFormKey?.(formKey, formKey || 'knight') || formKey || 'knight';
    const badge = el('span', '', `${cls || ''} saber-form-fallback is-vector-fallback`.trim());
    badge.dataset.form = resolvedKey;
    badge.dataset.fallback = 'true';
    if (alt) {
      badge.setAttribute('role', 'img');
      badge.setAttribute('aria-label', alt);
    } else {
      badge.setAttribute('aria-hidden', 'true');
    }
    const sym = window.AvalonAssetManifest?.getFormSymbolId?.(resolvedKey)
      || (resolvedKey === 'companion' ? 'icon-star-pet' : `icon-preset-${resolvedKey}`);
    badge.append(svgIcon(sym, 'glyph saber-form-fallback-glyph'));
    return badge;
  }

  function resolveAssetUrl(rawUrl) {
    if (!rawUrl || typeof rawUrl !== 'string') return '';
    if (typeof window.AvalonAssetUrl === 'function') return window.AvalonAssetUrl(rawUrl);
    if (typeof window.AvalonAssetManifest?.versionedUrl === 'function') {
      return window.AvalonAssetManifest.versionedUrl(rawUrl);
    }
    return rawUrl;
  }

  function isFossModeActive() {
    if (document.documentElement?.dataset?.fossMode === '1') return true;
    const raw = window.AvalonAssetManifest?.getManifest?.();
    if (raw && (raw.foss_mode === true || raw.brand_mode === 'foss')) return true;
    return false;
  }

  function isOptionalBrandUrlAvailable(rawUrl) {
    if (!rawUrl || isFossModeActive()) return false;
    const manifest = window.AvalonAssetManifest;
    if (!manifest) return true;
    if (manifest.isBlocked?.(rawUrl)) return false;
    const avail = manifest.isAvailable?.(rawUrl);
    if (avail === false) return false;
    if (manifest.isLoaded?.() && avail !== true) return false;
    return true;
  }

  function createFallbackImg(src, alt, cls, width, height, formKeyHint = '') {
    const formKey = formKeyHint || window.AvalonAssetManifest?.inferFormKey?.(src, 'knight') || 'knight';
    const fallbackNode = createVectorFormBadge(formKey, cls, alt);
    const manifest = window.AvalonAssetManifest;

    const buildImg = () => {
      const img = document.createElement('img');
      img.decoding = 'async';
      img.loading = 'eager';
      img.alt = alt || '';
      img.dataset.form = formKey;
      if (cls) img.className = cls;
      if (width) img.width = width;
      if (height) img.height = height;
      return img;
    };

    if (!src || isFossModeActive() || manifest?.isAvailable?.(src) === false) {
      return fallbackNode;
    }
    if (manifest?.isLoaded?.() && manifest?.isAvailable?.(src) !== true) {
      return fallbackNode;
    }
    if (manifest?.isAvailable?.(src) === true) {
      const img = buildImg();
      img.addEventListener('error', () => {
        const nextFallback = createVectorFormBadge(formKey, cls, alt);
        if (img.id) nextFallback.id = img.id;
        if (img.parentNode) img.replaceWith(nextFallback);
      }, {once: true});
      img.src = resolveAssetUrl(src);
      return img;
    }

    // Manifest in-flight: show crisp differentiated vector badge immediately, upgrade to WebP if available (zero 404)
    const check = manifest?.canLoad ? manifest.canLoad(src) : Promise.resolve(true);
    check.then(ok => {
      if (!ok || !fallbackNode.parentNode) return;
      const img = buildImg();
      if (fallbackNode.id) img.id = fallbackNode.id;
      img.addEventListener('load', () => {
        if (fallbackNode.parentNode) fallbackNode.replaceWith(img);
      }, {once: true});
      img.addEventListener('error', () => {
        if (img.parentNode) {
          const nextFallback = createVectorFormBadge(formKey, cls, alt);
          if (img.id) nextFallback.id = img.id;
          img.replaceWith(nextFallback);
        }
      }, {once: true});
      img.src = resolveAssetUrl(src);
    });
    return fallbackNode;
  }

  const customFormDefs = new Map();

  function syncCustomFormsFromSnapshot(snapshot = {}) {
    const prevKey = [...customFormDefs.keys()].join('|');
    customFormDefs.clear();
    const register = item => {
      if (!item || typeof item !== 'object') return;
      const fid = String(item.form_id || (item.is_custom ? item.id : '') || '').trim();
      if (!fid || window.AvalonAvatarPipeline?.FORM_MAP?.[fid]) return;
      const presetRaw = String(item.visual_preset || 'knight').trim();
      const preset = window.AvalonAvatarPipeline?.FORM_MAP?.[presetRaw] ? presetRaw : 'knight';
      const meta = {
        form_id: fid,
        display_name: item.display_name || item.name || fid,
        role_title: item.role_title || '自定义成员',
        visual_preset: preset,
        accent_tone: item.accent_tone || '',
      };
      const resolved = window.AvalonAvatarPipeline?.resolveFormDef?.(fid, meta);
      if (resolved) customFormDefs.set(fid, resolved);
    };
    for (const m of (snapshot?.me?.members || [])) {
      if (m.is_custom || (m.form_id && !window.AvalonAvatarPipeline?.FORM_MAP?.[m.form_id])) register(m);
    }
    for (const n of getCommanderNodes()) {
      if (n.form_id && !window.AvalonAvatarPipeline?.FORM_MAP?.[n.form_id]) register(n);
    }
    const nextKey = [...customFormDefs.keys()].join('|');
    if (prevKey !== nextKey) {
      refreshFormSwitchers();
      if (customFormDefs.has(currentFormId)) {
        applyFormSelection(currentFormId, false, true);
      }
    }
  }

  function getForms() {
    const base = window.AvalonAvatarPipeline?.FORMS || [];
    return [...base, ...customFormDefs.values()];
  }

  function getFormDef(id, meta = null) {
    const resolved = window.AvalonAvatarPipeline?.resolveFormDef?.(id, meta || customFormDefs.get(id));
    if (resolved) return resolved;
    return getForms()[0] || {
      id: 'knight',
      visualPreset: 'knight',
      name: '圣光骑士',
      en: 'Celestial Knight',
      motto: '守护相伴 · 连接未来',
      asset: '/brand/saber-knight-hero.webp',
      avatar: '/brand/saber-knight-avatar.webp',
      greeting: '星环已展开，所有协作成员与通道都在视野之内。',
    };
  }

  function getFormTheme(id) {
    if (FORM_THEMES[id]) return FORM_THEMES[id];
    const def = getFormDef(id);
    const presetKey = def?.visualPreset && FORM_THEMES[def.visualPreset] ? def.visualPreset : 'knight';
    return FORM_THEMES[presetKey] || FORM_THEMES.knight;
  }

  function traceRoundRect(ctx, x, y, w, h, r) {
    const rad = clamp(r, 0, Math.min(w, h) * 0.5);
    ctx.beginPath();
    ctx.moveTo(x + rad, y);
    ctx.lineTo(x + w - rad, y);
    ctx.quadraticCurveTo(x + w, y, x + w, y + rad);
    ctx.lineTo(x + w, y + h - rad);
    ctx.quadraticCurveTo(x + w, y + h, x + w - rad, y + h);
    ctx.lineTo(x + rad, y + h);
    ctx.quadraticCurveTo(x, y + h, x, y + h - rad);
    ctx.lineTo(x, y + rad);
    ctx.quadraticCurveTo(x, y, x + rad, y);
    ctx.closePath();
  }

  /* ==========================================================================
   * Layer 0: SanctuaryOpticalCompositor — Single-Pass WebGL2 2.5D Depth & Optics
   * ========================================================================== */
  const VERT_SRC = `#version 300 es
  precision highp float;
  const vec2 POS[3] = vec2[3](vec2(-1.0, -1.0), vec2(3.0, -1.0), vec2(-1.0, 3.0));
  out vec2 vUv;
  void main() {
    vec2 p = POS[gl_VertexID];
    vUv = vec2(p.x * 0.5 + 0.5, 0.5 - p.y * 0.5);
    gl_Position = vec4(p, 0.0, 1.0);
  }`;

  const FRAG_SRC = `#version 300 es
  precision highp float;
  in vec2 vUv;
  out vec4 outColor;

  uniform sampler2D uTexA;
  uniform sampler2D uDepthA;
  uniform sampler2D uTexB;
  uniform sampler2D uDepthB;
  uniform float uBlend;
  uniform float uHasDepthA;
  uniform float uHasDepthB;
  uniform float uSceneIdA;
  uniform float uSceneIdB;
  uniform float uTime;
  uniform vec2 uPointer;
  uniform float uPulse;
  uniform vec3 uPulseColor;
  uniform vec2 uCanvasRes;
  uniform vec2 uTexRes;

  vec2 coverUv(vec2 uv, vec2 cRes, vec2 tRes) {
    float cAsp = cRes.x / max(1.0, cRes.y);
    float tAsp = tRes.x / max(1.0, tRes.y);
    vec2 scale = vec2(1.0);
    if (cAsp > tAsp) {
      scale.y = tAsp / cAsp;
    } else {
      scale.x = cAsp / tAsp;
    }
    return (uv - 0.5) * scale + 0.5;
  }

  float analyticDepth(vec2 uv) {
    float edgeMask = smoothstep(0.18, 0.86, abs(uv.x - 0.5) * 2.0);
    float lowerMask = smoothstep(0.54, 0.96, uv.y);
    return clamp(max(edgeMask * 0.84, lowerMask * 0.68), 0.08, 0.92);
  }

  float sampleDepthField(vec2 uv) {
    vec2 c = clamp(uv, vec2(0.003), vec2(0.997));
    float dA = uHasDepthA > 0.5 ? texture(uDepthA, c).r : analyticDepth(c);
    if (uBlend <= 0.001) return dA;
    float dB = uHasDepthB > 0.5 ? texture(uDepthB, c).r : analyticDepth(c);
    return mix(dA, dB, uBlend);
  }

  vec3 sampleColor(vec2 uv) {
    vec2 c = clamp(uv, vec2(0.003), vec2(0.997));
    vec3 colA = texture(uTexA, c).rgb;
    if (uBlend <= 0.001) return colA;
    vec3 colB = texture(uTexB, c).rgb;
    return mix(colA, colB, uBlend);
  }

  vec3 spectralPalette(float phase) {
    return 0.5 + 0.5 * cos(6.2831853 * (phase + vec3(0.0, 0.33, 0.67)));
  }

  vec3 sceneOptics(float sid, vec2 uv, float depth, float luma, float texAspect) {
    if (sid < 0.5) {
      // Scene A (knight): backlit orbital spire sunburst + anamorphic cyan streak + shard caustics
      vec2 origin = vec2(0.59, 0.47);
      vec2 rel = (uv - origin) * vec2(texAspect, 1.0);
      float ang = atan(rel.y, rel.x);
      float dist = length(rel);
      float breath = 0.84 + 0.16 * sin(uTime * 0.62);
      float fan = pow(0.5 + 0.5 * sin(ang * 7.0 + uTime * 0.24), 2.2) * 0.65
                + pow(0.5 + 0.5 * cos(ang * 11.0 - uTime * 0.19), 2.5) * 0.35;
      float rays = exp(-dist * 1.95) * (0.34 + 0.66 * fan) * breath;
      float streak = exp(-abs(uv.y - origin.y) * 28.0) * exp(-abs(uv.x - origin.x) * 2.3)
                   * (0.78 + 0.22 * sin(uTime * 0.85));
      vec3 caust = vec3(0.0);
      float caustGate = smoothstep(0.54, 0.94, depth) * smoothstep(0.32, 0.88, luma);
      if (caustGate > 0.002) {
        float caustWave = pow(0.5 + 0.5 * sin(uv.x * 22.0 - uv.y * 16.0 + uTime * 0.92 + depth * 5.0), 3.0);
        vec3 caustRgb = spectralPalette(uv.x * 1.55 + uv.y * 0.75 + uTime * 0.12);
        caust = caustRgb * caustWave * caustGate * 0.13;
      }
      vec3 shaftCol = vec3(1.0, 0.88, 0.68) * rays * (0.11 + uPulse * 0.06)
                    + vec3(0.28, 0.88, 1.0) * streak * (0.095 + uPulse * 0.055);
      return shaftCol + caust;
    }

    if (sid < 1.5) {
      // Scene B (orbital): horizon planetary sunrise + wet-obsidian deck rainbow caustics
      vec2 origin = vec2(0.38, 0.46);
      vec2 rel = (uv - origin) * vec2(texAspect, 1.0);
      float ang = atan(rel.y, rel.x);
      float dist = length(rel);
      float breath = 0.86 + 0.14 * sin(uTime * 0.52);
      float rays = pow(0.5 + 0.5 * sin(ang * 8.0 - uTime * 0.18), 2.4) * exp(-dist * 2.25) * breath;
      float horiz = exp(-abs(uv.y - origin.y) * 34.0) * exp(-abs(uv.x - origin.x) * 2.0) * breath;
      vec3 sunShafts = vec3(1.0, 0.85, 0.58) * (rays * 0.09 + horiz * 0.08) * (1.0 + uPulse * 0.45);

      // Animated refracted rainbow caustics across the wet curved obsidian deck
      vec3 deckCaust = vec3(0.0);
      float deckMask = smoothstep(0.42, 0.56, uv.x) * smoothstep(0.49, 0.62, uv.y) * smoothstep(0.42, 0.74, depth);
      if (deckMask > 0.002) {
        float c1 = sin((uv.x * 18.0 - uv.y * 12.0) + uTime * 0.76 + uPointer.x * 1.4);
        float c2 = cos((uv.x * 11.0 + uv.y * 19.0) - uTime * 0.58 - uPointer.y * 1.1);
        float cPow = pow(clamp(0.5 + 0.5 * (c1 * c2), 0.0, 1.0), 2.6);
        vec3 rainCol = spectralPalette(uv.x * 2.35 - uv.y * 1.30 + uTime * 0.10 + dot(uPointer, vec2(0.18, -0.10)));
        deckCaust = rainCol * cPow * deckMask * (0.052 + 0.18 * smoothstep(0.18, 0.72, luma)) * (1.0 + uPulse * 0.40);
      }
      return sunShafts + deckCaust;
    }

    // Scene C (poet): upper-left solar eclipse diamond-ring rays + crystal veranda & petal caustics
    vec2 origin = vec2(0.268, 0.196);
    vec2 diamondOrigin = vec2(0.292, 0.192);
    vec2 rel = (uv - origin) * vec2(texAspect, 1.0);
    float ang = atan(rel.y, rel.x);
    float dist = length(rel);
    float breath = 0.85 + 0.15 * sin(uTime * 0.66);
    float corona = exp(-abs(dist - 0.044) * 38.0) * (0.76 + 0.24 * sin(uTime * 1.05 + ang * 3.0));
    float diamond = exp(-length((uv - diamondOrigin) * vec2(texAspect, 1.0)) * 22.0) * breath;
    float rays = pow(0.5 + 0.5 * cos(ang * 7.0 + uTime * 0.21), 2.2) * exp(-dist * 1.85)
               * smoothstep(0.036, 0.085, dist) * smoothstep(0.96, 0.06, uv.y) * breath;
    vec3 eclipseLight = vec3(0.95, 0.74, 1.0) * rays * (0.095 + uPulse * 0.055)
                      + vec3(1.0, 0.88, 0.82) * (corona * 0.085 + diamond * 0.12);

    vec3 petalCaust = vec3(0.0);
    float prismMask = max(smoothstep(0.46, 0.68, uv.x) * smoothstep(0.44, 0.78, depth), smoothstep(0.70, 0.94, depth));
    float prismGate = prismMask * smoothstep(0.28, 0.84, luma);
    if (prismGate > 0.002) {
      float sparkle = pow(0.5 + 0.5 * sin(uv.x * 24.0 + uv.y * 18.0 - uTime * 0.85 + depth * 4.0), 3.0);
      vec3 specCol = spectralPalette(uv.x * 1.80 - uv.y * 1.35 + uTime * 0.12);
      petalCaust = specCol * sparkle * prismGate * (0.14 + uPulse * 0.08);
    }
    return eclipseLight + petalCaust;
  }

  void main() {
    // Texture-space aspect ratio keeps pUv-locked halation kernels & solar/eclipse halos isotropic across all window shapes
    float texAspect = uTexRes.x / max(1.0, uTexRes.y);
    vec2 cover = coverUv(vUv, uCanvasRes, uTexRes);
    // 1.045 safe inward overscan guarantees zero border clamping at max 2.5D parallax shift
    vec2 baseUv = (cover - 0.5) / 1.045 + 0.5;

    // Gentle autonomous Lissajous camera breath fused with damped pointer tracking
    vec2 breath = vec2(sin(uTime * 0.36) * 0.16, cos(uTime * 0.27) * 0.11);
    vec2 viewVec = uPointer * vec2(0.86, 0.66) + breath;

    // True 4-step Depth-Map 2.5D Relief Parallax around stationary focusPlane (0.46)
    const float FOCUS_PLANE = 0.46;
    vec2 maxShift = viewVec * vec2(0.030, 0.019);
    vec2 pUv = baseUv;
    float d = sampleDepthField(pUv);
    for (int i = 0; i < 4; i++) {
      vec2 targetUv = baseUv + maxShift * (d - FOCUS_PLANE);
      pUv = mix(pUv, targetUv, 0.62);
      d = sampleDepthField(pUv);
    }
    pUv = clamp(pUv, vec2(0.003), vec2(0.997));

    // Depth-gated foreground RGB chromatic dispersion: pow(depth, 1.5) keeps central reading sharp
    float fgPrism = pow(clamp(d, 0.0, 1.0), 1.5);
    vec2 radial = vUv - vec2(0.5);
    float radialLen = length(radial);
    vec2 caDir = radial / max(radialLen, 0.001);
    float ca = (0.0044 + uPulse * 0.0056) * fgPrism * (0.42 + 0.88 * radialLen);

    vec3 col;
    if (ca > 0.00025) {
      vec2 uvR = clamp(pUv + caDir * ca * 1.15, vec2(0.003), vec2(0.997));
      vec2 uvB = clamp(pUv - caDir * ca * 1.00, vec2(0.003), vec2(0.997));
      col.r = sampleColor(uvR).r;
      col.g = sampleColor(pUv).g;
      col.b = sampleColor(uvB).b;
    } else {
      col = sampleColor(pUv);
    }

    // HDR Film Halation (warm coral-red + electric-cyan specular bloom, isotropic in texture space)
    vec2 hStep = vec2(0.0095, 0.0095 * texAspect);
    vec3 s1 = sampleColor(pUv + vec2( hStep.x,  hStep.y * 0.5));
    vec3 s2 = sampleColor(pUv + vec2(-hStep.x, -hStep.y * 0.5));
    vec3 s3 = sampleColor(pUv + vec2(-hStep.x * 0.5,  hStep.y));
    vec3 s4 = sampleColor(pUv + vec2( hStep.x * 0.5, -hStep.y));
    vec3 blurCol = (s1 + s2 + s3 + s4) * 0.25;
    float luma = dot(col, vec3(0.2126, 0.7152, 0.0722));
    float blurLuma = dot(blurCol, vec3(0.2126, 0.7152, 0.0722));
    float hdrGlow = smoothstep(0.56, 0.96, blurLuma);
    float rimEdge = clamp(abs(blurLuma - luma) * 2.8, 0.0, 1.0) * smoothstep(0.36, 0.86, max(blurLuma, luma));
    float lPos = dot(s1 + s3, vec3(0.106, 0.358, 0.036));
    float lNeg = dot(s2 + s4, vec3(0.106, 0.358, 0.036));
    float warmDir = smoothstep(0.50, 0.95, lPos);
    float coolDir = smoothstep(0.50, 0.95, lNeg);
    vec3 halation = vec3(1.0, 0.26, 0.18) * (hdrGlow * 0.12 + warmDir * 0.085 + rimEdge * 0.11)
                  + vec3(0.16, 0.86, 1.0) * (hdrGlow * 0.085 + coolDir * 0.105 + rimEdge * 0.095);
    col += halation * (0.64 + 0.44 * fgPrism + uPulse * 0.35);

    // Subtle cosine thin-film iridescence on bright high-depth crystal rims
    float filmPhase = luma * 1.42 + vUv.x * 0.64 - vUv.y * 0.40 + uTime * 0.08 + dot(uPointer, vec2(0.20, -0.14));
    vec3 filmRgb = spectralPalette(filmPhase);
    col += filmRgb * smoothstep(0.52, 0.92, luma) * (0.24 + 0.76 * fgPrism) * (0.10 + uPulse * 0.11);

    // Scene-calibrated animated specular caustics & breathing volumetric light shafts (locked in depth-warped texture space)
    vec3 optA = sceneOptics(uSceneIdA, pUv, d, luma, texAspect);
    vec3 opt = uBlend <= 0.001 ? optA : mix(optA, sceneOptics(uSceneIdB, pUv, d, luma, texAspect), uBlend);
    col += opt;

    // Soft event pulse aurora wash
    if (uPulse > 0.005) {
      float pDist = length((vUv - vec2(0.5, 0.44)) * vec2(1.4, 1.0));
      float wave = exp(-pow((pDist - (1.0 - uPulse) * 0.82) * 8.0, 2.0));
      col += uPulseColor * wave * uPulse * 0.16;
    }

    // Filmic highlight shoulder rolloff preserves cinema depth without clipping bright flares
    vec3 over = max(col - vec3(0.86), vec3(0.0));
    col = min(col, vec3(0.86)) + over / (vec3(1.0) + over * 2.2);

    outColor = vec4(clamp(col, 0.0, 1.0), 1.0);
  }`;

  class SanctuaryOpticalCompositor {
    constructor(canvas, getSceneImage, initialScene = 'knight') {
      this.canvas = canvas;
      this.getSceneImage = typeof getSceneImage === 'function' ? getSceneImage : (() => null);
      this.gl = null;
      this.program = null;
      this.vao = null;
      this.uniforms = null;
      this.scenes = {};
      const startKey = SCENE_META[initialScene] ? initialScene : 'knight';
      this.sceneA = startKey;
      this.sceneB = startKey;
      this.blend = 0;
      this.pointer = {x: 0, y: 0, tx: 0, ty: 0};
      this.pulse = 0;
      this.pulseColor = [0.95, 0.84, 0.58];
      this.enabled = true;
      this.curtain = document.documentElement.dataset.stageCurtain || 'hero';
      this.windowVisible = window.__avalonWindowVisible !== false;
      this.governorTripped = false;
      this._contextLost = false;
      this.destroyed = false;
      this.rafId = 0;
      this.startTs = performance.now();
      this.lastTs = 0;
      this.warmupFrames = 0;
      this.frameTimes = [];
      this.lastAvgFrameMs = 0;
      this.texW = 1376;
      this.texH = 768;

      this._boundTick = this._tick.bind(this);
      this._boundResize = this._syncSize.bind(this);
      this._boundVisibility = this._onVisibility.bind(this);
      this._boundReducedMotion = this._onReducedMotion.bind(this);
      this._boundContextLost = ev => {
        if (ev && typeof ev.preventDefault === 'function') ev.preventDefault();
        this._contextLost = true;
        this._suspendCanvas();
        this.gl = null;
        this.program = null;
        this.vao = null;
        this.uniforms = null;
        this.scenes = {};
      };
      this._boundContextRestored = () => {
        this._contextLost = false;
        if (this.destroyed || this.governorTripped) return;
        this.warmupFrames = 0;
        this.frameTimes.length = 0;
        if (this._shouldUseWebGL()) {
          this._init();
        }
      };
      this._resizeObserver = null;
      this._listenersBound = false;

      if (this.canvas && !isStandaloneOverlay()) {
        if (typeof reducedMotion.addEventListener === 'function') {
          reducedMotion.addEventListener('change', this._boundReducedMotion);
        }
        document.addEventListener('visibilitychange', this._boundVisibility);
        window.addEventListener('resize', this._boundResize, {passive: true});
        this.canvas.addEventListener('webglcontextlost', this._boundContextLost);
        this.canvas.addEventListener('webglcontextrestored', this._boundContextRestored);
        if (typeof ResizeObserver === 'function') {
          this._resizeObserver = new ResizeObserver(this._boundResize);
          this._resizeObserver.observe(this.canvas.parentElement || this.canvas);
        }
        this._listenersBound = true;
      }

      this._init();
    }

    _shouldUseWebGL() {
      if (this.destroyed || !this.canvas || this.governorTripped || !this.enabled) return false;
      if (reducedMotion.matches || isStandaloneOverlay()) return false;
      if (document.documentElement.dataset.noBackdropBlur === '1') return false;
      if (window.__AVALON_NATIVE__?.info?.backdrop_blur_supported === false) return false;
      if (this.curtain === 'reading') return false;
      if (document.hidden || !this.windowVisible) return false;
      return true;
    }

    _compileShader(gl, type, src) {
      const sh = gl.createShader(type);
      if (!sh) return null;
      gl.shaderSource(sh, src);
      gl.compileShader(sh);
      if (!gl.getShaderParameter(sh, gl.COMPILE_STATUS)) {
        gl.deleteShader(sh);
        return null;
      }
      return sh;
    }

    _createTexture(gl, fillRgba) {
      const tex = gl.createTexture();
      gl.bindTexture(gl.TEXTURE_2D, tex);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
      gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, 1, 1, 0, gl.RGBA, gl.UNSIGNED_BYTE, new Uint8Array(fillRgba));
      return tex;
    }

    _uploadImage(tex, img, recordDims = false) {
      const gl = this.gl;
      if (!gl || !tex || !img || !img.naturalWidth) return false;
      gl.bindTexture(gl.TEXTURE_2D, tex);
      gl.pixelStorei(gl.UNPACK_FLIP_Y_WEBGL, false);
      gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, gl.RGBA, gl.UNSIGNED_BYTE, img);
      if (recordDims) {
        this.texW = img.naturalWidth || 1376;
        this.texH = img.naturalHeight || 768;
      }
      return true;
    }

    _loadDepthForScene(key) {
      const rec = this.scenes[key];
      const meta = SCENE_META[key];
      if (!rec || !meta || rec.depthLoading || rec.depthReady || !this.gl) return;
      const manifest = window.AvalonAssetManifest;
      if (!isOptionalBrandUrlAvailable(meta.depthUrl)) {
        rec.depthReady = false;
        return;
      }
      rec.depthLoading = true;
      const boundGl = this.gl;
      const startLoad = () => {
        if (this.destroyed || this.gl !== boundGl) return;
        if (!isOptionalBrandUrlAvailable(meta.depthUrl)) {
          rec.depthReady = false;
          return;
        }
        const depthImg = new Image();
        depthImg.decoding = 'async';
        depthImg.addEventListener('load', () => {
          if (this.destroyed || this.gl !== boundGl || !depthImg.naturalWidth) return;
          rec.depthReady = this._uploadImage(rec.depthTex, depthImg, false);
        }, {once: true});
        depthImg.addEventListener('error', () => {
          rec.depthReady = false;
        }, {once: true});
        depthImg.src = resolveAssetUrl(meta.depthUrl);
      };
      if (manifest?.isLoaded && !manifest.isLoaded() && manifest.ready) {
        manifest.ready().then(startLoad);
      } else {
        startLoad();
      }
    }

    _ensureSceneUploaded(key) {
      const gl = this.gl;
      if (!gl || !SCENE_META[key]) return null;
      let rec = this.scenes[key];
      if (!rec) {
        rec = {
          key,
          id: SCENE_META[key].id,
          img: this.getSceneImage(key),
          tex: this._createTexture(gl, [14, 22, 46, 255]),
          depthTex: this._createTexture(gl, [118, 118, 118, 255]),
          ready: false,
          failed: false,
          depthReady: false,
          depthLoading: false,
          listening: false,
        };
        this.scenes[key] = rec;
      }
      if (rec.ready || rec.failed || rec.listening) return rec;
      const manifest = window.AvalonAssetManifest;
      if (manifest?.isLoaded && !manifest.isLoaded() && manifest.ready) {
        if (!rec.waitingManifest) {
          rec.waitingManifest = true;
          manifest.ready().then(() => {
            rec.waitingManifest = false;
            if (!this.destroyed && this.gl === gl) this._maybeActivate();
          });
        }
        return rec;
      }
      const img = rec.img || this.getSceneImage(key);
      rec.img = img;
      if (!img) {
        rec.failed = true;
        return rec;
      }
      const boundGl = gl;
      const onReady = () => {
        if (this.destroyed || this.gl !== boundGl || !img.naturalWidth) return;
        rec.ready = this._uploadImage(rec.tex, img, true);
        rec.failed = !rec.ready;
        if (rec.ready) {
          this._loadDepthForScene(key);
          this._maybeActivate();
        }
      };
      const onError = () => {
        if (this.gl !== boundGl) return;
        rec.ready = false;
        rec.failed = true;
        if (this.sceneB === key) {
          this.sceneA = key;
          this.blend = 0;
          this._suspendCanvas();
        }
      };
      if (img.complete) {
        if (img.naturalWidth > 0) onReady();
        else onError();
      } else {
        rec.listening = true;
        img.addEventListener('load', () => { rec.listening = false; onReady(); }, {once: true});
        img.addEventListener('error', () => { rec.listening = false; onError(); }, {once: true});
      }
      return rec;
    }

    _canDisplayCurrent() {
      const recA = this.scenes[this.sceneA];
      const recB = this.scenes[this.sceneB];
      if (recB?.ready) return true;
      if (this.sceneA !== this.sceneB && recA?.ready && !recB?.failed) return true;
      return false;
    }

    _suspendCanvas() {
      if (this.rafId) {
        window.cancelAnimationFrame(this.rafId);
        this.rafId = 0;
      }
      if (this.canvas) this.canvas.hidden = true;
    }

    _releaseContext() {
      this._suspendCanvas();
      const gl = this.gl;
      if (!gl) return;
      this.gl = null;
      try {
        for (const rec of Object.values(this.scenes)) {
          if (rec?.tex) gl.deleteTexture(rec.tex);
          if (rec?.depthTex) gl.deleteTexture(rec.depthTex);
        }
        if (this.vao) gl.deleteVertexArray(this.vao);
        if (this.program) gl.deleteProgram(this.program);
      } catch { /* ignore cleanup errors */ }
      this.program = null;
      this.vao = null;
      this.uniforms = null;
      this.scenes = {};
      this.warmupFrames = 0;
      this.frameTimes.length = 0;
    }

    _onReducedMotion() {
      if (this.destroyed) return;
      if (reducedMotion.matches) {
        this.sceneA = this.sceneB;
        this.blend = 0;
        this._suspendCanvas();
      } else if (!this.governorTripped && this._shouldUseWebGL()) {
        this.warmupFrames = 0;
        this.frameTimes.length = 0;
        this._maybeActivate();
      }
    }

    _init() {
      if (this.gl) {
        if (typeof this.gl.isContextLost === 'function' && this.gl.isContextLost()) {
          this.gl = null;
          this.program = null;
          this.vao = null;
          this.uniforms = null;
          this.scenes = {};
        } else {
          this._maybeActivate();
          return;
        }
      }
      if (!this._shouldUseWebGL() || this._contextLost) {
        if (this.canvas) this.canvas.hidden = true;
        return;
      }
      let gl = null;
      try {
        gl = this.canvas.getContext('webgl2', {
          alpha: false,
          antialias: false,
          depth: false,
          stencil: false,
          preserveDrawingBuffer: false,
          powerPreference: 'high-performance',
        });
      } catch {
        gl = null;
      }
      if (!gl || (typeof gl.isContextLost === 'function' && gl.isContextLost())) {
        this.canvas.hidden = true;
        return;
      }
      const vs = this._compileShader(gl, gl.VERTEX_SHADER, VERT_SRC);
      const fs = this._compileShader(gl, gl.FRAGMENT_SHADER, FRAG_SRC);
      if (!vs || !fs) {
        if (vs) gl.deleteShader(vs);
        if (fs) gl.deleteShader(fs);
        this.canvas.hidden = true;
        return;
      }
      const prog = gl.createProgram();
      gl.attachShader(prog, vs);
      gl.attachShader(prog, fs);
      gl.linkProgram(prog);
      gl.deleteShader(vs);
      gl.deleteShader(fs);
      if (!gl.getProgramParameter(prog, gl.LINK_STATUS)) {
        gl.deleteProgram(prog);
        this.canvas.hidden = true;
        return;
      }

      this.gl = gl;
      this.program = prog;
      this.vao = gl.createVertexArray();
      this.uniforms = {
        uTexA: gl.getUniformLocation(prog, 'uTexA'),
        uDepthA: gl.getUniformLocation(prog, 'uDepthA'),
        uTexB: gl.getUniformLocation(prog, 'uTexB'),
        uDepthB: gl.getUniformLocation(prog, 'uDepthB'),
        uBlend: gl.getUniformLocation(prog, 'uBlend'),
        uHasDepthA: gl.getUniformLocation(prog, 'uHasDepthA'),
        uHasDepthB: gl.getUniformLocation(prog, 'uHasDepthB'),
        uSceneIdA: gl.getUniformLocation(prog, 'uSceneIdA'),
        uSceneIdB: gl.getUniformLocation(prog, 'uSceneIdB'),
        uTime: gl.getUniformLocation(prog, 'uTime'),
        uPointer: gl.getUniformLocation(prog, 'uPointer'),
        uPulse: gl.getUniformLocation(prog, 'uPulse'),
        uPulseColor: gl.getUniformLocation(prog, 'uPulseColor'),
        uCanvasRes: gl.getUniformLocation(prog, 'uCanvasRes'),
        uTexRes: gl.getUniformLocation(prog, 'uTexRes'),
      };
      this.scenes = {};
      this.warmupFrames = 0;
      this.frameTimes.length = 0;

      // Lazy-load ONLY the currently active scene's RGB + depth texture
      this._syncSize();
      this._ensureSceneUploaded(this.sceneB);
    }

    _syncSize() {
      if (!this.canvas || !this.gl) return;
      const box = this.canvas.parentElement || this.canvas;
      const vw = Math.max(240, box.clientWidth || window.innerWidth || 960);
      const vh = Math.max(160, box.clientHeight || window.innerHeight || 540);
      const scale = Math.min(960 / vw, 540 / vh, 1);
      const tw = Math.max(240, Math.min(960, Math.round(vw * scale)));
      const th = Math.max(160, Math.min(540, Math.round(vh * scale)));
      if (this.canvas.width !== tw || this.canvas.height !== th) {
        this.canvas.width = tw;
        this.canvas.height = th;
      }
      this.gl.viewport(0, 0, tw, th);
    }

    _maybeActivate() {
      if (!this._shouldUseWebGL()) {
        this._suspendCanvas();
        return;
      }
      if (!this.gl) {
        this._init();
        return;
      }
      this._ensureSceneUploaded(this.sceneB);
      if (!this._canDisplayCurrent()) {
        this._suspendCanvas();
        return;
      }
      this.canvas.hidden = false;
      this._syncSize();
      if (!this.rafId) {
        this.lastTs = performance.now();
        this.rafId = window.requestAnimationFrame(this._boundTick);
      }
    }

    _disableToFallback() {
      this.governorTripped = true;
      this._releaseContext();
    }

    setCurtain(curtain) {
      const next = curtain === 'reading' ? 'reading' : 'hero';
      if (this.curtain === next && (next === 'reading' ? (!this.rafId && this.canvas?.hidden) : Boolean(this.isActive() || !this._shouldUseWebGL()))) {
        return;
      }
      this.curtain = next;
      if (next === 'reading') {
        this.sceneA = this.sceneB;
        this.blend = 0;
        this._suspendCanvas();
      } else if (this._shouldUseWebGL()) {
        this.warmupFrames = 0;
        this.frameTimes.length = 0;
        this._maybeActivate();
      }
    }

    setWindowVisible(visible) {
      this.windowVisible = Boolean(visible);
      if (!this.windowVisible) {
        this._suspendCanvas();
      } else if (this._shouldUseWebGL()) {
        this.warmupFrames = 0;
        this.frameTimes.length = 0;
        this._maybeActivate();
      }
    }

    setEnabled(enabled) {
      this.enabled = Boolean(enabled);
      if (!this.enabled) {
        this.sceneA = this.sceneB;
        this.blend = 0;
        this._suspendCanvas();
      } else if (this._shouldUseWebGL()) {
        this.warmupFrames = 0;
        this.frameTimes.length = 0;
        this._maybeActivate();
      }
    }

    setScene(nextKey) {
      const target = SCENE_META[nextKey] ? nextKey : 'knight';
      if (!this._shouldUseWebGL() || !this.gl || this.canvas.hidden) {
        this.sceneA = target;
        this.sceneB = target;
        this.blend = 0;
        if (this._shouldUseWebGL()) this._maybeActivate();
        return;
      }
      const targetRec = this._ensureSceneUploaded(target);
      if (targetRec?.failed) {
        this.sceneA = target;
        this.sceneB = target;
        this.blend = 0;
        this._suspendCanvas();
        return;
      }
      if (target === this.sceneB && this.sceneA !== this.sceneB) return;
      if (target === this.sceneA && this.sceneA === this.sceneB) return;
      if (target === this.sceneA && this.sceneA !== this.sceneB) {
        const prevB = this.sceneB;
        this.sceneB = this.sceneA;
        this.sceneA = prevB;
        this.blend = clamp(1 - this.blend, 0, 1);
        return;
      }
      if (this.sceneA !== this.sceneB) {
        this.sceneA = this.blend >= 0.5 ? this.sceneB : this.sceneA;
      }
      this.sceneB = target;
      this.blend = 0;
    }

    isActive() {
      return Boolean(this.gl && !this.governorTripped && this.enabled && !this.canvas.hidden);
    }

    hasActiveDepth() {
      const rec = this.scenes[this.sceneB];
      return Boolean(rec && rec.ready && rec.depthReady);
    }

    retryScenes(forceReload = false) {
      for (const rec of Object.values(this.scenes)) {
        if (rec && (forceReload || rec.failed)) {
          rec.failed = false;
          rec.ready = false;
          rec.listening = false;
          rec.img = null;
          rec.depthReady = false;
          rec.depthLoading = false;
        }
      }
      if (this._shouldUseWebGL()) {
        this._maybeActivate();
      }
    }

    getState() {
      return {
        active: this.isActive(),
        curtain: this.curtain,
        sceneA: this.sceneA,
        sceneB: this.sceneB,
        blend: this.blend,
        depthReady: this.hasActiveDepth(),
        scenesReady: Object.fromEntries(SCENE_KEYS.map(k => [k, {
          rgb: Boolean(this.scenes[k]?.ready),
          depth: Boolean(this.scenes[k]?.depthReady),
        }])),
        pointer: {x: this.pointer.x, y: this.pointer.y},
        avgFrameMs: this.lastAvgFrameMs,
        governorTripped: this.governorTripped,
        contextLost: this._contextLost,
      };
    }

    setPointer(nx, ny) {
      this.pointer.tx = clamp(Number(nx) || 0, -1, 1);
      this.pointer.ty = clamp(Number(ny) || 0, -1, 1);
    }

    triggerPulse(rgb) {
      this.pulse = 1;
      if (Array.isArray(rgb) && rgb.length === 3) {
        this.pulseColor = rgb;
      }
    }

    _onVisibility() {
      if (this.destroyed || this.governorTripped) return;
      if (document.hidden) {
        this._suspendCanvas();
      } else if (this._shouldUseWebGL()) {
        this.warmupFrames = 0;
        this.frameTimes.length = 0;
        this.lastTs = performance.now();
        this._maybeActivate();
      }
    }

    _tick(ts) {
      if (!this._shouldUseWebGL() || !this.gl) {
        this.rafId = 0;
        return;
      }
      if (!this._canDisplayCurrent()) {
        this._suspendCanvas();
        return;
      }

      const rawDtMs = ts - this.lastTs;
      this.lastTs = ts;
      const dt = clamp(rawDtMs / 1000, 0.001, 0.06);

      // Adaptive FPS governor: count ALL frames (capped at 1000ms) and trip cleanly after 10 slow frames (> 32ms avg)
      if (rawDtMs > 0) {
        const sampleMs = Math.min(rawDtMs, 1000);
        this.warmupFrames++;
        if (this.warmupFrames > 6) {
          this.frameTimes.push(sampleMs);
          if (this.frameTimes.length > 10) this.frameTimes.shift();
          if (this.frameTimes.length === 10) {
            const avg = this.frameTimes.reduce((acc, v) => acc + v, 0) / 10;
            this.lastAvgFrameMs = avg;
            if (avg > 32) {
              this._disableToFallback();
              return;
            }
          }
        }
      }

      const pLerp = clamp(dt * 5.2, 0, 1);
      this.pointer.x += (this.pointer.tx - this.pointer.x) * pLerp;
      this.pointer.y += (this.pointer.ty - this.pointer.y) * pLerp;
      if (this.sceneA !== this.sceneB) {
        const targetRec = this.scenes[this.sceneB];
        if (targetRec && targetRec.ready) {
          this.blend = Math.min(1, this.blend + dt * 1.45);
          if (this.blend >= 1) {
            this.sceneA = this.sceneB;
            this.blend = 0;
          }
        } else if (targetRec && targetRec.failed) {
          this.sceneA = this.sceneB;
          this.blend = 0;
          this._suspendCanvas();
          return;
        }
      }
      if (this.pulse > 0) this.pulse = Math.max(0, this.pulse - dt * 1.15);

      const recA = this.scenes[this.sceneA]?.ready ? this.scenes[this.sceneA] : this.scenes[this.sceneB];
      const recB = this.scenes[this.sceneB]?.ready ? this.scenes[this.sceneB] : recA;
      if (!recA || !recA.ready) {
        this._suspendCanvas();
        return;
      }
      const smoothBlend = (this.sceneA === this.sceneB || recA === recB)
        ? 0
        : this.blend * this.blend * (3 - 2 * this.blend);

      const gl = this.gl;
      const u = this.uniforms;
      gl.useProgram(this.program);
      gl.bindVertexArray(this.vao);

      gl.activeTexture(gl.TEXTURE0);
      gl.bindTexture(gl.TEXTURE_2D, recA.tex);
      gl.uniform1i(u.uTexA, 0);

      gl.activeTexture(gl.TEXTURE1);
      gl.bindTexture(gl.TEXTURE_2D, recA.depthTex);
      gl.uniform1i(u.uDepthA, 1);

      gl.activeTexture(gl.TEXTURE2);
      gl.bindTexture(gl.TEXTURE_2D, recB.tex);
      gl.uniform1i(u.uTexB, 2);

      gl.activeTexture(gl.TEXTURE3);
      gl.bindTexture(gl.TEXTURE_2D, recB.depthTex);
      gl.uniform1i(u.uDepthB, 3);

      gl.uniform1f(u.uBlend, smoothBlend);
      gl.uniform1f(u.uHasDepthA, recA.depthReady ? 1.0 : 0.0);
      gl.uniform1f(u.uHasDepthB, recB.depthReady ? 1.0 : 0.0);
      gl.uniform1f(u.uSceneIdA, recA.id);
      gl.uniform1f(u.uSceneIdB, recB.id);
      gl.uniform1f(u.uTime, (ts - this.startTs) / 1000);
      gl.uniform2f(u.uPointer, this.pointer.x, this.pointer.y);
      gl.uniform1f(u.uPulse, this.pulse);
      gl.uniform3f(u.uPulseColor, this.pulseColor[0], this.pulseColor[1], this.pulseColor[2]);
      gl.uniform2f(u.uCanvasRes, this.canvas.width, this.canvas.height);
      gl.uniform2f(u.uTexRes, this.texW, this.texH);

      gl.drawArrays(gl.TRIANGLES, 0, 3);

      this.rafId = window.requestAnimationFrame(this._boundTick);
    }

    destroy() {
      this.destroyed = true;
      this._releaseContext();
      if (this._resizeObserver) this._resizeObserver.disconnect();
      if (this._listenersBound) {
        window.removeEventListener('resize', this._boundResize);
        document.removeEventListener('visibilitychange', this._boundVisibility);
        if (this.canvas) {
          this.canvas.removeEventListener('webglcontextlost', this._boundContextLost);
          this.canvas.removeEventListener('webglcontextrestored', this._boundContextRestored);
        }
        if (typeof reducedMotion.removeEventListener === 'function') {
          reducedMotion.removeEventListener('change', this._boundReducedMotion);
        }
      }
    }
  }

  /* ==========================================================================
   * Layer 1: SanctuarySkyCanvas — Unified Transparent Full-Viewport VFX Layer
   * ========================================================================== */
  class SanctuarySkyCanvas {
    constructor(canvas, opts = {}) {
      this.canvas = canvas;
      this.ctx = canvas.getContext('2d');
      this.formId = opts.formId || 'knight';
      this.curtain = document.documentElement.dataset.stageCurtain || 'hero';
      this.colorScheme = document.documentElement.dataset.colorScheme || 'dark';
      this.pointer = {x: 0, y: 0, tx: 0, ty: 0};
      this.clientPointer = {x: -9999, y: -9999, active: false};
      this.stars = this._seedStars(78);
      this.particles = this._seedParticles(26);
      this.pulses = [];
      this.spotRects = [];
      this.spotCacheAt = 0;
      this.enabled = true;
      this.windowVisible = window.__avalonWindowVisible !== false;
      this.lastTs = 0;
      this.rafId = 0;
      this.destroyed = false;

      this._boundTick = this._tick.bind(this);
      this._boundResize = () => {
        if (this.curtain === 'reading' || !this.enabled || !this.windowVisible) return;
        this._syncSize();
        this.spotCacheAt = 0;
        if (reducedMotion.matches) this._draw(performance.now(), 0);
      };
      this._boundVisibility = this._onVisibility.bind(this);

      window.addEventListener('resize', this._boundResize, {passive: true});
      document.addEventListener('visibilitychange', this._boundVisibility);
      this._syncSize();
      this._syncLoop();
    }

    _shouldDraw() {
      return Boolean(
        !this.destroyed
        && this.enabled
        && this.windowVisible
        && !document.hidden
        && this.curtain !== 'reading',
      );
    }

    _syncLoop() {
      if (!this._shouldDraw()) {
        if (this.rafId) {
          window.cancelAnimationFrame(this.rafId);
          this.rafId = 0;
        }
        if (this.canvas) this.canvas.hidden = true;
        return;
      }
      if (this.canvas) this.canvas.hidden = false;
      this._syncSize();
      if (reducedMotion.matches) {
        if (this.rafId) {
          window.cancelAnimationFrame(this.rafId);
          this.rafId = 0;
        }
        this._draw(performance.now(), 0);
      } else if (!this.rafId) {
        this.lastTs = performance.now();
        this.rafId = window.requestAnimationFrame(this._boundTick);
      }
    }

    _seedStars(n) {
      const out = [];
      for (let i = 0; i < n; i++) {
        out.push({
          x: Math.random(),
          y: Math.random() * 0.86,
          depth: 0.22 + Math.random() * 0.78,
          r: 0.65 + Math.random() * 1.45,
          phase: Math.random() * Math.PI * 2,
          speed: 0.9 + Math.random() * 1.8,
          gold: i % 4 === 0,
          cross: i % 10 === 0,
        });
      }
      return out;
    }

    _seedParticles(n) {
      const out = [];
      for (let i = 0; i < n; i++) {
        // Favor flanking zones so particles frame the central transcript gracefully
        const side = i % 3 === 0 ? Math.random() : (i % 2 === 0 ? Math.random() * 0.28 : 0.72 + Math.random() * 0.28);
        out.push({
          x: side,
          y: Math.random(),
          vy: -(0.008 + Math.random() * 0.015),
          vx: (Math.random() - 0.5) * 0.007,
          size: 3.2 + Math.random() * 4.6,
          rot: Math.random() * Math.PI * 2,
          vrot: (Math.random() - 0.5) * 0.65,
          phase: Math.random() * Math.PI * 2,
          hueShift: Math.random(),
        });
      }
      return out;
    }

    setForm(formId) {
      this.formId = formId || 'knight';
      if (reducedMotion.matches && this._shouldDraw()) this._draw(performance.now(), 0);
    }

    setCurtain(curtain) {
      this.curtain = curtain === 'reading' ? 'reading' : 'hero';
      this._syncLoop();
    }

    setColorScheme(scheme) {
      this.colorScheme = scheme === 'light' ? 'light' : 'dark';
      if (reducedMotion.matches && this._shouldDraw()) this._draw(performance.now(), 0);
    }

    setWindowVisible(visible) {
      this.windowVisible = Boolean(visible);
      this._syncLoop();
    }

    setEnabled(enabled) {
      this.enabled = Boolean(enabled);
      this._syncLoop();
    }

    setPointer(nx, ny, clientX, clientY) {
      this.pointer.tx = clamp(nx || 0, -1, 1);
      this.pointer.ty = clamp(ny || 0, -1, 1);
      if (typeof clientX === 'number' && typeof clientY === 'number') {
        this.clientPointer.x = clientX;
        this.clientPointer.y = clientY;
        this.clientPointer.active = true;
      }
    }

    clearPointer() {
      this.pointer.tx = 0;
      this.pointer.ty = 0;
      this.clientPointer.active = false;
    }

    invalidateSpotCache() {
      this.spotCacheAt = 0;
    }

    triggerPulse(tone = 'gold') {
      const def = PULSE_COLORS[tone] || PULSE_COLORS.gold;
      this.pulses.push({
        age: 0,
        duration: 1.15,
        color: def.css,
      });
      if (this.pulses.length > 4) this.pulses.shift();
    }

    _refreshSpotCache(now) {
      if (now - this.spotCacheAt < 420 && this.spotRects.length) return;
      this.spotCacheAt = now;
      const nodes = document.querySelectorAll('[data-glass-spot="1"]');
      const next = [];
      for (const node of nodes) {
        if (node.hidden) continue;
        const r = node.getBoundingClientRect();
        if (r.width < 24 || r.height < 24) continue;
        const radius = node.classList.contains('compose') ? 24 : 20;
        next.push({left: r.left, top: r.top, width: r.width, height: r.height, right: r.right, bottom: r.bottom, radius});
      }
      this.spotRects = next;
    }

    _syncSize() {
      const cssW = Math.max(320, window.innerWidth || 1280);
      const cssH = Math.max(240, window.innerHeight || 720);
      const dpr = Math.min(window.devicePixelRatio || 1, 1.5);
      const tw = Math.round(cssW * dpr);
      const th = Math.round(cssH * dpr);
      if (this.canvas.width !== tw || this.canvas.height !== th) {
        this.canvas.width = tw;
        this.canvas.height = th;
      }
      this.w = cssW;
      this.h = cssH;
      this.dpr = dpr;
    }

    _onVisibility() {
      if (this.destroyed) return;
      this._syncLoop();
    }

    _tick(ts) {
      if (!this._shouldDraw() || reducedMotion.matches) {
        this.rafId = 0;
        return;
      }
      const dt = clamp((ts - this.lastTs) / 1000, 0.001, 0.06);
      this.lastTs = ts;
      this._draw(ts, dt);
      this.rafId = window.requestAnimationFrame(this._boundTick);
    }

    _drawShard(ctx, x, y, s, rot, alpha, hueShift) {
      ctx.save();
      ctx.translate(x, y);
      ctx.rotate(rot);
      ctx.globalAlpha = clamp(alpha, 0, 1);
      ctx.beginPath();
      ctx.moveTo(0, -s * 1.45);
      ctx.lineTo(s * 0.62, 0);
      ctx.lineTo(0, s * 1.45);
      ctx.lineTo(-s * 0.62, 0);
      ctx.closePath();
      const grad = ctx.createLinearGradient(-s, -s, s, s);
      grad.addColorStop(0, hueShift > 0.5 ? 'rgba(248, 232, 186, 0.78)' : 'rgba(130, 236, 255, 0.78)');
      grad.addColorStop(0.55, 'rgba(164, 186, 255, 0.42)');
      grad.addColorStop(1, 'rgba(222, 182, 255, 0.68)');
      ctx.fillStyle = grad;
      ctx.fill();
      ctx.strokeStyle = 'rgba(255, 252, 244, 0.65)';
      ctx.lineWidth = 0.75;
      ctx.stroke();
      ctx.restore();
    }

    _drawPetal(ctx, x, y, s, rot, alpha, hueShift) {
      ctx.save();
      ctx.translate(x, y);
      ctx.rotate(rot);
      ctx.globalAlpha = clamp(alpha, 0, 1);
      ctx.beginPath();
      ctx.moveTo(0, -s * 1.3);
      ctx.bezierCurveTo(s * 0.95, -s * 0.65, s * 0.85, s * 0.75, 0, s * 1.25);
      ctx.bezierCurveTo(-s * 0.85, s * 0.75, -s * 0.95, -s * 0.65, 0, -s * 1.3);
      ctx.closePath();
      const grad = ctx.createLinearGradient(0, -s, 0, s);
      grad.addColorStop(0, hueShift > 0.5 ? 'rgba(255, 212, 238, 0.82)' : 'rgba(218, 196, 255, 0.82)');
      grad.addColorStop(0.6, 'rgba(154, 194, 255, 0.46)');
      grad.addColorStop(1, 'rgba(248, 224, 174, 0.66)');
      ctx.fillStyle = grad;
      ctx.fill();
      ctx.restore();
    }

    _drawGlassSpotlights(ctx, theme, now) {
      if (!this.clientPointer.active) return;
      this._refreshSpotCache(now);
      const px = this.clientPointer.x;
      const py = this.clientPointer.y;
      const pad = 72;
      for (const rect of this.spotRects) {
        if (px < rect.left - pad || px > rect.right + pad || py < rect.top - pad || py > rect.bottom + pad) {
          continue;
        }
        ctx.save();
        traceRoundRect(ctx, rect.left, rect.top, rect.width, rect.height, rect.radius);
        ctx.clip();
        const radius = Math.min(340, Math.max(190, Math.min(rect.width, rect.height) * 0.75));
        const g = ctx.createRadialGradient(px, py, 6, px, py, radius);
        g.addColorStop(0, theme.spotInner);
        g.addColorStop(0.42, theme.spotMid);
        g.addColorStop(1, 'rgba(20, 28, 51, 0)');
        ctx.fillStyle = g;
        ctx.fillRect(rect.left, rect.top, rect.width, rect.height);
        ctx.restore();
      }
    }

    _draw(ts, dt) {
      const ctx = this.ctx;
      if (!ctx) return;
      const w = this.w;
      const h = this.h;
      const t = ts / 1000;
      const theme = getFormTheme(this.formId);
      const isReading = this.curtain === 'reading';
      const isLight = this.colorScheme === 'light';

      const lerp = dt > 0 ? clamp(dt * 4.5, 0, 1) : 1;
      this.pointer.x += (this.pointer.tx - this.pointer.x) * lerp;
      this.pointer.y += (this.pointer.ty - this.pointer.y) * lerp;

      ctx.save();
      ctx.setTransform(this.dpr, 0, 0, this.dpr, 0, 0);
      ctx.clearRect(0, 0, w, h);

      // 1. Counter-rotating celestial astrolabe arcs (Hero Curtain only — muted off in reading mode)
      if (!isReading) {
        const arcCx = w * 0.5 - this.pointer.x * 16;
        const arcCy = h * 0.44 - this.pointer.y * 10;
        const arcR = Math.min(w, h) * 0.54;
        ctx.save();
        ctx.translate(arcCx, arcCy);

        ctx.save();
        ctx.rotate(t * 0.032);
        ctx.beginPath();
        ctx.arc(0, 0, arcR, -0.55, 0.75);
        ctx.strokeStyle = isLight ? 'rgba(154, 119, 68, 0.16)' : theme.arcPrimary;
        ctx.lineWidth = 1.1;
        ctx.stroke();

        ctx.beginPath();
        ctx.arc(0, 0, arcR, Math.PI - 0.55, Math.PI + 0.75);
        ctx.stroke();
        ctx.restore();

        ctx.save();
        ctx.rotate(-t * 0.024);
        ctx.beginPath();
        ctx.arc(0, 0, arcR * 0.88, 0.15, 1.35);
        ctx.strokeStyle = isLight ? 'rgba(59, 91, 219, 0.12)' : theme.arcSecondary;
        ctx.setLineDash([4, 9]);
        ctx.lineWidth = 1;
        ctx.stroke();
        ctx.beginPath();
        ctx.arc(0, 0, arcR * 0.88, Math.PI + 0.15, Math.PI + 1.35);
        ctx.stroke();
        ctx.setLineDash([]);
        ctx.restore();
        ctx.restore();
      }

      // 2. Twinkling Starfield (Hero: full multi-depth starfield; Reading: whisper-quiet minimal drifting stars)
      const pxFactor = isReading ? 3.5 : 18;
      const pyFactor = isReading ? 2.5 : 12;
      for (let idx = 0; idx < this.stars.length; idx++) {
        if (isReading && idx % 3 !== 0) continue;
        const s = this.stars[idx];
        const driftX = isReading ? t * 0.0018 * s.depth : 0;
        const sx = (((s.x + driftX) * w - this.pointer.x * pxFactor * s.depth) % w + w) % w;
        const sy = ((s.y * h - this.pointer.y * pyFactor * s.depth) % h + h) % h;
        const tw = 0.5 + 0.5 * Math.sin(t * (isReading ? s.speed * 0.45 : s.speed) + s.phase);
        const alpha = isReading
          ? (isLight ? (0.04 + 0.07 * tw) : (0.07 + 0.16 * tw))
          : (isLight ? (0.14 + 0.24 * tw) : (0.20 + 0.62 * tw));
        ctx.save();
        ctx.globalAlpha = alpha;
        ctx.fillStyle = isLight
          ? (s.gold ? '#9a7744' : '#4d6089')
          : (s.gold ? theme.starTint : '#eef4ff');
        if (s.cross && !isReading) {
          const arm = s.r * 2.5;
          ctx.beginPath();
          ctx.moveTo(sx, sy - arm);
          ctx.lineTo(sx + s.r * 0.48, sy - s.r * 0.48);
          ctx.lineTo(sx + arm, sy);
          ctx.lineTo(sx + s.r * 0.48, sy + s.r * 0.48);
          ctx.lineTo(sx, sy + arm);
          ctx.lineTo(sx - s.r * 0.48, sy + s.r * 0.48);
          ctx.lineTo(sx - arm, sy);
          ctx.lineTo(sx - s.r * 0.48, sy - s.r * 0.48);
          ctx.closePath();
          ctx.fill();
        } else {
          ctx.beginPath();
          ctx.arc(sx, sy, isReading ? Math.min(1.15, s.r * 0.85) : s.r, 0, Math.PI * 2);
          ctx.fill();
        }
        ctx.restore();
      }

      // 3. Form-reactive drifting crystal shards / petals (Hero Curtain only)
      if (!isReading) {
        for (const p of this.particles) {
          if (dt > 0) {
            p.y += p.vy * dt;
            p.x += (p.vx + Math.sin(t * 0.7 + p.phase) * 0.0045) * dt;
            p.rot += p.vrot * dt;
            if (p.y < -0.05) {
              p.y = 1.05;
              p.x = Math.random() < 0.72
                ? (Math.random() < 0.5 ? Math.random() * 0.26 : 0.74 + Math.random() * 0.26)
                : Math.random();
            }
            if (p.x < -0.05) p.x = 1.05;
            if (p.x > 1.05) p.x = -0.05;
          }
          const px = p.x * w - this.pointer.x * 10;
          const py = p.y * h - this.pointer.y * 8;
          const baseAlpha = 0.20 + 0.34 * (0.5 + 0.5 * Math.sin(t * 1.3 + p.phase));
          const alpha = isLight ? baseAlpha * 0.48 : baseAlpha;
          if (theme.particles === 'petals') {
            this._drawPetal(ctx, px, py, p.size, p.rot, alpha, p.hueShift);
          } else {
            this._drawShard(ctx, px, py, p.size, p.rot, alpha, p.hueShift);
          }
        }
      }

      // 4. Event-triggered chromatic astrolabe shockwave ripples (subdued in reading mode)
      if (this.pulses.length) {
        const keep = [];
        for (const ring of this.pulses) {
          ring.age += dt;
          const prog = ring.age / ring.duration;
          if (prog < 1) {
            const ease = 1 - Math.pow(1 - prog, 3);
            const r = Math.min(w, h) * (0.12 + ease * 0.62);
            const maxAlpha = isReading ? 0.14 : (isLight ? 0.26 : 0.48);
            const alpha = (1 - prog) * maxAlpha;
            ctx.save();
            ctx.globalAlpha = alpha;
            ctx.strokeStyle = isLight ? 'rgba(154, 119, 68, 0.75)' : ring.color;
            ctx.lineWidth = (isReading ? 1.1 : 1.7) * (1 - prog * 0.5);
            ctx.beginPath();
            ctx.arc(w * 0.5, h * 0.42, r, 0, Math.PI * 2);
            ctx.stroke();

            if (!isReading) {
              ctx.setLineDash([8, 12]);
              ctx.lineWidth = 1;
              ctx.beginPath();
              ctx.arc(w * 0.5, h * 0.42, r * 0.82, 0, Math.PI * 2);
              ctx.stroke();
              ctx.setLineDash([]);
            }
            ctx.restore();
            keep.push(ring);
          }
        }
        this.pulses = keep;
      }

      // 5. Soft behind-glass prismatic cursor spotlight (Hero Curtain dark mode only; never distracts during reading)
      if (!isReading && !isLight) {
        this._drawGlassSpotlights(ctx, theme, ts);
      }

      ctx.restore();
    }

    destroy() {
      this.destroyed = true;
      if (this.rafId) window.cancelAnimationFrame(this.rafId);
      window.removeEventListener('resize', this._boundResize);
      document.removeEventListener('visibilitychange', this._boundVisibility);
    }
  }


  /* ==========================================================================
   * 2. Sanctuary Manager (Unified World + Login + Workspace Stage + Modular Controllers)
   *    Delegates Star-Ring canvases & Node Popover to window.AvalonStarRing
   *    (web/star-ring-canvas.js) and Commander deck to window.AvalonSanctuaryCommander
   *    (web/sanctuary-commander.js).
   * ========================================================================== */
  let currentFormId = String(storageGet(STORAGE_FORM_KEY) || 'knight').trim();
  if (!/^[a-z][a-z0-9._-]{1,47}$/.test(currentFormId)) currentFormId = 'knight';
  let currentScenePref = storageGet(STORAGE_SCENE_KEY) || 'auto';
  if (currentScenePref !== 'auto' && !SCENE_META[currentScenePref]) currentScenePref = 'auto';

  function resolveActiveScene(pref = currentScenePref, formId = currentFormId) {
    if (pref && pref !== 'auto' && SCENE_META[pref]) return pref;
    const def = getFormDef(formId);
    return FORM_TO_SCENE[formId] || FORM_TO_SCENE[def?.visualPreset] || 'knight';
  }

  let currentActiveScene = resolveActiveScene(currentScenePref, currentFormId);
  document.documentElement.dataset.sanctuaryForm = currentFormId;
  document.documentElement.dataset.sanctuaryScene = currentScenePref;
  document.documentElement.dataset.activeScene = currentActiveScene;

  let sanctuaryMode = 'focus';
  let currentSanctuaryTab = 'orbit';
  let userCollapsedWideDock = false;
  let sanctuaryReturnFocusEl = null;
  let globalCompositor = null;
  let globalSky = null;
  let loginRig = null;
  let stageRig = null;
  let orbitCanvas = null;
  let orbitRosterOpen = false;
  let orbitNodeFilter = 'all';
  let lastOrbitAllAgents = [];
  let lastOrbitAgents = [];
  let lastOrbitRosterSig = '';
  let lastOrbitFilterSig = '';
  let navCallback = null;
  let lastSnapshot = {};
  let lastDerived = null;
  let pipelinePanelOpen = false;
  let worldMounted = false;
  let stageMounted = false;
  let loginMounted = false;
  let globalPointerBound = false;
  let narrowResizeBound = false;
  const mountedSceneImages = {};
  const formSwitchButtons = new Set();

  const commanderCtrl = typeof getCommanderApi()?.createController === 'function'
    ? getCommanderApi().createController({
      getCurrentFormId: () => currentFormId,
      getFormDef,
      getLastSnapshot: () => lastSnapshot,
      getStageRig: () => stageRig,
      invalidateSkySpots: () => { if (globalSky) globalSky.invalidateSpotCache(); },
      triggerPulse: tone => triggerPulse(tone),
      setMode: (m, persist) => setMode(m, persist),
      getMode: () => sanctuaryMode,
      setTab: (t, persist) => setSanctuaryTab(t, persist),
      getTab: () => currentSanctuaryTab,
      onNavigate: view => { if (typeof navCallback === 'function') navCallback(view); },
      isReducedMotion: () => Boolean(reducedMotion.matches),
    })
    : null;

  function getCommanderNodes() {
    const list = commanderCtrl?.getNodes?.();
    return Array.isArray(list) ? list : [];
  }

  function getCommanderLocalNodeId() {
    return String(commanderCtrl?.getLocalNodeId?.() || '');
  }

  const starRingCtrl = typeof getStarRingApi()?.createController === 'function'
    ? getStarRingApi().createController({
      getNodes: getCommanderNodes,
      getLocalNodeId: getCommanderLocalNodeId,
      getCurrentFormId: () => currentFormId,
      getFormDef,
      getAllAgents: () => lastOrbitAllAgents,
      getOrbitCanvas: () => orbitCanvas,
      isStandaloneOverlay,
      onSelectNodeTarget: targetKey => {
        const layout = document.querySelector('.layout');
        if (layout?.dataset?.view === 'discussion' && layout?.dataset?.details === 'true' && isWideDockViewport()) {
          document.getElementById('close-details')?.click();
        }
        commanderCtrl?.selectTargetNode?.(targetKey);
        setMode('sanctuary', false);
        setSanctuaryTab('commander', false);
        commanderCtrl?.focusInput?.();
      },
      onNavigate: view => { if (typeof navCallback === 'function') navCallback(view); },
    })
    : null;

  const WIDE_DOCK_MIN_PX = 1220;

  function isWideDockViewport() {
    const w = Number(window.innerWidth || 0);
    if (w > 0) return w >= WIDE_DOCK_MIN_PX;
    if (typeof window.matchMedia === 'function') {
      try {
        const m = window.matchMedia('(min-width: 1220px)');
        if (m && typeof m.matches === 'boolean') return m.matches;
      } catch { /* ignore */ }
    }
    return false;
  }

  function defaultSanctuaryMode() {
    try {
      const url = new URL(window.location.href);
      if (url.searchParams.get('sanctuary') === '0') return 'focus';
      if (url.searchParams.get('sanctuary') === '1') return isWideDockViewport() ? 'docked' : 'sanctuary';
    } catch { /* ignore */ }
    return isWideDockViewport() ? 'docked' : 'focus';
  }

  const sceneManifestWaiters = new Set();

  function ensureSceneImage(sceneKey) {
    if (isStandaloneOverlay()) return null;
    const key = SCENE_META[sceneKey] ? sceneKey : 'knight';
    const backdropUrl = SCENE_META[key].backdropUrl;
    const manifest = window.AvalonAssetManifest;
    if (isFossModeActive() || !isOptionalBrandUrlAvailable(backdropUrl)) {
      if (document.documentElement) {
        document.documentElement.dataset.sanctuaryFallback = 'procedural';
      }
      if (mountedSceneImages[key]) {
        mountedSceneImages[key].remove?.();
        delete mountedSceneImages[key];
      }
      return null;
    }
    if (mountedSceneImages[key]) return mountedSceneImages[key];
    if (manifest?.isLoaded && !manifest.isLoaded() && manifest.ready) {
      if (!sceneManifestWaiters.has(key)) {
        sceneManifestWaiters.add(key);
        manifest.ready().then(() => {
          sceneManifestWaiters.delete(key);
          if (!isOptionalBrandUrlAvailable(backdropUrl)) {
            if (document.documentElement) {
              document.documentElement.dataset.sanctuaryFallback = 'procedural';
            }
            return;
          }
          if (document.documentElement.dataset.stageCurtain !== 'reading' && currentActiveScene === key) {
            ensureSceneImage(key);
            if (globalCompositor) globalCompositor.setScene(key);
          }
        });
      }
      return null;
    }
    const world = document.getElementById('sanctuary-world');
    if (!world) return null;
    let img = document.getElementById(`sanctuary-bg-${key}`);
    if (!img) {
      img = document.createElement('img');
      img.id = `sanctuary-bg-${key}`;
      img.className = `sanctuary-bg-img is-${key}`;
      img.alt = '';
      img.decoding = 'async';
      img.src = resolveAssetUrl(backdropUrl);
      const shaderCanvas = document.getElementById('sanctuary-shader-bg');
      world.insertBefore(img, shaderCanvas || world.firstChild);
    }
    const markProceduralFallback = () => {
      img.classList.add('is-missing');
      img.hidden = true;
      if (document.documentElement) {
        document.documentElement.dataset.sanctuaryFallback = 'procedural';
      }
    };
    if (img.complete && img.naturalWidth === 0) {
      markProceduralFallback();
    } else if (img.complete && img.naturalWidth > 0 && document.documentElement) {
      delete document.documentElement.dataset.sanctuaryFallback;
    }
    img.addEventListener('load', () => {
      img.classList.remove('is-missing');
      img.hidden = false;
      if (document.documentElement) {
        delete document.documentElement.dataset.sanctuaryFallback;
      }
    }, {once: true});
    img.addEventListener('error', markProceduralFallback, {once: true});
    mountedSceneImages[key] = img;
    return img;
  }

  function bindGlobalPointer() {
    if (globalPointerBound || isStandaloneOverlay()) return;
    globalPointerBound = true;
    window.addEventListener('pointermove', ev => {
      const vw = Math.max(1, window.innerWidth);
      const vh = Math.max(1, window.innerHeight);
      const nx = (ev.clientX / vw) * 2 - 1;
      const ny = (ev.clientY / vh) * 2 - 1;
      if (globalCompositor) globalCompositor.setPointer(nx, ny);
      if (globalSky) globalSky.setPointer(nx, ny, ev.clientX, ev.clientY);
    }, {passive: true});
    document.addEventListener('pointerleave', () => {
      if (globalCompositor) globalCompositor.setPointer(0, 0);
      if (globalSky) globalSky.clearPointer();
    });
    window.addEventListener('scroll', () => {
      if (globalSky) globalSky.invalidateSpotCache();
    }, {passive: true, capture: true});
  }

  function syncSceneButtons() {
    for (const btn of document.querySelectorAll('[data-sanctuary-scene-btn]')) {
      const active = btn.dataset.sanctuarySceneBtn === currentScenePref;
      btn.setAttribute('aria-pressed', String(active));
      btn.classList.toggle('is-active', active);
    }
  }

  function applySceneSelection(scenePref, announce = false) {
    const normalized = scenePref === 'auto' || SCENE_META[scenePref] ? scenePref : 'auto';
    currentScenePref = normalized;
    storageSet(STORAGE_SCENE_KEY, currentScenePref);
    currentActiveScene = resolveActiveScene(currentScenePref, currentFormId);
    document.documentElement.dataset.sanctuaryScene = currentScenePref;
    document.documentElement.dataset.activeScene = currentActiveScene;

    if (document.documentElement.dataset.stageCurtain !== 'reading') {
      ensureSceneImage(currentActiveScene);
    }
    if (globalCompositor) globalCompositor.setScene(currentActiveScene);
    syncSceneButtons();
    if (pipelinePanelOpen) renderPipelineDiagnostics();

    if (announce) {
      const meta = SCENE_META[currentActiveScene] || SCENE_META.knight;
      triggerPulse(meta.pulseTone || 'gold');
    }
  }

  function mountGlobalWorld() {
    if (worldMounted || isStandaloneOverlay()) return;
    const world = document.getElementById('sanctuary-world');
    if (!world) return;
    worldMounted = true;

    const shaderCanvas = document.getElementById('sanctuary-shader-bg');
    const skyCanvas = document.getElementById('sanctuary-global-sky');

    const skyOff = document.documentElement.dataset.glassSky === 'off';
    currentActiveScene = resolveActiveScene(currentScenePref, currentFormId);
    document.documentElement.dataset.sanctuaryScene = currentScenePref;
    document.documentElement.dataset.activeScene = currentActiveScene;

    if (document.documentElement.dataset.stageCurtain !== 'reading') {
      ensureSceneImage(currentActiveScene);
    }

    if (shaderCanvas) {
      globalCompositor = new SanctuaryOpticalCompositor(
        shaderCanvas,
        key => ensureSceneImage(key),
        currentActiveScene,
      );
      if (skyOff) globalCompositor.setEnabled(false);
    }
    if (skyCanvas) {
      globalSky = new SanctuarySkyCanvas(skyCanvas, {formId: currentFormId});
      if (skyOff) globalSky.setEnabled(false);
    }
    syncSceneButtons();
    bindGlobalPointer();
    window.requestAnimationFrame(() => {
      document.documentElement.dataset.sanctuaryReady = '1';
    });
  }

  function setSkyEnabled(enabled) {
    const on = Boolean(enabled);
    if (globalCompositor) globalCompositor.setEnabled(on);
    if (globalSky) globalSky.setEnabled(on);
  }

  function setCurtain(curtain) {
    const mode = curtain === 'reading' ? 'reading' : 'hero';
    if (mode === 'hero') {
      ensureSceneImage(currentActiveScene);
    }
    if (globalCompositor) globalCompositor.setCurtain(mode);
    if (globalSky) globalSky.setCurtain(mode);
  }

  function setWindowVisible(visible) {
    const shown = Boolean(visible);
    if (globalCompositor) globalCompositor.setWindowVisible(shown);
    if (globalSky) globalSky.setWindowVisible(shown);
    window.avalonComposerMascot?.setWindowVisible?.(shown);
    syncVisibility();
  }

  function syncVisibility() {
    if (loginRig?.syncVisibility) loginRig.syncVisibility();
    if (stageRig?.syncVisibility) stageRig.syncVisibility();
    if (orbitCanvas?.syncVisibility) orbitCanvas.syncVisibility();
    starRingCtrl?.syncVisibility?.();
  }

  function setColorScheme(scheme) {
    const next = scheme === 'light' ? 'light' : 'dark';
    if (globalSky) globalSky.setColorScheme(next);
    if (orbitCanvas) orbitCanvas.redraw();
    starRingCtrl?.redrawAll?.();
  }

  function triggerPulse(tone = 'gold') {
    if (isStandaloneOverlay() || reducedMotion.matches) return;
    const def = PULSE_COLORS[tone] || PULSE_COLORS.gold;
    if (globalSky) globalSky.triggerPulse(tone);
    if (globalCompositor) globalCompositor.triggerPulse(def.rgb);
    starRingCtrl?.triggerPulse?.();
  }

  function triggerNodePulse(nodeId = '', direction = 'inbound', count = 2) {
    starRingCtrl?.triggerNodePulse?.(nodeId, direction, count);
  }

  function syncStarRingWidgets(allAgents = lastOrbitAllAgents) {
    starRingCtrl?.syncStarRingWidgets?.(allAgents);
  }

  function openOrbit() {
    const layout = document.querySelector('.layout');
    if (layout && layout.dataset.drawer === 'nav') {
      layout.removeAttribute('data-drawer');
      const navScrim = document.getElementById('nav-scrim');
      if (navScrim) navScrim.hidden = true;
    }
    if (layout && layout.dataset.view === 'discussion' && layout.dataset.details === 'true' && isWideDockViewport()) {
      document.getElementById('close-details')?.click();
    }
    userCollapsedWideDock = false;
    setMode(isWideDockViewport() ? 'docked' : 'sanctuary', false);
    setSanctuaryTab('orbit', false);
  }

  function applyFormSelection(formId, announce = false, fromPet = false) {
    const def = getFormDef(formId);
    const theme = getFormTheme(def.id);
    currentFormId = def.id;
    storageSet(STORAGE_FORM_KEY, currentFormId);
    document.documentElement.dataset.sanctuaryForm = currentFormId;

    currentActiveScene = resolveActiveScene(currentScenePref, currentFormId);
    document.documentElement.dataset.activeScene = currentActiveScene;

    if (document.documentElement.dataset.stageCurtain !== 'reading') {
      ensureSceneImage(currentActiveScene);
    }
    if (loginRig) loginRig.setForm(currentFormId);
    if (stageRig) stageRig.setForm(currentFormId);
    if (globalSky) globalSky.setForm(currentFormId);
    if (globalCompositor) globalCompositor.setScene(currentActiveScene);
    if (!fromPet && window.avalonPet?.setForm) {
      try { window.avalonPet.setForm(currentFormId); } catch { /* ignore */ }
    }
    if (window.avalonComposerMascot?.setForm) {
      try { window.avalonComposerMascot.setForm(currentFormId, {fromStage: true}); } catch { /* ignore */ }
    }
    syncStarRingWidgets(lastOrbitAllAgents);

    for (const btn of formSwitchButtons) {
      const active = btn.dataset.form === currentFormId;
      btn.setAttribute('aria-pressed', String(active));
      btn.classList.toggle('is-active', active);
      if (btn.dataset.knightFirstFolded === '1') {
        btn.hidden = !active;
      }
    }
    for (const btn of document.querySelectorAll('[data-appearance-form]')) {
      const active = btn.dataset.appearanceForm === currentFormId;
      btn.setAttribute('aria-pressed', String(active));
      btn.classList.toggle('is-active', active);
      if (btn.dataset.knightFirstFolded === '1') {
        btn.hidden = !active;
      }
    }

    const orbNode = document.querySelector('#sanctuary-companion-orb .sanctuary-companion-orb-img');
    const presetKey = def.visualPreset || def.id || 'knight';
    if (orbNode && (def.avatar || def.asset)) {
      const nextOrb = createFallbackImg(def.avatar || def.asset, 'Saber', 'sanctuary-companion-orb-img', 36, 36, presetKey);
      orbNode.replaceWith(nextOrb);
    }

    const headOrb = document.querySelector('#sanctuary-stage .sanctuary-head-orb');
    if (headOrb) headOrb.dataset.form = presetKey;

    const loginMotto = document.getElementById('sanctuary-login-form-motto');
    if (loginMotto) loginMotto.textContent = `${def.name} · ${def.motto}`;

    const stageFormTitle = document.getElementById('sanctuary-form-title');
    if (stageFormTitle) stageFormTitle.textContent = `${def.name} Saber`;

    const stageFormMotto = document.getElementById('sanctuary-form-motto');
    if (stageFormMotto) stageFormMotto.textContent = def.motto;

    if (pipelinePanelOpen) renderPipelineDiagnostics();

    if (announce) {
      const pulseTone = theme.scene === 'poet'
        ? 'violet'
        : def.id === 'explorer'
          ? 'cyan'
          : 'gold';
      triggerPulse(pulseTone);
      const speech = document.getElementById('sanctuary-speech-text');
      if (speech) speech.textContent = def.greeting;
      const loginSpeech = document.getElementById('sanctuary-login-bubble');
      if (loginSpeech) loginSpeech.textContent = def.greeting;
    }
  }

  function populateFormSwitcherBar(bar, context) {
    if (!bar) return;
    const nodes = [];
    for (const form of getForms()) {
      const isCustom = Boolean(form.isCustom || customFormDefs.has(form.id));
      const isFoldedBuiltin = !isCustom && form.id !== 'knight';
      const active = form.id === currentFormId;
      const btn = el('button', '', 'sanctuary-form-pill' + (active ? ' is-active' : ''));
      btn.type = 'button';
      btn.dataset.form = form.id;
      btn.dataset.context = context;
      if (isFoldedBuiltin) {
        btn.dataset.knightFirstFolded = '1';
        if (!active) btn.hidden = true;
      }
      btn.setAttribute('aria-pressed', String(active));
      btn.title = `${form.name} (${form.en}) — ${form.motto}`;
      const dot = el('span', '', 'sanctuary-form-dot');
      dot.dataset.preset = form.visualPreset || form.id || 'knight';
      dot.setAttribute('aria-hidden', 'true');
      btn.append(dot, el('span', form.name, 'sanctuary-form-label'));
      btn.addEventListener('click', () => applyFormSelection(form.id, true));
      formSwitchButtons.add(btn);
      nodes.push(btn);
    }
    bar.replaceChildren(...nodes);
  }

  function buildFormSwitcher(context) {
    const bar = el('div', '', 'sanctuary-form-switcher');
    bar.dataset.context = context;
    bar.setAttribute('role', 'group');
    bar.setAttribute('aria-label', '切换 Saber 角色形态');
    populateFormSwitcherBar(bar, context);
    return bar;
  }

  function refreshFormSwitchers() {
    for (const btn of [...formSwitchButtons]) {
      if (!btn.isConnected) formSwitchButtons.delete(btn);
    }
    for (const bar of document.querySelectorAll('.sanctuary-form-switcher')) {
      populateFormSwitcherBar(bar, bar.dataset.context || 'stage');
    }
  }

  function attachGazeTracking(container, rig) {
    if (!container || container.dataset.gazeBound) return;
    container.dataset.gazeBound = '1';
    container.addEventListener('pointermove', ev => {
      const rect = container.getBoundingClientRect();
      if (!rect.width || !rect.height) return;
      const nx = ((ev.clientX - rect.left) / rect.width) * 2 - 1;
      const ny = ((ev.clientY - rect.top) / rect.height) * 2 - 1;
      if (rig) rig.setGaze(nx, ny);
    });
    container.addEventListener('pointerleave', () => {
      if (rig) rig.setGaze(0, 0);
    });
  }

  function mountLoginSanctuary() {
    if (loginMounted || isStandaloneOverlay()) return;
    const loginMain = document.getElementById('login');
    const heroHost = document.getElementById('saber-login-hero');
    if (!loginMain || !heroHost) return;
    loginMounted = true;

    const form = getFormDef(currentFormId);
    const hero = el('section', '', 'saber-login-hero sanctuary-login-card');
    hero.dataset.glassSpot = '1';
    hero.setAttribute('aria-label', 'Avalon 阿瓦隆星海理想乡与圣光骑士 Saber');

    const topBar = el('div', '', 'saber-hero-top');
    if (window.avalonSaber?.AvalonLogo) {
      topBar.append(window.avalonSaber.AvalonLogo({compact: false, showLedger: true}));
    }
    const actions = heroHost.querySelector?.('.login-util-actions');
    if (actions) topBar.append(actions);

    const showcase = el('div', '', 'sanctuary-login-showcase');
    const rigStage = el('div', '', 'sanctuary-login-rig-box');
    const rigCanvas = document.createElement('canvas');
    rigCanvas.id = 'sanctuary-login-rig';
    rigCanvas.className = 'sanctuary-rig-canvas is-hero';
    rigCanvas.width = 290;
    rigCanvas.height = 290;
    rigCanvas.setAttribute('role', 'img');
    rigCanvas.setAttribute('aria-label', '阿瓦隆星海理想乡 Saber 实时交互动画立绘');
    rigStage.append(rigCanvas);

    const companionTag = el('div', '', 'sanctuary-companion-badge');
    const pengImg = createFallbackImg('/brand/saber-penguin-companion.webp', '星冠企鹅伙伴', 'sanctuary-companion-img', 34, 34, 'companion');
    companionTag.append(pengImg, el('span', '星冠伙伴在线'));
    rigStage.append(companionTag);

    const headline = el('div', '', 'saber-hero-headline sanctuary-login-copy');
    const kicker = el('p', 'AVALON STARLIGHT SANCTUARY · 阿瓦隆星海理想乡', 'sanctuary-eyebrow');
    const h1 = el('h1', '看清交接，随时介入');
    const desc = el('p', '实时查看 Agent 之间的交接，进入接手 Agent 的执行窗口，补充信息、纠正方向。');
    h1.dataset.i18n = 'login.hero_title';
    desc.dataset.i18n = 'login.hero_desc';
    const bubble = el('p', form.greeting, 'sanctuary-speech-bubble');
    bubble.id = 'sanctuary-login-bubble';
    const motto = el('div', `${form.name} · ${form.motto}`, 'sanctuary-form-motto-line');
    motto.id = 'sanctuary-login-form-motto';
    headline.append(kicker, h1, desc, bubble, motto);

    showcase.append(rigStage, headline);

    const switcherWrap = el('div', '', 'sanctuary-login-switcher');
    switcherWrap.append(buildFormSwitcher('login'));

    const pillars = el('div', '', 'saber-pillar-grid');
    const items = [
      {key: 'handoff', title: '可见的任务交接', desc: '核对交付内容、保留项与下一步'},
      {key: 'steer', title: '执行中实时介入', desc: '补充或纠偏，查看接手方的收悉回执'},
      {key: 'discuss', title: '项目圆桌', desc: '多位成员讨论方案，再交给指定 Agent'},
      {key: 'gateway', title: '模型网关', desc: '管理模型路由与网关插件'},
    ];
    for (const item of items) {
      const card = el('div', '', 'saber-pillar-card');
      const label = el('strong', item.title);
      const detail = el('span', item.desc);
      label.dataset.i18n = 'login.' + item.key + '_title';
      detail.dataset.i18n = 'login.' + item.key + '_desc';
      card.append(label, detail);
      pillars.append(card);
    }

    hero.append(topBar, showcase, switcherWrap, pillars);
    heroHost.dataset.hydrated = '1';
    heroHost.replaceChildren(hero);
    window.avalonI18n?.applyI18n?.(hero);

    if (window.AvalonAvatarPipeline) {
      loginRig = window.AvalonAvatarPipeline.createAvatarRig(rigCanvas, {
        formId: currentFormId,
        state: 'collaborating',
        variant: 'hero',
      });
      rigCanvas.addEventListener('click', () => {
        loginRig.triggerMotion('greet');
        triggerPulse('gold');
        const current = getFormDef(currentFormId);
        bubble.textContent = current.greeting;
      });
    }
    attachGazeTracking(loginMain, loginRig);
  }

  function formatPipelineBadge(diag) {
    if (!diag) return '星辉动效 · 60fps';
    if (diag.rendererMode === 'live2d-cubism' || diag.rendererMode === 'spine-skeleton') {
      return '扩展动态模型 · 已激活';
    }
    return '星辉动效引擎 · 已就绪';
  }

  function renderPipelineDiagnostics() {
    const panel = document.getElementById('sanctuary-pipeline-panel');
    const badge = document.getElementById('sanctuary-pipeline-badge');
    const diag = stageRig ? stageRig.getDiagnostics() : null;
    if (badge) badge.textContent = formatPipelineBadge(diag);
    if (!panel) return;
    panel.hidden = !pipelinePanelOpen;
    if (!pipelinePanelOpen || !diag) return;

    const dl = el('dl', '', 'sanctuary-diag-dl');
    const compMode = globalCompositor && globalCompositor.isActive()
      ? (globalCompositor.hasActiveDepth() ? 'WebGL2 GLSL 3.00 · 2.5D 深度视差' : 'WebGL2 GLSL 3.00 · 解析深度回退')
      : 'Native Img + Canvas 2D';
    const sceneMeta = SCENE_META[currentActiveScene] || SCENE_META.knight;
    const rows = [
      ['当前动效模式', diag.rendererMode === 'layered-rig' ? '星辉动效引擎' : diag.rendererMode],
      ['活动渲染后端', diag.activeBackend],
      ['光学合成器', compMode],
      ['原画场景', `${sceneMeta.label} (${currentScenePref === 'auto' ? '跟随 Saber' : currentActiveScene})`],
      ['角色形态', `${getFormDef(currentFormId).name} (${currentFormId})`],
      ['扩展模型目录', '/brand/live2d/saber/'],
    ];
    for (const [k, v] of rows) {
      dl.append(el('dt', k), el('dd', String(v || '—')));
    }
    const probeBtn = el('button', '扫描本地扩展模型包', 'sanctuary-probe-btn');
    probeBtn.type = 'button';
    const note = el('p', '将自定义扩展模型放入本地 brand/live2d/saber/ 目录即可自动识别切换。', 'sanctuary-diag-note');
    probeBtn.addEventListener('click', async () => {
      probeBtn.disabled = true;
      probeBtn.textContent = '正在扫描本地扩展模型…';
      try {
        const res = stageRig ? await stageRig.probeExternalModels(true) : {loaded: false};
        note.textContent = res.loaded
          ? `已无缝切换至扩展动态模型 (${res.modelUrl})！`
          : '未发现外部扩展模型包，继续保持高质量星辉动效 60fps 运行。';
        renderPipelineDiagnostics();
      } finally {
        probeBtn.disabled = false;
        probeBtn.textContent = '扫描本地扩展模型包';
      }
    });
    panel.replaceChildren(dl, probeBtn, note);
  }

  function syncSanctuaryToggleBtn() {
    const toggleBtn = document.getElementById('sanctuary-toggle');
    if (!toggleBtn) return;
    const isDocked = sanctuaryMode === 'docked';
    const isOverlay = sanctuaryMode === 'sanctuary';
    const pressed = isOverlay || (isDocked && currentSanctuaryTab === 'commander');
    toggleBtn.setAttribute('aria-pressed', String(pressed));
    if (isDocked) {
      toggleBtn.title = currentSanctuaryTab === 'commander'
        ? '切回右侧星环与真实名录'
        : '切到右侧统筹指挥台';
    } else if (isOverlay) {
      toggleBtn.title = '收起 Saber 统筹指挥抽屉 (Esc)';
    } else {
      toggleBtn.title = isWideDockViewport()
        ? '展开右侧星环与统筹指挥栏'
        : '打开 Saber 统筹指挥与联邦星环抽屉';
    }
  }

  function setSanctuaryTab(nextTab, persist = true) {
    currentSanctuaryTab = nextTab === 'commander' ? 'commander' : 'orbit';
    if (persist) storageSet(STORAGE_TAB_KEY, currentSanctuaryTab);

    const isCommander = currentSanctuaryTab === 'commander';
    const tabCmd = document.getElementById('sanctuary-tab-commander');
    const tabOrbit = document.getElementById('sanctuary-tab-orbit');
    const paneCmd = document.getElementById('sanctuary-pane-commander');
    const paneOrbit = document.getElementById('sanctuary-pane-orbit');
    const stage = document.getElementById('sanctuary-stage');
    const layout = document.querySelector('.layout');

    if (stage) stage.dataset.sanctuaryTab = currentSanctuaryTab;
    if (layout) layout.dataset.sanctuaryTab = currentSanctuaryTab;

    if (tabCmd) {
      tabCmd.setAttribute('aria-selected', String(isCommander));
      tabCmd.removeAttribute('aria-pressed');
      tabCmd.tabIndex = isCommander ? 0 : -1;
      tabCmd.classList.toggle('is-active', isCommander);
    }
    if (tabOrbit) {
      tabOrbit.setAttribute('aria-selected', String(!isCommander));
      tabOrbit.removeAttribute('aria-pressed');
      tabOrbit.tabIndex = !isCommander ? 0 : -1;
      tabOrbit.classList.toggle('is-active', !isCommander);
    }
    if (paneCmd) paneCmd.hidden = !isCommander;
    if (paneOrbit) paneOrbit.hidden = isCommander;

    syncSanctuaryToggleBtn();
    window.AvalonAvatarPipeline?.syncAllVisibility?.();
    orbitCanvas?.syncVisibility?.();
    syncVisibility();
    window.AvalonSaberDirector?.evaluateNow?.();
    if (globalSky) globalSky.invalidateSpotCache();
    return currentSanctuaryTab;
  }

  function mountWorkspaceSanctuary(onNavigate) {
    if (onNavigate) navCallback = onNavigate;
    if (stageMounted || isStandaloneOverlay()) return;
    const host = document.getElementById('sanctuary-stage');
    if (!host) return;
    stageMounted = true;
    host.dataset.glassSpot = '1';

    const form = getFormDef(currentFormId);
    const content = el('div', '', 'sanctuary-stage-inner');

    const triggerGreet = () => {
      if (stageRig) {
        stageRig.triggerMotion('greet');
        stageRig.setLipSync(0.78);
        setTimeout(() => stageRig && stageRig.setLipSync(0), 680);
      }
      triggerPulse((SCENE_META[currentActiveScene] || SCENE_META.knight).pulseTone || 'gold');
    };

    const topBar = el('div', '', 'sanctuary-top-bar');
    const tabBar = el('div', '', 'segmented sanctuary-tabs');
    tabBar.id = 'sanctuary-tabs';
    tabBar.setAttribute('role', 'tablist');
    tabBar.setAttribute('aria-label', '右侧星环与统筹指挥切换');

    const tabOrbitBtn = el('button', '星环与形态', 'sanctuary-tab-btn');
    tabOrbitBtn.id = 'sanctuary-tab-orbit';
    tabOrbitBtn.type = 'button';
    tabOrbitBtn.setAttribute('role', 'tab');
    tabOrbitBtn.dataset.sanctuaryTab = 'orbit';
    tabOrbitBtn.setAttribute('aria-controls', 'sanctuary-pane-orbit');
    tabOrbitBtn.addEventListener('click', () => setSanctuaryTab('orbit', true));

    const tabCmdBtn = el('button', '统筹指挥', 'sanctuary-tab-btn');
    tabCmdBtn.id = 'sanctuary-tab-commander';
    tabCmdBtn.type = 'button';
    tabCmdBtn.setAttribute('role', 'tab');
    tabCmdBtn.dataset.sanctuaryTab = 'commander';
    tabCmdBtn.setAttribute('aria-controls', 'sanctuary-pane-commander');
    tabCmdBtn.addEventListener('click', () => setSanctuaryTab('commander', true));

    tabBar.append(tabOrbitBtn, tabCmdBtn);
    tabBar.addEventListener('keydown', ev => {
      if (ev.key === 'ArrowRight' || ev.key === 'ArrowLeft') {
        ev.preventDefault();
        const next = currentSanctuaryTab === 'commander' ? 'orbit' : 'commander';
        setSanctuaryTab(next, true);
        (next === 'orbit' ? tabOrbitBtn : tabCmdBtn).focus();
      }
    });

    const collapseBtn = el('button', '', 'sanctuary-collapse-btn');
    collapseBtn.type = 'button';
    collapseBtn.title = '收起右侧栏';
    collapseBtn.setAttribute('aria-label', '收起右侧栏');
    collapseBtn.append(svgIcon('icon-chevron', 'glyph sanctuary-collapse-glyph'));
    collapseBtn.addEventListener('click', () => {
      setMode('focus', false, {userAction: true});
    });
    topBar.append(tabBar, collapseBtn);

    const paneCommander = el('div', '', 'sanctuary-tab-pane is-commander');
    paneCommander.id = 'sanctuary-pane-commander';
    paneCommander.setAttribute('role', 'tabpanel');
    paneCommander.setAttribute('aria-labelledby', 'sanctuary-tab-commander');
    if (commanderCtrl) {
      paneCommander.append(
        commanderCtrl.buildCommanderBlock(),
        commanderCtrl.buildStandbyCard(),
        commanderCtrl.buildMeshOpsBlock(),
      );
    }

    const paneOrbit = el('div', '', 'sanctuary-tab-pane is-orbit');
    paneOrbit.id = 'sanctuary-pane-orbit';
    paneOrbit.setAttribute('role', 'tabpanel');
    paneOrbit.setAttribute('aria-labelledby', 'sanctuary-tab-orbit');

    const orbitSection = el('section', '', 'sanctuary-block sanctuary-orbit-block is-featured');
    const orbitHeroRow = el('div', '', 'sanctuary-orbit-hero-row');
    const orbitHeroId = el('div', '', 'sanctuary-orbit-hero-id');
    const orbBtn = el('button', '', 'sanctuary-head-orb');
    orbBtn.type = 'button';
    orbBtn.dataset.form = form.visualPreset || form.id || 'knight';
    orbBtn.title = '触发星环光波脉冲';
    orbBtn.setAttribute('aria-label', '触发星环光波脉冲');
    const orbCore = el('span', '', 'sanctuary-head-orb-core');
    orbCore.setAttribute('aria-hidden', 'true');
    orbBtn.append(orbCore);
    orbBtn.addEventListener('click', triggerGreet);

    const formTitle = el('strong', `${form.name} Saber`, 'sanctuary-slim-title');
    formTitle.id = 'sanctuary-form-title';
    const stateTag = el('span', '星环静候', 'sanctuary-state-tag');
    stateTag.id = 'sanctuary-state-tag';
    orbitHeroId.append(orbBtn, formTitle, stateTag);

    const orbitHeadRight = el('div', '', 'sanctuary-orbit-head-right');
    const orbitCount = el('span', '0/0', 'sanctuary-orbit-count');
    orbitCount.id = 'sanctuary-orbit-count';
    const orbitOverflowBtn = el('button', '清单', 'sanctuary-orbit-overflow');
    orbitOverflowBtn.type = 'button';
    orbitOverflowBtn.id = 'sanctuary-orbit-overflow';
    orbitOverflowBtn.setAttribute('aria-expanded', 'false');
    orbitOverflowBtn.setAttribute('aria-controls', 'sanctuary-orbit-roster');
    orbitOverflowBtn.title = '展开全部 Agent 清单';
    orbitHeadRight.append(orbitCount, orbitOverflowBtn);
    orbitHeroRow.append(orbitHeroId, orbitHeadRight);

    const orbitFilters = el('div', '', 'sanctuary-orbit-filters');
    orbitFilters.id = 'sanctuary-orbit-filters';
    orbitFilters.setAttribute('role', 'group');
    orbitFilters.setAttribute('aria-label', '按联邦节点筛选星图');
    orbitFilters.hidden = true;

    const orbitEl = document.createElement('canvas');
    orbitEl.id = 'sanctuary-orbit-canvas';
    orbitEl.className = 'sanctuary-orbit-canvas';
    orbitEl.width = 264;
    orbitEl.height = 150;
    orbitEl.setAttribute('aria-label', '星环在线 Agent 轨道分布图');
    orbitEl.title = '悬停查看节点详情，点击展开全员清单';

    const orbitRoster = el('div', '', 'sanctuary-orbit-roster');
    orbitRoster.id = 'sanctuary-orbit-roster';
    orbitRoster.hidden = true;
    orbitRoster.setAttribute('role', 'region');
    orbitRoster.setAttribute('aria-label', '全部 Agent 清单');

    orbitOverflowBtn.addEventListener('click', () => {
      setOrbitRosterOpen(!orbitRosterOpen);
    });
    orbitEl.addEventListener('click', ev => {
      if (orbitCanvas && typeof orbitCanvas.hitTestClientPoint === 'function'
          && Number.isFinite(ev?.clientX) && Number.isFinite(ev?.clientY)) {
        const hit = orbitCanvas.hitTestClientPoint(ev.clientX, ev.clientY);
        if (hit && hit.agent && !hit.agent.placeholder) {
          ev.stopPropagation();
          const targetNodeId = hit.agent.nodeId || getCommanderLocalNodeId() || 'local';
          starRingCtrl?.openNodePopover?.(targetNodeId, orbitEl, 'orbit');
          return;
        }
      }
      if (lastOrbitAgents.length > 0) {
        setOrbitRosterOpen(!orbitRosterOpen);
      } else if (typeof navCallback === 'function') {
        navCallback('agents');
      }
    });

    const formBar = el('div', '', 'sanctuary-orbit-form-bar');
    const manageMembersBtn = el('button', '管理成员', 'sanctuary-ghost-btn sanctuary-manage-compact');
    manageMembersBtn.id = 'sanctuary-manage-members-btn';
    manageMembersBtn.type = 'button';
    manageMembersBtn.hidden = !lastSnapshot?.me?.is_owner;
    manageMembersBtn.addEventListener('click', () => {
      if (window.avalonMemberManager?.openCreate) {
        window.avalonMemberManager.openCreate();
      } else if (typeof navCallback === 'function') {
        navCallback('grants');
      }
    });
    formBar.append(buildFormSwitcher('stage'), manageMembersBtn);

    orbitSection.append(orbitHeroRow, orbitFilters, orbitEl, orbitRoster, formBar);

    const metricStrip = el('div', '', 'sanctuary-telemetry-grid');
    metricStrip.id = 'sanctuary-telemetry-grid';

    const rosterSlot = el('div', '', 'right-dock-roster sanctuary-roster-slot');
    rosterSlot.id = 'right-dock-roster';
    const existingRoster = document.getElementById('v36-roster-panel');
    if (existingRoster) rosterSlot.append(existingRoster);

    paneOrbit.append(orbitSection, metricStrip, rosterSlot);

    content.append(topBar, paneOrbit, paneCommander);
    host.replaceChildren(content);
    window.avalonMeshOps?.updateSanctuaryOpsSummary?.();

    const OrbitCtor = getStarRingApi()?.AgentOrbitCanvas;
    if (typeof OrbitCtor === 'function') {
      orbitCanvas = new OrbitCtor(orbitEl);
      if (lastOrbitAgents.length) {
        orbitCanvas.setData(lastOrbitAgents, lastSnapshot.openRoundtables || 0);
        const online = lastOrbitAgents.filter(a => a.recent).length;
        orbitCount.textContent = `${online}/${lastOrbitAgents.length}`;
      }
    }
    commanderCtrl?.renderStatus?.();
    commanderCtrl?.renderRuns?.(true);
    commanderCtrl?.renderReply?.(commanderCtrl.getLastReply?.() || null);
    syncOrbitOverflowButton(lastOrbitAgents);
    renderOrbitRoster(lastOrbitAgents, true);

    const toggleBtn = document.getElementById('sanctuary-toggle');
    if (toggleBtn && !toggleBtn.dataset.bound) {
      toggleBtn.dataset.bound = '1';
      toggleBtn.addEventListener('click', () => {
        if (isWideDockViewport()) {
          const layout = document.querySelector('.layout');
          const detailsOpen = layout?.dataset?.view === 'discussion' && layout?.dataset?.details === 'true';
          if (sanctuaryMode === 'docked' && !detailsOpen) {
            const nextTab = currentSanctuaryTab === 'commander' ? 'orbit' : 'commander';
            setSanctuaryTab(nextTab, true);
            if (nextTab === 'commander') commanderCtrl?.focusInput?.();
          } else {
            if (detailsOpen) document.getElementById('close-details')?.click();
            userCollapsedWideDock = false;
            setMode('docked', false);
            if (detailsOpen) {
              setSanctuaryTab('commander', true);
              commanderCtrl?.focusInput?.();
            }
          }
        } else {
          setMode(sanctuaryMode === 'sanctuary' ? 'focus' : 'sanctuary', false);
        }
      });
    }
    const scrimBtn = document.getElementById('sanctuary-scrim');
    if (scrimBtn && !scrimBtn.dataset.bound) {
      scrimBtn.dataset.bound = '1';
      scrimBtn.addEventListener('click', () => setMode('focus', false));
    }

    starRingCtrl?.mountWidgets?.();
    for (const triggerId of ['sidebar-star-ring', 'right-dock-orbit-btn', 'hero-star-ring-stage', 'hero-star-ring-status-btn']) {
      const btn = document.getElementById(triggerId);
      if (btn && !btn.dataset.bound) {
        btn.dataset.bound = '1';
        btn.addEventListener('click', openOrbit);
      }
    }
    syncStarRingWidgets(lastOrbitAllAgents);

    setSanctuaryTab(currentSanctuaryTab, false);
    setMode(defaultSanctuaryMode(), false);
    if (!narrowResizeBound && typeof window.matchMedia === 'function') {
      narrowResizeBound = true;
      const narrowStageMedia = window.matchMedia('(max-width: 1120px)');
      const wideDockMedia = window.matchMedia('(min-width: 1220px)');
      let wasNarrow = narrowStageMedia.matches || (window.innerWidth > 0 && window.innerWidth <= 1120);
      let wasWide = isWideDockViewport();
      const handleViewportCross = () => {
        const isNarrow = narrowStageMedia.matches || (window.innerWidth > 0 && window.innerWidth <= 1120);
        const nowWide = isWideDockViewport();
        if (!wasNarrow && isNarrow && sanctuaryMode === 'sanctuary') {
          setMode('focus', false);
        } else if (wasWide && !nowWide && (sanctuaryMode === 'docked' || sanctuaryMode === 'sanctuary')) {
          setMode('focus', false);
        } else if (!wasWide && nowWide) {
          if (sanctuaryMode === 'sanctuary' || (sanctuaryMode === 'focus' && !userCollapsedWideDock)) {
            setMode('docked', false);
          }
        }
        wasNarrow = isNarrow;
        wasWide = nowWide;
      };
      if (typeof narrowStageMedia.addEventListener === 'function') {
        narrowStageMedia.addEventListener('change', ev => {
          if (ev.matches && sanctuaryMode === 'sanctuary') {
            setMode('focus', false);
          }
        });
      }
      if (typeof wideDockMedia.addEventListener === 'function') {
        wideDockMedia.addEventListener('change', handleViewportCross);
      }
      window.addEventListener('resize', handleViewportCross, {passive: true});
    }
    if (lastDerived) updateTelemetry(lastSnapshot, lastDerived);
  }

  function updateCommanderState(status = null, runs = null, options = null) {
    const res = commanderCtrl?.updateState?.(status, runs, options);
    if (res?.nodesChanged) {
      refreshOrbitView(lastSnapshot);
    }
  }

  function focusCommanderInput() {
    commanderCtrl?.focusInput?.();
  }

  function syncOrbitOverflowButton(agents = lastOrbitAgents) {
    const btn = document.getElementById('sanctuary-orbit-overflow');
    if (!btn) return;
    const total = agents.length;
    if (total > 36) {
      btn.textContent = `+${total - 36}`;
      btn.dataset.overflow = '1';
    } else {
      btn.textContent = '清单';
      btn.dataset.overflow = '0';
    }
    btn.setAttribute('aria-expanded', String(orbitRosterOpen));
    btn.classList.toggle('is-open', orbitRosterOpen);
    btn.title = orbitRosterOpen ? '收起全部 Agent 清单' : `展开全部 ${total} 位 Agent 清单`;
  }

  function renderOrbitNodeFilters(allAgents) {
    const host = document.getElementById('sanctuary-orbit-filters');
    if (!host) return;
    const groups = new Map();
    for (const ag of allAgents) {
      const nid = String(ag.nodeId || 'local');
      const lbl = String(ag.nodeLabel || (ag.isRemote ? nid : '本机'));
      const cur = groups.get(nid) || {id: nid, label: lbl, count: 0, isRemote: Boolean(ag.isRemote)};
      cur.count++;
      groups.set(nid, cur);
    }
    const entries = Array.from(groups.values());
    if (entries.length <= 1) {
      orbitNodeFilter = 'all';
      host.hidden = true;
      if (host.childElementCount > 0) host.replaceChildren();
      lastOrbitFilterSig = '';
      return;
    }
    if (orbitNodeFilter !== 'all' && !groups.has(orbitNodeFilter)) {
      orbitNodeFilter = 'all';
    }
    const sig = orbitNodeFilter + '\n' + entries.map(e => `${e.id}:${e.label}:${e.count}`).join('|');
    host.hidden = false;
    if (sig === lastOrbitFilterSig && host.childElementCount > 0) return;
    lastOrbitFilterSig = sig;

    const pills = [];
    const allBtn = el('button', `全部 (${allAgents.length})`, 'sanctuary-orbit-filter-pill' + (orbitNodeFilter === 'all' ? ' is-active' : ''));
    allBtn.type = 'button';
    allBtn.setAttribute('aria-pressed', String(orbitNodeFilter === 'all'));
    allBtn.addEventListener('click', () => {
      if (orbitNodeFilter === 'all') return;
      orbitNodeFilter = 'all';
      refreshOrbitView(lastSnapshot);
    });
    pills.push(allBtn);

    entries.sort((a, b) => Number(a.isRemote) - Number(b.isRemote) || a.label.localeCompare(b.label, 'zh-CN'));
    for (const grp of entries) {
      const active = orbitNodeFilter === grp.id;
      const btn = el('button', `${grp.label} (${grp.count})`, 'sanctuary-orbit-filter-pill' + (active ? ' is-active' : ''));
      btn.type = 'button';
      btn.setAttribute('aria-pressed', String(active));
      btn.addEventListener('click', () => {
        if (orbitNodeFilter === grp.id) return;
        orbitNodeFilter = grp.id;
        refreshOrbitView(lastSnapshot);
      });
      pills.push(btn);
    }
    host.replaceChildren(...pills);
  }

  function refreshOrbitView(snapshot = lastSnapshot) {
    const merged = mergeFederatedOrbitAgents(snapshot?.me?.members || [], getCommanderNodes(), getCommanderLocalNodeId());
    lastOrbitAllAgents = merged;
    renderOrbitNodeFilters(merged);
    const filtered = orbitNodeFilter === 'all'
      ? merged
      : merged.filter(a => String(a.nodeId || 'local') === orbitNodeFilter);
    lastOrbitAgents = filtered;
    const online = filtered.filter(a => a.recent).length;
    const orbitCount = document.getElementById('sanctuary-orbit-count');
    if (orbitCount) {
      orbitCount.textContent = `${online}/${filtered.length}`;
      orbitCount.title = `${online}/${filtered.length} 在线`;
    }
    syncOrbitOverflowButton(filtered);
    renderOrbitRoster(filtered);
    if (orbitCanvas) orbitCanvas.setData(filtered, snapshot?.openRoundtables || 0);
    syncStarRingWidgets(merged);
  }

  function buildOrbitRosterSig(agents) {
    return agents.map(a => [
      a.id || '',
      a.name || '',
      a.recent ? '1' : '0',
      a.location || '',
      a.grant_status || '',
      a.pairing_status || '',
      a.last_seen || '',
    ].join('\x1f')).join('\n');
  }

  function renderOrbitRoster(agents = lastOrbitAgents, force = false) {
    const roster = document.getElementById('sanctuary-orbit-roster');
    if (!roster) return;
    roster.hidden = !orbitRosterOpen;
    const sig = buildOrbitRosterSig(agents);
    if (!force && sig === lastOrbitRosterSig && roster.childElementCount > 0) return;
    lastOrbitRosterSig = sig;

    const nodes = [];
    if (agents.length === 0) {
      const emptyRow = el('div', '', 'sanctuary-orbit-roster-item is-empty');
      emptyRow.append(el('span', '暂未接入任何 Agent', 'sanctuary-orbit-meta'));
      nodes.push(emptyRow);
    } else {
      for (const agent of agents) {
        const online = Boolean(agent.recent);
        const displayName = String(agent.name || agent.id || '').trim();
        const metaText = formatAgentPresence(agent);
        const item = el('div', '', 'sanctuary-orbit-roster-item');
        item.dataset.agentId = String(agent.id || '');
        item.dataset.memberId = String(agent.id || '');
        item.title = metaText ? `${displayName} · ${metaText}` : displayName;

        const dot = el('span', '', `sanctuary-orbit-dot ${online ? 'is-online' : 'is-offline'}`);
        dot.setAttribute('aria-hidden', 'true');
        const nameSpan = el('span', displayName, 'sanctuary-orbit-name');
        const metaSpan = el('span', metaText, 'sanctuary-orbit-meta');

        item.append(dot, nameSpan, metaSpan);
        nodes.push(item);
      }
    }

    const foot = el('div', '', 'sanctuary-orbit-roster-foot');
    const grantsBtn = el('button', '管理授权', 'sanctuary-ghost-btn');
    grantsBtn.type = 'button';
    grantsBtn.addEventListener('click', () => {
      if (typeof navCallback === 'function') navCallback('grants');
    });
    const agentsBtn = el('button', 'Agent 生态', 'sanctuary-ghost-btn');
    agentsBtn.type = 'button';
    agentsBtn.addEventListener('click', () => {
      if (typeof navCallback === 'function') navCallback('agents');
    });
    foot.append(grantsBtn, agentsBtn);
    nodes.push(foot);

    roster.replaceChildren(...nodes);
  }

  function setOrbitRosterOpen(open) {
    orbitRosterOpen = Boolean(open);
    syncOrbitOverflowButton(lastOrbitAgents);
    renderOrbitRoster(lastOrbitAgents);
    if (globalSky) globalSky.invalidateSpotCache();
  }

  function setMode(nextMode, persist = false, opts = null) {
    const prevMode = sanctuaryMode;
    const wide = isWideDockViewport();
    if (nextMode === 'focus') {
      sanctuaryMode = 'focus';
      if (opts?.userAction && wide) userCollapsedWideDock = true;
    } else if (nextMode === 'docked') {
      sanctuaryMode = wide ? 'docked' : 'sanctuary';
    } else {
      sanctuaryMode = wide ? 'docked' : 'sanctuary';
    }
    if (sanctuaryMode === 'docked') userCollapsedWideDock = false;
    if (persist) storageSet(STORAGE_MODE_KEY, sanctuaryMode);

    const isDocked = sanctuaryMode === 'docked';
    const isOverlay = sanctuaryMode === 'sanctuary';
    const isVisible = isDocked || isOverlay;
    document.documentElement.dataset.sanctuaryMode = sanctuaryMode;

    const layout = document.querySelector('.layout');
    if (layout) {
      layout.dataset.sanctuary = sanctuaryMode;
      layout.dataset.sanctuaryTab = currentSanctuaryTab;
    }

    const stage = document.getElementById('sanctuary-stage');
    if (stage) {
      stage.hidden = !isVisible;
      stage.dataset.docked = isDocked ? '1' : '0';
      stage.dataset.sanctuaryTab = currentSanctuaryTab;
    }

    const scrim = document.getElementById('sanctuary-scrim');
    if (scrim) scrim.hidden = !isOverlay;

    syncSanctuaryToggleBtn();
    window.avalonPet?.setSanctuaryAutoHide?.(isOverlay);

    if (prevMode !== sanctuaryMode) {
      starRingCtrl?.closeNodePopover?.(false);
    }

    if (prevMode !== sanctuaryMode && stage) {
      if (isDocked) {
        window.avalonMeshOps?.updateSanctuaryOpsSummary?.();
      } else if (isOverlay) {
        const activeEl = document.activeElement;
        sanctuaryReturnFocusEl = (activeEl && activeEl !== document.body && typeof activeEl.focus === 'function')
          ? activeEl
          : document.getElementById('sanctuary-toggle');
        window.avalonMeshOps?.updateSanctuaryOpsSummary?.();
        window.requestAnimationFrame(() => {
          if (sanctuaryMode !== 'sanctuary' || !stage || stage.hidden) return;
          if (!stage.contains(document.activeElement)) {
            const closeBtn = stage.querySelector('.sanctuary-collapse-btn') || stage.querySelector('button:not(:disabled)');
            if (closeBtn && typeof closeBtn.focus === 'function') closeBtn.focus();
          }
        });
      } else if (prevMode === 'sanctuary' && sanctuaryReturnFocusEl && sanctuaryReturnFocusEl.isConnected !== false) {
        const ret = sanctuaryReturnFocusEl;
        sanctuaryReturnFocusEl = null;
        if (stage.contains(document.activeElement) && typeof ret.focus === 'function') {
          try { ret.focus(); } catch { /* ignore */ }
        }
      }
    }

    syncVisibility();
    window.AvalonSaberDirector?.evaluateNow?.();
    if (globalSky) globalSky.invalidateSpotCache();
  }

  function renderTelemetryStrip(snapshot) {
    const grid = document.getElementById('sanctuary-telemetry-grid');
    if (!grid) return;
    const agents = mergeFederatedOrbitAgents(snapshot.me?.members || [], getCommanderNodes(), getCommanderLocalNodeId());
    const online = agents.filter(m => m.recent).length;
    const rtOpen = Number(snapshot.openRoundtables || 0);
    const allowWarn = Number(snapshot.allowanceWarnings || 0);
    const sseLive = Boolean(snapshot.sseConnected);

    const cells = [
      {label: '在线', value: `${online}/${agents.length}`, title: `在线成员 ${online}/${agents.length}`, view: 'agents', tone: online > 0 ? 'good' : 'muted'},
      {label: '圆桌', value: String(rtOpen), title: `活跃圆桌 ${rtOpen}`, view: 'roundtable', tone: rtOpen > 0 ? 'active' : 'muted'},
      {label: '配额', value: allowWarn > 0 ? `${allowWarn}告警` : '充裕', title: allowWarn > 0 ? `配额告警：${allowWarn} 项提醒` : '订阅配额充裕', view: 'allowances', tone: allowWarn > 0 ? 'warn' : 'good'},
      {label: '总线', value: sseLive ? 'SSE' : '轮询', title: sseLive ? '实时总线：SSE 实时连接' : '实时总线：轮询同步', view: 'activity', tone: sseLive ? 'good' : 'muted'},
    ];

    grid.replaceChildren(...cells.map(c => {
      const btn = el('button', '', `sanctuary-tele-card tone-${c.tone}`);
      btn.type = 'button';
      btn.title = c.title;
      btn.setAttribute('aria-label', `${c.title}`);
      btn.append(el('span', c.label, 'sanctuary-tele-label'), el('strong', c.value, 'sanctuary-tele-val'));
      btn.addEventListener('click', () => {
        if (typeof navCallback === 'function') navCallback(c.view);
      });
      return btn;
    }));
  }

  function updateTelemetry(snapshot = {}, derived = null) {
    lastSnapshot = snapshot || {};
    if (derived) lastDerived = derived;
    const stateId = derived?.id || 'idle';
    syncCustomFormsFromSnapshot(lastSnapshot);
    const manageBtn = document.getElementById('sanctuary-manage-members-btn');
    if (manageBtn) manageBtn.hidden = !lastSnapshot?.me?.is_owner;

    if (stageRig) stageRig.setState(stateId);
    if (loginRig) loginRig.setState(stateId === 'error' ? 'warning' : 'collaborating');

    const stateTag = document.getElementById('sanctuary-state-tag');
    if (stateTag && derived) {
      stateTag.textContent = derived.label;
      stateTag.dataset.tone = derived.tone || 'neutral';
    }

    const speech = document.getElementById('sanctuary-speech-text');
    if (speech && derived?.detail) {
      speech.textContent = derived.detail;
    }

    const cta = document.getElementById('sanctuary-speech-cta');
    if (cta && derived) {
      const map = {
        desk: '前往个人调度台',
        roundtable: '进入 N 方圆桌',
        allowances: '查看订阅额度',
        agents: '查看 Agent 生态',
        gateway: '检查模型网关',
        grants: '查看成员授权',
        discussion: '查看讨论原帖',
      };
      cta.textContent = map[derived.actionView] || '打开圆桌与交接';
    }

    refreshOrbitView(snapshot);
    renderTelemetryStrip(snapshot);
    window.avalonComposerMascot?.setTelemetry?.(snapshot, derived);
  }

  function suggestFormForView(viewName) {
    const stage = document.getElementById('sanctuary-stage');
    if (stage) stage.dataset.activeView = viewName || '';
    if (globalSky) globalSky.invalidateSpotCache();
  }

  window.avalonSanctuary = {
    mountGlobalWorld,
    mountLoginSanctuary,
    mountWorkspaceSanctuary,
    setMode,
    getMode: () => sanctuaryMode,
    setTab: setSanctuaryTab,
    getTab: () => currentSanctuaryTab,
    openOrbit,
    setForm: (formId, opts = {}) => applyFormSelection(formId, opts.announce !== false, Boolean(opts.fromPet)),
    getForm: () => currentFormId,
    getForms: () => getForms(),
    setScene: scenePref => applySceneSelection(scenePref, true),
    getScenePref: () => currentScenePref,
    getActiveScene: () => currentActiveScene,
    setCurtain,
    setColorScheme,
    setWindowVisible,
    syncVisibility,
    getCompositorState: () => (globalCompositor ? globalCompositor.getState() : null),
    getOrbitState: () => ({
      ...(orbitCanvas ? orbitCanvas.getLayoutState() : {
        mode: 'empty',
        total: lastOrbitAgents.length,
        online: lastOrbitAgents.filter(a => a.recent).length,
        innerCount: 0,
        middleCount: 0,
        outerCount: 0,
        haloCount: 0,
        ring3Count: 0,
        capacity: 36,
        overflowCount: Math.max(0, lastOrbitAgents.length - 36),
        hoveredId: null,
      }),
      rosterOpen: orbitRosterOpen,
      nodeFilter: orbitNodeFilter,
      totalFleet: lastOrbitAllAgents.length,
    }),
    triggerPulse,
    triggerNodePulse,
    resolveRttStyle,
    extractNodeRttMs,
    openNodePopover: (nodeIdOrObj, anchorEl = null, variant = 'hero') => (
      starRingCtrl ? starRingCtrl.openNodePopover(nodeIdOrObj, anchorEl, variant) : null
    ),
    closeNodePopover: (restoreFocus = false) => starRingCtrl?.closeNodePopover?.(restoreFocus),
    getActiveNodePopover: () => (starRingCtrl ? starRingCtrl.getActiveNodePopover() : ''),
    getStarRingNodes: (variant = 'hero') => (starRingCtrl ? starRingCtrl.getStarRingNodes(variant) : []),
    hitTestStarRing: (x, y, variant = 'hero') => (starRingCtrl ? starRingCtrl.hitTestStarRing(x, y, variant) : null),
    setSkyEnabled,
    invalidateSpotCache: () => globalSky && globalSky.invalidateSpotCache(),
    updateTelemetry,
    updateCommanderState,
    focusCommanderInput,
    getCommanderState: () => (commanderCtrl ? commanderCtrl.getState() : {
      enabled: false, status: null, runs: [], memoryOpen: false, memoriesCount: 0,
    }),
    suggestFormForView,
    refreshAssets: async () => {
      if (typeof window.AvalonAssetManifest?.refresh === 'function') {
        await window.AvalonAssetManifest.refresh();
      }
      let anySceneChanged = false;
      for (const key of Object.keys(mountedSceneImages)) {
        const img = mountedSceneImages[key];
        const expectedSrc = SCENE_META[key] ? resolveAssetUrl(SCENE_META[key].backdropUrl) : '';
        if (img?.classList?.contains('is-missing') || (expectedSrc && img?.getAttribute?.('src') !== expectedSrc)) {
          img?.remove?.();
          delete mountedSceneImages[key];
          anySceneChanged = true;
        }
      }
      if (document.documentElement.dataset.stageCurtain !== 'reading') {
        ensureSceneImage(currentActiveScene);
      }
      if (globalCompositor?.retryScenes) globalCompositor.retryScenes(anySceneChanged);
      applyFormSelection(currentFormId, false, true);
      refreshFormSwitchers();
      window.avalonComposerMascot?.refreshAssets?.();
    },
    getDiagnostics: () => (stageRig ? stageRig.getDiagnostics() : loginRig ? loginRig.getDiagnostics() : null),
  };

  function boot() {
    mountGlobalWorld();
    mountLoginSanctuary();
    mountWorkspaceSanctuary();
  }

  if (document.readyState === 'complete') {
    boot();
  } else {
    document.addEventListener('DOMContentLoaded', boot, {once: true});
  }
})();
