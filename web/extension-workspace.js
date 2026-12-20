// Built-in avalon.workspace page. Keep only counts from the owner's work lists.
(() => {
  'use strict';

  const root = () => document.getElementById('workspace-extension-view');
  let generation = 0;
  let page = null;

  function element(tag, text, className) {
    const node = document.createElement(tag);
    if (text != null) node.textContent = text;
    if (className) node.className = className;
    return node;
  }

  function icon(name) {
    const ns = 'http://www.w3.org/2000/svg';
    const svg = document.createElementNS(ns, 'svg');
    svg.setAttribute('class', 'glyph');
    svg.setAttribute('aria-hidden', 'true');
    const use = document.createElementNS(ns, 'use');
    use.setAttribute('href', '/vendor/tabler-sprite.svg#icon-' + name);
    svg.append(use);
    return svg;
  }

  function reset() {
    generation++;
    page = null;
    root()?.replaceChildren();
  }

  function createPage() {
    const header = element('header', null, 'section-head');
    const actions = element('div', null, 'work-summary-actions');
    const stamp = element('span');
    const reload = element('button');
    reload.type = 'button';
    reload.append(icon('refresh'), '刷新');
    actions.append(stamp, reload);
    header.append(element('h1', '协作速览'), actions);
    const content = element('div', null, 'work-summary');
    content.append(element('p', '正在读取协作概况…', 'muted'));
    root().replaceChildren(header, content);
    return {content, stamp, reload};
  }

  function message(symbol, title, note) {
    const item = element('div', null, 'work-summary-message');
    item.setAttribute('role', 'status');
    const copy = element('div');
    copy.append(element('strong', title), element('p', note));
    item.append(icon(symbol), copy);
    return item;
  }

  function action(view, label) {
    const owner = page;
    const link = element('button', label, 'work-summary-link');
    link.type = 'button';
    link.append(icon('chevron'));
    link.onclick = () => { if (page === owner) owner.navigate(view); };
    return link;
  }

  function metric(symbol, title, value, unit, detail, view, label) {
    const item = element('section');
    const heading = element('h2');
    heading.append(icon(symbol), title);
    const stat = element('p');
    stat.append(element('strong', value ?? '—'), value == null ? '' : unit);
    item.append(heading, stat, element('span', detail), action(view, label));
    return item;
  }

  function membersOf(profile) {
    if (!Array.isArray(profile?.members)) return null;
    const others = profile.members.filter(m => m?.id && m.id !== profile.id);
    return {count: others.length, recent: others.filter(m => m.recent === true).length};
  }

  function workOf(data) {
    if (!Number.isSafeInteger(data?.total) || data.total < 0 || !Array.isArray(data.pending_acceptance)) return null;
    const pending = data.pending_acceptance.length;
    return {total: data.total, pending: pending === 50 ? '至少 50' : pending};
  }

  function meetingsOf(data) {
    const list = data?.roundtables;
    if (!Array.isArray(list)) return null;
    return {
      count: list.length,
      open: list.filter(rt => rt.status === 'open').length,
      paused: list.filter(rt => rt.status === 'paused').length,
      approvals: list.reduce((sum, rt) => sum + (Number.isSafeInteger(rt.pending_approval_count) ? rt.pending_approval_count : 0), 0),
      signoffs: list.filter(rt => rt.pending_my_signoff === true).length,
      turns: list.filter(rt => rt.my_turn === true).length,
    };
  }

  function render({members, work, meetings, desk, rooms}) {
    const metrics = element('div', null, 'work-summary-metrics');
    if (desk) metrics.append(metric('tasks', '正在办理', work?.total, '项',
      !work ? '任务读取失败' : work.pending ? work.pending + ' 项待验收' : '暂无待验收任务', 'desk', '打开调度台'));
    if (rooms) metrics.append(metric('roundtable', '讨论中的圆桌', meetings?.open, '场',
      !meetings ? '圆桌读取失败' : meetings.paused ? meetings.paused + ' 场暂停' : meetings.count ? '没有暂停的圆桌' : '还没有参与圆桌',
      'roundtable', '进入圆桌'));
    metrics.append(metric('users', '协作成员', members?.count, '人',
      !members ? '成员读取失败' : members.count ? members.recent + ' 人近期活跃，不含自己' : '目前只有你',
      'grants', '成员授权'));

    const queue = element('section', null, 'work-summary-queue');
    queue.append(element('h2', '待关注'));
    const rows = element('ul');
    function pending(count, label, unit, target) {
      if (!count) return;
      const row = element('li');
      row.append(element('span', label), element('strong', count + ' ' + unit),
        action(target, target === 'desk' ? '到调度台' : '到圆桌'));
      rows.append(row);
    }
    // Both lists are capped at 50 by the relay. Only dispatch.total is uncapped.
    pending(work?.pending, '任务待验收', '项', 'desk');
    pending(meetings?.approvals, '发言草稿待确认', '条', 'roundtable');
    pending(meetings?.signoffs, '圆桌结论待签收', '场', 'roundtable');
    pending(meetings?.turns, '轮到你发言', '场', 'roundtable');
    if (rows.childElementCount) queue.append(rows);
    const missing = (desk && !work) || (rooms && !meetings);
    if (missing) queue.append(message('alert', '部分待办暂不可见', '请稍后刷新，或前往相应页面查看。'));
    else if (!rows.childElementCount) queue.append(message('check', '暂无待关注事项',
      desk && rooms ? '任务待验收或圆桌需要你参与时，会在这里提醒。' : '当前可见范围内没有待办。'));
    if (meetings?.count === 50) queue.append(element('p', '圆桌统计仅包含你参与且最近更新的 50 场。', 'muted'));
    page.content.replaceChildren(metrics, queue);
  }

  async function refresh({api, me, go, active, privacy}, manual = false) {
    if (!active() || !root()) return;
    if (me?.is_owner !== true || me.features?.roundtable_only) return reset();
    if (privacy) {
      reset();
      const header = element('header', null, 'section-head');
      header.append(element('h1', '协作速览'));
      root().replaceChildren(header, message('shield', '协作数据已隐藏', '关闭隐私模式后可查看协作速览。'));
      return;
    }
    const version = ++generation;
    const current = () => version === generation && active();
    if (!page) page = createPage();
    page.navigate = target => { if (current()) go(target); };
    page.reload.onclick = () => {
      if (current()) refresh({api, me, go, active, privacy}, true);
    };
    page.reload.disabled = manual;
    page.content.setAttribute('aria-busy', 'true');
    const read = async (path, summarize) => {
      try { return summarize(await api(path)); }
      catch { return null; } // The exception can contain raw response text.
    };
    // The parent refresh has already loaded /me. Re-check it on a direct button click.
    if (manual) {
      const profile = await read('/me', value => value);
      if (!current()) return;
      if (!profile) {
        page.content.replaceChildren(message('alert', '暂时无法读取协作数据', '请检查连接后刷新。'));
        page.content.setAttribute('aria-busy', 'false');
        page.stamp.textContent = '';
        page.signature = null;
        page.reload.disabled = false;
        return;
      }
      if (profile.is_owner !== true || profile.features?.roundtable_only || profile.id !== me.id) return reset();
      me = profile;
    }
    const desk = me.features?.personal_dispatch === true;
    const rooms = me.features?.roundtables === true;
    const members = membersOf(me);
    const [work, meetings] = await Promise.all([
      desk ? read('/dispatch', workOf) : null,
      rooms ? read('/roundtables', meetingsOf) : null,
    ]);
    if (!current()) return;
    const summary = {members, work, meetings, desk, rooms};
    const signature = JSON.stringify(summary);
    if (page.signature !== signature) {
      render(summary);
      page.signature = signature;
    }
    page.content.setAttribute('aria-busy', 'false');
    page.reload.disabled = false;
    page.stamp.textContent = !members || (desk && !work) || (rooms && !meetings)
      ? '部分数据不可用'
      : new Date().toLocaleTimeString('zh-CN', {hour: '2-digit', minute: '2-digit', hour12: false}) + ' 更新';
  }

  window.AvalonWorkspacePage = {refresh, reset};
})();
