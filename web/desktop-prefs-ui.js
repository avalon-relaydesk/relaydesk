'use strict';

/* Avalon v3.5 Desktop Companion & Window Preferences Panel (web/desktop-prefs-ui.js)
 * Renders and bidirectionally syncs Tauri v2 desktop-prefs.json inside the main
 * workbench #appearance-popover (hidden automatically in pure web browsers).
 * Strict CSP compliant: DOM API only, zero inline styles, zero raw HTML.
 */
(() => {
  const DEFAULT_MODEL_GATEWAY_PORT = 8771;
  const BOOL_PREF_KEYS = Object.freeze([
    'island_enabled',
    'island_quiet_mode',
    'close_to_tray',
    'auto_launch_island_on_minimize',
    'auto_start_model_gateway',
  ]);
  const DEFAULT_PREFS = Object.freeze({
    island_enabled: false,
    island_quiet_mode: true,
    close_to_tray: true,
    auto_launch_island_on_minimize: true,
    auto_start_model_gateway: false,
    model_gateway_port: DEFAULT_MODEL_GATEWAY_PORT,
  });

  let currentPrefs = {...DEFAULT_PREFS};
  let busy = false;
  let initialized = false;
  let tauriUnlisten = null;

  function byId(id) {
    return document.getElementById(id);
  }

  function normalizePort(raw, fallback = DEFAULT_MODEL_GATEWAY_PORT) {
    const n = Number(raw);
    if (Number.isInteger(n) && n >= 1 && n <= 65535) return n;
    const fb = Number(fallback);
    if (Number.isInteger(fb) && fb >= 1 && fb <= 65535) return fb;
    return DEFAULT_MODEL_GATEWAY_PORT;
  }

  function isStandaloneOverlay() {
    if (document.documentElement.dataset.islandStandalone === '1') return true;
    if (document.documentElement.dataset.petStandalone === '1') return true;
    try {
      const p = new URL(window.location.href).searchParams;
      return p.get('island') === '1' || p.get('pet') === '1';
    } catch {
      return false;
    }
  }

  function isDesktopShell() {
    if (isStandaloneOverlay()) return false;
    return Boolean(
      window.__AVALON_NATIVE__
      || typeof window.__TAURI__?.core?.invoke === 'function',
    );
  }

  function normalizePrefs(raw, base = currentPrefs) {
    const src = raw && typeof raw === 'object' ? raw : {};
    const prev = base && typeof base === 'object' ? base : DEFAULT_PREFS;
    const pick = (snake, camel, fallback) => {
      if (typeof src[snake] === 'boolean') return src[snake];
      if (typeof src[camel] === 'boolean') return src[camel];
      return Boolean(fallback);
    };
    const rawPort = src.model_gateway_port !== undefined ? src.model_gateway_port : src.modelGatewayPort;
    return {
      island_enabled: pick('island_enabled', 'islandEnabled', prev.island_enabled),
      island_quiet_mode: pick('island_quiet_mode', 'islandQuietMode', prev.island_quiet_mode),
      close_to_tray: pick('close_to_tray', 'closeToTray', prev.close_to_tray),
      auto_launch_island_on_minimize: pick(
        'auto_launch_island_on_minimize',
        'autoLaunchIslandOnMinimize',
        prev.auto_launch_island_on_minimize,
      ),
      auto_start_model_gateway: pick(
        'auto_start_model_gateway',
        'autoStartModelGateway',
        prev.auto_start_model_gateway,
      ),
      model_gateway_port: normalizePort(rawPort, prev.model_gateway_port),
    };
  }

  function applyPrefsLocally(raw, emitDom = false) {
    currentPrefs = normalizePrefs(raw, currentPrefs);
    render();
    if (emitDom) {
      try {
        window.dispatchEvent(new CustomEvent('avalon:desktop-prefs-updated', {detail: {...currentPrefs}}));
      } catch {
        /* ignore CustomEvent errors in minimal test runtimes */
      }
    }
    return {...currentPrefs};
  }

  async function invokeGetPrefs() {
    if (typeof window.__TAURI__?.core?.invoke === 'function') {
      try {
        return await window.__TAURI__.core.invoke('get_desktop_prefs');
      } catch {
        return null;
      }
    }
    if (typeof window.__AVALON_NATIVE__?.getDesktopPrefs === 'function') {
      return window.__AVALON_NATIVE__.getDesktopPrefs();
    }
    return null;
  }

  async function invokeSetPrefs(patch) {
    const src = patch && typeof patch === 'object' ? patch : {};
    const clean = {};
    for (const key of BOOL_PREF_KEYS) {
      if (typeof src[key] === 'boolean') clean[key] = src[key];
    }
    if (typeof src.autoStartModelGateway === 'boolean' && clean.auto_start_model_gateway === undefined) {
      clean.auto_start_model_gateway = src.autoStartModelGateway;
    }
    const rawPort = src.model_gateway_port !== undefined ? src.model_gateway_port : src.modelGatewayPort;
    if (rawPort !== undefined) {
      const parsedPort = Number(rawPort);
      if (Number.isInteger(parsedPort) && parsedPort >= 1 && parsedPort <= 65535) {
        clean.model_gateway_port = parsedPort;
      }
    }
    if (!Object.keys(clean).length) return {...currentPrefs};
    if (typeof window.__TAURI__?.core?.invoke === 'function') {
      try {
        return await window.__TAURI__.core.invoke('set_desktop_prefs', {prefs: clean, ...clean});
      } catch {
        return null;
      }
    }
    if (typeof window.__AVALON_NATIVE__?.setDesktopPrefs === 'function') {
      return window.__AVALON_NATIVE__.setDesktopPrefs(clean);
    }
    return null;
  }

  function tr(key, fallback) {
    return typeof window !== 'undefined' && window.avalonI18n?.t ? window.avalonI18n.t(key, fallback) : fallback;
  }

  function bindGatewayPrefButton(btn) {
    if (!btn || btn.dataset?.avalonBound === '1') return;
    if (btn.dataset) btn.dataset.avalonBound = '1';
    btn.addEventListener('click', () => {
      const next = !currentPrefs.auto_start_model_gateway;
      updatePrefs(
        {auto_start_model_gateway: next},
        next
          ? `已开启随桌面自启本地模型网关（端口 ${currentPrefs.model_gateway_port}，下次启动本地服务生效）`
          : '已关闭随桌面自启本地模型网关',
      );
    });
  }

  function ensureGatewayPrefRow() {
    const existing = byId('desktop-pref-auto-gateway-btn');
    if (existing) {
      bindGatewayPrefButton(existing);
      return existing;
    }
    const section = byId('appearance-desktop-prefs');
    if (!section || typeof document.createElement !== 'function') return null;
    const rows = typeof section.querySelector === 'function'
      ? section.querySelector('.desktop-prefs-rows')
      : null;
    const container = rows && typeof rows.append === 'function'
      ? rows
      : (typeof section.append === 'function' ? section : null);
    if (!container) return null;

    const row = document.createElement('div');
    row.className = 'appearance-row-inline';
    const label = document.createElement('span');
    label.className = 'appearance-label';
    label.textContent = '随桌面自启本地模型网关';
    const btn = document.createElement('button');
    btn.id = 'desktop-pref-auto-gateway-btn';
    btn.type = 'button';
    btn.className = 'appearance-switch';
    btn.setAttribute('aria-pressed', 'false');
    btn.textContent = '已关闭';
    row.append(label, btn);
    container.append(row);
    bindGatewayPrefButton(btn);
    return btn;
  }

  function render() {
    const section = byId('appearance-desktop-prefs');
    if (!section) return;
    const active = isDesktopShell();
    section.hidden = !active;
    if (!active) return;

    const islandBtn = byId('desktop-pref-island-btn');
    if (islandBtn) {
      const on = Boolean(currentPrefs.island_enabled);
      islandBtn.setAttribute('aria-pressed', String(on));
      islandBtn.textContent = on ? tr('appearance.desktop_island_hide', '隐藏灵动岛') : tr('appearance.desktop_island_open', '呼出灵动岛');
      islandBtn.disabled = busy;
    }

    const quietBtn = byId('desktop-pref-quiet-btn');
    if (quietBtn) {
      const quiet = Boolean(currentPrefs.island_quiet_mode);
      quietBtn.setAttribute('aria-pressed', String(quiet));
      quietBtn.textContent = quiet ? tr('appearance.desktop_quiet_on', '静默中') : tr('appearance.desktop_quiet_off', '全量提醒');
      quietBtn.disabled = busy;
    }

    const closeBtn = byId('desktop-pref-close-tray-btn');
    if (closeBtn) {
      const tray = Boolean(currentPrefs.close_to_tray);
      closeBtn.setAttribute('aria-pressed', String(tray));
      closeBtn.textContent = tray ? tr('appearance.desktop_close_tray', '最小化到托盘') : tr('appearance.desktop_close_exit', '直接退出');
      closeBtn.disabled = busy;
    }

    const autoBtn = byId('desktop-pref-auto-island-btn');
    if (autoBtn) {
      const autoOn = Boolean(currentPrefs.auto_launch_island_on_minimize);
      autoBtn.setAttribute('aria-pressed', String(autoOn));
      autoBtn.textContent = autoOn ? tr('common.on', '已开启') : tr('common.off', '已关闭');
      autoBtn.disabled = busy;
    }

    const gwBtn = ensureGatewayPrefRow();
    if (gwBtn) {
      const gwOn = Boolean(currentPrefs.auto_start_model_gateway);
      gwBtn.setAttribute('aria-pressed', String(gwOn));
      gwBtn.textContent = gwOn ? '已开启' : '已关闭';
      gwBtn.title = gwOn
        ? `桌面启动时自动拉起本地模型网关（端口 ${currentPrefs.model_gateway_port}）`
        : '开启后，若本地存在模型网关配置将在桌面启动时自动拉起';
      gwBtn.disabled = busy;
    }

    const stateNote = byId('desktop-prefs-status');
    if (stateNote) {
      const parts = [
        currentPrefs.island_enabled ? tr('appearance.desktop_status_island_on', '独立灵动岛已开启') : tr('appearance.desktop_status_island_off', '独立灵动岛待机'),
        currentPrefs.island_quiet_mode ? tr('appearance.desktop_status_quiet_on', '仅高价值事件呼吸提醒') : tr('appearance.desktop_status_quiet_off', '全量实时呼吸提醒'),
        currentPrefs.close_to_tray ? tr('appearance.desktop_status_tray_on', '关闭主窗退入托盘') : tr('appearance.desktop_status_tray_off', '关闭主窗即干净退出'),
        currentPrefs.auto_start_model_gateway
          ? `本地模型网关随桌面自启 (:${currentPrefs.model_gateway_port})`
          : '本地模型网关按需启动',
      ];
      stateNote.textContent = parts.join(' · ');
    }
  }

  async function refresh() {
    if (!isDesktopShell()) {
      render();
      return {...currentPrefs};
    }
    const res = await invokeGetPrefs();
    if (res && typeof res === 'object') {
      applyPrefsLocally(res, false);
    } else {
      render();
    }
    return {...currentPrefs};
  }

  async function updatePrefs(patch, noticeMsg = '') {
    if (!isDesktopShell() || busy) return {...currentPrefs};
    busy = true;
    render();
    try {
      const saved = await invokeSetPrefs(patch);
      if (saved && typeof saved === 'object') {
        applyPrefsLocally(saved, true);
      } else {
        applyPrefsLocally({...currentPrefs, ...patch}, true);
      }
      if (noticeMsg) {
        const notify = window.avalonAppBridge?.notice || (typeof notice === 'function' ? notice : null);
        if (notify) notify(noticeMsg);
      }
      return {...currentPrefs};
    } finally {
      busy = false;
      render();
    }
  }

  async function toggleIsland() {
    if (!isDesktopShell() || busy) return {...currentPrefs};
    const nextEnabled = !currentPrefs.island_enabled;
    if (typeof window.__AVALON_NATIVE__?.setDesktopPrefs === 'function'
        || typeof window.__TAURI__?.core?.invoke === 'function') {
      return updatePrefs(
        {island_enabled: nextEnabled},
        nextEnabled ? '已呼出独立桌面灵动岛' : '已隐藏独立桌面灵动岛',
      );
    }
    if (typeof window.__AVALON_NATIVE__?.toggleDesktopIsland === 'function') {
      await window.__AVALON_NATIVE__.toggleDesktopIsland();
      return refresh();
    }
    return {...currentPrefs};
  }

  function bindEvents() {
    byId('desktop-pref-island-btn')?.addEventListener('click', () => {
      toggleIsland();
    });
    byId('desktop-pref-quiet-btn')?.addEventListener('click', () => {
      const next = !currentPrefs.island_quiet_mode;
      updatePrefs(
        {island_quiet_mode: next},
        next ? '灵动岛已切为静默模式（仅高价值事件呼吸提示）' : '灵动岛已开启全量呼吸提示',
      );
    });
    byId('desktop-pref-close-tray-btn')?.addEventListener('click', () => {
      const next = !currentPrefs.close_to_tray;
      updatePrefs(
        {close_to_tray: next},
        next ? '关闭主窗口时将最小化到系统托盘' : '关闭主窗口时将直接退出 Avalon',
      );
    });
    byId('desktop-pref-auto-island-btn')?.addEventListener('click', () => {
      const next = !currentPrefs.auto_launch_island_on_minimize;
      updatePrefs(
        {auto_launch_island_on_minimize: next},
        next ? '已开启最小化主窗时自动呼出灵动岛' : '已关闭最小化主窗时自动呼出灵动岛',
      );
    });
    bindGatewayPrefButton(byId('desktop-pref-auto-gateway-btn'));

    window.addEventListener('avalon:desktop-prefs', ev => {
      if (ev?.detail && typeof ev.detail === 'object') applyPrefsLocally(ev.detail, false);
    });
    window.addEventListener('avalon:desktop-prefs-updated', ev => {
      if (ev?.detail && typeof ev.detail === 'object') applyPrefsLocally(ev.detail, false);
    });

    const listenFn = window.__AVALON_NATIVE__?.listenDesktopPrefs
      || (typeof window.__TAURI__?.event?.listen === 'function'
        ? (cb => window.__TAURI__.event.listen('avalon://desktop-prefs', ev => cb(ev?.payload)))
        : null);
    if (listenFn && !tauriUnlisten) {
      Promise.resolve(listenFn(payload => {
        if (payload && typeof payload === 'object') {
          applyPrefsLocally(payload, true);
        }
      })).then(unlisten => {
        if (typeof unlisten === 'function') tauriUnlisten = unlisten;
      }).catch(() => {});
    }
  }

  function init() {
    if (initialized) {
      render();
      return;
    }
    initialized = true;
    bindEvents();
    window.addEventListener('avalon:locale-changed', () => render());
    render();
    if (isDesktopShell()) {
      refresh();
    }
  }

  window.avalonDesktopPrefs = Object.freeze({
    init,
    refresh,
    render,
    updatePrefs,
    toggleIsland,
    isDesktopShell,
    getPrefs: () => ({...currentPrefs}),
  });

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init, {once: true});
  } else {
    init();
  }
})();
