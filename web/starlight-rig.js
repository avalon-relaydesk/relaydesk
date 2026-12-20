'use strict';

/* Avalon 2.5D Starlight Rig Engine (web/starlight-rig.js)
 * Pure JS + WebGL2 (GLSL ES 3.00, Premultiplied Alpha) + Shared-Skeleton Canvas 2D Backend.
 * Zero WASM, zero external CDN, zero inline styles, zero innerHTML, zero UI emojis.
 *
 * Features:
 *   - Loads /rig/saber-knight-rig.json + 3 transparent WebP atlases (knight rig, 4 poses, penguin rig)
 *   - Strict global WebGL2 budget governor: max 1 active 2.5D WebGL2 context (total page <= 2)
 *   - Subdivided soft-body mesh deformation with 2nd-order damped springs (ahoge, ribbon_tails,
 *     silver hair tips, starlight cape hem, skirt) while locking face features & roots at weight 0
 *   - 4-tier phase-shifted breathing + +/-10deg pseudo-3D Z-depth parallax head turn
 *   - Pixel-accurate 5-layer facial stack matching 4A audit simulation:
 *       z=10 ribbon_tails -> z=20 body_base (L1 Clean Face) -> z=28 blush ->
 *       z=30/31 L2 sclera-clipped L3 iris + lagged sparkle + curved blink & crease-trimmed L4 lash ->
 *       z=34 L4 mouth_0..5 (45ms crossfade + jaw dip) -> z=40 L5 front_bangs_overlay ->
 *       z=42 translucent brows -> z=45 ahoge
 *   - 6 expressions (calm / happy / focused / surprised / thinking / angry + sad alias)
 *   - 5 poses (idle / wave / read / sword / sleep) with 240ms 3-stage starlight spring transitions
 *   - Articulated star-crown penguin companion sub-rig with bidirectional hit zones & pose sync
 *   - Deterministic inspection hooks (gaze/blink/mouth overrides, 120ms pat/pose-transition freeze)
 */
(() => {
  const RIG_JSON_URL = '/rig/saber-knight-rig.json';
  const ASSET_MANIFEST_URL = '/brand/asset-manifest.json';
  const MIN_ATLAS_DIMENSION = 512;
  const EXPRESSIONS = Object.freeze(['calm', 'happy', 'focused', 'surprised', 'thinking', 'angry']);
  const POSES = Object.freeze(['idle', 'wave', 'read', 'sword', 'sleep', 'leap', 'command', 'note', 'guard']);
  const MAX_RIG_WEBGL2_CONTEXTS = 1;
  const MAX_PAGE_WEBGL2_CONTEXTS = 2;

  const EXPRESSION_PRESETS = Object.freeze({
    calm: Object.freeze({
      brow: 'brow_normal', browDy: 0, mouth: 0, smileEyes: 0,
      minBlink: 0, blush: 0.20, sparkle: 0.08, irisScale: 1.0,
      gazeBiasX: 0, gazeBiasY: 0, breathBoost: 1.0, ahogeFreq: 0,
      thinkingDots: 0,
    }),
    happy: Object.freeze({
      brow: 'brow_happy', browDy: -2.5, mouth: 4, smileEyes: 1,
      minBlink: 0, blush: 0.80, sparkle: 0.22, irisScale: 1.0,
      gazeBiasX: 0, gazeBiasY: -0.05, breathBoost: 1.32, ahogeFreq: 0,
      thinkingDots: 0,
    }),
    focused: Object.freeze({
      brow: 'brow_normal', browDy: 3.2, mouth: 5, smileEyes: 0,
      minBlink: 0.18, blush: 0.12, sparkle: 0.16, irisScale: 0.98,
      gazeBiasX: 0, gazeBiasY: 0.02, breathBoost: 0.88, ahogeFreq: 0,
      thinkingDots: 0,
    }),
    surprised: Object.freeze({
      brow: 'brow_happy', browDy: -5.5, mouth: 3, smileEyes: 0,
      minBlink: 0, blush: 0.36, sparkle: 0.86, irisScale: 1.05,
      gazeBiasX: 0, gazeBiasY: -0.08, breathBoost: 1.15, ahogeFreq: 0,
      thinkingDots: 0,
    }),
    thinking: Object.freeze({
      brow: 'brow_sad', browDy: -1.5, mouth: 1, smileEyes: 0,
      minBlink: 0.06, blush: 0.16, sparkle: 0.64, irisScale: 1.0,
      gazeBiasX: 0.72, gazeBiasY: -0.38, breathBoost: 0.92, ahogeFreq: 0,
      thinkingDots: 1,
    }),
    angry: Object.freeze({
      brow: 'brow_angry', browDy: 2.0, mouth: 5, smileEyes: 0,
      minBlink: 0.15, blush: 0.58, sparkle: 0.18, irisScale: 0.98,
      gazeBiasX: 0, gazeBiasY: 0.05, breathBoost: 1.25, ahogeFreq: 18.0,
      thinkingDots: 0,
    }),
    sad: Object.freeze({
      brow: 'brow_sad', browDy: 2.6, mouth: 5, smileEyes: 0,
      minBlink: 0.22, blush: 0.12, sparkle: 0.32, irisScale: 1.0,
      gazeBiasX: -0.10, gazeBiasY: 0.28, breathBoost: 0.82, ahogeFreq: 0,
      thinkingDots: 0,
    }),
  });

  const reducedMotionQuery = typeof window.matchMedia === 'function'
    ? window.matchMedia('(prefers-reduced-motion: reduce)')
    : {matches: false};

  function clamp(v, lo, hi) {
    return v < lo ? lo : (v > hi ? hi : v);
  }

  function lerp(a, b, t) {
    return a + (b - a) * t;
  }

  function smoothstep(edge0, edge1, x) {
    const t = clamp((x - edge0) / Math.max(1e-6, edge1 - edge0), 0, 1);
    return t * t * (3 - 2 * t);
  }

  function resolveAssetUrl(rawUrl) {
    if (typeof rawUrl !== 'string' || !rawUrl) return '';
    if (typeof window.AvalonAssetUrl === 'function') return window.AvalonAssetUrl(rawUrl);
    if (typeof window.AvalonAssetManifest?.versionedUrl === 'function') {
      return window.AvalonAssetManifest.versionedUrl(rawUrl);
    }
    return rawUrl;
  }

  /* ==========================================================================
   * 1. Global WebGL2 Context Budget Governor (<= 1 rig ctx, <= 2 total page)
   * ========================================================================== */
  const glSlotManager = {
    owner: null,

    getHostBackgroundCount() {
      try {
        const comp = window.avalonSanctuary?.getCompositorState?.();
        if (comp && comp.active) return 1;
      } catch { /* ignore */ }
      const bgCanvas = document.getElementById('sanctuary-shader-bg');
      if (bgCanvas && !bgCanvas.hidden && bgCanvas.isConnected) {
        return 1;
      }
      return 0;
    },

    getRigCount() {
      return this.owner && this.owner._hasLiveWebGL2() ? 1 : 0;
    },

    getTotalActiveCount() {
      return Math.min(MAX_PAGE_WEBGL2_CONTEXTS, this.getHostBackgroundCount() + this.getRigCount());
    },

    canAcquire(instance, priority) {
      if (!instance) return false;
      if (this.owner === instance) return true;
      if (!this.owner || this.owner.destroyed) return true;
      if (!this.owner._isEffectivelyVisible()) return true;
      return priority > (this.owner.priority || 0);
    },

    acquire(instance, priority) {
      if (!this.canAcquire(instance, priority)) return false;
      if (this.owner && this.owner !== instance) {
        this.owner._yieldWebGL2Slot();
      }
      this.owner = instance;
      return true;
    },

    release(instance) {
      if (this.owner === instance) {
        this.owner = null;
      }
    },
  };

  /* ==========================================================================
   * 2. Shared Rig Spec + 3 WebP Atlases Cache (Zero Duplicate Fetches)
   * ========================================================================== */
  const activeRigControllers = new Set();
  const activePeekingFaces = new Set();
  let manifestModeProbePromise = null;

  const resourceState = {
    promise: null,
    facePromise: null,
    ready: false,
    faceReady: false,
    minimalDegraded: false,
    error: null,
    spec: null,
    images: {
      knight_rig: null,
      knight_poses: null,
      actions: null,
      penguin_rig: null,
    },
    listeners: new Set(),
    faceListeners: new Set(),
  };

  function isMinimalBrandAssetsMode() {
    try {
      if (document?.documentElement?.dataset?.brandAssetsMode === 'minimal') return true;
    } catch { /* ignore */ }
    try {
      if (window.__AVALON_BRAND_ASSETS_MODE__ === 'minimal') return true;
    } catch { /* ignore */ }
    try {
      const manifest = window.AvalonAssetManifest?.getManifest?.();
      if (manifest && manifest.brand_assets_mode === 'minimal') return true;
    } catch { /* ignore */ }
    return Boolean(resourceState.minimalDegraded);
  }

  function isValidAtlasImage(img, minWidth = MIN_ATLAS_DIMENSION) {
    if (!img) return false;
    const w = Number(img.naturalWidth || 0);
    const h = Number(img.naturalHeight || 0);
    return w >= minWidth && h > 0;
  }

  function enterMinimalDegradedMode() {
    resourceState.minimalDegraded = true;
    resourceState.ready = false;
    resourceState.faceReady = false;
    resourceState.error = null;
    resourceState.spec = null;
    resourceState.images.knight_rig = null;
    resourceState.images.knight_poses = null;
    resourceState.images.actions = null;
    resourceState.images.penguin_rig = null;
    for (const ctrl of activeRigControllers) {
      try { ctrl._degradeForMinimalMode(); } catch { /* ignore */ }
    }
    for (const face of activePeekingFaces) {
      try { face._degradeForMinimalMode(); } catch { /* ignore */ }
    }
    return resourceState;
  }

  async function resolveMinimalBrandAssetsMode(forceRefresh = false) {
    if (isMinimalBrandAssetsMode()) return true;
    let manifestChecked = false;
    try {
      if (window.AvalonAssetManifest?.ready) {
        const res = await window.AvalonAssetManifest.ready();
        const manifest = res?.manifest || window.AvalonAssetManifest?.getManifest?.();
        if (manifest && typeof manifest === 'object') {
          manifestChecked = true;
          if (manifest.brand_assets_mode === 'minimal') return true;
          if ('brand_assets_mode' in manifest) return false;
        }
      }
    } catch { /* ignore */ }
    if (isMinimalBrandAssetsMode()) return true;
    if (manifestChecked && !forceRefresh) return false;
    if (!manifestModeProbePromise || forceRefresh) {
      manifestModeProbePromise = (async () => {
        if (typeof fetch !== 'function') return false;
        try {
          const res = await fetch(ASSET_MANIFEST_URL, {credentials: 'same-origin', cache: 'no-store'});
          if (!res || !res.ok) return false;
          const doc = await res.json();
          return Boolean(doc && typeof doc === 'object' && doc.brand_assets_mode === 'minimal');
        } catch {
          return false;
        }
      })();
    }
    return await manifestModeProbePromise;
  }

  function resolvePoseSpec(spec, poseKey) {
    if (!spec || !poseKey || poseKey === 'idle') return null;
    return spec.poses?.[poseKey] || spec.sprites?.[poseKey] || null;
  }

  function resolvePoseAtlasKey(pSp) {
    if (!pSp) return 'knight_poses';
    if (pSp.atlas === 'actions') return 'actions';
    return pSp.atlas || 'knight_poses';
  }

  function loadImageAsset(url) {
    return new Promise((resolve, reject) => {
      if (typeof Image !== 'function') {
        reject(new Error('Image constructor unavailable'));
        return;
      }
      const img = new Image();
      img.decoding = 'async';
      img.onload = () => resolve(img);
      img.onerror = () => reject(new Error(`Failed to load atlas: ${url}`));
      img.src = resolveAssetUrl(url);
    });
  }

  function loadPeekingResources(forceRefresh = false) {
    if (resourceState.facePromise && !forceRefresh) {
      return resourceState.facePromise;
    }
    if (forceRefresh) {
      resourceState.faceReady = false;
      resourceState.minimalDegraded = false;
      manifestModeProbePromise = null;
      resourceState.error = null;
    }
    resourceState.facePromise = (async () => {
      try {
        if (await resolveMinimalBrandAssetsMode(forceRefresh)) {
          return enterMinimalDegradedMode();
        }
        const res = await fetch(RIG_JSON_URL, {credentials: 'same-origin', cache: 'no-store'});
        if (!res.ok) throw new Error(`Rig JSON fetch failed (${res.status})`);
        const spec = await res.json();
        if (isMinimalBrandAssetsMode()) {
          return enterMinimalDegradedMode();
        }
        const atlases = spec?.atlases || {};
        const knightRigImg = await loadImageAsset(
          atlases.knight_rig?.web_url || '/brand/saber-knight-rig-atlas.webp',
        );
        if (isMinimalBrandAssetsMode() || !isValidAtlasImage(knightRigImg, MIN_ATLAS_DIMENSION)) {
          return enterMinimalDegradedMode();
        }
        resourceState.spec = spec;
        resourceState.images.knight_rig = knightRigImg;
        resourceState.faceReady = true;
        resourceState.error = null;
        for (const fn of resourceState.faceListeners) {
          try { fn(resourceState); } catch { /* ignore */ }
        }
        return resourceState;
      } catch (err) {
        resourceState.error = err;
        resourceState.faceReady = false;
        return resourceState;
      }
    })();
    return resourceState.facePromise;
  }

  function loadRigResources(forceRefresh = false) {
    if (resourceState.promise && !forceRefresh) {
      return resourceState.promise;
    }
    if (forceRefresh) {
      resourceState.ready = false;
      resourceState.minimalDegraded = false;
      manifestModeProbePromise = null;
      resourceState.error = null;
    }
    resourceState.promise = (async () => {
      try {
        if (await resolveMinimalBrandAssetsMode(forceRefresh)) {
          return enterMinimalDegradedMode();
        }
        await loadPeekingResources(forceRefresh);
        if (resourceState.minimalDegraded || isMinimalBrandAssetsMode()) {
          return enterMinimalDegradedMode();
        }
        const spec = resourceState.spec;
        if (!spec || !isValidAtlasImage(resourceState.images.knight_rig, MIN_ATLAS_DIMENSION)) {
          throw resourceState.error || new Error('Failed to load knight rig spec/atlas');
        }
        const atlases = spec.atlases || {};
        const actionsUrl = atlases.actions?.web_url || '/brand/saber-knight-actions-atlas.webp';
        const [knightPosesImg, penguinRigImg, actionsImg] = await Promise.all([
          loadImageAsset(atlases.knight_poses?.web_url || '/brand/saber-knight-poses-atlas.webp'),
          loadImageAsset(atlases.penguin_rig?.web_url || '/brand/saber-penguin-rig-atlas.webp'),
          loadImageAsset(actionsUrl).catch(() => null),
        ]);
        if (
          isMinimalBrandAssetsMode()
          || !isValidAtlasImage(knightPosesImg, MIN_ATLAS_DIMENSION)
          || !isValidAtlasImage(penguinRigImg, MIN_ATLAS_DIMENSION)
        ) {
          return enterMinimalDegradedMode();
        }
        const validActionsImg = isValidAtlasImage(actionsImg, MIN_ATLAS_DIMENSION) ? actionsImg : null;
        resourceState.images.knight_poses = knightPosesImg;
        resourceState.images.actions = validActionsImg;
        resourceState.images.penguin_rig = penguinRigImg;
        resourceState.ready = true;
        resourceState.error = null;
        for (const fn of resourceState.listeners) {
          try { fn(resourceState); } catch { /* ignore */ }
        }
        return resourceState;
      } catch (err) {
        resourceState.error = err;
        resourceState.ready = false;
        return resourceState;
      }
    })();
    return resourceState.promise;
  }

  /* ==========================================================================
   * 3. 2nd-Order Damped Spring Solver
   * ========================================================================== */
  class Spring1D {
    constructor(stiffness, damping, initial = 0) {
      this.stiffness = stiffness;
      this.damping = damping;
      this.pos = initial;
      this.vel = 0;
    }

    impulse(dv) {
      this.vel += dv;
    }

    step(target, dt) {
      const safeDt = clamp(dt, 0, 0.05);
      if (safeDt <= 0) return this.pos;
      const subSteps = safeDt > 0.022 ? 2 : 1;
      const h = safeDt / subSteps;
      for (let i = 0; i < subSteps; i++) {
        const acc = this.stiffness * (target - this.pos) - this.damping * this.vel;
        this.vel += acc * h;
        this.pos += this.vel * h;
      }
      return this.pos;
    }

    reset(val = 0) {
      this.pos = val;
      this.vel = 0;
    }
  }

  /* ==========================================================================
   * 4. Shared Kinematics, 4-Tier Breathing & 240ms 3-Stage Pose Transitions
   * ========================================================================== */
  function computePoseTransitionKinematics(trans, nowMs) {
    if (!trans) {
      return {
        active: false,
        progress: 1,
        drawPose: null,
        scaleX: 1,
        scaleY: 1,
        dy: 0,
        ringAlpha: 0,
        ringRadius: 0,
        ringSweep: 0,
        flashAlpha: 0,
      };
    }
    const elapsed = clamp(nowMs - trans.startedAt, 0, trans.durationMs);
    const tMs = elapsed;
    const dur = Math.max(60, Number(trans.durationMs) || 240);
    const s1End = dur * (85 / 240);
    const swapAt = dur * (108 / 240);
    const s2End = dur * (135 / 240);
    let scaleX = 1;
    let scaleY = 1;
    let dy = 0;
    let drawPose = trans.fromPose;
    let ringAlpha = 0;
    let ringRadius = 110;
    let ringSweep = 0;
    let flashAlpha = 0;

    const isAirborneSwap = trans.fromPose === 'leap' || trans.toPose === 'leap';
    const dyGain = isAirborneSwap ? 1.0 : 0.0;
    const sqGain = isAirborneSwap ? 1.0 : 0.62;

    if (tMs <= s1End) {
      // Stage 1: subtle grounded anticipation + starlight ring ignition (0.0px vertical drift for grounded swaps!)
      const u = smoothstep(0, s1End, tMs);
      scaleX = lerp(1.0, 1.0 + 0.042 * sqGain, u);
      scaleY = lerp(1.0, 1.0 - 0.045 * sqGain, u);
      dy = lerp(0, 4.5 * dyGain, u);
      drawPose = trans.fromPose;
      ringAlpha = u * 0.92;
      ringRadius = lerp(110, 275, u);
      ringSweep = u * 1.4;
      flashAlpha = smoothstep(s1End * 0.53, s1End, tMs) * 0.45;
    } else if (tMs <= s2End) {
      // Stage 2: soft swap peak wrapped in gold-blue star ring
      const u = (tMs - s1End) / Math.max(1, s2End - s1End);
      const peak = Math.sin(u * Math.PI);
      scaleX = lerp(1.0 + 0.042 * sqGain, 1.0 - 0.032 * sqGain, u);
      scaleY = lerp(1.0 - 0.045 * sqGain, 1.0 + 0.042 * sqGain, u);
      dy = lerp(4.5 * dyGain, -5.5 * dyGain, u);
      drawPose = tMs < swapAt ? trans.fromPose : trans.toPose;
      ringAlpha = 0.95;
      ringRadius = lerp(275, 340, u);
      ringSweep = 1.4 + u * 1.5;
      flashAlpha = 0.45 + peak * 0.42;
    } else {
      // Stage 3: smooth grounded settle + damped decay
      const u = clamp((tMs - s2End) / Math.max(1, dur - s2End), 0, 1);
      const decay = Math.exp(-4.5 * u);
      const osc = Math.cos(u * Math.PI * 1.55);
      scaleX = 1.0 - 0.032 * sqGain * osc * decay;
      scaleY = 1.0 + 0.038 * sqGain * osc * decay;
      dy = -5.2 * dyGain * osc * decay;
      drawPose = trans.toPose;
      ringAlpha = (1 - u) * 0.88;
      ringRadius = lerp(340, 420, u);
      ringSweep = 2.9 + u * 1.6;
      flashAlpha = Math.max(0, (1 - u * 2.2) * 0.45);
    }

    return {
      active: elapsed < dur,
      progress: elapsed / dur,
      elapsedMs: elapsed,
      drawPose,
      scaleX,
      scaleY,
      dy,
      ringAlpha,
      ringRadius,
      ringSweep,
      flashAlpha,
    };
  }

  function computePatKinematics(pat, nowMs) {
    if (!pat) {
      return {active: false, scaleX: 1, scaleY: 1, dy: 0, headPressY: 0, headTilt: 0, blushBoost: 0, smileBoost: 0};
    }
    const elapsed = clamp(nowMs - pat.startedAt, 0, pat.durationMs);
    const p = elapsed / pat.durationMs;
    if (p >= 1 && !pat.frozen) {
      return {active: false, scaleX: 1, scaleY: 1, dy: 0, headPressY: 0, headTilt: 0, blushBoost: 0, smileBoost: 0};
    }
    const decay = Math.exp(-3.5 * p);
    const wave = Math.sin(p * Math.PI * 3.0);
    if (pat.zone === 'head') {
      // Head pat: warm foot-anchored cushion squish at 0..140ms then joyful elastic bounce (boots stay planted!)
      const press = Math.sin(clamp(p / 0.24, 0, 1) * Math.PI);
      const sq = -0.068 * press + 0.048 * wave * decay * (1 - press * 0.5);
      return {
        active: true,
        elapsedMs: elapsed,
        scaleX: 1 - sq * 0.85,
        scaleY: 1 + sq,
        dy: 0,
        headPressY: press * 9.5,
        headTilt: Math.sin(p * Math.PI * 2.4) * 0.068 * decay,
        blushBoost: Math.sin(p * Math.PI) * 0.65,
        smileBoost: p < 0.72 ? smoothstep(0.04, 0.14, p) * (1 - smoothstep(0.55, 0.74, p)) : 0,
      };
    }
    // Body pat: bouncy joyful hop + cape flutter
    const hop = Math.sin(p * Math.PI);
    const sq = Math.sin(p * Math.PI * 3.2) * 0.072 * decay;
    return {
      active: true,
      elapsedMs: elapsed,
      scaleX: 1 - sq * 0.75,
      scaleY: 1 + sq,
      dy: -16 * hop * decay,
      headPressY: 0,
      headTilt: -Math.sin(p * Math.PI * 2.2) * 0.052 * decay,
      blushBoost: Math.sin(p * Math.PI) * 0.42,
      smileBoost: 0,
    };
  }

  function computePenguinPatKinematics(pengPat, nowMs) {
    if (!pengPat) {
      return {active: false, hopY: 0, scaleX: 1, scaleY: 1, tilt: 0, flapBoost: 0, smile: false, blush: 0};
    }
    const elapsed = clamp(nowMs - pengPat.startedAt, 0, pengPat.durationMs);
    const p = elapsed / pengPat.durationMs;
    if (p >= 1 && !pengPat.frozen) {
      return {active: false, hopY: 0, scaleX: 1, scaleY: 1, tilt: 0, flapBoost: 0, smile: false, blush: 0};
    }
    const decay = Math.exp(-2.8 * p);
    if (pengPat.kind === 'direct') {
      const hops = Math.abs(Math.sin(p * Math.PI * 2.5));
      const sq = Math.sin(p * Math.PI * 5.0) * 0.10 * decay;
      return {
        active: true,
        hopY: -44 * hops * (1 - p * 0.35),
        scaleX: 1 - sq * 0.8,
        scaleY: 1 + sq,
        tilt: Math.sin(p * Math.PI * 4.0) * 0.11 * decay,
        flapBoost: Math.sin(p * Math.PI * 8.0) * 34 * decay,
        smile: p < 0.85,
        blush: Math.sin(p * Math.PI) * 0.85,
      };
    }
    // Echo reaction 150ms after Saber is patted: cute head-tilt toward Saber + single cheerful wing wave
    const delayedMs = elapsed - 150;
    if (delayedMs < 0) {
      return {active: true, hopY: 0, scaleX: 1, scaleY: 1, tilt: 0, flapBoost: 0, smile: false, blush: 0};
    }
    const q = clamp(delayedMs / Math.max(1, pengPat.durationMs - 150), 0, 1);
    const env = Math.sin(q * Math.PI);
    return {
      active: true,
      hopY: -16 * env,
      scaleX: 1 - 0.04 * env,
      scaleY: 1 + 0.04 * env,
      tilt: -0.15 * env,
      flapBoost: Math.sin(q * Math.PI * 3.0) * 24 * (1 - q * 0.4),
      smile: q > 0.08 && q < 0.78,
      blush: 0.48 * env,
    };
  }

  /* ==========================================================================
   * 5. WebGL2 GLSL ES 3.00 Shader Sources (Premultiplied Alpha)
   * ========================================================================== */
  const MESH_VERT_SRC = `#version 300 es
precision highp float;

layout(location = 0) in vec2 aLocalUv;

uniform vec4 uSrcRect;      // x, y, w, h in atlas px
uniform vec2 uAtlasSize;    // atlas w, h
uniform vec4 uDstRect;      // x, y, w, h in 1024 space
uniform vec2 uStageSize;    // canvas css/pixel space
uniform vec2 uStageCenter;  // stage center in canvas space
uniform float uStageScale;  // 1024 -> canvas scale
uniform vec2 uStageOrigin;  // canonical center (508, 520)

uniform int uDeformMode;    // 0:rigid, 1:body_base, 2:ribbon, 3:ahoge, 4:bangs, 5:pose_soft
uniform vec4 uRootXform;    // rootSx, rootSy, rootDy, rootRot
uniform vec2 uRootPivot;    // (508, 948) for Saber; penguin foot for penguin
uniform vec4 uHeadXform;    // headTx, headTy, headRot, yaw
uniform vec4 uHeadExtra;    // pitch, patHeadPressY, timeSec, breathPhase
uniform vec4 uSpringsA;     // ahoge, ribbon, hairL, hairR
uniform vec4 uSpringsB;     // capeL, capeR, angryVib, breathAmp
uniform vec4 uLocalXform;   // pivotX, pivotY, angleRad, scaleY
uniform vec4 uParallax;     // parallaxX, parallaxY, offsetX, offsetY

out vec2 vUv;
out vec2 vLocalUv;
out vec2 vPos1024;

vec2 rot2d(vec2 p, float a) {
  float c = cos(a);
  float s = sin(a);
  return vec2(p.x * c - p.y * s, p.x * s + p.y * c);
}

void main() {
  vLocalUv = aLocalUv;
  vec2 atlasPx = uSrcRect.xy + aLocalUv * uSrcRect.zw;
  vUv = atlasPx / uAtlasSize;

  vec2 pos = uDstRect.xy + aLocalUv * uDstRect.zw;
  float timeSec = uHeadExtra.z;
  float breathPhase = uHeadExtra.w;
  float yaw = uHeadXform.w;
  float pitch = uHeadExtra.x;
  float breathAmp = uSpringsB.w;

  // Optional local sprite pivot rotation / scale (e.g. articulated limbs, magic props, penguin wings, mouth)
  float locScaleX = (uDeformMode == 0 && uParallax.w > 0.01) ? uParallax.w : 1.0;
  if (uDeformMode != 5 && (abs(uLocalXform.z) > 0.0001 || abs(uLocalXform.w - 1.0) > 0.0001 || abs(locScaleX - 1.0) > 0.0001)) {
    vec2 lp = pos - uLocalXform.xy;
    lp.x *= locScaleX;
    lp.y *= uLocalXform.w;
    lp = rot2d(lp, uLocalXform.z);
    pos = uLocalXform.xy + lp;
  }

  float chestB = sin(breathPhase) * breathAmp;
  float shoulderB = sin(breathPhase - 0.32) * breathAmp;
  float headB = sin(breathPhase - 0.58) * breathAmp;
  float hairB = sin(breathPhase - 0.92) * breathAmp;

  if (uDeformMode == 1) {
    // body_base: lock face core, crown roots & grounded boots strictly at weight 0 (0.00px foot float!);
    // deform torso breathing, silver hair tips, cape hem, and skirt with 2nd-order springs.
    vec2 orig = pos;

    // 1. 4-tier phase-shifted breathing (strictly edge0 < edge1 for GLSL ES 3.00 spec!)
    // wHead = 1.0 across entire head/chin (y <= 452), smoothly ramping to 0 across neck (452..495)
    float wHead = 1.0 - smoothstep(452.0, 495.0, orig.y);
    float wBody = 1.0 - wHead;
    float wFoot = 1.0 - smoothstep(835.0, 915.0, orig.y);
    float wChest = (1.0 - smoothstep(575.0, 790.0, orig.y)) * smoothstep(465.0, 520.0, orig.y) * wBody;
    float wShoulder = (1.0 - smoothstep(500.0, 565.0, orig.y)) * smoothstep(452.0, 488.0, orig.y);

    // Chest & shoulder breathing strictly below head and above boots (0.0px boot drift!)
    pos.x += (orig.x - 508.0) * chestB * 0.011 * wChest;
    pos.y -= (chestB * 2.4 * wFoot * wBody) + (shoulderB * 1.5 * wShoulder);

    // 2. Hair & Cape soft-body deformation (strictly zero inside face & crown lock zone!)
    float faceMaskX = smoothstep(372.0, 396.0, orig.x) * (1.0 - smoothstep(622.0, 646.0, orig.x));
    float faceMaskY = smoothstep(236.0, 260.0, orig.y) * (1.0 - smoothstep(446.0, 468.0, orig.y));
    float faceLock = faceMaskX * faceMaskY;
    float crownLock = smoothstep(436.0, 465.0, orig.x) * (1.0 - smoothstep(665.0, 695.0, orig.x))
                    * smoothstep(108.0, 128.0, orig.y) * (1.0 - smoothstep(262.0, 286.0, orig.y));
    float softGuard = (1.0 - faceLock) * (1.0 - crownLock);

    // Left silver hair tips [260..412, 220..468]
    float hlY = smoothstep(255.0, 458.0, orig.y);
    float hlX = 1.0 - smoothstep(355.0, 408.0, orig.x);
    float wHairL = hlY * hlX * (1.0 - smoothstep(456.0, 486.0, orig.y)) * softGuard;
    float hairWaveL = sin(orig.y * 0.028 - timeSec * 2.4 + 0.4) * 2.2;
    pos.x += (uSpringsA.z * 15.0 + hairWaveL + hairB * 2.0) * wHairL;
    pos.y += abs(uSpringsA.z) * 2.4 * wHairL;

    // Right silver hair tips [595..712, 220..468]
    float hrY = smoothstep(255.0, 458.0, orig.y);
    float hrX = smoothstep(602.0, 652.0, orig.x);
    float wHairR = hrY * hrX * (1.0 - smoothstep(456.0, 486.0, orig.y)) * softGuard;
    float hairWaveR = sin(orig.y * 0.028 - timeSec * 2.3 + 1.3) * 2.2;
    pos.x += (uSpringsA.w * 15.0 + hairWaveR + hairB * 2.0) * wHairR;
    pos.y += abs(uSpringsA.w) * 2.4 * wHairR;

    // Starlight cape left & right (outer hem billows gracefully while center boots remain 100% grounded)
    float capeDrop = smoothstep(530.0, 885.0, orig.y);
    float capeDropSq = capeDrop * capeDrop;
    float capeLMask = (1.0 - smoothstep(355.0, 428.0, orig.x)) * smoothstep(490.0, 540.0, orig.y);
    float capeRMask = smoothstep(582.0, 650.0, orig.x) * smoothstep(490.0, 540.0, orig.y);
    float wCapeL = capeDropSq * capeLMask * softGuard;
    float wCapeR = capeDropSq * capeRMask * softGuard;

    float cWaveL = sin(orig.y * 0.017 - timeSec * 2.1 + 0.2) * 5.2;
    float cWaveR = sin(orig.y * 0.017 - timeSec * 2.1 + 1.5) * 5.2;
    pos.x += (uSpringsB.x * 24.0 + cWaveL - chestB * 3.0) * wCapeL;
    pos.y += (sin(orig.x * 0.024 + timeSec * 1.8) * 2.2 - abs(uSpringsB.x) * 3.0) * wCapeL;
    pos.x += (uSpringsB.y * 24.0 + cWaveR + chestB * 3.0) * wCapeR;
    pos.y += (sin(orig.x * 0.024 - timeSec * 1.8) * 2.2 - abs(uSpringsB.y) * 3.0) * wCapeR;

    // Skirt gentle flutter
    float skirtMask = smoothstep(340.0, 385.0, orig.x) * (1.0 - smoothstep(625.0, 670.0, orig.x))
                    * smoothstep(600.0, 735.0, orig.y) * (1.0 - smoothstep(745.0, 775.0, orig.y));
    pos.x += ((uSpringsB.x + uSpringsB.y) * 4.5 + sin(timeSec * 1.9 + orig.x * 0.02) * 1.8) * skirtMask;

    // 3. Head rigid transform + subtle 2.5D cylindrical yaw foreshortening ONLY outside faceLock!
    vec2 headPivot = vec2(508.0, 456.0);
    vec2 relH = pos - headPivot;
    float perspX = 1.0 - abs(yaw) * 0.024 * (1.0 - faceLock);
    relH.x *= mix(1.0, perspX, wHead);
    vec2 headMoved = headPivot + rot2d(relH, uHeadXform.z * wHead);
    headMoved += vec2(uHeadXform.x + yaw * 2.0, uHeadXform.y + pitch * 1.0) * wHead;
    // Subtle torso lean parallax strictly above boots
    headMoved += vec2(yaw * 2.2, pitch * 0.9) * wBody * wFoot;
    pos = headMoved;
  } else if (uDeformMode == 2) {
    // ribbon_tails (z=10 behind right hair): root (676, 264) locked = 0, tail tips 0->1
    vec2 rootP = vec2(676.0, 264.0);
    float tipT = smoothstep(264.0, 524.0, pos.y);
    float bend = tipT * tipT;
    float ang = uSpringsA.y * 0.26 * tipT + sin(timeSec * 2.2 - tipT * 2.4) * 0.048 * tipT;
    vec2 relR = pos - rootP;
    relR = rot2d(relR, ang);
    relR.x += (uSpringsA.y * 14.0 + sin(pos.y * 0.025 - timeSec * 2.8) * 4.5) * bend;
    pos = rootP + relR;

    // Follow head transform + behind-head reverse depth parallax
    vec2 headPivot = vec2(508.0, 456.0);
    pos = headPivot + rot2d(pos - headPivot, uHeadXform.z) + uHeadXform.xy + uParallax.xy;
  } else if (uDeformMode == 3) {
    // ahoge (z=45): root (506, 134) locked = 0, tip curves & whips with high spring elasticity
    vec2 rootP = vec2(506.0, 134.0);
    float distRoot = length(pos - rootP);
    float tipT = smoothstep(14.0, 148.0, distRoot);
    float bend = tipT * tipT;
    float angryJit = uSpringsB.z > 0.1 ? sin(timeSec * uSpringsB.z) * 0.085 * tipT : 0.0;
    float ang = uSpringsA.x * 0.34 * tipT + hairB * 0.055 * tipT + angryJit;
    vec2 relA = rot2d(pos - rootP, ang);
    relA.y -= abs(uSpringsA.x) * 5.0 * bend;
    pos = rootP + relA;

    vec2 headPivot = vec2(508.0, 456.0);
    pos = headPivot + rot2d(pos - headPivot, uHeadXform.z) + uHeadXform.xy + uParallax.xy;
  } else if (uDeformMode == 4) {
    // front_bangs_overlay (z=40): top hairline locked = 0, tips gently sway + cohesive foreground parallax
    float tipT = smoothstep(0.28, 1.0, aLocalUv.y);
    pos.x += (uSpringsA.z * 2.2 + sin(timeSec * 2.1 + aLocalUv.x * 4.2) * 0.9) * tipT * tipT;
    vec2 headPivot = vec2(508.0, 456.0);
    pos = headPivot + rot2d(pos - headPivot, uHeadXform.z) + uHeadXform.xy + uParallax.xy;
  } else if (uDeformMode == 5) {
    // Articulated pose body: grounded contact line (uv.y >= footLockUvY) strictly locked at 0.0px!
    // uParallax encodes (footLockUvY, capeWindGain, poseKind[0=stand/sit,1=sleep,2=leap], headNodDy).
    // uLocalXform.xy encodes (chinUvY, anchorX) so entire skull+face stays 100% rigid (0 eye-patch shear!).
    float lockEdge = clamp(uParallax.x, 0.55, 0.98);
    float groundAnchor = 1.0 - smoothstep(lockEdge - 0.14, lockEdge, aLocalUv.y);
    float poseKind = uParallax.z;
    if (poseKind > 1.5) {
      // leap (only airborne pose): butterfly-wing outer cape flutter + subtle hair/gaze follow
      float wWing = smoothstep(0.32, 0.90, aLocalUv.y) * smoothstep(0.16, 0.44, abs(aLocalUv.x - 0.5));
      float sideSign = aLocalUv.x < 0.5 ? -1.0 : 1.0;
      float flap = sin(timeSec * 5.2 + aLocalUv.y * 4.0) * 8.5 * breathAmp;
      pos.x += (flap * sideSign + uSpringsB.x * 14.0) * wWing;
      pos.y += cos(timeSec * 5.2 + aLocalUv.x * 5.0) * 5.2 * breathAmp * wWing;
      float wTop = 1.0 - smoothstep(0.08, 0.45, aLocalUv.y);
      pos.x += yaw * 3.0 * wTop;
      pos.y += pitch * 1.8 * wTop;
    } else if (poseKind > 0.5) {
      // sleep (grounded prone): belly/arms base strictly 0.0px; 0.35Hz back/chest rise + ahoge tremor
      float wBack = smoothstep(0.08, 0.30, aLocalUv.y) * groundAnchor;
      float wAhoge = (1.0 - smoothstep(0.02, 0.24, aLocalUv.y))
                   * smoothstep(0.16, 0.44, aLocalUv.x)
                   * (1.0 - smoothstep(0.56, 0.80, aLocalUv.x))
                   * groundAnchor;
      pos.y -= chestB * 4.4 * wBack;
      pos.x += sin(timeSec * 2.1) * 2.2 * breathAmp * wAhoge;
      pos.y -= abs(sin(timeSec * 2.1)) * 1.1 * breathAmp * wAhoge;
    } else {
      // Grounded stand/sit poses (wave / read / sword / command / note / guard):
      // boots/seat strictly pinned at 0.0px; entire skull (y <= chinUv) moves rigidly with ZERO face stretch!
      float chinUv = clamp(uLocalXform.x > 0.05 ? uLocalXform.x : 0.43, 0.36, 0.54);
      float anchorX = clamp(uLocalXform.y > 0.05 ? uLocalXform.y : 0.50, 0.35, 0.65);
      float neckEnd = min(chinUv + 0.08, lockEdge - 0.14);
      float chestBot = max(neckEnd + 0.06, lockEdge - 0.08);
      float wHead = (1.0 - smoothstep(chinUv, neckEnd, aLocalUv.y)) * groundAnchor;
      float wChest = smoothstep(chinUv, neckEnd, aLocalUv.y) * (1.0 - smoothstep(neckEnd + 0.04, chestBot, aLocalUv.y)) * groundAnchor;
      float capeFade = 1.0 - smoothstep(lockEdge - 0.10, lockEdge, aLocalUv.y);
      float wCape = smoothstep(0.44, 0.68, aLocalUv.y) * smoothstep(0.24, 0.40, abs(aLocalUv.x - anchorX)) * capeFade;
      float capeGain = uParallax.y;
      pos.x += (aLocalUv.x - anchorX) * chestB * 3.8 * wChest;
      pos.y -= chestB * 1.35 * wChest;
      pos.x += yaw * 2.4 * wHead;
      pos.y += uParallax.w * wHead;
      float cWave = sin(aLocalUv.y * 7.5 - timeSec * (2.4 + capeGain * 1.1)) * (4.0 * capeGain) * breathAmp;
      pos.x += (cWave + uSpringsB.x * (8.5 * capeGain)) * wCape;
      pos.y += sin(aLocalUv.x * 8.0 + timeSec * 2.6) * (1.2 * capeGain) * breathAmp * wCape;
    }
  } else {
    // Mode 0: Rigid head-attached part, articulated pose limb/prop, or penguin sprite
    if (uParallax.z > 0.5) {
      // Head-attached facial part (blush, mouth, brows, closed eyes)
      vec2 headPivot = vec2(508.0, 456.0);
      pos = headPivot + rot2d(pos - headPivot, uHeadXform.z) + uHeadXform.xy + uParallax.xy;
    } else {
      // Standalone world-space sprite (e.g. articulated pose parts, penguin)
      pos += uParallax.xy;
    }
  }

  // Apply root foot-anchored squish/stretch/bounce/tilt transform
  vec2 rp = pos - uRootPivot;
  rp.x *= uRootXform.x;
  rp.y *= uRootXform.y;
  rp = rot2d(rp, uRootXform.w);
  pos = uRootPivot + rp + vec2(0.0, uRootXform.z);

  vPos1024 = pos;

  // Map canonical 1024 space -> NDC
  vec2 px = (pos - uStageOrigin) * uStageScale + uStageCenter;
  vec2 ndc = (px / uStageSize) * 2.0 - 1.0;
  ndc.y = -ndc.y;
  gl_Position = vec4(ndc, 0.0, 1.0);
}
`;

  const MESH_FRAG_SRC = `#version 300 es
precision highp float;

uniform sampler2D uAtlas;
uniform float uOpacity;
uniform float uCreaseTrimPx; // > 0 trims top upper-lid crease during mid-blink (0 ghosting!)
uniform float uSpriteH;

in vec2 vUv;
in vec2 vLocalUv;
in vec2 vPos1024;

out vec4 fragColor;

void main() {
  vec4 col = texture(uAtlas, vUv);
  float alphaMul = uOpacity;
  if (uCreaseTrimPx > 0.01) {
    float localY = vLocalUv.y * uSpriteH;
    float creaseFade = clamp((localY - uCreaseTrimPx) / 5.0, 0.0, 1.0);
    alphaMul *= creaseFade;
  }
  // Premultiplied alpha: scale RGB and A equally!
  fragColor = col * alphaMul;
}
`;

  // Dedicated 5-layer eye compositor shader: L2 sclera hard-clips L3 iris + sparkle + curved blink!
  const EYE_VERT_SRC = `#version 300 es
precision highp float;

layout(location = 0) in vec2 aLocalUv;

uniform vec4 uScleraDst;    // x, y, w, h in 1024 space
uniform vec2 uStageSize;
uniform vec2 uStageCenter;
uniform float uStageScale;
uniform vec2 uStageOrigin;

uniform vec4 uRootXform;    // rootSx, rootSy, rootDy, rootRot
uniform vec4 uHeadXform;    // headTx, headTy, headRot, yaw
uniform vec2 uEyeParallax;  // depth parallax for eyes

out vec2 vCanonPos;
out vec2 vNormX;

vec2 rot2d(vec2 p, float a) {
  float c = cos(a);
  float s = sin(a);
  return vec2(p.x * c - p.y * s, p.x * s + p.y * c);
}

void main() {
  vec2 canon = uScleraDst.xy + aLocalUv * uScleraDst.zw;
  vCanonPos = canon;
  vNormX = vec2(aLocalUv.x * 2.0 - 1.0, aLocalUv.y);

  vec2 headPivot = vec2(508.0, 456.0);
  vec2 pos = headPivot + rot2d(canon - headPivot, uHeadXform.z) + uHeadXform.xy + uEyeParallax;

  vec2 rootPivot = vec2(508.0, 948.0);
  vec2 rp = pos - rootPivot;
  rp.x *= uRootXform.x;
  rp.y *= uRootXform.y;
  rp = rot2d(rp, uRootXform.w);
  pos = rootPivot + rp + vec2(0.0, uRootXform.z);

  vec2 px = (pos - uStageOrigin) * uStageScale + uStageCenter;
  vec2 ndc = (px / uStageSize) * 2.0 - 1.0;
  ndc.y = -ndc.y;
  gl_Position = vec4(ndc, 0.0, 1.0);
}
`;

  const EYE_FRAG_SRC = `#version 300 es
precision highp float;

uniform sampler2D uAtlas;
uniform vec2 uAtlasSize;

uniform vec4 uScleraSrc;
uniform vec4 uScleraDst;
uniform vec4 uIrisSrc;
uniform vec4 uIrisDst;
uniform vec4 uSparkleSrc;

uniform vec2 uGazePx;       // iris offset in 1024 px
uniform vec2 uSparklePx;    // lagged highlight extra offset in 1024 px
uniform float uIrisScale;   // subtle scale (1.05 on surprised)
uniform float uSparkleAlpha;
uniform float uBlink;       // 0..1
uniform float uEyelidTopY;
uniform float uEyelidClosedY;
uniform float uOpacity;

in vec2 vCanonPos;
in vec2 vNormX;

out vec4 fragColor;

vec4 sampleSubRect(vec4 srcRect, vec4 dstRect, vec2 p) {
  vec2 rel = (p - dstRect.xy) / dstRect.zw;
  if (rel.x < 0.0 || rel.x > 1.0 || rel.y < 0.0 || rel.y > 1.0) {
    return vec4(0.0);
  }
  vec2 minPx = srcRect.xy + vec2(0.5);
  vec2 maxPx = srcRect.xy + max(vec2(1.0), srcRect.zw) - vec2(0.5);
  vec2 atlasPx = clamp(srcRect.xy + rel * srcRect.zw, minPx, maxPx);
  vec2 uv = atlasPx / uAtlasSize;
  return texture(uAtlas, uv);
}

void main() {
  // 1. Sample L2 sclera (Premultiplied Alpha)
  vec4 sclera = sampleSubRect(uScleraSrc, uScleraDst, vCanonPos);
  if (sclera.a <= 0.002) {
    discard;
  }

  // 2. Sample L3 iris shifted by gazePx and gently scaled around iris center
  vec2 irisCenter = uIrisDst.xy + uIrisDst.zw * 0.5 + uGazePx;
  vec2 irisSamplePos = (vCanonPos - irisCenter) / max(0.5, uIrisScale) + (uIrisDst.xy + uIrisDst.zw * 0.5);
  vec4 iris = sampleSubRect(uIrisSrc, uIrisDst, irisSamplePos);

  // Porter-Duff source-atop in Premultiplied Alpha: strictly clipped by sclera.a!
  vec4 comp;
  comp.rgb = iris.rgb * sclera.a + sclera.rgb * (1.0 - iris.a);
  comp.a = sclera.a;

  // 3. Optional lagged starlight sparkle overlay clipped inside sclera
  if (uSparkleAlpha > 0.01) {
    vec2 spSize = uSparkleSrc.zw;
    vec2 spOrigin = irisCenter - spSize * 0.5 + uSparklePx;
    vec4 spDst = vec4(spOrigin, spSize);
    vec4 sp = sampleSubRect(uSparkleSrc, spDst, vCanonPos) * uSparkleAlpha;
    comp.rgb = sp.rgb * comp.a + comp.rgb * (1.0 - sp.a);
  }

  // 4. Exact 4A curved blink upper-lid clip line (reveals clean L1 porcelain skin seamlessly!)
  float cutY = mix(uEyelidTopY, uEyelidClosedY, uBlink);
  float archCurve = 3.5 * (vNormX.x * vNormX.x) * (1.0 - 0.55 * uBlink);
  float blinkVis = uBlink > 0.01
    ? clamp((vCanonPos.y - (cutY + 1.5 + archCurve)) / 2.8, 0.0, 1.0)
    : 1.0;

  fragColor = comp * (blinkVis * uOpacity);
}
`;

  // Lightweight procedural FX shader (Premultiplied Alpha starlight rings, 4-point stars, Zzz)
  const FX_VERT_SRC = `#version 300 es
precision highp float;

layout(location = 0) in vec2 aPos;
layout(location = 1) in vec4 aColor;

uniform vec2 uStageSize;

out vec4 vColor;

void main() {
  vec2 ndc = (aPos / uStageSize) * 2.0 - 1.0;
  ndc.y = -ndc.y;
  gl_Position = vec4(ndc, 0.0, 1.0);
  vColor = aColor;
}
`;

  const FX_FRAG_SRC = `#version 300 es
precision highp float;

in vec4 vColor;
out vec4 fragColor;

void main() {
  // Emit Premultiplied Alpha directly
  fragColor = vec4(vColor.rgb * vColor.a, vColor.a);
}
`;

  /* ==========================================================================
   * 6. WebGL2 Helper Utilities
   * ========================================================================== */
  function createGridMesh(gl, cols, rows) {
    const verts = [];
    const indices = [];
    for (let r = 0; r <= rows; r++) {
      const v = r / rows;
      for (let c = 0; c <= cols; c++) {
        verts.push(c / cols, v);
      }
    }
    const stride = cols + 1;
    for (let r = 0; r < rows; r++) {
      for (let c = 0; c < cols; c++) {
        const i0 = r * stride + c;
        const i1 = i0 + 1;
        const i2 = i0 + stride;
        const i3 = i2 + 1;
        indices.push(i0, i2, i1, i1, i2, i3);
      }
    }
    const vao = gl.createVertexArray();
    const vbo = gl.createBuffer();
    const ebo = gl.createBuffer();
    gl.bindVertexArray(vao);
    gl.bindBuffer(gl.ARRAY_BUFFER, vbo);
    gl.bufferData(gl.ARRAY_BUFFER, new Float32Array(verts), gl.STATIC_DRAW);
    gl.enableVertexAttribArray(0);
    gl.vertexAttribPointer(0, 2, gl.FLOAT, false, 0, 0);
    gl.bindBuffer(gl.ELEMENT_ARRAY_BUFFER, ebo);
    gl.bufferData(gl.ELEMENT_ARRAY_BUFFER, new Uint16Array(indices), gl.STATIC_DRAW);
    gl.bindVertexArray(null);
    return {vao, vbo, ebo, count: indices.length};
  }

  function compileShader(gl, type, src) {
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

  function linkProgram(gl, vsSrc, fsSrc) {
    const vs = compileShader(gl, gl.VERTEX_SHADER, vsSrc);
    const fs = compileShader(gl, gl.FRAGMENT_SHADER, fsSrc);
    if (!vs || !fs) {
      if (vs) gl.deleteShader(vs);
      if (fs) gl.deleteShader(fs);
      return null;
    }
    const prog = gl.createProgram();
    gl.attachShader(prog, vs);
    gl.attachShader(prog, fs);
    gl.linkProgram(prog);
    gl.deleteShader(vs);
    gl.deleteShader(fs);
    if (!gl.getProgramParameter(prog, gl.LINK_STATUS)) {
      gl.deleteProgram(prog);
      return null;
    }
    return prog;
  }

  function uploadPremulTexture(gl, img) {
    const tex = gl.createTexture();
    gl.bindTexture(gl.TEXTURE_2D, tex);
    gl.pixelStorei(gl.UNPACK_FLIP_Y_WEBGL, false);
    gl.pixelStorei(gl.UNPACK_PREMULTIPLY_ALPHA_WEBGL, true);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
    gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, gl.RGBA, gl.UNSIGNED_BYTE, img);
    gl.bindTexture(gl.TEXTURE_2D, null);
    return tex;
  }

  /* ==========================================================================
   * 7. Procedural FX Geometry Builder (Shared by WebGL2 & Canvas 2D)
   * ========================================================================== */
  function buildStarVerts(out, cx, cy, r, rgba) {
    const inner = r * 0.28;
    const pts = [
      [0, -r], [inner, -inner], [r, 0], [inner, inner],
      [0, r], [-inner, inner], [-r, 0], [-inner, -inner],
    ];
    for (let i = 0; i < 8; i++) {
      const a = pts[i];
      const b = pts[(i + 1) % 8];
      out.push(
        cx, cy, rgba[0], rgba[1], rgba[2], rgba[3],
        cx + a[0], cy + a[1], rgba[0], rgba[1], rgba[2], rgba[3] * 0.65,
        cx + b[0], cy + b[1], rgba[0], rgba[1], rgba[2], rgba[3] * 0.65,
      );
    }
  }

  function buildRingArcVerts(out, cx, cy, rx, ry, rotRad, thickness, rgba, segs = 48) {
    const cR = Math.cos(rotRad);
    const sR = Math.sin(rotRad);
    const halfT = thickness * 0.5;
    for (let i = 0; i < segs; i++) {
      const a0 = (i / segs) * Math.PI * 2;
      const a1 = ((i + 1) / segs) * Math.PI * 2;
      const p0i = [Math.cos(a0) * (rx - halfT), Math.sin(a0) * (ry - halfT)];
      const p0o = [Math.cos(a0) * (rx + halfT), Math.sin(a0) * (ry + halfT)];
      const p1i = [Math.cos(a1) * (rx - halfT), Math.sin(a1) * (ry - halfT)];
      const p1o = [Math.cos(a1) * (rx + halfT), Math.sin(a1) * (ry + halfT)];
      const rot = p => [cx + p[0] * cR - p[1] * sR, cy + p[0] * sR + p[1] * cR];
      const v0i = rot(p0i);
      const v0o = rot(p0o);
      const v1i = rot(p1i);
      const v1o = rot(p1o);
      const fade = 0.55 + 0.45 * Math.sin(a0 * 2.0 + rotRad * 3.0);
      const al = rgba[3] * fade;
      out.push(
        v0i[0], v0i[1], rgba[0], rgba[1], rgba[2], al,
        v0o[0], v0o[1], rgba[0], rgba[1], rgba[2], al,
        v1o[0], v1o[1], rgba[0], rgba[1], rgba[2], al,
        v0i[0], v0i[1], rgba[0], rgba[1], rgba[2], al,
        v1o[0], v1o[1], rgba[0], rgba[1], rgba[2], al,
        v1i[0], v1i[1], rgba[0], rgba[1], rgba[2], al,
      );
    }
  }

  function buildLineSegmentVerts(out, x0, y0, x1, y1, width, rgba) {
    const dx = x1 - x0;
    const dy = y1 - y0;
    const len = Math.hypot(dx, dy);
    if (len < 0.01) return;
    const nx = (-dy / len) * (width * 0.5);
    const ny = (dx / len) * (width * 0.5);
    out.push(
      x0 + nx, y0 + ny, rgba[0], rgba[1], rgba[2], rgba[3],
      x0 - nx, y0 - ny, rgba[0], rgba[1], rgba[2], rgba[3],
      x1 - nx, y1 - ny, rgba[0], rgba[1], rgba[2], rgba[3],
      x0 + nx, y0 + ny, rgba[0], rgba[1], rgba[2], rgba[3],
      x1 - nx, y1 - ny, rgba[0], rgba[1], rgba[2], rgba[3],
      x1 + nx, y1 + ny, rgba[0], rgba[1], rgba[2], rgba[3],
    );
  }

  function buildLetterZVerts(out, cx, cy, size, rgba) {
    const hs = size * 0.5;
    const w = Math.max(1.6, size * 0.17);
    buildLineSegmentVerts(out, cx - hs, cy - hs, cx + hs, cy - hs, w, rgba);
    buildLineSegmentVerts(out, cx + hs, cy - hs, cx - hs, cy + hs, w, rgba);
    buildLineSegmentVerts(out, cx - hs, cy + hs, cx + hs, cy + hs, w, rgba);
  }

  function computePoseDestRect(spec, poseKey, pSp) {
    const pw = pSp.src.w * pSp.stageScale;
    const ph = pSp.src.h * pSp.stageScale;
    const anchor = pSp.anchor || [0.5, 0.94];
    const off = pSp.stageOffset || [0, 0];
    const footX = spec.coordinateSpace.centerX + off[0];
    const footY = spec.coordinateSpace.footBaseY + off[1];
    let x = footX - pw * anchor[0];
    let y = footY - ph * anchor[1];
    // Synchronized with build_saber_25d_assets.py _compute_pose_dest_rect_py (0 clamp drift on unified scale!)
    const maxBottom = poseKey === 'sleep' ? 956 : 968;
    if (y + ph > maxBottom) {
      y -= (y + ph - maxBottom);
    }
    const minTop = poseKey === 'leap' ? 8 : 24;
    if (y < minTop) {
      y = minTop;
    }
    return {x, y, w: pw, h: ph, footX, footY: y + ph * anchor[1]};
  }

  function computePoseKinematicsMeta(poseKey, pSp, frame) {
    const isStatic = frame.breathAmp <= 0.001;
    const t = frame.timeSec;
    const headB = isStatic ? 0 : Math.sin(frame.breathPhase - 0.58);
    const metrics = pSp?.metrics || {};
    const airborne = Boolean(metrics.airborne || poseKey === 'leap');
    const footLockUvY = airborne ? 1.0 : clamp(Number(metrics.footLockUvY || (poseKey === 'read' || poseKey === 'sleep' ? 0.74 : 0.78)), 0.55, 0.98);
    const defaultChin = poseKey === 'read' ? 0.48 : 0.43;
    const rawChinUv = Number(metrics.chinUvY) || (Array.isArray(metrics.chinLocal) && pSp?.src?.h ? metrics.chinLocal[1] / pSp.src.h : defaultChin);
    const chinUvY = clamp(rawChinUv, 0.36, 0.54);
    const anchorX = clamp(Array.isArray(pSp?.anchor) ? Number(pSp.anchor[0]) : 0.5, 0.35, 0.65);
    const capeMap = {
      guard: 1.85,
      leap: 1.65,
      sword: 1.45,
      wave: 0.95,
      command: 0.90,
      note: 0.50,
      read: 0.0,
      sleep: 0.0,
    };
    const capeWindGain = isStatic ? 0.0 : (capeMap[poseKey] ?? 0.65);
    const poseKind = airborne ? 2.0 : (poseKey === 'sleep' ? 1.0 : 0.0);
    let headNodDy = 0;
    if (!isStatic && !airborne && poseKey !== 'sleep') {
      if (poseKey === 'wave') {
        headNodDy = Math.sin(t * 4.4) * 1.8 - headB * 1.1;
      } else if (poseKey === 'read') {
        headNodDy = Math.sin(t * 2.15) * 1.7 - headB * 0.9;
      } else if (poseKey === 'note') {
        headNodDy = Math.sin(t * 2.55) * 1.6 - headB * 0.8;
      } else {
        headNodDy = -headB * 1.25;
      }
    }
    const headDx = (!isStatic && !airborne && poseKey !== 'sleep') ? (frame.yaw * 2.4) : 0;
    return {airborne, footLockUvY, chinUvY, anchorX, capeWindGain, poseKind, headNodDy, headDx};
  }

  function evalPoseBodyOffset(poseKey, meta, uvX, uvY, chestB) {
    if (!meta || meta.airborne) return [0, 0];
    const lockEdge = clamp(meta.footLockUvY, 0.55, 0.98);
    if (uvY >= lockEdge) return [0, 0];
    const groundAnchor = 1.0 - smoothstep(lockEdge - 0.14, lockEdge, uvY);
    if (poseKey === 'sleep') {
      const wBack = smoothstep(0.08, 0.30, uvY) * groundAnchor;
      return [0, -chestB * 4.4 * wBack];
    }
    const chinUv = clamp(meta.chinUvY || 0.43, 0.36, 0.54);
    const anchorX = clamp(meta.anchorX || 0.50, 0.35, 0.65);
    const neckEnd = Math.min(chinUv + 0.08, lockEdge - 0.14);
    const chestBot = Math.max(neckEnd + 0.06, lockEdge - 0.08);
    const wHead = (1.0 - smoothstep(chinUv, neckEnd, uvY)) * groundAnchor;
    const wChest = smoothstep(chinUv, neckEnd, uvY) * (1.0 - smoothstep(neckEnd + 0.04, chestBot, uvY)) * groundAnchor;
    const dx = meta.headDx * wHead + (uvX - anchorX) * chestB * 3.8 * wChest;
    const dy = meta.headNodDy * wHead - chestB * 1.35 * wChest;
    return [dx, dy];
  }

  function computePosePartDst(pDst, pSp, part) {
    const sx = pDst.w / Math.max(1, pSp.src.w);
    const sy = pDst.h / Math.max(1, pSp.src.h);
    const ld = part.localDst;
    const pv = part.pivotLocal || [ld.x + ld.w * 0.5, ld.y + ld.h * 0.5];
    const out = {
      x: pDst.x + ld.x * sx,
      y: pDst.y + ld.y * sy,
      w: ld.w * sx,
      h: ld.h * sy,
      pivotX: pDst.x + pv[0] * sx,
      pivotY: pDst.y + pv[1] * sy,
    };
    if (Array.isArray(part.fxAnchorLocal) && part.fxAnchorLocal.length >= 2) {
      out.fxAnchor = [pDst.x + part.fxAnchorLocal[0] * sx, pDst.y + part.fxAnchorLocal[1] * sy];
    }
    if (Array.isArray(part.fxGuardLocal) && part.fxGuardLocal.length >= 2) {
      out.fxGuard = [pDst.x + part.fxGuardLocal[0] * sx, pDst.y + part.fxGuardLocal[1] * sy];
    }
    return out;
  }

  function computePosePartAnim(poseKey, part, frame, bodyMeta, pSp = null) {
    const role = part.role || part.id || '';
    const isStatic = frame.breathAmp <= 0.001;
    const t = frame.timeSec;
    const chestB = isStatic ? 0 : Math.sin(frame.breathPhase) * frame.breathAmp;

    // Exact pivot-matched torso coupling so shoulders, wrists, and seated blink patch NEVER shear or drift!
    let bodyDx = 0;
    let bodyDy = 0;
    if (!isStatic && bodyMeta && pSp?.src?.w && pSp?.src?.h && Array.isArray(part.pivotLocal)) {
      const pvUvX = clamp(part.pivotLocal[0] / pSp.src.w, 0, 1);
      const pvUvY = clamp(part.pivotLocal[1] / pSp.src.h, 0, 1);
      [bodyDx, bodyDy] = evalPoseBodyOffset(poseKey, bodyMeta, pvUvX, pvUvY, chestB);
    }

    if (role === 'read_eyes_closed') {
      // Natural blink every 2.8-5.5s & responsive to manual blinkOverride; locked 1:1 to rigid seated skull!
      const opacity = smoothstep(0.32, 0.86, frame.blink);
      return {
        angleRad: 0,
        dx: bodyMeta ? bodyMeta.headDx : 0,
        dy: bodyMeta ? bodyMeta.headNodDy : 0,
        scale: 1,
        opacity,
      };
    }
    if (isStatic) {
      return {angleRad: 0, dx: 0, dy: 0, scale: 1, opacity: 1};
    }
    if (role === 'wave_arm') {
      // Cheerful ~2.2Hz waving hello (+/-13deg + wrist elastic harmonic)
      const deg = Math.sin(t * 13.82) * 12.6 + Math.sin(t * 27.64 - 0.45) * 1.4;
      return {angleRad: (deg * Math.PI) / 180, dx: bodyDx, dy: bodyDy, scale: 1, opacity: 1};
    }
    if (role === 'sword_arm') {
      // Heroic poised sword raise & charge cadence (-6deg .. +8deg)
      const deg = 1.0 + Math.sin(t * 2.55) * 6.4 + Math.sin(t * 5.10 - 0.5) * 0.9;
      return {angleRad: (deg * Math.PI) / 180, dx: bodyDx, dy: bodyDy, scale: 1, opacity: 1};
    }
    if (role === 'note_quill_hand') {
      // Authentic rustling quill writing micro-arcs & nib tapping strictly over parchment
      const sweep = Math.sin(t * 2.35);
      const stroke = Math.sin(t * 11.4);
      const deg = stroke * 5.2 + sweep * 2.4;
      const dx = bodyDx + sweep * 2.4 + stroke * 0.7;
      const dy = bodyDy - sweep * 0.6 + Math.abs(stroke) * 0.7 - 0.3;
      return {angleRad: (deg * Math.PI) / 180, dx, dy, scale: 1, opacity: 1};
    }
    if (role === 'command_arm') {
      // Pointing right arm pivoting cleanly at shoulder socket (zero shoulder detachment!)
      const cmdBeat = Math.sin(t * 2.65);
      const deg = cmdBeat * 6.8 + Math.sin(t * 5.30 - 0.45) * 1.2;
      return {angleRad: (deg * Math.PI) / 180, dx: bodyDx, dy: bodyDy, scale: 1, opacity: 1};
    }
    if (role === 'command_ring') {
      // Floating astrolabe ring orbiting & pulsing causally 0.38rad behind fingertip gesture
      const ringPulse = Math.sin(t * 2.65 - 0.38);
      const deg = Math.sin(t * 1.55) * 9.5 + ringPulse * 2.4;
      const scale = 1.0 + ringPulse * 0.045;
      const dy = -ringPulse * 4.8;
      return {angleRad: (deg * Math.PI) / 180, dx: 0, dy, scale, opacity: 1};
    }
    if (role === 'guard_shield') {
      // Luminous 8-point star shield bracing forward with steady defensive spin-glow
      const brace = Math.sin(t * 3.15);
      const deg = Math.sin(t * 1.35) * 4.2;
      const dx = -brace * 2.2;
      const scale = 1.0 + brace * 0.024;
      return {angleRad: (deg * Math.PI) / 180, dx, dy: 0, scale, opacity: 1};
    }
    return {angleRad: 0, dx: 0, dy: 0, scale: 1, opacity: 1};
  }

  function transformPointWithPartAnim(pt, partDst, anim) {
    const c = Math.cos(anim.angleRad || 0);
    const s = Math.sin(anim.angleRad || 0);
    const sc = anim.scale === undefined ? 1 : anim.scale;
    const rx = (pt[0] - partDst.pivotX) * sc;
    const ry = (pt[1] - partDst.pivotY) * sc;
    return [
      partDst.pivotX + rx * c - ry * s + (anim.dx || 0),
      partDst.pivotY + rx * s + ry * c + (anim.dy || 0),
    ];
  }

  function resolvePoseDynamicFxPoints(spec, frame) {
    const poseKey = frame.drawPose;
    if (!poseKey || poseKey === 'idle') return null;
    const pSp = resolvePoseSpec(spec, poseKey);
    if (!pSp) return null;
    const pDst = computePoseDestRect(spec, poseKey, pSp);
    const meta = computePoseKinematicsMeta(poseKey, pSp, frame);
    const parts = Array.isArray(pSp.parts) ? pSp.parts : [];
    const findPart = role => parts.find(p => (p.role || p.id) === role) || null;
    const out = {pDst, meta};

    if (poseKey === 'sword') {
      const spPart = findPart('sword_arm');
      if (spPart) {
        const pd = computePosePartDst(pDst, pSp, spPart);
        const pa = computePosePartAnim(poseKey, spPart, frame, meta, pSp);
        const tipBase = pd.fxAnchor || [pd.x + pd.w * 0.08, pd.y + pd.h * 0.08];
        const guardBase = pd.fxGuard || [pd.x + pd.w * 0.65, pd.y + pd.h * 0.68];
        out.swordTip = transformPointWithPartAnim(tipBase, pd, pa);
        out.swordGuard = transformPointWithPartAnim(guardBase, pd, pa);
      }
    } else if (poseKey === 'command') {
      const crPart = findPart('command_ring');
      if (crPart) {
        const pd = computePosePartDst(pDst, pSp, crPart);
        const pa = computePosePartAnim(poseKey, crPart, frame, meta, pSp);
        out.commandRing = [pd.pivotX + pa.dx, pd.pivotY + pa.dy, pa.scale];
      } else {
        out.commandRing = [pDst.x + pDst.w * 0.16, pDst.y + pDst.h * 0.28, 1];
      }
    } else if (poseKey === 'note') {
      const nqPart = findPart('note_quill_hand');
      if (nqPart) {
        const pd = computePosePartDst(pDst, pSp, nqPart);
        const pa = computePosePartAnim(poseKey, nqPart, frame, meta, pSp);
        const nibBase = pd.fxAnchor || [pd.pivotX, pd.pivotY];
        out.noteNib = transformPointWithPartAnim(nibBase, pd, pa);
      } else {
        out.noteNib = [pDst.x + pDst.w * 0.24, pDst.y + pDst.h * 0.46];
      }
    } else if (poseKey === 'guard') {
      const gsPart = findPart('guard_shield');
      if (gsPart) {
        const pd = computePosePartDst(pDst, pSp, gsPart);
        const pa = computePosePartAnim(poseKey, gsPart, frame, meta, pSp);
        out.guardShield = [pd.pivotX + pa.dx, pd.pivotY + pa.dy, pa.scale];
      } else {
        out.guardShield = [pDst.x + pDst.w * 0.19, pDst.y + pDst.h * 0.52, 1];
      }
    } else if (poseKey === 'read') {
      out.readBook = [pDst.x + pDst.w * 0.45, pDst.y + pDst.h * 0.66];
    } else if (poseKey === 'sleep') {
      out.sleepHeadTop = [pDst.x + pDst.w * 0.58, pDst.y + pDst.h * 0.18];
    } else if (poseKey === 'leap') {
      const dy = frame.poseAnim?.dy || 0;
      out.leapTrail = [pDst.footX, pDst.y + pDst.h * 0.85 + dy];
    }
    return out;
  }

  /* ==========================================================================
   * 8. WebGL2 Renderer Backend
   * ========================================================================== */
  class WebGL2RigBackend {
    constructor(canvas) {
      this.canvas = canvas;
      this.gl = null;
      this.meshProg = null;
      this.eyeProg = null;
      this.fxProg = null;
      this.meshU = null;
      this.eyeU = null;
      this.fxU = null;
      this.grids = {};
      this.fxVao = null;
      this.fxVbo = null;
      this.textures = {};
      this.contextLost = false;
      this.ready = false;
      this._boundLost = ev => {
        ev.preventDefault();
        this.contextLost = true;
      };
      this._boundRestored = () => {
        this.contextLost = false;
        this._initResources();
      };
      if (this.canvas && typeof this.canvas.addEventListener === 'function') {
        this.canvas.addEventListener('webglcontextlost', this._boundLost, false);
        this.canvas.addEventListener('webglcontextrestored', this._boundRestored, false);
      }
      this._initContext();
    }

    _initContext() {
      if (!this.canvas || typeof this.canvas.getContext !== 'function') return;
      let gl = null;
      try {
        gl = this.canvas.getContext('webgl2', {
          alpha: true,
          premultipliedAlpha: true,
          antialias: true,
          depth: false,
          stencil: false,
          preserveDrawingBuffer: true,
          powerPreference: 'high-performance',
        });
      } catch {
        gl = null;
      }
      if (!gl || (typeof gl.isContextLost === 'function' && gl.isContextLost())) {
        this.gl = null;
        this.ready = false;
        return;
      }
      this.gl = gl;
      this._initResources();
    }

    _initResources() {
      const gl = this.gl;
      if (!gl || (typeof gl.isContextLost === 'function' && gl.isContextLost())) return;

      this.meshProg = linkProgram(gl, MESH_VERT_SRC, MESH_FRAG_SRC);
      this.eyeProg = linkProgram(gl, EYE_VERT_SRC, EYE_FRAG_SRC);
      this.fxProg = linkProgram(gl, FX_VERT_SRC, FX_FRAG_SRC);
      if (!this.meshProg || !this.eyeProg || !this.fxProg) {
        this.ready = false;
        return;
      }

      const loc = (p, names) => Object.fromEntries(names.map(n => [n, gl.getUniformLocation(p, n)]));
      this.meshU = loc(this.meshProg, [
        'uAtlas', 'uSrcRect', 'uAtlasSize', 'uDstRect', 'uStageSize', 'uStageCenter',
        'uStageScale', 'uStageOrigin', 'uDeformMode', 'uRootXform', 'uRootPivot', 'uHeadXform',
        'uHeadExtra', 'uSpringsA', 'uSpringsB', 'uLocalXform', 'uParallax',
        'uOpacity', 'uCreaseTrimPx', 'uSpriteH',
      ]);
      this.eyeU = loc(this.eyeProg, [
        'uAtlas', 'uAtlasSize', 'uScleraSrc', 'uScleraDst', 'uIrisSrc', 'uIrisDst',
        'uSparkleSrc', 'uStageSize', 'uStageCenter', 'uStageScale', 'uStageOrigin',
        'uRootXform', 'uHeadXform', 'uEyeParallax', 'uGazePx', 'uSparklePx',
        'uIrisScale', 'uSparkleAlpha', 'uBlink', 'uEyelidTopY', 'uEyelidClosedY', 'uOpacity',
      ]);
      this.fxU = loc(this.fxProg, ['uStageSize']);

      this.grids = {
        quad: createGridMesh(gl, 1, 1),
        body: createGridMesh(gl, 28, 32),
        ribbon: createGridMesh(gl, 8, 14),
        ahoge: createGridMesh(gl, 12, 6),
        bangs: createGridMesh(gl, 12, 6),
        pose: createGridMesh(gl, 16, 16),
      };

      this.fxVao = gl.createVertexArray();
      this.fxVbo = gl.createBuffer();
      gl.bindVertexArray(this.fxVao);
      gl.bindBuffer(gl.ARRAY_BUFFER, this.fxVbo);
      gl.enableVertexAttribArray(0);
      gl.vertexAttribPointer(0, 2, gl.FLOAT, false, 24, 0);
      gl.enableVertexAttribArray(1);
      gl.vertexAttribPointer(1, 4, gl.FLOAT, false, 24, 8);
      gl.bindVertexArray(null);

      this.textures = {};
      this.ready = true;
    }

    isAlive() {
      return Boolean(this.ready && this.gl && !this.contextLost && !(typeof this.gl.isContextLost === 'function' && this.gl.isContextLost()));
    }

    ensureTextures(images) {
      const gl = this.gl;
      if (!this.isAlive() || !images) return false;
      for (const key of ['knight_rig', 'knight_poses', 'penguin_rig', 'actions']) {
        const img = images[key];
        if (!isValidAtlasImage(img, MIN_ATLAS_DIMENSION)) {
          if (key === 'actions') continue;
          return false;
        }
        if (!this.textures[key] || this.textures[key].img !== img) {
          if (this.textures[key]?.tex) gl.deleteTexture(this.textures[key].tex);
          this.textures[key] = {
            tex: uploadPremulTexture(gl, img),
            w: img.naturalWidth,
            h: img.naturalHeight,
            img,
          };
        }
      }
      return true;
    }

    render(frame) {
      if (!this.isAlive() || !this.ensureTextures(frame.images)) return false;
      const gl = this.gl;
      const spec = frame.spec;
      const cw = frame.pixelW;
      const ch = frame.pixelH;
      if (this.canvas.width !== cw || this.canvas.height !== ch) {
        this.canvas.width = cw;
        this.canvas.height = ch;
      }

      gl.viewport(0, 0, cw, ch);
      gl.clearColor(0, 0, 0, 0);
      gl.clear(gl.COLOR_BUFFER_BIT);
      gl.enable(gl.BLEND);
      gl.blendFunc(gl.ONE, gl.ONE_MINUS_SRC_ALPHA);

      const dpr = frame.dpr;
      const stCenterX = frame.stageCenterX * dpr;
      const stCenterY = frame.stageCenterY * dpr;
      const stScale = frame.stageScale * dpr;

      const drawMesh = (atlasKey, src, dst, gridKey, mode, opts = {}) => {
        const texInfo = this.textures[atlasKey];
        const grid = this.grids[gridKey];
        if (!texInfo || !grid) return;
        const opacity = opts.opacity === undefined ? 1 : clamp(opts.opacity, 0, 1);
        if (opacity <= 0.002) return;

        gl.useProgram(this.meshProg);
        gl.activeTexture(gl.TEXTURE0);
        gl.bindTexture(gl.TEXTURE_2D, texInfo.tex);
        gl.uniform1i(this.meshU.uAtlas, 0);
        gl.uniform4f(this.meshU.uSrcRect, src.x, src.y, src.w, src.h);
        gl.uniform2f(this.meshU.uAtlasSize, texInfo.w, texInfo.h);
        gl.uniform4f(this.meshU.uDstRect, dst.x, dst.y, dst.w, dst.h);
        gl.uniform2f(this.meshU.uStageSize, cw, ch);
        gl.uniform2f(this.meshU.uStageCenter, stCenterX, stCenterY);
        gl.uniform1f(this.meshU.uStageScale, stScale);
        gl.uniform2f(this.meshU.uStageOrigin, frame.originX, frame.originY);
        gl.uniform1i(this.meshU.uDeformMode, mode);

        const rx = opts.rootXform || frame.rootXform;
        const rpv = opts.rootPivot || [508, 948];
        gl.uniform4f(this.meshU.uRootXform, rx[0], rx[1], rx[2], rx[3]);
        gl.uniform2f(this.meshU.uRootPivot, rpv[0], rpv[1]);
        gl.uniform4f(this.meshU.uHeadXform, frame.headTx, frame.headTy, frame.headRot, frame.yaw);
        gl.uniform4f(this.meshU.uHeadExtra, frame.pitch, frame.patHeadPressY, frame.timeSec, frame.breathPhase);
        gl.uniform4f(this.meshU.uSpringsA, frame.springAhoge, frame.springRibbon, frame.springHairL, frame.springHairR);
        gl.uniform4f(this.meshU.uSpringsB, frame.springCapeL, frame.springCapeR, frame.angryVib, frame.breathAmp);
        gl.uniform4f(
          this.meshU.uLocalXform,
          opts.pivotX || 0,
          opts.pivotY || 0,
          opts.angleRad || 0,
          opts.scaleY === undefined ? 1 : opts.scaleY,
        );
        gl.uniform4f(
          this.meshU.uParallax,
          opts.px || 0,
          opts.py || 0,
          opts.pz !== undefined ? opts.pz : (opts.headAttached ? 1 : 0),
          opts.pw !== undefined ? opts.pw : (opts.scaleX === undefined ? 1 : opts.scaleX),
        );
        gl.uniform1f(this.meshU.uOpacity, opacity);
        gl.uniform1f(this.meshU.uCreaseTrimPx, opts.creaseTrimPx || 0);
        gl.uniform1f(this.meshU.uSpriteH, src.h);

        gl.bindVertexArray(grid.vao);
        gl.drawElements(gl.TRIANGLES, grid.count, gl.UNSIGNED_SHORT, 0);
      };

      const drawEye = (side, opacity) => {
        if (opacity <= 0.002) return;
        const texInfo = this.textures.knight_rig;
        const sp = spec.sprites;
        const geo = spec.facialStack.eyes[side];
        const sclera = sp[`eye_white_${side}`];
        const iris = sp[`iris_${side}`];
        const sparkle = sp.eye_sparkle;
        if (!sclera || !iris || !sparkle || !geo) return;

        gl.useProgram(this.eyeProg);
        gl.activeTexture(gl.TEXTURE0);
        gl.bindTexture(gl.TEXTURE_2D, texInfo.tex);
        gl.uniform1i(this.eyeU.uAtlas, 0);
        gl.uniform2f(this.eyeU.uAtlasSize, texInfo.w, texInfo.h);
        gl.uniform4f(this.eyeU.uScleraSrc, sclera.src.x, sclera.src.y, sclera.src.w, sclera.src.h);
        gl.uniform4f(this.eyeU.uScleraDst, sclera.dst.x, sclera.dst.y, sclera.dst.w, sclera.dst.h);
        gl.uniform4f(this.eyeU.uIrisSrc, iris.src.x, iris.src.y, iris.src.w, iris.src.h);
        gl.uniform4f(this.eyeU.uIrisDst, iris.dst.x, iris.dst.y, iris.dst.w, iris.dst.h);
        gl.uniform4f(this.eyeU.uSparkleSrc, sparkle.src.x, sparkle.src.y, sparkle.src.w, sparkle.src.h);
        gl.uniform2f(this.eyeU.uStageSize, cw, ch);
        gl.uniform2f(this.eyeU.uStageCenter, stCenterX, stCenterY);
        gl.uniform1f(this.eyeU.uStageScale, stScale);
        gl.uniform2f(this.eyeU.uStageOrigin, frame.originX, frame.originY);
        gl.uniform4f(this.eyeU.uRootXform, frame.rootXform[0], frame.rootXform[1], frame.rootXform[2], frame.rootXform[3]);
        gl.uniform4f(this.eyeU.uHeadXform, frame.headTx, frame.headTy, frame.headRot, frame.yaw);
        gl.uniform2f(this.eyeU.uEyeParallax, frame.eyeParallaxX, frame.eyeParallaxY);

        const gx = frame.gazeX * geo.maxGazeOffset[0];
        const gy = frame.gazeY * geo.maxGazeOffset[1];
        const spx = frame.sparkleLagX * geo.maxGazeOffset[0] * 0.28;
        const spy = frame.sparkleLagY * geo.maxGazeOffset[1] * 0.28;
        gl.uniform2f(this.eyeU.uGazePx, gx, gy);
        gl.uniform2f(this.eyeU.uSparklePx, spx, spy);
        gl.uniform1f(this.eyeU.uIrisScale, frame.irisScale);
        gl.uniform1f(this.eyeU.uSparkleAlpha, frame.sparkleAlpha);
        gl.uniform1f(this.eyeU.uBlink, frame.blink);
        gl.uniform1f(this.eyeU.uEyelidTopY, geo.eyelidTopY);
        gl.uniform1f(this.eyeU.uEyelidClosedY, geo.eyelidClosedY);
        gl.uniform1f(this.eyeU.uOpacity, opacity);

        const grid = this.grids.quad;
        gl.bindVertexArray(grid.vao);
        gl.drawElements(gl.TRIANGLES, grid.count, gl.UNSIGNED_SHORT, 0);
      };

      // --- A. Render Saber (either idle 5-layer full rig or dynamic pose mesh) ---
      const sp = spec.sprites;
      if (frame.drawPose === 'idle') {
        // z=10: ribbon_tails behind right hair
        drawMesh('knight_rig', sp.ribbon_tails.src, sp.ribbon_tails.dst, 'ribbon', 2, {
          px: -frame.yaw * 5.2,
          py: -frame.pitch * 2.6,
        });

        // z=20: body_base (L1 Clean Face + soft-body hair tips & starlight cape)
        drawMesh('knight_rig', sp.body_base.src, sp.body_base.dst, 'body', 1);

        // z=28: blush_overlay
        if (frame.blushAlpha > 0.01 && sp.blush_overlay) {
          drawMesh('knight_rig', sp.blush_overlay.src, sp.blush_overlay.dst, 'quad', 0, {
            headAttached: true,
            px: frame.blushParallaxX,
            py: frame.blushParallaxY,
            opacity: frame.blushAlpha,
          });
        }

        // z=30-31: L2 + L3 + L4 Eyes
        const smileMix = frame.smileEyeMix;
        const closedMix = frame.closedEyeMix;
        const openMix = clamp(1 - Math.max(smileMix, closedMix), 0, 1);

        if (openMix > 0.01) {
          for (const side of ['left', 'right']) {
            drawEye(side, openMix);
            // L4 Upper Eyelash with 4A crease-trim & arc compression during mid-blink
            const geo = spec.facialStack.eyes[side];
            const elSp = sp[`eyelid_${side}`];
            if (elSp && geo) {
              if (frame.blink <= 0.01) {
                drawMesh('knight_rig', elSp.src, elSp.dst, 'quad', 0, {
                  headAttached: true,
                  px: frame.eyeParallaxX,
                  py: frame.eyeParallaxY,
                  opacity: openMix,
                });
              } else {
                const scaleY = Math.max(0.46, 1.0 - 0.50 * frame.blink);
                const newH = Math.max(10, elSp.dst.h * scaleY);
                const shiftY = (geo.eyelidClosedY - geo.eyelidTopY) * frame.blink * 0.84;
                const squashedDst = {
                  x: elSp.dst.x,
                  y: elSp.dst.y + shiftY,
                  w: elSp.dst.w,
                  h: newH,
                };
                drawMesh('knight_rig', elSp.src, squashedDst, 'quad', 0, {
                  headAttached: true,
                  px: frame.eyeParallaxX,
                  py: frame.eyeParallaxY,
                  opacity: openMix,
                  creaseTrimPx: 8.0,
                });
              }
            }
          }
        }

        if (closedMix > 0.01 && smileMix < 0.99) {
          const effClosed = closedMix * (1 - smileMix);
          for (const side of ['left', 'right']) {
            const clSp = sp[`eye_closed_${side}`];
            if (clSp) {
              drawMesh('knight_rig', clSp.src, clSp.dst, 'quad', 0, {
                headAttached: true,
                px: frame.eyeParallaxX,
                py: frame.eyeParallaxY,
                opacity: effClosed,
              });
            }
          }
        }

        if (smileMix > 0.01) {
          for (const side of ['left', 'right']) {
            const smSp = sp[`eye_closed_smile_${side}`];
            if (smSp) {
              drawMesh('knight_rig', smSp.src, smSp.dst, 'quad', 0, {
                headAttached: true,
                px: frame.eyeParallaxX,
                py: frame.eyeParallaxY,
                opacity: smileMix,
              });
            }
          }
        }

        // z=34: L4 Mouth (45ms crossfade + gentle jaw dip & elastic scale)
        const drawMouthIndex = (idx, alpha) => {
          const mSp = sp[`mouth_${idx}`];
          if (!mSp || alpha <= 0.01) return;
          const mDst = {
            x: mSp.dst.x,
            y: mSp.dst.y + frame.jawDipY,
            w: mSp.dst.w,
            h: mSp.dst.h,
          };
          drawMesh('knight_rig', mSp.src, mDst, 'quad', 0, {
            headAttached: true,
            px: frame.eyeParallaxX * 0.92,
            py: frame.eyeParallaxY * 0.92,
            pivotX: mDst.x + mDst.w * 0.5,
            pivotY: mDst.y + mDst.h * 0.45,
            scaleY: frame.mouthScaleY,
            opacity: alpha,
          });
        };
        if (frame.mouthCrossfade < 0.99 && frame.prevMouthIndex !== frame.mouthIndex) {
          drawMouthIndex(frame.prevMouthIndex, 1 - frame.mouthCrossfade);
        }
        drawMouthIndex(frame.mouthIndex, frame.mouthCrossfade);

        // z=40: L5 front_bangs_overlay ALWAYS renders ABOVE eyes & eyelids!
        if (sp.front_bangs_overlay) {
          drawMesh('knight_rig', sp.front_bangs_overlay.src, sp.front_bangs_overlay.dst, 'bangs', 4, {
            px: frame.bangsParallaxX,
            py: frame.bangsParallaxY,
          });
        }

        // z=42: Translucent expression brows (single layer -> zero double-brow!)
        const browSp = sp[frame.browKey] || sp.brow_normal;
        if (browSp) {
          const bDst = {
            x: browSp.dst.x,
            y: browSp.dst.y + frame.browDy,
            w: browSp.dst.w,
            h: browSp.dst.h,
          };
          drawMesh('knight_rig', browSp.src, bDst, 'quad', 0, {
            headAttached: true,
            px: frame.bangsParallaxX * 0.96,
            py: frame.bangsParallaxY * 0.96,
          });
        }

        // z=45: Top Ahoge cowlick
        if (sp.ahoge) {
          drawMesh('knight_rig', sp.ahoge.src, sp.ahoge.dst, 'ahoge', 3, {
            px: frame.yaw * 2.0,
            py: frame.pitch * 1.0,
          });
        }
      } else {
        // Articulated Pose Sprite + Independent Moving Parts (wave / read / sword / sleep / leap / command / note / guard)
        const pSp = resolvePoseSpec(spec, frame.drawPose);
        if (pSp) {
          const atlasKey = resolvePoseAtlasKey(pSp);
          const pDst = computePoseDestRect(spec, frame.drawPose, pSp);
          const meta = computePoseKinematicsMeta(frame.drawPose, pSp, frame);
          const pa = frame.poseAnim || {dy: 0, rot: 0, sx: 1, sy: 1};
          const rx = frame.rootXform;
          const poseRootXform = [rx[0] * pa.sx, rx[1] * pa.sy, rx[2] + pa.dy, rx[3] + pa.rot];
          const poseRootPivot = [pDst.footX, pDst.footY];

          const sortedParts = Array.isArray(pSp.parts)
            ? [...pSp.parts].sort((a, b) => (a.zOrder || 0) - (b.zOrder || 0))
            : [];
          const drawPosePart = part => {
            if (!part || !part.src || !part.localDst) return;
            const partAnim = computePosePartAnim(frame.drawPose, part, frame, meta, pSp);
            if (partAnim.opacity <= 0.005) return;
            const partDst = computePosePartDst(pDst, pSp, part);
            const partAtlas = part.atlas || atlasKey;
            drawMesh(partAtlas, part.src, partDst, 'quad', 0, {
              rootXform: poseRootXform,
              rootPivot: poseRootPivot,
              pivotX: partDst.pivotX,
              pivotY: partDst.pivotY,
              angleRad: partAnim.angleRad,
              scaleX: partAnim.scale,
              scaleY: partAnim.scale,
              px: partAnim.dx,
              py: partAnim.dy,
              opacity: partAnim.opacity,
            });
          };

          for (const part of sortedParts) {
            if ((part.zOrder || 0) < 0) drawPosePart(part);
          }
          drawMesh(atlasKey, pSp.src, pDst, 'pose', 5, {
            rootXform: poseRootXform,
            rootPivot: poseRootPivot,
            pivotX: meta.chinUvY,
            pivotY: meta.anchorX,
            px: meta.footLockUvY,
            py: meta.capeWindGain,
            pz: meta.poseKind,
            pw: meta.headNodDy,
          });
          for (const part of sortedParts) {
            if ((part.zOrder || 0) >= 0) drawPosePart(part);
          }
        }
      }

      // --- B. Independent Articulated Star-Crown Penguin Companion Sub-Rig ---
      if (frame.showPenguin && spec.penguin) {
        const pSpec = spec.penguin;
        const pSprites = pSpec.sprites;
        const pState = frame.penguin;
        const pScale = pState.scale;
        const pFootX = pState.footX;
        const pFootY = pState.footY;
        const mapPengDst = dst => ({
          x: pFootX + (dst.x - pSpec.coordinateSpace.centerX) * pScale,
          y: pFootY + (dst.y - pSpec.coordinateSpace.footBaseY) * pScale,
          w: dst.w * pScale,
          h: dst.h * pScale,
        });
        const mapPengPivot = pt => [
          pFootX + (pt[0] - pSpec.coordinateSpace.centerX) * pScale,
          pFootY + (pt[1] - pSpec.coordinateSpace.footBaseY) * pScale,
        ];
        const pengFootX = pFootX + pState.offsetX;
        const pengFootY = pFootY + pState.offsetY;
        const pengRootXform = [pState.scaleX, pState.scaleY, pState.hopY, pState.tilt];
        const pengRootPivot = [pengFootX, pengFootY];

        const drawPengSprite = (key, opts = {}) => {
          const item = pSprites[key];
          if (!item) return;
          const opacity = opts.opacity === undefined ? 1 : opts.opacity;
          if (opacity <= 0.005) return;
          const base = mapPengDst(item.dst);
          const shiftedDst = {
            x: base.x + pState.offsetX,
            y: base.y + pState.offsetY,
            w: base.w,
            h: base.h,
          };
          const pv = opts.pivot ? mapPengPivot(opts.pivot) : [pFootX, pFootY];
          drawMesh('penguin_rig', item.src, shiftedDst, 'quad', 0, {
            rootXform: pengRootXform,
            rootPivot: pengRootPivot,
            pivotX: pv[0] + pState.offsetX,
            pivotY: pv[1] + pState.offsetY,
            angleRad: opts.angleRad || 0,
            opacity,
          });
        };

        // z=5 & z=6: Left & Right articulated wings BEHIND wingless penguin_body!
        drawPengSprite('penguin_wing_left', {
          pivot: pSpec.pivots.left_wing,
          angleRad: (pState.wingLeftDeg * Math.PI) / 180,
        });
        drawPengSprite('penguin_wing_right', {
          pivot: pSpec.pivots.right_wing,
          angleRad: (pState.wingRightDeg * Math.PI) / 180,
        });
        // z=10: Wingless smooth-armpit penguin body
        drawPengSprite('penguin_body');
        // z=15: Cheek blush
        if (pState.blush > 0.01) {
          drawPengSprite('penguin_blush_overlay', {opacity: pState.blush});
        }
        // z=20: Smile / Blink eye overlay
        if (pState.eyeMode === 'smile') {
          drawPengSprite('penguin_eyes_smile', {opacity: 1});
        } else if (pState.eyeMode === 'blink') {
          drawPengSprite('penguin_eyes_blink', {opacity: 1});
        }
      }

      // --- C. Procedural Starlight FX (Pose-Transition Ring, Sparkles, Thinking Dots, Sleep Zzz) ---
      const fxVerts = [];
      const toCanvas = (cx1024, cy1024) => [
        (cx1024 - frame.originX) * stScale + stCenterX,
        (cy1024 - frame.originY) * stScale + stCenterY,
      ];

      // Pose transition dual gold-blue star ring sweep
      if (frame.poseFx.ringAlpha > 0.01) {
        const [rcx, rcy] = toCanvas(508, 540);
        const rPx = frame.poseFx.ringRadius * stScale;
        buildRingArcVerts(
          fxVerts, rcx, rcy, rPx, rPx * 0.42,
          -0.28 + frame.poseFx.ringSweep,
          Math.max(2.2, 5.2 * stScale),
          [0.95, 0.84, 0.56, frame.poseFx.ringAlpha * 0.88],
          52,
        );
        buildRingArcVerts(
          fxVerts, rcx, rcy, rPx * 0.88, rPx * 0.36,
          0.35 - frame.poseFx.ringSweep * 0.8,
          Math.max(1.8, 3.8 * stScale),
          [0.48, 0.74, 1.0, frame.poseFx.ringAlpha * 0.78],
          44,
        );
      }

      // Burst & ambient starlight particles
      for (const pt of frame.particles) {
        if (pt.alpha <= 0.01) continue;
        const [px, py] = toCanvas(pt.x, pt.y);
        buildStarVerts(fxVerts, px, py, pt.size * stScale, [pt.r, pt.g, pt.b, pt.alpha]);
      }

      // Thinking expression restrained starlight dots
      if (frame.thinkingDots > 0.02 && frame.drawPose === 'idle') {
        for (let i = 0; i < 3; i++) {
          const pulse = 0.45 + 0.55 * Math.sin(frame.timeSec * 3.1 - i * 0.9);
          const [dx, dy] = toCanvas(670 + i * 26, 206 - i * 16 + Math.sin(frame.timeSec * 2.2 + i) * 4);
          buildStarVerts(fxVerts, dx, dy, (7.5 + i * 2.2) * stScale, [0.95, 0.86, 0.62, frame.thinkingDots * pulse * 0.85]);
        }
      }

      const dynFx = resolvePoseDynamicFxPoints(spec, frame);

      // Sword pose: luminous starlight gleam sweeping dynamically along rotating Avalon blade
      if (frame.drawPose === 'sword' && dynFx?.swordTip && dynFx?.swordGuard) {
        const [tx, ty] = dynFx.swordTip;
        const [gx, gy] = dynFx.swordGuard;
        const sweepT = ((frame.timeSec * 0.72) % 1 + 1) % 1;
        const s0 = clamp(sweepT - 0.16, 0, 1);
        const s1 = clamp(sweepT + 0.16, 0, 1);
        const [ax, ay] = toCanvas(lerp(gx, tx, s0), lerp(gy, ty, s0));
        const [bx, by] = toCanvas(lerp(gx, tx, s1), lerp(gy, ty, s1));
        const sweepAl = Math.sin(sweepT * Math.PI) * 0.85;
        buildLineSegmentVerts(fxVerts, ax, ay, bx, by, Math.max(2.2, 6.5 * stScale), [0.76, 0.91, 1.0, sweepAl]);
        const [cxTip, cyTip] = toCanvas(tx, ty);
        const tipPulse = 0.45 + 0.55 * Math.sin(frame.timeSec * 4.2);
        buildStarVerts(fxVerts, cxTip, cyTip, (11 + tipPulse * 5) * stScale, [0.98, 0.90, 0.68, 0.82 * tipPulse]);
      }

      // Read pose: delicate starlight motes floating up gently from open pages
      if (frame.drawPose === 'read' && dynFx?.readBook) {
        const [bx0, by0] = dynFx.readBook;
        for (let i = 0; i < 4; i++) {
          const cyc = ((frame.timeSec * 0.36 + i * 0.25) % 1 + 1) % 1;
          const al = Math.sin(cyc * Math.PI) * 0.74;
          const [rx, ry] = toCanvas(bx0 + (i - 1.5) * 34 + Math.sin(cyc * 4.2 + i) * 10, by0 - cyc * 96);
          buildStarVerts(fxVerts, rx, ry, (5.5 + (1 - cyc) * 3.5) * stScale, i % 2 === 0 ? [0.96, 0.87, 0.62, al] : [0.64, 0.86, 1.0, al]);
        }
      }

      // Sleep pose soft ascending starlight Zzz anchored to unified head position
      if (frame.drawPose === 'sleep') {
        const [sx0, sy0] = dynFx?.sleepHeadTop || [640, 490];
        for (let i = 0; i < 3; i++) {
          const cyc = ((frame.timeSec * 0.34 + i * 0.33) % 1 + 1) % 1;
          const alpha = Math.sin(cyc * Math.PI) * 0.84;
          const [zx, zy] = toCanvas(sx0 + cyc * 58 + Math.sin(cyc * 5.0 + i) * 9, sy0 - cyc * 140);
          const sz = (16 + cyc * 14) * stScale;
          buildLetterZVerts(fxVerts, zx, zy, sz, [0.76, 0.87, 1.0, alpha]);
        }
      }

      // Leap pose: airborne gold-blue starlight arc trail beneath feet & billowing cape
      if (frame.drawPose === 'leap') {
        const [lx0, ly0] = dynFx?.leapTrail || [508, 760];
        const [lcx, lcy] = toCanvas(lx0, ly0);
        const arcPulse = 0.65 + 0.35 * Math.sin(frame.timeSec * 4.4);
        buildRingArcVerts(
          fxVerts, lcx, lcy, 232 * stScale, 70 * stScale,
          -0.32 + frame.timeSec * 0.55,
          Math.max(1.8, 3.6 * stScale),
          [0.96, 0.84, 0.56, 0.56 * arcPulse],
          40,
        );
        buildRingArcVerts(
          fxVerts, lcx, lcy + 14 * stScale, 196 * stScale, 58 * stScale,
          -0.26 - frame.timeSec * 0.42,
          Math.max(1.4, 2.6 * stScale),
          [0.48, 0.76, 1.0, 0.50 * arcPulse],
          36,
        );
        for (let i = 0; i < 6; i++) {
          const cyc = ((frame.timeSec * 0.85 + i / 6) % 1 + 1) % 1;
          const ang = Math.PI * 0.72 + cyc * Math.PI * 0.78;
          const [sx, sy] = toCanvas(lx0 + Math.cos(ang) * (198 + (i % 2) * 32), ly0 + Math.sin(ang) * 72);
          const al = Math.sin(cyc * Math.PI) * 0.88;
          const isGold = i % 2 === 0;
          buildStarVerts(fxVerts, sx, sy, (8 + (i % 3) * 3.2) * stScale, isGold ? [0.97, 0.85, 0.56, al] : [0.54, 0.80, 1.0, al]);
        }
      }

      // Command pose: rotating gold-blue astrolabe ring synced dynamically to floating command_ring part
      if (frame.drawPose === 'command') {
        const [cx0, cy0, rSc] = dynFx?.commandRing || [205, 411, 1];
        const [ccx, ccy] = toCanvas(cx0, cy0);
        buildRingArcVerts(
          fxVerts, ccx, ccy, 120 * rSc * stScale, 46 * rSc * stScale,
          -0.38 + frame.timeSec * 0.55,
          Math.max(1.6, 3.2 * stScale),
          [0.95, 0.83, 0.54, 0.66],
          40,
        );
        buildRingArcVerts(
          fxVerts, ccx, ccy, 92 * rSc * stScale, 36 * rSc * stScale,
          -0.28 - frame.timeSec * 0.72,
          Math.max(1.3, 2.4 * stScale),
          [0.48, 0.76, 1.0, 0.60],
          34,
        );
        for (let i = 0; i < 4; i++) {
          const ang = frame.timeSec * 1.45 + (i * Math.PI) / 2;
          const lx = Math.cos(ang) * 112 * rSc;
          const ly = Math.sin(ang) * 42 * rSc;
          const cR = Math.cos(-0.38);
          const sR = Math.sin(-0.38);
          const [mx, my] = toCanvas(cx0 + lx * cR - ly * sR, cy0 + lx * sR + ly * cR);
          const pulse = 0.55 + 0.45 * Math.sin(frame.timeSec * 3.4 + i);
          buildStarVerts(fxVerts, mx, my, (7.5 + (i % 2) * 2.2) * stScale, i % 2 === 0 ? [0.98, 0.86, 0.58, pulse * 0.9] : [0.56, 0.82, 1.0, pulse * 0.85]);
        }
      }

      // Note pose: delicate pale-blue quill stardust rising from live writing nib
      if (frame.drawPose === 'note') {
        const [nx0, ny0] = dynFx?.noteNib || [374, 572];
        for (let i = 0; i < 5; i++) {
          const cyc = ((frame.timeSec * 0.58 + i * 0.2) % 1 + 1) % 1;
          const al = Math.sin(cyc * Math.PI) * 0.86;
          const [nx, ny] = toCanvas(nx0 + Math.sin(cyc * 5.2 + i * 1.4) * 16 - cyc * 18, ny0 - cyc * 114);
          const sz = (6.0 + (1 - cyc) * 4.0) * stScale;
          buildStarVerts(fxVerts, nx, ny, sz, i % 3 === 0 ? [0.96, 0.87, 0.62, al] : [0.64, 0.86, 1.0, al]);
        }
      }

      // Guard pose: pulsing gold-blue star shield ward rings anchored dynamically to moving guard_shield
      if (frame.drawPose === 'guard') {
        const [gx0, gy0, gSc] = dynFx?.guardShield || [259, 615, 1];
        const pulse = 0.72 + 0.28 * Math.sin(frame.timeSec * 3.15);
        const radScale = gSc * (1.0 + 0.026 * Math.sin(frame.timeSec * 3.15));
        const [gcx, gcy] = toCanvas(gx0, gy0);
        buildRingArcVerts(
          fxVerts, gcx, gcy, 138 * radScale * stScale, 156 * radScale * stScale,
          frame.timeSec * 0.35,
          Math.max(1.8, 3.6 * stScale),
          [0.95, 0.82, 0.52, 0.62 * pulse],
          44,
        );
        buildRingArcVerts(
          fxVerts, gcx, gcy, 112 * radScale * stScale, 128 * radScale * stScale,
          -frame.timeSec * 0.48,
          Math.max(1.4, 2.6 * stScale),
          [0.46, 0.76, 1.0, 0.58 * pulse],
          38,
        );
        for (let i = 0; i < 6; i++) {
          const ang = frame.timeSec * 0.6 + (i * Math.PI) / 3;
          const [sx, sy] = toCanvas(gx0 + Math.cos(ang) * 132 * radScale, gy0 + Math.sin(ang) * 148 * radScale);
          buildStarVerts(fxVerts, sx, sy, 7.2 * stScale, i % 2 === 0 ? [0.97, 0.86, 0.58, 0.84 * pulse] : [0.54, 0.82, 1.0, 0.80 * pulse]);
        }
      }

      if (fxVerts.length > 0) {
        gl.useProgram(this.fxProg);
        gl.uniform2f(this.fxU.uStageSize, cw, ch);
        gl.bindVertexArray(this.fxVao);
        gl.bindBuffer(gl.ARRAY_BUFFER, this.fxVbo);
        gl.bufferData(gl.ARRAY_BUFFER, new Float32Array(fxVerts), gl.DYNAMIC_DRAW);
        gl.drawArrays(gl.TRIANGLES, 0, fxVerts.length / 6);
      }

      gl.bindVertexArray(null);
      return true;
    }

    destroy() {
      if (this.canvas && typeof this.canvas.removeEventListener === 'function') {
        this.canvas.removeEventListener('webglcontextlost', this._boundLost, false);
        this.canvas.removeEventListener('webglcontextrestored', this._boundRestored, false);
      }
      const gl = this.gl;
      if (gl && !(typeof gl.isContextLost === 'function' && gl.isContextLost())) {
        for (const t of Object.values(this.textures)) {
          if (t?.tex) gl.deleteTexture(t.tex);
        }
        for (const g of Object.values(this.grids)) {
          if (g?.vao) gl.deleteVertexArray(g.vao);
          if (g?.vbo) gl.deleteBuffer(g.vbo);
          if (g?.ebo) gl.deleteBuffer(g.ebo);
        }
        if (this.fxVao) gl.deleteVertexArray(this.fxVao);
        if (this.fxVbo) gl.deleteBuffer(this.fxVbo);
        if (this.meshProg) gl.deleteProgram(this.meshProg);
        if (this.eyeProg) gl.deleteProgram(this.eyeProg);
        if (this.fxProg) gl.deleteProgram(this.fxProg);
      }
      this.textures = {};
      this.grids = {};
      this.gl = null;
      this.ready = false;
    }
  }

  /* ==========================================================================
   * 9. High-Precision Shared-Skeleton Canvas 2D Backend (Zero WebGL2 Contexts)
   * ========================================================================== */
  class Canvas2DRigBackend {
    constructor(canvas) {
      this.canvas = canvas;
      this.ctx = canvas && typeof canvas.getContext === 'function' ? canvas.getContext('2d') : null;
      this._eyeScratch = null;
      this._eyeCtx = null;
      this._lidScratch = null;
      this._lidCtx = null;
    }

    _ensureScratch(propCanvas, propCtx, w, h) {
      if (!this[propCanvas] && typeof document !== 'undefined' && typeof document.createElement === 'function') {
        this[propCanvas] = document.createElement('canvas');
        this[propCtx] = this[propCanvas].getContext ? this[propCanvas].getContext('2d') : null;
      }
      const c = this[propCanvas];
      if (!c || !this[propCtx]) return null;
      if (c.width !== w || c.height !== h) {
        c.width = w;
        c.height = h;
      }
      return this[propCtx];
    }

    _drawFourPointStar(ctx, x, y, r, rgba) {
      if (rgba[3] <= 0.01 || r <= 0.5) return;
      const inner = r * 0.28;
      ctx.save();
      ctx.globalAlpha = clamp(rgba[3], 0, 1);
      ctx.fillStyle = `rgb(${Math.round(rgba[0] * 255)}, ${Math.round(rgba[1] * 255)}, ${Math.round(rgba[2] * 255)})`;
      ctx.translate(x, y);
      ctx.beginPath();
      ctx.moveTo(0, -r);
      ctx.lineTo(inner, -inner);
      ctx.lineTo(r, 0);
      ctx.lineTo(inner, inner);
      ctx.lineTo(0, r);
      ctx.lineTo(-inner, inner);
      ctx.lineTo(-r, 0);
      ctx.lineTo(-inner, -inner);
      ctx.closePath();
      ctx.fill();
      ctx.restore();
    }

    render(frame, externalCtx = null) {
      if (isMinimalBrandAssetsMode()) return false;
      const ctx = externalCtx || this.ctx;
      const spec = frame.spec;
      const imgs = frame.images;
      if (
        !ctx || !spec
        || !isValidAtlasImage(imgs?.knight_rig, MIN_ATLAS_DIMENSION)
        || !isValidAtlasImage(imgs?.knight_poses, MIN_ATLAS_DIMENSION)
        || !isValidAtlasImage(imgs?.penguin_rig, MIN_ATLAS_DIMENSION)
      ) return false;

      if (!externalCtx && this.canvas) {
        if (this.canvas.width !== frame.pixelW || this.canvas.height !== frame.pixelH) {
          this.canvas.width = frame.pixelW;
          this.canvas.height = frame.pixelH;
        }
      }

      ctx.save();
      if (!externalCtx) {
        ctx.setTransform(1, 0, 0, 1, 0, 0);
        ctx.clearRect(0, 0, frame.pixelW, frame.pixelH);
        ctx.scale(frame.dpr, frame.dpr);
      }

      const sp = spec.sprites;
      const stScale = frame.stageScale;
      const cx = frame.stageCenterX;
      const cy = frame.stageCenterY;

      // Map canonical 1024 space directly onto canvas CSS coordinates
      ctx.save();
      ctx.translate(cx, cy);
      ctx.scale(stScale, stScale);
      ctx.translate(-frame.originX, -frame.originY);

      // Apply Saber root transform around foot anchor (508, 948)
      const [rootSx, rootSy, rootDy, rootRot] = frame.rootXform;
      ctx.save();
      ctx.translate(508, 948 + rootDy);
      ctx.rotate(rootRot);
      ctx.scale(rootSx, rootSy);
      ctx.translate(-508, -948);

      const enterHeadSpace = (px = 0, py = 0) => {
        ctx.save();
        ctx.translate(508 + frame.headTx + px, 456 + frame.headTy + py);
        ctx.rotate(frame.headRot);
        ctx.translate(-508, -456);
      };

      const drawSprite = (img, item, dstOverride = null, alpha = 1) => {
        if (!item || alpha <= 0.005) return;
        const s = item.src;
        const d = dstOverride || item.dst;
        ctx.save();
        ctx.globalAlpha = clamp(alpha, 0, 1);
        ctx.drawImage(img, s.x, s.y, s.w, s.h, d.x, d.y, d.w, d.h);
        ctx.restore();
      };

      const krImg = imgs.knight_rig;
      const kpImg = imgs.knight_poses;
      const pgImg = imgs.penguin_rig;

      if (frame.drawPose === 'idle') {
        // z=10: ribbon_tails behind right hair
        enterHeadSpace(-frame.yaw * 5.2, -frame.pitch * 2.6);
        ctx.save();
        ctx.translate(676, 264);
        ctx.rotate(frame.springRibbon * 0.24 + Math.sin(frame.timeSec * 2.2) * 0.04);
        ctx.translate(-676, -264);
        drawSprite(krImg, sp.ribbon_tails);
        ctx.restore();
        ctx.restore();

        // z=20: body_base with smooth neck-shoulder transition (zero y=472 seam!) & grounded breathing
        const chestB = Math.sin(frame.breathPhase) * frame.breathAmp;
        const bodyDst = sp.body_base.dst;
        const bodySrc = sp.body_base.src;
        const headEndY = 452;
        const neckEndY = 516;
        const bodyBottomY = bodyDst.y + bodyDst.h;
        const headH = headEndY - bodyDst.y;
        const neckH = neckEndY - headEndY;
        const lowerH = bodyBottomY - neckEndY;

        // 2a. Grounded torso & cape (y >= 516): feet anchored solid, subtle chest breathing expansion
        const lowerSlices = 8;
        for (let i = 0; i < lowerSlices; i++) {
          const t0 = i / lowerSlices;
          const t1 = (i + 1) / lowerSlices;
          const yMid = neckEndY + (t0 + t1) * 0.5 * lowerH;
          const wFoot = 1.0 - smoothstep(835, 915, yMid);
          const wChest = (1.0 - smoothstep(575, 790, yMid)) * smoothstep(465, 520, yMid);
          const sy = bodySrc.y + (neckEndY - bodyDst.y) + t0 * lowerH;
          const sh = (t1 - t0) * lowerH + (i < lowerSlices - 1 ? 1.0 : 0);
          const dy = neckEndY + t0 * lowerH - chestB * 2.1 * wFoot;
          const dh = (t1 - t0) * lowerH + (i < lowerSlices - 1 ? 1.0 : 0);
          const breathExpand = 1 + chestB * 0.011 * wChest;
          const leanX = frame.yaw * 2.2 * wFoot;
          const leanY = frame.pitch * 0.9 * wFoot;
          ctx.save();
          ctx.translate(508 + leanX, dy + leanY);
          ctx.scale(breathExpand, 1);
          ctx.drawImage(krImg, bodySrc.x, sy, bodySrc.w, sh, bodyDst.x - 508, 0, bodyDst.w, dh);
          ctx.restore();
        }

        // 2b. Smooth neck-shoulder blend (y = 452..516): interpolates head transform -> torso seamlessly!
        const neckSlices = 6;
        for (let i = neckSlices - 1; i >= 0; i--) {
          const t0 = i / neckSlices;
          const t1 = (i + 1) / neckSlices;
          const wH = 1.0 - smoothstep(0, 1, (t0 + t1) * 0.5);
          const wB = 1.0 - wH;
          const sy = bodySrc.y + headH + t0 * neckH;
          const sh = (t1 - t0) * neckH + 1.4;
          const dy = headEndY + t0 * neckH;
          const dh = (t1 - t0) * neckH + 1.4;
          const tx = (frame.headTx + frame.yaw * 2.0) * wH + frame.yaw * 2.2 * wB;
          const ty = (frame.headTy + frame.pitch * 1.0) * wH + (frame.pitch * 0.9 - chestB * 2.1) * wB;
          ctx.save();
          ctx.translate(508 + tx, 456 + ty);
          ctx.rotate(frame.headRot * wH);
          ctx.translate(-508, -456);
          ctx.drawImage(krImg, bodySrc.x, sy, bodySrc.w, sh, bodyDst.x, dy, bodyDst.w, dh);
          ctx.restore();
        }

        // 2c. Rigid head + clean face (y <= 452): pixel-exact lock to L2-L5 facial stack
        enterHeadSpace(frame.yaw * 2.0, frame.pitch * 1.0);
        ctx.drawImage(krImg, bodySrc.x, bodySrc.y, bodySrc.w, headH + 1.5, bodyDst.x, bodyDst.y, bodyDst.w, headH + 1.5);
        ctx.restore();

        // z=28: blush_overlay
        if (frame.blushAlpha > 0.01 && sp.blush_overlay) {
          enterHeadSpace(frame.blushParallaxX, frame.blushParallaxY);
          drawSprite(krImg, sp.blush_overlay, null, frame.blushAlpha);
          ctx.restore();
        }

        // z=30-31: L2 Sclera + L3 Iris (strict source-atop clip!) + Curved Blink + L4 Lash
        const smileMix = frame.smileEyeMix;
        const closedMix = frame.closedEyeMix;
        const openMix = clamp(1 - Math.max(smileMix, closedMix), 0, 1);

        enterHeadSpace(frame.eyeParallaxX, frame.eyeParallaxY);
        if (openMix > 0.01) {
          for (const side of ['left', 'right']) {
            const geo = spec.facialStack.eyes[side];
            const ew = sp[`eye_white_${side}`];
            const ir = sp[`iris_${side}`];
            const el = sp[`eyelid_${side}`];
            const sk = sp.eye_sparkle;
            if (!geo || !ew || !ir) continue;

            const gx = frame.gazeX * geo.maxGazeOffset[0];
            const gy = frame.gazeY * geo.maxGazeOffset[1];
            const ectx = this._ensureScratch('_eyeScratch', '_eyeCtx', ew.dst.w, ew.dst.h);
            if (ectx) {
              ectx.save();
              ectx.setTransform(1, 0, 0, 1, 0, 0);
              ectx.clearRect(0, 0, ew.dst.w, ew.dst.h);
              // L2 Sclera
              ectx.globalCompositeOperation = 'source-over';
              ectx.drawImage(krImg, ew.src.x, ew.src.y, ew.src.w, ew.src.h, 0, 0, ew.dst.w, ew.dst.h);
              // L3 Iris strictly clipped to L2 sclera shape!
              ectx.globalCompositeOperation = 'source-atop';
              const irRelX = (ir.dst.x + gx) - ew.dst.x;
              const irRelY = (ir.dst.y + gy) - ew.dst.y;
              const sc = frame.irisScale;
              const iw = ir.dst.w * sc;
              const ih = ir.dst.h * sc;
              ectx.drawImage(
                krImg, ir.src.x, ir.src.y, ir.src.w, ir.src.h,
                irRelX + (ir.dst.w - iw) * 0.5,
                irRelY + (ir.dst.h - ih) * 0.5,
                iw,
                ih,
              );
              if (frame.sparkleAlpha > 0.01 && sk) {
                ectx.globalAlpha = clamp(frame.sparkleAlpha, 0, 1);
                const spX = irRelX + (ir.dst.w - sk.src.w) * 0.5 + frame.sparkleLagX * geo.maxGazeOffset[0] * 0.28;
                const spY = irRelY + (ir.dst.h - sk.src.h) * 0.5 + frame.sparkleLagY * geo.maxGazeOffset[1] * 0.28;
                ectx.drawImage(krImg, sk.src.x, sk.src.y, sk.src.w, sk.src.h, spX, spY, sk.src.w, sk.src.h);
                ectx.globalAlpha = 1;
              }
              // Exact 4A curved blink upper-lid clip: control point (cutY - arch) places midpoint at exact cutY!
              if (frame.blink > 0.01) {
                const cutY = lerp(geo.eyelidTopY, geo.eyelidClosedY, frame.blink) + 1.5 - ew.dst.y;
                const arch = 3.5 * (1.0 - 0.55 * frame.blink);
                ectx.globalCompositeOperation = 'destination-out';
                ectx.beginPath();
                ectx.moveTo(-2, -2);
                ectx.lineTo(ew.dst.w + 2, -2);
                ectx.lineTo(ew.dst.w + 2, cutY + arch + 1.2);
                ectx.quadraticCurveTo(ew.dst.w * 0.5, cutY - arch + 1.2, -2, cutY + arch + 1.2);
                ectx.closePath();
                ectx.fillStyle = '#000000';
                ectx.fill();
              }
              ectx.restore();
              ctx.save();
              ctx.globalAlpha = openMix;
              ctx.drawImage(this._eyeScratch, ew.dst.x, ew.dst.y, ew.dst.w, ew.dst.h);
              ctx.restore();
            }

            // L4 Upper Eyelash (crease-trimmed when blinking -> zero double-lid ghost!)
            if (el) {
              if (frame.blink <= 0.01) {
                drawSprite(krImg, el, null, openMix);
              } else {
                const lctx = this._ensureScratch('_lidScratch', '_lidCtx', el.src.w, el.src.h);
                const scaleY = Math.max(0.46, 1.0 - 0.50 * frame.blink);
                const newH = Math.max(10, el.dst.h * scaleY);
                const shiftY = (geo.eyelidClosedY - geo.eyelidTopY) * frame.blink * 0.84;
                if (lctx) {
                  lctx.save();
                  lctx.setTransform(1, 0, 0, 1, 0, 0);
                  lctx.clearRect(0, 0, el.src.w, el.src.h);
                  lctx.globalCompositeOperation = 'source-over';
                  lctx.drawImage(krImg, el.src.x, el.src.y, el.src.w, el.src.h, 0, 0, el.src.w, el.src.h);
                  lctx.globalCompositeOperation = 'destination-out';
                  const g = lctx.createLinearGradient(0, 0, 0, 13);
                  g.addColorStop(0, 'rgba(0,0,0,1)');
                  g.addColorStop(0.62, 'rgba(0,0,0,1)');
                  g.addColorStop(1, 'rgba(0,0,0,0)');
                  lctx.fillStyle = g;
                  lctx.fillRect(0, 0, el.src.w, 14);
                  lctx.restore();
                  ctx.save();
                  ctx.globalAlpha = openMix;
                  ctx.drawImage(this._lidScratch, 0, 0, el.src.w, el.src.h, el.dst.x, el.dst.y + shiftY, el.dst.w, newH);
                  ctx.restore();
                } else {
                  drawSprite(krImg, el, {x: el.dst.x, y: el.dst.y + shiftY, w: el.dst.w, h: newH}, openMix);
                }
              }
            }
          }
        }

        if (closedMix > 0.01 && smileMix < 0.99) {
          const eff = closedMix * (1 - smileMix);
          drawSprite(krImg, sp.eye_closed_left, null, eff);
          drawSprite(krImg, sp.eye_closed_right, null, eff);
        }
        if (smileMix > 0.01) {
          drawSprite(krImg, sp.eye_closed_smile_left, null, smileMix);
          drawSprite(krImg, sp.eye_closed_smile_right, null, smileMix);
        }
        ctx.restore();

        // z=34: L4 Mouth (45ms crossfade + jaw dip + micro-scale)
        enterHeadSpace(frame.eyeParallaxX * 0.92, frame.eyeParallaxY * 0.92);
        const drawMouth2d = (idx, alpha) => {
          const mSp = sp[`mouth_${idx}`];
          if (!mSp || alpha <= 0.01) return;
          const mx = mSp.dst.x + mSp.dst.w * 0.5;
          const my = mSp.dst.y + frame.jawDipY + mSp.dst.h * 0.45;
          ctx.save();
          ctx.translate(mx, my);
          ctx.scale(1, frame.mouthScaleY);
          ctx.translate(-mx, -my);
          drawSprite(krImg, mSp, {x: mSp.dst.x, y: mSp.dst.y + frame.jawDipY, w: mSp.dst.w, h: mSp.dst.h}, alpha);
          ctx.restore();
        };
        if (frame.mouthCrossfade < 0.99 && frame.prevMouthIndex !== frame.mouthIndex) {
          drawMouth2d(frame.prevMouthIndex, 1 - frame.mouthCrossfade);
        }
        drawMouth2d(frame.mouthIndex, frame.mouthCrossfade);
        ctx.restore();

        // z=40: L5 front_bangs_overlay ALWAYS above eyes & lids!
        enterHeadSpace(frame.bangsParallaxX, frame.bangsParallaxY);
        drawSprite(krImg, sp.front_bangs_overlay);
        // z=42: Translucent brows
        const browSp = sp[frame.browKey] || sp.brow_normal;
        if (browSp) {
          drawSprite(krImg, browSp, {x: browSp.dst.x, y: browSp.dst.y + frame.browDy, w: browSp.dst.w, h: browSp.dst.h});
        }
        ctx.restore();

        // z=45: Ahoge
        enterHeadSpace(frame.yaw * 2.0, frame.pitch * 1.0);
        ctx.save();
        ctx.translate(506, 134);
        const angryJit = frame.angryVib > 0.1 ? Math.sin(frame.timeSec * frame.angryVib) * 0.09 : 0;
        ctx.rotate(frame.springAhoge * 0.30 + angryJit);
        ctx.translate(-506, -134);
        drawSprite(krImg, sp.ahoge);
        ctx.restore();
        ctx.restore();
      } else {
        // Articulated Pose Sprite + Independent Moving Parts (0.0px grounded boot/seat lock!)
        const pSp = resolvePoseSpec(spec, frame.drawPose);
        if (pSp) {
          const atlasKey = resolvePoseAtlasKey(pSp);
          const poseImg = imgs[atlasKey] || null;
          if (poseImg && poseImg.naturalWidth) {
            const pDst = computePoseDestRect(spec, frame.drawPose, pSp);
            const meta = computePoseKinematicsMeta(frame.drawPose, pSp, frame);
            const pa = frame.poseAnim || {dy: 0, rot: 0, sx: 1, sy: 1};
            const chestB = Math.sin(frame.breathPhase) * frame.breathAmp;

            const sortedParts = Array.isArray(pSp.parts)
              ? [...pSp.parts].sort((a, b) => (a.zOrder || 0) - (b.zOrder || 0))
              : [];
            const drawPosePart2d = part => {
              if (!part || !part.src || !part.localDst) return;
              const partAnim = computePosePartAnim(frame.drawPose, part, frame, meta, pSp);
              if (partAnim.opacity <= 0.005) return;
              const partImg = imgs[part.atlas || atlasKey] || poseImg;
              if (!partImg || !partImg.naturalWidth) return;
              const partDst = computePosePartDst(pDst, pSp, part);
              ctx.save();
              ctx.globalAlpha = clamp(partAnim.opacity, 0, 1);
              ctx.translate(partDst.pivotX + partAnim.dx, partDst.pivotY + partAnim.dy);
              ctx.rotate(partAnim.angleRad);
              ctx.scale(partAnim.scale, partAnim.scale);
              ctx.drawImage(
                partImg,
                part.src.x, part.src.y, part.src.w, part.src.h,
                partDst.x - partDst.pivotX, partDst.y - partDst.pivotY, partDst.w, partDst.h,
              );
              ctx.restore();
            };

            ctx.save();
            if (pa.dy !== 0 || pa.rot !== 0 || pa.sx !== 1 || pa.sy !== 1) {
              ctx.translate(pDst.footX, pDst.footY + pa.dy);
              ctx.rotate(pa.rot);
              ctx.scale(pa.sx, pa.sy);
              ctx.translate(-pDst.footX, -pDst.footY);
            }

            for (const part of sortedParts) {
              if ((part.zOrder || 0) < 0) drawPosePart2d(part);
            }

            if (meta.airborne) {
              // Airborne leap: full sprite moves along arc with light cape motion
              ctx.drawImage(poseImg, pSp.src.x, pSp.src.y, pSp.src.w, pSp.src.h, pDst.x, pDst.y, pDst.w, pDst.h);
            } else {
              // Continuous-endpoint anatomical band warping:
              //   1) Grounded contact band [lockUv..1.0] pinned strictly at 0.0px displacement;
              //   2) Upper strips map continuous endpoints (u0 -> dy0, u1 -> dy1) so adjacent bands share
              //      exact Y boundaries (ZERO 1px black seam tears!) and proportional AA overlap;
              //   3) Entire skull [0..chinUv] renders as ONE intact rigid block (ZERO face slicing, 1:1 read blink lock!).
              const lockUv = meta.footLockUvY;
              const srcPerDst = pSp.src.h / Math.max(1, pDst.h);
              const lockSrcY = pSp.src.y + pSp.src.h * lockUv;
              const lockSrcH = pSp.src.h * (1 - lockUv);
              const lockDstY = pDst.y + pDst.h * lockUv;
              const lockDstH = pDst.h * (1 - lockUv);
              if (lockSrcH > 0.5 && lockDstH > 0.5) {
                ctx.drawImage(poseImg, pSp.src.x, lockSrcY, pSp.src.w, lockSrcH, pDst.x, lockDstY, pDst.w, lockDstH);
              }

              const uNodes = [];
              if (frame.drawPose === 'sleep') {
                const segs = 10;
                for (let k = 0; k <= segs; k++) uNodes.push((k / segs) * lockUv);
              } else {
                const headCut = Math.min(meta.chinUvY, lockUv - 0.12);
                uNodes.push(0, headCut);
                const torsoSegs = 10;
                for (let k = 1; k <= torsoSegs; k++) {
                  uNodes.push(headCut + (k / torsoSegs) * (lockUv - headCut));
                }
              }

              for (let i = uNodes.length - 2; i >= 0; i--) {
                const u0 = uNodes[i];
                const u1 = uNodes[i + 1];
                const [dx0, dy0] = evalPoseBodyOffset(frame.drawPose, meta, meta.anchorX, u0, chestB);
                const [dx1, dy1] = evalPoseBodyOffset(frame.drawPose, meta, meta.anchorX, u1, chestB);
                const sy = pSp.src.y + u0 * pSp.src.h;
                const baseSrcH = (u1 - u0) * pSp.src.h;
                const dstY0 = pDst.y + u0 * pDst.h + dy0;
                const dstY1 = pDst.y + u1 * pDst.h + dy1;
                const baseDstH = Math.max(0.5, dstY1 - dstY0);
                // Strictly proportional 0.75px sub-pixel overlap prevents any 1px seam without stretching or ghosting!
                const padDst = 0.75;
                const padSrc = Math.min(padDst * srcPerDst, Math.max(0, (pSp.src.y + pSp.src.h) - (sy + baseSrcH)));
                const effPadDst = padSrc / Math.max(1e-4, srcPerDst);
                const tx = (dx0 + dx1) * 0.5;
                ctx.drawImage(
                  poseImg,
                  pSp.src.x, sy, pSp.src.w, baseSrcH + padSrc,
                  pDst.x + tx, dstY0, pDst.w, baseDstH + effPadDst,
                );
              }
            }

            for (const part of sortedParts) {
              if ((part.zOrder || 0) >= 0) drawPosePart2d(part);
            }
            ctx.restore();
          }
        }
      }
      ctx.restore(); // end Saber root transform

      // --- B. Penguin Companion Sub-Rig ---
      if (frame.showPenguin && spec.penguin) {
        const pSpec = spec.penguin;
        const pSprites = pSpec.sprites;
        const pState = frame.penguin;
        ctx.save();
        ctx.translate(pState.footX + pState.offsetX, pState.footY + pState.offsetY + pState.hopY);
        ctx.rotate(pState.tilt);
        ctx.scale(pState.scale * pState.scaleX, pState.scale * pState.scaleY);
        ctx.translate(-pSpec.coordinateSpace.centerX, -pSpec.coordinateSpace.footBaseY);

        // z=5 & z=6: Wings behind body
        for (const [key, pvKey, deg] of [
          ['penguin_wing_left', 'left_wing', pState.wingLeftDeg],
          ['penguin_wing_right', 'right_wing', pState.wingRightDeg],
        ]) {
          const wSp = pSprites[key];
          const pv = pSpec.pivots[pvKey];
          if (wSp && pv) {
            ctx.save();
            ctx.translate(pv[0], pv[1]);
            ctx.rotate((deg * Math.PI) / 180);
            ctx.translate(-pv[0], -pv[1]);
            drawSprite(pgImg, wSp);
            ctx.restore();
          }
        }
        // z=10: Wingless smooth penguin body
        drawSprite(pgImg, pSprites.penguin_body);
        // z=15: Cheek blush
        if (pState.blush > 0.01) {
          drawSprite(pgImg, pSprites.penguin_blush_overlay, null, pState.blush);
        }
        // z=20: Smile / blink eyes
        if (pState.eyeMode === 'smile') {
          drawSprite(pgImg, pSprites.penguin_eyes_smile);
        } else if (pState.eyeMode === 'blink') {
          drawSprite(pgImg, pSprites.penguin_eyes_blink);
        }
        ctx.restore();
      }

      // --- C. Procedural Starlight FX ---
      if (frame.poseFx.ringAlpha > 0.01) {
        ctx.save();
        ctx.translate(508, 540);
        ctx.save();
        ctx.rotate(-0.28 + frame.poseFx.ringSweep);
        ctx.beginPath();
        ctx.ellipse(0, 0, frame.poseFx.ringRadius, frame.poseFx.ringRadius * 0.42, 0, 0, Math.PI * 2);
        ctx.strokeStyle = `rgba(243, 214, 144, ${(frame.poseFx.ringAlpha * 0.88).toFixed(3)})`;
        ctx.lineWidth = 4.6;
        ctx.stroke();
        ctx.restore();

        ctx.save();
        ctx.rotate(0.35 - frame.poseFx.ringSweep * 0.8);
        ctx.beginPath();
        ctx.ellipse(0, 0, frame.poseFx.ringRadius * 0.88, frame.poseFx.ringRadius * 0.36, 0, 0, Math.PI * 2);
        ctx.strokeStyle = `rgba(122, 188, 255, ${(frame.poseFx.ringAlpha * 0.78).toFixed(3)})`;
        ctx.lineWidth = 3.4;
        ctx.stroke();
        ctx.restore();
        ctx.restore();
      }

      for (const pt of frame.particles) {
        this._drawFourPointStar(ctx, pt.x, pt.y, pt.size, [pt.r, pt.g, pt.b, pt.alpha]);
      }

      if (frame.thinkingDots > 0.02 && frame.drawPose === 'idle') {
        for (let i = 0; i < 3; i++) {
          const pulse = 0.45 + 0.55 * Math.sin(frame.timeSec * 3.1 - i * 0.9);
          this._drawFourPointStar(
            ctx,
            670 + i * 26,
            206 - i * 16 + Math.sin(frame.timeSec * 2.2 + i) * 4,
            7.5 + i * 2.2,
            [0.95, 0.86, 0.62, frame.thinkingDots * pulse * 0.85],
          );
        }
      }

      const dynFx2d = resolvePoseDynamicFxPoints(spec, frame);

      if (frame.drawPose === 'sword' && dynFx2d?.swordTip && dynFx2d?.swordGuard) {
        const [tx, ty] = dynFx2d.swordTip;
        const [gx, gy] = dynFx2d.swordGuard;
        const sweepT = ((frame.timeSec * 0.72) % 1 + 1) % 1;
        const s0 = clamp(sweepT - 0.16, 0, 1);
        const s1 = clamp(sweepT + 0.16, 0, 1);
        const sweepAl = Math.sin(sweepT * Math.PI) * 0.85;
        ctx.save();
        ctx.lineCap = 'round';
        ctx.strokeStyle = `rgba(194, 232, 255, ${sweepAl.toFixed(3)})`;
        ctx.lineWidth = 6.2;
        ctx.beginPath();
        ctx.moveTo(lerp(gx, tx, s0), lerp(gy, ty, s0));
        ctx.lineTo(lerp(gx, tx, s1), lerp(gy, ty, s1));
        ctx.stroke();
        ctx.restore();
        const tipPulse = 0.45 + 0.55 * Math.sin(frame.timeSec * 4.2);
        this._drawFourPointStar(ctx, tx, ty, 11 + tipPulse * 5, [0.98, 0.90, 0.68, 0.82 * tipPulse]);
      }

      if (frame.drawPose === 'read' && dynFx2d?.readBook) {
        const [bx0, by0] = dynFx2d.readBook;
        for (let i = 0; i < 4; i++) {
          const cyc = ((frame.timeSec * 0.36 + i * 0.25) % 1 + 1) % 1;
          const al = Math.sin(cyc * Math.PI) * 0.74;
          const rx = bx0 + (i - 1.5) * 34 + Math.sin(cyc * 4.2 + i) * 10;
          const ry = by0 - cyc * 96;
          this._drawFourPointStar(ctx, rx, ry, 5.5 + (1 - cyc) * 3.5, i % 2 === 0 ? [0.96, 0.87, 0.62, al] : [0.64, 0.86, 1.0, al]);
        }
      }

      if (frame.drawPose === 'sleep') {
        const [sx0, sy0] = dynFx2d?.sleepHeadTop || [640, 490];
        ctx.save();
        ctx.lineCap = 'round';
        ctx.lineJoin = 'round';
        for (let i = 0; i < 3; i++) {
          const cyc = ((frame.timeSec * 0.34 + i * 0.33) % 1 + 1) % 1;
          const alpha = Math.sin(cyc * Math.PI) * 0.84;
          const zx = sx0 + cyc * 58 + Math.sin(cyc * 5.0 + i) * 9;
          const zy = sy0 - cyc * 140;
          const hs = (16 + cyc * 14) * 0.5;
          ctx.strokeStyle = `rgba(194, 222, 255, ${alpha.toFixed(3)})`;
          ctx.lineWidth = Math.max(2.6, hs * 0.34);
          ctx.beginPath();
          ctx.moveTo(zx - hs, zy - hs);
          ctx.lineTo(zx + hs, zy - hs);
          ctx.lineTo(zx - hs, zy + hs);
          ctx.lineTo(zx + hs, zy + hs);
          ctx.stroke();
        }
        ctx.restore();
      }

      if (frame.drawPose === 'leap') {
        const [lx0, ly0] = dynFx2d?.leapTrail || [508, 760];
        const arcPulse = 0.65 + 0.35 * Math.sin(frame.timeSec * 4.4);
        ctx.save();
        ctx.translate(lx0, ly0);
        ctx.save();
        ctx.rotate(-0.32 + frame.timeSec * 0.55);
        ctx.beginPath();
        ctx.ellipse(0, 0, 232, 70, 0, 0, Math.PI * 2);
        ctx.strokeStyle = `rgba(245, 214, 143, ${(0.56 * arcPulse).toFixed(3)})`;
        ctx.lineWidth = 3.4;
        ctx.stroke();
        ctx.restore();
        ctx.save();
        ctx.translate(0, 14);
        ctx.rotate(-0.26 - frame.timeSec * 0.42);
        ctx.beginPath();
        ctx.ellipse(0, 0, 196, 58, 0, 0, Math.PI * 2);
        ctx.strokeStyle = `rgba(122, 194, 255, ${(0.50 * arcPulse).toFixed(3)})`;
        ctx.lineWidth = 2.4;
        ctx.stroke();
        ctx.restore();
        ctx.restore();
        for (let i = 0; i < 6; i++) {
          const cyc = ((frame.timeSec * 0.85 + i / 6) % 1 + 1) % 1;
          const ang = Math.PI * 0.72 + cyc * Math.PI * 0.78;
          const sx = lx0 + Math.cos(ang) * (198 + (i % 2) * 32);
          const sy = ly0 + Math.sin(ang) * 72;
          const al = Math.sin(cyc * Math.PI) * 0.88;
          this._drawFourPointStar(ctx, sx, sy, 8 + (i % 3) * 3.2, i % 2 === 0 ? [0.97, 0.85, 0.56, al] : [0.54, 0.80, 1.0, al]);
        }
      }

      if (frame.drawPose === 'command') {
        const [cx0, cy0, rSc] = dynFx2d?.commandRing || [205, 411, 1];
        ctx.save();
        ctx.translate(cx0, cy0);
        ctx.save();
        ctx.rotate(-0.38 + frame.timeSec * 0.55);
        ctx.beginPath();
        ctx.ellipse(0, 0, 120 * rSc, 46 * rSc, 0, 0, Math.PI * 2);
        ctx.strokeStyle = 'rgba(242, 212, 138, 0.66)';
        ctx.lineWidth = 3.0;
        ctx.stroke();
        ctx.restore();
        ctx.save();
        ctx.rotate(-0.28 - frame.timeSec * 0.72);
        ctx.beginPath();
        ctx.ellipse(0, 0, 92 * rSc, 36 * rSc, 0, 0, Math.PI * 2);
        ctx.strokeStyle = 'rgba(122, 194, 255, 0.60)';
        ctx.lineWidth = 2.2;
        ctx.stroke();
        ctx.restore();
        ctx.restore();
        const cR = Math.cos(-0.38);
        const sR = Math.sin(-0.38);
        for (let i = 0; i < 4; i++) {
          const ang = frame.timeSec * 1.45 + (i * Math.PI) / 2;
          const lx = Math.cos(ang) * 112 * rSc;
          const ly = Math.sin(ang) * 42 * rSc;
          const pulse = 0.55 + 0.45 * Math.sin(frame.timeSec * 3.4 + i);
          this._drawFourPointStar(ctx, cx0 + lx * cR - ly * sR, cy0 + lx * sR + ly * cR, 7.5 + (i % 2) * 2.2, i % 2 === 0 ? [0.98, 0.86, 0.58, pulse * 0.9] : [0.56, 0.82, 1.0, pulse * 0.85]);
        }
      }

      if (frame.drawPose === 'note') {
        const [nx0, ny0] = dynFx2d?.noteNib || [374, 572];
        for (let i = 0; i < 5; i++) {
          const cyc = ((frame.timeSec * 0.58 + i * 0.2) % 1 + 1) % 1;
          const al = Math.sin(cyc * Math.PI) * 0.86;
          const nx = nx0 + Math.sin(cyc * 5.2 + i * 1.4) * 16 - cyc * 18;
          const ny = ny0 - cyc * 114;
          this._drawFourPointStar(ctx, nx, ny, 6.0 + (1 - cyc) * 4.0, i % 3 === 0 ? [0.96, 0.87, 0.62, al] : [0.64, 0.86, 1.0, al]);
        }
      }

      if (frame.drawPose === 'guard') {
        const [gx0, gy0, gSc] = dynFx2d?.guardShield || [259, 615, 1];
        const pulse = 0.72 + 0.28 * Math.sin(frame.timeSec * 3.15);
        const radScale = gSc * (1.0 + 0.026 * Math.sin(frame.timeSec * 3.15));
        ctx.save();
        ctx.translate(gx0, gy0);
        ctx.save();
        ctx.rotate(frame.timeSec * 0.35);
        ctx.beginPath();
        ctx.ellipse(0, 0, 138 * radScale, 156 * radScale, 0, 0, Math.PI * 2);
        ctx.strokeStyle = `rgba(242, 209, 133, ${(0.62 * pulse).toFixed(3)})`;
        ctx.lineWidth = 3.4;
        ctx.stroke();
        ctx.restore();
        ctx.save();
        ctx.rotate(-frame.timeSec * 0.48);
        ctx.beginPath();
        ctx.ellipse(0, 0, 112 * radScale, 128 * radScale, 0, 0, Math.PI * 2);
        ctx.strokeStyle = `rgba(117, 194, 255, ${(0.58 * pulse).toFixed(3)})`;
        ctx.lineWidth = 2.4;
        ctx.stroke();
        ctx.restore();
        ctx.restore();
        for (let i = 0; i < 6; i++) {
          const ang = frame.timeSec * 0.6 + (i * Math.PI) / 3;
          this._drawFourPointStar(ctx, gx0 + Math.cos(ang) * 132 * radScale, gy0 + Math.sin(ang) * 148 * radScale, 7.2, i % 2 === 0 ? [0.97, 0.86, 0.58, 0.84 * pulse] : [0.54, 0.82, 1.0, 0.80 * pulse]);
        }
      }

      ctx.restore(); // end canonical 1024 space
      ctx.restore();
      return true;
    }

    destroy() {
      this._eyeScratch = null;
      this._eyeCtx = null;
      this._lidScratch = null;
      this._lidCtx = null;
      this._torsoMaskCanvas = null;
      this.ctx = null;
    }
  }

  /* ==========================================================================
   * 10. Unified StarlightRigController (WebGL2 + Canvas 2D Seamless Dual Engine)
   * ========================================================================== */
  class StarlightRigController {
    constructor(canvas, opts = {}) {
      this.canvas = canvas;
      this.fallbackCanvas = opts.canvas2d || null; // Optional paired 2D canvas for direct showcase switch
      this.mountMode = opts.mountMode || 'direct'; // 'direct' | 'composite'
      this.requestedRenderer = opts.renderer === 'canvas2d' ? 'canvas2d' : 'webgl2';
      this.priority = Number(opts.priority || (this.mountMode === 'direct' ? 10 : 5));
      this.showPenguin = opts.showPenguin !== false;
      this.compareAlign = Boolean(opts.compareAlign);
      this.footAlignRatio = Number.isFinite(Number(opts.footAlignRatio)) ? Number(opts.footAlignRatio) : null;
      this.autoRun = opts.autoRun !== false;
      this.onBackendChange = typeof opts.onBackendChange === 'function' ? opts.onBackendChange : null;

      this.destroyed = false;
      this.paused = false;
      this._intersecting = true;
      this.cssW = Math.max(120, Number(opts.width || 420));
      this.cssH = Math.max(120, Number(opts.height || 420));
      this.dprBoost = 1;
      this.dpr = Math.min((window.devicePixelRatio || 1) * this.dprBoost, 2.5);

      // Character semantic state
      this.expression = EXPRESSION_PRESETS[opts.expression] ? opts.expression : 'calm';
      this.pose = POSES.includes(opts.pose) ? opts.pose : 'idle';
      this.targetPose = this.pose;
      this.poseTransition = null;
      this._seqTimers = [];

      // Overrides & lip sync
      this.gazeTarget = {x: 0, y: 0};
      this.gazeOverride = null; // {x, y} | null
      this.blinkOverride = null; // 0..1 | null
      this.mouthOverride = null; // 0..5 | null
      this.lipSync = 0;
      this.speakingDemo = false;

      // Smoothed expression channels
      const initPreset = EXPRESSION_PRESETS[this.expression];
      this.curBlush = initPreset.blush;
      this.curSparkle = initPreset.sparkle;
      this.curSmileEyes = initPreset.smileEyes;
      this.curBrowDy = initPreset.browDy;
      this.curIrisScale = initPreset.irisScale;
      this.curThinkingDots = initPreset.thinkingDots;

      // Mouth 45ms crossfade state
      this.mouthIndex = initPreset.mouth;
      this.prevMouthIndex = initPreset.mouth;
      this.mouthCrossfade = 1;
      this.jawDipY = 0;
      this.mouthScaleY = 1;

      // Blink state machine (2.8..5.5s interval, 110ms close / 160ms elastic open, 18% double blink)
      const now = performance.now();
      this.blinkVal = 0;
      this.blinkStage = 'open';
      this.blinkStageStart = now;
      this.nextBlinkAt = now + 2600 + Math.random() * 2200;
      this.pendingDoubleBlink = false;

      // Penguin autonomous blink & pat state
      this.pengNextBlinkAt = now + 3100 + Math.random() * 2800;
      this.pengBlinkEndAt = 0;
      this.pengPat = null;

      // Saber pat & deterministic freeze clock
      this.patState = null;
      this.frozen = false;
      this.frozenNowMs = null;
      this.frozenLabel = null;
      this.particles = [];

      // 2nd-order damped springs
      this.springYaw = new Spring1D(42, 9.4, 0);
      this.springPitch = new Spring1D(42, 9.4, 0);
      this.springSparkleX = new Spring1D(68, 11.2, 0);
      this.springSparkleY = new Spring1D(68, 11.2, 0);
      this.springAhoge = new Spring1D(48, 5.0, 0);
      this.springRibbon = new Spring1D(22, 4.2, 0);
      this.springHairL = new Spring1D(30, 5.4, 0);
      this.springHairR = new Spring1D(28, 5.2, 0);
      this.springCapeL = new Spring1D(16, 3.8, 0);
      this.springCapeR = new Spring1D(15, 3.7, 0);
      this.springPengTilt = new Spring1D(34, 6.2, 0);

      // Clock & FPS telemetry
      this.simTimeSec = 0;
      this.breathPhase = 0.4;
      this.lastFrameTs = 0;
      this.rafId = 0;
      this.fpsSamples = [];
      this.measuredFps = 0;

      // Backends
      this.activeBackendName = 'canvas2d';
      this.glBackend = null;
      this.glOffscreen = null;
      this.c2dBackend = null;
      activeRigControllers.add(this);
      if (isMinimalBrandAssetsMode()) {
        this.activeBackendName = 'inactive';
      } else {
        this._initBackends();
      }

      // Resource ready subscription
      this._boundResourceReady = () => {
        if (this.destroyed || isMinimalBrandAssetsMode()) return;
        this.renderOnce(this.frozen && this.frozenNowMs !== null ? this.frozenNowMs : performance.now());
      };
      resourceState.listeners.add(this._boundResourceReady);
      if (!isMinimalBrandAssetsMode()) {
        loadRigResources(false);
      }

      // Observers & lifecycle listeners
      this._boundTick = this._tick.bind(this);
      this._boundVisibility = () => this.syncVisibility();
      this._boundReducedMotion = () => {
        if (this.destroyed) return;
        this.syncVisibility();
        this.renderOnce(performance.now());
      };
      document.addEventListener('visibilitychange', this._boundVisibility);
      if (typeof reducedMotionQuery.addEventListener === 'function') {
        reducedMotionQuery.addEventListener('change', this._boundReducedMotion);
      }

      this._resizeObserver = null;
      this._intersectionObserver = null;
      this._setupObservers();
      this._syncSize();
      this.syncVisibility();
    }

    _degradeForMinimalMode() {
      if (this.rafId) {
        window.cancelAnimationFrame(this.rafId);
        this.rafId = 0;
      }
      this.measuredFps = 0;
      glSlotManager.release(this);
      if (this.glBackend) {
        this.glBackend.destroy();
        this.glBackend = null;
      }
      if (this.c2dBackend) {
        this.c2dBackend.destroy();
        this.c2dBackend = null;
      }
      this.glOffscreen = null;
      const changed = this.activeBackendName !== 'inactive';
      this.activeBackendName = 'inactive';
      if (changed && this.onBackendChange) {
        try { this.onBackendChange(this.activeBackendName); } catch { /* ignore */ }
      }
    }

    _initBackends() {
      if (isMinimalBrandAssetsMode()) {
        this._degradeForMinimalMode();
        return;
      }
      const wantGl = this.requestedRenderer === 'webgl2' && glSlotManager.canAcquire(this, this.priority);
      if (wantGl) {
        let glTarget = null;
        if (this.mountMode === 'direct') {
          glTarget = this.canvas;
        } else if (typeof document !== 'undefined' && typeof document.createElement === 'function') {
          this.glOffscreen = document.createElement('canvas');
          glTarget = this.glOffscreen;
        }
        if (glTarget) {
          const candidate = new WebGL2RigBackend(glTarget);
          if (candidate.isAlive() && glSlotManager.acquire(this, this.priority)) {
            this.glBackend = candidate;
            this.activeBackendName = 'webgl2';
          } else {
            candidate.destroy();
          }
        }
      }

      if (this.activeBackendName !== 'webgl2') {
        this._ensureCanvas2D();
      } else if (this.mountMode === 'direct' && this.fallbackCanvas) {
        this._ensureCanvas2D();
      }
      this._syncPairedCanvasVisibility();
    }

    _ensureCanvas2D() {
      if (this.c2dBackend) return this.c2dBackend;
      const target = this.mountMode === 'direct'
        ? (this.fallbackCanvas || (this.glBackend ? null : this.canvas))
        : this.canvas;
      if (target) {
        this.c2dBackend = new Canvas2DRigBackend(target);
      }
      return this.c2dBackend;
    }

    _syncPairedCanvasVisibility() {
      if (this.mountMode === 'direct' && this.fallbackCanvas && this.canvas) {
        const useGl = this.activeBackendName === 'webgl2' && this._hasLiveWebGL2();
        this.canvas.hidden = !useGl;
        this.fallbackCanvas.hidden = useGl;
      }
      if (this.onBackendChange) {
        try { this.onBackendChange(this.activeBackendName); } catch { /* ignore */ }
      }
    }

    _hasLiveWebGL2() {
      return Boolean(this.activeBackendName === 'webgl2' && this.glBackend && this.glBackend.isAlive());
    }

    _yieldWebGL2Slot() {
      if (this.glBackend) {
        this.glBackend.destroy();
        this.glBackend = null;
      }
      this.glOffscreen = null;
      this.activeBackendName = 'canvas2d';
      this._ensureCanvas2D();
      this._syncPairedCanvasVisibility();
    }

    setRendererPreference(mode) {
      const next = mode === 'canvas2d' ? 'canvas2d' : 'webgl2';
      this.requestedRenderer = next;
      if (this.destroyed || isMinimalBrandAssetsMode()) {
        if (!this.destroyed) this._degradeForMinimalMode();
        return this.activeBackendName;
      }
      if (next === 'canvas2d') {
        if (this.glBackend) {
          glSlotManager.release(this);
          this.glBackend.destroy();
          this.glBackend = null;
        }
        this.glOffscreen = null;
        this.activeBackendName = 'canvas2d';
        this._ensureCanvas2D();
        this._syncPairedCanvasVisibility();
      } else if (!this._hasLiveWebGL2() && glSlotManager.canAcquire(this, this.priority)) {
        const glTarget = this.mountMode === 'direct'
          ? this.canvas
          : (this.glOffscreen || (typeof document !== 'undefined' ? document.createElement('canvas') : null));
        if (this.mountMode !== 'direct') this.glOffscreen = glTarget;
        if (glTarget) {
          const candidate = new WebGL2RigBackend(glTarget);
          if (candidate.isAlive() && glSlotManager.acquire(this, this.priority)) {
            this.glBackend = candidate;
            this.activeBackendName = 'webgl2';
          } else {
            candidate.destroy();
            this.activeBackendName = 'canvas2d';
            this._ensureCanvas2D();
          }
        }
        this._syncPairedCanvasVisibility();
      }
      this.renderOnce(this.frozen && this.frozenNowMs !== null ? this.frozenNowMs : performance.now());
      return this.activeBackendName;
    }

    _setupObservers() {
      const observeTarget = this.canvas?.parentElement || this.canvas;
      if (typeof ResizeObserver === 'function' && observeTarget) {
        this._resizeObserver = new ResizeObserver(() => {
          this._syncSize();
          this.renderOnce(this.frozen && this.frozenNowMs !== null ? this.frozenNowMs : performance.now());
        });
        this._resizeObserver.observe(observeTarget);
      }
      if (typeof IntersectionObserver === 'function' && observeTarget) {
        this._intersectionObserver = new IntersectionObserver(entries => {
          const entry = entries[entries.length - 1];
          this._intersecting = Boolean(entry && entry.isIntersecting);
          this.syncVisibility();
        }, {threshold: 0.01});
        this._intersectionObserver.observe(observeTarget);
      }
    }

    _syncSize() {
      const measureEl = this.canvas?.parentElement || this.canvas;
      if (!measureEl) return;
      const clientW = Number(measureEl.clientWidth || 0);
      const clientH = Number(measureEl.clientHeight || 0);
      let rawW = clientW;
      let rawH = clientH;
      if ((!rawW || !rawH) && typeof measureEl.getBoundingClientRect === 'function') {
        const rect = measureEl.getBoundingClientRect();
        rawW = rawW || rect.width;
        rawH = rawH || rect.height;
      }
      const nextW = Math.max(120, Math.round(rawW || this.canvas?.width || this.cssW || 320));
      const nextH = Math.max(120, Math.round(rawH || this.canvas?.height || this.cssH || 320));
      this.cssW = nextW;
      this.cssH = nextH;
      this.dpr = Math.min((window.devicePixelRatio || 1) * this.dprBoost, 2.5);
    }

    _isEffectivelyVisible() {
      if (this.destroyed || this.paused || document.hidden || window.__avalonWindowVisible === false) {
        return false;
      }
      const host = this.canvas?.parentElement || this.canvas;
      if (!host || host.isConnected === false) return false;
      if (host.hidden || (typeof host.closest === 'function' && host.closest('[hidden]'))) return false;
      if (this._intersecting === false) return false;
      return true;
    }

    syncVisibility() {
      if (this.destroyed) return;
      if (isMinimalBrandAssetsMode()) {
        this._degradeForMinimalMode();
        return;
      }
      if (!this._isEffectivelyVisible()) {
        if (this.rafId) {
          window.cancelAnimationFrame(this.rafId);
          this.rafId = 0;
        }
        this.measuredFps = 0;
        return;
      }
      this._syncSize();
      if (this.requestedRenderer === 'webgl2' && !this._hasLiveWebGL2()) {
        this.tryReclaimWebGL2();
      }
      if (!this.autoRun) return;
      if (reducedMotionQuery.matches || this.frozen) {
        if (this.rafId) {
          window.cancelAnimationFrame(this.rafId);
          this.rafId = 0;
        }
        this.measuredFps = 0;
        this.renderOnce(this.frozen && this.frozenNowMs !== null ? this.frozenNowMs : performance.now());
        return;
      }
      if (!this.rafId) {
        this.lastFrameTs = performance.now();
        this.rafId = window.requestAnimationFrame(this._boundTick);
      }
    }

    setPaused(paused) {
      this.paused = Boolean(paused);
      this.syncVisibility();
    }

    setShowPenguin(show) {
      this.showPenguin = Boolean(show);
      this.renderOnce(this.frozen && this.frozenNowMs !== null ? this.frozenNowMs : performance.now());
    }

    setCompareAlign(enabled) {
      this.compareAlign = Boolean(enabled);
      this.renderOnce(this.frozen && this.frozenNowMs !== null ? this.frozenNowMs : performance.now());
    }

    setDprBoost(boost) {
      this.dprBoost = clamp(Number(boost) || 1, 1, 2);
      this._syncSize();
      this.renderOnce(this.frozen && this.frozenNowMs !== null ? this.frozenNowMs : performance.now());
    }

    tryReclaimWebGL2() {
      if (this.destroyed || isMinimalBrandAssetsMode() || this.requestedRenderer !== 'webgl2' || this._hasLiveWebGL2()) {
        return this.activeBackendName;
      }
      if (!this._isEffectivelyVisible() || !glSlotManager.canAcquire(this, this.priority)) {
        return this.activeBackendName;
      }
      return this.setRendererPreference('webgl2');
    }

    hasActiveAnimation() {
      return Boolean(
        this.poseTransition
        || this.patState
        || this.pengPat
        || this.particles.length > 0
        || this.speakingDemo
        || this.lipSync > 0.02
        || this.blinkStage !== 'open',
      );
    }

    setExpression(expr) {
      const key = EXPRESSION_PRESETS[expr] ? expr : 'calm';
      const changed = key !== this.expression;
      this.expression = key;
      if (changed && key === 'surprised') {
        this.springAhoge.impulse(5.8);
        this.springRibbon.impulse(2.6);
      } else if (changed && key === 'happy') {
        this.springAhoge.impulse(3.2);
      } else if (changed && key === 'angry') {
        this.springAhoge.impulse(-3.4);
      }
      // If reduced motion or frozen, snap visual expression immediately for inspection
      if (reducedMotionQuery.matches || this.frozen) {
        const p = EXPRESSION_PRESETS[this.expression];
        this.curBlush = p.blush;
        this.curSparkle = p.sparkle;
        this.curSmileEyes = p.smileEyes;
        this.curBrowDy = p.browDy;
        this.curIrisScale = p.irisScale;
        this.curThinkingDots = p.thinkingDots;
        if (this.mouthOverride === null) {
          this.mouthIndex = p.mouth;
          this.prevMouthIndex = p.mouth;
          this.mouthCrossfade = 1;
        }
        this.renderOnce(this.frozen && this.frozenNowMs !== null ? this.frozenNowMs : performance.now());
      }
    }

    setPose(nextPose, opts = {}) {
      const clean = POSES.includes(nextPose) ? nextPose : 'idle';
      this.clearFreeze(false);
      const instant = Boolean(opts.instant || reducedMotionQuery.matches);
      if (clean === this.targetPose && !this.poseTransition) {
        this.renderOnce(performance.now());
        return;
      }
      if (instant) {
        this.pose = clean;
        this.targetPose = clean;
        this.poseTransition = null;
        this.renderOnce(performance.now());
        return;
      }
      const now = performance.now();
      const fromPose = this.poseTransition
        ? (computePoseTransitionKinematics(this.poseTransition, now).drawPose || this.pose)
        : this.pose;
      this.pose = fromPose;
      this.poseTransition = {
        fromPose,
        toPose: clean,
        startedAt: now,
        durationMs: clean === 'leap' ? 180 : 240,
      };
      this.targetPose = clean;
      this._spawnPoseRingBurst(clean === 'leap' ? 28 : 22, now);
      const energetic = clean === 'wave' || clean === 'sword' || clean === 'leap' || clean === 'command';
      this.springAhoge.impulse(energetic ? 6.2 : 3.4);
      this.springRibbon.impulse(clean === 'leap' || clean === 'guard' ? 6.4 : 4.8);
      this.springCapeL.impulse(clean === 'guard' || clean === 'leap' ? -5.8 : -3.6);
      this.springCapeR.impulse(clean === 'guard' || clean === 'leap' ? 5.8 : 3.6);
      if (clean === 'wave' || clean === 'sword' || clean === 'leap') {
        this.pengPat = {kind: 'direct', startedAt: now, durationMs: clean === 'leap' ? 620 : 880, frozen: false};
      }
      this.syncVisibility();
    }

    triggerPoseTransitionFreeze(nextPose, freezeAtMs = 120) {
      const clean = POSES.includes(nextPose) ? nextPose : 'wave';
      const fromPose = this.pose === clean ? (clean === 'idle' ? 'wave' : 'idle') : this.pose;
      const startTs = 10000;
      const targetMs = clamp(Number(freezeAtMs) || 120, 0, 240);
      this.pose = fromPose;
      this.targetPose = clean;
      this.poseTransition = {
        fromPose,
        toPose: clean,
        startedAt: startTs,
        durationMs: 240,
      };
      this.particles = [];
      this._spawnPoseRingBurst(24, startTs, true);
      this._stepParticles(targetMs / 1000);
      this.springAhoge.reset(0.45);
      this.springRibbon.reset(0.42);
      this.springCapeL.reset(-0.38);
      this.springCapeR.reset(0.38);
      this.frozen = true;
      this.frozenNowMs = startTs + targetMs;
      this.frozenLabel = `pose:${fromPose}->${clean}@${Math.round(targetMs)}ms`;
      this.syncVisibility();
      this.renderOnce(this.frozenNowMs);
    }

    setGaze(x, y) {
      this.gazeTarget.x = clamp(Number(x) || 0, -1, 1);
      this.gazeTarget.y = clamp(Number(y) || 0, -1, 1);
      if (reducedMotionQuery.matches && this.gazeOverride === null) {
        this.renderOnce(performance.now());
      }
    }

    setGazeOverride(x, y) {
      if (x === null || x === undefined) {
        this.gazeOverride = null;
      } else {
        this.gazeOverride = {
          x: clamp(Number(x) || 0, -1, 1),
          y: clamp(Number(y) || 0, -1, 1),
        };
        if (reducedMotionQuery.matches || this.frozen) {
          this.springYaw.reset(this.gazeOverride.x);
          this.springPitch.reset(this.gazeOverride.y);
          this.springSparkleX.reset(this.gazeOverride.x);
          this.springSparkleY.reset(this.gazeOverride.y);
        }
      }
      this.renderOnce(this.frozen && this.frozenNowMs !== null ? this.frozenNowMs : performance.now());
    }

    setBlinkOverride(val01) {
      if (val01 === null || val01 === undefined) {
        this.blinkOverride = null;
      } else {
        this.blinkOverride = clamp(Number(val01) || 0, 0, 1);
        this.blinkVal = this.blinkOverride;
      }
      this.renderOnce(this.frozen && this.frozenNowMs !== null ? this.frozenNowMs : performance.now());
    }

    setMouthOverride(idx) {
      if (idx === null || idx === undefined) {
        this.mouthOverride = null;
      } else {
        const clamped = clamp(Math.round(Number(idx) || 0), 0, 5);
        this.mouthOverride = clamped;
        this.mouthIndex = clamped;
        this.prevMouthIndex = clamped;
        this.mouthCrossfade = 1;
      }
      this.renderOnce(this.frozen && this.frozenNowMs !== null ? this.frozenNowMs : performance.now());
    }

    setLipSync(level01) {
      this.lipSync = clamp(Number(level01) || 0, 0, 1);
      if (reducedMotionQuery.matches || this.frozen) {
        this.renderOnce(this.frozen && this.frozenNowMs !== null ? this.frozenNowMs : performance.now());
      }
    }

    setSpeakingDemo(enabled) {
      this.speakingDemo = Boolean(enabled);
      if (!this.speakingDemo) {
        this.lipSync = 0;
      }
      this.syncVisibility();
      if (reducedMotionQuery.matches || this.frozen) {
        this.renderOnce(this.frozen && this.frozenNowMs !== null ? this.frozenNowMs : performance.now());
      }
    }

    triggerPat(zone = 'head', opts = {}) {
      const cleanZone = zone === 'penguin' ? 'penguin' : (zone === 'body' ? 'body' : 'head');
      const freezeMs = opts && Number.isFinite(Number(opts.freezeAtMs)) ? clamp(Number(opts.freezeAtMs), 0, 700) : null;
      const startTs = freezeMs !== null ? 20000 : performance.now();

      if (cleanZone === 'penguin') {
        this.pengPat = {kind: 'direct', startedAt: startTs, durationMs: 920, frozen: freezeMs !== null};
        this._spawnPatSparkles(744, 830, 12, true, freezeMs !== null);
      } else {
        this.patState = {zone: cleanZone, startedAt: startTs, durationMs: 740, frozen: freezeMs !== null};
        // Delayed 150ms echo response on companion penguin
        this.pengPat = {kind: 'echo', startedAt: startTs, durationMs: 880, frozen: freezeMs !== null};
        if (cleanZone === 'head') {
          this.springAhoge.impulse(8.5);
          this.springRibbon.impulse(5.4);
          this.springHairL.impulse(-3.8);
          this.springHairR.impulse(3.8);
          this._spawnPatSparkles(508, 250, 14, false, freezeMs !== null);
        } else {
          this.springAhoge.impulse(4.8);
          this.springRibbon.impulse(4.2);
          this.springCapeL.impulse(-5.6);
          this.springCapeR.impulse(5.6);
          this._spawnPatSparkles(508, 560, 14, false, freezeMs !== null);
        }
      }

      if (freezeMs !== null) {
        this.frozen = true;
        this.frozenNowMs = startTs + freezeMs;
        this.frozenLabel = `pat:${cleanZone}@${Math.round(freezeMs)}ms`;
        // Advance springs & sparkles deterministically to freezeMs
        const steps = Math.max(1, Math.round(freezeMs / 16));
        const h = (freezeMs / 1000) / steps;
        for (let i = 0; i < steps; i++) {
          this.springAhoge.step(0, h);
          this.springRibbon.step(0, h);
          this.springHairL.step(0, h);
          this.springHairR.step(0, h);
          this.springCapeL.step(0, h);
          this.springCapeR.step(0, h);
          this._stepParticles(h);
        }
        this.syncVisibility();
        this.renderOnce(this.frozenNowMs);
      } else {
        this.clearFreeze(false);
        this.syncVisibility();
        if (reducedMotionQuery.matches) {
          this.renderOnce(startTs + 110);
        }
      }
    }

    clearFreeze(rerender = true) {
      if (!this.frozen) return;
      this.frozen = false;
      this.frozenNowMs = null;
      this.frozenLabel = null;
      if (this.poseTransition) {
        this.pose = this.poseTransition.toPose;
        this.poseTransition = null;
      }
      if (this.patState?.frozen) this.patState = null;
      if (this.pengPat?.frozen) this.pengPat = null;
      this.syncVisibility();
      if (rerender) this.renderOnce(performance.now());
    }

    _spawnPoseRingBurst(count, nowMs, deterministic = false) {
      for (let i = 0; i < count; i++) {
        const ang = (i / count) * Math.PI * 2 + (deterministic ? 0.14 : Math.random() * 0.28);
        const spd = deterministic ? (220 + (i % 4) * 65) : (180 + Math.random() * 220);
        const isGold = i % 2 === 0;
        this.particles.push({
          x: 508 + Math.cos(ang) * 90,
          y: 530 + Math.sin(ang) * 140,
          vx: Math.cos(ang) * spd,
          vy: Math.sin(ang) * spd - 45,
          size: deterministic ? (12 + (i % 3) * 5) : (10 + Math.random() * 12),
          life: 1,
          decay: 1.55,
          r: isGold ? 0.96 : 0.52,
          g: isGold ? 0.85 : 0.78,
          b: isGold ? 0.56 : 1.0,
          alpha: 0.95,
          bornAt: nowMs,
        });
      }
      if (this.particles.length > 48) {
        this.particles = this.particles.slice(-48);
      }
    }

    _spawnPatSparkles(cx, cy, count, isPenguin = false, deterministic = false) {
      for (let i = 0; i < count; i++) {
        const ang = -Math.PI * 0.92 + (i / Math.max(1, count - 1)) * Math.PI * 0.84;
        const spd = deterministic ? (150 + (i % 3) * 55) : (120 + Math.random() * 190);
        const isGold = isPenguin ? (i % 3 !== 2) : (i % 2 === 0);
        this.particles.push({
          x: cx + Math.cos(ang) * 28,
          y: cy + Math.sin(ang) * 20,
          vx: Math.cos(ang) * spd,
          vy: Math.sin(ang) * spd - 40,
          size: deterministic ? (11 + (i % 3) * 4) : (9 + Math.random() * 10),
          life: 1,
          decay: 1.45,
          r: isGold ? 0.98 : 0.62,
          g: isGold ? 0.86 : 0.84,
          b: isGold ? 0.56 : 1.0,
          alpha: 0.95,
        });
      }
      if (this.particles.length > 48) {
        this.particles = this.particles.slice(-48);
      }
    }

    _stepParticles(dt) {
      if (!this.particles.length || dt <= 0) return;
      const next = [];
      for (const pt of this.particles) {
        pt.x += pt.vx * dt;
        pt.y += pt.vy * dt;
        pt.vy += 120 * dt;
        pt.life -= pt.decay * dt;
        if (pt.life > 0.02) {
          pt.alpha = clamp(pt.life, 0, 1);
          next.push(pt);
        }
      }
      this.particles = next;
    }

    _computeStageMapping() {
      const w = this.cssW;
      const h = this.cssH;
      // Exact 1:1 canonical 1024x1024 framing for side-by-side blind comparison against saber-knight-reference.webp
      if (this.compareAlign) {
        const scale = Math.min((w * 0.94) / 1024, (h * 0.94) / 1024);
        return {
          stageScale: scale,
          stageCenterX: w * 0.5,
          stageCenterY: h * 0.5,
          originX: 512,
          originY: 512,
          effPenguin: false,
        };
      }
      // Fit full character (+ penguin if visible) at a refined 68%-74% stage height with generous margins for sword/shield/cape
      const effPenguin = this.showPenguin && w >= 156;
      const spanW = effPenguin ? 1040 : 940;
      const spanH = 1170;
      const scale = Math.min((w * 0.94) / spanW, (h * 0.94) / spanH);
      const originX = effPenguin ? 544 : 508;
      const originY = 518;
      let stageCenterY = h * 0.515;
      if (this.footAlignRatio !== null) {
        // Align canonical footBaseY (948) directly onto requested ground shadow ratio (e.g. ?pet=1)
        const footTargetY = h * this.footAlignRatio;
        stageCenterY = footTargetY - (948 - originY) * scale;
      }
      return {
        stageScale: scale,
        stageCenterX: w * 0.5,
        stageCenterY,
        originX,
        originY,
        effPenguin,
      };
    }

    hitTest(clientX, clientY) {
      const targetEl = this.canvas?.parentElement || this.canvas;
      if (!targetEl || typeof targetEl.getBoundingClientRect !== 'function') return null;
      const r = targetEl.getBoundingClientRect();
      if (!r.width || !r.height) return null;
      // Normalize against transformed bounding rect so hit-testing stays pixel-exact even at 200% zoom!
      const lx = ((clientX - r.left) / r.width) * this.cssW;
      const ly = ((clientY - r.top) / r.height) * this.cssH;
      return this.hitTestCanvasPx(lx, ly);
    }

    hitTestCanvasPx(lx, ly) {
      const m = this._computeStageMapping();
      const cx1024 = (lx - m.stageCenterX) / m.stageScale + m.originX;
      const cy1024 = (ly - m.stageCenterY) / m.stageScale + m.originY;
      return this.hitTestCanonical(cx1024, cy1024, m.effPenguin);
    }

    hitTestCanonical(x, y, effPenguin = this.showPenguin) {
      if (effPenguin) {
        const specP = resourceState.spec?.penguin?.companionStageAnchor || {offsetX: 236, offsetY: 16, scale: 0.34};
        const pcx = 508 + specP.offsetX;
        const pcy = 948 + specP.offsetY - 122;
        const prx = 112;
        const pry = 132;
        const pd = ((x - pcx) / prx) ** 2 + ((y - pcy) / pry) ** 2;
        if (pd <= 1.05) return 'penguin';
      }
      // Saber head zone
      if (((x - 508) / 190) ** 2 + ((y - 295) / 185) ** 2 <= 1.0) {
        return 'head';
      }
      // Saber body / cape zone
      if (x >= 180 && x <= 840 && y >= 430 && y <= 965) {
        return 'body';
      }
      return null;
    }

    _stepBlinkState(nowMs, preset) {
      if (this.blinkOverride !== null) {
        this.blinkVal = this.blinkOverride;
        return;
      }
      if (reducedMotionQuery.matches) {
        this.blinkVal = preset.minBlink;
        return;
      }
      if (this.blinkStage === 'open') {
        if (nowMs >= this.nextBlinkAt) {
          this.blinkStage = 'closing';
          this.blinkStageStart = nowMs;
        }
        this.blinkVal = preset.minBlink;
      } else if (this.blinkStage === 'closing') {
        const u = clamp((nowMs - this.blinkStageStart) / 110, 0, 1);
        const eased = Math.pow(u, 1.8);
        this.blinkVal = lerp(preset.minBlink, 1.0, eased);
        if (u >= 1) {
          this.blinkStage = 'hold';
          this.blinkStageStart = nowMs;
        }
      } else if (this.blinkStage === 'hold') {
        this.blinkVal = 1.0;
        if (nowMs - this.blinkStageStart >= 18) {
          this.blinkStage = 'opening';
          this.blinkStageStart = nowMs;
        }
      } else if (this.blinkStage === 'opening') {
        const u = clamp((nowMs - this.blinkStageStart) / 160, 0, 1);
        const eased = 1 - Math.pow(1 - u, 2.4);
        this.blinkVal = lerp(1.0, preset.minBlink, eased);
        if (u >= 1) {
          this.blinkStage = 'open';
          this.blinkVal = preset.minBlink;
          if (!this.pendingDoubleBlink && Math.random() < 0.18) {
            this.pendingDoubleBlink = true;
            this.nextBlinkAt = nowMs + 90;
          } else {
            this.pendingDoubleBlink = false;
            this.nextBlinkAt = nowMs + 2800 + Math.random() * 2700;
          }
        }
      }
    }

    _stepSimulation(nowMs, dt) {
      const preset = EXPRESSION_PRESETS[this.expression] || EXPRESSION_PRESETS.calm;
      const isStatic = reducedMotionQuery.matches || this.frozen;
      const effDt = isStatic ? 0 : clamp(dt, 0, 0.05);

      if (!isStatic) {
        this.simTimeSec += effDt;
        // Sleep pose breathes softly at 0.35Hz (2.199 rad/s); awake poses breathe briskly with expression boost
        const breathRate = this.pose === 'sleep' ? (0.35 * Math.PI * 2) : (1.58 * preset.breathBoost);
        this.breathPhase += effDt * breathRate;
        this._stepParticles(effDt);
      }

      // Speaking demo multi-harmonic natural syllable envelope
      let effLip = this.lipSync;
      if (this.speakingDemo && !isStatic) {
        const t = this.simTimeSec;
        const pauseGate = smoothstep(-0.22, 0.25, Math.sin(t * 1.45) + 0.35 * Math.cos(t * 0.72));
        const syllables = 0.5 + 0.5 * Math.sin(t * 11.4 + Math.sin(t * 3.7) * 1.6);
        const accent = 0.5 + 0.5 * Math.sin(t * 6.2 + 0.8);
        effLip = clamp(pauseGate * (0.22 + 0.78 * syllables * (0.65 + 0.35 * accent)), 0, 1);
        this.lipSync = effLip;
      }

      // Target mouth index & 45ms crossfade
      let desiredMouth = preset.mouth;
      if (this.mouthOverride !== null) {
        desiredMouth = this.mouthOverride;
      } else if (effLip > 0.04) {
        if (effLip < 0.24) desiredMouth = 1;
        else if (effLip < 0.50) desiredMouth = 2;
        else if (effLip < 0.76) desiredMouth = 3;
        else desiredMouth = 4;
      }
      if (desiredMouth !== this.mouthIndex) {
        this.prevMouthIndex = this.mouthIndex;
        this.mouthIndex = desiredMouth;
        this.mouthCrossfade = (isStatic || effDt <= 0) ? 1 : clamp(effDt / 0.045, 0, 1);
      } else if (this.mouthCrossfade < 1) {
        this.mouthCrossfade = clamp(this.mouthCrossfade + (effDt > 0 ? effDt / 0.045 : 1), 0, 1);
      }

      const opennessTable = [0.0, 0.28, 0.62, 0.75, 1.0, 0.05];
      const curOpen = lerp(opennessTable[this.prevMouthIndex] || 0, opennessTable[this.mouthIndex] || 0, this.mouthCrossfade);
      this.jawDipY = curOpen * 2.2;
      this.mouthScaleY = 1.0 + curOpen * 0.06 * Math.sin(this.simTimeSec * 14.0) * (isStatic ? 0 : 1);

      // Smooth expression channels (140ms response)
      const exprLerp = effDt > 0 ? clamp(effDt * 8.5, 0, 1) : 1;
      this.curBlush = lerp(this.curBlush, preset.blush, exprLerp);
      this.curSparkle = lerp(this.curSparkle, preset.sparkle, exprLerp);
      this.curSmileEyes = lerp(this.curSmileEyes, preset.smileEyes, exprLerp);
      this.curBrowDy = lerp(this.curBrowDy, preset.browDy, exprLerp);
      this.curIrisScale = lerp(this.curIrisScale, preset.irisScale, exprLerp);
      this.curThinkingDots = lerp(this.curThinkingDots, preset.thinkingDots, exprLerp);

      // Blink state machine
      this._stepBlinkState(nowMs, preset);

      // Gaze & head turn spring physics
      const rawGazeX = this.gazeOverride !== null
        ? this.gazeOverride.x
        : clamp(this.gazeTarget.x * 0.85 + preset.gazeBiasX, -1, 1);
      const rawGazeY = this.gazeOverride !== null
        ? this.gazeOverride.y
        : clamp(this.gazeTarget.y * 0.85 + preset.gazeBiasY, -1, 1);

      const prevYawVel = this.springYaw.vel;
      if (effDt > 0) {
        this.springYaw.step(rawGazeX, effDt);
        this.springPitch.step(rawGazeY, effDt);
        this.springSparkleX.step(rawGazeX, effDt);
        this.springSparkleY.step(rawGazeY, effDt);
      } else if (this.gazeOverride !== null) {
        this.springYaw.reset(rawGazeX);
        this.springPitch.reset(rawGazeY);
        this.springSparkleX.reset(rawGazeX);
        this.springSparkleY.reset(rawGazeY);
      }
      const yawAcc = effDt > 0 ? clamp((this.springYaw.vel - prevYawVel) / effDt, -18, 18) : 0;

      // Ambient starlight breeze + turn acceleration driving 2nd-order soft-body springs
      const t = this.simTimeSec;
      const windBase = Math.sin(t * 1.15) * 0.22 + Math.sin(t * 2.42 + 0.9) * 0.09;
      const activePoseNow = this.poseTransition ? this.poseTransition.toPose : this.pose;
      const capeWindMul = (activePoseNow === 'guard' || activePoseNow === 'leap' || activePoseNow === 'sword') ? 1.85 : 1.0;
      if (effDt > 0) {
        this.springAhoge.step(-yawAcc * 0.032 + windBase * 0.55 - this.springYaw.pos * 0.14, effDt);
        this.springRibbon.step(-yawAcc * 0.045 + windBase * 0.95 * capeWindMul - this.springYaw.pos * 0.20, effDt);
        this.springHairL.step(-yawAcc * 0.025 + Math.sin(t * 1.35 + 0.4) * 0.24 * capeWindMul, effDt);
        this.springHairR.step(-yawAcc * 0.025 + Math.sin(t * 1.35 + 1.1) * 0.24 * capeWindMul, effDt);
        this.springCapeL.step(-yawAcc * 0.035 + Math.sin(t * 1.05 * capeWindMul + 0.2) * 0.34 * capeWindMul, effDt);
        this.springCapeR.step(-yawAcc * 0.035 + Math.sin(t * 1.05 * capeWindMul + 1.5) * 0.34 * capeWindMul, effDt);
      }

      // Pose transition evaluation
      const poseFx = computePoseTransitionKinematics(this.poseTransition, nowMs);
      if (this.poseTransition && !poseFx.active && !this.frozen) {
        this.pose = this.poseTransition.toPose;
        this.poseTransition = null;
      }
      let drawPose = poseFx.drawPose || this.pose;
      if (drawPose !== 'idle') {
        const pSpCheck = resolvePoseSpec(resourceState.spec, drawPose);
        const atlasKeyCheck = resolvePoseAtlasKey(pSpCheck);
        const imgCheck = resourceState.images[atlasKeyCheck];
        if (!pSpCheck || !imgCheck || !imgCheck.naturalWidth) {
          drawPose = 'idle';
        }
      }

      // Grounded poses NEVER float, tilt, or balloon-stretch whole-body (0.0px foot drift!).
      // Only airborne 'leap' glides along a graceful mid-air arc; grounded actions animate via articulated limbs/props.
      const poseAnim = {dy: 0, rot: 0, sx: 1, sy: 1};
      if (!isStatic && drawPose === 'leap') {
        poseAnim.dy = -9.5 + Math.sin(t * 3.8) * 7.5;
        poseAnim.rot = Math.sin(t * 2.6) * 0.022;
      }

      // Pat kinematics
      const patFx = computePatKinematics(this.patState, nowMs);
      if (this.patState && !patFx.active && !this.frozen) {
        this.patState = null;
      }

      // Penguin sub-rig state & full 8-pose synchronization (driven by rig.json penguinSync)
      const pengPatFx = computePenguinPatKinematics(this.pengPat, nowMs);
      if (this.pengPat && !pengPatFx.active && !this.frozen) {
        this.pengPat = null;
      }
      if (!isStatic && nowMs >= this.pengNextBlinkAt) {
        this.pengBlinkEndAt = nowMs + 170;
        this.pengNextBlinkAt = nowMs + 3200 + Math.random() * 3400;
      }

      const pAnchor = resourceState.spec?.penguin?.companionStageAnchor || {offsetX: 236, offsetY: 16, scale: 0.34};
      const pengBreath = isStatic ? 0 : Math.sin(this.breathPhase * 1.18 + 1.25);
      const pSync = resolvePoseSpec(resourceState.spec, drawPose)?.penguinSync || null;
      let pengTargetTilt = 0;
      let pengOffsetX = 0;
      let pengOffsetY = 0;
      let pengSyncHopY = 0;
      let pengSyncScaleX = 1;
      let pengSyncScaleY = 1;
      let pengEyeMode = 'open';
      let pengFlapBase = isStatic ? 0 : Math.sin(t * 2.6 + 0.6) * 8.5;
      let pengSyncBlush = 0.18;

      if (pSync) {
        const ws = Number(pSync.wingSpeed || 1.5);
        const wa = Number(pSync.wingAmpDeg || 10);
        const hopA = Number(pSync.hopAmpPx || 0);
        pengSyncBlush = Number.isFinite(Number(pSync.blush)) ? Number(pSync.blush) : 0.22;
        if (pSync.eyes === 'blink') pengEyeMode = 'blink';
        else if (pSync.eyes === 'smile') pengEyeMode = 'smile';

        if (pSync.mode === 'study_lean' || drawPose === 'read') {
          pengTargetTilt = ((Number(pSync.tiltDeg) || -7.5) * Math.PI) / 180;
          pengOffsetX = -22;
          pengFlapBase = isStatic ? 0 : Math.sin(t * ws * 2.4) * wa;
        } else if (pSync.mode === 'nap_sync' || drawPose === 'sleep') {
          pengTargetTilt = 0.04;
          pengOffsetY = 12;
          pengEyeMode = 'blink';
          pengFlapBase = isStatic ? 0 : Math.sin(t * ws * 2.2) * wa;
        } else if (pSync.mode === 'cheer_hop' || drawPose === 'wave') {
          pengFlapBase = isStatic ? wa * 0.45 : Math.sin(t * ws * 2.4) * wa;
          pengSyncHopY = isStatic ? 0 : -Math.abs(Math.sin(t * 3.8)) * hopA;
          if (!isStatic && Math.sin(t * 1.4) > -0.2) pengEyeMode = 'smile';
        } else if (pSync.mode === 'rally_cheer' || drawPose === 'sword') {
          pengFlapBase = isStatic ? wa * 0.45 : Math.sin(t * ws * 2.5) * wa;
          pengSyncHopY = isStatic ? 0 : -Math.abs(Math.sin(t * 3.2)) * hopA;
          if (!isStatic && Math.sin(t * 1.6) > 0.1) pengEyeMode = 'smile';
        } else if (pSync.mode === 'leap_follow' || drawPose === 'leap') {
          pengFlapBase = isStatic ? wa * 0.5 : Math.sin(t * ws * 2.8) * wa;
          pengSyncHopY = isStatic ? -hopA * 0.45 : -Math.abs(Math.sin(t * 4.2)) * hopA - 4;
          pengTargetTilt = isStatic ? -0.06 : Math.sin(t * 3.2) * 0.09 - 0.04;
          pengEyeMode = 'smile';
        } else if (pSync.mode === 'salute_relay' || drawPose === 'command') {
          pengFlapBase = isStatic ? wa * 0.35 : Math.sin(t * ws * 2.6) * wa;
          pengSyncHopY = isStatic ? 0 : -Math.abs(Math.sin(t * 2.6)) * hopA * 0.55;
          pengSyncScaleY = 1.035;
          pengSyncScaleX = 0.975;
          pengOffsetX = 4;
        } else if (pSync.mode === 'peek_note' || drawPose === 'note') {
          const baseTiltRad = ((Number(pSync.tiltDeg) || -8.0) * Math.PI) / 180;
          pengTargetTilt = baseTiltRad + (isStatic ? 0 : Math.sin(t * 2.2) * 0.035);
          pengOffsetX = -18;
          pengFlapBase = isStatic ? 0 : Math.sin(t * ws * 2.4) * wa;
          pengSyncHopY = isStatic ? 0 : -Math.abs(Math.sin(t * 1.9)) * hopA * 0.5;
        } else if (pSync.mode === 'alert_huddle' || drawPose === 'guard') {
          const crouch = Number(pSync.crouchScaleY) || 0.92;
          pengSyncScaleY = crouch;
          pengSyncScaleX = 1.0 + (1.0 - crouch) * 0.7;
          pengOffsetY = 5;
          pengTargetTilt = isStatic ? 0.04 : Math.sin(t * 4.8) * 0.11;
          pengFlapBase = isStatic ? 4 : Math.sin(t * ws * 3.2) * wa;
        }
      }

      if (effDt > 0) {
        this.springPengTilt.step(pengTargetTilt, effDt);
      } else {
        this.springPengTilt.reset(pengTargetTilt);
      }

      if (pengPatFx.smile) {
        pengEyeMode = 'smile';
      } else if (nowMs < this.pengBlinkEndAt && drawPose !== 'sleep') {
        pengEyeMode = 'blink';
      }

      const flapTotal = pengFlapBase + pengPatFx.flapBoost;
      const wingLeftDeg = clamp(-flapTotal, -22, 42);
      const wingRightDeg = clamp(flapTotal, -42, 22);

      // Compute final eye mix: manual blinkOverride always wins over smileEyes for inspection!
      const effSmileMix = this.blinkOverride !== null
        ? 0
        : clamp(Math.max(this.curSmileEyes, patFx.smileBoost), 0, 1);
      const effClosedMix = this.blinkVal >= 0.88
        ? smoothstep(0.88, 0.96, this.blinkVal)
        : 0;

      const stage = this._computeStageMapping();
      const headBreath = isStatic ? 0 : Math.sin(this.breathPhase - 0.58);
      const rootSx = poseFx.scaleX * patFx.scaleX;
      const rootSy = poseFx.scaleY * patFx.scaleY;
      const rootDy = poseFx.dy + patFx.dy;
      const rootRot = 0;

      const yaw = this.springYaw.pos;
      const pitch = this.springPitch.pos;

      return {
        spec: resourceState.spec,
        images: resourceState.images,
        pixelW: Math.round(this.cssW * this.dpr),
        pixelH: Math.round(this.cssH * this.dpr),
        cssW: this.cssW,
        cssH: this.cssH,
        dpr: this.dpr,
        stageScale: stage.stageScale,
        stageCenterX: stage.stageCenterX,
        stageCenterY: stage.stageCenterY,
        originX: stage.originX,
        originY: stage.originY,
        showPenguin: stage.effPenguin,

        timeSec: this.simTimeSec,
        breathPhase: this.breathPhase,
        breathAmp: isStatic ? 0 : 1.0,
        drawPose,
        rootXform: [rootSx, rootSy, rootDy, rootRot],

        yaw,
        pitch,
        gazeX: rawGazeX,
        gazeY: rawGazeY,
        sparkleLagX: this.springSparkleX.pos,
        sparkleLagY: this.springSparkleY.pos,

        headTx: yaw * 6.5,
        headTy: pitch * 3.8 - headBreath * 2.2 + patFx.headPressY,
        headRot: yaw * 0.045 + patFx.headTilt + headBreath * 0.005,
        patHeadPressY: patFx.headPressY,

        blushParallaxX: yaw * 3.0,
        blushParallaxY: pitch * 1.6,
        eyeParallaxX: yaw * 4.4,
        eyeParallaxY: pitch * 2.4,
        bangsParallaxX: yaw * 5.2,
        bangsParallaxY: pitch * 2.8,

        springAhoge: this.springAhoge.pos,
        springRibbon: this.springRibbon.pos,
        springHairL: this.springHairL.pos,
        springHairR: this.springHairR.pos,
        springCapeL: this.springCapeL.pos,
        springCapeR: this.springCapeR.pos,
        angryVib: isStatic ? 0 : preset.ahogeFreq,

        blink: this.blinkVal,
        smileEyeMix: effSmileMix,
        closedEyeMix: effClosedMix,
        irisScale: this.curIrisScale,
        sparkleAlpha: this.curSparkle,
        blushAlpha: clamp(this.curBlush + patFx.blushBoost, 0, 1),
        browKey: preset.brow,
        browDy: this.curBrowDy,
        mouthIndex: this.mouthIndex,
        prevMouthIndex: this.prevMouthIndex,
        mouthCrossfade: this.mouthCrossfade,
        jawDipY: this.jawDipY,
        mouthScaleY: this.mouthScaleY,
        thinkingDots: this.curThinkingDots,

        poseFx,
        poseAnim,
        particles: this.particles,

        penguin: {
          footX: 508 + pAnchor.offsetX,
          footY: 948 + pAnchor.offsetY,
          scale: pAnchor.scale,
          scaleX: (1 - pengBreath * 0.012) * pengPatFx.scaleX * pengSyncScaleX,
          scaleY: (1 + pengBreath * 0.018) * pengPatFx.scaleY * pengSyncScaleY,
          hopY: pengPatFx.hopY + pengSyncHopY,
          tilt: this.springPengTilt.pos + pengPatFx.tilt + pengBreath * 0.018,
          offsetX: pengOffsetX,
          offsetY: pengOffsetY,
          wingLeftDeg,
          wingRightDeg,
          eyeMode: pengEyeMode,
          blush: clamp(pengSyncBlush + pengPatFx.blush, 0, 1),
        },
      };
    }

    renderOnce(nowMs = performance.now(), external2dCtx = null) {
      if (this.destroyed || isMinimalBrandAssetsMode() || !resourceState.ready || !resourceState.spec) return false;
      const frame = this._stepSimulation(nowMs, 0);
      return this._dispatchRender(frame, external2dCtx);
    }

    renderWithDt(nowMs, dt, external2dCtx = null) {
      if (this.destroyed || isMinimalBrandAssetsMode() || !resourceState.ready || !resourceState.spec) return false;
      const frame = this._stepSimulation(nowMs, dt);
      return this._dispatchRender(frame, external2dCtx);
    }

    _dispatchRender(frame, external2dCtx = null) {
      if (this.activeBackendName === 'webgl2' && this.glBackend && this.glBackend.isAlive()) {
        const ok = this.glBackend.render(frame);
        if (ok) {
          if (this.mountMode === 'composite') {
            const targetCtx = external2dCtx || (this.canvas?.getContext ? this.canvas.getContext('2d') : null);
            if (targetCtx && this.glOffscreen) {
              targetCtx.save();
              targetCtx.setTransform(1, 0, 0, 1, 0, 0);
              targetCtx.drawImage(this.glOffscreen, 0, 0, frame.pixelW, frame.pixelH);
              targetCtx.restore();
            }
          }
          return true;
        }
        // Automatic fallback to shared-skeleton Canvas 2D on WebGL2 context issue
        this._yieldWebGL2Slot();
      }
      const c2d = this._ensureCanvas2D();
      if (c2d) {
        return c2d.render(frame, external2dCtx);
      }
      return false;
    }

    _tick(ts) {
      this.rafId = 0;
      if (isMinimalBrandAssetsMode()) {
        this._degradeForMinimalMode();
        return;
      }
      if (!this._isEffectivelyVisible() || !this.autoRun || reducedMotionQuery.matches || this.frozen) {
        this.measuredFps = 0;
        return;
      }
      const dt = this.lastFrameTs ? clamp((ts - this.lastFrameTs) / 1000, 0.001, 0.08) : 0.016;
      if (this.lastFrameTs && ts > this.lastFrameTs) {
        this.fpsSamples.push(1000 / Math.max(4, ts - this.lastFrameTs));
        if (this.fpsSamples.length > 20) this.fpsSamples.shift();
        const avg = this.fpsSamples.reduce((a, b) => a + b, 0) / this.fpsSamples.length;
        this.measuredFps = Math.round(avg);
      }
      this.lastFrameTs = ts;
      this.renderWithDt(ts, dt);
      this.rafId = window.requestAnimationFrame(this._boundTick);
    }

    getDiagnostics() {
      return {
        fps: this.measuredFps,
        rendererMode: this.activeBackendName,
        requestedRenderer: this.requestedRenderer,
        activeWebGL2Contexts: glSlotManager.getTotalActiveCount(),
        maxWebGL2Contexts: MAX_PAGE_WEBGL2_CONTEXTS,
        rigWebGL2Contexts: glSlotManager.getRigCount(),
        rigTier: 'tier-a',
        supportsBlinkGaze: true,
        reducedMotion: Boolean(reducedMotionQuery.matches),
        pose: this.pose,
        targetPose: this.targetPose,
        expression: this.expression,
        blink: Number(this.blinkVal.toFixed(3)),
        mouth: this.mouthIndex,
        lipSync: Number(this.lipSync.toFixed(3)),
        speakingDemo: this.speakingDemo,
        frozen: this.frozen,
        frozenLabel: this.frozenLabel,
        showPenguin: this.showPenguin,
        atlasReady: Boolean(resourceState.ready && !isMinimalBrandAssetsMode()),
        actionsAtlasReady: Boolean(!isMinimalBrandAssetsMode() && isValidAtlasImage(resourceState.images.actions, MIN_ATLAS_DIMENSION)),
        minimalDegraded: isMinimalBrandAssetsMode(),
        availablePoses: POSES,
      };
    }

    cancelPoseSequence() {
      if (!this._seqTimers?.length) return;
      for (const tid of this._seqTimers) {
        try { window.clearTimeout(tid); } catch { /* ignore */ }
      }
      this._seqTimers.length = 0;
    }

    playPoseSequence(steps = []) {
      this.cancelPoseSequence();
      if (!Array.isArray(steps) || !steps.length) return;
      let offsetMs = 0;
      for (const step of steps) {
        if (!step || typeof step !== 'object') continue;
        const delayMs = Math.max(0, Number(step.delayMs || 0));
        const apply = () => {
          if (this.destroyed) return;
          if (step.expression) this.setExpression(step.expression);
          if (step.pose) this.setPose(step.pose, step.poseOpts || {});
          if (typeof step.lipSync === 'number') this.setLipSync(step.lipSync);
        };
        if (offsetMs + delayMs === 0) {
          apply();
        } else {
          const tid = window.setTimeout(apply, offsetMs + delayMs);
          this._seqTimers.push(tid);
        }
        offsetMs += delayMs + Math.max(0, Number(step.holdMs || 0));
      }
    }

    destroy() {
      if (this.destroyed) return;
      this.destroyed = true;
      activeRigControllers.delete(this);
      this.cancelPoseSequence();
      if (this.rafId) {
        window.cancelAnimationFrame(this.rafId);
        this.rafId = 0;
      }
      resourceState.listeners.delete(this._boundResourceReady);
      document.removeEventListener('visibilitychange', this._boundVisibility);
      if (typeof reducedMotionQuery.removeEventListener === 'function') {
        reducedMotionQuery.removeEventListener('change', this._boundReducedMotion);
      }
      if (this._resizeObserver) this._resizeObserver.disconnect();
      if (this._intersectionObserver) this._intersectionObserver.disconnect();
      glSlotManager.release(this);
      if (this.glBackend) {
        this.glBackend.destroy();
        this.glBackend = null;
      }
      if (this.c2dBackend) {
        this.c2dBackend.destroy();
        this.c2dBackend = null;
      }
      this.glOffscreen = null;
    }
  }

  /* ==========================================================================
   * 11. Zero-WebGL2 60fps Canvas 2D 5-Layer Live Peeking Face Renderer
   *     Shared by composer peeking mascot (#body / #hero-topic-input) and
   *     /saber-showcase mini composer preview. Strictly 0 WebGL2 contexts.
   * ========================================================================== */
  const PEEK_CROP_X = 148;
  const PEEK_CROP_Y = 64;
  const PEEK_CROP_W = 720;
  const PEEK_CROP_H = 540;
  const PEEK_TYPING_HOLD_MS = 1800;

  class PeekingFace2D {
    constructor(canvas, opts = {}) {
      this.canvas = canvas;
      const minimalNow = isMinimalBrandAssetsMode();
      this.ctx = (!minimalNow && canvas && typeof canvas.getContext === 'function') ? canvas.getContext('2d') : null;
      this.opts = opts || {};
      this.baseWidth = Math.max(48, Number(opts.baseWidth) || 112);
      this.baseHeight = Math.max(36, Number(opts.baseHeight) || 84);
      this.autoRun = opts.autoRun !== false;
      this.onReady = typeof opts.onReady === 'function' ? opts.onReady : null;

      this.destroyed = false;
      this.active = Boolean(!minimalNow && opts.active !== false);
      this.readyNotified = false;
      this.rafId = 0;
      this.lastFrameTs = 0;
      this.simTimeSec = 0;
      this.measuredFps = 0;
      this.fpsSamples = [];

      // Scratch canvases for strict L2 eye-white source-atop clipping, crease-free blink & soft torso mask
      this._eyeScratch = null;
      this._eyeCtx = null;
      this._lidScratch = null;
      this._lidCtx = null;
      this._torsoMaskCanvas = null;

      // Mood & external targets
      this.moodState = 'idle';
      this.napMode = false;
      this.cheerActive = false;
      this.pattingActive = false;
      this.pointerX = 0;
      this.pointerY = 0;
      this.pointerActive = false;

      // Typing caret reading & micro-reaction state
      this.focusLookActive = false;
      this.typingCaretActive = false;
      this.typingGazeX = -0.55;
      this.typingGazeY = 0.72;
      this.lastTypingAt = -Infinity;
      this.lastKeystrokeAt = -Infinity;
      this.lastNodAt = -Infinity;
      this.typingMouthUntil = 0;
      this.typingMouthFlip = false;
      this.typingCharCount = 0;
      this.typingTiltBudget = 7;
      this.typingTiltTargetDeg = -2.4;
      this.typingTiltSign = -1;
      this.typingBlinkBudget = 12;
      this.typingSparkBudget = 13;
      this.typingSparkUntil = 0;
      this.typingSparkStartedAt = 0;
      this.sendCheerUntil = 0;
      this.patCheerUntil = 0;
      this.cheerSparks = [];

      // 2nd-order damped spring systems
      this.gazeXSpring = new Spring1D(220, 22, 0);
      this.gazeYSpring = new Spring1D(220, 22, 0);
      this.sparkleXSpring = new Spring1D(105, 14, 0);
      this.sparkleYSpring = new Spring1D(105, 14, 0);
      this.headYawSpring = new Spring1D(115, 17, 0);
      this.headPitchSpring = new Spring1D(115, 17, 0);
      this.ahogeSpring = new Spring1D(175, 9.2, 0);
      this.ribbonSpring = new Spring1D(38, 5.8, 0);
      this.tiltSpring = new Spring1D(95, 14, 0);
      this.nodSpring = new Spring1D(165, 14, 0);

      // Smooth facial channels
      this.targetGazeX = 0;
      this.targetGazeY = 0;
      this.gazeX = 0;
      this.gazeY = 0;
      this.blushAlpha = 0.22;
      this.smileEyeMix = 0;
      this.napSleepMix = 0;
      this.mouthIndex = 0;
      this.prevMouthIndex = 0;
      this.mouthCrossfade = 1;
      this.browKey = 'brow_normal';
      this.browDy = 0;
      this.irisScale = 1;
      this.sparkleAlpha = 0.16;
      this._lastHeadRotDeg = 0;

      // Non-uniform organic blink state machine (2.8-5.5s, 110ms close / 160ms elastic open, 18% double)
      this.blinkPhase = 'open'; // 'open' | 'closing' | 'hold' | 'opening' | 'gap'
      this.blinkTimerMs = 2800 + Math.random() * 2700;
      this.blinkElapsedMs = 0;
      this.blinkDoubleLeft = 0;
      this.blinkVal = 0;

      this._boundTick = ts => this._tick(ts);
      this._boundResourceReady = () => this._handleResourcesReady();
      this._boundVisibility = () => this.syncRunning();
      this._boundReducedMotion = () => {
        if (reducedMotionQuery.matches) {
          this.stopLoop();
          this.renderStaticFrame();
        } else {
          this.syncRunning();
        }
      };

      activePeekingFaces.add(this);
      resourceState.faceListeners.add(this._boundResourceReady);
      document.addEventListener('visibilitychange', this._boundVisibility);
      if (typeof reducedMotionQuery.addEventListener === 'function') {
        reducedMotionQuery.addEventListener('change', this._boundReducedMotion);
      }

      if (!isMinimalBrandAssetsMode()) {
        if (resourceState.faceReady) {
          this._handleResourcesReady();
        } else {
          loadPeekingResources(false);
        }
      }
    }

    _degradeForMinimalMode() {
      this.stopLoop();
      this.active = false;
      if (this.ctx && this.canvas) {
        try {
          this.ctx.setTransform(1, 0, 0, 1, 0, 0);
          this.ctx.clearRect(0, 0, this.canvas.width || 0, this.canvas.height || 0);
        } catch { /* ignore */ }
      }
      this.ctx = null;
    }

    _nowMs() {
      return typeof performance !== 'undefined' && typeof performance.now === 'function'
        ? performance.now()
        : Date.now();
    }

    _ensureScratch(propCanvas, propCtx, w, h) {
      if (!this[propCanvas] && typeof document !== 'undefined' && typeof document.createElement === 'function') {
        this[propCanvas] = document.createElement('canvas');
        this[propCtx] = this[propCanvas].getContext ? this[propCanvas].getContext('2d') : null;
      }
      const c = this[propCanvas];
      if (!c || !this[propCtx]) return null;
      if (c.width !== w || c.height !== h) {
        c.width = w;
        c.height = h;
      }
      return this[propCtx];
    }

    _handleResourcesReady() {
      if (this.destroyed || isMinimalBrandAssetsMode() || !resourceState.faceReady) return;
      const rendered = this.renderStaticFrame();
      if (rendered && !this.readyNotified) {
        this.readyNotified = true;
        if (this.onReady) {
          try { this.onReady(this); } catch { /* ignore */ }
        }
      }
      this.syncRunning();
    }

    isReady() {
      return Boolean(
        !isMinimalBrandAssetsMode()
        && resourceState.faceReady
        && resourceState.spec
        && isValidAtlasImage(resourceState.images.knight_rig, MIN_ATLAS_DIMENSION),
      );
    }

    _canAnimate() {
      if (this.destroyed || isMinimalBrandAssetsMode() || !this.active || !this.autoRun || !this.isReady()) return false;
      if (reducedMotionQuery.matches) return false;
      if (document.hidden || window.__avalonWindowVisible === false) return false;
      if (this.canvas && this.canvas.isConnected === false) return false;
      return true;
    }

    syncRunning() {
      if (this._canAnimate()) {
        if (!this.rafId && typeof window.requestAnimationFrame === 'function') {
          this.lastFrameTs = 0;
          this.rafId = window.requestAnimationFrame(this._boundTick);
        }
      } else {
        this.stopLoop();
      }
    }

    stopLoop() {
      if (this.rafId && typeof window.cancelAnimationFrame === 'function') {
        window.cancelAnimationFrame(this.rafId);
      }
      this.rafId = 0;
      this.lastFrameTs = 0;
      this.measuredFps = 0;
    }

    setActive(flag) {
      const next = Boolean(flag);
      if (next === this.active) {
        this.syncRunning();
        return;
      }
      this.active = next;
      if (!this.active) {
        this.stopLoop();
      } else {
        if (this.isReady()) this.renderStaticFrame();
        this.syncRunning();
      }
    }

    setPointerTarget(nx, ny, active = true) {
      this.pointerActive = Boolean(active);
      if (this.pointerActive) {
        this.pointerX = clamp(Number(nx) || 0, -1, 1);
        this.pointerY = clamp(Number(ny) || 0, -1, 1);
      } else {
        this.pointerX = 0;
        this.pointerY = 0;
      }
    }

    setMoodState(stateId, opts = {}) {
      this.moodState = String(stateId || 'idle');
      if (typeof opts.nap === 'boolean') this.napMode = opts.nap;
      if (typeof opts.cheer === 'boolean') this.cheerActive = opts.cheer;
      if (typeof opts.patting === 'boolean') this.pattingActive = opts.patting;
      if (this.napMode) {
        this.typingCaretActive = false;
      }
      if (reducedMotionQuery.matches && this.active && this.isReady()) {
        this.renderStaticFrame();
      }
    }

    triggerBlink(allowDouble = false) {
      if (this.napMode || this.smileEyeMix > 0.45) return;
      if (this.blinkPhase === 'open') {
        this.blinkPhase = 'closing';
        this.blinkElapsedMs = 0;
        this.blinkDoubleLeft = allowDouble && Math.random() < 0.18 ? 1 : 0;
      }
    }

    setInputFocused(focused, caretInfo = null) {
      this.focusLookActive = Boolean(focused);
      if (this.focusLookActive && caretInfo) {
        if (typeof caretInfo.gazeX === 'number' && Number.isFinite(caretInfo.gazeX)) {
          this.typingGazeX = clamp(caretInfo.gazeX, -0.88, 0.72);
        }
        if (typeof caretInfo.gazeY === 'number' && Number.isFinite(caretInfo.gazeY)) {
          this.typingGazeY = clamp(caretInfo.gazeY, 0.35, 0.92);
        }
      }
      if (!this.focusLookActive) {
        this.typingCaretActive = false;
      }
      if (reducedMotionQuery.matches && this.active && this.isReady()) {
        this.renderStaticFrame();
      } else {
        this.syncRunning();
      }
    }

    notifyTyping(info = {}) {
      const now = (typeof info.nowMs === 'number' && Number.isFinite(info.nowMs)) ? info.nowMs : this._nowMs();
      this.napMode = false;

      if (typeof info.gazeX === 'number' && Number.isFinite(info.gazeX)) {
        this.typingGazeX = clamp(info.gazeX, -0.88, 0.72);
      }
      if (typeof info.gazeY === 'number' && Number.isFinite(info.gazeY)) {
        this.typingGazeY = clamp(info.gazeY, 0.35, 0.92);
      } else {
        this.typingGazeY = 0.72;
      }
      this.targetGazeX = this.typingGazeX;
      this.targetGazeY = this.typingGazeY;

      const hasCharDelta = typeof info.charDelta === 'number' && Number.isFinite(info.charDelta);
      const charDelta = hasCharDelta ? info.charDelta : 1;
      const isLineBreak = Boolean(info.lineBreak);
      const isFocusOnly = Boolean(info.focusOnly);
      const isKeystroke = !isFocusOnly && info.keystroke !== false && (!hasCharDelta || charDelta !== 0 || isLineBreak);
      const totalLen = Math.max(0, Number(info.totalLen) || 0);
      const dtKey = now - this.lastKeystrokeAt;

      if (isFocusOnly) {
        this.focusLookActive = true;
      } else if (isKeystroke) {
        this.focusLookActive = true;
        this.typingCaretActive = true;
        this.lastTypingAt = now;
      } else if (this.typingCaretActive) {
        this.lastTypingAt = now;
      }

      if (isKeystroke && (dtKey >= 45 || !Number.isFinite(dtKey))) {
        this.lastKeystrokeAt = now;
        this.typingCharCount++;

        // Playful ahoge spring bounce scaled gently by typing cadence (clamped against jitter)
        const cadenceBoost = dtKey < 190 ? 1.25 : 0.95;
        const dir = (this.typingCharCount % 2 === 0 ? 1 : -1) * (charDelta < 0 ? -0.85 : 1.0);
        this.ahogeSpring.impulse(dir * (3.6 * cadenceBoost) + (isLineBreak ? 2.4 : 0));
        this.ribbonSpring.impulse(dir * 0.42);

        // Gentle attentive micro-nod (debounced >= 95ms)
        if ((now - this.lastNodAt) >= 95 || !Number.isFinite(this.lastNodAt)) {
          this.lastNodAt = now;
          this.nodSpring.impulse(isLineBreak ? 26 : 18);
        }

        // Curious head tilt alternates smoothly every 6-10 characters within +-3.5deg
        this.typingTiltBudget--;
        if (this.typingTiltBudget <= 0 || isLineBreak) {
          this.typingTiltBudget = 6 + Math.floor(Math.random() * 5);
          this.typingTiltSign = -this.typingTiltSign;
          this.typingTiltTargetDeg = this.typingTiltSign * (2.3 + Math.random() * 1.2);
        }

        // Subtle mouth micro-movement (mouth_0 <-> mouth_1 silent reading rhythm)
        this.typingMouthFlip = !this.typingMouthFlip || (this.typingCharCount % 3 !== 0);
        if (this.typingMouthFlip) {
          this.typingMouthUntil = now + 260;
        }

        // Occasional clear blink every 10-16 characters
        this.typingBlinkBudget--;
        if (this.typingBlinkBudget <= 0) {
          this.typingBlinkBudget = 10 + Math.floor(Math.random() * 7);
          this.triggerBlink(false);
        }

        // Restrained single gold-blue star glint near ahoge during sustained typing
        this.typingSparkBudget--;
        if (totalLen >= 10 && this.typingSparkBudget <= 0) {
          this.typingSparkBudget = 12 + Math.floor(Math.random() * 5);
          this.typingSparkStartedAt = now;
          this.typingSparkUntil = now + 420;
        }
      }

      if (reducedMotionQuery.matches && this.active && this.isReady()) {
        this.renderStaticFrame();
      } else {
        this.syncRunning();
      }
    }

    notifySendCheer(nowOverride = null) {
      const now = (typeof nowOverride === 'number' && Number.isFinite(nowOverride)) ? nowOverride : this._nowMs();
      this.napMode = false;
      this.focusLookActive = false;
      this.typingCaretActive = false;
      this.sendCheerUntil = now + 980;
      this.smileEyeMix = Math.max(this.smileEyeMix, 0.94);
      this.napSleepMix = 0;
      this.blinkVal = 0;
      this.blinkPhase = 'open';
      this.prevMouthIndex = 4;
      this.mouthIndex = 4;
      this.mouthCrossfade = 1;
      this.browKey = 'brow_happy';
      this.browDy = -3.0;
      this.blushAlpha = Math.max(this.blushAlpha, 0.80);
      this.ahogeSpring.impulse(-8.4);
      this.ribbonSpring.impulse(-1.4);
      this.nodSpring.impulse(-38);
      this.tiltSpring.impulse(22);
      this.cheerSparks = [
        {x: 342, y: 174, r: 16, startedAt: now, dur: 560, gold: true},
        {x: 684, y: 158, r: 18, startedAt: now + 30, dur: 600, gold: false},
        {x: 428, y: 112, r: 14, startedAt: now + 50, dur: 520, gold: true},
      ];
      if (this.isReady()) {
        // Render an immediate cheer frame so even if saber-director deploys right away,
        // the 200ms fade-out displays crescent smile eyes + mouth_4 + starlight sparkles!
        this.renderFrame(now + 40);
      }
      if (!reducedMotionQuery.matches) {
        this.syncRunning();
      }
    }

    notifyHeadPat(isEasterEgg = false, nowOverride = null) {
      const now = (typeof nowOverride === 'number' && Number.isFinite(nowOverride)) ? nowOverride : this._nowMs();
      this.napMode = false;
      this.patCheerUntil = now + (isEasterEgg ? 1100 : 620);
      this.ahogeSpring.impulse(isEasterEgg ? 9.5 : 6.2);
      this.ribbonSpring.impulse(isEasterEgg ? 1.8 : 1.0);
      this.nodSpring.impulse(isEasterEgg ? 44 : 30);
      this.tiltSpring.impulse((Math.random() < 0.5 ? -1 : 1) * (isEasterEgg ? 34 : 20));
      if (isEasterEgg) {
        this.cheerSparks = [
          {x: 340, y: 170, r: 17, startedAt: now, dur: 640, gold: true},
          {x: 690, y: 156, r: 19, startedAt: now + 45, dur: 660, gold: false},
        ];
      }
      if (reducedMotionQuery.matches && this.active && this.isReady()) {
        this.renderStaticFrame();
      } else {
        this.syncRunning();
      }
    }

    _stepBlink(dtMs, suppressed) {
      if (suppressed) {
        this.blinkVal = lerp(this.blinkVal, 0, clamp(dtMs / 90, 0, 1));
        this.blinkPhase = 'open';
        return;
      }
      if (this.blinkPhase === 'open') {
        this.blinkVal = 0;
        this.blinkTimerMs -= dtMs;
        if (this.blinkTimerMs <= 0) {
          this.blinkPhase = 'closing';
          this.blinkElapsedMs = 0;
          this.blinkDoubleLeft = Math.random() < 0.18 ? 1 : 0;
        }
      } else if (this.blinkPhase === 'closing') {
        this.blinkElapsedMs += dtMs;
        const u = clamp(this.blinkElapsedMs / 110, 0, 1);
        this.blinkVal = Math.pow(u, 1.55);
        if (u >= 1) {
          this.blinkPhase = 'hold';
          this.blinkElapsedMs = 0;
          this.blinkVal = 1;
        }
      } else if (this.blinkPhase === 'hold') {
        this.blinkElapsedMs += dtMs;
        this.blinkVal = 1;
        if (this.blinkElapsedMs >= 20) {
          this.blinkPhase = 'opening';
          this.blinkElapsedMs = 0;
        }
      } else if (this.blinkPhase === 'opening') {
        this.blinkElapsedMs += dtMs;
        const u = clamp(this.blinkElapsedMs / 160, 0, 1);
        // Elastic crisp open curve
        this.blinkVal = clamp(Math.pow(1 - u, 2.15), 0, 1);
        if (u >= 1) {
          this.blinkVal = 0;
          if (this.blinkDoubleLeft > 0) {
            this.blinkDoubleLeft--;
            this.blinkPhase = 'gap';
            this.blinkElapsedMs = 0;
          } else {
            this.blinkPhase = 'open';
            const minGap = this.typingCaretActive ? 3400 : 2800;
            this.blinkTimerMs = minGap + Math.random() * 2700;
          }
        }
      } else if (this.blinkPhase === 'gap') {
        this.blinkElapsedMs += dtMs;
        this.blinkVal = 0;
        if (this.blinkElapsedMs >= 115) {
          this.blinkPhase = 'closing';
          this.blinkElapsedMs = 0;
        }
      }
    }

    _stepState(nowMs, dtSec) {
      const dt = clamp(dtSec, 0, 0.05);
      const dtMs = dt * 1000;
      this.simTimeSec += dt;

      const typingTimedOut = Number.isFinite(this.lastTypingAt) && (nowMs - this.lastTypingAt) > PEEK_TYPING_HOLD_MS;
      if (this.typingCaretActive && typingTimedOut) {
        this.typingCaretActive = false;
      }

      const isCheer = this.cheerActive || this.moodState === 'success' || nowMs < this.sendCheerUntil;
      const isPat = this.pattingActive || nowMs < this.patCheerUntil;
      const isNap = Boolean(this.napMode && !isCheer && !isPat && !this.typingCaretActive);
      const isThinking = !isNap && !isCheer && (
        this.moodState === 'thinking'
        || this.moodState === 'relaying'
        || this.moodState === 'collaborating'
        || this.moodState === 'connecting'
        || this.moodState === 'syncing'
      );
      const isAlert = !isNap && !isCheer && (this.moodState === 'warning' || this.moodState === 'error');
      const isTyping = !isNap && !isCheer && (this.typingCaretActive || (this.moodState === 'typing' && !typingTimedOut));
      const isFocusLook = !isNap && !isCheer && !isTyping && this.focusLookActive && !typingTimedOut;

      // 1. Target gaze vector
      let tGx = 0;
      let tGy = 0;
      if (isNap) {
        tGx = 0;
        tGy = 0.25;
      } else if (isTyping) {
        tGx = this.typingGazeX;
        tGy = this.typingGazeY;
        if (this.pointerActive) {
          tGx = clamp(tGx + this.pointerX * 0.08, -0.92, 0.78);
          tGy = clamp(tGy + this.pointerY * 0.06, 0.42, 0.94);
        }
      } else if (isFocusLook) {
        tGx = this.pointerActive ? clamp(this.typingGazeX * 0.55 + this.pointerX * 0.45, -0.95, 0.95) : this.typingGazeX;
        tGy = this.pointerActive ? clamp(0.45 + this.pointerY * 0.35, -0.4, 0.85) : 0.52;
      } else if (isThinking) {
        tGx = 0.34;
        tGy = -0.34;
        if (this.pointerActive) {
          tGx = clamp(tGx + this.pointerX * 0.42, -0.95, 0.95);
          tGy = clamp(tGy + this.pointerY * 0.32, -0.85, 0.85);
        }
      } else if (this.pointerActive) {
        tGx = this.pointerX;
        tGy = this.pointerY;
      }
      this.targetGazeX = tGx;
      this.targetGazeY = tGy;

      // 2. Step 2nd-order damped springs
      const prevYaw = this.headYawSpring.pos;
      this.gazeX = clamp(this.gazeXSpring.step(tGx, dt), -1.05, 1.05);
      this.gazeY = clamp(this.gazeYSpring.step(tGy, dt), -1.05, 1.05);
      this.sparkleXSpring.step(this.gazeX, dt);
      this.sparkleYSpring.step(this.gazeY, dt);

      const headYawTarget = isNap ? 0.12 : clamp(tGx * 0.88, -1, 1);
      const headPitchTarget = isNap ? 0.32 : clamp(tGy * 0.78, -1, 1);
      const yawNow = this.headYawSpring.step(headYawTarget, dt);
      this.headPitchSpring.step(headPitchTarget, dt);

      const yawVel = dt > 0.001 ? clamp((yawNow - prevYaw) / dt, -5, 5) : 0;
      const ahogeTarget = clamp(-yawVel * 0.14 + Math.sin(this.simTimeSec * 1.9) * 0.08, -0.6, 0.6);
      this.ahogeSpring.step(ahogeTarget, dt);
      this.ahogeSpring.pos = clamp(this.ahogeSpring.pos, -1.55, 1.55);

      const ribbonTarget = clamp(-yawVel * 0.12 + Math.sin(this.simTimeSec * 1.7 + 0.5) * 0.14, -0.8, 0.8);
      this.ribbonSpring.step(ribbonTarget, dt);
      this.ribbonSpring.pos = clamp(this.ribbonSpring.pos, -1.2, 1.2);

      const tiltTarget = isNap ? 1.8 : (isTyping ? this.typingTiltTargetDeg : 0);
      this.tiltSpring.step(tiltTarget, dt);
      this.nodSpring.step(isNap ? 5.0 : (isTyping ? 3.2 : 0), dt);

      // 3. Facial mood channels
      const targetSmile = (isCheer || isPat) ? 1 : 0;
      const targetNap = isNap ? 1 : 0;
      const targetBlush = (isCheer || isPat) ? 0.82 : (isTyping ? 0.44 : (isNap ? 0.30 : (isAlert ? 0.16 : 0.22)));
      const targetSparkle = isNap ? 0 : (isThinking ? 0.48 : (isTyping ? 0.24 : 0.16));
      const snapImmediate = Boolean(dt === 0 && reducedMotionQuery.matches);
      const smoothRate = snapImmediate ? 1 : clamp(dt * 12, 0, 1);

      this.smileEyeMix = lerp(this.smileEyeMix, targetSmile, smoothRate);
      this.napSleepMix = lerp(this.napSleepMix, targetNap, snapImmediate ? 1 : clamp(dt * 7, 0, 1));
      this.blushAlpha = lerp(this.blushAlpha, targetBlush, snapImmediate ? 1 : clamp(dt * 8, 0, 1));
      this.sparkleAlpha = lerp(this.sparkleAlpha, targetSparkle, smoothRate);
      this.irisScale = lerp(this.irisScale, isAlert ? 0.96 : 1.0, smoothRate);

      // Brow mapping
      if (isCheer || isPat) {
        this.browKey = 'brow_happy';
        this.browDy = lerp(this.browDy, -3.0, smoothRate);
      } else if (isAlert) {
        this.browKey = 'brow_angry';
        this.browDy = lerp(this.browDy, 2.4, smoothRate);
      } else if (isThinking) {
        this.browKey = 'brow_sad';
        this.browDy = lerp(this.browDy, -1.5, smoothRate);
      } else if (isTyping) {
        this.browKey = 'brow_normal';
        this.browDy = lerp(this.browDy, 1.6, smoothRate);
      } else {
        this.browKey = 'brow_normal';
        this.browDy = lerp(this.browDy, 0, smoothRate);
      }

      // Mouth mapping with 45ms crossfade
      let desiredMouth = 0;
      if (isCheer || isPat) {
        desiredMouth = 4;
      } else if (isAlert) {
        desiredMouth = 5;
      } else if (isThinking) {
        desiredMouth = (this.moodState === 'relaying' || this.moodState === 'collaborating') ? 5 : 1;
      } else if (isTyping) {
        desiredMouth = nowMs < this.typingMouthUntil ? 1 : 0;
      }
      if (desiredMouth !== this.mouthIndex) {
        this.prevMouthIndex = this.mouthIndex;
        this.mouthIndex = desiredMouth;
        this.mouthCrossfade = snapImmediate ? 1 : 0;
      }
      if (this.mouthCrossfade < 1) {
        this.mouthCrossfade = snapImmediate ? 1 : clamp(this.mouthCrossfade + dt / 0.045, 0, 1);
      }

      // Non-uniform natural blink
      this._stepBlink(dtMs, isNap || this.smileEyeMix > 0.35);

      // Prune expired cheer sparks
      if (this.cheerSparks.length) {
        this.cheerSparks = this.cheerSparks.filter(s => nowMs < (s.startedAt + s.dur));
      }
    }

    _drawFourPointStar(ctx, x, y, r, rgba) {
      if (rgba[3] <= 0.01 || r <= 0.5) return;
      const inner = r * 0.30;
      ctx.save();
      ctx.globalAlpha = clamp(rgba[3], 0, 1);
      ctx.fillStyle = `rgb(${Math.round(rgba[0] * 255)}, ${Math.round(rgba[1] * 255)}, ${Math.round(rgba[2] * 255)})`;
      ctx.translate(x, y);
      ctx.beginPath();
      ctx.moveTo(0, -r);
      ctx.lineTo(inner, -inner);
      ctx.lineTo(r, 0);
      ctx.lineTo(inner, inner);
      ctx.lineTo(0, r);
      ctx.lineTo(-inner, inner);
      ctx.lineTo(-r, 0);
      ctx.lineTo(-inner, -inner);
      ctx.closePath();
      ctx.fill();
      ctx.restore();
    }

    renderFrame(nowMs = null) {
      if (this.destroyed || isMinimalBrandAssetsMode()) return false;
      const ctx = this.ctx;
      const spec = resourceState.spec;
      const krImg = resourceState.images.knight_rig;
      if (!ctx || !spec || !isValidAtlasImage(krImg, MIN_ATLAS_DIMENSION) || !spec.sprites) return false;

      const ts = (typeof nowMs === 'number' && Number.isFinite(nowMs)) ? nowMs : this._nowMs();
      const dpr = Math.max(2, Math.min(Number(window.devicePixelRatio || 1), 3));
      const cssW = Math.max(48, Math.round(this.canvas.clientWidth || this.baseWidth));
      const cssH = Math.max(36, Math.round(this.canvas.clientHeight || this.baseHeight));
      const pixelW = Math.round(cssW * dpr);
      const pixelH = Math.round(cssH * dpr);
      if (this.canvas.width !== pixelW || this.canvas.height !== pixelH) {
        this.canvas.width = pixelW;
        this.canvas.height = pixelH;
      }

      const sp = spec.sprites;
      const pt = spec.peekingTorso && sp.peeking_torso ? spec.peekingTorso : null;
      const yaw = this.headYawSpring.pos;
      const pitch = this.headPitchSpring.pos;
      const breathFreq = this.napSleepMix > 0.5 ? 1.65 : 2.15;
      const breathAmp = this.napSleepMix > 0.5 ? 1.35 : 0.85;
      const chestB = Math.sin(this.simTimeSec * breathFreq) * breathAmp;

      // Depth-layered parallax offsets in canonical 1024 head space (front bangs > face/eyes > back ribbons)
      const eyePx = yaw * 3.8;
      const eyePy = pitch * 2.2;
      const bangsPx = yaw * 5.6;
      const bangsPy = pitch * 3.0;
      const ribbonPx = -yaw * 5.8;
      const ribbonPy = -pitch * 2.8;

      ctx.save();
      ctx.setTransform(1, 0, 0, 1, 0, 0);
      ctx.clearRect(0, 0, pixelW, pixelH);

      let enterHead;
      let headRotDeg;
      let headRot;
      let headTx;
      let headTy;

      if (pt) {
        // Locked-torso 512x384 space: full arms/sleeves/gloves stay 0.00px pixel-locked at rim_y=311
        // while ONLY the 5-layer head above neckPivot rotates/breathes/tracks (+/-3.5deg max)!
        ctx.scale(pixelW / 512, pixelH / 384);

        const ha = pt.headAlign || {};
        const neckX = Number(pt.neckPivot512?.[0] ?? pt.neckPivot?.[0] ?? 256);
        const neckY = Number(pt.neckPivot512?.[1] ?? pt.neckPivot?.[1] ?? 215.5);
        const headScale = Number(ha.scale || 0.564);
        const cNeckX = Number(ha.canonNeckPivot?.[0] ?? 516);
        const cNeckY = Number(ha.canonNeckPivot?.[1] ?? 452);
        const maxTilt = Number(ha.maxHeadTiltDeg || 3.5);

        headRotDeg = clamp(yaw * 2.2 + this.tiltSpring.pos * 0.72, -maxTilt, maxTilt);
        headRot = (headRotDeg * Math.PI) / 180;
        headTx = clamp(yaw * 1.4, -1.8, 1.8);
        headTy = clamp(pitch * 1.5 - chestB * 1.2 + clamp(this.nodSpring.pos, -10, 10) * 0.22, -1.8, 4.6);
        this._lastHeadRotDeg = headRotDeg;

        enterHead = (px = 0, py = 0) => {
          ctx.save();
          ctx.translate(neckX + headTx, neckY + headTy);
          ctx.rotate(headRot);
          ctx.scale(headScale, headScale);
          ctx.translate(-cNeckX + px, -cNeckY + py);
        };
      } else {
        // Legacy fallback when rig JSON lacks peekingTorso metadata
        headRotDeg = clamp(yaw * 3.8 + this.tiltSpring.pos, -6.2, 6.2);
        headRot = (headRotDeg * Math.PI) / 180;
        headTx = yaw * 6.5;
        headTy = pitch * 3.6 - chestB * 2.1 + clamp(this.nodSpring.pos, -12, 12);
        this._lastHeadRotDeg = headRotDeg;

        ctx.scale(pixelW / PEEK_CROP_W, pixelH / PEEK_CROP_H);
        ctx.translate(-PEEK_CROP_X, -PEEK_CROP_Y);

        enterHead = (px = 0, py = 0) => {
          ctx.save();
          ctx.translate(508 + headTx + px, 456 + headTy + py);
          ctx.rotate(headRot);
          ctx.translate(-508, -456);
        };
      }

      const drawSp = (item, dstOv = null, alpha = 1) => {
        if (!item || alpha <= 0.005) return;
        const s = item.src;
        const d = dstOv || item.dst;
        ctx.save();
        ctx.globalAlpha = clamp(alpha, 0, 1);
        ctx.drawImage(krImg, s.x, s.y, s.w, s.h, d.x, d.y, d.w, d.h);
        ctx.restore();
      };

      // z=10: Back twin navy-gold ribbons (reverse depth parallax + breeze spring, behind locked shoulders)
      if (sp.ribbon_tails) {
        enterHead(ribbonPx, ribbonPy);
        ctx.save();
        ctx.translate(676, 264);
        ctx.rotate(this.ribbonSpring.pos * 0.24 + Math.sin(this.simTimeSec * 2.1) * 0.045);
        ctx.translate(-676, -264);
        drawSp(sp.ribbon_tails);
        ctx.restore();
        ctx.restore();
      }

      // z=15: Locked full-arms peeking torso (0.00px horizontal/vertical/rotation drift!)
      if (pt) {
        const ptSrc = pt.src || sp.peeking_torso.src;
        const ptDst = pt.dst512 || sp.peeking_torso.dst;
        ctx.save();
        ctx.drawImage(
          krImg,
          ptSrc.x, ptSrc.y, ptSrc.w, ptSrc.h,
          ptDst.x, ptDst.y, ptDst.w, ptDst.h,
        );
        ctx.restore();
      }

      // z=20: Head base (L1 Clean Face + full silver hair tips, strictly clipped above standing collar in pt mode)
      if (sp.body_base) {
        const bDst = sp.body_base.dst;
        const bSrc = sp.body_base.src;
        if (pt) {
          const clipPoly = Array.isArray(pt.headAlign?.headClipPolyCanon) && pt.headAlign.headClipPolyCanon.length >= 3
            ? pt.headAlign.headClipPolyCanon
            : null;
          enterHead(yaw * 1.6, pitch * 0.8);
          if (clipPoly && typeof ctx.clip === 'function') {
            ctx.beginPath();
            ctx.moveTo(clipPoly[0][0], clipPoly[0][1]);
            for (let i = 1; i < clipPoly.length; i++) {
              ctx.lineTo(clipPoly[i][0], clipPoly[i][1]);
            }
            ctx.closePath();
            ctx.clip();
          }
          const clipMaxY = 540;
          const drawH = Math.min(bDst.h, Math.max(1, clipMaxY - bDst.y));
          ctx.drawImage(krImg, bSrc.x, bSrc.y, bSrc.w, drawH, bDst.x, bDst.y, bDst.w, drawH);
          ctx.restore();
        } else {
          const headEndY = 452;
          const neckEndY = 516;
          const cropMaxY = Math.min(bDst.y + bDst.h, PEEK_CROP_Y + PEEK_CROP_H + 8);
          const headH = headEndY - bDst.y;
          const neckH = neckEndY - headEndY;
          const lowerH = Math.max(0, cropMaxY - neckEndY);

          if (lowerH > 1) {
            const sy = bSrc.y + (neckEndY - bDst.y);
            ctx.save();
            ctx.translate(508 + yaw * 1.4, neckEndY - chestB * 1.6);
            ctx.scale(1 + chestB * 0.008, 1);
            ctx.drawImage(krImg, bSrc.x, sy, bSrc.w, lowerH, bDst.x - 508, 0, bDst.w, lowerH);
            ctx.restore();
          }

          const neckSlices = 6;
          for (let i = neckSlices - 1; i >= 0; i--) {
            const t0 = i / neckSlices;
            const t1 = (i + 1) / neckSlices;
            const wH = 1.0 - smoothstep(0, 1, (t0 + t1) * 0.5);
            const wB = 1.0 - wH;
            const sy = bSrc.y + headH + t0 * neckH;
            const sh = (t1 - t0) * neckH + 1.5;
            const dy = headEndY + t0 * neckH;
            const dh = (t1 - t0) * neckH + 1.5;
            const tx = (headTx + yaw * 1.8) * wH + yaw * 1.4 * wB;
            const ty = (headTy + pitch * 0.9) * wH + (-chestB * 1.6) * wB;
            ctx.save();
            ctx.translate(508 + tx, 456 + ty);
            ctx.rotate(headRot * wH);
            ctx.translate(-508, -456);
            ctx.drawImage(krImg, bSrc.x, sy, bSrc.w, sh, bDst.x, dy, bDst.w, dh);
            ctx.restore();
          }

          enterHead(yaw * 1.8, pitch * 0.9);
          ctx.drawImage(krImg, bSrc.x, bSrc.y, bSrc.w, headH + 1.5, bDst.x, bDst.y, bDst.w, headH + 1.5);
          ctx.restore();
        }
      }

      // z=28: Dynamic cheek blush on porcelain skin
      if (this.blushAlpha > 0.01 && sp.blush_overlay) {
        enterHead(eyePx * 0.85, eyePy * 0.85);
        drawSp(sp.blush_overlay, null, this.blushAlpha);
        ctx.restore();
      }

      // z=30-31: L2 sclera source-atop mask + L3 iris + lagged sparkle + curved blink + L4 lashes
      const effectiveBlink = Math.max(this.blinkVal, this.napSleepMix);
      const smileMix = clamp(this.smileEyeMix, 0, 1);
      const closedMix = clamp(smoothstep(0.84, 0.98, effectiveBlink), 0, 1);
      const openMix = clamp(1 - Math.max(smileMix, closedMix), 0, 1);

      enterHead(eyePx, eyePy);
      if (openMix > 0.01 && spec.facialStack?.eyes) {
        for (const side of ['left', 'right']) {
          const geo = spec.facialStack.eyes[side];
          const ew = sp[`eye_white_${side}`];
          const ir = sp[`iris_${side}`];
          const el = sp[`eyelid_${side}`];
          const sk = sp.eye_sparkle;
          if (!geo || !ew || !ir) continue;

          // Subtle 1.08x gaze amplification keeps iris tracking crisp & readable at 112x84 while clipped inside L2!
          const gx = this.gazeX * geo.maxGazeOffset[0] * 1.08;
          const gy = this.gazeY * geo.maxGazeOffset[1] * 1.12;
          const ectx = this._ensureScratch('_eyeScratch', '_eyeCtx', ew.dst.w, ew.dst.h);
          if (ectx) {
            ectx.save();
            ectx.setTransform(1, 0, 0, 1, 0, 0);
            ectx.clearRect(0, 0, ew.dst.w, ew.dst.h);
            // L2 Sclera
            ectx.globalCompositeOperation = 'source-over';
            ectx.drawImage(krImg, ew.src.x, ew.src.y, ew.src.w, ew.src.h, 0, 0, ew.dst.w, ew.dst.h);
            // L3 Iris strictly clipped by L2 sclera
            ectx.globalCompositeOperation = 'source-atop';
            const irRelX = (ir.dst.x + gx) - ew.dst.x;
            const irRelY = (ir.dst.y + gy) - ew.dst.y;
            const sc = this.irisScale;
            const iw = ir.dst.w * sc;
            const ih = ir.dst.h * sc;
            ectx.drawImage(
              krImg, ir.src.x, ir.src.y, ir.src.w, ir.src.h,
              irRelX + (ir.dst.w - iw) * 0.5,
              irRelY + (ir.dst.h - ih) * 0.5,
              iw,
              ih,
            );
            // Lagged-phase starlight specular highlight inside iris
            if (this.sparkleAlpha > 0.01 && sk) {
              ectx.globalAlpha = clamp(this.sparkleAlpha, 0, 1);
              const lagDx = (this.sparkleXSpring.pos - this.gazeX) * geo.maxGazeOffset[0] * 0.36;
              const lagDy = (this.sparkleYSpring.pos - this.gazeY) * geo.maxGazeOffset[1] * 0.36;
              const spX = irRelX + (ir.dst.w - sk.src.w) * 0.5 + lagDx;
              const spY = irRelY + (ir.dst.h - sk.src.h) * 0.5 + lagDy;
              ectx.drawImage(krImg, sk.src.x, sk.src.y, sk.src.w, sk.src.h, spX, spY, sk.src.w, sk.src.h);
              ectx.globalAlpha = 1;
            }
            // Curved upper-lid blink clip synchronized with lash descent (0 seam, 0 double-iris ghosting!)
            if (effectiveBlink > 0.03) {
              const cutY = lerp(geo.eyelidTopY, geo.eyelidClosedY, effectiveBlink) + 0.4 - ew.dst.y;
              const arch = 3.2 * (1.0 - 0.58 * effectiveBlink);
              ectx.globalCompositeOperation = 'destination-out';
              ectx.beginPath();
              ectx.moveTo(-2, -2);
              ectx.lineTo(ew.dst.w + 2, -2);
              ectx.lineTo(ew.dst.w + 2, cutY + arch + 0.8);
              ectx.quadraticCurveTo(ew.dst.w * 0.5, cutY - arch + 0.8, -2, cutY + arch + 0.8);
              ectx.closePath();
              ectx.fillStyle = '#000000';
              ectx.fill();
            }
            ectx.restore();
            ctx.save();
            ctx.globalAlpha = openMix;
            ctx.drawImage(this._eyeScratch, ew.dst.x, ew.dst.y, ew.dst.w, ew.dst.h);
            ctx.restore();
          }

          // L4 Upper Eyelash with crease trim during mid-blink (0 double-lid!)
          if (el) {
            if (effectiveBlink <= 0.03) {
              drawSp(el, null, openMix);
            } else {
              const lctx = this._ensureScratch('_lidScratch', '_lidCtx', el.src.w, el.src.h);
              const scaleY = Math.max(0.48, 1.0 - 0.48 * effectiveBlink);
              const newH = Math.max(10, el.dst.h * scaleY);
              const shiftY = (geo.eyelidClosedY - geo.eyelidTopY) * effectiveBlink * 0.90;
              if (lctx) {
                lctx.save();
                lctx.setTransform(1, 0, 0, 1, 0, 0);
                lctx.clearRect(0, 0, el.src.w, el.src.h);
                lctx.globalCompositeOperation = 'source-over';
                lctx.drawImage(krImg, el.src.x, el.src.y, el.src.w, el.src.h, 0, 0, el.src.w, el.src.h);
                lctx.globalCompositeOperation = 'destination-out';
                const g = lctx.createLinearGradient(0, 0, 0, 13);
                g.addColorStop(0, 'rgba(0,0,0,1)');
                g.addColorStop(0.62, 'rgba(0,0,0,1)');
                g.addColorStop(1, 'rgba(0,0,0,0)');
                lctx.fillStyle = g;
                lctx.fillRect(0, 0, el.src.w, 14);
                lctx.restore();
                ctx.save();
                ctx.globalAlpha = openMix;
                ctx.drawImage(this._lidScratch, 0, 0, el.src.w, el.src.h, el.dst.x, el.dst.y + shiftY, el.dst.w, newH);
                ctx.restore();
              } else {
                drawSp(el, {x: el.dst.x, y: el.dst.y + shiftY, w: el.dst.w, h: newH}, openMix);
              }
            }
          }
        }
      }

      if (closedMix > 0.01 && smileMix < 0.99) {
        const eff = closedMix * (1 - smileMix);
        drawSp(sp.eye_closed_left, null, eff);
        drawSp(sp.eye_closed_right, null, eff);
      }
      if (smileMix > 0.01) {
        drawSp(sp.eye_closed_smile_left, null, smileMix);
        drawSp(sp.eye_closed_smile_right, null, smileMix);
      }
      ctx.restore();

      // z=34: L4 Mouth (6-slot 45ms crossfade)
      enterHead(eyePx * 0.92, eyePy * 0.92);
      if (this.mouthCrossfade < 0.99 && this.prevMouthIndex !== this.mouthIndex) {
        drawSp(sp[`mouth_${this.prevMouthIndex}`], null, 1 - this.mouthCrossfade);
      }
      drawSp(sp[`mouth_${this.mouthIndex}`], null, this.mouthCrossfade);
      ctx.restore();

      // z=40: L5 front_bangs_overlay ALWAYS above eyes & lids + foreground parallax
      enterHead(bangsPx, bangsPy);
      drawSp(sp.front_bangs_overlay);
      // z=42: Expression eyebrows
      const browSp = sp[this.browKey] || sp.brow_normal;
      if (browSp) {
        drawSp(browSp, {x: browSp.dst.x, y: browSp.dst.y + this.browDy, w: browSp.dst.w, h: browSp.dst.h});
      }
      ctx.restore();

      // z=45: Independent 2nd-order damped spring ahoge
      if (sp.ahoge) {
        enterHead(yaw * 2.2, pitch * 1.1);
        ctx.save();
        ctx.translate(506, 134);
        const alertJit = (this.moodState === 'warning' || this.moodState === 'error')
          ? Math.sin(this.simTimeSec * 16.0) * 0.065
          : 0;
        const ahogeRad = pt
          ? clamp(this.ahogeSpring.pos * 0.26 + alertJit, -0.34, 0.11)
          : (this.ahogeSpring.pos * 0.28 + alertJit);
        ctx.rotate(ahogeRad);
        ctx.translate(-506, -134);
        drawSp(sp.ahoge);
        ctx.restore();
        ctx.restore();
      }

      // Restrained single gold-blue star glint near left arc of ahoge during sustained typing (clear of crown)
      const hasTypingSpark = ts < this.typingSparkUntil && this.typingSparkUntil > this.typingSparkStartedAt;
      if (hasTypingSpark || this.cheerSparks.length) {
        if (pt) enterHead(0, 0);
        if (hasTypingSpark) {
          const u = clamp((ts - this.typingSparkStartedAt) / (this.typingSparkUntil - this.typingSparkStartedAt), 0, 1);
          const env = Math.sin(u * Math.PI);
          const sx = 428 + yaw * 4;
          const sy = 108 - u * 10;
          this._drawFourPointStar(ctx, sx, sy, 12 + env * 7, [0.97, 0.86, 0.56, env * 0.92]);
          this._drawFourPointStar(ctx, sx, sy, 6 + env * 3.5, [0.64, 0.86, 1.0, env * 0.88]);
        }
        for (const s of this.cheerSparks) {
          if (ts < s.startedAt || ts > (s.startedAt + s.dur)) continue;
          const u = clamp((ts - s.startedAt) / s.dur, 0, 1);
          const env = Math.sin(u * Math.PI);
          const col = s.gold ? [0.98, 0.87, 0.58, env * 0.92] : [0.56, 0.84, 1.0, env * 0.88];
          this._drawFourPointStar(ctx, s.x, s.y - u * 16, s.r * (0.65 + env * 0.55), col);
        }
        if (pt) ctx.restore();
      }

      // Legacy crop mode only: fade lower standing torso (pt mode uses pixel-locked peeking_torso rim cut!)
      if (!pt) {
        const maskCanvas = this._ensureTorsoMask();
        if (maskCanvas) {
          ctx.save();
          ctx.globalCompositeOperation = 'destination-in';
          ctx.drawImage(maskCanvas, PEEK_CROP_X, PEEK_CROP_Y, PEEK_CROP_W, PEEK_CROP_H);
          ctx.restore();
        } else {
          ctx.save();
          ctx.globalCompositeOperation = 'destination-out';
          const botGrad = ctx.createLinearGradient(0, 531, 0, 574);
          botGrad.addColorStop(0, 'rgba(0,0,0,0)');
          botGrad.addColorStop(1, 'rgba(0,0,0,1)');
          ctx.fillStyle = botGrad;
          ctx.fillRect(PEEK_CROP_X - 4, 531, PEEK_CROP_W + 8, PEEK_CROP_Y + PEEK_CROP_H - 531 + 8);
          ctx.restore();
        }
      }

      ctx.restore();
      return true;
    }

    _ensureTorsoMask() {
      if (this._torsoMaskCanvas) return this._torsoMaskCanvas;
      if (typeof document === 'undefined' || typeof document.createElement !== 'function') return null;
      const mc = document.createElement('canvas');
      const mw = 128;
      const mh = 96;
      mc.width = mw;
      mc.height = mh;
      const mctx = mc.getContext ? mc.getContext('2d') : null;
      if (!mctx || typeof mctx.createImageData !== 'function' || typeof mctx.putImageData !== 'function') {
        return null;
      }
      const imgData = mctx.createImageData(mw, mh);
      const data = imgData.data;
      // 1:1 analytical match to build_knight_mascots torso_mask in 512x384 space
      for (let py = 0; py < mh; py++) {
        const y512 = (py + 0.5) * (384 / mh);
        const botFade = clamp((362 - y512) / 30, 0, 1);
        const lowerY = clamp((y512 - 302) / 26, 0, 1);
        for (let px = 0; px < mw; px++) {
          const x512 = (px + 0.5) * (512 / mw);
          const sideKeep = clamp((x512 - 122) / 38, 0, 1) * clamp((390 - x512) / 38, 0, 1);
          const alpha = clamp(botFade * (1 - lowerY * (1 - sideKeep)), 0, 1);
          const idx = (py * mw + px) * 4;
          data[idx] = 255;
          data[idx + 1] = 255;
          data[idx + 2] = 255;
          data[idx + 3] = Math.round(alpha * 255);
        }
      }
      mctx.putImageData(imgData, 0, 0);
      this._torsoMaskCanvas = mc;
      return mc;
    }

    renderStaticFrame(nowMs = null) {
      if (!this.isReady()) return false;
      const ts = (typeof nowMs === 'number' && Number.isFinite(nowMs)) ? nowMs : this._nowMs();
      this._stepState(ts, 0);
      return this.renderFrame(ts);
    }

    stepAndRender(nowMs, dtSec = 0.016) {
      if (!this.isReady()) return false;
      this._stepState(nowMs, dtSec);
      return this.renderFrame(nowMs);
    }

    _tick(ts) {
      this.rafId = 0;
      if (!this._canAnimate()) {
        this.measuredFps = 0;
        return;
      }
      const dt = this.lastFrameTs ? clamp((ts - this.lastFrameTs) / 1000, 0.001, 0.05) : 0.016;
      if (this.lastFrameTs && ts > this.lastFrameTs) {
        this.fpsSamples.push(1000 / Math.max(4, ts - this.lastFrameTs));
        if (this.fpsSamples.length > 20) this.fpsSamples.shift();
        this.measuredFps = Math.round(this.fpsSamples.reduce((a, b) => a + b, 0) / this.fpsSamples.length);
      }
      this.lastFrameTs = ts;
      this.stepAndRender(ts, dt);
      this.rafId = window.requestAnimationFrame(this._boundTick);
    }

    getDiagnostics() {
      const pt = resourceState.spec?.peekingTorso && resourceState.spec?.sprites?.peeking_torso
        ? resourceState.spec.peekingTorso
        : null;
      return {
        active: this.active,
        ready: this.isReady(),
        running: Boolean(this.rafId),
        fps: this.measuredFps,
        rendererMode: 'canvas2d',
        activeWebGL2Contexts: 0,
        hasPeekingTorso: Boolean(pt),
        torsoLocked: Boolean(pt),
        neckPivot: pt ? (pt.neckPivot512 || pt.neckPivot || null) : null,
        gazeX: Number(this.gazeX.toFixed(3)),
        gazeY: Number(this.gazeY.toFixed(3)),
        targetGazeX: Number(this.targetGazeX.toFixed(3)),
        targetGazeY: Number(this.targetGazeY.toFixed(3)),
        ahogeAngle: Number(this.ahogeSpring.pos.toFixed(3)),
        headTiltDeg: Number(this.tiltSpring.pos.toFixed(2)),
        headRotDeg: Number((this._lastHeadRotDeg || 0).toFixed(2)),
        blink: Number(Math.max(this.blinkVal, this.napSleepMix).toFixed(3)),
        mouthIndex: this.mouthIndex,
        blushAlpha: Number(this.blushAlpha.toFixed(3)),
        smileEyeMix: Number(this.smileEyeMix.toFixed(3)),
        napSleepMix: Number(this.napSleepMix.toFixed(3)),
        typingCaretActive: this.typingCaretActive,
        typingSparkActive: this._nowMs() < this.typingSparkUntil,
      };
    }

    destroy() {
      if (this.destroyed) return;
      this.destroyed = true;
      activePeekingFaces.delete(this);
      this.stopLoop();
      resourceState.faceListeners.delete(this._boundResourceReady);
      document.removeEventListener('visibilitychange', this._boundVisibility);
      if (typeof reducedMotionQuery.removeEventListener === 'function') {
        reducedMotionQuery.removeEventListener('change', this._boundReducedMotion);
      }
      this._eyeScratch = null;
      this._eyeCtx = null;
      this._lidScratch = null;
      this._lidCtx = null;
      this._torsoMaskCanvas = null;
      this.ctx = null;
    }
  }

  window.AvalonStarlightRig = {
    EXPRESSIONS,
    POSES,
    EXPRESSION_PRESETS,
    MAX_RIG_WEBGL2_CONTEXTS,
    MAX_PAGE_WEBGL2_CONTEXTS,
    create(canvas, opts = {}) {
      return new StarlightRigController(canvas, opts);
    },
    createPeekingFace(canvas, opts = {}) {
      return new PeekingFace2D(canvas, opts);
    },
    loadResources: loadRigResources,
    loadPeekingResources,
    isMinimalMode: () => isMinimalBrandAssetsMode(),
    isResourcesReady: () => Boolean(resourceState.ready && !isMinimalBrandAssetsMode()),
    isPeekingReady: () => Boolean(resourceState.faceReady && !isMinimalBrandAssetsMode()),
    getRigSpec: () => (isMinimalBrandAssetsMode() ? null : resourceState.spec),
    getActiveWebGL2ContextCount: () => glSlotManager.getTotalActiveCount(),
    getRigWebGL2ContextCount: () => glSlotManager.getRigCount(),
  };

  if (typeof window.addEventListener === 'function') {
    window.addEventListener('avalon:assets-refreshed', () => {
      loadRigResources(true);
    });
  }
})();
