'use strict';

/* Avalon v3.5 Unified Native Bridge Facade (web/native-bridge.js)
 * Loaded first with defer in web/index.html (before /markdown.js & /app.js).
 * When running inside Tauri v2 (window.__TAURI__.core.invoke) and no GTK3
 * UserScript bridge has already installed window.__AVALON_NATIVE__, exposes a
 * frozen 1:1 window.__AVALON_NATIVE__ facade delegating to Tauri v2 commands.
 *
 * Strict CSP compliant: zero inline styles, zero raw HTML injection, zero external URLs.
 */
(() => {
  if (window.__AVALON_NATIVE__) return;
  const invoke = window.__TAURI__?.core?.invoke;
  if (typeof invoke !== 'function') return;

  function safeInvoke(cmd, args) {
    try {
      const p = args !== undefined ? invoke(cmd, args) : invoke(cmd);
      if (p && typeof p.catch === 'function') {
        return p.catch(() => null);
      }
      return Promise.resolve(p);
    } catch {
      return Promise.resolve(null);
    }
  }

  function normalizeDock(mode) {
    const clean = String(mode || '').trim().toLowerCase();
    return clean === 'left' || clean === 'right' ? clean : 'top';
  }

  const WINDOW_ACTION_MAP = Object.freeze({
    minimize: 'window_minimize',
    toggle_maximize: 'window_toggle_maximize',
    close: 'window_close',
    quit: 'quit_app',
    start_drag: 'window_start_drag',
  });

  const info = Object.freeze({
    platform: 'tauri',
    version: '3.5.1',
    frameless: false,
    backdrop_blur_supported: true,
    auto_island_on_minimize: true,
  });

  function sanitizeDesktopPrefsPatch(patch) {
    const src = patch && typeof patch === 'object' ? patch : {};
    const out = {};
    for (const key of [
      'island_enabled',
      'island_quiet_mode',
      'close_to_tray',
      'auto_launch_island_on_minimize',
      'auto_start_model_gateway',
    ]) {
      if (typeof src[key] === 'boolean') out[key] = src[key];
    }
    if (out.auto_start_model_gateway === undefined && typeof src.autoStartModelGateway === 'boolean') {
      out.auto_start_model_gateway = src.autoStartModelGateway;
    }
    const rawPort = src.model_gateway_port !== undefined ? src.model_gateway_port : src.modelGatewayPort;
    if (rawPort !== undefined && rawPort !== null && rawPort !== '' && typeof rawPort !== 'boolean') {
      const port = Number(rawPort);
      if (Number.isInteger(port) && port >= 1 && port <= 65535) {
        out.model_gateway_port = port;
      }
    }
    return out;
  }

  window.__AVALON_NATIVE__ = Object.freeze({
    info,

    focusMain() {
      return safeInvoke('focus_main_window', {view: null});
    },

    openView(view) {
      const clean = view ? String(view).trim() : '';
      return safeInvoke('focus_main_window', {view: clean || null});
    },

    summonDesktopPet() {
      return safeInvoke('toggle_saber_pet');
    },

    toggleDesktopIsland() {
      return safeInvoke('toggle_dynamic_island');
    },

    getDesktopPrefs() {
      return safeInvoke('get_desktop_prefs');
    },

    setDesktopPrefs(patch) {
      const clean = sanitizeDesktopPrefsPatch(patch);
      return safeInvoke('set_desktop_prefs', {prefs: clean, ...clean});
    },

    setIslandIgnoreCursor(ignore) {
      return safeInvoke('set_island_ignore_cursor', {ignore: Boolean(ignore)});
    },

    islandRendererReady() {
      return safeInvoke('island_renderer_ready');
    },

    listenDesktopPrefs(handler) {
      const listen = window.__TAURI__?.event?.listen;
      if (typeof listen !== 'function' || typeof handler !== 'function') {
        return Promise.resolve(null);
      }
      try {
        return Promise.resolve(listen('avalon://desktop-prefs', ev => handler(ev?.payload ?? null))).catch(() => null);
      } catch {
        return Promise.resolve(null);
      }
    },

    setIslandHitRect(x, y, w, h, expanded) {
      return safeInvoke('set_island_hit_rect', {
        x: Math.round(Number(x) || 0),
        y: Math.round(Number(y) || 0),
        w: Math.round(Number(w) || 0),
        h: Math.round(Number(h) || 0),
        ...(typeof expanded === 'boolean' ? {expanded} : {}),
      });
    },

    islandStartDrag() {
      return safeInvoke('island_start_drag');
    },

    setIslandDock(mode) {
      const dock = normalizeDock(mode);
      return safeInvoke('island_set_dock', {mode: dock, dock});
    },

    resetIslandPosition() {
      return safeInvoke('island_reset_position');
    },

    showIslandMenu(x, y) {
      const nx = Number(x);
      const ny = Number(y);
      return safeInvoke('show_island_menu', {
        x: Number.isFinite(nx) ? Math.round(nx) : null,
        y: Number.isFinite(ny) ? Math.round(ny) : null,
      });
    },

    petStartDrag() {
      return safeInvoke('pet_start_drag');
    },

    setColorScheme(scheme) {
      const normalized = scheme === 'light' ? 'light' : 'dark';
      return safeInvoke('set_color_scheme', {scheme: normalized});
    },

    windowAction(action) {
      const key = String(action || '').trim();
      const cmd = WINDOW_ACTION_MAP[key];
      if (!cmd) return Promise.resolve(null);
      return safeInvoke(cmd);
    },

    quitApp() {
      return safeInvoke('quit_app');
    },

    async copyText(text) {
      const str = String(text ?? '');
      if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
        try {
          await navigator.clipboard.writeText(str);
          return true;
        } catch {
          return false;
        }
      }
      return false;
    },

    startRelay() {
      try {
        return invoke('start_local_relay');
      } catch (err) {
        return Promise.reject(err);
      }
    },

    sendNotification(title, body) {
      return safeInvoke('send_native_notification', {
        title: String(title ?? ''),
        body: String(body ?? ''),
      });
    },

    openExternalUrl(url) {
      const clean = String(url ?? '').trim();
      if (!clean.startsWith('https://')) return Promise.resolve(false);
      return safeInvoke('open_external_url', {url: clean});
    },
  });
})();
