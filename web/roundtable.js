'use strict';

/* Avalon v3.3 Multi-Human + Multi-Agent Project Roundtable, Layered Compaction,
 * Multi-Source Context Cards, BYOA Ownership & Three-State Sign-Off Matrix.
 * Strict CSP compliant: pure DOM APIs only, zero raw HTML injection, zero inline styles.
 */
(() => {
  const MAX_PARTICIPANTS = 32;
  const MAX_ROUNDS = 24;
  const MAX_BATCH_ITEMS = 32;
  const LONG_TURN_THRESHOLD = 1600;

  const STATUS_LABELS = Object.freeze({
    open: '讨论中',
    paused: '主持暂停',
    converged: '已收敛签收',
    closed: '已关闭',
  });

  const STANCE_LABELS = Object.freeze({
    analysis: '分析研判',
    agree: '赞同共识',
    disagree: '提出分歧',
    proposal: '行动提案',
    question: '关键追问',
    moderation: '主持人调度',
    arbitration: '主持裁决',
    verification: '沙箱验证',
  });

  const SIGNOFF_DECISION_LABELS = Object.freeze({
    pending: '待签收',
    signed: '已赞同签收',
    reserved: '保留异议签收',
    objected: '反对阻塞',
    stale: '已过期 · 需重签',
  });

  const MENTION_POLICY_LABELS = Object.freeze({
    moderator_only: '仅主持人 @AI',
    allowlisted_humans: '协作者可 @AI',
    manual_confirm: '@AI 需确认',
  });

  const SIGNOFF_POLICY_LABELS = Object.freeze({
    all_active_humans: '全员签收闭环',
    moderator_final: '主持人可定稿',
  });

  const SEAT_ROLE_OPTIONS = Object.freeze([
    {value: 'participant', label: '协作成员'},
    {value: 'architect', label: '架构师 (architect)'},
    {value: 'engineer', label: '工程师 (engineer)'},
    {value: 'reviewer', label: '审查员 (reviewer)'},
    {value: 'security', label: '安全专家 (security)'},
    {value: 'researcher', label: '研究员 (researcher)'},
    {value: 'domain', label: '领域专家 (domain)'},
  ]);

  const SEAT_ROLE_LABELS = Object.freeze(Object.fromEntries(SEAT_ROLE_OPTIONS.map(o => [o.value, o.label.split(' ')[0]])));

  const HANDOFF_STATUS_LABELS = Object.freeze({
    open: '进行中',
    taken: '已承接',
    accepted: '已承接',
    blocked: '待补上下文',
    needs_context: '待补上下文',
    completed: '已结单',
    cancelled: '已取消',
  });

  const VERIFY_PRESETS = Object.freeze([
    {label: 'git status --short（工作树状态）', cmd: 'git status --short'},
    {label: 'git log -n 5 --oneline（近期提交）', cmd: 'git log -n 5 --oneline'},
    {label: 'python3 -m probes.publication_check（隐私发布审计）', cmd: 'python3 -m probes.publication_check'},
    {label: 'node --check web/app.js（前端语法核验）', cmd: 'node --check web/app.js'},
  ]);

  const utf8Encoder = typeof TextEncoder !== 'undefined' ? new TextEncoder() : null;

  let selectedRt = '';
  let selectedRtObj = null;
  let cachedRts = [];
  let cachedHandoffs = [];
  let cachedMemoryCount = 0;
  let activeTab = 'list'; // 'list' | 'handoffs' | 'memory'
  let lastProposal = null;
  let batchItems = [];
  let removeTarget = null;
  let viewerCardText = '';
  let lastInviteCode = '';
  let lastAccountSecret = '';
  let recentCollabNotice = null;
  let lastSeenTurnId = '';
  let detailReqSeq = 0;
  let lastSignoffSig = '';
  let lastTurnsSig = '';
  let batchSeedKey = '';
  let batchDirty = false;
  const signoffDissentDrafts = new Map();
  const expandedTurnIds = new Set();
  const materialsFoldOpenByRt = new Map();
  let quotedTurn = null;

  function renderRtQuotePreview() {
    const bar = panelNode('rt-quote-preview');
    const lbl = panelNode('rt-quote-label');
    if (!bar || !lbl) return;
    if (!quotedTurn || quotedTurn.rtId !== selectedRt) {
      bar.hidden = true;
      lbl.textContent = '';
      return;
    }
    const snippet = String(quotedTurn.text || '').replace(/\s+/g, ' ').trim().slice(0, 88);
    lbl.textContent = `引用 #${quotedTurn.seq} · ${name(quotedTurn.actor)}：${snippet}${quotedTurn.text.length > 88 ? '…' : ''}`;
    bar.hidden = false;
  }

  function clearRtQuote() {
    quotedTurn = null;
    renderRtQuotePreview();
  }

  function setRtQuoteTurn(rt, turn) {
    if (!rt || !turn) return;
    quotedTurn = {
      rtId: rt.id,
      turnId: turn.id,
      seq: turn.seq,
      actor: turn.actor,
      text: String(turn.text || ''),
    };
    renderRtQuotePreview();
    const area = panelNode('rt-human-text');
    if (area) {
      if (turn.actor && turn.actor !== me?.id && !area.value.includes(`@${turn.actor}`)) {
        insertMentionAtCursor(turn.actor);
      } else {
        area.focus();
      }
      area.scrollIntoView({behavior: 'smooth', block: 'nearest'});
    }
  }

  function dispatchTurnFromRoundtable(rt, turn) {
    if (!rt || !turn || isRoundtableOnly()) return;
    const excerpt = String(turn.text || '').replace(/\s+/g, ' ').trim().slice(0, 180);
    const goalText = `跟进圆桌「${(rt.topic || '').slice(0, 48)}」#${turn.seq}（${name(turn.actor)}）：${excerpt}`;
    const dispatchFold = panelNode('rt-dispatch-fold');
    const spawnGoal = panelNode('rt-spawn-goal');
    const spawnTarget = panelNode('rt-spawn-target');
    if (dispatchFold && !dispatchFold.hidden) {
      dispatchFold.open = true;
      if (spawnGoal) spawnGoal.value = goalText;
      if (spawnTarget) {
        const remoteNodes = window.avalonV35Runtime?.getFederatedNodes?.() || [];
        const targetOpts = agentOptions();
        if (targetOpts.length) {
          const prev = spawnTarget.value;
          const localGroup = document.createElement('optgroup');
          localGroup.label = '本机协作 Agent';
          for (const a of targetOpts) {
            localGroup.append(new Option(`${a.name || a.id} (${a.id})`, a.id));
          }
          const groups = [localGroup];
          const remotePeers = remoteNodes.filter(n => n && n.node_id && n.role !== 'hub' && n.status === 'online');
          if (remotePeers.length) {
            const remGroup = document.createElement('optgroup');
            remGroup.label = '已配对跨机节点（经 Saber 跨机下发）';
            for (const nd of remotePeers) {
              const tier = nd.trust_tier === 'owner_self' ? '自有全权' : '外部受控';
              remGroup.append(new Option(`${nd.display_name || nd.node_id} · ${tier}`, `node:${nd.node_id}`));
            }
            groups.push(remGroup);
          }
          spawnTarget.replaceChildren(...groups);
          if (prev && [...spawnTarget.options].some(o => o.value === prev)) spawnTarget.value = prev;
        }
      }
      spawnGoal?.focus();
      spawnGoal?.scrollIntoView({behavior: 'smooth', block: 'center'});
      statusLine('rt-state', `已将 #${turn.seq} 发言预填到转派执行单，选择本机成员或跨机节点即可派发。`);
      return;
    }
    if (typeof window.avalonV35Runtime?.openQuickCrossDispatch === 'function') {
      window.avalonV35Runtime.openQuickCrossDispatch({
        goal: goalText,
        sourceLabel: `圆桌 #${turn.seq} · ${name(turn.actor)}`,
      });
    }
  }

  function renderRtFleetDock(rt) {
    const dock = panelNode('rt-fleet-dock');
    if (!dock) return;
    if (!rt) {
      dock.hidden = true;
      dock.replaceChildren();
      return;
    }
    const chips = [];
    const running = Boolean(rt.executor_status?.running);
    const activeAis = (rt.participants || []).filter(p => !isHumanSeat(p) && isActiveSeat(p));
    if (running) {
      const targetActors = Array.isArray(rt.executor_status?.target_actors) && rt.executor_status.target_actors.length
        ? rt.executor_status.target_actors
        : activeAis.slice(0, 4).map(a => a.actor);
      for (const aid of targetActors) {
        const btn = make('button', '', 'v35-fleet-chip is-running');
        btn.type = 'button';
        btn.append(make('span', '', 'v35-fleet-dot'), make('span', `${name(aid)} · 研讨中`));
        btn.addEventListener('click', () => {
          panelNode('rt-turns')?.scrollIntoView({behavior: 'smooth', block: 'end'});
        });
        chips.push(btn);
      }
    }
    const pendingDrafts = (rt.turns || []).filter(t => t.approval_state === 'pending_principal');
    for (const d of pendingDrafts.slice(0, 3)) {
      const btn = make('button', '', 'v35-fleet-chip is-pending');
      btn.type = 'button';
      btn.append(make('span', '', 'v35-fleet-dot'), make('span', `${name(d.actor)} · 待放行草稿`));
      btn.addEventListener('click', () => {
        panelNode('rt-pending-drafts')?.scrollIntoView({behavior: 'smooth', block: 'center'});
      });
      chips.push(btn);
    }
    const rev = Number(rt.conclusion_revision || 0);
    if (rev > 0 && rt.status !== 'converged' && rt.status !== 'closed') {
      const btn = make('button', '', 'v35-fleet-chip is-pending');
      btn.type = 'button';
      btn.append(make('span', '', 'v35-fleet-dot'), make('span', `第 ${rev} 版结论 · 待签收`));
      btn.addEventListener('click', () => {
        panelNode('rt-signoff-box')?.scrollIntoView({behavior: 'smooth', block: 'center'});
      });
      chips.push(btn);
    }

    if (!chips.length) {
      dock.hidden = true;
      dock.replaceChildren();
      return;
    }
    dock.hidden = false;
    const fleetLabel = typeof window !== 'undefined' && window.avalonI18n?.t
      ? window.avalonI18n.t('fleet.heading', '活跃编队')
      : '活跃编队';
    dock.replaceChildren(make('span', fleetLabel, 'v35-fleet-heading'), ...chips);
  }

  function panelNode(id) {
    return document.getElementById(id);
  }

  function make(tag, text = '', cls = '') {
    const node = document.createElement(tag);
    if (text !== undefined && text !== null && text !== '') node.textContent = text;
    if (cls) node.className = cls;
    return node;
  }

  function formatBytes(rawBytes) {
    const n = Math.max(0, Number(rawBytes || 0));
    if (n < 1024) return `${n} B`;
    if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KiB`;
    return `${(n / (1024 * 1024)).toFixed(2)} MiB`;
  }

  function byteLengthUtf8(str) {
    const text = String(str || '');
    if (utf8Encoder) return utf8Encoder.encode(text).length;
    return text.length;
  }

  function isRoundtableOnly() {
    return Boolean(me?.features?.roundtable_only || me?.is_collaborator);
  }

  function canUseHandoffsFeature() {
    return Boolean(me) && !isRoundtableOnly() && me.features?.structured_handoffs !== false;
  }

  function canUseProjectMemoryFeature() {
    return Boolean(me) && !isRoundtableOnly() && me.features?.project_memory !== false;
  }

  function canCreateRoundtable() {
    return Boolean(me && !isRoundtableOnly() && (me.is_owner || me.is_coordinator || (me.scopes || []).length > 0));
  }

  function agentOptions() {
    return (me?.members || []).filter(m => m && m.role === 'agent');
  }

  function humanCollaboratorOptions() {
    return (me?.members || []).filter(m => m && m.role === 'user' && m.id !== me?.id);
  }

  function isHumanSeat(p) {
    if (!p) return false;
    return p.actor_kind === 'human' || p.role === 'moderator' || p.role === 'human';
  }

  function isActiveSeat(p) {
    return Boolean(p) && (p.status || 'active') === 'active';
  }

  function mySeatIn(rt) {
    if (!rt || !me?.id) return null;
    return (rt.participants || []).find(p => p.actor === me.id && isActiveSeat(p)) || null;
  }

  function isModeratorOf(rt) {
    if (!rt || !me?.id) return false;
    if (rt.moderator === me.id || me.is_owner) return true;
    const seat = mySeatIn(rt);
    return Boolean(seat && seat.role === 'moderator');
  }

  function isActiveHumanOf(rt) {
    if (!rt || !me?.id) return false;
    const seat = mySeatIn(rt);
    if (seat && isHumanSeat(seat)) return true;
    return Boolean(me.is_owner && rt.moderator === me.id);
  }

  function canCommandAiIn(rt) {
    if (!rt || !me?.id) return false;
    if (isModeratorOf(rt)) return true;
    const seat = mySeatIn(rt);
    return Boolean(seat && isHumanSeat(seat) && seat.can_command_ai);
  }

  function stancePill(stance) {
    const key = String(stance || 'analysis').toLowerCase();
    const label = STANCE_LABELS[key] || stance || '发言';
    return make('span', label, 'pill rt-stance stance-' + (Object.hasOwn(STANCE_LABELS, key) ? key : 'other'));
  }

  function rtStatusPill(status) {
    const key = String(status || 'open').toLowerCase();
    return make('span', STATUS_LABELS[key] || status, 'pill rt-status rt-status-' + (Object.hasOwn(STATUS_LABELS, key) ? key : 'other'));
  }

  function seatRolePill(seatRole) {
    if (!seatRole || seatRole === 'participant' || seatRole === 'moderator') return null;
    const label = SEAT_ROLE_LABELS[seatRole] || seatRole;
    return make('span', label, 'pill rt-seat-role-pill role-' + seatRole);
  }

  function signoffDecisionPill(decision) {
    const key = String(decision || 'pending').toLowerCase();
    const label = SIGNOFF_DECISION_LABELS[key] || decision || '待签收';
    return make('span', label, 'pill rt-signoff-pill is-' + (Object.hasOwn(SIGNOFF_DECISION_LABELS, key) ? key : 'pending'));
  }

  function parseProjectBindingsInput(raw) {
    if (!raw || !raw.trim()) return [];
    const tokens = raw.split(/[,，\n]+/).map(s => s.trim()).filter(Boolean).slice(0, 4);
    return tokens.map(tok => {
      const [aliasPart, branchPart] = tok.split('@').map(s => s.trim());
      if (branchPart) return {alias: aliasPart, branch: branchPart};
      return {alias: aliasPart};
    }).filter(b => b.alias);
  }

  function syncFeatureTabs() {
    const tabBar = panelNode('rt-tabs');
    const allowHandoffs = canUseHandoffsFeature();
    const allowMemory = canUseProjectMemoryFeature();
    if (tabBar) {
      const hBtn = tabBar.querySelector('button[data-tab="handoffs"]');
      const mBtn = tabBar.querySelector('button[data-tab="memory"]');
      if (hBtn) hBtn.hidden = !allowHandoffs;
      if (mBtn) mBtn.hidden = !allowMemory;
    }
    if ((activeTab === 'handoffs' && !allowHandoffs) || (activeTab === 'memory' && !allowMemory)) {
      activeTab = 'list';
    }
    const createBtn = panelNode('rt-open-create');
    if (createBtn) createBtn.hidden = !canCreateRoundtable();
  }

  function setActiveTab(tab) {
    syncFeatureTabs();
    const allowed = ['list'];
    if (canUseHandoffsFeature()) allowed.push('handoffs');
    if (canUseProjectMemoryFeature()) allowed.push('memory');
    activeTab = allowed.includes(tab) ? tab : 'list';
    const tabBar = panelNode('rt-tabs');
    if (tabBar) {
      for (const b of tabBar.querySelectorAll('button[data-tab]')) {
        const sel = b.dataset.tab === activeTab;
        b.setAttribute('aria-selected', String(sel));
        b.removeAttribute('aria-pressed');
        b.tabIndex = sel ? 0 : -1;
      }
    }
    const map = {
      list: 'rt-panel-list',
      handoffs: 'rt-panel-handoffs',
      memory: 'rt-panel-memory',
    };
    for (const [k, id] of Object.entries(map)) {
      const p = panelNode(id);
      if (p) p.hidden = k !== activeTab;
    }
    renderSidebarRoundtables(cachedRts);
  }

  function updateTabCounts() {
    const tabBar = panelNode('rt-tabs');
    if (!tabBar) return;
    const labels = {
      list: '当前圆桌',
      handoffs: cachedHandoffs.length ? `交接单 ${cachedHandoffs.length}` : '交接单',
      memory: cachedMemoryCount ? `项目库 ${cachedMemoryCount}` : '项目库',
    };
    for (const b of tabBar.querySelectorAll('button[data-tab]')) {
      const k = b.dataset.tab;
      if (labels[k]) b.textContent = labels[k];
    }
  }

  function setCreateVisibility(vis) {
    const normalized = vis === 'multi_human' ? 'multi_human' : 'owner_only';
    const hiddenInput = panelNode('rt-visibility');
    if (hiddenInput) hiddenInput.value = normalized;
    const seg = panelNode('rt-visibility-seg');
    if (seg) {
      for (const btn of seg.querySelectorAll('button[data-rt-vis]')) {
        btn.setAttribute('aria-pressed', String(btn.dataset.rtVis === normalized));
      }
    }
    const multiOpts = panelNode('rt-multi-human-opts');
    if (multiOpts) multiOpts.hidden = normalized !== 'multi_human';
    const partLabel = panelNode('rt-participants-label');
    if (partLabel) {
      partLabel.textContent = normalized === 'multi_human'
        ? '参与 AI 席位（0–32 位，可纯人类建室后再接入 BYOA Agent）'
        : '参与 AI 席位（1–32 位）';
    }
    const memCb = panelNode('rt-share-memory');
    const gitCb = panelNode('rt-share-git');
    if (normalized === 'multi_human') {
      if (memCb) memCb.checked = false;
      if (gitCb) gitCb.checked = false;
    }
  }

  function openCreateDialog() {
    if (!canCreateRoundtable()) {
      notice('当前协作者身份仅可参与受邀圆桌，无法在宿主机个人 Hub 新建房间。');
      return;
    }
    renderCreateOptions();
    setCreateVisibility('owner_only');
    statusLine('rt-create-feedback');
    const dlg = panelNode('rt-create-dialog');
    if (dlg && !dlg.open) dlg.showModal();
    panelNode('rt-topic')?.focus();
  }

  function openRedeemDialog() {
    statusLine('rt-redeem-feedback');
    const input = panelNode('rt-redeem-code');
    if (input) input.value = '';
    const dlg = panelNode('rt-redeem-dialog');
    if (dlg && !dlg.open) dlg.showModal();
    input?.focus();
  }

  function openAccountDialog(tab = 'collab') {
    if (!me?.is_owner) return;
    statusLine('rt-account-feedback');
    const secretBox = panelNode('rt-account-secret');
    if (secretBox) secretBox.hidden = true;
    lastAccountSecret = '';
    setAccountDialogTab(tab);
    populateByoaPrincipals();
    const dlg = panelNode('rt-account-dialog');
    if (dlg && !dlg.open) dlg.showModal();
  }

  function setAccountDialogTab(tab) {
    const normalized = tab === 'byoa' ? 'byoa' : 'collab';
    const bar = panelNode('rt-account-tabs');
    if (bar) {
      for (const b of bar.querySelectorAll('button[data-acct-tab]')) {
        const sel = b.dataset.acctTab === normalized;
        b.setAttribute('aria-selected', String(sel));
        b.removeAttribute('aria-pressed');
        b.tabIndex = sel ? 0 : -1;
      }
    }
    const collabForm = panelNode('rt-collab-form');
    const byoaForm = panelNode('rt-byoa-form');
    if (collabForm) collabForm.hidden = normalized !== 'collab';
    if (byoaForm) byoaForm.hidden = normalized !== 'byoa';
  }

  function populateByoaPrincipals() {
    const sel = panelNode('rt-byoa-principal');
    if (!sel) return;
    const prev = sel.value;
    const humans = humanCollaboratorOptions();
    const fromRoom = (selectedRtObj?.participants || [])
      .filter(p => isHumanSeat(p) && isActiveSeat(p) && p.actor !== me?.id)
      .map(p => ({id: p.actor, name: name(p.actor)}));
    const map = new Map();
    for (const h of [...humans, ...fromRoom]) {
      if (h?.id && !map.has(h.id)) map.set(h.id, h);
    }
    const all = [...map.values()];
    if (!all.length) {
      sel.replaceChildren(new Option('请先创建人类协作者账号', ''));
    } else {
      sel.replaceChildren(...all.map(h => new Option(`${h.name || h.id} (${h.id})`, h.id)));
      if (prev && all.some(h => h.id === prev)) sel.value = prev;
    }
  }

  function openRemoveDialog(participant) {
    if (!selectedRt || !participant) return;
    removeTarget = participant;
    const desc = panelNode('rt-remove-desc');
    const warn = panelNode('rt-remove-cascade-warn');
    const isHuman = isHumanSeat(participant);
    if (desc) {
      desc.textContent = `确认将「${name(participant.actor)}」(${participant.actor}) 移出当前圆桌？`;
    }
    if (warn) warn.hidden = !isHuman;
    const exCb = panelNode('rt-remove-exclude');
    const redCb = panelNode('rt-remove-redact');
    const wcCb = panelNode('rt-remove-withdraw-cards');
    if (exCb) exCb.checked = false;
    if (redCb) redCb.checked = false;
    if (wcCb) wcCb.checked = false;
    statusLine('rt-remove-feedback');
    const dlg = panelNode('rt-remove-dialog');
    if (dlg && !dlg.open) dlg.showModal();
  }

  function renderCreateOptions() {
    const box = panelNode('rt-participants');
    if (box) {
      const prevChecked = new Set([...box.querySelectorAll('input[type="checkbox"]:checked')].map(i => i.value));
      const prevRoles = new Map();
      for (const row of box.querySelectorAll('.rt-seat-picker')) {
        const cb = row.querySelector('input[type="checkbox"]');
        const sel = row.querySelector('select');
        if (cb && sel) prevRoles.set(cb.value, sel.value);
      }

      const agents = agentOptions();
      if (!agents.length) {
        box.replaceChildren(make('p', '当前工作区还没有可邀请的 AI 成员。', 'muted'));
      } else {
        const defaultOrder = ['architect', 'engineer', 'reviewer', 'security', 'researcher', 'domain'];
        box.replaceChildren(...agents.map((agent, idx) => {
          const row = make('div', '', 'rt-seat-picker');
          const label = make('label', '', 'rt-chip');
          const input = document.createElement('input');
          input.type = 'checkbox';
          input.value = agent.id;
          input.checked = prevChecked.has(agent.id);
          label.append(input);
          if (typeof avatar === 'function') {
            const av = avatar(agent.id);
            av.classList.add('small');
            label.append(av);
          }
          label.append(make('span', agent.name || agent.id, 'rt-chip-name'));
          label.append(make('small', agent.principal_actor ? `BYOA · ${agent.id}` : agent.id, 'rt-chip-id'));

          const roleSelect = document.createElement('select');
          roleSelect.className = 'rt-role-select';
          roleSelect.setAttribute('aria-label', `${agent.name || agent.id} 席位角色`);
          for (const opt of SEAT_ROLE_OPTIONS) {
            roleSelect.append(new Option(opt.label, opt.value));
          }
          roleSelect.value = prevRoles.get(agent.id) || defaultOrder[idx % defaultOrder.length] || 'participant';

          row.append(label, roleSelect);
          return row;
        }));
      }
    }

    const humanBox = panelNode('rt-create-humans');
    if (humanBox) {
      const prevHumans = new Set([...humanBox.querySelectorAll('input[type="checkbox"]:checked')].map(i => i.value));
      const humans = humanCollaboratorOptions();
      if (!humans.length) {
        humanBox.replaceChildren(make('p', '尚未创建人类协作者，可先建室再生成 16 位邀请码或快捷创建协作者账号。', 'muted'));
      } else {
        humanBox.replaceChildren(...humans.map(h => {
          const chip = make('label', '', 'rt-chip');
          const cb = document.createElement('input');
          cb.type = 'checkbox';
          cb.value = h.id;
          cb.checked = prevHumans.has(h.id);
          chip.append(cb);
          if (typeof avatar === 'function') {
            const av = avatar(h.id);
            av.classList.add('small');
            chip.append(av);
          }
          chip.append(make('span', h.name || h.id), make('small', h.id, 'rt-chip-id'));
          return chip;
        }));
      }
    }

    const invSeatSel = panelNode('rt-inv-seat-role');
    if (invSeatSel && !invSeatSel.options.length) {
      for (const opt of SEAT_ROLE_OPTIONS) {
        invSeatSel.append(new Option(opt.label, opt.value));
      }
    }

    const spawnSelect = panelNode('rt-spawn-target');
    if (spawnSelect) {
      const agents = agentOptions();
      const prev = spawnSelect.value;
      spawnSelect.replaceChildren(...agents.map(a => new Option((a.name || a.id) + ' (' + a.id + ')', a.id)));
      if (prev && agents.some(a => a.id === prev)) spawnSelect.value = prev;
    }
  }

  function selectRoundtable(id) {
    if (!id) return;
    selectedRt = id;
    lastProposal = null;
    setActiveTab('list');
    const rtView = panelNode('roundtable-view');
    const needSwitch = rtView ? rtView.hidden : false;
    if (needSwitch && typeof window.avalonSetView === 'function') {
      window.avalonSetView('roundtable', false);
    }
    renderSidebarRoundtables(cachedRts);
    renderRoundtableList(cachedRts);
    loadDetail(id);
  }

  function renderSidebarRoundtables(list = cachedRts) {
    const host = panelNode('nav-rt-list');
    const badge = panelNode('nav-rt-count');
    if (badge) {
      badge.textContent = list.length ? String(list.length) : '';
      badge.hidden = !list.length;
    }
    if (!host) return;
    if (!list.length) {
      const emptyMsg = canCreateRoundtable() ? '暂无圆桌，点击右上 ＋ 发起' : '暂无受邀圆桌，可使用邀请码加入';
      host.replaceChildren(make('p', emptyMsg, 'nav-sub-empty'));
      return;
    }
    const rtView = panelNode('roundtable-view');
    const inRtView = rtView ? !rtView.hidden : false;
    host.replaceChildren(...list.map(rt => {
      const active = inRtView && activeTab === 'list' && rt.id === selectedRt;
      const btn = make('button', '', 'nav-rt-item' + (active ? ' active' : ''));
      btn.type = 'button';
      btn.setAttribute('aria-current', String(active));
      const statusLabel = STATUS_LABELS[rt.status] || rt.status || '讨论中';
      const visPrefix = rt.visibility === 'multi_human' ? '多人 · ' : '';
      btn.title = `${rt.topic} · ${visPrefix}第 ${rt.round_number}/${rt.max_rounds || 4} 轮 · ${statusLabel}`;

      const dotClass = rt.status === 'open' ? 'is-open' : rt.status === 'paused' ? 'is-paused' : 'is-closed';
      const dot = make('i', '', 'nav-rt-dot ' + dotClass);
      dot.setAttribute('aria-hidden', 'true');

      const copy = make('span', '', 'nav-rt-copy');
      copy.append(
        make('span', rt.topic, 'nav-rt-title'),
        make('small', `${visPrefix}第 ${rt.round_number}/${rt.max_rounds || 4} 轮 · ${statusLabel}`),
      );

      btn.append(dot, copy);
      btn.addEventListener('click', () => selectRoundtable(rt.id));
      return btn;
    }));
  }

  function renderRoundtableList(list) {
    cachedRts = list;
    renderSidebarRoundtables(list);
    const host = panelNode('rt-list');
    const countNode = panelNode('rt-count-badge');
    if (countNode) {
      const openCount = list.filter(rt => rt.status === 'open' || rt.status === 'paused').length;
      countNode.textContent = `${openCount} 进行中 / ${list.length}`;
    }
    updateTabCounts();
    if (!host) return;
    if (!list.length) {
      host.hidden = false;
      const empty = make('div', '', 'rt-empty-box');
      if (canCreateRoundtable()) {
        empty.append(make('p', '暂无圆桌。发起一个单人圆桌或多人多 Agent 协同室。', 'muted'));
        const row = make('div', '', 'rt-empty-actions');
        const btn = make('button', '＋ 发起圆桌', 'primary');
        btn.type = 'button';
        btn.addEventListener('click', openCreateDialog);
        const redeemBtn = make('button', '输入邀请码加入', 'quiet');
        redeemBtn.type = 'button';
        redeemBtn.addEventListener('click', openRedeemDialog);
        row.append(btn, redeemBtn);
        empty.append(row);
      } else {
        empty.append(make('p', '你当前尚未加入任何多人圆桌。输入主持人提供的 16 位邀请码即可加入。', 'muted'));
        const redeemBtn = make('button', '输入 16 位邀请码加入', 'primary');
        redeemBtn.type = 'button';
        redeemBtn.addEventListener('click', openRedeemDialog);
        empty.append(redeemBtn);
      }
      host.replaceChildren(empty);
      const detail = panelNode('rt-detail');
      if (detail) detail.hidden = true;
      return;
    }
    host.hidden = true;
    host.replaceChildren();
  }

  function renderPendingDrafts(rt) {
    const host = panelNode('rt-pending-drafts');
    if (!host) return;
    const isMod = isModeratorOf(rt);
    const pending = (rt?.turns || []).filter(t => {
      if (t.approval_state !== 'pending_principal') return false;
      return t.on_behalf_of === me?.id || t.actor === me?.id;
    });
    if (!pending.length) {
      host.hidden = true;
      host.replaceChildren();
      return;
    }
    host.hidden = false;
    const header = make('div', '', 'rt-draft-banner-head');
    header.append(
      make('strong', `待所属人放行的 BYOA 草稿 (${pending.length})`),
      make('span', '草稿态仅归属人与该 Agent 可见，未广播至讨论室', 'rt-mono-note'),
    );
    const list = make('div', '', 'rt-draft-list');
    for (const t of pending) {
      const entry = make('article', '', 'rt-draft-entry');
      const head = make('div', '', 'rt-turn-head');
      const author = make('div', '', 'rt-turn-author');
      if (typeof avatar === 'function') {
        const av = avatar(t.actor);
        av.classList.add('small');
        author.append(av);
      }
      author.append(
        make('strong', name(t.actor)),
        make('span', `BYOA · 归属 ${name(t.on_behalf_of || '未知')}`, 'pill rt-byoa-pill'),
        stancePill(t.stance),
        make('span', '待放行', 'pill rt-status-paused'),
      );
      head.append(author, make('span', time(t.created_at), 'rt-turn-time'));

      const body = make('div', '', 'rt-turn-body md-body');
      if (window.AvalonMarkdown?.render) window.AvalonMarkdown.render(t.text || '', body);
      else body.textContent = t.text || '';

      const actions = make('div', '', 'rt-draft-actions');
      const canDecide = isMod || t.on_behalf_of === me?.id;
      if (canDecide) {
        const rejectBtn = make('button', '撤回草稿', 'danger-outline');
        rejectBtn.type = 'button';
        rejectBtn.addEventListener('click', async () => {
          rejectBtn.disabled = true;
          try {
            await api(`/roundtables/${encodeURIComponent(rt.id)}/turns/${encodeURIComponent(t.id)}/reject`, {});
            statusLine('rt-state', '已撤回该 BYOA 草稿。');
            await loadDetail(rt.id);
          } catch (err) {
            statusLine('rt-state', err.message || '撤回草稿失败', true);
            rejectBtn.disabled = false;
          }
        });

        const approveBtn = make('button', '放行进群', 'primary');
        approveBtn.type = 'button';
        approveBtn.addEventListener('click', async () => {
          approveBtn.disabled = true;
          try {
            await api(`/roundtables/${encodeURIComponent(rt.id)}/turns/${encodeURIComponent(t.id)}/approve`, {});
            statusLine('rt-state', '已放行该 BYOA 发言并广播给全员。');
            await loadDetail(rt.id);
          } catch (err) {
            statusLine('rt-state', err.message || '放行草稿失败', true);
            approveBtn.disabled = false;
          }
        });
        actions.append(rejectBtn, approveBtn);
      }

      entry.append(head, body, actions);
      list.append(entry);
    }
    host.replaceChildren(header, list);
  }

  function renderSignoffMatrix(rt) {
    const host = panelNode('rt-signoff-box');
    if (!host) return;
    const rev = Number(rt?.conclusion_revision || 0);
    const draft = rt?.draft_conclusion || null;
    if (rev <= 0 || !draft) {
      lastSignoffSig = '';
      host.hidden = true;
      host.replaceChildren();
      return;
    }
    const isFinalized = rt.status === 'converged' || rt.status === 'closed';
    host.hidden = false;

    const allSignoffs = Array.isArray(rt.signoffs) ? rt.signoffs : [];
    const currentSignoffs = allSignoffs.filter(s => Number(s.conclusion_revision ?? rev) === rev);
    const signoffByActor = new Map(currentSignoffs.map(s => [s.actor, s]));
    const activeHumans = (rt.participants || []).filter(p => isHumanSeat(p) && isActiveSeat(p));

    const signoffSig = JSON.stringify({
      id: rt.id,
      rev,
      status: rt.status,
      policy: rt.signoff_policy,
      decision: draft.decision || '',
      consensus: draft.consensus || [],
      dissents: draft.dissents || [],
      rows: activeHumans.map(h => {
        const r = signoffByActor.get(h.actor);
        return [h.actor, h.role, r?.decision || 'pending', r?.dissent_text || '', r?.signed_at || ''];
      }),
    });
    const existingInput = panelNode('rt-signoff-dissent');
    const draftKey = `${rt.id}:${rev}`;
    if (signoffSig === lastSignoffSig && host.childElementCount > 0) {
      return;
    }
    const wasFocused = Boolean(existingInput && document.activeElement === existingInput);
    const prevSelStart = wasFocused ? existingInput.selectionStart : null;
    const prevSelEnd = wasFocused ? existingInput.selectionEnd : null;
    if (existingInput) {
      signoffDissentDrafts.set(draftKey, existingInput.value);
    }
    lastSignoffSig = signoffSig;

    let signedCount = 0;
    let reservedCount = 0;
    let objectedCount = 0;
    let staleCount = 0;
    let pendingCount = 0;
    const rowsData = activeHumans.map(h => {
      const rec = signoffByActor.get(h.actor) || {actor: h.actor, decision: 'pending', dissent_text: '', reserved_points: []};
      const dec = rec.decision || 'pending';
      if (dec === 'signed') signedCount++;
      else if (dec === 'reserved') reservedCount++;
      else if (dec === 'objected') objectedCount++;
      else if (dec === 'stale') staleCount++;
      else pendingCount++;
      return {seat: h, rec, dec};
    });

    const head = make('div', '', 'rt-signoff-head');
    const titleGroup = make('div', '', 'rt-signoff-title-group');
    titleGroup.append(
      make('h3', isFinalized ? `多方签收归档 · 第 ${rev} 版` : `待多方签收 · 第 ${rev} 版`),
      make('span', SIGNOFF_POLICY_LABELS[rt.signoff_policy] || rt.signoff_policy || '全员签收闭环', 'pill rt-meta-pill'),
    );
    const tally = make(
      'span',
      `赞同 ${signedCount} · 保留 ${reservedCount} · 反对 ${objectedCount} · 待签/过期 ${pendingCount + staleCount}`,
      'pill rt-mod-badge',
    );
    head.append(titleGroup, tally);

    const decisionText = make('p', draft.decision || '', 'rt-conclusion-decision');

    const split = make('div', '', 'rt-conclusion-split');
    const consCol = make('div', '', 'rt-conclusion-col is-consensus');
    consCol.append(make('strong', '共识要点'));
    if (Array.isArray(draft.consensus) && draft.consensus.length) {
      const ul = make('ul');
      for (const c of draft.consensus) ul.append(make('li', c));
      consCol.append(ul);
    } else {
      consCol.append(make('p', '无额外共识条目', 'muted'));
    }

    const dissCol = make('div', '', 'rt-conclusion-col is-dissent');
    dissCol.append(make('strong', '保留分歧与各方异议'));
    const combinedDissents = [];
    if (Array.isArray(draft.dissents)) {
      for (const d of draft.dissents) {
        if (typeof d === 'string' && d.trim()) combinedDissents.push(d.trim());
        else if (d && d.point) combinedDissents.push(`${d.actor ? name(d.actor) + '：' : ''}${d.point}`);
      }
    }
    for (const r of rowsData) {
      const dText = (r.rec.dissent_text || '').trim();
      if (dText) combinedDissents.push(`${name(r.seat.actor)}（${SIGNOFF_DECISION_LABELS[r.dec] || r.dec}）：${dText}`);
      if (Array.isArray(r.rec.reserved_points)) {
        for (const pt of r.rec.reserved_points) {
          if (pt && String(pt).trim()) combinedDissents.push(`${name(r.seat.actor)} 保留点：${String(pt).trim()}`);
        }
      }
    }
    if (combinedDissents.length) {
      const ul = make('ul');
      for (const line of combinedDissents) ul.append(make('li', line));
      dissCol.append(ul);
    } else {
      dissCol.append(make('p', '暂无保留分歧', 'muted'));
    }
    split.append(consCol, dissCol);

    const matrix = make('div', '', 'rt-signoff-matrix');
    for (const {seat, rec, dec} of rowsData) {
      const row = make('div', '', 'rt-signoff-row');
      const who = make('div', '', 'rt-signoff-who');
      if (typeof avatar === 'function') {
        const av = avatar(seat.actor);
        av.classList.add('small');
        who.append(av);
      }
      who.append(
        make('strong', name(seat.actor)),
        make('span', seat.role === 'moderator' ? '主持人' : '协作者', 'pill rt-meta-pill'),
      );
      const stateBox = make('div', '', 'rt-signoff-state');
      stateBox.append(signoffDecisionPill(dec));
      if (rec.dissent_text) stateBox.append(make('span', rec.dissent_text, 'rt-signoff-note'));
      if (rec.signed_at) stateBox.append(make('span', time(rec.signed_at), 'rt-turn-time'));
      row.append(who, stateBox);
      matrix.append(row);
    }

    const parts = [head, decisionText, split, matrix];

    const myActiveHuman = isActiveHumanOf(rt);
    const isMod = isModeratorOf(rt);
    if (!isFinalized && myActiveHuman) {
      const myRec = signoffByActor.get(me.id);
      if (myRec?.decision === 'stale') {
        parts.push(make('p', '草案发布后讨论室出现新的实质发言或修订，你此前的签收已自动过期，请审阅后重新表决。', 'rt-stale-notice'));
      }
      const voteBar = make('div', '', 'rt-signoff-vote');
      const dissentInput = document.createElement('input');
      dissentInput.id = 'rt-signoff-dissent';
      dissentInput.maxLength = 1000;
      dissentInput.placeholder = '选择「保留异议」或「反对阻塞」时须填写具体异议/保留理由…';
      const savedDraft = signoffDissentDrafts.has(draftKey)
        ? signoffDissentDrafts.get(draftKey)
        : (myRec?.dissent_text || '');
      if (savedDraft) dissentInput.value = savedDraft;
      dissentInput.addEventListener('input', () => {
        signoffDissentDrafts.set(draftKey, dissentInput.value);
      });

      const btnRow = make('div', '', 'rt-signoff-actions');
      const submitVote = async decision => {
        const dissentText = dissentInput.value.trim();
        if ((decision === 'reserved' || decision === 'objected') && !dissentText) {
          statusLine('rt-state', '提交「保留异议」或「反对阻塞」时必须填写理由或保留点。', true);
          dissentInput.focus();
          return;
        }
        const payload = {decision};
        if (dissentText) {
          payload.dissent_text = dissentText;
          if (decision === 'reserved') payload.reserved_points = [dissentText];
        }
        try {
          await api(`/roundtables/${encodeURIComponent(rt.id)}/signoff`, payload);
          signoffDissentDrafts.delete(draftKey);
          lastSignoffSig = '';
          statusLine('rt-state', `已提交第 ${rev} 版签收表决：${SIGNOFF_DECISION_LABELS[decision]}。`);
          await window.avalonRoundtable.refresh(generation);
        } catch (err) {
          statusLine('rt-state', err.message || '提交签收表决失败', true);
        }
      };

      const signBtn = make('button', '赞同签收', 'primary');
      signBtn.type = 'button';
      signBtn.addEventListener('click', () => submitVote('signed'));

      const reserveBtn = make('button', '保留异议签收', '');
      reserveBtn.type = 'button';
      reserveBtn.addEventListener('click', () => submitVote('reserved'));

      const objectBtn = make('button', '反对阻塞', 'danger-outline');
      objectBtn.type = 'button';
      objectBtn.addEventListener('click', () => submitVote('objected'));

      btnRow.append(signBtn, reserveBtn, objectBtn);

      if (isMod) {
        const finBtn = make('button', '定稿锁定收敛', 'primary rt-finalize-btn');
        finBtn.type = 'button';
        const blockedByAll = rt.signoff_policy !== 'moderator_final' && (objectedCount > 0 || pendingCount > 0 || staleCount > 0);
        if (blockedByAll) finBtn.title = '当前策略要求所有在席人类完成赞同或保留异议签收且无反对/过期';
        finBtn.addEventListener('click', async () => {
          finBtn.disabled = true;
          try {
            await api(`/roundtables/${encodeURIComponent(rt.id)}/finalize`, {});
            statusLine('rt-state', `已定稿锁定第 ${rev} 版圆桌结论。`);
            await window.avalonRoundtable.refresh(generation);
          } catch (err) {
            statusLine('rt-state', err.message || '定稿锁定失败', true);
            finBtn.disabled = false;
          }
        });
        btnRow.append(finBtn);
      }

      voteBar.append(dissentInput, btnRow);
      parts.push(voteBar);
    }

    host.replaceChildren(...parts);
    if (wasFocused) {
      const nextInput = panelNode('rt-signoff-dissent');
      if (nextInput) {
        nextInput.focus();
        if (typeof prevSelStart === 'number' && typeof prevSelEnd === 'number' && typeof nextInput.setSelectionRange === 'function') {
          try { nextInput.setSelectionRange(prevSelStart, prevSelEnd); } catch { /* ignore */ }
        }
      }
    }
  }

  function renderMembersPanel(rt) {
    const host = panelNode('rt-seats-container');
    const summary = panelNode('rt-members-summary');
    const ownerTools = panelNode('rt-members-owner-tools');
    if (!host) return;

    const allParts = Array.isArray(rt?.participants) ? rt.participants : [];
    const humans = allParts.filter(isHumanSeat);
    const ais = allParts.filter(p => !isHumanSeat(p));
    const activeHumans = humans.filter(isActiveSeat);
    const activeAis = ais.filter(isActiveSeat);

    if (summary) {
      summary.textContent = `成员、BYOA 归属与邀请（人类 ${activeHumans.length} · AI ${activeAis.length}）`;
    }

    const isMod = isModeratorOf(rt);
    const closed = rt?.status === 'converged' || rt?.status === 'closed';
    if (ownerTools) ownerTools.hidden = !isMod || closed;
    const openCollabBtn = panelNode('rt-open-collab-create');
    const openByoaBtn = panelNode('rt-open-byoa-create');
    if (openCollabBtn) openCollabBtn.hidden = !me?.is_owner;
    if (openByoaBtn) openByoaBtn.hidden = !me?.is_owner;

    const buildGroup = (title, seats, kind) => {
      const sec = make('div', '', 'rt-seat-group');
      sec.append(make('div', title, 'rt-seat-group-title'));
      if (!seats.length) {
        sec.append(make('p', kind === 'human' ? '暂无人类成员' : '暂无 AI 席位', 'muted'));
        return sec;
      }
      const ordered = seats.slice().sort((a, b) => Number(isActiveSeat(b)) - Number(isActiveSeat(a)));
      for (const p of ordered) {
        const active = isActiveSeat(p);
        const row = make('div', '', 'rt-seat-row' + (active ? '' : ' is-removed'));
        const info = make('div', '', 'rt-seat-info');
        if (typeof avatar === 'function') {
          const av = avatar(p.actor);
          av.classList.add('small');
          info.append(av);
        }
        const meta = make('div', '', 'rt-seat-meta');
        const line1 = make('div', '', 'rt-seat-name-line');
        line1.append(make('strong', name(p.actor)), make('code', p.actor, 'rt-chip-id'));
        if (kind === 'human') {
          line1.append(make('span', p.role === 'moderator' ? '主持人' : '协作者', 'pill ' + (p.role === 'moderator' ? 'rt-mod-badge' : 'rt-human-pill')));
        } else {
          const roleBadge = seatRolePill(p.seat_role);
          if (roleBadge) line1.append(roleBadge);
          if (p.agent_mode === 'byoa_mcp' || p.principal_actor) {
            line1.append(make('span', `BYOA · 归属 ${name(p.principal_actor || '协作者')}`, 'pill rt-byoa-pill'));
          } else {
            line1.append(make('span', '宿主公共池', 'pill rt-meta-pill'));
          }
        }
        line1.append(make('span', active ? '在席' : '已退席', 'pill ' + (active ? 'status-active' : 'rt-status-closed')));
        meta.append(line1);

        const subParts = [];
        if (p.invited_by) subParts.push(`由 ${name(p.invited_by)} 邀请`);
        if (!active && p.revoked_at) subParts.push(`撤销于 ${time(p.revoked_at)}`);
        if (kind === 'human' && p.can_command_ai && p.role !== 'moderator') subParts.push('已授权指挥 AI');
        if (kind === 'ai' && (p.agent_mode === 'byoa_mcp' || p.principal_actor)) {
          subParts.push(p.speak_policy === 'human_gated' ? '门禁：所属人预览放行' : '门禁：默认直发');
        }
        if (subParts.length) meta.append(make('small', subParts.join(' · '), 'muted'));
        info.append(meta);

        const actions = make('div', '', 'rt-seat-actions');
        if (active && !closed) {
          if (kind === 'human' && isMod && p.role !== 'moderator' && p.actor !== rt.moderator) {
            const cmdToggle = make('button', p.can_command_ai ? '收回指挥权' : '授权指挥 AI', 'quiet');
            cmdToggle.type = 'button';
            cmdToggle.addEventListener('click', async () => {
              cmdToggle.disabled = true;
              try {
                await api(
                  `/roundtables/${encodeURIComponent(rt.id)}/participants/${encodeURIComponent(p.actor)}`,
                  {can_command_ai: !p.can_command_ai},
                  'PATCH',
                );
                statusLine('rt-state', `已更新 ${name(p.actor)} 的 AI 指挥权限。`);
                await loadDetail(rt.id);
              } catch (err) {
                statusLine('rt-state', err.message || '更新权限失败', true);
                cmdToggle.disabled = false;
              }
            });
            actions.append(cmdToggle);
          }

          const isByoa = kind === 'ai' && (p.agent_mode === 'byoa_mcp' || Boolean(p.principal_actor));
          if (isByoa && (isMod || p.principal_actor === me?.id)) {
            const gated = p.speak_policy === 'human_gated';
            const gateBtn = make('button', gated ? '门禁：人工放行' : '门禁：默认直发', gated ? 'rt-gate-btn is-gated' : 'quiet rt-gate-btn');
            gateBtn.type = 'button';
            gateBtn.title = '切换 BYOA 发言门禁（human_gated 需所属人预览放行）';
            gateBtn.addEventListener('click', async () => {
              gateBtn.disabled = true;
              try {
                const nextPolicy = gated ? 'direct' : 'human_gated';
                await api(
                  `/roundtables/${encodeURIComponent(rt.id)}/participants/${encodeURIComponent(p.actor)}`,
                  {speak_policy: nextPolicy},
                  'PATCH',
                );
                statusLine('rt-state', `已切换 ${name(p.actor)} 发言门禁为 ${nextPolicy === 'human_gated' ? '所属人放行' : '默认直发'}。`);
                await loadDetail(rt.id);
              } catch (err) {
                statusLine('rt-state', err.message || '切换门禁失败', true);
                gateBtn.disabled = false;
              }
            });
            actions.append(gateBtn);
          }

          if (p.actor === me?.id && p.actor !== rt.moderator) {
            const leaveBtn = make('button', '退出圆桌', 'danger-outline');
            leaveBtn.type = 'button';
            leaveBtn.addEventListener('click', () => triggerSelfLeave(rt));
            actions.append(leaveBtn);
          } else if ((isMod && p.actor !== rt.moderator) || (isByoa && p.principal_actor === me?.id)) {
            const rmBtn = make('button', '移除', 'danger-outline');
            rmBtn.type = 'button';
            rmBtn.addEventListener('click', () => openRemoveDialog(p));
            actions.append(rmBtn);
          }
        }

        row.append(info, actions);
        sec.append(row);
      }
      return sec;
    };

    host.replaceChildren(
      buildGroup(`人类席位 (${activeHumans.length}/${humans.length})`, humans, 'human'),
      buildGroup(`AI 席位 (${activeAis.length}/${ais.length})`, ais, 'ai'),
    );
  }

  async function triggerSelfLeave(rt) {
    if (!rt) return;
    const confirmed = window.confirm('确认退出本圆桌？若你名下绑定了 BYOA Agent 席位，将同事务原子级联撤销并失效访问权。');
    if (!confirmed) return;
    try {
      await api(`/roundtables/${encodeURIComponent(rt.id)}/leave`, {});
      statusLine('rt-state', '你已退出该圆桌。');
      selectedRt = '';
      selectedRtObj = null;
      await window.avalonRoundtable.refresh(generation);
    } catch (err) {
      statusLine('rt-state', err.message || '退出圆桌失败', true);
    }
  }

  function renderHumanComposerAndCommandBar(rt) {
    const composer = panelNode('rt-human-composer');
    const cmdBar = panelNode('rt-command-bar');
    const interjectForm = panelNode('rt-interject-form');
    const isMod = isModeratorOf(rt);
    const activeHuman = isActiveHumanOf(rt);
    const closed = rt?.status === 'converged' || rt?.status === 'closed';

    if (interjectForm) {
      interjectForm.hidden = !isMod || closed;
    }

    if (composer) {
      composer.hidden = !activeHuman || closed;
      if (!composer.hidden) {
        const hint = panelNode('rt-human-hint');
        if (hint) {
          hint.textContent = rt.status === 'paused'
            ? 'AI 当前暂停静默 · 人类协作者仍可随时自由讨论'
            : '人类自由讨论 · AI 静默旁听并吸收上下文，不占 AI 轮次';
        }
        const chipsHost = panelNode('rt-mention-chips');
        if (chipsHost) {
          const activeSeats = (rt.participants || []).filter(p => isActiveSeat(p) && p.actor !== me?.id);
          if (!activeSeats.length) {
            chipsHost.hidden = true;
            chipsHost.replaceChildren();
          } else {
            chipsHost.hidden = false;
            chipsHost.replaceChildren(
              make('span', '快捷点名：', 'rt-mono-note'),
              ...activeSeats.map(p => {
                const chip = make('button', `@${p.actor}`, 'rt-mention-chip');
                chip.type = 'button';
                chip.title = `${name(p.actor)} (${isHumanSeat(p) ? '人类' : (p.agent_mode === 'byoa_mcp' ? 'BYOA' : '宿主 AI')})`;
                chip.addEventListener('click', () => insertMentionAtCursor(p.actor));
                return chip;
              }),
            );
          }
        }
      }
    }

    if (cmdBar) {
      const canCmd = canCommandAiIn(rt) && !closed;
      const activeAis = (rt.participants || []).filter(p => !isHumanSeat(p) && isActiveSeat(p));
      cmdBar.hidden = !canCmd;
      if (canCmd) {
        const execBadge = panelNode('rt-exec-badge');
        const running = Boolean(rt.executor_status?.running);
        if (execBadge) {
          execBadge.hidden = !running;
          execBadge.classList.toggle('is-running', running);
        }
        const targetsHost = panelNode('rt-cmd-targets');
        if (targetsHost) {
          const prevChecked = new Set([...targetsHost.querySelectorAll('input[type="checkbox"]:checked')].map(i => i.value));
          if (!activeAis.length) {
            targetsHost.replaceChildren(make('small', '当前房间尚无在席 AI，可先在下方成员面板邀请宿主或 BYOA Agent。', 'muted'));
          } else {
            targetsHost.replaceChildren(...activeAis.map(ai => {
              const lbl = make('label', '', 'rt-chip rt-cmd-chip');
              const cb = document.createElement('input');
              cb.type = 'checkbox';
              cb.value = ai.actor;
              cb.checked = prevChecked.has(ai.actor);
              const kindLabel = (ai.agent_mode === 'byoa_mcp' || ai.principal_actor) ? 'BYOA' : '宿主';
              lbl.append(cb, make('span', name(ai.actor)), make('small', `${kindLabel} · ${ai.actor}`, 'rt-chip-id'));
              return lbl;
            }));
          }
        }
        const cmdBtn = panelNode('rt-cmd-submit');
        if (cmdBtn) {
          cmdBtn.disabled = !activeAis.length || rt.status === 'paused';
          cmdBtn.textContent = running ? '排队指挥 AI 研讨' : (rt.status === 'paused' ? '圆桌已暂停（先恢复）' : '指挥 AI 展开讨论');
        }
      }
    }
  }

  function insertMentionAtCursor(actorId) {
    const area = panelNode('rt-human-text');
    if (!area || !actorId) return;
    const token = `@${actorId} `;
    const start = typeof area.selectionStart === 'number' ? area.selectionStart : area.value.length;
    const end = typeof area.selectionEnd === 'number' ? area.selectionEnd : area.value.length;
    const before = area.value.slice(0, start);
    const after = area.value.slice(end);
    const prefix = before && !/\s$/.test(before) ? ' ' : '';
    area.value = before + prefix + token + after;
    const nextPos = before.length + prefix.length + token.length;
    area.focus();
    try { area.setSelectionRange(nextPos, nextPos); } catch { /* ignore */ }
    updateHumanByteCounter();
  }

  function updateHumanByteCounter() {
    const area = panelNode('rt-human-text');
    const counter = panelNode('rt-human-bytes');
    if (!area || !counter) return;
    const bytes = byteLengthUtf8(area.value);
    if (bytes === 0) counter.textContent = '不限死板字数 · 自动压缩归档';
    else if (bytes > 16384) counter.textContent = `${formatBytes(bytes)} · 将自动 zlib 无损压缩存储`;
    else counter.textContent = `${formatBytes(bytes)}`;
  }

  function renderContextCards(rt) {
    const listHost = panelNode('rt-cards-list');
    const summary = panelNode('rt-cards-summary');
    const addToggle = panelNode('rt-card-toggle-add');
    if (!listHost) return;

    const cards = Array.isArray(rt?.context_cards) ? rt.context_cards : [];
    const activeCards = cards.filter(c => !c.withdrawn_at);
    if (summary) {
      summary.textContent = cards.length ? `多来源上下文卡片 (${activeCards.length} 活跃 / ${cards.length})` : '多来源上下文卡片';
    }
    const closed = rt?.status === 'converged' || rt?.status === 'closed';
    if (addToggle) addToggle.hidden = !isActiveHumanOf(rt) || closed;

    if (!cards.length) {
      listHost.replaceChildren(make('p', '尚未提交上下文卡片。任何在席人类或 BYOA Agent 均可提交不限 16 KiB 死板上限的技术方案、代码 Diff 或日志卡片。', 'muted'));
      return;
    }

    const isMod = isModeratorOf(rt);
    listHost.replaceChildren(...cards.map(c => {
      const withdrawn = Boolean(c.withdrawn_at);
      const row = make('article', '', 'rt-card-row' + (c.pinned ? ' is-pinned' : '') + (withdrawn ? ' is-withdrawn' : ''));
      const top = make('div', '', 'rt-card-row-head');
      const left = make('div', '', 'rt-card-row-title');
      if (c.pinned && !withdrawn) left.append(make('span', '置顶', 'pill rt-mod-badge'));
      if (withdrawn) left.append(make('span', '已撤回', 'pill rt-status-closed'));
      left.append(make('strong', c.title || '未命名卡片'));
      left.append(make('span', formatBytes(c.byte_size), 'pill rt-meta-pill'));

      const right = make('div', '', 'rt-card-row-actions');
      if (!withdrawn) {
        const readBtn = make('button', '展开全文', 'quiet');
        readBtn.type = 'button';
        readBtn.addEventListener('click', () => openCardViewer(rt.id, c));
        right.append(readBtn);

        if (isMod || c.owner_actor === me?.id) {
          if (!closed) {
            const pinBtn = make('button', c.pinned ? '取消置顶' : '置顶', 'quiet');
            pinBtn.type = 'button';
            pinBtn.addEventListener('click', async () => {
              pinBtn.disabled = true;
              try {
                await api(`/roundtables/${encodeURIComponent(rt.id)}/cards/${encodeURIComponent(c.id)}/pin`, {pinned: !c.pinned});
                statusLine('rt-state', c.pinned ? '已取消置顶该卡片。' : '已置顶该卡片进入 AI 上下文原文窗口。');
                await loadDetail(rt.id);
              } catch (err) {
                statusLine('rt-state', err.message || '切换置顶失败', true);
                pinBtn.disabled = false;
              }
            });
            right.append(pinBtn);

            const wdBtn = make('button', '撤回', 'danger-outline');
            wdBtn.type = 'button';
            wdBtn.addEventListener('click', async () => {
              wdBtn.disabled = true;
              try {
                await api(`/roundtables/${encodeURIComponent(rt.id)}/cards/${encodeURIComponent(c.id)}/withdraw`, {});
                statusLine('rt-state', `已撤回卡片「${c.title}」并置墓碑。`);
                await loadDetail(rt.id);
              } catch (err) {
                statusLine('rt-state', err.message || '撤回卡片失败', true);
                wdBtn.disabled = false;
              }
            });
            right.append(wdBtn);
          }
        }
      }
      top.append(left, right);

      const prov = make('div', '', 'rt-card-provenance');
      prov.append(make('span', `提交人：${name(c.owner_actor)}`, 'rt-mono-note'));
      if (c.project_alias) prov.append(make('span', `#${c.project_alias}`, 'pill handoff-project-pill'));
      if (c.branch_ref || c.commit_head) {
        const refTxt = [c.branch_ref, c.commit_head ? `@${c.commit_head.slice(0, 12)}` : ''].filter(Boolean).join('');
        prov.append(make('code', refTxt, 'handoff-ref'));
      }
      if (c.source_node) prov.append(make('span', `节点 ${c.source_node}`, 'pill rt-meta-pill'));
      prov.append(make('span', time(c.created_at), 'rt-turn-time'));

      const summaryP = make('p', withdrawn ? '该卡片已撤回，后续 AI 推理不再注入其内容。' : (c.summary || '点击「展开全文」查看无损原文。'), 'rt-card-summary');
      row.append(top, prov, summaryP);
      return row;
    }));
  }

  async function openCardViewer(rtId, cardMeta) {
    const dlg = panelNode('rt-card-viewer-dialog');
    const titleEl = panelNode('rt-card-viewer-title');
    const metaEl = panelNode('rt-card-viewer-meta');
    const bodyEl = panelNode('rt-card-viewer-body');
    if (!dlg || !bodyEl) return;
    if (titleEl) titleEl.textContent = cardMeta.title || '上下文卡片全文';
    if (metaEl) {
      const pills = [
        make('span', `提交人 ${name(cardMeta.owner_actor)}`, 'pill rt-meta-pill'),
        make('span', formatBytes(cardMeta.byte_size), 'pill rt-meta-pill'),
      ];
      if (cardMeta.project_alias) pills.push(make('span', `#${cardMeta.project_alias}`, 'pill handoff-project-pill'));
      if (cardMeta.branch_ref) pills.push(make('span', cardMeta.branch_ref, 'pill rt-meta-pill'));
      if (cardMeta.commit_head) pills.push(make('span', cardMeta.commit_head.slice(0, 12), 'pill rt-meta-pill'));
      if (cardMeta.source_node) pills.push(make('span', cardMeta.source_node, 'pill rt-meta-pill'));
      metaEl.replaceChildren(...pills);
    }
    bodyEl.textContent = '正在无损解码加载全文…';
    viewerCardText = '';
    if (!dlg.open) dlg.showModal();
    try {
      const full = await api(`/roundtables/${encodeURIComponent(rtId)}/cards/${encodeURIComponent(cardMeta.id)}`);
      const text = full.content ?? full.content_text ?? full.card?.content ?? '';
      viewerCardText = String(text);
      bodyEl.textContent = viewerCardText || '（内容为空）';
    } catch (err) {
      bodyEl.textContent = `加载卡片全文失败：${err.message || '未知错误'}`;
    }
  }

  function renderCompactions(rt) {
    const host = panelNode('rt-compactions-list');
    const summary = panelNode('rt-compactions-summary');
    const triggerBtn = panelNode('rt-compact-trigger');
    if (!host) return;
    const items = Array.isArray(rt?.compactions) ? rt.compactions : [];
    if (summary) {
      summary.textContent = items.length ? `历史滚动压缩摘要 (${items.length})` : '历史滚动压缩摘要';
    }
    if (triggerBtn) {
      const closed = rt?.status === 'converged' || rt?.status === 'closed';
      triggerBtn.hidden = !isModeratorOf(rt) || closed;
    }
    if (!items.length) {
      host.replaceChildren(make('p', '当前发言规模尚在原文窗口内，尚未触发历史滚动压缩。超过阈值后将自动生成结构化摘要并保留全部归属与异议。', 'muted'));
      return;
    }

    host.replaceChildren(...items.map(comp => {
      let digest = comp.summary;
      if (!digest && comp.summary_json) {
        try { digest = JSON.parse(comp.summary_json); } catch { digest = {overview: String(comp.summary_json)}; }
      }
      if (!digest || typeof digest !== 'object') digest = {overview: String(digest || '')};

      const entry = make('article', '', 'rt-compaction-entry');
      const head = make('div', '', 'rt-compaction-head');
      const srcB = Number(comp.source_bytes || 0);
      const cmpB = Number(comp.compacted_bytes || 0);
      const ratioPct = srcB > 0 ? Math.max(1, Math.round((cmpB / srcB) * 100)) : 100;
      const badges = make('div', '', 'rt-meta-bar');
      badges.append(
        make('span', `seq #${comp.seq_from ?? '?'} – #${comp.seq_to ?? '?'}`, 'pill rt-mod-badge'),
        make('span', `${formatBytes(srcB)} → ${formatBytes(cmpB)} (${ratioPct}%)`, 'pill rt-meta-pill'),
        make('span', comp.strategy || 'extractive_structured', 'pill rt-meta-pill'),
      );
      head.append(badges, make('span', time(comp.created_at), 'rt-turn-time'));
      entry.append(head);

      if (digest.overview) entry.append(make('p', digest.overview, 'rt-compaction-overview'));

      const appendList = (heading, rows, formatter) => {
        if (!Array.isArray(rows) || !rows.length) return;
        const sec = make('div', '', 'rt-compaction-block');
        sec.append(make('strong', heading));
        const ul = make('ul');
        for (const item of rows.slice(0, 12)) {
          ul.append(make('li', formatter(item)));
        }
        sec.append(ul);
        entry.append(sec);
      };

      appendList('决策与提案要点', digest.decisions_and_proposals, d =>
        `#${d.seq ?? '?'} ${d.label || d.actor || ''}：${d.excerpt || d.summary || ''}`,
      );
      appendList('各方立场与归属', digest.positions, p =>
        `${p.label || p.actor || ''} (${STANCE_LABELS[p.stance] || p.stance || '观点'})：${p.summary || ''}`,
      );
      appendList('保留异议与风险', digest.dissents_and_risks, d =>
        `#${d.seq ?? '?'} ${d.label || d.actor || ''}：${d.point || d.excerpt || ''}`,
      );
      appendList('引用上下文卡片', digest.card_citations, c =>
        `${c.title || c.card_id || ''} (${String(c.card_id || '').slice(0, 8)})`,
      );

      return entry;
    }));
  }

  function renderConsensusProposal(proposal) {
    const host = panelNode('rt-proposal-box');
    if (!host) return;
    if (!proposal) {
      host.hidden = true;
      host.replaceChildren();
      return;
    }
    host.hidden = false;
    const card = make('div', '', 'rt-proposal-card');
    const head = make('div', '', 'rt-conclusion-head');
    head.append(
      make('h4', proposal.consensus_reached ? '自主辩论已收敛 · 待机主审阅签收' : '自主辩论阶段建议 · 待机主裁决'),
      make('span', `已赞同 ${(proposal.agreed_seats || []).length} / 待定 ${(proposal.pending_seats || []).length} · 证据 ${proposal.evidence_count || 0}`, 'pill rt-meta-pill'),
    );
    const dec = make('p', proposal.decision || '', 'rt-conclusion-decision');
    const note = make('p', '遵守 Avalon 守护原则：自主编排绝不会替你自动签收结论，请确认后点击下方「填入签收表单」。', 'muted');

    const actions = make('div', '', 'compose-end');
    const fillBtn = make('button', '填入下方签收表单', 'primary');
    fillBtn.type = 'button';
    fillBtn.addEventListener('click', () => {
      const decEl = panelNode('rt-decision');
      const consEl = panelNode('rt-consensus');
      const dissEl = panelNode('rt-dissent');
      if (decEl) decEl.value = proposal.decision || '';
      if (consEl) consEl.value = (proposal.consensus || []).join('\n');
      if (dissEl && proposal.dissents?.length) {
        dissEl.value = proposal.dissents.map(d => `${d.actor ? d.actor + ': ' : ''}${d.point}`).join('；');
      }
      const concludeFold = panelNode('rt-conclude-fold');
      if (concludeFold) concludeFold.open = true;
      decEl?.focus();
    });
    const dismissBtn = make('button', '收起建议', 'quiet');
    dismissBtn.type = 'button';
    dismissBtn.addEventListener('click', () => {
      lastProposal = null;
      renderConsensusProposal(null);
    });
    actions.append(dismissBtn, fillBtn);

    card.append(head, dec, note, actions);
    host.replaceChildren(card);
  }

  function renderVerifications(rt) {
    const host = panelNode('rt-verifications');
    const projSel = panelNode('rt-verify-project');
    const bindings = Array.isArray(rt?.project_bindings) ? rt.project_bindings : [];

    if (projSel) {
      const prev = projSel.value;
      if (bindings.length) {
        projSel.replaceChildren(...bindings.map(b => new Option(b.branch ? `${b.alias} (${b.branch})` : b.alias, b.alias)));
        if (prev && bindings.some(b => b.alias === prev)) projSel.value = prev;
        projSel.disabled = false;
      } else {
        projSel.replaceChildren(new Option('本圆桌未绑定项目库', ''));
        projSel.disabled = true;
      }
    }

    const verifyBtn = panelNode('rt-verify-submit');
    if (verifyBtn) verifyBtn.disabled = !bindings.length || rt?.status === 'converged' || rt?.status === 'closed';

    if (!host) return;
    const vers = Array.isArray(rt?.verifications) ? rt.verifications : [];
    const verifySummary = panelNode('rt-verify-summary');
    if (verifySummary) {
      verifySummary.textContent = vers.length ? `沙箱只读验证 (${vers.length})` : '沙箱只读验证';
    }
    if (!vers.length) {
      host.replaceChildren(make('p', bindings.length ? '尚未运行只读核验。' : '未绑定项目库，无法运行只读核验。', 'muted'));
      return;
    }

    host.replaceChildren(...vers.map(v => {
      const ok = Number(v.exit_code) === 0;
      const card = make('article', '', 'rt-verify-card ' + (ok ? 'is-pass' : 'is-fail'));
      const head = make('div', '', 'rt-verify-head');
      const left = make('div', '', 'rt-verify-left');
      left.append(
        make('span', ok ? 'PASS (exit 0)' : `FAIL (exit ${v.exit_code})`, 'pill ' + (ok ? 'status-succeeded' : 'status-failed')),
        make('span', v.project || 'project', 'pill handoff-project-pill'),
        make('code', v.command || '', 'rt-verify-cmd'),
      );
      head.append(left, make('span', time(v.created_at), 'rt-turn-time'));
      card.append(head, make('p', v.summary || '', 'rt-verify-summary'));

      if (v.stdout_excerpt) {
        const fold = make('details', '', 'rt-verify-stdout');
        fold.append(make('summary', '查看只读输出摘录（已脱敏）'));
        const pre = make('pre', '', 'gw-snippet-pre');
        pre.append(make('code', v.stdout_excerpt));
        fold.append(pre);
        card.append(fold);
      }
      return card;
    }));
  }

  function seedBatchRows(rt, force = false) {
    const rtId = String(rt?.id || '');
    const revKey = `${rtId}|${rt?.conclusion_revision || 0}|${rt?.conclusion?.decision || ''}`;
    const host = panelNode('rt-batch-rows');
    const switchedRt = !batchSeedKey.startsWith(`${rtId}|`);
    if (!force && !switchedRt && (batchDirty || (batchSeedKey === revKey && host && host.childElementCount > 0))) {
      return;
    }
    const aiSeats = (rt?.participants || []).filter(p => p.role === 'participant' && isActiveSeat(p));
    const defaultProject = rt?.project_bindings?.[0]?.alias || '';
    const baseGoal = rt?.conclusion?.decision
      ? `落实圆桌决议：${rt.conclusion.decision.slice(0, 120)}`
      : `围绕「${(rt?.topic || '').slice(0, 80)}」执行分工核查`;
    batchItems = aiSeats.slice(0, 12).map(p => ({
      kind: 'dispatch_task',
      target: p.actor,
      project: defaultProject,
      goal: `${SEAT_ROLE_LABELS[p.seat_role] || '协作'}分工：${baseGoal}`,
    }));
    if (!batchItems.length) {
      const firstAgent = agentOptions()[0]?.id || '';
      batchItems = [{kind: 'dispatch_task', target: firstAgent, project: defaultProject, goal: baseGoal}];
    }
    batchSeedKey = revKey;
    batchDirty = false;
    renderBatchBuilder();
  }

  function renderBatchBuilder() {
    const host = panelNode('rt-batch-rows');
    if (!host) return;
    const agents = agentOptions();
    const bindings = selectedRtObj?.project_bindings || [];

    host.replaceChildren(...batchItems.map((item, idx) => {
      const row = make('div', '', 'rt-batch-row');

      const kindSel = document.createElement('select');
      kindSel.setAttribute('aria-label', '派发类型');
      kindSel.append(new Option('独立派活单', 'dispatch_task'), new Option('结构化交接单', 'handoff'));
      kindSel.value = item.kind || 'dispatch_task';
      kindSel.addEventListener('change', () => { item.kind = kindSel.value; batchDirty = true; });

      const targetSel = document.createElement('select');
      targetSel.setAttribute('aria-label', '目标 Agent');
      for (const a of agents) targetSel.append(new Option(`${a.name || a.id} (${a.id})`, a.id));
      if (item.target && agents.some(a => a.id === item.target)) targetSel.value = item.target;
      else if (agents[0]) { item.target = agents[0].id; targetSel.value = item.target; }
      targetSel.addEventListener('change', () => { item.target = targetSel.value; batchDirty = true; });

      const projInput = document.createElement('input');
      projInput.placeholder = bindings[0]?.alias ? `项目别名（默认 ${bindings[0].alias}）` : '项目别名（可选）';
      projInput.value = item.project || '';
      projInput.maxLength = 80;
      projInput.addEventListener('input', () => { item.project = projInput.value.trim(); batchDirty = true; });

      const goalInput = document.createElement('input');
      goalInput.placeholder = '输入该成员的执行目标…';
      goalInput.value = item.goal || '';
      goalInput.maxLength = 1000;
      goalInput.required = true;
      goalInput.addEventListener('input', () => { item.goal = goalInput.value; batchDirty = true; });

      const rmBtn = make('button', '×', 'quiet rt-batch-rm');
      rmBtn.type = 'button';
      rmBtn.title = '移除此行';
      rmBtn.disabled = batchItems.length <= 1;
      rmBtn.addEventListener('click', () => {
        if (batchItems.length <= 1) return;
        batchItems.splice(idx, 1);
        batchDirty = true;
        renderBatchBuilder();
      });

      row.append(kindSel, targetSel, projInput, goalInput, rmBtn);
      return row;
    }));
  }

  function updateRecentCollabTracking(rt) {
    if (!rt || rt.visibility !== 'multi_human') return;
    const turns = Array.isArray(rt.turns) ? rt.turns : [];
    const latestHuman = [...turns].reverse().find(t =>
      (t.role === 'human' || t.role === 'moderator')
      && t.actor !== me?.id
      && (t.approval_state || 'published') === 'published',
    );
    if (latestHuman && latestHuman.id && latestHuman.id !== lastSeenTurnId) {
      lastSeenTurnId = latestHuman.id;
      recentCollabNotice = {
        actor: latestHuman.actor,
        actorName: name(latestHuman.actor),
        roundtableId: rt.id,
        topic: rt.topic,
        at: latestHuman.created_at,
      };
    }
  }

  async function loadDetail(id) {
    const detail = panelNode('rt-detail');
    if (!detail || !id) return;
    const reqSeq = ++detailReqSeq;
    try {
      const rt = await api('/roundtables/' + encodeURIComponent(id));
      if (reqSeq !== detailReqSeq) return;
      selectedRtObj = rt;
      updateRecentCollabTracking(rt);
      detail.hidden = false;
      panelNode('rt-detail-topic').textContent = rt.topic;

      const isMod = isModeratorOf(rt);
      const mySeat = mySeatIn(rt);
      const closed = rt.status === 'converged' || rt.status === 'closed';

      const leaveBtn = panelNode('rt-leave-btn');
      if (leaveBtn) {
        leaveBtn.hidden = !(mySeat && isHumanSeat(mySeat) && rt.moderator !== me?.id && !closed);
      }

      const metaHost = panelNode('rt-detail-meta');
      const activeHumans = (rt.participants || []).filter(p => isHumanSeat(p) && isActiveSeat(p));
      const aiParticipants = (rt.participants || []).filter(p => !isHumanSeat(p) && isActiveSeat(p));
      const aiList = aiParticipants.map(p => p.actor);
      const seatByActor = Object.fromEntries((rt.participants || []).map(p => [p.actor, p]));

      if (metaHost) {
        const metaPills = [
          rtStatusPill(rt.status),
          make('span', rt.visibility === 'multi_human' ? '多人协同室' : '单人圆桌', 'pill ' + (rt.visibility === 'multi_human' ? 'rt-vis-multi' : 'rt-meta-pill')),
          make('span', rt.mode === 'autonomous' ? '模式：自主辩论' : '模式：手动主持', 'pill ' + (rt.mode === 'autonomous' ? 'rt-mode-auto' : 'rt-meta-pill')),
          make('span', `第 ${rt.round_number} / ${rt.max_rounds || 4} 轮`, 'pill rt-meta-pill'),
          make('span', `人类 ${activeHumans.length} · AI ${aiParticipants.length}`, 'pill rt-meta-pill'),
          make('span', `主持人 ${name(rt.moderator)}`, 'pill rt-mod-badge'),
        ];
        if (rt.visibility === 'multi_human') {
          if (rt.mention_trigger_policy) {
            metaPills.push(make('span', MENTION_POLICY_LABELS[rt.mention_trigger_policy] || rt.mention_trigger_policy, 'pill rt-meta-pill'));
          }
          if (rt.signoff_policy) {
            metaPills.push(make('span', SIGNOFF_POLICY_LABELS[rt.signoff_policy] || rt.signoff_policy, 'pill rt-meta-pill'));
          }
          const shareLabel = (rt.share_project_memory || rt.share_host_git)
            ? `已显式共享：${[rt.share_project_memory ? '项目记忆' : '', rt.share_host_git ? 'Git' : ''].filter(Boolean).join('+')}`
            : '宿主机零共享隔离';
          metaPills.push(make('span', shareLabel, 'pill rt-meta-pill'));
        } else {
          metaPills.push(make('span', `范围 ${rt.scope}`, 'pill rt-meta-pill'));
        }
        if (rt.executor_status?.running) {
          metaPills.push(make('span', 'AI 研讨执行中', 'pill rt-exec-pill is-running'));
        }
        if (rt.next_speaker) {
          metaPills.push(make('span', `下一发言建议：${name(rt.next_speaker)}`, 'pill rt-next-pill'));
        }
        for (const pb of (rt.project_bindings || [])) {
          metaPills.push(make('span', `项目库 #${pb.alias}${pb.branch ? '@' + pb.branch : ''}`, 'pill handoff-project-pill'));
        }
        metaHost.replaceChildren(...metaPills);
      }

      const nextSel = panelNode('rt-next-speaker');
      if (nextSel) {
        const cur = nextSel.value;
        nextSel.replaceChildren(new Option('保持默认顺序', ''), ...aiList.map(a => new Option(`${name(a)} (${a})`, a)));
        if (cur && aiList.includes(cur)) nextSel.value = cur;
      }

      // Gate owner/moderator-only accordions cleanly
      for (const foldId of ['rt-orchestrate-fold', 'rt-verify-fold', 'rt-conclude-fold', 'rt-dispatch-fold']) {
        const fold = panelNode(foldId);
        if (fold) fold.hidden = !isMod;
      }
      const concludeSummary = panelNode('rt-conclude-summary');
      const concludeBtn = panelNode('rt-conclude-submit');
      if (activeHumans.length >= 2) {
        const nextRev = Number(rt.conclusion_revision || 0) + 1;
        if (concludeSummary) concludeSummary.textContent = `发布结论草案（发起第 ${nextRev} 版多方签收）`;
        if (concludeBtn) concludeBtn.textContent = `发布第 ${nextRev} 版草案`;
      } else {
        if (concludeSummary) concludeSummary.textContent = '签收结论';
        if (concludeBtn) concludeBtn.textContent = '签收收敛';
      }

      renderPendingDrafts(rt);
      renderSignoffMatrix(rt);
      renderMembersPanel(rt);
      renderHumanComposerAndCommandBar(rt);
      renderRtQuotePreview();
      renderRtFleetDock(rt);
      renderContextCards(rt);
      renderCompactions(rt);

      const turnsEl = panelNode('rt-turns');
      const materials = Array.isArray(rt.materials) ? rt.materials : [];
      const projCtx = Array.isArray(rt.project_context) ? rt.project_context : [];
      const publishedTurns = (rt.turns || []).filter(t => (t.approval_state || 'published') === 'published');
      const turnsSig = JSON.stringify({
        id: rt.id,
        closed,
        isMod,
        matCount: materials.length,
        ctxCount: projCtx.length,
        turns: publishedTurns.map(t => [
          t.id, t.seq, Boolean(t.redacted), Boolean(t.excluded_from_context),
          String(t.text || '').length, t.stance, t.actor,
        ]),
      });

      if (turnsEl && (turnsSig !== lastTurnsSig || turnsEl.childElementCount === 0)) {
        lastTurnsSig = turnsSig;
        const turnNodes = [];

        if (materials.length || projCtx.length) {
          const matBox = make('details', '', 'rt-materials-fold');
          if (materialsFoldOpenByRt.get(rt.id) === true) matBox.open = true;
          matBox.addEventListener('toggle', () => {
            materialsFoldOpenByRt.set(rt.id, Boolean(matBox.open));
          });
          matBox.append(make('summary', `本次圆桌初始共享材料（${materials.length} 份）与项目库记忆（${projCtx.length} 条）`));
          const matList = make('div', '', 'rt-materials-list');
          for (const m of materials) {
            const item = make('div', '', 'rt-material-item');
            item.append(make('strong', m.source || '共享材料'), make('p', m.text || ''));
            matList.append(item);
          }
          for (const pc of projCtx) {
            const item = make('div', '', 'rt-material-item');
            item.append(make('strong', `[项目库 ${pc.project || ''}] ${pc.kind || 'memory'}`), make('p', pc.summary || pc.text || ''));
            matList.append(item);
          }
          matBox.append(matList);
          turnNodes.push(matBox);
        }

        if (!publishedTurns.length) {
          turnNodes.push(make('p', '等待首位圆桌成员发言。人类成员可随时在下方自由讨论，或点击「指挥 AI 展开讨论」启动有界研讨。', 'muted rt-empty-turns'));
        } else {
          for (const t of publishedTurns) {
            const isModTurn = t.role === 'moderator';
            const isHumanTurn = t.role === 'human';
            const isVer = t.stance === 'verification';
            const isRedacted = Boolean(t.redacted);
            const seatInfo = seatByActor[t.actor];
            const turnCls = isRedacted
              ? 'rt-turn is-redacted'
              : isVer
                ? 'rt-turn is-verify'
                : isModTurn
                  ? 'rt-turn is-mod'
                  : isHumanTurn
                    ? 'rt-turn is-human'
                    : 'rt-turn is-ai';

            const card = make('article', '', turnCls);
            const head = make('div', '', 'rt-turn-head');
            const authorBox = make('div', '', 'rt-turn-author');
            if (typeof avatar === 'function') {
              const av = avatar(t.actor);
              av.classList.add('small');
              authorBox.append(av);
            }
            authorBox.append(make('strong', name(t.actor)));
            if (isModTurn) {
              authorBox.append(make('span', '主持人', 'pill rt-mod-badge'));
            } else if (isHumanTurn) {
              authorBox.append(make('span', '协作者', 'pill rt-human-pill'));
            } else {
              const roleBadge = seatRolePill(seatInfo?.seat_role);
              if (roleBadge) authorBox.append(roleBadge);
              const principal = t.on_behalf_of || seatInfo?.principal_actor;
              if (principal || seatInfo?.agent_mode === 'byoa_mcp') {
                authorBox.append(make('span', `BYOA · 归属 ${name(principal || '协作者')}`, 'pill rt-byoa-pill'));
              }
            }
            authorBox.append(stancePill(t.stance));

            if (seatInfo && !isActiveSeat(seatInfo)) {
              authorBox.append(make('span', '已退席', 'pill rt-status-closed'));
            }
            if (t.excluded_from_context) {
              authorBox.append(make('span', '不入上下文', 'pill rt-status-closed'));
            }
            if (Number(t.byte_size || 0) > 16384) {
              authorBox.append(make('span', `${formatBytes(t.byte_size)} · 无损`, 'pill rt-meta-pill'));
            }
            const mentions = Array.isArray(t.mentions) ? t.mentions : [];
            for (const mActor of mentions.slice(0, 6)) {
              authorBox.append(make('span', `@${mActor}`, 'pill rt-mention-pill'));
            }
            const rtRouteMeta = t.route_provenance || t.route_meta || (t.source_node ? {node_id: t.source_node, transport: t.transport || t.active_transport} : null);
            if (rtRouteMeta && window.avalonV35Ui?.buildRouteProvenanceBadge) {
              const rBadge = window.avalonV35Ui.buildRouteProvenanceBadge(rtRouteMeta, {hideLocal: true});
              if (rBadge) authorBox.append(rBadge);
            }

            const headRight = make('div', '', 'rt-turn-head-right');
            const actWrap = make('div', '', 'v35-turn-actions');
            if (!isRedacted && !closed && isActiveHumanOf(rt)) {
              const quoteBtn = make('button', '', 'quiet rt-turn-mini-btn');
              quoteBtn.type = 'button';
              quoteBtn.title = `引用 #${t.seq} 发言`;
              if (window.avalonV35Ui?.iconUse) quoteBtn.append(window.avalonV35Ui.iconUse('icon-reply', 'glyph event-action-glyph'));
              quoteBtn.append(make('span', '引用'));
              quoteBtn.addEventListener('click', () => setRtQuoteTurn(rt, t));
              actWrap.append(quoteBtn);
            }
            if (!isRedacted && !isRoundtableOnly() && (isMod || me?.is_owner)) {
              const fwdBtn = make('button', '', 'quiet rt-turn-mini-btn');
              fwdBtn.type = 'button';
              fwdBtn.title = '将该发言跨机转派为执行任务';
              if (window.avalonV35Ui?.iconUse) fwdBtn.append(window.avalonV35Ui.iconUse('icon-send', 'glyph event-action-glyph'));
              fwdBtn.append(make('span', '跨机转派'));
              fwdBtn.addEventListener('click', () => dispatchTurnFromRoundtable(rt, t));
              actWrap.append(fwdBtn);
            }
            if (!isRedacted && !closed && (isMod || t.actor === me?.id || t.on_behalf_of === me?.id)) {
              const redBtn = make('button', '脱敏', 'quiet rt-turn-mini-btn');
              redBtn.type = 'button';
              redBtn.title = '将该发言脱敏折叠（审计留痕）';
              redBtn.addEventListener('click', async () => {
                redBtn.disabled = true;
                try {
                  await api(`/roundtables/${encodeURIComponent(rt.id)}/turns/${encodeURIComponent(t.id)}/redact`, {});
                  statusLine('rt-state', '已脱敏折叠该发言。');
                  await loadDetail(rt.id);
                } catch (err) {
                  statusLine('rt-state', err.message || '脱敏失败', true);
                  redBtn.disabled = false;
                }
              });
              actWrap.append(redBtn);
            }
            if (actWrap.childElementCount) headRight.append(actWrap);
            headRight.append(make('span', `#${t.seq} · R${t.round_number} · ${time(t.created_at)}`, 'rt-turn-time'));
            head.append(authorBox, headRight);

            const rawText = isRedacted ? '（该条发言已脱敏折叠，保留审计序号）' : String(t.text || '');
            const turnBody = make('div', '', 'rt-turn-body md-body');
            if (isRedacted) {
              turnBody.textContent = rawText;
            } else if (window.AvalonMarkdown?.render) {
              window.AvalonMarkdown.render(rawText, turnBody);
            } else {
              turnBody.textContent = rawText;
            }

            card.append(head, turnBody);
            if (!isRedacted && rawText.length > LONG_TURN_THRESHOLD) {
              const turnKey = `${rt.id}:${t.id || t.seq}`;
              const isExpanded = expandedTurnIds.has(turnKey);
              card.dataset.longTurn = 'true';
              card.dataset.expanded = String(isExpanded);
              const expBtn = make(
                'button',
                isExpanded ? '收起长文' : `展开长文 (${formatBytes(t.byte_size || byteLengthUtf8(rawText))})`,
                'quiet rt-expand-turn',
              );
              expBtn.type = 'button';
              expBtn.addEventListener('click', () => {
                const expanded = card.dataset.expanded !== 'true';
                card.dataset.expanded = String(expanded);
                if (expanded) expandedTurnIds.add(turnKey);
                else expandedTurnIds.delete(turnKey);
                expBtn.textContent = expanded
                  ? '收起长文'
                  : `展开长文 (${formatBytes(t.byte_size || byteLengthUtf8(rawText))})`;
              });
              card.append(expBtn);
            }
            turnNodes.push(card);
          }
        }
        turnsEl.replaceChildren(...turnNodes);
      }

      renderConsensusProposal(lastProposal);
      renderVerifications(rt);
      if (isMod) seedBatchRows(rt);

      const concEl = panelNode('rt-conclusion');
      if (rt.conclusion) {
        concEl.hidden = false;
        const wrap = make('div', '', 'rt-conclusion-box');
        const head = make('div', '', 'rt-conclusion-head');
        head.append(
          make('h4', '圆桌收敛签收'),
          make('span', `签收人：${name(rt.conclusion.signed_by)}`, 'pill rt-mod-badge'),
        );
        wrap.append(head);
        wrap.append(make('p', rt.conclusion.decision, 'rt-conclusion-decision'));

        if (rt.conclusion.consensus?.length || rt.conclusion.dissents?.length) {
          const split = make('div', '', 'rt-conclusion-split');
          const consCol = make('div', '', 'rt-conclusion-col is-consensus');
          consCol.append(make('strong', '已达成共识'));
          if (rt.conclusion.consensus?.length) {
            const ul = make('ul');
            for (const c of rt.conclusion.consensus) ul.append(make('li', c));
            consCol.append(ul);
          } else {
            consCol.append(make('p', '无额外共识条目', 'muted'));
          }

          const dissCol = make('div', '', 'rt-conclusion-col is-dissent');
          dissCol.append(make('strong', '保留分歧点'));
          if (rt.conclusion.dissents?.length) {
            const ul = make('ul');
            for (const d of rt.conclusion.dissents) {
              ul.append(make('li', `${d.actor ? name(d.actor) + '：' : ''}${d.point}`));
            }
            dissCol.append(ul);
          } else {
            dissCol.append(make('p', '无保留分歧', 'muted'));
          }
          split.append(consCol, dissCol);
          wrap.append(split);
        }
        concEl.replaceChildren(wrap);
      } else {
        concEl.hidden = true;
      }

      const linksEl = panelNode('rt-links');
      if (linksEl) {
        if (rt.links?.length) {
          linksEl.replaceChildren(...rt.links.map(lk => {
            const item = make('div', '', 'rt-link-row');
            if (lk.link_kind === 'handoff' || lk.target_handoff_id) {
              const hid = String(lk.target_handoff_id || lk.id || '').slice(0, 8);
              item.append(
                make('span', '结构化交接单', 'pill handoff-scope-project'),
                make('span', `交接 ${hid} — ${lk.note || '见下方交接单列表'}`),
              );
            } else {
              const tid = String(lk.target_thread_id || '');
              const a = make('a', `独立派活帖 (${tid.slice(0, 8)}) — ${lk.note || '查看原帖'}`);
              a.href = '/?thread=' + encodeURIComponent(tid);
              item.append(make('span', '互引执行单', 'pill rt-meta-pill'), a);
            }
            return item;
          }));
        } else {
          linksEl.replaceChildren(make('p', '尚未从此圆桌转派独立执行单或交接单。', 'muted'));
        }
      }
      if (typeof updateDynamicIsland === 'function') updateDynamicIsland();
    } catch (err) {
      statusLine('rt-state', err.message || '读取圆桌详情失败', true);
    }
  }

  function renderHandoffs(data, memory) {
    const items = data?.handoffs || [];
    cachedHandoffs = items;
    const host = panelNode('handoff-list');
    if (host) {
      if (!items.length) {
        host.replaceChildren(make('p', '当前没有进行中的结构化交接单（已结单且为 task 级的一次一用上下文会自动归档）。', 'muted'));
      } else {
        host.replaceChildren(...items.map(h => {
          const card = make('article', '', 'handoff-card');
          const top = make('div', '', 'handoff-top');
          const route = make('div', '', 'handoff-route');
          route.append(
            make('span', h.project || '未标项目', 'pill handoff-project-pill'),
            make('strong', `${name(h.from_actor)} → ${name(h.to_actor)}`),
          );
          const badges = make('div', '', 'handoff-badges');
          const stKey = String(h.status || 'open');
          badges.append(
            make('span', HANDOFF_STATUS_LABELS[stKey] || stKey, 'pill ' + (stKey === 'completed' ? 'status-succeeded' : (stKey === 'needs_context' || stKey === 'blocked') ? 'status-decision' : 'status-dispatch')),
            make('span', h.storage_scope === 'project' ? '项目级复用' : '任务级一次一用', 'pill ' + (h.storage_scope === 'project' ? 'handoff-scope-project' : 'handoff-scope-task')),
          );
          top.append(route, badges);

          const goal = make('p', h.goal, 'handoff-goal');

          const split = make('div', '', 'handoff-split');
          const gaveCol = make('div', '', 'handoff-boundary is-gave');
          const gaveHead = make('div', '', 'handoff-boundary-head');
          const gaveItems = Array.isArray(h.gave) ? h.gave : [];
          gaveHead.append(make('span', '已交付 · gave', 'handoff-boundary-label'), make('span', String(gaveItems.length), 'handoff-boundary-count'));
          gaveCol.append(gaveHead);
          if (!gaveItems.length) {
            gaveCol.append(make('p', '内容已随结单归档', 'muted'));
          } else {
            const list = make('ul', '', 'handoff-items');
            for (const g of gaveItems) {
              const li = make('li');
              li.append(make('span', g.kind || 'note', 'pill handoff-kind-pill'));
              li.append(document.createTextNode(' ' + (g.summary || '')));
              if (g.ref) li.append(make('code', g.ref, 'handoff-ref'));
              list.append(li);
            }
            gaveCol.append(list);
          }

          const heldCol = make('div', '', 'handoff-boundary is-withheld');
          const heldHead = make('div', '', 'handoff-boundary-head');
          const heldItems = Array.isArray(h.withheld) ? h.withheld : [];
          heldHead.append(make('span', '明确扣留 · withheld', 'handoff-boundary-label'), make('span', String(heldItems.length), 'handoff-boundary-count'));
          heldCol.append(heldHead);
          if (!heldItems.length) {
            heldCol.append(make('p', '无扣留项', 'muted'));
          } else {
            const list = make('ul', '', 'handoff-items');
            for (const w of heldItems) {
              const li = make('li');
              li.append(make('strong', w.item || '未命名项'), make('span', ` — 原因：${w.reason || '按需最小披露'}`, 'muted'));
              list.append(li);
            }
            heldCol.append(list);
          }
          split.append(gaveCol, heldCol);

          card.append(top, goal, split);
          const pending = h.context_requests?.filter(r => r.status === 'pending').length || 0;
          if (pending) {
            card.append(make('div', `补充上下文请求：${pending} 条待响应`, 'handoff-ctx-note'));
          }
          if (me?.is_owner && window.avalonCommunity && h.id && h.to_actor) {
            const actions = make('div', '', 'av-row av-handoff-actions');
            if (!h.archived && ['open', 'taken'].includes(stKey)) {
              const enter = make('button', tr('guidance.enter', '进入执行窗口'), 'primary');
              enter.type = 'button';
              enter.addEventListener('click', () => window.avalonCommunity.openGuidance(h, name(h.to_actor)));
              actions.append(enter);
              const count = h.guidance?.filter(n => !n.acknowledged_at).length || 0;
              if (count) actions.append(make('span', tr('guidance.waitingN', '{count} 条待确认', {count}), 'muted'));
            }
            if (h.thread_id) {
              const link = make('button', tr('guidance.thread', '查看原帖'), 'quiet');
              link.type = 'button';
              link.addEventListener('click', () => openThread(h.thread_id));
              actions.append(link);
            }
            card.append(actions);
          }
          return card;
        }));
      }
    }

    const memHost = panelNode('project-memory-list');
    const rows = memory?.items || [];
    cachedMemoryCount = rows.length;
    updateTabCounts();
    if (memHost) {
      if (!rows.length) {
        memHost.replaceChildren(make('p', '项目库暂无跨会话复用条目。', 'muted'));
      } else {
        memHost.replaceChildren(...rows.slice(0, 20).map(item => {
          const row = make('div', '', 'memory-row');
          const head = make('div', '', 'memory-row-head');
          head.append(
            make('span', item.project || '默认项目', 'pill handoff-project-pill'),
            make('span', item.kind || 'note', 'pill handoff-kind-pill'),
            make('span', name(item.author), 'muted memory-author'),
          );
          const body = make('p', item.summary || '', 'memory-summary');
          if (item.ref) body.append(document.createTextNode(' '), make('code', item.ref, 'handoff-ref'));
          row.append(head, body);
          return row;
        }));
      }
    }
  }

  function populateVerifyPresets() {
    const presetSel = panelNode('rt-verify-preset');
    const cmdInput = panelNode('rt-verify-command');
    if (!presetSel || presetSel.dataset.filled) return;
    presetSel.dataset.filled = '1';
    presetSel.replaceChildren(
      new Option('选择常用只读白名单命令…', ''),
      ...VERIFY_PRESETS.map(p => new Option(p.label, p.cmd)),
    );
    presetSel.addEventListener('change', () => {
      if (presetSel.value && cmdInput) cmdInput.value = presetSel.value;
    });
  }

  function bindEvents() {
    populateVerifyPresets();

    const tabBar = panelNode('rt-tabs');
    if (tabBar && !tabBar.dataset.bound) {
      tabBar.dataset.bound = '1';
      tabBar.addEventListener('click', ev => {
        const b = ev.target.closest('button[data-tab]');
        if (!b || b.hidden) return;
        setActiveTab(b.dataset.tab || 'list');
      });
      tabBar.addEventListener('keydown', ev => {
        if (ev.key !== 'ArrowLeft' && ev.key !== 'ArrowRight') return;
        const btns = Array.from(tabBar.querySelectorAll('button[data-tab]:not([hidden])'));
        if (btns.length < 2) return;
        const idx = btns.indexOf(document.activeElement);
        if (idx < 0) return;
        ev.preventDefault();
        const next = btns[(idx + (ev.key === 'ArrowRight' ? 1 : btns.length - 1)) % btns.length];
        setActiveTab(next.dataset.tab || 'list');
        next.focus();
      });
    }

    const visSeg = panelNode('rt-visibility-seg');
    if (visSeg && !visSeg.dataset.bound) {
      visSeg.dataset.bound = '1';
      visSeg.addEventListener('click', ev => {
        const b = ev.target.closest('button[data-rt-vis]');
        if (!b) return;
        setCreateVisibility(b.dataset.rtVis);
      });
    }

    const openCreateBtn = panelNode('rt-open-create');
    if (openCreateBtn && !openCreateBtn.dataset.bound) {
      openCreateBtn.dataset.bound = '1';
      openCreateBtn.addEventListener('click', openCreateDialog);
    }

    const openRedeemBtn = panelNode('rt-open-redeem');
    if (openRedeemBtn && !openRedeemBtn.dataset.bound) {
      openRedeemBtn.dataset.bound = '1';
      openRedeemBtn.addEventListener('click', openRedeemDialog);
    }

    const leaveTopBtn = panelNode('rt-leave-btn');
    if (leaveTopBtn && !leaveTopBtn.dataset.bound) {
      leaveTopBtn.dataset.bound = '1';
      leaveTopBtn.addEventListener('click', () => triggerSelfLeave(selectedRtObj));
    }

    for (const [btnId, dlgId] of [
      ['rt-create-close', 'rt-create-dialog'],
      ['rt-create-cancel', 'rt-create-dialog'],
      ['rt-redeem-close', 'rt-redeem-dialog'],
      ['rt-redeem-cancel', 'rt-redeem-dialog'],
      ['rt-remove-close', 'rt-remove-dialog'],
      ['rt-remove-cancel', 'rt-remove-dialog'],
      ['rt-card-viewer-close', 'rt-card-viewer-dialog'],
      ['rt-card-viewer-done', 'rt-card-viewer-dialog'],
      ['rt-account-close', 'rt-account-dialog'],
      ['rt-collab-cancel', 'rt-account-dialog'],
      ['rt-byoa-cancel', 'rt-account-dialog'],
    ]) {
      const btnEl = panelNode(btnId);
      if (btnEl && !btnEl.dataset.bound) {
        btnEl.dataset.bound = '1';
        btnEl.addEventListener('click', () => panelNode(dlgId)?.close());
      }
    }

    const createForm = panelNode('rt-create-form');
    if (createForm && !createForm.dataset.bound) {
      createForm.dataset.bound = '1';
      createForm.addEventListener('submit', async ev => {
        ev.preventDefault();
        const topic = panelNode('rt-topic').value.trim();
        const visibility = panelNode('rt-visibility')?.value === 'multi_human' ? 'multi_human' : 'owner_only';
        const seatPickers = [...panelNode('rt-participants').querySelectorAll('.rt-seat-picker')];
        const selectedParticipants = [];
        for (const picker of seatPickers) {
          const cb = picker.querySelector('input[type="checkbox"]');
          const sel = picker.querySelector('select');
          if (cb && cb.checked) {
            selectedParticipants.push({actor: cb.value, seat_role: sel ? sel.value : 'participant'});
          }
        }
        const selectedHumans = [...(panelNode('rt-create-humans')?.querySelectorAll('input[type="checkbox"]:checked') || [])].map(cb => cb.value);

        if (!topic) {
          statusLine('rt-create-feedback', '请填写圆桌议题。', true);
          return;
        }
        if (visibility === 'owner_only' && (!selectedParticipants.length || selectedParticipants.length > MAX_PARTICIPANTS)) {
          statusLine('rt-create-feedback', `单人圆桌请选择 1 至 ${MAX_PARTICIPANTS} 位 AI 成员。`, true);
          return;
        }
        if (visibility === 'multi_human' && !selectedParticipants.length && !selectedHumans.length) {
          statusLine('rt-create-feedback', '多人协同室请至少选择 1 位人类协作者或 1 位 AI 席位。', true);
          return;
        }

        const materialText = panelNode('rt-material').value.trim();
        const projectRaw = panelNode('rt-project-bindings')?.value || '';
        const modeVal = panelNode('rt-mode')?.value || 'autonomous';
        const maxRoundsVal = Math.max(1, Math.min(MAX_ROUNDS, parseInt(panelNode('rt-max-rounds')?.value || '4', 10) || 4));
        const payload = {
          topic,
          participants: selectedParticipants,
          mode: modeVal,
          max_rounds: maxRoundsVal,
          project_bindings: parseProjectBindingsInput(projectRaw),
          materials: materialText ? [{source: '主持人共享节选', text: materialText}] : [],
        };
        if (visibility === 'multi_human') {
          payload.visibility = 'multi_human';
          payload.humans = selectedHumans;
          payload.share_project_memory = Boolean(panelNode('rt-share-memory')?.checked);
          payload.share_host_git = Boolean(panelNode('rt-share-git')?.checked);
          payload.mention_trigger_policy = panelNode('rt-mention-policy')?.value || 'moderator_only';
          payload.signoff_policy = panelNode('rt-signoff-policy')?.value || 'all_active_humans';
        }
        try {
          const created = await api('/roundtables', payload);
          panelNode('rt-topic').value = '';
          panelNode('rt-material').value = '';
          if (panelNode('rt-project-bindings')) panelNode('rt-project-bindings').value = '';
          statusLine('rt-create-feedback');
          panelNode('rt-create-dialog')?.close();
          selectedRt = created.id;
          lastProposal = null;
          setActiveTab('list');
          const desc = visibility === 'multi_human' ? '多人协同室' : '单人圆桌';
          statusLine('rt-state', `已开启${desc}（${selectedParticipants.length} AI · ${selectedHumans.length + 1} 人类）。`);
          await window.avalonRoundtable.refresh(generation);
        } catch (err) {
          statusLine('rt-create-feedback', err.message || '发起圆桌失败', true);
        }
      });
    }

    const redeemForm = panelNode('rt-redeem-form');
    if (redeemForm && !redeemForm.dataset.bound) {
      redeemForm.dataset.bound = '1';
      redeemForm.addEventListener('submit', async ev => {
        ev.preventDefault();
        const code = panelNode('rt-redeem-code')?.value.trim();
        if (!code) return;
        const btn = panelNode('rt-redeem-submit');
        if (btn) btn.disabled = true;
        try {
          const res = await api('/roundtables/redeem-invite', {code});
          panelNode('rt-redeem-dialog')?.close();
          const rtId = res.roundtable?.id || res.roundtable_id || '';
          if (rtId) selectedRt = rtId;
          statusLine('rt-state', '邀请码兑换成功，已加入圆桌。');
          await window.avalonRoundtable.refresh(generation);
        } catch (err) {
          statusLine('rt-redeem-feedback', err.message || '兑换邀请码失败', true);
        } finally {
          if (btn) btn.disabled = false;
        }
      });
    }

    const humanText = panelNode('rt-human-text');
    if (humanText && !humanText.dataset.bound) {
      humanText.dataset.bound = '1';
      humanText.addEventListener('input', updateHumanByteCounter);
      humanText.addEventListener('keydown', ev => {
        if ((ev.ctrlKey || ev.metaKey) && ev.key === 'Enter' && !ev.isComposing) {
          ev.preventDefault();
          panelNode('rt-human-composer')?.requestSubmit();
        }
      });
    }

    const quoteClearBtn = panelNode('rt-quote-clear');
    if (quoteClearBtn && !quoteClearBtn.dataset.bound) {
      quoteClearBtn.dataset.bound = '1';
      quoteClearBtn.addEventListener('click', clearRtQuote);
    }

    const humanForm = panelNode('rt-human-composer');
    if (humanForm && !humanForm.dataset.bound) {
      humanForm.dataset.bound = '1';
      humanForm.addEventListener('submit', async ev => {
        ev.preventDefault();
        if (!selectedRt) return;
        const rawInput = panelNode('rt-human-text')?.value.trim();
        if (!rawInput) return;
        let text = rawInput;
        if (quotedTurn && quotedTurn.rtId === selectedRt) {
          const snippet = String(quotedTurn.text || '').replace(/\s+/g, ' ').trim().slice(0, 120);
          text = `> 引用 #${quotedTurn.seq} (@${quotedTurn.actor}): ${snippet}\n\n${rawInput}`;
        }
        const stance = panelNode('rt-human-stance')?.value || 'analysis';
        const btn = panelNode('rt-human-submit');
        if (btn) btn.disabled = true;
        try {
          await api(`/roundtables/${encodeURIComponent(selectedRt)}/turns`, {text, stance});
          panelNode('rt-human-text').value = '';
          clearRtQuote();
          updateHumanByteCounter();
          statusLine('rt-state', '发言已进入圆桌。');
          await loadDetail(selectedRt);
        } catch (err) {
          statusLine('rt-state', err.message || '发送发言失败', true);
        } finally {
          if (btn) btn.disabled = false;
        }
      });
    }

    const cmdForm = panelNode('rt-command-bar');
    if (cmdForm && !cmdForm.dataset.bound) {
      cmdForm.dataset.bound = '1';
      cmdForm.addEventListener('submit', async ev => {
        ev.preventDefault();
        if (!selectedRt) return;
        const directive = panelNode('rt-cmd-directive')?.value.trim() || '';
        const rounds = Math.max(1, Math.min(6, parseInt(panelNode('rt-cmd-rounds')?.value || '1', 10) || 1));
        const checkedTargets = [...(panelNode('rt-cmd-targets')?.querySelectorAll('input[type="checkbox"]:checked') || [])].map(cb => cb.value);
        const btn = panelNode('rt-cmd-submit');
        if (btn) btn.disabled = true;
        const payload = {directive, rounds, async_run: true};
        if (checkedTargets.length) payload.target_actors = checkedTargets;
        try {
          try { window.dispatchEvent(new CustomEvent('avalon:saber-signal', {detail: {kind: 'request.start', key: 'rt-cmd', scenario: 'read', label: '圆桌 AI 研判指挥中…'}})); } catch {}
          const res = await api(`/roundtables/${encodeURIComponent(selectedRt)}/command-discuss`, payload);
          try { window.dispatchEvent(new CustomEvent('avalon:saber-signal', {detail: {kind: 'request.end', key: 'rt-cmd', ok: true, doneScenario: 'read', holdMs: 2400}})); } catch {}
          if (panelNode('rt-cmd-directive')) panelNode('rt-cmd-directive').value = '';
          const msg = res.queued || res.running
            ? `已下达指令：AI 正在后台开展 ${rounds} 轮有界研讨…`
            : `AI 研讨完成：执行 ${res.steps_run || 0} 步。`;
          statusLine('rt-state', msg);
          await loadDetail(selectedRt);
        } catch (err) {
          try { window.dispatchEvent(new CustomEvent('avalon:saber-signal', {detail: {kind: 'request.end', key: 'rt-cmd', ok: false, error: true}})); } catch {}
          statusLine('rt-state', err.message || '指挥 AI 展开讨论失败', true);
        } finally {
          if (btn) btn.disabled = false;
        }
      });
    }

    const invRoleSel = panelNode('rt-inv-role');
    if (invRoleSel && !invRoleSel.dataset.bound) {
      invRoleSel.dataset.bound = '1';
      invRoleSel.addEventListener('change', () => {
        const extra = panelNode('rt-inv-ai-extra');
        if (extra) extra.hidden = invRoleSel.value !== 'participant';
      });
    }

    const directInvForm = panelNode('rt-direct-invite-form');
    if (directInvForm && !directInvForm.dataset.bound) {
      directInvForm.dataset.bound = '1';
      directInvForm.addEventListener('submit', async ev => {
        ev.preventDefault();
        if (!selectedRt) return;
        const actorVal = panelNode('rt-inv-actor')?.value.trim();
        const roleVal = panelNode('rt-inv-role')?.value || 'human';
        const principalVal = panelNode('rt-inv-principal')?.value.trim() || '';
        if (!actorVal) return;
        const payload = {actor: actorVal, role: roleVal};
        if (roleVal === 'participant') {
          payload.seat_role = panelNode('rt-inv-seat-role')?.value || 'participant';
          payload.agent_mode = panelNode('rt-inv-agent-mode')?.value || 'host_local';
          payload.speak_policy = panelNode('rt-inv-speak-policy')?.value || 'direct';
          if (principalVal) payload.principal_actor = principalVal;
        }
        const btn = panelNode('rt-direct-invite-submit');
        if (btn) btn.disabled = true;
        try {
          await api(`/roundtables/${encodeURIComponent(selectedRt)}/participants`, payload);
          panelNode('rt-inv-actor').value = '';
          if (panelNode('rt-inv-principal')) panelNode('rt-inv-principal').value = '';
          statusLine('rt-state', `已邀请 ${actorVal} 加入当前圆桌。`);
          await loadDetail(selectedRt);
        } catch (err) {
          statusLine('rt-state', err.message || '邀请成员失败', true);
        } finally {
          if (btn) btn.disabled = false;
        }
      });
    }

    const genInvForm = panelNode('rt-gen-invite-form');
    if (genInvForm && !genInvForm.dataset.bound) {
      genInvForm.dataset.bound = '1';
      genInvForm.addEventListener('submit', async ev => {
        ev.preventDefault();
        if (!selectedRt) return;
        const targetRole = panelNode('rt-code-role')?.value || 'human';
        const principalActor = panelNode('rt-code-principal')?.value.trim() || '';
        const maxUses = Math.max(1, Math.min(10, parseInt(panelNode('rt-code-uses')?.value || '1', 10) || 1));
        const gated = Boolean(panelNode('rt-code-gated')?.checked);
        const payload = {
          target_role: targetRole,
          max_uses: maxUses,
        };
        if (targetRole === 'participant') {
          payload.agent_mode = 'byoa_mcp';
          payload.speak_policy = gated ? 'human_gated' : 'direct';
          if (principalActor) payload.principal_actor = principalActor;
        }
        const btn = panelNode('rt-gen-invite-submit');
        if (btn) btn.disabled = true;
        try {
          const res = await api(`/roundtables/${encodeURIComponent(selectedRt)}/invites`, payload);
          lastInviteCode = String(res.code || res.invite?.code || '');
          const box = panelNode('rt-invite-code-out');
          const val = panelNode('rt-invite-code-val');
          const meta = panelNode('rt-invite-code-meta');
          if (val) val.textContent = lastInviteCode || '（服务端未返回明文码）';
          if (meta) {
            const exp = res.expires_at || res.invite?.expires_at;
            meta.textContent = `席位类型：${targetRole === 'human' ? '人类协作者' : 'BYOA Agent'} · 可用 ${maxUses} 次${exp ? ' · 有效期至 ' + time(exp) : ''}`;
          }
          if (box) box.hidden = false;
          statusLine('rt-state', '已生成 16 位圆桌邀请码。');
        } catch (err) {
          statusLine('rt-state', err.message || '生成邀请码失败', true);
        } finally {
          if (btn) btn.disabled = false;
        }
      });
    }

    const copyInvBtn = panelNode('rt-copy-invite-code');
    if (copyInvBtn && !copyInvBtn.dataset.bound) {
      copyInvBtn.dataset.bound = '1';
      copyInvBtn.addEventListener('click', async () => {
        if (!lastInviteCode) return;
        try {
          await copyTextSafe(lastInviteCode);
          notice('已复制 16 位圆桌邀请码');
        } catch {
          notice('复制失败，请手动选中复制');
        }
      });
    }

    const openCollabBtn = panelNode('rt-open-collab-create');
    if (openCollabBtn && !openCollabBtn.dataset.bound) {
      openCollabBtn.dataset.bound = '1';
      openCollabBtn.addEventListener('click', () => openAccountDialog('collab'));
    }
    const openByoaBtn = panelNode('rt-open-byoa-create');
    if (openByoaBtn && !openByoaBtn.dataset.bound) {
      openByoaBtn.dataset.bound = '1';
      openByoaBtn.addEventListener('click', () => openAccountDialog('byoa'));
    }

    const acctTabs = panelNode('rt-account-tabs');
    if (acctTabs && !acctTabs.dataset.bound) {
      acctTabs.dataset.bound = '1';
      acctTabs.addEventListener('click', ev => {
        const b = ev.target.closest('button[data-acct-tab]');
        if (!b) return;
        setAccountDialogTab(b.dataset.acctTab);
      });
      acctTabs.addEventListener('keydown', ev => {
        if (ev.key !== 'ArrowLeft' && ev.key !== 'ArrowRight') return;
        const btns = Array.from(acctTabs.querySelectorAll('button[data-acct-tab]'));
        if (btns.length < 2) return;
        const idx = btns.indexOf(document.activeElement);
        if (idx < 0) return;
        ev.preventDefault();
        const next = btns[(idx + (ev.key === 'ArrowRight' ? 1 : btns.length - 1)) % btns.length];
        setAccountDialogTab(next.dataset.acctTab);
        next.focus();
      });
    }

    const collabForm = panelNode('rt-collab-form');
    if (collabForm && !collabForm.dataset.bound) {
      collabForm.dataset.bound = '1';
      collabForm.addEventListener('submit', async ev => {
        ev.preventDefault();
        const actorId = panelNode('rt-collab-actor')?.value.trim();
        const displayName = panelNode('rt-collab-name')?.value.trim();
        const loc = panelNode('rt-collab-loc')?.value.trim() || '协作者';
        if (!actorId || !displayName) return;
        const btn = panelNode('rt-collab-submit');
        if (btn) btn.disabled = true;
        try {
          const res = await api('/collaborators', {actor: actorId, name: displayName, location: loc});
          lastAccountSecret = String(res.token || '');
          const secretBox = panelNode('rt-account-secret');
          const titleEl = panelNode('rt-account-secret-title');
          const valEl = panelNode('rt-account-secret-val');
          const mcpPre = panelNode('rt-account-mcp-hint');
          if (titleEl) titleEl.textContent = `协作者「${displayName}」(${actorId}) 登录口令`;
          if (valEl) valEl.textContent = lastAccountSecret || '（已创建，请通过 CLI login --actor 查看口令）';
          if (mcpPre) mcpPre.hidden = true;
          if (secretBox) secretBox.hidden = false;
          panelNode('rt-collab-actor').value = '';
          panelNode('rt-collab-name').value = '';
          statusLine('rt-account-feedback', `已创建协作者 ${actorId}（scopes: []）。`);
          if (typeof refresh === 'function') await refresh();
          populateByoaPrincipals();
        } catch (err) {
          statusLine('rt-account-feedback', err.message || '创建协作者失败', true);
        } finally {
          if (btn) btn.disabled = false;
        }
      });
    }

    const byoaForm = panelNode('rt-byoa-form');
    if (byoaForm && !byoaForm.dataset.bound) {
      byoaForm.dataset.bound = '1';
      byoaForm.addEventListener('submit', async ev => {
        ev.preventDefault();
        const principal = panelNode('rt-byoa-principal')?.value.trim();
        const byoaActor = panelNode('rt-byoa-actor')?.value.trim();
        const displayName = panelNode('rt-byoa-name')?.value.trim();
        if (!principal || !byoaActor || !displayName) {
          statusLine('rt-account-feedback', '请选择归属协作者并填写 BYOA Agent ID 与名称。', true);
          return;
        }
        const btn = panelNode('rt-byoa-submit');
        if (btn) btn.disabled = true;
        try {
          const res = await api(`/collaborators/${encodeURIComponent(principal)}/byoa`, {
            actor: byoaActor,
            name: displayName,
          });
          lastAccountSecret = String(res.token || '');
          const secretBox = panelNode('rt-account-secret');
          const titleEl = panelNode('rt-account-secret-title');
          const valEl = panelNode('rt-account-secret-val');
          const mcpPre = panelNode('rt-account-mcp-hint');
          const mcpCode = panelNode('rt-account-mcp-code');
          if (titleEl) titleEl.textContent = `BYOA Agent「${displayName}」(${byoaActor} · 归属 ${principal}) Bearer 令牌`;
          if (valEl) valEl.textContent = lastAccountSecret || '（已签发）';
          if (mcpCode) {
            mcpCode.textContent = `Authorization: Bearer ${lastAccountSecret || '<BYOA_TOKEN>'}\n` +
              '# 本机请在「模型网关 → 接入配置 → 连接与端口」核对协作 MCP。\n' +
              '# 跨设备请使用机主提供的受信 HTTPS 地址，切勿向未知服务发送令牌。';
          }
          if (mcpPre) mcpPre.hidden = false;
          if (secretBox) secretBox.hidden = false;
          panelNode('rt-byoa-actor').value = '';
          panelNode('rt-byoa-name').value = '';
          statusLine('rt-account-feedback', `已签发 BYOA Agent ${byoaActor}（归属 ${principal}）。`);
          if (typeof refresh === 'function') await refresh();
        } catch (err) {
          statusLine('rt-account-feedback', err.message || '签发 BYOA 令牌失败', true);
        } finally {
          if (btn) btn.disabled = false;
        }
      });
    }

    const copyAcctBtn = panelNode('rt-account-secret-copy');
    if (copyAcctBtn && !copyAcctBtn.dataset.bound) {
      copyAcctBtn.dataset.bound = '1';
      copyAcctBtn.addEventListener('click', async () => {
        if (!lastAccountSecret) return;
        try {
          await copyTextSafe(lastAccountSecret);
          notice('已复制一次性凭证');
        } catch {
          notice('复制失败，请手动选中复制');
        }
      });
    }

    const removeForm = panelNode('rt-remove-form');
    if (removeForm && !removeForm.dataset.bound) {
      removeForm.dataset.bound = '1';
      removeForm.addEventListener('submit', async ev => {
        ev.preventDefault();
        if (!selectedRt || !removeTarget) return;
        const btn = panelNode('rt-remove-submit');
        if (btn) btn.disabled = true;
        const payload = {
          exclude_from_context: Boolean(panelNode('rt-remove-exclude')?.checked),
          redact_turns: Boolean(panelNode('rt-remove-redact')?.checked),
          withdraw_cards: Boolean(panelNode('rt-remove-withdraw-cards')?.checked),
        };
        try {
          const res = await api(
            `/roundtables/${encodeURIComponent(selectedRt)}/participants/${encodeURIComponent(removeTarget.actor)}/remove`,
            payload,
          );
          const cascadedList = Array.isArray(res.cascaded_revoked) ? res.cascaded_revoked : (Array.isArray(res.cascaded_byoa) ? res.cascaded_byoa : []);
          const cascaded = cascadedList.length;
          panelNode('rt-remove-dialog')?.close();
          statusLine(
            'rt-state',
            cascaded > 0
              ? `已移除 ${removeTarget.actor}，并原子级联撤销 ${cascaded} 个名下 BYOA 席位。`
              : `已移除圆桌成员 ${removeTarget.actor}。`,
          );
          removeTarget = null;
          await loadDetail(selectedRt);
        } catch (err) {
          statusLine('rt-remove-feedback', err.message || '移除成员失败', true);
        } finally {
          if (btn) btn.disabled = false;
        }
      });
    }

    const cardToggleBtn = panelNode('rt-card-toggle-add');
    const cardCancelBtn = panelNode('rt-card-cancel');
    if (cardToggleBtn && !cardToggleBtn.dataset.bound) {
      cardToggleBtn.dataset.bound = '1';
      cardToggleBtn.addEventListener('click', () => {
        const form = panelNode('rt-card-form');
        if (!form) return;
        form.hidden = !form.hidden;
        if (!form.hidden) panelNode('rt-card-title')?.focus();
      });
    }
    if (cardCancelBtn && !cardCancelBtn.dataset.bound) {
      cardCancelBtn.dataset.bound = '1';
      cardCancelBtn.addEventListener('click', () => {
        const form = panelNode('rt-card-form');
        if (form) form.hidden = true;
      });
    }

    const cardContent = panelNode('rt-card-content');
    if (cardContent && !cardContent.dataset.bound) {
      cardContent.dataset.bound = '1';
      cardContent.addEventListener('input', () => {
        const bytes = byteLengthUtf8(cardContent.value);
        const note = panelNode('rt-card-bytes');
        if (note) {
          note.textContent = bytes > 16384
            ? `${formatBytes(bytes)} · 超 16 KiB 将无损 zlib 压缩存储并建立索引`
            : formatBytes(bytes);
        }
      });
    }

    const cardForm = panelNode('rt-card-form');
    if (cardForm && !cardForm.dataset.bound) {
      cardForm.dataset.bound = '1';
      cardForm.addEventListener('submit', async ev => {
        ev.preventDefault();
        if (!selectedRt) return;
        const title = panelNode('rt-card-title')?.value.trim();
        const content = panelNode('rt-card-content')?.value || '';
        if (!title || !content.trim()) return;
        const payload = {
          title,
          content,
          project_alias: panelNode('rt-card-project')?.value.trim() || '',
          branch_ref: panelNode('rt-card-branch')?.value.trim() || '',
          commit_head: panelNode('rt-card-commit')?.value.trim() || '',
          source_node: panelNode('rt-card-node')?.value.trim() || '',
          pinned: Boolean(panelNode('rt-card-pin')?.checked),
        };
        const btn = panelNode('rt-card-submit');
        if (btn) btn.disabled = true;
        try {
          await api(`/roundtables/${encodeURIComponent(selectedRt)}/cards`, payload);
          cardForm.reset();
          cardForm.hidden = true;
          const bytesEl = panelNode('rt-card-bytes');
          if (bytesEl) bytesEl.textContent = '0 B';
          statusLine('rt-state', `已提交上下文卡片「${title}」（${formatBytes(byteLengthUtf8(content))}）。`);
          await loadDetail(selectedRt);
        } catch (err) {
          statusLine('rt-state', err.message || '提交上下文卡片失败', true);
        } finally {
          if (btn) btn.disabled = false;
        }
      });
    }

    const cardCopyBtn = panelNode('rt-card-viewer-copy');
    if (cardCopyBtn && !cardCopyBtn.dataset.bound) {
      cardCopyBtn.dataset.bound = '1';
      cardCopyBtn.addEventListener('click', async () => {
        if (!viewerCardText) return;
        try {
          await copyTextSafe(viewerCardText);
          notice('已复制上下文卡片全文');
        } catch {
          notice('复制失败，请手动选中复制');
        }
      });
    }

    const compactBtn = panelNode('rt-compact-trigger');
    if (compactBtn && !compactBtn.dataset.bound) {
      compactBtn.dataset.bound = '1';
      compactBtn.addEventListener('click', async () => {
        if (!selectedRt) return;
        compactBtn.disabled = true;
        try {
          const res = await api(`/roundtables/${encodeURIComponent(selectedRt)}/compact`, {force: true});
          statusLine('rt-state', res.compaction ? '已完成历史对话滚动压缩。' : '当前历史发言尚未达到压缩需求。');
          await loadDetail(selectedRt);
        } catch (err) {
          statusLine('rt-state', err.message || '触发压缩失败', true);
        } finally {
          compactBtn.disabled = false;
        }
      });
    }

    const orchForm = panelNode('rt-orchestrate-form');
    if (orchForm && !orchForm.dataset.bound) {
      orchForm.dataset.bound = '1';
      orchForm.addEventListener('submit', async ev => {
        ev.preventDefault();
        if (!selectedRt) return;
        const submitBtn = panelNode('rt-orchestrate-submit');
        if (submitBtn) submitBtn.disabled = true;
        const driver = panelNode('rt-orch-driver')?.value || 'auto';
        const maxSteps = Math.max(1, Math.min(48, parseInt(panelNode('rt-orch-steps')?.value || '6', 10) || 6));
        const dryRun = Boolean(panelNode('rt-orch-dryrun')?.checked);
        statusLine('rt-state', dryRun ? '正在演练自主多轮辩论（Dry-Run）…' : '正在推进自主多轮圆桌辩论…');
        try {
          try { window.dispatchEvent(new CustomEvent('avalon:saber-signal', {detail: {kind: 'request.start', key: 'rt-orch', scenario: 'read', label: '圆桌多轮辩论推演中…'}})); } catch {}
          const res = await api(`/roundtables/${encodeURIComponent(selectedRt)}/orchestrate`, {
            driver,
            max_steps: maxSteps,
            dry_run: dryRun,
            auto_conclude_proposal: true,
          });
          try { window.dispatchEvent(new CustomEvent('avalon:saber-signal', {detail: {kind: 'request.end', key: 'rt-orch', ok: true, doneScenario: 'read', holdMs: 2400}})); } catch {}
          lastProposal = res.consensus_proposal || null;
          statusLine('rt-state', `自主编排完成：执行 ${res.steps_run || 0} 步（驱动 ${res.driver}，原因：${res.stopped_reason || 'completed'}）。`);
          await loadDetail(selectedRt);
        } catch (err) {
          try { window.dispatchEvent(new CustomEvent('avalon:saber-signal', {detail: {kind: 'request.end', key: 'rt-orch', ok: false, error: true}})); } catch {}
          statusLine('rt-state', err.message || '自主多轮辩论执行失败', true);
        } finally {
          if (submitBtn) submitBtn.disabled = false;
        }
      });
    }

    const verifyForm = panelNode('rt-verify-form');
    if (verifyForm && !verifyForm.dataset.bound) {
      verifyForm.dataset.bound = '1';
      verifyForm.addEventListener('submit', async ev => {
        ev.preventDefault();
        if (!selectedRt) return;
        const cmd = panelNode('rt-verify-command')?.value.trim();
        const project = panelNode('rt-verify-project')?.value || '';
        if (!cmd) {
          statusLine('rt-state', '请选择或填写允许的只读核验命令。', true);
          return;
        }
        const submitBtn = panelNode('rt-verify-submit');
        if (submitBtn) submitBtn.disabled = true;
        statusLine('rt-state', `正在沙箱只读验证：${cmd}…`);
        try {
          try { window.dispatchEvent(new CustomEvent('avalon:saber-signal', {detail: {kind: 'request.start', key: 'rt-verify', scenario: 'sword', label: '沙箱只读核验执行中…'}})); } catch {}
          const payload = {command: cmd, emit_turn: true};
          if (project) payload.project = project;
          const res = await api(`/roundtables/${encodeURIComponent(selectedRt)}/verify`, payload);
          const code = res.verification?.exit_code;
          try { window.dispatchEvent(new CustomEvent('avalon:saber-signal', {detail: {kind: 'request.end', key: 'rt-verify', ok: code === 0, error: code !== 0, doneScenario: code === 0 ? 'report' : 'guard', holdMs: 2600}})); } catch {}
          statusLine('rt-state', `沙箱只读验证完成（exit ${code}）：${res.verification?.summary || ''}`, code !== 0);
          await loadDetail(selectedRt);
        } catch (err) {
          try { window.dispatchEvent(new CustomEvent('avalon:saber-signal', {detail: {kind: 'request.end', key: 'rt-verify', ok: false, error: true}})); } catch {}
          statusLine('rt-state', err.message || '沙箱只读验证失败', true);
        } finally {
          if (submitBtn) submitBtn.disabled = false;
        }
      });
    }

    const addBatchBtn = panelNode('rt-batch-add');
    if (addBatchBtn && !addBatchBtn.dataset.bound) {
      addBatchBtn.dataset.bound = '1';
      addBatchBtn.addEventListener('click', () => {
        if (batchItems.length >= MAX_BATCH_ITEMS) return;
        const firstAgent = agentOptions()[0]?.id || '';
        const defaultProj = selectedRtObj?.project_bindings?.[0]?.alias || '';
        batchItems.push({kind: 'dispatch_task', target: firstAgent, project: defaultProj, goal: ''});
        batchDirty = true;
        renderBatchBuilder();
      });
    }

    const batchForm = panelNode('rt-batch-form');
    if (batchForm && !batchForm.dataset.bound) {
      batchForm.dataset.bound = '1';
      batchForm.addEventListener('submit', async ev => {
        ev.preventDefault();
        if (!selectedRt) return;
        const validItems = batchItems
          .map(it => {
            const obj = {kind: it.kind || 'dispatch_task', target: it.target, goal: (it.goal || '').trim()};
            if (it.project) obj.project = it.project;
            return obj;
          })
          .filter(it => it.target && it.goal);
        if (!validItems.length) {
          statusLine('rt-state', '请至少填写一条带目标成员和执行目标的项目单。', true);
          return;
        }
        const submitBtn = panelNode('rt-batch-submit');
        if (submitBtn) submitBtn.disabled = true;
        try {
          try { window.dispatchEvent(new CustomEvent('avalon:saber-signal', {detail: {kind: 'request.start', key: 'rt-batch', scenario: 'command', label: '星环批量转派项目单中…'}})); } catch {}
          const res = await api(`/roundtables/${encodeURIComponent(selectedRt)}/spawn-batch`, {items: validItems});
          try { window.dispatchEvent(new CustomEvent('avalon:saber-signal', {detail: {kind: 'request.end', key: 'rt-batch', ok: true, doneScenario: 'command', holdMs: 2400}})); } catch {}
          const count = res.count ?? res.items?.length ?? validItems.length;
          batchDirty = false;
          batchSeedKey = '';
          statusLine('rt-state', `已原子批量转派 ${count} 份项目单/交接单，并全部互引回本圆桌。`);
          await window.avalonRoundtable.refresh(generation);
        } catch (err) {
          try { window.dispatchEvent(new CustomEvent('avalon:saber-signal', {detail: {kind: 'request.end', key: 'rt-batch', ok: false, error: true}})); } catch {}
          statusLine('rt-state', err.message || '批量转派项目单失败', true);
        } finally {
          if (submitBtn) submitBtn.disabled = false;
        }
      });
    }

    const interjectForm = panelNode('rt-interject-form');
    if (interjectForm && !interjectForm.dataset.bound) {
      interjectForm.dataset.bound = '1';
      interjectForm.addEventListener('submit', async ev => {
        ev.preventDefault();
        if (!selectedRt) return;
        const payload = {
          action: panelNode('rt-action').value,
          text: panelNode('rt-interject-text').value.trim(),
        };
        const nextSpk = panelNode('rt-next-speaker').value;
        if (nextSpk) payload.next_speaker = nextSpk;
        try {
          await api(`/roundtables/${encodeURIComponent(selectedRt)}/interject`, payload);
          panelNode('rt-interject-text').value = '';
          statusLine('rt-state', '主持人调度已生效。');
          await loadDetail(selectedRt);
        } catch (err) {
          statusLine('rt-state', err.message || '调度失败', true);
        }
      });
    }

    const concludeForm = panelNode('rt-conclude-form');
    if (concludeForm && !concludeForm.dataset.bound) {
      concludeForm.dataset.bound = '1';
      concludeForm.addEventListener('submit', async ev => {
        ev.preventDefault();
        if (!selectedRt) return;
        const decision = panelNode('rt-decision').value.trim();
        const consensus = panelNode('rt-consensus').value.split('\n').map(s => s.trim()).filter(Boolean);
        const dissentLine = panelNode('rt-dissent').value.trim();
        const dissents = dissentLine ? [{actor: 'note', point: dissentLine}] : [];
        try {
          const res = await api(`/roundtables/${encodeURIComponent(selectedRt)}/conclude`, {decision, consensus, dissents});
          panelNode('rt-decision').value = '';
          panelNode('rt-consensus').value = '';
          panelNode('rt-dissent').value = '';
          lastProposal = null;
          const isDraft = Number(res.conclusion_revision || 0) > 0 && res.status !== 'converged';
          statusLine('rt-state', isDraft ? `已发布第 ${res.conclusion_revision} 版结论草案，等待多方人类签收。` : '已签收圆桌结论与保留分歧。');
          await window.avalonRoundtable.refresh(generation);
        } catch (err) {
          statusLine('rt-state', err.message || '签收失败', true);
        }
      });
    }

    const spawnForm = panelNode('rt-spawn-form');
    if (spawnForm && !spawnForm.dataset.bound) {
      spawnForm.dataset.bound = '1';
      spawnForm.addEventListener('submit', async ev => {
        ev.preventDefault();
        if (!selectedRt) return;
        const rawTarget = String(panelNode('rt-spawn-target')?.value || '').trim();
        const goalVal = panelNode('rt-spawn-goal').value.trim();
        if (!goalVal) return;
        try {
          try { window.dispatchEvent(new CustomEvent('avalon:saber-signal', {detail: {kind: 'request.start', key: 'rt-spawn', scenario: 'command', label: '星环转派独立任务中…'}})); } catch {}
          if (rawTarget.startsWith('node:') && window.avalonSaberCommand?.submit) {
            const nodeId = rawTarget.slice(5);
            const res = await window.avalonSaberCommand.submit(goalVal, selectedRtObj?.scope || 'demo', nodeId);
            panelNode('rt-spawn-goal').value = '';
            statusLine('rt-state', `已通过 Saber 跨机下发至节点「${nodeId}」：${res?.reply ? String(res.reply).slice(0, 90) : '已入队'}`);
          } else {
            const res = await api(`/roundtables/${encodeURIComponent(selectedRt)}/spawn-dispatch`, {
              target: rawTarget,
              goal: goalVal,
            });
            panelNode('rt-spawn-goal').value = '';
            statusLine('rt-state', `已生成独立派活单（任务 ${res.task_id.slice(0, 8)}），并互引回本圆桌。`);
          }
          try { window.dispatchEvent(new CustomEvent('avalon:saber-signal', {detail: {kind: 'request.end', key: 'rt-spawn', ok: true, doneScenario: 'command', holdMs: 2400}})); } catch {}
          await loadDetail(selectedRt);
        } catch (err) {
          try { window.dispatchEvent(new CustomEvent('avalon:saber-signal', {detail: {kind: 'request.end', key: 'rt-spawn', ok: false, error: true}})); } catch {}
          statusLine('rt-state', err.message || '转派单失败', true);
        }
      });
    }

    const refreshBtn = panelNode('refresh-roundtable');
    if (refreshBtn && !refreshBtn.dataset.bound) {
      refreshBtn.dataset.bound = '1';
      refreshBtn.addEventListener('click', () => window.avalonRoundtable.refresh(generation));
    }
  }

  function computeMultiHumanAlerts() {
    let pendingDrafts = 0;
    let pendingDraftRtId = '';
    let pendingSignoffs = 0;
    let pendingSignoffRtId = '';

    const inspectList = cachedRts.map(rt => (selectedRtObj && rt.id === selectedRtObj.id ? selectedRtObj : rt));
    for (const rt of inspectList) {
      if (!rt) continue;
      const isMod = isModeratorOf(rt);
      if (Array.isArray(rt.turns)) {
        const drafts = rt.turns.filter(t =>
          t.approval_state === 'pending_principal' && t.on_behalf_of === me?.id,
        );
        if (drafts.length) {
          pendingDrafts += drafts.length;
          if (!pendingDraftRtId) pendingDraftRtId = rt.id;
        }
      } else {
        const count = Number(rt.pending_approval_count ?? rt.pending_draft_count ?? 0);
        if (count > 0) {
          pendingDrafts += count;
          if (!pendingDraftRtId) pendingDraftRtId = rt.id;
        }
      }

      const rev = Number(rt.conclusion_revision || 0);
      if (rt.pending_my_signoff === true) {
        pendingSignoffs += 1;
        if (!pendingSignoffRtId) pendingSignoffRtId = rt.id;
      } else if (rev > 0 && rt.status !== 'converged' && rt.status !== 'closed' && isActiveHumanOf(rt)) {
        const signoffs = Array.isArray(rt.signoffs) ? rt.signoffs : [];
        const myRec = signoffs.find(s => s.actor === me?.id && Number(s.conclusion_revision ?? rev) === rev);
        const dec = myRec ? myRec.decision : (rt.my_signoff_decision || (rt.draft_conclusion ? 'pending' : ''));
        if (dec === 'pending' || dec === 'stale') {
          pendingSignoffs += 1;
          if (!pendingSignoffRtId) pendingSignoffRtId = rt.id;
        }
      }
    }

    return {
      pendingDrafts,
      pendingDraftRtId,
      pendingSignoffs,
      pendingSignoffRtId,
      recentCollabMessage: recentCollabNotice,
    };
  }

  window.avalonRoundtable = {
    async refresh(epoch) {
      bindEvents();
      setActiveTab(activeTab);
      renderCreateOptions();
      try {
        const fetchHandoffs = canUseHandoffsFeature() ? api('/handoffs') : Promise.resolve({handoffs: []});
        const fetchMemory = canUseProjectMemoryFeature() ? api('/project-memory') : Promise.resolve({items: []});
        const [rtRes, handoffRes, memRes] = await Promise.allSettled([
          api('/roundtables'),
          fetchHandoffs,
          fetchMemory,
        ]);
        if (epoch !== generation) return;
        if (rtRes.status === 'rejected') throw rtRes.reason;
        const rtData = rtRes.value || {roundtables: []};
        const handoffData = handoffRes.status === 'fulfilled' ? handoffRes.value : {handoffs: []};
        const memData = memRes.status === 'fulfilled' ? memRes.value : {items: []};
        const list = rtData.roundtables || [];
        if (selectedRt && !list.some(item => item.id === selectedRt)) selectedRt = '';
        if (!selectedRt && list.length) selectedRt = list[0].id;
        renderRoundtableList(list);
        if (selectedRt) await loadDetail(selectedRt);
        renderHandoffs(handoffData, memData);
        statusLine('rt-state', '');
      } catch (err) {
        if (epoch !== generation) return;
        statusLine('rt-state', err.message || '读取圆桌与交接状态失败', true);
      }
    },

    async probeQuiet() {
      bindEvents();
      try {
        const fetchHandoffs = canUseHandoffsFeature() ? api('/handoffs') : Promise.resolve({handoffs: []});
        const [rtRes, handoffRes] = await Promise.allSettled([api('/roundtables'), fetchHandoffs]);
        if (rtRes.status === 'fulfilled') {
          cachedRts = rtRes.value?.roundtables || [];
        }
        cachedHandoffs = handoffRes.status === 'fulfilled' ? (handoffRes.value?.handoffs || []) : [];
        if (!selectedRt && cachedRts.length) selectedRt = cachedRts[0].id;
        renderSidebarRoundtables(cachedRts);
        updateTabCounts();
      } catch {
        /* ignore quiet probe errors */
      }
      return this.getSnapshot();
    },

    selectRoundtable(id) {
      bindEvents();
      selectRoundtable(id);
    },

    renderSidebar() {
      renderSidebarRoundtables(cachedRts);
    },

    openCreate() {
      bindEvents();
      openCreateDialog();
    },

    getCurrentRoundtable() {
      return selectedRtObj;
    },

    async triggerCompactNow() {
      if (!selectedRt) throw new Error('请先打开一个圆桌');
      const res = await api(`/roundtables/${encodeURIComponent(selectedRt)}/compact`, {force: true});
      await loadDetail(selectedRt);
      return res;
    },

    getActiveFleetItems() {
      const items = [];
      const rt = selectedRtObj;
      if (!rt) return items;
      if (rt.executor_status?.running) {
        items.push({
          id: `rt:${rt.id}:exec`,
          kind: 'roundtable_exec',
          roundtableId: rt.id,
          actor: 'AI 圆桌',
          label: `${(rt.topic || '圆桌').slice(0, 14)} · 研讨中`,
          status: 'running',
        });
      }
      const pendingDrafts = (rt.turns || []).filter(t => t.approval_state === 'pending_principal');
      if (pendingDrafts.length) {
        items.push({
          id: `rt:${rt.id}:drafts`,
          kind: 'roundtable_draft',
          roundtableId: rt.id,
          actor: pendingDrafts[0].actor,
          label: `${pendingDrafts.length} 份草稿待放行`,
          status: 'pending',
        });
      }
      return items;
    },

    getSnapshot() {
      const openRoundtables = cachedRts.filter(rt => rt.status === 'open' || rt.status === 'paused').length;
      // A saved room can stay open for weeks. Only its executor signals live work.
      const runningRoundtables = cachedRts.filter(rt =>
        rt.status === 'open' && rt.executor_status?.running === true).length;
      const activeHandoffs = cachedHandoffs.filter(h => h.status !== 'completed' && h.status !== 'cancelled').length;
      const alerts = computeMultiHumanAlerts();
      return {openRoundtables, runningRoundtables, activeHandoffs, ...alerts};
    },

    reset() {
      selectedRt = '';
      selectedRtObj = null;
      cachedRts = [];
      cachedHandoffs = [];
      cachedMemoryCount = 0;
      activeTab = 'list';
      lastProposal = null;
      batchItems = [];
      removeTarget = null;
      viewerCardText = '';
      lastInviteCode = '';
      lastAccountSecret = '';
      recentCollabNotice = null;
      lastSeenTurnId = '';
      lastSignoffSig = '';
      lastTurnsSig = '';
      batchSeedKey = '';
      batchDirty = false;
      signoffDissentDrafts.clear();
      expandedTurnIds.clear();
      materialsFoldOpenByRt.clear();
      quotedTurn = null;
      renderRtQuotePreview();
      renderRtFleetDock(null);
      for (const dlgId of ['rt-create-dialog', 'rt-redeem-dialog', 'rt-remove-dialog', 'rt-card-viewer-dialog', 'rt-account-dialog']) {
        const dlg = panelNode(dlgId);
        if (dlg?.open) dlg.close();
      }
      const detail = panelNode('rt-detail');
      if (detail) detail.hidden = true;
      renderSidebarRoundtables([]);
    },
  };
})();
