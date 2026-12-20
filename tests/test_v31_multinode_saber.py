"""Verification suite for Avalon v3.1 Track 3:
5-Form Multi-Saber Federation, live ADK `to_a2a()` ASGI JSON-RPC with Bearer auth,
authenticated `RemoteA2aAgent` client wiring, Hub<->Spoke outbound TLS sync + Ed25519
receipt verification, dynamic roster routing, and archived actor filtering.
"""
from __future__ import annotations

from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import secrets
from pathlib import Path
import socket
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

from desk import admin, node_federation
from desk.node_federation import NodeFederationStore, SpokeFederationClient
from desk.pair import PairRelay, configure, issue
from desk.pair_client import connect, private_directory
from desk.server import Relay
from desk.store import Fault, Store

try:
    import google.adk  # noqa: F401
    import httpx

    HAS_ADK = True
except ImportError:
    HAS_ADK = False


def _http_json(
    url: str,
    *,
    method: str = "GET",
    body: dict | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict]:
    opener = build_opener(ProxyHandler({}))
    req_headers = {"Accept": "application/json"}
    if headers:
        req_headers.update(headers)
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req_headers["Content-Type"] = "application/json"
    req = Request(url, data=data, headers=req_headers, method=method)
    try:
        with opener.open(req, timeout=20.0) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else {}
    except HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw) if raw else {}
        except ValueError:
            parsed = {"raw": raw}
        return exc.code, parsed


class MultiNodeFederationAndArchiveTests(unittest.TestCase):
    def test_archived_actor_hidden_from_roster_and_blocked_while_history_preserved(self):
        with tempfile.TemporaryDirectory(prefix="v31-archive-") as tmp:
            state = Path(tmp) / ".relay"
            admin.init(state, seed_demo=True)
            id_path = state / "identities.json"
            ids = json.loads(id_path.read_text(encoding="utf-8"))
            frontend_tok = (state / "tokens" / "frontend").read_text(encoding="utf-8").strip()
            owner_tok = (state / "tokens" / "owner").read_text(encoding="utf-8").strip()

            # Create historical thread + message authored by frontend BEFORE archiving.
            store = Store(state / "central.sqlite", ids)
            tid = store.handle("owner", "POST", "/api/threads", {"key": "hist-t", "scope": "demo", "title": "历史讨论"})["id"]
            store.handle("frontend", "POST", f"/api/threads/{tid}/messages", {"key": "hist-m", "text": "历史前端记录"})

            # Now archive frontend in identities.json
            ids["frontend"]["archived"] = True
            id_path.write_text(json.dumps(ids, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

            with Relay(("127.0.0.1", 0), state) as relay:
                thread = threading.Thread(target=relay.serve_forever, daemon=True)
                thread.start()
                base = f"http://127.0.0.1:{relay.server_port}"
                try:
                    # Active /api/me roster must NOT include archived frontend
                    code, me_data = _http_json(f"{base}/api/me", headers={"Authorization": f"Bearer {owner_tok}"})
                    self.assertEqual(code, 200)
                    member_ids = {m["id"] for m in me_data["members"]}
                    self.assertNotIn("frontend", member_ids)
                    self.assertIn("backend", member_ids)

                    # Archived frontend token must NOT authenticate (401)
                    code, _ = _http_json(f"{base}/api/me", headers={"Authorization": f"Bearer {frontend_tok}"})
                    self.assertEqual(code, 401)

                    # Owner cannot dispatch new tasks to archived frontend (403)
                    code, err = _http_json(
                        f"{base}/api/threads/{tid}/tasks",
                        method="POST",
                        headers={"Authorization": f"Bearer {owner_tok}"},
                        body={
                            "key": "new-archived-task",
                            "target": "frontend",
                            "action": "inspect",
                            "version": "v1",
                            "goal": "测试",
                            "hint": "relay-sample",
                            "acceptance": "回复",
                        },
                    )
                    self.assertEqual(code, 403)
                    self.assertIn("归档", err.get("error", ""))

                    # Historical thread messages from frontend remain 100% readable!
                    code, thread_view = _http_json(
                        f"{base}/api/threads/{tid}",
                        headers={"Authorization": f"Bearer {owner_tok}"},
                    )
                    self.assertEqual(code, 200)
                    self.assertTrue(any(m["actor"] == "frontend" and "历史前端记录" in m["text"] for m in thread_view["messages"]))
                finally:
                    relay.shutdown()
                    thread.join(timeout=5)

    def test_federation_store_ntfs3_delete_journal_and_configurable_node_ceiling(self):
        with tempfile.TemporaryDirectory(prefix="v31-fed-store-") as tmp:
            db_path = Path(tmp) / "central.sqlite"
            with patch("desk.sqlite_compat.filesystem_type", return_value="ntfs3"):
                store = NodeFederationStore(db_path, state_dir=Path(tmp))
                with closing(sqlite3.connect(str(db_path))) as conn:
                    mode = conn.execute("PRAGMA journal_mode").fetchone()[0].lower()
                    self.assertEqual(mode, "delete")

            # Default ceiling is 32 (>5 nodes succeed, including custom forms)
            self.assertEqual(node_federation.get_max_federated_nodes(), 32)
            forms = ("traveler", "scholar", "explorer", "poet", "arch-reviewer", "qa-sentinel")
            for idx, form_id in enumerate(forms, start=1):
                node = store.upsert_node(
                    node_id=f"spoke-{idx}",
                    form_id=form_id,
                    display_name=f"Spoke {idx}",
                    paired_actor=f"peer-{idx}",
                )
                self.assertEqual(node.form_id, form_id)

            # Updating an existing node succeeds
            updated = store.upsert_node(
                node_id="spoke-1",
                form_id="traveler",
                display_name="Spoke 1 Updated",
                paired_actor="peer-1",
            )
            self.assertEqual(updated.display_name, "Spoke 1 Updated")

            # Another paired actor cannot hijack spoke-1
            with self.assertRaises(Fault) as hijack:
                store.upsert_node(
                    node_id="spoke-1",
                    form_id="traveler",
                    display_name="Hijacker",
                    paired_actor="evil-peer",
                )
            self.assertEqual(hijack.exception.status, 403)

            # AVALON_MAX_FEDERATED_NODES=5 enforces the ceiling on a store, and 999 clamps to 128
            with patch.dict(os.environ, {"AVALON_MAX_FEDERATED_NODES": "999"}):
                self.assertEqual(node_federation.get_max_federated_nodes(), 128)
            bounded_db = Path(tmp) / "bounded.sqlite"
            with patch.dict(os.environ, {"AVALON_MAX_FEDERATED_NODES": "5"}):
                self.assertEqual(node_federation.get_max_federated_nodes(), 5)
                bounded_store = NodeFederationStore(bounded_db, state_dir=Path(tmp))
                for idx, form_id in enumerate(("traveler", "scholar", "explorer", "poet"), start=1):
                    bounded_store.upsert_node(
                        node_id=f"b-spoke-{idx}",
                        form_id=form_id,
                        display_name=f"Bounded {idx}",
                        paired_actor=f"b-peer-{idx}",
                    )
                with self.assertRaises(Fault) as full:
                    bounded_store.upsert_node(
                        node_id="spoke-overflow",
                        form_id="knight",
                        display_name="Overflow",
                        paired_actor="peer-overflow",
                    )
                self.assertEqual(full.exception.status, 409)

    @unittest.skipUnless(os.name == "posix", "uses openssl TLS fixture on Linux")
    def test_hub_spoke_outbound_tls_sync_command_delegation_and_ed25519_receipt(self):
        with tempfile.TemporaryDirectory(prefix="v31-hub-spoke-") as tmp:
            root = Path(tmp)
            hub_state = root / "hub-relay"
            spoke_state = root / "spoke-relay"
            spoke_device = root / "spoke-device"
            private_directory(spoke_device)

            with socket.socket() as s:
                s.bind(("127.0.0.1", 0))
                pair_port = s.getsockname()[1]

            configure(hub_state, "127.0.0.1", "127.0.0.1/32", pair_port)
            admin.init(spoke_state, seed_demo=True)
            owner_tok = (hub_state / "tokens" / "owner").read_text(encoding="utf-8").strip()

            # Mock Spoke's local Saber :8779 receiving forwarded commands from SpokeFederationClient
            received_on_spoke = []

            class MockLocalSaber(BaseHTTPRequestHandler):
                def log_message(self, fmt, *args):
                    return

                def do_POST(self):
                    length = int(self.headers.get("Content-Length", "0"))
                    body = json.loads(self.rfile.read(length).decode("utf-8"))
                    received_on_spoke.append((self.path, body))
                    out = json.dumps({
                        "reply": f"Windows 星海旅人已收到并完成：{body.get('prompt', '')}",
                        "run": {"id": "run-win-01", "status": "completed"},
                    }, ensure_ascii=False).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(out)))
                    self.end_headers()
                    self.wfile.write(out)

            mock_saber = ThreadingHTTPServer(("127.0.0.1", 0), MockLocalSaber)
            mock_saber_thread = threading.Thread(target=mock_saber.serve_forever, daemon=True)
            mock_saber_thread.start()

            with PairRelay(hub_state) as pair_srv, Relay(("127.0.0.1", 0), hub_state) as hub_relay:
                pair_thread = threading.Thread(target=pair_srv.serve_forever, daemon=True)
                relay_thread = threading.Thread(target=hub_relay.serve_forever, daemon=True)
                pair_thread.start()
                relay_thread.start()
                try:
                    actor = "demo-windows-peer"
                    code = issue(hub_state, actor, follow_owner=True)
                    pkg_dir = hub_state / "pairing" / "pickup"
                    # Copy endpoint.json beside ca.pem into a clean package dir for connect()
                    join_pkg = root / "join-pkg"
                    join_pkg.mkdir()
                    (join_pkg / "ca.pem").write_bytes((pkg_dir / "ca.pem").read_bytes())
                    (join_pkg / "endpoint.json").write_text(
                        json.dumps({"url": f"https://127.0.0.1:{pair_port}"}), encoding="utf-8"
                    )
                    connect(join_pkg, spoke_device, lambda: code, actor)

                    spoke = SpokeFederationClient(
                        hub_url=f"https://127.0.0.1:{pair_port}",
                        node_id="demo-windows",
                        form_id="traveler",
                        display_name="Windows 星海旅人",
                        ca_file=join_pkg / "ca.pem",
                        device_home=spoke_device,
                        state_dir=spoke_state,
                        local_saber_url=f"http://127.0.0.1:{mock_saber.server_address[1]}",
                    )

                    # 1. Spoke initial outbound heartbeat sync
                    first_sync = spoke.sync_once(wait_seconds=0.0)
                    self.assertTrue(first_sync["sync"]["ok"])

                    # 2. Owner queries GET /api/nodes on Hub Relay
                    hub_base = f"http://127.0.0.1:{hub_relay.server_port}"
                    status_code, nodes_resp = _http_json(
                        f"{hub_base}/api/nodes",
                        headers={"Authorization": f"Bearer {owner_tok}"},
                    )
                    self.assertEqual(status_code, 200)
                    node_map = {n["node_id"]: n for n in nodes_resp["nodes"]}
                    self.assertIn("demo-windows", node_map)
                    self.assertEqual(node_map["demo-windows"]["form_id"], "traveler")
                    self.assertEqual(node_map["demo-windows"]["status"], "online")

                    # 3. Owner issues cross-node command while Spoke polls outbound (zero inbound ports!)
                    spoke_result_holder = {}

                    def _run_spoke_poll():
                        spoke_result_holder["out"] = spoke.sync_once(wait_seconds=5.0)

                    poll_thread = threading.Thread(target=_run_spoke_poll, daemon=True)
                    poll_thread.start()
                    time.sleep(0.15)

                    cmd_code, cmd_resp = _http_json(
                        f"{hub_base}/api/nodes/demo-windows/command",
                        method="POST",
                        headers={"Authorization": f"Bearer {owner_tok}"},
                        body={"prompt": "扫描本机 Windows 项目状态", "scope": "demo", "wait_seconds": 10},
                    )
                    poll_thread.join(timeout=8)

                    self.assertEqual(cmd_code, 200)
                    self.assertEqual(cmd_resp["status"], "replied")
                    self.assertEqual(cmd_resp["routed"], "hub-proxy")
                    self.assertIn("Windows 星海旅人已收到并完成", cmd_resp["reply"]["reply"])
                    self.assertEqual(len(received_on_spoke), 1)
                    receipt = cmd_resp["receipt"]
                    self.assertIsNotNone(receipt)
                    if node_federation.binding_proof.crypto_available():
                        self.assertTrue(receipt["device_signature"])
                        self.assertTrue(receipt["relay_signature"])
                        self.assertTrue(
                            node_federation.verify_node_reply_signature(
                                receipt["device_public_key"],
                                receipt["device_signature"],
                                cmd_resp["envelope_id"],
                                "demo-windows",
                                "replied",
                                cmd_resp["reply"],
                            )
                        )
                        # Tampered device signature must be rejected by Hub!
                        env2 = pair_srv.node_federation.enqueue_envelope(
                            target_node_id="demo-windows",
                            sender_actor="owner",
                            kind="saber_command",
                            payload={"prompt": "tamper test"},
                        )
                        with self.assertRaises(Fault) as bad_sig:
                            pair_srv.node_federation.record_reply(
                                envelope_id=env2["envelope_id"],
                                node_id="demo-windows",
                                paired_actor=actor,
                                status="replied",
                                reply_payload={"reply": "forged"},
                                device_public_key=receipt["device_public_key"],
                                device_signature="00" * 64,
                            )
                        self.assertEqual(bad_sig.exception.status, 400)

                        # Half-signature (public key without signature) must also be rejected (400)
                        with self.assertRaises(Fault) as half_sig:
                            pair_srv.node_federation.record_reply(
                                envelope_id=env2["envelope_id"],
                                node_id="demo-windows",
                                paired_actor=actor,
                                status="replied",
                                reply_payload={"reply": "half"},
                                device_public_key=receipt["device_public_key"],
                                device_signature=None,
                            )
                        self.assertEqual(half_sig.exception.status, 400)

                        # Replay / overwrite of an already-replied envelope must be rejected (409)
                        with self.assertRaises(Fault) as replay:
                            pair_srv.node_federation.record_reply(
                                envelope_id=cmd_resp["envelope_id"],
                                node_id="demo-windows",
                                paired_actor=actor,
                                status="replied",
                                reply_payload={"reply": "overwritten"},
                            )
                        self.assertEqual(replay.exception.status, 409)

                    # 4. Simulate expired/stale access token -> SpokeFederationClient transparently renews via real /api/pair/renew!
                    old_tok = (spoke_device / "worker.token").read_text(encoding="utf-8").strip()
                    (spoke_device / "worker.token").write_text("expired-stale-token-0000000000000000\n", encoding="utf-8")
                    renewed_sync = spoke.sync_once(wait_seconds=0.0)
                    self.assertTrue(renewed_sync["sync"]["ok"])
                    new_tok = (spoke_device / "worker.token").read_text(encoding="utf-8").strip()
                    self.assertNotEqual(new_tok, old_tok)
                    self.assertNotEqual(new_tok, "expired-stale-token-0000000000000000")

                    # 5. Verify configure_spoke_link (`pair-spoke`) pairs via live Hub, writes BOM-free JSON,
                    #    and preserves device_home/ca_file when later switching Hub URL (e.g. LAN -> Tailscale).
                    actor2 = "win-scholar-peer"
                    code2 = issue(hub_state, actor2, follow_owner=True)
                    spoke2_state = root / "spoke2-relay"
                    hub_link_path = spoke2_state / "hub-link.json"
                    pair_res = node_federation.configure_spoke_link(
                        hub_url=f"https://127.0.0.1:{pair_port}",
                        state_dir=spoke2_state,
                        out_config=hub_link_path,
                        form_id="scholar",
                        node_id="win-scholar",
                        ca_file=pkg_dir / "ca.pem",
                        pair_actor=actor2,
                        pair_code=code2,
                    )
                    self.assertTrue(pair_res["ok"])
                    self.assertTrue(pair_res["paired"])
                    raw_cfg_bytes = hub_link_path.read_bytes()
                    self.assertFalse(raw_cfg_bytes.startswith(b"\xef\xbb\xbf"), "hub-link.json must not have UTF-8 BOM")
                    cfg1 = json.loads(raw_cfg_bytes.decode("utf-8"))
                    self.assertTrue(Path(cfg1["device_home"]).is_dir())
                    self.assertTrue((Path(cfg1["device_home"]) / "worker.token").is_file())

                    # Switching hub_url without re-pairing preserves existing device_home and ca_file
                    update_res = node_federation.configure_spoke_link(
                        hub_url="https://100.64.0.99:8767",
                        state_dir=spoke2_state,
                        out_config=hub_link_path,
                        form_id="scholar",
                        node_id="win-scholar",
                    )
                    self.assertTrue(update_res["ok"])
                    self.assertFalse(update_res["paired"])
                    cfg2 = json.loads(hub_link_path.read_text(encoding="utf-8"))
                    self.assertEqual(cfg2["hub_url"], "https://100.64.0.99:8767")
                    self.assertEqual(cfg2["device_home"], cfg1["device_home"])
                    self.assertEqual(cfg2["ca_file"], cfg1["ca_file"])
                finally:
                    pair_srv.shutdown()
                    hub_relay.shutdown()
                    pair_thread.join(timeout=5)
                    relay_thread.join(timeout=5)
                    mock_saber.shutdown()
                    mock_saber.server_close()
                    mock_saber_thread.join(timeout=5)


@unittest.skipUnless(HAS_ADK, "google-adk installed in .saber-venv")
class MultiFormSaberAdkA2aTests(unittest.TestCase):
    def test_five_saber_forms_have_distinct_personas_skills_and_isolated_memories(self):
        from saber_agent.agent import SaberRuntime, agent_card_to_dict, build_a2a_agent_card, build_saber_instruction
        from saber_agent.config import SABER_FORM_PROFILES, SaberConfig

        seen_skills = set()
        seen_instructions = set()
        with tempfile.TemporaryDirectory(prefix="v31-5forms-") as tmp:
            root = Path(tmp)
            runtimes = {}
            for form_id, profile in SABER_FORM_PROFILES.items():
                node_state = root / f"node-{form_id}"
                cfg = SaberConfig(
                    state_dir=node_state,
                    form_id=form_id,
                    node_id=f"pc-{form_id}",
                    node_name=f"Node {profile['name']}",
                    prefer_gateway=False,
                    enable_sse=False,
                )
                card = agent_card_to_dict(build_a2a_agent_card(cfg), config=cfg)
                skill_ids = [s["id"] for s in card["skills"]]
                self.assertIn(f"form_{form_id}", skill_ids)
                seen_skills.add(f"form_{form_id}")

                instr = build_saber_instruction(cfg)
                self.assertIn(profile["name"], instr)
                seen_instructions.add(instr)

                rt = SaberRuntime(cfg)
                rt.memory_service.remember(f"专属记忆-{form_id}", category="preference")
                runtimes[form_id] = rt

            self.assertEqual(len(seen_skills), 5)
            self.assertEqual(len(seen_instructions), 5)

            # Verify isolated local saber.sqlite memories between nodes
            knight_mems = [m["content"] for m in runtimes["knight"].memory_service.list_memories()]
            traveler_mems = [m["content"] for m in runtimes["traveler"].memory_service.list_memories()]
            self.assertIn("专属记忆-knight", knight_mems)
            self.assertNotIn("专属记忆-traveler", knight_mems)
            self.assertIn("专属记忆-traveler", traveler_mems)
            self.assertNotIn("专属记忆-knight", traveler_mems)

    def test_live_to_a2a_jsonrpc_bearer_guard_and_remote_a2a_client_auth(self):
        from saber_agent.agent import SaberRuntime, build_remote_a2a_agents
        from saber_agent.config import SaberConfig
        from saber_agent.daemon import SaberDaemonServer

        token = secrets.token_urlsafe(24)
        with tempfile.TemporaryDirectory(prefix="v31-a2a-live-") as tmp:
            state = Path(tmp)
            tok_file = state / "tokens" / "saber"
            tok_file.parent.mkdir(parents=True)
            tok_file.write_text(token + "\n", encoding="utf-8")

            cfg = SaberConfig(
                state_dir=state,
                token_file=tok_file,
                form_id="traveler",
                node_id="demo-windows",
                port=0,
                prefer_gateway=False,
                enable_sse=False,
                require_a2a_auth=True,
            )
            rt = SaberRuntime(cfg)
            daemon = SaberDaemonServer(rt, enable_sse=False)
            daemon.start_background()
            try:
                base = daemon.base_url

                from saber_agent.runtime_protocol import SABER_VERSION

                auth_hdrs = {"Authorization": f"Bearer {token}"}
                # 1. Agent card endpoints expose form metadata and current SABER_VERSION
                for path in ("/.well-known/agent-card.json", "/.well-known/agent.json"):
                    code, card = _http_json(f"{base}{path}", headers=auth_hdrs)
                    self.assertEqual(code, 200)
                    self.assertEqual(card["name"], "saber")
                    self.assertEqual(card["version"], SABER_VERSION)
                    self.assertTrue(any(s["id"] == "form_traveler" for s in card["skills"]))

                rpc_payload = {
                    "jsonrpc": "2.0",
                    "id": "req-1",
                    "method": "message/send",
                    "params": {
                        "message": {
                            "messageId": "msg-a2a-01",
                            "role": "user",
                            "parts": [{"kind": "text", "text": "查看当前状态"}],
                        }
                    },
                }

                # 2. Missing Bearer token -> 401
                code, err = _http_json(f"{base}/", method="POST", body=rpc_payload)
                self.assertEqual(code, 401)
                self.assertIn("error", err)

                # 3. Wrong Bearer token -> 401
                code, err = _http_json(
                    f"{base}/",
                    method="POST",
                    body=rpc_payload,
                    headers={"Authorization": "Bearer wrong-token"},
                )
                self.assertEqual(code, 401)

                # 4. Valid Bearer token -> real ADK `to_a2a()` JSON-RPC succeeds!
                code, rpc_res = _http_json(
                    f"{base}/",
                    method="POST",
                    body=rpc_payload,
                    headers={"Authorization": f"Bearer {token}"},
                )
                self.assertEqual(code, 200, rpc_res)
                self.assertEqual(rpc_res.get("jsonrpc"), "2.0")
                self.assertEqual(rpc_res.get("id"), "req-1")
                self.assertIn("result", rpc_res, rpc_res)

                # 5. Paused state blocks A2A JSON-RPC with 403
                _http_json(f"{base}/control", method="POST", body={"action": "pause"}, headers=auth_hdrs)
                code, blocked = _http_json(
                    f"{base}/",
                    method="POST",
                    body=rpc_payload,
                    headers=auth_hdrs,
                )
                self.assertEqual(code, 403)
                self.assertIn("暂停", blocked.get("error", {}).get("message", ""))
                _http_json(f"{base}/control", method="POST", body={"action": "resume"}, headers=auth_hdrs)

                # 6. Verify RemoteA2aAgent receives authenticated httpx.AsyncClient
                peer_cfg = SaberConfig(
                    state_dir=state / "hub",
                    token_file=tok_file,
                    remote_a2a_urls=(base,),
                    prefer_gateway=False,
                    enable_sse=False,
                )
                remotes = build_remote_a2a_agents(peer_cfg)
                self.assertEqual(len(remotes), 1)
                client = remotes[0]._httpx_client
                self.assertIsInstance(client, httpx.AsyncClient)
                self.assertEqual(client.headers.get("authorization"), f"Bearer {token}")
            finally:
                daemon.close_cleanly()

    def test_dynamic_roster_routes_codex_peer_claude_and_peer_saber_nodes(self):
        from saber_agent.model_adapter import _match_peer_node, _match_target_agent

        candidates = ["backend", "codex-peer", "claude", "expert"]
        # Longest-first exact matching selects codex-peer over codex/backend
        self.assertEqual(_match_target_agent("请把 Windows 检查派给 codex-peer 处理", candidates), "codex-peer")
        # Auto-discovered claude is matched cleanly
        self.assertEqual(_match_target_agent("请指派 claude 梳理模块边界", candidates), "claude")

        roster_res = {
            "nodes": [
                {"node_id": "demo-linux", "form_id": "knight", "form_name": "圣光骑士", "role": "hub"},
                {"node_id": "demo-windows", "form_id": "traveler", "form_name": "星海旅人", "role": "spoke"},
            ]
        }
        matched_by_id = _match_peer_node("让 demo-windows 检查本机 CLI 状态", roster_res, self_node_id="demo-linux")
        self.assertIsNotNone(matched_by_id)
        self.assertEqual(matched_by_id["node_id"], "demo-windows")

        matched_by_form = _match_peer_node("请星海旅人回报 Windows 端情况", roster_res, self_node_id="demo-linux")
        self.assertIsNotNone(matched_by_form)
        self.assertEqual(matched_by_form["node_id"], "demo-windows")

    def test_delegate_to_peer_saber_blocks_ssrf_and_no_double_local_roundtable(self):
        import asyncio
        from google.adk.models.llm_request import LlmRequest
        from google.genai import types
        from saber_agent.config import SaberConfig
        from saber_agent.model_adapter import DeterministicCoordinatorLlm
        from saber_agent.storage import AvalonSqliteMemoryService, CoordinationRunStore
        from saber_agent.tools import RelayClient, build_saber_tools

        with tempfile.TemporaryDirectory(prefix="v31-ssrf-") as tmp:
            state = Path(tmp)
            tok_file = state / "tokens" / "saber"
            tok_file.parent.mkdir(parents=True)
            tok_file.write_text("saber-secret-token-should-never-leak-123456\n", encoding="utf-8")

            cfg = SaberConfig(state_dir=state, token_file=tok_file, form_id="knight", node_id="demo-linux", enable_sse=False)
            mem = AvalonSqliteMemoryService(cfg.db_path)
            runs = CoordinationRunStore(cfg.db_path)
            tools = {
                fn.__name__: fn
                for fn in build_saber_tools(config=cfg, relay=RelayClient(cfg), memory_service=mem, run_store=runs)
            }
            delegate = tools["delegate_to_peer_saber"]

            # SSRF / metadata / unconfigured external URLs must be rejected before any HTTP call!
            for bad_url in (
                "http://169.254.169.254/latest/meta-data",
                "https://attacker.example.com",
                "http://user:pass@127.0.0.1:8779",
                "file:///etc/passwd",
            ):
                res = delegate("demo-windows", "ping", direct_url=bad_url)
                self.assertFalse(res["ok"], f"Expected SSRF rejection for {bad_url}: {res}")

            # Verify DeterministicCoordinatorLlm does NOT also trigger local convene_roundtable
            # after delegating a roundtable prompt to a peer node.
            llm = DeterministicCoordinatorLlm(actor="saber", default_scope="demo", node_id="demo-linux")
            tool_names = [
                "recall_memories",
                "inspect_roster_and_threads",
                "delegate_to_peer_saber",
                "convene_roundtable",
                "create_and_dispatch_plan",
                "remember_fact",
            ]
            req_cfg = types.GenerateContentConfig(
                tools=[
                    types.Tool(
                        function_declarations=[types.FunctionDeclaration(name=n) for n in tool_names]
                    )
                ]
            )
            contents = [
                types.Content(role="user", parts=[types.Part.from_text(text="请星海旅人召集圆桌评审 Windows 方案")]),
                types.Content(role="model", parts=[types.Part(function_call=types.FunctionCall(name="recall_memories", args={"query": "x"}))]),
                types.Content(role="user", parts=[types.Part(function_response=types.FunctionResponse(name="recall_memories", response={"memories": []}))]),
                types.Content(role="model", parts=[types.Part(function_call=types.FunctionCall(name="inspect_roster_and_threads", args={"scope": "demo"}))]),
                types.Content(role="user", parts=[types.Part(function_response=types.FunctionResponse(name="inspect_roster_and_threads", response={
                    "members": [{"id": "backend", "role": "agent", "recent": True}],
                    "nodes": [{"node_id": "demo-windows", "form_id": "traveler", "form_name": "星海旅人", "role": "spoke"}],
                }))]),
                types.Content(role="model", parts=[types.Part(function_call=types.FunctionCall(name="delegate_to_peer_saber", args={"node_id": "demo-windows", "prompt": "p", "scope": "demo"}))]),
                types.Content(role="user", parts=[types.Part(function_response=types.FunctionResponse(name="delegate_to_peer_saber", response={"ok": True, "node_id": "demo-windows", "status": "replied"}))]),
            ]
            llm_req = LlmRequest(contents=contents, config=req_cfg)

            async def _next_call():
                async for resp in llm.generate_content_async(llm_req):
                    return resp
                return None

            next_resp = asyncio.run(_next_call())
            self.assertIsNotNone(next_resp)
            fn_calls = [p.function_call.name for p in next_resp.content.parts if getattr(p, "function_call", None)]
            self.assertEqual(fn_calls, ["remember_fact"])
            self.assertNotIn("convene_roundtable", fn_calls)


if __name__ == "__main__":
    unittest.main()
