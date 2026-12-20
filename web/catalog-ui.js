'use strict';

/* Shared form widgets. Each catalog has a separate dialog lifetime and feedback region. */
(() => {
  const node = id => document.getElementById(id);
  const protocols = {chat: 'OpenAI Chat', responses: 'Responses', messages: 'Anthropic Messages', gemini: 'Gemini'};
  const symbols = {'avalon.workspace': 'team-dag', usage_metrics: 'allowances', privacy_guard: 'shield', rate_limit: 'sliders',
    agent_budget: 'agents', model_rewrite: 'git-branch', header_inject: 'file-check', audit_log: 'activity', model_fingerprint: 'activity'};
  const displayName = {usage_metrics: '用量统计', privacy_guard: '隐私脱敏', rate_limit: '请求限流',
    agent_budget: 'Agent 预算', model_rewrite: '模型名改写', header_inject: '请求头标签', audit_log: '审计日志'};
  const iconText = {openai: 'O', anthropic: 'A', gemini: '✦', ollama: 'O', vllm: 'V', 'llama-cpp': 'L',
    deepseek: 'D', mistral: 'M', 'lm-studio': 'LM', qwen: 'Q', kimi: 'K', xai: 'x'};

  const BUILTIN_PLUGINS = Object.freeze([
    {
      name: 'model_rewrite',
      title: '模型名改写',
      desc: '按精确名或通配符将客户端请求的模型改写为网关路由池别名。',
    },
    {
      name: 'usage_metrics',
      title: '用量与延迟统计',
      desc: '按路由别名与上游节点汇总请求量、令牌用量、TTFT 与平均耗时。',
    },
    {
      name: 'rate_limit',
      title: '滑窗限流保护',
      desc: '60 秒滑动窗口 RPM 限流，保护上游配额免受突刺触发封禁。',
    },
    {
      name: 'agent_budget',
      title: '按 Agent 预算与吊销',
      desc: '基于独立网关密钥身份执行按 Agent 级 RPM 限流、日 Token 预算与即时吊销。',
    },
    {
      name: 'privacy_guard',
      title: '隐私防泄与可逆脱敏',
      desc: '支持 block 阻断、redact 单向涂黑及 mask 确定性可逆脱敏还原（保护 Prompt Cache）。',
    },
    {
      name: 'header_inject',
      title: '安全请求头注入',
      desc: '向上游转发时注入白名单标识头（严禁覆盖认证、Host、User-Agent 等受控头）。',
    },
    {
      name: 'audit_log',
      title: '无正文审计日志',
      desc: '仅记录时间、路由、Agent 身份、上游与耗时摘要，绝不落盘正文或密钥。',
    },
  ]);

  function el(tag, text, cls) {
    const n = document.createElement(tag);
    if (text != null) n.textContent = text;
    if (cls) n.className = cls;
    return n;
  }

  function group(cls, ...children) {
    const n = el('div', '', cls);
    n.append(...children);
    return n;
  }

  function symbol(id) {
    if (id === 'avalon.whale') {
      const img = el('img', null, 'gc-whale');
      img.src = '/gateway-whale.svg';
      img.alt = '';
      return img;
    }
    if (id === 'avalon.deepseek') id = 'deepseek';
    if (id === 'avalon.mistral') id = 'mistral';
    if (id === 'avalon.studio') id = 'lm-studio';
    const box = el('span', '', 'gc-icon');
    box.setAttribute('aria-hidden', 'true');
    if (Object.hasOwn(iconText, id)) {
      box.dataset.brand = id;
      box.textContent = iconText[id];
    } else {
      const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
      const use = document.createElementNS(svg.namespaceURI, 'use');
      const icon = Object.hasOwn(symbols, id) ? symbols[id] : 'layers';
      use.setAttribute('href', '/vendor/tabler-sprite.svg#icon-' + icon);
      svg.append(use);
      box.append(svg);
    }
    return box;
  }

  function input(name, value = '', type = 'text', placeholder = '') {
    const n = el('input');
    n.name = name;
    n.type = type;
    n.value = value ?? '';
    n.autocomplete = type === 'password' ? 'new-password' : 'off';
    n.spellcheck = false;
    if (placeholder) n.placeholder = placeholder;
    if (type === 'number') { n.min = '1'; n.step = '1'; }
    return n;
  }

  function select(name, options, value) {
    const n = el('select');
    n.name = name;
    for (const [key, label] of options) n.append(new Option(label, key));
    if (value != null && options.some(([k]) => k === value)) n.value = value;
    return n;
  }

  function field(title, control, required = false) {
    const label = el('label', title, 'gc-field');
    control.required = required;
    label.append(control);
    return label;
  }

  function note(text) { return el('p', text, 'gc-note'); }
  function tag(text, tone = '') { return el('span', text, 'gc-tag ' + tone); }
  function section(text) { return el('h3', text, 'gc-heading'); }
  function matches(term, ...parts) {
    return !term || parts.flat().join(' ').toLowerCase().includes(term.toLowerCase());
  }

  function create(feedback) {
    let dialog;
    let modalGeneration = 0;
    function button(label, run, cls = 'quiet') {
      const n = el('button', label, cls);
      n.type = 'button';
      n.addEventListener('click', async () => {
        if (n.disabled) return;
        n.disabled = true;
        try { await run(); }
        catch (err) { if (n.isConnected) feedback(err.message, true); }
        finally { n.disabled = false; }
      });
      return n;
    }

    function close() {
      if (!dialog) return;
      const dlg = dialog;
      dialog = null;
      for (const control of dlg.querySelectorAll('input, textarea')) control.value = '';
      if (dlg.open) dlg.close();
      dlg.remove();
    }

    // All forms use a native modal and an explicit confirmation. Escape and logout scrub the form.
    function modal(title, fields, submitText, onSubmit, destructive = false) {
      close();
      modalGeneration++;
      const dlg = el('dialog', '', 'wide-dialog gc-dialog');
      dialog = dlg;
      dlg.id = 'gw-catalog-dialog';
      dlg.setAttribute('aria-labelledby', 'gc-title');
      const heading = el('h2', title);
      heading.id = 'gc-title';
      const form = el('form', '', 'gc-form');
      form.autocomplete = 'off';
      const error = el('p', '', 'gc-feedback gc-warn');
      error.setAttribute('role', 'alert');
      const confirm = el('button', submitText, destructive ? 'danger' : 'primary');
      confirm.type = 'submit';
      const cancel = button('取消', close);
      form.append(...fields, error, group('dialog-actions', cancel, confirm));
      dlg.append(group('dialog-top', heading), form);
      dlg.addEventListener('cancel', ev => {
        ev.preventDefault();
        if (!confirm.disabled) close();
      });
      dlg.addEventListener('close', () => { if (dialog === dlg) close(); });
      form.addEventListener('submit', async ev => {
        ev.preventDefault();
        if (confirm.disabled || dlg !== dialog) return;
        confirm.disabled = cancel.disabled = true;
        error.textContent = '';
        confirm.textContent = '处理中…';
        try {
          await onSubmit();
          if (dlg === dialog) close();
        } catch (err) {
          if (dlg !== dialog) return;
          error.textContent = err.message || '保存失败，请检查配置后重试。';
          error.scrollIntoView({block: 'nearest'});
          confirm.textContent = submitText;
          confirm.disabled = cancel.disabled = false;
        }
      });
      document.body.append(dlg);
      dlg.showModal();
      return dlg;
    }
    return {
      button, close, modal,
      get dialog() { return dialog; },
      get version() { return modalGeneration; },
    };
  }

  let privacy = false;
  window.AvalonCatalogUI = Object.freeze({
    isPrivate: () => privacy,
    setPrivacy(value) {
      if (privacy === Boolean(value)) return;
      if (value && window.avalonGateway?.canEnterPrivacy?.() === false) {
        if (typeof notice === 'function') notice('当前操作完成后可开启隐私演示。');
        return;
      }
      privacy = Boolean(value);
      window.dispatchEvent(new CustomEvent('avalon:catalog-privacy', {detail: privacy}));
    },
    create, node, el, group, note, tag, section, field, select, input, matches, protocols, symbol,
    displayName, runtimeRules: BUILTIN_PLUGINS,
  });
})();
