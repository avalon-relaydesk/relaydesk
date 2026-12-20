'use strict';

/* Provider connections use the gateway editor; the extension center owns template installation. */
(() => {
  const editor = () => window.AvalonGatewayEditor;
  const gateway = () => window.avalonGateway;
  const {node, el, group, note, tag, section, field, select, input, matches, protocols, symbol} = window.AvalonCatalogUI;
  const ui = window.AvalonCatalogUI.create(feedback);
  const {button, modal, close} = ui;
  const presets = [
    {id: 'openai', name: 'OpenAI', base_url: 'https://api.openai.com/v1', protocols: ['chat', 'responses']},
    {id: 'anthropic', name: 'Anthropic', base_url: 'https://api.anthropic.com/v1', protocols: ['messages']},
    {id: 'gemini', name: 'Google Gemini', base_url: 'https://generativelanguage.googleapis.com/v1beta', protocols: ['gemini']},
    {id: 'qwen', name: '通义千问 · 北京', base_url: 'https://dashscope.aliyuncs.com/compatible-mode/v1', protocols: ['chat'], terms: '阿里云 百炼 Qwen'},
    {id: 'kimi', name: 'Kimi · 国内', base_url: 'https://api.moonshot.cn/v1', protocols: ['chat'], terms: '月之暗面'},
    {id: 'xai', name: 'xAI', base_url: 'https://api.x.ai/v1', protocols: ['responses'], terms: 'Grok'},
    {id: 'ollama', name: 'Ollama', base_url: 'http://127.0.0.1:11434/v1', protocols: ['chat'], local: true},
    {id: 'vllm', name: 'vLLM', base_url: 'http://127.0.0.1:8000/v1', protocols: ['chat'], local: true},
    {id: 'llama-cpp', name: 'llama.cpp', base_url: 'http://127.0.0.1:8080/v1', protocols: ['chat'], local: true},
  ];
  // Help destinations belong to this app. Neither a display name, plugin
  // manifest nor a URL prefix match may choose where the user gets a key.
  const guides = Object.freeze({
    openai: 'https://help.openai.com/en/articles/4936850-where-do-i-find-my-openai-api-key',
    anthropic: 'https://platform.claude.com/docs/en/get-api-key',
    gemini: 'https://aistudio.google.com/docs/api-key',
    qwen: 'https://help.aliyun.com/zh/model-studio/get-api-key',
    kimi: 'https://platform.kimi.com/docs/get-api-key',
    xai: 'https://docs.grok.com/developers/quickstart',
    deepseek: 'https://api-docs.deepseek.com/zh-cn/',
  });
  const issuers = new Map(presets.filter(p => !p['local'] && guides[p.id])
    .map(p => [p.base_url, {name:p.name, url:guides[p.id]}]));
  for (const endpoint of ['https://api.deepseek.com','https://api.deepseek.com/v1']) {
    issuers.set(endpoint, {name:'DeepSeek',url:guides.deepseek});
  }

  function keyGuide(address) {
    const box = el('details', '', 'gc-key-guide');
    box.id = 'gw-key-guide';
    function update() {
      box.open = false;
      box.replaceChildren();
      const target = address.value.trim().replace(/\/+$/, '');
      const issuer = issuers.get(target);
      box.hidden = !issuer || view.privacyDemo === true;
      if (box.hidden) return;
      const host = new URL(issuer.url).hostname;
      const summary = el('summary', '获取 API Key · ' + issuer.name + ' 官方说明');
      const help = note('请核对目标网站。复制或打开帮助页时只使用下方公开地址。');
      const dest = el('code', issuer.url);
      const status = note('');
      status.setAttribute('role', 'status');
      const valid = () => box.open && summary.isConnected && !view.privacyDemo &&
        address.value.trim().replace(/\/+$/, '') === target;
      const copy = button('复制官方地址', async () => {
        if (!valid()) return;
        try {
          await copyTextSafe(issuer.url);
          if (valid()) status.textContent = '已复制，可在浏览器打开 ' + host + '。';
        } catch { if (valid()) status.textContent = '请手动选择并复制上方地址。'; }
      });
      const actions = group('gc-bar', copy);
      if (!window.__TAURI__ && !window.__AVALON_NATIVE__) {
        const visit = el('a', '访问 ' + host + ' ↗');
        visit.href = issuer.url;
        visit.target = '_blank';
        visit.rel = 'noopener noreferrer';
        visit.referrerPolicy = 'no-referrer';
        visit.addEventListener('click', event => { if (!valid()) event.preventDefault(); });
        actions.append(visit);
      } else help.textContent = '请核对目标网站，复制后在浏览器打开官方说明。';
      box.append(summary, help, dest, actions, status);
    }
    address.addEventListener('input', update);
    update();
    return box;
  }
  let view = {};
  let bound = false;
  let session = 0;
  let lastRender = '';

  function currentTab() { return node('gw-panel-' + view.activeTab); }
  function feedback(text = '', warning = false) {
    const p = currentTab()?.querySelector('.gc-feedback');
    if (!p) return;
    p.textContent = text;
    p.classList.toggle('gc-warn', warning);
  }

  async function save(cfg, change, message) {
    const started = session;
    const form = ui.dialog;
    const fromTab = view.activeTab;
    const result = await editor().saveConfig(cfg.revision, {change});
    if (started !== session) return;
    if (form && form === ui.dialog) close();
    if (change.kind === 'route' && form) node('gw-provider-search').value = '';
    const warning = result.reload_error || (result.restart_required && '需要重启网关后生效');
    const suffix = warning ? '。' + warning
      : result.reloaded ? '，已热重载。' : '，启动网关后生效。';
    if (fromTab === view.activeTab && !view.privacyDemo) feedback(message + suffix, Boolean(warning));
    lastRender = '';
    await gateway().refresh(generation, {reloadError: result.reload_error});
    if (session === started && fromTab === view.activeTab && form && !ui.dialog) {
      currentTab()?.querySelector('.gc-feedback')?.scrollIntoView({block: 'nearest'});
    }
  }

  function prepared(doNext) {
    const cfg = editor().getCachedConfig();
    if (!cfg) throw new Error('无法读取配置，请刷新。');
    if (cfg.initialized && cfg.secrets_status?.master_key_configured) return doNext(cfg);
    const started = session;
    modal('准备本机网关', [
      note('首次配置会生成独立的网关主密钥，采用本机默认路由和隐私脱敏。此步骤不会启动服务或联系供应商。'),
    ], '初始化并继续', async () => {
      const result = await api('/gateway/init', {auto_start: false});
      if (session !== started) return;
      close();
      const next = async () => {
        if (session !== started) return;
        await gateway().refresh(generation);
        if (session !== started) return;
        const latest = editor().getCachedConfig();
        if (latest?.initialized) doNext(latest);
        else feedback('本机网关初始化完成，请刷新后继续添加。', true);
      };
      if (!result.master_key) return next();
      editor().showOneTimeSecretDialog({title: '请保存网关主密钥', secret: result.master_key,
        label: '本机网关密钥，仅显示一次', hint: '关闭后继续配置。请勿将此密钥填入供应商 API Key。'});
      node('gw-secret-dialog').addEventListener('close', () => next().catch(err => feedback(err.message, true)), {once: true});
    });
  }

  function pasteConnection(event, address, password) {
    const text = event.clipboardData?.getData('text/plain')?.trim() || '';
    if (!text) return;
    let url, token;
    if (text.startsWith('{')) {
      event.preventDefault();
      let data;
      try { data = JSON.parse(text); } catch { return '无法读取粘贴的 JSON，请分别填写接口地址和密钥。'; }
      url = data?.base_url;
      token = data?.api_key;
    } else if (/^https?:\/\//i.test(text)) {
      const pieces = text.split(/\s+/);
      if (pieces.length === 1 && address && !/[?#@]/.test(text)) return;
      event.preventDefault();
      if (pieces.length > 2) return '仅支持接口前缀和密钥两个值，请用空格或换行分隔。';
      [url, token] = pieces;
    } else if (/^(?:sk-|av[mk]_|bearer\s|gh[pousr]_|AIza|npm_)/i.test(text)) {
      event.preventDefault();
      return '请只在「自定义供应商」的 API Key 栏中填写密钥。';
    } else return;
    if (view.privacyDemo) return '隐私演示期间不能导入连接。';
    try {
      const parsed = new URL(url);
      if (typeof url !== 'string' || !['https:', 'http:'].includes(parsed.protocol) ||
          parsed.username || parsed.password || /[\\?#\s]/.test(url) || url.length > 1024) throw new Error();
      if (token != null && (typeof token !== 'string' || token.length > 4096 || /\s/.test(token))) throw new Error();
    } catch { return '请粘贴不含凭据和查询参数的接口前缀，密钥单独一行。'; }
    if (address) {
      if (password.disabled) return '请先取消「移除原有密钥」。';
      if (url !== address.value) password.value = '';
      address.value = url;
      address.dispatchEvent(new Event('input'));
      if (token) password.value = token;
      return;
    }
    const preset = presets.find(p => p.base_url === url.replace(/\/+$/, ''));
    providerForm(preset || {base_url: url});
    const field = ui.dialog?.querySelector('input[name="api_key"]');
    if (token && field) field.value = token;
    if (token && !field) return '初始化后请重新填写 API Key，本次粘贴的密钥未保留。';
  }

  function providerForm(preset = {}, alias = '', revision) {
    prepared(cfg => {
      if (cfg.route_readonly_reason) throw new Error(cfg.route_readonly_reason);
      const edit = Boolean(alias);
      if (edit && (cfg.revision !== revision || cfg.routes[alias]?.upstreams?.length !== 1)) {
        throw new Error('这条路由刚刚发生变化，请刷新后再编辑。');
      }
      const name = input('provider_name', preset.name, 'text', '例如 本地工作站');
      const address = input('base_url', preset.base_url, 'url', 'https://api.example.com/v1');
      const key = input('api_key', '', 'password', preset.has_api_key ? '留空保留当前密钥' : '远端接口须填写，回环地址可留空');
      key.maxLength = 4096;
      const model = input('model', preset.model, 'text', '供应商提供的精确模型 ID');
      const route = input('alias', alias || preset.id, 'text', '如 team-chat');
      route.readOnly = edit;
      route.maxLength = model.maxLength = 160;
      name.maxLength = 80;
      address.maxLength = 1024;
      const context = input('context_window', preset.context_window, 'number', '按需填写');
      const options = el('fieldset', '', 'gc-protocols');
      options.append(el('legend', '上游原生协议'));
      const choices = Object.entries(protocols).map(([value, label]) => {
        const box = input('protocol', value, 'checkbox');
        box.checked = (preset.protocols || ['chat']).includes(value);
        const wrap = el('label', '', 'confirm-line');
        wrap.append(box, label);
        options.append(wrap);
        return box;
      });
      const forget = input('clear_api_key', 'yes', 'checkbox');
      const clear = el('label', '', 'confirm-line');
      clear.append(forget, '移除原有密钥，仅适用于无需密钥的本地服务');
      clear.hidden = !preset.has_api_key;
      forget.onchange = () => { key.value = ''; key.disabled = forget.checked; };
      const preview = note('');
      address.addEventListener('paste', event => {
        const error = pasteConnection(event, address, key);
        if (error) preview.textContent = error;
      });
      let lastTarget = address.value.trim().replace(/\/+$/, '');
      const showAddress = () => {
        const target = address.value.trim().replace(/\/+$/, '');
        const changed = target !== lastTarget && Boolean(key.value);
        if (changed) key.value = '';
        lastTarget = target;
        try {
          const url = new URL(address.value);
          if (!['https:', 'http:'].includes(url.protocol) || url.username || url.password || url.search || url.hash) throw new Error();
          const renew = changed || (preset.has_api_key && target !== preset.base_url);
          preview.textContent = '调用目标 ' + url.host + (renew ? '。地址已变化，请重新填写密钥。' : '');
        } catch { preview.textContent = '请填 API 前缀，勿粘贴完整请求路径或带密钥的 URL。'; }
      };
      address.addEventListener('input', showAddress);
      showAddress();
      const body = [
        group('gc-pair', field('供应商名称', name, true), field('路由别名', route, true)),
        field('接口地址 · Base URL', address, true), preview, field('API Key', key), keyGuide(address), clear,
        group('gc-pair', field('模型 ID', model, true), field('上下文窗口 · Token', context)), options,
        note('Agent 通过路由别名访问此模型。' + (cfg.auto_pools ? '同一模型的多个已启用路由可能进入自动聚合池。' : '') +
          '保存不会向上游发送测试消息。'),
      ];
      if (preset.imported) body.unshift(tag('外部模板，请核对实际调用目标后再填入密钥。', 'warn'));
      modal(edit ? '编辑供应商' : '自定义供应商', body, edit ? '保存更改' : '添加供应商', async () => {
        const target = route.value.trim();
        if (!edit && Object.hasOwn(cfg.routes, target)) throw new Error('这个路由别名已存在，请另取一个。');
        const proto = choices.filter(n => n.checked).map(n => n.value);
        if (!proto.length) throw new Error('请至少选择一种原生协议。');
        const endpoint = address.value.trim().replace(/\/+$/, '');
        if (/\/(chat\/completions|responses|messages|generateContent|models)$/i.test(endpoint)) {
          throw new Error('请填写接口前缀，例如 https://api.example.com/v1。');
        }
        const up = {name: name.value.trim(), model: model.value.trim(), base_url: endpoint, protocols: proto,
          context_window: context.value ? context.valueAsNumber : null};
        if (edit) up.source_index = 0;
        else if (preset.id && !preset.imported) up.provider = preset.id;
        if (key.value.trim()) up.api_key = key.value.trim();
        if (forget.checked) up.clear_api_key = true;
        await save(cfg, {kind: 'route', action: edit ? 'update' : 'create', alias: target,
          ...(!edit && preset.template_revision ? {template_revision: preset.template_revision} : {}),
          route: {upstreams: [up]}}, edit ? '已保存供应商' : '已添加供应商');
      });
    });
  }

  function providerRow(cfg, alias, route, up) {
    const live = Object.hasOwn(view.status.routes, alias) ? view.status.routes[alias] : null;
    const title = el('strong', view.maskValue('upstream', up.name));
    const paused = Boolean(route.paused);
    const status = cfg.pending_reload ? '配置待应用' : !view.status.running ? (paused ? '已暂停' : '待启动')
      : !live || !!live.paused !== paused ? '待生效' : paused ? '已暂停' : '已加载';
    const badge = tag(status, status === '已加载' ? 'good' : '');
    const name = group('gc-line', title, badge);
    const detail = note(view.maskValue('model', up.model) + '  →  ' + view.maskValue('alias', alias));
    const destination = note((view.privacyDemo ? '地址已隐藏' : up.base_url || '未解析到地址') +
      '  ·  ' + (up.has_api_key ? '密钥已配置' : '无密钥') + '  ·  ' + up.protocols.map(p => protocols[p]).join(' / '));
    const controls = group('gc-actions');
    if (!view.privacyDemo) {
      controls.append(button('测试路由', () => editor().openTestDialog(view.status, alias, up.protocols[0])),
        button('模型指纹', () => gateway().openTab('fingerprint', {alias, index: route.upstreams.indexOf(up), model:up.model, protocols:up.protocols})),
        button('接入', () => gateway().openTab('connect', alias)));
      if (!cfg.route_readonly_reason) {
        if (route.upstreams.length > 1) {
          controls.append(button('管理路由池', () => editor().openRouteEditor(alias)));
        } else {
          controls.append(button('编辑', () => providerForm(up, alias, cfg.revision)),
            button(paused ? '恢复' : '暂停', () => save(cfg, {kind: 'route', alias, action: paused ? 'resume' : 'pause'},
              paused ? '已恢复路由' : '已暂停路由')),
            button('删除', () => modal('删除供应商连接', [
              note('将删除路由「' + alias + '」和该连接独享的托管凭据。依赖此别名的客户端将无法继续调用。'),
            ], '确认删除', () => save(cfg, {kind: 'route', alias, action: 'delete'}, '已删除路由'), true), 'danger-outline'));
        }
      }
    }
    const row = group('gc-provider', symbol(up.provider), group('gc-title', name, detail, destination), controls);
    row.dataset.alias = view.privacyDemo ? '' : alias;
    return row;
  }

  function renderProviders(cfg) {
    const host = node('gw-provider-list');
    const term = node('gw-provider-search').value.trim();
    const rows = [];
    for (const [alias, route] of Object.entries(cfg.routes)) {
      for (const up of route.upstreams) {
        if (!term || (!view.privacyDemo && matches(term, alias, up.name, up.model, up.base_url, up.provider, up.protocols))) {
          rows.push(providerRow(cfg, alias, route, up));
        }
      }
    }
    const content = [];
    if (cfg.route_readonly_reason) content.push(note(cfg.route_readonly_reason));
    if (rows.length) content.push(section('已添加 · ' + rows.length), group('gc-provider-rows', ...rows));
    else if (!term) content.push(note('选择下方模板，或点击「＋ 自定义供应商」配置第一个模型。'));
    const groups = [['官方 API', presets.filter(p => !p['local'])], ['本地推理', presets.filter(p => p['local'])]];
    const fromPlugins = (cfg.extensions?.items || []).filter(x => x.enabled && !x.update && (!view.privacyDemo || x.source !== 'local')).flatMap(x => x.providers.map(p =>
      ({...p, imported: x.source === 'local', source: x.name, template_revision: x.template_revision})));
    groups.push(['来自插件', fromPlugins]);
    let results = rows.length;
    for (const [label, choices] of groups) {
      const items = choices.filter(p => matches(term, p.name, p.id, p.terms, p.source, p.model, p.base_url, p.protocols));
      if (!items.length) continue;
      const list = group('gc-presets');
      for (const p of items) {
        const act = button('', () => providerForm(p), 'gc-preset');
        act.disabled = Boolean(cfg.route_readonly_reason) || view.privacyDemo;
        act.title = p.base_url;
        const destination = p.imported ? '外部模板 · ' + p.base_url : new URL(p.base_url).host;
        const caption = note(destination);
        if (!p.imported) caption.classList.add('gc-known-host');
        act.append(symbol(p.imported ? '' : p.id), group('gc-title', el('strong', p.name),
          caption), el('span', '+', 'gc-add'));
        list.append(act);
      }
      results += items.length;
      content.push(section(label), list);
    }
    const related = term && (cfg.extensions?.items || []).find(ext => (!ext.enabled || ext.update) &&
      (!view.privacyDemo || ext.source !== 'local') && ext.providers.some(p =>
        matches(term, ext.name, p.name, p.id, p.model, p.base_url)));
    if (!results && !related) content.push(note('未找到匹配的供应商。可以自定义接口或到插件中查找模板。'));
    const action = related && (related.update ? '更新' : related.installed ? '启用' : '安装');
    if (window.AvalonExtensions?.allowed() && !view.privacyDemo) {
      content.push(button(related ? '在插件中' + action + '「' + related.name + '」模板' : '在插件中发现更多供应商',
        () => window.AvalonExtensions.open('discover', {search: related?.name || '', kind: 'provider'}), 'quiet gc-jump'));
    }
    const allowances = node('allowances-nav');
    if (!view.privacyDemo && allowances && !allowances.hidden &&
        matches(term, '订阅 额度 用量 Codex Claude Gemini ChatGPT Antigravity')) {
      content.push(section('本机订阅'), group('gc-provider', symbol('usage_metrics'),
        group('gc-title', el('strong', '订阅额度'), note('查看本机客户端的用量和预警。连接模型需要单独的 API 授权。')),
        button('查看额度', () => allowances.click())));
    }
    host.replaceChildren(...content);
  }

  function bind() {
    if (bound) return;
    bound = true;
    node('gw-provider-search').addEventListener('paste', event => {
      try { feedback(pasteConnection(event) || ''); }
      catch (err) { feedback(err.message, true); }
    });
    node('gw-provider-search').addEventListener('input', () => { feedback(); render(view); });
    node('gw-provider-import').addEventListener('click', () => {
      if (!view.privacyDemo) window.AvalonExtensions?.open('discover', {importFile: true, kind: 'provider'});
    });
  }

  function clear() {
    session++;
    close();
    lastRender = '';
    node('gw-provider-search').value = '';
    node('gw-provider-list').replaceChildren();
    node('gw-panel-providers').querySelector('.gc-feedback').textContent = '';
  }

  function render(next) {
    bind();
    if (!view.privacyDemo && next.privacyDemo) clear();
    view = next;
    if (view.activeTab !== 'providers') { lastRender = ''; return; }
    const cfg = view.config;
    const add = node('gw-provider-import');
    add.hidden = !window.AvalonExtensions?.allowed();
    add.disabled = view.privacyDemo;
    if (!cfg) {
      lastRender = '';
      node('gw-provider-list').replaceChildren(note('正在读取供应商配置。如果长时间没有响应，请刷新或检查网关状态。'));
      return;
    }
    const live = Object.entries(next.status.routes).map(([k,v]) => [k, v.paused]);
    const signature = JSON.stringify([cfg.revision, cfg.extensions?.revision, cfg.extensions?.items?.map(x => x.id), node('gw-provider-search').value,
      next.privacyDemo, next.status.running, cfg.pending_reload, live]);
    if (signature !== lastRender) renderProviders(cfg);
    lastRender = signature;
  }

  window.AvalonGatewayCatalog = {
    render, addProvider: () => providerForm(),
    leave() { session++; close(); lastRender = ''; },
    reset() { clear(); view = {}; },
  };
})();
