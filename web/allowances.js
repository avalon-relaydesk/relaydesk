'use strict';

/* Avalon Subscription Allowances & Context Window Anatomy Console (web/allowances.js)
 * Connects to:
 *   GET  /api/allowances
 *   POST /api/allowances/refresh
 *   POST /api/allowances/plans
 *   GET  /api/allowances/settings
 *   POST /api/allowances/settings
 *   GET  /api/context-anatomy
 *   GET  /api/context-anatomy/settings
 *   PUT  /api/context-anatomy/settings
 *   POST /api/context-anatomy/analyze
 *
 * Strict CSP compliant: DOM + SVG DOM APIs only. Zero inline styles, zero style attribute mutations,
 * zero raw HTML injection, zero external links.
 */
(() => {
  const SVG_NS = 'http://www.w3.org/2000/svg';

  const SOURCE_LABELS = Object.freeze({
    header: '网关响应头',
    probe: '本机只读探针',
    ledger: '网关 SQLite 账本',
    plan: '自定义计划',
  });

  const STATUS_LABELS = Object.freeze({
    ok: '配额充裕',
    warning: '接近阈值',
    critical: '临近上限',
    unknown: '待设上限',
  });

  const CATEGORY_LABELS = Object.freeze({
    coding: 'Coding Agent',
    personal: 'Personal Agent',
    api: 'API / 路由',
    subscription: '订阅套餐',
  });

  const SEGMENT_META = Object.freeze([
    {key: 'system', label: 'System 系统指令', cls: 'seg-system'},
    {key: 'mcp_tools', label: 'MCP Tools 工具声明', cls: 'seg-mcp'},
    {key: 'skills', label: 'Skills 技能文本', cls: 'seg-skills'},
    {key: 'files', label: 'Files 代码与材料', cls: 'seg-files'},
    {key: 'tool_output', label: 'Tool Output 工具输出', cls: 'seg-tool-out'},
    {key: 'chat', label: 'Chat 对话正文', cls: 'seg-chat'},
  ]);

  const CTX_LIMIT_MIN = 1024;
  const CTX_LIMIT_MAX = 10_000_000;

  const CTX_PRESETS = Object.freeze([
    {label: '32K', value: 32_000},
    {label: '64K', value: 64_000},
    {label: '128K', value: 128_000},
    {label: '200K', value: 200_000},
    {label: '256K', value: 256_000},
    {label: '512K', value: 512_000},
    {label: '1M', value: 1_000_000},
    {label: '2M', value: 2_000_000},
  ]);

  const LIMIT_SOURCE_LABELS = Object.freeze({
    explicit: '单次指定',
    override: '模型/路由覆盖',
    global: '全局自定义',
    default: '系统默认',
  });

  const RECOMMENDED_DEFAULTS = Object.freeze({
    default_context_limit: 200_000,
    warn_pct: 70,
    compact_suggest_pct: 75,
    crit_pct: 90,
    roundtable_raw_budget_bytes: 24_576,
    roundtable_total_budget_bytes: 48_000,
    saber_max_history_tokens: 6_000,
  });

  let lastAllowances = null;
  let lastAnatomy = null;
  let lastContextSettings = null;
  let knownModelWindows = {};
  let gatewayModelWindows = {};
  let draftOverrides = {};
  let localScanEnabled = true;
  let showingCustomAnatomy = false;
  let activeFilter = 'all'; // 'all' | 'detected' | 'alerts'
  let activeTab = 'quota'; // 'quota' | 'context'
  let ctxFormDirty = false;
  let testerLimitTouched = false;
  let bound = false;
  let busy = false;
  let ctxSaveBusy = false;
  let localScanBusy = false;

  function node(id) {
    return document.getElementById(id);
  }

  function make(tag, text = '', cls = '') {
    const el = document.createElement(tag);
    if (text !== undefined && text !== null && text !== '') el.textContent = text;
    if (cls) el.className = cls;
    return el;
  }

  function svgEl(tag, attrs = {}) {
    const el = document.createElementNS(SVG_NS, tag);
    for (const [k, v] of Object.entries(attrs)) {
      if (v !== undefined && v !== null) el.setAttribute(k, String(v));
    }
    return el;
  }

  function fmtTokens(val) {
    const n = Number(val || 0);
    if (!Number.isFinite(n)) return '0';
    if (n >= 1_000_000) return (n / 1_000_000).toFixed(2) + 'M';
    if (n >= 10_000) return (n / 1_000).toFixed(1) + 'K';
    return Math.round(n).toLocaleString('zh-CN');
  }

  function fmtLimitLabel(val) {
    const n = Number(val);
    if (!Number.isFinite(n) || n <= 0) return '—';
    if (n >= 1_000_000) {
      const m = n / 1_000_000;
      const text = Number.isInteger(m) ? String(m) : m.toFixed(2).replace(/\.?0+$/, '');
      return text + 'M';
    }
    if (n >= 1_000) {
      const k = n / 1_000;
      const text = Number.isInteger(k) ? String(k) : k.toFixed(1).replace(/\.0$/, '');
      return text + 'K';
    }
    return Math.round(n).toLocaleString('zh-CN');
  }

  function fmtAmount(val, unit) {
    if (val === null || val === undefined) return '未设限';
    const n = Number(val);
    if (!Number.isFinite(n)) return '—';
    if (unit === 'usd') return '$' + (n >= 10 ? n.toFixed(2) : n.toFixed(4));
    if (unit === 'pct') return n.toFixed(1) + '%';
    if (unit === 'requests') return fmtTokens(n) + ' req';
    return fmtTokens(n) + ' tok';
  }

  function fmtCountdown(sec) {
    const s = Math.max(0, Math.round(Number(sec || 0)));
    if (s <= 0) return '即将重置';
    const days = Math.floor(s / 86400);
    const hours = Math.floor((s % 86400) / 3600);
    const mins = Math.floor((s % 3600) / 60);
    if (days > 0) return `${days}天 ${hours}小时后重置`;
    if (hours > 0) return `${hours}小时 ${mins}分后重置`;
    if (mins > 0) return `${mins}分钟后重置`;
    return `${s}秒后重置`;
  }

  function extractWindowInt(entry) {
    if (typeof entry === 'number') {
      return Number.isFinite(entry) && entry > 0 ? Math.round(entry) : null;
    }
    if (entry && typeof entry === 'object') {
      const raw = entry.context_window ?? entry.max_context ?? entry.window ?? entry.limit;
      const num = Number(raw);
      return Number.isFinite(num) && num > 0 ? Math.round(num) : null;
    }
    return null;
  }

  function lookupModelWindow(rawKey) {
    const key = String(rawKey || '').trim().toLowerCase();
    if (!key) return null;

    // 1. Live gateway routes take priority
    for (const [gwKey, gwVal] of Object.entries(gatewayModelWindows || {})) {
      const win = extractWindowInt(gwVal);
      if (!win) continue;
      if (gwKey.toLowerCase() === key) {
        return {window: win, source: 'gateway', matchedKey: gwKey};
      }
    }

    // 2. Known model reference table (exact -> longest prefix/wildcard -> substring)
    let exact = null;
    let bestPrefix = null;
    let bestSub = null;
    for (const [mKey, mVal] of Object.entries(knownModelWindows || {})) {
      const win = extractWindowInt(mVal);
      if (!win) continue;
      const norm = mKey.toLowerCase();
      if (norm === key) {
        exact = {window: win, source: 'known', matchedKey: mKey};
        break;
      }
      const cleanPrefix = norm.endsWith('*') ? norm.slice(0, -1) : norm;
      if (!cleanPrefix) continue;
      if (key.startsWith(cleanPrefix)) {
        if (!bestPrefix || cleanPrefix.length > bestPrefix.len) {
          bestPrefix = {window: win, source: 'known', matchedKey: mKey, len: cleanPrefix.length};
        }
      } else if (key.includes(cleanPrefix)) {
        if (!bestSub || cleanPrefix.length > bestSub.len) {
          bestSub = {window: win, source: 'known', matchedKey: mKey, len: cleanPrefix.length};
        }
      }
    }
    return exact || bestPrefix || bestSub || null;
  }

  function resolveEffectiveLimit(data) {
    const direct = Number(data?.context_limit);
    if (Number.isFinite(direct) && direct >= CTX_LIMIT_MIN) return Math.round(direct);
    const saved = Number(lastContextSettings?.default_context_limit);
    if (Number.isFinite(saved) && saved >= CTX_LIMIT_MIN) return Math.round(saved);
    return null;
  }

  function buildProgressSvg(usedPct, tone) {
    const pct = Math.max(0, Math.min(100, Number(usedPct || 0)));
    const width = 240;
    const fillW = Math.round((pct / 100) * width * 10) / 10;
    const svg = svgEl('svg', {
      viewBox: `0 0 ${width} 10`,
      class: 'allow-bar-svg',
      role: 'img',
      'aria-label': `已消耗 ${pct.toFixed(1)}%`,
      preserveAspectRatio: 'none',
    });
    svg.append(
      svgEl('rect', {x: 0, y: 0, width, height: 10, rx: 5, class: 'allow-bar-track'}),
      svgEl('rect', {x: 0, y: 0, width: fillW, height: 10, rx: 5, class: 'allow-bar-fill tone-' + tone}),
    );
    return svg;
  }

  function buildScoreRing(score, title, subtitle) {
    const val = Math.max(0, Math.min(100, Math.round(Number(score ?? 0))));
    const radius = 34;
    const circ = 2 * Math.PI * radius;
    const offset = circ * (1 - val / 100);
    const tone = val >= 80 ? 'good' : val >= 55 ? 'mid' : 'low';

    const wrap = make('div', '', 'ctx-score-card tone-' + tone);
    const svg = svgEl('svg', {
      viewBox: '0 0 88 88',
      class: 'ctx-ring-svg',
      role: 'img',
      'aria-label': `${title} ${val} 分`,
    });
    svg.append(
      svgEl('circle', {cx: 44, cy: 44, r: radius, class: 'ctx-ring-bg'}),
      svgEl('circle', {
        cx: 44,
        cy: 44,
        r: radius,
        class: 'ctx-ring-fg tone-' + tone,
        'stroke-dasharray': circ.toFixed(2),
        'stroke-dashoffset': offset.toFixed(2),
        transform: 'rotate(-90 44 44)',
      }),
    );
    const numText = svgEl('text', {x: 44, y: 49, 'text-anchor': 'middle', class: 'ctx-ring-num'});
    numText.textContent = String(val);
    svg.append(numText);

    const copy = make('div', '', 'ctx-score-copy');
    copy.append(make('strong', title), make('small', subtitle, 'muted'));
    wrap.append(svg, copy);
    return wrap;
  }

  function resolveSegment(segByKey, key) {
    if (!segByKey || !key) return null;
    return segByKey[key]
      || segByKey[key + '_tokens']
      || (key.endsWith('_tokens') ? segByKey[key.slice(0, -7)] : null)
      || null;
  }

  function buildStackedBar(segments, totalTokens) {
    const total = Math.max(1, Number(totalTokens || 0));
    const width = 600;
    const svg = svgEl('svg', {
      viewBox: `0 0 ${width} 20`,
      class: 'ctx-stacked-svg',
      role: 'img',
      'aria-label': `上下文 Token 结构占比，总计 ${fmtTokens(totalTokens)} tokens`,
      preserveAspectRatio: 'none',
    });
    svg.append(svgEl('rect', {x: 0, y: 0, width, height: 20, rx: 10, class: 'ctx-stacked-bg'}));

    if (totalTokens > 0) {
      let cursor = 0;
      const segByKey = Object.fromEntries((segments || []).map(s => [s.key, s]));
      for (const meta of SEGMENT_META) {
        const seg = resolveSegment(segByKey, meta.key);
        const toks = Number(seg?.tokens || 0);
        if (toks <= 0) continue;
        const w = Math.max(3, (toks / total) * width);
        const clampedW = Math.min(w, width - cursor);
        if (clampedW <= 0) break;
        const rect = svgEl('rect', {
          x: cursor.toFixed(1),
          y: 0,
          width: clampedW.toFixed(1),
          height: 20,
          class: 'ctx-seg ' + meta.cls,
        });
        const t = svgEl('title');
        t.textContent = `${meta.label}: ${fmtTokens(toks)} tok (${Number(seg?.pct || 0).toFixed(1)}%)`;
        rect.append(t);
        svg.append(rect);
        cursor += clampedW;
      }
    }
    return svg;
  }

  function renderLocalScanToggle(enabled) {
    localScanEnabled = enabled !== false;
    const btn = node('allow-local-scan-toggle');
    const desc = node('allow-local-scan-desc');
    if (btn) {
      btn.setAttribute('aria-checked', String(localScanEnabled));
      btn.textContent = localScanEnabled ? '已开启' : '已关闭';
      btn.disabled = localScanBusy;
    }
    if (desc) {
      desc.textContent = localScanEnabled
        ? '仅在本地只读提取各工具的纯数值用量与重置时间戳，零凭据、零正文、绝不外发。'
        : '本机只读扫描已暂停，仅保留网关响应头、SQLite 账本与自定义配额计划；随时可重新开启。';
    }
  }

  function renderSummary(data) {
    if (typeof data?.local_scan_enabled === 'boolean') {
      renderLocalScanToggle(data.local_scan_enabled);
    }
    const host = node('allow-kpis');
    if (!host) return;
    const s = data?.summary || {};
    const cards = [
      {label: '已跟踪订阅', value: String(s.total_subscriptions ?? 0), sub: `本机检出 ${s.detected_count ?? 0} 项`, tone: 'blue'},
      {label: '配额健康', value: String(s.ok_count ?? 0), sub: '已配置上限且充裕', tone: 'emerald'},
      {label: '预警提醒', value: String(s.warning_count ?? 0), sub: '超过警告阈值', tone: 'gold'},
      {label: '临近上限', value: String(s.critical_count ?? 0), sub: '建议网关自动分流', tone: s.critical_count > 0 ? 'crimson' : 'violet'},
    ];
    host.replaceChildren(...cards.map(c => {
      const card = make('div', '', 'gw-kpi-card allow-kpi tone-' + c.tone);
      card.append(
        make('span', c.label, 'gw-kpi-label'),
        make('strong', c.value, 'gw-kpi-value'),
        make('span', c.sub, 'gw-kpi-sub'),
      );
      return card;
    }));
  }

  function prefillPlanForm(sub) {
    if (!sub) return;
    const idEl = node('allow-plan-id');
    const nameEl = node('allow-plan-name');
    const unitEl = node('allow-plan-unit');
    const l5El = node('allow-plan-5h');
    const l7El = node('allow-plan-7d');
    const lmEl = node('allow-plan-monthly');
    const warnEl = node('allow-plan-warn');
    const critEl = node('allow-plan-crit');
    if (idEl) idEl.value = sub.id || '';
    if (nameEl) nameEl.value = sub.name || '';
    const w5 = (sub.windows || []).find(w => w.label === '5h');
    const w7 = (sub.windows || []).find(w => w.label === '7d');
    const wm = (sub.windows || []).find(w => w.label === 'monthly');
    if (unitEl) unitEl.value = (w5?.unit || w7?.unit || wm?.unit || 'tokens');
    if (l5El) l5El.value = w5?.limit != null ? String(w5.limit) : '';
    if (l7El) l7El.value = w7?.limit != null ? String(w7.limit) : '';
    if (lmEl) lmEl.value = wm?.limit != null ? String(wm.limit) : '';
    if (warnEl) warnEl.value = String(sub.warning_pct ?? 80);
    if (critEl) critEl.value = String(sub.critical_pct ?? 95);
    const fold = node('allow-plan-fold');
    if (fold) fold.open = true;
    idEl?.focus();
  }

  function renderSubscriptions(data) {
    const host = node('allow-cards');
    const countBadge = node('allow-count-badge');
    if (!host) return;
    const all = Array.isArray(data?.subscriptions) ? data.subscriptions : [];
    const filtered = all.filter(sub => {
      if (activeFilter === 'detected') return Boolean(sub.detected);
      if (activeFilter === 'alerts') return sub.status === 'warning' || sub.status === 'critical' || (sub.alerts && sub.alerts.length > 0);
      return true;
    });

    if (countBadge) {
      countBadge.textContent = `显示 ${filtered.length} / ${all.length} 项订阅`;
    }

    if (!filtered.length) {
      host.replaceChildren(make('div', '当前筛选条件下没有匹配的订阅记录。', 'gw-empty-box muted'));
      return;
    }

    host.replaceChildren(...filtered.map(sub => {
      const statusKey = Object.hasOwn(STATUS_LABELS, sub.status) ? sub.status : 'unknown';
      const card = make('article', '', `allow-card status-${statusKey}` + (sub.detected ? ' is-detected' : ' is-undetected'));

      const head = make('div', '', 'allow-card-head');
      const titleWrap = make('div', '', 'allow-card-title');
      const nameRow = make('div', '', 'allow-card-name-row');
      nameRow.append(
        make('strong', sub.name || sub.id),
        make('span', sub.id, 'pill allow-id-pill'),
      );
      const subRow = make('div', '', 'allow-card-badges');
      subRow.append(
        make('span', CATEGORY_LABELS[sub.category] || sub.category || '订阅', 'pill allow-cat-pill'),
        make('span', SOURCE_LABELS[sub.source] || sub.source || '探针', 'pill allow-src-pill'),
        make('span', sub.detected ? '本机已检出' : '未检出', 'pill ' + (sub.detected ? 'allow-det-yes' : 'allow-det-no')),
      );
      titleWrap.append(nameRow, subRow);

      const rightHead = make('div', '', 'allow-card-right');
      rightHead.append(make('span', STATUS_LABELS[statusKey], 'pill allow-status-pill is-' + statusKey));
      const capBtn = make('button', '设上限', 'quiet allow-cap-btn');
      capBtn.type = 'button';
      capBtn.addEventListener('click', () => prefillPlanForm(sub));
      rightHead.append(capBtn);
      head.append(titleWrap, rightHead);

      const winBox = make('div', '', 'allow-windows');
      const windows = Array.isArray(sub.windows) ? sub.windows : [];
      if (!windows.length) {
        winBox.append(make('p', '暂未采集到该订阅的窗口消耗；点击右上角「设上限」可配置 5h / 7d 计划配额。', 'muted allow-no-win'));
      } else {
        for (const w of windows) {
          const wRow = make('div', '', 'allow-win-row');
          const hasLimit = w.limit !== null && w.limit !== undefined && Number(w.limit) > 0 && w.remaining_pct !== null && w.remaining_pct !== undefined;
          const remPct = hasLimit ? Math.max(0, Math.min(100, Number(w.remaining_pct))) : null;
          const usedPct = hasLimit ? Math.max(0, Math.min(100, 100 - remPct)) : 0;

          let barTone = 'blue';
          if (hasLimit) {
            if (usedPct >= (sub.critical_pct ?? 95)) barTone = 'critical';
            else if (usedPct >= (sub.warning_pct ?? 80)) barTone = 'warning';
            else barTone = 'ok';
          } else {
            barTone = 'neutral';
          }

          const wTop = make('div', '', 'allow-win-top');
          const leftLabel = make('div', '', 'allow-win-left');
          leftLabel.append(
            make('span', `${w.label} 窗口`, 'allow-win-label'),
            make('span', `${fmtAmount(w.used, w.unit)} / ${fmtAmount(w.limit, w.unit)}`, 'allow-win-usage'),
          );
          const rightLabel = make('div', '', 'allow-win-right');
          if (hasLimit) {
            rightLabel.append(make('strong', `剩余 ${remPct.toFixed(1)}%`, 'allow-win-rem tone-' + barTone));
          } else {
            rightLabel.append(make('span', '无上限基准', 'muted'));
          }
          wTop.append(leftLabel, rightLabel);

          const wMeta = make('div', '', 'allow-win-meta');
          wMeta.append(make('span', fmtCountdown(w.resets_in_s), 'muted'));
          if (w.pace_delta_pct !== null && w.pace_delta_pct !== undefined) {
            const delta = Number(w.pace_delta_pct);
            const sign = delta > 0 ? '+' : '';
            const paceTone = delta >= 15 ? 'ahead' : delta <= -5 ? 'behind' : 'even';
            const paceWord = delta >= 15 ? '偏快' : delta <= -5 ? '充裕' : '均衡';
            wMeta.append(make('span', `速率 ${sign}${delta.toFixed(1)}% · ${paceWord}`, 'pill allow-pace-pill is-' + paceTone));
          }

          wRow.append(wTop, buildProgressSvg(usedPct, barTone), wMeta);
          winBox.append(wRow);
        }
      }

      card.append(head, winBox);

      if (sub.id === 'codex' && Object.hasOwn(sub, 'rate_limit_reported_at')) {
        const ts = sub.rate_limit_reported_at;
        const reported = Number.isSafeInteger(ts) && ts > 0
          ? new Date(ts * 1000).toLocaleString() : '时间未知';
        card.append(make('p', 'Codex 最近上报 · ' + reported +
          '。刷新只重读本机记录。重置后，等 Codex 写入新用量再查看。', 'allow-report-note'));
      }

      if (Array.isArray(sub.alerts) && sub.alerts.length) {
        const alertList = make('ul', '', 'allow-alert-list');
        for (const msg of sub.alerts) alertList.append(make('li', msg));
        card.append(alertList);
      }

      return card;
    }));
  }

  function setCtxSettingsStatus(message, isError = false) {
    const el = node('ctx-settings-status');
    if (!el) return;
    el.textContent = message || '';
    el.classList.toggle('is-error', Boolean(isError));
  }

  function syncPresetButtons(activeVal) {
    const host = node('ctx-preset-pills');
    if (!host) return;
    if (!host.childElementCount) {
      const buttons = CTX_PRESETS.map(p => {
        const b = make('button', p.label, 'ctx-preset-pill');
        b.type = 'button';
        b.dataset.presetValue = String(p.value);
        b.setAttribute('aria-pressed', 'false');
        b.addEventListener('click', () => {
          const inp = node('ctx-default-limit');
          if (inp) inp.value = String(p.value);
          ctxFormDirty = true;
          syncPresetButtons(p.value);
          updateGlobalLimitPreview();
        });
        return b;
      });
      host.replaceChildren(...buttons);
    }
    const targetNum = Number(activeVal);
    for (const b of host.querySelectorAll('button[data-preset-value]')) {
      const matched = Number.isFinite(targetNum) && Number(b.dataset.presetValue) === targetNum;
      b.setAttribute('aria-pressed', String(matched));
    }
  }

  function populateKnownModelsDatalist() {
    const list = node('ctx-known-models-list');
    if (!list) return;
    const seen = new Set();
    const opts = [];
    for (const [gwKey, gwVal] of Object.entries(gatewayModelWindows || {})) {
      const win = extractWindowInt(gwVal);
      if (!gwKey || seen.has(gwKey)) continue;
      seen.add(gwKey);
      const opt = document.createElement('option');
      opt.value = gwKey;
      opt.label = win ? `网关路由 · 声明窗口 ${fmtLimitLabel(win)}` : '网关路由';
      opts.push(opt);
    }
    for (const [mKey, mVal] of Object.entries(knownModelWindows || {})) {
      const win = extractWindowInt(mVal);
      if (!mKey || seen.has(mKey)) continue;
      seen.add(mKey);
      const opt = document.createElement('option');
      opt.value = mKey;
      opt.label = win ? `参考窗口 ${fmtLimitLabel(win)}` : '';
      opts.push(opt);
    }
    list.replaceChildren(...opts);
  }

  function updateGlobalLimitPreview() {
    const inp = node('ctx-default-limit');
    const badge = node('ctx-default-limit-fmt');
    const warnEl = node('ctx-global-window-warn');
    const val = Number(inp?.value);
    const valid = Number.isFinite(val) && val >= CTX_LIMIT_MIN && val <= CTX_LIMIT_MAX;

    if (badge) {
      badge.textContent = valid ? `≈ ${fmtLimitLabel(val)} tokens` : '需介于 1,024 ~ 10,000,000';
      badge.classList.toggle('is-warn', !valid);
    }
    syncPresetButtons(valid ? Math.round(val) : NaN);

    if (warnEl) {
      const smallerRoutes = [];
      if (valid) {
        for (const [gwKey, gwVal] of Object.entries(gatewayModelWindows || {})) {
          const win = extractWindowInt(gwVal);
          if (win && val > win && !Object.hasOwn(draftOverrides, gwKey)) {
            smallerRoutes.push(`${gwKey} (${fmtLimitLabel(win)})`);
          }
        }
      }
      if (smallerRoutes.length) {
        const preview = smallerRoutes.slice(0, 3).join('、') + (smallerRoutes.length > 3 ? ` 等 ${smallerRoutes.length} 项` : '');
        warnEl.textContent = `⚠ 当前全局上限 (${fmtLimitLabel(val)}) 高于部分网关路由声明的真实窗口：${preview}。仅作提醒，仍可保存，或为该路由单独添加覆盖。`;
        warnEl.hidden = false;
      } else {
        warnEl.textContent = '';
        warnEl.hidden = true;
      }
    }
  }

  function updateOverrideAddHint() {
    const hintEl = node('ctx-override-hint');
    if (!hintEl) return;
    const key = (node('ctx-override-model')?.value || '').trim();
    const rawLim = Number(node('ctx-override-limit')?.value);
    const hasLim = Number.isFinite(rawLim) && rawLim > 0;
    const info = lookupModelWindow(key);

    if (!key) {
      hintEl.textContent = '';
      hintEl.hidden = true;
      hintEl.classList.remove('is-warn');
      return;
    }

    if (info && hasLim && rawLim > info.window) {
      const srcWord = info.source === 'gateway' ? '网关路由声明窗口' : '模型参考窗口';
      hintEl.textContent = `⚠ 设定值 (${fmtLimitLabel(rawLim)}) 高于${srcWord} (${fmtLimitLabel(info.window)})；仅作黄字提示，仍允许添加并保存。`;
      hintEl.classList.add('is-warn');
      hintEl.hidden = false;
      return;
    }

    if (info) {
      const srcWord = info.source === 'gateway' ? '网关路由' : '内置模型表';
      hintEl.textContent = `已识别 ${info.matchedKey}：真实窗口 ${fmtLimitLabel(info.window)} tokens（来源：${srcWord}）。`;
      hintEl.classList.remove('is-warn');
      hintEl.hidden = false;
      return;
    }

    if (hasLim && (rawLim < CTX_LIMIT_MIN || rawLim > CTX_LIMIT_MAX)) {
      hintEl.textContent = `上限须在 ${CTX_LIMIT_MIN.toLocaleString('zh-CN')} ~ ${CTX_LIMIT_MAX.toLocaleString('zh-CN')} 之间。`;
      hintEl.classList.add('is-warn');
      hintEl.hidden = false;
      return;
    }

    hintEl.textContent = '';
    hintEl.hidden = true;
    hintEl.classList.remove('is-warn');
  }

  function renderOverridesList() {
    const host = node('ctx-overrides-list');
    if (!host) return;
    const entries = Object.entries(draftOverrides || {});
    if (!entries.length) {
      host.replaceChildren(make('p', '暂无按模型 / 网关路由覆盖，所有模型默认继承上方全局上限。', 'muted ctx-overrides-empty'));
      return;
    }

    host.replaceChildren(...entries.map(([key, limitVal]) => {
      const numLimit = Number(limitVal);
      const info = lookupModelWindow(key);
      const exceeds = Boolean(info && Number.isFinite(numLimit) && numLimit > info.window);

      const row = make('div', '', 'ctx-override-row' + (exceeds ? ' is-exceeds' : ''));

      const meta = make('div', '', 'ctx-override-meta');
      meta.append(make('code', key, 'ctx-override-key'));
      if (info) {
        const srcText = info.source === 'gateway' ? '网关窗口' : '模型窗口';
        meta.append(make('span', `${srcText} ${fmtLimitLabel(info.window)}`, 'pill gw-stat-chip'));
      }
      if (exceeds) {
        meta.append(make('span', `⚠ 超出声明窗口 (${fmtLimitLabel(info.window)})`, 'pill ctx-warn-pill'));
      }

      const controls = make('div', '', 'ctx-override-controls');
      const limInput = document.createElement('input');
      limInput.type = 'number';
      limInput.min = String(CTX_LIMIT_MIN);
      limInput.max = String(CTX_LIMIT_MAX);
      limInput.step = '1';
      limInput.value = String(numLimit);
      limInput.className = 'ctx-override-num';
      limInput.setAttribute('aria-label', `${key} 上下文上限 tokens`);

      const fmtTag = make('span', fmtLimitLabel(numLimit), 'ctx-override-fmt');
      limInput.addEventListener('change', () => {
        const nextVal = Math.round(Number(limInput.value));
        if (!Number.isFinite(nextVal) || nextVal < CTX_LIMIT_MIN || nextVal > CTX_LIMIT_MAX) {
          limInput.value = String(draftOverrides[key]);
          setCtxSettingsStatus(`覆盖值须在 ${CTX_LIMIT_MIN} ~ ${CTX_LIMIT_MAX} 之间。`, true);
          return;
        }
        draftOverrides[key] = nextVal;
        ctxFormDirty = true;
        renderOverridesList();
        updateGlobalLimitPreview();
      });

      const delBtn = make('button', '移除', 'quiet ctx-override-del');
      delBtn.type = 'button';
      delBtn.addEventListener('click', () => {
        delete draftOverrides[key];
        ctxFormDirty = true;
        renderOverridesList();
        updateGlobalLimitPreview();
      });

      controls.append(limInput, fmtTag, delBtn);
      row.append(meta, controls);
      return row;
    }));
  }

  function applySettingsToForm(payload, forceOverwrite = false) {
    if (!payload || typeof payload !== 'object') return;
    const settings = payload.settings && typeof payload.settings === 'object' ? payload.settings : payload;
    lastContextSettings = settings;
    if (payload.model_windows && typeof payload.model_windows === 'object') {
      knownModelWindows = payload.model_windows;
    }
    if (payload.gateway_windows && typeof payload.gateway_windows === 'object') {
      gatewayModelWindows = payload.gateway_windows;
    }
    populateKnownModelsDatalist();

    if (ctxFormDirty && !forceOverwrite) {
      updateGlobalLimitPreview();
      return;
    }

    const defLimit = Number(settings.default_context_limit);
    const limitInp = node('ctx-default-limit');
    if (limitInp && Number.isFinite(defLimit) && defLimit >= CTX_LIMIT_MIN) {
      limitInp.value = String(Math.round(defLimit));
    }

    const warnInp = node('ctx-warn-pct');
    const compInp = node('ctx-compact-pct');
    const critInp = node('ctx-crit-pct');
    if (warnInp && settings.warn_pct !== undefined) warnInp.value = String(settings.warn_pct);
    if (compInp && settings.compact_suggest_pct !== undefined) compInp.value = String(settings.compact_suggest_pct);
    if (critInp && settings.crit_pct !== undefined) critInp.value = String(settings.crit_pct);

    const rtRawInp = node('ctx-rt-raw-bytes');
    const rtTotInp = node('ctx-rt-total-bytes');
    const saberInp = node('ctx-saber-history-tokens');
    if (rtRawInp && settings.roundtable_raw_budget_bytes !== undefined) {
      rtRawInp.value = String(settings.roundtable_raw_budget_bytes);
    }
    if (rtTotInp && settings.roundtable_total_budget_bytes !== undefined) {
      rtTotInp.value = String(settings.roundtable_total_budget_bytes);
    }
    if (saberInp && settings.saber_max_history_tokens !== undefined) {
      saberInp.value = String(settings.saber_max_history_tokens);
    }

    const rawOverrides = settings.model_overrides && typeof settings.model_overrides === 'object'
      ? settings.model_overrides
      : {};
    draftOverrides = {};
    for (const [k, v] of Object.entries(rawOverrides)) {
      const n = Math.round(Number(v));
      if (k && Number.isFinite(n) && n >= CTX_LIMIT_MIN && n <= CTX_LIMIT_MAX) {
        draftOverrides[k] = n;
      }
    }
    ctxFormDirty = false;
    renderOverridesList();
    updateGlobalLimitPreview();
    updateOverrideAddHint();

    const effPill = node('ctx-effective-pill');
    if (effPill && Number.isFinite(defLimit) && defLimit >= CTX_LIMIT_MIN) {
      effPill.textContent = `全局上限 ${fmtLimitLabel(defLimit)}`;
    }
  }

  function renderContextAnatomy(data, containerPrefix = 'ctx') {
    const scoresHost = node(containerPrefix + '-scores');
    const barHost = node(containerPrefix + '-bar-host');
    const legendHost = node(containerPrefix + '-legend');
    const tipsHost = node(containerPrefix + '-tips');
    const sourcesHost = node(containerPrefix + '-sources');
    if (!scoresHost || !barHost) return;

    const total = Number(data?.total_tokens || 0);
    const limit = resolveEffectiveLimit(data);
    const util = Number(data?.utilization_pct || 0);
    const cached = Number(data?.cached_tokens || 0);
    const cacheScore = Number(data?.cache_score ?? 0);
    const leanScore = Number(data?.leanness_score ?? 0);
    const limitSource = LIMIT_SOURCE_LABELS[data?.limit_source] || '';
    const modelMax = Number(data?.model_max_context);
    const hasModelMax = Number.isFinite(modelMax) && modelMax > 0;
    const exceedsWindow = Boolean(data?.exceeds_model_window);

    if (containerPrefix === 'ctx') {
      const effPill = node('ctx-effective-pill');
      if (effPill) {
        effPill.textContent = limit ? `生效上限 ${fmtLimitLabel(limit)}` : '待配置上限';
      }
      const srcBadge = node('ctx-settings-source-badge');
      if (srcBadge) {
        const parts = [];
        if (limitSource) parts.push(`来源：${limitSource}`);
        if (hasModelMax) parts.push(`模型窗口 ${fmtLimitLabel(modelMax)}`);
        srcBadge.textContent = parts.join(' · ');
        srcBadge.hidden = parts.length === 0;
      }
      const warnBanner = node('ctx-anatomy-warn');
      if (warnBanner) {
        if (exceedsWindow && limit && hasModelMax) {
          warnBanner.textContent = `⚠ 当前生效上限 (${fmtLimitLabel(limit)}) 超出模型真实窗口 (${fmtLimitLabel(modelMax)})；仅作估算提醒，实际发送时可能被上游按模型窗口截断。`;
          warnBanner.hidden = false;
        } else {
          warnBanner.textContent = '';
          warnBanner.hidden = true;
        }
      }
      const testerInput = node('ctx-input-limit');
      if (testerInput && limit) {
        testerInput.placeholder = String(limit);
        if (!testerLimitTouched) testerInput.value = String(limit);
      }
    }

    const summaryCard = make('div', '', 'ctx-total-card');
    const subText = limit
      ? `占 ${fmtLimitLabel(limit)} 上限的 ${util.toFixed(1)}% · 缓存命中 ${fmtTokens(cached)} tok${limitSource ? ` · ${limitSource}` : ''}`
      : `缓存命中 ${fmtTokens(cached)} tok`;
    summaryCard.append(
      make('span', '当前窗口估算总量', 'gw-kpi-label'),
      make('strong', `${fmtTokens(total)} tok`, 'gw-kpi-value'),
      make('span', subText, 'gw-kpi-sub'),
    );

    scoresHost.replaceChildren(
      summaryCard,
      buildScoreRing(cacheScore, '缓存命中评分', 'Cache Score (0-100)'),
      buildScoreRing(leanScore, '精简效率评分', 'Leanness Score (0-100)'),
    );

    const segments = Array.isArray(data?.segments) ? data.segments : [];
    barHost.replaceChildren(buildStackedBar(segments, total));

    if (legendHost) {
      const segByKey = Object.fromEntries(segments.map(s => [s.key, s]));
      legendHost.replaceChildren(...SEGMENT_META.map(meta => {
        const seg = resolveSegment(segByKey, meta.key) || {tokens: 0, pct: 0};
        const chip = make('div', '', 'ctx-legend-item');
        chip.append(
          make('span', '', 'ctx-legend-swatch ' + meta.cls),
          make('span', meta.label, 'ctx-legend-label'),
          make('strong', `${fmtTokens(seg.tokens)} (${Number(seg.pct || 0).toFixed(1)}%)`, 'ctx-legend-val'),
        );
        return chip;
      }));
    }

    if (tipsHost) {
      const tips = Array.isArray(data?.tips) ? data.tips : [];
      if (!tips.length) {
        tipsHost.replaceChildren(make('p', '当前上下文结构清晰紧凑，暂无冗余告警。', 'muted'));
      } else {
        const ul = make('ul', '', 'ctx-tips-list');
        for (const tip of tips) ul.append(make('li', tip));
        tipsHost.replaceChildren(ul);
      }
    }

    if (sourcesHost && data?.sources) {
      const src = data.sources;
      const gw = data.gateway_recent || {};
      const chips = [
        `活跃圆桌 ${src.active_roundtables ?? 0}`,
        `进行中交接 ${src.active_handoffs ?? 0}`,
        `近期网关请求 ${src.recent_gateway_requests ?? 0}`,
        gw.request_count ? `网关平均 Prompt ${fmtTokens(gw.avg_prompt_tokens)} tok · 缓存率 ${Number(gw.cache_hit_pct || 0).toFixed(1)}%` : '网关暂无近期样本',
      ];
      sourcesHost.replaceChildren(...chips.map(c => make('span', c, 'pill gw-stat-chip')));
    }
  }

  function setActiveTab(tab) {
    activeTab = tab === 'context' ? 'context' : 'quota';
    const tabBar = node('allow-tabs');
    if (tabBar) {
      for (const b of tabBar.querySelectorAll('button[data-tab]')) {
        const sel = b.dataset.tab === activeTab;
        b.setAttribute('aria-selected', String(sel));
        b.removeAttribute('aria-pressed');
        b.tabIndex = sel ? 0 : -1;
      }
    }
    const qPanel = node('allow-panel-quota');
    const cPanel = node('allow-panel-context');
    const filters = node('allow-filters');
    if (qPanel) qPanel.hidden = activeTab !== 'quota';
    if (cPanel) cPanel.hidden = activeTab !== 'context';
    if (filters) filters.hidden = activeTab !== 'quota';
  }

  function addDraftOverrideFromInputs(silentIfEmpty = false) {
    const modelInp = node('ctx-override-model');
    const limitInp = node('ctx-override-limit');
    const key = (modelInp?.value || '').trim();
    const rawLimit = (limitInp?.value || '').trim();
    if (!key && !rawLimit) return {ok: true, added: false};
    if (!key) {
      if (!silentIfEmpty) setCtxSettingsStatus('请输入或选择模型名称 / 网关路由别名。', true);
      return {ok: false, added: false};
    }
    const num = Math.round(Number(rawLimit));
    if (!Number.isFinite(num) || num < CTX_LIMIT_MIN || num > CTX_LIMIT_MAX) {
      setCtxSettingsStatus(`覆盖上限须在 ${CTX_LIMIT_MIN.toLocaleString('zh-CN')} ~ ${CTX_LIMIT_MAX.toLocaleString('zh-CN')} 之间。`, true);
      return {ok: false, added: false};
    }
    draftOverrides[key] = num;
    ctxFormDirty = true;
    if (modelInp) modelInp.value = '';
    if (limitInp) limitInp.value = '';
    renderOverridesList();
    updateGlobalLimitPreview();
    updateOverrideAddHint();
    setCtxSettingsStatus(`已加入覆盖：${key} → ${fmtLimitLabel(num)}（点击「保存设置」生效）。`);
    return {ok: true, added: true};
  }

  async function safeFetchContextSettings() {
    try {
      return await api('/context-anatomy/settings');
    } catch (err) {
      if (err && err.status === 401) throw err;
      return null;
    }
  }

  function bindEvents() {
    if (bound) return;
    bound = true;

    const tabBar = node('allow-tabs');
    if (tabBar) {
      tabBar.addEventListener('click', ev => {
        const btn = ev.target.closest('button[data-tab]');
        if (!btn) return;
        setActiveTab(btn.dataset.tab || 'quota');
      });
      tabBar.addEventListener('keydown', ev => {
        if (ev.key !== 'ArrowLeft' && ev.key !== 'ArrowRight') return;
        const btns = Array.from(tabBar.querySelectorAll('button[data-tab]'));
        if (btns.length < 2) return;
        const idx = btns.indexOf(document.activeElement);
        if (idx < 0) return;
        ev.preventDefault();
        const next = btns[(idx + (ev.key === 'ArrowRight' ? 1 : btns.length - 1)) % btns.length];
        setActiveTab(next.dataset.tab || 'quota');
        next.focus();
      });
    }

    const localScanBtn = node('allow-local-scan-toggle');
    if (localScanBtn) {
      localScanBtn.addEventListener('click', async () => {
        if (localScanBusy) return;
        const nextEnabled = !localScanEnabled;
        localScanBusy = true;
        localScanBtn.disabled = true;
        statusLine('allow-state', nextEnabled ? '正在开启本机只读额度统计…' : '正在暂停本机只读额度统计…');
        try {
          const res = await api('/allowances/settings', {local_scan_enabled: nextEnabled}, 'POST');
          const confirmed = typeof res?.local_scan_enabled === 'boolean' ? res.local_scan_enabled : nextEnabled;
          renderLocalScanToggle(confirmed);
          if (res && Array.isArray(res.subscriptions)) {
            lastAllowances = res;
            renderSummary(res);
            renderSubscriptions(res);
          } else {
            const fresh = await api('/allowances');
            lastAllowances = fresh;
            renderSummary(fresh);
            renderSubscriptions(fresh);
          }
          statusLine('allow-state', confirmed ? '已开启本机只读额度统计（仅纯数值，零正文）。' : '已关闭本机只读额度统计。');
          if (typeof syncSaberStatus === 'function') syncSaberStatus();
          if (typeof updateDynamicIsland === 'function') updateDynamicIsland();
        } catch (err) {
          renderLocalScanToggle(localScanEnabled);
          statusLine('allow-state', err.message || '切换本机只读额度统计开关失败', true);
        } finally {
          localScanBusy = false;
          localScanBtn.disabled = false;
        }
      });
    }

    const refreshBtn = node('allow-refresh');
    if (refreshBtn) {
      refreshBtn.addEventListener('click', async () => {
        if (busy) return;
        busy = true;
        refreshBtn.disabled = true;
        statusLine('allow-state', '正在刷新探针…');
        try {
          const [allowRes, ctxRes, settingsRes] = await Promise.all([
            api('/allowances/refresh', {}),
            api('/context-anatomy'),
            safeFetchContextSettings(),
          ]);
          lastAllowances = allowRes;
          lastAnatomy = ctxRes;
          showingCustomAnatomy = false;
          if (settingsRes) applySettingsToForm(settingsRes, false);
          renderSummary(allowRes);
          renderSubscriptions(allowRes);
          renderContextAnatomy(ctxRes);
          statusLine('allow-state', '已重读本机记录。额度以最近上报为准。');
          if (typeof syncSaberStatus === 'function') syncSaberStatus();
          if (typeof updateDynamicIsland === 'function') updateDynamicIsland();
          window.avalonV35Runtime?.refreshAmbientTelemetry?.();
        } catch (err) {
          statusLine('allow-state', err.message || '刷新订阅额度失败', true);
        } finally {
          busy = false;
          refreshBtn.disabled = false;
        }
      });
    }

    const filterGroup = node('allow-filters');
    if (filterGroup) {
      filterGroup.addEventListener('click', ev => {
        const btn = ev.target.closest('button[data-filter]');
        if (!btn) return;
        activeFilter = btn.dataset.filter || 'all';
        for (const b of filterGroup.querySelectorAll('button[data-filter]')) {
          b.setAttribute('aria-pressed', String(b === btn));
        }
        if (lastAllowances) renderSubscriptions(lastAllowances);
      });
    }

    const planForm = node('allow-plan-form');
    if (planForm) {
      planForm.addEventListener('submit', async ev => {
        ev.preventDefault();
        const idVal = node('allow-plan-id')?.value.trim().toLowerCase();
        if (!idVal) return;
        const unit = node('allow-plan-unit')?.value || 'tokens';
        const payload = {
          id: idVal,
          unit,
          warning_pct: Number(node('allow-plan-warn')?.value || 80),
          critical_pct: Number(node('allow-plan-crit')?.value || 95),
        };
        const nameVal = node('allow-plan-name')?.value.trim();
        if (nameVal) payload.name = nameVal;
        const l5 = Number(node('allow-plan-5h')?.value);
        const l7 = Number(node('allow-plan-7d')?.value);
        const lm = Number(node('allow-plan-monthly')?.value);
        if (Number.isFinite(l5) && l5 > 0) payload.limit_5h = l5;
        if (Number.isFinite(l7) && l7 > 0) payload.limit_7d = l7;
        if (Number.isFinite(lm) && lm > 0) payload.limit_monthly = lm;

        try {
          const res = await api('/allowances/plans', payload);
          lastAllowances = res;
          renderSummary(res);
          renderSubscriptions(res);
          statusLine('allow-state', `已保存 ${idVal} 订阅配额计划。`);
          if (typeof syncSaberStatus === 'function') syncSaberStatus();
          if (typeof updateDynamicIsland === 'function') updateDynamicIsland();
        } catch (err) {
          statusLine('allow-state', err.message || '保存订阅计划失败', true);
        }
      });
    }

    const delBtn = node('allow-plan-delete');
    if (delBtn) {
      delBtn.addEventListener('click', async () => {
        const idVal = node('allow-plan-id')?.value.trim().toLowerCase();
        if (!idVal) {
          statusLine('allow-state', '请先输入要移除的订阅 ID。', true);
          return;
        }
        try {
          const res = await api('/allowances/plans', {id: idVal, delete: true});
          lastAllowances = res;
          renderSummary(res);
          renderSubscriptions(res);
          statusLine('allow-state', `已移除 ${idVal} 的自定义配额覆盖。`);
          if (typeof syncSaberStatus === 'function') syncSaberStatus();
          if (typeof updateDynamicIsland === 'function') updateDynamicIsland();
        } catch (err) {
          statusLine('allow-state', err.message || '移除自定义计划失败', true);
        }
      });
    }

    const defLimitInput = node('ctx-default-limit');
    if (defLimitInput) {
      defLimitInput.addEventListener('input', () => {
        ctxFormDirty = true;
        updateGlobalLimitPreview();
      });
    }

    for (const fieldId of [
      'ctx-warn-pct', 'ctx-compact-pct', 'ctx-crit-pct',
      'ctx-rt-raw-bytes', 'ctx-rt-total-bytes', 'ctx-saber-history-tokens',
    ]) {
      node(fieldId)?.addEventListener('input', () => {
        ctxFormDirty = true;
      });
    }

    const ovModelInput = node('ctx-override-model');
    const ovLimitInput = node('ctx-override-limit');
    if (ovModelInput) {
      ovModelInput.addEventListener('input', () => {
        const info = lookupModelWindow(ovModelInput.value);
        if (info && ovLimitInput && !ovLimitInput.value.trim()) {
          ovLimitInput.placeholder = `建议参考 ${info.window}`;
        }
        updateOverrideAddHint();
      });
    }
    if (ovLimitInput) {
      ovLimitInput.addEventListener('input', updateOverrideAddHint);
    }

    node('ctx-override-add')?.addEventListener('click', () => {
      addDraftOverrideFromInputs(false);
    });

    node('ctx-settings-reset')?.addEventListener('click', () => {
      draftOverrides = {};
      applySettingsToForm({
        settings: {
          ...RECOMMENDED_DEFAULTS,
          model_overrides: {},
        },
      }, true);
      ctxFormDirty = true;
      setCtxSettingsStatus('已填入推荐默认值，点击「保存设置」即可持久化生效。');
    });

    const ctxSettingsForm = node('ctx-settings-form');
    if (ctxSettingsForm) {
      ctxSettingsForm.addEventListener('submit', async ev => {
        ev.preventDefault();
        if (ctxSaveBusy) return;

        const pendingAdd = addDraftOverrideFromInputs(true);
        if (!pendingAdd.ok) return;

        const defLimit = Math.round(Number(node('ctx-default-limit')?.value));
        const warnPct = Math.round(Number(node('ctx-warn-pct')?.value));
        const compactPct = Math.round(Number(node('ctx-compact-pct')?.value));
        const critPct = Math.round(Number(node('ctx-crit-pct')?.value));

        if (!Number.isFinite(defLimit) || defLimit < CTX_LIMIT_MIN || defLimit > CTX_LIMIT_MAX) {
          setCtxSettingsStatus(`全局默认上限须在 ${CTX_LIMIT_MIN.toLocaleString('zh-CN')} ~ ${CTX_LIMIT_MAX.toLocaleString('zh-CN')} 之间。`, true);
          return;
        }
        if (!Number.isFinite(warnPct) || !Number.isFinite(critPct) || warnPct < 10 || critPct > 100 || warnPct > critPct) {
          setCtxSettingsStatus('预警与危险阈值须满足 10% ≤ 预警 ≤ 危险 ≤ 100%。', true);
          return;
        }
        if (!Number.isFinite(compactPct) || compactPct < 10 || compactPct > 100) {
          setCtxSettingsStatus('建议压缩阈值须介于 10% ~ 100%。', true);
          return;
        }

        const payload = {
          default_context_limit: defLimit,
          model_overrides: {...draftOverrides},
          warn_pct: warnPct,
          compact_suggest_pct: compactPct,
          crit_pct: critPct,
        };

        const rtRaw = Math.round(Number(node('ctx-rt-raw-bytes')?.value));
        const rtTot = Math.round(Number(node('ctx-rt-total-bytes')?.value));
        const saberHist = Math.round(Number(node('ctx-saber-history-tokens')?.value));
        if (Number.isFinite(rtRaw) && rtRaw > 0) payload.roundtable_raw_budget_bytes = rtRaw;
        if (Number.isFinite(rtTot) && rtTot > 0) payload.roundtable_total_budget_bytes = rtTot;
        if (Number.isFinite(saberHist) && saberHist > 0) payload.saber_max_history_tokens = saberHist;

        const saveBtn = node('ctx-settings-save');
        ctxSaveBusy = true;
        if (saveBtn) saveBtn.disabled = true;
        setCtxSettingsStatus('正在保存上下文设置…');
        try {
          const saved = await api('/context-anatomy/settings', payload, 'PUT');
          applySettingsToForm(saved, true);
          showingCustomAnatomy = false;
          testerLimitTouched = false;
          const freshAnatomy = await api('/context-anatomy');
          lastAnatomy = freshAnatomy;
          renderContextAnatomy(freshAnatomy);
          setCtxSettingsStatus(`已保存并生效：全局上限 ${fmtLimitLabel(lastContextSettings?.default_context_limit || defLimit)}，阈值 ${warnPct}% / ${compactPct}% / ${critPct}%。`);
          window.avalonV35Runtime?.refreshAmbientTelemetry?.();
          if (typeof notice === 'function') notice('上下文上限设置已保存');
        } catch (err) {
          setCtxSettingsStatus(err.message || '保存上下文设置失败', true);
        } finally {
          ctxSaveBusy = false;
          if (saveBtn) saveBtn.disabled = false;
        }
      });
    }

    const testerLimitInp = node('ctx-input-limit');
    if (testerLimitInp) {
      testerLimitInp.addEventListener('input', () => {
        testerLimitTouched = Boolean(testerLimitInp.value.trim());
      });
    }

    const analyzeForm = node('ctx-analyze-form');
    if (analyzeForm) {
      analyzeForm.addEventListener('submit', async ev => {
        ev.preventDefault();
        const sysTxt = node('ctx-input-system')?.value || '';
        const toolsTxt = node('ctx-input-tools')?.value || '';
        const chatTxt = node('ctx-input-chat')?.value || '';
        const rawLimitVal = Number(node('ctx-input-limit')?.value);
        const inheritedLimit = resolveEffectiveLimit(lastAnatomy);
        const submitBtn = analyzeForm.querySelector('button[type="submit"]');
        if (submitBtn) submitBtn.disabled = true;
        try {
          const reqBody = {
            system_text: sysTxt,
            mcp_tools_text: toolsTxt,
            chat_text: chatTxt,
          };
          if (Number.isFinite(rawLimitVal) && rawLimitVal >= CTX_LIMIT_MIN && rawLimitVal <= CTX_LIMIT_MAX) {
            reqBody.context_limit = Math.round(rawLimitVal);
          } else if (inheritedLimit) {
            reqBody.context_limit = inheritedLimit;
          }
          const res = await api('/context-anatomy/analyze', reqBody);
          showingCustomAnatomy = true;
          renderContextAnatomy(res);
          statusLine('allow-state', '已完成自定义上下文负载实时剖析（点击「刷新探针」可切回实时样本）。');
        } catch (err) {
          statusLine('allow-state', err.message || '上下文剖析失败', true);
        } finally {
          if (submitBtn) submitBtn.disabled = false;
        }
      });
    }
  }

  window.avalonAllowances = {
    async refresh(epoch) {
      bindEvents();
      setActiveTab(activeTab);
      syncPresetButtons(lastContextSettings?.default_context_limit);
      try {
        const [allowRes, ctxRes, settingsRes] = await Promise.all([
          api('/allowances'),
          showingCustomAnatomy ? Promise.resolve(lastAnatomy) : api('/context-anatomy'),
          safeFetchContextSettings(),
        ]);
        if (epoch !== generation) return;
        lastAllowances = allowRes;
        if (settingsRes) applySettingsToForm(settingsRes, false);
        renderSummary(allowRes);
        renderSubscriptions(allowRes);
        if (!showingCustomAnatomy && ctxRes) {
          lastAnatomy = ctxRes;
          renderContextAnatomy(ctxRes);
        }
        statusLine('allow-state', '');
        if (typeof updateDynamicIsland === 'function') updateDynamicIsland();
      } catch (err) {
        if (epoch !== generation) return;
        statusLine('allow-state', err.message || '读取订阅额度或上下文剖析失败', true);
      }
    },

    async refreshContextOnly(epoch) {
      bindEvents();
      try {
        const [ctxRes, settingsRes] = await Promise.all([
          api('/context-anatomy'),
          safeFetchContextSettings(),
        ]);
        if (typeof epoch === 'number' && epoch !== generation) return;
        if (settingsRes) applySettingsToForm(settingsRes, false);
        if (ctxRes) {
          lastAnatomy = ctxRes;
          if (!showingCustomAnatomy) renderContextAnatomy(ctxRes);
        }
      } catch {
        /* ignore background context refresh errors */
      }
    },

    openContextSettings() {
      bindEvents();
      setActiveTab('context');
      const card = node('ctx-settings-card');
      card?.scrollIntoView({behavior: 'smooth', block: 'start'});
      setTimeout(() => node('ctx-default-limit')?.focus(), 60);
    },

    setActiveTab,

    async refreshNow() {
      const allowRes = await api('/allowances/refresh', {});
      lastAllowances = allowRes;
      if (!node('allowances-view')?.hidden) {
        renderSummary(allowRes);
        renderSubscriptions(allowRes);
      }
      if (typeof syncSaberStatus === 'function') syncSaberStatus();
      if (typeof updateDynamicIsland === 'function') updateDynamicIsland();
      return allowRes;
    },

    async probeQuiet() {
      try {
        lastAllowances = await api('/allowances');
      } catch {
        /* ignore quiet probe errors */
      }
      if (typeof updateDynamicIsland === 'function') updateDynamicIsland();
      return this.getSnapshot();
    },

    getRawData() {
      return lastAllowances;
    },

    getLastAnatomy() {
      return lastAnatomy;
    },

    getContextSettings() {
      return lastContextSettings;
    },

    buildStackedBar,
    fmtTokens,
    fmtLimitLabel,
    SEGMENT_META,

    getSnapshot() {
      const s = lastAllowances?.summary || {};
      return {
        total: Number(s.total_subscriptions || 0),
        detected: Number(s.detected_count || 0),
        warningCount: Number(s.warning_count || 0),
        criticalCount: Number(s.critical_count || 0),
      };
    },

    reset() {
      lastAllowances = null;
      lastAnatomy = null;
      lastContextSettings = null;
      knownModelWindows = {};
      gatewayModelWindows = {};
      draftOverrides = {};
      localScanEnabled = true;
      showingCustomAnatomy = false;
      ctxFormDirty = false;
      testerLimitTouched = false;
      activeTab = 'quota';
    },
  };
})();
