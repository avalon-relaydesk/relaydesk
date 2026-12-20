'use strict';

/* Avalon v3.4 Peeking Composer Mascot — Celestial Knight Saber (web/composer-mascot.js)
 * Dual-layer pure-SVG peeking companion mounted on:
 *   1. Chat composer (.compose / #composer.compose-capsule) top-right rim
 *   2. Empty-thread hero input (#hero-prompt-form.hero-prompt-bar) top-right rim
 *
 * Visual depth layering:
 *   - Back layer (z-index: 6): head, starlight halo, hair, expressive eyes, 5-form accessories
 *     peeking from behind the input rim.
 *   - Input surface (z-index: 8): .compose-capsule / .hero-prompt-bar.
 *   - Front layer (z-index: 10): twin gloved knight hands & champagne-gold cuffs gripping over
 *     the upper border of the input box.
 *
 * Strict CSP compliant:
 *   - Pure SVG DOM (createElementNS) + setAttribute('transform', ...) + data-* attributes +
 *     CSS @keyframes + WAAPI animate(..., {fill: 'none'}).
 *   - Zero inline styles, zero .style.* writes, zero innerHTML, zero external URLs, zero 404s.
 *   - Full prefers-reduced-motion: reduce & hidden/offscreen rAF suspension.
 */
(() => {
  const SVG_NS = 'http://www.w3.org/2000/svg';
  const STORAGE_FORM_KEY = 'avalon.sanctuary.form';

  const FORMS = Object.freeze([
    {id: 'knight', name: '圣光骑士', motto: '守护相伴 · 连接未来'},
    {id: 'scholar', name: '智慧学者', motto: '思考探索 · 知识无界'},
    {id: 'traveler', name: '星海旅人', motto: '探索世界 · 连接无限'},
    {id: 'explorer', name: '未来探索者', motto: '勇于创新 · 探索无限'},
    {id: 'poet', name: '梦境诗人', motto: '拥抱想象 · 书写未来'},
  ]);
  const FORM_IDS = new Set(FORMS.map(f => f.id));

  const STATE_LABELS = Object.freeze({
    idle: '星环静候',
    typing: '专注看字',
    thinking: '星轨推演中',
    connecting: '握手连接中',
    relaying: '中继传输中',
    collaborating: '多方协作中',
    syncing: '跨机同步中',
    success: '运行澄明',
    warning: '需要关注',
    error: '链路异常',
  });

  const FORM_PAT_LINES = Object.freeze({
    knight: Object.freeze({
      lines: Object.freeze([
        '星轨已校准，随时为你守护这条频道。',
        '轻拍收到，今天也一起稳步推进吧。',
        '所有协作成员都在视野之内，放心交给我。',
        '圣光在侧，灵感来了尽管落笔。',
      ]),
      easterEgg: '三连轻拍触发骑士誓约：星冠企鹅也举起小翅膀为你加油啦！',
    }),
    scholar: Object.freeze({
      lines: Object.freeze([
        '正在帮你梳理这条思路的上下文脉络。',
        '别急，复杂的结论往往藏在第二层推演里。',
        '书签已夹好，需要复盘资料时随时叫我。',
        '安静翻页的节奏刚刚好，继续写下去吧。',
      ]),
      easterEgg: '三连轻拍触发学者彩蛋：星轨罗盘转出满分批注，思路全线贯通！',
    }),
    traveler: Object.freeze({
      lines: Object.freeze([
        '跨机星路畅通无阻，下一站想去哪台设备？',
        '旅途中的每一条回执，我都替你稳稳接着。',
        '轻风拂过星海，远端伙伴随时可呼应。',
        '新奇想法值得即刻出发，我随行待命。',
      ]),
      easterEgg: '三连轻拍触发旅人彩蛋：星花流苏轻晃，顺风直连航线已点亮！',
    }),
    explorer: Object.freeze({
      lines: Object.freeze([
        '探针信号满格，随时可以发起实证推演。',
        '发现新变量了吗？写下来，我们一起验证。',
        '前沿回路状态澄明，零异常干扰。',
        '保持好奇心，这一步很值得小步快跑。',
      ]),
      easterEgg: '三连轻拍触发探索者彩蛋：冰薄荷全息星芒展开，隐藏捷径已解锁！',
    }),
    poet: Object.freeze({
      lines: Object.freeze([
        '灵感轻轻落在光标上了，慢一点也没关系。',
        '星尘铺满安静的纸页，写你此刻最想说的。',
        '这一句的韵脚很温柔，我会认真听完。',
        '阿瓦隆的夜色很轻，陪你把想象落成现实。',
      ]),
      easterEgg: '三连轻拍触发诗人彩蛋：薰衣草星花飘落键盘，今夜灵感不打烊！',
    }),
  });

  const MASCOT_EXPRESSIONS = Object.freeze(['neutral', 'blink', 'happy', 'thinking']);

  function dispatchMascotEvent(type, detail = {}) {
    if (typeof window.dispatchEvent !== 'function') return;
    try {
      if (typeof CustomEvent === 'function') {
        window.dispatchEvent(new CustomEvent(type, {detail}));
      }
    } catch { /* ignore in minimal test runtimes */ }
  }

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

  function svgEl(tag, attrs = {}) {
    const node = document.createElementNS(SVG_NS, tag);
    for (const [k, v] of Object.entries(attrs)) {
      if (v !== undefined && v !== null) node.setAttribute(k, String(v));
    }
    return node;
  }

  function svgGlyph(symbolId, cls = 'glyph') {
    const svg = svgEl('svg', {class: cls, 'aria-hidden': 'true', focusable: 'false'});
    const use = svgEl('use', {href: `/vendor/tabler-sprite.svg#${symbolId}`});
    svg.append(use);
    return svg;
  }

  function isStandaloneOverlay() {
    if (document.documentElement.dataset.islandStandalone === '1'
        || document.documentElement.dataset.petStandalone === '1') {
      return true;
    }
    try {
      const p = new URL(window.location.href).searchParams;
      return p.get('island') === '1' || p.get('pet') === '1';
    } catch {
      return false;
    }
  }

  function resolveVisualPreset(formId) {
    const raw = String(formId || '').trim();
    if (FORM_IDS.has(raw)) return raw;
    const resolved = window.AvalonAvatarPipeline?.resolveFormDef?.(raw);
    if (resolved?.visualPreset && FORM_IDS.has(resolved.visualPreset)) return resolved.visualPreset;
    return 'knight';
  }

  function resolveFormMeta(formId) {
    const raw = String(formId || '').trim() || 'knight';
    const base = FORMS.find(f => f.id === raw);
    if (base) return {...base, preset: base.id};
    const resolved = window.AvalonAvatarPipeline?.resolveFormDef?.(raw);
    const preset = resolveVisualPreset(raw);
    const fallback = FORMS.find(f => f.id === preset) || FORMS[0];
    return {
      id: raw,
      preset,
      name: resolved?.name || fallback.name,
      motto: resolved?.motto || fallback.motto,
    };
  }

  /* ==========================================================================
   * Layered Pure-SVG Character Builder (Original Celestial Knight Saber Chibi)
   * ========================================================================== */
  let uidCounter = 0;

  function buildBackSvg(uid) {
    const svg = svgEl('svg', {
      viewBox: '0 0 120 90',
      class: 'composer-mascot-svg-back',
      'aria-hidden': 'true',
      focusable: 'false',
    });

    const defs = svgEl('defs');

    // Hair moonlight-silver gradient
    const hairGrad = svgEl('linearGradient', {id: `${uid}-hair`, x1: '0', y1: '0', x2: '0', y2: '1'});
    hairGrad.append(
      svgEl('stop', {offset: '0%', class: 'cm-stop-hair-top'}),
      svgEl('stop', {offset: '58%', class: 'cm-stop-hair-mid'}),
      svgEl('stop', {offset: '100%', class: 'cm-stop-hair-bot'}),
    );

    // Porcelain skin gradient
    const skinGrad = svgEl('linearGradient', {id: `${uid}-skin`, x1: '0', y1: '0', x2: '0', y2: '1'});
    skinGrad.append(
      svgEl('stop', {offset: '0%', 'stop-color': '#fff8f2'}),
      svgEl('stop', {offset: '100%', 'stop-color': '#fde6d8'}),
    );

    // Form-reactive luminous iris gradient
    const irisGrad = svgEl('linearGradient', {id: `${uid}-iris`, x1: '0', y1: '0', x2: '0', y2: '1'});
    irisGrad.append(
      svgEl('stop', {offset: '0%', class: 'cm-stop-iris-top'}),
      svgEl('stop', {offset: '54%', class: 'cm-stop-iris-mid'}),
      svgEl('stop', {offset: '100%', class: 'cm-stop-iris-bot'}),
    );

    // Champagne starlight gold gradient
    const goldGrad = svgEl('linearGradient', {id: `${uid}-gold`, x1: '0', y1: '0', x2: '1', y2: '1'});
    goldGrad.append(
      svgEl('stop', {offset: '0%', 'stop-color': '#fff4d4'}),
      svgEl('stop', {offset: '52%', 'stop-color': '#e4c47d'}),
      svgEl('stop', {offset: '100%', 'stop-color': '#b98f42'}),
    );

    // Knight mantle navy gradient
    const mantleGrad = svgEl('linearGradient', {id: `${uid}-mantle`, x1: '0', y1: '0', x2: '0', y2: '1'});
    mantleGrad.append(
      svgEl('stop', {offset: '0%', class: 'cm-stop-mantle-top'}),
      svgEl('stop', {offset: '100%', class: 'cm-stop-mantle-bot'}),
    );

    // Soft blush radial gradient
    const blushGrad = svgEl('radialGradient', {id: `${uid}-blush`, cx: '50%', cy: '50%', r: '50%'});
    blushGrad.append(
      svgEl('stop', {offset: '0%', 'stop-color': '#ff8fa8', 'stop-opacity': '0.52'}),
      svgEl('stop', {offset: '100%', 'stop-color': '#ff8fa8', 'stop-opacity': '0'}),
    );

    // Eye sclera clip paths so gaze pupils stay crisp inside eye bounds
    const clipL = svgEl('clipPath', {id: `${uid}-clip-l`});
    clipL.append(svgEl('ellipse', {cx: '46', cy: '51', rx: '7.4', ry: '8.2'}));
    const clipR = svgEl('clipPath', {id: `${uid}-clip-r`});
    clipR.append(svgEl('ellipse', {cx: '74', cy: '51', rx: '7.4', ry: '8.2'}));

    defs.append(hairGrad, skinGrad, irisGrad, goldGrad, mantleGrad, blushGrad, clipL, clipR);
    svg.append(defs);

    const breatheGroup = svgEl('g', {class: 'cm-breathe-group'});

    // 1. Celestial Starlight Halo behind head
    const haloGroup = svgEl('g', {class: 'cm-halo-group'});
    haloGroup.append(
      svgEl('ellipse', {
        cx: '60', cy: '23', rx: '35', ry: '9.5',
        transform: 'rotate(-8 60 23)',
        class: 'cm-halo-ring-outer',
      }),
      svgEl('ellipse', {
        cx: '60', cy: '23', rx: '30.5', ry: '7.4',
        transform: 'rotate(-8 60 23)',
        class: 'cm-halo-ring-inner',
      }),
      // Orbiting 4-point star gem on halo right edge
      svgEl('path', {
        d: 'M92,13.5 L93.4,17.2 L97.1,18.6 L93.4,20 L92,23.7 L90.6,20 L86.9,18.6 L90.6,17.2 Z',
        class: 'cm-halo-star',
      }),
      // Subtle counter star dot on halo left edge
      svgEl('circle', {cx: '27.5', cy: '27.5', r: '1.9', class: 'cm-halo-dot'}),
    );
    breatheGroup.append(haloGroup);

    // 2. Back hair silhouette & knight capelet shoulders (tucked behind composer rim)
    const backHair = svgEl('g', {class: 'cm-back-hair'});
    backHair.append(
      svgEl('path', {
        d: 'M24.5,48 C22,25 38,12.5 60,12.5 C82,12.5 98,25 95.5,48 C97.5,64 94,77 89.5,89 L30.5,89 C26,77 22.5,64 24.5,48 Z',
        class: 'cm-hair-back-fill',
      }),
      // Miniature Celestial Knight collar & mantle peeking over rim
      svgEl('path', {
        d: 'M34,89 C36,75.5 46,72 60,72 C74,72 84,75.5 86,89 Z',
        fill: `url(#${uid}-mantle)`,
        class: 'cm-mantle-outline',
      }),
      svgEl('path', {
        d: 'M46,74 L60,82.5 L74,74',
        class: 'cm-mantle-trim',
      }),
      // Star brooch at collar center
      svgEl('path', {
        d: 'M60,78.5 L61.2,81.3 L64,82.5 L61.2,83.7 L60,86.5 L58.8,83.7 L56,82.5 L58.8,81.3 Z',
        fill: `url(#${uid}-gold)`,
      }),
    );
    breatheGroup.append(backHair);

    // 3. Head Rig Group (subtle pointer tilt via transform attribute)
    const headRig = svgEl('g', {class: 'cm-head-rig'});

    // Small ears + warm face contour
    headRig.append(
      svgEl('ellipse', {cx: '31.5', cy: '53', rx: '3.6', ry: '4.8', fill: `url(#${uid}-skin)`, class: 'cm-skin-stroke'}),
      svgEl('ellipse', {cx: '88.5', cy: '53', rx: '3.6', ry: '4.8', fill: `url(#${uid}-skin)`, class: 'cm-skin-stroke'}),
      // Subtle neck shadow
      svgEl('rect', {x: '54.5', y: '69', width: '11', height: '7', rx: '4', class: 'cm-neck-fill'}),
      // Chibi face silhouette
      svgEl('path', {
        d: 'M32.5,48.5 C32.5,31 43.5,21.5 60,21.5 C76.5,21.5 87.5,31 87.5,48.5 C87.5,63.5 76.5,73 60,73 C43.5,73 32.5,63.5 32.5,48.5 Z',
        fill: `url(#${uid}-skin)`,
        class: 'cm-skin-stroke',
      }),
      // Rosy soft cheek blush
      svgEl('ellipse', {cx: '40.5', cy: '58.5', rx: '6.6', ry: '3.6', fill: `url(#${uid}-blush)`}),
      svgEl('ellipse', {cx: '79.5', cy: '58.5', rx: '6.6', ry: '3.6', fill: `url(#${uid}-blush)`}),
    );

    // 4. Expressive Layered Eyes (normal gaze-tracked + blink lids + happy smile-eyes)
    const eyesNormal = svgEl('g', {class: 'cm-eyes-normal'});

    const buildEye = (cx, clipId) => {
      const g = svgEl('g', {class: 'cm-eye'});
      // Sclera
      g.append(svgEl('ellipse', {cx: String(cx), cy: '51', rx: '7.4', ry: '8.2', class: 'cm-sclera'}));

      // Clipped gaze-tracked iris + pupil + double catchlights
      const clipped = svgEl('g', {'clip-path': `url(#${clipId})`});
      const track = svgEl('g', {class: 'cm-eye-track'});
      track.append(
        svgEl('ellipse', {cx: String(cx), cy: '51.5', rx: '5.8', ry: '6.9', fill: `url(#${uid}-iris)`}),
        // Deep inner pupil
        svgEl('ellipse', {cx: String(cx), cy: '51.8', rx: '2.9', ry: '3.5', class: 'cm-pupil'}),
        // Lower luminous bounce crescent
        svgEl('path', {
          d: `M${cx - 3.6},55.4 Q${cx},58.4 ${cx + 3.6},55.4 Q${cx},56.8 ${cx - 3.6},55.4 Z`,
          class: 'cm-iris-bounce',
        }),
        // Primary bright catchlight + secondary starlight pinpoint
        svgEl('circle', {cx: String(cx - 2.2), cy: '48.6', r: '2.1', class: 'cm-catchlight-main'}),
        svgEl('circle', {cx: String(cx + 2.1), cy: '54.2', r: '1.05', class: 'cm-catchlight-sub'}),
        // Star glint inside iris (visible during thinking/collaborating/relaying)
        svgEl('path', {
          d: `M${cx + 2.1},47.0 L${cx + 2.6},48.5 L${cx + 4.1},49.0 L${cx + 2.6},49.5 L${cx + 2.1},51.0 L${cx + 1.6},49.5 L${cx + 0.1},49.0 L${cx + 1.6},48.5 Z`,
          class: 'cm-eye-star-glint',
        }),
      );
      // Soft top eyelid shadow inside sclera
      clipped.append(
        track,
        svgEl('path', {
          d: `M${cx - 8},42.5 L${cx + 8},42.5 L${cx + 8},46.6 Q${cx},44.8 ${cx - 8},46.6 Z`,
          class: 'cm-eye-top-shade',
        }),
      );
      g.append(clipped);

      // Graceful upper eyelash arch + subtle crease
      const isLeft = cx < 60;
      const lashD = isLeft
        ? `M${cx - 8.2},47.8 Q${cx - 0.8},41.4 ${cx + 7.5},46.4`
        : `M${cx - 7.5},46.4 Q${cx + 0.8},41.4 ${cx + 8.2},47.8`;
      g.append(
        svgEl('path', {d: lashD, class: 'cm-lash-upper'}),
        svgEl('path', {
          d: `M${cx - 5.2},41.6 Q${cx},39.8 ${cx + 5.2},41.6`,
          class: 'cm-eyelid-crease',
        }),
      );
      return {group: g, track};
    };

    const eyeL = buildEye(46, `${uid}-clip-l`);
    const eyeR = buildEye(74, `${uid}-clip-r`);
    eyesNormal.append(eyeL.group, eyeR.group);

    // Closed blink eyelids overlay (crisp natural blink without scaleY(0))
    const blinkLids = svgEl('g', {class: 'cm-eyes-blink'});
    blinkLids.append(
      svgEl('path', {d: 'M38.2,50.5 Q46,54.8 53.6,50.5', class: 'cm-lash-closed'}),
      svgEl('path', {d: 'M66.4,50.5 Q74,54.8 81.8,50.5', class: 'cm-lash-closed'}),
    );

    // Happy curved smiling eyes (success / send cheer)
    const happyEyes = svgEl('g', {class: 'cm-eyes-happy'});
    happyEyes.append(
      svgEl('path', {d: 'M38.8,52.2 Q46,44.4 53.2,52.2', class: 'cm-lash-happy'}),
      svgEl('path', {d: 'M66.8,52.2 Q74,44.4 81.2,52.2', class: 'cm-lash-happy'}),
    );

    // Eyebrows (subtle expressions)
    const brows = svgEl('g', {class: 'cm-brows'});
    brows.append(
      svgEl('path', {d: 'M40.5,38.8 Q46,37.0 51.5,38.4', class: 'cm-brow cm-brow-l'}),
      svgEl('path', {d: 'M68.5,38.4 Q74,37.0 79.5,38.8', class: 'cm-brow cm-brow-r'}),
    );

    // Micro-expression mouths (switched cleanly via data-mascot-state CSS)
    const mouthGroup = svgEl('g', {class: 'cm-mouth-group'});
    mouthGroup.append(
      svgEl('path', {d: 'M56.2,61.6 Q60,64.8 63.8,61.6', class: 'cm-mouth cm-mouth-calm'}),
      svgEl('path', {d: 'M57.6,62.0 Q60,64.0 62.4,62.0', class: 'cm-mouth cm-mouth-focus'}),
      svgEl('path', {d: 'M55.4,60.8 Q60,67.0 64.6,60.8 Q60,62.2 55.4,60.8 Z', class: 'cm-mouth cm-mouth-happy'}),
      svgEl('path', {d: 'M56.6,63.8 Q60,61.4 63.4,63.8', class: 'cm-mouth cm-mouth-concern'}),
    );

    headRig.append(eyesNormal, blinkLids, happyEyes, brows, mouthGroup);

    // 5. Layered Front Bangs, Cheek-Framing Side Locks & Glossy Hair Highlight
    const frontHair = svgEl('g', {class: 'cm-front-hair'});
    frontHair.append(
      // Left & right soft framing cheek locks
      svgEl('path', {
        d: 'M32.5,35 C27.5,42 26.5,57 29.5,73 C32.5,67 34.8,56 34.5,45 Z',
        fill: `url(#${uid}-hair)`,
        class: 'cm-hair-stroke',
      }),
      svgEl('path', {
        d: 'M87.5,35 C92.5,42 93.5,57 90.5,73 C87.5,67 85.2,56 85.5,45 Z',
        fill: `url(#${uid}-hair)`,
        class: 'cm-hair-stroke',
      }),
      // Sculpted multi-strand crown & forehead bangs
      svgEl('path', {
        d: 'M28.5,44 C28.5,24 41.5,14.5 60,14.5 C78.5,14.5 91.5,24 91.5,44 C88.8,37.5 85.2,32.5 81,30 C81.6,36.2 79,41.8 75.2,45.2 C74.4,37.4 70.6,31.2 66.2,28.8 C64.2,35.8 60.4,41.2 56.2,44.4 C55.6,37.2 52.8,30.8 48.2,28.8 C44.8,35.2 41.6,41 37.8,44.6 C36.6,37.8 33.8,32.6 31.2,31.2 Z',
        fill: `url(#${uid}-hair)`,
        class: 'cm-hair-stroke',
      }),
      // Soft glossy hair sheen arc
      svgEl('path', {
        d: 'M42,24.8 Q51,20.8 60,21.2 Q69,20.8 78,24.8',
        class: 'cm-hair-sheen',
      }),
      // Playful bouncing ahoge cowlick
      svgEl('path', {
        d: 'M59.5,15.2 C57.2,7.2 65.5,3.2 72.5,6.8 C66.2,7.4 63.2,10.8 63.0,15.2 Z',
        fill: `url(#${uid}-hair)`,
        class: 'cm-ahoge cm-hair-stroke',
      }),
    );
    headRig.append(frontHair);

    // 6. 5-Form Differentiated Signature Accessories (toggled via [data-mascot-form])
    const accKnight = svgEl('g', {class: 'cm-acc cm-acc-knight'});
    accKnight.append(
      // Miniature champagne-gold winged star circlet + sapphire center gem
      svgEl('path', {
        d: 'M46,24.5 L53,21.2 L60,16.5 L67,21.2 L74,24.5 L66,24.0 L60,21.6 L54,24.0 Z',
        fill: `url(#${uid}-gold)`,
        class: 'cm-acc-stroke',
      }),
      svgEl('path', {d: 'M60,18.2 L61.7,21.0 L60,23.2 L58.3,21.0 Z', class: 'cm-gem-sapphire'}),
      // Tiny star clip on left side lock
      svgEl('path', {
        d: 'M33,40.5 L34.1,42.8 L36.4,43.9 L34.1,45 L33,47.3 L31.9,45 L29.6,43.9 L31.9,42.8 Z',
        fill: `url(#${uid}-gold)`,
      }),
    );

    const accScholar = svgEl('g', {class: 'cm-acc cm-acc-scholar'});
    accScholar.append(
      // Delicate golden round spectacles resting gently over eyes
      svgEl('circle', {cx: '46', cy: '51.2', r: '9.4', class: 'cm-glasses-rim'}),
      svgEl('circle', {cx: '74', cy: '51.2', r: '9.4', class: 'cm-glasses-rim'}),
      svgEl('path', {d: 'M55.4,50.8 Q60,49.4 64.6,50.8', class: 'cm-glasses-rim'}),
      // Warm amber quill hairclip
      svgEl('path', {d: 'M78,24 C84,18 90,17 92,22 C87,24 83,26 78,28 Z', fill: `url(#${uid}-gold)`, class: 'cm-acc-stroke'}),
    );

    const accTraveler = svgEl('g', {class: 'cm-acc cm-acc-traveler'});
    accTraveler.append(
      // Tilted starlight compass hair-ribbon & astrolabe pin
      svgEl('path', {d: 'M74,21 C82,16 91,19 93,26 C87,27 81,27 75,26 Z', class: 'cm-traveler-beret'}),
      svgEl('circle', {cx: '82.5', cy: '22.8', r: '3.2', fill: `url(#${uid}-gold)`}),
      svgEl('path', {d: 'M82.5,20.2 L83.4,22.8 L82.5,25.4 L81.6,22.8 Z', class: 'cm-gem-sapphire'}),
      svgEl('path', {d: 'M88,26 C94,30 96,37 94,43', class: 'cm-traveler-ribbon'}),
    );

    const accExplorer = svgEl('g', {class: 'cm-acc cm-acc-explorer'});
    accExplorer.append(
      // Sleek astral-cyan holographic forehead star-visor band
      svgEl('path', {d: 'M37,30.5 Q60,24.2 83,30.5 Q84,34.8 81,36.2 Q60,31.2 39,36.2 Q36,34.8 37,30.5 Z', class: 'cm-explorer-visor'}),
      svgEl('path', {d: 'M44,31.2 L52,29.8 M68,29.8 L76,31.2', class: 'cm-explorer-glint'}),
      svgEl('circle', {cx: '34.5', cy: '38.5', r: '2.4', class: 'cm-explorer-pin'}),
      svgEl('circle', {cx: '85.5', cy: '38.5', r: '2.4', class: 'cm-explorer-pin'}),
    );

    const accPoet = svgEl('g', {class: 'cm-acc cm-acc-poet'});
    accPoet.append(
      // Dream lilac crescent moon & pearl hair ornament
      svgEl('path', {
        d: 'M36.5,21.5 A6.2,6.2 0 1,0 44.5,28.8 A4.8,4.8 0 1,1 36.5,21.5 Z',
        class: 'cm-poet-moon',
      }),
      svgEl('circle', {cx: '44.5', cy: '22.5', r: '1.8', class: 'cm-poet-pearl'}),
      svgEl('path', {
        d: 'M83,27 C86,23 91,24 90,29 C87,30 84,30 83,27 Z',
        class: 'cm-poet-petal',
      }),
    );

    headRig.append(accKnight, accScholar, accTraveler, accExplorer, accPoet);

    // 7. Tiny Reactive Status Sparkles / Alert Emblem (top-right, hidden in calm idle)
    const statusSpark = svgEl('g', {class: 'cm-status-spark'});
    statusSpark.append(
      svgEl('path', {
        d: 'M103,28 L104.5,32 L108.5,33.5 L104.5,35 L103,39 L101.5,35 L97.5,33.5 L101.5,32 Z',
        class: 'cm-spark-main',
      }),
      svgEl('path', {
        d: 'M110,19 L110.9,21.4 L113.3,22.3 L110.9,23.2 L110,25.6 L109.1,23.2 L106.7,22.3 L109.1,21.4 Z',
        class: 'cm-spark-sub',
      }),
    );
    const statusAlert = svgEl('g', {class: 'cm-status-alert'});
    statusAlert.append(
      svgEl('circle', {cx: '104', cy: '31', r: '7.5', class: 'cm-alert-disc'}),
      svgEl('path', {d: 'M104,27.2 L104,31.6', class: 'cm-alert-mark'}),
      svgEl('circle', {cx: '104', cy: '34.4', r: '1.05', class: 'cm-alert-dot'}),
    );

    breatheGroup.append(headRig, statusSpark, statusAlert);
    svg.append(breatheGroup);

    return {
      svg,
      headRig,
      eyeLTrack: eyeL.track,
      eyeRTrack: eyeR.track,
    };
  }

  function buildFrontHandsSvg(uid) {
    const svg = svgEl('svg', {
      viewBox: '0 0 120 26',
      class: 'composer-mascot-svg-front',
      'aria-hidden': 'true',
      focusable: 'false',
    });

    const defs = svgEl('defs');
    const cuffGold = svgEl('linearGradient', {id: `${uid}-cuff-gold`, x1: '0', y1: '0', x2: '1', y2: '1'});
    cuffGold.append(
      svgEl('stop', {offset: '0%', 'stop-color': '#fff3d1'}),
      svgEl('stop', {offset: '60%', 'stop-color': '#e4c47d'}),
      svgEl('stop', {offset: '100%', 'stop-color': '#b88f42'}),
    );
    defs.append(cuffGold);
    svg.append(defs);

    // Left gripping gloved hand + champagne-gold knight cuff resting OVER input top rim
    const handL = svgEl('g', {class: 'cm-hand-l'});
    handL.append(
      svgEl('ellipse', {cx: '37.5', cy: '17.2', rx: '9.8', ry: '3.2', class: 'cm-hand-shadow'}),
      // Cuff base slightly behind fingers
      svgEl('rect', {x: '30.5', y: '5.5', width: '14', height: '6.2', rx: '3.1', class: 'cm-cuff-navy'}),
      svgEl('path', {d: 'M31.2,9.8 L43.8,9.8', stroke: `url(#${uid}-cuff-gold)`, 'stroke-width': '1.6', 'stroke-linecap': 'round'}),
      // Adorable mitten-gloved little hand gripping the rim
      svgEl('path', {
        d: 'M29.4,12.2 C29.4,8.6 33.2,7.2 37.8,7.2 C42.4,7.2 46.2,9.2 46.2,12.8 C46.2,16.1 42.8,17.8 37.6,17.8 C32.4,17.8 29.4,15.8 29.4,12.2 Z',
        class: 'cm-glove-fill',
      }),
      // Subtle finger knuckle lines
      svgEl('path', {d: 'M34.6,12.8 L34.6,16.4 M38.2,13.0 L38.2,16.8 M41.8,12.6 L41.8,16.2', class: 'cm-glove-line'}),
    );

    // Right gripping gloved hand + champagne-gold knight cuff
    const handR = svgEl('g', {class: 'cm-hand-r'});
    handR.append(
      svgEl('ellipse', {cx: '82.5', cy: '17.2', rx: '9.8', ry: '3.2', class: 'cm-hand-shadow'}),
      svgEl('rect', {x: '75.5', y: '5.5', width: '14', height: '6.2', rx: '3.1', class: 'cm-cuff-navy'}),
      svgEl('path', {d: 'M76.2,9.8 L88.8,9.8', stroke: `url(#${uid}-cuff-gold)`, 'stroke-width': '1.6', 'stroke-linecap': 'round'}),
      svgEl('path', {
        d: 'M73.8,12.8 C73.8,9.2 77.6,7.2 82.2,7.2 C86.8,7.2 90.6,8.6 90.6,12.2 C90.6,15.8 87.6,17.8 82.4,17.8 C77.2,17.8 73.8,16.1 73.8,12.8 Z',
        class: 'cm-glove-fill',
      }),
      svgEl('path', {d: 'M78.2,12.6 L78.2,16.2 M81.8,13.0 L81.8,16.8 M85.4,12.8 L85.4,16.4', class: 'cm-glove-line'}),
    );

    svg.append(handL, handR);
    return {svg, handL, handR};
  }

  /* ==========================================================================
   * Shared Runtime State & Multi-Instance Controller (Avalon v3.5 · 25-Sprite 3D Engine)
   * ========================================================================== */
  const MASCOT_3D_BASE = '/brand/mascot/';
  const MASCOT_3D_URLS = Object.freeze({
    knight: `${MASCOT_3D_BASE}saber-mascot-knight.webp`,
    'knight-blink': `${MASCOT_3D_BASE}saber-mascot-knight-blink.webp`,
    'knight-happy': `${MASCOT_3D_BASE}saber-mascot-knight-happy.webp`,
    'knight-thinking': `${MASCOT_3D_BASE}saber-mascot-knight-thinking.webp`,
    scholar: `${MASCOT_3D_BASE}saber-mascot-scholar.webp`,
    'scholar-blink': `${MASCOT_3D_BASE}saber-mascot-scholar-blink.webp`,
    'scholar-happy': `${MASCOT_3D_BASE}saber-mascot-scholar-happy.webp`,
    'scholar-thinking': `${MASCOT_3D_BASE}saber-mascot-scholar-thinking.webp`,
    traveler: `${MASCOT_3D_BASE}saber-mascot-traveler.webp`,
    'traveler-blink': `${MASCOT_3D_BASE}saber-mascot-traveler-blink.webp`,
    'traveler-happy': `${MASCOT_3D_BASE}saber-mascot-traveler-happy.webp`,
    'traveler-thinking': `${MASCOT_3D_BASE}saber-mascot-traveler-thinking.webp`,
    explorer: `${MASCOT_3D_BASE}saber-mascot-explorer.webp`,
    'explorer-blink': `${MASCOT_3D_BASE}saber-mascot-explorer-blink.webp`,
    'explorer-happy': `${MASCOT_3D_BASE}saber-mascot-explorer-happy.webp`,
    'explorer-thinking': `${MASCOT_3D_BASE}saber-mascot-explorer-thinking.webp`,
    poet: `${MASCOT_3D_BASE}saber-mascot-poet.webp`,
    'poet-blink': `${MASCOT_3D_BASE}saber-mascot-poet-blink.webp`,
    'poet-happy': `${MASCOT_3D_BASE}saber-mascot-poet-happy.webp`,
    'poet-thinking': `${MASCOT_3D_BASE}saber-mascot-poet-thinking.webp`,
    paws: `${MASCOT_3D_BASE}saber-mascot-paws.webp`,
    'paws-scholar': `${MASCOT_3D_BASE}saber-mascot-paws-scholar.webp`,
    'paws-traveler': `${MASCOT_3D_BASE}saber-mascot-paws-traveler.webp`,
    'paws-explorer': `${MASCOT_3D_BASE}saber-mascot-paws-explorer.webp`,
    'paws-poet': `${MASCOT_3D_BASE}saber-mascot-paws-poet.webp`,
  });

  function getFormPawsUrl(preset) {
    const clean = FORM_IDS.has(preset) ? preset : 'knight';
    if (clean === 'knight') return MASCOT_3D_URLS.paws;
    return MASCOT_3D_URLS[`paws-${clean}`] || MASCOT_3D_URLS.paws;
  }

  function getFormAssetUrls(preset) {
    const clean = FORM_IDS.has(preset) ? preset : 'knight';
    return [
      MASCOT_3D_URLS[clean],
      MASCOT_3D_URLS[`${clean}-blink`],
      MASCOT_3D_URLS[`${clean}-happy`],
      MASCOT_3D_URLS[`${clean}-thinking`],
      getFormPawsUrl(clean),
    ].filter(Boolean);
  }

  const mascot3dAvailable = new Map();
  const mascot3dHashes = new Map();
  const mascot3dLoadedVersion = new Map();
  const mascot3dDecoded = new Set();
  const mascot3dPreloadCache = new Map();
  let rendererMode = 'svg';
  let mascot3dCheckStarted = false;
  let probeSeq = 0;

  function resolveMascotUrl(rawUrl) {
    if (!rawUrl || typeof rawUrl !== 'string') return '';
    if (typeof window.AvalonAssetUrl === 'function') {
      return window.AvalonAssetUrl(rawUrl);
    }
    if (typeof window.AvalonAssetManifest?.versionedUrl === 'function') {
      return window.AvalonAssetManifest.versionedUrl(rawUrl);
    }
    const sha = mascot3dHashes.get(rawUrl);
    if (sha) {
      const sep = rawUrl.includes('?') ? '&' : '?';
      return `${rawUrl}${sep}v=${sha.slice(0, 10)}`;
    }
    return rawUrl;
  }

  const instances = [];
  let callbacks = {};
  let currentFormId = 'knight';
  let derivedState = {id: 'idle', label: '待机', detail: '星环静候，随时开启协作', tone: 'neutral'};
  let isOwner = false;
  let typingActive = false;
  let typingTimer = null;
  let lastTapAt = 0;
  let cheerActive = false;
  let cheerTimer = null;
  let syncPulseActive = false;
  let syncPulseTimer = null;
  let tapSide = 0;
  let windowFocused = true;
  let deployed = false;
  let napMode = false;

  // Head-Pat combo & speech bubble state
  let patTimestamps = [];
  const patLineCursor = Object.create(null);

  // Global gaze & lifecycle state (shared across mounted instances)
  let pointerX = 0;
  let pointerY = 0;
  let pointerActive = false;
  let gazeRafId = 0;
  let gazeLastTs = 0;
  let blinkTimer = null;
  let blinkClearTimer = null;
  let globalListenersBound = false;
  let globalAbort = null;

  function loadSavedForm() {
    try {
      const saved = String(
        window.localStorage.getItem(STORAGE_FORM_KEY)
        || document.documentElement.dataset.sanctuaryForm
        || 'knight',
      ).trim();
      if (saved) currentFormId = saved;
    } catch { /* ignore */ }
  }

  function effectiveMascotState() {
    if (cheerActive) return 'success';
    if (syncPulseActive) return 'syncing';
    if (typingActive) return 'typing';
    const id = derivedState?.id || 'idle';
    return STATE_LABELS[id] ? id : 'idle';
  }

  function isPageActive() {
    if (document.hidden || window.__avalonWindowVisible === false) return false;
    if (!windowFocused) return false;
    return true;
  }

  function isInstanceVisible(inst) {
    if (deployed) return false;
    if (!inst || !inst.backWrap || !inst.backWrap.isConnected) return false;
    if (!isPageActive()) return false;
    if (inst.host.hidden || inst.host.closest('[hidden]')) return false;
    return true;
  }

  function readMascotAvailabilityFromManifest() {
    mascot3dAvailable.clear();
    mascot3dHashes.clear();
    const api = window.AvalonAssetManifest;
    const allUrls = Object.values(MASCOT_3D_URLS);
    if (!api) return false;

    // 1. Direct index query (if live2d-bridge indexed it)
    for (const url of allUrls) {
      if (typeof api.isAvailable === 'function' && api.isAvailable(url) === true) {
        mascot3dAvailable.set(url, true);
      }
      if (typeof api.getSha256 === 'function') {
        const h = api.getSha256(url);
        if (h) mascot3dHashes.set(url, h);
      }
    }

    // 2. Manifest top-level mascot_assets (plus defensive mascot) inspection
    const manifest = typeof api.getManifest === 'function' ? api.getManifest() : null;
    const sections = [manifest?.mascot_assets, manifest?.mascot];
    for (const list of sections) {
      if (!Array.isArray(list)) continue;
      for (const item of list) {
        if (!item || typeof item !== 'object') continue;
        if (typeof item.web_url === 'string') {
          if (typeof item.available === 'boolean') {
            mascot3dAvailable.set(item.web_url, item.available);
          }
          if (typeof item.sha256 === 'string' && /^[0-9a-f]{10,128}$/i.test(item.sha256.trim())) {
            mascot3dHashes.set(item.web_url, item.sha256.trim().toLowerCase());
          }
        }
      }
    }

    // Invalidate decoded/preload caches if an asset's versioned URL changed
    let anyTrue = false;
    for (const url of allUrls) {
      const nextVersion = resolveMascotUrl(url);
      const prevVersion = mascot3dLoadedVersion.get(url);
      if (prevVersion && prevVersion !== nextVersion) {
        mascot3dDecoded.delete(url);
        mascot3dPreloadCache.delete(url);
        mascot3dLoadedVersion.delete(url);
      }
      if (mascot3dAvailable.get(url) === true) anyTrue = true;
    }
    return anyTrue;
  }

  function hasDecoded3d(url) {
    return Boolean(url && mascot3dAvailable.get(url) === true && mascot3dDecoded.has(url));
  }

  function resolve3dBackUrl(preset, state, blinking) {
    const clean = FORM_IDS.has(preset) ? preset : 'knight';
    const neutralUrl = MASCOT_3D_URLS[clean];
    const blinkUrl = MASCOT_3D_URLS[`${clean}-blink`];
    const happyUrl = MASCOT_3D_URLS[`${clean}-happy`];
    const thinkingUrl = MASCOT_3D_URLS[`${clean}-thinking`];

    if (blinking && state !== 'success' && hasDecoded3d(blinkUrl)) {
      return blinkUrl;
    }
    if (state === 'success' && hasDecoded3d(happyUrl)) {
      return happyUrl;
    }
    if ((state === 'thinking' || state === 'relaying' || state === 'collaborating' || state === 'connecting' || state === 'syncing')
        && hasDecoded3d(thinkingUrl)) {
      return thinkingUrl;
    }
    if (hasDecoded3d(neutralUrl)) return neutralUrl;
    if (clean !== 'knight' && hasDecoded3d(MASCOT_3D_URLS.knight)) {
      return MASCOT_3D_URLS.knight;
    }
    return '';
  }

  function resolve3dPawsUrl(preset) {
    const clean = FORM_IDS.has(preset) ? preset : 'knight';
    const formPaws = getFormPawsUrl(clean);
    if (hasDecoded3d(formPaws)) return formPaws;
    if (hasDecoded3d(MASCOT_3D_URLS.paws)) return MASCOT_3D_URLS.paws;
    return '';
  }

  function is3dReadyForPreset(preset) {
    const pawsUrl = resolve3dPawsUrl(preset);
    if (!pawsUrl) return false;
    return Boolean(resolve3dBackUrl(preset, effectiveMascotState(), false));
  }

  let textMeasureCtx = null;
  function getTextMeasureCtx() {
    if (textMeasureCtx !== null) return textMeasureCtx;
    try {
      if (typeof document !== 'undefined' && typeof document.createElement === 'function') {
        const c = document.createElement('canvas');
        const ctx = c && typeof c.getContext === 'function' ? c.getContext('2d') : null;
        if (ctx && typeof ctx.measureText === 'function') {
          textMeasureCtx = ctx;
          return textMeasureCtx;
        }
      }
    } catch { /* ignore */ }
    textMeasureCtx = false;
    return false;
  }

  function computeTypingCaretGaze(inputEl) {
    const val = String(inputEl?.value ?? '');
    const caret = (typeof inputEl?.selectionStart === 'number' && inputEl.selectionStart >= 0)
      ? Math.min(inputEl.selectionStart, val.length)
      : val.length;
    const before = val.slice(0, caret);
    const lastNl = before.lastIndexOf('\n');
    const lineIdx = lastNl >= 0 ? before.split('\n').length - 1 : 0;
    const curLine = lastNl >= 0 ? before.slice(lastNl + 1) : before;

    let boxW = 0;
    try {
      boxW = Number(inputEl?.clientWidth || inputEl?.getBoundingClientRect?.()?.width || 0);
    } catch { /* ignore */ }

    let wrappedRows = 0;
    let progress = 0;
    const mctx = getTextMeasureCtx();
    const cs = (mctx && inputEl && typeof window.getComputedStyle === 'function')
      ? (() => { try { return window.getComputedStyle(inputEl); } catch { return null; } })()
      : null;

    if (mctx && cs && boxW > 80) {
      const padL = parseFloat(cs.paddingLeft) || 0;
      const padR = parseFloat(cs.paddingRight) || 0;
      const innerW = Math.max(80, boxW - padL - padR - 4);
      const fontSize = cs.fontSize || '14px';
      const fontFamily = cs.fontFamily || 'sans-serif';
      const fontWeight = cs.fontWeight || '400';
      mctx.font = `${fontWeight} ${fontSize} ${fontFamily}`;
      const textPx = curLine.length > 0 ? Math.max(0, Number(mctx.measureText(curLine)?.width) || 0) : 0;
      const isSingleLineInput = String(inputEl?.tagName || '').toUpperCase() === 'INPUT';
      if (isSingleLineInput) {
        wrappedRows = 0;
        progress = clamp(textPx / innerW, 0, 1);
      } else {
        wrappedRows = textPx > 0 ? Math.floor((textPx - 0.5) / innerW) : 0;
        const xInLine = textPx > 0 ? (textPx - wrappedRows * innerW) : 0;
        progress = clamp(xInLine / innerW, 0, 1);
      }
    } else {
      let weightedLen = 0;
      for (let i = 0; i < curLine.length; i++) {
        const code = curLine.charCodeAt(i);
        weightedLen += code >= 0x2e80 ? 1.8 : 1.0;
      }
      const cols = boxW > 80 ? Math.max(18, Math.round((boxW - 28) / 8.0)) : 34;
      wrappedRows = weightedLen > 0 ? Math.floor((weightedLen - 0.01) / cols) : 0;
      const colPos = weightedLen > 0 ? (weightedLen - wrappedRows * cols) : 0;
      progress = clamp(colPos / cols, 0, 1);
    }

    // Map horizontal caret progression left->right across [-0.85, +0.65], looking gently down (+0.72..+0.84)
    const gazeX = Number((-0.85 + progress * 1.50).toFixed(3));
    const gazeY = Number(clamp(0.72 + Math.min(2, lineIdx + wrappedRows) * 0.05, 0.72, 0.84).toFixed(3));
    return {
      gazeX,
      gazeY,
      progress: Number(progress.toFixed(3)),
      caret,
      lineIdx,
      wrappedRows,
      totalLen: val.length,
    };
  }

  function syncInstanceLiveFace(inst, preset, state, ready3d) {
    if (!inst) return false;
    const lf = inst.liveFace;
    const enabled = Boolean(preset === 'knight' && ready3d && lf && lf.isReady());
    inst.liveFaceEnabled = enabled;
    inst.backWrap.dataset.liveFace = enabled ? '1' : '0';
    if (!lf) return false;

    lf.setMoodState(state, {
      nap: napMode,
      cheer: cheerActive,
      patting: inst.backWrap.dataset.patting === '1',
    });
    const canRun = Boolean(enabled && isInstanceVisible(inst) && !reducedMotion.matches);
    lf.setActive(canRun);
    const zeroTf = 'translate3d(0px, 0px, 0px) rotate(0deg)';
    const hasResidualOuterTf = Boolean(
      inst.lastBackTransform !== zeroTf
      || inst.lastPawsTransform !== zeroTf
      || inst.committedBack?.tx || inst.committedBack?.ty || inst.committedBack?.yaw
      || inst.committedPaws?.tx || inst.committedPaws?.ty || inst.committedPaws?.yaw,
    );
    if (enabled && !reducedMotion.matches && (isInstanceVisible(inst) || hasResidualOuterTf)) {
      const nowTs = typeof performance !== 'undefined' && typeof performance.now === 'function'
        ? performance.now()
        : Date.now();
      applyContinuous3dGaze(inst, 0, 0, 0, 0, 0, 0, nowTs, true, true);
    }
    if (enabled && reducedMotion.matches && isInstanceVisible(inst)) {
      lf.renderStaticFrame();
    }
    return enabled;
  }

  function pushPointerToLiveFace(inst) {
    if (!inst || !inst.liveFace) return;
    if (!pointerActive) {
      inst.liveFace.setPointerTarget(0, 0, false);
      return;
    }
    const now = typeof performance !== 'undefined' && typeof performance.now === 'function' ? performance.now() : Date.now();
    let rect = inst.cachedRect;
    if (!rect || !rect.width || (now - (inst.cachedRectAt || 0)) >= 240) {
      try {
        const r = inst.backWrap.getBoundingClientRect();
        if (r && r.width > 0) {
          inst.cachedRect = r;
          inst.cachedRectAt = now;
          rect = r;
        }
      } catch { /* ignore */ }
    }
    if (!rect || !rect.width) {
      inst.liveFace.setPointerTarget(0, 0, false);
      return;
    }
    const cx = rect.left + rect.width * 0.5;
    const cy = rect.top + rect.height * 0.52;
    const dx = applyDeadzone(pointerX - cx, 4);
    const dy = applyDeadzone(pointerY - cy, 4);
    inst.liveFace.setPointerTarget(clamp(dx / 320, -1, 1), clamp(dy / 260, -1, 1), true);
  }

  function syncInstance3dSprites(inst) {
    if (!inst) return;
    const preset = resolveVisualPreset(currentFormId);
    const state = effectiveMascotState();
    const blinking = inst.backWrap.dataset.blinking === '1' || (napMode && !cheerActive && !typingActive);
    const ready3d = is3dReadyForPreset(preset);
    const nextRenderer = ready3d ? '3d' : 'svg';
    rendererMode = nextRenderer;
    inst.backWrap.dataset.mascotRenderer = nextRenderer;
    inst.frontWrap.dataset.mascotRenderer = nextRenderer;

    if (inst.penguinBadgeImg) {
      const pUrl = resolveMascotUrl('/brand/saber-penguin-companion.webp');
      if (pUrl && inst.penguinBadgeImg.getAttribute('src') !== pUrl) {
        inst.penguinBadgeImg.setAttribute('src', pUrl);
      }
    }

    if (ready3d) {
      let backUrl = resolve3dBackUrl(preset, state, blinking);
      // Avoid flashing back to knight while a non-knight form neutral sprite is still decoding
      if (preset !== 'knight' && MASCOT_3D_URLS[preset]
          && mascot3dAvailable.get(MASCOT_3D_URLS[preset]) === true
          && !mascot3dDecoded.has(MASCOT_3D_URLS[preset])
          && inst.backImg?.getAttribute('src')) {
        backUrl = '';
      }
      const pawsUrl = resolve3dPawsUrl(preset);
      if (inst.backImg && backUrl) {
        const versionedBack = resolveMascotUrl(backUrl);
        inst.backImg.dataset.rawUrl = backUrl;
        if (inst.backImg.getAttribute('src') !== versionedBack) {
          inst.backImg.setAttribute('src', versionedBack);
        }
      }
      if (inst.pawsImg && pawsUrl) {
        const versionedPaws = resolveMascotUrl(pawsUrl);
        inst.pawsImg.dataset.rawUrl = pawsUrl;
        if (inst.pawsImg.getAttribute('src') !== versionedPaws) {
          inst.pawsImg.setAttribute('src', versionedPaws);
        }
      }
    }
    syncInstanceLiveFace(inst, preset, state, ready3d);
  }

  function preloadUrls(urls, seq = probeSeq) {
    if (!Array.isArray(urls) || !urls.length || typeof Image !== 'function') return;
    for (const url of urls) {
      if (mascot3dAvailable.get(url) !== true) continue;
      const versioned = resolveMascotUrl(url);
      if (mascot3dDecoded.has(url) && mascot3dLoadedVersion.get(url) === versioned) continue;
      if (mascot3dPreloadCache.get(url)?.src === versioned) continue;
      const probe = new Image();
      probe.decoding = 'async';
      mascot3dPreloadCache.set(url, {probe, src: versioned});
      const markDecoded = () => {
        if (seq !== probeSeq) return;
        if ((probe.naturalWidth || 0) > 0) {
          mascot3dLoadedVersion.set(url, versioned);
          mascot3dDecoded.add(url);
          syncAllInstances();
        }
      };
      probe.onload = () => {
        if (seq !== probeSeq) return;
        if (typeof probe.decode === 'function') {
          probe.decode().then(markDecoded, markDecoded);
        } else {
          markDecoded();
        }
      };
      probe.onerror = () => {
        if (seq !== probeSeq) return;
        mascot3dAvailable.set(url, false);
        mascot3dDecoded.delete(url);
        mascot3dLoadedVersion.delete(url);
        mascot3dPreloadCache.delete(url);
        // If a form-specific paws fails, trigger on-demand fallback preload for knight paws
        if (url !== MASCOT_3D_URLS.paws && url.includes('saber-mascot-paws-')
            && mascot3dAvailable.get(MASCOT_3D_URLS.paws) === true
            && !mascot3dDecoded.has(MASCOT_3D_URLS.paws)) {
          preloadUrls([MASCOT_3D_URLS.paws], seq);
        }
        syncAllInstances();
      };
      probe.src = versioned;
    }
  }

  function preloadFormSprites(preset, seq = probeSeq) {
    const formUrls = getFormAssetUrls(preset).filter(u => mascot3dAvailable.get(u) === true);
    const formPaws = getFormPawsUrl(preset);
    if (mascot3dAvailable.get(formPaws) !== true && mascot3dAvailable.get(MASCOT_3D_URLS.paws) === true) {
      if (!formUrls.includes(MASCOT_3D_URLS.paws)) formUrls.push(MASCOT_3D_URLS.paws);
    }
    preloadUrls(formUrls, seq);
    syncAllInstances();
  }

  function preloadAvailable3dSprites(seq = probeSeq) {
    const availableUrls = Object.values(MASCOT_3D_URLS).filter(u => mascot3dAvailable.get(u) === true);
    if (!availableUrls.length || typeof Image !== 'function') {
      rendererMode = 'svg';
      syncAllInstances();
      return;
    }
    // v3.5 25-sprite manifest: lazy-preload only the active form's 5 sprites on demand.
    // Legacy <= 9-sprite manifests preload all available sprites for backward compatibility.
    if (availableUrls.length > 9) {
      preloadFormSprites(resolveVisualPreset(currentFormId), seq);
      return;
    }
    preloadUrls(availableUrls, seq);
    syncAllInstances();
  }

  async function checkMascot3dAvailability(forceRefresh = false) {
    if (mascot3dCheckStarted && !forceRefresh) return rendererMode;
    mascot3dCheckStarted = true;
    const mySeq = ++probeSeq;
    try {
      if (forceRefresh && typeof window.AvalonAssetManifest?.refresh === 'function') {
        await window.AvalonAssetManifest.refresh();
      } else if (typeof window.AvalonAssetManifest?.ready === 'function') {
        await window.AvalonAssetManifest.ready();
      }
    } catch { /* ignore manifest offline errors */ }
    if (mySeq !== probeSeq) return rendererMode;

    const anyAvailable = readMascotAvailabilityFromManifest();
    if (anyAvailable) {
      preloadAvailable3dSprites(mySeq);
    } else {
      rendererMode = 'svg';
      syncAllInstances();
    }
    return rendererMode;
  }

  function syncInstanceAttrs(inst) {
    const meta = resolveFormMeta(currentFormId);
    const state = effectiveMascotState();
    inst.host.dataset.mascotDeployed = deployed ? '1' : '0';
    inst.backWrap.dataset.mascotForm = meta.preset;
    inst.backWrap.dataset.mascotState = state;
    inst.backWrap.dataset.mascotDeployed = deployed ? '1' : '0';
    inst.backWrap.dataset.mascotNap = napMode ? '1' : '0';
    inst.frontWrap.dataset.mascotForm = meta.preset;
    inst.frontWrap.dataset.mascotState = state;
    inst.frontWrap.dataset.mascotDeployed = deployed ? '1' : '0';
    inst.frontWrap.dataset.mascotNap = napMode ? '1' : '0';
    syncInstance3dSprites(inst);
    const statusLabel = napMode ? '小憩打盹中' : (STATE_LABELS[state] || state);
    inst.triggerBtn.title = `Saber · ${meta.name}（${statusLabel}）— 单击轻拍互动，右键或角标打开菜单`;
    if (inst.popoverOpen) renderPopover(inst);
  }

  function syncAllInstances() {
    for (const inst of instances) syncInstanceAttrs(inst);
  }

  function closeAllPopovers(exceptInst = null) {
    for (const inst of instances) {
      if (inst === exceptInst) continue;
      if (inst.popoverOpen) {
        inst.popoverOpen = false;
        inst.popover.hidden = true;
        inst.triggerBtn.setAttribute('aria-expanded', 'false');
        if (inst.menuBadgeBtn) inst.menuBadgeBtn.setAttribute('aria-expanded', 'false');
      }
    }
  }

  function openPopover(inst = instances[0]) {
    if (!inst) return;
    closeAllPopovers(inst);
    inst.popoverOpen = true;
    renderPopover(inst);
    inst.popover.hidden = false;
    inst.triggerBtn.setAttribute('aria-expanded', 'true');
    if (inst.menuBadgeBtn) inst.menuBadgeBtn.setAttribute('aria-expanded', 'true');
    if (!reducedMotion.matches && typeof inst.popover.animate === 'function') {
      const popPreset = window.AvalonMotion?.getPreset?.('popover');
      inst.popover.animate(
        [
          {opacity: 0, transform: 'translateY(6px) scale(0.96)'},
          {opacity: 1, transform: 'translateY(0px) scale(1)'},
        ],
        {
          duration: popPreset?.duration || 200,
          easing: popPreset?.easing || 'cubic-bezier(0.22, 1, 0.36, 1)',
          fill: 'none',
        },
      );
    }
  }

  function togglePopover(inst) {
    if (!inst) return;
    if (inst.popoverOpen) {
      closeAllPopovers();
    } else {
      openPopover(inst);
    }
  }

  function renderPopover(inst) {
    const meta = resolveFormMeta(currentFormId);
    const state = effectiveMascotState();
    const stateText = derivedState?.label || STATE_LABELS[state] || '待机';
    const detailText = String(derivedState?.detail || meta.motto || '').trim();
    const cmdStatus = window.avalonSanctuary?.getCommanderState?.()?.status || null;
    const rtRaw = String(cmdStatus?.runtime_mode || cmdStatus?.framework || '').trim().toLowerCase();
    const runtimeChipText = cmdStatus?.running
      ? (rtRaw === 'native-lite' ? '原生内核在线' : 'ADK 引擎在线')
      : stateText;
    const dirState = window.AvalonSaberDirector?.getState?.() || null;
    const stagePinned = Boolean(dirState?.pinned);
    const popSig = `${meta.preset}|${runtimeChipText}|${detailText}|${isOwner ? 1 : 0}|${stagePinned ? 1 : 0}|${napMode ? 1 : 0}`;
    if (inst._lastPopSig === popSig && inst.popover.children?.length) return;
    inst._lastPopSig = popSig;

    const head = el('div', '', 'cm-pop-head');
    const titleWrap = el('div', '', 'cm-pop-title-wrap');
    const pill = el('span', napMode ? '小憩打盹中' : runtimeChipText, 'cm-pop-pill');
    if (cmdStatus?.running && !napMode) pill.dataset.runtimeMode = rtRaw === 'native-lite' ? 'native-lite' : 'google-adk';
    titleWrap.append(
      el('strong', `Saber · ${meta.name}`, 'cm-pop-title'),
      pill,
    );
    const closeBtn = el('button', '×', 'cm-pop-close');
    closeBtn.type = 'button';
    closeBtn.setAttribute('aria-label', '关闭快捷菜单');
    closeBtn.addEventListener('click', ev => {
      ev.stopPropagation();
      closeAllPopovers();
    });
    head.append(titleWrap, closeBtn);

    const detail = el('p', detailText, 'cm-pop-detail');

    const formsLabel = el('span', 'Saber 当前形态', 'cm-pop-section-label');
    const formGrid = el('div', '', 'cm-pop-forms');
    formGrid.setAttribute('role', 'group');
    formGrid.setAttribute('aria-label', 'Saber 形态入口');
    for (const f of FORMS) {
      const active = f.id === meta.preset;
      const isFolded = f.id !== 'knight' && !active;
      const btn = el('button', '', 'cm-pop-form-btn' + (active ? ' is-active' : ''));
      btn.type = 'button';
      btn.dataset.form = f.id;
      if (f.id !== 'knight') btn.dataset.knightFirstFolded = '1';
      if (isFolded) btn.hidden = true;
      btn.setAttribute('aria-pressed', String(active));
      btn.append(svgGlyph(`icon-preset-${f.id}`, 'glyph cm-pop-form-glyph'), el('span', f.name));
      btn.addEventListener('click', ev => {
        ev.stopPropagation();
        setForm(f.id, {announce: true});
      });
      formGrid.append(btn);
    }

    const actions = el('div', '', 'cm-pop-actions');
    if (window.AvalonSaberDirector) {
      const stageBtn = el('button', '', 'quiet cm-pop-stage-btn');
      stageBtn.type = 'button';
      stageBtn.append(
        svgGlyph('icon-star-pet', 'glyph cm-pop-action-glyph'),
        el('span', stagePinned ? '回到窗沿' : '唤出驻场'),
      );
      stageBtn.addEventListener('click', ev => {
        ev.stopPropagation();
        closeAllPopovers();
        const layDs = document.querySelector?.('.layout')?.dataset;
        if (!stagePinned && layDs?.sanctuary === 'sanctuary') {
          window.avalonSanctuary?.setMode?.('focus', false);
        }
        window.AvalonSaberDirector.setPinned?.(!stagePinned);
      });
      actions.append(stageBtn);
    }
    const cmdBtn = el('button', '', 'primary cm-pop-cta');
    cmdBtn.type = 'button';
    cmdBtn.append(svgGlyph('icon-shield', 'glyph cm-pop-action-glyph'), el('span', '统筹指挥台'));
    cmdBtn.addEventListener('click', ev => {
      ev.stopPropagation();
      closeAllPopovers();
      if (typeof callbacks.onOpenCommander === 'function') {
        callbacks.onOpenCommander();
      } else {
        window.avalonSanctuary?.setTab?.('commander', false);
        window.avalonSanctuary?.setMode?.('sanctuary', false);
      }
    });
    actions.append(cmdBtn);

    if (isOwner) {
      const pairBtn = el('button', '', 'quiet cm-pop-pair');
      pairBtn.type = 'button';
      pairBtn.append(svgGlyph('icon-link', 'glyph cm-pop-action-glyph'), el('span', '多端配对'));
      pairBtn.addEventListener('click', ev => {
        ev.stopPropagation();
        closeAllPopovers();
        if (typeof callbacks.onOpenPairing === 'function') {
          callbacks.onOpenPairing();
        } else {
          window.avalonPairing?.open?.();
        }
      });
      actions.append(pairBtn);
    }

    inst.popover.replaceChildren(head, detail, formsLabel, formGrid, actions);
  }

  /* ==========================================================================
   * Continuous Spring-Damped Gaze Tracking (Strict-CSP Persistent WAAPI Slot,
   * ±12px Deadzone, ±3.5deg Clamp, 12-15Hz Quantized Threshold, 0 Idle Allocs)
   * ========================================================================== */
  const GAZE_DEADZONE_PX = 12;
  const GAZE_MAX_YAW_DEG = 3.5;
  const GAZE_MAX_TX_PX = 2.8;
  const GAZE_MAX_TY_PX = 2.1;
  const GAZE_MIN_COMMIT_INTERVAL_MS = 72;
  const GAZE_POS_THRESHOLD_PX = 0.25;
  const GAZE_YAW_THRESHOLD_DEG = 0.15;
  const GAZE_TRANSITION_MS = 120;

  function applyDeadzone(deltaPx, deadzone = GAZE_DEADZONE_PX) {
    if (Math.abs(deltaPx) <= deadzone) return 0;
    return deltaPx > 0 ? deltaPx - deadzone : deltaPx + deadzone;
  }

  function cancelGazeAnims(inst) {
    if (!inst) return;
    if (inst.backGazeAnim) {
      try { inst.backGazeAnim.cancel(); } catch { /* ignore */ }
      inst.backGazeAnim = null;
    }
    if (inst.pawsGazeAnim) {
      try { inst.pawsGazeAnim.cancel(); } catch { /* ignore */ }
      inst.pawsGazeAnim = null;
    }
    inst.lastBackTransform = 'translate3d(0px, 0px, 0px) rotate(0deg)';
    inst.lastPawsTransform = 'translate3d(0px, 0px, 0px) rotate(0deg)';
    if (inst.committedBack) {
      inst.committedBack.tx = 0;
      inst.committedBack.ty = 0;
      inst.committedBack.yaw = 0;
      inst.committedBack.at = -Infinity;
    }
    if (inst.committedPaws) {
      inst.committedPaws.tx = 0;
      inst.committedPaws.ty = 0;
      inst.committedPaws.yaw = 0;
      inst.committedPaws.at = -Infinity;
    }
  }

  function resetAllGazeImmediately() {
    if (gazeRafId) {
      if (typeof window.cancelAnimationFrame === 'function') {
        window.cancelAnimationFrame(gazeRafId);
      }
      gazeRafId = 0;
    }
    gazeLastTs = 0;
    for (const inst of instances) {
      inst.gx = 0;
      inst.gy = 0;
      inst.vx = 0;
      inst.vy = 0;
      inst.px = 0;
      inst.py = 0;
      inst.yaw = 0;
      inst.pitch = 0;
      inst.tx = 0;
      inst.ty = 0;
      cancelGazeAnims(inst);
      inst.eyeLTrack.setAttribute('transform', 'translate(0 0)');
      inst.eyeRTrack.setAttribute('transform', 'translate(0 0)');
      inst.headRig.setAttribute('transform', 'translate(0 0) rotate(0 60 56)');
      inst.backWrap.dataset.gazeX = '0';
      inst.backWrap.dataset.gazeY = '0';
      inst.backWrap.dataset.blinking = '0';
      if (rendererMode === '3d') syncInstance3dSprites(inst);
    }
  }

  function commitContinuousGazeLayer(
    inst,
    elNode,
    animKey,
    transformKey,
    committed,
    tx,
    ty,
    yaw,
    nowTs,
    isSettling,
    lockZero = false,
  ) {
    if (!elNode || typeof elNode.animate !== 'function') return false;
    const existing = inst[animKey];
    if (lockZero) {
      const zeroTransform = 'translate3d(0px, 0px, 0px) rotate(0deg)';
      const prevTransform = inst[transformKey] || zeroTransform;
      if (existing && prevTransform === zeroTransform && committed.tx === 0 && committed.ty === 0 && committed.yaw === 0) {
        return false;
      }
      // Snap IMMEDIATELY to 0px/0deg on both keyframes (zero 120ms asymmetric drift when switching back to knight!)
      // while preserving the exact single persistent WAAPI slot contract (backStageAnimCount===1 && pawsRigAnimCount===1).
      if (existing && existing.effect && typeof existing.effect.setKeyframes === 'function') {
        existing.effect.setKeyframes([{transform: zeroTransform}, {transform: zeroTransform}]);
        try {
          existing.currentTime = 0;
          if (typeof existing.play === 'function') existing.play();
        } catch { /* ignore */ }
      } else {
        if (existing) {
          try { existing.cancel(); } catch { /* ignore */ }
        }
        inst[animKey] = elNode.animate(
          [{transform: zeroTransform}, {transform: zeroTransform}],
          {duration: GAZE_TRANSITION_MS, easing: 'cubic-bezier(0.22, 1, 0.36, 1)', fill: 'forwards'},
        );
      }
      inst[transformKey] = zeroTransform;
      committed.tx = 0;
      committed.ty = 0;
      committed.yaw = 0;
      committed.at = nowTs;
      return true;
    }

    const dtx = Math.abs(tx - committed.tx);
    const dty = Math.abs(ty - committed.ty);
    const dyaw = Math.abs(yaw - committed.yaw);
    const isRestSnap = isSettling
      && tx === 0 && ty === 0 && yaw === 0
      && (committed.tx !== 0 || committed.ty !== 0 || committed.yaw !== 0);
    const exceedsThreshold = dtx >= GAZE_POS_THRESHOLD_PX
      || dty >= GAZE_POS_THRESHOLD_PX
      || dyaw >= GAZE_YAW_THRESHOLD_DEG;
    if (!exceedsThreshold && !isRestSnap) return false;
    if (!isRestSnap && (nowTs - committed.at) < GAZE_MIN_COMMIT_INTERVAL_MS) return false;

    const nextTransform = `translate3d(${tx.toFixed(2)}px, ${ty.toFixed(2)}px, 0px) rotate(${yaw.toFixed(2)}deg)`;
    const prevTransform = inst[transformKey] || 'translate3d(0px, 0px, 0px) rotate(0deg)';
    if (nextTransform === prevTransform) return false;

    if (existing && existing.effect && typeof existing.effect.setKeyframes === 'function') {
      existing.effect.setKeyframes([{transform: prevTransform}, {transform: nextTransform}]);
      try {
        existing.currentTime = 0;
        if (typeof existing.play === 'function') existing.play();
      } catch { /* ignore */ }
    } else {
      if (existing) {
        try { existing.cancel(); } catch { /* ignore */ }
      }
      inst[animKey] = elNode.animate(
        [{transform: prevTransform}, {transform: nextTransform}],
        {duration: GAZE_TRANSITION_MS, easing: 'cubic-bezier(0.22, 1, 0.36, 1)', fill: 'forwards'},
      );
    }
    inst[transformKey] = nextTransform;
    committed.tx = tx;
    committed.ty = ty;
    committed.yaw = yaw;
    committed.at = nowTs;
    return true;
  }

  function applyContinuous3dGaze(inst, tx, ty, yaw, ptx, pty, pyaw, nowTs = 0, isSettling = false, lockZero = false) {
    commitContinuousGazeLayer(
      inst,
      inst.back3dStage,
      'backGazeAnim',
      'lastBackTransform',
      inst.committedBack,
      tx,
      ty,
      yaw,
      nowTs,
      isSettling,
      lockZero,
    );
    commitContinuousGazeLayer(
      inst,
      inst.pawsRig,
      'pawsGazeAnim',
      'lastPawsTransform',
      inst.committedPaws,
      ptx,
      pty,
      pyaw,
      nowTs,
      isSettling,
      lockZero,
    );
  }

  function updateGazeFrame(nowTs = 0) {
    gazeRafId = 0;
    if (reducedMotion.matches || !isPageActive()) {
      gazeLastTs = 0;
      return;
    }
    const ts = Number(nowTs) || (typeof performance !== 'undefined' ? performance.now() : Date.now());
    const dt = gazeLastTs > 0 ? clamp((ts - gazeLastTs) / 1000, 0.008, 0.05) : 0.016;
    gazeLastTs = ts;

    // Underdamped-to-critical smooth spring constants for head + lagged paws differential
    const stiffness = 135;
    const damping = 21;
    let needsMore = false;
    const state = effectiveMascotState();

    for (const inst of instances) {
      if (!isInstanceVisible(inst)) continue;
      const rect = inst.cachedRect;
      let targetX = 0;
      let targetY = 0;

      if (inst.inputFocused || typingActive) {
        // Focus gaze gently follows typing caret across the composer input
        targetX = typingActive ? inst.typingGazeX : -0.28;
        targetY = typingActive ? inst.typingGazeY : 0.44;
        if (pointerActive && rect && rect.width) {
          const cx = rect.left + rect.width * 0.5;
          const cy = rect.top + rect.height * 0.52;
          const dx = applyDeadzone(pointerX - cx, GAZE_DEADZONE_PX);
          const dy = applyDeadzone(pointerY - cy, GAZE_DEADZONE_PX);
          const ptrWeight = typingActive ? 0.14 : 0.35;
          targetX = clamp(targetX + clamp(dx / 560, -0.38, 0.38) * ptrWeight, -1, 1);
          targetY = clamp(targetY + clamp(dy / 460, -0.28, 0.28) * (typingActive ? 0.12 : 0.28), -1, 1);
        }
      } else if (state === 'thinking' || state === 'relaying' || state === 'collaborating') {
        targetX = 0.24;
        targetY = -0.22;
        if (pointerActive && rect && rect.width) {
          const cx = rect.left + rect.width * 0.5;
          const cy = rect.top + rect.height * 0.52;
          const dx = applyDeadzone(pointerX - cx, GAZE_DEADZONE_PX);
          const dy = applyDeadzone(pointerY - cy, GAZE_DEADZONE_PX);
          targetX = clamp(targetX + clamp(dx / 460, -0.5, 0.5) * 0.5, -1, 1);
          targetY = clamp(targetY + clamp(dy / 380, -0.4, 0.4) * 0.4, -1, 1);
        }
      } else if (pointerActive && rect && rect.width) {
        const cx = rect.left + rect.width * 0.5;
        const cy = rect.top + rect.height * 0.52;
        const dx = applyDeadzone(pointerX - cx, GAZE_DEADZONE_PX);
        const dy = applyDeadzone(pointerY - cy, GAZE_DEADZONE_PX);
        targetX = clamp(dx / 360, -1, 1);
        targetY = clamp(dy / 300, -1, 1);
      }

      // Semi-implicit Euler spring integration
      const ax = (targetX - inst.gx) * stiffness - inst.vx * damping;
      const ay = (targetY - inst.gy) * stiffness - inst.vy * damping;
      inst.vx += ax * dt;
      inst.vy += ay * dt;
      inst.gx = clamp(inst.gx + inst.vx * dt, -1.08, 1.08);
      inst.gy = clamp(inst.gy + inst.vy * dt, -1.08, 1.08);

      // Lagged paws micro-differential follow-through (subtle counter-anchored grip)
      const pawAlpha = clamp(dt * 8.5, 0.05, 0.35);
      inst.px += (inst.gx - inst.px) * pawAlpha;
      inst.py += (inst.gy - inst.py) * pawAlpha;

      const instSettled = !(Math.abs(targetX - inst.gx) > 0.008
          || Math.abs(targetY - inst.gy) > 0.008
          || Math.abs(inst.vx) > 0.015
          || Math.abs(inst.vy) > 0.015
          || Math.abs(inst.gx - inst.px) > 0.01);
      if (!instSettled) {
        needsMore = true;
      } else {
        inst.vx = 0;
        inst.vy = 0;
        if (targetX === 0 && Math.abs(inst.gx) < 0.02) { inst.gx = 0; inst.px = 0; }
        if (targetY === 0 && Math.abs(inst.gy) < 0.02) { inst.gy = 0; inst.py = 0; }
      }

      const yaw = clamp(inst.gx * GAZE_MAX_YAW_DEG, -GAZE_MAX_YAW_DEG, GAZE_MAX_YAW_DEG);
      const pitch = clamp(inst.gy * 2.4, -2.4, 2.4);
      const tx = clamp(inst.gx * GAZE_MAX_TX_PX, -GAZE_MAX_TX_PX, GAZE_MAX_TX_PX);
      const ty = clamp(inst.gy * GAZE_MAX_TY_PX, -GAZE_MAX_TY_PX, GAZE_MAX_TY_PX);
      inst.yaw = yaw;
      inst.pitch = pitch;
      inst.tx = tx;
      inst.ty = ty;

      // SVG fallback rig (eyes track slightly faster than head tilt)
      const eyeDx = (clamp(inst.gx * 2.6, -2.8, 2.8)).toFixed(2);
      const eyeDy = (clamp(inst.gy * 1.9, -2.0, 2.0)).toFixed(2);
      const headDx = (tx * 0.42).toFixed(2);
      const headDy = (ty * 0.42).toFixed(2);
      inst.eyeLTrack.setAttribute('transform', `translate(${eyeDx} ${eyeDy})`);
      inst.eyeRTrack.setAttribute('transform', `translate(${eyeDx} ${eyeDy})`);
      inst.headRig.setAttribute('transform', `translate(${headDx} ${headDy}) rotate(${yaw.toFixed(2)} 60 56)`);

      // Low-allocation 3D WAAPI transform (persistent KeyframeEffect slot + 12-15Hz threshold gate)
      // When the 5-layer Canvas 2D live face is active, lock BOTH outer .cm-3d-back-stage and .cm-3d-paws-rig
      // strictly to 0px/0deg on the rim (while preserving the single persistent WAAPI slot contract!),
      // delegating all head tilt/breath/gaze/ahoge motion inside Canvas around neckPivot so arms & half-fingers
      // stay 0.00px pixel-locked across every gaze angle and keystroke!
      if (inst.liveFaceEnabled) {
        applyContinuous3dGaze(inst, 0, 0, 0, 0, 0, 0, ts, true, true);
      } else {
        const ptx = typingActive ? 0 : clamp(inst.px * 0.40, -0.45, 0.45);
        const pty = typingActive ? 0.38 : clamp(inst.py * 0.25, -0.32, 0.32);
        const pyaw = typingActive ? 0 : clamp(inst.px * 0.35, -0.40, 0.40);
        applyContinuous3dGaze(inst, tx, ty, yaw, ptx, pty, pyaw, ts, instSettled, false);
      }
    }

    if (needsMore && !reducedMotion.matches && isPageActive()) {
      gazeRafId = window.requestAnimationFrame(updateGazeFrame);
    } else {
      gazeLastTs = 0;
    }
  }

  function wakeGaze() {
    if (reducedMotion.matches || !isPageActive() || gazeRafId) return;
    gazeRafId = window.requestAnimationFrame(updateGazeFrame);
  }

  function performBlink(doubleRemaining = 0) {
    if (reducedMotion.matches || !isPageActive()) {
      clearTimeout(blinkTimer);
      blinkTimer = null;
      return;
    }
    for (const inst of instances) {
      if (isInstanceVisible(inst) && !inst.liveFaceEnabled) {
        inst.backWrap.dataset.blinking = '1';
        if (rendererMode === '3d') syncInstance3dSprites(inst);
      }
    }
    clearTimeout(blinkClearTimer);
    blinkClearTimer = setTimeout(() => {
      for (const inst of instances) {
        if (inst.backWrap.dataset.blinking === '1') {
          inst.backWrap.dataset.blinking = '0';
          if (rendererMode === '3d' && !inst.liveFaceEnabled) syncInstance3dSprites(inst);
        }
      }
      if (doubleRemaining > 0 && !reducedMotion.matches && isPageActive()) {
        blinkTimer = setTimeout(() => performBlink(doubleRemaining - 1), 115);
      } else {
        scheduleNextBlink();
      }
    }, 125);
  }

  function scheduleNextBlink() {
    clearTimeout(blinkTimer);
    blinkTimer = null;
    if (reducedMotion.matches || !isPageActive()) return;
    // Focus typing stretches blink interval naturally (4.5s-7.5s vs idle 2.6s-5.5s)
    const minMs = typingActive ? 4500 : 2600;
    const spanMs = typingActive ? 3000 : 2900;
    const delayMs = minMs + Math.random() * spanMs;
    blinkTimer = setTimeout(() => {
      const doubleBlink = Math.random() < 0.22 ? 1 : 0;
      performBlink(doubleBlink);
    }, delayMs);
  }

  /* ==========================================================================
   * Emotion State Micro-Animations: Typing Tap, Send Cheer + Penguin, Sync Pulse,
   * Form Stardust Transition, & Head-Pat Easter Egg Bubble
   * ========================================================================== */
  function setDeployed(nextDeployed) {
    const flag = Boolean(nextDeployed);
    if (flag === deployed) {
      syncAllInstances();
      return deployed;
    }
    deployed = flag;
    if (deployed) {
      closeAllPopovers();
      for (const inst of instances) {
        if (inst.patBubble) inst.patBubble.hidden = true;
      }
      suspendAnimationLoops();
    }
    syncAllInstances();
    if (!deployed && !reducedMotion.matches && isPageActive()) {
      wakeGaze();
      scheduleNextBlink();
    }
    dispatchMascotEvent('avalon:mascot-deployed-changed', {deployed});
    return deployed;
  }

  function setNapMode(nextNap) {
    const flag = Boolean(nextNap);
    if (flag) {
      typingActive = false;
      clearTimeout(typingTimer);
      typingTimer = null;
    }
    if (flag === napMode) {
      if (flag) syncAllInstances();
      return napMode;
    }
    napMode = flag;
    syncAllInstances();
    if (!napMode && !deployed && !reducedMotion.matches && isPageActive()) {
      wakeGaze();
      scheduleNextBlink();
    }
    return napMode;
  }

  function triggerTypingTap(inst, caretInfo = null) {
    if (napMode) napMode = false;
    typingActive = true;
    const info = caretInfo || (inst?.inputEl ? computeTypingCaretGaze(inst.inputEl) : null);
    if (inst && info) {
      inst.typingGazeX = info.gazeX;
      inst.typingGazeY = info.gazeY;
    }
    syncAllInstances();
    if (inst?.liveFace && info) {
      inst.liveFace.notifyTyping(info);
    }
    const curLen = inst?.inputEl ? String(inst.inputEl.value ?? '').length : 0;
    dispatchMascotEvent('avalon:saber-signal', {kind: 'user.typing', length: curLen});
    clearTimeout(typingTimer);
    typingTimer = setTimeout(() => {
      typingActive = false;
      syncAllInstances();
      wakeGaze();
    }, 1800);

    // Hands remain steadily gripping the composer rim (zero tapping/bouncing on pawsImg or SVG hands).
    // Only gentle gaze/head focus tilt watches the user type.
    if (reducedMotion.matches || !inst || !isInstanceVisible(inst)) return;
    const now = Date.now();
    if (now - lastTapAt < 180) return;
    lastTapAt = now;
    wakeGaze();
  }

  function triggerCheer() {
    if (napMode) napMode = false;
    cheerActive = true;
    typingActive = false;
    clearTimeout(typingTimer);
    for (const inst of instances) {
      inst.backWrap.dataset.cheerPenguin = '1';
      inst.liveFace?.notifySendCheer?.();
    }
    syncAllInstances();
    clearTimeout(cheerTimer);
    cheerTimer = setTimeout(() => {
      cheerActive = false;
      for (const inst of instances) {
        inst.backWrap.dataset.cheerPenguin = '0';
      }
      syncAllInstances();
    }, 1350);

    if (reducedMotion.matches) return;
    for (const inst of instances) {
      if (!isInstanceVisible(inst) || inst.liveFaceEnabled) continue;
      // Synchronized squash-stretch hop on both back & front layers so paws never detach
      if (typeof inst.backWrap.animate === 'function') {
        inst.backWrap.animate(
          [
            {transform: 'translateY(0px) scale(1, 1)'},
            {transform: 'translateY(1.5px) scale(1.03, 0.96)', offset: 0.18},
            {transform: 'translateY(-8px) scale(0.98, 1.04)', offset: 0.52},
            {transform: 'translateY(-1.5px) scale(1.01, 0.99)', offset: 0.78},
            {transform: 'translateY(0px) scale(1, 1)'},
          ],
          {duration: 540, easing: 'cubic-bezier(0.22, 1, 0.36, 1)', fill: 'none'},
        );
      }
      if (typeof inst.frontWrap.animate === 'function') {
        inst.frontWrap.animate(
          [
            {transform: 'translateY(0px) scale(1, 1)'},
            {transform: 'translateY(1.2px) scale(1.025, 0.97)', offset: 0.18},
            {transform: 'translateY(-6.5px) scale(0.985, 1.03)', offset: 0.52},
            {transform: 'translateY(-1.2px) scale(1.005, 0.995)', offset: 0.78},
            {transform: 'translateY(0px) scale(1, 1)'},
          ],
          {duration: 540, easing: 'cubic-bezier(0.22, 1, 0.36, 1)', fill: 'none'},
        );
      }
    }
  }

  function triggerSyncPulse(detail = {}) {
    syncPulseActive = true;
    for (const inst of instances) {
      inst.backWrap.dataset.syncPulse = '1';
    }
    syncAllInstances();
    clearTimeout(syncPulseTimer);
    syncPulseTimer = setTimeout(() => {
      syncPulseActive = false;
      for (const inst of instances) {
        inst.backWrap.dataset.syncPulse = '0';
      }
      syncAllInstances();
    }, 2200);

    if (!reducedMotion.matches) {
      for (const inst of instances) {
        if (!isInstanceVisible(inst) || inst.liveFaceEnabled) continue;
        if (typeof inst.backWrap.animate === 'function') {
          inst.backWrap.animate(
            [
              {transform: 'translateY(0px)'},
              {transform: 'translateY(2.2px)'},
              {transform: 'translateY(-2.4px)'},
              {transform: 'translateY(0px)'},
            ],
            {duration: 380, easing: 'cubic-bezier(0.22, 1, 0.36, 1)', fill: 'none'},
          );
        }
      }
    }
    dispatchMascotEvent('avalon:mascot-sync-pulse', {form: currentFormId, ...detail});
  }

  function triggerFormStardust(preset) {
    if (reducedMotion.matches) return;
    for (const inst of instances) {
      if (!inst?.backWrap) continue;
      inst.backWrap.dataset.formSwitching = '1';
      clearTimeout(inst.stardustTimer);
      inst.stardustTimer = setTimeout(() => {
        inst.backWrap.dataset.formSwitching = '0';
      }, 440);
      if (inst.back3dAura && typeof inst.back3dAura.animate === 'function') {
        inst.back3dAura.animate(
          [
            {transform: 'scale(0.92)', opacity: 0.32},
            {transform: 'scale(1.24)', opacity: 0.72},
            {transform: 'scale(1)', opacity: 0.28},
          ],
          {duration: 420, easing: 'cubic-bezier(0.22, 1, 0.36, 1)', fill: 'none'},
        );
      }
    }
    dispatchMascotEvent('avalon:mascot-form-stardust', {form: preset});
  }

  function pickPatLine(preset, isEasterEgg) {
    const bank = FORM_PAT_LINES[preset] || FORM_PAT_LINES.knight;
    if (isEasterEgg) return bank.easterEgg;
    const idx = Number(patLineCursor[preset] || 0) % bank.lines.length;
    patLineCursor[preset] = idx + 1;
    return bank.lines[idx];
  }

  function showPatBubble(inst, text, isEasterEgg) {
    if (!inst || !inst.patBubble) return;
    clearTimeout(inst.patBubbleTimer);
    inst.patBubbleText.textContent = text;
    inst.patBubble.dataset.easter = isEasterEgg ? '1' : '0';
    inst.patBubble.dataset.mascotForm = resolveVisualPreset(currentFormId);
    inst.patBubble.hidden = false;
    if (!reducedMotion.matches && typeof inst.patBubble.animate === 'function') {
      const popPreset = window.AvalonMotion?.getPreset?.('popover');
      inst.patBubble.animate(
        [
          {opacity: 0, transform: 'translateY(6px) scale(0.94)'},
          {opacity: 1, transform: 'translateY(0px) scale(1)'},
        ],
        {
          duration: popPreset?.duration || 210,
          easing: popPreset?.easing || 'cubic-bezier(0.22, 1, 0.36, 1)',
          fill: 'none',
        },
      );
    }
    inst.patBubbleTimer = setTimeout(() => {
      if (inst.patBubble) {
        inst.patBubble.hidden = true;
        inst.patBubble.dataset.easter = '0';
      }
    }, 2800);
  }

  function triggerHeadPat(inst = instances[0], nowOverride = null) {
    if (napMode) {
      napMode = false;
      syncAllInstances();
      dispatchMascotEvent('avalon:saber-signal', {kind: 'user.wake', source: 'head-pat'});
    }
    const target = inst || instances[0] || null;
    const now = (typeof nowOverride === 'number' && Number.isFinite(nowOverride)) ? nowOverride : Date.now();
    patTimestamps = patTimestamps.filter(t => now - t <= 3000);
    patTimestamps.push(now);
    const comboCount = patTimestamps.length;
    const isEasterEgg = comboCount >= 3;
    if (isEasterEgg) {
      patTimestamps = [];
    }

    const preset = resolveVisualPreset(currentFormId);
    const line = pickPatLine(preset, isEasterEgg);

    if (target) {
      showPatBubble(target, line, isEasterEgg);
      target.backWrap.dataset.patting = '1';
      target.liveFace?.notifyHeadPat?.(isEasterEgg);
      clearTimeout(target.patStateTimer);
      target.patStateTimer = setTimeout(() => {
        target.backWrap.dataset.patting = '0';
        syncInstanceAttrs(target);
      }, isEasterEgg ? 900 : 340);

      if (!reducedMotion.matches && !target.liveFaceEnabled) {
        const tapPreset = window.AvalonMotion?.getPreset?.('tap');
        const dur = isEasterEgg ? 360 : (tapPreset?.duration ? Math.max(220, tapPreset.duration) : 260);
        if (typeof target.backWrap.animate === 'function') {
          target.backWrap.animate(
            [
              {transform: 'translateY(0px) scale(1, 1)'},
              {transform: 'translateY(3px) scale(1.06, 0.92)', offset: 0.32},
              {transform: 'translateY(-3.5px) scale(0.97, 1.04)', offset: 0.68},
              {transform: 'translateY(0px) scale(1, 1)'},
            ],
            {duration: dur, easing: 'cubic-bezier(0.22, 1, 0.36, 1)', fill: 'none'},
          );
        }
        if (typeof target.frontWrap.animate === 'function') {
          target.frontWrap.animate(
            [
              {transform: 'translateY(0px) scale(1, 1)'},
              {transform: 'translateY(1.5px) scale(1.03, 0.96)', offset: 0.35},
              {transform: 'translateY(-1.8px) scale(0.99, 1.02)', offset: 0.7},
              {transform: 'translateY(0px) scale(1, 1)'},
            ],
            {duration: dur, easing: 'cubic-bezier(0.22, 1, 0.36, 1)', fill: 'none'},
          );
        }
      }
    }

    if (isEasterEgg) {
      triggerCheer();
    }

    const result = {form: preset, comboCount, isEasterEgg, line};
    dispatchMascotEvent('avalon:mascot-pat', result);
    return result;
  }

  function buildStardustSvg() {
    const svg = svgEl('svg', {
      viewBox: '0 0 120 90',
      class: 'cm-stardust-svg',
      'aria-hidden': 'true',
      focusable: 'false',
    });
    const pts = [
      {cx: 22, cy: 26, r: 4.2, cls: 'cm-sd-1'},
      {cx: 98, cy: 22, r: 4.8, cls: 'cm-sd-2'},
      {cx: 16, cy: 56, r: 3.4, cls: 'cm-sd-3'},
      {cx: 104, cy: 54, r: 3.8, cls: 'cm-sd-4'},
    ];
    for (const p of pts) {
      const inner = (p.r * 0.32).toFixed(2);
      const d = `M${p.cx},${(p.cy - p.r).toFixed(2)} L${(p.cx + Number(inner)).toFixed(2)},${(p.cy - Number(inner)).toFixed(2)} `
        + `L${(p.cx + p.r).toFixed(2)},${p.cy} L${(p.cx + Number(inner)).toFixed(2)},${(p.cy + Number(inner)).toFixed(2)} `
        + `L${p.cx},${(p.cy + p.r).toFixed(2)} L${(p.cx - Number(inner)).toFixed(2)},${(p.cy + Number(inner)).toFixed(2)} `
        + `L${(p.cx - p.r).toFixed(2)},${p.cy} L${(p.cx - Number(inner)).toFixed(2)},${(p.cy - Number(inner)).toFixed(2)} Z`;
      svg.append(svgEl('path', {d, class: `cm-sd-star ${p.cls}`}));
    }
    return svg;
  }

  function buildNapZzzSvg() {
    const svg = svgEl('svg', {
      viewBox: '0 0 38 34',
      class: 'cm-nap-zzz-svg',
      'aria-hidden': 'true',
      focusable: 'false',
    });
    svg.append(
      svgEl('path', {d: 'M4,26 L12,26 L4,32 L12,32', class: 'cm-nap-z cm-nap-z-1'}),
      svgEl('path', {d: 'M14,15 L23,15 L14,22 L23,22', class: 'cm-nap-z cm-nap-z-2'}),
      svgEl('path', {d: 'M25,4 L35,4 L25,12 L35,12', class: 'cm-nap-z cm-nap-z-3'}),
    );
    return svg;
  }

  function buildPenguinBadgeSvg() {
    const svg = svgEl('svg', {
      viewBox: '0 0 24 24',
      class: 'cm-cheer-penguin-svg',
      'aria-hidden': 'true',
      focusable: 'false',
    });
    svg.append(
      svgEl('circle', {cx: '12', cy: '13', r: '7.5', class: 'cm-pg-body'}),
      svgEl('ellipse', {cx: '12', cy: '14.5', rx: '4.6', ry: '4.8', class: 'cm-pg-belly'}),
      svgEl('circle', {cx: '9.8', cy: '11.8', r: '1.1', class: 'cm-pg-eye'}),
      svgEl('circle', {cx: '14.2', cy: '11.8', r: '1.1', class: 'cm-pg-eye'}),
      svgEl('path', {d: 'M10.7,13.6 L13.3,13.6 L12,15.2 Z', class: 'cm-pg-beak'}),
      svgEl('path', {d: 'M9.2,5.8 L10.8,4.0 L12,5.6 L13.2,4.0 L14.8,5.8 Z', class: 'cm-pg-crown'}),
    );
    return svg;
  }

  /* ==========================================================================
   * Mounting onto .compose & .hero-prompt-bar
   * ========================================================================== */
  function attachInstance(host, inputEl, variant) {
    if (!host || host.dataset.mascotMounted === '1') return null;
    host.dataset.mascotMounted = '1';
    const uid = `cm-${uidCounter++}`;

    const backWrap = el('div', '', `composer-mascot-back is-${variant}`);
    backWrap.dataset.mascotForm = resolveVisualPreset(currentFormId);
    backWrap.dataset.mascotState = effectiveMascotState();
    backWrap.dataset.mascotRenderer = rendererMode;
    backWrap.dataset.liveFace = '0';
    backWrap.dataset.gazeContinuous = '1';
    backWrap.dataset.blinking = '0';
    backWrap.dataset.gazeX = '0';
    backWrap.dataset.gazeY = '0';
    backWrap.dataset.formSwitching = '0';
    backWrap.dataset.syncPulse = '0';
    backWrap.dataset.patting = '0';
    backWrap.dataset.cheerPenguin = '0';

    const triggerBtn = el('button', '', 'composer-mascot-trigger');
    triggerBtn.type = 'button';
    triggerBtn.setAttribute('aria-label', '轻拍 Saber 伴随助手（右键或角标切换形态）');
    triggerBtn.setAttribute('aria-expanded', 'false');
    triggerBtn.setAttribute('aria-haspopup', 'dialog');

    const backArt = buildBackSvg(uid);
    const back3dStage = el('div', '', 'cm-3d-back-stage');
    back3dStage.setAttribute('aria-hidden', 'true');
    const back3dAura = el('span', '', 'cm-3d-aura');
    const syncRipple = el('span', '', 'cm-sync-ripple');
    const backImg = el('img', '', 'cm-3d-back-img');
    backImg.alt = '';
    backImg.setAttribute('decoding', 'async');
    const liveFaceCanvas = el('canvas', '', 'cm-live-face-canvas');
    liveFaceCanvas.setAttribute('width', variant === 'hero' ? '288' : '336');
    liveFaceCanvas.setAttribute('height', variant === 'hero' ? '216' : '252');
    liveFaceCanvas.setAttribute('aria-hidden', 'true');
    const penguinBadge = el('span', '', 'cm-cheer-penguin-badge');
    penguinBadge.setAttribute('aria-hidden', 'true');
    const penguinBadgeImg = el('img', '', 'cm-cheer-penguin-img');
    penguinBadgeImg.alt = '';
    penguinBadgeImg.setAttribute('decoding', 'async');
    penguinBadgeImg.setAttribute('src', resolveMascotUrl('/brand/saber-penguin-companion.webp'));
    const penguinFallbackSvg = buildPenguinBadgeSvg();
    penguinFallbackSvg.hidden = true;
    penguinBadgeImg.addEventListener('error', () => {
      penguinBadgeImg.hidden = true;
      penguinFallbackSvg.hidden = false;
    });
    penguinBadge.append(penguinBadgeImg, penguinFallbackSvg);
    const napZzz = el('span', '', 'cm-nap-zzz');
    napZzz.setAttribute('aria-hidden', 'true');
    napZzz.append(buildNapZzzSvg());
    back3dStage.append(back3dAura, syncRipple, backImg, liveFaceCanvas, penguinBadge, napZzz);

    const stardustLayer = el('div', '', 'cm-stardust-layer');
    stardustLayer.setAttribute('aria-hidden', 'true');
    stardustLayer.append(buildStardustSvg());

    triggerBtn.append(backArt.svg, back3dStage, stardustLayer);

    // Floating corner menu badge button (hover / focus reveal) for form switcher & commander
    const menuBadgeBtn = el('button', '', 'cm-menu-badge');
    menuBadgeBtn.type = 'button';
    menuBadgeBtn.title = 'Saber 快捷菜单与统筹指挥台';
    menuBadgeBtn.setAttribute('aria-label', 'Saber 快捷菜单与统筹指挥台');
    menuBadgeBtn.setAttribute('aria-haspopup', 'dialog');
    menuBadgeBtn.setAttribute('aria-expanded', 'false');
    menuBadgeBtn.append(svgGlyph('icon-sliders', 'glyph cm-menu-badge-glyph'));

    // Restrained wide-screen deploy badge button (never interferes with single-click head pat!)
    const stageBadgeBtn = el('button', '', 'cm-stage-badge');
    stageBadgeBtn.type = 'button';
    stageBadgeBtn.title = '唤出 Saber 到右侧走廊驻场';
    stageBadgeBtn.setAttribute('aria-label', '唤出 Saber 到右侧走廊驻场');
    stageBadgeBtn.append(svgGlyph('icon-star-pet', 'glyph cm-menu-badge-glyph'));

    // Auto-fading 2.8s Head-Pat speech bubble (kept inside backWrap to preserve host child order)
    const patBubble = el('div', '', 'cm-pat-bubble');
    patBubble.setAttribute('role', 'status');
    patBubble.setAttribute('aria-live', 'polite');
    patBubble.hidden = true;
    const patBubbleText = el('span', '', 'cm-pat-bubble-text');
    patBubble.append(patBubbleText);

    backWrap.append(triggerBtn, menuBadgeBtn, stageBadgeBtn, patBubble);

    const frontWrap = el('div', '', `composer-mascot-front is-${variant}`);
    frontWrap.dataset.mascotForm = resolveVisualPreset(currentFormId);
    frontWrap.dataset.mascotState = effectiveMascotState();
    frontWrap.dataset.mascotRenderer = rendererMode;
    frontWrap.setAttribute('aria-hidden', 'true');
    const frontArt = buildFrontHandsSvg(uid);
    const pawsRig = el('div', '', 'cm-3d-paws-rig');
    const pawsImg = el('img', '', 'cm-3d-paws-img');
    pawsImg.alt = '';
    pawsImg.setAttribute('decoding', 'async');
    pawsRig.append(pawsImg);
    frontWrap.append(frontArt.svg, pawsRig);

    const handleSpriteError = (imgEl, layer) => {
      const rawKey = imgEl?.dataset?.rawUrl || '';
      if (rawKey) {
        mascot3dAvailable.set(rawKey, false);
        mascot3dDecoded.delete(rawKey);
        mascot3dLoadedVersion.delete(rawKey);
        mascot3dPreloadCache.delete(rawKey);
      }
      const preset = resolveVisualPreset(currentFormId);
      // Graceful downgrade: expression frame -> form neutral; form-specific paws -> default knight paws;
      // default paws / neutral missing -> SVG renderer.
      if (layer === 'paws' && rawKey && rawKey !== MASCOT_3D_URLS.paws && rawKey.includes('saber-mascot-paws-')) {
        if (mascot3dAvailable.get(MASCOT_3D_URLS.paws) === true && !mascot3dDecoded.has(MASCOT_3D_URLS.paws)) {
          preloadUrls([MASCOT_3D_URLS.paws], probeSeq);
        }
        syncAllInstances();
        return;
      }
      if (layer === 'back' && rawKey && rawKey !== MASCOT_3D_URLS[preset] && hasDecoded3d(MASCOT_3D_URLS[preset])) {
        syncAllInstances();
        return;
      }
      if (!is3dReadyForPreset(preset)) {
        rendererMode = 'svg';
        backWrap.dataset.mascotRenderer = 'svg';
        frontWrap.dataset.mascotRenderer = 'svg';
      }
      syncAllInstances();
    };
    backImg.addEventListener('error', () => handleSpriteError(backImg, 'back'));
    pawsImg.addEventListener('error', () => handleSpriteError(pawsImg, 'paws'));

    const popover = el('div', '', `composer-mascot-popover is-${variant}`);
    popover.setAttribute('role', 'dialog');
    popover.setAttribute('aria-label', 'Saber 形态与快捷操作');
    popover.hidden = true;

    // Preserve exact host child order: [backWrap, FORM, frontWrap, popover]
    host.insertBefore(backWrap, host.firstChild);
    host.append(frontWrap, popover);

    const inst = {
      host,
      inputEl,
      variant,
      backWrap,
      frontWrap,
      triggerBtn,
      menuBadgeBtn,
      patBubble,
      patBubbleText,
      patBubbleTimer: null,
      patStateTimer: null,
      stardustTimer: null,
      popover,
      popoverOpen: false,
      headRig: backArt.headRig,
      eyeLTrack: backArt.eyeLTrack,
      eyeRTrack: backArt.eyeRTrack,
      handL: frontArt.handL,
      handR: frontArt.handR,
      back3dStage,
      back3dAura,
      backImg,
      liveFaceCanvas,
      liveFace: null,
      liveFaceEnabled: false,
      penguinBadgeImg,
      stageBadgeBtn,
      pawsRig,
      pawsImg,
      backGazeAnim: null,
      pawsGazeAnim: null,
      lastBackTransform: 'translate3d(0px, 0px, 0px) rotate(0deg)',
      lastPawsTransform: 'translate3d(0px, 0px, 0px) rotate(0deg)',
      committedBack: {tx: 0, ty: 0, yaw: 0, at: -Infinity},
      committedPaws: {tx: 0, ty: 0, yaw: 0, at: -Infinity},
      gx: 0,
      gy: 0,
      vx: 0,
      vy: 0,
      px: 0,
      py: 0,
      yaw: 0,
      pitch: 0,
      tx: 0,
      ty: 0,
      typingGazeX: -0.55,
      typingGazeY: 0.72,
      lastInputLen: 0,
      lastLineCount: 1,
      inputFocused: false,
      imeComposing: false,
      lastImeEndAt: 0,
      cachedRect: null,
      cachedRectAt: 0,
      ro: null,
    };

    if (typeof window.AvalonStarlightRig?.createPeekingFace === 'function') {
      inst.liveFace = window.AvalonStarlightRig.createPeekingFace(liveFaceCanvas, {
        baseWidth: variant === 'hero' ? 144 : 168,
        baseHeight: variant === 'hero' ? 108 : 126,
        active: false,
        onReady: () => {
          syncInstanceAttrs(inst);
          pushPointerToLiveFace(inst);
        },
      });
    }

    const refreshRect = () => {
      const r = backWrap.getBoundingClientRect();
      if (r && r.width > 0 && r.height > 0) inst.cachedRect = r;
      if (inst.liveFace && inst.liveFaceEnabled) {
        const vis = isInstanceVisible(inst);
        inst.liveFace.setActive(Boolean(vis && !reducedMotion.matches));
        if (vis && !reducedMotion.matches) {
          const nowTs = typeof performance !== 'undefined' && typeof performance.now === 'function'
            ? performance.now()
            : Date.now();
          applyContinuous3dGaze(inst, 0, 0, 0, 0, 0, 0, nowTs, true, true);
        }
      }
    };
    refreshRect();
    if (typeof ResizeObserver === 'function') {
      inst.ro = new ResizeObserver(refreshRect);
      inst.ro.observe(host);
      inst.ro.observe(backWrap);
    }

    // Never steal composer input focus on pointerdown!
    triggerBtn.addEventListener('pointerdown', ev => {
      if (ev.button === 0 && typeof ev.preventDefault === 'function') {
        ev.preventDefault();
      }
    });
    triggerBtn.addEventListener('click', ev => {
      ev.stopPropagation();
      triggerHeadPat(inst);
    });
    triggerBtn.addEventListener('dblclick', ev => {
      ev.preventDefault();
      ev.stopPropagation();
      togglePopover(inst);
    });
    triggerBtn.addEventListener('contextmenu', ev => {
      ev.preventDefault();
      ev.stopPropagation();
      togglePopover(inst);
    });
    triggerBtn.addEventListener('keydown', ev => {
      if ((ev.shiftKey && ev.key === 'F10') || ev.key === 'ContextMenu') {
        ev.preventDefault();
        togglePopover(inst);
      }
    });

    menuBadgeBtn.addEventListener('pointerdown', ev => {
      if (ev.button === 0 && typeof ev.preventDefault === 'function') {
        ev.preventDefault();
      }
    });
    menuBadgeBtn.addEventListener('click', ev => {
      ev.stopPropagation();
      togglePopover(inst);
    });
    stageBadgeBtn.addEventListener('pointerdown', ev => {
      if (ev.button === 0 && typeof ev.preventDefault === 'function') {
        ev.preventDefault();
      }
    });
    stageBadgeBtn.addEventListener('click', ev => {
      ev.stopPropagation();
      closeAllPopovers();
      const layDs = document.querySelector?.('.layout')?.dataset;
      if (layDs?.sanctuary === 'sanctuary') {
        window.avalonSanctuary?.setMode?.('focus', false);
      }
      window.AvalonSaberDirector?.setPinned?.(true);
    });

    if (inputEl) {
      const syncCaretLook = (triggerMicroReaction, extra = null) => {
        refreshRect();
        const val = String(inputEl.value ?? '');
        const lineCount = val.split('\n').length;
        const charDelta = val.length - inst.lastInputLen;
        const lineBreak = lineCount > inst.lastLineCount;
        inst.lastInputLen = val.length;
        inst.lastLineCount = lineCount;
        const cg = computeTypingCaretGaze(inputEl);
        const info = {...cg, charDelta, lineBreak, ...(extra || {})};
        inst.typingGazeX = info.gazeX;
        inst.typingGazeY = info.gazeY;
        if (triggerMicroReaction) {
          triggerTypingTap(inst, info);
        } else if (inst.liveFace) {
          inst.liveFace.notifyTyping({...info, charDelta: 0, lineBreak: false, keystroke: false});
        }
        wakeGaze();
      };
      inputEl.addEventListener('focus', () => {
        inst.inputFocused = true;
        refreshRect();
        const cg = computeTypingCaretGaze(inputEl);
        inst.typingGazeX = cg.gazeX;
        inst.typingGazeY = cg.gazeY;
        if (inst.liveFace) {
          inst.liveFace.setInputFocused(true, cg);
        }
        wakeGaze();
      });
      inputEl.addEventListener('blur', () => {
        inst.inputFocused = false;
        inst.imeComposing = false;
        if (inst.liveFace) {
          inst.liveFace.setInputFocused(false);
        }
        wakeGaze();
      });
      inputEl.addEventListener('compositionstart', () => {
        inst.imeComposing = true;
      });
      inputEl.addEventListener('compositionupdate', ev => {
        inst.imeComposing = true;
        const compLen = String(ev?.data || '').length;
        syncCaretLook(true, {charDelta: Math.max(1, compLen), keystroke: true});
      });
      inputEl.addEventListener('compositionend', () => {
        inst.imeComposing = false;
        inst.lastImeEndAt = Date.now();
        syncCaretLook(true, {charDelta: 1, keystroke: true});
      });
      inputEl.addEventListener('input', () => {
        if (inst.imeComposing) return;
        const skipDuplicate = (Date.now() - (inst.lastImeEndAt || 0)) < 35;
        syncCaretLook(!skipDuplicate, skipDuplicate ? {charDelta: 0, keystroke: false} : null);
      });
      inputEl.addEventListener('keyup', ev => {
        if (!inst.inputFocused) return;
        const k = ev?.key || '';
        if (k === 'ArrowLeft' || k === 'ArrowRight' || k === 'ArrowUp' || k === 'ArrowDown' || k === 'Home' || k === 'End') {
          syncCaretLook(false);
        }
      });
      inputEl.addEventListener('click', () => {
        if (inst.inputFocused) syncCaretLook(false);
      });
    }

    const hostForm = (typeof host.querySelector === 'function' ? host.querySelector('form') : null)
      || inputEl?.form
      || host.children?.find?.(c => c?.tagName === 'FORM')
      || null;
    if (hostForm && typeof hostForm.addEventListener === 'function') {
      // Capture phase ensures instant crescent smile + mouth_4 + sparkles render BEFORE app.js dispatches request.start!
      hostForm.addEventListener('submit', () => {
        inst.liveFace?.notifySendCheer?.();
      }, true);
    }

    instances.push(inst);
    syncInstanceAttrs(inst);
    return inst;
  }

  function suspendAnimationLoops() {
    if (gazeRafId && typeof window.cancelAnimationFrame === 'function') {
      window.cancelAnimationFrame(gazeRafId);
      gazeRafId = 0;
    }
    gazeLastTs = 0;
    clearTimeout(blinkTimer);
    blinkTimer = null;
    clearTimeout(blinkClearTimer);
    blinkClearTimer = null;
    for (const inst of instances) {
      inst.liveFace?.setActive?.(false);
    }
  }

  function bindGlobalListeners() {
    if (globalListenersBound) return;
    globalListenersBound = true;
    globalAbort = typeof AbortController === 'function' ? new AbortController() : null;
    const sig = globalAbort ? {signal: globalAbort.signal} : undefined;
    const passiveSig = globalAbort ? {passive: true, signal: globalAbort.signal} : {passive: true};

    window.addEventListener('pointermove', ev => {
      pointerX = ev.clientX;
      pointerY = ev.clientY;
      pointerActive = true;
      for (const inst of instances) pushPointerToLiveFace(inst);
      wakeGaze();
    }, passiveSig);

    document.documentElement.addEventListener('pointerleave', () => {
      pointerActive = false;
      for (const inst of instances) inst.liveFace?.setPointerTarget?.(0, 0, false);
      wakeGaze();
    }, sig);

    window.addEventListener('resize', () => {
      for (const inst of instances) {
        const r = inst.backWrap.getBoundingClientRect();
        if (r && r.width > 0) inst.cachedRect = r;
      }
    }, passiveSig);

    window.addEventListener('blur', () => {
      windowFocused = false;
      suspendAnimationLoops();
    }, sig);

    window.addEventListener('focus', () => {
      windowFocused = true;
      syncAllInstances();
      if (!reducedMotion.matches && isPageActive()) {
        wakeGaze();
        scheduleNextBlink();
      }
    }, sig);

    document.addEventListener('pointerdown', ev => {
      const target = ev.target instanceof Element ? ev.target : null;
      if (!target) return;
      for (const inst of instances) {
        if (!inst.popoverOpen) continue;
        if (!inst.popover.contains(target) && !inst.backWrap.contains(target)) {
          inst.popoverOpen = false;
          inst.popover.hidden = true;
          inst.triggerBtn.setAttribute('aria-expanded', 'false');
          if (inst.menuBadgeBtn) inst.menuBadgeBtn.setAttribute('aria-expanded', 'false');
        }
      }
    }, sig);

    document.addEventListener('keydown', ev => {
      if (ev.key === 'Escape') {
        const anyOpen = instances.some(i => i.popoverOpen);
        if (anyOpen) {
          ev.preventDefault();
          closeAllPopovers();
        }
      }
    }, sig);

    document.addEventListener('visibilitychange', () => {
      if (!isPageActive()) {
        suspendAnimationLoops();
      } else {
        syncAllInstances();
        if (!reducedMotion.matches) {
          wakeGaze();
          scheduleNextBlink();
        }
      }
    }, sig);

    window.addEventListener('avalon:sync-pulse', ev => {
      triggerSyncPulse(ev?.detail || {});
    }, sig);

    window.addEventListener('avalon:saber-director-state', () => {
      for (const inst of instances) {
        if (inst.popoverOpen) renderPopover(inst);
      }
    }, sig);

    window.addEventListener('avalon:assets-refreshed', () => {
      readMascotAvailabilityFromManifest();
      preloadFormSprites(resolveVisualPreset(currentFormId), probeSeq);
    }, sig);

    if (typeof reducedMotion.addEventListener === 'function') {
      reducedMotion.addEventListener('change', () => {
        if (reducedMotion.matches) {
          suspendAnimationLoops();
          resetAllGazeImmediately();
          syncAllInstances();
        } else if (isPageActive()) {
          syncAllInstances();
          wakeGaze();
          scheduleNextBlink();
        }
      }, sig);
    }

    scheduleNextBlink();
  }

  function setForm(nextFormId, opts = {}) {
    const clean = String(nextFormId || '').trim();
    if (!clean) return currentFormId;
    const prevPreset = resolveVisualPreset(currentFormId);
    currentFormId = clean;
    const nextPreset = resolveVisualPreset(clean);

    // Lazy-preload target form's 5 sprites on form switch
    if (mascot3dCheckStarted) {
      preloadFormSprites(nextPreset, probeSeq);
    }
    syncAllInstances();
    if (prevPreset !== nextPreset && opts.silent !== true) {
      triggerFormStardust(nextPreset);
    }
    if (!opts.fromStage && window.avalonSanctuary?.setForm) {
      try { window.avalonSanctuary.setForm(clean, {announce: opts.announce !== false}); } catch { /* ignore */ }
    }
    if (typeof callbacks.onFormChange === 'function' && !opts.fromStage) {
      callbacks.onFormChange(clean);
    }
    dispatchMascotEvent('avalon:mascot-form-changed', {form: clean, preset: nextPreset});
    return currentFormId;
  }

  function setTelemetry(snapshot = {}, derived = null) {
    if (snapshot?.me) isOwner = Boolean(snapshot.me.is_owner);
    if (derived && typeof derived === 'object') {
      derivedState = derived;
    } else if (window.avalonSaber?.SaberStatus?.getCurrent) {
      derivedState = window.avalonSaber.SaberStatus.getCurrent() || derivedState;
    }
    syncAllInstances();
    wakeGaze();
  }

  function destroy() {
    suspendAnimationLoops();
    clearTimeout(typingTimer);
    clearTimeout(cheerTimer);
    clearTimeout(syncPulseTimer);
    typingTimer = null;
    cheerTimer = null;
    syncPulseTimer = null;
    if (globalAbort) {
      globalAbort.abort();
      globalAbort = null;
    }
    globalListenersBound = false;
    for (const inst of instances) {
      cancelGazeAnims(inst);
      inst.liveFace?.destroy?.();
      inst.liveFace = null;
      clearTimeout(inst.patBubbleTimer);
      clearTimeout(inst.patStateTimer);
      clearTimeout(inst.stardustTimer);
      if (inst.ro) inst.ro.disconnect();
    }
    instances.length = 0;
  }

  function mount(opts = {}) {
    if (isStandaloneOverlay()) return;
    if (opts && typeof opts === 'object') {
      callbacks = {...callbacks, ...opts};
    }
    loadSavedForm();

    const composeSection = document.querySelector('#thread-view .compose');
    const composeInput = document.getElementById('body');
    if (composeSection) {
      attachInstance(composeSection, composeInput, 'compose');
    }

    const heroHost = document.getElementById('hero-prompt-shell') || document.getElementById('hero-prompt-form');
    const heroInput = document.getElementById('hero-topic-input');
    if (heroHost) {
      attachInstance(heroHost, heroInput, 'hero');
    }

    bindGlobalListeners();
    syncAllInstances();
    checkMascot3dAvailability(false);
  }

  function setWindowVisible(visible) {
    if (!visible) {
      suspendAnimationLoops();
    } else {
      syncAllInstances();
      if (!reducedMotion.matches && isPageActive()) {
        wakeGaze();
        scheduleNextBlink();
      }
    }
  }

  window.avalonComposerMascot = Object.freeze({
    mount,
    destroy,
    setForm,
    setTelemetry,
    setWindowVisible,
    setDeployed,
    isDeployed: () => deployed,
    setNapMode,
    isNapMode: () => napMode,
    triggerCheer,
    triggerHeadPat,
    triggerSyncPulse,
    openPopover: () => openPopover(instances[0]),
    closePopover: () => closeAllPopovers(),
    refreshAssets: () => checkMascot3dAvailability(true),
    getForm: () => currentFormId,
    getState: () => effectiveMascotState(),
    getRendererMode: () => rendererMode,
    get3dUrls: () => ({...MASCOT_3D_URLS}),
    getFormAssetUrls: preset => getFormAssetUrls(resolveVisualPreset(preset || currentFormId)),
    getFormPawsUrl: preset => getFormPawsUrl(resolveVisualPreset(preset || currentFormId)),
    resolve3dPawsUrl: preset => resolve3dPawsUrl(resolveVisualPreset(preset || currentFormId)),
    resolve3dBackUrl: (preset, state, blinking) => resolve3dBackUrl(
      resolveVisualPreset(preset || currentFormId),
      state || effectiveMascotState(),
      Boolean(blinking),
    ),
    getPatLines: preset => FORM_PAT_LINES[resolveVisualPreset(preset || currentFormId)] || FORM_PAT_LINES.knight,
    getGazeState: () => {
      const inst = instances[0];
      return inst
        ? {gx: inst.gx, gy: inst.gy, yaw: inst.yaw, pitch: inst.pitch, tx: inst.tx, ty: inst.ty, px: inst.px, py: inst.py}
        : {gx: 0, gy: 0, yaw: 0, pitch: 0, tx: 0, ty: 0, px: 0, py: 0};
    },
    getLiveFaceDiagnostics: (idx = 0) => {
      const inst = instances[idx] || instances[0];
      return inst?.liveFace ? inst.liveFace.getDiagnostics() : null;
    },
    stepLiveFaceForTest: (nowMs, dtSec = 0.016, idx = 0) => {
      const inst = instances[idx] || instances[0];
      return inst?.liveFace ? inst.liveFace.stepAndRender(nowMs, dtSec) : false;
    },
    computeTypingCaretGaze,
    getGazeConfig: () => ({
      intervalMs: GAZE_MIN_COMMIT_INTERVAL_MS,
      posThresholdPx: GAZE_POS_THRESHOLD_PX,
      yawThresholdDeg: GAZE_YAW_THRESHOLD_DEG,
    }),
    getInstanceCount: () => instances.length,
    applyDeadzone,
  });

  if (!isStandaloneOverlay()) {
    if (document.readyState === 'complete') {
      mount();
    } else {
      document.addEventListener('DOMContentLoaded', () => mount(), {once: true});
    }
  }
})();
