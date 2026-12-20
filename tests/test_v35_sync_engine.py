"""Comprehensive unit & dual-node E2EE integration tests for Avalon Sync v1 (`desk/sync_engine.py`)."""
from __future__ import annotations

import base64
import json
from pathlib import Path
import shutil
import tempfile
import threading
import time
import unittest
from urllib import error as urlerror, request as urlrequest
from contextlib import closing
import zlib

from desk import admin, e2ee, node_federation, peer_transport, server, sync_engine
from desk.store import Fault


def _cleanup_dir(path: Path) -> None:
    for _ in range(10):
        try:
            shutil.rmtree(path)
            return
        except OSError:
            time.sleep(0.06)
    shutil.rmtree(path, ignore_errors=True)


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
            return exc.code, json.loads(raw) if raw else {}
        except ValueError:
            return exc.code, {"raw": raw}


def _start_node(
    state_dir: Path,
    *,
    node_id: str,
    display_name: str,
    form_id: str = "knight",
) -> tuple[server.Relay, threading.Thread, str, str]:
    admin.init(state_dir, seed_demo=True)
    owner_tok = (state_dir / "tokens" / "owner").read_text(encoding="utf-8").strip()
    relay_srv = server.Relay(
        ("127.0.0.1", 0),
        state_dir,
        enable_peer_runtime=True,
        peer_port=0,
        enable_udp_discovery=False,
    )
    relay_srv.allow_loopback_peers = True
    relay_srv.node_id = node_id
    relay_srv.node_name = display_name
    relay_srv.saber_form = form_id
    peer_port = relay_srv.peer_server.server_port if relay_srv.peer_server is not None else 0
    if peer_port > 0:
        relay_srv.candidate_endpoints_override = [
            {
                "kind": "lan",
                "host": "127.0.0.1",
                "port": peer_port,
                "url": f"http://127.0.0.1:{peer_port}",
            }
        ]
    if relay_srv.node_transport is not None:
        relay_srv.node_transport.lan_timeout = 1.0
        relay_srv.node_transport.tailscale_timeout = 1.0
        relay_srv.node_transport.heartbeat_interval = 60.0
    relay_srv.sync_engine = sync_engine.SyncEngine(
        state_dir,
        federation_store=relay_srv.node_federation,
        peer_transport=relay_srv.node_transport,
        local_node_id=node_id,
        event_bus=relay_srv.event_bus,
    )
    th = threading.Thread(target=relay_srv.serve_forever, daemon=True)
    th.start()
    return relay_srv, th, f"http://127.0.0.1:{relay_srv.server_port}", owner_tok


class SyncHlcCompressionAndRulesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="v35-sync-unit-"))

    def tearDown(self):
        _cleanup_dir(self.tmp)

    def test_hlc_monotonic_persistence_and_60s_future_drift_guard(self):
        fake_now = [1_765_535_400_000]
        eng = sync_engine.SyncEngine(
            self.tmp / "node-a",
            local_node_id="node-a",
            wall_ms_fn=lambda: fake_now[0],
        )
        op1 = eng.record_local_op("core_block", "active_focus", "upsert", {"content": "v1"})
        # Simulate system wall-clock rollback of 10 seconds -> HLC MUST remain strictly monotonic!
        fake_now[0] -= 10_000
        op2 = eng.record_local_op("core_block", "active_focus", "upsert", {"content": "v2"})
        self.assertGreater(op2["hlc"], op1["hlc"])

        # Reload SyncEngine from sync.sqlite -> clock state persists across restarts.
        eng_reloaded = sync_engine.SyncEngine(
            self.tmp / "node-a",
            local_node_id="node-a",
            wall_ms_fn=lambda: fake_now[0],
        )
        op3 = eng_reloaded.record_local_op("core_block", "active_focus", "upsert", {"content": "v3"})
        self.assertGreater(op3["hlc"], op2["hlc"])

        # Inbound HLC 120 seconds in the future MUST be rejected (>60s clock skew guard).
        poisoned_hlc = sync_engine.format_hlc(fake_now[0] + 120_000, 0, "evil-clock")
        before_hlc = eng_reloaded.clock.current_hlc()
        res = eng_reloaded.handle_inbound_envelope(
            {
                "type": "sync_push",
                "sync_proto": 1,
                "batch_id": "batch-skew-1",
                "sync_domain": "saber_core",
                "room_id": "",
                "from_seq": 1,
                "to_seq": 1,
                "encoding": "json",
                "ops": [
                    {
                        "op_id": "op-skew-1",
                        "hlc": poisoned_hlc,
                        "origin_node_id": "evil-clock",
                        "entity_type": "core_block",
                        "entity_id": "active_focus",
                        "op_kind": "upsert",
                        "parent_hlc": "",
                        "payload": {"content": "hijack"},
                    }
                ],
            },
            peer_node_id="evil-clock",
            trust_tier="owner_self",
        )
        self.assertFalse(res["ok"])
        self.assertEqual(res["error_code"], "clock_skew_exceeded")
        self.assertEqual(res["reply_envelope"]["error_code"], "clock_skew_exceeded")
        self.assertEqual(len(res["rejected_ops"]), 1)
        self.assertEqual(res["rejected_ops"][0]["reason"], "clock_skew_exceeded")
        # Local clock MUST NOT be poisoned by the future timestamp!
        self.assertEqual(eng_reloaded.clock.current_hlc(), before_hlc)
        self.assertEqual(eng_reloaded.get_entity_state("core_block", "active_focus")["payload"]["content"], "v3")

    def test_node_identity_strictly_excluded_locally_and_inbound(self):
        eng = sync_engine.SyncEngine(self.tmp / "node-id-test", local_node_id="node-knight")
        with self.assertRaises(Fault) as ctx:
            eng.record_local_op("core_block", "node_identity", "upsert", {"content": "should-never-sync"})
        self.assertEqual(ctx.exception.status, 400)

        # Inbound attempt to overwrite node_identity is also rejected.
        hlc = sync_engine.format_hlc(int(time.time() * 1000), 1, "peer-x")
        res = eng.handle_inbound_envelope(
            {
                "type": "sync_push",
                "sync_proto": 1,
                "batch_id": "batch-nid-1",
                "sync_domain": "saber_core",
                "room_id": "",
                "from_seq": 1,
                "to_seq": 1,
                "encoding": "json",
                "ops": [
                    {
                        "op_id": "op-nid-1",
                        "hlc": hlc,
                        "origin_node_id": "peer-x",
                        "entity_type": "core_block",
                        "entity_id": "node_identity",
                        "op_kind": "upsert",
                        "payload": {"content": "spoofed-identity"},
                    }
                ],
            },
            peer_node_id="peer-x",
            trust_tier="owner_self",
        )
        self.assertFalse(res["ok"])
        self.assertEqual(res["rejected_ops"][0]["reason"], "node_identity_excluded")
        self.assertIsNone(eng.get_entity_state("core_block", "node_identity"))

    def test_zlib_compression_enforces_96kib_cap_and_blocks_zip_bomb(self):
        # Build ~180 KiB of diverse ops so batching must compress and split cleanly <= 96 KiB.
        ops = []
        base_ms = int(time.time() * 1000)
        for i in range(60):
            # Mix distinct entropy so compressed payload still splits across batches
            text = f"msg-{i}-" + ("阿瓦隆本地优先同步测试条目" * 30) + f"-{i * 7919:08x}"
            ops.append({
                "local_seq": i + 1,
                "op_id": f"op-batch-{i:04d}",
                "hlc": sync_engine.format_hlc(base_ms + i, 0, "node-a"),
                "origin_node_id": "node-a",
                "sync_domain": "owner_thread",
                "room_id": "",
                "entity_type": "message",
                "entity_id": f"m-{i:04d}",
                "op_kind": "insert",
                "parent_hlc": "",
                "payload": {"thread_id": "t-1", "body": text},
                "payload_sha256": "0" * 64,
            })

        env, count = sync_engine.pack_sync_push_envelope(
            batch_id="batch-zlib-1",
            sync_domain="owner_thread",
            room_id="",
            ops=ops,
            max_bytes=sync_engine.MAX_SYNC_BATCH_BYTES,
        )
        self.assertEqual(env["encoding"], "zlib+base64")
        self.assertGreater(count, 0)
        wire_bytes = len(json.dumps(env, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        self.assertLessEqual(wire_bytes, sync_engine.MAX_SYNC_BATCH_BYTES)
        decoded = sync_engine.unpack_sync_push_ops(env)
        self.assertEqual(len(decoded), count)
        self.assertEqual(decoded[0]["op_id"], "op-batch-0000")

        # Zip bomb (>512 KiB decompressed) must be rejected cleanly.
        bomb_raw = b"A" * (sync_engine.MAX_DECOMPRESSED_BATCH_BYTES + 4096)
        bomb_blob = base64.b64encode(zlib.compress(bomb_raw, level=9)).decode("ascii")
        with self.assertRaises(sync_engine.SyncError):
            sync_engine.unpack_sync_push_ops({
                "type": "sync_push",
                "encoding": "zlib+base64",
                "ops_blob": bomb_blob,
            })

    def test_lww_conflict_detection_preservation_and_resolution(self):
        t_ms = [1_765_535_500_000]
        eng_a = sync_engine.SyncEngine(self.tmp / "conf-a", local_node_id="node-a", wall_ms_fn=lambda: t_ms[0])
        eng_b = sync_engine.SyncEngine(self.tmp / "conf-b", local_node_id="node-b", wall_ms_fn=lambda: t_ms[0] + 50)

        # Both nodes independently edit active_focus offline (no common parent_hlc -> true conflict!).
        op_a = eng_a.record_local_op("core_block", "active_focus", "upsert", {"content": "Node A 焦点：本地同步"})
        op_b = eng_b.record_local_op("core_block", "active_focus", "upsert", {"content": "Node B 焦点：网络诊断"})
        self.assertGreater(op_b["hlc"], op_a["hlc"])

        # Deliver B's op to A -> B wins by HLC, A's overwritten version preserved in sync_conflicts!
        res = eng_a.handle_inbound_envelope(
            {
                "type": "sync_push",
                "sync_proto": 1,
                "batch_id": "batch-conf-1",
                "sync_domain": "saber_core",
                "room_id": "",
                "from_seq": 1,
                "to_seq": 1,
                "encoding": "json",
                "ops": [
                    {
                        "op_id": op_b["op_id"],
                        "hlc": op_b["hlc"],
                        "origin_node_id": "node-b",
                        "entity_type": "core_block",
                        "entity_id": "active_focus",
                        "op_kind": "upsert",
                        "parent_hlc": "",
                        "payload": {"content": "Node B 焦点：网络诊断"},
                        "payload_sha256": op_b["payload_sha256"],
                    }
                ],
            },
            peer_node_id="node-b",
            trust_tier="owner_self",
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["conflict_count"], 1)
        self.assertEqual(eng_a.get_status()["conflict_count"], 1)
        self.assertEqual(eng_a.get_entity_state("core_block", "active_focus")["payload"]["content"], "Node B 焦点：网络诊断")

        conflicts = eng_a.list_conflicts()
        self.assertEqual(len(conflicts), 1)
        cid = conflicts[0]["conflict_id"]
        self.assertEqual(conflicts[0]["status"], "open")
        self.assertEqual(conflicts[0]["peer_node_id"], "node-b")
        self.assertEqual(conflicts[0]["local_hlc"], op_a["hlc"])
        self.assertEqual(conflicts[0]["remote_hlc"], op_b["hlc"])
        self.assertEqual(conflicts[0]["winner_node_id"], "node-b")
        self.assertEqual(conflicts[0]["loser_node_id"], "node-a")
        self.assertEqual(conflicts[0]["loser_snapshot"]["content"], "Node A 焦点：本地同步")

        # Malformed or negative/bool to_seq in inbound sync_push must be safely clamped to 0 without raising.
        for bad_to_seq in ("not-a-number", -9, True, {"bad": 1}):
            bad_seq_res = eng_a.handle_inbound_envelope(
                {
                    "type": "sync_push",
                    "sync_proto": 1,
                    "batch_id": f"batch-badseq-{type(bad_to_seq).__name__}",
                    "sync_domain": "saber_core",
                    "room_id": "",
                    "from_seq": 1,
                    "to_seq": bad_to_seq,
                    "encoding": "json",
                    "ops": [],
                },
                peer_node_id="node-b",
                trust_tier="owner_self",
            )
            self.assertTrue(bad_seq_res["ok"])
            self.assertEqual(bad_seq_res["reply_envelope"]["acked_seq"], 0)

        # Resolve conflict by keeping local version -> emits higher-HLC op and clears open conflict count.
        resolved = eng_a.resolve_conflict(cid, resolution="keep_local")
        self.assertTrue(resolved["ok"])
        self.assertEqual(resolved["status"], "resolved_keep_local")
        self.assertEqual(eng_a.get_status()["conflict_count"], 0)
        self.assertEqual(eng_a.get_entity_state("core_block", "active_focus")["payload"]["content"], "Node A 焦点：本地同步")
        self.assertGreater(resolved["emitted_op"]["hlc"], op_b["hlc"])

        # Re-applying the same resolution is idempotent and does not emit duplicate ops.
        resolved_again = eng_a.resolve_conflict(cid, resolution="keep_local")
        self.assertTrue(resolved_again["ok"])
        self.assertTrue(resolved_again.get("idempotent"))
        self.assertIsNone(resolved_again["emitted_op"])

    def test_external_peer_hard_rejection_acl_and_private_material_redaction(self):
        fed = node_federation.NodeFederationStore(self.tmp / "central.sqlite", state_dir=self.tmp)
        fed.upsert_node(
            node_id="ext-partner",
            form_id="traveler",
            display_name="External Partner",
            trust_tier="external_peer",
            allowed_kinds=["ping", "heartbeat", "sync_shared_room"],
        )

        # Hard ceiling in node_federation: external_peer MUST NEVER be granted sync_owner_full!
        with self.assertRaises(Fault) as ceiling_err:
            node_federation.normalize_allowed_kinds(["ping", "sync_owner_full"], trust_tier="external_peer")
        self.assertEqual(ceiling_err.exception.status, 403)
        self.assertEqual(
            node_federation.effective_allowed_kinds("external_peer", ["ping", "sync_owner_full", "sync_shared_room"]),
            ["ping", "sync_shared_room"],
        )

        eng = sync_engine.SyncEngine(self.tmp, federation_store=fed, local_node_id="hub-owner")
        hlc = sync_engine.format_hlc(int(time.time() * 1000), 1, "ext-partner")

        # 1. external_peer attempting to push or pull saber_core / saber_memory / owner_thread -> HARD REJECT!
        for forbidden_domain in ("saber_core", "saber_memory", "owner_thread"):
            rej_push = eng.handle_inbound_envelope(
                {
                    "type": "sync_push",
                    "batch_id": f"b-{forbidden_domain}",
                    "sync_domain": forbidden_domain,
                    "room_id": "",
                    "from_seq": 1,
                    "to_seq": 1,
                    "encoding": "json",
                    "ops": [],
                },
                peer_node_id="ext-partner",
                trust_tier="external_peer",
            )
            self.assertFalse(rej_push["ok"])
            self.assertTrue(rej_push.get("policy_denied"))
            self.assertEqual(rej_push["error_code"], "external_peer_owner_full_denied")

            rej_pull = eng.handle_inbound_envelope(
                {
                    "type": "sync_pull",
                    "req_id": f"p-{forbidden_domain}",
                    "sync_domain": forbidden_domain,
                    "room_id": "",
                    "after_seq": 0,
                },
                peer_node_id="ext-partner",
                trust_tier="external_peer",
            )
            self.assertFalse(rej_pull["ok"])
            self.assertTrue(rej_pull.get("policy_denied"))

        # Even triggering owner_full sync toward external_peer raises 403.
        with self.assertRaises(Fault) as trig_err:
            eng.trigger_sync(peer_node_id="ext-partner", scope="owner_full")
        self.assertEqual(trig_err.exception.status, 403)

        # 2. external_peer without sync_room_acl entry is denied shared_room.
        no_acl = eng.handle_inbound_envelope(
            {
                "type": "sync_pull",
                "req_id": "p-room-1",
                "sync_domain": "shared_room",
                "room_id": "room-alpha",
                "after_seq": 0,
            },
            peer_node_id="ext-partner",
            trust_tier="external_peer",
        )
        self.assertFalse(no_acl["ok"])
        self.assertEqual(no_acl["error_code"], "room_acl_denied")

        # 3. Grant read_only ACL on room-alpha -> pull allowed, push rejected; PRIVATE_MATERIAL redacted!
        eng.grant_room_acl("ext-partner", "room-alpha", access_mode="read_only")
        fake_bearer = "Bearer " + "tok_" + "a1b2c3d4e5f6"
        fake_path = "/home/" + "alice" + "/secret.env"
        eng.record_local_op(
            "roundtable_turn",
            "turn-1",
            "insert",
            {
                "text": f"请检查接口，凭据 {fake_bearer} 路径 {fake_path}",
                "api_key": "should-be-stripped",
                "author": "owner",
            },
            scope="shared_room",
            room_id="room-alpha",
        )
        push_ro = eng.handle_inbound_envelope(
            {
                "type": "sync_push",
                "batch_id": "b-ro-1",
                "sync_domain": "shared_room",
                "room_id": "room-alpha",
                "from_seq": 1,
                "to_seq": 1,
                "encoding": "json",
                "ops": [
                    {
                        "op_id": "op-ro-1",
                        "hlc": hlc,
                        "origin_node_id": "ext-partner",
                        "entity_type": "roundtable_turn",
                        "entity_id": "turn-ext",
                        "op_kind": "insert",
                        "payload": {"text": "try write"},
                    }
                ],
            },
            peer_node_id="ext-partner",
            trust_tier="external_peer",
        )
        self.assertFalse(push_ro["ok"])
        self.assertEqual(push_ro["error_code"], "room_acl_read_only")

        pull_ok = eng.handle_inbound_envelope(
            {
                "type": "sync_pull",
                "req_id": "p-room-ok",
                "sync_domain": "shared_room",
                "room_id": "room-alpha",
                "after_seq": 0,
            },
            peer_node_id="ext-partner",
            trust_tier="external_peer",
        )
        self.assertTrue(pull_ok["ok"])
        self.assertEqual(pull_ok["ops_returned"], 1)
        self.assertEqual(pull_ok["redacted_ops"], 1)
        returned_ops = sync_engine.unpack_sync_push_ops(pull_ok["reply_envelope"])
        returned_payload = returned_ops[0]["payload"]
        self.assertNotIn("api_key", returned_payload)
        self.assertNotIn(fake_bearer, returned_payload["text"])
        self.assertNotIn(fake_path, returned_payload["text"])
        self.assertIn("[REDACTED]", returned_payload["text"])

        # 4. Revoking peer in federation store automatically revokes sync_room_acl too!
        fed.revoke_node("ext-partner")
        self.assertEqual(eng.list_room_acl("ext-partner", active_only=True), [])


class DualLiveNodeE2EESyncIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="v35-sync-e2e-"))
        self.srv_a, self.th_a, self.url_a, self.tok_a = _start_node(
            self.tmp / "node-a",
            node_id="win-knight-a",
            display_name="主节点 A",
            form_id="knight",
        )
        self.srv_b, self.th_b, self.url_b, self.tok_b = _start_node(
            self.tmp / "node-b",
            node_id="linux-scholar-b",
            display_name="副节点 B",
            form_id="scholar",
        )

    def tearDown(self):
        for srv in (self.srv_a, self.srv_b):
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

    def test_bidirectional_e2ee_sync_idempotency_and_offline_retry_with_fresh_seq(self):
        self._pair_nodes(trust_tier="owner_self")
        eng_a: sync_engine.SyncEngine = self.srv_a.sync_engine
        eng_b: sync_engine.SyncEngine = self.srv_b.sync_engine

        # Node A records Saber core memory, long-term memory, and a thread/message locally.
        op_core = eng_a.record_local_op(
            "core_block",
            "owner_profile",
            "upsert",
            {"content": "偏好：中文精炼输出，测试驱动。"},
        )
        eng_a.record_local_op(
            "memory",
            "mem_001",
            "insert",
            {"summary": "Avalon v3.5 启用 Local-First 增量同步", "category": "architecture"},
        )
        eng_a.record_local_op(
            "message",
            "msg_a_1",
            "insert",
            {"thread_id": "thr-01", "body": "来自节点 A 的同步消息"},
        )

        # Node B records its own long-term memory locally.
        eng_b.record_local_op(
            "memory",
            "mem_002",
            "insert",
            {"summary": "节点 B 完成了 SQLite 并发加固", "category": "engineering"},
        )

        # Trigger sync from A -> pushes any remaining ops from A over E2EE AND pulls B's mem_002!
        # Note: background sync loop may already have pushed 1+ ops immediately after record_local_op.
        sync_res = eng_a.trigger_sync(peer_node_id="linux-scholar-b", pull=True)
        self.assertTrue(sync_res["ok"])
        st_after = eng_a.get_status()
        peer_b_after = next((p for p in st_after["peers"] if p["node_id"] == "linux-scholar-b"), None)
        self.assertIsNotNone(peer_b_after)
        self.assertGreaterEqual(max(sync_res["ops_sent"], int(peer_b_after.get("cursor_seq") or 0)), 3)
        time.sleep(0.15)

        # Verify Node B received all 3 ops from A.
        b_core = eng_b.get_entity_state("core_block", "owner_profile")
        self.assertIsNotNone(b_core)
        self.assertEqual(b_core["payload"]["content"], "偏好：中文精炼输出，测试驱动。")
        self.assertIsNotNone(eng_b.get_entity_state("memory", "mem_001"))
        self.assertIsNotNone(eng_b.get_entity_state("message", "msg_a_1"))

        # Verify Node A pulled mem_002 from B!
        a_mem2 = eng_a.get_entity_state("memory", "mem_002")
        self.assertIsNotNone(a_mem2)
        self.assertEqual(a_mem2["payload"]["summary"], "节点 B 完成了 SQLite 并发加固")
        st_a = eng_a.get_status()
        peer_b_st = next((p for p in st_a["peers"] if p["node_id"] == "linux-scholar-b"), None)
        self.assertIsNotNone(peer_b_st)
        self.assertEqual(peer_b_st["display_name"], "副节点 B")

        # Duplicate replay of an already-applied op_id is strictly idempotent (duplicate_count=1).
        dup = eng_b.handle_inbound_envelope(
            {
                "type": "sync_push",
                "batch_id": "batch-dup-1",
                "sync_domain": "saber_core",
                "room_id": "",
                "from_seq": 1,
                "to_seq": 1,
                "encoding": "json",
                "ops": [
                    {
                        "op_id": op_core["op_id"],
                        "hlc": op_core["hlc"],
                        "origin_node_id": "win-knight-a",
                        "entity_type": "core_block",
                        "entity_id": "owner_profile",
                        "op_kind": "upsert",
                        "payload": {"content": "偏好：中文精炼输出，测试驱动。"},
                        "payload_sha256": op_core["payload_sha256"],
                    }
                ],
            },
            peer_node_id="win-knight-a",
            trust_tier="owner_self",
        )
        self.assertEqual(dup["applied_count"], 0)
        self.assertEqual(dup["duplicate_count"], 1)

        # Offline queue & catch-up retry: point A to an unreachable port temporarily -> queued/failed_retry.
        real_b_eps = self.srv_a.node_federation.get_node("linux-scholar-b").candidate_endpoints
        self.srv_a.node_federation.update_node_transport(
            "linux-scholar-b",
            node_federation.TRANSPORT_LAN_DIRECT,
            candidate_endpoints=[{"kind": "lan", "host": "127.0.0.1", "port": 1, "url": "http://127.0.0.1:1"}],
        )
        peer_transport.delete_last_good_endpoint(self.srv_a.state, "linux-scholar-b")
        self.srv_a.node_transport.forget_peer("linux-scholar-b")

        eng_a.record_local_op(
            "message",
            "msg_offline_1",
            "insert",
            {"thread_id": "thr-01", "body": "断网期间离线写入，恢复后补发"},
        )
        fail_res = eng_a.trigger_sync(peer_node_id="linux-scholar-b", pull=False)
        self.assertTrue(fail_res["peers"]["linux-scholar-b"]["errors"])
        self.assertGreater(eng_a.get_status()["pending_outbox"], 0)
        self.assertIsNone(eng_b.get_entity_state("message", "msg_offline_1"))

        # Restore Node B reachability -> retry re-encrypts with fresh monotonic tx_seq and catches up cleanly!
        self.srv_a.node_federation.update_node_transport(
            "linux-scholar-b",
            node_federation.TRANSPORT_LAN_DIRECT,
            candidate_endpoints=real_b_eps,
        )
        self.srv_a.node_transport.health_tracker.reset_cooldowns("linux-scholar-b")
        retry_res = eng_a.trigger_sync(peer_node_id="linux-scholar-b", pull=False)
        self.assertEqual(retry_res["peers"]["linux-scholar-b"]["errors"], [])
        self.assertGreaterEqual(retry_res["ops_sent"], 1)
        b_off = eng_b.get_entity_state("message", "msg_offline_1")
        self.assertIsNotNone(b_off)
        self.assertEqual(b_off["payload"]["body"], "断网期间离线写入，恢复后补发")
        self.assertEqual(eng_a.get_status()["pending_outbox"], 0)

    def test_live_e2ee_external_peer_owner_full_push_rejected_and_audited(self):
        self._pair_nodes(trust_tier="external_peer")
        # Node A (external_peer on B) sends an E2EE sync_push targeting saber_core -> B must reject & audit!
        hlc = sync_engine.format_hlc(int(time.time() * 1000), 1, "win-knight-a")
        self.srv_a.node_transport.send_envelope(
            "linux-scholar-b",
            {
                "type": "sync_push",
                "sync_proto": 1,
                "batch_id": "batch-evil-1",
                "sync_domain": "saber_core",
                "room_id": "",
                "from_seq": 1,
                "to_seq": 1,
                "encoding": "json",
                "ops": [
                    {
                        "op_id": "op-evil-1",
                        "hlc": hlc,
                        "origin_node_id": "win-knight-a",
                        "entity_type": "core_block",
                        "entity_id": "active_focus",
                        "op_kind": "upsert",
                        "payload": {"content": "unauthorized-overwrite"},
                    }
                ],
            },
        )
        self.assertIsNone(self.srv_b.sync_engine.get_entity_state("core_block", "active_focus"))
        audits = self.srv_b.node_federation.list_policy_audit(node_id="win-knight-a")
        self.assertTrue(
            any(a["msg_type"] == "sync_push" and a["decision"] == "rejected" for a in audits),
            f"Expected rejected sync_push audit entry, got {audits}",
        )


if __name__ == "__main__":
    unittest.main()
