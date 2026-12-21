'use strict';

let originItems = [], originDialog = null, originKey = '', originRead = 0, originError = '';
let originReady = false, originRequest = 0;

// Keep the owner's private Space handoffs separate from synced threads and their drafts.
function clearOriginInbox() {
  originReady = false;
  originRequest++;
  originRead++;
  originItems = [];
  originError = '';
  originKey = '';
  originDrafts.clear();
  originExchange = null;
  byId('discussion-view')?.classList.remove('origin-active');
  originDialog?.remove();
  originDialog = null;
  byId('origin-entry')?.remove();
}

function originEntry(query) {
  const matches = originItems.filter(i =>
    ('Codex Space 交接 ' + i.key + ' ' + i.contact).toLowerCase().includes(query));
  if (!matches.length && (!originError || query)) return null;
  const latest = matches[0];
  const name = matches.every(i => i.contact === latest.contact) && latest
    ? 'Codex ↔ ' + latest.contact : '本机交接';
  const link = button(null, () => showOriginInbox(latest?.key), 'thread-link');
  link.id = 'origin-entry';
  link.setAttribute('aria-current', String(!!originDialog && view === 'discussion'));
  link.append(el('span', name, 'thread-link-title'),
    el('small', latest ? time(latest.at) + ' · ' + latest.key.split('-').pop() : '查看状态'));
  link.title = latest ? '本机私有交接 · ' + latest.key + ' · ' + matches.length + ' 单' : originError;
  return link;
}

async function refreshOriginInbox(epoch) {
  if (!me?.is_owner || !me.features?.workspace_data || IS_STANDALONE_OVERLAY) {
    clearOriginInbox();
    return;
  }
  const seq = ++originRequest;
  try {
    const data = await api('/origin-inbox');
    if (seq !== originRequest || epoch !== generation || !me) return;
    originItems = data.items;
    originReady = true;
    originError = data.needs_collect ? '请在发单的 Codex 会话主动查收一次，以核验交接记录。' : '';
  } catch (error) {
    if (seq !== originRequest || epoch !== generation) return;
    clearOriginInbox();
    if ([401, 403, 404].includes(error.status)) return;
    originError = '本机交接记录暂时无法核验，请稍后再试。';
  }
  if (originDialog && !originItems.some(i => i.key === originKey)) leaveOriginInbox();
  else if (originDialog && JSON.stringify(originItems) !== originDialog.dataset.index) {
    const tabs = originDialog.querySelector('nav');
    if (originItems.length !== tabs.children.length ||
        originItems.some((item, i) => tabs.children[i]?.textContent !== item.key)) {
      tabs.replaceChildren(...originItems.map(item => {
        const tab = button(item.key, () => showOriginInbox(item.key));
        tab.setAttribute('aria-pressed', String(item.key === originKey));
        return tab;
      }));
    }
    updateOriginActions();
    loadOriginFeed(originKey);
  }
}

const originDrafts = new Map();
let originExchange = null;

function leaveOriginInbox() {
  if (!originDialog) return;
  originRead++;
  originDialog.remove();
  originDialog = null;
  originKey = '';
  byId('discussion-view')?.classList.remove('origin-active');
  threadListSnapshot = undefined;
  if (me) renderList();
}

function updateOriginActions() {
  if (!originDialog) return;
  const input = byId('origin-message');
  const draft = originDrafts.get(originKey);
  const busy = !!originExchange;
  const enabled = originItems.some(i => i.key === originKey && i.bound && i.checked);
  const sending = originExchange?.action === 'post' && originExchange?.key === originKey;
  input.disabled = !enabled || sending;
  byId('origin-send').disabled = busy || !enabled || !draft?.text.trim();
  byId('origin-send').textContent = sending ? '正在发送…' : '发至原帖';
  byId('origin-check').disabled = busy || !enabled;
  byId('origin-check').textContent = busy && originExchange?.action === 'check' ? '查收中…' : '查收原帖';
}

async function exchangeOrigin(action) {
  if (originExchange || !originDialog || !me?.is_owner || !originKey) return;
  const key = originKey;
  const draft = originDrafts.get(key);
  if (action === 'post' && !draft?.text.trim()) return;
  const request = action === 'post' ? {key, action, text: draft.text, ref: draft.ref} : {key, action};
  originExchange = request;
  updateOriginActions();
  const feedback = byId('origin-feedback');
  feedback.textContent = action === 'check' ? '正在核对私有原帖…' : '正在核对原帖和收件人…';
  let message;
  try {
    const result = await api('/origin-inbox/exchange', request, 'POST', AbortSignal.timeout(100000));
    if (originExchange !== request) return;
    if (action === 'post' && ['posted', 'check-first'].includes(result.status)) {
      originDrafts.delete(key);
      if (originKey === key && originDialog) byId('origin-message').value = '';
    }
    message = ({
      checked: '已核对 Space 原帖。',
      posted: '已发至原帖，等待对方确认。',
      'check-first': '发送结果待核实，请查收原帖，勿重复发送。',
      busy: '另一张交接单正在查收，请稍后再试。'
    })[result.status] || '无法完成核验，请查看本机记录并查收原帖。';
  } catch (error) {
    if ([401, 403].includes(error.status)) { clearOriginInbox(); return; }
    message = error.status === 400 ? error.message : '连接未确认。请先查收原帖，勿重复发送。';
  } finally {
    if (originExchange === request) {
      originExchange = null;
      originReady = false;
      await refreshOriginInbox(generation);
      if (me) renderList();
      if (originDialog && originKey === key) {
        byId('origin-feedback').textContent = message;
        await loadOriginFeed(key);
      }
      updateOriginActions();
    }
  }
}

function showOriginInbox(key) {
  const item = originItems.find(i => i.key === key);
  if (!item) { notice(originError || '本机未找到这张交接单。'); return; }
  if (view !== 'discussion') setView('discussion');
  closeDrawer(false);
  closeMentionPopover();
  saveDraft();
  originKey = key;
  if (!originDialog) {
    originDialog = el('section');
    originDialog.id = 'origin-inbox';
    originDialog.setAttribute('aria-labelledby', 'origin-title');
    byId('discussion-view').classList.add('origin-active');
    byId('discussion-view').append(originDialog);
  }
  const heading = el('h2', 'Codex ↔ ' + item.contact);
  heading.id = 'origin-title';
  const header = el('div', null, 'origin-head');
  const check = button('查收原帖', () => exchangeOrigin('check'));
  check.id = 'origin-check';
  header.append(heading, el('span', '私有交接'), check);
  const tabs = el('nav');
  tabs.setAttribute('aria-label', '交接单');
  for (const other of originItems) {
    const tab = button(other.key, () => showOriginInbox(other.key));
    tab.setAttribute('aria-pressed', String(key === other.key));
    tabs.append(tab);
  }
  const status = el('div', '正在核验记录…', 'origin-state');
  status.setAttribute('role', 'status');
  const feed = el('div', null, 'origin-feed');
  feed.tabIndex = 0;
  const composer = el('div', null, 'origin-compose');
  const input = el('textarea');
  input.id = 'origin-message';
  input.setAttribute('aria-label', '以机主身份补充或纠偏');
  input.placeholder = '作为机主参与交接，补充信息或纠正任务方向…';
  input.maxLength = 1600;
  input.rows = 2;
  input.value = originDrafts.get(key)?.text || '';
  input.addEventListener('input', () => {
    originDrafts.set(key, {text: input.value, ref: crypto.randomUUID().replaceAll('-', '')});
    updateOriginActions();
  });
  const bar = el('div', null, 'origin-bar');
  const hint = el('span', '机主 · 发到本单的私有 Space 原帖');
  hint.id = 'origin-feedback';
  hint.setAttribute('role', 'status');
  const send = button('发至原帖', () => exchangeOrigin('post'));
  send.id = 'origin-send';
  bar.append(hint, send);
  composer.append(input, bar);
  originDialog.replaceChildren(header, tabs, status, feed, composer);
  threadListSnapshot = undefined;
  renderList();
  updateOriginActions();
  loadOriginFeed(key);
}

async function loadOriginFeed(key) {
  const dialog = originDialog;
  if (!dialog || key !== originKey) return;
  const id = ++originRead;
  const status = dialog.querySelector('.origin-state');
  const feed = dialog.querySelector('.origin-feed');
  const nearEnd = feed.scrollHeight - feed.clientHeight - feed.scrollTop < 36;
  const prior = feed.scrollTop;
  dialog.dataset.index = JSON.stringify(originItems);
  try {
    const data = await api('/origin-inbox?key=' + encodeURIComponent(key));
    if (originRead !== id || dialog !== originDialog || !me?.is_owner) return;
    const record = data.items.find(i => i.key === key);
    if (!record) throw new Error();
    const summary = !record.bound ? '已登记，待核实发出' : !record.total ? '已发到 Space，尚未收录回信'
      : '本机收到 ' + record.total + ' 条回信　·　原会话已收 ' + record.confirmed + ' / ' + record.total;
    status.textContent = summary + (record.checked ? '　·　上次查收 ' + time(record.checked, true) : '');
    const nodes = [];
    for (const event of record.events) {
      const incoming = event.side === 'in', owner = event.side === 'owner';
      const row = el('article', null, 'origin-' + event.side);
      const meta = el('div', null, 'origin-meta');
      meta.append(el('strong', owner ? '机主' : incoming ? record.contact : '桌面 Codex'), el('time', time(event.at, true)));
      if (!incoming && !owner && !record.checked) meta.append(el('span', '本机登记'));
      row.append(meta, el('div', event.text, 'origin-text'));
      if (incoming) {
        const {local: mailboxAt} = event;
        const proof = event.received ? '原会话已收到正文 ' + time(event.received, true)
          : event.opened ? '原会话已读取，待核验' : '原会话待查收';
        row.append(el('small', '本机收件 ' + time(mailboxAt, true) + '　·　' + proof,
          event.received ? 'origin-ok' : 'origin-wait'));
      }
      if (owner) {
        const receipt = event.confirmed ? record.contact + ' 已确认 ' + time(event.confirmed, true)
          : event.posted ? '已发至原帖，等待对方确认' : event.attempted ? '提交待核实，请查收原帖，勿重复发送' : '仅本机保存，尚未发出';
        row.append(el('small', receipt, event.confirmed ? 'origin-ok' : 'origin-wait'));
      }
      nodes.push(row);
    }
    feed.replaceChildren(...nodes);
    feed.scrollTop = nearEnd ? feed.scrollHeight : prior;
  } catch (error) {
    if (id !== originRead) return;
    if ([401, 403].includes(error.status)) clearOriginInbox();
    else {
      feed.replaceChildren();
      status.textContent = '这份记录暂时无法核验，请先查收原帖。';
    }
  }
}

function bindOriginEvents(src) {
  const localInboxChanged = async ev => {
    if (sseSource !== src || !me?.is_owner || !me.features?.workspace_data) return;
    const arrived = ev.type === 'origin.arrived';
    if (ev.lastEventId) recordSseEventId(ev, {});
    if (IS_STANDALONE_OVERLAY) {
      if (arrived && IS_STANDALONE_ISLAND) {
        window.__AVALON_NATIVE__?.sendNotification?.('Avalon 收到新回信', '打开会话查看本机交接记录。');
      }
      return;
    }
    const current = generation;
    originReady = false;
    await refreshOriginInbox(current);
    if (current !== generation || sseSource !== src || !me?.is_owner) return;
    renderList();
    if (arrived && originItems.some(i => i.total > i.confirmed)) notice('交接回信已到本机，可在会话中查看。');
  };
  src.addEventListener('origin.changed', localInboxChanged);
  src.addEventListener('origin.arrived', localInboxChanged);
  return localInboxChanged;
}
