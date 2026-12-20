'use strict';

// No poll, persisted browser state, remote link, or automatic endpoint check.
(() => {
  const labels = {
    ok: '检查通过', denied: '无权限，请核对服务授权', missing_token: '未配置专属环境变量',
    expired: '地址或会话已失效', blocked: '地址或重定向被拒绝', invalid: '协议或工具列表不兼容',
    timeout: '检查超时', offline: '连接失败，请检查服务与证书',
  };
  const clients = {codex: 'Codex', cursor: 'Cursor'};
  const note = text => el('p', text, 'muted');
  const actions = () => el('div', '', 'data-actions');

  function mount(host, {api, active}) {
    const root = '/external-mcp';
    const head = el('div', '', 'gw-pool-head');
    const status = el('p', '', 'data-status');
    status.setAttribute('role', 'status');
    const body = el('div');
    const add = button('添加外部 MCP', () => edit(), 'primary');
    add.id = 'external-mcp-add';
    add.disabled = true;
    head.append(el('h2', '外部 MCP'), add);
    host.replaceChildren(head, note('仅登记已运行的服务。手动检查会读取工具名称，不运行工具。'), status, body);
    let snapshot = null, busy = false;

    function message(text, error = false) {
      status.textContent = text;
      status.classList.toggle('error', error);
    }

    async function request(path, data, text, done, method) {
      if (busy || !active()) return;
      busy = body.inert = add.disabled = true;
      message(text);
      try {
        const result = await api(root + path, data, method);
        if (active()) done(result);
      } catch (err) {
        if (!active()) return;
        if (err.status === 401 || err.status === 403) {
          snapshot = null;
          body.replaceChildren();
          if (err.status === 401) report(err);
        }
        const msg = [400, 403, 404, 409, 429].includes(err.status)
          ? err.message : '操作结果暂时无法确认，请刷新实例列表后再试。';
        message(msg, true);
      } finally {
        busy = body.inert = false;
        add.disabled = !snapshot || snapshot.items.length >= snapshot.limit;
      }
    }

    function list(data, feedback = '') {
      snapshot = data;
      add.hidden = false;
      message(feedback);
      body.replaceChildren(...data.items.map(card));
      if (!data.items.length) body.append(note('还没有外部实例。添加 Streamable HTTP 地址后，即可单独检查和接入。'));
    }

    function cancel() {
      list(snapshot);
      add.focus({preventScroll: true});
    }

    function change(data, feedback) {
      request('', {revision: snapshot.revision, ...data}, '正在保存…', result => list(result, feedback), 'PUT');
    }

    function edit(item) {
      if (!snapshot || busy) return;
      const form = el('form', '', 'mcp-form');
      const nameLabel = el('label', '实例名称', 'gc-field');
      const name = el('input');
      name.id = 'external-mcp-name';
      name.required = true;
      name.maxLength = 48;
      name.autocomplete = 'off';
      name.placeholder = '例如 项目文档';
      name.value = item?.name || '';
      nameLabel.append(name);
      const urlLabel = el('label', 'Streamable HTTP 地址', 'gc-field');
      const url = el('input');
      url.id = 'external-mcp-url';
      url.type = 'url';
      url.required = true;
      url.maxLength = 384;
      url.spellcheck = false;
      url.autocomplete = 'off';
      url.placeholder = 'https://tools.example.com/mcp';
      url.value = item?.url || '';
      urlLabel.append(url);
      const authLabel = el('label');
      const auth = el('input');
      auth.type = 'checkbox';
      auth.id = 'external-mcp-auth';
      auth.checked = !!item?.auth;
      url.readOnly = auth.disabled = !!item?.clients.length;
      authLabel.append(auth, ' 使用专属 Bearer 环境变量（仅公网 HTTPS 与 Codex）');
      const hint = note('仅支持公网 HTTPS 443 或本机 127.0.0.1 / [::1] 高端口的 HTTP 地址。路径以 /mcp 结尾，勿粘贴密钥、查询参数或命令。');
      const warning = note('');
      const update = () => {
        warning.textContent = auth.disabled ? '如需修改地址或身份，请先撤销客户端接入。'
          : auth.checked ? '保存后显示变量名。更换地址会生成新的变量名，不沿用现有令牌。' : '';
      };
      auth.onchange = update;
      update();
      url.addEventListener('paste', event => {
        const pasted = event.clipboardData?.getData('text') || '';
        if (/[?#@%]|\b(?:bearer\s+|sk-|avk_|ghp_|github_pat_)/i.test(pasted)) {
          event.preventDefault();
          message('已拒绝可能带有凭据的内容，请粘贴干净的服务地址。', true);
        }
      });
      const buttons = actions();
      const save = el('button', item ? '保存修改' : '保存实例', 'primary');
      save.id = 'external-mcp-save';
      save.type = 'submit';
      buttons.append(save, button('取消', cancel, 'quiet'));
      form.append(nameLabel, urlLabel, hint, authLabel, warning, buttons);
      form.onsubmit = event => {
        event.preventDefault();
        change({
          ...(item ? {id: item.id, action: 'update'} : {action: 'create'}),
          name: name.value.trim(), url: url.value.trim(), auth: auth.checked,
        }, '已保存。点击「检查」核对该服务。');
      };
      add.hidden = true;
      message(item ? '编辑实例' : '添加实例');
      body.replaceChildren(form);
      name.focus();
    }

    function preview(item, client) {
      const spec = {id: item.id, revision: snapshot.revision, client};
      request('/preview', spec, '正在读取所选客户端配置…', result => {
        const undo = result.operation === 'revert';
        const title = (undo ? '撤销 ' : '接入 ') + clients[client];
        const buttons = actions();
        const confirm = button(undo ? '确认撤销接入' : '确认写入配置', () => {
          request('/' + result.operation, {...spec, confirm: true, preview: result.preview},
            '正在核对并更新客户端配置…', data => list(data,
              (undo ? '已撤销此项接入。' : '已写入此项配置。') + '请重新加载客户端配置。'));
        }, undo ? 'danger' : 'primary');
        confirm.id = 'external-mcp-confirm';
        buttons.append(confirm, button('取消', cancel, 'quiet'));
        add.hidden = true;
        message('仅预览，尚未写入。');
        body.replaceChildren(el('h3', item.name + ' · ' + title), el('code', result.target),
          el('pre', result.diff, 'data-preview'),
          note(undo ? '只移除该实例的受管条目，保留其他配置。'
            : '确认后，客户端将直接连接此地址，可能向服务发送数据。请只接入可信服务，并在客户端核对工具权限。'),
          buttons);
        confirm.focus({preventScroll: true});
      });
    }

    function card(item) {
      const article = el('article', '', 'mcp-instance');
      article.dataset.mcpId = item.id;
      const row = el('div', '', 'gw-pool-head');
      const check = item.check;
      const until = check ? check.at * 1000 + 600000 : 0;
      const verified = item.verified && until > Date.now();
      const state = item.redacted ? '请移除地址或名称中的凭据' : !item.enabled ? '已停用' : !check ? '待检查'
        : check.status === 'ok' && !verified ? '检查已过期' : labels[check.status] || '未核实';
      row.append(el('strong', item.name), el('span', state, 'pill ' + (verified ? 'status-succeeded' : 'gw-stat-chip')));
      article.append(row, el('code', item.url));
      if (item.token_env) article.append(note('在工作台与 Codex 的启动环境中设置专属令牌后重启，变量名为 ' + item.token_env));
      if (check) {
        const when = new Date(check.at * 1000).toLocaleString();
        if (check.status === 'ok') {
          const summary = el('details');
          summary.append(el('summary', when + ' · MCP ' + check.protocol + ' · ' + check.tools.length +
            ' 个可见工具' + (check.hidden ? '，已隐藏 ' + check.hidden + ' 项' : '')));
          const names = actions();
          for (const name of check.tools) names.append(el('code', name));
          summary.append(names);
          article.append(summary);
        } else article.append(note('上次检查 ' + when));
      }
      const controls = actions();
      const action = (key, title, handler, buttonClass = 'quiet') => {
        const b = button(title, handler, buttonClass);
        b.dataset.mcpAction = key;
        controls.append(b);
        return b;
      };
      const spec = {id: item.id, revision: snapshot.revision};
      if (item.enabled && !item.redacted) {
        action('check', '检查', () => request('/check', spec, '正在与 ' + item.name + ' 握手并读取工具列表…',
          data => list(data, item.name + ' · ' + labels[data.items.find(i => i.id === item.id).check.status])),
        verified ? 'quiet' : 'primary');
      }
      for (const [id, client] of Object.entries(clients)) {
        const linked = item.clients.includes(id);
        if (!linked && (!item.enabled || (item.auth && id !== 'codex'))) continue;
        const b = action(id, (linked ? '撤销 ' : '预览接入 ') + client, () => preview(item, id));
        b.disabled = !linked && !verified;
        if (b.disabled) b.title = '请先检查该实例，核对成功后十分钟内可接入。';
      }
      action('edit', '编辑', () => edit(item));
      const toggle = item.enabled ? 'disable' : 'enable';
      action(toggle, item.enabled ? '停用' : '启用', () =>
        change({id: item.id, action: toggle}, item.enabled ? '已停用登记项，外部服务仍由原程序管理。' : '已启用，请重新检查。')
      ).disabled = !!item.clients.length;
      action('delete', '删除', () => {
        controls.replaceChildren(note('只删除此登记，不会停止外部服务。'),
          button('确认删除', () => change({id: item.id, action: 'delete'}, '已删除实例登记。'), 'danger'),
          button('取消', cancel, 'quiet'));
      }, 'danger-outline').disabled = !!item.clients.length;
      article.append(controls);
      if (item.clients.length) article.append(note('已接入 ' + item.clients.map(id => clients[id]).join('、') + '。停用或删除前，请先逐项撤销。'));
      return article;
    }

    request('', undefined, '正在读取实例列表…', data => list(data));
  }

  window.AvalonExternalMcp = Object.freeze({mount});
})();
