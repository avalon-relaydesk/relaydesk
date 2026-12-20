'use strict';

// Client addresses are resolved by the relay. The browser never submits a target.
(() => {
  const labels = {
    workspace: ['工作台', 'devices'],
    model: ['模型 API', 'gateway'],
    mcp: ['协作 MCP', 'terminal'],
    saber: ['Saber', 'devices'],
  };
  const sources = {
    relay: '中继实际监听地址',
    https_origin: '工作台 HTTPS 来源',
    managed: '当前托管实例 · OpenAI 兼容入口',
    gateway: '本机网关配置 · OpenAI 兼容入口',
    gateway_service: '本机服务启动参数 · OpenAI 兼容入口',
    gateway_unconfigured: '尚未配置模型网关',
    mcp_service: '本机服务启动参数 · Streamable HTTP',
    mcp_default: 'HTTP 默认地址，未提供启动参数',
    mcp_disabled: '本次启动未启用 HTTP MCP',
    saber_service: '内部统筹服务 · 仅显示健康检查地址',
    invalid: '无法确认本机配置，请检查设置',
  };
  const statuses = {
    candidate: '候选地址', unchecked: '未核对', non_loopback: '非回环，已跳过',
    https: 'HTTPS，已跳过', invalid: '地址不可用', unreachable: '未响应',
    mismatch: '身份不符', verified: '身份匹配',
  };
  const host = () => document.getElementById('connection-ports');
  let options;
  let version = 0;
  let reading = false;
  let lastRead = 0;
  let signature = '';
  let rows = [];
  let checkedAt = '';
  let controls;

  function element(tag, text, cls) {
    const item = document.createElement(tag);
    if (text) item.textContent = text;
    if (cls) item.className = cls;
    return item;
  }

  function icon(name) {
    const ns = 'http://www.w3.org/2000/svg';
    const svg = document.createElementNS(ns, 'svg');
    const use = document.createElementNS(ns, 'use');
    use.setAttribute('href', '/vendor/tabler-sprite.svg#icon-' + name);
    svg.setAttribute('class', 'glyph');
    svg.setAttribute('aria-hidden', 'true');
    svg.append(use);
    return svg;
  }

  function visible(stamp) {
    return stamp === version && options && !options.privacy && options.active();
  }

  function reset() {
    version++;
    options = controls = null;
    reading = false;
    lastRead = 0;
    signature = checkedAt = '';
    rows = [];
    const root = host();
    if (root) {
      root.hidden = true;
      root.removeAttribute('aria-labelledby');
      root.replaceChildren();
    }
  }

  function mount(root) {
    const title = element('h2', '连接与端口');
    title.id = 'cp-heading';
    root.setAttribute('aria-labelledby', title.id);
    const head = element('div', '', 'cp-head');
    const action = element('button', '核对服务', 'quiet');
    action.type = 'button';
    action.addEventListener('click', () => read(rows.length > 0));
    head.append(title, action);
    const list = element('div', '', 'cp-list');
    const message = element('p', '', 'cp-message');
    message.setAttribute('role', 'status');
    const help = element('p', '回环地址用于运行 Avalon 的电脑。核对服务不发送密钥或模型消息。stdio 不监听端口。', 'cp-help');
    root.replaceChildren(head, list, message, help);
    root.hidden = false;
    controls = {list, action, message};
  }

  function makeRow(item) {
    const [name, symbol] = labels[item.id];
    const row = element('div', '', 'cp-row');
    row.dataset.connection = item.id;
    const label = element('strong');
    label.append(icon(symbol), name);
    const address = element('div', '', 'cp-address');
    const code = element('code', item.url || '—');
    address.append(code, element('small', sources[item.source] || sources.invalid));
    const state = element('span', statuses[item.status] || statuses.invalid, 'cp-status');
    state.dataset.state = item.status;
    const copy = element('button', '', 'quiet');
    copy.type = 'button';
    copy.append(icon('copy'), '复制');
    copy.setAttribute('aria-label', '复制' + name + (item.status === 'candidate' ? '候选地址' : '地址'));
    copy.disabled = !item.url || item.status === 'mismatch';
    copy.addEventListener('click', async () => {
      const stamp = version;
      if (!visible(stamp) || !rows.includes(item)) return;
      let text;
      try {
        if (typeof copyTextSafe === 'function') await copyTextSafe(item.url);
        else await navigator.clipboard.writeText(item.url);
        text = '已复制' + name + (item.status === 'candidate' ? '候选地址。' : '地址。');
      } catch {
        text = '剪贴板不可用，请手动选择并复制地址。';
      }
      if (visible(stamp) && rows.includes(item)) {
        controls.message.textContent = text + (checkedAt ? ' 上次核对 ' + checkedAt : '');
      }
    });
    row.append(label, address, state, item.id === 'saber' ? element('small', '内部服务') : copy);
    return row;
  }

  async function read(check) {
    const stamp = version;
    if (reading || !visible(stamp)) return;
    reading = true;
    const {list, action, message} = controls;
    action.disabled = true;
    if (check) action.textContent = '核对中…';
    if (!rows.length) message.textContent = '正在读取本机地址…';
    try {
      const result = await (check ? options.api('/connections/check', {}) : options.api('/connections'));
      if (!visible(stamp)) return;
      const next = result.connections;
      const ids = Array.isArray(next) && next.map(row => row.id).join(',');
      if (ids !== 'workspace,model,mcp' && ids !== 'workspace,model,mcp,saber') {
        throw new Error();
      }
      // A periodic directory read must not discard a just-checked result or
      // disturb selection. Any address or source change invalidates the result.
      if (!check && next.length === rows.length &&
          next.every((row, i) => row.url === rows[i]?.url && row.source === rows[i]?.source)) return;
      rows = next;
      checkedAt = check ? new Date().toLocaleTimeString('zh-CN', {hour12: false}) : '';
      list.replaceChildren(...rows.map(makeRow));
      message.textContent = checkedAt ? '上次核对 ' + checkedAt : '';
    } catch (err) {
      if (!visible(stamp)) return;
      rows = [];
      list.replaceChildren();
      message.textContent = '暂时无法读取接入地址，请重试。';
      if (err?.status === 401 && typeof report === 'function') report(err);
    } finally {
      if (stamp === version) {
        reading = false;
        lastRead = Date.now();
        const disabled = rows.length > 0 && rows.every(item =>
          ['candidate', 'non_loopback', 'https', 'invalid'].includes(item.status));
        action.disabled = disabled;
        action.textContent = disabled ? '无可核对地址' : rows.length ? '核对服务' : '重新读取';
        if (!visible(stamp)) reset();
      }
    }
  }

  function render(next) {
    const root = host();
    if (!root) return;
    if (!next.active() || next.privacy) {
      reset();
      return;
    }
    const cfg = window.AvalonGatewayEditor?.getCachedConfig?.();
    const status = window.avalonGateway?.getSnapshot?.();
    const key = JSON.stringify([typeof generation === 'undefined' ? 0 : generation, cfg?.revision,
      status?.host, status?.port, status?.running, status?.managed_running]);
    if (key !== signature) reset();
    signature = key;
    options = next;
    if (!controls) mount(root);
    if (!lastRead || Date.now() - lastRead >= 30000) read(false);
  }

  window.AvalonConnectionPorts = {render, reset};
})();
