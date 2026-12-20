"""Exercise the actual artifact and workspace modules in the isolated DOM harness."""

import unittest

from tests import test_resource_library as web


_SETUP = r"""
const attr = Element.prototype.setAttribute;
Element.prototype.setAttribute = function(k,v) { attr.call(this,k,v); this[k]=v; };
const nodes = root => [root,...root.children.flatMap(nodes)];
const all = tag => nodes(results).filter(n => n.tag===tag);
const field = key => nodes(results).find(n=>n.id==='artifact-'+key);
const downloads = [], copied = [], requests = [];
let blob, item, read;
ctx.Blob = class { constructor(parts, opts) { this.text=parts.join(''); this.type=opts.type; } };
ctx.URL = class extends URL {
  static createObjectURL(value) { blob = value; return 'blob:mock'; }
  static revokeObjectURL() {}
};
ctx.setTimeout = f => f();
Element.prototype.click = function() { assert.equal(this.tag,'a'); downloads.push({filename:this.download,...blob}); };
Element.prototype.remove = function(){};
ctx.copyTextSafe = async text => { copied.push(text); };
ctx.report = error => { throw error; };
ctx.AvalonCatalogUI.setPrivacy = setPrivacy;
ctx.me.scopes = ['local'];
ctx.view = 'artifacts';
ctx.api = async path => {
  requests.push(path);
  if (path.startsWith('/artifacts?')) return {items:[{...item,body:undefined,reference:undefined}]};
  if (path === '/artifacts/peer%3Aone') return read ? read() : {item:{...item}};
  if (path === '/threads') return {threads:[{id:'thread',scope:'local'}]};
  throw Error('Unexpected request: '+path);
};
async function show(name,body,extra={}) {
  ctx.AvalonData.leave();
  read=null;
  item = {id:'peer:one',thread_id:'thread',thread_title:'source',scope:'local',name,body,
          has_body:typeof body==='string',reference:'',...extra};
  await ctx.AvalonData.refresh();
  await results.find(name).onclick();
}
const find = query => {
  const input = field('find');
  input.value = query;
  input.oninput();
};
"""


class ArtifactPreviewTests(unittest.TestCase):
    def run_view(self, script):
        web.WorkspaceDataWebTests().run_view(_SETUP + script)

    def test_json_precision_duplicate_keys_export_original_and_source_location(self):
        self.run_view(r"""
const text = '\uFEFF {"x":9007199254740993,"x":1.23000e+4,"rows":[true,null,{"nested":"<script>"}]}\r\n';
await show('../report.json',text);
assert.equal(field('structured').textContent,'JSON 格式化');
assert.equal(field('structured')['aria-pressed'],'true');
assert.match(field('content').textContent,/9007199254740993/);
assert.match(field('content').textContent,/1\.23000e\+4/);
assert.equal(field('content').textContent.split('"x"').length,3);
assert.match(field('content').textContent,/\n  "rows"/);
assert.equal(all('script').length,0);
field('raw').onclick();
assert.equal(field('content').textContent,text);
field('structured').onclick();
await field('copy').onclick();
assert.deepEqual(copied,[text]);
await field('export').onclick();
assert.deepEqual(downloads,[{filename:'report.txt',text,type:'text/plain;charset=utf-8'}]);
assert.equal(requests.filter(path=>path==='/artifacts/peer%3Aone').length,3);
await results.find('查看原帖').onclick();
assert.deepEqual(JSON.parse(JSON.stringify(opened)),[['thread','peer:one',{requireVisible:true}]]);
""")

    def test_safe_tables_with_multiline_csv_markdown_and_inert_html(self):
        self.run_view(r"""
const text = 'a,b,c\r\n"row,1","line1\r\nline2","a""b"\r\n=1+1,<img src=x>,https://example.invalid/mcp\r\n';
await show('export.csv',text);
assert.equal(field('structured').textContent,'CSV 表格');
assert.deepEqual(all('td').map(x=>x.textContent),['row,1','line1\r\nline2','a"b','=1+1','<img src=x>','https://example.invalid/mcp']);
assert.equal(all('a').length+all('img').length,0);
await field('export').onclick();
assert.equal(downloads[0].filename,'export.txt');
assert.equal(downloads[0].text,text);
const md = '# Review\n\n| Key | State |\n| :--- | ---: |\n| a\\|b | [x](javascript:void(0)) |\n\nTail';
await show('report.md',md);
assert.equal(field('structured').textContent,'Markdown 表格');
assert.deepEqual(all('td').map(x=>x.textContent),['a|b','[x](javascript:void(0))']);
assert.match(field('content').textContent,/Review/);
assert.match(field('content').textContent,/Tail/);
assert.equal(all('a').length,0);
field('raw').onclick();
assert.equal(field('content').textContent,md);
await show('cells.tsv','a\tb\n1\t2');
assert.equal(field('structured').textContent,'TSV 表格');
assert.equal(all('th')[0].scope,'col');
await show('code.md','~~~\nA | B\n--- | ---\nC | D\n~~~');
assert.equal(all('table').length,0);
""")

    def test_search_is_literal_navigable_and_not_sent_to_server(self):
        self.run_view(r"""
await show('test.json','{"a":"ABC .*?[", "b":"abc .*?["}');
const start = requests.length;
find('.*?[');
assert.equal(field('raw')['aria-pressed'],'true');
assert.equal(all('mark')[0].textContent,'.*?[');
assert.match(field('search-state').textContent,/1 \/ 2/);
field('next-hit').onclick();
assert.match(field('search-state').textContent,/2 \/ 2/);
field('find').onkeydown({key:'Enter',shiftKey:true,preventDefault(){}});
assert.match(field('search-state').textContent,/1 \/ 2/);
field('prev-hit').onclick();
assert.match(field('search-state').textContent,/2 \/ 2/);
find('aBc');
assert.match(field('search-state').textContent,/未找到/);
await ctx.AvalonData.refresh();
assert.equal(field('find').value,'aBc');
assert.equal(requests.length,start);
field('structured').onclick();
assert.equal(field('find').value,'');
assert.equal(all('mark').length,0);
""")

    def test_bounded_structure_and_full_export_or_lookup_after_page_boundary(self):
        self.run_view(r"""
for (const [name,body] of [
  ['bad.csv','a,b\n"unclosed,b'],
  ['ragged.csv','a,b\n1'],
  ['extra.csv','a,b\n'+'a,b\n'.repeat(201)],
  ['deep.json','['.repeat(3000)+'1'+']'.repeat(3000)],
  ['large.json','['+'1,'.repeat(12000)+'2]'],
  ['invalid.json','{"bad"']]) {
  await show(name,body);
  assert.equal(field('structured'),undefined);
  assert.equal(field('content').textContent,body);
}
const size = 24*1024;
const text = 'a'.repeat(size-1)+'🐳'+'b'.repeat(150000)+'needle 🐳';
await show('huge.json',text);
let full=field('content').textContent;
assert.equal(full.length,size-1);
while (!field('next-part').disabled) {
  field('next-part').onclick();
  const part=field('content').textContent;
  assert.ok(part.length<=size+1);
  full+=part;
}
assert.equal(full,text);
find('needle 🐳');
assert.equal(all('mark')[0].textContent,'needle 🐳');
assert.ok(field('content').textContent.length<=size+1);
find('b');
assert.equal(all('mark').length,1);
field('prev-hit').onclick();
assert.match(field('content').textContent,/needle/);
await field('export').onclick();
assert.equal(downloads[0].text,text);
""")

    def test_reference_inert_text_no_download_and_large_scripts_are_not_executed(self):
        self.run_view(r"""
const ref='file:///fake/report.html';
await show('Reference',null,{reference:ref});
assert.equal(all('a').length,0);
assert.equal(field('export'),undefined);
assert.equal(field('review'),undefined);
await results.find('复制引用').onclick();
assert.deepEqual(copied,[ref]);
await show('file.html','<svg onload="bad()"></svg><iframe src="file:///fake"></iframe>');
assert.equal(all('svg').filter(n=>n.onload).length+all('iframe').length,0);
await field('export').onclick();
assert.equal(downloads[0].filename,'file.txt');
assert.ok(requests.every(p=>p.startsWith('/artifacts')));
""")

    def test_copy_download_recheck_membership_and_reject_changes_or_denial(self):
        self.run_view(r"""
for (const change of [{scope:'other'},{body:'different'},{thread_id:'elsewhere'},{id:'no'},{reference:'other'}]) {
  await show('Private.md','private body');
  read = async()=>({item:{...item,...change}});
  await field('export').onclick();
  assert.doesNotMatch(results.textContent,/private body/);
  assert.match(results.textContent,/已变化/);
}
for (const status of [401,403,404]) {
  await show('Private.md','private body');
  read=async()=>{throw {status}};
  await field('copy').onclick();
  assert.doesNotMatch(results.textContent,/private body/);
}
assert.equal(copied.length+downloads.length,0);
""")

    def test_privacy_leave_scope_and_late_action_cannot_republish_content(self):
        self.run_view(r"""
for (const exit of ['privacy','leave','back','scope']) {
  await show('Private.txt','private body');
  let resolve;
  const oldItem = item;
  read = () => new Promise(r=>{resolve=r});
  const old=field('export');
  const pending=old.onclick();
  assert.equal(old.disabled,true);
  if (exit==='privacy') {
    results.find('隐私演示模式').onclick();
    assert.match(results.textContent,/隐私模式已隐藏/);
  }
  if (exit==='leave') ctx.AvalonData.leave();
  if (exit==='back') results.find('返回列表').onclick();
  if (exit==='scope') {
    ctx.me.scopes = ['elsewhere'];
    await ctx.AvalonData.refresh();
  }
  resolve({item:oldItem});
  await pending;
  await old.onclick();
  assert.equal(downloads.length,0);
  assert.doesNotMatch(results.textContent,/private body/);
  if (exit==='scope') assert.doesNotMatch(results.textContent,/Private\.txt/);
  if (exit==='privacy') { results.find('退出隐私演示').onclick(); await tick(); }
}
""")
