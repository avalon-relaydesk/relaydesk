"""Regression tests for bilingual i18n, AGPL About dialog, Pure FOSS fallback,
Gateway provider directory & Clean Mode, Tauri/Windows security hardening, and SHA-256 lockfiles.
"""
from __future__ import annotations

from contextlib import ExitStack
import http.client
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import zipfile

from desk import admin, windows_avalon_bundle
from desk.server import Relay
from tests.test_v35_desktop_wave_a import _check_balanced_delimiters

REPO_ROOT = Path(__file__).resolve().parents[1]
WEB_DIR = REPO_ROOT / "web"
DESKTOP_DIR = REPO_ROOT / "desktop"
TAURI_DIR = DESKTOP_DIR / "src-tauri"

CSP_HAZARD_RE = re.compile(
    r"\.style\.|\bstyle\s*=|\.(?:innerHTML|outerHTML)\b|insertAdjacentHTML\s*\(|\beval\s*\(|new\s+Function\s*\("
    r"|setAttribute\s*\(\s*['\"]style['\"]|\bcssText\b|\bcreateContextualFragment\b|\bdocument\.write(?:ln)?\s*\(|javascript\s*:",
    re.I,
)
HTML_INLINE_EVENT_RE = re.compile(r"<[^>]+\s+on[a-z]+\s*=", re.I)
EXTERNAL_CDN_RE = re.compile(
    r"""(?:src|href|url)\s*[=(]\s*["']?https?://(?!127\.0\.0\.1|localhost)|@import\s+["']https?://""",
    re.I,
)
SHA256_LOCK_RE = re.compile(r"--hash=sha256:[0-9a-f]{64}\b")


class WebI18nFossAndDesktopHardeningTests(unittest.TestCase):
    def test_locale_key_parity_and_non_empty_translations(self) -> None:
        en_path = WEB_DIR / "locales" / "en.json"
        zh_path = WEB_DIR / "locales" / "zh-CN.json"
        self.assertTrue(en_path.is_file(), "Missing web/locales/en.json")
        self.assertTrue(zh_path.is_file(), "Missing web/locales/zh-CN.json")

        en = json.loads(en_path.read_text(encoding="utf-8"))
        zh = json.loads(zh_path.read_text(encoding="utf-8"))
        self.assertIsInstance(en, dict)
        self.assertIsInstance(zh, dict)
        self.assertEqual(set(en.keys()), set(zh.keys()), "en.json and zh-CN.json keys must match 100%")
        self.assertGreaterEqual(len(en), 150, "Expected comprehensive core UI i18n coverage")

        cjk_re = re.compile(r"[\u4e00-\u9fff]")
        for key, val in en.items():
            self.assertIsInstance(val, str, f"en[{key}] must be string")
            self.assertTrue(val.strip(), f"en[{key}] must be non-empty")
            if key not in {"top.lang_toggle_label", "top.lang_toggle_title"}:
                self.assertIsNone(cjk_re.search(val), f"Unexpected CJK characters in en.json[{key}]: {val}")
        for key, val in zh.items():
            self.assertIsInstance(val, str, f"zh-CN[{key}] must be string")
            self.assertTrue(val.strip(), f"zh-CN[{key}] must be non-empty")

    def test_index_html_i18n_coverage_about_dialog_and_providers_drawer(self) -> None:
        html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        en = json.loads((WEB_DIR / "locales" / "en.json").read_text(encoding="utf-8"))
        zh = json.loads((WEB_DIR / "locales" / "zh-CN.json").read_text(encoding="utf-8"))

        # Script ordering: /i18n.js loads before /app.js
        i18n_pos = html.find('<script src="/i18n.js" defer></script>')
        app_pos = html.find('<script src="/app.js" defer></script>')
        self.assertGreater(i18n_pos, 0, "web/index.html must load /i18n.js with defer")
        self.assertLess(i18n_pos, app_pos, "/i18n.js must be loaded before /app.js")

        # Every data-i18n* key referenced in web/index.html must exist in both en & zh-CN
        referenced_keys = set(
            re.findall(r'data-i18n(?:-(?:placeholder|title|aria-label))?="([^"]+)"', html)
        )
        self.assertGreaterEqual(len(referenced_keys), 80)
        missing_en = sorted(referenced_keys - set(en.keys()))
        missing_zh = sorted(referenced_keys - set(zh.keys()))
        self.assertEqual(missing_en, [], f"Missing keys in en.json: {missing_en}")
        self.assertEqual(missing_zh, [], f"Missing keys in zh-CN.json: {missing_zh}")

        # Required UI controls: language toggles, AGPL About dialog, Clean Mode switch, collapsed providers drawer
        for token in (
            'id="lang-toggle"',
            'id="login-lang-toggle"',
            'id="about-license-dialog"',
            'id="about-license-trigger"',
            'id="appearance-clean-mode-toggle"',
            'id="gw-providers-drawer"',
            'id="gw-providers-verify-btn"',
            'id="gw-providers-clean-btn"',
            'id="gw-revocation-banner"',
        ):
            self.assertIn(token, html, f"Missing required element in web/index.html: {token}")

        # Providers drawer MUST be collapsed by default (no `open` attribute)
        drawer_tag = re.search(r"<details\b[^>]*id=\"gw-providers-drawer\"[^>]*>", html)
        self.assertIsNotNone(drawer_tag)
        self.assertNotRegex(drawer_tag.group(0), r"\bopen\b", "#gw-providers-drawer must default to collapsed")

        # No inline script bodies allowed in index.html
        for m in re.finditer(r"<script\b([^>]*)>([\s\S]*?)</script>", html, re.I):
            self.assertIn("src=", m.group(1), "Inline <script> tag forbidden by Strict-CSP")
            self.assertEqual(m.group(2).strip(), "", "Script tag with src must have empty body")

    def test_strict_csp_zero_violations_zero_forbidden_artist_and_js_syntax(self) -> None:
        forbidden_artist = "mai " + "yone" + "yama"
        for path in sorted(WEB_DIR.rglob("*")):
            if not path.is_file():
                continue
            suffix = path.suffix.lower()
            if suffix in {".html", ".js", ".css", ".json", ".svg"}:
                raw = path.read_text(encoding="utf-8")
                self.assertNotIn(forbidden_artist, raw.lower(), f"Forbidden artist reference in {path.relative_to(REPO_ROOT)}")
            if suffix == ".js" and shutil.which("node"):
                chk = subprocess.run(["node", "--check", str(path)], capture_output=True, text=True, check=False)
                self.assertEqual(chk.returncode, 0, f"node --check failed on {path.name}: {chk.stderr}")

        for rel in ("index.html", "i18n.js", "gateway.js", "saber-stage.js", "native-bridge.js", "app.js", "v36-roster-bar.js", "desktop-prefs-ui.js", "dynamic-island.js", "roundtable.js", "style.css", "community.js", "community.css"):
            raw = (WEB_DIR / rel).read_text(encoding="utf-8")
            self.assertIsNone(CSP_HAZARD_RE.search(raw), f"Strict-CSP hazard in web/{rel}")
            self.assertIsNone(EXTERNAL_CDN_RE.search(raw), f"External CDN URL in web/{rel}")
            if rel.endswith(".html"):
                self.assertIsNone(HTML_INLINE_EVENT_RE.search(raw), f"Inline on* handler in web/{rel}")

        css_raw = (WEB_DIR / "style.css").read_text(encoding="utf-8")
        self.assertIn("@media (max-width: 640px)", css_raw)
        self.assertIn(".dynamic-island:not(:has(.di-surface[data-di-mode=\"expanded\"]))", css_raw)
        self.assertIn(".top-action-pill:not(.lang-toggle-btn)", css_raw)

    def test_node_vm_i18n_gateway_providers_clean_mode_revocation_and_foss_stage(self) -> None:
        if not shutil.which("node"):
            self.skipTest("Node unavailable")

        script = r"""
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const webDir = process.argv[1];
const enCatalog = JSON.parse(fs.readFileSync(path.join(webDir, 'locales', 'en.json'), 'utf8'));
const zhCatalog = JSON.parse(fs.readFileSync(path.join(webDir, 'locales', 'zh-CN.json'), 'utf8'));

class FakeClassList {
  constructor(owner) { this.owner = owner; this.set = new Set(); }
  add(...names) { for (const n of names) if (n) this.set.add(n); this._sync(); }
  remove(...names) { for (const n of names) this.set.delete(n); this._sync(); }
  toggle(name, force) {
    const on = force === undefined ? !this.set.has(name) : Boolean(force);
    if (on) this.set.add(name); else this.set.delete(name);
    this._sync();
    return on;
  }
  contains(name) { return this.set.has(name); }
  _sync() { this.owner._className = [...this.set].join(' '); }
}

class Elem {
  constructor(tag, id = '') {
    this.tagName = String(tag || 'DIV').toUpperCase();
    this.id = id;
    this.children = [];
    this.parentNode = null;
    this.attributes = new Map();
    this.listeners = new Map();
    this.dataset = {};
    this._text = '';
    this._className = '';
    this.classList = new FakeClassList(this);
    this.hidden = false;
    this.disabled = false;
    this.open = false;
    this.type = '';
    this.value = '';
    if (id) this.attributes.set('id', id);
  }
  get className() { return this._className; }
  set className(v) {
    this._className = String(v || '');
    this.classList.set = new Set(this._className.split(/\s+/).filter(Boolean));
  }
  get textContent() { return this._text + this.children.map(c => c.textContent).join(''); }
  set textContent(v) { this._text = String(v ?? ''); this.children = []; }
  get childElementCount() { return this.children.length; }
  append(...nodes) {
    for (const n of nodes) {
      if (!n) continue;
      n.parentNode = this;
      this.children.push(n);
    }
  }
  replaceChildren(...nodes) { this.children = []; this._text = ''; this.append(...nodes); }
  remove() {
    if (!this.parentNode) return;
    const idx = this.parentNode.children.indexOf(this);
    if (idx >= 0) this.parentNode.children.splice(idx, 1);
    this.parentNode = null;
  }
  setAttribute(k, v) {
    const val = String(v);
    this.attributes.set(k, val);
    if (k === 'id') this.id = val;
    if (k === 'class') this.className = val;
  }
  getAttribute(k) { return this.attributes.has(k) ? this.attributes.get(k) : null; }
  removeAttribute(k) { this.attributes.delete(k); }
  addEventListener(ev, fn) {
    if (!this.listeners.has(ev)) this.listeners.set(ev, []);
    this.listeners.get(ev).push(fn);
  }
  click() {
    for (const fn of (this.listeners.get('click') || [])) fn({target: this, preventDefault() {}});
  }
  showModal() { this.open = true; }
  close() { this.open = false; }
  findAll(pred, out = []) {
    if (pred(this)) out.push(this);
    for (const c of this.children) c.findAll(pred, out);
    return out;
  }
  querySelectorAll(sel) {
    if (sel === '[data-i18n]') return this.findAll(n => n.attributes.has('data-i18n'));
    if (sel === '[data-i18n-placeholder]') return this.findAll(n => n.attributes.has('data-i18n-placeholder'));
    if (sel === '[data-i18n-title]') return this.findAll(n => n.attributes.has('data-i18n-title'));
    if (sel === '[data-i18n-aria-label]') return this.findAll(n => n.attributes.has('data-i18n-aria-label'));
    if (sel === '[data-locale-btn]') return this.findAll(n => Boolean(n.dataset.localeBtn));
    if (sel === 'a[data-about-link]') return this.findAll(n => n.tagName === 'A' && n.attributes.has('data-about-link'));
    if (sel === 'button[data-tab]') return this.findAll(n => n.tagName === 'BUTTON' && Boolean(n.dataset.tab));
    if (sel === 'button[data-filter]') return this.findAll(n => n.tagName === 'BUTTON' && Boolean(n.dataset.filter));
    return [];
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
}

const rootDoc = new Elem('HTML');
const byId = new Map();
function reg(tag, id, attrs = {}) {
  const el = new Elem(tag, id);
  for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, v);
  if (id) byId.set(id, el);
  rootDoc.append(el);
  return el;
}

const titleEl = reg('H1', 'gw-title', {'data-i18n': 'gateway.title'});
titleEl.textContent = '模型网关';
const inputEl = reg('INPUT', 'token', {'data-i18n-placeholder': 'login.token_placeholder', placeholder: '输入口令'});
const langBtn = reg('BUTTON', 'lang-toggle');
const aboutDlg = reg('DIALOG', 'about-license-dialog');
const aboutRepoLink = new Elem('A');
aboutRepoLink.setAttribute('data-about-link', 'repo');
aboutDlg.append(aboutRepoLink);
reg('BUTTON', 'appearance-clean-mode-toggle');
reg('P', 'appearance-clean-mode-note');
reg('DETAILS', 'gw-providers-drawer');
reg('SPAN', 'gw-providers-badge');
reg('BUTTON', 'gw-providers-verify-btn');
reg('BUTTON', 'gw-providers-clean-btn');
reg('DIV', 'gw-revocation-banner');
reg('DIV', 'gw-clean-mode-banner');
reg('DIV', 'gw-providers-list');
reg('MAIN', 'gateway-view');

const storage = new Map();
const winListeners = new Map();
let apiProvidersPayload = {
  hide_sponsors: false,
  clean_mode_env: false,
  catalog_version: '2026-12',
  generated_at: '2026-12-16T00:00:00Z',
  providers: [
    {
      id: 'openai-direct',
      name: 'OpenAI Direct',
      tier: 'class_a',
      sponsored: false,
      affiliate_url: null,
      direct_url: 'https://platform.openai.com',
      base_url: 'https://api.openai.com/v1',
      api_format: 'openai_responses',
      env_var: 'OPENAI_API_KEY',
      disclosure_en: 'Official direct template (no affiliate).',
      disclosure_zh: '官方直连模板（无返佣）。',
      zdr_note_en: '',
      zdr_note_zh: '',
      recommended_privacy_mode: '',
      expires_at: null,
      expired: false,
      revoked: false,
      revoke_reason: null,
    },
    {
      id: 'partner-active',
      name: 'OpenRouter Partner',
      tier: 'class_b',
      sponsored: true,
      affiliate_url: 'https://openrouter.ai/?ref=relaydesk',
      direct_url: 'https://openrouter.ai',
      base_url: 'https://openrouter.ai/api/v1',
      api_format: 'openai_chat',
      env_var: 'OPENROUTER_API_KEY',
      disclosure_en: 'Ecosystem Partner (Sponsored / Affiliate).',
      disclosure_zh: '生态合作伙伴（赞助 / 返佣披露）。',
      zdr_note_en: 'Third-party router: review ZDR policy.',
      zdr_note_zh: '第三方聚合商：请核查 ZDR 隐私条款。',
      recommended_privacy_mode: 'redact',
      expires_at: '2027-03-01',
      expired: false,
      revoked: false,
      revoke_reason: null,
    },
    {
      id: 'partner-expired',
      name: 'Expired Partner',
      tier: 'class_b',
      sponsored: true,
      affiliate_url: 'https://openrouter.ai/?ref=expired',
      direct_url: 'https://openrouter.ai',
      base_url: 'https://openrouter.ai/api/v1',
      api_format: 'openai_chat',
      env_var: 'EXPIRED_KEY',
      disclosure_en: 'Expired snapshot entry.',
      disclosure_zh: '过期快照条目。',
      zdr_note_en: '',
      zdr_note_zh: '',
      recommended_privacy_mode: 'block',
      expires_at: '2026-01-01',
      expired: true,
      revoked: false,
      revoke_reason: null,
    },
    {
      id: 'partner-revoked',
      name: 'Revoked Partner',
      tier: 'class_b',
      sponsored: true,
      affiliate_url: 'https://openrouter.ai/?ref=revoked',
      direct_url: 'https://openrouter.ai',
      base_url: 'https://openrouter.ai/api/v1',
      api_format: 'openai_chat',
      env_var: 'REVOKED_KEY',
      disclosure_en: 'Revoked partner.',
      disclosure_zh: '已吊销合作伙伴。',
      zdr_note_en: '',
      zdr_note_zh: '',
      recommended_privacy_mode: 'block',
      expires_at: '2027-03-01',
      expired: false,
      revoked: true,
      revoke_reason: 'Domain ownership changed',
    },
  ],
  revocation_status: { verified: false, seq: null, checked_at: null, expires_at: null, error: null },
};

let verifyMode = 'offline_fail';
const ctx = {
  document: {
    readyState: 'complete',
    title: '',
    documentElement: rootDoc,
    getElementById: id => byId.get(id) || null,
    createElement: tag => new Elem(tag),
    querySelectorAll: sel => rootDoc.querySelectorAll(sel),
    querySelector: sel => rootDoc.querySelector(sel),
    addEventListener() {},
  },
  navigator: { language: 'en-US', languages: ['en-US'] },
  localStorage: {
    getItem: k => (storage.has(k) ? storage.get(k) : null),
    setItem: (k, v) => storage.set(k, String(v)),
  },
  fetch: async url => {
    if (url === '/locales/en.json') return { ok: true, json: async () => enCatalog };
    if (url === '/locales/zh-CN.json') return { ok: true, json: async () => zhCatalog };
    return { ok: false, json: async () => ({}) };
  },
  api: async (route, body) => {
    if (route === '/gateway/status') return { configured: true, running: false, port: 8771, routes: {} };
    if (route === '/gateway/usage') return { summary: {}, recent: [] };
    if (route === '/gateway/snippets') return {};
    if (route === '/gateway/providers') return JSON.parse(JSON.stringify(apiProvidersPayload));
    if (route === '/gateway/prefs') {
      apiProvidersPayload.hide_sponsors = Boolean(body?.hide_sponsors);
      return { hide_sponsors: apiProvidersPayload.hide_sponsors, clean_mode_env: apiProvidersPayload.clean_mode_env };
    }
    if (route === '/gateway/providers/verify') {
      if (verifyMode === 'offline_fail') {
        apiProvidersPayload.revocation_status = {
          verified: false, seq: null, checked_at: null, expires_at: null, error: 'Network timeout',
        };
        return JSON.parse(JSON.stringify(apiProvidersPayload));
      }
      apiProvidersPayload.revocation_status = {
        verified: true, seq: 7, checked_at: '2026-12-16T03:00:00Z', expires_at: '2027-01-10T00:00:00Z', error: null,
      };
      return JSON.parse(JSON.stringify(apiProvidersPayload));
    }
    return {};
  },
  notice() {},
  statusLine() {},
  CustomEvent: class { constructor(type, init = {}) { this.type = type; this.detail = init.detail; } },
  addEventListener(type, fn) {
    if (!winListeners.has(type)) winListeners.set(type, []);
    winListeners.get(type).push(fn);
  },
  dispatchEvent(ev) {
    for (const fn of (winListeners.get(ev.type) || [])) fn(ev);
  },
  setInterval: () => 0,
  clearInterval() {},
  setTimeout: () => 0,
  clearTimeout() {},
  URL, URLSearchParams, Intl, console, Object, Array, String, Number, Boolean, Math, Set, Map, Promise, Date, JSON, RegExp, Error,
};
ctx.window = ctx;
ctx.globalThis = ctx;

vm.createContext(ctx);
vm.runInContext(fs.readFileSync(path.join(webDir, 'i18n.js'), 'utf8'), ctx);
vm.runInContext(fs.readFileSync(path.join(webDir, 'gateway.js'), 'utf8'), ctx);

async function run() {
  await ctx.avalonI18n.setLocale('en', true);
  const enTitle = titleEl.textContent;
  const enPlaceholder = inputEl.getAttribute('placeholder');
  ctx.avalonI18n.openAboutDialog();
  if (aboutRepoLink.getAttribute('href')) throw new Error('unexpected default repository');
  ctx.avalonI18n.closeAboutDialog();
  ctx.avalonI18n.setCommunityRepo('example/avalon-preview');
  ctx.avalonI18n.openAboutDialog();
  const aboutHref = aboutRepoLink.getAttribute('href');

  await ctx.avalonGateway.refresh(0);
  const listEl = byId.get('gw-providers-list');
  const cardsBefore = listEl.findAll(n => n.tagName === 'ARTICLE');
  const activeCard = cardsBefore.find(c => c.dataset.providerId === 'partner-active');
  const expiredCard = cardsBefore.find(c => c.dataset.providerId === 'partner-expired');
  const revokedCard = cardsBefore.find(c => c.dataset.providerId === 'partner-revoked');

  const activeLinks = activeCard.findAll(n => n.tagName === 'A');
  const expiredAffLinks = expiredCard.findAll(n => n.tagName === 'A' && (n.getAttribute('rel') || '').includes('sponsored'));
  const expiredCopyBtn = expiredCard.findAll(n => n.tagName === 'BUTTON')[0];
  const revokedAffLinks = revokedCard.findAll(n => n.tagName === 'A' && (n.getAttribute('rel') || '').includes('sponsored'));
  const revokedCopyBtn = revokedCard.findAll(n => n.tagName === 'BUTTON')[0];

  // Offline verify MUST show danger (NOT verified!)
  verifyMode = 'offline_fail';
  await ctx.avalonGateway.verifyRevocations();
  const revBannerFailClass = byId.get('gw-revocation-banner').className;
  const revBannerFailText = byId.get('gw-revocation-banner').textContent;

  // Online verified Ed25519 shows seq #7
  verifyMode = 'ok';
  await ctx.avalonGateway.verifyRevocations();
  const revBannerOkClass = byId.get('gw-revocation-banner').className;
  const revBannerOkText = byId.get('gw-revocation-banner').textContent;

  // Clean Mode hides ALL sponsored cards
  await ctx.avalonGateway.setHideSponsors(true);
  const cardsInCleanMode = listEl.findAll(n => n.tagName === 'ARTICLE').map(c => c.dataset.providerId);

  // Switch back to zh-CN
  await ctx.avalonI18n.setLocale('zh-CN', true);
  const zhTitle = titleEl.textContent;

  console.log(JSON.stringify({
    enTitle,
    enPlaceholder,
    zhTitle,
    aboutOpen: aboutDlg.open,
    aboutHref,
    activeDirectRel: activeLinks.find(a => a.className.includes('is-direct'))?.getAttribute('rel'),
    activeAffRel: activeLinks.find(a => a.className.includes('is-affiliate'))?.getAttribute('rel'),
    activeHasPrivacyRedact: activeCard.textContent.includes('privacy_guard (mode: redact)'),
    expiredAffCount: expiredAffLinks.length,
    expiredCopyDisabled: expiredCopyBtn.disabled,
    revokedAffCount: revokedAffLinks.length,
    revokedCopyDisabled: revokedCopyBtn.disabled,
    revBannerFailClass,
    revBannerFailText,
    revBannerOkClass,
    revBannerOkText,
    cardsInCleanMode,
    savedLocale: storage.get('avalon.locale'),
  }));
}
run().catch(err => { console.error(err); process.exit(1); });
"""
        proc = subprocess.run(
            ["node", "-e", script, str(WEB_DIR)],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"Node VM failed:\n{proc.stdout}\n{proc.stderr}")
        out = json.loads(proc.stdout)
        self.assertEqual(out["enTitle"], "Model Gateway")
        self.assertEqual(out["enPlaceholder"], "Enter workspace personal token")
        self.assertEqual(out["zhTitle"], "模型网关")
        self.assertTrue(out["aboutOpen"])
        self.assertEqual(out["aboutHref"], "https://github.com/example/avalon-preview")
        self.assertEqual(out["activeDirectRel"], "noopener noreferrer")
        self.assertEqual(out["activeAffRel"], "noopener noreferrer sponsored")
        self.assertTrue(out["activeHasPrivacyRedact"])
        self.assertEqual(out["expiredAffCount"], 0)
        self.assertTrue(out["expiredCopyDisabled"])
        self.assertEqual(out["revokedAffCount"], 0)
        self.assertTrue(out["revokedCopyDisabled"])
        self.assertIn("is-danger", out["revBannerFailClass"])
        self.assertIn("NOT treated as safe", out["revBannerFailText"])
        self.assertIn("is-verified", out["revBannerOkClass"])
        self.assertIn("#7", out["revBannerOkText"])
        self.assertEqual(out["cardsInCleanMode"], ["openai-direct"])
        self.assertEqual(out["savedLocale"], "zh-CN")

    def test_isolated_python_entry_blocks_cwd_and_pythonpath_hijack(self) -> None:
        entry = DESKTOP_DIR / "relay_service_entry.py"
        self.assertTrue(entry.is_file(), "Missing desktop/relay_service_entry.py")

        with tempfile.TemporaryDirectory(prefix="avalon-iso-entry-") as tmp:
            decoy_dir = Path(tmp)
            (decoy_dir / "desk.py").write_text("raise RuntimeError('HIJACKED CWD desk.py')\n", encoding="utf-8")
            env = dict(os.environ)
            env["PYTHONPATH"] = str(decoy_dir)
            proc = subprocess.run(
                [sys.executable, "-I", str(entry), "--check-import"],
                cwd=decoy_dir,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, f"Isolated entry failed: {proc.stdout}\n{proc.stderr}")
            self.assertIn("OK repo_root=", proc.stdout)
            self.assertIn(str((REPO_ROOT / "desk" / "__init__.py").resolve()), proc.stdout)

    def test_tauri_hardening_capabilities_rust_allowlist_and_isolated_launch(self) -> None:
        conf = json.loads((TAURI_DIR / "tauri.conf.json").read_text(encoding="utf-8"))
        self.assertEqual(conf["identifier"], "io.relaydesk.desktop")
        resources = conf["bundle"]["resources"]
        for src_rel, dst_rel in (
            ("../../LICENSE", "LICENSE"),
            ("../../TRADEMARKS.md", "TRADEMARKS.md"),
            ("../../NOTICE", "NOTICE"),
            ("../../desktop/relay_service_entry.py", "desktop/relay_service_entry.py"),
            ("../../requirements-binding.lock", "requirements-binding.lock"),
        ):
            self.assertEqual(resources.get(src_rel), dst_rel, f"Missing bundle resource {src_rel}")
            self.assertTrue((TAURI_DIR / src_rel).resolve().is_file(), f"Resource missing on disk: {src_rel}")

        cap = json.loads((TAURI_DIR / "capabilities" / "default.json").read_text(encoding="utf-8"))
        urls = cap["remote"]["urls"]
        self.assertEqual(set(urls), {"http://127.0.0.1:8765/*", "http://localhost:8765/*"})
        self.assertNotIn("http://127.0.0.1:8771/*", urls)
        self.assertNotIn("http://127.0.0.1:8768/*", urls)
        self.assertIn("allow-open-external-url", cap["permissions"])

        lib_rs = (TAURI_DIR / "src" / "lib.rs").read_text(encoding="utf-8")
        relay_rs = (TAURI_DIR / "src" / "relay.rs").read_text(encoding="utf-8")
        build_rs = (TAURI_DIR / "build.rs").read_text(encoding="utf-8")

        for name, src in (("lib.rs", lib_rs), ("relay.rs", relay_rs), ("build.rs", build_rs)):
            self.assertEqual(_check_balanced_delimiters(src), (0, 0, 0), f"Unbalanced delimiters in {name}")

        for tok in (
            "fn open_external_url(",
            "fn validate_external_https_url(",
            "Url::parse(",
            'parsed.scheme() != "https"',
            "ALLOWED_EXTERNAL_HOSTS",
        ):
            self.assertIn(tok, lib_rs, f"Missing external URL guardrail token in lib.rs: {tok}")
        self.assertIn('"open_external_url"', build_rs)

        for tok in (
            '"-I"',
            "relay_service_entry.py",
            '.env_remove("PYTHONPATH")',
            '.env_remove("PYTHONSTARTUP")',
            '.env_remove("PYTHONINSPECT")',
            '.env_remove("PYTHONHOME")',
        ):
            self.assertIn(tok, relay_rs, f"Missing isolated launch token in relay.rs: {tok}")

    def test_lockfiles_have_real_sha256_hashes_and_portable_bundle_enforces_hashes(self) -> None:
        for lock_name in ("requirements-binding.lock", "requirements-saber.lock", "requirements-release.lock"):
            path = REPO_ROOT / lock_name
            self.assertTrue(path.is_file(), f"Missing {lock_name}")
            text = path.read_text(encoding="utf-8")
            hashes = SHA256_LOCK_RE.findall(text)
            self.assertGreaterEqual(len(hashes), 4, f"Expected real SHA-256 hashes in {lock_name}")
            self.assertNotIn("0000000000000000", text)
            self.assertNotIn("placeholder", text.lower())

        with tempfile.TemporaryDirectory(prefix="avalon-lock-bundle-") as tmp:
            out_zip = Path(tmp) / "Avalon-Windows-Portable-v3.5.0.zip"
            meta = windows_avalon_bundle.build_portable_bundle(out_zip, root=REPO_ROOT, default_form="traveler")
            self.assertTrue(meta["ok"])
            check = windows_avalon_bundle.verify_bundle_zip(out_zip)
            self.assertTrue(check["ok"], check["issues"])
            with zipfile.ZipFile(out_zip, "r") as zf:
                names = set(zf.namelist())
                for req in (
                    "requirements-binding.lock",
                    "requirements-saber.lock",
                    "desktop/relay_service_entry.py",
                    "LICENSE",
                    "TRADEMARKS.md",
                    "NOTICE",
                ):
                    self.assertIn(req, names, f"Portable bundle missing {req}")
                ps1 = zf.read("Install-Avalon.ps1").decode("utf-8-sig")
                self.assertIn("--require-hashes --only-binary=:all:", ps1)
                self.assertIn("requirements-binding.lock", ps1)
                self.assertIn("requirements-saber.lock", ps1)
                self.assertIn("relay_service_entry.py", ps1)

    def test_pure_foss_mode_saber_stage_graceful_fallback_zero_broken_imgs(self) -> None:
        if not shutil.which("node"):
            self.skipTest("Node unavailable")

        script = r"""
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const webDir = process.argv[1];
const createdImgs = [];
const idMap = new Map();

function makeEl(tag, id = '') {
  const el = {
    tagName: String(tag || 'DIV').toUpperCase(),
    id,
    className: '',
    textContent: '',
    hidden: false,
    children: [],
    dataset: {},
    attributes: {},
    classList: {
      set: new Set(),
      add(c) { this.set.add(c); },
      remove(c) { this.set.delete(c); },
      toggle(c, f) { if (f === false) this.set.delete(c); else this.set.add(c); },
      contains(c) { return this.set.has(c); },
    },
    setAttribute(k, v) { this.attributes[k] = String(v); },
    getAttribute(k) { return this.attributes[k] ?? null; },
    addEventListener() {},
    removeEventListener() {},
    append(...nodes) { for (const n of nodes) if (n) { n.parentNode = this; this.children.push(n); } },
    replaceChildren(...nodes) { this.children = []; this.append(...nodes); },
    insertBefore(n) { this.children.unshift(n); return n; },
    querySelector: () => null,
    querySelectorAll: () => [],
    remove() {},
    getContext: () => null,
    parentElement: null,
  };
  if (id) idMap.set(id, el);
  return el;
}

const docEl = makeEl('html');
docEl.dataset.fossMode = '1';
docEl.dataset.stageCurtain = 'hero';
const world = makeEl('div', 'sanctuary-world');
const shader = makeEl('canvas', 'sanctuary-shader-bg');
const sky = makeEl('canvas', 'sanctuary-global-sky');
world.append(shader, sky);

const ctx = {
  document: {
    readyState: 'complete',
    hidden: false,
    documentElement: docEl,
    getElementById: id => idMap.get(id) || null,
    createElement: tag => {
      const el = makeEl(tag);
      if (String(tag).toLowerCase() === 'img') createdImgs.push(el);
      return el;
    },
    createElementNS: (_ns, tag) => makeEl(tag),
    querySelector: () => null,
    querySelectorAll: () => [],
    addEventListener() {},
  },
  AvalonAssetManifest: {
    isLoaded: () => true,
    getManifest: () => ({ foss_mode: true, scene_assets: [] }),
    isAvailable: () => false,
    isBlocked: () => true,
    ready: () => Promise.resolve(),
    inferFormKey: (_u, fb) => fb || 'knight',
    getFormSymbolId: () => 'icon-preset-knight',
  },
  Image: class { constructor() { createdImgs.push({ tagName: 'IMAGE' }); } },
  URL,
  performance: { now: () => 1000 },
  localStorage: { getItem: () => null, setItem() {} },
  matchMedia: () => ({ matches: true, addEventListener() {} }),
  ResizeObserver: class { observe() {} disconnect() {} },
  requestAnimationFrame: () => 0,
  cancelAnimationFrame() {},
  setTimeout: () => 0,
  clearTimeout() {},
  addEventListener() {},
  removeEventListener() {},
  dispatchEvent() {},
  console, Object, Array, String, Number, Boolean, Math, Set, Map, Promise, Date, JSON,
};
ctx.window = ctx;
ctx.globalThis = ctx;
ctx.location = { href: 'http://127.0.0.1:8765/' };
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(path.join(webDir, 'saber-stage.js'), 'utf8'), ctx);
ctx.avalonSanctuary.setScene('knight');
console.log(JSON.stringify({
  createdImgCount: createdImgs.length,
  fallbackMode: docEl.dataset.sanctuaryFallback || '',
}));
"""
        proc = subprocess.run(
            ["node", "-e", script, str(WEB_DIR)],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"Node VM FOSS test failed:\n{proc.stdout}\n{proc.stderr}")
        out = json.loads(proc.stdout)
        self.assertEqual(out["createdImgCount"], 0, "Pure FOSS mode must not spawn broken WebP <img> elements")
        self.assertEqual(out["fallbackMode"], "procedural")

    def test_live_relay_serves_i18n_locales_and_gateway_provider_contract(self) -> None:
        with ExitStack() as stack:
            tmp = stack.enter_context(tempfile.TemporaryDirectory(prefix="avalon-i18n-http-"))
            state = Path(tmp) / ".relay"
            admin.init(state, include_saber=False)
            owner_token = (state / "tokens" / "owner").read_text(encoding="utf-8").strip()
            relay = stack.enter_context(Relay(("127.0.0.1", 0), state))
            t = threading.Thread(target=relay.serve_forever, daemon=True)
            t.start()
            stack.callback(t.join)
            stack.callback(relay.shutdown)

            conn = http.client.HTTPConnection("127.0.0.1", relay.server_port, timeout=5)
            stack.callback(conn.close)

            for route, expected_ct in (
                ("/", "text/html"),
                ("/i18n.js", "application/javascript"),
                ("/locales/en.json", "application/json"),
                ("/locales/zh-CN.json", "application/json"),
            ):
                conn.request("GET", route)
                res = conn.getresponse()
                body = res.read()
                self.assertEqual(res.status, 200, f"GET {route} failed: {res.status}")
                self.assertIn(expected_ct, (res.getheader("Content-Type") or "").lower())
                self.assertIn("default-src 'self'", res.getheader("Content-Security-Policy") or "")
                if route.endswith(".json"):
                    parsed = json.loads(body.decode("utf-8"))
                    self.assertIn("gateway.title", parsed)

            # Verify cross-module gateway provider contract endpoints
            headers = {"Authorization": f"Bearer {owner_token}", "Accept": "application/json"}
            conn.request("GET", "/api/gateway/providers", headers=headers)
            res = conn.getresponse()
            prov = json.loads(res.read().decode("utf-8"))
            self.assertEqual(res.status, 200, f"GET /api/gateway/providers failed: {prov}")
            for field in ("hide_sponsors", "clean_mode_env", "catalog_version", "providers", "revocation_status"):
                self.assertIn(field, prov)

            conn.request(
                "POST",
                "/api/gateway/prefs",
                body=json.dumps({"hide_sponsors": True}).encode("utf-8"),
                headers={**headers, "Content-Type": "application/json"},
            )
            res = conn.getresponse()
            prefs = json.loads(res.read().decode("utf-8"))
            self.assertEqual(res.status, 200, f"POST /api/gateway/prefs failed: {prefs}")
            self.assertTrue(prefs.get("hide_sponsors"))


if __name__ == "__main__":
    unittest.main()
