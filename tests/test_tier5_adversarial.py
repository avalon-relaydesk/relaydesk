"""Tier 5 white-box adversarial regression tests for BUG-1 through BUG-6 and Dynamic Island transitions."""
from __future__ import annotations

from contextlib import ExitStack, closing
import http.client
import json
import os
from pathlib import Path
import secrets
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import uuid
import zipfile

from desk import admin, allowances, e2ee, edge_relay, handoff_mcp, member_registry, node_federation, pair_registry, roundtable_orchestrator, server, windows_avalon_bundle
from desk.pair_registry import UNTIL_REVOKED
from desk.server import Relay
from desk.sqlite_compat import configure_connection
from desk.store import Fault
from desk.worker import Client, RemoteError

REPO_ROOT = Path(__file__).resolve().parents[1]
_TMP_DIR = "/dev/shm" if Path("/dev/shm").is_dir() else None


def _uid() -> str:
    return str(uuid.uuid4())


def _http_json(
    url: str,
    *,
    method: str = "GET",
    body: dict | None = None,
    token: str = "",
) -> tuple[int, dict]:
    from urllib.parse import urlsplit

    parts = urlsplit(url)
    conn = http.client.HTTPConnection(parts.hostname, parts.port, timeout=15)
    headers = {"Accept": "application/json"}
    raw_body = None
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if body is not None:
        raw_body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    target = parts.path + (f"?{parts.query}" if parts.query else "")
    try:
        conn.request(method, target, body=raw_body, headers=headers)
        resp = conn.getresponse()
        text = resp.read().decode("utf-8", errors="replace")
        return resp.status, json.loads(text) if text else {}
    finally:
        conn.close()


class Tier5AdversarialRegressionTests(unittest.TestCase):
    def _cdp_temp_dir(self, prefix: str) -> Path:
        path = Path(tempfile.mkdtemp(dir=_TMP_DIR, prefix=prefix))

        def _cleanup(target: Path = path) -> None:
            for _ in range(5):
                if not target.exists():
                    return
                shutil.rmtree(target, ignore_errors=True)
                if not target.exists():
                    return
                time.sleep(0.05)

        self.addCleanup(_cleanup)
        return path

    def _start_relay(self, stack: ExitStack) -> tuple[Path, Relay, str]:
        tmp_dir = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=_TMP_DIR, prefix="t5-adv-")))
        stack.callback(shutil.rmtree, tmp_dir, ignore_errors=True)
        state = tmp_dir / "relay"
        admin.init(state, seed_demo=True)
        admin.ensure_saber_identity(state, form_id="knight")
        relay = stack.enter_context(Relay(("127.0.0.1", 0), state))
        thread = threading.Thread(target=relay.serve_forever, daemon=True)
        thread.start()
        stack.callback(thread.join, 3)
        stack.callback(relay.shutdown)
        return state, relay, f"http://127.0.0.1:{relay.server_port}"

    @staticmethod
    def _token(state: Path, actor: str) -> str:
        return (state / "tokens" / actor).read_text(encoding="utf-8").strip()

    def _claim_and_finish(
        self,
        base_url: str,
        state: Path,
        actor: str,
        *,
        status: str = "succeeded",
        text: str = "done",
    ) -> str:
        cli = Client(base_url, self._token(state, actor))
        claimed = cli.call("/api/claim", {"instance": _uid()})
        task = claimed["task"]
        self.assertIsNotNone(task, f"Expected claimable task for {actor}")
        cli.call(
            f"/api/tasks/{task['id']}/events",
            {"key": _uid(), "lease": task["lease"], "status": "running", "text": "working"},
        )
        cli.call(
            f"/api/tasks/{task['id']}/events",
            {"key": _uid(), "lease": task["lease"], "status": status, "text": text},
        )
        return task["id"]

    # ------------------------------------------------------------------
    # BUG-4: Paired spoke visible immediately on fresh Relay without /api/me
    # ------------------------------------------------------------------
    def test_bug4_paired_spoke_visible_to_roundtables_without_polling_me(self) -> None:
        with ExitStack() as stack:
            tmp_dir = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=_TMP_DIR, prefix="t5-bug4-")))
            state = tmp_dir / "relay"
            admin.init(state, seed_demo=True)
            admin.ensure_saber_identity(state, form_id="knight")

            # Pair a spoke directly in pairing/registry.sqlite (absent from identities.json)
            reg_dir = state / "pairing"
            reg_dir.mkdir(parents=True, exist_ok=True)
            reg = pair_registry.Registry(reg_dir)
            with reg.transaction() as db:
                db.execute(
                    "INSERT INTO grants(actor,scope,thread,task,code_hash,code_until,device_hash,access_hash,"
                    "access_until,device_until,revoked,follow_after,admission,awaiting_device,external_task_only,last_seen) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        "fresh-peer",
                        "demo",
                        "th-seed",
                        "task-seed",
                        None,
                        time.time() + 600,
                        "devhash-" + _uid()[:12],
                        "acchash-" + _uid()[:12],
                        time.time() + 3600,
                        UNTIL_REVOKED,
                        0,
                        0,
                        "adm-" + _uid()[:8],
                        0,
                        0,
                        time.time(),
                    ),
                )

            # Instantiate a brand-new Relay and NEVER call /api/me before /api/roundtables
            relay = stack.enter_context(Relay(("127.0.0.1", 0), state))
            thread = threading.Thread(target=relay.serve_forever, daemon=True)
            thread.start()
            stack.callback(thread.join, 3)
            stack.callback(relay.shutdown)
            base_url = f"http://127.0.0.1:{relay.server_port}"
            owner_tok = self._token(state, "owner")

            st_rt, rt = _http_json(
                f"{base_url}/api/roundtables",
                method="POST",
                token=owner_tok,
                body={
                    "key": _uid(),
                    "scope": "demo",
                    "topic": "配对成员无需 /api/me 即可入会",
                    "participants": ["fresh-peer", "backend"],
                    "mode": "manual",
                },
            )
            self.assertEqual(st_rt, 200, rt)

    # ------------------------------------------------------------------
    # BUG-5: Windows bundle PS1 validation, quote escaping & PersonaJson
    # ------------------------------------------------------------------
    def test_bug5_windows_bundle_rejects_ps1_injection_and_escapes_quotes(self) -> None:
        self.assertEqual(windows_avalon_bundle.escape_ps_single_quoted("a'b'c"), "a''b''c")
        with self.assertRaises(ValueError):
            windows_avalon_bundle.escape_ps_single_quoted("bad\nline")
        with self.assertRaises(ValueError):
            windows_avalon_bundle.escape_ps_single_quoted("bad\x00null")

        with tempfile.TemporaryDirectory(dir=_TMP_DIR, prefix="t5-bug5-") as tmp:
            root = Path(tmp)
            out_zip = root / "bad.zip"
            for bad_node in ("evil'; Start-Process calc #", "bad node", "bad\nid"):
                with self.assertRaises(ValueError):
                    windows_avalon_bundle.build_portable_bundle(
                        out_zip, root=REPO_ROOT, default_node_id=bad_node
                    )
                with self.assertRaises(ValueError):
                    windows_avalon_bundle.render_install_ps1(default_node_id=bad_node)
                with self.assertRaises(ValueError):
                    windows_avalon_bundle.render_repair_ps1(default_node_id=bad_node)

            for bad_url in (
                "https://x.local'; Invoke-Expression 'whoami",
                "https://x.local\"; whoami",
                "https://x.local`whoami",
                "https://x.local$env:PATH",
                "https://user:pass@x.local:8767",
                "ftp://x.local:8767",
                "https://x.local/with space",
            ):
                with self.assertRaises(ValueError):
                    windows_avalon_bundle.build_portable_bundle(
                        out_zip, root=REPO_ROOT, default_hub_url=bad_url
                    )
                with self.assertRaises(ValueError):
                    windows_avalon_bundle.render_install_ps1(default_hub_url=bad_url)
                with self.assertRaises(ValueError):
                    windows_avalon_bundle.render_repair_ps1(default_hub_url=bad_url)

            good_zip = root / "good.zip"
            meta = windows_avalon_bundle.build_portable_bundle(
                good_zip,
                root=REPO_ROOT,
                default_form="custom-qa",
                default_node_id="win-qa-01",
                default_hub_url="https://100.64.0.10:8767",
            )
            self.assertTrue(meta["ok"])
            check = windows_avalon_bundle.verify_bundle_zip(good_zip)
            self.assertTrue(check["ok"], check["issues"])
            with zipfile.ZipFile(good_zip, "r") as zf:
                ps1 = zf.read("Install-Avalon.ps1").decode("utf-8-sig")
                repair = zf.read("Avalon-Repair.ps1").decode("utf-8-sig")
                self.assertIn("[string]$NodeId = 'win-qa-01'", ps1)
                self.assertIn("[string]$HubUrl = 'https://100.64.0.10:8767'", ps1)
                self.assertIn("$TempPersonaFile", ps1)
                self.assertIn("[IO.File]::WriteAllText($TempPersonaFile", ps1)
                self.assertIn("[string]$NodeId = 'win-qa-01'", repair)
                self.assertIn("[string]$HubUrl = 'https://100.64.0.10:8767'", repair)

    # ------------------------------------------------------------------
    # BUG-R2-2: Web UI owner acceptance of designated-acceptor thread task
    # ------------------------------------------------------------------
    def test_bug_r2_2_ui_owner_accept_designated_acceptor_sends_override(self) -> None:
        chrome_bin = os.environ.get("RELAY_CHROME") or shutil.which("google-chrome") or "/usr/bin/google-chrome"
        if not Path(chrome_bin).exists() or not shutil.which("node"):
            self.skipTest("Headless Chrome / Node CDP environment unavailable")

        with ExitStack() as stack:
            state, _relay, base_url = self._start_relay(stack)
            owner_tok = self._token(state, "owner")

            st_th, th = _http_json(
                f"{base_url}/api/threads",
                method="POST",
                token=owner_tok,
                body={"key": _uid(), "scope": "demo", "title": "UI Accept Override Test"},
            )
            self.assertEqual(st_th, 200, th)
            thread_id = th["id"]

            st_task, dispatched = _http_json(
                f"{base_url}/api/threads/{thread_id}/tasks",
                method="POST",
                token=owner_tok,
                body={
                    "key": _uid(),
                    "target": "backend",
                    "acceptor_id": "saber",
                    "goal": "验证 Web 界面机主代签收指定验收人任务",
                    "hint": "relay-sample",
                    "context": "designate saber as acceptor",
                    "acceptance": "验收通过",
                    "action": "inspect",
                    "version": "1.0",
                },
            )
            self.assertEqual(st_task, 200, dispatched)
            task_id = dispatched["id"]

            self._claim_and_finish(base_url, state, "backend", status="succeeded", text="task completed")

            # Backend must still reject owner accept WITHOUT override=True
            st_no_ov, err_no_ov = _http_json(
                f"{base_url}/api/tasks/{task_id}/accept",
                method="POST",
                token=owner_tok,
                body={"key": _uid(), "decision": "verified"},
            )
            self.assertEqual(st_no_ov, 403, err_no_ov)

            cdp_temp = self._cdp_temp_dir("t5-bugr2-2-cdp-")
            cdp_runner = r"""
import { spawn } from 'node:child_process';
import { readFile, rm } from 'node:fs/promises';
import path from 'node:path';
import { setTimeout as delay } from 'node:timers/promises';

const [url, tokenFile, chromeBin, temp, threadTitle] = process.argv.slice(2);
const token = (await readFile(tokenFile, 'utf8')).trim();

const chrome = spawn(
  chromeBin,
  [
    '--headless=new',
    '--remote-debugging-pipe',
    '--disable-sync',
    '--no-first-run',
    '--disable-background-networking',
    '--disable-dev-shm-usage',
    '--no-sandbox',
    '--user-data-dir=' + path.join(temp, 'profile'),
    'about:blank',
  ],
  { stdio: ['ignore', 'ignore', 'ignore', 'pipe', 'pipe'], env: { ...process.env, TMPDIR: temp } },
);

const pending = new Map();
let nextId = 1;
let buf = '';
chrome.stdio[4].setEncoding('utf8');
chrome.stdio[4].on('data', chunk => {
  buf += chunk;
  for (let i; (i = buf.indexOf('\0')) >= 0;) {
    const raw = buf.slice(0, i);
    buf = buf.slice(i + 1);
    if (!raw) continue;
    const msg = JSON.parse(raw);
    if (msg.id && pending.has(msg.id)) {
      const { resolve, reject } = pending.get(msg.id);
      pending.delete(msg.id);
      if (msg.error) reject(new Error(msg.error.message || JSON.stringify(msg.error)));
      else resolve(msg.result);
    }
  }
});

const send = (method, params = {}, sessionId = undefined) => new Promise((resolve, reject) => {
  const id = nextId++;
  pending.set(id, { resolve, reject });
  const payload = sessionId ? { id, method, params, sessionId } : { id, method, params };
  chrome.stdio[3].write(JSON.stringify(payload) + '\0');
});

try {
  const targets = await send('Target.getTargets');
  const page = targets.targetInfos.find(t => t.type === 'page') || (await send('Target.createTarget', { url: 'about:blank' }));
  const { sessionId } = await send('Target.attachToTarget', { targetId: page.targetId, flatten: true });
  await send('Page.enable', {}, sessionId);
  await send('Runtime.enable', {}, sessionId);
  await send('Emulation.setDeviceMetricsOverride', { width: 1440, height: 900, deviceScaleFactor: 1, mobile: false }, sessionId);

  const evalJs = async expr => {
    const r = await send('Runtime.evaluate', { expression: expr, awaitPromise: true, returnByValue: true }, sessionId);
    if (r.exceptionDetails) throw new Error(JSON.stringify(r.exceptionDetails));
    return r.result?.value;
  };
  const waitFor = async (expr, timeoutMs = 8000) => {
    const start = Date.now();
    while (Date.now() - start < timeoutMs) {
      if (await evalJs(expr)) return true;
      await delay(50);
    }
    throw new Error('Timeout waiting for: ' + expr);
  };

  await send('Page.navigate', { url }, sessionId);
  await waitFor("document.readyState === 'complete' && Boolean(document.getElementById('token') && document.getElementById('signin'))");
  await evalJs(`(() => {
    document.getElementById('token').value = ${JSON.stringify(token)};
    document.getElementById('signin').requestSubmit();
    return true;
  })()`);
  await waitFor("Boolean(document.getElementById('workspace') && !document.getElementById('workspace').hidden)");

  // Open the target thread by title
  await waitFor(`Array.from(document.querySelectorAll('#threads .thread-item, #threads button')).some(el => (el.textContent || '').includes(${JSON.stringify(threadTitle)}))`);
  await evalJs(`(() => {
    const target = Array.from(document.querySelectorAll('#threads .thread-item, #threads button')).find(el => (el.textContent || '').includes(${JSON.stringify(threadTitle)}));
    target.click();
    return true;
  })()`);
  await waitFor("Boolean(document.querySelector('.task-accept-actions button.primary'))");
  const overrideHint = await evalJs("document.querySelector('.task-panel .identity-note')?.textContent || ''");

  await evalJs("document.querySelector('.task-accept-actions button.primary').click()");
  await waitFor("Boolean(document.getElementById('notice') && !document.getElementById('notice').hidden && (document.getElementById('notice').textContent || '').includes('已签收任务验收'))");
  const noticeText = await evalJs("document.getElementById('notice')?.textContent || ''");

  console.log(JSON.stringify({ overrideHint, noticeText }));
} finally {
  const exited = new Promise(res => {
    if (chrome.exitCode !== null || chrome.signalCode !== null) res();
    else chrome.once('exit', res);
  });
  if (chrome.exitCode === null && chrome.signalCode === null) {
    await send('Browser.close').catch(() => {});
    await Promise.race([exited, delay(1500)]);
  }
  if (chrome.exitCode === null && chrome.signalCode === null) {
    chrome.kill('SIGKILL');
    await Promise.race([exited, delay(1500)]);
  }
  await rm(path.join(temp, 'profile'), { recursive: true, force: true, maxRetries: 8, retryDelay: 60 }).catch(() => {});
}
"""
            proc = subprocess.run(
                [
                    "node",
                    "--input-type=module",
                    "-",
                    base_url,
                    str(state / "tokens" / "owner"),
                    chrome_bin,
                    str(cdp_temp),
                    "UI Accept Override Test",
                ],
                input=cdp_runner,
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                check=False,
                timeout=60,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            out = json.loads(proc.stdout)
            self.assertIn("Override", out["overrideHint"])
            self.assertIn("已签收任务验收", out["noticeText"])

            st_th_after, th_after = _http_json(f"{base_url}/api/threads/{thread_id}", token=owner_tok)
            self.assertEqual(st_th_after, 200, th_after)
            t_after = next(t for t in th_after["tasks"] if t["id"] == task_id)
            self.assertEqual(t_after["acceptance_status"], "verified")
            self.assertEqual(t_after["accepted_by"], "owner")

    # ------------------------------------------------------------------
    # Low-1: merge_local_personas raises Fault(400) on malformed JSON file
    # ------------------------------------------------------------------
    def test_low_member_registry_merge_local_personas_malformed_json_file_raises_fault_400(self) -> None:
        with tempfile.TemporaryDirectory(dir=_TMP_DIR, prefix="t5-low1-") as tmp:
            state = Path(tmp) / "relay"
            state.mkdir(parents=True, exist_ok=True)
            bad_file = Path(tmp) / "bad_persona.json"
            bad_file.write_text("nonexistent.json", encoding="utf-8")

            with self.assertRaises(Fault) as ctx:
                member_registry.merge_local_personas(
                    state,
                    form_id="traveler",
                    persona_json=str(bad_file),
                )
            self.assertEqual(ctx.exception.status, 400)

    # ------------------------------------------------------------------
    # BUG-R3-4: edge_relay returns HTTP 400 JSON on non-numeric wait/max_items/status
    # ------------------------------------------------------------------
    def test_bug_r3_4_edge_relay_rejects_malformed_poll_and_reply_numeric_fields_with_400(self) -> None:
        with ExitStack() as stack:
            tmp_dir = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=_TMP_DIR, prefix="t5-bugr3-4-")))
            edge_state = tmp_dir / "edge"
            edge_state.mkdir(parents=True, exist_ok=True)
            node_secret = secrets.token_urlsafe(24)
            hub = edge_relay.EdgeHub(state_dir=edge_state)
            hub.register_node("hmac-node", node_secret)
            srv = edge_relay.create_edge_server("127.0.0.1", 0, hub=hub)
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            stack.callback(srv.server_close)
            stack.callback(srv.shutdown)
            edge_base = f"http://127.0.0.1:{srv.server_port}"

            priv = e2ee.load_or_create_identity_key(tmp_dir / "node_ed25519.key")

            def _signed_post(path: str, payload: dict) -> tuple[int, dict]:
                raw = json.dumps(payload).encode("utf-8")
                headers = {
                    "Content-Type": "application/json",
                    **e2ee.sign_rendezvous_headers(priv, node_id="peer-a", method="POST", path=path, body=raw),
                }
                conn = http.client.HTTPConnection("127.0.0.1", srv.server_port, timeout=10)
                try:
                    conn.request("POST", path, body=raw, headers=headers)
                    resp = conn.getresponse()
                    txt = resp.read().decode("utf-8", errors="replace")
                    return resp.status, json.loads(txt) if txt else {}
                finally:
                    conn.close()

            def _hmac_post(path: str, payload: dict) -> tuple[int, dict]:
                raw = json.dumps(payload).encode("utf-8")
                ts = str(int(time.time()))
                sig = edge_relay.compute_edge_signature(node_secret, "POST", path, ts, raw)
                headers = {
                    "Content-Type": "application/json",
                    "X-Avalon-Node": "hmac-node",
                    "X-Avalon-Timestamp": ts,
                    "X-Avalon-Signature": sig,
                }
                conn = http.client.HTTPConnection("127.0.0.1", srv.server_port, timeout=10)
                try:
                    conn.request("POST", path, body=raw, headers=headers)
                    resp = conn.getresponse()
                    txt = resp.read().decode("utf-8", errors="replace")
                    return resp.status, json.loads(txt) if txt else {}
                finally:
                    conn.close()

            for bad_payload in ({"wait": "abc"}, {"max_items": "bad"}, {"wait": True}, {"wait": None}):
                st, body = _signed_post("/relay/poll", bad_payload)
                self.assertEqual(st, 400, (bad_payload, body))
                self.assertIn("error", body)

            for bad_edge_poll in ({"wait": "abc"}, {"max_items": "bad"}, {"max_items": False}):
                st, body = _hmac_post("/edge/poll", bad_edge_poll)
                self.assertEqual(st, 400, (bad_edge_poll, body))
                self.assertIn("error", body)

            for bad_reply in ({"envelope_id": "env-1", "status": "bad"}, {"envelope_id": "env-1", "status": True}):
                st, body = _hmac_post("/edge/reply", bad_reply)
                self.assertEqual(st, 400, (bad_reply, body))
                self.assertIn("error", body)

    # ------------------------------------------------------------------
    # BUG-R4-1: EdgeRelayServer rejects 1e400/Infinity/NaN/bool across 6 routes with HTTP 400
    # ------------------------------------------------------------------
    def test_bug_r4_1_edge_relay_rejects_1e400_infinity_nan_and_bool_with_400(self) -> None:
        with ExitStack() as stack:
            tmp_dir = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=_TMP_DIR, prefix="t5-bugr4-1-")))
            stack.callback(shutil.rmtree, tmp_dir, ignore_errors=True)
            edge_state = tmp_dir / "edge"
            edge_state.mkdir(parents=True, exist_ok=True)
            node_secret = secrets.token_urlsafe(24)
            hub = edge_relay.EdgeHub(state_dir=edge_state)
            hub.register_node("hmac-node", node_secret)
            srv = edge_relay.create_edge_server("127.0.0.1", 0, hub=hub)
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            stack.callback(srv.server_close)
            stack.callback(srv.shutdown)

            priv = e2ee.load_or_create_identity_key(tmp_dir / "node_ed25519.key")
            pub_hex = e2ee.identity_public_hex(priv)

            def _raw_signed_post(path: str, raw_text: str) -> tuple[int, dict]:
                raw = raw_text.encode("utf-8")
                headers = {
                    "Content-Type": "application/json",
                    **e2ee.sign_rendezvous_headers(priv, node_id="peer-a", method="POST", path=path, body=raw),
                }
                conn = http.client.HTTPConnection("127.0.0.1", srv.server_port, timeout=10)
                try:
                    conn.request("POST", path, body=raw, headers=headers)
                    resp = conn.getresponse()
                    txt = resp.read().decode("utf-8", errors="replace")
                    return resp.status, json.loads(txt) if txt else {}
                finally:
                    conn.close()

            def _raw_hmac_post(path: str, raw_text: str) -> tuple[int, dict]:
                raw = raw_text.encode("utf-8")
                ts = str(int(time.time()))
                sig = edge_relay.compute_edge_signature(node_secret, "POST", path, ts, raw)
                headers = {
                    "Content-Type": "application/json",
                    "X-Avalon-Node": "hmac-node",
                    "X-Avalon-Timestamp": ts,
                    "X-Avalon-Signature": sig,
                }
                conn = http.client.HTTPConnection("127.0.0.1", srv.server_port, timeout=10)
                try:
                    conn.request("POST", path, body=raw, headers=headers)
                    resp = conn.getresponse()
                    txt = resp.read().decode("utf-8", errors="replace")
                    return resp.status, json.loads(txt) if txt else {}
                finally:
                    conn.close()

            bad_literals = ("1e400", "-1e400", "Infinity", "-Infinity", "NaN", "true", '"bad"', "null")

            # 1. /relay/poll: max_items & wait
            for lit in bad_literals:
                st, body = _raw_signed_post("/relay/poll", f'{{"max_items": {lit}}}')
                self.assertEqual(st, 400, ("/relay/poll max_items", lit, body))
                self.assertIn("error", body)
                st2, body2 = _raw_signed_post("/relay/poll", f'{{"wait": {lit}}}')
                self.assertEqual(st2, 400, ("/relay/poll wait", lit, body2))
                self.assertIn("error", body2)

            # 2. /edge/poll: max_items & wait
            for lit in bad_literals:
                st, body = _raw_hmac_post("/edge/poll", f'{{"max_items": {lit}}}')
                self.assertEqual(st, 400, ("/edge/poll max_items", lit, body))
                self.assertIn("error", body)
                st2, body2 = _raw_hmac_post("/edge/poll", f'{{"wait": {lit}}}')
                self.assertEqual(st2, 400, ("/edge/poll wait", lit, body2))
                self.assertIn("error", body2)

            # 3. /edge/reply: status
            for lit in bad_literals:
                st, body = _raw_hmac_post("/edge/reply", f'{{"envelope_id": "env-1", "status": {lit}}}')
                self.assertEqual(st, 400, ("/edge/reply status", lit, body))
                self.assertIn("error", body)

            # 4. /relay/send: ttl_seconds (with a valid envelope payload)
            env_json = json.dumps({
                "from_node": "peer-a",
                "to_node": "peer-b",
                "msg_id": "msg-r4-1",
                "nonce": "nonce-1",
                "ciphertext": "cipher-1",
            })
            for lit in bad_literals:
                raw_send = f'{{"to_node_id": "peer-b", "envelope": {env_json}, "ttl_seconds": {lit}}}'
                st, body = _raw_signed_post("/relay/send", raw_send)
                self.assertEqual(st, 400, ("/relay/send ttl_seconds", lit, body))
                self.assertIn("error", body)

            # 5. /rendezvous/pair/create: ttl_seconds (with a valid signed key offer)
            _, offer = e2ee.create_signed_key_offer(
                priv,
                node_id="peer-a",
                room_code="",
                expires_at=int(time.time()) + 300,
            )
            offer_fields = json.dumps(offer)[1:-1]
            for lit in bad_literals:
                raw_create = f'{{{offer_fields}, "code_format": "6digit", "ttl_seconds": {lit}}}'
                st, body = _raw_signed_post("/rendezvous/pair/create", raw_create)
                self.assertEqual(st, 400, ("/rendezvous/pair/create ttl_seconds", lit, body))
                self.assertIn("error", body)

            # 6. /rendezvous/register: endpoints[0].port
            for lit in bad_literals + ("0", "65536"):
                raw_reg = f'{{"node_id": "peer-a", "endpoints": [{{"kind": "lan", "host": "192.168.1.10", "port": {lit}}}]}}'
                st, body = _raw_signed_post("/rendezvous/register", raw_reg)
                self.assertEqual(st, 400, ("/rendezvous/register port", lit, body))
                self.assertIn("error", body)

            # Verify valid requests still succeed cleanly after invalid payloads
            st_reg_ok, reg_ok = _raw_signed_post(
                "/rendezvous/register",
                json.dumps({"node_id": "peer-a", "endpoints": [{"kind": "lan", "host": "192.168.1.10", "port": 8767}]}),
            )
            self.assertEqual(st_reg_ok, 200, reg_ok)
            st_pair_ok, pair_ok = _raw_signed_post(
                "/rendezvous/pair/create",
                json.dumps({**offer, "code_format": "6digit", "ttl_seconds": 120}),
            )
            self.assertEqual(st_pair_ok, 200, pair_ok)
            st_send_ok, send_ok = _raw_signed_post(
                "/relay/send",
                json.dumps({
                    "to_node_id": "peer-b",
                    "envelope": json.loads(env_json),
                    "ttl_seconds": 120,
                }),
            )
            self.assertEqual(st_send_ok, 200, send_ok)
            st_poll_ok, poll_ok = _raw_signed_post("/relay/poll", '{"wait": 0, "max_items": 8}')
            self.assertEqual(st_poll_ok, 200, poll_ok)
            st_ep_ok, ep_ok = _raw_hmac_post("/edge/poll", '{"wait": 0, "max_items": 8}')
            self.assertEqual(st_ep_ok, 200, ep_ok)

            # Direct helper hardening checks
            self.assertFalse(edge_relay.verify_edge_signature(node_secret, "POST", "/edge/poll", "NaN", b"{}", "sha256=00"))
            self.assertFalse(edge_relay.verify_edge_signature(node_secret, "POST", "/edge/poll", "inf", b"{}", "sha256=00"))
            fallback_eps = edge_relay._sanitize_endpoints([{"kind": "lan", "host": "192.168.1.10", "port": float("inf")}])
            self.assertEqual(fallback_eps[0]["port"], 8767)
            self.assertTrue(pub_hex)

    # ------------------------------------------------------------------
    # BUG-R4-2: node_federation rejects 1e400/Infinity/NaN/bool with HTTP 400 (never 500)
    # ------------------------------------------------------------------
    def test_bug_r4_2_node_federation_rejects_1e400_infinity_nan_and_bool_with_400(self) -> None:
        with ExitStack() as stack:
            state, relay, base_url = self._start_relay(stack)
            owner_tok = self._token(state, "owner")

            edge_tmp = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=_TMP_DIR, prefix="t5-bugr4-2-rv-")))
            stack.callback(shutil.rmtree, edge_tmp, ignore_errors=True)
            hub = edge_relay.EdgeHub(state_dir=edge_tmp / "rv")
            rv_srv = edge_relay.create_edge_server("127.0.0.1", 0, hub=hub)
            rv_thread = threading.Thread(target=rv_srv.serve_forever, daemon=True)
            rv_thread.start()
            stack.callback(rv_srv.server_close)
            stack.callback(rv_srv.shutdown)
            rv_url = f"http://127.0.0.1:{rv_srv.server_port}"

            def _raw_relay_post(path: str, raw_text: str, token: str) -> tuple[int, dict]:
                from urllib.parse import urlsplit
                parts = urlsplit(f"{base_url}{path}")
                conn = http.client.HTTPConnection(parts.hostname, parts.port, timeout=10)
                headers = {
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                    "Authorization": f"Bearer {token}",
                }
                try:
                    conn.request("POST", path, body=raw_text.encode("utf-8"), headers=headers)
                    resp = conn.getresponse()
                    txt = resp.read().decode("utf-8", errors="replace")
                    return resp.status, json.loads(txt) if txt else {}
                finally:
                    conn.close()

            # 1. /api/nodes/pair/start ttl_seconds edge cases
            for lit in ("1e400", "-1e400", "Infinity", "-Infinity", "NaN", "true", "null", '"bad"'):
                raw_payload = f'{{"rendezvous_url": {json.dumps(rv_url)}, "ttl_seconds": {lit}}}'
                st, body = _raw_relay_post("/api/nodes/pair/start", raw_payload, owner_tok)
                self.assertEqual(st, 400, ("/api/nodes/pair/start", lit, body))
                self.assertIn("error", body)

            # Valid ttl_seconds still succeeds cleanly
            st_ok, ok_body = _raw_relay_post(
                "/api/nodes/pair/start",
                json.dumps({"rendezvous_url": rv_url, "ttl_seconds": 60}),
                owner_tok,
            )
            self.assertEqual(st_ok, 200, ok_body)
            self.assertTrue(ok_body.get("ok"))

            # 2. /api/nodes/<id>/command wait_seconds edge cases
            fed = node_federation.NodeFederationStore(state / "central.sqlite", state_dir=state)
            relay.node_federation = fed
            fed.upsert_node(
                node_id="spoke-r4",
                form_id="traveler",
                display_name="Spoke R4",
                role="spoke",
                paired_actor="backend",
            )
            for lit in ("1e400", "Infinity", "NaN", "true", '"bad"'):
                raw_cmd = f'{{"prompt": "ping", "scope": "demo", "wait_seconds": {lit}}}'
                st, body = _raw_relay_post("/api/nodes/spoke-r4/command", raw_cmd, owner_tok)
                self.assertEqual(st, 400, ("/api/nodes/spoke-r4/command", lit, body))
                self.assertIn("error", body)

            # 3. Direct handle_pair_node_request /api/pair/nodes/sync wait_seconds edge cases
            grant = {"actor": "backend", "scope": "demo", "task": "t1"}
            for bad_wait in (float("inf"), float("-inf"), float("nan"), True, "bad"):
                with self.assertRaises(Fault) as ctx:
                    node_federation.handle_pair_node_request(
                        fed,
                        grant,
                        "POST",
                        "/api/pair/nodes/sync",
                        {"node_id": "spoke-r4", "form_id": "traveler", "wait_seconds": bad_wait},
                    )
                self.assertEqual(ctx.exception.status, 400)

            # 4. default_probe_endpoint handles non-finite / bool / malformed port and timeout cleanly
            for bad_port in (float("inf"), float("nan"), True, "bad", 99999):
                self.assertFalse(
                    node_federation.default_probe_endpoint(
                        {"host": "127.0.0.1", "port": bad_port},
                        0.2,
                        allow_loopback=True,
                    )
                )
            self.assertFalse(
                node_federation.default_probe_endpoint(
                    {"host": "127.0.0.1", "port": 8767},
                    float("nan"),
                    allow_loopback=True,
                )
            )
            self.assertFalse(
                node_federation.default_probe_endpoint(
                    {"host": "127.0.0.1", "port": 8767},
                    float("inf"),
                    allow_loopback=True,
                )
            )

    # ------------------------------------------------------------------
    # BUG-R5-1: allowances & server JSON boundary reject 1e400/Infinity/NaN/bool with 400
    # ------------------------------------------------------------------
    def test_bug_r5_1_allowances_and_server_reject_nonfinite_json_with_400(self) -> None:
        with ExitStack() as stack:
            state, _relay, base_url = self._start_relay(stack)
            owner_tok = self._token(state, "owner")

            def _raw_post(path: str, raw_text: str) -> tuple[int, dict]:
                from urllib.parse import urlsplit
                parts = urlsplit(f"{base_url}{path}")
                conn = http.client.HTTPConnection(parts.hostname, parts.port, timeout=10)
                headers = {
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                    "Authorization": f"Bearer {owner_tok}",
                }
                try:
                    conn.request("POST", path, body=raw_text.encode("utf-8"), headers=headers)
                    resp = conn.getresponse()
                    txt = resp.read().decode("utf-8", errors="replace")
                    return resp.status, json.loads(txt) if txt else {}
                finally:
                    conn.close()

            for payload in (
                '{"id":"probe","limit_5h":1000,"warning_pct":1e400}',
                '{"id":"probe","limit_5h":1000,"warning_pct":-1e400}',
                '{"id":"probe","limit_5h":1000,"critical_pct":1e400}',
                '{"id":"probe","limit_5h":1000,"warning_pct":Infinity}',
                '{"id":"probe","limit_5h":1000,"warning_pct":NaN}',
                '{"id":"probe","limit_5h":1000,"warning_pct":true}',
                '{"id":"probe","limit_5h":1000,"critical_pct":false}',
            ):
                st, body = _raw_post("/api/allowances/plans", payload)
                self.assertEqual(st, 400, (payload, body))
                self.assertIn("error", body)

            # Direct engine validation against non-finite floats & bool
            engine = allowances.AllowancesEngine(state)
            for bad_val in (float("inf"), float("-inf"), float("nan"), True, False):
                with self.assertRaises(Fault) as ctx:
                    engine.upsert_plan({"id": "probe", "limit_5h": 1000, "warning_pct": bad_val})
                self.assertEqual(ctx.exception.status, 400)
                with self.assertRaises(Fault) as ctx2:
                    engine.upsert_plan({"id": "probe", "limit_5h": 1000, "critical_pct": bad_val})
                self.assertEqual(ctx2.exception.status, 400)

            self.assertEqual(allowances._safe_int(float("inf")), 0)
            self.assertEqual(allowances._safe_int(float("-inf")), 0)
            self.assertEqual(allowances._safe_int(float("nan")), 0)
            self.assertEqual(allowances._safe_int(True), 0)

            # Valid plan still succeeds cleanly
            st_ok, ok_body = _raw_post(
                "/api/allowances/plans",
                json.dumps({"id": "probe", "limit_5h": 1000, "warning_pct": 80, "critical_pct": 95}),
            )
            self.assertEqual(st_ok, 200, ok_body)
            self.assertTrue(ok_body.get("ok"))

    # ------------------------------------------------------------------
    # BUG-R5-2: e2ee & edge_relay block NaN clock-skew/expiry bypass & 1e400 JSON poisoning
    # ------------------------------------------------------------------
    def test_bug_r5_2_e2ee_and_edge_relay_reject_nan_skew_expiry_and_1e400(self) -> None:
        with ExitStack() as stack:
            tmp_dir = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=_TMP_DIR, prefix="t5-bugr5-2-")))
            stack.callback(shutil.rmtree, tmp_dir, ignore_errors=True)
            hub = edge_relay.EdgeHub(state_dir=tmp_dir / "edge")
            srv = edge_relay.create_edge_server("127.0.0.1", 0, hub=hub)
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            stack.callback(srv.server_close)
            stack.callback(srv.shutdown)

            priv = e2ee.load_or_create_identity_key(tmp_dir / "node_ed25519.key")
            pub_hex = e2ee.identity_public_hex(priv)

            # 1. Direct e2ee clock-skew & key-offer expiry hardening
            for bad_ts in ("NaN", "nan", "Infinity", "-Infinity", "inf", "-inf", "1e400"):
                msg = e2ee.canonical_request_bytes("POST", "/rendezvous/register", bad_ts, b"{}")
                sig = e2ee.sign_bytes(priv, msg)
                self.assertFalse(
                    e2ee.verify_rendezvous_request(
                        node_id="node-a",
                        pub_hex=pub_hex,
                        timestamp_str=bad_ts,
                        signature_hex=sig,
                        method="POST",
                        path="/rendezvous/register",
                        body=b"{}",
                    ),
                    f"NaN/Inf timestamp must fail verification: {bad_ts}",
                )

                conn = http.client.HTTPConnection("127.0.0.1", srv.server_port, timeout=10)
                try:
                    conn.request(
                        "POST",
                        "/rendezvous/register",
                        body=b'{"node_id":"node-a"}',
                        headers={
                            "Content-Type": "application/json",
                            **e2ee.sign_rendezvous_headers(
                                priv,
                                node_id="node-a",
                                method="POST",
                                path="/rendezvous/register",
                                body=b'{"node_id":"node-a"}',
                                timestamp_str=bad_ts,
                            ),
                        },
                    )
                    resp = conn.getresponse()
                    _ = resp.read()
                    self.assertEqual(resp.status, 401, f"expected 401 for X-Avalon-Timestamp={bad_ts}")
                finally:
                    conn.close()

            # 2. Key-offer expires_at must reject NaN / inf / non-finite / non-positive values
            _, x_pub = e2ee.generate_ephemeral_x25519()
            for bad_exp in ("NaN", "nan", "inf", "-inf", "Infinity", "1e400", "-5", "0", float("inf"), float("-inf"), float("nan"), True):
                with self.assertRaises(e2ee.E2EEError):
                    e2ee.parse_expires_at(bad_exp)
                with self.assertRaises(e2ee.E2EEError):
                    e2ee.create_signed_key_offer(
                        priv,
                        node_id="node-a",
                        room_code="",
                        expires_at=bad_exp,
                    )
                forged_msg = json.dumps(
                    {
                        "x25519_pub": x_pub,
                        "node_id": "node-a",
                        "room_code": "",
                        "expires_at": bad_exp if not isinstance(bad_exp, float) else str(bad_exp),
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
                with self.assertRaises(e2ee.E2EEError):
                    e2ee.verify_signed_key_offer(
                        {
                            "node_id": "node-a",
                            "room_code": "",
                            "ed25519_pub": pub_hex,
                            "x25519_pub": x_pub,
                            "expires_at": bad_exp,
                            "signature": e2ee.sign_bytes(priv, forged_msg),
                        },
                        now=9e12,
                    )

            with self.assertRaises((e2ee.E2EEError, ValueError)):
                e2ee.key_offer_signing_bytes(
                    x25519_pub=x_pub,
                    node_id="node-a",
                    room_code="",
                    expires_at=float("inf"),
                )

            # 3. /rendezvous/pair/create with raw `"expires_at": 1e400` -> HTTP 400 (never 200 or JSON poisoning)
            _, good_offer = e2ee.create_signed_key_offer(
                priv,
                node_id="node-a",
                room_code="",
                expires_at=int(time.time()) + 300,
            )
            for raw_create_bytes in (
                json.dumps({**good_offer, "expires_at": "__EXP__"}).replace('"__EXP__"', "1e400").encode("utf-8"),
                json.dumps({**good_offer, "expires_at": "NaN"}).encode("utf-8"),
            ):
                conn = http.client.HTTPConnection("127.0.0.1", srv.server_port, timeout=10)
                try:
                    conn.request(
                        "POST",
                        "/rendezvous/pair/create",
                        body=raw_create_bytes,
                        headers={
                            "Content-Type": "application/json",
                            **e2ee.sign_rendezvous_headers(
                                priv,
                                node_id="node-a",
                                method="POST",
                                path="/rendezvous/pair/create",
                                body=raw_create_bytes,
                            ),
                        },
                    )
                    resp = conn.getresponse()
                    txt = resp.read().decode("utf-8", errors="replace")
                    self.assertEqual(resp.status, 400, txt)
                    parsed = json.loads(txt, parse_constant=edge_relay._reject_json_constant, parse_float=edge_relay._parse_float_strict)
                    self.assertIn("error", parsed)
                finally:
                    conn.close()

    # ------------------------------------------------------------------
    # BUG-R5-3: Relay /api/saber/* & MCP HTTP reject 1e400/Infinity/NaN with 400 (never 500)
    # ------------------------------------------------------------------
    def test_bug_r5_3_relay_saber_and_mcp_reject_nonfinite_json_with_400(self) -> None:
        with ExitStack() as stack:
            state, _relay, base_url = self._start_relay(stack)
            owner_tok = self._token(state, "owner")
            backend_tok = self._token(state, "backend")

            def _raw_relay_post(path: str, raw_text: str) -> tuple[int, dict]:
                from urllib.parse import urlsplit
                parts = urlsplit(f"{base_url}{path}")
                conn = http.client.HTTPConnection(parts.hostname, parts.port, timeout=10)
                headers = {
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                    "Authorization": f"Bearer {owner_tok}",
                }
                try:
                    conn.request("POST", path, body=raw_text.encode("utf-8"), headers=headers)
                    resp = conn.getresponse()
                    txt = resp.read().decode("utf-8", errors="replace")
                    return resp.status, json.loads(txt) if txt else {}
                finally:
                    conn.close()

            for endpoint in (
                "/api/saber/command",
                "/api/saber/memory",
                "/api/saber/heartbeat",
                "/api/saber/core-memory",
            ):
                for lit in ("1e400", "-1e400", "Infinity", "-Infinity", "NaN"):
                    st, body = _raw_relay_post(endpoint, f'{{"x": {lit}}}')
                    self.assertEqual(st, 400, (endpoint, lit, body))
                    self.assertIn("error", body)

            # Direct _saber_request serialization guard raises Fault(400), never unhandled ValueError
            with self.assertRaises(Fault) as ctx:
                server._saber_request(1, "POST", "/command", payload={"x": float("inf")})
            self.assertEqual(ctx.exception.status, 400)

            # MCP HTTP boundary also rejects 1e400 / Infinity / NaN cleanly with 400 (JSON-RPC -32700)
            mcp_srv = handoff_mcp.create_http_server(base_url, host="127.0.0.1", port=0)
            mcp_thread = threading.Thread(target=mcp_srv.serve_forever, daemon=True)
            mcp_thread.start()
            stack.callback(mcp_srv.server_close)
            stack.callback(mcp_srv.shutdown)

            for lit in ("1e400", "-1e400", "Infinity", "NaN"):
                raw_mcp = f'{{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{{"x":{lit}}}}}'.encode("utf-8")
                conn = http.client.HTTPConnection("127.0.0.1", mcp_srv.server_port, timeout=10)
                try:
                    conn.request(
                        "POST",
                        "/mcp",
                        body=raw_mcp,
                        headers={
                            "Content-Type": "application/json",
                            "Authorization": f"Bearer {backend_tok}",
                        },
                    )
                    resp = conn.getresponse()
                    txt = resp.read().decode("utf-8", errors="replace")
                    self.assertEqual(resp.status, 400, (lit, txt))
                    parsed = json.loads(txt)
                    self.assertEqual(parsed["error"]["code"], -32700)
                finally:
                    conn.close()


if __name__ == "__main__":
    unittest.main()
