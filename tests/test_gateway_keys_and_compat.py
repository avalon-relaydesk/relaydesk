"""Tests for GatewayKeyStore, multi-key auth, gzip/chunked, lenient/strict compat, CORS/private bind, secrets.env reload, failover privacy dedup, and context_window."""
from contextlib import ExitStack
from email.message import Message
import errno
import gzip
import io
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib import error

from desk.gateway_keys import GatewayKeyStore
from desk.model_gateway import (
    Gateway,
    GatewayHTTPServer,
    Handler,
    parse_secrets_env,
    read_json,
)
from desk.model_gateway_protocol import Unsupported, translate_request
from desk.model_plugins import GatewayPlugin
from desk.model_router import ModelRouter, RoutePool, UpstreamTarget


class FakeResponse(io.BytesIO):
    def __init__(self, body, mime="application/json"):
        super().__init__(body)
        self.headers = Message()
        self.headers["Content-Type"] = mime


def _encode_chunked(data: bytes, chunk_sizes=(16, 32), *, with_extension=False) -> bytes:
    parts = []
    pos = 0
    idx = 0
    while pos < len(data):
        size = chunk_sizes[idx % len(chunk_sizes)]
        chunk = data[pos:pos + size]
        ext = b";ext=1" if (with_extension and idx == 0) else b""
        parts.append(f"{len(chunk):x}".encode("ascii") + ext + b"\r\n" + chunk + b"\r\n")
        pos += len(chunk)
        idx += 1
    parts.append(b"0\r\n\r\n")
    return b"".join(parts)


def _exchange(
    gateway,
    method,
    path,
    raw_body=b"",
    headers=None,
    *,
    opener_fn=None,
    reload_fn=None,
    http_version="HTTP/1.1",
):
    hdrs = dict(headers or {})
    lines = [f"{method} {path} {http_version}", *(f"{k}: {v}" for k, v in hdrs.items()), "", ""]
    read = io.BytesIO("\r\n".join(lines).encode("latin-1") + raw_body)
    written = bytearray()
    sock = SimpleNamespace(makefile=lambda *a: read, settimeout=lambda *a: None, sendall=written.extend)
    server = SimpleNamespace(gateway=gateway)
    if reload_fn is not None:
        server.reload_config = reload_fn
    if opener_fn is not None:
        with patch("desk.model_gateway.request.build_opener", return_value=SimpleNamespace(open=opener_fn)):
            Handler(sock, ("127.0.0.1", 12345), server)
    else:
        Handler(sock, ("127.0.0.1", 12345), server)
    raw_out = bytes(written)
    head_bytes, data = raw_out.split(b"\r\n\r\n", 1)
    head_lines = head_bytes.decode("latin-1").split("\r\n")
    status = int(head_lines[0].split()[1])
    resp_headers = {}
    for line in head_lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            resp_headers[k.strip().lower()] = v.strip()
    return status, resp_headers, data


class GatewayKeyStoreTests(unittest.TestCase):
    def test_create_list_update_revoke_verify_and_zero_plaintext_on_disk(self):
        with tempfile.TemporaryDirectory() as tmp:
            keys_path = Path(tmp) / "keys.json"
            store = GatewayKeyStore(keys_path, touch_interval_seconds=60.0)
            self.assertEqual(store.list_keys(), [])

            meta, plaintext = store.create_key(
                label="Claude Code CLI",
                agent_id="claude-code",
                allowed_aliases=["fast", "auto/*"],
                rpm_limit=12,
                daily_token_limit=50000,
            )
            self.assertTrue(plaintext.startswith("avk_"))
            self.assertGreaterEqual(len(plaintext), 40)
            self.assertEqual(meta["label"], "Claude Code CLI")
            self.assertEqual(meta["agent_id"], "claude-code")
            self.assertEqual(meta["allowed_aliases"], ["fast", "auto/*"])
            self.assertEqual(meta["rpm_limit"], 12)
            self.assertEqual(meta["daily_token_limit"], 50000)
            self.assertTrue(meta["enabled"])
            self.assertIsNone(meta["last_used_at"])
            self.assertIsNone(meta["revoked_at"])
            self.assertNotIn("sha256", meta)

            # Plaintext key is NEVER persisted on disk; only sha256 hash is stored.
            disk_text = keys_path.read_text(encoding="utf-8")
            self.assertNotIn(plaintext, disk_text)
            self.assertIn("sha256", disk_text)
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(keys_path.stat().st_mode), 0o600)

            listed = store.list_keys()
            self.assertEqual(len(listed), 1)
            self.assertNotIn("sha256", listed[0])
            self.assertEqual(listed[0]["key_id"], meta["key_id"])

            # Verify allowed alias, glob match, disallowed alias, wrong key.
            verified = store.verify_key(plaintext, alias="fast")
            self.assertIsNotNone(verified)
            self.assertNotIn("sha256", verified)
            self.assertIsNotNone(verified["last_used_at"])
            self.assertIsNotNone(store.verify_key(plaintext, alias="auto/gpt-5"))
            self.assertIsNone(store.verify_key(plaintext, alias="expensive"))
            self.assertIsNone(store.verify_key("avk_wrong_key"))

            # Cross-process freshness: a separate store instance observes disk mutations immediately.
            peer_store = GatewayKeyStore(keys_path)
            self.assertIsNotNone(peer_store.verify_key(plaintext, alias="fast"))

            # Update disables key -> verify fails; re-enable -> verify succeeds.
            updated = store.update_key(meta["key_id"], {"enabled": False, "label": "Paused CLI"})
            self.assertFalse(updated["enabled"])
            self.assertEqual(updated["label"], "Paused CLI")
            self.assertIsNone(peer_store.verify_key(plaintext, alias="fast"))

            store.update_key(meta["key_id"], {"enabled": True})
            self.assertIsNotNone(peer_store.verify_key(plaintext, alias="fast"))

            with self.assertRaises(ValueError):
                store.update_key(meta["key_id"], {"sha256": "0" * 64})

            # Revoke permanently disables key and blocks re-enable.
            revoked = store.revoke_key(meta["key_id"])
            self.assertFalse(revoked["enabled"])
            self.assertIsNotNone(revoked["revoked_at"])
            self.assertIsNone(peer_store.verify_key(plaintext, alias="fast"))
            with self.assertRaises(ValueError):
                store.update_key(meta["key_id"], {"enabled": True})

    def test_last_used_at_throttling(self):
        with tempfile.TemporaryDirectory() as tmp:
            keys_path = Path(tmp) / "keys.json"
            usage_path = Path(tmp) / "keys-usage.json"
            store = GatewayKeyStore(keys_path, touch_interval_seconds=60.0)
            meta, raw_key = store.create_key(label="Throttle Test", agent_id="codex")
            before_keys_text = keys_path.read_text(encoding="utf-8")
            with patch.object(store, "_save_locked", wraps=store._save_locked) as save_spy, \
                 patch.object(store, "_save_usage_locked", wraps=store._save_usage_locked) as usage_spy:
                # First verification writes last_used_at to keys-usage.json ONLY (never touches keys.json).
                first = store.verify_key(raw_key)
                self.assertIsNotNone(first)
                self.assertIsNotNone(first["last_used_at"])
                self.assertEqual(save_spy.call_count, 0)
                self.assertEqual(usage_spy.call_count, 1)
                self.assertTrue(usage_path.is_file())
                if os.name != "nt":
                    self.assertEqual(stat.S_IMODE(usage_path.stat().st_mode), 0o600)
                self.assertEqual(keys_path.read_text(encoding="utf-8"), before_keys_text)

                # Repeated verification inside touch_interval skips disk write too.
                second = store.verify_key(raw_key)
                self.assertIsNotNone(second)
                self.assertEqual(save_spy.call_count, 0)
                self.assertEqual(usage_spy.call_count, 1)

            # A fresh store merges last_used_at from keys-usage.json in list_keys() and get_key().
            reader = GatewayKeyStore(keys_path)
            listed = reader.list_keys()
            self.assertEqual(len(listed), 1)
            self.assertEqual(listed[0]["key_id"], meta["key_id"])
            self.assertIsNotNone(listed[0]["last_used_at"])
            self.assertEqual(reader.get_key(meta["key_id"])["last_used_at"], listed[0]["last_used_at"])

    def test_windows_key_read_retry_sees_revocation_and_never_reuses_stale_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "keys.json"
            writer, reader = GatewayKeyStore(path), GatewayKeyStore(path)
            meta, raw = writer.create_key(label="fixture", agent_id="writer")
            self.assertIsNotNone(reader.verify_key(raw))
            writer.revoke_key(meta["key_id"])
            complete = path.read_text(encoding="utf-8")
            with patch("desk.gateway_keys._is_windows_retryable_oserror", return_value=True), \
                 patch("desk.gateway_keys.time.sleep") as sleep, \
                 patch.object(Path, "read_text", side_effect=[PermissionError(), complete]) as read:
                self.assertIsNone(reader.verify_key(raw))
                self.assertEqual(read.call_count, 2)
                sleep.assert_called_once()

    def test_cross_process_concurrency_prevents_revoked_key_resurrection_and_tracks_inode(self):
        import sys

        with tempfile.TemporaryDirectory() as tmp:
            keys_path = Path(tmp) / "keys.json"
            ctrl_store = GatewayKeyStore(keys_path, touch_interval_seconds=0.0)
            data_store = GatewayKeyStore(keys_path, touch_interval_seconds=0.0)

            meta_a, raw_a = ctrl_store.create_key(label="Key A", agent_id="agent-a")
            meta_b, raw_b = ctrl_store.create_key(label="Key B", agent_id="agent-b")
            # Warm data_store cache.
            self.assertIsNotNone(data_store.verify_key(raw_a))

            # Verify _file_sig_for returns 3-tuple (mtime_ns, size, ino) so same-mtime/same-size replace is detected.
            sig1 = data_store._file_sig_for(keys_path)
            self.assertIsNotNone(sig1)
            self.assertEqual(len(sig1), 3)

            # Deterministic interleaving: control plane revokes key A right as data plane touches usage.
            orig_save_usage = data_store._save_usage_locked
            interleaved = {"done": False}

            def _interleaved_usage(kid, ts):
                if not interleaved["done"]:
                    interleaved["done"] = True
                    ctrl_store.revoke_key(meta_a["key_id"])
                return orig_save_usage(kid, ts)

            with patch.object(data_store, "_save_usage_locked", side_effect=_interleaved_usage):
                data_store.verify_key(raw_a)

            # Key A MUST stay revoked (never resurrected by data_store touching usage!).
            self.assertIsNone(data_store.verify_key(raw_a))
            self.assertIsNone(ctrl_store.verify_key(raw_a))
            self.assertFalse(GatewayKeyStore(keys_path).get_key(meta_a["key_id"])["enabled"])
            self.assertIsNotNone(GatewayKeyStore(keys_path).get_key(meta_a["key_id"])["revoked_at"])

            # Cross-process writer stress: 2 child processes create keys concurrently while parent verifies key B.
            child_code = (
                "import sys\n"
                "from desk.gateway_keys import GatewayKeyStore\n"
                "s = GatewayKeyStore(sys.argv[1])\n"
                "for i in range(4):\n"
                "    s.create_key(label=f'{sys.argv[2]}-{i}', agent_id=f'agent-{sys.argv[2]}')\n"
            )
            p1 = subprocess.Popen([sys.executable, "-c", child_code, str(keys_path), "p1"])
            p2 = subprocess.Popen([sys.executable, "-c", child_code, str(keys_path), "p2"])
            try:
                for _ in range(12):
                    self.assertIsNotNone(data_store.verify_key(raw_b))
                    time.sleep(0.01)
                self.assertEqual(p1.wait(timeout=20), 0)
                self.assertEqual(p2.wait(timeout=20), 0)
            finally:
                for p in (p1, p2):
                    if p.poll() is None:
                        p.kill()
                    p.wait(timeout=10)

            # All 2 initial + 8 child-created keys must be intact, and key A still revoked!
            final_keys = GatewayKeyStore(keys_path).list_keys()
            self.assertEqual(len(final_keys), 10)
            by_id = {k["key_id"]: k for k in final_keys}
            self.assertFalse(by_id[meta_a["key_id"]]["enabled"])
            self.assertIsNotNone(by_id[meta_a["key_id"]]["revoked_at"])
            self.assertIsNotNone(by_id[meta_b["key_id"]]["last_used_at"])
            self.assertTrue((Path(tmp) / "keys.lock.sqlite").exists())


class GatewayKeysAndCompatTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.profile_dir = Path(self.tmp.name) / "model-profiles"
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        self.master_key = "master-gateway-secret-0123456789abcdef"
        self.env = {
            "RELAYDESK_MODEL_KEY": self.master_key,
            "UP_BASE": "https://provider.example/v1",
            "UP_KEY": "provider-secret-alpha",
            "UP2_BASE": "https://backup.example/v1",
            "UP2_KEY": "provider-secret-beta",
        }
        self.base_cfg = {
            "models": {
                "chat": {
                    "base_url_env": "UP_BASE",
                    "api_key_env": "UP_KEY",
                    "model": "gpt-5",
                    "protocols": ["chat"],
                    "context_window": 400000,
                },
                "messages": {
                    "base_url_env": "UP_BASE",
                    "api_key_env": "UP_KEY",
                    "model": "claude-sonnet-4",
                    "protocols": ["messages"],
                    "translation_max_tokens": 1024,
                    "context_window": 200000,
                },
                "gemini": {
                    "base_url_env": "UP_BASE",
                    "api_key_env": "UP_KEY",
                    "model": "gemini-2.5-pro",
                    "protocols": ["gemini"],
                    "context_window": 1048576,
                },
            }
        }

    @staticmethod
    def _ok_chat_opener(captured=None, content="ok", prompt_tokens=10, completion_tokens=5):
        def opener(req, timeout):
            body = json.loads(req.data.decode("utf-8"))
            if captured is not None:
                captured.append((req, body))
            if "/messages" in req.full_url:
                return FakeResponse(json.dumps({
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "text", "text": content}],
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": prompt_tokens, "output_tokens": completion_tokens},
                }).encode("utf-8"))
            if ":generateContent" in req.full_url:
                return FakeResponse(json.dumps({
                    "candidates": [{"content": {"role": "model", "parts": [{"text": content}]}, "finishReason": "STOP", "index": 0}],
                    "usageMetadata": {"promptTokenCount": prompt_tokens, "candidatesTokenCount": completion_tokens, "totalTokenCount": prompt_tokens + completion_tokens},
                }).encode("utf-8"))
            return FakeResponse(json.dumps({
                "choices": [{"message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens},
            }).encode("utf-8"))
        return opener

    def test_persistent_read_error_returns_safe_503_instead_of_using_cached_key(self):
        gw = Gateway(self.base_cfg, self.env, profile_dir=self.profile_dir)
        meta, token = gw.key_store.create_key(label="fixture", agent_id="writer")
        self.assertIsNotNone(gw.key_store.verify_key(token))
        GatewayKeyStore(gw.key_store.path).revoke_key(meta["key_id"])
        headers = {"Authorization": "Bearer " + token}
        with patch("desk.gateway_keys._is_windows_retryable_oserror", return_value=True), \
             patch("desk.gateway_keys.time.sleep"), \
             patch.object(Path, "read_text", side_effect=PermissionError("private-details")) as read:
            status, _, response = _exchange(gw, "GET", "/v1/models", headers=headers)
            self.assertEqual(status, 503)
            self.assertNotIn("private-details", str(response))
            self.assertEqual(read.call_count, 6)
        self.assertEqual(_exchange(gw, "GET", "/v1/models", headers=headers)[0], 401)

    @unittest.skipUnless(shutil.which("node"), "Node is required to exercise the gateway key forms")
    def test_key_forms_preserve_empty_and_unlisted_scopes_and_require_explicit_all(self):
        # Render the real editor and submit both forms. Only the DOM and API transport are fakes.
        script = r"""
const assert = require('node:assert/strict');
class Element {
  constructor(tag) {
    this.tag = tag;
    this.children = [];
    this.dataset = {};
    this.events = {};
    this.value = this.textContent = '';
    this.checked = this.disabled = false;
  }
  append(...items) { this.children.push(...items); }
  replaceChildren(...items) { this.children = items; }
  all() { return [this, ...this.children.flatMap(node => node.all())]; }
  contains(node) { return this.all().includes(node); }
  setAttribute(name, value) { this[name] = value; }
  removeAttribute(name) { delete this[name]; }
  addEventListener(type, fn) { this.events[type] = fn; }
  fire(type) { return this.events[type]({preventDefault() {}}); }
  showModal() { this.open = true; }
  close() { this.open = false; this.fire('close'); }
}
const host = new Element('div');
global.document = {body: new Element('body'), createElement: tag => new Element(tag),
                   getElementById: id => document.body.all().find(node => node.id === id)};
global.window = {};
let key;
const writes = [];
global.api = async (path, data, method) => {
  if (!method) return {keys: [key], master_key_configured: true};
  writes.push({path, method, data});
  return {};
};
require(process.argv[2]);
const render = routeAliases => window.AvalonGatewayEditor.renderKeysPanel(host, {routeAliases});
const click = text => host.all().find(el => el.tag === 'button' && el.textContent === text).fire('click');
const textOf = el => el.all().map(child => child.textContent).join(' ');
const checks = form => form.all().filter(el => el.type === 'checkbox');
function toggle(input) {
  assert.equal(input.disabled, false);
  input.checked = !input.checked;
  input.fire('change');
}
async function edit(initial, test) {
  key = {key_id: 'fixture', enabled: true, label: 'old', allowed_aliases: initial};
  await render(['chat', 'messages']);
  await click('编辑权限');
  const form = document.getElementById('gw-key-edit-dialog').all().find(el => el.tag === 'form');
  test(form, ...checks(form));
  form.all().find(el => el.tag === 'input').value = 'renamed';
  await form.fire('submit');
  assert.equal(writes.length, 1);
  const {path, method, data} = writes.pop();
  assert.equal(path, '/gateway/keys/fixture');
  assert.equal(method, 'PATCH');
  assert.equal(data.label, 'renamed');
  return data;
}
async function run() {
  const empty = await edit([], (form, all) => {
    assert.match(textOf(host), /无路由权限/);
    assert.match(textOf(form), /无路由权限/);
    assert.equal(all.checked, false);
  });
  assert.ok(!('allowed_aliases' in empty));
  const revoked = await edit(['chat'], (form, all, chat) => {
    assert.equal(chat.checked, true);
    toggle(chat);
    assert.match(textOf(form), /无路由权限/);
  });
  assert.deepEqual(revoked.allowed_aliases, []);
  const unrestricted = await edit(null, (form, all, chat) => {
    assert.equal(all.checked, true);
    assert.equal(chat.disabled, true);
    assert.match(textOf(host), /全部路由/);
  });
  assert.ok(!('allowed_aliases' in unrestricted));
  const grant = await edit([], (form, all) => toggle(all));
  assert.equal(grant.allowed_aliases, null);
  const patterns = await edit(['auto/*', 'retired', 'chat'], (form, all, ...items) => {
    assert.match(textOf(form), /auto\/\*（通配符）/);
    assert.match(textOf(form), /retired（当前未列出）/);
    toggle(all);
    toggle(all);
    toggle(items.find(item => !item.checked));
  });
  assert.deepEqual(patterns.allowed_aliases, ['auto/*', 'retired', 'chat', 'messages']);
  for (const routes of [[], ['chat']]) {
    await render(routes);
    await click('＋ 签发外部 Agent 密钥');
    const form = host.all().find(el => el.tag === 'form');
    const [label, agent] = form.all().filter(el => el.tag === 'input');
    label.value = 'test';
    agent.value = 'sample';
    const [all, chat] = checks(form);
    assert.equal(all.checked, false);
    await form.fire('submit');
    assert.equal(writes.length, 0);
    toggle(chat || all);
    await form.fire('submit');
    assert.equal(writes.length, 1);
    const {method, data} = writes.pop();
    assert.equal(method, 'POST');
    assert.deepEqual(data.allowed_aliases, chat ? ['chat'] : null);
  }
}
run().catch(err => { console.error(err); process.exitCode = 1; });
"""
        editor = Path(__file__).resolve().parents[1] / "web" / "gateway-editor.js"
        subprocess.run(["node", "-", str(editor)], input=script, encoding="utf-8", check=True, timeout=15)

    def test_empty_key_scope_hides_models_and_denies_calls_until_explicit_grant(self):
        gw = Gateway(self.base_cfg, self.env, profile_dir=self.profile_dir)
        self.addCleanup(gw.close)
        store = GatewayKeyStore(self.profile_dir / "keys.json")
        meta, raw = store.create_key(label="test", agent_id="fixture", allowed_aliases=["chat"])
        key_id = meta["key_id"]
        auth = {"Authorization": "Bearer " + raw}
        store.update_key(key_id, {"allowed_aliases": []})
        self.assertEqual(store.update_key(key_id, {"label": "renamed"})["allowed_aliases"], [])
        for path, field in (("/v1/models", "data"), ("/v1beta/models", "models")):
            status, _, data = _exchange(gw, "GET", path, headers=auth)
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(data)[field], [])
        body = b'{"model":"chat","messages":[{"role":"user","content":"hi"}]}'
        headers = {**auth, "Content-Type": "application/json", "Content-Length": str(len(body))}
        captured = []
        status, _, _ = _exchange(gw, "POST", "/v1/chat/completions", body, headers,
                                 opener_fn=self._ok_chat_opener(captured))
        self.assertEqual(status, 403)
        self.assertEqual(captured, [])
        store.update_key(key_id, {"allowed_aliases": None})
        self.assertIsNone(store.update_key(key_id, {"label": "all"})["allowed_aliases"])
        self.assertIsNotNone(store.verify_key(raw, alias="future"))
        status, _, _ = _exchange(gw, "POST", "/v1/chat/completions", body, headers,
                                 opener_fn=self._ok_chat_opener())
        self.assertEqual(status, 200)

    def test_multi_key_auth_metadata_permissions_budgets_and_revocation(self):
        seen_meta = []

        class MetaProbePlugin(GatewayPlugin):
            name = "meta_probe"

            def before_route(self, ctx, payload):
                seen_meta.append({
                    "agent": ctx.agent,
                    "authenticated_agent": ctx.metadata.get("authenticated_agent"),
                    "authenticated_key_id": ctx.metadata.get("authenticated_key_id"),
                    "key_rpm_limit": ctx.metadata.get("key_rpm_limit"),
                    "key_daily_token_limit": ctx.metadata.get("key_daily_token_limit"),
                })
                return payload

        gw = Gateway(self.base_cfg, self.env, profile_dir=self.profile_dir)
        self.addCleanup(gw.close)
        gw.plugins.append(MetaProbePlugin())

        store = GatewayKeyStore(self.profile_dir / "keys.json")
        key_meta, raw_key = store.create_key(
            label="Claude Key",
            agent_id="claude-code",
            allowed_aliases=["chat"],
            rpm_limit=2,
            daily_token_limit=500,
        )

        # Scoped key sees only allowed models on /v1/models and is blocked from admin endpoints (403).
        st, _, data = _exchange(gw, "GET", "/v1/models", headers={"Authorization": "Bearer " + raw_key})
        self.assertEqual(st, 200)
        self.assertEqual([m["id"] for m in json.loads(data)["data"]], ["chat"])

        for admin_method, admin_path, body_bytes in [
            ("GET", "/v1/gateway/status", b""),
            ("GET", "/v1/gateway/usage", b""),
            ("POST", "/v1/gateway/reload", b"{}"),
            ("POST", "/v1/gateway/unrest", b'{"all": true}'),
        ]:
            st_a, _, _ = _exchange(
                gw, admin_method, admin_path, body_bytes,
                headers={"Authorization": "Bearer " + raw_key, "Content-Type": "application/json", "Content-Length": str(len(body_bytes))},
            )
            self.assertEqual(st_a, 403)

        # Allowed alias succeeds, binds authenticated_agent even if header tries to spoof agent.
        req_body = json.dumps({"model": "chat", "messages": [{"role": "user", "content": "hi"}]}).encode("utf-8")
        headers = {
            "Authorization": "Bearer " + raw_key,
            "X-Avalon-Agent": "spoofed-agent",
            "Content-Type": "application/json",
            "Content-Length": str(len(req_body)),
        }
        st1, _, _ = _exchange(gw, "POST", "/v1/chat/completions", req_body, headers=headers, opener_fn=self._ok_chat_opener())
        self.assertEqual(st1, 200)
        self.assertEqual(seen_meta[-1], {
            "agent": "claude-code",
            "authenticated_agent": "claude-code",
            "authenticated_key_id": key_meta["key_id"],
            "key_rpm_limit": 2,
            "key_daily_token_limit": 500,
        })
        self.assertIn("claude-code", gw.usage_report()["by_agent"])
        self.assertNotIn("spoofed-agent", gw.usage_report()["by_agent"])

        # Disallowed alias returns 403.
        bad_alias_body = json.dumps({"model": "messages", "messages": [{"role": "user", "content": "hi"}], "max_tokens": 16}).encode("utf-8")
        st_forbid, _, _ = _exchange(
            gw, "POST", "/v1/messages", bad_alias_body,
            headers={"x-api-key": raw_key, "Content-Type": "application/json", "Content-Length": str(len(bad_alias_body))},
            opener_fn=self._ok_chat_opener(),
        )
        self.assertEqual(st_forbid, 403)

        # Second call succeeds; third call exceeds key rpm_limit=2 -> 429.
        st2, _, _ = _exchange(gw, "POST", "/v1/chat/completions", req_body, headers=headers, opener_fn=self._ok_chat_opener())
        self.assertEqual(st2, 200)
        st3, _, _ = _exchange(gw, "POST", "/v1/chat/completions", req_body, headers=headers, opener_fn=self._ok_chat_opener())
        self.assertEqual(st3, 429)

        # Daily token limit enforcement on a fresh key.
        _, tight_key = store.create_key(label="Tight", agent_id="tight-agent", daily_token_limit=12)
        tight_hdrs = {"Authorization": "Bearer " + tight_key, "Content-Type": "application/json", "Content-Length": str(len(req_body))}
        st_t1, _, _ = _exchange(
            gw, "POST", "/v1/chat/completions", req_body, headers=tight_hdrs,
            opener_fn=self._ok_chat_opener(prompt_tokens=10, completion_tokens=5),
        )
        self.assertEqual(st_t1, 200)
        st_t2, _, _ = _exchange(gw, "POST", "/v1/chat/completions", req_body, headers=tight_hdrs, opener_fn=self._ok_chat_opener())
        self.assertEqual(st_t2, 429)

        # Revoking key immediately yields 401 without restarting Gateway.
        store.revoke_key(key_meta["key_id"])
        st_rev, _, _ = _exchange(gw, "GET", "/v1/models", headers={"Authorization": "Bearer " + raw_key})
        self.assertEqual(st_rev, 401)

    def test_coexisting_auth_headers_accept_any_valid_gateway_key(self):
        gw = Gateway(self.base_cfg, self.env, profile_dir=self.profile_dir)
        self.addCleanup(gw.close)
        store = GatewayKeyStore(self.profile_dir / "keys.json")
        _, avk_key = store.create_key(label="Multi-Hdr", agent_id="claude-code")

        # Authorization valid + placeholder x-api-key -> 200 (fixes previous all(...) false 401).
        st1, _, _ = _exchange(gw, "GET", "/v1/models", headers={
            "Authorization": "Bearer " + self.master_key,
            "x-api-key": "placeholder-not-a-real-key",
        })
        self.assertEqual(st1, 200)

        # Placeholder Authorization + valid x-api-key -> 200.
        st2, _, _ = _exchange(gw, "GET", "/v1/models", headers={
            "Authorization": "Bearer placeholder-not-a-real-key",
            "x-api-key": avk_key,
        })
        self.assertEqual(st2, 200)

        # Placeholder Authorization + valid x-goog-api-key -> 200.
        st3, _, _ = _exchange(gw, "GET", "/v1beta/models", headers={
            "Authorization": "Bearer dummy",
            "x-goog-api-key": avk_key,
        })
        self.assertEqual(st3, 200)

        # Both headers invalid -> 401.
        st4, _, _ = _exchange(gw, "GET", "/v1/models", headers={
            "Authorization": "Bearer wrong-1",
            "x-api-key": "wrong-2",
        })
        self.assertEqual(st4, 401)

    def test_gzip_chunked_and_zip_bomb_protection(self):
        gw = Gateway(self.base_cfg, self.env, profile_dir=self.profile_dir)
        self.addCleanup(gw.close)
        captured = []
        payload_bytes = json.dumps({
            "model": "chat",
            "messages": [{"role": "user", "content": "hello compressed world"}],
        }).encode("utf-8")

        # 1. Content-Encoding: gzip with Content-Length
        gz_bytes = gzip.compress(payload_bytes)
        st_gz, _, data_gz = _exchange(
            gw, "POST", "/v1/chat/completions", gz_bytes,
            headers={
                "Authorization": "Bearer " + self.master_key,
                "Content-Type": "application/json; charset=utf-8",
                "Content-Encoding": "gzip",
                "Content-Length": str(len(gz_bytes)),
            },
            opener_fn=self._ok_chat_opener(captured),
        )
        self.assertEqual(st_gz, 200)
        self.assertEqual(json.loads(data_gz)["choices"][0]["message"]["content"], "ok")
        self.assertEqual(captured[-1][1]["messages"][0]["content"], "hello compressed world")

        # 2. Transfer-Encoding: chunked (multi-chunk with chunk extension)
        chunked_bytes = _encode_chunked(payload_bytes, chunk_sizes=(7, 13, 19), with_extension=True)
        st_ch, _, _ = _exchange(
            gw, "POST", "/v1/chat/completions", chunked_bytes,
            headers={
                "Authorization": "Bearer " + self.master_key,
                "Content-Type": "application/json",
                "Transfer-Encoding": "chunked",
            },
            opener_fn=self._ok_chat_opener(captured),
        )
        self.assertEqual(st_ch, 200)
        self.assertEqual(captured[-1][1]["messages"][0]["content"], "hello compressed world")

        # 3. Combined Transfer-Encoding: chunked + Content-Encoding: gzip
        chunked_gz = _encode_chunked(gz_bytes, chunk_sizes=(10, 11))
        st_both, _, _ = _exchange(
            gw, "POST", "/v1/chat/completions", chunked_gz,
            headers={
                "Authorization": "Bearer " + self.master_key,
                "Content-Type": "application/json",
                "Transfer-Encoding": "chunked",
                "Content-Encoding": "gzip",
            },
            opener_fn=self._ok_chat_opener(captured),
        )
        self.assertEqual(st_both, 200)

        # 4. Zip bomb rejected with 413 without OOM.
        bomb_plain = b'{"model":"chat","messages":[{"role":"user","content":"' + (b"A" * 200000) + b'"}]}'
        bomb_gz = gzip.compress(bomb_plain)
        self.assertLess(len(bomb_gz), 4096)
        with patch("desk.model_gateway.MAX_REQUEST_BYTES", 4096):
            st_bomb, _, _ = _exchange(
                gw, "POST", "/v1/chat/completions", bomb_gz,
                headers={
                    "Authorization": "Bearer " + self.master_key,
                    "Content-Type": "application/json",
                    "Content-Encoding": "gzip",
                    "Content-Length": str(len(bomb_gz)),
                },
                opener_fn=self._ok_chat_opener(captured),
            )
        self.assertEqual(st_bomb, 413)

        # 5. Corrupt gzip -> 400; unsupported encoding -> 415.
        st_bad_gz, _, _ = _exchange(
            gw, "POST", "/v1/chat/completions", b"not-a-gzip-stream",
            headers={
                "Authorization": "Bearer " + self.master_key,
                "Content-Type": "application/json",
                "Content-Encoding": "gzip",
                "Content-Length": "17",
            },
        )
        self.assertEqual(st_bad_gz, 400)

        st_br, _, _ = _exchange(
            gw, "POST", "/v1/chat/completions", payload_bytes,
            headers={
                "Authorization": "Bearer " + self.master_key,
                "Content-Type": "application/json",
                "Content-Encoding": "br",
                "Content-Length": str(len(payload_bytes)),
            },
        )
        self.assertEqual(st_br, 415)

    def test_lenient_stripping_header_strict_422_and_optional_unrepresentable_strip(self):
        # Default lenient mode strips common cross-protocol metadata and emits X-Avalon-Stripped-Fields.
        gw_lenient = Gateway(self.base_cfg, self.env)
        self.addCleanup(gw_lenient.close)
        captured = []

        chat_to_msg = json.dumps({
            "model": "messages",
            "messages": [
                {"role": "developer", "content": "be concise"},
                {"role": "user", "content": [{"type": "text", "text": "hello", "cache_control": {"type": "ephemeral"}}]},
            ],
            "user": "user-42",
            "seed": 7,
            "metadata": {"trace": "abc"},
            "reasoning_effort": "medium",
            "service_tier": "auto",
            "store": False,
            "top_logprobs": 2,
            "tools": [{"type": "function", "function": {"name": "ping", "parameters": {"type": "object"}, "strict": True}}],
        }).encode("utf-8")
        st, hdrs, _ = _exchange(
            gw_lenient, "POST", "/v1/chat/completions", chat_to_msg,
            headers={"Authorization": "Bearer " + self.master_key, "Content-Type": "application/json", "Content-Length": str(len(chat_to_msg))},
            opener_fn=self._ok_chat_opener(captured),
        )
        self.assertEqual(st, 200)
        stripped_hdr = {item.strip() for item in hdrs.get("x-avalon-stripped-fields", "").split(",") if item.strip()}
        for expected in ("user", "seed", "metadata", "reasoning_effort", "service_tier", "store", "top_logprobs", "cache_control", "strict"):
            self.assertIn(expected, stripped_hdr)
        snap = gw_lenient.status_snapshot()
        self.assertEqual(snap["protocol_compat_mode"], "lenient")
        self.assertGreaterEqual(snap["stripped_fields"].get("user", 0), 1)

        # Anthropic Messages -> OpenAI Chat strips metadata/cache_control/anthropic-beta cleanly.
        msg_to_chat = json.dumps({
            "model": "chat",
            "max_tokens": 64,
            "system": [{"type": "text", "text": "rules", "cache_control": {"type": "ephemeral"}}],
            "messages": [{"role": "user", "content": [{"type": "text", "text": "hi", "cache_control": {"type": "ephemeral"}}]}],
            "metadata": {"user_id": "u1"},
            "service_tier": "auto",
            "top_k": 40,
        }).encode("utf-8")
        st_m, hdrs_m, _ = _exchange(
            gw_lenient, "POST", "/v1/messages", msg_to_chat,
            headers={
                "Authorization": "Bearer " + self.master_key,
                "anthropic-beta": "prompt-caching-2024-07-31",
                "Content-Type": "application/json",
                "Content-Length": str(len(msg_to_chat)),
            },
            opener_fn=self._ok_chat_opener(captured),
        )
        self.assertEqual(st_m, 200)
        self.assertIn("anthropic-beta", hdrs_m.get("x-avalon-stripped-fields", ""))
        self.assertIn("cache_control", hdrs_m.get("x-avalon-stripped-fields", ""))
        self.assertIsNone(captured[-1][0].get_header("Anthropic-beta"))

        # Chat -> Gemini strips parallel_tool_calls and user cleanly.
        chat_to_gem = json.dumps({
            "model": "gemini",
            "messages": [{"role": "user", "content": "hi"}],
            "parallel_tool_calls": False,
            "user": "u2",
        }).encode("utf-8")
        st_g, hdrs_g, _ = _exchange(
            gw_lenient, "POST", "/v1/chat/completions", chat_to_gem,
            headers={"Authorization": "Bearer " + self.master_key, "Content-Type": "application/json", "Content-Length": str(len(chat_to_gem))},
            opener_fn=self._ok_chat_opener(captured),
        )
        self.assertEqual(st_g, 200)
        self.assertIn("parallel_tool_calls", hdrs_g.get("x-avalon-stripped-fields", ""))
        self.assertIn("user", hdrs_g.get("x-avalon-stripped-fields", ""))

        # By default (strip_unrepresentable_controls=False), thinking & logprobs stay 422.
        thinking_body = json.dumps({
            "model": "chat", "max_tokens": 16, "thinking": {"type": "adaptive"},
            "messages": [{"role": "user", "content": "hi"}],
        }).encode("utf-8")
        st_th, _, _ = _exchange(
            gw_lenient, "POST", "/v1/messages", thinking_body,
            headers={"Authorization": "Bearer " + self.master_key, "Content-Type": "application/json", "Content-Length": str(len(thinking_body))},
            opener_fn=self._ok_chat_opener(captured),
        )
        self.assertEqual(st_th, 422)

        # Opt-in strip_unrepresentable_controls=True strips thinking & logprobs too.
        gw_opt = Gateway(self.base_cfg | {"strip_unrepresentable_controls": True}, self.env)
        self.addCleanup(gw_opt.close)
        st_th2, hdrs_th2, _ = _exchange(
            gw_opt, "POST", "/v1/messages", thinking_body,
            headers={"Authorization": "Bearer " + self.master_key, "Content-Type": "application/json", "Content-Length": str(len(thinking_body))},
            opener_fn=self._ok_chat_opener(captured),
        )
        self.assertEqual(st_th2, 200)
        self.assertIn("thinking", hdrs_th2.get("x-avalon-stripped-fields", ""))

        # Strict mode rejects metadata fields with 422.
        gw_strict = Gateway(self.base_cfg | {"protocol_compat_mode": "strict"}, self.env)
        self.addCleanup(gw_strict.close)
        st_s, _, _ = _exchange(
            gw_strict, "POST", "/v1/chat/completions", chat_to_msg,
            headers={"Authorization": "Bearer " + self.master_key, "Content-Type": "application/json", "Content-Length": str(len(chat_to_msg))},
            opener_fn=self._ok_chat_opener(captured),
        )
        self.assertEqual(st_s, 422)

        # Direct translate_request helper API checks.
        translated, stripped_list = translate_request(
            "chat", "messages",
            {"model": "m", "messages": [{"role": "user", "content": "hi"}], "user": "u1", "seed": 9},
            default_max_tokens=128, compat_mode="lenient", return_stripped=True,
        )
        self.assertEqual(translated["max_tokens"], 128)
        self.assertEqual(set(stripped_list), {"user", "seed"})
        with self.assertRaises(Unsupported):
            translate_request(
                "chat", "messages",
                {"model": "m", "messages": [{"role": "user", "content": "hi"}], "user": "u1"},
                default_max_tokens=128, compat_mode="strict",
            )

    def test_cors_origin_allowlist_options_and_private_network_validation(self):
        # Default empty allowed_origins rejects browser Origin on GET and OPTIONS.
        gw_default = Gateway(self.base_cfg, self.env)
        self.addCleanup(gw_default.close)
        self.assertEqual(_exchange(gw_default, "GET", "/v1/models", headers={
            "Authorization": "Bearer " + self.master_key, "Origin": "http://127.0.0.1:8765",
        })[0], 401)
        self.assertEqual(_exchange(gw_default, "OPTIONS", "/v1/chat/completions", headers={
            "Origin": "http://127.0.0.1:8765",
        })[0], 403)

        # Allowlisted origin passes OPTIONS preflight (204) and GET/POST with CORS headers; non-allowlisted fails.
        gw_cors = Gateway(self.base_cfg | {"allowed_origins": ["http://127.0.0.1:8765"]}, self.env)
        self.addCleanup(gw_cors.close)
        st_opt, hdrs_opt, _ = _exchange(gw_cors, "OPTIONS", "/v1/chat/completions", headers={"Origin": "http://127.0.0.1:8765"})
        self.assertEqual(st_opt, 204)
        self.assertEqual(hdrs_opt.get("access-control-allow-origin"), "http://127.0.0.1:8765")
        self.assertIn("POST", hdrs_opt.get("access-control-allow-methods", ""))
        self.assertIn("Authorization", hdrs_opt.get("access-control-allow-headers", ""))

        st_bad_opt, hdrs_bad_opt, _ = _exchange(gw_cors, "OPTIONS", "/v1/chat/completions", headers={"Origin": "https://evil.example"})
        self.assertEqual(st_bad_opt, 403)
        self.assertNotIn("access-control-allow-origin", hdrs_bad_opt)

        st_get, hdrs_get, _ = _exchange(gw_cors, "GET", "/v1/models", headers={
            "Authorization": "Bearer " + self.master_key,
            "Origin": "http://127.0.0.1:8765",
        })
        self.assertEqual(st_get, 200)
        self.assertEqual(hdrs_get.get("access-control-allow-origin"), "http://127.0.0.1:8765")

        self.assertEqual(_exchange(gw_cors, "GET", "/v1/models", headers={
            "Authorization": "Bearer " + self.master_key,
            "Origin": "https://evil.example",
        })[0], 401)

        # Wildcard origins are forbidden.
        with self.assertRaises(ValueError):
            Gateway(self.base_cfg | {"allowed_origins": ["*"]}, self.env)

        # Private network host binding checks.
        with self.assertRaises(ValueError):
            Gateway(self.base_cfg | {"host": "0.0.0.0", "allow_private_network": False}, self.env)
        gw_priv = Gateway(self.base_cfg | {"host": "0.0.0.0", "allow_private_network": True}, self.env)
        self.addCleanup(gw_priv.close)
        self.assertEqual(gw_priv.host, "0.0.0.0")
        gw_ts = Gateway(self.base_cfg | {"host": "100.64.1.9", "allow_private_network": True}, self.env)
        self.addCleanup(gw_ts.close)
        self.assertEqual(gw_ts.host, "100.64.1.9")
        with self.assertRaises(ValueError):
            Gateway(self.base_cfg | {"host": "8.8.8.8", "allow_private_network": True}, self.env)

    def test_secrets_env_hot_reload_and_zero_leak(self):
        cfg_path = self.profile_dir / "gateway.json"
        secrets_path = self.profile_dir / "secrets.env"
        cfg_obj = {
            "models": {
                "alpha": {
                    "base_url": "https://provider.example/v1",
                    "api_key_env": "ALPHA_KEY",
                    "model": "gpt-5",
                    "protocols": ["chat"],
                }
            }
        }
        cfg_path.write_text(json.dumps(cfg_obj), encoding="utf-8")
        secrets_path.write_text(
            f"# Private 0600 secrets\nRELAYDESK_MODEL_KEY={self.master_key}\nexport ALPHA_KEY='secret-token-v1'\n",
            encoding="utf-8",
        )
        self.assertEqual(parse_secrets_env(secrets_path)["ALPHA_KEY"], "secret-token-v1")

        # Gateway resolves both master key and upstream api_key_env from secrets.env even with empty environ.
        gw = Gateway(read_json(cfg_path.read_bytes()), {}, profile_dir=self.profile_dir)
        self.addCleanup(lambda: gw.close())
        self.assertNotIn("secret-token-v1", json.dumps(gw.status_snapshot()))

        holder = {"gw": gw}
        seen_auth = []

        def reload_fn():
            fresh = Gateway(read_json(cfg_path.read_bytes()), {}, profile_dir=self.profile_dir)
            old = holder["gw"]
            holder["gw"] = fresh
            old.close()

        def capture_auth(req, timeout):
            seen_auth.append(req.get_header("Authorization"))
            return FakeResponse(json.dumps({
                "choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
            }).encode("utf-8"))

        req_body = json.dumps({"model": "alpha", "messages": [{"role": "user", "content": "ping"}]}).encode("utf-8")
        hdrs = {"Authorization": "Bearer " + self.master_key, "Content-Type": "application/json", "Content-Length": str(len(req_body))}
        st1, _, _ = _exchange(holder["gw"], "POST", "/v1/chat/completions", req_body, headers=hdrs, opener_fn=capture_auth)
        self.assertEqual(st1, 200)
        self.assertEqual(seen_auth[-1], "Bearer secret-token-v1")

        # Rotate secret in secrets.env and reload via /v1/gateway/reload.
        secrets_path.write_text(
            f"RELAYDESK_MODEL_KEY={self.master_key}\nALPHA_KEY=secret-token-v2\n",
            encoding="utf-8",
        )
        # Use a real server wrapper so reload_config updates server.gateway directly.
        st_rel, _, rel_data = _exchange(
            holder["gw"], "POST", "/v1/gateway/reload", b"{}",
            headers={"Authorization": "Bearer " + self.master_key, "Content-Type": "application/json", "Content-Length": "2"},
            reload_fn=reload_fn,
        )
        self.assertEqual(st_rel, 200)
        self.assertNotIn("secret-token-v2", rel_data.decode("utf-8"))
        self.addCleanup(lambda: holder["gw"].close())

        st2, _, _ = _exchange(holder["gw"], "POST", "/v1/chat/completions", req_body, headers=hdrs, opener_fn=capture_auth)
        self.assertEqual(st2, 200)
        self.assertEqual(seen_auth[-1], "Bearer secret-token-v2")

    def test_failover_runs_privacy_guard_once_without_double_count_or_leak(self):
        cfg = {
            "plugins": [
                {"type": "privacy_guard", "mode": "mask", "hmac_seed": "failover-dedup-seed"},
            ],
            "models": {
                "pool": {
                    "strategy": "order",
                    "cooldown_seconds": 30,
                    "upstreams": [
                        {"name": "u1", "model": "m1", "base_url_env": "UP_BASE", "api_key_env": "UP_KEY", "protocols": ["chat"]},
                        {"name": "u2", "model": "m2", "base_url_env": "UP2_BASE", "api_key_env": "UP2_KEY", "protocols": ["chat"]},
                    ],
                }
            },
        }
        gw = Gateway(cfg, self.env)
        self.addCleanup(gw.close)
        secret_token = "sk-" + "f" * 30
        seen_bodies = []

        def failover_opener(req, timeout):
            body = json.loads(req.data.decode("utf-8"))
            seen_bodies.append((req.full_url, body))
            if "provider.example" in req.full_url:
                raise error.HTTPError(req.full_url, 429, "Rate Limited", Message(), io.BytesIO(b""))
            txt = body["messages"][0]["content"]
            return FakeResponse(json.dumps({
                "choices": [{"message": {"role": "assistant", "content": "echo:" + txt}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 4},
            }).encode("utf-8"))

        req_body = json.dumps({
            "model": "pool",
            "messages": [{"role": "user", "content": f"token={secret_token}"}],
        }).encode("utf-8")
        st, _, raw = _exchange(
            gw, "POST", "/v1/chat/completions", req_body,
            headers={"Authorization": "Bearer " + self.master_key, "Content-Type": "application/json", "Content-Length": str(len(req_body))},
            opener_fn=failover_opener,
        )
        self.assertEqual(st, 200)
        self.assertEqual(len(seen_bodies), 2)
        # Neither primary nor fallback upstream ever saw the raw secret!
        for _, sent_body in seen_bodies:
            sent_text = sent_body["messages"][0]["content"]
            self.assertNotIn(secret_token, sent_text)
            self.assertIn("{{SECRET_", sent_text)
        # Client response gets exact original secret restored.
        self.assertEqual(json.loads(raw)["choices"][0]["message"]["content"], f"echo:token={secret_token}")
        # Privacy hit count was incremented ONCE (not twice across failover attempts).
        self.assertEqual(gw.status_snapshot()["masking"]["hits"], 1)

    def test_status_snapshot_exposes_context_window(self):
        u1 = UpstreamTarget(name="u1", model="claude-sonnet-4", base="https://a.example/v1", key="k1", protocols=("messages",), context_window=200000)
        u2 = UpstreamTarget(name="u2", model="gemini-2.5-pro", base="https://b.example/v1", key="k2", protocols=("gemini",), context_window=1048576)
        u3 = UpstreamTarget(name="u3", model="custom-local", base="http://127.0.0.1:11434/v1", key=None, protocols=("chat",), context_window=None)
        router = ModelRouter({"pool": RoutePool("pool", (u1, u2, u3))}, auto_pools=False)
        routes_snap, _ = router.status_snapshot()
        self.assertEqual(
            [u["context_window"] for u in routes_snap["pool"]["upstreams"]],
            [200000, 1048576, None],
        )

        gw = Gateway(self.base_cfg, self.env)
        self.addCleanup(gw.close)
        gw_snap = gw.status_snapshot()
        self.assertEqual(gw_snap["routes"]["chat"]["upstreams"][0]["context_window"], 400000)
        self.assertEqual(gw_snap["routes"]["messages"]["upstreams"][0]["context_window"], 200000)
        self.assertEqual(gw_snap["routes"]["gemini"]["upstreams"][0]["context_window"], 1048576)

    def test_agent_budget_plugin_integration_with_scoped_key(self):
        cfg = self.base_cfg | {
            "plugins": [
                {
                    "type": "agent_budget",
                    "default_rpm": 100,
                    "revoked_agents": ["banned-agent"],
                }
            ]
        }
        gw = Gateway(cfg, self.env, profile_dir=self.profile_dir)
        self.addCleanup(gw.close)
        store = GatewayKeyStore(self.profile_dir / "keys.json")
        _, banned_key = store.create_key(label="Banned", agent_id="banned-agent")
        _, ok_key = store.create_key(label="Allowed", agent_id="codex-cli", rpm_limit=2)

        req_body = json.dumps({"model": "chat", "messages": [{"role": "user", "content": "hi"}]}).encode("utf-8")
        # Even if client tries to spoof X-Avalon-Agent=codex-cli, key's authenticated_agent='banned-agent' is blocked (403).
        st_ban, _, _ = _exchange(
            gw, "POST", "/v1/chat/completions", req_body,
            headers={
                "Authorization": "Bearer " + banned_key,
                "X-Avalon-Agent": "codex-cli",
                "Content-Type": "application/json",
                "Content-Length": str(len(req_body)),
            },
            opener_fn=self._ok_chat_opener(),
        )
        self.assertEqual(st_ban, 403)

        # Allowed key respects key_rpm_limit=2 end-to-end with AgentBudgetPlugin.
        hdrs_ok = {
            "Authorization": "Bearer " + ok_key,
            "Content-Type": "application/json",
            "Content-Length": str(len(req_body)),
        }
        self.assertEqual(_exchange(gw, "POST", "/v1/chat/completions", req_body, headers=hdrs_ok, opener_fn=self._ok_chat_opener())[0], 200)
        self.assertEqual(_exchange(gw, "POST", "/v1/chat/completions", req_body, headers=hdrs_ok, opener_fn=self._ok_chat_opener())[0], 200)
        self.assertEqual(_exchange(gw, "POST", "/v1/chat/completions", req_body, headers=hdrs_ok, opener_fn=self._ok_chat_opener())[0], 429)

    def test_gateway_http_server_exclusive_bind_on_windows(self):
        with ExitStack() as stack:
            try:
                srv1 = stack.enter_context(GatewayHTTPServer(("127.0.0.1", 0), Handler))
            except OSError as exc:
                if exc.errno in (errno.EACCES, errno.EPERM):
                    self.skipTest("socket creation disabled in environment")
                raise
            port = srv1.server_port
            if os.name == "nt":
                self.assertFalse(srv1.allow_reuse_address)
                with self.assertRaises(OSError):
                    srv2 = GatewayHTTPServer(("127.0.0.1", port), Handler)
                    srv2.server_close()

    def test_secrets_env_escaping_roundtrip_with_backslashes_and_quotes(self):
        from desk.gateway_bridge import _write_secrets_env, parse_env_file

        sec_path = self.profile_dir / "secrets.env"
        tricky_secret = 'tok_part1\\"quoted"\\\\tail\\end\\'
        mapping = {
            "RELAYDESK_MODEL_KEY": self.master_key,
            "TRICKY_PROVIDER_KEY": tricky_secret,
            "PLAIN_KEY": "simple-value-123",
        }
        # Save and re-read across 3 consecutive cycles: must remain identical with zero double-escaping.
        current = dict(mapping)
        for _ in range(3):
            _write_secrets_env(sec_path, current)
            read_bridge = parse_env_file(sec_path)
            read_gw = parse_secrets_env(sec_path)
            self.assertEqual(read_bridge["TRICKY_PROVIDER_KEY"], tricky_secret)
            self.assertEqual(read_gw["TRICKY_PROVIDER_KEY"], tricky_secret)
            self.assertEqual(read_bridge["PLAIN_KEY"], "simple-value-123")
            current = dict(read_bridge)

        # Single-quoted values stay literal without backslash unescaping.
        raw_single = self.profile_dir / "single.env"
        raw_single.write_text("LITERAL_KEY='abc\\\\def\"ghi'\n", encoding="utf-8")
        self.assertEqual(parse_secrets_env(raw_single)["LITERAL_KEY"], 'abc\\\\def"ghi')
        self.assertEqual(parse_env_file(raw_single)["LITERAL_KEY"], 'abc\\\\def"ghi')

    def test_gateway_passes_state_dir_to_load_plugins_and_persists_privacy_seed(self):
        cfg = self.base_cfg | {
            "plugins": [
                {"type": "privacy_guard", "mode": "mask"},
            ],
        }
        seed_file = self.profile_dir / "privacy-seed.key"
        self.assertFalse(seed_file.exists())

        secret_val = "sk-" + "seedpersist" * 3
        seen_1 = []
        seen_2 = []

        def _make_opener(bucket):
            def _open(req, timeout):
                body = json.loads(req.data.decode("utf-8"))
                bucket.append(body["messages"][0]["content"])
                return FakeResponse(json.dumps({
                    "choices": [{"message": {"role": "assistant", "content": body["messages"][0]["content"]}, "finish_reason": "stop"}],
                }).encode("utf-8"))
            return _open

        req_body = json.dumps({
            "model": "chat",
            "messages": [{"role": "user", "content": f"key={secret_val}"}],
        }).encode("utf-8")
        hdrs = {
            "Authorization": "Bearer " + self.master_key,
            "X-Avalon-Session": "cache-session-1",
            "Content-Type": "application/json",
            "Content-Length": str(len(req_body)),
        }

        gw1 = Gateway(cfg, self.env, profile_dir=self.profile_dir)
        self.addCleanup(gw1.close)
        self.assertTrue(seed_file.is_file(), "PrivacyGuardPlugin must persist privacy-seed.key via state_dir")
        st1, _, _ = _exchange(gw1, "POST", "/v1/chat/completions", req_body, headers=hdrs, opener_fn=_make_opener(seen_1))
        self.assertEqual(st1, 200)
        self.assertNotIn(secret_val, seen_1[0])
        self.assertIn("{{SECRET_", seen_1[0])

        # Reload / restart new Gateway against same profile_dir -> MUST emit identical placeholder!
        gw2 = Gateway(cfg, self.env, profile_dir=self.profile_dir)
        self.addCleanup(gw2.close)
        st2, _, _ = _exchange(gw2, "POST", "/v1/chat/completions", req_body, headers=hdrs, opener_fn=_make_opener(seen_2))
        self.assertEqual(st2, 200)
        self.assertEqual(seen_1[0], seen_2[0], "Persistent privacy-seed.key must keep placeholders stable across reloads")

    def test_gateway_close_closes_plugins_and_carries_over_key_budgets(self):
        closed_flags = []

        class CloseSpyPlugin(GatewayPlugin):
            name = "close_spy"

            def close(self):
                closed_flags.append(True)

        gw1 = Gateway(self.base_cfg, self.env, profile_dir=self.profile_dir)
        gw1.plugins.append(CloseSpyPlugin())

        store = GatewayKeyStore(self.profile_dir / "keys.json")
        key_meta, raw_key = store.create_key(label="Reload Budget", agent_id="codex", rpm_limit=2, daily_token_limit=20)
        req_body = json.dumps({"model": "chat", "messages": [{"role": "user", "content": "hi"}]}).encode("utf-8")
        hdrs = {
            "Authorization": "Bearer " + raw_key,
            "Content-Type": "application/json",
            "Content-Length": str(len(req_body)),
        }
        st1, _, _ = _exchange(
            gw1, "POST", "/v1/chat/completions", req_body, headers=hdrs,
            opener_fn=self._ok_chat_opener(prompt_tokens=15, completion_tokens=10),
        )
        self.assertEqual(st1, 200)

        # Simulate hot reload carrying over key budgets -> next request still hits 429 daily token limit.
        gw2 = Gateway(self.base_cfg, self.env, profile_dir=self.profile_dir)
        self.addCleanup(gw2.close)
        gw2.carry_over_key_budgets(gw1)
        gw1.close()
        self.assertEqual(closed_flags, [True], "Gateway.close() must close plugins (e.g. ONNX workers)")

        st2, _, _ = _exchange(
            gw2, "POST", "/v1/chat/completions", req_body, headers=hdrs,
            opener_fn=self._ok_chat_opener(),
        )
        self.assertEqual(st2, 429)

    def test_model_gateway_main_sigterm_triggers_shutdown_and_closes_gateway(self):
        import signal
        from desk import model_gateway as mg

        cfg_path = self.profile_dir / "gateway.json"
        cfg_path.write_text(json.dumps(self.base_cfg), encoding="utf-8")
        captured_signals = {}
        shutdown_called = []
        close_called = []

        class FakeServer:
            def __init__(self, addr, handler_cls):
                self.gateway = None
                self._done = __import__("threading").Event()

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                if self.gateway is not None:
                    self.gateway.close()
                return False

            def shutdown(self):
                shutdown_called.append(True)
                self._done.set()

            def serve_forever(self):
                # Trigger registered SIGTERM handler as soon as serve_forever starts.
                handler = captured_signals.get(signal.SIGTERM)
                self.assertTrue_cb(callable(handler))
                handler(signal.SIGTERM, None)
                self._done.wait(timeout=3.0)

        orig_close = Gateway.close

        def _tracked_close(gw_self):
            close_called.append(True)
            return orig_close(gw_self)

        def _fake_signal(sig, fn):
            captured_signals[sig] = fn
            return signal.SIG_DFL

        FakeServer.assertTrue_cb = lambda _self, cond: self.assertTrue(cond)

        with patch.dict(os.environ, self.env, clear=False), \
             patch.object(mg, "GatewayHTTPServer", FakeServer), \
             patch.object(mg.signal, "signal", side_effect=_fake_signal), \
             patch.object(Gateway, "close", _tracked_close):
            mg.main(["--config", str(cfg_path), "--port", "0"])

        self.assertEqual(shutdown_called, [True])
        self.assertGreaterEqual(len(close_called), 1)


if __name__ == "__main__":
    unittest.main()
