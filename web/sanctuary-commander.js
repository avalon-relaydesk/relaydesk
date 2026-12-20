'use strict';

/* Avalon v3.5 Sanctuary Commander Drawer Controller (web/sanctuary-commander.js)
 * Extracted from web/saber-stage.js for clean modular boundaries:
 *   - Saber Commander control deck, federated node chips, remote handoff banner
 *   - Personal Agent core strip (Core Memory FTS5, SKILL.md list, Heartbeat controls)
 *   - Long-term memory drawer & recent execution runs with native v3.5 tool_trace +
 *     latency_ms + route provenance rendering (zero MutationObserver monkey patches)
 *   - Native #v35-sanctuary-ops mesh diagnostics & cross-machine sync action strip
 *
 * Strict-CSP compliant: DOM APIs only. Zero inline styles, zero .style.* writes,
 * zero innerHTML, zero external URLs.
 */
(() => {
  const SVG_NS = 'http://www.w3.org/2000/svg';

  const COMMANDER_RUN_STATUS = Object.freeze({
    draft: {label: '执行中', tone: 'active'},
    active: {label: '执行中', tone: 'active'},
    running: {label: '执行中', tone: 'active'},
    waiting_agents: {label: '执行中', tone: 'active'},
    verifying: {label: '执行中', tone: 'active'},
    completed: {label: '已完成', tone: 'ok'},
    succeeded: {label: '已完成', tone: 'ok'},
    arbitrated: {label: '已裁决', tone: 'gold'},
    awaiting_human_gate: {label: '待机主拍板', tone: 'warn'},
    decision: {label: '待机主拍板', tone: 'warn'},
    revoked: {label: '已撤回', tone: 'danger'},
    failed: {label: '失败', tone: 'danger'},
  });

  const COMMANDER_MEM_CATEGORIES = Object.freeze({
    preference: '偏好',
    experience: '经验',
    rule: '规范',
    project: '项目',
  });

  const FALLBACK_TRANSPORT_META = Object.freeze({
    lan_direct: {label: '局域网直连', tone: 'ok'},
    tailscale_direct: {label: 'Tailscale 直连', tone: 'info'},
    e2ee_relay: {label: 'E2EE 盲中继', tone: 'gold'},
  });

  const FALLBACK_TRUST_TIER_META = Object.freeze({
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

  function getTransportMeta() {
    return window.AvalonStarRing?.TRANSPORT_META || FALLBACK_TRANSPORT_META;
  }

  function getTrustTierMeta() {
    return window.AvalonStarRing?.TRUST_TIER_META || FALLBACK_TRUST_TIER_META;
  }

  function normalizeNodeTrustTier(raw, isLocal = false) {
    if (typeof window.AvalonStarRing?.normalizeNodeTrustTier === 'function') {
      return window.AvalonStarRing.normalizeNodeTrustTier(raw, isLocal);
    }
    if (isLocal) return 'owner_self';
    return String(raw || '').trim() === 'owner_self' ? 'owner_self' : 'external_peer';
  }

  function el(tag, text = '', cls = '') {
    const node = document.createElement(tag);
    if (text !== undefined && text !== null && text !== '') node.textContent = text;
    if (cls) node.className = cls;
    return node;
  }

  function svgIcon(symbolId, cls = 'glyph saber-cmd-glyph') {
    const svg = document.createElementNS(SVG_NS, 'svg');
    svg.setAttribute('class', cls);
    svg.setAttribute('aria-hidden', 'true');
    svg.setAttribute('focusable', 'false');
    const use = document.createElementNS(SVG_NS, 'use');
    const ref = String(symbolId || '');
    use.setAttribute('href', ref.includes('#') ? ref : `/vendor/tabler-sprite.svg#${ref}`);
    svg.append(use);
    return svg;
  }

  function formatCommanderTime(iso) {
    if (!iso) return '';
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return '';
    const now = new Date();
    const sameDay = d.getFullYear() === now.getFullYear()
      && d.getMonth() === now.getMonth()
      && d.getDate() === now.getDate();
    if (sameDay) {
      return d.toLocaleTimeString('zh-CN', {hour12: false, hour: '2-digit', minute: '2-digit'});
    }
    return d.toLocaleString('zh-CN', {month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false});
  }

  function formatHeartbeatInterval(sec) {
    const s = Math.max(60, Math.round(Number(sec || 1800)));
    if (s >= 3600 && s % 3600 === 0) return `${s / 3600}h`;
    return `${Math.max(1, Math.round(s / 60))}m`;
  }

  function resolveRunRouteMeta(run, nodes, localNodeId) {
    if (!run || typeof run !== 'object') return null;
    if (run.route_provenance && typeof run.route_provenance === 'object') {
      return run.route_provenance;
    }
    const targetId = String(run.target_node_id || run.node_id || run.source_node || '').trim();
    if (!targetId || targetId === 'local' || (localNodeId && targetId === localNodeId)) {
      return {transport: 'local', is_local: true, node_label: ''};
    }
    const peer = (Array.isArray(nodes) ? nodes : []).find(n => n && n.node_id === targetId);
    return {
      node_id: targetId,
      node_label: peer?.display_name || peer?.form_name || targetId,
      transport: peer?.active_transport || peer?.transport || 'e2ee_relay',
      trust_tier: peer?.trust_tier || '',
      rtt_ms: peer?.ewma_rtt_ms ?? peer?.rtt_ms,
      is_local: false,
    };
  }

  function extractRunTraceSteps(run) {
    if (!run || typeof run !== 'object') return [];
    // Prioritize real v3.5 backend run.tool_trace before legacy aliases
    const candidates = [run.tool_trace, run.tool_calls, run.actions, run.trace_steps];
    for (const raw of candidates) {
      if (Array.isArray(raw) && raw.length > 0) {
        return raw;
      }
    }
    const fallback = [];
    if (run.prompt) fallback.push({label: '接收统筹指令', status: 'ok', detail: String(run.prompt).slice(0, 140)});
    if (Array.isArray(run.task_ids) && run.task_ids.length) {
      fallback.push({label: `派发 ${run.task_ids.length} 项子任务`, status: 'ok', detail: run.task_ids.slice(0, 4).join(', ')});
    }
    if (run.ruling || run.summary) {
      fallback.push({
        label: '统筹结论与回执',
        status: run.status === 'failed' ? 'fail' : 'ok',
        detail: String(run.ruling || run.summary).slice(0, 160),
      });
    }
    return fallback;
  }

  function createController(hooks = {}) {
    let commanderEnabled = true;
    let commanderStatus = null;
    let commanderRuns = [];
    let commanderRunsSig = '';
    let commanderMemoryOpen = false;
    let commanderMemories = [];
    let commanderMemoryLoading = false;
    let commanderBusy = false;
    let commanderControlBusy = false;
    let commanderLastReply = null;
    let commanderNodes = [];
    let commanderLocalNodeId = '';
    let commanderTargetNodeId = 'local';
    let commanderNodesSig = '';
    let commanderSkills = null;
    let commanderHeartbeat = null;
    let commanderCoreMemory = null;
    let commanderSkillsOpen = false;
    let commanderHeartbeatBusy = false;

    const getCurrentFormId = () => (typeof hooks.getCurrentFormId === 'function' ? String(hooks.getCurrentFormId() || 'knight') : 'knight');
    const getFormDef = id => (typeof hooks.getFormDef === 'function' ? hooks.getFormDef(id) : {id: 'knight', name: '圣光骑士'});
    const getLastSnapshot = () => (typeof hooks.getLastSnapshot === 'function' ? (hooks.getLastSnapshot() || {}) : {});
    const getStageRig = () => (typeof hooks.getStageRig === 'function' ? hooks.getStageRig() : null);
    const invalidateSkySpots = () => { if (typeof hooks.invalidateSkySpots === 'function') hooks.invalidateSkySpots(); };
    const triggerPulse = tone => { if (typeof hooks.triggerPulse === 'function') hooks.triggerPulse(tone); };
    const setMode = (mode, persist) => { if (typeof hooks.setMode === 'function') hooks.setMode(mode, persist); };
    const getMode = () => (typeof hooks.getMode === 'function' ? hooks.getMode() : 'focus');
    const setTab = (tab, persist) => { if (typeof hooks.setTab === 'function') hooks.setTab(tab, persist); };
    const getTab = () => (typeof hooks.getTab === 'function' ? hooks.getTab() : 'commander');
    const onNavigate = view => { if (typeof hooks.onNavigate === 'function') hooks.onNavigate(view); };
    const isReducedMotion = () => (typeof hooks.isReducedMotion === 'function' ? Boolean(hooks.isReducedMotion()) : false);

    function setCommanderFeedback(message = '', tone = 'neutral') {
      const node = document.getElementById('saber-cmd-feedback');
      if (!node) return;
      node.textContent = message;
      node.hidden = !message;
      node.dataset.tone = tone || 'neutral';
    }

    function setMemoryFeedback(message = '', tone = 'neutral') {
      const node = document.getElementById('saber-memory-feedback');
      if (!node) return;
      node.textContent = message;
      node.hidden = !message;
      node.dataset.tone = tone || 'neutral';
    }

    function renderReply(data) {
      const host = document.getElementById('saber-cmd-reply');
      if (!host) return;
      const replyText = String(data?.reply || '').trim();
      const isPolicyDenied = Boolean(data?.policy_denied);
      const threadId = data?.thread_id || data?.run?.thread_id || '';
      const roundtableId = data?.roundtable_id || data?.run?.roundtable_id || '';
      const taskIds = Array.isArray(data?.task_ids)
        ? data.task_ids
        : (Array.isArray(data?.run?.task_ids) ? data.run.task_ids : []);

      if (!replyText && !threadId && !roundtableId) {
        host.hidden = true;
        delete host.dataset.tone;
        host.replaceChildren();
        return;
      }

      host.dataset.tone = isPolicyDenied ? 'policy' : 'normal';
      const head = el('div', '', 'saber-cmd-reply-head');
      head.append(el('span', isPolicyDenied ? '权限策略拦截 · external_peer' : 'Saber 统筹回复', 'saber-cmd-reply-kicker'));
      const closeBtn = el('button', '×', 'saber-cmd-reply-close');
      closeBtn.type = 'button';
      closeBtn.setAttribute('aria-label', '收起回复');
      closeBtn.addEventListener('click', () => {
        commanderLastReply = null;
        renderReply(null);
        invalidateSkySpots();
      });
      head.append(closeBtn);

      const children = [head];
      if (replyText) {
        const replyBody = el('div', '', 'saber-cmd-reply-text md-body');
        if (window.AvalonMarkdown?.render) {
          window.AvalonMarkdown.render(replyText, replyBody);
        } else {
          replyBody.textContent = replyText;
        }
        children.push(replyBody);
      }

      if (isPolicyDenied || threadId || roundtableId || taskIds.length > 0) {
        const actions = el('div', '', 'saber-cmd-reply-actions');
        if (isPolicyDenied) {
          const pairManageBtn = el('button', '打开多端配对调整权限', 'saber-run-jump');
          pairManageBtn.type = 'button';
          pairManageBtn.addEventListener('click', () => {
            window.avalonPairing?.open?.();
          });
          actions.append(pairManageBtn);
        }
        if (threadId) {
          const jumpThread = el('button', '查看原帖', 'saber-run-jump');
          jumpThread.type = 'button';
          jumpThread.addEventListener('click', () => {
            window.avalonSaberCommand?.openThread?.(threadId);
          });
          actions.append(jumpThread);
        }
        if (roundtableId) {
          const jumpRt = el('button', '进入圆桌', 'saber-run-jump');
          jumpRt.type = 'button';
          jumpRt.addEventListener('click', () => {
            window.avalonSaberCommand?.openRoundtable?.(roundtableId);
          });
          actions.append(jumpRt);
        }
        if (taskIds.length > 0) {
          actions.append(el('span', `已派 ${taskIds.length} 项任务`, 'saber-run-meta'));
        }
        children.push(actions);
      }

      host.hidden = false;
      host.replaceChildren(...children);
      invalidateSkySpots();
    }

    function getOnlineOwnerRemoteNodes() {
      const nodes = Array.isArray(commanderNodes) ? commanderNodes : [];
      return nodes.filter(n => {
        if (!n || !n.node_id || n.revoked) return false;
        const isLocal = n.is_local || n.role === 'hub' || (commanderLocalNodeId && n.node_id === commanderLocalNodeId);
        if (isLocal) return false;
        const online = n.status === 'online' || n.online === true;
        return online && normalizeNodeTrustTier(n.trust_tier, false) === 'owner_self';
      });
    }

    function getSelectedRemoteNode() {
      if (!commanderTargetNodeId || commanderTargetNodeId === 'local' || commanderTargetNodeId === commanderLocalNodeId) {
        return null;
      }
      return (Array.isArray(commanderNodes) ? commanderNodes : []).find(n => n && n.node_id === commanderTargetNodeId) || null;
    }

    function renderRemoteHandoffBanner() {
      const host = document.getElementById('saber-remote-handoff');
      if (!host) return;
      const status = commanderStatus || {};
      const running = Boolean(status.running);
      const selectedRemote = getSelectedRemoteNode();
      const onlineOwnerRemotes = getOnlineOwnerRemoteNodes();

      if (selectedRemote) {
        const tier = normalizeNodeTrustTier(selectedRemote.trust_tier, false);
        if (tier !== 'owner_self') {
          host.hidden = false;
          host.dataset.tone = 'policy';
          const copy = el(
            'span',
            `已选「${selectedRemote.display_name || selectedRemote.node_id}」为外部受控节点（external_peer），默认禁止跨机执行 Saber 指令。`,
            'saber-handoff-copy',
          );
          const btn = el('button', '管理权限', 'saber-handoff-btn');
          btn.id = 'saber-handoff-manage-btn';
          btn.type = 'button';
          btn.addEventListener('click', () => window.avalonPairing?.open?.({focusNodeId: selectedRemote.node_id}));
          host.replaceChildren(copy, btn);
          return;
        }
        host.hidden = true;
        host.replaceChildren();
        return;
      }

      if (!running && onlineOwnerRemotes.length > 0) {
        const target = onlineOwnerRemotes[0];
        const label = target.display_name || target.node_id;
        host.hidden = false;
        host.dataset.tone = 'handoff';
        const copy = el(
          'span',
          `本机 Sidecar 待机，检测到同星环自有全权节点「${label}」在线，可一键切换直接跨机统筹。`,
          'saber-handoff-copy',
        );
        const btn = el('button', `一键切至 ${target.node_id}`, 'saber-handoff-btn is-primary');
        btn.id = 'saber-switch-remote-btn';
        btn.type = 'button';
        btn.dataset.targetNodeId = target.node_id;
        btn.addEventListener('click', () => {
          selectTargetNode(target.node_id);
          setCommanderFeedback(`已切换至自有全权节点「${label}」，可直接下达跨机统筹指令。`, 'ok');
          triggerPulse('cyan');
          document.getElementById('saber-cmd-input')?.focus();
        });
        host.replaceChildren(copy, btn);
        return;
      }

      if (!running) {
        host.hidden = false;
        host.dataset.tone = 'standby';
        const copy = el(
          'span',
          '本机 Sidecar 待机中。可启动本机 Saber 服务，或在「多端配对」中接入自有全权节点跨机统筹。',
          'saber-handoff-copy',
        );
        const btn = el('button', '多端配对', 'saber-handoff-btn');
        btn.id = 'saber-handoff-pair-btn';
        btn.type = 'button';
        btn.addEventListener('click', () => window.avalonPairing?.open?.());
        host.replaceChildren(copy, btn);
        return;
      }

      host.hidden = true;
      host.replaceChildren();
    }

    function renderPersonalCoreStrip() {
      const status = commanderStatus || {};
      const pCore = (status.personal_core && typeof status.personal_core === 'object') ? status.personal_core : {};
      const running = Boolean(status.running);
      const paused = Boolean(status.paused);
      const revoked = Boolean(status.revoked);

      const blocksObj = (commanderCoreMemory?.blocks && typeof commanderCoreMemory.blocks === 'object')
        ? commanderCoreMemory.blocks
        : {};
      const blockEntries = Object.entries(blocksObj);
      const coreBlocksCount = blockEntries.length > 0
        ? blockEntries.length
        : Number(pCore.core_blocks ?? 0);
      const fts5On = Boolean(
        commanderCoreMemory?.fts5_enabled
        ?? pCore.fts5_enabled
        ?? false,
      );

      const memPill = document.getElementById('saber-core-mem-pill');
      const memText = document.getElementById('saber-core-mem-text');
      const ftsBadge = document.getElementById('saber-core-fts-badge');
      if (memText) memText.textContent = `核心记忆 ${coreBlocksCount}`;
      if (ftsBadge) {
        ftsBadge.textContent = fts5On ? 'FTS5' : '基础检索';
        ftsBadge.dataset.active = String(fts5On);
      }
      if (memPill) {
        const names = blockEntries.map(([k]) => k).join(', ');
        memPill.title = names
          ? `核心记忆块 (${coreBlocksCount}): ${names}${fts5On ? ' · SQLite FTS5 混合检索已启用' : ''}`
          : `核心记忆块 (${coreBlocksCount})${fts5On ? ' · SQLite FTS5 已启用' : ''}`;
      }

      const coreBlocksHost = document.getElementById('saber-core-blocks-box');
      if (coreBlocksHost) {
        if (!blockEntries.length) {
          coreBlocksHost.hidden = true;
          coreBlocksHost.replaceChildren();
        } else {
          coreBlocksHost.hidden = false;
          const header = el('div', '', 'saber-core-blocks-head');
          header.append(
            el('span', `核心记忆块 (${blockEntries.length})`, 'saber-core-blocks-title'),
            el('span', fts5On ? 'FTS5 混合检索' : '本地检索', 'saber-core-fts-badge' + (fts5On ? ' is-on' : '')),
          );
          const list = el('div', '', 'saber-core-blocks-list');
          for (const [key, val] of blockEntries.slice(0, 6)) {
            const textVal = typeof val === 'string'
              ? val
              : String(val?.content || val?.value || '').trim();
            const row = el('div', '', 'saber-core-block-row');
            row.append(
              el('code', key, 'saber-core-block-key'),
              el('span', textVal || '（空）', 'saber-core-block-val'),
            );
            list.append(row);
          }
          coreBlocksHost.replaceChildren(header, list);
        }
      }

      const skillsArr = Array.isArray(commanderSkills?.skills) ? commanderSkills.skills : [];
      const skillsCount = Number.isFinite(Number(commanderSkills?.count))
        ? Number(commanderSkills.count)
        : (skillsArr.length > 0 ? skillsArr.length : Number(pCore.skills_count ?? 0));
      const skillsPill = document.getElementById('saber-core-skills-pill');
      const skillsText = document.getElementById('saber-core-skills-text');
      const skillsListEl = document.getElementById('saber-core-skills-list');
      if (skillsText) skillsText.textContent = `技能 (${skillsCount})`;
      if (skillsPill) {
        skillsPill.setAttribute('aria-expanded', String(commanderSkillsOpen));
        const skillNames = skillsArr.map(s => s?.name || '').filter(Boolean).slice(0, 8).join(', ');
        skillsPill.title = skillNames
          ? `已发现 ${skillsCount} 项 SKILL.md 技能：${skillNames}`
          : `已发现 ${skillsCount} 项开放 SKILL.md 技能`;
      }
      if (skillsListEl) {
        skillsListEl.hidden = !commanderSkillsOpen;
        if (commanderSkillsOpen) {
          if (!skillsArr.length) {
            skillsListEl.replaceChildren(el('span', running ? '暂无已加载 SKILL.md 技能' : 'Sidecar 待机中', 'saber-core-skills-empty'));
          } else {
            skillsListEl.replaceChildren(...skillsArr.map(sk => {
              const nameStr = String(sk?.name || sk?.id || 'skill').trim();
              const descStr = String(sk?.description || '').trim();
              const tag = el('span', nameStr, 'saber-skill-chip');
              if (descStr) tag.title = `${nameStr} — ${descStr}`;
              return tag;
            }));
          }
        }
      }

      const hb = commanderHeartbeat && typeof commanderHeartbeat === 'object' ? commanderHeartbeat : {};
      const hbRunning = running && hb.running !== false;
      const hbEnabled = Boolean(hb.enabled ?? pCore.heartbeat_enabled ?? false);
      const hbInterval = Number(hb.interval_seconds ?? pCore.heartbeat_interval_seconds ?? 1800);
      const hbLastStatus = String(hb.last_status ?? pCore.heartbeat_last_status ?? (hbRunning ? 'idle' : 'offline')).trim().toLowerCase();
      const hbLastAt = String(hb.last_tick_at ?? pCore.heartbeat_last_tick_at ?? '').trim();
      const hbAlerts = Array.isArray(hb.last_alerts) ? hb.last_alerts : [];

      const hbDot = document.getElementById('saber-hb-dot');
      const hbStatusEl = document.getElementById('saber-hb-status');
      const hbRow = document.getElementById('saber-core-hb-row');
      const hbToggleBtn = document.getElementById('saber-hb-toggle-btn');
      const hbRunBtn = document.getElementById('saber-hb-run-btn');

      let hbTone = 'idle';
      let hbLabel = '离线';
      if (!hbRunning || revoked) {
        hbTone = revoked ? 'crit' : 'idle';
        hbLabel = revoked ? '已熔断' : '待机';
      } else if (paused) {
        hbTone = 'warn';
        hbLabel = '宪章暂停';
      } else if (!hbEnabled) {
        hbTone = 'idle';
        hbLabel = '已关闭';
      } else {
        const iv = formatHeartbeatInterval(hbInterval);
        if (hbAlerts.length > 0 || hbLastStatus === 'alert' || hbLastStatus === 'warning') {
          hbTone = 'warn';
          hbLabel = `${iv} · ${hbAlerts.length || 1} 提醒`;
        } else if (hbLastStatus === 'error' || hbLastStatus === 'failed') {
          hbTone = 'crit';
          hbLabel = `${iv} · 异常`;
        } else if (hbLastAt) {
          hbTone = 'ok';
          hbLabel = `${iv} · ${formatCommanderTime(hbLastAt) || '正常'}`;
        } else {
          hbTone = 'ok';
          hbLabel = `${iv} · 就绪`;
        }
      }

      if (hbDot) hbDot.dataset.tone = hbTone;
      if (hbStatusEl) hbStatusEl.textContent = hbLabel;
      if (hbRow) {
        const tipParts = [`只读巡检心跳 (${formatHeartbeatInterval(hbInterval)})`];
        if (hbLastAt) tipParts.push(`上次巡检: ${formatCommanderTime(hbLastAt)}`);
        if (hbLastStatus) tipParts.push(`状态: ${hbLastStatus}`);
        if (hbAlerts.length) tipParts.push(`提醒: ${hbAlerts.length} 项`);
        hbRow.title = tipParts.join(' · ');
      }

      const hbBlocked = !running || revoked || commanderHeartbeatBusy;
      if (hbToggleBtn) {
        hbToggleBtn.disabled = hbBlocked;
        hbToggleBtn.dataset.enabled = String(hbEnabled);
        hbToggleBtn.textContent = hbEnabled ? '暂停' : '开启';
        hbToggleBtn.title = hbEnabled ? '暂停定时只读巡检心跳' : '开启定时只读巡检心跳';
      }
      if (hbRunBtn) {
        hbRunBtn.disabled = hbBlocked || paused;
        hbRunBtn.title = paused ? 'Saber 已暂停，请先恢复' : '立即执行一次只读巡检心跳';
        const lbl = hbRunBtn.querySelector('span');
        if (lbl) lbl.textContent = commanderHeartbeatBusy ? '巡检中…' : '巡检';
      }
    }

    async function handleHeartbeatToggle() {
      if (commanderHeartbeatBusy || !window.avalonSaberCommand?.setHeartbeatEnabled) return;
      const curEnabled = Boolean(
        commanderHeartbeat?.enabled
        ?? commanderStatus?.personal_core?.heartbeat_enabled
        ?? false,
      );
      commanderHeartbeatBusy = true;
      renderPersonalCoreStrip();
      setCommanderFeedback('');
      try {
        const res = await window.avalonSaberCommand.setHeartbeatEnabled(!curEnabled);
        if (res && typeof res === 'object') commanderHeartbeat = res;
        setCommanderFeedback(res?.enabled ? '已开启只读巡检心跳' : '已暂停只读巡检心跳', 'ok');
      } catch (err) {
        setCommanderFeedback(err?.message || '切换巡检心跳失败', 'error');
      } finally {
        commanderHeartbeatBusy = false;
        renderPersonalCoreStrip();
      }
    }

    async function handleHeartbeatRunNow() {
      if (commanderHeartbeatBusy || !window.avalonSaberCommand?.runHeartbeatNow) return;
      commanderHeartbeatBusy = true;
      renderPersonalCoreStrip();
      setCommanderFeedback('正在执行 Saber 只读巡检…', 'neutral');
      try {
        const res = await window.avalonSaberCommand.runHeartbeatNow();
        if (res && typeof res === 'object') commanderHeartbeat = res;
        const alertCount = Array.isArray(res?.last_alerts) ? res.last_alerts.length : 0;
        setCommanderFeedback(
          alertCount > 0 ? `巡检完成：发现 ${alertCount} 项待关注提醒` : '巡检完成：星环节点与配额状态正常',
          alertCount > 0 ? 'warn' : 'ok',
        );
        triggerPulse(alertCount > 0 ? 'warn' : 'ok');
      } catch (err) {
        setCommanderFeedback(err?.message || '执行只读巡检失败', 'error');
      } finally {
        commanderHeartbeatBusy = false;
        renderPersonalCoreStrip();
      }
    }

    function renderFederatedNodesRing(force = false) {
      const ring = document.getElementById('saber-federated-nodes-ring');
      const select = document.getElementById('saber-cmd-target-node');
      const countBadge = document.getElementById('saber-nodes-count');
      const nodes = Array.isArray(commanderNodes) ? commanderNodes : [];
      const snap = getLastSnapshot();
      const maxNodes = Number(snap?.me?.max_federated_nodes || 32);
      const TRUST_TIER_META = getTrustTierMeta();
      const TRANSPORT_META = getTransportMeta();
      const nodesKey = nodes.map(n => [
        n?.node_id || '',
        n?.form_id || '',
        n?.status || '',
        n?.local_agent_count ?? 0,
        n?.active_transport || '',
        n?.trust_tier || '',
        n?.revoked ? '1' : '0',
      ].join('|')).join('\n');
      let sig = commanderTargetNodeId + '\n' + nodesKey;

      if (countBadge) {
        const onlineCount = nodes.filter(n => n && n.status === 'online').length;
        countBadge.textContent = nodes.length ? `${onlineCount}/${nodes.length} · 上限 ${maxNodes} 节点` : '单节点';
      }

      if (select && (force || sig !== commanderNodesSig)) {
        const prev = commanderTargetNodeId || 'local';
        const opts = [new Option('本机 Saber', 'local')];
        for (const n of nodes) {
          if (!n || !n.node_id || n.node_id === commanderLocalNodeId || n.role === 'hub' || n.revoked) continue;
          const fName = n.form_name || n.form_id || 'Saber';
          const st = n.status === 'online' ? '在线' : (n.status === 'idle' ? '待机' : '离线');
          const tierMeta = TRUST_TIER_META[normalizeNodeTrustTier(n.trust_tier, false)];
          opts.push(new Option(`${fName} · ${n.node_id} (${st} · ${tierMeta.shortLabel})`, n.node_id));
        }
        select.replaceChildren(...opts);
        const stillValid = opts.some(o => o.value === prev);
        commanderTargetNodeId = stillValid ? prev : 'local';
        sig = commanderTargetNodeId + '\n' + nodesKey;
        select.value = commanderTargetNodeId;
        select.hidden = opts.length <= 1;
      }

      if (!ring || (!force && sig === commanderNodesSig && ring.childElementCount > 0)) return;
      commanderNodesSig = sig;

      if (!nodes.length) {
        ring.hidden = true;
        ring.replaceChildren();
        return;
      }

      ring.hidden = false;
      const chips = nodes.map(n => {
        const isLocal = !n.node_id || n.node_id === commanderLocalNodeId || n.role === 'hub';
        const targetKey = isLocal ? 'local' : String(n.node_id);
        const selected = commanderTargetNodeId === targetKey;
        const trustTier = normalizeNodeTrustTier(n.trust_tier, isLocal);
        const trustMeta = TRUST_TIER_META[trustTier];
        const chip = el('button', '', 'saber-node-chip' + (selected ? ' is-selected' : ''));
        chip.type = 'button';
        chip.dataset.status = String(n.status || 'offline');
        chip.dataset.form = String(n.form_id || 'knight');
        chip.dataset.trustTier = trustTier;
        if (n.actor || n.node_id) chip.dataset.memberId = String(n.actor || n.node_id);
        chip.setAttribute('aria-pressed', String(selected));

        const dot = el('span', '', 'saber-node-dot');
        dot.setAttribute('aria-hidden', 'true');
        const formLabel = el('span', String(n.form_name || n.form_id || 'Saber'), 'saber-node-form');
        const agentCount = Number(n.local_agent_count || 0);
        const meta = el('span', `${isLocal ? '中枢' : (n.os_family || 'peer')} · ${agentCount} Agent`, 'saber-node-meta');
        chip.append(dot, formLabel, meta);
        if (!isLocal) {
          const trustBadge = el('span', trustMeta.shortLabel, `saber-trust-tag ${trustMeta.className}`);
          trustBadge.dataset.trustTier = trustTier;
          chip.append(trustBadge);
        }
        const transportInfo = TRANSPORT_META[String(n.active_transport || '').trim()];
        if (transportInfo && !isLocal) {
          const tBadge = el('span', transportInfo.label, 'saber-transport-badge');
          tBadge.dataset.tone = transportInfo.tone;
          chip.append(tBadge);
        }
        const transportTip = transportInfo ? ` · 通道: ${transportInfo.label}` : '';
        const trustTip = isLocal ? ' · 本机中枢' : ` · ${trustMeta.label}（${trustMeta.desc}）`;
        chip.title = `${n.display_name || n.node_id} (${n.status || 'offline'}) · 本机挂载 ${agentCount} 位 Agent${trustTip}${transportTip}`;
        chip.addEventListener('click', () => {
          selectTargetNode(targetKey);
        });
        return chip;
      });
      ring.replaceChildren(...chips);
    }

    function renderStatus() {
      const block = document.getElementById('sanctuary-commander-block');
      if (block) block.hidden = !commanderEnabled;
      const standby = document.getElementById('sanctuary-commander-standby');
      if (standby) standby.hidden = commanderEnabled;

      const status = commanderStatus || {};
      const running = Boolean(status.running);
      const paused = Boolean(status.paused);
      const revoked = Boolean(status.revoked);
      const rawMode = String(status.mode || '').trim().toLowerCase();
      const rawRuntime = String(status.runtime_mode || status.framework || '').trim().toLowerCase();
      const isNativeLite = rawRuntime === 'native-lite' || rawMode === 'native-lite';
      const resolvedRuntimeMode = running ? (isNativeLite ? 'native-lite' : 'google-adk') : 'offline';
      const TRUST_TIER_META = getTrustTierMeta();

      const runtimePill = document.getElementById('saber-cmd-runtime');
      const runtimeLabel = document.getElementById('saber-cmd-runtime-label');
      if (runtimePill && runtimeLabel) {
        let state = 'offline';
        let label = 'Sidecar 待机';
        if (revoked) {
          state = 'revoked';
          label = '已撤回';
        } else if (running && paused) {
          state = 'paused';
          label = isNativeLite ? '原生内核 · 已暂停' : 'ADK 引擎 · 已暂停';
        } else if (running && isNativeLite) {
          state = 'native-lite';
          label = '原生内核在线';
        } else if (running && rawMode === 'fallback') {
          state = 'fallback';
          label = 'ADK 引擎在线 · 兜底';
        } else if (running) {
          state = 'online';
          label = 'ADK 引擎在线';
        }
        runtimePill.dataset.state = state;
        runtimePill.dataset.runtimeMode = resolvedRuntimeMode;
        runtimeLabel.textContent = label;
        const parts = [];
        parts.push(`内核: ${isNativeLite ? 'native-lite (原生轻量引擎)' : (status.framework || 'google-adk')}`);
        if (status.adk_version && !isNativeLite) parts.push(`ADK ${status.adk_version}`);
        if (status.mode) parts.push(`模式: ${status.mode}`);
        if (status.model) parts.push(`模型: ${status.model}`);
        if (status.charter?.daily_budget_tokens) {
          const used = Number(status.charter.tokens_used_today || 0);
          const cap = Number(status.charter.daily_budget_tokens || 0);
          parts.push(`今日预算: ${used}/${cap} tokens`);
        }
        if (!running && status.note) parts.push(status.note);
        runtimePill.title = parts.length ? parts.join(' · ') : 'Saber 独立 Sidecar 当前处于待机状态';
      }

      const memCount = Number.isFinite(Number(status.memory_count))
        ? Number(status.memory_count)
        : commanderMemories.length;
      const memToggle = document.getElementById('saber-memory-toggle');
      const memLabel = document.getElementById('saber-memory-label');
      if (memLabel) memLabel.textContent = `记忆 (${memCount})`;
      if (memToggle) {
        memToggle.setAttribute('aria-expanded', String(commanderMemoryOpen));
        memToggle.title = commanderMemoryOpen ? '收起 Saber 长期记忆' : `展开 Saber 长期记忆（共 ${memCount} 条）`;
      }

      const a2aBadge = document.getElementById('saber-a2a-badge');
      if (a2aBadge) {
        const a2aReady = running && status.a2a_enabled !== false;
        a2aBadge.textContent = a2aReady ? 'A2A 就绪' : 'A2A 待机';
        a2aBadge.dataset.ready = String(a2aReady);
        const cardUrl = status.a2a_card_url || '/.well-known/agent.json';
        a2aBadge.title = `A2A AgentCard · ${cardUrl}`;
      }

      const pauseBtn = document.getElementById('saber-pause-btn');
      if (pauseBtn) {
        const nextAction = paused ? 'resume' : 'pause';
        pauseBtn.dataset.action = nextAction;
        pauseBtn.disabled = !running || revoked || commanderControlBusy;
        pauseBtn.classList.toggle('is-amber', running && paused && !revoked);
        pauseBtn.title = paused ? '恢复 Saber 统筹执行' : '暂停 Saber 接收新指令';
        pauseBtn.replaceChildren(
          svgIcon(paused ? 'icon-play' : 'icon-pause', 'glyph saber-cmd-glyph'),
          el('span', paused ? '恢复' : '暂停'),
        );
      }

      const revokeBtn = document.getElementById('saber-revoke-btn');
      if (revokeBtn) {
        const nextAction = revoked ? 'reinstate' : 'revoke';
        revokeBtn.dataset.action = nextAction;
        revokeBtn.disabled = commanderControlBusy;
        revokeBtn.classList.toggle('is-danger', !revoked);
        revokeBtn.classList.toggle('is-reinstate', revoked);
        revokeBtn.textContent = revoked ? '恢复授权' : '撤回授权';
        revokeBtn.title = revoked
          ? '恢复 Saber 在本工作区的统筹授权'
          : '立即撤回 Saber 账本授权并熔断模型网关';
      }

      const selectedRemote = getSelectedRemoteNode();
      const isRemoteTarget = Boolean(selectedRemote);
      const sendBtn = document.getElementById('saber-cmd-send');
      if (sendBtn) {
        const blocked = isRemoteTarget ? false : (revoked || (running && paused));
        sendBtn.disabled = commanderBusy || blocked;
        if (!isRemoteTarget && revoked) sendBtn.title = 'Saber 授权已撤回，请先恢复授权';
        else if (!isRemoteTarget && running && paused) sendBtn.title = 'Saber 已暂停，请先点击恢复';
        else if (isRemoteTarget) sendBtn.title = `跨机下达统筹指令至 ${selectedRemote.display_name || selectedRemote.node_id} (Ctrl+Enter)`;
        else sendBtn.title = '向 Saber 下达统筹指令 (Ctrl+Enter)';
        const sendLabel = sendBtn.querySelector('span');
        if (sendLabel) sendLabel.textContent = commanderBusy ? '统筹中…' : (isRemoteTarget ? '跨机下达' : '下达指令');
      }

      const hintEl = document.getElementById('saber-cmd-hint');
      if (hintEl) {
        if (selectedRemote) {
          const tierMeta = TRUST_TIER_META[normalizeNodeTrustTier(selectedRemote.trust_tier, false)];
          hintEl.textContent = `目标：${selectedRemote.node_id} · ${tierMeta.shortLabel}`;
        } else {
          hintEl.textContent = '统筹全权 · 红线归机主';
        }
      }

      const formBadge = document.getElementById('saber-node-form-badge');
      if (formBadge) {
        const curForm = getCurrentFormId();
        const formName = status.form_name || getFormDef(status.form_id || curForm).name || '圣光骑士';
        const nodeLabel = status.node_id || commanderLocalNodeId || '本机节点';
        formBadge.textContent = `${formName} · ${nodeLabel}`;
        formBadge.dataset.form = String(status.form_id || curForm || 'knight');
        formBadge.title = `当前节点 Saber 形态：${formName}（${nodeLabel}）`;
      }

      renderPersonalCoreStrip();
      renderFederatedNodesRing();
      renderRemoteHandoffBanner();
    }

    function buildCommanderRunsSig(runs) {
      const runningFlag = commanderStatus?.running ? '1' : '0';
      return runningFlag + '\n' + (runs || []).slice(0, 3).map(r => [
        r?.id || '',
        r?.status || '',
        r?.summary || '',
        r?.ruling || '',
        r?.prompt || '',
        r?.thread_id || '',
        r?.roundtable_id || '',
        Array.isArray(r?.task_ids) ? r.task_ids.length : 0,
        Array.isArray(r?.tool_trace) ? r.tool_trace.length : 0,
        r?.latency_ms ?? r?.duration_ms ?? '',
        r?.created_at || '',
      ].join('\x1f')).join('\n');
    }

    function renderRuns(force = false) {
      const listEl = document.getElementById('saber-runs-list');
      const countEl = document.getElementById('saber-runs-count');
      if (!listEl) return;

      const totalRuns = Number.isFinite(Number(commanderStatus?.runs_total))
        ? Number(commanderStatus.runs_total)
        : commanderRuns.length;
      if (countEl) countEl.textContent = String(totalRuns);

      const recent = (Array.isArray(commanderRuns) ? commanderRuns : []).slice(0, 3);
      const sig = buildCommanderRunsSig(recent);
      if (!force && sig === commanderRunsSig && listEl.childElementCount > 0) return;
      commanderRunsSig = sig;

      if (!recent.length) {
        const emptyText = commanderStatus?.running
          ? '暂无统筹记录，可直接在上方下达指令。'
          : 'Sidecar 待机中，启动后将同步统筹记录。';
        listEl.replaceChildren(el('p', emptyText, 'saber-runs-empty'));
        return;
      }

      const v35Ui = window.avalonV35Ui || null;
      const items = recent.map(run => {
        const item = el('article', '', 'saber-run-item');
        item.dataset.runId = String(run.id || '');

        const top = el('div', '', 'saber-run-top');
        const statusMeta = COMMANDER_RUN_STATUS[run.status] || {label: run.status || '执行中', tone: 'active'};
        const chip = el('span', statusMeta.label, 'saber-run-status');
        chip.dataset.tone = statusMeta.tone;
        const summaryRaw = String(run.summary || run.ruling || run.prompt || '统筹执行').trim();
        const summary = el('span', summaryRaw, 'saber-run-summary');
        summary.title = summaryRaw;
        top.append(chip, summary);

        const routeMeta = resolveRunRouteMeta(run, commanderNodes, commanderLocalNodeId);
        if (routeMeta && typeof v35Ui?.buildRouteProvenanceBadge === 'function') {
          const badge = v35Ui.buildRouteProvenanceBadge(routeMeta, {hideLocal: true});
          if (badge) top.append(badge);
        }
        item.append(top);

        const hasThread = Boolean(run.thread_id);
        const hasRt = Boolean(run.roundtable_id);
        const taskCount = Array.isArray(run.task_ids) ? run.task_ids.length : 0;
        const ts = formatCommanderTime(run.created_at);

        if (hasThread || hasRt || taskCount > 0 || ts) {
          const metaRow = el('div', '', 'saber-run-actions');
          if (hasThread) {
            const btn = el('button', '查看原帖', 'saber-run-jump');
            btn.type = 'button';
            btn.addEventListener('click', () => {
              window.avalonSaberCommand?.openThread?.(run.thread_id);
            });
            metaRow.append(btn);
          }
          if (hasRt) {
            const btn = el('button', '进入圆桌', 'saber-run-jump');
            btn.type = 'button';
            btn.addEventListener('click', () => {
              window.avalonSaberCommand?.openRoundtable?.(run.roundtable_id);
            });
            metaRow.append(btn);
          }
          if (taskCount > 0) {
            metaRow.append(el('span', `${taskCount} 任务`, 'saber-run-meta'));
          }
          if (ts) {
            metaRow.append(el('span', ts, 'saber-run-meta'));
          }
          item.append(metaRow);
        }

        // Native v3.5 execution trace rendering (consumes real run.tool_trace + run.latency_ms)
        if (typeof v35Ui?.buildExecutionTraceDetails === 'function') {
          const steps = extractRunTraceSteps(run);
          if (steps.length > 0) {
            const trace = v35Ui.buildExecutionTraceDetails(steps, {
              title: `统筹轨迹 · ${steps.length} 步`,
              statusLabel: run.status || '',
              totalMs: run.latency_ms ?? run.duration_ms ?? run.elapsed_ms,
              tokens: run.tokens_used,
              routeMeta,
            });
            if (trace) item.append(trace);
          }
        }

        return item;
      });

      listEl.replaceChildren(...items);
    }

    function renderMemoryList() {
      const listEl = document.getElementById('saber-memory-list');
      if (!listEl) return;
      if (commanderMemoryLoading) {
        listEl.replaceChildren(el('p', '正在读取 Saber 长期记忆…', 'saber-runs-empty'));
        return;
      }
      if (!commanderMemories.length) {
        const msg = commanderStatus?.running
          ? '暂无长期记忆，可在上方写入偏好或规范。'
          : 'Sidecar 待机，启动后可查看与管理长期记忆。';
        listEl.replaceChildren(el('p', msg, 'saber-runs-empty'));
        return;
      }

      const rows = commanderMemories.map(mem => {
        const row = el('div', '', 'saber-mem-item');
        row.dataset.memoryId = String(mem.id || '');
        const catLabel = COMMANDER_MEM_CATEGORIES[mem.category] || mem.category || '记忆';
        const cat = el('span', catLabel, 'saber-mem-cat');
        const content = el('span', String(mem.content || ''), 'saber-mem-content');
        const delBtn = el('button', '', 'saber-mem-del');
        delBtn.type = 'button';
        delBtn.setAttribute('aria-label', '删除这条长期记忆');
        delBtn.title = '删除这条记忆';
        delBtn.append(svgIcon('icon-trash', 'glyph saber-cmd-glyph'));
        delBtn.addEventListener('click', async () => {
          if (!window.avalonSaberCommand?.deleteMemory || !mem.id) return;
          delBtn.disabled = true;
          setMemoryFeedback('');
          try {
            await window.avalonSaberCommand.deleteMemory(mem.id);
            commanderMemories = commanderMemories.filter(item => item.id !== mem.id);
            if (commanderStatus && Number.isFinite(Number(commanderStatus.memory_count))) {
              commanderStatus = {...commanderStatus, memory_count: Math.max(0, Number(commanderStatus.memory_count) - 1)};
            }
            renderStatus();
            renderMemoryList();
          } catch (err) {
            delBtn.disabled = false;
            setMemoryFeedback(err?.message || '删除记忆失败', 'error');
          }
        });
        row.append(cat, content, delBtn);
        return row;
      });

      listEl.replaceChildren(...rows);
    }

    async function loadMemories() {
      if (!window.avalonSaberCommand?.loadMemory) {
        commanderMemories = [];
        renderMemoryList();
        return;
      }
      commanderMemoryLoading = true;
      setMemoryFeedback('');
      renderMemoryList();
      try {
        const res = await window.avalonSaberCommand.loadMemory(30);
        commanderMemories = Array.isArray(res?.memories) ? res.memories : [];
        if (commanderStatus && Number.isFinite(Number(res?.total))) {
          commanderStatus = {...commanderStatus, memory_count: Number(res.total)};
          renderStatus();
        }
      } catch (err) {
        commanderMemories = [];
        setMemoryFeedback(err?.message || '读取记忆失败', 'error');
      } finally {
        commanderMemoryLoading = false;
        renderMemoryList();
        invalidateSkySpots();
      }
    }

    function setMemoryOpen(open) {
      commanderMemoryOpen = Boolean(open);
      const drawer = document.getElementById('saber-memory-drawer');
      if (drawer) drawer.hidden = !commanderMemoryOpen;
      renderStatus();
      if (commanderMemoryOpen) {
        loadMemories();
      } else {
        invalidateSkySpots();
      }
    }

    async function handleSubmit(ev) {
      ev.preventDefault();
      const input = document.getElementById('saber-cmd-input');
      if (!input || commanderBusy) return;
      const prompt = input.value.trim();
      if (!prompt) {
        input.focus();
        return;
      }
      if (!window.avalonSaberCommand?.submit) {
        setCommanderFeedback('指挥通道尚未就绪，请稍后重试。', 'error');
        return;
      }

      const targetSelect = document.getElementById('saber-cmd-target-node');
      const targetNodeId = targetSelect && targetSelect.value ? targetSelect.value : commanderTargetNodeId;
      const isRemote = Boolean(targetNodeId && targetNodeId !== 'local' && targetNodeId !== commanderLocalNodeId);

      commanderBusy = true;
      renderStatus();
      try { window.dispatchEvent(new CustomEvent('avalon:saber-signal', {detail: {kind: 'commander.busy', busy: true}})); } catch {}
      setCommanderFeedback(
        isRemote ? `正在向远端 Saber 节点「${targetNodeId}」跨端投递指令…` : 'Saber 正在统筹拆解与调度…',
        'neutral',
      );
      const rig = getStageRig();
      if (rig) rig.triggerMotion('greet');
      triggerPulse('gold');

      let finalRunStatus = '';
      let submitFailed = false;
      try {
        const res = await window.avalonSaberCommand.submit(prompt, undefined, isRemote ? targetNodeId : '');
        input.value = '';
        commanderLastReply = res || null;
        renderReply(commanderLastReply);
        const runStatus = res?.run?.status || '';
        finalRunStatus = runStatus;
        const statusLabel = COMMANDER_RUN_STATUS[runStatus]?.label || '已完成';
        setCommanderFeedback(`指令已统筹（${statusLabel}）`, runStatus === 'awaiting_human_gate' ? 'warn' : 'ok');
        const activeRig = getStageRig();
        if (activeRig) {
          activeRig.triggerMotion('greet');
          activeRig.setLipSync(0.74);
          setTimeout(() => {
            const cur = getStageRig();
            if (cur) cur.setLipSync(0);
          }, 720);
        }
        triggerPulse(runStatus === 'awaiting_human_gate' ? 'warn' : 'ok');
        if (commanderMemoryOpen) loadMemories();
      } catch (err) {
        submitFailed = true;
        if (err?.policyDenied) {
          const policyMsg = err.message || `权限策略已拦截：对端节点「${targetNodeId}」当前为外部受控节点（external_peer），禁止跨机操控其 Saber。`;
          setCommanderFeedback(policyMsg, 'warn');
          commanderLastReply = {
            policy_denied: true,
            reply: policyMsg,
            node_id: err.targetNodeId || targetNodeId,
          };
          renderReply(commanderLastReply);
        } else {
          setCommanderFeedback(err?.message || '下达指令失败，请确认 Saber Sidecar 已启动。', 'error');
        }
        triggerPulse('warn');
      } finally {
        commanderBusy = false;
        renderStatus();
        try { window.dispatchEvent(new CustomEvent('avalon:saber-signal', {detail: {kind: 'commander.busy', busy: false, runStatus: finalRunStatus, error: submitFailed}})); } catch {}
      }
    }

    async function handleControl(action) {
      if (!action || commanderControlBusy) return;
      if (!window.avalonSaberCommand?.control) {
        setCommanderFeedback('控制通道尚未就绪。', 'error');
        return;
      }
      commanderControlBusy = true;
      renderStatus();
      setCommanderFeedback('');
      try {
        await window.avalonSaberCommand.control(action);
        const msgMap = {
          pause: '已暂停 Saber 接收新指令',
          resume: '已恢复 Saber 统筹运行',
          revoke: '已撤回 Saber 授权并熔断通道，随时可恢复',
          reinstate: '已恢复 Saber 统筹授权',
        };
        const toneMap = {pause: 'warn', resume: 'ok', revoke: 'error', reinstate: 'ok'};
        setCommanderFeedback(msgMap[action] || '控制指令已生效', toneMap[action] || 'neutral');
        triggerPulse(action === 'revoke' ? 'crit' : action === 'pause' ? 'warn' : 'ok');
      } catch (err) {
        setCommanderFeedback(err?.message || '切换控制状态失败', 'error');
      } finally {
        commanderControlBusy = false;
        renderStatus();
      }
    }

    function selectTargetNode(targetKey) {
      const clean = targetKey ? String(targetKey) : 'local';
      commanderTargetNodeId = clean;
      const sel = document.getElementById('saber-cmd-target-node');
      if (sel) sel.value = clean;
      renderFederatedNodesRing(true);
      renderStatus();
      return commanderTargetNodeId;
    }

    function buildStandbyCard() {
      const box = el('section', '', 'sanctuary-block sanctuary-standby-box');
      box.id = 'sanctuary-commander-standby';
      box.setAttribute('aria-label', 'Saber 统筹指挥台待机');
      box.hidden = commanderEnabled;

      const head = el('div', '', 'sanctuary-standby-head');
      head.append(
        svgIcon('icon-shield', 'glyph saber-cmd-glyph'),
        el('strong', '统筹指挥台待机'),
      );
      const desc = el(
        'p',
        '当前账号或会话未启用机主统筹权限。可切换到「星环与形态」查看 Agent 轨道与实时指标，或前往 N 方圆桌协同。',
        'sanctuary-standby-desc',
      );
      const actions = el('div', '', 'sanctuary-standby-actions');
      const toOrbitBtn = el('button', '查看星环与形态', 'sanctuary-ghost-btn');
      toOrbitBtn.type = 'button';
      toOrbitBtn.addEventListener('click', () => setTab('orbit', true));
      const toRtBtn = el('button', '进入 N 方圆桌', 'sanctuary-cta-btn');
      toRtBtn.type = 'button';
      toRtBtn.addEventListener('click', () => onNavigate('roundtable'));
      actions.append(toOrbitBtn, toRtBtn);
      box.append(head, desc, actions);
      return box;
    }

    function buildMeshOpsBlock() {
      const block = el('section', '', 'v35-sanctuary-ops');
      block.id = 'v35-sanctuary-ops';
      block.setAttribute('aria-label', '网络诊断与跨机增量同步');

      const head = el('div', '', 'v35-sanctuary-ops-head');
      head.append(el('strong', '网络体检与跨机同步'));
      const pill = el('span', '就绪', 'pill rt-meta-pill');
      pill.id = 'v35-sanctuary-ops-pill';
      head.append(pill);

      const summary = el('p', '点击「3 秒体检」检测 Tailscale / 防火墙 / 节点延迟，或触发跨机增量同步。', 'v35-sanctuary-ops-summary');
      summary.id = 'v35-sanctuary-ops-summary';

      const btns = el('div', '', 'v35-sanctuary-ops-btns');
      const diagBtn = el('button', '3 秒网络诊断', 'quiet pair-mini-btn');
      diagBtn.type = 'button';
      diagBtn.addEventListener('click', () => {
        if (typeof window.avalonMeshOps?.runDiagnostics === 'function') {
          window.avalonMeshOps.runDiagnostics(true);
        } else if (typeof window.dispatchEvent === 'function' && typeof CustomEvent === 'function') {
          window.dispatchEvent(new CustomEvent('avalon:run-diagnostics', {detail: {nodeId: commanderLocalNodeId || 'local'}}));
        } else {
          window.avalonPairing?.open?.();
        }
      });

      const syncBtn = el('button', '立即跨机同步', 'primary pair-mini-btn');
      syncBtn.type = 'button';
      syncBtn.addEventListener('click', () => {
        if (typeof window.avalonMeshOps?.triggerSync === 'function') {
          window.avalonMeshOps.triggerSync('');
        } else {
          window.avalonPairing?.open?.();
        }
      });

      btns.append(diagBtn, syncBtn);
      block.append(head, summary, btns);
      return block;
    }

    function buildCommanderBlock() {
      const section = el('section', '', 'sanctuary-block sanctuary-commander-block');
      section.id = 'sanctuary-commander-block';
      section.setAttribute('aria-label', 'Saber 统筹指挥台');
      section.hidden = !commanderEnabled;

      const head = el('div', '', 'saber-cmd-head');
      const titleWrap = el('div', '', 'saber-cmd-title-wrap');
      titleWrap.append(
        svgIcon('icon-shield', 'glyph saber-cmd-glyph'),
        el('h3', 'Saber 统筹指挥台', 'sanctuary-block-title saber-cmd-title'),
      );
      const runtimePill = el('span', '', 'saber-cmd-runtime');
      runtimePill.id = 'saber-cmd-runtime';
      runtimePill.dataset.state = 'offline';
      const runtimeDot = el('span', '', 'saber-cmd-dot');
      runtimeDot.setAttribute('aria-hidden', 'true');
      const runtimeLabel = el('span', 'Sidecar 待机');
      runtimeLabel.id = 'saber-cmd-runtime-label';
      runtimePill.append(runtimeDot, runtimeLabel);
      head.append(titleWrap, runtimePill);

      const nodeMetaBar = el('div', '', 'saber-node-meta-bar');
      const formBadge = el('span', '圣光骑士 · 本机节点', 'saber-node-form-badge');
      formBadge.id = 'saber-node-form-badge';
      formBadge.dataset.form = 'knight';
      const nodeMetaRight = el('div', '', 'saber-node-meta-right');
      const nodesCount = el('span', '单节点', 'saber-nodes-count');
      nodesCount.id = 'saber-nodes-count';
      const pairBtn = el('button', '', 'saber-pair-trigger');
      pairBtn.id = 'saber-pair-node-btn';
      pairBtn.type = 'button';
      pairBtn.title = '生成配对钥匙或 6 位短码，局域网/Tailscale 免配置直连或跨网 E2EE 配对';
      pairBtn.append(svgIcon('icon-link', 'glyph saber-cmd-glyph'), el('span', '多端配对'));
      pairBtn.addEventListener('click', () => {
        window.avalonPairing?.open?.();
      });
      nodeMetaRight.append(nodesCount, pairBtn);
      nodeMetaBar.append(formBadge, nodeMetaRight);

      const nodesRing = el('div', '', 'saber-federated-nodes-ring');
      nodesRing.id = 'saber-federated-nodes-ring';
      nodesRing.setAttribute('role', 'group');
      nodesRing.setAttribute('aria-label', '多形态多节点星环');
      nodesRing.hidden = true;

      const remoteHandoff = el('div', '', 'saber-remote-handoff');
      remoteHandoff.id = 'saber-remote-handoff';
      remoteHandoff.setAttribute('role', 'status');
      remoteHandoff.hidden = true;

      const form = el('form', '', 'saber-cmd-form');
      form.id = 'saber-cmd-form';
      const input = document.createElement('textarea');
      input.id = 'saber-cmd-input';
      input.className = 'saber-cmd-input';
      input.rows = 2;
      input.maxLength = 2000;
      input.setAttribute('aria-label', '给 Saber 下达统筹指令');
      input.placeholder = '给 Saber 下达统筹指令（如：跨 Agent 调研并出方案）…';
      input.addEventListener('keydown', ev => {
        if ((ev.ctrlKey || ev.metaKey) && ev.key === 'Enter' && !ev.isComposing) {
          ev.preventDefault();
          if (typeof form.requestSubmit === 'function') form.requestSubmit();
          else form.dispatchEvent(new Event('submit', {cancelable: true, bubbles: true}));
        }
      });

      const footer = el('div', '', 'saber-cmd-footer');
      const targetSelect = document.createElement('select');
      targetSelect.id = 'saber-cmd-target-node';
      targetSelect.className = 'saber-cmd-target-select';
      targetSelect.setAttribute('aria-label', '选择目标 Saber 节点');
      targetSelect.append(new Option('本机 Saber', 'local'));
      targetSelect.hidden = true;
      targetSelect.addEventListener('change', () => {
        selectTargetNode(targetSelect.value || 'local');
      });
      const hint = el('span', '统筹全权 · 红线归机主', 'saber-cmd-hint');
      hint.id = 'saber-cmd-hint';
      const sendBtn = el('button', '', 'saber-cmd-send');
      sendBtn.id = 'saber-cmd-send';
      sendBtn.type = 'submit';
      sendBtn.append(svgIcon('icon-send', 'glyph saber-cmd-glyph'), el('span', '下达指令'));
      footer.append(targetSelect, hint, sendBtn);
      form.append(input, footer);
      form.addEventListener('submit', handleSubmit);

      const feedback = el('p', '', 'saber-cmd-feedback');
      feedback.id = 'saber-cmd-feedback';
      feedback.setAttribute('role', 'status');
      feedback.setAttribute('aria-live', 'polite');
      feedback.hidden = true;

      const replyBox = el('div', '', 'saber-cmd-reply');
      replyBox.id = 'saber-cmd-reply';
      replyBox.hidden = true;

      const personalCoreStrip = el('div', '', 'saber-core-strip');
      personalCoreStrip.id = 'saber-personal-core';
      personalCoreStrip.setAttribute('aria-label', 'Saber Personal Agent 核心能力');

      const corePillsRow = el('div', '', 'saber-core-pills-row');
      const coreMemPill = el('button', '', 'saber-core-chip');
      coreMemPill.id = 'saber-core-mem-pill';
      coreMemPill.type = 'button';
      const coreMemText = el('span', '核心记忆 0', 'saber-core-chip-label');
      coreMemText.id = 'saber-core-mem-text';
      const coreFtsBadge = el('span', 'FTS5', 'saber-core-fts-badge');
      coreFtsBadge.id = 'saber-core-fts-badge';
      coreFtsBadge.dataset.active = 'false';
      coreMemPill.append(svgIcon('icon-brain', 'glyph saber-cmd-glyph'), coreMemText, coreFtsBadge);
      coreMemPill.addEventListener('click', () => setMemoryOpen(!commanderMemoryOpen));

      const coreSkillsPill = el('button', '', 'saber-core-chip');
      coreSkillsPill.id = 'saber-core-skills-pill';
      coreSkillsPill.type = 'button';
      coreSkillsPill.setAttribute('aria-expanded', 'false');
      coreSkillsPill.setAttribute('aria-controls', 'saber-core-skills-list');
      const coreSkillsText = el('span', '技能 (0)', 'saber-core-chip-label');
      coreSkillsText.id = 'saber-core-skills-text';
      coreSkillsPill.append(svgIcon('icon-layers', 'glyph saber-cmd-glyph'), coreSkillsText);
      coreSkillsPill.addEventListener('click', () => {
        commanderSkillsOpen = !commanderSkillsOpen;
        renderPersonalCoreStrip();
        invalidateSkySpots();
      });
      corePillsRow.append(coreMemPill, coreSkillsPill);

      const coreSkillsList = el('div', '', 'saber-core-skills-list');
      coreSkillsList.id = 'saber-core-skills-list';
      coreSkillsList.hidden = true;

      const coreHbRow = el('div', '', 'saber-core-hb-row');
      coreHbRow.id = 'saber-core-hb-row';
      const hbInfo = el('div', '', 'saber-core-hb-info');
      const hbDot = el('span', '', 'saber-hb-dot');
      hbDot.id = 'saber-hb-dot';
      hbDot.dataset.tone = 'idle';
      hbDot.setAttribute('aria-hidden', 'true');
      const hbTitle = el('span', '巡检心跳', 'saber-hb-title');
      const hbStatus = el('span', '待机', 'saber-hb-status');
      hbStatus.id = 'saber-hb-status';
      hbInfo.append(hbDot, hbTitle, hbStatus);

      const hbActions = el('div', '', 'saber-core-hb-actions');
      const hbToggleBtn = el('button', '开启', 'saber-core-mini-btn');
      hbToggleBtn.id = 'saber-hb-toggle-btn';
      hbToggleBtn.type = 'button';
      hbToggleBtn.disabled = true;
      hbToggleBtn.addEventListener('click', handleHeartbeatToggle);

      const hbRunBtn = el('button', '', 'saber-core-mini-btn is-run');
      hbRunBtn.id = 'saber-hb-run-btn';
      hbRunBtn.type = 'button';
      hbRunBtn.disabled = true;
      hbRunBtn.append(svgIcon('icon-refresh', 'glyph saber-cmd-glyph'), el('span', '巡检'));
      hbRunBtn.addEventListener('click', handleHeartbeatRunNow);

      hbActions.append(hbToggleBtn, hbRunBtn);
      coreHbRow.append(hbInfo, hbActions);

      personalCoreStrip.append(corePillsRow, coreSkillsList, coreHbRow);

      const charterBar = el('div', '', 'saber-charter-bar');
      const memBtn = el('button', '', 'saber-charter-btn');
      memBtn.id = 'saber-memory-toggle';
      memBtn.type = 'button';
      memBtn.setAttribute('aria-expanded', 'false');
      memBtn.setAttribute('aria-controls', 'saber-memory-drawer');
      const memLabel = el('span', '记忆 (0)');
      memLabel.id = 'saber-memory-label';
      memBtn.append(svgIcon('icon-brain', 'glyph saber-cmd-glyph'), memLabel);
      memBtn.addEventListener('click', () => setMemoryOpen(!commanderMemoryOpen));

      const a2aBadge = el('span', 'A2A 待机', 'saber-a2a-badge');
      a2aBadge.id = 'saber-a2a-badge';
      a2aBadge.dataset.ready = 'false';
      a2aBadge.title = 'A2A AgentCard · /.well-known/agent.json';

      const pauseBtn = el('button', '', 'saber-charter-btn');
      pauseBtn.id = 'saber-pause-btn';
      pauseBtn.type = 'button';
      pauseBtn.dataset.action = 'pause';
      pauseBtn.disabled = true;
      pauseBtn.append(svgIcon('icon-pause', 'glyph saber-cmd-glyph'), el('span', '暂停'));
      pauseBtn.addEventListener('click', () => handleControl(pauseBtn.dataset.action));

      const revokeBtn = el('button', '撤回授权', 'saber-charter-btn is-danger');
      revokeBtn.id = 'saber-revoke-btn';
      revokeBtn.type = 'button';
      revokeBtn.dataset.action = 'revoke';
      revokeBtn.addEventListener('click', () => handleControl(revokeBtn.dataset.action));

      charterBar.append(memBtn, a2aBadge, pauseBtn, revokeBtn);

      const memDrawer = el('div', '', 'saber-memory-drawer');
      memDrawer.id = 'saber-memory-drawer';
      memDrawer.setAttribute('role', 'region');
      memDrawer.setAttribute('aria-label', 'Saber 长期记忆');
      memDrawer.hidden = true;

      const memAddForm = el('form', '', 'saber-mem-add');
      memAddForm.id = 'saber-memory-add-form';
      const memInput = document.createElement('input');
      memInput.id = 'saber-memory-input';
      memInput.className = 'saber-mem-input';
      memInput.type = 'text';
      memInput.maxLength = 500;
      memInput.autocomplete = 'off';
      memInput.setAttribute('aria-label', '新增 Saber 长期记忆');
      memInput.placeholder = '写入偏好、规范或项目记忆…';

      const memAddRow = el('div', '', 'saber-mem-add-row');
      const memCat = document.createElement('select');
      memCat.id = 'saber-memory-cat';
      memCat.className = 'saber-mem-cat-select';
      memCat.setAttribute('aria-label', '记忆分类');
      for (const [val, text] of Object.entries(COMMANDER_MEM_CATEGORIES)) {
        memCat.append(new Option(text, val));
      }
      const memAddBtn = el('button', '记下', 'saber-mem-add-btn');
      memAddBtn.id = 'saber-memory-add-btn';
      memAddBtn.type = 'submit';
      memAddRow.append(memCat, memAddBtn);
      memAddForm.append(memInput, memAddRow);
      memAddForm.addEventListener('submit', async ev => {
        ev.preventDefault();
        const text = memInput.value.trim();
        if (!text || memAddBtn.disabled) return;
        if (!window.avalonSaberCommand?.addMemory) {
          setMemoryFeedback('记忆通道尚未就绪。', 'error');
          return;
        }
        memAddBtn.disabled = true;
        setMemoryFeedback('');
        try {
          await window.avalonSaberCommand.addMemory(text, memCat.value || 'preference');
          memInput.value = '';
          await loadMemories();
        } catch (err) {
          setMemoryFeedback(err?.message || '写入记忆失败', 'error');
        } finally {
          memAddBtn.disabled = false;
        }
      });

      const memFeedback = el('p', '', 'saber-cmd-feedback');
      memFeedback.id = 'saber-memory-feedback';
      memFeedback.setAttribute('role', 'status');
      memFeedback.hidden = true;

      const coreBlocksBox = el('div', '', 'saber-core-blocks-box');
      coreBlocksBox.id = 'saber-core-blocks-box';
      coreBlocksBox.hidden = true;

      const memList = el('div', '', 'saber-mem-list');
      memList.id = 'saber-memory-list';
      memList.setAttribute('aria-label', '已保存的长期记忆列表');
      memDrawer.append(coreBlocksBox, memAddForm, memFeedback, memList);

      const runsSection = el('div', '', 'saber-runs-section');
      const runsHead = el('div', '', 'saber-runs-head');
      runsHead.append(el('span', '近期统筹记录', 'saber-runs-label'));
      const runsCount = el('span', '0', 'saber-runs-count');
      runsCount.id = 'saber-runs-count';
      runsHead.append(runsCount);
      const runsList = el('div', '', 'saber-runs-list');
      runsList.id = 'saber-runs-list';
      runsList.setAttribute('aria-label', '近期 Saber 统筹记录');
      runsSection.append(runsHead, runsList);

      section.append(head, nodeMetaBar, nodesRing, remoteHandoff, form, feedback, replyBox, personalCoreStrip, charterBar, memDrawer, runsSection);
      return section;
    }

    function updateState(status = null, runs = null, options = null) {
      if (options && typeof options.enabled === 'boolean') {
        commanderEnabled = options.enabled;
        if (!commanderEnabled) {
          commanderLastReply = null;
          commanderMemoryOpen = false;
          commanderMemories = [];
          commanderNodes = [];
          commanderLocalNodeId = '';
          commanderTargetNodeId = 'local';
          commanderSkills = null;
          commanderHeartbeat = null;
          commanderCoreMemory = null;
          commanderSkillsOpen = false;
          const drawer = document.getElementById('saber-memory-drawer');
          if (drawer) drawer.hidden = true;
          setCommanderFeedback('');
          renderReply(null);
        }
      }
      if (status !== undefined) {
        commanderStatus = status;
      }
      if (Array.isArray(runs)) {
        commanderRuns = runs;
      } else if (runs === null && options?.reset) {
        commanderRuns = [];
      }
      let nodesChanged = false;
      if (options && Array.isArray(options.nodes)) {
        commanderNodes = options.nodes;
        nodesChanged = true;
      }
      if (options && typeof options.localNodeId === 'string') {
        commanderLocalNodeId = options.localNodeId;
        nodesChanged = true;
      }
      if (options && Object.hasOwn(options, 'skills')) {
        commanderSkills = options.skills;
      }
      if (options && Object.hasOwn(options, 'heartbeat')) {
        commanderHeartbeat = options.heartbeat;
      }
      if (options && Object.hasOwn(options, 'coreMemory')) {
        commanderCoreMemory = options.coreMemory;
      }
      renderStatus();
      renderRuns(false);
      if (commanderMemoryOpen && options?.refreshMemory) {
        loadMemories();
      }
      return {nodesChanged};
    }

    function focusInput() {
      const curMode = getMode();
      if (curMode !== 'sanctuary' && curMode !== 'docked') {
        setMode('sanctuary');
      }
      if (getTab() !== 'commander') {
        setTab('commander', true);
      }
      const block = document.getElementById('sanctuary-commander-block');
      if (block && block.hidden && commanderEnabled) {
        block.hidden = false;
      }
      const input = document.getElementById('saber-cmd-input');
      if (!input) return;
      window.requestAnimationFrame(() => {
        if (typeof block?.scrollIntoView === 'function') {
          block.scrollIntoView({behavior: isReducedMotion() ? 'auto' : 'smooth', block: 'nearest'});
        }
        input.focus();
      });
    }

    return {
      buildCommanderBlock,
      buildStandbyCard,
      buildMeshOpsBlock,
      renderStatus,
      renderRuns,
      renderReply,
      renderPersonalCoreStrip,
      renderFederatedNodesRing,
      renderRemoteHandoffBanner,
      renderMemoryList,
      loadMemories,
      setMemoryOpen,
      selectTargetNode,
      updateState,
      focusInput,
      getLastReply: () => commanderLastReply,
      getNodes: () => commanderNodes,
      getLocalNodeId: () => commanderLocalNodeId,
      getTargetNodeId: () => commanderTargetNodeId,
      getState: () => ({
        enabled: commanderEnabled,
        busy: commanderBusy,
        status: commanderStatus,
        runs: commanderRuns.slice(),
        memoryOpen: commanderMemoryOpen,
        memoriesCount: commanderMemories.length,
      }),
    };
  }

  window.AvalonSanctuaryCommander = Object.freeze({
    COMMANDER_RUN_STATUS,
    COMMANDER_MEM_CATEGORIES,
    formatCommanderTime,
    formatHeartbeatInterval,
    extractRunTraceSteps,
    resolveRunRouteMeta,
    createController,
  });
})();
