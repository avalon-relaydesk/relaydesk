'use strict';

/* Owner-initiated inquiries. The providers tab never makes a request to a sponsor. */
(() => {
  const profile = 'https://github.com/avalon-relaydesk';
  const preference = 'avalon.hidePartnerSlot.v1';
  const byId = id => document.getElementById(id);
  const owner = () => window.avalonAppBridge?.getMe?.()?.is_owner === true;
  const en = () => (window.avalonI18n?.getLocale?.() || 'zh').startsWith('en');
  const label = (zh, english) => en() ? english : zh;
  const slot = byId('partner-slot');
  let dialog, expiry, revision = 0, hiddenHere = false;
  const el = (tag, text, cls) => {
    const node = document.createElement(tag);
    if (text) node.textContent = text;
    if (cls) node.className = cls;
    return node;
  };
  function button(text, action, cls = 'quiet') {
    const b = el('button', text, cls);
    b.type = 'button';
    b.addEventListener('click', action);
    return b;
  }
  function external(text, url) {
    const a = el('a', text, 'partners-link');
    a.href = url;
    a.target = '_blank';
    a.rel = 'noopener noreferrer';
    a.referrerPolicy = 'no-referrer';
    a.addEventListener('click', e => {
      const native = window.__AVALON_NATIVE__;
      if (url === profile && typeof native?.openAvalonProfile === 'function') {
        e.preventDefault();
        native.openAvalonProfile();
      } else {
        window.avalonI18n?.openExternalSafely?.(url, e);
      }
    });
    return a;
  }

  function readHidden() {
    try { hiddenHere = localStorage.getItem(preference) === '1'; } catch { /* session only */ }
  }
  function setHidden(value) {
    hiddenHere = value;
    try { localStorage.setItem(preference, value ? '1' : '0'); } catch { /* session only */ }
    syncSwitch();
    refresh();
  }
  function syncSwitch() {
    const control = byId('partners-hide');
    if (control) control.checked = hiddenHere;
  }

  function open() {
    if (!owner() || dialog?.open) return;
    const dlg = el('dialog', '', 'partners-dialog');
    dialog = dlg;
    dlg.id = 'partners-dialog';
    dlg.setAttribute('aria-labelledby', 'partners-title');
    const heading = el('header');
    const title = el('h2', label('合作与赞助', 'Partnerships'));
    title.id = 'partners-title';
    heading.append(title, button(label('关闭', 'Close'), () => dlg.close()));
    const purpose = el('label', label('合作方向', 'Interest'));
    purpose.htmlFor = 'partners-kind';
    const choose = el('select');
    choose.id = purpose.htmlFor;
    const choices = [
      [label('品牌展示', 'Brand placement'), label('品牌名称、官网、拟展示文案、起止日期与预算范围', 'Brand, website, proposed copy, dates and budget range')],
      [label('技术合作', 'Technical collaboration'), label('想一起解决的问题、使用场景、预期成果和时间', 'Problem, use case, expected outcome and timeframe')],
      [label('测试资源', 'Test resources'), label('可用于隔离测试的资源类型、额度、期限和使用限制', 'Type of isolated test resources, limits, duration and restrictions')],
      [label('个人支持', 'Individual support'), label('希望支持的功能或文档，以及愿意提供的帮助', 'Feature or guide you would like to support and how you can help')],
    ];
    choices.forEach(([title], i) => choose.append(new Option(title, String(i))));
    const preview = el('textarea');
    preview.id = 'partners-template';
    preview.setAttribute('aria-label', label('邮件模板', 'Email template'));
    preview.readOnly = true;
    preview.rows = 5;
    const status = el('p', '', 'partners-status');
    status.setAttribute('role', 'status');
    const actions = el('div', '', 'partners-actions');
    const copy = button(label('复制邮件模板', 'Copy email template'), async () => {
      try {
        await navigator.clipboard.writeText(preview.value);
        status.textContent = label('已复制。请在组织主页找到公开邮箱，用你的邮件应用填写并发送。', 'Copied. Use the public email on the organization profile to send your message.');
      } catch {
        preview.focus();
        preview.select();
        status.textContent = label('模板已选中。请手动复制，再到邮件应用填写。', 'Template selected. Copy it manually into your email app.');
      }
    }, 'primary');
    copy.id = 'partners-copy';
    const contact = external(label('到组织主页查看邮箱 ↗', 'Find our email on GitHub ↗'), profile);
    contact.id = 'partners-contact';
    actions.append(copy, contact);
    function change() {
      const [kind, items] = choices[choose.selectedIndex];
      preview.value = label(
        `[Avalon 合作] ` + kind + ' · [称呼或机构]\n\nAvalon 团队好，\n我想洽谈' + kind + '。\n[' + items + ']\n[希望的下一步与回复方式]',
        '[Avalon partnership] ' + kind + ' · [Name or organization]\n\nHello Avalon team,\nI am interested in ' + kind.toLowerCase() + '.\n[' + items + ']\n[Next step and preferred reply channel]'
      );
      status.textContent = '';
    }
    change();
    choose.addEventListener('change', change);
    const row = el('div', '', 'partners-field');
    row.append(purpose, choose);
    const note = el('p', label(
      '复制模板，用邮件洽谈。请勿附密钥、对话记录或支付信息。这里不会发送邮件或收款。',
      'Copy a template to use in your email app. Omit keys, chats and billing details. This page sends no email and takes no payments.'
    ));
    const disclosure = el('footer');
    const control = el('input');
    control.type = 'checkbox';
    control.id = 'partners-hide';
    control.checked = hiddenHere;
    control.addEventListener('change', () => setHidden(control.checked));
    const privacy = el('label');
    privacy.append(control, label('在此浏览器或客户端隐藏合作展示', 'Hide the placement in this browser or app'));
    disclosure.append(privacy, el('p', label('展示仅限供应商页，付费内容标注“广告”。赞助不影响模型选择、评审顺序或许可。', 'Paid placements are labeled “Ad” on Providers. Sponsorship does not influence routing, reviews or licensing.')));
    dlg.append(heading, note, row, preview, actions, status, disclosure);
    document.body.append(dlg);
    dlg.addEventListener('close', () => { dlg.remove(); if (dialog === dlg) dialog = null; }, {once: true});
    dlg.showModal();
    choose.focus();
  }

  function eligible() {
    const prefs = window.avalonI18n?.getCleanMode?.();
    return owner() && !hiddenHere && !prefs?.hideSponsors && !prefs?.cleanModeEnv &&
      byId('gateway-view')?.hidden === false && byId('gw-panel-providers')?.hidden === false;
  }
  function clear() {
    revision++;
    clearTimeout(expiry);
    if (slot) {
      slot.hidden = true;
      slot.replaceChildren();
    }
  }
  async function refresh() {
    clear();
    if (!slot || !eligible()) return;
    const current = revision;
    let data;
    try { data = await api('/partnerships'); } catch { return; }
    if (current !== revision || !eligible() || data?.hidden !== false) return;
    const p = data.placement;
    const body = el('div', '', 'partners-body');
    if (p === null) {
      body.append(el('strong', label('支持 Avalon', 'Support Avalon')),
        el('span', label('欢迎品牌、技术和测试资源合作。', 'Brand partnerships, engineering and test resources are welcome.')));
    } else {
      if (typeof p?.name !== 'string' || !p.name || typeof p.message !== 'string' || !p.message ||
          typeof p.url !== 'string' || !/^https:\/\/(?:[a-z0-9-]+\.)+[a-z]{2,24}(?:\/[a-zA-Z0-9_-]+)*\/?$/.test(p.url) ||
          !Number.isSafeInteger(p.starts_at) || !Number.isSafeInteger(p.ends_at)) return;
      const now = Date.now(), left = p.ends_at * 1000 - now;
      if (now < p.starts_at * 1000 || left <= 0 || p.ends_at - p.starts_at > 90 * 86400) return;
      expiry = setTimeout(left <= 2147483647 ? clear : refresh, Math.min(left, 2147483647));
      const link = external(label('访问官网 ↗', 'Visit website ↗'), p.url);
      link.addEventListener('click', e => {
        if (current !== revision || !eligible() || Date.now() >= p.ends_at * 1000) {
          e.preventDefault();
          e.stopImmediatePropagation();
          clear();
        }
      }, true);
      body.append(el('span', label('广告 · 付费赞助', 'Ad · Paid sponsorship'), 'partners-mark'),
        el('strong', p.name), el('span', p.message), link);
    }
    const actions = el('div', '', 'partners-actions');
    actions.append(button(label('洽谈合作', 'Get in touch'), open),
      button(label('隐藏', 'Hide'), () => setHidden(true)));
    slot.append(body, actions);
    slot.hidden = false;
  }

  readHidden();
  const observer = new MutationObserver(refresh);
  for (const id of ['gateway-view', 'gw-panel-providers']) {
    if (byId(id)) observer.observe(byId(id), {attributes: true, attributeFilter: ['hidden']});
  }
  window.addEventListener('avalon:clean-mode-changed', event => {
    if (event.detail?.hideSponsors || event.detail?.cleanModeEnv) clear();
    else queueMicrotask(refresh);
  });
  window.addEventListener('storage', e => {
    if (e.key === preference || e.key === null) { readHidden(); syncSwitch(); refresh(); }
  });
  document.addEventListener('visibilitychange', () => document.hidden ? clear() : refresh());
  const help = byId('community-dialog');
  const entry = byId('community-partners');
  if (help && entry) {
    entry.addEventListener('click', open);
    new MutationObserver(() => { entry.hidden = !help.open || !owner(); })
      .observe(help, {attributes: true, attributeFilter: ['open']});
  }
  window.avalonPartnerships = Object.freeze({open});
  refresh();
})();
