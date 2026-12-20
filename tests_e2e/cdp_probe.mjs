// Zero-dependency Node v22 ESM + Google Chrome headless CDP probe for Avalon E2E tests.
import { spawn } from 'node:child_process';
import { mkdir, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { setTimeout as delay } from 'node:timers/promises';

function parseArgs(argv) {
  const opts = {
    url: '',
    tokenFile: '',
    mode: 'baseline',
    viewport: '1440x900',
    scheme: 'dark',
    screenshots: '',
    checkContrast: false,
    checkViews: true,
    checkDialogs: false,
    checkTeamDag: false,
    checkMarkdown: false,
    requireRichMarkdown: false,
    checkCurtainPersist: false,
    checkXssClean: false,
    checkLogout: false,
    checkActiveComposer: false,
    minSanctuaryMembers: 0,
    timeoutMs: 25000,
  };
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i];
    const next = () => {
      i += 1;
      if (i >= argv.length) throw Error('Missing value for ' + arg);
      return argv[i];
    };
    if (arg === '--url') opts.url = next();
    else if (arg.startsWith('--url=')) opts.url = arg.slice(6);
    else if (arg === '--token-file') opts.tokenFile = next();
    else if (arg.startsWith('--token-file=')) opts.tokenFile = arg.slice(13);
    else if (arg === '--mode') opts.mode = next();
    else if (arg.startsWith('--mode=')) opts.mode = arg.slice(7);
    else if (arg === '--viewport') opts.viewport = next();
    else if (arg.startsWith('--viewport=')) opts.viewport = arg.slice(11);
    else if (arg === '--scheme') opts.scheme = next();
    else if (arg.startsWith('--scheme=')) opts.scheme = arg.slice(9);
    else if (arg === '--screenshots' || arg === '--screenshot') opts.screenshots = next();
    else if (arg.startsWith('--screenshots=')) opts.screenshots = arg.slice(14);
    else if (arg.startsWith('--screenshot=')) opts.screenshots = arg.slice(13);
    else if (arg === '--min-sanctuary-members') opts.minSanctuaryMembers = Number(next());
    else if (arg.startsWith('--min-sanctuary-members=')) opts.minSanctuaryMembers = Number(arg.slice(24));
    else if (arg === '--timeout') opts.timeoutMs = Number(next());
    else if (arg.startsWith('--timeout=')) opts.timeoutMs = Number(arg.slice(10));
    else if (arg === '--check-contrast') opts.checkContrast = true;
    else if (arg === '--no-check-views') opts.checkViews = false;
    else if (arg === '--check-dialogs') opts.checkDialogs = true;
    else if (arg === '--check-team-dag') opts.checkTeamDag = true;
    else if (arg === '--check-markdown') opts.checkMarkdown = true;
    else if (arg === '--require-rich-markdown') opts.requireRichMarkdown = true;
    else if (arg === '--check-curtain-persist') opts.checkCurtainPersist = true;
    else if (arg === '--check-xss-clean') opts.checkXssClean = true;
    else if (arg === '--check-logout') opts.checkLogout = true;
    else if (arg === '--check-active-composer') opts.checkActiveComposer = true;
  }
  if (!opts.url) throw Error('--url is required');
  const parsed = new URL(opts.url);
  if (!['127.0.0.1', 'localhost'].includes(parsed.hostname)) {
    throw Error('Refusing non-loopback URL: ' + opts.url);
  }
  const m = /^(\d+)x(\d+)$/.exec(opts.viewport);
  if (!m) throw Error('Invalid --viewport: ' + opts.viewport);
  opts.width = Number(m[1]);
  opts.height = Number(m[2]);
  opts.mobile = opts.width < 600;
  if (!['dark', 'light'].includes(opts.scheme)) {
    throw Error('Invalid --scheme: ' + opts.scheme);
  }
  if (!['baseline', 'full'].includes(opts.mode)) {
    throw Error('Invalid --mode: ' + opts.mode);
  }
  if (opts.mode === 'full') {
    opts.checkContrast = true;
    opts.checkDialogs = true;
  }
  return opts;
}

function isAllowedUrl(rawUrl, allowedOrigin) {
  if (!rawUrl) return true;
  if (rawUrl.startsWith('data:') || rawUrl.startsWith('blob:') || rawUrl === 'about:blank') {
    return true;
  }
  try {
    const u = new URL(rawUrl);
    if (u.origin === allowedOrigin) return true;
    if (['127.0.0.1', 'localhost'].includes(u.hostname)) return true;
    return false;
  } catch {
    return false;
  }
}

async function run() {
  const opts = parseArgs(process.argv.slice(2));
  const allowedOrigin = new URL(opts.url).origin;
  const temp = await mkdtemp(path.join(tmpdir(), 'avalon-cdp-'));
  const downloadDir = path.join(temp, 'download');
  await mkdir(downloadDir, { recursive: true });

  const chromeBin = process.env.RELAY_CHROME || '/usr/bin/google-chrome';
  const chrome = spawn(
    chromeBin,
    [
      '--headless=new',
      '--remote-debugging-pipe',
      '--disable-sync',
      '--no-first-run',
      '--disable-background-networking',
      '--disable-dev-shm-usage',
      '--no-sandbox',
      '--user-data-dir=' + path.join(temp, 'profile'),
      'about:blank',
    ],
    {
      stdio: ['ignore', 'ignore', 'ignore', 'pipe', 'pipe'],
      env: { ...process.env, TMPDIR: temp },
    },
  );

  const pending = new Map();
  const eventHandlers = new Map();
  let nextId = 1;
  let buffer = '';

  const onEvent = (method, fn) => {
    if (!eventHandlers.has(method)) eventHandlers.set(method, []);
    eventHandlers.get(method).push(fn);
  };

  chrome.stdio[4].setEncoding('utf8');
  chrome.stdio[4].on('data', (chunk) => {
    buffer += chunk;
    for (let boundary; (boundary = buffer.indexOf('\0')) >= 0;) {
      const slice = buffer.slice(0, boundary);
      buffer = buffer.slice(boundary + 1);
      if (!slice.trim()) continue;
      const frame = JSON.parse(slice);
      if (frame.id !== undefined) {
        if (!pending.has(frame.id)) continue;
        const entry = pending.get(frame.id);
        pending.delete(frame.id);
        if (frame.error) entry.reject(Error(frame.error.message || JSON.stringify(frame.error)));
        else entry.resolve(frame.result);
      } else if (frame.method) {
        const handlers = eventHandlers.get(frame.method) || [];
        for (const fn of handlers) {
          try {
            fn(frame.params || {});
          } catch {
            // ignore collector errors
          }
        }
      }
    }
  });

  const call = (method, params = {}, sessionId = undefined) => {
    const id = nextId++;
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        pending.delete(id);
        reject(Error('CDP timeout: ' + method));
      }, opts.timeoutMs);
      pending.set(id, {
        resolve: (v) => {
          clearTimeout(timer);
          resolve(v);
        },
        reject: (e) => {
          clearTimeout(timer);
          reject(e);
        },
      });
      chrome.stdio[3].write(JSON.stringify({ method, params, id, sessionId }) + '\0');
    });
  };

  const failPending = (reason) => {
    for (const p of pending.values()) p.reject(Error(reason));
    pending.clear();
  };
  chrome.on('error', (err) => failPending('Chrome spawn error: ' + err.message));
  chrome.stdio[3].on('error', () => failPending('CDP write pipe closed'));
  chrome.stdio[4].on('error', () => failPending('CDP read pipe closed'));
  chrome.on('exit', () => failPending('Chrome exited unexpectedly'));

  const until = async (checkFn, label, ms = 15000) => {
    const deadline = Date.now() + ms;
    while (Date.now() < deadline) {
      if (await checkFn()) return;
      await delay(150);
    }
    throw Error('Timed out waiting for: ' + label);
  };

  const report = {
    ok: false,
    mode: opts.mode,
    viewport: opts.viewport,
    scheme: opts.scheme,
    runtimeExceptions: [],
    consoleErrors: [],
    logErrors: [],
    cspViolations: [],
    externalRequests: [],
    httpHeaders: {},
    overflows: [],
    overlaps: [],
    clippedLabels: [],
    contrastChecks: [],
    contrastFailures: [],
    viewsChecked: [],
    missingViews: [],
    missingDialogs: [],
    sanctuary: {},
    teamDag: null,
    markdownCheck: null,
    curtainPersist: null,
    logoutStatus: null,
    screenshots: [],
    failures: [],
  };

  let allowExpected401 = true;

  onEvent('Runtime.exceptionThrown', (params) => {
    const desc = params?.exceptionDetails?.exception?.description || params?.exceptionDetails?.text || 'Runtime exception';
    report.runtimeExceptions.push(String(desc));
  });
  onEvent('Runtime.consoleAPICalled', (params) => {
    if (params.type === 'error') {
      const txt = (params.args || []).map((a) => a.value ?? a.description ?? '').join(' ');
      report.consoleErrors.push(txt || 'console.error');
    }
  });
  onEvent('Log.entryAdded', (params) => {
    const entry = params.entry || {};
    if (entry.level === 'error') {
      if (allowExpected401 && entry.source === 'network' && String(entry.text || '').includes('status of 401')) {
        return;
      }
      report.logErrors.push(`${entry.source || 'log'}: ${entry.text || ''}`);
    }
  });
  onEvent('Network.requestWillBeSent', (params) => {
    const url = params?.request?.url || '';
    if (!isAllowedUrl(url, allowedOrigin)) {
      report.externalRequests.push(url);
    }
  });
  onEvent('Network.responseReceived', (params) => {
    const url = params?.response?.url || '';
    if (url === opts.url || url === opts.url + '/') {
      const headers = {};
      for (const [k, v] of Object.entries(params.response.headers || {})) {
        headers[k.toLowerCase()] = String(v);
      }
      report.httpHeaders = headers;
    }
  });

  try {
    const { targetId } = await call('Target.createTarget', { url: 'about:blank' });
    const { sessionId } = await call('Target.attachToTarget', { targetId, flatten: true });
    const cmd = (method, params = {}) => call(method, params, sessionId);
    const js = async (expression) => {
      const reply = await cmd('Runtime.evaluate', { expression, returnByValue: true, awaitPromise: true });
      if (reply.exceptionDetails) {
        const msg = reply.exceptionDetails.exception?.description || reply.exceptionDetails.text || 'JS error';
        throw Error('Runtime.evaluate failed: ' + msg);
      }
      return reply.result ? reply.result.value : undefined;
    };

    await call('Browser.setDownloadBehavior', { behavior: 'allow', downloadPath: downloadDir });
    await cmd('Page.enable');
    await cmd('Runtime.enable');
    await cmd('Log.enable');
    await cmd('Network.enable');
    await cmd('Page.addScriptToEvaluateOnNewDocument', {
      source: `
        window.__e2eCspViolations = [];
        window.__e2eAlerts = [];
        window.alert = (m) => { window.__e2eAlerts.push(String(m)); };
        document.addEventListener('securitypolicyviolation', (e) => {
          window.__e2eCspViolations.push({
            directive: e.violatedDirective,
            blockedURI: e.blockedURI,
            effectiveDirective: e.effectiveDirective
          });
        });
      `,
    });

    await cmd('Emulation.setDeviceMetricsOverride', {
      width: opts.width,
      height: opts.height,
      deviceScaleFactor: 1,
      mobile: opts.mobile,
    });

    await cmd('Page.navigate', { url: opts.url });
    await until(() => js('document.readyState === "complete"'), 'document readyState');

    if (opts.tokenFile) {
      const token = (await readFile(opts.tokenFile, 'utf8')).trim();
      await until(() => js('Boolean(document.querySelector("#token"))'), '#token');
      await js(`
        (() => {
          const input = document.querySelector('#token');
          input.value = ${JSON.stringify(token)};
          document.querySelector('#signin button[type="submit"], #signin button').click();
        })()
      `);
      await until(() => js('Boolean(document.querySelector("#workspace") && !document.querySelector("#workspace").hidden)'), '#workspace visible');
      await delay(300);
      allowExpected401 = false;
    }

    // Apply requested color scheme via UI button if present, or dataset fallback
    await js(`
      (() => {
        const target = ${JSON.stringify(opts.scheme)};
        const btn = document.querySelector('[data-color-scheme-btn="' + target + '"]');
        if (btn) {
          btn.click();
        } else if (document.documentElement.dataset.colorScheme !== target) {
          const toggle = document.querySelector('#theme-toggle');
          if (toggle) toggle.click();
        }
        if (document.documentElement.dataset.colorScheme !== target) {
          document.documentElement.dataset.colorScheme = target;
        }
      })()
    `);
    await delay(200);

    // Check CSP header
    const cspHeader = report.httpHeaders['content-security-policy'] || '';
    if (!cspHeader.includes("default-src 'self'")) {
      report.failures.push(`Missing strict CSP default-src 'self' header (got: ${cspHeader})`);
    }

    const inspectViewportLayout = async (label) => {
      const res = await js(`
        (() => {
          const sw = document.documentElement.scrollWidth;
          const iw = window.innerWidth;
          const overlaps = [];
          const clipped = [];
          const isVis = (el) => {
            if (!el) return false;
            const st = getComputedStyle(el);
            if (st.display === 'none' || st.visibility === 'hidden' || Number(st.opacity) === 0) return false;
            const r = el.getBoundingClientRect();
            return r.width > 1 && r.height > 1;
          };
          const navBtns = Array.from(document.querySelectorAll('.work-nav .nav-main-btn, .top-glass-cluster > button, #app-titlebar button'))
            .filter(isVis)
            .map(el => ({
              id: el.id || el.textContent.trim().slice(0, 24),
              rect: el.getBoundingClientRect(),
              sw: el.scrollWidth,
              cw: el.clientWidth,
              st: getComputedStyle(el)
            }));
          for (let i = 0; i < navBtns.length; i++) {
            const a = navBtns[i];
            if (a.st.overflow === 'hidden' && a.st.textOverflow !== 'ellipsis' && a.cw > 0 && a.sw > a.cw + 4) {
              clipped.push({ id: a.id, scrollWidth: a.sw, clientWidth: a.cw });
            }
            for (let j = i + 1; j < navBtns.length; j++) {
              const b = navBtns[j];
              const ix = Math.max(0, Math.min(a.rect.right, b.rect.right) - Math.max(a.rect.left, b.rect.left));
              const iy = Math.max(0, Math.min(a.rect.bottom, b.rect.bottom) - Math.max(a.rect.top, b.rect.top));
              if (ix > 2 && iy > 2) {
                overlaps.push({ a: a.id, b: b.id, ix: Math.round(ix), iy: Math.round(iy) });
              }
            }
          }
          const petEl = document.querySelector('#saber-pet-root');
          if (isVis(petEl)) {
            const petRect = petEl.getBoundingClientRect();
            const petTargets = Array.from(document.querySelectorAll([
              '.hero-pill', '.hero-prompt-submit', '#hero-topic-input', '#hero-topic-submit',
              '.head-actions button', '.compose-capsule', '.compose-stats-strip',
              '.compose button', '.compose select', '.compose textarea', '.compose input',
              '.work-nav .nav-main-btn', '.top-glass-cluster > button', '#app-titlebar button',
              '.wide-view:not([hidden]) button', '.wide-view:not([hidden]) select',
              '.wide-view:not([hidden]) input', '.wide-view:not([hidden]) textarea',
              '.wide-view:not([hidden]) summary', '.wide-view:not([hidden]) .team-stage-col',
              '.wide-view:not([hidden]) .team-step-item', '.wide-view:not([hidden]) .agent-row',
              '.wide-view:not([hidden]) .allow-card', '.wide-view:not([hidden]) .exchange-row',
              '.wide-view:not([hidden]) .persona-row', '.wide-view:not([hidden]) .gw-kpi-card',
              '.wide-view:not([hidden]) #team-dag-wrap'
            ].join(', ')))
              .filter(isVis)
              .filter(el => !petEl.contains(el));
            for (const el of petTargets) {
              const r = el.getBoundingClientRect();
              const ix = Math.max(0, Math.min(petRect.right, r.right) - Math.max(petRect.left, r.left));
              const iy = Math.max(0, Math.min(petRect.bottom, r.bottom) - Math.max(petRect.top, r.top));
              if (ix > 2 && iy > 2) {
                overlaps.push({ a: 'saber-pet-root', b: el.id || el.getAttribute('aria-label') || el.className || el.textContent.trim().slice(0, 24), ix: Math.round(ix), iy: Math.round(iy) });
              }
            }
          }
          return { scrollWidth: sw, innerWidth: iw, overlaps, clipped };
        })()
      `);
      if (res.scrollWidth > res.innerWidth) {
        report.overflows.push({ label, scrollWidth: res.scrollWidth, innerWidth: res.innerWidth });
      }
      if (res.overlaps.length) {
        report.overlaps.push({ label, items: res.overlaps });
      }
      if (res.clipped.length) {
        report.clippedLabels.push({ label, items: res.clipped });
      }
    };

    const inspectViewLayoutWithScroll = async (label) => {
      await inspectViewportLayout(label);
      if (opts.mode === 'full') {
        const scrolled = await js(`
          (() => {
            const w = document.querySelector('.wide-view:not([hidden])');
            if (!w || w.scrollHeight <= w.clientHeight + 2) return false;
            w.scrollTop = w.scrollHeight;
            return true;
          })()
        `);
        if (scrolled) {
          await delay(60);
          await inspectViewportLayout(`${label}-bottom`);
          await js(`
            (() => {
              const w = document.querySelector('.wide-view:not([hidden])');
              if (w) w.scrollTop = 0;
            })()
          `);
        }
      }
    };

    const navigateAndCheckViewsDone = true;

    // Check views
    if (opts.checkViews && opts.tokenFile) {
      const baseNavIds = [
        ['discussion', '#discussion-nav', '#discussion-view'],
        ['desk', '#desk-nav', '#desk-view'],
        ['roundtable', '#roundtable-nav', '#roundtable-view'],
        ['library', '#library-nav', '#library-view'],
        ['artifacts', '#artifacts-nav', '#artifacts-view'],
        ['allowances', '#allowances-nav', '#allowances-view'],
        ['agents', '#agents-nav', '#agents-view'],
        ['gateway', '#gateway-nav', '#gateway-view'],
        ['extensions', '#extensions-nav', '#extensions-view'],
        ['activity', '#activity-nav', '#activity-view'],
        ['grants', '#grants-nav', '#grants-view'],
      ];
      for (const [name, navSel, viewSel] of baseNavIds) {
        const navState = await js(`
          (() => {
            const nav = document.querySelector(${JSON.stringify(navSel)});
            const view = document.querySelector(${JSON.stringify(viewSel)});
            if (!nav || !view) return { exists: false, visible: false };
            const visible = !nav.hidden;
            if (visible) nav.click();
            return { exists: true, visible };
          })()
        `);
        if (!navState.exists) {
          report.missingViews.push(name);
          continue;
        }
        if (!navState.visible) {
          report.failures.push(`Owner nav button unexpectedly hidden: ${name} (${navSel})`);
          continue;
        }
        await delay(160);
        await inspectViewLayoutWithScroll(name);
        report.viewsChecked.push(name);
        if (name === 'gateway' && opts.mode === 'full') {
          // Navigating and filtering the directory must work without a profile,
          // an external registry request or a model call.
          await js("document.querySelector('#gw-tab-providers')?.click()");
          await until(() => js("Boolean(document.querySelector('#gw-panel-providers:not([hidden]) .gc-preset'))"),
            'provider directory');
          await inspectViewLayoutWithScroll('gateway-providers');
          const providerAction = await js("Boolean(document.getElementById('gw-custom-provider')?.getClientRects().length)");
          if (!providerAction || await js("Boolean(document.querySelector('#gateway-view #gw-plugin-search,#gw-tab-plugins'))")) {
            report.failures.push('Expected providers without a nested extension center');
          }
        }
        if (name === 'extensions' && opts.mode === 'full') {
          await until(() => js("Boolean(document.querySelector('#extensions-view:not([hidden]) .gc-plugin'))"),
            'independent plugin directory');
          report.gatewayCatalog = await js(`
            (() => {
              const search = document.getElementById('gw-plugin-search');
              const set = text => {
                search.value = text;
                search.dispatchEvent(new Event('input', {bubbles:true}));
              };
              const previous = search.value;
              set('大肥鱼');
              const whale = document.querySelector('[data-plugin="avalon.whale"] img');
              const filtered = Boolean(whale && whale.getClientRects().length);
              const custom = !document.getElementById('gw-custom-provider')?.getClientRects().length &&
                document.getElementById('gateway-view').hidden &&
                new URL(location.href).searchParams.get('view') === 'extensions';
              const requests = performance.getEntriesByType('resource').filter(entry =>
                /^\\/api\\/(gateway|extensions)\\/(discover|translate|test|init)$/.test(new URL(entry.name).pathname)).length;
              set(previous);
              return {custom, filtered, requests};
            })()
          `);
          const {custom, filtered, requests} = report.gatewayCatalog;
          if (!custom || !filtered || requests) report.failures.push('Independent extension center check failed');
          // A fresh owner's built-in and installed catalogs must also work with no model profile.
          const started = await js("performance.setResourceTimingBufferSize(2000); performance.now()");
          for (const tab of ['builtin', 'installed']) {
            await js("document.querySelector('#extension-shortcuts [data-extension-tab=" + tab + "]').click()");
            await until(() => js("Boolean(document.querySelector('#extension-rule-toggle[aria-expanded=false]'))"),
              'optional model rules in ' + tab);
            await js("window.AvalonExtensions.refresh().then(() => true)");
            await inspectViewLayoutWithScroll('extensions-' + tab);
          }
          report.catalogGatewayReads = await js("performance.getEntriesByType('resource').filter(e => e.startTime >= " +
            started + " && new URL(e.name).pathname.startsWith('/api/gateway/')).length");
          if (report.catalogGatewayReads) report.failures.push('Listing extensions contacted the gateway');
          await js("document.querySelector('#extension-shortcuts [data-extension-tab=discover]').click()");
        }
      }

      // Return to discussion view for clean screenshot and markdown checks
      await js(`document.querySelector('#discussion-nav')?.click()`);
      await delay(120);
    } else {
      await inspectViewportLayout('initial');
    }

    if (opts.checkActiveComposer || (opts.mode === 'full' && opts.tokenFile)) {
      const composerVis = await js(`
        (() => {
          const isVis = (el) => {
            if (!el) return false;
            const st = getComputedStyle(el);
            if (st.display === 'none' || st.visibility === 'hidden' || Number(st.opacity) === 0) return false;
            const r = el.getBoundingClientRect();
            return r.width > 1 && r.height > 1;
          };
          return isVis(document.querySelector('#thread-view')) && isVis(document.querySelector('.compose'));
        })()
      `);
      if (!composerVis) {
        if (opts.checkActiveComposer) {
          report.failures.push('Active thread composer (#thread-view / .compose) is not visible for --check-active-composer');
        }
      } else {
        const saved = await js(`
          (() => {
            const pet = document.querySelector('#saber-pet-root');
            const taskTab = document.querySelector('#task-tab');
            return {
              hadCorner: Boolean(pet && Object.prototype.hasOwnProperty.call(pet.dataset, 'petCorner')),
              corner: pet?.dataset.petCorner || '',
              wasTask: taskTab?.getAttribute('aria-pressed') === 'true',
            };
          })()
        `);
        const composerStates = [
          ['discussion-active-chat-br', '#chat-tab', 'br'],
          ['discussion-active-chat-bl', '#chat-tab', 'bl'],
          ['discussion-active-task-bl', '#task-tab', 'bl'],
          ['discussion-active-task-br', '#task-tab', 'br'],
        ];
        for (const [label, tabSel, corner] of composerStates) {
          await js(`
            (() => {
              const tab = document.querySelector(${JSON.stringify(tabSel)});
              if (tab && tab.getAttribute('aria-pressed') !== 'true') tab.click();
              const pet = document.querySelector('#saber-pet-root');
              if (pet) pet.dataset.petCorner = ${JSON.stringify(corner)};
            })()
          `);
          await delay(80);
          await inspectViewportLayout(label);
        }
        await js(`
          (() => {
            const restoreTab = document.querySelector(${JSON.stringify(saved.wasTask ? '#task-tab' : '#chat-tab')});
            if (restoreTab && restoreTab.getAttribute('aria-pressed') !== 'true') restoreTab.click();
            const pet = document.querySelector('#saber-pet-root');
            if (pet) {
              if (${JSON.stringify(saved.hadCorner)}) pet.dataset.petCorner = ${JSON.stringify(saved.corner)};
              else delete pet.dataset.petCorner;
            }
          })()
        `);
        await delay(80);
      }
    }

    if (opts.mode === 'full' && opts.tokenFile && (opts.viewport === '390x844' || opts.mobile)) {
      await js(`document.querySelector('#open-sidebar')?.click()`);
      await delay(120);
      const drawerState = await js(`
        (() => {
          const layout = document.querySelector('.layout');
          const left = document.querySelector('.left');
          const scrim = document.querySelector('#nav-scrim');
          const pet = document.querySelector('#saber-pet-root');
          const leftZ = left ? Number(getComputedStyle(left).zIndex) || 0 : 0;
          const scrimZ = scrim ? Number(getComputedStyle(scrim).zIndex) || 0 : 0;
          const petHidden = !pet || getComputedStyle(pet).display === 'none';
          const hitTests = {};
          for (const sel of ['#close-sidebar', '#discussion-nav', '#roundtable-nav']) {
            const el = document.querySelector(sel);
            if (!el) {
              hitTests[sel] = { exists: false, clickableSelfOrChild: false, hitId: '' };
              continue;
            }
            const r = el.getBoundingClientRect();
            const cx = r.left + r.width / 2;
            const cy = r.top + r.height / 2;
            const hit = (r.width > 0 && r.height > 0) ? document.elementFromPoint(cx, cy) : null;
            hitTests[sel] = {
              exists: true,
              width: Math.round(r.width),
              height: Math.round(r.height),
              hitId: hit?.id || '',
              hitTag: hit?.tagName || '',
              clickableSelfOrChild: Boolean(hit && hit.id !== 'nav-scrim' && (el === hit || el.contains(hit))),
            };
          }
          return {
            drawer: layout?.dataset.drawer || '',
            leftZ,
            scrimZ,
            petHidden,
            hitTests,
          };
        })()
      `);
      await js(`document.querySelector('#close-sidebar')?.click()`);
      await delay(120);
      const drawerClosed = await js(`
        (() => ({
          drawer: document.querySelector('.layout')?.dataset.drawer || '',
          scrimHidden: Boolean(document.querySelector('#nav-scrim')?.hidden),
        }))()
      `);
      report.mobileDrawer = { ...drawerState, closed: drawerClosed };
      if (drawerState.drawer !== 'nav') {
        report.failures.push('Mobile nav drawer did not open via #open-sidebar: ' + JSON.stringify(drawerState));
      }
      if (!(drawerState.leftZ > drawerState.scrimZ)) {
        report.failures.push(`Mobile nav drawer z-index (${drawerState.leftZ}) is not above #nav-scrim (${drawerState.scrimZ})`);
      }
      if (!drawerState.petHidden) {
        report.failures.push('Mobile #saber-pet-root remained visible while [data-drawer="nav"] was open');
      }
      for (const [sel, ht] of Object.entries(drawerState.hitTests || {})) {
        if (!ht.exists || !ht.clickableSelfOrChild) {
          report.failures.push(`Mobile drawer control ${sel} not hit-testable: ` + JSON.stringify(ht));
        }
      }
      if (drawerClosed.drawer !== '' || !drawerClosed.scrimHidden) {
        report.failures.push('Mobile nav drawer did not close cleanly via #close-sidebar: ' + JSON.stringify(drawerClosed));
      }
    }

    // Sanctuary stage, dynamic island, appearance popover, dialogs
    const uiCheck = await js(`
      (() => {
        const stage = document.querySelector('#sanctuary-stage');
        const island = document.querySelector('#dynamic-island');
        const popover = document.querySelector('#appearance-popover');
        const pet = document.querySelector('#saber-pet-root');
        const requiredDialogs = [
          '#windows-dialog', '#peer-dialog', '#register-dialog', '#mandate-create-dialog',
          '#mandate-dialog', '#persona-dialog', '#invite-dialog', '#rt-create-dialog',
          '#agent-sync-dialog', '#receipt-dialog', '#accept-dispute-dialog', '#create-dialog',
          '#rendezvous-pair-dialog', '#command-palette'
        ];
        const missingDialogs = requiredDialogs.filter(sel => !document.querySelector(sel));
        const memberCards = document.querySelectorAll('#sanctuary-stage [data-member-id], #sanctuary-stage .orbit-node, #sanctuary-stage .commander-node, #sanctuary-stage .sanctuary-node').length;
        return {
          hasStage: Boolean(stage),
          hasIsland: Boolean(island),
          hasPopover: Boolean(popover),
          hasPet: Boolean(pet),
          missingDialogs,
          memberCards
        };
      })()
    `);
    report.missingDialogs = uiCheck.missingDialogs;
    report.sanctuary = {
      hasStage: uiCheck.hasStage,
      hasIsland: uiCheck.hasIsland,
      hasPopover: uiCheck.hasPopover,
      hasPet: uiCheck.hasPet,
      memberCards: uiCheck.memberCards,
    };
    if (!uiCheck.hasStage || !uiCheck.hasIsland || !uiCheck.hasPopover || !uiCheck.hasPet) {
      report.failures.push('Missing core UI shell element (stage/island/popover/pet)');
    }
    if (opts.checkDialogs && uiCheck.missingDialogs.length > 0) {
      report.failures.push('Missing dialogs: ' + uiCheck.missingDialogs.join(', '));
    }
    if (opts.minSanctuaryMembers > 0 && uiCheck.memberCards < opts.minSanctuaryMembers) {
      report.failures.push(`Expected >= ${opts.minSanctuaryMembers} sanctuary member items, found ${uiCheck.memberCards}`);
    }

    // Contrast computation across CSS ink tokens & visible text
    const contrastData = await js(`
      (() => {
        const parseColor = (str) => {
          const c = document.createElement('canvas');
          c.width = 1; c.height = 1;
          const ctx = c.getContext('2d');
          ctx.clearRect(0, 0, 1, 1);
          ctx.fillStyle = '#000000';
          ctx.fillStyle = str;
          const norm = ctx.fillStyle;
          ctx.fillRect(0, 0, 1, 1);
          const d = ctx.getImageData(0, 0, 1, 1).data;
          return [d[0], d[1], d[2], d[3] / 255, norm];
        };
        const lum = ([r, g, b]) => {
          const f = (v) => {
            const s = v / 255;
            return s <= 0.03928 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4);
          };
          return 0.2126 * f(r) + 0.7152 * f(g) + 0.0722 * f(b);
        };
        const blend = (fg, bg) => {
          const a = fg[3];
          return [
            fg[0] * a + bg[0] * (1 - a),
            fg[1] * a + bg[1] * (1 - a),
            fg[2] * a + bg[2] * (1 - a),
            1
          ];
        };
        const ratio = (fg, bg) => {
          const l1 = lum(fg);
          const l2 = lum(bg);
          return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
        };
        const rootStyle = getComputedStyle(document.documentElement);
        const bodyBgRaw = rootStyle.getPropertyValue('--bg').trim() || getComputedStyle(document.body).backgroundColor;
        const baseBg = parseColor(bodyBgRaw);
        const bgTokens = ['--bg', '--card', '--card-2', '--pane'];
        const fgTokens = ['--fg', '--fg-2', '--ctl-fg', '--muted', '--faint'];
        const checks = [];
        for (const bgName of bgTokens) {
          const bgVal = rootStyle.getPropertyValue(bgName).trim();
          if (!bgVal) continue;
          const bgParsed = blend(parseColor(bgVal), baseBg);
          for (const fgName of fgTokens) {
            const fgVal = rootStyle.getPropertyValue(fgName).trim();
            if (!fgVal) continue;
            const fgParsed = blend(parseColor(fgVal), bgParsed);
            const r = ratio(fgParsed, bgParsed);
            checks.push({ fg: fgName, bg: bgName, fgVal, bgVal, ratio: Number(r.toFixed(2)) });
          }
        }
        return checks;
      })()
    `);
    report.contrastChecks = contrastData;
    for (const item of contrastData) {
      if (item.ratio < 4.5) {
        report.contrastFailures.push(item);
      }
    }
    if (opts.checkContrast && report.contrastFailures.length > 0) {
      report.failures.push(`WCAG AA contrast < 4.5:1 on ${report.contrastFailures.map((x) => `${x.fg}@${x.bg}=${x.ratio}`).join(', ')}`);
    }

    if (opts.checkMarkdown) {
      const md = await js(`
        (() => {
          const tables = document.querySelectorAll('.md table, .prose table, .msg-body table, .md-body table').length;
          const checks = document.querySelectorAll('.md input[type="checkbox"], .prose input[type="checkbox"], .msg-body input[type="checkbox"], .md-body input[type="checkbox"]').length;
          const dels = document.querySelectorAll('.md del, .prose del, .msg-body del, .md-body del').length;
          const codeTokens = document.querySelectorAll('pre code .token, .md-code-pre code .token').length;
          const alerts = (window.__e2eAlerts || []).length;
          const jsLinks = Array.from(document.querySelectorAll('a[href]')).filter(a => /^\s*javascript:/i.test(a.getAttribute('href') || '')).length;
          return { tables, checks, dels, codeTokens, alerts, jsLinks };
        })()
      `);
      report.markdownCheck = md;
      if (md.alerts > 0 || md.jsLinks > 0) {
        report.failures.push('XSS payload executed or unsafe javascript: link rendered: ' + JSON.stringify(md));
      }
      if (opts.requireRichMarkdown && (md.tables < 1 || md.codeTokens < 1)) {
        report.failures.push('Rich markdown/Prism tokens missing: ' + JSON.stringify(md));
      }
    }

    if (opts.checkXssClean) {
      const xss = await js(`({ alerts: (window.__e2eAlerts || []).length, jsLinks: Array.from(document.querySelectorAll('a[href]')).filter(a => /^\s*javascript:/i.test(a.getAttribute('href') || '')).length })`);
      if (xss.alerts > 0 || xss.jsLinks > 0) {
        report.failures.push('XSS check failed: ' + JSON.stringify(xss));
      }
    }

    if (opts.checkCurtainPersist) {
      await js(`
        (() => {
          document.querySelector('#appearance-toggle')?.click();
          document.querySelector('[data-color-scheme-btn="light"]')?.click();
          document.querySelector('[data-curtain-policy-btn="calm"]')?.click();
        })()
      `);
      await delay(150);
      await cmd('Page.reload', { ignoreCache: true });
      await until(() => js('document.readyState === "complete"'), 'reload readyState');
      await delay(250);
      const persisted = await js(`({ scheme: document.documentElement.dataset.colorScheme, policy: document.documentElement.dataset.curtainPolicy })`);
      report.curtainPersist = persisted;
      if (persisted.scheme !== 'light' || persisted.policy !== 'calm') {
        report.failures.push('Appearance scheme/curtain did not persist after reload: ' + JSON.stringify(persisted));
      }
    }

    // Collect DOM CSP violations
    const cspViolations = await js('window.__e2eCspViolations || []');
    report.cspViolations = cspViolations;

    // Screenshot capture if requested
    if (opts.screenshots) {
      await mkdir(opts.screenshots, { recursive: true });
      const fileName = `cdp-${opts.mode}-${opts.viewport}-${opts.scheme}.png`;
      const outPath = path.join(opts.screenshots, fileName);
      const { data } = await cmd('Page.captureScreenshot', { format: 'png' });
      await writeFile(outPath, Buffer.from(data, 'base64'));
      report.screenshots.push(outPath);
    }

    if (opts.checkLogout && opts.tokenFile) {
      allowExpected401 = true;
      await js(`document.querySelector('#logout')?.click()`);
      await until(() => js('Boolean(document.querySelector("#token") && !document.querySelector("#login").hidden)'), 'login form after logout');
      const status = await js('fetch("/api/threads").then(r => r.status)');
      report.logoutStatus = status;
      if (status !== 401) {
        report.failures.push(`Expected 401 after logout, got ${status}`);
      }
    }

    if (report.runtimeExceptions.length) report.failures.push('Runtime exceptions: ' + report.runtimeExceptions.join('; '));
    if (report.consoleErrors.length) report.failures.push('Console errors: ' + report.consoleErrors.join('; '));
    if (report.logErrors.length) report.failures.push('Browser log errors: ' + report.logErrors.join('; '));
    if (report.cspViolations.length) report.failures.push('CSP violations: ' + JSON.stringify(report.cspViolations));
    if (report.externalRequests.length) report.failures.push('External requests blocked: ' + report.externalRequests.join(', '));
    if (report.overflows.length) report.failures.push('Horizontal overflow: ' + JSON.stringify(report.overflows));
    if (report.missingViews.length) report.failures.push('Missing views: ' + report.missingViews.join(', '));
    if (opts.mode === 'full' && report.overlaps.length) report.failures.push('Element overlaps: ' + JSON.stringify(report.overlaps));
    if (opts.mode === 'full' && report.clippedLabels.length) report.failures.push('Clipped labels: ' + JSON.stringify(report.clippedLabels));

    report.ok = report.failures.length === 0;
  } catch (err) {
    report.failures.push(err?.stack || err?.message || String(err));
    report.ok = false;
  } finally {
    const exited = new Promise((resolve) => {
      if (chrome.exitCode !== null || chrome.signalCode !== null) resolve();
      else chrome.once('exit', resolve);
    });
    if (chrome.exitCode === null && chrome.signalCode === null) {
      await call('Browser.close').catch(() => {});
      await Promise.race([exited, delay(2000)]);
    }
    if (chrome.exitCode === null && chrome.signalCode === null) {
      chrome.kill('SIGKILL');
      await Promise.race([exited, delay(2000)]);
    }
    await rm(temp, { recursive: true, force: true, maxRetries: 5 });
  }

  process.stdout.write(JSON.stringify(report, null, 2) + '\n');
  process.exit(report.ok ? 0 : 1);
}

run();
