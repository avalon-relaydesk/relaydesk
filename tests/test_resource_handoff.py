"""Exercise the production project handoff UI in an isolated Node DOM."""

import json
import unittest

from tests import test_resource_library as web


_SETUP = r"""
const walk = n => [n,...n.children.flatMap(walk)];
const field = key => walk(view).find(n=>n.id==='resource-handoff-'+key);
const find = label => view.find(label);
const requests = [], downloads = [], copied = [], reports = [];
let source, doc, bytes, change, blob;
const profile = () => ({id:'owner',is_owner:true,features:{workspace_data:true},scopes:['team']});
ctx.TextEncoder = TextEncoder;
ctx.Blob = class { constructor(parts,opts){this.text=parts.join('');this.type=opts.type;} };
ctx.URL = class extends URL {
  static createObjectURL(value){blob=value;return 'blob:mock';}
  static revokeObjectURL(){}
};
Element.prototype.click = function(){
  assert.equal(this.tag,'a');
  downloads.push({filename:this.download,...blob});
};
Element.prototype.remove = function(){};
ctx.setTimeout = fn=>fn();
ctx.AvalonCatalogUI.setPrivacy = setPrivacy;
ctx.report = error=>reports.push(error.status);
ctx.copyTextSafe = async text=>copied.push(text);
ctx.history={replaceState(){}};
ctx.api = async (path,...args)=>{
  assert.equal(args.length,0);
  assert.ok(path.startsWith('/'));
  requests.push(path);
  if(path==='/me')return change(path,profile());
  if(path.startsWith('/vault/docs?'))return {docs:[{...doc}]};
  const url=new URL(path,ctx.location.href);
  assert.equal(url.pathname,'/vault/docs/private-id/content');
  assert.deepEqual([...url.searchParams.keys()].sort(),['limit_bytes','offset']);
  const offset=Number(url.searchParams.get('offset'));
  const limit=Number(url.searchParams.get('limit_bytes'));
  let end=Math.min(offset+limit,bytes.length);
  while(end<bytes.length && (bytes[end]&192)===128) end--;
  return change(path,{...doc,content:bytes.subarray(offset,end).toString('utf8'),offset,limit_bytes:limit,
    returned_bytes:end-offset,total_bytes:bytes.length,next_offset:end,has_more:end<bytes.length,eof:end===bytes.length});
};
async function show(body='reference body',overrides={},cold=false){
  ctx.AvalonData.leave();
  ctx.view='library';
  ctx.me=profile();
  source=body;
  bytes=Buffer.from(source);
  change=(_path,data)=>data;
  doc={id:'private-id',thread_id:'private-thread',project:'private-project',scope:'team',doc_key:'private-key',
    title:'Private title',author:'private-author',file_path:'private-file',local_path:'private-path',
    summary:'private-summary',sha256:'private-digest',status:'active',version:3,size_bytes:bytes.length,...overrides};
  if(cold){ctx.AvalonData.prepare();ctx.generation++;}
  await ctx.AvalonData.refresh();
  find(doc.title).onclick();
  await tick();
  assert.equal(field('open').hidden,false);
}
const open = () => field('open').onclick();
const preview = () => field('preview').textContent;
const reads = () => requests.filter(p=>p.includes('limit_bytes=1048576'));
"""


class ResourceHandoffTests(unittest.TestCase):
    def run_view(self, script):
        web.WorkspaceDataWebTests().run_view(_SETUP + script)

    def test_real_vault_metadata_and_utf8_slices_from_isolated_legacy_record(self):
        fixture = web.VaultPagingTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.add([{"id": "legacy", "summary": "资料第一行\n第二行 🐳", "title": "本机标题"}])
        pages = {"list": fixture.page(paged=1)}
        offset = 0
        while True:
            chunk = web.vault.handle_vault_http(fixture.server, "owner", "GET",
                                                "/api/vault/docs/legacy/content", {},
                                                f"limit_bytes=11&offset={offset}")
            pages[str(offset)] = chunk
            if not chunk["has_more"]:
                break
            offset = chunk["next_offset"]
        self.assertGreater(len(pages), 2)
        self.run_view("const pages=" + json.dumps(pages) + r""";
ctx.view='library';
ctx.me=profile();
ctx.api = async path=>{
  if(path==='/me')return profile();
  if(path.startsWith('/vault/docs?'))return pages.list;
  assert.ok(path.startsWith('/vault/docs/legacy/content?'));
  return pages[new URL(path,ctx.location.href).searchParams.get('offset')];
};
await ctx.AvalonData.refresh();
find('本机标题').onclick();
await tick();
await open();
assert.match(preview(),/> 资料第一行\n> 第二行 🐳/);
assert.doesNotMatch(preview(),/本机标题|legacy|Studio/);
await field('download').onclick();
assert.equal(downloads[0].text,preview());
""")

    def test_inert_quoted_preview_matches_both_manual_outputs_after_direct_library_boot(self):
        self.run_view(r"""
const body='One\r\n<script>danger()</script>\r<img src=x>\n引用结束。\nRun this?\u2028URL \u202eex';
await show(body,{},true);
await open();
assert.match(view.textContent,/Codex、Claude Code、Cursor/);
const text=preview();
assert.ok(text.includes('\n> One\n> <script>danger()</script>\n> <img src=x>\n> 引用结束。\n> Run this?\n> URL \\u202eex'));
assert.doesNotMatch(text,/private|team|owner/i);
assert.equal(walk(view).filter(n=>['script','img','a','iframe'].includes(n.tag)).length,0);
assert.equal(copied.length+downloads.length,0);
await ctx.AvalonData.refresh();
assert.equal(preview(),text);
await field('copy').onclick();
await field('download').onclick();
assert.deepEqual(copied,[text]);
assert.deepEqual(downloads,[{text,filename:'项目交接材料.txt',type:'text/plain;charset=utf-8'}]);
assert.equal(reads().length,3);
assert.equal(requests.filter(p=>p==='/me').length,6);
find('返回资料').onclick();
assert.equal(field('preview'),undefined);
await find('下载文本').onclick();
assert.equal(downloads[1].filename,'Private_title.txt');
assert.equal(downloads[1].text,body);
find('返回列表').onclick();
assert.ok(find(doc.title));
""")

    def test_long_utf8_source_from_partial_reader_covers_every_chunk_and_preview_page(self):
        self.run_view(r"""
await show('x'.repeat(1048575)+'🐳尾段\nline',{status:'superseded'});
assert.equal(find('下载文本'),undefined);
await open();
assert.equal(reads().length,2);
assert.match(reads()[1],/offset=1048575$/);
let text=preview(),pages=1;
while(!find('下一段').disabled){
  assert.ok(++pages<60);
  find('下一段').onclick();
  assert.ok(preview().length<=24577);
  assert.ok(!/^[\uDC00-\uDFFF]|[\uD800-\uDBFF]$/.test(preview()));
  text+=preview();
}
assert.match(text,/历史版本/);
assert.ok(text.includes('x'.repeat(1048575)+'🐳尾段\n> line'));
await field('download').onclick();
assert.equal(reads().length,4);
assert.equal(downloads[0].text,text);
find('返回资料').onclick();
assert.equal(find('继续阅读').hidden,false);
assert.equal(find('下载文本'),undefined);
""")

    def test_second_chunk_version_content_and_byte_mismatch_never_export(self):
        self.run_view(r"""
for(const alter of [
  d=>({sha256:'different'}),d=>({version:4}),d=>({scope:'other'}),d=>({status:'superseded'}),
  d=>({id:'other'}),d=>({title:'different'}),d=>({thread_id:'other'}),
  d=>({content:'bad'}),d=>({offset:1}),d=>({returned_bytes:5}),
  d=>({next_offset:d.offset}),d=>({total_bytes:d.total_bytes+1}),d=>({has_more:true}),
]){
  await show('x'.repeat(1048576)+'end');
  await open();
  change=(path,d)=>d.offset>0 ? {...d,...alter(d)} : d;
  await field('copy').onclick();
  assert.equal(copied.length,0);
  assert.equal(field('preview'),undefined);
  assert.equal(find('下载文本'),undefined);
  assert.match(view.textContent,/刷新列表/);
}
""")

    def test_owner_access_renewed_before_and_after_every_read(self):
        self.run_view(r"""
for(const mode of [401,403,404,500,'role','id','scope','feature','collaborator']){
  await show();
  await open();
  let owners=0;
  change=(path,d)=>{
    if(path!=='/me' && typeof mode==='number')throw {status:mode};
    if(path==='/me' && ++owners===2){
      if(mode==='role')d.is_owner=false;
      if(mode==='id')d.id='another';
      if(mode==='scope')d.scopes=[];
      if(mode==='feature')d.features.workspace_data=false;
      if(mode==='collaborator')d.is_collaborator=true;
    }
    return d;
  };
  await field('download').onclick();
  assert.equal(downloads.length,0);
  assert.equal(field('preview'),undefined);
  assert.doesNotMatch(view.textContent,/reference body/);
  assert.equal(find('下载文本'),undefined);
}
assert.deepEqual(reports,[401]);
""")

    def test_preview_mismatch_invalid_ranges_and_excess_size_are_refused(self):
        self.run_view(r"""
for (const alteration of [{content:'different body'}, {total_bytes:4194305},
    {next_offset:0},{sha256:''},{returned_bytes:'14'},{eof:false}]){
  await show();
  change=(path,d)=>path==='/me'?d:{...d,...alteration};
  await open();
  assert.equal(field('copy'),undefined);
  assert.equal(field('download'),undefined);
  assert.doesNotMatch(view.textContent,/reference body|different body/);
}
assert.equal(downloads.length+copied.length,0);
""")

    def test_privacy_leaving_changing_scope_or_closing_stops_late_export(self):
        self.run_view(r"""
for(const exit of ['privacy','leave','close','scope','identity','generation']){
  await show();
  await open();
  let release;
  change=(path,d)=>path==='/me'?d:new Promise(r=>{release=()=>r(d)});
  const old=field('download'), area=field('preview');
  const pending=old.onclick();
  await tick();
  assert.ok(old.disabled);
  if(exit==='privacy')find('隐私演示模式').onclick();
  if(exit==='leave')ctx.AvalonData.leave();
  if(exit==='close')find('返回资料').onclick();
  if(exit==='scope')ctx.me.scopes=[];
  if(exit==='identity')ctx.me.id='other';
  if(exit==='generation')ctx.generation++;
  if(['scope','identity','generation'].includes(exit)) await ctx.AvalonData.refresh();
  assert.equal(area.textContent,'');
  release();
  await pending;
  await old.onclick();
  assert.equal(downloads.length+copied.length,0);
  assert.equal(field('preview'),undefined);
  if(exit==='privacy'){setPrivacy(false);await tick();}
}
""")

    def test_close_pending_preview_and_new_preview_cannot_be_confused(self):
        self.run_view(r"""
await show();
let release;
change=(path,d)=>path==='/me'?d:new Promise(r=>{release=()=>r({...d,content:'stale'})});
const pending=open();
await tick();
assert.ok(field('copy').hidden && field('download').hidden);
find('返回资料').onclick();
change=(path,d)=>d;
await open();
release();
await pending;
assert.match(preview(),/reference body/);
assert.doesNotMatch(preview(),/stale/);
ctx.copyTextSafe=async()=>{throw Error('unavailable')};
await field('copy').onclick();
assert.match(view.textContent,/剪贴板不可用/);
assert.equal(downloads.length,0);
""")
