'use strict';

/* Avalon v3.5 Interactive Star-Ring Canvas & Node Action Popover (web/star-ring-canvas.js)
 * Extracted from web/saber-stage.js for clean modular boundaries:
 *   - Perceptual 4-tier RTT color-temperature mapping & Trust-Tier metadata
 *   - AgentOrbitCanvas: adaptive multi-ring astrolabe of federated online Agents
 *   - StarRingCanvas: Sidebar mini astrolabe & Hero focal star ring with hit-testing,
 *     1-hop Focus & Isolate, RTT link telemetry, and directional data pulses
 *   - Interactive Node Action Popover (3 real-linked CustomEvents + diagnostics RTT writeback)
 *
 * Strict-CSP compliant: Canvas 2D + DOM APIs only. Zero inline styles, zero .style.* writes,
 * zero innerHTML, zero external URLs.
 */
(() => {
  const TRANSPORT_META = Object.freeze({
    lan_direct: {label: '局域网直连', tone: 'ok'},
    tailscale_direct: {label: 'Tailscale 直连', tone: 'info'},
    e2ee_relay: {label: 'E2EE 盲中继', tone: 'gold'},
  });

  const TRANSPORT_SHORT_LABELS = Object.freeze({
    lan_direct: '局域网直连',
    tailscale_direct: 'Tailscale 直连',
    e2ee_relay: 'E2EE 中继',
  });

  const TRUST_TIER_META = Object.freeze({
    owner_self: {
      id: 'owner_self',
      label: '自有设备 · 全权',
      shortLabel: '自有全权',
      className: 'is-owner',
      desc: '自有全权互通，允许跨机下达 Saber 统筹、任务与文件协作',
    },
    external_peer: {
      id: 'external_peer',
      label: '外部节点 · 受控',
      shortLabel: '外部受控',
      className: 'is-external',
      desc: '外部协作白名单，仅放行心跳与连通测试，禁止直接操控本机 Saber',
    },
  });

  const STAR_RING_PALETTES = Object.freeze({
    knight: {primary: '#e4c47d', secondary: '#6e9bff', glow: '228,196,125', secRgb: '110,155,255', lightPrimary: '#967028', lightSecondary: '#3b5bdb'},
    scholar: {primary: '#f0b86e', secondary: '#a287e8', glow: '240,184,110', secRgb: '162,135,232', lightPrimary: '#946224', lightSecondary: '#5b3fb3'},
    traveler: {primary: '#48c9a8', secondary: '#e4c47d', glow: '72,201,168', secRgb: '228,196,125', lightPrimary: '#16755e', lightSecondary: '#967028'},
    explorer: {primary: '#58d5e8', secondary: '#6e9bff', glow: '88,213,232', secRgb: '110,155,255', lightPrimary: '#12738a', lightSecondary: '#2d54c8'},
    poet: {primary: '#d489c8', secondary: '#f3dfb0', glow: '212,137,200', secRgb: '243,223,176', lightPrimary: '#86427c', lightSecondary: '#967028'},
  });

  const ACTIVE_GRANT_STATES = new Set(['active', 'paired']);
  const GRANT_STATUS_LABELS = Object.freeze({
    expired: '已到期',
    revoked: '已收回',
    unconnected: '待接入',
    'code-expired': '已过期',
    pending: '待配对',
  });

  const reducedMotion = typeof window.matchMedia === 'function'
    ? window.matchMedia('(prefers-reduced-motion: reduce)')
    : {matches: false};

  function clamp(v, lo, hi) {
    return Math.max(lo, Math.min(hi, v));
  }

  function el(tag, text = '', cls = '') {
    const node = document.createElement(tag);
    if (text !== undefined && text !== null && text !== '') node.textContent = text;
    if (cls) node.className = cls;
    return node;
  }

  function traceRoundRect(ctx, x, y, w, h, r) {
    const rad = clamp(r, 0, Math.min(w, h) * 0.5);
    ctx.beginPath();
    ctx.moveTo(x + rad, y);
    ctx.lineTo(x + w - rad, y);
    ctx.quadraticCurveTo(x + w, y, x + w, y + rad);
    ctx.lineTo(x + w, y + h - rad);
    ctx.quadraticCurveTo(x + w, y + h, x + w - rad, y + h);
    ctx.lineTo(x + rad, y + h);
    ctx.quadraticCurveTo(x, y + h, x, y + h - rad);
    ctx.lineTo(x, y + rad);
    ctx.quadraticCurveTo(x, y, x + rad, y);
    ctx.closePath();
  }

  function normalizeNodeTrustTier(raw, isLocal = false) {
    if (isLocal) return 'owner_self';
    return String(raw || '').trim() === 'owner_self' ? 'owner_self' : 'external_peer';
  }

  function extractNodeRttMs(nd) {
    if (!nd || typeof nd !== 'object') return {rttMs: null, inferred: true};
    const isLocal = Boolean(nd.is_local || nd.role === 'hub');
    for (const field of ['ewma_rtt_ms', 'rtt_ms', 'latency_ms', 'ping_ms']) {
      const raw = nd[field];
      if (raw !== undefined && raw !== null && raw !== '' && Number.isFinite(Number(raw)) && Number(raw) >= 0) {
        return {rttMs: Math.round(Number(raw)), inferred: false};
      }
    }
    if (isLocal) return {rttMs: 1, inferred: true};
    const tr = String(nd.active_transport || nd.transport || '').trim().toLowerCase();
    if (tr === 'lan_direct') return {rttMs: 12, inferred: true};
    if (tr === 'tailscale_direct') return {rttMs: 42, inferred: true};
    if (tr === 'e2ee_relay') return {rttMs: 96, inferred: true};
    return {rttMs: null, inferred: true};
  }

  function resolveRttStyle(rttMs, online = true, isLight = false) {
    if (!online) {
      return {
        tier: 'offline',
        label: '离线',
        color: isLight ? '#be123c' : '#f28b82',
        rgb: isLight ? '190, 18, 60' : '242, 139, 130',
        dashed: true,
        pulseSpeed: 0,
      };
    }
    const ms = Number(rttMs);
    if (!Number.isFinite(ms) || ms < 0) {
      return {
        tier: 'healthy',
        label: '在线',
        color: isLight ? '#15803d' : '#6fd99b',
        rgb: isLight ? '21, 128, 61' : '111, 217, 155',
        dashed: false,
        pulseSpeed: 0.42,
      };
    }
    if (ms < 25) {
      return {
        tier: 'ultra',
        label: `${Math.round(ms)}ms · 极速`,
        color: isLight ? '#0e7490' : '#58d5e8',
        rgb: isLight ? '14, 116, 144' : '88, 213, 232',
        dashed: false,
        pulseSpeed: 0.68,
      };
    }
    if (ms <= 80) {
      return {
        tier: 'healthy',
        label: `${Math.round(ms)}ms · 畅通`,
        color: isLight ? '#15803d' : '#6fd99b',
        rgb: isLight ? '21, 128, 61' : '111, 217, 155',
        dashed: false,
        pulseSpeed: 0.50,
      };
    }
    if (ms <= 150) {
      return {
        tier: 'elevated',
        label: `${Math.round(ms)}ms · 中继`,
        color: isLight ? '#b45309' : '#f2b544',
        rgb: isLight ? '180, 83, 9' : '242, 181, 68',
        dashed: false,
        pulseSpeed: 0.34,
      };
    }
    return {
      tier: 'degraded',
      label: `${Math.round(ms)}ms · 延迟偏高`,
      color: isLight ? '#be123c' : '#f28b82',
      rgb: isLight ? '190, 18, 60' : '242, 139, 130',
      dashed: true,
      pulseSpeed: 0.24,
    };
  }

  function dispatchStageEvent(type, detail = {}, {cancelable = false} = {}) {
    if (typeof window.dispatchEvent !== 'function') return null;
    try {
      if (typeof CustomEvent === 'function') {
        const ev = new CustomEvent(type, {detail, cancelable});
        window.dispatchEvent(ev);
        return ev;
      }
    } catch { /* ignore in minimal runtimes */ }
    return null;
  }

  function isAgentGrantActive(agent) {
    const status = String(agent?.grant_status ?? agent?.pairing_status ?? '').trim().toLowerCase();
    return ACTIVE_GRANT_STATES.has(status);
  }

  function normalizeOrbitAgents(rawAgents) {
    if (!Array.isArray(rawAgents)) return [];
    const byId = new Map();
    for (const item of rawAgents) {
      if (!item || typeof item !== 'object') continue;
      const key = String(item.fleetKey || item.id || item.name || '').trim();
      if (!key) continue;
      const prev = byId.get(key);
      if (!prev || (!prev.recent && item.recent)) {
        byId.set(key, item);
      }
    }
    const list = Array.from(byId.values());
    list.sort((a, b) => {
      const aOnline = a.recent ? 1 : 0;
      const bOnline = b.recent ? 1 : 0;
      if (aOnline !== bOnline) return bOnline - aOnline;
      const aLocal = a.isRemote ? 0 : 1;
      const bLocal = b.isRemote ? 0 : 1;
      if (aLocal !== bLocal) return bLocal - aLocal;
      const aGrant = isAgentGrantActive(a) ? 1 : 0;
      const bGrant = isAgentGrantActive(b) ? 1 : 0;
      if (aGrant !== bGrant) return bGrant - aGrant;
      const aName = String(a.name || a.id || '').trim();
      const bName = String(b.name || b.id || '').trim();
      const cmp = aName.localeCompare(bName, 'zh-CN', {numeric: true, sensitivity: 'base'});
      if (cmp !== 0) return cmp;
      return String(a.id || '').localeCompare(String(b.id || ''));
    });
    return list;
  }

  function mergeFederatedOrbitAgents(localMembers, nodes, localNodeId) {
    const localList = (Array.isArray(localMembers) ? localMembers : []).filter(m => m && m.role === 'agent');
    const merged = [];
    const localIds = new Set();
    const localKey = localNodeId || 'local';

    for (const m of localList) {
      const id = String(m.id || m.name || '').trim();
      if (!id) continue;
      localIds.add(id);
      merged.push({
        ...m,
        id,
        fleetKey: `${localKey}:${id}`,
        name: m.name || id,
        recent: Boolean(m.recent),
        nodeId: localKey,
        nodeLabel: '本机',
        isRemote: false,
        rttMs: 1,
        trustTier: 'owner_self',
        activeTransport: 'lan_direct',
      });
    }

    const nodeList = Array.isArray(nodes) ? nodes : [];
    for (const node of nodeList) {
      if (!node || typeof node !== 'object') continue;
      const nodeId = String(node.node_id || '').trim();
      const isLocalNode = !nodeId || nodeId === localNodeId || node.role === 'hub';
      const nodeLabel = String(node.form_name || node.display_name || nodeId || '远端节点').trim();
      const nodeOnline = node.status !== 'offline';
      const rttInfo = extractNodeRttMs(node);
      const trustTier = normalizeNodeTrustTier(node.trust_tier, isLocalNode);
      const activeTransport = String(node.active_transport || node.transport || '').trim();
      const localAgents = Array.isArray(node.local_agents) ? node.local_agents : [];
      for (const ra of localAgents) {
        if (!ra || typeof ra !== 'object') continue;
        const rawId = String(ra.id || ra.actor || ra.name || '').trim();
        if (!rawId) continue;
        if (isLocalNode && localIds.has(rawId)) continue;
        merged.push({
          id: rawId,
          fleetKey: `${nodeId || 'remote'}:${rawId}`,
          name: String(ra.name || rawId).trim(),
          recent: Boolean(ra.online ?? ra.recent) && nodeOnline,
          location: node.display_name || nodeId,
          nodeId: isLocalNode ? localKey : nodeId,
          nodeLabel: isLocalNode ? '本机' : nodeLabel,
          osFamily: String(node.os_family || '').trim(),
          adapter: String(ra.adapter || '').trim(),
          grant_status: nodeOnline ? 'active' : 'unconnected',
          isRemote: !isLocalNode,
          rttMs: rttInfo.rttMs,
          rttInferred: rttInfo.inferred,
          trustTier,
          activeTransport,
        });
      }
    }
    return normalizeOrbitAgents(merged);
  }

  function formatAgentPresence(agent) {
    let presence = agent?.recent ? '在线' : '待机';
    if (agent?.pairing_status === 'paired' && Object.hasOwn(agent, 'last_seen')) {
      presence = agent.recent ? '在线' : (agent.last_seen ? '待机' : '待轮询');
    }
    const grantBadge = GRANT_STATUS_LABELS[agent?.grant_status ?? agent?.pairing_status];
    const loc = agent?.isRemote && agent?.nodeLabel ? agent.nodeLabel : agent?.location;
    return [loc, presence, grantBadge].filter(Boolean).join(' · ');
  }

  function boxesOverlap(a, b) {
    return !(a.x1 < b.x0 || a.x0 > b.x1 || a.y1 < b.y0 || a.y0 > b.y1);
  }

  function resolveFormPreset(formId, resolver = null) {
    const def = typeof resolver === 'function'
      ? resolver(formId)
      : window.AvalonAvatarPipeline?.resolveFormDef?.(formId);
    const preset = def?.visualPreset || def?.id || String(formId || 'knight');
    return STAR_RING_PALETTES[preset] ? preset : 'knight';
  }

  /* ==========================================================================
   * 1. AgentOrbitCanvas — Adaptive Multi-Ring Astrolabe of Online Agents
   * ========================================================================== */
  class AgentOrbitCanvas {
    constructor(canvas) {
      this.canvas = canvas;
      this.ctx = canvas.getContext('2d');
      this.agents = [];
      this.openRoundtables = 0;
      this.angle = 0;
      this.lastTs = 0;
      this.rafId = 0;
      this._paceTimer = 0;
      this.destroyed = false;
      this._intersecting = true;
      this._resizeObserver = null;
      this._intersectionObserver = null;
      this.pointer = {x: -999, y: -999, active: false};
      this.hoveredId = null;
      this._needsHitRecheck = false;
      this._nodes = [];
      this._dataPulses = [];
      this.onNodeClick = null;
      this._layoutMeta = {
        mode: 'empty',
        total: 0,
        online: 0,
        innerCount: 0,
        outerCount: 0,
        haloCount: 0,
        overflowCount: 0,
      };
      this._boundTick = this._tick.bind(this);
      this._boundVisibility = this._onVisibility.bind(this);
      this._boundReducedMotion = () => this.syncVisibility();
      this._boundPointerMove = this._onPointerMove.bind(this);
      this._boundPointerLeave = this._onPointerLeave.bind(this);

      document.addEventListener('visibilitychange', this._boundVisibility);
      if (typeof reducedMotion.addEventListener === 'function') {
        reducedMotion.addEventListener('change', this._boundReducedMotion);
      }
      this.canvas.addEventListener('pointermove', this._boundPointerMove, {passive: true});
      this.canvas.addEventListener('pointerleave', this._boundPointerLeave);

      if (typeof ResizeObserver === 'function' && this.canvas.parentElement) {
        this._resizeObserver = new ResizeObserver(() => {
          this._syncSize();
          if (this._isVisible() && (reducedMotion.matches || document.documentElement.dataset.noBackdropBlur === '1')) {
            this._draw(performance.now(), 0);
          }
        });
        this._resizeObserver.observe(this.canvas.parentElement);
      }
      if (typeof IntersectionObserver === 'function') {
        this._intersectionObserver = new IntersectionObserver(entries => {
          const entry = entries[entries.length - 1];
          this._intersecting = Boolean(entry && entry.isIntersecting);
          this.syncVisibility();
        }, {threshold: 0.01});
        this._intersectionObserver.observe(this.canvas);
      }
      this._syncSize();
      this.syncVisibility();
    }

    _isVisible() {
      if (this.destroyed || document.hidden || window.__avalonWindowVisible === false) return false;
      if (!this.canvas || !this.canvas.isConnected) return false;
      if (this.canvas.hidden || this.canvas.closest('[hidden]')) return false;
      if (this._intersecting === false) return false;
      return true;
    }

    _clearSchedule() {
      if (this.rafId) {
        window.cancelAnimationFrame(this.rafId);
        this.rafId = 0;
      }
      if (this._hoverRafId) {
        window.cancelAnimationFrame(this._hoverRafId);
        this._hoverRafId = 0;
      }
      if (this._paceTimer) {
        window.clearTimeout(this._paceTimer);
        this._paceTimer = 0;
      }
    }

    syncVisibility() {
      if (this.destroyed) return;
      if (!this._isVisible()) {
        this._clearSchedule();
        return;
      }
      this._syncSize();
      if (reducedMotion.matches) {
        this._clearSchedule();
        this._draw(performance.now(), 0);
      } else if (!this.rafId && !this._paceTimer) {
        this.lastTs = performance.now();
        this.rafId = window.requestAnimationFrame(this._boundTick);
      }
    }

    redraw() {
      if (this._isVisible()) {
        this._draw(performance.now(), 0);
      }
    }

    setData(agents, openRoundtables = 0) {
      this.agents = normalizeOrbitAgents(agents);
      this.openRoundtables = Number(openRoundtables || 0);
      this._needsHitRecheck = true;
      if (this.hoveredId && !this.agents.some(a => (a.fleetKey || a.id || a.name) === this.hoveredId)) {
        this.hoveredId = null;
      }
      if (this._isVisible() && (reducedMotion.matches || document.documentElement.dataset.noBackdropBlur === '1')) {
        this._draw(performance.now(), 0);
      }
    }

    getLayoutState() {
      return {
        ...this._layoutMeta,
        hoveredId: this.hoveredId,
      };
    }

    _syncSize() {
      const rect = this.canvas.getBoundingClientRect();
      this._cachedRect = rect && rect.width > 0 && rect.height > 0 ? rect : null;
      const cssW = Math.max(200, Math.round(rect.width || 296));
      const cssH = Math.max(120, Math.round(rect.height || 214));
      const dpr = Math.min(window.devicePixelRatio || 1, 2);
      const tw = Math.round(cssW * dpr);
      const th = Math.round(cssH * dpr);
      if (this.canvas.width !== tw || this.canvas.height !== th) {
        this.canvas.width = tw;
        this.canvas.height = th;
      }
      this.w = cssW;
      this.h = cssH;
      this.dpr = dpr;
    }

    _hitTestNode(x, y) {
      let bestNode = null;
      let bestDist = 16;
      for (const node of this._nodes) {
        if (!node || node.agent?.placeholder) continue;
        const dist = Math.hypot(x - node.x, y - node.y);
        if (dist <= bestDist) {
          bestDist = dist;
          bestNode = node;
        }
      }
      return bestNode;
    }

    _hitTest(x, y) {
      const node = this._hitTestNode(x, y);
      return node ? (node.agent.fleetKey || node.agent.id || node.agent.name || null) : null;
    }

    hitTestClientPoint(clientX, clientY) {
      const rect = this._cachedRect || this.canvas.getBoundingClientRect();
      if (!rect || !rect.width || !rect.height) return null;
      if (!this.w || !this.h) this._syncSize();
      const x = ((clientX - rect.left) / rect.width) * this.w;
      const y = ((clientY - rect.top) / rect.height) * this.h;
      return this._hitTestNode(x, y);
    }

    triggerNodePulse(nodeId, direction = 'inbound', count = 2) {
      if (reducedMotion.matches) return;
      const now = performance.now();
      const cleanId = String(nodeId || '').trim();
      const total = Math.max(1, Math.min(4, Number(count || 2)));
      for (let i = 0; i < total; i++) {
        this._dataPulses.push({
          nodeId: cleanId,
          direction: direction === 'outbound' ? 'outbound' : 'inbound',
          startedAt: now + i * 110,
          duration: 650,
        });
      }
      if (this._dataPulses.length > 24) {
        this._dataPulses.splice(0, this._dataPulses.length - 24);
      }
    }

    _onPointerMove(ev) {
      const rect = this._cachedRect || this.canvas.getBoundingClientRect();
      if (!rect || !rect.width || !rect.height) return;
      this._cachedRect = rect;
      if (!this.w || !this.h) this._syncSize();
      const x = ((ev.clientX - rect.left) / rect.width) * this.w;
      const y = ((ev.clientY - rect.top) / rect.height) * this.h;
      this.pointer.x = x;
      this.pointer.y = y;
      this.pointer.active = true;
      const nextId = this._hitTest(x, y);
      if (this.canvas) this.canvas.dataset.nodeHover = nextId ? '1' : '0';
      if (nextId !== this.hoveredId) {
        this.hoveredId = nextId;
        if (this._isVisible() && !this._hoverRafId) {
          this._hoverRafId = window.requestAnimationFrame(() => {
            this._hoverRafId = 0;
            if (this._isVisible()) this._draw(performance.now(), 0);
          });
        }
      }
    }

    _onPointerLeave() {
      this.pointer.active = false;
      this.pointer.x = -999;
      this.pointer.y = -999;
      const hadHover = this.hoveredId !== null;
      this.hoveredId = null;
      if (this.canvas) this.canvas.dataset.nodeHover = '0';
      if (hadHover && this._isVisible()) {
        this._draw(performance.now(), 0);
      }
    }

    _onVisibility() {
      if (this.destroyed) return;
      this.syncVisibility();
    }

    _tick(ts) {
      this.rafId = 0;
      if (!this._isVisible()) return;
      const isSoft = document.documentElement.dataset.noBackdropBlur === '1';
      const minFrameMs = isSoft ? 180 : 40;
      const elapsed = ts - this.lastTs;
      if (elapsed >= minFrameMs || !this.lastTs) {
        const dt = clamp(elapsed / 1000, 0.001, 0.22);
        this.lastTs = ts;
        this._draw(ts, dt);
      }
      if (isSoft) {
        this._paceTimer = window.setTimeout(() => {
          this._paceTimer = 0;
          if (this._isVisible() && !this.rafId) {
            this.rafId = window.requestAnimationFrame(this._boundTick);
          }
        }, 180);
      } else {
        this.rafId = window.requestAnimationFrame(this._boundTick);
      }
    }

    _drawTooltip(ctx, node, w, h, isLight) {
      const agent = node?.agent;
      if (!agent || agent.placeholder) return;
      const online = Boolean(agent.recent);
      const nameRaw = String(agent.name || agent.id || '').trim();
      const statusWord = online ? '在线' : '待机';
      const locRaw = String((agent.isRemote && agent.nodeLabel) ? agent.nodeLabel : (agent.location || '')).trim();

      ctx.save();
      ctx.font = '450 10.5px "InterVariable", "DengXian", "PingFang SC", sans-serif';
      ctx.textAlign = 'left';
      ctx.textBaseline = 'middle';

      const padL = 8;
      const padR = 8;
      const dotR = 3;
      const dotGap = 6;
      const leadW = padL + dotR * 2 + dotGap;
      const maxPillW = Math.max(56, w - 8);
      const maxTextW = Math.max(28, maxPillW - leadW - padR);

      const fitText = (str, limitW) => {
        if (ctx.measureText(str).width <= limitW) return str;
        let lo = 0;
        let hi = str.length;
        while (lo < hi) {
          const mid = (lo + hi + 1) >> 1;
          if (ctx.measureText(`${str.slice(0, mid)}…`).width <= limitW) lo = mid;
          else hi = mid - 1;
        }
        return lo > 0 ? `${str.slice(0, lo)}…` : '…';
      };

      let primary = nameRaw;
      const statusSeg = ` · ${statusWord}`;
      let locSeg = locRaw ? ` · ${locRaw}` : '';

      if (ctx.measureText(primary + statusSeg + locSeg).width > maxTextW) {
        const baseW = ctx.measureText(primary + statusSeg).width;
        if (locRaw && baseW + ctx.measureText(' · ').width + 16 <= maxTextW) {
          const remainW = maxTextW - baseW - ctx.measureText(' · ').width;
          locSeg = ` · ${fitText(locRaw, remainW)}`;
        } else {
          locSeg = '';
          const statusW = ctx.measureText(statusSeg).width;
          primary = fitText(primary, Math.max(16, maxTextW - statusW));
        }
      }

      const primaryW = ctx.measureText(primary).width;
      const statusW = ctx.measureText(statusSeg).width;
      const locW = locSeg ? ctx.measureText(locSeg).width : 0;
      const pillW = Math.min(maxPillW, Math.ceil(leadW + primaryW + statusW + locW + padR));
      const pillH = 22;

      const tx = clamp(node.x - pillW * 0.5, 4, Math.max(4, w - 4 - pillW));
      let ty = node.y - node.r - 10 - pillH;
      if (ty < 4) ty = node.y + node.r + 10;
      ty = clamp(ty, 4, Math.max(4, h - 4 - pillH));

      ctx.shadowColor = isLight ? 'rgba(28, 28, 33, 0.12)' : 'rgba(0, 0, 0, 0.42)';
      ctx.shadowBlur = isLight ? 8 : 10;
      ctx.shadowOffsetX = 0;
      ctx.shadowOffsetY = isLight ? 2 : 3;
      traceRoundRect(ctx, tx, ty, pillW, pillH, 8);
      ctx.fillStyle = isLight ? 'rgba(255, 255, 255, 0.97)' : 'rgba(35, 35, 39, 0.96)';
      ctx.fill();

      ctx.shadowColor = 'transparent';
      ctx.shadowBlur = 0;
      ctx.shadowOffsetY = 0;

      ctx.strokeStyle = isLight ? 'rgba(79, 70, 229, 0.28)' : 'rgba(165, 180, 252, 0.36)';
      ctx.lineWidth = 1;
      ctx.stroke();

      const midY = ty + pillH * 0.5;
      ctx.beginPath();
      ctx.arc(tx + padL + dotR, midY, dotR, 0, Math.PI * 2);
      ctx.fillStyle = online
        ? (isLight ? '#16a34a' : '#6fd99b')
        : (isLight ? '#9e9ea8' : '#8a8a96');
      ctx.fill();

      const textX = tx + leadW;
      ctx.fillStyle = isLight ? '#1c1c21' : '#ededf1';
      ctx.fillText(primary, textX, midY + 0.5);

      ctx.fillStyle = online
        ? (isLight ? '#16a34a' : '#6fd99b')
        : (isLight ? '#63636b' : '#a4a4ae');
      ctx.fillText(statusSeg, textX + primaryW, midY + 0.5);

      if (locSeg) {
        ctx.fillStyle = isLight ? '#63636b' : '#a4a4ae';
        ctx.fillText(locSeg, textX + primaryW + statusW, midY + 0.5);
      }
      ctx.restore();
    }

    _draw(ts, dt) {
      const ctx = this.ctx;
      if (!ctx) return;
      if (!this.w || !this.h) this._syncSize();
      const w = this.w;
      const h = this.h;
      const baseSpeed = this.openRoundtables > 0 ? 0.28 : 0.14;
      if (!this.hoveredId) {
        this.angle += dt * baseSpeed;
      }

      ctx.save();
      ctx.setTransform(this.dpr, 0, 0, this.dpr, 0, 0);
      ctx.clearRect(0, 0, w, h);

      const cx = w * 0.5;
      const cy = h * 0.5;
      const isLight = document.documentElement.dataset.colorScheme === 'light';
      const list = this.agents;
      const total = list.length;
      const onlineCount = list.filter(a => a.recent).length;

      const nodes = [];
      let mode = 'empty';
      let innerCount = 0;
      let outerCount = 0;
      let haloCount = 0;

      if (total === 0) {
        mode = 'empty';
        const rx = Math.min(w * 0.39, 114);
        const ry = Math.min(h * 0.34, 64);
        this._drawRingTrack(ctx, cx, cy, rx, ry, isLight ? 'rgba(79, 70, 229, 0.22)' : 'rgba(165, 180, 252, 0.24)', 1.05, null);
        this._drawRingTrack(ctx, cx, cy, rx * 0.54, ry * 0.54, isLight ? 'rgba(79, 70, 229, 0.13)' : 'rgba(165, 180, 252, 0.14)', 0.9, [3, 5]);
        const a = this.angle - Math.PI * 0.5;
        nodes.push({
          agent: {id: 'avalon', name: '等待接入', recent: false, placeholder: true},
          x: cx + Math.cos(a) * rx,
          y: cy + Math.sin(a) * ry,
          r: 3.4,
          ring: 1,
          online: false,
          dotsOnly: false,
        });
      } else if (total <= 6) {
        mode = 'single';
        innerCount = total;
        const rx = Math.min(w * 0.39, 114);
        const ry = Math.min(h * 0.34, 68);
        this._drawRingTrack(ctx, cx, cy, rx, ry, isLight ? 'rgba(79, 70, 229, 0.22)' : 'rgba(165, 180, 252, 0.26)', 1.05, null);
        this._drawRingTrack(ctx, cx, cy, rx * 0.54, ry * 0.54, isLight ? 'rgba(79, 70, 229, 0.13)' : 'rgba(165, 180, 252, 0.14)', 0.9, [3, 5]);
        for (let i = 0; i < total; i++) {
          const agent = list[i];
          const online = Boolean(agent.recent);
          const a = this.angle + (i / total) * Math.PI * 2 - Math.PI * 0.5;
          nodes.push({
            agent,
            x: cx + Math.cos(a) * rx,
            y: cy + Math.sin(a) * ry,
            r: online ? 4.6 : 3.6,
            ring: 1,
            online,
            dotsOnly: false,
          });
        }
      } else {
        const inner = list.slice(0, 6);
        const middle = list.slice(6, 18);
        const outer = total > 18 ? list.slice(18, 36) : [];
        mode = outer.length > 0 ? 'triple' : 'dual';
        innerCount = inner.length;
        outerCount = middle.length;
        haloCount = outer.length;

        const rx1 = Math.min(w * 0.21, 60);
        const ry1 = Math.min(h * 0.19, 34);
        const rx2 = Math.min(w * 0.355, 104);
        const ry2 = Math.min(h * 0.335, 62);
        const rx3 = Math.min(w * 0.468, 136);
        const ry3 = Math.min(h * 0.44, 86);

        if (outer.length > 0) {
          this._drawRingTrack(ctx, cx, cy, rx3, ry3, isLight ? 'rgba(79, 70, 229, 0.12)' : 'rgba(165, 180, 252, 0.13)', 0.85, [2, 5]);
        }
        this._drawRingTrack(ctx, cx, cy, rx2, ry2, isLight ? 'rgba(79, 70, 229, 0.16)' : 'rgba(165, 180, 252, 0.18)', 0.95, null);
        this._drawRingTrack(ctx, cx, cy, rx1, ry1, isLight ? 'rgba(79, 70, 229, 0.24)' : 'rgba(165, 180, 252, 0.28)', 1.05, null);

        for (let i = 0; i < inner.length; i++) {
          const agent = inner[i];
          const online = Boolean(agent.recent);
          const a = this.angle + (i / inner.length) * Math.PI * 2 - Math.PI * 0.5;
          nodes.push({
            agent,
            x: cx + Math.cos(a) * rx1,
            y: cy + Math.sin(a) * ry1,
            r: online ? 4.5 : 3.6,
            ring: 1,
            online,
            dotsOnly: false,
          });
        }

        const middlePhase = Math.PI / Math.max(1, middle.length);
        for (let i = 0; i < middle.length; i++) {
          const agent = middle[i];
          const online = Boolean(agent.recent);
          const a = -0.52 * this.angle + (i / middle.length) * Math.PI * 2 - Math.PI * 0.5 + middlePhase;
          nodes.push({
            agent,
            x: cx + Math.cos(a) * rx2,
            y: cy + Math.sin(a) * ry2,
            r: online ? 3.7 : 3.0,
            ring: 2,
            online,
            dotsOnly: false,
          });
        }

        const outerPhase = Math.PI / Math.max(6, outer.length * 2);
        for (let i = 0; i < outer.length; i++) {
          const agent = outer[i];
          const online = Boolean(agent.recent);
          const a = 0.24 * this.angle + (i / outer.length) * Math.PI * 2 - Math.PI * 0.5 + outerPhase;
          nodes.push({
            agent,
            x: cx + Math.cos(a) * rx3,
            y: cy + Math.sin(a) * ry3,
            r: online ? 2.8 : 2.2,
            ring: 3,
            online,
            dotsOnly: true,
          });
        }
      }

      this._nodes = nodes;
      this._layoutMeta = {
        mode,
        total,
        online: onlineCount,
        innerCount,
        middleCount: outerCount,
        outerCount,
        haloCount,
        ring3Count: haloCount,
        capacity: 36,
        overflowCount: Math.max(0, total - 36),
      };

      if (this.pointer.active && (!this.hoveredId || this._needsHitRecheck)) {
        this.hoveredId = this._hitTest(this.pointer.x, this.pointer.y);
      }
      this._needsHitRecheck = false;
      const hoveredNode = this.hoveredId
        ? nodes.find(n => !n.agent?.placeholder && (n.agent.fleetKey || n.agent.id || n.agent.name) === this.hoveredId) || null
        : null;
      if (this.hoveredId && !hoveredNode) {
        this.hoveredId = null;
      }

      const hasFocusIsolate = Boolean(hoveredNode);
      const isReduced = Boolean(reducedMotion.matches);

      for (const n of nodes) {
        if (n.agent.placeholder || n === hoveredNode || n.ring === 3) continue;
        const rttStyle = resolveRttStyle(n.agent?.rttMs, n.online, isLight);
        ctx.save();
        if (hasFocusIsolate) ctx.globalAlpha = 0.28;
        ctx.beginPath();
        ctx.moveTo(cx, cy);
        ctx.lineTo(n.x, n.y);
        if (rttStyle.dashed || n.agent?.trustTier === 'external_peer') {
          ctx.setLineDash([3, 3]);
        }
        ctx.strokeStyle = n.online
          ? `rgba(${rttStyle.rgb}, ${isLight ? 0.34 : 0.38})`
          : (isLight ? 'rgba(28, 28, 33, 0.12)' : 'rgba(237, 237, 241, 0.10)');
        ctx.lineWidth = n.online ? 1.05 : 0.75;
        ctx.stroke();
        ctx.restore();

        if (n.online && !isReduced && !hasFocusIsolate && rttStyle.pulseSpeed > 0) {
          const prog = ((ts * 0.00028 * rttStyle.pulseSpeed + (n.x * 0.013 + n.y * 0.017)) % 1 + 1) % 1;
          const px = n.x + (cx - n.x) * prog;
          const py = n.y + (cy - n.y) * prog;
          ctx.save();
          ctx.beginPath();
          ctx.arc(px, py, 1.8, 0, Math.PI * 2);
          ctx.fillStyle = rttStyle.color;
          ctx.globalAlpha = 0.72 * Math.sin(prog * Math.PI);
          ctx.fill();
          ctx.restore();
        }
      }
      if (hoveredNode) {
        const hRtt = resolveRttStyle(hoveredNode.agent?.rttMs, hoveredNode.online, isLight);
        ctx.save();
        ctx.beginPath();
        ctx.moveTo(cx, cy);
        ctx.lineTo(hoveredNode.x, hoveredNode.y);
        if (hRtt.dashed) ctx.setLineDash([4, 3]);
        ctx.strokeStyle = hRtt.color;
        ctx.lineWidth = 1.8;
        ctx.stroke();
        ctx.restore();
      }

      if (!isReduced && this._dataPulses.length > 0) {
        const alivePulses = [];
        for (const p of this._dataPulses) {
          const age = (ts - p.startedAt) / p.duration;
          if (age >= 1) continue;
          alivePulses.push(p);
          if (age < 0) continue;
          const targetNode = nodes.find(n => !n.agent?.placeholder && (
            !p.nodeId || n.agent.nodeId === p.nodeId || n.agent.id === p.nodeId || n.agent.fleetKey === p.nodeId
          ));
          if (!targetNode) continue;
          const frac = p.direction === 'outbound' ? age : (1 - age);
          const px = cx + (targetNode.x - cx) * frac;
          const py = cy + (targetNode.y - cy) * frac;
          const pRtt = resolveRttStyle(targetNode.agent?.rttMs, targetNode.online, isLight);
          ctx.save();
          ctx.beginPath();
          ctx.arc(px, py, 2.8, 0, Math.PI * 2);
          ctx.fillStyle = pRtt.color;
          ctx.globalAlpha = Math.sin(age * Math.PI);
          ctx.fill();
          ctx.restore();
        }
        this._dataPulses = alivePulses;
      }

      const coreGlow = ctx.createRadialGradient(cx, cy, 1.5, cx, cy, 16);
      coreGlow.addColorStop(0, isLight ? 'rgba(79, 70, 229, 0.24)' : 'rgba(165, 180, 252, 0.42)');
      coreGlow.addColorStop(0.5, isLight ? 'rgba(79, 70, 229, 0.06)' : 'rgba(165, 180, 252, 0.11)');
      coreGlow.addColorStop(1, isLight ? 'rgba(244, 244, 246, 0)' : 'rgba(26, 26, 30, 0)');
      ctx.fillStyle = coreGlow;
      ctx.beginPath();
      ctx.arc(cx, cy, 16, 0, Math.PI * 2);
      ctx.fill();

      ctx.fillStyle = isLight ? '#4f46e5' : '#ededf1';
      ctx.beginPath();
      ctx.moveTo(cx, cy - 6.5);
      ctx.lineTo(cx + 2.0, cy - 2.0);
      ctx.lineTo(cx + 6.5, cy);
      ctx.lineTo(cx + 2.0, cy + 2.0);
      ctx.lineTo(cx, cy + 6.5);
      ctx.lineTo(cx - 2.0, cy + 2.0);
      ctx.lineTo(cx - 6.5, cy);
      ctx.lineTo(cx - 2.0, cy - 2.0);
      ctx.closePath();
      ctx.fill();

      const drawOrder = [
        ...nodes.filter(n => n.ring === 3 && n !== hoveredNode),
        ...nodes.filter(n => n.ring === 2 && n !== hoveredNode),
        ...nodes.filter(n => n.ring === 1 && n !== hoveredNode),
      ];
      if (hoveredNode) drawOrder.push(hoveredNode);

      for (const n of drawOrder) {
        const isHovered = n === hoveredNode;
        const activeGrant = isAgentGrantActive(n.agent);
        const rttStyle = resolveRttStyle(n.agent?.rttMs, n.online, isLight);
        ctx.save();
        if (hasFocusIsolate && !isHovered) ctx.globalAlpha = 0.34;
        if (n.online && (n.ring < 3 || isHovered)) {
          const pulse = n.r + (isHovered ? 5.2 : 2.8) + (isReduced ? 0 : Math.sin(ts / 360 + n.x * 0.06) * 1.35);
          ctx.beginPath();
          ctx.arc(n.x, n.y, pulse, 0, Math.PI * 2);
          ctx.fillStyle = `rgba(${rttStyle.rgb}, ${isHovered ? 0.28 : 0.18})`;
          ctx.fill();
        } else if (isHovered) {
          ctx.beginPath();
          ctx.arc(n.x, n.y, n.r + 5.2, 0, Math.PI * 2);
          ctx.fillStyle = isLight ? 'rgba(79, 70, 229, 0.18)' : 'rgba(165, 180, 252, 0.24)';
          ctx.fill();
        }

        if (isHovered) {
          ctx.beginPath();
          ctx.arc(n.x, n.y, n.r + 3.0, 0, Math.PI * 2);
          ctx.strokeStyle = n.online ? rttStyle.color : (isLight ? '#4f46e5' : '#a5b4fc');
          ctx.lineWidth = 1.45;
          ctx.stroke();
        }

        ctx.beginPath();
        ctx.arc(n.x, n.y, isHovered ? Math.max(n.r + 0.8, 3.6) : n.r, 0, Math.PI * 2);
        ctx.fillStyle = n.agent.placeholder
          ? (isLight ? '#9e9ea8' : '#747482')
          : n.online
            ? rttStyle.color
            : activeGrant
              ? (isLight ? '#7c7eb8' : '#8f98d4')
              : (isLight ? '#9e9ea8' : '#747482');
        ctx.fill();
        ctx.strokeStyle = isLight ? '#ffffff' : '#1a1a1e';
        ctx.lineWidth = n.ring === 3 && !isHovered ? 1.0 : 1.4;
        ctx.stroke();
        ctx.restore();
      }

      ctx.font = '450 10.5px "InterVariable", "DengXian", "PingFang SC", sans-serif';
      ctx.textAlign = 'center';
      ctx.textBaseline = 'middle';

      const placedBoxes = [{x0: cx - 10, y0: cy - 10, x1: cx + 10, y1: cy + 10}];
      const nodeDotBoxes = nodes
        .filter(n => n.ring < 3)
        .map(n => ({node: n, x0: n.x - (n.r + 3), y0: n.y - (n.r + 3), x1: n.x + (n.r + 3), y1: n.y + (n.r + 3)}));

      const labelCandidates = [
        ...nodes.filter(n => n.ring === 1 && !n.dotsOnly && n !== hoveredNode),
        ...nodes.filter(n => n.ring === 2 && !n.dotsOnly && n !== hoveredNode),
      ];

      const maxChars = mode === 'single' || mode === 'empty' ? 10 : 8;
      for (const n of labelCandidates) {
        const rawLabel = String(n.agent.name || n.agent.id || '').trim();
        if (!rawLabel) continue;
        const label = rawLabel.length > maxChars ? `${rawLabel.slice(0, maxChars - 1)}…` : rawLabel;
        const halfW = Math.min(ctx.measureText(label).width * 0.5, w * 0.42);
        const lx = clamp(n.x, halfW + 4, w - halfW - 4);
        const aboveY = clamp(n.y - (n.r + 9), 7.5, h - 7.5);
        const belowY = clamp(n.y + (n.r + 10), 7.5, h - 7.5);
        const preferredY = n.y < cy ? aboveY : belowY;
        const fallbackY = n.y < cy ? belowY : aboveY;

        const makeBox = ly => ({
          x0: lx - halfW - 3,
          y0: ly - 6.5,
          x1: lx + halfW + 3,
          y1: ly + 6.5,
        });
        const collides = box => {
          for (const placed of placedBoxes) {
            if (boxesOverlap(box, placed)) return true;
          }
          for (const dot of nodeDotBoxes) {
            if (dot.node !== n && boxesOverlap(box, dot)) return true;
          }
          return false;
        };

        let chosenY = null;
        let chosenBox = null;
        const box1 = makeBox(preferredY);
        if (!collides(box1)) {
          chosenY = preferredY;
          chosenBox = box1;
        } else if (mode === 'single' || mode === 'empty' || n.ring === 1) {
          const box2 = makeBox(fallbackY);
          if (!collides(box2)) {
            chosenY = fallbackY;
            chosenBox = box2;
          } else if (mode === 'single' || mode === 'empty') {
            chosenY = preferredY;
            chosenBox = box1;
          }
        }

        if (chosenY === null) continue;
        placedBoxes.push(chosenBox);
        ctx.fillStyle = n.agent.placeholder
          ? (isLight ? '#76767f' : 'rgba(237, 237, 241, 0.54)')
          : n.online
            ? (isLight ? '#1c1c21' : '#ededf1')
            : (isLight ? '#63636b' : 'rgba(237, 237, 241, 0.64)');
        ctx.fillText(label, lx, chosenY);
      }

      if (hoveredNode) {
        this._drawTooltip(ctx, hoveredNode, w, h, isLight);
      }

      ctx.restore();
    }

    _drawRingTrack(ctx, cx, cy, rx, ry, strokeStyle, lineWidth, dash) {
      ctx.beginPath();
      ctx.ellipse(cx, cy, rx, ry, 0, 0, Math.PI * 2);
      ctx.strokeStyle = strokeStyle;
      ctx.lineWidth = lineWidth;
      if (dash) ctx.setLineDash(dash);
      ctx.stroke();
      if (dash) ctx.setLineDash([]);
    }

    destroy() {
      this.destroyed = true;
      document.removeEventListener('visibilitychange', this._boundVisibility);
      if (typeof reducedMotion.removeEventListener === 'function' && this._boundReducedMotion) {
        reducedMotion.removeEventListener('change', this._boundReducedMotion);
      }
      if (this.canvas) {
        this.canvas.removeEventListener('pointermove', this._boundPointerMove);
        this.canvas.removeEventListener('pointerleave', this._boundPointerLeave);
      }
      this._clearSchedule();
      if (this._resizeObserver) this._resizeObserver.disconnect();
      if (this._intersectionObserver) this._intersectionObserver.disconnect();
    }
  }

  /* ==========================================================================
   * 2. StarRingCanvas — Sidebar Mini Astrolabe & Hero Focal Star Ring
   * ========================================================================== */
  class StarRingCanvas {
    constructor(canvas, variant = 'mini', opts = {}) {
      this.canvas = canvas;
      this.ctx = canvas.getContext('2d');
      this.variant = variant === 'hero' ? 'hero' : 'mini';
      this.onNodeClick = typeof opts?.onNodeClick === 'function' ? opts.onNodeClick : null;
      this.resolveFormDef = typeof opts?.resolveFormDef === 'function' ? opts.resolveFormDef : null;
      this.formPreset = 'knight';
      this.agents = [];
      this.nodes = [];
      this.localNodeId = '';
      this.angle = 0;
      this.lastTs = 0;
      this.rafId = 0;
      this._hoverRafId = 0;
      this._paceTimer = 0;
      this.pulseAt = 0;
      this._dataPulses = [];
      this._renderedNodes = [];
      this.hoveredNodeId = null;
      this.focusedNodeId = null;
      this._pointer = {x: -999, y: -999, active: false};
      this._cachedRect = null;
      this.destroyed = false;
      this._intersecting = true;
      this._measuredW = 0;
      this._measuredH = 0;
      this._hasMeasured = false;
      this._resizeObserver = null;
      this._intersectionObserver = null;
      this._boundTick = this._tick.bind(this);
      this._boundVisibility = () => this.syncVisibility();
      this._boundReducedMotion = () => this.syncVisibility();
      this._boundPointerMove = this._onPointerMove.bind(this);
      this._boundPointerLeave = this._onPointerLeave.bind(this);
      this._boundClick = this._onClick.bind(this);

      document.addEventListener('visibilitychange', this._boundVisibility);
      if (typeof reducedMotion.addEventListener === 'function') {
        reducedMotion.addEventListener('change', this._boundReducedMotion);
      }
      if (this.canvas) {
        this.canvas.addEventListener('pointermove', this._boundPointerMove, {passive: true});
        this.canvas.addEventListener('pointerleave', this._boundPointerLeave);
        this.canvas.addEventListener('click', this._boundClick);
      }
      if (typeof ResizeObserver === 'function' && this.canvas.parentElement) {
        this._resizeObserver = new ResizeObserver(entries => {
          const entry = entries && entries.length ? entries[entries.length - 1] : null;
          const cr = entry?.contentRect;
          this._cachedRect = null;
          if (cr && (cr.width > 0 || cr.height > 0)) {
            this._syncSize(cr.width, cr.height);
          } else {
            this._syncSize();
          }
          if (this._isVisible() && reducedMotion.matches) this._draw(performance.now(), 0);
        });
        this._resizeObserver.observe(this.canvas.parentElement);
      }
      if (typeof IntersectionObserver === 'function') {
        this._intersectionObserver = new IntersectionObserver(entries => {
          const entry = entries[entries.length - 1];
          this._intersecting = Boolean(entry && entry.isIntersecting);
          const br = entry?.boundingClientRect;
          if (br && br.width > 0 && br.height > 0) {
            this._measuredW = br.width;
            this._measuredH = br.height;
            this._cachedRect = br;
            this._hasMeasured = true;
          }
          this.syncVisibility();
        }, {threshold: 0.01});
        this._intersectionObserver.observe(this.canvas);
      }
      this._syncSize();
      this.syncVisibility();
    }

    _isVisible() {
      if (this.destroyed || document.hidden || window.__avalonWindowVisible === false) return false;
      if (!this.canvas || !this.canvas.isConnected) return false;
      if (this.canvas.hidden || this.canvas.closest('[hidden]')) return false;
      if (this._intersecting === false) return false;
      if (this._hasMeasured) {
        return this._measuredW > 12 && this._measuredH > 12;
      }
      return (this.cssW || 0) > 12 && (this.cssH || 0) > 12;
    }

    _clearSchedule() {
      if (this.rafId) { window.cancelAnimationFrame(this.rafId); this.rafId = 0; }
      if (this._hoverRafId) { window.cancelAnimationFrame(this._hoverRafId); this._hoverRafId = 0; }
      if (this._paceTimer) { window.clearTimeout(this._paceTimer); this._paceTimer = 0; }
    }

    syncVisibility() {
      if (this.destroyed) return;
      if (!this._hasMeasured || this._measuredW <= 12 || this._measuredH <= 12) {
        if (this.canvas?.isConnected && !this.canvas.hidden && !this.canvas.closest('[hidden]') && !document.hidden) {
          this._syncSize();
        }
      }
      if (!this._isVisible()) {
        this._clearSchedule();
        return;
      }
      if (reducedMotion.matches) {
        this._clearSchedule();
        this._draw(performance.now(), 0);
      } else if (!this.rafId && !this._paceTimer) {
        this.lastTs = performance.now();
        this.rafId = window.requestAnimationFrame(this._boundTick);
      }
    }

    setForm(formId) {
      this.formPreset = resolveFormPreset(formId, this.resolveFormDef);
      if (this._isVisible()) this._draw(performance.now(), 0);
    }

    setData(agents, nodes, localNodeId = '') {
      this.agents = Array.isArray(agents) ? agents.slice(0, 24) : [];
      this.nodes = Array.isArray(nodes) ? nodes.slice(0, 12) : [];
      this.localNodeId = String(localNodeId || '');
      if (this._isVisible() && (reducedMotion.matches || this.focusedNodeId || this.hoveredNodeId)) {
        this._draw(performance.now(), 0);
      }
    }

    setFocusedNode(nodeId) {
      const clean = nodeId ? String(nodeId) : null;
      if (this.focusedNodeId === clean) return;
      this.focusedNodeId = clean;
      if (this._isVisible()) this._draw(performance.now(), 0);
    }

    triggerPulse() {
      if (reducedMotion.matches) return;
      this.pulseAt = performance.now();
    }

    triggerNodePulse(nodeId, direction = 'inbound', count = 2) {
      if (reducedMotion.matches) return;
      const now = performance.now();
      const cleanId = String(nodeId || '').trim();
      const total = Math.max(1, Math.min(4, Number(count || 2)));
      for (let i = 0; i < total; i++) {
        this._dataPulses.push({
          nodeId: cleanId,
          direction: direction === 'outbound' ? 'outbound' : 'inbound',
          startedAt: now + i * 110,
          duration: 650,
        });
      }
      if (this._dataPulses.length > 24) {
        this._dataPulses.splice(0, this._dataPulses.length - 24);
      }
      this.pulseAt = now;
    }

    getRenderedNodes() {
      return this._renderedNodes.map(n => ({...n}));
    }

    hitTest(x, y) {
      const hitRadius = this.variant === 'hero' ? 18 : 14;
      let best = null;
      let bestDist = hitRadius;
      for (const item of this._renderedNodes) {
        const dist = Math.hypot(x - item.x, y - item.y);
        if (dist <= bestDist) {
          bestDist = dist;
          best = item;
        }
      }
      return best;
    }

    _coordsFromClient(clientX, clientY) {
      const rect = this._cachedRect || this.canvas.getBoundingClientRect();
      if (!rect || !rect.width || !rect.height) return null;
      this._cachedRect = rect;
      const w = this.cssW || rect.width || 184;
      const h = this.cssH || rect.height || (this.variant === 'hero' ? 184 : 94);
      return {
        x: ((clientX - rect.left) / rect.width) * w,
        y: ((clientY - rect.top) / rect.height) * h,
      };
    }

    _onPointerMove(ev) {
      const pt = this._coordsFromClient(ev.clientX, ev.clientY);
      if (!pt) return;
      this._pointer.x = pt.x;
      this._pointer.y = pt.y;
      this._pointer.active = true;
      const hit = this.hitTest(pt.x, pt.y);
      const nextId = hit ? hit.nodeId : null;
      if (this.canvas) this.canvas.dataset.nodeHover = nextId ? '1' : '0';
      if (nextId !== this.hoveredNodeId) {
        this.hoveredNodeId = nextId;
        if (this._isVisible() && !this._hoverRafId) {
          this._hoverRafId = window.requestAnimationFrame(() => {
            this._hoverRafId = 0;
            if (this._isVisible()) this._draw(performance.now(), 0);
          });
        }
      }
    }

    _onPointerLeave() {
      this._pointer.active = false;
      this._pointer.x = -999;
      this._pointer.y = -999;
      const had = this.hoveredNodeId !== null;
      this.hoveredNodeId = null;
      if (this.canvas) this.canvas.dataset.nodeHover = '0';
      if (had && this._isVisible()) this._draw(performance.now(), 0);
    }

    _onClick(ev) {
      if (!this.onNodeClick) return;
      const pt = this._coordsFromClient(ev.clientX, ev.clientY);
      if (!pt) return;
      const hit = this.hitTest(pt.x, pt.y);
      if (!hit) return;
      if (typeof ev.stopPropagation === 'function') ev.stopPropagation();
      if (typeof ev.preventDefault === 'function') ev.preventDefault();
      this.onNodeClick(hit, this.canvas, this.variant);
    }

    redraw() {
      if (this._isVisible()) this._draw(performance.now(), 0);
    }

    _syncSize(knownW, knownH) {
      let rawW = Number(knownW);
      let rawH = Number(knownH);
      if (!(rawW > 0 && rawH > 0)) {
        const rect = this.canvas.getBoundingClientRect();
        rawW = rect?.width || 0;
        rawH = rect?.height || 0;
        if (rawW > 0 && rawH > 0) this._cachedRect = rect;
      }
      this._measuredW = rawW;
      this._measuredH = rawH;
      this._hasMeasured = true;
      const defW = 184;
      const defH = this.variant === 'hero' ? 184 : 94;
      const cssW = Math.max(80, Math.round(rawW || defW));
      const cssH = Math.max(56, Math.round(rawH || defH));
      const dpr = Math.min(window.devicePixelRatio || 1, 2);
      const tw = Math.round(cssW * dpr);
      const th = Math.round(cssH * dpr);
      if (this.canvas.width !== tw || this.canvas.height !== th) {
        this.canvas.width = tw;
        this.canvas.height = th;
      }
      this.cssW = cssW;
      this.cssH = cssH;
      this.dpr = dpr;
    }

    _tick(ts) {
      this.rafId = 0;
      if (!this._isVisible()) return;
      const dt = Math.min(0.06, Math.max(0.008, (ts - (this.lastTs || ts)) / 1000));
      this.lastTs = ts;
      this._draw(ts, dt);
      if (!reducedMotion.matches) {
        const paceMs = this.variant === 'mini' ? 42 : 28;
        this._paceTimer = window.setTimeout(() => {
          this._paceTimer = 0;
          if (this._isVisible()) this.rafId = window.requestAnimationFrame(this._boundTick);
        }, paceMs);
      }
    }

    _drawHoverCard(ctx, item, w, h, isLight) {
      if (!item) return;
      const title = String(item.label || item.nodeId || '节点').slice(0, 14);
      const tierText = item.isLocal ? '本机中枢' : (item.trustTier === 'owner_self' ? '自有全权' : '外部受控');
      const trText = TRANSPORT_SHORT_LABELS[item.activeTransport] || (item.isLocal ? '本机' : (item.online ? '在线' : '离线'));
      const rttText = item.online && item.rttMs !== null && item.rttMs !== undefined
        ? `${Math.round(item.rttMs)}ms`
        : (item.online ? '在线' : '离线');
      const subLine = `${tierText} · ${trText} · ${rttText}`;

      ctx.save();
      ctx.font = '600 10.5px "InterVariable", "Inter", "Noto Sans CJK SC", sans-serif';
      const w1 = ctx.measureText(title).width;
      ctx.font = '500 9.5px "InterVariable", "Inter", "Noto Sans CJK SC", sans-serif';
      const w2 = ctx.measureText(subLine).width;
      const boxW = Math.min(w - 8, Math.max(88, Math.ceil(Math.max(w1, w2) + 20)));
      const boxH = this.variant === 'hero' ? 34 : 30;
      const bx = clamp(item.x - boxW * 0.5, 4, Math.max(4, w - 4 - boxW));
      let by = item.y - item.r - boxH - 8;
      if (by < 4) by = item.y + item.r + 8;
      by = clamp(by, 4, Math.max(4, h - 4 - boxH));

      traceRoundRect(ctx, bx, by, boxW, boxH, 8);
      ctx.fillStyle = isLight ? 'rgba(255, 255, 255, 0.96)' : 'rgba(18, 20, 28, 0.94)';
      ctx.fill();
      ctx.strokeStyle = item.rttStyle?.color || (isLight ? 'rgba(59, 91, 219, 0.45)' : 'rgba(228, 196, 125, 0.52)');
      ctx.lineWidth = 1;
      ctx.stroke();

      ctx.textAlign = 'left';
      ctx.textBaseline = 'middle';
      ctx.beginPath();
      ctx.arc(bx + 8, by + 10.5, 2.6, 0, Math.PI * 2);
      ctx.fillStyle = item.rttStyle?.color || '#6fd99b';
      ctx.fill();

      ctx.font = '600 10.5px "InterVariable", "Inter", "Noto Sans CJK SC", sans-serif';
      ctx.fillStyle = isLight ? '#181a24' : '#f1f3f8';
      ctx.fillText(title, bx + 14, by + 10.5);

      ctx.font = '500 9.5px "InterVariable", "Inter", "Noto Sans CJK SC", sans-serif';
      ctx.fillStyle = isLight ? '#4f5568' : '#b2b8c9';
      ctx.fillText(subLine, bx + 8, by + (this.variant === 'hero' ? 24 : 21.5));
      ctx.restore();
    }

    _draw(ts, dt) {
      const ctx = this.ctx;
      if (!ctx) return;
      const w = this.cssW || 184;
      const h = this.cssH || (this.variant === 'hero' ? 184 : 94);
      const dpr = this.dpr || 1;
      const isHero = this.variant === 'hero';
      const isLight = document.documentElement.dataset.colorScheme === 'light';
      const pal = STAR_RING_PALETTES[this.formPreset] || STAR_RING_PALETTES.knight;
      const pri = isLight ? pal.lightPrimary : pal.primary;
      const sec = isLight ? pal.lightSecondary : pal.secondary;

      const isReduced = Boolean(reducedMotion.matches);
      const activeFocusId = this.hoveredNodeId || this.focusedNodeId;
      if (!isReduced && !activeFocusId) {
        this.angle += dt * (isHero ? 0.24 : 0.30);
      }
      ctx.save();
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      ctx.clearRect(0, 0, w, h);

      const cx = w * 0.5;
      const cy = h * 0.5;
      const maxR = Math.min(w, h) * 0.44;
      const outerR = Math.max(20, maxR);
      const midR = outerR * (isHero ? 0.72 : 0.68);
      const innerR = outerR * (isHero ? 0.43 : 0.40);

      if (isHero) {
        const scrim = ctx.createRadialGradient(cx, cy, outerR * 0.12, cx, cy, outerR * 1.24);
        if (isLight) {
          scrim.addColorStop(0, 'rgba(248, 250, 255, 0.72)');
          scrim.addColorStop(0.68, 'rgba(244, 246, 252, 0.38)');
          scrim.addColorStop(1, 'rgba(244, 246, 252, 0)');
        } else {
          scrim.addColorStop(0, 'rgba(10, 12, 18, 0.62)');
          scrim.addColorStop(0.68, 'rgba(12, 14, 22, 0.34)');
          scrim.addColorStop(1, 'rgba(12, 14, 22, 0)');
        }
        ctx.fillStyle = scrim;
        ctx.beginPath();
        ctx.arc(cx, cy, outerR * 1.24, 0, Math.PI * 2);
        ctx.fill();
      }

      const breath = isReduced ? 0.5 : (0.5 + 0.5 * Math.sin(ts * 0.0022));
      const aura = ctx.createRadialGradient(cx, cy, 2, cx, cy, outerR * 1.12);
      aura.addColorStop(0, isLight ? `rgba(${pal.secRgb}, ${0.14 + breath * 0.05})` : `rgba(${pal.glow}, ${0.22 + breath * 0.07})`);
      aura.addColorStop(0.45, isLight ? `rgba(${pal.glow}, 0.07)` : `rgba(${pal.secRgb}, 0.09)`);
      aura.addColorStop(1, 'rgba(0,0,0,0)');
      ctx.fillStyle = aura;
      ctx.beginPath();
      ctx.arc(cx, cy, outerR * 1.12, 0, Math.PI * 2);
      ctx.fill();

      ctx.save();
      if (activeFocusId) ctx.globalAlpha = 0.45;
      ctx.translate(cx, cy);
      ctx.rotate(this.angle * 0.25);
      ctx.beginPath();
      ctx.arc(0, 0, outerR, 0, Math.PI * 2);
      ctx.strokeStyle = isLight ? 'rgba(42, 56, 92, 0.22)' : `rgba(${pal.glow}, 0.34)`;
      ctx.lineWidth = isHero ? 1.25 : 1.05;
      ctx.stroke();

      const tickCount = isHero ? 48 : 24;
      for (let i = 0; i < tickCount; i++) {
        const a = (i / tickCount) * Math.PI * 2;
        const major = i % (isHero ? 12 : 6) === 0;
        const r0 = outerR - (major ? (isHero ? 6.5 : 4.2) : (isHero ? 3.2 : 2.1));
        ctx.beginPath();
        ctx.moveTo(Math.cos(a) * r0, Math.sin(a) * r0);
        ctx.lineTo(Math.cos(a) * outerR, Math.sin(a) * outerR);
        ctx.strokeStyle = major
          ? (isLight ? pri : `rgba(${pal.glow}, 0.72)`)
          : (isLight ? 'rgba(42, 56, 92, 0.16)' : `rgba(${pal.secRgb}, 0.24)`);
        ctx.lineWidth = major ? 1.3 : 0.75;
        ctx.stroke();
      }
      ctx.restore();

      ctx.save();
      if (activeFocusId) ctx.globalAlpha = 0.45;
      ctx.translate(cx, cy);
      ctx.rotate(-this.angle * 0.42);
      ctx.beginPath();
      ctx.arc(0, 0, midR, 0, Math.PI * 2);
      ctx.setLineDash(isHero ? [5, 5] : [3, 4]);
      ctx.strokeStyle = isLight ? 'rgba(59, 91, 219, 0.26)' : `rgba(${pal.secRgb}, 0.36)`;
      ctx.lineWidth = 1.0;
      ctx.stroke();
      ctx.setLineDash([]);

      ctx.beginPath();
      ctx.arc(0, 0, outerR, -0.35, 0.75);
      ctx.strokeStyle = pri;
      ctx.lineWidth = isHero ? 2.0 : 1.5;
      ctx.lineCap = 'round';
      ctx.stroke();
      ctx.restore();

      ctx.save();
      if (activeFocusId) ctx.globalAlpha = 0.40;
      ctx.beginPath();
      ctx.arc(cx, cy, innerR, 0, Math.PI * 2);
      ctx.strokeStyle = isLight ? 'rgba(42, 56, 92, 0.14)' : 'rgba(232, 238, 252, 0.16)';
      ctx.lineWidth = 0.85;
      ctx.stroke();
      ctx.restore();

      if (isHero) {
        ctx.save();
        if (activeFocusId) ctx.globalAlpha = 0.38;
        ctx.translate(cx, cy);
        ctx.rotate(-0.34 + Math.sin(this.angle * 0.3) * 0.04);
        ctx.scale(1, 0.34);
        ctx.beginPath();
        ctx.arc(0, 0, outerR * 1.08, 0, Math.PI * 2);
        ctx.strokeStyle = isLight ? 'rgba(150, 112, 40, 0.24)' : `rgba(${pal.glow}, 0.28)`;
        ctx.lineWidth = 1.1;
        ctx.stroke();
        ctx.restore();
      }

      const peerList = this.nodes.length > 0
        ? this.nodes
        : [{node_id: this.localNodeId || 'local', display_name: '本机中枢', is_local: true, online: true, trust_tier: 'owner_self', active_transport: 'lan_direct'}];

      const rendered = [];
      for (let i = 0; i < peerList.length; i++) {
        const nd = peerList[i];
        const online = Boolean(nd.online || nd.is_local || nd.status === 'online');
        const isLocal = Boolean(nd.is_local || (this.localNodeId && nd.node_id === this.localNodeId) || nd.role === 'hub');
        const nodeId = String(nd.node_id || (isLocal ? 'local' : `peer-${i}`));
        const trustTier = normalizeNodeTrustTier(nd.trust_tier, isLocal);
        const rttInfo = extractNodeRttMs(nd);
        const rttStyle = resolveRttStyle(rttInfo.rttMs, online, isLight);
        const a = -Math.PI * 0.5 + (i / Math.max(1, peerList.length)) * Math.PI * 2 + this.angle * 0.45;
        const nx = cx + Math.cos(a) * midR;
        const ny = cy + Math.sin(a) * midR;
        const sz = isHero ? (isLocal ? 4.8 : 4.3) : (isLocal ? 3.5 : 3.1);
        rendered.push({
          node: nd,
          nodeId,
          label: String(nd.display_name || nd.form_name || nodeId),
          x: nx,
          y: ny,
          r: sz,
          isLocal,
          online,
          trustTier,
          rttMs: rttInfo.rttMs,
          rttInferred: rttInfo.inferred,
          rttStyle,
          activeTransport: String(nd.active_transport || nd.transport || '').trim(),
        });
      }
      this._renderedNodes = rendered;

      const focusedItem = activeFocusId
        ? rendered.find(item => item.nodeId === activeFocusId) || null
        : null;
      const isolating = Boolean(focusedItem);

      for (let i = 0; i < rendered.length; i++) {
        const item = rendered[i];
        const isFocused = item === focusedItem;
        const isOwnerTrust = item.trustTier === 'owner_self';

        ctx.save();
        if (isolating && !isFocused) ctx.globalAlpha = 0.30;
        ctx.beginPath();
        ctx.moveTo(cx, cy);
        ctx.lineTo(item.x, item.y);
        if (item.rttStyle.dashed || (!item.isLocal && !isOwnerTrust)) {
          ctx.setLineDash([3.5, 3]);
        }
        ctx.strokeStyle = isFocused
          ? item.rttStyle.color
          : `rgba(${item.rttStyle.rgb}, ${item.online ? (isLight ? 0.52 : 0.58) : 0.32})`;
        ctx.lineWidth = isFocused ? (isHero ? 2.1 : 1.7) : (isHero ? 1.2 : 0.95);
        ctx.stroke();
        ctx.restore();

        if (item.online && !isReduced && item.rttStyle.pulseSpeed > 0 && (!isolating || isFocused)) {
          const prog = ((ts * 0.00034 * item.rttStyle.pulseSpeed + i * 0.37) % 1 + 1) % 1;
          const px = item.x + (cx - item.x) * prog;
          const py = item.y + (cy - item.y) * prog;
          ctx.save();
          ctx.beginPath();
          ctx.arc(px, py, isHero ? 2.1 : 1.6, 0, Math.PI * 2);
          ctx.fillStyle = item.rttStyle.color;
          ctx.globalAlpha = (isFocused ? 0.95 : 0.72) * Math.sin(prog * Math.PI);
          ctx.fill();
          ctx.restore();
        }

        ctx.save();
        if (isolating && !isFocused) ctx.globalAlpha = 0.34;
        if (item.online || isFocused) {
          const hr = (isHero ? (isFocused ? 9.5 : 7.5) : (isFocused ? 6.8 : 5.2))
            + (isReduced ? 0 : Math.sin(ts * 0.0038 + i * 1.7) * 1.4);
          ctx.beginPath();
          ctx.arc(item.x, item.y, hr, 0, Math.PI * 2);
          ctx.fillStyle = `rgba(${item.rttStyle.rgb}, ${isFocused ? 0.32 : 0.22})`;
          ctx.fill();
        }

        if (isFocused) {
          ctx.beginPath();
          ctx.arc(item.x, item.y, item.r + 4.2, 0, Math.PI * 2);
          ctx.strokeStyle = item.rttStyle.color;
          ctx.lineWidth = 1.4;
          ctx.stroke();
        }

        const sz = isFocused ? item.r + 1.1 : item.r;
        ctx.beginPath();
        ctx.moveTo(item.x, item.y - sz);
        ctx.lineTo(item.x + sz, item.y);
        ctx.lineTo(item.x, item.y + sz);
        ctx.lineTo(item.x - sz, item.y);
        ctx.closePath();
        ctx.fillStyle = item.online
          ? (item.isLocal ? pri : item.rttStyle.color)
          : (isLight ? '#98a0b2' : '#6f778a');
        ctx.fill();
        ctx.restore();
      }

      if (!isReduced && this._dataPulses.length > 0) {
        const alive = [];
        for (const p of this._dataPulses) {
          const age = (ts - p.startedAt) / p.duration;
          if (age >= 1) continue;
          alive.push(p);
          if (age < 0) continue;
          const target = rendered.find(item => !p.nodeId || item.nodeId === p.nodeId) || rendered[0];
          if (!target) continue;
          const frac = p.direction === 'outbound' ? age : (1 - age);
          const px = cx + (target.x - cx) * frac;
          const py = cy + (target.y - cy) * frac;
          ctx.save();
          ctx.beginPath();
          ctx.arc(px, py, isHero ? 3.2 : 2.3, 0, Math.PI * 2);
          ctx.fillStyle = target.rttStyle.color;
          ctx.globalAlpha = Math.sin(age * Math.PI);
          ctx.fill();
          ctx.restore();
        }
        this._dataPulses = alive;
      }

      const agList = this.agents.length > 0 ? this.agents.slice(0, isHero ? 14 : 8) : [];
      ctx.save();
      if (isolating) ctx.globalAlpha = 0.34;
      for (let i = 0; i < agList.length; i++) {
        const ag = agList[i];
        const online = Boolean(ag.recent);
        const a = (i / agList.length) * Math.PI * 2 - this.angle * 0.72 + 0.4;
        const ax = cx + Math.cos(a) * innerR;
        const ay = cy + Math.sin(a) * innerR;
        const r = isHero ? (online ? 2.8 : 2.0) : (online ? 2.2 : 1.6);
        if (online) {
          ctx.beginPath();
          ctx.arc(ax, ay, r + 2.4, 0, Math.PI * 2);
          ctx.fillStyle = isLight ? `rgba(${pal.secRgb}, 0.22)` : `rgba(${pal.secRgb}, 0.30)`;
          ctx.fill();
        }
        ctx.beginPath();
        ctx.arc(ax, ay, r, 0, Math.PI * 2);
        ctx.fillStyle = online ? sec : (isLight ? 'rgba(120, 130, 152, 0.45)' : 'rgba(176, 188, 214, 0.40)');
        ctx.fill();
      }
      ctx.restore();

      const starS = isHero ? 9.5 : 6.2;
      const starIn = starS * 0.32;
      ctx.beginPath();
      ctx.moveTo(cx, cy - starS);
      ctx.lineTo(cx + starIn, cy - starIn);
      ctx.lineTo(cx + starS, cy);
      ctx.lineTo(cx + starIn, cy + starIn);
      ctx.lineTo(cx, cy + starS);
      ctx.lineTo(cx - starIn, cy + starIn);
      ctx.lineTo(cx - starS, cy);
      ctx.lineTo(cx - starIn, cy - starIn);
      ctx.closePath();
      ctx.fillStyle = pri;
      ctx.fill();

      if (this.pulseAt > 0 && !isReduced) {
        const age = (ts - this.pulseAt) / 950;
        if (age >= 0 && age < 1) {
          const pr = innerR * 0.5 + age * (outerR * 0.9);
          ctx.beginPath();
          ctx.arc(cx, cy, pr, 0, Math.PI * 2);
          ctx.strokeStyle = isLight
            ? `rgba(${pal.secRgb}, ${(1 - age) * 0.45})`
            : `rgba(${pal.glow}, ${(1 - age) * 0.62})`;
          ctx.lineWidth = 1.6 * (1 - age * 0.5);
          ctx.stroke();
        }
      }

      if (focusedItem) {
        this._drawHoverCard(ctx, focusedItem, w, h, isLight);
      }

      ctx.restore();
    }

    destroy() {
      this.destroyed = true;
      document.removeEventListener('visibilitychange', this._boundVisibility);
      if (typeof reducedMotion.removeEventListener === 'function') {
        reducedMotion.removeEventListener('change', this._boundReducedMotion);
      }
      if (this.canvas) {
        this.canvas.removeEventListener('pointermove', this._boundPointerMove);
        this.canvas.removeEventListener('pointerleave', this._boundPointerLeave);
        this.canvas.removeEventListener('click', this._boundClick);
      }
      this._clearSchedule();
      if (this._resizeObserver) this._resizeObserver.disconnect();
      if (this._intersectionObserver) this._intersectionObserver.disconnect();
    }
  }

  /* ==========================================================================
   * 3. Interactive Star-Ring Controller & Node Action Popover
   * ========================================================================== */
  function createController(hooks = {}) {
    let sidebarStarRing = null;
    let heroStarRing = null;
    let activeNodePopover = null;
    let activeNodePopoverNodeId = '';
    let activeNodePopoverReturnEl = null;
    let nodePopoverDiagBusy = false;
    let nodePopoverGlobalBound = false;

    const getNodes = () => (typeof hooks.getNodes === 'function' ? (hooks.getNodes() || []) : []);
    const getLocalNodeId = () => (typeof hooks.getLocalNodeId === 'function' ? String(hooks.getLocalNodeId() || '') : '');
    const getCurrentFormId = () => (typeof hooks.getCurrentFormId === 'function' ? String(hooks.getCurrentFormId() || 'knight') : 'knight');
    const getFormDef = id => (typeof hooks.getFormDef === 'function' ? hooks.getFormDef(id) : {id: 'knight', visualPreset: 'knight', name: '圣光骑士'});
    const getAllAgents = () => (typeof hooks.getAllAgents === 'function' ? (hooks.getAllAgents() || []) : []);
    const getOrbitCanvas = () => (typeof hooks.getOrbitCanvas === 'function' ? hooks.getOrbitCanvas() : null);
    const isStandaloneOverlay = () => (typeof hooks.isStandaloneOverlay === 'function' ? Boolean(hooks.isStandaloneOverlay()) : false);

    function triggerNodePulse(nodeId = '', direction = 'inbound', count = 2, {notifyMascot = true} = {}) {
      if (isStandaloneOverlay() || reducedMotion.matches) return;
      if (sidebarStarRing?.triggerNodePulse) sidebarStarRing.triggerNodePulse(nodeId, direction, count);
      if (heroStarRing?.triggerNodePulse) heroStarRing.triggerNodePulse(nodeId, direction, count);
      const orbit = getOrbitCanvas();
      if (orbit?.triggerNodePulse) orbit.triggerNodePulse(nodeId, direction, count);
      if (notifyMascot) {
        window.avalonComposerMascot?.triggerSyncPulse?.({nodeId, direction});
      }
    }

    function resolveFederatedNodeRecord(nodeIdOrObj) {
      if (nodeIdOrObj && typeof nodeIdOrObj === 'object' && nodeIdOrObj.node) {
        return nodeIdOrObj;
      }
      const cleanId = typeof nodeIdOrObj === 'string'
        ? nodeIdOrObj.trim()
        : String(nodeIdOrObj?.nodeId || nodeIdOrObj?.node_id || '').trim();
      const nodes = getNodes();
      const localNodeId = getLocalNodeId();
      const found = nodes.find(n => n && String(n.node_id || '') === cleanId)
        || (cleanId === 'local' ? nodes.find(n => n && (n.is_local || n.role === 'hub')) : null)
        || (typeof nodeIdOrObj === 'object' ? nodeIdOrObj : null);
      const nd = found || {
        node_id: cleanId || localNodeId || 'local',
        display_name: cleanId && cleanId !== 'local' ? cleanId : '本机中枢',
        is_local: !cleanId || cleanId === 'local' || cleanId === localNodeId,
        online: true,
        status: 'online',
        trust_tier: 'owner_self',
        active_transport: 'lan_direct',
      };
      const isLocal = Boolean(nd.is_local || nd.role === 'hub' || !nd.node_id || nd.node_id === 'local' || (localNodeId && nd.node_id === localNodeId));
      const online = Boolean(nd.online || isLocal || nd.status === 'online');
      const trustTier = normalizeNodeTrustTier(nd.trust_tier, isLocal);
      const rttInfo = extractNodeRttMs(nd);
      const isLight = document.documentElement.dataset.colorScheme === 'light';
      return {
        node: nd,
        nodeId: String(nd.node_id || (isLocal ? (localNodeId || 'local') : cleanId || 'peer')),
        label: String(nd.display_name || nd.form_name || nd.node_id || '本机中枢'),
        isLocal,
        online,
        trustTier,
        rttMs: rttInfo.rttMs,
        rttInferred: rttInfo.inferred,
        rttStyle: resolveRttStyle(rttInfo.rttMs, online, isLight),
        activeTransport: String(nd.active_transport || nd.transport || '').trim(),
      };
    }

    function applyDiagnosticsPeers(detail = {}) {
      const nodes = getNodes();
      if (!Array.isArray(nodes) || !nodes.length) return false;
      const peers = Array.isArray(detail?.peers) ? detail.peers : [];
      const singleId = String(detail?.nodeId || detail?.node_id || '').trim();
      const updates = peers.length
        ? peers
        : (singleId ? [{
          node_id: singleId,
          ewma_rtt_ms: detail.ewma_rtt_ms ?? detail.rtt_ms ?? detail.latency_ms,
          route_kind: detail.route_kind || detail.active_transport || '',
        }] : []);
      if (!updates.length) return false;

      let changed = false;
      for (const p of updates) {
        if (!p || !p.node_id) continue;
        const target = nodes.find(n => n && n.node_id === p.node_id);
        if (!target) continue;
        const rawRtt = p.ewma_rtt_ms ?? p.rtt_ms ?? p.latency_ms;
        if (rawRtt !== undefined && rawRtt !== null && Number.isFinite(Number(rawRtt))) {
          target.ewma_rtt_ms = Math.round(Number(rawRtt));
          changed = true;
        }
        const rawRoute = p.route_kind || p.active_transport || '';
        if (rawRoute) {
          target.active_transport = String(rawRoute);
          changed = true;
        }
      }
      if (changed) {
        syncStarRingWidgets(getAllAgents());
        refreshOpenPopoverRtt();
      }
      return changed;
    }

    function refreshOpenPopoverRtt() {
      if (!activeNodePopover || activeNodePopover.hidden || !activeNodePopoverNodeId) return;
      const updated = resolveFederatedNodeRecord(activeNodePopoverNodeId);
      activeNodePopover.dataset.rttTier = updated.rttStyle.tier;
      const dot = activeNodePopover.querySelector('.sr-pop-dot');
      if (dot) dot.dataset.rttTier = updated.rttStyle.tier;
      const rttChip = activeNodePopover.querySelector('.sr-pop-chip.is-rtt');
      if (rttChip) {
        const trLabel = TRANSPORT_SHORT_LABELS[updated.activeTransport] || (updated.isLocal ? '本机直连' : (updated.online ? '已连接' : '离线'));
        rttChip.textContent = updated.online && updated.rttMs !== null
          ? `${trLabel} · ${updated.rttMs}ms${updated.rttInferred ? ' 估' : ''}`
          : `${trLabel} · ${updated.rttStyle.label}`;
        rttChip.dataset.rttTier = updated.rttStyle.tier;
      }
    }

    function closeNodePopover(restoreFocus = false) {
      if (activeNodePopover) {
        activeNodePopover.hidden = true;
        activeNodePopover.replaceChildren();
        activeNodePopover.remove();
        activeNodePopover = null;
      }
      activeNodePopoverNodeId = '';
      nodePopoverDiagBusy = false;
      if (sidebarStarRing?.setFocusedNode) sidebarStarRing.setFocusedNode(null);
      if (heroStarRing?.setFocusedNode) heroStarRing.setFocusedNode(null);
      if (restoreFocus && activeNodePopoverReturnEl && typeof activeNodePopoverReturnEl.focus === 'function') {
        try { activeNodePopoverReturnEl.focus(); } catch { /* ignore */ }
      }
      activeNodePopoverReturnEl = null;
    }

    function bindGlobalListeners() {
      if (nodePopoverGlobalBound) return;
      nodePopoverGlobalBound = true;
      document.addEventListener('pointerdown', ev => {
        if (!activeNodePopover || activeNodePopover.hidden) return;
        const target = ev.target instanceof Element ? ev.target : null;
        if (!target) return;
        if (activeNodePopover.contains(target)) return;
        if (target.closest?.('#hero-star-ring-canvas, #sidebar-star-ring-canvas, #sanctuary-orbit-canvas, .sr-a11y-node-btn')) {
          return;
        }
        closeNodePopover(false);
      });
      document.addEventListener('keydown', ev => {
        if (ev.key === 'Escape' && activeNodePopover && !activeNodePopover.hidden) {
          ev.preventDefault();
          closeNodePopover(true);
        }
      });
      window.addEventListener('avalon:sync-pulse', ev => {
        const detail = ev?.detail || {};
        triggerNodePulse(detail.nodeId || '', detail.direction || 'inbound', detail.count || 2, {notifyMascot: false});
      });
      window.addEventListener('avalon:diagnostics-result', ev => {
        applyDiagnosticsPeers(ev?.detail || {});
      });
    }

    async function runNodePopoverDiagnostics(info, statusNode, btnEl) {
      if (nodePopoverDiagBusy) return;
      nodePopoverDiagBusy = true;
      if (btnEl) btnEl.disabled = true;
      if (statusNode) {
        statusNode.hidden = false;
        statusNode.dataset.tone = 'info';
        statusNode.textContent = '正在执行链路诊断探针…';
      }
      triggerNodePulse(info.nodeId, 'outbound', 3);

      // Register one-shot listener BEFORE dispatching cancelable event so sync or async
      // results from app.js/avalonMeshOps are captured without duplicating network requests.
      let externalHandled = false;
      let externalResult = null;
      let resolveExternal = null;
      let externalTimer = null;
      const onExternalResult = ev => {
        externalResult = ev?.detail || {};
        if (externalTimer) {
          clearTimeout(externalTimer);
          externalTimer = null;
        }
        window.removeEventListener('avalon:diagnostics-result', onExternalResult);
        if (resolveExternal) {
          const fn = resolveExternal;
          resolveExternal = null;
          fn(externalResult);
        }
      };
      window.addEventListener('avalon:diagnostics-result', onExternalResult);

      const diagEv = dispatchStageEvent(
        'avalon:run-diagnostics',
        {nodeId: info.nodeId, isLocal: info.isLocal},
        {cancelable: true},
      );
      externalHandled = Boolean(diagEv?.defaultPrevented);
      if (!externalHandled) {
        window.removeEventListener('avalon:diagnostics-result', onExternalResult);
      }

      try {
        let summary = '';
        let measuredRtt = null;
        let routeKind = info.activeTransport || '';

        const consumeDiagnosticsPayload = data => {
          if (!data || typeof data !== 'object') return;
          const peers = Array.isArray(data.peers) ? data.peers : [];
          const peer = peers.find(p => p && p.node_id === info.nodeId);
          if (peer && Number.isFinite(Number(peer.ewma_rtt_ms ?? peer.rtt_ms ?? peer.latency_ms))) {
            measuredRtt = Math.round(Number(peer.ewma_rtt_ms ?? peer.rtt_ms ?? peer.latency_ms));
          } else if (String(data.nodeId || data.node_id || '') === info.nodeId
              && Number.isFinite(Number(data.ewma_rtt_ms ?? data.rtt_ms ?? data.latency_ms))) {
            measuredRtt = Math.round(Number(data.ewma_rtt_ms ?? data.rtt_ms ?? data.latency_ms));
          }
          if (peer?.route_kind || peer?.active_transport) {
            routeKind = String(peer.route_kind || peer.active_transport);
          } else if (String(data.nodeId || data.node_id || '') === info.nodeId && (data.route_kind || data.active_transport)) {
            routeKind = String(data.route_kind || data.active_transport);
          }
          if (data.summary_zh) summary = String(data.summary_zh).trim();
          applyDiagnosticsPeers(data);
        };

        if (externalHandled) {
          const data = externalResult !== null
            ? externalResult
            : await new Promise(resolve => {
              resolveExternal = resolve;
              externalTimer = setTimeout(() => {
                externalTimer = null;
                window.removeEventListener('avalon:diagnostics-result', onExternalResult);
                if (resolveExternal) {
                  const fn = resolveExternal;
                  resolveExternal = null;
                  fn(null);
                }
              }, 8000);
            });
          if (!data) {
            if (statusNode) {
              statusNode.dataset.tone = 'warn';
              statusNode.textContent = '诊断响应超时，请稍后重试或打开诊断面板';
            }
            return;
          }
          consumeDiagnosticsPayload(data);
        } else {
          if (typeof fetch === 'function') {
            const res = await fetch('/api/nodes/diagnostics', {credentials: 'same-origin', cache: 'no-store'});
            if (res && res.ok) {
              const data = await res.json();
              consumeDiagnosticsPayload(data);
              dispatchStageEvent('avalon:diagnostics-result', data || {});
            }
          }

          if (measuredRtt === null && !info.isLocal && typeof window.avalonPairing?.pingNode === 'function') {
            const ping = await window.avalonPairing.pingNode(info.nodeId);
            if (ping && Number.isFinite(Number(ping.rtt_ms ?? ping.latency_ms ?? ping.ewma_rtt_ms))) {
              measuredRtt = Math.round(Number(ping.rtt_ms ?? ping.latency_ms ?? ping.ewma_rtt_ms));
            }
            if (ping?.active_transport || ping?.route_kind) {
              routeKind = String(ping.active_transport || ping.route_kind);
            }
          }
        }

        if (measuredRtt !== null) {
          applyDiagnosticsPeers({nodeId: info.nodeId, ewma_rtt_ms: measuredRtt, route_kind: routeKind});
        }

        triggerNodePulse(info.nodeId, 'inbound', 2);
        if (statusNode) {
          const trLabel = TRANSPORT_SHORT_LABELS[routeKind] || (info.isLocal ? '本机回环' : '星环链路');
          const rttLabel = measuredRtt !== null ? `${measuredRtt}ms` : (info.rttMs !== null ? `${info.rttMs}ms` : '已连通');
          statusNode.dataset.tone = measuredRtt !== null && measuredRtt > 150 ? 'warn' : 'ok';
          statusNode.textContent = summary
            ? `${trLabel} · ${rttLabel} — ${summary}`
            : `${trLabel} · ${rttLabel} · 链路状态正常`;
        }
      } catch {
        if (statusNode) {
          statusNode.dataset.tone = 'warn';
          statusNode.textContent = '链路诊断暂不可用，请检查本地中继或打开诊断面板';
        }
      } finally {
        if (externalTimer) {
          clearTimeout(externalTimer);
          externalTimer = null;
        }
        window.removeEventListener('avalon:diagnostics-result', onExternalResult);
        nodePopoverDiagBusy = false;
        if (btnEl) btnEl.disabled = false;
      }
    }

    function openNodePopover(nodeInfo, anchorEl = null, sourceVariant = 'hero') {
      bindGlobalListeners();
      const info = resolveFederatedNodeRecord(nodeInfo);
      if (activeNodePopover && activeNodePopoverNodeId === info.nodeId && !activeNodePopover.hidden) {
        closeNodePopover(false);
        return null;
      }
      closeNodePopover(false);
      activeNodePopoverNodeId = info.nodeId;
      activeNodePopoverReturnEl = anchorEl || document.activeElement || null;

      if (sidebarStarRing?.setFocusedNode) sidebarStarRing.setFocusedNode(info.nodeId);
      if (heroStarRing?.setFocusedNode) heroStarRing.setFocusedNode(info.nodeId);

      const pop = el('div', '', `sr-node-popover is-anchor-${sourceVariant}`);
      pop.id = 'star-ring-node-popover';
      pop.setAttribute('role', 'dialog');
      pop.setAttribute('aria-modal', 'false');
      pop.setAttribute('aria-label', `联邦节点操作：${info.label}`);
      pop.dataset.nodeId = info.nodeId;
      pop.dataset.rttTier = info.rttStyle.tier;
      pop.dataset.trustTier = info.trustTier;

      const head = el('div', '', 'sr-pop-head');
      const titleBox = el('div', '', 'sr-pop-title-box');
      const dot = el('span', '', 'sr-pop-dot');
      dot.dataset.rttTier = info.rttStyle.tier;
      dot.setAttribute('aria-hidden', 'true');
      const title = el('strong', info.label, 'sr-pop-title');
      titleBox.append(dot, title);

      const closeBtn = el('button', '×', 'sr-pop-close');
      closeBtn.type = 'button';
      closeBtn.setAttribute('aria-label', '关闭节点操作卡');
      closeBtn.addEventListener('click', ev => {
        ev.stopPropagation();
        closeNodePopover(true);
      });
      head.append(titleBox, closeBtn);

      const metaRow = el('div', '', 'sr-pop-meta');
      const tierMeta = TRUST_TIER_META[info.trustTier] || TRUST_TIER_META.external_peer;
      const tierChip = el('span', info.isLocal ? '本机中枢' : tierMeta.shortLabel, `sr-pop-chip is-trust-${info.trustTier}`);
      const trLabel = TRANSPORT_SHORT_LABELS[info.activeTransport] || (info.isLocal ? '本机直连' : (info.online ? '已连接' : '离线'));
      const rttText = info.online && info.rttMs !== null
        ? `${trLabel} · ${info.rttMs}ms${info.rttInferred ? ' 估' : ''}`
        : `${trLabel} · ${info.rttStyle.label}`;
      const rttChip = el('span', rttText, 'sr-pop-chip is-rtt');
      rttChip.dataset.rttTier = info.rttStyle.tier;
      const agentCount = Number(info.node?.local_agent_count ?? (info.isLocal ? getAllAgents().filter(a => !a.isRemote).length : 0));
      const agentChip = el('span', `${agentCount} Agent`, 'sr-pop-chip is-agents');
      metaRow.append(tierChip, rttChip, agentChip);

      const diagOut = el('p', '', 'sr-pop-diag-status');
      diagOut.setAttribute('role', 'status');
      diagOut.hidden = true;

      const actions = el('div', '', 'sr-pop-actions');

      // Action 1: Switch cross-machine conversation target
      const chatLabel = info.isLocal
        ? '打开本机统筹对话'
        : (info.trustTier === 'external_peer' ? '查看外部节点（受控只读）' : '切换跨机对话目标');
      const chatBtn = el('button', chatLabel, 'primary sr-pop-btn');
      chatBtn.type = 'button';
      chatBtn.dataset.srAction = 'chat';
      chatBtn.addEventListener('click', ev => {
        ev.stopPropagation();
        const targetKey = info.isLocal ? 'local' : info.nodeId;
        if (typeof hooks.onSelectNodeTarget === 'function') {
          hooks.onSelectNodeTarget(targetKey, info);
        }
        triggerNodePulse(info.nodeId, 'outbound', 2);
        dispatchStageEvent('avalon:select-node-target', {
          nodeId: targetKey,
          displayName: info.label,
          rawNodeId: info.nodeId,
          trustTier: info.trustTier,
          isLocal: info.isLocal,
        });
        closeNodePopover(false);
      });

      // Action 2: Trigger link diagnostics
      const diagBtn = el('button', '触发链路诊断', 'quiet sr-pop-btn');
      diagBtn.type = 'button';
      diagBtn.dataset.srAction = 'diagnose';
      diagBtn.addEventListener('click', ev => {
        ev.stopPropagation();
        runNodePopoverDiagnostics(info, diagOut, diagBtn);
      });

      // Action 3: Jump to trust-tier configuration
      const trustBtn = el('button', '信任域配置', 'quiet sr-pop-btn');
      trustBtn.type = 'button';
      trustBtn.dataset.srAction = 'trust';
      trustBtn.addEventListener('click', ev => {
        ev.stopPropagation();
        closeNodePopover(false);
        const trustEv = dispatchStageEvent('avalon:open-trust-config', {
          focusNodeId: info.nodeId,
          nodeId: info.nodeId,
          trustTier: info.trustTier,
          isLocal: info.isLocal,
        }, {cancelable: true});
        if (!trustEv?.defaultPrevented) {
          if (typeof window.avalonPairing?.open === 'function') {
            window.avalonPairing.open({focusNodeId: info.nodeId});
          } else if (typeof hooks.onNavigate === 'function') {
            hooks.onNavigate('grants');
          }
        }
      });

      actions.append(chatBtn, diagBtn, trustBtn);
      pop.append(head, metaRow, diagOut, actions);

      const mountHost = sourceVariant === 'hero'
        ? (document.getElementById('hero-star-ring') || document.body)
        : sourceVariant === 'orbit'
          ? (document.getElementById('sanctuary-orbit-canvas')?.parentElement || document.getElementById('sanctuary-stage') || document.body)
          : (document.body || document.getElementById('sidebar-star-ring')?.parentElement);
      if (mountHost) {
        mountHost.append(pop);
      }
      activeNodePopover = pop;
      window.AvalonMotion?.animate?.(
        pop,
        [
          {opacity: 0, transform: 'translateY(6px) scale(0.96)'},
          {opacity: 1, transform: 'translateY(0px) scale(1)'},
        ],
        'popover',
      );
      if (typeof chatBtn.focus === 'function') {
        chatBtn.focus();
      }
      return pop;
    }

    function syncHeroA11yNodes(nodes) {
      const heroCard = document.getElementById('hero-star-ring');
      if (!heroCard) return;
      let bar = document.getElementById('hero-star-ring-nodes');
      const localNodeId = getLocalNodeId();
      const list = Array.isArray(nodes) && nodes.length > 0
        ? nodes
        : [{node_id: localNodeId || 'local', display_name: '本机中枢', is_local: true, online: true, trust_tier: 'owner_self', active_transport: 'lan_direct'}];
      const sig = list.map(n => `${n.node_id || ''}:${n.status || ''}:${n.ewma_rtt_ms ?? n.rtt_ms ?? ''}:${n.trust_tier || ''}`).join('|');
      if (bar && bar.dataset.nodesSig === sig) return;
      if (!bar) {
        bar = el('div', '', 'sr-a11y-nodes');
        bar.id = 'hero-star-ring-nodes';
        bar.setAttribute('role', 'group');
        bar.setAttribute('aria-label', '星环联邦节点快捷访问');
        heroCard.append(bar);
      }
      bar.dataset.nodesSig = sig;
      const isLight = document.documentElement.dataset.colorScheme === 'light';
      const buttons = list.slice(0, 6).map(nd => {
        const info = resolveFederatedNodeRecord(nd);
        const btn = el('button', '', 'sr-a11y-node-btn');
        btn.type = 'button';
        btn.dataset.nodeId = info.nodeId;
        btn.dataset.rttTier = resolveRttStyle(info.rttMs, info.online, isLight).tier;
        btn.dataset.trustTier = info.trustTier;
        const dot = el('span', '', 'sr-a11y-node-dot');
        dot.setAttribute('aria-hidden', 'true');
        const rttSuffix = info.online && info.rttMs !== null ? ` · ${info.rttMs}ms` : (info.online ? '' : ' · 离线');
        btn.append(dot, el('span', `${info.label}${rttSuffix}`, 'sr-a11y-node-label'));
        btn.addEventListener('focus', () => heroStarRing?.setFocusedNode?.(info.nodeId));
        btn.addEventListener('blur', () => heroStarRing?.setFocusedNode?.(null));
        btn.addEventListener('pointerenter', () => heroStarRing?.setFocusedNode?.(info.nodeId));
        btn.addEventListener('pointerleave', () => heroStarRing?.setFocusedNode?.(null));
        btn.addEventListener('click', ev => {
          ev.stopPropagation();
          openNodePopover(info, btn, 'hero');
        });
        return btn;
      });
      bar.replaceChildren(...buttons);
    }

    function syncStarRingWidgets(allAgents = getAllAgents()) {
      const currentFormId = getCurrentFormId();
      const def = getFormDef(currentFormId);
      const preset = def?.visualPreset || def?.id || 'knight';
      const formName = def?.name || '圣光骑士';

      const nodes = getNodes();
      const localNodeId = getLocalNodeId();
      const totalNodes = Math.max(1, nodes.length);
      const onlineNodes = nodes.length > 0
        ? Math.max(1, nodes.filter(n => n.online || n.is_local || n.status === 'online').length)
        : 1;
      const remoteNodes = nodes.filter(n => !n.is_local && n.role !== 'hub' && (!localNodeId || n.node_id !== localNodeId));
      const activeRemotes = remoteNodes.filter(n => !n.revoked);
      const ownerRemotes = activeRemotes.filter(n => normalizeNodeTrustTier(n.trust_tier, false) === 'owner_self');
      const externalRemotes = activeRemotes.filter(n => normalizeNodeTrustTier(n.trust_tier, false) !== 'owner_self');
      const activeRemote = activeRemotes.find(n => n.online || n.status === 'online') || activeRemotes[0] || null;
      const transportKey = String(activeRemote?.active_transport || activeRemote?.transport || '').trim();
      const transportLabel = TRANSPORT_SHORT_LABELS[transportKey] || (activeRemote ? '已配对' : '本机就绪');

      const totalAgents = Array.isArray(allAgents) ? allAgents.length : 0;
      const onlineAgents = Array.isArray(allAgents) ? allAgents.filter(a => a.recent).length : 0;

      let trustMix = 'local';
      let trustBit = '';
      if (ownerRemotes.length > 0 && externalRemotes.length > 0) {
        trustMix = 'mixed';
        trustBit = `${ownerRemotes.length} 自有 / ${externalRemotes.length} 外部`;
      } else if (ownerRemotes.length > 0) {
        trustMix = 'owner';
        trustBit = '自有全权';
      } else if (externalRemotes.length > 0) {
        trustMix = 'external';
        trustBit = '外部受控';
      }

      const sideCard = document.getElementById('sidebar-star-ring');
      if (sideCard) {
        sideCard.dataset.form = preset;
        sideCard.dataset.trustMix = trustMix;
        const peerLines = activeRemotes.slice(0, 6).map(n => {
          const tier = normalizeNodeTrustTier(n.trust_tier, false);
          const tMeta = TRUST_TIER_META[tier];
          const tr = TRANSPORT_SHORT_LABELS[String(n.active_transport || '').trim()] || (n.status === 'online' ? '在线' : '待机');
          return `${n.display_name || n.node_id}（${tMeta.shortLabel} · ${tr}）`;
        });
        sideCard.title = peerLines.length
          ? `阿瓦隆星环 · ${formName} · 联邦节点：${peerLines.join('、')}（点击展开右侧大星盘）`
          : `阿瓦隆星环 · ${formName} · 点击展开右侧星环与形态大星盘`;
      }
      const sideForm = document.getElementById('sidebar-star-ring-form');
      if (sideForm) sideForm.textContent = formName;
      const sideStatus = document.getElementById('sidebar-star-ring-status');
      if (sideStatus) {
        sideStatus.textContent = activeRemotes.length > 0
          ? `星环 · ${totalNodes} 节点 · ${trustBit}`
          : (totalAgents > 0 ? `星环 · 1 节点 · ${onlineAgents}/${totalAgents} Agent` : '星环 · 1 节点 · 本机就绪');
      }

      const heroCard = document.getElementById('hero-star-ring');
      if (heroCard) {
        heroCard.dataset.form = preset;
        heroCard.dataset.trustMix = trustMix;
      }
      const heroStatus = document.getElementById('hero-star-ring-status');
      if (heroStatus) {
        heroStatus.textContent = activeRemotes.length > 0
          ? `${onlineNodes}/${totalNodes} 节点在线 · ${trustBit} · ${transportLabel}`
          : `${onlineNodes} 节点在线 · ${onlineAgents}/${totalAgents} Agent · 点击展开星环`;
      }

      if (sidebarStarRing) {
        sidebarStarRing.setForm(currentFormId);
        sidebarStarRing.setData(allAgents, nodes, localNodeId);
      }
      if (heroStarRing) {
        heroStarRing.setForm(currentFormId);
        heroStarRing.setData(allAgents, nodes, localNodeId);
      }
      syncHeroA11yNodes(nodes);
    }

    function mountWidgets() {
      const sideRingCanvasEl = document.getElementById('sidebar-star-ring-canvas');
      if (sideRingCanvasEl && !sidebarStarRing) {
        sidebarStarRing = new StarRingCanvas(sideRingCanvasEl, 'mini', {
          onNodeClick: (hit, anchorEl) => openNodePopover(hit, anchorEl, 'mini'),
          resolveFormDef: getFormDef,
        });
      }
      const heroRingCanvasEl = document.getElementById('hero-star-ring-canvas');
      if (heroRingCanvasEl && !heroStarRing) {
        heroStarRing = new StarRingCanvas(heroRingCanvasEl, 'hero', {
          onNodeClick: (hit, anchorEl) => openNodePopover(hit, anchorEl, 'hero'),
          resolveFormDef: getFormDef,
        });
      }
      bindGlobalListeners();
    }

    function syncVisibility() {
      if (sidebarStarRing?.syncVisibility) sidebarStarRing.syncVisibility();
      if (heroStarRing?.syncVisibility) heroStarRing.syncVisibility();
    }

    function redrawAll() {
      if (sidebarStarRing) sidebarStarRing.redraw();
      if (heroStarRing) heroStarRing.redraw();
      refreshOpenPopoverRtt();
    }

    function triggerPulse() {
      if (sidebarStarRing) sidebarStarRing.triggerPulse();
      if (heroStarRing) heroStarRing.triggerPulse();
    }

    function getStarRingNodes(variant = 'hero') {
      const ring = variant === 'mini' ? sidebarStarRing : heroStarRing;
      return ring?.getRenderedNodes ? ring.getRenderedNodes() : [];
    }

    function hitTestStarRing(x, y, variant = 'hero') {
      const ring = variant === 'mini' ? sidebarStarRing : heroStarRing;
      return ring?.hitTest ? ring.hitTest(x, y) : null;
    }

    function getActiveNodePopover() {
      return (activeNodePopover && !activeNodePopover.hidden) ? activeNodePopoverNodeId : '';
    }

    return {
      mountWidgets,
      bindGlobalListeners,
      syncVisibility,
      redrawAll,
      triggerPulse,
      triggerNodePulse,
      resolveFederatedNodeRecord,
      applyDiagnosticsPeers,
      openNodePopover,
      closeNodePopover,
      getActiveNodePopover,
      syncHeroA11yNodes,
      syncStarRingWidgets,
      getStarRingNodes,
      hitTestStarRing,
    };
  }

  window.AvalonStarRing = Object.freeze({
    TRANSPORT_META,
    TRANSPORT_SHORT_LABELS,
    TRUST_TIER_META,
    STAR_RING_PALETTES,
    normalizeNodeTrustTier,
    extractNodeRttMs,
    resolveRttStyle,
    isAgentGrantActive,
    normalizeOrbitAgents,
    mergeFederatedOrbitAgents,
    formatAgentPresence,
    AgentOrbitCanvas,
    StarRingCanvas,
    createController,
  });
})();
