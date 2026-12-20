'use strict';

/* Avalon v3.5 Zero-Friction Pairing UX 2.0 Module (web/pairing-dialog.js)
 * Extracted from web/app.js.
 * Endpoints:
 *   GET      /api/nodes/network
 *   GET|POST /api/edge/config
 *   POST     /api/nodes/pair/start
 *   POST     /api/nodes/pair/join
 *   GET      /api/nodes/pair/status?code=...
 *   POST     /api/nodes/pair/confirm
 *   GET      /api/nodes
 *   PATCH    /api/nodes/<node_id>/trust
 *   DELETE   /api/nodes/<node_id>
 *   POST     /api/nodes/<node_id>/command  (kind="ping")
 * Strict CSP compliant: DOM API only, lazy-loads /qr-svg.js, zero inline styles,
 * zero raw HTML injection.
 */
(() => {
  const NODE_TRANSPORT_META = Object.freeze({
    lan_direct: {label: '局域网直连', tone: 'ok'},
    tailscale_direct: {label: 'Tailscale 直连', tone: 'info'},
    tailscale_p2p: {label: 'Tailscale 直连', tone: 'info'},
    tailscale_derp: {label: 'Tailscale DERP', tone: 'info'},
    e2ee_relay: {label: 'E2EE 盲中继', tone: 'gold'},
    'hub-proxy': {label: '中枢转发', tone: 'info'},
  });

  const NODE_TRUST_META = Object.freeze({
    owner_self: {
      id: 'owner_self',
      label: '自有设备 · 全权',
      shortLabel: '自有全权',
      badgeClass: 'is-owner',
      toggleLabel: '降为外部受控',
      sasToggleLabel: '切为外部受控',
      nextTier: 'external_peer',
      desc: '全权直连互通，允许跨机下达 Saber 统筹、任务与文件协作。',
    },
    external_peer: {
      id: 'external_peer',
      label: '外部节点 · 受控',
      shortLabel: '外部受控',
      badgeClass: 'is-external',
      toggleLabel: '升为自有全权',
      sasToggleLabel: '切为自有全权',
      nextTier: 'owner_self',
      desc: '仅放行心跳、连通测试与受控圆桌/交接，禁止直接操控本机 Saber。',
    },
  });

  const PAIR_MODE_META = Object.freeze({
    direct: {
      label: '局域网 / Tailscale 直连',
      tone: 'ok',
      desc: '免外部中继直连模式：对端粘贴完整钥匙可在局域网或 Tailscale 直接握手；同网段也可直接输入 6 位短码。',
    },
    hybrid: {
      label: '直连 + E2EE 盲中继双通道',
      tone: 'info',
      desc: '双通道模式：优先尝试局域网与 Tailscale 直连，跨公网时自动通过 E2EE 盲中继完成加密握手。',
    },
    relay: {
      label: 'E2EE 盲中继通道',
      tone: 'gold',
      desc: '跨外网盲中继模式：密钥交换与数据全程端到端加密，中继仅转发密文信封。',
    },
  });

  const RELAY_PROFILE_LABELS = Object.freeze({
    direct_only: '仅直连',
    official_public: '官方盲中继',
    custom: '自托管中继',
  });

  function normalizeTrustTier(raw, fallback = 'external_peer') {
    const clean = String(raw || '').trim();
    if (clean === 'owner_self') return 'owner_self';
    if (clean === 'external_peer') return 'external_peer';
    return fallback;
  }

  let pairPollTimer = null;
  let pairCountdownTimer = null;
  let pairPollBusy = false;
  let pairActiveCode = '';
  let pairActiveKey = '';
  let pairActiveUrl = '';
  let pairCurrentSasCode = '';
  let pairExpectedSasDigits = '';
  let pairSasVerifiedChecked = false;
  let pairSasInputDigits = '';
  let pairExpiresAtMs = 0;
  let pairModeTab = 'start';
  let pairConfirmed = false;
  let pairDone = false;
  let pairBusy = false;
  let pairRelayProfile = 'direct_only';
  let pairOfficialUrl = '';
  let pairOfficialAvailable = false;
  let pairNetworkState = null;
  let pairSelectedTrustTier = 'external_peer';
  let pairHighlightTimer = null;
  let pairFocusedNodeId = '';
  const pairPingResults = new Map();
  window.addEventListener('avalon:catalog-privacy', () => pairPingResults.clear());
  const pairTrustUpdating = new Set();
  const pairUnbindConfirming = new Set();
  const pairUnbindBusy = new Set();

  function bridge() {
    return window.avalonAppBridge || {};
  }

  function byId(id) {
    return document.getElementById(id);
  }

  function makeEl(tag, text, cls) {
    if (typeof bridge().el === 'function') return bridge().el(tag, text, cls);
    const node = document.createElement(tag);
    if (text !== undefined && text !== null) node.textContent = String(text);
    if (cls) node.className = cls;
    return node;
  }

  function makeGlyph(symbolId, cls = 'glyph') {
    if (typeof bridge().svgGlyph === 'function') return bridge().svgGlyph(symbolId, cls);
    if (typeof window.avalonV35Ui?.iconUse === 'function') return window.avalonV35Ui.iconUse(symbolId, cls);
    return makeEl('span', '', cls);
  }

  function getMe() {
    return typeof bridge().getMe === 'function' ? bridge().getMe() : (typeof me !== 'undefined' ? me : null);
  }

  function getNodes() {
    const list = typeof bridge().getFederatedNodes === 'function'
      ? bridge().getFederatedNodes()
      : (typeof saberFederatedNodes !== 'undefined' ? saberFederatedNodes : []);
    return Array.isArray(list) ? list : [];
  }

  function setNodes(list) {
    if (typeof bridge().setFederatedNodes === 'function') {
      bridge().setFederatedNodes(list);
    } else if (typeof saberFederatedNodes !== 'undefined') {
      saberFederatedNodes = list;
    }
  }

  function getLocalNodeId() {
    return typeof bridge().getLocalNodeId === 'function'
      ? bridge().getLocalNodeId()
      : (typeof saberLocalNodeId !== 'undefined' ? saberLocalNodeId : '');
  }

  function setLocalNodeId(id) {
    if (typeof bridge().setLocalNodeId === 'function') {
      bridge().setLocalNodeId(id);
    } else if (typeof saberLocalNodeId !== 'undefined') {
      saberLocalNodeId = id;
    }
  }

  function setStatus(id, msg = '', isError = false) {
    const fn = bridge().statusLine || (typeof statusLine === 'function' ? statusLine : null);
    if (fn) {
      fn(id, msg, isError);
      return;
    }
    const target = byId(id);
    if (!target) return;
    target.textContent = msg;
    target.classList.toggle('error', Boolean(isError && msg));
    target.hidden = !msg;
  }

  function notify(msg) {
    const fn = bridge().notice || (typeof notice === 'function' ? notice : null);
    if (fn) fn(msg);
  }

  function fmtTime(val, detailed = false) {
    const fn = bridge().time || (typeof time === 'function' ? time : null);
    return fn ? fn(val, detailed) : String(val || '');
  }

  function requestApi(path, body, timeoutMs = 10000, method = undefined) {
    const fn = bridge().saberApi || (typeof saberApi === 'function' ? saberApi : null);
    if (fn) return fn(path, body, timeoutMs, method);
    return Promise.reject(new Error('中继 API 尚未初始化'));
  }

  async function copySafe(text) {
    const fn = bridge().copyTextSafe || (typeof copyTextSafe === 'function' ? copyTextSafe : null);
    if (fn) return fn(text);
    if (navigator.clipboard?.writeText) return navigator.clipboard.writeText(String(text || ''));
    throw new Error('clipboard unavailable');
  }

  async function ensureQrModuleLoaded() {
    if (window.AvalonQR?.renderSvg) return window.AvalonQR;
    const loader = bridge().loadFeatureScript || (typeof loadFeatureScript === 'function' ? loadFeatureScript : null);
    if (loader) {
      try {
        await loader('/qr-svg.js');
      } catch {
        return null;
      }
    }
    return window.AvalonQR || null;
  }

  function normalizeSasDigits(raw) {
    return String(raw || '').replace(/\D+/g, '').slice(0, 6);
  }

  function getSasVerificationState() {
    const expected = normalizeSasDigits(pairExpectedSasDigits);
    const typed = normalizeSasDigits(pairSasInputDigits);
    const hasTyped = typed.length > 0;
    const digitsMatch = Boolean(expected && typed.length === 6 && typed === expected);
    const digitsMismatch = Boolean(hasTyped && expected && (typed.length === 6 ? typed !== expected : !expected.startsWith(typed)));
    const verified = !digitsMismatch && (digitsMatch || Boolean(pairSasVerifiedChecked && !hasTyped));
    return {expected, typed, hasTyped, digitsMatch, digitsMismatch, verified};
  }

  function updatePairConfirmGate() {
    const confirmBtn = byId('pair-confirm-btn');
    const hintEl = byId('pair-sas-verify-hint');
    const chk = byId('pair-sas-verified-check');
    const inp = byId('pair-sas-confirm-input');
    const state = getSasVerificationState();
    const lockedOut = pairBusy || pairConfirmed || pairDone || !pairCurrentSasCode;

    if (chk) {
      chk.disabled = lockedOut;
      if (state.digitsMatch && !chk.checked) {
        chk.checked = true;
        pairSasVerifiedChecked = true;
      }
    }
    if (inp) {
      inp.disabled = lockedOut;
      inp.setAttribute('aria-invalid', String(state.digitsMismatch));
    }
    if (hintEl) {
      if (pairDone) {
        hintEl.textContent = '双方指纹核验已完成。';
        hintEl.dataset.tone = 'ok';
      } else if (pairConfirmed) {
        hintEl.textContent = '本机已提交核验结果，等待对端确认…';
        hintEl.dataset.tone = 'info';
      } else if (state.digitsMismatch) {
        hintEl.textContent = '输入的 6 位数字与当前安全指纹不一致，请勿盲目确认，建议核实或中止配对。';
        hintEl.dataset.tone = 'error';
      } else if (state.digitsMatch) {
        hintEl.textContent = '6 位数字校验一致，可点击「确认配对」完成安全握手。';
        hintEl.dataset.tone = 'ok';
      } else if (state.verified) {
        hintEl.textContent = '已勾选核对一致，可点击「确认配对」。';
        hintEl.dataset.tone = 'ok';
      } else {
        hintEl.textContent = '请先勾选确认或输入对端 6 位数字核对码后，才可启用「确认配对」。';
        hintEl.dataset.tone = 'muted';
      }
    }
    if (confirmBtn) {
      confirmBtn.disabled = lockedOut || !state.verified;
      confirmBtn.textContent = pairDone ? '已完成配对' : (pairConfirmed ? '等待对端确认…' : '确认配对');
    }
  }

  function renderPairTrustSelectionUi() {
    const tier = normalizeTrustTier(pairSelectedTrustTier, 'external_peer');
    const meta = NODE_TRUST_META[tier];
    const picker = byId('pair-trust-picker');
    if (picker) {
      for (const btn of picker.querySelectorAll('button[data-trust-tier]')) {
        const active = btn.dataset.trustTier === tier;
        btn.setAttribute('aria-checked', String(active));
        btn.classList.toggle('is-selected', active);
      }
    }
    const activePill = byId('pair-trust-active-pill');
    if (activePill) {
      activePill.textContent = meta.label;
      activePill.className = `pair-trust-pill ${meta.badgeClass}`;
      activePill.dataset.trustTier = tier;
    }
    const sasBadge = byId('pair-sas-trust-badge');
    if (sasBadge) {
      sasBadge.textContent = meta.label;
      sasBadge.className = `pair-trust-pill ${meta.badgeClass}`;
      sasBadge.dataset.trustTier = tier;
    }
    const sasToggle = byId('pair-sas-trust-toggle');
    if (sasToggle) {
      sasToggle.textContent = meta.sasToggleLabel;
      sasToggle.disabled = pairBusy || pairConfirmed || pairDone;
    }
  }

  function setPairSelectedTrustTier(nextTier) {
    pairSelectedTrustTier = normalizeTrustTier(nextTier, 'external_peer');
    renderPairTrustSelectionUi();
  }

  function stopPairPolling() {
    if (pairPollTimer) {
      clearInterval(pairPollTimer);
      pairPollTimer = null;
    }
  }

  function stopPairCountdown() {
    if (pairCountdownTimer) {
      clearInterval(pairCountdownTimer);
      pairCountdownTimer = null;
    }
  }

  function setPairModeTab(nextTab) {
    pairModeTab = nextTab === 'join' ? 'join' : 'start';
    const tabs = byId('pair-mode-tabs');
    if (tabs) {
      for (const btn of tabs.querySelectorAll('button[data-pair-tab]')) {
        const active = btn.dataset.pairTab === pairModeTab;
        btn.setAttribute('aria-selected', String(active));
        btn.removeAttribute('aria-pressed');
        btn.tabIndex = active ? 0 : -1;
      }
    }
    const startPane = byId('pair-pane-start');
    const joinPane = byId('pair-pane-join');
    if (startPane) startPane.hidden = pairModeTab !== 'start';
    if (joinPane) joinPane.hidden = pairModeTab !== 'join';
    if (pairModeTab === 'join') {
      updatePairInputDetection();
    }
  }

  function formatPairCodeDisplay(code) {
    const clean = String(code || '').trim().toUpperCase();
    if (/^\d{6}$/.test(clean)) return `${clean.slice(0, 3)} ${clean.slice(3)}`;
    if (/^[A-Z0-9]{8}$/.test(clean)) return `${clean.slice(0, 4)}-${clean.slice(4)}`;
    return clean;
  }

  function parseTimestampMs(raw) {
    if (raw === null || raw === undefined || raw === '') return 0;
    if (typeof raw === 'number' && Number.isFinite(raw)) {
      return raw < 1e12 ? raw * 1000 : raw;
    }
    const num = Number(raw);
    if (Number.isFinite(num) && /^\d+(\.\d+)?$/.test(String(raw).trim())) {
      return num < 1e12 ? num * 1000 : num;
    }
    const parsed = Date.parse(String(raw));
    return Number.isFinite(parsed) ? parsed : 0;
  }

  function formatRelativeHeartbeat(raw) {
    const ms = parseTimestampMs(raw);
    if (!ms) return '暂无心跳';
    const diffSec = Math.max(0, Math.floor((Date.now() - ms) / 1000));
    if (diffSec < 15) return '刚刚';
    if (diffSec < 60) return `${diffSec} 秒前`;
    const min = Math.floor(diffSec / 60);
    if (min < 60) return `${min} 分钟前`;
    const hr = Math.floor(min / 60);
    if (hr < 24) return `${hr} 小时前`;
    return fmtTime(ms);
  }

  function shortRelayHost(url) {
    const s = String(url || '').trim();
    if (!s) return '';
    try {
      return new URL(s).host;
    } catch {
      return s.length > 28 ? `${s.slice(0, 27)}…` : s;
    }
  }

  function decodePairKeyPreview(raw) {
    const trimmed = String(raw || '').trim();
    const match = trimmed.match(/^avalon-pair:\/\/v\d+\/([A-Za-z0-9_-]+)$/i);
    if (!match) return {valid: false, reason: 'format'};
    try {
      const b64 = match[1].replace(/-/g, '+').replace(/_/g, '/');
      const pad = b64.length % 4 === 0 ? '' : '='.repeat(4 - (b64.length % 4));
      const bin = atob(b64 + pad);
      const bytes = new Uint8Array(bin.length);
      for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
      const text = new TextDecoder('utf-8').decode(bytes);
      const obj = JSON.parse(text);
      if (!obj || typeof obj !== 'object') return {valid: false, reason: 'json'};
      const expMs = parseTimestampMs(obj.exp || obj.expires_at);
      const expired = Boolean(expMs && expMs <= Date.now());
      const eps = Array.isArray(obj.eps) ? obj.eps.filter(Boolean) : [];
      return {
        valid: true,
        code: String(obj.code || '').trim(),
        nodeId: String(obj.node_id || '').trim(),
        displayName: String(obj.display_name || obj.node_id || '').trim(),
        endpoints: eps,
        relayUrl: String(obj.rv || obj.rendezvous_url || '').trim(),
        expMs,
        expired,
      };
    } catch {
      return {valid: false, reason: 'decode'};
    }
  }

  function detectPairInput(rawValue) {
    const trimmed = String(rawValue || '').trim();
    if (!trimmed) {
      return {
        kind: 'empty',
        badge: '自动识别',
        text: '支持 avalon-pair:// 完整钥匙（跨网/Tailscale/局域网通用）与 6/8 位局域网短码。',
        input: '',
        code: '',
      };
    }
    if (/^avalon-pair:\/\//i.test(trimmed)) {
      const preview = decodePairKeyPreview(trimmed);
      if (preview.valid) {
        const target = preview.displayName || preview.nodeId || '远端设备';
        const parts = [`目标：${target}`];
        if (preview.endpoints.length) parts.push(`${preview.endpoints.length} 个直连候选`);
        if (preview.relayUrl) parts.push('含盲中继兜底');
        if (preview.expired) {
          return {
            kind: 'warn',
            badge: '钥匙已过期',
            text: `${parts.join(' · ')}（该钥匙已超过有效期，请让对端重新生成）`,
            input: trimmed,
            code: preview.code,
            preview,
          };
        }
        return {
          kind: 'pair_key',
          badge: '完整配对钥匙',
          text: `${parts.join(' · ')} · 自动择优直连或盲中继`,
          input: trimmed,
          code: preview.code,
          preview,
        };
      }
      return {
        kind: 'warn',
        badge: '钥匙格式待补全',
        text: '已检测到 avalon-pair:// 前缀，请确认已粘贴完整的配对钥匙文本。',
        input: trimmed,
        code: '',
      };
    }
    const clean = trimmed.replace(/[\s-]+/g, '').toUpperCase();
    if (/^\d{6}$/.test(clean)) {
      return {
        kind: 'short_code',
        badge: '6 位短码',
        text: `短码 ${formatPairCodeDisplay(clean)} · 将通过局域网自动发现或已启用中继连接。`,
        input: clean,
        code: clean,
      };
    }
    if (/^[A-Z0-9]{8}$/.test(clean)) {
      return {
        kind: 'short_code',
        badge: '8 位短码',
        text: `短码 ${formatPairCodeDisplay(clean)} · 将通过局域网自动发现或已启用中继连接。`,
        input: clean,
        code: clean,
      };
    }
    return {
      kind: 'warn',
      badge: '格式未识别',
      text: '请粘贴完整 avalon-pair:// 钥匙，或输入 6 位数字 / 8 位字母数字短码。',
      input: trimmed,
      code: clean,
    };
  }

  function updatePairInputDetection() {
    const input = byId('pair-join-code');
    const box = byId('pair-input-detect');
    const badge = byId('pair-input-detect-badge');
    const text = byId('pair-input-detect-text');
    if (!box) return detectPairInput(input?.value || '');
    const info = detectPairInput(input?.value || '');
    box.dataset.kind = info.kind;
    if (badge) badge.textContent = info.badge;
    if (text) text.textContent = info.text;
    return info;
  }

  function setPairJoinProgress(message = '', tone = 'info') {
    const box = byId('pair-join-progress');
    const text = byId('pair-join-progress-text');
    if (!box || !text) return;
    if (!message) {
      box.hidden = true;
      text.textContent = '';
      return;
    }
    box.dataset.tone = tone;
    text.textContent = message;
    box.hidden = false;
  }

  function updatePairCountdownTick() {
    const elNode = byId('pair-countdown');
    if (!elNode || !pairExpiresAtMs) return;
    const remSec = Math.max(0, Math.ceil((pairExpiresAtMs - Date.now()) / 1000));
    if (remSec <= 0) {
      elNode.textContent = '已过期';
      elNode.dataset.urgent = 'expired';
      stopPairCountdown();
      stopPairPolling();
      const waitEl = byId('pair-wait-status');
      if (waitEl && !pairConfirmed) waitEl.textContent = '配对钥匙已过期，请点击重新生成。';
      return;
    }
    const mm = String(Math.floor(remSec / 60)).padStart(2, '0');
    const ss = String(remSec % 60).padStart(2, '0');
    elNode.textContent = `剩余 ${mm}:${ss}`;
    elNode.dataset.urgent = remSec <= 60 ? 'true' : 'false';
  }

  function startPairCountdown(expiresAt, ttlSeconds = 300) {
    stopPairCountdown();
    const parsedMs = parseTimestampMs(expiresAt);
    const ttlMs = Math.max(10, Number(ttlSeconds) || 300) * 1000;
    pairExpiresAtMs = parsedMs > Date.now() ? parsedMs : Date.now() + ttlMs;
    updatePairCountdownTick();
    pairCountdownTimer = setInterval(updatePairCountdownTick, 1000);
  }

  function setNetBadge(idPrefix, tone, title, sub, tooltip = '') {
    const card = byId(idPrefix);
    const titleEl = byId(`${idPrefix}-title`);
    const subEl = byId(`${idPrefix}-sub`);
    if (card) {
      card.dataset.tone = tone;
      card.title = tooltip || `${title} · ${sub}`;
    }
    if (titleEl) titleEl.textContent = title;
    if (subEl) subEl.textContent = sub;
  }

  function renderPairNetworkBar(net) {
    const data = net && typeof net === 'object' ? net : {};
    const lanIps = Array.isArray(data.lan_ips) ? data.lan_ips.filter(Boolean) : [];
    const peerPort = Number(data.peer_port || 0);
    const lanReady = Boolean(data.lan_ready && lanIps.length);
    const peerRunning = data.peer_server_running !== false;

    if (lanReady && peerRunning) {
      const primaryIp = peerPort ? `${lanIps[0]}:${peerPort}` : lanIps[0];
      const extra = lanIps.length > 1 ? ` (+${lanIps.length - 1})` : '';
      const udpTip = data.udp_discovery_running ? 'UDP 局域网发现已启用' : 'UDP 局域网发现未启用';
      setNetBadge('pair-net-lan', 'ok', '局域网直连', `${primaryIp}${extra}`, `局域网地址：${lanIps.join(', ')}${peerPort ? ` (端口 ${peerPort})` : ''} · ${udpTip}`);
    } else if (lanReady && !peerRunning) {
      setNetBadge('pair-net-lan', 'warn', '局域网待启动', lanIps[0], '已检测到局域网 IP，但本机对等直连监听未启动');
    } else {
      setNetBadge('pair-net-lan', 'muted', '局域网未就绪', '未检测到内网 IP', '未发现可用的私有局域网 IPv4 地址');
    }

    const ts = data.tailscale && typeof data.tailscale === 'object' ? data.tailscale : {};
    if (ts.online && ts.ip) {
      setNetBadge('pair-net-ts', 'info', 'Tailscale 已就绪', ts.ip, ts.dns_name ? `Tailscale: ${ts.dns_name} (${ts.ip})` : `Tailscale IP: ${ts.ip}`);
    } else if (ts.installed) {
      setNetBadge('pair-net-ts', 'warn', 'Tailscale 未在线', '登录即可跨网直连', '已检测到 Tailscale 客户端，登录后可直接跨网 P2P 配对');
    } else {
      setNetBadge('pair-net-ts', 'muted', 'Tailscale 未安装', '可选 · 跨网直连', '未安装 Tailscale；同局域网不受影响，跨公网可安装 Tailscale 或启用下方盲中继');
    }

    const profile = String(data.relay_profile || pairRelayProfile || 'direct_only');
    const officialAvail = Boolean(data.official_rendezvous_available ?? pairOfficialAvailable);
    const rvUrl = String(data.rendezvous_url ?? pairActiveUrl ?? '').trim();
    const rvConnected = Boolean(data.rendezvous_connected);

    if (profile === 'direct_only') {
      setNetBadge('pair-net-relay', 'ok', '盲中继：仅直连', 'LAN / Tailscale', '当前仅使用局域网与 Tailscale 直连，不依赖外部中继');
    } else if (profile === 'official_public') {
      if (officialAvail) {
        setNetBadge(
          'pair-net-relay',
          rvConnected ? 'ok' : 'gold',
          '官方 E2EE 盲中继',
          rvConnected ? '已连通' : '已就绪 · 待握手',
          `官方公共 E2EE 盲中继 (${shortRelayHost(data.official_rendezvous_url || pairOfficialUrl) || '已配置'})`,
        );
      } else {
        setNetBadge(
          'pair-net-relay',
          'warn',
          '官方中继待部署',
          '直连可用 · 可切自托管',
          '官方公共盲中继尚未部署，局域网/Tailscale 直连仍可直接使用，或展开下方切换自定义自托管中继',
        );
      }
    } else if (rvUrl) {
      setNetBadge(
        'pair-net-relay',
        rvConnected ? 'ok' : 'gold',
        '自托管盲中继',
        rvConnected ? '已连通' : shortRelayHost(rvUrl),
        `自定义自托管 E2EE 盲中继：${rvUrl}`,
      );
    } else {
      setNetBadge('pair-net-relay', 'warn', '自托管未填地址', '请展开下方配置', '已选自定义自托管档位，请展开下方「跨外网盲中继设置」填写中继 URL');
    }
  }

  function renderRelayProfileUi() {
    const profilesWrap = byId('pair-relay-profiles');
    if (profilesWrap) {
      for (const card of profilesWrap.querySelectorAll('button[data-relay-profile]')) {
        const active = card.dataset.relayProfile === pairRelayProfile;
        card.setAttribute('aria-checked', String(active));
        card.classList.toggle('is-selected', active);
      }
    }

    const officialBadge = byId('pair-official-badge');
    const officialDesc = byId('pair-official-desc');
    const officialNotice = byId('pair-official-notice');
    if (officialBadge) {
      officialBadge.textContent = pairOfficialAvailable ? '已就绪' : '待部署';
      officialBadge.dataset.tone = pairOfficialAvailable ? 'ok' : 'warn';
    }
    if (officialDesc) {
      officialDesc.textContent = pairOfficialAvailable
        ? `官方 E2EE 盲中继已可用（${shortRelayHost(pairOfficialUrl) || '默认节点'}），跨外网自动切换。`
        : '官方公共 E2EE 盲中继待部署；当前局域网与 Tailscale 直连仍正常可用，也可切换自托管中继。';
    }
    if (officialNotice) {
      const showNotice = pairRelayProfile === 'official_public' && !pairOfficialAvailable;
      officialNotice.hidden = !showNotice;
      if (showNotice) {
        officialNotice.textContent = '提示：当前环境尚未配置官方公共中继地址（待部署）。局域网与 Tailscale 直连仍可免配置直接配对；如需跨公网穿透，请切换为「自定义自托管中继」并填写你的中继地址。';
      }
    }

    const customForm = byId('pair-config-form');
    if (customForm) {
      customForm.hidden = pairRelayProfile !== 'custom';
    }

    const summaryPill = byId('pair-relay-summary-pill');
    if (summaryPill) {
      if (pairRelayProfile === 'official_public' && !pairOfficialAvailable) {
        summaryPill.textContent = '官方待部署';
      } else if (pairRelayProfile === 'custom' && pairActiveUrl) {
        summaryPill.textContent = `自托管 · ${shortRelayHost(pairActiveUrl)}`;
      } else {
        summaryPill.textContent = RELAY_PROFILE_LABELS[pairRelayProfile] || '仅直连';
      }
    }
  }

  async function refreshPairNetwork() {
    try {
      const net = await requestApi('/nodes/network', undefined, 8000);
      pairNetworkState = net;
      if (net?.relay_profile) pairRelayProfile = String(net.relay_profile);
      if (typeof net?.official_rendezvous_available === 'boolean') {
        pairOfficialAvailable = net.official_rendezvous_available;
      }
      if (typeof net?.official_rendezvous_url === 'string') {
        pairOfficialUrl = net.official_rendezvous_url.trim();
      }
      if (typeof net?.rendezvous_url === 'string' && pairRelayProfile === 'custom') {
        pairActiveUrl = net.rendezvous_url.trim();
      }
      renderPairNetworkBar(net);
      renderRelayProfileUi();
      return net;
    } catch {
      renderPairNetworkBar(pairNetworkState || {
        lan_ready: false,
        lan_ips: [],
        tailscale: {installed: false, online: false},
        relay_profile: pairRelayProfile,
        official_rendezvous_available: pairOfficialAvailable,
        rendezvous_url: pairActiveUrl,
      });
      renderRelayProfileUi();
      return null;
    }
  }

  async function renderPairQrCode(pairKey) {
    const stage = byId('pair-qr-stage');
    const wrap = byId('pair-qr-wrap');
    const meta = byId('pair-qr-meta');
    if (!stage || !wrap) return;
    const text = String(pairKey || '').trim();
    if (!text) {
      stage.hidden = true;
      wrap.replaceChildren();
      return;
    }
    const qrMod = await ensureQrModuleLoaded();
    if (!qrMod?.renderSvg || text !== pairActiveKey) {
      if (!qrMod?.renderSvg) {
        stage.hidden = true;
        wrap.replaceChildren();
      }
      return;
    }
    try {
      const svg = qrMod.renderSvg(text, {ecc: 'M', size: 152, label: 'Avalon 配对二维码'});
      wrap.replaceChildren(svg);
      if (meta) {
        const ver = svg.getAttribute('data-qr-version') || '';
        const ecc = svg.getAttribute('data-qr-ecc') || 'M';
        meta.textContent = `本地离线纯矢量 QR（V${ver}-${ecc}，${text.length} 字符），内含 Ed25519 公钥承诺与候选地址。`;
      }
      stage.hidden = false;
    } catch {
      stage.hidden = true;
      wrap.replaceChildren();
    }
  }

  function resetSasVerificationInputs() {
    pairSasVerifiedChecked = false;
    pairSasInputDigits = '';
    const chk = byId('pair-sas-verified-check');
    if (chk) chk.checked = false;
    const inp = byId('pair-sas-confirm-input');
    if (inp) inp.value = '';
  }

  function renderPairSasBox(data) {
    const box = byId('pair-sas-box');
    if (!box) return;
    const sas = String(data?.sas_fingerprint || '').trim();
    const status = String(data?.status || '').trim();
    const peer = data?.peer && typeof data.peer === 'object' ? data.peer : null;

    if (!sas && status !== 'peer_joined' && status !== 'confirmed' && status !== 'completed') {
      pairCurrentSasCode = '';
      pairExpectedSasDigits = '';
      pairDone = false;
      resetSasVerificationInputs();
      box.hidden = true;
      return;
    }

    const sasChanged = Boolean(sas && sas !== pairCurrentSasCode);
    box.hidden = false;
    pairCurrentSasCode = sas;
    if (sasChanged) {
      resetSasVerificationInputs();
    }

    const sasVal = byId('pair-sas-value');
    const sasDigits = byId('pair-sas-digits');
    const visualGrid = byId('pair-sas-visual-grid');
    const visual = window.avalonV35Ui?.deriveSasVisualTokens
      ? window.avalonV35Ui.deriveSasVisualTokens(sas, data?.sas_visual || null)
      : {tokens: [], digits: '', digitsRaw: '', hex: sas};

    pairExpectedSasDigits = normalizeSasDigits(visual.digitsRaw || visual.digits || sas);
    if (sasDigits) sasDigits.textContent = visual.digits || (sas ? sas.split('·')[0].trim() : '等待交换…');
    if (sasVal) sasVal.textContent = visual.hex || sas || '等待交换密钥…';
    if (visualGrid) {
      if (Array.isArray(visual.tokens) && visual.tokens.length) {
        visualGrid.hidden = false;
        visualGrid.replaceChildren(...visual.tokens.map(tok => {
          const tile = makeEl('div', null, 'v35-sas-tile');
          tile.dataset.swatch = tok.swatch || 'a';
          if (tok.tone) tile.dataset.tone = tok.tone;
          tile.dataset.sasToken = tok.id || '';
          tile.append(
            makeGlyph(tok.icon || 'icon-shield', 'glyph v35-sas-glyph'),
            makeEl('span', tok.word || tok.label || tok.id, 'v35-sas-word'),
          );
          return tile;
        }));
      } else {
        visualGrid.hidden = true;
        visualGrid.replaceChildren();
      }
    }

    const transportKey = String(data?.active_transport || data?.transport_used || '').trim();
    const sasTransport = byId('pair-sas-transport');
    if (sasTransport) {
      const tInfo = NODE_TRANSPORT_META[transportKey];
      if (tInfo) {
        sasTransport.textContent = tInfo.label;
        sasTransport.className = 'pair-transport-pill tone-' + tInfo.tone;
        sasTransport.hidden = false;
      } else {
        sasTransport.hidden = true;
      }
    }

    const peerEl = byId('pair-peer-summary');
    if (peerEl) {
      if (peer) {
        const pName = peer.display_name || peer.node_id || '远端节点';
        const pForm = peer.form || peer.form_name || '';
        peerEl.textContent = pForm ? `对端设备：${pName}（${pForm}）` : `对端设备：${pName}`;
      } else {
        peerEl.textContent = '已发现对端设备，请核对以下安全指纹：';
      }
    }

    const statusPill = byId('pair-sas-status');
    pairDone = status === 'confirmed' || status === 'completed'
      || (Boolean(data?.creator_confirmed) && Boolean(data?.joiner_confirmed));
    if (statusPill) {
      if (pairDone) {
        const tInfo = NODE_TRANSPORT_META[transportKey];
        statusPill.textContent = tInfo ? `已配对 · ${tInfo.label}` : '配对已完成';
        statusPill.className = 'pill status-succeeded';
      } else if (pairConfirmed) {
        statusPill.textContent = '本机已确认，等待对端';
        statusPill.className = 'pill status-decision';
      } else {
        statusPill.textContent = '待核对指纹';
        statusPill.className = 'pill status-dispatch';
      }
    }
    updatePairConfirmGate();
    renderPairTrustSelectionUi();
  }

  async function updateNodeTrustTier(nodeId, nextTier) {
    const cleanId = String(nodeId || '').trim();
    const tier = normalizeTrustTier(nextTier, 'external_peer');
    if (!cleanId || pairTrustUpdating.has(cleanId) || pairUnbindBusy.has(cleanId)) return null;
    pairTrustUpdating.add(cleanId);
    pairUnbindConfirming.delete(cleanId);
    renderPairNodesList(getNodes(), getLocalNodeId());
    const meta = NODE_TRUST_META[tier];
    setStatus('pair-feedback', `正在将节点「${cleanId}」切换为「${meta.label}」…`);
    try {
      const res = await requestApi(`/nodes/${encodeURIComponent(cleanId)}/trust`, {trust_tier: tier}, 10000, 'PATCH');
      const curNodes = getNodes();
      if (res?.node && typeof res.node === 'object') {
        setNodes(curNodes.map(n => (n && n.node_id === cleanId ? {...n, ...res.node} : n)));
      } else {
        setNodes(curNodes.map(n => (n && n.node_id === cleanId ? {...n, trust_tier: tier} : n)));
      }
      setStatus('pair-feedback', `节点「${cleanId}」已更新为「${meta.label}」。`);
      notify(`节点 ${cleanId} 已切换为「${meta.label}」`);
      await refreshPairingNodes();
      bridge().probeSaberCommander?.(true, bridge().getGeneration?.());
      return res;
    } catch (err) {
      setStatus('pair-feedback', err?.message || `更新节点「${cleanId}」信任级别失败`, true);
      return null;
    } finally {
      pairTrustUpdating.delete(cleanId);
      renderPairNodesList(getNodes(), getLocalNodeId());
    }
  }

  async function unbindFederatedNode(nodeId) {
    const cleanId = String(nodeId || '').trim();
    if (!cleanId || pairUnbindBusy.has(cleanId)) return null;
    pairUnbindBusy.add(cleanId);
    renderPairNodesList(getNodes(), getLocalNodeId());
    setStatus('pair-feedback', `正在解绑节点「${cleanId}」并销毁 E2EE 会话密钥…`);
    try {
      const res = await requestApi(`/nodes/${encodeURIComponent(cleanId)}`, undefined, 10000, 'DELETE');
      pairPingResults.delete(cleanId);
      pairUnbindConfirming.delete(cleanId);
      setNodes(getNodes().filter(n => n && n.node_id !== cleanId));
      setStatus('pair-feedback', `已解绑节点「${cleanId}」并销毁对应 E2EE 会话。`);
      notify(`已解绑节点 ${cleanId}`);
      await refreshPairingNodes();
      bridge().probeSaberCommander?.(true, bridge().getGeneration?.());
      return res;
    } catch (err) {
      setStatus('pair-feedback', err?.message || `解绑节点「${cleanId}」失败`, true);
      return null;
    } finally {
      pairUnbindBusy.delete(cleanId);
      renderPairNodesList(getNodes(), getLocalNodeId());
    }
  }

  const inflight = new Set();
  const validPeer = id => typeof id === 'string' && id !== 'auto' && /^[a-z0-9][a-z0-9._-]{1,47}$/.test(id);

  // A queued, locally routed or unsigned response must not register a successful
  // remote measurement. Signature verification belongs to the trusted relay.
  async function probeNode(cleanId) {
    if (!validPeer(cleanId) || cleanId === getLocalNodeId()) return {ok:false, error:'请选择已配对的远端设备'};
    if (inflight.has(cleanId)) return {ok:false, pending:true, error:'该设备正在自检'};
    inflight.add(cleanId);
    const startedAt = Date.now();
    try {
      const res = await requestApi('/nodes/' + encodeURIComponent(cleanId) + '/command',
        {kind:'ping', wait_seconds:8}, 12000);
      if (['pending', 'dispatched', 'timeout'].includes(res?.status))
        return {ok:false, pending:true, error:'尚未收到本次回执'};
      if (res?.status === 'rejected') return {ok:false, error:'对端拒绝了本次自检'};
      if (res?.status === 'failed') return {ok:false, error:'本次连通自检失败'};
      const receipt = res?.receipt;
      if (res?.ok !== true || res.status !== 'replied' || res.node_id !== cleanId ||
          res.routed === 'local' || res.active_transport === 'local' ||
          res.reply?.pong !== true || res.reply.node_id !== cleanId ||
          !res.envelope_id || typeof res.envelope_id !== 'string' ||
          receipt?.protocol !== 'avalon.federation.reply.v1' ||
          receipt.envelope_id !== res.envelope_id || receipt.node_id !== cleanId) {
        return {ok:false, error:'回执不完整或设备不匹配'};
      }
      if (res.verified_signature !== true) {
        return {ok:false, received:true, error:'已收到回复，未通过签名核验'};
      }
      const latency = Number.isFinite(res.latency_ms) && res.latency_ms >= 0
        ? Math.round(res.latency_ms) : Math.max(1, Date.now() - startedAt);
      const transport = res.routed === 'hub-proxy' ? 'hub-proxy' :
        (Object.hasOwn(NODE_TRANSPORT_META, res.active_transport) ? res.active_transport : '');
      return {ok:true, node_id:cleanId, latency_ms:latency, rtt_ms:latency, active_transport:transport,
        verified_signature:true, received_at:Number.isFinite(Date.parse(receipt.at)) ? receipt.at : null, reply:'pong'};
    } catch (error) {
      const timeout = error?.name === 'TimeoutError' || error?.name === 'AbortError';
      return {ok:false, pending:timeout, error:timeout ? '等待回执超时' : '自检未成功，请核对设备与授权'};
    } finally {
      inflight.delete(cleanId);
    }
  }

  async function pingFederatedNode(nodeId, opts = {}) {
    const cleanId = String(nodeId || '').trim();
    if (!validPeer(cleanId)) return {ok:false, error:'无效节点标识'};
    if (pairPingResults.get(cleanId)?.state === 'pending' || inflight.has(cleanId)) return {ok:false, pending:true};
    const start = bridge().getGeneration?.();
    const marker = {state:'pending', message:'正在核验设备回执…', at:Date.now()};
    pairPingResults.set(cleanId, marker);
    renderPairNodesList(getNodes(), getLocalNodeId());
    const result = await probeNode(cleanId);
    if (pairPingResults.get(cleanId) !== marker) return {ok:false};
    if (start !== bridge().getGeneration?.()) {
      pairPingResults.delete(cleanId);
      return {ok:false};
    }
    if (!result.ok) {
      pairPingResults.set(cleanId, {state:'error', message:result.error, at:Date.now()});
      renderPairNodesList(getNodes(), getLocalNodeId());
      return result;
    }
    const {latency_ms:latencyMs, active_transport:tKey} = result;
    pairPingResults.set(cleanId, {state:'ok', latencyMs, transport:tKey, verified:true, at:Date.now()});
    renderPairNodesList(getNodes(), getLocalNodeId());
    if (opts?.emitEvent !== false) {
      window.dispatchEvent(new CustomEvent('avalon:diagnostics-result', {
        detail:{peers:[{node_id:cleanId, ewma_rtt_ms:latencyMs, route_kind:tKey || undefined}]},
      }));
    }
    return result;
  }

  function renderPairNodesList(nodes, localNodeId = '') {
    const host = byId('pair-nodes-list');
    if (!host) return;
    const list = Array.isArray(nodes) ? nodes : [];
    const countPill = byId('pair-nodes-count');
    if (countPill) {
      if (list.length) {
        const onlineCount = list.filter(n => n.status === 'online' || n.node_id === localNodeId || n.role === 'hub').length;
        countPill.textContent = `${onlineCount}/${list.length} 在线`;
        countPill.hidden = false;
      } else {
        countPill.hidden = true;
      }
    }
    if (!list.length) {
      host.replaceChildren(makeEl('p', '暂无已配对的远端设备。点击上方「生成配对钥匙」即可接入另一台电脑。', 'muted'));
      return;
    }
    const rows = list.map(node => {
      const isLocal = !node.node_id || node.node_id === localNodeId || node.role === 'hub';
      const stateKey = isLocal ? 'online' : (node.status === 'online' ? 'online' : node.status === 'idle' ? 'idle' : 'offline');
      const stateLabel = stateKey === 'online' ? '在线' : stateKey === 'idle' ? '空闲' : '离线';
      const isFocused = Boolean(pairFocusedNodeId && node.node_id === pairFocusedNodeId);
      const row = makeEl('div', null, 'pair-node-row' + (isLocal ? ' is-local' : '') + (isFocused ? ' is-focused-target' : ''));
      if (node.node_id) row.dataset.nodeId = node.node_id;
      row.tabIndex = -1;
      const topLine = makeEl('div', null, 'pair-node-main');

      const dot = makeEl('span', '', 'pair-node-dot is-' + stateKey);
      dot.setAttribute('aria-hidden', 'true');

      const info = makeEl('div', null, 'pair-node-info');
      const titleLine = makeEl('div', null, 'pair-node-title-line');
      titleLine.append(makeEl('strong', node.display_name || node.node_id || '节点'));
      titleLine.append(makeEl('span', stateLabel, 'pair-node-state-tag is-' + stateKey));
      const trustTier = isLocal ? 'owner_self' : normalizeTrustTier(node.trust_tier, 'external_peer');
      const trustMeta = NODE_TRUST_META[trustTier];
      if (isLocal) {
        titleLine.append(makeEl('span', '本机中枢', 'pill rt-meta-pill'));
      } else {
        const trustPill = makeEl('span', trustMeta.label, `pair-trust-pill ${trustMeta.badgeClass}`);
        trustPill.dataset.trustTier = trustTier;
        const allowedList = Array.isArray(node.allowed_kinds) && node.allowed_kinds.length
          ? ` · 允许动作：${node.allowed_kinds.join(', ')}`
          : '';
        trustPill.title = `${trustMeta.desc}${allowedList}`;
        titleLine.append(trustPill);
        if (node.revoked) {
          titleLine.append(makeEl('span', '已吊销', 'pair-trust-pill is-revoked'));
        }
        const displayLabel = String(node.display_name || node.node_id || '').trim();
        const formLabel = String(node.form_name || node.form_id || '').trim();
        if (formLabel && formLabel !== displayLabel) {
          titleLine.append(makeEl('span', formLabel, 'pill rt-meta-pill'));
        }
      }

      const metaParts = [node.node_id];
      if (node.sas_fingerprint) metaParts.push('SAS ' + node.sas_fingerprint);
      if (node.os_family) metaParts.push(node.os_family);
      const hbText = isLocal ? '本机活跃' : `心跳 ${formatRelativeHeartbeat(node.last_seen)}`;
      metaParts.push(hbText);
      const metaEl = makeEl('small', metaParts.filter(Boolean).join(' · '), 'pair-node-meta');
      if (node.last_seen) metaEl.title = `最近心跳：${fmtTime(node.last_seen, true)}`;
      info.append(titleLine, metaEl);

      const badges = makeEl('div', null, 'pair-node-badges');
      const tKey = String(node.active_transport || '').trim();
      const tMeta = NODE_TRANSPORT_META[tKey];
      if (tMeta) {
        badges.append(makeEl('span', tMeta.label, 'pair-transport-pill tone-' + tMeta.tone));
      } else if (isLocal) {
        badges.append(makeEl('span', '本机直连', 'pair-transport-pill tone-ok'));
      } else if (node.has_e2ee) {
        badges.append(makeEl('span', 'E2EE 就绪', 'pair-transport-pill tone-gold'));
      }

      topLine.append(dot, info, badges);
      row.append(topLine);

      if (!isLocal && node.node_id) {
        const pingInfo = pairPingResults.get(node.node_id);
        const trustBusy = pairTrustUpdating.has(node.node_id);
        const unbindBusy = pairUnbindBusy.has(node.node_id);
        const confirmingUnbind = pairUnbindConfirming.has(node.node_id);

        const actionBar = makeEl('div', null, 'pair-node-actions');

        const trustBtn = makeEl('button', trustBusy ? '切换中…' : trustMeta.toggleLabel, 'quiet pair-node-action-btn pair-trust-toggle-btn');
        trustBtn.type = 'button';
        trustBtn.dataset.nodeId = node.node_id;
        trustBtn.dataset.nextTier = trustMeta.nextTier;
        trustBtn.disabled = trustBusy || unbindBusy;
        trustBtn.title = trustTier === 'owner_self'
          ? '降级为外部协作节点（禁止直接操控本机 Saber）'
          : '升级为我的自有设备（允许全权跨机 Saber 统筹与协作）';
        trustBtn.addEventListener('click', () => updateNodeTrustTier(node.node_id, trustMeta.nextTier));

        const pingBtn = makeEl('button', pingInfo?.state === 'pending' ? '测试中…' : '测试联通', 'quiet pair-node-action-btn pair-ping-btn');
        pingBtn.type = 'button';
        pingBtn.disabled = !validPeer(node.node_id) || node.revoked || pingInfo?.state === 'pending' || unbindBusy;
        pingBtn.addEventListener('click', () => pingFederatedNode(node.node_id));

        const unbindBtn = makeEl('button', unbindBusy ? '解绑中…' : '解绑断开', 'danger-outline pair-node-action-btn pair-unbind-btn');
        unbindBtn.type = 'button';
        unbindBtn.dataset.nodeId = node.node_id;
        unbindBtn.disabled = unbindBusy || trustBusy;
        unbindBtn.setAttribute('aria-expanded', String(confirmingUnbind));
        unbindBtn.addEventListener('click', () => {
          if (pairUnbindConfirming.has(node.node_id)) pairUnbindConfirming.delete(node.node_id);
          else pairUnbindConfirming.add(node.node_id);
          renderPairNodesList(getNodes(), getLocalNodeId());
        });

        actionBar.append(trustBtn, pingBtn, unbindBtn);
        row.append(actionBar);

        if (confirmingUnbind) {
          const confirmBar = makeEl('div', null, 'pair-node-confirm-bar');
          confirmBar.setAttribute('role', 'alert');
          const label = node.display_name || node.node_id;
          confirmBar.append(makeEl('span', `确认解绑「${label}」？将立即销毁 E2EE 会话密钥并断开联邦通信。`, 'pair-node-confirm-text'));
          const confirmActions = makeEl('div', null, 'pair-node-confirm-actions');
          const cancelBtn = makeEl('button', '取消', 'quiet pair-mini-btn');
          cancelBtn.type = 'button';
          cancelBtn.disabled = unbindBusy;
          cancelBtn.addEventListener('click', () => {
            pairUnbindConfirming.delete(node.node_id);
            renderPairNodesList(getNodes(), getLocalNodeId());
          });
          const okBtn = makeEl('button', unbindBusy ? '解绑中…' : '确认解绑', 'danger pair-mini-btn pair-unbind-confirm-btn');
          okBtn.type = 'button';
          okBtn.dataset.nodeId = node.node_id;
          okBtn.disabled = unbindBusy;
          okBtn.addEventListener('click', () => unbindFederatedNode(node.node_id));
          confirmActions.append(cancelBtn, okBtn);
          confirmBar.append(confirmActions);
          row.append(confirmBar);
        }
      }

      if (!isLocal && node.node_id && pairPingResults.has(node.node_id)) {
        const pingInfo = pairPingResults.get(node.node_id);
        const pingRow = makeEl('div', null, 'pair-node-ping-result');
        pingRow.dataset.tone = pingInfo.state === 'ok' ? 'ok' : pingInfo.state === 'error' ? 'error' : 'info';
        if (pingInfo.state === 'pending') {
          pingRow.textContent = pingInfo.message;
        } else if (pingInfo.state === 'ok') {
          const ptMeta = NODE_TRANSPORT_META[pingInfo.transport];
          const parts = ['联通正常', `${pingInfo.latencyMs} ms`];
          if (ptMeta) parts.push(ptMeta.label);
          if (pingInfo.verified) parts.push('Ed25519 签名已验');
          pingRow.textContent = parts.join(' · ');
        } else {
          pingRow.textContent = pingInfo.message;
        }
        row.append(pingRow);
      }

      return row;
    });
    host.replaceChildren(...rows);
  }

  function focusNodeCard(nodeId) {
    const cleanId = String(nodeId || '').trim();
    if (!cleanId) return false;
    pairFocusedNodeId = cleanId;
    const host = byId('pair-nodes-list');
    if (!host) return false;
    let targetRow = null;
    for (const row of host.querySelectorAll('.pair-node-row')) {
      const match = row.dataset.nodeId === cleanId;
      row.classList.toggle('is-focused-target', match);
      if (match) targetRow = row;
    }
    if (!targetRow) return false;
    targetRow.scrollIntoView?.({behavior: 'smooth', block: 'center'});
    const focusEl = targetRow.querySelector('.pair-trust-toggle-btn') || targetRow;
    focusEl?.focus?.();
    if (pairHighlightTimer) clearTimeout(pairHighlightTimer);
    pairHighlightTimer = setTimeout(() => {
      pairFocusedNodeId = '';
      targetRow.classList.remove('is-focused-target');
    }, 6000);
    return true;
  }

  async function refreshPairingNodes() {
    try {
      const res = await requestApi('/nodes', undefined, 8000);
      const list = Array.isArray(res?.nodes) ? res.nodes : [];
      const localId = String(res?.local_node?.node_id || getLocalNodeId() || '');
      setNodes(list);
      setLocalNodeId(localId);
      renderPairNodesList(list, localId);
      const b = bridge();
      window.avalonSanctuary?.updateCommanderState?.(
        b.getCommanderStatus?.(),
        b.getCommanderRuns?.(),
        {
          enabled: Boolean(b.isSaberCommanderEnabled?.()),
          nodes: list,
          localNodeId: localId,
        },
      );
      if (pairFocusedNodeId) focusNodeCard(pairFocusedNodeId);
    } catch {
      renderPairNodesList(getNodes(), getLocalNodeId());
    }
  }

  async function pollPairStatusOnce() {
    const dlg = byId('rendezvous-pair-dialog');
    if (!dlg?.open || !pairActiveCode) {
      stopPairPolling();
      return;
    }
    if (pairPollBusy) return;
    pairPollBusy = true;
    const params = new URLSearchParams({code: pairActiveCode});
    if (pairActiveUrl) params.set('rendezvous_url', pairActiveUrl);
    try {
      const res = await requestApi('/nodes/pair/status?' + params.toString(), undefined, 8000);
      if (!dlg.open) return;
      const waitEl = byId('pair-wait-status');
      const st = String(res?.status || '');
      if (st === 'expired') {
        stopPairPolling();
        stopPairCountdown();
        const cd = byId('pair-countdown');
        if (cd) {
          cd.textContent = '已过期';
          cd.dataset.urgent = 'expired';
        }
        if (waitEl) waitEl.textContent = '配对钥匙已过期，请重新生成。';
        setStatus('pair-feedback', '配对钥匙已过期，请重新生成。', true);
        return;
      }
      if (st === 'peer_joined' || res?.sas_fingerprint) {
        if (waitEl) waitEl.textContent = '对端已接入，请在下方核对 4 枚视觉徽章与 6 位数字后确认。';
        renderPairSasBox(res);
      }
      if (st === 'confirmed' || st === 'completed' || (res?.creator_confirmed && res?.joiner_confirmed)) {
        stopPairPolling();
        stopPairCountdown();
        pairConfirmed = true;
        pairDone = true;
        renderPairSasBox(res);
        const tMeta = NODE_TRANSPORT_META[String(res?.active_transport || res?.transport_used || '').trim()];
        if (waitEl) waitEl.textContent = tMeta ? `双向确认完成，已通过 ${tMeta.label} 接入星环。` : '双向确认完成，设备已安全接入星环。';
        setStatus('pair-feedback', '多端配对已完成，正在同步设备通道状态…');
        await refreshPairingNodes();
        bridge().probeSaberCommander?.(true, bridge().getGeneration?.());
      }
    } catch (err) {
      if (err?.status === 404 || err?.status === 410) {
        stopPairPolling();
        stopPairCountdown();
        setStatus('pair-feedback', err.message || '配对房间已失效，请重新生成。', true);
      }
    } finally {
      pairPollBusy = false;
    }
  }

  function startPairPolling() {
    stopPairPolling();
    pairPollTimer = setInterval(pollPairStatusOnce, 2000);
  }

  function resetPairingSession() {
    stopPairPolling();
    stopPairCountdown();
    pairActiveCode = '';
    pairActiveKey = '';
    pairCurrentSasCode = '';
    pairExpectedSasDigits = '';
    pairExpiresAtMs = 0;
    pairConfirmed = false;
    pairDone = false;
    pairSelectedTrustTier = 'external_peer';
    pairUnbindConfirming.clear();
    resetSasVerificationInputs();
    renderPairTrustSelectionUi();
    renderPairQrCode('');
    const codeBox = byId('pair-code-box');
    if (codeBox) codeBox.hidden = true;
    const relayWarnEl = byId('pair-relay-warning');
    if (relayWarnEl) {
      relayWarnEl.textContent = '';
      relayWarnEl.hidden = true;
    }
    const sasBox = byId('pair-sas-box');
    if (sasBox) sasBox.hidden = true;
    const joinInput = byId('pair-join-code');
    if (joinInput) joinInput.value = '';
    setPairJoinProgress('');
    updatePairInputDetection();
    setStatus('pair-feedback');
  }

  async function saveEdgeRelayProfile(nextProfile, customUrl = '') {
    const profile = ['direct_only', 'official_public', 'custom'].includes(nextProfile) ? nextProfile : 'direct_only';
    pairRelayProfile = profile;
    renderRelayProfileUi();

    if (profile === 'official_public' && !pairOfficialAvailable) {
      setStatus('pair-feedback', '官方公共 E2EE 盲中继当前待部署；局域网/Tailscale 直连已就绪，或可切至自定义自托管中继。');
      renderPairNetworkBar(pairNetworkState);
      return;
    }
    if (profile === 'custom' && !customUrl) {
      renderPairNetworkBar(pairNetworkState);
      byId('pair-rendezvous-url')?.focus();
      return;
    }

    pairBusy = true;
    const saveBtn = byId('pair-config-save');
    if (saveBtn) saveBtn.disabled = true;
    setStatus('pair-feedback', '正在保存跨网盲中继档位…');
    try {
      const payload = {
        relay_profile: profile,
        rendezvous_url: profile === 'custom' ? customUrl : (profile === 'official_public' ? pairOfficialUrl : ''),
        enabled: profile !== 'direct_only',
      };
      const res = await requestApi('/edge/config', payload, 10000);
      if (res?.relay_profile) pairRelayProfile = String(res.relay_profile);
      if (typeof res?.official_rendezvous_available === 'boolean') {
        pairOfficialAvailable = res.official_rendezvous_available;
      }
      if (typeof res?.official_rendezvous_url === 'string') {
        pairOfficialUrl = res.official_rendezvous_url.trim();
      }
      pairActiveUrl = pairRelayProfile === 'direct_only'
        ? ''
        : String(res?.rendezvous_url ?? payload.rendezvous_url ?? '').trim();
      const urlField = byId('pair-rendezvous-url');
      if (urlField && pairRelayProfile === 'custom') urlField.value = pairActiveUrl;
      renderRelayProfileUi();
      await refreshPairNetwork();
      const msg = pairRelayProfile === 'direct_only'
        ? '已切换为「仅局域网与 Tailscale 直连」模式。'
        : pairRelayProfile === 'official_public'
          ? '已切换为「官方公共 E2EE 盲中继」模式。'
          : (pairActiveUrl ? '自托管盲中继地址已保存并生效。' : '已清除自托管地址。');
      setStatus('pair-feedback', msg);
    } catch (err) {
      setStatus('pair-feedback', err?.message || '保存中继档位失败', true);
    } finally {
      pairBusy = false;
      if (saveBtn) saveBtn.disabled = false;
    }
  }

  async function openPairingDialog(opts = {}) {
    const curMe = getMe();
    if (!curMe?.is_owner) {
      notify('仅机主可管理多端配对。');
      return;
    }
    const dlg = byId('rendezvous-pair-dialog');
    if (!dlg) return;
    const focusId = opts && typeof opts === 'object' ? String(opts.focusNodeId || opts.nodeId || '').trim() : '';
    pairFocusedNodeId = focusId;
    resetPairingSession();
    setPairModeTab('start');
    const relayFold = byId('pair-relay-fold');
    if (relayFold) relayFold.open = false;
    if (!dlg.open) dlg.showModal();
    setStatus('pair-feedback', focusId ? `正在定位节点「${focusId}」的信任域配置…` : '正在检测本机网络与联邦节点状态…');

    const ensureMesh = bridge().ensureMeshOpsLoaded || (typeof ensureMeshOpsLoaded === 'function' ? ensureMeshOpsLoaded : null);
    const [cfgRes] = await Promise.all([
      requestApi('/edge/config', undefined, 8000).catch(() => null),
      refreshPairNetwork(),
      refreshPairingNodes(),
      ensureMesh
        ? ensureMesh().then(ops => {
          ops?.bindUi?.();
          return ops?.refreshSyncStatus?.();
        }).catch(() => null)
        : Promise.resolve(null),
    ]);

    if (cfgRes) {
      const urlInput = byId('pair-rendezvous-url');
      const resolvedUrl = String(cfgRes.rendezvous_url || cfgRes.relay_url || '').trim();
      if (cfgRes.relay_profile) {
        pairRelayProfile = String(cfgRes.relay_profile);
      } else {
        pairRelayProfile = resolvedUrl ? 'custom' : 'direct_only';
      }
      pairActiveUrl = pairRelayProfile === 'direct_only' ? '' : resolvedUrl;
      if (typeof cfgRes.official_rendezvous_available === 'boolean') {
        pairOfficialAvailable = cfgRes.official_rendezvous_available;
      }
      if (typeof cfgRes.official_rendezvous_url === 'string') {
        pairOfficialUrl = cfgRes.official_rendezvous_url.trim();
      }
      if (urlInput) urlInput.value = pairRelayProfile === 'custom' ? resolvedUrl : '';

      const localPill = byId('pair-local-node');
      if (localPill) {
        const nid = String(cfgRes.node_id || getLocalNodeId() || '').trim();
        const pub = String(cfgRes.ed25519_pub || '').trim();
        if (nid || pub) {
          localPill.textContent = pub ? `${nid || '本机'} · ${pub.slice(0, 8)}` : nid;
          localPill.hidden = false;
        } else {
          localPill.hidden = true;
        }
      }
      renderRelayProfileUi();
      renderPairNetworkBar(pairNetworkState || {
        relay_profile: pairRelayProfile,
        official_rendezvous_available: pairOfficialAvailable,
        official_rendezvous_url: pairOfficialUrl,
        rendezvous_url: pairActiveUrl,
      });
    }
    if (focusId) {
      const found = focusNodeCard(focusId);
      setStatus('pair-feedback', found ? `已定位至节点「${focusId}」，可在此调整信任域或测试联通。` : `未在当前列表找到节点「${focusId}」，请检查配对状态。`);
    } else {
      setStatus('pair-feedback');
    }
  }

  function closePairingDialog() {
    stopPairPolling();
    stopPairCountdown();
    const dlg = byId('rendezvous-pair-dialog');
    if (dlg?.open) dlg.close();
  }

  function initPairingDialog() {
    const dlg = byId('rendezvous-pair-dialog');
    if (!dlg || dlg.dataset.bound) return;
    dlg.dataset.bound = '1';

    byId('pair-dialog-close')?.addEventListener('click', closePairingDialog);
    dlg.addEventListener('close', () => {
      stopPairPolling();
      stopPairCountdown();
    });

    byId('agents-pair-btn')?.addEventListener('click', () => openPairingDialog());
    byId('grants-pair-btn')?.addEventListener('click', () => openPairingDialog());
    byId('top-pair-btn')?.addEventListener('click', () => openPairingDialog());
    byId('side-pair-btn')?.addEventListener('click', () => {
      const layoutEl = document.querySelector('.layout');
      if (layoutEl && layoutEl.dataset.drawer === 'nav') {
        layoutEl.removeAttribute('data-drawer');
        if (byId('nav-scrim')) byId('nav-scrim').hidden = true;
        byId('open-sidebar')?.setAttribute('aria-expanded', 'false');
      }
      openPairingDialog();
    });
    byId('hero-star-ring-pair-btn')?.addEventListener('click', () => openPairingDialog());

    window.addEventListener('avalon:open-trust-config', ev => {
      if (typeof ev?.preventDefault === 'function') ev.preventDefault();
      const detail = ev?.detail || {};
      const focusNodeId = String(detail.focusNodeId || detail.nodeId || '').trim();
      openPairingDialog({focusNodeId});
    });

    byId('pair-network-refresh')?.addEventListener('click', async () => {
      const btn = byId('pair-network-refresh');
      if (btn) btn.disabled = true;
      try {
        await refreshPairNetwork();
      } finally {
        if (btn) btn.disabled = false;
      }
    });

    byId('pair-mode-tabs')?.addEventListener('click', ev => {
      const btn = ev.target.closest('button[data-pair-tab]');
      if (!btn) return;
      setPairModeTab(btn.dataset.pairTab);
    });
    byId('pair-mode-tabs')?.addEventListener('keydown', ev => {
      if (ev.key !== 'ArrowLeft' && ev.key !== 'ArrowRight') return;
      ev.preventDefault();
      const next = pairModeTab === 'start' ? 'join' : 'start';
      setPairModeTab(next);
      byId(next === 'start' ? 'pair-tab-start' : 'pair-tab-join')?.focus();
    });

    byId('pair-trust-picker')?.addEventListener('click', ev => {
      const btn = ev.target.closest('button[data-trust-tier]');
      if (!btn || pairBusy || pairConfirmed) return;
      setPairSelectedTrustTier(btn.dataset.trustTier);
    });

    byId('pair-trust-picker')?.addEventListener('keydown', ev => {
      if (!['ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown'].includes(ev.key) || pairBusy || pairConfirmed) return;
      ev.preventDefault();
      const nextTier = pairSelectedTrustTier === 'owner_self' ? 'external_peer' : 'owner_self';
      setPairSelectedTrustTier(nextTier);
      byId(nextTier === 'owner_self' ? 'pair-trust-owner' : 'pair-trust-external')?.focus();
    });

    byId('pair-sas-trust-toggle')?.addEventListener('click', () => {
      if (pairBusy || pairConfirmed) return;
      const nextTier = pairSelectedTrustTier === 'owner_self' ? 'external_peer' : 'owner_self';
      setPairSelectedTrustTier(nextTier);
      setStatus('pair-feedback', `已将本次配对权限切换为「${NODE_TRUST_META[nextTier].label}」，核对指纹后确认生效。`);
    });

    byId('pair-sas-verified-check')?.addEventListener('change', ev => {
      pairSasVerifiedChecked = Boolean(ev.target.checked);
      updatePairConfirmGate();
    });

    byId('pair-sas-confirm-input')?.addEventListener('input', ev => {
      pairSasInputDigits = normalizeSasDigits(ev.target.value);
      updatePairConfirmGate();
    });

    byId('pair-relay-profiles')?.addEventListener('click', ev => {
      const card = ev.target.closest('button[data-relay-profile]');
      if (!card || pairBusy) return;
      const nextProfile = card.dataset.relayProfile;
      const curCustomUrl = String(byId('pair-rendezvous-url')?.value || '').trim();
      saveEdgeRelayProfile(nextProfile, nextProfile === 'custom' ? curCustomUrl : '');
    });

    byId('pair-config-form')?.addEventListener('submit', async ev => {
      ev.preventDefault();
      if (pairBusy) return;
      const urlVal = String(byId('pair-rendezvous-url')?.value || '').trim();
      await saveEdgeRelayProfile('custom', urlVal);
    });

    byId('pair-start-btn')?.addEventListener('click', async () => {
      if (pairBusy) return;
      const startBtn = byId('pair-start-btn');
      const fmt = byId('pair-code-format')?.value || '6digit';
      const customUrl = pairRelayProfile === 'custom'
        ? String(byId('pair-rendezvous-url')?.value || pairActiveUrl || '').trim()
        : '';
      pairBusy = true;
      if (startBtn) startBtn.disabled = true;
      pairConfirmed = false;
      pairDone = false;
      setStatus('pair-feedback', '正在生成一次性配对钥匙与局域网短码…');
      try {
        const payload = {code_format: fmt, ttl_seconds: 300, trust_tier: pairSelectedTrustTier};
        if (pairRelayProfile === 'custom' && customUrl) payload.rendezvous_url = customUrl;
        const res = await requestApi('/nodes/pair/start', payload, 12000);
        pairActiveCode = String(res?.code || '').trim();
        pairActiveKey = String(res?.pair_key || '').trim();
        pairActiveUrl = typeof res?.rendezvous_url === 'string'
          ? res.rendezvous_url.trim()
          : (pairRelayProfile === 'custom' ? customUrl : '');

        const codeBox = byId('pair-code-box');
        const keyBlock = byId('pair-key-block');
        const keyDisp = byId('pair-key-display');
        const codeDisp = byId('pair-code-display');
        const modeBadge = byId('pair-mode-badge');
        const modeDesc = byId('pair-mode-desc');
        const relayWarnEl = byId('pair-relay-warning');
        const waitEl = byId('pair-wait-status');

        if (keyBlock && keyDisp) {
          keyDisp.textContent = pairActiveKey;
          keyDisp.title = pairActiveKey;
          keyBlock.hidden = !pairActiveKey;
        }
        renderPairQrCode(pairActiveKey);
        if (codeDisp) codeDisp.textContent = formatPairCodeDisplay(pairActiveCode);

        const modeKey = String(res?.mode || (pairActiveUrl ? 'hybrid' : 'direct')).trim();
        const mInfo = PAIR_MODE_META[modeKey] || PAIR_MODE_META.direct;
        if (modeBadge) {
          modeBadge.textContent = mInfo.label;
          modeBadge.className = 'pair-transport-pill tone-' + mInfo.tone;
        }
        const epCount = Array.isArray(res?.candidate_endpoints) ? res.candidate_endpoints.length : 0;
        if (modeDesc) {
          modeDesc.textContent = epCount > 0 ? `${mInfo.desc}（已打包 ${epCount} 个直连候选地址）` : mInfo.desc;
        }
        const relayWarning = String(res?.relay_warning || '').trim();
        if (relayWarnEl) {
          relayWarnEl.textContent = relayWarning;
          relayWarnEl.hidden = !relayWarning;
        }
        if (waitEl) waitEl.textContent = '等待另一台设备输入配对钥匙或短码（每 2 秒自动同步）…';
        if (codeBox) codeBox.hidden = !(pairActiveCode || pairActiveKey);

        startPairCountdown(res?.expires_at, res?.ttl_seconds || 300);
        renderPairSasBox({});
        const readyTip = pairActiveKey
          ? '配对钥匙已就绪，点击「一键复制钥匙」发给另一台电脑即可。'
          : '配对短码已就绪，请在另一台设备输入。';
        setStatus('pair-feedback', relayWarning ? `${relayWarning}；${readyTip}` : readyTip);
        if (pairActiveCode) startPairPolling();
      } catch (err) {
        setStatus('pair-feedback', err?.message || '生成配对钥匙失败，请检查本机网络状态后重试。', true);
      } finally {
        pairBusy = false;
        if (startBtn) startBtn.disabled = false;
      }
    });

    byId('pair-key-copy')?.addEventListener('click', async () => {
      if (!pairActiveKey) return;
      const btn = byId('pair-key-copy');
      const label = btn?.querySelector('span');
      try {
        await copySafe(pairActiveKey);
        if (label) {
          const orig = label.textContent;
          label.textContent = '已复制钥匙';
          setTimeout(() => { if (label) label.textContent = orig; }, 1800);
        }
        setStatus('pair-feedback', '已复制完整配对钥匙（avalon-pair://），粘贴到另一台设备即可免配置直连。');
      } catch {
        setStatus('pair-feedback', '无法访问剪贴板，请手动选中复制上方钥匙。', true);
      }
    });

    byId('pair-code-copy')?.addEventListener('click', async () => {
      if (!pairActiveCode) return;
      const btn = byId('pair-code-copy');
      try {
        await copySafe(pairActiveCode);
        if (btn) {
          const orig = btn.textContent;
          btn.textContent = '已复制';
          setTimeout(() => { if (btn) btn.textContent = orig; }, 1800);
        }
        setStatus('pair-feedback', '已复制短配对码到剪贴板。');
      } catch {
        setStatus('pair-feedback', '无法访问剪贴板，请手动记录短码。', true);
      }
    });

    byId('pair-join-code')?.addEventListener('input', () => {
      updatePairInputDetection();
      setPairJoinProgress('');
    });

    byId('pair-join-form')?.addEventListener('submit', async ev => {
      ev.preventDefault();
      if (pairBusy) return;
      const detected = updatePairInputDetection();
      if (!detected.input) return;

      const joinBtn = byId('pair-join-btn');
      const customUrl = pairRelayProfile === 'custom'
        ? String(byId('pair-rendezvous-url')?.value || pairActiveUrl || '').trim()
        : '';
      pairBusy = true;
      if (joinBtn) joinBtn.disabled = true;
      pairConfirmed = false;
      pairDone = false;

      const progressMsg = detected.kind === 'pair_key'
        ? '已识别完整配对钥匙，正在按 局域网直连 → Tailscale → E2EE 盲中继 顺序握手…'
        : '已识别短配对码，正在通过局域网发现或盲中继建立握手…';
      setPairJoinProgress(progressMsg, 'info');
      setStatus('pair-feedback', '正在与对端交换 X25519 密钥并校验 Ed25519 签名…');

      try {
        const payload = {input: detected.input, trust_tier: pairSelectedTrustTier};
        if (detected.code) payload.code = detected.code;
        if (pairRelayProfile === 'custom' && customUrl) payload.rendezvous_url = customUrl;
        const res = await requestApi('/nodes/pair/join', payload, 15000);
        pairActiveCode = String(res?.code || detected.code || '').trim();
        pairActiveUrl = typeof res?.rendezvous_url === 'string'
          ? res.rendezvous_url.trim()
          : (pairRelayProfile === 'custom' ? customUrl : '');

        const tKey = String(res?.transport_used || res?.active_transport || '').trim();
        const tInfo = NODE_TRANSPORT_META[tKey];
        setPairJoinProgress(
          tInfo ? `已通过 ${tInfo.label} 建立加密握手，请核对下方 4 枚徽章与 6 位数字。` : '已建立加密握手，请核对下方 4 枚徽章与 6 位数字。',
          'ok',
        );
        renderPairSasBox(res);
        setStatus('pair-feedback', '已连接对端设备，请核对两台设备的 4 枚徽章与 6 位数字完全一致后勾选或输入校验再确认。');
        if (pairActiveCode) startPairPolling();
      } catch (err) {
        setPairJoinProgress(err?.message || '连接对端失败，请确认两台设备在同一局域网/Tailscale 或已启用盲中继。', 'error');
        setStatus('pair-feedback', err?.message || '加入配对失败', true);
      } finally {
        pairBusy = false;
        if (joinBtn) joinBtn.disabled = false;
      }
    });

    byId('pair-qr-download')?.addEventListener('click', () => {
      const svg = byId('pair-qr-wrap')?.querySelector('svg');
      if (!svg) return;
      try {
        const xml = new XMLSerializer().serializeToString(svg);
        const url = URL.createObjectURL(new Blob([xml], {type: 'image/svg+xml;charset=utf-8'}));
        const link = makeEl('a');
        link.href = url;
        link.download = `avalon-pair-${pairActiveCode || 'qr'}.svg`;
        document.body.append(link);
        link.click();
        link.remove();
        setTimeout(() => URL.revokeObjectURL(url), 5000);
        setStatus('pair-feedback', '已导出独立可用纯矢量配对二维码 (SVG)。');
      } catch {
        setStatus('pair-feedback', '导出二维码失败，可直接复制配对钥匙。', true);
      }
    });

    byId('pair-abort-btn')?.addEventListener('click', () => {
      resetPairingSession();
      setStatus('pair-feedback', '已因指纹核对不一致中止本次配对（Fail-Closed 安全保护）。请核实网络环境后重新发起。', true);
    });

    byId('pair-confirm-btn')?.addEventListener('click', async () => {
      if (pairBusy || !pairActiveCode) return;
      if (!pairCurrentSasCode) {
        setStatus('pair-feedback', '安全指纹尚未就绪，暂不能确认配对。', true);
        return;
      }
      const gate = getSasVerificationState();
      if (!gate.verified) {
        setStatus('pair-feedback', '请先核对两台设备的 4 枚徽章与 6 位数字一致，并勾选确认或输入 6 位核对码。', true);
        updatePairConfirmGate();
        return;
      }
      const verifiedSasCode = gate.digitsMatch
        ? `${gate.typed.slice(0, 3)}-${gate.typed.slice(3)}`
        : (gate.expected ? `${gate.expected.slice(0, 3)}-${gate.expected.slice(3)}` : pairCurrentSasCode);

      pairBusy = true;
      updatePairConfirmGate();
      setStatus('pair-feedback', '正在核验安全指纹 (SAS)、派生双向会话密钥并探测最佳传输通道…');
      try {
        const payload = {
          code: pairActiveCode,
          trust_tier: pairSelectedTrustTier,
          sas_code: verifiedSasCode,
        };
        if (pairActiveUrl) payload.rendezvous_url = pairActiveUrl;
        const res = await requestApi('/nodes/pair/confirm', payload, 15000);
        pairConfirmed = true;
        renderPairSasBox(res);
        const tMeta = NODE_TRANSPORT_META[String(res?.active_transport || res?.transport_used || '').trim()];
        const tText = tMeta ? `（当前通道：${tMeta.label}）` : '';
        setStatus('pair-feedback', `已确认配对${tText}。`);
        if (res?.status === 'confirmed' || res?.status === 'completed') {
          stopPairPolling();
          stopPairCountdown();
        }
        await refreshPairingNodes();
        bridge().probeSaberCommander?.(true, bridge().getGeneration?.());
      } catch (err) {
        setStatus('pair-feedback', err?.message || '确认配对失败', true);
      } finally {
        pairBusy = false;
        updatePairConfirmGate();
      }
    });

    byId('pair-nodes-refresh')?.addEventListener('click', () => {
      refreshPairingNodes();
    });
  }

  window.avalonPairing = Object.freeze({
    NODE_TRANSPORT_META,
    NODE_TRUST_META,
    normalizeTrustTier,
    init: initPairingDialog,
    open: openPairingDialog,
    close: closePairingDialog,
    focusNode: focusNodeCard,
    pingNode: pingFederatedNode,
    probeNode,
    clearMeasurements: () => pairPingResults.clear(),
    refreshNodes: refreshPairingNodes,
    refreshNetwork: refreshPairNetwork,
    setTrustTier: updateNodeTrustTier,
    unbindNode: unbindFederatedNode,
    getSelectedTrustTier: () => pairSelectedTrustTier,
    renderQrCode: renderPairQrCode,
    renderSasBox: renderPairSasBox,
    getSasVerificationState,
  });

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', initPairingDialog, {once: true});
  } else {
    initPairingDialog();
  }
})();
