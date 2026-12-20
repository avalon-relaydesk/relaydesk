'use strict';

// Automatic refresh is read-only. Checking services, probing a paired device
// and exporting anonymous counts are separate, explicit owner actions.
(() => {
  const root = () => byId('connections-view');
  const allowed = () => Boolean(me?.is_owner && me.features?.workspace_data && !me.is_collaborator && !isRoundtableOnlyUser(me));
  const privacy = () => Boolean(window.AvalonCatalogUI?.isPrivate());
  const labels = {
    workspace: ['工作台', '网页与协作中继'], model: ['模型 API', 'OpenAI 兼容客户端'],
    mcp: ['协作 MCP', 'Streamable HTTP'], saber: ['Saber', '内部服务'],
    peer: ['设备直连', '已配对设备间通信'], discovery: ['局域网发现', '发现附近设备'],
  };
  const phases = {
    online: '近期在线', idle: '心跳延迟', offline: '已离线', unknown: '无心跳', clock_skew: '设备时钟异常',
    verified: '身份匹配', unchecked: '未核对', candidate: '候选地址', invalid: '配置异常',
    unreachable: '无响应', mismatch: '身份不符', inactive: '未启动', non_loopback: '非回环，跳过',
    listening: '监听中', https: 'HTTPS，跳过',
  };
  const transports = {tailscale_direct:'Tailscale 直连', lan_direct:'局域网直连', e2ee_relay:'加密中继',
    direct:'设备直连', tailscale_p2p:'Tailscale 直连', tailscale_derp:'Tailscale DERP', 'hub-proxy':'中枢转发'};
  const syncLabels = {pending:'有待同步数据', restricted:'未授权同步', error:'同步异常', synced:'暂无待同步项'};
  let page, epoch = 0, timer = 0;

  function tag(type, text, cls) {
    const n = document.createElement(type);
    if (cls) n.className = cls;
    if (text !== undefined) n.textContent = text;
    return n;
  }

  function button(text, action, id) {
    const n = tag('button', text, 'quiet');
    n.type = 'button';
    if (id) n.id = id;
    n.addEventListener('click', action);
    return n;
  }

  function badge(key) {
    const n = tag('span', phases[key] || '待确认', 'link-badge');
    n.dataset.state = key;
    return n;
  }

  function when(iso) {
    if (!iso) return '暂无记录';
    const value = new Date(iso);
    return Number.isFinite(value.getTime()) ? value.toLocaleString('zh-CN', {hour12:false}) : '暂无记录';
  }

  function age(seconds) {
    if (!Number.isFinite(seconds)) return '时间未知';
    if (seconds < 60) return seconds + ' 秒前';
    if (seconds < 3600) return Math.floor(seconds / 60) + ' 分钟前';
    if (seconds < 86400) return Math.floor(seconds / 3600) + ' 小时前';
    return Math.floor(seconds / 86400) + ' 天前';
  }

  function openMcp() {
    const url = new URL(location.href);
    url.searchParams.set('libraryTab', 'mcp');
    history.replaceState(null, '', url);
    setView('library');
  }

  function openModel() {
    setView('gateway');
    window.avalonGateway?.openTab('connect');
  }

  function active(p) {
    return p && page === p && p.epoch === epoch && p.session === generation &&
      view === 'connections' && allowed() && !privacy() && !root()?.hidden;
  }

  function connectionRow(item, p) {
    const [label, hint] = labels[item.id];
    const row = tag('div', undefined, 'link-service');
    row.dataset.service = item.id;
    const address = tag('div', undefined, 'link-address');
    const endpoint = item.port ? (item.id === 'peer' ? 'TCP ' : 'UDP ') + item.port : item.url || '—';
    address.append(tag('code', endpoint), tag('small', hint));
    row.append(tag('strong', label), address, badge(item.status));
    if (['workspace','model','mcp'].includes(item.id) && item.url) {
      const copy = button('复制', async () => {
        if (!active(p) || !row.isConnected || copy.disabled) return;
        try {
          await copyTextSafe(item.url);
          if (active(p)) p.message.textContent = '已复制' + label + (item.status === 'candidate' ? '候选地址，使用前请先确认服务。' : '地址。');
        } catch {
          if (active(p)) p.message.textContent = '请手动选择并复制地址。';
        }
      });
      copy.setAttribute('aria-label', '复制' + label + '地址');
      copy.disabled = ['invalid','mismatch','unreachable'].includes(item.status);
      row.append(copy);
    } else row.append(tag('small', '内部'));
    return row;
  }

  function currentPeer(p, id, check) {
    return active(p) && p.probes.get(id) === check && p.snapshot?.nodes?.some(n => n.id === id);
  }

  async function sameOwner(p) {
    const actor = await api('/me');
    return active(p) && actor.id === me.id && actor.is_owner === true && actor.features?.workspace_data === true &&
      !actor.is_collaborator && !isRoundtableOnlyUser(actor);
  }

  function peerIdentity(roster, id, check) {
    const peer = roster?.nodes?.find(n => n.node_id === id);
    check.phase = 'skipped';
    if (roster?.ok !== true || roster.local_node?.node_id === id || peer?.role !== 'spoke' ||
        peer.trust_tier !== 'owner_self' || peer.revoked || peer.revoked_at) {
      check.text = '这里只核验已配对的自有设备。请核对配对详情。';
    } else if (peer.has_e2ee !== true || !peer.peer_ed25519_pub || peer.agent_card_verified !== true) {
      check.text = '加密通道或设备名片尚未核验，请先查看配对详情。';
    } else if (!Array.isArray(peer.allowed_kinds) || !peer.allowed_kinds.includes('ping')) {
      check.text = '该设备没有开放连通性自检。';
    } else {
      check.phase = 'busy';
      return peer.peer_ed25519_pub;
    }
  }

  async function checkPeer(p, id) {
    if (!active(p) || p.probes.get(id)?.phase === 'busy' || !window.avalonPairing?.probeNode) return;
    const check = {phase:'busy', text:'正在核对配对状态…'};
    p.probes.set(id, check);
    p.expanded.add(id);
    paint(p, p.snapshot);
    try {
      // Read the current roster only after an explicit request, and retain none
      // of its names, addresses, credentials or capability data in this view.
      if (!await sameOwner(p) || !currentPeer(p, id, check)) {
        check.phase = 'skipped';
        check.text = '当前登录身份已变化，请刷新页面。';
        return;
      }
      const identity = peerIdentity(await api('/nodes'), id, check);
      if (!identity || !currentPeer(p, id, check)) return;
      check.text = '等待此设备的签名回执…';
      paint(p, p.snapshot);
      const result = await window.avalonPairing.probeNode(id);
      if (!currentPeer(p, id, check)) return;
      if (!await sameOwner(p) || !currentPeer(p, id, check) || identity !== peerIdentity(await api('/nodes'), id, check)) {
        check.phase = 'skipped';
        check.text = '登录身份或设备配对已变化，请刷新页面后重新核验。';
        return;
      }
      if (!currentPeer(p, id, check)) return;
      if (result.ok && result.node_id === id && result.verified_signature === true) {
        check.phase = 'verified';
        const channel = transports[result.active_transport] || '通道待确认';
        check.text = '上次自检签名已核验 · ' + channel + ' · ' + result.latency_ms + ' ms';
        check.at = result.received_at;
      } else {
        check.phase = result.received ? 'unsigned' : result.pending ? 'waiting' : 'failed';
        check.text = result.error || '未取得可核验的回执';
      }
    } catch (err) {
      check.phase = 'failed';
      check.text = '无法完成自检，请刷新后核对设备与权限。';
      if (active(p) && err?.status === 401 && typeof report === 'function') report(err);
    } finally {
      if (currentPeer(p, id, check)) {
        paint(p, p.snapshot);
        if (check.phase === 'verified') { p.read = 0; refresh(); }
      }
    }
  }

  async function diagnosticSummary(p) {
    if (!active(p) || p.busy || !p.snapshot) return;
    if (!await sameOwner(p).catch(() => false) || p.busy || !p.snapshot) {
      if (active(p)) p.message.textContent = '请先刷新并核对当前登录身份。';
      return;
    }
    // Build from an allowlist. Avoid serializing the source objects, even if
    // future servers add identifying information to a service or device row.
    const data = p.snapshot;
    const count = n => Number.isSafeInteger(n) && n >= 0 ? n : null;
    const version = v => typeof v === 'string' && /^\d+\.\d+\.\d+$/.test(v) ? v : null;
    const probes = {};
    for (const phase of ['verified','unsigned','waiting','busy','failed','skipped'])
      probes[phase] = [...p.probes.values()].filter(check => check.phase === phase).length;
    const summary = {
      format:'avalon.connectivity.v1', sampled_at:count(data.sampled_at),
      relay:version(data.version), desktop:version(p.native),
      paired:count(data.nodes?.length), online:count(data.nodes?.filter(n => n.status === 'online').length),
      current_view_probes:probes,
      sync:data.sync ? {running:data.sync.running === true, pending:count(data.sync.pending),
        conflicts:count(data.sync.conflicts)} : null,
      services:p.displayed.map(({id,status,checked}) => ({
        id, status:Object.hasOwn(phases, status) ? status : 'unknown', last_check:count(checked),
      })),
    };
    window.AvalonData.download('avalon-connectivity.json', JSON.stringify(summary, null, 2) + '\n');
    p.message.textContent = '已生成本机诊断摘要，包含版本、状态和计数，已排除设备名称、地址与消息。';
  }

  function peerRow(item, p) {
    const row = tag('details', undefined, 'link-peer');
    row.dataset.node = item.id;
    row.open = p.expanded.has(item.id);
    row.addEventListener('toggle', () => {
      if (!active(p) || !row.isConnected) return;
      if (row.open) p.expanded.add(item.id);
      else p.expanded.delete(item.id);
    });
    const summary = tag('summary');
    summary.append(tag('strong', item.id), badge(item.status),
      tag('small', (item.status === 'online' ? '' : '上次 · ') + (transports[item.transport] || '通道待确认')),
      tag('small', '心跳 ' + age(item.age_seconds)));
    const more = tag('dl');
    for (const [k,v] of [
      ['上次通道检查', when(item.last_probe)], ['上次节点回执', when(item.last_reply)],
      ['上次 Saber 回执', when(item.last_saber_reply)], ['上次同步', when(item.last_sync)],
      ['同步状态', (syncLabels[item.sync_state] || '暂无数据') + (item.pending > 0 ? ' · ' + item.pending + ' 项待同步' : '')],
    ]) more.append(tag('dt', k), tag('dd', v));
    if (window.avalonPairing?.probeNode && item.id !== 'auto' && /^[a-z0-9][a-z0-9._-]{1,47}$/.test(item.id)) {
      const check = p.probes.get(item.id);
      const cell = tag('dd', undefined, 'link-proof');
      const run = button('核验回执', () => {
        if (row.isConnected && !run.disabled) checkPeer(p, item.id);
      });
      run.disabled = check?.phase === 'busy' || !['online','idle'].includes(item.status);
      const proof = tag('small', check ? check.text + (check.at ? ' · ' + when(check.at) : '') :
        run.disabled ? '请等设备恢复心跳' : '只向这台自有设备发送一次 ping 并记录回执。');
      proof.dataset.proof = check?.phase || 'idle';
      proof.setAttribute('role','status');
      cell.append(run, proof);
      more.append(tag('dt', '签名自检'), cell);
    }
    if (window.avalonPairing?.open) {
      const manage = button('查看通道与自检', () => {
        if (active(p) && row.isConnected) window.avalonPairing.open({focusNodeId:item.id});
      });
      const cell = tag('dd');
      cell.append(manage);
      more.append(tag('dt', '配对详情'), cell);
    }
    row.append(summary, more);
    return row;
  }

  function section(title, action) {
    const panel = tag('section', undefined, 'link-section');
    const header = tag('div', undefined, 'link-heading');
    header.append(tag('h2', title));
    if (action) header.append(action);
    panel.append(header);
    return panel;
  }

  function paint(p, data) {
    const peers = Array.isArray(data.nodes) ? data.nodes : null;
    for (const key of p.probes.keys()) {
      if (!peers?.some(item => item.id === key)) p.probes.delete(key);
    }
    p.exportButton.disabled = p.busy;
    const online = peers?.filter(n => n.status === 'online').length;
    const sync = data.sync;
    const native = p.native;
    const cards = tag('div', undefined, 'link-numbers');
    const release = native ? '桌面 ' + native : p.shell ? '桌面版本待确认' : '浏览器访问';
    const mismatch = native && native !== data.version;
    const fields = [
      ['工作台版本', 'v' + data.version, mismatch ? release + ' · 版本不同' : release],
      ['设备心跳', peers ? online + ' / ' + peers.length : '—', data.online_window + ' 秒内在线 / 已配对'],
      ['待同步', sync?.pending ?? '—', sync ? (sync.running ? '后台同步运行中' : '后台同步未运行') : '未读取到同步状态'],
      ['同步冲突', sync?.conflicts ?? '—', sync?.conflicts > 0 ? '需在同步面板处理' : '未解决的记录'],
    ];
    for (const [key, val, info] of fields) {
      const card = tag('div');
      card.append(tag('small',key), tag('strong',val), tag('small',info));
      cards.append(card);
    }
    const peerPanel = section('已配对设备', button('设备配对', () => window.avalonPairing?.open?.(), 'links-pair'));
    if (!window.avalonPairing?.open) peerPanel.querySelector('button').hidden = true;
    if (peers?.length) {
      for (const item of peers) peerPanel.append(peerRow(item, p));
      peerPanel.append(tag('p', '展开设备查看最近回执与同步时间。心跳说明通道活跃，具体任务进度请看原帖。'));
    } else peerPanel.append(tag('p', peers ? '还没有配对设备。可以先在本机使用协作和模型服务。' : '未能读取设备列表，请刷新重试。'));
    const services = section('本机服务', button('核对服务', () => refresh(true), 'links-check'));
    const rows = data.connections.filter(item => Object.hasOwn(labels, item.id));
    for (const id of ['peer','discovery']) rows.push({...data.network[id],id});
    // A heartbeat refresh must not make a previous explicit check look new.
    // Retain results briefly, for exactly the same endpoint and service type.
    if (data.checked) p.verified = {at:data.sampled_at, rows};
    let retained = false;
    p.displayed = [];
    for (const item of rows) {
      let display = item;
      if (!data.checked && p.verified && data.sampled_at - p.verified.at < 300 &&
          data.sampled_at >= p.verified.at && ['unchecked','listening'].includes(item.status)) {
        const old = p.verified.rows.find(r => r.id === item.id && r.url === item.url &&
          r.port === item.port && r.source === item.source && ['verified','unreachable','mismatch'].includes(r.status));
        if (old) { display = old; retained = true; }
      }
      const checked = ['verified','unreachable','mismatch'].includes(display.status) ? p.verified?.at : null;
      p.displayed.push({id:item.id, status:display.status, checked});
      services.append(connectionRow(display, p));
    }
    if (retained) services.append(tag('p', '上次服务核对时间 ' +
      new Date(p.verified.at * 1000).toLocaleTimeString('zh-CN', {hour12:false}) + '，可再次核对。'));
    services.append(tag('p', '核对时只访问已配置的本机回环地址。UDP 显示监听状态。模型账号与外部 MCP 需要在各自入口验证。'));
    p.body.replaceChildren(cards, peerPanel, services);
    p.sample.textContent = (data.checked ? '已核对服务 · ' : '本机快照 · ') +
      new Date(data.sampled_at * 1000).toLocaleTimeString('zh-CN', {hour12:false});
    p.message.textContent = mismatch ? '桌面程序和中继版本不同，更新时请核实实际启动的程序。' : '';
  }

  async function shellVersion(p) {
    if (!p.shell) return;
    try {
      const info = window.__TAURI__?.core?.invoke
        ? await window.__TAURI__.core.invoke('get_desktop_info')
        : window.__AVALON_NATIVE__?.info;
      if (active(p) && typeof info?.version === 'string' && /^\d+\.\d+\.\d+$/.test(info.version)) {
        p.native = info.version;
        if (p.snapshot) paint(p, p.snapshot);
      }
    } catch { /* An older shell may not provide this command. */ }
  }

  async function refresh(check = false) {
    if (page && page.session !== generation) { leave(); prepare(); }
    const p = page;
    if (!active(p) || p.busy) return;
    // Automatic refreshes update heartbeats without silently repeating checks.
    if (check !== true && p.snapshot && Date.now() - p.read < 12000) return;
    p.busy = true;
    p.reload.disabled = true;
    p.exportButton.disabled = true;
    const checkButton = byId('links-check');
    if (checkButton) checkButton.disabled = true;
    p.message.textContent = check ? '正在核对本机服务…' : '';
    try {
      const data = await (check === true ? api('/connections/verify', {}) : api('/connections/overview'));
      if (!active(p)) return;
      p.read = Date.now();
      p.snapshot = data;
      paint(p, data);
    } catch (err) {
      if (!active(p)) return;
      p.snapshot = null;
      p.probes.clear();
      p.verified = null;
      p.sample.textContent = '读取失败';
      p.body.replaceChildren();
      p.message.textContent = '无法读取当前互联状态，请重新读取。';
      if (err?.status === 401 && typeof report === 'function') report(err);
    } finally {
      if (active(p)) {
        p.busy = false;
        p.reload.disabled = false;
        p.exportButton.disabled = !p.snapshot;
        if (checkButton) checkButton.disabled = false;
      }
    }
  }

  function leave() {
    epoch++;
    page = null;
    clearInterval(timer);
    timer = 0;
    root()?.replaceChildren();
  }

  function prepare() {
    if (page || !allowed() || view !== 'connections') return;
    const header = tag('div', undefined, 'link-heading');
    const tools = tag('div', undefined, 'link-tools');
    const reload = button('刷新', () => {if (page) page.read = 0; refresh();}, 'links-reload');
    const mask = button(privacy() ? '退出隐私演示' : '隐私演示模式',
      () => window.AvalonCatalogUI?.setPrivacy(!privacy()), 'links-privacy');
    mask.setAttribute('aria-pressed', String(privacy()));
    tools.append(mask);
    header.append(tag('h1', '互联状态'), tools);
    if (privacy()) {
      root().replaceChildren(header, tag('p', '已隐藏设备、版本、服务地址与同步状态。', 'muted'));
      return;
    }
    const p = page = {epoch, session:generation, expanded:new Set(), message:tag('p', '', 'link-note'),
      sample:tag('small'), body:tag('div'), shell:Boolean(window.__TAURI__ || window.__AVALON_NATIVE__), reload};
    p.message.setAttribute('role','status');
    p.probes = new Map();
    p.exportButton = button('导出脱敏摘要', () => diagnosticSummary(p), 'links-export');
    p.exportButton.disabled = true;
    p.exportButton.title = '保存本机 JSON，仅含版本、时间、服务状态与计数';
    tools.append(p.exportButton, reload);
    const actions = tag('div', undefined, 'link-actions');
    actions.append(button('Agent 生态', () => setView('agents')), button('外部 MCP', openMcp, 'links-mcp'),
      button('模型接入', openModel), button('插件权限', () => window.AvalonExtensions?.open('installed')));
    root().replaceChildren(header, p.sample, p.message, p.body, actions);
    shellVersion(p);
    timer = setInterval(() => {if (active(p) && !document.hidden) refresh();}, 30000);
  }

  window.addEventListener('avalon:catalog-privacy', () => {
    if (view === 'connections') { leave(); prepare(); refresh(); }
  });
  window.AvalonLinkStatus = Object.freeze({allowed, leave, prepare, refresh});
})();
