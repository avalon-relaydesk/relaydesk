"""Unit & Integration Tests for Real-time Multi-Agent Token/s Telemetry Rail."""
from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest
from urllib.request import Request, urlopen

from desk import admin, live_telemetry
from desk.model_usage import UsageLedger, UsageRecord
from desk.server import Relay, STATIC


REPO_ROOT = Path(__file__).resolve().parents[1]
WEB_DIR = REPO_ROOT / "web"


def _http_json(url: str, token: str, method: str = "GET", payload: dict | None = None) -> tuple[int, dict]:
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    hdrs = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    if raw is not None:
        hdrs["Content-Type"] = "application/json"
    req = Request(url, data=raw, headers=hdrs, method=method)
    try:
        with urlopen(req, timeout=6.0) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        code = getattr(exc, "code", 0)
        body = {}
        if hasattr(exc, "read"):
            try:
                body = json.loads(exc.read().decode("utf-8"))
            except Exception:
                body = {}
        return code, body


class TestLiveTelemetryCollectorAndHttp(unittest.TestCase):
    def test_quota_window_and_reset_stay_together(self):
        class Allowances:
            def snapshot(self):
                return {"subscriptions": [{"id": "codex", "detected": True, "windows": windows}]}

        with tempfile.TemporaryDirectory() as td:
            def read():
                c = live_telemetry.LiveTelemetryCollector(
                    home_dir=Path(td), env={}, allowances_engine=Allowances())
                agent = next(a for a in c.snapshot(now_epoch=1000000)["agents"] if a["id"] == "codex")
                return agent["quota_window"], agent["remaining_pct"], agent["resets_in_s"]

            short = {"label": "5h", "remaining_pct": None, "resets_in_s": 1773}
            long = {"label": "7d", "remaining_pct": 15, "resets_at": 1456329}
            windows = [short, long]
            self.assertEqual(read(), ("7d", 15, 456329))
            short.update(used_pct=100)
            self.assertEqual(read(), ("5h", 0, 1773))
            short.update(expired=True)
            self.assertEqual(read(), ("7d", 15, 456329))
            long.update(resets_at=999999)
            self.assertEqual(read(), (None, None, None))
            short.update(expired=False, remaining_pct=100, resets_in_s=None)
            self.assertEqual(read(), ("5h", 100, None))

    def test_multi_agent_log_parsing_budgets_and_http_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_home = root / "home"
            state = root / ".relay"
            admin.init(state, seed_demo=False)
            owner_tok = (state / "tokens" / "owner").read_text(encoding="utf-8").strip()

            now = float(int(time.time()))
            # 1. Synthetic Antigravity transcript.jsonl (2 steps 4.0s apart, 400 output_tokens -> 100.0 tok/s).
            ag_log = fake_home / ".gemini" / "antigravity" / "brain" / "conv-1" / ".system_generated" / "logs" / "transcript.jsonl"
            ag_log.parent.mkdir(parents=True, exist_ok=True)
            t0_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 7.0))
            t1_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 3.0))
            ag_log.write_text(
                "\n".join([
                    json.dumps({"step_index": 1, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE", "created_at": t0_iso}),
                    json.dumps({
                        "step_index": 2,
                        "source": "MODEL",
                        "type": "PLANNER_RESPONSE",
                        "status": "DONE",
                        "created_at": t1_iso,
                        "model": "gemini-4-neon-xhigh",
                        "input_tokens": 3000,
                        "cache_read_tokens": 50000,
                        "output_tokens": 400,
                    }),
                ]) + "\n",
                encoding="utf-8",
            )

            # 2. Synthetic Claude Code jsonl (2 steps 2.0s apart, 200 output_tokens -> 100.0 tok/s).
            cl_log = fake_home / ".claude" / "projects" / "demo" / "session.jsonl"
            cl_log.parent.mkdir(parents=True, exist_ok=True)
            cl_t0 = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 6.0))
            cl_t1 = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 4.0))
            cl_log.write_text(
                "\n".join([
                    json.dumps({"timestamp": cl_t0, "type": "user"}),
                    json.dumps({
                        "timestamp": cl_t1,
                        "type": "assistant",
                        "message": {"model": "claude-sonnet-4", "usage": {"input_tokens": 1200, "output_tokens": 200}},
                    }),
                ]) + "\n",
                encoding="utf-8",
            )

            # 3. Synthetic Model Gateway ledger (saber real tps = 62.5).
            ledger = UsageLedger(state / "model-usage.sqlite")
            ledger.record(
                UsageRecord(
                    alias="fast",
                    model="gpt-5-mini",
                    upstream_name="primary",
                    protocol="chat",
                    agent="saber",
                    status=200,
                    prompt_tokens=800,
                    completion_tokens=250,
                    tps=62.5,
                    latency_ms=4000.0,
                )
            )

            # 4. Write user budget for Antigravity (500M tokens) and verify remaining_pct calculation.
            live_telemetry.write_user_budget(state, "antigravity", 100_000)

            collector = live_telemetry.LiveTelemetryCollector(
                state,
                home_dir=fake_home,
                env={"HOME": str(fake_home)},
            )
            snap = collector.snapshot(now_epoch=now)
            self.assertTrue(snap["ok"])
            by_id = {a["id"]: a for a in snap["agents"]}
            self.assertIn("antigravity", by_id)
            self.assertIn("claude", by_id)
            self.assertIn("saber", by_id)

            ag = by_id["antigravity"]
            self.assertTrue(ag["active"])
            self.assertEqual(ag["tps"], 100.0)
            self.assertEqual(ag["last_output_tokens"], 400)
            self.assertEqual(ag["model"], "gemini-4-neon-xhigh")
            self.assertEqual(ag["quota_mode"], "user_budget")
            self.assertEqual(ag["budget_5h_tokens"], 100_000)

            cl = by_id["claude"]
            self.assertTrue(cl["active"])
            self.assertEqual(cl["tps"], 100.0)

            sb = by_id["saber"]
            self.assertTrue(sb["active"])
            self.assertEqual(sb["tps"], 62.5)

            # After active window (>30s), current tps gracefully decays to 0 while preserving last_tps.
            later = collector.snapshot(now_epoch=now + 45.0)
            later_ag = next(a for a in later["agents"] if a["id"] == "antigravity")
            self.assertEqual(later_ag["tps"], 0.0)
            self.assertEqual(later_ag["last_tps"], 100.0)

            # 5. Live HTTP test through Relay server.
            relay = Relay(("127.0.0.1", 0), state)
            relay.live_telemetry = collector
            port = relay.server_address[1]
            th = threading.Thread(target=relay.serve_forever, daemon=True)
            th.start()
            try:
                st, live_res = _http_json(f"http://127.0.0.1:{port}/api/telemetry/live", owner_tok)
                self.assertEqual(st, 200)
                self.assertGreaterEqual(len(live_res["agents"]), 3)

                st, b_res = _http_json(
                    f"http://127.0.0.1:{port}/api/telemetry/budgets",
                    owner_tok,
                    method="POST",
                    payload={"agent_id": "antigravity", "budget_5h_tokens": 500_000_000},
                )
                self.assertEqual(st, 200)
                self.assertEqual(b_res["budgets"]["antigravity"], 500_000_000)

                # Static assets served cleanly.
                for asset in ("/telemetry-rail.css", "/telemetry-rail.js"):
                    with urlopen(f"http://127.0.0.1:{port}{asset}", timeout=5.0) as resp:
                        self.assertEqual(resp.status, 200)
                        self.assertGreater(len(resp.read()), 500)
            finally:
                relay.shutdown()
                relay.server_close()

    def test_frontend_static_allowlist_and_strict_csp_invariants(self) -> None:
        self.assertIn("/telemetry-rail.css", STATIC)
        self.assertIn("/telemetry-rail.js", STATIC)
        js_text = (WEB_DIR / "telemetry-rail.js").read_text(encoding="utf-8")
        css_text = (WEB_DIR / "telemetry-rail.css").read_text(encoding="utf-8")
        html_text = (WEB_DIR / "index.html").read_text(encoding="utf-8")

        self.assertIn("/telemetry-rail.css", html_text)
        self.assertIn("/telemetry-rail.js", html_text)
        # Strict CSP & XSS invariants: zero innerHTML, zero inline style mutation.
        self.assertNotIn("innerHTML", js_text)
        self.assertNotIn(".style.", js_text)
        self.assertNotIn("setAttribute('style'", js_text)
        self.assertNotIn('setAttribute("style"', js_text)
        self.assertEqual(css_text.count("{"), css_text.count("}"))

    def test_desktop_close_to_floating_rail_and_right_click_quit_contracts(self) -> None:
        tauri_src = REPO_ROOT / "desktop" / "src-tauri" / "src"
        relay_rs = (tauri_src / "relay.rs").read_text(encoding="utf-8")
        lib_rs = (tauri_src / "lib.rs").read_text(encoding="utf-8")
        js_text = (WEB_DIR / "telemetry-rail.js").read_text(encoding="utf-8")
        css_text = (WEB_DIR / "telemetry-rail.css").read_text(encoding="utf-8")
        di_text = (WEB_DIR / "dynamic-island.js").read_text(encoding="utf-8")
        bridge_text = (WEB_DIR / "native-bridge.js").read_text(encoding="utf-8")

        # Main window open -> no floating island; close main -> stay resident & pop right side rail
        self.assertIn("island_enabled: false,", relay_rs)
        self.assertIn("close_to_tray: true,", relay_rs)
        self.assertIn("auto_launch_island_on_minimize: true,", relay_rs)
        self.assertIn("DESKTOP_PREFS_SCHEMA_VERSION", relay_rs)
        self.assertIn('dock: "right".to_string()', lib_rs)
        self.assertIn("w.clamp(68.0, 176.0)", lib_rs)
        self.assertIn('"完全退出 Avalon"', lib_rs)

        # Frontend handoff: hide in-window top island in desktop main, take over ?island=1 cleanly,
        # signal double-rAF islandRendererReady, and wire right-click contextmenu -> native/fallback quit.
        self.assertIn('html[data-desktop-main="1"] #dynamic-island { display: none; }', css_text)
        self.assertIn("islandRendererReady", bridge_text)
        self.assertIn("islandRendererReady", js_text)
        self.assertIn("contextmenu", js_text)
        self.assertIn("showIslandMenu", js_text)
        self.assertIn("完全退出 Avalon", js_text)
        self.assertIn("isTelemetryRailTakingStandalone", di_text)

    def test_node_vm_desktop_main_hides_island_and_standalone_wires_ready_and_contextmenu(self) -> None:
        import subprocess

        node_script = r"""
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const webDir = process.argv[1];

function makeDom(search, withTauri, initialStorage = {}) {
  const invokes = [];
  const storage = new Map(Object.entries(initialStorage || {}));
  function makeNode(tag) {
    const cls = new Set();
    const attrs = new Map();
    const listeners = new Map();
    const node = {
      tagName: tag.toUpperCase(),
      id: '',
      hidden: false,
      disabled: false,
      value: '',
      title: '',
      type: '',
      placeholder: '',
      textContent: '',
      dataset: {},
      children: [],
      parentNode: null,
      classList: {
        add(...xs) { xs.forEach(x => cls.add(x)); },
        remove(...xs) { xs.forEach(x => cls.delete(x)); },
        toggle(x, f) { if (f === undefined) { if (cls.has(x)) cls.delete(x); else cls.add(x); } else if (f) cls.add(x); else cls.delete(x); },
        contains(x) { return cls.has(x); },
      },
      get className() { return [...cls].join(' '); },
      set className(v) { cls.clear(); String(v || '').split(/\s+/).filter(Boolean).forEach(x => cls.add(x)); },
      setAttribute(k, v) { attrs.set(k, String(v)); if (k === 'class') this.className = v; },
      getAttribute(k) { return attrs.get(k) ?? null; },
      append(...nodes) {
        for (const n of nodes) {
          if (!n) continue;
          if (n._isFrag) {
            for (const c of n.children) { c.parentNode = this; this.children.push(c); }
          } else {
            n.parentNode = this; this.children.push(n);
          }
        }
      },
      replaceChildren(...nodes) { this.children = []; this.append(...nodes); },
      addEventListener(type, fn) { if (!listeners.has(type)) listeners.set(type, []); listeners.get(type).push(fn); },
      dispatch(type, ev = {}) {
        ev.preventDefault = ev.preventDefault || (() => {});
        ev.stopPropagation = ev.stopPropagation || (() => {});
        for (const fn of (listeners.get(type) || [])) fn(ev);
      },
      getBoundingClientRect() { return {left: 8, top: 6, right: 146, bottom: 240, width: 138, height: 234}; },
      contains(other) {
        if (other === this) return true;
        return this.children.some(c => c.contains && c.contains(other));
      },
      closest() { return null; },
    };
    return node;
  }
  const docEl = makeNode('html');
  const body = makeNode('body');
  const docListeners = new Map();
  const document = {
    readyState: 'complete',
    hidden: false,
    documentElement: docEl,
    body,
    activeElement: null,
    createElement: tag => makeNode(tag),
    createElementNS: (_ns, tag) => makeNode(tag),
    createDocumentFragment: () => ({_isFrag: true, children: [], append(...xs) { this.children.push(...xs); }}),
    getElementById: id => {
      const walk = n => { if (n.id === id) return n; for (const c of (n.children || [])) { const r = walk(c); if (r) return r; } return null; };
      return walk(body);
    },
    addEventListener(type, fn) { if (!docListeners.has(type)) docListeners.set(type, []); docListeners.get(type).push(fn); },
  };
  const win = {
    document,
    location: {search, href: 'http://127.0.0.1:8765/' + search},
    URLSearchParams,
    localStorage: {
      getItem: k => (storage.has(k) ? storage.get(k) : null),
      setItem: (k, v) => storage.set(k, String(v)),
    },
    Element: function Element() {},
    addEventListener(type, fn) { (this.events[type] ??= []).push(fn); },
    events: {},
    dispatch(type, event) { for (const fn of this.events[type] || []) fn(event); },
    requestAnimationFrame: fn => fn(),
    setTimeout: () => 1,
    clearTimeout() {},
    fetch: async () => ({
      ok: true,
      status: 200,
      json: async () => ({
        ok: true,
        agents: [
          {id: 'antigravity', short: 'A', name: 'Antigravity', active: true, streaming: true, tps: 120, remaining_pct: 64, tone: 'ok', sparkline: [100, 120]},
          {id: 'claude', short: 'C', name: 'Claude Code', active: true, streaming: true, tps: 60, remaining_pct: 22, tone: 'warn', sparkline: [50, 60]},
          {id: 'codex', short: 'X', name: 'Codex', active: false, streaming: false, tps: 0, remaining_pct: 0, quota_mode: 'verified'},
          {id: 'gemini_cli', short: 'G', name: 'Gemini CLI', active: false, tps: 0, quota_mode: 'usage_only', used_5h_tokens: 35000},
        ],
      }),
    }),
    console,
    Math,
    Number,
    String,
    Boolean,
    Array,
    Object,
    Set,
    Map,
    Date,
    Promise,
    JSON,
    Error,
  };
  if (withTauri) {
    win.__TAURI__ = {
      core: {
        invoke: (cmd, args) => { invokes.push({cmd, args}); return Promise.resolve(null); },
      },
    };
  }
  win.window = win;
  const ctx = vm.createContext(win);
  vm.runInContext(fs.readFileSync(path.join(webDir, 'native-bridge.js'), 'utf8'), ctx);
  vm.runInContext(fs.readFileSync(path.join(webDir, 'telemetry-rail.js'), 'utf8'), ctx);
  return {win, docEl, body, invokes};
}

(async () => {
  // 1. Desktop main window: hides top Dynamic Island & starts rail collapsed (unobtrusive)
  const mainEnv = makeDom('', true);
  await new Promise(r => setImmediate(r));
  if (mainEnv.docEl.dataset.desktopMain !== '1') throw new Error('Expected desktopMain=1 in desktop main window');
  if (mainEnv.win.__AVALON_TELEMETRY_RAIL__.getState().visible !== false) throw new Error('Expected rail collapsed by default in desktop main');

  // 2. Desktop standalone (?island=1&dock=right): takes over, signals island_renderer_ready, right-click calls show_island_menu
  const deskOverlay = makeDom('?island=1&dock=right', true);
  await new Promise(r => setImmediate(r));
  if (deskOverlay.docEl.dataset.telemetryRailStandalone !== '1') throw new Error('Expected standalone dataset on ?island=1');
  const root = deskOverlay.win.document.getElementById('avalon-telemetry-rail');
  if (!root || root.hidden) throw new Error('Expected visible standalone rail on ?island=1');
  if (!deskOverlay.invokes.some(x => x.cmd === 'island_renderer_ready')) throw new Error('Missing island_renderer_ready handshake');
  root.dispatch('contextmenu', {screenX: 1200, screenY: 300});
  if (!deskOverlay.invokes.some(x => x.cmd === 'show_island_menu')) throw new Error('Right-click in Tauri overlay must invoke show_island_menu');

  const nodes = n => [n, ...n.children.flatMap(nodes)];
  const find = cls => nodes(root).filter(n => n.classList.contains(cls));
  const displayed = () => find('tr-row').map(n => n.dataset.agentId).join(',');
  if (displayed() !== 'antigravity,claude') throw new Error('Idle quotas must default to hidden');
  find('tr-orbit')[0].dispatch('click');
  if (find('tr-quota-entry').length !== 4) throw new Error('Details must retain inactive and usage-only tools');
  const modes = find('tr-mode');
  if (modes.map(btn => btn.dataset.mode).join(',') !== 'auto,stack,local,split' ||
      modes[0].getAttribute('aria-pressed') !== 'true') throw new Error('Expected automatic orbit with manual layouts');
  const orbitKey = 'avalon:telemetry_rail:orbit';
  modes[3].dispatch('click');
  const savedOrbit = deskOverlay.win.localStorage.getItem(orbitKey);
  if (JSON.parse(savedOrbit).mode !== 'split' || modes[3].getAttribute('aria-pressed') !== 'true') {
    throw new Error('Layout preference must survive when waiting for a roster');
  }
  const reopened = makeDom('?island=1', true, {[orbitKey]: savedOrbit});
  await new Promise(r => setImmediate(r));
  const descendants = () => nodes(reopened.docEl).concat(nodes(reopened.body));
  descendants().find(n => n.classList.contains('tr-orbit')).dispatch('click');
  if (descendants().find(n => n.dataset.mode === 'split').getAttribute('aria-pressed') !== 'true') {
    throw new Error('Failed to restore saved orbit layout');
  }
  const picker = find('tr-size-picker')[0];
  if (!picker || picker.value !== 'auto') throw new Error('Expected automatic monitor sizing');
  for (const [w, h, dpr, size] of [
    [1024, 590, 1, '100'], [1366, 720, 1, '115'], [1536, 826, 1.25, '125'],
    [1920, 1032, 1, '135'], [1920, 1032, 2, '135'], [1080, 1872, 1, '135'],
    [2560, 1392, 1.5, '140'], [3440, 1392, 1, '140'],
  ]) {
    deskOverlay.win.screen = {availWidth: w, availHeight: h};
    deskOverlay.win.devicePixelRatio = dpr;
    deskOverlay.win.__avalonSetIslandDock('right');
    if (root.dataset.railScale !== size) throw new Error('Unexpected rail scale on ' + w + 'x' + h);
  }
  picker.value = '115';
  picker.dispatch('change');
  deskOverlay.win.screen = {availWidth: 1920, availHeight: 1032};
  deskOverlay.win.__avalonSetIslandDock('left');
  if (root.dataset.railScale !== '115' || deskOverlay.win.localStorage.getItem('avalon:telemetry_rail:size') !== '115') {
    throw new Error('Manual override did not persist across monitors');
  }
  picker.value = 'auto';
  picker.dispatch('change');
  if (root.dataset.railScale !== '135') throw new Error('Auto did not resume on current monitor');
  const idleSwitch = find('tr-idle-switch')[0];
  idleSwitch.checked = true;
  idleSwitch.dispatch('change');
  if (displayed() !== 'antigravity,claude,codex') throw new Error('Expected zero quota, no usage-only ring');
  if (deskOverlay.win.localStorage.getItem('avalon:telemetry_rail:show_idle') !== '1') throw new Error('Idle preference not saved');
  idleSwitch.checked = false;
  idleSwitch.dispatch('change');
  if (deskOverlay.win.localStorage.getItem(orbitKey) !== savedOrbit) throw new Error('Quota or size changed the orbit mode');
  find('tr-close')[0].dispatch('click');
  if (displayed() !== 'antigravity,claude' || find('tr-quota-entry').length) throw new Error('Close leaked idle tools');
  // Real SVG lengths (pathLength is unreliable in some GTK WebKit builds).
  for (const pct of [0, 1, 23, 50, 75, 99, 100, 0]) {
    deskOverlay.win.fetch = async () => ({ok:true, json:async()=>({agents:[
      {id:'codex', short:'X', name:'Codex', active:true, tps:9, remaining_pct:pct, quota_mode:'verified'}
    ]})});
    await deskOverlay.win.__AVALON_TELEMETRY_RAIL__.refresh();
    const arc = find('tr-ring-arc')[0], track = find('tr-ring-track')[0];
    const length = 2 * Math.PI * Number(arc.getAttribute('r'));
    const dashes = arc.getAttribute('stroke-dasharray');
    const fraction = dashes === 'none' ? 1 : Number(dashes.split(' ')[0]) / length;
    if (Math.abs(fraction - pct / 100) > 1e-8 || (arc.getAttribute('visibility') === 'hidden') !== (pct === 0))
      throw new Error('Wrong quota length: ' + pct);
    if (arc.getAttribute('transform') !== 'rotate(-90 14 14)' || arc.getAttribute('pathLength') != null ||
        ['cx','cy','r','transform'].some(k => arc.getAttribute(k) !== track.getAttribute(k)) ||
        !find('has-ring-x').length || !find('tr-ring-x').length) throw new Error('Misaligned Codex ring');
  }
  let legacyCount = 0;
  deskOverlay.win.fetch = async url => ({ok:true, json:async () => {
    if (url === '/api/allowances') {
      legacyCount++;
      return {subscriptions:[{id:'codex',rate_limit_reported_at:111,windows:[
        {label:'5h', remaining_pct:null, resets_at:1900}, {label:'7d', remaining_pct:15, resets_at:460000}
      ]}]};
    }
    return {ts:1000,agents:[{id:'codex',name:'Codex',short:'X',active:true,tps:1,remaining_pct:15,
      quota_mode:'verified',rate_limit_reported_at:111,resets_in_s:900}]};
  }});
  await deskOverlay.win.__AVALON_TELEMETRY_RAIL__.refresh();
  await deskOverlay.win.__AVALON_TELEMETRY_RAIL__.refresh();
  const aligned = deskOverlay.win.__AVALON_TELEMETRY_RAIL__.getState().agents[0];
  if (aligned.quota_window !== '7d' || aligned.resets_in_s !== 459000 || legacyCount !== 1 ||
      !find('tr-row')[0].title.includes('7天剩余 15%')) throw new Error('Legacy window mismatch');
  deskOverlay.win.fetch = async () => ({ok: true, json: async () => ({agents: []})});
  await deskOverlay.win.__AVALON_TELEMETRY_RAIL__.refresh();
  if (displayed() || !find('tr-orbit').length) throw new Error('Empty overlay must keep a details entry without fake rates');

  // An expired telemetry request must clear both the orbit tooltip and late responses.
  const railApi = deskOverlay.win.__AVALON_TELEMETRY_RAIL__;
  const orbitButton = find('tr-orbit')[0];
  const orbitView = find('tr-orbit-view')[0];
  orbitView.getContext = () => null;
  const sampleA = {id: 'a', host: 'demo', name: 'SampleSender'};
  const sampleB = {id: 'b', host: 'demo', name: 'SampleReceiver'};
  deskOverlay.win.AvalonTelemetryOrbit = {mount: () => ({
    getSnapshot: () => ({online: true, nodes: [sampleA, sampleB], rows: [{a: sampleA, b: sampleB}]}),
    destroy() {},
  })};
  const okSample = {ok: true, json: async () => ({agents: [sampleA]})};
  for (const status of [401, 403]) {
    deskOverlay.win.fetch = async () => okSample;
    await railApi.refresh();
    if (!orbitButton.title.includes('SampleSender') || orbitView.hidden) {
      throw new Error('Expected a tooltip for the active session');
    }
    let release;
    deskOverlay.win.fetch = () => new Promise(resolve => { release = resolve; });
    const pending = railApi.refresh();
    deskOverlay.win.fetch = async () => ({ok: false, status, json: async () => ({})});
    await railApi.refresh();
    orbitButton.dispatch('pointerleave');
    if (orbitButton.title.includes('SampleSender') || !orbitView.hidden ||
        orbitButton.getAttribute('aria-label').includes('2 个 Agent') || railApi.getState().agents.length) {
      throw new Error('Expired session retained collaboration details');
    }
    release(okSample);
    await pending;
    if (railApi.getState().agents.length || !orbitView.hidden || orbitButton.title.includes('SampleSender')) {
      throw new Error('Late telemetry revived an expired session');
    }
  }

  // Loose pointer moves, cancellation and blur must not leave a sticky drag.
  const rail = find('tr-rail')[0];
  rail.dispatch('dblclick', {target: find('tr-mascot')[0]});
  const restored = deskOverlay.invokes.filter(x => x.cmd === 'focus_main_window');
  if (restored.length !== 1 || restored[0].args.view !== null) throw new Error('A plain double click must only focus the existing workspace');
  const pointer = {pointerId: 42, button: 0, clientX: 15, clientY: 20};
  const moves = () => deskOverlay.invokes.filter(x => x.cmd === 'island_start_drag').length;
  let captured = null;
  rail.setPointerCapture = id => { captured = id; };
  rail.hasPointerCapture = id => id === captured;
  rail.releasePointerCapture = () => { captured = null; };
  for (const end of ['pointerup','blur','pointercancel','lostpointercapture']) {
    rail.dispatch('pointerdown', {...pointer});
    deskOverlay.win.dispatch('pointermove', {...pointer, clientX: 18});
    deskOverlay.win.dispatch(end, end === 'blur' ? {} : pointer);
    deskOverlay.win.dispatch('pointermove', {...pointer, clientX: 155});
  }
  if (moves()) throw new Error('Cancelled press leaked a drag');
  rail.dispatch('pointerdown', {...pointer});
  if (captured !== 42) throw new Error('Fast pointer movement can escape the rail');
  for (const clientX of [24,100,340]) deskOverlay.win.dispatch('pointermove', {...pointer,clientX});
  if (moves() !== 1 || captured !== null) throw new Error('Native drag must take over exactly once');
  for (const side of ['left','right']) {
    deskOverlay.win.__avalonSetIslandDock(side);
    if (railApi.getState().dock !== side || !root.classList.contains('is-dock-' + side)) throw new Error('Dock mismatch');
  }

  // 3. Web standalone (?rail=1): right-click opens DOM context menu containing 完全退出 Avalon
  const webOverlay = makeDom('?rail=1', false);
  await new Promise(r => setImmediate(r));
  const wRoot = webOverlay.win.document.getElementById('avalon-telemetry-rail');
  wRoot.dispatch('contextmenu', {screenX: 100, screenY: 100});
  const ctxMenu = wRoot.children.find(c => c.classList.contains('tr-ctx-menu'));
  if (!ctxMenu || ctxMenu.hidden) throw new Error('Expected DOM context menu to open in web standalone');
  const labels = ctxMenu.children.map(c => c.textContent).filter(Boolean);
  if (!labels.includes('完全退出 Avalon') || !labels.includes('打开 Avalon 主窗口')) {
    throw new Error('Missing required context menu labels: ' + JSON.stringify(labels));
  }

  // 4. Web main workspace: starts collapsed by default, expands when STORAGE_OPEN='1', and ?island=1 stays expanded
  const webMain = makeDom('', false);
  await new Promise(r => setImmediate(r));
  if (webMain.win.__AVALON_TELEMETRY_RAIL__.getState().visible !== false) {
    throw new Error('Expected rail collapsed by default in web main workspace');
  }
  const wmRoot = webMain.win.document.getElementById('avalon-telemetry-rail');
  const wmLauncher = webMain.body.children.find(c => c.classList.contains('tr-launcher'));
  if (!wmRoot || !wmRoot.hidden) throw new Error('Expected .tr-root hidden by default in web main workspace');
  if (!wmLauncher || wmLauncher.hidden) throw new Error('Expected .tr-launcher visible when collapsed in web main workspace');
  wmLauncher.dispatch('click');
  if (webMain.win.__AVALON_TELEMETRY_RAIL__.getState().visible !== true || wmRoot.hidden) {
    throw new Error('Clicking .tr-launcher must expand .tr-root');
  }

  const webMainSavedOpen = makeDom('', false, {'avalon:telemetry_rail:open': '1'});
  await new Promise(r => setImmediate(r));
  if (webMainSavedOpen.win.__AVALON_TELEMETRY_RAIL__.getState().visible !== true) {
    throw new Error('Expected rail expanded when STORAGE_OPEN=1 in web main workspace');
  }

  const webIsland = makeDom('?island=1', false);
  await new Promise(r => setImmediate(r));
  if (webIsland.win.__AVALON_TELEMETRY_RAIL__.getState().visible !== true) {
    throw new Error('Expected standalone ?island=1 rail expanded by default');
  }
  console.log('NODE_VM_OK', JSON.stringify(labels));
})().catch(err => { console.error(err); process.exit(1); });
"""
        proc = subprocess.run(
            ["node", "-e", node_script, str(WEB_DIR)],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"Node VM check failed:\n{proc.stdout}\n{proc.stderr}")
        self.assertIn("NODE_VM_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
