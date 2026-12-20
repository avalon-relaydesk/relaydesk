'use strict';

// Only trusted workbench controls can display a manifest or perform an action.
(() => {
  const {node, el, group, note, tag, section, symbol, isPrivate} = window.AvalonCatalogUI;
  const views = {desk: '调度台', roundtable: '圆桌', discussion: '会话', grants: '成员授权'};
  const metrics = {members: '其他成员', roundtables: '参与的圆桌'};
  const actions = {
    install: '安装', update: '更新', rollback: '切换版本', uninstall: '卸载',
    enable: '启用', disable: '停用', authorize: '调整权限',
    page: '打开页面', widget: '查看侧栏组件', navigate: '进入工作台',
  };

  function label(key, manifest) {
    const [type, value] = key.split('.');
    if (key === 'page') return '显示扩展页面';
    if (key === 'widget') return '显示侧栏组件';
    if (type === 'summary') return '读取' + metrics[value] + '数量';
    if (type === 'open') return '允许点击进入' + views[value];
    const spec = manifest?.providers.find(t => t.id === value);
    return spec ? '使用模板 · ' + spec.name : '供应商模板 · ' + value;
  }

  function describe(manifest) {
    const list = [];
    if (manifest.page) {
      list.push('page', ...manifest.page.metrics.map(k => 'summary.' + k), ...manifest.page.links.map(k => 'open.' + k));
    }
    if (manifest.widget) list.push('widget', 'summary.' + manifest.widget.metric);
    return [...new Set([...list, ...manifest.providers.map(t => 'provider.' + t.id)])];
  }

  function scope(key, manifest) {
    if (key === 'page') return manifest.page.title;
    if (key === 'widget') return manifest.widget.label + ' · 点击后读取获准的统计';
    if (key === 'summary.members') return '当前机主可见的人数，不含自己和成员姓名';
    if (key === 'summary.roundtables') return '当前机主最近参与的圆桌数量，最多显示 50 场';
    if (key.startsWith('open.')) return '只能进入指定页面，需要先允许显示扩展页面';
    const spec = manifest.providers.find(t => 'provider.' + t.id === key);
    return spec.base_url + ' · ' + spec.protocols.join(' / ') + (spec.model ? ' · ' + spec.model : '');
  }

  function safeManifest(data) {
    // Reject unexpected fields before sending local files to the owner API.
    const exact = (o, names) => o && typeof o === 'object' && !Array.isArray(o)
      && Object.keys(o).every(key => names.includes(key));
    const strings = values => Array.isArray(values) && values.every(v => typeof v === 'string');
    const names = ['schema', 'id', 'version', 'name', 'description', 'providers'];
    if (data?.schema === 2) names.push('page', 'widget');
    return exact(data, names) && [1, 2].includes(data.schema)
      && strings([data.id, data.version, data.name, data.description])
      && (!('providers' in data) || (Array.isArray(data.providers) && data.providers.every(p =>
        exact(p, ['id', 'name', 'model', 'protocols', 'base_url']) && strings([p.id, p.name, p.model ?? '', p.base_url])
        && !/[?#]/.test(p.base_url) && strings(p.protocols))))
      && (!('page' in data) || (exact(data.page, ['title', 'intro', 'metrics', 'links'])
        && strings([data.page.title, data.page.intro]) && strings(data.page.metrics) && strings(data.page.links)))
      && (!('widget' in data) || (exact(data.widget, ['label', 'metric']) && strings([data.widget.label, data.widget.metric])))
      && !/(?:\bsk-|\bav[mk]_|bearer\s|:\/\/[^/\\\s]*@)/i.test(JSON.stringify(data));
  }

  function create({ui, current, save, open, active, feedback}) {
    const {button, modal} = ui;
    let navSignature = '', pageId = '', painted = '', stamp = 0;
    const allowed = (item, key) => item?.schema === 2 && item.enabled && item.grants.includes(key);
    const valid = (revision, n) => n === stamp && !isPrivate() && active() && current().extensions?.revision === revision;

    async function project(revision, id, surface, fields = {}) {
      try { return await api('/extensions/render', {revision, id, surface, ...fields}); }
      catch (err) {
        if (err.status === 409 || err.status === 403) window.AvalonExtensions.sync();
        throw err;
      }
    }

    function permissionList(manifest, previous, grants) {
      const fields = group('ep-permissions');
      const prior = previous && describe(previous);
      for (const key of describe(manifest)) {
        const item = el(grants ? 'label' : 'div', '', 'ep-permission');
        const name = el('strong', label(key, manifest));
        if (prior && !prior.includes(key)) name.append(tag('新增', 'warn'));
        else if (prior && key.startsWith('provider.') && scope(key, previous) !== scope(key, manifest)) {
          name.append(tag('模板已变化', 'warn'));
        }
        if (grants) {
          const input = el('input');
          input.type = 'checkbox';
          input.dataset.permission = key;
          input.checked = grants.includes(key);
          item.append(input);
        }
        item.append(group('ep-permission-copy', name, el('small', scope(key, manifest))));
        fields.append(item);
      }
      return fields;
    }

    async function review(cfg, ext, rollback = false) {
      const rev = cfg.extensions.revision, n = stamp, version = ui.version;
      const detail = await project(rev, ext.id, 'review');
      if (!valid(rev, n) || ui.version !== version || ui.dialog) return;
      const target = rollback ? detail.previous : detail.manifest;
      if (!target) throw Error('没有可恢复的版本，请刷新。');
      const list = permissionList(target, rollback ? detail.manifest : detail.previous, rollback ? null : ext.grants);
      const contents = [
        note(ext.id + ' · ' + (rollback ? ext.version + ' → ' : '') + target.version + ' · 外部清单'),
        note(rollback ? '恢复此版本会清空全部授权，启停状态保留。可再次切回当前版本。'
          : '只授予需要的能力。取消勾选并保存即可撤销。扩展作者无法获取数据，已有连接和密钥保持不变。'),
      ];
      if (detail.history_hidden) contents.push(note('上一版清单可能含本机凭据，已隐藏。当前版本仍可管理。'));
      if (!rollback) {
        contents.push(group('ep-row', section('逐项授权'), button('取消全部勾选', () => {
          for (const field of list.querySelectorAll('input')) field.checked = false;
        })));
      }
      contents.push(list);
      const dlg = modal((rollback ? '回退版本' : '权限管理') + ' · ' + ext.name, contents,
        rollback ? '确认切换版本' : '保存权限', () => {
          const change = {kind: 'extension', id: ext.id, digest: ext.digest, action: rollback ? 'rollback' : 'authorize'};
          if (!rollback) change.grants = [...list.querySelectorAll('input:checked')].map(x => x.dataset.permission);
          return save(cfg, change, rollback ? '已切换版本，请重新授权。'
            : change.grants.length ? '已保存权限。只会使用本次勾选的能力。' : '已撤销全部权限。');
        }, rollback);
      dlg.dataset.permissionRevision = rev;
      dlg.dataset.permissionId = ext.id;
      dlg.dataset.historyHidden = String(Boolean(detail.history_hidden));
    }

    function preview(cfg, manifest, source) {
      const old = cfg.extensions.items.find(item => item.id === manifest.id);
      const details = [
        tag('外部清单 · 发布者未经审核', 'warn'),
        note(source + ' · ' + manifest.id + ' · ' + (old ? old.version + ' → ' : '') + manifest.version),
        note(manifest.description), section('请求的能力'),
        permissionList(manifest),
      ];
      if (old) {
        const before = old.requested || [];
        const after = describe(manifest);
        const added = after.filter(x => !before.includes(x));
        const removed = before.filter(x => !after.includes(x));
        if (added.length) details.push(note('新增能力 · ' + added.map(k => label(k, manifest)).join('、')));
        if (removed.length) details.push(note('移除能力 · ' + removed.map(k => label(k)).join('、')));
      }
      details.push(note(old ? '更新会保留启停状态并清空授权。可以恢复上一个版本。'
        : '安装后逐项授权。未授权时不会显示页面、组件或模板。'));
      const dlg = modal((old ? '更新' : '安装') + ' · ' + manifest.name, details,
        old ? '更新并复核权限' : '安装后选择权限', async () => {
          const n = stamp;
          await save(cfg, {kind: 'extension', id: manifest.id, action: old ? 'update' : 'install', manifest},
            '已保存清单。可在「已安装」中管理权限。');
          const latest = current();
          const ext = latest.extensions?.items.find(row => row.id === manifest.id);
          if (stamp === n && active() && !isPrivate() && ext?.schema === 2 && !ui.dialog) await review(latest, ext);
        });
      dlg.dataset.permissionRevision = cfg.extensions.revision;
    }

    function controls(cfg, ext, buttons, badges) {
      if (ext.restricted) {
        if (ext.has_grants) buttons.append(button('撤销全部权限', () => modal('确认撤销全部权限',
          [note(ext.id + ' 的所有权限都将撤销，已创建的连接保留。')], '确认撤销', () =>
            save(cfg, {kind: 'extension', id: ext.id, action: 'authorize', digest: ext.digest, grants: []},
              '已撤销此扩展的全部权限。'), true), 'danger-outline'));
        return;
      }
      badges.push(tag(ext.grants.length ? '已授权 ' + ext.grants.length + '/' + ext.requested.length : '未授权'));
      if (allowed(ext, 'page')) buttons.append(button('打开页面', () => open('installed', {pageId: ext.id}), 'primary'));
      buttons.append(button('权限管理', () => review(cfg, ext), ext.grants.length ? 'quiet' : 'primary'));
      if (ext.previous_version) buttons.append(button('切换版本', () => review(cfg, ext, true)));
    }

    async function audit() {
      const n = stamp, version = ui.version, revision = current().extensions?.revision;
      const {events} = await api('/extensions/audit');
      if (!valid(revision, n) || ui.version !== version || ui.dialog) return;
      const entries = [note('最近 128 项本机记录，包括权限变更和已执行的页面、组件及跳转。不记录正文、密钥或统计数值。')];
      for (const event of events) {
        const parts = [['授予', event.added], ['撤销', event.removed], ['使用', event.used]];
        const time = new Date(event.at).toLocaleString('zh-CN', {hour12: false});
        const entry = group('ep-event', group('ep-row', el('strong', actions[event.action]), el('small', time)),
          note(event.id + ' · ' + event.version));
        for (const [title, rights] of parts) {
          if (rights.length) entry.append(note(title + ' · ' + rights.map(k => label(k)).join('、')));
        }
        entries.push(entry);
      }
      if (!events.length) entries.push(note('还没有使用需要授权的第三方扩展。'));
      const dlg = modal('权限与使用记录', entries, '关闭', ui.close);
      dlg.querySelector('.dialog-actions button[type=button]').remove();
    }

    function clearPage() {
      ++stamp;
      painted = pageId = '';
      node('extension-user-page')?.remove();
      node('extension-directory').hidden = false;
      const url = new URL(location.href);
      if (url.searchParams.has('extensionId')) {
        url.searchParams.delete('extensionId');
        history.replaceState(null, '', url);
      }
    }

    function paintPage(ext, revision) {
      if (!active() || !pageId || !revision) return;
      if (!allowed(ext, 'page')) {
        clearPage();
        feedback('页面已停用、卸载或需要重新授权。', true);
        return;
      }
      if (painted === revision) return;
      painted = revision;
      const n = ++stamp, root = el('section', '', 'ep-page');
      root.id = 'extension-user-page';
      root.dataset.pluginPage = ext.id;
      node('extension-user-page')?.remove();
      const directory = node('extension-directory');
      directory.hidden = true;
      directory.before(root);
      const url = new URL(location.href);
      url.searchParams.set('extensionId', ext.id);
      history.replaceState(null, '', url);
      const back = button('返回已安装', () => open('installed'));
      const refresh = button('刷新统计', () => { painted = ''; paintPage(ext, revision); });
      const content = group('ep-body', note('正在读取获准的内容…'));
      root.append(group('ep-row', group('gc-line', tag('第三方页面'), note(ext.id + ' · ' + ext.version)),
        group('gc-actions', refresh, back)), content);
      const currentPage = () => valid(revision, n) && root.isConnected;
      const problem = err => {
        if (currentPage()) content.replaceChildren(note(err.message || '读取失败，请刷新后重试。'));
      };
      project(revision, ext.id, 'page').then(data => {
        if (!currentPage()) return;
        content.replaceChildren(el('h2', data.title), note(data.intro));
        const stats = group('ep-metrics');
        for (const [key, value] of Object.entries(data.metrics)) {
          stats.append(group('gc-stat', el('small', metrics[key]), el('strong', String(value)),
            note(key === 'members' ? '机主可见，不含自己' : '最近参与的 50 场以内')));
        }
        const links = group('gc-actions');
        for (const target of data.links) {
          if (!Object.hasOwn(views, target)) continue;
          links.append(button('进入' + views[target], async () => {
            if (!currentPage()) return;
            try {
              const result = await project(revision, ext.id, 'navigate', {target});
              if (currentPage() && result.target === target) setView(target);
            } catch (err) { problem(err); }
          }));
        }
        if (stats.childElementCount) content.append(stats);
        if (links.childElementCount) content.append(links);
        if (ext.grants.length < ext.requested.length) {
          content.append(note('部分能力尚未授权，可返回「已安装」调整。'));
        }
      }).catch(problem);
    }

    function sync(catalog, show) {
      const enabled = show && !isPrivate() && catalog;
      const rev = enabled?.revision;
      const dialogRevision = ui.dialog?.dataset.permissionRevision;
      const dialogId = ui.dialog?.dataset.permissionId;
      const visible = dialogId && catalog?.items.find(item => item.id === dialogId);
      if (dialogRevision && (dialogRevision !== rev || (dialogId && (!visible || visible.restricted ||
          ui.dialog.dataset.historyHidden !== String(Boolean(visible.history_hidden)))))) {
        ui.close();
        feedback('扩展版本已变化，请重新核对权限。', true);
      }
      if (!enabled && pageId && (isPrivate() || !show || painted)) clearPage();
      const items = enabled ? catalog.items.filter(ext => ext.schema === 2 && ext.enabled) : [];
      if (pageId) paintPage(items.find(x => x.id === pageId), rev);
      const signature = JSON.stringify([rev, pageId, items.map(x => x.id)]);
      if (navSignature === signature) return;
      navSignature = signature;
      node('extension-user-nav')?.remove();
      const nav = group('ep-nav');
      nav.id = 'extension-user-nav';
      for (const ext of items) {
        if (allowed(ext, 'page')) {
          const page = button('', () => open('installed', {pageId: ext.id}), 'nav-main-btn');
          page.dataset.extensionPage = ext.id;
          page.setAttribute('aria-pressed', String(pageId === ext.id));
          page.append(symbol(ext.id), el('span', ext.name, 'nav-label'));
          page.title = '第三方页面 · ' + ext.name;
          nav.append(page);
        }
        if (allowed(ext, 'widget')) {
          const value = el('span', '查看', 'ep-count');
          const widget = button('', async () => {
            if (!widget.isConnected || isPrivate()) return;
            value.textContent = '…';
            try {
              const result = await project(rev, ext.id, 'widget');
              if (!widget.isConnected || isPrivate() || rev !== current().extensions?.revision) return;
              const [metric] = Object.entries(result.metrics);
              value.textContent = metric ? String(metric[1]) : '未授权';
              widget.title = metric ? metrics[metric[0]] + ' · ' + metric[1] + ' · 点击刷新' : '请在已安装中授予统计权限';
            } catch {
              if (widget.isConnected) value.textContent = '不可用';
            }
          }, 'nav-main-btn');
          widget.dataset.extensionWidget = ext.id;
          widget.title = '第三方组件 · 点击查看已授权统计';
          widget.append(symbol(ext.id), el('span', ext.widget_label, 'nav-label'), value);
          nav.append(widget);
        }
      }
      if (nav.childElementCount) node('workspace-extension-nav').after(nav);
    }

    return {
      controls, audit, preview, sync,
      request(id) { pageId = id || ''; },
      leave() { clearPage(); navSignature = ''; },
      reset() { clearPage(); navSignature = ''; node('extension-user-nav')?.remove(); },
    };
  }

  window.AvalonExtensionPermissions = Object.freeze({create, safeManifest});
})();
