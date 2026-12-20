'use strict';
// Run with Node 22+, Playwright and Chrome. Only the disposable fixture receives model requests.
const path = require('node:path');
const fs = require('node:fs');
const os = require('node:os');
const {spawn} = require('node:child_process');
const {createInterface} = require('node:readline');
const {once} = require('node:events');
const assert = require('node:assert/strict');
const {setTimeout: delay} = require('node:timers/promises');
const root = path.resolve(__dirname, '..');
const output = path.resolve(process.argv[2] || path.join(os.tmpdir(),'avalon-fingerprint-review'));
const windows = process.platform === 'win32';
const python = process.env.PYTHON || (windows ? path.join(root,'.venv','Scripts','python.exe') : 'python3');
const pw = require('playwright');
async function run() {
  fs.mkdirSync(output, {recursive:true});
  const child = spawn(python,['-I','-B','-X','utf8',path.join(__dirname,'fingerprint_fixture.py')],
    {cwd:root, windowsHide:true, stdio:['pipe','pipe','inherit']});
  const exit = once(child,'exit');
  let browser, page;
  const errors = [];
  const snap = name => page.screenshot({path:path.join(output,name+'.png'), animations:'disabled'});
  try {
    const reader = createInterface({input:child.stdout});
    const [raw] = await Promise.race([once(reader,'line'),exit.then(() => {throw Error('fixture exited');})]);
    const info = JSON.parse(raw);
    assert.match(info.url,/^http:\/\/127\.0\.0\.1:\d+$/);
    const relative = path.relative(fs.realpathSync(os.tmpdir()),fs.realpathSync(info.owner));
    assert.match(relative,/^avalon-fingerprint-[\w-]+[\\/]\.relay[\\/]tokens[\\/]owner$/);
    browser = await pw.chromium.launch({channel:'chrome',headless:true,args:['--disable-background-networking']});
    const ctx = await browser.newContext({locale:'zh-CN',viewport:{width:1450,height:930}});
    page = await ctx.newPage();
    page.setDefaultTimeout(13000);
    page.on('pageerror', e => errors.push(e.message));
    page.on('response', r => {
      if (r.status() >= 400 && new URL(r.url()).pathname.includes('/gateway/')) errors.push(r.status()+' '+new URL(r.url()).pathname);
    });
    const find = selector => page.locator(selector);
    const click = selector => find(selector).click();
    const fp = '#gw-panel-fingerprint';
    const data = () => page.evaluate(() => api('/gateway/fingerprint'));
    const requestCount = () => page.evaluate(async () => (await api('/gateway/usage')).summary.total_requests);
    await page.goto(info.url+'/?view=gateway&gatewayTab=fingerprint');
    await find('#token').fill(fs.readFileSync(info.owner,'utf8').trim());
    await click('#signin button[type=submit]');
    await find('.fp-entry[open] .fp-chain').first().waitFor();
    assert.match(await find(fp).innerText(), /关键参数变化/);
    await find('#gw-tab-fingerprint.fp-alert').waitFor();
    assert.equal(await requestCount(),13);
    await snap('01-receipts');
    await click('#fp-test');
    await find('#fp-target').selectOption('0');
    await find('#fp-start').waitFor();
    assert.equal(await find('#fp-start').isDisabled(),true);
    await snap('02-manual');
    async function start() {
      await click('#fp-consent');
      await click('#fp-start');
      await find('.fp-job progress').waitFor();
    }
    await start();
    await find('.fp-reports .fp-entry').first().waitFor();
    let snapshot = await data();
    assert.equal(snapshot.history[0].passed,8,JSON.stringify(snapshot.history[0]));
    assert.equal(await requestCount(),21);
    assert.equal(snapshot.history[0].reported,8);
    await snap('03-report');
    await click('.fp-reports .fp-actions button');
    assert.ok(await find('#fp-reference').inputValue());
    await start();
    await find('.fp-reports .fp-entry').first().waitFor();
    snapshot = await data();
    assert.equal(snapshot.history[0].comparison.delta,0);
    assert.notEqual(snapshot.history[0].alias,snapshot.history[1].alias);
    await click('#fp-test');
    await click('#fp-suite-deep');
    await start();
    await click('.fp-job button');
    await find('.fp-reports .fp-entry').first().waitFor();
    snapshot = await data();
    assert.equal(snapshot.history[0].state,'cancelled');
    const stopped = await requestCount();
    await delay(500);
    assert.equal(await requestCount(),stopped);
    await click('#fp-test');
    await find('#fp-target').selectOption('0');
    await click('#fp-suite-ability');
    await find('#fp-effort').selectOption('high');
    await start();
    await find('.fp-reports .fp-entry').first().waitFor({timeout:45000});
    snapshot = await data();
    assert.equal(snapshot.history[0].passed,22,JSON.stringify(snapshot.history[0]));
    assert.equal(snapshot.history[0].checks.code.passed,2);
    assert.equal(snapshot.history[0].effort,'high');
    assert.equal(await requestCount(),stopped + 24);
    await click('#theme-toggle');
    await find('html[data-color-scheme="light"]').waitFor();
    await snap('09-ability-light');
    await click('#theme-toggle');
    await find('html[data-color-scheme="dark"]').waitFor();
    const deep = process.argv.includes('--deep');
    if (deep) {
      for (let i = 0; i < 2; i++) {
        if (i === 0) {
          await click('#fp-test');
          await find('#fp-target').selectOption('0');
          await click('#fp-suite-deep');
        } else {
          await find('.fp-reports .fp-actions button').first().click();
          assert.ok(await find('#fp-reference').inputValue());
        }
        await start();
        await find('.fp-reports .fp-entry').first().waitFor({timeout:120000});
        snapshot = await data();
        const current = snapshot.history[0];
        assert.equal(current.state,'complete',JSON.stringify(current));
        assert.equal(current.sent,120);
        assert.equal(current.valid,120);
        assert.equal(current.mismatched,i*120);
        assert.equal(await requestCount(),stopped + 24 + 120*(i+1));
      }
      assert.equal(snapshot.history[0].comparison.verdict,'drift');
      assert.equal(snapshot.history[0].comparison.jsd,0.5);
      assert.equal(snapshot.history[0].comparison.p,0.001);
      assert.match(await find('.fp-reports .fp-entry').first().innerText(), /120 次回报型号/);
      await snap('07-deep');
    }
    await click('#fp-receipts');
    await find('.fp-entry[open] .fp-chain').first().waitFor();
    assert.equal(await find('.fp-tick').count(),13);
    await click('#fp-probes');
    await find('.fp-entry[open] .fp-chain').first().waitFor();
    assert.equal(await find('.fp-tick').count(),Math.min(await requestCount(),60));
    await click('#fp-probes');
    await find('.fp-entry[open] .fp-chain').first().waitFor();
    assert.equal(await find('.fp-tick').count(),13);
    await page.setViewportSize({width:390,height:844});
    await snap('04-narrow');
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth),true);
    await click('#fp-test');
    await snap('05-narrow-form');
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth),true);
    await page.setViewportSize({width:1450,height:930});
    await click('#gw-privacy-toggle');
    await find('#gw-panel-fingerprint .fp-hint').first().waitFor();
    assert.doesNotMatch(await find(fp).innerText(), /studio|标准|对照/);
    assert.equal(await find('#gw-tab-fingerprint.fp-alert').count(),0);
    await click('#gw-privacy-toggle');
    await find('#fp-receipts').waitFor();
    await click('[data-gateway-tab="overview"]');
    await page.locator('.gw-pool-card').filter({hasText:'studio'}).first().getByText('模型指纹',{exact:true}).click();
    await find('#fp-start').waitFor();
    await click('[data-gateway-tab="activity"]');
    await find('.fp-link').first().click();
    await find('.fp-evidence').first().waitFor();
    await click('[data-gateway-tab="providers"]');
    await find('#gw-panel-providers').getByText('模型指纹',{exact:true}).first().click();
    await find('#fp-target').waitFor();
    await click('#fp-receipts');
    await find('.fp-entry[open]').first().getByText('设置路由保护',{exact:true}).click();
    await find('#gw-quality-guard').selectOption('strict');
    await page.getByText('保存路由更改',{exact:true}).click();
    await find('#gw-quality-guard').waitFor({state:'hidden'});
    await page.waitForFunction(async () => (await api('/gateway/fingerprint')).nodes.some(n => n.guard === 'strict'));
    await find('.fp-entry[open]').first().getByText('设置路由保护',{exact:true}).click();
    await find('#gw-quality-guard').waitFor();
    assert.equal(await find('#gw-quality-guard').inputValue(),'strict');
    await snap('06-route-guard');
    await page.goto(info.url+'/?view=extensions&extensionTab=builtin');
    await find('[data-plugin="model_fingerprint"] button').waitFor();
    await snap('08-builtin');
    await find('[data-plugin="model_fingerprint"] button').click();
    await find('#fp-receipts').waitFor();
    assert.deepEqual(errors,[]);
    const result = once(reader,'line');
    child.stdin.end(JSON.stringify({count:await requestCount()})+'\n');
    const [reply] = await Promise.race([result,exit.then(() => {throw Error('fixture verification failed');})]);
    const verified = JSON.parse(reply);
    assert.equal(verified.guard,422);
    console.log('Verified '+verified.count+' actual loopback provider requests and no outbound call on guarded loss.');
    console.log('PASS · real HTTP and Chrome · quick 8/8 × 2, ability 22/24, baseline, cancellation, narrow UI, privacy, routes, activity, providers, strict reload, plugins');
  } catch (error) {
    console.error(errors);
    if (page && !page.isClosed() && !await page.locator('#token:visible').count())
      await page.screenshot({path:path.join(os.tmpdir(), 'avalon-fingerprint-failure.png')});
    throw error;
  } finally {
    if (browser) await browser.close();
    if (!child.stdin.writableEnded) child.stdin.end();
    await exit;
  }
}
run().catch(error => {console.error(error);process.exitCode=1;});
