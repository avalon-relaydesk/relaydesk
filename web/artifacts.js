// Owner-only delivery index. References are inert text, never paths to resolve.
(() => {
  'use strict';

  const root = () => document.getElementById('artifacts-view');
  let page = null;

  function el(tag, text, cls) {
    const node = document.createElement(tag);
    if (text != null) node.textContent = text;
    if (cls) node.className = cls;
    return node;
  }

  function button(label, click, cls = 'quiet') {
    const node = el('button', label, cls);
    node.type = 'button';
    node.onclick = click;
    return node;
  }

  function reset() {
    page = null;
    root()?.replaceChildren();
  }

  function allowed(ctx) {
    return ctx.me?.is_owner === true && !ctx.me.features?.roundtable_only &&
      ctx.me.features?.workspace_data === true && !ctx.me.is_collaborator &&
      !ctx.privacy && !window.AvalonCatalogUI?.isPrivate?.() && ctx.active();
  }

  function unavailable(message = '当前身份无法查看成果，请核对本机机主登录状态。') {
    reset();
    const retry = button('刷新列表', () => window.AvalonData?.refresh());
    root()?.replaceChildren(header(retry), el('p', message, 'muted'));
  }

  function sameAccess(p, ctx) {
    return p.owner === ctx.me.id && p.scopes === JSON.stringify(ctx.me.scopes);
  }

  function inScope(p, item) {
    const scopes = p.ctx.me.scopes;
    return !Array.isArray(scopes) || scopes.includes(item.scope);
  }

  function current(p, serial = p.serial) {
    return page === p && p.serial === serial && allowed(p.ctx) && sameAccess(p, p.ctx);
  }

  function header(...buttons) {
    const bar = el('header', null, 'section-head');
    const actions = el('div', null, 'head-actions');
    actions.append(...buttons);
    const catalog = window.AvalonCatalogUI;
    if (catalog?.setPrivacy) {
      const shield = button(catalog.isPrivate() ? '退出隐私演示' : '隐私演示模式', () => {
        if (shield.isConnected !== false) catalog.setPrivacy(!catalog.isPrivate());
      });
      shield.setAttribute('aria-pressed', String(catalog.isPrivate()));
      actions.append(shield);
    }
    bar.append(el('h1', '交付成果'), actions);
    return bar;
  }

  function mount(ctx) {
    const p = {ctx, owner: ctx.me.id, scopes: JSON.stringify(ctx.me.scopes),
      serial: 0, query: '', cursor: null, ids: new Set(), loading: false};
    const form = el('form', null, 'gc-bar');
    form.setAttribute('role', 'search');
    p.count = el('h2', '最近交付');
    p.input = el('input');
    p.input.type = 'search';
    p.input.maxLength = 128;
    p.input.autocomplete = 'off';
    p.input.placeholder = '名称、会话、项目或交付方 ID';
    p.input.setAttribute('aria-label', '按名称、会话、项目或交付方 ID 搜索成果');
    const submit = el('button', '搜索', 'primary');
    submit.type = 'submit';
    const clear = button('清空', () => {
      p.input.value = '';
      p.input.focus();
      load(p, '');
    });
    clear.hidden = true;
    p.input.oninput = () => { clear.hidden = !p.input.value && !p.query; };
    form.onsubmit = event => {
      event.preventDefault();
      load(p, p.input.value.trim());
    };
    form.append(p.count, p.input, submit, clear);
    p.index = el('section', null, 'desk-work');
    p.status = el('p', '', 'muted');
    p.status.setAttribute('role', 'status');
    p.list = el('div', null, 'data-list');
    p.more = button('加载更多', () => load(p, p.query, true));
    p.more.hidden = true;
    p.index.append(form, p.list, p.status, p.more);
    p.detail = el('section', null, 'desk-work');
    p.detail.hidden = true;
    p.reload = button('刷新', () => load(p, p.query));
    p.back = button('返回列表', () => {
      if (!current(p)) return;
      p.serial++;
      p.detail.hidden = p.back.hidden = true;
      p.detail.replaceChildren();
      p.index.hidden = p.reload.hidden = false;
      root().scrollTop = p.scroll;
      p.origin?.focus({preventScroll: true});
    });
    p.back.hidden = true;
    root().replaceChildren(header(p.reload, p.back), p.index, p.detail);
    return p;
  }

  function metadata(ctx, item) {
    const name = item.actor && ctx.name(item.actor);
    const actor = name && name !== item.actor ? name + '（' + item.actor + '）' : item.actor;
    return [actor, item.project || item.scope, item.thread_title].filter(Boolean).join(' · ');
  }

  function row(p, item) {
    const link = button(null, () => open(p, item.id, link), 'data-row');
    if (typeof window.svgGlyph === 'function') link.append(window.svgGlyph(item.has_body ? 'icon-file-check' : 'icon-link'));
    const copy = el('span', null, 'data-copy');
    const summary = [metadata(p.ctx, item), item.has_body ? '' : '仅引用'].filter(Boolean).join(' · ');
    copy.append(el('strong', item.name || '未命名成果'), el('small', summary));
    link.append(copy, el('span', p.ctx.time(item.at), 'data-meta'));
    return link;
  }

  async function load(p, query, append = false, background = false) {
    if (!current(p) || !p.detail.hidden || (append && (p.loading || !p.cursor))) return;
    const serial = ++p.serial;
    const params = new URLSearchParams({limit: '24'});
    if (append) params.set('before', p.cursor);
    if (query) params.set('q', query);
    p.loading = p.more.disabled = true;
    if (!background) p.status.textContent = append ? '正在加载更多成果…' : '正在读取交付成果…';
    try {
      const data = await p.ctx.api('/artifacts?' + params);
      if (!current(p, serial)) return;
      if (!Array.isArray(data?.items) || data.items.some(item => !item?.id)) throw Error();
      if (data.items.some(item => !inScope(p, item))) return unavailable();
      const signature = JSON.stringify([query, data.items, data.next_cursor]);
      if (append || signature !== p.signature) {
        if (!append) {
          p.list.replaceChildren();
          p.ids.clear();
        }
        for (const item of data.items) {
          if (p.ids.has(item.id)) continue;
          p.list.append(row(p, item));
          p.ids.add(item.id);
        }
        p.signature = append ? null : signature;
        p.paged = append;
        p.query = query;
        p.cursor = append && data.next_cursor === p.cursor ? null : data.next_cursor;
        p.more.hidden = !p.cursor;
        p.count.textContent = (query ? '搜索结果' : '最近交付') + (p.ids.size ? ' · ' + p.ids.size + ' 项' : '');
      }
      p.input.oninput();
      p.status.textContent = p.ids.size ? '' : query
        ? '没有找到匹配的成果。试试其他关键词，或清空搜索查看全部。'
        : '暂无交付成果。任务回执中的正文和成果引用会显示在这里。';
    } catch (error) {
      if (!current(p, serial)) return;
      if (error?.status === 401 || error?.status === 403) return unavailable();
      if (append && error?.status === 400) {
        p.more.hidden = true;
        p.status.textContent = '成果列表已变化，请刷新后继续。';
        return;
      }
      p.status.textContent = append ? '加载失败，请再次点击「加载更多」。'
        : (p.ids.size ? '列表未更新。' : '') + '读取失败，请重试或缩短搜索词。';
    } finally {
      if (current(p, serial)) p.loading = p.more.disabled = false;
    }
  }

  const FORMAT_LIMIT = 96 * 1024;
  const PART = 24 * 1024;
  const MAX_COLUMNS = 24;
  const MAX_ROWS = 201;
  const MAX_CELLS = 1400;

  function identify(node, id) {
    node.setAttribute('id', 'artifact-' + id);
    return node;
  }

  function prettyJson(text) {
    // Validate the grammar, then indent the original tokens. A JS number round
    // trip would silently change long identifiers, precision and duplicate keys.
    try { JSON.parse(text); } catch { return null; }
    let output = '', depth = 0, previous = '', count = 0;
    for (const [token] of text.matchAll(/"(?:\\.|[^"\\])*"|[{}\[\],:]|[^\s{}\[\],:"]+/gu)) {
      const opening = token === '{' || token === '[';
      const closing = token === '}' || token === ']';
      const afterOpen = previous === '{' || previous === '[';
      if (closing) depth--;
      if (previous === ',' || afterOpen !== closing) output += '\n' + '  '.repeat(depth);
      if (previous === ':') output += ' ';
      output += token;
      if (opening) depth++;
      if (depth > 24 || output.length > 256 * 1024 || ++count > 8192) return null;
      previous = token;
    }
    return {label: 'JSON 格式化', json: output};
  }

  function delimited(text, delimiter) {
    const rows = [];
    let cells = [], value = '', quoted = false, closed = false;
    for (let i = 0; i <= text.length; i++) {
      const c = text[i];
      if (quoted) {
        if (c === undefined) return null;
        if (c !== '"') value += c;
        else if (text[i + 1] === '"') { value += '"'; i++; }
        else { quoted = false; closed = true; }
      } else if (c === delimiter || c === '\r' || c === '\n' || c === undefined) {
        if (c === undefined && !cells.length && !value && !closed) break;
        cells.push(value);
        if (cells.length > MAX_COLUMNS) return null;
        value = '';
        closed = false;
        if (c === delimiter) continue;
        if (cells.length < 2 || (rows.length && cells.length !== rows[0].length)) return null;
        rows.push(cells);
        if (rows.length > MAX_ROWS || rows.length * cells.length > MAX_CELLS) return null;
        cells = [];
        if (c === '\r' && text[i + 1] === '\n') i++;
      } else if (closed) return null;
      else if (c === '"') {
        if (value) return null;
        quoted = true;
      } else value += c;
    }
    return rows.length >= 2 ? {label: delimiter === ',' ? 'CSV 表格' : 'TSV 表格', rows} : null;
  }

  function pipes(line) {
    const source = line.trim();
    const cells = [];
    let cell = '';
    for (let i = source.startsWith('|') ? 1 : 0; i < source.length; i++) {
      if (source[i] === '\\' && source[i + 1] === '|') cell += source[++i];
      else if (source[i] === '|') {
        cells.push(cell.trim());
        if (cells.length > MAX_COLUMNS) return [];
        cell = '';
      } else cell += source[i];
    }
    if (cell || !source.endsWith('|')) cells.push(cell.trim());
    return cells;
  }

  function markdown(text) {
    const lines = text.split(/\r\n?|\n/);
    let fence = '';
    for (let i = 0; i < lines.length - 2; i++) {
      const marker = /^ {0,3}(\x60{3,}|~{3,})/.exec(lines[i])?.[1];
      if (marker) {
        if (!fence) fence = marker;
        else if (marker.startsWith(fence)) fence = '';
        continue;
      }
      if (fence || !lines[i].includes('|') || !lines[i + 1].includes('|')) continue;
      const rule = pipes(lines[i + 1]);
      if (rule.length < 2 || rule.length > MAX_COLUMNS || !rule.every(v => /^:?-{3,}:?$/.test(v))) continue;
      const rows = [pipes(lines[i])];
      if (rows[0].length !== rule.length) continue;
      let j = i + 2;
      for (; j < lines.length && lines[j].includes('|'); j++) {
        const row = pipes(lines[j]);
        if (row.length !== rule.length) return null;
        rows.push(row);
        if (rows.length > MAX_ROWS || rows.length * rule.length > MAX_CELLS) return null;
      }
      if (rows.length > 1) return {label: 'Markdown 表格', rows,
        before: lines.slice(0, i).join('\n'), after: lines.slice(j).join('\n')};
    }
    return null;
  }

  function format(text, name) {
    if (text.length > FORMAT_LIMIT) return null;
    const input = text.replace(/^\uFEFF/, '');
    if (/\.csv$/i.test(name)) return delimited(input, ',');
    if (/\.tsv$/i.test(name)) return delimited(input, '\t');
    if (/^\s*[\[{]/.test(input)) {
      const json = prettyJson(input);
      if (json || /\.json$/i.test(name)) return json;
    }
    return input.includes('|') ? markdown(input) : null;
  }

  function structured(view) {
    if (view.json) return el('pre', view.json, 'data-preview');
    const holder = el('div');
    const wrap = el('div', null, 'md-table-wrap');
    wrap.tabIndex = 0;
    wrap.setAttribute('role', 'region');
    wrap.setAttribute('aria-label', view.label + '，可滚动查看');
    const table = el('table', null, 'md-table');
    const head = el('thead');
    const body = el('tbody');
    for (const [index, values] of view.rows.entries()) {
      const row = el('tr');
      for (const value of values) {
        const cell = el(index ? 'td' : 'th', value);
        if (!index) cell.scope = 'col';
        row.append(cell);
      }
      (index ? body : head).append(row);
    }
    table.append(head, body);
    wrap.append(table);
    if (view.before) holder.append(el('pre', view.before, 'data-preview'));
    holder.append(wrap);
    if (view.after) holder.append(el('pre', view.after, 'data-preview'));
    return holder;
  }

  // Keep surrogate pairs and CRLF together when paging a large receipt.
  function boundary(text, offset) {
    if (offset <= 0) return 0;
    if (offset >= text.length) return text.length;
    return (text[offset - 1] === '\r' && text[offset] === '\n') ||
      (/[\uD800-\uDBFF]/.test(text[offset - 1]) && /[\uDC00-\uDFFF]/.test(text[offset])) ? offset - 1 : offset;
  }

  function review(text, name, live) {
    const view = format(text, name);
    const panel = identify(el('div'), 'review');
    const bar = el('div', null, 'data-actions');
    const picker = el('div', null, 'segmented');
    const input = identify(el('input'), 'find');
    input.type = 'search';
    input.maxLength = 128;
    input.autocomplete = 'off';
    input.spellcheck = false;
    input.placeholder = '在原文中查找';
    input.setAttribute('aria-label', '在原文中查找，区分大小写');
    const status = identify(el('small', '', 'muted'), 'search-state');
    status.setAttribute('role', 'status');
    const content = identify(el('div'), 'content');
    const pages = Math.max(1, Math.ceil(text.length / PART));
    let formatted = !!view, part = 0, hit = -1, needle = '', positions = [];
    const pretty = identify(button(view?.label || '预览', () => {
      if (!live()) return;
      input.value = needle = '';
      formatted = true;
      hit = -1;
      draw();
    }), 'structured');
    const original = identify(button('原文', () => { if (live()) { formatted = false; draw(); } }), 'raw');
    if (view) {
      picker.append(pretty, original);
      bar.append(picker);
    }
    const previous = identify(button('上一处', () => seek(-1)), 'prev-hit');
    const next = identify(button('下一处', () => seek(1)), 'next-hit');
    bar.append(input, previous, next);
    const pager = el('div', null, 'data-actions');
    const partLabel = el('small', '', 'muted');
    const move = delta => {
      if (!live() || part + delta < 0 || part + delta >= pages) return;
      part += delta;
      draw();
    };
    const prevPart = identify(button('上一段', () => move(-1)), 'prev-part');
    const nextPart = identify(button('下一段', () => move(1)), 'next-part');
    pager.append(prevPart, partLabel, nextPart);
    panel.append(bar, status, pager, content);

    function draw() {
      pretty.setAttribute('aria-pressed', String(formatted));
      original.setAttribute('aria-pressed', String(!formatted));
      previous.disabled = next.disabled = !needle || positions.length < 2;
      pager.hidden = formatted || hit >= 0 || pages < 2;
      partLabel.textContent = '原文第 ' + (part + 1) + ' / ' + pages + ' 段';
      prevPart.disabled = part === 0;
      nextPart.disabled = part === pages - 1;
      if (formatted) {
        const info = view.rows ? (view.rows.length - 1) + ' 行数据 · ' + view.rows[0].length + ' 列 · 首行作表头' : '保留原始数值和键名';
        status.textContent = info + '。查找、复制和下载均使用原文。';
        content.replaceChildren(structured(view));
        return;
      }
      const pre = el('pre', null, 'data-preview');
      pre.tabIndex = 0;
      content.replaceChildren(pre);
      if (hit < 0) {
        pre.textContent = text.slice(boundary(text, part * PART), boundary(text, (part + 1) * PART));
        status.textContent = needle ? '未找到匹配文本。查找区分大小写。'
          : pages > 1 ? '原文分段显示，查找、复制和下载覆盖全文。'
          : !view && /\.(?:csv|tsv|json)$/i.test(name) ? '未识别出可安全展示的结构，已保留原文。' : '原文 · 仅按文本显示';
        return;
      }
      const start = boundary(text, Math.max(0, Math.min(hit - PART / 2, text.length - PART)));
      const end = boundary(text, start + PART);
      const mark = el('mark', text.slice(hit, hit + needle.length));
      pre.append(document.createTextNode(text.slice(start, hit)), mark,
        document.createTextNode(text.slice(hit + needle.length, end)));
      status.textContent = (positions.length > 1000 ? '超过 1,000 处匹配' :
        '第 ' + (positions.indexOf(hit) + 1) + ' / ' + positions.length + ' 处') +
        (pages > 1 ? ' · 显示命中附近原文' : '') + ' · Enter 下一处，Shift + Enter 上一处';
      if (mark.getBoundingClientRect) {
        pre.scrollTop = Math.max(0, mark.getBoundingClientRect().top - pre.getBoundingClientRect().top - pre.clientHeight / 2);
      }
    }

    function seek(step) {
      if (!live() || !needle || hit < 0) return;
      const found = step < 0 ? (hit ? text.lastIndexOf(needle, hit - 1) : -1) : text.indexOf(needle, hit + 1);
      hit = found >= 0 ? found : step < 0 ? text.lastIndexOf(needle) : positions[0];
      part = Math.floor(hit / PART);
      draw();
    }

    input.oninput = () => {
      if (!live()) return;
      needle = input.value.slice(0, 128);
      if (needle) formatted = false;
      positions = [];
      // Bound counting and highlighting. Next/previous still cover the whole text.
      if (needle) {
        for (let i = text.indexOf(needle); i >= 0 && positions.length <= 1000; i = text.indexOf(needle, i + 1)) {
          positions.push(i);
        }
      }
      hit = positions[0] ?? -1;
      if (hit >= 0) part = Math.floor(hit / PART);
      draw();
    };
    input.onkeydown = event => {
      if (event.key !== 'Enter' || event.isComposing) return;
      event.preventDefault();
      seek(event.shiftKey ? -1 : 1);
    };
    draw();
    return panel;
  }

  function transferActions(p, item, text, body, live, actions, status) {
    let busy = false;
    const copy = identify(button(body ? '复制正文' : '复制引用', () => transfer(false)), 'copy');
    const save = identify(button('下载正文 .txt', () => transfer(true)), 'export');
    actions.append(copy);
    if (body) actions.append(save);
    async function transfer(download) {
      if (!live() || busy) return;
      busy = save.disabled = copy.disabled = true;
      status.textContent = '正在核对原始回执和查看权限…';
      let checked = false;
      try {
        const {item: fresh} = await p.ctx.api('/artifacts/' + encodeURIComponent(item.id));
        if (!live()) return;
        if (!fresh || fresh.id !== item.id || fresh.thread_id !== item.thread_id ||
            fresh.scope !== item.scope || fresh.name !== item.name || fresh.body !== item.body ||
            fresh.reference !== item.reference) {
          unavailable('成果或权限已变化，操作已取消。请重新打开该成果。');
          return;
        }
        checked = true;
        if (download) {
          const name = String(item.name || '').split(/[\\/]/).pop().replace(/\.[^.]*$/, '')
            .replace(/[^\p{L}\p{N}_.-]/gu, '_').slice(0, 64);
          await p.ctx.download((name || '交付成果') + '.txt', text);
        } else if (typeof window.copyTextSafe === 'function') await window.copyTextSafe(text);
        else await navigator.clipboard.writeText(text);
        if (live()) status.textContent = download ? '已请求下载完整原文（UTF-8 纯文本）。' : '已复制。';
      } catch (error) {
        if (!live()) return;
        if (!checked && [401, 403, 404].includes(error?.status)) {
          unavailable('成果不可见或权限已变化，操作已取消。');
        } else status.textContent = !checked ? '暂时无法核对查看权限，操作已取消，请重试。'
          : download ? '下载未完成，请重试或复制正文。' : '剪贴板不可用，请选中文本手动复制。';
      } finally {
        busy = save.disabled = copy.disabled = false;
      }
    }
  }

  async function open(p, id, origin) {
    if (!current(p)) return;
    const serial = ++p.serial;
    const live = () => current(p, serial);
    p.origin = origin;
    if (p.detail.hidden) p.scroll = root().scrollTop;
    if (p.loading) p.status.textContent = '';
    p.loading = p.more.disabled = false;
    p.index.hidden = p.reload.hidden = true;
    p.detail.hidden = p.back.hidden = false;
    p.detail.replaceChildren(el('p', '正在读取成果…', 'muted'));
    root().scrollTop = 0;
    p.back.focus({preventScroll: true});
    try {
      const data = await p.ctx.api('/artifacts/' + encodeURIComponent(id));
      if (!live()) return;
      const item = data?.item;
      if (!item || item.id !== id || !item.thread_id) throw Error();
      if (!inScope(p, item)) return unavailable();
      const body = typeof item.body === 'string';
      const text = body ? item.body : item.reference;
      const title = el('div', null, 'gc-bar');
      title.append(el('h2', item.name || '未命名成果'));
      const info = el('p', [metadata(p.ctx, item), p.ctx.time(item.at)].filter(Boolean).join(' · '), 'muted');
      const actions = el('div', null, 'data-actions');
      const source = identify(el('span'), 'source');
      p.ctx.sourceLink(source, item, live, item.id);
      actions.append(source);
      const status = el('p', '', 'muted');
      status.setAttribute('role', 'status');
      if (typeof text === 'string' && text) transferActions(p, item, text, body, live, actions, status);
      p.detail.replaceChildren(title, info, actions, status);
      if (body && text) p.detail.append(review(text, item.name, live));
      else {
        const note = body ? '正文为空' : '仅有成果引用，未附正文。' +
          (text?.length > PART ? '仅显示引用开头，可复制完整引用。' : '');
        p.detail.append(el('p', note, 'muted'));
        if (text) p.detail.append(el('pre', text.slice(0, boundary(text, PART)), 'data-preview'));
      }
    } catch (error) {
      if (!live()) return;
      if (error?.status === 401 || error?.status === 403) return unavailable();
      p.detail.replaceChildren(el('p', error?.status === 404 ? '成果已不可用，请返回列表刷新。' : '暂时无法读取这份成果。', 'muted'),
        button('重试', () => { if (live()) open(p, id, origin); }));
    }
  }

  async function refresh(ctx) {
    if (!root()) return;
    if (!allowed(ctx)) {
      reset();
      if (ctx.me?.is_owner && ctx.privacy && ctx.active()) {
        root().replaceChildren(header(), el('p', '隐私模式已隐藏交付成果。', 'muted'));
      }
      return;
    }
    if (!page || !sameAccess(page, ctx)) {
      page = mount(ctx);
      return load(page, '');
    }
    page.ctx = ctx;
    // Periodic refresh must leave a preview, a search draft and paged results intact.
    if (!page.detail.hidden || page.loading || page.paged || document.activeElement === page.input ||
        page.input.value.trim() !== page.query) return;
    return load(page, page.query, false, true);
  }

  window.AvalonArtifacts = {refresh, reset};
})();
