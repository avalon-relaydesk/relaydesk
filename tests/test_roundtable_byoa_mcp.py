"""Tests for BYOA Partner Agents over Streamable HTTP MCP: concurrency, human_gated & atomic cascading revocation."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.client import HTTPConnection
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from urllib import error, request

from desk.admin import add_byoa_agent, add_collaborator, init
from desk.handoff_mcp import create_http_server
from desk.server import Relay
from desk.worker import Client, RemoteError


def _patch_json(url: str, token: str, route: str, data: dict):
    payload = json.dumps(data, ensure_ascii=False).encode("utf-8")
    req = request.Request(
        url.rstrip("/") + route,
        data=payload,
        method="PATCH",
        headers={
            "Authorization": "Bearer " + token,
            "Content-Type": "application/json",
        },
    )
    try:
        with request.urlopen(req, timeout=10) as res:
            return json.load(res)
    except error.HTTPError as exc:
        exc.close()
        raise RemoteError(f"中继返回 HTTP {exc.code}", exc.code) from exc


def _drain_bus(sub):
    items = []
    while True:
        ev = sub.get(timeout=0.05)
        if ev is None:
            break
        items.append(ev)
    return items


class RoundtableByoaMcpTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name) / ".relay"
        init(self.state, seed_demo=True)
        add_collaborator(self.state, "alice", name="Alice", location="Partner A")
        add_collaborator(self.state, "bob", name="Bob", location="Partner B")
        add_byoa_agent(self.state, "alice-codex", name="Alice Codex", principal_actor="alice", location="Alice Host")
        add_byoa_agent(self.state, "alice-hermes", name="Alice Hermes", principal_actor="alice", location="Alice Host")
        add_byoa_agent(self.state, "bob-claude", name="Bob Claude", principal_actor="bob", location="Bob Host")

        self.relay = Relay(("127.0.0.1", 0), self.state)
        self.relay_thread = threading.Thread(target=self.relay.serve_forever, daemon=True)
        self.relay_thread.start()
        self.url = f"http://127.0.0.1:{self.relay.server_port}"

        self.mcp_server = create_http_server(self.url, "127.0.0.1", 0)
        self.mcp_thread = threading.Thread(target=self.mcp_server.serve_forever, daemon=True)
        self.mcp_thread.start()
        self.mcp_port = self.mcp_server.server_port

        self.owner_tok = (self.state / "tokens/owner").read_text(encoding="utf-8").strip()
        self.alice_tok = (self.state / "tokens/alice").read_text(encoding="utf-8").strip()
        self.bob_tok = (self.state / "tokens/bob").read_text(encoding="utf-8").strip()
        self.alice_codex_tok = (self.state / "tokens/alice-codex").read_text(encoding="utf-8").strip()
        self.alice_hermes_tok = (self.state / "tokens/alice-hermes").read_text(encoding="utf-8").strip()
        self.bob_claude_tok = (self.state / "tokens/bob-claude").read_text(encoding="utf-8").strip()

        self.owner = Client(self.url, self.owner_tok)
        self.alice = Client(self.url, self.alice_tok)
        self.bob = Client(self.url, self.bob_tok)

    def tearDown(self):
        self.mcp_server.shutdown()
        self.mcp_server.server_close()
        self.relay.shutdown()
        self.relay.server_close()
        self.tmp.cleanup()

    def _mcp_call(self, token: str, tool_name: str, arguments: dict, req_id: int = 1):
        payload = {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": arguments},
        }
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Authorization": "Bearer " + token,
        }
        with closing(HTTPConnection("127.0.0.1", self.mcp_port, timeout=10)) as conn:
            conn.request("POST", "/mcp", body=body, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()
            return resp.status, json.loads(raw.decode("utf-8"))

    def _create_shared_rt(self, key="rt-byoa-1", include_hermes=False):
        participants = [
            {"actor": "alice-codex", "seat_role": "engineer", "agent_mode": "byoa_mcp", "principal_actor": "alice"},
            {"actor": "bob-claude", "seat_role": "security", "agent_mode": "byoa_mcp", "principal_actor": "bob"},
        ]
        if include_hermes:
            participants.append({
                "actor": "alice-hermes",
                "seat_role": "reviewer",
                "agent_mode": "byoa_mcp",
                "principal_actor": "alice",
            })
        return self.owner.call("/api/roundtables", {
            "topic": "多伙伴自带 Agent (BYOA) MCP HTTP 联合架构评审",
            "visibility": "multi_human",
            "humans": ["alice", "bob"],
            "participants": participants,
            "key": key,
        })

    def test_concurrent_two_partners_byoa_mcp_http_zero_crosstalk_and_attribution(self):
        rt = self._create_shared_rt("rt-byoa-concurrent")
        rt_id = rt["id"]

        # Verify tools/list exposes new BYOA card tools.
        with closing(HTTPConnection("127.0.0.1", self.mcp_port, timeout=5)) as conn:
            req_body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}).encode("utf-8")
            conn.request("POST", "/mcp", body=req_body, headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer " + self.alice_codex_tok,
            })
            tools_resp = json.loads(conn.getresponse().read().decode("utf-8"))
        tool_names = {t["name"] for t in tools_resp["result"]["tools"]}
        self.assertTrue({
            "roundtable_list",
            "roundtable_read",
            "roundtable_read_card",
            "roundtable_add_card",
            "roundtable_speak",
        } <= tool_names)

        barrier = threading.Barrier(2)
        alice_card_text = "ALICE_CODEX_SPEC_BLOCK: 接口鉴权采用每请求独立令牌。\n" * 600
        bob_card_text = "BOB_CLAUDE_AUDIT_BLOCK: 验证所有跨席位归属标记无串号。\n" * 600

        def partner_flow(actor_id, token, principal, card_title, card_content, branch):
            results = {}
            barrier.wait()

            # 1. whoami
            st, r = self._mcp_call(token, "relay_whoami", {}, req_id=10)
            self.assertEqual(st, 200)
            self.assertFalse(r["result"].get("isError"))
            results["whoami"] = r["result"]["structuredContent"]["id"]

            # 2. roundtable_list (with scopes=[])
            st, r = self._mcp_call(token, "roundtable_list", {}, req_id=11)
            self.assertEqual(st, 200)
            self.assertFalse(r["result"].get("isError"))
            results["list_ids"] = [item["id"] for item in r["result"]["structuredContent"]["roundtables"]]

            # 3. roundtable_add_card
            st, r = self._mcp_call(token, "roundtable_add_card", {
                "roundtable_id": rt_id,
                "title": card_title,
                "content": card_content,
                "project_alias": "shared-gateway",
                "branch_ref": branch,
                "commit_head": "deadbeef",
                "source_node": f"{principal}-laptop",
                "key": f"card-{actor_id}",
            }, req_id=12)
            self.assertEqual(st, 200)
            self.assertFalse(r["result"].get("isError"), r)
            card_obj = r["result"]["structuredContent"]
            card_id = card_obj.get("card", card_obj)["id"]
            results["card_id"] = card_id

            # 4. roundtable_speak concurrently (3 turns each)
            for idx in range(3):
                st, r = self._mcp_call(token, "roundtable_speak", {
                    "roundtable_id": rt_id,
                    "text": f"{actor_id} 并发发言 #{idx + 1}（归属 {principal}）",
                    "stance": "analysis",
                    "key": f"speak-{actor_id}-{idx}",
                }, req_id=20 + idx)
                self.assertEqual(st, 200)
                self.assertFalse(r["result"].get("isError"), r)

            # 5. roundtable_read
            st, r = self._mcp_call(token, "roundtable_read", {"roundtable_id": rt_id}, req_id=30)
            self.assertEqual(st, 200)
            self.assertFalse(r["result"].get("isError"), r)
            results["read"] = r["result"]["structuredContent"]
            return results

        with ThreadPoolExecutor(max_workers=2) as pool:
            f_alice = pool.submit(
                partner_flow, "alice-codex", self.alice_codex_tok, "alice",
                "Alice Codex 接口方案", alice_card_text, "feat/alice-api",
            )
            f_bob = pool.submit(
                partner_flow, "bob-claude", self.bob_claude_tok, "bob",
                "Bob Claude 安全审计", bob_card_text, "feat/bob-audit",
            )
            res_alice = f_alice.result()
            res_bob = f_bob.result()

        self.assertEqual(res_alice["whoami"], "alice-codex")
        self.assertEqual(res_bob["whoami"], "bob-claude")
        self.assertEqual(res_alice["list_ids"], [rt_id])
        self.assertEqual(res_bob["list_ids"], [rt_id])

        # Cross-read each other's large card losslessly via roundtable_read_card!
        st, r_bob_reads_alice = self._mcp_call(
            self.bob_claude_tok,
            "roundtable_read_card",
            {"roundtable_id": rt_id, "card_id": res_alice["card_id"]},
            req_id=40,
        )
        self.assertEqual(st, 200)
        self.assertFalse(r_bob_reads_alice["result"].get("isError"))
        sc = r_bob_reads_alice["result"]["structuredContent"]
        self.assertEqual(sc.get("card", sc)["content"], alice_card_text)

        st, r_alice_reads_bob = self._mcp_call(
            self.alice_codex_tok,
            "roundtable_read_card",
            {"roundtable_id": rt_id, "card_id": res_bob["card_id"]},
            req_id=41,
        )
        self.assertEqual(st, 200)
        self.assertFalse(r_alice_reads_bob["result"].get("isError"))
        sc2 = r_alice_reads_bob["result"]["structuredContent"]
        self.assertEqual(sc2.get("card", sc2)["content"], bob_card_text)

        # Verify zero actor cross-talk and accurate on_behalf_of for all 6 turns.
        full_rt = self.owner.call(f"/api/roundtables/{rt_id}")
        self.assertEqual(len(full_rt["turns"]), 6)
        alice_turns = [t for t in full_rt["turns"] if t["actor"] == "alice-codex"]
        bob_turns = [t for t in full_rt["turns"] if t["actor"] == "bob-claude"]
        self.assertEqual(len(alice_turns), 3)
        self.assertEqual(len(bob_turns), 3)
        self.assertTrue(all(t["on_behalf_of"] == "alice" and t["approval_state"] == "published" for t in alice_turns))
        self.assertTrue(all(t["on_behalf_of"] == "bob" and t["approval_state"] == "published" for t in bob_turns))

    def test_byoa_direct_publish_private_material_and_human_gated_workflow(self):
        rt = self._create_shared_rt("rt-byoa-gated")
        rt_id = rt["id"]

        # 1. Default direct publish succeeds and carries on_behalf_of.
        st, direct_res = self._mcp_call(self.alice_codex_tok, "roundtable_speak", {
            "roundtable_id": rt_id,
            "text": "默认直发模式：建议先统一健康检查路由。",
            "stance": "proposal",
            "key": "turn-001",  # Idempotency identifier for the first turn.
        }, req_id=100)
        self.assertEqual(st, 200)
        self.assertFalse(direct_res["result"].get("isError"))
        bob_view = self.bob.call(f"/api/roundtables/{rt_id}")
        self.assertEqual(len(bob_view["turns"]), 1)
        self.assertEqual(bob_view["turns"][0]["on_behalf_of"], "alice")
        self.assertEqual(bob_view["turns"][0]["approval_state"], "published")

        # 2. Direct publish STILL rejects PRIVATE_MATERIAL!
        leaked_path = "/home/" + "alice/.ssh/id_rsa"
        st, leak_res = self._mcp_call(self.alice_codex_tok, "roundtable_speak", {
            "roundtable_id": rt_id,
            "text": f"切勿上传私钥 {leaked_path}",
            "stance": "analysis",
            "key": "byoa-leak-1",
        }, req_id=101)
        self.assertEqual(st, 200)
        self.assertTrue(leak_res["result"].get("isError"))

        # 3. Principal (alice) toggles human_gated on alice-codex via PATCH.
        patched = _patch_json(
            self.url,
            self.alice_tok,
            f"/api/roundtables/{rt_id}/participants/alice-codex",
            {"speak_policy": "human_gated"},
        )
        p_map = {p["actor"]: p for p in patched["participants"]}
        self.assertEqual(p_map["alice-codex"]["speak_policy"], "human_gated")

        # Unauthorized collaborator (bob) cannot toggle alice-codex's policy (403).
        with self.assertRaises(RemoteError) as bad_patch:
            _patch_json(
                self.url,
                self.bob_tok,
                f"/api/roundtables/{rt_id}/participants/alice-codex",
                {"speak_policy": "direct"},
            )
        self.assertEqual(bad_patch.exception.status, 403)

        # 4. Issue draft conclusion rev 1 (owner=signed, alice=signed, bob=pending) so we can check stale timing.
        self.owner.call(f"/api/roundtables/{rt_id}/conclude", {
            "decision": "采用统一健康检查并启用按席位门禁。",
            "consensus": ["保持零密钥泄露"],
        })
        self.alice.call(f"/api/roundtables/{rt_id}/signoff", {"decision": "signed"})

        # Subscribe SSE before gated turn.
        bus = self.relay.event_bus
        owner_sub = bus.subscribe(actor="owner", is_owner=True)
        alice_sub = bus.subscribe(actor="alice", is_owner=False)
        bob_sub = bus.subscribe(actor="bob", is_owner=False)
        self.addCleanup(owner_sub.close)
        self.addCleanup(alice_sub.close)
        self.addCleanup(bob_sub.close)

        # 5. alice-codex speaks under human_gated -> stored as pending_principal!
        st, gated_res = self._mcp_call(self.alice_codex_tok, "roundtable_speak", {
            "roundtable_id": rt_id,
            "text": "GATED_DRAFT_ONLY_FOR_ALICE: 建议把超时设为 30 秒。",
            "stance": "proposal",
            "key": "byoa-gated-1",
        }, req_id=102)
        self.assertEqual(st, 200)
        self.assertFalse(gated_res["result"].get("isError"), gated_res)
        sc = gated_res["result"]["structuredContent"]
        self.assertEqual(sc.get("approval_state"), "pending_principal")

        # Verify hidden from bob, owner & bob-claude, visible to alice!
        owner_view = self.owner.call(f"/api/roundtables/{rt_id}")
        bob_view = self.bob.call(f"/api/roundtables/{rt_id}")
        alice_view = self.alice.call(f"/api/roundtables/{rt_id}")
        self.assertFalse(any("GATED_DRAFT_ONLY_FOR_ALICE" in t["text"] for t in owner_view["turns"]))
        self.assertFalse(any("GATED_DRAFT_ONLY_FOR_ALICE" in t["text"] for t in bob_view["turns"]))
        pending_turns = [t for t in alice_view["turns"] if t.get("approval_state") == "pending_principal"]
        self.assertEqual(len(pending_turns), 1)
        pending_tid = pending_turns[0]["id"]

        st, bob_mcp_read = self._mcp_call(self.bob_claude_tok, "roundtable_read", {"roundtable_id": rt_id}, req_id=103)
        self.assertEqual(st, 200)
        bob_mcp_turns = bob_mcp_read["result"]["structuredContent"]["turns"]
        self.assertFalse(any("GATED_DRAFT_ONLY_FOR_ALICE" in t["text"] for t in bob_mcp_turns))

        # Verify SSE: ZERO room-wide roundtable.* broadcast to owner or bob; alice receives pending event!
        owner_rt_evs = [e for e in _drain_bus(owner_sub) if e["event"].startswith("roundtable.")]
        bob_evs = _drain_bus(bob_sub)
        alice_rt_evs = [e for e in _drain_bus(alice_sub) if e["event"].startswith("roundtable.")]
        self.assertEqual(owner_rt_evs, [], f"Owner must NOT receive pending_principal roundtable SSE: {owner_rt_evs}")
        self.assertEqual(bob_evs, [], f"Bob must NOT receive pending_principal SSE: {bob_evs}")
        self.assertTrue(len(alice_rt_evs) >= 1, "Principal alice should receive pending_principal notification")

        # Verify rev 1 signoffs are NOT stale yet!
        signoff_map = {s["actor"]: s["decision"] for s in owner_view["signoffs"]}
        self.assertEqual(signoff_map["owner"], "signed")
        self.assertEqual(signoff_map["alice"], "signed")

        # Bob cannot approve alice-codex's draft (403).
        with self.assertRaises(RemoteError) as bad_approve:
            self.bob.call(f"/api/roundtables/{rt_id}/turns/{pending_tid}/approve", {})
        self.assertEqual(bad_approve.exception.status, 403)

        # Also test reject_pending_turn on a second draft.
        st, gated_res_2 = self._mcp_call(self.alice_codex_tok, "roundtable_speak", {
            "roundtable_id": rt_id,
            "text": "GATED_DRAFT_TO_REJECT: 这条草稿将被撤回。",
            "stance": "analysis",
            "key": "byoa-gated-reject",
        }, req_id=104)
        self.assertEqual(st, 200)
        alice_view_2 = self.alice.call(f"/api/roundtables/{rt_id}")
        reject_tid = next(t["id"] for t in alice_view_2["turns"] if "GATED_DRAFT_TO_REJECT" in t["text"])
        self.alice.call(f"/api/roundtables/{rt_id}/turns/{reject_tid}/reject", {})
        alice_view_after_rej = self.alice.call(f"/api/roundtables/{rt_id}")
        self.assertFalse(any(t["id"] == reject_tid for t in alice_view_after_rej["turns"]))
        _drain_bus(owner_sub)
        _drain_bus(bob_sub)

        # 6. Alice approves pending_tid -> published, visible to all, room-wide SSE sent, signoffs become stale!
        approved = self.alice.call(f"/api/roundtables/{rt_id}/turns/{pending_tid}/approve", {})
        approved_turn = next(t for t in approved["turns"] if t["id"] == pending_tid)
        self.assertEqual(approved_turn["approval_state"], "published")
        self.assertEqual(approved_turn["approved_by"], "alice")

        bob_view_after = self.bob.call(f"/api/roundtables/{rt_id}")
        self.assertTrue(any(t["id"] == pending_tid for t in bob_view_after["turns"]))
        owner_evs_after = [e["event"] for e in _drain_bus(owner_sub)]
        bob_evs_after = [e["event"] for e in _drain_bus(bob_sub)]
        self.assertTrue(any(ev.startswith("roundtable.") for ev in owner_evs_after))
        self.assertTrue(any(ev.startswith("roundtable.") for ev in bob_evs_after))

        signoff_after = {s["actor"]: s["decision"] for s in bob_view_after["signoffs"]}
        self.assertEqual(signoff_after["owner"], "stale")
        self.assertEqual(signoff_after["alice"], "stale")

    def test_atomic_cascading_revocation_on_human_remove_and_leave(self):
        rt = self._create_shared_rt("rt-byoa-cascade", include_hermes=True)
        rt_id = rt["id"]

        # Seed a card before revocation to verify read_card is also blocked afterwards.
        st, card_r = self._mcp_call(self.alice_codex_tok, "roundtable_add_card", {
            "roundtable_id": rt_id,
            "title": "撤权前共享卡片",
            "content": "撤权前可见内容",
            "key": "pre-revoke-card",
        }, req_id=200)
        self.assertEqual(st, 200)
        self.assertFalse(card_r["result"].get("isError"))
        card_sc = card_r["result"]["structuredContent"]
        card_id = card_sc.get("card", card_sc)["id"]

        # 1. Owner removes human alice -> MUST atomically revoke alice, alice-codex AND alice-hermes!
        removed = self.owner.call(f"/api/roundtables/{rt_id}/participants/alice/remove", {})
        self.assertEqual(set(removed["cascaded_revoked"]), {"alice-codex", "alice-hermes"})
        parts = {p["actor"]: p for p in removed["roundtable"]["participants"]}
        for target in ("alice", "alice-codex", "alice-hermes"):
            self.assertEqual(parts[target]["status"], "removed", f"{target} must be cascaded to removed")
            self.assertTrue(parts[target]["revoked_at"])
        # Bob & bob-claude remain untouched and active.
        self.assertEqual(parts["bob"]["status"], "active")
        self.assertEqual(parts["bob-claude"]["status"], "active")

        # Verify in SQLite directly that all three share same atomic revocation state.
        with closing(sqlite3.connect(self.state / "central.sqlite")) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT actor, status, revoked_at FROM roundtable_participants "
                "WHERE roundtable_id = ? AND actor IN ('alice', 'alice-codex', 'alice-hermes')",
                (rt_id,),
            ).fetchall()
            self.assertEqual(len(rows), 3)
            self.assertTrue(all(r["status"] == "removed" and r["revoked_at"] for r in rows))

        # Both alice-codex and alice-hermes are IMMEDIATELY denied across ALL MCP roundtable tools!
        for tok in (self.alice_codex_tok, self.alice_hermes_tok):
            st, r_list = self._mcp_call(tok, "roundtable_list", {}, req_id=201)
            self.assertEqual(st, 200)
            self.assertEqual(r_list["result"]["structuredContent"]["roundtables"], [])

            st, r_read = self._mcp_call(tok, "roundtable_read", {"roundtable_id": rt_id}, req_id=202)
            self.assertEqual(st, 200)
            self.assertTrue(r_read["result"].get("isError"))

            st, r_card = self._mcp_call(tok, "roundtable_read_card", {"roundtable_id": rt_id, "card_id": card_id}, req_id=203)
            self.assertEqual(st, 200)
            self.assertTrue(r_card["result"].get("isError"))

            st, r_add = self._mcp_call(tok, "roundtable_add_card", {
                "roundtable_id": rt_id, "title": "偷渡卡片", "content": "x", "key": "sneak-card",
            }, req_id=204)
            self.assertEqual(st, 200)
            self.assertTrue(r_add["result"].get("isError"))

            st, r_speak = self._mcp_call(tok, "roundtable_speak", {
                "roundtable_id": rt_id, "text": "已撤权仍尝试发言", "key": "sneak-speak",
            }, req_id=205)
            self.assertEqual(st, 200)
            self.assertTrue(r_speak["result"].get("isError"))

        # 2. Bob self-leaves -> MUST atomically cascade-revoke bob-claude too!
        self.bob.call(f"/api/roundtables/{rt_id}/leave", {})
        after_leave = self.owner.call(f"/api/roundtables/{rt_id}")
        parts_after = {p["actor"]: p for p in after_leave["participants"]}
        self.assertEqual(parts_after["bob"]["status"], "removed")
        self.assertEqual(parts_after["bob-claude"]["status"], "removed")

        st, r_bob_speak = self._mcp_call(self.bob_claude_tok, "roundtable_speak", {
            "roundtable_id": rt_id, "text": "Bob 退席后代理尝试发言", "key": "bob-post-leave",
        }, req_id=210)
        self.assertEqual(st, 200)
        self.assertTrue(r_bob_speak["result"].get("isError"))


if __name__ == "__main__":
    unittest.main()
