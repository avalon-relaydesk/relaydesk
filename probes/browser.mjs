// Chrome DevTools pipe drives the real page. All task input is synthetic.
import assert from 'node:assert/strict';
import {createHash} from 'node:crypto';
import {spawn} from 'node:child_process';
import {mkdtemp, mkdir, readFile, readdir, rm, writeFile} from 'node:fs/promises';
import {tmpdir} from 'node:os';
import path from 'node:path';
import {setTimeout as delay} from 'node:timers/promises';

const [url = 'http://127.0.0.1:8765', tokenFile = '.relay/tokens/owner', screenshots] = process.argv.slice(2);
if (!['127.0.0.1', 'localhost'].includes(new URL(url).hostname)) throw Error('Use a loopback development relay');
const temp = await mkdtemp(path.join(tmpdir(), 'relaydesk-browser-'));
const download = path.join(temp, 'download');
await mkdir(download);
const chrome = spawn(process.env.RELAY_CHROME || 'google-chrome', [
  '--headless=new', '--remote-debugging-pipe', '--disable-sync', '--no-first-run', '--disable-background-networking',
  '--disable-dev-shm-usage', '--user-data-dir=' + path.join(temp, 'profile'), 'about:blank',
], {stdio: ['ignore', 'ignore', 'ignore', 'pipe', 'pipe']});

let pending = new Map(), nextId = 1, buffer = '';
chrome.stdio[4].setEncoding('utf8');
chrome.stdio[4].on('data', chunk => {
  buffer += chunk;
  for (let boundary; (boundary = buffer.indexOf('\0')) >= 0;) {
    const frame = JSON.parse(buffer.slice(0, boundary));
    buffer = buffer.slice(boundary + 1);
    if (!pending.has(frame.id)) continue;
    const complete = pending.get(frame.id);
    pending.delete(frame.id);
    if (frame.error) complete.reject(Error(frame.error.message));
    else complete.resolve(frame.result);
  }
});
function call(method, params = {}, sessionId) {
  const id = nextId++;
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => { pending.delete(id); reject(Error('Timeout: ' + method)); }, 12000);
    pending.set(id, {
      resolve: v => { clearTimeout(timer); resolve(v); },
      reject: e => { clearTimeout(timer); reject(e); },
    });
    chrome.stdio[3].write(JSON.stringify({method, params, id, sessionId}) + '\0');
  });
}
function onBrowserFailure() {
  for (const p of pending.values()) p.reject(Error('Cannot connect to the isolated Chrome process'));
}
chrome.on('error', onBrowserFailure);
chrome.stdio[3].on('error', onBrowserFailure);
chrome.stdio[4].on('error', onBrowserFailure);
chrome.on('exit', () => { for (const p of pending.values()) p.reject(Error('Chrome exited')); });
async function until(check, note, ms = 16000) {
  const end = Date.now() + ms;
  do { if (await check()) return; await delay(200); } while (Date.now() < end);
  throw Error('Timed out waiting for ' + note);
}

try {
  const {targetId} = await call('Target.createTarget', {url:'about:blank'});
  const {sessionId} = await call('Target.attachToTarget', {targetId, flatten:true});
  const cmd = (method, params) => call(method, params, sessionId);
  const js = async expression => {
    const reply = await cmd('Runtime.evaluate', {expression, returnByValue:true, awaitPromise:true});
    if (reply.exceptionDetails) throw Error('Page evaluation failed: ' + reply.exceptionDetails.text);
    return reply.result.value;
  };
  const click = sel => js('document.querySelector(' + JSON.stringify(sel) + ').click()');
  const fill = (sel, value) => js('document.querySelector(' + JSON.stringify(sel) + ').value=' + JSON.stringify(value));
  const visible = sel => js('Boolean(document.querySelector(' + JSON.stringify(sel) + ')?.getClientRects().length)');
  const waitFor = (sel, ms) => until(() => visible(sel), sel, ms);
  const taskStatus = async status => waitFor('.task-panel .status-' + status, 205000);
  const screen = async (file) => {
    if (!screenshots) return;
    await mkdir(screenshots, {recursive:true});
    const {data} = await cmd('Page.captureScreenshot', {format:'png'});
    await writeFile(path.join(screenshots, file), Buffer.from(data, 'base64'));
  };
  await call('Browser.setDownloadBehavior', {behavior:'allow', downloadPath:download});
  await cmd('Emulation.setDeviceMetricsOverride', {width:1440, height:1024, deviceScaleFactor:1, mobile:false});
  await cmd('Page.navigate', {url});
  await waitFor('#token');
  await fill('#token', (await readFile(tokenFile, 'utf8')).trim());
  await click('#signin button');
  await waitFor('#new-thread');
  await click('#new-thread');
  const consultation = process.env.RELAY_TEST_CONSULT === '1';
  const title = (consultation ? 'Codex 与 Expert · 版本会商 ' : '网页联调 · 版本核验 ') + new Date().toLocaleTimeString('zh-CN', {hour12:false});
  await fill('#new-title', title);
  await click('#thread-form button.primary');
  await until(() => js('document.querySelector("#thread-title").textContent===' + JSON.stringify(title)), 'new thread');
  await fill('#target', 'backend');
  await fill('#body', '请在这里讨论测试版本。');
  await click('#send');
  await waitFor('.event');
  assert.equal(await js('document.querySelectorAll(".task-panel").length'), 0);
  if (process.env.RELAY_TEST_OWNER_CHAT === '1') {
    assert.ok(await js("document.querySelector('#members').textContent.includes('机主')"));
    await click('.quote-action');
    await fill('#target', 'backend');
    await js("document.querySelector('#target').dispatchEvent(new Event('change'))");
    await waitFor('#chat-intent');
    await fill('#chat-intent', 'question');
    await js("document.querySelector('#chat-intent').dispatchEvent(new Event('change'))");
    await waitFor('#chat-hint');
    await fill('#body', '请根据我引用的讨论核对测试版本。');
    await click('#send');
    await taskStatus('succeeded');
    const result = await js(`fetch('/api/threads/' + new URL(location.href).searchParams.get('thread')).then(r=>r.json()).then(t=>({
      author:t.messages[0].actor, quoted:t.tasks[0].parent_id===t.messages[0].id,
      text:t.tasks[0].context, answer:t.messages.find(m=>m.kind==='succeeded')?.actor}))`);
    assert.equal(result.author, 'owner');
    assert.equal(result.answer, 'backend');
    assert.ok(result.quoted && result.text.includes('请在这里讨论测试版本。'));
    assert.equal(await visible('#reply-preview'), false);
    console.log('owner message, quoted question and attributed reply verified');
  } else if (consultation) {
    await click('#task-tab');
    await click('#sample-fill');
    await fill('#task-kind', 'consult');
    await js("document.querySelector('#task-kind').dispatchEvent(new Event('change'))");
    await waitFor('#peer');
    await fill('#peer', 'expert');
    await fill('#body', '核对服务端已发布的版本和客户端要求的最低版本，两者是否相容？');
    await fill('#acceptance', '说明双方各自核对的数据和相容性结论。');
    await click('#send');
    await until(() => js('document.querySelectorAll(".task-panel .status-succeeded").length === 3'),
      'two-agent consultation', 590000);
    const result = await js(`fetch('/api/threads/' + new URL(location.href).searchParams.get('thread'))
      .then(r => r.json()).then(t => ({thread:t.id, turns:t.messages.filter(m => m.kind==='succeeded')
        .map(m => ({actor:m.actor, id:m.id, text:m.text, at:m.at})), task:t.tasks.find(x=>x.discussion.stage==='summary').id}))`);
    assert.deepEqual(result.turns.map(m => m.actor), ['backend','expert','backend']);
    await cmd('Emulation.setDeviceMetricsOverride', {width:390, height:844, deviceScaleFactor:1, mobile:true});
    assert.ok(await js('document.documentElement.scrollWidth<=window.innerWidth'), 'mobile width overflow');
    console.log(JSON.stringify(result));
  } else {
    const dispatch = async (hint, action = 'inspect') => {
      await click('#task-tab');
      await click('#sample-fill');
      await fill('#hint', hint);
      await fill('#action', action);
      await click('#send');
    };
    await dispatch('需要澄清的样例别名');
    await taskStatus('clarification');
    await fill('.task-panel input', 'relay-sample');
    await click('.task-panel form button');
    await taskStatus('succeeded');
    await waitFor('.receipt button');
    assert.ok((await js('document.querySelector(".receipt").textContent')).includes('0.1.0'));
    await click('.receipt button');
    await until(async () => (await readdir(download)).includes('relay-fixture.json'), 'download');
    const body = await readFile(path.join(download, 'relay-fixture.json'));
    const sha = createHash('sha256').update(body).digest('hex');
    assert.equal(JSON.parse(body).version, '0.1.0');
    assert.ok((await js('document.querySelector(".receipt").textContent')).includes(sha));
    await js('document.querySelector(".receipt").scrollIntoView({block:"center"})');
    await screen('thread.png');
    await dispatch('relay-sample', 'release');
    await taskStatus('decision');
    assert.match(await js('document.querySelector(".task-panel").textContent'), /生产发布.*v1/);
    await js('document.querySelectorAll(".task-panel .choice button")[1].click()');
    await taskStatus('failed');
    await waitFor('.event .status-declined');
    assert.ok(await js('new URL(location.href).searchParams.has("thread")'));
    await cmd('Page.reload', {ignoreCache:true});
    await until(() => js('document.querySelector("#thread-title")?.textContent===' + JSON.stringify(title)), 'thread permalink');
    await cmd('Emulation.setDeviceMetricsOverride', {width:390, height:844, deviceScaleFactor:1, mobile:true});
    assert.ok(await js('document.documentElement.scrollWidth<=window.innerWidth'), 'mobile width overflow');
    await js('window.scrollTo(0,0)');
    await screen('mobile.png');
    const timeline = await js('Array.from(document.querySelectorAll(".event .pill"),n=>n.textContent)');
    const adapter = await js('Array.from(document.querySelectorAll(".receipt dt")).find(x=>x.textContent==="执行器").nextElementSibling.textContent');
    await click('#logout');
    await waitFor('#token');
    assert.equal(await js('fetch("/api/threads").then(x=>x.status)'), 401);
    console.log(JSON.stringify({title,adapter,timeline,download_sha256:sha,mobile_width:390,thread_permalink:true,logout_status:401}, null, 2));
  }
} finally {
  const exited = new Promise(resolve => chrome.once('exit', resolve));
  if (chrome.exitCode === null && chrome.signalCode === null) {
    await call('Browser.close').catch(() => chrome.kill());
    await Promise.race([exited, delay(2000)]);
  }
  await rm(temp, {recursive:true, force:true, maxRetries:5});
}
