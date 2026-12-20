'use strict';

// A group stores references. Only the chosen member owns the upstream attempts.
(() => {
  const catalog = window.AvalonCatalogUI;
  const {node, el, group, note, tag, section, field, select, input, symbol} = catalog;
  const ui = catalog.create(feedback);
  const {button, modal} = ui;
  const root = () => node('gw-groups');
  const config = () => window.AvalonGatewayEditor?.getCachedConfig();
  const policies = [['order', '按序'], ['rotate', '轮换']];
  const protocol = '优先选择原生支持当前协议的成员。';
  const access = '独立密钥需同时授权组别名和实际使用的成员路由。未授权或已暂停的成员会跳过。';
  const conflict = '配置已在其他窗口或进程中更改。本次未保存，草稿仍在此处。请记录需要的改动，刷新后重新编辑。';
  let active = false, session = 0, signature = '';

  function feedback(text, warn = false) {
    const target = node('gw-group-feedback');
    if (!target || !active || catalog.isPrivate()) return;
    target.textContent = text;
    target.classList.toggle('gc-warn', warn);
  }

  function leave() {
    session++;
    active = false;
    signature = '';
    ui.close();
    root()?.replaceChildren();
    clearDecisions();
  }

  function blocked(cfg) {
    if (!cfg?.revision) return '暂时无法读取网关配置，请刷新后再试。';
    if (!cfg.initialized) return '请先初始化模型网关，再添加至少两条普通路由。';
    return cfg.route_readonly_reason || '';
  }

  function snapshotError(revision) {
    const latest = config();
    return latest && latest.revision !== revision ? conflict : blocked(latest);
  }

  async function save(revision, change, message, controls) {
    if (!active || catalog.isPrivate()) return;
    const started = session;
    const form = ui.dialog;
    const reason = snapshotError(revision);
    if (reason) throw new Error(reason);
    if (controls) controls.disabled = true;
    let result;
    try {
      result = await window.AvalonGatewayEditor.saveConfig(revision, {change});
    } finally {
      if (controls) controls.disabled = false;
    }
    if (started !== session || !active || catalog.isPrivate()) return;
    // A pause can complete while a newer edit is open. Preserve that draft.
    if (form && form === ui.dialog) ui.close();
    signature = '';
    render({activeTab: 'groups'});
    const warning = result.reload_error || (result.restart_required && '需重启网关后生效') ||
      (result.pending_reload && '等待网关重新加载配置');
    feedback(message + (warning ? '。' + warning : result.reloaded ? '，已热重载。' : '，启动网关后生效。'), !!warning);
    try {
      await window.avalonGateway.refresh(generation, {reloadError: result.reload_error});
    } catch {
      if (started === session) feedback(message + '。状态刷新失败，请手动刷新。', true);
    }
  }

  function choices(cfg) {
    // A legacy ordinary route may itself have a group/ prefix.
    return Object.keys(cfg.routes).filter(alias => !alias.startsWith('auto/') &&
      !cfg.routes[alias].auto_synthesized && !Object.hasOwn(cfg.route_groups || {}, alias));
  }

  function edit(cfg, original = '') {
    if (!active || catalog.isPrivate()) return;
    const {routes, revision, route_groups: groups = {}} = cfg;
    const current = groups[original];
    const members = current ? [...current.members] : ['', ''];
    const available = choices(cfg);
    const alias = input('alias', original, 'text', 'group/daily');
    alias.readOnly = !!current;
    const strategy = select('strategy', policies, current?.strategy || 'order');
    const policyHint = note('');
    const memberList = group('gc-stack rg-members');
    const memberHint = note('');
    memberHint.setAttribute('role', 'status');
    const title = section('成员路由');
    const controls = el('fieldset', '', 'rg-fields');
    controls.append(group('gc-pair', field('组别名', alias, true), field('选路策略', strategy, true)),
      note(current ? '别名固定，编辑成员或策略会保留当前的暂停状态。'
        : '可直接输入 daily，自动加上 group/。名称限 1–64 位，以英文字母或数字开头，可含点、下划线和短横线。'),
      title, policyHint, memberList, memberHint, note(access));

    function strategyError() {
      if (strategy.value !== 'rotate') return '';
      if (members.some(name => routes[name]?.stays === 'strict')) return '固定会话（strict）路由不能参与轮换，请更换成员或改用按序。';
      if (available.filter(name => routes[name].stays !== 'strict').length < 2) return '轮换至少需要两条不固定会话的路由，请改用按序。';
      return '';
    }

    function draw(focusIndex) {
      const rotating = strategy.value === 'rotate';
      policyHint.textContent = protocol + (rotating
        ? '在符合条件的成员中依次轮换。固定会话路由不能参与轮换。'
        : '在符合条件的成员中，按列表顺序选择第一条路由。');
      const warning = strategyError();
      memberHint.textContent = warning || (members.every(name => routes[name]?.paused) ? '所有成员均已暂停，当前无法接收请求。' : '');
      memberHint.classList.toggle('gc-warn', !!warning);
      title.textContent = '成员路由 · ' + members.length + ' / 16';
      memberList.replaceChildren();
      members.forEach((name, index) => {
        const options = [['', '选择路由']];
        for (const key of available) {
          const spec = routes[key];
          options.push([key, key + (spec.paused ? ' · 已暂停' : '') + (spec.stays === 'strict' ? ' · 固定会话' : '')]);
        }
        if (name && !available.includes(name)) options.push([name, name + ' · 已不可用']);
        const picker = select('member', options, name);
        picker.setAttribute('aria-label', '成员路由 ' + (index + 1));
        picker.required = true;
        for (const option of picker.options) {
          const key = option.value;
          option.disabled = !!key && key !== name && (members.includes(key) || (rotating && routes[key]?.stays === 'strict'));
        }
        picker.addEventListener('change', () => {
          members[index] = picker.value;
          draw(index);
        });
        const move = (action, text, to, disabled) => {
          const control = button(text, () => {
            if (action === 'remove') members.splice(index, 1);
            else [members[index], members[to]] = [members[to], members[index]];
            draw(Math.min(to, members.length - 1));
          });
          control.dataset.memberAction = action;
          control.disabled = disabled;
          control.setAttribute('aria-label', text + '第 ' + (index + 1) + ' 个成员');
          return control;
        };
        memberList.append(group('rg-member', el('span', String(index + 1)), picker,
          group('gc-actions', move('up', '上移', index - 1, !index),
            move('down', '下移', index + 1, index === members.length - 1),
            move('remove', '移除', index, members.length <= 2))));
      });
      const add = button('＋ 添加成员', () => {
        members.push('');
        draw(members.length - 1);
      });
      add.id = 'gw-group-add-member';
      const capacity = available.filter(key => !rotating || routes[key].stays !== 'strict').length;
      add.disabled = members.length >= Math.min(capacity, 16);
      memberList.append(add);
      if (focusIndex !== undefined) memberList.querySelectorAll('select')[focusIndex]?.focus();
    }

    strategy.addEventListener('change', () => draw());
    draw();
    const dialog = modal(current ? '编辑路由组' : '新建路由组', [controls], current ? '保存更改' : '创建路由组', async () => {
      const value = alias.value.trim();
      const target = original || (value.startsWith('group/') ? value : 'group/' + value);
      if (!/^group\/[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/.test(target)) throw new Error('组别名格式不正确，请按 group/daily 的格式填写。');
      if (!current && (Object.hasOwn(groups, target) || Object.hasOwn(routes, target))) throw new Error('该别名已被路由或路由组使用，请更换。');
      if (members.length < 2 || members.length > 16 || new Set(members).size !== members.length ||
          members.some(name => !available.includes(name) || name === target)) throw new Error('请选择 2–16 条互不重复的普通路由。');
      const reason = strategyError();
      if (reason) throw new Error(reason);
      await save(revision, {kind: 'group', action: current ? 'update' : 'create', alias: target,
        group: {members: [...members], strategy: strategy.value}}, current ? '已保存路由组' : '已创建路由组', controls);
    });
    dialog.dataset.routeGroup = current ? 'update' : 'create';
    dialog.dataset.revision = revision;
  }

  function card(cfg, alias, spec) {
    const item = el('article', '', 'gc-provider rg-card');
    item.dataset.groupAlias = alias;
    const inactive = spec.members.every(key => !cfg.routes[key] || cfg.routes[key].paused);
    const labels = group('gc-line', el('strong', alias),
      tag(spec.strategy === 'rotate' ? '轮换' : '按序'),
      tag(spec.paused ? '已暂停' : inactive ? '无可用成员' : '已启用', spec.paused || inactive ? 'warn' : 'good'));
    const trail = el('ol', '', 'rg-trail');
    for (const name of spec.members) {
      const route = cfg.routes[name];
      const suffix = !route ? ' · 已不可用' : route.paused ? ' · 已暂停' : '';
      trail.append(el('li', name + suffix, 'gc-tag' + (suffix ? ' warn' : '')));
    }
    const actions = group('gc-actions');
    function action(kind, title, run, cls) {
      const b = button(title, run, cls);
      b.dataset.groupAction = kind;
      b.disabled = kind === 'connect' ? !!(spec.paused || inactive) : !!blocked(cfg);
      actions.append(b);
    }
    const change = action => ({kind:'group', action, alias});
    action('connect', '去接入', () => window.avalonGateway.openTab('connect', alias));
    action('decisions', '查看决策', () => window.avalonGateway.openTab('activity', alias));
    action('edit', '编辑', () => edit(cfg, alias));
    const toggle = spec.paused ? 'resume' : 'pause';
    action(toggle, spec.paused ? '恢复' : '暂停', () => save(cfg.revision, change(toggle), spec.paused ? '已恢复路由组' : '已暂停路由组'));
    action('delete', '删除', () => {
      const dlg = modal('删除路由组', [note('将删除「' + alias + '」。成员路由和密钥会保留，使用此组别名的客户端需要更换配置。')],
        '确认删除', () => save(cfg.revision, change('delete'), '已删除路由组'), true);
      dlg.dataset.routeGroup = 'delete';
      dlg.dataset.revision = cfg.revision;
    }, 'danger-outline');
    item.append(symbol('model_rewrite'), group('gc-title', labels, trail), actions);
    return item;
  }

  function render({privacyDemo, activeTab}) {
    const host = root();
    if (!host) return;
    if (activeTab !== 'groups' || privacyDemo || catalog.isPrivate()) {
      if (active) leave();
      if (activeTab === 'groups') host.replaceChildren(note('隐私演示已隐藏路由组和成员，退出后可管理。'));
      return;
    }
    active = true;
    const cfg = config();
    const key = JSON.stringify([cfg?.revision, blocked(cfg)]);
    if (key === signature) return;
    signature = key;
    const previous = ui.dialog;
    if (previous && !previous.querySelector('button[type=submit]').disabled) {
      const warning = previous.querySelector('.gc-feedback');
      const text = snapshotError(previous.dataset.revision);
      if (text) warning.textContent = text;
      else if ([blocked(null), conflict].includes(warning.textContent)) warning.textContent = '';
    }
    const entries = Object.entries(cfg?.route_groups || {});
    const count = cfg ? choices(cfg).length : 0;
    const create = button('＋ 新建路由组', () => edit(cfg), 'primary');
    create.id = 'gw-group-new';
    create.disabled = !!blocked(cfg) || count < 2 || entries.length >= 32;
    const policy = note(protocol + '每次请求只选一个成员，重试仅在该成员的路由池内进行。');
    const status = el('p', '', 'gc-feedback');
    status.id = 'gw-group-feedback';
    status.setAttribute('role', 'status');
    host.replaceChildren(group('gc-bar', el('h2', '路由组'), tag(entries.length + ' / 32'), create),
      policy, note(access), status);
    const hint = blocked(cfg) || (entries.length >= 32 ? '路由组已达 32 个，请先删除不再使用的组。'
      : count < 2 ? '至少需要两条普通路由。自动池和其他路由组不能作为成员。' : '');
    if (hint) feedback(hint, true);
    if (entries.length) host.append(group('gc-stack rg-list', ...entries.map(([alias, spec]) => card(cfg, alias, spec))));
    else if (cfg) host.append(group('rg-empty', symbol('model_rewrite'), group('gc-title',
      el('strong', '还没有路由组'), note('用一个组别名调用已有路由，按序选择或逐次轮换。')),
      button('管理路由', () => window.avalonGateway.openTab('overview'))));
  }

  const memberReasons = {
    unchecked: '尚未评估', denied: '密钥未授权', disabled: '运行配置未启用', paused: '路由已暂停',
    rewrite: '模型改写指向其他路由', rule_pause: '规则暂停', rule_redirect: '规则指向其他路由',
    eligible: '可选，尚未分配', native_first: '其他成员原生支持此协议', native_required: '缺少必需的原生协议',
    selected: '本次选中', order: '按序排在选中成员之后', rotate: '本次轮换未选中',
  };
  const results = {
    success: '已完成', plugin: '请求规则未放行', denied: '密钥未同时授权组和成员', paused: '路由组已暂停',
    redirect: '组间改写或重定向被阻止', rule_pause: '规则暂停了路由组', no_member: '无可用成员',
    native_required: '未找到符合原生协议要求的节点', budget: '密钥已达到限流或预算上限',
    no_target: '未选出可用节点', prepare: '请求准备失败', upstream: '上游请求失败',
    stream: '上游流中断', stream_error: '上游在流中报错', disconnected: '客户端已断开',
  };
  const protocolNames = {...catalog.protocols, count: 'Messages · Token 计数'};
  let decisionView = null;

  function clearDecisions() {
    decisionView?.host.remove();
    decisionView = null;
  }

  function decisionRow(row, spec) {
    const selected = spec.members[row.reasons.indexOf('selected')];
    const selectCount = row.reasons.filter(reason => ['selected', 'order', 'rotate'].includes(reason)).length;
    const policy = spec.strategy === 'rotate' ? '轮换' : '按序';
    const place = selected ? policy + ' · 第 ' + row.position + ' / ' + selectCount + ' 个可选成员' : policy + ' · 未选中成员';
    const state = row.status === 429 && ['plugin','prepare'].includes(row.result)
      ? '限流或预算规则未放行' : results[row.result] || '状态未知';
    const time = new Date(row.at_ms);
    const clock = el('time', time.toLocaleTimeString('zh-CN', {hour12:false}), 'rg-time');
    clock.title = time.toLocaleString('zh-CN');
    const content = el('details', '', 'rg-decision');
    const summary = el('summary');
    const path = group('rg-path', el('strong', row.group), el('span', '→'), el('strong', selected || '未选择'));
    summary.append(clock, path, tag((row.status ? row.status + ' · ' : '') + state, row.result === 'success' ? 'good' : 'warn'));
    const protocol = (protocolNames[row.protocol] || row.protocol) + (row.stream ? ' · 流式' : '');
    const upstream = row.attempts ? '上游请求协议 · ' + (protocolNames[row.native] || '未知') : '未发送到上游';
    const attempts = row.attempts > 1 ? ' · 池内共尝试 ' + row.attempts + ' 次' : '';
    const steps = el('ol', '', 'rg-choices');
    row.reasons.forEach((reason, i) => {
      const item = el('li', '', reason === 'selected' ? 'rg-selected' : '');
      item.append(el('code', spec.members[i]), el('span', memberReasons[reason] || '未评估'));
      steps.append(item);
    });
    const owner = row.usage_owner === 'group' ? row.group : row.usage_owner === 'member' ? selected : '其他路由';
    const usage = row.usage_id ? '用量记录 #' + row.usage_id + ' 归属 ' + owner +
      ' · 输入 ' + row.prompt_tokens.toLocaleString() + ' / 输出 ' + row.completion_tokens.toLocaleString() + ' Token' +
      (row.usage_status !== row.status ? ' · 用量已按 ' + row.usage_status + ' 记录' : '') : '本次没有写入用量记录';
    content.append(summary, group('rg-detail',
      group('gc-line', tag(place), tag(protocol), tag(row.duration_ms.toLocaleString() + ' ms')),
      steps, note(upstream + attempts), note(usage)));
    return content;
  }

  function createDecisionView() {
    const host = el('section', '', 'desk-work');
    host.id = 'gw-group-decisions';
    host.setAttribute('aria-label', '路由组决策');
    const byGroup = select('decision_group', [['', '全部路由组']]);
    byGroup.setAttribute('aria-label', '按路由组筛选决策');
    const byResult = select('decision_result', [['', '全部结果'], ['error', '失败或中断'], ['retry', '池内重试']]);
    byResult.setAttribute('aria-label', '按结果筛选决策');
    const list = group('rg-decisions');
    const hint = note('');
    const count = el('small', '', 'count-note');
    const header = group('stream-head', el('h2', '路由组决策'), count, byGroup, byResult);
    host.append(header, hint, list);
    node('gw-panel-activity').prepend(host);
    byGroup.addEventListener('change', drawDecisions);
    byResult.addEventListener('change', drawDecisions);
    return {host, byGroup, byResult, hint, count, list};
  }

  function drawDecisions() {
    if (!decisionView) return;
    const {byGroup, byResult, count, list, rows, groups, message} = decisionView;
    const filtered = rows.filter(row => (!byGroup.value || row.group === byGroup.value) &&
      (!byResult.value || (byResult.value === 'error' ? row.result !== 'success' : row.attempts > 1)));
    count.textContent = message ? '' : filtered.length + ' / ' + rows.length;
    if (!filtered.length) {
      list.replaceChildren(note(message || (rows.length ? '当前筛选范围内没有决策。' : '还没有完成的路由组请求。用组别名发起调用后刷新查看。')));
      return;
    }
    const old = new Map(Array.from(list.querySelectorAll('details'), e => [e.dataset.key, e]));
    const focused = document.activeElement;
    const nodes = filtered.map(row => {
      const key = row.at_ms + '-' + row.usage_id;
      const item = old.get(key) || decisionRow(row, groups[row.group]);
      item.dataset.key = key;
      return item;
    });
    list.replaceChildren(...nodes);
    if (list.contains(focused)) focused.focus({preventScroll:true});
  }

  function renderDecisions({activeTab, privacyDemo, status}) {
    if (activeTab !== 'activity' || privacyDemo || catalog.isPrivate() || node('gateway-view')?.hidden ||
        typeof me === 'undefined' || !me?.is_owner || !me.features?.gateway || me.is_collaborator) {
      clearDecisions();
      return;
    }
    const cfg = config();
    const groups = status?.route_groups || {};
    const aliases = [...new Set([...Object.keys(groups), ...Object.keys(cfg?.route_groups || {})])];
    const rows = (status?.group_decisions || []).filter(row => row && Array.isArray(row.reasons) &&
      Array.isArray(groups[row.group]?.members) && groups[row.group].members.length === row.reasons.length);
    const message = !status ? '正在读取网关状态…' : status.auth_error ? '无法核实网关身份，请检查认证设置。'
      : !status.running ? '网关尚未启动，暂时没有运行记录。'
      : !Array.isArray(status.group_decisions) ? '网关尚未提供决策记录，请刷新或检查运行版本。'
      : !aliases.length ? '尚未创建路由组，可在「模型 → 路由组」添加。' : '';
    const next = JSON.stringify([message, aliases, groups, rows, cfg?.pending_reload]);
    if (decisionView?.signature === next) return;
    decisionView ||= createDecisionView();
    const {byGroup, hint} = decisionView;
    if (JSON.stringify(aliases) !== decisionView.aliases) {
      const old = byGroup.value;
      byGroup.replaceChildren(new Option('全部路由组', ''), ...aliases.map(alias => new Option(alias, alias)));
      byGroup.value = aliases.includes(old) ? old : '';
      decisionView.aliases = JSON.stringify(aliases);
    }
    hint.textContent = (cfg?.pending_reload ? '配置待应用，以下按正在运行的配置展示。' : '') +
      '只在内存保留最近 32 次已结束的组请求，热重载或重启后清空。展开可查看选路原因和用量归属。';
    Object.assign(decisionView, {signature: next, groups, rows, message});
    drawDecisions();
  }

  function showDecisions(alias) {
    if (!decisionView) return;
    const {byGroup, byResult, host} = decisionView;
    byGroup.value = alias;
    byResult.value = '';
    drawDecisions();
    host.scrollIntoView({block:'nearest'});
    byGroup.focus({preventScroll:true});
  }

  window.AvalonRouteGroups = Object.freeze({render, leave, renderDecisions, showDecisions});
})();
