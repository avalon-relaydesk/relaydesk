'use strict';

// Only the owner can grant contact between two paired members. Both directions belong to a single post.
const peerLinks = (() => {
  let roster = null;
  let stamp = '';
  let stopping = null;
  let busy = false;
  let serial = 0;
  let pendingRead = 0;
  const available = () => me?.is_owner && me.features?.peer_links;
  const title = id => threads.find(item => item.id === id)?.title || '原帖';
  const currentThread = () => threads.find(item => item.id === byId('peer-thread').value);
  function options(select, pairs, placeholder) {
    const previous = select.value;
    select.replaceChildren(new Option(placeholder,''), ...pairs.map(([value,text]) => new Option(text,value)));
    if (pairs.some(([id]) => id === previous)) select.value = previous;
  }
  function eligible() {
    const post = currentThread();
    return !post || !roster ? [] : roster.members.filter(id => roster.member_scopes[id]?.includes(post.scope));
  }
  function findActive(threadId, first, second) {
    return roster?.links.some(row => row.active && row.thread_id === threadId
      && ((row.first === first && row.second === second) || (row.first === second && row.second === first)));
  }
  function configure(clearConsent = false) {
    if (clearConsent) byId('peer-consent').checked = false;
    const first = byId('peer-first'), second = byId('peer-second');
    const members = eligible();
    options(first,members.map(id => [id,name(id)]),'选择成员');
    options(second,members.filter(id => id !== first.value).map(id => [id,name(id)]),'选择另一位');
    const duplicate = findActive(currentThread()?.id,first.value,second.value);
    const possible = members.length >= 2 && !!first.value && !!second.value && !duplicate;
    if (!possible) byId('peer-consent').checked = false;
    byId('peer-eligible').textContent = !currentThread() ? '请选择一个由你发起的原帖。'
      : members.length < 2 ? '本帖需要两位同项目且已配对、可持续接单的成员。当前符合条件的有 '+members.length+' 位。'
      : duplicate ? '这两位成员已经可以在本帖互派。' : '仅本帖有效。双方的设备授权仍需有效。';
    byId('peer-thread').disabled = byId('peer-dismiss').disabled = busy;
    first.disabled = busy || members.length < 2;
    second.disabled = busy || members.length < 2 || !first.value;
    byId('peer-consent').disabled = busy || !possible;
    byId('peer-enable').disabled = busy || !possible || !byId('peer-consent').checked;
    byId('peer-stop-cancel').disabled = byId('peer-stop-confirm').disabled = busy;
  }
  function line(link, manage = false) {
    const node = el('article', null, 'peer-line');
    const head = el('header');
    const stopped = link.closed_at ? '机主已收回' : '当前不可互派';
    head.append(el('strong',name(link.first)+' ↔ '+name(link.second)),
      el('span',link.active ? '可互派只读任务' : stopped,'pill status-'+(link.active ? 'active' : 'expired')));
    node.append(head);
    const info = [];
    if (!manage) info.push(title(link.thread_id));
    info.push('待对方回复 '+link.pending+' 项', '已收到回执 '+link.completed+' 项');
    if (link.closed_at) info.push('收回 '+time(link.closed_at,true));
    else if (link.expires_at) info.push('授权截止 '+time(link.expires_at,true));
    node.append(el('p',info.join(' · ')));
    if (!manage) node.append(button('查看原帖',() => openThread(link.thread_id),'text-control'));
    if (manage && link.active) {
      const control = button('收回互通',() => {
        if (busy) return;
        stopping = link.id;
        byId('peer-consent').checked = false;
        renderDialog();
        byId('peer-stop-cancel').focus();
      },'danger-outline text-control');
      control.disabled = busy;
      node.append(control);
    }
    return node;
  }
  function sortedLinks() {
    return [...(roster?.links || [])].sort((a,b) => Number(b.active)-Number(a.active));
  }
  function renderDialog() {
    const rows = sortedLinks().filter(item => item.thread_id === currentThread()?.id);
    byId('peer-existing').replaceChildren(...rows.map(item => line(item,true)));
    const row = rows.find(item => item.id === stopping && item.active);
    if (!row) stopping = null;
    byId('peer-stop-box').hidden = !row;
    byId('peer-form').hidden = !!row;
    if (row) byId('peer-stop-text').textContent = '收回'+name(row.first)+'与'+name(row.second)+'在「'+title(row.thread_id)+'」的双向互通？收回后不能沿此授权继续提问和派单，尚未完成的任务也会关闭。';
    configure();
  }
  function render() {
    const signature = JSON.stringify([roster,threads.map(t => [t.id,t.title,t.scope,t.actor]),me.members.map(m => [m.id,m.name])]);
    const changed = signature !== stamp;
    if (changed) {
      stamp = signature;
      byId('peer-list').replaceChildren(...sortedLinks().map(link => line(link)));
      if (byId('peer-dialog').open) {
        const old = byId('peer-thread').value;
        options(byId('peer-thread'),threads.filter(t => t.actor === me.id).map(t => [t.id,t.title]),'选择原帖');
        if (old !== byId('peer-thread').value) byId('peer-consent').checked = false;
        renderDialog();
      }
    }
    statusLine('peer-state',roster.links.length ? '' : '尚未开通成员互通。选择原帖和两位成员后，双方就能在这里联系。');
    byId('manage-peers').disabled = false;
    byId('thread-peers').disabled = !threads.some(t => t.id === selected && t.actor === me.id);
  }
  async function read(epoch) {
    const attempt = ++pendingRead;
    const data = await api('/peer-links');
    if (epoch !== generation || attempt !== pendingRead) return;
    roster = data;
    render();
  }
  async function refreshView(epoch) {
    const enabled = available();
    byId('peer-area').hidden = !enabled;
    byId('thread-peers').hidden = !enabled;
    if (!enabled || !['desk','discussion'].includes(view)) return;
    try {
      await read(epoch);
    } catch (error) {
      if (epoch !== generation) return;
      if (error.status === 401) throw error;
      roster = null; stamp=''; stopping=null;
      byId('manage-peers').disabled = byId('thread-peers').disabled = true;
      byId('peer-list').replaceChildren();
      statusLine('peer-state','暂时无法核对成员互通记录。刷新后重试。',true);
      if (byId('peer-dialog').open) {
        renderDialog();
        statusLine('peer-feedback','暂时无法核对双方授权。刷新后重试。',true);
      }
    }
  }
  function open(postId) {
    if (!available() || !roster || busy) return;
    byId('peer-form').reset();
    const posts = threads.filter(item => item.actor === me.id);
    options(byId('peer-thread'),posts.map(item => [item.id,item.title]),'选择原帖');
    byId('peer-thread').value = posts.some(p => p.id === postId) ? postId : (posts.length === 1 ? posts[0].id : '');
    byId('peer-first').value = byId('peer-second').value = '';
    stopping = null;
    statusLine('peer-feedback');
    renderDialog();
    byId('peer-dialog').showModal();
  }
  async function change(close) {
    if (busy || !available() || !roster) return;
    const post = currentThread();
    const a = byId('peer-first').value, b = byId('peer-second').value;
    const id = stopping;
    if (close) {
      if (!roster.links.some(link => link.id === id && link.thread_id === post?.id && link.active)) return;
    } else {
      const valid = eligible();
      if (!post || !byId('peer-consent').checked || !a || !b || a === b || !valid.includes(a) || !valid.includes(b)
          || findActive(post.id,a,b)) return;
    }
    const mine = serial;
    pendingRead++;
    busy = true;
    configure();
    statusLine('peer-feedback',close ? '正在收回互通…' : '正在开通互通…');
    try {
      const result = close ? await api('/peer-links/'+encodeURIComponent(id)+'/close', {})
        : await submit('/peer-links',{thread_id:post.id,first:a,second:b});
      if (mine !== serial) return;
      stopping = null;
      byId('peer-consent').checked = false;
      await read(generation);
      if (mine === serial) {
        const active = roster?.links.find(item => item.id === result.id)?.active;
        statusLine('peer-feedback',close ? '已收回此帖的双向互通。' : active
          ? '双方已可在此帖互发消息、互派只读任务。'
          : '此项互通当前未生效，请核对授权状态。', !close && !active);
      }
    } catch (error) {
      if (mine !== serial) return;
      if (error.status === 401) report(error);
      else {
        statusLine('peer-feedback',error.status ? error.message : '未收到服务端确认，请先刷新查看结果。',true);
        refresh();
      }
    } finally {
      if (mine === serial) { busy=false; renderDialog(); }
    }
  }
  function reset() {
    serial++; pendingRead++; busy=false; roster=null; stamp=''; stopping=null;
    if (byId('peer-dialog').open) byId('peer-dialog').close();
    byId('peer-form').reset();
    for (const id of ['peer-list','peer-existing','peer-first','peer-second','peer-thread']) byId(id).replaceChildren();
    byId('peer-area').hidden = byId('thread-peers').hidden = true;
    byId('peer-stop-box').hidden = true;
    byId('manage-peers').disabled = byId('thread-peers').disabled = true;
  }
  function initialize() {
    byId('manage-peers').addEventListener('click',() => open(''));
    byId('thread-peers').addEventListener('click',() => open(selected));
    byId('peer-dismiss').addEventListener('click',() => byId('peer-dialog').close());
    byId('peer-dialog').addEventListener('cancel',event => { if (busy) event.preventDefault(); });
    byId('peer-thread').addEventListener('change',() => {
      stopping=null; byId('peer-first').value=byId('peer-second').value='';
      byId('peer-consent').checked=false; statusLine('peer-feedback'); renderDialog();
    });
    for (const id of ['peer-first','peer-second']) byId(id).addEventListener('change',() => configure(true));
    byId('peer-consent').addEventListener('change',() => configure());
    byId('peer-form').addEventListener('submit',event => { event.preventDefault(); change(false); });
    byId('peer-stop-cancel').addEventListener('click',() => { stopping=null; renderDialog(); });
    byId('peer-stop-confirm').addEventListener('click',() => change(true));
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', initialize, {once:true});
  else initialize();
  return {refresh:refreshView,reset};
})();

/* ============================================================================
 * Avalon v3.5 3-Second Network Diagnostics & Local-First Incremental Sync UI
 * Endpoints (frozen contract):
 *   GET  /api/nodes/diagnostics
 *   GET  /api/nodes/sync/status
 *   POST /api/nodes/sync/trigger
 *   GET  /api/nodes/sync/conflicts
 *   POST /api/nodes/sync/conflicts/<id>/resolve
 * Strict CSP compliant: DOM + SVG DOM only, zero inline styles, zero raw HTML.
 * ========================================================================== */
window.avalonMeshOps = (() => {
  let lastDiag = null;
  let lastSync = null;
  let lastConflicts = [];
  let diagBusy = false;
  let syncBusy = false;
  let conflictsOpen = false;
  let bound = false;

  const STATUS_META = Object.freeze({
    healthy: {label: '网络健康', pill: 'status-succeeded'},
    degraded: {label: '性能降级', pill: 'status-decision'},
    blocked: {label: '链路受阻', pill: 'status-failed'},
  });

  const CHECK_META = Object.freeze({
    ok: {label: '通过', pill: 'status-succeeded'},
    pass: {label: '通过', pill: 'status-succeeded'},
    warn: {label: '注意', pill: 'status-decision'},
    degraded: {label: '降级', pill: 'status-decision'},
    fail: {label: '异常', pill: 'status-failed'},
    blocked: {label: '受阻', pill: 'status-failed'},
    skip: {label: '跳过', pill: 'status-other'},
  });

  function node(id) {
    return document.getElementById(id);
  }

  function make(tag, text = '', cls = '') {
    const elNode = document.createElement(tag);
    if (text !== undefined && text !== null && text !== '') elNode.textContent = String(text);
    if (cls) elNode.className = cls;
    return elNode;
  }

  async function requestMesh(path, body, timeoutMs = 10000) {
    if (typeof saberApi === 'function') {
      return saberApi(path, body, timeoutMs);
    }
    if (typeof api === 'function') {
      return api(path, body);
    }
    const opts = {credentials: 'same-origin', cache: 'no-store'};
    if (body !== undefined) {
      opts.method = 'POST';
      opts.headers = {'Content-Type': 'application/json'};
      opts.body = JSON.stringify(body);
    }
    const res = await fetch('/api' + path, opts);
    const val = await res.json().catch(() => ({}));
    if (!res.ok) {
      const err = new Error(val?.error || val?.detail || `HTTP ${res.status}`);
      err.status = res.status;
      throw err;
    }
    return val;
  }

  function updateSanctuaryOpsSummary() {
    const sumEl = node('v35-sanctuary-ops-summary');
    const pillEl = node('v35-sanctuary-ops-pill');
    if (!sumEl) return;
    const parts = [];
    if (lastDiag) {
      const st = STATUS_META[lastDiag.overall_status] || {label: lastDiag.overall_status || '已体检', pill: 'rt-meta-pill'};
      if (pillEl) {
        pillEl.textContent = st.label;
        pillEl.className = 'pill ' + st.pill;
      }
      if (lastDiag.summary_zh) parts.push(lastDiag.summary_zh);
    }
    if (lastSync) {
      const peerCount = Array.isArray(lastSync.peers) ? lastSync.peers.length : 0;
      const pending = Number(lastSync.pending_outbox || 0);
      const conflicts = Number(lastSync.conflict_count || 0);
      parts.push(`增量同步：${peerCount} 节点 · 待发 ${pending}${conflicts > 0 ? ` · ${conflicts} 冲突` : ''}`);
    }
    sumEl.textContent = parts.length ? parts.join(' ｜ ') : '点击「3 秒体检」检测 Tailscale / 防火墙 / 节点延迟，或触发跨机增量同步。';
  }

  function renderDiagnostics(data, errorMsg = '') {
    const host = node('pair-diag-host');
    const summaryPill = node('pair-diag-summary-pill');
    if (!host) return;
    if (errorMsg) {
      if (summaryPill) {
        summaryPill.textContent = '体检失败';
        summaryPill.className = 'pill status-failed';
      }
      const box = make('div', errorMsg, 'v35-diag-banner');
      box.dataset.status = 'degraded';
      host.replaceChildren(box);
      updateSanctuaryOpsSummary();
      return;
    }
    if (!data) {
      host.replaceChildren(make('p', '点击右上角「立即体检」，3 秒内输出网络链路归因、Tailscale 状态、防火墙检查与节点健康评分。', 'v35-diag-meta'));
      return;
    }

    const overall = String(data.overall_status || 'healthy').toLowerCase();
    const sMeta = STATUS_META[overall] || {label: overall || '已检查', pill: 'rt-meta-pill'};
    if (summaryPill) {
      summaryPill.textContent = sMeta.label;
      summaryPill.className = 'pill ' + sMeta.pill;
    }

    const frag = document.createDocumentFragment();
    const banner = make('div', data.summary_zh || '本机与联邦网络状态正常。', 'v35-diag-banner');
    banner.dataset.status = overall;
    frag.append(banner);

    const facts = make('div', '', 'v35-diag-facts');
    const ts = data.tailscale && typeof data.tailscale === 'object' ? data.tailscale : {};
    const tsFact = make('div', '', 'v35-diag-fact');
    const tsHead = make('div', '', 'v35-diag-fact-head');
    const tsMode = ts.relay_mode
      ? String(ts.relay_mode)
      : (ts.running ? (ts.derp_region ? `DERP (${ts.derp_region})` : 'P2P 直连') : (ts.installed ? '已安装未运行' : '未安装'));
    tsHead.append(
      make('span', 'Tailscale 透视'),
      make('span', tsMode, 'pill ' + (ts.running ? (ts.derp_region ? 'status-decision' : 'status-succeeded') : 'status-other')),
    );
    const tsBits = [];
    if (ts.backend_state) tsBits.push(`状态 ${ts.backend_state}`);
    if (ts.derp_region) tsBits.push(`DERP 区域 ${ts.derp_region}`);
    if (ts.self_ip) tsBits.push(`本机虚拟地址 ${ts.self_ip}`);
    if (!ts.installed) tsBits.push('安装并登录 Tailscale 可获得跨网 P2P 低延迟直连');
    tsFact.append(tsHead, make('span', tsBits.join(' · ') || '已检测本机 Tailscale 运行环境', 'v35-diag-meta'));

    const fw = data.firewall && typeof data.firewall === 'object' ? data.firewall : {};
    const fwFact = make('div', '', 'v35-diag-fact');
    const fwHead = make('div', '', 'v35-diag-fact-head');
    const fwTag = !fw.checked ? '无需/跳过' : (fw.port_8768_ok === false ? '需放行 :8768' : '入站正常');
    const fwTone = !fw.checked ? 'status-other' : (fw.port_8768_ok === false ? 'status-failed' : 'status-succeeded');
    fwHead.append(make('span', '防火墙与端口'), make('span', fwTag, 'pill ' + fwTone));
    const fwBits = [];
    if (fw.profile) fwBits.push(`网络配置：${fw.profile}`);
    if (fw.note) fwBits.push(fw.note);
    fwFact.append(fwHead, make('span', fwBits.join(' · ') || '只读自检已完成，未修改任何系统防火墙配置', 'v35-diag-meta'));

    facts.append(tsFact, fwFact);
    frag.append(facts);

    const checks = Array.isArray(data.checks) ? data.checks : [];
    if (checks.length) {
      const list = make('div', '', 'v35-diag-list');
      for (const chk of checks) {
        const row = make('div', '', 'v35-diag-row');
        const top = make('div', '', 'v35-diag-row-top');
        const cKey = String(chk.status || 'ok').toLowerCase();
        const cMeta = CHECK_META[cKey] || CHECK_META.ok;
        const title = make('span', '', 'v35-diag-row-title');
        if (window.avalonV35Ui?.iconUse) {
          const ico = (cKey === 'ok' || cKey === 'pass') ? 'icon-check' : (cKey === 'fail' || cKey === 'blocked') ? 'icon-alert' : 'icon-activity';
          title.append(window.avalonV35Ui.iconUse(ico, 'glyph event-action-glyph'));
        }
        title.append(make('span', chk.label || chk.id || '检查项'));
        top.append(title, make('span', cMeta.label, 'pill ' + cMeta.pill));
        row.append(top);
        const detailBits = [chk.detail, chk.action_hint ? `建议：${chk.action_hint}` : ''].filter(Boolean);
        if (detailBits.length) row.append(make('span', detailBits.join(' · '), 'v35-diag-meta'));
        list.append(row);
      }
      frag.append(list);
    }

    const peers = Array.isArray(data.peers) ? data.peers : [];
    if (peers.length) {
      const peerList = make('div', '', 'v35-diag-list');
      for (const peer of peers) {
        const row = make('div', '', 'v35-diag-row');
        const top = make('div', '', 'v35-diag-row-top');
        const left = make('span', '', 'v35-diag-row-title');
        left.append(make('strong', peer.display_name || peer.node_id || '远端节点'));
        if (window.avalonV35Ui?.buildRouteProvenanceBadge) {
          const badge = window.avalonV35Ui.buildRouteProvenanceBadge({
            node_id: peer.node_id,
            route_kind: peer.route_kind || peer.active_transport,
            rtt_ms: peer.ewma_rtt_ms,
            trust_tier: peer.trust_tier,
          });
          if (badge) left.append(badge);
        }
        if (peer.circuit_open) {
          left.append(make('span', '熔断冷却', 'pill status-failed'));
        }
        top.append(left);
        const rttText = Number.isFinite(Number(peer.ewma_rtt_ms)) ? `${Math.round(Number(peer.ewma_rtt_ms))}ms` : '—';
        if (window.avalonV35Ui?.buildHealthBarSvg) {
          top.append(window.avalonV35Ui.buildHealthBarSvg(peer.health_score ?? 0, `节点健康分 ${peer.health_score ?? 0}`));
        }
        row.append(top, make('span', `EWMA 延迟 ${rttText}${peer.circuit_open ? ' · 已触发失败冷却，恢复后自动重连' : ''}`, 'v35-diag-meta'));
        peerList.append(row);
      }
      frag.append(peerList);
    }

    host.replaceChildren(frag);
    updateSanctuaryOpsSummary();
  }

  function renderSyncStatus(data, errorMsg = '') {
    const host = node('pair-sync-host');
    const summaryPill = node('pair-sync-summary-pill');
    const hlcEl = node('pair-sync-hlc');
    const conflictsBtn = node('pair-sync-conflicts-btn');
    if (!host) return;

    if (errorMsg) {
      if (summaryPill) {
        summaryPill.textContent = '待就绪';
        summaryPill.className = 'pill status-other';
      }
      if (hlcEl) hlcEl.textContent = '同步引擎暂不可达';
      host.replaceChildren(make('p', errorMsg, 'v35-diag-meta'));
      updateSanctuaryOpsSummary();
      return;
    }

    if (!data) {
      host.replaceChildren(make('p', '展开后自动读取 Local-First 增量同步状态。', 'v35-diag-meta'));
      return;
    }

    const enabled = data.enabled !== false;
    const conflictCount = Number(data.conflict_count || 0);
    const pendingOutbox = Number(data.pending_outbox || 0);
    const peers = Array.isArray(data.peers) ? data.peers : [];

    if (summaryPill) {
      if (!enabled) {
        summaryPill.textContent = '未启用';
        summaryPill.className = 'pill status-other';
      } else if (conflictCount > 0) {
        summaryPill.textContent = `${conflictCount} 冲突`;
        summaryPill.className = 'pill status-decision';
      } else if (pendingOutbox > 0) {
        summaryPill.textContent = `待发 ${pendingOutbox}`;
        summaryPill.className = 'pill status-active';
      } else {
        summaryPill.textContent = '已同步';
        summaryPill.className = 'pill status-succeeded';
      }
    }
    if (hlcEl) {
      const hlcShort = data.local_hlc ? String(data.local_hlc).slice(0, 24) : '—';
      hlcEl.textContent = `HLC ${hlcShort} · 待发批次 ${pendingOutbox} · 冲突 ${conflictCount}`;
    }
    if (conflictsBtn) {
      conflictsBtn.textContent = conflictCount > 0 ? `查看冲突 (${conflictCount})` : '查看冲突';
    }

    if (!peers.length) {
      host.replaceChildren(make('p', '暂无跨机同步对端。配对自有设备（owner_self）后自动全量增量同步 Saber 记忆与共享线程；外部节点（external_peer）严格隔离在授权房间白名单内。', 'v35-diag-meta'));
      updateSanctuaryOpsSummary();
      return;
    }

    const list = make('div', '', 'v35-sync-list');
    for (const peer of peers) {
      const isOwner = String(peer.trust_tier || '').toLowerCase() === 'owner_self';
      const scopeLabel = isOwner ? 'owner_self · 全量同步' : 'external_peer · 受限房间同步';
      const row = make('div', '', 'v35-sync-peer-row');
      const top = make('div', '', 'v35-sync-row-top');
      const titleWrap = make('span', '', 'v35-diag-row-title');
      titleWrap.append(
        make('strong', peer.display_name || peer.node_id || '节点'),
        make('span', scopeLabel, 'v35-sync-scope-pill ' + (isOwner ? 'is-owner' : 'is-restricted')),
      );
      const syncOneBtn = make('button', '同步此机', 'quiet pair-mini-btn');
      syncOneBtn.type = 'button';
      syncOneBtn.disabled = syncBusy;
      syncOneBtn.addEventListener('click', () => triggerSync(peer.node_id));
      top.append(titleWrap, syncOneBtn);

      const metaBits = [
        `游标 #${peer.cursor_seq ?? 0}`,
        `待发 ${peer.pending_outbox ?? 0}`,
        peer.status ? `状态 ${peer.status}` : '',
        peer.last_sync_at ? `最近 ${typeof time === 'function' ? time(peer.last_sync_at, true) : peer.last_sync_at}` : '尚未同步',
      ].filter(Boolean);
      row.append(top, make('span', metaBits.join(' · '), 'v35-sync-meta'));
      list.append(row);
    }
    host.replaceChildren(list);
    updateSanctuaryOpsSummary();
  }

  function summarizeConflictSnapshot(snap) {
    if (snap === null || snap === undefined || snap === '') return '（无快照摘要）';
    let obj = snap;
    if (typeof snap === 'string') {
      const trimmed = snap.trim();
      if (!trimmed) return '（无快照摘要）';
      if (trimmed.startsWith('{') || trimmed.startsWith('[')) {
        try {
          obj = JSON.parse(trimmed);
        } catch {
          return trimmed.length > 180 ? trimmed.slice(0, 179) + '…' : trimmed;
        }
      } else {
        return trimmed.length > 180 ? trimmed.slice(0, 179) + '…' : trimmed;
      }
    }
    if (typeof obj !== 'object' || obj === null) {
      const text = String(obj);
      return text.length > 180 ? text.slice(0, 179) + '…' : text;
    }
    const parts = [];
    const primaryKeys = [
      ['title', '标题'],
      ['text', '正文'],
      ['content', '内容'],
      ['summary', '摘要'],
      ['value', '数值'],
      ['status', '状态'],
      ['scope', '范围'],
      ['block_name', '记忆块'],
      ['actor', '作者'],
      ['origin_node_id', '来源'],
      ['updated_at', '更新'],
    ];
    for (const [k, label] of primaryKeys) {
      const v = obj[k];
      if (v === undefined || v === null || v === '') continue;
      const s = typeof v === 'string' ? v.trim() : JSON.stringify(v);
      if (!s) continue;
      const clipped = s.length > 88 ? s.slice(0, 87) + '…' : s;
      parts.push(`${label}：${clipped}`);
      if (parts.length >= 3) break;
    }
    if (!parts.length) {
      const raw = JSON.stringify(obj);
      return raw.length > 180 ? raw.slice(0, 179) + '…' : raw;
    }
    const joined = parts.join(' ｜ ');
    return joined.length > 200 ? joined.slice(0, 199) + '…' : joined;
  }

  function renderConflicts(items) {
    const host = node('pair-sync-conflicts-host');
    if (!host) return;
    if (!conflictsOpen) {
      host.hidden = true;
      return;
    }
    host.hidden = false;
    const list = Array.isArray(items) ? items : [];
    if (!list.length) {
      host.replaceChildren(make('p', '当前无未解决的跨机同步冲突。', 'v35-diag-meta'));
      return;
    }
    host.replaceChildren(...list.map(c => {
      const cid = String(c.conflict_id || c.id || '');
      const row = make('div', '', 'v35-conflict-row');
      row.append(
        make('strong', `${c.entity_type || '实体'} · ${c.entity_id || cid}`),
        make('span', `来源节点 ${c.peer_node_id || '远端'} · 本地 HLC ${c.local_hlc || '—'} vs 远端 HLC ${c.remote_hlc || '—'}`, 'v35-sync-meta'),
      );
      const winnerSnap = c.winner_snapshot ?? c.local_snapshot ?? null;
      const loserSnap = c.loser_snapshot ?? c.remote_snapshot ?? null;
      if (winnerSnap !== null || loserSnap !== null) {
        const diffGrid = make('div', '', 'v35-conflict-diff');
        const winCard = make('div', '', 'v35-conflict-snap is-winner');
        const winHead = make('small', c.winner_node_id ? `胜出快照（${c.winner_node_id}）` : '胜出快照（winner_snapshot）', 'v35-conflict-snap-label');
        winCard.append(winHead, make('code', summarizeConflictSnapshot(winnerSnap), 'v35-conflict-snap-body'));

        const loseCard = make('div', '', 'v35-conflict-snap is-loser');
        const loseHead = make('small', c.loser_node_id ? `冲突快照（${c.loser_node_id}）` : '冲突快照（loser_snapshot）', 'v35-conflict-snap-label');
        loseCard.append(loseHead, make('code', summarizeConflictSnapshot(loserSnap), 'v35-conflict-snap-body'));

        diffGrid.append(winCard, loseCard);
        row.append(diffGrid);
      }
      const acts = make('div', '', 'v35-conflict-actions');
      const keepLocal = make('button', '保留本机版本', 'quiet pair-mini-btn');
      keepLocal.type = 'button';
      keepLocal.addEventListener('click', () => resolveConflict(cid, 'keep_local', keepLocal));
      const keepRemote = make('button', '采纳远端版本', 'primary pair-mini-btn');
      keepRemote.type = 'button';
      keepRemote.addEventListener('click', () => resolveConflict(cid, 'keep_remote', keepRemote));
      acts.append(keepLocal, keepRemote);
      row.append(acts);
      return row;
    }));
  }

  async function runDiagnostics(openInDialog = false, opts = {}) {
    if (openInDialog && window.avalonPairing?.open) {
      await window.avalonPairing.open();
      const fold = node('pair-diag-fold');
      if (fold) fold.open = true;
    }
    if (diagBusy) return lastDiag;
    diagBusy = true;
    const btn = node('pair-diag-run-btn');
    if (btn) {
      btn.disabled = true;
      btn.textContent = '体检中…';
    }
    try {
      const res = await requestMesh('/nodes/diagnostics', undefined, 8000);
      lastDiag = res;
      renderDiagnostics(res);
      if (opts?.emitEvent !== false) {
        try {
          window.dispatchEvent(new CustomEvent('avalon:diagnostics-result', {detail: res || {}}));
        } catch {
          /* ignore CustomEvent errors in minimal test runtimes */
        }
      }
      return res;
    } catch (err) {
      const msg = err?.status === 404 || err?.status === 501
        ? '当前服务端尚未启用 3 秒网络诊断接口。'
        : (err?.message || '执行网络诊断失败，请稍后重试。');
      renderDiagnostics(null, msg);
      return null;
    } finally {
      diagBusy = false;
      if (btn) {
        btn.disabled = false;
        btn.textContent = '立即体检';
      }
    }
  }

  async function refreshSyncStatus() {
    try {
      const res = await requestMesh('/nodes/sync/status', undefined, 8000);
      lastSync = res;
      renderSyncStatus(res);
      return res;
    } catch (err) {
      const msg = err?.status === 404 || err?.status === 501
        ? '当前服务端尚未启用跨机增量同步引擎。'
        : (err?.message || '读取跨机同步状态失败。');
      renderSyncStatus(null, msg);
      return null;
    }
  }

  async function triggerSync(peerNodeId = '') {
    if (syncBusy) return null;
    syncBusy = true;
    const btn = node('pair-sync-trigger-btn');
    if (btn) {
      btn.disabled = true;
      btn.textContent = '同步中…';
    }
    try {
      const payload = peerNodeId ? {peer_node_id: peerNodeId} : {};
      const res = await requestMesh('/nodes/sync/trigger', payload, 15000);
      if (typeof notice === 'function') {
        notice(peerNodeId ? `已触发与节点「${peerNodeId}」的增量同步` : '已触发全网跨机增量同步');
      }
      try {
        window.dispatchEvent(new CustomEvent('avalon:sync-pulse', {
          detail: {
            nodeId: peerNodeId || '',
            direction: 'bidirectional',
            count: Math.max(1, Number(res?.applied || res?.pushed || 2)),
            source: 'manual-trigger',
          },
        }));
      } catch {
        /* ignore CustomEvent errors in minimal test runtimes */
      }
      await refreshSyncStatus();
      return res;
    } catch (err) {
      if (typeof notice === 'function') notice(err?.message || '触发跨机增量同步失败');
      return null;
    } finally {
      syncBusy = false;
      if (btn) {
        btn.disabled = false;
        btn.textContent = '立即同步';
      }
    }
  }

  async function toggleConflicts() {
    conflictsOpen = !conflictsOpen;
    if (!conflictsOpen) {
      renderConflicts([]);
      return;
    }
    try {
      const res = await requestMesh('/nodes/sync/conflicts', undefined, 8000);
      lastConflicts = Array.isArray(res) ? res : (Array.isArray(res?.conflicts) ? res.conflicts : []);
      renderConflicts(lastConflicts);
    } catch (err) {
      const host = node('pair-sync-conflicts-host');
      if (host) {
        host.hidden = false;
        host.replaceChildren(make('p', err?.message || '读取冲突记录失败', 'v35-diag-meta'));
      }
    }
  }

  async function resolveConflict(conflictId, resolution, btn) {
    if (!conflictId) return;
    if (btn) btn.disabled = true;
    try {
      await requestMesh(`/nodes/sync/conflicts/${encodeURIComponent(conflictId)}/resolve`, {resolution}, 10000);
      if (typeof notice === 'function') notice('已解决同步冲突。');
      const res = await requestMesh('/nodes/sync/conflicts', undefined, 8000);
      lastConflicts = Array.isArray(res) ? res : (Array.isArray(res?.conflicts) ? res.conflicts : []);
      renderConflicts(lastConflicts);
      await refreshSyncStatus();
    } catch (err) {
      if (typeof notice === 'function') notice(err?.message || '解决冲突失败');
      if (btn) btn.disabled = false;
    }
  }

  function bindUi() {
    if (bound) return;
    bound = true;
    node('pair-diag-run-btn')?.addEventListener('click', () => runDiagnostics(false));
    node('pair-diag-fold')?.addEventListener('toggle', ev => {
      if (ev.target.open && !lastDiag && !diagBusy) runDiagnostics(false);
    });
    node('pair-sync-trigger-btn')?.addEventListener('click', () => triggerSync(''));
    node('pair-sync-conflicts-btn')?.addEventListener('click', () => toggleConflicts());
    node('pair-sync-fold')?.addEventListener('toggle', ev => {
      if (ev.target.open && !lastSync) refreshSyncStatus();
    });
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', bindUi, {once: true});
  else bindUi();

  return Object.freeze({
    bindUi,
    runDiagnostics,
    refreshSyncStatus,
    triggerSync,
    toggleConflicts,
    updateSanctuaryOpsSummary,
    getState: () => ({diag: lastDiag, sync: lastSync, conflicts: lastConflicts}),
  });
})();
