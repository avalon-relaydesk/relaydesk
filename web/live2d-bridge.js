'use strict';

/* Avalon Avatar & Skeleton Runtime Pipeline (web/live2d-bridge.js)
 * Pluggable character rendering architecture:
 *   1. LayeredRigRenderer   — Active default 60fps Canvas 2D full-art Saber rig
 *                             (breathing wave, float, gaze parallax, starlight halo,
 *                             8-state semantic aura, lip-sync ring, multi-form crossfade).
 *   2. Live2DCubismAdapter  — Standard Live2D Cubism 4/5 (.model3.json) bridge.
 *   3. SpineSkeletonAdapter — Standard Spine (.spine.json / .skel + .atlas) bridge.
 *
 * Strict CSP compliant: Canvas 2D + DOM APIs only. Zero inline styles, zero style attribute mutations,
 * zero raw HTML injection, zero external CDN links, zero console 404 probes on default boot.
 */
(() => {
  const SVG_NS = 'http://www.w3.org/2000/svg';
  const FALLBACK_CHAIN = Object.freeze(['/brand/avalon-star.svg', '/mark.svg']);

  /* Exact 24x24 vector path definitions matching web/vendor/tabler-sprite.svg #icon-preset-* */
  const FORM_VECTOR_PATHS = Object.freeze({
    knight: Object.freeze([
      'M20 4v5l-9 7l-4 4l-3 -3l4 -4l7 -9l5 0',
      'M6.5 11.5l6 6',
    ]),
    scholar: Object.freeze([
      'M3 19a9 9 0 0 1 9 0a9 9 0 0 1 9 0',
      'M3 6a9 9 0 0 1 9 0a9 9 0 0 1 9 0',
      'M3 6l0 13',
      'M12 6l0 13',
      'M21 6l0 13',
    ]),
    traveler: Object.freeze([
      'M8 16l2 -6l6 -2l-2 6l-6 2',
      'M3 12a9 9 0 1 0 18 0a9 9 0 1 0 -18 0',
      'M12 3l0 2',
      'M12 19l0 2',
      'M3 12l2 0',
      'M19 12l2 0',
    ]),
    explorer: Object.freeze([
      'M10 19a2 2 0 1 0 -4 0a2 2 0 0 0 4 0',
      'M18 5a2 2 0 1 0 -4 0a2 2 0 0 0 4 0',
      'M10 5a2 2 0 1 0 -4 0a2 2 0 0 0 4 0',
      'M6 12a2 2 0 1 0 -4 0a2 2 0 0 0 4 0',
      'M18 19a2 2 0 1 0 -4 0a2 2 0 0 0 4 0',
      'M14 12a2 2 0 1 0 -4 0a2 2 0 0 0 4 0',
      'M22 12a2 2 0 1 0 -4 0a2 2 0 0 0 4 0',
      'M6 12h4',
      'M14 12h4',
      'M15 7l-2 3',
      'M9 7l2 3',
      'M11 14l-2 3',
      'M13 14l2 3',
    ]),
    poet: Object.freeze([
      'M4 20l10 -10m0 -5v5h5m-9 -1v5h5m-9 -1v5h5m-5 -5l4 -4l4 -4',
      'M19 10c.638 -.636 1 -1.515 1 -2.486a3.515 3.515 0 0 0 -3.517 -3.514c-.97 0 -1.847 .367 -2.483 1m-3 13l4 -4l4 -4',
    ]),
    companion: Object.freeze([
      'M16 18a2 2 0 0 1 2 2a2 2 0 0 1 2 -2a2 2 0 0 1 -2 -2a2 2 0 0 1 -2 2m0 -12a2 2 0 0 1 2 2a2 2 0 0 1 2 -2a2 2 0 0 1 -2 -2a2 2 0 0 1 -2 2m-7 12a6 6 0 0 1 6 -6a6 6 0 0 1 -6 -6a6 6 0 0 1 -6 6a6 6 0 0 1 6 6',
    ]),
  });

  const FORM_PALETTES = Object.freeze({
    knight: Object.freeze({
      primary: '#e4c47d',
      secondary: '#7aa2ff',
      top: '#18264a',
      bottom: '#0e172f',
      lightPrimary: '#8c6934',
      lightSecondary: '#3b5bdb',
      lightTop: '#fbf7ef',
      lightBottom: '#efe7d6',
    }),
    scholar: Object.freeze({
      primary: '#f0b86e',
      secondary: '#b28cff',
      top: '#281e45',
      bottom: '#151029',
      lightPrimary: '#9a6626',
      lightSecondary: '#6d4bc3',
      lightTop: '#fdf7ee',
      lightBottom: '#efe5f8',
    }),
    traveler: Object.freeze({
      primary: '#7eb2ff',
      secondary: '#e4c47d',
      top: '#15274b',
      bottom: '#0d1832',
      lightPrimary: '#2c56c8',
      lightSecondary: '#9a7744',
      lightTop: '#f2f7ff',
      lightBottom: '#e4edf9',
    }),
    explorer: Object.freeze({
      primary: '#58d5e8',
      secondary: '#7aa2ff',
      top: '#112c47',
      bottom: '#0b1b30',
      lightPrimary: '#1a7c8f',
      lightSecondary: '#3b5bdb',
      lightTop: '#effbfd',
      lightBottom: '#dfeff7',
    }),
    poet: Object.freeze({
      primary: '#c8a7ff',
      secondary: '#f3dfb0',
      top: '#241e4d',
      bottom: '#141130',
      lightPrimary: '#6d47b8',
      lightSecondary: '#9a7744',
      lightTop: '#f8f4ff',
      lightBottom: '#ece4f8',
    }),
    companion: Object.freeze({
      primary: '#f3dfb0',
      secondary: '#58d5e8',
      top: '#172947',
      bottom: '#0f1b32',
      lightPrimary: '#8c6934',
      lightSecondary: '#1a7c8f',
      lightTop: '#f6f9fe',
      lightBottom: '#e5eff7',
    }),
  });

  const cachedPath2D = new Map();
  function getPresetPath2D(presetKey) {
    const key = FORM_VECTOR_PATHS[presetKey] ? presetKey : 'knight';
    if (cachedPath2D.has(key)) return cachedPath2D.get(key);
    const list = typeof Path2D === 'function'
      ? FORM_VECTOR_PATHS[key].map(d => new Path2D(d))
      : [];
    cachedPath2D.set(key, list);
    return list;
  }

  /* ==========================================================================
   * Zero-404 Brand Asset Manifest Registry & Cache-Busting (window.AvalonAssetManifest / window.AvalonAssetUrl)
   * Fetches /brand/asset-manifest.json at boot, indexes ALL sections (symbols,
   * typography_assets, character_assets, scene_assets, mascot_assets [25 sprites], backends),
   * records per-URL availability and sha256 digests, and appends ?v=<sha256[:10]>.
   * ========================================================================== */
  const MASCOT_3D_BASE = '/brand/mascot/';
  const MASCOT_FORMS = Object.freeze(['knight', 'scholar', 'traveler', 'explorer', 'poet']);
  const MASCOT_EXPRESSIONS = Object.freeze(['neutral', 'blink', 'happy', 'thinking']);

  function buildMascotPawsUrl(formId) {
    const f = MASCOT_FORMS.includes(formId) ? formId : 'knight';
    return f === 'knight'
      ? `${MASCOT_3D_BASE}saber-mascot-paws.webp`
      : `${MASCOT_3D_BASE}saber-mascot-paws-${f}.webp`;
  }

  function buildMascotBackUrl(formId, expression = 'neutral') {
    const f = MASCOT_FORMS.includes(formId) ? formId : 'knight';
    const exp = MASCOT_EXPRESSIONS.includes(expression) ? expression : 'neutral';
    return exp === 'neutral'
      ? `${MASCOT_3D_BASE}saber-mascot-${f}.webp`
      : `${MASCOT_3D_BASE}saber-mascot-${f}-${exp}.webp`;
  }

  const MASCOT_3D_CATALOG = Object.freeze(
    Object.fromEntries(
      MASCOT_FORMS.map(f => [
        f,
        Object.freeze({
          neutral: buildMascotBackUrl(f, 'neutral'),
          blink: buildMascotBackUrl(f, 'blink'),
          happy: buildMascotBackUrl(f, 'happy'),
          thinking: buildMascotBackUrl(f, 'thinking'),
          paws: buildMascotPawsUrl(f),
        }),
      ]),
    ),
  );

  const MASCOT_3D_ALL_URLS = Object.freeze(
    MASCOT_FORMS.flatMap(f => [
      MASCOT_3D_CATALOG[f].neutral,
      MASCOT_3D_CATALOG[f].blink,
      MASCOT_3D_CATALOG[f].happy,
      MASCOT_3D_CATALOG[f].thinking,
      MASCOT_3D_CATALOG[f].paws,
    ]),
  );

  function getMascotFormUrls(formId) {
    const key = MASCOT_FORMS.includes(formId) ? formId : 'knight';
    const entry = MASCOT_3D_CATALOG[key];
    return [entry.neutral, entry.blink, entry.happy, entry.thinking, entry.paws];
  }

  function getMascotPawsUrl(formId) {
    return buildMascotPawsUrl(formId);
  }

  const assetAvailability = new Map();
  const assetHashes = new Map();
  const assetMeta = new Map();
  let manifestJson = null;
  let manifestLoaded = false;

  function normalizeAssetKey(rawUrl) {
    if (typeof rawUrl !== 'string') return '';
    const trimmed = rawUrl.trim();
    if (!trimmed) return '';
    const hashIdx = trimmed.indexOf('#');
    const noHash = hashIdx >= 0 ? trimmed.slice(0, hashIdx) : trimmed;
    const qIdx = noHash.indexOf('?');
    return qIdx >= 0 ? noHash.slice(0, qIdx) : noHash;
  }

  function recordAssetEntry(rawUrl, available, sha256, metaItem = null) {
    const key = normalizeAssetKey(rawUrl);
    if (!key) return;
    if (typeof available === 'boolean') {
      assetAvailability.set(key, available);
    }
    if (typeof sha256 === 'string') {
      const cleanHash = sha256.trim().toLowerCase();
      if (/^[0-9a-f]{10,128}$/.test(cleanHash)) {
        assetHashes.set(key, cleanHash);
      }
    }
    if (metaItem && typeof metaItem === 'object') {
      assetMeta.set(key, metaItem);
    }
  }

  function indexManifestPayload(data) {
    if (!data || typeof data !== 'object') return;
    const groups = [
      data.symbols,
      data.typography_assets,
      data.character_assets,
      data.scene_assets,
      data.mascot_assets,
      data.mascot,
      data.assets,
      data.avatar_pipeline?.backends,
    ];
    for (const list of groups) {
      if (!Array.isArray(list)) continue;
      for (const item of list) {
        if (!item || typeof item !== 'object') continue;
        if (typeof item.web_url === 'string') {
          recordAssetEntry(item.web_url, item.available, item.sha256, item);
        }
        if (typeof item.depth_url === 'string') {
          recordAssetEntry(item.depth_url, item.depth_available, item.depth_sha256, item);
        }
        if (typeof item.default_manifest === 'string') {
          recordAssetEntry(item.default_manifest, item.available, item.sha256, item);
        }
      }
    }
  }

  function versionedAssetUrl(rawUrl) {
    if (typeof rawUrl !== 'string') return '';
    const trimmed = rawUrl.trim();
    if (!trimmed) return '';
    const key = normalizeAssetKey(trimmed);
    const sha = assetHashes.get(key);
    if (!sha) return trimmed;
    const tag = sha.slice(0, 10);
    const hashIdx = trimmed.indexOf('#');
    const frag = hashIdx >= 0 ? trimmed.slice(hashIdx) : '';
    const beforeFrag = hashIdx >= 0 ? trimmed.slice(0, hashIdx) : trimmed;
    const qIdx = beforeFrag.indexOf('?');
    if (qIdx < 0) {
      return `${beforeFrag}?v=${tag}${frag}`;
    }
    const base = beforeFrag.slice(0, qIdx);
    const query = beforeFrag.slice(qIdx + 1);
    const parts = query ? query.split('&').filter(p => p && !p.startsWith('v=')) : [];
    parts.push(`v=${tag}`);
    return `${base}?${parts.join('&')}${frag}`;
  }

  function invalidateChangedImageCache(prevHashes) {
    const changedUrls = [];
    const seenKeys = new Set([...prevHashes.keys(), ...assetHashes.keys()]);
    for (const key of seenKeys) {
      const oldSha = prevHashes.get(key) || '';
      const newSha = assetHashes.get(key) || '';
      if (oldSha !== newSha) {
        changedUrls.push(key);
        if (typeof imageCache !== 'undefined') {
          imageCache.delete(key);
        }
      }
    }
    if (changedUrls.length > 0 && typeof activeRigs !== 'undefined') {
      for (const rig of activeRigs) {
        if (typeof rig?.clearFeatherCache === 'function') rig.clearFeatherCache();
      }
    }
    if (changedUrls.length > 0 && typeof window.dispatchEvent === 'function' && typeof CustomEvent === 'function') {
      try {
        window.dispatchEvent(new CustomEvent('avalon:assets-refreshed', {detail: {changedUrls}}));
      } catch { /* ignore */ }
    }
    return changedUrls;
  }

  function invalidateAssetCache(rawUrl = '') {
    if (!rawUrl) {
      if (typeof imageCache !== 'undefined') imageCache.clear();
      return;
    }
    const key = normalizeAssetKey(rawUrl);
    if (key && typeof imageCache !== 'undefined') {
      imageCache.delete(key);
    }
  }

  async function fetchAssetManifest(forceRefresh = false) {
    if (manifestLoaded && !forceRefresh) {
      return {loaded: true, manifest: manifestJson, availability: assetAvailability, hashes: assetHashes};
    }
    const prevHashes = forceRefresh ? new Map(assetHashes) : null;
    try {
      const res = await fetch('/brand/asset-manifest.json', {credentials: 'same-origin', cache: 'no-store'});
      if (res.ok) {
        const parsed = await res.json();
        manifestJson = parsed;
        if (forceRefresh) {
          assetAvailability.clear();
          assetHashes.clear();
          assetMeta.clear();
        }
        indexManifestPayload(parsed);
        if (prevHashes) invalidateChangedImageCache(prevHashes);
      }
    } catch {
      /* tolerate offline or test environments gracefully */
    } finally {
      manifestLoaded = true;
    }
    return {loaded: manifestLoaded, manifest: manifestJson, availability: assetAvailability, hashes: assetHashes};
  }

  let manifestReadyPromise = fetchAssetManifest(false);

  function isAssetAvailable(url) {
    const key = normalizeAssetKey(url);
    if (!key) return false;
    if (assetAvailability.has(key)) return assetAvailability.get(key);
    return null;
  }

  function isAssetBlocked(url) {
    const key = normalizeAssetKey(url);
    return Boolean(key && assetAvailability.get(key) === false);
  }

  async function canLoadAsset(url) {
    const key = normalizeAssetKey(url);
    if (!key) return false;
    await manifestReadyPromise;
    return assetAvailability.get(key) !== false;
  }

  window.AvalonAssetUrl = versionedAssetUrl;

  function inferFormKey(urlOrKey, fallbackForm = 'knight') {
    const raw = String(urlOrKey || '').trim().toLowerCase();
    if (raw.includes('scholar')) return 'scholar';
    if (raw.includes('traveler')) return 'traveler';
    if (raw.includes('explorer')) return 'explorer';
    if (raw.includes('poet')) return 'poet';
    if (raw.includes('penguin') || raw.includes('companion')) return 'companion';
    if (raw.includes('knight') || raw.includes('oath') || raw.includes('hero') || raw.includes('avatar')) return 'knight';
    const fb = String(fallbackForm || 'knight').trim().toLowerCase();
    if (FORM_VECTOR_PATHS[fb]) return fb;
    return 'knight';
  }

  function getFormSymbolId(formKey) {
    const key = FORM_VECTOR_PATHS[formKey] ? formKey : inferFormKey(formKey, 'knight');
    return key === 'companion' ? 'icon-star-pet' : `icon-preset-${key}`;
  }

  function createFormGlyphSvg(formKey, cls = 'glyph saber-form-glyph') {
    const svg = document.createElementNS(SVG_NS, 'svg');
    svg.setAttribute('class', cls);
    svg.setAttribute('aria-hidden', 'true');
    svg.setAttribute('focusable', 'false');
    const use = document.createElementNS(SVG_NS, 'use');
    use.setAttribute('href', `/vendor/tabler-sprite.svg#${getFormSymbolId(formKey)}`);
    svg.append(use);
    return svg;
  }

  function drawFormVectorMedallion(ctx, cx, cy, r, formKeyOrDef, isLight = false, alpha = 1) {
    if (!ctx || r <= 2 || alpha <= 0.005) return;
    const rawKey = typeof formKeyOrDef === 'string'
      ? formKeyOrDef
      : (formKeyOrDef?.visualPreset || formKeyOrDef?.id || 'knight');
    const key = FORM_PALETTES[rawKey] ? rawKey : inferFormKey(rawKey, 'knight');
    const pal = FORM_PALETTES[key] || FORM_PALETTES.knight;
    const paths = getPresetPath2D(key);

    ctx.save();
    ctx.globalAlpha = clamp(alpha, 0, 1);

    // 1. Soft form-calibrated radial aura halo
    const aura = ctx.createRadialGradient(cx, cy, r * 0.12, cx, cy, r * 1.24);
    aura.addColorStop(0, isLight ? pal.lightPrimary + '26' : pal.primary + '36');
    aura.addColorStop(0.62, isLight ? pal.lightSecondary + '14' : pal.secondary + '1c');
    aura.addColorStop(1, 'rgba(0, 0, 0, 0)');
    ctx.fillStyle = aura;
    ctx.beginPath();
    ctx.arc(cx, cy, r * 1.24, 0, Math.PI * 2);
    ctx.fill();

    // 2. Medallion body fill
    const disc = ctx.createRadialGradient(cx - r * 0.22, cy - r * 0.28, r * 0.08, cx, cy, r);
    if (isLight) {
      disc.addColorStop(0, pal.lightTop);
      disc.addColorStop(1, pal.lightBottom);
    } else {
      disc.addColorStop(0, pal.top);
      disc.addColorStop(1, pal.bottom);
    }
    ctx.fillStyle = disc;
    ctx.beginPath();
    ctx.arc(cx, cy, r, 0, Math.PI * 2);
    ctx.fill();

    // 3. Delicate inner celestial reticle ring
    ctx.save();
    ctx.beginPath();
    ctx.arc(cx, cy, r * 0.80, 0, Math.PI * 2);
    ctx.strokeStyle = isLight ? pal.lightSecondary + '38' : pal.secondary + '40';
    ctx.lineWidth = Math.max(0.8, r * 0.02);
    ctx.setLineDash([Math.max(2, r * 0.08), Math.max(2, r * 0.07)]);
    ctx.stroke();
    ctx.setLineDash([]);
    ctx.restore();

    // 4. Form-distinctive vector icon (1:1 match with #icon-preset-{form})
    if (paths.length) {
      const iconScale = (r * 0.94) / 24;
      const strokeMain = isLight ? pal.lightPrimary : pal.primary;
      const strokeGlow = isLight ? pal.lightSecondary : pal.secondary;

      ctx.save();
      ctx.translate(cx - 12 * iconScale, cy - 12 * iconScale);
      ctx.scale(iconScale, iconScale);
      ctx.lineCap = 'round';
      ctx.lineJoin = 'round';

      // Subtle under-glow stroke
      ctx.strokeStyle = strokeGlow + (isLight ? '33' : '55');
      ctx.lineWidth = 3.2;
      for (const p of paths) ctx.stroke(p);

      // Crisp foreground vector stroke
      const iconGrad = ctx.createLinearGradient(2, 2, 22, 22);
      iconGrad.addColorStop(0, isLight ? pal.lightPrimary : '#fff8e8');
      iconGrad.addColorStop(0.55, strokeMain);
      iconGrad.addColorStop(1, strokeGlow);
      ctx.strokeStyle = iconGrad;
      ctx.lineWidth = 1.65;
      for (const p of paths) ctx.stroke(p);
      ctx.restore();
    }

    // 5. Outer double ring in form signature palette
    ctx.beginPath();
    ctx.arc(cx, cy, r, 0, Math.PI * 2);
    ctx.strokeStyle = isLight ? pal.lightPrimary + 'b0' : pal.primary + 'c8';
    ctx.lineWidth = Math.max(1.2, r * 0.036);
    ctx.stroke();

    ctx.beginPath();
    ctx.arc(cx, cy, r + Math.max(2.2, r * 0.065), 0, Math.PI * 2);
    ctx.strokeStyle = isLight ? pal.lightSecondary + '42' : pal.secondary + '4d';
    ctx.lineWidth = Math.max(0.8, r * 0.018);
    ctx.stroke();

    ctx.restore();
  }

  window.AvalonAssetManifest = {
    ready: () => manifestReadyPromise,
    refresh: () => {
      manifestReadyPromise = fetchAssetManifest(true);
      return manifestReadyPromise;
    },
    isLoaded: () => manifestLoaded,
    getManifest: () => manifestJson,
    isAvailable: isAssetAvailable,
    isBlocked: isAssetBlocked,
    canLoad: canLoadAsset,
    getSha256: url => assetHashes.get(normalizeAssetKey(url)) || '',
    getMeta: url => assetMeta.get(normalizeAssetKey(url)) || null,
    versionedUrl: versionedAssetUrl,
    indexPayload: indexManifestPayload,
    invalidateCache: invalidateAssetCache,
    MASCOT_FORMS,
    MASCOT_EXPRESSIONS,
    MASCOT_3D_CATALOG,
    MASCOT_3D_ALL_URLS,
    getMascotFormUrls,
    getMascotPawsUrl,
    getAllMascotUrls: () => MASCOT_3D_ALL_URLS.slice(),
    inferFormKey,
    getFormSymbolId,
    createFormGlyphSvg,
    drawFormVectorMedallion,
    FORM_PALETTES,
  };

  const FORMS = Object.freeze([
    {
      id: 'knight',
      name: '圣光骑士',
      en: 'Celestial Knight',
      motto: '守护相伴 · 连接未来',
      asset: '/brand/saber-knight-cutout.webp',
      cutout: '/brand/saber-knight-cutout.webp',
      heroAsset: '/brand/saber-knight-hero.webp',
      oathAsset: '/brand/saber-knight-oath.webp',
      avatar: '/brand/saber-knight-avatar.webp',
      haloPrimary: '#d4b26a',
      haloSecondary: '#7aa2ff',
      backdropTop: '#162344',
      backdropBottom: '#263a6e',
      darkArt: true,
      greeting: '星环已展开，所有协作成员与通道都在视野之内。',
    },
    {
      id: 'scholar',
      name: '智慧学者',
      en: 'Astral Scholar',
      motto: '思考探索 · 知识无界',
      asset: '/brand/saber-scholar-cutout.webp',
      cutout: '/brand/saber-scholar-cutout.webp',
      heroAsset: '/brand/saber-scholar.webp',
      avatar: '/brand/saber-scholar.webp',
      haloPrimary: '#f0b86e',
      haloSecondary: '#b28cff',
      backdropTop: '#241b3d',
      backdropBottom: '#3e2d68',
      darkArt: false,
      greeting: '订阅额度、上下文结构与知识沉淀，我都帮你逐项梳理好了。',
    },
    {
      id: 'traveler',
      name: '星海旅人',
      en: 'Starlight Traveler',
      motto: '探索世界 · 连接无限',
      asset: '/brand/saber-traveler-cutout.webp',
      cutout: '/brand/saber-traveler-cutout.webp',
      heroAsset: '/brand/saber-traveler.webp',
      avatar: '/brand/saber-traveler.webp',
      haloPrimary: '#d4b26a',
      haloSecondary: '#69a7ff',
      backdropTop: '#152445',
      backdropBottom: '#2b4378',
      darkArt: false,
      greeting: '无论本地 CLI 还是跨端中继，只需一键就能把伙伴接入星环。',
    },
    {
      id: 'explorer',
      name: '未来探索者',
      en: 'Future Explorer',
      motto: '勇于创新 · 探索无限',
      asset: '/brand/saber-explorer-cutout.webp',
      cutout: '/brand/saber-explorer-cutout.webp',
      heroAsset: '/brand/saber-explorer.webp',
      avatar: '/brand/saber-explorer.webp',
      haloPrimary: '#58d5e8',
      haloSecondary: '#7aa2ff',
      backdropTop: '#112942',
      backdropBottom: '#204d73',
      darkArt: false,
      greeting: '多方圆桌与只读沙箱验证已就位，来一场有证据的自由辩论吧。',
    },
    {
      id: 'poet',
      name: '梦境诗人',
      en: 'Dream Poet',
      motto: '拥抱想象 · 书写未来',
      asset: '/brand/saber-poet-cutout.webp',
      cutout: '/brand/saber-poet-cutout.webp',
      heroAsset: '/brand/saber-poet.webp',
      avatar: '/brand/saber-poet.webp',
      haloPrimary: '#c6a4ff',
      haloSecondary: '#f3dfb0',
      backdropTop: '#211c48',
      backdropBottom: '#3c3378',
      darkArt: false,
      greeting: '这里是属于你的阿瓦隆星海理想乡，慢下来也能看见全局。',
    },
  ]);

  const FORM_MAP = Object.freeze(Object.fromEntries(FORMS.map(f => [f.id, f])));
  const customForms = new Map();

  function registerCustomForm(meta) {
    if (!meta || typeof meta !== 'object') return null;
    const id = String(meta.form_id || meta.id || '').trim();
    if (!id || FORM_MAP[id]) return FORM_MAP[id] || null;
    const presetRaw = String(meta.visual_preset || meta.visualPreset || 'knight').trim();
    const preset = FORM_MAP[presetRaw] ? presetRaw : 'knight';
    const entry = {
      id,
      name: String(meta.display_name || meta.name || id),
      en: String(meta.role_title || meta.en || id),
      motto: String(meta.role_title || meta.motto || '自定义星环成员'),
      visualPreset: preset,
      accentTone: String(meta.accent_tone || meta.accentTone || ''),
      greeting: String(meta.greeting || '自定义成员形态已接入，协作成员与通道均已同步。'),
    };
    customForms.set(id, entry);
    return entry;
  }

  function resolveFormDef(formId, meta = null) {
    const id = String(formId || '').trim() || 'knight';
    if (FORM_MAP[id]) return FORM_MAP[id];
    const custom = (meta && typeof meta === 'object' ? registerCustomForm({...meta, form_id: id}) : null) || customForms.get(id);
    const presetKey = custom?.visualPreset && FORM_MAP[custom.visualPreset] ? custom.visualPreset : 'knight';
    const base = FORM_MAP[presetKey] || FORMS[0];
    if (!custom) {
      return {...base, id, visualPreset: base.id};
    }
    return {
      ...base,
      id,
      visualPreset: base.id,
      name: custom.name || base.name,
      en: custom.en || base.en,
      motto: custom.motto || base.motto,
      greeting: custom.greeting || base.greeting,
      isCustom: true,
    };
  }

  const STATE_AURA = Object.freeze({
    idle: {
      ringColor: 'rgba(212, 178, 106, 0.72)',
      glowColor: 'rgba(122, 162, 255, 0.24)',
      sparkleColor: '#f3dfb0',
      breathAmp: 0.011,
      breathSpeed: 1.55,
      floatAmp: 3.4,
      ringSpeed: 0.14,
      pulse: 0.12,
      label: '星环静候',
    },
    thinking: {
      ringColor: 'rgba(155, 140, 255, 0.88)',
      glowColor: 'rgba(155, 140, 255, 0.34)',
      sparkleColor: '#d7ceff',
      breathAmp: 0.014,
      breathSpeed: 2.35,
      floatAmp: 4.5,
      ringSpeed: 0.42,
      pulse: 0.34,
      label: '星轨推演中',
    },
    connecting: {
      ringColor: 'rgba(122, 162, 255, 0.88)',
      glowColor: 'rgba(122, 162, 255, 0.32)',
      sparkleColor: '#b7d0ff',
      breathAmp: 0.013,
      breathSpeed: 2.7,
      floatAmp: 4.0,
      ringSpeed: 0.56,
      pulse: 0.4,
      label: '建立星环握手',
    },
    relaying: {
      ringColor: 'rgba(88, 213, 232, 0.92)',
      glowColor: 'rgba(88, 213, 232, 0.34)',
      sparkleColor: '#b9f3fc',
      breathAmp: 0.015,
      breathSpeed: 2.9,
      floatAmp: 5.0,
      ringSpeed: 0.78,
      pulse: 0.52,
      label: '圣光中继传输',
    },
    collaborating: {
      ringColor: 'rgba(122, 162, 255, 0.92)',
      glowColor: 'rgba(212, 178, 106, 0.34)',
      sparkleColor: '#ffe7b3',
      breathAmp: 0.014,
      breathSpeed: 2.15,
      floatAmp: 4.4,
      ringSpeed: 0.48,
      pulse: 0.36,
      label: '多方圆桌共鸣',
    },
    success: {
      ringColor: 'rgba(69, 206, 146, 0.88)',
      glowColor: 'rgba(69, 206, 146, 0.28)',
      sparkleColor: '#baf5d9',
      breathAmp: 0.012,
      breathSpeed: 1.75,
      floatAmp: 3.8,
      ringSpeed: 0.22,
      pulse: 0.24,
      label: '全链路澄明',
    },
    warning: {
      ringColor: 'rgba(242, 176, 68, 0.94)',
      glowColor: 'rgba(242, 176, 68, 0.34)',
      sparkleColor: '#ffe2ad',
      breathAmp: 0.016,
      breathSpeed: 3.1,
      floatAmp: 4.8,
      ringSpeed: 0.62,
      pulse: 0.58,
      label: '等待机主关注',
    },
    error: {
      ringColor: 'rgba(235, 101, 114, 0.94)',
      glowColor: 'rgba(235, 101, 114, 0.34)',
      sparkleColor: '#ffc2c8',
      breathAmp: 0.012,
      breathSpeed: 3.6,
      floatAmp: 2.6,
      ringSpeed: -0.35,
      pulse: 0.68,
      label: '链路守护告警',
    },
  });

  const MOTION_PRESETS = Object.freeze({
    greet: {durationMs: 950, jumpY: -9, tilt: 0.032, burst: true},
    tap: {durationMs: 700, jumpY: -7, tilt: -0.028, burst: true},
    formSwitch: {durationMs: 820, jumpY: -6, tilt: 0.02, burst: true},
    celebrate: {durationMs: 1100, jumpY: -11, tilt: 0.038, burst: true},
    alert: {durationMs: 650, jumpY: -3, tilt: 0.025, burst: false},
  });

  const imageCache = new Map();
  const reducedMotionQuery = typeof window.matchMedia === 'function'
    ? window.matchMedia('(prefers-reduced-motion: reduce)')
    : {matches: false};

  function clamp(v, lo, hi) {
    return Math.max(lo, Math.min(hi, v));
  }

  function loadImageWithFallback(primaryUrl) {
    const baseKey = normalizeAssetKey(primaryUrl);
    const existing = imageCache.get(baseKey);
    const expectedSrc = versionedAssetUrl(baseKey);
    if (existing && (!manifestLoaded || existing.versionedSrc === expectedSrc)) {
      return existing.promise;
    }
    const record = {versionedSrc: expectedSrc, promise: null};
    record.promise = (async () => {
      await manifestReadyPromise;
      if (!baseKey || isAssetBlocked(baseKey)) {
        return {img: null, src: baseKey || '', fallback: true, vectorPreset: true};
      }
      const finalSrc = versionedAssetUrl(baseKey);
      record.versionedSrc = finalSrc;
      return new Promise(resolve => {
        const img = new Image();
        img.decoding = 'async';
        img.onload = () => resolve({img, src: finalSrc, fallback: false, vectorPreset: false});
        img.onerror = () => resolve({img: null, src: finalSrc, fallback: true, vectorPreset: true});
        img.src = finalSrc;
      });
    })();
    imageCache.set(baseKey, record);
    return record.promise;
  }

  function drawFourPointStar(ctx, x, y, r, color, alpha) {
    if (alpha <= 0.01 || r <= 0.4) return;
    ctx.save();
    ctx.globalAlpha = clamp(alpha, 0, 1);
    ctx.fillStyle = color;
    ctx.translate(x, y);
    ctx.beginPath();
    const inner = r * 0.28;
    ctx.moveTo(0, -r);
    ctx.lineTo(inner, -inner);
    ctx.lineTo(r, 0);
    ctx.lineTo(inner, inner);
    ctx.lineTo(0, r);
    ctx.lineTo(-inner, inner);
    ctx.lineTo(-r, 0);
    ctx.lineTo(-inner, -inner);
    ctx.closePath();
    ctx.fill();
    ctx.restore();
  }

  const STATE_TO_STARLIGHT_EXPR = Object.freeze({
    idle: 'calm',
    thinking: 'thinking',
    connecting: 'focused',
    relaying: 'focused',
    collaborating: 'calm',
    success: 'happy',
    warning: 'surprised',
    error: 'angry',
  });

  function isKnightVisualForm(formDef) {
    const preset = String(formDef?.visualPreset || formDef?.id || 'knight').trim().toLowerCase();
    return preset === 'knight';
  }

  /* ==========================================================================
   * 1. LayeredRigRenderer (Tier-A 2.5D Starlight Rig + Tier-B Frameless Cutout Soft-Body)
   * ========================================================================== */
  class LayeredRigRenderer {
    constructor(canvas, opts = {}) {
      this.canvas = canvas;
      this.ctx = canvas.getContext('2d');
      this.mode = 'layered-rig';
      this.formId = String(opts.formId || '').trim() || 'knight';
      this.state = STATE_AURA[opts.state] ? opts.state : 'idle';
      this.variant = opts.variant || 'stage'; // 'stage' | 'hero' | 'dock'
      this.gazeTarget = {x: 0, y: 0};
      this.gazeCurrent = {x: 0, y: 0};
      this.lipSync = 0;
      this.motion = null;
      this.phase = Math.random() * Math.PI * 2;
      this.lastFrameTs = 0;
      this.rafId = 0;
      this._paceTimer = 0;
      this.destroyed = false;
      this.paused = false;
      this._intersecting = true;
      this.artEntry = null;
      this.prevArtEntry = null;
      this.currentFormDef = resolveFormDef(this.formId);
      this.prevFormDef = null;
      this.crossfade = 1;
      this.motes = this._createMotes(this.variant === 'dock' ? 10 : 18);
      this.burstParticles = [];
      this._featherCache = new Map();
      this._featherCacheMax = 4;
      this._starlightRig = null;
      this._poseResetTimer = 0;
      this._explicitPose = null;
      this._lastDirectPatTs = 0;
      this._resizeObserver = null;
      this._intersectionObserver = null;
      this._themeObserver = null;
      this._boundTick = this._tick.bind(this);
      this._boundVisibility = this._onVisibilityChange.bind(this);
      this._boundPointerPat = this._onCanvasClick.bind(this);
      this._boundReducedMotion = () => {
        if (this.destroyed) return;
        if (reducedMotionQuery.matches) {
          this.gazeCurrent.x = 0;
          this.gazeCurrent.y = 0;
          this.gazeTarget.x = 0;
          this.gazeTarget.y = 0;
          this.motion = null;
          this.burstParticles = [];
        }
        this.syncVisibility();
      };
      document.addEventListener('visibilitychange', this._boundVisibility);
      if (this.canvas && typeof this.canvas.addEventListener === 'function') {
        this.canvas.addEventListener('pointerup', this._boundPointerPat);
      }
      if (typeof reducedMotionQuery.addEventListener === 'function') {
        reducedMotionQuery.addEventListener('change', this._boundReducedMotion);
      }
      if (typeof MutationObserver === 'function') {
        this._themeObserver = new MutationObserver(() => {
          if (reducedMotionQuery.matches && this._isVisible()) this._renderFrame(performance.now(), 0);
        });
        this._themeObserver.observe(document.documentElement, {
          attributes: true,
          attributeFilter: ['data-color-scheme'],
        });
      }
      this._syncSize();
      this._syncTierADelegate();
      this._loadFormArt(this.formId);
      this._observeResize();
      this._observeIntersection();
      this.syncVisibility();
    }

    _shouldShowPenguin() {
      if (this.variant === 'dock' || (this.cssW || 252) < 210) return false;
      const hasHtmlCompanionBadge = Boolean(
        this.canvas?.parentElement?.querySelector?.('.sanctuary-companion-badge'),
      );
      return !hasHtmlCompanionBadge;
    }

    _syncTierADelegate() {
      const def = resolveFormDef(this.formId);
      const wantTierA = Boolean(
        isKnightVisualForm(def)
        && window.AvalonStarlightRig
        && typeof window.AvalonStarlightRig.create === 'function',
      );
      if (!wantTierA) {
        this._releaseTierADelegate();
        return;
      }
      const allowPenguin = this._shouldShowPenguin();
      if (!this._starlightRig) {
        this._starlightRig = window.AvalonStarlightRig.create(this.canvas, {
          mountMode: 'composite',
          autoRun: false,
          renderer: this.variant === 'dock' ? 'canvas2d' : 'webgl2',
          priority: this.variant === 'hero' ? 6 : 4,
          showPenguin: allowPenguin,
          expression: STATE_TO_STARLIGHT_EXPR[this.state] || 'calm',
          pose: 'idle',
          width: this.cssW,
          height: this.cssH,
        });
      } else {
        this._starlightRig.cssW = this.cssW;
        this._starlightRig.cssH = this.cssH;
        this._starlightRig.dpr = this.dpr;
        this._starlightRig.setShowPenguin(allowPenguin);
        this._starlightRig.setExpression(STATE_TO_STARLIGHT_EXPR[this.state] || 'calm');
      }
    }

    _releaseTierADelegate() {
      if (this._poseResetTimer) {
        window.clearTimeout(this._poseResetTimer);
        this._poseResetTimer = 0;
      }
      if (this._starlightRig) {
        this._starlightRig.destroy();
        this._starlightRig = null;
      }
    }

    _onCanvasClick(ev) {
      if (!this._starlightRig || this.destroyed) return;
      if (typeof ev?.clientX !== 'number' || typeof ev?.clientY !== 'number') return;
      const zone = this._starlightRig.hitTest(ev.clientX, ev.clientY);
      if (zone) {
        this._lastDirectPatTs = performance.now();
        this._starlightRig.triggerPat(zone);
        this._wakeLoop();
      }
    }

    _observeIntersection() {
      if (typeof IntersectionObserver !== 'function' || !this.canvas) return;
      this._intersectionObserver = new IntersectionObserver(entries => {
        const entry = entries[entries.length - 1];
        this._intersecting = Boolean(entry && entry.isIntersecting);
        this.syncVisibility();
      }, {threshold: 0.01});
      this._intersectionObserver.observe(this.canvas);
    }

    _isVisible() {
      if (this.destroyed || this.paused || document.hidden || window.__avalonWindowVisible === false) {
        return false;
      }
      if (!this.canvas || !this.canvas.isConnected) return false;
      if (this.canvas.hidden || this.canvas.closest('[hidden]')) return false;
      if (this._intersecting === false) return false;
      return true;
    }

    setPaused(paused) {
      this.paused = Boolean(paused);
      this.syncVisibility();
    }

    _clearSchedule() {
      if (this.rafId) {
        window.cancelAnimationFrame(this.rafId);
        this.rafId = 0;
      }
      if (this._paceTimer) {
        window.clearTimeout(this._paceTimer);
        this._paceTimer = 0;
      }
    }

    _wakeLoop() {
      if (!this._isVisible() || reducedMotionQuery.matches) return;
      if (this._paceTimer) {
        window.clearTimeout(this._paceTimer);
        this._paceTimer = 0;
      }
      if (!this.rafId) {
        this.rafId = window.requestAnimationFrame(this._boundTick);
      }
    }

    syncVisibility() {
      if (this.destroyed) return;
      if (!this._isVisible()) {
        this._clearSchedule();
        if (this._starlightRig) this._starlightRig.setPaused(true);
        return;
      }
      if (this._starlightRig) this._starlightRig.setPaused(false);
      this._syncSize();
      this._startLoop();
    }

    _createMotes(count) {
      const list = [];
      for (let i = 0; i < count; i++) {
        list.push({
          angle: (i / count) * Math.PI * 2 + Math.random() * 0.6,
          radiusFactor: 0.34 + Math.random() * 0.16,
          speed: (0.14 + Math.random() * 0.24) * (i % 2 === 0 ? 1 : -1),
          size: 1.4 + Math.random() * 2.8,
          twinklePhase: Math.random() * Math.PI * 2,
          isStar: i % 3 === 0,
        });
      }
      return list;
    }

    _observeResize() {
      if (typeof ResizeObserver === 'function' && this.canvas.parentElement) {
        this._resizeObserver = new ResizeObserver(() => {
          this._syncSize();
          if (reducedMotionQuery.matches) this._renderFrame(performance.now(), 0);
        });
        this._resizeObserver.observe(this.canvas.parentElement);
      }
    }

    _syncSize() {
      const rect = this.canvas.getBoundingClientRect();
      const cssW = Math.max(120, Math.round(rect.width || this.canvas.width || 320));
      const cssH = Math.max(120, Math.round(rect.height || this.canvas.height || 320));
      const dpr = Math.min(window.devicePixelRatio || 1, 2);
      const targetW = Math.round(cssW * dpr);
      const targetH = Math.round(cssH * dpr);
      if (this.canvas.width !== targetW || this.canvas.height !== targetH) {
        this.canvas.width = targetW;
        this.canvas.height = targetH;
      }
      this.cssW = cssW;
      this.cssH = cssH;
      this.dpr = dpr;
      if (this._starlightRig) {
        this._starlightRig.cssW = cssW;
        this._starlightRig.cssH = cssH;
        this._starlightRig.dpr = dpr;
        this._starlightRig.setShowPenguin(this._shouldShowPenguin());
      }
    }

    _loadFormArt(formId) {
      const def = resolveFormDef(formId);
      const requestedId = String(formId || def.id || 'knight');
      const primaryUrl = def.cutout || def.asset;
      loadImageWithFallback(primaryUrl).then(async entry => {
        if (this.destroyed || this.formId !== requestedId) return;
        let finalEntry = entry;
        if ((!entry || entry.fallback) && def.heroAsset && def.heroAsset !== primaryUrl) {
          finalEntry = await loadImageWithFallback(def.heroAsset);
          if (this.destroyed || this.formId !== requestedId) return;
        }
        if (this.artEntry && (this.artEntry !== finalEntry || this.currentFormDef?.id !== def.id)) {
          this.prevArtEntry = this.artEntry;
          this.prevFormDef = this.currentFormDef || def;
          this.crossfade = 0;
        }
        this.artEntry = finalEntry;
        this.currentFormDef = def;
        if (reducedMotionQuery.matches) this._renderFrame(performance.now(), 0);
      });
    }

    setForm(formId) {
      const nextId = String(formId || '').trim();
      if (!nextId || nextId === this.formId) return;
      this.formId = nextId;
      this.currentFormDef = resolveFormDef(nextId);
      this._syncTierADelegate();
      this._loadFormArt(nextId);
      this.triggerMotion('formSwitch');
    }

    setState(state) {
      const next = STATE_AURA[state] ? state : 'idle';
      if (next === this.state) return;
      this.state = next;
      if (this._starlightRig) {
        this._starlightRig.setExpression(STATE_TO_STARLIGHT_EXPR[next] || 'calm');
        if (next === 'success' && !this._explicitPose) {
          this._starlightRig.setPose('wave');
          if (this._poseResetTimer) window.clearTimeout(this._poseResetTimer);
          this._poseResetTimer = window.setTimeout(() => {
            this._poseResetTimer = 0;
            if (!this.destroyed && this._starlightRig && !this._explicitPose && this.state === 'success') {
              this._starlightRig.setPose('idle');
            }
          }, 2200);
        }
      }
      if (next === 'warning' || next === 'error') this.triggerMotion('alert');
      else if (next === 'success') this.triggerMotion('celebrate');
      if (reducedMotionQuery.matches) this._renderFrame(performance.now(), 0);
    }

    setGaze(x, y) {
      this.gazeTarget.x = clamp(Number(x) || 0, -1, 1);
      this.gazeTarget.y = clamp(Number(y) || 0, -1, 1);
      if (this._starlightRig) {
        this._starlightRig.setGaze(this.gazeTarget.x, this.gazeTarget.y);
      }
    }

    setLipSync(level) {
      this.lipSync = clamp(Number(level) || 0, 0, 1);
      if (this._starlightRig) {
        this._starlightRig.setLipSync(this.lipSync);
      }
      if (this.lipSync > 0.02) this._wakeLoop();
    }

    setExpression(expr) {
      if (this._starlightRig) {
        this._starlightRig.setExpression(expr);
        this._wakeLoop();
      }
    }

    setPose(pose, opts = {}) {
      const clean = String(pose || '').trim() || 'idle';
      this._explicitPose = clean === 'idle' ? null : clean;
      if (this._poseResetTimer) {
        window.clearTimeout(this._poseResetTimer);
        this._poseResetTimer = 0;
      }
      if (this._starlightRig) {
        this._starlightRig.setPose(clean, opts);
        this._wakeLoop();
      }
    }

    triggerPat(zone = 'head', opts = {}) {
      if (this._starlightRig) {
        this._starlightRig.triggerPat(zone, opts);
        this._wakeLoop();
      } else {
        this.triggerMotion('tap');
      }
    }

    triggerMotion(group = 'tap') {
      const preset = MOTION_PRESETS[group] || MOTION_PRESETS.tap;
      this.motion = {
        ...preset,
        startedAt: performance.now(),
      };
      if (this._starlightRig) {
        const recentDirectPat = (performance.now() - this._lastDirectPatTs) < 90;
        if (group === 'greet') {
          if (!recentDirectPat) this._starlightRig.triggerPat('head');
        } else if (group === 'tap') {
          if (!recentDirectPat) this._starlightRig.triggerPat('body');
        } else if (group === 'celebrate') {
          this._starlightRig.setExpression('happy');
          this._starlightRig.triggerPat('head');
        } else if (group === 'alert') {
          this._starlightRig.setExpression('surprised');
        }
      }
      if (preset.burst && !reducedMotionQuery.matches) {
        for (let i = 0; i < 10; i++) {
          const ang = (i / 10) * Math.PI * 2 + Math.random() * 0.4;
          const spd = 28 + Math.random() * 52;
          this.burstParticles.push({
            x: 0,
            y: 0,
            vx: Math.cos(ang) * spd,
            vy: Math.sin(ang) * spd - 12,
            life: 1,
            size: 2.4 + Math.random() * 3.2,
          });
        }
      }
      if (reducedMotionQuery.matches) this._renderFrame(performance.now(), 0);
      else this._wakeLoop();
    }

    _startLoop() {
      if (!this._isVisible()) return;
      if (reducedMotionQuery.matches) {
        this._renderFrame(performance.now(), 0);
        return;
      }
      if (this.rafId || this._paceTimer) return;
      this.lastFrameTs = performance.now();
      this.rafId = window.requestAnimationFrame(this._boundTick);
    }

    _onVisibilityChange() {
      if (this.destroyed) return;
      this.syncVisibility();
    }

    _tick(ts) {
      this.rafId = 0;
      if (!this._isVisible()) return;
      const isSoft = document.documentElement.dataset.noBackdropBlur === '1';
      const isActive = Boolean(
        this.motion ||
        this.crossfade < 1 ||
        this.lipSync > 0.02 ||
        this.burstParticles.length > 0 ||
        this._starlightRig?.hasActiveAnimation?.()
      );
      const minFrameMs = isSoft ? (isActive ? 32 : 160) : ((isActive || this._starlightRig) ? 16 : 33);
      const elapsed = ts - this.lastFrameTs;
      if (elapsed >= minFrameMs || !this.lastFrameTs) {
        const dt = clamp(elapsed / 1000, 0.001, 0.18);
        this.lastFrameTs = ts;
        this._renderFrame(ts, dt);
      }
      if (isSoft) {
        const delay = isActive ? 32 : 160;
        this._paceTimer = window.setTimeout(() => {
          this._paceTimer = 0;
          if (this._isVisible() && !this.rafId) {
            this.rafId = window.requestAnimationFrame(this._boundTick);
          }
        }, delay);
      } else {
        this.rafId = window.requestAnimationFrame(this._boundTick);
      }
    }

    _acquireFeatherEntry(cacheKey, pixelW, pixelH) {
      const w = Math.max(64, Math.ceil(pixelW));
      const h = Math.max(64, Math.ceil(pixelH));
      const hit = this._featherCache.get(cacheKey);
      if (hit && hit.canvas && hit.canvas.width === w && hit.canvas.height === h) {
        this._featherCache.delete(cacheKey);
        this._featherCache.set(cacheKey, hit);
        return {entry: hit, fresh: false};
      }
      let canvas = null;
      let ctx = null;
      if (this._featherCache.size >= this._featherCacheMax) {
        const oldestKey = this._featherCache.keys().next().value;
        const oldest = this._featherCache.get(oldestKey);
        this._featherCache.delete(oldestKey);
        if (oldest?.canvas) {
          canvas = oldest.canvas;
          ctx = oldest.ctx;
        }
      }
      if (!canvas) {
        canvas = document.createElement('canvas');
        ctx = canvas.getContext('2d');
      }
      if (!ctx) return {entry: null, fresh: false};
      if (canvas.width !== w || canvas.height !== h) {
        canvas.width = w;
        canvas.height = h;
      }
      const entry = {canvas, ctx};
      this._featherCache.set(cacheKey, entry);
      return {entry, fresh: true};
    }

    _drawArtEntry(ctx, entry, cx, cy, boxW, boxH, alpha, formDef, tSec = 0) {
      if (!entry) return;
      const isLight = document.documentElement.dataset.colorScheme === 'light';
      if (entry.vectorPreset || entry.fallback || !entry.img || !entry.img.naturalWidth) {
        const r = Math.min(boxW, boxH) * (this.variant === 'dock' ? 0.40 : 0.38);
        drawFormVectorMedallion(ctx, cx, cy, r, formDef, isLight, alpha);
        return;
      }
      // Frameless transparent full-canvas Tier-B soft-body cutout rendering (zero white circular badge crop!)
      const img = entry.img;
      const iw = img.naturalWidth;
      const ih = img.naturalHeight;
      const scale = Math.min((boxW * 0.96) / iw, (boxH * 0.96) / ih);
      const drawW = iw * scale;
      const drawH = ih * scale;
      const dx0 = cx - drawW * 0.5;
      const dy0 = cy - drawH * 0.5;

      ctx.save();
      ctx.globalAlpha = clamp(alpha, 0, 1);

      if (reducedMotionQuery.matches) {
        ctx.drawImage(img, dx0, dy0, drawW, drawH);
        ctx.restore();
        return;
      }

      // Soft-body cloth & hair-tip micro-wave: keep upper head sharp & locked, sway lower 52% gracefully
      const bands = 10;
      const sliceSrcH = ih / bands;
      const sliceDstH = drawH / bands;
      const breathWave = Math.sin(this.phase);
      const gazeLean = this.gazeCurrent.x * 2.4;

      for (let i = 0; i < bands; i++) {
        const vMid = (i + 0.5) / bands;
        // Weight 0 on upper face/head (v < 0.38), smooth ramp 0->1 toward cape/hair hem
        const hemWeight = vMid <= 0.38 ? 0 : Math.pow((vMid - 0.38) / 0.62, 1.55);
        const breeze = Math.sin(vMid * 4.4 - tSec * 2.15 + this.phase * 0.3) * 3.2 * hemWeight;
        const chestExpand = (vMid > 0.32 && vMid < 0.72) ? (1 + breathWave * 0.011) : 1;
        const bandDx = breeze - gazeLean * hemWeight * 0.45;
        const sy = i * sliceSrcH;
        const dy = dy0 + i * sliceDstH;
        const overlap = i < bands - 1 ? 0.75 : 0;

        ctx.save();
        ctx.translate(cx + bandDx, dy);
        ctx.scale(chestExpand, 1);
        ctx.drawImage(
          img,
          0, sy, iw, sliceSrcH + (i < bands - 1 ? 1 : 0),
          -drawW * 0.5, 0, drawW, sliceDstH + overlap,
        );
        ctx.restore();
      }
      ctx.restore();
    }

    _renderFrame(ts, dt) {
      const ctx = this.ctx;
      if (!ctx) return;
      if (!this.cssW || !this.cssH) this._syncSize();
      const w = this.cssW;
      const h = this.cssH;
      const aura = STATE_AURA[this.state] || STATE_AURA.idle;
      const formDef = resolveFormDef(this.formId);

      // Smooth gaze & crossfade interpolation
      const lerp = dt > 0 ? clamp(dt * 7.5, 0, 1) : 1;
      this.gazeCurrent.x += (this.gazeTarget.x - this.gazeCurrent.x) * lerp;
      this.gazeCurrent.y += (this.gazeTarget.y - this.gazeCurrent.y) * lerp;
      if (this.crossfade < 1) {
        this.crossfade = clamp(this.crossfade + (dt > 0 ? dt * 3.4 : 1), 0, 1);
        if (this.crossfade >= 1) this.prevArtEntry = null;
      }

      this.phase += dt * aura.breathSpeed;

      // Active motion impulse
      let motionY = 0;
      let motionTilt = 0;
      if (this.motion) {
        const p = (ts - this.motion.startedAt) / this.motion.durationMs;
        if (p >= 1) {
          this.motion = null;
        } else {
          const env = Math.sin(p * Math.PI);
          motionY = this.motion.jumpY * env;
          motionTilt = this.motion.tilt * Math.sin(p * Math.PI * 2) * (1 - p);
        }
      }

      ctx.save();
      ctx.scale(this.dpr, this.dpr);
      ctx.clearRect(0, 0, w, h);

      const cx = w * 0.5;
      const cy = h * 0.51;
      const minDim = Math.min(w, h);
      const tSec = ts / 1000;
      const isLight = document.documentElement.dataset.colorScheme === 'light';
      const ringStrokeA = isLight ? 'rgba(154, 119, 68, 0.56)' : aura.ringColor;
      const ringStrokeB = isLight ? 'rgba(59, 91, 219, 0.22)' : 'rgba(122, 162, 255, 0.30)';
      const tickMajor = isLight ? 'rgba(154, 119, 68, 0.62)' : 'rgba(243, 223, 176, 0.68)';
      const tickMinor = isLight ? 'rgba(90, 108, 152, 0.28)' : 'rgba(155, 184, 255, 0.30)';
      const starColor = isLight ? '#a07c43' : aura.sparkleColor;

      // 1. Reactive Sanctuary Halo Glow behind Saber
      const glowRadius = minDim * (0.48 + Math.sin(this.phase) * 0.025 + this.lipSync * 0.05);
      const bgGlow = ctx.createRadialGradient(cx, cy, minDim * 0.06, cx, cy, glowRadius);
      bgGlow.addColorStop(0, isLight ? 'rgba(154, 119, 68, 0.14)' : aura.glowColor);
      bgGlow.addColorStop(0.55, isLight ? 'rgba(59, 91, 219, 0.06)' : 'rgba(212, 178, 106, 0.12)');
      bgGlow.addColorStop(1, isLight ? 'rgba(244, 245, 249, 0)' : 'rgba(20, 28, 51, 0)');
      ctx.fillStyle = bgGlow;
      ctx.fillRect(0, 0, w, h);

      // 2. Twin Rotating Astrolabe Star Rings (Avalon signature geometry)
      const parallaxX = this.gazeCurrent.x * (this.variant === 'dock' ? 3.5 : 8);
      const parallaxY = this.gazeCurrent.y * (this.variant === 'dock' ? 2.5 : 6);
      const outerR = minDim * 0.455;

      ctx.save();
      ctx.translate(cx - parallaxX * 0.35, cy - parallaxY * 0.35);

      // Ring A: tilted celestial gold ellipse
      ctx.save();
      ctx.rotate(-0.32 + tSec * aura.ringSpeed * 0.45);
      ctx.beginPath();
      ctx.ellipse(0, 0, outerR, outerR * 0.42, 0, 0, Math.PI * 2);
      ctx.strokeStyle = ringStrokeA;
      ctx.lineWidth = this.variant === 'dock' ? 1.1 : 1.5;
      ctx.setLineDash([6, 4]);
      ctx.stroke();
      ctx.setLineDash([]);
      // Orbiting star node on Ring A
      const nodeAngA = tSec * (0.65 + aura.ringSpeed);
      drawFourPointStar(ctx, Math.cos(nodeAngA) * outerR, Math.sin(nodeAngA) * outerR * 0.42, this.variant === 'dock' ? 3.8 : 5.6, starColor, isLight ? 0.85 : 0.92);
      ctx.restore();

      // Ring B: counter-rotating astral circle with compass ticks
      ctx.save();
      ctx.rotate(0.42 - tSec * aura.ringSpeed * 0.32);
      ctx.beginPath();
      ctx.arc(0, 0, outerR * 0.98, 0, Math.PI * 2);
      ctx.strokeStyle = ringStrokeB;
      ctx.lineWidth = 1;
      ctx.stroke();
      const ticks = this.variant === 'dock' ? 8 : 16;
      for (let i = 0; i < ticks; i++) {
        const a = (i / ticks) * Math.PI * 2;
        const innerT = outerR * (i % 4 === 0 ? 0.92 : 0.955);
        ctx.beginPath();
        ctx.moveTo(Math.cos(a) * innerT, Math.sin(a) * innerT);
        ctx.lineTo(Math.cos(a) * outerR * 0.98, Math.sin(a) * outerR * 0.98);
        ctx.strokeStyle = i % 4 === 0 ? tickMajor : tickMinor;
        ctx.stroke();
      }
      ctx.restore();
      ctx.restore();

      // 3. Character Layer: Tier-A 2.5D Starlight Rig for knight; Frameless Tier-B Soft-Body for other 4 forms
      const tierAReady = Boolean(
        this._starlightRig
        && isKnightVisualForm(formDef)
        && window.AvalonStarlightRig?.isResourcesReady?.(),
      );

      if (tierAReady) {
        this._starlightRig.cssW = w;
        this._starlightRig.cssH = h;
        this._starlightRig.dpr = this.dpr;
        this._starlightRig.renderWithDt(ts, dt, ctx);
      } else {
        const breathWave = Math.sin(this.phase);
        const floatY = reducedMotionQuery.matches
          ? 0
          : Math.sin(this.phase * 0.75 + 0.4) * (this.variant === 'dock' ? aura.floatAmp * 0.45 : aura.floatAmp);
        const scaleX = 1 + breathWave * aura.breathAmp * 0.65;
        const scaleY = 1 + breathWave * aura.breathAmp;
        // +/-6 deg gentle parallax lean on Tier-B transparent cutout
        const tilt = this.gazeCurrent.x * 0.088 + motionTilt;

        ctx.save();
        ctx.translate(cx + parallaxX, cy + parallaxY + floatY + motionY);
        ctx.rotate(tilt);
        ctx.scale(scaleX, scaleY);

        const artBoxW = w * 0.94;
        const artBoxH = h * 0.94;
        if (this.prevArtEntry && this.crossfade < 1) {
          this._drawArtEntry(ctx, this.prevArtEntry, 0, 0, artBoxW, artBoxH, 1 - this.crossfade, this.prevFormDef || formDef, tSec);
        }
        if (this.artEntry) {
          this._drawArtEntry(ctx, this.artEntry, 0, 0, artBoxW, artBoxH, this.crossfade, formDef, tSec);
        }
        ctx.restore();
      }

      // 4. Optional Lip-Sync / Voice Resonance Pulse Ring
      if (this.lipSync > 0.03) {
        ctx.save();
        ctx.beginPath();
        ctx.arc(cx, cy, minDim * (0.43 + this.lipSync * 0.055), 0, Math.PI * 2);
        ctx.strokeStyle = ringStrokeA;
        ctx.globalAlpha = 0.45 + this.lipSync * 0.45;
        ctx.lineWidth = 2.0;
        ctx.stroke();
        ctx.restore();
      }

      // 5. Foreground Orbiting Starlight Motes
      for (const m of this.motes) {
        m.angle += dt * m.speed;
        const r = minDim * m.radiusFactor;
        const mx = cx + Math.cos(m.angle) * r + parallaxX * 0.5;
        const my = cy + Math.sin(m.angle) * r * 0.86 + parallaxY * 0.5;
        const tw = 0.42 + 0.58 * Math.sin(tSec * 2.4 + m.twinklePhase);
        if (m.isStar) {
          drawFourPointStar(ctx, mx, my, m.size * 1.35, starColor, tw * (isLight ? 0.68 : 0.82));
        } else {
          ctx.save();
          ctx.globalAlpha = tw * (isLight ? 0.52 : 0.66);
          ctx.fillStyle = starColor;
          ctx.beginPath();
          ctx.arc(mx, my, m.size * 0.55, 0, Math.PI * 2);
          ctx.fill();
          ctx.restore();
        }
      }

      // 6. Motion Burst Sparkles
      if (this.burstParticles.length) {
        const nextBurst = [];
        for (const bp of this.burstParticles) {
          bp.x += bp.vx * dt;
          bp.y += bp.vy * dt;
          bp.life -= dt * 1.65;
          if (bp.life > 0) {
            drawFourPointStar(ctx, cx + bp.x, cy + bp.y, bp.size * bp.life, starColor, bp.life);
            nextBurst.push(bp);
          }
        }
        this.burstParticles = nextBurst;
      }

      ctx.restore();
    }

    getDiagnostics() {
      const def = resolveFormDef(this.formId);
      const isTierA = Boolean(this._starlightRig && isKnightVisualForm(def));
      const starDiag = isTierA ? this._starlightRig.getDiagnostics() : null;
      const activeGl = window.AvalonStarlightRig?.getActiveWebGL2ContextCount?.() ?? 0;
      return {
        rendererMode: this.mode,
        activeBackend: isTierA
          ? `AvalonStarlightRig (${starDiag?.rendererMode === 'webgl2' ? 'WebGL2 GLSL 3.00' : 'Canvas 2D'})`
          : 'LayeredRigRenderer (Tier-B Frameless Soft-Body)',
        starlightBackend: isTierA ? (starDiag?.rendererMode || 'canvas2d') : 'canvas2d-tier-b',
        rigTier: isTierA ? 'tier-a' : 'tier-b',
        supportsBlinkGaze: isTierA,
        activeWebGL2Contexts: activeGl,
        fps: starDiag ? starDiag.fps : (reducedMotionQuery.matches ? 0 : 60),
        pose: starDiag ? starDiag.pose : 'idle',
        expression: starDiag ? starDiag.expression : 'calm',
        atlasReady: starDiag ? starDiag.atlasReady : Boolean(this.artEntry && !this.artEntry.fallback),
        formId: this.formId,
        state: this.state,
        fpsTarget: reducedMotionQuery.matches ? 0 : 60,
        reducedMotion: Boolean(reducedMotionQuery.matches),
        live2dReady: true,
        spineReady: true,
        dropInPaths: {
          live2d: '/brand/live2d/saber/saber.model3.json',
          spine: '/brand/live2d/saber/saber.spine.json',
        },
      };
    }

    clearFeatherCache() {
      if (this._featherCache) this._featherCache.clear();
    }

    destroy() {
      this.destroyed = true;
      this._releaseTierADelegate();
      document.removeEventListener('visibilitychange', this._boundVisibility);
      if (this.canvas && typeof this.canvas.removeEventListener === 'function') {
        this.canvas.removeEventListener('pointerup', this._boundPointerPat);
      }
      if (typeof reducedMotionQuery.removeEventListener === 'function' && this._boundReducedMotion) {
        reducedMotionQuery.removeEventListener('change', this._boundReducedMotion);
      }
      this._clearSchedule();
      if (this._resizeObserver) this._resizeObserver.disconnect();
      if (this._intersectionObserver) this._intersectionObserver.disconnect();
      if (this._themeObserver) this._themeObserver.disconnect();
      if (this._featherCache) this._featherCache.clear();
    }
  }

  /* ==========================================================================
   * 2. Live2DCubismAdapter (Standard Cubism 4/5 .model3.json Runtime Bridge)
   * ========================================================================== */
  class Live2DCubismAdapter {
    constructor(canvas, opts = {}) {
      this.canvas = canvas;
      this.mode = 'live2d-cubism';
      this.opts = opts;
      this.modelUrl = null;
      this.manifest = null;
      this.runtimeInstance = null;
      this.fallbackRig = null;
      this.state = opts.state || 'idle';
      this.gaze = {x: 0, y: 0};
      this.lipSync = 0;
    }

    async loadModel(url = '/brand/live2d/saber/saber.model3.json') {
      const target = String(url || '').trim();
      if (!target || !target.startsWith('/brand/')) {
        throw new Error('Live2D model URL must stay under /brand/ (strict CSP).');
      }
      await manifestReadyPromise;
      if (isAssetBlocked(target)) {
        throw new Error('Live2D model manifest unavailable (not present in asset manifest)');
      }
      const res = await fetch(target, {credentials: 'same-origin', cache: 'no-store'});
      if (!res.ok) {
        throw new Error(`Live2D model manifest unavailable (${res.status})`);
      }
      const json = await res.json();
      if (!json || typeof json !== 'object' || (!json.FileReferences && !json.Version)) {
        throw new Error('Invalid Cubism .model3.json structure');
      }
      this.modelUrl = target;
      this.manifest = json;

      // Hook real Cubism Web SDK / Pixi Live2D runtime if bundled in /brand/live2d/
      if (window.AvalonCubismRuntime && typeof window.AvalonCubismRuntime.mount === 'function') {
        this.runtimeInstance = await window.AvalonCubismRuntime.mount(this.canvas, target, json);
      } else {
        // Keep high-art LayeredRigRenderer active visually while exposing verified Cubism manifest telemetry
        this.fallbackRig = new LayeredRigRenderer(this.canvas, this.opts);
      }
      return {loaded: true, mode: this.mode, modelUrl: target, version: json.Version || 3};
    }

    setForm(formId) {
      if (this.runtimeInstance?.setExpression) this.runtimeInstance.setExpression(formId);
      if (this.fallbackRig) this.fallbackRig.setForm(formId);
    }

    setState(state) {
      this.state = state;
      if (this.runtimeInstance?.setState) this.runtimeInstance.setState(state);
      if (this.fallbackRig) this.fallbackRig.setState(state);
    }

    setGaze(x, y) {
      this.gaze = {x: clamp(x, -1, 1), y: clamp(y, -1, 1)};
      if (this.runtimeInstance?.setGaze) this.runtimeInstance.setGaze(this.gaze.x, this.gaze.y);
      if (this.fallbackRig) this.fallbackRig.setGaze(this.gaze.x, this.gaze.y);
    }

    triggerMotion(group, index = 0) {
      if (this.runtimeInstance?.triggerMotion) this.runtimeInstance.triggerMotion(group, index);
      if (this.fallbackRig) this.fallbackRig.triggerMotion(group);
    }

    setLipSync(level) {
      this.lipSync = clamp(level, 0, 1);
      if (this.runtimeInstance?.setLipSync) this.runtimeInstance.setLipSync(this.lipSync);
      if (this.fallbackRig) this.fallbackRig.setLipSync(this.lipSync);
    }

    getDiagnostics() {
      return {
        rendererMode: this.mode,
        activeBackend: this.runtimeInstance ? 'Live2DCubismAdapter (Native SDK)' : 'Live2DCubismAdapter (Manifest Bound + Layered Fallback)',
        modelUrl: this.modelUrl,
        cubismVersion: this.manifest?.Version || null,
        state: this.state,
        live2dReady: true,
        spineReady: true,
      };
    }

    destroy() {
      if (this.runtimeInstance?.destroy) this.runtimeInstance.destroy();
      if (this.fallbackRig) this.fallbackRig.destroy();
    }
  }

  /* ==========================================================================
   * 3. SpineSkeletonAdapter (Standard Spine .json/.skel + .atlas Bridge)
   * ========================================================================== */
  class SpineSkeletonAdapter {
    constructor(canvas, opts = {}) {
      this.canvas = canvas;
      this.mode = 'spine-skeleton';
      this.opts = opts;
      this.modelUrl = null;
      this.skeletonData = null;
      this.runtimeInstance = null;
      this.fallbackRig = null;
      this.state = opts.state || 'idle';
      this.gaze = {x: 0, y: 0};
      this.lipSync = 0;
    }

    async loadModel(url = '/brand/live2d/saber/saber.spine.json') {
      const target = String(url || '').trim();
      if (!target || !target.startsWith('/brand/')) {
        throw new Error('Spine model URL must stay under /brand/ (strict CSP).');
      }
      await manifestReadyPromise;
      if (isAssetBlocked(target)) {
        throw new Error('Spine skeleton manifest unavailable (not present in asset manifest)');
      }
      const res = await fetch(target, {credentials: 'same-origin', cache: 'no-store'});
      if (!res.ok) {
        throw new Error(`Spine skeleton manifest unavailable (${res.status})`);
      }
      const json = await res.json();
      if (!json || typeof json !== 'object' || (!json.skeleton && !json.bones)) {
        throw new Error('Invalid Spine skeleton JSON structure');
      }
      this.modelUrl = target;
      this.skeletonData = json;

      if (window.AvalonSpineRuntime && typeof window.AvalonSpineRuntime.mount === 'function') {
        this.runtimeInstance = await window.AvalonSpineRuntime.mount(this.canvas, target, json);
      } else {
        this.fallbackRig = new LayeredRigRenderer(this.canvas, this.opts);
      }
      return {loaded: true, mode: this.mode, modelUrl: target, spineVersion: json.skeleton?.spine || '4.x'};
    }

    setForm(formId) {
      if (this.runtimeInstance?.setSkin) this.runtimeInstance.setSkin(formId);
      if (this.fallbackRig) this.fallbackRig.setForm(formId);
    }

    setState(state) {
      this.state = state;
      if (this.runtimeInstance?.setAnimation) this.runtimeInstance.setAnimation(state);
      if (this.fallbackRig) this.fallbackRig.setState(state);
    }

    setGaze(x, y) {
      this.gaze = {x: clamp(x, -1, 1), y: clamp(y, -1, 1)};
      if (this.runtimeInstance?.setGaze) this.runtimeInstance.setGaze(this.gaze.x, this.gaze.y);
      if (this.fallbackRig) this.fallbackRig.setGaze(this.gaze.x, this.gaze.y);
    }

    triggerMotion(group) {
      if (this.runtimeInstance?.triggerMotion) this.runtimeInstance.triggerMotion(group);
      if (this.fallbackRig) this.fallbackRig.triggerMotion(group);
    }

    setLipSync(level) {
      this.lipSync = clamp(level, 0, 1);
      if (this.runtimeInstance?.setLipSync) this.runtimeInstance.setLipSync(this.lipSync);
      if (this.fallbackRig) this.fallbackRig.setLipSync(this.lipSync);
    }

    getDiagnostics() {
      return {
        rendererMode: this.mode,
        activeBackend: this.runtimeInstance ? 'SpineSkeletonAdapter (Native Runtime)' : 'SpineSkeletonAdapter (Manifest Bound + Layered Fallback)',
        modelUrl: this.modelUrl,
        spineVersion: this.skeletonData?.skeleton?.spine || null,
        state: this.state,
        live2dReady: true,
        spineReady: true,
      };
    }

    destroy() {
      if (this.runtimeInstance?.destroy) this.runtimeInstance.destroy();
      if (this.fallbackRig) this.fallbackRig.destroy();
    }
  }

  /* ==========================================================================
   * Pipeline Controller & Unified Factory (window.AvalonAvatarPipeline)
   * ========================================================================== */
  const activeRigs = new Set();
  let detectedExternalModel = null;

  async function discoverConfiguredModel(forceProbe = false) {
    // 1. Explicit global runtime injection (zero 404 probes)
    if (typeof window.__AVALON_LIVE2D_MODEL__ === 'string' && window.__AVALON_LIVE2D_MODEL__.startsWith('/brand/')) {
      return {kind: 'live2d-cubism', url: window.__AVALON_LIVE2D_MODEL__};
    }
    if (typeof window.__AVALON_SPINE_MODEL__ === 'string' && window.__AVALON_SPINE_MODEL__.startsWith('/brand/')) {
      return {kind: 'spine-skeleton', url: window.__AVALON_SPINE_MODEL__};
    }

    // 2. Check /brand/asset-manifest.json (guaranteed 200 OK, reused from shared manifest loader)
    try {
      const {manifest} = await (forceProbe ? fetchAssetManifest(true) : manifestReadyPromise);
      const activeUrl = manifest?.avatar_pipeline?.active_model_url;
      if (typeof activeUrl === 'string' && activeUrl.startsWith('/brand/') && !isAssetBlocked(activeUrl)) {
        const kind = activeUrl.includes('spine') ? 'spine-skeleton' : 'live2d-cubism';
        return {kind, url: activeUrl};
      }
    } catch {
      /* ignore manifest fetch errors */
    }

    // 3. Only probe default drop-in paths when user explicitly triggers manual scan
    if (forceProbe) {
      for (const candidate of [
        {kind: 'live2d-cubism', url: '/brand/live2d/saber/saber.model3.json'},
        {kind: 'spine-skeleton', url: '/brand/live2d/saber/saber.spine.json'},
      ]) {
        if (isAssetBlocked(candidate.url)) continue;
        try {
          const probe = await fetch(candidate.url, {credentials: 'same-origin', cache: 'no-store'});
          if (probe.ok) return candidate;
        } catch {
          /* continue to next adapter */
        }
      }
    }
    return null;
  }

  function createAvatarRig(canvas, opts = {}) {
    let backend = new LayeredRigRenderer(canvas, opts);
    let currentMode = 'layered-rig';

    const controller = {
      get rendererMode() {
        return currentMode;
      },
      get formId() {
        return backend.formId || opts.formId || 'knight';
      },
      setForm(formId) {
        if (backend.setForm) backend.setForm(formId);
      },
      setState(state) {
        if (backend.setState) backend.setState(state);
      },
      setGaze(x, y) {
        if (backend.setGaze) backend.setGaze(x, y);
      },
      triggerMotion(group) {
        if (backend.triggerMotion) backend.triggerMotion(group);
      },
      setLipSync(level) {
        if (backend.setLipSync) backend.setLipSync(level);
      },
      setExpression(expr) {
        if (backend.setExpression) backend.setExpression(expr);
      },
      setPose(pose, poseOpts) {
        if (backend.setPose) backend.setPose(pose, poseOpts);
      },
      triggerPat(zone, patOpts) {
        if (backend.triggerPat) backend.triggerPat(zone, patOpts);
      },
      setPaused(paused) {
        if (backend.setPaused) backend.setPaused(paused);
        else if (backend.fallbackRig?.setPaused) backend.fallbackRig.setPaused(paused);
      },
      syncVisibility() {
        if (backend.syncVisibility) backend.syncVisibility();
        else if (backend.fallbackRig?.syncVisibility) backend.fallbackRig.syncVisibility();
      },
      clearFeatherCache() {
        if (backend.clearFeatherCache) backend.clearFeatherCache();
        else if (backend.fallbackRig?.clearFeatherCache) backend.fallbackRig.clearFeatherCache();
      },
      async loadModel(url) {
        const isSpine = String(url || '').includes('spine');
        const Adapter = isSpine ? SpineSkeletonAdapter : Live2DCubismAdapter;
        const candidate = new Adapter(canvas, {
          ...opts,
          formId: this.formId,
          state: backend.state || opts.state || 'idle',
        });
        try {
          const info = await candidate.loadModel(url);
          backend.destroy();
          backend = candidate;
          currentMode = info.mode;
          return info;
        } catch {
          candidate.destroy();
          return {loaded: false, mode: currentMode, fallback: true};
        }
      },
      async probeExternalModels(forceProbe = false) {
        const found = await discoverConfiguredModel(forceProbe);
        detectedExternalModel = found;
        if (found) {
          return this.loadModel(found.url);
        }
        return {loaded: false, mode: currentMode, fallback: true};
      },
      getDiagnostics() {
        return {
          ...backend.getDiagnostics(),
          rendererMode: currentMode,
          detectedExternalModel,
        };
      },
      destroy() {
        activeRigs.delete(controller);
        backend.destroy();
      },
    };

    activeRigs.add(controller);

    // Passive zero-404 manifest check (activates automatically if window.__AVALON_LIVE2D_MODEL__ or manifest declares one)
    if (opts.autoDiscover !== false) {
      controller.probeExternalModels(false).catch(() => {});
    }
    return controller;
  }

  window.AvalonAvatarPipeline = {
    FORMS,
    FORM_MAP,
    resolveFormDef,
    registerCustomForm,
    STATE_AURA,
    LayeredRigRenderer,
    Live2DCubismAdapter,
    SpineSkeletonAdapter,
    createAvatarRig,
    discoverConfiguredModel,
    drawFormVectorMedallion,
    assetManifest: window.AvalonAssetManifest,
    getRendererMode() {
      const first = activeRigs.values().next().value;
      return first ? first.rendererMode : 'layered-rig';
    },
    getActiveCount() {
      return activeRigs.size;
    },
    setGlobalState(state) {
      for (const rig of activeRigs) rig.setState(state);
    },
    setGlobalForm(formId) {
      for (const rig of activeRigs) rig.setForm(formId);
    },
    syncAllVisibility() {
      for (const rig of activeRigs) rig.syncVisibility();
    },
  };
})();
