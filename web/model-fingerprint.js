'use strict';

// Only owner-visible local receipts are loaded here. A paid request always needs a fresh user click.
(() => {
  const base = '/gateway/fingerprint';
  const root = () => document.getElementById('gw-panel-fingerprint');
  const protocol = {chat:'Chat', responses:'Responses', messages:'Messages', gemini:'Gemini', count:'计数'};
  const states = {blocked:'已阻止', failed:'请求失败', warning:'需留意', observed:'型号相符', unknown:'证据不足'};
  const flags = {blocked:'有损转换已阻止', parameter_loss:'关键参数变化', model_difference:'回报型号不同',
    effort_difference:'回报推理档位不同', failover:'发生节点切换', incomplete:'输出可能截断', missing_terminal:'缺少流式结束标记'};
  const modes = {quick:'快速体检', ability:'能力复测', deep:'深度指纹'};
  const descriptions = {quick:'检查回显、流式结束、结构化输出、工具调用、多轮记忆与上下文。',
    ability:'使用 24 道合成题，按中文理解、计算、代码、逻辑、格式和上下文分别判分。',
    deep:'对八组中英文短答案进行分布比较。要求支持关闭推理及温度 1。若不支持，显示证据不足。'};
  const checks = {echo:'精确回显', stream:'流式完整性', structure:'结构化输出', tool:'工具参数', logic:'逻辑',
    history:'多轮记忆', context:'上下文检索', code:'代码', math:'计算', chinese:'中文理解', format:'指令格式'};
  const net = {local:'本机回环', direct:'直接连接', environment_proxy:'环境代理', system_proxy:'系统代理'};
  const header = {changed:'变化', added:'新增', preserved:'保留', removed:'移除'};
  const end = {running:'检测中', complete:'已完成', insufficient:'证据不足', cancelled:'已取消', changed:'配置已变更', failed:'检测中止'};
  const effortLabel = {default:'供应商默认', low:'低', medium:'中', high:'高', none:'关闭推理'};
  let api, enabled = false, generation = 0, stamp = '', timer, data, usage = [], selected = null;
  let station = '', missingTarget = false;
  let section = 'receipts', filter = '', issueOnly = false, viewProbe = false, expanded, picked, suite, proto, effort, reference;
  const el = (name, text, cls) => {
    const node = document.createElement(name);
    if (cls) node.className = cls;
    if (text != null) node.textContent = text;
    return node;
  };
  const group = (cls, ...children) => {
    const node = el('div', null, cls);
    node.append(...children.filter(Boolean));
    return node;
  };
  function button(text, action, cls = 'quiet') {
    const node = el('button', text, cls);
    node.type = 'button';
    node.addEventListener('click', action);
    return node;
  }
  const hint = text => el('p', text, 'fp-hint');
  const label = q => flags[q?.issues?.[0]] || states[q?.state] || '未采集';
  const time = t => new Date(t).toLocaleString('zh-CN', {month:'numeric',day:'numeric',hour:'2-digit',minute:'2-digit',second:'2-digit'});
  function indicator(rows) {
    const tab = document.getElementById('gw-tab-fingerprint');
    if (!tab) return;
    const warnings = (rows || []).filter(r => !r.quality?.probe && ['warning','blocked'].includes(r.quality?.state));
    const description = warnings.length ? '最近记录有 ' + warnings.length + ' 次异常，点击查看证据' : '';
    tab.classList.toggle('fp-alert', !!description);
    tab.title = description;
    tab.setAttribute('aria-label', ['模型指纹', description].filter(Boolean).join('，'));
  }
  const current = n => enabled && n === generation && !window.AvalonCatalogUI?.isPrivate() && !root().hidden;
  const go = tab => window.avalonGateway.openTab(tab);
  function select(title, choices, value, onChange, id) {
    const box = el('label', title, 'fp-field');
    const field = el('select');
    if (id) field.id = id;
    for (const [k, v] of choices) field.append(new Option(v, k));
    field.value = String(value);
    field.addEventListener('change', () => onChange(field.value));
    box.append(field);
    return box;
  }
  function change(key, update) {
    update();
    paint();
    document.getElementById(key)?.focus({preventScroll:true});
  }
  function leave() {
    enabled = false;
    generation++;
    clearTimeout(timer);
    data = null;
    usage = [];
    stamp = filter = station = '';
    missingTarget = false;
    selected = null;
    issueOnly = viewProbe = false;
    expanded = picked = null;
    section = 'receipts';
    root()?.replaceChildren();
  }
  function focus(row) {
    selected = typeof row === 'string' ? {alias:row} : row;
    section = row?.quality || !row || selected?.alias?.startsWith('auto/') ? 'receipts' : 'test';
    filter = selected?.alias || '';
    station = reference = '';
    missingTarget = false;
    if (section === 'test') {
      suite = 'quick';
      proto = row?.protocols?.includes(row?.protocol) ? row.protocol : null;
      effort = 'default';
    }
    expanded = row?.id;
    viewProbe = !!row?.quality?.probe;
    issueOnly = false;
    picked = null;
    if (enabled) refresh();
  }
  function enter(request, privacy, revision, running) {
    if (privacy) {
      leave();
      root().append(hint('隐私演示中，已隐藏模型和检测记录。'));
      return;
    }
    const identity = [revision, running].join('/');
    if (enabled && stamp === identity) return;
    api = request;
    stamp = identity;
    enabled = true;
    suite ||= 'quick';
    effort ||= 'default';
    reference = '';
    refresh();
  }
  async function refresh() {
    if (!enabled) return;
    const seq = ++generation;
    clearTimeout(timer);
    root().replaceChildren(hint('正在读取本机检测记录…'));
    try {
      const query = new URLSearchParams({limit:200, include_probes:viewProbe ? '1' : '0'});
      if (filter) query.set('alias',filter);
      const [runtime, rows] = await Promise.all([api(base), api('/gateway/usage?' + query)]);
      if (!current(seq)) return;
      data = runtime;
      usage = rows.recent || [];
      if (!filter && !viewProbe) indicator(usage);
      if (selected?.quality && !usage.some(r => r.id === selected.id)) usage.unshift(selected);
      if (selected?.alias) {
        picked = data.nodes.find(n => n.alias === selected.alias && (selected.index == null || n.index === selected.index)
          && (!selected.protocols || selected.model === n.model));
        missingTarget = !picked && section === 'test';
        selected = null;
      } else if (picked) {
        picked = data.nodes.find(n => n.alias === picked.alias && n.index === picked.index && n.model === picked.model);
        missingTarget = !picked;
      }
      if (!missingTarget) picked ||= data.nodes[0];
      paint();
      if (data.job?.state === 'running') poll(seq);
    } catch (err) {
      if (current(seq)) root().replaceChildren(hint(err.message || '暂时无法读取检测记录。'), button('重试', refresh));
    }
  }
  function paint() {
    const nav = group('fp-nav');
    for (const [key, name] of [['receipts','请求记录'], ['test','手动检测'], ['reports','检测报告']]) {
      const b = button(name, () => change('fp-' + key, () => {section = key;}));
      b.setAttribute('aria-pressed', String(key === section));
      b.id = 'fp-' + key;
      nav.append(b);
    }
    const top = group('fp-heading', group('fp-name', el('h2', '模型指纹'),
      hint('被动核验不增加调用。型号和行为差异仅供排查。')), nav);
    const panel = section === 'receipts' ? receipts() : section === 'test' ? manual() : reports();
    root().replaceChildren(top, group('fp-job'), panel);
    jobView();
  }
  function receipts() {
    const aliases = [...new Set([filter, ...usage.map(r => r.alias), ...data.nodes.map(n => n.alias)].filter(Boolean))];
    const alias = select('路由', [['','全部路由'], ...aliases.map(k => [k,k])], filter,
      v => {filter = v; station = ''; expanded = null; refresh();}, 'fp-alias');
    const controls = group('fp-tools', alias);
    const nodeKey = r => {
      const last = r.quality?.attempts?.at(-1);
      return last ? JSON.stringify([last.index,last.target,r.upstream_name]) : '';
    };
    if (filter) {
      const nodes = new Map(usage.filter(r => nodeKey(r)).map(r => [nodeKey(r),
        '#' + (r.quality.attempts.at(-1).index + 1) + ' ' + (r.upstream_name || r.model)]));
      if (!nodes.has(station)) station = '';
      if (nodes.size > 1) controls.append(select('节点', [['','全部节点'], ...nodes], station,
        v => change('fp-node', () => {station = v; expanded = null;}), 'fp-node'));
    }
    for (const [id, text, checked, assign] of [['fp-issue','只看异常',issueOnly,v => { issueOnly = v; }],
      ['fp-probes','含手动检测',viewProbe,v => { viewProbe = v; }]]) {
      const field = el('input');
      field.type = 'checkbox';
      field.checked = checked;
      field.id = id;
      field.addEventListener('change', () => {
        assign(field.checked);
        expanded = null;
        if (id === 'fp-probes') refresh();
        else {
          paint();
          document.getElementById(id)?.focus({preventScroll:true});
        }
      });
      const wrap = el('label', null, 'fp-check');
      wrap.append(field, document.createTextNode(text));
      controls.append(wrap);
    }
    const rows = usage.filter(r => (!filter || r.alias === filter) && (!station || nodeKey(r) === station)
      && (!r.quality?.probe || viewProbe));
    const abnormal = r => ['blocked', 'warning', 'failed'].includes(r.quality?.state);
    const visible = issueOnly ? rows.filter(abnormal) : rows;
    const area = group('fp-body', controls);
    if (!rows.length) {
      area.append(group('fp-empty', el('strong', data.ready ? '尚无匹配的请求' : '模型网关尚未就绪'),
        hint(data.ready ? '通过此路由发送请求后，可以在这里核对推理设置、节点切换和上游回报。'
          : '启动最新版网关后再查看请求记录。已保存的检测报告仍可查看。'),
        button(data.ready ? '选择节点检测' : '查看路由', () => data.ready ? focus(filter || data.nodes[0]?.alias) : go('overview'))));
      return area;
    }
    const trend = group('fp-trend');
    trend.setAttribute('aria-label', '近期请求，按时间从早到晚排列');
    for (const r of rows.slice(0, 60).reverse()) {
      const b = button('', () => {
        expanded = r.id;
        issueOnly = false;
        paint();
        document.getElementById('fp-row-' + r.id)?.scrollIntoView({block:'nearest'});
      }, 'fp-tick');
      b.dataset.state = r.quality?.state || 'missing';
      b.title = time(r.timestamp) + ' · ' + r.upstream_name + ' · ' + label(r.quality);
      b.setAttribute('aria-label', b.title);
      trend.append(b);
    }
    area.append(group('fp-history-line', el('strong','最近 ' + trend.childElementCount + ' 次'),trend,
      el('span', rows.slice(0,60).filter(abnormal).length + ' 次异常', 'fp-hint')));
    if (!visible.length) area.append(hint('当前筛选中没有异常请求。'));
    const first = visible.find(r => r.id === expanded)?.id || (visible.find(abnormal) || visible[0])?.id;
    for (const row of visible) {
      const q = row.quality;
      const record = el('details', null, 'fp-entry');
      record.id = 'fp-row-' + row.id;
      record.open = row.id === first;
      const title = el('summary');
      const chip = el('span',label(q),'fp-state');
      chip.dataset.state = q?.state || 'missing';
      title.append(el('time',time(row.timestamp)), el('strong',row.alias + (q?.probe ? ' · 检测' : '')),
        el('span',row.upstream_name || '未发送'), chip);
      record.append(title);
      const show = () => {
        if (record.open && record.children.length === 1) record.append(q ? receipt(row,q) : hint('历史记录未采集指纹。'));
      };
      record.addEventListener('toggle', show);
      show();
      area.append(record);
    }
    return area;
  }
  function receipt(row, q) {
    const stage = (title, value, subtitle) => group('fp-stage', el('small',title), el('strong',value || '未提供'), hint(subtitle));
    const settings = value => [value?.effort, value?.budget != null && '预算 ' + value.budget].filter(Boolean).join(' · ') || '未指定';
    const sent = !!q.attempts?.length;
    const panel = group('fp-evidence',
      group('fp-chain', stage('客户端请求',q.requested, (protocol[q.client] || '—') + ' · ' + settings(q.input)),
        stage('网关发出',sent ? q.target : '未发送',sent ? protocol[q.native] + ' · ' + settings(q.output) : '本机终止'),
        stage('上游回报',q.reported, [q.finish, q.reasoning_tokens != null && ('推理 ' + q.reasoning_tokens + ' tokens'),
          q.tool_call && '工具调用', q.reported_settings && settings(q.reported_settings)].filter(Boolean).join(' · ') || '未提供用量明细')));
    const tips = [];
    if (q.route_loss?.length) tips.push('路由插件改动 · ' + q.route_loss.join('、'));
    if (q.mask_loss?.length) tips.push('脱敏阶段变化：' + q.mask_loss.join('、'));
    if (q.loss?.includes('node_bound_context')) tips.push('已阻止重试。此上下文依赖原节点，切换后可能失效。');
    else if (q.loss?.includes('native_protocol')) tips.push('缺少可保留全部设置的原生节点。请为此路由接入 ' + protocol[q.client] + '。');
    const fields = (q.loss || []).filter(k => !['node_bound_context','native_protocol'].includes(k));
    if (fields.length) {
      const action = q.blocked ? '请核对路由与插件设置。' : '建议选择原生协议或开启严格保护。';
      tips.push((q.blocked ? '已保护字段' : '关键差异') + ' · ' + fields.join('、') + '。' + action);
    }
    const removed = (q.stripped || []).filter(k => !fields.includes(k));
    if (removed.length) tips.push('转换时移除 · ' + removed.join('、'));
    if (q.issues?.includes('model_difference')) tips.push('回报与配置不一致。请核对快照别名、版本和上游路由。');
    if (q.issues?.includes('effort_difference')) tips.push('上游回报的推理设置发生变化。');
    if (q.issues?.includes('missing_terminal')) tips.push('未收到协议约定的流式结束标记，请检查连接和上游对流式输出的支持。');
    if (q.issues?.includes('incomplete')) tips.push('输出未完整结束，请核对输出上限。');
    if (q.attempts?.length > 1) tips.push('节点切换：' + q.attempts.map(a => '#' + (a.index+1) + ' ' + a.target).join(' → '));
    for (const t of tips) panel.append(el('p', t,'fp-warning'));
    const pairs = [
      ['本地处理', [q.protected ? '严格保护' : '观测', '脱敏 ' + (q.privacy || '未执行'),
        q.after_mask && '脱敏后推理 ' + settings(q.after_mask), q.native && (q.translated ? '跨协议' : q.stream ? '原生流式' : '原生')].filter(Boolean).join(' · ')],
      ['连接路径', (net[q.network] || '未知') + ' · HTTP ' + row.status + ' · ' + Math.round(row.latency_ms) + ' ms'],
      ['请求头', Object.entries(q.header_changes || {}).map(([k,v]) => k + ' ' + header[v]).join(' · ') || '未采集'],
      ['后端指纹摘要', q.backend || '上游未提供'],
    ];
    for (const [k,v] of pairs) panel.append(group('fp-detail',el('span',k),el('span',v)));
    if (q.reasoning_tokens === 0 && ['low','medium','high','xhigh','max','enabled','adaptive'].includes(q.output?.effort))
      panel.append(hint('已请求推理，上游回报推理用量为 0。仅凭这一项无法判断降级。'));
    const node = data.nodes.find(n => n.alias === row.alias && n.index === q.attempts?.at(-1)?.index && n.model === q.target);
    const actions = group('fp-actions');
    if (node) actions.append(button('复测此节点', () => focus(node)));
    if (data.nodes.some(n => n.alias === row.alias)) actions.append(button('设置路由保护', () => window.AvalonGatewayEditor.openRouteEditor(row.alias)));
    if (actions.childElementCount) panel.append(actions);
    return panel;
  }
  function manual() {
    if (missingTarget && data.nodes.length) return group('fp-empty',el('strong','所选节点已变更或不可用'),
      hint('请核对路由，或重新选择检测节点。'),button('重新选择',() => {
        missingTarget = false; picked = data.nodes[0]; reference = ''; paint();
      }));
    if (!picked || !data.nodes.length) return group('fp-empty', el('strong','没有可检测的原生节点'),
      hint('请确认网关已启动，至少有一条启用的普通路由，并已应用最新配置。'),
      button('管理路由', () => go('overview')));
    if (!picked.protocols.includes(proto)) proto = picked.protocols[0];
    const node = select('上游节点', data.nodes.map((n,i) => [i, n.alias + ' / ' + n.name + ' · ' + n.model]),
      data.nodes.indexOf(picked), v => change('fp-target', () => {
        picked = data.nodes[Number(v)]; reference = ''; proto = null;
      }), 'fp-target');
    const wire = select('原生协议',picked.protocols.map(p => [p, protocol[p]]),proto,
      v => change('fp-protocol', () => {proto = v; reference = '';}),'fp-protocol');
    const level = suite === 'deep' ? 'none' : effort;
    const strength = select('推理档位', Object.entries(effortLabel).filter(([k]) => (k === 'none') === (suite === 'deep')),
      level, v => change('fp-effort', () => {effort = v; reference = '';}), 'fp-effort');
    strength.lastChild.disabled = suite === 'deep';
    const plans = group('fp-suites');
    for (const [key,name] of Object.entries(modes)) {
      const b = button('', () => change('fp-suite-' + key, () => {suite = key; reference = '';}), 'fp-suite');
      b.id = 'fp-suite-' + key;
      b.setAttribute('aria-pressed',String(suite === key));
      b.append(el('strong',name),el('span',picked.estimates[proto][key].requests + ' 次'));
      plans.append(b);
    }
    const refs = data.history.filter(r => r.state === 'complete' && r.suite === suite && r.protocol === proto
      && r.model === picked.model && r.effort === level && r.version === data.version);
    if (!refs.some(r => r.id === reference)) reference = '';
    const baseline = select('对照基线', [['', '仅采集本次结果'], ...refs.map(r => [r.id, r.alias + ' / ' + r.name + ' · ' + time(r.started*1000)])],
      reference, v => change('fp-reference', () => {reference = v;}), 'fp-reference');
    const cost = picked.estimates[proto][suite];
    const estimate = cost.cost == null ? '未配置完整单价，费用未知' : '按输出上限估算约 US$ ' + cost.cost;
    const confirm = el('input');
    confirm.type = 'checkbox';
    confirm.id = 'fp-consent';
    const accept = el('label',null,'fp-check');
    accept.append(confirm,document.createTextNode('确认向此节点发送合成题，可能产生费用'));
    const msg = el('p','','fp-warning');
    msg.setAttribute('role','status');
    const start = button('开始检测', async () => {
      if (!confirm.checked || start.disabled || !enabled) return;
      const seq = generation;
      start.disabled = true;
      confirm.checked = false;
      confirm.disabled = true;
      const body = {alias:picked.alias, index:picked.index, protocol:proto, suite, effort:suite === 'deep' ? 'default' : effort,
        baseline:reference, revision:data.revision, epoch:data.epoch, confirm:true};
      try {
        const job = await api(base + '/start', body);
        if (!current(seq)) return;
        data.job = job;
        paint();
        poll(seq);
      } catch (err) {
        if (current(seq)) {
          msg.textContent = err.message || '无法确认是否已启动，请刷新查看。';
          confirm.disabled = false;
          if (err.status === 409) refresh();
        }
      }
    }, 'primary');
    start.id = 'fp-start';
    start.disabled = true;
    confirm.disabled = data.job?.state === 'running';
    confirm.onchange = () => {start.disabled = !confirm.checked || confirm.disabled;};
    const fieldset = group('fp-form', group('fp-node', node, wire, strength), plans, hint(descriptions[suite]),
      baseline, hint(refs.length ? '可对照同一型号、协议、推理档位与题库版本的历史结果。'
        : '暂无可比基线。先在可信节点完成同档检测，报告会保存在本机。'),
      group('fp-estimate', el('strong','最多 ' + cost.requests + ' 次请求'), el('span','输入约 ' + cost.input_estimate.toLocaleString() +
        ' tokens · 输出上限合计 ' + cost.output_limit.toLocaleString() + ' tokens'),el('span', estimate)),
      group('fp-consent',accept,start), msg,
      hint('固定到所选节点，不切换、不补发。费用以供应商账单为准。中止后已提交的请求仍可能计费。'));
    return fieldset;
  }
  function reports() {
    const list = group('fp-reports',hint('本机保留最近 24 份报告。对比结果描述行为差异，无法单独证明模型身份。'));
    if (!data.history.length) list.append(group('fp-empty',el('strong','还没有检测报告'),
      button('选择节点', () => {section = 'test'; paint();})));
    for (const [i,r] of data.history.entries()) {
      const item = el('details',null,'fp-entry');
      item.open = !i;
      const title = el('summary');
      const deep = r.suite === 'deep';
      const verdict = r.comparison?.verdict;
      const status = verdict === 'drift' ? '行为偏移' : verdict === 'no_signal' ? '未发现显著差异'
        : r.state === 'complete' ? (deep ? '待对照' : '通过 ' + r.passed + ' / ' + r.total) : end[r.state];
      title.append(el('time',time(r.started*1000)),el('strong',r.alias + ' / ' + r.name),el('span',modes[r.suite]),
        el('span',status, verdict === 'drift' ? 'fp-warning' : 'fp-result'));
      const body = group('fp-evidence',el('strong',r.model + ' · ' + protocol[r.protocol] + ' · ' + effortLabel[r.effort]),
        hint('已提交 ' + r.sent + ' / ' + r.total + ' 次 · 有效 ' + r.valid + ' 次 · 题库 v' + r.version));
      if (r.sent) body.append(hint('收到型号回报 ' + (r.reported || 0) + ' / ' + r.sent + ' 次。' +
        (r.reported < r.sent ? '缺少回报的请求无法核对型号。' : '')));
      if (r.mismatched) body.append(el('p',r.mismatched + ' 次回报型号与配置不同，请核对上游版本和别名。','fp-warning'));
      if (r.effort_mismatched) body.append(el('p',r.effort_mismatched + ' 次回报推理档位不一致。','fp-warning'));
      if (r.issues?.includes('invalid_samples')) body.append(hint('有一组已出现 6 个无效答案，无法达到最低样本量，已提前停止。'));
      if (r.issues?.includes('reasoning_active')) body.append(hint('上游仍在推理，已停止采样。'));
      if (r.state === 'changed') body.append(hint('运行配置发生变化，已停止检测。'));
      if (r.error) body.append(el('p', typeof r.error === 'number' ? '请求返回 HTTP ' + r.error + '，请检查协议支持、限流或权限。'
        : '未取得完整回包或保存失败。', 'fp-warning'));
      if (r.state === 'insufficient') body.append(hint('可用样本不足或节点不支持本次采样条件，无法判断身份。'));
      if (r.baseline) {
        const ref = data.history.find(x => x.id === r.baseline);
        body.append(hint('对照基线 · ' + (ref ? ref.alias + ' / ' + ref.name + ' · ' + time(ref.started*1000) : '已归档')));
        if (deep && r.comparison?.jsd != null) body.append(el('strong','平均 JSD ' + r.comparison.jsd + ' · p = ' + r.comparison.p + ' · 显著性阈值 0.01'));
        if (verdict === 'paired') body.append(hint('基线通过 ' + r.comparison.reference + ' 题，本次差值 ' + r.comparison.delta + ' 题。'));
      }
      const compared = deep && r.comparison?.jsd != null;
      const chart = group('fp-chart');
      for (const [key,c] of Object.entries(r.checks || {}).sort(([a],[b]) => a.localeCompare(b))) {
        const metric = deep ? c.valid : c.passed;
        const meter = el('meter');
        meter.max = compared ? 1 : c.samples;
        meter.value = compared ? c.jsd : metric;
        const name = checks[key] || ({number:'数字',letter:'字母',color:'颜色',animal:'动物'}[key.split('_')[0]] +
          (key.endsWith('_zh') ? ' · 中' : ' · 英'));
        const side = compared ? c.reference_valid + ' → ' + c.valid + ' 份'
          : c.reference_passed != null ? '基线通过 ' + c.reference_passed : '';
        const legend = el('span',name);
        if (side) legend.append(el('small',side,'fp-hint'));
        const value = compared ? Number(c.jsd).toFixed(3) : metric + ' / ' + c.samples;
        meter.setAttribute('aria-label',[name, side, compared ? 'JSD' : '通过数', value].join(' '));
        chart.append(group('fp-bar',legend,meter,el('span',value)));
      }
      if (chart.childElementCount) body.append(hint(compared
        ? '各组 JSD 越接近 1，答案分布差异越大。样本数按基线 → 本次排列。'
        : deep ? '每组有效样本数，至少 10 次才可比较。' : '各项通过数'),chart);
      if (r.state === 'complete' && r.version === data.version) {
        const use = button('用作对照基线', () => {
          const target = data.nodes.find(n => n.model === r.model && n.protocols.includes(r.protocol) &&
            (n.alias !== r.alias || n.index !== r.index)) || data.nodes.find(n => n.model === r.model && n.protocols.includes(r.protocol));
          picked = target;
          missingTarget = false;
          reference = r.id;
          suite = r.suite;
          proto = r.protocol;
          effort = deep ? 'default' : r.effort;
          section = 'test';
          paint();
        });
        use.disabled = !data.nodes.some(n => n.model === r.model && n.protocols.includes(r.protocol));
        body.append(group('fp-actions',use));
      }
      item.append(title,body);
      list.append(item);
    }
    return list;
  }
  function jobView() {
    const node = root().querySelector('.fp-job');
    if (!node) return;
    const job = data.job;
    if (!job) {node.replaceChildren(); return;}
    if (job.state !== 'running') {
      node.replaceChildren(hint('检测报告保存失败，请检查本机配置目录。'));
      return;
    }
    const meter = el('progress');
    meter.max = job.total;
    meter.value = job.sent;
    meter.setAttribute('aria-label','已提交请求');
    const stop = button('停止检测', async () => {
      stop.disabled = true;
      try {
        await api(base + '/cancel', {id:job.id});
        stop.textContent = '正在停止';
      } catch {stop.disabled = false;}
    });
    if (job.cancelling) {
      stop.textContent = '正在停止';
      stop.disabled = true;
    }
    node.replaceChildren(el('strong',job.alias + ' · ' + modes[job.suite]),meter,el('span',job.sent + ' / ' + job.total),stop);
  }
  function poll(seq) {
    clearTimeout(timer);
    timer = setTimeout(async () => {
      if (!current(seq)) return;
      try {
        const update = await api(base + '/progress');
        if (!current(seq)) return;
        if (!update.job || update.job.state !== 'running') {
          section = 'reports';
          await refresh();
          return;
        }
        data.job = update.job;
        jobView();
        poll(seq);
      } catch {
        if (current(seq)) root().querySelector('.fp-job')?.replaceChildren(hint('进度暂不可用，检测可能仍在进行。'),button('刷新',refresh));
      }
    }, 700);
  }
  window.AvalonFingerprint = {enter,leave,focus,refresh,label,indicator};
})();
