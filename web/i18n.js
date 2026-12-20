'use strict';

/* Avalon RelayDesk Zero-Dependency Bilingual i18n, About/AGPL Modal & Clean Mode Controller.
 * Strict-CSP compliant: DOM APIs + textContent only, zero inline styles/scripts, zero innerHTML,
 * zero external network calls (loads local /locales/{en,zh-CN}.json only).
 */
(() => {
  const STORAGE_LOCALE_KEY = 'avalon.locale';
  const STORAGE_CLEAN_KEY = 'avalon.gateway.hide_sponsors';
  const SUPPORTED_LOCALES = Object.freeze(['en', 'zh-CN']);
  const ABOUT_LINKS = {third_party: '/vendor/LICENSES.txt'};

  function setCommunityRepo(slug) {
    for (const key of ['repo', 'license', 'faq', 'trademarks']) delete ABOUT_LINKS[key];
    if (!/^[A-Za-z0-9-]+\/[A-Za-z0-9_.-]+$/.test(slug) || /\/\.\.?$/.test(slug)) return;
    const repo = 'https://github.com/' + slug;
    Object.assign(ABOUT_LINKS, {repo, license: repo + '/blob/main/LICENSE',
      faq: repo + '/blob/main/docs/LICENSING_FAQ.md', trademarks: repo + '/blob/main/TRADEMARKS.md'});
  }

  const FALLBACK_CATALOG = Object.freeze({
    en: Object.freeze({
      'app.page_title': 'Avalon RelayDesk · Multi-Agent Collaboration & Model Gateway',
      'top.lang_toggle_label': '中文',
      'top.lang_toggle_title': 'Switch interface language (English / 中文)',
      'top.about_label': 'About',
      'top.sanctuary_btn': 'Command Center',
      'composer.send': 'Send',
      'appearance.clean_mode_label': 'Clean Mode (Hide Sponsors)',
      'appearance.clean_mode_env_locked': 'Locked by AVALON_HIDE_SPONSORS=1',
      'common.on': 'On',
      'common.off': 'Off',
      'common.close': 'Close',
      'common.done': 'Done',
      'common.cancel': 'Cancel',
      'common.clear': 'Clear',
      'common.refresh': 'Refresh',
    }),
    'zh-CN': Object.freeze({
      'app.page_title': 'Avalon RelayDesk · 阿瓦隆星海理想乡 · 多 Agent 协作与模型网关',
      'top.lang_toggle_label': 'EN',
      'top.lang_toggle_title': '切换界面语言（中文 / English）',
      'top.about_label': '关于',
      'top.sanctuary_btn': '统筹指挥',
      'composer.send': '发送消息',
      'appearance.clean_mode_label': '纯净模式 (Clean Mode)',
      'appearance.clean_mode_env_locked': '已由环境变量 AVALON_HIDE_SPONSORS=1 强制开启',
      'common.on': '已开启',
      'common.off': '已关闭',
      'common.close': '关闭',
      'common.done': '完成',
      'common.cancel': '取消',
      'common.clear': '清除',
      'common.refresh': '刷新',
    }),
  });

  const catalogs = {
    en: {...FALLBACK_CATALOG.en},
    'zh-CN': {...FALLBACK_CATALOG['zh-CN']},
  };
  const loadedLocales = new Set();
  const loadingPromises = new Map();
  const changeListeners = new Set();

  let currentLocale = detectInitialLocale();
  let cleanModeState = {
    hideSponsors: readStoredBool(STORAGE_CLEAN_KEY, false),
    cleanModeEnv: false,
    busy: false,
  };
  let bound = false;

  function storageGet(key) {
    try {
      return window.localStorage ? window.localStorage.getItem(key) : null;
    } catch {
      return null;
    }
  }

  function storageSet(key, val) {
    try {
      if (window.localStorage) window.localStorage.setItem(key, String(val));
    } catch {
      /* ignore storage errors */
    }
  }

  function readStoredBool(key, fallback) {
    const raw = storageGet(key);
    if (raw === '1' || raw === 'true') return true;
    if (raw === '0' || raw === 'false') return false;
    return Boolean(fallback);
  }

  function normalizeLocale(raw) {
    if (!raw || typeof raw !== 'string') return '';
    const trimmed = raw.trim().toLowerCase();
    if (!trimmed) return '';
    if (trimmed === 'en' || trimmed.startsWith('en-')) return 'en';
    if (trimmed === 'zh' || trimmed.startsWith('zh-')) return 'zh-CN';
    return '';
  }

  function detectInitialLocale() {
    const saved = normalizeLocale(storageGet(STORAGE_LOCALE_KEY));
    if (saved) return saved;
    const navLang = (typeof navigator !== 'undefined' && (navigator.language || (Array.isArray(navigator.languages) ? navigator.languages[0] : ''))) || '';
    const detected = normalizeLocale(navLang);
    return detected || 'en';
  }

  function interpolate(template, params) {
    if (!params || typeof params !== 'object') return template;
    return String(template).replace(/\{([a-zA-Z0-9_]+)\}/g, (match, name) => {
      if (Object.prototype.hasOwnProperty.call(params, name) && params[name] !== undefined && params[name] !== null) {
        return String(params[name]);
      }
      return match;
    });
  }

  function t(key, fallbackOrParams, maybeParams) {
    let fallback = '';
    let params = null;
    if (fallbackOrParams && typeof fallbackOrParams === 'object') {
      params = fallbackOrParams;
    } else {
      if (typeof fallbackOrParams === 'string') fallback = fallbackOrParams;
      if (maybeParams && typeof maybeParams === 'object') params = maybeParams;
    }
    const activeTable = catalogs[currentLocale] || {};
    const enTable = catalogs.en || {};
    let value;
    if (Object.prototype.hasOwnProperty.call(activeTable, key)) {
      value = activeTable[key];
    } else if (fallback) {
      value = fallback;
    } else if (Object.prototype.hasOwnProperty.call(enTable, key)) {
      value = enTable[key];
    } else {
      value = key;
    }
    return interpolate(String(value), params);
  }

  async function loadLocale(locale) {
    const clean = normalizeLocale(locale) || 'en';
    if (loadedLocales.has(clean)) return catalogs[clean];
    if (loadingPromises.has(clean)) return loadingPromises.get(clean);
    if (typeof fetch !== 'function') {
      loadedLocales.add(clean);
      return catalogs[clean];
    }
    const task = fetch(`/locales/${clean}.json`, {credentials: 'same-origin', cache: 'no-cache'})
      .then(res => (res.ok ? res.json() : null))
      .then(data => {
        if (data && typeof data === 'object' && !Array.isArray(data)) {
          catalogs[clean] = {...(FALLBACK_CATALOG[clean] || {}), ...data};
          loadedLocales.add(clean);
        }
        return catalogs[clean];
      })
      .catch(() => catalogs[clean])
      .finally(() => {
        loadingPromises.delete(clean);
      });
    loadingPromises.set(clean, task);
    return task;
  }

  function syncLocaleButtons() {
    const nextLabel = t('top.lang_toggle_label', currentLocale === 'en' ? '中文' : 'EN');
    const nextTitle = t('top.lang_toggle_title', currentLocale === 'en' ? 'Switch interface language' : '切换界面语言');
    for (const id of ['lang-toggle', 'login-lang-toggle']) {
      const btn = document.getElementById(id);
      if (!btn) continue;
      btn.setAttribute('title', nextTitle);
      btn.setAttribute('aria-label', nextTitle);
      const labelEl = btn.querySelector('.lang-toggle-text');
      if (labelEl) labelEl.textContent = nextLabel;
      else btn.textContent = nextLabel;
    }
    for (const btn of document.querySelectorAll('[data-locale-btn]')) {
      const target = normalizeLocale(btn.dataset.localeBtn);
      const active = target === currentLocale;
      btn.setAttribute('aria-pressed', String(active));
      btn.classList.toggle('is-active', active);
    }
  }

  function applyI18n(root = document) {
    const scope = root && typeof root.querySelectorAll === 'function' ? root : document;
    if (scope === document && document.documentElement) {
      document.documentElement.lang = currentLocale;
      document.documentElement.dataset.locale = currentLocale;
      const pageTitle = t('app.page_title', '');
      if (pageTitle) document.title = pageTitle;
    }

    for (const el of scope.querySelectorAll('[data-i18n]')) {
      const key = el.getAttribute('data-i18n');
      if (!key) continue;
      if (!el.dataset.i18nOrig) el.dataset.i18nOrig = el.textContent || '';
      const translated = t(key, el.dataset.i18nOrig);
      if (translated) el.textContent = translated;
    }
    for (const el of scope.querySelectorAll('[data-i18n-placeholder]')) {
      const key = el.getAttribute('data-i18n-placeholder');
      if (!key) continue;
      if (!el.dataset.i18nPlaceholderOrig) el.dataset.i18nPlaceholderOrig = el.getAttribute('placeholder') || '';
      el.setAttribute('placeholder', t(key, el.dataset.i18nPlaceholderOrig));
    }
    for (const el of scope.querySelectorAll('[data-i18n-title]')) {
      const key = el.getAttribute('data-i18n-title');
      if (!key) continue;
      if (!el.dataset.i18nTitleOrig) el.dataset.i18nTitleOrig = el.getAttribute('title') || '';
      el.setAttribute('title', t(key, el.dataset.i18nTitleOrig));
    }
    for (const el of scope.querySelectorAll('[data-i18n-aria-label]')) {
      const key = el.getAttribute('data-i18n-aria-label');
      if (!key) continue;
      if (!el.dataset.i18nAriaOrig) el.dataset.i18nAriaOrig = el.getAttribute('aria-label') || '';
      el.setAttribute('aria-label', t(key, el.dataset.i18nAriaOrig));
    }

    syncLocaleButtons();
    renderCleanModeControl();
    return currentLocale;
  }

  async function setLocale(locale, persist = true) {
    const next = normalizeLocale(locale) || 'en';
    currentLocale = next;
    if (persist) storageSet(STORAGE_LOCALE_KEY, next);
    await loadLocale(next);
    applyI18n(document);
    for (const fn of changeListeners) {
      try { fn(next); } catch { /* ignore listener errors */ }
    }
    try {
      window.dispatchEvent(new CustomEvent('avalon:locale-changed', {detail: {locale: next}}));
    } catch {
      /* ignore CustomEvent errors in minimal runtimes */
    }
    return next;
  }

  function toggleLocale() {
    return setLocale(currentLocale === 'en' ? 'zh-CN' : 'en', true);
  }

  function formatNumber(value, opts) {
    const num = Number(value || 0);
    if (!Number.isFinite(num)) return '0';
    try {
      return new Intl.NumberFormat(currentLocale, opts).format(num);
    } catch {
      return String(Math.round(num));
    }
  }

  function formatTime(raw, opts) {
    if (!raw) return '—';
    const parsed = typeof raw === 'number' ? new Date(raw > 1e12 ? raw : raw * 1000) : new Date(raw);
    if (Number.isNaN(parsed.getTime())) return String(raw);
    const fmtOpts = opts || {hour12: false, hour: '2-digit', minute: '2-digit', second: '2-digit'};
    try {
      return new Intl.DateTimeFormat(currentLocale, fmtOpts).format(parsed);
    } catch {
      return parsed.toISOString().slice(11, 19);
    }
  }

  function formatDateTime(raw) {
    if (!raw) return '—';
    const parsed = typeof raw === 'number' ? new Date(raw > 1e12 ? raw : raw * 1000) : new Date(raw);
    if (Number.isNaN(parsed.getTime())) return String(raw);
    try {
      return new Intl.DateTimeFormat(currentLocale, {
        year: 'numeric',
        month: '2-digit',
        day: '2-digit',
        hour: '2-digit',
        minute: '2-digit',
        hour12: false,
      }).format(parsed);
    } catch {
      return String(raw);
    }
  }

  function renderCleanModeControl() {
    const btn = document.getElementById('appearance-clean-mode-toggle');
    const note = document.getElementById('appearance-clean-mode-note');
    const active = Boolean(cleanModeState.cleanModeEnv || cleanModeState.hideSponsors);
    if (btn) {
      btn.setAttribute('aria-pressed', String(active));
      btn.disabled = Boolean(cleanModeState.busy || cleanModeState.cleanModeEnv);
      btn.textContent = active ? t('common.on', 'On') : t('common.off', 'Off');
    }
    if (note) {
      note.textContent = cleanModeState.cleanModeEnv
        ? t('appearance.clean_mode_env_locked', 'Locked by AVALON_HIDE_SPONSORS=1')
        : t('appearance.clean_mode_desc', 'Hide sponsored and affiliate provider entries in the Model Gateway drawer.');
    }
  }

  function syncCleanMode(state) {
    if (state && typeof state === 'object') {
      if (typeof state.hideSponsors === 'boolean') {
        cleanModeState.hideSponsors = state.hideSponsors;
        storageSet(STORAGE_CLEAN_KEY, state.hideSponsors ? '1' : '0');
      }
      if (typeof state.cleanModeEnv === 'boolean') {
        cleanModeState.cleanModeEnv = state.cleanModeEnv;
      }
    }
    renderCleanModeControl();
  }

  async function toggleCleanMode() {
    if (cleanModeState.busy || cleanModeState.cleanModeEnv) return cleanModeState.hideSponsors;
    const next = !cleanModeState.hideSponsors;
    cleanModeState.busy = true;
    renderCleanModeControl();
    try {
      if (window.avalonGateway && typeof window.avalonGateway.setHideSponsors === 'function') {
        await window.avalonGateway.setHideSponsors(next);
      } else {
        const res = await fetch('/api/gateway/prefs', {
          method: 'POST',
          credentials: 'same-origin',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({hide_sponsors: next}),
        });
        if (res.ok) {
          const data = await res.json().catch(() => ({}));
          cleanModeState.hideSponsors = typeof data.hide_sponsors === 'boolean' ? data.hide_sponsors : next;
          if (typeof data.clean_mode_env === 'boolean') cleanModeState.cleanModeEnv = data.clean_mode_env;
        } else {
          cleanModeState.hideSponsors = next;
        }
        storageSet(STORAGE_CLEAN_KEY, cleanModeState.hideSponsors ? '1' : '0');
        try {
          window.dispatchEvent(new CustomEvent('avalon:clean-mode-changed', {
            detail: {hideSponsors: cleanModeState.hideSponsors, cleanModeEnv: cleanModeState.cleanModeEnv},
          }));
        } catch { /* ignore */ }
      }
    } catch {
      cleanModeState.hideSponsors = next;
      storageSet(STORAGE_CLEAN_KEY, next ? '1' : '0');
    } finally {
      cleanModeState.busy = false;
      renderCleanModeControl();
    }
    return cleanModeState.hideSponsors;
  }

  function openAboutDialog() {
    const dlg = document.getElementById('about-license-dialog');
    if (!dlg) return;
    for (const anchor of dlg.querySelectorAll('a[data-about-link]')) {
      const key = anchor.getAttribute('data-about-link') || '';
      const dest = ABOUT_LINKS[key];
      anchor.hidden = !dest;
      if (dest) anchor.setAttribute('href', dest);
      else anchor.removeAttribute('href');
    }
    applyI18n(dlg);
    if (!loadedLocales.has(currentLocale)) {
      loadLocale(currentLocale).then(() => applyI18n(dlg));
    }
    if (typeof dlg.showModal === 'function') {
      if (!dlg.open) dlg.showModal();
    } else {
      dlg.setAttribute('open', '');
    }
  }

  function closeAboutDialog() {
    const dlg = document.getElementById('about-license-dialog');
    if (!dlg) return;
    if (typeof dlg.close === 'function' && dlg.open) {
      dlg.close();
    } else {
      dlg.removeAttribute('open');
    }
  }

  function openExternalSafely(url, ev) {
    const clean = typeof url === 'string' ? url.trim() : '';
    if (!clean || !clean.startsWith('https://')) return false;
    if (typeof window.__AVALON_NATIVE__?.openExternalUrl === 'function') {
      if (ev && typeof ev.preventDefault === 'function') ev.preventDefault();
      window.__AVALON_NATIVE__.openExternalUrl(clean);
      return true;
    }
    return false;
  }

  function bindUi() {
    if (bound) return;
    bound = true;

    for (const id of ['lang-toggle', 'login-lang-toggle']) {
      document.getElementById(id)?.addEventListener('click', () => {
        toggleLocale();
      });
    }
    for (const btn of document.querySelectorAll('[data-locale-btn]')) {
      btn.addEventListener('click', () => {
        const target = btn.dataset.localeBtn;
        if (target) setLocale(target, true);
      });
    }

    for (const id of ['about-license-trigger', 'login-about-trigger', 'side-about-trigger']) {
      document.getElementById(id)?.addEventListener('click', () => {
        openAboutDialog();
      });
    }
    document.getElementById('about-license-close')?.addEventListener('click', closeAboutDialog);
    document.getElementById('about-license-done')?.addEventListener('click', closeAboutDialog);

    const aboutDlg = document.getElementById('about-license-dialog');
    if (aboutDlg) {
      for (const anchor of aboutDlg.querySelectorAll('a[data-about-link]')) {
        const key = anchor.getAttribute('data-about-link') || '';
        const dest = ABOUT_LINKS[key];
        if (dest) anchor.setAttribute('href', dest);
      }
      aboutDlg.addEventListener('click', ev => {
        if (ev.target === aboutDlg) closeAboutDialog();
        const link = ev.target?.closest?.('a[data-external-link="1"]');
        if (link) openExternalSafely(link.getAttribute('href') || '', ev);
      });
    }

    document.getElementById('appearance-clean-mode-toggle')?.addEventListener('click', () => {
      toggleCleanMode();
    });

    window.addEventListener('avalon:clean-mode-changed', ev => {
      if (ev?.detail) syncCleanMode(ev.detail);
    });
  }

  async function init() {
    bindUi();
    await loadLocale(currentLocale);
    applyI18n(document);
  }

  const apiObj = Object.freeze({
    SUPPORTED_LOCALES,
    getLocale: () => currentLocale,
    setLocale,
    toggleLocale,
    loadLocale,
    t,
    applyI18n,
    formatNumber,
    formatTime,
    formatDateTime,
    openAboutDialog,
    setCommunityRepo,
    closeAboutDialog,
    openExternalSafely,
    syncCleanMode,
    getCleanMode: () => ({...cleanModeState}),
    onChange(fn) {
      if (typeof fn !== 'function') return () => {};
      changeListeners.add(fn);
      return () => changeListeners.delete(fn);
    },
    registerCatalog(locale, entries) {
      const clean = normalizeLocale(locale);
      if (!clean || !entries || typeof entries !== 'object') return;
      catalogs[clean] = {...(catalogs[clean] || {}), ...entries};
      loadedLocales.add(clean);
    },
  });

  window.avalonI18n = apiObj;
  if (typeof window.t === 'undefined') {
    window.t = t;
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', () => { init(); }, {once: true});
  } else {
    init();
  }
})();
