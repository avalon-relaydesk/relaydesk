'use strict';

/* Avalon v3.4 Strict-CSP Pure-DOM Markdown & Syntax Renderer (web/markdown.js)
 * Powered offline by marked.lexer() (MIT) + Prism.tokenize() (MIT).
 * Exports window.AvalonMarkdown = Object.freeze({ render(text, container) }).
 *
 * Security & CSP Guarantees:
 *   - Uses ONLY document.createElement + document.createTextNode + textContent.
 *   - Zero raw HTML DOM injection, document.write, or dynamic evaluation.
 *   - Zero inline style property mutations or inline style attributes.
 *   - Escapes all raw HTML tokens as plain text nodes.
 *   - Strict http:/https: protocol validation via URL parser for all links.
 */
(() => {
  const MAX_BLOCK_DEPTH = 8;
  const MAX_PRISM_CHARS = 24000;
  const MAX_PRISM_LINES = 400;

  const LANG_ALIASES = Object.freeze(Object.assign(Object.create(null), {
    py: 'python',
    python3: 'python',
    js: 'javascript',
    jsx: 'javascript',
    mjs: 'javascript',
    cjs: 'javascript',
    ts: 'typescript',
    tsx: 'typescript',
    sh: 'bash',
    shell: 'bash',
    zsh: 'bash',
    console: 'bash',
    c: 'clike',
    cpp: 'clike',
    'c++': 'clike',
    java: 'clike',
    cs: 'clike',
    csharp: 'clike',
    jsonc: 'json',
    patch: 'diff',
    scss: 'css',
    less: 'css',
  }));

  function makeEl(tag, text, cls) {
    const node = document.createElement(tag);
    if (text !== undefined && text !== null && text !== '') {
      node.textContent = text;
    }
    if (cls) node.className = cls;
    return node;
  }

  function normalizeLang(raw) {
    const token = String(raw || '').trim().toLowerCase().split(/\s+/)[0] || '';
    const cleaned = token.replace(/[^a-z0-9_+#.-]/g, '');
    if (!cleaned) return '';
    return Object.hasOwn(LANG_ALIASES, cleaned) ? LANG_ALIASES[cleaned] : cleaned;
  }

  function validateHttpUrl(raw) {
    const trimmed = String(raw || '').trim();
    if (!trimmed) return null;
    try {
      const parsed = new URL(trimmed);
      if (parsed.protocol === 'http:' || parsed.protocol === 'https:') {
        return parsed.href;
      }
    } catch {
      /* reject malformed or non-http schemes such as javascript: or data: */
    }
    return null;
  }

  async function writeCodeToClipboard(code) {
    const str = String(code ?? '');
    const nativeCopy = window.__AVALON_NATIVE__?.copyText;
    if (typeof nativeCopy === 'function') {
      try {
        const res = await nativeCopy(str);
        if (res !== false) return true;
      } catch {
        /* fall through to navigator.clipboard */
      }
    }
    if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
      try {
        await navigator.clipboard.writeText(str);
        return true;
      } catch {
        return false;
      }
    }
    return false;
  }

  function appendPrismTokens(tokens, parent) {
    if (!Array.isArray(tokens)) {
      if (tokens !== undefined && tokens !== null) {
        parent.append(document.createTextNode(String(tokens)));
      }
      return;
    }
    for (const item of tokens) {
      if (typeof item === 'string') {
        parent.append(document.createTextNode(item));
      } else if (item && typeof item === 'object') {
        const span = document.createElement('span');
        const classes = ['token'];
        if (item.type) classes.push(String(item.type));
        if (Array.isArray(item.alias)) {
          for (const a of item.alias) if (a) classes.push(String(a));
        } else if (item.alias) {
          classes.push(String(item.alias));
        }
        span.className = classes.join(' ');
        if (Array.isArray(item.content)) {
          appendPrismTokens(item.content, span);
        } else if (item.content && typeof item.content === 'object') {
          appendPrismTokens([item.content], span);
        } else {
          span.textContent = String(item.content ?? '');
        }
        parent.append(span);
      }
    }
  }

  function buildCodeBlock(lang, codeText) {
    const normLang = normalizeLang(lang);
    const displayLang = normLang || String(lang || '').trim() || 'text';
    const wrap = makeEl('div', '', 'md-code-block');
    const head = makeEl('div', '', 'md-code-head');
    const langTag = makeEl('span', displayLang, 'md-code-lang');

    const copyBtn = makeEl('button', '复制', 'md-code-copy');
    copyBtn.type = 'button';
    copyBtn.setAttribute('aria-label', '复制代码块');
    let resetTimer = 0;
    copyBtn.addEventListener('click', async ev => {
      ev.stopPropagation();
      const ok = await writeCodeToClipboard(codeText);
      if (!ok) return;
      clearTimeout(resetTimer);
      copyBtn.dataset.copied = '1';
      copyBtn.textContent = '已复制';
      resetTimer = setTimeout(() => {
        delete copyBtn.dataset.copied;
        copyBtn.textContent = '复制';
      }, 1800);
    });

    head.append(langTag, copyBtn);
    const langClass = normLang ? ` language-${normLang}` : '';
    const pre = makeEl('pre', '', `md-code-pre${langClass}`);
    const code = makeEl('code', '', `md-code-content${langClass}`);
    const textVal = String(codeText ?? '');
    const langs = window.Prism?.languages;
    const candidate = (normLang && langs && Object.hasOwn(langs, normLang)) ? langs[normLang] : null;
    const grammar = (candidate && typeof candidate === 'object') ? candidate : null;
    const tooLargeForPrism = textVal.length > MAX_PRISM_CHARS || (textVal.split('\n').length > MAX_PRISM_LINES);
    if (grammar && !tooLargeForPrism && typeof window.Prism?.tokenize === 'function') {
      try {
        const prismTokens = window.Prism.tokenize(textVal, grammar);
        appendPrismTokens(prismTokens, code);
      } catch {
        code.textContent = textVal;
      }
    } else {
      code.textContent = textVal;
    }
    pre.append(code);
    wrap.append(head, pre);
    return wrap;
  }

  function createSafeLink(label, href, tokens, depth) {
    const a = document.createElement('a');
    a.className = 'md-link';
    a.href = href;
    a.target = '_blank';
    a.rel = 'noopener noreferrer';
    if (Array.isArray(tokens) && tokens.length) {
      renderInlineTokens(tokens, a, depth + 1, true);
    } else {
      a.textContent = label;
    }
    return a;
  }

  function isMentionBoundary(prevChar) {
    if (!prevChar) return true;
    return /[\s(\[{（【,，;；:：!！?？、/—–-]/.test(prevChar);
  }

  function appendTextWithMentionsAndLinks(src, parent, inLink = false) {
    const text = String(src || '');
    if (!text) return;
    const rx = inLink
      ? /@([A-Za-z0-9][A-Za-z0-9_.-]{0,47}|[\u4e00-\u9fff][A-Za-z0-9_\u4e00-\u9fff-]{0,31})/g
      : /https?:\/\/[^\s<>[\]"']+|@([A-Za-z0-9][A-Za-z0-9_.-]{0,47}|[\u4e00-\u9fff][A-Za-z0-9_\u4e00-\u9fff-]{0,31})/gi;
    let cursor = 0;
    let match;

    while ((match = rx.exec(text)) !== null) {
      const mIdx = match.index;
      const raw = match[0];

      if (raw[0] === '@') {
        if (!isMentionBoundary(mIdx > 0 ? text[mIdx - 1] : '')) {
          continue;
        }
        let token = raw;
        while (token.length > 2 && /[.-]$/.test(token)) {
          token = token.slice(0, -1);
        }
        if (mIdx > cursor) {
          parent.append(document.createTextNode(text.slice(cursor, mIdx)));
        }
        parent.append(makeEl('span', token, 'md-mention'));
        cursor = mIdx + token.length;
        rx.lastIndex = cursor;
        continue;
      }

      let rawUrl = raw;
      while (rawUrl.length > 8 && /[.,;:!?)'"）】。，；：！？]$/.test(rawUrl)) {
        if (rawUrl.endsWith(')')) {
          const opens = (rawUrl.match(/\(/g) || []).length;
          const closes = (rawUrl.match(/\)/g) || []).length;
          if (closes <= opens) break;
        }
        rawUrl = rawUrl.slice(0, -1);
      }
      const validHref = validateHttpUrl(rawUrl);
      if (validHref) {
        if (mIdx > cursor) {
          parent.append(document.createTextNode(text.slice(cursor, mIdx)));
        }
        parent.append(createSafeLink(rawUrl, validHref, null, 0));
        cursor = mIdx + rawUrl.length;
        rx.lastIndex = cursor;
      }
    }

    if (cursor < text.length) {
      parent.append(document.createTextNode(text.slice(cursor)));
    }
  }

  function renderInlineTokens(tokens, parent, depth = 0, inLink = false) {
    if (!Array.isArray(tokens)) return;
    if (depth > 8) {
      for (const tok of tokens) {
        parent.append(document.createTextNode(String(tok?.raw || tok?.text || '')));
      }
      return;
    }
    for (const tok of tokens) {
      if (!tok || typeof tok !== 'object') continue;
      switch (tok.type) {
        case 'text':
          if (Array.isArray(tok.tokens) && tok.tokens.length) {
            renderInlineTokens(tok.tokens, parent, depth + 1, inLink);
          } else {
            appendTextWithMentionsAndLinks(tok.text ?? tok.raw ?? '', parent, inLink);
          }
          break;
        case 'escape':
          parent.append(document.createTextNode(tok.text ?? tok.raw ?? ''));
          break;
        case 'strong': {
          const el = makeEl('strong', '', 'md-strong');
          if (Array.isArray(tok.tokens) && tok.tokens.length) renderInlineTokens(tok.tokens, el, depth + 1, inLink);
          else el.textContent = tok.text || '';
          parent.append(el);
          break;
        }
        case 'em': {
          const el = makeEl('em', '', 'md-em');
          if (Array.isArray(tok.tokens) && tok.tokens.length) renderInlineTokens(tok.tokens, el, depth + 1, inLink);
          else el.textContent = tok.text || '';
          parent.append(el);
          break;
        }
        case 'del': {
          const el = makeEl('del', '', 'md-del');
          if (Array.isArray(tok.tokens) && tok.tokens.length) renderInlineTokens(tok.tokens, el, depth + 1, inLink);
          else el.textContent = tok.text || '';
          parent.append(el);
          break;
        }
        case 'codespan':
          parent.append(makeEl('code', tok.text ?? '', 'md-inline-code'));
          break;
        case 'br':
          parent.append(document.createElement('br'));
          break;
        case 'link': {
          const validHref = validateHttpUrl(tok.href);
          if (validHref && !inLink) {
            parent.append(createSafeLink(tok.text || validHref, validHref, tok.tokens, depth));
          } else if (inLink && Array.isArray(tok.tokens) && tok.tokens.length) {
            renderInlineTokens(tok.tokens, parent, depth + 1, true);
          } else {
            parent.append(document.createTextNode(tok.text || tok.raw || ''));
          }
          break;
        }
        case 'image': {
          const validHref = validateHttpUrl(tok.href);
          const alt = tok.text || 'image';
          if (validHref && !inLink) {
            parent.append(createSafeLink(`[图片: ${alt}]`, validHref, null, depth));
          } else {
            parent.append(document.createTextNode(`[图片: ${alt}]`));
          }
          break;
        }
        case 'html':
          parent.append(document.createTextNode(tok.raw ?? tok.text ?? ''));
          break;
        default:
          if (Array.isArray(tok.tokens) && tok.tokens.length) {
            renderInlineTokens(tok.tokens, parent, depth + 1, inLink);
          } else if (tok.text || tok.raw) {
            appendTextWithMentionsAndLinks(tok.text ?? tok.raw ?? '', parent, inLink);
          }
          break;
      }
    }
  }

  function renderTableToken(tok, depth) {
    const wrap = makeEl('div', '', 'md-table-wrap');
    const table = makeEl('table', '', 'md-table');
    const aligns = Array.isArray(tok.align) ? tok.align : [];

    if (Array.isArray(tok.header) && tok.header.length) {
      const thead = document.createElement('thead');
      const tr = document.createElement('tr');
      tok.header.forEach((cell, colIdx) => {
        const align = aligns[colIdx];
        const th = makeEl('th', '', align ? `is-align-${align}` : '');
        if (Array.isArray(cell?.tokens) && cell.tokens.length) {
          renderInlineTokens(cell.tokens, th, depth + 1);
        } else {
          appendTextWithMentionsAndLinks(cell?.text ?? '', th);
        }
        tr.append(th);
      });
      thead.append(tr);
      table.append(thead);
    }

    if (Array.isArray(tok.rows) && tok.rows.length) {
      const tbody = document.createElement('tbody');
      for (const row of tok.rows) {
        const tr = document.createElement('tr');
        (Array.isArray(row) ? row : []).forEach((cell, colIdx) => {
          const align = aligns[colIdx];
          const td = makeEl('td', '', align ? `is-align-${align}` : '');
          if (Array.isArray(cell?.tokens) && cell.tokens.length) {
            renderInlineTokens(cell.tokens, td, depth + 1);
          } else {
            appendTextWithMentionsAndLinks(cell?.text ?? '', td);
          }
          tr.append(td);
        });
        tbody.append(tr);
      }
      table.append(tbody);
    }

    wrap.append(table);
    return wrap;
  }

  function renderListToken(tok, depth) {
    if (depth >= MAX_BLOCK_DEPTH) {
      const fallback = makeEl('p', '', 'md-p');
      appendTextWithMentionsAndLinks(tok.raw ?? tok.text ?? '', fallback);
      return fallback;
    }
    const listTag = tok.ordered ? 'ol' : 'ul';
    const listEl = makeEl(listTag, '', `md-list ${tok.ordered ? 'md-olist' : 'md-ulist'}`);
    if (tok.ordered && tok.start && tok.start !== 1) {
      listEl.start = Number(tok.start) || 1;
    }
    const items = Array.isArray(tok.items) ? tok.items : [];
    for (const item of items) {
      const li = makeEl('li', '', item.task ? 'md-li is-task' : 'md-li');
      if (item.task) {
        const cb = document.createElement('input');
        cb.type = 'checkbox';
        cb.className = 'md-task-check';
        cb.disabled = true;
        cb.checked = Boolean(item.checked);
        cb.setAttribute('aria-label', item.checked ? '已完成项' : '待办项');
        li.append(cb);
      }
      const itemTokens = Array.isArray(item.tokens) ? item.tokens : [];
      if (!itemTokens.length && item.text) {
        appendTextWithMentionsAndLinks(item.text, li);
      } else {
        for (const sub of itemTokens) {
          if (!sub || sub.type === 'checkbox') continue;
          if (sub.type === 'text') {
            if (Array.isArray(sub.tokens) && sub.tokens.length) {
              renderInlineTokens(sub.tokens, li, depth + 1);
            } else {
              appendTextWithMentionsAndLinks(sub.text ?? '', li);
            }
          } else if (sub.type === 'paragraph' && !item.loose) {
            if (Array.isArray(sub.tokens) && sub.tokens.length) {
              renderInlineTokens(sub.tokens, li, depth + 1);
            } else {
              appendTextWithMentionsAndLinks(sub.text ?? '', li);
            }
          } else if (depth + 1 < MAX_BLOCK_DEPTH) {
            li.append(...renderBlockTokens([sub], depth + 1));
          } else if (sub.text || sub.raw) {
            appendTextWithMentionsAndLinks(sub.text ?? sub.raw ?? '', li);
          }
        }
      }
      listEl.append(li);
    }
    return listEl;
  }

  function renderBlockTokens(tokens, depth = 0) {
    if (!Array.isArray(tokens)) return [];
    if (depth >= MAX_BLOCK_DEPTH) {
      const flat = [];
      for (const tok of tokens) {
        const raw = String(tok?.text ?? tok?.raw ?? '').trim();
        if (raw) {
          const p = makeEl('p', '', 'md-p');
          appendTextWithMentionsAndLinks(raw, p);
          flat.push(p);
        }
      }
      return flat;
    }
    const nodes = [];
    for (const tok of tokens) {
      if (!tok || typeof tok !== 'object') continue;
      switch (tok.type) {
        case 'space':
        case 'def':
          break;
        case 'hr':
          nodes.push(makeEl('hr', '', 'md-hr'));
          break;
        case 'heading': {
          const level = Math.min(4, Math.max(1, Number(tok.depth) || 1));
          const tag = level === 1 ? 'h3' : level === 2 ? 'h4' : level === 3 ? 'h5' : 'h6';
          const h = makeEl(tag, '', `md-h md-h${level}`);
          if (Array.isArray(tok.tokens) && tok.tokens.length) {
            renderInlineTokens(tok.tokens, h, depth + 1);
          } else {
            appendTextWithMentionsAndLinks(tok.text ?? '', h);
          }
          nodes.push(h);
          break;
        }
        case 'paragraph': {
          const p = makeEl('p', '', 'md-p');
          if (Array.isArray(tok.tokens) && tok.tokens.length) {
            renderInlineTokens(tok.tokens, p, depth + 1);
          } else {
            appendTextWithMentionsAndLinks(tok.text ?? '', p);
          }
          nodes.push(p);
          break;
        }
        case 'text': {
          const p = makeEl('p', '', 'md-p');
          if (Array.isArray(tok.tokens) && tok.tokens.length) {
            renderInlineTokens(tok.tokens, p, depth + 1);
          } else {
            appendTextWithMentionsAndLinks(tok.text ?? '', p);
          }
          nodes.push(p);
          break;
        }
        case 'blockquote': {
          const bq = makeEl('blockquote', '', 'md-quote');
          if (depth < 4 && Array.isArray(tok.tokens) && tok.tokens.length) {
            bq.append(...renderBlockTokens(tok.tokens, depth + 1));
          } else {
            const p = makeEl('p', '', 'md-p');
            appendTextWithMentionsAndLinks(tok.text ?? '', p);
            bq.append(p);
          }
          nodes.push(bq);
          break;
        }
        case 'list':
          nodes.push(renderListToken(tok, depth));
          break;
        case 'table':
          nodes.push(renderTableToken(tok, depth));
          break;
        case 'code':
          nodes.push(buildCodeBlock(tok.lang || '', tok.text || ''));
          break;
        case 'html': {
          const rawHtml = String(tok.raw ?? tok.text ?? '').trim();
          if (rawHtml) nodes.push(makeEl('p', rawHtml, 'md-p'));
          break;
        }
        default: {
          if (depth + 1 < MAX_BLOCK_DEPTH && Array.isArray(tok.tokens) && tok.tokens.length) {
            nodes.push(...renderBlockTokens(tok.tokens, depth + 1));
          } else if (tok.text || tok.raw) {
            const p = makeEl('p', '', 'md-p');
            appendTextWithMentionsAndLinks(tok.text ?? tok.raw ?? '', p);
            nodes.push(p);
          }
          break;
        }
      }
    }
    return nodes;
  }

  function renderFallbackPlain(raw, container) {
    const paragraphs = raw.split(/\n{2,}/);
    const nodes = [];
    for (const para of paragraphs) {
      if (!para.trim()) continue;
      const p = makeEl('p', '', 'md-p');
      const lines = para.split('\n');
      lines.forEach((line, idx) => {
        if (idx > 0) p.append(document.createElement('br'));
        appendTextWithMentionsAndLinks(line, p);
      });
      nodes.push(p);
    }
    container.replaceChildren(...nodes);
    return container;
  }

  function render(text, container) {
    if (!container) return null;
    const raw = String(text ?? '').replace(/\r\n?/g, '\n');
    if (!raw.trim()) {
      container.replaceChildren();
      return container;
    }
    if (typeof window.marked?.lexer === 'function') {
      try {
        const tokens = window.marked.lexer(raw, {gfm: true, breaks: true});
        const nodes = renderBlockTokens(tokens, 0);
        container.replaceChildren(...nodes);
        return container;
      } catch {
        return renderFallbackPlain(raw, container);
      }
    }
    return renderFallbackPlain(raw, container);
  }

  window.AvalonMarkdown = Object.freeze({render});
})();
