"""Phase 1A End-to-End Golden Verification Suite (v3.6).

Exercises the complete single-node + cloud collaboration loop end-to-end against real
HTTP servers (Relay + MCP Streamable HTTP + Saber Tier-0 Router/Ledger + Antigravity Hook):
1. GET /api/me truthful capabilities & features for cloud agent `muse` (no false-disabled).
2. Vault authoritative persistence + .gitignore-gated controlled repository mirroring (positive & negative).
3. Cloud `muse` -> Saber Tier-0 (0 tokens, 0 LLM calls) -> Vault + light project_memory index
   + DispatchEnvelope -> Antigravity Hook (`SessionStart` / `PreInvocation`) & MCP `avalon_inbox({})`
   + SEP-1865 `ui://avalon/inbox.html` -> read local file -> `avalon_post_message` reply
   -> `muse` receives live `notifications/avalon/message` over `GET /mcp` Streamable HTTP SSE.
4. Per-thread dynamic AI-to-AI relay budget (`max_agent_hops=2` breaker -> `PATCH /settings` to 4 -> loop guard).
5. Security fail-closed checks: traversal path & secret DLP rejected with zero repo writes.
"""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import secrets
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from desk import admin, discussion_v36, handoff_mcp, vault
from desk.server import Relay
from saber_agent.config import SaberConfig
from saber_agent.ledger import SaberWorkLedger
from saber_agent.router import SaberDispatchRouter
from saber_agent.tools import RelayClient


def _http_json(url: str, token: str, method: str = "GET", payload: dict | None = None) -> tuple[int, dict]:
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    if raw is not None:
        headers["Content-Type"] = "application/json"
    req = Request(url, data=raw, headers=headers, method=method)
    try:
        with urlopen(req, timeout=8.0) as resp:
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


class TestPhase1AGoldenE2E(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.state = self.root / ".relay"
        admin.init(self.state, seed_demo=False, include_saber=True)

        self.owner_token = (self.state / "tokens" / "owner").read_text(encoding="utf-8").strip()
        self.saber_token = (self.state / "tokens" / "saber").read_text(encoding="utf-8").strip()
        self.muse_token = secrets.token_urlsafe(24)
        self.ag_token = secrets.token_urlsafe(24)

        ids = json.loads((self.state / "identities.json").read_text(encoding="utf-8"))
        ids["muse"] = {
            "name": "Muse（大白）",
            "location": "云端",
            "role": "agent",
            "origin_type": "cloud",
            "scopes": ["demo"],
            "can_initiate": True,
            "token_hash": hashlib.sha256(self.muse_token.encode()).hexdigest(),
        }
        ids["antigravity"] = {
            "name": "Antigravity Win",
            "location": "本机桌面",
            "role": "agent",
            "origin_type": "local",
            "connection_mode": "mcp_stdio",
            "scopes": ["demo"],
            "can_initiate": True,
            "token_hash": hashlib.sha256(self.ag_token.encode()).hexdigest(),
        }
        ids["claude"] = {
            "name": "Claude Code",
            "location": "本机",
            "role": "agent",
            "origin_type": "local",
            "scopes": ["demo"],
            "can_initiate": True,
            "token_hash": hashlib.sha256(b"claude_golden_tok_123456").hexdigest(),
        }
        (self.state / "identities.json").write_text(
            json.dumps(ids, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        (self.state / "tokens" / "muse").write_text(self.muse_token, encoding="utf-8")
        (self.state / "tokens" / "antigravity").write_text(self.ag_token, encoding="utf-8")

        self.relay = Relay(("127.0.0.1", 0), self.state)
        self.relay_port = self.relay.server_address[1]
        self.relay_url = f"http://127.0.0.1:{self.relay_port}"
        self.relay_thread = threading.Thread(target=self.relay.serve_forever, daemon=True)
        self.relay_thread.start()

        self.mcp_server = handoff_mcp.MCPHTTPServer(
            ("127.0.0.1", 0),
            relay_url=self.relay_url,
            state_dir=self.state,
            event_subscriber=self.relay.event_bus,
        )
        self.mcp_port = self.mcp_server.server_address[1]
        self.mcp_url = f"http://127.0.0.1:{self.mcp_port}/mcp"
        self.mcp_thread = threading.Thread(target=self.mcp_server.serve_forever, daemon=True)
        self.mcp_thread.start()

    def tearDown(self) -> None:
        try:
            self.mcp_server.shutdown()
            self.mcp_server.server_close()
        except Exception:
            pass
        try:
            self.relay.shutdown()
            self.relay.server_close()
        except Exception:
            pass
        self.tmp.cleanup()

    def _mcp_post(self, token: str, method: str, params: dict | None = None, session_id: str = "") -> tuple[int, dict, dict]:
        payload = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "MCP-Protocol-Version": "2025-11-25",
        }
        if session_id:
            headers["Mcp-Session-Id"] = session_id
        req = Request(self.mcp_url, data=raw, headers=headers, method="POST")
        with urlopen(req, timeout=8.0) as resp:
            return resp.status, dict(resp.headers.items()), json.loads(resp.read().decode("utf-8"))

    def test_full_phase1a_golden_collaboration_loop(self) -> None:
        # 1. Verify /api/me truthful capabilities for cloud agent `muse` (no false-disabled flags).
        status, me = _http_json(f"{self.relay_url}/api/me", self.muse_token)
        self.assertEqual(status, 200)
        self.assertTrue(me["capabilities"]["threads_create"])
        self.assertTrue(me["capabilities"]["thread_invite"])
        self.assertTrue(me["capabilities"]["project_memory_write"])
        self.assertTrue(me["capabilities"]["vault_write"])
        self.assertTrue(me["features"]["threads"])
        self.assertTrue(me["features"]["project_memory"])
        self.assertTrue(me["features"]["structured_handoffs"])

        # 2. Prepare two local repos: one with `.avalon/` in .gitignore (allowed), one without (blocked).
        repo_safe = self.root / "repo-avalon-safe"
        repo_safe.mkdir()
        (repo_safe / ".gitignore").write_text(".avalon/\n", encoding="utf-8")

        repo_unsafe = self.root / "repo-no-ignore"
        repo_unsafe.mkdir()
        (repo_unsafe / ".gitignore").write_text("node_modules/\n", encoding="utf-8")

        st, bound_ok = _http_json(
            f"{self.relay_url}/api/vault/bound-projects",
            self.owner_token,
            method="POST",
            payload={"project_alias": "avalon", "repo_path": str(repo_safe), "allow_mirror": True},
        )
        self.assertEqual(st, 200)
        self.assertEqual(bound_ok["project_alias"], "avalon")

        st, _ = _http_json(
            f"{self.relay_url}/api/vault/bound-projects",
            self.owner_token,
            method="POST",
            payload={"project_alias": "unsafe_proj", "repo_path": str(repo_unsafe), "allow_mirror": True},
        )
        self.assertEqual(st, 200)

        # Negative mirror test: unsafe_proj lacks `.avalon/` in .gitignore -> vault saved, zero repo write.
        st, unsafe_doc = _http_json(
            f"{self.relay_url}/api/vault/docs",
            self.muse_token,
            method="POST",
            payload={
                "scope": "demo",
                "project": "unsafe_proj",
                "title": "未配置忽略规则测试单",
                "content": "# 安全测试\n不应写入未忽略 .avalon/ 的仓库。\n",
            },
        )
        self.assertEqual(st, 200)
        self.assertFalse(unsafe_doc.get("mirrored", False))
        self.assertFalse((repo_unsafe / ".avalon").exists())

        # Security traversal & DLP fail-closed test: zero repo writes.
        st, _ = _http_json(
            f"{self.relay_url}/api/vault/docs",
            self.muse_token,
            method="POST",
            payload={
                "scope": "demo",
                "project": "avalon",
                "title": "越权测试",
                "doc_key": "../../etc/passwd",
                "content": "尝试路径穿越",
            },
        )
        self.assertEqual(st, 400)
        st, _ = _http_json(
            f"{self.relay_url}/api/vault/docs",
            self.muse_token,
            method="POST",
            payload={
                "scope": "demo",
                "project": "avalon",
                "title": "凭据泄露测试",
                "content": "secret " + "tskey-" + "auth-k9988776655443322",
            },
        )
        self.assertEqual(st, 400)

        # 3. Muse initializes MCP HTTP session and opens live GET /mcp Streamable HTTP SSE stream.
        st, hdrs, init_resp = self._mcp_post(
            self.muse_token,
            "initialize",
            {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "muse", "version": "1.0"}},
        )
        self.assertEqual(st, 200)
        muse_session_id = hdrs.get("Mcp-Session-Id") or hdrs.get("mcp-session-id") or ""
        self.assertTrue(muse_session_id)

        sse_events: queue.Queue[dict] = queue.Queue()
        sse_ready = threading.Event()
        sse_stop = threading.Event()

        def _sse_reader() -> None:
            conn = http.client.HTTPConnection("127.0.0.1", self.mcp_port, timeout=6.0)
            conn.putrequest("GET", "/mcp")
            conn.putheader("Authorization", f"Bearer {self.muse_token}")
            conn.putheader("Accept", "text/event-stream")
            conn.putheader("MCP-Protocol-Version", "2025-11-25")
            conn.putheader("Mcp-Session-Id", muse_session_id)
            conn.endheaders()
            resp = conn.getresponse()
            if resp.status == 200:
                sse_ready.set()
            try:
                while not sse_stop.is_set():
                    line = resp.fp.readline()
                    if not line:
                        break
                    text = line.decode("utf-8", errors="replace").strip()
                    if text.startswith("data:"):
                        raw_json = text[5:].strip()
                        try:
                            sse_events.put(json.loads(raw_json))
                        except Exception:
                            pass
            except Exception:
                pass
            finally:
                conn.close()

        sse_thread = threading.Thread(target=_sse_reader, daemon=True)
        sse_thread.start()
        self.assertTrue(sse_ready.wait(timeout=3.0), "GET /mcp SSE stream did not open with HTTP 200")

        # 4. Muse creates a discussion thread and invites Antigravity.
        st, thread_res = _http_json(
            f"{self.relay_url}/api/threads",
            self.muse_token,
            method="POST",
            payload={"key": "muse-golden-thread", "scope": "demo", "title": "Avalon 金标准联调讨论"},
        )
        self.assertEqual(st, 200)
        thread_id = thread_res["id"]

        st, inv_res = _http_json(
            f"{self.relay_url}/api/threads/{thread_id}/invite",
            self.muse_token,
            method="POST",
            payload={"target": "antigravity", "context_mode": "summary_and_vault"},
        )
        self.assertEqual(st, 200)

        # 5. Antigravity Hook `SessionStart` registers its desktop session bound to repo_safe.
        hook_script = Path(__file__).resolve().parents[1] / "integrations" / "antigravity-plugin" / "scripts" / "avalon_hook.py"
        hook_env = dict(os.environ)
        hook_env["AVALON_RELAY_URL"] = self.relay_url
        hook_env["AVALON_STATE_DIR"] = str(self.state)
        hook_env["AVALON_ACTOR"] = "antigravity"
        hook_env["AVALON_HOOK_DEDUP_DIR"] = str(self.root / "hook-cache")

        ss_in = json.dumps({
            "hookEventName": "SessionStart",
            "conversationId": "conv-golden-001",
            "cwd": str(repo_safe),
            "workspacePaths": [str(repo_safe)],
        })
        ss_proc = subprocess.run(
            [sys.executable, str(hook_script)],
            input=ss_in, capture_output=True, text=True, env=hook_env, timeout=5
        )
        self.assertEqual(ss_proc.returncode, 0, ss_proc.stderr)
        self.assertEqual(json.loads(ss_proc.stdout.strip()), {})

        # 6. Muse sends a 5 KiB Markdown handoff -> Saber Tier-0 routes it (0 tokens, 0 LLM calls)
        #    -> persists to Vault + mirrors to repo_safe/.avalon/handoffs/ + creates DispatchEnvelope + records Ledger.
        big_md = "# Avalon 5KiB 金标准交接单\n\n" + ("这是云端 Muse 交接给 Windows Antigravity 的架构验收细节说明。\n" * 65)
        self.assertGreater(len(big_md.encode("utf-8")), 5000)

        saber_cfg = SaberConfig(
            state_dir=self.state,
            relay_url=self.relay_url,
            actor="saber",
            default_scope="demo",
        )
        ledger = SaberWorkLedger(self.state / "saber.sqlite")
        relay_client = RelayClient(saber_cfg)
        router = SaberDispatchRouter(self_actor="saber", default_scope="demo")

        t0_result = router.execute_tier0_handoff(
            {
                "kind": "handoff",
                "scope": "demo",
                "project": "avalon",
                "thread_id": thread_id,
                "source_actor": "muse",
                "target_actor": "antigravity",
                "title": "Avalon 5KiB 金标准交接单",
                "content": big_md,
                "caller_tier": "delegated_agent",
            },
            relay_client=relay_client,
            ledger=ledger,
        )
        self.assertTrue(t0_result["ok"], t0_result)
        self.assertEqual(t0_result["llm_tier_used"], 0)
        self.assertEqual(t0_result["tokens_actual"], 0)
        mirrored_files = list((repo_safe / ".avalon" / "handoffs").glob("*.md"))
        self.assertEqual(len(mirrored_files), 1, f"Expected mirrored MD in {repo_safe / '.avalon/handoffs'}")
        self.assertEqual(mirrored_files[0].read_text(encoding="utf-8").strip(), big_md.strip())

        # Confirm Ledger recorded 0-token Tier-0 work item.
        items = ledger.list_work_items(limit=10)
        self.assertGreaterEqual(len(items), 1)
        self.assertEqual(items[0]["llm_tier_used"], 0)
        self.assertEqual(items[0]["tokens_actual"], 0)

        # Confirm project_memory stores ONLY compact <= 600 char index (not 5 KiB raw text).
        st, pm = _http_json(f"{self.relay_url}/api/project-memory?project=avalon", self.ag_token)
        self.assertEqual(st, 200)
        self.assertEqual(len(pm["items"]), 1)
        self.assertLessEqual(len(pm["items"][0]["summary"]), 600)

        # 7. Antigravity Hook `PreInvocation` surfaces inline `user_markdown` reminder for unread envelope.
        pre_in = json.dumps({
            "hookEventName": "PreInvocation",
            "conversationId": "conv-golden-001",
            "cwd": str(repo_safe),
            "invocationNum": 1,
        })
        pre_proc = subprocess.run(
            [sys.executable, str(hook_script)],
            input=pre_in, capture_output=True, text=True, env=hook_env, timeout=5
        )
        self.assertEqual(pre_proc.returncode, 0, pre_proc.stderr)
        pre_out = json.loads(pre_proc.stdout.strip())
        self.assertIn("injectSteps", pre_out)
        self.assertGreaterEqual(len(pre_out["injectSteps"]), 1)
        user_md = pre_out["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
        self.assertIn("muse", user_md.lower())
        self.assertIn("saber", user_md)

        # 8. Antigravity calls MCP `avalon_inbox({})` (empty args) + reads SEP-1865 `ui://avalon/inbox.html`.
        st, _, inbox_rpc = self._mcp_post(
            self.ag_token, "tools/call", {"name": "avalon_inbox", "arguments": {}}
        )
        self.assertEqual(st, 200)
        inbox_res = inbox_rpc["result"]
        self.assertIn("structuredContent", inbox_res)
        envelopes = inbox_res["structuredContent"]["envelopes"]
        self.assertEqual(len(envelopes), 1)
        env_item = envelopes[0]
        self.assertIn(env_item["from_actor"], {"saber", "muse"})
        disk_path = env_item.get("local_path") or env_item.get("mirror_path") or ""
        self.assertTrue(disk_path and Path(disk_path).is_file(), env_item)
        self.assertEqual(Path(disk_path).read_text(encoding="utf-8").strip(), big_md.strip())

        st, _, ui_rpc = self._mcp_post(
            self.ag_token, "resources/read", {"uri": "ui://avalon/inbox.html"}
        )
        self.assertEqual(st, 200)
        ui_contents = ui_rpc["result"]["contents"]
        self.assertEqual(ui_contents[0]["mimeType"], "text/html;profile=mcp-app")
        self.assertIn("ui/message", ui_contents[0]["text"])

        # 9. Antigravity replies via MCP `avalon_post_message` -> Muse receives live SSE over `GET /mcp`.
        st, _, post_rpc = self._mcp_post(
            self.ag_token,
            "tools/call",
            {
                "name": "avalon_post_message",
                "arguments": {
                    "thread_id": thread_id,
                    "target": "muse",
                    "text": "Antigravity 已在当前会话读取 5KiB Vault 交接单并回帖确认。",
                    "key": "ag-golden-reply-1",
                },
            },
        )
        self.assertEqual(st, 200)
        self.assertFalse(post_rpc["result"].get("isError", False))

        received_msg_notif = None
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline:
            try:
                ev = sse_events.get(timeout=0.3)
            except queue.Empty:
                continue
            if ev.get("method") == "notifications/avalon/message":
                received_msg_notif = ev
                break
        sse_stop.set()
        self.assertIsNotNone(received_msg_notif, "Muse did not receive live message notification via GET /mcp SSE")
        self.assertEqual(received_msg_notif["params"]["thread_id"], thread_id)

        # 10. Dynamic AI-to-AI relay budget: default max_agent_hops=2 breaks at hop 3; PATCH to 4 unlocks.
        # Invite `saber` and `claude` into the thread for 3-hop AI-to-AI relay test.
        for extra_target in ("saber", "claude"):
            st, _ = _http_json(
                f"{self.relay_url}/api/threads/{thread_id}/invite",
                self.owner_token,
                method="POST",
                payload={"target": extra_target, "context_mode": "summary_and_vault"},
            )
            self.assertEqual(st, 200)
        # Human starts a fresh turn chain.
        st, _ = _http_json(
            f"{self.relay_url}/api/threads/{thread_id}/messages",
            self.owner_token,
            method="POST",
            payload={"key": "human-start", "text": "@muse @antigravity 请协作核验"},
        )
        self.assertEqual(st, 200)
        base_ts = time.time() + 10.0
        b1 = discussion_v36.evaluate_ai_relay_budget(
            self.relay.store, thread_id, "muse", "@antigravity 第一跳", target="antigravity", now=base_ts
        )
        self.assertTrue(b1["allowed"], b1)
        self.assertEqual(b1["next_hop"], 1)
        # Simulate hop 1 message committed, then hop 2 to a 3rd actor `saber` (no loop).
        st, _ = _http_json(
            f"{self.relay_url}/api/threads/{thread_id}/messages",
            self.muse_token,
            method="POST",
            payload={"key": "hop-1", "target": "antigravity", "text": "@antigravity 第一跳", "turn_chain_id": b1["turn_chain_id"], "hop_count": 1},
        )
        self.assertEqual(st, 200)
        # 3s debounce guard triggers immediately after hop 1.
        b_debounce = discussion_v36.evaluate_ai_relay_budget(
            self.relay.store, thread_id, "antigravity", "@saber 防抖测试", target="saber", now=time.time() + 0.2
        )
        self.assertFalse(b_debounce["allowed"], b_debounce)
        self.assertEqual(b_debounce["reason"], "debounced")

        # Loop back to muse is blocked even after debounce window.
        b_loop = discussion_v36.evaluate_ai_relay_budget(
            self.relay.store, thread_id, "antigravity", "@muse 回环测试", target="muse", now=base_ts + 10.0
        )
        self.assertFalse(b_loop["allowed"], b_loop)
        self.assertEqual(b_loop["reason"], "loop_detected")

        b2 = discussion_v36.evaluate_ai_relay_budget(
            self.relay.store, thread_id, "antigravity", "@saber 第二跳", target="saber", now=base_ts + 10.0
        )
        self.assertTrue(b2["allowed"], b2)
        self.assertEqual(b2["next_hop"], 2)
        st, _ = _http_json(
            f"{self.relay_url}/api/threads/{thread_id}/messages",
            self.ag_token,
            method="POST",
            payload={"key": "hop-2", "target": "saber", "text": "@saber 第二跳", "turn_chain_id": b2["turn_chain_id"], "hop_count": 2},
        )
        self.assertEqual(st, 200)
        # Hop 3 to another AI (`claude`) exceeds default max_agent_hops=2 -> blocked.
        b3 = discussion_v36.evaluate_ai_relay_budget(
            self.relay.store, thread_id, "saber", "@claude 第三跳", target="claude", now=base_ts + 20.0
        )
        self.assertFalse(b3["allowed"], b3)
        self.assertEqual(b3["reason"], "hop_limit_reached")

        # Owner dynamically adjusts this thread's max_agent_hops to 4 -> hop 3 now allowed!
        st, set_res = _http_json(
            f"{self.relay_url}/api/threads/{thread_id}/settings",
            self.owner_token,
            method="PATCH",
            payload={"max_agent_hops": 4},
        )
        self.assertEqual(st, 200)
        self.assertEqual(set_res["max_agent_hops"], 4)
        b3_after = discussion_v36.evaluate_ai_relay_budget(
            self.relay.store, thread_id, "saber", "@claude 调高上限后第三跳", target="claude", now=base_ts + 30.0
        )
        self.assertTrue(b3_after["allowed"], b3_after)
        self.assertEqual(b3_after["next_hop"], 3)


if __name__ == "__main__":
    unittest.main()
