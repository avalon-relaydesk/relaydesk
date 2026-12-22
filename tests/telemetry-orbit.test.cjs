'use strict';

const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const rail = fs.readFileSync(require.resolve('../web/telemetry-rail.js'), 'utf8');
const script = rail.split('// BEGIN TELEMETRY ORBIT')[1].split('// END TELEMETRY ORBIT')[0];
const loaded = () => new Promise(resolve => setImmediate(resolve));
const agent = (id, extra) => ({
  id, name: 'Unit ' + id, origin_type: 'local', role: 'agent', online: true,
  node_id: 'here', canonical_address: id + '@here', ...extra,
});
const roster = members => ({ok: true, local_node: {node_id: 'here', members}});
const peer = (host, members, online = true) => ({
  node_id: host, display_name: host, status: online ? 'online' : 'offline', online,
  members: members.map(m => ({
    ...agent(m.id), origin_type: 'federated', host_node_id: host, node_id: host,
    canonical_address: m.id + '@' + host, ...m,
  })),
});
const nodeIds = orbit => Array.from(orbit.getSnapshot().nodes, n => n.id).sort();
const ok = body => ({ok: true, json: async () => body});

function setup({graphics = true, reduced = false} = {}) {
  const events = new EventTarget(), document = new EventTarget();
  const timers = new Map(), frames = new Map();
  const requests = [], changes = [], arcs = [], lines = [];
  const origin = Date.parse('2026-01-01T09:30:12.750Z');
  let serial = 0;
  const env = {
    now: origin, connected: true, epoch: 1, me: {id: 'owner'}, requests, changes,
    document, frames, timers, arcs, lines, window: events,
    response: ok(roster([agent('a'), agent('b')])),
  };
  const noop = () => {};
  const ctx = {
    setTransform: noop, beginPath: noop, moveTo: noop, closePath: noop, stroke: noop, fill: noop,
    clearRect() { arcs.length = 0; lines.length = 0; },
    createLinearGradient() { return {addColorStop: noop}; },
    arc(x, y, r) { arcs.push([x, y, r]); },
    lineTo(x, y) { lines.push([x, y]); },
  };
  env.canvas = {
    getContext: () => graphics ? ctx : null,
    getBoundingClientRect: () => ({left: 10, top: 20, width: 216, height: 60}),
  };
  events.avalonAppBridge = {getMe: () => env.me, getGeneration: () => env.epoch};
  events.avalonSseState = {getDiagnostics: () => ({connected: env.connected})};
  events.matchMedia = () => ({matches: reduced});
  const context = vm.createContext({
    window: events, document, AbortController, setTimeout, clearTimeout,
    Date: class extends Date { static now() { return env.now; } },
    performance: {now: () => env.now - origin},
    setInterval: fn => timers.set(++serial, fn) && serial,
    clearInterval: id => timers.delete(id),
    requestAnimationFrame: fn => frames.set(++serial, fn) && serial,
    cancelAnimationFrame: id => frames.delete(id),
    async fetch(path, options) {
      requests.push({path, options});
      return env.response;
    },
  });
  env.load = () => vm.runInContext(script, context);
  env.load();
  env.mount = preferences => events.AvalonTelemetryOrbit.mount(env.canvas, {preferences, onChange: s => changes.push(s)});
  env.tick = async ms => {
    env.now += ms;
    for (const fn of timers.values()) fn();
    await loaded();
  };
  env.paint = ms => {
    env.now += ms;
    const callbacks = [...frames.values()];
    frames.clear();
    callbacks.forEach(callback => callback(env.now - origin));
  };
  env.emit = (topic, payload) => {
    const ev = new Event('avalon:saber-signal');
    ev.detail = {topic, payload};
    events.dispatchEvent(ev);
  };
  env.msg = (id, fields = {}) => env.emit('message.created', {
    thread_id: 't', message_id: id, actor: 'a', target: 'b', ...fields,
  });
  return env;
}

test('private handoffs travel in both directions without inventing online members', async () => {
  const x = setup();
  x.me.is_owner = true;
  const orbit = x.mount();
  await loaded();
  const fire = (key, direction, when = x.now) => {
    const e = new Event('avalon:origin-transfer');
    e.detail = {key, direction, when};
    x.window.dispatchEvent(e);
  };
  fire('a', 'out');
  fire('a', 'out');
  fire('b', 'in', x.now - 7000);
  assert.equal(orbit.getSnapshot().rows.length, 1);
  x.paint(750);
  const packet = () => x.arcs.find(a => a[2] === 1.55)[0];
  assert.ok(packet() < 54);
  x.paint(1400);
  assert.ok(packet() > 54);
  x.paint(1400);
  fire('c', 'in');
  x.paint(750);
  assert.ok(packet() > 54);
  x.paint(1400);
  assert.ok(packet() < 54);
  assert.deepEqual(nodeIds(orbit), ['a', 'b']);
  fire('d', 'owner');
  assert.equal(orbit.getSnapshot().rows[0].a.name, '机主');
  x.me.is_owner = false;
  fire('other', 'in');
  assert.equal(orbit.getSnapshot().rows.length, 3);
  orbit.destroy();
  assert.equal(x.frames.size, 0);
});

test('only authenticated local online agents appear, with 09 frame geometry and scaled picking', async () => {
  const e = setup();
  e.response = ok(roster([
    agent('e'), agent('b'), agent('d'), agent('a', {display_name: '成员甲'}), agent('c'),
    agent('f', {online: false}), agent('g', {role: 'user'}), agent('h', {origin_type: 'cloud'}),
    agent('i', {host_node_id: 'other'}), agent('j', {online: 'true'}), agent('k'), agent('k'),
  ]));
  const orbit = e.mount();
  assert.equal(orbit.getSnapshot().online, false);
  await loaded();
  assert.equal(e.requests.length, 1);
  const {path, options} = e.requests[0];
  assert.equal(path, '/api/roster');
  assert.equal(options.method ?? 'GET', 'GET');
  assert.equal(options.body, undefined);
  assert.equal(options.credentials, 'same-origin');
  assert.equal(options.cache, 'no-store');
  const {nodes, online} = e.changes.at(-1);
  assert.equal(online, true);
  assert.equal(nodes.length, 5);
  assert.equal(nodes[0].name, '成员甲');
  assert.equal(new Set(nodes.map(n => n.color)).size, 5);
  assert.equal(e.canvas.width, 432);
  assert.equal(e.canvas.height, 120);
  for (const [i, x] of [15, 31, 54, 77, 93].entries()) {
    assert.equal(orbit.pick(10 + x * 2, 20 + (i % 2 ? 11 : 49)), 'abcde'[i]);
  }
  assert.equal(orbit.pick(72, 19), '');
  assert.equal(orbit.pick(118, 50), '');
  orbit.focus('b');
  assert.ok(e.arcs.some(([x, y, r]) => x === 31 && y === 5.5 && r === 5.1));
  orbit.focus('');
  assert.equal(e.frames.size, 0);
  orbit.destroy();
});

test('live directed events only, UTC millisecond timestamps, local canonical addresses and no content', async () => {
  const e = setup();
  const orbit = e.mount();
  const timestamp = new Date(Math.floor(e.now / 1000) * 1000).toISOString();
  e.msg('m1', {actor: 'a@here', timestamp, text: 'private text'});
  await loaded();
  e.msg('m1');
  e.msg('old', {timestamp: new Date(e.now - 1000).toISOString()});
  for (const fields of [
    {target: null, target_actor: 'b'}, {target: 'a@here'}, {actor: 'owner'}, {actor: 'unknown'},
    {target: 'b@remote'}, {from_federation: true}, {from_sync: true}, {origin_node_id: 'elsewhere'},
    {thread_id: ''}, {message_id: ''}, {target: ['b']}, {timestamp: 'bad'},
  ]) e.msg('bad', fields);
  e.emit('task.updated', {thread_id: 't', actor: 'b', target: 'a', task_id: 'ignored'});
  assert.equal(e.changes.length, 1);
  e.emit('task.created', {thread_id: 't', actor: 'b', target: 'a@here', task_id: 'm1'});
  const snap = orbit.getSnapshot();
  assert.equal(snap.rows.length, 2);
  assert.equal(snap.rows[1].kind, '消息');
  assert.equal(snap.rows[1].when, Date.parse(timestamp));
  assert.equal(snap.rows[0].a.id, 'b');
  assert.equal(snap.rows[0].b.id, 'a');
  assert.equal(snap.rows[0].kind, '派单');
  assert.equal(snap.rows[0].when, e.now);
  assert.doesNotMatch(JSON.stringify(snap), /private text|thread_id|message_id|canonical_address/);
  assert.equal(e.frames.size, 1);
  e.paint(680);
  assert.ok(e.lines.some(([, y]) => y === 15));
  assert.ok(e.lines.some(([, y]) => y === 10.5));
  assert.equal(e.arcs.filter(([, , r]) => r === 3.55).length, 2);
  e.paint(2000);
  assert.equal(e.frames.size, 0);
  await e.tick(10000);
  e.msg('replay', {timestamp: new Date(e.now - 9000).toISOString()});
  assert.equal(orbit.getSnapshot().rows.length, 2);
  orbit.destroy();
});

test('repeated module loads and remounts retire stale requests, timers, frames and listeners', async () => {
  const e = setup();
  let resolveOld;
  e.response = new Promise(resolve => { resolveOld = resolve; });
  const old = e.mount();
  e.load();
  e.response = ok(roster([agent('a'), agent('b')]));
  const orbit = e.mount();
  assert.equal(e.requests[0].options.signal.aborted, true);
  resolveOld(ok(roster([agent('x')])));
  await loaded();
  assert.equal(e.timers.size, 1);
  assert.equal(e.changes.length, 1);
  assert.equal(old.getSnapshot().nodes.length, 0);
  e.msg('one');
  assert.equal(e.changes.length, 2);
  orbit.destroy();
  orbit.destroy();
  assert.equal(e.timers.size, 0);
  assert.equal(e.frames.size, 0);
  e.msg('two');
  assert.equal(e.changes.length, 2);
});

test('presence bursts coalesce, disconnected SSE degrades, offline members and expired sessions disappear', async () => {
  const e = setup({graphics: false});
  const orbit = e.mount();
  await loaded();
  for (let i = 0; i < 20; i++) e.emit('presence.seen', {actor: 'a'});
  e.connected = false;
  await e.tick(2000);
  assert.equal(e.requests.length, 1);
  assert.equal(e.changes.at(-1).online, false);
  e.connected = true;
  e.response = ok(roster([agent('a'), agent('b', {online: false})]));
  await e.tick(2000);
  assert.equal(e.requests.length, 2);
  assert.equal(e.changes.at(-1).online, true);
  assert.equal(e.changes.at(-1).nodes.length, 1);
  e.msg('gone');
  assert.equal(orbit.getSnapshot().rows.length, 0);
  e.response = {ok: false, status: 401};
  await e.tick(20000);
  assert.equal(orbit.getSnapshot().nodes.length, 0);
  assert.equal(orbit.getSnapshot().online, false);
  assert.equal(e.frames.size, 0);
  orbit.destroy();
});

test('native hide, document hide, resume and account changes skip replay and clear visible history', async () => {
  const e = setup({reduced: true});
  const orbit = e.mount();
  await loaded();
  e.msg('before');
  e.paint(500);
  assert.ok(e.lines.length);
  assert.equal(e.arcs.filter(([, , r]) => r === 3.55).length, 0);
  e.window.__avalonWindowVisible = false;
  await e.tick(25000);
  assert.equal(e.requests.length, 1);
  assert.equal(e.frames.size, 0);
  e.msg('hidden');
  assert.equal(orbit.getSnapshot().rows.length, 0);
  e.window.__avalonWindowVisible = true;
  await e.tick(2000);
  e.msg('before');
  e.msg('replayed', {timestamp: new Date(e.now - 2000).toISOString()});
  assert.equal(orbit.getSnapshot().rows.length, 0);
  for (let i = 0; i < 70; i++) e.msg('after-' + i);
  assert.equal(orbit.getSnapshot().rows.length, 60);
  e.document.hidden = true;
  e.document.dispatchEvent(new Event('visibilitychange'));
  assert.equal(orbit.getSnapshot().rows.length, 0);
  e.me = null;
  e.epoch++;
  e.document.hidden = false;
  await e.tick(30000);
  assert.equal(e.requests.length, 2);
  assert.equal(orbit.getSnapshot().nodes.length, 0);
  orbit.destroy();
});

test('device selection and layout changes reuse the roster and keep same-named agents distinct', async () => {
  const e = setup();
  e.response = ok({...roster([agent('a')]), federated_nodes: [
    peer('linux', [
      {id: 'a'}, {id: 'b', online: false}, {id: 'c', host_node_id: 'other'},
      {id: 'd', role: 'user'}, {id: 'e'}, {id: 'e'},
    ]),
    peer('mac', [{id: 'a'}]),
  ]});
  const orbit = e.mount();
  await loaded();
  const all = ['a', 'a@linux', 'a@mac'];
  assert.deepEqual(nodeIds(orbit), all);
  const {mode, layout, devices} = orbit.getSnapshot();
  assert.equal(mode, 'auto');
  assert.equal(layout, 'stack');
  assert.deepEqual(Array.from(devices, d => d.id).sort(), ['here', 'linux', 'mac']);
  assert.ok(devices.find(d => d['local'] && d.id === 'here'));
  assert.ok(devices.find(d => !d['local'] && d.id === 'linux' && d.online));

  orbit.setPreferences({mode: 'split', hidden: ['mac']});
  assert.equal(e.changes.at(-1).layout, 'split');
  assert.deepEqual(nodeIds(orbit), ['a', 'a@linux']);
  orbit.setPreferences({mode: 'local', hidden: []});
  assert.deepEqual(nodeIds(orbit), ['a']);
  assert.equal(orbit.getSnapshot().layout, 'local');
  e.msg('hidden', {target: 'a@linux'});
  assert.equal(orbit.getSnapshot().rows.length, 0);
  orbit.setPreferences({mode: 'stack', hidden: ['linux']});
  assert.deepEqual(nodeIds(orbit), ['a', 'a@mac']);
  assert.equal(orbit.getSnapshot().mode, 'stack');
  orbit.setPreferences({mode: 'auto', hidden: ['linux', 'mac']});
  assert.equal(orbit.getSnapshot().layout, 'local');
  orbit.setPreferences({mode: 'auto', hidden: []});
  assert.deepEqual(nodeIds(orbit), all);
  assert.equal(orbit.getSnapshot().layout, 'stack');
  assert.equal(e.requests.length, 1);
  orbit.destroy();
});

test('a peer going offline collapses the layout and rejoining restores the requested grouping', async () => {
  const e = setup();
  const presence = online => ok({...roster([agent('a')]), federated_nodes: [
    peer('linux', [{id: 'b'}], online),
  ]});
  e.response = presence(true);
  const orbit = e.mount({mode: 'split', hidden: []});
  await loaded();
  assert.equal(orbit.getSnapshot().layout, 'split');
  e.response = presence(false);
  await e.tick(20000);
  assert.deepEqual(nodeIds(orbit), ['a']);
  assert.equal(orbit.getSnapshot().mode, 'split');
  assert.equal(orbit.getSnapshot().layout, 'local');
  e.msg('offline', {target: 'b@linux'});
  assert.equal(orbit.getSnapshot().rows.length, 0);
  e.response = presence(true);
  await e.tick(20000);
  assert.equal(orbit.getSnapshot().layout, 'split');
  assert.deepEqual(nodeIds(orbit), ['a', 'b@linux']);
  assert.equal(orbit.getSnapshot().rows.length, 0);
  orbit.destroy();
});

test('three local and five remote agents remain individually pickable in both compact layouts', async () => {
  const e = setup();
  const local = ['a', 'b', 'c'], remote = ['a', 'b', 'c', 'd', 'e'];
  e.response = ok({...roster(local.map(id => agent(id))), federated_nodes: [
    peer('linux', remote.map(id => ({id}))),
  ]});
  const orbit = e.mount();
  await loaded();
  for (const mode of ['stack', 'split']) {
    orbit.setPreferences({mode, hidden: []});
    const hits = [new Set(), new Set()];
    for (const [x, y] of e.arcs) {
      const id = orbit.pick(10 + x * 2, 20 + y * 2);
      if (id) hits[Number(mode === 'stack' ? y > 15 : x > 54)].add(id);
    }
    assert.deepEqual([...hits[0]].sort(), local);
    assert.deepEqual([...hits[1]].sort(), remote.map(id => id + '@linux'));
    assert.equal(e.canvas.width, 432);
    assert.equal(e.canvas.height, 120);
    assert.equal(orbit.getSnapshot().rows.length, 0);
  }
  orbit.destroy();
});

test('scaled picking and vertical transfers resolve the precise host while excluding sync replays', async () => {
  const e = setup();
  e.response = ok({...roster([agent('a')]), federated_nodes: [peer('linux', [{id: 'a'}])]});
  const orbit = e.mount();
  await loaded();
  const x = 10 + 54 * 2;
  assert.equal(orbit.pick(x, 20 + 5.5 * 2), 'a');
  assert.equal(orbit.pick(x, 20 + 24.5 * 2), 'a@linux');
  e.msg('wrong-host', {target: 'a@other'});
  e.msg('history', {target: 'a@linux', from_sync: true});
  e.msg('across', {target: 'a@linux', text: 'ignored body'});
  e.msg('across', {target: 'a@linux'});
  const {rows} = orbit.getSnapshot();
  assert.equal(rows.length, 1);
  assert.equal(rows[0].a.id, 'a');
  assert.equal(rows[0].b.id, 'a@linux');
  assert.doesNotMatch(JSON.stringify(rows), /ignored body/);
  e.paint(480);
  assert.ok(e.arcs.some(([, y, r]) => r === 3.55 && y > 5.5 && y < 24.5));
  assert.ok([...e.arcs, ...e.lines].every(point => point.every(Number.isFinite)));
  e.paint(2000);
  assert.equal(e.frames.size, 0);
  orbit.destroy();
});

test('inbound messages require a fresh, unambiguous sender and a selected local destination', async () => {
  const e = setup({graphics: false});
  e.response = ok({...roster([agent('a')]), federated_nodes: [peer('linux', [{id: 'a'}])]});
  const orbit = e.mount();
  await loaded();
  const inbound = {
    from_federation: true, origin_node_id: 'linux', actor_node_id: 'linux',
    actor: 'a', target: 'a', target_node_id: 'here', timestamp: new Date(e.now).toISOString(),
  };
  for (const override of [
    {origin_node_id: 'other'}, {actor_node_id: 'here'}, {actor: 'a@here'},
    {target: 'a@linux'}, {from_sync: true}, {timestamp: null},
    {timestamp: new Date(e.now - 30000).toISOString()},
  ]) e.msg('ambiguous', {...inbound, ...override});
  assert.equal(orbit.getSnapshot().rows.length, 0);
  e.msg('inbound', inbound);
  const {rows} = orbit.getSnapshot();
  assert.equal(rows.length, 1);
  assert.equal(rows[0].a.id, 'a@linux');
  assert.equal(rows[0].b.id, 'a');
  orbit.setPreferences({mode: 'local', hidden: []});
  assert.equal(orbit.getSnapshot().rows.length, 0);
  orbit.destroy();
});
