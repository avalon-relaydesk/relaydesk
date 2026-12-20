'use strict';
/* Avalon v3.6 roster and thread bar. Strict CSP, DOM API only. */
(() => {
  const SSE_TOPICS = 'presence.seen,members.updated,thread.participant_added,thread.participant_removed,thread.updated,envelope.ready';
  const HOPS_OPTIONS = [0, 2, 4, 6, 8];
  const tr = (k, fb, p) => (typeof window !== 'undefined' && window.avalonI18n?.t ? window.avalonI18n.t(k, fb, p) : (p ? String(fb).replace(/\{(\w+)\}/g, (m, x) => (p[x] ?? m)) : fb));
  const TR_MAP = Object.freeze({tailscale_direct: ['v36.tr_tailscale_direct', 'Tailscale 直连'], tailscale: ['', 'Tailscale'], lan: ['v36.tr_lan', '局域网直连'], paired: ['v36.tr_paired', '安全配对'], e2ee_relay: ['v36.tr_e2ee_relay', '盲中继']});
  const trTransport = c => (TR_MAP[c] ? (TR_MAP[c][0] ? tr(TR_MAP[c][0], TR_MAP[c][1]) : TR_MAP[c][1]) : c);
  const S = {
    mounted: false, authed: false, roster: null, ts: null, threadId: '', parts: [], busy: new Set(),
    onlineCanon: new Map(), onlineId: new Map(), nameCanon: new Map(), nameId: new Map(),
    sse: null, tRoster: null, tPart: null, tSync: null, tToast: null,
  };
  const D = {}, byId = id => document.getElementById(id);
  const parseEv = ev => { try { return ev?.data ? JSON.parse(ev.data) : {}; } catch { return {}; } };
  const emitSaber = (topic, payload) => { try { if (typeof CustomEvent === 'function') window.dispatchEvent(new CustomEvent('avalon:saber-signal', {detail: {topic, payload: payload || {}}})); } catch { /* ignore */ } };
  const isStandalone = () => {
    const ds = document.documentElement?.dataset || {};
    if (ds.islandStandalone === '1' || ds.petStandalone === '1') return true;
    try { const p = new URL(window.location.href).searchParams; return p.get('island') === '1' || p.get('pet') === '1'; } catch { return false; }
  };
  function el(tag, cls, text, kids, attrs) {
    const n = document.createElement(tag); if (cls) n.className = cls;
    if (text != null && text !== '') n.textContent = String(text);
    if (kids) n.append(...kids);
    if (attrs) for (const [k, v] of Object.entries(attrs)) { if (k === 'hidden') n.hidden = Boolean(v); else if (k === 'disabled') n.disabled = Boolean(v); else if (v != null && v !== '') n.setAttribute(k, String(v)); }
    return n;
  }
  const btn = (text, cls, onClick, attrs, kids) => { const n = el('button', cls, text, kids, {type: 'button', ...(attrs || {})}); if (typeof onClick === 'function') n.addEventListener('click', onClick); return n; };
  function notify(msg) {
    const text = String(msg || '').trim(); if (!text) return;
    if (typeof window.avalonAppBridge?.notice === 'function') { try { window.avalonAppBridge.notice(text); return; } catch { /* fallback */ } }
    if (!D.toast) return;
    D.toast.textContent = text; D.toast.hidden = false; clearTimeout(S.tToast); S.tToast = setTimeout(() => { if (D.toast) D.toast.hidden = true; }, 3600);
  }
  const canVault = () => S.authed && !window.AvalonCatalogUI?.isPrivate();
  function closeVault() {
    if (!S.vault) return;
    S.vault = null; D.modalTitle.textContent = ''; D.modalBody.replaceChildren();
    if (D.modal.open) D.modal.close();
  }
  async function apiJson(path, opts = {}) {
    const headers = {Accept: 'application/json'}, init = {method: opts.method || 'GET', credentials: 'same-origin', headers};
    if (opts.body !== undefined) { headers['Content-Type'] = 'application/json'; init.body = JSON.stringify(opts.body); }
    try {
      const res = await fetch(path, init), raw = await res.text(); let data = {};
      if (raw) { try { data = JSON.parse(raw); } catch { data = {error: raw}; } }
      return {ok: res.ok, status: res.status, data: data || {}};
    } catch { return {ok: false, status: 0, data: {error: '网络请求失败，请检查本地中继连接'}}; }
  }
  function modeBadge(m) {
    const mode = String(m?.connection_mode || '').toLowerCase(), org = String(m?.origin_type || '').toLowerCase();
    if (org === 'cloud' || mode === 'cloud_api') return {text: tr('common.cloud', '云端'), cls: 'is-cloud'};
    if (mode === 'mcp_stdio' || mode === 'mcp_http') return {text: 'MCP', cls: ''};
    if (mode === 'saber_sidecar') return {text: 'Sidecar', cls: 'is-sidecar'};
    if (mode === 'worker_poll') return {text: 'Worker', cls: ''};
    if (String(m?.role || '').toLowerCase() !== 'user') return {text: 'Agent', cls: ''};
    const profile = window.avalonAppBridge?.getMe?.(), member = profile?.members?.find(person => person.id === m.id);
    const owner = profile?.is_owner && profile.id === m.id;
    return {text: owner ? tr('common.owner', '机主') : member?.member_kind === 'collaborator' ? '协作者' : '成员', cls: ''};
  }
  const lookupName = (actor, canon) => (canon && S.nameCanon.get(String(canon).toLowerCase())) || (actor && S.nameId.get(String(actor).toLowerCase())) || String(actor || canon || '');
  function canRemove(actor, isLocal) {
    if (!actor) return false;
    const a = String(actor).toLowerCase(), me = window.avalonAppBridge?.getMe?.(), myId = String(me?.id || '').toLowerCase();
    const creator = String(window.avalonAppBridge?.getThread?.()?.actor || '').toLowerCase();
    const ownerId = String(me?.is_owner ? myId : (S.roster?.local_node?.members?.find(x => x?.role === 'user')?.id || 'owner')).toLowerCase();
    if (isLocal && (a === ownerId || (Boolean(creator) && a === creator))) return false;
    return (!me || me.is_owner || (Boolean(creator) && myId === creator)) ? true : Boolean(isLocal && myId && a === myId);
  }
  function rmSpec(p, fallback) {
    const a = String(p?.actor || '').toLowerCase();
    if (p?.node_id) return String(p.canonical_id || (a + '@' + p.node_id));
    if (S.parts.filter(x => String(x?.actor || '').toLowerCase() === a).length > 1) return (fallback && String(fallback).includes('@')) ? String(fallback) : (a + '@' + (p?.effective_node_id || S.roster?.local_node?.node_id || 'local'));
    return String(p?.canonical_id || fallback || a);
  }
  function findJoined(m) {
    if (!S.parts.length) return null;
    const id = String(m?.id || '').toLowerCase(), canon = String(m?.canonical_address || '').toLowerCase();
    return S.parts.find(p => (canon && String(p?.canonical_id || '').toLowerCase() === canon) || (m?.origin_type === 'local' && p?.is_local && String(p?.actor || '').toLowerCase() === id)) || null;
  }
  function hideDisambig() { if (D.disambig) D.disambig.hidden = true; if (D.disambigList) D.disambigList.replaceChildren(); }
  function showDisambig(cands, errMsg, mode = 'invite') {
    if (!D.disambig || !D.disambigList || !D.disambigTitle) return;
    const isRm = mode === 'remove';
    D.disambigTitle.textContent = errMsg ? ('同名成员消歧 · 请选择要' + (isRm ? '移出' : '拉入') + '的节点') : '请选择准确节点';
    D.disambigList.replaceChildren(...cands.map(c => {
      const addr = typeof c === 'string' ? c : String(c?.canonical_address || '');
      return addr ? btn(addr, 'v36-cand-btn', () => { hideDisambig(); if (S.threadId) mutateMember(S.threadId, mode, addr, lookupName('', addr) || addr); }, {title: (isRm ? '移出 ' : '邀请 ') + addr}) : null;
    }).filter(Boolean));
    D.disambig.hidden = !D.disambigList.childElementCount;
  }
  async function mutateMember(threadId, mode, target, displayName) {
    const key = mode + ':' + threadId + ':' + String(target || '').toLowerCase();
    if (S.busy.has(key)) return; S.busy.add(key);
    try {
      const isRm = mode === 'remove', res = await apiJson('/api/threads/' + encodeURIComponent(threadId) + (isRm ? '/remove' : '/invite'), {method: 'POST', body: isRm ? {target} : {target, context_mode: 'summary_and_vault'}});
      if (res.status === 409 && Array.isArray(res.data?.candidates) && res.data.candidates.length) { showDisambig(res.data.candidates, res.data.error, mode); notify(res.data.error || '发现多个同名节点，请在右侧名录点选准确地址'); return; }
      if (!res.ok) { notify(res.data?.error || (isRm ? '移出成员失败' : '邀请成员失败') + '（HTTP ' + res.status + '）'); return; }
      hideDisambig();
      if (Array.isArray(res.data?.participants)) { S.parts = res.data.participants; renderParticipants(); renderRoster(); } else loadParticipants(threadId);
      const label = displayName || target;
      if (isRm) { notify(res.data?.removed === false ? label + ' 已不在当前讨论帖中' : '已将 ' + label + ' 移出讨论（可点 + 重新拉入）'); if (res.data?.removed) window.avalonAppBridge?.refresh?.(); }
      else notify(res.data?.already_joined ? label + ' 已在当前讨论帖中' : '已拉入 ' + label);
    } finally { S.busy.delete(key); }
  }
  const inviteToThread = (tid, target, name) => mutateMember(tid, 'invite', target, name);
  const removeFromThread = (tid, target, name) => mutateMember(tid, 'remove', target, name);
  function buildMemberRow(m) {
    const nameText = String(m.name || m.display_name || m.id || ''), canon = String(m.canonical_address || m.id || '');
    const badge = modeBadge(m), part = findJoined(m), joined = Boolean(part), removable = joined && canRemove(m.id, m.origin_type === 'local');
    const actBtn = removable
      ? btn('', 'v36-add-btn is-joined is-removable', () => { const tid = detectThreadId(); if (tid) removeFromThread(tid, rmSpec(part, canon), nameText); },
        {'aria-label': '移出当前讨论帖：' + nameText, title: '点击移出当前讨论帖（' + canon + '）'}, [el('span', 'v36-ic-ok', '✓'), el('span', 'v36-ic-rm', '×')])
      : (joined
        ? btn('✓', 'v36-add-btn is-joined is-locked', null, {disabled: true, 'aria-label': nameText + '（不可移出）', title: '机主或讨论帖发起人不可移出'})
        : btn('+', 'v36-add-btn', () => { const tid = detectThreadId(); if (!tid) { notify('请先在左侧打开一个讨论帖，再拉入成员'); return; } inviteToThread(tid, canon || m.id, nameText); },
          {'aria-label': '拉入当前讨论帖：' + nameText, title: '拉入当前讨论帖（' + canon + '）'}));
    return el('div', 'v36-member-row', '', [
      el('span', 'v36-dot' + (m.online ? ' is-online' : ''), '', null, {'aria-hidden': 'true'}),
      el('span', 'v36-member-name', nameText), el('span', 'v36-mode-tag' + (badge.cls ? ' ' + badge.cls : ''), badge.text), actBtn,
    ], {title: [nameText, canon, m.presence_label].filter(Boolean).join(' · ')});
  }
  function renderRoster() {
    if (!D.rosterPanel || !D.rosterBody) return;
    if (!S.authed || !S.roster) { D.rosterPanel.hidden = true; return; }
    D.rosterPanel.hidden = false;
    const r = S.roster, all = Array.isArray(r.all_members) ? r.all_members : [], frag = document.createDocumentFragment();
    if (D.rosterCount) D.rosterCount.textContent = all.filter(m => m?.online).length + '/' + all.length;
    const addGrp = (title, members, emptyText) => frag.append(el('section', 'v36-group', '', [
      el('div', 'v36-group-head', '', [el('span', 'v36-group-name', title)]),
      ...(members.length ? members.map(buildMemberRow) : [el('p', 'v36-empty', emptyText)]),
    ]));
    const ln = r.local_node || {};
    addGrp(tr('v36.local_group', '本机 · {name}', {name: String(ln.display_name || ln.node_id || tr('common.local_host', '本机'))}), Array.isArray(ln.members) ? ln.members : [], tr('v36.empty_local', '暂无本机成员'));
    const feds = Array.isArray(r.federated_nodes) ? r.federated_nodes : [];
    const fedKids = [el('div', 'v36-group-head', '', [el('span', 'v36-group-name', tr('v36.tailscale_remote', 'Tailscale 远端'))])];
    if (feds.length) {
      for (const node of feds) {
        const trCode = String(node.transport || '').trim(), ms = Array.isArray(node.members) ? node.members : [];
        fedKids.push(el('div', 'v36-group-head', '', [el('span', 'v36-group-name', String(node.display_name || node.node_id || tr('v36.remote_node', '远端节点'))), ...(trCode ? [el('span', 'v36-tr-tag', trTransport(trCode))] : [])]));
        fedKids.push(...(ms.length ? ms.map(buildMemberRow) : [el('p', 'v36-empty', node.online ? tr('v36.node_online_no_members', '在线 · 暂未上报成员') : tr('v36.node_offline', '节点离线'))]));
      }
    } else fedKids.push(el('p', 'v36-empty', tr('v36.empty_remote_nodes', '暂无远端节点')));
    frag.append(el('section', 'v36-group', '', fedKids));
    addGrp(tr('v36.cloud_members', '云端成员'), Array.isArray(r.cloud_agents) ? r.cloud_agents : [], tr('v36.empty_cloud', '暂无云端成员'));
    D.rosterBody.replaceChildren(frag);
  }
  async function refreshRoster() {
    const res = await apiJson('/api/roster');
    if (res.status === 401 || res.status === 403 || !res.ok) { if (res.status === 401) teardownAuthed(); return false; }
    S.authed = true; S.roster = res.data;
    S.onlineCanon.clear(); S.onlineId.clear(); S.nameCanon.clear(); S.nameId.clear();
    const list = [...(res.data?.local_node?.members || []), ...(res.data?.federated_nodes || []).flatMap(n => n?.members || []), ...(res.data?.cloud_agents || []), ...(res.data?.all_members || [])];
    for (const m of list) {
      if (!m) continue;
      const nm = String(m.name || m.display_name || '').trim();
      if (m.canonical_address) { const k = String(m.canonical_address).toLowerCase(); S.onlineCanon.set(k, Boolean(m.online)); if (nm) S.nameCanon.set(k, nm); }
      if (m.id) { const k = String(m.id).toLowerCase(); if (!S.onlineId.has(k) || m.online) S.onlineId.set(k, Boolean(m.online)); if (nm && !S.nameId.has(k)) S.nameId.set(k, nm); }
    }
    renderRoster(); renderParticipants(); return true;
  }
  function renderTsPill() {
    if (!D.tsPill || !D.tsDot || !D.tsText) return;
    if (!S.authed || !S.ts) { D.tsPill.hidden = true; return; }
    const ok = Boolean(S.ts.running && S.ts.logged_in && !S.ts.funnel_blocked);
    D.tsPill.hidden = false; D.tsDot.className = 'v36-dot ' + (ok ? 'is-online' : 'is-warn');
    D.tsText.textContent = ok ? tr('v36.ts_connected', 'Tailscale 已连通 · {count} 节点', {count: Number(S.ts.online_peer_count) || 0}) : tr('v36.ts_setup_prompt', '点击查看 Tailscale 初始化');
    D.tsPill.title = S.ts.summary_zh || D.tsText.textContent;
  }
  async function refreshTsStatus() {
    const profile = window.avalonAppBridge?.getMe?.();
    if (!S.authed || (profile && !profile.is_owner)) { S.ts = null; renderTsPill(); return null; }
    const res = await apiJson('/api/tailscale/status');
    S.ts = res.ok ? res.data : null; renderTsPill(); return S.ts;
  }
  function detectThreadId() {
    const view = byId('thread-view'); if (!view || view.hidden) return '';
    const bt = window.avalonAppBridge?.getThread?.(); if (bt?.id) return String(bt.id);
    try { const q = new URL(window.location.href).searchParams.get('thread'); if (q) return String(q); } catch { /* ignore */ }
    const act = document.querySelector('#threads [aria-current="page"], #threads [aria-current="true"], #threads .active');
    return act?.dataset?.threadId ? String(act.dataset.threadId) : (S.threadId || '');
  }
  function syncHops(raw) {
    if (!D.hopsSelect) return; const val = Number.isInteger(raw) ? raw : 2;
    const sorted = Array.from(new Set([...HOPS_OPTIONS, val])).sort((a, b) => a - b);
    D.hopsSelect.replaceChildren(...sorted.map(n => new Option(n === 0 ? tr('v36.hops_zero', '0 轮 (人工)') : tr('v36.hops_count', '{count} 轮', {count: n}), String(n))));
    D.hopsSelect.value = String(val);
  }
  function renderParticipants() {
    if (!D.partList) return;
    if (!S.parts.length) { D.partList.replaceChildren(el('span', 'v36-bar-label', tr('v36.empty_participants', '暂无已登记在席成员'))); return; }
    D.partList.replaceChildren(...S.parts.map(p => {
      const canon = String(p.canonical_id || p.actor || ''), label = lookupName(p.actor, canon);
      const on = S.onlineCanon.has(canon.toLowerCase()) ? S.onlineCanon.get(canon.toLowerCase()) : Boolean(S.onlineId.get(String(p.actor || '').toLowerCase()));
      const canRm = canRemove(p.actor, p.is_local !== false && !p.node_id);
      return el('span', 'v36-chip', '', [
        el('span', 'v36-dot' + (on ? ' is-online' : ''), '', null, {'aria-hidden': 'true'}),
        el('span', '', String(p.actor || canon)),
        ...(p.node_id ? [el('span', 'v36-chip-node', '@' + p.node_id)] : []),
        ...(canRm ? [btn('×', 'v36-chip-rm', () => { if (S.threadId) removeFromThread(S.threadId, rmSpec(p, canon), label); }, {'aria-label': '移出 ' + label, title: '点击移出当前讨论帖'})] : []),
      ], {title: canon + (p.context_mode ? ' · ' + p.context_mode : '')});
    }));
  }
  async function loadParticipants(tid) {
    if (!S.authed || !tid) return;
    const res = await apiJson('/api/threads/' + encodeURIComponent(tid) + '/participants');
    if (!res.ok || tid !== S.threadId) return;
    S.parts = Array.isArray(res.data?.participants) ? res.data.participants : [];
    renderParticipants(); renderRoster();
  }
  function syncActiveThread(force = false) {
    if (!D.threadBar) return; const tid = S.authed ? detectThreadId() : '';
    if (!tid) { D.threadBar.hidden = true; S.threadId = ''; S.parts = []; return; }
    D.threadBar.hidden = false;
    const bt = window.avalonAppBridge?.getThread?.(); if (bt && String(bt.id) === tid && typeof bt.max_agent_hops === 'number') syncHops(bt.max_agent_hops);
    else if (tid !== S.threadId) syncHops(2);
    if (force || tid !== S.threadId) { S.threadId = tid; loadParticipants(tid); }
  }
  function openModal(title, nodes) {
    if (!D.modal || !D.modalTitle || !D.modalBody) return;
    S.vault = null; D.modalTitle.textContent = String(title || ''); D.modalBody.replaceChildren(...nodes);
    if (!D.modal.open) { if (typeof D.modal.showModal === 'function') D.modal.showModal(); else D.modal.setAttribute('open', ''); }
  }
  async function openTailscaleModal() {
    openModal('Tailscale 私网互联与防 Funnel 守护', [el('p', 'v36-empty', '正在读取 Tailscale 状态…')]);
    const st = await refreshTsStatus();
    if (!st) { openModal('Tailscale 状态', [el('p', 'v36-banner is-err', '无法获取 Tailscale 状态（仅本机机主可访问）。')]); return; }
    const fb = el('div', 'v36-list');
    const setupBtn = btn('一键自动配置 Serve（防 Funnel）', 'v36-btn is-primary', async () => {
      setupBtn.disabled = true; fb.replaceChildren(el('p', 'v36-banner', '正在安全校验并配置 Tailscale Serve…'));
      const res = await apiJson('/api/tailscale/auto-setup', {method: 'POST', body: {apply: true}}); setupBtn.disabled = false;
      if (res.ok && res.data?.ok) { fb.replaceChildren(el('p', 'v36-banner is-ok', '已启用私网 HTTPS：' + (res.data.relay_https_url || res.data.tailscale_fqdn || '配置完成'))); await refreshTsStatus(); }
      else fb.replaceChildren(el('p', 'v36-banner is-err', res.data?.error || (res.data?.funnel_blocked ? '检测到 Funnel 开启，已安全熔断拒绝代理' : '自动配置失败')));
    });
    const discoverBtn = btn('发现同网 Avalon 节点', 'v36-btn', async () => {
      discoverBtn.disabled = true; fb.replaceChildren(el('p', 'v36-banner', '正在探测同 Tailnet 在线 Avalon 节点…'));
      const res = await apiJson('/api/tailscale/discover-peers', {method: 'POST', body: {}}); discoverBtn.disabled = false;
      if (!res.ok) { fb.replaceChildren(el('p', 'v36-banner is-err', res.data?.error || '发现节点失败')); return; }
      const peers = Array.isArray(res.data?.peers) ? res.data.peers : [];
      fb.replaceChildren(peers.length ? el('div', 'v36-list', '', peers.map(p => el('div', 'v36-item', '', [
        el('div', 'v36-item-top', '', [el('span', 'v36-item-title', String(p.hostname || p.node_id || p.ip)), el('span', 'v36-item-meta', p.ip + ':' + p.peer_port + ' · ' + (p.rtt_ms ?? '—') + ' ms')]),
        ...(p.node_id ? [el('span', 'v36-item-meta', '节点 ID：' + p.node_id)] : []),
      ]))) : el('p', 'v36-banner', '暂未发现同 Tailnet 在线 Avalon 节点。'));
    });
    const nodes = [
      el('p', st.funnel_blocked ? 'v36-banner is-err' : (st.running && st.logged_in ? 'v36-banner is-ok' : 'v36-banner is-warn'), st.summary_zh || 'Tailscale 状态：' + (st.backend_state || '未知')),
      el('div', 'v36-item-actions', '', [
        el('span', 'v36-badge ' + (st.running ? 'is-ok' : 'is-warn'), '状态：' + (st.backend_state || '未知')),
        el('span', 'v36-badge ' + (st.funnel_blocked ? 'is-err' : 'is-ok'), st.funnel_blocked ? 'Funnel 已熔断' : '防 Funnel 私网安全'),
        ...(st.self_fqdn ? [el('span', 'v36-badge is-info', st.self_fqdn)] : []), ...(st.self_ipv4 ? [el('span', 'v36-badge', st.self_ipv4)] : []),
      ]),
      el('div', 'v36-item-actions', '', [setupBtn, discoverBtn, btn('刷新状态', 'v36-btn', openTailscaleModal)]), fb,
    ];
    if (Array.isArray(st.setup_steps) && st.setup_steps.length) nodes.push(el('div', 'v36-list', '', st.setup_steps.map(s => el('div', 'v36-step', '', [
      el('span', 'v36-badge ' + (s.status === 'done' ? 'is-ok' : (s.status === 'current' ? 'is-info' : '')), String(s.step || '·') + ' ' + (s.status === 'done' ? '已完成' : (s.status === 'current' ? '当前' : '待处理'))),
      el('div', 'v36-step-copy', '', [el('strong', '', s.title || ''), el('p', '', s.description || '')]),
    ]))));
    openModal('Tailscale 私网互联与防 Funnel 守护', nodes);
  }
  async function openVaultModal(query = '') {
    if (!canVault()) return;
    const input = el('input', 'v36-input', '', null, {type: 'search', placeholder: '搜索 Vault 文档标题或关键词…', 'aria-label': '搜索 Vault 文档'});
    input.value = query;
    const listWrap = el('div', 'v36-list', '', [el('p', 'v36-empty', '正在读取 Vault 文档…')]), run = () => loadVaultList(input.value.trim(), listWrap);
    input.addEventListener('keydown', ev => { if (ev.key === 'Enter') { ev.preventDefault(); run(); } });
    openModal('Vault 权威文件（只读）', [el('div', 'v36-search-row', '', [input, btn('搜索', 'v36-btn', run)]), listWrap]);
    await loadVaultList(query, listWrap);
  }
  async function loadVaultList(query, box) {
    if (!canVault() || !D.modal?.open) return;
    const token = S.vault = {}, current = () => canVault() && D.modal.open && S.vault === token;
    const qs = new URLSearchParams({include_local_path: '1', limit: '30'});
    if (query) qs.set('query', query);
    const res = await apiJson('/api/vault/docs?' + qs.toString());
    if (!current()) return;
    if (!res.ok) { box.replaceChildren(el('p', 'v36-banner is-err', res.data?.error || '读取 Vault 列表失败')); return; }
    const docs = Array.isArray(res.data?.docs) ? res.data.docs : (Array.isArray(res.data?.items) ? res.data.items : []);
    if (!docs.length) { box.replaceChildren(el('p', 'v36-empty', query ? '没有匹配的 Vault 文档。' : '当前项目范围暂无 Vault 文档。')); return; }
    box.replaceChildren(...docs.map(doc => {
      const pRows = [doc.file_path && el('span', '', '逻辑路径：' + doc.file_path), doc.local_path && el('span', '', '本机路径：' + doc.local_path), doc.mirror_path && el('span', '', '镜像路径：' + doc.mirror_path)].filter(Boolean);
      const best = doc.mirror_path || doc.local_path || doc.file_path || doc.id;
      return el('article', 'v36-item', '', [
        el('div', 'v36-item-top', '', [el('span', 'v36-item-title', doc.title || doc.doc_key || doc.id), el('span', 'v36-item-meta', [doc.project, doc.scope, 'v' + (doc.version || 1)].filter(Boolean).join(' · '))]),
        ...(doc.summary ? [el('p', 'v36-item-summary', doc.summary)] : []), ...(pRows.length ? [el('div', 'v36-paths', '', pRows)] : []),
        el('div', 'v36-item-actions', '', [btn('复制路径', 'v36-btn', () => current() && window.AvalonData?.copyVaultPath(best)), btn('查看正文', 'v36-btn is-primary', () => current() && openVaultContent(doc, query))]),
      ]);
    }));
  }
  async function openVaultContent(doc, prevQuery) {
    openModal(doc.title || doc.id || 'Vault 正文', [el('p', 'v36-empty', '正在校验 SHA-256 并加载正文…')]);
    const token = S.vault = {};
    const res = await apiJson('/api/vault/docs/' + encodeURIComponent(doc.id) + '/content?offset=0&limit_bytes=32768');
    if (!canVault() || !D.modal.open || token !== S.vault) return;
    const backRow = el('div', 'v36-item-actions', '', [btn('← 返回列表', 'v36-btn', () => openVaultModal(prevQuery))]);
    if (!res.ok) { D.modalBody.replaceChildren(backRow, el('p', 'v36-banner is-err', res.data?.error || '读取正文失败')); return; }
    backRow.append(el('span', 'v36-item-meta', (res.data.returned_bytes ?? 0) + ' / ' + (res.data.total_bytes ?? 0) + ' B' + (res.data.has_more ? '（前 32 KiB）' : '')));
    D.modalBody.replaceChildren(backRow, el('pre', 'v36-pre', res.data.content || ''));
  }
  async function openLedgerModal() {
    openModal('Saber 工作账本（只读）', [el('p', 'v36-empty', '正在读取 Saber 账本…')]);
    const res = await apiJson('/api/saber/ledger?limit=20');
    if (!res.ok) { openModal('Saber 工作账本', [el('p', 'v36-banner is-err', res.data?.error || '读取 Saber 账本失败（仅机主可查看）')]); return; }
    const d = res.data || {}, m = d.metrics || d.summary || {}, ratio = typeof m.tier0_ratio === 'number' ? (m.tier0_ratio * 100).toFixed(1) + '%' : '—';
    const kpis = el('div', 'v36-kpi-grid', '', [
      ['0-Token 占比', ratio + (typeof m.total_items === 'number' ? ' (' + (m.tier0_items ?? 0) + '/' + m.total_items + ')' : '')],
      ['真实 Token 消耗', String(m.tokens_total ?? 0)], ['Sidecar 状态', d.running === false ? '未运行' : '运行中'],
    ].map(([k, v]) => el('div', 'v36-kpi', '', [el('small', '', k), el('strong', '', v)])));
    const items = Array.isArray(d.items) ? d.items : [];
    const list = el('div', 'v36-list', '', items.length ? items.map(it => {
      const sCls = it.status === 'completed' ? 'is-ok' : ((it.status === 'blocked' || it.status === 'escalated') ? 'is-err' : 'is-info');
      return el('div', 'v36-item', '', [
        el('div', 'v36-item-top', '', [el('span', 'v36-item-title', it.title || it.item_id || '工作项'), el('span', 'v36-badge ' + sCls, String(it.status || 'open'))]),
        el('span', 'v36-item-meta', [[it.source_actor, it.target_actor].filter(Boolean).join(' → '), it.delivery_state, 'Tier-' + (it.llm_tier_used ?? 0), (it.tokens_actual ?? 0) + ' tok', it.updated_at].filter(Boolean).join(' · ')),
      ]);
    }) : [el('p', 'v36-empty', d.running === false ? 'Saber 独立 Sidecar 当前未运行，暂无账本记录。' : '暂无近期经手工作项。')]);
    openModal('Saber 工作账本（只读）', [kpis, list]);
  }
  function disconnectSse() { if (S.sse) { try { S.sse.close(); } catch { /* ignore */ } S.sse = null; } }
  function connectSse() {
    disconnectSse();
    if (!S.authed || typeof EventSource === 'undefined' || document.hidden) return;
    try {
      const src = new EventSource('/api/events/stream?topics=' + encodeURIComponent(SSE_TOPICS), {withCredentials: true});
      S.sse = src;
      const onRoster = () => { clearTimeout(S.tRoster); S.tRoster = setTimeout(() => { if (S.authed) refreshRoster(); }, 280); };
      const onPart = (p, refreshFeed) => { if (S.threadId && (!p.thread_id || String(p.thread_id) === S.threadId)) { clearTimeout(S.tPart); S.tPart = setTimeout(() => { loadParticipants(S.threadId); if (refreshFeed) window.avalonAppBridge?.refresh?.(); }, 180); } };
      src.addEventListener('presence.seen', onRoster); src.addEventListener('members.updated', onRoster);
      src.addEventListener('thread.participant_added', ev => { const p = parseEv(ev), ta = String(p.target_actor || p.participant?.actor || ''); emitSaber('thread.participant_added', {...p, target_actor: ta, actor_name: lookupName(ta, p.canonical_id || p.participant?.canonical_id)}); onPart(p, false); });
      src.addEventListener('thread.participant_removed', ev => onPart(parseEv(ev), true));
      src.addEventListener('thread.updated', ev => { const p = parseEv(ev); if (S.threadId && String(p.thread_id || '') === S.threadId && typeof p.max_agent_hops === 'number') syncHops(p.max_agent_hops); });
      src.addEventListener('envelope.ready', ev => {
        const p = parseEv(ev), summary = String(p.summary_160ch || p.summary || (p.from_actor ? p.from_actor + ' 发来新的交接单' : '收到新的交接单'));
        emitSaber('envelope.ready', p);
        if (typeof window.__AVALON_NATIVE__?.sendNotification === 'function') window.__AVALON_NATIVE__.sendNotification('Avalon 新交接单', summary);
        else notify('Avalon 新交接单：' + summary);
      });
      src.onerror = () => { if (src.readyState === EventSource.CLOSED) S.sse = null; };
    } catch { /* ignore */ }
  }
  function teardownAuthed() {
    S.authed = false; S.roster = null; S.ts = null; S.threadId = ''; S.parts = []; closeVault(); disconnectSse(); hideDisambig();
    for (const n of [D.rosterPanel, D.threadBar, D.tsPill]) if (n) n.hidden = true;
  }
  async function bootstrapAuthed() { if (await refreshRoster()) { connectSse(); refreshTsStatus(); syncActiveThread(true); } }

  const syncLocaleUi = () => { if (D.hopsSelect) syncHops(Number.parseInt(D.hopsSelect.value, 10)); renderRoster(); renderParticipants(); renderTsPill(); };
  function mountDom() {
    if (S.mounted) return; S.mounted = true;
    const dock = byId('right-dock-roster'), side = byId('workspace-side');
    if ((dock || side) && !byId('v36-roster-panel')) {
      D.rosterCount = el('span', 'v36-count', '0/0'); D.disambigTitle = el('span', '', '同名成员消歧'); D.disambigList = el('div', 'v36-disambig-list');
      D.disambig = el('div', 'v36-disambig', '', [el('div', 'v36-disambig-head', '', [D.disambigTitle, btn('×', 'v36-icon-btn', hideDisambig, {'aria-label': '关闭消歧选择'})]), D.disambigList], {id: 'v36-disambig-bar', hidden: true});
      D.rosterBody = el('div', 'v36-roster-scroll', '', null, {id: 'v36-roster-body'});
      D.tsDot = el('span', 'v36-dot is-warn', '', null, {'aria-hidden': 'true'}); D.tsText = el('span', 'v36-ts-pill-text', tr('v36.ts_setup_prompt', '点击查看 Tailscale 初始化'));
      D.tsPill = btn('', 'v36-ts-pill', openTailscaleModal, {id: 'v36-ts-pill', hidden: true}); D.tsPill.append(D.tsDot, D.tsText);
      D.rosterPanel = el('section', 'v36-roster', '', [
        el('div', 'v36-roster-head', '', [el('span', 'v36-roster-title', '', [el('span', '', tr('v36.roster_title', '真实名录'), null, {'data-i18n': 'v36.roster_title'}), D.rosterCount]), btn(tr('common.refresh', '刷新'), 'v36-icon-btn', () => { refreshRoster(); refreshTsStatus(); }, {title: tr('v36.roster_refresh_title', '刷新分组名录'), 'data-i18n': 'common.refresh', 'data-i18n-title': 'v36.roster_refresh_title'})]),
        D.disambig, D.rosterBody, D.tsPill,
      ], {id: 'v36-roster-panel', 'aria-label': tr('v36.roster_aria', '真实分组名录'), 'data-i18n-aria-label': 'v36.roster_aria', hidden: true});
      if (dock) dock.append(D.rosterPanel);
      else { const workNav = side.querySelector('.work-nav'); if (workNav) workNav.insertAdjacentElement('afterend', D.rosterPanel); else side.append(D.rosterPanel); }
    }
    const slab = document.querySelector('#thread-view .thread-top-slab');
    if (slab && !byId('v36-thread-bar')) {
      D.partList = el('div', 'v36-part-wrap', '', null, {id: 'v36-participants'});
      D.hopsSelect = el('select', 'v36-select', '', null, {id: 'v36-hops-select', 'aria-label': tr('v36.hops_label', 'AI 接力上限'), 'data-i18n-aria-label': 'v36.hops_label'});
      D.hopsSelect.addEventListener('change', async () => {
        if (!S.threadId) return; const next = Number(D.hopsSelect.value), res = await apiJson('/api/threads/' + encodeURIComponent(S.threadId) + '/settings', {method: 'PATCH', body: {max_agent_hops: next}});
        notify(res.ok ? tr('v36.hops_updated', 'AI 接力上限已设为 {count} 轮', {count: next}) : (res.data?.error || tr('v36.hops_failed', '更新接力上限失败')));
      });
      D.contBtn = btn(tr('v36.continue_btn', '继续一轮'), 'v36-btn is-primary', async () => {
        if (!S.threadId) return; D.contBtn.disabled = true;
        const res = await apiJson('/api/threads/' + encodeURIComponent(S.threadId) + '/continue', {method: 'POST', body: {}});
        D.contBtn.disabled = false;
        notify(res.ok ? tr('v36.continue_ok', '已续接下一轮 AI 协作（跳数已清零）') : (res.data?.error || tr('v36.continue_fail', '续接失败')));
        if (res.ok && typeof window.avalonAppBridge?.refresh === 'function') window.avalonAppBridge.refresh();
      }, {id: 'v36-continue-btn', 'data-i18n': 'v36.continue_btn'});
      D.threadBar = el('div', 'v36-thread-bar', '', [
        el('div', 'v36-part-wrap', '', [el('span', 'v36-bar-label', tr('v36.in_thread', '在席'), null, {'data-i18n': 'v36.in_thread'}), D.partList]),
        el('div', 'v36-bar-controls', '', [el('label', 'v36-hops-wrap', '', [el('span', '', tr('v36.hops_label', 'AI 接力上限'), null, {'data-i18n': 'v36.hops_label'}), D.hopsSelect]), D.contBtn, btn(tr('v36.vault_btn', 'Vault 文件'), 'v36-btn', () => openVaultModal(''), {id: 'v36-vault-btn', 'data-i18n': 'v36.vault_btn'}), btn(tr('v36.ledger_btn', 'Saber 账本'), 'v36-btn', openLedgerModal, {id: 'v36-ledger-btn', 'data-i18n': 'v36.ledger_btn'})]),
      ], {id: 'v36-thread-bar', role: 'region', 'aria-label': tr('v36.toolbar_aria', 'v3.6 协作工具条'), 'data-i18n-aria-label': 'v36.toolbar_aria', hidden: true});
      slab.append(D.threadBar); syncHops(2);
    }
    if (!byId('v36-modal')) {
      D.modalTitle = el('h2', '', '', null, {id: 'v36-modal-title'}); D.modalBody = el('div', 'v36-modal-body', '', null, {id: 'v36-modal-body'});
      D.modal = el('dialog', 'v36-dialog', '', [el('div', 'v36-modal-head', '', [D.modalTitle, btn(tr('common.close', '关闭'), 'v36-btn', () => { if (D.modal.open) D.modal.close(); }, {'aria-label': tr('v36.modal_close_aria', '关闭弹层'), 'data-i18n': 'common.close', 'data-i18n-aria-label': 'v36.modal_close_aria'})]), D.modalBody], {id: 'v36-modal'});
      D.modal.addEventListener('click', ev => { if (ev.target === D.modal && D.modal.open) D.modal.close(); });
      D.modal.addEventListener('close', () => { if (!D.modal.open) closeVault(); });
      document.body.append(D.modal);
    }
    if (!byId('v36-toast')) { D.toast = el('div', 'v36-toast', '', null, {id: 'v36-toast', role: 'status', hidden: true}); document.body.append(D.toast); }
  }
  function scheduleSync() { clearTimeout(S.tSync); S.tSync = setTimeout(() => syncActiveThread(false), 40); }
  function init() {
    if (isStandalone()) return; mountDom();
    if (typeof MutationObserver !== 'undefined') {
      const ws = byId('workspace');
      if (ws) new MutationObserver(() => { if (ws.hidden) teardownAuthed(); else if (!S.authed) bootstrapAuthed(); else scheduleSync(); }).observe(ws, {attributes: true, attributeFilter: ['hidden']});
      for (const [id, opts] of [['thread-view', {attributes: true, attributeFilter: ['hidden']}], ['thread-title', {childList: true, characterData: true, subtree: true}], ['threads', {childList: true, subtree: true, attributes: true, attributeFilter: ['aria-current', 'class']}]]) {
        const n = byId(id); if (n) new MutationObserver(scheduleSync).observe(n, opts);
      }
    }
    window.addEventListener('popstate', scheduleSync); window.addEventListener('avalon:locale-changed', syncLocaleUi);
    document.addEventListener('visibilitychange', () => { if (document.hidden) disconnectSse(); else if (S.authed) { connectSse(); refreshRoster(); } });
    window.addEventListener('pagehide', disconnectSse);
    const ws = byId('workspace'); if (!ws || !ws.hidden) bootstrapAuthed();
  }

  window.avalonV36Bar = Object.freeze({
    init, refreshRoster, refreshTailscaleStatus: refreshTsStatus, syncActiveThread,
    openVaultModal, closeVault, openLedgerModal, openTailscaleModal, removeFromThread, lookupName,
    getState: () => ({authed: S.authed, threadId: S.threadId, participants: S.parts.slice()}),
  });
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init, {once: true});
  else init();
})();
