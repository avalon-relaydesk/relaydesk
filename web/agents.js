'use strict';

/* Avalon Personal & Coding Agent Ecosystem Matrix + Zero-Inbound Edge Relay Console (web/agents.js)
 * Connects to:
 *   GET  /api/agents
 *   POST /api/agents/sync
 *   POST /api/agents/restore
 *   POST /api/agents/rescan
 *   GET  /api/edge/status
 *   GET  /api/gateway/status + /api/gateway/config (verify model previews)
 *
 * Strict CSP compliant: DOM + SVG DOM APIs only. Zero inline styles, zero style attribute mutations,
 * zero raw HTML injection, zero external URLs.
 */
(() => {
  const SVG_NS = 'http://www.w3.org/2000/svg';

  const CATEGORY_LABELS = Object.freeze({
    coding: 'Coding Agent',
    personal: 'Personal Agent',
    cloud: '云端接入',
    bridge: '跨端桥接',
  });

  const IDE_GUIDE_IDS = new Set([
    'cursor', 'windsurf', 'cline', 'roo_code', 'qwen_code', 'trae', 'nanobot', 'zeroclaw',
  ]);

  const IDE_GUIDE_STEPS = Object.freeze({
    cursor: [
      '打开 Cursor Settings → Models → OpenAI API Key 区域。',
      '启用 Override OpenAI Base URL，填入下方 Base URL。',
      '将 API Key 填为在「模型网关 → 密钥与权限」为 Cursor 签发的独立密钥，并添加对应路由别名作为自定义模型。',
    ],
    cline: [
      '打开 VS Code 中 Cline 扩展设置，API Provider 选择 OpenAI Compatible。',
      '将 Base URL 填入下方地址，API Key 填为专属网关密钥。',
      'Model ID 填写所选路由别名即可通过本地模型网关自动容灾与脱敏。',
    ],
    roo_code: [
      '打开 Roo Code 扩展设置，API Provider 选择 OpenAI Compatible。',
      '填入下方 Base URL、专属网关 API Key 与所选路由别名。',
      'MCP 服务器由上方「MCP 原子同步」单独写入 mcp.json，互不干扰。',
    ],
    windsurf: [
      '打开 Windsurf Settings → Custom Provider / OpenAI Compatible 模型设置。',
      '填入下方 Base URL、专属网关 API Key 与所选路由别名。',
      'Cascade MCP 工具通过上方「MCP 原子同步」写入 mcp_config.json。',
    ],
  });

  let lastAgents = null;
  let lastEdge = null;
  let listing = null;
  let previewTarget = null;
  let previewRequest = 0;
  const privacy = () => Boolean(window.AvalonCatalogUI?.isPrivate());
  const target = () => !privacy() && previewTarget?.epoch === generation ? previewTarget : null;
  let activeCategory = 'all'; // 'all' | 'coding' | 'personal' | 'bridge' | 'installed'
  let previewAgentId = '';
  let previewAgentObj = null;
  let previewMode = 'both';
  let previewPort = 0;
  let customPort = false;
  let previewAlias = '';
  let previewResult = null;
  let previewBannerMessage = '';
  let pendingRestoreAgentId = '';
  let syncBusy = false;
  let bound = false;

  function node(id) {
    return document.getElementById(id);
  }

  function make(tag, text = '', cls = '') {
    const el = document.createElement(tag);
    if (text !== undefined && text !== null && text !== '') el.textContent = text;
    if (cls) el.className = cls;
    return el;
  }

  function btn(text, onClick, cls = '') {
    const el = make('button', text, cls);
    el.type = 'button';
    if (typeof onClick === 'function') el.addEventListener('click', onClick);
    return el;
  }

  function svgEl(tag, attrs = {}) {
    const el = document.createElementNS(SVG_NS, tag);
    for (const [k, v] of Object.entries(attrs)) {
      if (v !== undefined && v !== null) el.setAttribute(k, String(v));
    }
    return el;
  }

  async function copyText(text, okMsg, feedbackBtn) {
    if (!text) return;
    try {
      if (typeof copyTextSafe === 'function') {
        await copyTextSafe(text);
      } else {
        await navigator.clipboard.writeText(text);
      }
      if (feedbackBtn) {
        const old = feedbackBtn.textContent;
        feedbackBtn.textContent = '已复制';
        setTimeout(() => { feedbackBtn.textContent = old; }, 1600);
      }
      if (typeof statusLine === 'function') statusLine('agents-state', okMsg || '已复制到剪贴板。');
      if (typeof notice === 'function') notice(okMsg || '已复制到剪贴板');
    } catch {
      const area = document.createElement('textarea');
      area.value = text;
      area.className = 'sr-copy-buffer';
      document.body.append(area);
      area.select();
      try { document.execCommand('copy'); } catch { /* ignore */ }
      area.value = '';
      area.remove();
      if (typeof statusLine === 'function') statusLine('agents-state', okMsg || '已尝试复制配置片段。');
    }
  }

  function navigateToGateway(tab = '') {
    const dlg = node('agent-sync-dialog');
    if (dlg?.open) dlg.close();
    if (typeof setView === 'function') {
      setView('gateway');
    } else {
      const gwNav = node('gateway-nav');
      if (gwNav) gwNav.click();
    }
    if (tab && window.avalonGateway?.openTab) {
      window.avalonGateway.openTab(tab);
    }
  }

  async function resolveGatewayContext() {
    if (!window.avalonGateway?.routeChoices) return {error: '当前未启用模型网关。'};
    try {
      const [snap, cfg] = await Promise.all([api('/gateway/status'), api('/gateway/config')]);
      if (!cfg?.routes || !snap?.port || snap.auth_error) return {error: '无法核实网关状态，请检查配置后重试。'};
      const host = snap.host || '127.0.0.1';
      return {
        running: !!snap.running,
        port: Number(snap.port),
        clientHost: host === '0.0.0.0' || host === '::' ? '127.0.0.1' : host,
        choices: window.avalonGateway.routeChoices(cfg, snap),
        error: cfg.pending_reload ? '网关配置尚未生效，请重新加载或重启网关后再预览。' : '',
      };
    } catch {
      return {error: '未能读取最新网关配置，请稍后重试。'};
    }
  }

  function clearPreview() {
    ++previewRequest;
    syncBusy = false;
    previewResult = previewAgentObj = null;
    previewPort = 0;
    customPort = false;
    previewAgentId = previewAlias = previewBannerMessage = pendingRestoreAgentId = '';
    node('agents-sync-preview')?.replaceChildren();
  }

  function isGuideAgent(agentOrResult) {
    const mode = agentOrResult?.gateway_sync_mode;
    if (mode === 'gateway_guide') return true;
    if (mode === 'file_sync' || mode === 'none') return false;
    const guideMode = agentOrResult?.gateway_guide?.mode;
    if (guideMode === 'gateway_guide') return true;
    if (guideMode === 'file_sync' || guideMode === 'none') return false;
    const id = agentOrResult?.agent_id || agentOrResult?.id || '';
    return IDE_GUIDE_IDS.has(id);
  }

  function buildEdgeTopologySvg(edge) {
    const connected = Boolean(edge?.connected);
    const configured = Boolean(edge?.configured);
    const svg = svgEl('svg', {
      viewBox: '0 0 680 126',
      class: 'edge-topo-svg',
      role: 'img',
      'aria-label': 'Avalon 零公网入站端口出站边缘拓扑示意图',
    });

    svg.append(
      svgEl('rect', {x: 12, y: 20, width: 196, height: 86, rx: 14, class: 'topo-box is-local'}),
      svgEl('circle', {cx: 34, cy: 44, r: 6, class: 'topo-dot is-live'}),
    );
    const t1 = svgEl('text', {x: 48, y: 48, class: 'topo-title'});
    t1.textContent = '本机 Avalon 节点';
    const t1s = svgEl('text', {x: 28, y: 70, class: 'topo-sub'});
    t1s.textContent = '127.0.0.1 · 0 公网入站端口';
    const t1b = svgEl('text', {x: 28, y: 90, class: 'topo-tag'});
    t1b.textContent = 'MCP / 模型网关 / 实名账本';
    svg.append(t1, t1s, t1b);

    svg.append(
      svgEl('line', {
        x1: 208,
        y1: 63,
        x2: 268,
        y2: 63,
        class: 'topo-link ' + (connected ? 'is-live' : configured ? 'is-ready' : 'is-idle'),
      }),
      svgEl('polygon', {
        points: '266,57 278,63 266,69',
        class: 'topo-arrow ' + (connected ? 'is-live' : configured ? 'is-ready' : 'is-idle'),
      }),
    );
    const m1 = svgEl('text', {x: 242, y: 50, 'text-anchor': 'middle', class: 'topo-edge-label'});
    m1.textContent = '纯出站轮询';
    svg.append(m1);

    svg.append(
      svgEl('rect', {x: 278, y: 20, width: 184, height: 86, rx: 14, class: 'topo-box ' + (connected ? 'is-live' : 'is-edge')}),
      svgEl('circle', {cx: 298, cy: 44, r: 6, class: 'topo-dot ' + (connected ? 'is-live' : configured ? 'is-warn' : 'is-off')}),
    );
    const t2 = svgEl('text', {x: 312, y: 48, class: 'topo-title'});
    t2.textContent = '云端 Edge Relay';
    const t2s = svgEl('text', {x: 294, y: 70, class: 'topo-sub'});
    t2s.textContent = connected ? '出站隧道已连通' : configured ? '已配置待启动客户端' : '可选自托管（当前本地）';
    const t2b = svgEl('text', {x: 294, y: 90, class: 'topo-tag'});
    t2b.textContent = 'OAuth 2.1 · HMAC 验签';
    svg.append(t2, t2s, t2b);

    svg.append(
      svgEl('line', {
        x1: 462,
        y1: 63,
        x2: 506,
        y2: 63,
        class: 'topo-link ' + (connected ? 'is-live' : 'is-idle'),
      }),
    );

    svg.append(
      svgEl('rect', {x: 506, y: 20, width: 162, height: 86, rx: 14, class: 'topo-box is-remote'}),
    );
    const t3 = svgEl('text', {x: 522, y: 48, class: 'topo-title'});
    t3.textContent = '远端生态与桥接';
    const t3s = svgEl('text', {x: 522, y: 70, class: 'topo-sub'});
    t3s.textContent = 'Meta Muse / 手机 / 飞书';
    const t3b = svgEl('text', {x: 522, y: 90, class: 'topo-tag'});
    t3b.textContent = 'Email · Instinct · Windows';
    svg.append(t3, t3s, t3b);

    return svg;
  }

  function renderEdgeStatus(edge) {
    const host = node('agents-edge-card');
    if (!host) return;
    const e = edge || {
      configured: false,
      connected: false,
      mode: 'local-only',
      inbound_ports: 0,
      active_tunnels: 0,
      allowed_tools: [],
      note: '纯本地安全模式（零公网入站端口）。',
    };

    const head = make('div', '', 'edge-card-head');
    const titleGroup = make('div', '', 'edge-card-title');
    titleGroup.append(
      make('strong', '零入站端口出站边缘拓扑 (Zero-Inbound Edge Relay)'),
      make('span', e.mode === 'edge-outbound' ? '出站边缘模式' : '纯本地安全模式', 'pill ' + (e.connected ? 'status-succeeded' : 'allow-cat-pill')),
      make('span', `公网入站端口: ${e.inbound_ports ?? 0}`, 'pill edge-zero-pill'),
    );
    const metaRight = make('span', `活跃隧道: ${e.active_tunnels ?? 0}` + (e.node_id ? ` · 节点 ${e.node_id}` : ''), 'muted edge-meta-right');
    head.append(titleGroup, metaRight);

    const note = make('p', e.note || '', 'edge-note');
    const toolsRow = make('div', '', 'edge-tools-row');
    if (Array.isArray(e.allowed_tools) && e.allowed_tools.length) {
      toolsRow.append(make('span', '远端白名单工具：', 'muted'));
      for (const t of e.allowed_tools) {
        toolsRow.append(make('span', t, 'pill gw-stat-chip'));
      }
    }

    const edgeSummary = node('agents-edge-summary');
    if (edgeSummary) {
      const modeText = e.connected ? '出站隧道已连通' : e.mode === 'edge-outbound' ? '出站边缘已配置' : '纯本地安全模式';
      edgeSummary.textContent = `零入站边缘中继 · ${modeText} · ${e.inbound_ports ?? 0} 公网入站`;
    }

    host.replaceChildren(head, buildEdgeTopologySvg(e), note, toolsRow);
  }

  function ensureHeaderGatewayLink() {
    if (node('agents-goto-gateway')) return;
    const refreshBtn = node('agents-refresh');
    if (!refreshBtn || !refreshBtn.parentElement) return;
    const gotoBtn = btn('前往模型网关配置', () => navigateToGateway('overview'), 'quiet');
    gotoBtn.id = 'agents-goto-gateway';
    refreshBtn.parentElement.insertBefore(gotoBtn, refreshBtn);
  }

  function renderSummary(data) {
    ensureHeaderGatewayLink();
    const host = node('agents-kpis');
    if (!host) return;
    const list = Array.isArray(data?.agents) ? data.agents : [];
    const s = data?.summary || {};
    const installed = s.installed ?? list.filter(a => a.installed).length;
    const localBins = s.local_binaries ?? list.filter(a => a.binary_found).length;
    const mcpReady = list.filter(a => a.mcp_configured).length;
    const gwReady = list.filter(a => a.gateway_configured).length;

    const cards = [
      {label: '生态适配器总数', value: String(s.total ?? list.length), sub: '覆盖 Coding / Personal / Bridge', tone: 'blue'},
      {label: '本机已检出', value: String(installed), sub: `含 ${localBins} 个命令行程序`, tone: 'emerald'},
      {label: 'MCP 配置记录', value: String(mcpReady), sub: '配置记录无法确认客户端在线', tone: 'violet'},
      {label: '模型网关配置记录', value: String(gwReady), sub: '服务状态需单独核对', tone: 'gold', verify: true},
    ];

    host.replaceChildren(...cards.map(c => {
      const card = make('div', '', 'gw-kpi-card tone-' + c.tone);
      card.append(
        make('span', c.label, 'gw-kpi-label'),
        make('strong', c.value, 'gw-kpi-value'),
        make('span', c.sub, 'gw-kpi-sub'),
      );
      if (c.verify && window.AvalonLinkStatus?.allowed?.() && !privacy()) {
        const check = btn('查看互联状态', () => {
          if (check.isConnected && !privacy() && window.AvalonLinkStatus?.allowed?.()) setView('connections');
        }, 'quiet');
        check.id = 'agents-check-services';
        card.append(check);
      }
      return card;
    }));
  }

  // A completed file operation and the follow-up inventory have separate results.
  // Never block the next preview or overwrite a newer selection with a slow read.
  async function refreshAfterChange(message, epoch) {
    const request = previewRequest;
    const previous = lastAgents;
    const current = () => epoch === generation && request === previewRequest &&
      previous === lastAgents && !privacy() && !node('agents-view')?.hidden;
    try {
      const refreshed = await api('/agents', undefined, undefined, AbortSignal.timeout(60000));
      if (!current()) return;
      renderSummary(refreshed);
      renderAgentsGrid(refreshed);
      lastAgents = refreshed;
    } catch {
      if (!current()) return;
      const warning = message + ' Agent 列表刷新失败，可稍后刷新。';
      statusLine('agents-state', warning, true);
      if (node('agent-sync-dialog')?.open) {
        const banner = make('p', warning, 'state-note');
        banner.setAttribute('role', 'status');
        node('agents-sync-preview')?.prepend(banner);
      }
    }
  }

  async function doRestoreAgent(agentId, agentName, triggerBtn) {
    if (privacy()) return;
    const epoch = generation;
    if (triggerBtn) triggerBtn.disabled = true;
    statusLine('agents-state', `正在从备份恢复 ${agentName || agentId} 原始配置…`);
    try {
      const res = await api('/agents/restore', {agent_id: agentId});
      if (epoch !== generation || privacy()) return;
      pendingRestoreAgentId = '';
      const msg = res.message
        || (res.status === 'removed_created'
          ? `已清理 Avalon 新建的 ${res.config_path_display || ''} 配置文件。`
          : `已成功恢复 ${agentName || agentId} 的备份配置（${res.config_path_display || ''}）。`);
      statusLine('agents-state', msg);
      if (typeof notice === 'function') notice('已恢复 Agent 原始配置');
      if (previewAgentId === agentId && node('agent-sync-dialog')?.open) {
        previewBannerMessage = msg;
        await runSync(agentId, previewMode, true, {preserveStatusMessage: msg});
      }
      if (epoch === generation && !privacy()) void refreshAfterChange(msg, epoch);
    } catch (err) {
      if (epoch !== generation || privacy()) return;
      statusLine(
        'agents-state',
        err.status === 404
          ? `${agentName || agentId} 当前没有可回滚的 .avalon-backup 备份文件。`
          : (err.message || '恢复备份失败'),
        true,
      );
    } finally {
      if (triggerBtn) triggerBtn.disabled = false;
    }
  }

  function mcpNotice(info) {
    if (!info?.url) return '暂时无法核实 MCP 地址，请检查本机服务。';
    if (info.source === 'mcp_service') return 'HTTP MCP · 启动参数中的地址，尚未核对服务。' + info.url;
    const source = info.source === 'mcp_disabled' ? '本次启动未启用 HTTP MCP。' : '中继没有提供 HTTP MCP 启动参数。';
    return source + '候选地址 ' + info.url + '，请确认运行 Avalon 的电脑已在该地址启动独立服务。';
  }

  function renderAgentsGrid(data) {
    const host = node('agents-grid');
    const countNode = node('agents-count-badge');
    if (!host) return;
    const all = Array.isArray(data?.agents) ? data.agents : [];
    const filtered = all.filter(a => {
      if (activeCategory === 'installed') return Boolean(a.installed);
      if (activeCategory === 'bridge') return a.category === 'bridge' || a.category === 'cloud';
      if (activeCategory === 'coding' || activeCategory === 'personal') return a.category === activeCategory;
      return true;
    });

    if (countNode) countNode.textContent = `${filtered.length} / ${all.length}`;

    if (!filtered.length) {
      host.replaceChildren(make('div', '当前分类下暂无匹配的 Agent。', 'gw-empty-box muted'));
      return;
    }

    host.replaceChildren(...filtered.map(ag => {
      const guideOnlyGw = isGuideAgent(ag);
      const row = make('article', '', 'agent-row' + (ag.installed ? ' is-installed' : ' is-missing'));

      const bar = make('div', '', 'agent-row-bar');

      const identity = make('div', '', 'agent-row-id');
      const dot = make('span', '', 'agent-status-dot ' + (ag.installed ? 'is-live' : 'is-off'));
      dot.setAttribute('aria-hidden', 'true');
      const nameWrap = make('div', '', 'agent-row-names');
      const nameTop = make('div', '', 'agent-row-name-line');
      nameTop.append(
        make('strong', ag.name || ag.id),
        make('span', CATEGORY_LABELS[ag.category] || ag.category || 'Agent', 'pill allow-cat-pill'),
      );
      if (ag.has_backup) {
        nameTop.append(make('span', '可回滚备份', 'pill gw-stat-chip'));
      }
      const verText = ag.installed ? (ag.version || '已检出') : '未检出';
      nameWrap.append(nameTop, make('span', verText, 'agent-ver ' + (ag.installed ? 'is-ready' : 'muted')));
      identity.append(dot, nameWrap);

      const caps = make('div', '', 'agent-caps agent-row-caps');
      if (ag.mcp_supported) {
        caps.append(make('span', ag.mcp_configured ? '检测到 MCP 配置' : 'MCP 同步', 'pill ' + (ag.mcp_configured ? 'cap-active' : 'cap-ready')));
      }
      if (ag.gateway_supported) {
        const gwLabel = guideOnlyGw
          ? '模型网关指引'
          : (ag.gateway_configured ? '检测到网关配置' : '模型网关');
        caps.append(make('span', gwLabel, 'pill ' + (ag.gateway_configured ? 'cap-active' : 'cap-ready')));
      }
      if (ag.roundtable_supported) {
        caps.append(make('span', '圆桌', 'pill cap-rt'));
      }

      const actions = make('div', '', 'agent-row-actions');
      const previewBtn = btn(guideOnlyGw ? '同步与接入指引' : '同步预览', () => openSyncPreview(ag), 'agent-sync-btn');

      const moreOpen = pendingRestoreAgentId === ag.id;
      const morePanel = make('div', '', 'agent-row-extra');
      morePanel.hidden = !moreOpen;
      const cfgPath = make('div', '', 'agent-cfg-path');
      cfgPath.append(make('span', '配置路径：', 'muted'), make('code', ag.config_path_display || 'internal'));
      morePanel.append(cfgPath);
      if (ag.notes || ag.note || ag.description) {
        morePanel.append(make('p', ag.notes || ag.note || ag.description, 'agent-row-note muted'));
      }
      if (guideOnlyGw) {
        morePanel.append(make(
          'p',
          ag.id === 'antigravity' ? 'MCP 同步只更新 MCP 配置。模型网关参数通过环境变量设置。'
            : 'MCP 同步只更新 MCP 配置。模型网关参数请在客户端设置中填写。',
          'agent-row-note muted',
        ));
      }

      const extraBtns = make('div', '', 'agent-extra-actions');
      if (ag.mcp_snippet) {
        const info = data?.mcp_connection;
        const label = info?.source === 'mcp_service' ? 'MCP 配置' : 'MCP 候选配置';
        morePanel.append(make('p', mcpNotice(info), 'agent-row-note muted'));
        const copyMcp = btn('复制 ' + label, () => copyText(ag.mcp_snippet, '已复制 ' + ag.name + ' 的 ' + label + '。', copyMcp), 'quiet');
        extraBtns.append(copyMcp);
      }
      if (ag.gateway_snippet && !target()) {
        const copyGw = btn(
          guideOnlyGw ? '复制模型网关参数' : '复制模型网关配置',
          () => copyText(ag.gateway_snippet, `已复制 ${ag.name} 的模型网关配置。`, copyGw),
          'quiet',
        );
        extraBtns.append(copyGw);
      }
      if (ag.gateway_supported) {
        extraBtns.append(btn('前往模型网关配置', () => navigateToGateway('overview'), 'quiet'));
      }
      if (ag.sync_supported && ag.config_path_display && ag.config_path_display !== 'internal') {
        if (pendingRestoreAgentId === ag.id) {
          const okRestore = btn('确认恢复备份', () => doRestoreAgent(ag.id, ag.name, okRestore), 'danger');
          const cancelRestore = btn('取消', () => {
            pendingRestoreAgentId = '';
            renderAgentsGrid(data);
          }, 'quiet');
          extraBtns.append(okRestore, cancelRestore);
        } else {
          const restoreBtn = btn('恢复备份', () => {
            pendingRestoreAgentId = ag.id;
            renderAgentsGrid(data);
          }, ag.has_backup ? 'danger-outline' : 'quiet');
          restoreBtn.title = ag.has_backup ? '恢复同步前保留的 .avalon-backup 备份' : '如曾通过 Avalon 同步，可从此恢复备份';
          extraBtns.append(restoreBtn);
        }
      }
      if (extraBtns.childElementCount) morePanel.append(extraBtns);

      const toggleBtn = btn(moreOpen ? '收起' : '详情', () => {
        const open = morePanel.hidden;
        morePanel.hidden = !open;
        toggleBtn.setAttribute('aria-expanded', String(open));
        toggleBtn.textContent = open ? '收起' : '详情';
      }, 'quiet agent-more-btn');
      toggleBtn.setAttribute('aria-expanded', String(moreOpen));

      actions.append(previewBtn, toggleBtn);
      bar.append(identity, caps, actions);
      row.append(bar, morePanel);
      return row;
    }));
  }

  async function runSync(agentId, mode, dryRun, opts = {}) {
    if (syncBusy || privacy() || node('agents-view')?.hidden || !agentId) return false;
    if (!dryRun && (!previewResult?.dry_run || previewMode !== mode || agentId !== previewAgentId)) return false;
    const endpoint = !dryRun && mode !== 'gateway' && previewResult?.mcp_connection;
    const revision = !dryRun && previewResult?.config_revision;
    if (endpoint && endpoint.status === 'candidate' && !node('agent-mcp-confirm')?.checked) return false;
    const request = ++previewRequest, epoch = generation;
    const current = () => request === previewRequest && generation === epoch && !privacy() && !node('agents-view')?.hidden;
    syncBusy = true;
    const preserveNotice = String(opts.preserveStatusMessage || '');
    previewBannerMessage = preserveNotice;
    previewResult = null;
    previewMode = mode;
    const box = node('agents-sync-preview');
    box?.replaceChildren(make('p', dryRun ? '正在生成预览…' : '正在核对配置…', 'muted'));

    try {
      const gwCtx = mode === 'mcp' ? {} : await resolveGatewayContext();
      if (!current()) return false;
      if (mode !== 'mcp') {
        if (!previewAlias && dryRun) {
          for (const [alias, issue] of gwCtx.choices || []) {
            if (!issue) { previewAlias = alias; break; }
          }
        }
        const issue = gwCtx.choices?.get(previewAlias) ?? '已不可用';
        const portChanged = !dryRun && !customPort && previewPort !== gwCtx.port;
        const problem = gwCtx.error || (portChanged ? '网关端口已变更，请重新核对预览。'
          : !previewAlias ? '暂无可用模型路由。'
          : issue ? '所选路由 ' + previewAlias + ' ' + issue + '，请检查配置或手动选择其他路由。' : '');
        if (problem) {
          if (opts.allowMcp && !previewAlias && dryRun) {
            mode = previewMode = 'mcp';
            previewBannerMessage = problem + ' 当前仅预览 MCP。';
          } else {
            renderSyncPreview(gwCtx, problem);
            statusLine('agents-state', problem, true);
            return false;
          }
        }
        if (!customPort) previewPort = gwCtx.port;
      }

      if (!preserveNotice) {
        statusLine('agents-state', dryRun ? `正在为 ${agentId} 生成预览…` : `正在原子写入 ${agentId} 配置（自动备份）…`);
      }
      const res = await api('/agents/sync', {
        agent_id: agentId,
        mode,
        dry_run: dryRun,
        ...(revision ? {expected_revision: revision} : {}),
        ...(endpoint ? {expected_mcp_url: endpoint.url} : {}),
        ...(mode === 'mcp' ? {} : {gateway_port: previewPort, alias: previewAlias, model: previewAlias}),
      });
      if (!current()) return false;
      if (mode !== 'mcp' && (res.alias !== previewAlias || (res.gateway_guide?.model && res.gateway_guide.model !== previewAlias))) {
        throw new Error('返回的路由与所选别名不一致，请重新预览。');
      }
      previewAgentId = agentId;
      previewMode = res.mode || mode;
      previewResult = res;
      renderSyncPreview(gwCtx);
      if (preserveNotice) {
        statusLine('agents-state', preserveNotice);
      } else if (!dryRun && res.applied) {
        const saved = '已写入 ' + res.name + ' 配置（' + res.config_path_display + '）。';
        statusLine('agents-state', saved);
        void refreshAfterChange(saved, epoch);
      } else if (!dryRun && !res.changed) {
        statusLine('agents-state', `${res.name} 配置已是最新，无需重复写入。`);
      } else {
        statusLine('agents-state', `已完成 ${res.name} Dry-Run 预览（未改动本机文件）。`);
      }
      return true;
    } catch (err) {
      if (current()) {
        const msg = err.message || '生成同步预览失败';
        box?.replaceChildren(make('p', msg, 'state-note error'));
        statusLine('agents-state', msg, true);
      }
      return false;
    } finally {
      if (request === previewRequest) {
        syncBusy = false;
        const apply = box?.querySelector('.agent-apply-btn');
        if (apply) apply.disabled = Boolean(node('agent-mcp-confirm') && !node('agent-mcp-confirm').checked);
      }
    }
  }

  async function openSyncPreview(agent) {
    if (syncBusy || privacy()) return;
    const selected = target();
    const mode = selected?.mode || (agent.gateway_supported === false && agent.mcp_supported ? 'mcp' : 'both');
    if (mode === 'mcp' && !agent.mcp_supported) return statusLine('agents-state', '该 Agent 不支持 MCP，请选择支持 MCP 的客户端。', true);
    if (selected?.alias && !agent.gateway_supported) return statusLine('agents-state', '该 Agent 不支持模型网关，请选择其他客户端。', true);
    previewAgentId = agent.id;
    previewAgentObj = agent;
    previewMode = mode;
    previewPort = 0;
    customPort = false;
    previewAlias = selected?.alias || '';
    previewBannerMessage = '';
    pendingRestoreAgentId = '';
    await runSync(agent.id, mode, true, {allowMcp: !selected && agent.mcp_supported});
  }

  function buildGatewayGuideCard(r, gwCtx) {
    const g = r.gateway_guide && typeof r.gateway_guide === 'object' ? r.gateway_guide : {};
    const baseUrl = g.base_url || `http://${gwCtx.clientHost}:${previewPort}/v1`;
    const modelName = g.model || previewAlias;
    const keyHint = g.api_key_hint || `使用在「模型网关 → 密钥与权限」为 ${r.name || r.agent_id} 签发的独立密钥（或环境变量 ${g.api_key_env || 'RELAYDESK_MODEL_KEY'}）`;
    const steps = Array.isArray(g.steps) && g.steps.length
      ? g.steps
      : (IDE_GUIDE_STEPS[r.agent_id] || [
        `在 ${r.name || r.agent_id} 的模型/Provider 设置中选择 OpenAI Compatible。`,
        '复制下方 Base URL、路由别名并填入独立受限网关密钥。',
      ]);

    const card = make('section', '', 'agent-gateway-guide');
    const head = make('div', '', 'gw-pool-head');
    const titleGroup = make('div', '', 'gw-pool-title-group');
    titleGroup.append(
      make('strong', g.title || `${r.name || r.agent_id} · LLM 模型网关接入指引`),
      make('span', r.agent_id === 'antigravity' ? '模型参数通过环境变量设置' : '模型参数需手动设置', 'pill status-succeeded'),
    );
    const issueKeyBtn = btn('去签发独立密钥', () => navigateToGateway('keys'), 'quiet');
    head.append(titleGroup, issueKeyBtn);
    card.append(head);

    const rows = [
      {label: 'Base URL', value: baseUrl, copyable: true},
      {label: '路由别名 (Model)', value: modelName, copyable: true},
      {label: 'API Key 说明', value: keyHint, copyable: false},
    ];
    const grid = make('div', '', 'agent-guide-params');
    for (const item of rows) {
      const line = make('div', '', 'agent-guide-row');
      line.append(make('span', item.label, 'muted agent-guide-label'));
      line.append(make('code', item.value, 'agent-guide-val'));
      if (item.copyable) {
        const cp = btn('复制', () => copyText(item.value, `已复制 ${item.label}。`, cp), 'quiet');
        line.append(cp);
      }
      grid.append(line);
    }
    card.append(grid);

    if (steps.length) {
      const ol = make('ol', '', 'agent-guide-steps');
      for (const s of steps) ol.append(make('li', String(s)));
      card.append(ol);
    }
    return card;
  }

  function renderSyncPreview(gwCtx, problem = '') {
    const box = node('agents-sync-preview');
    const dlg = node('agent-sync-dialog');
    const titleEl = node('agent-sync-title');
    if (!box) return;
    const r = previewResult || previewAgentObj;
    if (!r) return;
    const ideGuideMode = r.gateway_sync_mode !== undefined
      ? isGuideAgent(r)
      : (isGuideAgent(r) || isGuideAgent(previewAgentObj));

    if (titleEl) {
      titleEl.textContent = ideGuideMode
        ? `MCP 同步与模型网关接入 · ${r.name || r.agent_id}`
        : `配置同步预览 · ${r.name || r.agent_id}`;
    }

    const bodyNodes = [];

    if (previewBannerMessage) {
      const banner = make('p', previewBannerMessage, 'state-note');
      banner.setAttribute('role', 'status');
      bodyNodes.push(banner);
    }

    // 1. Live Gateway Linkage Controls (Real-time Port + Route Alias Selector)
    const linkBar = make('section', '', 'agent-sync-controls');
    const linkStatus = make('div', '', 'gw-pool-title-group');
    linkStatus.append(
      make(
        'span',
        !gwCtx.port ? '网关状态未知' : gwCtx.running ? `模型网关运行中 · :${gwCtx.port}` : `模型网关待启动 · :${gwCtx.port}`,
        'pill gw-live-pill ' + (gwCtx.running ? 'is-live' : 'is-offline'),
      ),
      make('span', ideGuideMode ? 'IDE 模式：MCP 写入文件 + 网关参数指引' : 'CLI 模式：支持原子同步', 'pill gw-stat-chip'),
    );

    const pickers = make('div', '', 'rt-config-grid agent-sync-pickers');
    const portLb = make('label', '客户端接入端口');
    const portIn = make('input');
    portIn.type = 'number';
    portIn.min = '1';
    portIn.max = '65535';
    portIn.value = String(previewPort || gwCtx.port || '');
    portIn.disabled = !!problem;
    portIn.addEventListener('change', () => {
      const nextP = Number(portIn.value);
      if (Number.isInteger(nextP) && nextP >= 1 && nextP <= 65535) {
        previewPort = nextP;
        customPort = nextP !== gwCtx.port;
        runSync(previewAgentId, previewMode, true);
      } else portIn.value = String(previewPort || gwCtx.port);
    });
    portLb.append(portIn);

    const aliasLb = make('label', '目标模型路由别名');
    const aliasSel = make('select');
    aliasSel.id = 'agent-sync-alias';
    const choices = new Map(gwCtx.choices);
    if (previewAlias && !choices.has(previewAlias)) choices.set(previewAlias, gwCtx.error ? '未核实' : '已不可用');
    for (const [al, issue] of choices) {
      const option = new Option(issue ? al + ' · ' + issue : al, al);
      option.disabled = !!issue;
      aliasSel.append(option);
    }
    aliasSel.value = previewAlias;
    aliasSel.disabled = !!gwCtx.error || !previewAlias;
    aliasSel.addEventListener('change', () => {
      if (syncBusy || choices.get(aliasSel.value) !== '') return;
      previewAlias = aliasSel.value;
      previewTarget = {epoch: generation, alias: previewAlias, mode: previewMode};
      runSync(previewAgentId, previewMode, true);
    });
    aliasLb.append(aliasSel);
    pickers.append(portLb, aliasLb);

    linkBar.append(linkStatus, pickers);
    if (previewMode !== 'mcp') bodyNodes.push(linkBar);

    // 2. Target path & mode switcher
    const pathLine = make('div', '', 'agent-cfg-path');
    pathLine.append(
      make('span', ideGuideMode ? 'MCP 目标路径：' : '目标路径：', 'muted'),
      make('code', r.config_path_display || 'internal'),
    );
    if (r.backup_display || r.has_backup) {
      pathLine.append(make('span', '已存在可回滚备份', 'pill status-succeeded'));
    }

    const modeBar = make('div', '', 'segmented agent-mode-bar');
    const modeItems = ideGuideMode
      ? [['both', 'MCP 同步 + 网关指引'], ['mcp', '仅 MCP 原子同步'], ['gateway', '仅模型网关指引']]
      : [['both', 'MCP + 模型网关'], ['mcp', '仅 MCP'], ['gateway', '仅模型网关']];
    for (const [mKey, mLabel] of modeItems) {
      if ((mKey === 'mcp' && !previewAgentObj?.mcp_supported) ||
          (mKey !== 'mcp' && !previewAgentObj?.gateway_supported)) continue;
      const b = btn(mLabel, () => runSync(previewAgentId, mKey, true));
      b.setAttribute('aria-pressed', String(previewMode === mKey));
      modeBar.append(b);
    }
    if (problem) {
      const alert = make('p', problem, 'state-note error');
      alert.setAttribute('role', 'alert');
      box.replaceChildren(...bodyNodes, alert, modeBar, btn('重新核对', () => runSync(previewAgentId, previewMode, true), 'quiet'));
      if (dlg && !dlg.open) dlg.showModal();
      return;
    }
    bodyNodes.push(pathLine, modeBar);
    if (previewMode !== 'gateway' && (r.mcp_snippet || previewAgentObj?.mcp_supported)) {
      const info = make('p', mcpNotice(r.mcp_connection), 'handoff-ctx-note');
      info.id = 'agent-mcp-address';
      bodyNodes.push(info);
    }

    // 3. Warnings
    if (Array.isArray(r.warnings) && r.warnings.length) {
      for (const w of r.warnings) bodyNodes.push(make('p', w, 'handoff-ctx-note'));
    }

    // 4. Dedicated IDE LLM Model Gateway Guide Card (clearly separated from mcp.json)
    if (ideGuideMode && previewMode !== 'mcp') {
      bodyNodes.push(buildGatewayGuideCard(r, gwCtx));
    }

    // 5. Dry-Run Diff (for MCP or file-syncable CLI agents)
    if (!(ideGuideMode && previewMode === 'gateway')) {
      if (r.diff) {
        const scope = ideGuideMode ? 'MCP 配置' : '配置';
        const diffTitle = make('p', scope + (r.applied ? '已写入' : '预览，尚未写入') + ' · 仅显示 Avalon 管理的字段', 'muted');
        const pre = make('pre', '', 'gw-snippet-pre');
        pre.append(make('code', r.diff));
        bodyNodes.push(diffTitle, pre);
      } else {
        bodyNodes.push(make(
          'p',
          r.changed === false
            ? (ideGuideMode ? '当前 MCP 配置已是最新，无需重复写入。' : '当前配置已与目标段一致（或为桥接适配器，可复制下方片段）。')
            : '暂无文件文本差异。',
          'muted',
        ));
      }
    }

    // 6. Snippets
    if (r.mcp_snippet && previewMode !== 'gateway') {
      const mcpHead = make('div', '', 'gw-step-head');
      const cpBtn = btn('复制 MCP', () => copyText(r.mcp_snippet, '已复制 MCP 接入片段。', cpBtn), 'quiet');
      mcpHead.append(make('strong', 'MCP 接入片段'), cpBtn);
      const pre = make('pre', '', 'gw-snippet-pre');
      pre.append(make('code', r.mcp_snippet));
      bodyNodes.push(mcpHead, pre);
    }

    if (r.gateway_snippet && previewMode !== 'mcp' && !ideGuideMode) {
      const gwHead = make('div', '', 'gw-step-head');
      const cpBtn = btn('复制模型网关配置', () => copyText(r.gateway_snippet, '已复制模型网关配置片段。', cpBtn), 'quiet');
      gwHead.append(make('strong', '模型网关配置片段'), cpBtn);
      const pre = make('pre', '', 'gw-snippet-pre');
      pre.append(make('code', r.gateway_snippet));
      bodyNodes.push(gwHead, pre);
    }

    // 7. Apply / Restore / Goto Gateway Action Row
    const actionRow = make('div', '', 'compose-end agent-apply-row');
    const leftActions = make('div', '', 'gw-key-actions');
    leftActions.append(btn('前往模型网关配置', () => navigateToGateway('overview'), 'quiet'));

    const canFileSync = Boolean(r.config_path_display && r.config_path_display !== 'internal');
    if (canFileSync) {
      if (pendingRestoreAgentId === r.agent_id) {
        const confirmRes = btn('确认恢复备份', () => doRestoreAgent(r.agent_id, r.name, confirmRes), 'danger');
        const cancelRes = btn('取消', () => {
          pendingRestoreAgentId = '';
          renderSyncPreview(gwCtx);
        }, 'quiet');
        leftActions.append(confirmRes, cancelRes);
      } else {
        const restoreBtn = btn('恢复备份', () => {
          pendingRestoreAgentId = r.agent_id;
          renderSyncPreview(gwCtx);
        }, (r.has_backup || r.backup_display) ? 'danger-outline' : 'quiet');
        leftActions.append(restoreBtn);
      }
    }

    const rightActions = make('div', '', 'gw-key-actions');
    if (canFileSync && r.dry_run && r.changed && !r.applied && !(ideGuideMode && previewMode === 'gateway')) {
      const applyLabel = ideGuideMode ? '确认同步 MCP' : '确认写入配置';
      const applyBtn = btn(applyLabel, () => runSync(previewAgentId, previewMode, false), 'primary agent-apply-btn');
      applyBtn.disabled = syncBusy;
      if (previewMode !== 'gateway' && r.mcp_connection?.status === 'candidate') {
        const label = make('label', '', 'confirm-line');
        const confirm = make('input');
        confirm.id = 'agent-mcp-confirm';
        confirm.type = 'checkbox';
        applyBtn.disabled = true;
        confirm.addEventListener('change', () => { applyBtn.disabled = syncBusy || !confirm.checked; });
        label.append(confirm, make('span', '已核对独立 MCP 服务，使用上面的候选地址'));
        rightActions.append(label);
      }
      rightActions.append(make('small', '仅更新 Avalon 配置，自动备份', 'muted'), applyBtn);
    }

    actionRow.append(leftActions, rightActions);
    bodyNodes.push(actionRow);

    box.replaceChildren(...bodyNodes);
    if (dlg && !dlg.open) dlg.showModal();
  }

  async function rescanLocalAgents() {
    if (privacy()) return;
    const epoch = generation;
    const rescanBtn = node('agents-rescan');
    if (rescanBtn) rescanBtn.disabled = true;
    statusLine('agents-state', '正在扫描本机客户端，将在 Avalon 中登记新发现的成员…');
    try {
      const res = await api('/agents/rescan', {}, undefined, AbortSignal.timeout(60000));
      if (epoch !== generation || privacy()) return;
      const regCount = Array.isArray(res?.registered) ? res.registered.length : 0;
      const existCount = Array.isArray(res?.existing) ? res.existing.length : 0;
      const cliCount = Array.isArray(res?.discovered_clis) ? res.discovered_clis.length : 0;
      const [agentsRes, edgeRes] = await Promise.all([
        api('/agents', undefined, undefined, AbortSignal.timeout(60000)), api('/edge/status'),
      ]);
      if (epoch !== generation || privacy()) return;
      lastAgents = agentsRes;
      lastEdge = edgeRes;
      renderEdgeStatus(edgeRes);
      renderSummary(agentsRes);
      renderAgentsGrid(agentsRes);
      if (typeof refresh === 'function') refresh();
      statusLine(
        'agents-state',
        `本机扫描完成：检出 ${cliCount} 个 CLI（新登记 ${regCount} 位，已有 ${existCount} 位，未修改任何外部 Agent 配置）。`,
      );
    } catch (err) {
      if (epoch !== generation || privacy()) return;
      statusLine('agents-state', err.message || '重扫本机 Agent 失败', true);
    } finally {
      if (rescanBtn) rescanBtn.disabled = privacy();
    }
  }

  function bindEvents() {
    if (bound) return;
    bound = true;

    const rescanBtn = node('agents-rescan');
    if (rescanBtn) {
      rescanBtn.addEventListener('click', rescanLocalAgents);
    }

    const refreshBtn = node('agents-refresh');
    if (refreshBtn) {
      refreshBtn.addEventListener('click', () => window.avalonAgents.refresh(generation));
    }

    const syncClose = node('agent-sync-close');
    const syncDlg = node('agent-sync-dialog');
    if (syncClose && syncDlg) {
      syncClose.addEventListener('click', () => syncDlg.close());
      syncDlg.addEventListener('close', () => { if (!syncDlg.open) clearPreview(); });
    }

    const filterBar = node('agents-filters');
    if (filterBar) {
      filterBar.addEventListener('click', ev => {
        const control = ev.target.closest('button[data-filter]');
        if (!control) return;
        activeCategory = control.dataset.filter || 'all';
        for (const b of filterBar.querySelectorAll('button[data-filter]')) {
          b.setAttribute('aria-pressed', String(b === control));
        }
        if (lastAgents) renderAgentsGrid(lastAgents);
      });
    }
  }

  window.addEventListener('avalon:catalog-privacy', ev => {
    const rescan = node('agents-rescan');
    if (rescan) rescan.disabled = ev.detail;
    if (ev.detail) window.avalonAgents.reset();
    if (!node('agents-view')?.hidden) window.avalonAgents.refresh(generation);
  });

  window.avalonAgents = {
    leave() {
      listing?.abort();
      listing = null;
      previewTarget = null;
      clearPreview();
      const dlg = node('agent-sync-dialog');
      if (dlg?.open) dlg.close();
    },

    setPreviewTarget(alias, mode = 'both') {
      if (privacy() || node('agents-view')?.hidden) return;
      previewTarget = {epoch: generation, alias, mode};
      if (lastAgents) renderAgentsGrid(lastAgents);
    },

    async refresh(epoch) {
      bindEvents();
      if (epoch !== generation) return;
      if (!target()) previewTarget = null;
      if (privacy()) {
        statusLine('agents-state', '隐私演示中，退出后可预览 Agent 接入。');
        return;
      }
      // Several installed CLIs can each take a few seconds to report a version.
      // Keep a slow inventory from blocking refresh after navigating elsewhere.
      if (listing) return;
      if (!lastAgents) statusLine('agents-state', '正在读取本机客户端和接入状态…');
      const read = listing = new AbortController();
      const deadline = setTimeout(() => read.abort(), 60000);
      try {
        const [agentsRes, edgeRes] = await Promise.all([
          api('/agents', undefined, undefined, read.signal),
          api('/edge/status', undefined, undefined, read.signal),
        ]);
        if (epoch !== generation || privacy() || listing !== read) return;
        lastAgents = agentsRes;
        lastEdge = edgeRes;
        renderEdgeStatus(edgeRes);
        renderSummary(agentsRes);
        renderAgentsGrid(agentsRes);
        if (!syncBusy && !node('agent-sync-dialog')?.open) {
          const selected = target();
          statusLine('agents-state', selected?.alias ? '已选择路由 ' + selected.alias + '，请在下方选择 Agent 预览接入。'
            : selected?.mode === 'mcp' ? '当前仅预览 MCP。请选择支持 MCP 的 Agent。' : '');
        }
      } catch (err) {
        if (epoch !== generation || privacy() || listing !== read) return;
        statusLine('agents-state', read.signal.aborted ? '读取本机客户端超时，请刷新后重试。' : err.message || '读取 Agent 生态状态失败', true);
      } finally {
        clearTimeout(deadline);
        if (listing === read) listing = null;
      }
    },

    getSnapshot() {
      const s = lastAgents?.summary || {};
      return {
        total: Number(s.total || 0),
        installed: Number(s.installed || 0),
        edgeMode: lastEdge?.mode || 'local-only',
        edgeConnected: Boolean(lastEdge?.connected),
      };
    },

    reset() {
      window.avalonAgents.leave();
      lastAgents = null;
      lastEdge = null;
      for (const id of ['agents-grid', 'agents-kpis', 'agents-edge-card', 'agents-edge-summary', 'agents-count-badge', 'agents-state']) node(id)?.replaceChildren();
    },
  };
})();
