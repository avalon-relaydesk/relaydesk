"""Phase 2-Lite zero-invasive v3.6 frontend roster & collaboration bar tests."""
from __future__ import annotations

from contextlib import ExitStack
import http.client
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

from desk import admin
from desk.handoff_mcp import init_actor
from desk.server import Relay, STATIC

REPO_ROOT = Path(__file__).resolve().parents[1]
WEB_DIR = REPO_ROOT / "web"

CSP_HAZARD_RE = re.compile(
    r"\.style\.|\bstyle\s*=|\.(?:innerHTML|outerHTML)\b|insertAdjacentHTML\s*\(|\beval\s*\(|new\s+Function\s*\("
    r"|setAttribute\s*\(\s*['\"]style['\"]|\bcssText\b|\bcreateContextualFragment\b|\bdocument\.write(?:ln)?\s*\(|javascript\s*:",
    re.I,
)
EXTERNAL_CDN_RE = re.compile(
    r"""(?:src|href|url)\s*[=(]\s*["']?https?://(?!127\.0\.0\.1|localhost)|@import\s+["']https?://""",
    re.I,
)


def _http_json(
    port: int,
    method: str,
    path: str,
    *,
    token: str | None = None,
    body: dict | None = None,
) -> tuple[int, dict, dict[str, str]]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        headers = {"Accept": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        raw_body = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            raw_body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        conn.request(method, path, body=raw_body, headers=headers)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace")
        hdrs = {k.lower(): v for k, v in resp.getheaders()}
        try:
            parsed = json.loads(raw) if raw else {}
        except ValueError:
            parsed = {"raw": raw}
        return resp.status, parsed, hdrs
    finally:
        conn.close()


class TestPhase2LiteFrontendWiring(unittest.TestCase):
    def test_static_registration_budget_and_strict_csp(self) -> None:
        css_path = WEB_DIR / "v36-roster-bar.css"
        js_path = WEB_DIR / "v36-roster-bar.js"
        html_path = WEB_DIR / "index.html"

        self.assertTrue(css_path.is_file())
        self.assertTrue(js_path.is_file())
        self.assertEqual(STATIC.get("/v36-roster-bar.css"), "v36-roster-bar.css")
        self.assertEqual(STATIC.get("/v36-roster-bar.js"), "v36-roster-bar.js")

        css = css_path.read_text(encoding="utf-8")
        js = js_path.read_text(encoding="utf-8")
        html = html_path.read_text(encoding="utf-8")

        self.assertLessEqual(len(css.splitlines()), 220, f"CSS exceeds 220 lines: {len(css.splitlines())}")
        self.assertLessEqual(len(js.splitlines()), 420, f"JS exceeds 420 lines: {len(js.splitlines())}")
        self.assertEqual(css.count("{"), css.count("}"), "CSS braces must be balanced")
        self.assertTrue(js.lstrip().startswith("'use strict';"))

        for label, content in (("v36-roster-bar.css", css), ("v36-roster-bar.js", js)):
            self.assertIsNone(CSP_HAZARD_RE.search(content), f"Strict CSP violation in {label}")
            self.assertIsNone(EXTERNAL_CDN_RE.search(content), f"External CDN URL in {label}")

        self.assertIn('<link rel="stylesheet" href="/v36-roster-bar.css">', html)
        self.assertIn('<script src="/v36-roster-bar.js" defer></script>', html)
        self.assertLess(
            html.find('<script src="/app.js" defer></script>'),
            html.find('<script src="/v36-roster-bar.js" defer></script>'),
        )

        chk = subprocess.run(["node", "--check", str(js_path)], capture_output=True, text=True, check=False)
        self.assertEqual(chk.returncode, 0, f"node --check failed: {chk.stderr}")

    def test_relay_serves_v36_assets_and_real_roster_grouping(self) -> None:
        with ExitStack() as stack:
            tmp = stack.enter_context(tempfile.TemporaryDirectory(prefix="v36-p2l-"))
            state = Path(tmp) / ".relay"
            admin.init(state, include_saber=True)
            init_actor(state, "antigravity", name="Antigravity Win", location="Windows", scopes=["demo"])
            init_actor(state, "muse", name="Muse（大白）", location="云端", scopes=["demo"])

            owner_token = (state / "tokens" / "owner").read_text(encoding="utf-8").strip()
            agy_token = (state / "tokens" / "antigravity").read_text(encoding="utf-8").strip()

            stack.enter_context(patch.dict(os.environ, {"AVALON_NODE_ID": "win-p2l-knight"}))
            relay = stack.enter_context(Relay(("127.0.0.1", 0), state))
            t = threading.Thread(target=relay.serve_forever, daemon=True)
            t.start()
            stack.callback(t.join)
            stack.callback(relay.shutdown)

            # 1. Static assets return 200 with strict CSP headers
            conn = http.client.HTTPConnection("127.0.0.1", relay.server_port, timeout=5)
            stack.callback(conn.close)
            for route, expected_ct in (
                ("/v36-roster-bar.css", "text/css"),
                ("/v36-roster-bar.js", "application/javascript"),
            ):
                conn.request("GET", route)
                res = conn.getresponse()
                body = res.read()
                self.assertEqual(res.status, 200, f"GET {route} failed: {res.status}")
                self.assertGreater(len(body), 100)
                self.assertIn(expected_ct, (res.getheader("Content-Type") or "").lower())
                self.assertIn("default-src 'self'", res.getheader("Content-Security-Policy") or "")
                self.assertEqual(res.getheader("X-Content-Type-Options"), "nosniff")
                self.assertEqual(res.getheader("Referrer-Policy"), "no-referrer")

            # 2. Unauthenticated /api/roster returns 401
            st_unauth, _, _ = _http_json(relay.server_port, "GET", "/api/roster")
            self.assertEqual(st_unauth, 401)

            # 3. Record live antigravity presence and verify 3-group /api/roster
            st_me, _, _ = _http_json(relay.server_port, "GET", "/api/me", token=agy_token)
            self.assertEqual(st_me, 200)

            st_roster, roster, _ = _http_json(relay.server_port, "GET", "/api/roster", token=owner_token)
            self.assertEqual(st_roster, 200)
            self.assertTrue(roster.get("ok"))
            local_members = {m["id"]: m for m in roster["local_node"]["members"]}
            cloud_members = {m["id"]: m for m in roster["cloud_agents"]}
            self.assertIn("owner", local_members)
            self.assertIn("antigravity", local_members)
            self.assertIn("saber", local_members)
            self.assertTrue(local_members["antigravity"]["online"])
            self.assertEqual(local_members["antigravity"]["canonical_address"], "antigravity@win-p2l-knight")
            self.assertIn("muse", cloud_members)
            self.assertEqual(cloud_members["muse"]["canonical_address"], "muse@cloud")
            self.assertIsInstance(roster.get("federated_nodes"), list)

            # 4. Thread collaboration controls wired by #v36-thread-bar
            st_t, created, _ = _http_json(
                relay.server_port, "POST", "/api/threads",
                token=owner_token, body={"title": "Phase 2-Lite 联调", "scope": "demo", "key": "p2l-thread-key-1"},
            )
            self.assertEqual(st_t, 200)
            tid = created["id"]

            st_inv, inv_res, _ = _http_json(
                relay.server_port, "POST", f"/api/threads/{tid}/invite",
                token=owner_token,
                body={"target": local_members["antigravity"]["canonical_address"], "context_mode": "summary_and_vault"},
            )
            self.assertEqual(st_inv, 200)
            self.assertTrue(any(p["actor"] == "antigravity" for p in inv_res["participants"]))

            st_part, part_res, _ = _http_json(
                relay.server_port, "GET", f"/api/threads/{tid}/participants", token=owner_token,
            )
            self.assertEqual(st_part, 200)
            self.assertTrue(any(p["actor"] == "antigravity" for p in part_res["participants"]))

            st_set, set_res, _ = _http_json(
                relay.server_port, "PATCH", f"/api/threads/{tid}/settings",
                token=owner_token, body={"max_agent_hops": 4},
            )
            self.assertEqual(st_set, 200)
            self.assertEqual(set_res["max_agent_hops"], 4)

            st_cont, cont_res, _ = _http_json(
                relay.server_port, "POST", f"/api/threads/{tid}/continue",
                token=owner_token, body={},
            )
            self.assertEqual(st_cont, 200)
            self.assertEqual(cont_res["hop_count"], 0)

            # 5. Vault read-only list + content & Saber ledger endpoints
            st_vw, vdoc, _ = _http_json(
                relay.server_port, "POST", "/api/vault/docs",
                token=owner_token,
                body={"scope": "demo", "project": "avalon", "title": "P2L 联调交接", "content": "# 联调正文\n一切就绪"},
            )
            self.assertEqual(st_vw, 200)
            st_vl, vlist, _ = _http_json(
                relay.server_port, "GET", "/api/vault/docs?include_local_path=1", token=owner_token,
            )
            self.assertEqual(st_vl, 200)
            self.assertGreaterEqual(len(vlist["docs"]), 1)
            self.assertTrue(vlist["docs"][0].get("local_path"))

            st_vc, vcontent, _ = _http_json(
                relay.server_port, "GET", f"/api/vault/docs/{vdoc['id']}/content", token=owner_token,
            )
            self.assertEqual(st_vc, 200)
            self.assertIn("一切就绪", vcontent["content"])

            st_led, ledger, _ = _http_json(relay.server_port, "GET", "/api/saber/ledger", token=owner_token)
            self.assertEqual(st_led, 200)
            self.assertIn("items", ledger)

            st_ts, ts_data, _ = _http_json(relay.server_port, "GET", "/api/tailscale/status", token=owner_token)
            self.assertEqual(st_ts, 200)
            self.assertIn("setup_steps", ts_data)

    def test_remove_participant_permissions_protection_disambig_and_sse(self) -> None:
        from desk import mobile

        sample_tid = "-".join(("a" * 8, "b" * 4, "c" * 4, "d" * 4, "e" * 12))
        for suffix in ("invite", "remove", "participants", "settings", "continue"):
            self.assertIsNotNone(
                mobile.WRITE_DETAIL.fullmatch(f"/api/threads/{sample_tid}/{suffix}"),
                f"mobile.WRITE_DETAIL must allow /api/threads/{{uuid}}/{suffix}",
            )

        with ExitStack() as stack:
            tmp = stack.enter_context(tempfile.TemporaryDirectory(prefix="v36-rm-"))
            state = Path(tmp) / ".relay"
            admin.init(state, include_saber=True)
            init_actor(state, "antigravity", name="Antigravity Win", location="Windows", scopes=["demo"])
            init_actor(state, "coder", name="Coder", location="Windows", scopes=["demo"])
            init_actor(state, "muse", name="Muse（大白）", location="云端", scopes=["demo"])

            owner_token = (state / "tokens" / "owner").read_text(encoding="utf-8").strip()
            agy_token = (state / "tokens" / "antigravity").read_text(encoding="utf-8").strip()
            coder_token = (state / "tokens" / "coder").read_text(encoding="utf-8").strip()

            stack.enter_context(patch.dict(os.environ, {"AVALON_NODE_ID": "win-rm-knight"}))
            relay = stack.enter_context(Relay(("127.0.0.1", 0), state))
            t = threading.Thread(target=relay.serve_forever, daemon=True)
            t.start()
            stack.callback(t.join)
            stack.callback(relay.shutdown)

            st_t, created, _ = _http_json(
                relay.server_port, "POST", "/api/threads",
                token=owner_token, body={"title": "踢出成员测试", "scope": "demo", "key": "rm-thread-1"},
            )
            self.assertEqual(st_t, 200)
            tid = created["id"]

            # Invite local antigravity, remote antigravity@demo-linux, local coder, and cloud muse@cloud
            for target in ("antigravity@win-rm-knight", "antigravity@demo-linux", "coder", "muse@cloud"):
                st_inv, _, _ = _http_json(
                    relay.server_port, "POST", f"/api/threads/{tid}/invite",
                    token=owner_token, body={"target": target, "context_mode": "summary_and_vault"},
                )
                self.assertEqual(st_inv, 200, f"failed to invite {target}")

            # 1. Unauthorized third-party agent cannot remove another member -> 403
            st_403, _, _ = _http_json(
                relay.server_port, "POST", f"/api/threads/{tid}/remove",
                token=coder_token, body={"target": "antigravity@win-rm-knight"},
            )
            self.assertEqual(st_403, 403)

            # 2. Protected owner / creator cannot be removed -> 400
            st_400, err_400, _ = _http_json(
                relay.server_port, "POST", f"/api/threads/{tid}/remove",
                token=owner_token, body={"target": "owner"},
            )
            self.assertEqual(st_400, 400)
            self.assertIn("不能移出机主或讨论帖发起人", err_400.get("error", ""))

            # Also verify non-owner thread creator is protected from removal -> 400
            st_t2, created2, _ = _http_json(
                relay.server_port, "POST", "/api/threads",
                token=agy_token, body={"title": "Agent 发起帖", "scope": "demo", "key": "rm-thread-agent"},
            )
            self.assertEqual(st_t2, 200)
            st_400c, err_400c, _ = _http_json(
                relay.server_port, "POST", f"/api/threads/{created2['id']}/remove",
                token=owner_token, body={"target": "antigravity"},
            )
            self.assertEqual(st_400c, 400)
            self.assertIn("不能移出机主或讨论帖发起人", err_400c.get("error", ""))

            # 3. Bare actor with multiple nodes in same thread -> 409 disambiguation
            st_409, err_409, _ = _http_json(
                relay.server_port, "POST", f"/api/threads/{tid}/remove",
                token=owner_token, body={"target": "antigravity"},
            )
            self.assertEqual(st_409, 409)
            self.assertIn("antigravity@win-rm-knight", err_409.get("candidates", []))
            self.assertIn("antigravity@demo-linux", err_409.get("candidates", []))

            # 4. Subscribe SSE & remove remote antigravity@demo-linux via POST /remove
            with relay.event_bus.subscribe(
                event_types=["thread.participant_removed"], actor="owner", is_owner=True
            ) as sub_owner, relay.event_bus.subscribe(
                event_types=["thread.participant_removed"], actor="antigravity", is_owner=False
            ) as sub_agy:
                st_rm, rm_res, _ = _http_json(
                    relay.server_port, "POST", f"/api/threads/{tid}/remove",
                    token=owner_token, body={"target": "antigravity@demo-linux"},
                )
                self.assertEqual(st_rm, 200)
                self.assertTrue(rm_res.get("ok"))
                self.assertTrue(rm_res.get("removed"))
                self.assertEqual(rm_res["removed_participant"]["canonical_id"], "antigravity@demo-linux")
                self.assertTrue(rm_res.get("message_id"))
                self.assertFalse(any(p["canonical_id"] == "antigravity@demo-linux" for p in rm_res["participants"]))
                self.assertTrue(any(p["actor"] == "antigravity" and p["is_local"] for p in rm_res["participants"]))

                ev_owner = sub_owner.get(timeout=2.0)
                ev_agy = sub_agy.get(timeout=2.0)
                self.assertIsNotNone(ev_owner)
                self.assertEqual(ev_owner.get("event"), "thread.participant_removed")
                self.assertEqual((ev_owner.get("data") or {}).get("canonical_id"), "antigravity@demo-linux")
                self.assertIsNotNone(ev_agy)
                self.assertEqual(ev_agy.get("event"), "thread.participant_removed")

            # Verify system message written with details.action == 'participant_removed'
            st_td, td_res, _ = _http_json(relay.server_port, "GET", f"/api/threads/{tid}", token=owner_token)
            self.assertEqual(st_td, 200)
            rm_msgs = [
                m for m in td_res.get("messages", [])
                if m.get("kind") == "system" and (m.get("details") or {}).get("action") == "participant_removed"
            ]
            self.assertEqual(len(rm_msgs), 1)
            self.assertIn("移出讨论", rm_msgs[0].get("text", ""))

            # 5. Idempotent removal of already-removed member -> 200 removed: False
            st_idem, idem_res, _ = _http_json(
                relay.server_port, "POST", f"/api/threads/{tid}/remove",
                token=owner_token, body={"target": "antigravity@demo-linux"},
            )
            self.assertEqual(st_idem, 200)
            self.assertTrue(idem_res.get("ok"))
            self.assertFalse(idem_res.get("removed"))

            # 6. DELETE /api/threads/{tid}/participants?target=muse@cloud
            st_del, del_res, _ = _http_json(
                relay.server_port, "DELETE", f"/api/threads/{tid}/participants?target=muse@cloud",
                token=owner_token,
            )
            self.assertEqual(st_del, 200)
            self.assertTrue(del_res.get("removed"))
            self.assertFalse(any(p["actor"] == "muse" for p in del_res["participants"]))

            # 7. Target member themselves can leave / remove self -> 200
            st_self, self_res, _ = _http_json(
                relay.server_port, "POST", f"/api/threads/{tid}/remove",
                token=coder_token, body={"target": "coder"},
            )
            self.assertEqual(st_self, 200)
            self.assertTrue(self_res.get("removed"))
            self.assertFalse(any(p["actor"] == "coder" for p in self_res["participants"]))

            # 8. Multi-node disambiguation when local_node_id is empty MUST NOT dead-loop on candidates[0]
            from desk import discussion_v36
            from desk.member_registry import DisambiguationFault
            from desk.store import Fault

            discussion_v36.invite_participant(relay.store, "owner", tid, "antigravity@demo-linux", local_node_id="")
            with self.assertRaises(DisambiguationFault) as ctx_empty_local:
                discussion_v36.remove_participant(relay.store, "owner", tid, "antigravity", local_node_id="")
            cands_empty = ctx_empty_local.exception.candidates
            self.assertIn("antigravity@local", cands_empty)
            self.assertIn("antigravity@demo-linux", cands_empty)
            rm_local_empty = discussion_v36.remove_participant(relay.store, "owner", tid, "antigravity@local", local_node_id="")
            self.assertTrue(rm_local_empty.get("removed"))
            self.assertTrue(rm_local_empty["removed_participant"]["is_local"])
            with self.assertRaises(Fault) as ctx_owner_local:
                discussion_v36.remove_participant(relay.store, "owner", tid, "owner@local", local_node_id="")
            self.assertEqual(ctx_owner_local.exception.status, 400)

            # 9. Verify MobileHandler.dispatch actually permits DELETE /api/threads/{uuid}/participants for owner
            # while rejecting cross-origin (403), collaborator (403), and other DELETE paths (404).
            from email.message import Message
            from types import SimpleNamespace

            class _FakeMobileHandler(mobile.MobileHandler):
                def __init__(self, path, hdrs, actor_val, *, is_collab=False):
                    self.path = path
                    self.headers = Message()
                    for k, v in hdrs.items():
                        self.headers[k] = v
                    self._actor_val = actor_val
                    self.replies = []
                    self.delegated = []
                    self.server = SimpleNamespace(
                        authority="avalon.test",
                        worker_only=False,
                        store=SimpleNamespace(owner_id="owner", is_collaborator=lambda a: is_collab),
                    )

                def actor(self):
                    return self._actor_val

                def reply(self, status, body, media="application/json; charset=utf-8", cookie=None, cache_control="no-store"):
                    self.replies.append((status, body))

            with patch.object(mobile.Handler, "dispatch", lambda self, m: self.delegated.append((m, self.path))):
                base_hdrs = {"Host": "avalon.test", "Origin": "https://avalon.test"}
                h_ok = _FakeMobileHandler(f"/api/threads/{sample_tid}/participants?target=coder", base_hdrs, "owner")
                h_ok.dispatch("DELETE")
                self.assertEqual(h_ok.delegated, [("DELETE", f"/api/threads/{sample_tid}/participants?target=coder")])
                self.assertEqual(h_ok.replies, [])

                h_bad_origin = _FakeMobileHandler(f"/api/threads/{sample_tid}/participants?target=coder", {"Host": "avalon.test", "Origin": "https://evil.test"}, "owner")
                h_bad_origin.dispatch("DELETE")
                self.assertEqual(h_bad_origin.replies[0][0], 403)

                h_collab = _FakeMobileHandler(f"/api/threads/{sample_tid}/participants?target=coder", base_hdrs, "guest", is_collab=True)
                h_collab.dispatch("DELETE")
                self.assertEqual(h_collab.replies[0][0], 403)

                h_other = _FakeMobileHandler(f"/api/threads/{sample_tid}/remove", base_hdrs, "owner")
                h_other.dispatch("DELETE")
                self.assertEqual(h_other.replies[0][0], 404)

    def test_v36_roster_bar_dom_behaviors_in_node_vm(self) -> None:
        script = r"""
const fs = require('fs');
const vm = require('vm');
const jsPath = process.argv[1];

class Elem {
  constructor(tag) {
    this.tagName = String(tag).toUpperCase();
    this.children = [];
    this.parentNode = null;
    this.attributes = new Map();
    this.listeners = new Map();
    this.className = '';
    this.id = '';
    this.hidden = false;
    this.disabled = false;
    this.open = false;
    this.type = '';
    this.value = '';
    this.title = '';
    this.dataset = {};
    this._text = '';
  }
  get textContent() {
    return this._text + this.children.map(c => c.textContent).join('');
  }
  set textContent(v) {
    this._text = String(v ?? '');
    this.children = [];
  }
  get childElementCount() { return this.children.length; }
  append(...nodes) {
    for (const n of nodes) {
      if (!n) continue;
      if (n.tagName === '#FRAGMENT') {
        this.append(...n.children);
      } else {
        n.parentNode = this;
        this.children.push(n);
      }
    }
  }
  replaceChildren(...nodes) {
    this.children = [];
    this._text = '';
    this.append(...nodes);
  }
  insertAdjacentElement(pos, node) {
    if (pos === 'afterend' && this.parentNode) {
      const idx = this.parentNode.children.indexOf(this);
      node.parentNode = this.parentNode;
      this.parentNode.children.splice(idx + 1, 0, node);
    }
  }
  setAttribute(k, v) {
    const val = String(v);
    this.attributes.set(k, val);
    if (k === 'id') this.id = val;
    if (k === 'class') this.className = val;
  }
  getAttribute(k) { return this.attributes.has(k) ? this.attributes.get(k) : null; }
  addEventListener(ev, fn) {
    if (!this.listeners.has(ev)) this.listeners.set(ev, []);
    this.listeners.get(ev).push(fn);
  }
  dispatch(ev, payload = {}) {
    for (const fn of (this.listeners.get(ev) || [])) fn(payload);
  }
  showModal() { this.open = true; }
  close() { this.open = false; }
  findAll(pred, out = []) {
    if (pred(this)) out.push(this);
    for (const c of this.children) c.findAll(pred, out);
    return out;
  }
  querySelector(sel) {
    if (sel === '.work-nav') return this.findAll(n => n.className.split(/\s+/).includes('work-nav'))[0] || null;
    if (sel === '#thread-view .thread-top-slab') return this.findAll(n => n.className.split(/\s+/).includes('thread-top-slab'))[0] || null;
    return null;
  }
}

const body = new Elem('body');
const workspace = new Elem('div'); workspace.id = 'workspace';
const side = new Elem('aside'); side.id = 'workspace-side';
const workNav = new Elem('nav'); workNav.className = 'work-nav';
side.append(workNav);
const threadView = new Elem('section'); threadView.id = 'thread-view';
const slab = new Elem('div'); slab.className = 'thread-top-slab';
threadView.append(slab);
workspace.append(side, threadView);
body.append(workspace);

const calls = [];
const nativeNotifs = [];
const saberSignals = [];
let refreshCalls = 0;
const sseHandlers = new Map();
let inviteAttempt = 0;
let currentParts = [
  { actor: 'owner', node_id: '', canonical_id: 'owner', is_local: true },
  { actor: 'saber', node_id: '', canonical_id: 'saber', is_local: true },
];

class MockEventSource {
  constructor(url) { this.url = url; this.readyState = 1; }
  addEventListener(ev, fn) { sseHandlers.set(ev, fn); }
  close() { this.readyState = 2; }
}

const document = {
  readyState: 'complete',
  hidden: false,
  documentElement: { dataset: {} },
  body,
  createElement: tag => new Elem(tag),
  createDocumentFragment: () => new Elem('#FRAGMENT'),
  getElementById: id => body.findAll(n => n.id === id)[0] || null,
  querySelector: sel => body.querySelector(sel),
  addEventListener: () => {},
};

const ctx = {
  console, setTimeout, clearTimeout, URL, URLSearchParams, Map, Set, Array, Object, Number, String, Boolean, JSON, Promise,
  Option: function(text, value) { const o = new Elem('option'); o.textContent = text; o.value = value; return o; },
  document,
  EventSource: MockEventSource,
  navigator: { clipboard: { writeText: async () => {} } },
  fetch: async (url, init = {}) => {
    calls.push({ url, method: init.method || 'GET', body: init.body ? JSON.parse(init.body) : null });
    const ok = (obj, status = 200) => ({ ok: status >= 200 && status < 300, status, text: async () => JSON.stringify(obj) });
    if (url === '/api/roster') {
      return ok({
        ok: true,
        local_node: {
          node_id: 'win-knight', display_name: 'Windows 主控',
          members: [
            { id: 'owner', name: '机主', role: 'user', origin_type: 'local', canonical_address: 'owner@win-knight', online: true },
            { id: 'antigravity', name: 'Antigravity Win', role: 'agent', origin_type: 'local', canonical_address: 'antigravity@win-knight', connection_mode: 'mcp_stdio', online: true, presence_label: '在线 · MCP' },
            { id: 'saber', name: 'Saber', role: 'agent', origin_type: 'local', canonical_address: 'saber@win-knight', connection_mode: 'saber_sidecar', online: true },
          ],
        },
        federated_nodes: [{
          node_id: 'demo-linux', display_name: 'Linux 主控', online: true, transport: 'tailscale_direct',
          members: [{ id: 'antigravity', name: 'Antigravity Linux', role: 'agent', origin_type: 'federated', canonical_address: 'antigravity@demo-linux', connection_mode: 'mcp_stdio', online: true }],
        }],
        cloud_agents: [{ id: 'muse', name: 'Muse（大白）', role: 'agent', origin_type: 'cloud', canonical_address: 'muse@cloud', connection_mode: 'cloud_api', online: true }],
        all_members: [
          { id: 'antigravity', canonical_address: 'antigravity@win-knight', online: true },
          { id: 'saber', canonical_address: 'saber@win-knight', online: true },
          { id: 'antigravity', canonical_address: 'antigravity@demo-linux', online: true },
          { id: 'muse', canonical_address: 'muse@cloud', online: true },
        ],
      });
    }
    if (url === '/api/tailscale/status') {
      return ok({ ok: true, running: true, logged_in: true, funnel_blocked: false, online_peer_count: 2, backend_state: 'Running', summary_zh: 'Tailscale 已在线' });
    }
    if (url === '/api/threads/t-1/participants') {
      return ok({ ok: true, thread_id: 't-1', participants: currentParts.slice() });
    }
    if (url === '/api/threads/t-1/invite') {
      inviteAttempt++;
      if (inviteAttempt === 1) {
        return ok({ error: '同名冲突', candidates: ['antigravity@win-knight', 'antigravity@demo-linux'] }, 409);
      }
      currentParts = [
        ...currentParts,
        { actor: 'antigravity', node_id: 'demo-linux', canonical_id: 'antigravity@demo-linux', is_local: false },
      ];
      return ok({ ok: true, participants: currentParts.slice() });
    }
    if (url === '/api/threads/t-1/remove') {
      const target = String((init.body ? JSON.parse(init.body).target : '') || '').toLowerCase();
      const before = currentParts.length;
      currentParts = currentParts.filter(p => String(p.canonical_id || p.actor).toLowerCase() !== target && String(p.actor).toLowerCase() !== target);
      return ok({ ok: true, removed: currentParts.length < before, participants: currentParts.slice() });
    }
    if (url === '/api/threads/t-1/settings') return ok({ ok: true, max_agent_hops: 6 });
    if (url === '/api/threads/t-1/continue') return ok({ ok: true, hop_count: 0 });
    if (url.startsWith('/api/vault/docs?')) return ok({ docs: [{ id: 'v1', title: '设计方案', project: 'avalon', scope: 'demo', summary: '摘要', file_path: 'vault/a.md', local_path: '/tmp/a.md' }] });
    if (url.startsWith('/api/saber/ledger')) return ok({ ok: true, running: true, metrics: { tier0_ratio: 0.9, tier0_items: 9, total_items: 10, tokens_total: 120 }, items: [{ item_id: 'i1', title: '交接归档', status: 'completed', llm_tier_used: 0, tokens_actual: 0 }] });
    return ok({});
  },
};
ctx.window = ctx;
ctx.location = { href: 'http://127.0.0.1:8765/?thread=t-1' };
ctx.CustomEvent = class CustomEvent { constructor(type, init) { this.type = type; this.detail = init?.detail; } };
ctx.dispatchEvent = ev => { if (ev?.type === 'avalon:saber-signal') saberSignals.push(ev.detail); };
ctx.addEventListener = () => {};
ctx.avalonAppBridge = {
  getMe: () => ({ id: 'owner', is_owner: true }),
  getThread: () => ({ id: 't-1', actor: 'owner', max_agent_hops: 2 }),
  notice: () => {},
  refresh: () => { refreshCalls++; },
};
ctx.__AVALON_NATIVE__ = { sendNotification: (t, b) => nativeNotifs.push({ t, b }) };

vm.runInNewContext(fs.readFileSync(jsPath, 'utf8'), ctx);

(async () => {
  await new Promise(r => setTimeout(r, 60));
  const panel = document.getElementById('v36-roster-panel');
  const bar = document.getElementById('v36-thread-bar');
  if (!panel || panel.hidden) throw new Error('roster panel should be visible after 200 /api/roster');
  if (!bar || bar.hidden) throw new Error('thread bar should be visible for active thread t-1');
  if (!panel.textContent.includes('Windows 主控') || !panel.textContent.includes('Tailscale 远端') || !panel.textContent.includes('Muse（大白）')) {
    throw new Error('missing 3 roster groups: ' + panel.textContent);
  }
  const tsPill = document.getElementById('v36-ts-pill');
  if (!tsPill || !tsPill.textContent.includes('Tailscale 已连通 · 2 节点')) {
    throw new Error('unexpected tailscale pill text: ' + (tsPill && tsPill.textContent));
  }

  // Verify locked owner button vs removable joined Saber button in roster & chip-rm in thread bar
  const addBtns = panel.findAll(n => n.className.includes('v36-add-btn'));
  if (addBtns.length < 5) throw new Error('expected >= 5 roster action buttons');
  const ownerBtn = addBtns[0];
  if (!ownerBtn.disabled || !ownerBtn.className.includes('is-locked')) {
    throw new Error('owner roster button must be locked and disabled');
  }
  const saberBtn = addBtns[2];
  if (!saberBtn.className.includes('is-joined') || !saberBtn.className.includes('is-removable')) {
    throw new Error('joined non-owner agent button must have is-joined is-removable: ' + saberBtn.className);
  }

  // Trigger 409 disambiguation on Antigravity Win (addBtns[1]) and click candidate
  addBtns[1].dispatch('click');
  await new Promise(r => setTimeout(r, 30));
  const disambig = document.getElementById('v36-disambig-bar');
  if (!disambig || disambig.hidden) throw new Error('disambiguation bar must open on HTTP 409');
  const candBtns = disambig.findAll(n => n.className.includes('v36-cand-btn'));
  if (candBtns.length !== 2) throw new Error('expected 2 disambiguation candidates');
  candBtns[1].dispatch('click');
  await new Promise(r => setTimeout(r, 30));
  if (!disambig.hidden) throw new Error('disambiguation bar must close after selecting candidate');

  // Remove joined Saber via roster button (.is-removable)
  const saberRmBtn = panel.findAll(n => n.className.includes('is-removable')).find(n => (n.getAttribute('aria-label') || '').includes('Saber'));
  if (!saberRmBtn) throw new Error('missing removable button for Saber');
  saberRmBtn.dispatch('click');
  await new Promise(r => setTimeout(r, 30));
  if (!calls.some(c => c.url === '/api/threads/t-1/remove' && c.method === 'POST' && c.body?.target === 'saber')) {
    throw new Error('POST /remove not sent from roster button');
  }

  // Remove antigravity@demo-linux via topbar chip remove button (.v36-chip-rm)
  const chipRmBtns = bar.findAll(n => n.className.includes('v36-chip-rm'));
  if (chipRmBtns.length !== 1) throw new Error('expected exactly 1 removable chip (owner must not have chip-rm), got ' + chipRmBtns.length);
  chipRmBtns[0].dispatch('click');
  await new Promise(r => setTimeout(r, 30));
  if (!calls.some(c => c.url === '/api/threads/t-1/remove' && c.body?.target === 'antigravity@demo-linux')) {
    throw new Error('POST /remove not sent from chip remove button');
  }

  // Multi-node same actor coexistence: clicking local Antigravity Win must send canonical address with @win-knight (no 409 loop)
  currentParts = [
    { actor: 'owner', node_id: '', effective_node_id: 'win-knight', canonical_id: 'owner', is_local: true },
    { actor: 'antigravity', node_id: '', effective_node_id: 'win-knight', canonical_id: 'antigravity', is_local: true },
    { actor: 'antigravity', node_id: 'demo-linux', effective_node_id: 'demo-linux', canonical_id: 'antigravity@demo-linux', is_local: false },
  ];
  ctx.avalonV36Bar.syncActiveThread(true);
  await new Promise(r => setTimeout(r, 40));
  const localAgyRm = panel.findAll(n => n.className.includes('is-removable')).find(n => (n.getAttribute('aria-label') || '').includes('Antigravity Win'));
  if (!localAgyRm) throw new Error('missing removable button for local Antigravity Win');
  localAgyRm.dispatch('click');
  await new Promise(r => setTimeout(r, 30));
  if (!calls.some(c => c.url === '/api/threads/t-1/remove' && c.body?.target === 'antigravity@win-knight')) {
    throw new Error('multi-node local removal must send canonical target antigravity@win-knight');
  }

  // Verify SSE thread.participant_added relays to avalon:saber-signal & thread.participant_removed refreshes thread
  const addSse = sseHandlers.get('thread.participant_added');
  const rmSse = sseHandlers.get('thread.participant_removed');
  if (!addSse || !rmSse) throw new Error('missing participant SSE listeners');
  addSse({ data: JSON.stringify({ thread_id: 't-1', target_actor: 'muse', canonical_id: 'muse@cloud' }) });
  if (!saberSignals.some(s => s.topic === 'thread.participant_added' && s.payload?.actor_name === 'Muse（大白）')) {
    throw new Error('thread.participant_added must forward actor_name to avalon:saber-signal');
  }
  const prevRefresh = refreshCalls;
  rmSse({ data: JSON.stringify({ thread_id: 't-1', target_actor: 'saber' }) });
  await new Promise(r => setTimeout(r, 240));
  if (refreshCalls <= prevRefresh) throw new Error('thread.participant_removed must call avalonAppBridge.refresh()');

  // Test hops select + continue button + modals + envelope.ready native notification
  const hops = document.getElementById('v36-hops-select');
  hops.value = '6';
  hops.dispatch('change');
  document.getElementById('v36-continue-btn').dispatch('click');
  await ctx.avalonV36Bar.openVaultModal('');
  if (!document.getElementById('v36-modal-body').textContent.includes('设计方案')) throw new Error('vault modal did not render doc');
  await ctx.avalonV36Bar.openLedgerModal();
  if (!document.getElementById('v36-modal-body').textContent.includes('90.0%')) throw new Error('ledger modal did not render 0-token ratio');

  const envHandler = sseHandlers.get('envelope.ready');
  if (!envHandler) throw new Error('envelope.ready SSE listener not registered');
  envHandler({ data: JSON.stringify({ summary_160ch: 'Saber 发来架构交接单' }) });
  if (nativeNotifs.length !== 1 || nativeNotifs[0].t !== 'Avalon 新交接单') {
    throw new Error('native notification not triggered on envelope.ready');
  }
  if (!calls.some(c => c.url === '/api/threads/t-1/settings' && c.body?.max_agent_hops === 6)) {
    throw new Error('PATCH /settings not sent');
  }
  if (!calls.some(c => c.url === '/api/threads/t-1/continue' && c.method === 'POST')) {
    throw new Error('POST /continue not sent');
  }
  console.log('V36_DOM_VM_OK');
})().catch(err => { console.error(err); process.exit(1); });
"""
        proc = subprocess.run(
            ["node", "-e", script, str(WEB_DIR / "v36-roster-bar.js")],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        self.assertIn("V36_DOM_VM_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
