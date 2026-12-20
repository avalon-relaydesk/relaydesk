"""Exercise the actual browser module offline, with a private in-memory DOM and storage."""
from pathlib import Path
import shutil
import subprocess
import unittest


WEB = Path(__file__).resolve().parents[1] / "web"
NODE = shutil.which("node")
DOM = r"""
const assert = require('node:assert/strict');
let observe, focus;
class Element {
  constructor(tag, cls = '', id = '', text = '') {
    Object.assign(this, {tag, className: cls, id, textContent: text, children: [], dataset: {},
      attrs: {}, events: {}, parentElement: null});
    this.classList = {contains: key => this.className.split(' ').includes(key)};
  }
  get isConnected() { return body.contains(this); }
  get firstElementChild() { return this.children[0]; }
  get nextElementSibling() { const a = this.parentElement.children; return a[a.indexOf(this) + 1]; }
  contains(node) { return this === node || this.children.some(c => c.contains(node)); }
  remove() {
    const p = this.parentElement;
    if (p) p.children.splice(p.children.indexOf(this), 1);
    this.parentElement = null;
  }
  insertBefore(node, cursor) {
    node.remove();
    this.children.splice(cursor ? this.children.indexOf(cursor) : this.children.length, 0, node);
    node.parentElement = this;
  }
  append(...nodes) { for (const n of nodes) this.insertBefore(n); }
  prepend(node) { this.insertBefore(node, this.firstElementChild); }
  replaceChildren(...nodes) { for (const c of [...this.children]) c.remove(); this.append(...nodes); }
  all() { return this.children.flatMap(c => [c, ...c.all()]); }
  querySelectorAll(sel) {
    if (sel.startsWith('[data-step=')) return this.all().filter(c => sel === '[data-step="' + c.dataset.step + '"]');
    const [tag, cls] = sel.split('.');
    return this.all().filter(c => (!tag || c.tag === tag || (tag === 'button:enabled' && c.tag === 'button' && !c.disabled))
      && (!cls || c.classList.contains(cls)));
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0]; }
  closest(sel) {
    for (let c = this; c; c = c.parentElement) {
      if ((sel.includes('[hidden]') && c.hidden) || (sel.includes(':disabled') && c.disabled)
          || (sel.includes('[inert]') && c.inert)) return c;
    }
  }
  setAttribute(k, v) { this.attrs[k] = v; }
  getAttribute(k) { return this.attrs[k] ?? null; }
  removeAttribute(k) { delete this.attrs[k]; }
  addEventListener(k, fn) { this.events[k] = fn; }
  click() { if (!this.disabled) this.events.click?.(); }
  check() { this.checked = !this.checked; this.events.change(); }
  focus() { focus = this; }
  showModal() { this.open = true; }
  close() { this.open = false; this.events.close(); }
}
const storage = new Map();
let deny = false;
global.window = {localStorage: {
  getItem: k => storage.get(k) ?? null,
  setItem(k, v) { if (deny) throw Error('quota'); storage.set(k, v); },
  removeItem(k) { storage.delete(k); }
}, addEventListener(k, fn) { this[k] = fn; }};
global.MutationObserver = class {constructor(fn) { observe = fn; } observe() {}};
const body = new Element('body'), nav = new Element('nav', 'work-nav');
body.append(nav);
global.document = {body, createElement: t => new Element(t), querySelector: s => body.querySelector(s)};
function group(id) {
  const root = new Element('div', 'nav-group', 'nav-group-' + id);
  root.append(new Element('span', 'nav-gl', '', id));
  nav.append(root);
  return root;
}
function destination(root, id, data = {}) {
  const source = new Element('button', 'nav-main-btn', id);
  source.dataset = data;
  source.append(new Element('span', 'nav-label', '', id || 'Example'));
  source.calls = 0;
  source.addEventListener('click', () => source.calls++);
  root.append(source);
  return source;
}
const collab = group('collab'), system = group('system'), ops = group('ops'), ext = group('extensions');
const desk = destination(collab, 'desk-nav'), discussion = destination(collab, 'discussion-nav');
const grants = destination(system, 'grants-nav'), gateway = destination(ops, 'gateway-nav');
const shortcuts = new Element('div'); ops.append(shortcuts);
const route = destination(shortcuts, '', {gatewayTab: 'groups'});
const workspace = destination(ext, 'workspace-extension-nav');
const page = destination(ext, '', {extensionPage: 'example.team-check'});
const widget = destination(ext, '', {extensionWidget: 'example.team-check'});
const one = id => body.all().find(n => n.id === id);
const byData = (key, val) => body.all().find(n => n.dataset[key] === val);
const pick = val => byData('navPin', val), pin = val => byData('navShortcut', val);
const save = () => one('nav-prefs-save').click();
const stored = 'avalon.nav.v1:owner';
require(process.argv[2]);
const prefs = window.AvalonNavPreferences;
const login = () => prefs.sync({id:'owner'});
"""


@unittest.skipUnless(NODE, "Node.js is needed for the isolated navigation UI contract")
class NavPreferencesTests(unittest.TestCase):
    def run_js(self, script):
        result = subprocess.run([NODE, "-", str(WEB / "nav-preferences.js")], input=DOM + script,
                                capture_output=True, timeout=12, encoding="utf-8")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_move_intact_groups_persist_per_account_and_restore_defaults(self):
        self.run_js("""
        system.hidden = true;
        login(); prefs.open();
        assert.equal(pick('grants-nav'), undefined);
        pick('gateway.groups').check(); pick('desk-nav').check();
        assert.equal(pick('desk-nav').parentElement.querySelector('small').textContent, '2');
        one('nav-prefs-order').click();
        const up = byData('navGroup', ops.id).querySelector('[data-step="-1"]');
        up.click();
        assert.equal(focus.dataset.step, '1');
        assert.equal(nav.firstElementChild, collab);
        save();
        assert.equal(nav.firstElementChild.id, 'nav-group-pinned');
        assert.equal(nav.children[1], ops);
        assert.equal(nav.children[2], system);
        assert.deepEqual(JSON.parse(storage.get(stored)).pins, ['gateway.groups', 'desk-nav']);
        assert.equal(route.parentElement, shortcuts);
        pin('gateway.groups').click(); route.click(); assert.equal(route.calls, 2);
        prefs.sync({id:'owner', features:{roundtable_only:true}}); prefs.open();
        assert.equal(pin('gateway.groups'), undefined); assert.equal(one('nav-preferences'), undefined);
        prefs.sync({id:'second'}); assert.equal(nav.firstElementChild, collab);
        assert.equal(pin('gateway.groups'), undefined);
        prefs.reset(); login(); assert.equal(nav.children[1], ops);
        prefs.open(); one('nav-prefs-default').click(); one('nav-preferences').close();
        assert(pin('desk-nav'));
        prefs.open(); one('nav-prefs-default').click(); save();
        assert.equal(storage.has(stored), false);
        assert.deepEqual(nav.children, [collab, system, ops, ext]);
        desk.click(); assert.equal(desk.calls, 1);
        """)

    def test_revocation_before_observer_extension_replacement_and_logout(self):
        self.run_js("""
        login(); prefs.open();
        assert.equal(body.querySelectorAll('input').length, 7);
        for (const id of ['gateway.groups', 'workspace-extension-nav', 'page.example.team-check']) pick(id).check();
        save();
        route.setAttribute('aria-pressed', 'true'); observe();
        assert.equal(pin('gateway.groups').getAttribute('aria-pressed'), 'true');
        const stale = pin('page.example.team-check');
        page.remove(); stale.click(); assert.equal(page.calls, 0);
        shortcuts.hidden = true; pin('gateway.groups').click(); assert.equal(route.calls, 0);
        workspace.disabled = true; pin(workspace.id).click(); assert.equal(workspace.calls, 0);
        observe(); assert.equal(one('nav-group-pinned'), undefined);
        const replacement = destination(ext, '', {extensionPage:'example.team-check'});
        observe(); pin('page.example.team-check').click(); assert.equal(replacement.calls, 1);
        prefs.open(); assert(pick('page.example.team-check'));
        ext.hidden = true; observe(); assert.equal(pick('page.example.team-check'), undefined);
        assert.equal(one('nav-group-pinned'), undefined);
        prefs.reset(); assert.equal(one('nav-preferences'), undefined);
        ext.hidden = false; observe(); stale.click(); prefs.open();
        assert.equal(one('nav-preferences'), undefined);
        assert.equal(replacement.calls, 1); assert.equal(widget.calls, 0);
        """)

    def test_bad_storage_pin_limit_failed_write_and_cross_window_edit(self):
        self.run_js("""
        storage.set(stored, '{broken'); login(); prefs.open();
        for (const option of body.querySelectorAll('input')) option.check();
        assert.equal(body.querySelectorAll('input').filter(c => c.checked).length, 6);
        deny = true; save(); assert(one('nav-preferences').open);
        assert.equal(storage.get(stored), '{broken'); assert.equal(one('nav-group-pinned'), undefined);
        deny = false; save(); assert.equal(JSON.parse(storage.get(stored)).pins.length, 6);
        prefs.open(); one('nav-prefs-default').click();
        const other = JSON.stringify({order:[ops.id, ops.id, '__proto__'], pins:['discussion-nav','discussion-nav','missing','<script>']});
        storage.set(stored, other); save();
        assert.equal(storage.get(stored), other);
        assert(one('nav-preferences').open); assert(pick('discussion-nav').checked);
        assert.equal(nav.children[1], ops); assert.equal(nav.children.length, 5);
        assert.equal(one('nav-group-pinned').querySelectorAll('button').length, 1);
        storage.delete(stored); window.storage({key: stored});
        assert.equal(pick('discussion-nav').checked, false);
        assert.deepEqual(nav.children, [collab, system, ops, ext]);
        """)
