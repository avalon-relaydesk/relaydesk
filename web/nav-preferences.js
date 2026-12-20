'use strict';

// The application's navigation owns visibility, routing and every action.
// Preferences move whole groups and forward clicks to currently available buttons.
(() => {
  const nav = document.querySelector('.work-nav');
  if (!nav) return;
  const groups = new Map([...nav.children].filter(node => node.classList.contains('nav-group'))
    .map(node => [node.id, node]));
  const defaults = [...groups.keys()];
  const limit = 6;
  const privateMode = () => Boolean(window.AvalonCatalogUI?.isPrivate());
  const pinId = id => typeof id === 'string' && /^[a-z][a-z0-9._-]{0,79}$/.test(id);
  const empty = () => ({order: defaults.slice(), pins: []});
  let key = '', prefs = empty(), editor = null, shortcuts = null, pinSignature = '';

  function element(tag, text, cls) {
    const node = document.createElement(tag);
    if (text) node.textContent = text;
    if (cls) node.className = cls;
    return node;
  }

  function button(text, run, cls = 'quiet') {
    const node = element('button', text, cls);
    node.type = 'button';
    node.addEventListener('click', run);
    return node;
  }

  function read() {
    const raw = window.localStorage.getItem(key);
    if (!raw || raw.length > 4096) return empty();
    let data;
    try { data = JSON.parse(raw); } catch { return empty(); }
    if (!Array.isArray(data?.order) || !Array.isArray(data.pins)) return empty();
    return {
      order: [...new Set([...data.order.filter(id => groups.has(id)), ...defaults])],
      pins: [...new Set(data.pins.filter(pinId))].slice(0, limit),
    };
  }

  function available() {
    const entries = new Map();
    for (const [group, root] of groups) {
      if (root.parentElement !== nav || root.hidden) continue;
      for (const source of root.querySelectorAll('button.nav-main-btn')) {
        const blocked = source.closest('[hidden], [inert], :disabled, [aria-hidden="true"], [aria-disabled="true"]');
        if (blocked && root.contains(blocked)) continue;
        // Widgets are actions, not navigation destinations.
        if (source.dataset.extensionWidget || (source.dataset.extensionPage && privateMode())) continue;
        const id = source.id || (source.dataset.gatewayTab && 'gateway.' + source.dataset.gatewayTab)
          || (source.dataset.extensionPage && 'page.' + source.dataset.extensionPage);
        const label = source.querySelector('.nav-label')?.textContent.trim();
        if (pinId(id) && label) entries.set(id, {group, source, label});
      }
    }
    return entries;
  }

  function parseLayout(text) {
    // Flat IDs never contain colons. Count separators to reject duplicate JSON keys.
    if (text.length > 4096 || text.split(':').length !== 4) return null;
    const data = JSON.parse(text);
    if (data?.version !== 1 || Object.keys(data).length !== 3) return null;
    const {order, pins} = data;
    if (!Array.isArray(order) || order.length !== defaults.length || new Set(order).size !== order.length
        || !order.every(id => groups.has(id)) || !Array.isArray(pins) || pins.length > limit
        || new Set(pins).size !== pins.length || !pins.every(pinId)) return null;
    return {order, pins};
  }

  function arrange() {
    const focus = document.activeElement;
    let cursor = shortcuts ? shortcuts.nextElementSibling : nav.firstElementChild;
    for (const id of prefs.order) {
      const group = groups.get(id);
      if (group !== cursor) nav.insertBefore(group, cursor);
      cursor = group.nextElementSibling;
    }
    if (focus && nav.contains(focus) && document.activeElement !== focus) focus.focus({preventScroll: true});
  }

  function refresh() {
    if (!key || (!prefs.pins.length && !shortcuts && !editor)) return;
    const entries = available();
    const pins = prefs.pins.filter(id => entries.has(id));
    const next = JSON.stringify(pins.map(id => [id, entries.get(id).label]));
    if (pinSignature !== next) {
      pinSignature = next;
      shortcuts?.remove();
      shortcuts = null;
      if (pins.length) {
        shortcuts = element('div', '', 'nav-group');
        shortcuts.id = 'nav-group-pinned';
        shortcuts.setAttribute('role', 'group');
        shortcuts.setAttribute('aria-label', '常用入口');
        shortcuts.append(element('span', '常用', 'nav-gl'));
        for (const id of pins) {
          const {source, label} = entries.get(id);
          const pin = button('', () => {
            if (key && pin.isConnected && prefs.pins.includes(id)) available().get(id)?.source.click();
          }, 'nav-main-btn');
          pin.dataset.navShortcut = id;
          const icon = source.querySelector('svg.glyph');
          if (icon) pin.append(icon.cloneNode(true));
          pin.append(element('span', label, 'nav-label'));
          pin.title = '常用 · ' + label;
          shortcuts.append(pin);
        }
        nav.prepend(shortcuts);
      }
    }
    for (const pin of shortcuts?.querySelectorAll('button') || []) {
      const {source} = entries.get(pin.dataset.navShortcut);
      for (const attr of ['aria-pressed', 'aria-expanded', 'aria-controls']) {
        const value = source.getAttribute(attr);
        if (value === null) pin.removeAttribute(attr);
        else pin.setAttribute(attr, value);
      }
    }
    editor?.update(entries);
  }

  function open() {
    if (!key || editor) return;
    const dlg = element('dialog', '', 'wide-dialog');
    dlg.id = 'nav-preferences';
    const title = element('h2', '导航个性化');
    title.id = 'nav-prefs-title';
    dlg.setAttribute('aria-labelledby', title.id);
    const hint = element('p', '', 'np-hint');
    const status = element('p', '', 'np-status');
    status.setAttribute('role', 'status');
    const list = element('div', '', 'np-list');
    const tabs = element('div', '', 'segmented');
    tabs.setAttribute('role', 'group');
    tabs.setAttribute('aria-label', '导航偏好');
    const pins = button('', () => switchPane('pins'));
    const order = button('分组顺序', () => switchPane('order'));
    const transfer = button('布局文件', () => switchPane('files'));
    pins.id = 'nav-prefs-pins';
    order.id = 'nav-prefs-order';
    transfer.id = 'nav-prefs-transfer';
    tabs.append(pins, order, transfer);
    const actions = element('div', '', 'np-actions');
    const restore = button('恢复默认', () => {
      draft = empty();
      render(available());
      status.textContent = '已清空固定入口并恢复原顺序，保存后生效。';
    });
    restore.id = 'nav-prefs-default';
    const save = button('保存', commit, 'primary');
    save.id = 'nav-prefs-save';
    actions.append(restore, button('取消', () => dlg.close()), save);
    dlg.append(title, tabs, hint, list, status, actions);
    let draft = {order: prefs.order.slice(), pins: prefs.pins.slice()};
    let signature = '', pane = 'pins', readTicket = 0;
    const chooser = element('input');
    chooser.type = 'file';
    chooser.id = 'nav-prefs-file';
    chooser.accept = '.json,application/json';
    chooser.hidden = true;
    const choose = button('导入 JSON', () => { if (canTransfer()) chooser.click(); });
    const download = button('导出 JSON', exportLayout);
    choose.id = 'nav-prefs-import';
    download.id = 'nav-prefs-export';
    const canTransfer = () => key && dlg.open && editor?.dlg === dlg && pane === 'files' && !privateMode();

    function exportLayout() {
      if (!canTransfer()) return;
      const entries = available();
      if (draft.pins.some(id => !entries.has(id))) {
        status.textContent = '有入口暂不可用，无法完整导出。请稍后重试。';
        return;
      }
      const layout = {version: 1, order: draft.order, pins: draft.pins};
      const link = element('a');
      try {
        link.href = URL.createObjectURL(new Blob([JSON.stringify(layout, null, 2)], {type: 'application/json'}));
        link.download = 'avalon-navigation.json';
        dlg.append(link);
        link.click();
        status.textContent = '已请求下载当前草稿，未更改侧栏。';
      } catch {
        status.textContent = '无法导出布局，请检查浏览器的下载设置。';
      } finally {
        link.remove();
        if (link.href) setTimeout(() => URL.revokeObjectURL(link.href), 5000);
      }
    }

    chooser.addEventListener('change', async () => {
      const file = chooser.files[0];
      chooser.value = '';
      if (!file || !canTransfer()) return;
      if (!file.size || file.size > 4096) {
        status.textContent = '请选择非空且不超过 4 KiB 的布局文件。';
        return;
      }
      const ticket = ++readTicket;
      save.disabled = choose.disabled = download.disabled = true;
      status.textContent = '正在本机检查布局文件…';
      let next;
      try { next = parseLayout(await file.text()); } catch { next = null; }
      if (!canTransfer() || ticket !== readTicket) return;
      const entries = available();
      save.disabled = choose.disabled = false;
      download.disabled = draft.pins.some(id => !entries.has(id));
      if (!next) status.textContent = '布局格式或版本无效，原草稿未更改。';
      else if (!next.pins.every(id => entries.has(id))) {
        status.textContent = '包含未知或不可用的入口，请核对权限和扩展状态。原草稿未更改。';
      } else {
        draft = next;
        render(entries);
        status.textContent = '已导入草稿。请核对预览，点击「保存」才会应用。';
      }
      choose.focus();
    });

    function switchPane(next) {
      if (next === pane) return;
      pane = next;
      status.textContent = '';
      list.scrollTop = 0;
      render(available());
    }

    function updateCount() {
      pins.textContent = '常用入口 ' + draft.pins.length + '/' + limit;
      for (const field of list.querySelectorAll('input')) {
        if (!field.dataset.navPin) continue;
        const index = draft.pins.indexOf(field.dataset.navPin);
        field.parentElement.querySelector('small').textContent = index < 0 ? '' : String(index + 1);
      }
    }

    function option(id, label) {
      const row = element('label', '', 'np-choice');
      const field = element('input');
      field.type = 'checkbox';
      field.dataset.navPin = id;
      field.checked = draft.pins.includes(id);
      field.addEventListener('change', () => {
        if (field.checked && draft.pins.length >= limit) {
          field.checked = false;
          status.textContent = '已固定 6 个入口，请先取消一项。';
          return;
        }
        draft.pins = draft.pins.filter(value => value !== id);
        if (field.checked) draft.pins.push(id);
        updateCount();
        status.textContent = field.checked ? '已选为第 ' + draft.pins.length + ' 个常用入口。' : '已取消固定。';
      });
      const rank = element('small');
      rank.setAttribute('aria-hidden', 'true');
      row.append(field, element('span', label), rank);
      return row;
    }

    function render(entries) {
      ++readTicket;
      save.disabled = privateMode();
      const picking = pane === 'pins';
      // A pending extension refresh must not drop previously saved pins.
      draft.pins = draft.pins.filter(id => entries.has(id) || (!privateMode() && prefs.pins.includes(id)));
      const waiting = draft.pins.some(id => !entries.has(id));
      pins.setAttribute('aria-pressed', String(picking));
      order.setAttribute('aria-pressed', String(pane === 'order'));
      transfer.setAttribute('aria-pressed', String(pane === 'files'));
      const visible = draft.order.filter(group => [...entries.values()].some(item => item.group === group));
      const groupName = id => groups.get(id).querySelector('.nav-gl').textContent.trim();
      if (pane === 'files') {
        const hidden = privateMode();
        hint.textContent = hidden ? '隐私演示期间暂停布局文件操作。' : '导出当前草稿，或从本机导入布局。只包含版本、分组和固定入口标识。';
        choose.disabled = hidden;
        download.disabled = hidden || waiting;
        if (waiting) hint.textContent = '有常用入口暂不可用，保留其位置，待全部可用后再导出。';
        const tools = element('div', '', 'np-transfer');
        tools.append(download, choose, chooser);
        const preview = element('div');
        preview.id = 'nav-prefs-preview';
        if (!hidden) preview.append(element('strong', '分组顺序预览'), element('p', visible.map(groupName).join(' → ')),
          element('strong', '常用入口预览'), element('p', draft.pins.map(id => entries.get(id)?.label || '暂不可用').join(' → ') || '不固定入口'));
        if (waiting) preview.append(button('从草稿移除不可用入口', () => {
          const current = available();
          draft.pins = draft.pins.filter(id => current.has(id));
          render(current);
          status.textContent = '草稿已更新，保存后生效。';
        }));
        list.replaceChildren(tools, preview);
        updateCount();
        return;
      }
      hint.textContent = picking ? '按勾选顺序固定在侧栏顶部。原入口保留，仅在本机保存。'
        : '调整整个分组的位置。会话、圆桌和插件的子菜单会一起移动。';
      if (waiting) hint.textContent += ' 暂不可用的入口保留位置，可恢复默认清除。';
      if (privateMode()) hint.textContent = '隐私演示期间暂停保存和文件操作。';
      const rows = [];
      for (const [index, group] of visible.entries()) {
        const name = groupName(group);
        const row = element('div', '', picking ? 'np-options' : 'np-move');
        row.append(element('strong', name));
        if (picking) {
          for (const [id, item] of entries) if (item.group === group) row.append(option(id, item.label));
        } else {
          row.dataset.navGroup = group;
          for (const step of [-1, 1]) {
            const target = visible[index + step], text = step < 0 ? '上移' : '下移';
            const move = button(text, () => {
              if (!target) return;
              const a = draft.order.indexOf(group), b = draft.order.indexOf(target);
              [draft.order[a], draft.order[b]] = [target, group];
              render(available());
              const moved = list.children[index + step];
              const same = moved.querySelector('[data-step="' + step + '"]');
              (same.disabled ? moved.querySelector('button:enabled') : same)?.focus();
              status.textContent = name + '已移至第 ' + (index + step + 1) + ' 组。';
            });
            move.dataset.step = String(step);
            move.setAttribute('aria-label', text + name + '分组');
            move.disabled = !target;
            row.append(move);
          }
        }
        rows.push(row);
      }
      list.replaceChildren(...rows);
      updateCount();
    }

    function commit() {
      if (!key || !dlg.open || editor?.dlg !== dlg || privateMode()) return;
      const availableNow = available();
      if (draft.pins.some(id => !availableNow.has(id) && !prefs.pins.includes(id))) {
        render(availableNow);
        status.textContent = '可用入口已变化，请重新核对后保存。';
        return;
      }
      try {
        if (JSON.stringify(read()) !== JSON.stringify(prefs)) return reload();
        if (!draft.pins.length && draft.order.every((id, i) => id === defaults[i])) window.localStorage.removeItem(key);
        else window.localStorage.setItem(key, JSON.stringify(draft));
      } catch {
        status.textContent = '无法写入本机存储，请检查浏览器设置。原导航已保留。';
        return;
      }
      prefs = draft;
      dlg.close();
      arrange();
      refresh();
      nav.scrollTop = 0;
    }

    editor = {
      dlg,
      update(entries) {
        const next = JSON.stringify([...entries].map(([id, item]) => [id, item.label]));
        if (next === signature) return;
        if (signature) status.textContent = '可用入口已变化，请重新核对。';
        signature = next;
        render(entries);
      },
      rebase() {
        draft = {order: prefs.order.slice(), pins: prefs.pins.slice()};
        render(available());
        status.textContent = '另一窗口修改了导航，已载入新顺序和常用入口，请重新核对。';
      },
    };
    dlg.addEventListener('close', () => {
      if (editor?.dlg === dlg) editor = null;
      dlg.remove();
    });
    document.body.append(dlg);
    refresh();
    dlg.showModal();
  }

  function reload() {
    try { prefs = read(); } catch { prefs = empty(); }
    arrange();
    refresh();
    editor?.rebase();
  }

  function reset() {
    key = pinSignature = '';
    editor?.dlg.close();
    editor?.dlg.remove();
    editor = null;
    shortcuts?.remove();
    shortcuts = null;
    prefs = empty();
    arrange();
  }

  function sync(profile) {
    if (!profile?.id || profile.is_collaborator || profile.features?.roundtable_only) return reset();
    const next = 'avalon.nav.v1:' + profile.id;
    if (next !== key) {
      reset();
      key = next;
      reload();
    } else refresh();
  }

  const observer = new MutationObserver(refresh);
  for (const [id, group] of groups) {
    observer.observe(group, {subtree: true, attributes: true, childList: id === 'nav-group-extensions',
      attributeFilter: ['hidden', 'disabled', 'inert', 'aria-hidden', 'aria-disabled', 'aria-pressed', 'aria-expanded', 'aria-controls']});
  }
  window.addEventListener('storage', event => {
    if (key && (event.key === key || event.key === null)) reload();
  });
  window.addEventListener('avalon:catalog-privacy', () => {
    editor?.dlg.close();
    refresh();
  });
  window.AvalonNavPreferences = Object.freeze({open, sync, reset});
})();
