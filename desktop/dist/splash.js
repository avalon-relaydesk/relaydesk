'use strict';

(function initAvalonSplash() {
  const ALLOWED_VIEWS = new Set([
    'discussion',
    'desk',
    'roundtable',
    'allowances',
    'gateway',
    'library',
    'connections',
    'artifacts',
    'extensions',
    'agents',
    'activity',
    'grants',
  ]);

  const params = new URLSearchParams(window.location.search);
  const isQuickPanel = params.get('panel') === 'quick';
  const isIsland = params.get('island') === '1';
  const isPet = params.get('pet') === '1';
  const isTransparentOverlay = isIsland || isPet;
  const isAuxWindow = isQuickPanel || isTransparentOverlay;
  const isTauriRuntime = Boolean(
    window.__TAURI__ &&
      window.__TAURI__.core &&
      typeof window.__TAURI__.core.invoke === 'function',
  );
  function safeView(value) {
    const view = typeof value === 'string' ? value.trim().toLowerCase() : '';
    if (view === 'team') return 'grants';
    return ALLOWED_VIEWS.has(view) ? view : '';
  }

  let targetView = safeView(params.get('target_view') || params.get('view'));
  window.__avalonSetTargetView = value => {
    if (!isAuxWindow) targetView = safeView(value) || targetView;
  };

  function normalizeDock(raw) {
    const clean = String(raw || '').trim().toLowerCase();
    return clean === 'left' || clean === 'right' ? clean : 'top';
  }

  function normalizeScheme(raw) {
    const clean = String(raw || '').trim().toLowerCase();
    return clean === 'light' || clean === 'dark' ? clean : '';
  }

  function applyColorScheme(scheme, persistLocal) {
    const clean = normalizeScheme(scheme);
    if (!clean || isTransparentOverlay) {
      return;
    }
    document.documentElement.dataset.colorScheme = clean;
    if (persistLocal) {
      try {
        window.localStorage.setItem('avalon.color_scheme', clean);
      } catch (_storageErr) {
        // Ignore storage errors in restricted webviews.
      }
    }
  }

  function resolveInitialColorScheme() {
    const queryScheme = normalizeScheme(params.get('scheme') || params.get('color_scheme'));
    if (queryScheme) {
      return queryScheme;
    }
    let savedScheme = '';
    try {
      savedScheme = normalizeScheme(window.localStorage.getItem('avalon.color_scheme'));
    } catch (_storageErr) {
      savedScheme = '';
    }
    if (savedScheme) {
      return savedScheme;
    }
    if (window.matchMedia && window.matchMedia('(prefers-color-scheme: light)').matches) {
      return 'light';
    }
    return 'dark';
  }

  const rawDockParam = (params.get('dock') || '').trim();
  let currentDock = normalizeDock(rawDockParam);
  let windowVisible = !(isTauriRuntime && isAuxWindow);

  if (isTransparentOverlay) {
    document.documentElement.classList.add('is-transparent-overlay');
    if (document.body) {
      document.body.classList.add(isIsland ? 'is-island-overlay' : 'is-pet-overlay');
    }
  } else {
    const initialScheme = resolveInitialColorScheme();
    applyColorScheme(initialScheme, false);
  }

  const byId = id => document.getElementById(id);
  // Tauri embeds the generated PNG. The GTK launcher reads the source artwork.
  // The neutral symbol remains visible until the image is ready.
  const launchIcon = byId('launch-icon');
  if (launchIcon && !isTransparentOverlay && !nativeBridge()?.info?.neutral_icon) {
    launchIcon.addEventListener('load', () => { launchIcon.hidden = false; }, {once: true});
    launchIcon.src = isTauriRuntime ? './128x128.png' : '../../assets/brand/avalon/identity/logo/avalon.png';
  }
  const statusDot = byId('status-dot');
  const statusTitle = byId('status-title');
  const statusBadge = byId('status-badge');
  const statusDetail = byId('status-detail');
  const runtimeMeta = byId('runtime-meta');
  const startBtn = byId('start-relay-btn');
  const retryBtn = byId('retry-btn');
  const openMainBtn = byId('open-main-btn');
  const portForm = byId('port-form');
  const portInput = byId('port-input');
  const pollNote = byId('poll-note');
  const guideTitle = byId('guide-title');
  const guideCode = byId('guide-code');

  let currentPort = 8765;
  let detectedOs = detectBrowserPlatformOs();
  let pollTimer = null;
  let busy = false;
  let redirecting = false;

  function detectBrowserPlatformOs() {
    const raw = String((navigator && (navigator.platform || navigator.userAgent)) || '').toLowerCase();
    if (raw.includes('mac') || raw.includes('darwin')) {
      return 'macos';
    }
    if (raw.includes('win')) {
      return 'windows';
    }
    if (raw.includes('linux')) {
      return 'linux';
    }
    return '';
  }

  function formatManualStartHint(port) {
    if (detectedOs === 'macos') {
      return (
        '请在终端运行 launchctl kickstart -k gui/$(id -u)/org.avalon.relaydesk 或 python3 -m desk.server --port ' +
        port
      );
    }
    if (detectedOs === 'windows') {
      return '请在终端运行 python -m desk.service run --port ' + port;
    }
    return (
      '请在终端运行 systemctl --user start relaydesk.service 或 python3 -m desk.server --port ' +
      port
    );
  }

  function updateRecoveryGuide() {
    if (!guideTitle || !guideCode) {
      return;
    }
    if (detectedOs === 'macos') {
      guideTitle.textContent = '离线手动启动命令（macOS）';
      guideCode.textContent =
        '# 通过 macOS launchd 常驻服务启动\n' +
        'launchctl kickstart -k gui/$(id -u)/org.avalon.relaydesk\n' +
        '# 或在 Avalon 目录直接运行：\n' +
        'python3 -m desk.server --port ' +
        currentPort;
      return;
    }
    if (detectedOs === 'windows') {
      guideTitle.textContent = '离线手动启动命令（Windows）';
      guideCode.textContent =
        '# 在 Avalon 目录启动本机托管服务\n' +
        'python -m desk.service run --port ' +
        currentPort +
        '\n# 或仅启动 HTTP 中继：\n' +
        'python -m desk.server --port ' +
        currentPort;
      return;
    }
    guideTitle.textContent = '离线手动启动命令（macOS / Linux / 通用）';
    guideCode.textContent =
      '# macOS（launchd 常驻服务）\n' +
      'launchctl kickstart -k gui/$(id -u)/org.avalon.relaydesk\n' +
      '# Linux（systemd 用户服务）\n' +
      'systemctl --user start relaydesk.service\n' +
      '# 通用（在 Avalon 目录直接运行）\n' +
      'python3 -m desk.server --port ' +
      currentPort;
  }

  updateRecoveryGuide();

  if (isQuickPanel) {
    document.body.classList.add('is-quick-mode');
    openMainBtn.hidden = false;
  }

  function tauriInvoke(cmd, args) {
    const core = window.__TAURI__ && window.__TAURI__.core;
    if (!core || typeof core.invoke !== 'function') {
      return null;
    }
    return core.invoke(cmd, args || {});
  }

  function nativeBridge() {
    return window.__AVALON_NATIVE__ || null;
  }

  function buildTargetUrl(port) {
    const base = 'http://127.0.0.1:' + String(port);
    if (isIsland) {
      return base + '/?island=1&dock=' + encodeURIComponent(currentDock);
    }
    if (isPet) {
      return base + '/?pet=1';
    }
    if (isQuickPanel) {
      return base + '/?view=allowances&compact=1';
    }
    if (targetView) {
      return base + '/?view=' + encodeURIComponent(targetView);
    }
    return base + '/';
  }

  function setStatus(kind, badge, title, detail) {
    statusDot.className = 'status-dot state-' + kind;
    statusBadge.textContent = badge;
    statusTitle.textContent = title;
    statusDetail.textContent = detail;
  }

  async function fetchWithTimeout(url, options, timeoutMs) {
    if (typeof AbortSignal !== 'undefined' && typeof AbortSignal.timeout === 'function') {
      return fetch(url, Object.assign({}, options, { signal: AbortSignal.timeout(timeoutMs) }));
    }
    if (typeof AbortController === 'function') {
      const controller = new AbortController();
      const timer = setTimeout(() => controller.abort(), timeoutMs);
      try {
        return await fetch(url, Object.assign({}, options, { signal: controller.signal }));
      } finally {
        clearTimeout(timer);
      }
    }
    return fetch(url, options);
  }

  async function probeViaFetch(port) {
    const url = 'http://127.0.0.1:' + String(port);
    const started = performance.now();
    try {
      const hz = await fetchWithTimeout(
        url + '/healthz',
        {
          method: 'GET',
          cache: 'no-store',
        },
        1500,
      );
      if (hz.status === 200) {
        try {
          const hzData = await hz.json();
          if (hzData && hzData.ok === true && hzData.service === 'avalon-relaydesk') {
            const latency = Math.round(performance.now() - started);
            return {
              ok: true,
              reachable: true,
              authenticated: false,
              port,
              url,
              status_code: 200,
              latency_ms: latency,
              state: 'online',
              message: '本机 Avalon 中继在线（/healthz HTTP 200 · ' + latency + ' ms）',
            };
          }
        } catch (_jsonErr) {
          // Fall through to /api/me verification.
        }
      }

      const response = await fetchWithTimeout(
        url + '/api/me',
        {
          method: 'GET',
          cache: 'no-store',
        },
        1500,
      );
      const latency = Math.round(performance.now() - started);
      const ctype = (response.headers.get('content-type') || '').toLowerCase();
      let payload = null;
      if (ctype.includes('application/json')) {
        try {
          payload = await response.json();
        } catch (_parseErr) {
          payload = null;
        }
      }
      const isAvalon200 =
        response.status === 200 &&
        payload &&
        typeof payload === 'object' &&
        typeof payload.id === 'string' &&
        ('features' in payload || 'members' in payload || 'is_owner' in payload);
      const isAvalon401 =
        response.status === 401 &&
        payload &&
        typeof payload === 'object' &&
        typeof payload.error === 'string' &&
        payload.error.length > 0;
      const ok = Boolean(isAvalon200 || isAvalon401);
      return {
        ok,
        reachable: true,
        authenticated: Boolean(isAvalon200),
        port,
        url,
        status_code: response.status,
        latency_ms: latency,
        state: isAvalon200 ? 'online' : isAvalon401 ? 'auth_required' : 'degraded',
        message: ok
          ? '本机 Avalon 中继在线（HTTP ' + response.status + ' · ' + latency + ' ms）'
          : '端口 ' + port + ' 返回 HTTP ' + response.status + '，未通过 Avalon 服务特征校验',
      };
    } catch (_err) {
      return {
        ok: false,
        reachable: false,
        authenticated: false,
        port,
        url,
        status_code: null,
        latency_ms: Math.round(performance.now() - started),
        state: 'offline',
        message: '本机 Avalon 中继未运行（127.0.0.1:' + port + ' 不可达）',
      };
    }
  }

  async function probeRelay(port) {
    const ipc = tauriInvoke('check_relay_health', { port });
    if (ipc) {
      return ipc;
    }
    const bridge = nativeBridge();
    if (bridge && typeof bridge.checkHealth === 'function') {
      return bridge.checkHealth(port);
    }
    return probeViaFetch(port);
  }

  function schedulePoll(delayMs) {
    clearTimeout(pollTimer);
    if (redirecting || !windowVisible) {
      return;
    }
    pollTimer = setTimeout(() => {
      if (!windowVisible) {
        return;
      }
      if (document.activeElement === portInput) {
        schedulePoll(3000);
        return;
      }
      runHealthCheck(false);
    }, delayMs);
  }

  async function runHealthCheck(manual) {
    if (busy || redirecting || (!windowVisible && !manual)) {
      return;
    }
    busy = true;
    retryBtn.disabled = true;
    if (manual) {
      setStatus('checking', '检测中', '正在探测本机 Avalon 中继服务…', '目标地址：http://127.0.0.1:' + currentPort);
    }

    try {
      const health = await probeRelay(currentPort);
      if (health && health.ok) {
        redirecting = true;
        clearTimeout(pollTimer);
        const nextUrl = buildTargetUrl(health.port || currentPort);
        if (isTransparentOverlay) {
          window.location.replace(nextUrl);
          return;
        }
        setStatus('online', '在线', '本机 Avalon 中继已就绪，正在进入星海工作台…', health.message || nextUrl);
        pollNote.textContent = '即将跳转至 ' + nextUrl;
        window.location.replace(nextUrl);
        return;
      }

      const detail = (health && health.message) || ('127.0.0.1:' + currentPort + ' 当前不可达');
      setStatus('offline', '离线', '尚未检测到运行中的 Avalon 中继服务', detail);
      pollNote.textContent = '每 4 秒自动重检，服务启动后将自动进入';
      schedulePoll(4000);
    } catch (err) {
      setStatus('error', '异常', '健康检查调用失败', String(err && err.message ? err.message : err));
      schedulePoll(5000);
    } finally {
      busy = false;
      retryBtn.disabled = false;
    }
  }

  async function handleStartRelay() {
    startBtn.disabled = true;
    setStatus('checking', '启动中', '正在启动本机 Avalon 中继服务…', '端口 127.0.0.1:' + currentPort);
    try {
      const ipc = tauriInvoke('start_local_relay', {});
      if (ipc) {
        const res = await ipc;
        setStatus('checking', '等待就绪', '已触发服务启动，正在等待端口响应…', (res && res.message) || '');
        schedulePoll(1200);
        return;
      }
      const bridge = nativeBridge();
      if (bridge && typeof bridge.startRelay === 'function') {
        const res = await bridge.startRelay(currentPort);
        setStatus('checking', '等待就绪', '已触发服务启动，正在等待端口响应…', (res && res.message) || '');
        schedulePoll(1200);
        return;
      }
      setStatus(
        'offline',
        '需手动启动',
        '当前预览模式不支持直接拉起本机进程',
        formatManualStartHint(currentPort),
      );
      schedulePoll(3000);
    } catch (err) {
      setStatus('error', '启动失败', '无法自动启动本机 Avalon 中继', String(err && err.message ? err.message : err));
      schedulePoll(4000);
    } finally {
      startBtn.disabled = false;
    }
  }

  async function handlePortSubmit(event) {
    event.preventDefault();
    const parsed = Number.parseInt(portInput.value, 10);
    if (!Number.isInteger(parsed) || parsed < 1 || parsed > 65535) {
      setStatus('error', '端口无效', '请输入 1 到 65535 之间的有效端口号', '仅支持本机回环地址 127.0.0.1');
      return;
    }
    currentPort = parsed;
    updateRecoveryGuide();
    const ipc = tauriInvoke('set_relay_port', { port: parsed });
    if (ipc) {
      try {
        await ipc;
      } catch (err) {
        setStatus('error', '保存失败', '更新中继端口失败', String(err));
        return;
      }
    }
    runHealthCheck(true);
  }

  async function handleOpenMain() {
    const ipc = tauriInvoke('focus_main_window', { view: null });
    if (ipc) {
      await ipc;
      return;
    }
    const bridge = nativeBridge();
    if (bridge && typeof bridge.focusMain === 'function') {
      bridge.focusMain();
    }
  }

  async function syncPersistedColorScheme() {
    if (isTransparentOverlay || !isTauriRuntime) {
      return;
    }
    const prefsIpc = tauriInvoke('get_desktop_prefs', {});
    if (!prefsIpc) {
      return;
    }
    try {
      const prefs = await prefsIpc;
      const persisted = normalizeScheme(prefs && prefs.color_scheme);
      if (persisted) {
        applyColorScheme(persisted, true);
        return;
      }
      const fallback = normalizeScheme(document.documentElement.dataset.colorScheme) || resolveInitialColorScheme();
      const syncIpc = tauriInvoke('set_color_scheme', { scheme: fallback });
      if (syncIpc && typeof syncIpc.catch === 'function') {
        syncIpc.catch(() => {});
      }
    } catch (_err) {
      // Fall back to system/local preference.
    }
  }

  async function hydrateRuntimeInfo() {
    await syncPersistedColorScheme();
    if (isIsland && !rawDockParam) {
      const dockIpc = tauriInvoke('island_get_dock', {});
      if (dockIpc) {
        try {
          const savedDock = await dockIpc;
          if (savedDock) {
            currentDock = normalizeDock(savedDock);
          }
        } catch (_err) {
          // Fall back to default top dock.
        }
      }
    }
    const ipc = tauriInvoke('get_desktop_info', {});
    if (ipc) {
      try {
        const info = await ipc;
        if (!isAuxWindow && !targetView) targetView = safeView(info?.target_view);
        if (info && info.relay_port) {
          currentPort = info.relay_port;
          portInput.value = String(currentPort);
        }
        if (info && info.os) {
          detectedOs = String(info.os).toLowerCase();
          updateRecoveryGuide();
        }
        if (info) {
          runtimeMeta.textContent =
            '运行时：' + info.runtime + ' · ' + info.os + '/' + info.arch + ' · v' + info.version;
        }
        return;
      } catch (_err) {
        // Fall through to browser metadata.
      }
    }
    const bridge = nativeBridge();
    if (bridge && bridge.info) {
      currentPort = bridge.info.relay_port || currentPort;
      portInput.value = String(currentPort);
      if (bridge.info.os) {
        detectedOs = String(bridge.info.os).toLowerCase();
        updateRecoveryGuide();
      }
      runtimeMeta.textContent =
        '运行时：' + bridge.info.runtime + ' · ' + bridge.info.os + '/' + bridge.info.arch + ' · v' + bridge.info.version;
      return;
    }
    runtimeMeta.textContent = '运行时：本地桌面离线引导页 · 仅连接 127.0.0.1 回环中继';
  }

  function setSplashWindowVisible(visible) {
    const nextVisible = Boolean(visible);
    if (windowVisible === nextVisible) {
      return;
    }
    windowVisible = nextVisible;
    if (!windowVisible) {
      clearTimeout(pollTimer);
      pollTimer = null;
      return;
    }
    if (!redirecting) {
      hydrateRuntimeInfo().finally(() => runHealthCheck(true));
    }
  }

  window.__avalonSetWindowVisible = setSplashWindowVisible;
  window.__avalonApplyDesktopPrefs = prefs => {
    const persisted = normalizeScheme(prefs && prefs.color_scheme);
    if (persisted) {
      applyColorScheme(persisted, true);
    }
  };

  startBtn.addEventListener('click', handleStartRelay);
  retryBtn.addEventListener('click', () => runHealthCheck(true));
  openMainBtn.addEventListener('click', handleOpenMain);
  portForm.addEventListener('submit', handlePortSubmit);

  if (isTauriRuntime && isAuxWindow) {
    // Hidden auxiliary windows stay completely idle on cold start (zero SSE / zero polling)
    // until explicitly summoned by lib.rs via navigate() or __avalonSetWindowVisible(true).
    if (pollNote) {
      pollNote.textContent = '待唤醒后自动连接本机 Avalon 中继';
    }
    syncPersistedColorScheme();
  } else {
    hydrateRuntimeInfo().finally(() => runHealthCheck(true));
  }
})();
