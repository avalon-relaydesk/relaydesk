'use strict';

const byId = id => document.getElementById(id);
function tr(key, fallback, params) {
  if (typeof window !== 'undefined' && window.avalonI18n && typeof window.avalonI18n.t === 'function') {
    return window.avalonI18n.t(key, fallback, params);
  }
  if (!params || typeof params !== 'object') return fallback;
  return String(fallback).replace(/\{([a-zA-Z0-9_]+)\}/g, (m, k) => (
    Object.prototype.hasOwnProperty.call(params, k) && params[k] !== undefined && params[k] !== null ? String(params[k]) : m
  ));
}
function overlayMode(key) {
  try { return new URL(window.location.href).searchParams.get(key) === '1'; }
  catch { return false; }
}
const IS_STANDALONE_ISLAND = overlayMode('island');
const IS_STANDALONE_PET = overlayMode('pet');
const IS_STANDALONE_OVERLAY = IS_STANDALONE_ISLAND || IS_STANDALONE_PET;
const labels = {
  chat: '讨论', dispatch: '派发', queued: '待领取', accepted: '已接单', running: '执行中',
  clarification: '待澄清', clarified: '已澄清', decision: '待用户决策', approved: '已批准',
  declined: '已拒绝', succeeded: '完成回执', failed: '失败', cancelled: '已取消', waiting_peer: '等待同伴', peer_reply: '同伴回复',
  followup: '追问', peer_chat: '成员消息',
  revoked: '已收回', revoked_in_flight: '执行中收回', verified: '已签收', disputed: '存在争议',
};
const ACCEPTANCE_LABELS = {pending: '待验收', verified: '已签收', disputed: '争议'};
const PROOF_TIER_LABELS = {
  bilateral_signed: '双签离线可验',
  relay_signed: '中继签名',
  platform_anchored: '外部平台锚定',
};
const GOV_POLICY_LABELS = {
  human_only: '仅人工合并',
  staged_dev_auto: '开发分支门禁自动合并',
  rollback_after_gate: '门禁失败自动回滚',
};
const actions = {inspect: '只读检查', plan: '统筹方案', permission: '权限调整', release: '生产发布', irreversible: '不可逆变更', product: '产品取舍'};
const avatarColors = ['tide','amber','pine','iris','clay'];
const draftFields = ['target', 'body', 'hint', 'context', 'acceptance', 'action', 'version', 'task-kind', 'peer',
  'chat-intent', 'chat-hint', 'reply-id'];
const drafts = new Map();
const unconfirmed = new Map();
const locked = new Set();
let me = null;
let thread = null;
let selected = '';
let sourceThread = '';
let heroNewSession = false;
let mode = 'chat';
let generation = 0;
let polling = false;
let pollAgain = false;
let timer;
let noticeTimer;
let threadListSnapshot;
let memberSnapshot;
let targetSnapshot;
let offline = false;
window.__avalonWindowVisible = true;

function setNativeWindowVisible(isVisible) {
  const shown = Boolean(isVisible);
  if (window.__avalonWindowVisible === shown) return;
  window.__avalonWindowVisible = shown;
  if (!shown) {
    originReady = false;
    clearTimeout(timer);
    timer = null;
    disconnectEventStream();
    window.avalonSanctuary?.setWindowVisible?.(false);
    window.AvalonAvatarPipeline?.syncAllVisibility?.();
    window.avalonPet?.syncVisibility?.();
  } else {
    window.avalonSanctuary?.setWindowVisible?.(true);
    window.AvalonAvatarPipeline?.syncAllVisibility?.();
    window.avalonPet?.syncVisibility?.();
    if (IS_STANDALONE_OVERLAY) {
      if (me && !sseSource) connectEventStream();
      pollStandaloneOverlay();
    } else if (me) {
      if (!sseSource) connectEventStream();
      refresh();
    }
  }
}
window.__avalonSetWindowVisible = setNativeWindowVisible;

const SVG_NS = 'http://www.w3.org/2000/svg';

function svgGlyph(symbolId, cls = 'glyph') {
  const svg = document.createElementNS(SVG_NS, 'svg');
  svg.setAttribute('class', cls);
  svg.setAttribute('aria-hidden', 'true');
  svg.setAttribute('focusable', 'false');
  const use = document.createElementNS(SVG_NS, 'use');
  const ref = String(symbolId || '');
  use.setAttribute('href', ref.includes('#') ? ref : '/vendor/tabler-sprite.svg#' + ref);
  svg.append(use);
  return svg;
}

async function copyTextSafe(text) {
  const str = String(text ?? '');
  const nativeCopy = window.__AVALON_NATIVE__?.copyText;
  if (typeof nativeCopy === 'function') {
    try {
      const res = await nativeCopy(str);
      if (res !== false) return true;
    } catch {
      /* fall through to navigator.clipboard */
    }
  }
  if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
    await navigator.clipboard.writeText(str);
    return true;
  }
  throw new Error('剪贴板不可用');
}

function el(tag, text, className) {
  const element = document.createElement(tag);
  if (text !== undefined && text !== null) element.textContent = text;
  if (className) element.className = className;
  return element;
}

function button(text, click, className) {
  const result = el('button', text, className);
  result.type = 'button';
  result.addEventListener('click', click);
  return result;
}

function notice(message) {
  clearTimeout(noticeTimer);
  byId('notice').textContent = message;
  byId('notice').hidden = false;
  noticeTimer = setTimeout(() => { byId('notice').hidden = true; }, 5500);
}

async function api(path, data, method, signal = AbortSignal.timeout(12000)) {
  const options = {credentials: 'same-origin', cache: 'no-store', signal};
  if (data !== undefined) {
    options.method = method || 'POST';
    options.headers = {'Content-Type': 'application/json'};
    options.body = JSON.stringify(data);
  } else if (method) {
    options.method = method;
  }
  const response = await fetch('/api' + path, options);
  const rawText = await response.text();
  let value = null;
  if (rawText) {
    try {
      value = JSON.parse(rawText);
    } catch {
      value = null;
    }
  }
  if (!response.ok) {
    const snippet = rawText ? rawText.replace(/\s+/g, ' ').trim().slice(0, 140) : '';
    const msg = (value && typeof value === 'object' && value.error)
      || (snippet ? `中继请求失败 (${response.status}): ${snippet}` : `中继请求失败 (${response.status})`);
    const error = new Error(msg);
    error.status = response.status;
    throw error;
  }
  return value !== null ? value : {};
}

// Keep the same key when the server may already have committed the submitted payload.
async function submit(path, payload) {
  const signature = JSON.stringify([path, payload]);
  let key = unconfirmed.get(signature);
  if (!key) {
    key = crypto.randomUUID ? crypto.randomUUID() : Array.from(crypto.getRandomValues(new Uint8Array(16)), n => n.toString(16).padStart(2, '0')).join('');
    unconfirmed.set(signature, key);
  }
  try {
    const result = await api(path, {...payload, key});
    unconfirmed.delete(signature);
    return result;
  } catch (err) {
    if (err && typeof err.status === 'number' && err.status >= 400 && err.status < 500) {
      unconfirmed.delete(signature);
    }
    throw err;
  }
}

function name(id) { return id === 'relay' ? '协作台' : me?.members.find(person => person.id === id)?.name || id; }

function avatar(id) {
  const hash = Array.from(id || '').reduce((value, ch) => (value * 31 + ch.codePointAt(0)) >>> 0, 0);
  const known = {relay: '↔', dot: 'd', hermes: 'H', 'codex-peer': '›_', 'codex-backend': '›_'};
  const glyph = known[id] ?? (id?.includes('codex') ? '›_' : name(id).slice(0, 1));
  const node = el('span', glyph, 'avatar ' + avatarColors[hash % avatarColors.length]);
  node.setAttribute('aria-hidden','true');
  return node;
}

function time(value, seconds = false) {
  const date = new Date(value);
  if (!value || Number.isNaN(date.getTime())) return '—';
  return date.toLocaleString('zh-CN', {month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', ...(seconds ? {second: '2-digit'} : {}), hour12: false});
}

function pill(status) {
  return el('span', labels[status] || status, 'pill status-' + (Object.hasOwn(labels, status) ? status : 'other'));
}

function addPair(list, title, value) {
  if (value === undefined || value === null || value === '') return;
  list.append(el('dt', title), el('dd', value));
}

function receipt(details) {
  const panel = el('details', null, 'receipt');
  panel.append(el('summary', '查看回执与产物'));
  const metadata = el('details');
  metadata.append(el('summary', '查看会话与产物标识'));
  const refs = el('dl');
  const fields = el('dl');
  for (const [label, value] of [
    ['结论', details.conclusion], ['接单方核验说明', details.verification], ['阻塞', details.blockers],
    ['本地项目', details.project], ['执行器', details.adapter], ['会话', details.session],
    ['会话处理', {new: '新建', resumed: '续接', resume: '续接'}[details.session_mode] || details.session_mode], ['产物标识', details.artifact],
  ]) addPair(['会话', '产物标识'].includes(label) ? refs : fields, label, value);
  metadata.append(refs);
  panel.append(fields, metadata);
  if (typeof details.artifact_body === 'string') {
    const filename = window.AvalonData.filename(details.artifact_name);
    panel.append(button('下载 ' + filename, () => window.AvalonData.download(filename, details.artifact_body)));
  }
  return panel;
}

function resolveRouteProvenance(record, actorId = '') {
  const direct = record?.route_provenance || record?.route_meta || record?.details?.route_provenance || record?.details?.route_meta;
  if (direct && typeof direct === 'object') return direct;
  const rawNodeId = String(record?.node_id || record?.source_node || record?.details?.node_id || '').trim();
  const rawTransport = String(record?.active_transport || record?.transport || record?.details?.transport || '').trim();
  if (rawNodeId || rawTransport) {
    const matched = saberFederatedNodes.find(n => n && n.node_id === rawNodeId);
    return {
      node_id: rawNodeId || matched?.node_id || '',
      node_label: matched?.display_name || rawNodeId || '',
      transport: rawTransport || matched?.active_transport || (rawNodeId && rawNodeId === saberLocalNodeId ? 'local' : ''),
      trust_tier: record?.trust_tier || matched?.trust_tier || '',
      rtt_ms: record?.rtt_ms ?? matched?.ewma_rtt_ms ?? matched?.rtt_ms,
      is_local: Boolean(rawNodeId && rawNodeId === saberLocalNodeId),
    };
  }
  if (actorId && me?.members) {
    const member = me.members.find(m => m.id === actorId);
    if (member?.node_id && member.node_id !== saberLocalNodeId) {
      const matched = saberFederatedNodes.find(n => n && n.node_id === member.node_id);
      return {
        node_id: member.node_id,
        node_label: matched?.display_name || member.node_id,
        transport: matched?.active_transport || 'e2ee_relay',
        trust_tier: matched?.trust_tier || '',
        rtt_ms: matched?.ewma_rtt_ms ?? matched?.rtt_ms,
      };
    }
  }
  return null;
}

function buildTaskTraceSteps(task, allMessages = []) {
  const explicit = Array.isArray(task?.tool_trace) && task.tool_trace.length
    ? task.tool_trace
    : (Array.isArray(task?.trace_steps) && task.trace_steps.length
      ? task.trace_steps
      : (Array.isArray(task?.tool_calls) && task.tool_calls.length ? task.tool_calls : []));
  if (explicit.length) return explicit;
  const steps = [];
  if (task?.enqueued_at) steps.push({label: `任务入队 (${name(task.actor)} → ${name(task.target)})`, status: 'ok', time_label: time(task.enqueued_at, true)});
  if (task?.claimed_at) steps.push({label: `${name(task.target)} 已领取任务`, status: 'ok', time_label: time(task.claimed_at, true)});
  if (task?.started_at) steps.push({label: '开始执行任务', status: 'running', time_label: time(task.started_at, true)});
  const related = Array.isArray(allMessages)
    ? allMessages.filter(m => m && m.task_id === task?.id && !['queued', 'accepted'].includes(m.kind))
    : [];
  for (const m of related) {
    const stepStatus = m.kind === 'succeeded' ? 'ok' : (m.kind === 'failed' || m.kind === 'cancelled') ? 'fail' : (m.kind === 'decision' || m.kind === 'clarification') ? 'warn' : 'running';
    const d = m.details || {};
    const msgCalls = Array.isArray(d.tool_trace) && d.tool_trace.length
      ? d.tool_trace
      : (Array.isArray(d.tool_calls) && d.tool_calls.length ? d.tool_calls : []);
    if (msgCalls.length) {
      for (const tc of msgCalls) {
        steps.push({
          label: tc.tool || tc.label || tc.name || '工具调用',
          status: tc.status || 'ok',
          duration_ms: tc.duration_ms ?? tc.latency_ms ?? tc.elapsed_ms,
          detail: tc.args_summary || tc.detail || tc.summary || tc.command || '',
        });
      }
    } else if (m.kind !== 'running') {
      steps.push({
        label: `${labels[m.kind] || m.kind} · ${name(m.actor)}`,
        status: stepStatus,
        time_label: time(m.at, true),
        detail: d.verification || d.conclusion || '',
      });
    }
  }
  if (task?.finished_at && !steps.some(s => s.status === 'fail' || s.label.includes('完成回执') || s.label.includes('已取消'))) {
    steps.push({
      label: `任务结束 · ${labels[task.status] || task.status}`,
      status: task.status === 'succeeded' ? 'ok' : (task.status === 'failed' || task.status === 'cancelled') ? 'fail' : 'warn',
      time_label: time(task.finished_at, true),
    });
  }
  return steps;
}

function calcTaskDurationMs(task) {
  if (Number.isFinite(Number(task?.latency_ms)) && Number(task.latency_ms) > 0) {
    return Number(task.latency_ms);
  }
  const startRaw = task?.started_at || task?.claimed_at || task?.enqueued_at;
  const endRaw = task?.finished_at;
  if (!startRaw || !endRaw) return null;
  const s = Date.parse(startRaw);
  const e = Date.parse(endRaw);
  if (!Number.isFinite(s) || !Number.isFinite(e) || e < s) return null;
  return e - s;
}

function canControlTask(task) {
  if (!me || !task) return false;
  return Boolean(me.is_owner || me.is_coordinator || task.actor === me.id);
}

function isCancellableTask(task) {
  if (!task || !canControlTask(task)) return false;
  return ['queued', 'accepted', 'running', 'clarification', 'decision', 'waiting_peer'].includes(task.status);
}

function isRetryableTask(task) {
  if (!task || !canControlTask(task)) return false;
  if (!me.is_owner && !me.is_coordinator && me.can_initiate === false) return false;
  return ['failed', 'cancelled'].includes(task.status)
    || (['accepted', 'running'].includes(task.status) && task.lease_state === 'elapsed');
}

async function cancelSingleTask(task, actionButton) {
  if (!task?.id) return false;
  const lock = 'cancel/' + task.id;
  if (locked.has(lock)) return false;
  locked.add(lock);
  if (actionButton) actionButton.disabled = true;
  try {
    await submit('/tasks/' + encodeURIComponent(task.id) + '/cancel', {});
    notice('任务已取消');
    refresh();
    return true;
  } catch (error) {
    report(error);
    return false;
  } finally {
    locked.delete(lock);
    if (actionButton) actionButton.disabled = false;
  }
}

async function retrySingleTask(task, actionButton) {
  if (!task?.id) return false;
  const lock = 'retry/' + task.id;
  if (locked.has(lock)) return false;
  locked.add(lock);
  if (actionButton) actionButton.disabled = true;
  try {
    await submit('/tasks/' + encodeURIComponent(task.id) + '/retry', {});
    notice('已重新派发任务');
    refresh();
    return true;
  } catch (error) {
    report(error);
    return false;
  } finally {
    locked.delete(lock);
    if (actionButton) actionButton.disabled = false;
  }
}

function messageCard(message, tasks, previousActors) {
  const card = el('article', null, 'event');
  card.id = 'message-' + message.id;
  card.tabIndex = -1;
  card.dataset.kind = message.kind;
  const content = el('div', null, 'event-content');
  const header = el('div', null, 'event-head');
  header.append(el('strong', name(message.actor)), pill(message.kind));
  const msgRoute = resolveRouteProvenance(message, message.actor);
  if (msgRoute && window.avalonV35Ui?.buildRouteProvenanceBadge) {
    const rBadge = window.avalonV35Ui.buildRouteProvenanceBadge(msgRoute, {hideLocal: true});
    if (rBadge) header.append(rBadge);
  }
  if (message.target) header.append(el('span', '→ ' + name(message.target), 'event-meta'));
  const clock = el('time', new Date(message.at).toLocaleTimeString('zh-CN', {hour:'2-digit', minute:'2-digit', hour12:false}));
  clock.dateTime = message.at;
  clock.title = message.at;
  header.append(clock);

  const actionsBar = el('div', null, 'event-actions');
  const task = tasks.find(item => item.id === message.task_id);
  if (task) {
    const anchor = el('a', '任务 ' + task.id.slice(0, 8), 'event-action-btn event-task-link');
    anchor.href = '#task-' + encodeURIComponent(task.id);
    anchor.addEventListener('click', event => {
      event.preventDefault();
      revealTask(task.id);
    });
    actionsBar.append(anchor);
  }

  const copyBtn = el('button', null, 'event-action-btn event-copy-btn');
  copyBtn.type = 'button';
  copyBtn.setAttribute('aria-label', '复制原文');
  copyBtn.title = '复制原文';
  const copyLabel = el('span', '复制');
  copyBtn.append(svgGlyph('icon-copy', 'glyph event-action-glyph'), copyLabel);
  let copyResetTimer = 0;
  copyBtn.addEventListener('click', async event => {
    event.stopPropagation();
    try {
      await copyTextSafe(message.text || '');
      clearTimeout(copyResetTimer);
      copyBtn.dataset.copied = '1';
      copyLabel.textContent = '已复制';
      copyResetTimer = setTimeout(() => {
        delete copyBtn.dataset.copied;
        copyLabel.textContent = '复制';
      }, 1800);
    } catch {
      notice('无法访问剪贴板，请手动选中复制。');
    }
  });
  actionsBar.append(copyBtn);

  if (['chat', 'peer_chat', 'dispatch', 'succeeded', 'followup'].includes(message.kind)) {
    const quoteBtn = el('button', null, 'quote-action event-action-btn');
    quoteBtn.type = 'button';
    quoteBtn.title = '引用回复（切换派任务模式也会保留）';
    quoteBtn.append(svgGlyph('icon-reply', 'glyph event-action-glyph'), el('span', '引用'));
    quoteBtn.addEventListener('click', () => {
      byId('reply-id').value = message.id;
      const member = me.members.find(person => person.id === message.actor && person.role === 'agent');
      if (member) targets(member.id);
      configureDiscussion();
      byId('body').focus();
    });
    actionsBar.append(quoteBtn);
  }
  header.append(actionsBar);

  const rawText = String(message.text || '');
  const body = el('div', null, 'event-text md-body');
  body.id = 'text-' + message.id;
  if (window.AvalonMarkdown?.render) {
    window.AvalonMarkdown.render(rawText, body);
  } else {
    body.textContent = rawText;
  }
  content.append(header, body);
  if (rawText.length > 210 || rawText.split('\n').length > 5) {
    card.dataset.long = 'true';
    card.dataset.expanded = 'false';
    const toggle = button('展开全文', () => {
      const expanded = card.dataset.expanded !== 'true';
      card.dataset.expanded = String(expanded);
      toggle.setAttribute('aria-expanded', String(expanded));
      toggle.textContent = expanded ? '收起全文' : '展开全文';
    }, 'expand-message');
    toggle.setAttribute('aria-expanded', 'false');
    toggle.setAttribute('aria-controls', body.id);
    content.append(toggle);
  }
  if (message.parent_id && previousActors.has(message.parent_id)) {
    const parent = button('查看上文 · ' + name(previousActors.get(message.parent_id)), () => jumpMessage(message.parent_id), 'text-control parent-link');
    content.append(parent);
  }
  const details = message.details || {};
  const msgTraceSteps = Array.isArray(details.trace_steps) && details.trace_steps.length
    ? details.trace_steps
    : (Array.isArray(details.tool_calls) && details.tool_calls.length
      ? details.tool_calls
      : (task && ['succeeded', 'failed', 'cancelled'].includes(message.kind) ? buildTaskTraceSteps(task, thread?.messages || []) : []));
  if (msgTraceSteps.length && window.avalonV35Ui?.buildExecutionTraceDetails) {
    const traceFold = window.avalonV35Ui.buildExecutionTraceDetails(msgTraceSteps, {
      title: `执行轨迹 · ${msgTraceSteps.length} 步`,
      statusLabel: labels[message.kind] || message.kind,
      totalMs: details.duration_ms ?? calcTaskDurationMs(task),
      tokens: details.tokens_used,
      routeMeta: msgRoute || resolveRouteProvenance(task, task?.target),
    });
    if (traceFold) content.append(traceFold);
  }
  if (message.kind === 'succeeded' && Object.keys(details).length) content.append(receipt(details));
  card.append(avatar(message.actor), content);
  return card;
}

async function taskResponse(task, route, payload, actionButton) {
  const lock = 'response/' + task.id;
  if (locked.has(lock)) return;
  locked.add(lock);
  actionButton.disabled = true;
  try {
    await submit('/tasks/' + encodeURIComponent(task.id) + '/' + route, payload);
    notice(route === 'clarify' ? '澄清已回原帖' : '决策已记入原帖');
  } catch (error) { report(error); }
  finally {
    locked.delete(lock);
    actionButton.disabled = false;
    refresh();
  }
}

function taskState(task) {
  const state = pill(task.status);
  if (['accepted', 'running'].includes(task.status) && task.lease_state === 'elapsed') {
    state.textContent = '租约已过，等待恢复';
    state.className = 'pill status-clarification';
  } else if (['accepted', 'running'].includes(task.status) && task.lease_state === 'current') {
    state.textContent = task.status === 'accepted' ? '已接单 · 租约有效' : '执行租约有效';
  } else if (task.status === 'running') {
    state.textContent = '已登记执行 · 租约待核对';
  }
  return state;
}

function acceptancePill(task) {
  const st = task?.acceptance_status;
  if (!st || !Object.hasOwn(ACCEPTANCE_LABELS, st)) return null;
  return el('span', ACCEPTANCE_LABELS[st], 'pill status-accept-' + st);
}

function canAcceptTask(task) {
  if (!me || !task || task.status !== 'succeeded' || task.acceptance_status !== 'pending') return false;
  if (task.target === me.id) return false;
  if (task.acceptor_id) return task.acceptor_id === me.id || Boolean(me.is_owner);
  return task.actor === me.id || Boolean(me.is_owner);
}

function hasVerifiableReceipt(task) {
  if (!task || task.status !== 'succeeded') return false;
  return Boolean(task.acceptance_status || task.verifiable_receipt || task.proof_tier || task.receipt_tier || task.has_receipt);
}

async function acceptTask(task, decision, note, actionButton) {
  const lock = 'accept/' + task.id;
  if (locked.has(lock)) return false;
  locked.add(lock);
  if (actionButton) actionButton.disabled = true;
  try {
    const payload = {decision};
    if (note) payload.note = note;
    if (me?.is_owner && task?.acceptor_id && task.acceptor_id !== me.id && task.acceptor_id !== task.actor) {
      payload.override = true;
    }
    await submit('/tasks/' + encodeURIComponent(task.id) + '/accept', payload);
    notice(decision === 'verified' ? '已签收任务验收' : '已标记为争议');
    refresh();
    return true;
  } catch (error) {
    report(error);
    return false;
  } finally {
    locked.delete(lock);
    if (actionButton) actionButton.disabled = false;
  }
}

let disputeTargetTask = null;
function openDisputeDialog(task) {
  const dlg = byId('accept-dispute-dialog');
  if (!dlg || !task) return;
  disputeTargetTask = task;
  byId('accept-dispute-goal').textContent = '任务：' + (task.goal || task.id);
  byId('accept-dispute-note').value = '';
  statusLine('accept-dispute-feedback');
  byId('accept-dispute-submit').disabled = false;
  dlg.showModal();
  byId('accept-dispute-note').focus();
}

let lastReceiptBundle = null;
let receiptRequestSerial = 0;
async function openReceiptDialog(taskId) {
  const dlg = byId('receipt-dialog');
  const body = byId('receipt-dialog-body');
  const copyBtn = byId('receipt-copy-json');
  if (!dlg || !body || !taskId) return;
  const reqId = ++receiptRequestSerial;
  lastReceiptBundle = null;
  if (copyBtn) copyBtn.hidden = true;
  body.replaceChildren(el('p', '正在读取离线可验证回执…', 'muted'));
  statusLine('receipt-dialog-feedback');
  dlg.showModal();
  try {
    const res = await api('/tasks/' + encodeURIComponent(taskId) + '/receipt');
    if (reqId !== receiptRequestSerial || !dlg.open) return;
    const bundle = res?.receipt || res?.verifiable_receipt || res || {};
    lastReceiptBundle = bundle;
    if (copyBtn) copyBtn.hidden = false;
    const tier = bundle.proof_tier || 'relay_signed';
    const top = el('div', null, 'receipt-tier-bar');
    top.append(
      el('span', PROOF_TIER_LABELS[tier] || tier, 'pill status-succeeded'),
      bundle.ledger_seq !== undefined ? el('span', '账本序号 #' + bundle.ledger_seq, 'pill rt-meta-pill') : el('span', '', ''),
    );
    const dl = el('dl', null, 'persona-data receipt-dl');
    for (const [label, value] of [
      ['任务编号', bundle.task_id || taskId],
      ['执行者', bundle.actor ? name(bundle.actor) : ''],
      ['提交时间', bundle.submitted_at ? time(bundle.submitted_at, true) : ''],
      ['请求摘要 (SHA-256)', bundle.request_sha256],
      ['答复摘要 (SHA-256)', bundle.answer_sha256],
      ['中继公钥', bundle.relay_public_key],
      ['中继签名', bundle.relay_signature],
      ['设备公钥', bundle.device_public_key],
      ['设备签名', bundle.device_signature],
      ['外部锚点', bundle.external_anchor ? (typeof bundle.external_anchor === 'string' ? bundle.external_anchor : JSON.stringify(bundle.external_anchor)) : ''],
    ]) addPair(dl, label, value);
    body.replaceChildren(top, dl);
  } catch (error) {
    if (reqId !== receiptRequestSerial || !dlg.open) return;
    body.replaceChildren();
    if (error.status === 404) statusLine('receipt-dialog-feedback', '此任务暂无可验证回执记录。');
    else if (error.status === 401) { dlg.close(); report(error); }
    else statusLine('receipt-dialog-feedback', error.message || '读取回执失败', true);
  }
}

function taskPanel(task, answer) {
  const panel = el('article', null, 'task-panel');
  panel.id = 'task-' + task.id;
  const badgeRow = el('div', null, 'task-badge-row');
  badgeRow.append(taskState(task));
  const accPill = acceptancePill(task);
  if (accPill) badgeRow.append(accPill);
  const taskRoute = resolveRouteProvenance(task, task.target);
  if (taskRoute && window.avalonV35Ui?.buildRouteProvenanceBadge) {
    const rBadge = window.avalonV35Ui.buildRouteProvenanceBadge(taskRoute, {hideLocal: false});
    if (rBadge) badgeRow.append(rBadge);
  }
  panel.append(badgeRow, el('h3', task.goal), el('p', name(task.actor) + ' 派给 ' + name(task.target)));
  const retryOrigin = task.retry_of || task.details?.retry_of;
  if (retryOrigin) {
    panel.append(el('span', `重试自 #${String(retryOrigin).slice(0, 8)}`, 'v35-retry-lineage'));
  }
  if (answer) {
    panel.append(button('查看原帖答复', () => {
      if (drawer === 'detail') closeDrawer(false);
      jumpMessage(answer.id);
    }, 'text-control receipt-jump'));
  }
  if (canAcceptTask(task) || hasVerifiableReceipt(task)) {
    if (canAcceptTask(task) && me?.is_owner && task.acceptor_id && task.acceptor_id !== me.id && task.acceptor_id !== task.actor) {
      panel.append(el('p', `指定验收人为 ${name(task.acceptor_id)}，操作将以机主身份代为接管（Override）。`, 'identity-note'));
    }
    const actRow = el('div', null, 'task-accept-actions');
    if (canAcceptTask(task)) {
      const verifyBtn = button('签收', () => acceptTask(task, 'verified', '', verifyBtn), 'primary compact-btn');
      const disputeBtn = button('标为争议', () => openDisputeDialog(task), 'danger-outline compact-btn');
      actRow.append(verifyBtn, disputeBtn);
    }
    if (hasVerifiableReceipt(task)) {
      actRow.append(button('查看回执', () => openReceiptDialog(task.id), 'quiet compact-btn'));
    }
    panel.append(actRow);
  }
  if (isCancellableTask(task) || isRetryableTask(task)) {
    const ctrlRow = el('div', null, 'v35-task-ctrl-row');
    if (isRetryableTask(task)) {
      const retryBtn = el('button', null, 'primary v35-action-btn');
      retryBtn.type = 'button';
      retryBtn.disabled = locked.has('retry/' + task.id);
      retryBtn.append(svgGlyph('icon-retry', 'glyph'), el('span', retryBtn.disabled ? '重试中…' : '一键重试'));
      retryBtn.addEventListener('click', () => retrySingleTask(task, retryBtn));
      ctrlRow.append(retryBtn);
    }
    if (isCancellableTask(task)) {
      const cancelBtn = el('button', null, 'danger-outline v35-action-btn');
      cancelBtn.type = 'button';
      cancelBtn.disabled = locked.has('cancel/' + task.id);
      cancelBtn.append(svgGlyph('icon-run-stop', 'glyph'), el('span', cancelBtn.disabled ? '取消中…' : '取消任务'));
      cancelBtn.addEventListener('click', () => cancelSingleTask(task, cancelBtn));
      ctrlRow.append(cancelBtn);
    }
    panel.append(ctrlRow);
  }
  if (task.discussion) {
    const step = task.discussion;
    const title = {ask: '牵头人提问', answer: '同伴作答', summary: '会商结论', direct: '单人问答'};
    const round = step.round > 1 ? ' · 第 ' + step.round + ' 轮' : '';
    panel.append(el('p', title[step.stage] + round + (step.peer ? ' · ' + name(step.lead) + ' 与 ' + name(step.peer) : '')));
  }
  const traceSteps = buildTaskTraceSteps(task, thread?.messages || []);
  const traceFold = traceSteps.length && window.avalonV35Ui?.buildExecutionTraceDetails
    ? window.avalonV35Ui.buildExecutionTraceDetails(traceSteps, {
      title: `执行轨迹 · ${traceSteps.length} 步`,
      statusLabel: labels[task.status] || task.status,
      totalMs: calcTaskDurationMs(task),
      routeMeta: taskRoute,
    })
    : null;
  const metaPairs = [
    ['任务编号', task.id], ['项目线索', task.hint], ['上下文', task.context], ['验收标准', task.acceptance],
    ['动作与版本', (actions[task.action] || task.action) + ' / ' + task.version],
    ['验收状态', task.acceptance_status ? (ACCEPTANCE_LABELS[task.acceptance_status] || task.acceptance_status) : ''],
    ['验收人', task.accepted_by ? name(task.accepted_by) : (task.acceptor_id ? name(task.acceptor_id) : '')],
    ['验收时间', task.accepted_at ? time(task.accepted_at, true) : ''],
    ['验收备注', task.acceptance_note],
  ];
  if (!traceFold) {
    metaPairs.push(
      ['入队', time(task.enqueued_at, true)], ['首次领取', time(task.claimed_at, true)],
      ['开始执行', time(task.started_at, true)], ['结束', time(task.finished_at, true)],
    );
  }
  const fields = el('dl');
  for (const [label, value] of metaPairs) addPair(fields, label, value);
  if (traceFold) {
    if (fields.childElementCount) {
      const metaWrap = el('div', null, 'v35-trace-meta-dl');
      metaWrap.append(fields);
      traceFold.append(metaWrap);
    }
    panel.append(traceFold);
  } else {
    const info = el('details');
    info.append(el('summary', '任务详情与时间'), fields);
    panel.append(info);
  }
  const channel = el('section', null, 'channel-replies');
  channel.hidden = true;
  panel.append(channel);
  if (task.status === 'decision' && (me.is_owner ?? me.features?.persona_invites)) {
    panel.append(el('p', '等待机主决定「' + (actions[task.action] || task.action) + '」版本 ' + task.version));
    const choices = el('div', null, 'choice');
    for (const [text, approve] of [['批准', true], ['拒绝', false]]) {
      const control = button(text, () => taskResponse(task, 'decision', {action: task.action, version: task.version, approve}, control));
      choices.append(control);
    }
    panel.append(choices);
  }
  if (task.status === 'clarification' && task.actor === me.id) {
    const form = el('form');
    const label = el('label', '向接单者澄清项目线索');
    const input = el('input');
    input.required = true;
    input.maxLength = 2000;
    input.id = 'clarify-' + task.id;
    label.htmlFor = input.id;
    const control = el('button', '回复澄清');
    form.addEventListener('submit', event => {
      event.preventDefault();
      taskResponse(task, 'clarify', {hint: input.value.trim()}, control);
    });
    form.append(label, input, control);
    panel.append(form);
  }
  return panel;
}

const internalEvents = new Set(['queued', 'accepted', 'running']);
let allEvents = false;
const narrowNav = matchMedia('(max-width: 760px)');
const narrowDetails = matchMedia('(max-width: 1120px)');
let railOpen = false;
let drawer = '';

function collapseNarrowSanctuaryIfOpen() {
  if (window.avalonSanctuary?.getMode?.() === 'sanctuary') {
    window.avalonSanctuary?.setMode?.('focus', false);
  }
}
function syncPanels(focus = false) {
  if (drawer) collapseNarrowSanctuaryIfOpen();
  const layout = document.querySelector('.layout');
  layout.dataset.drawer = drawer;
  layout.dataset.details = String(railOpen);
  byId('nav-scrim').hidden = !drawer;
  byId('open-sidebar').setAttribute('aria-expanded', String(drawer === 'nav'));
  byId('toggle-details').setAttribute('aria-expanded', String(detailsAsDrawer() ? drawer === 'detail' : railOpen));
  if (focus && drawer) byId(drawer === 'nav' ? 'close-sidebar' : 'close-details').focus();
}
function closeDrawer(restore = true) {
  const was = drawer;
  drawer = '';
  syncPanels();
  if (restore && was) byId(was === 'nav' ? 'open-sidebar' : 'toggle-details').focus();
}
function detailsAsDrawer() { return narrowDetails.matches; }
function showDetails(open) {
  const asDrawer = detailsAsDrawer();
  if (asDrawer) drawer = open ? 'detail' : '';
  else railOpen = open;
  syncPanels(open && asDrawer);
  if (!open) byId('toggle-details').focus();
}
function revealTask(id) {
  const panel = byId('task-' + id);
  if (!panel) return;
  showDetails(true);
  panel.querySelector('details').open = true;
  panel.scrollIntoView({block:'nearest'});
  panel.querySelector('summary').focus({preventScroll:true});
}
function chooseEvents(show) {
  allEvents = show;
  byId('show-talk').setAttribute('aria-pressed',String(!show));
  byId('show-events').setAttribute('aria-pressed',String(show));
  byId('feed').dataset.all = String(show);
  for (const row of byId('feed').querySelectorAll('.day-heading')) {
    let sibling = row.nextElementSibling;
    while (sibling?.classList.contains('event') && !show && (internalEvents.has(sibling.dataset.kind) || sibling.dataset.forwarded === 'true')) sibling = sibling.nextElementSibling;
    row.hidden = !sibling?.classList.contains('event');
  }
  const empty = byId('empty-filter');
  if (empty) empty.hidden = show || !!thread?.messages.some(item => !internalEvents.has(item.kind));
}
function renderParticipants(data) {
  const seen = new Set([data.actor]);
  for (const msg of data.messages) { seen.add(msg.actor); if (msg.target) seen.add(msg.target); }
  for (const task of data.tasks) { seen.add(task.actor); seen.add(task.target); }
  seen.delete('relay'); seen.delete(undefined);
  const parent = byId('participants');
  const people = [...seen].map(id => me.members.find(p => p.id === id) || {id, name:name(id)});
  const snapshot = JSON.stringify(people.map(p => [p.id, p.name, p.location, p.role]));
  if (parent.dataset.snapshot === snapshot) return;
  parent.dataset.snapshot = snapshot;
  parent.replaceChildren(...people.map(p => {
    const row = el('div', null, 'person-row');
    const words = el('div');
    words.append(el('strong', p.name), el('small', p.location || (p.id === me.id ? tr('common.owner', '机主') : p.role === 'agent' ? 'Agent' : tr('common.participant', '参与者'))));
    row.append(avatar(p.id), words); return row;
  }));
  byId('participant-count').textContent = people.length;
  byId('participants-section').hidden = !people.length;
}
function renderFeed(data, previous) {
  const feed = byId('feed');
  const nearEnd = feed.scrollHeight - feed.scrollTop - feed.clientHeight < 70;
  if (!previous || previous.messages.length > data.messages.length) feed.replaceChildren();
  const from = feed.querySelectorAll('.event').length;
  if (!data.messages.length) {
    if (!feed.childElementCount) feed.append(el('p', '还没有消息。可以从下方开始讨论或派发任务。', 'muted'));
  } else {
    if (!from) feed.replaceChildren();
    if (from < data.messages.length) {
      const index = new Map(data.messages.map(item => [item.id, item.actor]));
      const byMessage = new Map(data.messages.map(item => [item.id, item]));
      let day = from ? new Date(data.messages[from - 1].at).toLocaleDateString('zh-CN') : '';
      for (const item of data.messages.slice(from)) {
        const date = new Date(item.at);
        const current = date.toLocaleDateString('zh-CN');
        if (current !== day) feed.append(el('h3', date.toLocaleDateString('zh-CN', {month:'long',day:'numeric',weekday:'long'}), 'day-heading'));
        day = current;
        const parent = byMessage.get(item.parent_id);
        if (parent?.kind === 'succeeded' && ['dispatch', 'peer_reply'].includes(item.kind)
            && parent.actor === item.actor && parent.text === item.text) {
          const origin = byId('message-' + parent.id);
          if (origin) origin.dataset.forwarded = 'true';
        }
        feed.append(messageCard(item, data.tasks, index));
      }
      if (!byId('empty-filter')) {
        const hint = el('p', '这里记录了接单进度。切换到「全部记录」查看。', 'muted');
        hint.id = 'empty-filter'; feed.append(hint);
      } else {
        feed.append(byId('empty-filter'));
      }
      chooseEvents(allEvents);
      if (!pendingMessage && (!previous || nearEnd)) requestAnimationFrame(() => { feed.scrollTop = feed.scrollHeight; });
    }
  }
  const container = byId('tasks');
  if (!previous) container.replaceChildren();
  if (!data.tasks.length) {
    if (!container.childElementCount) container.append(el('p', '本帖还没有任务', 'muted'));
  } else {
    container.querySelector(':scope > p')?.remove();
    for (const task of data.tasks) {
      const old = document.getElementById('task-' + task.id);
      const answer = data.messages.findLast(message => message.task_id === task.id && message.kind === 'succeeded'
        && message.actor === task.target && message.target === task.actor);
      const snapshot = JSON.stringify([task, answer?.id]);
      if (old?.dataset.snapshot === snapshot) continue;
      const next = taskPanel(task, answer);
      next.dataset.snapshot = snapshot;
      if (old) {
        const oldDetails = old.querySelectorAll('details');
        const nextDetails = next.querySelectorAll('details');
        oldDetails.forEach((d, idx) => {
          if (nextDetails[idx]) nextDetails[idx].open = d.open;
        });
        old.replaceWith(next);
      } else container.prepend(next);
    }
  }
  byId('task-count').textContent = data.tasks.length;
  renderParticipants(data);
  if (typeof renderActiveFleetDock === 'function') renderActiveFleetDock();
}

// The source channel can deliver text before its author is independently verified.
// Keep channel observations out of the member-authored message and receipt counts.
async function readChannelReplies(epoch, data) {
  if (!me.is_owner || !me.features?.personal_dispatch) return;
  let dispatch;
  try {
    dispatch = await api('/dispatch');
  } catch (error) {
    if (error.status !== 403 && error.status !== 404) throw error;
    dispatch = {};
  }
  if (epoch !== generation || view !== 'discussion' || selected !== data.id) return;
  const entries = (dispatch.channel_replies || []).filter(item => item.thread_id === data.id
    && item.source === 'ChatGPT Space' && item.status === 'unverified' && typeof item.text === 'string');
  for (const task of data.tasks) {
    const section = byId('task-' + task.id)?.querySelector('.channel-replies');
    if (!section) continue;
    const replies = entries.filter(item => item.task_id === task.id);
    const signature = JSON.stringify(replies);
    if (section.dataset.snapshot === signature) continue;
    const previous = new Set([...section.querySelectorAll('details[open]')].map(row => row.dataset.entry));
    section.dataset.snapshot = signature;
    section.hidden = replies.length === 0;
    section.replaceChildren(...replies.map(item => {
      const row = el('details');
      row.dataset.entry = JSON.stringify([item.at, item.text]);
      row.open = previous.has(row.dataset.entry);
      row.append(el('summary', 'Space 回信 · 来源待核验'), el('small', time(item.at, true)), el('p', item.text));
      return row;
    }));
    const sent = data.messages.findLast(item => item.task_id === task.id && item.kind === 'dispatch');
    const message = sent && byId('message-' + sent.id);
    if (!message) continue;
    message.querySelector('.channel-jump')?.remove();
    if (replies.length) {
      message.lastElementChild.append(button('Space 回信 · 来源待核验', () => {
        revealTask(task.id);
        const first = section.querySelector('details');
        first.open = true;
        first.querySelector('summary').focus();
      }, 'channel-jump'));
    }
  }
}

const navDropdownOpen = {discussion: true, roundtable: false};

function syncNavDropdowns() {
  for (const key of ['discussion', 'roundtable']) {
    const open = Boolean(navDropdownOpen[key]);
    const tree = byId('nav-tree-' + key);
    const sub = byId('nav-sub-' + key);
    const btn = byId(key + '-nav');
    if (tree) tree.dataset.expanded = String(open);
    if (sub) sub.hidden = !open;
    if (btn) btn.setAttribute('aria-expanded', String(open));
  }
}

function setNavDropdown(key, open) {
  if (!Object.hasOwn(navDropdownOpen, key)) return;
  navDropdownOpen[key] = Boolean(open);
  syncNavDropdowns();
}

function toggleNavDropdown(key) {
  if (!Object.hasOwn(navDropdownOpen, key)) return;
  navDropdownOpen[key] = !navDropdownOpen[key];
  syncNavDropdowns();
}

function updateSideFootStatus() {
  const btn = byId('side-foot-status'), textEl = byId('side-foot-text');
  if (!btn || !textEl) return;
  const masked = window.AvalonCatalogUI?.isPrivate();
  const host = window.location.host;
  const agents = (me?.members || []).filter(m => m.role === 'agent');
  const online = agents.filter(m => m.recent).length;
  const gw = window.avalonGateway?.getSnapshot?.();
  const cooling = window.avalonGateway?.countCooling?.() || 0;
  const down = offline || lastSyncState === 'error';
  const title = down ? '中继连接中断' : '工作台';
  btn.classList.toggle('is-off', down);
  btn.classList.toggle('is-warn', !down && Boolean(gw?.running && cooling));
  textEl.textContent = masked ? '隐私演示中' : title + (host ? ' · ' + host : '');
  btn.title = masked ? '隐私演示已隐藏地址' : [
    title + ' ' + host, online + '/' + agents.length + ' Agent 在线',
    gw?.running && '模型网关在线 · ' + (gw.endpoints?.openai || gw.port),
    gw?.running && cooling > 0 && cooling + ' 个节点冷却中',
  ].filter(Boolean).join(' · ');
}
window.addEventListener('avalon:catalog-privacy', updateSideFootStatus);

function renderMembers() {
  if (!me) return;
  const snapshot = JSON.stringify(me.members);
  const changed = memberSnapshot !== snapshot;
  if (changed) memberSnapshot = snapshot;
  updateSideFootStatus();
  const host = byId('members');
  if (!host || !changed) return;
  const rtOnly = Boolean(me.features?.roundtable_only);
  const ordered = (me.members || []).slice().sort((a, b) => {
    if (a.id === me.id) return -1;
    if (b.id === me.id) return 1;
    const aHuman = a.role === 'user' ? 0 : 1;
    const bHuman = b.role === 'user' ? 0 : 1;
    if (aHuman !== bHuman) return aHuman - bHuman;
    return String(a.name || a.id || '').localeCompare(String(b.name || b.id || ''), 'zh-CN');
  });
  host.replaceChildren(...ordered.map(person => {
    const isHuman = person.role === 'user';
    const isByoa = person.member_kind === 'byoa_agent' || Boolean(person.principal_actor);
    const clickableAgent = !isHuman && !rtOnly && Boolean(me.is_owner);
    const cls = isHuman
      ? 'member is-human-member'
      : (clickableAgent ? 'member member-button is-agent-member' : 'member is-agent-member');
    const line = clickableAgent ? button(null, () => {
      cardId = person.id;
      setView('grants');
    }, cls) : el('div', null, cls);
    const detail = el('div', null, 'member-detail-col');
    const nameRow = el('div', null, 'member-name-row');
    nameRow.append(el('span', person.name || person.id, 'member-display-name'));
    if (isHuman) {
      const roleTag = person.is_owner ? tr('common.owner', '机主') : tr('common.collaborator', '协作者');
      nameRow.append(el('span', roleTag, 'member-kind-tag is-human'));
    } else if (isByoa) {
      nameRow.append(el('span', 'BYOA', 'member-kind-tag is-byoa'));
    } else {
      nameRow.append(el('span', 'AI', 'member-kind-tag is-agent'));
    }
    let presence = person.recent ? '在线' : '离线';
    if (person.id === me.id) presence = '本机';
    else if (person.pairing_status === 'paired' && Object.hasOwn(person, 'last_seen')) {
      presence = person.recent ? '在线' : person.last_seen ? '离线' : '待轮询';
    }
    const grantBadge = {expired: '已到期', revoked: '已收回', unconnected: '待接入', 'code-expired': '已过期', pending: '待配对'}[person.grant_status ?? person.pairing_status];
    const ownerNote = isByoa && person.principal_actor ? `归属 ${name(person.principal_actor)}` : '';
    detail.append(nameRow, el('small', [presence, ownerNote, person.location, grantBadge].filter(Boolean).join(' · ')));
    const dot = el('span', '', 'member-dot ' + (person.id === me.id || person.recent ? 'is-online' : 'is-offline'));
    dot.setAttribute('aria-hidden', 'true');
    line.append(avatar(person.id), detail, dot);
    if (me.is_owner && person.windows_receiver) {
      const row = el('div', null, 'windows-member-row');
      row.append(line, button('Windows 接入', () => openWindowsReceiver(person.id), 'text-control'));
      return row;
    }
    return line;
  }));
}

let windowsReview = null;
let windowsRequest = 0;

function showWindowsReview(record) {
  windowsReview = record;
  const device = byId('windows-device');
  device.replaceChildren();
  addPair(device, '接单成员', record.actor);
  addPair(device, '项目范围', record.scope);
  addPair(device, '接单原帖', threads.find(post => post.id === record.post)?.title || record.post);
  addPair(device, '设备指纹', record.fingerprint);
  byId('windows-instruction').value = record.windows_instruction;
  byId('windows-trust').hidden = record.status !== 'eligible';
  byId('windows-trusted').hidden = record.status !== 'trusted';
  byId('windows-confirm').disabled = false;
  byId('windows-review').hidden = false;
}

async function openWindowsReceiver(actor) {
  const request = ++windowsRequest;
  windowsReview = null;
  byId('windows-review').hidden = true;
  byId('windows-dialog').showModal();
  statusLine('windows-feedback', '正在核对已发布的安装包和设备绑定…');
  try {
    const record = await api('/windows-receivers/' + encodeURIComponent(actor));
    if (request !== windowsRequest) return;
    showWindowsReview(record);
    statusLine('windows-feedback');
  } catch (error) {
    if (request !== windowsRequest) return;
    if (error.status === 401) report(error);
    else statusLine('windows-feedback', error.message, true);
  }
}

byId('windows-close').addEventListener('click', () => byId('windows-dialog').close());
byId('windows-dialog').addEventListener('close', () => {
  windowsRequest++;
  windowsReview = null;
  byId('windows-instruction').value = '';
  byId('windows-device').replaceChildren();
  byId('windows-review').hidden = true;
});
byId('windows-copy').addEventListener('click', async () => {
  const field = byId('windows-instruction');
  const request = windowsRequest;
  try {
    await copyTextSafe(field.value);
    if (request === windowsRequest) statusLine('windows-feedback', '已复制，可粘贴到目标 Windows Codex 聊天。');
  } catch {
    if (request !== windowsRequest) return;
    field.focus();
    field.select();
    statusLine('windows-feedback', '已选中整段指令。请用系统复制，再粘贴到目标 Windows Codex 聊天。');
  }
});
byId('windows-confirm').addEventListener('click', async () => {
  const record = windowsReview;
  if (!record || byId('windows-confirm').disabled) return;
  const request = windowsRequest;
  byId('windows-confirm').disabled = true;
  try {
    const result = await api('/windows-receivers/' + encodeURIComponent(record.actor),
      {revision: record.revision, fingerprint: record.fingerprint});
    if (request !== windowsRequest) return;
    showWindowsReview(result);
    statusLine('windows-feedback', '设备授权已更新。');
  } catch (error) {
    if (request !== windowsRequest) return;
    if (error.status === 401) report(error);
    else {
      const stale = [403,404,409].includes(error.status);
      byId('windows-confirm').disabled = stale;
      statusLine('windows-feedback', stale ? error.message + '。请关闭后重新打开核对。' : '尚未收到确认，可原样重试。', true);
    }
  }
});

function renderList() {
  const threadsNode = byId('threads');
  if (!threadsNode) return;
  const query = (byId('thread-search')?.value || '').trim().toLowerCase();
  const snapshot = JSON.stringify([view, selected, query, threads, originItems, originError]);
  if (threadListSnapshot === snapshot) return;
  threadListSnapshot = snapshot;
  const found = threads.filter(item => (item.title + ' ' + item.scope).toLowerCase().includes(query));
  const rows = found.map(item => {
    const link = button(null, () => openThread(item.id), 'thread-link');
    link.append(el('span', item.title, 'thread-link-title'));
    link.title = item.title + ' · ' + item.scope + ' · ' + time(item.updated_at);
    link.setAttribute('aria-current', String(view === 'discussion' && !originDialog && item.id === selected));
    link.append(el('small', time(item.updated_at) + ' · ' + item.scope));
    return link;
  });
  const entry = originEntry(query);
  if (entry) rows.unshift(entry);
  if (!rows.length) rows.push(el('p', query ? '没有匹配的讨论帖' : '暂无讨论帖', 'muted'));
  threadsNode.replaceChildren(...rows);
}

function availableForThread(person, scope) {
  const ended = ['revoked', 'expired', 'code-expired', 'unconnected', 'unauthorized'];
  return person.role === 'agent' && Array.isArray(person.scopes) && person.scopes.includes(scope)
    && !ended.includes(person.grant_status ?? person.pairing_status);
}

function canAssignAnother(person) {
  return !!person && !person.task_bound && person?.pairing_policy !== 'single'
    && !['pending','unconnected','revoked','expired','code-expired'].includes(person?.grant_status ?? person?.pairing_status);
}

function targets(preferred) {
  if (!thread || !me) return;
  const agents = me.members.filter(person => availableForThread(person, thread.scope) && (mode === 'chat' || canAssignAnother(person)));
  const snapshot = JSON.stringify([mode, thread.scope, agents.map(x => [x.id, x.name, x.pairing_policy, x.pairing_status, x.grant_status, x.task_bound])]);
  const field = byId('target');
  if (snapshot !== targetSnapshot) {
    const value = preferred ?? field.value;
    targetSnapshot = snapshot;
    const opts = agents.map(person => new Option('@' + person.name, person.id));
    if (mode === 'chat') opts.unshift(new Option('本帖成员', ''));
    field.replaceChildren(...opts);
    if (opts.some(option => option.value === value)) field.value = value;
    configureDiscussion();
  } else if (preferred !== undefined && [...field.options].some(x => x.value === preferred)) field.value = preferred;
}

function currentDraft() { return Object.fromEntries(draftFields.map(id => [id, byId(id).value])); }

function configureDiscussion(preferred) {
  const kind = byId('task-kind').value;
  const consult = kind === 'consult' && mode === 'task';
  const peer = byId('peer');
  const previous = preferred ?? peer.value;
  const members = (me?.members || []).filter(a => availableForThread(a, thread?.scope) && canAssignAnother(a));
  const target = byId('target');
  for (const opt of target.options) opt.disabled = consult && !members.some(m => m.id === opt.value);
  if (consult && target.selectedOptions[0]?.disabled) target.value = members[0]?.id || '';
  const agents = members.filter(a => a.id !== target.value);
  peer.replaceChildren(...agents.map(a => new Option(name(a.id), a.id)));
  if (agents.some(a => a.id === previous)) peer.value = previous;
  byId('peer-field').hidden = !consult;
  peer.required = consult;
  byId('action').disabled = mode === 'task' && kind !== 'task';
  if (byId('action').disabled) byId('action').value = 'inspect';
  if (consult) byId('compose-hint').textContent = tr('composer.hint_consult', '接收者先提问，同伴回答后由接收者汇总。');
  else if (mode === 'task') byId('compose-hint').textContent = tr('composer.hint_task', '接收者将在本机选择项目与会话');
  const directed = mode === 'chat' && Boolean(target.value);
  const assignment = byId('chat-intent').querySelector('option[value="question"]');
  assignment.disabled = directed && !canAssignAnother(me.members.find(person => person.id === target.value));
  if (assignment.disabled) byId('chat-intent').value = 'note';
  const ask = directed && byId('chat-intent').value === 'question';
  byId('chat-delivery').hidden = !directed;
  byId('chat-project').hidden = !ask;
  byId('chat-hint').required = ask;
  const quoted = thread?.messages.find(m => m.id === byId('reply-id').value);
  byId('reply-preview').hidden = !quoted;
  byId('reply-label').textContent = quoted
    ? (mode === 'task' ? '引用背景 · ' : '') + name(quoted.actor) + ' · ' + quoted.text.slice(0, 100)
    : '';
  if (mode === 'chat') {
    byId('send').textContent = ask ? tr('composer.send_question', '发送提问') : tr('composer.send', '发送消息');
    byId('compose-hint').textContent = ask
      ? tr('composer.hint_question', '对方收到问题后会以自己的身份回到本帖。')
      : tr('composer.hint_as', '以 {name} 的身份发到原帖', {name: name(me.id)});
    if (ask && !byId('chat-hint').value) {
      const prior = thread?.tasks.findLast(item => item.target === target.value && item.hint);
      byId('chat-hint').value = prior?.hint || (thread?.scope === 'demo' ? 'relay-sample' : '');
    }
  }
}
byId('chat-intent').addEventListener('change', () => configureDiscussion());
byId('cancel-reply').addEventListener('click', () => {
  byId('reply-id').value = '';
  configureDiscussion();
});
byId('task-kind').addEventListener('change', () => configureDiscussion());
byId('target').addEventListener('change', () => configureDiscussion());

function saveDraft() { if (thread && thread.id === selected) drafts.set(thread.id + '/' + mode, currentDraft()); }

function loadDraft() {
  const draft = drafts.get(selected + '/' + mode) || {};
  targets(draft.target ?? (mode === 'task' ? undefined : ''));
  for (const id of draftFields.filter(id => id !== 'target')) {
    byId(id).value = draft[id] ?? ({action: 'inspect', version: 'v1', 'task-kind': 'task', 'chat-intent': 'note'}[id] || '');
  }
  configureDiscussion(draft.peer);
}

function configureMode(next) {
  mode = next;
  const task = mode === 'task';
  byId('chat-tab').setAttribute('aria-pressed', String(!task));
  byId('task-tab').setAttribute('aria-pressed', String(task));
  byId('task-fields').hidden = !task;
  byId('sample-fill').hidden = !task || thread?.scope !== 'demo';
  for (const id of ['hint', 'acceptance', 'version']) byId(id).required = task;
  byId('target').required = task;
  byId('body-label').textContent = task ? tr('composer.task_goal', '任务目标') : tr('composer.body_label', '消息');
  byId('body').placeholder = task ? tr('composer.task_goal_placeholder', '描述需要接收者完成的工作') : tr('composer.body_placeholder', '在原帖讨论…');
  byId('compose-hint').textContent = task ? tr('composer.hint_task', '接收者将在本机选择项目与会话') : tr('composer.hint_default', '提及助手只会发送消息');
  byId('send').textContent = task ? tr('composer.send_task', '派发任务') : tr('composer.send', '发送消息');
}

function openThread(id, message = '', {requireVisible = false} = {}) {
  leaveOriginInbox();
  sourceThread = requireVisible ? id : '';
  closeMentionPopover();
  heroNewSession = false;
  if (selected !== id) {
    saveDraft();
    generation++;
    selected = id;
    thread = null;
    lastAmbientTelemetry = null;
    lastAmbientFetchAt = 0;
    byId('thread-view').hidden = true;
    byId('empty-thread').hidden = true;
    byId('tasks').replaceChildren();
    byId('task-count').textContent = '0';
    byId('participants-section').hidden = true; byId('participants').removeAttribute('data-snapshot');
  }
  pendingMessage = message;
  setView('discussion');
  updateStageCurtain();
}

function enterHeroNewSession() {
  leaveOriginInbox();
  sourceThread = pendingMessage = '';
  closeMentionPopover();
  saveDraft();
  heroNewSession = true;
  selected = '';
  thread = null;
  generation++;
  setView('discussion', false);
  byId('thread-view').hidden = true;
  byId('empty-thread').hidden = false;
  byId('participants-section').hidden = true;
  byId('participants').removeAttribute('data-snapshot');
  byId('tasks').replaceChildren(el('p', '开启新讨论后可查看本帖任务', 'muted'));
  byId('task-count').textContent = '0';
  syncHeroStarterPills();
  threadListSnapshot = undefined;
  renderList();
  updateStageCurtain();
  const input = byId('hero-topic-input');
  if (input) {
    input.value = '';
    requestAnimationFrame(() => input.focus());
  }
}

function syncHeroStarterPills() {
  const rtPill = byId('hero-pill-roundtable');
  if (rtPill) {
    rtPill.hidden = typeof avalonRoundtable === 'undefined'
      || !(me?.features?.roundtables || me?.features?.structured_handoffs);
  }
  const deskPill = byId('hero-pill-desk');
  if (deskPill) {
    deskPill.hidden = !personalEnabled() || !me?.features?.personal_dispatch;
  }
}

function isRoundtableOnlyUser(profile = me) { return Boolean(profile?.features?.roundtable_only || profile?.is_collaborator); }

function canUseThreads(profile = me) {
  return Boolean(profile) && profile.features?.threads !== false && !isRoundtableOnlyUser(profile);
}

function canUseActivity(profile = me) {
  return Boolean(profile) && profile.features?.activity !== false && !isRoundtableOnlyUser(profile);
}

function canUseGrants(profile = me) { return Boolean(profile) && !isRoundtableOnlyUser(profile); }

function applyRoleNavigation() {
  if (!me) return;
  const rtOnly = isRoundtableOnlyUser(me);
  const showDiscussion = canUseThreads(me);
  const showActivity = canUseActivity(me);
  const showGrants = canUseGrants(me);

  if (byId('nav-tree-discussion')) byId('nav-tree-discussion').hidden = !showDiscussion;
  if (byId('discussion-nav')) byId('discussion-nav').hidden = !showDiscussion;
  if (byId('new-thread')) byId('new-thread').hidden = !showDiscussion;

  byId('desk-nav').hidden = rtOnly || !personalEnabled() || !me.features?.personal_dispatch;
  const hideRt = typeof avalonRoundtable === 'undefined'
    || !(me.features?.roundtables || me.features?.structured_handoffs || rtOnly);
  byId('roundtable-nav').hidden = hideRt;
  const canCreateRt = !hideRt && !rtOnly && Boolean(me.is_owner || me.is_coordinator || (me.scopes || []).length > 0);
  if (byId('nav-rt-new')) byId('nav-rt-new').hidden = !canCreateRt;
  if (byId('nav-tree-roundtable')) byId('nav-tree-roundtable').hidden = hideRt;

  if (byId('grants-nav')) byId('grants-nav').hidden = !showGrants;
  if (byId('activity-nav')) byId('activity-nav').hidden = !showActivity;
  const sysGroupEl = byId('nav-group-system');

  byId('allowances-nav').hidden = rtOnly || typeof avalonAllowances === 'undefined' || !me.features?.allowances;
  byId('agents-nav').hidden = rtOnly || typeof avalonAgents === 'undefined' || !me.features?.agents;
  byId('gateway-nav').hidden = rtOnly || typeof avalonGateway === 'undefined' || !me.features?.gateway;
  byId('gw-shortcuts').hidden = byId('gateway-nav').hidden || !window.AvalonGatewayCatalog;
  byId('connections-nav').hidden = !window.AvalonLinkStatus?.allowed();
  if (sysGroupEl) sysGroupEl.hidden = !showGrants && !showActivity && byId('agents-nav').hidden && byId('connections-nav').hidden;
  byId('nav-group-ops').hidden = byId('gw-insights').hidden = byId('gateway-nav').hidden;
  byId('nav-group-observe').hidden = byId('gateway-nav').hidden && byId('allowances-nav').hidden;
  window.AvalonExtensions?.syncNavigation();
  window.AvalonData?.syncNavigation();
  const layoutEl = document.querySelector('.layout');
  if (layoutEl) {
    layoutEl.dataset.personal = String(!byId('desk-nav').hidden);
    layoutEl.dataset.roundtableOnly = String(rtOnly);
  }
  byId('invite-persona').hidden = rtOnly || !(me.features?.persona_invites && canInvite);
  for (const id of ['create-custom-member', 'appearance-manage-members', 'agents-pair-btn',
    'grants-pair-btn', 'top-pair-btn', 'side-pair-btn', 'hero-star-ring-pair-btn']) {
    if (byId(id)) byId(id).hidden = rtOnly || !me.is_owner;
  }
  window.AvalonNavPreferences?.sync(me);
}

async function refreshProfile() {
  const epoch = generation, profile = await api('/me');
  if (epoch !== generation || !me) return false;
  // Cookies are shared by tabs. Discard the previous account's DOM, drafts and pending requests.
  if (me.id !== profile.id || me.is_owner !== profile.is_owner || me.is_collaborator !== profile.is_collaborator) {
    loggedOut();
    location.reload();
    return false;
  }
  if (me.features?.workspace_data && (!profile.features?.workspace_data ||
      JSON.stringify(me.scopes) !== JSON.stringify(profile.scopes))) window.AvalonData?.reset();
  me = profile;
  if (['library','artifacts'].includes(view) && !window.AvalonData?.allowed(view)) setView('discussion');
  if (view === 'connections' && !window.AvalonLinkStatus?.allowed()) setView('discussion');
  return true;
}

async function refresh() {
  if (!me || window.__avalonWindowVisible === false) return;
  if (polling) { pollAgain = true; return; }
  clearTimeout(timer);
  polling = true;
  const epoch = generation;
  try {
    if (!await refreshProfile() || epoch !== generation) return;
    const rtOnly = isRoundtableOnlyUser(me);
    const allowThreads = canUseThreads(me);
    if (allowThreads) {
      const [list] = await Promise.all([api('/threads'), !originReady && refreshOriginInbox(epoch)]);
      if (epoch !== generation) return;
      threads = Array.isArray(list?.threads) ? list.threads : [];
    } else {
      threads = [];
      clearOriginInbox();
    }
    applyRoleNavigation();
    renderMembers();
    renderAppearanceCustomForms();
    syncHeroStarterPills();
    if (rtOnly && view !== 'roundtable') {
      setView('roundtable', false);
    }
    if (sourceThread && view === 'discussion' && !threads.some(item => item.id === sourceThread)) {
      enterHeroNewSession();
      notice('该原帖已不可见，未打开其他讨论。');
      return;
    }
    if (heroNewSession || !allowThreads) {
      selected = '';
    } else if (!threads.some(item => item.id === selected)) {
      selected = threads[0]?.id || '';
    }
    renderList();
    if (view === 'discussion' && allowThreads) {
      const id = selected;
      if (id) {
        const data = await api('/threads/' + encodeURIComponent(id));
        if (epoch !== generation || selected !== id) return;
        sourceThread = '';
        const previous = thread?.id === data.id ? thread : null;
        thread = data;
        byId('scope').textContent = data.scope;
        byId('thread-title').textContent = data.title;
        byId('thread-meta').textContent = name(data.actor) + ' 发起于 ' + time(data.created_at) + ' · ' + data.messages.length + ' 条记录';
        window.avalonCommunity?.bindThread(data);
        renderFeed(data, previous);
        if (!previous) { configureMode('chat'); loadDraft(); }
        else targets();
        const url = new URL(window.location.href);
        if (url.searchParams.get('thread') !== id) {
          url.searchParams.set('thread', id);
          history.replaceState(null, '', url);
        }
      } else {
        thread = null;
        byId('participants-section').hidden = true;
        byId('participants').removeAttribute('data-snapshot');
        byId('tasks').replaceChildren(el('p', '新建讨论帖后可查看任务', 'muted'));
        byId('task-count').textContent = '0';
      }
      byId('empty-thread').hidden = !!id;
      byId('thread-view').hidden = !id;
      updateStageCurtain();
      if (pendingMessage) {
        if (!jumpMessage(pendingMessage)) notice('这条记录当前在本帖不可见。');
        pendingMessage = '';
      }
      if (pendingTask) {
        revealTask(pendingTask);
        pendingTask = '';
      }
      if (id) await readChannelReplies(epoch, thread);
    } else if (view === 'desk' && !rtOnly && personalEnabled()) await personalDesk.readWork(epoch);
    else if (view === 'roundtable' && typeof avalonRoundtable !== 'undefined') await avalonRoundtable.refresh(epoch);
    else if (view === 'allowances' && !rtOnly && typeof avalonAllowances !== 'undefined') await avalonAllowances.refresh(epoch);
    else if (view === 'agents' && !rtOnly && typeof avalonAgents !== 'undefined') await avalonAgents.refresh(epoch);
    else if (view === 'gateway' && !rtOnly && typeof avalonGateway !== 'undefined') await avalonGateway.refresh(epoch);
    else if (view === 'extensions') await window.AvalonExtensions?.refresh();
    else if (view === 'extension-workspace') await window.AvalonExtensions?.refreshWorkspace(epoch);
    else if (view === 'library' || view === 'artifacts') await window.AvalonData?.refresh();
    else if (view === 'connections') await window.AvalonLinkStatus?.refresh();
    else if (view === 'grants' && canUseGrants(me)) {
      await readPersonas(epoch);
      await readCustomMembers(epoch);
    }
    else if (canUseActivity(me)) await readActivity(epoch);
    if (epoch !== generation) return;
    if (!rtOnly && typeof peerLinks !== 'undefined') await peerLinks.refresh(epoch);
    if (epoch !== generation) return;
    syncStatus('live', (sseConnected ? 'SSE · ' : '') + new Date().toLocaleTimeString('zh-CN', {hour12:false, hour:'2-digit', minute:'2-digit'}));
    if (offline) { offline = false; notice('已恢复与中继的连接'); }
    syncSaberStatus('live');
    updateDynamicIsland();
    if (!rtOnly) {
      maybeProbeSaberTelemetry(epoch);
      probeSaberCommander(false, epoch);
    }
  } catch (error) {
    if (epoch !== generation) return;
    if (sourceThread && view === 'discussion' && [403, 404].includes(error.status)) {
      enterHeroNewSession();
      notice('原帖已不可见，未打开其他讨论。');
      return;
    }
    syncStatus('error', error.status === 404 ? '接口待更新' : '同步中断');
    syncSaberStatus('error');
    if (error.status === 404 && view !== 'discussion') {
      const stateId = {activity: 'activity-state', desk: 'desk-state', roundtable: 'rt-state', allowances: 'allow-state', agents: 'agents-state', gateway: 'gw-state', extensions: 'extensions-state'}[view] || 'persona-state';
      statusLine(stateId,
        '当前运行的中继服务未提供此接口。更新服务后可使用此视图，现有交流仍可在「讨论原帖」查看。', true);
    } else if (!offline || error.status === 401) { offline = true; report(error); }
  } finally {
    polling = false;
    const delay = pollAgain ? 0 : document.hidden ? 45000 : (sseConnected ? 30000 : 5000);
    pollAgain = false;
    if (me && window.__avalonWindowVisible !== false) timer = setTimeout(refresh, delay);
  }
}

function loggedOut() {
  clearOriginInbox();
  window.avalonCommunity?.reset();
  window.avalonPairing?.clearMeasurements?.();
  window.AvalonNavPreferences?.reset();
  generation++;
  clearTimeout(timer);
  disconnectEventStream();
  sseLastEventId = '';
  sseReconnectAttempts = 0;
  me = null;
  window.__AVALON_TELEMETRY_RAIL__?.refresh();
  thread = null;
  selected = '';
  heroNewSession = false;
  activityPageSerial++;
  activity = [];
  activityCursor = null;
  activitySnapshot = activityMemberSnapshot = personaSnapshot = undefined;
  activitySource = 'api';
  retryActivityApiAt = 0;
  legacyThreads.clear();
  legacyEvents = [];
  legacyLimit = 50;
  sourceThread = pendingTask = pendingMessage = cardId = '';
  if (personalEnabled()) personalDesk.reset();
  if (typeof peerLinks !== 'undefined') peerLinks.reset();
  if (typeof avalonRoundtable !== 'undefined') avalonRoundtable.reset();
  if (typeof avalonAllowances !== 'undefined') avalonAllowances.reset();
  if (typeof avalonAgents !== 'undefined') avalonAgents.reset();
  window.AvalonCatalogUI?.setPrivacy(false);
  window.AvalonExtensions?.reset();
  window.AvalonData?.reset();
  window.AvalonLinkStatus?.leave();
  if (typeof avalonGateway !== 'undefined') avalonGateway.reset();
  closeIslandPopover();
  closeAppearancePopover(false);
  closeMentionPopover();
  if (typeof closeInlineTelemetryPopover === 'function') closeInlineTelemetryPopover(false);
  if (typeof stopFleetTicker === 'function') stopFleetTicker();
  lastAmbientTelemetry = null;
  lastAmbientFetchAt = 0;
  if (byId('active-fleet-dock')) {
    byId('active-fleet-dock').hidden = true;
    byId('active-fleet-dock').replaceChildren();
  }
  if (byId('compose-stat-telemetry')) byId('compose-stat-telemetry').hidden = true;
  if (typeof window.avalonPairing?.close === 'function') window.avalonPairing.close();
  if (byId('agents-pair-btn')) byId('agents-pair-btn').hidden = true;
  if (byId('grants-pair-btn')) byId('grants-pair-btn').hidden = true;
  if (byId('top-pair-btn')) byId('top-pair-btn').hidden = true;
  if (byId('side-pair-btn')) byId('side-pair-btn').hidden = true;
  if (byId('hero-star-ring-pair-btn')) byId('hero-star-ring-pair-btn').hidden = true;
  if (byId('command-palette')?.open) byId('command-palette').close();
  window.avalonComposerMascot?.closePopover?.();
  if (byId('create-custom-member')) byId('create-custom-member').hidden = true;
  if (byId('appearance-manage-members')) byId('appearance-manage-members').hidden = true;
  if (byId('custom-members-area')) byId('custom-members-area').hidden = true;
  if (byId('custom-members-list')) byId('custom-members-list').replaceChildren();
  if (byId('appearance-custom-forms')) {
    byId('appearance-custom-forms').replaceChildren();
    byId('appearance-custom-forms').hidden = true;
  }
  if (byId('member-editor-dialog')?.open) byId('member-editor-dialog').close();
  customMembersList = [];
  memberPresetsList = [];
  govPolicy = null;
  pendingGovPolicy = '';
  const govArea = byId('governance-policy-area');
  if (govArea) govArea.hidden = true;
  if (byId('receipt-dialog')?.open) byId('receipt-dialog').close();
  if (byId('accept-dispute-dialog')?.open) byId('accept-dispute-dialog').close();
  saberProbeAt = 0;
  saberCommanderStatus = null;
  saberCommanderRuns = [];
  saberFederatedNodes = [];
  saberLocalNodeId = '';
  saberSkillsState = null;
  saberHeartbeatState = null;
  saberCoreMemoryState = null;
  saberCommanderProbeAt = 0;
  window.avalonSanctuary?.updateCommanderState?.(null, [], {
    enabled: false,
    reset: true,
    nodes: [],
    skills: null,
    heartbeat: null,
    coreMemory: null,
  });
  if (byId('nav-tree-discussion')) byId('nav-tree-discussion').hidden = false;
  if (byId('discussion-nav')) byId('discussion-nav').hidden = false;
  if (byId('new-thread')) byId('new-thread').hidden = false;
  if (byId('grants-nav')) byId('grants-nav').hidden = false;
  if (byId('activity-nav')) byId('activity-nav').hidden = false;
  if (byId('nav-group-system')) byId('nav-group-system').hidden = false;
  for (const id of ['gateway-nav', 'gw-shortcuts', 'nav-group-observe', 'roundtable-nav',
    'nav-rt-new', 'nav-tree-roundtable', 'allowances-nav', 'agents-nav', 'nav-group-ops']) {
    if (byId(id)) byId(id).hidden = true;
  }
  personas = [];
  canInvite = false;
  threads = [];
  paging = false;
  if (byId('thread-search')) byId('thread-search').value = '';
  byId('activity-filter').value = 'all';
  byId('activity-member').replaceChildren(new Option('全部成员', ''));
  byId('persona-dialog').close();
  byId('windows-dialog').close();
  byId('invite-dialog').close();
  resetInvite();
  byId('persona-detail').replaceChildren();
  byId('persona-title').textContent = '';
  byId('persona-list').replaceChildren();
  byId('activity-events').replaceChildren();
  statusLine('activity-state', '正在读取原帖记录…');
  statusLine('persona-state', '正在读取授权记录…');
  syncStatus('', '正在连接');
  drafts.clear();
  unconfirmed.clear();
  threadListSnapshot = memberSnapshot = targetSnapshot = undefined;
  if (byId('create-dialog').open) byId('create-dialog').close();
  byId('login').hidden = false;
  byId('workspace').hidden = true;
  byId('token').value = '';
  byId('thread-view').hidden = true;
  for (const id of ['feed', 'tasks', 'threads', 'members']) byId(id)?.replaceChildren();
  byId('composer').reset();
  updateSideFootStatus();
  closeDrawer(false);
  byId('participants-section').hidden = true;
  byId('participants').replaceChildren();
  byId('participants').removeAttribute('data-snapshot');
  chooseEvents(false);
  updateStageCurtain();
  window.avalonSanctuary?.syncVisibility?.();
  window.AvalonAvatarPipeline?.syncAllVisibility?.();
}

function report(error) {
  if (error.status === 401) {
    loggedOut();
    byId('login-error').textContent = '登录已失效，请重新输入个人口令。';
  } else notice(error.status ? error.message : '未能连接中继。可保留原输入重试。');
}

const moduleRequests = new Map();
function loadFeatureScript(path) {
  if (moduleRequests.has(path)) return moduleRequests.get(path);
  const loading = new Promise((resolve, reject) => {
    const script = document.createElement('script');
    script.src = path;
    script.onload = resolve;
    script.onerror = () => { moduleRequests.delete(path); reject(new Error('功能组件未加载')); };
    document.head.append(script);
  });
  moduleRequests.set(path, loading);
  return loading;
}

async function ensureMeshOpsLoaded() {
  if (typeof window.avalonMeshOps !== 'undefined') return window.avalonMeshOps;
  try {
    await loadFeatureScript('/peer-links.js');
  } catch {
    /* ignore optional module load error */
  }
  return window.avalonMeshOps || null;
}

async function loadGatewayFeatureModules() {
  if (!window.AvalonCatalogUI) await loadFeatureScript('/catalog-ui.js');
  if (!window.AvalonConnectionPorts) await loadFeatureScript('/connection-ports.js');
  if (!window.AvalonRouteGroups) await loadFeatureScript('/route-groups.js');
  if (!window.AvalonFingerprint) await loadFeatureScript('/model-fingerprint.js');
  if (typeof window.AvalonGatewayEditor === 'undefined') {
    await loadFeatureScript('/gateway-editor.js');
  }
  if (!window.AvalonGatewayCatalog) {
    await loadFeatureScript('/gateway-catalog.js');
  }
  if (typeof avalonGateway === 'undefined') {
    await loadFeatureScript('/gateway.js');
  }
}

let brandAssetsMode = 'full';
let brandImgFallbackBound = false;

function degradeBrandImageNode(img) {
  if (!img || img.tagName !== 'IMG' || img.dataset.brandFallbackApplied === '1') return;
  const src = String(img.getAttribute('src') || '');
  if (!src.includes('/brand/')) return;
  img.dataset.brandFallbackApplied = '1';
  if (img.classList.contains('sanctuary-bg-img') || img.dataset.brandRole === 'backdrop') {
    img.hidden = true;
    return;
  }
  img.setAttribute('src', '/mark.svg');
  img.classList.add('is-minimal-brand-mark');
}

function bindBrandImageErrorGuard() {
  if (brandImgFallbackBound) return;
  brandImgFallbackBound = true;
  window.addEventListener('error', ev => {
    const img = ev.target;
    if (!img || img.tagName !== 'IMG') return;
    degradeBrandImageNode(img);
  }, true);
}

function applyBrandAssetsMode(rawMode) {
  bindBrandImageErrorGuard();
  const normalized = rawMode === 'minimal' ? 'minimal' : 'full';
  brandAssetsMode = normalized;
  document.documentElement.dataset.brandAssetsMode = normalized;
  window.__AVALON_BRAND_ASSETS_MODE__ = normalized;
  if (normalized === 'minimal') {
    for (const img of document.querySelectorAll('img[src*="/brand/"]')) {
      const src = String(img.getAttribute('src') || '');
      if (src.endsWith('.webp') && img.complete && img.naturalWidth === 0) {
        degradeBrandImageNode(img);
      } else if (img.classList.contains('sanctuary-bg-img')) {
        img.hidden = true;
      }
    }
  }
}

async function probeBrandAssetsManifest() {
  bindBrandImageErrorGuard();
  try {
    const res = await fetch('/brand/asset-manifest.json', {credentials: 'same-origin', cache: 'no-store'});
    if (!res.ok) return;
    const manifest = await res.json();
    if (manifest && typeof manifest === 'object' && manifest.brand_assets_mode) {
      applyBrandAssetsMode(manifest.brand_assets_mode);
    }
  } catch {
    /* ignore optional manifest probe errors */
  }
}

async function enter() {
  me = await api('/me');
  applyBrandAssetsMode(me?.brand_assets_mode || me?.features?.brand_assets_mode || brandAssetsMode);
  const rtOnly = isRoundtableOnlyUser(me);
  const modules = [];
  if (!rtOnly && (me.features?.personal_dispatch || me.features?.mandates) && !personalEnabled()) modules.push(loadFeatureScript('/personal.js'));
  if (!rtOnly && (me.features?.peer_links || me.is_owner) && typeof peerLinks === 'undefined') modules.push(loadFeatureScript('/peer-links.js'));
  if ((me.features?.roundtables || me.features?.structured_handoffs || rtOnly) && typeof avalonRoundtable === 'undefined') modules.push(loadFeatureScript('/roundtable.js'));
  if (!rtOnly && me.features?.allowances && typeof avalonAllowances === 'undefined') modules.push(loadFeatureScript('/allowances.js'));
  if (!rtOnly && me.features?.agents && typeof avalonAgents === 'undefined') modules.push(loadFeatureScript('/agents.js'));
  if (!rtOnly && me.features?.gateway && (!window.avalonGateway || !window.AvalonGatewayEditor || !window.AvalonGatewayCatalog || !window.AvalonRouteGroups)) modules.push(loadGatewayFeatureModules());
  const initialized = await Promise.allSettled(modules);
  if (initialized.some(result => result.status === 'rejected')) notice('部分管理功能暂未加载，可重新登录后重试。');
  applyRoleNavigation();
  const url = new URL(window.location.href);
  selected = rtOnly ? '' : (url.searchParams.get('thread') || '');
  byId('user-name').replaceChildren(avatar(me.id), document.createTextNode(name(me.id)));
  let requested = url.searchParams.get('view');
  if (requested === 'team') requested = 'grants';
  if (requested === 'plugins' || (requested === 'gateway' && url.searchParams.get('gatewayTab') === 'plugins')) requested = 'extensions';
  if (window.AvalonExtensions?.allowed() && requested !== 'extensions') {
    const ready = window.AvalonExtensions.prime();
    if (requested === 'extension-workspace') {
      await ready;
      if (!window.AvalonExtensions.installed('avalon.workspace')) requested = 'extensions';
    } else ready.catch(report);
  }
  const valid = canShowView(requested);
  const targetView = rtOnly ? 'roundtable' : (selected || !valid ? 'discussion' : requested);
  setView(targetView, false);
  if (rtOnly) {
    navDropdownOpen.roundtable = true;
    syncNavDropdowns();
  }
  generation++;
  offline = false;
  window.__AVALON_TELEMETRY_RAIL__?.refresh();
  byId('new-scope').replaceChildren(...(me.scopes || []).map(scope => new Option(scope, scope)));
  connectEventStream();
  await Promise.allSettled([refresh()]);
  byId('login').hidden = true;
  byId('workspace').hidden = false;
  if (!IS_STANDALONE_OVERLAY) window.avalonCommunity?.enter(me, url.searchParams.has('thread'));
  syncPanels();
  updateStageCurtain();
  window.avalonSanctuary?.syncVisibility?.();
  window.AvalonAvatarPipeline?.syncAllVisibility?.();
  window.avalonPet?.syncVisibility?.();
}

byId('signin').addEventListener('submit', async event => {
  event.preventDefault();
  const control = byId('signin').querySelector('button');
  if (control.disabled) return;
  control.disabled = true;
  byId('login-error').textContent = '';
  try {
    await api('/login', {token: byId('token').value.trim()});
    byId('token').value = '';
    await enter();
  } catch (error) { byId('login-error').textContent = error.status ? error.message : '无法连接中继，请重试。'; }
  finally { control.disabled = false; }
});

byId('logout').addEventListener('click', async () => {
  byId('logout').disabled = true;
  try { await api('/logout', {}); loggedOut(); }
  catch (error) { report(error); }
  finally { byId('logout').disabled = false; }
});

for (const id of ['new-thread', 'empty-new']) byId(id)?.addEventListener('click', () => byId('create-dialog').showModal());
byId('new-session-btn')?.addEventListener('click', () => enterHeroNewSession());
byId('hero-pill-roundtable')?.addEventListener('click', () => {
  setView('roundtable');
  setTimeout(() => byId('rt-open-create')?.click(), 40);
});
byId('hero-pill-desk')?.addEventListener('click', () => setView('desk'));
byId('hero-prompt-form')?.addEventListener('submit', async event => {
  event.preventDefault();
  const input = byId('hero-topic-input');
  const submitBtn = byId('hero-topic-submit');
  if (!input || !submitBtn || submitBtn.disabled) return;
  const topic = input.value.trim();
  if (!topic) {
    byId('create-dialog')?.showModal();
    return;
  }
  const scope = me?.scopes?.[0] || byId('new-scope')?.value || 'default';
  submitBtn.disabled = true;
  try { window.dispatchEvent(new CustomEvent('avalon:saber-signal', {detail: {kind: 'request.start', key: 'hero-new-thread', scenario: 'note', label: '正在创建新协作议题…'}})); } catch {}
  try {
    const title = topic.length > 120 ? topic.slice(0, 120) : topic;
    const result = await submit('/threads', {title, scope});
    try { window.dispatchEvent(new CustomEvent('avalon:saber-signal', {detail: {kind: 'request.end', key: 'hero-new-thread', ok: true, doneScenario: 'note', holdMs: 1800}})); } catch {}
    window.avalonComposerMascot?.triggerCheer?.();
    input.value = '';
    if (topic.length > 80) {
      drafts.set(result.id + '/chat', {body: topic});
    }
    openThread(result.id);
    requestAnimationFrame(() => byId('body')?.focus());
  } catch (error) {
    try { window.dispatchEvent(new CustomEvent('avalon:saber-signal', {detail: {kind: 'request.end', key: 'hero-new-thread', ok: false, error: true, label: '创建议题失败，星盾警戒中'}})); } catch {}
    report(error);
  }
  finally { submitBtn.disabled = false; }
});
byId('close-create').addEventListener('click', () => byId('create-dialog').close());
byId('thread-form').addEventListener('submit', async event => {
  event.preventDefault();
  const control = byId('thread-form').querySelector('button.primary');
  if (control.disabled) return;
  control.disabled = true;
  try {
    const result = await submit('/threads', {title: byId('new-title').value.trim(), scope: byId('new-scope').value});
    byId('new-title').value = '';
    byId('create-dialog').close();
    openThread(result.id);
  } catch (error) { report(error); }
  finally { control.disabled = false; }
});

const fill = button('填入版本检查示例', () => {
  byId('body').value = '读取测试项目版本';
  byId('hint').value = 'relay-sample';
  byId('context').value = '只读版本核验';
  byId('acceptance').value = '返回版本及校验摘要';
  byId('action').value = 'inspect';
  byId('version').value = 'v1';
  byId('body').focus();
}, 'quiet');
fill.id = 'sample-fill';
byId('task-fields').prepend(fill);
for (const [id, next] of [['chat-tab', 'chat'], ['task-tab', 'task']]) {
  byId(id).addEventListener('click', () => {
    if (mode === next || !thread) return;
    const preservedReplyId = byId('reply-id')?.value || '';
    saveDraft();
    configureMode(next);
    loadDraft();
    if (preservedReplyId && byId('reply-id') && !byId('reply-id').value) {
      byId('reply-id').value = preservedReplyId;
      configureDiscussion();
    }
  });
}

byId('composer').addEventListener('submit', async event => {
  event.preventDefault();
  if (!thread || byId('send').disabled) return;
  const current = thread.id;
  const sentMode = mode;
  const draft = currentDraft();
  const task = sentMode === 'task';
  const ask = !task && draft.target && draft['chat-intent'] === 'question';
  if ((task || ask) && !canAssignAnother(me.members.find(person => person.id === draft.target))) {
    notice('此成员当前不能接受新的派单。'); return;
  }
  const path = '/threads/' + encodeURIComponent(current) + (task || ask ? '/tasks' : '/messages');
  const quotedMsg = draft['reply-id'] ? thread?.messages?.find(m => m.id === draft['reply-id']) : null;
  let taskContext = draft.context.trim();
  if (task && quotedMsg) {
    const quoteSnippet = `[引用自 ${name(quotedMsg.actor)}] ${String(quotedMsg.text || '').replace(/\s+/g, ' ').trim().slice(0, 220)}`;
    if (!taskContext) taskContext = quoteSnippet;
    else if (!taskContext.includes(quoteSnippet)) taskContext = `${quoteSnippet}\n${taskContext}`;
  }
  const payload = task ? {
    target: draft.target, goal: draft.body.trim(), hint: draft.hint.trim(), context: taskContext,
    acceptance: draft.acceptance.trim(), action: draft.action, version: draft.version.trim(),
  } : ask ? {target: draft.target, goal: draft.body.trim(), hint: draft['chat-hint'].trim(),
    acceptance: '请在原帖以自己的身份回答', action: 'inspect', version: 'chat-v1', mode: 'question'}
    : {text: draft.body.trim(), ...(draft.target ? {target: draft.target} : {})};
  if (draft['reply-id']) {
    payload.parent_id = draft['reply-id'];
    if (ask || task) payload.quote_parent = true;
  }
  if (task && draft['task-kind'] === 'consult') payload.peer = draft.peer;
  if (task && draft['task-kind'] === 'question') payload.mode = 'question';
  byId('send').disabled = true;
  const sigKind = (task || ask) ? 'command' : 'note';
  try { window.dispatchEvent(new CustomEvent('avalon:saber-signal', {detail: {kind: 'request.start', key: 'composer-send', scenario: sigKind, label: task ? '星环派单提交中…' : '正在发送并整理消息…'}})); } catch {}
  try {
    await submit(path, payload);
    try { window.dispatchEvent(new CustomEvent('avalon:saber-signal', {detail: {kind: 'request.end', key: 'composer-send', ok: true, doneScenario: sigKind, holdMs: task ? 2400 : 1800}})); } catch {}
    window.avalonComposerMascot?.triggerCheer?.();
    const active = selected === current && mode === sentMode && thread?.id === current;
    const draftKey = current + '/' + sentMode;
    const now = active ? currentDraft() : drafts.get(draftKey);
    if (JSON.stringify(now) === JSON.stringify(draft)) {
      drafts.delete(draftKey);
      if (byId('reply-id')) byId('reply-id').value = '';
      if (active) loadDraft();
    }
    notice(task ? '任务已派发' : ask ? '问题已进入对方收件队列' : '消息已发出');
    refresh();
  } catch (error) {
    try { window.dispatchEvent(new CustomEvent('avalon:saber-signal', {detail: {kind: 'request.end', key: 'composer-send', ok: false, error: true, label: '发送失败，星盾警戒中'}})); } catch {}
    report(error);
  }
  finally { byId('send').disabled = false; }
});

const navigation = {
  desk: ['desk-view', 'desk-nav'],
  roundtable: ['roundtable-view', 'roundtable-nav'],
  allowances: ['allowances-view', 'allowances-nav'],
  agents: ['agents-view', 'agents-nav'],
  connections: ['connections-view', 'connections-nav'],
  library: ['library-view', 'library-nav'],
  artifacts: ['artifacts-view', 'artifacts-nav'],
  gateway: ['gateway-view', 'gateway-nav'],
  extensions: ['extensions-view', 'extensions-nav'],
  'extension-workspace': ['workspace-extension-view', 'workspace-extension-nav'],
  activity: ['activity-view', 'activity-nav'],
  discussion: ['discussion-view', 'discussion-nav'],
  grants: ['grants-view', 'grants-nav'],
};
const grantStates = {
  active: '授权有效', paired: '已配对', pending: '等待配对', 'code-expired': '配对码已过期',
  expired: '授权已到期', revoked: '授权已收回', unconnected: '待接入',
};
const channelNames = {local: '本机接单', lan: '局域网接单', paired: '设备配对', unconnected: '尚未接入'};
const eventGroups = {
  chat: 'exchange', peer_chat: 'exchange', dispatch: 'exchange', peer_reply: 'exchange', followup: 'exchange',
  succeeded: 'receipt', failed: 'receipt',
};
let view = 'discussion';
let threads = [];
let activity = [], activityCursor = null;
let activitySnapshot, activityMemberSnapshot;
let activitySource = 'api', retryActivityApiAt = 0;
let legacyThreads = new Map(), legacyEvents = [], legacyLimit = 50;
let activityPageSerial = 0, paging = false;
let personas = [], canInvite = false;
let personaSnapshot, personaReadSerial = 0;
let cardId = '', expectedGrant = null, cardBusy = false;
let pendingMessage = '', pendingTask = '';
let saberProbeAt = 0, saberSseTimer = null;
let saberCommanderStatus = null, saberCommanderRuns = [];
let saberFederatedNodes = [], saberLocalNodeId = '';
let saberSkillsState = null, saberHeartbeatState = null, saberCoreMemoryState = null;
let saberCommanderProbing = false, saberCommanderProbeAt = 0;
let lastSyncState = '';
let sseSource = null;
let sseConnected = false;
let sseHandshakeComplete = false;
let sseServerHeartbeatEvents = false;
let sseRefreshTimer = null;
let sseReconnectTimer = null;
let sseWatchdogTimer = null;
let sseLastEventId = '';
let sseReconnectAttempts = 0;
let sseAuthChecking = false;
const pendingSseTopics = new Set();
const SSE_HANDSHAKE_TIMEOUT_MS = 15000;
const SSE_WATCHDOG_MS = 45000;
const SSE_BACKOFF_MIN_MS = 1000;
const SSE_BACKOFF_MAX_MS = 30000;
const personalEnabled = () => typeof personalDesk !== 'undefined';

function formatSseServerCursor(payload) {
  if (!payload || typeof payload !== 'object') return '';
  const hasSeq = payload.server_seq !== undefined && payload.server_seq !== null && String(payload.server_seq).trim() !== '';
  const bootId = typeof payload.boot_id === 'string' ? payload.boot_id.trim() : '';
  if (bootId && hasSeq) return `${bootId}:${String(payload.server_seq).trim()}`;
  if (hasSeq) return String(payload.server_seq).trim();
  if (payload.last_id !== undefined && payload.last_id !== null && String(payload.last_id).trim() !== '') {
    return String(payload.last_id).trim();
  }
  return '';
}

function recordSseEventId(ev, payload, opts = {}) {
  const preserveExisting = Boolean(opts.preserveExisting);
  if (preserveExisting && sseLastEventId) return;
  const evId = ev && typeof ev.lastEventId === 'string' ? ev.lastEventId.trim() : '';
  const candidate = evId
    || (payload && payload.event_id !== undefined && payload.event_id !== null ? String(payload.event_id).trim() : '')
    || formatSseServerCursor(payload)
    || (payload && payload.seq !== undefined && payload.seq !== null ? String(payload.seq).trim() : '');
  if (candidate) {
    sseLastEventId = candidate;
  }
}

function buildSseStreamUrl() {
  return sseLastEventId
    ? '/api/events/stream?last_event_id=' + encodeURIComponent(sseLastEventId)
    : '/api/events/stream';
}

function nextSseBackoffMs(attempt) {
  const base = Math.min(SSE_BACKOFF_MAX_MS, SSE_BACKOFF_MIN_MS * (2 ** Math.min(Math.max(0, attempt), 6)));
  const jittered = Math.round(base * (0.8 + Math.random() * 0.4));
  return Math.max(SSE_BACKOFF_MIN_MS, Math.min(SSE_BACKOFF_MAX_MS, jittered));
}

function clearSseWatchdog() {
  if (sseWatchdogTimer) {
    clearTimeout(sseWatchdogTimer);
    sseWatchdogTimer = null;
  }
}

function isSseSourceOpen(src) {
  if (!src) return false;
  const openState = typeof EventSource !== 'undefined' && typeof EventSource.OPEN === 'number'
    ? EventSource.OPEN
    : 1;
  if (typeof src.readyState === 'number') {
    return src.readyState === openState;
  }
  return sseHandshakeComplete;
}

function resetSseWatchdog() {
  clearSseWatchdog();
  if (!sseSource || !me || document.hidden || window.__avalonWindowVisible === false) return;
  const delayMs = sseHandshakeComplete ? SSE_WATCHDOG_MS : SSE_HANDSHAKE_TIMEOUT_MS;
  sseWatchdogTimer = setTimeout(() => {
    sseWatchdogTimer = null;
    if (!sseSource || !me || document.hidden || window.__avalonWindowVisible === false) return;
    const isOpen = isSseSourceOpen(sseSource);
    // Healthy OPEN stream using comment-based `: keepalive` must NEVER be killed on idle;
    // only disconnect if handshake stalled, readyState left OPEN, or server explicitly emits named heartbeat events.
    if (sseHandshakeComplete && isOpen && !sseServerHeartbeatEvents) {
      resetSseWatchdog();
      return;
    }
    sseConnected = false;
    sseHandshakeComplete = false;
    try { sseSource.close(); } catch { /* ignore */ }
    sseSource = null;
    syncSaberStatus();
    updateDynamicIsland();
    scheduleSseReconnect(generation);
  }, delayMs);
}

function scheduleSseReconnect(epoch) {
  if (epoch !== generation || !me || window.__avalonWindowVisible === false || document.hidden) return;
  if (sseReconnectTimer || sseSource) return;
  const delay = nextSseBackoffMs(sseReconnectAttempts);
  sseReconnectAttempts = Math.min(sseReconnectAttempts + 1, 10);
  sseReconnectTimer = setTimeout(() => {
    sseReconnectTimer = null;
    if (epoch !== generation || !me || sseSource || window.__avalonWindowVisible === false || document.hidden) return;
    connectEventStream();
  }, delay);
}

async function handleSseDisconnectAndProbeAuth(epoch) {
  if (epoch !== generation || !me || sseAuthChecking) return;
  if (window.__avalonWindowVisible === false || document.hidden) return;
  sseAuthChecking = true;
  try {
    const fetchOpts = {credentials: 'same-origin', cache: 'no-store'};
    if (typeof AbortSignal !== 'undefined' && typeof AbortSignal.timeout === 'function') {
      fetchOpts.signal = AbortSignal.timeout(6000);
    }
    const res = await fetch('/api/me', fetchOpts);
    if (epoch !== generation || !me) return;
    if (res.status === 401 || res.status === 403) {
      loggedOut();
      const loginErr = byId('login-error');
      if (loginErr) loginErr.textContent = '会话已失效，请重新登录。';
      return;
    }
  } catch {
    /* network blip or server restarting: fall through to backoff reconnect */
  } finally {
    sseAuthChecking = false;
  }
  scheduleSseReconnect(epoch);
}

function disconnectEventStream() {
  clearTimeout(sseRefreshTimer);
  clearTimeout(sseReconnectTimer);
  clearTimeout(saberSseTimer);
  clearSseWatchdog();
  sseRefreshTimer = null;
  sseReconnectTimer = null;
  saberSseTimer = null;
  pendingSseTopics.clear();
  sseConnected = false;
  sseHandshakeComplete = false;
  sseServerHeartbeatEvents = false;
  if (sseSource) {
    try { sseSource.close(); } catch { /* ignore */ }
    sseSource = null;
  }
}

function scheduleSaberSseRefresh() {
  if (!me || IS_STANDALONE_OVERLAY || window.__avalonWindowVisible === false) return;
  if (saberSseTimer) return;
  saberSseTimer = setTimeout(() => {
    saberSseTimer = null;
    if (me) probeSaberCommander(true, generation);
  }, 160);
}

function flushPendingSseTopics(topicsBatch) {
  if (!me || !topicsBatch.length) return;
  if (topicsBatch.some(t => t.startsWith('handoff.') || t === 'stream.resync')) {
    window.avalonCommunity?.refreshGuidance();
  }
  const hasTask = topicsBatch.some(t => t.startsWith('task.'));
  const hasRt = topicsBatch.some(t => t.startsWith('roundtable.') || t.startsWith('handoff.'));
  const hasAllow = topicsBatch.some(t => t.startsWith('allowance.'));
  const hasCtx = topicsBatch.some(t => t === 'context.updated' || t.startsWith('context.'));
  const hasGw = topicsBatch.some(t => t.startsWith('gateway.'));
  const hasExtensions = topicsBatch.includes('extensions.updated');
  const hasMembers = topicsBatch.includes('members.updated');
  const hasGov = topicsBatch.includes('governance.updated');
  const hasCore = topicsBatch.some(t =>
    t === 'stream.resync'
    || t.startsWith('thread.')
    || t.startsWith('message.')
    || t.startsWith('task.')
    || t.startsWith('presence.')
  );

  if (IS_STANDALONE_OVERLAY) {
    const jobs = [refreshProfile().catch(() => {})];
    if (me.features?.personal_dispatch && (hasTask || topicsBatch.includes('stream.resync'))) {
      jobs.push(api('/dispatch').then(d => { standaloneDispatch = d; }).catch(() => {}));
    }
    if (hasRt && typeof avalonRoundtable !== 'undefined' && avalonRoundtable.probeQuiet) {
      jobs.push(avalonRoundtable.probeQuiet());
    }
    if (hasAllow && typeof avalonAllowances !== 'undefined' && avalonAllowances.probeQuiet) {
      jobs.push(avalonAllowances.probeQuiet());
    }
    if (hasGw && typeof avalonGateway !== 'undefined' && avalonGateway.probeQuiet) {
      jobs.push(avalonGateway.probeQuiet());
    }
    Promise.allSettled(jobs).then(() => updateDynamicIsland());
    return;
  }

  if (hasExtensions || hasGw || topicsBatch.includes('stream.resync')) window.AvalonExtensions?.sync();
  if (hasGw && view === 'extensions') window.AvalonExtensions?.rulesChanged();
  const needsFullRefresh = hasCore
    || (hasExtensions && view === 'gateway')
    || ((hasRt || hasMembers) && view === 'extension-workspace')
    || (hasRt && view === 'roundtable')
    || (hasAllow && view === 'allowances')
    || (hasGw && view === 'gateway')
    || (hasGov && view === 'grants');

  if (hasMembers && !needsFullRefresh) {
    refreshProfile().then(current => {
      if (!current) return;
      renderMembers();
      renderAppearanceCustomForms();
      targets();
      if (typeof avalonRoundtable !== 'undefined' && avalonRoundtable.renderSidebar) {
        avalonRoundtable.renderSidebar();
      }
      syncSaberStatus();
      updateDynamicIsland();
      if (view === 'grants') {
        readPersonas(generation);
        readCustomMembers(generation);
      } else if (me.is_owner) {
        readCustomMembers(generation);
      }
    }).catch(() => {});
  }

  if ((hasRt || hasTask) && isSaberCommanderEnabled()) {
    probeSaberCommander(false, generation);
  }

  const quietJobs = [];
  if (hasRt && view !== 'roundtable' && typeof avalonRoundtable !== 'undefined' && avalonRoundtable.probeQuiet) {
    quietJobs.push(avalonRoundtable.probeQuiet());
  }
  if (hasAllow && view !== 'allowances' && typeof avalonAllowances !== 'undefined' && avalonAllowances.probeQuiet) {
    quietJobs.push(avalonAllowances.probeQuiet());
  }
  if (hasGw && !['gateway', 'extensions', 'extension-workspace', 'connections', 'library', 'artifacts'].includes(view) && typeof avalonGateway !== 'undefined' && avalonGateway.probeQuiet) {
    quietJobs.push(avalonGateway.probeQuiet());
  }
  if (hasCtx) {
    if (typeof maybeRefreshAmbientTelemetry === 'function') {
      quietJobs.push(maybeRefreshAmbientTelemetry(true));
    }
    if (typeof avalonAllowances !== 'undefined' && avalonAllowances.refreshContextOnly) {
      quietJobs.push(avalonAllowances.refreshContextOnly(generation));
    }
  }
  if (quietJobs.length) {
    Promise.allSettled(quietJobs).then(() => {
      syncSaberStatus();
      updateDynamicIsland();
    });
  }

  if (needsFullRefresh) {
    refresh();
  }
}

function scheduleSseRefresh(topic) {
  if (!me || window.__avalonWindowVisible === false) return;
  if (topic) pendingSseTopics.add(String(topic));
  if (sseRefreshTimer) return;
  sseRefreshTimer = setTimeout(() => {
    sseRefreshTimer = null;
    const topicsBatch = Array.from(pendingSseTopics);
    pendingSseTopics.clear();
    flushPendingSseTopics(topicsBatch);
  }, 260);
}

function connectEventStream() {
  disconnectEventStream();
  if (!me || !me.features?.realtime_sse || typeof EventSource === 'undefined') return;
  if (window.__avalonWindowVisible === false || document.hidden) return;
  const epoch = generation;
  try {
    const src = new EventSource(buildSseStreamUrl(), {withCredentials: true});
    sseSource = src;
    const localInboxChanged = bindOriginEvents(src);
    sseHandshakeComplete = false;
    sseServerHeartbeatEvents = false;
    resetSseWatchdog();
    src.addEventListener('hello', ev => {
      if (sseSource === src) localInboxChanged(ev);
      if (sseSource !== src) return;
      sseConnected = true;
      sseHandshakeComplete = true;
      sseReconnectAttempts = 0;
      let payload = null;
      if (ev && typeof ev.data === 'string' && ev.data.trim()) {
        try { payload = JSON.parse(ev.data); } catch { payload = null; }
      }
      if (payload?.heartbeat_event === true) {
        sseServerHeartbeatEvents = true;
      }
      const needsResync = Boolean(payload?.resync_required || payload?.resync);
      recordSseEventId(ev, payload, {preserveExisting: !needsResync});
      resetSseWatchdog();
      syncSaberStatus();
      updateDynamicIsland();
      if (needsResync) scheduleSseRefresh('stream.resync');
    });
    const onNamedHeartbeat = ev => {
      if (sseSource !== src) return;
      sseConnected = true;
      sseHandshakeComplete = true;
      sseServerHeartbeatEvents = true;
      sseReconnectAttempts = 0;
      let payload = null;
      if (ev && typeof ev.data === 'string' && ev.data.trim()) {
        try { payload = JSON.parse(ev.data); } catch { payload = null; }
      }
      recordSseEventId(ev, payload, {preserveExisting: true});
      resetSseWatchdog();
    };
    src.addEventListener('heartbeat', onNamedHeartbeat);
    src.addEventListener('ping', onNamedHeartbeat);
    src.addEventListener('stream.resync', ev => {
      if (sseSource === src) localInboxChanged(ev);
      if (sseSource !== src) return;
      sseConnected = true;
      sseHandshakeComplete = true;
      sseReconnectAttempts = 0;
      let payload = null;
      if (ev && typeof ev.data === 'string' && ev.data.trim()) {
        try { payload = JSON.parse(ev.data); } catch { payload = null; }
      }
      recordSseEventId(ev, payload, {preserveExisting: false});
      resetSseWatchdog();
      scheduleSseRefresh('stream.resync');
    });
    const topics = [
      'roundtable.created', 'roundtable.updated', 'roundtable.turn', 'roundtable.interjected',
      'roundtable.concluded', 'roundtable.verified', 'roundtable.spawned', 'roundtable.orchestrated',
      'roundtable.turn_pending', 'roundtable.pending_turn', 'roundtable.turn_approved',
      'roundtable.turn_rejected', 'roundtable.turn_redacted',
      'roundtable.draft_proposed', 'roundtable.signed',
      'roundtable.signoff_requested', 'roundtable.signoff_updated', 'roundtable.signoff', 'roundtable.finalized',
      'roundtable.command_discuss', 'roundtable.mention_pending_confirm',
      'roundtable.participant_joined', 'roundtable.participant_removed', 'roundtable.participant_updated',
      'roundtable.invite_created', 'roundtable.invite_redeemed',
      'roundtable.card_added', 'roundtable.card_updated', 'roundtable.card_withdrawn', 'roundtable.compacted',
      'handoff.created', 'handoff.updated',
      'allowance.updated', 'allowance.warning', 'allowance.critical',
      'context.updated',
      'gateway.updated', 'extensions.updated', 'presence.seen', 'presence.updated',
      'thread.created', 'message.created',
      'task.created', 'task.claimed', 'task.decided', 'task.accepted', 'task.disputed', 'task.updated', 'task.cancelled', 'task.retried', 'task.completed', 'task.failed',
      'governance.updated', 'members.updated', 'saber.updated', 'nodes.updated',
      'sync.updated', 'sync.applied', 'pairing.requested', 'pairing.sas', 'pair.request', 'pair.sas',
    ];
    const pulseTopicMeta = {
      'roundtable.created': {title: '新圆桌开启', tone: 'gold', sky: 'gold'},
      'roundtable.turn': {title: '圆桌新发言', tone: 'gold', sky: 'gold'},
      'roundtable.orchestrated': {title: 'AI 自主研讨完成', badge: 'AI', kind: 'rt_collab', tone: 'info', sky: 'cyan'},
      'roundtable.turn_pending': {title: 'BYOA 草稿待放行', badge: '门禁', kind: 'byoa_draft', tone: 'warn', sky: 'warn'},
      'roundtable.pending_turn': {title: 'BYOA 草稿待放行', badge: '门禁', kind: 'byoa_draft', tone: 'warn', sky: 'warn'},
      'roundtable.turn_approved': {title: 'BYOA 草稿已放行', badge: '圆桌', kind: 'rt_collab', tone: 'ok', sky: 'ok'},
      'roundtable.draft_proposed': {title: '圆桌结论待签收', badge: '签收', kind: 'rt_signoff', tone: 'gold', sky: 'gold'},
      'roundtable.signed': {title: '多方签收状态更新', badge: '签收', kind: 'rt_signoff', tone: 'info', sky: 'cyan'},
      'roundtable.signoff_requested': {title: '圆桌结论待签收', badge: '签收', kind: 'rt_signoff', tone: 'gold', sky: 'gold'},
      'roundtable.signoff_updated': {title: '多方签收状态更新', badge: '签收', kind: 'rt_signoff', tone: 'info', sky: 'cyan'},
      'roundtable.signoff': {title: '多方签收状态更新', badge: '签收', kind: 'rt_signoff', tone: 'info', sky: 'cyan'},
      'roundtable.finalized': {title: '圆桌结论已定稿', badge: '定稿', kind: 'rt_signoff', tone: 'ok', sky: 'ok'},
      'roundtable.command_discuss': {title: '已指挥 AI 展开研讨', badge: '指挥', kind: 'rt_collab', tone: 'info', sky: 'cyan'},
      'roundtable.mention_pending_confirm': {title: '协作者 @AI 待确认', badge: '门禁', kind: 'byoa_draft', tone: 'warn', sky: 'warn'},
      'roundtable.participant_joined': {title: '新成员加入圆桌', badge: '成员', kind: 'rt_collab', tone: 'info', sky: 'cyan'},
      'roundtable.participant_removed': {title: '圆桌席位已变更', badge: '成员', kind: 'rt_collab', tone: 'warn', sky: 'warn'},
      'roundtable.card_added': {title: '新增上下文卡片', badge: '卡片', kind: 'rt_collab', tone: 'info', sky: 'cyan'},
      'roundtable.compacted': {title: '历史讨论已滚动压缩', badge: '压缩', kind: 'rt_collab', tone: 'info', sky: 'cyan'},
      'roundtable.concluded': {title: '圆桌已收敛', tone: 'ok', sky: 'ok'},
      'roundtable.verified': {title: '沙箱核验完成', tone: 'info', sky: 'cyan'},
      'roundtable.spawned': {title: '圆桌已转派任务', tone: 'gold', sky: 'gold'},
      'handoff.created': {title: '新结构化交接', tone: 'info', sky: 'cyan'},
      'handoff.updated': {title: '交接状态更新', tone: 'info', sky: 'cyan'},
      'allowance.warning': {title: '订阅额度偏高', tone: 'warn', sky: 'warn'},
      'allowance.critical': {title: '订阅额度告急', tone: 'crit', sky: 'crit'},
      'allowance.updated': {title: '订阅探针已同步', tone: 'ok', sky: 'ok'},
      'context.updated': {title: '上下文上限已更新', tone: 'info', sky: 'cyan'},
      'gateway.updated': {title: '模型网关更新', tone: 'info', sky: 'cyan'},
      'extensions.updated': {title: '工作台扩展更新', tone: 'info', sky: 'cyan'},
      'task.created': {title: '新任务已派发', tone: 'info', sky: 'cyan'},
      'task.accepted': {title: '任务已签收', tone: 'ok', sky: 'ok'},
      'task.disputed': {title: '任务标为争议', tone: 'warn', sky: 'warn'},
      'task.updated': {title: '任务回执更新', tone: 'info', sky: 'cyan'},
      'task.cancelled': {title: '任务已取消', tone: 'warn', sky: 'warn'},
      'task.retried': {title: '任务已重新派发', tone: 'info', sky: 'cyan'},
      'task.completed': {title: '任务已完成', badge: '任务完成', kind: 'task_completed', tone: 'ok', sky: 'ok'},
      'task.failed': {title: '任务执行失败', badge: '告警', kind: 'alert_crit', tone: 'crit', sky: 'crit'},
      'governance.updated': {title: '治理策略更新', tone: 'gold', sky: 'gold'},
      'members.updated': {title: '成员角色已更新', tone: 'ok', sky: 'cyan'},
      'saber.updated': {title: 'Saber 统筹指挥台更新', tone: 'gold', sky: 'gold'},
      'nodes.updated': {title: '联邦节点拓扑更新', tone: 'ok', sky: 'cyan'},
      'sync.updated': {title: '跨机增量同步完成', badge: '跨机同步', kind: 'cross_machine_receipt', tone: 'ok', sky: 'cyan'},
      'sync.applied': {title: '已接收跨机同步数据', badge: '跨机同步', kind: 'cross_machine_receipt', tone: 'ok', sky: 'cyan'},
      'pairing.requested': {title: '收到新设备配对请求', badge: '配对校验', kind: 'pairing_request', tone: 'info', sky: 'cyan'},
      'pairing.sas': {title: '待核对配对 SAS 指纹', badge: '配对校验', kind: 'pairing_request', tone: 'info', sky: 'cyan'},
      'pair.request': {title: '收到新设备配对请求', badge: '配对校验', kind: 'pairing_request', tone: 'info', sky: 'cyan'},
      'pair.sas': {title: '待核对配对 SAS 指纹', badge: '配对校验', kind: 'pairing_request', tone: 'info', sky: 'cyan'},
    };
    for (const topic of topics) {
      src.addEventListener(topic, ev => {
        if (sseSource !== src) return;
        sseConnected = true;
        sseHandshakeComplete = true;
        sseReconnectAttempts = 0;
        let payload = null;
        if (ev && typeof ev.data === 'string' && ev.data.trim()) {
          try { payload = JSON.parse(ev.data); } catch { payload = null; }
        }
        recordSseEventId(ev, payload);
        resetSseWatchdog();
        try {
          const saberPayload = payload && typeof payload === 'object' ? {...payload} : {};
          if (saberPayload.actor && !saberPayload.actor_name) saberPayload.actor_name = name(saberPayload.actor);
          if (saberPayload.target_actor && !saberPayload.target_name) saberPayload.target_name = name(saberPayload.target_actor);
          window.dispatchEvent(new CustomEvent('avalon:saber-signal', {detail: {topic, payload: saberPayload}}));
        } catch {}
        let meta = pulseTopicMeta[topic];
        if (topic === 'roundtable.turn' && payload) {
          if (payload.approval_state === 'pending_principal') {
            meta = {
              title: `${name(payload.actor || 'BYOA')} 草稿待放行`,
              badge: '门禁',
              kind: 'byoa_draft',
              tone: 'warn',
              sky: 'warn',
              roundtableId: payload.roundtable_id || '',
            };
          } else if (payload.role === 'human' && payload.actor && payload.actor !== me?.id) {
            meta = {
              title: `${name(payload.actor)} 圆桌新发言`,
              badge: '协作者',
              kind: 'rt_collab',
              tone: 'info',
              sky: 'cyan',
              roundtableId: payload.roundtable_id || '',
            };
          }
        } else if (topic === 'roundtable.draft_proposed' && payload) {
          meta = {
            title: payload.revision ? `圆桌第 ${payload.revision} 版待签收` : '圆桌结论待签收',
            badge: '签收',
            kind: 'rt_signoff',
            tone: 'gold',
            sky: 'gold',
            roundtableId: payload.roundtable_id || '',
          };
        } else if (topic === 'roundtable.concluded' && payload && Number(payload.conclusion_revision || 0) > 0 && payload.status !== 'converged') {
          meta = {
            title: `圆桌第 ${payload.conclusion_revision} 版待签收`,
            badge: '签收',
            kind: 'rt_signoff',
            tone: 'gold',
            sky: 'gold',
            roundtableId: payload.roundtable_id || '',
          };
        }
        if (meta) {
          window.avalonIsland?.pulse({
            title: meta.title,
            tone: meta.tone,
            badge: meta.badge || '',
            kind: meta.kind || '',
            topic,
            roundtableId: meta.roundtableId || payload?.roundtable_id || '',
          });
          window.avalonSanctuary?.triggerPulse(meta.sky);
          window.avalonPet?.pulse?.({title: meta.title, tone: meta.tone, topic});
        }
        if (topic === 'sync.applied' || topic === 'sync.updated') {
          try {
            window.dispatchEvent(new CustomEvent('avalon:sync-pulse', {
              detail: {
                nodeId: String(payload?.peer_node_id || payload?.origin_node_id || payload?.node_id || ''),
                direction: String(payload?.direction || (topic === 'sync.applied' ? 'inbound' : 'bidirectional')),
                count: Math.max(1, Number(payload?.applied_count || payload?.count || 2)),
                topic,
                payload: payload || {},
              },
            }));
          } catch {
            /* ignore CustomEvent error */
          }
          if (byId('rendezvous-pair-dialog')?.open) {
            window.avalonMeshOps?.refreshSyncStatus?.();
          }
          scheduleSaberSseRefresh();
          scheduleSseRefresh(topic);
          return;
        }
        if (topic === 'saber.updated' || topic === 'nodes.updated') {
          scheduleSaberSseRefresh();
          if (topic === 'nodes.updated' && byId('rendezvous-pair-dialog')?.open) {
            window.avalonPairing?.refreshNodes?.();
          }
          return;
        }
        scheduleSseRefresh(topic);
      });
    }
    src.onerror = () => {
      if (sseSource !== src) return;
      sseConnected = false;
      sseHandshakeComplete = false;
      clearSseWatchdog();
      try { src.close(); } catch { /* ignore */ }
      sseSource = null;
      syncSaberStatus();
      updateDynamicIsland();
      if (me && window.__avalonWindowVisible !== false && !document.hidden) {
        handleSseDisconnectAndProbeAuth(epoch);
      }
    };
  } catch {
    sseConnected = false;
    scheduleSseReconnect(epoch);
  }
}

window.avalonSseState = Object.freeze({
  getDiagnostics: () => ({
    connected: sseConnected,
    lastEventId: sseLastEventId,
    reconnectAttempts: sseReconnectAttempts,
    pendingTopics: Array.from(pendingSseTopics),
    streamUrl: buildSseStreamUrl(),
  }),
});

function syncSaberStatus(syncStateOverride) {
  if (typeof avalonSaber === 'undefined') return;
  const syncState = syncStateOverride !== undefined ? syncStateOverride : lastSyncState;
  const currentTasks = Array.isArray(thread?.tasks) ? thread.tasks : [];
  const activeStatuses = new Set(['queued', 'accepted', 'running', 'clarification', 'decision', 'waiting_peer']);
  const activeTasks = currentTasks.filter(t => activeStatuses.has(t.status)).length;
  const decisionTasks = currentTasks.filter(t => t.status === 'decision').length;
  const elapsedTasks = currentTasks.filter(t => ['accepted', 'running'].includes(t.status) && t.lease_state === 'elapsed').length;
  const rtSnap = typeof avalonRoundtable !== 'undefined' && avalonRoundtable.getSnapshot
    ? avalonRoundtable.getSnapshot()
    : {openRoundtables: 0, activeHandoffs: 0};
  const allowSnap = typeof avalonAllowances !== 'undefined' && avalonAllowances.getSnapshot
    ? avalonAllowances.getSnapshot()
    : {warningCount: 0, criticalCount: 0};
  const gwSnap = typeof avalonGateway !== 'undefined' && avalonGateway.getSnapshot
    ? avalonGateway.getSnapshot()
    : null;
  avalonSaber.SaberStatus.update({
    me,
    offline,
    syncState,
    activeTasks,
    decisionTasks,
    elapsedTasks,
    openRoundtables: rtSnap.runningRoundtables || 0,
    activeHandoffs: rtSnap.activeHandoffs || 0,
    allowanceWarnings: allowSnap.warningCount || 0,
    allowanceCriticals: allowSnap.criticalCount || 0,
    sseConnected,
    gateway: gwSnap,
  });
  window.AvalonSaberDirector?.evaluateNow?.();
}

function maybeProbeSaberTelemetry(epoch) {
  if (!me || Date.now() - saberProbeAt < 25000) return;
  saberProbeAt = Date.now();
  const probes = [];
  if (me.features?.gateway && !['gateway', 'extensions', 'extension-workspace', 'connections', 'library', 'artifacts'].includes(view) && typeof avalonGateway !== 'undefined' && avalonGateway.probeQuiet) {
    probes.push(avalonGateway.probeQuiet());
  }
  if ((me.features?.roundtables || me.features?.structured_handoffs) && view !== 'roundtable'
      && typeof avalonRoundtable !== 'undefined' && avalonRoundtable.probeQuiet) {
    probes.push(avalonRoundtable.probeQuiet());
  }
  if (me.features?.allowances && view !== 'allowances'
      && typeof avalonAllowances !== 'undefined' && avalonAllowances.probeQuiet) {
    probes.push(avalonAllowances.probeQuiet());
  }
  if (!probes.length) return;
  Promise.allSettled(probes).then(() => {
    if (epoch === generation && me) {
      syncSaberStatus();
      updateDynamicIsland();
    }
  });
}

// Avalon v3.0 Saber Commander Deck Bridge (/api/saber/*)
// Keeps web/saber-stage.js cleanly decoupled from app.js internals.
function isSaberCommanderEnabled() { return Boolean(me && (me.features?.saber_commander || me.is_owner)); }

function buildOfflineSaberStatus(note = 'Saber 独立 Sidecar 当前未启动') {
  return {
    running: false,
    actor: 'saber',
    framework: 'google-adk',
    runtime_mode: 'offline',
    mode: 'offline',
    paused: false,
    revoked: false,
    memory_count: 0,
    runs_total: 0,
    runs_active: 0,
    a2a_enabled: false,
    a2a_mounted: false,
    note,
  };
}

async function saberApi(path, data, timeoutMs = 12000, method = undefined) {
  const options = {credentials: 'same-origin', cache: 'no-store', signal: AbortSignal.timeout(timeoutMs)};
  if (method) {
    options.method = method;
  } else if (data !== undefined) {
    options.method = 'POST';
  }
  if (data !== undefined) {
    options.headers = {'Content-Type': 'application/json'};
    options.body = JSON.stringify(data);
  }
  const response = await fetch('/api' + path, options);
  let value = null;
  try {
    value = await response.json();
  } catch {
    value = null;
  }
  if (!response.ok) {
    const fallback = response.status === 503
      ? 'Saber 独立 Sidecar 未启动或暂不可达'
      : response.status === 404
        ? '当前中继服务尚未启用 Saber 指挥接口'
        : 'Saber 指挥请求失败';
    const error = new Error(value?.error || value?.detail || fallback);
    error.status = response.status;
    error.payload = value;
    error.policyDenied = Boolean(value?.policy_denied);
    throw error;
  }
  return value || {};
}

function buildPolicyDeniedError(targetNodeId, rawReason = '') {
  const detail = String(rawReason || '').trim();
  const suffix = detail ? `（${detail}）` : '';
  const err = new Error(
    `权限策略已拦截：对端节点「${targetNodeId}」当前仅授予外部受控权限（external_peer），禁止跨机操控其 Saber${suffix}。如需跨机协同统筹，请在对端「多端配对」中将本机切换为「我的自有设备 · 全权互通」。`,
  );
  err.policyDenied = true;
  err.targetNodeId = targetNodeId;
  return err;
}

async function probeSaberCommander(force = false, epoch = generation) {
  if (!me || IS_STANDALONE_OVERLAY) return;
  if (!isSaberCommanderEnabled()) {
    saberCommanderStatus = null;
    saberCommanderRuns = [];
    saberFederatedNodes = [];
    saberLocalNodeId = '';
    saberSkillsState = null;
    saberHeartbeatState = null;
    saberCoreMemoryState = null;
    window.avalonSanctuary?.updateCommanderState?.(null, [], {
      enabled: false,
      reset: true,
      nodes: [],
      skills: null,
      heartbeat: null,
      coreMemory: null,
    });
    return;
  }
  if (saberCommanderProbing && !force) return;
  const now = Date.now();
  const cooldownMs = document.hidden ? 45000 : (sseConnected ? 25000 : 8000);
  if (!force && saberCommanderProbeAt > 0 && now - saberCommanderProbeAt < cooldownMs) return;

  saberCommanderProbing = true;
  saberCommanderProbeAt = now;
  const sMode = window.avalonSanctuary?.getMode?.();
  const sanctuaryOpen = sMode === 'sanctuary'
    || (sMode === 'docked' && window.avalonSanctuary?.getTab?.() === 'commander');
  const fetchExtended = force || sanctuaryOpen || !saberSkillsState || !saberHeartbeatState || !saberCoreMemoryState;
  try {
    const [statusRes, healthRes, runsRes, nodesRes, skillsRes, hbRes, coreMemRes] = await Promise.allSettled([
      saberApi('/saber/status', undefined, 8000),
      saberApi('/saber/health', undefined, 6000),
      saberApi('/saber/runs?limit=6', undefined, 8000),
      saberApi('/nodes', undefined, 8000),
      fetchExtended ? saberApi('/saber/skills', undefined, 8000) : Promise.resolve(saberSkillsState),
      fetchExtended ? saberApi('/saber/heartbeat', undefined, 8000) : Promise.resolve(saberHeartbeatState),
      fetchExtended ? saberApi('/saber/core-memory', undefined, 8000) : Promise.resolve(saberCoreMemoryState),
    ]);
    if (epoch !== generation || !me) return;

    const healthVal = (healthRes.status === 'fulfilled' && healthRes.value && typeof healthRes.value === 'object')
      ? healthRes.value
      : null;

    if (statusRes.status === 'fulfilled' && statusRes.value && typeof statusRes.value === 'object') {
      const merged = {...statusRes.value};
      if (healthVal) {
        if (!merged.runtime_mode && healthVal.runtime_mode) merged.runtime_mode = healthVal.runtime_mode;
        if (merged.a2a_mounted === undefined && healthVal.a2a_mounted !== undefined) {
          merged.a2a_mounted = Boolean(healthVal.a2a_mounted);
        }
        if (!merged.running && healthVal.ok === true) {
          merged.running = true;
          merged.mode = merged.mode && merged.mode !== 'offline' ? merged.mode : (healthVal.mode || healthVal.runtime_mode || 'native-lite');
        }
      }
      if (!merged.runtime_mode) {
        const fw = String(merged.framework || '').trim().toLowerCase();
        merged.runtime_mode = merged.running ? (fw === 'native-lite' ? 'native-lite' : 'google-adk') : 'offline';
      }
      saberCommanderStatus = merged;
    } else if (healthVal && healthVal.ok === true) {
      const rtMode = String(healthVal.runtime_mode || healthVal.framework || 'google-adk').trim();
      saberCommanderStatus = {
        ...buildOfflineSaberStatus(''),
        running: true,
        ok: true,
        framework: healthVal.framework || rtMode,
        runtime_mode: rtMode,
        mode: healthVal.mode || (rtMode === 'native-lite' ? 'native-lite' : 'online'),
        a2a_mounted: Boolean(healthVal.a2a_mounted),
        a2a_enabled: Boolean(healthVal.a2a_mounted),
        paused: Boolean(healthVal.paused),
        revoked: Boolean(healthVal.revoked),
        form_id: healthVal.form_id || '',
        form_name: healthVal.form_name || '',
        node_id: healthVal.node_id || '',
      };
    } else {
      const code = statusRes.reason?.status;
      const offlineNote = code === 404
        ? '当前中继服务尚未启用 Saber 指挥接口'
        : 'Saber 独立 Sidecar 待机中';
      saberCommanderStatus = buildOfflineSaberStatus(offlineNote);
    }

    if (runsRes.status === 'fulfilled' && Array.isArray(runsRes.value?.runs)) {
      saberCommanderRuns = runsRes.value.runs;
    } else if (!saberCommanderStatus?.running) {
      saberCommanderRuns = [];
    }

    if (nodesRes.status === 'fulfilled' && Array.isArray(nodesRes.value?.nodes)) {
      saberFederatedNodes = nodesRes.value.nodes;
      saberLocalNodeId = String(nodesRes.value?.local_node?.node_id || '');
    }

    if (skillsRes.status === 'fulfilled' && skillsRes.value && typeof skillsRes.value === 'object') {
      saberSkillsState = skillsRes.value;
    } else if (!saberCommanderStatus?.running) {
      saberSkillsState = {ok: true, skills: [], count: 0, running: false};
    }

    if (hbRes.status === 'fulfilled' && hbRes.value && typeof hbRes.value === 'object') {
      saberHeartbeatState = hbRes.value;
    } else if (!saberCommanderStatus?.running) {
      saberHeartbeatState = {
        ok: true,
        enabled: false,
        interval_seconds: 1800,
        last_tick_at: '',
        last_status: 'offline',
        last_alerts: [],
        history: [],
        running: false,
      };
    }

    if (coreMemRes.status === 'fulfilled' && coreMemRes.value && typeof coreMemRes.value === 'object') {
      saberCoreMemoryState = coreMemRes.value;
    } else if (!saberCommanderStatus?.running) {
      saberCoreMemoryState = {ok: true, blocks: {}, fts5_enabled: false, running: false};
    }

    window.avalonSanctuary?.updateCommanderState?.(saberCommanderStatus, saberCommanderRuns, {
      enabled: true,
      nodes: saberFederatedNodes,
      localNodeId: saberLocalNodeId,
      skills: saberSkillsState,
      heartbeat: saberHeartbeatState,
      coreMemory: saberCoreMemoryState,
    });
    if (typeof enhanceSanctuaryRunsWithTraces === 'function') enhanceSanctuaryRunsWithTraces();
    updateDynamicIsland();
  } finally {
    saberCommanderProbing = false;
  }
}

async function openSaberRoundtable(roundtableId) {
  if (!me || typeof avalonRoundtable === 'undefined' || !(me.features?.roundtables || me.features?.structured_handoffs)) {
    notice('当前账号尚未开启圆桌视图');
    return;
  }
  setView('roundtable', false);
  const currentEpoch = generation;
  try {
    await avalonRoundtable.refresh(currentEpoch);
    if (!roundtableId || currentEpoch !== generation) return;
    if (typeof avalonRoundtable.selectRoundtable === 'function') {
      avalonRoundtable.selectRoundtable(String(roundtableId));
      return;
    }
    const data = await api('/roundtables');
    if (currentEpoch !== generation) return;
    const list = Array.isArray(data?.roundtables) ? data.roundtables : [];
    const idx = list.findIndex(item => item && item.id === roundtableId);
    if (idx >= 0) {
      const buttons = byId('nav-rt-list')?.querySelectorAll('.nav-rt-item');
      buttons?.[idx]?.click();
    }
  } catch {
    /* ignore navigation lookup errors */
  }
}

window.avalonSaberCommand = {
  async submit(prompt, scope, targetNodeId = '') {
    const text = String(prompt || '').trim();
    if (!text) throw new Error('请输入统筹指令');
    const targetScope = scope || thread?.scope || me?.scopes?.[0] || 'demo';
    const cleanTarget = String(targetNodeId || '').trim();
    const isRemoteNode = Boolean(cleanTarget && cleanTarget !== 'local' && cleanTarget !== saberLocalNodeId);
    let res;
    if (isRemoteNode) {
      let raw;
      try {
        raw = await saberApi(`/nodes/${encodeURIComponent(cleanTarget)}/command`, {
          prompt: text,
          scope: targetScope,
          wait_seconds: 25,
        }, 45000);
      } catch (err) {
        if (err?.policyDenied) {
          throw buildPolicyDeniedError(cleanTarget, err.payload?.error || err.message);
        }
        throw err;
      }
      const inner = raw?.reply && typeof raw.reply === 'object' ? raw.reply : {};
      if (raw?.policy_denied === true || inner?.policy_denied === true) {
        throw buildPolicyDeniedError(cleanTarget, inner?.error || raw?.error || '');
      }
      const replyText = inner.reply || inner.text || (inner.error
        ? `远端节点 ${cleanTarget} 执行失败：${inner.error}`
        : (raw?.status === 'pending'
          ? `指令已投递至节点 ${cleanTarget} 队列（等待远端节点下次同步）。`
          : `远端节点 ${cleanTarget} 状态：${raw?.status || 'ok'}`));
      res = {
        ...inner,
        reply: replyText,
        node_id: cleanTarget,
        envelope_id: raw?.envelope_id || '',
        federated_status: raw?.status || '',
      };
    } else {
      res = await saberApi('/saber/command', {prompt: text, scope: targetScope}, 95000);
    }
    if (res?.run) {
      saberCommanderRuns = [res.run, ...saberCommanderRuns.filter(r => r && r.id !== res.run.id)].slice(0, 6);
      window.avalonSanctuary?.updateCommanderState?.(saberCommanderStatus, saberCommanderRuns, {
        enabled: true,
        nodes: saberFederatedNodes,
        localNodeId: saberLocalNodeId,
      });
    }
    probeSaberCommander(true, generation);
    refresh();
    return res;
  },

  async loadMemory(limit = 30, query = '') {
    const params = new URLSearchParams({limit: String(limit || 30)});
    if (query) params.set('q', String(query));
    try {
      return await saberApi('/saber/memory?' + params.toString(), undefined, 8000);
    } catch (err) {
      if (err?.status === 404 || err?.status === 503 || !err?.status) {
        return {memories: [], total: 0, running: false};
      }
      throw err;
    }
  },

  async addMemory(content, category = 'preference') {
    const text = String(content || '').trim();
    if (!text) throw new Error('记忆内容不能为空');
    const res = await saberApi('/saber/memory', {
      action: 'add',
      content: text,
      category: category || 'preference',
    }, 12000);
    probeSaberCommander(true, generation);
    return res;
  },

  async deleteMemory(id) {
    if (!id) throw new Error('缺少记忆编号');
    const res = await saberApi('/saber/memory', {action: 'delete', id: String(id)}, 12000);
    probeSaberCommander(true, generation);
    return res;
  },

  async control(action) {
    const allowed = new Set(['pause', 'resume', 'revoke', 'reinstate']);
    if (!allowed.has(action)) throw new Error('不支持的控制动作');
    const res = await saberApi('/saber/control', {action}, 12000);
    await probeSaberCommander(true, generation);
    const toastMap = {
      pause: 'Saber 统筹指挥台已暂停',
      resume: 'Saber 统筹指挥台已恢复',
      revoke: '已撤回 Saber 统筹授权',
      reinstate: '已恢复 Saber 统筹授权',
    };
    if (toastMap[action]) notice(toastMap[action]);
    return res;
  },

  async setHeartbeatEnabled(enabled) {
    const res = await saberApi('/saber/heartbeat', {
      action: 'toggle',
      enabled: Boolean(enabled),
    }, 12000);
    saberHeartbeatState = res;
    window.avalonSanctuary?.updateCommanderState?.(saberCommanderStatus, saberCommanderRuns, {
      enabled: true,
      nodes: saberFederatedNodes,
      localNodeId: saberLocalNodeId,
      skills: saberSkillsState,
      heartbeat: saberHeartbeatState,
      coreMemory: saberCoreMemoryState,
    });
    probeSaberCommander(true, generation);
    notice(res?.enabled ? 'Saber 巡检心跳已开启' : 'Saber 巡检心跳已暂停');
    return res;
  },

  async runHeartbeatNow() {
    const res = await saberApi('/saber/heartbeat', {action: 'run_now'}, 15000);
    saberHeartbeatState = res;
    window.avalonSanctuary?.updateCommanderState?.(saberCommanderStatus, saberCommanderRuns, {
      enabled: true,
      nodes: saberFederatedNodes,
      localNodeId: saberLocalNodeId,
      skills: saberSkillsState,
      heartbeat: saberHeartbeatState,
      coreMemory: saberCoreMemoryState,
    });
    probeSaberCommander(true, generation);
    notice('Saber 只读巡检心跳已执行');
    return res;
  },

  async loadSkills() {
    const res = await saberApi('/saber/skills', undefined, 8000);
    saberSkillsState = res;
    return res;
  },

  async loadCoreMemory() {
    const res = await saberApi('/saber/core-memory', undefined, 8000);
    saberCoreMemoryState = res;
    return res;
  },

  openThread(threadId) {
    if (threadId) openThread(String(threadId));
  },

  openRoundtable(roundtableId) {
    return openSaberRoundtable(roundtableId);
  },
};

// SwiftUI Spring-Morphing Dynamic Island Bridge & Fused Composer Status Strip
// Delegates rendering & spring physics to window.avalonIsland (web/dynamic-island.js).
function updateComposeStatsStrip() {
  const actorNode = byId('compose-stat-actor');
  const onlineNode = byId('compose-stat-online');
  const gwNode = byId('compose-stat-gw');
  if (!actorNode || !onlineNode || !gwNode || !me) return;
  const agents = (me.members || []).filter(m => m.role === 'agent');
  const online = agents.filter(m => m.recent).length;
  const gw = typeof avalonGateway !== 'undefined' && avalonGateway.getSnapshot
    ? avalonGateway.getSnapshot()
    : null;
  const cooling = typeof avalonGateway !== 'undefined' && avalonGateway.countCooling
    ? avalonGateway.countCooling()
    : 0;
  actorNode.textContent = `${name(me.id)} · ${sseConnected ? 'SSE 实时' : '轮询'}`;
  onlineNode.textContent = `${online}/${agents.length} Agent 在线`;
  gwNode.textContent = gw?.running
    ? (cooling > 0 ? `网关 ${cooling} 冷却` : '模型网关在线')
    : '模型网关待机';
  updateSideFootStatus();
}

function mountDynamicIslandBridge() {
  if (typeof avalonIsland === 'undefined' || !avalonIsland.mount) return;
  avalonIsland.mount({
    onNavigate: (nextView, extra = {}) => {
      if (!nextView) return;
      setView(nextView);
      if (nextView === 'roundtable' && extra?.roundtableId && typeof avalonRoundtable?.selectRoundtable === 'function') {
        window.requestAnimationFrame(() => {
          avalonRoundtable.selectRoundtable(String(extra.roundtableId));
        });
      }
      if (nextView === 'allowances' && extra?.prefillSub) {
        const sub = extra.prefillSub;
        window.requestAnimationFrame(() => {
          const idEl = byId('allow-plan-id');
          const nameEl = byId('allow-plan-name');
          const unitEl = byId('allow-plan-unit');
          const l5El = byId('allow-plan-5h');
          const l7El = byId('allow-plan-7d');
          const warnEl = byId('allow-plan-warn');
          const critEl = byId('allow-plan-crit');
          const fold = byId('allow-plan-fold');
          if (idEl) idEl.value = sub.id || '';
          if (nameEl) nameEl.value = sub.name || '';
          const w5 = (sub.windows || []).find(w => w.label === '5h');
          const w7 = (sub.windows || []).find(w => w.label === '7d');
          if (unitEl) unitEl.value = (w5?.unit && w5.unit !== 'pct' ? w5.unit : (w7?.unit && w7.unit !== 'pct' ? w7.unit : 'tokens'));
          if (l5El) l5El.value = w5?.limit != null && w5.unit !== 'pct' ? String(w5.limit) : '';
          if (l7El) l7El.value = w7?.limit != null && w7.unit !== 'pct' ? String(w7.limit) : '';
          if (warnEl) warnEl.value = String(sub.warning_pct ?? 80);
          if (critEl) critEl.value = String(sub.critical_pct ?? 95);
          if (fold) {
            fold.open = true;
            if (typeof fold.scrollIntoView === 'function') {
              fold.scrollIntoView({behavior: 'smooth', block: 'nearest'});
            }
          }
          (l5El || idEl)?.focus();
        });
      }
    },
    onOpenPersona: personaId => {
      cardId = personaId;
      setView('grants');
    },
    onRefreshAllowances: async quiet => {
      if (typeof avalonAllowances === 'undefined') return;
      try {
        if (quiet && avalonAllowances.probeQuiet) {
          await avalonAllowances.probeQuiet();
        } else if (avalonAllowances.refreshNow) {
          await avalonAllowances.refreshNow();
          notice('订阅额度探针已刷新');
        }
      } catch (err) {
        if (!quiet) notice(err.message || '刷新探针失败');
      } finally {
        updateDynamicIsland();
      }
    },
    onRefreshGateway: async () => {
      const jobs = [];
      if (typeof avalonGateway !== 'undefined' && avalonGateway.probeQuiet) jobs.push(avalonGateway.probeQuiet());
      if (typeof avalonRoundtable !== 'undefined' && avalonRoundtable.probeQuiet) jobs.push(avalonRoundtable.probeQuiet());
      await Promise.allSettled(jobs);
      updateDynamicIsland();
    },
    onReloadGateway: async () => {
      if (typeof avalonGateway === 'undefined' || !avalonGateway.reloadNow) return;
      try {
        await avalonGateway.reloadNow();
        notice('模型网关配置已热重载');
      } catch (err) {
        notice(err.message || '热重载失败');
      } finally {
        updateDynamicIsland();
      }
    },
  });
}

let standaloneDispatch = null;

function syncPetToggleButton(visibleOverride) {
  const btn = byId('pet-toggle-btn');
  if (!btn) return;
  const visible = typeof visibleOverride === 'boolean'
    ? visibleOverride
    : (window.avalonPet?.isVisible ? Boolean(window.avalonPet.isVisible()) : true);
  btn.setAttribute('aria-pressed', String(visible));
  btn.title = visible ? '隐藏 Saber 伴随桌宠' : '显示 Saber 伴随桌宠';
}

function mountSaberPetBridge() {
  if (typeof avalonPet === 'undefined' || !avalonPet.mount) return;
  const host = byId('saber-pet-root');
  if (!host) return;
  avalonPet.mount({
    host,
    container: host,
    standalone: IS_STANDALONE_PET,
    onOpenSanctuaryDrawer: () => {
      if (!window.avalonSanctuary) return;
      const cur = window.avalonSanctuary.getMode();
      const isOpen = cur === 'sanctuary' || cur === 'docked';
      window.avalonSanctuary.setMode(isOpen ? 'focus' : 'sanctuary', false, isOpen ? {userAction: true} : null);
    },
    onNavigate: nextView => {
      if (nextView) setView(nextView);
    },
    onFormChange: formId => {
      if (formId && window.avalonSanctuary?.setForm) {
        window.avalonSanctuary.setForm(formId, {announce: false, fromPet: true});
        applyGlassPrefs(false);
      }
    },
    onVisibilityChange: visible => {
      syncPetToggleButton(Boolean(visible));
    },
  });
  const btn = byId('pet-toggle-btn');
  if (btn && !btn.dataset.petBound) {
    btn.dataset.petBound = '1';
    btn.addEventListener('click', () => {
      if (window.avalonSanctuary?.getMode?.() === 'sanctuary') {
        window.avalonSanctuary.setMode('focus');
        window.avalonPet?.setVisible?.(true);
        syncPetToggleButton();
        return;
      }
      if (window.avalonPet?.toggleVisible) {
        window.avalonPet.toggleVisible();
        syncPetToggleButton();
      }
    });
  }
  if (!IS_STANDALONE_PET && window.avalonSanctuary?.getMode) {
    window.avalonPet?.setSanctuaryAutoHide?.(window.avalonSanctuary.getMode() === 'sanctuary');
  }
  syncPetToggleButton();
}

function updateDynamicIsland() {
  if (!me) {
    const emptySnap = {me: null, offline, sseConnected};
    window.avalonIsland?.update(emptySnap);
    window.avalonPet?.setTelemetry?.(emptySnap);
    return;
  }
  const currentTasks = IS_STANDALONE_OVERLAY
    ? (Array.isArray(standaloneDispatch?.tasks) ? standaloneDispatch.tasks : [])
    : (Array.isArray(thread?.tasks) ? thread.tasks : []);
  const activeStatuses = new Set(['queued', 'accepted', 'running', 'clarification', 'decision', 'waiting_peer']);
  const activeTasks = currentTasks.filter(t => activeStatuses.has(t.status)).length;
  const decisionTasks = currentTasks.filter(t => t.status === 'decision').length;
  const pendingAcceptance = IS_STANDALONE_OVERLAY && Array.isArray(standaloneDispatch?.pending_acceptance)
    ? standaloneDispatch.pending_acceptance.length
    : currentTasks.filter(t => t.status === 'succeeded' && t.acceptance_status === 'pending').length;
  const rtSnap = typeof avalonRoundtable !== 'undefined' && avalonRoundtable.getSnapshot
    ? avalonRoundtable.getSnapshot()
    : {openRoundtables: 0, activeHandoffs: 0};
  const allowancesRaw = typeof avalonAllowances !== 'undefined' && avalonAllowances.getRawData
    ? avalonAllowances.getRawData()
    : null;
  const gateway = typeof avalonGateway !== 'undefined' && avalonGateway.getSnapshot
    ? avalonGateway.getSnapshot()
    : null;
  const gatewayCooling = typeof avalonGateway !== 'undefined' && avalonGateway.countCooling
    ? avalonGateway.countCooling()
    : 0;

  const telemetrySnapshot = {
    me,
    offline,
    sseConnected,
    allowancesRaw,
    gateway,
    gatewayCooling,
    commanderNodes: saberFederatedNodes,
    localNodeId: saberLocalNodeId,
    openRoundtables: rtSnap.runningRoundtables || 0,
    activeHandoffs: rtSnap.activeHandoffs || 0,
    pendingDrafts: rtSnap.pendingDrafts || 0,
    pendingSignoffs: rtSnap.pendingSignoffs || 0,
    pendingDraftRtId: rtSnap.pendingDraftRtId || '',
    pendingSignoffRtId: rtSnap.pendingSignoffRtId || '',
    recentCollabMessage: rtSnap.recentCollabMessage || null,
    activeTasks,
    decisionTasks,
    pendingAcceptance,
    derived: typeof avalonSaber !== 'undefined' && avalonSaber.SaberStatus?.getCurrent
      ? avalonSaber.SaberStatus.getCurrent()
      : null,
  };

  window.avalonIsland?.update(telemetrySnapshot);
  window.avalonPet?.setTelemetry?.(telemetrySnapshot);
  updateComposeStatsStrip();
  if (typeof renderActiveFleetDock === 'function') renderActiveFleetDock();
  if (typeof maybeRefreshAmbientTelemetry === 'function') maybeRefreshAmbientTelemetry();
}

function closeIslandPopover(restoreFocus = false) { window.avalonIsland?.close(restoreFocus); }

function openIslandPopover(tab) {
  window.avalonIsland?.open(tab, {pin: true});
}

// Complete Dark / Light Theme System (html[data-color-scheme="dark" | "light"])
// Persisted in localStorage['avalon.color.scheme'], default 'dark'.
const COLOR_SCHEME_STORAGE_KEY = 'avalon.color.scheme';
let colorScheme = 'dark';

function loadColorScheme() {
  try {
    const saved = window.localStorage.getItem(COLOR_SCHEME_STORAGE_KEY);
    if (saved === 'light' || saved === 'dark') colorScheme = saved;
  } catch { /* ignore */ }
}

function applyColorScheme(nextScheme, persist = false) {
  colorScheme = nextScheme === 'light' ? 'light' : 'dark';
  document.documentElement.dataset.colorScheme = colorScheme;
  if (persist) {
    try { window.localStorage.setItem(COLOR_SCHEME_STORAGE_KEY, colorScheme); } catch { /* ignore */ }
  }
  const isLight = colorScheme === 'light';
  const toggleBtn = byId('theme-toggle');
  if (toggleBtn) {
    toggleBtn.setAttribute('aria-pressed', String(isLight));
    toggleBtn.title = isLight ? '切换深色墨曜主题' : '切换浅色纸境主题';
  }
  const sideThemeBtn = byId('side-theme-toggle');
  if (sideThemeBtn) {
    sideThemeBtn.setAttribute('aria-pressed', String(isLight));
    sideThemeBtn.title = isLight ? '切换深色墨曜主题' : '切换浅色纸境主题';
    const sideThemeLabel = byId('side-theme-label');
    if (sideThemeLabel) sideThemeLabel.textContent = isLight ? '深色主题' : '浅色主题';
  }
  for (const btn of document.querySelectorAll('[data-color-scheme-btn]')) {
    btn.setAttribute('aria-pressed', String(btn.dataset.colorSchemeBtn === colorScheme));
  }
  window.avalonSanctuary?.setColorScheme?.(colorScheme);
  try {
    window.__AVALON_NATIVE__?.setColorScheme?.(colorScheme);
  } catch { /* ignore */ }
}

function initColorScheme() {
  loadColorScheme();
  applyColorScheme(colorScheme, false);

  const toggleScheme = () => applyColorScheme(colorScheme === 'light' ? 'dark' : 'light', true);
  byId('theme-toggle')?.addEventListener('click', toggleScheme);
  byId('side-theme-toggle')?.addEventListener('click', toggleScheme);
  for (const btn of document.querySelectorAll('[data-color-scheme-btn]')) {
    btn.addEventListener('click', () => {
      applyColorScheme(btn.dataset.colorSchemeBtn, true);
    });
  }
  window.addEventListener('storage', ev => {
    if (ev.key === COLOR_SCHEME_STORAGE_KEY && (ev.newValue === 'light' || ev.newValue === 'dark')) {
      applyColorScheme(ev.newValue, false);
    }
  });
}

// Live Sanctuary Glass & Dual-Curtain Appearance Controller
// Strict CSP compliant: data-* attribute toggles only, zero inline style writes.
const GLASS_STORAGE_KEY = 'avalon.glass.prefs.v1';
const GLASS_PRESETS = Object.freeze({
  clear: {blur: '2', frost: '1', dim: '1'},
  frosted: {blur: '3', frost: '3', dim: '2'},
  deep: {blur: '2', frost: '4', dim: '4'},
});
let glassPrefs = {preset: 'clear', blur: '2', frost: '1', dim: '1', sky: 'on', curtain: 'auto'};

function updateStageCurtain() {
  if (IS_STANDALONE_OVERLAY) return;
  let next = 'reading';
  if (glassPrefs.curtain === 'calm') {
    next = 'reading';
  } else if (glassPrefs.curtain === 'vivid') {
    next = 'hero';
  } else {
    const loginVisible = !byId('login')?.hidden;
    const heroEmptyVisible = Boolean(me) && view === 'discussion' && (!selected || heroNewSession || !byId('empty-thread')?.hidden);
    next = (loginVisible || heroEmptyVisible) ? 'hero' : 'reading';
  }
  document.documentElement.dataset.stageCurtain = next;
  window.avalonSanctuary?.setCurtain?.(next);
  window.avalonSanctuary?.syncVisibility?.();
}

function loadGlassPrefs() {
  try {
    const raw = window.localStorage.getItem(GLASS_STORAGE_KEY);
    if (!raw) return;
    const parsed = JSON.parse(raw);
    if (parsed && typeof parsed === 'object') {
      if (['clear', 'frosted', 'deep'].includes(parsed.preset)) glassPrefs.preset = parsed.preset;
      else if (parsed.preset === 'custom') glassPrefs.preset = 'frosted';
      if (['0', '1', '2', '3'].includes(String(parsed.blur))) glassPrefs.blur = String(parsed.blur);
      if (['0', '1', '2', '3', '4'].includes(String(parsed.frost))) glassPrefs.frost = String(parsed.frost);
      if (['0', '1', '2', '3', '4'].includes(String(parsed.dim))) glassPrefs.dim = String(parsed.dim);
      if (['on', 'off'].includes(parsed.sky)) glassPrefs.sky = parsed.sky;
      if (['auto', 'calm', 'vivid'].includes(parsed.curtain)) glassPrefs.curtain = parsed.curtain;
    }
  } catch { /* ignore */ }
}

function saveGlassPrefs() {
  try {
    window.localStorage.setItem(GLASS_STORAGE_KEY, JSON.stringify(glassPrefs));
  } catch { /* ignore */ }
}

function applyGlassPrefs(persist = false) {
  const root = document.documentElement;
  root.dataset.glassPreset = glassPrefs.preset;
  root.dataset.glassBlur = glassPrefs.blur;
  root.dataset.glassFrost = glassPrefs.frost;
  root.dataset.glassDim = glassPrefs.dim;
  root.dataset.glassSky = glassPrefs.sky;
  root.dataset.curtainPolicy = glassPrefs.curtain;
  if (persist) saveGlassPrefs();

  window.avalonSanctuary?.setSkyEnabled(glassPrefs.sky !== 'off');
  updateStageCurtain();

  for (const btn of document.querySelectorAll('[data-color-scheme-btn]')) {
    btn.setAttribute('aria-pressed', String(btn.dataset.colorSchemeBtn === colorScheme));
  }
  for (const btn of document.querySelectorAll('[data-curtain-policy-btn]')) {
    btn.setAttribute('aria-pressed', String(btn.dataset.curtainPolicyBtn === glassPrefs.curtain));
  }
  for (const btn of document.querySelectorAll('[data-glass-preset-btn]')) {
    btn.setAttribute('aria-pressed', String(btn.dataset.glassPresetBtn === glassPrefs.preset));
  }
  for (const btn of document.querySelectorAll('[data-glass-blur-btn]')) {
    btn.setAttribute('aria-pressed', String(btn.dataset.glassBlurBtn === glassPrefs.blur));
  }
  for (const btn of document.querySelectorAll('[data-glass-frost-btn]')) {
    btn.setAttribute('aria-pressed', String(btn.dataset.glassFrostBtn === glassPrefs.frost));
  }
  for (const btn of document.querySelectorAll('[data-glass-dim-btn]')) {
    btn.setAttribute('aria-pressed', String(btn.dataset.glassDimBtn === glassPrefs.dim));
  }
  const skyBtn = byId('appearance-sky-toggle');
  if (skyBtn) {
    const on = glassPrefs.sky !== 'off';
    skyBtn.setAttribute('aria-pressed', String(on));
    skyBtn.textContent = on ? tr('common.on', '已开启') : tr('common.off', '已关闭');
  }
  const activeScenePref = window.avalonSanctuary?.getScenePref?.() || root.dataset.sanctuaryScene || 'auto';
  for (const btn of document.querySelectorAll('[data-sanctuary-scene-btn]')) {
    const isAct = btn.dataset.sanctuarySceneBtn === activeScenePref;
    btn.setAttribute('aria-pressed', String(isAct));
    btn.classList.toggle('is-active', isAct);
  }
  const activeForm = window.avalonSanctuary?.getForm?.() || root.dataset.sanctuaryForm || 'knight';
  for (const btn of document.querySelectorAll('[data-appearance-form]')) {
    const isAct = btn.dataset.appearanceForm === activeForm;
    btn.setAttribute('aria-pressed', String(isAct));
    btn.classList.toggle('is-active', isAct);
  }
}

function closeAppearancePopover(restoreFocus = false) {
  const pop = byId('appearance-popover');
  const toggle = byId('appearance-toggle');
  if (!pop || pop.hidden) return;
  pop.hidden = true;
  if (toggle) toggle.setAttribute('aria-expanded', 'false');
  if (restoreFocus && toggle) toggle.focus();
}

function toggleAppearancePopover() {
  const pop = byId('appearance-popover');
  const toggle = byId('appearance-toggle');
  if (!pop || !toggle) return;
  const opening = pop.hidden;
  if (opening) {
    closeIslandPopover(false);
    applyGlassPrefs(false);
    window.avalonDesktopPrefs?.refresh?.();
  }
  pop.hidden = !opening;
  toggle.setAttribute('aria-expanded', String(opening));
}

function initGlassAppearance() {
  loadGlassPrefs();
  applyGlassPrefs(false);

  byId('appearance-toggle')?.addEventListener('click', ev => {
    ev.stopPropagation();
    toggleAppearancePopover();
  });
  byId('appearance-close')?.addEventListener('click', () => closeAppearancePopover(true));

  for (const btn of document.querySelectorAll('[data-curtain-policy-btn]')) {
    btn.addEventListener('click', () => {
      const policy = btn.dataset.curtainPolicyBtn;
      if (!['auto', 'calm', 'vivid'].includes(policy)) return;
      glassPrefs.curtain = policy;
      applyGlassPrefs(true);
    });
  }
  for (const btn of document.querySelectorAll('[data-glass-preset-btn]')) {
    btn.addEventListener('click', () => {
      const key = btn.dataset.glassPresetBtn;
      const preset = GLASS_PRESETS[key];
      if (!preset) return;
      glassPrefs = {...glassPrefs, preset: key, ...preset};
      applyGlassPrefs(true);
    });
  }
  for (const btn of document.querySelectorAll('[data-glass-blur-btn]')) {
    btn.addEventListener('click', () => {
      glassPrefs.blur = btn.dataset.glassBlurBtn;
      glassPrefs.preset = 'custom';
      applyGlassPrefs(true);
    });
  }
  for (const btn of document.querySelectorAll('[data-glass-frost-btn]')) {
    btn.addEventListener('click', () => {
      glassPrefs.frost = btn.dataset.glassFrostBtn;
      glassPrefs.preset = 'custom';
      applyGlassPrefs(true);
    });
  }
  for (const btn of document.querySelectorAll('[data-glass-dim-btn]')) {
    btn.addEventListener('click', () => {
      glassPrefs.dim = btn.dataset.glassDimBtn;
      glassPrefs.preset = 'custom';
      applyGlassPrefs(true);
    });
  }
  byId('appearance-sky-toggle')?.addEventListener('click', () => {
    glassPrefs.sky = glassPrefs.sky === 'off' ? 'on' : 'off';
    applyGlassPrefs(true);
  });
  for (const btn of document.querySelectorAll('[data-sanctuary-scene-btn]')) {
    btn.addEventListener('click', () => {
      const sceneKey = btn.dataset.sanctuarySceneBtn;
      if (sceneKey && window.avalonSanctuary?.setScene) {
        window.avalonSanctuary.setScene(sceneKey);
        applyGlassPrefs(false);
      }
    });
  }
  for (const btn of document.querySelectorAll('[data-appearance-form]')) {
    btn.addEventListener('click', () => {
      const formId = btn.dataset.appearanceForm;
      if (formId && window.avalonSanctuary?.setForm) {
        window.avalonSanctuary.setForm(formId);
        applyGlassPrefs(false);
      }
    });
  }

  document.addEventListener('pointerdown', ev => {
    const pop = byId('appearance-popover');
    const toggle = byId('appearance-toggle');
    if (!pop || pop.hidden) return;
    if (!pop.contains(ev.target) && (!toggle || !toggle.contains(ev.target))) {
      closeAppearancePopover(false);
    }
  });
}

function canShowView(requested) {
  if (!me) return false;
  const rtOnly = isRoundtableOnlyUser(me);
  return Object.hasOwn(navigation, requested)
    && (requested !== 'discussion' || canUseThreads(me))
    && (requested !== 'activity' || canUseActivity(me))
    && (requested !== 'grants' || canUseGrants(me))
    && (requested !== 'desk' || (!rtOnly && me.features?.personal_dispatch && personalEnabled()))
    && (requested !== 'roundtable' || ((me.features?.roundtables || me.features?.structured_handoffs || rtOnly) && typeof avalonRoundtable !== 'undefined'))
    && (requested !== 'allowances' || (!rtOnly && me.features?.allowances && typeof avalonAllowances !== 'undefined'))
    && (requested !== 'agents' || (!rtOnly && me.features?.agents && typeof avalonAgents !== 'undefined'))
    && (requested !== 'extensions' || window.AvalonExtensions?.allowed())
    && (requested !== 'connections' || window.AvalonLinkStatus?.allowed())
    && (!['library','artifacts'].includes(requested) || window.AvalonData?.allowed(requested))
    && (requested !== 'extension-workspace' || window.AvalonExtensions?.installed('avalon.workspace'))
    && (requested !== 'gateway' || (!rtOnly && me.features?.gateway && typeof avalonGateway !== 'undefined'));
}

function setView(next, reload = true) {
  if (originDialog && next !== 'discussion') leaveOriginInbox();
  if (next === 'team') next = 'grants';
  if (!canShowView(next)) return;
  closeDrawer(false);
  collapseNarrowSanctuaryIfOpen();
  closeIslandPopover(false);
  closeAppearancePopover(false);
  if (view === 'discussion' && next !== view) saveDraft();
  const changed = view !== next;
  if (changed) {
    if (view === 'discussion') sourceThread = pendingMessage = '';
    if (view === 'gateway') window.avalonGateway?.leave?.();
    if (view === 'agents') window.avalonAgents?.leave?.();
    if (view === 'extensions') window.AvalonExtensions?.leave();
    if (view === 'extension-workspace') window.AvalonWorkspacePage?.reset();
    if (view === 'library' || view === 'artifacts') window.AvalonData?.leave();
    if (view === 'connections') window.AvalonLinkStatus?.leave();
    view = next;
    generation++;
    activityPageSerial++;
    paging = false;
  }
  for (const [key, [panel, nav]] of Object.entries(navigation)) {
    byId(panel).hidden = key !== view;
    byId(nav).setAttribute('aria-pressed', String(key === view));
  }
  navDropdownOpen.discussion = view === 'discussion';
  navDropdownOpen.roundtable = view === 'roundtable';
  syncNavDropdowns();
  byId('task-rail').hidden = view !== 'discussion';
  document.querySelector('.layout').dataset.view = view;
  if (view === 'gateway') window.avalonGateway?.prepareView?.();
  if (view === 'extensions') window.AvalonExtensions?.prepare();
  if (view === 'library' || view === 'artifacts') window.AvalonData?.prepare();
  if (view === 'connections') window.AvalonLinkStatus?.prepare();
  if (typeof avalonSanctuary !== 'undefined' && avalonSanctuary.suggestFormForView) {
    avalonSanctuary.suggestFormForView(view);
  }
  updateStageCurtain();
  threadListSnapshot = undefined;
  renderList();
  if (typeof avalonRoundtable !== 'undefined' && avalonRoundtable.renderSidebar) {
    avalonRoundtable.renderSidebar();
  }
  const url = new URL(window.location.href);
  if (view === 'discussion' && selected) url.searchParams.set('thread', selected);
  else url.searchParams.delete('thread');
  url.searchParams.set('view', view);
  if (view !== 'gateway') url.searchParams.delete('gatewayTab');
  else url.searchParams.set('gatewayTab', window.avalonGateway.currentTab());
  if (view !== 'extensions') url.searchParams.delete('extensionTab');
  else url.searchParams.set('extensionTab', window.AvalonExtensions.current());
  if (view !== 'library') url.searchParams.delete('libraryTab');
  else url.searchParams.set('libraryTab', window.AvalonData.current());
  url.hash = '';
  history.replaceState(null, '', url);
  if (reload) refresh();
}

function statusLine(id, message = '', error = false) {
  const node = byId(id);
  node.textContent = message;
  node.hidden = !message;
  node.classList.toggle('error', error);
}

function syncStatus(state, label) {
  lastSyncState = state;
  const sync = byId('sync-status');
  sync.dataset.state = state;
  sync.textContent = label;
  syncSaberStatus(state);
  updateSideFootStatus();
}

function groupOf(kind) { return eventGroups[kind] || 'progress'; }

function renderActivity() {
  const filter = byId('activity-filter').value;
  const selector = byId('activity-member');
  const members = new Map(me.members.map(item => [item.id, item.name]));
  for (const item of activity) {
    for (const id of [item.actor, item.target]) if (id && !members.has(id)) members.set(id, name(id));
  }
  const roster = JSON.stringify([...members]);
  if (roster !== activityMemberSnapshot) {
    activityMemberSnapshot = roster;
    const selectedMember = selector.value;
    selector.replaceChildren(new Option('全部成员', ''), ...[...members].map(([id, label]) => new Option(label, id)));
    if (members.has(selectedMember)) selector.value = selectedMember;
  }
  const member = selector.value;
  const events = activity.filter(item => (!member || item.actor === member || item.target === member)
    && (filter === 'all' || groupOf(item.kind) === filter));
  const coverage = activitySource === 'legacy' ? '兼容视图 · 最近 ' + legacyThreads.size + ' 个原帖 · ' : '';
  byId('activity-count').textContent = coverage + '已加载 ' + activity.length + ' 条 · 显示 ' + events.length + ' 条';
  byId('activity-more').hidden = !activityCursor;
  byId('activity-more').disabled = paging;
  statusLine('activity-state', events.length ? '' : (activity.length ? '已加载的记录中没有符合筛选条件的交流。' : '还没有可见的交流记录。可到「讨论原帖」新建一帖。'));
  const snapshot = JSON.stringify([filter, member, events, me.members.map(item => [item.id, item.name])]);
  if (snapshot === activitySnapshot) return;
  activitySnapshot = snapshot;
  const nodes = [];
  let previousDate = '';
  for (const item of events) {
    const at = new Date(item.at);
    const date = at.toLocaleDateString('zh-CN', {year:'numeric', month:'2-digit', day:'2-digit'});
    if (date !== previousDate) {
      nodes.push(el('h2', date, 'activity-date'));
      previousDate = date;
    }
    const row = button(null, () => openThread(item.thread_id, item.id), 'activity-row');
    const clock = el('time', at.toLocaleTimeString('zh-CN', {hour12:false, hour:'2-digit', minute:'2-digit', second:'2-digit'}));
    clock.dateTime = item.at;
    const route = el('span', null, 'activity-route');
    route.append(el('strong', name(item.actor)), el('span', item.target ? '→ ' + name(item.target) : '本帖记录', 'route-to'));
    const content = el('span', null, 'activity-content');
    content.append(pill(item.kind), el('span', item.text, 'activity-text'), el('small', item.thread_title, 'activity-origin'));
    row.title = '查看原帖 · ' + item.thread_title;
    row.append(clock, route, content);
    nodes.push(row);
  }
  byId('activity-events').replaceChildren(...nodes);
}

function showLegacyEvents() {
  activity = legacyEvents.slice(0, legacyLimit);
  activityCursor = activity.length < legacyEvents.length ? 'legacy' : null;
  renderActivity();
}

async function readLegacyActivity(epoch) {
  // Old services expose per-thread records. Poll only changed threads in a bounded recent set.
  const next = new Map();
  for (const item of threads.slice(0, 8)) {
    let cached = legacyThreads.get(item.id);
    if (!cached || cached.updated !== item.updated_at) {
      const data = await api('/threads/' + encodeURIComponent(item.id));
      if (epoch !== generation) return;
      cached = {updated:item.updated_at, events:data.messages.slice().reverse().map(message => ({
        id:message.id, actor:message.actor, target:message.target, kind:message.kind,
        text:message.text, at:message.at, thread_id:data.id, thread_title:data.title,
      }))};
    }
    next.set(item.id, cached);
  }
  if (epoch !== generation) return;
  activitySource = 'legacy';
  legacyThreads = next;
  legacyEvents = [...next.values()].flatMap(item => item.events)
    .sort((a, b) => b.at.localeCompare(a.at));
  showLegacyEvents();
}

async function readActivity(epoch) {
  if (activitySource === 'legacy' && Date.now() < retryActivityApiAt) return readLegacyActivity(epoch);
  let page;
  try {
    page = await api('/activity?limit=50');
  } catch (error) {
    if (epoch !== generation || error.status !== 404) throw error;
    retryActivityApiAt = Date.now() + 30000;
    return readLegacyActivity(epoch);
  }
  if (epoch !== generation) return;
  if (activitySource === 'legacy') {
    activitySource = 'api';
    activity = [];
    legacyEvents = [];
    legacyThreads.clear();
  }
  const head = page.events;
  const overlap = activity.findIndex(item => item.id === head.at(-1)?.id);
  if (overlap < 0) {
    // A full new window can hide a gap. Its own cursor is the only valid continuation.
    activityPageSerial++;
    paging = false;
    activity = head;
    activityCursor = page.next_cursor;
  } else {
    activity = [...head, ...activity.slice(overlap + 1)];
  }
  renderActivity();
}

async function moreActivity() {
  if (paging || !activityCursor) return;
  if (activitySource === 'legacy') {
    legacyLimit += 50;
    showLegacyEvents();
    return;
  }
  const serial = activityPageSerial;
  const epoch = generation;
  paging = true;
  byId('activity-more').disabled = true;
  try {
    const page = await api('/activity?limit=50&before=' + encodeURIComponent(activityCursor));
    if (serial !== activityPageSerial || epoch !== generation || view !== 'activity') return;
    const seen = new Set(activity.map(item => item.id));
    activity.push(...page.events.filter(item => !seen.has(item.id)));
    activityCursor = page.next_cursor;
    renderActivity();
  } catch (error) {
    if (epoch === generation) report(error);
  } finally {
    if (serial === activityPageSerial) {
      paging = false;
      byId('activity-more').disabled = false;
    }
  }
}

function fieldText(label, value, className) {
  const field = el('span', null, className);
  field.append(el('span', label, 'small-label'), document.createTextNode(value));
  return field;
}

function grantPill(member) {
  const cls = Object.hasOwn(grantStates, member.status) ? member.status : 'other';
  return el('span', grantStates[member.status] || member.status, 'pill status-' + cls);
}

function expiry(member) {
  // The original host also serves new static assets and returns the wire deadline.
  if (member.kind === 'paired' && (!member.expires_at || member.expires_at.startsWith('9999-01-01'))) {
    return '机主撤销时结束';
  }
  return member.expires_at ? new Date(member.expires_at).toLocaleString('zh-CN', {hour12:false}) :
    (member.status === 'active' ? '未设置到期时间' : '未记录有效期');
}

function renderPersonas() {
  const snapshot = JSON.stringify(personas);
  statusLine('persona-state', personas.length ? '' : '当前没有可见的 Agent 授权记录。');
  if (personaSnapshot === snapshot) return;
  personaSnapshot = snapshot;
  const rows = personas.map(member => {
    const row = button(null, () => openPersona(member.id), 'persona-row');
    const identity = el('span', null, 'persona-identity');
    const text = el('span');
    text.append(el('strong', member.name), el('small', channelNames[member.kind] || member.kind));
    identity.append(avatar(member.id), text);
    row.append(identity, fieldText('授权范围', member.scopes.join('、') || '未授予项目', 'persona-scope'),
      fieldText('有效期', expiry(member), 'persona-expiry'), grantPill(member));
    return row;
  });
  byId('persona-list').replaceChildren(...rows);
  if (byId('persona-dialog').open) renderPersonaDetail();
}

function renderPersonaDetail() {
  const member = personas.find(item => item.id === cardId);
  if (!member) {
    if (byId('persona-dialog').open) byId('persona-dialog').close();
    return;
  }
  byId('persona-title').textContent = member.name;
  const stats = member.activity;
  const fields = el('dl', null, 'persona-data');
  for (const [title, value] of [
    ['成员标识', member.id], ['授权人', member.principal], ['通道', channelNames[member.kind] || member.kind],
    ['接单规则', member.policy], ['项目范围', member.scopes.join('、') || '未授予项目'],
    ['能力', member.capabilities.join('、') || '未声明'], ['有效期', expiry(member)],
    ['可见活动', stats.sent + ' 条发言与回执，含 ' + stats.completed + ' 条完成回执'],
    ['最近活动', stats.last_at ? time(stats.last_at, true) : '暂无记录'],
  ]) addPair(fields, title, value);
  const detail = byId('persona-detail');
  const binding = member.mandate_id ? '主体与设备的签名依据可在对应委托书中核对。' : '这条通道记录仅标识中继成员。主体和设备归属请在委托书中核对。';
  detail.replaceChildren(grantPill(member), el('p', binding, 'identity-note'), fields);
  if (member.mandate_id && personalEnabled()) {
    detail.append(button('查看这份委托书', () => {
      byId('persona-dialog').close();
      personalDesk.openMandate(member.mandate_id);
    }, 'text-control'));
  }
  if (member.declared_skills?.length) {
    const list = el('ul', null, 'persona-audit');
    for (const skill of member.declared_skills) {
      list.append(el('li', [skill.name || skill.id, skill.description].filter(Boolean).join(' · ')));
    }
    detail.append(el('h3', '成员自述的业务技能'), list);
  }
  if (member.audit.length) {
    const records = el('ul', null, 'persona-audit');
    for (const row of member.audit) records.append(el('li', time(row.at, true) + ' · ' + row.operation));
    detail.append(el('h3', '授权记录'), records);
  }
  if (expectedGrant && (member.revision !== expectedGrant.revision || !member.revocable)) {
    expectedGrant = null;
    statusLine('persona-feedback', '授权状态已有更新，请核对当前名片。');
  }
  byId('revoke-box').hidden = !expectedGrant;
  byId('persona-actions').hidden = !!expectedGrant;
  if (byId('persona-edit-btn')) {
    byId('persona-edit-btn').hidden = !(me?.is_owner && member.id !== 'owner');
  }
  byId('revoke-request').hidden = !member.revocable || !member.revision;
  byId('revoke-request').disabled = cardBusy;
  byId('download-card').disabled = cardBusy;
  byId('revoke-confirm').disabled = cardBusy;
}

function openPersona(id) {
  cardId = id;
  expectedGrant = null;
  statusLine('persona-feedback');
  renderPersonaDetail();
  byId('persona-dialog').showModal();
}

let govPolicy = null;
let pendingGovPolicy = '';
let govBusy = false;

function renderGovernancePolicy() {
  const area = byId('governance-policy-area');
  if (!area) return;
  if (!govPolicy) {
    area.hidden = true;
    return;
  }
  area.hidden = false;
  const cur = govPolicy.merge_policy || 'human_only';
  const badge = byId('gov-policy-badge');
  if (badge) {
    badge.textContent = GOV_POLICY_LABELS[cur] || cur;
    badge.className = 'pill ' + (cur === 'human_only' ? 'status-active' : 'status-decision');
  }
  const keyChip = byId('gov-relay-key');
  const pubKey = govPolicy.relay_public_key_fingerprint || me?.relay_public_key_fingerprint
    || govPolicy.relay_public_key || me?.relay_public_key;
  if (keyChip) {
    const fp = typeof pubKey === 'object' ? (pubKey?.fingerprint || pubKey?.hex || '') : String(pubKey || '');
    keyChip.hidden = !fp;
    if (fp) keyChip.textContent = '账本密钥 ' + fp.slice(0, 16);
  }
  const sel = byId('gov-policy-select');
  if (sel) {
    const opts = Array.isArray(govPolicy.options) && govPolicy.options.length
      ? govPolicy.options
      : ['human_only', 'staged_dev_auto', 'rollback_after_gate'];
    const labelsMap = {
      human_only: '仅人工合并 (human_only · 默认)',
      staged_dev_auto: '开发分支门禁自动合并 (staged_dev_auto)',
      rollback_after_gate: '门禁失败自动回滚 (rollback_after_gate)',
    };
    const prevVal = pendingGovPolicy || cur;
    sel.replaceChildren(...opts.map(v => new Option(labelsMap[v] || v, v)));
    sel.value = opts.includes(prevVal) ? prevVal : cur;
    sel.disabled = govBusy;
  }
  const meta = byId('gov-policy-meta');
  if (meta) {
    const chips = [];
    if (govPolicy.require_publication_check !== false) chips.push(el('span', '发布隐私检查 · 必须', 'pill gw-stat-chip'));
    if (govPolicy.require_full_tests !== false) chips.push(el('span', '全量测试 · 必须', 'pill gw-stat-chip'));
    if (govPolicy.updated_at) chips.push(el('span', '更新于 ' + time(govPolicy.updated_at, true), 'muted'));
    meta.replaceChildren(...chips);
  }
  const cBox = byId('gov-confirm-box');
  if (cBox) cBox.hidden = !pendingGovPolicy;
  if (byId('gov-policy-save')) byId('gov-policy-save').disabled = govBusy;
  if (byId('gov-confirm-ok')) byId('gov-confirm-ok').disabled = govBusy;
  if (byId('gov-confirm-cancel')) byId('gov-confirm-cancel').disabled = govBusy;
}

async function readGovernancePolicy(epoch) {
  if (!me?.is_owner) {
    govPolicy = null;
    renderGovernancePolicy();
    return;
  }
  try {
    const res = await api('/governance/policy');
    if (epoch !== generation) return;
    govPolicy = res;
    renderGovernancePolicy();
  } catch (error) {
    if (epoch !== generation) return;
    if (error.status === 401) throw error;
    // Gracefully hide when endpoint is not available (404 / 403).
    govPolicy = null;
    renderGovernancePolicy();
  }
}

async function saveGovernancePolicy(targetPolicy) {
  if (govBusy || !targetPolicy) return;
  govBusy = true;
  renderGovernancePolicy();
  statusLine('gov-policy-state', '正在保存治理策略…');
  try {
    const res = await api('/governance/policy', {merge_policy: targetPolicy, confirm: true});
    govPolicy = res;
    pendingGovPolicy = '';
    statusLine('gov-policy-state', '治理策略已更新为「' + (GOV_POLICY_LABELS[res.merge_policy] || res.merge_policy) + '」。');
    notice('PR 合并闸门策略已更新');
  } catch (error) {
    if (error.status === 401) report(error);
    else statusLine('gov-policy-state', error.message || '保存治理策略失败', true);
  } finally {
    govBusy = false;
    renderGovernancePolicy();
  }
}

async function readPersonas(epoch) {
  const serial = ++personaReadSerial;
  const result = await api('/personas');
  if (epoch !== generation || serial !== personaReadSerial) return;
  personas = result.members;
  canInvite = result.can_invite === true;
  byId('invite-persona').hidden = !(me?.features?.persona_invites && canInvite);
  renderPersonas();
  await readGovernancePolicy(epoch);
  if (epoch !== generation || serial !== personaReadSerial) return;
  const withMandates = personalEnabled() && result.can_manage_mandates === true;
  byId('mandate-area').hidden = !withMandates;
  if (withMandates) {
    try { await personalDesk.readRegistry(epoch); }
    catch (error) {
      if (error.status === 401) throw error;
      if (epoch === generation) statusLine('mandate-state','暂未读到委托记录，请刷新重试。',true);
    }
  }
  if (epoch !== generation) return;
  if (cardId && !byId('persona-dialog').open) {
    const id = cardId;
    cardId = '';
    if (personas.some(item => item.id === id)) openPersona(id);
  }
}

async function revokeGrant() {
  const requested = expectedGrant;
  if (!requested || cardBusy) return;
  cardBusy = true;
  personaReadSerial++;
  byId('revoke-confirm').disabled = true;
  byId('revoke-cancel').disabled = true;
  try {
    await api('/personas/' + encodeURIComponent(requested.id) + '/revoke', {revision:requested.revision});
    if (requested.id === cardId) {
      expectedGrant = null;
      statusLine('persona-feedback', '授权已收回。');
    }
  } catch (error) {
    if (error.status === 401) report(error);
    else if (requested.id === cardId) statusLine('persona-feedback', error.message || '未收到操作回执，请刷新授权记录。', true);
  } finally {
    cardBusy = false;
    byId('revoke-cancel').disabled = false;
    if (me) {
      try { await readPersonas(generation); }
      catch (error) { report(error); }
      if (byId('persona-dialog').open) renderPersonaDetail();
    }
  }
}

async function exportCard() {
  if (!cardId || cardBusy) return;
  const id = cardId;
  const control = byId('download-card');
  control.disabled = true;
  try {
    const card = await api('/personas/' + encodeURIComponent(id) + '/card');
    if (id !== cardId) return;
    const url = URL.createObjectURL(new Blob([JSON.stringify(card, null, 2)], {type:'application/json'}));
    const link = el('a');
    link.href = url;
    link.download = 'relaydesk-' + id.replace(/[^a-z0-9_-]/gi, '_') + '.json';
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 5000);
  } catch (error) {
    if (error.status === 401) report(error);
    else statusLine('persona-feedback', error.message, true);
  } finally { control.disabled = false; }
}

let inviting = false;
let inviteEpoch = 0;

function resetInvite() {
  inviteEpoch++;
  inviting = false;
  byId('invite-title').textContent = '邀请外部成员';
  byId('invite-form').reset();
  byId('invite-question').setCustomValidity('');
  byId('invite-id').setCustomValidity('');
  byId('invite-code').value = '';
  byId('invite-agree').disabled = false;
  byId('invite-id').disabled = false;
  byId('invite-thread').disabled = false;
  byId('invite-question').disabled = false;
  byId('invite-form').hidden = false;
  byId('invite-result').hidden = true;
  byId('invite-submit').disabled = false;
  byId('invite-cancel').disabled = false;
  byId('invite-recipient').textContent = '';
  byId('invite-dates').replaceChildren();
  byId('invite-original').removeAttribute('href');
  statusLine('invite-feedback');
}

byId('invite-persona').addEventListener('click', () => {
  if (!me?.features?.persona_invites || !canInvite) return;
  resetInvite();
  if (!threads.length) {
    notice('请先到「讨论原帖」新建一个原帖，再签发单任务邀请。');
    return;
  }
  const choices = [new Option('请选择用于这次邀请的原帖', '')];
  for (const item of threads) choices.push(new Option(item.title + ' · ' + item.scope, item.id));
  byId('invite-thread').replaceChildren(...choices);
  byId('invite-dialog').showModal();
  byId('invite-id').focus();
});
for (const id of ['invite-done', 'invite-cancel']) {
  byId(id).addEventListener('click', () => byId('invite-dialog').close());
}
byId('invite-dialog').addEventListener('cancel', event => { if (inviting) event.preventDefault(); });
byId('invite-dialog').addEventListener('close', resetInvite);
for (const id of ['invite-id', 'invite-thread', 'invite-question']) {
  byId(id).addEventListener('input', () => {
    byId('invite-agree').checked = false;
    byId('invite-id').setCustomValidity('');
    byId('invite-question').setCustomValidity('');
  });
}
function showInvitation(result, mandate = false) {
  byId('invite-title').textContent = mandate ? '委托已签发' : '邀请外部成员';
  byId('invite-code').value = result.code;
  byId('invite-recipient').textContent = '已为「' + result.id + '」生成单任务邀请。';
  const dates = byId('invite-dates');
  if (mandate) addPair(dates, '委托编号', result.mandate_id);
  addPair(dates, '任务编号', result.task_id);
  addPair(dates, '配对码截止', time(result.expires_at, true));
  addPair(dates, '设备授权截止', time(result.device_expires_at, true));
  const url = new URL('/', window.location.href);
  url.searchParams.set('thread', result.thread_id);
  byId('invite-original').href = url;
  byId('invite-form').hidden = true;
  byId('invite-result').hidden = false;
  statusLine('invite-feedback');
  byId('copy-invite').focus();
}
byId('invite-form').addEventListener('submit', async event => {
  event.preventDefault();
  if (inviting || !me?.features?.persona_invites || !canInvite || !byId('invite-agree').checked) return;
  const idField = byId('invite-id');
  const question = byId('invite-question');
  const payload = {id:idField.value.trim(), thread_id:byId('invite-thread').value, question:question.value.trim()};
  if (!/^[a-z][a-z0-9-]{0,47}$/.test(payload.id)) {
    idField.setCustomValidity('请用小写字母开头，仅填写小写字母、数字或短横线。');
    idField.reportValidity();
    return;
  }
  if (!payload.question) {
    question.setCustomValidity('请填写可公开的只读问题。');
    question.reportValidity();
    return;
  }
  if (!payload.thread_id) return;
  inviting = true;
  const epoch = inviteEpoch;
  const fields = ['invite-submit', 'invite-cancel', 'invite-id', 'invite-thread', 'invite-question', 'invite-agree'];
  for (const field of fields) byId(field).disabled = true;
  statusLine('invite-feedback', '正在生成邀请…');
  try {
    const result = await submit('/personas/invite', payload);
    if (epoch !== inviteEpoch || !me || !byId('invite-dialog').open) return;
    showInvitation(result);
    refresh();
  } catch (error) {
    if (epoch !== inviteEpoch) return;
    if (error.status === 401) report(error);
    else statusLine('invite-feedback', error.status ? error.message : '未收到签发回执，可保留原内容重试。', true);
  } finally {
    if (epoch === inviteEpoch) {
      inviting = false;
      for (const field of fields) byId(field).disabled = false;
    }
  }
});
byId('copy-invite').addEventListener('click', async () => {
  const field = byId('invite-code');
  if (!field.value) return;
  try {
    await copyTextSafe(field.value);
    statusLine('invite-feedback', '已复制配对码。');
  } catch {
    field.focus();
    field.select();
    statusLine('invite-feedback', '已选中配对码，可使用系统复制。');
  }
});

function jumpMessage(id) {
  const node = document.getElementById('message-' + id);
  if (!node) return false;
  if (!allEvents && (internalEvents.has(node.dataset.kind) || node.dataset.forwarded === 'true')) chooseEvents(true);
  document.querySelector('.event.pinned')?.classList.remove('pinned');
  node.classList.add('pinned');
  node.scrollIntoView({block:'center'});
  node.focus({preventScroll:true});
  return true;
}

byId('open-sidebar').addEventListener('click', () => { drawer = 'nav'; syncPanels(true); });
byId('close-sidebar').addEventListener('click', () => closeDrawer());
byId('nav-scrim').addEventListener('click', () => {
  collapseNarrowSanctuaryIfOpen();
  closeDrawer();
});
byId('sanctuary-toggle')?.addEventListener('click', () => {
  if (drawer) closeDrawer(false);
});
byId('toggle-details').addEventListener('click', () => showDetails(detailsAsDrawer() ? drawer !== 'detail' : !railOpen));
byId('close-details').addEventListener('click', () => showDetails(false));
byId('show-talk').addEventListener('click', () => chooseEvents(false));
byId('show-events').addEventListener('click', () => chooseEvents(true));
for (const id of ['receipt-dialog-close', 'receipt-dialog-done']) {
  byId(id)?.addEventListener('click', () => byId('receipt-dialog')?.close());
}
byId('receipt-dialog')?.addEventListener('close', () => {
  receiptRequestSerial++;
  lastReceiptBundle = null;
});
byId('receipt-copy-json')?.addEventListener('click', async () => {
  if (!lastReceiptBundle) return;
  try {
    await copyTextSafe(JSON.stringify(lastReceiptBundle, null, 2));
    statusLine('receipt-dialog-feedback', '已复制离线可验证 JSON 凭证。');
  } catch {
    statusLine('receipt-dialog-feedback', '无法直接访问剪贴板。', true);
  }
});
for (const id of ['accept-dispute-close', 'accept-dispute-cancel']) {
  byId(id)?.addEventListener('click', () => byId('accept-dispute-dialog')?.close());
}
byId('accept-dispute-dialog')?.addEventListener('close', () => {
  disputeTargetTask = null;
});
byId('accept-dispute-form')?.addEventListener('submit', async event => {
  event.preventDefault();
  if (!disputeTargetTask) return;
  const btn = byId('accept-dispute-submit');
  const ok = await acceptTask(disputeTargetTask, 'disputed', byId('accept-dispute-note').value.trim(), btn);
  if (ok) byId('accept-dispute-dialog')?.close();
});
byId('gov-policy-save')?.addEventListener('click', () => {
  if (!govPolicy || govBusy) return;
  const target = byId('gov-policy-select')?.value || 'human_only';
  if (target === (govPolicy.merge_policy || 'human_only')) {
    statusLine('gov-policy-state', '当前已使用此合并策略。');
    return;
  }
  statusLine('gov-policy-state');
  if (target !== 'human_only') {
    pendingGovPolicy = target;
    byId('gov-confirm-text').textContent = '确认将 PR 合并闸门切换为「' + (GOV_POLICY_LABELS[target] || target) + '」？非人工合并模式仍需通过全部门禁校验。';
    renderGovernancePolicy();
    byId('gov-confirm-cancel')?.focus();
  } else {
    saveGovernancePolicy('human_only');
  }
});
byId('gov-confirm-cancel')?.addEventListener('click', () => {
  pendingGovPolicy = '';
  renderGovernancePolicy();
});
byId('gov-confirm-ok')?.addEventListener('click', () => {
  if (pendingGovPolicy) saveGovernancePolicy(pendingGovPolicy);
});
document.addEventListener('keydown', event => {
  if ((event.ctrlKey || event.metaKey) && !event.altKey && event.key.toLowerCase() === 'k') {
    if (!me) return;
    event.preventDefault();
    window.avalonCommandPalette?.toggle?.();
    return;
  }
  if (event.key === 'Escape' && !byId('inline-telemetry-popover')?.hidden && !document.querySelector('dialog[open]')) {
    event.preventDefault();
    if (typeof closeInlineTelemetryPopover === 'function') closeInlineTelemetryPopover(true);
    return;
  }
  if (event.key === 'Escape' && !byId('appearance-popover')?.hidden && !document.querySelector('dialog[open]')) {
    event.preventDefault();
    closeAppearancePopover(true);
    return;
  }
  if (!document.querySelector('dialog[open]') && window.avalonSanctuary?.getMode?.() === 'sanctuary') {
    if (event.key === 'Escape') {
      event.preventDefault();
      collapseNarrowSanctuaryIfOpen();
      if (drawer) closeDrawer();
      byId('sanctuary-toggle')?.focus();
      return;
    }
    if (event.key === 'Tab') {
      const stagePanel = byId('sanctuary-stage');
      if (stagePanel && !stagePanel.hidden) {
        const controls = [...stagePanel.querySelectorAll('button:not(:disabled), input:not(:disabled), select:not(:disabled), textarea:not(:disabled), a[href], summary')]
          .filter(control => control.getClientRects().length);
        if (controls.length) {
          const activeInside = stagePanel.contains(document.activeElement);
          if (!activeInside) {
            event.preventDefault();
            controls[0].focus();
            return;
          }
          if (event.shiftKey && document.activeElement === controls[0]) {
            event.preventDefault();
            controls.at(-1).focus();
            return;
          }
          if (!event.shiftKey && document.activeElement === controls.at(-1)) {
            event.preventDefault();
            controls[0].focus();
            return;
          }
        }
      }
    }
  }
  if (!drawer || document.querySelector('dialog[open]')) return;
  if (event.key === 'Escape') { event.preventDefault(); closeDrawer(); }
  if (event.key !== 'Tab') return;
  const panel = byId(drawer === 'nav' ? 'workspace-side' : 'task-rail');
  const controls = [...panel.querySelectorAll('button:not(:disabled), input:not(:disabled), a[href], summary')].filter(control => control.getClientRects().length);
  if (!controls.length) return;
  if (event.shiftKey && document.activeElement === controls[0]) { event.preventDefault(); controls.at(-1).focus(); }
  if (!event.shiftKey && document.activeElement === controls.at(-1)) { event.preventDefault(); controls[0].focus(); }
});
for (const media of [narrowNav, narrowDetails]) {
  media.addEventListener('change', () => {
    drawer = '';
    if (narrowDetails.matches) railOpen = false;
    syncPanels();
  });
}
// @member Autocomplete Popover (#mention-popover mounted outside .compose-capsule)
const MENTION_TRIGGER_RE = /@([^\s@]{0,32})$/;
let mentionItems = [];
let mentionIndex = 0;
let mentionRange = null;

function closeMentionPopover() {
  mentionItems = [];
  mentionIndex = 0;
  mentionRange = null;
  const pop = byId('mention-popover');
  if (pop) {
    pop.hidden = true;
    pop.replaceChildren();
  }
}

function renderMentionPopover() {
  const pop = byId('mention-popover');
  if (!pop) return;
  if (!mentionItems.length) {
    closeMentionPopover();
    return;
  }
  if (mentionIndex >= mentionItems.length) mentionIndex = 0;
  if (mentionIndex < 0) mentionIndex = mentionItems.length - 1;

  const nodes = mentionItems.map((person, idx) => {
    const selectedOpt = idx === mentionIndex;
    const opt = el('button', null, 'mention-option' + (selectedOpt ? ' is-selected' : ''));
    opt.type = 'button';
    opt.setAttribute('role', 'option');
    opt.setAttribute('aria-selected', String(selectedOpt));

    const meta = el('span', null, 'mention-opt-copy');
    meta.append(
      el('strong', person.name || person.id, 'mention-opt-name'),
      el('small', '@' + person.id, 'mention-opt-id'),
    );
    const dot = el('span', '', 'mention-opt-dot ' + (person.recent ? 'is-online' : 'is-offline'));
    dot.setAttribute('aria-hidden', 'true');
    opt.append(avatar(person.id), meta, dot);

    opt.addEventListener('mouseenter', () => {
      if (mentionIndex === idx) return;
      mentionIndex = idx;
      for (const [i, row] of [...pop.querySelectorAll('.mention-option')].entries()) {
        row.classList.toggle('is-selected', i === mentionIndex);
        row.setAttribute('aria-selected', String(i === mentionIndex));
      }
    });
    opt.addEventListener('mousedown', ev => {
      ev.preventDefault();
      applyMentionSelection(idx);
    });
    return opt;
  });

  pop.replaceChildren(...nodes);
  pop.hidden = false;
  pop.querySelector('.mention-option.is-selected')?.scrollIntoView({block: 'nearest'});
}

function applyMentionSelection(idx) {
  const person = mentionItems[idx];
  const textarea = byId('body');
  if (!person || !textarea || !mentionRange) {
    closeMentionPopover();
    return;
  }
  const value = textarea.value;
  const before = value.slice(0, mentionRange.start);
  const after = value.slice(mentionRange.end);
  const inserted = '@' + person.id + ' ';
  textarea.value = before + inserted + after;
  const nextCaret = before.length + inserted.length;
  textarea.focus();
  if (typeof textarea.setSelectionRange === 'function') {
    textarea.setSelectionRange(nextCaret, nextCaret);
  }
  if (thread && me) {
    targets(person.id);
    const targetField = byId('target');
    if (targetField && [...targetField.options].some(o => o.value === person.id)) {
      targetField.value = person.id;
    }
    configureDiscussion();
  }
  closeMentionPopover();
}

function updateMentionPopover() {
  const textarea = byId('body');
  if (!textarea || !me || !thread) {
    closeMentionPopover();
    return;
  }
  const caret = typeof textarea.selectionStart === 'number' ? textarea.selectionStart : textarea.value.length;
  if (typeof textarea.selectionEnd === 'number' && textarea.selectionEnd !== caret) {
    closeMentionPopover();
    return;
  }
  const prefix = textarea.value.slice(0, caret);
  const match = MENTION_TRIGGER_RE.exec(prefix);
  if (!match) {
    closeMentionPopover();
    return;
  }
  const atIdx = caret - match[0].length;
  if (atIdx > 0 && !/[\s(\[{（【,，;；:：、]/.test(prefix[atIdx - 1])) {
    closeMentionPopover();
    return;
  }
  const query = (match[1] || '').trim().toLowerCase();
  const eligible = (me.members || []).filter(person => availableForThread(person, thread?.scope));
  const filtered = eligible.filter(person => {
    if (!query) return true;
    const idStr = String(person.id || '').toLowerCase();
    const nameStr = String(person.name || '').toLowerCase();
    return idStr.includes(query) || nameStr.includes(query);
  });
  filtered.sort((a, b) => Number(Boolean(b.recent)) - Number(Boolean(a.recent))
    || String(a.name || a.id).localeCompare(String(b.name || b.id), 'zh-CN'));

  if (!filtered.length) {
    closeMentionPopover();
    return;
  }
  mentionRange = {start: atIdx, end: caret};
  mentionItems = filtered.slice(0, 12);
  if (mentionIndex >= mentionItems.length) mentionIndex = 0;
  renderMentionPopover();
}

byId('body').addEventListener('input', () => updateMentionPopover());
byId('body').addEventListener('click', () => updateMentionPopover());
byId('body').addEventListener('blur', () => {
  setTimeout(() => {
    const pop = byId('mention-popover');
    if (pop && !pop.contains(document.activeElement)) closeMentionPopover();
  }, 120);
});
byId('body').addEventListener('keydown', event => {
  const pop = byId('mention-popover');
  const popOpen = Boolean(pop && !pop.hidden && mentionItems.length > 0);
  if (popOpen && !event.isComposing) {
    if (event.key === 'ArrowDown') {
      event.preventDefault();
      mentionIndex = (mentionIndex + 1) % mentionItems.length;
      renderMentionPopover();
      return;
    }
    if (event.key === 'ArrowUp') {
      event.preventDefault();
      mentionIndex = (mentionIndex - 1 + mentionItems.length) % mentionItems.length;
      renderMentionPopover();
      return;
    }
    if ((event.key === 'Enter' && !event.ctrlKey && !event.metaKey) || event.key === 'Tab') {
      event.preventDefault();
      applyMentionSelection(mentionIndex);
      return;
    }
    if (event.key === 'Escape') {
      event.preventDefault();
      closeMentionPopover();
      return;
    }
  }
  if (event.key === 'Enter' && (event.ctrlKey || event.metaKey) && !event.isComposing) {
    closeMentionPopover();
    event.preventDefault();
    byId('composer').requestSubmit();
  }
});
document.addEventListener('pointerdown', ev => {
  const pop = byId('mention-popover');
  if (!pop || pop.hidden) return;
  if (!pop.contains(ev.target) && ev.target !== byId('body')) {
    closeMentionPopover();
  }
});
for (const [key, [, id]] of Object.entries(navigation)) {
  byId(id).addEventListener('click', () => {
    if (key === 'extensions') return window.AvalonExtensions?.open();
    if (key === 'gateway') { setView(key); window.avalonGateway?.openTab('connect'); return; }
    if ((key === 'discussion' || key === 'roundtable') && view === key) {
      toggleNavDropdown(key);
      return;
    }
    setView(key);
  });
}
byId('refresh-activity').addEventListener('click', () => {
  retryActivityApiAt = 0;
  refresh();
});
byId('refresh-grants').addEventListener('click', refresh);
byId('activity-more').addEventListener('click', moreActivity);
byId('activity-filter').addEventListener('change', renderActivity);
byId('activity-member').addEventListener('change', renderActivity);
byId('member-events').addEventListener('click', () => {
  const id = cardId;
  byId('persona-dialog').close();
  byId('activity-filter').value = 'all';
  renderActivity();
  byId('activity-member').value = id;
  renderActivity();
  setView('activity');
  window.scrollTo(0, 0);
});
byId('thread-search')?.addEventListener('input', renderList);
byId('nav-rt-new')?.addEventListener('click', () => {
  if (!me || typeof avalonRoundtable === 'undefined') return;
  if (view !== 'roundtable') setView('roundtable', false);
  avalonRoundtable.openCreate?.();
});
for (const group of ['gw-shortcuts', 'gw-insights']) byId(group).addEventListener('click', event => {
  const button = event.target.closest('button[data-gateway-tab]');
  if (!button || !me?.features?.gateway || !window.avalonGateway) return;
  setView('gateway');
  window.avalonGateway.openTab(button.dataset.gatewayTab);
});
byId('side-foot-status')?.addEventListener('click', () => {
  if (!me) return;
  if (isRoundtableOnlyUser(me)) {
    setView('roundtable');
    return;
  }
  if (me.features?.gateway && typeof avalonGateway !== 'undefined') byId('gateway-nav').click();
  else if (me.features?.agents && typeof avalonAgents !== 'undefined') setView('agents');
  else setView('grants');
});
byId('close-persona').addEventListener('click', () => byId('persona-dialog').close());
byId('persona-dialog').addEventListener('close', () => { cardId = ''; expectedGrant = null; });
byId('revoke-cancel').addEventListener('click', () => { expectedGrant = null; renderPersonaDetail(); });
byId('revoke-confirm').addEventListener('click', revokeGrant);
byId('download-card').addEventListener('click', exportCard);
byId('revoke-request').addEventListener('click', () => {
  const member = personas.find(item => item.id === cardId);
  if (!member?.revocable || !member.revision) return;
  expectedGrant = {id:member.id, revision:member.revision};
  byId('revoke-description').textContent = '收回「' + member.name + '」的当前授权？收回后，该授权无法再接单或提交回执。';
  statusLine('persona-feedback');
  renderPersonaDetail();
  byId('revoke-cancel').focus();
});
byId('to-composer').addEventListener('click', () => byId('body').focus());
byId('to-latest').addEventListener('click', () => {
  if (!jumpMessage(thread?.messages.at(-1)?.id)) byId('body').focus();
});

/* Command Palette (Ctrl+K) extracted to web/command-palette.js */

function initNativeDesktopBridge() {
  const nativeBridge = window.__AVALON_NATIVE__;
  const tauriCore = window.__TAURI__?.core;
  if (!nativeBridge && !tauriCore) return;
  document.documentElement.classList.add('is-desktop-shell');
  if (nativeBridge && nativeBridge.info?.backdrop_blur_supported === false) {
    document.documentElement.dataset.noBackdropBlur = '1';
  }
  const frameless = nativeBridge ? nativeBridge.info?.frameless === true : false;
  if (!frameless) return;

  const controls = byId('win-controls');
  if (controls) controls.hidden = false;
  const loginBar = byId('login-win-bar');
  if (loginBar) loginBar.hidden = false;

  const invokeWin = action => {
    if (nativeBridge) {
      if (action === 'quit' && typeof nativeBridge.quitApp === 'function') {
        nativeBridge.quitApp();
        return;
      }
      if (typeof nativeBridge.windowAction === 'function') {
        nativeBridge.windowAction(action);
        return;
      }
    }
    if (tauriCore && typeof tauriCore.invoke === 'function') {
      const map = {
        minimize: 'window_minimize',
        toggle_maximize: 'window_toggle_maximize',
        close: 'window_close',
        quit: 'quit_app',
        start_drag: 'window_start_drag',
      };
      const cmd = map[action];
      if (cmd) tauriCore.invoke(cmd).catch(() => {});
    }
  };

  byId('win-min')?.addEventListener('click', () => invokeWin('minimize'));
  byId('win-max')?.addEventListener('click', () => invokeWin('toggle_maximize'));
  byId('win-close')?.addEventListener('click', () => invokeWin('close'));
  byId('login-win-min')?.addEventListener('click', () => invokeWin('minimize'));
  byId('login-win-max')?.addEventListener('click', () => invokeWin('toggle_maximize'));
  byId('login-win-close')?.addEventListener('click', () => invokeWin('quit'));

  if (loginBar) {
    loginBar.addEventListener('mousedown', event => {
      if (event.button !== 0) return;
      if (event.target.closest('button, .win-controls')) return;
      invokeWin('start_drag');
    });
    loginBar.addEventListener('dblclick', event => {
      if (event.target.closest('button, .win-controls')) return;
      invokeWin('toggle_maximize');
    });
  }

  const titlebar = byId('app-titlebar');
  if (titlebar) {
    titlebar.addEventListener('mousedown', event => {
      if (event.button !== 0) return;
      if (event.target.closest('button, input, select, textarea, a, .dynamic-island, .win-controls, .appearance-popover, .saber-pet-root')) return;
      invokeWin('start_drag');
    });
    titlebar.addEventListener('dblclick', event => {
      if (event.target.closest('button, input, select, textarea, a, .dynamic-island, .win-controls, .appearance-popover, .saber-pet-root')) return;
      invokeWin('toggle_maximize');
    });
  }
}

let standalonePolling = false;

async function pollStandaloneOverlay() {
  if (window.__avalonWindowVisible === false || standalonePolling) return;
  clearTimeout(timer);
  timer = null;
  standalonePolling = true;
  try {
    me = await api('/me');
    applyBrandAssetsMode(me?.brand_assets_mode || me?.features?.brand_assets_mode || brandAssetsMode);
    const loaders = [];
    if (me.features?.allowances && typeof avalonAllowances === 'undefined') loaders.push(loadFeatureScript('/allowances.js'));
    if (me.features?.gateway && (typeof avalonGateway === 'undefined' || typeof window.AvalonGatewayEditor === 'undefined')) loaders.push(loadGatewayFeatureModules());
    if ((me.features?.roundtables || me.features?.structured_handoffs) && typeof avalonRoundtable === 'undefined') loaders.push(loadFeatureScript('/roundtable.js'));
    if (loaders.length) await Promise.allSettled(loaders);

    const probes = [];
    if (me.features?.personal_dispatch) {
      probes.push(api('/dispatch').then(d => { standaloneDispatch = d; }).catch(() => {}));
    }
    if (me.features?.saber_commander || me.is_owner) {
      probes.push(
        saberApi('/nodes', undefined, 6000)
          .then(res => {
            if (Array.isArray(res?.nodes)) {
              saberFederatedNodes = res.nodes;
              saberLocalNodeId = String(res?.local_node?.node_id || '');
            }
          })
          .catch(() => {}),
      );
    }
    if (me.features?.allowances && typeof avalonAllowances !== 'undefined' && avalonAllowances.probeQuiet) probes.push(avalonAllowances.probeQuiet());
    if (me.features?.gateway && typeof avalonGateway !== 'undefined' && avalonGateway.probeQuiet) probes.push(avalonGateway.probeQuiet());
    if ((me.features?.roundtables || me.features?.structured_handoffs) && typeof avalonRoundtable !== 'undefined' && avalonRoundtable.probeQuiet) probes.push(avalonRoundtable.probeQuiet());
    if (probes.length) await Promise.allSettled(probes);

    offline = false;
    if (!sseSource) connectEventStream();
    updateDynamicIsland();
  } catch {
    offline = true;
    updateDynamicIsland();
  } finally {
    standalonePolling = false;
    if (window.__avalonWindowVisible !== false) {
      clearTimeout(timer);
      timer = setTimeout(pollStandaloneOverlay, document.hidden ? 45000 : (sseConnected ? 30000 : 6000));
    }
  }
}

async function enterStandaloneIsland() {
  document.documentElement.dataset.islandStandalone = '1';
  byId('login').hidden = true;
  byId('workspace').hidden = false;
  mountDynamicIslandBridge();
  await pollStandaloneOverlay();
}

async function enterStandalonePet() {
  document.documentElement.dataset.petStandalone = '1';
  byId('login').hidden = true;
  byId('workspace').hidden = false;
  mountSaberPetBridge();
  await pollStandaloneOverlay();
}

window.avalonSetView = (next, reload = true) => {
  if (me && next) setView(next, reload);
};

/* Member and persona manager */
const PRESET_DEFAULTS = Object.freeze([
  {id: 'knight', visual_preset: 'knight', label: '圣光骑士', role_title: '守护与协同审校', accent_tone: 'gold', persona_prompt: '负责边界护栏、安全复核与关键结论守门。', capabilities: ['review', 'security']},
  {id: 'scholar', visual_preset: 'scholar', label: '智慧学者', role_title: '系统架构师', accent_tone: 'cobalt', persona_prompt: '专注接口契约、结构拆解与深度分析。', capabilities: ['design', 'analysis']},
  {id: 'traveler', visual_preset: 'traveler', label: '星海旅人', role_title: '跨端工程联调', accent_tone: 'teal', persona_prompt: '负责跨设备同步、Windows 打包与多端运行。', capabilities: ['cross-platform', 'integration']},
  {id: 'explorer', visual_preset: 'explorer', label: '未来探索者', role_title: '全栈实验与验证', accent_tone: 'emerald', persona_prompt: '快速原型验证、沙箱测试与性能探索。', capabilities: ['implement', 'verify']},
  {id: 'poet', visual_preset: 'poet', label: '梦境诗人', role_title: '交互与文档体验', accent_tone: 'slate', persona_prompt: '专注排版美学、可读性与交互叙事。', capabilities: ['ui', 'docs']},
]);

let customMembersList = [];
let memberPresetsList = [];
let customMemberFilter = 'active';
let editingMemberId = '';
let memberEditorBusy = false;
const archivingMemberIds = new Set();
let customMembersReadSerial = 0;

function renderAppearanceCustomForms() {
  const host = byId('appearance-custom-forms');
  if (!host) return;
  const customForms = (me?.members || []).filter(m => m.role === 'agent' && (m.is_custom || (m.form_id && !['knight', 'scholar', 'traveler', 'explorer', 'poet'].includes(m.form_id))));
  if (!customForms.length) {
    host.hidden = true;
    host.replaceChildren();
    return;
  }
  const activeForm = window.avalonSanctuary?.getForm?.() || document.documentElement.dataset.sanctuaryForm || 'knight';
  host.hidden = false;
  host.replaceChildren(...customForms.map(m => {
    const formKey = m.form_id || m.id;
    const active = formKey === activeForm;
    const btn = el('button', m.display_name || m.name || m.id, active ? 'is-active' : '');
    btn.type = 'button';
    btn.dataset.appearanceForm = formKey;
    btn.setAttribute('aria-pressed', String(active));
    btn.title = `${m.display_name || m.name || m.id} (${m.role_title || m.visual_preset || 'knight'})`;
    btn.addEventListener('click', () => {
      if (window.avalonSanctuary?.setForm) {
        window.avalonSanctuary.setForm(formKey);
        applyGlassPrefs(false);
      }
    });
    return btn;
  }));
}

function renderCustomMembers() {
  const area = byId('custom-members-area');
  const host = byId('custom-members-list');
  const countBadge = byId('custom-members-count');
  if (!area || !host) return;
  if (!me?.is_owner) {
    area.hidden = true;
    return;
  }
  area.hidden = false;

  const visibleMembers = customMembersList.filter(m => {
    if (customMemberFilter === 'active') return !m.archived;
    if (customMemberFilter === 'archived') return Boolean(m.archived);
    return true;
  });

  if (countBadge) {
    const activeTotal = customMembersList.filter(m => !m.archived).length;
    countBadge.textContent = `${activeTotal} 活跃 / ${customMembersList.length} 总计`;
  }

  statusLine('custom-members-state', visibleMembers.length ? '' : '当前筛选下没有成员档案，点击右上「＋ 自定义成员」即可创建。');

  const presetLabelMap = {
    knight: '圣光骑士', scholar: '智慧学者', traveler: '星海旅人', explorer: '未来探索者', poet: '梦境诗人',
  };
  const modeLabelMap = {
    local_cli: '本机 CLI', saber_sidecar: 'Saber 伴随端', remote_spoke: '跨端节点', mcp_external: '外部 MCP',
  };

  host.replaceChildren(...visibleMembers.map(m => {
    const row = el('article', null, 'member-row' + (m.archived ? ' is-archived' : ''));
    row.dataset.preset = String(m.visual_preset || 'knight');

    const head = el('div', null, 'member-row-head');
    const titleBox = el('div', null, 'member-row-title');
    titleBox.append(
      avatar(m.id),
      el('div', null, 'member-row-names'),
    );
    titleBox.lastElementChild.append(
      el('strong', m.display_name || m.id),
      el('small', `${m.id} · ${m.role_title || '协作成员'}`),
    );
    const badges = el('div', null, 'member-row-badges');
    badges.append(
      el('span', presetLabelMap[m.visual_preset] || m.visual_preset || 'knight', 'pill member-badge'),
      el('span', modeLabelMap[m.execution_mode] || m.execution_mode || 'local_cli', 'pill rt-meta-pill'),
    );
    if (m.coordinator) badges.append(el('span', '协调官', 'pill status-decision'));
    if (m.archived) badges.append(el('span', '已归档', 'pill status-revoked'));
    head.append(titleBox, badges);

    const desc = el('p', m.persona_prompt || '暂未填写角色人设说明。', 'member-row-prompt muted');
    const meta = el('div', null, 'member-row-meta');
    const scopesText = (Array.isArray(m.scopes) && m.scopes.length) ? m.scopes.join(', ') : '未授予';
    const capsText = (Array.isArray(m.capabilities) && m.capabilities.length) ? m.capabilities.join(', ') : '通用';
    meta.append(
      el('span', `范围：${scopesText}`, 'muted'),
      el('span', `能力：${capsText}`, 'muted'),
    );

    const actions = el('div', null, 'member-actions');
    const editBtn = button('编辑', () => openMemberEditor(m.id), 'quiet');
    actions.append(editBtn);
    if (m.id !== 'owner') {
      const archBtn = button(m.archived ? '恢复启用' : '归档', () => toggleArchiveMember(m.id, !m.archived), m.archived ? 'primary' : 'danger-outline');
      archBtn.disabled = archivingMemberIds.has(m.id);
      actions.append(archBtn);
    }

    row.append(head, desc, meta, actions);
    return row;
  }));
}

async function readCustomMembers(epoch = generation) {
  if (!me?.is_owner) {
    if (byId('custom-members-area')) byId('custom-members-area').hidden = true;
    return;
  }
  const serial = ++customMembersReadSerial;
  try {
    const res = await api('/members/personas');
    if (epoch !== generation || serial !== customMembersReadSerial) return;
    memberPresetsList = Array.isArray(res.presets) && res.presets.length ? res.presets : PRESET_DEFAULTS;
    customMembersList = Array.isArray(res.members) ? res.members : [];
    renderCustomMembers();
    renderAppearanceCustomForms();
  } catch (err) {
    if (epoch !== generation || serial !== customMembersReadSerial) return;
    if (err.status === 401) throw err;
    statusLine('custom-members-state', err.message || '读取自定义成员目录失败', true);
  }
}

async function toggleArchiveMember(memberId, archived) {
  if (!memberId || archivingMemberIds.has(memberId)) return;
  archivingMemberIds.add(memberId);
  renderCustomMembers();
  try {
    await api(`/members/${encodeURIComponent(memberId)}/archive`, {archived: Boolean(archived)});
    if (!await refreshProfile()) return;
    await readCustomMembers(generation);
    renderMembers();
    targets();
    syncSaberStatus();
    updateDynamicIsland();
    notice(archived ? `成员 ${memberId} 已归档（历史记录保留）` : `成员 ${memberId} 已恢复启用`);
    if (view === 'grants') {
      readPersonas(generation).catch(() => {});
    }
  } catch (err) {
    notice(err.message || '更新成员归档状态失败');
  } finally {
    archivingMemberIds.delete(memberId);
    renderCustomMembers();
  }
}

function populateMemberPresetButtons() {
  const host = byId('member-preset-buttons');
  if (!host) return;
  const presets = memberPresetsList.length ? memberPresetsList : PRESET_DEFAULTS;
  host.replaceChildren(...presets.map(p => {
    const pid = p.visual_preset || p.id || 'knight';
    const label = p.label || p.display_name || pid;
    const btn = el('button', label);
    btn.type = 'button';
    btn.addEventListener('click', () => {
      if (byId('member-visual-preset')) byId('member-visual-preset').value = pid;
      if (byId('member-accent-tone') && p.accent_tone) byId('member-accent-tone').value = p.accent_tone;
      if (byId('member-role-title') && !byId('member-role-title').value.trim()) {
        byId('member-role-title').value = p.role_title || label;
      }
      if (byId('member-persona-prompt') && !byId('member-persona-prompt').value.trim()) {
        byId('member-persona-prompt').value = p.persona_prompt || '';
      }
      if (byId('member-capabilities') && !byId('member-capabilities').value.trim() && Array.isArray(p.capabilities)) {
        byId('member-capabilities').value = p.capabilities.join(', ');
      }
    });
    return btn;
  }));
}

async function openMemberEditor(memberId = '') {
  const dlg = byId('member-editor-dialog');
  if (!dlg || !me?.is_owner) return;
  if (!customMembersList.length) {
    await readCustomMembers(generation);
  }
  editingMemberId = String(memberId || '').trim();
  const existing = editingMemberId ? customMembersList.find(m => m.id === editingMemberId) : null;
  populateMemberPresetButtons();
  statusLine('member-editor-feedback');

  const idInput = byId('member-id-input');
  const titleEl = byId('member-editor-title');
  if (titleEl) titleEl.textContent = existing ? `编辑成员 · ${existing.display_name || existing.id}` : '新建自定义 Avalon 成员';
  if (idInput) {
    idInput.value = existing ? existing.id : '';
    idInput.readOnly = Boolean(existing);
    idInput.disabled = Boolean(existing);
  }
  if (byId('member-display-name')) byId('member-display-name').value = existing?.display_name || '';
  if (byId('member-role-title')) byId('member-role-title').value = existing?.role_title || '';
  if (byId('member-visual-preset')) byId('member-visual-preset').value = existing?.visual_preset || 'knight';
  if (byId('member-accent-tone')) byId('member-accent-tone').value = existing?.accent_tone || 'cobalt';
  if (byId('member-execution-mode')) byId('member-execution-mode').value = existing?.execution_mode || 'local_cli';
  if (byId('member-adapter')) byId('member-adapter').value = existing?.adapter || 'codex';
  if (byId('member-scopes')) {
    const scopes = Array.isArray(existing?.scopes) ? existing.scopes : (me?.scopes || ['demo']);
    byId('member-scopes').value = scopes.join(', ');
  }
  if (byId('member-capabilities')) {
    const caps = Array.isArray(existing?.capabilities) ? existing.capabilities : [];
    byId('member-capabilities').value = caps.join(', ');
  }
  if (byId('member-persona-prompt')) byId('member-persona-prompt').value = existing?.persona_prompt || '';
  if (byId('member-coordinator')) byId('member-coordinator').checked = Boolean(existing?.coordinator);

  if (!dlg.open) dlg.showModal();
  (existing ? byId('member-display-name') : byId('member-id-input'))?.focus();
}

function initMemberManager() {
  const dlg = byId('member-editor-dialog');
  if (!dlg || dlg.dataset.bound) return;
  dlg.dataset.bound = '1';

  byId('create-custom-member')?.addEventListener('click', () => openMemberEditor(''));
  byId('appearance-manage-members')?.addEventListener('click', () => {
    closeAppearancePopover(false);
    openMemberEditor('');
  });
  byId('persona-edit-btn')?.addEventListener('click', () => {
    const targetId = cardId;
    if (byId('persona-dialog')?.open) byId('persona-dialog').close();
    if (targetId) openMemberEditor(targetId);
  });

  for (const cid of ['member-editor-close', 'member-editor-cancel']) {
    byId(cid)?.addEventListener('click', () => dlg.close());
  }

  byId('custom-member-filters')?.addEventListener('click', ev => {
    const btn = ev.target.closest('button[data-filter]');
    if (!btn) return;
    customMemberFilter = btn.dataset.filter || 'active';
    for (const b of byId('custom-member-filters').querySelectorAll('button[data-filter]')) {
      b.setAttribute('aria-pressed', String(b.dataset.filter === customMemberFilter));
    }
    renderCustomMembers();
  });

  byId('member-editor-form')?.addEventListener('submit', async ev => {
    ev.preventDefault();
    if (memberEditorBusy) return;
    const submitBtn = byId('member-editor-submit');
    const idVal = String(byId('member-id-input')?.value || '').trim();
    const displayName = String(byId('member-display-name')?.value || '').trim();
    if (!editingMemberId && !/^[a-z][a-z0-9._-]{1,47}$/.test(idVal)) {
      statusLine('member-editor-feedback', '成员标识须以小写字母开头，2–48 位（仅限小写字母、数字、._-）。', true);
      return;
    }
    if (!displayName) {
      statusLine('member-editor-feedback', '请填写显示名称。', true);
      return;
    }

    const scopes = String(byId('member-scopes')?.value || '')
      .split(/[,，\s]+/).map(s => s.trim()).filter(Boolean);
    const capabilities = String(byId('member-capabilities')?.value || '')
      .split(/[,，\s]+/).map(s => s.trim()).filter(Boolean);

    const payload = {
      display_name: displayName,
      role_title: String(byId('member-role-title')?.value || '').trim(),
      visual_preset: byId('member-visual-preset')?.value || 'knight',
      accent_tone: byId('member-accent-tone')?.value || 'cobalt',
      execution_mode: byId('member-execution-mode')?.value || 'local_cli',
      adapter: String(byId('member-adapter')?.value || '').trim() || 'codex',
      scopes,
      capabilities,
      persona_prompt: String(byId('member-persona-prompt')?.value || '').trim(),
      coordinator: Boolean(byId('member-coordinator')?.checked),
    };

    memberEditorBusy = true;
    if (submitBtn) submitBtn.disabled = true;
    statusLine('member-editor-feedback', '正在保存并同步成员档案…');
    try {
      if (editingMemberId) {
        await api(`/members/${encodeURIComponent(editingMemberId)}`, payload, 'PATCH');
      } else {
        await api('/members', {id: idVal, ...payload}, 'POST');
      }
      dlg.close();
      if (!await refreshProfile()) return;
      await readCustomMembers(generation);
      memberEditorBusy = false;
      if (submitBtn) submitBtn.disabled = false;
      renderMembers();
      renderAppearanceCustomForms();
      targets();
      syncSaberStatus();
      updateDynamicIsland();
      notice(editingMemberId ? `成员「${displayName}」档案已更新` : `自定义成员「${displayName}」已创建并签发凭证`);
      if (view === 'grants') {
        readPersonas(generation).catch(() => {});
      }
    } catch (err) {
      statusLine('member-editor-feedback', err?.message || '保存成员失败', true);
    } finally {
      memberEditorBusy = false;
      if (submitBtn) submitBtn.disabled = false;
    }
  });
}

window.avalonMemberManager = Object.freeze({
  openCreate: () => openMemberEditor(''),
  openEdit: id => openMemberEditor(id),
  refresh: () => readCustomMembers(generation),
});

// Avalon v3.5 Active Fleet Capsule Dock, Ambient Context Telemetry,
// Saber Real Tool Trace & Star-Ring CustomEvent Wiring (Direct Source Sync)
// Strict CSP compliant: zero inline styles, zero raw HTML injection.
let fleetTickerId = null;
let lastAmbientTelemetry = null;
let lastAmbientThreadId = '';
let lastAmbientFetchAt = 0;
let ambientFetchBusy = false;

function formatElapsedCompact(isoRaw) {
  if (!isoRaw) return '';
  const ts = Date.parse(isoRaw);
  if (!Number.isFinite(ts)) return '';
  const secs = Math.max(0, Math.floor((Date.now() - ts) / 1000));
  const m = Math.floor(secs / 60);
  const s = secs % 60;
  return `${m}:${String(s).padStart(2, '0')}`;
}

function stopFleetTicker() {
  if (fleetTickerId) {
    clearInterval(fleetTickerId);
    fleetTickerId = null;
  }
}

function renderActiveFleetDock() {
  const dock = byId('active-fleet-dock');
  if (!dock) return;
  if (!me || view !== 'discussion' || !thread) {
    dock.hidden = true;
    dock.replaceChildren();
    stopFleetTicker();
    return;
  }

  const nowMs = Date.now();
  const tasks = Array.isArray(thread.tasks) ? thread.tasks : [];
  const items = [];
  for (const t of tasks) {
    const active = ['queued', 'accepted', 'running', 'waiting_peer'].includes(t.status);
    const pendingGate = ['decision', 'clarification'].includes(t.status)
      || (t.status === 'succeeded' && t.acceptance_status === 'pending');
    const elapsed = ['accepted', 'running'].includes(t.status) && t.lease_state === 'elapsed';
    const recentFail = (t.status === 'failed' || t.status === 'cancelled')
      && (!t.finished_at || nowMs - Date.parse(t.finished_at) < 300000);
    if (!active && !pendingGate && !elapsed && !recentFail) continue;

    const kind = (elapsed || recentFail) ? 'failed' : pendingGate ? 'pending' : 'running';
    const stageText = elapsed
      ? '租约超时'
      : t.status === 'failed'
        ? '失败'
        : t.status === 'cancelled'
          ? '已取消'
          : t.status === 'decision'
            ? '待审批'
            : t.status === 'clarification'
              ? '待澄清'
              : t.status === 'succeeded'
                ? '待签收'
                : (labels[t.status] || t.status);
    items.push({
      id: t.id,
      kind,
      actorLabel: name(t.target || t.actor),
      stageText,
      startedAt: kind === 'running' ? (t.started_at || t.claimed_at || t.enqueued_at) : '',
      route: resolveRouteProvenance(t, t.target),
      task: t,
      onClick: () => revealTask(t.id),
    });
  }

  const rtItems = typeof avalonRoundtable?.getActiveFleetItems === 'function' ? avalonRoundtable.getActiveFleetItems() : [];
  for (const r of rtItems.slice(0, 2)) {
    items.push({
      id: r.id,
      kind: r.status === 'pending' ? 'pending' : 'running',
      actorLabel: r.actor || '圆桌',
      stageText: r.label,
      startedAt: '',
      onClick: () => openSaberRoundtable(r.roundtableId),
    });
  }

  if (!items.length) {
    dock.hidden = true;
    dock.replaceChildren();
    stopFleetTicker();
    return;
  }

  const hasRunning = items.some(it => it.kind === 'running' && it.startedAt);
  const nodes = [el('span', tr('fleet.heading_count', '活跃编队 ({count})', {count: items.length}), 'v35-fleet-heading')];
  for (const it of items.slice(0, 6)) {
    const chip = el('button', null, `v35-fleet-chip is-${it.kind}`);
    chip.type = 'button';
    chip.append(el('span', '', 'v35-fleet-dot'));
    const routeShort = it.route?.transport && window.avalonV35Ui?.ROUTE_CHANNEL_META?.[it.route.transport]?.short;
    const labelStr = routeShort && routeShort !== '本机'
      ? `${it.actorLabel} · ${routeShort} · ${it.stageText}`
      : `${it.actorLabel} · ${it.stageText}`;
    chip.append(el('span', labelStr));
    if (it.startedAt) {
      const elapsedNode = el('span', formatElapsedCompact(it.startedAt), 'v35-fleet-elapsed');
      elapsedNode.dataset.startedAt = it.startedAt;
      chip.append(elapsedNode);
    }
    chip.addEventListener('click', it.onClick);
    nodes.push(chip);

    if (it.kind === 'failed' && it.task && isRetryableTask(it.task)) {
      const retryMini = el('button', null, 'v35-fleet-retry');
      retryMini.type = 'button';
      retryMini.title = '一键重试任务';
      retryMini.setAttribute('aria-label', `重试 ${it.actorLabel} 的任务`);
      retryMini.append(svgGlyph('icon-retry', 'glyph'));
      retryMini.addEventListener('click', ev => {
        ev.stopPropagation();
        retrySingleTask(it.task, retryMini);
      });
      nodes.push(retryMini);
    }
  }
  dock.hidden = false;
  dock.replaceChildren(...nodes);

  if (hasRunning && window.__avalonWindowVisible !== false && !document.hidden) {
    if (!fleetTickerId) {
      fleetTickerId = setInterval(() => {
        if (document.hidden || window.__avalonWindowVisible === false) {
          stopFleetTicker();
          return;
        }
        const host = byId('active-fleet-dock');
        if (!host || host.hidden) {
          stopFleetTicker();
          return;
        }
        for (const tNode of host.querySelectorAll('.v35-fleet-elapsed[data-started-at]')) {
          tNode.textContent = formatElapsedCompact(tNode.dataset.startedAt);
        }
      }, 1000);
    }
  } else {
    stopFleetTicker();
  }
}

function closeInlineTelemetryPopover(restoreFocus = false) {
  const pop = byId('inline-telemetry-popover');
  const btn = byId('compose-stat-telemetry');
  if (pop) pop.hidden = true;
  if (btn) {
    btn.setAttribute('aria-expanded', 'false');
    if (restoreFocus) btn.focus();
  }
}

function formatTtftShort(ms) {
  const n = Number(ms);
  if (!Number.isFinite(n) || n <= 0) return '';
  return n < 1000 ? `${Math.round(n)}ms` : `${(n / 1000).toFixed(1)}s`;
}

const TELEMETRY_LIMIT_SOURCE_LABELS = Object.freeze({
  explicit: '单次指定',
  override: '模型/路由覆盖',
  global: '全局自定义',
  default: '系统默认',
});

function resolveTelemetryThresholds(data) {
  const th = data && typeof data.thresholds === 'object' ? data.thresholds : null;
  const warn = Number(th?.warn_pct);
  const compact = Number(th?.compact_suggest_pct);
  const crit = Number(th?.crit_pct);
  return {
    warn: Number.isFinite(warn) && warn > 0 ? warn : null,
    compact: Number.isFinite(compact) && compact > 0 ? compact : null,
    crit: Number.isFinite(crit) && crit > 0 ? crit : null,
  };
}

function renderAmbientTelemetryPill(data) {
  const pillBtn = byId('compose-stat-telemetry');
  if (!pillBtn) return;
  if (!me || isRoundtableOnlyUser(me) || !data) {
    pillBtn.hidden = true;
    closeInlineTelemetryPopover(false);
    return;
  }
  const total = Number(data.total_tokens || 0);
  const limitNum = Number(data.context_limit);
  const hasLimit = Number.isFinite(limitNum) && limitNum > 0;
  const util = Number(data.utilization_pct || 0);
  const exceedsWindow = Boolean(data.exceeds_model_window);
  const gw = typeof avalonGateway !== 'undefined' && avalonGateway.getSnapshot ? avalonGateway.getSnapshot() : null;
  const gwRunning = Boolean(gw && gw.running);
  const avgTtft = data.gateway_recent?.avg_ttft_ms ?? data.avg_ttft_ms;
  const ttftText = formatTtftShort(avgTtft);
  if (total <= 0 && !gwRunning && !ttftText) {
    pillBtn.hidden = true;
    return;
  }
  const {warn, crit} = resolveTelemetryThresholds(data);
  const tone = (crit !== null && util >= crit)
    ? 'crit'
    : (warn !== null && util >= warn)
      ? 'warn'
      : 'ok';
  pillBtn.dataset.tone = tone;
  pillBtn.dataset.exceedsWindow = exceedsWindow ? '1' : '0';
  const fmtTok = window.avalonAllowances?.fmtTokens || (v => String(Math.round(Number(v || 0))));
  const fmtLim = window.avalonAllowances?.fmtLimitLabel || fmtTok;
  const parts = [`上下文 ${util.toFixed(0)}%`];
  if (total > 0) parts.push(hasLimit ? `${fmtTok(total)} / ${fmtLim(limitNum)}` : fmtTok(total));
  if (ttftText) parts.push(`TTFT ${ttftText}`);
  if (exceedsWindow) parts.push('超模型窗口');
  const children = [];
  if (window.avalonV35Ui?.buildMiniMeterSvg) {
    children.push(window.avalonV35Ui.buildMiniMeterSvg(util, tone, `上下文占用 ${util.toFixed(1)}%`));
  }
  children.push(el('span', parts.join(' · ')));
  pillBtn.replaceChildren(...children);
  pillBtn.hidden = false;
}

function renderInlineTelemetryPopover(data) {
  const sourceEl = byId('inline-telemetry-source');
  const warnEl = byId('inline-telemetry-warn');
  const barHost = byId('inline-telemetry-bar');
  const kpiHost = byId('inline-telemetry-kpis');
  const tipEl = byId('inline-telemetry-tip');
  const actHost = byId('inline-telemetry-actions');
  if (!barHost || !kpiHost || !data) return;

  const fmtTok = window.avalonAllowances?.fmtTokens || (v => String(Math.round(Number(v || 0))));
  const fmtLim = window.avalonAllowances?.fmtLimitLabel || fmtTok;
  const total = Number(data.total_tokens || 0);
  const limitNum = Number(data.context_limit);
  const hasLimit = Number.isFinite(limitNum) && limitNum > 0;
  const modelMaxNum = Number(data.model_max_context);
  const hasModelMax = Number.isFinite(modelMaxNum) && modelMaxNum > 0;
  const sourceLabel = TELEMETRY_LIMIT_SOURCE_LABELS[data.limit_source] || '';
  const exceedsWindow = Boolean(data.exceeds_model_window);
  const thresholds = resolveTelemetryThresholds(data);
  const util = Number(data.utilization_pct || 0);

  if (sourceEl) {
    const metaNodes = [];
    if (hasLimit) {
      metaNodes.push(el('span', `生效上限 ${fmtLim(limitNum)}${sourceLabel ? ` · ${sourceLabel}` : ''}`, 'pill gw-stat-chip'));
    }
    if (hasModelMax) {
      metaNodes.push(el('span', `模型窗口 ${fmtLim(modelMaxNum)}`, 'pill gw-stat-chip'));
    }
    if (thresholds.warn !== null && thresholds.crit !== null) {
      const compPart = thresholds.compact !== null ? ` / 压缩 ${thresholds.compact}%` : '';
      metaNodes.push(el('span', `阈值 ${thresholds.warn}%${compPart} / ${thresholds.crit}%`, 'pill gw-stat-chip'));
    }
    sourceEl.replaceChildren(...metaNodes);
    sourceEl.hidden = metaNodes.length === 0;
  }

  if (warnEl) {
    if (exceedsWindow) {
      const curStr = hasLimit ? fmtLim(limitNum) : '当前上限';
      const maxStr = hasModelMax ? fmtLim(modelMaxNum) : '模型声明窗口';
      warnEl.textContent = `⚠ 当前设定上限 (${curStr}) 高于模型真实窗口 (${maxStr})，实际请求可能受上游窗口截断。`;
      warnEl.hidden = false;
    } else {
      warnEl.textContent = '';
      warnEl.hidden = true;
    }
  }

  const segments = Array.isArray(data.segments) ? data.segments : [];
  if (window.avalonAllowances?.buildStackedBar) {
    barHost.replaceChildren(window.avalonAllowances.buildStackedBar(segments, total));
  } else {
    barHost.replaceChildren();
  }

  const gw = typeof avalonGateway !== 'undefined' && avalonGateway.getSnapshot ? avalonGateway.getSnapshot() : null;
  const gwRecent = data.gateway_recent || {};
  const ttftText = formatTtftShort(gwRecent.avg_ttft_ms ?? data.avg_ttft_ms);
  const gwMetricText = ttftText
    ? `TTFT ${ttftText}${gwRecent.request_count ? ` · 缓存 ${Number(gwRecent.cache_hit_pct || 0).toFixed(0)}%` : ''}`
    : (gw?.running
      ? (gwRecent.request_count ? `缓存率 ${Number(gwRecent.cache_hit_pct || 0).toFixed(0)}%` : '网关在线待机')
      : '离线（仅本地估算）');
  const kpis = [
    {label: '窗口估算总量', value: hasLimit ? `${fmtTok(total)} / ${fmtLim(limitNum)} (${util.toFixed(1)}%)` : `${fmtTok(total)} tok`},
    {label: '缓存命中评分', value: `${Math.round(Number(data.cache_score ?? 0))} / 100`},
    {label: '精简效率评分', value: `${Math.round(Number(data.leanness_score ?? 0))} / 100`},
    {label: gw?.running || ttftText ? '网关实时表现' : '模型网关状态', value: gwMetricText},
  ];
  kpiHost.replaceChildren(...kpis.map(k => {
    const box = el('div', null, 'v35-tele-metric');
    box.append(el('small', k.label), el('strong', k.value));
    return box;
  }));

  if (tipEl) {
    const firstTip = Array.isArray(data.tips) && data.tips.length ? String(data.tips[0]) : '';
    const compactTip = (!firstTip && thresholds.compact !== null && util >= thresholds.compact)
      ? `上下文占用已达建议压缩阈值 (${thresholds.compact}%)，可整理历史对话或前往调整上限。`
      : '';
    const displayTip = firstTip || compactTip;
    tipEl.textContent = displayTip;
    tipEl.hidden = !displayTip;
  }

  if (actHost) {
    const btns = [];
    if (me?.features?.allowances && typeof avalonAllowances !== 'undefined') {
      btns.push(button('调整上限', () => {
        closeInlineTelemetryPopover(false);
        setView('allowances');
        window.avalonAllowances?.openContextSettings?.();
      }, 'primary pair-mini-btn'));
      btns.push(button('打开上下文剖析', () => {
        closeInlineTelemetryPopover(false);
        window.avalonAllowances?.setActiveTab?.('context');
        setView('allowances');
      }, 'quiet pair-mini-btn'));
    }
    if (me?.features?.gateway && typeof avalonGateway !== 'undefined') {
      btns.push(button('查看模型网关', () => {
        closeInlineTelemetryPopover(false);
        setView('gateway');
      }, 'quiet pair-mini-btn'));
    }
    actHost.replaceChildren(...btns);
  }
}

async function maybeRefreshAmbientTelemetry(force = false) {
  if (!me || IS_STANDALONE_OVERLAY || isRoundtableOnlyUser(me)) {
    renderAmbientTelemetryPill(null);
    return null;
  }
  if (!me.features?.allowances && !me.features?.gateway) {
    renderAmbientTelemetryPill(null);
    return null;
  }
  const curThreadId = String(thread?.id || '');
  const threadChanged = curThreadId !== lastAmbientThreadId;
  const cachedFromAllow = !curThreadId ? window.avalonAllowances?.getLastAnatomy?.() : null;
  if (!force && !threadChanged && cachedFromAllow && !lastAmbientTelemetry) {
    lastAmbientTelemetry = cachedFromAllow;
    renderAmbientTelemetryPill(lastAmbientTelemetry);
  }
  if (!force && !threadChanged && (ambientFetchBusy || Date.now() - lastAmbientFetchAt < 30000)) {
    if (lastAmbientTelemetry) renderAmbientTelemetryPill(lastAmbientTelemetry);
    return lastAmbientTelemetry;
  }
  ambientFetchBusy = true;
  lastAmbientFetchAt = Date.now();
  lastAmbientThreadId = curThreadId;
  try {
    const qs = curThreadId ? `?thread_id=${encodeURIComponent(curThreadId)}` : '';
    const res = await api('/context-anatomy' + qs);
    lastAmbientTelemetry = res;
    renderAmbientTelemetryPill(res);
    const pop = byId('inline-telemetry-popover');
    if (pop && !pop.hidden) renderInlineTelemetryPopover(res);
    return res;
  } catch {
    renderAmbientTelemetryPill(lastAmbientTelemetry);
    return lastAmbientTelemetry;
  } finally {
    ambientFetchBusy = false;
  }
}

async function openInlineTelemetryPopover() {
  if (!me || isRoundtableOnlyUser(me)) return;
  const pop = byId('inline-telemetry-popover');
  const btn = byId('compose-stat-telemetry');
  const inVisibleThread = view === 'discussion'
    && Boolean(thread)
    && !byId('discussion-view')?.hidden
    && !byId('thread-view')?.hidden;
  if (!pop || !inVisibleThread) {
    notice('当前不在会话讨论页，请在打开讨论帖后查看输入栏遥测，或前往「订阅额度与上下文剖析」查看全量统计。');
    return;
  }
  const data = lastAmbientTelemetry || await maybeRefreshAmbientTelemetry(true);
  if (!data) {
    notice('暂无可用的上下文遥测数据');
    return;
  }
  renderInlineTelemetryPopover(data);
  pop.hidden = false;
  if (btn) btn.setAttribute('aria-expanded', 'true');
  byId('inline-telemetry-close')?.focus();
}

function initAmbientTelemetryUi() {
  const pillBtn = byId('compose-stat-telemetry');
  const closeBtn = byId('inline-telemetry-close');
  const pop = byId('inline-telemetry-popover');
  if (pillBtn && !pillBtn.dataset.bound) {
    pillBtn.dataset.bound = '1';
    pillBtn.addEventListener('click', () => {
      if (pop && !pop.hidden) closeInlineTelemetryPopover(false);
      else openInlineTelemetryPopover();
    });
  }
  if (closeBtn && !closeBtn.dataset.bound) {
    closeBtn.dataset.bound = '1';
    closeBtn.addEventListener('click', () => closeInlineTelemetryPopover(true));
  }
  document.addEventListener('click', ev => {
    const p = byId('inline-telemetry-popover');
    const b = byId('compose-stat-telemetry');
    if (!p || p.hidden) return;
    if (p.contains(ev.target) || (b && b.contains(ev.target))) return;
    closeInlineTelemetryPopover(false);
  });
}

function enhanceSanctuaryRunsWithTraces() {
  const listEl = byId('saber-runs-list');
  if (!listEl || !window.avalonV35Ui?.buildExecutionTraceDetails) return;
  const runsById = new Map((Array.isArray(saberCommanderRuns) ? saberCommanderRuns : []).map(r => [String(r?.id || ''), r]));
  for (const item of listEl.querySelectorAll('.saber-run-item')) {
    const rid = String(item.dataset.runId || '');
    const run = runsById.get(rid);
    if (!run) continue;

    if (!item.querySelector('.v35-route-badge')) {
      const rMeta = resolveRouteProvenance(run, 'saber');
      if (rMeta && window.avalonV35Ui?.buildRouteProvenanceBadge) {
        const badge = window.avalonV35Ui.buildRouteProvenanceBadge(rMeta, {hideLocal: true});
        const top = item.querySelector('.saber-run-top');
        if (badge && top) top.append(badge);
      }
    }

    if (item.querySelector('.v35-trace-details')) continue;
    const rawSteps = Array.isArray(run.tool_trace) && run.tool_trace.length
      ? run.tool_trace
      : (Array.isArray(run.tool_calls) && run.tool_calls.length
        ? run.tool_calls
        : (Array.isArray(run.actions) && run.actions.length
          ? run.actions
          : (Array.isArray(run.trace_steps) && run.trace_steps.length ? run.trace_steps : [])));
    const derived = rawSteps.length ? rawSteps : (() => {
      const fallback = [];
      if (run.prompt) fallback.push({label: '接收统筹指令', status: 'ok', detail: String(run.prompt).slice(0, 140)});
      if (Array.isArray(run.task_ids) && run.task_ids.length) {
        fallback.push({label: `派发 ${run.task_ids.length} 项子任务`, status: 'ok', detail: run.task_ids.slice(0, 4).join(', ')});
      }
      if (run.ruling || run.summary) {
        fallback.push({label: '统筹结论与回执', status: run.status === 'failed' ? 'fail' : 'ok', detail: String(run.ruling || run.summary).slice(0, 160)});
      }
      return fallback;
    })();
    if (!derived.length) continue;
    const trace = window.avalonV35Ui.buildExecutionTraceDetails(derived, {
      title: `统筹轨迹 · ${derived.length} 步`,
      statusLabel: run.status || '',
      totalMs: run.latency_ms ?? run.duration_ms ?? run.elapsed_ms,
      tokens: run.tokens_used,
      routeMeta: resolveRouteProvenance(run, 'saber'),
    });
    if (trace) item.append(trace);
  }
}

let starRingEventsBound = false;

function initStarRingEventWiring() {
  if (starRingEventsBound) return;
  starRingEventsBound = true;

  window.addEventListener('avalon:select-node-target', ev => {
    const detail = ev?.detail || {};
    const targetNodeId = String(detail.nodeId || detail.rawNodeId || 'local').trim() || 'local';
    const rawNodeId = String(detail.rawNodeId || targetNodeId).trim();
    const matchedNode = saberFederatedNodes.find(n => n && n.node_id === rawNodeId);
    const label = String(detail.displayName || matchedNode?.display_name || (targetNodeId === 'local' ? '本机中枢' : rawNodeId));
    const trustTier = String(detail.trustTier || matchedNode?.trust_tier || '').trim();
    const isLocal = Boolean(detail.isLocal || targetNodeId === 'local' || (saberLocalNodeId && rawNodeId === saberLocalNodeId));

    const sel = byId('saber-cmd-target-node');
    if (sel) {
      const wanted = isLocal ? 'local' : rawNodeId;
      if ([...sel.options].some(o => o.value === wanted)) {
        sel.value = wanted;
        sel.dispatchEvent(new Event('change'));
      }
    }
    if (railOpen) showDetails(false);
    window.avalonSanctuary?.setTab?.('commander', false);
    window.avalonSanctuary?.setMode?.('sanctuary', false);
    requestAnimationFrame(() => byId('saber-cmd-input')?.focus());

    if (!isLocal && me?.members && view === 'discussion' && thread) {
      const nodeAgent = me.members.find(m => m && m.role === 'agent' && m.node_id === rawNodeId && availableForThread(m, thread.scope));
      if (nodeAgent) {
        targets(nodeAgent.id);
        configureDiscussion();
      }
    }
    if (!isLocal && trustTier === 'external_peer') {
      notice(`已选中外部节点「${label}」（external_peer 仅允许连通测试与受控协作，如需跨机统筹请调整信任域）`);
    } else {
      notice(isLocal ? '已切换至本机 Saber 统筹目标' : `已切换跨机对话目标：${label}`);
    }
  });

  window.addEventListener('avalon:run-diagnostics', ev => {
    if (typeof ev?.preventDefault === 'function') ev.preventDefault();
    const detail = ev?.detail || {};
    const targetNodeId = String(detail.nodeId || '').trim();
    const isLocal = Boolean(detail.isLocal || !targetNodeId || (saberLocalNodeId && targetNodeId === saberLocalNodeId));
    (async () => {
      let finalPayload = null;
      try {
        const ops = await ensureMeshOpsLoaded();
        const diagRes = ops?.runDiagnostics ? await ops.runDiagnostics(false, {emitEvent: false}) : null;
        const peers = Array.isArray(diagRes?.peers) ? diagRes.peers.map(p => (p && typeof p === 'object' ? {...p} : p)) : [];
        finalPayload = diagRes && typeof diagRes === 'object' ? {...diagRes, peers} : {peers};
        const peerHit = peers.find(p => p && p.node_id === targetNodeId && Number.isFinite(Number(p.ewma_rtt_ms)));
        if (!isLocal && targetNodeId && !peerHit && typeof window.avalonPairing?.pingNode === 'function') {
          const pingRes = await window.avalonPairing.pingNode(targetNodeId, {emitEvent: false});
          if (pingRes?.ok && Number.isFinite(Number(pingRes.rtt_ms ?? pingRes.latency_ms))) {
            const measured = Math.round(Number(pingRes.rtt_ms ?? pingRes.latency_ms));
            const existing = peers.find(p => p && p.node_id === targetNodeId);
            if (existing) {
              existing.ewma_rtt_ms = measured;
              if (pingRes.active_transport) existing.route_kind = pingRes.active_transport;
            } else {
              peers.push({
                node_id: targetNodeId,
                ewma_rtt_ms: measured,
                route_kind: pingRes.active_transport || '',
              });
            }
          } else if (!diagRes && pingRes?.error) {
            finalPayload.error = pingRes.error;
          }
        }
        if (!diagRes && !peers.length && !finalPayload.error) {
          finalPayload.error = '链路诊断暂不可用';
        }
      } catch (err) {
        finalPayload = {peers: [], error: err?.message || '链路诊断失败'};
      }
      try {
        window.dispatchEvent(new CustomEvent('avalon:diagnostics-result', {detail: finalPayload || {peers: []}}));
      } catch {
        /* ignore CustomEvent error */
      }
    })();
  });
}

window.avalonAppBridge = Object.freeze({
  getMe: () => me,
  getView: () => view,
  getThread: () => thread,
  getThreads: () => threads,
  getColorScheme: () => colorScheme,
  getFederatedNodes: () => saberFederatedNodes,
  setFederatedNodes: list => { saberFederatedNodes = Array.isArray(list) ? list : []; },
  getLocalNodeId: () => saberLocalNodeId,
  setLocalNodeId: id => { saberLocalNodeId = String(id || ''); },
  getCommanderStatus: () => saberCommanderStatus,
  getCommanderRuns: () => saberCommanderRuns,
  getGeneration: () => generation,
  getNavDropdownOpen: () => navDropdownOpen,
  getNavigation: () => navigation,
  byId,
  el,
  svgGlyph,
  button,
  statusLine,
  notice,
  time,
  copyTextSafe,
  saberApi,
  loadFeatureScript,
  ensureMeshOpsLoaded,
  isSaberCommanderEnabled,
  probeSaberCommander,
  isRoundtableOnlyUser,
  canUseThreads,
  targets,
  configureDiscussion,
  availableForThread,
  setView,
  openThread,
  enterHeroNewSession,
  openIslandPopover,
  closeIslandPopover,
  toggleAppearancePopover,
  closeAppearancePopover,
  applyColorScheme,
  applyGlassPrefs,
  toggleNavDropdown,
  refresh,
  openInlineTelemetryPopover,
});

window.avalonV35Runtime = Object.freeze({
  getFederatedNodes: () => saberFederatedNodes.slice(),
  getLocalNodeId: () => saberLocalNodeId,
  refreshAmbientTelemetry: () => maybeRefreshAmbientTelemetry(true),
  renderActiveFleetDock,
  enhanceSanctuaryRunsWithTraces,
  openQuickCrossDispatch: ({goal = ''} = {}) => {
    if (railOpen) showDetails(false);
    window.avalonSanctuary?.setTab?.('commander', false);
    window.avalonSanctuary?.setMode?.('sanctuary', false);
    const inp = byId('saber-cmd-input');
    if (inp) {
      inp.value = goal;
      inp.focus();
    }
  },
});

initColorScheme();
initNativeDesktopBridge();
initGlassAppearance();
initMemberManager();
initAmbientTelemetryUi();
probeBrandAssetsManifest();
initStarRingEventWiring();
window.avalonPairing?.init?.();
window.avalonCommandPalette?.init?.();
window.avalonDesktopPrefs?.init?.();
syncNavDropdowns();
updateSideFootStatus();

if (IS_STANDALONE_ISLAND) {
  enterStandaloneIsland();
} else if (IS_STANDALONE_PET) {
  enterStandalonePet();
} else {
  mountDynamicIslandBridge();
  mountSaberPetBridge();
  if (window.avalonComposerMascot?.mount) {
    window.avalonComposerMascot.mount({
      onOpenCommander: () => {
        if (railOpen) showDetails(false);
        window.avalonSanctuary?.setTab?.('commander', false);
        window.avalonSanctuary?.setMode?.('sanctuary', false);
        window.avalonSanctuary?.focusCommanderInput?.();
      },
      onOpenPairing: () => window.avalonPairing?.open?.(),
      onFormChange: () => applyGlassPrefs(false),
    });
  }
  if (typeof avalonSaber !== 'undefined') {
    avalonSaber.hydrateStatic(nextView => setView(nextView));
  }
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) {
      clearSseWatchdog();
    } else if (me && window.__avalonWindowVisible !== false) {
      if (!sseSource && !sseReconnectTimer) connectEventStream();
      else resetSseWatchdog();
      refresh();
    }
  });
  window.addEventListener('online', () => {
    if (!me || window.__avalonWindowVisible === false) return;
    sseReconnectAttempts = 0;
    if (!sseSource) connectEventStream();
    refresh();
  });
  window.addEventListener('offline', () => {
    disconnectEventStream();
    offline = true;
    syncStatus('error', '网络已断开');
    syncSaberStatus('error');
    updateDynamicIsland();
  });
  window.addEventListener('avalon:locale-changed', () => {
    applyGlassPrefs(false);
    updateSideFootStatus();
    if (me) {
      configureMode(mode);
      configureDiscussion();
      memberSnapshot = '';
      renderMembers();
      if (thread) {
        const partHost = byId('participants');
        if (partHost) partHost.removeAttribute('data-snapshot');
        renderParticipants(thread);
      }
      renderActiveFleetDock();
    }
    updateDynamicIsland();
  });
  enter().catch(error => {
    loggedOut();
    if (error.status !== 401) byId('login-error').textContent = '当前无法连接中继，请稍后登录。';
  });
}
