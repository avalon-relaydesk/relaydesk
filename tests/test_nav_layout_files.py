"""Offline file dialogs and delayed reads against the workbench navigation code."""
import subprocess
import tempfile
import unittest

from tests import test_nav_preferences as nav


FILES = r"""
let privateMode = false, blob;
window.AvalonCatalogUI = {isPrivate: () => privateMode};
global.Blob = class { constructor(parts) { this.text = parts.join(''); } };
global.URL = {createObjectURL(file) { blob = file; return 'blob:local'; }, revokeObjectURL() {}};
global.setTimeout = fn => fn();
const downloads = [], click = Element.prototype.click;
Element.prototype.click = function() {
  if (this.tag === 'a') downloads.push({filename: this.download, data: JSON.parse(blob.text)});
  else click.call(this);
};
const pane = () => one('nav-prefs-transfer').click();
const layout = {version: 1, order: [ops.id, ext.id, collab.id, system.id], pins: ['gateway.groups','discussion-nav']};
const message = () => body.querySelector('.np-status').textContent;
const preview = () => one('nav-prefs-preview').all().map(n => n.textContent).join('|');
const load = (data, size = 256) => {
  const chooser = one('nav-prefs-file');
  chooser.files = [{size, text: () => typeof data === 'string' || data instanceof Promise ? data : JSON.stringify(data)}];
  return chooser.events.change();
};
login(); prefs.open();
"""


@unittest.skipUnless(nav.NODE, "Node.js is needed for the navigation file contract")
class NavLayoutTests(unittest.TestCase):
    def run_js(self, script):
        source = nav.DOM + FILES + "(async () => {\n" + script + "\n})().catch(e => { console.error(e); process.exitCode = 1; });"
        with tempfile.TemporaryDirectory() as temp:
            result = subprocess.run([nav.NODE, "-", str(nav.WEB / "nav-preferences.js")],
                                    cwd=temp, input=source, capture_output=True, timeout=12, encoding="utf-8")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_export_only_identifiers_then_preview_cancel_and_save(self):
        self.run_js("""
        pick('page.example.team-check').check(); pane(); one('nav-prefs-export').click();
        assert.deepEqual(downloads, [{filename:'avalon-navigation.json', data:{version:1,
          order:[collab.id,system.id,ops.id,ext.id],pins:['page.example.team-check']}}]);
        await load(layout);
        assert.match(preview(), /ops → extensions → collab → system/);
        assert.match(preview(), /Example → discussion-nav/);
        assert.match(message(), /草稿/);
        assert.equal(storage.size, 0); assert.equal(nav.firstElementChild, collab);
        one('nav-preferences').close(); prefs.open(); assert(!pick('gateway.groups').checked);
        pane(); await load(layout); save();
        assert.deepEqual(JSON.parse(storage.get(stored)), {order:layout.order,pins:layout.pins});
        assert.equal(nav.children[1], ops); assert(pin('gateway.groups'));
        """)

    def test_invalid_unknown_duplicate_or_unavailable_rejected_without_echo(self):
        self.run_js(r"""
        pane(); await load(layout);
        const original = preview(), sensitive = 'private-fixture';
        const wrong = [
          null, 'bad JSON', {...layout, actor:sensitive}, {...layout,version:'1'}, {...layout, version:2},
          {...layout, pins:null}, {...layout, pins: [2]}, {...layout, order:[]},
          {...layout,order:[ext.id,ext.id,ops.id,system.id]}, {...layout,pins:['desk-nav','desk-nav']},
          {...layout,order:['unknown',ext.id,ops.id,system.id]}, {...layout,pins:['gateway.fake']},
          {...layout,pins:['page.example.uninstalled']}, {...layout,pins:[sensitive]},
          {...layout,pins:['desk-nav','discussion-nav','grants-nav','gateway.groups','gateway-nav',
            'workspace-extension-nav','page.example.team-check']},
          '{"version":0,' + JSON.stringify(layout).slice(1),
          '{"versi\u006fn":0,' + JSON.stringify(layout).slice(1)
        ];
        for (const data of wrong) {
          await load(data); assert.match(message(), /原草稿未更改/); assert(!message().includes(sensitive));
          assert.equal(preview(), original);
        }
        await load(layout,4097); assert.match(message(), /4 KiB/);
        await load(layout,0); assert.match(message(), /4 KiB/);
        ext.hidden = true; await load({...layout,pins:['page.example.team-check']});
        assert.match(message(), /不可用/);
        assert.equal(storage.size, 0); assert.equal(preview(), original);
        """)

    def test_pending_read_cannot_overwrite_another_window_account_or_privacy(self):
        self.run_js("""
        pane();
        let done;
        const delay = () => load(new Promise(resolve => { done = () => resolve(JSON.stringify(layout)); }));
        const stale = delay();
        assert(one('nav-prefs-save').disabled);
        storage.set(stored, JSON.stringify({order:layout.order,pins:['grants-nav']}));
        window.storage({key:stored}); done(); await stale;
        assert.match(preview(), /grants-nav/); assert.match(message(), /另一窗口/);
        const prior = delay(); prefs.reset(); prefs.sync({id:'second'}); prefs.open(); pane();
        done(); await prior;
        assert.match(preview(), /不固定入口/);
        const blocked = delay(); privateMode = true; window['avalon:catalog-privacy']();
        done(); await blocked; prefs.open(); pane(); one('nav-prefs-export').click();
        assert.equal(downloads.length, 0); assert(one('nav-prefs-import').disabled);
        assert(one('nav-prefs-save').disabled); assert.equal(storage.size, 1);
        """)

    def test_missing_saved_extension_retains_its_pin_without_partial_export(self):
        self.run_js("""
        pick('page.example.team-check').check(); save(); ext.hidden = true; observe();
        prefs.open(); pane(); one('nav-prefs-export').click();
        assert.equal(downloads.length, 0); assert.match(preview(), /暂不可用/);
        assert(!preview().includes('team-check'));
        one('nav-prefs-pins').click(); pick('desk-nav').check(); save();
        assert.deepEqual(JSON.parse(storage.get(stored)).pins, ['page.example.team-check','desk-nav']);
        assert(!pin('page.example.team-check'));
        ext.hidden = false; observe(); assert(pin('page.example.team-check'));
        ext.hidden = true; observe(); prefs.open(); pane();
        one('nav-prefs-preview').querySelector('button').click();
        assert(!one('nav-prefs-export').disabled);
        assert.equal(JSON.parse(storage.get(stored)).pins.length, 2);
        save(); assert.deepEqual(JSON.parse(storage.get(stored)).pins, ['desk-nav']);
        """)
