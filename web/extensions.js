'use strict';

/* Workspace applications and templates live on the relay. Only a rule, a live
 * gateway brief or an explicit translation needs the optional model service. */
(() => {
  const {displayName, runtimeRules} = window.AvalonCatalogUI;
  const {node, el, group, note, tag, section, field, select, input, matches, protocols, symbol} = window.AvalonCatalogUI;
  const ui = window.AvalonCatalogUI.create(feedback);
  const {button, modal, close} = ui;
  const editor = () => window.AvalonGatewayEditor;
  const gateway = () => window.avalonGateway;
  const tabs = {builtin:'内置', discover:'发现', installed:'已安装'};
  const kinds = {page:'页面', widget:'侧栏组件', provider:'供应商模板', middleware:'请求规则', privacy:'隐私'};
  const allowed = () => Boolean(typeof me !== 'undefined' && me?.features?.extensions && me.is_owner && !me.is_collaborator);
  const active = () => allowed() && !node('extensions-view').hidden;
  const privateMode = () => window.AvalonCatalogUI.isPrivate();
  const canUseGateway = () => allowed() && me.features?.gateway && editor() && gateway();
  const showsRules = () => filter !== 'discover' && (!kind || kind === 'middleware' || kind === 'privacy') && canUseGateway();
  const needsRules = () => active() && rulesOpen && showsRules() && !privateMode();
  let epoch = 0, reads = 0, events = 0, queryId = 0;
  let catalog = null, native = null, runtime = null;
  let catalogError = '', nativeError = '', fingerprint = '', kind = '';
  let filter = 'discover';
  let bound = false, initialized = false, importNext = false, writing = false;
  let syncPending = false, session = 0;
  let github = false;
  let rulesOpen = false;
  const permissions = window.AvalonExtensionPermissions.create({ui, current: currentConfig, save, open, active, feedback});

  function feedback(message = '', warning = false) {
    const p = node('extensions-state');
    p.textContent = message;
    p.classList.toggle('gc-warn', warning);
  }

  function installed(id) {
    return Boolean(allowed() && catalog?.items.some(x =>
      x.id === id && x.installed && x.enabled && !x.update && !x.unavailable));
  }

  // A direct link can expand this group before the workspace is unhidden.
  // Watch layout changes, never the user's scroll position or the live data.
  function revealNavigation() {
    if (!active()) return;
    const section = node('nav-group-extensions');
    const nav = section.closest('.work-nav');
    if (!nav?.clientHeight || !section.offsetHeight) return;
    const bounds = nav.getBoundingClientRect();
    const row = (section.offsetHeight > nav.clientHeight
      ? node('extension-shortcuts').querySelector('[aria-current]') || node('extensions-nav')
      : section).getBoundingClientRect();
    if (row.bottom > bounds.bottom) nav.scrollTop += row.bottom - bounds.bottom + 5;
    else if (row.top < bounds.top) nav.scrollTop -= bounds.top - row.top + 5;
  }

  if (typeof ResizeObserver !== 'undefined') {
    const section = node('nav-group-extensions');
    const observer = new ResizeObserver(revealNavigation);
    observer.observe(section);
    observer.observe(section.closest('.work-nav'));
  }

  function syncNavigation() {
    const show = allowed();
    const shortcuts = node('extension-shortcuts');
    const workspaceNav = node('workspace-extension-nav');
    const whale = node('gw-whale');
    const previous = [shortcuts.hidden, workspaceNav.hidden, whale.hidden];
    node('nav-group-extensions').hidden = !show;
    node('extensions-nav').hidden = !show;
    shortcuts.hidden = !active();
    const workspace = installed('avalon.workspace') && !!window.AvalonWorkspacePage;
    workspaceNav.hidden = !workspace;
    const pending = show && !privateMode() ? catalog?.items.filter(x => x.update).length || 0 : 0;
    const count = node('extension-count');
    count.textContent = pending ? pending + ' 个更新' : '';
    count.hidden = !pending;
    const dot = node('extensions-pending');
    dot.hidden = !pending;
    dot.title = count.textContent;
    const side = node('extensions-nav');
    side.setAttribute('aria-expanded', String(active()));
    side.setAttribute('aria-controls', 'extension-shortcuts');
    for (const b of node('extension-shortcuts').querySelectorAll('[data-extension-tab]')) {
      if (b.dataset.extensionTab === filter && active()) b.setAttribute('aria-current', 'page');
      else b.removeAttribute('aria-current');
    }
    for (const b of node('gw-plugin-filters').querySelectorAll('button')) {
      b.setAttribute('aria-pressed', String(filter === b.dataset.filter));
      b.textContent = tabs[b.dataset.filter] + (pending && b.dataset.filter === 'installed' ? ' · ' + pending : '');
    }
    node('extension-current').textContent = tabs[filter];
    node('extensions-privacy').setAttribute('aria-pressed', String(privateMode()));
    node('extensions-privacy').textContent = privateMode() ? '退出隐私演示' : '隐私演示模式';
    permissions.sync(catalog, show);
    updateWhale();
    // Reveal newly expanded entries without moving the workbench or
    // reclaiming the user's scroll position on an ordinary live refresh.
    if (active() && (previous[0] || previous[1] !== workspaceNav.hidden || previous[2] !== whale.hidden)) {
      requestAnimationFrame(revealNavigation);
    }
    if (show && !workspace && !node('workspace-extension-view').hidden) {
      window.AvalonWorkspacePage?.reset();
      setView('extensions');
    }
  }

  function adopt(data) {
    if (!data?.revision || !Array.isArray(data.items)) throw Error('无法读取扩展目录，请刷新后重试。');
    catalog = data;
    catalogError = '';
    syncNavigation();
    if (active()) render();
  }

  async function loadDirectory() {
    if (!allowed()) return;
    const mark = ++reads;
    try {
      const data = await api('/extensions');
      if (mark !== reads || !allowed()) return;
      adopt(data);
    } catch (err) {
      if (mark !== reads || !allowed()) return;
      catalog = null;
      catalogError = err.message || '读取扩展失败，请检查本机目录。';
      syncNavigation();
      if (active()) render();
      if (err.status === 401) throw err;
    }
  }

  async function loadRules() {
    if (!needsRules()) return;
    const mark = ++events;
    try {
      const [config, status] = await Promise.all([editor().loadConfig(true),
        api('/gateway/status').catch(err => { if (err.status === 401) throw err; return null; })]);
      if (mark !== events || !needsRules()) return;
      native = config;
      runtime = status;
      nativeError = '';
    } catch (err) {
      if (mark !== events || !needsRules()) return;
      native = null;
      runtime = null;
      nativeError = '请求规则暂时不可用，请检查本机模型网关配置。其他扩展仍可管理。';
      if (err.status === 401) throw err;
    }
    if (active()) render();
  }

  async function refresh() {
    if (!allowed()) return;
    if (writing) { syncPending = true; return; }
    await Promise.all([loadDirectory(), loadRules()]);
  }

  async function refreshWorkspace(generationAtStart) {
    const valid = () => generationAtStart === generation && installed('avalon.workspace')
      && !node('workspace-extension-view').hidden;
    if (!valid()) return;
    await loadDirectory();
    if (!valid()) return;
    await window.AvalonWorkspacePage?.refresh({
      api, me, privacy: privateMode(), active: valid,
      go(target) { if (valid() && ['desk','roundtable','grants','discussion'].includes(target)) setView(target); },
    });
  }

  function handleError(err) {
    if (err?.status === 401 && typeof report === 'function') report(err);
    else if (active()) feedback(err?.message || '请刷新后重试。', true);
  }

  function currentConfig() {
    return {plugins: [], ...(native || {}), extensions: catalog};
  }

  function openGateway(tab, search = '') {
    if (!canUseGateway()) return;
    if (tab === 'providers') node('gw-provider-search').value = search;
    setView('gateway');
    gateway().openTab(tab);
  }

  async function save(cfg, change, message) {
    if (!active() || privateMode()) return;
    if (writing) throw Error('正在保存其他扩展，请稍后重试。');
    const stamp = epoch, account = session;
    const local = change.kind === 'extension';
    const form = ui.dialog;
    writing = true;
    try {
      const result = local ? await api('/extensions', {revision: cfg.extensions.revision, change}, 'PUT')
        : await editor().saveConfig(cfg.revision, {change});
      if (stamp !== epoch || !active()) return;
      if (local) {
        if (form && form === ui.dialog) close();
        ++reads;
        adopt(result);
      } else {
        native = editor().getCachedConfig();
        // Keep the submitted dialog modal while the rule cards still refer to
        // the old revision. Otherwise a fast second click can hit a stale card.
        try { await loadRules(); }
        finally { if (form && form === ui.dialog) close(); }
      }
      if (stamp !== epoch || !active() || privateMode()) return;
      const warning = result.reload_error || (result.restart_required && '需要重启网关后生效');
      feedback(message + (local ? '' : warning ? '。' + warning :
        result.reloaded ? '，已热重载。' : '，启动网关后生效。'), Boolean(warning));
      if (form) node('extensions-state').scrollIntoView({block: 'nearest'});
    } catch (err) {
      if (err.status === 409 && stamp === epoch && active()) refreshAfterConflict(local);
      throw err;
    } finally {
      if (stamp === epoch) writing = false;
      if (account === session && allowed() && (syncPending || stamp !== epoch)) {
        syncPending = false;
        refresh().catch(handleError);
      }
    }
  }

  function refreshAfterConflict(local) {
    (local ? loadDirectory() : loadRules()).catch(handleError);
  }

  function pluginOptions(kind, cfg, selected) {
    const current = selected || {};
    const fields = [];
    let read;
    if (kind === 'rate_limit' || kind === 'agent_budget') {
      const rate = kind === 'rate_limit';
      const key = rate ? 'rpm' : 'default_rpm';
      const rpm = input(key, selected ? current[key] : 60, 'number', rate ? '默认 60' : '不限');
      const daily = input('default_daily_tokens', selected ? current.default_daily_tokens : 100000, 'number', '不限');
      const entries = [field(rate ? '每条路由每分钟请求上限' : '每个 Agent 每分钟请求上限', rpm,
        rate && !Object.keys(current.per_alias || {}).length)];
      if (!rate) entries.push(field('每日 Token 预算', daily));
      fields.push(group(rate ? 'gc-stack' : 'gc-pair', ...entries));
      if (current.per_alias || current.per_agent_rpm || current.per_agent_daily_tokens || current.revoked_agents) {
        fields.push(note('本机单独设置的路由或 Agent 限制会保留，并优先于默认值。'));
      }
      fields.push(note(rate ? '按最近 60 秒统计。超过上限的请求将在本机收到 HTTP 429。'
        : '独立密钥优先按绑定的 Agent 统计。主密钥按请求中的 Agent 统计，未命名请求共享 unknown 配额。'));
      read = () => {
        const options = {[key]: rpm.value ? rpm.valueAsNumber : null};
        if (!rate) options.default_daily_tokens = daily.value ? daily.valueAsNumber : null;
        return options;
      };
    } else if (kind === 'privacy_guard') {
      const mode = select('mode', [['mask', '可逆脱敏'], ['redact', '单向遮盖'], ['block', '阻断请求']], current.mode);
      fields.push(field('处理方式', mode), note('如需指定检测类别、名单或本机模型，请到「观测 → 脱敏」设置。'));
      read = () => ({mode: mode.value});
    } else {
      const rewrite = kind === 'model_rewrite';
      const rows = group('gc-stack');
      const names = ['X-Title', 'X-Project', 'X-Client-Name', 'X-Request-Source'];
      const aliases = Object.keys(cfg.routes).map(a => [a, a]);
      const targets = input('aliases', (current.aliases || []).join(', '), 'text', '留空表示所有路由');
      const addPair = (key = '', value = '') => {
        const first = rewrite ? input('match', key, 'text', '如 assistant-*') :
          select('name', names.map(k => [k, k]), names.find(k => k.toLowerCase() === key.toLowerCase()));
        const second = rewrite ? select('to', aliases, value) : input('value', value, 'text', '如 Avalon');
        if (rewrite && value && !aliases.some(([a]) => a === value)) {
          second.add(new Option('目标已移除，请重新选择', '', true, true));
        }
        const row = group('gc-pair gc-rule', field(rewrite ? '匹配模型名' : '请求头', first, true),
          field(rewrite ? '目标路由' : '标签值', second, true), button('移除', () => row.remove(), 'danger-outline'));
        rows.append(row);
      };
      if (rewrite) {
        for (const rule of current.rules || [{match: '', to: ''}]) addPair(rule.match, rule.to);
        fields.push(note('按顺序匹配客户端提交的模型名。通配符 * 可匹配任意字符。'));
      } else {
        for (const [k, val] of Object.entries(current.headers || {'X-Title': 'Avalon'})) addPair(k, val);
        fields.push(note('仅添加公开的英文标识，转发时随请求发给上游。请勿填写任何凭据。'),
          field('生效路由，多个别名用逗号分隔', targets));
      }
      fields.push(rows, button(rewrite ? '＋ 添加规则' : '＋ 添加标签', () => addPair()));
      read = () => {
        if (!rows.childElementCount) throw new Error('请至少保留一行设置。');
        const pairs = [...rows.children].map(row =>
          [...row.querySelectorAll('input,select')].map(n => n.value.trim()));
        if (rewrite) return {rules: pairs.map(([match, to]) => ({match, to}))};
        if (new Set(pairs.map(([k]) => k)).size < pairs.length) throw new Error('同一请求头不能重复。');
        return {headers: Object.fromEntries(pairs), aliases: targets.value.split(/[,，]/).map(s => s.trim()).filter(Boolean)};
      };
    }
    return {fields, read};
  }

  function configure(id) {
    if (!native?.initialized || !native.secrets_status?.master_key_configured) {
      return modal('需要先配置模型网关', [note('这条规则用于处理模型请求。请在模型网关中完成初始化，然后返回「扩展 → 插件 → 内置」。')], '前往网关', () => openGateway('overview'));
    }
    const cfg = native;
    const current = cfg.plugins.find(p => p.type === id);
    if (current && !current.managed) throw new Error('这个插件由本机配置管理。');
    const {fields, read} = pluginOptions(id, cfg, current);
    const action = current ? 'configure' : 'install';
    const name = displayName[id];
    if (current?.enabled === false || current?.mode === 'off') fields.push(note('当前已停用。保存后仍然停用。'));
    modal((current ? '设置' : '安装') + ' · ' + name, fields, current ? '保存设置' : '安装并启用',
      () => save(cfg, {kind: 'plugin', action, id, options: read()}, (current ? '已保存' : '已安装') + name));
  }

  function manage(controls, cfg, kind, id, name, enabled, unavailable = false) {
    const action = enabled ? 'disable' : 'enable';
    const effect = id === 'avalon.workspace' ? '将移除侧栏入口，不会改动成员、圆桌或任务。'
      : id === 'avalon.whale' ? '侧栏小鲸将消失。'
      : kind === 'extension' ? '已创建的供应商连接和密钥会保留。'
      : id === 'privacy_guard' ? '之后的请求将失去此插件提供的隐私保护。'
      : '此插件的处理规则将停止生效。';
    const toggle = () => save(cfg, {kind, id, action}, (enabled ? '已停用' : '已启用') + name);
    if (!unavailable) controls.append(button(enabled ? '停用' : '启用', () => enabled && id === 'privacy_guard'
      ? modal('停用隐私脱敏', [note(effect)], '确认停用', toggle, true) : toggle()));
    controls.append(button('卸载', () => modal('卸载 · ' + name, [note('将从本机移除此插件的设置。' + effect)],
      '确认卸载', () => save(cfg, {kind, id, action: 'uninstall'}, '已卸载' + name), true), 'danger-outline'));
  }

  function card(id, name, desc, meta, badges, actions) {
    const title = group('gc-line', el('strong', name), ...badges);
    const header = group('gc-card-head', symbol(id), group('gc-title', title, el('small', meta)));
    const item = group('gc-plugin', header, note(desc), actions);
    item.dataset.plugin = id;
    return item;
  }

  function nativePlugin(cfg, def, configured, live) {
    const id = def.name;
    const name = displayName[id] || def.title;
    const resident = id === 'usage_metrics';
    const installed = resident || Boolean(configured);
    const managed = !resident && id !== 'audit_log' && id !== 'external' && (!configured || configured.managed);
    const enabled = resident || (configured?.enabled !== false && configured?.mode !== 'off');
    const running = runtime?.running;
    const ready = cfg.initialized && cfg.secrets_status?.master_key_configured;
    const flags = [];
    const instances = cfg.plugins.filter(item => item.type === id);
    const enabledCount = instances.filter(item => item.enabled !== false && item.mode !== 'off').length;
    if (!ready) flags.push(tag('需配置网关'));
    else if (resident) flags.push(tag('常驻'));
    else if (instances.length > 1 || id === 'external') flags.push(tag('已启用 ' + enabledCount + ' / ' + instances.length));
    else if (installed) flags.push(tag(enabled ? '已安装' : '已停用'));
    if (id === 'external' || instances.length > 1) flags.push(tag('详见运行流水线'));
    else if (cfg.pending_reload && (installed || live)) flags.push(tag('配置待应用', 'warn'));
    else if (ready && installed && runtime?.auth_error) flags.push(tag('网关需要认证', 'warn'));
    else if (ready && installed && typeof running !== 'boolean') flags.push(tag('运行状态未核实', 'warn'));
    else if (running && live) flags.push(tag(installed && enabled ? '运行中' : '仍在运行', installed && enabled ? 'good' : 'warn'));
    else if (ready && installed && enabled) flags.push(tag(running ? '未加载' : '待启动', running ? 'warn' : ''));
    const buttons = group('gc-actions');
    if (privateMode()) buttons.append(tag('演示只读'));
    else if (!ready) buttons.append(button('前往网关', () => openGateway('overview')));
    else if (resident) buttons.append(button('查看统计', () => openGateway('activity')));
    else if (!managed) buttons.append(tag('本机配置文件管理'));
    else if (!installed) buttons.append(button('安装', () => configure(id), 'primary'));
    else {
      buttons.append(button('设置', () => configure(id)));
      manage(buttons, cfg, 'plugin', id, name, enabled);
    }
    if (id === 'privacy_guard' && ready && installed && !privateMode()) {
      buttons.prepend(button('脱敏策略', () => openGateway('privacy')));
    }
    const meta = id === 'external' ? '本机插件' : 'Avalon · ' + id;
    return card(id, name, def.desc, meta, flags, buttons);
  }

  function preview(cfg, spec, source, manifest) {
    const old = cfg.extensions.items.find(item => item.id === spec.id && item.installed);
    if (old?.restricted) throw Error('同名清单已受限制，请先在已安装中核对并撤销或卸载。');
    if (manifest?.schema === 2) return permissions.preview(cfg, manifest, source);
    const action = old ? 'update' : 'install';
    const fields = [note(spec.description), note(source + ' · ' + spec.id + ' · ' +
      (old ? old.installed_version + ' → ' : '') + spec.version)];
    if (manifest) fields.unshift(tag('外部清单 · 未经审核，请核对发布者和每个地址', 'warn'));
    if (spec.providers.length) {
      fields.push(section('将添加到「供应商」的模板'));
      for (const p of spec.providers) fields.push(group('gc-destination', el('strong', p.name),
        el('code', p.base_url), note(p.protocols.map(k => protocols[k]).join(' / ') + (p.model ? ' · ' + p.model : ''))));
      fields.push(note('只保存模板。添加供应商时才需要密钥，已有路由不会被替换。'));
    } else if (spec.type === 'page') {
      fields.push(note('在「扩展」分组添加页面。只读取机主可见的协作概况，不调用模型或外部服务。'));
    } else fields.push(note('只在 Avalon 侧栏显示汇总信息。可随时停用或卸载。'));
    if (old && !old.enabled) fields.push(note('更新后仍然停用。'));
    modal((old ? '更新' : '安装') + ' · ' + spec.name, fields,
      old ? '确认更新' : '安装并启用', () => save(cfg,
        {kind: 'extension', action, id: spec.id, ...(manifest ? {manifest} : {})},
        (old ? '已更新' : '已安装') + spec.name + (spec.providers.length ? '。可前往供应商查看。' : '。')));
  }

  function extensionCard(cfg, ext) {
    const external = ext.source === 'local';
    const controls = group('gc-actions');
    const badges = [];
    if (external) badges.push(tag('未经审核', 'warn'));
    if (ext.unavailable) badges.push(tag('此版本不可用', 'warn'));
    else if (ext.restricted) badges.push(tag('已限制', 'warn'));
    else if (ext.update) badges.push(tag(ext.enabled ? '等待更新' : '已停用 · 请先更新', 'warn'));
    else if (ext.installed) badges.push(tag(ext.enabled ? '已启用' : '已停用', ext.enabled ? 'good' : ''));
    const source = external ? '外部清单' : 'Avalon';
    const label = ext.unavailable ? '历史扩展' : ext.types?.map(type => kinds[type]).join(' / ') || kinds[ext.type] || '扩展';
    if (privateMode()) controls.append(tag('演示只读'));
    else if (!ext.installed) controls.append(button('安装', () => preview(cfg, ext, source), 'primary'));
    else {
      if (ext.schema === 2) permissions.controls(cfg, ext, controls, badges);
      if (ext.update) controls.append(button('更新', () => preview(cfg, ext, source), 'primary'));
      if (ext.enabled && !ext.update && ext.providers.length && canUseGateway()) {
        controls.append(button('查看供应商', () => openGateway('providers', ext.name)));
      }
      if (ext.id === 'avalon.workspace' && installed(ext.id) && window.AvalonWorkspacePage) {
        controls.append(button('打开页面', () => setView('extension-workspace'), 'primary'));
      }
      if (canUseGateway() && ext.id === 'avalon.whale' && ext.enabled && !ext.update) controls.append(button('查看简报', whaleBrief));
      manage(controls, cfg, 'extension', ext.id, ext.name, ext.enabled, ext.restricted || ext.unavailable || (ext.update && !ext.enabled));
    }
    const meta = ext.restricted ? ext.id : source + ' · ' + label + ' · v' + (ext.installed_version || ext.version);
    return card(ext.id, ext.name, ext.description, meta, badges, controls);
  }


  function render() {
    if (!active()) return;
    const term = node('gw-plugin-search').value.trim();
    const privacy = privateMode();
    const cfg = currentConfig();
    const registry = node('gw-registry');
    const host = node('gw-plugin-list');
    const kindsBar = node('extension-kinds');
    const searchPublic = filter === 'discover' && !privacy && !kind && Boolean(catalog);
    registry.hidden = !searchPublic;
    node('gw-plugin-import').disabled = privacy || !catalog;
    const live = runtime?.plugins || [];
    const sig = JSON.stringify([rulesOpen, catalog?.revision, catalog?.items.map(x => [x.id, x.restricted, x.history_hidden]), catalog?.warning, catalogError, nativeError, native?.revision,
      native?.pending_reload, runtime?.running, runtime?.auth_error, live.map(p => [p?.name || p?.type || p, p?.mode]), term, filter, privacy, kind]);
    if (sig === fingerprint) return;
    fingerprint = sig;
    const contents = [];
    if (filter === 'installed' && catalog && !privacy) {
      contents.push(group('ep-row', note('外部清单的能力可逐项授权、撤销和复核。'),
        button('权限与使用记录', permissions.audit)));
    }
    if (catalogError) contents.push(note('插件目录暂不可用。' + catalogError));
    if (catalog?.warning) contents.push(note(catalog.warning));
    if (privacy) contents.push(note('隐私演示已开启。已隐藏导入的扩展和运行配置，暂不允许修改或联网。'));
    const fingerprintMatch = filter === 'builtin' && canUseGateway() && !privacy
      && matches(term, '模型指纹', '质量保护', '推理', 'fingerprint', '网关', '降智', '上下文');
    const showFingerprint = fingerprintMatch && (!kind || kind === 'middleware');
    const rows = (catalog?.items || []).filter(x => (filter !== 'builtin' || x.source === 'bundled') && (filter !== 'installed' || x.installed) &&
      (!privacy || x.source !== 'local') && matches(term, x.id, x.name, x.description, x.providers.map(p => p.name),
        (x.types || [x.type]).map(type => kinds[type]), x.id === 'avalon.whale' ? '桌宠 小鲸 大肥鱼 状态' : '',
        x.source === 'local' ? '本地 导入' : 'Avalon'));
    const names = new Set(live.filter(item => item && item.mode !== 'off')
      .map(item => typeof item === 'string' ? item : item.name || item.type));
    const rules = [...runtimeRules];
    if (cfg.plugins.some(p => p.type === 'external')) {
      rules.push({name:'external', title:'本机自定义规则', desc:'手动配置的规则仅在本机管理。到「用量与日志」查看运行状态。'});
    }
    const useRules = needsRules();
    const visibleRules = rulesOpen && native && !privacy ? rules.filter(r => matches(term, r.name, r.title, r.desc, displayName[r.name], '网关 规则') &&
      (filter !== 'installed' || (native?.initialized && (r.name === 'usage_metrics' || cfg.plugins.some(p => p.type === r.name))))) : [];
    const ruleKind = r => r.name === 'privacy_guard' ? 'privacy' : 'middleware';
    const tags = [...rows.flatMap(r => r.types || [r.type]), ...visibleRules.map(ruleKind)];
    if (fingerprintMatch) tags.push('middleware');
    const nextKinds = [];
    for (const [id, label] of Object.entries({'':'全部', ...kinds})) {
      const total = id ? tags.filter(t => t === id).length : rows.length + visibleRules.length + Number(fingerprintMatch);
      if (id && !total && kind !== id) continue;
      const pick = button(label, () => {
        const previouslyVisible = needsRules();
        kind = id;
        if (!needsRules()) ++events;
        else if (!previouslyVisible) loadRules().catch(handleError);
        feedback();
        clearRegistry();
        render();
        [...kindsBar.children].find(n => n.dataset.kind === id)?.focus({preventScroll: true});
      }, 'quiet ext-kind');
      pick.append(el('span', String(total)));
      pick.dataset.kind = id;
      pick.setAttribute('aria-pressed', String(kind === id));
      nextKinds.push(pick);
    }
    if (showsRules() && !privacy) {
      const toggle = button(rulesOpen ? '收起网关规则' : '查看网关规则', () => {
        rulesOpen = !rulesOpen;
        ++events;
        native = runtime = null;
        nativeError = '';
        if (kind === 'middleware' || kind === 'privacy') kind = '';
        render();
        node('extension-rule-toggle')?.focus({preventScroll: true});
        if (rulesOpen) loadRules().catch(handleError);
      }, 'quiet ext-kind');
      toggle.id = 'extension-rule-toggle';
      toggle.title = '按需读取模型请求规则和运行状态';
      toggle.setAttribute('aria-expanded', String(rulesOpen));
      nextKinds.push(toggle);
    }
    kindsBar.replaceChildren(...nextKinds);
    const listed = rows.filter(item => !kind || (item.types || [item.type]).includes(kind)).sort((a, b) =>
      Number(!!b.update) - Number(!!a.update) || Number(b.type === 'page') - Number(a.type === 'page'));
    if (listed.length || showFingerprint) {
      const title = filter === 'installed' ? '已安装的扩展' : filter === 'builtin' ? 'Avalon 内置扩展' : '工作台插件';
      const cards = listed.map(item => extensionCard(cfg, item));
      if (showFingerprint) cards.unshift(card('model_fingerprint', '模型指纹',
        '核对上游回报与推理参数，手动测试节点的上下文和能力。', 'Avalon · 网关内置', [tag('被动观测')],
        group('gc-actions', button('查看模型指纹', () => openGateway('fingerprint')))));
      contents.push(section(title), group('gc-cards', ...cards));
    }
    const enabledRules = visibleRules.filter(def => !kind || kind === ruleKind(def));
    if (showsRules() && !privacy && !rulesOpen) {
      contents.push(note('选择「查看网关规则」可管理请求限流、Agent 预算、隐私脱敏等规则。'));
    }
    if (useRules && !privacy && nativeError) contents.push(note(nativeError));
    else if (useRules && !privacy && !native) contents.push(note('正在核对本机请求规则…'));
    else if (enabledRules.length) {
      contents.push(section('模型请求规则'), group('gc-cards', ...enabledRules.map(def =>
        nativePlugin(cfg, def, cfg.plugins.find(p => p.type === def.name), names.has(def.name)))));
    }
    if (!showFingerprint && !listed.length && !enabledRules.length && (catalog || !catalogError) &&
        !(useRules && (nativeError || !native))) {
      contents.push(note(!catalog ? '正在读取扩展目录…' : term || kind ? '当前范围内没有匹配的插件。' :
        filter === 'installed' ? '还没有安装工作台插件。可前往「发现」选择。' : '此处暂时没有可用插件。'));
    }
    host.replaceChildren(...contents);
    if (importNext && (catalog || catalogError)) {
      importNext = false;
      if (catalog && !privacy && !ui.dialog) importFile();
    }
  }

  const sample = {schema: 1, id: 'local.my-studio', name: '我的工作站', version: '1.0.0',
    description: '在本机使用兼容 Chat 协议的模型。', providers: [
      {id: 'my-studio', name: '本地模型', base_url: 'http://127.0.0.1:1234/v1', protocols: ['chat']},
    ]};

  function importFile() {
    const cfg = currentConfig();
    if (!catalog || privateMode() || !active()) return;
    const file = input('manifest', '', 'file');
    file.accept = '.json,application/json';
    const help = el('details');
    help.append(el('summary', '查看清单示例'), el('pre', JSON.stringify(sample, null, 2)));
    const dlg = modal('导入扩展清单', [note('选择不超过 16 KiB 的 Avalon JSON 清单。格式 1 提供模板，格式 2 可逐项授权页面、组件和模板。请勿包含凭据或脚本。'),
      field('本地清单', file, true), help], '预览清单', async () => {
      const picked = file.files[0];
      if (!picked || picked.size > 16384) throw new Error('请选择不超过 16 KiB 的 JSON 清单。');
      let data;
      try { data = JSON.parse(await picked.text()); }
      catch { throw new Error('无法解析 JSON，请核对清单格式。'); }
      if (ui.dialog !== dlg) return;
      if (!window.AvalonExtensionPermissions.safeManifest(data)) {
        throw new Error('仅接受公开的扩展清单，请移除额外字段、凭据和 URL 参数。');
      }
      const validated = await api('/extensions/manifest', data);
      if (ui.dialog === dlg) preview(cfg, validated, '本地文件', validated);
    });
  }

  function registrySource() { return github ? 'github' : node('gw-registry-mirror').checked ? 'mirror' : 'npm'; }
  function registryName() { return github ? 'GitHub' : registrySource() === 'mirror' ? 'npmmirror 国内镜像' : 'npm 官方源'; }
  function clearRegistry() {
    queryId++;
    node('extension-mirror').hidden = github;
    for (const pick of node('extension-sources').querySelectorAll('button')) {
      pick.setAttribute('aria-pressed', String(pick.dataset.registry === (github ? 'github' : 'npm')));
    }
    node('gw-registry-results').replaceChildren();
    node('gw-registry-search').disabled = false;
    node('gw-registry-notice').textContent = '点击联网搜索才会将上方的公开关键词发送到' + registryName() +
      (github ? '。仅查找标有 magpie-plugin 的公开仓库，不下载或执行代码。' : '。只读取包信息，安装前需要检查 Avalon 清单。');
  }

  function repositoryCard(item, stamp) {
    if (!/^[a-zA-Z0-9][a-zA-Z0-9-]{0,38}\/[a-zA-Z0-9_.-]{1,100}$/.test(item.name) ||
        ['.', '..'].includes(item.name.split('/')[1])) return null;
    const badges = [tag('未经审核', 'warn')];
    if (item.archived) badges.push(tag('已归档'));
    const link = button('复制仓库地址', async () => {
      if (stamp !== queryId || privateMode()) return;
      try {
        await copyTextSafe('https://github.com/' + item.name);
        if (link.isConnected) link.textContent = '已复制地址';
      } catch {
        if (link.isConnected) link.replaceWith(el('code', 'github.com/' + item.name));
      }
    }, 'quiet ext-project');
    const meta = 'GitHub · ' + Number(item.stars || 0).toLocaleString('zh-CN') + ' 星 · 仅供参考';
    const entry = card('github', item.name, item.description || '未提供简介', meta, badges, group('gc-actions', link));
    addTranslation(entry, item, stamp);
    return entry;
  }

  function addTranslation(entry, item, stamp) {
    if (!item.description || !canUseGateway()) return;
    const text = entry.querySelector('.gc-note');
    let translated = '';
    const toggle = button('翻译简介', async () => {
      if (stamp !== queryId || privateMode()) return;
      if (translated) {
        const original = toggle.textContent === '查看原文';
        text.textContent = original ? item.description : translated;
        toggle.textContent = original ? '查看译文' : '查看原文';
        return;
      }
      const before = ui.version;
      const cfg = await editor().loadConfig(true);
      if (stamp !== queryId || before !== ui.version || ui.dialog || !active() || privateMode()) return;
      const routes = Object.entries(cfg?.routes || {}).filter(([, route]) => !route.paused && route.upstreams.length
        && route.upstreams.every(up => up.protocols.includes('chat')));
      if (!cfg?.running || cfg.pending_reload || !routes.length) {
        const reason = cfg?.pending_reload ? '请先应用网关中待生效的配置。' : '翻译需启动网关并启用至少一个原生 Chat 路由。';
        modal('已保留原文', [note(reason)], '查看供应商', () => openGateway('providers'));
        return;
      }
      const alias = select('translation_alias', routes.map(([name]) => [name, name]));
      const targets = note('');
      const describe = () => {
        targets.textContent = '路由中的模型 · ' + cfg.routes[alias.value].upstreams.map(u => u.model).join('、');
      };
      alias.addEventListener('change', describe);
      describe();
      modal('翻译为简体中文', [note(item.description), field('使用网关路由', alias, true), targets,
        note('确认后只将这条公开简介和翻译指令发送给所选路由。网关的重写及故障转移规则有效，可能产生费用。')],
      '确认翻译', async () => {
        if (stamp !== queryId || privateMode()) return;
        const result = await api('/extensions/translate', {
          confirm: true, description: item.description, revision: cfg.revision, alias: alias.value,
        });
        if (stamp !== queryId) return;
        translated = result.translation;
        text.textContent = translated;
        toggle.textContent = '查看原文';
      });
    });
    entry.querySelector('.gc-actions').prepend(toggle);
  }

  async function searchRegistry() {
    const notice = node('gw-registry-notice');
    const query = node('gw-plugin-search').value.trim();
    const source = registrySource();
    clearRegistry();
    if (!active() || privateMode() || filter !== 'discover' || !catalog || kind) return;
    if (!query) {
      notice.textContent = '请先在上方输入公开的插件名称。';
      node('gw-plugin-search').focus();
      return;
    }
    const stamp = queryId;
    const search = node('gw-registry-search');
    search.disabled = true;
    notice.textContent = '正在查询' + registryName() + '…';
    try {
      const {items} = await api('/extensions/discover', {query, source});
      if (stamp !== queryId) return;
      notice.textContent = registryName() + ' · ' + items.length + ' 条结果。' + (github
        ? '这些仓库面向 Magpie，Avalon 仅展示项目信息。' : '第三方包由各自作者发布，兼容性需要单独检查。');
      const results = group('gc-cards');
      for (const item of items) {
        if (source === 'github') {
          const repo = repositoryCard(item, stamp);
          if (repo) results.append(repo);
          continue;
        }
        const details = note('');
        const check = button('检查兼容性', async () => {
          if (stamp !== queryId) return;
          const before = ui.version;
          details.textContent = '正在检查清单…';
          try {
            const {manifest} = await api('/extensions/discover', {source, name: item.name, version: item.version});
            if (stamp !== queryId) return;
            if (before !== ui.version || ui.dialog || !active() || !catalog || document.querySelector('dialog[open]')) {
              details.textContent = '此包包含清单。需要预览时请重新检查。';
              return;
            }
          details.textContent = '找到可预览的 Avalon 扩展清单。';
            preview(currentConfig(), manifest, registryName() + ' · ' + item.name, manifest);
          } catch (err) {
            if (stamp === queryId) details.textContent = err.message;
          }
        });
        const entry = card('npm', item.name, item.description || '未提供简介',
          (item.publisher || '未署名') + ' · v' + item.version, [tag('未经审核', 'warn')], group('gc-actions', check));
        addTranslation(entry, item, stamp);
        entry.append(details);
        results.append(entry);
      }
      node('gw-registry-results').replaceChildren(results);
    } catch (err) {
      if (stamp === queryId) notice.textContent = err.message;
    } finally { if (stamp === queryId) search.disabled = false; }
  }

  async function whaleBrief() {
    if (!active() || privateMode() || !installed('avalon.whale')) return;
    const stamp = epoch, before = ui.version;
    const status = await api('/gateway/status');
    if (stamp !== epoch || before !== ui.version || ui.dialog || !active() || privateMode() || !installed('avalon.whale')) return;
    const cooling = Object.values(status.routes || {}).flatMap(r => r.upstreams || []).filter(item => item.cooldown_remaining > 0).length;
    const live = status.running && !status.auth_error;
    const num = value => Number(value || 0).toLocaleString('zh-CN');
    const label = status.auth_error ? '网关需要重新认证' : !status.running ? '网关连接不可用'
      : cooling ? num(cooling) + ' 个节点冷却中' : '网关在线';
    const fields = [group('gc-brief', symbol('avalon.whale'), group('gc-title', el('strong', label),
      note(live ? '本次打开简报时的网关统计' : '暂时无法读取实时用量，可前往总览检查。')))];
    if (live) {
      const usage = status.usage_summary || {};
      const stat = (name, count) => group('gc-stat', note(name), el('strong', num(count)));
      fields.push(group('gc-stats', stat('请求次数', usage.total_requests), stat('故障转移', status.failovers),
        stat('输入 Token', usage.prompt_tokens), stat('输出 Token', usage.completion_tokens)));
    }
    const limits = window.avalonAllowances?.getSnapshot?.();
    if (limits?.detected) {
      fields.push(note('最近一次额度检查覆盖 ' + num(limits.detected) + ' 项订阅，预警 ' +
        num(limits.warningCount) + ' 项，紧急 ' + num(limits.criticalCount) + ' 项。'));
    }
    modal('大肥鱼 · 网关简报', fields, '查看路由', () => openGateway('overview'));
  }

  function updateWhale() {
    const enabled = !privateMode() && installed('avalon.whale') && !!canUseGateway();
    const status = gateway()?.getSnapshot?.();
    const cooling = gateway()?.countCooling?.() || 0;
    const btn = node('gw-whale');
    if (!btn) return;
    btn.hidden = !enabled;
    if (!enabled) { btn.replaceChildren(); return; }
    const label = !status ? '查看网关状态' : status.auth_error ? '网关需要认证' : !status.running ? '网关连接不可用' : cooling ? cooling + ' 个节点冷却中'
      : '网关在线 · ' + Number(status.usage_summary?.total_requests || 0).toLocaleString('zh-CN') + ' 次请求';
    btn.title = '大肥鱼 · ' + label + '，查看路由状态';
    btn.setAttribute('aria-label', btn.title);
    btn.onclick = () => openGateway('overview');
    if (btn.textContent !== label) btn.replaceChildren(symbol('avalon.whale'), el('span', label));
  }

  function bind() {
    if (bound) return;
    bound = true;
    node('gw-plugin-import').addEventListener('click', importFile);
    node('gw-plugin-search').addEventListener('input', () => { clearRegistry(); feedback(); render(); });
    for (const b of node('gw-plugin-filters').querySelectorAll('button')) {
      b.addEventListener('click', () => open(b.dataset.filter));
    }
    for (const b of node('extension-shortcuts').querySelectorAll('button')) {
      b.addEventListener('click', () => open(b.dataset.extensionTab));
    }
    node('gw-registry-search').addEventListener('click', searchRegistry);
    for (const pick of node('extension-sources').querySelectorAll('button')) {
      pick.addEventListener('click', () => {
        if (github === (pick.dataset.registry === 'github')) return;
        github = pick.dataset.registry === 'github';
        clearRegistry();
      });
    }
    node('gw-registry-mirror').addEventListener('change', clearRegistry);
    node('extensions-refresh').addEventListener('click', () => { feedback(); refresh().catch(handleError); });
    node('extensions-privacy').addEventListener('click', () => {
      if (!writing) window.AvalonCatalogUI.setPrivacy(!privateMode());
    });
    clearRegistry();
  }

  function open(tab = '', options = {}) {
    if (!allowed() || writing) return;
    bind();
    leave();
    filter = Object.hasOwn(tabs, tab) ? tab : catalog?.items.some(x => x.update) ? 'installed' : 'discover';
    initialized = true;
    kind = Object.hasOwn(kinds, options.kind) ? options.kind : '';
    rulesOpen = filter !== 'discover' && (options.rules === true || kind === 'middleware' || kind === 'privacy');
    importNext = Boolean(options.importFile);
    permissions.request(options.pageId);
    node('gw-plugin-search').value = options.search || '';
    feedback();
    setView('extensions');
  }

  function prepare() {
    bind();
    if (!initialized) {
      const requested = new URL(location.href).searchParams.get('extensionTab');
      filter = Object.hasOwn(tabs, requested) ? requested : catalog?.items.some(x => x.update) ? 'installed' : 'discover';
      if (filter === 'installed') permissions.request(new URL(location.href).searchParams.get('extensionId'));
      initialized = true;
    }
    syncNavigation();
    render();
  }

  function leave() {
    permissions.leave();
    ++epoch;
    ++events;
    rulesOpen = false;
    if (kind === 'middleware' || kind === 'privacy') kind = '';
    close();
    writing = false;
    importNext = false;
    fingerprint = '';
    native = runtime = null;
    nativeError = '';
    if (bound) clearRegistry();
    node('gw-plugin-list').replaceChildren();
    node('extension-kinds').replaceChildren();
    node('extension-shortcuts').hidden = true;
    node('extensions-nav').setAttribute('aria-expanded', 'false');
  }

  function reset() {
    ++session;
    syncPending = false;
    github = false;
    ++reads;
    leave();
    permissions.reset();
    initialized = false;
    catalog = null;
    catalogError = '';
    filter = 'discover';
    kind = '';
    node('gw-plugin-search').value = '';
    node('gw-registry-mirror').checked = false;
    feedback();
    node('gw-whale').hidden = true;
    node('gw-whale').replaceChildren();
    node('workspace-extension-nav').hidden = true;
    node('extensions-nav').hidden = true;
    node('nav-group-extensions').hidden = true;
    window.AvalonWorkspacePage?.reset();
  }

  window.addEventListener('avalon:catalog-privacy', () => {
    permissions.reset();
    ++epoch;
    ++events;
    rulesOpen = false;
    if (kind === 'middleware' || kind === 'privacy') kind = '';
    writing = false;
    close();
    clearRegistry();
    native = runtime = null;
    nativeError = fingerprint = '';
    node('gw-plugin-search').value = '';
    node('gw-plugin-list').replaceChildren();
    node('extension-kinds').replaceChildren();
    feedback();
    syncNavigation();
    if (active()) { render(); refresh().catch(handleError); }
    if (!node('workspace-extension-view').hidden) {
      window.AvalonWorkspacePage?.reset();
      refreshWorkspace(generation).catch(handleError);
    }
  });

  window.AvalonExtensions = Object.freeze({
    allowed, open, prepare, refresh, refreshWorkspace, syncNavigation, updateWhale, installed, leave, reset,
    prime: loadDirectory, current: () => filter,
    sync() {
      if (writing) syncPending = true;
      else if (allowed()) loadDirectory().catch(handleError);
    },
    rulesChanged() {
      if (writing) syncPending = true;
      else if (active()) loadRules().catch(handleError);
    },
  });
})();
