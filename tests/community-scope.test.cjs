// Exercise the checked-in, read-only workflow with synthetic GitHub API replies.
// Run only in an isolated checkout. No GitHub CLI, credentials or live PRs needed.
'use strict';
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const root = path.resolve(__dirname, '..');
const text = file => fs.readFileSync(path.join(root, file), 'utf8').replace(/\r\n/g, '\n');
const workflow = text('.github/workflows/cla-gate.yml');
const source = workflow.split('          script: |\n')[1];
const template = text('.github/PULL_REQUEST_TEMPLATE.md');
const complete = template.replace('Refs #\n', 'Refs #42\n')
  .replace('[ ] `AI-None`', '[x] `AI-None`').replaceAll('[ ] I ', '[x] I ');
const head = 'a'.repeat(40);
const base = 'b'.repeat(40);
const sdk = 'packages/avalon-plugin-sdk/';
const file = (filename, extra = {}) => ({filename, status: 'modified', sha: 'c'.repeat(40), ...extra});

async function check(files, overrides = {}) {
  const calls = [];
  const failures = [];
  const messages = [];
  const pr = {
    state: 'open', base: {ref: 'main', sha: base}, head: {sha: head}, number: 19,
    body: complete, changed_files: files.length, ...overrides.pr
  };
  const current = {...pr, ...overrides.current};
  let round = 0;
  const reply = (name, data) => async req => {
    calls.push(name);
    assert.equal(req.owner, 'example');
    assert.equal(req.repo, 'project');
    if (name === 'tree') {
      assert.equal(req.tree_sha, 'd'.repeat(40));
      assert.equal(req.recursive, '1');
    } else if (name === 'commit') {
      assert.equal(req.commit_sha, head);
    } else {
      assert.equal(req.pull_number, 19);
    }
    return {data: typeof data === 'function' ? data() : data};
  };
  const tree = files.filter(f => f.status !== 'removed').map(f => ({
    path: f.filename, mode: '100644', type: 'blob', sha: f.sha, ...overrides.entry
  }));
  const fixture = {
    context: {repo: {owner: 'example', repo: 'project'}, payload: {pull_request: pr}},
    github: {rest: {
      pulls: {
        get: reply('get', () => round++ === 0 ? current : {...current, ...overrides.latest}),
        listFiles: reply('files', files)
      },
      git: {
        getCommit: reply('commit', {sha: head, tree: {sha: 'd'.repeat(40)}}),
        getTree: reply('tree', {truncated: !!overrides.truncated, tree})
      }
    }},
    core: {setFailed: error => failures.push(error), info: message => messages.push(message)}
  };
  await vm.runInNewContext('(async () => {\n' + source + '\n})()', fixture, {timeout: 1500});
  assert.equal(failures.length + messages.length, 1);
  return {pass: !failures.length, calls, error: failures[0] || ''};
}

test('the single required job runs on PRs without write access, secrets or a checkout', () => {
  assert.match(workflow, /^on:\n  pull_request:\n    types: \[opened, edited, synchronize, reopened, ready_for_review\]\n\npermissions:/m);
  assert.match(workflow, /^permissions:\n  contents: read\n  pull-requests: read\n\njobs:/m);
  assert.equal(workflow.match(/^\s*permissions:/gm).length, 1);
  assert.doesNotMatch(workflow, /^\s*if:|\bvars\.|\bcontinue-on-error:/m);
  assert.doesNotMatch(workflow, /pull_request_target:|issue_comment:|secrets\.|actions\/checkout|:\s*write\b|\$\{\{|^\s*run:/m);
  assert.match(workflow, /name: Avalon contribution scope/);
  assert.match(workflow, /actions\/github-script@[a-f0-9]{40}\b/);
  assert.equal(workflow.match(/\buses:/g).length, 1);
});
for (const filename of ['README.zh-CN.md', 'docs/agent-quickstart.md', 'docs/guides/first-run.md',
  'docs/translations/zh-TW.md', 'docs/PLUGIN_START.md', 'tests/test_example.py', 'tests_e2e/test_smoke.py',
  'tests/telemetry-orbit.test.cjs', sdk + 'examples/counter.py', sdk + 'avalon_plugin_sdk/sdk.py', sdk + 'README.md']) {
  test('eligible for review: ' + filename, async () => {
    const res = await check([file(filename)]);
    assert.ok(res.pass, res.error);
    assert.deepEqual(res.calls, ['get', 'files', 'commit', 'tree', 'get']);
  });
}
for (const filename of ['desk/server.py', 'web/app.js', '.github/workflows/ci.yml', '.github/FUNDING.yml',
  'LICENSE', 'AGENTS.md', 'docs/CLA.md', 'docs/cla.md', 'docs/SPONSORS.md', 'docs/oss-licenses-manifest.md',
  'docs/GOVERNANCE.md', 'tests/test_open_source_gates.py', 'tests/test_compliance_and_branding.py',
  'tests/community-scope.test.cjs', 'tests/__init__.py', 'docs/../desk/file.md', 'docs/guide.md.exe',
  'packages/avalon-protocol/example.py', sdk + 'LICENSE', sdk + 'pyproject.toml', sdk + 'examples/../sdk.py']) {
  test('blocked even alongside a valid file: ' + filename, async () => {
    assert.equal((await check([file('README.md'), file(filename)])).pass, false);
  });
}
test('renaming cannot move closed paths into eligible directories', async () => {
  const renamed = previous_filename => file('tests/test_new.py', {status: 'renamed', previous_filename});
  for (const from of [undefined, 'desk/server.py', sdk + 'examples/demo.py']) {
    assert.equal((await check([renamed(from)])).pass, false);
  }
  assert.ok((await check([renamed('tests/test_old.py')])).pass);
  assert.ok((await check([file('docs/guides/old.md', {status: 'removed'})])).pass);
});
test('documentation only may omit a linked issue, other paths require one', async () => {
  const body = complete.replace('Refs #42', '');
  const docs = ['README.md', 'docs/agent-quickstart.md', sdk + 'README.md'].map(name => file(name));
  for (const doc of docs) assert.ok((await check([doc], {pr: {body}})).pass, doc.filename);
  assert.ok((await check(docs, {pr: {body}})).pass);
  for (const code of ['tests/test_new.py', sdk + 'examples/counter.py', sdk + 'avalon_plugin_sdk/sdk.py']) {
    const mixed = [...docs, file(code)];
    assert.match((await check(mixed, {pr: {body}})).error, /Link the agreed issue/);
    assert.ok((await check(mixed)).pass);
  }
});
test('the SDK README exemption is exact and cannot change license areas or hide a code rename', async () => {
  for (const other of ['README.md', 'docs/guide.md', sdk + 'examples/old.py', sdk + 'avalon_plugin_sdk/core.py']) {
    for (const [filename, previous_filename] of [[sdk + 'README.md', other], [other, sdk + 'README.md']]) {
      assert.equal((await check([file(filename, {status: 'renamed', previous_filename})])).pass, false);
    }
  }
  for (const name of ['README.en.md', 'examples/README.md', 'README.md.py', 'readme.md']) {
    assert.equal((await check([file(sdk + name)])).pass, false);
  }
});
test('a linked SDK guide or quickstart still needs both declarations from its author', async () => {
  const aiOnly = '- [x] `AI-Generated`';
  const noReview = complete.replace('[x] I have', '[ ] I have');
  for (const [name, body, missingLicense] of [[sdk + 'README.md', noReview, false],
    ['docs/agent-quickstart.md', 'Closes #42\n' + aiOnly, true]]) {
    const res = await check([file(name)], {pr: {body}});
    assert.match(res.error, /human review/i);
    assert.equal(res.error.includes('license and third-party confirmation'), missingLicense);
    assert.doesNotMatch(res.error, /AI disclosure/);
    assert.deepEqual(res.calls, ['get', 'files']);
  }
});
test('both human declarations and exactly one AI choice are required', async () => {
  for (const body of [template, '', complete.replace('[x] I have', '[ ] I have'),
    complete.replace('[x] I can', '[ ] I can'), complete.replace('[ ] `AI-Assisted`', '[x] `AI-Assisted`'),
    complete.replace('the entire change, checked the result and removed private data.', 'the title.'),
    complete.replace(' and have identified third-party material.', '.'),
    '<!-- ' + complete.replace(/<!--.*?-->/g, '') + ' -->']) {
    assert.equal((await check([file('README.md')], {pr: {body}})).pass, false);
  }
});
test('examples cannot supply the checklist or an issue reference', async () => {
  for (const marker of ['```', '~~~~']) {
    const example = marker + 'markdown\n' + complete + '\n' + marker;
    assert.match((await check([file('README.md')], {pr: {body: example}})).error, /human review/);
    const body = example + '\n' + complete.replace('Refs #42', '');
    assert.ok((await check([file(sdk + 'README.md')], {pr: {body}})).pass);
    assert.match((await check([file('tests/test_new.py')], {pr: {body}})).error, /Link the agreed issue/);
  }
});
test('reject stale, partial, executable and non-file metadata', async () => {
  for (const options of [{pr: {base: {ref: 'other'}}}, {current: {changed_files: 2}}, {current: {changed_files: 101}},
    {current: {head: {sha: base}}}, {latest: {body: 'changed'}}, {latest: {state: 'closed'}},
    {latest: {base: {ref: 'main', sha: head}}}, {truncated: true}, {entry: {mode: '120000'}},
    {entry: {mode: '100755'}}, {entry: {type: 'commit'}}, {entry: {sha: base}}]) {
    assert.equal((await check([file('README.md')], options)).pass, false);
  }
  assert.equal((await check([file('README.md'), file('README.md')])).pass, false);
  assert.equal((await check([])).pass, false);
});
