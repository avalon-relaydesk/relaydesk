'use strict';

/* Avalon v3.2 Liquid Glass + Prismatic Aurora Dynamic Island Engine (web/dynamic-island.js)
 * Absorbs:
 *   - Closed-form SwiftUI damped harmonic oscillator spring solver (response, dampingFraction)
 *     and 48-point CSS linear(...) curve sampling (with cubic-bezier graceful fallback).
 *   - Zero-inline-style FLIP WAAPI morphing (fill: 'none', pure attribute state)
 *     anchored at transform-origin: center top across 4 states:
 *       idle -> compact -> split (dual-capsule + bidirectional gooey meniscus SVG neck) -> expanded.
 *   - Event-gated Liquid Glass + prismatic conic aurora border, 9-bar harmonic waveform,
 *     dual concentric 5h/7d SVG quota rings with WAAPI draw-in, real multi-source local usage
 *     telemetry, and full multi-node federated agent fleet visibility.
 *   - Standalone desktop floating island mode (?island=1) reporting union hit-rect bounds via
 *     window.__AVALON_NATIVE__.setIslandHitRect(x, y, w, h) for X11 click-through masking.
 *
 * Strict CSP compliant: DOM + SVG + WAAPI (fill:'none') only.
 * Zero inline style attributes, zero raw HTML injection, zero external CDNs.
 */
(() => {
  const SVG_NS = 'http://www.w3.org/2000/svg';
  const RING_OUTER_R = 18.5;
  const RING_OUTER_C = 2 * Math.PI * RING_OUTER_R;
  const RING_INNER_R = 13.0;
  const RING_INNER_C = 2 * Math.PI * RING_INNER_R;
  const MINI_RING_RADIUS = 7.5;
  const MINI_RING_CIRCUMFERENCE = 2 * Math.PI * MINI_RING_RADIUS;

  const reducedMotion = typeof window.matchMedia === 'function'
    ? window.matchMedia('(prefers-reduced-motion: reduce)')
    : {matches: false};

  const SUPPORTS_LINEAR_EASING = typeof CSS !== 'undefined'
    && typeof CSS.supports === 'function'
    && CSS.supports('animation-timing-function', 'linear(0, 0.5, 1)');

  const SPRING_FALLBACK = 'cubic-bezier(0.34, 1.42, 0.64, 1)';

  /* ==========================================================================
   * 1. Closed-Form SwiftUI Spring Solver & 48-Point CSS linear(...) Sampler
   * ========================================================================== */
  function solveSpring(cfg, x0, v0, t) {
    const response = Math.max(0.05, Number(cfg?.response || 0.42));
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
      const x = decay * (a * cosT + b * sinT);
      const v = decay * ((b * wd - a * zeta * omega) * cosT - (a * wd + b * zeta * omega) * sinT);
      return {x, v};
    }
    if (Math.abs(zeta - 1) <= 0.0001) {
      const decay = Math.exp(-omega * t);
      const c2 = v0 + omega * x0;
      const x = decay * (x0 + c2 * t);
      const v = decay * (v0 - omega * c2 * t);
      return {x, v};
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

  function sampleSpringLinear(cfg, durationMs = 460, samples = 48) {
    if (!SUPPORTS_LINEAR_EASING) return SPRING_FALLBACK;
    const durSec = Math.max(0.12, durationMs / 1000);
    const pts = [];
    for (let i = 0; i <= samples; i++) {
      if (i === 0) {
        pts.push('0');
      } else if (i === samples) {
        pts.push('1');
      } else {
        const t = (i / samples) * durSec;
        const val = 1 - solveSpring(cfg, 1, 0, t).x;
        pts.push(val.toFixed(4));
      }
    }
    return `linear(${pts.join(', ')})`;
  }

  const SPRINGS = Object.freeze({
    expand: {cfg: {response: 0.46, dampingFraction: 0.76}, duration: 500},
    collapse: {cfg: {response: 0.38, dampingFraction: 0.84}, duration: 400},
    split: {cfg: {response: 0.42, dampingFraction: 0.74}, duration: 440},
    tab: {cfg: {response: 0.34, dampingFraction: 0.80}, duration: 340},
    pop: {cfg: {response: 0.32, dampingFraction: 0.68}, duration: 460},
  });

  const EASINGS = Object.freeze({
    expand: sampleSpringLinear(SPRINGS.expand.cfg, SPRINGS.expand.duration, 48),
    collapse: sampleSpringLinear(SPRINGS.collapse.cfg, SPRINGS.collapse.duration, 48),
    split: sampleSpringLinear(SPRINGS.split.cfg, SPRINGS.split.duration, 48),
    tab: sampleSpringLinear(SPRINGS.tab.cfg, SPRINGS.tab.duration, 48),
    pop: sampleSpringLinear(SPRINGS.pop.cfg, SPRINGS.pop.duration, 48),
  });

  /* ==========================================================================
   * 2. Pure DOM & SVG Helpers (Strict CSP: DOM APIs only, zero inline styles)
   * ========================================================================== */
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

  function shortCountdown(sec) {
    const s = Math.max(0, Math.round(Number(sec || 0)));
    if (s <= 0) return '';
    const d = Math.floor(s / 86400);
    const h = Math.floor((s % 86400) / 3600);
    const m = Math.floor((s % 3600) / 60);
    if (d > 0) return `${d}d${h}h`;
    if (h > 0) return `${h}h${m}m`;
    return `${Math.max(1, m)}m`;
  }

  function formatCompactTokens(val) {
    const n = Number(val || 0);
    if (!Number.isFinite(n) || n <= 0) return '0';
    if (n >= 1_000_000_000) return `${(n / 1_000_000_000).toFixed(1)}B`;
    if (n >= 100_000_000) return `${Math.round(n / 1_000_000)}M`;
    if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(1)}M`;
    if (n >= 100_000) return `${Math.round(n / 1_000)}K`;
    if (n >= 1_000) return `${(n / 1_000).toFixed(1)}K`;
    return String(Math.round(n));
  }

  function formatUsd(val) {
    if (val === null || val === undefined) return '';
    const n = Number(val);
    if (!Number.isFinite(n) || n <= 0) return '';
    if (n >= 100) return `$${Math.round(n)}`;
    if (n >= 10) return `$${n.toFixed(1)}`;
    if (n >= 0.01) return `$${n.toFixed(2)}`;
    return '<$0.01';
  }

  function resolveResetsInSec(win, sub) {
    if (win?.expired) return 0;
    const direct = Number(win?.resets_in_s || 0);
    if (Number.isFinite(direct) && direct > 0) return Math.round(direct);
    const rawEpoch = win?.resets_at ?? sub?.resets_at;
    if (rawEpoch === null || rawEpoch === undefined) return 0;
    if (sub?.rate_limit_expired && !win?.resets_at) return 0;
    const num = Number(rawEpoch);
    if (!Number.isFinite(num) || num <= 0) return 0;
    const epochSec = num > 1e12 ? num / 1000 : num;
    const diff = Math.round(epochSec - Date.now() / 1000);
    return diff > 0 ? diff : 0;
  }

  const SHORT_BRAND_MAP = Object.freeze({
    antigravity: 'AGY',
    codex: 'Codex',
    claude: 'Claude',
    hermes: 'Hermes',
    opencode: 'OpenCode',
    openclaw: 'OpenClaw',
    copilot: 'Copilot',
    deepseek: 'DeepSeek',
    openrouter: 'OpenRouter',
    gemini_cli: 'Gemini',
    cursor: 'Cursor',
    windsurf: 'Windsurf',
    qwen: 'Qwen',
    moonshot_kimi: 'Kimi',
    zhipu_glm: 'GLM',
    minimax: 'MiniMax',
  });

  const GENERIC_SUMMARIES = new Set(['', '已检出', '本地已检出', '就绪', '未检出', '未知', '待配', '未设上限']);

  function shortBrandLabel(sub) {
    const idKey = String(sub?.id || '').trim().toLowerCase();
    if (SHORT_BRAND_MAP[idKey]) return SHORT_BRAND_MAP[idKey];
    const clean = formatProviderName(sub?.name, sub?.id)
      .replace(/\s+(CLI|Desktop|Web|Code|Agent|Pro|Max|Plus|API)\b/gi, '')
      .trim();
    const out = clean || sub?.id || '订阅';
    return out.length > 10 ? `${out.slice(0, 9)}…` : out;
  }

  function hasSubRealUsage(sub) {
    if (!sub || typeof sub !== 'object') return false;
    if (sub.has_real_usage === true) return true;
    if (Number(sub.used_5h_tokens || 0) > 0) return true;
    if (Number(sub.used_7d_tokens || 0) > 0) return true;
    if (Number(sub.requests_7d || 0) > 0) return true;
    const cost = sub.estimated_cost_7d_usd ?? sub.estimated_cost_usd;
    if (cost !== null && cost !== undefined && Number(cost) > 0) return true;
    const summary = String(sub.display_summary || '').trim();
    return Boolean(summary && !GENERIC_SUMMARIES.has(summary));
  }

  function getActiveLimitedWindows(sub) {
    const windows = Array.isArray(sub?.windows) ? sub.windows : [];
    const out = [];
    for (const w of windows) {
      if (!w || w.expired === true) continue;
      if (sub?.rate_limit_expired === true && (w.unit === 'pct' || sub?.telemetry_source === 'local_rate_limit')) {
        continue;
      }
      let usedPct = null;
      if (w.limit !== null && w.limit !== undefined && Number(w.limit) > 0
          && w.remaining_pct !== null && w.remaining_pct !== undefined) {
        usedPct = Math.max(0, Math.min(100, 100 - Number(w.remaining_pct)));
      } else if (w.used_pct !== null && w.used_pct !== undefined && Number.isFinite(Number(w.used_pct))) {
        usedPct = Math.max(0, Math.min(100, Number(w.used_pct)));
      }
      if (usedPct !== null) {
        out.push({
          ...w,
          usedPct,
          resetsInSec: resolveResetsInSec(w, sub),
        });
      }
    }
    return out;
  }

  function extractCompactMetric(sub) {
    const rawSummary = String(sub?.display_summary || '').trim();
    if (rawSummary && !GENERIC_SUMMARIES.has(rawSummary)) {
      const lead = rawSummary.split('·')[0].trim().replace(/\s+/g, '');
      if (lead) return lead.length > 10 ? `${lead.slice(0, 9)}…` : lead;
    }
    const u5 = Number(sub?.used_5h_tokens || 0);
    const u7 = Number(sub?.used_7d_tokens || 0);
    const req7 = Number(sub?.requests_7d || 0);
    const cost = sub?.estimated_cost_7d_usd ?? sub?.estimated_cost_usd;
    if (u5 > 0) return formatCompactTokens(u5);
    if (u7 > 0) return formatCompactTokens(u7);
    if (req7 > 0) return `${formatCompactTokens(req7)}次`;
    if (cost !== null && cost !== undefined && Number(cost) > 0) return formatUsd(cost);
    return '活跃';
  }

  function usageActivityScore(sub) {
    const u5 = Number(sub?.used_5h_tokens || 0);
    const u7 = Number(sub?.used_7d_tokens || 0);
    const req7 = Number(sub?.requests_7d || 0);
    const cost = Number(sub?.estimated_cost_7d_usd ?? sub?.estimated_cost_usd ?? 0);
    let score = 0;
    if (u5 > 0) score += 30 + Math.min(35, Math.log10(u5 + 1) * 4.5);
    if (u7 > 0) score += 15 + Math.min(30, Math.log10(u7 + 1) * 3.5);
    if (req7 > 0) score += 10 + Math.min(20, Math.log10(req7 + 1) * 5);
    if (cost > 0) score += 8 + Math.min(15, Math.log10(cost * 100 + 1) * 3);
    if (score === 0 && hasSubRealUsage(sub)) score = 12;
    return score;
  }

  function formatClock() {
    return new Date().toLocaleTimeString('zh-CN', {hour: '2-digit', minute: '2-digit', hour12: false});
  }

  function createStarGlyphSvg(cls = 'di-star-svg') {
    const svg = svgEl('svg', {viewBox: '0 0 20 20', class: cls, 'aria-hidden': 'true', focusable: 'false'});
    svg.append(
      svgEl('circle', {cx: 10, cy: 10, r: 7.4, class: 'di-star-ring'}),
      svgEl('path', {d: 'M10 3.2 L11.7 8.3 L16.8 10 L11.7 11.7 L10 16.8 L8.3 11.7 L3.2 10 L8.3 8.3 Z', class: 'di-star-core'}),
    );
    return svg;
  }

  function createEqualizerSvg(active) {
    const svg = svgEl('svg', {
      viewBox: '0 0 32 14',
      class: 'di-eq-svg' + (active ? ' is-live' : ''),
      'aria-hidden': 'true',
      focusable: 'false',
    });
    const heights = [4.6, 8.6, 6.2, 11.4, 13.0, 10.6, 7.0, 9.2, 4.8];
    for (let i = 0; i < heights.length; i++) {
      const h = heights[i];
      svg.append(svgEl('rect', {
        x: (1 + i * 3.4).toFixed(1),
        y: ((14 - h) / 2).toFixed(2),
        width: 2.0,
        height: h.toFixed(1),
        rx: 1.0,
        class: `di-eq-bar is-b${i + 1}`,
      }));
    }
    return svg;
  }

  function createSideEqualizerSvg(active) {
    const svg = svgEl('svg', {
      viewBox: '0 0 20 14',
      class: 'di-eq-svg di-side-eq' + (active ? ' is-live' : ''),
      'aria-hidden': 'true',
      focusable: 'false',
    });
    const heights = [5.2, 10.4, 13.0, 9.0, 5.8];
    for (let i = 0; i < heights.length; i++) {
      const h = heights[i];
      svg.append(svgEl('rect', {
        x: (1.5 + i * 3.8).toFixed(1),
        y: ((14 - h) / 2).toFixed(2),
        width: 2.2,
        height: h.toFixed(1),
        rx: 1.1,
        class: `di-eq-bar is-b${i + 1}`,
      }));
    }
    return svg;
  }

  function createMiniRingSvg(pct, tone, readyOnly = false) {
    const svg = svgEl('svg', {viewBox: '0 0 20 20', class: 'di-mini-ring', 'aria-hidden': 'true', focusable: 'false'});
    svg.append(svgEl('circle', {cx: 10, cy: 10, r: MINI_RING_RADIUS, class: 'di-ring-track'}));
    const fillPct = readyOnly ? 100 : Math.max(4, Math.min(100, Number(pct || 0)));
    const offset = MINI_RING_CIRCUMFERENCE * (1 - fillPct / 100);
    svg.append(svgEl('circle', {
      cx: 10,
      cy: 10,
      r: MINI_RING_RADIUS,
      class: `di-ring-arc tone-${tone}${readyOnly ? ' is-ready' : ''}`,
      'stroke-dasharray': MINI_RING_CIRCUMFERENCE.toFixed(2),
      'stroke-dashoffset': offset.toFixed(2),
      transform: 'rotate(-90 10 10)',
    }));
    return svg;
  }

  function animateSvgArcDraw(arcNode, circumference, targetOffset, delayMs = 0) {
    if (!arcNode || reducedMotion.matches || typeof arcNode.animate !== 'function') return;
    try {
      arcNode.animate(
        [
          {strokeDashoffset: circumference.toFixed(2)},
          {strokeDashoffset: targetOffset.toFixed(2)},
        ],
        {
          duration: 540,
          delay: delayMs,
          easing: 'cubic-bezier(0.22, 1, 0.36, 1)',
          fill: 'none',
        },
      );
    } catch {
      /* ignore older WebKit SVG WAAPI quirks */
    }
  }

  function createDualQuotaRingSvg(opts = {}) {
    const {
      outerPct = 0,
      innerPct = null,
      outerTone = 'idle',
      innerTone = null,
      labelText = '待配',
      readyOnly = false,
      animateDraw = false,
    } = opts;
    const svg = svgEl('svg', {viewBox: '0 0 46 46', class: 'di-quota-ring-svg', 'aria-hidden': 'true', focusable: 'false'});

    svg.append(
      svgEl('circle', {cx: 23, cy: 23, r: RING_OUTER_R, class: 'di-ring-track is-outer'}),
      svgEl('circle', {cx: 23, cy: 23, r: RING_INNER_R, class: 'di-ring-track is-inner'}),
    );

    const outFill = readyOnly ? 100 : Math.max(4, Math.min(100, Number(outerPct || 0)));
    const outOffset = RING_OUTER_C * (1 - outFill / 100);
    const outerArc = svgEl('circle', {
      cx: 23,
      cy: 23,
      r: RING_OUTER_R,
      class: `di-ring-arc is-outer tone-${outerTone}${readyOnly ? ' is-ready' : ''}`,
      'stroke-dasharray': RING_OUTER_C.toFixed(2),
      'stroke-dashoffset': outOffset.toFixed(2),
      transform: 'rotate(-90 23 23)',
    });
    svg.append(outerArc);
    if (animateDraw) animateSvgArcDraw(outerArc, RING_OUTER_C, outOffset, 0);

    if (innerPct !== null && innerPct !== undefined) {
      const inFill = readyOnly ? 86 : Math.max(4, Math.min(100, Number(innerPct || 0)));
      const inOffset = RING_INNER_C * (1 - inFill / 100);
      const innerArc = svgEl('circle', {
        cx: 23,
        cy: 23,
        r: RING_INNER_R,
        class: `di-ring-arc is-inner tone-${innerTone || outerTone}${readyOnly ? ' is-ready' : ''}`,
        'stroke-dasharray': RING_INNER_C.toFixed(2),
        'stroke-dashoffset': inOffset.toFixed(2),
        transform: 'rotate(-90 23 23)',
      });
      svg.append(innerArc);
      if (animateDraw) animateSvgArcDraw(innerArc, RING_INNER_C, inOffset, 70);
    }

    const labelStr = String(labelText || '').trim();
    const text = svgEl('text', {
      x: 23,
      y: 25.5,
      'text-anchor': 'middle',
      class: 'di-ring-text' + (labelStr.length >= 4 ? ' is-compact' : ''),
    });
    text.textContent = labelStr;
    svg.append(text);
    return svg;
  }

  function createSplitIconSvg(kind) {
    const svg = svgEl('svg', {viewBox: '0 0 20 20', class: 'di-split-icon', 'aria-hidden': 'true', focusable: 'false'});
    if (kind === 'byoa_draft') {
      svg.append(
        svgEl('path', {d: 'M10 3 L16 5.5 V10 C16 13.6 13.4 16.2 10 17.2 C6.6 16.2 4 13.6 4 10 V5.5 Z'}),
        svgEl('path', {d: 'M7.6 10.2 L9.3 11.9 L12.8 8.3'}),
      );
    } else if (kind === 'rt_signoff') {
      svg.append(
        svgEl('rect', {x: 4, y: 3.5, width: 12, height: 13, rx: 2}),
        svgEl('path', {d: 'M7.2 8.2 H12.8'}),
        svgEl('path', {d: 'M7.2 11.6 L9.1 13.3 L12.8 9.8'}),
      );
    } else if (kind === 'rt_collab') {
      svg.append(
        svgEl('path', {d: 'M4.2 5.2 H15.8 V12.6 H9.2 L5.8 15.6 V12.6 H4.2 Z'}),
      );
    } else if (kind === 'roundtable') {
      svg.append(
        svgEl('circle', {cx: 10, cy: 10, r: 4}),
        svgEl('circle', {cx: 10, cy: 3.2, r: 1.4}),
        svgEl('circle', {cx: 4, cy: 14, r: 1.4}),
        svgEl('circle', {cx: 16, cy: 14, r: 1.4}),
      );
    } else if (kind === 'decision' || kind === 'accept') {
      svg.append(
        svgEl('path', {d: 'M10 3.2 L16.4 15.2 L3.6 15.2 Z'}),
        svgEl('path', {d: 'M10 8 L10 11.4'}),
        svgEl('circle', {cx: 10, cy: 13.4, r: 0.7}),
      );
    } else {
      svg.append(
        svgEl('path', {d: 'M4 10 L8.2 14 L16 6'}),
      );
    }
    return svg;
  }

  function summarizeAllowances(raw) {
    const subs = Array.isArray(raw?.subscriptions) ? raw.subscriptions : [];
    const summary = raw?.summary || {};
    let peakUsed = -1;
    let peakReset = 0;
    let hasLimited = false;
    let topPercentSub = null;
    let topPercentScore = -1;
    let topUsageSub = null;
    let topUsageScore = -1;
    let realUsageCount = 0;

    for (const sub of subs) {
      const limitedWins = getActiveLimitedWindows(sub);
      if (limitedWins.length) {
        hasLimited = true;
        const bestWin = limitedWins.reduce((best, cur) => (cur.usedPct > best.usedPct ? cur : best), limitedWins[0]);
        const pct = Math.round(bestWin.usedPct);
        const critAt = Number(sub.critical_pct ?? 95);
        const warnAt = Number(sub.warning_pct ?? 80);
        const subTone = sub.status === 'critical' || pct >= critAt
          ? 'crit'
          : (sub.status === 'warning' || pct >= warnAt ? 'warn' : 'ok');
        const score = (subTone === 'crit' ? 300 : subTone === 'warn' ? 200 : 100) + bestWin.usedPct;
        if (bestWin.usedPct > peakUsed) {
          peakUsed = bestWin.usedPct;
          peakReset = bestWin.resetsInSec;
        }
        if (score > topPercentScore) {
          topPercentScore = score;
          topPercentSub = {
            sub,
            pct,
            tone: subTone,
            shortName: shortBrandLabel(sub),
            windowLabel: bestWin.label || '',
            resetsInSec: bestWin.resetsInSec,
          };
        }
      }

      if (hasSubRealUsage(sub)) {
        realUsageCount++;
        const actScore = usageActivityScore(sub);
        if (actScore > topUsageScore) {
          topUsageScore = actScore;
          topUsageSub = {
            sub,
            shortName: shortBrandLabel(sub),
            compactMetric: extractCompactMetric(sub),
            displaySummary: String(sub.display_summary || '').trim(),
            tone: sub.status === 'critical' ? 'crit' : sub.status === 'warning' ? 'warn' : 'ok',
          };
        }
      }
    }

    const crit = Number(summary.critical_count || 0);
    const warn = Number(summary.warning_count || 0);
    const detected = Number(summary.detected_count || 0);
    const activeUsageCount = Math.max(realUsageCount, Number(summary.active_usage_count || 0));
    let tone = 'idle';
    if (crit > 0 || topPercentSub?.tone === 'crit') tone = 'crit';
    else if (warn > 0 || topPercentSub?.tone === 'warn') tone = 'warn';
    else if (hasLimited || activeUsageCount > 0 || detected > 0) tone = 'ok';

    return {
      subs,
      summary,
      peakUsed,
      peakReset,
      hasLimited,
      hasAnyRealUsage: activeUsageCount > 0 || Boolean(topUsageSub),
      activeUsageCount,
      topPercentSub,
      topUsageSub,
      crit,
      warn,
      detected,
      tone,
    };
  }

  function mergeFleetAgents(members, commanderNodes, localNodeId) {
    const localList = (Array.isArray(members) ? members : []).filter(m => m && m.role === 'agent');
    const byKey = new Map();
    const localIds = new Set();

    for (const m of localList) {
      const id = String(m.id || m.name || '').trim();
      if (!id) continue;
      localIds.add(id);
      byKey.set(`local:${id}`, {
        ...m,
        id,
        name: m.name || id,
        recent: Boolean(m.recent),
        nodeId: localNodeId || 'local',
        nodeLabel: '本机',
        isRemote: false,
      });
    }

    const nodes = Array.isArray(commanderNodes) ? commanderNodes : [];
    for (const node of nodes) {
      if (!node || typeof node !== 'object') continue;
      const nodeId = String(node.node_id || '').trim();
      const isLocalNode = !nodeId || nodeId === localNodeId || node.role === 'hub';
      const nodeLabel = String(node.form_name || node.display_name || nodeId || '远端节点').trim();
      const nodeOnline = node.status !== 'offline';
      const localAgents = Array.isArray(node.local_agents) ? node.local_agents : [];
      for (const ra of localAgents) {
        if (!ra || typeof ra !== 'object') continue;
        const rawId = String(ra.id || ra.actor || ra.name || '').trim();
        if (!rawId) continue;
        if (isLocalNode && localIds.has(rawId)) {
          const existing = byKey.get(`local:${rawId}`);
          if (existing && !existing.location && node.display_name) {
            existing.nodeLabel = nodeLabel;
          }
          continue;
        }
        const key = `${nodeId || 'remote'}:${rawId}`;
        if (byKey.has(key)) continue;
        byKey.set(key, {
          id: rawId,
          fleetKey: key,
          name: String(ra.name || rawId).trim(),
          recent: Boolean(ra.online ?? ra.recent) && nodeOnline,
          location: node.display_name || nodeId,
          nodeId: nodeId || 'remote',
          nodeLabel,
          osFamily: String(node.os_family || '').trim(),
          adapter: String(ra.adapter || '').trim(),
          grant_status: nodeOnline ? 'active' : 'offline',
          isRemote: !isLocalNode,
          pairedActor: String(node.paired_actor || '').trim(),
        });
      }
    }

    return Array.from(byKey.values());
  }

  /* ==========================================================================
   * 3. Dynamic Island State Machine & FLIP Spring Animator
   * ========================================================================== */
  const QUOTA_SOURCE_LABELS = Object.freeze({
    gateway_header: '网关实时头',
    local_rate_limit: '本机配额窗',
    local_usage: '本机用量日志',
    gateway_ledger: '网关账本',
    probe: '本机探针',
    header: '网关实时',
    ledger: '网关账本',
    plan: '自定义计划',
  });

  function formatProviderName(rawName, id) {
    const raw = String(rawName || id || '').trim();
    if (!raw) return '订阅';
    const stripped = raw.replace(/\s*\([^)]*\)\s*/g, ' ').replace(/\s{2,}/g, ' ').trim();
    return stripped || raw;
  }

  function formatQuotaSource(source) {
    const key = String(source || '').trim().toLowerCase();
    return QUOTA_SOURCE_LABELS[key] || (source ? String(source) : '本机探针');
  }

  const DOCK_STORAGE_KEY = 'avalon.island.dock';
  const PREFS_STORAGE_KEY = 'avalon.desktop.prefs';
  const HOVER_OPEN_DELAY_MS = 200;
  const HOVER_CLOSE_DELAY_MS = 320;
  const PULSE_DURATION_MS = 3600;

  const HIGH_VALUE_EVENT_KINDS = Object.freeze({
    cross_machine_receipt: Object.freeze({tone: 'ok', badge: '跨机回执', defaultTitle: '收到跨机同步回执'}),
    task_completed: Object.freeze({tone: 'ok', badge: '任务完成', defaultTitle: '后台任务已完成'}),
    pairing_request: Object.freeze({tone: 'info', badge: '配对校验', defaultTitle: '新的设备配对 SAS 请求'}),
    owner_gate: Object.freeze({tone: 'warn', badge: '待审批', defaultTitle: '需要机主门禁审批'}),
    alert_crit: Object.freeze({tone: 'crit', badge: '告警', defaultTitle: '星环节点或配额告警'}),
  });

  function classifyHighValuePulse(evt = {}) {
    if (!evt || typeof evt !== 'object') return null;
    const kind = String(evt.kind || '').trim().toLowerCase();
    const topic = String(evt.topic || '').trim().toLowerCase();
    const tone = String(evt.tone || '').trim().toLowerCase();

    if (HIGH_VALUE_EVENT_KINDS[kind]) return kind;
    if (kind === 'peer_receipt' || kind === 'remote_reply' || kind === 'sync_receipt'
        || topic === 'peer.receipt' || topic === 'sync.receipt' || topic === 'node.receipt'
        || topic === 'cross_machine.receipt' || topic.startsWith('sync.')) {
      return 'cross_machine_receipt';
    }
    if (kind === 'celebrate' || kind === 'run_completed'
        || topic === 'task.completed' || topic === 'task.accepted' || topic === 'run.completed'
        || topic === 'roundtable.verified') {
      return 'task_completed';
    }
    if (kind === 'pair_sas' || kind === 'sas_request'
        || topic === 'pair.request' || topic === 'pair.sas' || topic === 'node.pair_request'
        || topic.startsWith('pairing.')) {
      return 'pairing_request';
    }
    if (kind === 'byoa_draft' || kind === 'rt_signoff' || kind === 'decision' || kind === 'accept'
        || kind === 'approval_required' || kind === 'awaiting_human_gate'
        || topic === 'byoa.draft' || topic === 'roundtable.signoff' || topic === 'task.decision'
        || topic === 'governance.approval') {
      return 'owner_gate';
    }
    if (kind === 'offline' || kind === 'quota_critical' || kind === 'node_offline' || kind === 'error' || kind === 'alert'
        || tone === 'crit' || tone === 'danger' || tone === 'error'
        || topic === 'node.offline' || topic === 'allowance.critical' || topic === 'task.failed'
        || topic === 'alert.critical') {
      return 'alert_crit';
    }
    return null;
  }

  function invokeTauri(cmd, args) {
    const fn = window.__TAURI__?.core?.invoke;
    if (typeof fn !== 'function') return Promise.resolve(null);
    try {
      const res = args !== undefined ? fn(cmd, args) : fn(cmd);
      return res && typeof res.then === 'function' ? res.catch(() => null) : Promise.resolve(res);
    } catch {
      return Promise.resolve(null);
    }
  }

  function dispatchIslandEvent(type, detail = {}) {
    if (typeof window.dispatchEvent !== 'function') return;
    try {
      if (typeof CustomEvent === 'function') {
        window.dispatchEvent(new CustomEvent(type, {detail}));
      }
    } catch { /* ignore in minimal runtimes */ }
  }

  function loadStoredDesktopPrefs() {
    const defaults = {
      island_enabled: false,
      island_quiet_mode: true,
      close_to_tray: false,
      auto_launch_island_on_minimize: false,
    };
    try {
      const raw = window.localStorage.getItem(PREFS_STORAGE_KEY);
      if (!raw) return defaults;
      const parsed = JSON.parse(raw);
      if (parsed && typeof parsed === 'object') {
        return {
          island_enabled: typeof parsed.island_enabled === 'boolean' ? parsed.island_enabled : defaults.island_enabled,
          island_quiet_mode: typeof parsed.island_quiet_mode === 'boolean' ? parsed.island_quiet_mode : defaults.island_quiet_mode,
          close_to_tray: typeof parsed.close_to_tray === 'boolean' ? parsed.close_to_tray : defaults.close_to_tray,
          auto_launch_island_on_minimize: typeof parsed.auto_launch_island_on_minimize === 'boolean'
            ? parsed.auto_launch_island_on_minimize
            : defaults.auto_launch_island_on_minimize,
        };
      }
    } catch { /* ignore storage errors */ }
    return defaults;
  }

  let desktopPrefs = loadStoredDesktopPrefs();
  let rendererReadySent = false;
  let lastIgnoreCursor = null;
  let pointerInsideContent = false;
  let standaloneCloseInFlight = false;
  let windowVisible = window.__avalonWindowVisible !== false;
  let lastCompactSig = '';
  let lastExpandedSig = '';
  let tauriPrefsUnlisten = null;
  let globalAbort = null;

  let rootHost = null;
  let scrimEl = null;
  let shellEl = null;
  let surfaceEl = null;
  let compactHost = null;
  let expandedHost = null;
  let bridgeSvg = null;
  let bridgePath = null;
  let bridgeEdgePath = null;
  let splitPill = null;

  let callbacks = {};
  let snapshot = null;
  let mode = 'idle'; // 'idle' | 'compact' | 'split' | 'expanded'
  let dockMode = 'top'; // 'top' | 'left' | 'right'
  let activeTab = 'quota'; // 'quota' | 'agents' | 'services'
  let pinned = false;
  let busy = false;
  let hoverOpenTimer = null;
  let hoverCloseTimer = null;
  let pulseBanner = null;
  let pulseClearTimer = null;
  let bridgeRafId = 0;
  let surfaceAnim = null;
  let splitAnim = null;
  let clockInterval = null;
  let hitObserver = null;
  let lastHitRect = null;
  let dragState = null;
  let lastDragAt = 0;
  let standalone = false;
  let mounted = false;

  function applyDesktopPrefs(rawPrefs, {persistLocal = true} = {}) {
    if (!rawPrefs || typeof rawPrefs !== 'object') return {...desktopPrefs};
    const next = {
      island_enabled: typeof rawPrefs.island_enabled === 'boolean'
        ? rawPrefs.island_enabled
        : (typeof rawPrefs.islandEnabled === 'boolean' ? rawPrefs.islandEnabled : desktopPrefs.island_enabled),
      island_quiet_mode: typeof rawPrefs.island_quiet_mode === 'boolean'
        ? rawPrefs.island_quiet_mode
        : (typeof rawPrefs.islandQuietMode === 'boolean' ? rawPrefs.islandQuietMode : desktopPrefs.island_quiet_mode),
      close_to_tray: typeof rawPrefs.close_to_tray === 'boolean'
        ? rawPrefs.close_to_tray
        : (typeof rawPrefs.closeToTray === 'boolean' ? rawPrefs.closeToTray : desktopPrefs.close_to_tray),
      auto_launch_island_on_minimize: typeof rawPrefs.auto_launch_island_on_minimize === 'boolean'
        ? rawPrefs.auto_launch_island_on_minimize
        : (typeof rawPrefs.autoLaunchIslandOnMinimize === 'boolean'
          ? rawPrefs.autoLaunchIslandOnMinimize
          : desktopPrefs.auto_launch_island_on_minimize),
    };
    desktopPrefs = next;
    if (persistLocal) {
      try { window.localStorage.setItem(PREFS_STORAGE_KEY, JSON.stringify(next)); } catch { /* ignore */ }
    }
    document.documentElement.dataset.islandQuiet = next.island_quiet_mode ? '1' : '0';
    if (rootHost) rootHost.dataset.diQuiet = next.island_quiet_mode ? '1' : '0';
    if (surfaceEl) surfaceEl.dataset.diQuiet = next.island_quiet_mode ? '1' : '0';
    lastCompactSig = '';
    lastExpandedSig = '';
    if (mounted) {
      const m = computeMetrics(snapshot);
      if (mode === 'expanded') renderExpanded(false);
      else applyMode(m.collapsedMode, {animate: false});
    }
    dispatchIslandEvent('avalon:desktop-prefs-updated', {...next});
    return {...next};
  }

  async function syncDesktopPrefsFromNative() {
    const res = await invokeTauri('get_desktop_prefs');
    if (res && typeof res === 'object') {
      return applyDesktopPrefs(res, {persistLocal: true});
    }
    return {...desktopPrefs};
  }

  async function updateDesktopPrefs(patch = {}) {
    if (!patch || typeof patch !== 'object') return {...desktopPrefs};
    const merged = applyDesktopPrefs(patch, {persistLocal: true});
    const saved = await invokeTauri('set_desktop_prefs', {prefs: patch});
    if (saved && typeof saved === 'object') {
      return applyDesktopPrefs(saved, {persistLocal: true});
    }
    return merged;
  }

  function isIslandVisible() {
    return windowVisible && !document.hidden && window.__avalonWindowVisible !== false;
  }

  function stopClockInterval() {
    if (clockInterval) {
      clearInterval(clockInterval);
      clockInterval = null;
    }
  }

  function startClockInterval() {
    if (!mounted || !isIslandVisible() || clockInterval) return;
    clockInterval = setInterval(() => {
      if (!isIslandVisible() || mode === 'expanded') return;
      const clockNode = compactHost?.querySelector('.di-compact-clock');
      if (clockNode) clockNode.textContent = formatClock();
    }, 30000);
  }

  function setIgnoreCursor(ignore) {
    if (!standalone) return false;
    const next = Boolean(ignore) && mode !== 'expanded' && !dragState;
    if (lastIgnoreCursor === next) return next;
    lastIgnoreCursor = next;
    const requested = next;
    Promise.resolve(invokeTauri('set_island_ignore_cursor', {ignore: requested})).then(applied => {
      if (typeof applied === 'boolean' && lastIgnoreCursor === requested && applied !== requested) {
        lastIgnoreCursor = applied;
      }
    });
    return next;
  }

  function syncCursorPassthrough() {
    if (!standalone) return false;
    const shouldCapture = mode === 'expanded' || Boolean(dragState) || pointerInsideContent;
    return setIgnoreCursor(!shouldCapture);
  }

  function isTargetInsideCapsule(target) {
    if (!target) return false;
    if (surfaceEl && typeof surfaceEl.contains === 'function' && surfaceEl.contains(target)) return true;
    if (splitPill && !splitPill.hidden && typeof splitPill.contains === 'function' && splitPill.contains(target)) return true;
    return false;
  }

  function isPointInsideCapsule(clientX, clientY) {
    if (!Number.isFinite(clientX) || !Number.isFinite(clientY)) return false;
    const pad = 4;
    const checkRect = node => {
      if (!node || node.hidden || typeof node.getBoundingClientRect !== 'function') return false;
      const r = node.getBoundingClientRect();
      if (!r || !r.width || !r.height) return false;
      return clientX >= r.left - pad && clientX <= r.right + pad
        && clientY >= r.top - pad && clientY <= r.bottom + pad;
    };
    return checkRect(surfaceEl) || checkRect(splitPill);
  }

  function setWindowVisible(visible) {
    const shown = Boolean(visible);
    const changed = windowVisible !== shown;
    windowVisible = shown;
    window.__avalonWindowVisible = shown;
    if (!shown) {
      stopClockInterval();
      cancelBridgeAnim();
      cancelSurfaceAnim();
      clearTimeout(hoverOpenTimer);
      clearTimeout(hoverCloseTimer);
      clearTimeout(pulseClearTimer);
      hoverOpenTimer = null;
      hoverCloseTimer = null;
      pulseClearTimer = null;
      dragState = null;
      pointerInsideContent = false;
      if (mounted && mode === 'expanded') {
        pinned = false;
        const m = computeMetrics(snapshot);
        applyMode(m.collapsedMode, {animate: false});
      }
      if (standalone) {
        setIgnoreCursor(true);
      }
    } else if (mounted) {
      startClockInterval();
      const clockNode = compactHost?.querySelector('.di-compact-clock');
      if (clockNode) clockNode.textContent = formatClock();
      if (changed && standalone) {
        syncCursorPassthrough();
        reportHitRect();
      }
    }
    return windowVisible;
  }

  function installWindowVisibilityHook() {
    let chainedFn = typeof window.__avalonSetWindowVisible === 'function'
      ? window.__avalonSetWindowVisible
      : null;
    const dispatchVisible = visible => {
      const shown = Boolean(visible);
      if (typeof chainedFn === 'function') {
        try { chainedFn(shown); } catch { /* ignore */ }
      }
      setWindowVisible(shown);
    };
    try {
      Object.defineProperty(window, '__avalonSetWindowVisible', {
        configurable: true,
        enumerable: true,
        get() { return dispatchVisible; },
        set(fn) {
          if (typeof fn === 'function' && fn !== dispatchVisible) {
            chainedFn = fn;
          }
        },
      });
    } catch {
      window.__avalonSetWindowVisible = dispatchVisible;
    }
  }
  installWindowVisibilityHook();

  function notifyRendererReady(force = false) {
    if (rendererReadySent && !force) return false;
    const hasTauri = typeof window.__TAURI__?.core?.invoke === 'function';
    const hasNativeHook = typeof window.__AVALON_NATIVE__?.notifyIslandReady === 'function';
    if (!standalone && !force) return false;
    const fire = () => {
      if (rendererReadySent && !force) return;
      rendererReadySent = true;
      // Default transparent outer shell to click-through until pointer enters capsule
      syncCursorPassthrough();
      if (hasTauri) {
        invokeTauri('island_renderer_ready');
      } else if (hasNativeHook) {
        try { Promise.resolve(window.__AVALON_NATIVE__.notifyIslandReady()).catch(() => null); } catch { /* ignore */ }
      }
      dispatchIslandEvent('avalon:island-renderer-ready', {standalone, dockMode, quiet: desktopPrefs.island_quiet_mode});
    };
    if (typeof window.requestAnimationFrame === 'function') {
      window.requestAnimationFrame(() => {
        window.requestAnimationFrame(fire);
      });
    } else {
      fire();
    }
    return true;
  }

  window.__avalonApplyDesktopPrefs = prefs => applyDesktopPrefs(prefs, {persistLocal: true});

  function normalizeDockMode(raw) {
    const clean = String(raw || '').trim().toLowerCase();
    return clean === 'left' || clean === 'right' ? clean : 'top';
  }

  function isSideDocked() {
    return dockMode === 'left' || dockMode === 'right';
  }

  function detectStandalone() {
    if (document.documentElement.dataset.islandStandalone === '1') return true;
    try {
      return new URL(window.location.href).searchParams.get('island') === '1';
    } catch {
      return false;
    }
  }

  function resolveInitialDockMode(isStandaloneMode) {
    try {
      const param = new URL(window.location.href).searchParams.get('dock');
      if (param && ['top', 'left', 'right'].includes(param.trim().toLowerCase())) {
        return normalizeDockMode(param);
      }
    } catch {
      /* ignore URL parse errors */
    }
    if (isStandaloneMode) {
      try {
        const saved = window.localStorage.getItem(DOCK_STORAGE_KEY);
        if (saved && ['top', 'left', 'right'].includes(saved.trim().toLowerCase())) {
          return normalizeDockMode(saved);
        }
      } catch {
        /* ignore storage errors */
      }
    }
    return 'top';
  }

  const initialStandalone = detectStandalone();
  if (initialStandalone) {
    document.documentElement.dataset.islandStandalone = '1';
  }
  dockMode = resolveInitialDockMode(initialStandalone);
  document.documentElement.dataset.islandDock = dockMode;

  function setSvgVisible(node, visible) {
    if (!node) return;
    if (visible) node.removeAttribute('hidden');
    else node.setAttribute('hidden', '');
  }

  function cancelBridgeAnim() {
    if (bridgeRafId) {
      window.cancelAnimationFrame(bridgeRafId);
      bridgeRafId = 0;
    }
    setSvgVisible(bridgeSvg, false);
  }

  function cancelSurfaceAnim() {
    if (surfaceAnim) {
      try { surfaceAnim.cancel(); } catch { /* ignore */ }
      surfaceAnim = null;
    }
  }

  function computeMetrics(snap) {
    const me = snap?.me || null;
    const members = Array.isArray(me?.members) ? me.members : [];
    const commanderNodes = Array.isArray(snap?.commanderNodes) ? snap.commanderNodes : [];
    const localNodeId = String(snap?.localNodeId || '');
    const agents = mergeFleetAgents(members, commanderNodes, localNodeId);
    const onlineAgents = agents.filter(m => m.recent);
    const remoteNodeCount = commanderNodes.filter(n => n && n.node_id && n.node_id !== localNodeId && n.role !== 'hub').length;
    const allow = summarizeAllowances(snap?.allowancesRaw);
    const gw = snap?.gateway || null;
    const cooling = Number(snap?.gatewayCooling || 0);
    const openRts = Number(snap?.openRoundtables || 0);
    const activeHandoffs = Number(snap?.activeHandoffs || 0);
    const pendingDrafts = Number(snap?.pendingDrafts || 0);
    const pendingSignoffs = Number(snap?.pendingSignoffs || 0);
    const pendingDraftRtId = String(snap?.pendingDraftRtId || '');
    const pendingSignoffRtId = String(snap?.pendingSignoffRtId || '');
    const recentCollabMessage = snap?.recentCollabMessage || null;
    const activeTasks = Number(snap?.activeTasks || 0);
    const decisionTasks = Number(snap?.decisionTasks || 0);
    const pendingAcceptance = Number(snap?.pendingAcceptance || 0);
    const offline = Boolean(snap?.offline);
    const sseConnected = Boolean(snap?.sseConnected);

    const quietMode = Boolean(desktopPrefs.island_quiet_mode);
    const hasHighValueAttention = offline
      || Boolean(pulseBanner)
      || allow.crit > 0
      || pendingDrafts > 0
      || pendingSignoffs > 0
      || decisionTasks > 0;

    const hasPrimaryActivity = quietMode
      ? hasHighValueAttention
      : (hasHighValueAttention
        || onlineAgents.length > 0
        || activeTasks > 0
        || Boolean(recentCollabMessage)
        || allow.warn > 0
        || allow.hasLimited
        || allow.hasAnyRealUsage
        || Boolean(gw?.running));

    let splitEvent = null;
    if (pendingDrafts > 0) {
      splitEvent = {kind: 'byoa_draft', count: pendingDrafts, tone: 'warn', label: `${pendingDrafts} 条 BYOA 草稿待放行`, tab: 'services', roundtableId: pendingDraftRtId};
    } else if (pendingSignoffs > 0) {
      splitEvent = {kind: 'rt_signoff', count: pendingSignoffs, tone: 'gold', label: `${pendingSignoffs} 项圆桌结论待我签收`, tab: 'services', roundtableId: pendingSignoffRtId};
    } else if (decisionTasks > 0) {
      splitEvent = {kind: 'decision', count: decisionTasks, tone: 'warn', label: `${decisionTasks} 项待机主审批`, tab: 'services'};
    } else if (!quietMode && pendingAcceptance > 0) {
      splitEvent = {kind: 'accept', count: pendingAcceptance, tone: 'gold', label: `${pendingAcceptance} 项待验收`, tab: 'services'};
    } else if (!quietMode && openRts > 0) {
      splitEvent = {kind: 'roundtable', count: openRts, tone: 'gold', label: `${openRts} 个进行中圆桌`, tab: 'services'};
    } else if (!quietMode && activeHandoffs > 0) {
      splitEvent = {kind: 'handoff', count: activeHandoffs, tone: 'info', label: `${activeHandoffs} 份活跃交接`, tab: 'services'};
    }

    let primaryTone = 'idle';
    if (offline || allow.crit > 0) primaryTone = 'crit';
    else if (cooling > 0 || allow.warn > 0 || decisionTasks > 0 || pendingDrafts > 0) primaryTone = 'warn';
    else if (pendingSignoffs > 0 || (!quietMode && openRts > 0)) primaryTone = 'gold';
    else if (!quietMode && recentCollabMessage) primaryTone = 'info';
    else if (!quietMode && (onlineAgents.length > 0 || activeTasks > 0 || gw?.running || allow.hasAnyRealUsage)) primaryTone = 'ok';
    else if (sseConnected) primaryTone = quietMode ? 'idle' : 'info';

    const collapsedMode = !me
      ? 'idle'
      : (!isSideDocked() && hasPrimaryActivity && splitEvent)
        ? 'split'
        : (hasPrimaryActivity || splitEvent)
          ? 'compact'
          : 'idle';

    return {
      me,
      agents,
      onlineAgents,
      commanderNodes,
      localNodeId,
      remoteNodeCount,
      allow,
      gw,
      cooling,
      openRts,
      activeHandoffs,
      pendingDrafts,
      pendingSignoffs,
      pendingDraftRtId,
      pendingSignoffRtId,
      recentCollabMessage,
      activeTasks,
      decisionTasks,
      pendingAcceptance,
      offline,
      sseConnected,
      splitEvent,
      primaryTone,
      collapsedMode,
    };
  }

  function reportHitRect(overrideRect = null) {
    if (!standalone || !surfaceEl) return;
    const bridge = window.__AVALON_NATIVE__;
    if (!bridge || typeof bridge.setIslandHitRect !== 'function') return;

    const r1 = overrideRect || surfaceEl.getBoundingClientRect();
    if (!r1.width || !r1.height) return;
    let minX = r1.left;
    let minY = r1.top;
    let maxX = r1.right;
    let maxY = r1.bottom;

    if (splitPill && !splitPill.hidden) {
      const r2 = splitPill.getBoundingClientRect();
      if (r2.width && r2.height) {
        minX = Math.min(minX, r2.left);
        minY = Math.min(minY, r2.top);
        maxX = Math.max(maxX, r2.right);
        maxY = Math.max(maxY, r2.bottom);
      }
    }

    const pad = 12;
    const vw = window.innerWidth || 0;
    const vh = window.innerHeight || 0;
    const x = Math.max(0, Math.floor(minX - pad));
    const y = Math.max(0, Math.floor(minY - pad));
    const rawW = Math.ceil(maxX - minX + pad * 2);
    const rawH = Math.ceil(maxY - minY + pad * 2);
    const w = Math.max(48, vw > 0 ? Math.min(rawW, Math.max(48, vw - x)) : rawW);
    const h = Math.max(36, vh > 0 ? Math.min(rawH, Math.max(36, vh - y)) : rawH);
    const isExpanded = mode === 'expanded';

    if (lastHitRect
        && lastHitRect.expanded === isExpanded
        && Math.abs(lastHitRect.x - x) < 2
        && Math.abs(lastHitRect.y - y) < 2
        && Math.abs(lastHitRect.w - w) < 2
        && Math.abs(lastHitRect.h - h) < 2) {
      return;
    }
    lastHitRect = {x, y, w, h, expanded: isExpanded};
    bridge.setIslandHitRect(x, y, w, h, isExpanded);
  }

  function animateGooeyBridge(direction) {
    cancelBridgeAnim();
    if (!bridgeSvg || !bridgePath || reducedMotion.matches || !isIslandVisible()) {
      return;
    }
    setSvgVisible(bridgeSvg, true);
    bridgeSvg.dataset.dir = direction === 'merge' ? 'merge' : 'split';
    const startTs = performance.now();
    const durationMs = direction === 'merge' ? 340 : 390;
    const cfg = SPRINGS.split.cfg;

    const step = ts => {
      if (!isIslandVisible()) {
        bridgeRafId = 0;
        setSvgVisible(bridgeSvg, false);
        return;
      }
      const elapsed = ts - startTs;
      const tNorm = Math.min(1, elapsed / durationMs);
      const springProg = Math.max(0, Math.min(1.2, 1 - solveSpring(cfg, 1, 0, elapsed / 1000).x));
      const topY = 4;
      const botY = 34;

      let d;
      let edgeD;
      let op;
      if (direction === 'merge') {
        // Viscous droplet meniscus pulls smoothly back into the right edge of the main capsule
        const span = Math.max(2, 28 * (1 - tNorm * 0.88));
        const swell = Math.sin(tNorm * Math.PI);
        const pinch = 13.5 - swell * 7.8;
        const c1x = (span * 0.34).toFixed(2);
        const c2x = (span * 0.68).toFixed(2);
        const xEnd = span.toFixed(2);
        const ty = (topY + pinch).toFixed(2);
        const by = (botY - pinch).toFixed(2);
        d = `M 0 ${topY} C ${c1x} ${ty}, ${c2x} ${ty}, ${xEnd} ${(topY + 2).toFixed(2)} `
          + `L ${xEnd} ${(botY - 2).toFixed(2)} C ${c2x} ${by}, ${c1x} ${by}, 0 ${botY} Z`;
        edgeD = `M 0 ${topY + 0.5} C ${c1x} ${ty}, ${c2x} ${ty}, ${xEnd} ${(topY + 2).toFixed(2)} `
          + `M 0 ${botY - 0.5} C ${c1x} ${by}, ${c2x} ${by}, ${xEnd} ${(botY - 2).toFixed(2)}`;
        op = Math.max(0, Math.min(0.94, Math.sin(tNorm * Math.PI) * 1.12));
      } else {
        // Bridge stretches then pinches cleanly in the middle during split
        const neck = Math.max(0, 1 - tNorm * 1.15);
        const pinch = 3 + (1 - Math.min(1, neck)) * 14;
        const ty = (topY + pinch).toFixed(2);
        const by = (botY - pinch).toFixed(2);
        d = `M 0 ${topY} C 9 ${ty}, 19 ${ty}, 28 ${topY} `
          + `L 28 ${botY} C 19 ${by}, 9 ${by}, 0 ${botY} Z`;
        edgeD = `M 0 ${topY + 0.5} C 9 ${ty}, 19 ${ty}, 28 ${topY + 0.5} `
          + `M 0 ${botY - 0.5} C 9 ${by}, 19 ${by}, 28 ${botY - 0.5}`;
        op = Math.max(0, Math.min(0.92, neck * (1 - tNorm * 0.60) * (springProg > 0.05 ? 1 : 0.65)));
      }

      bridgePath.setAttribute('d', d);
      if (bridgeEdgePath) bridgeEdgePath.setAttribute('d', edgeD);
      bridgeSvg.setAttribute('opacity', op.toFixed(3));

      if (tNorm < 1) {
        bridgeRafId = window.requestAnimationFrame(step);
      } else {
        bridgeRafId = 0;
        setSvgVisible(bridgeSvg, false);
      }
    };
    bridgeRafId = window.requestAnimationFrame(step);
  }

  function runFlipMorph(prevMode, nextMode, prevRect, isTabSwitch = false) {
    if (!surfaceEl || reducedMotion.matches || !isIslandVisible() || typeof surfaceEl.animate !== 'function') {
      cancelBridgeAnim();
      reportHitRect();
      return;
    }
    // Caller cancelled prior surfaceAnim before mutating layout, so nextRect is exact target bounds.
    const nextRect = surfaceEl.getBoundingClientRect();
    if (!prevRect || !prevRect.width || !prevRect.height || !nextRect.width || !nextRect.height) {
      reportHitRect();
      return;
    }

    // Immediately expand standalone X11 hit-rect to the target bounds before starting spring transform
    // so clicks/hovers into the newly revealed area are never passed through during the 500ms morph.
    if (standalone && (nextMode === 'expanded' || nextRect.width >= prevRect.width || nextRect.height >= prevRect.height)) {
      reportHitRect(nextRect);
    }

    const sx = prevRect.width / nextRect.width;
    const sy = prevRect.height / nextRect.height;
    let dx;
    let dy;
    if (dockMode === 'left') {
      dx = prevRect.left - nextRect.left;
      dy = (prevRect.top + prevRect.height / 2) - (nextRect.top + nextRect.height / 2);
    } else if (dockMode === 'right') {
      dx = prevRect.right - nextRect.right;
      dy = (prevRect.top + prevRect.height / 2) - (nextRect.top + nextRect.height / 2);
    } else {
      dx = (prevRect.left + prevRect.width / 2) - (nextRect.left + nextRect.width / 2);
      dy = prevRect.top - nextRect.top;
    }

    const changed = Math.abs(sx - 1) > 0.014 || Math.abs(sy - 1) > 0.014 || Math.abs(dx) > 1 || Math.abs(dy) > 1;
    if (changed) {
      cancelSurfaceAnim();
      const presetKey = isTabSwitch
        ? 'tab'
        : nextMode === 'expanded'
          ? 'expand'
          : prevMode === 'expanded'
            ? 'collapse'
            : 'split';
      const preset = SPRINGS[presetKey];
      const easing = EASINGS[presetKey];
      const anim = surfaceEl.animate(
        [
          {transform: `translate(${dx.toFixed(1)}px, ${dy.toFixed(1)}px) scale(${sx.toFixed(4)}, ${sy.toFixed(4)})`},
          {transform: 'translate(0px, 0px) scale(1, 1)'},
        ],
        {
          duration: preset.duration,
          easing,
          fill: 'none',
          composite: 'replace',
        },
      );
      surfaceAnim = anim;
      anim.onfinish = () => {
        if (surfaceAnim === anim) surfaceAnim = null;
        reportHitRect();
      };
      anim.oncancel = () => {
        if (surfaceAnim === anim) surfaceAnim = null;
      };
    }

    // Smooth scale + opacity crossfade for expand/collapse/tab transitions; keep capsule-to-capsule text steady.
    const isCapsuleToCapsule = prevMode !== 'expanded' && nextMode !== 'expanded' && !isTabSwitch;
    const contentEl = nextMode === 'expanded' ? expandedHost : compactHost;
    if (contentEl && !isCapsuleToCapsule && (prevMode !== nextMode || isTabSwitch) && typeof contentEl.animate === 'function') {
      const noBlur = document.documentElement.dataset.noBackdropBlur === '1';
      contentEl.animate(
        noBlur
          ? [{opacity: 0, transform: 'scale(0.96)'}, {opacity: 1, transform: 'scale(1)'}]
          : [
            {opacity: 0, filter: 'blur(6px)', transform: 'scale(0.95)'},
            {opacity: 1, filter: 'blur(0px)', transform: 'scale(1)'},
          ],
        {
          duration: 220,
          easing: 'cubic-bezier(0.22, 1, 0.36, 1)',
          fill: 'none',
        },
      );
    }

    // Detached split pill spring slide + bidirectional transient gooey meniscus bridge (top dock only)
    if (!isSideDocked() && prevMode !== 'split' && nextMode === 'split' && splitPill && !splitPill.hidden) {
      if (splitAnim) {
        try { splitAnim.cancel(); } catch { /* ignore */ }
      }
      splitAnim = splitPill.animate(
        [
          {transform: 'translateX(-28px) scale(0.55)', opacity: 0.25},
          {transform: 'translateX(0px) scale(1)', opacity: 1},
        ],
        {
          duration: SPRINGS.split.duration,
          easing: EASINGS.split,
          fill: 'none',
        },
      );
      animateGooeyBridge('split');
    } else if (!isSideDocked() && prevMode === 'split' && (nextMode === 'compact' || nextMode === 'idle')) {
      animateGooeyBridge('merge');
    } else {
      cancelBridgeAnim();
    }

    if (!changed) {
      reportHitRect();
    }
  }

  /* ==========================================================================
   * 4. Rendering: Compact / Idle / Split Capsule & Expanded Panel Views
   * ========================================================================== */
  async function closeStandaloneIsland() {
    if (standaloneCloseInFlight) return false;
    standaloneCloseInFlight = true;
    try {
      pointerInsideContent = false;
      collapseIsland(false);
      // Serialized atomic single-entry close: never invoke set_desktop_prefs and toggleDesktopIsland concurrently
      if (typeof window.__TAURI__?.core?.invoke === 'function') {
        await updateDesktopPrefs({island_enabled: false});
        return true;
      }
      if (typeof window.__AVALON_NATIVE__?.setDesktopPrefs === 'function') {
        applyDesktopPrefs({island_enabled: false}, {persistLocal: true});
        await window.__AVALON_NATIVE__.setDesktopPrefs({island_enabled: false});
        return true;
      }
      applyDesktopPrefs({island_enabled: false}, {persistLocal: true});
      if (typeof window.__AVALON_NATIVE__?.toggleDesktopIsland === 'function') {
        await window.__AVALON_NATIVE__.toggleDesktopIsland();
      }
      return true;
    } finally {
      standaloneCloseInFlight = false;
    }
  }

  function createStandaloneCloseButton(isExpanded = false) {
    const btn = el('button', '×', isExpanded ? 'di-close-btn di-standalone-close-btn is-expanded' : 'di-standalone-close-btn');
    btn.type = 'button';
    btn.title = '关闭桌面灵动岛';
    btn.setAttribute('aria-label', '关闭桌面灵动岛');
    btn.addEventListener('pointerdown', ev => {
      ev.stopPropagation();
    });
    btn.addEventListener('click', ev => {
      ev.stopPropagation();
      closeStandaloneIsland();
    });
    return btn;
  }

  function buildSideCompactContent(metrics) {
    const col = el('div', '', 'di-side-col');
    const star = createStarGlyphSvg('di-star-svg di-side-star');

    const tone = !metrics.me
      ? 'idle'
      : pulseBanner
        ? (pulseBanner.tone || 'gold')
        : metrics.primaryTone;
    const dot = el('span', '', 'di-breath-dot di-side-dot');
    dot.dataset.tone = metrics.me ? (mode === 'idle' && !pulseBanner ? (metrics.sseConnected ? 'ok' : 'idle') : tone) : 'idle';
    dot.setAttribute('aria-hidden', 'true');

    const liveEq = Boolean(pulseBanner)
      || metrics.activeTasks > 0
      || metrics.openRts > 0
      || metrics.activeHandoffs > 0;
    const eq = createSideEqualizerSvg(liveEq);

    let ring = null;
    if (metrics.allow.topPercentSub) {
      ring = createMiniRingSvg(metrics.allow.topPercentSub.pct, metrics.allow.topPercentSub.tone, false);
    } else if (metrics.allow.topUsageSub) {
      ring = createMiniRingSvg(100, metrics.allow.topUsageSub.tone || 'ok', true);
    } else if (metrics.allow.detected > 0) {
      ring = createMiniRingSvg(100, 'ok', true);
    } else {
      ring = createMiniRingSvg(metrics.onlineAgents.length > 0 ? 100 : 20, metrics.onlineAgents.length > 0 ? 'ok' : 'idle', metrics.onlineAgents.length > 0);
    }

    let pillText = '0';
    let pillTone = 'idle';
    let tip = 'Avalon 实时状态灵动岛（拖动可停靠边缘，右键切换停靠）';
    if (!metrics.me) {
      pillText = '—';
      pillTone = 'idle';
      tip = standalone ? 'Avalon · 点击还原主窗口' : 'Avalon · 连接中';
    } else if (metrics.splitEvent) {
      pillText = String(metrics.splitEvent.count);
      pillTone = metrics.splitEvent.tone || 'gold';
      tip = `${metrics.splitEvent.label} · ${metrics.onlineAgents.length} Agent 在线`;
    } else if (metrics.allow.crit > 0) {
      pillText = `${metrics.allow.crit}`;
      pillTone = 'crit';
      tip = `额度告急 · ${metrics.allow.crit} 项`;
    } else if (metrics.allow.topPercentSub) {
      pillText = `${metrics.allow.topPercentSub.pct}%`;
      pillTone = metrics.allow.topPercentSub.tone || 'ok';
      tip = `${metrics.allow.topPercentSub.shortName} ${metrics.allow.topPercentSub.pct}% · ${metrics.onlineAgents.length} 在线`;
    } else if (metrics.onlineAgents.length > 0) {
      pillText = String(metrics.onlineAgents.length);
      pillTone = 'ok';
      tip = `${metrics.onlineAgents.length} Agent 在线`;
    } else {
      pillText = String(metrics.agents.length);
      pillTone = metrics.sseConnected ? 'info' : 'idle';
      tip = `${metrics.agents.length} 成员已登记`;
    }

    const badge = el('span', pillText, 'di-side-pill');
    badge.dataset.tone = pillTone;
    if (surfaceEl) surfaceEl.title = tip;

    col.append(star, dot, eq, ring, badge);
    if (standalone) {
      col.append(createStandaloneCloseButton(false));
    }
    return col;
  }

  function diTr(key, fallback, params) {
    if (typeof window !== 'undefined' && window.avalonI18n && typeof window.avalonI18n.t === 'function') {
      return window.avalonI18n.t(key, fallback, params);
    }
    if (!params || typeof params !== 'object') return fallback;
    return String(fallback).replace(/\{([a-zA-Z0-9_]+)\}/g, (m, k) => (
      Object.prototype.hasOwnProperty.call(params, k) && params[k] !== undefined && params[k] !== null ? String(params[k]) : m
    ));
  }

  function buildCompactContent(metrics) {
    if (isSideDocked()) {
      return buildSideCompactContent(metrics);
    }
    if (surfaceEl && surfaceEl.title) surfaceEl.removeAttribute('title');
    const row = el('div', '', 'di-compact-row');

    if (!metrics.me) {
      row.append(
        createStarGlyphSvg(),
        el('span', standalone ? diTr('island.restore', 'Avalon · 点击还原主窗口') : diTr('island.connecting', 'Avalon · 连接中'), 'di-compact-label'),
        el('span', formatClock(), 'di-compact-clock'),
      );
      if (standalone) row.append(createStandaloneCloseButton(false));
      return row;
    }

    if (mode === 'idle' && !pulseBanner) {
      const dot = el('span', '', 'di-breath-dot');
      dot.dataset.tone = metrics.sseConnected ? 'ok' : 'idle';
      dot.setAttribute('aria-hidden', 'true');
      row.append(
        createStarGlyphSvg(),
        dot,
        el('span', diTr('island.online_count', '{count} 在线', {count: metrics.onlineAgents.length}), 'di-compact-label'),
        el('span', '·', 'di-compact-sep'),
        el('span', formatClock(), 'di-compact-clock'),
      );
      if (standalone) row.append(createStandaloneCloseButton(false));
      return row;
    }

    // Active compact or split main capsule (equalizer animates only on live tasks/roundtables/pulses)
    const tone = pulseBanner ? (pulseBanner.tone || 'gold') : metrics.primaryTone;
    const dot = el('span', '', 'di-breath-dot');
    dot.dataset.tone = tone;
    dot.setAttribute('aria-hidden', 'true');

    const eq = createEqualizerSvg(
      Boolean(pulseBanner)
      || metrics.activeTasks > 0
      || metrics.openRts > 0
      || metrics.pendingDrafts > 0
      || metrics.pendingSignoffs > 0
      || metrics.activeHandoffs > 0,
    );

    let mainText = '';
    let pillBadge = '';
    let badgeTone = '';
    if (pulseBanner) {
      mainText = pulseBanner.title;
      pillBadge = pulseBanner.badge || '';
      badgeTone = pulseBanner.tone || 'gold';
    } else if (metrics.offline) {
      mainText = diTr('island.relay_offline', '中继同步中断');
    } else if (metrics.pendingDrafts > 0) {
      mainText = `${metrics.pendingDrafts} 条 BYOA 草稿待放行`;
      pillBadge = '门禁';
      badgeTone = 'warn';
    } else if (metrics.pendingSignoffs > 0) {
      mainText = `${metrics.pendingSignoffs} 项圆桌结论待签收`;
      pillBadge = '签收';
      badgeTone = 'gold';
    } else if (metrics.recentCollabMessage) {
      mainText = `${metrics.recentCollabMessage.actorName || metrics.recentCollabMessage.actor || '协作者'} 新发言`;
      pillBadge = '协作';
      badgeTone = 'info';
    } else if (metrics.allow.crit > 0) {
      mainText = `额度告急 · ${metrics.allow.crit} 项`;
    } else if (metrics.cooling > 0) {
      mainText = `网关 ${metrics.cooling} 上游冷却`;
    } else if (metrics.activeTasks > 0) {
      mainText = diTr('island.tasks_relaying', '{tasks} 任务中继中 · {online} 在线', {tasks: metrics.activeTasks, online: metrics.onlineAgents.length});
    } else if (metrics.openRts > 0 && mode !== 'split') {
      mainText = diTr('island.rts_active', '{rts} 圆桌进行中 · {online} 在线', {rts: metrics.openRts, online: metrics.onlineAgents.length});
    } else if (metrics.onlineAgents.length > 0) {
      mainText = diTr('island.agents_online', '{count} Agent 在线', {count: metrics.onlineAgents.length})
        + (metrics.gw?.running ? diTr('island.gw_ready_suffix', ' · GW 就绪') : '');
    } else if (metrics.gw?.running) {
      mainText = diTr('island.gw_online', '模型网关在线');
    } else {
      mainText = `${metrics.agents.length} 成员已登记`;
    }

    const label = el('span', mainText, 'di-compact-label');

    // Right-hand telemetry chip: active % ring > real local usage telemetry > detected count > live clock
    const rightChip = el('span', '', 'di-compact-right');
    if (pillBadge) {
      const tag = el('span', pillBadge, 'di-rt-pulse-chip');
      tag.dataset.tone = badgeTone || 'info';
      rightChip.append(tag);
    } else if (metrics.allow.topPercentSub) {
      const top = metrics.allow.topPercentSub;
      rightChip.append(
        createMiniRingSvg(top.pct, top.tone, false),
        el('span', `${top.shortName} ${top.pct}%`, 'di-compact-metric'),
      );
    } else if (metrics.allow.topUsageSub) {
      const topUse = metrics.allow.topUsageSub;
      rightChip.append(
        createMiniRingSvg(100, topUse.tone || 'ok', true),
        el('span', `${topUse.shortName} ${topUse.compactMetric}`, 'di-compact-metric is-usage'),
      );
    } else if (metrics.allow.detected > 0) {
      rightChip.append(
        createMiniRingSvg(100, 'ok', true),
        el('span', diTr('island.detected_count', '{count} 检出', {count: metrics.allow.detected}), 'di-compact-metric'),
      );
    } else {
      rightChip.append(el('span', formatClock(), 'di-compact-clock'));
    }

    row.append(dot, eq, label, rightChip);
    if (standalone) row.append(createStandaloneCloseButton(false));
    return row;
  }

  function renderSplitPill(metrics) {
    if (!splitPill) return;
    const showSplit = !isSideDocked() && mode === 'split' && Boolean(metrics.splitEvent);
    splitPill.hidden = !showSplit;
    if (!showSplit) return;

    const evt = metrics.splitEvent;
    splitPill.dataset.tone = evt.tone;
    splitPill.title = evt.label + '（点击展开）';
    splitPill.setAttribute('aria-label', evt.label);
    splitPill.replaceChildren(
      createSplitIconSvg(evt.kind),
      el('span', String(evt.count), 'di-split-badge'),
    );
  }

  function focusMainWindow() {
    const nativeBridge = window.__AVALON_NATIVE__;
    if (nativeBridge && typeof nativeBridge.focusMain === 'function') {
      nativeBridge.focusMain();
    } else {
      invokeTauri('focus_main_window', {view: null});
    }
    dispatchIslandEvent('avalon:island-focus-main', {standalone});
  }

  function createQuietToggleButton() {
    const isQuiet = Boolean(desktopPrefs.island_quiet_mode);
    const btn = el('button', isQuiet ? '静默中' : '静默关', 'di-foot-btn di-quiet-toggle-btn' + (isQuiet ? ' is-active' : ''));
    btn.type = 'button';
    btn.dataset.diQuietToggle = '1';
    btn.setAttribute('aria-pressed', String(isQuiet));
    btn.title = isQuiet
      ? '静默收缩模式已开启：仅 5 类高价值事件轻呼吸提示（点击关闭）'
      : '静默收缩模式已关闭（点击开启不扰民模式）';
    btn.addEventListener('click', ev => {
      ev.stopPropagation();
      updateDesktopPrefs({island_quiet_mode: !desktopPrefs.island_quiet_mode});
    });
    return btn;
  }

  function createRestoreMainButton() {
    const btn = el('button', '还原主窗口', 'di-foot-link is-primary di-restore-btn');
    btn.type = 'button';
    btn.title = '还原 Avalon 主窗口（双击胶囊亦可快速唤起）';
    btn.addEventListener('click', ev => {
      ev.stopPropagation();
      focusMainWindow();
      collapseIsland(false);
    });
    return btn;
  }

  function navigateTo(viewName, extra = {}) {
    if (standalone) {
      const nativeBridge = window.__AVALON_NATIVE__;
      if (viewName && nativeBridge && typeof nativeBridge.openView === 'function') {
        nativeBridge.openView(viewName);
      } else if (nativeBridge && typeof nativeBridge.focusMain === 'function') {
        nativeBridge.focusMain();
      }
      collapseIsland(false);
      return;
    }
    collapseIsland(false);
    if (extra.personaId && typeof callbacks.onOpenPersona === 'function') {
      callbacks.onOpenPersona(extra.personaId);
      return;
    }
    if (typeof callbacks.onNavigate === 'function') {
      callbacks.onNavigate(viewName, extra);
    }
  }

  function rankQuotaSubscription(sub) {
    const limited = getActiveLimitedWindows(sub);
    const critAt = Number(sub?.critical_pct ?? 95);
    const warnAt = Number(sub?.warning_pct ?? 80);
    if (limited.length) {
      const maxPct = limited.reduce((m, w) => Math.max(m, w.usedPct), 0);
      if (sub.status === 'critical' || maxPct >= critAt) return 500 + maxPct;
      if (sub.status === 'warning' || maxPct >= warnAt) return 400 + maxPct;
      return 300 + maxPct;
    }
    if (sub.status === 'critical') return 500;
    if (sub.status === 'warning') return 400;
    if (hasSubRealUsage(sub)) return 200 + usageActivityScore(sub);
    if (sub.detected) return 100;
    return 0;
  }

  function buildQuotaTab(metrics, animateRings = false) {
    const body = el('div', '', 'di-exp-body');
    const foot = el('div', '', 'di-exp-foot');
    const raw = snapshot?.allowancesRaw;

    if (!raw) {
      body.append(el('p', '正在读取本地订阅探针…', 'di-empty-note'));
    } else {
      const all = Array.isArray(raw.subscriptions) ? raw.subscriptions : [];
      const items = all.slice().sort((a, b) => {
        const diff = rankQuotaSubscription(b) - rankQuotaSubscription(a);
        if (Math.abs(diff) > 0.001) return diff;
        return String(a.name || a.id || '').localeCompare(String(b.name || b.id || ''), 'zh-CN');
      });
      if (!items.length) {
        body.append(el('p', '暂未检出本地订阅，可在完整视图配置上限。', 'di-empty-note'));
      } else {
        const grid = el('div', '', 'di-quota-grid');
        grid.id = 'di-quota-list';
        for (const sub of items) {
          const limitedWins = getActiveLimitedWindows(sub);
          const realUsage = hasSubRealUsage(sub);
          const critAt = Number(sub.critical_pct ?? 95);
          const warnAt = Number(sub.warning_pct ?? 80);
          const card = el('div', '', 'di-quota-card');

          let ringNode;
          let detailNode = null;
          let badgesNode = null;
          let subLine;
          let cardTone = 'idle';

          if (limitedWins.length) {
            const w5 = limitedWins.find(w => String(w.label || '').toLowerCase() === '5h') || limitedWins[0];
            const w7 = limitedWins.find(w => String(w.label || '').toLowerCase() === '7d')
              || (limitedWins.length > 1 ? limitedWins.find(w => w !== w5) : null);
            const topWin = limitedWins.reduce((best, cur) => (cur.usedPct > best.usedPct ? cur : best), limitedWins[0]);
            const topPct = Math.max(0, Math.min(100, Math.round(topWin.usedPct)));
            const toneForPct = p => (p >= critAt ? 'crit' : p >= warnAt ? 'warn' : 'ok');
            cardTone = sub.status === 'critical' ? 'crit' : sub.status === 'warning' ? 'warn' : toneForPct(topPct);

            ringNode = createDualQuotaRingSvg({
              outerPct: Math.round(w5.usedPct),
              innerPct: w7 ? Math.round(w7.usedPct) : null,
              outerTone: toneForPct(w5.usedPct),
              innerTone: w7 ? toneForPct(w7.usedPct) : null,
              labelText: `${topPct}%`,
              readyOnly: false,
              animateDraw: animateRings,
            });

            const parts = limitedWins.slice(0, 2).map(w => {
              const u = Math.max(0, Math.min(100, Math.round(w.usedPct)));
              const cd = shortCountdown(w.resetsInSec);
              return cd ? `${w.label} ${u}% · ${cd}` : `${w.label} ${u}%`;
            });
            detailNode = el('span', parts.join(' / '), 'di-quota-detail');
            const resetSec = topWin.resetsInSec || resolveResetsInSec(null, sub);
            const resetTxt = shortCountdown(resetSec);
            const srcTxt = formatQuotaSource(sub.telemetry_source || sub.source || 'header');
            subLine = resetTxt ? `${srcTxt} · ${resetTxt} 后重置` : srcTxt;
          } else if (realUsage) {
            cardTone = sub.status === 'critical' ? 'crit' : sub.status === 'warning' ? 'warn' : 'ok';
            const u5 = Number(sub.used_5h_tokens || 0);
            const u7 = Number(sub.used_7d_tokens || 0);
            const req7 = Number(sub.requests_7d || 0);
            const cost7 = sub.estimated_cost_7d_usd ?? sub.estimated_cost_usd;
            const compactLabel = extractCompactMetric(sub);
            ringNode = createDualQuotaRingSvg({
              outerPct: u5 > 0 ? 78 : 34,
              innerPct: u7 > 0 || req7 > 0 ? 84 : 62,
              outerTone: cardTone,
              innerTone: 'info',
              labelText: compactLabel.length <= 5 ? compactLabel : '活跃',
              readyOnly: false,
              animateDraw: animateRings,
            });

            badgesNode = el('div', '', 'di-quota-badges');
            if (u5 > 0) badgesNode.append(el('span', `5h ${formatCompactTokens(u5)}`, 'di-q-badge is-5h'));
            if (u7 > 0) badgesNode.append(el('span', `7d ${formatCompactTokens(u7)}`, 'di-q-badge is-7d'));
            const usdText = formatUsd(cost7);
            if (usdText) badgesNode.append(el('span', usdText, 'di-q-badge is-usd'));
            if (req7 > 0) badgesNode.append(el('span', `${formatCompactTokens(req7)} 次`, 'di-q-badge is-req'));
            if (!badgesNode.childElementCount) {
              const summaryText = String(sub.display_summary || '本机活跃').trim();
              badgesNode.append(el('span', summaryText, 'di-q-badge is-5h'));
            }
            if (sub.rate_limit_expired) {
              badgesNode.append(el('span', '窗口已重置', 'di-q-badge is-reset'));
            }
            subLine = formatQuotaSource(sub.telemetry_source || sub.source || 'local_usage') + ' · 未设上限';
          } else if (sub.detected) {
            cardTone = 'ready';
            ringNode = createDualQuotaRingSvg({
              outerPct: 100,
              innerPct: 70,
              outerTone: 'ok',
              innerTone: 'ok',
              labelText: '就绪',
              readyOnly: true,
              animateDraw: false,
            });
            detailNode = el('span', '本地已检出 · 暂无近期用量', 'di-quota-detail is-muted');
            subLine = formatQuotaSource(sub.telemetry_source || sub.source || sub.probe_source || 'probe') + ' · 未设上限';
          } else {
            cardTone = 'idle';
            ringNode = createDualQuotaRingSvg({
              outerPct: 14,
              innerPct: null,
              outerTone: 'idle',
              labelText: '待配',
              readyOnly: false,
              animateDraw: false,
            });
            detailNode = el('span', '未检出活跃会话', 'di-quota-detail is-muted');
            subLine = '可在订阅额度页配置计划上限';
          }

          card.dataset.tone = cardTone;

          const info = el('div', '', 'di-quota-info');
          const headRow = el('div', '', 'di-quota-head');
          const displayName = formatProviderName(sub.name, sub.id);
          const nameNode = el('strong', displayName, 'di-quota-name');
          if (sub.name && sub.name !== displayName) nameNode.title = sub.name;
          headRow.append(nameNode);

          if (!limitedWins.length) {
            const capBtn = el('button', '设上限', 'di-quota-cap-btn');
            capBtn.type = 'button';
            capBtn.title = `前往订阅额度页为 ${displayName} 设置配额上限`;
            capBtn.addEventListener('click', ev => {
              ev.stopPropagation();
              navigateTo('allowances', {prefillSub: sub});
            });
            headRow.append(capBtn);
          }

          info.append(headRow);
          if (badgesNode) info.append(badgesNode);
          if (detailNode) info.append(detailNode);
          const sourceNote = el('small', subLine, 'di-quota-sub');
          if (sub.id === 'codex' && Object.hasOwn(sub, 'rate_limit_reported_at')) {
            const ts = sub.rate_limit_reported_at;
            const stamp = Number.isSafeInteger(ts) && ts > 0 ? new Date(ts * 1000).toLocaleString() : '时间未知';
            sourceNote.title = '本机记录 · Codex 最近上报 ' + stamp + '。重置后需等待新记录。';
            sourceNote.textContent += ' · 本机快照';
          }
          info.append(sourceNote);

          card.append(ringNode, info);
          grid.append(card);
        }
        body.append(grid);
      }
    }

    const leftActs = el('div', '', 'di-foot-group');
    const probeBtn = el('button', busy ? '刷新中…' : '刷新探针', 'di-foot-btn');
    probeBtn.type = 'button';
    probeBtn.disabled = busy;
    probeBtn.addEventListener('click', async () => {
      if (busy || typeof callbacks.onRefreshAllowances !== 'function') return;
      busy = true;
      renderExpanded();
      try {
        await callbacks.onRefreshAllowances();
      } finally {
        busy = false;
        renderExpanded();
      }
    });
    leftActs.append(probeBtn);

    const rightActs = el('div', '', 'di-foot-group');
    const jump = el('button', '订阅额度 →', 'di-foot-link');
    jump.type = 'button';
    jump.addEventListener('click', () => navigateTo('allowances'));
    rightActs.append(jump);
    if (standalone) {
      rightActs.append(createRestoreMainButton());
    }
    foot.append(leftActs, rightActs);
    return {body, foot};
  }

  function buildAgentsTab(metrics) {
    const body = el('div', '', 'di-exp-body');
    const foot = el('div', '', 'di-exp-foot');
    const sorted = metrics.agents.slice().sort((a, b) => {
      const onlineDiff = Number(Boolean(b.recent)) - Number(Boolean(a.recent));
      if (onlineDiff !== 0) return onlineDiff;
      const remoteDiff = Number(Boolean(a.isRemote)) - Number(Boolean(b.isRemote));
      if (remoteDiff !== 0) return remoteDiff;
      return String(a.name || a.id || '').localeCompare(String(b.name || b.id || ''), 'zh-CN');
    });

    if (!sorted.length) {
      body.append(el('p', '当前尚未登记外部 Agent 成员。', 'di-empty-note'));
    } else {
      const list = el('div', '', 'di-agent-list');
      list.id = 'di-agent-list';
      for (const m of sorted) {
        const row = el('button', '', 'di-agent-row' + (m.isRemote ? ' is-remote' : ''));
        row.type = 'button';
        const dot = el('span', '', 'di-breath-dot');
        dot.dataset.tone = m.recent ? 'ok' : (m.grant_status === 'revoked' || m.grant_status === 'expired' ? 'crit' : 'idle');
        dot.setAttribute('aria-hidden', 'true');

        const info = el('div', '', 'di-agent-info');
        const statusText = m.recent ? '在线就绪' : (m.last_seen ? '离线' : (m.isRemote ? '远端待机' : '待接入'));
        const nameLine = el('div', '', 'di-agent-name-row');
        nameLine.append(el('strong', m.name || m.id));
        if (m.isRemote && m.nodeLabel) {
          nameLine.append(el('span', m.nodeLabel, 'di-agent-node-tag'));
        }
        const metaParts = [statusText, m.location];
        if (m.adapter) metaParts.push(m.adapter);
        info.append(
          nameLine,
          el('small', metaParts.filter(Boolean).join(' · ')),
        );

        const badge = el('span', m.recent ? 'LIVE' : 'IDLE', 'di-agent-pill' + (m.recent ? ' is-live' : ''));
        row.append(dot, info, badge);
        row.addEventListener('click', () => {
          if (metrics.me?.features?.roundtable_only) {
            navigateTo('roundtable');
            return;
          }
          if (m.isRemote) {
            if (m.pairedActor) navigateTo('grants', {personaId: m.pairedActor});
            else navigateTo('agents');
          } else {
            navigateTo('grants', {personaId: m.id});
          }
        });
        list.append(row);
      }
      body.append(list);
    }

    const rtOnly = Boolean(metrics.me?.features?.roundtable_only);
    const leftActs = el('div', '', 'di-foot-group');
    if (rtOnly) {
      const rtBtn = el('button', '圆桌列表 →', 'di-foot-link');
      rtBtn.type = 'button';
      rtBtn.addEventListener('click', () => navigateTo('roundtable'));
      leftActs.append(rtBtn);
    } else {
      const grantsBtn = el('button', '成员授权 →', 'di-foot-link');
      grantsBtn.type = 'button';
      grantsBtn.addEventListener('click', () => navigateTo('grants'));
      leftActs.append(grantsBtn);
    }

    const rightActs = el('div', '', 'di-foot-group');
    if (!rtOnly && metrics.me?.features?.personal_dispatch) {
      const deskBtn = el('button', '调度台 →', 'di-foot-link');
      deskBtn.type = 'button';
      deskBtn.addEventListener('click', () => navigateTo('desk'));
      rightActs.append(deskBtn);
    }
    if (standalone) {
      rightActs.append(createRestoreMainButton());
    }
    foot.append(leftActs, rightActs);
    return {body, foot};
  }

  function buildServicesTab(metrics) {
    const body = el('div', '', 'di-exp-body');
    const foot = el('div', '', 'di-exp-foot');
    const list = el('div', '', 'di-service-list');
    const rtOnly = Boolean(metrics.me?.features?.roundtable_only);

    if (metrics.pendingDrafts > 0) {
      const draftCard = el('button', '', 'di-service-row is-rt-alert');
      draftCard.type = 'button';
      const draftInfo = el('div', '', 'di-service-info');
      draftInfo.append(
        el('strong', 'BYOA 草稿待放行'),
        el('small', `${metrics.pendingDrafts} 条来自归属 Agent 的发言等待你确认入群`),
      );
      draftCard.append(draftInfo, el('span', `${metrics.pendingDrafts} 待审`, 'di-svc-pill tone-warn'));
      draftCard.addEventListener('click', () => navigateTo('roundtable', {roundtableId: metrics.pendingDraftRtId || ''}));
      list.append(draftCard);
    }

    if (metrics.pendingSignoffs > 0) {
      const signCard = el('button', '', 'di-service-row is-rt-alert');
      signCard.type = 'button';
      const signInfo = el('div', '', 'di-service-info');
      signInfo.append(
        el('strong', '圆桌结论待我签收'),
        el('small', `${metrics.pendingSignoffs} 个多人圆桌草案等待你的三态签收表决`),
      );
      signCard.append(signInfo, el('span', `${metrics.pendingSignoffs} 待签`, 'di-svc-pill tone-gold'));
      signCard.addEventListener('click', () => navigateTo('roundtable', {roundtableId: metrics.pendingSignoffRtId || ''}));
      list.append(signCard);
    }

    if (metrics.recentCollabMessage) {
      const msgCard = el('button', '', 'di-service-row');
      msgCard.type = 'button';
      const msgInfo = el('div', '', 'di-service-info');
      msgInfo.append(
        el('strong', `${metrics.recentCollabMessage.actorName || metrics.recentCollabMessage.actor || '协作者'} 新发言`),
        el('small', metrics.recentCollabMessage.topic || '点击进入多人圆桌查看最新讨论'),
      );
      msgCard.append(msgInfo, el('span', '协作', 'di-svc-pill tone-ok'));
      msgCard.addEventListener('click', () => navigateTo('roundtable', {roundtableId: metrics.recentCollabMessage.roundtableId || ''}));
      list.append(msgCard);
    }

    const rtCard = el('button', '', 'di-service-row');
    rtCard.type = 'button';
    const rtInfo = el('div', '', 'di-service-info');
    rtInfo.append(
      el('strong', rtOnly ? '多人圆桌协同室' : 'N 方圆桌与结构化交接'),
      el('small', rtOnly
        ? `${metrics.openRts} 个进行中圆桌`
        : `${metrics.openRts} 个进行中圆桌 · ${metrics.activeHandoffs} 份交接 · ${metrics.pendingAcceptance} 待验收`),
    );
    const rtPill = el('span', metrics.openRts > 0 ? `${metrics.openRts} 活跃` : '就绪', 'di-svc-pill' + (metrics.openRts > 0 ? ' tone-gold' : ''));
    rtCard.append(rtInfo, rtPill);
    rtCard.addEventListener('click', () => navigateTo('roundtable'));
    list.append(rtCard);

    const gw = metrics.gw;
    if (!rtOnly) {
      const routeCount = gw?.routes ? Object.keys(gw.routes).length : 0;
      const gwCard = el('button', '', 'di-service-row');
      gwCard.type = 'button';
      const gwInfo = el('div', '', 'di-service-info');
      gwInfo.append(
        el('strong', gw?.port && (gw.running || gw.configured) ? `模型网关 :${gw.port}` : '模型网关'),
        el('small', gw?.running
          ? `${routeCount} 路由池 · ${gw.usage_summary?.total_requests || 0} 请求 · ${gw.failovers || 0} 切换`
          : (gw?.configured ? '已配置，等待启动' : '本机可选组件（待机）')),
      );
      const gwPill = el(
        'span',
        gw?.running ? (metrics.cooling > 0 ? `${metrics.cooling} 冷却` : '在线') : '待机',
        'di-svc-pill ' + (gw?.running ? (metrics.cooling > 0 ? 'tone-warn' : 'tone-ok') : ''),
      );
      gwCard.append(gwInfo, gwPill);
      gwCard.addEventListener('click', () => navigateTo('gateway'));

      const eventsCard = el('div', '', 'di-service-row is-static');
      const eventsInfo = el('div', '', 'di-service-info');
      eventsInfo.append(
        el('strong', '工作台实时事件'),
        el('small', metrics.sseConnected ? '已连接中继事件流' : '暂未连接实时事件流'),
      );
      eventsCard.append(eventsInfo, el('span', metrics.sseConnected ? 'SSE' : '轮询', 'di-svc-pill ' + (metrics.sseConnected ? 'tone-ok' : '')));
      if (metrics.me?.features?.gateway) list.append(gwCard);
      list.append(eventsCard);
    }
    body.append(list);

    const leftActs = el('div', '', 'di-foot-group');
    const refBtn = el('button', busy ? '刷新中…' : '刷新', 'di-foot-btn');
    refBtn.type = 'button';
    refBtn.disabled = busy;
    refBtn.addEventListener('click', async () => {
      if (busy || typeof callbacks.onRefreshGateway !== 'function') return;
      busy = true;
      renderExpanded();
      try {
        await callbacks.onRefreshGateway();
      } finally {
        busy = false;
        renderExpanded();
      }
    });
    leftActs.append(refBtn);

    if (!rtOnly && gw?.running && typeof callbacks.onReloadGateway === 'function') {
      const relBtn = el('button', '热重载', 'di-foot-btn');
      relBtn.type = 'button';
      relBtn.disabled = busy;
      relBtn.addEventListener('click', async () => {
        if (busy) return;
        busy = true;
        renderExpanded();
        try {
          await callbacks.onReloadGateway();
        } finally {
          busy = false;
          renderExpanded();
        }
      });
      leftActs.append(relBtn);
    }

    const rightActs = el('div', '', 'di-foot-group');
    if (standalone) {
      rightActs.append(createRestoreMainButton());
    } else if (rtOnly) {
      const rtLink = el('button', '进入圆桌 →', 'di-foot-link');
      rtLink.type = 'button';
      rtLink.addEventListener('click', () => navigateTo('roundtable'));
      rightActs.append(rtLink);
    } else {
      const gwLink = el('button', '网关视图 →', 'di-foot-link');
      gwLink.type = 'button';
      gwLink.addEventListener('click', () => navigateTo('gateway'));
      rightActs.append(gwLink);
    }

    foot.append(leftActs, rightActs);
    return {body, foot};
  }

  function renderExpanded(animateRings = false) {
    if (!expandedHost) return;
    const prevScrollEl = expandedHost.querySelector('.di-exp-body');
    const prevScrollTop = !animateRings && prevScrollEl ? prevScrollEl.scrollTop : 0;
    const metrics = computeMetrics(snapshot);
    const rtOnly = Boolean(metrics.me?.features?.roundtable_only);
    const showQuota = !rtOnly && Boolean(metrics.me?.features?.allowances);
    if (activeTab === 'quota' && !showQuota) activeTab = rtOnly ? 'services' : 'agents';

    const head = el('div', '', 'di-exp-head');
    const tabBar = el('div', '', 'di-tab-strip');
    tabBar.setAttribute('role', 'tablist');
    const tabs = [];
    if (showQuota) tabs.push(['quota', '订阅额度']);
    if (rtOnly) {
      tabs.push(['services', '圆桌动态']);
      tabs.push(['agents', `同席成员 (${metrics.onlineAgents.length}/${metrics.agents.length})`]);
    } else {
      tabs.push(['agents', `在线 Agent (${metrics.onlineAgents.length}/${metrics.agents.length})`]);
      tabs.push(['services', '圆桌与网关']);
    }

    for (const [key, label] of tabs) {
      const btn = el('button', label, 'di-tab-btn' + (activeTab === key ? ' is-active' : ''));
      btn.type = 'button';
      btn.setAttribute('role', 'tab');
      btn.setAttribute('aria-selected', String(activeTab === key));
      btn.addEventListener('click', ev => {
        ev.stopPropagation();
        if (activeTab === key) return;
        const prevRect = surfaceEl.getBoundingClientRect();
        cancelSurfaceAnim();
        activeTab = key;
        pinned = true;
        renderExpanded(true);
        runFlipMorph('expanded', 'expanded', prevRect, true);
        if (key === 'quota' && !snapshot?.allowancesRaw && typeof callbacks.onRefreshAllowances === 'function') {
          callbacks.onRefreshAllowances(true);
        } else if (key === 'services' && !snapshot?.gateway && typeof callbacks.onRefreshGateway === 'function') {
          callbacks.onRefreshGateway(true);
        }
      });
      tabBar.append(btn);
    }

    const headActions = el('div', '', 'di-exp-head-actions');
    headActions.append(createQuietToggleButton());
    const closeBtn = el('button', standalone ? '−' : '×', 'di-close-btn');
    closeBtn.type = 'button';
    closeBtn.title = '收起胶囊';
    closeBtn.setAttribute('aria-label', '收起灵动岛');
    closeBtn.addEventListener('click', ev => {
      ev.stopPropagation();
      collapseIsland(true);
    });
    headActions.append(closeBtn);
    if (standalone) {
      headActions.append(createStandaloneCloseButton(true));
    }
    head.append(tabBar, headActions);

    const expandedSig = [
      activeTab,
      busy ? '1' : '0',
      desktopPrefs.island_quiet_mode ? '1' : '0',
      metrics.onlineAgents.length,
      metrics.agents.length,
      metrics.activeTasks,
      metrics.openRts,
      metrics.pendingDrafts,
      metrics.pendingSignoffs,
      metrics.decisionTasks,
      metrics.pendingAcceptance,
      metrics.cooling,
      metrics.offline ? '1' : '0',
      metrics.sseConnected ? '1' : '0',
      metrics.allow.peakUsed,
      metrics.allow.detected,
      metrics.allow.activeUsageCount,
      metrics.gw?.running ? '1' : '0',
      metrics.gw?.usage_summary?.total_requests || 0,
    ].join('|');
    if (!animateRings && expandedSig === lastExpandedSig && expandedHost.childElementCount > 0) {
      return;
    }
    lastExpandedSig = expandedSig;

    const view = activeTab === 'quota'
      ? buildQuotaTab(metrics, animateRings)
      : activeTab === 'agents'
        ? buildAgentsTab(metrics)
        : buildServicesTab(metrics);

    expandedHost.replaceChildren(head, view.body, view.foot);
    if (prevScrollTop > 0 && view.body) {
      view.body.scrollTop = prevScrollTop;
    }
  }

  function buildCompactSig(metrics) {
    return [
      mode,
      dockMode,
      desktopPrefs.island_quiet_mode ? '1' : '0',
      metrics.me ? '1' : '0',
      metrics.offline ? '1' : '0',
      metrics.sseConnected ? '1' : '0',
      metrics.onlineAgents.length,
      metrics.agents.length,
      metrics.activeTasks,
      metrics.openRts,
      metrics.pendingDrafts,
      metrics.pendingSignoffs,
      metrics.decisionTasks,
      metrics.allow.crit,
      metrics.allow.warn,
      metrics.allow.topPercentSub?.pct ?? '',
      metrics.allow.topUsageSub?.compactMetric ?? '',
      metrics.allow.detected,
      metrics.cooling,
      metrics.gw?.running ? '1' : '0',
      pulseBanner ? `${pulseBanner.kind}:${pulseBanner.title}:${pulseBanner.tone}:${pulseBanner.badge}` : '',
      metrics.splitEvent ? `${metrics.splitEvent.kind}:${metrics.splitEvent.count}` : '',
    ].join('|');
  }

  function collectVisibleText(node) {
    if (!node || node.hidden) return '';
    const direct = String(node.textContent || '').replace(/\s+/g, ' ').trim();
    if (direct) return direct;
    if (!Array.isArray(node.children) || !node.children.length) return '';
    const parts = [];
    for (const ch of node.children) {
      const txt = collectVisibleText(ch);
      if (txt) parts.push(txt);
    }
    return parts.join(' ').trim();
  }

  function syncSurfaceAccessibleName() {
    if (!surfaceEl) return;
    const role = surfaceEl.getAttribute('role');
    const visibleText = collectVisibleText(surfaceEl);
    if (role === 'button' && visibleText) {
      if (surfaceEl.hasAttribute('aria-label')) surfaceEl.removeAttribute('aria-label');
    } else if (!surfaceEl.hasAttribute('aria-label')) {
      surfaceEl.setAttribute('aria-label', 'Avalon 实时状态灵动岛');
    }
  }

  function applyMode(nextMode, {animate = true, isTab = false} = {}) {
    if (!rootHost || !surfaceEl) return;
    const prevMode = mode;
    const prevRect = animate ? surfaceEl.getBoundingClientRect() : null;
    // Cancel in-flight transform AFTER capturing current visual prevRect and BEFORE mutating layout
    // so runFlipMorph measures clean untransformed target bounds on interrupted transitions.
    cancelSurfaceAnim();
    const isMergeTransition = animate && prevMode === 'split' && (nextMode === 'compact' || nextMode === 'idle');
    if (nextMode !== 'split' && !isMergeTransition) cancelBridgeAnim();
    mode = nextMode;

    const metrics = computeMetrics(snapshot);
    const isQuiet = Boolean(desktopPrefs.island_quiet_mode);
    const isResting = !pulseBanner
      && !metrics.offline
      && metrics.activeTasks === 0
      && metrics.openRts === 0
      && metrics.pendingDrafts === 0
      && metrics.pendingSignoffs === 0
      && !metrics.recentCollabMessage
      && metrics.decisionTasks === 0
      && metrics.pendingAcceptance === 0
      && metrics.allow.crit === 0
      && metrics.allow.warn === 0
      && metrics.cooling === 0;
    const quietResting = isQuiet && !pulseBanner && !metrics.offline && metrics.allow.crit === 0
      && metrics.pendingDrafts === 0 && metrics.pendingSignoffs === 0 && metrics.decisionTasks === 0;

    rootHost.dataset.diMode = mode;
    rootHost.dataset.diDock = dockMode;
    rootHost.dataset.diQuiet = isQuiet ? '1' : '0';
    surfaceEl.dataset.diMode = mode;
    surfaceEl.dataset.diDock = dockMode;
    surfaceEl.dataset.diQuiet = isQuiet ? '1' : '0';
    surfaceEl.dataset.diResting = (isResting || quietResting) ? '1' : '0';
    surfaceEl.dataset.diTone = pulseBanner
      ? (pulseBanner.tone || 'gold')
      : ((isResting || quietResting) && mode !== 'expanded' ? 'idle' : metrics.primaryTone);
    surfaceEl.setAttribute('role', mode === 'expanded' ? 'region' : 'button');
    surfaceEl.setAttribute('aria-expanded', String(mode === 'expanded'));

    if (mode === 'expanded') {
      compactHost.hidden = true;
      expandedHost.hidden = false;
      if (scrimEl) scrimEl.hidden = standalone;
      setIgnoreCursor(false);
      renderExpanded(prevMode !== 'expanded' || isTab);
      if (splitPill) splitPill.hidden = true;
    } else {
      expandedHost.hidden = true;
      compactHost.hidden = false;
      if (scrimEl) scrimEl.hidden = true;
      const cSig = buildCompactSig(metrics);
      if (cSig !== lastCompactSig || compactHost.childElementCount === 0) {
        lastCompactSig = cSig;
        compactHost.replaceChildren(buildCompactContent(metrics));
      }
      renderSplitPill(metrics);
      syncCursorPassthrough();
    }

    syncSurfaceAccessibleName();

    if (animate && prevRect) {
      runFlipMorph(prevMode, mode, prevRect, isTab);
    } else {
      reportHitRect();
    }
  }

  function expandIsland(tab, {pin = true} = {}) {
    clearTimeout(hoverOpenTimer);
    clearTimeout(hoverCloseTimer);
    const metrics = computeMetrics(snapshot);
    if (!metrics.me && standalone) {
      navigateTo(null);
      return;
    }
    const showQuota = Boolean(metrics.me?.features?.allowances);
    let targetTab = tab || activeTab || (showQuota ? 'quota' : 'agents');
    if (targetTab === 'gateway' || targetTab === 'roundtable') targetTab = 'services';
    if (targetTab === 'members') targetTab = 'agents';
    if (targetTab === 'quota' && !showQuota) targetTab = 'agents';

    const wasExpanded = mode === 'expanded';
    const tabChanged = activeTab !== targetTab;
    activeTab = targetTab;
    if (pin) pinned = true;

    if (wasExpanded && tabChanged) {
      const prevRect = surfaceEl.getBoundingClientRect();
      cancelSurfaceAnim();
      renderExpanded(true);
      runFlipMorph('expanded', 'expanded', prevRect, true);
    } else if (!wasExpanded) {
      applyMode('expanded', {animate: true});
    }

    if (targetTab === 'quota' && showQuota && !snapshot?.allowancesRaw && typeof callbacks.onRefreshAllowances === 'function') {
      callbacks.onRefreshAllowances(true);
    } else if (targetTab === 'services' && !snapshot?.gateway && typeof callbacks.onRefreshGateway === 'function') {
      callbacks.onRefreshGateway(true);
    }
  }

  function collapseIsland(restoreFocus = false) {
    clearTimeout(hoverOpenTimer);
    clearTimeout(hoverCloseTimer);
    pinned = false;
    if (mode !== 'expanded') {
      syncCursorPassthrough();
      return;
    }
    const metrics = computeMetrics(snapshot);
    applyMode(metrics.collapsedMode, {animate: isIslandVisible()});
    if (restoreFocus && surfaceEl) surfaceEl.focus();
  }

  function resetDragState() {
    const hadDrag = Boolean(dragState);
    dragState = null;
    if (hadDrag) syncCursorPassthrough();
  }

  function setDockMode(nextDock, {persist = true, notifyNative = false} = {}) {
    const normalized = normalizeDockMode(nextDock);
    dockMode = normalized;
    document.documentElement.dataset.islandDock = dockMode;
    if (persist && standalone) {
      try { window.localStorage.setItem(DOCK_STORAGE_KEY, dockMode); } catch { /* ignore */ }
    }
    if (rootHost) rootHost.dataset.diDock = dockMode;
    if (surfaceEl) surfaceEl.dataset.diDock = dockMode;
    if (notifyNative && typeof window.__AVALON_NATIVE__?.setIslandDock === 'function') {
      window.__AVALON_NATIVE__.setIslandDock(dockMode);
    }
    if (mounted) {
      cancelSurfaceAnim();
      cancelBridgeAnim();
      const metrics = computeMetrics(snapshot);
      const targetMode = mode === 'expanded' ? 'expanded' : metrics.collapsedMode;
      applyMode(targetMode, {animate: false});
      window.requestAnimationFrame(() => reportHitRect());
    }
    return dockMode;
  }

  window.__avalonSetIslandDock = nextDock => setDockMode(nextDock, {persist: true, notifyNative: false});

  function pulse(evt = {}) {
    if (!mounted || !surfaceEl) return {triggered: false, reason: 'unmounted'};
    const category = classifyHighValuePulse(evt);
    const isQuiet = Boolean(desktopPrefs.island_quiet_mode);
    // In quiet mode, strictly allow only the 5 high-value event categories (or explicit force)
    if (isQuiet && !category && evt.force !== true) {
      return {triggered: false, reason: 'quiet_filtered', category: null};
    }

    const meta = category ? HIGH_VALUE_EVENT_KINDS[category] : null;
    const tone = evt.tone || meta?.tone || 'gold';
    const title = String(evt.title || meta?.defaultTitle || '星环动态').slice(0, 26);
    const badge = String(evt.badge || meta?.badge || '').slice(0, 8);
    const kind = category || String(evt.kind || '');
    const roundtableId = String(evt.roundtableId || '');
    pulseBanner = {title, tone, badge, kind, category, roundtableId};
    lastCompactSig = '';

    clearTimeout(pulseClearTimer);
    surfaceEl.dataset.diPulse = tone;
    if (kind) surfaceEl.dataset.diPulseKind = kind;
    else delete surfaceEl.dataset.diPulseKind;

    let morphed = false;
    if (mode !== 'expanded') {
      const metrics = computeMetrics(snapshot);
      const targetMode = !isSideDocked() && metrics.splitEvent ? 'split' : 'compact';
      morphed = mode !== targetMode;
      applyMode(targetMode, {animate: morphed});
    }

    if (!morphed && !reducedMotion.matches && isIslandVisible() && typeof surfaceEl.animate === 'function') {
      cancelSurfaceAnim();
      const anim = surfaceEl.animate(
        [
          {transform: 'scale(1, 1)'},
          {transform: 'scale(1.028, 1.052)'},
          {transform: 'scale(1, 1)'},
        ],
        {
          duration: SPRINGS.pop.duration,
          easing: EASINGS.pop,
          fill: 'none',
        },
      );
      surfaceAnim = anim;
      anim.onfinish = () => { if (surfaceAnim === anim) surfaceAnim = null; };
      anim.oncancel = () => { if (surfaceAnim === anim) surfaceAnim = null; };
    }

    pulseClearTimer = setTimeout(() => {
      pulseBanner = null;
      lastCompactSig = '';
      if (surfaceEl) {
        delete surfaceEl.dataset.diPulse;
        delete surfaceEl.dataset.diPulseKind;
      }
      if (mode !== 'expanded') {
        const metrics = computeMetrics(snapshot);
        applyMode(metrics.collapsedMode, {animate: mode !== metrics.collapsedMode});
      }
    }, PULSE_DURATION_MS);

    return {triggered: true, category, durationMs: PULSE_DURATION_MS, tone, title};
  }

  function isTelemetryRailTakingStandalone() {
    try {
      return window.localStorage.getItem('avalon:telemetry_rail:island_takeover') !== '0';
    } catch {
      return true;
    }
  }

  function update(nextSnapshot) {
    snapshot = nextSnapshot || {};
    if (detectStandalone() && isTelemetryRailTakingStandalone()) return;
    if (!mounted) mount();
    if (!mounted) return;
    const metrics = computeMetrics(snapshot);
    if (mode === 'expanded') {
      const isResting = !pulseBanner
        && !metrics.offline
        && metrics.activeTasks === 0
        && metrics.openRts === 0
        && metrics.pendingDrafts === 0
        && metrics.pendingSignoffs === 0
        && !metrics.recentCollabMessage
        && metrics.decisionTasks === 0
        && metrics.pendingAcceptance === 0
        && metrics.allow.crit === 0
        && metrics.allow.warn === 0
        && metrics.cooling === 0;
      if (surfaceEl) {
        surfaceEl.dataset.diResting = isResting ? '1' : '0';
        surfaceEl.dataset.diTone = pulseBanner ? (pulseBanner.tone || 'gold') : metrics.primaryTone;
      }
      renderExpanded(false);
      reportHitRect();
    } else {
      const target = metrics.collapsedMode;
      applyMode(target, {animate: target !== mode});
    }
  }

  function mount(cbs = {}) {
    callbacks = {...callbacks, ...cbs};
    if (mounted) return;
    standalone = detectStandalone();
    if (standalone && isTelemetryRailTakingStandalone()) return;
    rootHost = document.getElementById('dynamic-island');
    if (!rootHost) return;
    mounted = true;
    dockMode = resolveInitialDockMode(standalone);
    document.documentElement.dataset.islandDock = dockMode;

    shellEl = el('div', '', 'di-shell');

    surfaceEl = el('div', '', 'di-surface');
    surfaceEl.id = 'di-surface';
    surfaceEl.tabIndex = 0;
    surfaceEl.dataset.diDock = dockMode;
    surfaceEl.setAttribute('role', 'button');
    surfaceEl.setAttribute('aria-expanded', 'false');
    surfaceEl.setAttribute('aria-label', 'Avalon 实时状态灵动岛');

    compactHost = el('div', '', 'di-compact-host');
    expandedHost = el('div', '', 'di-expanded-host');
    expandedHost.hidden = true;
    surfaceEl.append(compactHost, expandedHost);

    bridgeSvg = svgEl('svg', {
      id: 'di-bridge-svg',
      class: 'di-bridge-svg',
      viewBox: '0 0 28 38',
      hidden: '',
      'aria-hidden': 'true',
      focusable: 'false',
    });
    setSvgVisible(bridgeSvg, false);
    bridgePath = svgEl('path', {id: 'di-bridge-path', class: 'di-bridge-path', d: 'M 0 4 L 28 4 L 28 34 L 0 34 Z'});
    bridgeEdgePath = svgEl('path', {id: 'di-bridge-edge', class: 'di-bridge-edge', d: 'M 0 4.5 L 28 4.5 M 0 33.5 L 28 33.5'});
    bridgeSvg.append(bridgePath, bridgeEdgePath);

    splitPill = el('button', '', 'di-split-pill');
    splitPill.id = 'di-split-pill';
    splitPill.type = 'button';
    splitPill.hidden = true;

    scrimEl = el('div', '', 'di-scrim');
    scrimEl.hidden = true;
    scrimEl.setAttribute('aria-hidden', 'true');
    scrimEl.addEventListener('click', ev => {
      ev.stopPropagation();
      collapseIsland(false);
    });

    shellEl.append(surfaceEl, bridgeSvg, splitPill);
    rootHost.dataset.diDock = dockMode;
    rootHost.replaceChildren(scrimEl, shellEl);

    // Interactions: 200ms hover-open intent, 320ms hover-close tolerance (diagonal safe),
    // double-click collapsed pill to restore main window, outside click / Esc to collapse.
    globalAbort = typeof AbortController === 'function' ? new AbortController() : null;
    const sig = globalAbort ? {signal: globalAbort.signal} : undefined;
    const passiveSig = globalAbort ? {passive: true, signal: globalAbort.signal} : {passive: true};

    const scheduleHoverOpen = tab => {
      clearTimeout(hoverCloseTimer);
      pointerInsideContent = true;
      setIgnoreCursor(false);
      if (mode === 'expanded' || dragState || Date.now() - lastDragAt < 400) return;
      clearTimeout(hoverOpenTimer);
      hoverOpenTimer = setTimeout(() => {
        if (!pinned && mode !== 'expanded' && !dragState && Date.now() - lastDragAt >= 400) {
          expandIsland(tab, {pin: false});
        }
      }, HOVER_OPEN_DELAY_MS);
    };

    const scheduleHoverClose = () => {
      clearTimeout(hoverOpenTimer);
      pointerInsideContent = false;
      if (pinned || mode !== 'expanded') {
        syncCursorPassthrough();
        return;
      }
      clearTimeout(hoverCloseTimer);
      hoverCloseTimer = setTimeout(() => {
        if (!pinned && mode === 'expanded') {
          collapseIsland(false);
        }
      }, HOVER_CLOSE_DELAY_MS);
    };

    shellEl.addEventListener('pointerenter', () => scheduleHoverOpen());
    shellEl.addEventListener('pointerleave', ev => {
      if (isTargetInsideCapsule(ev?.relatedTarget)) return;
      scheduleHoverClose();
    });

    if (standalone) {
      surfaceEl.addEventListener('pointerenter', () => {
        pointerInsideContent = true;
        setIgnoreCursor(false);
      });
      surfaceEl.addEventListener('pointerleave', ev => {
        if (isTargetInsideCapsule(ev?.relatedTarget)) return;
        pointerInsideContent = false;
        syncCursorPassthrough();
      });
      splitPill.addEventListener('pointerenter', () => {
        pointerInsideContent = true;
        setIgnoreCursor(false);
      });
      splitPill.addEventListener('pointerleave', ev => {
        if (isTargetInsideCapsule(ev?.relatedTarget)) return;
        pointerInsideContent = false;
        syncCursorPassthrough();
      });

      surfaceEl.addEventListener('pointerdown', ev => {
        resetDragState();
        if (ev.button !== 0) return;
        pointerInsideContent = true;
        setIgnoreCursor(false);
        const targetEl = ev.target instanceof Element ? ev.target : null;
        if (mode === 'expanded') {
          if (!targetEl || !targetEl.closest('.di-exp-head')) return;
          if (targetEl.closest('button, a, input, select, textarea')) return;
        } else if (targetEl && targetEl.closest('button, a, input, select, textarea')) {
          return;
        }
        dragState = {
          pointerId: ev.pointerId,
          startX: ev.clientX,
          startY: ev.clientY,
          triggered: false,
        };
      });

      window.addEventListener('pointermove', ev => {
        if (dragState && dragState.pointerId === ev.pointerId && !dragState.triggered) {
          const dist = Math.hypot(ev.clientX - dragState.startX, ev.clientY - dragState.startY);
          if (dist >= 6) {
            dragState.triggered = true;
            lastDragAt = Date.now();
            clearTimeout(hoverOpenTimer);
            clearTimeout(hoverCloseTimer);
            resetDragState();
            window.__AVALON_NATIVE__?.islandStartDrag?.();
          }
          return;
        }
        if (mode !== 'expanded' && !dragState) {
          const inside = isTargetInsideCapsule(ev.target) || isPointInsideCapsule(ev.clientX, ev.clientY);
          if (inside !== pointerInsideContent) {
            pointerInsideContent = inside;
            syncCursorPassthrough();
          }
        }
      }, passiveSig);

      window.addEventListener('pointerup', resetDragState, sig);
      window.addEventListener('pointercancel', resetDragState, sig);
      window.addEventListener('blur', () => {
        pointerInsideContent = false;
        resetDragState();
        syncCursorPassthrough();
      }, sig);
    }

    shellEl.addEventListener('contextmenu', ev => {
      const nativeBridge = window.__AVALON_NATIVE__;
      if (nativeBridge && typeof nativeBridge.showIslandMenu === 'function') {
        ev.preventDefault();
        ev.stopPropagation();
        clearTimeout(hoverOpenTimer);
        clearTimeout(hoverCloseTimer);
        resetDragState();
        nativeBridge.showIslandMenu(Math.round(ev.screenX || 0), Math.round(ev.screenY || 0));
      }
    });

    // Double-click collapsed pill -> instant main window restore
    surfaceEl.addEventListener('dblclick', ev => {
      if (mode === 'expanded') return;
      ev.preventDefault();
      ev.stopPropagation();
      clearTimeout(hoverOpenTimer);
      clearTimeout(hoverCloseTimer);
      focusMainWindow();
    });

    surfaceEl.addEventListener('click', ev => {
      if (standalone && Date.now() - lastDragAt < 400) {
        ev.preventDefault();
        ev.stopPropagation();
        return;
      }
      if (mode === 'expanded') {
        if (ev.target.closest('button')) return;
        return;
      }
      expandIsland(undefined, {pin: true});
    });

    surfaceEl.addEventListener('keydown', ev => {
      if (ev.target !== surfaceEl) return;
      if (ev.key === 'Enter' || ev.key === ' ') {
        ev.preventDefault();
        if (mode === 'expanded') collapseIsland(true);
        else expandIsland(undefined, {pin: true});
      }
    });

    splitPill.addEventListener('pointerenter', () => {
      const m = computeMetrics(snapshot);
      scheduleHoverOpen(m.splitEvent?.tab || 'services');
    });

    splitPill.addEventListener('click', ev => {
      ev.stopPropagation();
      const m = computeMetrics(snapshot);
      expandIsland(m.splitEvent?.tab || 'services', {pin: true});
    });

    document.addEventListener('pointerdown', ev => {
      if (mode !== 'expanded') return;
      if (!rootHost.contains(ev.target)) collapseIsland(false);
    }, sig);

    document.addEventListener('keydown', ev => {
      if (ev.key === 'Escape' && mode === 'expanded' && !document.querySelector('dialog[open]')) {
        ev.preventDefault();
        collapseIsland(true);
      }
    }, sig);

    if (typeof reducedMotion.addEventListener === 'function') {
      reducedMotion.addEventListener('change', () => {
        if (reducedMotion.matches) {
          cancelSurfaceAnim();
          cancelBridgeAnim();
        }
      }, sig);
    }

    window.addEventListener('avalon:desktop-prefs', ev => {
      if (ev?.detail && typeof ev.detail === 'object') {
        applyDesktopPrefs(ev.detail, {persistLocal: true});
      }
    }, sig);

    if (typeof window.__TAURI__?.event?.listen === 'function') {
      Promise.resolve(window.__TAURI__.event.listen('avalon://desktop-prefs', ev => {
        if (ev?.payload && typeof ev.payload === 'object') {
          applyDesktopPrefs(ev.payload, {persistLocal: true});
        }
      })).then(unlisten => {
        if (typeof unlisten === 'function') tauriPrefsUnlisten = unlisten;
      }).catch(() => {});
    }

    if (standalone && typeof ResizeObserver === 'function') {
      hitObserver = new ResizeObserver(() => reportHitRect());
      hitObserver.observe(surfaceEl);
      hitObserver.observe(splitPill);
      window.addEventListener('resize', () => reportHitRect(), passiveSig);
    }

    document.addEventListener('visibilitychange', () => {
      if (document.hidden) {
        stopClockInterval();
        cancelBridgeAnim();
        cancelSurfaceAnim();
      } else if (isIslandVisible()) {
        startClockInterval();
      }
    }, sig);

    startClockInterval();

    applyMode('idle', {animate: false});
    syncDesktopPrefsFromNative();
    // Deterministic double-rAF handshake eliminating Tauri WebView2 startup white flash
    notifyRendererReady(false);
  }

  function destroy() {
    clearTimeout(hoverOpenTimer);
    clearTimeout(hoverCloseTimer);
    clearTimeout(pulseClearTimer);
    stopClockInterval();
    hoverOpenTimer = null;
    hoverCloseTimer = null;
    pulseClearTimer = null;
    cancelSurfaceAnim();
    cancelBridgeAnim();
    if (hitObserver) {
      hitObserver.disconnect();
      hitObserver = null;
    }
    if (globalAbort) {
      globalAbort.abort();
      globalAbort = null;
    }
    if (typeof tauriPrefsUnlisten === 'function') {
      try { tauriPrefsUnlisten(); } catch { /* ignore */ }
      tauriPrefsUnlisten = null;
    }
    mounted = false;
  }

  window.avalonIsland = {
    mount,
    destroy,
    update,
    open: (tab, opts) => expandIsland(tab, opts),
    close: restoreFocus => collapseIsland(restoreFocus),
    closeStandalone: closeStandaloneIsland,
    pulse,
    classifyHighValuePulse,
    HIGH_VALUE_EVENT_KINDS,
    HOVER_OPEN_DELAY_MS,
    HOVER_CLOSE_DELAY_MS,
    PULSE_DURATION_MS,
    setDock: (nextDock, opts) => setDockMode(nextDock, opts),
    getDock: () => dockMode,
    getDesktopPrefs: () => ({...desktopPrefs}),
    syncDesktopPrefs: syncDesktopPrefsFromNative,
    setDesktopPrefs: updateDesktopPrefs,
    applyDesktopPrefs,
    setIgnoreCursor,
    syncCursorPassthrough,
    setWindowVisible,
    isWindowVisible: () => isIslandVisible(),
    hasClockPolling: () => Boolean(clockInterval),
    syncSurfaceAccessibleName,
    notifyRendererReady,
    isRendererReadySent: () => rendererReadySent,
    isStandalone: () => standalone,
    isExpanded: () => mode === 'expanded',
    getMode: () => mode,
    focusMainWindow,
    solveSpring,
    sampleSpringLinear,
    reportHitRect,
  };

  if (document.readyState === 'complete') {
    mount();
  } else {
    document.addEventListener('DOMContentLoaded', () => mount(), {once: true});
  }
})();
