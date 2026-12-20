'use strict';

/* Avalon Brand & Celestial Knight Saber Component Kit (v2.0)
 * Strict CSP compliant: DOM APIs only, zero raw HTML injection, zero inline styles.
 * Every /brand/saber-*.webp image attaches an automatic onerror fallback chain
 * (/brand/avalon-star.svg -> /mark.svg) so fresh clones without optional WebPs stay crisp.
 */
(() => {
  const ASSETS = Object.freeze({
    appIcon: '/brand/avalon.png',
    starLogo: '/brand/avalon-star.svg',
    staticMark: '/mark.svg',
    avatar: '/brand/saber-knight-avatar.webp',
    hero: '/brand/saber-knight-hero.webp',
    oath: '/brand/saber-knight-oath.webp',
    oathAvatar: '/brand/saber-knight-oath-avatar.webp',
    penguin: '/brand/saber-penguin-companion.webp',
    scholar: '/brand/saber-scholar.webp',
    traveler: '/brand/saber-traveler.webp',
    explorer: '/brand/saber-explorer.webp',
    poet: '/brand/saber-poet.webp',
  });

  const STATES = Object.freeze({
    idle: {id: 'idle', label: '待机', tone: 'neutral', avatar: 'avatar'},
    thinking: {id: 'thinking', label: '思考中', tone: 'info', avatar: 'oathAvatar'},
    connecting: {id: 'connecting', label: '建立连接', tone: 'info', avatar: 'avatar'},
    relaying: {id: 'relaying', label: '信息中继', tone: 'active', avatar: 'avatar'},
    collaborating: {id: 'collaborating', label: '协作中', tone: 'active', avatar: 'oathAvatar'},
    success: {id: 'success', label: '运行正常', tone: 'success', avatar: 'avatar'},
    warning: {id: 'warning', label: '需要关注', tone: 'warning', avatar: 'oathAvatar'},
    error: {id: 'error', label: '连接异常', tone: 'error', avatar: 'avatar'},
  });

  const PILLARS = Object.freeze([
    {title: 'N 方项目圆桌', desc: '1-32 位 AI 绑定项目库辩论、沙箱验证与批量派活'},
    {title: '订阅额度剖析', desc: '5h/7d 配额追踪、上下文占比与缓存评分'},
    {title: 'Agent 全生态', desc: '主流本地与远程 Agent 一键适配与零入站安全中继'},
    {title: '本地模型网关', desc: '多上游故障转移、协议转换与隐私脱敏插件'},
  ]);

  const SVG_NS = 'http://www.w3.org/2000/svg';
  const ALWAYS_SAFE_ASSETS = new Set([ASSETS.appIcon, ASSETS.starLogo, ASSETS.staticMark]);

  function make(tag, text, className) {
    const node = document.createElement(tag);
    if (text !== undefined && text !== null && text !== '') node.textContent = text;
    if (className) node.className = className;
    return node;
  }

  function inferFormKey(assetKey, fallbackForm = 'knight') {
    if (window.AvalonAssetManifest?.inferFormKey) {
      return window.AvalonAssetManifest.inferFormKey(assetKey, fallbackForm);
    }
    const raw = String(assetKey || '').toLowerCase();
    if (raw.includes('scholar')) return 'scholar';
    if (raw.includes('traveler')) return 'traveler';
    if (raw.includes('explorer')) return 'explorer';
    if (raw.includes('poet')) return 'poet';
    if (raw.includes('penguin') || raw.includes('companion')) return 'companion';
    return fallbackForm || 'knight';
  }

  function createFormGlyph(formKey, cls = 'glyph saber-form-fallback-glyph') {
    if (window.AvalonAssetManifest?.createFormGlyphSvg) {
      return window.AvalonAssetManifest.createFormGlyphSvg(formKey, cls);
    }
    const svg = document.createElementNS(SVG_NS, 'svg');
    svg.setAttribute('class', cls);
    svg.setAttribute('aria-hidden', 'true');
    svg.setAttribute('focusable', 'false');
    const use = document.createElementNS(SVG_NS, 'use');
    const sym = formKey === 'companion' ? 'icon-star-pet' : `icon-preset-${formKey || 'knight'}`;
    use.setAttribute('href', `/vendor/tabler-sprite.svg#${sym}`);
    svg.append(use);
    return svg;
  }

  function createFormFallbackNode(formKey, className, alt = '', decorative = false) {
    const badge = make('span', '', `saber-form-fallback ${className || ''}`.trim());
    badge.dataset.form = formKey || 'knight';
    badge.dataset.fallback = 'true';
    if (decorative || !alt) {
      badge.setAttribute('aria-hidden', 'true');
    } else {
      badge.setAttribute('role', 'img');
      badge.setAttribute('aria-label', alt);
    }
    badge.append(createFormGlyph(formKey, 'glyph saber-form-fallback-glyph'));
    return badge;
  }

  function createBrandImage(assetKey, opts = {}) {
    const {
      alt = '',
      className = '',
      width,
      height,
      decorative = false,
      fallback = ASSETS.starLogo,
    } = opts;
    const primarySrc = ASSETS[assetKey] || assetKey || ASSETS.starLogo;
    const img = document.createElement('img');
    img.decoding = 'async';
    img.loading = opts.eager ? 'eager' : 'lazy';
    img.alt = decorative ? '' : alt;
    if (decorative) img.setAttribute('aria-hidden', 'true');
    if (className) img.className = className;
    if (width) img.width = width;
    if (height) img.height = height;

    const fallbacks = [];
    if (primarySrc !== fallback) fallbacks.push(fallback);
    if (fallback !== ASSETS.staticMark && primarySrc !== ASSETS.staticMark) {
      fallbacks.push(ASSETS.staticMark);
    }

    let stage = 0;
    const applyNextFallback = () => {
      if (stage >= fallbacks.length) return;
      const nextSrc = fallbacks[stage++];
      img.classList.add('is-fallback');
      img.dataset.fallback = 'true';
      img.src = nextSrc;
    };
    img.addEventListener('error', applyNextFallback);

    const manifest = window.AvalonAssetManifest;
    if (ALWAYS_SAFE_ASSETS.has(primarySrc) || !manifest) {
      img.src = primarySrc;
      return img;
    }

    const avail = manifest.isAvailable(primarySrc);
    if (avail === true) {
      img.src = primarySrc;
    } else if (avail === false) {
      applyNextFallback();
    } else {
      manifest.canLoad(primarySrc).then(ok => {
        if (ok) img.src = primarySrc;
        else applyNextFallback();
      });
    }
    return img;
  }

  function mountZero404FormVisual(container, assetKey, opts = {}) {
    const {
      alt = '',
      imgClass = '',
      fallbackClass = '',
      width,
      height,
      decorative = false,
      eager = false,
      form,
    } = opts;
    const primarySrc = ASSETS[assetKey] || assetKey || '';
    const formKey = form || inferFormKey(assetKey || primarySrc, 'knight');
    const fallbackNode = createFormFallbackNode(formKey, fallbackClass, alt, decorative);

    const makeImg = (forceEager = false) => {
      const img = document.createElement('img');
      img.decoding = 'async';
      img.loading = (eager || forceEager) ? 'eager' : 'lazy';
      img.alt = decorative ? '' : alt;
      img.dataset.form = formKey;
      if (decorative) img.setAttribute('aria-hidden', 'true');
      if (imgClass) img.className = imgClass;
      if (width) img.width = width;
      if (height) img.height = height;
      const markReady = () => img.classList.add('is-ready');
      img.addEventListener('load', markReady, {once: true});
      return img;
    };

    const manifest = window.AvalonAssetManifest;
    if (!primarySrc || ALWAYS_SAFE_ASSETS.has(primarySrc)) {
      const img = makeImg(true);
      img.src = primarySrc || ASSETS.starLogo;
      if (img.complete && img.naturalWidth > 0) img.classList.add('is-ready');
      container.append(img);
      return;
    }
    const avail = manifest?.isAvailable?.(primarySrc);
    if (avail === false) {
      container.append(fallbackNode);
      return;
    }
    if (avail === true) {
      const img = makeImg(true);
      img.addEventListener('error', () => {
        if (img.parentNode) img.replaceWith(fallbackNode);
      }, {once: true});
      img.src = primarySrc;
      if (img.complete && img.naturalWidth > 0) img.classList.add('is-ready');
      container.append(img);
      return;
    }

    // Manifest fetch still in-flight: show crisp vector form emblem immediately, swap to WebP if available
    container.append(fallbackNode);
    const check = manifest?.canLoad ? manifest.canLoad(primarySrc) : Promise.resolve(true);
    check.then(ok => {
      if (!ok || !fallbackNode.parentNode) return;
      const img = makeImg(true);
      img.addEventListener('load', () => {
        img.classList.add('is-ready');
        if (fallbackNode.parentNode) fallbackNode.replaceWith(img);
      }, {once: true});
      img.addEventListener('error', () => {
        /* keep clean vector fallback on decode error */
      }, {once: true});
      img.src = primarySrc;
    });
  }

  function AvalonLogo(opts = {}) {
    const {compact = false, showLedger = false} = opts;
    const wrap = make('div', '', 'avalon-logo' + (compact ? ' is-compact' : ''));
    const mark = createBrandImage('appIcon', {
      decorative: true,
      className: 'avalon-logo-mark',
      width: compact ? 20 : 38,
      height: compact ? 20 : 38,
      eager: true,
      fallback: ASSETS.staticMark,
    });
    const textWrap = make('div', '', 'avalon-logo-copy');
    const titleRow = make('div', '', 'avalon-logo-row');
    titleRow.append(make('span', 'Avalon', 'avalon-wordmark'));
    if (showLedger) titleRow.append(make('span', 'RelayDesk', 'avalon-core-badge'));
    if (compact) {
      textWrap.append(titleRow);
    } else {
      const sub = make('span', 'Together, Further.', 'avalon-tagline');
      textWrap.append(titleRow, sub);
    }
    wrap.append(mark, textWrap);
    return wrap;
  }

  function SaberAvatar(opts = {}) {
    const {
      size = 'md',
      state = 'idle',
      assetKey,
      alt = '圣光骑士 Saber',
      form,
    } = opts;
    const stateDef = STATES[state] || STATES.idle;
    const resolvedKey = assetKey || stateDef.avatar || 'avatar';
    const formKey = form || inferFormKey(resolvedKey, 'knight');
    const frame = make('span', '', `saber-avatar saber-avatar-${size}`);
    frame.dataset.state = stateDef.id;
    frame.dataset.tone = stateDef.tone;
    frame.dataset.form = formKey;
    mountZero404FormVisual(frame, resolvedKey, {
      alt,
      imgClass: 'saber-avatar-img',
      fallbackClass: 'saber-avatar-fallback',
      width: size === 'sm' ? 28 : size === 'lg' ? 52 : 38,
      height: size === 'sm' ? 28 : size === 'lg' ? 52 : 38,
      form: formKey,
    });
    const dot = make('span', '', 'saber-state-dot');
    dot.setAttribute('aria-hidden', 'true');
    frame.append(dot);
    return frame;
  }

  function SaberIllustration(opts = {}) {
    const {
      assetKey = 'hero',
      alt = '圣光骑士 Saber',
      className = '',
      caption = '',
      eager = false,
      form,
    } = opts;
    const formKey = form || inferFormKey(assetKey, 'knight');
    const figure = make('figure', '', 'saber-illustration' + (className ? ' ' + className : ''));
    const stage = make('div', '', 'saber-illustration-stage');
    stage.dataset.form = formKey;
    stage.dataset.assetKey = String(assetKey || 'hero');
    mountZero404FormVisual(stage, assetKey, {
      alt,
      imgClass: 'saber-illustration-img',
      fallbackClass: 'saber-illustration-fallback',
      eager,
      form: formKey,
    });
    figure.append(stage);
    if (caption) figure.append(make('figcaption', caption, 'saber-illustration-caption'));
    return figure;
  }

  function SaberHero(opts = {}) {
    const {variant = 'login', onAction} = opts;
    if (variant === 'empty') {
      const wrap = document.createDocumentFragment();
      const crest = createBrandImage('appIcon', {
        alt: '',
        className: 'hero-star-crest',
        width: 44,
        height: 44,
        decorative: true,
        eager: true,
        fallback: ASSETS.staticMark,
      });
      wrap.append(
        crest,
        make('h1', '阿瓦隆星海理想乡', 'hero-greeting'),
        make('p', '连接每一种智慧，从容开启下一段协作', 'hero-subtitle'),
      );
      return wrap;
    }

    const hero = make('section', '', 'saber-login-hero');
    hero.setAttribute('aria-label', 'Avalon 品牌与圣光骑士 Saber');

    const topBar = make('div', '', 'saber-hero-top');
    topBar.append(AvalonLogo({compact: false, showLedger: true}));
    const actions = document.getElementById('saber-login-hero')?.querySelector?.('.login-util-actions');
    if (actions) topBar.append(actions);

    const visual = make('div', '', 'saber-hero-visual');
    const art = SaberIllustration({
      assetKey: 'hero',
      alt: '圣光骑士 Saber 与星冠企鹅伙伴',
      className: 'saber-hero-art',
      eager: true,
    });
    const headline = make('div', '', 'saber-hero-headline');
    const title = make('h1', '看清交接，随时介入');
    const desc = make('p', '实时查看 Agent 之间的交接，进入接手 Agent 的执行窗口，补充信息、纠正方向。');
    title.dataset.i18n = 'login.hero_title';
    desc.dataset.i18n = 'login.hero_desc';
    headline.append(title, desc);
    visual.append(art, headline);

    const pillars = make('div', '', 'saber-pillar-grid');
    for (const item of PILLARS) {
      const pillCard = make('div', '', 'saber-pillar-card');
      pillCard.append(make('strong', item.title), make('span', item.desc));
      pillars.append(pillCard);
    }

    hero.append(topBar, visual, pillars);
    window.avalonI18n?.applyI18n?.(hero);
    if (typeof onAction === 'function') onAction(hero);
    return hero;
  }

  function storageGet(key) {
    try { return window.localStorage.getItem(key); } catch { return null; }
  }

  function storageSet(key, value) {
    try { window.localStorage.setItem(key, value); } catch { /* ignore private browsing quota */ }
  }

  function SaberGuide(opts = {}) {
    const {
      guideKey = 'default',
      title = 'Saber 协作提示',
      summary = '',
      tips = [],
      assetKey = 'avatar',
      defaultCollapsed = false,
    } = opts;
    const storeKey = 'avalon.guide.' + guideKey;
    const saved = storageGet(storeKey);
    let collapsed = saved === null ? defaultCollapsed : saved === '1';

    const banner = make('aside', '', 'saber-guide');
    banner.dataset.guide = guideKey;
    banner.dataset.collapsed = String(collapsed);

    const header = make('div', '', 'saber-guide-head');
    const lead = make('div', '', 'saber-guide-lead');
    lead.append(
      SaberAvatar({size: 'sm', state: 'idle', assetKey, alt: 'Saber 引导头像'}),
      make('div', '', 'saber-guide-titles'),
    );
    lead.lastElementChild.append(
      make('strong', title),
      summary ? make('span', summary, 'saber-guide-summary') : make('span', '', 'saber-guide-summary'),
    );

    const toggle = make('button', collapsed ? '展开指引' : '收起指引', 'quiet saber-guide-toggle');
    toggle.type = 'button';
    toggle.setAttribute('aria-expanded', String(!collapsed));

    const body = make('div', '', 'saber-guide-body');
    body.hidden = collapsed;
    if (tips.length) {
      const list = make('ul', '', 'saber-guide-list');
      for (const tip of tips) list.append(make('li', tip));
      body.append(list);
    }

    toggle.addEventListener('click', () => {
      collapsed = !collapsed;
      banner.dataset.collapsed = String(collapsed);
      body.hidden = collapsed;
      toggle.setAttribute('aria-expanded', String(!collapsed));
      toggle.textContent = collapsed ? '展开指引' : '收起指引';
      storageSet(storeKey, collapsed ? '1' : '0');
    });

    header.append(lead, toggle);
    banner.append(header, body);
    return banner;
  }

  function countGatewayCooldowns(gw) {
    if (!gw || !gw.routes) return 0;
    let cooling = 0;
    for (const pool of Object.values(gw.routes)) {
      const upstreams = Array.isArray(pool?.upstreams) ? pool.upstreams : [];
      for (const up of upstreams) {
        const rem = Number(up.cooldown_remaining_s ?? up.cooldown_remaining ?? 0);
        if (rem > 0 || up.healthy === false) cooling++;
      }
    }
    return cooling;
  }

  function deriveState(snapshot = {}) {
    const {
      me = null,
      offline = false,
      syncState = '',
      activeTasks = 0,
      decisionTasks = 0,
      elapsedTasks = 0,
      openRoundtables = 0,
      activeHandoffs = 0,
      allowanceWarnings = 0,
      allowanceCriticals = 0,
      gateway = null,
    } = snapshot;

    if (offline || syncState === 'error') {
      return {
        ...STATES.error,
        detail: '中继同步中断，请检查服务状态后重试',
        metrics: '离线保护中',
        actionView: '',
      };
    }
    if (!me || syncState === '') {
      return {
        ...STATES.connecting,
        detail: '正在与 Avalon 中继账本建立同步…',
        metrics: '握手连接中',
        actionView: '',
      };
    }

    const agents = (me.members || []).filter(m => m.role === 'agent');
    const onlineAgents = agents.filter(m => m.recent).length;
    const coolingUpstreams = countGatewayCooldowns(gateway);
    const gwRunning = Boolean(gateway && gateway.running);
    const metricBits = [`${onlineAgents}/${agents.length} 成员在线`];
    if (openRoundtables > 0) metricBits.push(`${openRoundtables} 圆桌`);
    if (activeTasks > 0) metricBits.push(`${activeTasks} 进行中任务`);
    if (allowanceCriticals > 0) metricBits.push(`${allowanceCriticals} 额度告警`);
    else if (allowanceWarnings > 0) metricBits.push(`${allowanceWarnings} 额度提醒`);
    if (gwRunning) metricBits.push(coolingUpstreams > 0 ? `网关 ${coolingUpstreams} 冷却` : '网关在线');

    if (decisionTasks > 0) {
      return {
        ...STATES.warning,
        detail: `有 ${decisionTasks} 项任务等待你的审批决策`,
        metrics: metricBits.join(' · '),
        actionView: me.features?.personal_dispatch ? 'desk' : 'discussion',
      };
    }
    if (allowanceCriticals > 0) {
      return {
        ...STATES.warning,
        detail: `有 ${allowanceCriticals} 项订阅额度接近上限，建议检查路由分流`,
        metrics: metricBits.join(' · '),
        actionView: me.features?.allowances ? 'allowances' : 'gateway',
      };
    }
    if (elapsedTasks > 0) {
      return {
        ...STATES.warning,
        detail: `有 ${elapsedTasks} 项任务租约已过，等待接单方恢复`,
        metrics: metricBits.join(' · '),
        actionView: me.features?.personal_dispatch ? 'desk' : 'discussion',
      };
    }
    if (coolingUpstreams > 0) {
      return {
        ...STATES.warning,
        detail: `模型网关有 ${coolingUpstreams} 个上游正在冷却或异常`,
        metrics: metricBits.join(' · '),
        actionView: me.features?.gateway ? 'gateway' : '',
      };
    }
    if (openRoundtables > 0 || activeHandoffs > 0) {
      const parts = [];
      if (openRoundtables > 0) parts.push(`${openRoundtables} 个圆桌`);
      if (activeHandoffs > 0) parts.push(`${activeHandoffs} 份结构化交接`);
      return {
        ...STATES.collaborating,
        detail: `${parts.join('、')}正在进行中`,
        metrics: metricBits.join(' · '),
        actionView: 'roundtable',
      };
    }
    if (activeTasks > 0) {
      return {
        ...STATES.relaying,
        detail: `${activeTasks} 项任务正在跨端中继办理`,
        metrics: metricBits.join(' · '),
        actionView: me.features?.personal_dispatch ? 'desk' : 'discussion',
      };
    }
    if (onlineAgents > 0 && gwRunning) {
      return {
        ...STATES.success,
        detail: `${onlineAgents} 位成员与模型网关已就绪，随时发起协作`,
        metrics: metricBits.join(' · '),
        actionView: 'gateway',
      };
    }
    if (onlineAgents > 0) {
      return {
        ...STATES.collaborating,
        detail: `${onlineAgents} 位协作成员在线，可随时派单或开圆桌`,
        metrics: metricBits.join(' · '),
        actionView: 'roundtable',
      };
    }
    return {
      ...STATES.idle,
      detail: agents.length ? `已登记 ${agents.length} 位成员，静候开启协作` : '星环待机中，可邀请成员或启动模型网关',
      metrics: metricBits.join(' · '),
      actionView: me.features?.agents ? 'agents' : me.features?.gateway ? 'gateway' : 'grants',
    };
  }

  let topHost = null;
  let sidebarHost = null;
  let navHandler = null;
  let lastStateSignature = '';
  let lastDerived = deriveState({});

  function triggerStatusNavigate() {
    if (typeof navHandler === 'function' && lastDerived.actionView) {
      navHandler(lastDerived.actionView);
    }
  }

  function renderTopChip(derived) {
    if (!topHost) return;
    const chip = make('button', '', 'saber-top-chip');
    chip.type = 'button';
    chip.dataset.state = derived.id;
    chip.dataset.tone = derived.tone;
    chip.title = `Saber · ${derived.label}：${derived.detail}`;
    chip.setAttribute('aria-label', `Saber 状态：${derived.label}，${derived.detail}`);

    const avatar = SaberAvatar({size: 'sm', state: derived.id, alt: ''});
    const text = make('span', '', 'saber-top-chip-text');
    text.append(
      make('strong', 'Saber · ' + derived.label),
      make('small', derived.metrics),
    );
    chip.append(avatar, text);
    chip.addEventListener('click', triggerStatusNavigate);
    topHost.replaceChildren(chip);
  }

  function renderSidebarCard(derived) {
    if (!sidebarHost) return;
    const card = make('div', '', 'saber-status-card');
    card.dataset.state = derived.id;
    card.dataset.tone = derived.tone;

    const head = make('div', '', 'saber-status-head');
    const avatar = SaberAvatar({size: 'md', state: derived.id, alt: '圣光骑士 Saber 状态头像'});
    const meta = make('div', '', 'saber-status-meta');
    const titleRow = make('div', '', 'saber-status-title-row');
    titleRow.append(
      make('strong', 'Saber'),
      make('span', derived.label, 'saber-status-pill tone-' + derived.tone),
    );
    meta.append(titleRow, make('span', derived.metrics, 'saber-status-metrics'));
    head.append(avatar, meta);

    const desc = make('p', derived.detail, 'saber-status-detail');
    card.append(head, desc);

    if (derived.actionView && typeof navHandler === 'function') {
      const labelMap = {
        desk: '前往调度台查看',
        roundtable: '进入圆桌与交接',
        allowances: '检查订阅额度',
        agents: '查看 Agent 生态',
        gateway: '检查模型网关',
        grants: '查看成员授权',
        discussion: '查看会话原帖',
      };
      const jump = make('button', labelMap[derived.actionView] || '查看详情', 'saber-status-action');
      jump.type = 'button';
      jump.addEventListener('click', triggerStatusNavigate);
      card.append(jump);
    }

    sidebarHost.replaceChildren(card);
  }

  const SaberStatus = {
    deriveState,
    mountTop(container, onNavigate) {
      topHost = container;
      if (onNavigate) navHandler = onNavigate;
      renderTopChip(lastDerived);
    },
    mountSidebar(container, onNavigate) {
      sidebarHost = container;
      if (onNavigate) navHandler = onNavigate;
      renderSidebarCard(lastDerived);
    },
    update(snapshot) {
      const derived = deriveState(snapshot);
      if (window.avalonSanctuary?.updateTelemetry) {
        window.avalonSanctuary.updateTelemetry(snapshot, derived);
      }
      const signature = JSON.stringify([derived.id, derived.label, derived.detail, derived.metrics, derived.actionView]);
      if (signature === lastStateSignature) return derived;
      lastStateSignature = signature;
      lastDerived = derived;
      renderTopChip(derived);
      renderSidebarCard(derived);
      return derived;
    },
    getCurrent() {
      return lastDerived;
    },
  };

  function hydrateStatic(onNavigate) {
    if (onNavigate) navHandler = onNavigate;

    const loginBrand = document.getElementById('login-brand');
    if (loginBrand && !loginBrand.dataset.hydrated) {
      loginBrand.dataset.hydrated = '1';
      loginBrand.replaceChildren(AvalonLogo({compact: false, showLedger: true}));
    }

    const topBrand = document.getElementById('top-brand');
    if (topBrand && !topBrand.dataset.hydrated) {
      topBrand.dataset.hydrated = '1';
      topBrand.replaceChildren(AvalonLogo({compact: true, showLedger: false}));
    }

    // Prefer full Avalon Starlight Sanctuary Login Hero when saber-stage.js is loaded
    if (window.avalonSanctuary?.mountLoginSanctuary) {
      window.avalonSanctuary.mountLoginSanctuary();
    } else {
      const loginHeroHost = document.getElementById('saber-login-hero');
      if (loginHeroHost && !loginHeroHost.dataset.hydrated) {
        loginHeroHost.dataset.hydrated = '1';
        loginHeroHost.replaceChildren(SaberHero({variant: 'login'}));
      }
    }

    if (window.avalonSanctuary?.mountWorkspaceSanctuary) {
      window.avalonSanctuary.mountWorkspaceSanctuary(navHandler);
    }

    const emptyHeroHost = document.getElementById('saber-empty-hero');
    if (emptyHeroHost && !emptyHeroHost.dataset.hydrated) {
      emptyHeroHost.dataset.hydrated = '1';
      emptyHeroHost.replaceChildren(SaberHero({variant: 'empty'}));
    }

    const topStatusHost = document.getElementById('saber-top-status');
    if (topStatusHost && !document.getElementById('dynamic-island')) {
      SaberStatus.mountTop(topStatusHost, navHandler);
    }

    const sideStatusHost = document.getElementById('saber-sidebar-status');
    if (sideStatusHost) SaberStatus.mountSidebar(sideStatusHost, navHandler);
  }

  const ROUTE_CHANNEL_META = Object.freeze({
    local: {short: '本机', label: '本机直连', tone: 'local', icon: 'icon-devices'},
    lan_direct: {short: 'LAN', label: '局域网直连', tone: 'lan', icon: 'icon-link'},
    lan: {short: 'LAN', label: '局域网直连', tone: 'lan', icon: 'icon-link'},
    tailscale_direct: {short: 'TS', label: 'Tailscale 直连', tone: 'ts', icon: 'icon-cloud-sync'},
    tailscale_p2p: {short: 'TS', label: 'Tailscale P2P', tone: 'ts', icon: 'icon-cloud-sync'},
    tailscale_peer_relay: {short: 'TS', label: 'Tailscale 节点中继', tone: 'ts', icon: 'icon-cloud-sync'},
    tailscale_derp: {short: 'TS', label: 'Tailscale DERP', tone: 'ts', icon: 'icon-cloud-sync'},
    ts: {short: 'TS', label: 'Tailscale 直连', tone: 'ts', icon: 'icon-cloud-sync'},
    e2ee_relay: {short: 'E2EE', label: 'E2EE 盲中继', tone: 'e2ee', icon: 'icon-verify-shield'},
    e2ee: {short: 'E2EE', label: 'E2EE 盲中继', tone: 'e2ee', icon: 'icon-verify-shield'},
  });

  const SAS_TONE_TO_SWATCH = Object.freeze({
    gold: 'c',
    cyan: 'd',
    violet: 'f',
    emerald: 'b',
    blue: 'a',
    amber: 'c',
    sky: 'a',
    indigo: 'f',
    teal: 'd',
    rose: 'e',
    slate: 'f',
  });

  // 32-token visual SAS lexicon mirrored 1:1 with backend desk/server_routes_nodes.py
  // & /api/nodes/pair/sas-lexicon; every icon is a verified symbol in tabler-sprite.svg.
  const SAS_VISUAL_LEXICON = Object.freeze([
    {id: 'star', icon: 'icon-star-pet', sprite_icon: 'icon-star-pet', label: '星辰', word: '星辰', tone: 'gold', swatch: 'c'},
    {id: 'compass', icon: 'icon-preset-traveler', sprite_icon: 'icon-preset-traveler', label: '罗盘', word: '罗盘', tone: 'cyan', swatch: 'd'},
    {id: 'shield', icon: 'icon-shield', sprite_icon: 'icon-shield', label: '圣盾', word: '圣盾', tone: 'cyan', swatch: 'd'},
    {id: 'seal', icon: 'icon-verify-shield', sprite_icon: 'icon-verify-shield', label: '印玺', word: '印玺', tone: 'emerald', swatch: 'b'},
    {id: 'crown', icon: 'icon-crown', sprite_icon: 'icon-crown', label: '星冠', word: '星冠', tone: 'gold', swatch: 'c'},
    {id: 'key', icon: 'icon-key', sprite_icon: 'icon-key', label: '星钥', word: '星钥', tone: 'gold', swatch: 'c'},
    {id: 'orbit', icon: 'icon-preset-explorer', sprite_icon: 'icon-preset-explorer', label: '星轨', word: '星轨', tone: 'cyan', swatch: 'd'},
    {id: 'scroll', icon: 'icon-preset-scholar', sprite_icon: 'icon-preset-scholar', label: '典籍', word: '典籍', tone: 'violet', swatch: 'f'},
    {id: 'blade', icon: 'icon-preset-knight', sprite_icon: 'icon-preset-knight', label: '圣剑', word: '圣剑', tone: 'gold', swatch: 'c'},
    {id: 'quill', icon: 'icon-preset-poet', sprite_icon: 'icon-preset-poet', label: '羽笔', word: '羽笔', tone: 'violet', swatch: 'f'},
    {id: 'sun', icon: 'icon-sun', sprite_icon: 'icon-sun', label: '晨曦', word: '晨曦', tone: 'gold', swatch: 'c'},
    {id: 'moon', icon: 'icon-moon', sprite_icon: 'icon-moon', label: '新月', word: '新月', tone: 'violet', swatch: 'f'},
    {id: 'core', icon: 'icon-brain', sprite_icon: 'icon-brain', label: '灵核', word: '灵核', tone: 'violet', swatch: 'f'},
    {id: 'cloud', icon: 'icon-cloud-sync', sprite_icon: 'icon-cloud-sync', label: '星云', word: '星云', tone: 'cyan', swatch: 'd'},
    {id: 'gateway', icon: 'icon-gateway', sprite_icon: 'icon-gateway', label: '网关', word: '网关', tone: 'cyan', swatch: 'd'},
    {id: 'terminal', icon: 'icon-terminal', sprite_icon: 'icon-terminal', label: '终端', word: '终端', tone: 'emerald', swatch: 'b'},
    {id: 'branch', icon: 'icon-git-branch', sprite_icon: 'icon-git-branch', label: '枝脉', word: '枝脉', tone: 'emerald', swatch: 'b'},
    {id: 'fork', icon: 'icon-git-fork', sprite_icon: 'icon-git-fork', label: '分流', word: '分流', tone: 'emerald', swatch: 'b'},
    {id: 'layers', icon: 'icon-layers', sprite_icon: 'icon-layers', label: '晶层', word: '晶层', tone: 'violet', swatch: 'f'},
    {id: 'flag', icon: 'icon-flag-finish', sprite_icon: 'icon-flag-finish', label: '旗帜', word: '旗帜', tone: 'gold', swatch: 'c'},
    {id: 'roundtable', icon: 'icon-roundtable', sprite_icon: 'icon-roundtable', label: '圆桌', word: '圆桌', tone: 'gold', swatch: 'c'},
    {id: 'matrix', icon: 'icon-team-dag', sprite_icon: 'icon-team-dag', label: '星阵', word: '星阵', tone: 'violet', swatch: 'f'},
    {id: 'tower', icon: 'icon-devices', sprite_icon: 'icon-devices', label: '星塔', word: '星塔', tone: 'cyan', swatch: 'd'},
    {id: 'prism', icon: 'icon-palette', sprite_icon: 'icon-palette', label: '棱镜', word: '棱镜', tone: 'violet', swatch: 'f'},
    {id: 'mirror', icon: 'icon-eye', sprite_icon: 'icon-eye', label: '明镜', word: '明镜', tone: 'cyan', swatch: 'd'},
    {id: 'bridge', icon: 'icon-link', sprite_icon: 'icon-link', label: '星桥', word: '星桥', tone: 'emerald', swatch: 'b'},
    {id: 'ship', icon: 'icon-send', sprite_icon: 'icon-send', label: '星舟', word: '星舟', tone: 'cyan', swatch: 'd'},
    {id: 'pulse', icon: 'icon-activity', sprite_icon: 'icon-activity', label: '脉动', word: '脉动', tone: 'emerald', swatch: 'b'},
    {id: 'vault', icon: 'icon-archive', sprite_icon: 'icon-archive', label: '宝匣', word: '宝匣', tone: 'gold', swatch: 'c'},
    {id: 'charter', icon: 'icon-file-check', sprite_icon: 'icon-file-check', label: '契约', word: '契约', tone: 'emerald', swatch: 'b'},
    {id: 'tuner', icon: 'icon-sliders', sprite_icon: 'icon-sliders', label: '调律', word: '调律', tone: 'violet', swatch: 'f'},
    {id: 'crest', icon: 'icon-allowances', sprite_icon: 'icon-allowances', label: '纹章', word: '纹章', tone: 'emerald', swatch: 'b'},
  ]);

  const SAS_LEXICON_BY_ID = Object.freeze(
    Object.fromEntries(SAS_VISUAL_LEXICON.map(item => [item.id, item])),
  );

  const SAS_SPRITE_IDS = new Set(SAS_VISUAL_LEXICON.map(item => item.icon));

  function resolveSasSpriteIcon(rawIcon, preset) {
    const clean = String(rawIcon || '').trim();
    if (clean) {
      if (clean.startsWith('icon-')) return clean;
      const prefixed = 'icon-' + clean;
      if (SAS_SPRITE_IDS.has(prefixed)) return prefixed;
    }
    return preset?.icon || 'icon-shield';
  }

  function v35SvgEl(tag, attrs = {}) {
    const el = document.createElementNS(SVG_NS, tag);
    for (const [k, v] of Object.entries(attrs)) {
      if (v !== undefined && v !== null) el.setAttribute(k, String(v));
    }
    return el;
  }

  function v35IconUse(symbolId, cls = 'glyph') {
    const svg = v35SvgEl('svg', {class: cls, 'aria-hidden': 'true', focusable: 'false'});
    const ref = String(symbolId || 'icon-activity');
    svg.append(v35SvgEl('use', {href: ref.includes('#') ? ref : `/vendor/tabler-sprite.svg#${ref}`}));
    return svg;
  }

  function formatDurationMs(ms) {
    const n = Number(ms);
    if (!Number.isFinite(n) || n < 0) return '';
    if (n < 1000) return `${Math.round(n)}ms`;
    if (n < 60000) return `${(n / 1000).toFixed(n < 10000 ? 1 : 0)}s`;
    const mins = Math.floor(n / 60000);
    const secs = Math.round((n % 60000) / 1000);
    return `${mins}m${secs}s`;
  }

  function buildRouteProvenanceBadge(meta, opts = {}) {
    if (!meta || typeof meta !== 'object') return null;
    const rawKind = String(
      meta.transport || meta.active_transport || meta.route_kind || meta.channel || meta.path || '',
    ).trim().toLowerCase();
    const nodeLabel = String(
      meta.node_label || meta.display_name || meta.node_name || meta.node_id || meta.source_node || '',
    ).trim();
    const trustTier = String(meta.trust_tier || meta.trust || '').trim().toLowerCase();
    const rttMs = Number(meta.rtt_ms ?? meta.ewma_rtt_ms ?? meta.latency_ms);

    const rawNodeId = String(meta.node_id || meta.source_node || '').trim();
    const localNodeId = String(opts.localNodeId || window.avalonV35Runtime?.getLocalNodeId?.() || '').trim();
    const key = Object.hasOwn(ROUTE_CHANNEL_META, rawKind)
      ? rawKind
      : (rawKind.includes('tailscale') ? 'tailscale_direct'
        : rawKind.includes('e2ee') || rawKind.includes('relay') ? 'e2ee_relay'
          : rawKind.includes('lan') ? 'lan_direct'
            : (nodeLabel && meta.is_local !== true && (!rawNodeId || !localNodeId || rawNodeId !== localNodeId) && rawKind ? 'lan_direct' : 'local'));

    const isLocalNode = meta.is_local === true
      || (meta.is_local !== false && key === 'local' && (!rawNodeId || !localNodeId || rawNodeId === localNodeId));

    if (opts.hideLocal && isLocalNode) return null;

    const info = ROUTE_CHANNEL_META[key] || ROUTE_CHANNEL_META.local;
    const badge = make('span', '', `v35-route-badge tone-${info.tone}`);
    badge.dataset.transport = key;
    if (trustTier) badge.dataset.trust = trustTier;

    const glyphId = trustTier === 'external_peer' ? 'icon-shield' : info.icon;
    badge.append(v35IconUse(glyphId, 'glyph v35-route-glyph'));

    if (nodeLabel && key !== 'local') {
      badge.append(make('span', nodeLabel, 'v35-route-label'));
      badge.append(make('span', info.short, 'v35-route-channel'));
    } else if (nodeLabel) {
      badge.append(make('span', nodeLabel, 'v35-route-label'));
    } else {
      badge.append(make('span', info.short, 'v35-route-channel'));
    }

    const trustText = trustTier === 'owner_self'
      ? '自有全权'
      : trustTier === 'external_peer'
        ? '外部受控'
        : '';
    const tipParts = [nodeLabel || '本机节点', info.label];
    if (Number.isFinite(rttMs) && rttMs > 0) tipParts.push(`${Math.round(rttMs)}ms`);
    if (trustText) tipParts.push(trustText);
    badge.title = tipParts.join(' · ');
    return badge;
  }

  function buildExecutionTraceDetails(steps, opts = {}) {
    const list = Array.isArray(steps) ? steps.filter(Boolean) : [];
    if (!list.length) return null;

    const details = make('details', '', 'v35-trace-details' + (opts.className ? ' ' + opts.className : ''));
    if (opts.open) details.open = true;

    const summary = make('summary', '', 'v35-trace-summary');
    summary.append(
      v35IconUse('icon-chevron', 'glyph v35-trace-chevron'),
      v35IconUse('icon-terminal', 'glyph v35-trace-icon'),
    );

    const explicitTotal = opts.totalMs ?? opts.latencyMs;
    const totalMs = Number.isFinite(Number(explicitTotal))
      ? Number(explicitTotal)
      : list.reduce((acc, s) => acc + (Number.isFinite(Number(s.duration_ms ?? s.latency_ms ?? s.elapsed_ms)) ? Number(s.duration_ms ?? s.latency_ms ?? s.elapsed_ms) : 0), 0);
    const titleText = opts.title || `执行轨迹 · ${list.length} 步`;
    summary.append(make('span', titleText, 'v35-trace-title'));

    if (opts.routeMeta) {
      const rBadge = buildRouteProvenanceBadge(opts.routeMeta, {hideLocal: false});
      if (rBadge) summary.append(rBadge);
    }

    const metaParts = [];
    if (opts.statusLabel) metaParts.push(opts.statusLabel);
    if (totalMs > 0) metaParts.push(formatDurationMs(totalMs));
    if (Number.isFinite(Number(opts.tokens)) && Number(opts.tokens) > 0) {
      metaParts.push(`${Math.round(Number(opts.tokens))} tok`);
    }
    if (metaParts.length) {
      summary.append(make('span', metaParts.join(' · '), 'v35-trace-meta'));
    }
    details.append(summary);

    const ol = make('ol', '', 'v35-trace-list');
    const visible = list.slice(-20);
    if (list.length > 20) {
      const note = make('li', '', 'v35-trace-step');
      note.dataset.status = 'other';
      note.append(make('span', '', 'v35-trace-dot'));
      note.append(make('span', `已折叠更早的 ${list.length - 20} 步记录，显示最近 20 步`, 'muted'));
      ol.append(note);
    }
    for (const step of visible) {
      const li = make('li', '', 'v35-trace-step');
      const rawStatus = String(step.status || step.kind || 'ok').toLowerCase();
      li.dataset.status = rawStatus;
      li.append(make('span', '', 'v35-trace-dot'));

      const head = make('div', '', 'v35-trace-step-head');
      const label = String(step.label || step.tool || step.name || step.action || step.kind || '步骤').trim();
      const rawDur = step.duration_ms ?? step.latency_ms ?? step.elapsed_ms;
      const durText = rawDur !== undefined && rawDur !== null
        ? formatDurationMs(rawDur)
        : (step.time_label || '');
      head.append(make('span', label, 'v35-trace-step-name'));
      if (durText) head.append(make('span', durText, 'v35-trace-step-dur'));
      li.append(head);

      const detailText = String(step.detail || step.args_summary || step.summary || step.command || step.result_summary || '').trim();
      if (detailText) {
        const clipped = detailText.length > 260 ? detailText.slice(0, 259) + '…' : detailText;
        li.append(make('code', clipped, 'v35-trace-step-detail'));
      }
      ol.append(li);
    }
    details.append(ol);
    return details;
  }

  function buildMiniMeterSvg(pct, tone = 'ok', ariaLabel = '') {
    const clamped = Math.max(0, Math.min(100, Number(pct || 0)));
    const width = 44;
    const fillW = Math.round((clamped / 100) * width * 10) / 10;
    const svg = v35SvgEl('svg', {
      viewBox: `0 0 ${width} 6`,
      class: 'v35-meter-svg',
      role: 'img',
      'aria-label': ariaLabel || `占用 ${clamped.toFixed(0)}%`,
      preserveAspectRatio: 'none',
    });
    svg.append(
      v35SvgEl('rect', {x: 0, y: 0, width, height: 6, rx: 3, class: 'v35-meter-track'}),
      v35SvgEl('rect', {x: 0, y: 0, width: fillW, height: 6, rx: 3, class: `v35-meter-fill tone-${tone}`}),
    );
    return svg;
  }

  function buildHealthBarSvg(score, label = '') {
    const val = Math.max(0, Math.min(100, Math.round(Number(score ?? 0))));
    const tone = val >= 80 ? 'ok' : val >= 55 ? 'warn' : 'crit';
    const width = 56;
    const fillW = Math.round((val / 100) * width * 10) / 10;
    const wrap = make('span', '', 'v35-health-bar');
    const svg = v35SvgEl('svg', {
      viewBox: `0 0 ${width} 6`,
      class: 'v35-health-svg',
      role: 'img',
      'aria-label': label || `健康评分 ${val} / 100`,
      preserveAspectRatio: 'none',
    });
    svg.append(
      v35SvgEl('rect', {x: 0, y: 0, width, height: 6, rx: 3, class: 'v35-meter-track'}),
      v35SvgEl('rect', {x: 0, y: 0, width: fillW, height: 6, rx: 3, class: `v35-meter-fill tone-${tone}`}),
    );
    wrap.append(svg, make('span', `${val}`));
    return wrap;
  }

  function deriveSasVisualTokens(sasFingerprint, backendVisual = null) {
    const raw = String(sasFingerprint || '').trim();
    const digitsMatch = raw.match(/\b(\d{3}-\d{3}|\d{6})\b/);
    const hexMatch = raw.match(/\b([0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}|[0-9A-Fa-f]{8,})\b/);
    let digits = digitsMatch ? digitsMatch[1] : '';
    if (digits && digits.length === 6) digits = digits.slice(0, 3) + '-' + digits.slice(3);
    const digitsRaw = digits.replace(/\D+/g, '');
    const hex = hexMatch ? hexMatch[1].toUpperCase() : raw;

    if (backendVisual && typeof backendVisual === 'object') {
      const bDigits = String(backendVisual.digits || backendVisual.numeric || digits || '').trim();
      const bDigitsRaw = String(backendVisual.digits_raw || bDigits.replace(/\D+/g, '') || digitsRaw).trim();
      const bHex = String(backendVisual.hex || backendVisual.fingerprint || hex || raw).trim();
      const rawIcons = Array.isArray(backendVisual.badges)
        ? backendVisual.badges
        : (Array.isArray(backendVisual.tokens) ? backendVisual.tokens : (Array.isArray(backendVisual.icons) ? backendVisual.icons : null));
      if (rawIcons && rawIcons.length >= 4) {
        const mapped = rawIcons.slice(0, 4).map((tok, i) => {
          const idKey = String(tok.id || '').trim().toLowerCase();
          const preset = SAS_LEXICON_BY_ID[idKey] || SAS_VISUAL_LEXICON[i % SAS_VISUAL_LEXICON.length];
          const tone = String(tok.tone || preset.tone || 'gold').trim().toLowerCase();
          const swatch = String(tok.swatch || SAS_TONE_TO_SWATCH[tone] || preset.swatch || 'c');
          const icon = resolveSasSpriteIcon(tok.sprite_icon || tok.icon, preset);
          const word = String(tok.word || tok.label || tok.name || preset.label).trim();
          return {
            id: idKey || preset.id,
            icon,
            sprite_icon: icon,
            label: word,
            word,
            tone,
            swatch,
          };
        });
        return {tokens: mapped, digits: bDigits || digits, digitsRaw: bDigitsRaw, hex: bHex || raw};
      }
    }

    if (!raw) return {tokens: [], digits: '', digitsRaw: '', hex: ''};

    // Deterministic FNV-1a fallback over the unified 32-token lexicon when backend sas_visual is absent
    let h1 = 0x811c9dc5;
    let h2 = 0x01000193;
    for (let i = 0; i < raw.length; i++) {
      const c = raw.charCodeAt(i);
      h1 = Math.imul(h1 ^ c, 0x01000193) >>> 0;
      h2 = Math.imul(h2 ^ ((c + i * 17) & 0xff), 0x01000193) >>> 0;
    }
    const indices = [];
    const pool = SAS_VISUAL_LEXICON.length;
    const seeds = [h1 & 0xff, (h1 >>> 8) & 0xff, h2 & 0xff, (h2 >>> 8) & 0xff];
    for (const sd of seeds) {
      let idx = sd % pool;
      while (indices.includes(idx)) idx = (idx + 1) % pool;
      indices.push(idx);
    }
    if (!digits) {
      const six = String((h1 ^ h2) % 1000000).padStart(6, '0');
      digits = `${six.slice(0, 3)}-${six.slice(3)}`;
    }
    return {
      tokens: indices.map(i => SAS_VISUAL_LEXICON[i]),
      digits,
      digitsRaw: digits.replace(/\D+/g, ''),
      hex: hex || raw,
    };
  }

  function sanitizeDisplayCopy(text) {
    const s = String(text ?? '');
    if (!s) return s;
    return s
      .replace(/LayeredRig\s*[·•]\s*Live2D\s*\/\s*Spine\s*就绪/gi, '星辉动效引擎 · 已就绪')
      .replace(/Live2D\s*\/\s*Spine\s*管线\s*[·•]\s*LayeredRig\s*60fps/gi, '星辉立体动效 · 60fps')
      .replace(/LayeredRig\s*60fps/gi, '星辉动效 · 60fps')
      .replace(/Live2D\s*Cubism\s*[·•]\s*已激活/gi, '扩展动态模型 · 已激活')
      .replace(/扫描本地\s*Live2D\s*\/\s*Spine\s*模型包/gi, '扫描本地扩展模型包')
      .replace(/LayeredRig/gi, '星辉动效');
  }

  window.avalonV35Ui = Object.freeze({
    ROUTE_CHANNEL_META,
    SAS_VISUAL_LEXICON,
    svgEl: v35SvgEl,
    iconUse: v35IconUse,
    formatDurationMs,
    buildRouteProvenanceBadge,
    buildExecutionTraceDetails,
    buildMiniMeterSvg,
    buildHealthBarSvg,
    deriveSasVisualTokens,
    sanitizeDisplayCopy,
  });

  window.avalonSaber = {
    ASSETS,
    STATES,
    createBrandImage,
    AvalonLogo,
    SaberAvatar,
    SaberIllustration,
    SaberHero,
    SaberGuide,
    SaberStatus,
    hydrateStatic,
  };

  function isStandaloneIslandMode() {
    if (document.documentElement.dataset.islandStandalone === '1') return true;
    try {
      return new URL(window.location.href).searchParams.get('island') === '1';
    } catch {
      return false;
    }
  }

  function isStandalonePetMode() {
    if (document.documentElement.dataset.petStandalone === '1') return true;
    try {
      return new URL(window.location.href).searchParams.get('pet') === '1';
    } catch {
      return false;
    }
  }

  if (!isStandaloneIslandMode() && !isStandalonePetMode()) {
    if (document.readyState === 'complete') {
      hydrateStatic();
    } else {
      document.addEventListener('DOMContentLoaded', () => hydrateStatic(), {once: true});
    }
  }
})();
