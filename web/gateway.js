'use strict';

/* Avalon Local Model Gateway Console (BYOK Model Gateway).
 * Depends on window.AvalonGatewayEditor (web/gateway-editor.js loaded prior).
 * Strict CSP compliant: DOM construction only, zero raw HTML injection, zero inline styles.
 * Never displays provider API keys or prompt payloads.
 */
(() => {
  const STRATEGY_LABELS = Object.freeze({
    order: '顺序容灾',
    rotate: '轮询均衡',
    weight: '加权分发',
    least_used: '最少使用',
    fastest: '最快响应 (EWMA)',
    cheapest: '成本优先',
    fit: '上下文适配',
    drain: '节点排空',
    smart: '智能路由',
  });

  const STAYS_LABELS = Object.freeze({
    auto: '自动粘性',
    session: '会话固定',
    turn: '单轮固定',
    off: '无粘性',
    strict: '严格固定',
  });

  const PROTOCOL_LABELS = Object.freeze({
    chat: 'Chat',
    responses: 'Responses',
    messages: 'Messages',
    gemini: 'Gemini',
    openai: 'OpenAI',
    anthropic: 'Anthropic',
  });

  const BUILTIN_PLUGINS = window.AvalonCatalogUI?.runtimeRules || [];

  const DEFAULT_CONNECT_GROUPS = Object.freeze([
    {
      id: 'cli',
      title: 'CLI Agent',
      items: [
        {id: 'claude', label: 'Claude Code', hint: '命令级环境变量接入 Anthropic Messages 端点，不落盘明文密钥。'},
        {id: 'codex', label: 'Codex CLI', hint: '写入 ~/.codex/config.toml，通过 RELAYDESK_MODEL_KEY 接入 Responses 协议。'},
        {id: 'opencode', label: 'OpenCode', hint: '写入 ~/.config/opencode/opencode.json 自定义 provider，接入 OpenAI 兼容端点。'},
        {id: 'hermes', label: 'Hermes Agent', hint: '添加到 Hermes 模型别名配置，使用 custom OpenAI 兼容入口。'},
        {id: 'gemini_cli', label: 'Gemini CLI', hint: '通过 GOOGLE_GEMINI_BASE_URL 接入本地模型网关 /v1beta 原生翻译端点。'},
      ],
    },
    {
      id: 'ide',
      title: 'IDE 扩展',
      items: [
        {id: 'cursor', label: 'Cursor', hint: '在 Cursor Settings → Models 中填写 Base URL、独立网关 Key 与路由别名（勿写入 mcp.json）。'},
        {id: 'cline', label: 'Cline', hint: '在 Cline 插件设置中选择 OpenAI Compatible Provider 并填入本地模型网关端点与 Key。'},
        {id: 'roo_code', label: 'Roo Code', hint: '在 Roo Code 设置中选择 OpenAI Compatible Provider 并填入本地模型网关端点与 Key。'},
        {id: 'windsurf', label: 'Windsurf', hint: '在 Windsurf 自定义模型设置中配置 OpenAI 兼容 Base URL 与独立受限密钥。'},
      ],
    },
    {
      id: 'sdk',
      title: 'SDK / curl',
      items: [
        {id: 'openai', label: 'OpenAI SDK', hint: '适用于官方 OpenAI Python/Node SDK 与任意 OpenAI 兼容客户端。'},
        {id: 'anthropic', label: 'Anthropic SDK', hint: '适用于官方 Anthropic Python/TypeScript SDK 接入本地模型网关。'},
        {id: 'gemini', label: 'Gemini SDK', hint: '适用于 Google GenAI SDK 接入本地模型网关 /v1beta 端点。'},
        {id: 'langchain', label: 'LangChain', hint: '适用于 LangChain ChatOpenAI 接入本地模型网关路由池。'},
        {id: 'curl', label: 'curl 探测', hint: '在终端快速验证本地模型网关连通性与路由响应。'},
        {id: 'antigravity_mcp', label: 'Antigravity MCP', hint: '接入 Avalon 统一 MCP 工具（圆桌、按需交接、项目库）。'},
        {id: 'pool_template', label: '路由池模板', hint: '多上游容灾 + 网关插件配置示例（仅引用本地环境变量）。'},
      ],
    },
  ]);

  const DEFAULT_PLATFORM = (() => {
    try {
      const ua = `${navigator.platform || ''} ${navigator.userAgent || ''}`.toLowerCase();
      return ua.includes('win') ? 'powershell' : 'posix';
    } catch {
      return 'posix';
    }
  })();

  let lastStatus = null;
  let lastUsage = null;
  let lastSnippets = null;
  let lastProviders = null;
  let providersLoadError = '';
  let lastSnippetsKey = '';
  let renderedSnippetKey = '';
  let snippetRequest = null;
  let refreshId = 0;
  let gatewaySession = 0;
  let startupFailure = '';
  let statusFetchedAt = 0;
  let privacyDemo = Boolean(window.AvalonCatalogUI?.isPrivate());
  let recentFilter = 'all';
  let logFilterAgent = '';
  let logFilterAlias = '';
  let logFilterModel = '';
  let activeTab = 'overview';
  let activeSnippetId = 'claude';
  let connectAlias = '';
  let connectPlatform = DEFAULT_PLATFORM; // 'powershell' | 'posix'
  let pendingDeleteRoute = '';
  let bound = false;
  let busyAction = false;
  let verifyBusy = false;
  let prefsBusy = false;
  let countdownTimer = null;

  function isEnglish() {
    return window.avalonI18n?.getLocale?.() === 'en';
  }

  function tr(key, fallback, params) {
    if (window.avalonI18n && typeof window.avalonI18n.t === 'function') {
      return window.avalonI18n.t(key, fallback, params);
    }
    if (!params || typeof params !== 'object') return fallback;
    return String(fallback).replace(/\{([a-zA-Z0-9_]+)\}/g, (m, k) => (
      Object.prototype.hasOwnProperty.call(params, k) && params[k] != null ? String(params[k]) : m
    ));
  }

  function safeHttpsUrl(raw) {
    if (typeof raw !== 'string') return '';
    const trimmed = raw.trim();
    if (!trimmed.startsWith('https://')) return '';
    try {
      const parsed = new URL(trimmed);
      if (parsed.protocol !== 'https:' || !parsed.hostname) return '';
      return parsed.toString();
    } catch {
      return '';
    }
  }

  function editor() {
    return window.AvalonGatewayEditor || null;
  }

  function node(id) {
    return document.getElementById(id);
  }

  function make(tag, text, className) {
    const item = document.createElement(tag);
    if (text !== undefined && text !== null && text !== '') item.textContent = text;
    if (className) item.className = className;
    return item;
  }

  function btn(text, onClick, className) {
    const control = make('button', text, className);
    control.type = 'button';
    if (typeof onClick === 'function') control.addEventListener('click', onClick);
    return control;
  }

  const maskMaps = {
    alias: new Map(),
    upstream: new Map(),
    model: new Map(),
    agent: new Map(),
  };

  function maskValue(kind, raw) {
    if (!privacyDemo || !raw) return raw || '—';
    const text = String(raw);
    if (kind === 'alias' && text.startsWith('auto/')) {
      return 'auto/' + maskValue('model', text.slice(5));
    }
    const table = maskMaps[kind] || maskMaps.alias;
    if (!table.has(text)) {
      const idx = table.size + 1;
      const prefix = {alias: 'pool-', upstream: 'provider-', model: 'model-', agent: 'agent-'}[kind] || 'item-';
      const suffix = kind === 'upstream'
        ? String.fromCharCode(64 + ((idx - 1) % 26) + 1) + (idx > 26 ? idx : '')
        : String(idx);
      table.set(text, prefix + suffix);
    }
    return table.get(text);
  }

  function fmtInt(value) {
    const num = Number(value || 0);
    if (!Number.isFinite(num)) return '0';
    if (num >= 1_000_000) return (num / 1_000_000).toFixed(2) + 'M';
    if (num >= 10_000) return (num / 1_000).toFixed(1) + 'K';
    if (window.avalonI18n && typeof window.avalonI18n.formatNumber === 'function') {
      return window.avalonI18n.formatNumber(Math.round(num));
    }
    return Math.round(num).toLocaleString();
  }

  function fmtCost(value) {
    const num = Number(value || 0);
    if (!Number.isFinite(num) || num <= 0) return '$0.0000';
    if (num >= 1) return '$' + num.toFixed(2);
    return '$' + num.toFixed(4);
  }

  function fmtDuration(seconds) {
    const sec = Math.max(0, Math.ceil(Number(seconds || 0)));
    if (sec >= 60) {
      const mins = Math.floor(sec / 60);
      const rem = sec % 60;
      return rem ? `${mins}m ${rem}s` : `${mins}m`;
    }
    return `${sec}s`;
  }

  function fmtTimeShort(raw) {
    if (!raw) return '—';
    if (window.avalonI18n && typeof window.avalonI18n.formatTime === 'function') {
      return window.avalonI18n.formatTime(raw);
    }
    const parsed = typeof raw === 'number' ? new Date(raw > 1e12 ? raw : raw * 1000) : new Date(raw);
    if (Number.isNaN(parsed.getTime())) return String(raw);
    return parsed.toLocaleTimeString(undefined, {hour12: false, hour: '2-digit', minute: '2-digit', second: '2-digit'});
  }

  function fmtCtxWindow(tokens) {
    const ed = editor();
    if (ed && typeof ed.fmtContextWindow === 'function') return ed.fmtContextWindow(tokens);
    const n = Number(tokens || 0);
    if (!Number.isFinite(n) || n <= 0) return '';
    if (n >= 1_000_000) return (n / 1_000_000).toFixed(1).replace(/\.0$/, '') + 'M';
    if (n >= 1_000) return Math.round(n / 1_000) + 'K';
    return String(Math.round(n));
  }

  function normalizeStatus(raw) {
    const data = raw && typeof raw === 'object' ? raw : {};
    const routes = data.routes && typeof data.routes === 'object' ? data.routes : {};
    const routeKeys = Object.keys(routes);
    const running = typeof data.running === 'boolean' ? data.running : Boolean(data.service || routeKeys.length > 0);
    const configured = typeof data.configured === 'boolean' ? data.configured : running || routeKeys.length > 0;
    const host = String(data.host || '127.0.0.1').trim() || '127.0.0.1';
    const port = Number(data.port || 8771);
    const clientHost = (host === '0.0.0.0' || host === '::') ? '127.0.0.1' : host;
    const base = `http://${clientHost}:${port}`;
    const endpoints = data.endpoints && typeof data.endpoints === 'object'
      ? {
        openai: data.endpoints.openai || `${base}/v1`,
        anthropic: data.endpoints.anthropic || base,
        gemini: data.endpoints.gemini || `${base}/v1beta`,
      }
      : {openai: `${base}/v1`, anthropic: base, gemini: `${base}/v1beta`};
    const failovers = Number(data.failovers || 0);
    const plugins = Array.isArray(data.plugins) ? data.plugins : [];
    const masking = data.masking && typeof data.masking === 'object'
      ? {mode: data.masking.mode || 'off', hits: Number(data.masking.hits || 0)}
      : {mode: 'off', hits: 0};
    const usageSummary = data.usage_summary && typeof data.usage_summary === 'object' ? data.usage_summary : {};
    return {
      configured,
      running,
      managed_running: Boolean(data.managed_running),
      auth_error: Boolean(data.auth_error),
      host,
      port,
      allow_private_network: typeof data.allow_private_network === 'boolean' ? data.allow_private_network : null,
      protocol_compat_mode: typeof data.protocol_compat_mode === 'string' && data.protocol_compat_mode ? data.protocol_compat_mode : '',
      endpoints,
      service: data.service || 'avalon-model-gateway',
      routes,
      route_groups: data.route_groups || {},
      group_decisions: !privacyDemo && Array.isArray(data.group_decisions) ? data.group_decisions : null,
      failovers,
      plugins,
      masking,
      usage_summary: {
        total_requests: Number(usageSummary.total_requests ?? usageSummary.requests ?? 0),
        prompt_tokens: Number(usageSummary.prompt_tokens ?? usageSummary.input_tokens ?? 0),
        completion_tokens: Number(usageSummary.completion_tokens ?? usageSummary.output_tokens ?? 0),
        cached_tokens: Number(usageSummary.cached_tokens ?? 0),
        estimated_cost_usd: Number(usageSummary.estimated_cost_usd ?? usageSummary.cost_usd ?? 0),
        avg_ttft_ms: Number(usageSummary.avg_ttft_ms ?? usageSummary.ttft_ms ?? 0),
        avg_tps: Number(usageSummary.avg_tps ?? usageSummary.tps ?? 0),
      },
      recent: Array.isArray(data.recent) ? data.recent : [],
    };
  }

  function normalizeUsage(raw, statusFallback) {
    const data = raw && typeof raw === 'object' ? raw : {};
    const summarySource = data.summary || data.usage_summary || statusFallback?.usage_summary || {};
    const recent = Array.isArray(data.recent)
      ? data.recent
      : (Array.isArray(data.requests) ? data.requests : (statusFallback?.recent || []));
    const byAlias = data.by_alias || data.aliases || {};
    const byModel = data.by_model || {};
    const byAgent = data.by_agent || {};
    return {
      summary: {
        total_requests: Number(summarySource.total_requests ?? summarySource.requests ?? statusFallback?.usage_summary?.total_requests ?? 0),
        prompt_tokens: Number(summarySource.prompt_tokens ?? summarySource.input_tokens ?? statusFallback?.usage_summary?.prompt_tokens ?? 0),
        completion_tokens: Number(summarySource.completion_tokens ?? summarySource.output_tokens ?? statusFallback?.usage_summary?.completion_tokens ?? 0),
        cached_tokens: Number(summarySource.cached_tokens ?? statusFallback?.usage_summary?.cached_tokens ?? 0),
        estimated_cost_usd: Number(summarySource.estimated_cost_usd ?? summarySource.cost_usd ?? statusFallback?.usage_summary?.estimated_cost_usd ?? 0),
        avg_ttft_ms: Number(summarySource.avg_ttft_ms ?? summarySource.ttft_ms ?? statusFallback?.usage_summary?.avg_ttft_ms ?? 0),
        avg_tps: Number(summarySource.avg_tps ?? summarySource.tps ?? statusFallback?.usage_summary?.avg_tps ?? 0),
      },
      by_alias: byAlias,
      by_model: byModel,
      by_agent: byAgent,
      recent,
    };
  }

  function routeChoices(cfg, status) {
    const choices = new Map();
    if (!cfg) return choices;
    // The snippets endpoint echoes any requested alias. Only the current profile
    // and generated pools on its live gateway can supply alias choices.
    const live = status?.running && !cfg.pending_reload;
    const runtime = status?.routes || {};
    const standalone = live && cfg.initialized === false && !Object.keys(cfg.routes || {}).length;
    const routes = standalone ? runtime : cfg.routes || {};
    const groups = (standalone ? status.route_groups : cfg.route_groups) || {};
    for (const [alias, route] of Object.entries(routes)) {
      choices.set(alias, route?.paused || (live && runtime[alias]?.paused) ? '已暂停'
        : live && !Object.hasOwn(runtime, alias) ? '尚未生效' : '');
    }
    for (const [alias, spec] of Object.entries(groups)) {
      const actual = live && status.route_groups?.[alias];
      choices.set(alias, spec.paused || actual?.paused ? '已暂停'
        : live && !actual ? '尚未生效'
        : spec.members?.some(m => choices.get(m) === '' && (!live || actual.members?.includes(m))) ? '' : '无可用成员');
    }
    if (live && cfg.auto_pools !== false) {
      for (const [alias, route] of Object.entries(runtime)) {
        if (!choices.has(alias) && (route?.auto_synthesized || alias.startsWith('auto/'))) {
          choices.set(alias, route?.paused ? '已暂停' : '');
        }
      }
    }
    return choices;
  }

  function currentChoices() {
    return routeChoices(editor()?.getCachedConfig?.(), lastStatus);
  }

  function getRouteAliases() {
    return Array.from(currentChoices().keys());
  }

  function liveCooldownRemaining(upstream) {
    const base = Number(upstream?.cooldown_remaining_s ?? upstream?.cooldown_remaining ?? 0);
    if (base <= 0) return 0;
    const elapsed = statusFetchedAt ? (Date.now() - statusFetchedAt) / 1000 : 0;
    return Math.max(0, base - elapsed);
  }

  function countCooling(status) {
    if (!status?.routes) return 0;
    let total = 0;
    for (const pool of Object.values(status.routes)) {
      const upstreams = Array.isArray(pool?.upstreams) ? pool.upstreams : [];
      for (const up of upstreams) {
        if (liveCooldownRemaining(up) > 0 || up.healthy === false) total++;
      }
    }
    return total;
  }

  function handleAsyncError(err) {
    if (!err) return;
    if (err.status === 401) {
      if (typeof report === 'function') {
        report(err);
      } else if (typeof loggedOut === 'function') {
        loggedOut();
      }
      return;
    }
    if (typeof statusLine === 'function' && node('gw-state')) {
      statusLine('gw-state', err.message || '请求本地模型网关失败', true);
    }
  }

  async function copyText(text, feedbackTarget) {
    if (!text) return;
    try {
      if (typeof copyTextSafe === 'function') {
        await copyTextSafe(text);
      } else {
        await navigator.clipboard.writeText(text);
      }
      if (feedbackTarget) {
        const old = feedbackTarget.textContent;
        feedbackTarget.textContent = tr('common.copied', '已复制');
        setTimeout(() => { feedbackTarget.textContent = old; }, 1800);
      }
      if (typeof notice === 'function') notice(tr('gateway.copy_ok', '已复制到剪贴板'));
    } catch {
      const area = document.createElement('textarea');
      area.value = text;
      area.className = 'sr-copy-buffer';
      document.body.append(area);
      area.select();
      try { document.execCommand('copy'); } catch { /* ignore */ }
      area.value = '';
      area.remove();
      if (typeof notice === 'function') notice(tr('gateway.copy_fallback', '已尝试复制配置片段'));
    }
  }

  function navigateToView(targetView) {
    if (typeof setView === 'function') {
      setView(targetView);
      return;
    }
    const navBtn = node(targetView + '-nav');
    if (navBtn) navBtn.click();
  }

  // -------------------------------------------------------------------------
  // Lifecycle Actions: Init / Start / Stop / Reload / Unrest
  // -------------------------------------------------------------------------
  const externalGatewayHint = '网关由外部服务管理，请在启动它的服务或终端中手动停止或重启。';

  async function changePower(action, triggerBtn) {
    if (busyAction || privacyDemo) return;
    const session = gatewaySession;
    const status = lastStatus || normalizeStatus({});
    const saved = editor()?.getCachedConfig?.();
    const stopping = action === 'stop';
    busyAction = true;
    if (triggerBtn) triggerBtn.disabled = true;
    renderControlBar();
    try {
      const res = action === 'init'
        ? await api('/gateway/init', {auto_start: true, port: status.port || 8771})
        : stopping
          ? await api('/gateway/stop', {})
          : await api('/gateway/start', {
            host: saved?.host || status.host || '127.0.0.1',
            port: saved?.port || status.port || 8771,
          });
      if (session !== gatewaySession) return;
      if (node('gateway-view').hidden || privacyDemo) {
        if (res.master_key && typeof notice === 'function') notice('网关初始化完成，主密钥已保存在本机 secrets.env。');
        return;
      }

      // Initialization can commit the profile and issue its one-time key even if
      // the child process fails. Show it before any subsequent request can fail.
      startupFailure = res.start_error ? '配置已初始化，但网关启动失败。' + res.start_error : '';
      if (res.master_key) {
        editor()?.showOneTimeSecretDialog?.({
          title: '本地模型网关已初始化（主密钥仅展示一次）',
          label: 'RELAYDESK_MODEL_KEY 主密钥明文',
          secret: res.master_key,
          meta: [
            `监听端口 :${res.port || status.port || 8771}`,
            res.running ? '网关已就绪' : '网关未启动',
          ],
          hint: (startupFailure ? startupFailure + ' ' : '') +
            '主密钥已写入本机 secrets.env。请复制保存，或前往「密钥与权限」为外部 Agent 签发独立受限密钥。',
        });
      }

      invalidateSnippets();
      const current = await window.avalonGateway.refresh(typeof generation !== 'undefined' ? generation : 0);
      if (session !== gatewaySession) return;
      let message;
      let warning = true;
      if (!current) {
        message = startupFailure || '未能确认网关状态，请刷新后核对。';
      } else if (stopping) {
        if (res.running || current.running) {
          message = !res.stopped || !current.managed_running ? externalGatewayHint : '网关仍在运行，请刷新后重试。';
        } else {
          message = res.stopped ? '本地模型网关已停止。' : '当前未检测到运行中的网关。';
          warning = false;
        }
      } else if (!current.running) {
        message = startupFailure || '尚未确认网关启动，请刷新后核对运行状态。';
      } else if (!current.managed_running) {
        message = externalGatewayHint;
      } else {
        message = `本地模型网关已启动（:${current.port}）。`;
        warning = false;
      }
      if (typeof statusLine === 'function' && !node('gw-state')?.textContent) {
        statusLine('gw-state', message, warning);
      }
      if (typeof notice === 'function') notice(message);
    } catch (err) {
      if (session !== gatewaySession) return;
      if (err?.status === 401) {
        handleAsyncError(err);
      } else if (typeof statusLine === 'function') {
        statusLine('gw-state', err.message || (stopping ? '停止本地模型网关失败' : '启动本地模型网关失败'), true);
      }
    } finally {
      if (session === gatewaySession) {
        busyAction = false;
        renderStatusBar();
        renderControlBar();
        renderOfflineCard();
      }
    }
  }

  async function doUnrest(payload, triggerBtn) {
    if (busyAction) return;
    busyAction = true;
    if (triggerBtn) triggerBtn.disabled = true;
    renderStatusBar();
    renderControlBar();
    try {
      await api('/gateway/unrest', payload);
      if (typeof statusLine === 'function') {
        statusLine('gw-state', payload.all ? '已解除所有上游节点的冷却状态。' : `已解除 ${maskValue('alias', payload.alias)} 节点冷却。`);
      }
      if (typeof notice === 'function') notice('已解除上游冷却');
      await window.avalonGateway.refresh(typeof generation !== 'undefined' ? generation : 0);
    } catch (err) {
      if (err && err.status === 401) {
        handleAsyncError(err);
      } else if (typeof statusLine === 'function') {
        statusLine('gw-state', err.message || '解除冷却失败', true);
      }
    } finally {
      busyAction = false;
      renderStatusBar();
      renderControlBar();
    }
  }

  async function doReload() {
    if (busyAction) return;
    busyAction = true;
    renderStatusBar();
    renderControlBar();
    try {
      await api('/gateway/reload', {});
      if (typeof statusLine === 'function') statusLine('gw-state', '本地模型网关配置热重载完成。');
      if (typeof notice === 'function') notice('本地模型网关已热重载');
      await window.avalonGateway.refresh(typeof generation !== 'undefined' ? generation : 0);
    } catch (err) {
      if (err && err.status === 401) {
        handleAsyncError(err);
      } else if (typeof statusLine === 'function') {
        statusLine('gw-state', err.message || '热重载失败', true);
      }
    } finally {
      busyAction = false;
      renderStatusBar();
      renderControlBar();
    }
  }

  // -------------------------------------------------------------------------
  // Status Bar & #gw-control-bar
  // -------------------------------------------------------------------------
  function renderStatusBar() {
    const status = lastStatus || normalizeStatus({});
    const cooling = countCooling(status);
    const state = node('gw-state');
    if (state) state.hidden = privacyDemo || !state.textContent;
    window.AvalonFingerprint?.indicator(privacyDemo || !status.running ? [] : lastUsage?.recent);
    const pillEl = node('gw-status-pill');
    if (pillEl) {
      if (status.running && cooling > 0) {
        pillEl.textContent = tr('gateway.status_cooling', '运行中 · {count} 节点冷却 · :{port}', {count: cooling, port: status.port});
        pillEl.className = 'pill gw-live-pill is-warning';
      } else if (status.running) {
        pillEl.textContent = `运行中 · ${status.host}:${status.port}`;
        pillEl.className = 'pill gw-live-pill is-live';
      } else if (status.configured) {
        pillEl.textContent = tr('gateway.status_configured', '已配置待启动 · :{port}', {port: status.port});
        pillEl.className = 'pill gw-live-pill is-offline';
      } else {
        pillEl.textContent = `未初始化 · 默认 :${status.port}`;
        pillEl.className = 'pill gw-live-pill is-offline';
      }
      if (privacyDemo) pillEl.textContent = pillEl.textContent.split(' · ')[0];
    }

    const reloadBtn = node('gw-reload');
    if (reloadBtn) reloadBtn.disabled = privacyDemo || busyAction || !status.running;

    const unrestAllBtn = node('gw-unrest-all');
    if (unrestAllBtn) {
      unrestAllBtn.hidden = cooling === 0;
      unrestAllBtn.disabled = privacyDemo || busyAction || cooling === 0;
      unrestAllBtn.textContent = cooling > 0 ? `全部解除冷却 (${cooling})` : '全部解除冷却';
    }

    const privacyBtn = node('gw-privacy-toggle');
    if (privacyBtn) {
      privacyBtn.setAttribute('aria-pressed', String(privacyDemo));
      privacyBtn.textContent = privacyDemo
        ? tr('gateway.privacy_toggle_on', '隐私演示：已开启')
        : tr('gateway.privacy_toggle', '隐私演示模式');
    }
  }

  function renderControlBar() {
    const bar = node('gw-control-bar');
    if (!bar) return;
    const status = lastStatus || normalizeStatus({});
    const left = make('div', '', 'gw-control-left');
    let toggleBtn;
    const external = status.running && !status.managed_running;
    if (external) {
      toggleBtn = btn('外部网关 · 手动管理', null, 'quiet gw-ctrl-power');
      toggleBtn.title = externalGatewayHint;
    } else if (status.running) {
      toggleBtn = btn(busyAction ? '处理中…' : '停止模型网关', () => changePower('stop', toggleBtn), 'danger-outline gw-ctrl-power');
    } else if (status.configured) {
      toggleBtn = btn(busyAction ? '启动中…' : '启动模型网关', () => changePower('start', toggleBtn), 'primary gw-ctrl-power');
    } else {
      toggleBtn = btn(busyAction ? '初始化中…' : '一键初始化并启动', () => changePower('init', toggleBtn), 'primary gw-ctrl-power');
    }
    toggleBtn.disabled = privacyDemo || busyAction || external;

    const cachedCfg = editor()?.getCachedConfig?.();
    const displayHost = String((status.running ? status.host : (cachedCfg?.host || status.host)) || '127.0.0.1').trim() || '127.0.0.1';
    const livePrivate = status.running && typeof status.allow_private_network === 'boolean'
      ? status.allow_private_network
      : null;
    const cfgPrivate = typeof cachedCfg?.allow_private_network === 'boolean'
      ? cachedCfg.allow_private_network
      : null;
    const isLoopback = displayHost === '127.0.0.1' || displayHost === 'localhost' || displayHost === '::1';
    const allowPrivate = Boolean(livePrivate ?? cfgPrivate ?? !isLoopback);

    const boundaryText = allowPrivate ? '允许私网连接' : '仅本机';
    const boundaryPill = make('span', boundaryText, 'pill ' + (allowPrivate ? 'status-decision' : 'gw-stat-chip'));
    left.append(toggleBtn, boundaryPill);

    const right = make('div', '', 'gw-control-right');
    const settingsBtn = btn('网关设置', () => editor()?.openSettingsDialog?.(), 'quiet');
    const testBtn = btn('连通测试', () => editor()?.openTestDialog?.(status), 'quiet');
    settingsBtn.disabled = testBtn.disabled = privacyDemo;
    const add = btn('＋ 自定义供应商', () => {
      setActiveTab('providers');
      window.AvalonGatewayCatalog?.addProvider();
    }, 'primary');
    add.id = 'gw-custom-provider';
    add.disabled = busyAction || !cachedCfg || privacyDemo || Boolean(cachedCfg.route_readonly_reason);
    right.append(settingsBtn, testBtn, add);

    bar.replaceChildren(left, right);
  }

  // -------------------------------------------------------------------------
  // The same tab list drives keyboard selection and panel visibility.
  function syncTabVisibility(tab) {
    const tabBar = node('gw-tabs');
    const tabs = Array.from(tabBar?.querySelectorAll('button[data-tab]') || []);
    activeTab = tabs.some(b => b.dataset.tab === tab) ? tab : 'overview';
    if (tabBar) {
      for (const b of tabBar.querySelectorAll('button[data-tab]')) {
        const sel = b.dataset.tab === activeTab;
        b.setAttribute('aria-selected', String(sel));
        b.removeAttribute('aria-pressed');
        b.tabIndex = sel ? 0 : -1;
      }
    }
    for (const b of tabs) {
      const panel = node(b.getAttribute('aria-controls'));
      if (panel) panel.hidden = b.dataset.tab !== activeTab;
    }
    if (activeTab !== 'privacy') editor()?.stopPrivacyPolling?.();
    syncModelNavigation();
  }

  function syncModelNavigation() {
    const shown = !node('gateway-view').hidden;
    const shortcuts = document.querySelectorAll('button[data-gateway-tab]');
    let child = false;
    for (const button of shortcuts) {
      const selected = shown && button.dataset.gatewayTab === activeTab;
      child ||= selected;
      button.setAttribute('aria-pressed', String(selected));
    }
    node('gateway-nav')?.setAttribute('aria-pressed', String(shown && !child));
    const extensionsLink = node('gw-open-extensions');
    if (extensionsLink) extensionsLink.hidden = !window.AvalonExtensions?.allowed();
    window.AvalonConnectionPorts?.render({
      api, privacy: privacyDemo, active: () => !node('gateway-view').hidden && activeTab === 'connect',
    });
  }

  function setActiveTab(tab) {
    if (tab === 'plugins') { window.AvalonExtensions?.open('discover'); return; }
    if (activeTab !== tab) {
      window.AvalonGatewayCatalog?.leave();
      if (activeTab === 'groups') window.AvalonRouteGroups?.leave();
      if (activeTab === 'fingerprint') window.AvalonFingerprint?.leave();
    }
    syncTabVisibility(tab);
    renderCatalog();
    if (!node('gateway-view')?.hidden && window.location?.href && window.history?.replaceState) {
      const url = new URL(window.location.href);
      url.searchParams.set('gatewayTab', activeTab);
      history.replaceState(null, '', url);
    }

    // Lazily hydrate active tab data when user switches tabs.
    if (activeTab === 'activity' && !privacyDemo && !node('gateway-view')?.hidden) {
      // A request can complete on another tab. Fetch the current decisions
      // and the corresponding ledger together when opening the log.
      window.avalonGateway.refresh(typeof generation !== 'undefined' ? generation : 0).catch(handleAsyncError);
    } else if (activeTab === 'keys') {
      const keysHost = managementHost('keys');
      if (keysHost && editor()?.renderKeysPanel) {
        Promise.resolve(editor().renderKeysPanel(keysHost, {routeAliases: getRouteAliases()})).catch(handleAsyncError);
      }
    } else if (activeTab === 'privacy') {
      const privHost = managementHost('privacy');
      if (privHost && editor()?.renderPrivacySection) {
        Promise.resolve(editor().renderPrivacySection(privHost, lastStatus || normalizeStatus({}))).catch(handleAsyncError);
      }
    } else if (activeTab === 'connect') {
      fetchSnippetsIfNeeded().catch(handleAsyncError);
    }
  }

  // -------------------------------------------------------------------------
  // Upgraded Offline Card (One-Click Init/Start + Cross-Platform CLI Details)
  // -------------------------------------------------------------------------
  function renderOfflineCard() {
    const host = node('gw-offline-card');
    if (!host) return;
    const status = lastStatus || normalizeStatus({});
    if (status.running || privacyDemo) {
      host.hidden = true;
      return;
    }
    host.hidden = false;

    const card = make('div', '', 'gw-offline-box is-compact');
    const top = make('div', '', 'gw-offline-compact-row');
    const copy = make('div', '', 'gw-offline-copy');
    const title = status.configured
      ? `本地模型网关已配置待启动（${status.host}:${status.port}）`
      : `一键启用 Avalon 本地模型网关（默认 :${status.port}）`;
    copy.append(
      make('strong', title),
      make(
        'span',
        '支持多上游容灾、OpenAI / Anthropic / Gemini 跨协议互转、多 Agent 独立密钥权限与端侧隐私脱敏。',
        'muted',
      ),
    );

    const actions = make('div', '', 'gw-offline-actions');
    const primaryBtn = status.configured
      ? btn('一键启动本地模型网关', () => changePower('start', primaryBtn), 'primary')
      : btn('一键初始化并启动本地模型网关', () => changePower('init', primaryBtn), 'primary');
    primaryBtn.disabled = busyAction;

    const addRouteBtn = btn('配置路由与上游', () => editor()?.openRouteEditor?.(null), 'quiet');
    const jumpConnect = btn('查看接入配置', () => setActiveTab('connect'), 'quiet');
    actions.append(primaryBtn, addRouteBtn, jumpConnect);
    top.append(copy, actions);
    card.append(top);

    // Collapsible CLI advanced instructions (PowerShell + POSIX)
    const fold = make('details', '', 'rt-fold gw-cli-fold');
    fold.append(make('summary', '命令行高级启动说明（Windows PowerShell / POSIX Shell）'));
    const guide = make('div', '', 'gw-setup-steps');
    const p = status.port || 8771;
    const steps = [
      {
        step: 'Windows PowerShell（生成随机主密钥并启动）',
        cmd: `$env:RELAYDESK_MODEL_KEY = (python -c "import secrets; print(secrets.token_hex(24))")\npython -m desk.model_gateway --config .relay\\model-profiles\\gateway.json --port ${p}`,
      },
      {
        step: 'macOS / Linux POSIX Shell',
        cmd: `RELAYDESK_MODEL_KEY="$(python3 -c 'import secrets; print(secrets.token_hex(24))')" \\\npython3 -m desk.model_gateway --config .relay/model-profiles/gateway.json --port ${p}`,
      },
    ];
    for (const item of steps) {
      const row = make('div', '', 'gw-step-row');
      const head = make('div', '', 'gw-step-head');
      head.append(make('strong', item.step));
      const cp = btn('复制', () => copyText(item.cmd, cp), 'quiet');
      head.append(cp);
      const pre = make('pre', '', 'gw-code-line');
      pre.append(make('code', item.cmd));
      row.append(head, pre);
      guide.append(row);
    }
    guide.append(make('p', '提示：推荐直接使用上方「一键初始化并启动本地模型网关」按钮，由控制面安全生成 0600 托管凭据并自动守护运行。', 'muted'));
    fold.append(guide);
    card.append(fold);

    host.replaceChildren(card);
  }

  // -------------------------------------------------------------------------
  // Overview Tab: Endpoints Bar, KPIs, Route Pools + Context Window & Editor
  // -------------------------------------------------------------------------
  function ensureEndpointsHost() {
    let host = node('gw-endpoints-host');
    if (host) return host;
    const overview = node('gw-panel-overview');
    if (!overview) return null;
    host = make('section', '', 'desk-work');
    host.id = 'gw-endpoints-host';
    host.setAttribute('aria-label', '协议端点速览');
    overview.prepend(host);
    return host;
  }

  function renderEndpoints() {
    const host = ensureEndpointsHost();
    if (!host || !editor()?.renderEndpointsBar) return;
    host.hidden = privacyDemo;
    if (privacyDemo) {
      host.replaceChildren();
      return;
    }
    editor().renderEndpointsBar(host, lastStatus || normalizeStatus({}), editor().getCachedConfig?.());
  }

  function renderKpis() {
    const host = node('gw-kpis');
    if (!host) return;
    const status = lastStatus || normalizeStatus({});
    const summary = lastUsage?.summary || status.usage_summary;
    const totalTokens = (summary.prompt_tokens || 0) + (summary.completion_tokens || 0);
    const cacheRate = summary.prompt_tokens > 0
      ? tr('gateway.kpi_cache_rate', '{pct}% 提示缓存命中', {pct: Math.round((summary.cached_tokens / summary.prompt_tokens) * 100)})
      : tr('gateway.kpi_cache_none', '暂无缓存命中记录');

    const items = [
      {
        label: tr('gateway.kpi_requests', '总请求数'),
        value: fmtInt(summary.total_requests),
        sub: tr('gateway.kpi_failovers_sub', '自动故障转移 {count} 次', {count: fmtInt(status.failovers)}),
        tone: 'navy',
      },
      {
        label: tr('gateway.kpi_tokens', '输入 / 输出 Tokens'),
        value: `${fmtInt(summary.prompt_tokens)} / ${fmtInt(summary.completion_tokens)}`,
        sub: tr('gateway.kpi_tokens_sub', '合计 {count} tokens', {count: fmtInt(totalTokens)}),
        tone: 'blue',
      },
      {
        label: tr('gateway.kpi_cached', '缓存命中 Tokens'),
        value: fmtInt(summary.cached_tokens),
        sub: cacheRate,
        tone: 'violet',
      },
      {
        label: tr('gateway.kpi_cost', '预估费用'),
        value: fmtCost(summary.estimated_cost_usd),
        sub: tr('gateway.kpi_cost_sub', '基于本地 SQLite 账本估算'),
        tone: 'gold',
      },
      {
        label: tr('gateway.kpi_ttft', '平均首字延迟 (TTFT)'),
        value: summary.avg_ttft_ms > 0 ? `${Math.round(summary.avg_ttft_ms)} ms` : '—',
        sub: 'Time to First Token',
        tone: 'teal',
      },
      {
        label: tr('gateway.kpi_tps', '平均生成速度 (TPS)'),
        value: summary.avg_tps > 0 ? `${summary.avg_tps.toFixed(1)} tok/s` : '—',
        sub: 'Tokens Per Second',
        tone: 'emerald',
      },
    ];

    host.replaceChildren(...items.map(metric => {
      const card = make('article', '', 'gw-kpi-card tone-' + metric.tone);
      card.append(
        make('span', metric.label, 'gw-kpi-label'),
        make('strong', metric.value, 'gw-kpi-value'),
        make('small', metric.sub, 'gw-kpi-sub'),
      );
      return card;
    }));
  }

  function ensurePoolToolbarButton() {
    const countNode = node('gw-pool-count');
    if (!countNode || !countNode.parentElement) return;
    if (node('gw-pool-add-btn')) return;
    const head = countNode.parentElement;
    const tools = make('div', '', 'gw-pool-head-tools');
    const addBtn = btn('＋ 新增路由别名', () => editor()?.openRouteEditor?.(null), 'primary');
    addBtn.id = 'gw-pool-add-btn';
    head.append(tools);
    tools.append(countNode, addBtn);
  }

  function renderPools() {
    const host = node('gw-pools');
    if (!host) return;
    ensurePoolToolbarButton();
    const addBtn = node('gw-pool-add-btn');
    if (addBtn) addBtn.disabled = privacyDemo;

    const status = lastStatus || normalizeStatus({});
    const config = editor()?.getCachedConfig?.();
    const cfgRoutes = config?.routes || {};
    const mergedRoutes = Object.create(null);
    if (pendingDeleteRoute && pendingDeleteRoute.revision !== config?.revision) pendingDeleteRoute = '';
    for (const [alias, spec] of Object.entries(cfgRoutes)) {
      mergedRoutes[alias] = {...spec, _fromConfigOnly: !status.routes[alias]};
    }
    for (const [alias, live] of Object.entries(status.routes || {})) {
      mergedRoutes[alias] = {
        ...(mergedRoutes[alias] || {}),
        ...live,
        _fromConfigOnly: false,
      };
    }

    const entries = Object.entries(mergedRoutes);
    const countNode = node('gw-pool-count');
    if (countNode) countNode.textContent = `${entries.length} 个路由池 · ${status.failovers} 次故障转移`;

    if (!entries.length) {
      const empty = make('div', '', 'gw-empty-box');
      if (privacyDemo) {
        empty.append(make('p', '暂无路由池，退出隐私演示后可添加。', 'muted'));
        host.replaceChildren(empty);
        return;
      }
      empty.append(
        make(
          'p',
          status.running
            ? '模型网关已运行，尚未配置任何路由池。点击右上角「＋ 新增路由别名」添加您的第一个上游模型。'
            : '启动或初始化本地模型网关后，所有上游路由池、上下文窗口与实时健康状态将在此展示。',
          'muted',
        ),
        btn('＋ 新增模型路由别名', () => editor()?.openRouteEditor?.(null), 'primary'),
      );
      host.replaceChildren(empty);
      return;
    }

    host.replaceChildren(...entries.map(([alias, route]) => {
      const isAuto = Boolean(route?.auto_synthesized || alias.startsWith('auto/'));
      const paused = Boolean(route?.paused);
      const card = make('article', '', 'gw-pool-card' + (paused ? ' is-paused' : ''));
      const head = make('div', '', 'gw-pool-head');
      const titleGroup = make('div', '', 'gw-pool-title-group');
      titleGroup.append(make('h3', maskValue('alias', alias), 'gw-pool-alias'));
      if (isAuto) {
        titleGroup.append(make('span', '自动聚合池', 'pill gw-pill-auto'));
      }
      if (paused) {
        titleGroup.append(make('span', '已暂停', 'pill status-decision'));
      }
      if (route._fromConfigOnly) {
        titleGroup.append(make('span', '待启动生效', 'pill gw-pill-off'));
      }

      const badges = make('div', '', 'gw-pool-badges');
      const strategy = route?.strategy || 'order';
      const stays = route?.stays || 'auto';
      badges.append(
        make('span', '策略 · ' + (STRATEGY_LABELS[strategy] || strategy), 'pill gw-pill-strategy'),
        make('span', '粘性 · ' + (STAYS_LABELS[stays] || stays), 'pill gw-pill-stays'),
      );
      head.append(titleGroup, badges);

      const policyLine = make('div', '', 'gw-pool-policy');
      const cooldown = Number(route?.cooldown_seconds ?? 60);
      const retries = Array.isArray(route?.retry_statuses) ? route.retry_statuses : [429, 500, 502, 503, 504];
      const policyInfo = make('div', '', 'gw-pool-policy-info');
      policyInfo.append(
        make('span', `冷却窗口 ${cooldown}s`, 'gw-policy-item'),
        make('span', `故障转移状态码 ${retries.join(' / ')}`, 'gw-policy-item'),
      );

      const routeActions = make('div', '', 'gw-pool-actions');
      if (!privacyDemo) routeActions.append(btn('连通测试', () => editor()?.openTestDialog?.(status, alias), 'quiet'));

      if (!privacyDemo) {
        routeActions.append(btn('模型指纹', () => window.avalonGateway.openTab('fingerprint', alias), 'quiet'));
        if (route.quality_guard === 'strict') policyInfo.append(make('span', '严格保护', 'pill status-succeeded'));
      }
      const editable = !privacyDemo && !isAuto && Object.hasOwn(cfgRoutes, alias) && !config.route_readonly_reason;
      if (editable) {
        const editBtn = btn('编辑路由', () => editor()?.openRouteEditor?.(alias), 'quiet');
        const pauseBtn = btn(paused ? '恢复路由' : '暂停', async () => {
          pauseBtn.disabled = true;
          try {
            await editor()?.toggleRoutePause?.(alias, !paused, config.revision);
          } finally {
            pauseBtn.disabled = false;
          }
        }, 'quiet');
        routeActions.append(editBtn, pauseBtn);

        if (pendingDeleteRoute?.alias === alias) {
          const confirmBtn = btn('确认删除', async () => {
            confirmBtn.disabled = true;
            try {
              await editor()?.deleteRoute?.(alias, config.revision);
              pendingDeleteRoute = '';
            } finally {
              confirmBtn.disabled = false;
            }
          }, 'danger');
          const cancelBtn = btn('取消', () => {
            pendingDeleteRoute = '';
            renderPools();
          }, 'quiet');
          routeActions.append(confirmBtn, cancelBtn);
        } else {
          routeActions.append(btn('删除', () => {
            pendingDeleteRoute = {alias, revision: config.revision};
            renderPools();
          }, 'danger-outline'));
        }
      }
      policyLine.append(policyInfo, routeActions);

      const list = make('div', '', 'gw-upstream-list');
      const upstreams = Array.isArray(route?.upstreams) ? route.upstreams : [];
      if (!upstreams.length) {
        list.append(make('p', '该路由尚未绑定上游节点。', 'muted'));
      } else {
        for (let idx = 0; idx < upstreams.length; idx++) {
          const up = upstreams[idx] || {};
          const rem = liveCooldownRemaining(up);
          const cooling = rem > 0 || up.healthy === false;
          const row = make('div', '', 'gw-upstream-row' + (cooling ? ' is-cooling' : ' is-healthy'));

          const left = make('div', '', 'gw-upstream-info');
          const dot = make('span', '', 'gw-health-dot ' + (cooling ? 'is-amber' : 'is-green'));
          dot.setAttribute('aria-hidden', 'true');
          const labels = make('div', '', 'gw-upstream-labels');
          const nameRow = make('div', '', 'gw-upstream-name-row');
          nameRow.append(make('strong', maskValue('upstream', up.name || `upstream-${idx}`)));
          if (up.weight && Number(up.weight) !== 1) {
            nameRow.append(make('span', `权重 ${up.weight}`, 'pill gw-pill-weight'));
          }
          const ctxText = fmtCtxWindow(up.context_window);
          if (ctxText) {
            const ctxPill = editable
              ? btn(`上下文 ${ctxText}`, () => editor()?.openRouteEditor?.(alias), 'pill gw-stat-chip gw-ctx-pill')
              : make('span', `上下文 ${ctxText}`, 'pill gw-stat-chip');
            ctxPill.title = editable ? '点击编辑路由上下文窗口' : `声明上下文窗口 ${Number(up.context_window).toLocaleString('zh-CN')} tokens`;
            nameRow.append(ctxPill);
          } else if (editable) {
            const setCtx = btn('设置上下文窗口', () => editor()?.openRouteEditor?.(alias), 'pill gw-pill-off gw-ctx-pill');
            nameRow.append(setCtx);
          }
          labels.append(
            nameRow,
            make('small', `模型 ${maskValue('model', up.model || up.model_env || '—')}`, 'muted'),
          );
          left.append(dot, labels);

          const protos = make('div', '', 'gw-proto-badges');
          const protoList = Array.isArray(up.protocols) ? up.protocols : [];
          for (const proto of protoList) {
            const pKey = String(proto).toLowerCase();
            protos.append(make('span', PROTOCOL_LABELS[pKey] || proto, 'pill gw-proto proto-' + pKey));
          }

          const right = make('div', '', 'gw-upstream-state');
          if (cooling) {
            const cd = make('span', rem > 0 ? `冷却 ${fmtDuration(rem)}` : '冷却 / 待恢复', 'gw-cooldown-timer');
            cd.dataset.alias = maskValue('alias', alias);
            cd.dataset.baseRemaining = String(Number(up.cooldown_remaining_s ?? up.cooldown_remaining ?? 0));
            const unrestBtn = btn('解除冷却', () => {
              doUnrest({alias, upstream_index: up.index ?? idx}, unrestBtn);
            }, 'gw-unrest-btn');
            unrestBtn.disabled = busyAction || privacyDemo;
            right.append(cd, unrestBtn);
          } else {
            right.append(make('span', paused ? '已暂停' : '健康就绪', paused ? 'muted' : 'gw-healthy-tag'));
          }

          row.append(left, protos, right);
          list.append(row);
        }
      }

      card.append(head, policyLine, list);
      return card;
    }));
  }

  // -------------------------------------------------------------------------
  // The log is read-only. Rule installation belongs to the workspace extension center.
  // -------------------------------------------------------------------------
  function managementHost(tab) {
    const panel = node('gw-panel-' + tab);
    if (!panel) return null;
    const keys = tab === 'keys';
    const id = keys ? 'gw-keys-host' : 'gw-privacy-host';
    let host = node(id);
    let hint = node(id + '-notice');
    if (!host) {
      host = keys ? make('div') : make('section', '', 'desk-work');
      host.id = id;
      if (!keys) host.setAttribute('aria-label', '端侧隐私脱敏配置与端侧小模型');
      hint = make('p', '', 'muted');
      hint.id = id + '-notice';
      panel.prepend(hint, host);
    }
    // Hide the target itself so a late keys/model read cannot reveal its contents.
    const missingConfig = keys && !editor()?.getCachedConfig?.();
    host.hidden = privacyDemo || missingConfig;
    hint.hidden = !host.hidden;
    hint.textContent = privacyDemo ? '隐私演示中，退出后可管理' + (keys ? '密钥与权限。' : '脱敏配置。')
      : missingConfig ? '未读取到当前路由权限，请刷新后再管理密钥。' : '';
    return host.hidden ? null : host;
  }

  function renderPlugins() {
    const host = node('gw-plugins');
    if (!host) return;
    const status = lastStatus || normalizeStatus({});
    const activeMap = new Map();
    const extraPlugins = [];
    const builtinNames = new Set(BUILTIN_PLUGINS.map(p => p.name));

    for (const item of status.plugins || []) {
      const pObj = typeof item === 'string' ? {name: item} : (item && typeof item === 'object' ? item : null);
      if (!pObj) continue;
      const key = pObj.name || pObj.type;
      if (!key) continue;
      activeMap.set(key, pObj);
      if (!builtinNames.has(key)) {
        extraPlugins.push({name: key, title: key, desc: '本地白名单扩展网关插件。', live: pObj});
      }
    }

    const cards = [];
    for (const def of BUILTIN_PLUGINS) {
      const live = activeMap.get(def.name);
      if (live) cards.push(buildPluginCard(def, live, status));
    }
    for (const ext of extraPlugins) {
      cards.push(buildPluginCard(ext, ext.live, status));
    }
    host.replaceChildren(...cards);
    node('gw-runtime').hidden = !status.running || cards.length === 0 || privacyDemo;
  }

  function buildPluginCard(def, live, status) {
    const enabled = def.name === 'privacy_guard'
      ? Boolean((live?.mode || status.masking?.mode || 'off') !== 'off')
      : Boolean(live);
    const card = make('article', '', 'gw-plugin-card ' + (enabled ? 'is-enabled' : 'is-inactive'));
    const head = make('div', '', 'gw-plugin-head');
    const titleBox = make('div');
    titleBox.append(make('strong', def.title), make('code', def.name, 'gw-plugin-id'));
    const runtime = status.running ? (enabled ? '运行中' : '未运行') : '网关离线';
    head.append(titleBox, make('span', runtime, 'pill ' + (enabled ? 'status-active' : 'gw-pill-off')));

    card.append(head, make('p', def.desc, 'gw-plugin-desc'));

    const stats = make('div', '', 'gw-plugin-stats');
    if (def.name === 'privacy_guard') {
      const mode = live?.mode || status.masking?.mode || 'off';
      const hits = Number(live?.hits ?? status.masking?.hits ?? 0);
      const modeLabel = {mask: 'mask 可逆脱敏', redact: 'redact 涂黑', block: 'block 阻断', off: '未启用'}[mode] || mode;
      stats.append(
        make('span', '模式 · ' + modeLabel, 'pill gw-stat-chip'),
        make('span', `脱敏/拦截命中 ${fmtInt(hits)} 次`, 'pill ' + (hits > 0 ? 'status-decision' : 'gw-stat-chip')),
      );
      if (live?.l2_model_id) {
        stats.append(make('span', `L2 · ${maskValue('model', live.l2_model_id)}`, 'pill gw-pill-auto'));
      }
    } else if (enabled && live) {
      if (def.name === 'model_rewrite') {
        stats.append(make('span', `生效规则 ${fmtInt(live.rules)} 条`, 'pill gw-stat-chip'));
      } else if (def.name === 'rate_limit') {
        stats.append(make('span', `默认 ${fmtInt(live.default_rpm ?? live.rpm)} RPM`, 'pill gw-stat-chip'));
        const overrides = live.per_alias ? Object.keys(live.per_alias).length : 0;
        if (overrides > 0) stats.append(make('span', `${overrides} 个别名定制配额`, 'pill gw-stat-chip'));
      } else if (def.name === 'agent_budget') {
        if (live.default_rpm) {
          stats.append(make('span', `默认 ${fmtInt(live.default_rpm)} RPM`, 'pill gw-stat-chip'));
        }
        if (live.default_daily_tokens) {
          stats.append(make('span', `日预算 ${fmtInt(live.default_daily_tokens)} tok`, 'pill gw-stat-chip'));
        }
        const trackedAgents = live.daily_tokens_used && typeof live.daily_tokens_used === 'object'
          ? Object.keys(live.daily_tokens_used).length
          : 0;
        stats.append(make('span', `活跃 Agent ${trackedAgents} 位`, 'pill gw-stat-chip'));
        const revokedCount = Array.isArray(live.revoked_agents) ? live.revoked_agents.length : 0;
        if (revokedCount > 0) {
          stats.append(make('span', `已吊销 ${revokedCount} 位`, 'pill status-failed'));
        }
      } else if (def.name === 'usage_metrics') {
        const aliases = live.aliases && typeof live.aliases === 'object' ? Object.keys(live.aliases) : [];
        let reqs = 0;
        for (const row of Object.values(live.aliases || {})) reqs += Number(row?.requests || 0);
        stats.append(
          make('span', `追踪别名 ${aliases.length} 个`, 'pill gw-stat-chip'),
          make('span', `窗口请求 ${fmtInt(reqs)} 次`, 'pill gw-stat-chip'),
        );
      } else if (def.name === 'header_inject') {
        const headerCount = Array.isArray(live.headers)
          ? live.headers.length
          : (live.headers && typeof live.headers === 'object' ? Object.keys(live.headers).length : Number(live.count || 0));
        stats.append(make('span', `注入头 ${fmtInt(headerCount)} 项`, 'pill gw-stat-chip'));
      } else if (def.name === 'audit_log') {
        stats.append(make('span', live.records !== undefined ? `已记 ${fmtInt(live.records)} 条` : '零正文审计运行中', 'pill gw-stat-chip'));
      } else {
        stats.append(make('span', '扩展钩子已挂载', 'pill gw-stat-chip'));
      }
    }
    if (stats.childElementCount) card.append(stats);
    return card;
  }

  function ensureLogFilterControls() {
    const breakdownHost = node('gw-breakdown');
    if (!breakdownHost || !breakdownHost.parentElement) return null;
    const section = breakdownHost.parentElement;

    let rankingHost = node('gw-agent-ranking');
    if (!rankingHost) {
      rankingHost = make('div', '', 'gw-agent-ranking');
      rankingHost.id = 'gw-agent-ranking';
      rankingHost.hidden = true;
      section.insertBefore(rankingHost, breakdownHost);
    }

    let filtersHost = node('gw-log-filters');
    if (!filtersHost) {
      filtersHost = make('div', '', 'gw-log-filters');
      filtersHost.id = 'gw-log-filters';

      const agentSel = make('select');
      agentSel.id = 'gw-filter-agent';
      agentSel.setAttribute('aria-label', '按 Agent 筛选调用日志');
      agentSel.append(new Option('全部 Agent', ''));
      agentSel.addEventListener('change', () => {
        logFilterAgent = agentSel.value;
        fetchFilteredUsage().catch(handleAsyncError);
      });

      const aliasSel = make('select');
      aliasSel.id = 'gw-filter-alias';
      aliasSel.setAttribute('aria-label', '按路由别名筛选调用日志');
      aliasSel.append(new Option('全部路由别名', ''));
      aliasSel.addEventListener('change', () => {
        logFilterAlias = aliasSel.value;
        fetchFilteredUsage().catch(handleAsyncError);
      });

      const modelSel = make('select');
      modelSel.id = 'gw-filter-model';
      modelSel.setAttribute('aria-label', '按上游模型筛选调用日志');
      modelSel.append(new Option('全部模型', ''));
      modelSel.addEventListener('change', () => {
        logFilterModel = modelSel.value;
        fetchFilteredUsage().catch(handleAsyncError);
      });

      const resetBtn = btn('重置筛选', () => {
        logFilterAgent = '';
        logFilterAlias = '';
        logFilterModel = '';
        recentFilter = 'all';
        agentSel.value = '';
        aliasSel.value = '';
        modelSel.value = '';
        const filterBar = node('gw-recent-filters');
        if (filterBar) {
          for (const sibling of filterBar.querySelectorAll('button[data-filter]')) {
            sibling.setAttribute('aria-pressed', String(sibling.dataset.filter === 'all'));
          }
        }
        fetchFilteredUsage().catch(handleAsyncError);
      }, 'quiet');

      const groupHint = make('small', '路由组的成功调用计入实际使用的成员。', 'muted');
      groupHint.id = 'gw-filter-group-hint';
      filtersHost.append(agentSel, aliasSel, modelSel, resetBtn, groupHint);
      section.insertBefore(filtersHost, breakdownHost);
    }
    return {rankingHost, filtersHost};
  }

  function populateSelectOptions(sel, allLabel, values, currentVal, kind) {
    if (!sel) return;
    const opts = [new Option(allLabel, '')];
    const sorted = Array.from(new Set(values.filter(Boolean))).sort();
    if (currentVal && !sorted.includes(currentVal)) sorted.unshift(currentVal);
    for (const v of sorted) opts.push(new Option(maskValue(kind, v), v));
    sel.replaceChildren(...opts);
    sel.value = currentVal || '';
  }

  function buildUsageQuery() {
    const params = new URLSearchParams();
    params.set('limit', '80');
    if (logFilterAlias) params.set('alias', logFilterAlias);
    if (logFilterModel) params.set('model', logFilterModel);
    if (logFilterAgent) params.set('agent', logFilterAgent);
    return '/gateway/usage?' + params.toString();
  }

  async function fetchFilteredUsage() {
    renderRecentCalls();
    const raw = await safeGet(buildUsageQuery());
    if (raw) {
      lastUsage = normalizeUsage(raw, lastStatus);
      renderKpis();
      renderRecentCalls();
    }
  }

  function renderRecentCalls() {
    const hosts = ensureLogFilterControls();
    const breakdownHost = node('gw-breakdown');
    const host = node('gw-recent');
    const usage = lastUsage || normalizeUsage({}, lastStatus);

    // Sync filter dropdown options from usage breakdowns + live routes
    const allRows = Array.isArray(usage.recent) ? usage.recent : [];
    const agentNames = [
      ...Object.keys(usage.by_agent || {}),
      ...allRows.map(r => r.agent).filter(Boolean),
    ];
    const cfg = editor()?.getCachedConfig?.();
    const groups = cfg?.initialized ? cfg.route_groups : lastStatus?.route_groups;
    const isGroup = alias => Object.hasOwn(groups || {}, alias) && !Object.hasOwn(cfg?.routes || {}, alias);
    if (isGroup(logFilterAlias)) logFilterAlias = '';
    const groupHint = node('gw-filter-group-hint');
    if (groupHint) groupHint.hidden = !Object.keys(groups || {}).length;
    const aliasNames = [
      ...getRouteAliases(),
      ...Object.keys(usage.by_alias || {}),
      ...allRows.map(r => r.alias).filter(Boolean),
    ].filter(alias => !isGroup(alias));
    const modelNames = [
      ...Object.keys(usage.by_model || {}),
      ...allRows.map(r => r.model).filter(Boolean),
    ];
    populateSelectOptions(node('gw-filter-agent'), '全部 Agent', agentNames, logFilterAgent, 'agent');
    populateSelectOptions(node('gw-filter-alias'), '全部路由别名', aliasNames, logFilterAlias, 'alias');
    populateSelectOptions(node('gw-filter-model'), '全部模型', modelNames, logFilterModel, 'model');

    // Render by_agent consumption leaderboard
    if (hosts?.rankingHost) {
      const agentEntries = Object.entries(usage.by_agent || {})
        .map(([agent, info]) => {
          const reqs = Number(info?.requests ?? info?.total_requests ?? 0);
          const pTok = Number(info?.prompt_tokens || 0);
          const cTok = Number(info?.completion_tokens || 0);
          const totalTok = Number(info?.total_tokens ?? (pTok + cTok));
          const cost = Number(info?.estimated_cost_usd ?? info?.cost_usd ?? 0);
          return {agent, reqs, totalTok, cost};
        })
        .sort((a, b) => (b.totalTok - a.totalTok) || (b.reqs - a.reqs));

      if (!agentEntries.length) {
        hosts.rankingHost.hidden = true;
      } else {
        hosts.rankingHost.hidden = false;
        const head = make('div', '', 'gw-ranking-head');
        head.append(
          make('strong', '按 Agent 消耗排行 (by_agent)'),
          make('small', '点击任一 Agent 可快速筛选下方调用日志', 'muted'),
        );
        const grid = make('div', '', 'gw-ranking-grid');
        agentEntries.slice(0, 8).forEach((entry, idx) => {
          const chip = btn('', () => {
            logFilterAgent = logFilterAgent === entry.agent ? '' : entry.agent;
            fetchFilteredUsage().catch(handleAsyncError);
          }, 'gw-breakdown-chip gw-agent-rank-chip' + (logFilterAgent === entry.agent ? ' is-selected' : ''));
          chip.append(
            make('span', `#${idx + 1}`, 'pill gw-pill-weight'),
            make('strong', maskValue('agent', entry.agent)),
            make('span', `${fmtInt(entry.totalTok)} tok · ${fmtInt(entry.reqs)} 次` + (entry.cost > 0 ? ` · ${fmtCost(entry.cost)}` : '')),
          );
          grid.append(chip);
        });
        hosts.rankingHost.replaceChildren(head, grid);
      }
    }

    // Render by_alias chips
    if (breakdownHost) {
      const aliasEntries = Object.entries(usage.by_alias || {}).filter(([alias]) => !isGroup(alias));
      if (!aliasEntries.length) {
        breakdownHost.hidden = true;
      } else {
        breakdownHost.hidden = false;
        breakdownHost.replaceChildren(...aliasEntries.slice(0, 8).map(([alias, info]) => {
          const chip = btn('', () => {
            logFilterAlias = logFilterAlias === alias ? '' : alias;
            fetchFilteredUsage().catch(handleAsyncError);
          }, 'gw-breakdown-chip' + (logFilterAlias === alias ? ' is-selected' : ''));
          const reqs = Number(info?.requests ?? info?.total_requests ?? 0);
          const toks = Number(info?.prompt_tokens || 0) + Number(info?.completion_tokens || 0);
          chip.append(
            make('strong', maskValue('alias', alias)),
            make('span', `${fmtInt(reqs)} 次 · ${fmtInt(toks)} tok`),
          );
          return chip;
        }));
      }
    }

    if (!host) return;
    const filtered = allRows.filter(row => {
      if (recentFilter === 'errors' && Number(row.status || 200) < 400) return false;
      if (recentFilter === 'failover' && Number(row.failover_hops || 0) <= 0) return false;
      if (logFilterAgent && String(row.agent || '') !== logFilterAgent) return false;
      if (logFilterAlias && String(row.alias || '') !== logFilterAlias) return false;
      if (logFilterModel && String(row.model || '') !== logFilterModel) return false;
      return true;
    });

    if (!filtered.length) {
      const msg = allRows.length
        ? '当前筛选条件下没有匹配的调用记录。'
        : '尚无模型网关调用记录。客户端通过「接入配置」接入后，调用明细将实时呈现于此。';
      host.replaceChildren(make('p', msg, 'muted gw-empty-table'));
      return;
    }

    const wrap = make('div', '', 'gw-table-wrap');
    const table = make('table', '', 'gw-table');
    const thead = make('thead');
    const headRow = make('tr');
    for (const col of ['时间', '路由别名 / Agent', '协议', '上游节点', '状态', '延迟 / TTFT / TPS', 'Tokens (入/出)', '故障转移 / 兼容']) {
      headRow.append(make('th', col));
    }
    thead.append(headRow);

    const tbody = make('tbody');
    for (const row of filtered.slice(0, 80)) {
      const tr = make('tr');
      const statusCode = Number(row.status || 0);
      const statusCls = statusCode >= 200 && statusCode < 300
        ? 'status-succeeded'
        : statusCode === 429 || (statusCode >= 400 && statusCode < 500)
          ? 'status-decision'
          : 'status-failed';

      const aliasCell = make('td');
      aliasCell.append(make('strong', maskValue('alias', row.alias || row.model || '—')));
      if (row.agent) aliasCell.append(make('small', maskValue('agent', row.agent), 'gw-cell-sub'));
      if (row.roundtable_id || row.handoff_id) {
        aliasCell.append(make('span', row.roundtable_id ? '圆桌' : '交接', 'pill gw-pill-trace'));
      }

      const protoKey = String(row.protocol || 'chat').toLowerCase();
      const protoCell = make('td');
      protoCell.append(make('span', PROTOCOL_LABELS[protoKey] || protoKey, 'pill gw-proto proto-' + protoKey));

      const upCell = make('td');
      upCell.append(make('span', maskValue('upstream', row.upstream_name || row.upstream || '—')));
      if (row.model && row.model !== row.alias) {
        upCell.append(make('small', maskValue('model', row.model), 'gw-cell-sub'));
      }

      const stCell = make('td');
      stCell.append(make('span', statusCode ? String(statusCode) : '—', 'pill ' + statusCls));

      const perfParts = [];
      if (Number(row.latency_ms) > 0) perfParts.push(`${Math.round(row.latency_ms)}ms`);
      if (Number(row.ttft_ms) > 0) perfParts.push(`首字 ${Math.round(row.ttft_ms)}ms`);
      if (Number(row.tps) > 0) perfParts.push(`${Number(row.tps).toFixed(1)} t/s`);

      const tokCell = make('td');
      const pTok = Number(row.prompt_tokens || 0);
      const cTok = Number(row.completion_tokens || 0);
      const cached = Number(row.cached_tokens || 0);
      tokCell.append(make('span', `${fmtInt(pTok)} / ${fmtInt(cTok)}`));
      if (cached > 0) tokCell.append(make('small', `缓存 ${fmtInt(cached)}`, 'gw-cell-sub'));

      const hops = Number(row.failover_hops || 0);
      const stripped = Array.isArray(row.stripped_fields) ? row.stripped_fields : [];
      const hopCell = make('td');
      hopCell.append(hops > 0 ? make('span', `${hops} 次切换`, 'pill status-decision') : make('span', '直连', 'muted'));
      if (!privacyDemo && row.quality) {
        const title = window.AvalonFingerprint?.label(row.quality) || '查看证据';
        hopCell.append(btn(title, () => window.avalonGateway.openTab('fingerprint', row), 'fp-link quiet'));
      }
      if (stripped.length && !privacyDemo) {
        hopCell.append(make('small', `剥离 ${stripped.slice(0, 3).join(', ')}`, 'gw-cell-sub'));
      }

      const timeCell = make('td', fmtTimeShort(row.timestamp || row.created_at || row.at), 'gw-mono-cell');
      if (!privacyDemo && Number.isSafeInteger(row.id)) timeCell.append(make('small', '#' + row.id, 'gw-cell-sub'));
      tr.append(
        timeCell,
        aliasCell,
        protoCell,
        upCell,
        stCell,
        make('td', perfParts.join(' · ') || '—', 'gw-mono-cell'),
        tokCell,
        hopCell,
      );
      tbody.append(tr);
    }
    table.append(thead, tbody);
    wrap.append(table);
    host.replaceChildren(wrap);
  }

  // -------------------------------------------------------------------------
  // Connect Tab: Real-Time Alias Dropdown + PowerShell/POSIX Switch + 3 Groups
  // -------------------------------------------------------------------------
  function effectiveConnectAlias() {
    if (connectAlias) return connectAlias;
    for (const [alias, issue] of currentChoices()) if (!issue) return alias;
    return '';
  }

  function snippetsKey(alias = effectiveConnectAlias()) {
    const cfg = editor()?.getCachedConfig?.();
    if (privacyDemo || !alias || !cfg?.revision || !lastStatus || !statusFetchedAt ||
        currentChoices().get(alias) !== '') return '';
    // The settings form edits the next listener. The bridge builds snippets
    // against the current listener until the gateway is actually restarted.
    return JSON.stringify([typeof generation === 'undefined' ? 0 : generation,
      cfg.revision, lastStatus.host, lastStatus.port, alias, connectPlatform]);
  }

  function invalidateSnippets() {
    snippetRequest = null;
    lastSnippets = null;
    lastSnippetsKey = '';
    renderedSnippetKey = '';
    const copy = node('gw-snippet-copy');
    if (copy) copy.disabled = true;
    node('gw-connect-alias')?.replaceChildren();
    node('gw-snippet-code')?.replaceChildren();
    node('gw-snippet-hint')?.replaceChildren();
    node('gw-snippet-tabs')?.replaceChildren();
  }

  async function fetchSnippetsIfNeeded() {
    const alias = effectiveConnectAlias();
    const key = snippetsKey(alias);
    if (key !== lastSnippetsKey) invalidateSnippets();
    if (activeTab !== 'connect') return;
    if (!key || lastSnippets || snippetRequest) {
      renderSnippets();
      return;
    }
    lastSnippetsKey = key;
    const request = {};
    snippetRequest = request;
    renderSnippets();
    const qs = new URLSearchParams({alias, platform: connectPlatform}).toString();
    let raw;
    try {
      raw = await safeGet('/gateway/snippets?' + qs);
    } catch (err) {
      if (request !== snippetRequest || key !== snippetsKey()) return;
      snippetRequest = null;
      renderSnippets();
      throw err;
    }
    // Identity also distinguishes A → B → A and retries after logout/refresh.
    if (request !== snippetRequest) return;
    snippetRequest = null;
    if (key !== snippetsKey()) return;
    if (raw?.ok !== false && raw?.alias === alias && raw.platform === connectPlatform &&
        raw.host === lastStatus.host && raw.port === lastStatus.port &&
        (Array.isArray(raw.groups) && raw.groups.length || raw.clients?.claude)) {
      lastSnippets = raw;
    }
    if (activeTab === 'connect') renderSnippets();
  }

  function fallbackSnippet(itemId, alias, port, platform) {
    const p = port || 8771;
    const url = `http://127.0.0.1:${p}`;
    const isPs = platform === 'powershell';
    if (itemId === 'claude') {
      if (isPs) {
        return `$env:ANTHROPIC_BASE_URL = "${url}"\n$env:ANTHROPIC_AUTH_TOKEN = $env:RELAYDESK_MODEL_KEY\n$env:ANTHROPIC_API_KEY = ""\n$env:ANTHROPIC_DEFAULT_SONNET_MODEL = "${alias}"\nclaude --model "${alias}"\n`;
      }
      return `ANTHROPIC_BASE_URL='${url}' \\\nANTHROPIC_AUTH_TOKEN="\${RELAYDESK_MODEL_KEY:?set the local model gateway key}" \\\nANTHROPIC_API_KEY= \\\nANTHROPIC_DEFAULT_SONNET_MODEL='${alias}' \\\nclaude --model '${alias}'\n`;
    }
    if (itemId === 'codex') {
      return `model_provider = "avalon"\nmodel = "${alias}"\n\n[model_providers.avalon]\nname = "Avalon Model Gateway"\nbase_url = "${url}/v1"\nenv_key = "RELAYDESK_MODEL_KEY"\nwire_api = "responses"\nsupports_websockets = false\n`;
    }
    if (itemId === 'opencode') {
      return JSON.stringify({
        provider: {
          avalon: {
            name: 'Avalon Model Gateway',
            options: {baseURL: `${url}/v1`, apiKey: '{env:RELAYDESK_MODEL_KEY}'},
            models: {[alias]: {name: alias}},
          },
        },
      }, null, 2);
    }
    if (itemId === 'hermes') {
      return `model_aliases:\n  avalon:\n    provider: custom\n    model: "${alias}"\n    base_url: "${url}/v1"\n    key_env: RELAYDESK_MODEL_KEY\n`;
    }
    if (itemId === 'gemini_cli') {
      if (isPs) {
        return `$env:GOOGLE_GEMINI_BASE_URL = "${url}/v1beta"\n$env:GEMINI_API_KEY = $env:RELAYDESK_MODEL_KEY\n$env:GEMINI_MODEL = "${alias}"\ngemini\n`;
      }
      return `GOOGLE_GEMINI_BASE_URL='${url}/v1beta' \\\nGEMINI_API_KEY="\${RELAYDESK_MODEL_KEY:?set the local model gateway key}" \\\nGEMINI_MODEL='${alias}' \\\ngemini\n`;
    }
    if (itemId === 'cursor' || itemId === 'cline' || itemId === 'roo_code' || itemId === 'windsurf') {
      const titles = {cursor: 'Cursor', cline: 'Cline', roo_code: 'Roo Code', windsurf: 'Windsurf'};
      return [
        `# ${titles[itemId]} 模型网关接入参数（请在 IDE 设置中填写，不要写入 mcp.json）`,
        `OpenAI Compatible Base URL : ${url}/v1`,
        `Model / Alias              : ${alias}`,
        `API Key                    : 在「密钥与权限」为 ${titles[itemId]} 签发的独立密钥（avk_...）`,
      ].join('\n');
    }
    if (itemId === 'openai') {
      return isPs
        ? `$env:OPENAI_BASE_URL = "${url}/v1"\n$env:OPENAI_API_KEY = $env:RELAYDESK_MODEL_KEY\n$env:OPENAI_MODEL = "${alias}"\n`
        : `export OPENAI_BASE_URL='${url}/v1'\nexport OPENAI_API_KEY="\${RELAYDESK_MODEL_KEY:?set the local model gateway key}"\nexport OPENAI_MODEL='${alias}'\n`;
    }
    if (itemId === 'anthropic') {
      return `from anthropic import Anthropic\nimport os\n\nclient = Anthropic(\n    base_url="${url}",\n    api_key=os.environ["RELAYDESK_MODEL_KEY"],\n)\nresp = client.messages.create(\n    model="${alias}",\n    max_tokens=1024,\n    messages=[{"role": "user", "content": "Hello Avalon"}],\n)\n`;
    }
    if (itemId === 'gemini') {
      return `from google import genai\nfrom google.genai import types\nimport os\n\nclient = genai.Client(\n    api_key=os.environ["RELAYDESK_MODEL_KEY"],\n    http_options=types.HttpOptions(base_url="${url}/v1beta"),\n)\nresp = client.models.generate_content(model="${alias}", contents="Hello Avalon")\n`;
    }
    if (itemId === 'langchain') {
      return `from langchain_openai import ChatOpenAI\nimport os\n\nllm = ChatOpenAI(\n    model="${alias}",\n    base_url="${url}/v1",\n    api_key=os.environ["RELAYDESK_MODEL_KEY"],\n)\n`;
    }
    if (itemId === 'curl') {
      if (isPs) {
        return `$headers = @{ Authorization = "Bearer $env:RELAYDESK_MODEL_KEY" }\n$body = @{ model = "${alias}"; messages = @(@{ role = "user"; content = "ping" }) } | ConvertTo-Json -Depth 4\nInvoke-RestMethod -Uri "${url}/v1/chat/completions" -Method Post -Headers $headers -ContentType "application/json" -Body $body\n`;
      }
      return `curl -sS '${url}/v1/chat/completions' \\\n  -H "Authorization: Bearer \${RELAYDESK_MODEL_KEY}" \\\n  -H 'Content-Type: application/json' \\\n  -d '{"model":"${alias}","messages":[{"role":"user","content":"ping"}]}'\n`;
    }
    if (itemId === 'antigravity_mcp') {
      if (!lastSnippets?.mcp_url) return '';
      return JSON.stringify({
        mcpServers: {
          avalon: {
            url: lastSnippets.mcp_url,
            headers: {Authorization: 'Bearer ${AVALON_ACTOR_TOKEN}'},
          },
        },
      }, null, 2);
    }
    return JSON.stringify({
      plugins: [
        {type: 'usage_metrics'},
        {type: 'privacy_guard', mode: 'mask', fail_mode: 'open'},
        {type: 'rate_limit', rpm: 60},
        {type: 'agent_budget', default_rpm: 60, default_daily_tokens: 2000000},
      ],
      models: {
        [alias]: {
          strategy: 'smart',
          stays: 'auto',
          cooldown_seconds: 60,
          retry_statuses: [429, 500, 502, 503, 504],
          upstreams: [{
            name: 'primary-provider',
            model_env: 'PRIMARY_UPSTREAM_MODEL',
            base_url_env: 'PRIMARY_UPSTREAM_BASE',
            api_key_env: 'PRIMARY_UPSTREAM_KEY',
            protocols: ['chat', 'responses'],
            context_window: 200000,
          }],
        },
      },
    }, null, 2);
  }

  function resolveConnectGroups() {
    const rawGroups = Array.isArray(lastSnippets?.groups) ? lastSnippets.groups : null;
    if (!rawGroups || !rawGroups.length) {
      return DEFAULT_CONNECT_GROUPS.map(g => ({
        id: g.id,
        title: g.title,
        items: g.items.map(it => ({...it})),
      }));
    }
    const normalized = rawGroups.map(g => ({
      id: String(g.id || ''),
      title: String(g.title || g.id || ''),
      items: Array.isArray(g.items) ? g.items.map(it => ({
        id: String(it.id || ''),
        label: String(it.label || it.id || ''),
        hint: String(it.hint || ''),
        snippet: typeof it.snippet === 'string' ? it.snippet : (it.snippet ? JSON.stringify(it.snippet, null, 2) : ''),
      })) : [],
    }));
    // Ensure Antigravity MCP and Pool Template remain reachable in SDK group if backend omitted them.
    const sdkGroup = normalized.find(g => g.id === 'sdk') || normalized[normalized.length - 1];
    if (sdkGroup) {
      if (!sdkGroup.items.some(it => it.id === 'antigravity_mcp')) {
        sdkGroup.items.push({
          id: 'antigravity_mcp',
          label: 'Antigravity MCP',
          hint: '接入 Avalon 统一 MCP 工具（圆桌、按需交接、项目库）。',
          snippet: '',
        });
      }
      if (!sdkGroup.items.some(it => it.id === 'pool_template')) {
        sdkGroup.items.push({
          id: 'pool_template',
          label: '路由池模板',
          hint: '多上游自动故障转移 + 本地模型网关插件配置模板（仅引用环境变量）。',
          snippet: '',
        });
      }
    }
    return normalized;
  }

  function extractSnippetText(item, alias) {
    const port = lastSnippets?.port || lastStatus?.port || 8771;
    if (item && item.snippet) return item.snippet;
    const raw = lastSnippets;
    if (raw && typeof raw === 'object') {
      const bag = raw.clients && typeof raw.clients === 'object' ? raw.clients : raw;
      let candidate = bag[item.id];
      if (!candidate && item.id === 'gemini_cli') candidate = bag.gemini_cli ?? bag.gemini;
      if (!candidate && item.id === 'antigravity_mcp') {
        candidate = raw.mcp?.antigravity ?? bag.antigravity_mcp;
      }
      if (!candidate && item.id === 'pool_template') {
        candidate = raw.pool_template_json ?? raw.pool_template;
      }
      if (candidate) {
        return typeof candidate === 'string' ? candidate : JSON.stringify(candidate, null, 2);
      }
    }
    return fallbackSnippet(item.id, alias, port, connectPlatform);
  }

  function ensureConnectControls() {
    const section = node('gw-snippets-section');
    const tabsHost = node('gw-snippet-tabs');
    if (!section || !tabsHost) return null;

    let ctrl = node('gw-connect-controls');
    if (!ctrl) {
      ctrl = make('div', '', 'gw-connect-controls');
      ctrl.id = 'gw-connect-controls';

      const aliasWrap = make('label', '路由别名', 'gw-connect-field');
      const aliasSel = make('select');
      aliasSel.id = 'gw-connect-alias';
      aliasSel.addEventListener('change', () => {
        connectAlias = aliasSel.value;
        fetchSnippetsIfNeeded().catch(handleAsyncError);
      });
      aliasWrap.append(aliasSel);

      const platWrap = make('div', '', 'gw-connect-field');
      platWrap.append(make('span', '终端语法', 'muted'));
      const platSeg = make('div', '', 'segmented');
      platSeg.id = 'gw-connect-platform';
      platSeg.setAttribute('role', 'group');
      platSeg.setAttribute('aria-label', '切换脚本平台');
      for (const [key, label] of [['powershell', 'Windows PowerShell'], ['posix', 'POSIX Shell (macOS / Linux)']]) {
        const b = btn(label, () => {
          connectPlatform = key;
          fetchSnippetsIfNeeded().catch(handleAsyncError);
        });
        b.dataset.platform = key;
        platSeg.append(b);
      }
      platWrap.append(platSeg);

      const jumpAgents = btn('预览 Agent 接入', () => {
        const alias = effectiveConnectAlias();
        if (privacyDemo || !alias || !snippetsKey(alias) || !window.avalonAgents?.setPreviewTarget) return;
        navigateToView('agents');
        window.avalonAgents.setPreviewTarget(alias);
      }, 'quiet');
      jumpAgents.id = 'gw-connect-agents';
      const jumpKeys = btn('签发独立 Agent 密钥', () => setActiveTab('keys'), 'quiet');
      const linksWrap = make('div', '', 'gw-connect-links');
      linksWrap.append(jumpKeys, jumpAgents);

      ctrl.append(aliasWrap, platWrap, linksWrap);
      section.insertBefore(ctrl, tabsHost);
    }
    return ctrl;
  }

  function renderSnippets() {
    const tabsHost = node('gw-snippet-tabs');
    const codeHost = node('gw-snippet-code');
    const hintHost = node('gw-snippet-hint');
    if (!tabsHost || !codeHost) return;

    const controls = ensureConnectControls();
    if (controls) controls.hidden = privacyDemo;
    const copy = node('gw-snippet-copy');
    const alias = privacyDemo ? '' : effectiveConnectAlias();
    const choices = privacyDemo ? new Map() : currentChoices();
    const issue = alias && (choices.get(alias) ?? '已不可用');
    if (alias && !choices.has(alias)) choices.set(alias, issue);
    const aliasOptions = Array.from(choices);
    const jumpAgents = node('gw-connect-agents');
    if (jumpAgents) {
      jumpAgents.hidden = !window.avalonAgents?.setPreviewTarget || node('agents-nav')?.hidden;
      jumpAgents.disabled = !snippetsKey(alias);
    }
    const pending = editor()?.getCachedConfig?.()?.restart_required;
    const ready = lastSnippets && alias && lastSnippetsKey === snippetsKey(alias);
    const renderKey = ready ? JSON.stringify([lastSnippetsKey, activeSnippetId, pending, aliasOptions]) : '';
    // Keep keyboard focus and text selection intact during background refreshes.
    if (renderKey && renderedSnippetKey === renderKey) return;
    renderedSnippetKey = '';
    const aliasSel = node('gw-connect-alias');
    if (aliasSel) {
      aliasSel.replaceChildren(...aliasOptions.map(([a, reason]) => {
        const option = new Option(reason ? a + ' · ' + reason : a, a);
        option.disabled = !!reason;
        return option;
      }));
      aliasSel.value = alias;
      aliasSel.disabled = !alias;
    }

    const platSeg = node('gw-connect-platform');
    if (platSeg) {
      for (const b of platSeg.querySelectorAll('button[data-platform]')) {
        b.setAttribute('aria-pressed', String(b.dataset.platform === connectPlatform));
      }
    }

    if (copy) copy.disabled = true;
    if (!ready) {
      tabsHost.replaceChildren();
      codeHost.textContent = '';
      if (hintHost) {
        hintHost.textContent = privacyDemo ? '隐私演示中，退出后可查看接入配置。'
          : !editor()?.getCachedConfig?.() ? '尚未读取网关配置，请刷新后再试。'
          : issue ? '所选路由' + issue + '，请检查配置或手动选择其他路由。'
          : !alias && choices.size ? '所有路由当前均不可用，请检查暂停状态或重新加载配置。'
          : !alias ? '暂无可用路由，请先添加供应商或配置路由。'
          : snippetRequest ? '正在获取接入配置…' : '未能获取当前接入配置，请刷新后再试。';
      }
      return;
    }
    const groups = resolveConnectGroups();
    const flatItems = [];
    for (const g of groups) {
      for (const it of g.items) flatItems.push(it);
    }
    if (!flatItems.some(it => it.id === activeSnippetId) && flatItems.length) {
      activeSnippetId = flatItems[0].id;
    }

    tabsHost.className = 'gw-connect-groups';
    tabsHost.replaceChildren(...groups.map(group => {
      const box = make('div', '', 'gw-connect-group');
      box.append(make('span', group.title, 'gw-connect-group-title'));
      const seg = make('div', '', 'segmented gw-snippet-tabs');
      seg.setAttribute('role', 'group');
      seg.setAttribute('aria-label', group.title);
      for (const item of group.items) {
        const control = btn(item.label, () => {
          activeSnippetId = item.id;
          renderSnippets();
        });
        control.setAttribute('aria-pressed', String(item.id === activeSnippetId));
        seg.append(control);
      }
      box.append(seg);
      return box;
    }));

    const currentItem = flatItems.find(it => it.id === activeSnippetId) || flatItems[0];
    if (currentItem) {
      if (hintHost) hintHost.textContent = currentItem.id === 'antigravity_mcp'
        ? '请先在「连接与端口」核对协作 MCP。候选地址仅供参考，stdio 无需端口。'
        : (pending ? '当前使用运行中的监听地址，重启后请重新复制。' : '') + (currentItem.hint || '');
      codeHost.textContent = extractSnippetText(currentItem, alias);
      if (copy) copy.disabled = !codeHost.textContent;
      renderedSnippetKey = renderKey;
    }
  }

  // -------------------------------------------------------------------------
  // Countdown Timer & Master Render
  // -------------------------------------------------------------------------
  function stopCountdownTimer() {
    if (countdownTimer) {
      clearInterval(countdownTimer);
      countdownTimer = null;
    }
  }

  function hasLiveCooldowns() {
    const gwView = node('gateway-view');
    if (!gwView || gwView.hidden || !lastStatus?.running || !lastStatus?.routes) return false;
    for (const pool of Object.values(lastStatus.routes)) {
      const upstreams = Array.isArray(pool?.upstreams) ? pool.upstreams : [];
      for (const up of upstreams) {
        if (liveCooldownRemaining(up) > 0) return true;
      }
    }
    return false;
  }

  function tickCountdowns() {
    const gwView = node('gateway-view');
    if (!gwView || gwView.hidden || !lastStatus?.running) {
      stopCountdownTimer();
      return;
    }
    const timers = gwView.querySelectorAll('.gw-cooldown-timer');
    if (!timers.length) {
      stopCountdownTimer();
      return;
    }
    const elapsed = statusFetchedAt ? (Date.now() - statusFetchedAt) / 1000 : 0;
    let anyActive = false;
    for (const span of timers) {
      const base = Number(span.dataset.baseRemaining || 0);
      if (base <= 0) continue;
      const rem = Math.max(0, base - elapsed);
      span.textContent = rem > 0 ? `冷却 ${fmtDuration(rem)}` : '即将恢复';
      if (rem > 0) anyActive = true;
    }
    if (!anyActive) {
      stopCountdownTimer();
    }
  }

  function ensureCountdownTimer() {
    if (!hasLiveCooldowns()) {
      stopCountdownTimer();
      return;
    }
    if (!countdownTimer) {
      countdownTimer = setInterval(tickCountdowns, 1000);
    }
  }

  function normalizeProvidersPayload(raw) {
    const data = raw && typeof raw === 'object' ? raw : {};
    const rev = data.revocation_status && typeof data.revocation_status === 'object'
      ? data.revocation_status
      : {};
    const list = Array.isArray(data.providers) ? data.providers : [];
    return {
      hide_sponsors: Boolean(data.hide_sponsors),
      clean_mode_env: Boolean(data.clean_mode_env),
      catalog_version: String(data.catalog_version || ''),
      generated_at: String(data.generated_at || ''),
      providers: list.map(item => {
        const p = item && typeof item === 'object' ? item : {};
        return {
          id: String(p.id || ''),
          name: String(p.name || p.id || ''),
          tier: String(p.tier || 'class_a'),
          sponsored: Boolean(p.sponsored),
          affiliate_url: p.affiliate_url ? String(p.affiliate_url) : null,
          direct_url: p.direct_url ? String(p.direct_url) : '',
          base_url: p.base_url ? String(p.base_url) : '',
          api_format: String(p.api_format || 'openai_chat'),
          env_var: String(p.env_var || 'PROVIDER_API_KEY'),
          disclosure_en: String(p.disclosure_en || ''),
          disclosure_zh: String(p.disclosure_zh || ''),
          zdr_note_en: String(p.zdr_note_en || ''),
          zdr_note_zh: String(p.zdr_note_zh || ''),
          recommended_privacy_mode: String(p.recommended_privacy_mode || ''),
          expires_at: p.expires_at ? String(p.expires_at) : null,
          expired: Boolean(p.expired),
          revoked: Boolean(p.revoked),
          revoke_reason: p.revoke_reason ? String(p.revoke_reason) : null,
        };
      }),
      revocation_status: {
        verified: Boolean(rev.verified),
        seq: rev.seq !== undefined && rev.seq !== null ? Number(rev.seq) : null,
        checked_at: rev.checked_at ? String(rev.checked_at) : null,
        expires_at: rev.expires_at ? String(rev.expires_at) : null,
        error: rev.error ? String(rev.error) : null,
      },
    };
  }

  function buildProviderEnvSnippet(provider) {
    const envVar = provider.env_var || 'PROVIDER_API_KEY';
    const baseUrl = provider.base_url || '';
    const format = provider.api_format || 'openai_chat';
    const protoMap = {
      openai_chat: ['chat', 'responses'],
      openai_responses: ['responses', 'chat'],
      anthropic_messages: ['messages'],
      gemini: ['gemini'],
    };
    const protocols = protoMap[format] || ['chat'];
    const lines = [
      `# ${provider.name} (${provider.tier}) — Env-only placeholder snippet`,
      `export ${envVar}="REPLACE_WITH_YOUR_API_KEY"`,
    ];
    if (baseUrl) {
      lines.push(`export ${envVar}_BASE_URL="${baseUrl}"`);
    }
    const cfgObj = {
      name: provider.id || 'provider',
      base_url: baseUrl,
      api_key_env: envVar,
      protocols,
    };
    if (provider.recommended_privacy_mode) {
      cfgObj.recommended_privacy_guard = {
        type: 'privacy_guard',
        mode: provider.recommended_privacy_mode,
        unmask_in_tool_calls: false,
      };
    }
    lines.push('', JSON.stringify(cfgObj, null, 2));
    return lines.join('\n');
  }

  function makeExternalLink(label, rawHref, className, isSponsored) {
    const clean = safeHttpsUrl(rawHref);
    if (!clean) return null;
    const anchor = make('a', label, className);
    anchor.setAttribute('href', clean);
    anchor.setAttribute('target', '_blank');
    anchor.setAttribute('rel', isSponsored ? 'noopener noreferrer sponsored' : 'noopener noreferrer');
    anchor.addEventListener('click', ev => {
      if (window.avalonI18n && typeof window.avalonI18n.openExternalSafely === 'function') {
        window.avalonI18n.openExternalSafely(clean, ev);
      }
    });
    return anchor;
  }

  function buildProviderCard(provider, cleanMode) {
    const isSponsoredEntry = Boolean(provider.sponsored || provider.affiliate_url);
    const isDisabled = Boolean(provider.expired || provider.revoked);
    const cardCls = [
      'gw-provider-card',
      isSponsoredEntry ? 'is-sponsored' : 'is-direct-tier',
      provider.expired ? 'is-expired' : '',
      provider.revoked ? 'is-revoked' : '',
    ].filter(Boolean).join(' ');

    const card = make('article', '', cardCls);
    card.dataset.providerId = provider.id;

    const head = make('div', '', 'gw-provider-head');
    const titleWrap = make('div', '', 'gw-provider-title-wrap');
    titleWrap.append(make('strong', provider.name, 'gw-provider-name'));
    titleWrap.append(make('code', provider.api_format, 'gw-plugin-id'));
    head.append(titleWrap);

    const badges = make('div', '', 'gw-provider-badges');
    if (provider.revoked) {
      badges.append(make('span', tr('providers.badge_revoked', '已吊销'), 'pill status-failed'));
    } else if (provider.expired) {
      badges.append(make('span', tr('providers.badge_expired', '快照已超 90 天过期'), 'pill status-decision'));
    }
    if (isSponsoredEntry) {
      badges.append(make('span', tr('providers.badge_sponsored', '赞助 / 返佣链接'), 'pill gw-pill-sponsored'));
    } else {
      badges.append(make('span', tr('providers.badge_direct', '官方直连 · 无返佣'), 'pill gw-pill-direct'));
    }
    head.append(badges);
    card.append(head);

    const disclosureText = isEnglish()
      ? (provider.disclosure_en || provider.disclosure_zh)
      : (provider.disclosure_zh || provider.disclosure_en);
    if (disclosureText) {
      card.append(make('p', disclosureText, 'gw-provider-disclosure'));
    }

    if (provider.revoked) {
      const reason = provider.revoke_reason || 'Security or policy revocation';
      card.append(make(
        'p',
        tr('providers.revoked_notice', '已被维护者 Ed25519 吊销清单紧急撤除：{reason}', {reason}),
        'gw-provider-alert is-danger',
      ));
    } else if (provider.expired) {
      card.append(make(
        'p',
        tr('providers.expired_notice', '该版本内置生态目录快照已超过 90 天有效期（{date}），返佣与一键模板入口已自动禁用；请前往官方 Releases 更新或手动配置端点。', {date: provider.expires_at || '90d'}),
        'gw-provider-alert is-warning',
      ));
    }

    const zdrText = isEnglish()
      ? (provider.zdr_note_en || provider.zdr_note_zh)
      : (provider.zdr_note_zh || provider.zdr_note_en);
    const recPrivacy = provider.recommended_privacy_mode;
    if (zdrText || recPrivacy) {
      const privacyBox = make('div', '', 'gw-provider-privacy');
      if (recPrivacy) {
        const modeText = recPrivacy === 'mask' ? 'redact' : recPrivacy;
        privacyBox.append(make(
          'span',
          tr('providers.privacy_hint_prefix', '推荐隐私防线：') + `privacy_guard (mode: ${modeText})`,
          'pill gw-pill-privacy',
        ));
      }
      if (zdrText) {
        privacyBox.append(make('p', zdrText, 'gw-provider-zdr'));
      }
      card.append(privacyBox);
    }

    const metaRow = make('div', '', 'gw-provider-meta');
    if (provider.env_var) {
      metaRow.append(make('code', provider.env_var, 'gw-provider-env'));
    }
    if (provider.base_url) {
      metaRow.append(make('code', provider.base_url, 'gw-provider-base'));
    }
    if (metaRow.childElementCount) card.append(metaRow);

    const actions = make('div', '', 'gw-provider-actions');
    const linksWrap = make('div', '', 'gw-provider-links');
    const directAnchor = makeExternalLink(
      tr('providers.link_direct', '无返佣直链'),
      provider.direct_url,
      'gw-provider-link is-direct',
      false,
    );
    if (directAnchor) linksWrap.append(directAnchor);

    if (isSponsoredEntry && !cleanMode && !isDisabled && provider.affiliate_url) {
      const affAnchor = makeExternalLink(
        tr('providers.link_affiliate', '合作返佣链接'),
        provider.affiliate_url,
        'gw-provider-link is-affiliate',
        true,
      );
      if (affAnchor) linksWrap.append(affAnchor);
    }
    actions.append(linksWrap);

    const copyBtn = btn(
      isDisabled
        ? tr('providers.copy_disabled_reason', '已禁用（过期或已吊销）')
        : tr('providers.copy_env_btn', '复制环境变量模板'),
      () => {
        if (isDisabled) return;
        copyText(buildProviderEnvSnippet(provider), copyBtn);
      },
      'quiet gw-provider-copy-btn',
    );
    copyBtn.disabled = isDisabled;
    actions.append(copyBtn);
    card.append(actions);
    return card;
  }

  function renderProvidersDrawer() {
    const drawer = node('gw-providers-drawer');
    const listHost = node('gw-providers-list');
    const revBanner = node('gw-revocation-banner');
    const cleanBanner = node('gw-clean-mode-banner');
    const badgeEl = node('gw-providers-badge');
    const verifyBtn = node('gw-providers-verify-btn');
    const cleanBtn = node('gw-providers-clean-btn');
    if (!drawer || !listHost) return;

    const data = lastProviders || normalizeProvidersPayload({});
    const cleanMode = Boolean(data.clean_mode_env || data.hide_sponsors);
    const visibleProviders = data.providers.filter(p => !(cleanMode && (p.sponsored || p.affiliate_url)));

    if (window.avalonI18n && typeof window.avalonI18n.syncCleanMode === 'function') {
      window.avalonI18n.syncCleanMode({
        hideSponsors: data.hide_sponsors,
        cleanModeEnv: data.clean_mode_env,
      });
    }

    if (badgeEl) {
      badgeEl.textContent = cleanMode
        ? tr('providers.drawer_badge_clean', '纯净模式')
        : tr('providers.drawer_badge_count', '{count} 项模板', {count: visibleProviders.length});
    }

    if (verifyBtn) {
      verifyBtn.disabled = verifyBusy;
      verifyBtn.textContent = verifyBusy
        ? tr('providers.verifying_btn', '核验中…')
        : tr('providers.verify_btn', '核验吊销状态');
    }

    if (cleanBtn) {
      cleanBtn.disabled = prefsBusy || data.clean_mode_env;
      cleanBtn.setAttribute('aria-pressed', String(cleanMode));
      cleanBtn.textContent = cleanMode
        ? tr('providers.clean_toggle_show', '恢复显示赞助条目')
        : tr('providers.clean_toggle_hide', '开启纯净模式（隐藏赞助商）');
    }

    if (cleanBanner) {
      cleanBanner.hidden = !cleanMode;
      cleanBanner.textContent = data.clean_mode_env
        ? tr('providers.clean_env_banner', '已由环境变量 AVALON_HIDE_SPONSORS=1 强制启用纯净模式，赞助与返佣目录已隐藏。')
        : tr('providers.clean_user_banner', '当前已开启纯净模式：赞助与返佣推荐条目已彻底隐藏，仅保留无返佣官方直连模板。');
    }

    if (revBanner) {
      const rev = data.revocation_status || {};
      revBanner.className = 'gw-revocation-banner';
      if (rev.error) {
        revBanner.classList.add('is-danger');
        const msg = tr('providers.revocation_error', '核验失败（绝不静默视为安全放行）：{error}', {error: rev.error});
        const warn = tr('providers.revocation_network_warn', '当前网络未达或签名核验失败，在核验通过前请勿假定第三方端点安全。');
        revBanner.replaceChildren(make('strong', msg), make('span', warn, 'gw-revocation-sub'));
      } else if (rev.verified) {
        revBanner.classList.add('is-verified');
        const msg = tr(
          'providers.revocation_verified',
          '吊销清单核验通过（Ed25519 序号 #{seq} · 核验于 {checked_at} · 有效至 {expires_at}）。',
          {
            seq: rev.seq ?? 0,
            checked_at: rev.checked_at || '—',
            expires_at: rev.expires_at || '—',
          },
        );
        revBanner.replaceChildren(make('strong', msg));
      } else {
        revBanner.classList.add('is-unverified');
        revBanner.replaceChildren(make(
          'span',
          tr('providers.revocation_unverified', '尚未核验吊销清单（默认 0 后台静默外联，需手动点击触发）。'),
        ));
      }
    }

    if (providersLoadError) {
      listHost.replaceChildren(make('p', providersLoadError, 'gw-provider-alert is-danger'));
      return;
    }

    if (!visibleProviders.length) {
      listHost.replaceChildren(make('p', tr('providers.empty_list', '当前视图下无可显示的供应商目录条目。'), 'muted'));
      return;
    }

    const directList = visibleProviders.filter(p => !(p.sponsored || p.affiliate_url));
    const sponsoredList = visibleProviders.filter(p => Boolean(p.sponsored || p.affiliate_url));
    const groups = [];

    if (directList.length) {
      const section = make('div', '', 'gw-provider-group');
      section.append(make('h3', tr('providers.tier_class_a', 'Class A · 官方原厂直连（无返佣）'), 'gw-provider-group-title'));
      const grid = make('div', '', 'gw-providers-grid');
      for (const p of directList) grid.append(buildProviderCard(p, cleanMode));
      section.append(grid);
      groups.push(section);
    }

    if (!cleanMode && sponsoredList.length) {
      const section = make('div', '', 'gw-provider-group is-sponsored-group');
      section.append(make('h3', tr('providers.tier_sponsored', '生态合作伙伴（赞助 / 返佣披露）'), 'gw-provider-group-title'));
      const grid = make('div', '', 'gw-providers-grid');
      for (const p of sponsoredList) grid.append(buildProviderCard(p, cleanMode));
      section.append(grid);
      groups.push(section);
    }

    listHost.replaceChildren(...groups);
  }

  async function refreshProviders() {
    try {
      const raw = await api('/gateway/providers');
      lastProviders = normalizeProvidersPayload(raw);
      providersLoadError = '';
    } catch (err) {
      if (err && err.status === 401) throw err;
      if (!lastProviders) lastProviders = normalizeProvidersPayload({});
      providersLoadError = err?.status === 404
        ? ''
        : (err?.message || tr('providers.load_error', '无法从本机中继读取供应商目录。'));
    }
    renderProvidersDrawer();
    return lastProviders;
  }

  async function setHideSponsors(nextValue) {
    if (prefsBusy) return lastProviders;
    if (lastProviders?.clean_mode_env) return lastProviders;
    prefsBusy = true;
    renderProvidersDrawer();
    try {
      const res = await api('/gateway/prefs', {hide_sponsors: Boolean(nextValue)});
      const prev = lastProviders || normalizeProvidersPayload({});
      lastProviders = {
        ...prev,
        hide_sponsors: typeof res?.hide_sponsors === 'boolean' ? res.hide_sponsors : Boolean(nextValue),
        clean_mode_env: typeof res?.clean_mode_env === 'boolean' ? res.clean_mode_env : prev.clean_mode_env,
      };
      await refreshProviders();
      if (typeof notice === 'function') {
        notice(lastProviders.hide_sponsors
          ? tr('providers.prefs_saved_on', '已开启纯净模式：赞助与返佣目录已隐藏。')
          : tr('providers.prefs_saved_off', '已关闭纯净模式。'));
      }
      try {
        window.dispatchEvent(new CustomEvent('avalon:clean-mode-changed', {
          detail: {hideSponsors: lastProviders.hide_sponsors, cleanModeEnv: lastProviders.clean_mode_env},
        }));
      } catch { /* ignore */ }
    } catch (err) {
      if (typeof statusLine === 'function') {
        statusLine('gw-state', err?.message || tr('providers.load_error', '无法保存 Clean Mode 设置'), true);
      }
    } finally {
      prefsBusy = false;
      renderProvidersDrawer();
    }
    return lastProviders;
  }

  async function verifyRevocations() {
    if (verifyBusy) return lastProviders;
    verifyBusy = true;
    renderProvidersDrawer();
    try {
      const res = await api('/gateway/providers/verify', {});
      if (res && typeof res === 'object' && Array.isArray(res.providers)) {
        lastProviders = normalizeProvidersPayload(res);
      } else {
        const prev = lastProviders || normalizeProvidersPayload({});
        const revObj = res?.revocation_status && typeof res.revocation_status === 'object'
          ? res.revocation_status
          : res;
        lastProviders = {
          ...prev,
          revocation_status: {
            verified: Boolean(revObj?.verified),
            seq: revObj?.seq !== undefined && revObj?.seq !== null ? Number(revObj.seq) : prev.revocation_status.seq,
            checked_at: revObj?.checked_at ? String(revObj.checked_at) : prev.revocation_status.checked_at,
            expires_at: revObj?.expires_at ? String(revObj.expires_at) : prev.revocation_status.expires_at,
            error: revObj?.error ? String(revObj.error) : (revObj?.verified ? null : tr('providers.revocation_network_warn', 'Verification failed')),
          },
        };
        await refreshProviders();
      }
    } catch (err) {
      const prev = lastProviders || normalizeProvidersPayload({});
      lastProviders = {
        ...prev,
        revocation_status: {
          ...prev.revocation_status,
          verified: false,
          error: err?.message || tr('providers.revocation_network_warn', 'Network unreachable or signature check failed.'),
        },
      };
    } finally {
      verifyBusy = false;
      renderProvidersDrawer();
    }
    return lastProviders;
  }

  function renderCatalog() {
    if (activeTab === 'fingerprint' && !node('gateway-view').hidden) {
      window.AvalonFingerprint?.enter(api, privacyDemo, editor()?.getCachedConfig?.()?.revision, lastStatus?.running);
    }
    if (activeTab === 'groups') window.AvalonRouteGroups?.render({privacyDemo, activeTab});
    window.AvalonRouteGroups?.renderDecisions?.({privacyDemo, activeTab, status: lastStatus});
    window.AvalonGatewayCatalog?.render({
      activeTab, status: lastStatus || normalizeStatus({}), config: editor()?.getCachedConfig?.(),
      privacyDemo, maskValue,
    });
  }

  function renderAll(opts = {}) {
    renderStatusBar();
    renderControlBar();
    renderOfflineCard();
    renderEndpoints();
    renderKpis();
    renderPools();
    syncModelNavigation();
    window.AvalonExtensions?.updateWhale();
    renderCatalog();
    renderPlugins();
    renderRecentCalls();
    renderProvidersDrawer();
    fetchSnippetsIfNeeded().catch(handleAsyncError);

    const ed = editor();
    if (ed) {
      const keysHost = managementHost('keys');
      const privHost = managementHost('privacy');
      if (activeTab === 'keys') {
        if (keysHost && !ed.isEditing(keysHost)) {
          Promise.resolve(ed.renderKeysPanel(keysHost, {routeAliases: getRouteAliases()}, Boolean(opts.skipSubFetch)))
            .catch(handleAsyncError);
        }
      }
      if (activeTab === 'privacy') {
        if (privHost && !ed.isEditing(privHost)) {
          Promise.resolve(ed.renderPrivacySection(privHost, lastStatus || normalizeStatus({}), Boolean(opts.skipSubFetch)))
            .catch(handleAsyncError);
        }
      }
    }
    ensureCountdownTimer();
  }

  function bindEvents() {
    if (bound) return;
    bound = true;
    const current = window.location?.href;
    activeTab = (current && new URL(current).searchParams.get('gatewayTab')) || 'connect';
    node('gw-open-extensions')?.addEventListener('click', () => window.AvalonExtensions?.open('builtin', {rules: true}));

    const ed = editor();
    if (ed && typeof ed.setOnMutated === 'function') {
      ed.setOnMutated(detail => {
        invalidateSnippets();
        window.avalonGateway
          .refresh(typeof generation !== 'undefined' ? generation : 0, detail)
          .catch(handleAsyncError);
      });
    }

    const tabBar = node('gw-tabs');
    if (tabBar) {
      tabBar.addEventListener('click', ev => {
        const btnEl = ev.target.closest('button[data-tab]');
        if (!btnEl) return;
        const targetTab = btnEl.dataset.tab || 'overview';
        if (targetTab !== activeTab) {
          editor()?.closeAllDialogs?.({keepSecret: true});
        }
        setActiveTab(targetTab);
      });
      tabBar.addEventListener('keydown', ev => {
        if (ev.key !== 'ArrowLeft' && ev.key !== 'ArrowRight') return;
        const btns = Array.from(tabBar.querySelectorAll('button[role="tab"]:not([hidden])'));
        if (btns.length < 2) return;
        const idx = btns.indexOf(document.activeElement);
        if (idx < 0) return;
        ev.preventDefault();
        const next = btns[(idx + (ev.key === 'ArrowRight' ? 1 : btns.length - 1)) % btns.length];
        const targetTab = next.dataset.tab || 'overview';
        if (targetTab !== activeTab) {
          editor()?.closeAllDialogs?.({keepSecret: true});
        }
        setActiveTab(targetTab);
        next.focus();
      });
    }

    const refreshBtn = node('gw-refresh');
    if (refreshBtn) {
      refreshBtn.addEventListener('click', () => {
        if (activeTab === 'fingerprint') window.AvalonFingerprint?.refresh();
        invalidateSnippets();
        window.avalonGateway
          .refresh(typeof generation !== 'undefined' ? generation : 0)
          .catch(handleAsyncError);
      });
    }

    const reloadBtn = node('gw-reload');
    if (reloadBtn) reloadBtn.addEventListener('click', doReload);

    const unrestAllBtn = node('gw-unrest-all');
    if (unrestAllBtn) unrestAllBtn.addEventListener('click', () => doUnrest({all: true}, unrestAllBtn));

    const privacyBtn = node('gw-privacy-toggle');
    if (privacyBtn) {
      privacyBtn.addEventListener('click', () => {
        window.AvalonCatalogUI.setPrivacy(!privacyDemo);
      });
    }

    const copyBtn = node('gw-snippet-copy');
    if (copyBtn) {
      copyBtn.disabled = true;
      copyBtn.addEventListener('click', () => {
        if (activeTab !== 'connect' || copyBtn.disabled) return;
        if (!lastSnippets || lastSnippetsKey !== snippetsKey()) {
          invalidateSnippets();
          renderSnippets();
          return;
        }
        const text = node('gw-snippet-code')?.textContent || '';
        copyText(text, copyBtn);
      });
    }

    const filterBar = node('gw-recent-filters');
    if (filterBar) {
      for (const control of filterBar.querySelectorAll('button[data-filter]')) {
        control.addEventListener('click', () => {
          recentFilter = control.dataset.filter || 'all';
          for (const sibling of filterBar.querySelectorAll('button[data-filter]')) {
            sibling.setAttribute('aria-pressed', String(sibling === control));
          }
          renderRecentCalls();
        });
      }
    }

    const verifyBtn = node('gw-providers-verify-btn');
    if (verifyBtn) {
      verifyBtn.addEventListener('click', () => {
        verifyRevocations();
      });
    }

    const cleanBtn = node('gw-providers-clean-btn');
    if (cleanBtn) {
      cleanBtn.addEventListener('click', () => {
        const current = Boolean(lastProviders?.hide_sponsors || lastProviders?.clean_mode_env);
        setHideSponsors(!current);
      });
    }

    window.addEventListener('avalon:locale-changed', () => {
      renderAll();
    });

    window.addEventListener('avalon:clean-mode-changed', ev => {
      if (!ev?.detail || !lastProviders) return;
      const nextHide = typeof ev.detail.hideSponsors === 'boolean' ? ev.detail.hideSponsors : lastProviders.hide_sponsors;
      const nextEnv = typeof ev.detail.cleanModeEnv === 'boolean' ? ev.detail.cleanModeEnv : lastProviders.clean_mode_env;
      if (nextHide !== lastProviders.hide_sponsors || nextEnv !== lastProviders.clean_mode_env) {
        lastProviders = {...lastProviders, hide_sponsors: nextHide, clean_mode_env: nextEnv};
        renderProvidersDrawer();
      }
    });
  }

  async function safeGet(path) {
    try {
      return await api(path);
    } catch (err) {
      if (err.status === 401) throw err;
      return null;
    }
  }


  window.addEventListener('avalon:catalog-privacy', ev => {
    privacyDemo = ev.detail;
    if (privacyDemo) {
      if (lastStatus) lastStatus.group_decisions = null;
      connectAlias = '';
      pendingDeleteRoute = '';
      editor()?.closeAllDialogs?.();
      editor()?.stopPrivacyPolling?.();
      invalidateSnippets();
      window.AvalonGatewayCatalog?.reset();
      window.AvalonRouteGroups?.leave();
      window.AvalonFingerprint?.leave();
    }
    if (!node('gateway-view').hidden && (typeof me === 'undefined' || me)) {
      renderAll({skipSubFetch: privacyDemo});
      if (activeTab === 'activity' && !privacyDemo) {
        window.avalonGateway.refresh(typeof generation !== 'undefined' ? generation : 0).catch(handleAsyncError);
      }
    }
  });

  window.avalonGateway = {
    currentTab: () => activeTab,
    canEnterPrivacy: () => !busyAction && !editor()?.issuingKey?.(),
    leave() {
      ++refreshId;
      editor()?.stopPrivacyPolling?.();
      window.AvalonConnectionPorts?.reset();
      window.AvalonGatewayCatalog?.leave();
      window.AvalonRouteGroups?.leave();
      window.AvalonFingerprint?.leave();
      for (const b of document.querySelectorAll('button[data-gateway-tab]')) b.setAttribute('aria-pressed','false');
    },
    // Accept the first tab click as soon as navigation makes the gateway visible.
    prepareView() {
      bindEvents();
      syncTabVisibility(activeTab);
      renderAll({skipSubFetch: true});
    },

    async refresh(epoch, mutationDetail) {
      bindEvents();
      syncTabVisibility(activeTab);
      const currentRefresh = ++refreshId;

      const ed = editor();
      let configError = '';
      const tasks = [
        api('/gateway/status'),
        safeGet(buildUsageQuery()),
        ed?.loadConfig ? ed.loadConfig(true).catch(err => {
          if (err && err.status === 401) throw err;
          configError = err?.message || '无法读取本机配置，请刷新后重试。';
          return null;
        }) : Promise.resolve(null),
        safeGet('/gateway/providers'),
      ];
      try {
        const [rawStatus, rawUsage, , rawProviders] = await Promise.all(tasks);
        if (currentRefresh !== refreshId || (typeof generation !== 'undefined' && epoch !== generation)) return;
        lastStatus = normalizeStatus(rawStatus);
        if (lastStatus.running) startupFailure = '';
        statusFetchedAt = Date.now();
        lastUsage = normalizeUsage(rawUsage, lastStatus);
        if (rawProviders) {
          lastProviders = normalizeProvidersPayload(rawProviders);
          providersLoadError = '';
        }
        if (typeof statusLine === 'function') {
          if (configError) {
            statusLine('gw-state', configError, true);
          } else if (startupFailure) {
            statusLine('gw-state', startupFailure, true);
          } else if (mutationDetail && mutationDetail.reloadError) {
            statusLine('gw-state', `配置已保存，但网关热重载失败：${mutationDetail.reloadError}`, true);
          } else if (ed?.getCachedConfig?.()?.pending_reload) {
            statusLine('gw-state', ed.getCachedConfig().restart_required
              ? '已保存新的监听地址或端口，重启网关后生效。'
              : '运行中的网关仍在使用旧配置，请在空闲时热重载。', true);
          } else {
            statusLine(
              'gw-state',
              lastStatus.auth_error
                ? '本机模型网关返回认证错误，请核对 RELAYDESK_MODEL_KEY 或重新初始化托管密钥。'
                : '',
              Boolean(lastStatus.auth_error),
            );
          }
        }
        renderAll();
        if (typeof updateDynamicIsland === 'function') updateDynamicIsland();
        return lastStatus;
      } catch (err) {
        if (currentRefresh !== refreshId || (typeof generation !== 'undefined' && epoch !== generation)) return;
        if (err.status === 401) throw err;
        lastStatus = normalizeStatus({configured: false, running: false});
        statusFetchedAt = 0;
        lastUsage = normalizeUsage({}, lastStatus);
        await refreshProviders().catch(() => {});
        if (typeof statusLine === 'function') {
          statusLine(
            'gw-state',
            err.status === 404
              ? '当前运行的中继服务尚未启用模型网关桥接接口，以下为离线配置指引。'
              : (err.message || '读取本地模型网关状态失败'),
            err.status !== 404,
          );
        }
        renderAll({skipSubFetch: true});
        if (typeof updateDynamicIsland === 'function') updateDynamicIsland();
      }
    },

    refreshProviders,
    setHideSponsors,
    verifyRevocations,
    getProvidersSnapshot() {
      return lastProviders;
    },

    openTab(tab, alias = '') {
      bindEvents();
      if (tab === 'connect' && alias) connectAlias = alias;
      if (tab === 'fingerprint') window.AvalonFingerprint?.focus(alias);
      setActiveTab(tab);
      if (tab === 'activity' && alias) window.AvalonRouteGroups?.showDecisions?.(alias);
    },

    getRouteAliases,
    routeChoices,

    getEndpoints() {
      const status = lastStatus || normalizeStatus({});
      return {host: status.host, port: status.port, ...status.endpoints};
    },

    async reloadNow() {
      await api('/gateway/reload', {});
      await this.probeQuiet();
      if (!node('gateway-view')?.hidden) renderAll({skipSubFetch: true});
      if (typeof syncSaberStatus === 'function') syncSaberStatus();
      if (typeof updateDynamicIsland === 'function') updateDynamicIsland();
      return lastStatus;
    },

    async probeQuiet() {
      const session = typeof generation !== 'undefined' ? generation : 0;
      try {
        const rawStatus = await api('/gateway/status');
        if (typeof generation !== 'undefined' && session !== generation) return lastStatus;
        lastStatus = normalizeStatus(rawStatus);
        window.AvalonExtensions?.updateWhale();
        statusFetchedAt = Date.now();
        if (typeof updateDynamicIsland === 'function') updateDynamicIsland();
        return lastStatus;
      } catch {
        return lastStatus;
      }
    },

    countCooling() {
      return countCooling(lastStatus);
    },

    getSnapshot() {
      return lastStatus;
    },

    reset() {
      window.AvalonGatewayCatalog?.reset();
      window.AvalonRouteGroups?.leave();
      window.AvalonConnectionPorts?.reset();
      refreshId++;
      gatewaySession++;
      startupFailure = '';
      lastStatus = null;
      lastUsage = null;
      invalidateSnippets();
      lastProviders = null;
      providersLoadError = '';
      statusFetchedAt = 0;
      privacyDemo = false;
      window.AvalonFingerprint?.leave();
      recentFilter = 'all';
      logFilterAgent = '';
      logFilterAlias = '';
      logFilterModel = '';
      activeTab = 'connect';
      activeSnippetId = 'claude';
      connectAlias = '';
      connectPlatform = DEFAULT_PLATFORM;
      pendingDeleteRoute = '';
      busyAction = false;
      verifyBusy = false;
      prefsBusy = false;
      for (const map of Object.values(maskMaps)) map.clear();
      if (countdownTimer) {
        clearInterval(countdownTimer);
        countdownTimer = null;
      }
      editor()?.reset?.();
      if (typeof statusLine === 'function' && node('gw-state')) statusLine('gw-state', '');
    },
  };
})();
