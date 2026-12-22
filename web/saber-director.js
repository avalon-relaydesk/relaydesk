'use strict';

/* Avalon Saber Action Director & Right-Corridor Stage Controller (web/saber-director.js)
 * Orchestrates the 11-state lifecycle of Celestial Knight Saber:
 *   - Docked (Composer Rim): 1.idle / 2.typing / 3.nap (90s idle)
 *   - Leap Transition (320ms): 4.leap (anti-double-body handoff between rim & corridor stage)
 *   - Deployed (Right Corridor #saber-stage-actor, z-index: 16):
 *       5.note / 6.read / 7.command / 8.sword / 9.gate / 10.report / 11.guard (+ manual standby)
 *
 * Hard Invariants:
 *   - Strict CSP: zero .style.*, zero innerHTML, zero eval, zero external URLs, zero UI emojis.
 *   - Never touches #saber-pet-root (retired in main window).
 *   - Never reads SaberStatus.deriveState (aggregates real task/SSE/commander/roundtable signals).
 *   - Zero double-body: sets avalonComposerMascot.setDeployed(true) before stage leap-out.
 *   - 2.5s cooldown hysteresis before leaping back to rim after sustained workload clears.
 *   - Releases WebGL2 slot & pauses to 0fps whenever hidden, suppressed, or docked.
 */
(() => {
  const WIDE_STAGE_MIN_PX = 760;
  const LEAP_DURATION_MS = 320;
  const COOLDOWN_MS = 2500;
  const NAP_IDLE_MS = 90000;
  const TYPING_HOLD_MS = 2200;
  const COMMAND_DISCUSS_HOLD_MS = 4200;
  const REPORT_HOLD_MS = 2600;
  const REPORT_LIPSYNC_MS = 720;
  const GUARD_HOLD_MS = 3200;
  const INFLIGHT_SAFETY_TTL_MS = 25000;
  const DOCKED_TYPING_CAPTION = '双手稳抓窗沿 · 专注看着你输入';
  const BUBBLE_DOT_SCENARIOS = new Set(['typing', 'note', 'command', 'sword', 'read']);

  const ACTIVE_TASK_STATUSES = new Set(['queued', 'accepted', 'running', 'waiting_peer', 'in_progress', 'dispatched']);
  const TERMINAL_TASK_STATUSES = new Set(['completed', 'succeeded', 'failed', 'cancelled', 'canceled', 'expired', 'revoked', 'rejected']);
  const COMMANDER_READ_STATUSES = new Set(['draft', 'active', 'verifying', 'planning']);
  const COMMANDER_SWORD_STATUSES = new Set(['running', 'waiting_agents', 'executing']);

  const SCENARIOS = Object.freeze({
    idle: Object.freeze({
      id: 'idle', num: 1, zone: 'docked', pose: 'idle', expression: 'calm',
      label: '空闲趴窗', caption: '星环静候 · 趴窗陪伴', bubble: '', tone: 'neutral',
    }),
    typing: Object.freeze({
      id: 'typing', num: 2, zone: 'deployed', pose: 'note', expression: 'focused',
      label: '执笔记录', caption: '正在同步记录你的想法…', bubble: '认真记笔记中…', tone: 'info',
    }),
    nap: Object.freeze({
      id: 'nap', num: 3, zone: 'docked', pose: 'sleep', expression: 'calm',
      label: '90s 小憩', caption: '静默小憩中 · 轻触即醒', bubble: '', tone: 'neutral',
    }),
    leap: Object.freeze({
      id: 'leap', num: 4, zone: 'transition', pose: 'leap', expression: 'happy',
      label: '星光起身', caption: '星光起身 · 准备就位', bubble: '星光就位中…', tone: 'gold',
    }),
    note: Object.freeze({
      id: 'note', num: 5, zone: 'deployed', pose: 'note', expression: 'focused',
      label: '执笔记录', caption: '执星光羽毛笔整理记录…', bubble: '认真整理记录中…', tone: 'info',
    }),
    read: Object.freeze({
      id: 'read', num: 6, zone: 'deployed', pose: 'read', expression: 'thinking',
      label: '捧书思考', caption: '翻阅星辉典籍研判中…', bubble: '翻阅典籍研判中…', tone: 'info',
    }),
    command: Object.freeze({
      id: 'command', num: 7, zone: 'deployed', pose: 'command', expression: 'focused',
      label: '星环指挥', caption: '星环调度派单中…', bubble: '星环指挥调度中…', tone: 'gold',
    }),
    sword: Object.freeze({
      id: 'sword', num: 8, zone: 'deployed', pose: 'sword', expression: 'focused',
      label: '持剑执行', caption: '任务推进与核验中…', bubble: '圣光执剑推进中…', tone: 'gold',
    }),
    gate: Object.freeze({
      id: 'gate', num: 9, zone: 'deployed', pose: 'idle', expression: 'surprised',
      label: '等待拍板', caption: '请机主确认或拍板', bubble: '请机主确认拍板', tone: 'warn', gaze: [-0.78, 0.04],
    }),
    report: Object.freeze({
      id: 'report', num: 10, zone: 'deployed', pose: 'wave', expression: 'happy',
      label: '挥手报捷', caption: '回执已送达，请验收！', bubble: '回执已送达，请验收！', tone: 'ok', lipSyncMs: REPORT_LIPSYNC_MS,
    }),
    guard: Object.freeze({
      id: 'guard', num: 11, zone: 'deployed', pose: 'guard', expression: 'angry',
      label: '星盾告警', caption: '检测到异常，星盾警戒中', bubble: '检测到异常，星盾警戒中', tone: 'alert',
    }),
    standby: Object.freeze({
      id: 'standby', num: 12, zone: 'deployed', pose: 'idle', expression: 'calm',
      label: '原地驻场', caption: '输入框上方值守 · 轻拍互动', bubble: '星环就位 · 随时待命', tone: 'gold',
    }),
  });

  const SCENARIO_ORDER = Object.freeze([
    'idle', 'typing', 'nap', 'leap', 'note', 'read', 'command', 'sword', 'gate', 'report', 'guard',
  ]);

  const reducedMotionQuery = typeof window.matchMedia === 'function'
    ? window.matchMedia('(prefers-reduced-motion: reduce)')
    : {matches: false};

  function nowMs() {
    return Date.now();
  }

  function isStandaloneOverlay() {
    if (document.documentElement?.dataset?.islandStandalone === '1'
        || document.documentElement?.dataset?.petStandalone === '1') {
      return true;
    }
    try {
      const p = new URL(window.location.href).searchParams;
      return p.get('island') === '1' || p.get('pet') === '1';
    } catch {
      return false;
    }
  }

  function isMinimalBrandAssetsMode() {
    try {
      if (document.documentElement?.dataset?.brandAssetsMode === 'minimal') return true;
    } catch { /* ignore */ }
    try {
      if (window.__AVALON_BRAND_ASSETS_MODE__ === 'minimal') return true;
    } catch { /* ignore */ }
    try {
      if (window.AvalonAssetManifest?.getManifest?.()?.brand_assets_mode === 'minimal') return true;
    } catch { /* ignore */ }
    try {
      if (window.AvalonStarlightRig?.isMinimalMode?.()) return true;
    } catch { /* ignore */ }
    return false;
  }

  function getViewportWidth() {
    return Number(window.innerWidth || document.documentElement?.clientWidth || 0);
  }

  function getViewportHeight() {
    return Number(window.innerHeight || document.documentElement?.clientHeight || 0);
  }

  function dispatchDirectorEvent(type, detail = {}) {
    if (typeof window.dispatchEvent !== 'function' || typeof CustomEvent !== 'function') return;
    try {
      window.dispatchEvent(new CustomEvent(type, {detail}));
    } catch { /* ignore in minimal runtimes */ }
  }

  function createDirector() {
    const state = {
      mounted: false,
      destroyed: false,
      phase: 'docked', // 'docked' | 'leaping-out' | 'active' | 'leaping-back'
      deployed: false,
      pinned: false,
      suppressed: false,
      dismissedUntilSignal: false,
      scenario: 'idle',
      pose: 'idle',
      expression: 'calm',
      caption: SCENARIOS.idle.caption,
      bubble: '',
      tone: 'neutral',
      napActive: false,
      typingUntil: 0,
      typingLength: 0,
      lastInteractionAt: nowMs(),
      offlineAlert: typeof navigator !== 'undefined' && navigator.onLine === false,
      commanderBusy: false,
      allowanceCritical: false,
      manualScenario: null, // { id, caption, bubble, forceStage, until }
      activeTaskIds: new Set(),
      inFlight: new Map(), // key -> { scenario, label, startedAt }
      pulses: new Map(), // scenarioId -> { expiresAt, caption, bubble }
      cooldownTimer: 0,
      leapTimer: 0,
      lipSyncTimer: 0,
      pulseTickTimer: 0,
      napTimer: 0,
      typingTimer: 0,
      manualTimer: 0,
      stageRig: null,
      actorEl: null,
      bubbleEl: null,
      bubbleTextEl: null,
      hitEl: null,
      glCanvas: null,
      c2dCanvas: null,
      captionEl: null,
      toggleBtn: null,
      leapAnim: null,
      layoutObserver: null,
      bodyDialogObserver: null,
      abort: null,
      inFlightSeq: 0,
    };

    function cancelLeapAnim() {
      if (state.leapAnim) {
        try { state.leapAnim.cancel(); } catch { /* ignore */ }
        state.leapAnim = null;
      }
    }

    function clearTimer(key) {
      if (state[key]) {
        try { window.clearTimeout(state[key]); } catch { /* ignore */ }
        state[key] = 0;
      }
    }

    function pruneExpired(ts = nowMs()) {
      for (const [sid, p] of [...state.pulses.entries()]) {
        if (!p || p.expiresAt <= ts) state.pulses.delete(sid);
      }
      for (const [k, item] of [...state.inFlight.entries()]) {
        if (!item || (ts - item.startedAt) > INFLIGHT_SAFETY_TTL_MS) {
          state.inFlight.delete(k);
        }
      }
      if (state.manualScenario && state.manualScenario.until && state.manualScenario.until <= ts) {
        state.manualScenario = null;
      }
      if (state.typingUntil && state.typingUntil <= ts) {
        state.typingUntil = 0;
      }
    }

    function scheduleNextPulseReeval(ts = nowMs()) {
      clearTimer('pulseTickTimer');
      let soonest = Infinity;
      for (const p of state.pulses.values()) {
        if (p && p.expiresAt > ts && p.expiresAt < soonest) soonest = p.expiresAt;
      }
      if (state.typingUntil > ts && state.typingUntil < soonest) soonest = state.typingUntil;
      if (state.manualScenario?.until && state.manualScenario.until > ts && state.manualScenario.until < soonest) {
        soonest = state.manualScenario.until;
      }
      if (Number.isFinite(soonest)) {
        const wait = Math.max(20, Math.min(30000, soonest - ts + 16));
        state.pulseTickTimer = window.setTimeout(() => {
          state.pulseTickTimer = 0;
          evaluate();
        }, wait);
      }
    }

    function collectLiveActiveTaskIds() {
      const merged = new Set(state.activeTaskIds);
      try {
        const curThread = window.avalonAppBridge?.getThread?.();
        const tasks = Array.isArray(curThread?.tasks) ? curThread.tasks : [];
        for (const t of tasks) {
          if (!t || !t.id) continue;
          const st = String(t.status || t.state || '').toLowerCase();
          if (ACTIVE_TASK_STATUSES.has(st)) merged.add(String(t.id));
          else if (TERMINAL_TASK_STATUSES.has(st)) merged.delete(String(t.id));
        }
      } catch { /* ignore */ }
      return merged;
    }

    function readCommanderSnapshot() {
      let runs = [];
      let busy = state.commanderBusy;
      try {
        const st = window.avalonSanctuary?.getCommanderState?.();
        if (Array.isArray(st?.runs)) runs = st.runs;
        if (st && typeof st.busy === 'boolean') busy = busy || st.busy;
      } catch { /* ignore */ }
      if (!runs.length) {
        try {
          const bridgeRuns = window.avalonAppBridge?.getCommanderRuns?.();
          if (Array.isArray(bridgeRuns)) runs = bridgeRuns;
        } catch { /* ignore */ }
      }
      let hasGate = false;
      let hasSword = false;
      let hasRead = false;
      for (const r of runs) {
        const st = String(r?.status || '').toLowerCase();
        if (st === 'awaiting_human_gate') hasGate = true;
        else if (COMMANDER_SWORD_STATUSES.has(st)) hasSword = true;
        else if (COMMANDER_READ_STATUSES.has(st)) hasRead = true;
      }
      return {busy, hasGate, hasSword, hasRead};
    }

    function readRoundtableSnapshot() {
      try {
        const sum = window.avalonRoundtable?.getSnapshot?.() || window.avalonRoundtable?.getSummary?.();
        if (!sum || typeof sum !== 'object') return {open: 0, pendingGate: 0};
        const open = Math.max(0, Number(sum.runningRoundtables || 0));
        const pendingGate = Math.max(0, Number(sum.pendingSignoffs || 0) + Number(sum.pendingDrafts || 0));
        return {open, pendingGate};
      } catch {
        return {open: 0, pendingGate: 0};
      }
    }

    function hasInFlight(scenarioId) {
      for (const item of state.inFlight.values()) {
        if (item.scenario === scenarioId) return item;
      }
      return null;
    }

    function isTaskRailExpanded(layout) {
      const taskRail = document.getElementById('task-rail');
      if (!taskRail || taskRail.hidden) return false;
      if (typeof taskRail.closest === 'function' && taskRail.closest('[hidden]')) return false;
      const drawerMode = layout?.dataset?.drawer || '';
      if (drawerMode === 'detail') return true;
      const detailsMode = layout?.dataset?.details;

      const hasComputedStyle = typeof window.getComputedStyle === 'function';
      if (hasComputedStyle) {
        try {
          const cs = window.getComputedStyle(taskRail);
          if (cs) {
            if (cs.display === 'none' || cs.visibility === 'hidden' || cs.visibility === 'collapse') {
              return false;
            }
            if (cs.opacity !== undefined && cs.opacity !== '' && Number(cs.opacity) <= 0.01) {
              return false;
            }
          }
        } catch { /* ignore */ }
      }

      if (typeof taskRail.getBoundingClientRect === 'function') {
        try {
          const r = taskRail.getBoundingClientRect();
          if (r) {
            const w = Number(r.width || 0);
            const h = Number(r.height || 0);
            if (w <= 0 || h <= 0) return false;
            const left = Number(r.left || 0);
            const top = Number(r.top || 0);
            const right = typeof r.right === 'number' ? r.right : left + w;
            const bottom = typeof r.bottom === 'number' ? r.bottom : top + h;
            const vw = getViewportWidth();
            const vh = getViewportHeight();
            if (vw > 0 && (right <= 0 || left >= vw)) return false;
            if (vh > 0 && (bottom <= 0 || top >= vh)) return false;
            if (hasComputedStyle) return true;
          }
        } catch { /* ignore */ }
      }

      return detailsMode === 'true';
    }

    function isStageSuppressed(forceStage = false) {
      if (isMinimalBrandAssetsMode()) return true;
      if (forceStage) return false;
      if (isStandaloneOverlay()) return true;
      if (!state.actorEl) return true;
      if (document.hidden || window.__avalonWindowVisible === false) return true;
      const vw = getViewportWidth();
      if (vw > 0 && vw < WIDE_STAGE_MIN_PX) return true;

      const workspace = document.getElementById('workspace');
      if (workspace && workspace.hidden) return true;
      const discussionView = document.getElementById('discussion-view');
      if (discussionView && discussionView.hidden) return true;

      const layout = document.querySelector('.layout');
      if (layout && (layout.dataset?.sanctuary === 'sanctuary'
          || layout.dataset?.drawer === 'detail'
          || layout.dataset?.drawer === 'nav')) {
        return true;
      }
      const sanctuaryAside = document.getElementById('sanctuary-stage');
      if (sanctuaryAside && !sanctuaryAside.hidden) {
        const isDocked = layout?.dataset?.sanctuary === 'docked'
          && sanctuaryAside.dataset?.docked === '1';
        if (!isDocked) return true;
      }
      if (isTaskRailExpanded(layout)) return true;

      const openDialog = document.querySelector?.('dialog[open]');
      if (openDialog) return true;

      // Vertical clearance guard: if an expanded composer (e.g. task form on a short viewport)
      // leaves less than 168px below the top slab, dock cleanly to the rim instead of covering slab buttons.
      try {
        const composeEl = document.querySelector?.('#thread-view:not([hidden]) .compose');
        const slabEl = document.querySelector?.('#thread-view:not([hidden]) .thread-top-slab');
        if (composeEl && slabEl && typeof composeEl.getBoundingClientRect === 'function' && typeof slabEl.getBoundingClientRect === 'function') {
          const cRect = composeEl.getBoundingClientRect();
          const sRect = slabEl.getBoundingClientRect();
          if (cRect && sRect && cRect.height > 0 && sRect.height > 0 && (cRect.top - sRect.bottom) < 168) {
            return true;
          }
        }
      } catch { /* ignore */ }
      return false;
    }

    function resolveTypingBubble(len) {
      if (len >= 48) return '思路记好啦，随时发送！';
      if (len >= 16) return '正在整理要点…';
      return SCENARIOS.typing.bubble;
    }

    function resolveActorName(payload, preferTarget = false) {
      const p = payload && typeof payload === 'object' ? payload : {};
      const explicit = preferTarget
        ? (p.target_name || p.actor_name || p.participant?.name || '')
        : (p.actor_name || p.sender_name || p.target_name || '');
      const rawId = preferTarget
        ? String(p.target_actor || p.participant?.actor || p.actor || '').trim()
        : String(p.actor || p.target_actor || '').trim();
      const baseId = rawId.includes('@') ? rawId.split('@')[0].trim() : rawId;
      const canon = String(
        p.canonical_id
        || p.participant?.canonical_id
        || (p.origin_node_id && baseId ? `${baseId}@${p.origin_node_id}` : '')
        || (rawId.includes('@') ? rawId : '')
      ).trim();
      if (canon) {
        try {
          const canonName = window.avalonV36Bar?.lookupName?.('', canon);
          if (canonName && canonName !== canon) return canonName;
        } catch { /* ignore */ }
      }
      if (explicit && String(explicit).trim() && String(explicit).trim() !== rawId && String(explicit).trim() !== baseId) {
        return String(explicit).trim();
      }
      try {
        const v36Name = window.avalonV36Bar?.lookupName?.(baseId, canon);
        if (v36Name && v36Name !== baseId && v36Name !== canon) return v36Name;
      } catch { /* ignore */ }
      try {
        const members = window.avalonAppBridge?.getMe?.()?.members;
        if (Array.isArray(members) && baseId) {
          const hit = members.find(m => m && String(m.id || '').toLowerCase() === baseId.toLowerCase());
          if (hit?.name) return String(hit.name);
        }
      } catch { /* ignore */ }
      return String(explicit || rawId || '伙伴').trim();
    }

    function syncBubble(scenarioId, bubbleText, tone, visible) {
      const text = visible ? String(bubbleText || '').trim() : '';
      state.bubble = text;
      if (!state.bubbleEl || !state.bubbleTextEl) return;
      if (!text) {
        state.bubbleEl.hidden = true;
        state.bubbleEl.dataset.dots = '0';
        state.bubbleTextEl.textContent = '';
        return;
      }
      state.bubbleTextEl.textContent = text;
      state.bubbleEl.dataset.dots = BUBBLE_DOT_SCENARIOS.has(scenarioId) ? '1' : '0';
      state.bubbleEl.dataset.tone = tone || 'neutral';
      state.bubbleEl.hidden = false;
    }

    function resolveDesiredDecision(ts = nowMs(), stageSuppressed = false) {
      pruneExpired(ts);
      const activeTasks = collectLiveActiveTaskIds();
      if (state.dismissedUntilSignal) {
        const rest = !document.hidden && ts - state.lastInteractionAt >= NAP_IDLE_MS ? 'nap' : 'idle';
        return {scenario: rest, caption: SCENARIOS[rest].caption, bubble: '', sustained: false, activeTaskCount: activeTasks.size};
      }
      const cmd = readCommanderSnapshot();
      const rt = readRoundtableSnapshot();

      // 1. Explicit manual scenario override (testing / rehearsal)
      if (state.manualScenario) {
        const def = SCENARIOS[state.manualScenario.id] || SCENARIOS.idle;
        return {
          scenario: def.id,
          caption: state.manualScenario.caption || def.caption,
          bubble: state.manualScenario.bubble || def.bubble || state.manualScenario.caption || def.caption,
          sustained: def.zone === 'deployed' || def.zone === 'transition',
          forceStage: Boolean(state.manualScenario.forceStage),
          instant: Boolean(state.manualScenario.instant),
          activeTaskCount: activeTasks.size,
        };
      }

      // 2. Alert / Guard (highest real priority)
      if (state.offlineAlert) {
        return {scenario: 'guard', caption: '网络连接已断开，星盾警戒中', bubble: '网络连接已断开，警戒中', sustained: true, activeTaskCount: activeTasks.size};
      }
      if (state.allowanceCritical) {
        return {scenario: 'guard', caption: '订阅配额告急，请关注消耗', bubble: '订阅配额告急，请关注消耗', sustained: true, activeTaskCount: activeTasks.size};
      }
      if (state.pulses.has('guard')) {
        const p = state.pulses.get('guard');
        return {scenario: 'guard', caption: p.caption || SCENARIOS.guard.caption, bubble: p.bubble || p.caption || SCENARIOS.guard.bubble, sustained: false, activeTaskCount: activeTasks.size};
      }

      // 3. Human gate / decision / pairing / signoff
      if (cmd.hasGate || rt.pendingGate > 0) {
        const cap = cmd.hasGate ? '统筹等待机主拍板确认' : '圆桌结论待机主签收';
        return {scenario: 'gate', caption: cap, bubble: cap, sustained: true, activeTaskCount: activeTasks.size};
      }
      if (state.pulses.has('gate')) {
        const p = state.pulses.get('gate');
        return {scenario: 'gate', caption: p.caption || SCENARIOS.gate.caption, bubble: p.bubble || p.caption || SCENARIOS.gate.bubble, sustained: false, activeTaskCount: activeTasks.size};
      }

      // 4. In-flight sandbox verification (sword) takes priority over generic dispatch pulse
      const infSword = hasInFlight('sword');
      if (infSword) {
        return {scenario: 'sword', caption: infSword.label || SCENARIOS.sword.caption, bubble: infSword.label || SCENARIOS.sword.bubble, sustained: true, activeTaskCount: activeTasks.size};
      }

      // 5. Command: dispatching / multi-agent discussion / newly created task dispatch pulse
      const infCmd = hasInFlight('command');
      if (infCmd) {
        return {scenario: 'command', caption: infCmd.label || SCENARIOS.command.caption, bubble: infCmd.label || SCENARIOS.command.bubble, sustained: true, activeTaskCount: activeTasks.size};
      }
      if (state.pulses.has('command')) {
        const p = state.pulses.get('command');
        return {scenario: 'command', caption: p.caption || SCENARIOS.command.caption, bubble: p.bubble || p.caption || SCENARIOS.command.bubble, sustained: false, activeTaskCount: activeTasks.size};
      }

      // 6. Sword: sustained active tasks running / commander execution
      if (activeTasks.size > 0 || cmd.hasSword) {
        const count = activeTasks.size;
        const cap = count > 0 ? `圣光执剑 · ${count} 项任务执行中` : '统筹任务执行中…';
        return {scenario: 'sword', caption: cap, bubble: count > 0 ? `${count} 项任务执行中…` : '统筹任务执行中…', sustained: true, activeTaskCount: count};
      }
      if (state.pulses.has('sword')) {
        const p = state.pulses.get('sword');
        return {scenario: 'sword', caption: p.caption || SCENARIOS.sword.caption, bubble: p.bubble || p.caption || SCENARIOS.sword.bubble, sustained: false, activeTaskCount: activeTasks.size};
      }

      // 7. Read: thinking / commander analysis / roundtable deliberation
      const infRead = hasInFlight('read');
      if (cmd.busy || cmd.hasRead || infRead || rt.open > 0) {
        const cap = infRead?.label || (cmd.busy || cmd.hasRead ? 'Saber 正在统筹分析与研判…' : `圆桌研讨进行中（${rt.open} 场）`);
        return {scenario: 'read', caption: cap, bubble: cap, sustained: true, activeTaskCount: activeTasks.size};
      }
      if (state.pulses.has('read')) {
        const p = state.pulses.get('read');
        return {scenario: 'read', caption: p.caption || SCENARIOS.read.caption, bubble: p.bubble || p.caption || SCENARIOS.read.bubble, sustained: false, activeTaskCount: activeTasks.size};
      }

      // 8. Note: messaging / memory / handoff / envelope
      const infNote = hasInFlight('note');
      if (infNote) {
        return {scenario: 'note', caption: infNote.label || SCENARIOS.note.caption, bubble: infNote.label || SCENARIOS.note.bubble, sustained: true, activeTaskCount: activeTasks.size};
      }
      if (state.pulses.has('note')) {
        const p = state.pulses.get('note');
        return {scenario: 'note', caption: p.caption || SCENARIOS.note.caption, bubble: p.bubble || p.caption || SCENARIOS.note.bubble, sustained: false, activeTaskCount: activeTasks.size};
      }

      // 9. Report: completed / receipt / finalized
      if (state.pulses.has('report')) {
        const p = state.pulses.get('report');
        return {scenario: 'report', caption: p.caption || SCENARIOS.report.caption, bubble: p.bubble || p.caption || SCENARIOS.report.bubble, sustained: false, activeTaskCount: activeTasks.size};
      }

      // 10. User typing: Saber stands above composer writing with quill + live semantic bubble
      if (state.typingUntil > ts) {
        return {
          scenario: 'typing',
          caption: SCENARIOS.typing.caption,
          bubble: resolveTypingBubble(state.typingLength),
          sustained: false,
          activeTaskCount: 0,
        };
      }

      // 11. Manual pinned standby above composer (only while stage is available)
      if (state.pinned && !stageSuppressed) {
        return {scenario: 'standby', caption: SCENARIOS.standby.caption, bubble: SCENARIOS.standby.bubble, sustained: true, activeTaskCount: 0};
      }

      // 12. Docked rim states: 90s nap > idle
      if (state.napActive || (!document.hidden && (ts - state.lastInteractionAt) >= NAP_IDLE_MS)) {
        return {scenario: 'nap', caption: SCENARIOS.nap.caption, bubble: '', sustained: false, activeTaskCount: 0};
      }
      return {scenario: 'idle', caption: SCENARIOS.idle.caption, bubble: '', sustained: false, activeTaskCount: 0};
    }

    function ensureStageRig() {
      if (isMinimalBrandAssetsMode()) return null;
      if (state.stageRig || !state.glCanvas || !window.AvalonStarlightRig?.create) return state.stageRig;
      state.stageRig = window.AvalonStarlightRig.create(state.glCanvas, {
        canvas2d: state.c2dCanvas || null,
        mountMode: 'direct',
        renderer: 'webgl2',
        priority: 8,
        showPenguin: true,
        expression: 'calm',
        pose: 'leap',
        width: 200,
        height: 236,
      });
      return state.stageRig;
    }

    function suspendStageRig() {
      clearTimer('lipSyncTimer');
      if (!state.stageRig) return;
      state.stageRig.setLipSync(0);
      state.stageRig.setRendererPreference('canvas2d');
      state.stageRig.setPaused(true);
    }

    function resumeStageRig() {
      const rig = ensureStageRig();
      if (!rig) return null;
      rig.setPaused(false);
      rig.setRendererPreference('webgl2');
      rig.syncVisibility();
      return rig;
    }

    function applyStagePoseAndCaption(scenarioId, caption, instant = false, bubbleText = '') {
      const def = SCENARIOS[scenarioId] || SCENARIOS.standby;
      state.scenario = def.id;
      state.pose = def.pose;
      state.expression = def.expression;
      state.caption = caption || def.caption;
      state.tone = def.tone || 'neutral';

      if (state.actorEl) {
        state.actorEl.dataset.actorScenario = def.id;
        state.actorEl.dataset.actorTone = state.tone;
      }
      if (state.captionEl) {
        state.captionEl.textContent = def.label;
      }
      if (state.toggleBtn) {
        state.toggleBtn.textContent = state.pinned ? '取消驻场' : '回窗';
      }
      syncBubble(def.id, bubbleText || def.bubble || state.caption, state.tone, true);

      const rig = state.stageRig;
      if (rig) {
        rig.setExpression(def.expression);
        rig.setPose(def.pose, {instant: Boolean(instant || reducedMotionQuery.matches)});
        if (Array.isArray(def.gaze)) {
          rig.setGazeOverride(def.gaze[0], def.gaze[1]);
        } else {
          rig.setGazeOverride(null);
        }
        clearTimer('lipSyncTimer');
        if (def.lipSyncMs && !reducedMotionQuery.matches) {
          rig.setSpeakingDemo(true);
          state.lipSyncTimer = window.setTimeout(() => {
            state.lipSyncTimer = 0;
            if (state.stageRig && !state.destroyed) {
              state.stageRig.setSpeakingDemo(false);
              state.stageRig.setLipSync(0);
            }
          }, def.lipSyncMs);
        } else {
          rig.setSpeakingDemo(false);
          rig.setLipSync(0);
        }
      }
    }

    function deployToCorridor(decision) {
      clearTimer('cooldownTimer');
      const wasLeapingBack = state.phase === 'leaping-back';
      if (wasLeapingBack) {
        clearTimer('leapTimer');
        cancelLeapAnim();
      }

      // Anti-double-body invariant: dock rim hides immediately when composer-top stage deploys
      state.napActive = false;
      window.avalonComposerMascot?.setNapMode?.(false);
      window.avalonComposerMascot?.setDeployed?.(true);

      const wasDocked = !state.deployed;
      state.deployed = true;

      if (state.actorEl) {
        state.actorEl.hidden = false;
      }
      if (document.body?.dataset) document.body.dataset.saberStageActive = '1';
      const rig = resumeStageRig();

      const skipLeap = Boolean(decision.instant || reducedMotionQuery.matches || !wasDocked || wasLeapingBack);
      if (skipLeap) {
        if (state.phase === 'leaping-out' && !decision.instant && !wasLeapingBack) {
          // Keep 320ms rise arc smooth while updating target scenario metadata & bubble immediately
          const nextDef = SCENARIOS[decision.scenario] || SCENARIOS.standby;
          state.scenario = nextDef.id;
          state.expression = nextDef.expression;
          state.caption = decision.caption || nextDef.caption;
          state.tone = nextDef.tone || 'neutral';
          if (state.actorEl) {
            state.actorEl.dataset.actorScenario = nextDef.id;
            state.actorEl.dataset.actorTone = state.tone;
          }
          if (state.captionEl) state.captionEl.textContent = nextDef.label;
          syncBubble(nextDef.id, decision.bubble || nextDef.bubble || state.caption, state.tone, true);
          return;
        }
        clearTimer('leapTimer');
        cancelLeapAnim();
        state.phase = 'active';
        if (state.actorEl) state.actorEl.dataset.actorPhase = 'active';
        applyStagePoseAndCaption(decision.scenario, decision.caption, decision.instant, decision.bubble);
        return;
      }

      // Play 320ms in-place rise from composer rim directly above the chat input
      cancelLeapAnim();
      const targetDef = SCENARIOS[decision.scenario] || SCENARIOS.leap;
      state.phase = 'leaping-out';
      state.scenario = targetDef.id;
      state.pose = 'leap';
      state.expression = targetDef.expression;
      state.caption = decision.caption || targetDef.caption;
      state.tone = targetDef.tone || 'gold';
      if (state.actorEl) {
        state.actorEl.dataset.actorPhase = 'leaping-out';
        state.actorEl.dataset.actorScenario = targetDef.id;
        state.actorEl.dataset.actorTone = state.tone;
        if (typeof state.actorEl.animate === 'function') {
          state.leapAnim = state.actorEl.animate(
            [
              {opacity: 0.2, transform: 'translate3d(0px, 30px, 0px) scale(0.84)'},
              {opacity: 1, transform: 'translate3d(0px, -10px, 0px) scale(1.03)', offset: 0.58},
              {opacity: 1, transform: 'translate3d(0px, 0px, 0px) scale(1)'},
            ],
            {duration: LEAP_DURATION_MS, easing: 'cubic-bezier(0.22, 1, 0.36, 1)', fill: 'none'},
          );
        }
      }
      if (state.captionEl) state.captionEl.textContent = targetDef.label;
      if (state.toggleBtn) state.toggleBtn.textContent = state.pinned ? '取消驻场' : '回窗';
      syncBubble(targetDef.id, decision.bubble || targetDef.bubble || state.caption, state.tone, true);
      if (rig) {
        rig.setExpression('happy');
        rig.setPose('leap', {instant: true});
      }

      clearTimer('leapTimer');
      state.leapTimer = window.setTimeout(() => {
        state.leapTimer = 0;
        state.leapAnim = null;
        if (state.destroyed || !state.deployed) return;
        state.phase = 'active';
        if (state.actorEl) state.actorEl.dataset.actorPhase = 'active';
        const latest = resolveDesiredDecision(nowMs(), state.suppressed);
        if (SCENARIOS[latest.scenario]?.zone === 'deployed' || latest.scenario === 'leap') {
          applyStagePoseAndCaption(latest.scenario, latest.caption || decision.caption, false, latest.bubble || decision.bubble);
          dispatchDirectorEvent('avalon:saber-director-state', getState());
        } else {
          evaluate();
        }
      }, LEAP_DURATION_MS);
    }

    function finalizeDockToRim(dockedScenarioId, caption) {
      clearTimer('leapTimer');
      clearTimer('cooldownTimer');
      cancelLeapAnim();
      state.deployed = false;
      state.phase = 'docked';
      if (state.actorEl) {
        state.actorEl.hidden = true;
        state.actorEl.dataset.actorPhase = 'docked';
        state.actorEl.dataset.actorScenario = dockedScenarioId;
      }
      syncBubble('', '', 'neutral', false);
      if (document.body?.dataset) delete document.body.dataset.saberStageActive;
      suspendStageRig();

      const def = SCENARIOS[dockedScenarioId] || SCENARIOS.idle;
      state.scenario = def.id;
      state.pose = def.pose;
      state.expression = def.expression;
      state.caption = caption || def.caption;
      state.tone = def.tone || 'neutral';
      state.napActive = def.id === 'nap';

      window.avalonComposerMascot?.setDeployed?.(false);
      window.avalonComposerMascot?.setNapMode?.(state.napActive);
      scheduleNapCheck(nowMs());
      dispatchDirectorEvent('avalon:saber-director-state', getState());
    }

    function returnToRim(dockedScenarioId = 'idle', caption = SCENARIOS.idle.caption, opts = {}) {
      const immediate = Boolean(opts.immediate || reducedMotionQuery.matches || !state.deployed);
      if (immediate) {
        finalizeDockToRim(dockedScenarioId, caption);
        return;
      }
      if (state.phase === 'leaping-back') return;
      clearTimer('cooldownTimer');
      clearTimer('leapTimer');
      cancelLeapAnim();
      state.phase = 'leaping-back';
      syncBubble('', '', 'neutral', false);
      if (state.actorEl) {
        state.actorEl.dataset.actorPhase = 'leaping-back';
        state.actorEl.dataset.actorScenario = 'leap';
        if (typeof state.actorEl.animate === 'function') {
          state.leapAnim = state.actorEl.animate(
            [
              {opacity: 1, transform: 'translate3d(0px, 0px, 0px) scale(1)'},
              {opacity: 0.92, transform: 'translate3d(0px, -8px, 0px) scale(0.96)', offset: 0.42},
              {opacity: 0, transform: 'translate3d(0px, 30px, 0px) scale(0.82)'},
            ],
            {duration: LEAP_DURATION_MS, easing: 'cubic-bezier(0.22, 1, 0.36, 1)', fill: 'none'},
          );
        }
      }
      if (state.stageRig) {
        state.stageRig.setExpression('calm');
        state.stageRig.setPose('leap', {instant: true});
      }
      state.leapTimer = window.setTimeout(() => {
        state.leapTimer = 0;
        state.leapAnim = null;
        if (state.destroyed) return;
        finalizeDockToRim(dockedScenarioId, caption);
      }, LEAP_DURATION_MS);
    }

    function scheduleNapCheck(ts = nowMs()) {
      clearTimer('napTimer');
      if (state.destroyed || state.deployed || state.napActive || document.hidden) return;
      if (state.manualScenario) return;
      const elapsed = Math.max(0, ts - state.lastInteractionAt);
      const remaining = Math.max(50, NAP_IDLE_MS - elapsed);
      state.napTimer = window.setTimeout(() => {
        state.napTimer = 0;
        if (state.destroyed || state.deployed || document.hidden) return;
        if ((nowMs() - state.lastInteractionAt) >= NAP_IDLE_MS) {
          state.napActive = true;
          evaluate();
        } else {
          scheduleNapCheck();
        }
      }, remaining);
    }

    function evaluate(opts = {}) {
      if (state.destroyed) return getState();
      const ts = nowMs();
      const suppressed = isStageSuppressed(Boolean(state.manualScenario?.forceStage));
      const decision = resolveDesiredDecision(ts, suppressed);
      const def = SCENARIOS[decision.scenario] || SCENARIOS.idle;
      const wantsStage = def.zone === 'deployed' || def.zone === 'transition';
      state.suppressed = suppressed;
      if (document.documentElement?.dataset) {
        document.documentElement.dataset.directorSuppressed = suppressed ? '1' : '0';
      }

      if (suppressed) {
        clearTimer('cooldownTimer');
        const dockedId = (def.zone === 'docked' || def.id === 'typing') ? def.id : 'idle';
        const dockedCap = def.id === 'typing'
          ? DOCKED_TYPING_CAPTION
          : (def.zone === 'docked' ? decision.caption : SCENARIOS.idle.caption);
        if (state.deployed) {
          returnToRim(dockedId, dockedCap, {immediate: true});
        } else {
          state.scenario = def.id;
          state.pose = def.id === 'typing' ? 'idle' : def.pose;
          state.expression = def.expression;
          state.caption = def.id === 'typing' ? DOCKED_TYPING_CAPTION : decision.caption;
          state.tone = def.tone || 'neutral';
          state.napActive = def.id === 'nap';
          syncBubble('', '', 'neutral', false);
          window.avalonComposerMascot?.setDeployed?.(false);
          window.avalonComposerMascot?.setNapMode?.(state.napActive);
          if (!wantsStage) scheduleNapCheck(ts);
          dispatchDirectorEvent('avalon:saber-director-state', getState());
        }
        scheduleNextPulseReeval(ts);
        return getState();
      }

      if (wantsStage && !state.dismissedUntilSignal) {
        deployToCorridor(decision);
      } else if (state.deployed) {
        // Hysteresis cooldown: wait 2.5s when workload auto-clears so rapid SSE bursts never thrash
        if (opts.forceImmediateDock || decision.instant || state.dismissedUntilSignal || state.manualScenario) {
          returnToRim(def.id, decision.caption, {immediate: Boolean(opts.forceImmediateDock || decision.instant)});
        } else if (!state.cooldownTimer && state.phase !== 'leaping-back') {
          const prevWasTyping = state.scenario === 'typing';
          if (state.phase === 'active') {
            applyStagePoseAndCaption(
              'standby',
              prevWasTyping ? '笔记收好啦，片刻后回窗陪伴…' : '任务已收尾，片刻后回窗陪伴…',
              false,
              prevWasTyping ? '记好啦，稍后回窗陪伴…' : '已收尾，片刻后回窗…',
            );
          }
          state.cooldownTimer = window.setTimeout(() => {
            state.cooldownTimer = 0;
            if (state.destroyed) return;
            const recheck = resolveDesiredDecision(nowMs());
            const reDef = SCENARIOS[recheck.scenario] || SCENARIOS.idle;
            if (reDef.zone === 'docked' && !state.pinned) {
              returnToRim(reDef.id, recheck.caption, {immediate: false});
            } else {
              evaluate();
            }
          }, COOLDOWN_MS);
        }
      } else {
        // Stay docked on composer rim
        state.scenario = def.id;
        state.pose = def.pose;
        state.expression = def.expression;
        state.caption = decision.caption;
        state.tone = def.tone || 'neutral';
        state.napActive = def.id === 'nap';
        syncBubble('', '', 'neutral', false);
        window.avalonComposerMascot?.setDeployed?.(false);
        window.avalonComposerMascot?.setNapMode?.(state.napActive);
        scheduleNapCheck(ts);
      }

      scheduleNextPulseReeval(ts);
      dispatchDirectorEvent('avalon:saber-director-state', getState());
      return getState();
    }

    function addPulse(scenarioId, durationMs, caption = '', bubble = '') {
      if (state.dismissedUntilSignal) return;
      const ts = nowMs();
      const prev = state.pulses.get(scenarioId);
      const nextExp = ts + Math.max(200, Number(durationMs) || 2000);
      state.pulses.set(scenarioId, {
        expiresAt: prev ? Math.max(prev.expiresAt, nextExp) : nextExp,
        caption: caption || prev?.caption || SCENARIOS[scenarioId]?.caption || '',
        bubble: bubble || caption || prev?.bubble || SCENARIOS[scenarioId]?.bubble || '',
      });
    }

    function markInteraction() {
      state.lastInteractionAt = nowMs();
      if (state.napActive) {
        state.napActive = false;
        window.avalonComposerMascot?.setNapMode?.(false);
        evaluate();
      } else if (!state.deployed) {
        scheduleNapCheck(state.lastInteractionAt);
      }
    }

    function handleSignal(detail = {}) {
      if (!detail || typeof detail !== 'object') return;
      const kind = String(detail.kind || '').trim();
      const topic = String(detail.topic || '').trim();
      const payload = detail.payload && typeof detail.payload === 'object' ? detail.payload : detail;
      const ts = nowMs();

      // Wake from nap on explicit interaction / work signal
      if (kind === 'user.wake') {
        markInteraction();
        return;
      }
      if (kind === 'user.typing') {
        state.lastInteractionAt = ts;
        state.napActive = false;
        const hasLen = typeof detail.length === 'number' && Number.isFinite(detail.length);
        const nextLen = hasLen ? Math.max(0, Math.floor(detail.length)) : state.typingLength;
        state.typingLength = nextLen;
        if (hasLen && nextLen <= 0) {
          state.typingUntil = 0;
        } else {
          state.dismissedUntilSignal = false;
          state.typingUntil = ts + TYPING_HOLD_MS;
        }
        window.avalonComposerMascot?.setNapMode?.(false);
        evaluate();
        return;
      }

      // Background SSE, layout, progress and sync receipts must not undo 回窗.
      const effectiveTopic = topic || kind;
      const taskId = String(payload.task_id || payload.id || '');
      const taskStatus = String(payload.status || payload.state || '').toLowerCase();
      const newTask = (effectiveTopic === 'task.created' || effectiveTopic === 'task.retried'
        || effectiveTopic === 'task.claimed') && (!taskId || !state.activeTaskIds.has(taskId));
      const newWork = newTask || (kind === 'request.start' && !state.inFlight.has(detail.key))
        || (kind === 'commander.busy' && detail.busy && !state.commanderBusy)
        || effectiveTopic === 'envelope.ready' || effectiveTopic === 'handoff.created'
        || effectiveTopic === 'roundtable.command_discuss' || effectiveTopic === 'roundtable.orchestrated';
      const needsOwner = ['task.decided', 'task.failed', 'task.disputed', 'pairing.requested',
        'pair.request', 'pairing.sas', 'pair.sas', 'allowance.critical', 'roundtable.signoff_requested',
        'roundtable.draft_proposed', 'roundtable.turn_pending', 'roundtable.pending_turn',
        'roundtable.mention_pending_confirm'].includes(effectiveTopic)
        || (effectiveTopic === 'roundtable.turn' && payload.approval_state === 'pending_principal')
        || (['task.updated', 'saber.updated'].includes(effectiveTopic)
          && ['failed', 'awaiting_human_gate', 'clarification', 'decision'].includes(taskStatus));
      if (newWork || needsOwner) {
        state.dismissedUntilSignal = false;
        state.napActive = false;
      }

      // 1. In-flight request lifecycle hooks
      if (kind === 'request.start') {
        const key = String(detail.key || `req-${++state.inFlightSeq}`);
        if (key === 'composer-send' || key === 'hero-new-thread') {
          state.typingUntil = 0;
          state.typingLength = 0;
        }
        const sc = SCENARIOS[detail.scenario] ? detail.scenario : 'note';
        state.inFlight.set(key, {scenario: sc, label: String(detail.label || ''), startedAt: ts});
        evaluate();
        return;
      }
      if (kind === 'request.end') {
        const key = String(detail.key || '');
        if (key) state.inFlight.delete(key);
        if (detail.ok === false || detail.error) {
          addPulse('guard', GUARD_HOLD_MS, String(detail.label || '请求异常，星盾警戒中'));
        } else if (detail.doneScenario && SCENARIOS[detail.doneScenario]) {
          addPulse(detail.doneScenario, Number(detail.holdMs || 2400), String(detail.label || ''));
        }
        evaluate();
        return;
      }

      // 2. Commander busy state hooks
      if (kind === 'commander.busy') {
        state.commanderBusy = Boolean(detail.busy);
        if (!state.commanderBusy && detail.error) {
          addPulse('guard', GUARD_HOLD_MS, String(detail.label || '统筹下达失败，星盾警戒中'));
        } else if (!state.commanderBusy && detail.runStatus) {
          const rs = String(detail.runStatus).toLowerCase();
          if (rs === 'awaiting_human_gate') addPulse('gate', 3600, '统筹指令等待机主拍板确认');
          else if (rs === 'failed' || rs === 'revoked') addPulse('guard', GUARD_HOLD_MS, '统筹指令执行失败');
          else if (rs === 'completed' || rs === 'succeeded') addPulse('report', REPORT_HOLD_MS, '统筹回执已送达！');
        }
        evaluate();
        return;
      }

      // 3. Direct scenario pulse hooks (dispatch / spawn / error / envelope)
      if (kind === 'pulse' && detail.scenario && SCENARIOS[detail.scenario]) {
        addPulse(detail.scenario, Number(detail.durationMs || 2400), String(detail.caption || ''));
        evaluate();
        return;
      }

      // 4. Unified SSE topic routing (exact activity signal table)
      if (effectiveTopic === 'task.created' || effectiveTopic === 'task.retried') {
        if (taskId) state.activeTaskIds.add(taskId);
        addPulse('command', 2400, '星环调度 · 新任务已派发');
      } else if (effectiveTopic === 'task.claimed' || effectiveTopic === 'task.updated') {
        if (taskId) {
          if (TERMINAL_TASK_STATUSES.has(taskStatus)) state.activeTaskIds.delete(taskId);
          else if (!taskStatus || ACTIVE_TASK_STATUSES.has(taskStatus)) state.activeTaskIds.add(taskId);
        }
        if (taskStatus === 'failed') addPulse('guard', GUARD_HOLD_MS, '任务执行失败，星盾警戒中');
        else if (taskStatus === 'completed' || taskStatus === 'succeeded') addPulse('report', REPORT_HOLD_MS, '任务已完成，请验收！');
        else if (taskStatus === 'awaiting_human_gate' || taskStatus === 'clarification' || taskStatus === 'decision') {
          addPulse('gate', 3600, '任务需要机主澄清或拍板');
        }
      } else if (effectiveTopic === 'task.completed' || effectiveTopic === 'task.succeeded' || effectiveTopic === 'task.accepted') {
        if (taskId) state.activeTaskIds.delete(taskId);
        addPulse('report', REPORT_HOLD_MS, effectiveTopic === 'task.accepted' ? '任务已签收完成！' : '任务完成，请验收！');
      } else if (effectiveTopic === 'task.cancelled') {
        if (taskId) state.activeTaskIds.delete(taskId);
      } else if (effectiveTopic === 'task.failed' || effectiveTopic === 'task.disputed') {
        if (taskId) state.activeTaskIds.delete(taskId);
        addPulse('guard', GUARD_HOLD_MS, effectiveTopic === 'task.disputed' ? '任务标为争议，星盾警戒中' : '任务执行失败，星盾警戒中');
      } else if (effectiveTopic === 'task.decided') {
        const dType = String(payload.kind || payload.decision_kind || payload.type || '').toLowerCase();
        if (dType === 'decision' || dType === 'clarification' || !dType) {
          addPulse('gate', 3600, '收到待拍板/澄清事项，请机主查看');
        }
      } else if (effectiveTopic === 'message.created') {
        const myId = String(window.avalonAppBridge?.getMe?.()?.id || '').toLowerCase();
        const actor = String(payload.actor || '').trim();
        const msgKind = String(payload.kind || payload.message_kind || '').toLowerCase();
        if (msgKind === 'system' || actor.toLowerCase() === 'relay' || actor.toLowerCase() === 'system') {
          // Ignore pure system notices so they do not hijack active animations
        } else if (actor && myId && actor.toLowerCase() !== myId) {
          const actorName = resolveActorName(payload, false);
          if (msgKind === 'receipt' || msgKind === 'verified') {
            addPulse('report', REPORT_HOLD_MS, `${actorName} 已送达回执！`, `${actorName} 回执已送达！`);
          } else {
            addPulse('command', COMMAND_DISCUSS_HOLD_MS, `星环指挥 · ${actorName} 正在讨论`, `指挥 ${actorName} 讨论中…`);
          }
        } else {
          state.typingUntil = 0;
          state.typingLength = 0;
          addPulse('note', 2000, '消息已记录到原帖', '已记入讨论记录');
        }
      } else if (effectiveTopic === 'thread.participant_added') {
        if (!payload.already_joined) {
          const actorName = resolveActorName(payload, true);
          addPulse('command', COMMAND_DISCUSS_HOLD_MS, `已拉入 ${actorName} 加入讨论`, `指挥 ${actorName} 入席讨论…`);
        }
      } else if (effectiveTopic === 'saber.updated') {
        const sub = String(payload.kind || payload.action || payload.category || payload.event || '').toLowerCase();
        const runSt = String(payload.status || payload.run_status || '').toLowerCase();
        if (runSt === 'failed' || runSt === 'revoked') {
          addPulse('guard', GUARD_HOLD_MS, 'Saber 统筹异常，星盾警戒中');
        } else if (runSt === 'awaiting_human_gate') {
          addPulse('gate', 3600, 'Saber 统筹等待机主拍板');
        } else if (sub.includes('memory') || sub.includes('reflection')) {
          addPulse('note', 2400, '正在整理并归档长期记忆…', '整理归档记忆中…');
        } else if (sub.includes('heartbeat')) {
          // A presence heartbeat is not a command.
        } else if (sub.includes('command')) {
          addPulse('command', 2400, '星环指令同步中…', '星环指令同步中…');
        } else {
          addPulse('read', 2200, 'Saber 统筹状态更新中…', '研判统筹状态中…');
        }
      } else if (effectiveTopic.startsWith('handoff.') || effectiveTopic === 'envelope.ready') {
        addPulse('note', 2400, effectiveTopic === 'envelope.ready' ? '新交接信封已送达，整理记录中…' : '结构化交接单整理记录中…', '整理交接记录中…');
      } else if (effectiveTopic === 'roundtable.finalized') {
        addPulse('report', REPORT_HOLD_MS, '圆桌结论已定稿！', '圆桌结论已定稿！');
      } else if (effectiveTopic === 'roundtable.concluded') {
        if (Number(payload.conclusion_revision || 0) > 0 && payload.status !== 'converged') {
          addPulse('gate', 3600, '圆桌结论草案待机主签收', '圆桌结论待签收');
        } else {
          addPulse('report', REPORT_HOLD_MS, '圆桌研讨已收敛完成！', '圆桌研讨已收敛！');
        }
      } else if (effectiveTopic === 'roundtable.signoff_requested' || effectiveTopic === 'roundtable.draft_proposed'
                 || effectiveTopic === 'roundtable.turn_pending' || effectiveTopic === 'roundtable.pending_turn'
                 || effectiveTopic === 'roundtable.mention_pending_confirm') {
        addPulse('gate', 3600, '圆桌事项等待机主拍板签收', '圆桌事项待拍板');
      } else if (effectiveTopic === 'roundtable.turn') {
        if (String(payload.approval_state || '').toLowerCase() === 'pending_principal') {
          addPulse('gate', 3600, '圆桌协作者草稿待机主放行', '协作者草稿待放行');
        } else {
          const actorName = resolveActorName(payload, false);
          addPulse('command', COMMAND_DISCUSS_HOLD_MS, `星环指挥 · ${actorName} 圆桌发言中`, `指挥 ${actorName} 讨论中…`);
        }
      } else if (effectiveTopic === 'roundtable.orchestrated' || effectiveTopic === 'roundtable.command_discuss') {
        addPulse('command', COMMAND_DISCUSS_HOLD_MS, '星环指挥 · 圆桌多方协同研讨中', '星环指挥多方讨论中…');
      } else if (effectiveTopic === 'roundtable.verified') {
        addPulse('sword', 2400, '沙箱核验已完成', '沙箱核验完成');
      } else if (effectiveTopic === 'roundtable.spawned') {
        addPulse('command', COMMAND_DISCUSS_HOLD_MS, '圆桌已转派协作任务', '正在转派协作任务…');
      } else if (effectiveTopic === 'pairing.requested' || effectiveTopic === 'pair.request' || effectiveTopic === 'pairing.sas' || effectiveTopic === 'pair.sas') {
        addPulse('gate', 3800, '收到设备配对校验请求');
      } else if (effectiveTopic === 'sync.applied' || effectiveTopic === 'sync.updated') {
        addPulse('report', REPORT_HOLD_MS, '跨机同步回执已送达！');
      } else if (effectiveTopic === 'allowance.critical') {
        state.allowanceCritical = true;
        addPulse('guard', GUARD_HOLD_MS, '订阅额度告急，星盾警戒中');
      } else if (effectiveTopic === 'allowance.updated') {
        state.allowanceCritical = false;
      }

      evaluate();
    }

    function triggerScenario(scenarioId, opts = {}) {
      const clean = SCENARIOS[scenarioId] ? scenarioId : 'idle';
      clearTimer('manualTimer');
      clearTimer('cooldownTimer');
      state.dismissedUntilSignal = false;
      const holdMs = Number(opts.holdMs || 0);
      state.manualScenario = {
        id: clean,
        caption: typeof opts.caption === 'string' && opts.caption ? opts.caption : SCENARIOS[clean].caption,
        bubble: typeof opts.bubble === 'string' && opts.bubble ? opts.bubble : SCENARIOS[clean].bubble,
        forceStage: Boolean(opts.forceStage),
        instant: Boolean(opts.instant),
        until: holdMs > 0 ? nowMs() + holdMs : 0,
      };
      if (clean === 'nap') {
        state.napActive = true;
      } else if (clean === 'typing') {
        state.typingUntil = nowMs() + (holdMs > 0 ? holdMs : TYPING_HOLD_MS);
      }
      if (holdMs > 0) {
        state.manualTimer = window.setTimeout(() => {
          state.manualTimer = 0;
          clearScenario();
        }, holdMs);
      }
      return evaluate({forceImmediateDock: Boolean(opts.instant)});
    }

    function clearScenario() {
      clearTimer('manualTimer');
      state.manualScenario = null;
      state.napActive = false;
      return evaluate();
    }

    function setPinned(nextPinned) {
      const flag = Boolean(nextPinned);
      state.pinned = flag;
      if (flag) state.dismissedUntilSignal = false;
      else if (state.deployed) {
        state.dismissedUntilSignal = true;
        state.pulses.clear();
        state.manualScenario = null;
        state.typingUntil = 0;
        clearTimer('manualTimer');
        clearTimer('cooldownTimer');
      }
      return evaluate();
    }

    function togglePinned() {
      return setPinned(!state.pinned);
    }

    function getState() {
      const rigDiag = state.stageRig ? state.stageRig.getDiagnostics() : null;
      return {
        phase: state.phase,
        deployed: state.deployed,
        pinned: state.pinned,
        suppressed: state.suppressed,
        scenario: state.scenario,
        pose: state.pose,
        expression: state.expression,
        caption: state.caption,
        bubble: state.bubble,
        tone: state.tone,
        napActive: state.napActive,
        activeTaskCount: collectLiveActiveTaskIds().size,
        inFlightCount: state.inFlight.size,
        rigBackend: rigDiag ? rigDiag.rendererMode : 'inactive',
        rigFps: rigDiag ? rigDiag.fps : 0,
        activeWebGL2Contexts: window.AvalonStarlightRig?.getActiveWebGL2ContextCount?.() ?? 0,
        mascotDeployed: Boolean(window.avalonComposerMascot?.isDeployed?.()),
      };
    }

    function bindDomAndEvents() {
      if (state.mounted) return;
      state.mounted = true;
      state.actorEl = document.getElementById('saber-stage-actor');
      state.bubbleEl = document.getElementById('saber-stage-bubble');
      state.bubbleTextEl = document.getElementById('saber-stage-bubble-text');
      state.hitEl = document.getElementById('saber-stage-actor-hit');
      state.glCanvas = document.getElementById('saber-stage-actor-canvas');
      state.c2dCanvas = document.getElementById('saber-stage-actor-2d');
      state.captionEl = document.getElementById('saber-stage-actor-caption');
      state.toggleBtn = document.getElementById('saber-stage-actor-toggle');

      state.abort = typeof AbortController === 'function' ? new AbortController() : null;
      const sig = state.abort ? {signal: state.abort.signal} : undefined;
      const passiveSig = state.abort ? {passive: true, signal: state.abort.signal} : {passive: true};

      window.addEventListener('avalon:saber-signal', ev => handleSignal(ev?.detail || {}), sig);
      window.addEventListener('avalon:mascot-pat', () => markInteraction(), sig);
      window.addEventListener('avalon:sync-pulse', ev => {
        const topic = ev?.detail?.topic || 'sync.applied';
        if (topic === 'sync.applied') handleSignal({topic: 'sync.applied', payload: ev?.detail || {}});
      }, sig);

      window.addEventListener('offline', () => {
        state.offlineAlert = true;
        evaluate();
      }, sig);
      window.addEventListener('online', () => {
        state.offlineAlert = false;
        evaluate();
      }, sig);

      // 90s idle nap detector (passive, zero overhead)
      for (const evName of ['pointerdown', 'keydown', 'input']) {
        document.addEventListener(evName, () => markInteraction(), passiveSig);
      }

      window.addEventListener('resize', () => evaluate(), passiveSig);
      document.addEventListener('visibilitychange', () => {
        if (document.hidden) {
          clearTimer('napTimer');
          if (state.stageRig) suspendStageRig();
        } else {
          markInteraction();
          evaluate();
        }
      }, sig);

      // Pointer gaze & direct pat interaction on corridor stage
      window.addEventListener('pointermove', ev => {
        if (!state.deployed || !state.stageRig || !state.actorEl || state.actorEl.hidden) return;
        const curDef = SCENARIOS[state.scenario];
        if (curDef?.gaze) return;
        const r = state.actorEl.getBoundingClientRect();
        if (!r || !r.width || !r.height) return;
        const nx = Math.max(-1, Math.min(1, ((ev.clientX - r.left) / r.width - 0.5) * 1.4));
        const ny = Math.max(-1, Math.min(1, ((ev.clientY - r.top) / r.height - 0.42) * 1.4));
        state.stageRig.setGaze(nx, ny);
      }, passiveSig);

      if (state.hitEl) {
        const handlePat = ev => {
          markInteraction();
          if (!state.stageRig) return;
          const zone = (typeof ev?.clientX === 'number' && typeof ev?.clientY === 'number')
            ? (state.stageRig.hitTest(ev.clientX, ev.clientY) || 'head')
            : 'head';
          state.stageRig.triggerPat(zone);
        };
        state.hitEl.addEventListener('click', handlePat, sig);
        state.hitEl.addEventListener('keydown', ev => {
          if (ev.key === 'Enter' || ev.key === ' ') {
            ev.preventDefault();
            handlePat(null);
          }
        }, sig);
      }

      if (state.toggleBtn) {
        state.toggleBtn.addEventListener('click', ev => {
          ev.stopPropagation();
          markInteraction();
          setPinned(false);
        }, sig);
      }

      // Observe drawer / modal / workspace visibility (including dynamically appended <dialog> modals)
      if (typeof MutationObserver === 'function') {
        const attrOpts = {attributes: true, attributeFilter: ['hidden', 'class', 'data-sanctuary', 'data-sanctuary-tab', 'data-docked', 'data-drawer', 'data-details', 'data-view', 'open']};
        const dialogs = typeof document.querySelectorAll === 'function' ? [...document.querySelectorAll('dialog')] : [];
        const targets = [
          document.querySelector('.layout'),
          document.getElementById('workspace'),
          document.getElementById('discussion-view'),
          document.getElementById('sanctuary-stage'),
          document.getElementById('task-rail'),
          document.getElementById('task-fields'),
          ...dialogs,
        ].filter(Boolean);
        state.layoutObserver = new MutationObserver(() => evaluate());
        for (const node of targets) {
          state.layoutObserver.observe(node, attrOpts);
        }
        if (document.documentElement) {
          try {
            state.layoutObserver.observe(document.documentElement, {attributes: true, attributeFilter: ['data-brand-assets-mode']});
          } catch { /* ignore */ }
        }
        if (document.body) {
          state.bodyDialogObserver = new MutationObserver(mutations => {
            let needEval = false;
            for (const m of mutations) {
              for (const n of m.addedNodes || []) {
                if (n && String(n.tagName || '').toUpperCase() === 'DIALOG') {
                  try { state.layoutObserver.observe(n, {attributes: true, attributeFilter: ['open']}); } catch { /* ignore */ }
                  needEval = true;
                }
              }
              for (const n of m.removedNodes || []) {
                if (n && String(n.tagName || '').toUpperCase() === 'DIALOG') needEval = true;
              }
            }
            if (needEval) evaluate();
          });
          state.bodyDialogObserver.observe(document.body, {childList: true});
        }
      }

      if (window.AvalonAssetManifest?.ready) {
        window.AvalonAssetManifest.ready().then(() => {
          if (!state.destroyed && isMinimalBrandAssetsMode()) {
            evaluate({forceImmediateDock: true});
          }
        }).catch(() => {});
      }

      scheduleNapCheck();
      evaluate();
    }

    function destroy() {
      if (state.destroyed) return;
      state.destroyed = true;
      for (const k of ['cooldownTimer', 'leapTimer', 'lipSyncTimer', 'pulseTickTimer', 'napTimer', 'typingTimer', 'manualTimer']) {
        clearTimer(k);
      }
      cancelLeapAnim();
      if (state.abort) {
        state.abort.abort();
        state.abort = null;
      }
      if (state.layoutObserver) {
        state.layoutObserver.disconnect();
        state.layoutObserver = null;
      }
      if (state.bodyDialogObserver) {
        state.bodyDialogObserver.disconnect();
        state.bodyDialogObserver = null;
      }
      if (state.stageRig) {
        state.stageRig.destroy();
        state.stageRig = null;
      }
      if (state.actorEl) state.actorEl.hidden = true;
      if (document.body?.dataset) delete document.body.dataset.saberStageActive;
      window.avalonComposerMascot?.setDeployed?.(false);
      window.avalonComposerMascot?.setNapMode?.(false);
    }

    return Object.freeze({
      mount: bindDomAndEvents,
      destroy,
      getState,
      getScenarios: () => SCENARIO_ORDER.map(id => ({...SCENARIOS[id]})),
      triggerScenario,
      clearScenario,
      setPinned,
      togglePinned,
      emitSignal: handleSignal,
      evaluateNow: () => evaluate(),
      markInteraction,
      SCENARIOS,
      CONSTANTS: Object.freeze({
        WIDE_STAGE_MIN_PX,
        LEAP_DURATION_MS,
        COOLDOWN_MS,
        NAP_IDLE_MS,
        TYPING_HOLD_MS,
        COMMAND_DISCUSS_HOLD_MS,
        REPORT_HOLD_MS,
        REPORT_LIPSYNC_MS,
        GUARD_HOLD_MS,
      }),
    });
  }

  const director = createDirector();
  window.AvalonSaberDirector = director;

  if (!isStandaloneOverlay()) {
    if (document.readyState === 'loading') {
      document.addEventListener('DOMContentLoaded', () => director.mount(), {once: true});
    } else {
      director.mount();
    }
  }
})();
