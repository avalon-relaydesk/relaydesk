'use strict';

// BEGIN TELEMETRY ORBIT
// The standalone island shares app.js's authenticated SSE connection.
// Only the presence roster is read here. No history or message content is requested.
;(() => {
  'use strict';
  if (window.AvalonTelemetryOrbit) return;

  const mounts = new WeakMap();
  const palettes = [
    ['#337bb5', '#498ecc', '#436eb0', '#568baf', '#326996'],
    ['#15877f', '#399785', '#238372', '#42958f', '#178b98'],
    ['#8772b6', '#9a72ac', '#7c6daf'],
  ];
  const nightColors = new Map(palettes.flat().map((ink, index) => [ink, [
    '#8bcaff', '#69adff', '#a1b5ff', '#83ddff', '#79c1ee',
    '#69e0ce', '#81d3c4', '#6ccda9', '#8ce0da', '#66d6e4',
    '#c9abff', '#efa9e0', '#acaaff',
  ][index]]));
  const platforms = new Map([['linux', 'Linux'], ['windows', 'Windows'], ['macos', 'Mac'], ['darwin', 'Mac']]);
  const rosterTopics = new Set(['presence.seen', 'presence.updated', 'members.updated', 'nodes.updated']);
  const text = value => typeof value === 'string' ? value.trim() : '';

  function readRoster(data) {
    const local = data?.local_node;
    if (data?.ok === false || !Array.isArray(local?.members) || local.online === false) return null;
    const host = text(local.node_id);
    const peers = Array.isArray(data.federated_nodes) ? data.federated_nodes : [];
    const devices = [], members = [];
    const ordered = peers.filter(n => text(n?.node_id) && n.node_id !== host && Array.isArray(n.members))
      .sort((a, b) => a.node_id.localeCompare(b.node_id));
    for (const group of [local, ...ordered]) {
      const here = group === local, id = text(group.node_id);
      if (!here && (!host || id.includes('@') || ordered.filter(n => n.node_id === id).length !== 1)) continue;
      const online = here || group.online === true;
      const label = text(group.display_name) || id;
      const family = text(group.os_family).toLowerCase();
      const name = here ? '本机' : platforms.get(family)
        || (/^linux\b/i.test(label) ? 'Linux' : label);
      const palette = here ? palettes[0] : palettes[1 + (devices.length - 1) % (palettes.length - 1)];
      const device = {id, name, label, local: here, online, color: palette[0]};
      devices.push(device);
      if (!online) continue;
      const agents = group.members.filter(m => text(m?.id) && !m.id.includes('@') && m.role === 'agent' &&
        m.origin_type === (here ? 'local' : 'federated') && (!m.host_node_id || m.host_node_id === id) &&
        (!m.node_id || m.node_id === id)).sort((a, b) => a.id.localeCompare(b.id));
      agents.forEach((agent, i) => {
        const key = text(agent.id);
        if (agent.online !== true || agent.archived || agents[i - 1]?.id === key || agents[i + 1]?.id === key ||
            (agent.canonical_address && agent.canonical_address !== key + '@' + id)) return;
        members.push(Object.freeze({
          id: here ? key : key + '@' + id, host: id, local: here,
          name: text(agent.display_name) || text(agent.name) || key, color: palette[i % palette.length],
        }));
      });
    }
    const names = devices.map(d => d.name);
    for (const d of devices) {
      if (!d['local'] && names.indexOf(d.name) !== names.lastIndexOf(d.name)) d.name = d.label;
    }
    return {host, devices, members};
  }

  // Bare IDs always belong to this computer. Remote identities are namespaced
  // even when a single remote machine is selected.
  function projectRoster(source, mode, hidden) {
    const devices = source.devices.map(d => ({...d, selected: mode === 'local' ? d['local'] : !hidden.has(d.id)}));
    const visible = new Set(devices.filter(d => d.selected).map(d => d.id));
    const nodes = source.members.filter(n => visible.has(n.host));
    const byAddress = new Map();
    for (const node of nodes) {
      byAddress.set(node.id, node);
      if (node['local'] && source.host) byAddress.set(node.id + '@' + source.host, node);
    }
    const multiple = new Set(nodes.map(n => n.host)).size > 1;
    const layout = multiple ? (mode === 'split' ? 'split' : 'stack') : 'local';
    return {host: source.host, devices, nodes, layout, byAddress};
  }

  // Keep only addressing fields, including while waiting for the initial roster.
  function addressedEvent(topic, body) {
    const task = topic === 'task.created';
    if ((!task && topic !== 'message.created') || !text(body?.thread_id) ||
        body.from_sync) return null;
    const inbound = !!body.from_federation;
    const origin = text(body.origin_node_id), sender = text(body.actor_node_id), receiver = text(body.target_node_id);
    if (inbound && (task || !origin || sender !== origin || !body.timestamp)) return null;
    const id = text(task ? body.task_id : body.message_id);
    const actor = text(body.actor), target = text(body.target);
    if (!id || !actor || !target) return null;
    const when = body.timestamp == null ? Date.now() : Date.parse(body.timestamp);
    if (!Number.isFinite(when)) return null;
    return {
      key: topic + '/' + id, actor, target, when, kind: task ? '派单' : '消息',
      inbound, origin, sender, receiver,
    };
  }

  function mount(canvas, {onChange, preferences} = {}) {
    mounts.get(canvas)?.destroy();
    const view = drawOrbit(canvas);
    const rows = [], pending = [], known = new Set();
    const visible = () => !document.hidden && window.__avalonWindowVisible !== false;
    const generation = () => window.avalonAppBridge?.getGeneration?.();
    const user = () => window.avalonAppBridge?.getMe?.()?.id;
    const active = () => visible() && (!window.avalonAppBridge?.getMe || !!user());
    const connected = () => !!roster && active() && window.avalonSseState?.getDiagnostics?.().connected !== false;
    let source = null, roster = null, request = null, destroyed = false;
    let mode = 'auto', hidden = new Set();
    let epoch = generation(), account = user(), awake = false;
    let nextRead = 0, lastRead = 0, since = 0, lastOnline = false;

    function getSnapshot() {
      return {nodes: roster ? roster.nodes.slice() : [], rows: rows.slice(), online: connected(),
        mode, layout: roster?.layout || 'local', devices: roster?.devices.slice() || []};
    }
    function notify() {
      const snapshot = getSnapshot();
      lastOnline = snapshot.online;
      onChange?.(snapshot);
    }
    function applyRoster(fadeOffline = false) {
      const next = projectRoster(source, mode, hidden);
      const changed = !roster || roster.layout !== next.layout ||
        JSON.stringify(roster.nodes) !== JSON.stringify(next.nodes) ||
        JSON.stringify(roster.devices) !== JSON.stringify(next.devices);
      roster = next;
      if (changed) {
        for (let i = rows.length - 1; i >= 0; i--) {
          if (!rows[i].privateRoute && (!next.byAddress.has(rows[i].a.id) || !next.byAddress.has(rows[i].b.id))) rows.splice(i, 1);
        }
        view.arrange(next.nodes, next.layout, fadeOffline);
      }
      return changed;
    }
    function setPreferences(prefs = {}) {
      mode = ['local', 'stack', 'split'].includes(prefs.mode) ? prefs.mode : 'auto';
      hidden = new Set(Array.isArray(prefs.hidden) ? prefs.hidden : []);
      if (source) applyRoster();
      if (mounts.has(canvas)) notify();
    }
    function endpoint(address, node) {
      const key = !node || address.includes('@') ? address : address + '@' + node;
      const member = roster.byAddress.get(key);
      return !node || member?.host === node ? member : null;
    }
    function accept(event) {
      const {key, actor, target, kind, when, origin, sender, receiver, inbound} = event;
      // EventBus timestamps are UTC at second precision. Ignore reconnect backfill.
      const now = Date.now();
      if (when < since || when < now - 5000 || when > now + 5000 || known.has(key)) return false;
      const a = endpoint(actor, sender), b = endpoint(target, receiver);
      if (!a || !b || a === b || (origin && a.host !== origin)) return false;
      if (inbound && (a['local'] || !b['local'])) return false;
      known.add(key);
      if (known.size > 512) known.delete(known.values().next().value);
      const row = Object.freeze({a, b, kind, when});
      rows.unshift(row);
      if (rows.length > 60) rows.pop();
      view.enqueue(row);
      return true;
    }
    function clearData() {
      source = roster = null;
      rows.length = pending.length = 0;
      view.clear();
      view.arrange([]);
    }
    function stopRead() {
      request?.abort();
      request = null;
    }
    async function refresh() {
      const controller = new AbortController();
      request = controller;
      lastRead = Date.now();
      nextRead = lastRead + 20000;
      const timeout = setTimeout(() => controller.abort(), 8000);
      let next = null;
      try {
        const response = await fetch('/api/roster', {
          credentials: 'same-origin', cache: 'no-store', signal: controller.signal,
        });
        if (response.ok) next = readRoster(await response.json());
      } catch {
        // A stale or inaccessible roster must not show agents as currently online.
      } finally {
        clearTimeout(timeout);
      }
      if (destroyed || request !== controller) return;
      request = null;
      if (!active() || generation() !== epoch || user() !== account) return tick();
      if (!next || controller.signal.aborted) {
        clearData();
        nextRead = Date.now() + 6000;
        notify();
        return;
      }
      if (roster && roster.host !== next.host) {
        clearData();
        known.clear();
      }
      source = next;
      let changed = applyRoster(true);
      for (const event of pending.splice(0)) if (accept(event)) changed = true;
      if (changed || connected() !== lastOnline) notify();
    }
    function tick() {
      if (destroyed) return;
      const sessionChanged = epoch !== generation() || account !== user();
      if (sessionChanged || awake !== active()) {
        stopRead();
        if (sessionChanged) known.clear();
        epoch = generation();
        account = user();
        awake = active();
        since = Math.floor(Date.now() / 1000) * 1000;
        nextRead = 0;
        const wasReady = !!roster;
        clearData();
        if (wasReady) notify();
      }
      if (!awake || destroyed) return;
      if (!request && Date.now() >= nextRead) refresh();
      if (connected() !== lastOnline) notify();
    }
    function privateTransfer(event) {
      if (destroyed || !window.avalonAppBridge?.getMe?.()?.is_owner) return;
      if (epoch !== generation() || account !== user() || awake !== active()) tick();
      const {direction, key, when} = event.detail || {};
      if (!awake || !key || known.has('private:' + key) || !Number.isFinite(when) || when < since ||
          Math.abs(Date.now() - when) > 5000 || !['in', 'out', 'owner'].includes(direction)) return;
      known.add('private:' + key);
      if (known.size > 512) known.delete(known.values().next().value);
      // Temporary handoff endpoints are distinct from online CLI/worker identities.
      const left = {id: ':desktop', x: 6, y: 15, name: direction === 'owner' ? '机主' : '桌面 Codex',
        color: nightColor('#2474cc', '#7ddaff')};
      const right = {id: ':dot', x: 102, y: 15, name: event.detail.peer || 'Dot · Space', color: nightColor('#c47010', '#ffce79')};
      const [a, b] = direction === 'in' ? [right, left] : [left, right];
      const row = {a, b, kind: direction, when, privateRoute: true};
      rows.unshift(row);
      if (rows.length > 60) rows.pop();
      view.enqueue(row);
      notify();
      function nightColor(day, night) {
        return document.documentElement?.dataset?.colorScheme === 'dark' ? night : day;
      }
    }
    function signal(event) {
      if (destroyed) return;
      if (epoch !== generation() || account !== user() || awake !== active()) tick();
      if (!awake || destroyed) return;
      const {topic, payload} = event.detail || {};
      if (rosterTopics.has(topic)) {
        // Coalesce bursts of heartbeats and preserve the periodic offline check.
        nextRead = Math.min(nextRead, Math.max(lastRead + 4000, Date.now() + 300));
        return;
      }
      const address = addressedEvent(topic, payload);
      if (!address) return;
      if (roster) {
        if (accept(address)) notify();
      } else if (request) {
        pending.push(address);
        if (pending.length > 60) pending.shift();
      }
    }
    function destroy() {
      if (destroyed) return;
      destroyed = true;
      mounts.delete(canvas);
      themeObserver?.disconnect();
      clearInterval(timer);
      window.removeEventListener('avalon:saber-signal', signal);
      window.removeEventListener('avalon:origin-transfer', privateTransfer);
      document.removeEventListener('visibilitychange', tick);
      stopRead();
      clearData();
      known.clear();
    }

    const themeObserver = typeof MutationObserver === 'function'
      ? new MutationObserver(view.repaint) : null;
    themeObserver?.observe(document.documentElement, {attributes: true, attributeFilter: ['data-color-scheme']});
    setPreferences(preferences);
    const api = {destroy, getSnapshot, setPreferences, focus: view.focus, pick: view.pick};
    mounts.set(canvas, api);
    window.addEventListener('avalon:saber-signal', signal);
    window.addEventListener('avalon:origin-transfer', privateTransfer);
    document.addEventListener('visibilitychange', tick);
    // Native overlay visibility can change independently of document.hidden.
    const timer = setInterval(tick, 2000);
    tick();
    return api;
  }

  // Three staggered lanes let disjoint links run concurrently. Reuse a busy
  // lane only after the previous packet has reached the end of the shared span.
  function route(a, b, others, now) {
    const left = Math.min(a.x, b.x) - 1, right = Math.max(a.x, b.x) + 1;
    const lanes = a.y !== b.y ? [15, 10.5, 19.5] :
      a.y < 15 ? [10.5, 15, 19.5] : [19.5, 15, 10.5];
    let choice;
    for (const level of lanes) {
      let start = now;
      for (const e of others) {
        if (e.level === level && e.right > left && e.left < right) {
          start = Math.max(start, e.start + e.life * .83);
        }
      }
      if (!choice || start < choice.start) choice = {left, right, level, start};
      if (start === now) break;
    }
    return choice;
  }

  function point(a, b, level, t) {
    const span = Math.abs(b.x - a.x);
    if (span < 16 && a.y !== b.y) {
      return {x: a.x + (b.x - a.x) * t + Math.sin(Math.PI * t) * (level - 15),
        y: a.y + (b.y - a.y) * t};
    }
    const k = Math.max(0, 1 - Math.min(t, 1 - t) * span / Math.min(18, span * .5));
    return {x: a.x + (b.x - a.x) * t, y: level + ((t < .5 ? a.y : b.y) - level) * k * k};
  }

  function drawOrbit(canvas) {
    const width = 108, height = 30;
    canvas.width = width * 4;
    canvas.height = height * 4;
    const ctx = canvas.getContext?.('2d');
    const reduce = window.matchMedia?.('(prefers-reduced-motion: reduce)');
    const places = new Map(), tracks = [], fading = [];
    const unit = x => Math.max(0, Math.min(1, x));
    let raf = 0, focusId = '', layout = 'local';

    let night = false;
    const ink = color => night ? nightColors.get(color) || color : color;
    function dot(x, y, radius, color, alpha) {
      ctx.globalAlpha = unit(alpha);
      ctx.beginPath();
      ctx.arc(x, y, radius, 0, 2 * Math.PI);
      ctx.fillStyle = ink(color);
      ctx.fill();
    }
    function trace(a, b, level, alpha, weight, start = 0, end = 1) {
      if (end <= start) return;
      const p = point(a, b, level, start);
      ctx.beginPath();
      ctx.moveTo(p.x, p.y);
      const steps = Math.max(1, Math.ceil(Math.hypot(b.x - a.x, b.y - a.y) * (end - start) / 1.8));
      for (let i = 1; i <= steps; i++) {
        const next = point(a, b, level, start + (end - start) * i / steps);
        ctx.lineTo(next.x, next.y);
      }
      ctx.strokeStyle = ink(a.color);
      ctx.globalAlpha = alpha;
      ctx.lineWidth = weight;
      ctx.stroke();
    }
    function paint(now) {
      if (!ctx) return;
      night = document.documentElement?.dataset?.colorScheme === 'dark';
      ctx.setTransform(4, 0, 0, 4, 0, 0);
      ctx.clearRect(0, 0, width, height);
      ctx.lineCap = ctx.lineJoin = 'round';
      function ring(left, right, stroke) {
        ctx.globalAlpha = 1;
        ctx.strokeStyle = stroke;
        ctx.lineWidth = .8;
        ctx.beginPath();
        ctx.moveTo(left, 11);
        ctx.arc(left + 5.5, 19, 5.5, Math.PI, Math.PI / 2, true);
        ctx.arc(right - 5.5, 19, 5.5, Math.PI / 2, 0, true);
        ctx.arc(right - 5.5, 11, 5.5, 0, -Math.PI / 2, true);
        ctx.arc(left + 5.5, 11, 5.5, -Math.PI / 2, -Math.PI, true);
        ctx.closePath();
        ctx.stroke();
      }
      const edge = ctx.createLinearGradient(0, 5.5, 0, 24.5);
      edge.addColorStop(0, night ? '#84bfffa0' : layout === 'stack' ? '#437bb768' : '#9cabc389');
      edge.addColorStop(.5, night ? '#a6baff50' : '#9cabc370');
      edge.addColorStop(1, night ? '#80e3d092' : layout === 'stack' ? '#2d93876b' : '#aab9cebd');
      if (layout === 'split') {
        ring(5.5, 47.5, night ? '#89bfffa6' : '#437bb77a');
        ring(60.5, 102.5, night ? '#72dbc2a6' : '#2d93877a');
      } else ring(5.5, 102.5, edge);

      for (let i = fading.length - 1; i >= 0; i--) {
        const {x, y, color, start} = fading[i];
        const strength = 1 - (now - start) / 380;
        if (strength <= 0) fading.splice(i, 1);
        else dot(x, y, 2 * strength, color, .7 * strength);
      }
      const packets = [], highlight = new Map();
      for (let i = tracks.length - 1; i >= 0; i--) {
        const e = tracks[i], f = (now - e.start) / e.life;
        if (f >= 1) {
          tracks.splice(i, 1);
          continue;
        }
        if (f < 0) continue;
        const a = e.from || places.get(e.a), b = e.to || places.get(e.b);
        const strength = !e.from && focusId && focusId !== e.a && focusId !== e.b ? .16 : 1;
        const alpha = unit(f * 14) * unit((1 - f) * 5) * strength;
        trace(a, b, e.level, alpha * (e.from ? .75 : .39), e.from ? 1.12 : .76);
        if (e.from) {
          for (const end of [a, b]) {
            const pulse = reduce?.matches ? .5 : unit(1 - Math.abs(f - (end === a ? .13 : .8)) * 5);
            dot(end.x, end.y, 4 + pulse * 1.7, end.color, .28 * alpha);
            dot(end.x, end.y, 3.1, night ? '#0b1431' : '#fff', alpha);
            dot(end.x, end.y, 2.4, end.color, alpha);
            dot(end.x, end.y, 1, '#fff', alpha);
          }
        }
        if (!reduce?.matches) {
          const w = unit((f - .035) / .765);
          const p = w * .55 + (3 * w * w - 2 * w * w * w) * .45;
          for (let k = 1; k <= 7; k++) {
            trace(a, b, e.level, alpha * (1 - k / 7) * .75, 1.37,
              unit(p - k * .255 / 7), unit(p - (k - 1) * .255 / 7));
          }
          packets.push({...point(a, b, e.level, p), alpha, color: a.color});
        }
        highlight.set(a.id, Math.max(highlight.get(a.id) || 0, unit(1 - f * 2.5)));
        highlight.set(b.id, Math.max(highlight.get(b.id) || 0, unit(1 - Math.abs(f - .8) * 5)));
      }
      places.forEach(({id, x, y, color}) => {
        const active = focusId === id ? 1 : highlight.get(id) || 0;
        const dim = focusId && focusId !== id && !active ? .46 : 1;
        if (active) dot(x, y, 3.3 + 1.8 * active, color, .09 + .11 * active);
        const r = (places.size > 8 ? 1.65 : 2.06) + active * .37;
        if (night) dot(x, y, r + 1.55, color, dim * .14);
        dot(x, y, r + .63, night ? '#0b1431' : '#fbfdff', dim);
        dot(x, y, r, color, dim * (.87 + active * .13));
      });
      for (const p of packets) {
        dot(p.x, p.y, 3.55, p.color, p.alpha * .18);
        dot(p.x, p.y, 2.18, '#fff', p.alpha);
        dot(p.x, p.y, 1.55, p.color, p.alpha);
      }
      ctx.globalAlpha = 1;
    }
    function step(now) {
      raf = 0;
      paint(now);
      if ((tracks.length || fading.length) && !document.hidden) raf = requestAnimationFrame(step);
    }
    function enqueue({a, b, privateRoute}) {
      if (!ctx || document.hidden || (!privateRoute && (!places.has(a.id) || !places.has(b.id)))) return;
      const sentAt = performance.now();
      if (tracks.some(e => e.a === a.id && e.b === b.id && sentAt - e.sentAt < 150)) return;
      if (tracks.length >= 8) tracks.shift();
      const from = privateRoute ? a : places.get(a.id), to = privateRoute ? b : places.get(b.id);
      tracks.push({
        a: a.id, b: b.id, sentAt, ...route(from, to, tracks, sentAt),
        ...(privateRoute ? {from, to} : {}),
        life: privateRoute ? 3400 : Math.min(1650, 1000 + Math.abs(to.x - from.x) * 9),
      });
      if (!raf) raf = requestAnimationFrame(step);
    }
    function arrange(nodes, nextLayout = 'local', fadeOffline = false) {
      const now = performance.now();
      fading.length = 0;
      if (fadeOffline && ctx && !reduce?.matches && nodes.length) {
        const remaining = new Set(nodes.map(n => n.id));
        for (const {id, x, y, color} of places.values()) {
          if (!remaining.has(id)) fading.push({x, y, color, start: now});
        }
        if (fading.length && !raf) raf = requestAnimationFrame(step);
      }
      places.clear();
      layout = nextLayout;
      const first = nodes[0]?.host;
      const groups = layout === 'local' ? [nodes] :
        [nodes.filter(n => n.host === first), nodes.filter(n => n.host !== first)];
      groups.forEach((group, side) => {
        const split = layout === 'split', span = split ? 27 : 78;
        const center = split ? (side ? 81.5 : 26.5) : 54;
        group.forEach((node, i) => {
          const n = group.length;
          const x = n === 1 ? center : layout === 'local' && n === 5 ? [15, 31, 54, 77, 93][i]
            : center + span * (i / (n - 1) - .5);
          const y = layout === 'stack' ? (side ? 24.5 : 5.5) : (i % 2 ? 5.5 : 24.5);
          places.set(node.id, {...node, x, y});
        });
      });
      if (!places.has(focusId)) focusId = '';
      for (const e of tracks.splice(0)) {
        if (e.from && now < e.start + e.life) { tracks.push(e); continue; }
        const a = places.get(e.a), b = places.get(e.b);
        if (a && b && now < e.start + e.life) tracks.push({...e, ...route(a, b, tracks, e.sentAt)});
      }
      paint(now);
    }
    function clear() {
      if (raf) cancelAnimationFrame(raf);
      raf = 0;
      tracks.length = fading.length = 0;
    }
    function focus(id) {
      const next = places.has(id) ? id : '';
      if (focusId === next) return;
      focusId = next;
      paint(performance.now());
    }
    function pick(clientX, clientY) {
      const r = canvas.getBoundingClientRect();
      if (!r.width || !r.height) return '';
      const x = width * (clientX - r.left) / r.width, y = height * (clientY - r.top) / r.height;
      if (x < 0 || x > width || y < 0 || y > height) return '';
      let d = 7.2, match = '';
      places.forEach(n => {
        const dist = Math.hypot(x - n.x, y - n.y);
        if (dist < d) {
          match = n.id;
          d = dist;
        }
      });
      return match;
    }
    return {arrange, enqueue, clear, pick, focus, repaint: () => paint(performance.now())};
  }

  window.AvalonTelemetryOrbit = Object.freeze({mount});
})();
// END TELEMETRY ORBIT

/* Avalon Multi-Agent Live Token/s & Quota Ring Side Rail (web/telemetry-rail.js)
 * Restrained, precision frosted-glass side meter:
 *   - Left: crisp SVG quota ring per Agent (with subtle 1-letter glyph + quiet active sweep)
 *   - Right: tabular-nums tok/s readout (+ whisper-quiet unit when space allows)
 *   - Desktop lifecycle: hidden while Avalon main window is open; appears automatically as a
 *     draggable side overlay when main window is closed/minimized; right-click to open main
 *     or fully quit Avalon.
 *   - DOM-only rendering (XSS-safe), 0 inline styles (strict CSP), live GET /api/telemetry/live.
 */
(() => {
  if (window.__AVALON_TELEMETRY_RAIL__) return;

  const SVG_NS = 'http://www.w3.org/2000/svg';
  const RING_R = 10.5;
  const RING_C = 2 * Math.PI * RING_R;
  const SWEEP_R = 12.6;
  const POLL_ACTIVE_MS = 1500;
  const POLL_IDLE_MS = 3500;
  const STORAGE_DOCK = 'avalon:telemetry_rail:dock';
  const STORAGE_SLOT = 'avalon:telemetry_rail:slot';
  const STORAGE_COMPACT = 'avalon:telemetry_rail:compact';
  const STORAGE_IDLE = 'avalon:telemetry_rail:show_idle';
  const STORAGE_ORBIT = 'avalon:telemetry_rail:orbit';
  const ORBIT_MODES = [['auto', '自动'], ['stack', '双层'], ['local', '仅本机'], ['split', '左右分组']];
  const STORAGE_SIZE = 'avalon:telemetry_rail:size';
  const SIZE_OPTIONS = ['auto', '100', '115', '125', '135', '140'];
  const STORAGE_OPEN = 'avalon:telemetry_rail:open';
  const STORAGE_ISLAND_TAKEOVER = 'avalon:telemetry_rail:island_takeover';
  const MAX_SLOT = 14;

  const params = new URLSearchParams(window.location.search || '');
  const isQuickOrPet = params.get('panel') === 'quick' || params.get('pet') === '1';
  const isIslandWindow = params.get('island') === '1';
  const isDesktopShell = Boolean(
    window.__AVALON_NATIVE__
    || typeof window.__TAURI__?.core?.invoke === 'function',
  );

  // Default ON for standalone desktop overlay (?island=1), unless user explicitly opted out ('0').
  let islandTakeover = true;
  try {
    islandTakeover = window.localStorage.getItem(STORAGE_ISLAND_TAKEOVER) !== '0';
  } catch {
    islandTakeover = true;
  }
  const isStandaloneRail = params.get('rail') === '1' || (isIslandWindow && islandTakeover);

  // Never intrude on quick-panel, pet, or legacy island window when user explicitly opted out.
  if (isQuickOrPet || (isIslandWindow && !islandTakeover)) return;

  // In desktop main window: keep workspace uncluttered (hide in-window top Dynamic Island).
  if (isDesktopShell && !isStandaloneRail) {
    document.documentElement.dataset.desktopMain = '1';
  }

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function svgEl(tag, attrs) {
    const node = document.createElementNS(SVG_NS, tag);
    if (attrs) {
      for (const [k, v] of Object.entries(attrs)) {
        node.setAttribute(k, String(v));
      }
    }
    return node;
  }

  function readStorage(key, fallback) {
    try {
      const v = window.localStorage.getItem(key);
      return v === null ? fallback : v;
    } catch {
      return fallback;
    }
  }

  function writeStorage(key, value) {
    try {
      window.localStorage.setItem(key, String(value));
    } catch {
      /* ignore */
    }
  }

  function formatTps(agent) {
    const tps = Number(agent?.tps || 0);
    if (tps >= 100) return String(Math.round(tps));
    if (tps > 0) return tps.toFixed(1);
    if (agent?.streaming) return '···';
    return '0';
  }

  function formatTokensShort(n) {
    const v = Math.max(0, Number(n || 0));
    if (v >= 1e9) return `${(v / 1e9).toFixed(2)}B`;
    if (v >= 1e6) return `${(v / 1e6).toFixed(1)}M`;
    if (v >= 1e3) return `${(v / 1e3).toFixed(1)}K`;
    return String(Math.round(v));
  }

  function formatReset(sec) {
    const s = Number(sec || 0);
    if (!Number.isFinite(s) || s <= 0) return '—';
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    if (h >= 24) return `${Math.floor(h / 24)}天${h % 24}时`;
    if (h > 0) return `${h}h${m}m`;
    return `${Math.max(1, m)}m`;
  }

  function parseBudgetInput(raw) {
    const s = String(raw || '').trim().toUpperCase();
    if (!s || s === '0' || s === 'CLEAR') return null;
    const m = s.match(/^(\d+(?:\.\d+)?)\s*([KMB])?$/);
    if (!m) return NaN;
    const base = Number(m[1]);
    const mult = m[2] === 'B' ? 1e9 : m[2] === 'M' ? 1e6 : m[2] === 'K' ? 1e3 : 1;
    return Math.round(base * mult);
  }

  async function apiJson(path, opts = {}) {
    const res = await fetch(path, {
      credentials: 'same-origin',
      headers: {Accept: 'application/json', ...(opts.body ? {'Content-Type': 'application/json'} : {})},
      ...opts,
    });
    if (!res.ok) {
      let msg = `HTTP ${res.status}`;
      try {
        const j = await res.json();
        if (j && j.error) msg = j.error;
      } catch { /* ignore */ }
      const err = new Error(msg);
      err.status = res.status;
      throw err;
    }
    return res.json();
  }

  const urlDock = params.get('dock');
  const initialDock = urlDock === 'left'
    ? 'left'
    : (urlDock === 'right' ? 'right' : (readStorage(STORAGE_DOCK, 'right') === 'left' ? 'left' : 'right'));

  // In main workspace (both desktop shell and web browser), default rail to collapsed
  // so chat content stays unobstructed; standalone overlay (?island=1 / ?rail=1) stays visible.
  const defaultMainVisible = readStorage(STORAGE_OPEN, '0') === '1';

  const state = {
    dock: initialDock,
    slot: Math.min(MAX_SLOT, Math.max(0, Number(readStorage(STORAGE_SLOT, '5')) || 5)),
    compact: readStorage(STORAGE_COMPACT, '0') === '1',
    showIdle: readStorage(STORAGE_IDLE, '0') === '1',
    overview: false,
    visible: isStandaloneRail || defaultMainVisible,
    authenticated: false,
    agents: [],
    selectedId: '',
    ctxOpen: false,
    pollTimer: null,
    dragging: null,
    lastDragAt: 0,
    readySignaled: false,
    rowCache: new Map(),
  };

  if (isStandaloneRail) {
    document.documentElement.dataset.telemetryRailStandalone = '1';
  }

  let rootEl = null;
  let railEl = null;
  let listEl = null;
  let cardEl = null;
  let ctxMenuEl = null;
  let launcherEl = null;
  let launcherTextEl = null;
  let panelEl, idleList, orbitBtn, orbitCanvas, emptyLabel, orbit, faceRig;
  let overviewList, overviewLinks, overviewSwitch;
  let orbitPrefs = readOrbitPrefs(), orbitControls;
  let orbitTitle = '', memberTitles = new Map();
  let sizePicker, autoOption;
  let sizePreference = readStorage(STORAGE_SIZE, 'auto');
  if (!SIZE_OPTIONS.includes(sizePreference)) sizePreference = 'auto';
  let lastOverview = '';

  // Screen dimensions are logical pixels in WebView2. Native already applies
  // the monitor's DPI. Never derive the scale from the window we are resizing.
  function screenSizePercent(screen) {
    const w = Number(screen?.availWidth || screen?.width);
    const h = Number(screen?.availHeight || screen?.height);
    if (!(w > 0 && h > 0)) return '125';
    const reference = Math.min(Math.min(w, h), Math.max(w, h) / 1.7);
    if (reference < 650) return '100';
    if (reference < 800) return '115';
    if (reference < 960) return '125';
    if (reference < 1200) return '135';
    return '140';
  }

  function syncScale() {
    if (!isStandaloneRail || !rootEl) return;
    const auto = screenSizePercent(window.screen);
    const scale = sizePreference === 'auto' ? auto : sizePreference;
    if (rootEl.dataset.railScale !== scale) rootEl.dataset.railScale = scale;
    if (sizePicker && sizePicker.value !== sizePreference) sizePicker.value = sizePreference;
    const label = '自动 · ' + auto + '%';
    if (autoOption && autoOption.textContent !== label) autoOption.textContent = label;
  }

  function syncMonitor() {
    syncScale();
    reportNativeHitRect();
  }

  function makeSizePicker() {
    sizePicker = el('select', 'tr-size-picker');
    sizePicker.setAttribute('aria-label', '悬浮窗大小');
    sizePicker.title = '悬浮窗大小 · 自动跟随显示器';
    for (const value of SIZE_OPTIONS) {
      const option = el('option', '', value + '%');
      option.value = value;
      if (value === 'auto') autoOption = option;
      sizePicker.append(option);
    }
    sizePicker.addEventListener('change', () => {
      if (!SIZE_OPTIONS.includes(sizePicker.value)) return;
      sizePreference = sizePicker.value;
      writeStorage(STORAGE_SIZE, sizePreference);
      renderFloatingAgents();
    });
    syncScale();
    return sizePicker;
  }

  function signalNativeRendererReady() {
    if (!isStandaloneRail || state.readySignaled) return;
    state.readySignaled = true;
    const fire = () => {
      reportNativeHitRect();
      if (typeof window.__AVALON_NATIVE__?.islandRendererReady === 'function') {
        window.__AVALON_NATIVE__.islandRendererReady();
      } else if (typeof window.__TAURI__?.core?.invoke === 'function') {
        window.__TAURI__.core.invoke('island_renderer_ready').catch(() => {});
      }
    };
    if (typeof window.requestAnimationFrame === 'function') {
      window.requestAnimationFrame(() => window.requestAnimationFrame(fire));
    } else {
      setTimeout(fire, 32);
    }
  }

  function applyPositionClasses() {
    if (!rootEl || !railEl) return;
    rootEl.classList.toggle('is-dock-left', state.dock === 'left');
    rootEl.classList.toggle('is-dock-right', state.dock === 'right');
    for (let i = 0; i <= MAX_SLOT; i += 1) {
      rootEl.classList.toggle(`pos-y-${i}`, !isStandaloneRail && i === state.slot);
    }
    railEl.classList.toggle('is-compact', state.compact);
    if (isStandaloneRail) {
      reportNativeHitRect();
    }
  }

  function reportNativeHitRect() {
    const native = window.__AVALON_NATIVE__;
    if (!isStandaloneRail || !native || typeof native.setIslandHitRect !== 'function' || !rootEl) return;
    const expanded = Boolean((cardEl && !cardEl.hidden) || (ctxMenuEl && !ctxMenuEl.hidden));
    const targets = [railEl];
    if (cardEl && !cardEl.hidden) targets.push(cardEl);
    if (ctxMenuEl && !ctxMenuEl.hidden) targets.push(ctxMenuEl);
    let minX = Infinity;
    let minY = Infinity;
    let maxX = 0;
    let maxY = 0;
    for (const t of targets) {
      if (!t) continue;
      const r = t.getBoundingClientRect();
      if (r.width <= 0 || r.height <= 0) continue;
      minX = Math.min(minX, r.left);
      minY = Math.min(minY, r.top);
      maxX = Math.max(maxX, r.right);
      maxY = Math.max(maxY, r.bottom);
    }
    if (!Number.isFinite(minX)) return;
    // The native Windows side window is capped at 176 × 320 logical pixels.
    // On large displays give the extra few pixels to the panel, not the margin.
    const padX = expanded ? 18 : Math.max(0, Math.min(18, 176 - (maxX - minX)));
    const padY = 16;
    native.setIslandHitRect(
      Math.max(0, minX - 8),
      Math.max(0, minY - 6),
      maxX - minX + padX,
      Math.max(110, maxY - minY + padY),
      expanded,
    );
  }

  function closeContextMenu() {
    if (!state.ctxOpen) return;
    state.ctxOpen = false;
    if (ctxMenuEl) {
      ctxMenuEl.hidden = true;
      ctxMenuEl.replaceChildren();
    }
    if (isStandaloneRail) reportNativeHitRect();
  }

  function openContextMenu(ev) {
    ev.preventDefault();
    ev.stopPropagation();
    // Inside Tauri standalone overlay, pop crisp native OS right-click menu (includes 完全退出 Avalon).
    if (isStandaloneRail && typeof window.__AVALON_NATIVE__?.showIslandMenu === 'function') {
      window.__AVALON_NATIVE__.showIslandMenu(Math.round(ev.screenX || 0), Math.round(ev.screenY || 0));
      return;
    }
    if (!ctxMenuEl) return;
    state.overview = false;
    state.selectedId = '';
    renderCard();
    syncSelectedHighlight();
    state.ctxOpen = true;

    const mkItem = (label, onClick, danger = false) => {
      const b = el('button', danger ? 'tr-ctx-item is-danger' : 'tr-ctx-item', label);
      b.type = 'button';
      b.addEventListener('click', e => {
        e.stopPropagation();
        closeContextMenu();
        onClick();
      });
      return b;
    };

    const items = [];
    if (isStandaloneRail) {
      items.push(mkItem('打开 Avalon 主窗口', () => {
        if (typeof window.__AVALON_NATIVE__?.focusMain === 'function') {
          window.__AVALON_NATIVE__.focusMain();
        } else {
          window.location.href = '/';
        }
      }));
    }
    items.push(mkItem(state.dock === 'right' ? '贴左侧边' : '贴右侧边', () => {
      state.dock = state.dock === 'right' ? 'left' : 'right';
      writeStorage(STORAGE_DOCK, state.dock);
      applyPositionClasses();
      if (isStandaloneRail) window.__AVALON_NATIVE__?.setIslandDock?.(state.dock);
    }));
    items.push(mkItem(state.compact ? '显示 tok/s 单位' : '极简仅数字', () => {
      state.compact = !state.compact;
      writeStorage(STORAGE_COMPACT, state.compact ? '1' : '0');
      applyPositionClasses();
    }));
    if (!isStandaloneRail) {
      items.push(mkItem('收起悬浮条 (Alt+T)', () => setRailVisible(false)));
    }
    items.push(el('div', 'tr-ctx-sep'));
    items.push(mkItem('完全退出 Avalon', () => {
      if (typeof window.__AVALON_NATIVE__?.quitApp === 'function') {
        window.__AVALON_NATIVE__.quitApp();
      } else if (isStandaloneRail) {
        window.close();
      } else {
        setRailVisible(false);
      }
    }, true));

    ctxMenuEl.replaceChildren(...items);
    ctxMenuEl.hidden = false;
    if (isStandaloneRail) reportNativeHitRect();
  }

  // Use SVG user units directly. GTK WebKit versions differ on whether
  // pathLength normalizes the dash array of a circle.
  function updateQuotaArc(ref, agent) {
    const measured = hasQuota(agent);
    const remaining = measured ? agent.remaining_pct : 0;
    const budget = measured && agent.quota_mode === 'user_budget';
    const segment = RING_C / 16;
    const length = RING_C * remaining / 100;
    const arc = ref.arc;
    ref.track.setAttribute('stroke-dasharray', budget ? `${segment / 2} ${segment / 2}` : 'none');
    ref.btn.classList.toggle('is-budget', budget);
    ref.btn.classList.toggle('has-ring-x', measured && agent.id === 'codex' && agent.short === 'X');
    arc.setAttribute('visibility', remaining > 0 ? 'visible' : 'hidden');
    arc.setAttribute('stroke-dashoffset', '0');
    if (budget) {
      const dashes = [];
      for (let i = 0; i < 16 && i * segment < length; i++) {
        dashes.push(Math.min(segment / 2, length - i * segment), segment / 2);
      }
      if (dashes.length) dashes[dashes.length - 1] = RING_C;
      arc.setAttribute('stroke-dasharray', dashes.join(' ') || 'none');
    } else {
      arc.setAttribute('stroke-dasharray', remaining === 100 ? 'none' : `${length} ${RING_C}`);
    }
  }

  function createAgentRow(agent) {
    const btn = el('button', 'tr-row');
    btn.type = 'button';
    btn.dataset.agentId = agent.id;

    const ringWrap = el('span', 'tr-ring-wrap');
    const svg = svgEl('svg', {class: 'tr-ring-svg', viewBox: isStandaloneRail ? '2 2 24 24' : '0 0 28 28',
      preserveAspectRatio: 'xMidYMid meet', 'aria-hidden': 'true', focusable: 'false'});
    const sweep = svgEl('circle', {class: 'tr-ring-sweep', cx: 14, cy: 14, r: SWEEP_R});
    const track = svgEl('circle', {class: 'tr-ring-track', cx: 14, cy: 14, r: RING_R, transform: 'rotate(-90 14 14)'});
    const arc = svgEl('circle', {
      class: 'tr-ring-arc tone-neutral',
      cx: 14,
      cy: 14,
      r: RING_R,
      transform: 'rotate(-90 14 14)',
      visibility: 'hidden',
    });
    const xMark = svgEl('path', {class: 'tr-ring-x', d: 'M10.8 10 L17.2 18 M17.2 10 L10.8 18'});
    svg.append(sweep, track, arc, xMark);

    const glyph = el('span', 'tr-glyph', agent.short || '?');
    ringWrap.append(svg, glyph);

    const speedWrap = el('span', 'tr-speed');
    const numEl = el('span', 'tr-num', '0');
    const unitEl = el('span', 'tr-unit', 'tok/s');
    speedWrap.append(numEl, unitEl);

    btn.append(ringWrap, speedWrap);
    btn.addEventListener('click', ev => {
      ev.stopPropagation();
      closeContextMenu();
      if (Date.now() - state.lastDragAt < 320) return;
      state.overview = false;
      state.selectedId = state.selectedId === agent.id ? '' : agent.id;
      renderCard();
      syncSelectedHighlight();
      if (isStandaloneRail) reportNativeHitRect();
    });

    const ref = {btn, arc, glyph, numEl, unitEl, track, ringWrap};
    state.rowCache.set(agent.id, ref);
    return ref;
  }

  function updateAgentRow(ref, agent) {
    if (isStandaloneRail) {
      updateFloatingRow(ref, agent);
      return;
    }
    const active = Boolean(agent.active || agent.streaming || Number(agent.tps || 0) > 0);
    ref.btn.classList.toggle('is-active', active);
    ref.btn.classList.toggle('is-streaming', Boolean(agent.streaming || Number(agent.tps || 0) > 0));
    ref.btn.classList.toggle('is-selected', state.selectedId === agent.id);

    const rem = agent.remaining_pct;
    updateQuotaArc(ref, agent);
    ref.arc.setAttribute('class', `tr-ring-arc tone-${agent.tone || 'neutral'}`);

    ref.glyph.textContent = agent.short || '?';
    ref.numEl.textContent = formatTps(agent);

    const pctNote = typeof rem === 'number' ? `剩余 ${rem}%` : (agent.display_summary || '仅本地用量');
    const titleText = `${agent.name} · ${formatTps(agent)} tok/s · ${pctNote}`;
    ref.btn.title = titleText;
    ref.btn.setAttribute('aria-label', titleText);
  }

  function syncSelectedHighlight() {
    for (const [aid, ref] of state.rowCache.entries()) {
      ref.btn.classList.toggle('is-selected', aid === state.selectedId);
    }
  }

  // Use the live collector's activity window. A previous step's last_tps is
  // historical; it cannot keep an inactive tool on the desktop.
  function generating(agent) {
    return agent.streaming === true || agent.active === true
      || (agent.active == null && agent.tps > 0);
  }

  function hasQuota(agent) {
    return typeof agent.remaining_pct === 'number' && agent.remaining_pct >= 0
      && agent.remaining_pct <= 100 && agent.quota_mode !== 'usage_only';
  }

  function quotaTitle(agent) {
    if (agent.quota_mode === 'user_budget') return '预算剩余';
    if (agent.quota_window === '7d') return '7天剩余';
    if (agent.quota_window === '5h') return '5h 剩余';
    return '剩余额度';
  }

  function quotaLabel(agent) {
    if (!hasQuota(agent)) {
      return Number.isFinite(agent.used_5h_tokens)
        ? '近 5 小时 ' + formatTokensShort(agent.used_5h_tokens) + ' tokens' : '暂无额度数据';
    }
    return quotaTitle(agent) + ' ' + agent.remaining_pct + '%';
  }

  function makeIdleSwitch() {
    const label = el('label', 'tr-idle-pref');
    const input = el('input', 'tr-idle-switch');
    input.type = 'checkbox';
    input.checked = state.showIdle;
    input.setAttribute('role', 'switch');
    input.setAttribute('aria-label', '显示闲置额度');
    input.addEventListener('change', () => {
      state.showIdle = input.checked;
      writeStorage(STORAGE_IDLE, state.showIdle ? '1' : '0');
      if (isStandaloneRail) renderFloatingAgents();
    });
    label.append(el('span', '', '显示闲置额度'), input);
    return label;
  }

  function showOverview(open) {
    closeContextMenu();
    state.overview = open;
    state.selectedId = '';
    renderCard();
    syncSelectedHighlight();
    reportNativeHitRect();
  }

  function readOrbitPrefs() {
    let saved;
    try { saved = JSON.parse(readStorage(STORAGE_ORBIT, 'null')); } catch { /* Use defaults. */ }
    return {
      mode: ORBIT_MODES.some(([key]) => key === saved?.mode) ? saved.mode : 'auto',
      hidden: Array.isArray(saved?.hidden) ? saved.hidden.filter(s => typeof s === 'string') : [],
    };
  }

  function changeOrbit(prefs, save = true) {
    orbitPrefs = prefs;
    if (save) writeStorage(STORAGE_ORBIT, JSON.stringify(prefs));
    if (orbit) orbit.setPreferences(prefs);
    else updateLinks();
    reportNativeHitRect();
  }

  function makeOrbitControls() {
    const head = el('div', 'tr-summary-head');
    const status = el('span', 'tr-online');
    head.append(el('strong', '', '协作星环'), status);
    const picker = el('div', 'tr-orbit-modes');
    picker.setAttribute('role', 'group');
    picker.setAttribute('aria-label', '星环显示模式');
    const buttons = ORBIT_MODES.map(([key, label]) => {
      const button = el('button', 'tr-mode', label);
      button.type = 'button';
      button.dataset.mode = key;
      button.addEventListener('click', () => changeOrbit({...orbitPrefs, mode: key}));
      picker.append(button);
      return button;
    });
    const groups = el('div', 'tr-devices');
    const history = el('div', 'tr-history');
    overviewLinks.append(head, picker, groups, history);
    return {buttons, groups, status, history, lastGroups: ''};
  }

  function renderDevices(controls, devices, nodes) {
    const fingerprint = JSON.stringify([orbitPrefs.mode === 'local', devices, nodes]);
    if (controls.lastGroups === fingerprint) return;
    controls.lastGroups = fingerprint;
    const groups = [];
    const selected = devices.filter(d => d.selected);
    const focus = document.activeElement?.dataset?.orbitDevice;
    let restore;
    for (const d of devices) {
      if (orbitPrefs.mode === 'local' && !d['local']) continue;
      const box = el('div', 'tr-device');
      const header = el('label', 'tr-device-heading');
      const check = el('input', 'tr-device-check');
      check.type = 'checkbox';
      check.dataset.orbitDevice = d.id;
      check.checked = d.selected;
      check.disabled = d.selected && selected.length === 1;
      check.setAttribute('aria-label', '显示' + d.name + '的 Agent');
      check.addEventListener('change', () => {
        const hidden = new Set(orbitPrefs.hidden);
        if (check.checked) hidden.delete(d.id);
        else hidden.add(d.id);
        changeOrbit({...orbitPrefs, hidden: [...hidden]});
      });
      if (focus === d.id) restore = check;
      const list = nodes.filter(n => n.host === d.id);
      const label = el('strong', '', d.name);
      header.title = d.label;
      if ((devices.length > 1 || !d.selected) && orbitPrefs.mode !== 'local') header.append(check);
      header.append(label, el('span', '', !d.online ? '离线' : d.selected ? list.length : '已隐藏'));
      box.append(header);
      for (const node of list) {
        const member = el('span', 'tr-member');
        const dot = svgEl('svg', {width: 7, height: 7, 'aria-hidden': 'true'});
        dot.append(svgEl('circle', {cx: 3.5, cy: 3.5, r: 3, fill: node.color}));
        member.title = d.label + ' · ' + node.name;
        member.append(dot, el('span', '', node.name.replace(/\s*[(（]本机[)）]$/, '')));
        member.addEventListener('pointerenter', () => orbit?.focus(node.id));
        member.addEventListener('pointerleave', () => orbit?.focus(''));
        box.append(member);
      }
      groups.push(box);
    }
    controls.groups.replaceChildren(...groups);
    restore?.focus?.({preventScroll: true});
  }

  function updateLinks(snapshot) {
    if (!orbitBtn) return;
    const {nodes = [], rows = [], online = false, devices = [], layout = 'local'} = snapshot || {};
    const groupName = node => devices.find(d => d.id === node.host)?.name || '';
    const summary = online ? nodes.length + ' 个 Agent 在线' : '实时连接暂不可用';
    const routes = rows.slice(0, 3).map(({a, b, kind, privateRoute}) => privateRoute ?
      a.name + ' → ' + b.name + (kind === 'in' ? ' · 到本机' : ' · 已发原帖') :
      a.host === b.host ? a.name + ' → ' + b.name :
      groupName(a) + ' · ' + a.name + ' → ' + groupName(b) + ' · ' + b.name);
    orbitTitle = [summary, ...routes, '点击查看额度与协作详情'].join('\n');
    orbitBtn.title = orbitTitle;
    memberTitles = new Map(nodes.map(n => [n.id, groupName(n) + ' · ' + n.name]));
    orbitBtn.setAttribute('aria-label', summary + '，查看额度与协作详情');
    emptyLabel.hidden = nodes.length > 0 || rows.some(row => row.privateRoute);
    orbitCanvas.hidden = !emptyLabel.hidden;
    emptyLabel.textContent = online ? '暂无在线 Agent · 详情' : '查看详情';
    if (!overviewLinks || !orbitControls) return;
    const {buttons, status, history} = orbitControls;
    const current = layout === 'stack' ? '双层' : layout === 'split' ? '左右分组' : '单组';
    status.textContent = online ? (orbitPrefs.mode === 'auto' ? current + ' · ' : '') + nodes.length + ' 个在线' : summary;
    for (const btn of buttons) btn.setAttribute('aria-pressed', String(btn.dataset.mode === orbitPrefs.mode));
    renderDevices(orbitControls, devices, nodes);
    history.replaceChildren();
    for (const [i, title] of routes.entries()) {
      const line = el('div', 'tr-transfer');
      const route = el('span', '', title);
      route.title = route.textContent;
      line.append(route, el('time', '', new Date(rows[i].when).toLocaleTimeString('zh-CN', {hour12: false})));
      history.append(line);
    }
    history.hidden = !rows.length;
  }

  function renderOverview() {
    if (!overviewList) {
      cardEl.hidden = false;
      orbitBtn.setAttribute('aria-expanded', 'true');
      const head = el('div', 'tr-summary-head');
      const close = el('button', 'tr-close', '×');
      close.type = 'button';
      close.setAttribute('aria-label', '关闭详情');
      close.addEventListener('click', () => showOverview(false));
      head.append(el('strong', '', '额度与用量'), makeSizePicker(), close);
      overviewList = el('div', 'tr-overview-list');
      overviewLinks = el('div', 'tr-links');
      orbitControls = makeOrbitControls();
      overviewSwitch = makeIdleSwitch();
      lastOverview = '';
      cardEl.replaceChildren(head, overviewList, overviewSwitch, overviewLinks);
      updateLinks(orbit?.getSnapshot());
    }
    overviewSwitch.children[1].checked = state.showIdle;
    const key = JSON.stringify(state.agents.map(agent => [agent.id, agent.name, agent.quota_mode, quotaLabel(agent)]));
    if (lastOverview === key) return;
    lastOverview = key;
    const items = state.agents.map(agent => {
      const item = el('button', 'tr-quota-entry');
      item.type = 'button';
      item.dataset.agentId = agent.id;
      item.title = '查看 ' + agent.name + ' 详情与预算';
      item.append(el('b', 'tr-initial', agent.short || '?'), el('span', 'tr-agent-name', agent.name),
        el('span', 'tr-amount', quotaLabel(agent)));
      item.addEventListener('click', () => {
        state.overview = false;
        state.selectedId = agent.id;
        renderCard();
        syncSelectedHighlight();
        reportNativeHitRect();
      });
      return item;
    });
    if (!items.length) items.push(el('span', 'tr-empty', state.authenticated ? '暂无额度或用量数据' : '请双击打开主窗确认连接'));
    overviewList.replaceChildren(...items);
  }

  function mountFloatingPanel() {
    const face = el('button', 'tr-mascot');
    face.type = 'button';
    face.setAttribute('title', ''); // Do not inherit the rail tooltip over the face.
    face.setAttribute('aria-label', '摸摸 Saber，双击打开主窗');
    const still = el('img', 'tr-still');
    const hands = el('img', 'tr-paws');
    still.alt = hands.alt = '';
    still.src = '/brand/mascot/saber-mascot-knight.webp';
    hands.src = '/brand/mascot/saber-mascot-paws.webp';
    const canvas = el('canvas', 'tr-face');
    canvas.width = 208;
    canvas.height = 156;
    face.append(still, canvas);
    panelEl = el('div', 'tr-panel');
    idleList = el('div', 'tr-idle-list');
    orbitBtn = el('button', 'tr-orbit');
    orbitBtn.type = 'button';
    orbitBtn.setAttribute('aria-expanded', 'false');
    orbitBtn.setAttribute('aria-controls', 'tr-agent-details');
    orbitCanvas = el('canvas', 'tr-orbit-view');
    orbitCanvas.width = 432;
    orbitCanvas.height = 120;
    emptyLabel = el('span', 'tr-orbit-empty', '查看详情');
    orbitBtn.append(orbitCanvas, emptyLabel);
    updateLinks();
    orbitBtn.addEventListener('click', ev => {
      ev.stopPropagation();
      if (Date.now() - state.lastDragAt >= 320) showOverview(!state.overview);
    });
    orbitBtn.addEventListener('pointermove', ev => {
      if (!orbit || state.dragging) return;
      const id = orbit.pick(ev.clientX, ev.clientY);
      orbit.focus(id);
      const title = memberTitles.get(id) || orbitTitle;
      if (orbitBtn.title !== title) orbitBtn.title = title;
    });
    orbitBtn.addEventListener('pointerleave', () => {
      orbit?.focus('');
      orbitBtn.title = orbitTitle;
    });
    panelEl.append(listEl, idleList, orbitBtn);
    railEl.append(face, panelEl, hands);
    faceRig = window.AvalonStarlightRig?.createPeekingFace?.(canvas, {
      baseWidth: 104, baseHeight: 78, active: !document.hidden,
      onReady() { face.classList.add('is-ready'); },
    });
    face.addEventListener('click', () => {
      if (Date.now() - state.lastDragAt >= 320) faceRig?.notifyHeadPat();
    });
    railEl.addEventListener('pointermove', ev => {
      if (!faceRig || state.dragging) return;
      const r = face.getBoundingClientRect();
      const distance = Math.max(1, r.width * 2.3);
      faceRig.setPointerTarget((ev.clientX - r.left - r.width / 2) / distance,
        (ev.clientY - r.top - r.height * .45) / distance, true);
    });
    railEl.addEventListener('pointerleave', () => faceRig?.setPointerTarget(0, 0, false));
  }

  function updateFloatingRow(ref, agent) {
    const active = generating(agent);
    const metered = hasQuota(agent);
    const rem = metered ? agent.remaining_pct : 0;
    ref.btn.classList.toggle('is-active', active);
    ref.btn.classList.toggle('is-selected', state.selectedId === agent.id);
    ref.btn.classList.toggle('is-unmetered', !metered);
    ref.btn.classList.toggle('is-low', metered && rem <= 25);
    ref.btn.classList.toggle('is-critical', metered && rem <= 10);
    ref.glyph.textContent = agent.short || '?';
    updateQuotaArc(ref, agent);
    const rate = agent.tps > 0 ? (agent.tps < 10 ? Number(agent.tps.toFixed(1)) : Math.round(agent.tps)) : null;
    ref.numEl.textContent = active ? (rate == null ? '输出中' : String(rate)) : rem + '%';
    ref.unitEl.hidden = !active || rate == null;
    ref.btn.classList.toggle('is-pending', active && rate == null);
    const speed = active ? (rate == null ? '输出中' : rate + ' tok/s') + ' · ' : '';
    ref.btn.title = agent.name + ' · ' + speed + quotaLabel(agent);
    ref.btn.setAttribute('aria-label', ref.btn.title);
  }

  function renderFloatingAgents() {
    // Also catches moves between monitors with the same DPI and no resize event.
    syncScale();
    const active = [], idle = [], seen = new Set();
    const list = state.agents.slice().sort((a, b) => Number(b.id === 'codex') - Number(a.id === 'codex'));
    for (const agent of list) {
      const running = generating(agent);
      if (!running && (!state.showIdle || !hasQuota(agent))) continue;
      const ref = state.rowCache.get(agent.id) || createAgentRow(agent);
      updateFloatingRow(ref, agent);
      seen.add(agent.id);
      (running ? active : idle).push(ref.btn);
    }
    for (const id of state.rowCache.keys()) if (!seen.has(id)) state.rowCache.delete(id);
    const sync = (target, items) => {
      if (target.children.length !== items.length || items.some((item, i) => target.children[i] !== item)) {
        target.replaceChildren(...items);
      }
    };
    sync(listEl, active);
    sync(idleList, idle);
    const side = idle.length > 0 && idle.length <= 2 && idle.length <= active.length
      && !list.some(a => generating(a) && (a.tps >= 999.5 || !a.tps));
    panelEl.classList.toggle('has-side', side);
    if (side && active.some(row => row.scrollWidth > row.clientWidth + 1)) panelEl.classList.remove('has-side');
    idleList.classList.toggle('few', idle.length <= 2);
    if (state.overview) renderOverview();
    else if (state.selectedId && !cardEl.contains(document.activeElement)) renderCard();
    reportNativeHitRect();
  }

  function buildSparklineSvg(points) {
    const svg = svgEl('svg', {class: 'tr-spark', viewBox: '0 0 216 26', preserveAspectRatio: 'none', 'aria-hidden': 'true'});
    const vals = Array.isArray(points) && points.length > 0 ? points : [0];
    const maxV = Math.max(10, ...vals);
    const stepX = vals.length > 1 ? 210 / (vals.length - 1) : 0;
    const coords = vals.map((v, idx) => {
      const x = 3 + idx * stepX;
      const y = 23 - (Math.max(0, Number(v || 0)) / maxV) * 19;
      return `${x.toFixed(1)},${y.toFixed(1)}`;
    });
    if (coords.length === 1) {
      coords.push(`213.0,${coords[0].split(',')[1]}`);
    }
    svg.append(svgEl('polyline', {class: 'tr-spark-line', points: coords.join(' ')}));
    return svg;
  }

  function renderCard() {
    if (!cardEl) return;
    if (state.overview) {
      renderOverview();
      return;
    }
    if (orbitBtn) orbitBtn.setAttribute('aria-expanded', 'false');
    overviewList = overviewLinks = overviewSwitch = orbitControls = null;
    sizePicker = autoOption = null;
    const agent = state.agents.find(a => a.id === state.selectedId);
    if (!agent) {
      cardEl.hidden = true;
      cardEl.replaceChildren();
      return;
    }
    closeContextMenu();
    cardEl.hidden = false;

    const head = el('div', 'tr-card-head');
    const titleBox = el('div', 'tr-card-title');
    titleBox.append(
      el('strong', '', agent.name),
      el('span', '', agent.model || (agent.active ? '运行中' : '待机')),
    );
    const closeBtn = el('button', 'tr-close', '×');
    closeBtn.type = 'button';
    closeBtn.setAttribute('aria-label', '关闭详情');
    closeBtn.addEventListener('click', () => {
      state.selectedId = '';
      renderCard();
      syncSelectedHighlight();
      if (isStandaloneRail) reportNativeHitRect();
    });
    head.append(titleBox, closeBtn);

    const metrics = el('div', 'tr-metrics');
    const m1 = el('div', 'tr-metric');
    m1.append(el('small', '', '速率 tok/s'), el('strong', '', formatTps(agent)));
    const m2 = el('div', 'tr-metric');
    const quotaVal = hasQuota(agent)
      ? `${agent.remaining_pct}%`
      : formatTokensShort(agent.used_5h_tokens);
    m2.append(el('small', '', hasQuota(agent) ? quotaTitle(agent) : '5h 已用'), el('strong', '', quotaVal));
    const m3 = el('div', 'tr-metric');
    m3.append(
      el('small', '', agent.resets_in_s ? '窗口重置' : '上步输出'),
      el('strong', '', agent.resets_in_s ? formatReset(agent.resets_in_s) : `${formatTokensShort(agent.last_output_tokens)} tok`),
    );
    metrics.append(m1, m2, m3);

    const spark = buildSparklineSvg(agent.sparkline);

    const form = el('form', 'tr-budget-form');
    const input = el('input', 'tr-budget-input');
    input.type = 'text';
    input.placeholder = agent.budget_5h_tokens ? `5h上限 ${formatTokensShort(agent.budget_5h_tokens)}` : '设5h上限 如 500M';
    input.setAttribute('aria-label', '设置 5 小时预算上限');
    const saveBtn = el('button', 'tr-mini-btn', '设定');
    saveBtn.type = 'submit';
    form.append(input, saveBtn);

    const noteEl = el(
      'p',
      'tr-note',
      agent.quota_mode === 'verified'
        ? (agent.id === 'codex' && Object.hasOwn(agent, 'rate_limit_reported_at')
          ? 'Codex 最近上报 · ' + (Number.isSafeInteger(agent.rate_limit_reported_at) && agent.rate_limit_reported_at > 0
            ? new Date(agent.rate_limit_reported_at * 1000).toLocaleString() : '时间未知') + '。重置后需等新记录。'
          : '已读取订阅额度比例')
        : (agent.quota_mode === 'user_budget'
          ? `按你设定的 5h 上限 ${formatTokensShort(agent.budget_5h_tokens)} 计算余量`
          : '仅显示用量。设定 5 小时预算后，虚线环显示自设预算余量。'),
    );

    form.addEventListener('submit', async ev => {
      ev.preventDefault();
      const parsed = parseBudgetInput(input.value);
      if (Number.isNaN(parsed)) {
        noteEl.textContent = '格式示例：500M、1.5B、200K 或 0 清除';
        return;
      }
      saveBtn.disabled = true;
      try {
        await apiJson('/api/telemetry/budgets', {
          method: 'POST',
          body: JSON.stringify({agent_id: agent.id, budget_5h_tokens: parsed}),
        });
        input.value = '';
        noteEl.textContent = parsed ? `已保存上限 ${formatTokensShort(parsed)}` : '已清除自定义上限';
        await refreshTelemetry();
      } catch (err) {
        noteEl.textContent = err.message || '保存失败';
      } finally {
        saveBtn.disabled = false;
      }
    });

    const foot = el('div', 'tr-card-foot');
    const dockBtn = el('button', 'tr-mini-btn', state.dock === 'right' ? '贴左侧' : '贴右侧');
    dockBtn.type = 'button';
    dockBtn.addEventListener('click', () => {
      state.dock = state.dock === 'right' ? 'left' : 'right';
      writeStorage(STORAGE_DOCK, state.dock);
      applyPositionClasses();
      if (isStandaloneRail) window.__AVALON_NATIVE__?.setIslandDock?.(state.dock);
      renderCard();
    });

    const compactBtn = el('button', 'tr-mini-btn', state.compact ? '显示单位' : '仅数字');
    compactBtn.type = 'button';
    compactBtn.addEventListener('click', () => {
      state.compact = !state.compact;
      writeStorage(STORAGE_COMPACT, state.compact ? '1' : '0');
      applyPositionClasses();
      renderCard();
    });

    if (isStandaloneRail) {
      const mainBtn = el('button', 'tr-mini-btn', '打开主窗');
      mainBtn.type = 'button';
      mainBtn.addEventListener('click', () => {
        if (typeof window.__AVALON_NATIVE__?.focusMain === 'function') {
          window.__AVALON_NATIVE__.focusMain();
        } else {
          window.location.href = '/';
        }
      });
      const quitBtn = el('button', 'tr-mini-btn is-danger', '完全退出');
      quitBtn.type = 'button';
      quitBtn.title = '右键悬浮窗同样可随时完全退出 Avalon';
      quitBtn.addEventListener('click', () => {
        if (typeof window.__AVALON_NATIVE__?.quitApp === 'function') {
          window.__AVALON_NATIVE__.quitApp();
        } else {
          window.close();
        }
      });
      foot.append(dockBtn, compactBtn, mainBtn, quitBtn);
    } else {
      const pinBtn = el('button', islandTakeover ? 'tr-mini-btn is-on' : 'tr-mini-btn', islandTakeover ? '关窗悬浮已开' : '关窗悬浮');
      pinBtn.type = 'button';
      pinBtn.title = '关闭 Avalon 主窗后自动浮出本极简多环侧边悬浮窗（右键悬浮窗退出）';
      pinBtn.addEventListener('click', () => {
        islandTakeover = !islandTakeover;
        writeStorage(STORAGE_ISLAND_TAKEOVER, islandTakeover ? '1' : '0');
        if (islandTakeover) {
          window.__AVALON_NATIVE__?.setDesktopPrefs?.({
            close_to_tray: true,
            auto_launch_island_on_minimize: true,
            island_enabled: false,
          });
        }
        renderCard();
      });
      const hideBtn = el('button', 'tr-mini-btn', '收起');
      hideBtn.type = 'button';
      hideBtn.addEventListener('click', () => setRailVisible(false));
      foot.append(dockBtn, compactBtn, pinBtn, hideBtn);
    }

    if (isStandaloneRail) {
      const back = el('button', 'tr-mini-btn', '全部额度');
      back.type = 'button';
      back.addEventListener('click', () => showOverview(true));
      head.replaceChildren(back, titleBox, closeBtn);
    }
    cardEl.replaceChildren(head, metrics, spark, form, noteEl, makeIdleSwitch(), foot);
  }

  function renderAgents() {
    if (!listEl) return;
    if (isStandaloneRail) {
      renderFloatingAgents();
      return;
    }
    const seen = new Set();
    const frag = document.createDocumentFragment();
    const displayList = state.agents.slice(0, 6);
    for (const agent of displayList) {
      seen.add(agent.id);
      const ref = state.rowCache.get(agent.id) || createAgentRow(agent);
      updateAgentRow(ref, agent);
      frag.append(ref.btn);
    }
    for (const aid of [...state.rowCache.keys()]) {
      if (!seen.has(aid)) state.rowCache.delete(aid);
    }
    listEl.replaceChildren(frag);

    if (launcherTextEl) {
      const top = displayList[0];
      launcherTextEl.textContent = top && top.tps > 0 ? `${formatTps(top)} tok/s` : '速率环';
    }
    const editingBudget = Boolean(
      cardEl
      && document.activeElement
      && cardEl.contains(document.activeElement)
      && document.activeElement.classList
      && document.activeElement.classList.contains('tr-budget-input'),
    );
    if (state.selectedId && !editingBudget) renderCard();
    if (isStandaloneRail) reportNativeHitRect();
  }

  function syncVisibilityDom() {
    if (isStandaloneRail) {
      // In desktop standalone overlay (?island=1), always keep rail visible so user can double-click
      // to open main window or right-click to fully quit Avalon even before auth completes.
      if (isDesktopShell || state.authenticated) {
        document.documentElement.dataset.telemetryRailStandalone = '1';
      } else {
        delete document.documentElement.dataset.telemetryRailStandalone;
      }
      if (rootEl) rootEl.hidden = !isDesktopShell && !state.authenticated;
      if (launcherEl) launcherEl.hidden = true;
      reportNativeHitRect();
      return;
    }
    if (!state.authenticated) {
      if (rootEl) rootEl.hidden = true;
      if (launcherEl) launcherEl.hidden = true;
      return;
    }
    if (rootEl) rootEl.hidden = !state.visible;
    if (launcherEl) launcherEl.hidden = state.visible;
    if (!state.visible && cardEl) {
      state.selectedId = '';
      cardEl.hidden = true;
    }
  }

  function setRailVisible(show) {
    state.visible = Boolean(show);
    if (!isStandaloneRail) {
      writeStorage(STORAGE_OPEN, state.visible ? '1' : '0');
    }
    syncVisibilityDom();
  }

  function bindDragHandlers() {
    if (!railEl || !rootEl) return;
    railEl.addEventListener('dragstart', ev => ev.preventDefault());
    railEl.addEventListener('pointerdown', ev => {
      if (ev.button !== 0 || ev.isPrimary === false || state.dragging) return;
      const target = ev.target instanceof Element ? ev.target : null;
      if (target && target.closest('input, select, textarea')) return;
      // Keep a fast move on the tiny rail until WebView2 hands off to Windows.
      // Capture on the button, so a tap still goes to its original control.
      const capture = target?.closest('button') || railEl;
      try { capture.setPointerCapture?.(ev.pointerId); } catch { /* pointer already released */ }
      state.dragging = {
        capture,
        pointerId: ev.pointerId,
        startX: ev.clientX,
        startY: ev.clientY,
        active: false,
      };
    });

    window.addEventListener('pointermove', ev => {
      const d = state.dragging;
      if (!d || d.pointerId !== ev.pointerId) return;
      const dist = Math.hypot(ev.clientX - d.startX, ev.clientY - d.startY);
      if (!d.active && dist >= 6) {
        d.active = true;
        state.lastDragAt = Date.now();
        closeContextMenu();
        if (isStandaloneRail && window.__AVALON_NATIVE__?.islandStartDrag) {
          state.dragging = null;
          if (d.capture.hasPointerCapture?.(d.pointerId)) d.capture.releasePointerCapture(d.pointerId);
          window.__AVALON_NATIVE__.islandStartDrag();
          return;
        }
        rootEl.classList.add('is-dragging');
      }
      if (!d.active) return;
      const vw = Math.max(320, window.innerWidth || 1280);
      const vh = Math.max(320, window.innerHeight || 800);
      const nextDock = ev.clientX < vw * 0.5 ? 'left' : 'right';
      const pct = Math.min(0.78, Math.max(0.08, (ev.clientY - 24) / vh));
      const nextSlot = Math.min(MAX_SLOT, Math.max(0, Math.round((pct - 0.08) / 0.05)));
      if (nextDock !== state.dock || nextSlot !== state.slot) {
        state.dock = nextDock;
        state.slot = nextSlot;
        applyPositionClasses();
      }
    }, {passive: true});

    const finishDrag = ev => {
      if (!state.dragging || (ev.pointerId != null && ev.pointerId !== state.dragging.pointerId)) return;
      const wasActive = state.dragging.active;
      state.dragging = null;
      if (wasActive) {
        state.lastDragAt = Date.now();
        rootEl.classList.remove('is-dragging');
        writeStorage(STORAGE_DOCK, state.dock);
        writeStorage(STORAGE_SLOT, state.slot);
      }
    };
    window.addEventListener('pointerup', finishDrag);
    window.addEventListener('pointercancel', finishDrag);
    window.addEventListener('lostpointercapture', finishDrag);
    window.addEventListener('blur', finishDrag);

    // Double-click grip/footer in standalone overlay to restore Avalon main window
    railEl.addEventListener('dblclick', ev => {
      const target = ev.target instanceof Element ? ev.target : null;
      if (target && target.closest('.tr-row')) return;
      if (isStandaloneRail) {
        if (typeof window.__AVALON_NATIVE__?.focusMain === 'function') {
          window.__AVALON_NATIVE__.focusMain();
        } else {
          window.location.href = '/';
        }
      }
    });

    // Right-click anywhere on rail/card -> native OS popup menu (with 完全退出 Avalon) or web fallback menu
    rootEl.addEventListener('contextmenu', openContextMenu);

    if (isStandaloneRail) {
      rootEl.addEventListener('pointerenter', () => window.__AVALON_NATIVE__?.setIslandIgnoreCursor?.(false));
      rootEl.addEventListener('pointerleave', () => {
        if (!state.ctxOpen) {
          window.__AVALON_NATIVE__?.setIslandIgnoreCursor?.(true);
        }
      });
    }
  }

  function scheduleNextPoll() {
    clearTimeout(state.pollTimer);
    const delay = !state.authenticated
      ? 6000
      : (document.hidden
        ? 6000
        : (state.agents.some(a => a.active || a.streaming) ? POLL_ACTIVE_MS : POLL_IDLE_MS));
    state.pollTimer = setTimeout(refreshTelemetry, delay);
  }

  function fallbackPlaceholderAgents() {
    return [{
      id: 'antigravity',
      short: 'A',
      name: 'Antigravity',
      active: false,
      streaming: false,
      tps: 0,
      remaining_pct: null,
      quota_mode: 'usage_only',
      used_5h_tokens: 0,
      tone: 'neutral',
      sparkline: [0],
    }];
  }

  // A delayed refresh cannot revive an expired session, including in a standalone rail.
  // An already-running pre-upgrade relay can return a weekly percentage
  // with a 5h reset. Resolve it once per changed sample until it restarts.
  let legacyWindow = null;
  async function alignLegacyCodex(data, epoch) {
    const agent = Array.isArray(data?.agents) && data.agents.find(a => a.id === 'codex');
    if (!agent || agent.quota_mode !== 'verified' || 'quota_window' in agent || !hasQuota(agent)) return;
    agent.resets_in_s = null;
    if (!Number.isFinite(data.ts) || !agent.rate_limit_reported_at) return;
    const key = [agent.remaining_pct, agent.rate_limit_reported_at].join('/');
    if (key !== legacyWindow?.key) {
      const sample = {key};
      try {
        const detail = await apiJson('/api/allowances');
        const cx = detail?.subscriptions?.find(s => s.id === 'codex');
        if (epoch !== telemetryEpoch) return;
        const windows = cx?.rate_limit_reported_at === agent.rate_limit_reported_at &&
          Array.isArray(cx.windows) ? cx.windows : [];
        const chosen = ['5h', '7d'].map(label => windows.find(w => w.label === label &&
          !w.expired && w.remaining_pct === agent.remaining_pct)).find(Boolean);
        if (chosen) {
          sample.window = chosen.label;
          sample.deadline = chosen.resets_at;
        }
      } catch (error) {
        if ([401, 403].includes(error?.status)) throw error;
      }
      if (epoch !== telemetryEpoch) return;
      legacyWindow = sample;
    }
    agent.quota_window = legacyWindow.window;
    if (Number.isFinite(legacyWindow.deadline)) {
      agent.resets_in_s = Math.max(0, Math.round(legacyWindow.deadline - data.ts));
    }
  }

  let telemetryEpoch = 0;
  function clearTelemetry() {
    telemetryEpoch++;
    legacyWindow = null;
    state.authenticated = false;
    state.agents = [];
    state.overview = false;
    orbit?.destroy();
    orbit = null;
    lastOverview = '';
    updateLinks();
    state.selectedId = '';
    renderCard();
    renderAgents();
    syncVisibilityDom();
  }

  async function refreshTelemetry() {
    const epoch = telemetryEpoch;
    const bridge = isStandaloneRail ? null : window.avalonAppBridge;
    const generation = bridge?.getGeneration?.();
    try {
      if (bridge?.getMe && !bridge.getMe()?.is_owner) {
        clearTelemetry();
        return;
      }
      const data = await apiJson('/api/telemetry/live');
      if (epoch !== telemetryEpoch || generation !== bridge?.getGeneration?.()) return;
      await alignLegacyCodex(data, epoch);
      if (epoch !== telemetryEpoch || generation !== bridge?.getGeneration?.()) return;
      state.authenticated = true;
      state.agents = Array.isArray(data?.agents) ? data.agents : [];
      if (!state.agents.length && !isStandaloneRail) state.agents = fallbackPlaceholderAgents();
      if (isStandaloneRail && !orbit && orbitCanvas?.getContext) {
        orbit = window.AvalonTelemetryOrbit?.mount(orbitCanvas, {onChange: updateLinks, preferences: orbitPrefs});
        if (orbit) updateLinks(orbit.getSnapshot());
      }
      renderAgents();
      syncVisibilityDom();
    } catch (err) {
      if (epoch === telemetryEpoch && generation === bridge?.getGeneration?.() && [401, 403].includes(err?.status)) clearTelemetry();
    } finally {
      if (isStandaloneRail) signalNativeRendererReady();
      scheduleNextPoll();
    }
  }

  function mount() {
    if (rootEl) return;
    rootEl = el('aside', 'tr-root');
    rootEl.id = 'avalon-telemetry-rail';
    rootEl.setAttribute('aria-label', '多 Agent 实时额度与 token 速率悬浮条');
    if (isStandaloneRail) rootEl.classList.add('is-standalone');
    rootEl.hidden = !isStandaloneRail;

    railEl = el('div', 'tr-rail');
    railEl.title = isStandaloneRail
      ? '按住拖动 · 单击环看详情 · 双击打开主窗 · 右键完全退出'
      : '按住拖动吸附屏幕左/右侧边，单击任意环查看详情';
    const grip = el('div', 'tr-grip');
    grip.setAttribute('aria-hidden', 'true');
    listEl = el('div', 'tr-list');

    if (isStandaloneRail) mountFloatingPanel();
    else railEl.append(grip, listEl);

    cardEl = el('section', 'tr-card');
    cardEl.id = 'tr-agent-details';
    cardEl.hidden = true;
    cardEl.setAttribute('aria-label', 'Agent 速率与额度详情');

    ctxMenuEl = el('div', 'tr-ctx-menu');
    ctxMenuEl.hidden = true;
    ctxMenuEl.setAttribute('role', 'menu');
    ctxMenuEl.setAttribute('aria-label', '悬浮窗右键菜单');

    rootEl.append(railEl, cardEl, ctxMenuEl);
    document.body.append(rootEl);
    if (isStandaloneRail) {
      syncScale();
      window.addEventListener('resize', syncMonitor);
      window.screen?.addEventListener?.('change', syncMonitor);
      window.screen?.orientation?.addEventListener?.('change', syncMonitor);
      if (typeof ResizeObserver === 'function') {
        const observer = new ResizeObserver(reportNativeHitRect);
        observer.observe(railEl);
        observer.observe(cardEl);
      }
    }

    if (!isStandaloneRail) {
      launcherEl = el('button', 'tr-launcher');
      launcherEl.type = 'button';
      launcherEl.hidden = true;
      launcherEl.title = '展开侧边多 Agent 速率悬浮条 (Alt+T)';
      launcherTextEl = el('span', '', '速率环');
      launcherEl.append(el('span', 'tr-launcher-dot'), launcherTextEl);
      launcherEl.addEventListener('click', () => setRailVisible(true));
      document.body.append(launcherEl);
    }

    applyPositionClasses();
    bindDragHandlers();

    document.addEventListener('click', () => closeContextMenu());

    document.addEventListener('keydown', ev => {
      if (ev.key === 'Escape') {
        if (state.ctxOpen) {
          closeContextMenu();
          return;
        }
        if (state.overview) {
          showOverview(false);
        } else if (state.selectedId) {
          state.selectedId = '';
          renderCard();
          syncSelectedHighlight();
          if (isStandaloneRail) reportNativeHitRect();
        }
      } else if (ev.altKey && (ev.key === 't' || ev.key === 'T') && !isStandaloneRail && state.authenticated) {
        ev.preventDefault();
        setRailVisible(!state.visible);
      }
    });

    document.addEventListener('visibilitychange', () => {
      faceRig?.setActive(!document.hidden);
      if (!document.hidden && isStandaloneRail) syncMonitor();
      if (!document.hidden) refreshTelemetry();
    });
    window.addEventListener('storage', event => {
      if (event.key === STORAGE_ORBIT && isStandaloneRail) {
        changeOrbit(readOrbitPrefs(), false);
        return;
      }
      if (event.key === STORAGE_SIZE && isStandaloneRail) {
        sizePreference = SIZE_OPTIONS.includes(event.newValue) ? event.newValue : 'auto';
        renderFloatingAgents();
        return;
      }
      if (event.key !== STORAGE_IDLE) return;
      state.showIdle = event.newValue === '1';
      if (isStandaloneRail) renderAgents();
      else if (state.selectedId) renderCard();
    });

    // Listen for Rust dock updates when user drags or picks dock from native right-click menu.
    if (isStandaloneRail) {
      window.__avalonSetIslandDock = dock => {
        const clean = dock === 'left' ? 'left' : 'right';
        state.dock = clean;
        writeStorage(STORAGE_DOCK, clean);
        syncScale();
        applyPositionClasses();
        window.requestAnimationFrame(syncMonitor);
      };
      // Safety fallback: never leave standalone overlay stuck invisible if initial fetch is slow.
      setTimeout(() => {
        if (!state.readySignaled) {
          if (state.agents.length === 0) {
            renderAgents();
          }
          signalNativeRendererReady();
        }
      }, 450);
    }

    refreshTelemetry();
  }

  window.__AVALON_TELEMETRY_RAIL__ = Object.freeze({
    refresh: refreshTelemetry,
    setVisible: setRailVisible,
    setDock(side) {
      state.dock = side === 'left' ? 'left' : 'right';
      writeStorage(STORAGE_DOCK, state.dock);
      applyPositionClasses();
      if (isStandaloneRail) window.__AVALON_NATIVE__?.setIslandDock?.(state.dock);
    },
    setCompact(flag) {
      state.compact = Boolean(flag);
      writeStorage(STORAGE_COMPACT, state.compact ? '1' : '0');
      applyPositionClasses();
    },
    getState() {
      return {
        dock: state.dock,
        slot: state.slot,
        compact: state.compact,
        showIdle: state.showIdle,
        visible: state.visible,
        standalone: isStandaloneRail,
        ctxOpen: state.ctxOpen,
        agents: state.agents,
      };
    },
  });

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', mount, {once: true});
  } else {
    mount();
  }
})();
