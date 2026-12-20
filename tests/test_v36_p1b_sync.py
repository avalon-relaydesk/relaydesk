"""Phase 1B integration & unit tests:
- Tailscale-first routing priority (`tailscale_direct` -> `lan_direct`, direct_only never probes blind relay)
- Controlled cross-node commands (`discussion_invite`, `discussion_message`, `vault_blob_fetch`) + handler dispatch + ACL
- `sync_epoch_v36` watermark preventing legacy backfill
- 3 light entities (`thread_participant`, `project_memory_index`, `handoff_meta`) + `storage_state='remote_only'`
- Chunked Vault blob fetch (`> 200 KiB`, `<= 128 KiB` chunks) + streaming SHA-256 + Fail-Closed DLP (cross-boundary secret)
- Offline concurrent `doc_key` edits -> dual-file coexistence (`v2-<h8>.md` + `status='conflict_branch'`)
- `federation_policy_audit = 391` storm fix (`60s -> 300s -> 900s` backoff & circuit breaker + reset)
- On-demand single legacy thread pull (`pull_legacy_thread`) with pagination, idempotency, and `external_peer` rejection
"""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
from pathlib import Path
import shutil
import tempfile
import threading
import time
import unittest
from unittest import mock
from urllib import error as urlerror
from urllib import request as urlrequest
import uuid

from desk import (
    admin,
    discussion_v36,
    e2ee,
    edge_client,
    handoff_ledger,
    node_federation,
    peer_transport,
    server,
    sync_engine,
    vault,
)
from desk.store import Fault, as_json, timestamp


def _http_json(
    url: str,
    *,
    method: str = "GET",
    payload: dict | None = None,
    token: str | None = None,
    timeout: float = 15.0,
) -> tuple[int, dict]:
    body = None
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if payload is not None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urlrequest.Request(url, data=body, headers=headers, method=method)
    opener = urlrequest.build_opener(urlrequest.ProxyHandler({}))
    try:
        with closing(opener.open(req, timeout=timeout)) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else {}
    except urlerror.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        exc.close()
        try:
            parsed = json.loads(raw) if raw else {}
        except ValueError:
            parsed = {"raw": raw}
        return exc.code, parsed


def _cleanup_dir(path: Path) -> None:
    for _ in range(12):
        try:
            shutil.rmtree(path)
            return
        except OSError:
            time.sleep(0.08)
    shutil.rmtree(path, ignore_errors=True)


def _start_node(
    state_dir: Path,
    *,
    node_id: str,
    display_name: str,
    form_id: str = "knight",
    endpoint_kind: str = "tailscale",
    extra_endpoints: list[dict] | None = None,
) -> tuple[server.Relay, threading.Thread, str, str]:
    admin.init(state_dir, seed_demo=True)
    owner_token = (state_dir / "tokens" / "owner").read_text(encoding="utf-8").strip()
    srv = server.Relay(
        ("127.0.0.1", 0),
        state_dir,
        enable_peer_runtime=True,
        peer_port=0,
        enable_udp_discovery=False,
    )
    srv.allow_loopback_peers = True
    srv.node_id = node_id
    srv.node_name = display_name
    srv.saber_form = form_id
    peer_port = srv.peer_server.server_port if srv.peer_server is not None else 0
    eps: list[dict] = []
    if peer_port > 0:
        eps.append(
            {
                "kind": endpoint_kind,
                "host": "127.0.0.1",
                "port": peer_port,
                "url": f"http://127.0.0.1:{peer_port}",
            }
        )
    if extra_endpoints:
        eps.extend(extra_endpoints)
    srv.candidate_endpoints_override = eps
    if srv.node_transport is not None:
        srv.node_transport.lan_timeout = 0.6
        srv.node_transport.tailscale_timeout = 0.6
        srv.node_transport.heartbeat_interval = 60.0
    srv.sync_engine = sync_engine.SyncEngine(
        state_dir,
        federation_store=srv.node_federation,
        peer_transport=srv.node_transport,
        local_node_id=node_id,
        event_bus=srv.event_bus,
        store=srv.store,
    )
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    return srv, th, f"http://127.0.0.1:{srv.server_port}", owner_token


class _DualNodeTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="avalon_v36_p1b_"))
        self.srv_a, self.th_a, self.url_a, self.tok_a = _start_node(
            self.tmp / "node-a",
            node_id="win-node-a",
            display_name="Windows 节点 A",
            form_id="knight",
            endpoint_kind="tailscale",
        )
        self.srv_b, self.th_b, self.url_b, self.tok_b = _start_node(
            self.tmp / "node-b",
            node_id="linux-node-b",
            display_name="Linux 节点 B",
            form_id="scholar",
            endpoint_kind="tailscale",
        )
        # Keep background sync & heartbeat loops manual in deterministic tests unless explicitly invoked.
        for srv in (self.srv_a, self.srv_b):
            if getattr(srv, "sync_engine", None) is not None:
                srv.sync_engine.stop_background_loop()
            if getattr(srv, "node_transport", None) is not None:
                srv.node_transport.stop_heartbeat_loop()

    def tearDown(self):
        for srv in (self.srv_a, self.srv_b):
            try:
                if getattr(srv, "sync_engine", None) is not None:
                    srv.sync_engine.stop_background_loop()
            except Exception:
                pass
            try:
                srv.shutdown()
            except Exception:
                pass
            try:
                srv.server_close()
            except Exception:
                pass
        for th in (self.th_a, self.th_b):
            th.join(timeout=3.0)
        _cleanup_dir(self.tmp)

    def _pair_nodes(self, *, trust_tier: str = "owner_self") -> None:
        st_s, start_res = _http_json(
            f"{self.url_a}/api/nodes/pair/start",
            method="POST",
            payload={"code_format": "6digit", "trust_tier": trust_tier},
            token=self.tok_a,
        )
        self.assertEqual(st_s, 200, start_res)
        code = start_res["code"]

        st_j, join_res = _http_json(
            f"{self.url_b}/api/nodes/pair/join",
            method="POST",
            payload={"input": start_res["pair_key"], "trust_tier": trust_tier},
            token=self.tok_b,
        )
        self.assertEqual(st_j, 200, join_res)

        st_ca, conf_a = _http_json(
            f"{self.url_a}/api/nodes/pair/confirm",
            method="POST",
            payload={"code": code, "trust_tier": trust_tier},
            token=self.tok_a,
        )
        self.assertEqual(st_ca, 200, conf_a)

        st_cb, conf_b = _http_json(
            f"{self.url_b}/api/nodes/pair/confirm",
            method="POST",
            payload={"code": code, "trust_tier": trust_tier},
            token=self.tok_b,
        )
        self.assertEqual(st_cb, 200, conf_b)
        time.sleep(0.15)


class RoutingPriorityAndDirectOnlyTests(_DualNodeTestBase):
    def test_sort_endpoints_prefers_tailscale_over_lan(self):
        self.assertEqual(
            peer_transport.DEFAULT_DIRECT_ROUTE_ORDER,
            ("tailscale_direct", "lan_direct"),
        )
        eps = [
            {"kind": "lan", "host": "192.168.1.20", "port": 8788, "url": "http://192.168.1.20:8788"},
            {"kind": "tailscale", "host": "100.88.12.34", "port": 8788, "url": "http://100.88.12.34:8788"},
            {"kind": "lan", "host": "10.0.0.5", "port": 8788, "url": "http://10.0.0.5:8788"},
        ]
        ordered = peer_transport.sort_peer_endpoints(eps, allow_loopback=False)
        self.assertEqual(ordered[0]["host"], "100.88.12.34")
        self.assertEqual(ordered[0]["kind"], "tailscale")

    def test_live_e2ee_tailscale_first_lan_fallback_and_direct_only_no_blind_relay(self):
        self._pair_nodes(trust_tier="owner_self")
        b_port = self.srv_b.peer_server.server_port

        # Register BOTH Tailscale and LAN endpoints for B on A -> tailscale_direct MUST win first!
        dual_eps = [
            {"kind": "lan", "host": "127.0.0.1", "port": b_port, "url": f"http://127.0.0.1:{b_port}"},
            {"kind": "tailscale", "host": "127.0.0.1", "port": b_port, "url": f"http://127.0.0.1:{b_port}"},
        ]
        self.srv_a.node_federation.update_node_transport(
            "linux-node-b",
            node_federation.TRANSPORT_LAN_DIRECT,
            candidate_endpoints=dual_eps,
        )
        peer_transport.delete_last_good_endpoint(self.srv_a.state, "linux-node-b")
        self.srv_a.node_transport.forget_peer("linux-node-b")

        res1 = self.srv_a.node_transport.send_command("linux-node-b", "ping", {"hello": "ts-first"})
        self.assertTrue(res1["ok"], res1)
        self.assertTrue(res1["verified_signature"])
        self.assertEqual(res1["active_transport"], node_federation.TRANSPORT_TAILSCALE_DIRECT)
        self.assertEqual(res1["attempts"][0]["tier"], node_federation.TRANSPORT_TAILSCALE_DIRECT)

        # Make Tailscale endpoint unreachable while LAN endpoint remains live -> fallback to lan_direct!
        fallback_eps = [
            {"kind": "tailscale", "host": "127.0.0.1", "port": 1, "url": "http://127.0.0.1:1"},
            {"kind": "lan", "host": "127.0.0.1", "port": b_port, "url": f"http://127.0.0.1:{b_port}"},
        ]
        self.srv_a.node_federation.update_node_transport(
            "linux-node-b",
            node_federation.TRANSPORT_TAILSCALE_DIRECT,
            candidate_endpoints=fallback_eps,
        )
        peer_transport.delete_last_good_endpoint(self.srv_a.state, "linux-node-b")
        self.srv_a.node_transport.forget_peer("linux-node-b")
        self.srv_a.node_transport.health_tracker.reset_cooldowns("linux-node-b")

        res2 = self.srv_a.node_transport.send_command("linux-node-b", "ping", {"hello": "lan-fallback"})
        self.assertTrue(res2["ok"], res2)
        self.assertTrue(res2["verified_signature"])
        self.assertEqual(res2["active_transport"], node_federation.TRANSPORT_LAN_DIRECT)
        tiers_tried = [a["tier"] for a in res2["attempts"]]
        self.assertEqual(
            tiers_tried[:2],
            [node_federation.TRANSPORT_TAILSCALE_DIRECT, node_federation.TRANSPORT_LAN_DIRECT],
        )

        # Default direct_only profile MUST NOT probe blind relay even if rendezvous_url is populated on peer.
        cfg = edge_client.read_edge_config(self.srv_a.state)
        self.assertFalse(bool(cfg.get("enabled")))
        self.srv_a.node_federation.update_node_transport(
            "linux-node-b",
            node_federation.TRANSPORT_TAILSCALE_DIRECT,
            candidate_endpoints=[
                {"kind": "tailscale", "host": "127.0.0.1", "port": 1, "url": "http://127.0.0.1:1"},
            ],
            rendezvous_url="https://relay.example.invalid",
        )
        peer_transport.delete_last_good_endpoint(self.srv_a.state, "linux-node-b")
        self.srv_a.node_transport.forget_peer("linux-node-b")

        with mock.patch.object(edge_client.RendezvousClient, "relay_send") as spy_relay:
            with self.assertRaises(Fault) as ctx:
                self.srv_a.node_transport.send_envelope("linux-node-b", {"type": "heartbeat"})
            self.assertEqual(ctx.exception.status, 502)
            spy_relay.assert_not_called()


class CrossNodeControlledCommandsTests(_DualNodeTestBase):
    def test_live_e2ee_discussion_invite_and_message_realtime_and_custom_handler(self):
        self._pair_nodes(trust_tier="owner_self")
        discussion_v36.setup(self.srv_b.store)
        self.assertTrue({"discussion_invite", "discussion_message", "vault_blob_fetch"}.issubset(peer_transport.COMMAND_KINDS))

        # Subscribe to B's event_bus to observe SSE broadcasts in real time.
        sub_q = self.srv_b.event_bus.subscribe(actor="owner", is_owner=True)
        try:
            t0 = time.monotonic()
            inv_res = self.srv_a.node_transport.send_command(
                "linux-node-b",
                "discussion_invite",
                {
                    "thread_id": "thr-xnode-live-1",
                    "title": "跨机联合讨论室",
                    "actor": "saber",
                    "node_id": "win-node-a",
                    "invited_by": "owner",
                    "context_mode": "summary_and_vault",
                },
            )
            inv_elapsed = time.monotonic() - t0
            self.assertTrue(inv_res["ok"], inv_res)
            self.assertTrue(inv_res["verified_signature"])
            self.assertLess(inv_elapsed, 2.0)
            self.assertTrue(inv_res["reply"]["ok"])
            self.assertFalse(inv_res["reply"]["already_joined"])
            self.assertEqual(inv_res["reply"]["participant"]["actor"], "saber")

            # Verify participant persisted in B's thread_participants.
            with closing(self.srv_b.store._connect()) as conn:
                prow = conn.execute(
                    "SELECT thread_id, actor, node_id, context_mode FROM thread_participants "
                    "WHERE thread_id=? AND actor=? AND node_id=?",
                    ("thr-xnode-live-1", "saber", "win-node-a"),
                ).fetchone()
            self.assertIsNotNone(prow)
            self.assertEqual(prow["context_mode"], "summary_and_vault")

            t1 = time.monotonic()
            msg_res = self.srv_a.node_transport.send_command(
                "linux-node-b",
                "discussion_message",
                {
                    "thread_id": "thr-xnode-live-1",
                    "message_id": "msg-xnode-001",
                    "actor": "saber",
                    "actor_node_id": "win-node-a",
                    "text": "你好 Linux 端，这是一条实时跨机讨论消息！",
                    "turn_chain_id": "chain-x1",
                    "hop_count": 1,
                },
            )
            msg_elapsed = time.monotonic() - t1
            self.assertTrue(msg_res["ok"], msg_res)
            self.assertTrue(msg_res["verified_signature"])
            self.assertLess(msg_elapsed, 2.0)
            self.assertTrue(msg_res["reply"]["applied"])
            self.assertFalse(msg_res["reply"]["duplicate"])
            self.assertEqual(msg_res["reply"]["actor_node_id"], "win-node-a")

            # Verify persisted in B's messages table with actor_node_id!
            with closing(self.srv_b.store._connect()) as conn:
                mrow = conn.execute(
                    "SELECT id, thread_id, actor, text, actor_node_id, turn_chain_id, hop_count "
                    "FROM messages WHERE id=?",
                    ("msg-xnode-001",),
                ).fetchone()
            self.assertIsNotNone(mrow)
            self.assertEqual(mrow["actor_node_id"], "win-node-a")
            self.assertEqual(mrow["turn_chain_id"], "chain-x1")
            self.assertEqual(int(mrow["hop_count"]), 1)

            # Duplicate send of same message_id is strictly idempotent.
            dup_res = self.srv_a.node_transport.send_command(
                "linux-node-b",
                "discussion_message",
                {
                    "thread_id": "thr-xnode-live-1",
                    "message_id": "msg-xnode-001",
                    "actor": "saber",
                    "text": "你好 Linux 端，这是一条实时跨机讨论消息！",
                },
            )
            self.assertTrue(dup_res["ok"])
            self.assertTrue(dup_res["reply"]["duplicate"])
            with closing(self.srv_b.store._connect()) as conn:
                cnt = conn.execute("SELECT COUNT(*) FROM messages WHERE id='msg-xnode-001'").fetchone()[0]
            self.assertEqual(cnt, 1)

            # Verify SSE broadcasts emitted both `thread.participant_added` and `message.created`.
            seen_events: list[str] = []
            while True:
                ev = sub_q.get(timeout=0.05)
                if ev is None:
                    break
                seen_events.append(str(ev.get("event") or ""))
            self.assertIn("thread.participant_added", seen_events)
            self.assertIn("message.created", seen_events)

            # Verify custom handler registration & unregistration dispatch.
            captured: list[tuple[dict, dict]] = []

            def _custom_invite(payload: dict, ctx: dict) -> dict:
                captured.append((payload, ctx))
                return {"ok": True, "custom_handled": True, "thread_id": payload.get("thread_id")}

            self.srv_b.node_transport.register_command_handler("discussion_invite", _custom_invite)
            try:
                cust_res = self.srv_a.node_transport.send_command(
                    "linux-node-b",
                    "discussion_invite",
                    {"thread_id": "thr-custom-1", "actor": "muse"},
                )
                self.assertTrue(cust_res["ok"])
                self.assertTrue(cust_res["reply"].get("custom_handled"))
                self.assertEqual(len(captured), 1)
                self.assertEqual(captured[0][1]["from_node_id"], "win-node-a")
            finally:
                self.srv_b.node_transport.unregister_command_handler("discussion_invite")
        finally:
            self.srv_b.event_bus.unsubscribe(sub_q)

    def test_external_peer_restricted_to_authorized_shared_room_and_blocked_from_owner_vault(self):
        self._pair_nodes(trust_tier="external_peer")
        handoff_ledger.setup(self.srv_b.store)
        discussion_v36.setup(self.srv_b.store)

        # B stores a private owner_self Vault document AND a shared-room Vault document.
        shared_room_id = str(uuid.uuid4())
        priv_doc = vault.write_vault_doc(
            self.srv_b.store,
            actor="owner",
            scope="demo",
            project="atlas",
            doc_key="private-owner-secrets-plan",
            title="机主私有规划",
            content="# 机主私有规划\n仅限机主自持设备读取。",
            thread_id="",
        )
        shared_doc = vault.write_vault_doc(
            self.srv_b.store,
            actor="owner",
            scope="demo",
            project="atlas",
            doc_key="shared-collab-spec",
            title="共享讨论室规格",
            content="# 共享讨论室规格\n允许已授权协作伙伴读取。",
            thread_id=shared_room_id,
        )

        # 1. Unauthorized room discussion_message MUST be rejected & audited!
        unauth_msg = self.srv_a.node_transport.send_command(
            "linux-node-b",
            "discussion_message",
            {"thread_id": "room-unauth-99", "room_id": "room-unauth-99", "actor": "partner", "text": "试图越权发言"},
        )
        self.assertFalse(unauth_msg["ok"])
        self.assertTrue(unauth_msg.get("policy_denied"))

        # 2. Enable shared-room collaboration capability + read_write ACL for shared_room_id -> discussion succeeds!
        self.srv_b.node_federation.update_node_trust(
            "win-node-a",
            trust_tier="external_peer",
            allowed_kinds=["ping", "heartbeat", "sync_shared_room", "roundtable"],
        )
        self.srv_b.sync_engine.grant_room_acl(
            "win-node-a",
            shared_room_id,
            room_type="thread",
            access_mode="read_write",
        )
        # Even WITH sync_shared_room capability enabled, unauthorized rooms MUST still be blocked by room ACL!
        unauth_room_still_denied = self.srv_a.node_transport.send_command(
            "linux-node-b",
            "discussion_message",
            {"thread_id": "room-unauth-99", "room_id": "room-unauth-99", "actor": "partner", "text": "未授权房间仍须拦截"},
        )
        self.assertFalse(unauth_room_still_denied["ok"])
        self.assertTrue(unauth_room_still_denied.get("policy_denied"))
        auth_msg = self.srv_a.node_transport.send_command(
            "linux-node-b",
            "discussion_message",
            {
                "thread_id": shared_room_id,
                "room_id": shared_room_id,
                "message_id": "msg-ext-ok-1",
                "actor": "partner",
                "text": "在已授权共享讨论室发言",
            },
        )
        self.assertTrue(auth_msg["ok"], auth_msg)
        self.assertTrue(auth_msg["reply"]["applied"])

        # 3. External peer MUST NEVER fetch owner_self private vault blob (with or without spoofed room_id)!
        priv_fetch_no_room = self.srv_a.node_transport.send_command(
            "linux-node-b",
            "vault_blob_fetch",
            {"sha256": priv_doc["sha256"], "offset": 0, "length": 4096},
        )
        self.assertFalse(priv_fetch_no_room["ok"])
        self.assertTrue(priv_fetch_no_room.get("policy_denied"))

        priv_fetch_spoof_room = self.srv_a.node_transport.send_command(
            "linux-node-b",
            "vault_blob_fetch",
            {"sha256": priv_doc["sha256"], "room_id": shared_room_id, "offset": 0, "length": 4096},
        )
        self.assertFalse(priv_fetch_spoof_room["ok"])
        self.assertTrue(priv_fetch_spoof_room.get("policy_denied"))

        audits = self.srv_b.node_federation.list_policy_audit(node_id="win-node-a")
        self.assertTrue(any(a["kind"] == "vault_blob_fetch" and a["decision"] == "rejected" for a in audits))

        # 4. External peer CAN fetch the authorized shared-room vault blob via chunked fetch!
        fetched = sync_engine.fetch_vault_blob_chunked(
            self.srv_a.node_transport,
            "linux-node-b",
            shared_doc["sha256"],
            state_dir=self.srv_a.state,
            room_id=shared_room_id,
            store=self.srv_a.store,
        )
        self.assertTrue(fetched["ok"])
        self.assertEqual(fetched["sha256"], shared_doc["sha256"])


class SyncEpochLightEntitiesVaultAndConflictsTests(_DualNodeTestBase):
    def test_sync_epoch_v36_prevents_legacy_backfill_and_syncs_incremental_ops(self):
        self._pair_nodes(trust_tier="owner_self")
        eng_a: sync_engine.SyncEngine = self.srv_a.sync_engine
        eng_b: sync_engine.SyncEngine = self.srv_b.sync_engine

        # Simulate pre-v3.6 historical threads in central.sqlite AND pre-epoch ops in sync_op_log on Node B.
        with closing(self.srv_b.store._connect()) as conn, conn:
            for i in range(3):
                conn.execute(
                    "INSERT INTO threads(id, title, scope, actor, created_at, updated_at) VALUES (?, ?, 'demo', 'owner', ?, ?)",
                    (f"thr-old-legacy-{i}", f"历史旧帖 {i}", "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"),
                )
        pre_op = eng_b.record_local_op(
            "message",
            "msg-pre-epoch-1",
            "insert",
            {"thread_id": "thr-old-legacy-0", "body": "旧时代历史消息，严禁盲目回灌"},
        )
        # Establish sync_epoch_v36 watermark at current head on Node B (simulating upgrade from pre-v3.6 DB).
        epoch_info = eng_b.establish_sync_epoch_v36(reset=True)
        self.assertGreaterEqual(int(epoch_info["epoch_op_seq"]), int(pre_op["local_seq"]))
        self.assertIn("sync_epoch_v36", eng_b.get_status())

        # Record a brand-new post-epoch incremental op on Node B.
        post_op = eng_b.record_local_op(
            "message",
            "msg-post-epoch-1",
            "insert",
            {"thread_id": "thr-v36-new-1", "body": "v3.6 水位线之后的新增增量消息"},
        )
        self.assertGreater(int(post_op["local_seq"]), int(epoch_info["epoch_op_seq"]))

        # Node A pulls from Node B -> MUST receive ONLY post-epoch op and ZERO pre-epoch/legacy threads!
        res = eng_a.trigger_sync(peer_node_id="linux-node-b", pull=True)
        self.assertTrue(res["ok"], res)
        self.assertIsNotNone(eng_a.get_entity_state("message", "msg-post-epoch-1"))
        self.assertIsNone(eng_a.get_entity_state("message", "msg-pre-epoch-1"))
        with closing(self.srv_a.store._connect()) as conn:
            old_cnt = conn.execute("SELECT COUNT(*) FROM threads WHERE id LIKE 'thr-old-legacy-%'").fetchone()[0]
        self.assertEqual(old_cnt, 0)

    def test_three_light_entities_chunked_vault_fetch_gt_200kib_sha256_and_dlp(self):
        self._pair_nodes(trust_tier="owner_self")
        eng_a: sync_engine.SyncEngine = self.srv_a.sync_engine
        eng_b: sync_engine.SyncEngine = self.srv_b.sync_engine
        handoff_ledger.setup(self.srv_a.store)
        handoff_ledger.setup(self.srv_b.store)
        discussion_v36.setup(self.srv_a.store)
        discussion_v36.setup(self.srv_b.store)

        # 1. Create a > 200 KiB clean Markdown document in B's Vault (~260 KiB -> requires 3 chunks at 100 KiB).
        body_lines = [f"## 章节 {i}\n这是 Avalon v3.6 轻索引与分块安全同步测试段落内容，编号 #{i:04d}。\n" for i in range(2600)]
        big_md = "# Avalon v3.6 架构蓝图\n\n" + "".join(body_lines)
        big_bytes = big_md.encode("utf-8")
        self.assertGreater(len(big_bytes), 200 * 1024)

        doc_b = vault.write_vault_doc(
            self.srv_b.store,
            actor="owner",
            scope="demo",
            project="atlas",
            doc_key="arch-v36-blueprint",
            title="Avalon v3.6 架构蓝图",
            content=big_md,
            tags=["v3.6", "vault"],
        )
        expected_sha = doc_b["sha256"]

        # 2. Record the 3 new light entity types on B (deliberately passing huge body & >600-char summary to verify stripping!).
        eng_b.record_local_op(
            "thread_participant",
            "thr-light-1:muse@linux-node-b",
            "upsert",
            {
                "thread_id": "thr-light-1",
                "actor": "muse",
                "node_id": "linux-node-b",
                "invited_by": "owner",
                "context_mode": "summary_and_vault",
            },
        )
        pm_op = eng_b.record_local_op(
            "project_memory_index",
            doc_b["id"],
            "upsert",
            {
                "id": doc_b["id"],
                "scope": doc_b["scope"],
                "project": "atlas",
                "doc_key": "arch-v36-blueprint",
                "version": doc_b["version"],
                "title": doc_b["title"],
                "summary": "摘要" * 450,  # 900 chars -> MUST be truncated to <= 600!
                "content": big_md,  # >200 KiB -> MUST be stripped before sync_op_log!
                "body": big_md,
                "file_path": doc_b["file_path"],
                "mime_type": doc_b["mime_type"],
                "sha256": expected_sha,
                "size_bytes": doc_b["size_bytes"],
                "tags": ["v3.6", "vault"],
                "origin_node_id": "linux-node-b",
            },
        )
        eng_b.record_local_op(
            "handoff_meta",
            "ho-v36-meta-1",
            "upsert",
            {
                "id": "ho-v36-meta-1",
                "thread_id": "thr-light-1",
                "scope": "demo",
                "project": "atlas",
                "from_actor": "owner",
                "to_actor": "backend",
                "goal": "完成 Phase 1B 轻索引同步验收",
                "branch": "feat/v36-p1b",
                "status": "open",
            },
        )

        # Assert large content NEVER entered B's sync_op_log and summary <= 600 chars!
        stored_pm = eng_b.get_entity_state("project_memory_index", doc_b["id"])
        self.assertIsNotNone(stored_pm)
        self.assertNotIn("content", stored_pm["payload"])
        self.assertNotIn("body", stored_pm["payload"])
        self.assertLessEqual(len(stored_pm["payload"]["summary"]), sync_engine.MAX_LIGHT_SUMMARY_CHARS)
        with closing(eng_b._connect()) as sconn:
            op_row = sconn.execute("SELECT payload_json FROM sync_op_log WHERE op_id=?", (pm_op["op_id"],)).fetchone()
        self.assertIsNotNone(op_row)
        self.assertLess(len(op_row["payload_json"]), 4096)
        self.assertNotIn('"content"', op_row["payload_json"])

        # 3. Sync B -> A and verify all 3 light entities replayed into A's central.sqlite!
        sync_res = eng_a.trigger_sync(peer_node_id="linux-node-b", pull=True)
        self.assertTrue(sync_res["ok"], sync_res)

        with closing(self.srv_a.store._connect()) as conn:
            tp_row = conn.execute(
                "SELECT * FROM thread_participants WHERE thread_id='thr-light-1' AND actor='muse' AND node_id='linux-node-b'"
            ).fetchone()
            self.assertIsNotNone(tp_row)

            ho_row = conn.execute("SELECT * FROM structured_handoffs WHERE id='ho-v36-meta-1'").fetchone()
            self.assertIsNotNone(ho_row)
            self.assertEqual(ho_row["goal"], "完成 Phase 1B 轻索引同步验收")

            pm_row = conn.execute("SELECT * FROM project_memory WHERE id=?", (doc_b["id"],)).fetchone()
            self.assertIsNotNone(pm_row)
            self.assertEqual(pm_row["sha256"], expected_sha)
            self.assertEqual(pm_row["storage_state"], "remote_only")
            self.assertLessEqual(len(pm_row["summary"]), sync_engine.MAX_LIGHT_SUMMARY_CHARS)

        # 4. On-demand chunked fetch (> 200 KiB across 3 chunks <= 128 KiB) with streaming SHA-256 verification!
        fetched = sync_engine.fetch_vault_blob_chunked(
            self.srv_a.node_transport,
            "linux-node-b",
            expected_sha,
            state_dir=self.srv_a.state,
            chunk_size=100_000,
            store=self.srv_a.store,
        )
        self.assertTrue(fetched["ok"])
        self.assertEqual(fetched["sha256"], expected_sha)
        self.assertEqual(fetched["size_bytes"], len(big_bytes))
        self.assertGreaterEqual(fetched["chunks_fetched"], 3)
        self.assertFalse(fetched["already_local"])

        blob_on_a = Path(fetched["blob_path"])
        self.assertTrue(blob_on_a.is_file())
        self.assertEqual(hashlib.sha256(blob_on_a.read_bytes()).hexdigest(), expected_sha)
        self.assertEqual(blob_on_a.read_bytes(), big_bytes)

        # Verify project_memory flipped to storage_state='local' AND human-readable file materialized!
        with closing(self.srv_a.store._connect()) as conn:
            pm_after = conn.execute("SELECT storage_state, file_path FROM project_memory WHERE id=?", (doc_b["id"],)).fetchone()
        self.assertEqual(pm_after["storage_state"], "local")
        mat_path = vault.vault_root(self.srv_a.state) / pm_after["file_path"]
        self.assertTrue(mat_path.is_file())
        self.assertEqual(mat_path.read_bytes(), big_bytes)

        # 5. Tampered chunk SHA-256 rejection test (quarantine cleaned up, corrupted blob never committed!).
        fake_sha = "a" * 64

        class _TamperedTransport:
            def send_command(self, peer, kind, payload, **kwargs):
                return {
                    "ok": True,
                    "reply": {
                        "ok": True,
                        "sha256": fake_sha,
                        "offset": 0,
                        "length": 10,
                        "total_bytes": 10,
                        "eof": True,
                        "chunk_b64": "aGVsbG8xMjM0NQ==",
                    },
                }

        with self.assertRaises(Fault) as bad_ctx:
            sync_engine.fetch_vault_blob_chunked(
                _TamperedTransport(),
                "linux-node-b",
                fake_sha,
                state_dir=self.srv_a.state,
            )
        self.assertEqual(bad_ctx.exception.status, 502)
        self.assertFalse((vault.vault_root(self.srv_a.state) / "blobs" / "sha256" / "aa" / fake_sha).exists())
        self.assertEqual(list((vault.vault_root(self.srv_a.state) / ".quarantine").glob("*.part")), [])

        # 6. Outbound Fail-Closed DLP test: secret spanning across a 128 KiB chunk boundary MUST be blocked!
        prefix = b"A" * (131072 - 12)
        secret_across_boundary = b"sk" + b"-ant-api03-" + b"TESTDLPTOKEN99887766554433221100"
        leaky_bytes = prefix + secret_across_boundary + b"\nend\n"
        leaky_sha = hashlib.sha256(leaky_bytes).hexdigest()
        b_vroot = vault.ensure_vault_dirs(self.srv_b.state)
        vault._safe_write_bytes(b_vroot, f"blobs/sha256/{leaky_sha[:2]}/{leaky_sha}", leaky_bytes, allow_no_suffix=True)

        with self.assertRaises(Fault) as dlp_ctx:
            sync_engine.fetch_vault_blob_chunked(
                self.srv_a.node_transport,
                "linux-node-b",
                leaky_sha,
                state_dir=self.srv_a.state,
                chunk_size=131072,
            )
        self.assertEqual(dlp_ctx.exception.status, 403)
        self.assertFalse((vault.vault_root(self.srv_a.state) / "blobs" / "sha256" / leaky_sha[:2] / leaky_sha).exists())
        b_audits = self.srv_b.node_federation.list_policy_audit(node_id="win-node-a")
        self.assertTrue(any(a["reason"] == "dlp_blocked" and a["decision"] == "rejected" for a in b_audits))

    def test_offline_concurrent_doc_key_edit_dual_file_coexistence(self):
        self._pair_nodes(trust_tier="owner_self")
        eng_a: sync_engine.SyncEngine = self.srv_a.sync_engine
        eng_b: sync_engine.SyncEngine = self.srv_b.sync_engine
        handoff_ledger.setup(self.srv_a.store)
        handoff_ledger.setup(self.srv_b.store)

        # Establish shared v1 on both nodes first.
        v1_content = "# Atlas 路线图 v1\n初始版本内容。\n"
        doc_a1 = vault.write_vault_doc(
            self.srv_a.store,
            actor="owner",
            scope="demo",
            project="atlas",
            doc_key="plan-roadmap",
            title="Atlas 路线图",
            content=v1_content,
        )
        doc_b1 = vault.write_vault_doc(
            self.srv_b.store,
            actor="owner",
            scope="demo",
            project="atlas",
            doc_key="plan-roadmap",
            title="Atlas 路线图",
            content=v1_content,
        )
        self.assertEqual(doc_a1["sha256"], doc_b1["sha256"])

        # Offline concurrent edit: Node A writes its v2, Node B writes a DIFFERENT v2 on the same doc_key!
        v2_a_content = "# Atlas 路线图 v2 (Windows 版)\n示例端补充了导览和筛选需求。\n"
        v2_b_content = "# Atlas 路线图 v2 (Linux 版)\n另一端补充了同步和导出需求。\n"
        doc_a2 = vault.write_vault_doc(
            self.srv_a.store,
            actor="owner",
            scope="demo",
            project="atlas",
            doc_key="plan-roadmap",
            title="Atlas 路线图",
            content=v2_a_content,
        )
        doc_b2 = vault.write_vault_doc(
            self.srv_b.store,
            actor="owner",
            scope="demo",
            project="atlas",
            doc_key="plan-roadmap",
            title="Atlas 路线图",
            content=v2_b_content,
        )
        self.assertEqual(doc_a2["version"], 2)
        self.assertEqual(doc_b2["version"], 2)
        self.assertNotEqual(doc_a2["sha256"], doc_b2["sha256"])

        # Both nodes record their local project_memory_index ops offline (same entity_id=doc_key or distinct doc ids).
        eng_a.record_local_op(
            "project_memory_index",
            "plan-roadmap",
            "upsert",
            {
                "id": doc_a2["id"],
                "scope": doc_a2["scope"],
                "project": "atlas",
                "doc_key": "plan-roadmap",
                "version": 2,
                "title": "Atlas 路线图",
                "summary": "Windows 端补充了前端动效与 3D 角色规划",
                "file_path": doc_a2["file_path"],
                "sha256": doc_a2["sha256"],
                "size_bytes": doc_a2["size_bytes"],
                "parent_sha256": doc_a1["sha256"],
                "origin_node_id": "win-node-a",
            },
        )
        eng_b.record_local_op(
            "project_memory_index",
            "plan-roadmap",
            "upsert",
            {
                "id": doc_b2["id"],
                "scope": doc_b2["scope"],
                "project": "atlas",
                "doc_key": "plan-roadmap",
                "version": 2,
                "title": "Atlas 路线图",
                "summary": "Linux 端补充了 Tailscale 与后端同步规划",
                "file_path": doc_b2["file_path"],
                "sha256": doc_b2["sha256"],
                "size_bytes": doc_b2["size_bytes"],
                "parent_sha256": doc_b1["sha256"],
                "origin_node_id": "linux-node-b",
            },
        )

        # Reconnect and pull B's index into A!
        sync_res = eng_a.trigger_sync(peer_node_id="linux-node-b", pull=True)
        self.assertTrue(sync_res["ok"], sync_res)

        # Fetch B's blob onto A -> materializes the conflict branch file alongside A's primary file!
        fetch_res = sync_engine.fetch_vault_blob_chunked(
            self.srv_a.node_transport,
            "linux-node-b",
            doc_b2["sha256"],
            state_dir=self.srv_a.state,
            store=self.srv_a.store,
        )
        self.assertTrue(fetch_res["ok"])

        with closing(self.srv_a.store._connect()) as conn:
            rows = conn.execute(
                "SELECT id, version, status, file_path, sha256, storage_state "
                "FROM project_memory WHERE project='atlas' AND doc_key='plan-roadmap' "
                "AND status IN ('active', 'conflict_branch') ORDER BY status ASC"
            ).fetchall()
        by_status = {r["status"]: dict(r) for r in rows}
        self.assertIn("active", by_status, rows)
        self.assertIn("conflict_branch", by_status, rows)

        active_row = by_status["active"]
        branch_row = by_status["conflict_branch"]
        self.assertEqual(active_row["sha256"], doc_a2["sha256"])
        self.assertEqual(branch_row["sha256"], doc_b2["sha256"])
        self.assertEqual(branch_row["storage_state"], "local")
        self.assertIn(f"-v2-{doc_b2['sha256'][:8]}.md", branch_row["file_path"])
        self.assertNotEqual(active_row["file_path"], branch_row["file_path"])

        # Both human-readable files coexist on A's disk with exact uncorrupted contents!
        vroot_a = vault.vault_root(self.srv_a.state)
        file_a = vroot_a / active_row["file_path"]
        file_b = vroot_a / branch_row["file_path"]
        self.assertTrue(file_a.is_file())
        self.assertTrue(file_b.is_file())
        self.assertEqual(file_a.read_text(encoding="utf-8"), v2_a_content)
        self.assertEqual(file_b.read_text(encoding="utf-8"), v2_b_content)


class PolicyAuditStormBreakerAndLegacyPullTests(_DualNodeTestBase):
    def test_sync_owner_full_not_allowed_10_autopulls_produce_only_1_attempt_and_1_audit(self):
        self._pair_nodes(trust_tier="owner_self")
        eng_a: sync_engine.SyncEngine = self.srv_a.sync_engine

        # Reproduce the real-world 391 audit storm trigger:
        # Peer B narrows win-node-a's allowed_kinds to omit `sync_owner_full` (legacy pre-v3.5 paired peer).
        self.srv_b.node_federation.update_node_trust(
            "win-node-a",
            trust_tier="owner_self",
            allowed_kinds=["ping", "heartbeat", "handoff"],
        )

        # Snapshot any pre-existing pairing-handshake audit rows before running the 10 autopulls.
        before_ids = {
            a["id"]
            for a in self.srv_b.node_federation.list_policy_audit(node_id="win-node-a", limit=50)
        }

        # Spy on A's network sends to count exact wire attempts!
        send_count = 0
        orig_send = self.srv_a.node_transport.send_envelope

        def _counting_send(*args, **kwargs):
            nonlocal send_count
            send_count += 1
            return orig_send(*args, **kwargs)

        with mock.patch.object(self.srv_a.node_transport, "send_envelope", side_effect=_counting_send):
            results = []
            for _ in range(10):
                results.append(eng_a.autopull_peer_domain("linux-node-b", sync_engine.DOMAIN_OWNER_THREAD))

        # Exact acceptance bar: 10 consecutive autopulls -> ONLY 1 wire attempt & ONLY 1 audit record!
        self.assertEqual(send_count, 1, f"expected 1 wire attempt, got {send_count}; results={results}")
        self.assertTrue(all(r.get("policy_blocked") for r in results[1:]))

        audits = [
            a
            for a in self.srv_b.node_federation.list_policy_audit(node_id="win-node-a", limit=50)
            if a["decision"] == "rejected" and a["id"] not in before_ids
        ]
        self.assertEqual(len(audits), 1, f"expected exactly 1 new policy audit row, got {len(audits)}: {audits}")
        self.assertEqual(audits[0]["reason"], "sync_owner_full_not_allowed")

        # Verify A's backoff state (1st denial -> 60s backoff).
        st1 = eng_a.get_policy_backoff("linux-node-b", sync_engine.SCOPE_OWNER_FULL)
        self.assertIsNotNone(st1)
        self.assertEqual(st1["denial_count"], 1)
        self.assertFalse(st1["circuit_open"])
        self.assertGreater(st1["blocked_until"], time.time() + 45.0)

        # Verify 60s -> 300s -> 900s escalation & circuit breaker trip on 3rd denial!
        eng_a.reset_policy_backoff("linux-node-b", sync_engine.SCOPE_OWNER_FULL)
        t_base = 2_000_000.0
        d1 = eng_a.record_policy_denial("linux-node-b", sync_engine.SCOPE_OWNER_FULL, "sync_owner_full_not_allowed", now=t_base)
        self.assertEqual(d1["backoff_seconds"], 60.0)
        self.assertFalse(d1["circuit_open"])

        d2 = eng_a.record_policy_denial("linux-node-b", sync_engine.SCOPE_OWNER_FULL, "sync_owner_full_not_allowed", now=t_base + 61.0)
        self.assertEqual(d2["backoff_seconds"], 300.0)
        self.assertFalse(d2["circuit_open"])

        d3 = eng_a.record_policy_denial("linux-node-b", sync_engine.SCOPE_OWNER_FULL, "sync_owner_full_not_allowed", now=t_base + 362.0)
        self.assertEqual(d3["backoff_seconds"], 900.0)
        self.assertTrue(d3["circuit_open"])
        self.assertTrue(eng_a.is_policy_blocked("linux-node-b", sync_engine.SCOPE_OWNER_FULL, now=t_base + 400.0))

        # Restore permission on B & trigger manual reset on A -> backoff clears and sync recovers!
        self.srv_b.node_federation.update_node_trust(
            "win-node-a",
            trust_tier="owner_self",
            allowed_kinds=list(node_federation.OWNER_SELF_DEFAULT_KINDS),
        )
        self.srv_b.sync_engine.record_local_op(
            "message",
            "msg-after-perm-fix",
            "insert",
            {"thread_id": "thr-perm-fixed", "body": "权限恢复后同步成功"},
        )
        # Manual trigger_sync(manual=True) resets policy backoff automatically.
        rec_res = eng_a.trigger_sync(peer_node_id="linux-node-b", pull=True, manual=True)
        self.assertTrue(rec_res["ok"], rec_res)
        self.assertIsNone(eng_a.get_policy_backoff("linux-node-b", sync_engine.SCOPE_OWNER_FULL))
        self.assertIsNotNone(eng_a.get_entity_state("message", "msg-after-perm-fix"))

    def test_pull_legacy_thread_single_thread_paginated_idempotent_and_external_blocked(self):
        self._pair_nodes(trust_tier="owner_self")
        discussion_v36.setup(self.srv_a.store)
        discussion_v36.setup(self.srv_b.store)

        # Insert 2 legacy threads directly into B's central.sqlite (never written into sync_op_log!).
        with closing(self.srv_b.store._connect()) as conn, conn:
            conn.execute(
                "INSERT INTO threads(id, title, scope, actor, created_at, updated_at, max_agent_hops) "
                "VALUES (?, ?, 'demo', 'owner', ?, ?, 4)",
                ("thr-legacy-linux-001", "Linux 旧帖：Atlas 架构复盘", "2026-02-01T10:00:00Z", "2026-02-01T10:10:00Z"),
            )
            conn.execute(
                "INSERT INTO threads(id, title, scope, actor, created_at, updated_at) "
                "VALUES (?, ?, 'demo', 'owner', ?, ?)",
                ("thr-legacy-linux-002", "Linux 另一旧帖（不应被回灌）", "2026-02-02T10:00:00Z", "2026-02-02T10:10:00Z"),
            )
            for idx in range(5):
                conn.execute(
                    "INSERT INTO messages(id, thread_id, actor, kind, text, at, details, actor_node_id, turn_chain_id, hop_count) "
                    "VALUES (?, ?, ?, 'chat', ?, ?, '{}', ?, '', 0)",
                    (
                        f"msg-leg-1-{idx}",
                        "thr-legacy-linux-001",
                        "owner" if idx % 2 == 0 else "saber",
                        f"旧帖第 {idx + 1} 条讨论内容",
                        f"2026-02-01T10:0{idx}:00Z",
                        "linux-node-b",
                    ),
                )
            conn.execute(
                "INSERT INTO messages(id, thread_id, actor, kind, text, at, details, actor_node_id) "
                "VALUES ('msg-leg-2-0', 'thr-legacy-linux-002', 'owner', 'chat', '不应被拉取的消息', '2026-02-02T10:01:00Z', '{}', 'linux-node-b')"
            )
            conn.execute(
                "INSERT INTO thread_participants(thread_id, actor, node_id, invited_by, context_mode, joined_at) "
                "VALUES ('thr-legacy-linux-001', 'saber', 'linux-node-b', 'owner', 'summary_and_vault', '2026-02-01T10:00:00Z')"
            )
            conn.execute(
                "INSERT INTO thread_participants(thread_id, actor, node_id, invited_by, context_mode, joined_at) "
                "VALUES ('thr-legacy-linux-001', 'muse', 'linux-node-b', 'owner', 'full_thread', '2026-02-01T10:00:05Z')"
            )

        # Pull ONLY `thr-legacy-linux-001` onto Node A with small page size to exercise pagination!
        pull1 = sync_engine.pull_legacy_thread(
            self.srv_a.store,
            self.srv_a.node_transport,
            "linux-node-b",
            "thr-legacy-linux-001",
            max_messages_per_page=2,
        )
        self.assertTrue(pull1["ok"], pull1)
        self.assertTrue(pull1["thread_created"])
        self.assertEqual(pull1["messages_imported"], 5)
        self.assertEqual(pull1["participants_imported"], 2)
        self.assertGreaterEqual(pull1["pages_fetched"], 3)

        # Verify A's central.sqlite has ONLY `thr-legacy-linux-001` and NOT `thr-legacy-linux-002`!
        with closing(self.srv_a.store._connect()) as conn:
            t1 = conn.execute("SELECT id, title, max_agent_hops FROM threads WHERE id='thr-legacy-linux-001'").fetchone()
            t2 = conn.execute("SELECT id FROM threads WHERE id='thr-legacy-linux-002'").fetchone()
            msgs = conn.execute(
                "SELECT id, actor_node_id FROM messages WHERE thread_id='thr-legacy-linux-001' ORDER BY at ASC"
            ).fetchall()
            parts = conn.execute(
                "SELECT actor, node_id FROM thread_participants WHERE thread_id='thr-legacy-linux-001' ORDER BY actor ASC"
            ).fetchall()
        self.assertIsNotNone(t1)
        self.assertEqual(t1["title"], "Linux 旧帖：Atlas 架构复盘")
        self.assertEqual(int(t1["max_agent_hops"]), 4)
        self.assertIsNone(t2)
        self.assertEqual(len(msgs), 5)
        self.assertTrue(all(m["actor_node_id"] == "linux-node-b" for m in msgs))
        self.assertEqual([(p["actor"], p["node_id"]) for p in parts], [("muse", "linux-node-b"), ("saber", "linux-node-b")])

        # Second pull of the same legacy thread is strictly idempotent!
        pull2 = sync_engine.pull_legacy_thread(
            self.srv_a.store,
            self.srv_a.node_transport,
            "linux-node-b",
            "thr-legacy-linux-001",
            max_messages_per_page=2,
        )
        self.assertTrue(pull2["ok"])
        self.assertEqual(pull2["messages_imported"], 0)
        self.assertEqual(pull2["messages_duplicate"], 5)
        self.assertEqual(pull2["participants_imported"], 0)

        # Missing thread returns 404 Fault cleanly.
        with self.assertRaises(Fault) as nf_ctx:
            sync_engine.pull_legacy_thread(
                self.srv_a.store,
                self.srv_a.node_transport,
                "linux-node-b",
                "thr-legacy-does-not-exist",
            )
        self.assertEqual(nf_ctx.exception.status, 404)

        # Downgrading A to external_peer on B MUST block pull_legacy_thread with 403 + policy audit!
        self.srv_b.node_federation.update_node_trust("win-node-a", trust_tier="external_peer")
        with self.assertRaises(Fault) as ext_ctx:
            sync_engine.pull_legacy_thread(
                self.srv_a.store,
                self.srv_a.node_transport,
                "linux-node-b",
                "thr-legacy-linux-002",
            )
        self.assertEqual(ext_ctx.exception.status, 403)
        audits = self.srv_b.node_federation.list_policy_audit(node_id="win-node-a")
        self.assertTrue(any(a["msg_type"] == "sync_pull" and a["decision"] == "rejected" for a in audits))


if __name__ == "__main__":
    unittest.main()
