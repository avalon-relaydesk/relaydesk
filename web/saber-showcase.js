'use strict';

/* Avalon Saber 2.5D Starlight Rig — Standalone Showcase Controller (web/saber-showcase.js)
 * Strict CSP compliant: zero inline styles, zero innerHTML, zero external URLs, zero emojis.
 */
(() => {
  const EXPR_LABELS = Object.freeze({
    calm: '平静',
    happy: '开心',
    focused: '认真',
    surprised: '惊讶',
    thinking: '思考',
    angry: '生气',
  });

  const POSE_LABELS = Object.freeze({
    idle: '站姿 (5层活人)',
    wave: '挥手 Wink',
    read: '捧书阅读',
    sword: '持圣光剑',
    sleep: '趴睡小憩',
    leap: '跃窗起跳',
    command: '星环指挥',
    note: '羽毛笔记',
    guard: '星盾警戒',
  });

  const WORKFLOW_SCRIPTS = Object.freeze({
    idle: Object.freeze({
      id: 'idle', num: '01', zone: 'docked', dockSub: 'idle', pose: 'idle', expr: 'calm',
      label: '01 空闲趴窗', status: '01 · 空闲趴窗 · 2D 骑士头 + 2D 骑士手套轻呼吸陪伴',
      composerText: '模拟聊天输入框 · 发消息到原帖…', composerPill: '趴窗陪伴', tone: 'neutral',
    }),
    typing: Object.freeze({
      id: 'typing', num: '02', zone: 'docked', dockSub: 'typing', pose: 'idle', expr: 'focused',
      label: '02 专注看字', status: '02 · 专注看字 · 双手稳抓窗沿 · 专注看着你输入',
      composerText: '正在输入：请帮我复核第二阶段回归测试结果|', composerPill: '专注看字', tone: 'neutral',
    }),
    nap: Object.freeze({
      id: 'nap', num: '03', zone: 'docked', dockSub: 'nap', pose: 'sleep', expr: 'calm',
      label: '03 90s 小憩', status: '03 · 90s 小憩 · 闭眼打盹 + 柔和星辉 Zzz',
      composerText: '90 秒无交互 · 轻触窗沿或输入即刻唤醒', composerPill: '小憩中', tone: 'neutral',
    }),
    leap: Object.freeze({
      id: 'leap', num: '04', zone: 'deployed', dockSub: 'idle', pose: 'leap', expr: 'happy',
      label: '04 跃窗起跳', status: '04 · 跃窗起跳 · 窗沿同步隐去，320ms 星轨跃出（零分身）',
      composerText: '模拟聊天输入框 · 窗沿已隐去（绝不分身）', composerPill: '已跃出', tone: 'neutral',
    }),
    note: Object.freeze({
      id: 'note', num: '05', zone: 'deployed', dockSub: 'idle', pose: 'note', expr: 'focused',
      label: '05 记笔记', status: '05 · 记笔记 · 执星光羽毛笔整理记忆与交接信封',
      composerText: '记忆归档 / 交接信封整理中…', composerPill: '走廊演出', tone: 'neutral',
    }),
    read: Object.freeze({
      id: 'read', num: '06', zone: 'deployed', dockSub: 'idle', pose: 'read', expr: 'thinking',
      label: '06 捧书思考', status: '06 · 捧书思考 · 翻阅星辉典籍研判统筹与圆桌议题',
      composerText: 'Saber 统筹研判 / 圆桌思考中…', composerPill: '走廊演出', tone: 'neutral',
    }),
    command: Object.freeze({
      id: 'command', num: '07', zone: 'deployed', dockSub: 'idle', pose: 'command', expr: 'focused',
      label: '07 星环指挥', status: '07 · 星环指挥 · 金蓝星轨旋转派单与批量编排',
      composerText: '星环调度派单 · 并发编排 2 项任务', composerPill: '走廊演出', tone: 'neutral',
    }),
    sword: Object.freeze({
      id: 'sword', num: '08', zone: 'deployed', dockSub: 'idle', pose: 'sword', expr: 'focused',
      label: '08 持剑执行', status: '08 · 持剑执行 · 举圣光剑推进任务与沙箱核验',
      composerText: '任务执行中 · 企鹅挥翅助威', composerPill: '走廊演出', tone: 'neutral',
    }),
    gate: Object.freeze({
      id: 'gate', num: '09', zone: 'deployed', dockSub: 'idle', pose: 'idle', expr: 'surprised',
      label: '09 等待拍板', status: '09 · 等待拍板 · 5 层活人望向对话流提醒机主确认',
      composerText: '等待机主拍板 / 澄清确认…', composerPill: '待确认', tone: 'neutral', gaze: [-0.82, 0.04],
    }),
    report: Object.freeze({
      id: 'report', num: '10', zone: 'deployed', dockSub: 'idle', pose: 'wave', expr: 'happy',
      label: '10 挥手报捷', status: '10 · 挥手报捷 · Wink 挥手 + 720ms 口型播报 + 企鹅欢呼',
      composerText: '任务已完成，2.5s 冷静期后跃回窗沿', composerPill: '报捷', tone: 'ok', lipSyncMs: 720,
    }),
    guard: Object.freeze({
      id: 'guard', num: '11', zone: 'deployed', dockSub: 'idle', pose: 'guard', expr: 'angry',
      label: '11 星盾告警', status: '11 · 星盾告警 · 星盾法阵展开戒备 + 企鹅警惕微缩',
      composerText: '检测到执行失败或配额告急，星盾守护中', composerPill: '告警', tone: 'alert',
    }),
  });

  const AUTO_LOOP_SEQUENCE = Object.freeze([
    {id: 'idle', holdMs: 1400},
    {id: 'typing', holdMs: 1500},
    {id: 'leap', holdMs: 720},
    {id: 'command', holdMs: 1650},
    {id: 'sword', holdMs: 1700},
    {id: 'report', holdMs: 1850},
    {id: 'idle', holdMs: 1400},
  ]);

  const FORM_LABELS = Object.freeze({
    knight: '圣光骑士 Saber',
    scholar: '智慧学者 Saber',
    traveler: '星海旅人 Saber',
    explorer: '未来探索者 Saber',
    poet: '梦境诗人 Saber',
  });

  const reducedMotionQuery = typeof window.matchMedia === 'function'
    ? window.matchMedia('(prefers-reduced-motion: reduce)')
    : {matches: false};

  const state = {
    form: 'knight',
    expression: 'calm',
    pose: 'idle',
    background: 'starlight',
    zoom: 1,
    compare: false,
    gazeFollow: true,
    gazePreset: null,
    blinkAuto: true,
    blinkValue: 0,
    mouthIndex: 0,
    mouthManual: false,
    speakingDemo: false,
    renderer: 'webgl2',
    workflowActive: false,
    workflowId: null,
    autoLooping: false,
  };

  let starlightRig = null;
  let tierBRig = null;
  let miniPeekingFace = null;
  let toastTimer = 0;
  let hudTimer = 0;
  let wfLeapTimer = 0;
  let wfLipTimer = 0;
  let wfLoopTimer = 0;
  let wfTypingTimer = 0;
  let wfTypingIdx = 0;
  let wfLoopIdx = 0;

  const MINI_TYPING_DEMO_LINE = '请帮我复核第二阶段回归测试结果，确认无误后发给全员。';

  function byId(id) {
    return document.getElementById(id);
  }

  function setPressedGroup(selector, matchAttr, activeVal) {
    const nodes = document.querySelectorAll(selector);
    for (const node of nodes) {
      node.setAttribute('aria-pressed', String(node.getAttribute(matchAttr) === String(activeVal)));
    }
  }

  function showToast(msg) {
    const toast = byId('sc-interaction-toast');
    if (!toast) return;
    toast.textContent = msg;
    toast.dataset.active = '1';
    if (toastTimer) window.clearTimeout(toastTimer);
    toastTimer = window.setTimeout(() => {
      toastTimer = 0;
      toast.dataset.active = '0';
    }, 2400);
  }

  function updateStageCaption() {
    const labelEl = byId('sc-live-label');
    const pillEl = byId('sc-live-state-pill');
    const tierBadge = byId('sc-tier-badge');
    const formSub = byId('sc-form-sub');
    const tierNote = byId('sc-tier-note');
    const isTierA = state.form === 'knight';

    document.body.dataset.tier = isTierA ? 'tier-a' : 'tier-b';
    if (tierBadge) {
      tierBadge.dataset.tier = isTierA ? 'tier-a' : 'tier-b';
      tierBadge.textContent = isTierA ? 'Tier-A · 5 层脸栈与 9 姿态全骨骼' : 'Tier-B · 透明去圆框柔体微动';
    }
    if (formSub) {
      formSub.textContent = isTierA ? 'Tier-A 全骨骼' : 'Tier-B 微动';
    }
    if (tierNote) {
      tierNote.hidden = isTierA;
    }
    if (labelEl) {
      labelEl.textContent = isTierA
        ? (state.compare ? '实时 2.5D 舞台 · 1:1 原画同心盲测' : '实时 2.5D 舞台 · 圣光骑士 Saber & 星冠企鹅')
        : `实时透明舞台 · ${FORM_LABELS[state.form] || state.form} (Tier-B)`;
    }
    if (pillEl) {
      pillEl.textContent = isTierA
        ? `${POSE_LABELS[state.pose] || state.pose} · ${EXPR_LABELS[state.expression] || state.expression}`
        : 'Tier-B 去圆框柔体微动';
    }

    for (const pid of ['sc-panel-expression', 'sc-panel-pose', 'sc-panel-blink', 'sc-panel-mouth']) {
      const panel = byId(pid);
      if (panel) panel.classList.toggle('is-tier-b-dim', !isTierA);
    }

    const freezeBanner = byId('sc-freeze-banner');
    const diag = getDiagnostics();
    if (freezeBanner) {
      if (isTierA && diag.frozen) {
        freezeBanner.hidden = false;
        freezeBanner.textContent = `中间帧定格检查 · ${diag.frozenLabel || '已冻结'}`;
      } else {
        freezeBanner.hidden = true;
      }
    }
  }

  function updateHud() {
    const diag = getDiagnostics();
    const sc = state.workflowActive && state.workflowId ? WORKFLOW_SCRIPTS[state.workflowId] : null;
    const dockedLive = Boolean(sc && sc.zone === 'docked' && state.form === 'knight' && miniPeekingFace && miniPeekingFace.isReady());
    const miniDiag = dockedLive ? miniPeekingFace.getDiagnostics() : null;
    const fpsEl = byId('hud-fps');
    const glEl = byId('hud-gl');
    const bkEl = byId('hud-backend');
    const tierEl = byId('hud-tier');
    const rmEl = byId('hud-rm');
    if (fpsEl) fpsEl.textContent = String(miniDiag ? (miniDiag.fps ?? 0) : (diag.fps ?? 0));
    if (glEl) glEl.textContent = `${diag.activeWebGL2Contexts}/${diag.maxWebGL2Contexts || 2}`;
    if (bkEl) {
      bkEl.textContent = miniDiag
        ? 'Canvas 2D (趴窗)'
        : (diag.rigTier === 'tier-b'
          ? 'Canvas 2D (Tier-B)'
          : (diag.rendererMode === 'webgl2' ? 'WebGL2' : 'Canvas 2D'));
    }
    if (tierEl) tierEl.textContent = diag.rigTier === 'tier-a' ? 'Tier-A' : 'Tier-B';
    if (rmEl) rmEl.textContent = diag.reducedMotion ? '开启' : '关闭';
    setPressedGroup('[data-renderer-btn]', 'data-renderer-btn', diag.rendererMode === 'webgl2' ? 'webgl2' : 'canvas2d');
    updateStageCaption();
  }

  function ensureTierARig() {
    const glCanvas = byId('showcase-webgl-canvas');
    const c2dCanvas = byId('showcase-2d-canvas');
    if (!glCanvas || !c2dCanvas || !window.AvalonStarlightRig) return null;
    if (tierBRig) {
      tierBRig.destroy();
      tierBRig = null;
      const c2dCtx = c2dCanvas.getContext?.('2d');
      if (c2dCtx) c2dCtx.clearRect(0, 0, c2dCanvas.width, c2dCanvas.height);
    }
    if (!starlightRig) {
      starlightRig = window.AvalonStarlightRig.create(glCanvas, {
        canvas2d: c2dCanvas,
        mountMode: 'direct',
        renderer: state.renderer,
        priority: 20,
        showPenguin: true,
        compareAlign: state.compare,
        expression: state.expression,
        pose: state.pose,
        onBackendChange: () => updateHud(),
      });
      starlightRig.setDprBoost(state.zoom === 2 ? 2 : 1);
    } else {
      starlightRig.setPaused(false);
      starlightRig.setCompareAlign(state.compare);
      starlightRig.setDprBoost(state.zoom === 2 ? 2 : 1);
      starlightRig.setRendererPreference(state.renderer);
      starlightRig.syncVisibility();
    }
    return starlightRig;
  }

  function ensureTierBRig(formId) {
    const glCanvas = byId('showcase-webgl-canvas');
    const c2dCanvas = byId('showcase-2d-canvas');
    if (!glCanvas || !c2dCanvas || !window.AvalonAvatarPipeline) return null;
    if (starlightRig) {
      starlightRig.destroy();
      starlightRig = null;
    }
    glCanvas.hidden = true;
    c2dCanvas.hidden = false;
    if (!tierBRig) {
      tierBRig = window.AvalonAvatarPipeline.createAvatarRig(c2dCanvas, {
        formId,
        state: 'idle',
        variant: 'hero',
        autoDiscover: false,
      });
    } else {
      tierBRig.setForm(formId);
    }
    return tierBRig;
  }

  function setForm(nextForm) {
    const clean = FORM_LABELS[nextForm] ? nextForm : 'knight';
    if (clean !== 'knight' && state.workflowActive) exitWorkflow(false);
    state.form = clean;
    setPressedGroup('[data-form]', 'data-form', clean);
    if (clean === 'knight') {
      const rig = ensureTierARig();
      if (rig) {
        rig.setExpression(state.expression);
        rig.setPose(state.pose, {instant: true});
        if (!state.blinkAuto) rig.setBlinkOverride(state.blinkValue / 100);
        if (state.mouthManual) rig.setMouthOverride(state.mouthIndex);
        rig.setSpeakingDemo(state.speakingDemo);
      }
      showToast('已切换 · 圣光骑士 Saber (Tier-A 完整 2.5D)');
    } else {
      ensureTierBRig(clean);
      showToast(`已切换 · ${FORM_LABELS[clean]} (Tier-B 透明微动)`);
    }
    updateHud();
  }

  function leaveDockedForManualControl() {
    if (state.autoLooping) stopAutoLoop();
    if (state.workflowActive && WORKFLOW_SCRIPTS[state.workflowId]?.zone === 'docked') {
      exitWorkflow(false);
    }
  }

  function setExpression(expr) {
    leaveDockedForManualControl();
    const clean = EXPR_LABELS[expr] ? expr : 'calm';
    state.expression = clean;
    setPressedGroup('[data-expr]', 'data-expr', clean);
    if (state.form !== 'knight') setForm('knight');
    if (starlightRig) {
      if (state.pose !== 'idle') setPose('idle');
      starlightRig.setExpression(clean);
      if (!state.mouthManual && !state.speakingDemo) {
        const preset = window.AvalonStarlightRig?.EXPRESSION_PRESETS?.[clean];
        if (preset) syncMouthSliderUI(preset.mouth);
      }
    }
    updateHud();
  }

  function setPose(pose, opts = {}) {
    leaveDockedForManualControl();
    const clean = POSE_LABELS[pose] ? pose : 'idle';
    state.pose = clean;
    setPressedGroup('[data-pose]', 'data-pose', clean);
    if (state.form !== 'knight') setForm('knight');
    if (starlightRig) {
      starlightRig.setPose(clean, opts);
    }
    updateHud();
  }

  function setBackground(bg) {
    const clean = ['starlight', 'dark', 'white'].includes(bg) ? bg : 'starlight';
    state.background = clean;
    document.body.dataset.stageBg = clean;
    const deck = byId('sc-stage-deck');
    if (deck) deck.dataset.stageBg = clean;
    setPressedGroup('[data-bg]', 'data-bg', clean);
  }

  function setZoom(z) {
    const clean = Number(z) === 2 ? 2 : 1;
    if (clean === 2 && state.workflowActive) exitWorkflow(false);
    state.zoom = clean;
    document.body.dataset.zoom = String(clean);
    const deck = byId('sc-stage-deck');
    if (deck) deck.dataset.zoom = String(clean);
    setPressedGroup('[data-zoom-btn]', 'data-zoom-btn', String(clean));
    if (starlightRig && typeof starlightRig.setDprBoost === 'function') {
      starlightRig.setDprBoost(clean === 2 ? 2 : 1);
    }
    const txt = clean === 2 ? '200%' : '100%';
    const r1 = byId('sc-zoom-readout');
    const r2 = byId('sc-ref-zoom-readout');
    if (r1) r1.textContent = txt;
    if (r2) r2.textContent = txt;
  }

  function setCompare(enabled) {
    state.compare = Boolean(enabled);
    if (state.compare && state.workflowActive) exitWorkflow(false);
    document.body.dataset.compare = state.compare ? 'on' : 'off';
    const deck = byId('sc-stage-deck');
    const refFrame = byId('sc-ref-frame');
    const btn = byId('btn-compare-ref');
    if (deck) deck.dataset.compare = state.compare ? 'on' : 'off';
    if (refFrame) refFrame.hidden = !state.compare;
    if (btn) btn.setAttribute('aria-pressed', String(state.compare));
    if (starlightRig) {
      starlightRig.setCompareAlign(state.compare);
    }
    updateStageCaption();
    window.requestAnimationFrame(() => {
      if (starlightRig) {
        starlightRig._syncSize();
        starlightRig.renderOnce();
      }
      if (tierBRig) tierBRig.syncVisibility();
    });
  }

  function setGazeFollow(enabled) {
    state.gazeFollow = Boolean(enabled);
    const btn = byId('btn-gaze-follow');
    if (btn) {
      btn.setAttribute('aria-pressed', String(state.gazeFollow));
      btn.textContent = state.gazeFollow ? '自由追鼠：开' : '自由追鼠：关';
    }
    if (state.gazeFollow) {
      state.gazePreset = null;
      setPressedGroup('[data-gaze-preset]', 'data-gaze-preset', '__none__');
      if (starlightRig) starlightRig.setGazeOverride(null);
    }
  }

  function setGazePreset(preset) {
    if (preset === null) {
      setGazeFollow(true);
      return;
    }
    const map = {
      left: [-1, 0],
      center: [0, 0],
      right: [1, 0],
    };
    const vec = map[preset];
    if (!vec) return;
    state.gazePreset = preset;
    setGazeFollow(false);
    setPressedGroup('[data-gaze-preset]', 'data-gaze-preset', preset);
    if (starlightRig) {
      starlightRig.setGazeOverride(vec[0], vec[1]);
    }
    if (miniPeekingFace) {
      miniPeekingFace.setPointerTarget(vec[0], vec[1], true);
    }
    if (tierBRig) {
      tierBRig.setGaze(vec[0], vec[1]);
    }
  }

  function setBlink(val01) {
    if (val01 !== null && val01 !== undefined) leaveDockedForManualControl();
    const autoBtn = byId('btn-blink-auto');
    const slider = byId('slider-blink');
    const out = byId('out-blink');
    if (val01 === null || val01 === undefined) {
      state.blinkAuto = true;
      state.blinkValue = 0;
      if (autoBtn) {
        autoBtn.setAttribute('aria-pressed', 'true');
        autoBtn.textContent = '自动眨眼：开';
      }
      if (slider) slider.value = '0';
      if (out) out.textContent = '0%';
      if (starlightRig) starlightRig.setBlinkOverride(null);
      return;
    }
    const clamped = Math.max(0, Math.min(1, Number(val01) || 0));
    const pct = Math.round(clamped * 100);
    state.blinkAuto = false;
    state.blinkValue = pct;
    if (autoBtn) {
      autoBtn.setAttribute('aria-pressed', 'false');
      autoBtn.textContent = '自动眨眼：关';
    }
    if (slider) slider.value = String(pct);
    if (out) out.textContent = `${pct}%`;
    if (state.form !== 'knight') setForm('knight');
    if (starlightRig) {
      if (state.pose !== 'idle' && state.pose !== 'read') setPose('idle', {instant: true});
      starlightRig.setBlinkOverride(clamped);
    }
  }

  function syncMouthSliderUI(idx) {
    const slider = byId('slider-mouth');
    const out = byId('out-mouth');
    const v = Math.max(0, Math.min(5, Math.round(Number(idx) || 0)));
    if (slider) slider.value = String(v);
    if (out) out.textContent = `mouth_${v}`;
  }

  function setMouth(idx) {
    if (idx === null || idx === undefined) {
      state.mouthManual = false;
      if (starlightRig) starlightRig.setMouthOverride(null);
      return;
    }
    leaveDockedForManualControl();
    const v = Math.max(0, Math.min(5, Math.round(Number(idx) || 0)));
    state.mouthManual = true;
    state.mouthIndex = v;
    if (state.speakingDemo) setSpeakingDemo(false);
    syncMouthSliderUI(v);
    if (state.form !== 'knight') setForm('knight');
    if (starlightRig) {
      if (state.pose !== 'idle') setPose('idle', {instant: true});
      starlightRig.setMouthOverride(v);
    }
  }

  function setSpeakingDemo(enabled) {
    if (enabled) leaveDockedForManualControl();
    state.speakingDemo = Boolean(enabled);
    const btn = byId('btn-speak-demo');
    if (btn) {
      btn.setAttribute('aria-pressed', String(state.speakingDemo));
      btn.textContent = state.speakingDemo ? '模拟说话：开' : '模拟说话：关';
    }
    if (state.speakingDemo) {
      state.mouthManual = false;
      if (state.form !== 'knight') setForm('knight');
      if (starlightRig) {
        if (state.pose !== 'idle') setPose('idle', {instant: true});
        starlightRig.setMouthOverride(null);
      }
    }
    if (starlightRig) {
      starlightRig.setSpeakingDemo(state.speakingDemo);
    }
  }

  function triggerPat(zone = 'head', opts = {}) {
    leaveDockedForManualControl();
    if (state.form !== 'knight') {
      if (tierBRig) tierBRig.triggerMotion('tap');
      showToast(`轻拍 ${FORM_LABELS[state.form]} · 星屑微弹`);
      return;
    }
    if (!starlightRig) return;
    starlightRig.triggerPat(zone, opts);
    if (zone === 'penguin') {
      showToast('逗了逗星冠企鹅 · 弯月笑眼 + 拍翅蹦跳');
    } else if (zone === 'head') {
      showToast('轻拍 Saber 头部 · 呆毛双飘带回弹 + 企鹅 150ms 后歪头呼应');
    } else {
      showToast('轻拍 Saber 披风 · 星辉涟漪 + 企鹅拍翅呼应');
    }
    updateHud();
  }

  function freezePat120() {
    if (state.form !== 'knight') setForm('knight');
    if (state.pose !== 'idle') setPose('idle', {instant: true});
    if (!state.blinkAuto) setBlink(null);
    triggerPat('head', {freezeAtMs: 120});
    showToast('已定格轻拍 120ms 弹性中帧（点「恢复实时」继续）');
  }

  function freezePoseTransition120(targetPose = 'wave') {
    leaveDockedForManualControl();
    if (state.form !== 'knight') setForm('knight');
    if (!starlightRig) return;
    const next = POSE_LABELS[targetPose] ? targetPose : 'wave';
    starlightRig.triggerPoseTransitionFreeze(next, 120);
    showToast(`已定格切姿 120ms 星屑过渡中帧（-> ${POSE_LABELS[next]}）`);
    updateHud();
  }

  function resumeLive() {
    if (starlightRig) {
      starlightRig.clearFreeze(true);
      state.pose = starlightRig.pose;
      setPressedGroup('[data-pose]', 'data-pose', state.pose);
    }
    showToast('已恢复 60fps 实时互动');
    updateHud();
  }

  function resolveShowcaseAssetUrl(raw) {
    if (typeof window.AvalonAssetUrl === 'function') return window.AvalonAssetUrl(raw);
    return raw;
  }

  function stopMiniTypingSim() {
    if (wfTypingTimer) {
      window.clearTimeout(wfTypingTimer);
      wfTypingTimer = 0;
    }
  }

  function ensureMiniPeekingFace() {
    if (miniPeekingFace) return miniPeekingFace;
    const canvas = byId('sc-mini-live-face');
    if (!canvas || typeof window.AvalonStarlightRig?.createPeekingFace !== 'function') return null;
    miniPeekingFace = window.AvalonStarlightRig.createPeekingFace(canvas, {
      baseWidth: 112,
      baseHeight: 84,
      active: false,
      onReady: () => syncMiniDockLiveFace(),
    });
    return miniPeekingFace;
  }

  function syncMiniDockLiveFace() {
    const miniDock = byId('sc-mini-composer-dock');
    const face = ensureMiniPeekingFace();
    const sc = state.workflowId ? WORKFLOW_SCRIPTS[state.workflowId] : null;
    const isDockedKnight = Boolean(state.workflowActive && state.form === 'knight' && sc && sc.zone === 'docked');
    const ready = Boolean(face && face.isReady());
    if (miniDock) {
      miniDock.dataset.liveFace = (isDockedKnight && ready) ? '1' : '0';
    }
    // Pause the hidden 960x960 background stage rig while docked so the live 5-layer Canvas 2D runs at full 60fps!
    if (starlightRig && typeof starlightRig.setPaused === 'function') {
      starlightRig.setPaused(isDockedKnight);
    }
    if (!face) return;
    if (!isDockedKnight) {
      face.setActive(false);
      return;
    }
    const sub = sc.dockSub || 'idle';
    face.setMoodState(sub === 'typing' ? 'typing' : 'idle', {nap: sub === 'nap', cheer: false, patting: false});
    face.setActive(!reducedMotionQuery.matches);
    if (reducedMotionQuery.matches && ready) {
      face.renderStaticFrame();
    }
  }

  function startMiniTypingSim() {
    stopMiniTypingSim();
    const miniText = byId('sc-mini-composer-text');
    const face = ensureMiniPeekingFace();
    wfTypingIdx = 0;
    const line = MINI_TYPING_DEMO_LINE;
    const stepChar = () => {
      const sc = state.workflowId ? WORKFLOW_SCRIPTS[state.workflowId] : null;
      if (!state.workflowActive || !sc || sc.dockSub !== 'typing') {
        stopMiniTypingSim();
        return;
      }
      wfTypingIdx++;
      if (wfTypingIdx > line.length) {
        wfTypingIdx = 1;
      }
      const typed = line.slice(0, wfTypingIdx);
      if (miniText) miniText.textContent = `正在输入：${typed}|`;
      const progress = Math.max(0, Math.min(1, wfTypingIdx / line.length));
      const gazeX = -0.85 + progress * 1.50;
      const gazeY = 0.74;
      if (face) {
        face.notifyTyping({
          gazeX,
          gazeY,
          charDelta: wfTypingIdx === 1 ? -line.length : 1,
          lineBreak: wfTypingIdx === 1,
          totalLen: wfTypingIdx,
        });
      }
      const nextDelay = wfTypingIdx >= line.length ? 850 : (105 + (wfTypingIdx % 3) * 35);
      if (!reducedMotionQuery.matches) {
        wfTypingTimer = window.setTimeout(stepChar, nextDelay);
      }
    };
    stepChar();
  }

  function clearWorkflowTimers() {
    if (wfLeapTimer) { window.clearTimeout(wfLeapTimer); wfLeapTimer = 0; }
    if (wfLipTimer) { window.clearTimeout(wfLipTimer); wfLipTimer = 0; }
    stopMiniTypingSim();
  }

  function stopAutoLoop() {
    state.autoLooping = false;
    if (wfLoopTimer) { window.clearTimeout(wfLoopTimer); wfLoopTimer = 0; }
    const loopBtn = byId('btn-wf-autoloop');
    if (loopBtn) {
      loopBtn.setAttribute('aria-pressed', 'false');
      loopBtn.textContent = '自动演示完整闭环';
    }
  }

  function exitWorkflow(announce = true) {
    stopAutoLoop();
    clearWorkflowTimers();
    state.workflowActive = false;
    state.workflowId = null;
    setPressedGroup('[data-wf]', 'data-wf', '__none__');
    const zoomLayer = byId('sc-live-zoom-layer');
    const miniDock = byId('sc-mini-composer-dock');
    const wfPill = byId('sc-wf-status-pill');
    const exitBtn = byId('btn-wf-exit');
    if (zoomLayer) zoomLayer.dataset.wfDocked = '0';
    if (miniDock) {
      miniDock.hidden = true;
      miniDock.dataset.liveFace = '0';
    }
    if (miniPeekingFace) miniPeekingFace.setActive(false);
    if (wfPill) wfPill.hidden = true;
    if (exitBtn) exitBtn.hidden = true;
    if (starlightRig) {
      if (typeof starlightRig.setPaused === 'function') starlightRig.setPaused(false);
      starlightRig.setGazeOverride(null);
      starlightRig.setSpeakingDemo(state.speakingDemo);
      starlightRig.setLipSync(0);
    }
    if (announce) showToast('已退出实景演练，回到自由 2.5D 检视模式');
    updateHud();
  }

  function triggerWorkflow(id, opts = {}) {
    const sc = WORKFLOW_SCRIPTS[id];
    if (!sc) return null;
    if (!opts.fromLoop) stopAutoLoop();
    clearWorkflowTimers();

    if (state.compare) setCompare(false);
    if (state.zoom !== 1) setZoom(1);
    if (state.form !== 'knight') setForm('knight');

    const prevId = state.workflowId;
    const prevWasDocked = Boolean(state.workflowActive && WORKFLOW_SCRIPTS[prevId]?.zone === 'docked');
    state.workflowActive = true;
    state.workflowId = sc.id;
    setPressedGroup('[data-wf]', 'data-wf', sc.id);

    const zoomLayer = byId('sc-live-zoom-layer');
    const miniDock = byId('sc-mini-composer-dock');
    const miniHead = byId('sc-mini-head-img');
    const miniPaws = byId('sc-mini-paws-img');
    const miniText = byId('sc-mini-composer-text');
    const miniPill = byId('sc-mini-composer-pill');
    const wfPill = byId('sc-wf-status-pill');
    const exitBtn = byId('btn-wf-exit');

    if (exitBtn) exitBtn.hidden = false;
    if (miniDock) {
      miniDock.hidden = false;
      miniDock.dataset.dockMode = sc.zone;
      miniDock.dataset.dockSub = sc.dockSub || 'idle';
    }
    if (miniHead) {
      const headRaw = sc.dockSub === 'nap'
        ? '/brand/mascot/saber-mascot-knight-blink.webp'
        : '/brand/mascot/saber-mascot-knight.webp';
      miniHead.setAttribute('src', resolveShowcaseAssetUrl(headRaw));
    }
    if (miniPaws) {
      miniPaws.setAttribute('src', resolveShowcaseAssetUrl('/brand/mascot/saber-mascot-paws.webp'));
    }
    if (miniText) miniText.textContent = sc.composerText;
    if (miniPill) miniPill.textContent = sc.composerPill;
    if (wfPill) {
      wfPill.hidden = false;
      wfPill.dataset.tone = sc.tone || 'neutral';
      wfPill.textContent = sc.status;
    }

    const applyDeployedTarget = () => {
      if (!starlightRig) return;
      state.expression = sc.expr;
      state.pose = sc.pose;
      setPressedGroup('[data-expr]', 'data-expr', sc.expr);
      setPressedGroup('[data-pose]', 'data-pose', sc.pose);
      starlightRig.setExpression(sc.expr);
      starlightRig.setPose(sc.pose, {instant: Boolean(opts.instant)});
      if (Array.isArray(sc.gaze)) {
        starlightRig.setGazeOverride(sc.gaze[0], sc.gaze[1]);
      } else {
        starlightRig.setGazeOverride(null);
      }
      if (sc.lipSyncMs && !reducedMotionQuery.matches) {
        starlightRig.setSpeakingDemo(true);
        wfLipTimer = window.setTimeout(() => {
          wfLipTimer = 0;
          if (starlightRig) {
            starlightRig.setSpeakingDemo(false);
            starlightRig.setLipSync(0);
          }
        }, sc.lipSyncMs);
      } else {
        starlightRig.setSpeakingDemo(false);
        starlightRig.setLipSync(0);
      }
      updateHud();
    };

    if (sc.zone === 'docked') {
      if (zoomLayer) zoomLayer.dataset.wfDocked = '1';
      if (starlightRig) {
        starlightRig.setSpeakingDemo(false);
        starlightRig.setLipSync(0);
        starlightRig.setGazeOverride(null);
      }
      syncMiniDockLiveFace();
      if (sc.dockSub === 'typing') {
        startMiniTypingSim();
      }
      showToast(sc.status);
      updateHud();
      return getWorkflowState();
    }
    syncMiniDockLiveFace();

    if (zoomLayer) {
      zoomLayer.dataset.wfDocked = '0';
      if (prevWasDocked && !reducedMotionQuery.matches && typeof zoomLayer.animate === 'function') {
        zoomLayer.animate(
          [
            {opacity: 0.35, transform: 'translate3d(0px, 68px, 0px) scale(0.84)'},
            {opacity: 1, transform: 'translate3d(0px, -16px, 0px) scale(1.03)', offset: 0.56},
            {opacity: 1, transform: 'translate3d(0px, 0px, 0px) scale(1)'},
          ],
          {duration: 320, easing: 'cubic-bezier(0.22, 1, 0.36, 1)', fill: 'none'},
        );
      }
    }

    if (prevWasDocked && sc.id !== 'leap' && !opts.instant && !reducedMotionQuery.matches && starlightRig) {
      state.pose = 'leap';
      setPressedGroup('[data-pose]', 'data-pose', 'leap');
      starlightRig.setExpression('happy');
      starlightRig.setPose('leap', {instant: true});
      wfLeapTimer = window.setTimeout(() => {
        wfLeapTimer = 0;
        applyDeployedTarget();
      }, 320);
    } else {
      applyDeployedTarget();
    }
    showToast(sc.status);
    updateHud();
    return getWorkflowState();
  }

  function toggleAutoLoop() {
    if (state.autoLooping) {
      stopAutoLoop();
      showToast('已停止自动闭环演示');
      return false;
    }
    state.autoLooping = true;
    wfLoopIdx = 0;
    const loopBtn = byId('btn-wf-autoloop');
    if (loopBtn) {
      loopBtn.setAttribute('aria-pressed', 'true');
      loopBtn.textContent = '停止闭环演示';
    }
    const stepNext = () => {
      if (!state.autoLooping) return;
      const step = AUTO_LOOP_SEQUENCE[wfLoopIdx];
      if (!step) {
        stopAutoLoop();
        showToast('完整闭环演示完毕：趴窗 → 跃出工作 → 报捷 → 落回窗沿');
        return;
      }
      triggerWorkflow(step.id, {fromLoop: true});
      wfLoopIdx++;
      wfLoopTimer = window.setTimeout(stepNext, step.holdMs);
    };
    stepNext();
    return true;
  }

  function getWorkflowState() {
    const sc = state.workflowId ? WORKFLOW_SCRIPTS[state.workflowId] : null;
    return {
      active: state.workflowActive,
      id: state.workflowId,
      zone: sc ? sc.zone : null,
      autoLooping: state.autoLooping,
      availableIds: Object.keys(WORKFLOW_SCRIPTS),
    };
  }

  function setRenderer(mode) {
    const clean = mode === 'canvas2d' ? 'canvas2d' : 'webgl2';
    state.renderer = clean;
    if (state.form !== 'knight') setForm('knight');
    if (starlightRig) {
      const actual = starlightRig.setRendererPreference(clean);
      showToast(`已切换渲染后端 · ${actual === 'webgl2' ? 'WebGL2 GLSL 3.00' : 'Canvas 2D 共享骨架'}`);
    }
    updateHud();
  }

  function getDiagnostics() {
    if (state.form === 'knight' && starlightRig) {
      return {
        ...starlightRig.getDiagnostics(),
        form: state.form,
        background: state.background,
        zoom: state.zoom,
        compare: state.compare,
      };
    }
    if (tierBRig) {
      const d = tierBRig.getDiagnostics();
      return {
        fps: d.fps ?? 0,
        rendererMode: 'canvas2d',
        requestedRenderer: state.renderer,
        activeWebGL2Contexts: d.activeWebGL2Contexts ?? 0,
        maxWebGL2Contexts: 2,
        rigTier: 'tier-b',
        supportsBlinkGaze: false,
        reducedMotion: Boolean(reducedMotionQuery.matches),
        pose: 'idle',
        expression: 'calm',
        blink: 0,
        mouth: 0,
        frozen: false,
        atlasReady: Boolean(d.atlasReady),
        form: state.form,
        background: state.background,
        zoom: state.zoom,
        compare: state.compare,
      };
    }
    return {
      fps: 0,
      rendererMode: 'canvas2d',
      activeWebGL2Contexts: 0,
      maxWebGL2Contexts: 2,
      rigTier: 'tier-a',
      supportsBlinkGaze: true,
      reducedMotion: Boolean(reducedMotionQuery.matches),
      pose: state.pose,
      expression: state.expression,
      blink: 0,
      mouth: 0,
      frozen: false,
      atlasReady: false,
      form: state.form,
      background: state.background,
      zoom: state.zoom,
      compare: state.compare,
    };
  }

  function wireControls() {
    for (const btn of document.querySelectorAll('[data-form]')) {
      btn.addEventListener('click', () => setForm(btn.getAttribute('data-form')));
    }
    for (const btn of document.querySelectorAll('[data-expr]')) {
      btn.addEventListener('click', () => setExpression(btn.getAttribute('data-expr')));
    }
    for (const btn of document.querySelectorAll('[data-pose]')) {
      btn.addEventListener('click', () => setPose(btn.getAttribute('data-pose')));
    }
    for (const btn of document.querySelectorAll('[data-bg]')) {
      btn.addEventListener('click', () => setBackground(btn.getAttribute('data-bg')));
    }
    for (const btn of document.querySelectorAll('[data-zoom-btn]')) {
      btn.addEventListener('click', () => setZoom(Number(btn.getAttribute('data-zoom-btn'))));
    }
    for (const btn of document.querySelectorAll('[data-gaze-preset]')) {
      btn.addEventListener('click', () => setGazePreset(btn.getAttribute('data-gaze-preset')));
    }
    for (const btn of document.querySelectorAll('[data-blink-preset]')) {
      btn.addEventListener('click', () => setBlink(Number(btn.getAttribute('data-blink-preset')) / 100));
    }
    for (const btn of document.querySelectorAll('[data-renderer-btn]')) {
      btn.addEventListener('click', () => setRenderer(btn.getAttribute('data-renderer-btn')));
    }
    for (const btn of document.querySelectorAll('[data-wf]')) {
      btn.addEventListener('click', () => triggerWorkflow(btn.getAttribute('data-wf')));
    }
    byId('btn-wf-autoloop')?.addEventListener('click', () => toggleAutoLoop());
    byId('btn-wf-exit')?.addEventListener('click', () => exitWorkflow(true));

    byId('btn-compare-ref')?.addEventListener('click', () => setCompare(!state.compare));
    byId('btn-gaze-follow')?.addEventListener('click', () => setGazeFollow(!state.gazeFollow));
    byId('btn-blink-auto')?.addEventListener('click', () => {
      if (state.blinkAuto) setBlink(0.5);
      else setBlink(null);
    });

    const blinkSlider = byId('slider-blink');
    if (blinkSlider) {
      blinkSlider.addEventListener('input', () => setBlink(Number(blinkSlider.value) / 100));
    }
    const mouthSlider = byId('slider-mouth');
    if (mouthSlider) {
      mouthSlider.addEventListener('input', () => setMouth(Number(mouthSlider.value)));
    }
    byId('btn-speak-demo')?.addEventListener('click', () => setSpeakingDemo(!state.speakingDemo));

    byId('btn-pat-saber')?.addEventListener('click', () => triggerPat('head'));
    byId('btn-pat-penguin')?.addEventListener('click', () => triggerPat('penguin'));
    byId('btn-freeze-pat')?.addEventListener('click', () => freezePat120());
    byId('btn-freeze-pose')?.addEventListener('click', () => freezePoseTransition120('wave'));
    byId('btn-resume-live')?.addEventListener('click', () => resumeLive());

    // Direct pointer gaze tracking & Saber/Penguin hit-zone clicking on stage viewport
    const viewport = byId('sc-stage-viewport');
    if (viewport) {
      window.addEventListener('pointermove', ev => {
        if (!state.gazeFollow) return;
        const rect = viewport.getBoundingClientRect();
        if (!rect.width || !rect.height) return;
        const nx = Math.max(-1, Math.min(1, ((ev.clientX - rect.left) / rect.width - 0.5) * 2.1));
        const ny = Math.max(-1, Math.min(1, ((ev.clientY - rect.top) / rect.height - 0.42) * 2.1));
        if (starlightRig) starlightRig.setGaze(nx, ny);
        if (tierBRig) tierBRig.setGaze(nx, ny);
        if (miniPeekingFace) {
          const miniCanvas = byId('sc-mini-live-face');
          const mr = miniCanvas?.getBoundingClientRect?.();
          if (mr && mr.width > 0) {
            const mnx = Math.max(-1, Math.min(1, (ev.clientX - (mr.left + mr.width * 0.5)) / 240));
            const mny = Math.max(-1, Math.min(1, (ev.clientY - (mr.top + mr.height * 0.52)) / 200));
            miniPeekingFace.setPointerTarget(mnx, mny, true);
          } else {
            miniPeekingFace.setPointerTarget(nx, ny, true);
          }
        }
      }, {passive: true});

      document.documentElement?.addEventListener?.('pointerleave', () => {
        if (miniPeekingFace) miniPeekingFace.setPointerTarget(0, 0, false);
      });

      viewport.addEventListener('click', ev => {
        if (state.form !== 'knight') {
          triggerPat('head');
          return;
        }
        if (!starlightRig) return;
        const zone = starlightRig.hitTest(ev.clientX, ev.clientY);
        if (zone) {
          triggerPat(zone);
        }
      });
    }

    if (typeof reducedMotionQuery.addEventListener === 'function') {
      reducedMotionQuery.addEventListener('change', () => updateHud());
    }
  }

  function boot() {
    // Versioned cache-busted reference image when manifest resolves
    const refImg = byId('sc-ref-img');
    if (window.AvalonAssetManifest?.ready) {
      window.AvalonAssetManifest.ready().then(() => {
        const versioned = window.AvalonAssetUrl?.('/brand/saber-knight-reference.webp');
        if (refImg && versioned && refImg.getAttribute('src') !== versioned) {
          refImg.setAttribute('src', versioned);
        }
        const miniHead = byId('sc-mini-head-img');
        const miniPaws = byId('sc-mini-paws-img');
        if (miniHead) miniHead.setAttribute('src', resolveShowcaseAssetUrl('/brand/mascot/saber-mascot-knight.webp'));
        if (miniPaws) miniPaws.setAttribute('src', resolveShowcaseAssetUrl('/brand/mascot/saber-mascot-paws.webp'));
      }).catch(() => {});
    }

    ensureTierARig();
    wireControls();
    updateHud();

    hudTimer = window.setInterval(() => {
      if (!document.hidden) updateHud();
    }, 450);

    window.addEventListener('beforeunload', () => {
      stopAutoLoop();
      clearWorkflowTimers();
      if (hudTimer) window.clearInterval(hudTimer);
      if (starlightRig) starlightRig.destroy();
      if (tierBRig) tierBRig.destroy();
      if (miniPeekingFace) miniPeekingFace.destroy();
    }, {once: true});
  }

  window.__SABER_SHOWCASE__ = Object.freeze({
    getDiagnostics,
    getMiniPeekingDiagnostics: () => (miniPeekingFace ? miniPeekingFace.getDiagnostics() : null),
    getState: () => ({...state}),
    getWorkflowState,
    triggerWorkflow,
    exitWorkflow,
    toggleAutoLoop,
    setForm,
    setExpression,
    setPose,
    setBackground,
    setZoom,
    setCompare,
    setGazeFollow,
    setGazePreset,
    setBlink,
    setMouth,
    setSpeakingDemo,
    triggerPat,
    freezePat120,
    freezePoseTransition120,
    resumeLive,
    setRenderer,
  });

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', boot, {once: true});
  } else {
    boot();
  }
})();
