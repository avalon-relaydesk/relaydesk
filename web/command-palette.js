'use strict';

/* Avalon v3.5 Command Palette (Ctrl+K) Module (web/command-palette.js)
 * Extracted from web/app.js. Supports general search, `>` executable actions,
 * `@` local/cross-machine node Agent routing, and Desktop Shell preferences.
 * Strict CSP compliant: DOM API only, zero inline styles, zero raw HTML.
 */
(() => {
  let cmdItems = [];
  let cmdSelectedIndex = 0;
  let bound = false;

  function bridge() {
    return window.avalonAppBridge || {};
  }

  function byId(id) {
    return document.getElementById(id);
  }

  function makeEl(tag, text, cls) {
    const fn = bridge().el;
    if (typeof fn === 'function') return fn(tag, text, cls);
    const node = document.createElement(tag);
    if (text !== undefined && text !== null) node.textContent = String(text);
    if (cls) node.className = cls;
    return node;
  }

  function getMe() {
    return typeof bridge().getMe === 'function' ? bridge().getMe() : (typeof me !== 'undefined' ? me : null);
  }

  function getView() {
    return typeof bridge().getView === 'function' ? bridge().getView() : (typeof view !== 'undefined' ? view : 'discussion');
  }

  function getThread() {
    return typeof bridge().getThread === 'function' ? bridge().getThread() : (typeof thread !== 'undefined' ? thread : null);
  }

  function getThreads() {
    const list = typeof bridge().getThreads === 'function' ? bridge().getThreads() : (typeof threads !== 'undefined' ? threads : []);
    return Array.isArray(list) ? list : [];
  }

  function getColorScheme() {
    return typeof bridge().getColorScheme === 'function'
      ? bridge().getColorScheme()
      : (document.documentElement.dataset.colorScheme || 'dark');
  }

  function getFederatedNodes() {
    const list = typeof bridge().getFederatedNodes === 'function'
      ? bridge().getFederatedNodes()
      : (typeof saberFederatedNodes !== 'undefined' ? saberFederatedNodes : []);
    return Array.isArray(list) ? list : [];
  }

  function getLocalNodeId() {
    return typeof bridge().getLocalNodeId === 'function'
      ? bridge().getLocalNodeId()
      : (typeof saberLocalNodeId !== 'undefined' ? saberLocalNodeId : '');
  }

  function notify(msg) {
    const fn = bridge().notice || (typeof notice === 'function' ? notice : null);
    if (fn) fn(msg);
  }

  function fmtTime(val) {
    const fn = bridge().time || (typeof time === 'function' ? time : null);
    return fn ? fn(val) : String(val || '');
  }

  // Settings only opens an existing, permitted destination. It never starts a
  // probe, changes a preference, pairs a device or writes a client file.
  function collectSettings(query) {
    const b = bridge();
    const profile = getMe();
    if (!profile) return [];
    const full = !b.isRoundtableOnlyUser?.(profile);
    const items = [];
    const add = (group, title, subtitle, tag, run) => items.push({group, title, subtitle, tag, run});
    const visible = id => byId(id)?.hidden === false;
    const go = id => () => { if (visible(id)) byId(id).click(); };
    const model = tab => () => {
      if (!getMe()?.features?.gateway || !visible('gateway-nav')) return;
      b.setView('gateway');
      window.avalonGateway?.openTab(tab);
    };
    add('工作台', '外观与主题', '浅色、深色、背景与视觉偏好', '外观', () => b.toggleAppearancePopover?.());
    if (full && window.AvalonNavPreferences) {
      add('工作台', '导航个性化', '调整分组顺序、固定常用入口或恢复默认', '侧栏', () => window.AvalonNavPreferences.open());
    }
    if (full && profile.is_owner && visible('side-pair-btn')) {
      add('工作台', '多端配对', '连接其他设备，查看配对方式', '设备', go('side-pair-btn'));
    }
    if (full && visible('grants-nav')) {
      add('工作台', '成员授权', '成员、委托范围与协作策略', '权限', go('grants-nav'));
    }
    if (full && profile.features?.workspace_data && visible('connections-nav')) {
      add('接入', '互联状态', '设备心跳、服务端口、同步与回执', '系统', go('connections-nav'));
    }
    if (full && profile.features?.agents && visible('agents-nav')) {
      add('接入', 'Agent 接入', '预览各客户端的 MCP 和模型配置', 'Agent', go('agents-nav'));
    }
    if (full && profile.features?.gateway && visible('gateway-nav')) {
      add('接入', '连接与端口', '查看工作台、模型 API、MCP 的接入地址', '网关', model('connect'));
      add('接入', '供应商与路由', '配置模型接口与上游', '模型', model('providers'));
      add('接入', '密钥与权限', '签发独立密钥，设置路由范围与预算', '模型', model('keys'));
      add('隐私与用量', '隐私脱敏', '检查请求中的敏感内容，管理处理策略', '隐私', model('privacy'));
      add('隐私与用量', '用量与日志', '查看本机网关调用明细', '观测', model('activity'));
    }
    if (full && profile.features?.allowances && visible('allowances-nav')) {
      add('隐私与用量', '订阅额度', '管理本机只读统计和上下文分析', '观测', go('allowances-nav'));
    }
    if (full && window.AvalonExtensions?.allowed()) {
      add('扩展', '已安装插件', '调整工作台页面、侧栏组件和供应商模板', '插件', () => window.AvalonExtensions.open('installed'));
    }
    if (full && profile.is_owner && window.avalonPartnerships) {
      add('社区', '合作与赞助', '品牌展示、广告赞助与技术合作 · Partnerships', '邮件', () => window.avalonPartnerships.open());
    }
    const q = String(query || '').trim().toLowerCase();
    return items.filter(item => [item.title, item.subtitle, item.tag, item.group].join(' ').toLowerCase().includes(q));
  }

  function collectCommands(query) {
    const b = bridge();
    const curMe = getMe();
    const curView = getView();
    const curThread = getThread();
    const curThreads = getThreads();
    const curScheme = getColorScheme();
    const fedNodes = getFederatedNodes();
    const localNodeId = getLocalNodeId();
    const pairing = window.avalonPairing || {};
    const transportMeta = pairing.NODE_TRANSPORT_META || {};
    const trustMetaMap = pairing.NODE_TRUST_META || {
      owner_self: {shortLabel: '自有全权'},
      external_peer: {shortLabel: '外部受控'},
    };
    const normTrust = typeof pairing.normalizeTrustTier === 'function'
      ? pairing.normalizeTrustTier
      : (v => (v === 'owner_self' ? 'owner_self' : 'external_peer'));

    const raw = String(query || '').trim();
    const isActionMode = raw.startsWith('>');
    const isMentionMode = raw.startsWith('@');
    const q = (isActionMode || isMentionMode ? raw.slice(1) : raw).trim().toLowerCase();
    const entries = [];
    const add = (group, title, subtitle, tag, run, kind = 'general') => {
      if (isActionMode && kind !== 'action') return;
      if (isMentionMode && kind !== 'agent') return;
      const hay = (title + ' ' + subtitle + ' ' + tag + ' ' + group).toLowerCase();
      if (!q || hay.includes(q)) entries.push({group, title, subtitle, tag, run});
    };

    const rtOnly = typeof b.isRoundtableOnlyUser === 'function' ? b.isRoundtableOnlyUser(curMe) : false;
    const canThreads = typeof b.canUseThreads === 'function' ? b.canUseThreads(curMe) : true;
    const cmdEnabled = typeof b.isSaberCommanderEnabled === 'function' ? b.isSaberCommanderEnabled() : false;

    // @ Cross-machine & local Agent routing grouped by node
    const agents = (curMe?.members || []).filter(m => m && m.role === 'agent');
    const localAgents = agents.filter(a => !a.node_id || a.node_id === localNodeId);
    const localLabel = `本机节点 · ${localNodeId || 'local'}`;
    for (const agent of localAgents) {
      const onlineTag = agent.recent ? '在线' : '待机';
      add(localLabel, `@${agent.name} (${agent.id})`,
        `本机直连 · ${agent.role_title || '协作 Agent'} · ${onlineTag}`, '本机', () => {
          if (!rtOnly && curView === 'discussion' && curThread) {
            b.targets?.(agent.id);
            b.configureDiscussion?.();
            byId('body')?.focus();
          } else {
            b.setView?.('discussion');
            notify(`已定位成员 @${agent.name}`);
          }
        }, 'agent');
    }

    for (const nd of fedNodes) {
      if (!nd || !nd.node_id || nd.node_id === localNodeId || nd.role === 'hub') continue;
      const tMeta = transportMeta[String(nd.active_transport || '').trim()];
      const trustMeta = trustMetaMap[normTrust(nd.trust_tier, 'external_peer')] || trustMetaMap.external_peer;
      const groupName = `${nd.display_name || nd.node_id} · ${tMeta?.label || '跨机联邦'} · ${trustMeta.shortLabel}`;
      const nodeAgents = agents.filter(a => a.node_id === nd.node_id);
      if (nodeAgents.length) {
        for (const agent of nodeAgents) {
          add(groupName, `@${agent.name} (${agent.id})`,
            `跨机节点 ${nd.node_id} · ${nd.status === 'online' ? '在线' : '离线'}`, tMeta?.label || '跨机', () => {
              if (!rtOnly && curView === 'discussion' && curThread && b.availableForThread?.(agent, curThread.scope)) {
                b.targets?.(agent.id);
                b.configureDiscussion?.();
                byId('body')?.focus();
              } else if (window.avalonSanctuary?.setMode) {
                const lay = document.querySelector('.layout');
                if (lay?.dataset?.view === 'discussion' && lay?.dataset?.details === 'true') byId('close-details')?.click();
                window.avalonSanctuary?.setTab?.('commander', false);
                window.avalonSanctuary.setMode('sanctuary', false);
                const sel = byId('saber-cmd-target-node');
                if (sel) {
                  sel.value = nd.node_id;
                  sel.dispatchEvent(new Event('change'));
                }
                requestAnimationFrame(() => byId('saber-cmd-input')?.focus());
              }
            }, 'agent');
        }
      } else {
        add(groupName, `@${nd.display_name || nd.node_id} · 跨机统筹目标`,
          `节点 ${nd.node_id} · ${nd.status === 'online' ? '在线可路由' : '离线'} · 聚焦跨机指令输入`, tMeta?.label || '跨机', () => {
            const lay = document.querySelector('.layout');
            if (lay?.dataset?.view === 'discussion' && lay?.dataset?.details === 'true') byId('close-details')?.click();
            window.avalonSanctuary?.setTab?.('commander', false);
            window.avalonSanctuary?.setMode?.('sanctuary', false);
            const sel = byId('saber-cmd-target-node');
            if (sel) {
              sel.value = nd.node_id;
              sel.dispatchEvent(new Event('change'));
            }
            requestAnimationFrame(() => byId('saber-cmd-input')?.focus());
          }, 'agent');
      }
    }

    // > Executable quick actions
    add('快捷动作', '工作台设置', '查找当前可用的设置入口', '设置', openSettings, 'action');
    if (!rtOnly && curMe?.is_owner && window.avalonPartnerships) {
      add('社区', '合作与赞助', '品牌展示、广告赞助与技术合作 · Partnerships', '邮件', () => window.avalonPartnerships.open(), 'action');
    }
    if (curMe?.is_owner) {
      add('快捷动作', '3 秒网络诊断 · 体检 Tailscale / 防火墙 / 节点延迟', '调用 /api/nodes/diagnostics 输出一句话中文归因与链路健康评分', '诊断', async () => {
        const ops = await b.ensureMeshOpsLoaded?.();
        if (ops?.runDiagnostics) ops.runDiagnostics(true);
        else window.avalonPairing?.open?.();
      }, 'action');
      add('快捷动作', '触发跨机增量同步 (Local-First)', '立即同步自有设备记忆与授权房间变更', '同步', async () => {
        const ops = await b.ensureMeshOpsLoaded?.();
        if (ops?.triggerSync) ops.triggerSync('');
        else notify('同步模块尚未加载');
      }, 'action');
    }

    add('快捷动作', curScheme === 'light' ? '切换到深色墨曜主题' : '切换到浅色纸境主题',
      'Obsidian 深色编辑模式与 Kinfolk 浅色纸境实时切换', '主题', () => {
        b.applyColorScheme?.(curScheme === 'light' ? 'dark' : 'light', true);
      }, 'action');

    const stageForms = typeof window.avalonSanctuary?.getForms === 'function'
      ? window.avalonSanctuary.getForms().filter(f => f && (f.id === 'knight' || f.isCustom))
      : [{id: 'knight', name: '圣光骑士'}];
    for (const f of stageForms) {
      const fId = f.id;
      const fLabel = f.name || fId;
      add('切换 Saber 形态', `切换形态：${fLabel}`, `立即将 Saber 与星环切换为「${fLabel}」形态`, '形态', () => {
        window.avalonSanctuary?.setForm?.(fId);
        window.avalonComposerMascot?.setForm?.(fId, {fromStage: true});
        b.applyGlassPrefs?.(false);
        notify(`已切换 Saber 形态为「${fLabel}」`);
      }, 'action');
    }
    if (window.AvalonSaberDirector) {
      const dSt = window.AvalonSaberDirector.getState?.() || {};
      add('快捷动作', dSt.pinned ? '让 Saber 回到聊天窗沿趴伏' : '唤出 Saber 到右侧走廊驻场',
        '宽屏下切换圣光骑士站出驻场或趴回输入框上沿（任务时仍自动联动）', 'Saber', () => {
          window.AvalonSaberDirector.setPinned?.(!dSt.pinned);
        }, 'action');
    }

    if (!rtOnly) {
      add('快捷动作', '查看轻量上下文与遥测速览', '原地展开当前讨论帖上下文构成、缓存健康分与首字延迟 (TTFT)', '遥测', () => {
        b.openInlineTelemetryPopover?.();
      }, 'action');
    }

    if (curView === 'roundtable' && typeof avalonRoundtable?.triggerCompactNow === 'function') {
      add('快捷动作', '立即滚动压缩当前圆桌上下文', '保留归属与异议，压缩早期讨论轮次', '圆桌', async () => {
        try {
          await avalonRoundtable.triggerCompactNow();
          notify('已触发圆桌上下文滚动压缩');
        } catch (err) {
          notify(err?.message || '圆桌压缩失败');
        }
      }, 'action');
    }

    // Desktop shell companion controls (Tauri v2 only)
    if (window.avalonDesktopPrefs?.isDesktopShell?.()) {
      const dp = window.avalonDesktopPrefs.getPrefs();
      add('桌面伴侣与窗口', dp.island_enabled ? '隐藏独立桌面灵动岛' : '呼出独立桌面灵动岛',
        '切换顶部独立悬浮灵动岛窗口并持久化至 desktop-prefs.json', '桌面', () => {
          window.avalonDesktopPrefs.toggleIsland();
        }, 'action');
      add('桌面伴侣与窗口', dp.island_quiet_mode ? '开启灵动岛全量呼吸提醒' : '开启灵动岛静默模式',
        '静默模式仅放行跨机回执、任务完成、配对 SAS、门禁审批与严重告警', '桌面', () => {
          const next = !dp.island_quiet_mode;
          window.avalonDesktopPrefs.updatePrefs(
            {island_quiet_mode: next},
            next ? '已切换灵动岛为静默模式' : '已切换灵动岛为全量提醒',
          );
        }, 'action');
      add('桌面伴侣与窗口', dp.close_to_tray ? '关闭主窗时改为直接退出' : '关闭主窗时改为最小化到托盘',
        '控制点击主窗口关闭按钮时的退出或托盘常驻行为', '桌面', () => {
          const next = !dp.close_to_tray;
          window.avalonDesktopPrefs.updatePrefs(
            {close_to_tray: next},
            next ? '关闭主窗将最小化到系统托盘' : '关闭主窗将直接退出 Avalon',
          );
        }, 'action');
    }

    if (cmdEnabled) {
      add('快捷操作', '向 Saber 下达统筹指令', '展开右侧 Saber 圣殿并聚焦统筹指挥台输入框', 'Saber', () => {
        if (window.avalonSanctuary?.focusCommanderInput) {
          window.avalonSanctuary.focusCommanderInput();
        } else {
          window.avalonSanctuary?.setMode?.('sanctuary');
          requestAnimationFrame(() => byId('saber-cmd-input')?.focus());
        }
      }, 'action');
    }
    if (curMe?.is_owner) {
      add('快捷操作', '多端安全配对 · 二维码 / 配对钥匙 / 6位码', '局域网/Tailscale 免配置直连或跨网 E2EE 盲中继配对与视觉三轨 SAS 核对', '联邦', () => {
        window.avalonPairing?.open?.();
      }, 'action');
    }
    if (!rtOnly && canThreads) {
      add('快捷操作', '新会话 · 英雄幕', '展示全景原画并输入新话题开启讨论', '会话', () => {
        b.enterHeroNewSession?.();
      }, 'action');
    }
    if (!rtOnly && (curMe?.is_owner || curMe?.is_coordinator)) {
      add('快捷操作', '发起 N 方圆桌', '打开新建圆桌弹窗', '圆桌', () => {
        b.setView?.('roundtable');
        setTimeout(() => byId('rt-open-create')?.click(), 40);
      }, 'action');
    }
    if (!rtOnly && canThreads) {
      add('快捷操作', '新建讨论帖', '在工作区发起新话题或派单帖', '会话', () => {
        b.setView?.('discussion');
        byId('new-thread')?.click();
      }, 'action');
    }
    const sanctuaryCurMode = window.avalonSanctuary?.getMode?.();
    const sanctuaryOpen = sanctuaryCurMode === 'sanctuary' || sanctuaryCurMode === 'docked';
    add('快捷操作', sanctuaryOpen ? '收起 Saber 星环与统筹栏' : '展开 Saber 星环与统筹栏',
      '右侧切换 Saber 星环与真实名录、统筹指挥台、长期记忆与巡检心跳', 'Saber', () => {
        if (!window.avalonSanctuary) return;
        const cur = window.avalonSanctuary.getMode();
        const isOpen = cur === 'sanctuary' || cur === 'docked';
        window.avalonSanctuary.setMode(isOpen ? 'focus' : 'sanctuary', false, isOpen ? {userAction: true} : null);
      }, 'action');
    if (curMe?.is_owner) {
      add('快捷操作', '新建自定义 Avalon 成员', '创建自定义角色名称、人设与视觉原型，同步至多端', '成员', () => {
        window.avalonMemberManager?.openCreate?.();
      }, 'action');
    }
    if (!rtOnly && curMe?.features?.allowances) {
      add('快捷操作', '查看灵动岛 · 订阅额度', '弹簧展开顶部灵动岛 5h/7d 环形配额详情', '灵动岛', () => b.openIslandPopover?.('quota'), 'action');
    }
    add('快捷操作', rtOnly ? '查看灵动岛 · 圆桌状态' : '查看灵动岛 · 圆桌与网关',
      rtOnly ? '查看当前圆桌进度、待放行草稿与待签收结论' : '查看圆桌进度与模型服务概况',
      '灵动岛', () => b.openIslandPopover?.('services'), 'action');
    add('快捷操作', '查看灵动岛 · 在线 Agent', '快速浏览已在线 Agent 与设备状态', '灵动岛', () => b.openIslandPopover?.('agents'), 'action');
    add('快捷操作', '外观质感与双幕设置', '调节深浅主题、双幕策略、材质质感、桌面偏好与 Saber 形态', '外观', () => b.toggleAppearancePopover?.(), 'action');
    if (!rtOnly && canThreads) {
      const dd = b.getNavDropdownOpen?.() || {};
      add('快捷操作', dd.discussion ? '收起左侧会话下拉列表' : '展开左侧会话下拉列表',
        '在左侧导航中展开或收起最近会话列表', '协作', () => {
          if (curView !== 'discussion') b.setView?.('discussion');
          else b.toggleNavDropdown?.('discussion');
        }, 'action');
    }
    add('快捷操作', '立即刷新全部数据', '同步最新会话、回执、额度与服务状态', '同步', () => b.refresh?.(), 'action');

    const navMap = b.getNavigation?.() || {};
    const viewDefs = [
      ['discussion', '会话工作区', '原帖讨论、实时回执与两段式签收', '协作'],
      ['desk', '调度台', '一句话快速派单、待验收队列与任务往返', '协作'],
      ['roundtable', '圆桌与交接', 'N 方圆桌辩论、结构化交接单与项目库', '协作'],
      ['library', '资源库', '项目资料、技能与 MCP 接入', '资料'],
      ['artifacts', '交付成果', 'Artifacts · 查找回执产物、下载文本和回到原帖', '资料'],
      ['grants', '成员授权与治理策略', '自定义成员角色、双签委托书、设备通道与 PR 合并闸门', '系统'],
      ['activity', '交流动态', '跨原帖实时通信与回执时间线', '系统'],
      ['connections', '互联状态', '检查工作台版本、设备心跳、同步和端口', '系统'],
      ['gateway', '本地模型网关', '连接与端口、MCP 及客户端接入配置', '模型'],
      ['extensions', '插件管理', '扩展、页面、组件、模板和请求规则', '扩展'],
      ['extension-workspace', '协作速览', '成员、圆桌和待办概览', '扩展'],
      ['allowances', '订阅额度与上下文剖析', '5h/7d 配额燃烧速率与 Token 结构分析', '观测'],
      ['agents', 'Agent 生态矩阵', '本地与远程 Agent 就绪度与 Dry-Run 预览', '系统'],
    ];
    for (const [key, title, subtitle, tag] of viewDefs) {
      const navBtn = navMap[key]?.[1] ? byId(navMap[key][1]) : null;
      if (navBtn && !navBtn.hidden) add('切换视图', title, subtitle, tag,
        () => ['extensions','gateway'].includes(key) ? navBtn.click() : b.setView?.(key), 'view');
    }
    const shortcuts = byId('gw-shortcuts');
    if (shortcuts && !shortcuts.hidden && !rtOnly && curMe?.features?.gateway) {
      for (const [tab,title,sub,label] of [
        ['providers','供应商与自定义接口','搜索、添加和测试模型供应商，管理 API Key','模型'],
        ['overview','路由与上游池','模型别名、多节点、故障转移','模型'],
        ['groups','路由组','将多个路由组成一个模型入口，按序选择或轮换','模型'],
        ['activity','用量与日志','调用记录、Token 及请求处理状态','观测'],
        ['fingerprint','模型指纹','检测模型差异、推理设置与上下文','观测'],
        ['privacy','隐私脱敏','本机识别与隐私策略','观测'],
      ]) add('切换视图', title, sub, label, () => document.querySelector('[data-gateway-tab="' + tab + '"]')?.click(), 'view');
    }
    if (window.AvalonExtensions?.allowed() && !rtOnly) {
      for (const [tab,title] of [['builtin','内置插件'],['discover','发现插件'],['installed','已安装插件']]) {
        add('切换视图', title, '管理工作台扩展', '扩展', () => window.AvalonExtensions.open(tab), 'view');
      }
    }

    for (const item of curThreads.slice(0, 14)) {
      add('最近会话', item.title, item.scope + ' · ' + fmtTime(item.updated_at), '原帖', () => b.openThread?.(item.id), 'thread');
    }
    return entries;
  }

  function renderCommandPalette() {
    const list = byId('cmd-palette-list');
    const input = byId('cmd-palette-input');
    if (!list || !input) return;
    const settings = byId('command-palette').dataset.mode === 'settings';
    cmdItems = settings ? collectSettings(input.value) : collectCommands(input.value);
    if (cmdSelectedIndex >= cmdItems.length) cmdSelectedIndex = 0;
    if (cmdSelectedIndex < 0) cmdSelectedIndex = Math.max(0, cmdItems.length - 1);
    if (!cmdItems.length) {
      list.replaceChildren(makeEl('p', settings ? '没有匹配的设置' : '没有匹配的命令或会话', 'cmd-empty'));
      return;
    }
    const nodes = [];
    let lastGroup = '';
    cmdItems.forEach((item, index) => {
      if (item.group !== lastGroup) {
        lastGroup = item.group;
        nodes.push(makeEl('div', item.group, 'cmd-group-label'));
      }
      const row = makeEl('button', null, 'cmd-item' + (index === cmdSelectedIndex ? ' is-selected' : ''));
      row.type = 'button';
      row.setAttribute('role', 'option');
      row.setAttribute('aria-selected', String(index === cmdSelectedIndex));
      const main = makeEl('span', null, 'cmd-item-main');
      main.append(makeEl('strong', item.title), makeEl('small', item.subtitle));
      row.append(main, makeEl('span', item.tag, 'cmd-item-tag'));
      row.addEventListener('mouseenter', () => {
        if (cmdSelectedIndex === index) return;
        cmdSelectedIndex = index;
        for (const [i, node] of [...list.querySelectorAll('.cmd-item')].entries()) {
          node.classList.toggle('is-selected', i === cmdSelectedIndex);
          node.setAttribute('aria-selected', String(i === cmdSelectedIndex));
        }
      });
      row.addEventListener('click', () => runCommandAt(index));
      nodes.push(row);
    });
    list.replaceChildren(...nodes);
    list.querySelector('.cmd-item.is-selected')?.scrollIntoView?.({block: 'nearest'});
  }

  function runCommandAt(index) {
    const item = cmdItems[index];
    const dlg = byId('command-palette');
    if (dlg?.open) dlg.close();
    if (item && typeof item.run === 'function') item.run();
  }

  function openCommandPalette() {
    openPanel(false);
  }

  function openSettings() {
    if (byId('open-sidebar')?.getAttribute('aria-expanded') === 'true') byId('close-sidebar')?.click();
    openPanel(true);
  }

  function openPanel(settings) {
    const dlg = byId('command-palette');
    const input = byId('cmd-palette-input');
    if (!dlg || !input || !getMe()) return;
    bridge().closeIslandPopover?.(false);
    bridge().closeAppearancePopover?.(false);
    dlg.dataset.mode = settings ? 'settings' : 'commands';
    dlg.setAttribute('aria-label', settings ? '工作台设置' : '快捷命令面板');
    const list = byId('cmd-palette-list');
    list.setAttribute('aria-label', settings ? '可用设置' : '可用命令');
    list.scrollTop = 0;
    input.dataset.basePlaceholder ??= input.placeholder;
    input.placeholder = settings ? '搜索设置…' : input.dataset.basePlaceholder;
    input.setAttribute('aria-label', settings ? '搜索设置' : '搜索命令和会话');
    byId('cmd-settings-title').hidden = !settings;
    byId('cmd-palette-hint').hidden = settings;
    input.value = '';
    cmdSelectedIndex = 0;
    renderCommandPalette();
    if (!dlg.open) dlg.showModal();
    input.focus();
  }

  function closeCommandPalette() {
    const dlg = byId('command-palette');
    if (dlg?.open) dlg.close();
  }

  function toggleCommandPalette() {
    const dlg = byId('command-palette');
    if (!dlg) return;
    if (dlg.open) dlg.close();
    else openCommandPalette();
  }

  function init() {
    if (bound) return;
    bound = true;
    byId('cmd-palette-trigger')?.addEventListener('click', openCommandPalette);
    byId('workspace-settings')?.addEventListener('click', openSettings);
    byId('cmd-palette-input')?.addEventListener('input', () => {
      cmdSelectedIndex = 0;
      renderCommandPalette();
    });
    byId('cmd-palette-input')?.addEventListener('keydown', event => {
      if (event.key === 'ArrowDown') {
        event.preventDefault();
        if (cmdItems.length) {
          cmdSelectedIndex = (cmdSelectedIndex + 1) % cmdItems.length;
          renderCommandPalette();
        }
      } else if (event.key === 'ArrowUp') {
        event.preventDefault();
        if (cmdItems.length) {
          cmdSelectedIndex = (cmdSelectedIndex - 1 + cmdItems.length) % cmdItems.length;
          renderCommandPalette();
        }
      } else if (event.key === 'Enter' && !event.isComposing) {
        event.preventDefault();
        runCommandAt(cmdSelectedIndex);
      }
    });
    byId('command-palette')?.addEventListener('click', event => {
      if (event.target === byId('command-palette')) byId('command-palette').close();
    });
  }

  window.avalonCommandPalette = Object.freeze({
    init,
    open: openCommandPalette,
    close: closeCommandPalette,
    toggle: toggleCommandPalette,
    render: renderCommandPalette,
    collect: collectCommands,
  });

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init, {once: true});
  } else {
    init();
  }
})();
