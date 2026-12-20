"""Exercise library metadata, pagination and UI against isolated state."""
from contextlib import closing
import json
from pathlib import Path, PureWindowsPath
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlencode

from desk import handoff_ledger, handoff_mcp as mcp, resource_library, vault
from desk.store import Fault, Store


class ResourceLibraryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name) / "repo"
        self.state = Path(tmp.name) / "state"
        self.server = SimpleNamespace(
            worker_only=False, server_address=("127.0.0.1", 19378), state=self.state,
            store=SimpleNamespace(owner_id="owner", check_access=Mock(),
                                  is_collaborator=Mock(return_value=False)),
        )
        real_roots = mcp._skill_search_roots

        def isolated_roots(*, repo_root, state_dir, extra_skills_dirs):
            self.assertIsNone(repo_root)
            self.assertEqual(state_dir, self.state)
            self.assertIsNone(extra_skills_dirs)
            return real_roots(repo_root=self.repo, state_dir=self.state)

        roots = patch.object(mcp, "_skill_search_roots", side_effect=isolated_roots)
        self.roots = roots.start()
        self.addCleanup(roots.stop)
        network = patch("socket.create_connection", side_effect=AssertionError("unexpected HTTP"))
        network.start()
        self.addCleanup(network.stop)

    def skill(self, slug, text, *, private=False):
        root = self.state / "saber-skills" if private else self.repo / ".agents" / "skills"
        folder = root / slug
        folder.mkdir(parents=True)
        (folder / "SKILL.md").write_text(text, encoding="utf-8")

    def get(self, *, actor="owner", method="GET", path="/api/resources/skills", query=""):
        return resource_library.handle(self.server, actor, method, path, query)

    def denied(self, status, **kwargs):
        with self.assertRaises(Fault) as ctx:
            self.get(**kwargs)
        self.assertEqual(status, ctx.exception.status)
        self.roots.assert_not_called()

    def test_owner_receives_only_canonical_skill_metadata(self):
        self.skill("review-folder", "---\nname: review\ndescription: '检查提交差异'\n---\n正文不可公开")
        self.skill("local", "---\ndescription: 本机检查\n---\n私有正文", private=True)
        self.skill("duplicate", "---\nname: review\ndescription: 后备副本\n---\n", private=True)
        with patch.object(mcp, "_caller_allows_private_skills",
                          wraps=mcp._caller_allows_private_skills) as permission:
            self.assertEqual(self.get(), {"items": [
                {"name": "review", "uri": "avalon://skills/review", "description": "检查提交差异"},
                {"name": "local", "uri": "avalon://skills/local", "description": "本机检查"},
            ]})
        permission.assert_called_once_with({"id": "owner", "is_owner": True, "is_collaborator": False})
        self.server.store.check_access.assert_called_once_with("owner")

    def test_missing_or_unclosed_front_matter_never_uses_body(self):
        self.skill("plain", "private one-line body")
        self.skill("broken", "---\ndescription: unclosed value\n\nBody")
        self.skill("fallback", "---\nname: fallback\n---\nPrivate first line")
        self.skill("multiline", "---\ndescription: |\n  first line\n---\nBody")
        items = self.get()["items"]
        self.assertEqual(len(items), 4)
        self.assertTrue(all(item["description"] == "" for item in items))

    def test_sensitive_names_and_unsafe_descriptions_never_escape(self):
        self.skill("sk-testfixture-123456789", "---\ndescription: should not appear\n---")
        self.skill("avk_" + "x" * 18, "hidden")
        values = [
            str(PureWindowsPath("C:/", "Users", "owner", "fixture")), "/tmp/local", r"\\host\share", "file:///tmp/doc",
            "api_key=fixture", "token: abc123", "Bearer fake", "ghp_" + "x" * 28,
            "avm-fixturevalue123456", "x%2Fprivate", "<img src=x>", "text\u202eexe",
            "a" * 300, "owner@example.invalid", "192.168.50.10", "密钥：fixture",
            "ghs_" + "x" * 20, "sk_live_" + "x" * 24,
        ]
        for i, text in enumerate(values):
            self.skill(f"item-{i}", f"---\ndescription: {text}\n---\nbody")
        response = self.get()
        self.assertEqual(len(response["items"]), len(values))
        self.assertTrue(all(not item["description"] for item in response["items"]))
        self.assertNotIn("fixture", json.dumps(response))

    def test_skip_unsafe_slugs_and_oversized_files(self):
        self.skill("not a valid slug", "unsafe")
        self.skill("large", "x" * (mcp.MAX_SKILL_RESOURCE_BYTES + 1))
        self.assertEqual(self.get(), {"items": []})

    def test_non_owner_worker_mobile_and_network_rejected_before_discovery(self):
        for actor in (None, "", "coordinator", "agent", "member"):
            self.denied(403, actor=actor)
        for attr, value in (("worker_only", True), ("authority", "mobile.test"),
                            ("server_address", ("0.0.0.0", 19378)),
                            ("server_address", ("192.168.2.17", 19378))):
            with self.subTest(attr=attr, value=value), patch.object(self.server, attr, value, create=True):
                self.denied(403)
        self.server.store.is_collaborator.return_value = True
        self.denied(403)

    def test_revocation_blocks_owner_and_no_query_or_other_routes_accepted(self):
        self.denied(400, query="uri=avalon://skills/private")
        self.denied(400, query="limit=1")
        self.denied(405, method="POST")
        self.denied(404, path="/api/resources/skills/private")
        self.server.store.check_access.side_effect = Fault(403, "拒绝访问")
        self.denied(403)

    def test_mcp_denial_prevents_discovery_even_for_owner(self):
        with patch.object(mcp, "_caller_allows_private_skills", return_value=False):
            self.denied(403)

    def test_empty_state_read_does_not_create_files(self):
        self.server.server_address = ("::1", 19378, 0, 0)
        self.assertEqual(self.get(), {"items": []})
        self.assertFalse(self.state.exists())
        self.assertFalse(self.repo.exists())

    def test_discovery_errors_do_not_echo_host_paths(self):
        self.roots.side_effect = OSError("private filesystem location")
        with self.assertRaises(Fault) as ctx:
            self.get()
        self.assertEqual(ctx.exception.status, 503)
        self.assertNotIn("private", ctx.exception.message)


class VaultPagingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.owner = {"role": "user", "is_owner": True, "scopes": ["team", "beta"]}
        self.store = Store(Path(tmp.name) / "central.sqlite", {
            "owner": self.owner,
            "member": {"role": "user", "scopes": ["team", "beta"]},
            "guest": {"role": "user", "member_kind": "collaborator", "scopes": []},
        })
        handoff_ledger.setup(self.store)
        self.server = SimpleNamespace(store=self.store, worker_only=False)

    def add(self, entries):
        # Same timestamp on purpose. Use direct legacy rows to exercise outbound
        # filtering of records that could not pass today's write-time checks.
        with closing(self.store._connect()) as db, db:
            db.execute("BEGIN")
            db.executemany("""
                INSERT INTO project_memory(id,scope,project,author,kind,title,summary,created_at,
                                           status,version,doc_key)
                VALUES (:id,:scope,:project,'owner','doc',:title,:summary,'2026-01-01',
                        :status,:version,:doc_key)
            """, (dict(scope="team", project="Studio", title="设计清单", summary="摘要",
                       status="active", version=1, doc_key="guide") | item for item in entries))

    def page(self, actor="owner", **query):
        return vault.handle_vault_http(self.server, actor, "GET", "/api/vault/docs", {}, urlencode(query))

    def test_filtered_batches_deep_page_and_concurrent_newer_insert(self):
        hidden = "Bearer " + "fixture-ignored"
        self.add([{"id": f"old-{i}", "summary": hidden} for i in range(65)]
                 + [{"id": f"doc-{i}", "summary": hidden if i == 195 else "简介"} for i in range(246)]
                 + [{"id": f"recent-{i}", "title": hidden} for i in range(70)])
        self.assertEqual(set(self.page()), {"actor", "docs", "items", "count"})
        first = self.page(paged=1, limit=40)
        self.assertEqual(first["count"], 40)
        self.assertNotIn("fixture", json.dumps(first))
        self.assertNotIn("local_path", first["docs"][0])
        self.add([{"id": "arrived-later"}])
        seen = [doc["id"] for doc in first["docs"]]
        cursor = first["next_cursor"]
        for _ in range(6):
            self.assertTrue(cursor)
            page = self.page(cursor=cursor, limit=40)
            self.assertEqual(page["docs"], page["items"])
            seen.extend(doc["id"] for doc in page["docs"])
            cursor = page["next_cursor"]
        self.assertIsNone(cursor)
        self.assertEqual(seen, [f"doc-{i}" for i in reversed(range(246)) if i != 195])

    def test_versions_scopes_and_cursor_revalidation(self):
        self.add([{"id": "v1", "status": "superseded"}, {"id": "v2", "version": 2},
                  {"id": "foreign", "scope": "outside"}, {"id": "unrelated", "project": "Other"}])
        self.assertEqual([d["id"] for d in self.page(paged=1, project="Studio")["docs"]], ["v2"])
        options = dict(paged=1, limit=1, project="Studio", status="all", query="清单")
        first = self.page(**options)
        self.assertEqual(first["docs"][0]["version"], 2)
        options["cursor"] = first["next_cursor"]
        last = self.page(**options)
        self.assertEqual(last["docs"][0]["version"], 1)
        self.assertIsNone(last["next_cursor"])
        for change in ({"query": "设计"}, {"actor": "member"}, {"status": "active"},
                       {"scope": "team"}, {"cursor": "broken"}, {"project": "Other"}):
            with self.subTest(change=change), self.assertRaises(Fault) as error:
                self.page(**(options | change))
            self.assertEqual(error.exception.status, 400)
        for change in ({"actor": "guest"}, {"scope": "outside"}):
            with self.assertRaises(Fault) as error:
                self.page(**(options | change))
            self.assertEqual(error.exception.status, 403)
        with closing(self.store._connect()) as db:
            db.execute("UPDATE project_memory SET summary=? WHERE id='v2'", ("Bearer " + "fixture-hidden",))
        with self.assertRaises(Fault) as error:
            self.page(**options)
        self.assertEqual(error.exception.status, 400)

    def test_search_merges_fts_and_literal_results_with_fallback(self):
        self.add([{"id":"in-index"}, {"id":"in-title", "title":"previewonly"}])
        with closing(self.store._connect()) as db:
            available = handoff_ledger.has_project_memory_fts(db)
            for key in ("in-title", "in-index"):
                handoff_ledger.upsert_project_memory_fts(
                    db, memory_id=key, scope="team", project="Studio", extra_text="previewonly")
        query = dict(query="previewonly", limit=1, paged=1)
        first = self.page(**query)
        self.assertEqual(first["docs"][0]["id"], "in-title")
        if available:
            second = self.page(**query, cursor=first["next_cursor"])
            self.assertEqual(second["docs"][0]["id"], "in-index")
            self.assertIsNone(second["next_cursor"])
        with patch.object(handoff_ledger, "has_project_memory_fts", return_value=False):
            fallback = self.page(**query)
            self.assertEqual(fallback["docs"][0]["id"], "in-title")
            self.assertIsNone(fallback["next_cursor"])


class WorkspaceDataWebTests(unittest.TestCase):
    """Run the production view handlers without a browser profile, network or relay."""

    def run_view(self, test):
        script = r"""
const assert = require('node:assert/strict'), vm = require('node:vm'), fs = require('node:fs');
const ids = {}, events = {}, opened = [];
class Element {
  constructor(tag, text, cls) {
    this.tag = tag; this.text = text || ''; this.className = cls; this.children = []; this.value = '';
  }
  append(...kids) { this.children.push(...kids); }
  get childNodes() { return this.children; }
  replaceChildren(...kids) { this.children = kids; this.text = ''; }
  set textContent(value) { this.replaceChildren(); this.text = value; }
  get textContent() { return this.text + this.children.map(c => c.textContent).join(''); }
  setAttribute(k, v) { if (k === 'id') ids[v] = this; }
  addEventListener(k, f) { this['on' + k] = f; }
  showModal() { this.open = true; }
  close() { this.open = false; this.onclose?.(); }
  focus() {}
  find(label) {
    if (this.tag === 'button' && this.textContent.includes(label)) return this;
    for (const child of this.children) { const item = child.find(label); if (item) return item; }
  }
}
const el = (...args) => new Element(...args), byId = id => ids[id];
const view = ids['library-view'] = el('main'), results = ids['artifacts-view'] = el('main');
ids.workspace = {hidden:true};
const toolbar = ids['v36-vault-btn'] = el('button');
let privacy = false;
const ctx = {
  el, byId, URL, URLSearchParams, location: {href:'http://localhost/'},
  button: (label, click) => Object.assign(el('button', label), {onclick:click}),
  document: {body:el('body'), readyState:'complete', createElement:el, getElementById:byId,
             createTextNode:t => el('text', t), addEventListener(){}, querySelector(){return null;}},
  addEventListener: (k, f) => {events[k] = f;},
  me:{is_owner:true, id:'owner', features:{workspace_data:true}}, view:'discussion', generation:1,
  name: id => id, time: () => '', svgGlyph: () => el('svg'), Option:Element,
  openThread: (...args) => opened.push(args), AvalonCatalogUI:{isPrivate: () => privacy}
};
function setPrivacy(value) { privacy = value; events['avalon:catalog-privacy']({detail:value}); }
ctx.window = ctx;
for (const file of ['artifacts.js','workspace-data.js','v36-roster-bar.js']) {
  vm.runInNewContext(fs.readFileSync(file, 'utf8'), ctx, {filename:file});
}
const tick = () => new Promise(resolve => setImmediate(resolve));
(async () => {
""" + test + """
})().then(() => console.log('passed'), error => {console.error(error); process.exitCode = 1;});
"""
        result = subprocess.run(["node", "-e", script], cwd=Path(__file__).resolve().parents[1] / "web",
                                capture_output=True, text=True, encoding="utf-8", timeout=12)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("passed", result.stdout)

    def test_load_more_appends_past_old_cap_and_resets_for_new_search(self):
        self.run_view(r"""
const requests = [];
let delayed;
ctx.api = async path => {
  const p = new URL(path, ctx.location.href).searchParams;
  requests.push(p);
  const offset = Number(p.get('cursor') || '0');
  if (p.get('query')) return {docs:[{id:'found', title:'Search match'}], next_cursor:null};
  const docs = Array.from({length:Math.min(40,205-offset)}, (_,i) => ({id:String(offset+i), title:'Doc '+(offset+i)}));
  if (offset === 40) docs.unshift({id:'39', title:'duplicate'});
  const page = {docs, next_cursor:offset < 200 ? String(offset+40) : null};
  return offset === 40 && requests.length > 6 ? new Promise(done => {delayed = () => done(page);}) : page;
};
ctx.view = 'library';
await ctx.AvalonData.refresh();
for (let i=1; i<=5; i++) {
  assert.equal(view.find('加载更多').hidden, false);
  await view.find('加载更多').onclick();
  assert.equal(requests[i].get('cursor'), String(i*40));
}
assert.ok(requests.every(q => q.get('paged') === '1' && q.get('limit') === '40'));
assert.match(view.textContent, /已显示 205 份/);
assert.doesNotMatch(view.textContent, /duplicate/);
assert.ok(view.find('Doc 0') && view.find('Doc 204'));
assert.equal(view.find('加载更多').hidden, true);
await view.find('刷新').onclick();
const pending = view.find('加载更多').onclick();
const bar = view.children.find(node => node.tag === 'form');
bar.children.find(n => n.tag === 'input').value = 'filtered';
bar.onsubmit({preventDefault(){}});
await tick();
assert.equal(requests.at(-1).has('cursor'), false);
delayed();
await pending;
assert.match(view.textContent, /Search match/);
assert.doesNotMatch(view.textContent, /Doc 40/);
""")

    def test_source_must_exist_in_visible_scope_and_late_answers_cannot_navigate(self):
        self.run_view(r"""
const doc = {id:'doc', thread_id:'source', scope:'team', title:'Document', sha256:'digest'};
const item = {...doc, id:'delivery', name:'Receipt', body:'delivery text', has_body:true};
let threads = [{id:'unrelated', scope:'team'}], delayed;
ctx.api = async path => {
  if (path.startsWith('/vault/docs?')) return {docs:[doc]};
  if (path.startsWith('/vault/docs/doc/content?')) return {...doc, content:'document text', offset:0};
  if (path.startsWith('/artifacts?')) return {items:[item]};
  if (path === '/artifacts/delivery') return {item};
  if (path === '/threads') return threads ? {threads} : new Promise(resolve => {delayed = resolve;});
  throw Error(path);
};
ctx.view = 'library';
await ctx.AvalonData.refresh();
view.find('Document').onclick();
await tick();
await view.find('查看原帖').onclick();
assert.match(view.textContent, /原帖不存在/);
assert.match(view.textContent, /document text/);
assert.equal(opened.length, 0);
ctx.AvalonData.leave();
ctx.view = 'artifacts';
await ctx.AvalonData.refresh();
await results.find('Receipt').onclick();
threads = [{id:'source', scope:'other'}];
await results.find('查看原帖').onclick();
assert.match(results.textContent, /原帖不存在/);
assert.equal(opened.length, 0);
threads = [{id:'source', scope:'team'}];
await results.find('查看原帖').onclick();
assert.deepEqual(JSON.parse(JSON.stringify(opened)), [['source','delivery',{requireVisible:true}]]);
threads = null;
const pending = results.find('查看原帖').onclick();
results.find('返回列表').onclick();
delayed({threads:[{id:'source', scope:'team'}]});
await pending;
assert.equal(opened.length, 1);
""")

    def test_expired_cursor_offers_refresh_without_removing_visible_docs(self):
        self.run_view(r"""
ctx.view = 'library';
ctx.api = async path => {
  if (path.includes('cursor=')) throw {status:400};
  return {docs:[{id:'visible', title:'Visible'}], next_cursor:'stale'};
};
await ctx.AvalonData.refresh();
await view.find('加载更多').onclick();
assert.ok(view.find('Visible'));
assert.match(view.textContent, /请刷新/);
assert.equal(view.find('加载更多').hidden, true);
await view.find('刷新').onclick();
assert.equal(view.find('加载更多').hidden, false);
""")

    def test_privacy_closes_legacy_vault_and_invalidates_inflight_preview(self):
        self.run_view(r"""
let reads = 0, finish;
const ok = data => ({ok:true,status:200,text:async () => JSON.stringify(data)});
ctx.fetch = async path => {
  if (path === '/api/roster') return ok({});
  reads++;
  if (path.startsWith('/api/vault/docs?')) return ok({docs:[{id:'doc',title:'Preview',local_path:'sensitive'}]});
  if (path.startsWith('/api/vault/docs/doc/content?')) return new Promise(resolve => {finish = resolve;});
  throw Error(path);
};
await ctx.avalonV36Bar.refreshRoster();
await ctx.avalonV36Bar.openVaultModal();
const modal = byId('v36-modal'), body = byId('v36-modal-body');
assert.match(body.textContent, /sensitive/);
const pending = body.find('查看正文').onclick();
setPrivacy(true);
assert.equal(toolbar.disabled, true);
assert.equal(modal.open, false);
assert.equal(body.textContent, '');
assert.equal(byId('v36-modal-title').textContent, '');
await ctx.avalonV36Bar.openVaultModal();
assert.equal(reads, 2);
setPrivacy(false);
assert.equal(toolbar.disabled, false);
await ctx.avalonV36Bar.openVaultModal();
finish(ok({content:'stale text'}));
await pending;
assert.match(body.textContent, /Preview/);
assert.doesNotMatch(body.textContent, /stale text/);
""")
