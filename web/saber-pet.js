'use strict';

/* Avalon v2.3 Transparent Saber Companion & Desktop Pet (web/saber-pet.js)
 * Magpie-inspired floating transparent cutout companion:
 *   - Pure transparent-cutout Saber rendered on a DPR-clamped Canvas 2D
 *     (164x164 in-window, 196x196 in standalone ?pet=1) with zero heavy box/frame.
 *   - Dual-harmonic breathing, gentle idle float, smooth pointer gaze lean,
 *     cute pat bounce, autonomous life-stream micro-sway, offline dimming,
 *     celebration hops on completed receipts, and gentle nudges on pending approvals.
 *   - Auto-fading speech bubble above Saber's head (silent by default; appears only
 *     on real SSE events, state transitions, or direct user click/pat; fades after 4.5s).
 *   - Starlight request lamps beneath her feet (1 lit lamp per active task/roundtable;
 *     hidden when 0 active — never faking activity).
 *   - Toggleable ultra-compact quota micro-pills (off by default in-window, on in ?pet=1).
 *   - 3-button hover mini-bar (cycle form, mute/wake, more popover menu).
 *   - Standalone ?pet=1 native OS drag (petStartDrag) & dynamic X11 hit-rect reporting
 *     (setPetHitRect) via ResizeObserver + rAF.
 *
 * Strict CSP compliant: Canvas 2D + DOM/SVG APIs + WAAPI (fill:'none') only.
 * Zero inline CSS attributes, zero raw HTML injection, zero external URLs, zero UI emojis.
 */
(() => {
  const SVG_NS = 'http://www.w3.org/2000/svg';
  const STORAGE_KEYS = Object.freeze({
    form: 'avalon.pet.form',
    corner: 'avalon.pet.corner',
    muted: 'avalon.pet.muted',
    visible: 'avalon.pet.visible',
    quotasWindow: 'avalon.pet.quotas.window',
    quotasStandalone: 'avalon.pet.quotas.standalone',
  });

  const FORMS = Object.freeze([
    {
      id: 'knight',
      name: '圣光骑士',
      cutout: '/brand/saber-knight-cutout.webp',
      accentDark: '#e4c47d',
      accentLight: '#9a7744',
      patLines: [
        '星环稳定运行中，随时可以开始下一步。',
        '所有通道都在视野之内，放心交给我守护。',
        '轻拍收到，今天也一起稳步推进吧。',
      ],
    },
    {
      id: 'scholar',
      name: '智慧学者',
      cutout: '/brand/saber-scholar-cutout.webp',
      accentDark: '#ebb872',
      accentLight: '#9e6d2f',
      patLines: [
        '配额窗口与上下文结构都保持清晰可控。',
        '需要复盘上下文或查探针时，点我就好。',
        '资料已归位，安静思考的节奏刚刚好。',
      ],
    },
    {
      id: 'traveler',
      name: '星海旅人',
      cutout: '/brand/saber-traveler-cutout.webp',
      accentDark: '#82b2ff',
      accentLight: '#3b5bdb',
      patLines: [
        '跨端中继畅通，本地与远端伙伴都在同一条星轨上。',
        '无论切换哪台设备，交接脉络都不会断线。',
        '下一站想去哪个项目？我随行待命。',
      ],
    },
    {
      id: 'explorer',
      name: '未来探索者',
      cutout: '/brand/saber-explorer-cutout.webp',
      accentDark: '#63d6e8',
      accentLight: '#288296',
      patLines: [
        '多方圆桌与只读核验已就绪，随时发起对照论证。',
        '新思路值得小步实证，我来帮你盯紧回执。',
        '探索信号良好，没有漏掉任何关键异常。',
      ],
    },
    {
      id: 'poet',
      name: '梦境诗人',
      cutout: '/brand/saber-poet-cutout.webp',
      accentDark: '#c7a8fa',
      accentLight: '#7050b8',
      patLines: [
        '放慢半拍也没关系，重要动态我会轻声提醒。',
        '这里是安静的阿瓦隆角落，专心写作与构思吧。',
        '星屑轻轻落下，此刻没有需要打扰你的告警。',
      ],
    },
  ]);

  const FORM_MAP = Object.freeze(Object.fromEntries(FORMS.map(f => [f.id, f])));
  const FALLBACK_AVATAR = '/brand/saber-knight-avatar.webp';
  const FALLBACK_MARKS = Object.freeze(['/brand/avalon-star.svg', '/mark.svg']);

  function resolvePetForm(id) {
    const key = String(id || '').trim() || 'knight';
    if (FORM_MAP[key]) return FORM_MAP[key];
    const resolved = window.AvalonAvatarPipeline?.resolveFormDef?.(key);
    const presetKey = resolved?.visualPreset && FORM_MAP[resolved.visualPreset] ? resolved.visualPreset : 'knight';
    const base = FORM_MAP[presetKey] || FORMS[0];
    return {
      ...base,
      id: key,
      name: resolved?.name || key,
    };
  }

  const reducedMotion = typeof window.matchMedia === 'function'
    ? window.matchMedia('(prefers-reduced-motion: reduce)')
    : {matches: false};

  const imageCache = new Map();

  function clamp(v, lo, hi) {
    return Math.max(lo, Math.min(hi, v));
  }

  function storageGet(key) {
    try {
      return window.localStorage.getItem(key);
    } catch {
      return null;
    }
  }

  function storageSet(key, val) {
    try {
      window.localStorage.setItem(key, String(val));
    } catch {
      /* ignore private mode / quota errors */
    }
  }

  function detectStandalone() {
    if (document.documentElement.dataset.petStandalone === '1') return true;
    try {
      return new URL(window.location.href).searchParams.get('pet') === '1';
    } catch {
      return false;
    }
  }

  if (detectStandalone()) {
    document.documentElement.dataset.petStandalone = '1';
  }

  function isLightTheme() {
    return document.documentElement.dataset.colorScheme === 'light';
  }

  function el(tag, text = '', cls = '') {
    const node = document.createElement(tag);
    if (text !== undefined && text !== null && text !== '') node.textContent = text;
    if (cls) node.className = cls;
    return node;
  }

  function svgEl(tag, attrs = {}) {
    const node = document.createElementNS(SVG_NS, tag);
    for (const [k, v] of Object.entries(attrs)) {
      node.setAttribute(k, String(v));
    }
    return node;
  }

  function createIconSvg(kind) {
    const svg = svgEl('svg', {
      viewBox: '0 0 16 16',
      class: 'saber-pet-btn-icon',
      'aria-hidden': 'true',
      focusable: 'false',
    });
    if (kind === 'swap') {
      svg.append(
        svgEl('path', {d: 'M3 5.5 H12.5 M10.2 3.2 L12.5 5.5 L10.2 7.8'}),
        svgEl('path', {d: 'M13 10.5 H3.5 M5.8 8.2 L3.5 10.5 L5.8 12.8'}),
      );
    } else if (kind === 'pause') {
      svg.append(
        svgEl('path', {d: 'M5.5 3.6 V12.4'}),
        svgEl('path', {d: 'M10.5 3.6 V12.4'}),
      );
    } else if (kind === 'play') {
      svg.append(
        svgEl('path', {d: 'M5.4 3.6 L12.2 8 L5.4 12.4 Z'}),
      );
    } else {
      svg.append(
        svgEl('circle', {cx: 3.6, cy: 8, r: 1.15, class: 'is-fill'}),
        svgEl('circle', {cx: 8, cy: 8, r: 1.15, class: 'is-fill'}),
        svgEl('circle', {cx: 12.4, cy: 8, r: 1.15, class: 'is-fill'}),
      );
    }
    return svg;
  }

  function resolvePetAssetUrl(rawUrl) {
    if (!rawUrl || typeof rawUrl !== 'string') return '';
    if (typeof window.AvalonAssetUrl === 'function') return window.AvalonAssetUrl(rawUrl);
    if (typeof window.AvalonAssetManifest?.versionedUrl === 'function') {
      return window.AvalonAssetManifest.versionedUrl(rawUrl);
    }
    return rawUrl;
  }

  function invokeTauriPet(cmd, args) {
    const fn = window.__TAURI__?.core?.invoke;
    if (typeof fn !== 'function') return Promise.resolve(null);
    try {
      const p = args !== undefined ? fn(cmd, args) : fn(cmd);
      return p && typeof p.then === 'function' ? p.catch(() => null) : Promise.resolve(p);
    } catch {
      return Promise.resolve(null);
    }
  }

  function loadFormCutout(formId) {
    const form = resolvePetForm(formId);
    const presetKey = FORM_MAP[form.id]
      ? form.id
      : (window.AvalonAvatarPipeline?.resolveFormDef?.(form.id)?.visualPreset || 'knight');
    const expectedSrc = resolvePetAssetUrl(form.cutout || '');
    const cacheKey = `${expectedSrc || form.cutout || form.id}|${presetKey}`;
    if (imageCache.has(cacheKey)) return imageCache.get(cacheKey);

    const rawCandidates = [{url: form.cutout, kind: 'cutout'}];
    if (presetKey !== 'knight') {
      rawCandidates.push({url: FORM_MAP.knight.cutout, kind: 'cutout'});
    }
    rawCandidates.push({url: FALLBACK_AVATAR, kind: 'avatar'});

    const promise = (async () => {
      const manifest = window.AvalonAssetManifest;
      if (manifest?.ready) await manifest.ready();
      const candidates = rawCandidates.filter(c => c.url && !manifest?.isBlocked?.(c.url));
      if (!candidates.length) {
        return {img: null, src: form.cutout, kind: 'vector-emblem', formKey: presetKey};
      }
      return new Promise(resolve => {
        let idx = 0;
        const img = new Image();
        img.decoding = 'async';
        const tryNext = () => {
          if (idx >= candidates.length) {
            resolve({img: null, src: form.cutout, kind: 'vector-emblem', formKey: presetKey});
            return;
          }
          const cand = candidates[idx++];
          const versionedUrl = resolvePetAssetUrl(cand.url);
          img.onload = () => resolve({img, src: versionedUrl, kind: cand.kind, formKey: presetKey});
          img.onerror = tryNext;
          img.src = versionedUrl;
        };
        tryNext();
      });
    })();

    imageCache.set(cacheKey, promise);
    return promise;
  }

  function drawFourPointStar(ctx, x, y, r, color, alpha) {
    if (alpha <= 0.01 || r <= 0.35) return;
    ctx.save();
    ctx.globalAlpha = clamp(alpha, 0, 1);
    ctx.fillStyle = color;
    ctx.translate(x, y);
    ctx.beginPath();
    const inner = r * 0.28;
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

  const PET_GENERIC_SUMMARIES = new Set(['', '已检出', '本地已检出', '就绪', '未检出', '未知', '待配', '未设上限']);
  const PET_SHORT_NAMES = Object.freeze({
    antigravity: 'AGY',
    codex: 'Codex',
    claude: 'Claude',
    hermes: 'Hermes',
    opencode: 'OpenCode',
    openclaw: 'OpenClaw',
    gemini_cli: 'Gemini',
    moonshot_kimi: 'Kimi',
    zhipu_glm: 'GLM',
    deepseek: 'DeepSeek',
    openrouter: 'OpenRouter',
  });

  function shortenSubName(name, id) {
    const idKey = String(id || '').trim().toLowerCase();
    if (PET_SHORT_NAMES[idKey]) return PET_SHORT_NAMES[idKey];
    const raw = String(name || id || '').trim();
    if (!raw) return '订阅';
    const cleaned = raw
      .replace(/\s*\([^)]*\)\s*/g, ' ')
      .replace(/\s+(CLI|Desktop|Web|Code|Pro|Max|Plus|Agent|API)\b/gi, '')
      .trim();
    const chosen = cleaned || raw;
    return chosen.length > 10 ? `${chosen.slice(0, 9)}…` : chosen;
  }

  function formatPetTokens(val) {
    const n = Number(val || 0);
    if (!Number.isFinite(n) || n <= 0) return '0';
    if (n >= 1_000_000_000) return `${(n / 1_000_000_000).toFixed(1)}B`;
    if (n >= 100_000_000) return `${Math.round(n / 1_000_000)}M`;
    if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(1)}M`;
    if (n >= 100_000) return `${Math.round(n / 1_000)}K`;
    if (n >= 1_000) return `${(n / 1_000).toFixed(1)}K`;
    return String(Math.round(n));
  }

  function hasPetRealUsage(sub) {
    if (!sub || typeof sub !== 'object') return false;
    if (sub.has_real_usage === true) return true;
    if (Number(sub.used_5h_tokens || 0) > 0) return true;
    if (Number(sub.used_7d_tokens || 0) > 0) return true;
    if (Number(sub.requests_7d || 0) > 0) return true;
    const cost = sub.estimated_cost_7d_usd ?? sub.estimated_cost_usd;
    if (cost !== null && cost !== undefined && Number(cost) > 0) return true;
    const summary = String(sub.display_summary || '').trim();
    return Boolean(summary && !PET_GENERIC_SUMMARIES.has(summary));
  }

  function formatPetUsageMetric(sub) {
    const rawSummary = String(sub?.display_summary || '').trim();
    if (rawSummary && !PET_GENERIC_SUMMARIES.has(rawSummary)) {
      const lead = rawSummary.split('·')[0].trim().replace(/\s+/g, '');
      if (lead) return lead.length > 10 ? `${lead.slice(0, 9)}…` : lead;
    }
    const u5 = Number(sub?.used_5h_tokens || 0);
    const u7 = Number(sub?.used_7d_tokens || 0);
    const req7 = Number(sub?.requests_7d || 0);
    const cost = sub?.estimated_cost_7d_usd ?? sub?.estimated_cost_usd;
    if (u5 > 0) return formatPetTokens(u5);
    if (u7 > 0) return formatPetTokens(u7);
    if (req7 > 0) return `${formatPetTokens(req7)}次`;
    if (cost !== null && cost !== undefined && Number(cost) > 0) return `$${Number(cost).toFixed(2)}`;
    return '活跃';
  }

  function extractCompactQuotas(raw) {
    const subs = Array.isArray(raw?.subscriptions) ? raw.subscriptions : [];
    const items = [];
    for (const sub of subs) {
      const windows = Array.isArray(sub.windows) ? sub.windows : [];
      const limited = windows.filter(w => {
        if (!w || w.expired === true) return false;
        if (sub.rate_limit_expired === true && (w.unit === 'pct' || sub.telemetry_source === 'local_rate_limit')) {
          return false;
        }
        return w.limit !== null && w.limit !== undefined && Number(w.limit) > 0
          && w.remaining_pct !== null && w.remaining_pct !== undefined;
      });
      const shortName = shortenSubName(sub.name, sub.id);
      if (limited.length) {
        const top = limited.reduce((best, cur) => {
          const bUsed = 100 - Number(best.remaining_pct);
          const cUsed = 100 - Number(cur.remaining_pct);
          return cUsed > bUsed ? cur : best;
        }, limited[0]);
        const usedPct = clamp(Math.round(100 - Number(top.remaining_pct)), 0, 100);
        const critAt = Number(sub.critical_pct ?? 95);
        const warnAt = Number(sub.warning_pct ?? 80);
        const tone = usedPct >= critAt ? 'crit' : usedPct >= warnAt ? 'warn' : 'ok';
        const rank = tone === 'crit' ? 300 + usedPct : tone === 'warn' ? 200 + usedPct : 100 + usedPct;
        items.push({
          id: sub.id || sub.name || 'sub',
          label: `${shortName} ${usedPct}%`,
          title: `${sub.name || sub.id} · ${top.label || '窗口'} 已用 ${usedPct}%`,
          tone,
          rank,
        });
      } else if (hasPetRealUsage(sub)) {
        const metric = formatPetUsageMetric(sub);
        const u5 = Number(sub.used_5h_tokens || 0);
        const u7 = Number(sub.used_7d_tokens || 0);
        const req7 = Number(sub.requests_7d || 0);
        const cost = Number(sub.estimated_cost_7d_usd ?? sub.estimated_cost_usd ?? 0);
        const boost = Math.min(18, Math.log10(u5 * 4 + u7 + req7 * 1000 + cost * 10000 + 1) * 2.2);
        const tone = sub.status === 'critical' ? 'crit' : sub.status === 'warning' ? 'warn' : 'ok';
        const summaryTip = String(sub.display_summary || metric).trim();
        items.push({
          id: sub.id || sub.name || 'sub',
          label: `${shortName} ${metric}`,
          title: `${sub.name || sub.id} · 本机用量 ${summaryTip}`,
          tone,
          rank: 80 + boost,
        });
      } else if (sub.detected) {
        items.push({
          id: sub.id || sub.name || 'sub',
          label: `${shortName} 就绪`,
          title: `${sub.name || sub.id} · 本地探针已检出`,
          tone: 'ok',
          rank: 50,
        });
      }
    }
    items.sort((a, b) => b.rank - a.rank);
    return items.slice(0, 5);
  }

  /* ==========================================================================
   * Pet Runtime State
   * ========================================================================== */
  let mounted = false;
  let retired = false;
  let standalone = detectStandalone();
  let globalAbort = null;
  let featherCacheKey = '';
  let callbacks = {};
  let telemetry = {};
  let hasBaselineTelemetry = false;
  let prevCounts = {
    offline: false,
    decisionTasks: 0,
    pendingAcceptance: 0,
    openRoundtables: 0,
    allowanceCriticals: 0,
  };

  let formId = 'knight';
  let corner = 'br';
  let muted = false;
  let visible = true;
  let sanctuaryAutoHidden = false;
  let isIntersecting = true;
  let showQuotas = false;
  let menuOpen = false;
  let hovering = false;
  let mood = 'idle'; // 'idle' | 'active' | 'offline' | 'warn' | 'celebrate'
  let patCounter = 0;

  // DOM nodes
  let rootHost = null;
  let stageEl = null;
  let bubbleEl = null;
  let bubbleTextEl = null;
  let figureEl = null;
  let canvasEl = null;
  let ctx = null;
  let lampsEl = null;
  let quotasEl = null;
  let barEl = null;
  let muteBtnEl = null;
  let menuBtnEl = null;
  let menuEl = null;

  // Canvas animation state
  let cssW = 164;
  let cssH = 164;
  let dpr = 1;
  let cachedCanvasRect = null;
  let artEntry = null;
  let prevArtEntry = null;
  let crossfade = 1;
  let featherCanvas = null;
  let featherCtx = null;
  let starlightPetRig = null;
  let phase = Math.random() * Math.PI * 2;
  let offlineMix = 0;
  let gazeTarget = {x: 0, y: 0};
  let gazeCurrent = {x: 0, y: 0};
  let impulse = null;
  let particles = [];
  let nextIdleMicroTs = 0;
  let rafId = 0;
  let paceTimer = 0;
  let lastFrameTs = 0;

  // Timers & observers
  let bubbleHideTimer = null;
  let bubbleClearTimer = null;
  let celebrateMoodTimer = null;
  let hitRafId = 0;
  let resizeObserver = null;
  let intersectionObserver = null;
  let themeObserver = null;
  let lastHitRect = null;

  // Pointer drag vs pat tracking (standalone OS drag)
  let dragState = null;

  function loadInitialPrefs() {
    standalone = detectStandalone();
    if (standalone) {
      document.documentElement.dataset.petStandalone = '1';
    }
    const savedForm = String(storageGet(STORAGE_KEYS.form) || document.documentElement.dataset.sanctuaryForm || 'knight').trim();
    formId = /^[a-z][a-z0-9._-]{1,47}$/.test(savedForm) ? savedForm : 'knight';

    const savedCorner = storageGet(STORAGE_KEYS.corner);
    corner = savedCorner === 'bl' ? 'bl' : 'br';

    muted = storageGet(STORAGE_KEYS.muted) === '1';

    const savedVis = storageGet(STORAGE_KEYS.visible);
    visible = standalone ? true : savedVis !== '0';

    const qKey = standalone ? STORAGE_KEYS.quotasStandalone : STORAGE_KEYS.quotasWindow;
    const savedQ = storageGet(qKey);
    showQuotas = savedQ === null ? standalone : savedQ === '1';
  }

  function navigateTo(viewName) {
    closeMenu();
    if (standalone) {
      const bridge = window.__AVALON_NATIVE__;
      if (viewName && typeof bridge?.openView === 'function') {
        bridge.openView(viewName);
      } else if (typeof bridge?.focusMain === 'function') {
        bridge.focusMain();
      }
      return;
    }
    if (viewName && typeof callbacks.onNavigate === 'function') {
      callbacks.onNavigate(viewName);
    }
  }

  function isEffectivelyVisible() {
    if (standalone) return true;
    return Boolean(visible && !sanctuaryAutoHidden);
  }

  function syncRootAttributes() {
    if (!rootHost) return;
    const shown = isEffectivelyVisible();
    rootHost.dataset.petCorner = corner;
    rootHost.dataset.petForm = formId;
    rootHost.dataset.petMood = mood;
    rootHost.dataset.petMuted = muted ? '1' : '0';
    rootHost.dataset.petHover = hovering ? '1' : '0';
    rootHost.dataset.menuOpen = menuOpen ? '1' : '0';
    rootHost.dataset.sanctuaryHidden = sanctuaryAutoHidden ? '1' : '0';
    if (!standalone) {
      rootHost.hidden = !shown;
      document.documentElement.dataset.petVisible = shown ? '1' : '0';
    } else {
      rootHost.hidden = false;
      document.documentElement.dataset.petVisible = '1';
    }
  }

  /* ==========================================================================
   * Standalone X11 Click-Through Hit-Rect Reporting
   * ========================================================================== */
  function reportHitRect(forceImmediate = false) {
    if (!standalone || !mounted || !canvasEl) return;
    const bridge = window.__AVALON_NATIVE__;
    if (!bridge || typeof bridge.setPetHitRect !== 'function') return;

    const candidates = [canvasEl];
    if (lampsEl && !lampsEl.hidden) candidates.push(lampsEl);
    if (quotasEl && !quotasEl.hidden) candidates.push(quotasEl);
    if (bubbleEl && !bubbleEl.hidden) candidates.push(bubbleEl);
    if (barEl && (hovering || menuOpen)) candidates.push(barEl);
    if (menuEl && !menuEl.hidden) candidates.push(menuEl);

    let minX = Infinity;
    let minY = Infinity;
    let maxX = -Infinity;
    let maxY = -Infinity;
    let count = 0;

    for (const node of candidates) {
      const r = node.getBoundingClientRect();
      if (!r || r.width < 2 || r.height < 2) continue;
      minX = Math.min(minX, r.left);
      minY = Math.min(minY, r.top);
      maxX = Math.max(maxX, r.right);
      maxY = Math.max(maxY, r.bottom);
      count++;
    }
    if (!count) return;

    // Small comfort halo around character/controls; native layer adds safe margin & clamps to stage
    const pad = 4;
    const x = Math.max(0, Math.floor(minX - pad));
    const y = Math.max(0, Math.floor(minY - pad));
    const w = Math.max(88, Math.ceil(maxX - minX + pad * 2));
    const h = Math.max(88, Math.ceil(maxY - minY + pad * 2));

    if (!forceImmediate
        && lastHitRect
        && Math.abs(lastHitRect.x - x) < 2
        && Math.abs(lastHitRect.y - y) < 2
        && Math.abs(lastHitRect.w - w) < 2
        && Math.abs(lastHitRect.h - h) < 2) {
      return;
    }
    lastHitRect = {x, y, w, h};
    bridge.setPetHitRect(x, y, w, h);
  }

  function scheduleHitRect(forceImmediate = false) {
    if (!standalone) return;
    if (forceImmediate) {
      reportHitRect(true);
    }
    if (hitRafId) return;
    hitRafId = window.requestAnimationFrame(() => {
      hitRafId = 0;
      reportHitRect(false);
    });
  }

  /* ==========================================================================
   * Auto-Fading Speech Bubble (Silent by Default, 4.5s Fade)
   * ========================================================================== */
  function hideBubbleImmediate() {
    clearTimeout(bubbleHideTimer);
    clearTimeout(bubbleClearTimer);
    bubbleHideTimer = null;
    bubbleClearTimer = null;
    if (!bubbleEl) return;
    bubbleEl.hidden = true;
    bubbleEl.dataset.state = 'idle';
    scheduleHitRect();
  }

  function showBubble(text, opts = {}) {
    if (!mounted || !bubbleEl || !bubbleTextEl) return;
    const {tone = 'neutral', durationMs = 4500, force = false} = opts;
    if (muted && !force) return;
    const msg = String(text || '').trim();
    if (!msg) return;

    clearTimeout(bubbleHideTimer);
    clearTimeout(bubbleClearTimer);
    bubbleHideTimer = null;
    bubbleClearTimer = null;

    bubbleTextEl.textContent = msg.length > 52 ? `${msg.slice(0, 51)}…` : msg;
    bubbleEl.dataset.tone = tone;
    bubbleEl.dataset.state = 'show';
    bubbleEl.hidden = false;

    if (!reducedMotion.matches && typeof bubbleEl.animate === 'function') {
      bubbleEl.animate(
        [
          {opacity: 0, transform: 'translateY(6px) scale(0.95)'},
          {opacity: 1, transform: 'translateY(0px) scale(1)'},
        ],
        {
          duration: 210,
          easing: 'cubic-bezier(0.22, 1, 0.36, 1)',
          fill: 'none',
        },
      );
    }

    scheduleHitRect(true);

    bubbleHideTimer = setTimeout(() => {
      bubbleHideTimer = null;
      if (!bubbleEl) return;
      bubbleEl.dataset.state = 'fading';
      if (!reducedMotion.matches && typeof bubbleEl.animate === 'function') {
        bubbleEl.animate(
          [
            {opacity: 1, transform: 'translateY(0px) scale(1)'},
            {opacity: 0, transform: 'translateY(-4px) scale(0.97)'},
          ],
          {
            duration: 240,
            easing: 'ease-out',
            fill: 'none',
          },
        );
      }
      bubbleClearTimer = setTimeout(() => {
        bubbleClearTimer = null;
        if (!bubbleEl) return;
        bubbleEl.hidden = true;
        bubbleEl.dataset.state = 'idle';
        scheduleHitRect();
      }, 240);
    }, Math.max(1200, Number(durationMs) || 4500));
  }

  /* ==========================================================================
   * Canvas 2D Cutout Rig & Micro-Animations
   * ========================================================================== */
  function isKnightPetForm(id) {
    const clean = String(id || 'knight').trim().toLowerCase();
    if (clean === 'knight') return true;
    const resolved = window.AvalonAvatarPipeline?.resolveFormDef?.(clean);
    return (resolved?.visualPreset || '') === 'knight';
  }

  function syncStarlightPetRig() {
    if (!standalone || !mounted || !canvasEl) return;
    const wantTierA = Boolean(
      isKnightPetForm(formId)
      && window.AvalonStarlightRig
      && typeof window.AvalonStarlightRig.create === 'function',
    );
    if (!wantTierA) {
      if (starlightPetRig) {
        starlightPetRig.destroy();
        starlightPetRig = null;
      }
      return;
    }
    if (!starlightPetRig) {
      starlightPetRig = window.AvalonStarlightRig.create(canvasEl, {
        mountMode: 'composite',
        autoRun: false,
        renderer: 'canvas2d', // Strict zero extra WebGL2 contexts for ?pet=1 transparent WebView2 window!
        priority: 1,
        showPenguin: false,
        footAlignRatio: 0.89,
        expression: 'calm',
        pose: 'idle',
        width: cssW,
        height: cssH,
      });
    } else {
      starlightPetRig.cssW = cssW;
      starlightPetRig.cssH = cssH;
      starlightPetRig.dpr = dpr;
    }
    syncStarlightPetMood();
  }

  function syncStarlightPetMood() {
    if (!starlightPetRig) return;
    const isOffline = Boolean(telemetry.offline || telemetry.derived?.id === 'error');
    if (isOffline || mood === 'offline') {
      starlightPetRig.setExpression('calm');
      if (starlightPetRig.targetPose !== 'sleep') starlightPetRig.setPose('sleep');
    } else if (mood === 'celebrate') {
      starlightPetRig.setExpression('happy');
      if (starlightPetRig.targetPose !== 'wave') starlightPetRig.setPose('wave');
    } else if (mood === 'warn') {
      starlightPetRig.setExpression('surprised');
      if (starlightPetRig.targetPose !== 'idle') starlightPetRig.setPose('idle');
    } else if (mood === 'active') {
      starlightPetRig.setExpression('focused');
      if (starlightPetRig.targetPose !== 'idle') starlightPetRig.setPose('idle');
    } else {
      starlightPetRig.setExpression(muted ? 'calm' : 'calm');
      if (starlightPetRig.targetPose !== 'idle') starlightPetRig.setPose('idle');
    }
  }

  function syncCanvasSize() {
    if (!canvasEl) return;
    const defaultSize = standalone ? 196 : 164;
    const rect = canvasEl.getBoundingClientRect();
    if (rect.width > 0 && rect.height > 0) {
      cachedCanvasRect = rect;
    }
    const nextCssW = Math.max(96, Math.round(rect.width || defaultSize));
    const nextCssH = Math.max(96, Math.round(rect.height || defaultSize));
    const nextDpr = Math.min(window.devicePixelRatio || 1, 2);
    const targetW = Math.round(nextCssW * nextDpr);
    const targetH = Math.round(nextCssH * nextDpr);
    if (canvasEl.width !== targetW || canvasEl.height !== targetH) {
      canvasEl.width = targetW;
      canvasEl.height = targetH;
    }
    cssW = nextCssW;
    cssH = nextCssH;
    dpr = nextDpr;
    if (starlightPetRig) {
      starlightPetRig.cssW = cssW;
      starlightPetRig.cssH = cssH;
      starlightPetRig.dpr = dpr;
    }
  }

  function ensureFeatherScratch(pixelW, pixelH) {
    const w = Math.max(64, Math.ceil(pixelW));
    const h = Math.max(64, Math.ceil(pixelH));
    if (!featherCanvas) {
      featherCanvas = document.createElement('canvas');
      featherCtx = featherCanvas.getContext('2d');
    }
    if (featherCanvas.width !== w || featherCanvas.height !== h) {
      featherCanvas.width = w;
      featherCanvas.height = h;
    }
    return featherCtx;
  }

  function spawnSparkles(count, tone = 'gold', spread = 1) {
    if (reducedMotion.matches) return;
    const light = isLightTheme();
    const form = resolvePetForm(formId);
    const palette = tone === 'ok'
      ? (light ? ['#268c64', '#9a7744'] : ['#7be7ba', '#f3dfb0'])
      : tone === 'warn'
        ? (light ? ['#b8761c', '#9a7744'] : ['#f6c667', '#f7e4b6'])
        : tone === 'info'
          ? (light ? ['#3b5bdb', '#288296'] : ['#8bb6ff', '#7ce2f0'])
          : (light ? [form.accentLight, '#7a8cb0'] : [form.accentDark, '#fff2d2']);

    for (let i = 0; i < count; i++) {
      const ang = -Math.PI * 0.85 + Math.random() * Math.PI * 0.7;
      const spd = (18 + Math.random() * 34) * spread;
      particles.push({
        x: (Math.random() - 0.5) * cssW * 0.34,
        y: -cssH * (0.28 + Math.random() * 0.32),
        vx: Math.cos(ang) * spd * 0.65,
        vy: Math.sin(ang) * spd - 10,
        size: 2.2 + Math.random() * 2.8,
        life: 1,
        decay: 0.95 + Math.random() * 0.65,
        color: palette[i % palette.length],
        isStar: i % 3 !== 2,
      });
    }
    if (particles.length > 26) {
      particles = particles.slice(-26);
    }
  }

  function triggerImpulse(kind) {
    const ts = performance.now();
    if (kind === 'pat') {
      impulse = {kind, startedAt: ts, durationMs: 760};
      spawnSparkles(6, 'gold', 1.0);
    } else if (kind === 'celebrate') {
      impulse = {kind, startedAt: ts, durationMs: 1120};
      spawnSparkles(9, 'ok', 1.15);
    } else if (kind === 'nudge') {
      impulse = {kind, startedAt: ts, durationMs: 840};
      spawnSparkles(3, 'warn', 0.8);
    } else if (kind === 'formSwitch') {
      impulse = {kind, startedAt: ts, durationMs: 720};
      spawnSparkles(7, 'gold', 1.05);
    } else if (kind === 'idleSway') {
      impulse = {kind, startedAt: ts, durationMs: 1900};
      spawnSparkles(2, 'gold', 0.55);
    }
    if (reducedMotion.matches) {
      renderFrame(ts, 0);
    } else {
      wakeLoop();
    }
  }

  function drawArtEntry(targetCtx, entry, w, h, alpha) {
    if (!entry || alpha <= 0.005) return;
    const light = isLightTheme();
    const form = resolvePetForm(entry.formKey || formId);

    if (entry.kind === 'vector-emblem' || !entry.img || !entry.img.naturalWidth) {
      const r = Math.min(w, h) * 0.31;
      if (window.AvalonAssetManifest?.drawFormVectorMedallion) {
        window.AvalonAssetManifest.drawFormVectorMedallion(targetCtx, 0, -r - 12, r, entry.formKey || form.id, light, alpha);
      }
      return;
    }

    const img = entry.img;
    const iw = img.naturalWidth;
    const ih = img.naturalHeight;

    targetCtx.save();
    targetCtx.globalAlpha = clamp(alpha, 0, 1);

    if (entry.kind === 'cutout') {
      // Pure transparent Tier-B cutout with gentle hem breeze — zero frame, zero box
      const maxW = w * 0.88;
      const maxH = h * 0.84;
      const scale = Math.min(maxW / iw, maxH / ih);
      const drawW = iw * scale;
      const drawH = ih * scale;
      if (reducedMotion.matches) {
        targetCtx.drawImage(img, -drawW * 0.5, -drawH, drawW, drawH);
      } else {
        const bands = 8;
        const sh = ih / bands;
        const dh = drawH / bands;
        for (let i = 0; i < bands; i++) {
          const vMid = (i + 0.5) / bands;
          const hemW = vMid <= 0.4 ? 0 : Math.pow((vMid - 0.4) / 0.6, 1.5);
          const swayX = Math.sin(vMid * 4.2 - phase * 1.45) * 2.2 * hemW;
          targetCtx.drawImage(
            img,
            0, i * sh, iw, sh + (i < bands - 1 ? 1 : 0),
            -drawW * 0.5 + swayX, -drawH + i * dh, drawW, dh + (i < bands - 1 ? 0.6 : 0),
          );
        }
      }
      targetCtx.restore();
      return;
    }

    if (entry.kind === 'avatar') {
      // Graceful circular feathered token fallback if cutout assets are absent (cached by key)
      const r = Math.min(w, h) * 0.35;
      const scratchSize = r * 2 + 12;
      const sctx = ensureFeatherScratch(scratchSize * dpr, scratchSize * dpr);
      if (sctx) {
        const nextFeatherKey = `${entry.src || img.src || ''}|${Math.ceil(scratchSize * dpr)}|${iw}x${ih}`;
        if (featherCacheKey !== nextFeatherKey) {
          featherCacheKey = nextFeatherKey;
          const sc = scratchSize * 0.5;
          sctx.save();
          sctx.setTransform(1, 0, 0, 1, 0, 0);
          sctx.clearRect(0, 0, featherCanvas.width, featherCanvas.height);
          sctx.scale(dpr, dpr);
          sctx.beginPath();
          sctx.arc(sc, sc, r, 0, Math.PI * 2);
          sctx.clip();
          const cover = Math.max((r * 2) / iw, (r * 2) / ih);
          const dw = iw * cover;
          const dh = ih * cover;
          sctx.drawImage(img, sc - dw * 0.5, sc - dh * 0.5, dw, dh);
          sctx.globalCompositeOperation = 'destination-in';
          const feather = sctx.createRadialGradient(sc, sc, r * 0.84, sc, sc, r);
          feather.addColorStop(0, 'rgba(255, 255, 255, 1)');
          feather.addColorStop(0.90, 'rgba(255, 255, 255, 0.94)');
          feather.addColorStop(1, 'rgba(255, 255, 255, 0)');
          sctx.fillStyle = feather;
          sctx.beginPath();
          sctx.arc(sc, sc, r, 0, Math.PI * 2);
          sctx.fill();
          sctx.restore();
        }
        targetCtx.drawImage(featherCanvas, -scratchSize * 0.5, -r * 2 - 6, scratchSize, scratchSize);

        // Subtle golden ring around fallback avatar token
        targetCtx.beginPath();
        targetCtx.arc(0, -r - 6, r * 0.96, 0, Math.PI * 2);
        targetCtx.strokeStyle = light ? 'rgba(154, 119, 68, 0.55)' : 'rgba(218, 188, 122, 0.62)';
        targetCtx.lineWidth = 1.4;
        targetCtx.stroke();
      }
      targetCtx.restore();
      return;
    }

    // Minimal vector star mark fallback
    const markSize = Math.min(w, h) * 0.52;
    const glow = targetCtx.createRadialGradient(0, -markSize * 0.58, markSize * 0.08, 0, -markSize * 0.58, markSize * 0.68);
    glow.addColorStop(0, light ? 'rgba(154, 119, 68, 0.22)' : 'rgba(218, 188, 122, 0.28)');
    glow.addColorStop(1, 'rgba(218, 188, 122, 0)');
    targetCtx.fillStyle = glow;
    targetCtx.beginPath();
    targetCtx.arc(0, -markSize * 0.58, markSize * 0.68, 0, Math.PI * 2);
    targetCtx.fill();
    targetCtx.drawImage(img, -markSize * 0.5, -markSize * 1.08, markSize, markSize);
    targetCtx.beginPath();
    targetCtx.arc(0, -markSize * 0.58, markSize * 0.54, 0, Math.PI * 2);
    targetCtx.strokeStyle = light ? form.accentLight : form.accentDark;
    targetCtx.globalAlpha = clamp(alpha * 0.35, 0, 1);
    targetCtx.lineWidth = 1.2;
    targetCtx.stroke();
    targetCtx.restore();
  }

  function renderFrame(ts, dt) {
    if (!ctx || !canvasEl) return;
    const w = cssW;
    const h = cssH;
    const light = isLightTheme();
    const isOffline = Boolean(telemetry.offline || telemetry.derived?.id === 'error');

    // Smooth interpolations
    const gazeLerp = dt > 0 ? clamp(dt * 5.8, 0, 1) : 1;
    gazeCurrent.x += (gazeTarget.x - gazeCurrent.x) * gazeLerp;
    gazeCurrent.y += (gazeTarget.y - gazeCurrent.y) * gazeLerp;

    const offlineTarget = isOffline ? 1 : 0;
    offlineMix += (offlineTarget - offlineMix) * (dt > 0 ? clamp(dt * 3.5, 0, 1) : 1);

    if (crossfade < 1) {
      crossfade = clamp(crossfade + (dt > 0 ? dt * 4.2 : 1), 0, 1);
      if (crossfade >= 1) prevArtEntry = null;
    }

    const breathRate = isOffline ? 1.0 : muted ? 1.1 : mood === 'active' ? 1.95 : 1.5;
    phase += dt * breathRate;

    // Autonomous subtle idle life-stream sway (only when awake, connected, and quiet)
    if (!reducedMotion.matches && !muted && !isOffline && !impulse && ts > nextIdleMicroTs) {
      if (nextIdleMicroTs > 0) {
        triggerImpulse('idleSway');
      }
      nextIdleMicroTs = ts + 10500 + Math.random() * 6500;
    }

    // Evaluate active impulse kinematics
    let impY = 0;
    let impTilt = 0;
    let impSx = 1;
    let impSy = 1;
    if (impulse) {
      const p = (ts - impulse.startedAt) / impulse.durationMs;
      if (p >= 1) {
        impulse = null;
      } else if (impulse.kind === 'pat') {
        const decay = Math.exp(-3.4 * p);
        const hop = Math.sin(p * Math.PI);
        impY = -9.5 * hop * Math.pow(1 - p * 0.35, 1.2);
        const squash = -Math.sin(p * Math.PI * 3.0) * 0.085 * decay;
        impSx = 1 - squash * 0.85;
        impSy = 1 + squash;
        impTilt = Math.sin(p * Math.PI * 2.2) * 0.058 * decay;
      } else if (impulse.kind === 'celebrate') {
        const hops = Math.abs(Math.sin(p * Math.PI * 2));
        impY = -11 * hops * (1 - p * 0.25);
        impTilt = Math.sin(p * Math.PI * 4) * 0.048 * (1 - p * 0.4);
        const stretch = Math.sin(p * Math.PI * 4) * 0.045 * (1 - p * 0.35);
        impSx = 1 - stretch * 0.6;
        impSy = 1 + stretch;
      } else if (impulse.kind === 'nudge') {
        const env = Math.sin(p * Math.PI);
        impY = -4.2 * env;
        impTilt = Math.sin(p * Math.PI * 2) * 0.052 * env;
      } else if (impulse.kind === 'formSwitch') {
        const env = Math.sin(p * Math.PI);
        impY = -6.5 * env;
        impSx = 1 + 0.03 * env;
        impSy = 1 + 0.03 * env;
      } else if (impulse.kind === 'idleSway') {
        const env = Math.sin(p * Math.PI);
        impTilt = Math.sin(p * Math.PI * 2) * 0.034 * env;
        impY = -2.2 * Math.sin(p * Math.PI);
      }
    }

    // Dual-harmonic breathing + gentle buoyancy
    const dualBreath = Math.sin(phase) + 0.34 * Math.sin(phase * 1.87 + 0.65);
    const breathAmp = isOffline ? 0.007 : muted ? 0.006 : mood === 'active' ? 0.014 : 0.011;
    const breathSy = 1 + dualBreath * breathAmp;
    const breathSx = 1 - dualBreath * breathAmp * 0.42;

    const floatAmp = reducedMotion.matches ? 0 : (isOffline ? 1.4 : muted ? 1.3 : 3.0);
    const floatY = Math.sin(phase * 0.72 + 0.3) * floatAmp;

    const gazeX = gazeCurrent.x * 3.6;
    const gazeY = gazeCurrent.y * 2.0;
    const gazeTilt = gazeCurrent.x * 0.042;

    ctx.save();
    ctx.setTransform(1, 0, 0, 1, 0, 0);
    ctx.clearRect(0, 0, canvasEl.width, canvasEl.height);
    ctx.scale(dpr, dpr);

    const pivotX = w * 0.5;
    const pivotY = h * 0.89;

    // 1. Subtle soft floating ground contact shadow (no heavy base or box)
    const liftFactor = clamp(1 - (-floatY - impY) / 42, 0.72, 1.08);
    const shRx = w * 0.23 * liftFactor;
    const shRy = h * 0.042 * liftFactor;
    const shAlpha = (light ? 0.13 : 0.28) * (1 - 0.3 * offlineMix) * liftFactor;
    ctx.save();
    ctx.translate(pivotX + gazeX * 0.35, pivotY + 3);
    ctx.scale(1, shRy / Math.max(1, shRx));
    const shGrad = ctx.createRadialGradient(0, 0, shRx * 0.1, 0, 0, shRx);
    shGrad.addColorStop(0, light ? `rgba(26, 36, 64, ${shAlpha.toFixed(3)})` : `rgba(3, 6, 16, ${shAlpha.toFixed(3)})`);
    shGrad.addColorStop(1, 'rgba(0, 0, 0, 0)');
    ctx.fillStyle = shGrad;
    ctx.beginPath();
    ctx.arc(0, 0, shRx, 0, Math.PI * 2);
    ctx.fill();
    ctx.restore();

    // 2. Character Layer (Tier-A 2.5D shared-skeleton Canvas 2D for knight; Tier-B transparent cutout for other 4 forms)
    const charAlpha = 1 - 0.32 * offlineMix;
    const useStarlightPet = Boolean(
      standalone
      && starlightPetRig
      && isKnightPetForm(formId)
      && window.AvalonStarlightRig?.isResourcesReady?.(),
    );
    if (useStarlightPet) {
      starlightPetRig.setGaze(gazeCurrent.x, gazeCurrent.y);
      ctx.save();
      ctx.globalAlpha = clamp(charAlpha, 0, 1);
      ctx.translate(0, floatY * 0.55);
      starlightPetRig.renderWithDt(ts, dt, ctx);
      ctx.restore();
    } else {
      ctx.save();
      ctx.translate(pivotX + gazeX, pivotY + gazeY + floatY + impY);
      ctx.rotate(gazeTilt + impTilt);
      ctx.scale(breathSx * impSx, breathSy * impSy);

      if (prevArtEntry && crossfade < 1) {
        drawArtEntry(ctx, prevArtEntry, w, h, (1 - crossfade) * charAlpha);
      }
      if (artEntry) {
        drawArtEntry(ctx, artEntry, w, h, crossfade * charAlpha);
      }
      ctx.restore();
    }

    // 3. Subtle transient sparkles (pat / celebrate / nudge / occasional idle mote)
    if (particles.length) {
      const next = [];
      for (const pt of particles) {
        pt.x += pt.vx * dt;
        pt.y += pt.vy * dt;
        pt.vy += 12 * dt;
        pt.life -= dt * pt.decay;
        if (pt.life > 0.02) {
          const px = pivotX + pt.x;
          const py = pivotY + pt.y;
          const alpha = clamp(pt.life * (1 - 0.3 * offlineMix), 0, 1);
          if (pt.isStar) {
            drawFourPointStar(ctx, px, py, pt.size * (0.55 + pt.life * 0.55), pt.color, alpha);
          } else {
            ctx.save();
            ctx.globalAlpha = alpha * 0.78;
            ctx.fillStyle = pt.color;
            ctx.beginPath();
            ctx.arc(px, py, pt.size * 0.45, 0, Math.PI * 2);
            ctx.fill();
            ctx.restore();
          }
          next.push(pt);
        }
      }
      particles = next;
    }

    ctx.restore();
  }

  function shouldRunLoop() {
    if (!mounted || document.hidden || window.__avalonWindowVisible === false) return false;
    if (!isEffectivelyVisible()) return false;
    if (!standalone && rootHost && (rootHost.hidden || rootHost.closest('[hidden]'))) return false;
    if (!standalone && !isIntersecting) return false;
    return true;
  }

  function wakeLoop() {
    if (!shouldRunLoop() || reducedMotion.matches) return;
    if (paceTimer) {
      window.clearTimeout(paceTimer);
      paceTimer = 0;
    }
    if (!rafId) {
      rafId = window.requestAnimationFrame(tick);
    }
  }

  function tick(ts) {
    rafId = 0;
    if (!shouldRunLoop()) return;
    const isSoft = document.documentElement.dataset.noBackdropBlur === '1';
    const isActive = Boolean(
      impulse
      || crossfade < 1
      || particles.length > 0
      || hovering
      || starlightPetRig?.hasActiveAnimation?.(),
    );
    const minFrameMs = isSoft ? (isActive ? 32 : 160) : ((isActive || (standalone && starlightPetRig)) ? 16 : 33);
    const elapsed = ts - lastFrameTs;
    if (elapsed >= minFrameMs || !lastFrameTs) {
      const dt = clamp(elapsed / 1000, 0.001, 0.18);
      lastFrameTs = ts;
      renderFrame(ts, dt);
    }
    if (isSoft) {
      const delay = isActive ? 32 : 160;
      paceTimer = window.setTimeout(() => {
        paceTimer = 0;
        if (shouldRunLoop() && !rafId) {
          rafId = window.requestAnimationFrame(tick);
        }
      }, delay);
    } else {
      rafId = window.requestAnimationFrame(tick);
    }
  }

  function startLoop() {
    if (!shouldRunLoop()) return;
    if (reducedMotion.matches) {
      renderFrame(performance.now(), 0);
      return;
    }
    if (rafId || paceTimer) return;
    lastFrameTs = performance.now();
    rafId = window.requestAnimationFrame(tick);
  }

  function stopLoop() {
    if (rafId) {
      window.cancelAnimationFrame(rafId);
      rafId = 0;
    }
    if (paceTimer) {
      window.clearTimeout(paceTimer);
      paceTimer = 0;
    }
  }

  function syncVisibility() {
    if (!mounted) return;
    syncRootAttributes();
    if (!shouldRunLoop()) {
      stopLoop();
      return;
    }
    syncCanvasSize();
    startLoop();
  }

  function setSanctuaryAutoHide(hidden) {
    if (standalone) return;
    const next = Boolean(hidden);
    if (sanctuaryAutoHidden === next) {
      if (mounted) syncVisibility();
      return;
    }
    sanctuaryAutoHidden = next;
    if (sanctuaryAutoHidden) {
      closeMenu();
      hideBubbleImmediate();
      stopLoop();
    }
    if (mounted) {
      syncVisibility();
    }
    if (typeof callbacks.onVisibilityChange === 'function') {
      callbacks.onVisibilityChange(isEffectivelyVisible());
    }
  }

  function loadCurrentFormArt(animateSwitch = false) {
    const requested = formId;
    loadFormCutout(requested).then(entry => {
      if (!mounted || formId !== requested) return;
      if (artEntry && artEntry !== entry) {
        prevArtEntry = artEntry;
        crossfade = 0;
      } else {
        crossfade = 1;
      }
      artEntry = entry;
      if (animateSwitch) triggerImpulse('formSwitch');
      if (reducedMotion.matches) renderFrame(performance.now(), 0);
      scheduleHitRect();
    });
  }

  /* ==========================================================================
   * Foot Widgets: Starlight Request Lamps, Compact Quota Pills, Hover Bar, Menu
   * ========================================================================== */
  function renderLamps() {
    if (!lampsEl) return;
    const activeTasks = Math.max(0, Number(telemetry.activeTasks || 0));
    const decisionTasks = Math.min(activeTasks, Math.max(0, Number(telemetry.decisionTasks || 0)));
    const openRts = Math.max(0, Number(telemetry.openRoundtables || 0));
    const total = activeTasks + openRts;

    lampsEl.dataset.count = String(total);
    if (total <= 0) {
      lampsEl.hidden = true;
      lampsEl.replaceChildren();
      scheduleHitRect();
      return;
    }

    lampsEl.hidden = false;
    const nodes = [];
    const maxDots = 8;
    const otherTasks = Math.max(0, activeTasks - decisionTasks);

    const pushDots = (count, kind) => {
      for (let i = 0; i < count && nodes.length < maxDots; i++) {
        const dot = el('span', '', 'saber-pet-lamp');
        dot.dataset.kind = kind;
        dot.setAttribute('aria-hidden', 'true');
        nodes.push(dot);
      }
    };

    pushDots(decisionTasks, 'decision');
    pushDots(openRts, 'roundtable');
    pushDots(otherTasks, 'task');

    if (total > maxDots) {
      nodes.push(el('span', `+${total - maxDots}`, 'saber-pet-lamp-more'));
    }

    const parts = [];
    if (activeTasks > 0) parts.push(`${activeTasks} 项活跃任务`);
    if (openRts > 0) parts.push(`${openRts} 个进行中圆桌`);
    if (decisionTasks > 0) parts.push(`${decisionTasks} 项待审批`);
    const summary = parts.join(' · ');
    lampsEl.title = `${summary}（点击查看）`;
    lampsEl.setAttribute('aria-label', summary);
    lampsEl.replaceChildren(...nodes);
    scheduleHitRect();
  }

  function renderQuotas() {
    if (!quotasEl) return;
    if (!showQuotas) {
      quotasEl.hidden = true;
      quotasEl.replaceChildren();
      scheduleHitRect();
      return;
    }
    const items = extractCompactQuotas(telemetry.allowancesRaw);
    if (!items.length) {
      quotasEl.hidden = true;
      quotasEl.replaceChildren();
      scheduleHitRect();
      return;
    }

    const pills = items.map(item => {
      const btn = el('button', '', 'saber-pet-quota-pill');
      btn.type = 'button';
      btn.dataset.tone = item.tone;
      btn.title = item.title;
      const dot = el('span', '', 'saber-pet-quota-dot');
      dot.setAttribute('aria-hidden', 'true');
      const label = el('span', item.label, 'saber-pet-quota-label');
      btn.append(dot, label);
      btn.addEventListener('click', ev => {
        ev.stopPropagation();
        navigateTo('allowances');
      });
      return btn;
    });

    quotasEl.hidden = false;
    quotasEl.replaceChildren(...pills);
    scheduleHitRect();
  }

  function syncMuteButton() {
    if (!muteBtnEl) return;
    muteBtnEl.setAttribute('aria-pressed', String(muted));
    muteBtnEl.classList.toggle('is-active', muted);
    const label = muted ? '唤醒 Saber 伴随' : '进入静默模式';
    muteBtnEl.title = label;
    muteBtnEl.setAttribute('aria-label', label);
    muteBtnEl.replaceChildren(createIconSvg(muted ? 'play' : 'pause'));
  }

  function closeMenu() {
    if (!menuOpen) return;
    menuOpen = false;
    if (menuEl) menuEl.hidden = true;
    if (menuBtnEl) menuBtnEl.setAttribute('aria-expanded', 'false');
    syncRootAttributes();
    scheduleHitRect();
  }

  function buildMenuItem(action, label, meta = '') {
    const btn = el('button', '', 'saber-pet-menu-item');
    btn.type = 'button';
    btn.setAttribute('role', 'menuitem');
    btn.dataset.petMenu = action;
    btn.append(el('span', label, 'saber-pet-menu-label'));
    if (meta) btn.append(el('span', meta, 'saber-pet-menu-meta'));
    return btn;
  }

  function renderMenu() {
    if (!menuEl) return;
    const bridge = window.__AVALON_NATIVE__;
    const canSummon = typeof bridge?.summonDesktopPet === 'function';
    const canFocusMain = typeof bridge?.focusMain === 'function';
    const items = [];

    if (standalone && canFocusMain) {
      const focusItem = buildMenuItem('focus-main', '打开主窗口');
      focusItem.addEventListener('click', () => {
        closeMenu();
        bridge.focusMain();
      });
      items.push(focusItem);
    } else if (!standalone && canSummon) {
      const summonItem = buildMenuItem('summon-desktop', '召唤桌面独立桌宠');
      summonItem.addEventListener('click', () => {
        closeMenu();
        bridge.summonDesktopPet();
      });
      items.push(summonItem);
    }

    const sanctuaryItem = buildMenuItem('open-sanctuary', '查看经典星环详情');
    sanctuaryItem.addEventListener('click', () => {
      closeMenu();
      if (standalone) {
        if (typeof bridge?.openView === 'function') bridge.openView('discussion');
        else if (canFocusMain) bridge.focusMain();
        return;
      }
      if (typeof callbacks.onOpenSanctuaryDrawer === 'function') {
        callbacks.onOpenSanctuaryDrawer();
      } else if (window.avalonSanctuary?.setMode) {
        const cur = window.avalonSanctuary.getMode?.();
        const isOpen = cur === 'sanctuary' || cur === 'docked';
        window.avalonSanctuary.setMode(isOpen ? 'focus' : 'sanctuary', false, isOpen ? {userAction: true} : null);
      }
    });
    items.push(sanctuaryItem);

    if (!standalone) {
      const nextCornerLabel = corner === 'br' ? '停靠到左下角' : '停靠到右下角';
      const cornerItem = buildMenuItem('toggle-corner', nextCornerLabel, corner === 'br' ? '右下' : '左下');
      cornerItem.addEventListener('click', () => {
        corner = corner === 'br' ? 'bl' : 'br';
        storageSet(STORAGE_KEYS.corner, corner);
        syncRootAttributes();
        closeMenu();
      });
      items.push(cornerItem);
    }

    const quotaItem = buildMenuItem(
      'toggle-quotas',
      showQuotas ? '隐藏额度徽章' : '显示额度徽章',
      showQuotas ? '已开' : '已关',
    );
    quotaItem.addEventListener('click', () => {
      showQuotas = !showQuotas;
      storageSet(standalone ? STORAGE_KEYS.quotasStandalone : STORAGE_KEYS.quotasWindow, showQuotas ? '1' : '0');
      renderQuotas();
      closeMenu();
    });
    items.push(quotaItem);

    const sep = el('div', '', 'saber-pet-menu-sep');
    sep.setAttribute('role', 'separator');
    items.push(sep);

    if (standalone && canSummon) {
      const closePetItem = buildMenuItem('close-desktop-pet', '收起独立桌宠');
      closePetItem.addEventListener('click', () => {
        closeMenu();
        bridge.summonDesktopPet();
      });
      items.push(closePetItem);
    } else if (!standalone) {
      const hideItem = buildMenuItem('hide-pet', '暂时隐藏桌宠');
      hideItem.addEventListener('click', () => {
        closeMenu();
        setVisible(false);
      });
      items.push(hideItem);
    }

    menuEl.replaceChildren(...items);
  }

  function toggleMenu() {
    if (menuOpen) {
      closeMenu();
      return;
    }
    menuOpen = true;
    renderMenu();
    if (menuEl) menuEl.hidden = false;
    if (menuBtnEl) menuBtnEl.setAttribute('aria-expanded', 'true');
    syncRootAttributes();
    scheduleHitRect(true);
  }

  /* ==========================================================================
   * Public Actions & Telemetry State Machine
   * ========================================================================== */
  function handlePat() {
    triggerImpulse('pat');
    if (starlightPetRig) {
      starlightPetRig.triggerPat('head');
    }
    const form = resolvePetForm(formId);
    const activeTasks = Number(telemetry.activeTasks || 0);
    const decisionTasks = Number(telemetry.decisionTasks || 0);
    const openRts = Number(telemetry.openRoundtables || 0);

    let line;
    let tone = 'neutral';
    if (telemetry.offline) {
      line = '中继暂未连通，恢复后我会第一时间同步。';
      tone = 'warn';
    } else if (decisionTasks > 0) {
      line = `还有 ${decisionTasks} 项任务等你拍板，点下方星灯即可直达。`;
      tone = 'warn';
    } else if (openRts > 0) {
      line = `${openRts} 个圆桌正在讨论中，进展我都在替你留意。`;
      tone = 'gold';
    } else if (activeTasks > 0) {
      line = `${activeTasks} 项任务正在推进中，完成后我会轻声提醒你。`;
      tone = 'info';
    } else {
      const lines = form.patLines;
      line = lines[patCounter % lines.length];
      patCounter++;
    }
    showBubble(line, {tone, durationMs: 4500, force: true});
  }

  function setForm(nextFormId, opts = {}) {
    const cleanId = String(nextFormId || '').trim();
    if (!cleanId) return formId;
    if (!FORM_MAP[cleanId] && !/^[a-z][a-z0-9._-]{1,47}$/.test(cleanId)) return formId;
    const changed = cleanId !== formId;
    formId = cleanId;
    storageSet(STORAGE_KEYS.form, formId);
    syncRootAttributes();
    if (changed) {
      syncStarlightPetRig();
      loadCurrentFormArt(true);
      if (!opts.silent) {
        const def = resolvePetForm(formId);
        showBubble(`切换形态 · ${def.name}`, {tone: 'gold', durationMs: 3200, force: true});
        if (typeof callbacks.onFormChange === 'function') {
          callbacks.onFormChange(formId);
        }
      }
    }
    return formId;
  }

  function cycleForm() {
    const idx = FORMS.findIndex(f => f.id === formId);
    const next = FORMS[(idx + 1) % FORMS.length];
    setForm(next.id, {silent: false});
  }

  function setVisible(nextVisible) {
    const next = Boolean(nextVisible);
    if (standalone) {
      if (!next && typeof window.__AVALON_NATIVE__?.summonDesktopPet === 'function') {
        window.__AVALON_NATIVE__.summonDesktopPet();
      }
      return true;
    }
    visible = next;
    storageSet(STORAGE_KEYS.visible, visible ? '1' : '0');
    if (!visible) {
      closeMenu();
      hideBubbleImmediate();
      stopLoop();
    }
    syncVisibility();
    if (typeof callbacks.onVisibilityChange === 'function') {
      callbacks.onVisibilityChange(isEffectivelyVisible());
    }
    return isEffectivelyVisible();
  }

  function isVisible() {
    return isEffectivelyVisible();
  }

  function toggleVisible() {
    return setVisible(!isVisible());
  }

  function setTelemetry(snap = {}) {
    if (retired && !standalone) return;
    telemetry = {...telemetry, ...(snap || {})};
    if (!mounted) mount();
    if (!mounted) return;

    const isOffline = Boolean(telemetry.offline || telemetry.derived?.id === 'error');
    const activeTasks = Math.max(0, Number(telemetry.activeTasks || 0));
    const decisionTasks = Math.max(0, Number(telemetry.decisionTasks || 0));
    const pendingAcceptance = Math.max(0, Number(telemetry.pendingAcceptance || 0));
    const openRoundtables = Math.max(0, Number(telemetry.openRoundtables || 0));
    const allowCrit = Math.max(0, Number(telemetry.allowanceCriticals || telemetry.allowancesRaw?.summary?.critical_count || 0));

    // Derive calm mood
    if (isOffline) {
      mood = 'offline';
    } else if (decisionTasks > 0 || allowCrit > 0) {
      mood = 'warn';
    } else if (activeTasks > 0 || openRoundtables > 0) {
      mood = 'active';
    } else if (mood !== 'celebrate') {
      mood = 'idle';
    }

    syncRootAttributes();
    syncStarlightPetMood();
    renderLamps();
    renderQuotas();

    // Only react with bubble / nudge on genuine post-baseline state transitions (silent on initial boot)
    if (!hasBaselineTelemetry) {
      if (telemetry.me || isOffline) {
        hasBaselineTelemetry = true;
        prevCounts = {
          offline: isOffline,
          decisionTasks,
          pendingAcceptance,
          openRoundtables,
          allowanceCriticals: allowCrit,
        };
      }
      return;
    }

    if (isOffline && !prevCounts.offline) {
      showBubble('中继连接暂时断开，等待自动重连', {tone: 'warn', durationMs: 4500});
    } else if (!isOffline && prevCounts.offline) {
      triggerImpulse('celebrate');
      showBubble('星环中继已恢复同步', {tone: 'ok', durationMs: 4500});
    } else if (allowCrit > prevCounts.allowanceCriticals) {
      triggerImpulse('nudge');
      showBubble('订阅额度接近上限，建议检查路由', {tone: 'crit', durationMs: 4500, force: true});
    } else if (decisionTasks > prevCounts.decisionTasks) {
      triggerImpulse('nudge');
      showBubble(`有 ${decisionTasks} 项任务等待机主审批`, {tone: 'warn', durationMs: 4500});
    } else if (pendingAcceptance > prevCounts.pendingAcceptance) {
      triggerImpulse('nudge');
      showBubble(`有 ${pendingAcceptance} 项回执等待验收`, {tone: 'gold', durationMs: 4500});
    } else if (openRoundtables > prevCounts.openRoundtables) {
      triggerImpulse('nudge');
      showBubble('新的圆桌协作已开启', {tone: 'gold', durationMs: 4500});
    }

    prevCounts = {
      offline: isOffline,
      decisionTasks,
      pendingAcceptance,
      openRoundtables,
      allowanceCriticals: allowCrit,
    };
  }

  function pulse(evt = {}) {
    if (retired && !standalone) return;
    if (!mounted) mount();
    if (!mounted) return;
    const tone = evt.tone || 'info';
    const topic = String(evt.topic || '');
    const kind = String(evt.kind || '');
    const text = String(evt.message || evt.title || '').trim();

    const isCelebrate = kind === 'celebrate'
      || tone === 'ok'
      || topic === 'task.accepted'
      || topic === 'roundtable.verified';
    const isNudge = kind === 'nudge'
      || tone === 'warn'
      || tone === 'crit'
      || tone === 'gold'
      || topic.startsWith('roundtable.')
      || topic === 'task.disputed';

    if (isCelebrate) {
      mood = 'celebrate';
      syncRootAttributes();
      syncStarlightPetMood();
      clearTimeout(celebrateMoodTimer);
      celebrateMoodTimer = setTimeout(() => {
        celebrateMoodTimer = null;
        if (mood === 'celebrate') {
          mood = telemetry.offline ? 'offline' : (Number(telemetry.activeTasks || 0) + Number(telemetry.openRoundtables || 0) > 0 ? 'active' : 'idle');
          syncRootAttributes();
          syncStarlightPetMood();
        }
      }, 2200);
      triggerImpulse('celebrate');
      if (starlightPetRig) starlightPetRig.triggerPat('head');
    } else if (isNudge) {
      triggerImpulse('nudge');
      if (starlightPetRig) starlightPetRig.setExpression('surprised');
    } else {
      spawnSparkles(3, tone, 0.75);
    }

    if (text) {
      showBubble(text, {
        tone,
        durationMs: 4500,
        force: Boolean(evt.force) || tone === 'crit',
      });
    }
  }

  function configure(opts = {}) {
    if (!opts || typeof opts !== 'object') return;
    callbacks = {...callbacks, ...opts};
    if (opts.standalone === true && !standalone) {
      standalone = true;
      visible = true;
      document.documentElement.dataset.petStandalone = '1';
      if (mounted) {
        syncRootAttributes();
        syncCanvasSize();
        scheduleHitRect(true);
      }
    }
    if (opts.formId && (FORM_MAP[opts.formId] || /^[a-z][a-z0-9._-]{1,47}$/.test(String(opts.formId)))) {
      setForm(opts.formId, {silent: true});
    }
  }

  /* ==========================================================================
   * Mount & Event Wiring
   * ========================================================================== */
  function mount(opts = {}) {
    if (retired && opts.standalone !== true && !detectStandalone()) {
      return;
    }
    configure(opts);
    loadInitialPrefs();
    if (opts.standalone === true) {
      standalone = true;
      retired = false;
      visible = true;
      document.documentElement.dataset.petStandalone = '1';
    }
    const host = opts.host || opts.container || document.getElementById('saber-pet-root');
    if (!standalone) {
      // Main workspace corner pet is retired in favor of the peeking composer Saber mascot.
      // O(1) short-circuit on subsequent telemetry/pulse calls to avoid idle localStorage & DOM churn.
      retired = true;
      rootHost = host || null;
      visible = false;
      if (rootHost) {
        rootHost.hidden = true;
        rootHost.replaceChildren();
      }
      document.documentElement.dataset.petVisible = '0';
      return;
    }
    if (mounted) return;
    if (!host) return;
    mounted = true;
    rootHost = host;
    rootHost.hidden = false;

    stageEl = el('div', '', 'saber-pet-stage');

    bubbleEl = el('div', '', 'saber-pet-bubble');
    bubbleEl.setAttribute('role', 'status');
    bubbleEl.setAttribute('aria-live', 'polite');
    bubbleEl.dataset.tone = 'neutral';
    bubbleEl.dataset.state = 'idle';
    bubbleEl.hidden = true;
    bubbleTextEl = el('span', '', 'saber-pet-bubble-text');
    bubbleEl.append(bubbleTextEl);
    bubbleEl.addEventListener('click', ev => {
      ev.stopPropagation();
      hideBubbleImmediate();
    });

    figureEl = el('div', '', 'saber-pet-figure');
    canvasEl = document.createElement('canvas');
    canvasEl.className = 'saber-pet-canvas';
    const initialPx = standalone ? 196 : 164;
    canvasEl.width = initialPx;
    canvasEl.height = initialPx;
    canvasEl.tabIndex = 0;
    canvasEl.setAttribute('role', 'button');
    canvasEl.setAttribute('aria-label', standalone ? '轻拍 Saber 或拖动桌宠位置' : '轻拍 Saber 伴随桌宠');
    ctx = canvasEl.getContext('2d');
    figureEl.append(canvasEl);

    const footEl = el('div', '', 'saber-pet-foot');

    lampsEl = el('button', '', 'saber-pet-lamps');
    lampsEl.type = 'button';
    lampsEl.dataset.count = '0';
    lampsEl.hidden = true;
    lampsEl.addEventListener('click', ev => {
      ev.stopPropagation();
      if (Number(telemetry.decisionTasks || 0) > 0) {
        navigateTo(telemetry.me?.features?.personal_dispatch ? 'desk' : 'discussion');
      } else if (Number(telemetry.openRoundtables || 0) > 0) {
        navigateTo('roundtable');
      } else {
        navigateTo(telemetry.me?.features?.personal_dispatch ? 'desk' : 'discussion');
      }
    });

    quotasEl = el('div', '', 'saber-pet-quotas');
    quotasEl.hidden = true;

    barEl = el('div', '', 'saber-pet-bar');
    barEl.setAttribute('role', 'toolbar');
    barEl.setAttribute('aria-label', 'Saber 快捷控制');

    const cycleBtn = el('button', '', 'saber-pet-btn');
    cycleBtn.type = 'button';
    cycleBtn.dataset.petAction = 'cycle-form';
    cycleBtn.title = '切换形态';
    cycleBtn.setAttribute('aria-label', '切换 Saber 形态');
    cycleBtn.append(createIconSvg('swap'));
    cycleBtn.addEventListener('click', ev => {
      ev.stopPropagation();
      closeMenu();
      cycleForm();
    });

    muteBtnEl = el('button', '', 'saber-pet-btn');
    muteBtnEl.type = 'button';
    muteBtnEl.dataset.petAction = 'toggle-mute';
    muteBtnEl.addEventListener('click', ev => {
      ev.stopPropagation();
      closeMenu();
      muted = !muted;
      storageSet(STORAGE_KEYS.muted, muted ? '1' : '0');
      syncMuteButton();
      syncRootAttributes();
      showBubble(muted ? '已进入静默陪伴' : 'Saber 已唤醒', {
        tone: muted ? 'neutral' : 'gold',
        durationMs: 2600,
        force: true,
      });
    });
    syncMuteButton();

    menuBtnEl = el('button', '', 'saber-pet-btn');
    menuBtnEl.type = 'button';
    menuBtnEl.dataset.petAction = 'toggle-menu';
    menuBtnEl.title = '更多操作';
    menuBtnEl.setAttribute('aria-label', '更多操作');
    menuBtnEl.setAttribute('aria-haspopup', 'menu');
    menuBtnEl.setAttribute('aria-expanded', 'false');
    menuBtnEl.append(createIconSvg('more'));
    menuBtnEl.addEventListener('click', ev => {
      ev.stopPropagation();
      toggleMenu();
    });

    barEl.append(cycleBtn, muteBtnEl, menuBtnEl);
    footEl.append(lampsEl, quotasEl, barEl);

    menuEl = el('div', '', 'saber-pet-menu');
    menuEl.setAttribute('role', 'menu');
    menuEl.setAttribute('aria-label', 'Saber 桌宠菜单');
    menuEl.hidden = true;

    stageEl.append(bubbleEl, figureEl, footEl, menuEl);
    rootHost.replaceChildren(stageEl);
    syncRootAttributes();

    // Hover state tracking (keeps hover bar & standalone X11 hit-rect seamless)
    rootHost.addEventListener('pointerenter', () => {
      hovering = true;
      syncRootAttributes();
      scheduleHitRect(true);
    });
    rootHost.addEventListener('pointerleave', () => {
      hovering = false;
      syncRootAttributes();
      scheduleHitRect();
    });

    // Canvas pointer interaction: standalone drag (>=5px) vs cute pat bounce
    canvasEl.addEventListener('pointerdown', ev => {
      if (ev.button !== 0) return;
      closeMenu();
      dragState = {
        pointerId: ev.pointerId,
        startX: ev.clientX,
        startY: ev.clientY,
        dragged: false,
      };
    });

    canvasEl.addEventListener('pointermove', ev => {
      if (!dragState || dragState.pointerId !== ev.pointerId || dragState.dragged) return;
      const dist = Math.hypot(ev.clientX - dragState.startX, ev.clientY - dragState.startY);
      if (dist >= 5) {
        dragState.dragged = true;
        if (standalone && typeof window.__AVALON_NATIVE__?.petStartDrag === 'function') {
          window.__AVALON_NATIVE__.petStartDrag();
        }
      }
    });

    const clearDrag = ev => {
      if (!dragState || dragState.pointerId !== ev.pointerId) return;
      const wasDragged = dragState.dragged;
      dragState = null;
      if (!wasDragged && ev.type === 'pointerup') {
        handlePat();
      }
    };
    canvasEl.addEventListener('pointerup', clearDrag);
    canvasEl.addEventListener('pointercancel', clearDrag);

    canvasEl.addEventListener('keydown', ev => {
      if (ev.key === 'Enter' || ev.key === ' ') {
        ev.preventDefault();
        handlePat();
      }
    });

    globalAbort = typeof AbortController === 'function' ? new AbortController() : null;
    const sig = globalAbort ? {signal: globalAbort.signal} : undefined;
    const passiveSig = globalAbort ? {passive: true, signal: globalAbort.signal} : {passive: true};

    // Global gentle gaze lean tracking (uses ResizeObserver-cached rect — zero per-move reflow)
    window.addEventListener('pointermove', ev => {
      if (!shouldRunLoop() || !canvasEl) return;
      const rect = cachedCanvasRect;
      if (!rect || !rect.width || !rect.height) return;
      const cx = rect.left + rect.width * 0.5;
      const cy = rect.top + rect.height * 0.45;
      gazeTarget.x = clamp((ev.clientX - cx) / 340, -1, 1);
      gazeTarget.y = clamp((ev.clientY - cy) / 340, -1, 1);
    }, passiveSig);

    document.documentElement.addEventListener('pointerleave', () => {
      gazeTarget.x = 0;
      gazeTarget.y = 0;
    }, sig);

    // Outside click & Escape close popover menu
    document.addEventListener('pointerdown', ev => {
      if (!menuOpen) return;
      if (!rootHost.contains(ev.target)) closeMenu();
    }, sig);
    document.addEventListener('keydown', ev => {
      if (ev.key === 'Escape' && menuOpen) {
        ev.preventDefault();
        closeMenu();
        menuBtnEl?.focus();
      }
    }, sig);

    // Suspend animation when tab/window hidden
    document.addEventListener('visibilitychange', () => {
      syncVisibility();
    }, sig);

    if (typeof reducedMotion.addEventListener === 'function') {
      reducedMotion.addEventListener('change', () => {
        if (reducedMotion.matches) {
          gazeTarget.x = 0;
          gazeTarget.y = 0;
          gazeCurrent.x = 0;
          gazeCurrent.y = 0;
          impulse = null;
          particles = [];
        }
        syncVisibility();
      }, sig);
    }

    window.addEventListener('avalon:assets-refreshed', () => {
      imageCache.clear();
      featherCacheKey = '';
      loadCurrentFormArt(false);
    }, sig);

    // Re-render on dark/light scheme switch (especially important under reduced motion)
    if (typeof MutationObserver === 'function') {
      themeObserver = new MutationObserver(() => {
        if (reducedMotion.matches && isEffectivelyVisible()) renderFrame(performance.now(), 0);
      });
      themeObserver.observe(document.documentElement, {
        attributes: true,
        attributeFilter: ['data-color-scheme'],
      });
    }

    // Gate rAF loop when pet is scrolled off-screen or hidden by ancestor
    if (!standalone && typeof IntersectionObserver === 'function') {
      intersectionObserver = new IntersectionObserver(entries => {
        const entry = entries[entries.length - 1];
        isIntersecting = Boolean(entry && entry.isIntersecting);
        syncVisibility();
      }, {threshold: 0.01});
      intersectionObserver.observe(rootHost);
    }

    // ResizeObserver for crisp DPR, cached gaze rect & standalone X11 hit-rect updates
    if (typeof ResizeObserver === 'function') {
      resizeObserver = new ResizeObserver(() => {
        syncCanvasSize();
        if (reducedMotion.matches && isEffectivelyVisible()) renderFrame(performance.now(), 0);
        scheduleHitRect();
      });
      resizeObserver.observe(stageEl);
      resizeObserver.observe(canvasEl);
      resizeObserver.observe(bubbleEl);
      resizeObserver.observe(lampsEl);
      resizeObserver.observe(quotasEl);
      resizeObserver.observe(barEl);
      resizeObserver.observe(menuEl);
    }

    window.addEventListener('resize', () => {
      syncCanvasSize();
      if (standalone) scheduleHitRect(true);
    }, passiveSig);

    // Load artwork, render initial widgets, start loop only when visible
    syncCanvasSize();
    syncStarlightPetRig();
    loadCurrentFormArt(false);
    renderLamps();
    renderQuotas();
    nextIdleMicroTs = performance.now() + 9000 + Math.random() * 5000;
    syncVisibility();
    scheduleHitRect(true);

    // Align standalone pet quiet preference with Tauri desktop-prefs.json
    invokeTauriPet('get_desktop_prefs').then(prefs => {
      if (prefs && typeof prefs.island_quiet_mode === 'boolean' && storageGet(STORAGE_KEYS.muted) === null) {
        muted = prefs.island_quiet_mode;
        syncMuteButton();
        syncRootAttributes();
      }
    });
  }

  function destroy() {
    stopLoop();
    if (starlightPetRig) {
      starlightPetRig.destroy();
      starlightPetRig = null;
    }
    clearTimeout(bubbleHideTimer);
    clearTimeout(bubbleClearTimer);
    clearTimeout(celebrateMoodTimer);
    if (hitRafId && typeof window.cancelAnimationFrame === 'function') {
      window.cancelAnimationFrame(hitRafId);
      hitRafId = 0;
    }
    if (resizeObserver) { resizeObserver.disconnect(); resizeObserver = null; }
    if (intersectionObserver) { intersectionObserver.disconnect(); intersectionObserver = null; }
    if (themeObserver) { themeObserver.disconnect(); themeObserver = null; }
    if (globalAbort) { globalAbort.abort(); globalAbort = null; }
    mounted = false;
  }

  window.avalonPet = {
    mount,
    destroy,
    setTelemetry,
    pulse,
    setForm,
    setVisible,
    isVisible,
    toggleVisible,
    setSanctuaryAutoHide,
    syncVisibility,
    configure,
    isRetired: () => retired && !standalone,
    getForm: () => formId,
    isMuted: () => muted,
    getCorner: () => corner,
    reportHitRect,
  };

  if (document.readyState === 'complete') {
    mount();
  } else {
    document.addEventListener('DOMContentLoaded', () => mount(), {once: true});
  }
})();
