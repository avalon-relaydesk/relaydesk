'use strict';

/* Avalon Local Model Gateway Editor, Multi-Key Console, Privacy Guard & Connectivity Tester
 * Loaded before web/gateway.js; exposes window.AvalonGatewayEditor.
 * Strict CSP compliant: DOM APIs only, zero raw HTML injection,
 * zero inline style attributes, zero inline event handlers.
 * Never echoes provider API keys; clears one-time plaintext keys immediately on dialog close.
 */
(() => {
  const STRATEGY_OPTIONS = Object.freeze([
    {value: 'smart', label: '智能路由 (smart)'},
    {value: 'order', label: '顺序容灾 (order)'},
    {value: 'rotate', label: '轮询均衡 (rotate)'},
    {value: 'weight', label: '加权分发 (weight)'},
    {value: 'least_used', label: '最少使用 (least_used)'},
    {value: 'fastest', label: '最快响应 EWMA (fastest)'},
    {value: 'cheapest', label: '成本优先 (cheapest)'},
    {value: 'fit', label: '上下文适配 (fit)'},
    {value: 'drain', label: '节点排空 (drain)'},
  ]);

  const STAYS_OPTIONS = Object.freeze([
    {value: 'auto', label: '自动粘性 (auto)'},
    {value: 'session', label: '会话固定 (session)'},
    {value: 'turn', label: '单轮固定 (turn)'},
    {value: 'off', label: '无粘性 (off)'},
    {value: 'strict', label: '严格固定 (strict)'},
  ]);

  const PROTOCOL_OPTIONS = Object.freeze([
    {id: 'chat', label: 'OpenAI Chat'},
    {id: 'responses', label: 'OpenAI Responses'},
    {id: 'messages', label: 'Anthropic Messages'},
    {id: 'gemini', label: 'Google Gemini'},
  ]);

  const CONTEXT_PRESETS = Object.freeze([
    {label: '128K', value: 128000},
    {label: '200K', value: 200000},
    {label: '400K', value: 400000},
    {label: '1M', value: 1048576},
  ]);

  const PRIVACY_MODES = Object.freeze([
    {value: 'off', label: '关闭', desc: '不执行敏感信息脱敏（仍保留网关基础鉴权与审计）。'},
    {value: 'block', label: '严格阻断', desc: '检测到密钥或高危敏感实体时直接拦截请求，拒绝发往云端。'},
    {value: 'redact', label: '单向涂黑', desc: '将敏感内容永久替换为 [REDACTED]，不还原响应。'},
    {value: 'mask', label: '可逆脱敏（推荐）', desc: '请求前替换为确定性语义占位符，保护 Prompt Cache，流式返回时无损还原。'},
  ]);

  const L1_CATEGORIES = Object.freeze([
    {id: 'secrets', label: '密钥与凭据', hint: 'API Key / JWT / PEM / 数据库连接串'},
    {id: 'phone', label: '手机号', hint: '中国大陆 11 位手机号（防误伤长数字）'},
    {id: 'id_card', label: '身份证号', hint: '18 位 ISO 7064 MOD 11-2 校验位精确核验'},
    {id: 'bank_card', label: '银行卡号', hint: 'Luhn 校验位精确验证'},
    {id: 'email', label: '电子邮箱', hint: '标准邮箱地址'},
    {id: 'network', label: '内网地址', hint: '私网 IP 与 .local / .internal 域名'},
  ]);

  const DEFAULT_P1_MODELS = Object.freeze([
    {
      id: 'cheezone-pii-cjk-en-small-int8',
      name: 'CheezOne (150MB)',
      size_mb: 150,
      description: 'Apache 2.0 轻量级 ONNX INT8 模型，专攻中英日韩 20 类 PII 实体识别（姓名/地址/组织/证件等）。',
      supports_custom_labels: false,
      supported: true,
      experimental: false,
      unsupported_reason: '',
      status: 'not_downloaded',
      downloaded: false,
      progress: 0,
    },
    {
      id: 'gliner2-multi-v1-int8',
      name: 'GLiNER2 (300MB · 实验态)',
      size_mb: 300,
      description: 'Apache 2.0 零样本多语种 ONNX INT8 实体识别模型，规划支持自定义中文内部项目代号与专有实体标签。',
      supports_custom_labels: true,
      supported: false,
      experimental: true,
      unsupported_reason: 'GLiNER2 span decoder 尚未集成，请先使用 CheezOne 中文 ONNX 模型或 Ollama 后端',
      status: 'not_downloaded',
      downloaded: false,
      progress: 0,
    },
  ]);

  const AGENT_PRESETS = Object.freeze([
    'claude-code', 'codex', 'cursor', 'cline', 'roo_code',
    'windsurf', 'opencode', 'hermes', 'gemini-cli', 'aider',
  ]);

  const state = {
    session: 0,
    configRead: null,
    configWriting: false,
    dialogRequest: 0,
    privacyRender: 0,
    config: null,
    keysPayload: null,
    privacyModelsPayload: null,
    privacyPollTimer: null,
    privacyPollToken: 0,
    privacyPollInFlight: false,
    privacyBusy: false,
    lastPrivacyStatus: null,
    lastPrivacyFeedback: null,
    activeRouteDraftUpstreams: null,
    activeSecretText: '',
    issuingKey: false,
    onMutated: null,
    keysFormOpen: false,
    pendingDeleteKeyId: '',
    pendingDeleteModelId: '',
    editingKeyId: '',
    privacyDirty: false,
    privacyDraft: null,
    dialogs: {
      secret: null,
      settings: null,
      route: null,
      test: null,
      keyEdit: null,
    },
  };

  function node(id) {
    return document.getElementById(id);
  }

  function make(tag, text, className) {
    const el = document.createElement(tag);
    if (text !== undefined && text !== null && text !== '') el.textContent = text;
    if (className) el.className = className;
    return el;
  }

  function btn(text, onClick, className) {
    const el = make('button', text, className);
    el.type = 'button';
    if (typeof onClick === 'function') el.addEventListener('click', onClick);
    return el;
  }

  function notify(msg, isErr = false) {
    if (typeof statusLine === 'function' && node('gw-state')) {
      statusLine('gw-state', msg, isErr);
    }
    if (!isErr && typeof notice === 'function' && msg) {
      notice(msg);
    }
  }

  async function copyText(text, feedbackTarget, okMsg) {
    if (!text) return false;
    try {
      if (typeof copyTextSafe === 'function') {
        await copyTextSafe(text);
      } else if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
        await navigator.clipboard.writeText(text);
      } else {
        throw new Error('clipboard unavailable');
      }
      if (feedbackTarget) {
        const old = feedbackTarget.textContent;
        feedbackTarget.textContent = '已复制';
        setTimeout(() => { feedbackTarget.textContent = old; }, 1600);
      }
      if (typeof notice === 'function') notice(okMsg || '已复制到剪贴板');
      return true;
    } catch {
      const area = document.createElement('textarea');
      area.value = text;
      area.className = 'sr-copy-buffer';
      document.body.append(area);
      area.select();
      try { document.execCommand('copy'); } catch { /* ignore */ }
      area.value = '';
      area.remove();
      if (typeof notice === 'function') notice(okMsg || '已尝试复制文本');
      return true;
    }
  }

  function superseded() {
    return new DOMException('操作已失效，请重新打开。', 'AbortError');
  }

  async function apiReq(path, data, method, timeoutMs = 12000) {
    const session = state.session;
    try {
      return await request(path, data, method, timeoutMs);
    } finally {
      if (session !== state.session) throw superseded();
    }
  }

  async function request(path, data, method, timeoutMs) {
    if (timeoutMs <= 12000 && typeof api === 'function') {
      return api(path, data, method);
    }
    const opts = {
      credentials: 'same-origin',
      cache: 'no-store',
    };
    if (typeof AbortSignal !== 'undefined' && typeof AbortSignal.timeout === 'function') {
      opts.signal = AbortSignal.timeout(timeoutMs);
    }
    if (data !== undefined) {
      opts.method = method || 'POST';
      opts.headers = {'Content-Type': 'application/json'};
      opts.body = JSON.stringify(data);
    } else if (method) {
      opts.method = method;
    }
    const res = await fetch('/api' + path, opts);
    const raw = await res.text();
    let parsed = null;
    if (raw) {
      try { parsed = JSON.parse(raw); } catch { parsed = null; }
    }
    if (!res.ok) {
      const snippet = raw ? raw.replace(/\s+/g, ' ').trim().slice(0, 160) : '';
      const msg = (parsed && typeof parsed === 'object' && (parsed.error || parsed.message))
        || (snippet ? `请求失败 (${res.status}): ${snippet}` : `请求失败 (${res.status})`);
      const err = new Error(msg);
      err.status = res.status;
      err.payload = parsed;
      throw err;
    }
    return parsed !== null ? parsed : {};
  }

  function fmtInt(value) {
    const num = Number(value || 0);
    if (!Number.isFinite(num)) return '0';
    if (num >= 1_000_000) return (num / 1_000_000).toFixed(num % 1_000_000 === 0 ? 0 : 2) + 'M';
    if (num >= 10_000) return (num / 1_000).toFixed(num % 1_000 === 0 ? 0 : 1) + 'K';
    return Math.round(num).toLocaleString('zh-CN');
  }

  function fmtContextWindow(tokens) {
    const n = Number(tokens || 0);
    if (!Number.isFinite(n) || n <= 0) return '';
    if (n >= 1_000_000) {
      const m = n / 1_000_000;
      return (Math.abs(m - Math.round(m)) < 0.06 ? String(Math.round(m)) : m.toFixed(1)) + 'M';
    }
    if (n >= 1_000) {
      const k = n / 1_000;
      return (Math.abs(k - Math.round(k)) < 0.06 ? String(Math.round(k)) : k.toFixed(1)) + 'K';
    }
    return String(Math.round(n));
  }

  function fmtTime(raw) {
    if (!raw) return '尚未使用';
    const dt = typeof raw === 'number' ? new Date(raw > 1e12 ? raw : raw * 1000) : new Date(raw);
    if (Number.isNaN(dt.getTime())) return String(raw);
    return dt.toLocaleString('zh-CN', {
      month: '2-digit',
      day: '2-digit',
      hour: '2-digit',
      minute: '2-digit',
      hour12: false,
    });
  }

  function splitListText(text) {
    return String(text || '')
      .split(/[\r\n,，]+/)
      .map(s => s.trim())
      .filter(Boolean);
  }

  function parseOptionalIntInput(raw, label, minVal, maxVal) {
    const text = String(raw ?? '').trim();
    if (!text) return {ok: true, value: null};
    if (!/^\d+$/.test(text)) {
      return {ok: false, error: `${label}须为整数。`};
    }
    const num = Number(text);
    if (!Number.isSafeInteger(num) || num < minVal || (maxVal != null && num > maxVal)) {
      const range = maxVal != null ? `${minVal} 至 ${maxVal}` : `不小于 ${minVal}`;
      return {ok: false, error: `${label}须为 ${range} 的整数。`};
    }
    return {ok: true, value: num};
  }

  function isLoopbackHost(host) {
    const h = String(host || '127.0.0.1').trim().toLowerCase();
    return h === '' || h === '127.0.0.1' || h === 'localhost' || h === '::1';
  }

  function computeEndpoints(status, config) {
    const src = (status && status.endpoints && typeof status.endpoints === 'object' ? status.endpoints : null)
      || (config && config.endpoints && typeof config.endpoints === 'object' ? config.endpoints : null);
    const host = String(status?.host || config?.host || '127.0.0.1').trim() || '127.0.0.1';
    const port = Number(status?.port || config?.port || 8771);
    const clientHost = host === '0.0.0.0' ? '127.0.0.1' : host === '::' ? '::1' : host;
    const base = `http://${formatListenAddress(clientHost, port)}`;
    return {
      host,
      port,
      openai: src?.openai || `${base}/v1`,
      anthropic: src?.anthropic || base,
      gemini: src?.gemini || `${base}/v1beta`,
    };
  }

  function formatListenAddress(host, port) {
    return (host.includes(':') && !host.startsWith('[') ? '[' + host + ']' : host) + ':' + port;
  }

  function emitMutated(detail) {
    if (typeof state.onMutated === 'function') {
      try { state.onMutated(detail || {}); } catch { /* ignore */ }
    }
  }

  const closeHooks = new WeakMap();

  function bindDialogLifecycle(dlg, onCloseExtra) {
    if (!dlg || dlg.dataset.gwBound === '1') return;
    dlg.dataset.gwBound = '1';
    dlg.hidden = true;
    const cleanup = () => {
      // A native close event is queued. Ignore it after cleanup or reopening.
      if (dlg.open || dlg.hidden) return;
      dlg.hidden = true;
      onCloseExtra?.();
    };
    closeHooks.set(dlg, cleanup);
    dlg.addEventListener('close', cleanup);
  }

  function showDialogModal(dlg) {
    if (!dlg) return;
    dlg.hidden = false;
    if (!dlg.open) dlg.showModal();
  }

  function closeDialogModal(dlg) {
    if (!dlg) return;
    if (dlg.open) {
      try { dlg.close(); } catch { /* ignore */ }
    }
    dlg.removeAttribute('open');
    closeHooks.get(dlg)?.();
  }

  function closeAllDialogs(opts = {}) {
    state.dialogRequest++;
    for (const [key, dlg] of Object.entries(state.dialogs)) {
      if (opts.keepSecret && key === 'secret') continue;
      closeDialogModal(dlg);
    }
  }

  function hasOpenDialog() {
    return Object.values(state.dialogs).some(dlg => Boolean(dlg && dlg.open && !dlg.hidden));
  }

  function isEditing(root) {
    if (hasOpenDialog()) return true;
    const active = document.activeElement;
    if (!active || !root || !root.contains(active)) return false;
    const tag = active.tagName;
    return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT';
  }

  // -------------------------------------------------------------------------
  // 1. One-Time Plaintext Secret Dialog (Zero Memory Retention After Close)
  // -------------------------------------------------------------------------
  function ensureSecretDialog() {
    if (state.dialogs.secret && document.body.contains(state.dialogs.secret)) {
      return state.dialogs.secret;
    }
    const dlg = make('dialog', '', 'wide-dialog gw-secret-dialog gw-key-secret-dialog');
    dlg.id = 'gw-secret-dialog';
    dlg.setAttribute('aria-labelledby', 'gw-secret-title');

    const top = make('div', '', 'dialog-top');
    const title = make('h2', '一次性明文密钥');
    title.id = 'gw-secret-title';
    const closeTop = btn('关闭', () => closeDialogModal(dlg), 'quiet');
    top.append(title, closeTop);

    const warn = make(
      'div',
      '安全提示：明文密钥仅在此刻展示一次。关闭窗口后系统会立即清除页面内存中的明文，无法再次查看。请立即复制并保存到目标客户端或本地密钥管理器。',
      'gw-warning-banner',
    );
    warn.setAttribute('role', 'alert');

    const metaHost = make('div', '', 'gw-secret-meta gw-chip-list');
    metaHost.id = 'gw-secret-meta';

    const box = make('section', '', 'rt-secret-box');
    const boxHead = make('div', '', 'rt-secret-head');
    const label = make('strong', '一次性密钥明文', 'gw-secret-label');
    label.id = 'gw-secret-label';
    const copyBtn = btn('一键复制明文', () => {
      if (state.activeSecretText) {
        copyText(state.activeSecretText, copyBtn, '已复制一次性明文密钥，请妥善保存');
      }
    }, 'primary');
    boxHead.append(label, copyBtn);

    const out = make('output', '', 'rt-secret-code gw-secret-output');
    out.id = 'gw-secret-output';
    out.setAttribute('aria-label', '一次性密钥明文');
    box.append(boxHead, out);

    const hintEl = make('p', '', 'field-help gw-secret-hint');
    hintEl.id = 'gw-secret-hint';

    const actions = make('div', '', 'dialog-actions');
    const doneBtn = btn('我已妥善保存，关闭并清除明文', () => closeDialogModal(dlg), 'primary');
    actions.append(doneBtn);

    dlg.append(top, warn, metaHost, box, hintEl, actions);

    // Strictly scrub plaintext from both JS memory and DOM upon close.
    bindDialogLifecycle(dlg, () => {
      state.activeSecretText = '';
      out.textContent = '';
      metaHost.replaceChildren();
      hintEl.textContent = '';
    });

    document.body.append(dlg);
    state.dialogs.secret = dlg;
    return dlg;
  }

  function showOneTimeSecretDialog(opts) {
    if (window.AvalonCatalogUI?.isPrivate() || node('gateway-view')?.hidden) return;
    const secret = String(opts?.secret || '').trim();
    if (!secret) return;
    const dlg = ensureSecretDialog();
    state.activeSecretText = secret;

    const titleEl = node('gw-secret-title');
    const labelEl = node('gw-secret-label');
    const outEl = node('gw-secret-output');
    const metaEl = node('gw-secret-meta');
    const hintEl = node('gw-secret-hint');

    if (titleEl) titleEl.textContent = opts.title || '密钥已生成（仅展示一次）';
    if (labelEl) labelEl.textContent = opts.label || '一次性明文密钥';
    if (outEl) outEl.textContent = secret;
    if (metaEl) {
      metaEl.replaceChildren();
      const chips = Array.isArray(opts.meta) ? opts.meta : [];
      for (const item of chips) {
        if (item) metaEl.append(make('span', String(item), 'pill gw-stat-chip'));
      }
      metaEl.hidden = !chips.length;
    }
    if (hintEl) {
      hintEl.textContent = opts.hint || '建议写入目标 Agent 环境变量（如 RELAYDESK_MODEL_KEY）或 IDE 自定义模型设置中，切勿提交到代码仓库。';
    }
    showDialogModal(dlg);
  }

  // -------------------------------------------------------------------------
  // 2. Protocol Endpoints Quick-Copy Strip
  // -------------------------------------------------------------------------
  function renderEndpointsBar(hostEl, status, config) {
    if (!hostEl) return;
    const cfg = config || state.config;
    const ep = computeEndpoints(status, cfg);
    const livePrivate = status?.running && typeof status?.allow_private_network === 'boolean'
      ? status.allow_private_network
      : null;
    const cfgPrivate = typeof cfg?.allow_private_network === 'boolean'
      ? cfg.allow_private_network
      : null;
    const allowPrivate = Boolean(
      livePrivate ?? cfgPrivate ?? !isLoopbackHost(ep.host),
    );
    const compatMode = String(
      (status?.running && status?.protocol_compat_mode)
      || cfg?.protocol_compat_mode
      || cfg?.compat_mode
      || status?.protocol_compat_mode
      || 'lenient',
    );
    const compatLabel = compatMode === 'strict' ? '严格校验' : '兼容优先·温和剥离';

    const card = make('section', '', 'gw-endpoints-bar');
    card.setAttribute('aria-label', '协议端点 Base URL 速览');

    const head = make('div', '', 'gw-endpoints-head');
    const headLeft = make('div', '', 'gw-endpoints-title-group');
    headLeft.append(
      make('strong', '协议端点 Base URL'),
      make('code', formatListenAddress(ep.host, ep.port), 'gw-endpoint-listen'),
      make(
        'span',
        allowPrivate ? '私网已启用 · WSL2 / Docker / Tailscale' : '仅本机回环 · 零外部暴露',
        'pill ' + (allowPrivate ? 'status-decision' : 'status-succeeded'),
      ),
      make('span', '协议兼容 · ' + compatLabel, 'pill gw-stat-chip'),
    );

    if (status?.running && cfg?.port && cfg?.host && (ep.port !== Number(cfg.port) || ep.host !== cfg.host)) {
      headLeft.append(make('span', '已保存的地址 ' + formatListenAddress(cfg.host, cfg.port) + ' 与当前服务不同', 'pill status-decision'));
    }
    const headRight = make('div', '', 'gw-endpoints-actions');
    const cfgBtn = btn('网络与兼容设置', () => openSettingsDialog(), 'quiet');
    const testBtn = btn('连通测试', () => openTestDialog(status), 'quiet');
    headRight.append(cfgBtn, testBtn);
    head.append(headLeft, headRight);

    const grid = make('div', '', 'gw-endpoints-grid');
    const rows = [
      {
        id: 'openai',
        title: 'OpenAI 兼容',
        proto: '/v1',
        url: ep.openai,
        hint: 'Chat Completions & Responses',
      },
      {
        id: 'anthropic',
        title: 'Anthropic 原生',
        proto: '/v1/messages',
        url: ep.anthropic,
        hint: `Claude Code / Anthropic SDK · ${ep.anthropic}/v1/messages`,
      },
      {
        id: 'gemini',
        title: 'Gemini 原生',
        proto: '/v1beta',
        url: ep.gemini,
        hint: 'Gemini CLI / Google GenAI SDK',
      },
    ];

    for (const item of rows) {
      const box = make('div', '', 'gw-endpoint-item');
      const topRow = make('div', '', 'gw-endpoint-item-head');
      topRow.append(
        make('span', item.title, 'gw-endpoint-label'),
        make('span', item.proto, 'pill gw-proto proto-' + item.id),
      );
      const urlRow = make('div', '', 'gw-endpoint-url-row');
      const urlCode = make('code', item.url, 'gw-endpoint-url');
      urlCode.title = item.url;
      urlRow.append(urlCode);
      const cp = btn('复制', () => copyText(item.url, cp, `已复制 ${item.title} Base URL`), 'quiet gw-endpoint-copy');
      urlRow.append(cp);
      const hintEl = make('small', item.hint, 'muted gw-endpoint-hint');
      hintEl.title = item.hint;
      box.append(topRow, urlRow, hintEl);
      grid.append(box);
    }

    card.append(head, grid);
    hostEl.replaceChildren(card);
  }

  // -------------------------------------------------------------------------
  // 3. Config Loader & Normalization
  // -------------------------------------------------------------------------
  function checkedConfig(raw) {
    if (!raw || raw.ok === false || !raw.revision || typeof raw.revision !== 'string') {
      throw new Error('无法读取网关配置版本，请刷新页面或更新本机中继后再试。');
    }
    return normalizeConfig(raw);
  }

  async function loadConfig(force = false) {
    if (!force && state.config) return state.config;
    // Concurrent renders share the same read. A successful PUT or logout invalidates it.
    if (state.configRead) return state.configRead;
    const pending = apiReq('/gateway/config').then(raw => {
      if (state.configRead !== pending) throw superseded();
      state.config = checkedConfig(raw);
      return state.config;
    }).catch(err => {
      if (state.configRead === pending) state.config = null;
      throw err;
    }).finally(() => {
      if (state.configRead === pending) state.configRead = null;
    });
    state.configRead = pending;
    return pending;
  }

  function configConflict() {
    const err = new Error('网关配置已被更改，本次未保存。请保留需要的草稿内容，刷新配置后重新编辑。');
    err.status = 409;
    return err;
  }

  async function saveConfig(revision, fields, timeoutMs = 18000) {
    const session = state.session;
    if (state.configWriting) throw new Error('正在保存其他网关配置，请稍后重试。');
    if (!state.config || !revision) throw new Error('未读取到最新网关配置，请刷新后重新编辑。');
    if (state.config.revision !== revision) throw configConflict();
    if (!state.config.initialized && fields?.change?.kind !== 'extension') {
      throw new Error('请先点击「一键初始化并启动」初始化模型网关。');
    }
    state.configWriting = true;
    try {
      const res = await apiReq('/gateway/config', {...fields, revision}, 'PUT', timeoutMs);
      if (session !== state.session) throw superseded();
      state.configRead = null;
      state.config = null;
      state.config = checkedConfig(res);
      return res;
    } catch (err) {
      if (session !== state.session) throw superseded();
      // Only revision and writer conflicts invalidate this draft's snapshot.
      // Extension version checks and other business errors also use HTTP 409.
      const stale = err.status === 409 && (
        /^(网关配置刚刚发生变化|网关配置已由其他窗口或进程修改|其他窗口正在保存网关配置|缺少配置版本)(?:，|$)/.test(err.message) ||
        /^(?:stale revision|revision (?:mismatch|conflict)|gateway config(?:uration)? (?:has )?changed)\b/i.test(err.message)
      );
      if (stale || err.status === 401 || err.status === 403 || !err.status) {
        state.configRead = null;
        state.config = null;
      }
      if (stale) throw configConflict();
      throw err;
    } finally {
      if (session === state.session) state.configWriting = false;
    }
  }

  function requireRouteAccess(cfg) {
    if (!cfg?.initialized) throw new Error('请先点击「一键初始化并启动」初始化模型网关。');
    if (cfg.route_readonly_reason) throw new Error(cfg.route_readonly_reason);
  }

  const ROUTE_KNOWN_KEYS = new Set([
    'strategy', 'stays', 'quality_guard', 'cooldown_seconds', 'retry_statuses',
    'paused', 'rules', 'upstreams', 'auto_synthesized',
  ]);

  const UPSTREAM_KNOWN_KEYS = new Set([
    'index', 'name', 'model', 'model_env', 'base_url', 'base', 'base_url_env',
    'api_key_env', 'api_key', 'new_api_key', 'has_api_key', 'api_key_hint',
    'protocols', 'weight', 'context_window', 'translation_max_tokens',
    'provider', 'input_cost_per_mtok', 'output_cost_per_mtok',
    'cached_cost_per_mtok', 'draining', 'quota_limit', 'quota_reset_at',
  ]);

  function normalizeOptionalNonNegNumber(val) {
    if (val === null || val === undefined || val === '' || typeof val === 'boolean') return null;
    const n = Number(val);
    return Number.isFinite(n) && n >= 0 ? n : null;
  }

  function normalizeOptionalPositiveInt(val) {
    if (val === null || val === undefined || val === '' || typeof val === 'boolean') return null;
    const n = Number(val);
    return Number.isFinite(n) && n >= 1 ? Math.round(n) : null;
  }

  function normalizeConfig(raw) {
    const data = raw && typeof raw === 'object' ? raw : {};
    const routesRaw = (data.routes && typeof data.routes === 'object' && !Array.isArray(data.routes))
      ? data.routes
      : ((data.models && typeof data.models === 'object' && !Array.isArray(data.models)) ? data.models : {});
    const routes = {};
    for (const [alias, spec] of Object.entries(routesRaw)) {
      if (!spec || typeof spec !== 'object') continue;
      if (spec.auto_synthesized) continue;
      const upstreams = Array.isArray(spec.upstreams)
        ? spec.upstreams.map((u, idx) => normalizeUpstream(alias, u, idx))
        : (spec.model || spec.model_env || spec.base_url || spec.base_url_env
          ? [normalizeUpstream(alias, spec, 0)]
          : []);
      const routeExtra = {};
      for (const [k, v] of Object.entries(spec)) {
        if (!ROUTE_KNOWN_KEYS.has(k) && v !== undefined) {
          routeExtra[k] = v;
        }
      }
      routes[alias] = {
        ...routeExtra,
        strategy: spec.strategy || 'order',
        stays: spec.stays || 'auto',
        quality_guard: spec.quality_guard || 'observe',
        cooldown_seconds: Number(spec.cooldown_seconds ?? 60),
        retry_statuses: Array.isArray(spec.retry_statuses) ? spec.retry_statuses.map(Number).filter(Number.isFinite) : [429, 500, 502, 503, 504],
        paused: Boolean(spec.paused),
        rules: Array.isArray(spec.rules) ? spec.rules.map(r => (r && typeof r === 'object' ? {...r} : r)) : [],
        upstreams,
      };
    }

    const plugins = Array.isArray(data.plugins)
      ? data.plugins.map(p => typeof p === 'string' ? {type: p, managed: false} : {...p})
      : [];
    return {
      ok: data.ok !== false,
      revision: data.gateway_revision || data.revision,
      auto_pools: Boolean(data.auto_pools),
      pending_reload: Boolean(data.pending_reload),
      restart_required: Boolean(data.restart_required),
      extensions: data.extensions || {},
      route_groups: data.route_groups || {},
      route_readonly_reason: String(data.route_readonly_reason || ''),
      initialized: Boolean(data.initialized ?? (Object.keys(routes).length > 0)),
      running: Boolean(data.running),
      managed_running: Boolean(data.managed_running),
      host: String(data.host || '127.0.0.1'),
      port: Number(data.port || 8771),
      allow_private_network: Boolean(data.allow_private_network),
      allowed_origins: Array.isArray(data.allowed_origins) ? data.allowed_origins.map(String) : [],
      protocol_compat_mode: String(data.protocol_compat_mode || data.compat_mode || 'lenient'),
      endpoints: data.endpoints && typeof data.endpoints === 'object' ? {...data.endpoints} : null,
      routes,
      plugins,
      secrets_status: data.secrets_status && typeof data.secrets_status === 'object' ? {...data.secrets_status} : {},
    };
  }

  function normalizeUpstream(alias, u, idx) {
    const src = u && typeof u === 'object' ? u : {};
    const extra = {};
    for (const [k, v] of Object.entries(src)) {
      if (!UPSTREAM_KNOWN_KEYS.has(k) && v !== undefined) {
        extra[k] = v;
      }
    }
    return {
      ...extra,
      name: String(src.name || `${alias}-${idx + 1}`),
      model: String(src.model || ''),
      model_env: String(src.model_env || ''),
      base_url: String(src.base_url || src.base || ''),
      base_url_env: String(src.base_url_env || ''),
      api_key_env: String(src.api_key_env || ''),
      has_api_key: Boolean(src.has_api_key),
      api_key_hint: String(src.api_key_hint || ''),
      protocols: Array.isArray(src.protocols) && src.protocols.length ? src.protocols.map(String) : ['chat'],
      weight: Number(src.weight || 1),
      context_window: normalizeOptionalPositiveInt(src.context_window),
      translation_max_tokens: normalizeOptionalPositiveInt(src.translation_max_tokens),
      provider: String(src.provider || ''),
      input_cost_per_mtok: normalizeOptionalNonNegNumber(src.input_cost_per_mtok),
      output_cost_per_mtok: normalizeOptionalNonNegNumber(src.output_cost_per_mtok),
      cached_cost_per_mtok: normalizeOptionalNonNegNumber(src.cached_cost_per_mtok),
      draining: typeof src.draining === 'boolean' ? src.draining : false,
      quota_limit: normalizeOptionalPositiveInt(src.quota_limit),
      quota_reset_at: typeof src.quota_reset_at === 'string' && src.quota_reset_at ? src.quota_reset_at : null,
    };
  }

  // -------------------------------------------------------------------------
  // 4. Settings Dialog (Port, Private Network, CORS Origins, Protocol Compat)
  // -------------------------------------------------------------------------
  async function openSettingsDialog() {
    const requestId = ++state.dialogRequest;
    let cfg;
    try {
      cfg = await loadConfig(true);
      if (!cfg.initialized) throw new Error('请先点击「一键初始化并启动」初始化模型网关。');
    } catch (err) {
      if (requestId === state.dialogRequest) notify(err.message || '读取网关配置失败', true);
      return;
    }
    if (requestId !== state.dialogRequest) return;

    let dlg = state.dialogs.settings;
    if (!dlg || !document.body.contains(dlg)) {
      dlg = make('dialog', '', 'wide-dialog gw-editor-dialog gw-settings-dialog');
      dlg.id = 'gw-settings-dialog';
      dlg.setAttribute('aria-labelledby', 'gw-settings-title');
      bindDialogLifecycle(dlg);
      document.body.append(dlg);
      state.dialogs.settings = dlg;
    }

    const top = make('div', '', 'dialog-top');
    const title = make('h2', '本地模型网关 · 网络与协议设置');
    title.id = 'gw-settings-title';
    top.append(title, btn('关闭', () => closeDialogModal(dlg), 'quiet'));

    const form = make('form', '', 'rt-subform gw-settings-form');
    form.autocomplete = 'off';

    const netGrid = make('div', '', 'rt-config-grid');

    const portLabel = make('label', '监听端口');
    const portInput = make('input');
    portInput.type = 'number';
    portInput.min = '1';
    portInput.max = '65535';
    portInput.step = '1';
    portInput.required = true;
    portInput.value = String(cfg.port || 8771);
    portLabel.append(portInput);

    const hostLabel = make('label', '监听主机地址');
    const hostInput = make('input');
    hostInput.type = 'text';
    hostInput.maxLength = 128;
    hostInput.spellcheck = false;
    hostInput.value = cfg.host || '127.0.0.1';
    hostInput.placeholder = '127.0.0.1';
    hostLabel.append(hostInput);

    const compatLabel = make('label', '跨协议兼容模式');
    const compatSelect = make('select');
    compatSelect.append(
      new Option('兼容优先 · 温和剥离（默认推荐）', 'lenient'),
      new Option('严格校验（不支持字段返回 422）', 'strict'),
    );
    compatSelect.value = cfg.protocol_compat_mode === 'strict' ? 'strict' : 'lenient';
    compatLabel.append(compatSelect);

    netGrid.append(portLabel, hostLabel, compatLabel);

    const privLine = make('label', '', 'confirm-line');
    const privCheck = make('input');
    privCheck.type = 'checkbox';
    privCheck.checked = Boolean(cfg.allow_private_network);
    privLine.append(privCheck, make('span', '允许 WSL2 / Docker / Tailscale 私网访问（放开本机回环限制）'));

    const privWarn = make(
      'div',
      '安全提醒：开启私网监听后，局域网 / WSL2 / Docker / Tailscale 同网段设备均可触达模型网关端口。请确保所有外部客户端均使用独立受限密钥，切勿将网关端口直接暴露到公网。',
      'gw-warning-banner',
    );
    privWarn.hidden = !privCheck.checked;

    privCheck.addEventListener('change', () => {
      privWarn.hidden = !privCheck.checked;
      if (privCheck.checked && isLoopbackHost(hostInput.value)) {
        hostInput.value = '0.0.0.0';
      } else if (!privCheck.checked && !isLoopbackHost(hostInput.value)) {
        hostInput.value = '127.0.0.1';
      }
    });

    const originsLabel = make('label', '受控浏览器 Origin 白名单（每行一个，默认留空拒绝所有跨域浏览器请求）');
    const originsArea = make('textarea');
    originsArea.rows = 3;
    originsArea.spellcheck = false;
    originsArea.placeholder = '例如：\nhttp://127.0.0.1:3000\nhttp://localhost:5173';
    originsArea.value = (cfg.allowed_origins || []).join('\n');
    originsLabel.append(originsArea);

    const compatHelp = make(
      'p',
      '温和剥离模式在 OpenAI / Anthropic / Gemini 跨协议互转时自动剥离上游暂不支持的非核心字段（如 seed、reasoning_effort、cache_control 等）并通过 X-Avalon-Stripped-Fields 响应头提示，降低第三方客户端误报 422 的概率。',
      'field-help',
    );

    const restartLine = make('label', '', 'confirm-line');
    const autoRestartCheck = make('input');
    autoRestartCheck.type = 'checkbox';
    const external = cfg.running && !cfg.managed_running;
    autoRestartCheck.checked = !external;
    autoRestartCheck.disabled = external;
    restartLine.append(autoRestartCheck, make('span', external
      ? '网关由外部服务管理，修改监听地址或端口后请在启动它的服务或终端中重启。'
      : '若修改监听地址或端口，保存后自动重启托管网关'));

    const feedback = make('p', '', 'state-note');
    feedback.setAttribute('role', 'status');
    feedback.hidden = true;

    const restartPrompt = make('div', '', 'gw-restart-bar');
    restartPrompt.hidden = true;

    const actions = make('div', '', 'dialog-actions');
    const cancelBtn = btn('取消', () => closeDialogModal(dlg));
    const saveBtn = make('button', '保存网关设置', 'primary');
    saveBtn.type = 'submit';
    actions.append(cancelBtn, saveBtn);

    form.append(netGrid, privLine, privWarn, originsLabel, compatHelp, restartLine, feedback, restartPrompt, actions);

    form.addEventListener('submit', async ev => {
      ev.preventDefault();
      if (saveBtn.disabled || !dlg.open || !dlg.contains(form)) return;
      const nextPort = Number(portInput.value);
      if (!Number.isInteger(nextPort) || nextPort < 1 || nextPort > 65535) {
        feedback.textContent = '端口须为 1 至 65535 的整数。';
        feedback.className = 'state-note error';
        feedback.hidden = false;
        return;
      }
      const nextHost = hostInput.value.trim() || (privCheck.checked ? '0.0.0.0' : '127.0.0.1');
      if (!privCheck.checked && !isLoopbackHost(nextHost)) {
        feedback.textContent = '未开启私网访问时，监听地址仅允许 127.0.0.1 / localhost / ::1。';
        feedback.className = 'state-note error';
        feedback.hidden = false;
        return;
      }

      saveBtn.disabled = true;
      feedback.textContent = '正在原子写入配置…';
      feedback.className = 'state-note';
      feedback.hidden = false;
      restartPrompt.hidden = true;

      try {
        const res = await saveConfig(cfg.revision, {
          host: nextHost,
          port: nextPort,
          allow_private_network: privCheck.checked,
          allowed_origins: splitListText(originsArea.value),
          protocol_compat_mode: compatSelect.value === 'strict' ? 'strict' : 'lenient',
          auto_restart: Boolean(autoRestartCheck.checked),
        }, 20000);
        if (!dlg.open || !dlg.contains(form)) return;
        cfg = state.config;

        if (res.reload_error) {
          const warnMsg = `配置已保存，但网关热重载失败：${res.reload_error}`;
          feedback.textContent = warnMsg;
          feedback.className = 'state-note error';
          feedback.hidden = false;
          notify(warnMsg, true);
          emitMutated({kind: 'config', reloadError: res.reload_error});
        } else if (res.restart_required && !res.restarted) {
          emitMutated({kind: 'config'});
          feedback.hidden = false;
          if (!cfg.managed_running) {
            feedback.textContent = '配置已保存。请在启动该网关的服务或终端中手动重启，应用新的监听地址或端口。';
            return;
          }
          feedback.textContent = '配置已保存，但监听地址/端口变更需要重启网关后生效。';
          const rebootBtn = btn('立即重启托管网关', async () => {
            rebootBtn.disabled = true;
            try {
              const stopped = await apiReq('/gateway/stop', {}, 'POST', 15000);
              if (!stopped.stopped || stopped.running) {
                throw new Error('未能停止托管网关，请在启动它的服务或终端中手动重启。');
              }
              const started = await apiReq('/gateway/start', {host: nextHost, port: nextPort}, 'POST', 20000);
              if (!started.running || !started.managed_running) {
                throw new Error('未能确认托管网关重启，请刷新并检查监听地址及外部网关状态。');
              }
              if (!dlg.open || !dlg.contains(form)) return;
              closeDialogModal(dlg);
              emitMutated({kind: 'lifecycle'});
              notify('模型网关已重启并应用新配置');
            } catch (e) {
              feedback.textContent = e.message || '重启网关失败';
              feedback.className = 'state-note error';
            } finally {
              rebootBtn.disabled = false;
            }
          }, 'primary');
          restartPrompt.replaceChildren(rebootBtn);
          restartPrompt.hidden = false;
        } else {
          closeDialogModal(dlg);
          emitMutated({kind: 'config'});
          notify(res.restarted ? '网关设置已保存并平滑重启' : (res.reloaded ? '网关设置已保存并热重载' : '网关设置已保存'));
        }
      } catch (err) {
        feedback.textContent = err.message || '保存设置失败';
        feedback.className = 'state-note error';
        feedback.hidden = false;
      } finally {
        saveBtn.disabled = false;
      }
    });

    dlg.replaceChildren(top, form);
    showDialogModal(dlg);
  }

  // -------------------------------------------------------------------------
  // 5. Visual Route Alias & Upstream Editor (Write-Only Secrets)
  // -------------------------------------------------------------------------
  async function openRouteEditor(existingAlias) {
    const requestId = ++state.dialogRequest;
    let cfg;
    try {
      cfg = await loadConfig(true);
      requireRouteAccess(cfg);
      if (existingAlias && !Object.hasOwn(cfg.routes, existingAlias)) {
        throw new Error('此路由已不存在或属于自动聚合池，请刷新后再试。');
      }
    } catch (err) {
      if (requestId === state.dialogRequest) notify(err.message || '读取路由配置失败', true);
      return;
    }
    if (requestId !== state.dialogRequest) return;
    const isEdit = Boolean(existingAlias);
    const current = isEdit
      ? cfg.routes[existingAlias]
      : {
        strategy: 'smart',
        stays: 'auto',
        cooldown_seconds: 60,
        retry_statuses: [429, 500, 502, 503, 504],
        paused: false,
        upstreams: [{
          name: 'primary-provider',
          model: '',
          base_url: '',
          api_key_env: '',
          has_api_key: false,
          api_key_hint: '',
          protocols: ['chat', 'responses'],
          weight: 1,
          context_window: 200000,
        }],
      };

    const draftUpstreams = (current.upstreams || []).map((u, index) => ({
      ...u,
      source_index: isEdit ? index : undefined,
      clear_api_key: false,
      protocols: Array.isArray(u.protocols) ? [...u.protocols] : ['chat'],
      new_api_key: '',
    }));
    state.activeRouteDraftUpstreams = draftUpstreams;

    let dlg = state.dialogs.route;
    if (!dlg || !document.body.contains(dlg)) {
      dlg = make('dialog', '', 'wide-dialog gw-editor-dialog gw-route-dialog');
      dlg.id = 'gw-route-dialog';
      dlg.setAttribute('aria-labelledby', 'gw-route-title');
      bindDialogLifecycle(dlg, () => {
        if (Array.isArray(state.activeRouteDraftUpstreams)) {
          for (const u of state.activeRouteDraftUpstreams) {
            if (u && typeof u === 'object') u.new_api_key = '';
          }
          state.activeRouteDraftUpstreams = null;
        }
        for (const inp of dlg.querySelectorAll('input[type="password"]')) {
          inp.value = '';
        }
      });
      document.body.append(dlg);
      state.dialogs.route = dlg;
    }

    const top = make('div', '', 'dialog-top');
    const title = make('h2', isEdit ? `编辑路由池 · ${existingAlias}` : '新增模型路由别名');
    title.id = 'gw-route-title';
    top.append(title, btn('关闭', () => closeDialogModal(dlg), 'quiet'));

    const form = make('form', '', 'rt-subform gw-route-editor');
    form.autocomplete = 'off';

    const metaGrid = make('div', '', 'rt-config-grid');

    const aliasLabel = make('label', '路由别名 (客户端填写的 model 名)');
    const aliasInput = make('input');
    aliasInput.required = true;
    aliasInput.maxLength = 160;
    aliasInput.spellcheck = false;
    aliasInput.value = isEdit ? existingAlias : '';
    aliasInput.placeholder = '例如 smart-pool 或 claude-main';
    if (isEdit) aliasInput.readOnly = true;
    aliasLabel.append(aliasInput);

    const strategyLabel = make('label', '调度策略');
    const strategySelect = make('select');
    for (const opt of STRATEGY_OPTIONS) strategySelect.append(new Option(opt.label, opt.value));
    strategySelect.value = current.strategy || 'smart';
    strategyLabel.append(strategySelect);

    const staysLabel = make('label', '会话粘性');
    const staysSelect = make('select');
    for (const opt of STAYS_OPTIONS) staysSelect.append(new Option(opt.label, opt.value));
    staysSelect.value = current.stays || 'auto';
    staysLabel.append(staysSelect);

    const cdLabel = make('label', '失败冷却窗口 (秒)');
    const cdInput = make('input');
    cdInput.type = 'number';
    cdInput.min = '0';
    cdInput.max = '86400';
    cdInput.step = '1';
    cdInput.value = String(current.cooldown_seconds ?? 60);
    cdLabel.append(cdInput);

    const retryLabel = make('label', '触发故障转移状态码');
    const retryInput = make('input');
    retryInput.spellcheck = false;
    retryInput.value = (current.retry_statuses || [429, 500, 502, 503, 504]).join(', ');
    retryInput.placeholder = '429, 500, 502, 503, 504';
    retryLabel.append(retryInput);

    const guardLabel = make('label', '请求质量保护');
    const guardSelect = make('select');
    guardSelect.id = 'gw-quality-guard';
    guardSelect.append(new Option('观测 · 记录参数变化', 'observe'), new Option('严格 · 阻止有损转发', 'strict'));
    guardSelect.value = current.quality_guard || 'observe';
    guardLabel.append(guardSelect);
    metaGrid.append(aliasLabel, strategyLabel, staysLabel, guardLabel, cdLabel, retryLabel);

    const pauseLine = make('label', '', 'confirm-line');
    const pauseCheck = make('input');
    pauseCheck.type = 'checkbox';
    pauseCheck.checked = Boolean(current.paused);
    pauseLine.append(pauseCheck, make('span', '暂停该路由别名（开启后请求该别名将返回暂停提示而不发往上游）'));

    const upHead = make('div', '', 'gw-step-head');
    upHead.append(make('strong', '上游节点（按策略调度与故障转移）'));
    const addUpBtn = btn('＋ 添加上游节点', () => {
      draftUpstreams.push({
        name: `upstream-${draftUpstreams.length + 1}`,
        model: '',
        base_url: '',
        api_key_env: '',
        has_api_key: false,
        api_key_hint: '',
        protocols: ['chat'],
        weight: 1,
        context_window: 200000,
        new_api_key: '',
      });
      renderUpstreamsList();
    }, 'quiet');
    upHead.append(addUpBtn);

    const upHost = make('div', '', 'gw-upstream-editor-list');

    function renderUpstreamsList() {
      for (const input of upHost.querySelectorAll('input[type="password"]')) input.value = '';
      upHost.replaceChildren(...draftUpstreams.map((up, idx) => {
        const card = make('section', '', 'gw-upstream-editor');
        const cHead = make('div', '', 'gw-upstream-editor-head');
        const badgeGroup = make('div', '', 'gw-pool-title-group');
        badgeGroup.append(make('strong', `上游节点 #${idx + 1}`));
        if (up.has_api_key) {
          const hintTxt = up.api_key_hint ? `已配置凭据 (${up.api_key_hint})` : '已配置凭据';
          badgeGroup.append(make('span', hintTxt, 'pill status-succeeded'));
        } else {
          badgeGroup.append(make('span', '未配置凭据（本地回环可留空）', 'pill gw-pill-off'));
        }
        cHead.append(badgeGroup);
        if (draftUpstreams.length > 1) {
          const delBtn = btn('移除节点', () => {
            up.new_api_key = '';
            draftUpstreams.splice(idx, 1);
            renderUpstreamsList();
          }, 'danger-outline');
          cHead.append(delBtn);
        }

        const grid = make('div', '', 'rt-config-grid');

        const nameLb = make('label', '节点名称');
        const nameIn = make('input');
        nameIn.required = true;
        nameIn.maxLength = 64;
        nameIn.value = up.name || '';
        nameIn.placeholder = '例如 openai-main';
        nameIn.addEventListener('input', () => { up.name = nameIn.value; });
        nameLb.append(nameIn);

        const modelLb = make('label', '上游模型 ID');
        const modelIn = make('input');
        modelIn.required = !up.model_env || Boolean(up.model);
        modelIn.maxLength = 160;
        modelIn.spellcheck = false;
        modelIn.value = up.model || '';
        modelIn.placeholder = up.model_env ? `环境变量 ${up.model_env}` : '例如 gpt-4.1 / claude-sonnet-4-20250514';
        modelIn.addEventListener('input', () => { up.model = modelIn.value; });
        modelLb.append(modelIn);

        const baseLb = make('label', '上游 Base URL');
        const baseIn = make('input');
        baseIn.required = !up.base_url_env || Boolean(up.base_url);
        baseIn.maxLength = 300;
        baseIn.spellcheck = false;
        baseIn.value = up.base_url || '';
        baseIn.placeholder = up.base_url_env ? `环境变量 ${up.base_url_env}` : 'https://api.openai.com/v1';
        baseLb.append(baseIn);

        const ctxLb = make('label', '上下文窗口 (tokens)');
        const ctxIn = make('input');
        ctxIn.type = 'number';
        ctxIn.min = '1024';
        ctxIn.max = '10000000';
        ctxIn.step = '1';
        ctxIn.value = up.context_window ? String(up.context_window) : '';
        ctxIn.placeholder = '例如 200000 或 1048576';
        ctxIn.addEventListener('input', () => {
          const val = Number(ctxIn.value);
          up.context_window = Number.isFinite(val) && val > 0 ? Math.round(val) : null;
        });
        ctxLb.append(ctxIn);

        const ctxChips = make('div', '', 'gw-chip-list gw-ctx-quick-chips');
        for (const preset of CONTEXT_PRESETS) {
          const chip = btn(preset.label, () => {
            up.context_window = preset.value;
            ctxIn.value = String(preset.value);
          }, 'quiet gw-chip');
          ctxChips.append(chip);
        }
        ctxLb.append(ctxChips);

        const weightLb = make('label', '权重');
        const weightIn = make('input');
        weightIn.type = 'number';
        weightIn.min = '0.1';
        weightIn.step = '0.1';
        weightIn.value = String(up.weight || 1);
        weightIn.addEventListener('input', () => {
          const val = Number(weightIn.value);
          up.weight = Number.isFinite(val) && val > 0 ? val : 1;
        });
        weightLb.append(weightIn);

        const keyLb = make('label', '供应商 API Key（只写不回显）');
        const keyIn = make('input');
        keyIn.type = 'password';
        keyIn.autocomplete = 'new-password';
        keyIn.spellcheck = false;
        keyIn.value = up.new_api_key || '';
        keyIn.placeholder = up.has_api_key
          ? '原地址留空保留，改变地址时请换用新密钥'
          : '输入 API Key（仅写入本机 0600 secrets.env，永不回显）';
        const keyNotice = make('small', '地址已变更，已清除刚输入的密钥。请核对新地址后重新填写。', 'state-note error');
        keyNotice.setAttribute('role', 'status');
        keyNotice.hidden = !up.keyCleared;
        baseIn.addEventListener('input', () => {
          if (baseIn.value !== up.base_url && (up.new_api_key || keyIn.value)) {
            up.new_api_key = keyIn.value = '';
            up.keyCleared = true;
            keyNotice.hidden = false;
          }
          up.base_url = baseIn.value;
        });
        keyIn.addEventListener('input', () => {
          up.new_api_key = keyIn.value;
          if (up.new_api_key.trim()) {
            up.keyCleared = false;
            keyNotice.hidden = true;
          }
        });
        keyLb.append(keyIn, keyNotice);

        grid.append(nameLb, modelLb, baseLb, ctxLb, weightLb, keyLb);
        if (up.has_api_key || up.api_key_env) {
          const removeLb = make('label', '', 'confirm-line');
          const remove = make('input');
          remove.type = 'checkbox';
          remove.checked = Boolean(up.clear_api_key);
          keyIn.disabled = remove.checked;
          remove.addEventListener('change', () => {
            up.clear_api_key = remove.checked;
            keyIn.disabled = remove.checked;
            if (remove.checked) {
              keyIn.value = '';
              up.new_api_key = '';
              up.keyCleared = false;
              keyNotice.hidden = true;
            }
          });
          removeLb.append(remove, make('span', '解除此节点的原密钥绑定（如改用无密钥的本地服务）'));
          grid.append(removeLb);
        }

        const protoRow = make('div', '', 'gw-proto-checks');
        protoRow.append(make('span', '上游原生支持协议：', 'muted'));
        for (const p of PROTOCOL_OPTIONS) {
          const pLab = make('label', '', 'confirm-line gw-proto-check');
          const chk = make('input');
          chk.type = 'checkbox';
          chk.checked = up.protocols.includes(p.id);
          chk.addEventListener('change', () => {
            if (chk.checked) {
              if (!up.protocols.includes(p.id)) up.protocols.push(p.id);
            } else {
              up.protocols = up.protocols.filter(x => x !== p.id);
            }
          });
          pLab.append(chk, make('span', p.label));
          protoRow.append(pLab);
        }

        card.append(cHead, grid, protoRow);
        return card;
      }));
    }

    renderUpstreamsList();

    const feedback = make('p', '', 'state-note');
    feedback.setAttribute('role', 'status');
    feedback.hidden = true;

    const actions = make('div', '', 'dialog-actions');
    const cancelBtn = btn('取消', () => closeDialogModal(dlg));
    const saveBtn = make('button', isEdit ? '保存路由更改' : '创建路由别名', 'primary');
    saveBtn.type = 'submit';
    actions.append(cancelBtn, saveBtn);

    const guardHint = make('p', '严格保护会在发出前阻止推理参数或上下文丢失。上游回报异常只提示，原回复照常返回。', 'muted gw-step-desc');
    guardHint.id = 'gw-guard-help';
    guardSelect.setAttribute('aria-describedby', guardHint.id);
    form.append(metaGrid, guardHint, pauseLine, upHead, upHost, feedback, actions);

    form.addEventListener('submit', async ev => {
      ev.preventDefault();
      if (saveBtn.disabled || !dlg.open || !dlg.contains(form)) return;
      const alias = aliasInput.value.trim();
      if (!isEdit && Object.hasOwn(cfg.routes, alias)) {
        feedback.textContent = '此路由别名已存在。请改用新别名，或在原路由上点「编辑路由」。';
        feedback.className = 'state-note error';
        feedback.hidden = false;
        return;
      }
      if (!alias || !/^[A-Za-z0-9][A-Za-z0-9._:/-]{0,159}$/.test(alias)) {
        feedback.textContent = '路由别名格式无效，请使用字母数字与 - _ . : / 组合。';
        feedback.className = 'state-note error';
        feedback.hidden = false;
        return;
      }
      if (!isEdit && alias.startsWith('auto/')) {
        feedback.textContent = 'auto/ 前缀保留给自动聚合池，请选择其他路由别名。';
        feedback.className = 'state-note error';
        feedback.hidden = false;
        return;
      }
      if (!draftUpstreams.length) {
        feedback.textContent = '请至少添加一个上游节点。';
        feedback.className = 'state-note error';
        feedback.hidden = false;
        return;
      }

      const retries = splitListText(retryInput.value).map(Number);
      if (retries.some(n => !Number.isInteger(n) || n < 400 || n > 599)) {
        feedback.textContent = '故障转移状态码请填写 400 至 599 之间的整数。';
        feedback.className = 'state-note error';
        feedback.hidden = false;
        return;
      }
      const preparedUpstreams = [];
      for (let i = 0; i < draftUpstreams.length; i++) {
        const u = draftUpstreams[i];
        const uName = (u.name || '').trim() || `${alias}-${i + 1}`;
        const uModel = (u.model || '').trim();
        const uBase = (u.base_url || '').trim();
        if (!uModel && !u.model_env) {
          feedback.textContent = `上游节点 #${i + 1} 缺少模型 ID。`;
          feedback.className = 'state-note error';
          feedback.hidden = false;
          return;
        }
        if (!uBase && !u.base_url_env) {
          feedback.textContent = `上游节点 #${i + 1} 缺少上游 Base URL。`;
          feedback.className = 'state-note error';
          feedback.hidden = false;
          return;
        }
        if (!u.protocols || !u.protocols.length) {
          feedback.textContent = `上游节点 #${i + 1} 请至少勾选一种支持协议。`;
          feedback.className = 'state-note error';
          feedback.hidden = false;
          return;
        }
        // Only send writable fields. An unchanged environment-backed value must
        // keep its original reference, including after a neighbouring row is removed.
        const previous = current.upstreams[u.source_index];
        const entry = previous ? {source_index: u.source_index} : {};
        if (uName !== previous?.name) entry.name = uName;
        if (uModel && uModel !== previous?.model) entry.model = uModel;
        if (uBase && uBase !== previous?.base_url) entry.base_url = uBase;
        if (u.weight !== previous?.weight) entry.weight = u.weight;
        if (u.context_window !== previous?.context_window) entry.context_window = u.context_window;
        if (u.provider && u.provider !== previous?.provider) entry.provider = u.provider;
        if (JSON.stringify(u.protocols) !== JSON.stringify(previous?.protocols)) {
          entry.protocols = [...u.protocols];
        }
        const freshKey = (u.new_api_key || '').trim();
        if (u.clear_api_key) {
          entry.clear_api_key = true;
        } else if (freshKey) {
          entry.api_key = freshKey;
        } else if ((u.has_api_key || u.api_key_env) && entry.base_url) {
          feedback.textContent = `上游节点 #${i + 1} 的地址已改变，请输入对应的新密钥，或明确解除原密钥绑定。`;
          feedback.className = 'state-note error';
          feedback.hidden = false;
          return;
        }
        preparedUpstreams.push(entry);
      }

      saveBtn.disabled = true;
      feedback.textContent = '正在保存路由并热重载…';
      feedback.className = 'state-note';
      feedback.hidden = false;

      try {
        const route = {
          strategy: strategySelect.value || 'smart',
          stays: staysSelect.value || 'auto',
          quality_guard: guardSelect.value,
          cooldown_seconds: Math.max(0, Math.round(Number(cdInput.value || 60))),
          retry_statuses: retries.length ? retries : [429, 500, 502, 503, 504],
          paused: pauseCheck.checked,
          upstreams: preparedUpstreams,
        };
        // The bridge merges existing route metadata and rules. Leave unedited
        // fields absent so legacy routes retain their implicit defaults.
        if (isEdit) {
          for (const key of ['strategy', 'stays', 'quality_guard', 'cooldown_seconds', 'retry_statuses', 'paused']) {
            if (JSON.stringify(route[key]) === JSON.stringify(current[key])) delete route[key];
          }
        }
        const res = await saveConfig(cfg.revision, {
          change: {kind: 'route', action: isEdit ? 'update' : 'create', alias, route},
        });
        if (!dlg.open || !dlg.contains(form)) return;
        // Clear write-only secret buffers immediately after submission.
        for (const u of draftUpstreams) u.new_api_key = '';
        for (const inp of dlg.querySelectorAll('input[type="password"]')) inp.value = '';
        if (res.reload_error) {
          closeDialogModal(dlg);
          const warnMsg = `路由「${alias}」已保存，但网关热重载失败：${res.reload_error}`;
          feedback.textContent = warnMsg;
          feedback.className = 'state-note error';
          feedback.hidden = false;
          notify(warnMsg, true);
          emitMutated({kind: 'routes', alias, reloadError: res.reload_error});
        } else {
          closeDialogModal(dlg);
          emitMutated({kind: 'routes', alias});
          notify(`路由「${alias}」已保存${res.reloaded ? '并热重载' : ''}`);
        }
      } catch (err) {
        if (!dlg.open || !dlg.contains(form)) return;
        feedback.textContent = err.message || '保存路由失败';
        feedback.className = 'state-note error';
        feedback.hidden = false;
      } finally {
        for (const entry of preparedUpstreams) delete entry.api_key;
        saveBtn.disabled = false;
      }
    });

    dlg.replaceChildren(top, form);
    showDialogModal(dlg);
  }

  async function changeRoute(alias, action, revision) {
    const session = state.session;
    try {
      const cfg = state.config;
      if (!cfg) throw new Error('网关配置不可用，请先刷新。');
      requireRouteAccess(cfg);
      if (!Object.hasOwn(cfg.routes, alias)) throw new Error('路由已不存在或属于自动聚合池，请刷新后再试。');
      const res = await saveConfig(revision, {change: {kind: 'route', action, alias}}, 15000);
      const label = {pause: '暂停', resume: '恢复', delete: '删除'}[action];
      const msg = `已${label}路由「${alias}」`;
      emitMutated({kind: 'routes', alias, reloadError: res.reload_error});
      notify(res.reload_error ? `${msg}，但网关热重载失败：${res.reload_error}` : msg, Boolean(res.reload_error));
    } catch (err) {
      if (session === state.session) notify(err.message || '修改路由失败', true);
    }
  }

  function toggleRoutePause(alias, nextPaused, revision = state.config?.revision) {
    return changeRoute(alias, nextPaused ? 'pause' : 'resume', revision);
  }

  function deleteRoute(alias, revision = state.config?.revision) {
    return changeRoute(alias, 'delete', revision);
  }

  // -------------------------------------------------------------------------
  // 6. Multi-Key & Permissions Panel (#gw-panel-keys)
  // -------------------------------------------------------------------------
  async function loadKeys(force = false) {
    if (!force && state.keysPayload) return state.keysPayload;
    try {
      const raw = await apiReq('/gateway/keys');
      state.keysPayload = normalizeKeys(raw);
    } catch (err) {
      if (err.status === 401 || err.name === 'AbortError') throw err;
      state.keysPayload = {
        ok: false,
        master_key_configured: false,
        master_key_hint: '',
        keys: [],
        error: err.message || '',
      };
    }
    return state.keysPayload;
  }

  function normalizeKeys(raw) {
    if (Array.isArray(raw)) {
      return {ok: true, master_key_configured: true, master_key_hint: '', keys: raw, error: ''};
    }
    const data = raw && typeof raw === 'object' ? raw : {};
    return {
      ok: data.ok !== false,
      master_key_configured: Boolean(data.master_key_configured),
      master_key_hint: String(data.master_key_hint || data.master_key_prefix || ''),
      keys: Array.isArray(data.keys) ? data.keys : [],
      error: '',
    };
  }

  function keyAliasLabel(alias, routeAliases) {
    if (/[*?]/.test(alias)) return alias + '（通配符）';
    if (Object.hasOwn(state.config?.route_groups || {}, alias)) return alias + '（路由组）';
    return routeAliases.includes(alias) ? alias : alias + '（当前未列出）';
  }

  function keyAliasPicker(routeAliases, initial, creating = false) {
    // Only null grants all aliases. An empty array intentionally grants none.
    const allowed = new Set(initial || []);
    const section = make('div', '', 'gw-alias-picker');
    const allLine = make('label', '', 'confirm-line');
    const allCheck = make('input');
    allCheck.type = 'checkbox';
    allCheck.checked = initial === null;
    allLine.append(allCheck, make('span', '允许访问全部路由别名'));

    const chips = make('div', '', 'gw-chip-list');
    const checks = [];
    const hint = make('p', '', 'muted');
    hint.setAttribute('aria-live', 'polite');
    const selected = () => allCheck.checked ? null : checks.filter(x => x.input.checked).map(x => x.alias);
    function update() {
      for (const {input} of checks) input.disabled = allCheck.checked;
      if (allCheck.checked) {
        hint.textContent = '可查看和调用全部现有及后续新增的路由，包括自动池。';
      } else if (selected().length) {
        hint.textContent = '仅可查看和调用所选别名匹配的路由。通配符也会匹配以后新增的路由。';
        const groups = state.config?.route_groups || {};
        const names = selected().filter(alias => Object.hasOwn(groups, alias));
        if (names.length) {
          const members = names.map(name => name + ' 的成员有 ' + groups[name].members.join('、'));
          hint.textContent += '每个组还须授权至少一条可用成员路由，也会允许直接调用该成员。' + members.join('。') + '。';
        } else if (Object.keys(groups).length) {
          hint.textContent += '使用路由组须同时授权组和至少一条可用成员路由。';
        }
      } else {
        hint.textContent = creating
          ? '请选择至少一条路由，或明确勾选全部。'
          : '无路由权限。保存后该密钥的模型列表为空，也无法调用路由。';
      }
    }
    // Keep patterns and aliases absent from this snapshot, even when toggling "all".
    for (const alias of new Set([...allowed, ...routeAliases])) {
      const label = make('label', '', 'confirm-line gw-chip');
      const input = make('input');
      input.type = 'checkbox';
      input.checked = allowed.has(alias);
      input.addEventListener('change', update);
      checks.push({alias, input});
      label.append(input, make('span', keyAliasLabel(alias, routeAliases)));
      chips.append(label);
    }
    allCheck.addEventListener('change', update);
    section.append(allLine);
    if (checks.length) section.append(chips);
    section.append(hint);
    update();
    return {section, selected};
  }

  function openKeyEditDialog(keyObj, routeAliases, hostEl, opts) {
    const keyId = keyObj.key_id || keyObj.id;
    if (!keyId) return;

    let dlg = state.dialogs.keyEdit;
    if (!dlg || !document.body.contains(dlg)) {
      dlg = make('dialog', '', 'wide-dialog gw-editor-dialog gw-key-edit-dialog');
      dlg.id = 'gw-key-edit-dialog';
      dlg.setAttribute('aria-labelledby', 'gw-key-edit-title');
      bindDialogLifecycle(dlg);
      document.body.append(dlg);
      state.dialogs.keyEdit = dlg;
    }

    const top = make('div', '', 'dialog-top');
    const title = make('h2', `编辑密钥权限 · ${keyObj.label || keyObj.agent_id || keyId}`);
    title.id = 'gw-key-edit-title';
    top.append(title, btn('关闭', () => closeDialogModal(dlg), 'quiet'));

    const form = make('form', '', 'rt-subform');
    form.autocomplete = 'off';

    const grid = make('div', '', 'rt-config-grid');

    const labelLb = make('label', '密钥标签');
    const labelIn = make('input');
    labelIn.maxLength = 80;
    labelIn.required = true;
    labelIn.value = keyObj.label || '';
    labelLb.append(labelIn);

    const rpmLb = make('label', 'RPM 限流（留空不限）');
    const rpmIn = make('input');
    rpmIn.type = 'number';
    rpmIn.min = '1';
    rpmIn.max = '100000';
    rpmIn.step = '1';
    rpmIn.value = keyObj.rpm_limit ? String(keyObj.rpm_limit) : '';
    rpmLb.append(rpmIn);

    const dailyLb = make('label', '日 Token 预算（留空不限）');
    const dailyIn = make('input');
    dailyIn.type = 'number';
    dailyIn.min = '1000';
    dailyIn.step = '1';
    dailyIn.value = keyObj.daily_token_limit ? String(keyObj.daily_token_limit) : '';
    dailyLb.append(dailyIn);

    grid.append(labelLb, rpmLb, dailyLb);

    const initialAliases = keyObj.allowed_aliases ?? null;
    const scope = keyAliasPicker(routeAliases, initialAliases);

    const feedback = make('p', '', 'state-note');
    feedback.setAttribute('role', 'status');
    feedback.hidden = true;

    const actions = make('div', '', 'dialog-actions');
    const cancelBtn = btn('取消', () => closeDialogModal(dlg));
    const saveBtn = make('button', '保存权限设置', 'primary');
    saveBtn.type = 'submit';
    actions.append(cancelBtn, saveBtn);

    form.append(grid, scope.section, feedback, actions);

    form.addEventListener('submit', async ev => {
      ev.preventDefault();
      const rpmParsed = parseOptionalIntInput(rpmIn.value, 'RPM 限流', 1, 100000);
      if (!rpmParsed.ok) {
        feedback.textContent = rpmParsed.error;
        feedback.className = 'state-note error';
        feedback.hidden = false;
        return;
      }
      const dailyParsed = parseOptionalIntInput(dailyIn.value, '日 Token 预算', 1000, null);
      if (!dailyParsed.ok) {
        feedback.textContent = dailyParsed.error;
        feedback.className = 'state-note error';
        feedback.hidden = false;
        return;
      }
      const selectedAliases = scope.selected();
      const patch = {
        label: labelIn.value.trim() || keyObj.label,
        rpm_limit: rpmParsed.value,
        daily_token_limit: dailyParsed.value,
      };
      // An unrelated edit must not restore a stale permission from another window.
      if (JSON.stringify(selectedAliases) !== JSON.stringify(initialAliases)) {
        patch.allowed_aliases = selectedAliases;
      }
      saveBtn.disabled = true;
      feedback.hidden = true;
      try {
        await apiReq('/gateway/keys/' + encodeURIComponent(keyId), patch, 'PATCH');
        await loadKeys(true);
        closeDialogModal(dlg);
        renderKeysPanel(hostEl, opts, true);
        emitMutated({kind: 'keys'});
        notify('密钥权限已更新');
      } catch (err) {
        feedback.textContent = err.message || '更新密钥失败';
        feedback.className = 'state-note error';
        feedback.hidden = false;
      } finally {
        saveBtn.disabled = false;
      }
    });

    dlg.replaceChildren(top, form);
    showDialogModal(dlg);
  }

  async function renderKeysPanel(hostEl, opts = {}, skipFetch = false) {
    if (!hostEl) return;
    if (!skipFetch && isEditing(hostEl)) return;
    if (!skipFetch) {
      try {
        await loadKeys(true);
      } catch (err) {
        if (err.name === 'AbortError') return;
        if (err && err.status === 401) {
          if (typeof report === 'function') report(err);
          return;
        }
      }
    }
    const payload = state.keysPayload || {master_key_configured: false, master_key_hint: '', keys: []};
    const routeAliases = Array.isArray(opts.routeAliases) ? opts.routeAliases : [];
    // A refresh that started before the form opened must not reset an in-progress
    // grant. Leave the form in the document and update just its two neighbours.
    const draft = state.keysFormOpen && hostEl.querySelector?.('.gw-key-create-card');

    const wrapper = make('div', '', 'gw-keys-wrap');

    // 1. Master Key Status Card
    const masterCard = make('section', '', 'gw-pool-card gw-master-key-card');
    const mHead = make('div', '', 'gw-pool-head');
    const mTitle = make('div', '', 'gw-pool-title-group');
    mTitle.append(
      make('h2', '主密钥状态 (Master Key)'),
      make(
        'span',
        payload.master_key_configured ? '已配置（0600 本地托管）' : '尚未初始化主密钥',
        'pill ' + (payload.master_key_configured ? 'status-succeeded' : 'gw-pill-off'),
      ),
    );
    if (payload.master_key_hint) {
      mTitle.append(make('code', payload.master_key_hint, 'gw-key-prefix'));
    }
    const toggleCreateBtn = btn(
      state.keysFormOpen ? '收起签发表单' : '＋ 签发外部 Agent 密钥',
      () => {
        state.keysFormOpen = !state.keysFormOpen;
        renderKeysPanel(hostEl, opts, true);
      },
      'primary',
    );
    mHead.append(mTitle, toggleCreateBtn);
    masterCard.append(
      mHead,
      make(
        'p',
        '主密钥（RELAYDESK_MODEL_KEY）拥有完整管理权限且永不向浏览器回显。建议为每个外部 Coding/Personal Agent 签发独立的最小权限密钥，独立追踪用量、限流并随时按需吊销。',
        'muted',
      ),
    );
    wrapper.append(masterCard);

    // 2. Create New Scoped Agent Key Form
    if (state.keysFormOpen && !draft) {
      const scopeVersion = aliases => JSON.stringify([aliases.slice().sort(), state.config?.route_groups || {}]);
      const openedWith = scopeVersion(routeAliases);
      const formCard = make('section', '', 'gw-pool-card gw-key-create-card');
      formCard.append(make('h3', '签发新的外部 Agent 独立密钥'));

      const form = make('form', '', 'rt-subform');
      form.autocomplete = 'off';

      const grid = make('div', '', 'rt-config-grid');

      const labelLb = make('label', '密钥标签');
      const labelIn = make('input');
      labelIn.required = true;
      labelIn.maxLength = 80;
      labelIn.placeholder = '例如 Cursor 日常开发';
      labelLb.append(labelIn);

      const agentLb = make('label', '绑定 Agent 身份');
      const agentIn = make('input');
      agentIn.required = true;
      agentIn.maxLength = 48;
      agentIn.spellcheck = false;
      agentIn.setAttribute('list', 'gw-agent-id-datalist');
      agentIn.placeholder = '例如 cursor / claude-code / codex';
      const dl = make('datalist');
      dl.id = 'gw-agent-id-datalist';
      for (const ag of AGENT_PRESETS) {
        const opt = document.createElement('option');
        opt.value = ag;
        dl.append(opt);
      }
      agentLb.append(agentIn, dl);

      const rpmLb = make('label', '每分钟限流 RPM（可选）');
      const rpmIn = make('input');
      rpmIn.type = 'number';
      rpmIn.min = '1';
      rpmIn.max = '100000';
      rpmIn.step = '1';
      rpmIn.placeholder = '例如 60（留空不限）';
      rpmLb.append(rpmIn);

      const dailyLb = make('label', '每日 Token 预算（可选）');
      const dailyIn = make('input');
      dailyIn.type = 'number';
      dailyIn.min = '1000';
      dailyIn.step = '1';
      dailyIn.placeholder = '例如 2000000（留空不限）';
      dailyLb.append(dailyIn);

      grid.append(labelLb, agentLb, rpmLb, dailyLb);

      const scope = keyAliasPicker(routeAliases, [], true);

      const fb = make('p', '', 'state-note');
      fb.setAttribute('role', 'status');
      fb.hidden = true;

      const foot = make('div', '', 'compose-end');
      const cancelBtn = btn('取消', () => {
        state.keysFormOpen = false;
        renderKeysPanel(hostEl, opts, true);
      }, 'quiet');
      const submitBtn = make('button', '生成并展示一次性密钥', 'primary');
      submitBtn.type = 'submit';
      foot.append(make('small', '仅哈希存储于 0600 keys.json，明文仅创建时展示一次。', 'muted'), cancelBtn, submitBtn);

      form.append(grid, scope.section, fb, foot);

      form.addEventListener('submit', async ev => {
        ev.preventDefault();
        const label = labelIn.value.trim();
        const agentId = agentIn.value.trim();
        if (!label || !agentId) {
          fb.textContent = '请填写密钥标签和绑定 Agent 身份。';
          fb.className = 'state-note error';
          fb.hidden = false;
          return;
        }
        const selectedAliases = scope.selected();
        if (selectedAliases !== null && !selectedAliases.length) {
          fb.textContent = '请至少勾选一个允许访问的路由别名，或勾选「允许访问全部路由别名」。';
          fb.className = 'state-note error';
          fb.hidden = false;
          return;
        }
        const rpmParsed = parseOptionalIntInput(rpmIn.value, '每分钟限流 RPM', 1, 100000);
        if (!rpmParsed.ok) {
          fb.textContent = rpmParsed.error;
          fb.className = 'state-note error';
          fb.hidden = false;
          return;
        }
        const dailyParsed = parseOptionalIntInput(dailyIn.value, '每日 Token 预算', 1000, null);
        if (!dailyParsed.ok) {
          fb.textContent = dailyParsed.error;
          fb.className = 'state-note error';
          fb.hidden = false;
          return;
        }
        if (state.issuingKey) return;
        const current = window.avalonGateway?.getRouteAliases?.() ?? routeAliases;
        if (openedWith !== scopeVersion(current)) {
          fb.textContent = '路由或组成员已变化，请收起后重新打开签发表单，核对授权范围。';
          fb.className = 'state-note error';
          fb.hidden = false;
          return;
        }
        const session = state.session;
        state.issuingKey = submitBtn.disabled = true;
        fb.hidden = true;
        try {
          const res = await apiReq('/gateway/keys', {
            label,
            agent_id: agentId,
            allowed_aliases: selectedAliases,
            rpm_limit: rpmParsed.value,
            daily_token_limit: dailyParsed.value,
          }, 'POST');
          state.keysFormOpen = false;
          await loadKeys(true);
          if (session !== state.session) return;
          if (node('gateway-view')?.hidden || window.AvalonCatalogUI?.isPrivate()) {
            notify('密钥已签发。若未保存，请在「密钥与权限」吊销后重新签发。', true);
            return;
          }
          renderKeysPanel(hostEl, opts, true);
          emitMutated({kind: 'keys'});
          if (res.plaintext_key) {
            const k = res.key || {};
            const meta = [
              `标签: ${k.label || label}`,
              `Agent: ${k.agent_id || agentId}`,
              k.key_prefix ? `前缀: ${k.key_prefix}` : '',
              k.rpm_limit ? `${k.rpm_limit} RPM` : 'RPM 不限',
              k.daily_token_limit ? `日预算 ${fmtInt(k.daily_token_limit)} tok` : '日预算不限',
            ].filter(Boolean);
            showOneTimeSecretDialog({
              title: '外部 Agent 独立密钥已签发（仅此一次）',
              label: `${k.label || label} · 一次性明文`,
              secret: res.plaintext_key,
              meta,
              hint: `请将此密钥配置到「${k.agent_id || agentId}」的 API Key 设置或对应环境变量中。关闭弹窗后无法再次查看明文，若遗失请吊销后重新签发。`,
            });
          } else {
            notify('密钥已创建');
          }
        } catch (err) {
          fb.textContent = err.message || '签发密钥失败';
          fb.className = 'state-note error';
          fb.hidden = false;
        } finally {
          if (session === state.session) state.issuingKey = false;
          submitBtn.disabled = false;
        }
      });

      formCard.append(form);
      wrapper.append(formCard);
    }

    // 3. Issued Keys List
    const listSection = make('section', '', 'desk-work');
    const listHead = make('div', '', 'stream-head');
    const activeCount = payload.keys.filter(k => k.enabled && !k.revoked_at).length;
    listHead.append(
      make('h2', '已签发的 Agent 独立密钥'),
      make('span', `共 ${payload.keys.length} 把 · ${activeCount} 把启用中`, 'count-note'),
    );
    listSection.append(listHead);

    if (!payload.keys.length) {
      const empty = make('div', '', 'gw-empty-box');
      empty.append(make('p', '尚未签发任何独立 Agent 密钥。点击上方「＋ 签发外部 Agent 密钥」按需为 Cursor、Claude Code、Codex 等签发最小权限凭证。', 'muted'));
      listSection.append(empty);
    } else {
      const list = make('div', '', 'gw-key-list');
      for (const item of payload.keys) {
        const keyId = item.key_id || item.id || '';
        const revoked = Boolean(item.revoked_at);
        const enabled = Boolean(item.enabled) && !revoked;

        const card = make('article', '', 'gw-key-card' + (revoked ? ' is-revoked' : (enabled ? ' is-enabled' : ' is-disabled')));
        const head = make('div', '', 'gw-key-card-head');
        const idGroup = make('div', '', 'gw-pool-title-group');
        idGroup.append(
          make('strong', item.label || '未命名密钥', 'gw-key-label'),
          make('span', item.agent_id || 'generic', 'pill gw-pill-strategy'),
          make('code', item.key_prefix || 'avk_****', 'gw-key-prefix'),
          make(
            'span',
            revoked ? '已吊销' : (enabled ? '启用中' : '已停用'),
            'pill ' + (revoked ? 'status-failed' : (enabled ? 'status-succeeded' : 'gw-pill-off')),
          ),
        );

        const actions = make('div', '', 'gw-key-actions');
        if (!revoked) {
          const toggleBtn = btn(enabled ? '停用' : '启用', async () => {
            toggleBtn.disabled = true;
            try {
              await apiReq('/gateway/keys/' + encodeURIComponent(keyId), {enabled: !enabled}, 'PATCH');
              await loadKeys(true);
              renderKeysPanel(hostEl, opts, true);
              emitMutated({kind: 'keys'});
              notify(enabled ? '已停用密钥' : '已重新启用密钥');
            } catch (err) {
              notify(err.message || '更新密钥状态失败', true);
            } finally {
              toggleBtn.disabled = false;
            }
          }, 'quiet');

          const editBtn = btn('编辑权限', () => openKeyEditDialog(item, routeAliases, hostEl, opts), 'quiet');
          actions.append(toggleBtn, editBtn);

          if (state.pendingDeleteKeyId === keyId) {
            const confirmRevoke = btn('确认吊销', async () => {
              confirmRevoke.disabled = true;
              try {
                await apiReq('/gateway/keys/' + encodeURIComponent(keyId), undefined, 'DELETE');
                state.pendingDeleteKeyId = '';
                await loadKeys(true);
                renderKeysPanel(hostEl, opts, true);
                emitMutated({kind: 'keys'});
                notify(`已永久吊销密钥「${item.label || keyId}」`);
              } catch (err) {
                notify(err.message || '吊销密钥失败', true);
              } finally {
                confirmRevoke.disabled = false;
              }
            }, 'danger');
            const cancelRevoke = btn('取消', () => {
              state.pendingDeleteKeyId = '';
              renderKeysPanel(hostEl, opts, true);
            }, 'quiet');
            actions.append(confirmRevoke, cancelRevoke);
          } else {
            const revokeBtn = btn('吊销', () => {
              state.pendingDeleteKeyId = keyId;
              renderKeysPanel(hostEl, opts, true);
            }, 'danger-outline');
            actions.append(revokeBtn);
          }
        }
        head.append(idGroup, actions);

        const scopeRow = make('div', '', 'gw-key-meta-row');
        const aliases = item.allowed_aliases == null
          ? '全部路由（含后续新增）'
          : item.allowed_aliases.map(alias => keyAliasLabel(alias, routeAliases)).join(', ') || '无路由权限';
        scopeRow.append(
          make('span', `允许路由：${aliases}`, 'gw-policy-item'),
          make('span', `RPM 上限：${item.rpm_limit ? item.rpm_limit + ' 次/分' : '不限'}`, 'gw-policy-item'),
          make('span', `日 Token 预算：${item.daily_token_limit ? fmtInt(item.daily_token_limit) : '不限'}`, 'gw-policy-item'),
          make('span', `最后使用：${fmtTime(item.last_used_at)}`, 'gw-policy-item'),
        );

        card.append(head, scopeRow);
        list.append(card);
      }
      listSection.append(list);
    }

    wrapper.append(listSection);
    if (draft) {
      draft.previousElementSibling.replaceWith(masterCard);
      draft.nextElementSibling.replaceWith(listSection);
    } else {
      hostEl.replaceChildren(wrapper);
    }
  }

  // -------------------------------------------------------------------------
  // 7. On-Device Privacy Redaction & P1 Local Model Manager (#gw-panel-privacy)
  // -------------------------------------------------------------------------
  function extractPrivacyDraft(cfg) {
    const entries = cfg.plugins.filter(p => (p.type || p.name) === 'privacy_guard');
    const pg = entries[0] || {};
    const rawCats = pg.categories ?? pg.enabled_categories ?? pg.entities ?? null;
    const defaultCats = L1_CATEGORIES.map(c => c.id);
    let categories = defaultCats;
    if (Array.isArray(rawCats)) {
      categories = rawCats.map(c => (c === 'internal_net' ? 'network' : String(c)));
    } else if (rawCats && typeof rawCats === 'object') {
      categories = defaultCats.filter(id => {
        if (id === 'network' && rawCats.network === undefined && rawCats.internal_net !== undefined) {
          return Boolean(rawCats.internal_net);
        }
        return rawCats[id] === undefined ? true : Boolean(rawCats[id]);
      });
    }
    const rawBackend = String(pg.l2_backend || 'none');
    return {
      revision: cfg.revision,
      installed: Boolean(entries.length),
      readOnly: entries.length > 1 || (entries.length > 0 && pg.managed !== true),
      mode: !entries.length || pg.enabled === false ? 'off' : String(pg.mode || 'mask'),
      categories,
      allowlist: Array.isArray(pg.allowlist) ? [...pg.allowlist] : [],
      denylist: Array.isArray(pg.denylist) ? [...pg.denylist] : [],
      l2_backend: rawBackend === 'none' ? '' : rawBackend,
      l2_model_id: String(pg.l2_model_id || pg.model_id || ''),
      custom_labels: Array.isArray(pg.custom_labels) ? [...pg.custom_labels] : [],
      fail_mode: pg.fail_mode === 'closed' ? 'closed' : 'open',
    };
  }

  async function loadPrivacyModels(force = false) {
    if (!force && state.privacyModelsPayload) return state.privacyModelsPayload;
    try {
      const raw = await apiReq('/gateway/privacy/models');
      state.privacyModelsPayload = normalizePrivacyModels(raw);
    } catch (err) {
      if (err.status === 401 || err.name === 'AbortError') throw err;
      state.privacyModelsPayload = {
        runtime_available: false,
        runtime_detail: '',
        models: DEFAULT_P1_MODELS.map(m => ({...m})),
      };
    }
    return state.privacyModelsPayload;
  }

  function normalizePrivacyModels(raw) {
    const data = raw && typeof raw === 'object' ? raw : {};
    const list = Array.isArray(data.models) && data.models.length
      ? data.models.map(m => {
        const isInstalled = Boolean(
          m.installed
          || m.downloaded
          || m.status === 'installed'
          || m.status === 'ready'
          || m.status === 'downloaded',
        );
        const supported = m.supported !== false;
        return {
          id: String(m.id || m.model_id || ''),
          name: String(m.name || m.title || m.id || m.model_id || ''),
          size_mb: Number(m.size_mb || 0),
          license: String(m.license || ''),
          description: String(m.description || m.desc || ''),
          supports_custom_labels: Boolean(m.supports_custom_labels),
          supported,
          experimental: Boolean(m.experimental || !supported),
          unsupported_reason: String(m.unsupported_reason || ''),
          status: String(m.status || m.state || (isInstalled ? 'installed' : 'not_installed')),
          downloaded: isInstalled,
          progress: Number(m.progress_pct ?? m.progress ?? (isInstalled ? 100 : 0)),
          current_file: String(m.current_file || ''),
          error: String(m.error || ''),
        };
      })
      : DEFAULT_P1_MODELS.map(m => ({...m}));
    return {
      runtime_available: Boolean(data.runtime_available),
      runtime_detail: String(data.runtime_detail || data.note || ''),
      models: list,
    };
  }

  function stopPrivacyPolling() {
    state.privacyPollToken += 1;
    if (state.privacyPollTimer) {
      clearTimeout(state.privacyPollTimer);
      state.privacyPollTimer = null;
    }
    state.privacyPollInFlight = false;
  }

  function isPrivacyHostVisible(hostEl) {
    const gwView = node('gateway-view');
    if (!gwView || gwView.hidden) return false;
    if (!hostEl || !document.body.contains(hostEl)) return false;
    if (hostEl.hidden) return false;
    if (typeof hostEl.closest === 'function' && hostEl.closest('[hidden]')) return false;
    return true;
  }

  function ensurePrivacyPolling(hostEl) {
    const models = state.privacyModelsPayload?.models || [];
    const anyDownloading = models.some(m => m.status === 'downloading' || m.status === 'verifying');
    if (!anyDownloading || !isPrivacyHostVisible(hostEl)) {
      stopPrivacyPolling();
      return;
    }
    if (state.privacyPollTimer || state.privacyPollInFlight) return;
    const token = state.privacyPollToken;
    const scheduleNext = () => {
      if (token !== state.privacyPollToken) return;
      state.privacyPollTimer = setTimeout(async () => {
        state.privacyPollTimer = null;
        if (token !== state.privacyPollToken) return;
        if (!isPrivacyHostVisible(hostEl)) {
          stopPrivacyPolling();
          return;
        }
        state.privacyPollInFlight = true;
        try {
          await loadPrivacyModels(true);
          if (token !== state.privacyPollToken || !isPrivacyHostVisible(hostEl)) {
            stopPrivacyPolling();
            return;
          }
          const latestStatus = window.avalonGateway?.getSnapshot?.() || state.lastPrivacyStatus || {};
          if (!isEditing(hostEl)) {
            renderPrivacySection(hostEl, latestStatus, true);
          }
        } catch {
          stopPrivacyPolling();
          return;
        } finally {
          state.privacyPollInFlight = false;
        }
        if (token !== state.privacyPollToken) return;
        const stillBusy = (state.privacyModelsPayload?.models || []).some(
          m => m.status === 'downloading' || m.status === 'verifying',
        );
        if (stillBusy && isPrivacyHostVisible(hostEl)) {
          scheduleNext();
        } else {
          stopPrivacyPolling();
        }
      }, 1500);
    };
    scheduleNext();
  }

  function privacyBlockReason(draft) {
    if (!state.config) return '读取网关配置失败，请重新载入。';
    if (!state.config.initialized) return '请先点击「一键初始化并启动」初始化模型网关。';
    if (!draft?.installed) return '要设置脱敏策略，请先在「扩展 → 插件 → 内置」安装隐私脱敏。';
    if (draft?.revision !== state.config.revision) return configConflict().message;
    if (draft.readOnly) return '隐私插件由本地配置管理或存在重复项，请在本地配置中处理。';
    return '';
  }

  async function savePrivacyDraft(hostEl, status, feedbackEl) {
    const draft = state.privacyDraft;
    const session = state.session;
    if (!draft) return {ok: false, reloadError: ''};
    hostEl.inert = true;
    try {
      const blocked = privacyBlockReason(draft);
      if (blocked) throw new Error(blocked);
      const original = extractPrivacyDraft(state.config);
      const options = {};
      // Configure merges only the changed fields. In particular, toggling a plugin
      // must not replace its saved mode, custom rules or local backend options.
      if (!draft.installed || original.mode !== draft.mode) {
        options.enabled = draft.mode !== 'off';
        if (options.enabled) options.mode = draft.mode;
        else if (!draft.installed) options.mode = 'mask';
      }
      for (const key of ['allowlist', 'denylist', 'custom_labels', 'fail_mode']) {
        if (JSON.stringify(original[key]) !== JSON.stringify(draft[key])) options[key] = draft[key];
      }
      if (JSON.stringify(original.categories) !== JSON.stringify(draft.categories)) {
        options.categories = Object.fromEntries(L1_CATEGORIES.map(c => [c.id, draft.categories.includes(c.id)]));
      }
      if (original.l2_backend !== draft.l2_backend || original.l2_model_id !== draft.l2_model_id) {
        options.l2_backend = draft.l2_backend || 'none';
        if (draft.l2_model_id) options.l2_model_id = draft.l2_model_id;
      }
      if (!Object.keys(options).length) {
        state.privacyDirty = false;
        state.lastPrivacyFeedback = {text: '脱敏策略没有变更。', isError: false};
        return {ok: true, reloadError: ''};
      }
      const res = await saveConfig(draft.revision, {
        change: {kind: 'plugin', action: 'configure', id: 'privacy_guard', options},
      });
      if (session !== state.session) throw superseded();
      state.privacyDraft = extractPrivacyDraft(state.config);
      state.privacyDirty = false;
      if (res.reload_error) {
        const warnMsg = `隐私脱敏策略已保存，但网关热重载失败：${res.reload_error}`;
        state.lastPrivacyFeedback = {text: warnMsg, isError: true};
        if (feedbackEl) {
          feedbackEl.textContent = warnMsg;
          feedbackEl.className = 'state-note error';
          feedbackEl.hidden = false;
        }
        emitMutated({kind: 'privacy', reloadError: res.reload_error});
        notify(warnMsg, true);
        return {ok: true, reloadError: res.reload_error};
      }
      const okMsg = `隐私脱敏策略已保存${res.reloaded ? '并热重载' : ''}。`;
      state.lastPrivacyFeedback = {text: okMsg, isError: false};
      if (feedbackEl) {
        feedbackEl.textContent = okMsg;
        feedbackEl.className = 'state-note';
        feedbackEl.hidden = false;
      }
      emitMutated({kind: 'privacy'});
      notify('端侧隐私脱敏配置已保存');
      return {ok: true, reloadError: ''};
    } catch (err) {
      if (session !== state.session) return {ok: false, reloadError: ''};
      const errMsg = err.message || '保存脱敏配置失败';
      state.lastPrivacyFeedback = {text: errMsg, isError: true};
      if (feedbackEl) {
        feedbackEl.textContent = errMsg;
        feedbackEl.className = 'state-note error';
        feedbackEl.hidden = false;
      } else {
        notify(errMsg, true);
      }
      return {ok: false, reloadError: ''};
    } finally {
      if (session === state.session) hostEl.inert = false;
    }
  }

  async function renderPrivacySection(hostEl, status, skipFetch = false) {
    if (!hostEl || (!skipFetch && (state.privacyBusy || isEditing(hostEl)))) return;
    const session = state.session;
    const renderId = ++state.privacyRender;
    state.lastPrivacyStatus = status || state.lastPrivacyStatus || {};
    if (!skipFetch) {
      const results = await Promise.allSettled([
        loadConfig(true),
        loadPrivacyModels(true),
      ]);
      if (renderId !== state.privacyRender || state.privacyBusy || isEditing(hostEl)) return;
      const authErr = results.find(r => r.status === 'rejected' && r.reason && r.reason.status === 401);
      if (authErr) {
        if (typeof report === 'function') report(authErr.reason);
        return;
      }
    }
    if (state.config && (!state.privacyDirty || !state.privacyDraft)) {
      state.privacyDraft = extractPrivacyDraft(state.config);
    } else if (!state.config && !state.privacyDirty) {
      state.privacyDraft = null;
    }
    const draft = state.privacyDraft;
    const blocked = privacyBlockReason(draft);
    const reloadDraft = btn(state.privacyDirty ? '放弃草稿并重新载入' : '重新载入配置', async () => {
      if (state.privacyBusy) return;
      reloadDraft.disabled = true;
      try {
        await loadConfig(true);
        if (session !== state.session) return;
        state.privacyDirty = false;
        state.lastPrivacyFeedback = null;
        await renderPrivacySection(hostEl, state.lastPrivacyStatus, true);
      } catch (err) {
        if (session === state.session) notify(err.message || '重新载入配置失败', true);
      } finally {
        reloadDraft.disabled = false;
      }
    }, 'quiet');
    if (!draft) {
      hostEl.replaceChildren(make('p', blocked, 'state-note error'), reloadDraft);
      return;
    }
    if (state.config?.initialized && !draft.installed) {
      const hint = make('p', blocked, 'state-note');
      hostEl.replaceChildren(hint);
      if (window.AvalonExtensions?.allowed()) hostEl.append(btn('前往内置插件',
        () => window.AvalonExtensions.open('builtin', {search:'隐私脱敏', kind: 'privacy'}), 'quiet'));
      return;
    }
    const modelsData = state.privacyModelsPayload || {
      runtime_available: false,
      runtime_detail: '',
      models: DEFAULT_P1_MODELS.map(m => ({...m})),
    };

    const container = make('div', '', 'gw-privacy-wrap');

    // Card 1: L1 Deterministic Rules & Mode
    const l1Card = make('section', '', 'gw-privacy-card');
    const l1Head = make('div', '', 'gw-pool-head');
    const l1Title = make('div', '', 'gw-pool-title-group');
    const modeBadge = make('span');
    function updateModeBadge() {
      const modeText = draft.mode === 'off' ? '已关闭' : `模式 · ${draft.mode}`;
      modeBadge.textContent = draft.readOnly ? '本地管理' : (state.privacyDirty ? '未保存 · ' : '') + modeText;
      modeBadge.className = 'pill ' + (draft.mode === 'off' || blocked ? 'gw-pill-off' : 'status-active');
    }
    updateModeBadge();
    l1Title.append(make('h2', '端侧隐私脱敏与可逆还原 (Privacy Guard)'), modeBadge);
    const saveFeedback = make('p', '', 'state-note');
    saveFeedback.setAttribute('role', 'status');
    if (state.lastPrivacyFeedback && state.lastPrivacyFeedback.text) {
      saveFeedback.textContent = state.lastPrivacyFeedback.text;
      saveFeedback.className = state.lastPrivacyFeedback.isError ? 'state-note error' : 'state-note';
      saveFeedback.hidden = false;
    } else {
      saveFeedback.hidden = true;
    }

    function markPrivacyDirty() {
      state.privacyDirty = true;
      state.lastPrivacyFeedback = null;
      saveFeedback.hidden = true;
      updateModeBadge();
    }

    const saveBtn = btn('保存脱敏策略', async () => {
      if (state.privacyBusy || draft !== state.privacyDraft) return;
      state.privacyBusy = true;
      saveBtn.disabled = true;
      try {
        await savePrivacyDraft(hostEl, window.avalonGateway?.getSnapshot?.() || state.lastPrivacyStatus, saveFeedback);
      } finally {
        if (session === state.session) {
          state.privacyBusy = false;
          await renderPrivacySection(hostEl, state.lastPrivacyStatus, true);
        }
      }
    }, 'primary');
    l1Head.append(l1Title, saveBtn);
    if (blocked) {
      l1Head.append(reloadDraft);
      saveFeedback.textContent = state.lastPrivacyFeedback?.isError && !state.config
        ? state.lastPrivacyFeedback.text : blocked;
      saveFeedback.className = 'state-note error';
      saveFeedback.hidden = false;
    }
    l1Card.append(l1Head);

    // Mode Segmented Bar
    const modeRow = make('div', '', 'gw-privacy-mode-row');
    const modeSeg = make('div', '', 'segmented');
    modeSeg.setAttribute('role', 'group');
    modeSeg.setAttribute('aria-label', '选择隐私脱敏模式');
    const modeDesc = make('p', '', 'muted gw-privacy-mode-desc');
    const syncModeDesc = () => {
      const hit = PRIVACY_MODES.find(m => m.value === draft.mode) || PRIVACY_MODES[0];
      modeDesc.textContent = hit.desc;
    };
    syncModeDesc();

    for (const m of PRIVACY_MODES) {
      const b = btn(m.label, () => {
        draft.mode = m.value;
        markPrivacyDirty();
        for (const sib of modeSeg.querySelectorAll('button')) {
          sib.setAttribute('aria-pressed', String(sib.dataset.mode === draft.mode));
        }
        syncModeDesc();
      });
      b.dataset.mode = m.value;
      b.setAttribute('aria-pressed', String(draft.mode === m.value));
      modeSeg.append(b);
    }
    modeRow.append(modeSeg, modeDesc);
    l1Card.append(modeRow);

    // L1 Entity Categories
    const catWrap = make('div', '', 'gw-privacy-block');
    catWrap.append(make('strong', 'L1 确定性检测实体类别（零外部依赖，严格跳过 tool_call_id 等协议字段）', 'gw-privacy-subhead'));
    const catGrid = make('div', '', 'gw-chip-list gw-privacy-cats');
    for (const cat of L1_CATEGORIES) {
      const lb = make('label', '', 'confirm-line gw-chip');
      lb.title = cat.hint;
      const chk = make('input');
      chk.type = 'checkbox';
      chk.checked = draft.categories.includes(cat.id);
      chk.addEventListener('change', () => {
        markPrivacyDirty();
        if (chk.checked) {
          if (!draft.categories.includes(cat.id)) draft.categories.push(cat.id);
        } else {
          draft.categories = draft.categories.filter(x => x !== cat.id);
        }
      });
      lb.append(chk, make('span', cat.label));
      catGrid.append(lb);
    }
    catWrap.append(catGrid);
    l1Card.append(catWrap);

    // Allowlist & Denylist
    const listsGrid = make('div', '', 'rt-config-grid gw-privacy-lists');

    const allowLb = make('label', '自定义免脱敏白名单（逗号或换行分隔）');
    const allowIn = make('textarea');
    allowIn.rows = 2;
    allowIn.spellcheck = false;
    allowIn.placeholder = '例如 example.com, public-demo-token';
    allowIn.value = draft.allowlist.join('\n');
    allowIn.addEventListener('input', () => {
      markPrivacyDirty();
      draft.allowlist = splitListText(allowIn.value);
    });
    allowLb.append(allowIn);

    const denyLb = make('label', '自定义敏感词 / 内部代号黑名单（命中标为 PII_CUSTOM）');
    const denyIn = make('textarea');
    denyIn.rows = 2;
    denyIn.spellcheck = false;
    denyIn.placeholder = '例如 内部代号甲, Project-Orion, 客户公司全称';
    denyIn.value = draft.denylist.join('\n');
    denyIn.addEventListener('input', () => {
      markPrivacyDirty();
      draft.denylist = splitListText(denyIn.value);
    });
    denyLb.append(denyIn);

    listsGrid.append(allowLb, denyLb);
    l1Card.append(listsGrid);

    // Fail Mode
    const failRow = make('div', '', 'gw-privacy-fail-row');
    failRow.append(make('strong', '端侧小模型异常降级策略：', 'gw-privacy-subhead'));
    const failSeg = make('div', '', 'segmented');
    failSeg.setAttribute('role', 'group');
    failSeg.setAttribute('aria-label', '选择端侧模型异常降级策略');
    for (const opt of [
      {value: 'open', label: 'Fail-Open 降级 L1（默认推荐）'},
      {value: 'closed', label: 'Fail-Closed 严格阻断'},
    ]) {
      const b = btn(opt.label, () => {
        draft.fail_mode = opt.value;
        markPrivacyDirty();
        for (const sib of failSeg.querySelectorAll('button')) {
          sib.setAttribute('aria-pressed', String(sib.dataset.fail === draft.fail_mode));
        }
      });
      b.dataset.fail = opt.value;
      b.setAttribute('aria-pressed', String(draft.fail_mode === opt.value));
      failSeg.append(b);
    }
    failRow.append(failSeg);
    l1Card.append(failRow, saveFeedback);

    // Card 2: P1 On-Device Small Models (CheezOne 150MB & GLiNER2 300MB)
    const p1Card = make('section', '', 'gw-privacy-card gw-privacy-models');
    const p1Head = make('div', '', 'gw-pool-head');
    const p1Title = make('div', '', 'gw-pool-title-group');
    p1Title.append(
      make('h3', 'P1 端侧小模型（可选 L2 语义识别 · 主包零膨胀按需下载）'),
      make(
        'span',
        modelsData.runtime_available ? 'ONNX Runtime 已就绪' : '仅 L1 规则可用（未检测到 onnxruntime）',
        'pill ' + (modelsData.runtime_available ? 'status-succeeded' : 'status-decision'),
      ),
    );
    const refreshModelsBtn = btn('刷新模型状态', async () => {
      if (state.privacyBusy) return;
      state.privacyBusy = true;
      refreshModelsBtn.disabled = true;
      try {
        await loadPrivacyModels(true);
        renderPrivacySection(hostEl, window.avalonGateway?.getSnapshot?.() || state.lastPrivacyStatus, true);
      } catch (err) {
        if (err && err.status === 401 && typeof report === 'function') {
          report(err);
        } else {
          notify(err?.message || '刷新端侧模型状态失败', true);
        }
      } finally {
        if (session === state.session) state.privacyBusy = false;
        refreshModelsBtn.disabled = false;
      }
    }, 'quiet');
    p1Head.append(p1Title, refreshModelsBtn);
    p1Card.append(p1Head);

    const modelGrid = make('div', '', 'gw-model-grid');
    for (const model of modelsData.models) {
      const isUnsupported = model.supported === false;
      const mCard = make('article', '', 'gw-model-card' + (draft.l2_model_id === model.id ? ' is-selected' : ''));
      const mHead = make('div', '', 'gw-pool-head');
      const mTitles = make('div', '', 'gw-pool-title-group');
      mTitles.append(make('strong', model.name));
      if (model.size_mb > 0 && !model.name.includes('MB')) {
        mTitles.append(make('span', `~${model.size_mb}MB`, 'pill gw-stat-chip'));
      }
      if (isUnsupported) {
        mTitles.append(make('span', '实验态 · 暂未接入推理', 'pill status-decision'));
      } else if (model.experimental) {
        mTitles.append(make('span', '实验态', 'pill status-decision'));
      }
      if (model.supports_custom_labels) {
        mTitles.append(make('span', '支持自定义内部代号', 'pill gw-pill-auto'));
      }

      const isDownloading = model.status === 'downloading' || model.status === 'verifying';
      const isReady = Boolean(model.downloaded || model.status === 'installed' || model.status === 'ready' || model.status === 'downloaded');
      const isActive = draft.l2_backend === 'onnx' && draft.l2_model_id === model.id;
      const statusText = isDownloading
        ? `下载中 ${Math.round(model.progress || 0)}%`
        : model.status === 'error'
          ? '下载失败'
          : isActive
            ? '当前 L2 引擎'
            : isReady
              ? (isUnsupported ? '已下载（暂不可启用）' : '已下载就绪')
              : '未下载';
      const statusCls = isActive || (isReady && !isUnsupported)
        ? 'status-succeeded'
        : isDownloading
          ? 'status-active'
          : (isReady && isUnsupported)
            ? 'status-decision'
            : model.status === 'error'
              ? 'status-failed'
              : 'gw-pill-off';
      mHead.append(mTitles, make('span', statusText, 'pill ' + statusCls));

      mCard.append(mHead, make('p', model.description, 'gw-plugin-desc'));

      if (isUnsupported) {
        const reason = model.unsupported_reason || '该模型推理引擎尚未集成，暂不可启用为 L2 引擎，请优先使用 CheezOne 中文 ONNX 模型或 Ollama 后端。';
        mCard.append(make('p', `实验态说明：${reason}`, 'state-note'));
      }

      if (isDownloading) {
        const progWrap = make('div', '', 'gw-progress-wrap');
        const prog = document.createElement('progress');
        prog.className = 'gw-progress';
        prog.max = 100;
        prog.value = Math.max(0, Math.min(100, Number(model.progress || 0)));
        const progText = model.current_file
          ? `${Math.round(prog.value)}% · ${model.current_file}`
          : `${Math.round(prog.value)}%`;
        progWrap.append(prog, make('span', progText, 'gw-mono-cell'));
        mCard.append(progWrap);
      }

      if (model.error) {
        mCard.append(make('p', model.error, 'state-note error'));
      }

      const mActions = make('div', '', 'gw-key-actions');
      if (!isReady && !isDownloading) {
        const dlLabel = isUnsupported ? '暂未开放下载（实验态）' : '一键下载模型';
        const dlBtn = btn(dlLabel, async () => {
          if (isUnsupported) {
            notify(model.unsupported_reason || '该实验模型暂未开放下载，请优先使用 CheezOne 中文 ONNX 模型或 Ollama 后端。', true);
            return;
          }
          dlBtn.disabled = true;
          try {
            await apiReq('/gateway/privacy/models/download', {model_id: model.id}, 'POST', 15000);
            await loadPrivacyModels(true);
            renderPrivacySection(hostEl, window.avalonGateway?.getSnapshot?.() || state.lastPrivacyStatus, true);
            ensurePrivacyPolling(hostEl);
            notify(`已启动 ${model.name} 后台下载`);
          } catch (err) {
            if (err && err.status === 401 && typeof report === 'function') {
              report(err);
            } else {
              notify(err?.message || '启动模型下载失败', true);
            }
          } finally {
            if (!isUnsupported) dlBtn.disabled = false;
          }
        }, isUnsupported ? 'quiet' : 'primary');
        if (isUnsupported) {
          dlBtn.disabled = true;
          dlBtn.title = model.unsupported_reason || '该实验模型暂未开放下载';
        }
        mActions.append(dlBtn);
      }

      if (isReady) {
        const disableEnable = !isActive && isUnsupported;
        const useLabel = isActive
          ? '取消设为 L2 引擎'
          : (disableEnable ? '暂不可启用（实验态）' : '启用为 L2 引擎');
        const useBtn = btn(useLabel, async () => {
          if (state.privacyBusy) return;
          if (!isActive && isUnsupported) {
            notify(model.unsupported_reason || '该实验模型暂不可作为 ONNX L2 引擎启用。', true);
            return;
          }
          state.privacyBusy = true;
          useBtn.disabled = true;
          try {
            if (isActive) {
              draft.l2_backend = '';
              draft.l2_model_id = '';
            } else {
              draft.l2_backend = 'onnx';
              draft.l2_model_id = model.id;
              if (draft.mode === 'off') draft.mode = 'mask';
            }
            markPrivacyDirty();
            const latestStatus = window.avalonGateway?.getSnapshot?.() || state.lastPrivacyStatus;
            await savePrivacyDraft(hostEl, latestStatus, saveFeedback);
            if (session === state.session) renderPrivacySection(hostEl, latestStatus, true);
          } catch (err) {
            notify(err?.message || '切换 L2 端侧模型失败', true);
          } finally {
            if (session === state.session) state.privacyBusy = false;
            if (!disableEnable) useBtn.disabled = false;
          }
        }, isActive ? 'quiet' : 'primary');
        if (disableEnable) {
          useBtn.disabled = true;
          useBtn.title = model.unsupported_reason || '该模型推理引擎尚未集成，暂不可启用为 L2 引擎';
        }
        mActions.append(useBtn);

        if (state.pendingDeleteModelId === model.id) {
          const confirmDel = btn('确认删除文件', async () => {
            if (state.privacyBusy) return;
            state.privacyBusy = true;
            confirmDel.disabled = true;
            try {
              const wasActiveL2 = draft.l2_backend === 'onnx' && draft.l2_model_id === model.id;
              const latestStatus = window.avalonGateway?.getSnapshot?.() || state.lastPrivacyStatus;
              if (wasActiveL2) {
                draft.l2_backend = '';
                draft.l2_model_id = '';
                markPrivacyDirty();
                const saved = await savePrivacyDraft(hostEl, latestStatus, saveFeedback);
                if (session !== state.session) return;
                if (!saved.ok || saved.reloadError) {
                  renderPrivacySection(hostEl, latestStatus, true);
                  return;
                }
              }
              const delRes = await apiReq('/gateway/privacy/models/' + encodeURIComponent(model.id), undefined, 'DELETE');
              if (delRes && delRes.ok === false) {
                throw new Error(delRes.error || '删除模型失败，请稍后重试');
              }
              state.pendingDeleteModelId = '';
              await loadPrivacyModels(true);
              renderPrivacySection(hostEl, latestStatus, true);
              if (!wasActiveL2) {
                notify(`已删除端侧模型 ${model.name}`);
              } else {
                notify(`已删除端侧模型 ${model.name}，并已自动回落为 L1 规则脱敏`);
              }
            } catch (err) {
              notify(err?.message || '删除模型失败', true);
            } finally {
              if (session === state.session) state.privacyBusy = false;
              confirmDel.disabled = false;
            }
          }, 'danger');
          const cancelDel = btn('取消', () => {
            state.pendingDeleteModelId = '';
            renderPrivacySection(hostEl, window.avalonGateway?.getSnapshot?.() || state.lastPrivacyStatus, true);
          }, 'quiet');
          mActions.append(confirmDel, cancelDel);
        } else {
          mActions.append(btn('删除模型', () => {
            state.pendingDeleteModelId = model.id;
            renderPrivacySection(hostEl, window.avalonGateway?.getSnapshot?.() || state.lastPrivacyStatus, true);
          }, 'danger-outline'));
        }
      }

      mCard.append(mActions);
      modelGrid.append(mCard);
    }
    p1Card.append(modelGrid);

    // Custom Labels Editor (especially for GLiNER2)
    const labelBlock = make('div', '', 'gw-privacy-block gw-custom-labels-block');
    labelBlock.append(make('strong', 'GLiNER2 自定义实体标签（中文内部项目代号 / 客户名称 / 专有术语）', 'gw-privacy-subhead'));
    const labelInputRow = make('div', '', 'gw-inline-add-row');
    const labelIn = make('input');
    labelIn.type = 'text';
    labelIn.maxLength = 40;
    labelIn.placeholder = '输入自定义实体类别，例如：内部项目代号、合同编号、客户公司名';
    const addLabelBtn = btn('添加标签', () => {
      const val = labelIn.value.trim();
      if (!val) return;
      if (!draft.custom_labels.includes(val)) {
        draft.custom_labels.push(val);
        markPrivacyDirty();
        renderCustomLabelChips();
      }
      labelIn.value = '';
    }, 'quiet');
    labelIn.addEventListener('keydown', ev => {
      if (ev.key === 'Enter') {
        ev.preventDefault();
        addLabelBtn.click();
      }
    });
    labelInputRow.append(labelIn, addLabelBtn);

    const labelChipsHost = make('div', '', 'gw-chip-list');
    function renderCustomLabelChips() {
      labelChipsHost.replaceChildren();
      if (!draft.custom_labels.length) {
        labelChipsHost.append(make('small', '暂无自定义标签。添加后点击上方「保存脱敏策略」即可生效。', 'muted'));
        return;
      }
      for (const lbl of draft.custom_labels) {
        const chip = make('span', '', 'pill gw-chip');
        chip.append(make('span', lbl));
        const rm = btn('×', () => {
          draft.custom_labels = draft.custom_labels.filter(x => x !== lbl);
          markPrivacyDirty();
          renderCustomLabelChips();
        }, 'quiet gw-chip-remove');
        rm.setAttribute('aria-label', `移除标签 ${lbl}`);
        chip.append(rm);
        labelChipsHost.append(chip);
      }
    }
    renderCustomLabelChips();

    labelBlock.append(labelInputRow, labelChipsHost);
    p1Card.append(labelBlock);

    container.append(l1Card, p1Card);
    if (blocked) {
      for (const control of container.querySelectorAll('textarea')) control.readOnly = true;
      for (const control of container.querySelectorAll('button, input, select')) {
        if (control !== reloadDraft) control.disabled = true;
      }
    }
    hostEl.replaceChildren(container);
    ensurePrivacyPolling(hostEl);
  }

  // -------------------------------------------------------------------------
  // 8. Connectivity Tester Dialog
  // -------------------------------------------------------------------------
  function openTestDialog(status, initialAlias = '', preferredProtocol = '') {
    let dlg = state.dialogs.test;
    if (!dlg || !document.body.contains(dlg)) {
      dlg = make('dialog', '', 'wide-dialog gw-editor-dialog gw-test-dialog');
      dlg.id = 'gw-test-dialog';
      dlg.setAttribute('aria-labelledby', 'gw-test-title');
      bindDialogLifecycle(dlg, () => dlg.replaceChildren());
      document.body.append(dlg);
      state.dialogs.test = dlg;
    }

    const groups = state.config?.route_groups ?? status?.route_groups ?? {};
    const aliases = [...new Set([...Object.keys(state.config?.routes || {}), ...Object.keys(status?.routes || {}), ...Object.keys(groups)])];
    const defaultAlias = initialAlias || aliases[0] || '';

    const top = make('div', '', 'dialog-top');
    const title = make('h2', '本地模型网关 · 连通性与协议测试');
    title.id = 'gw-test-title';
    top.append(title, btn('关闭', () => closeDialogModal(dlg), 'quiet'));

    const form = make('form', '', 'rt-subform gw-test-panel');
    const grid = make('div', '', 'rt-config-grid');

    const aliasLb = make('label', '目标路由别名');
    const aliasSelect = make('select');
    const list = [...aliases];
    if (defaultAlias && !list.includes(defaultAlias)) list.unshift(defaultAlias);
    for (const al of list) aliasSelect.append(new Option(al, al));
    aliasSelect.value = defaultAlias;
    aliasLb.append(aliasSelect);

    const protoLb = make('label', '测试协议');
    const protoSelect = make('select');
    protoSelect.append(
      new Option('OpenAI Chat (/v1/chat/completions)', 'chat'),
      new Option('OpenAI Responses (/v1/responses)', 'responses'),
      new Option('Anthropic (/v1/messages)', 'messages'),
      new Option('Gemini (/v1beta/models/...)', 'gemini'),
    );
    protoLb.append(protoSelect);

    grid.append(aliasLb, protoLb);

    const sendLabel = make('label', '', 'confirm-line');
    const sendMessage = make('input');
    sendMessage.type = 'checkbox';
    sendMessage.id = 'gw-test-send-message';
    sendMessage.checked = false;
    sendMessage.disabled = !defaultAlias || Boolean(state.config?.pending_reload);
    sendLabel.append(sendMessage, make('span', '向此路由的上游发送测试消息「ping」（可能产生费用）'));
    if (state.config?.pending_reload) sendLabel.append(make('span', '请先应用已保存的配置。', 'gc-tag warn'));

    function preferNativeProtocol() {
      const alias = aliasSelect.value;
      const native = (groups[alias]?.members || [alias])
        .map(name => state.config?.routes?.[name] || status?.routes?.[name])
        .filter(route => route && !route.paused)
        .flatMap(route => (route.upstreams || []).flatMap(up => up.protocols || []));
      const candidates = [alias === initialAlias ? preferredProtocol : '', ...native];
      protoSelect.value = candidates
        .map(value => value === 'openai' ? 'chat' : value === 'anthropic' ? 'messages' : value)
        .find(value => PROTOCOL_OPTIONS.some(p => p.id === value)) || 'chat';
    }
    preferNativeProtocol();
    const resultHost = make('div', '', 'gw-test-result');
    resultHost.setAttribute('aria-live', 'polite');

    function renderTestResult(res) {
      if (!res) {
        const hint = sendMessage.checked
          ? '将按所选协议经网关发送一次 ping。多节点路由按当前策略选择上游，可能发生故障转移。'
          : '只检查本机网关的模型清单中是否有该别名，不验证上游密钥和响应。';
        resultHost.replaceChildren(make('p', defaultAlias ? hint : '暂无路由别名，请先添加供应商并启动模型网关。', 'muted'));
        return;
      }
      const card = make('div', '', 'gw-test-result-card ' + (res.ok ? 'is-ok' : 'is-error'));
      const head = make('div', '', 'gw-pool-head');
      const badges = make('div', '', 'gw-pool-title-group');
      const code = Number(res.status_code || 0);
      const summary = sendMessage.checked
        ? (res.ok ? '路由测试请求成功' : '路由测试请求失败')
        : (res.ok ? '本机别名已确认，未测试上游' : '本机别名检查失败');
      badges.append(
        make('span', summary, 'pill ' + (res.ok ? 'status-succeeded' : 'status-failed')),
        make('span', code ? `HTTP ${code}` : '未收到 HTTP 响应', 'pill gw-stat-chip'),
      );
      if (Number.isFinite(Number(res.latency_ms)) && Number(res.latency_ms) >= 0) {
        badges.append(make('span', `延迟 ${Math.round(Number(res.latency_ms))} ms`, 'pill gw-stat-chip'));
      }
      if (res.endpoint) {
        badges.append(make('code', String(res.endpoint), 'gw-plugin-id'));
      }
      head.append(badges);
      card.append(head);

      const stripped = Array.isArray(res.stripped_fields) ? res.stripped_fields.filter(Boolean) : [];
      if (stripped.length) {
        const sRow = make('div', '', 'gw-chip-list');
        sRow.append(make('span', '兼容模式温和剥离字段：', 'muted'));
        for (const f of stripped) {
          sRow.append(make('span', String(f), 'pill status-decision'));
        }
        card.append(sRow);
      }

      if (res.preview) {
        const pre = make('pre', '', 'gw-snippet-pre');
        pre.append(make('code', typeof res.preview === 'string' ? res.preview : JSON.stringify(res.preview, null, 2)));
        card.append(pre);
      }

      if (res.error) {
        card.append(make('p', `诊断信息：${res.error}`, 'state-note error'));
      }

      resultHost.replaceChildren(card);
    }

    const actions = make('div', '', 'dialog-actions');
    const runBtn = make('button', '', 'primary');
    runBtn.type = 'submit';
    actions.append(btn('关闭', () => closeDialogModal(dlg)), runBtn);
    form.append(grid, sendLabel, resultHost, actions);

    function resetTest() {
      runBtn.disabled = !defaultAlias;
      runBtn.textContent = sendMessage.checked ? '发送 ping 并测试' : '检查本机别名';
      renderTestResult(null);
    }
    aliasSelect.addEventListener('change', () => {
      preferNativeProtocol();
      sendMessage.checked = false;
      resetTest();
    });
    protoSelect.addEventListener('change', resetTest);
    sendMessage.addEventListener('change', resetTest);
    resetTest();

    form.addEventListener('submit', async ev => {
      ev.preventDefault();
      if (runBtn.disabled || !dlg.open || !dlg.contains(form)) return;
      const controls = [runBtn, aliasSelect, protoSelect, sendMessage];
      for (const control of controls) control.disabled = true;
      const label = runBtn.textContent;
      runBtn.textContent = '正在探测…';
      const progress = sendMessage.checked ? '正在通过网关发送测试消息…' : '正在读取本机模型清单…';
      resultHost.replaceChildren(make('p', progress, 'muted'));
      try {
        const res = await apiReq('/gateway/test', {
          alias: aliasSelect.value,
          protocol: protoSelect.value,
          send_message: sendMessage.checked,
        }, 'POST', 25000);
        if (dlg.open && dlg.contains(form)) renderTestResult(res);
      } catch (err) {
        if (!dlg.open || !dlg.contains(form)) return;
        renderTestResult({
          ok: false,
          status_code: err.status || 0,
          error: err.message || '测试请求失败，请确认本地模型网关已启动。',
        });
      } finally {
        for (const control of controls) control.disabled = false;
        runBtn.textContent = label;
      }
    });

    dlg.replaceChildren(top, form);
    showDialogModal(dlg);
  }

  // -------------------------------------------------------------------------
  // Public Module API
  // -------------------------------------------------------------------------
  window.AvalonGatewayEditor = {
    setOnMutated(cb) {
      state.onMutated = typeof cb === 'function' ? cb : null;
    },
    loadConfig,
    saveConfig,
    getCachedConfig() {
      return state.config;
    },
    renderEndpointsBar,
    openSettingsDialog,
    openRouteEditor,
    toggleRoutePause,
    deleteRoute,
    renderKeysPanel,
    renderPrivacySection,
    stopPrivacyPolling,
    openTestDialog,
    showOneTimeSecretDialog,
    closeAllDialogs,
    fmtContextWindow,
    isEditing,
    hasOpenDialog,
    issuingKey: () => state.issuingKey,
    reset() {
      state.session++;
      state.issuingKey = false;
      state.privacyRender++;
      stopPrivacyPolling();
      state.configRead = null;
      state.configWriting = false;
      state.config = null;
      state.keysPayload = null;
      state.privacyModelsPayload = null;
      state.privacyBusy = false;
      state.lastPrivacyStatus = null;
      state.lastPrivacyFeedback = null;
      if (Array.isArray(state.activeRouteDraftUpstreams)) {
        for (const u of state.activeRouteDraftUpstreams) {
          if (u && typeof u === 'object') u.new_api_key = '';
        }
      }
      state.activeRouteDraftUpstreams = null;
      state.activeSecretText = '';
      state.keysFormOpen = false;
      state.pendingDeleteKeyId = '';
      state.pendingDeleteModelId = '';
      state.privacyDirty = false;
      state.privacyDraft = null;
      closeAllDialogs();
      // Clear sensitive DOM synchronously, even before native dialog close events.
      for (const dlg of Object.values(state.dialogs)) {
        if (!dlg) continue;
        for (const input of dlg.querySelectorAll('input, textarea')) input.value = '';
        dlg.replaceChildren();
        dlg.remove();
      }
      for (const key of Object.keys(state.dialogs)) state.dialogs[key] = null;
      for (const id of ['gw-privacy-host', 'gw-panel-keys']) {
        const host = node(id);
        if (host) {
          host.inert = false;
          host.replaceChildren();
        }
      }
    },
  };
})();
