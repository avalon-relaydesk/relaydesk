"""Avalon v3.5.0-rc2 Track 1 (r2-sync-fed) Comprehensive Verification Suite.

Covers:
1. NEW-P0-01: Sync composite PK `(sync_domain, room_id, entity_type, entity_id)`,
   smooth migration from legacy `sync.sqlite`, cross-domain overwrite/tombstone &
   conflict-leakage prevention, and hard exclusion of `node_identity` & `charter_notes`.
2. NEW-P0-02: Origin spoofing rejection (`origin_node_id == local_node_id` &
   `external_peer` spoofing), batch op limit (<= 200 in json & zlib+base64),
   cursor/acked_seq anti-poisoning, `_get_active_room_acl` `room_type` isolation,
   and real `local_node_id` extraction (eliminating `"node-.relay"`).
3. Local-First real writeback & auto-sync: `store.apply_synced_thread/message`,
   `saber_apply_callback` + lazy `memory_sync_bridge` fallback, `op_kind="supersede"`,
   `sync.applied` event bus notifications, background outbox backoff -> `dead_letter`,
   and heartbeat `sync_digests` -> automatic async `sync_pull`.
4. `node_federation` monolith split (`federation_policy`, `federation_cards`,
   `federation_endpoints`) with 100% backward-compatible re-exports + >=1,200L reduction,
   NEW-P0-04 cross-node cycle/hop-limit/least-privilege & `X-Avalon-*` Saber headers,
   unified Signed AgentCard exchange & `auto` skill routing, idle health score fix,
   and SEC-P0-02 `/peer/pair/join` anti-enumeration.
5. Diagnostics accurate Windows firewall detection (Registry & >256 KiB rules,
   `LocalPort`/`Program`/`Profile` matching, `LocalSubnet` guidance), DNS SSRF defense,
   `EdgeClient` MCP `resources/*` & `prompts/*`, `EdgeRelayServer` bounded post-TLS
   timeout & 3.5.1 version, and `probes.publication_check` `/32` CIDR detection.
"""
from __future__ import annotations

import base64
from contextlib import closing
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import shutil
import sqlite3
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock
import zlib

from desk import (
    e2ee,
    edge_client,
    edge_relay,
    federation_cards,
    federation_endpoints,
    federation_policy,
    net_diagnostics,
    node_federation,
    peer_transport,
    sync_engine,
)
from desk.event_bus import EventBus
from desk.sqlite_compat import configure_connection
from desk.store import Fault, Store
from probes import publication_check


def _cleanup_dir(path: Path) -> None:
    for _ in range(5):
        try:
            shutil.rmtree(path, ignore_errors=False)
            return
        except OSError:
            time.sleep(0.05)
    shutil.rmtree(path, ignore_errors=True)


def _hlc(wall_ms: int, logical: int, node_id: str) -> str:
    return sync_engine.format_hlc(wall_ms, logical, node_id)


class _DummyTransport:
    def __init__(self, *, server: object | None = None, fail_send: bool = False) -> None:
        self.server = server
        self.fail_send = fail_send
        self.sent: list[tuple[str, dict]] = []

    def send_envelope(self, target_node_id: str, payload: dict, **kwargs) -> dict:
        self.sent.append((target_node_id, dict(payload)))
        if self.fail_send:
            raise RuntimeError("simulated transport failure")
        return {"ok": True, "active_transport": "lan_direct"}


class TestNewP001SyncDomainIsolationAndMigration(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="v35-r2-p001-"))

    def tearDown(self) -> None:
        _cleanup_dir(self.tmp)

    def test_legacy_sync_sqlite_migrates_pk_op_kind_and_node_relay_id(self) -> None:
        db_path = self.tmp / "sync.sqlite"
        with closing(sqlite3.connect(str(db_path))) as conn:
            configure_connection(conn, db_path)
            conn.executescript(
                """
                CREATE TABLE sync_local_clock (
                    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                    node_id TEXT NOT NULL,
                    physical_ms INTEGER NOT NULL DEFAULT 0,
                    logical INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE sync_op_log (
                    local_seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    op_id TEXT NOT NULL UNIQUE,
                    hlc TEXT NOT NULL,
                    origin_node_id TEXT NOT NULL,
                    sync_domain TEXT NOT NULL,
                    room_id TEXT NOT NULL DEFAULT '',
                    entity_type TEXT NOT NULL,
                    entity_id TEXT NOT NULL,
                    op_kind TEXT NOT NULL CHECK (op_kind IN ('upsert','patch','tombstone')),
                    parent_hlc TEXT NOT NULL DEFAULT '',
                    payload_json TEXT NOT NULL,
                    payload_sha256 TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE sync_entity_versions (
                    entity_type TEXT NOT NULL,
                    entity_id TEXT NOT NULL,
                    field_name TEXT NOT NULL DEFAULT '*',
                    sync_domain TEXT NOT NULL,
                    room_id TEXT NOT NULL DEFAULT '',
                    current_hlc TEXT NOT NULL,
                    origin_node_id TEXT NOT NULL,
                    last_op_id TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    payload_sha256 TEXT NOT NULL DEFAULT '',
                    deleted INTEGER NOT NULL DEFAULT 0,
                    deleted_at TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (entity_type, entity_id, field_name)
                );
                INSERT INTO sync_local_clock(singleton, node_id, physical_ms, logical, updated_at)
                VALUES (1, 'node-.relay', 1000, 0, '2026-01-01T00:00:00Z');
                INSERT INTO sync_entity_versions(
                    entity_type, entity_id, field_name, sync_domain, room_id,
                    current_hlc, origin_node_id, last_op_id, payload_json, payload_sha256, deleted, deleted_at, updated_at
                ) VALUES (
                    'thread', 'thr-legacy', '*', 'owner_thread', '',
                    '0000000001000-0000-node-legacy', 'node-legacy', 'op-legacy-1', '{"id":"thr-legacy"}', '', 0, '', '2026-01-01T00:00:00Z'
                );
                """
            )
            conn.commit()

        eng = sync_engine.SyncEngine(self.tmp, local_node_id="node-win-real")
        self.assertEqual(eng.local_node_id, "node-win-real")

        # Verify composite PK (sync_domain, room_id, entity_type, entity_id)
        with closing(sqlite3.connect(str(db_path))) as conn:
            cols = conn.execute("PRAGMA table_info(sync_entity_versions)").fetchall()
            pk_cols = [row[1] for row in sorted((r for r in cols if r[5] > 0), key=lambda r: r[5])]
            self.assertEqual(pk_cols, ["sync_domain", "room_id", "entity_type", "entity_id"])
            clk = conn.execute("SELECT node_id FROM sync_local_clock WHERE singleton=1").fetchone()
            self.assertEqual(clk[0], "node-win-real")
            # Legacy row survived migration
            row = conn.execute(
                "SELECT last_op_id FROM sync_entity_versions WHERE sync_domain='owner_thread' AND entity_id='thr-legacy'"
            ).fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row[0], "op-legacy-1")

        # Verify unified op_kinds ('insert' & 'supersede') work cleanly after CHECK migration
        op_ins = eng.record_local_op(
            "saber_memory",
            "mem-1",
            "insert",
            {"id": "mem-1", "content": "fact 1"},
        )
        op_sup = eng.record_local_op(
            "saber_memory",
            "mem-1",
            "supersede",
            {"id": "mem-1", "content": "fact 2"},
        )
        self.assertIsNotNone(op_ins)
        self.assertIsNotNone(op_sup)
        self.assertEqual(op_sup["op_kind"], "supersede")

    def test_external_peer_cannot_overwrite_or_leak_owner_private_entity(self) -> None:
        eng = sync_engine.SyncEngine(self.tmp, local_node_id="node-owner-a")
        owner_op = eng.record_local_op(
            "thread",
            "thr-priv-1",
            "upsert",
            {"id": "thr-priv-1", "title": "PRIVATE_OWNER_SECRET_TITLE"},
        )
        self.assertIsNotNone(owner_op)

        # Grant external_peer write ACL ONLY to shared room 'room-shared-1' (roundtable)
        eng.grant_room_acl("peer-ext-1", "room-shared-1", room_type="roundtable", access_mode="read_write")
        now_ms = int(time.time() * 1000)

        # Attack 1: external_peer tries to push directly into owner_thread -> policy denied
        attack_direct = {
            "type": "sync_push",
            "batch_id": "atk-1",
            "sync_domain": "owner_thread",
            "room_id": "",
            "from_seq": 0,
            "to_seq": 1,
            "encoding": "json",
            "ops": [
                {
                    "op_id": "op-atk-1",
                    "local_seq": 1,
                    "sync_domain": "owner_thread",
                    "room_id": "",
                    "entity_type": "thread",
                    "entity_id": "thr-priv-1",
                    "op_kind": "tombstone",
                    "hlc": _hlc(now_ms + 5000, 0, "peer-ext-1"),
                    "origin_node_id": "peer-ext-1",
                    "payload": {"deleted": True},
                }
            ],
        }
        res1 = eng.handle_inbound_envelope(attack_direct, peer_node_id="peer-ext-1", trust_tier="external_peer")
        self.assertTrue(res1.get("policy_denied"))

        # Attack 2: external_peer sends op inside its authorized shared_room 'room-shared-1'
        # reusing entity_id 'thr-priv-1' to attempt cross-domain PK collision / tombstone / conflict leak!
        attack_shadow = {
            "type": "sync_push",
            "batch_id": "atk-2",
            "sync_domain": "shared_room",
            "room_id": "room-shared-1",
            "room_type": "roundtable",
            "from_seq": 0,
            "to_seq": 1,
            "encoding": "json",
            "ops": [
                {
                    "op_id": "op-atk-2",
                    "local_seq": 1,
                    "sync_domain": "shared_room",
                    "room_id": "room-shared-1",
                    "entity_type": "roundtable_message",
                    "entity_id": "thr-priv-1",
                    "op_kind": "tombstone",
                    "hlc": _hlc(now_ms + 5000, 0, "peer-ext-1"),
                    "origin_node_id": "peer-ext-1",
                    "payload": {"title": "POISON"},
                }
            ],
        }
        eng.handle_inbound_envelope(attack_shadow, peer_node_id="peer-ext-1", trust_tier="external_peer")

        # Attack 3: external_peer tries to push owner entity_type='thread' into shared_room
        attack_cross_type = {
            "type": "sync_push",
            "batch_id": "atk-3",
            "sync_domain": "shared_room",
            "room_id": "room-shared-1",
            "room_type": "roundtable",
            "from_seq": 0,
            "to_seq": 2,
            "encoding": "json",
            "ops": [
                {
                    "op_id": "op-atk-3",
                    "local_seq": 2,
                    "sync_domain": "shared_room",
                    "room_id": "room-shared-1",
                    "entity_type": "thread",
                    "entity_id": "thr-priv-1",
                    "op_kind": "tombstone",
                    "hlc": _hlc(now_ms + 6000, 0, "peer-ext-1"),
                    "origin_node_id": "peer-ext-1",
                    "payload": {"title": "POISON"},
                }
            ],
        }
        res3 = eng.handle_inbound_envelope(attack_cross_type, peer_node_id="peer-ext-1", trust_tier="external_peer")
        self.assertEqual(res3["applied_count"], 0)
        self.assertGreaterEqual(len(res3.get("rejected_ops") or []), 1)

        # Owner's private entity MUST remain untouched and NOT leaked into sync_conflicts!
        with closing(sqlite3.connect(str(self.tmp / "sync.sqlite"))) as conn:
            row = conn.execute(
                "SELECT deleted, payload_json FROM sync_entity_versions "
                "WHERE sync_domain='owner_thread' AND entity_id='thr-priv-1'"
            ).fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row[0], 0)
            self.assertIn("PRIVATE_OWNER_SECRET_TITLE", row[1])
            conflicts = conn.execute("SELECT * FROM sync_conflicts").fetchall()
            self.assertEqual(len(conflicts), 0)

    def test_charter_notes_and_node_identity_hard_excluded_local_and_inbound(self) -> None:
        eng = sync_engine.SyncEngine(self.tmp, local_node_id="node-a")
        for blk in ("node_identity", "charter_notes"):
            with self.assertRaises(Fault):
                eng.record_local_op(
                    "saber_core_block",
                    blk,
                    "upsert",
                    {"block_key": blk, "content": "secret"},
                )
        # Also excluded when entity_id differs but payload.block_key names charter_notes
        with self.assertRaises(Fault):
            eng.record_local_op(
                "saber_core_block",
                "custom-id",
                "upsert",
                {"block_key": "charter_notes", "content": "secret"},
            )
        # Inbound even from owner_self MUST reject both!
        now_ms = int(time.time() * 1000)
        push = {
            "type": "sync_push",
            "batch_id": "b-excl",
            "sync_domain": "saber_core",
            "room_id": "",
            "from_seq": 0,
            "to_seq": 2,
            "encoding": "json",
            "ops": [
                {
                    "op_id": "op-e1",
                    "local_seq": 1,
                    "sync_domain": "saber_core",
                    "room_id": "",
                    "entity_type": "saber_core_block",
                    "entity_id": "charter_notes",
                    "op_kind": "upsert",
                    "hlc": _hlc(now_ms, 0, "node-b"),
                    "origin_node_id": "node-b",
                    "payload": {"block_key": "charter_notes", "content": "hijack"},
                },
                {
                    "op_id": "op-e2",
                    "local_seq": 2,
                    "sync_domain": "saber_core",
                    "room_id": "",
                    "entity_type": "saber_core_block",
                    "entity_id": "node_identity",
                    "op_kind": "upsert",
                    "hlc": _hlc(now_ms, 1, "node-b"),
                    "origin_node_id": "node-b",
                    "payload": {"block_key": "node_identity", "content": "hijack"},
                },
            ],
        }
        res = eng.handle_inbound_envelope(push, peer_node_id="node-b", trust_tier="owner_self")
        self.assertEqual(res["applied_count"], 0)
        self.assertEqual(len(res.get("rejected_ops") or []), 2)


class TestNewP002SyncOriginSpoofingQuotasAndAcl(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="v35-r2-p002-"))

    def tearDown(self) -> None:
        _cleanup_dir(self.tmp)

    def test_spoofed_origin_node_id_rejected_on_owner_self_and_external_peer(self) -> None:
        eng = sync_engine.SyncEngine(self.tmp, local_node_id="node-local")
        eng.grant_room_acl("peer-ext", "rm-1", room_type="roundtable", access_mode="read_write")
        now_ms = int(time.time() * 1000)

        # Remote owner_self tries to spoof local_node_id to subvert conflict keep_local
        spoof_local = {
            "type": "sync_push",
            "batch_id": "b-spoof-1",
            "sync_domain": "owner_thread",
            "room_id": "",
            "from_seq": 0,
            "to_seq": 1,
            "encoding": "json",
            "ops": [
                {
                    "op_id": "op-sp-1",
                    "local_seq": 1,
                    "sync_domain": "owner_thread",
                    "room_id": "",
                    "entity_type": "thread",
                    "entity_id": "t-1",
                    "op_kind": "upsert",
                    "hlc": _hlc(now_ms, 0, "node-b"),
                    "origin_node_id": "node-local",
                    "payload": {"id": "t-1", "title": "spoofed"},
                }
            ],
        }
        res1 = eng.handle_inbound_envelope(spoof_local, peer_node_id="node-b", trust_tier="owner_self")
        self.assertEqual(res1["applied_count"], 0)
        self.assertEqual(res1["rejected_ops"][0]["reason"], "spoofed_local_origin_node_id")

        # external_peer tries to spoof another node's origin_node_id
        spoof_ext = {
            "type": "sync_push",
            "batch_id": "b-spoof-2",
            "sync_domain": "shared_room",
            "room_id": "rm-1",
            "room_type": "roundtable",
            "from_seq": 0,
            "to_seq": 1,
            "encoding": "json",
            "ops": [
                {
                    "op_id": "op-sp-2",
                    "local_seq": 1,
                    "sync_domain": "shared_room",
                    "room_id": "rm-1",
                    "entity_type": "roundtable_message",
                    "entity_id": "msg-sp-2",
                    "op_kind": "upsert",
                    "hlc": _hlc(now_ms, 0, "peer-ext"),
                    "origin_node_id": "node-other-victim",
                    "payload": {"id": "msg-sp-2", "text": "forged"},
                }
            ],
        }
        res2 = eng.handle_inbound_envelope(spoof_ext, peer_node_id="peer-ext", trust_tier="external_peer")
        self.assertEqual(res2["applied_count"], 0)
        self.assertEqual(res2["rejected_ops"][0]["reason"], "spoofed_external_origin_node_id")

    def test_batch_ops_limit_and_cursor_acked_seq_anti_poisoning(self) -> None:
        eng = sync_engine.SyncEngine(self.tmp, local_node_id="node-a")
        now_ms = int(time.time() * 1000)

        # > 200 ops in BOTH raw json AND zlib+base64 must be rejected!
        oversized_ops = [
            {
                "op_id": f"op-over-{i}",
                "local_seq": i + 1,
                "sync_domain": "owner_thread",
                "room_id": "",
                "entity_type": "message",
                "entity_id": f"m-{i}",
                "op_kind": "upsert",
                "hlc": _hlc(now_ms, i, "node-b"),
                "origin_node_id": "node-b",
                "payload": {"id": f"m-{i}", "text": "x"},
            }
            for i in range(sync_engine.MAX_OPS_PER_BATCH + 1)
        ]
        res_json = eng.handle_inbound_envelope(
            {
                "type": "sync_push",
                "batch_id": "b-over-json",
                "sync_domain": "owner_thread",
                "room_id": "",
                "from_seq": 0,
                "to_seq": len(oversized_ops),
                "encoding": "json",
                "ops": oversized_ops,
            },
            peer_node_id="node-b",
            trust_tier="owner_self",
        )
        self.assertFalse(res_json["ok"])
        self.assertEqual(res_json["error_code"], "batch_ops_limit_exceeded")

        packed_blob = base64.b64encode(
            zlib.compress(json.dumps(oversized_ops, ensure_ascii=False).encode("utf-8"))
        ).decode("ascii")
        res_zlib = eng.handle_inbound_envelope(
            {
                "type": "sync_push",
                "batch_id": "b-over-zlib",
                "sync_domain": "owner_thread",
                "room_id": "",
                "from_seq": 0,
                "to_seq": len(oversized_ops),
                "encoding": "zlib+base64",
                "ops_blob": packed_blob,
            },
            peer_node_id="node-b",
            trust_tier="owner_self",
        )
        self.assertFalse(res_zlib["ok"])
        self.assertEqual(res_zlib["error_code"], "batch_ops_limit_exceeded")

        # Poisoned to_seq = 10**12 rejected and cursor remains 0
        res_poison_to = eng.handle_inbound_envelope(
            {
                "type": "sync_push",
                "batch_id": "b-poison-to",
                "sync_domain": "owner_thread",
                "room_id": "",
                "from_seq": 0,
                "to_seq": 10**12,
                "encoding": "json",
                "ops": [oversized_ops[0]],
            },
            peer_node_id="node-b",
            trust_tier="owner_self",
        )
        self.assertFalse(res_poison_to["ok"])
        self.assertEqual(res_poison_to["error_code"], "invalid_to_seq")

        # Poisoned acked_seq = 10**12 rejected without marking pending outbox acked
        eng.record_local_op(
            "thread",
            "t-1",
            "upsert",
            {"id": "t-1", "title": "real"},
        )
        res_poison_ack = eng.handle_inbound_envelope(
            {
                "type": "sync_ack",
                "batch_id": "b-none",
                "sync_domain": "owner_thread",
                "room_id": "",
                "acked_seq": 10**12,
            },
            peer_node_id="node-b",
            trust_tier="owner_self",
        )
        self.assertFalse(res_poison_ack["ok"])
        self.assertEqual(res_poison_ack["error_code"], "invalid_acked_seq")

    def test_room_acl_enforces_room_type_isolation_and_list_room_acls_alias(self) -> None:
        eng = sync_engine.SyncEngine(self.tmp, local_node_id="node-a")
        eng.grant_room_acl("peer-ext", "room-42", room_type="roundtable", access_mode="read_write")
        acls = eng.list_room_acls("peer-ext")
        self.assertEqual(len(acls), 1)
        self.assertEqual(acls[0]["room_type"], "roundtable")

        # Write to room_type='handoff' for 'room-42' MUST be denied because ACL is ONLY for room_type='roundtable'!
        now_ms = int(time.time() * 1000)
        res = eng.handle_inbound_envelope(
            {
                "type": "sync_push",
                "batch_id": "b-wrong-type",
                "sync_domain": "shared_room",
                "room_id": "room-42",
                "room_type": "handoff",
                "from_seq": 0,
                "to_seq": 1,
                "encoding": "json",
                "ops": [
                    {
                        "op_id": "op-wt-1",
                        "local_seq": 1,
                        "sync_domain": "shared_room",
                        "room_id": "room-42",
                        "entity_type": "handoff_task",
                        "entity_id": "h-wt-1",
                        "op_kind": "upsert",
                        "hlc": _hlc(now_ms, 0, "peer-ext"),
                        "origin_node_id": "peer-ext",
                        "payload": {"id": "h-wt-1", "text": "cross room_type"},
                    }
                ],
            },
            peer_node_id="peer-ext",
            trust_tier="external_peer",
        )
        self.assertTrue(res.get("policy_denied"))
        self.assertIn(res.get("error_code"), {"room_acl_denied", "room_acl_write_denied"})


class TestLocalFirstRealPlaybackAndBackgroundAutoSync(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="v35-r2-play-"))

    def tearDown(self) -> None:
        _cleanup_dir(self.tmp)

    def test_real_store_and_saber_playback_emits_sync_applied_and_auto_detects_node_id(self) -> None:
        synced_threads: list[tuple[dict, str]] = []
        synced_messages: list[tuple[dict, str]] = []
        synced_saber: list[dict] = []

        class _FakeStore:
            def apply_synced_thread(self, payload: dict, origin_node_id: str) -> dict:
                synced_threads.append((dict(payload), origin_node_id))
                return {"ok": True}

            def apply_synced_message(self, payload: dict, origin_node_id: str) -> dict:
                synced_messages.append((dict(payload), origin_node_id))
                return {"ok": True}

        bus = EventBus()
        fake_server = SimpleNamespace(node_id="node-detected-alpha", state=self.tmp)
        transport = _DummyTransport(server=fake_server)
        eng = sync_engine.SyncEngine(
            self.tmp / ".relay",
            peer_transport=transport,
            event_bus=bus,
            store=_FakeStore(),
            saber_apply_callback=lambda op: synced_saber.append(dict(op)) or {"ok": True},
        )
        # Never falls back to "node-.relay"!
        self.assertEqual(eng.local_node_id, "node-detected-alpha")

        now_ms = int(time.time() * 1000)
        with bus.subscribe(event_types=["sync.applied", "sync.completed"], actor="owner", is_owner=True) as sub:
            res_thr = eng.handle_inbound_envelope(
                {
                    "type": "sync_push",
                    "batch_id": "b-play-1",
                    "sync_domain": "owner_thread",
                    "room_id": "",
                    "from_seq": 0,
                    "to_seq": 2,
                    "encoding": "json",
                    "ops": [
                        {
                            "op_id": "op-p1",
                            "local_seq": 1,
                            "sync_domain": "owner_thread",
                            "room_id": "",
                            "entity_type": "thread",
                            "entity_id": "thr-10",
                            "op_kind": "upsert",
                            "hlc": _hlc(now_ms, 0, "node-peer-beta"),
                            "origin_node_id": "node-peer-beta",
                            "payload": {"id": "thr-10", "title": "跨机同步讨论"},
                        },
                        {
                            "op_id": "op-p2",
                            "local_seq": 2,
                            "sync_domain": "owner_thread",
                            "room_id": "",
                            "entity_type": "message",
                            "entity_id": "msg-10",
                            "op_kind": "insert",
                            "hlc": _hlc(now_ms, 1, "node-peer-beta"),
                            "origin_node_id": "node-peer-beta",
                            "payload": {"id": "msg-10", "thread_id": "thr-10", "text": "hello synced"},
                        },
                    ],
                },
                peer_node_id="node-peer-beta",
                trust_tier="owner_self",
            )
            self.assertEqual(res_thr["applied_count"], 2, res_thr)
            self.assertEqual(len(synced_threads), 1)
            self.assertEqual(synced_threads[0][0]["id"], "thr-10")
            self.assertEqual(synced_threads[0][1], "node-peer-beta")
            self.assertEqual(len(synced_messages), 1)
            self.assertEqual(synced_messages[0][0]["text"], "hello synced")

            events = []
            for _ in range(2):
                ev = sub.get(timeout=1.0)
                if ev:
                    events.append(ev.get("event") or ev.get("type"))
            self.assertIn("sync.applied", events)

        res_mem = eng.handle_inbound_envelope(
            {
                "type": "sync_push",
                "batch_id": "b-play-mem",
                "sync_domain": "saber_memory",
                "room_id": "",
                "from_seq": 0,
                "to_seq": 1,
                "encoding": "json",
                "ops": [
                    {
                        "op_id": "op-mem-sup",
                        "local_seq": 1,
                        "sync_domain": "saber_memory",
                        "room_id": "",
                        "entity_type": "saber_memory",
                        "entity_id": "mem-99",
                        "op_kind": "supersede",
                        "hlc": _hlc(now_ms + 10, 0, "node-peer-beta"),
                        "origin_node_id": "node-peer-beta",
                        "payload": {"id": "mem-99", "content": "updated preference"},
                    }
                ],
            },
            peer_node_id="node-peer-beta",
            trust_tier="owner_self",
        )
        self.assertEqual(res_mem["applied_count"], 1, res_mem)
        self.assertEqual(len(synced_saber), 1)
        self.assertEqual(synced_saber[0]["op_kind"], "supersede")

    def test_background_outbox_retry_dead_letter_and_heartbeat_digest_auto_pull(self) -> None:
        fed = node_federation.NodeFederationStore(self.tmp / "central.sqlite", state_dir=self.tmp)
        fed.upsert_node(node_id="peer-b", form_id="traveler", display_name="Peer B", trust_tier="owner_self")

        transport = _DummyTransport(fail_send=True)
        eng = sync_engine.SyncEngine(
            self.tmp,
            federation_store=fed,
            peer_transport=transport,
            local_node_id="node-a",
        )
        eng.record_local_op(
            "thread",
            "t-bg",
            "upsert",
            {"id": "t-bg", "title": "Retry Me"},
        )
        trig = eng.trigger_sync("peer-b")
        self.assertTrue(trig.get("ok"))
        with closing(sqlite3.connect(str(self.tmp / "sync.sqlite"))) as conn:
            queued_cnt = conn.execute("SELECT COUNT(*) FROM sync_outbox_batches").fetchone()[0]
            self.assertGreaterEqual(queued_cnt, 1)

        # Force due retries through escalating backoff until dead_letter
        max_tries = len(sync_engine.OUTBOX_BACKOFF_SCHEDULE) + 2
        for _ in range(max_tries):
            with closing(sqlite3.connect(str(self.tmp / "sync.sqlite"))) as conn:
                conn.execute("UPDATE sync_outbox_batches SET next_retry_at=0")
                conn.commit()
            eng.run_background_tick()

        with closing(sqlite3.connect(str(self.tmp / "sync.sqlite"))) as conn:
            row = conn.execute("SELECT status, attempts FROM sync_outbox_batches").fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row[0], "dead_letter")
            self.assertGreaterEqual(row[1], len(sync_engine.OUTBOX_BACKOFF_SCHEDULE))

        # Heartbeat sync_digests showing remote peer ahead triggers automatic async sync_pull!
        transport.fail_send = False
        transport.sent.clear()
        note = eng.note_remote_digests(
            "peer-b",
            {"owner_thread": {"head_seq": 7, "head_hlc": _hlc(int(time.time() * 1000), 1, "peer-b")}},
            trust_tier="owner_self",
        )
        self.assertTrue(note)
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not any(env.get("type") == "sync_pull" for _, env in transport.sent):
            time.sleep(0.02)
        pull_envs = [env for peer, env in transport.sent if peer == "peer-b" and env.get("type") == "sync_pull"]
        self.assertTrue(pull_envs, f"expected automatic sync_pull, sent={transport.sent}")
        self.assertEqual(pull_envs[0]["sync_domain"], "owner_thread")

        # Background thread start/stop lifecycle is clean
        eng.start_background_loop(interval_seconds=0.05)
        time.sleep(0.08)
        eng.stop_background_loop(timeout=1.0)


class TestFederationSplitNewP004AgentCardsAndPeerTransport(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="v35-r2-fed-"))

    def tearDown(self) -> None:
        _cleanup_dir(self.tmp)

    def test_node_federation_split_reexports_and_line_reduction(self) -> None:
        root = Path(__file__).resolve().parent.parent
        nf_lines = len((root / "desk" / "node_federation.py").read_text(encoding="utf-8").splitlines())
        # Original monolith was 5,175 lines; must slim by >= 1,200 lines!
        self.assertLessEqual(nf_lines, 3975, f"node_federation.py should be slimmed >=1200L, got {nf_lines}L")

        for mod in (federation_policy, federation_cards, federation_endpoints):
            for sym in getattr(mod, "__all__", ()):
                self.assertTrue(
                    hasattr(node_federation, sym),
                    f"node_federation missing backward-compatible re-export: {sym}",
                )

    def test_new_p004_headers_cycle_hop_limit_and_custom_owner_token(self) -> None:
        # Verify read_local_saber_token handles tokens/saber AND custom owner_id tokens
        tok_dir = self.tmp / "tokens"
        tok_dir.mkdir(parents=True, exist_ok=True)
        (self.tmp / "identities.json").write_text(
            json.dumps({"commander_x": {"role": "user", "name": "Commander"}}),
            encoding="utf-8",
        )
        (tok_dir / "commander_x").write_text("custom-owner-tok-123\n", encoding="utf-8")
        self.assertEqual(federation_policy.read_local_saber_token(self.tmp), "custom-owner-tok-123")
        (tok_dir / "saber").write_text("dedicated-saber-tok-999\n", encoding="utf-8")
        self.assertEqual(federation_policy.read_local_saber_token(self.tmp), "dedicated-saber-tok-999")

        # Spin up a tiny mock local Saber HTTP server to capture real forwarded headers & payload
        captured: list[tuple[dict, dict]] = []

        class _MockSaberHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0") or 0)
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                captured.append((dict(self.headers.items()), body))
                out = json.dumps({"ok": True, "reply": "saber-ok"}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

        saber_srv = HTTPServer(("127.0.0.1", 0), _MockSaberHandler)
        saber_th = threading.Thread(target=saber_srv.serve_forever, daemon=True)
        saber_th.start()
        try:
            fed = node_federation.NodeFederationStore(self.tmp / "central.sqlite", state_dir=self.tmp)
            fed.upsert_node(node_id="node-b", form_id="traveler", display_name="Node B", trust_tier="owner_self")
            srv = SimpleNamespace(
                state=self.tmp,
                node_id="node-a",
                node_federation=fed,
                saber_port=saber_srv.server_port,
                event_bus=EventBus(),
            )
            # Valid 2-hop owner_self command -> forwarded with X-Avalon-* headers + Bearer token!
            ok_reply = peer_transport.handle_incoming_envelope(
                srv,
                "node-b",
                json.dumps({
                    "type": "node_command",
                    "envelope_id": "env-hop-ok",
                    "kind": "saber_command",
                    "hop_count": 2,
                    "visited_nodes": ["node-origin", "node-b"],
                    "caller_tier": "owner_self",
                    "payload": {"prompt": "check status"},
                }).encode("utf-8"),
                {"from_node": "node-b"},
                source_transport="lan_direct",
                allow_inline_reply=True,
            )
            self.assertEqual(ok_reply["status"], "replied")
            self.assertEqual(len(captured), 1)
            hdrs, body = captured[0]
            hdrs_low = {k.lower(): v for k, v in hdrs.items()}
            self.assertEqual(hdrs_low.get("authorization"), "Bearer dedicated-saber-tok-999")
            self.assertEqual(hdrs_low.get("x-avalon-trust-tier"), "owner_self")
            self.assertEqual(hdrs_low.get("x-avalon-hop-count"), "2")
            self.assertIn("node-origin", hdrs_low.get("x-avalon-visited-nodes", ""))
            self.assertIn("node-a", hdrs_low.get("x-avalon-visited-nodes", ""))
            self.assertEqual(body["hop_count"], 2)

            # Cycle A -> B -> A rejected before touching Saber!
            cyc_reply = peer_transport.handle_incoming_envelope(
                srv,
                "node-b",
                json.dumps({
                    "type": "node_command",
                    "envelope_id": "env-cycle",
                    "kind": "saber_command",
                    "hop_count": 2,
                    "visited_nodes": ["node-a", "node-b"],
                    "caller_tier": "owner_self",
                    "payload": {"prompt": "loop"},
                }).encode("utf-8"),
                {"from_node": "node-b"},
                source_transport="lan_direct",
                allow_inline_reply=True,
            )
            self.assertEqual(cyc_reply["status"], "rejected")
            self.assertTrue(cyc_reply["policy_denied"])

            # Hop count > MAX_FEDERATION_HOPS (4 > 3) rejected!
            hop_reply = peer_transport.handle_incoming_envelope(
                srv,
                "node-b",
                json.dumps({
                    "type": "node_command",
                    "envelope_id": "env-hop-max",
                    "kind": "saber_command",
                    "hop_count": 4,
                    "visited_nodes": ["n1", "n2", "n3", "node-b"],
                    "caller_tier": "owner_self",
                    "payload": {"prompt": "too deep"},
                }).encode("utf-8"),
                {"from_node": "node-b"},
                source_transport="lan_direct",
                allow_inline_reply=True,
            )
            self.assertEqual(hop_reply["status"], "rejected")
            self.assertTrue(hop_reply["policy_denied"])

            # Transitive privilege escalation blocked: owner_self peer forwarding external_peer caller_tier!
            esc_reply = peer_transport.handle_incoming_envelope(
                srv,
                "node-b",
                json.dumps({
                    "type": "node_command",
                    "envelope_id": "env-esc",
                    "kind": "saber_command",
                    "hop_count": 2,
                    "visited_nodes": ["ext-1", "node-b"],
                    "caller_tier": "external_peer",
                    "payload": {"prompt": "escalate"},
                }).encode("utf-8"),
                {"from_node": "node-b"},
                source_transport="lan_direct",
                allow_inline_reply=True,
            )
            self.assertEqual(esc_reply["status"], "rejected")
            self.assertTrue(esc_reply["policy_denied"])
            # None of the 3 rejected commands reached Saber!
            self.assertEqual(len(captured), 1)
        finally:
            saber_srv.shutdown()
            saber_srv.server_close()
            saber_th.join(timeout=2.0)

    def test_signed_agent_card_routing_idle_health_and_pair_join_anti_enumeration(self) -> None:
        # Unified Signed AgentCard signing, verification, and capability routing
        priv_gpu = e2ee.load_or_create_identity_key(self.tmp / "gpu", create=True)
        pub_gpu = e2ee.identity_public_hex(priv_gpu)
        card_gpu = federation_cards.sign_agent_card(
            {
                "node_id": "node-gpu",
                "display_name": "GPU Worker",
                "skills": [{"id": "cuda-render", "tags": ["gpu", "3d", "blender"]}],
            },
            ed25519_priv=priv_gpu,
        )
        ok, reason = federation_cards.verify_agent_card(
            card_gpu,
            expected_node_id="node-gpu",
            expected_ed25519_pub=pub_gpu,
        )
        self.assertTrue(ok, reason)
        self.assertEqual(card_gpu.get("ed25519_pub"), pub_gpu)

        fed = node_federation.NodeFederationStore(self.tmp / "central.sqlite", state_dir=self.tmp)
        fed.upsert_node(
            node_id="node-gpu",
            form_id="traveler",
            display_name="GPU Worker",
            peer_ed25519_pub=pub_gpu,
            trust_tier="owner_self",
            agent_card=card_gpu,
        )
        best = federation_cards.select_best_node_for_skills(
            fed.list_nodes(),
            required_skills=["gpu", "blender"],
            owner_only=True,
            require_verified_card=True,
        )
        self.assertIsNotNone(best)
        self.assertEqual(best.node_id, "node-gpu")

        # Idle > 45s MUST NOT deduct 35 points from EndpointHealthTracker!
        tracker = peer_transport.EndpointHealthTracker()
        t0 = 1000.0
        tracker.record_success("peer-idle", "http://192.0.2.10:8768", route_kind="lan_direct", rtt_ms=4.0)
        h_idle = tracker.get_peer_health("peer-idle", active_transport="lan_direct", last_seen=t0, now_epoch=t0 + 180.0)
        self.assertEqual(h_idle["health_score"], 100)

        # SEC-P0-02: /peer/pair/join returns uniform 404 + UNIFIED_PAIR_ERROR_MSG for missing, expired, AND claimed rooms
        mgr = peer_transport.PeerPairingRoomStore()
        priv_a = e2ee.load_or_create_identity_key(self.tmp / "pa", create=True)
        pub_a = e2ee.identity_public_hex(priv_a)
        priv_b = e2ee.load_or_create_identity_key(self.tmp / "pb", create=True)
        pub_b = e2ee.identity_public_hex(priv_b)
        priv_c = e2ee.load_or_create_identity_key(self.tmp / "pc", create=True)
        pub_c = e2ee.identity_public_hex(priv_c)
        now = 2000.0

        # Missing room
        _, off_miss = e2ee.create_signed_key_offer(priv_c, node_id="node-c", room_code="111111", expires_at=int(now + 60))
        st_miss, body_miss = mgr.join_room(
            code="111111",
            joiner_node_id="node-c",
            joiner_ed25519_pub=pub_c,
            joiner_x25519_pub=off_miss["x25519_pub"],
            offer_signature=off_miss["signature"],
            offer_expires_at=off_miss["expires_at"],
            now=now,
        )

        # Expired room
        _, off_a_exp = e2ee.create_signed_key_offer(priv_a, node_id="node-a", room_code="222222", expires_at=int(now + 10))
        mgr.create_room(
            code="222222",
            code_format="6digit",
            creator_node_id="node-a",
            creator_ed25519_pub=pub_a,
            creator_x25519_pub=off_a_exp["x25519_pub"],
            offer_signature=off_a_exp["signature"],
            offer_expires_at=off_a_exp["expires_at"],
            expires_epoch=now + 5.0,
            now=now,
        )
        _, off_c_exp = e2ee.create_signed_key_offer(priv_c, node_id="node-c", room_code="222222", expires_at=int(now + 60))
        st_exp, body_exp = mgr.join_room(
            code="222222",
            joiner_node_id="node-c",
            joiner_ed25519_pub=pub_c,
            joiner_x25519_pub=off_c_exp["x25519_pub"],
            offer_signature=off_c_exp["signature"],
            offer_expires_at=off_c_exp["expires_at"],
            now=now + 20.0,
        )

        # Claimed room
        _, off_a_cl = e2ee.create_signed_key_offer(priv_a, node_id="node-a", room_code="333333", expires_at=int(now + 120))
        mgr.create_room(
            code="333333",
            code_format="6digit",
            creator_node_id="node-a",
            creator_ed25519_pub=pub_a,
            creator_x25519_pub=off_a_cl["x25519_pub"],
            offer_signature=off_a_cl["signature"],
            offer_expires_at=off_a_cl["expires_at"],
            expires_epoch=now + 120.0,
            agent_card=card_gpu,
            now=now,
        )
        _, off_b_cl = e2ee.create_signed_key_offer(priv_b, node_id="node-b", room_code="333333", expires_at=int(now + 120))
        st_ok, body_ok = mgr.join_room(
            code="333333",
            joiner_node_id="node-b",
            joiner_ed25519_pub=pub_b,
            joiner_x25519_pub=off_b_cl["x25519_pub"],
            offer_signature=off_b_cl["signature"],
            offer_expires_at=off_b_cl["expires_at"],
            now=now,
        )
        self.assertEqual(st_ok, 200)
        self.assertEqual(body_ok["peer"]["agent_card"]["node_id"], "node-gpu")

        _, off_c_cl = e2ee.create_signed_key_offer(priv_c, node_id="node-c", room_code="333333", expires_at=int(now + 120))
        st_cl, body_cl = mgr.join_room(
            code="333333",
            joiner_node_id="node-c",
            joiner_ed25519_pub=pub_c,
            joiner_x25519_pub=off_c_cl["x25519_pub"],
            offer_signature=off_c_cl["signature"],
            offer_expires_at=off_c_cl["expires_at"],
            now=now,
        )
        self.assertEqual((st_miss, body_miss), (404, {"error": peer_transport.UNIFIED_PAIR_ERROR_MSG}))
        self.assertEqual((st_exp, body_exp), (404, {"error": peer_transport.UNIFIED_PAIR_ERROR_MSG}))
        self.assertEqual((st_cl, body_cl), (404, {"error": peer_transport.UNIFIED_PAIR_ERROR_MSG}))


class TestDiagnosticsSsrfEdgeTeamCollabAndPubCheck(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="v35-r2-misc-"))

    def tearDown(self) -> None:
        _cleanup_dir(self.tmp)

    def test_windows_firewall_program_rule_profile_match_large_output_and_localsubnet_hint(self) -> None:
        pub_prof = "Public Profile Settings:\nState ON\nFirewall Policy BlockInbound,AllowOutbound\n"

        # 1. Registry format rule allowing pythonw.exe TCP on Public profile -> port_8768_ok=True
        reg_rules = "\n".join([
            r"v2.10|Action=Allow|Active=TRUE|Dir=In|Protocol=17|Profile=Public|App=C:\Avalon\pythonw.exe|Name=pythonw-udp|",
            r"v2.10|Action=Allow|Active=TRUE|Dir=In|Protocol=6|Profile=Public|App=C:\Avalon\pythonw.exe|Name=pythonw-tcp|",
        ])
        parsed_prog = net_diagnostics.parse_windows_firewall_outputs(pub_prof, reg_rules, peer_port=8768)
        self.assertTrue(parsed_prog["port_8768_ok"])
        self.assertEqual(parsed_prog["matched_by"], "program")
        self.assertEqual(parsed_prog["matched_program"], "pythonw.exe")

        # 2. Wrong profile (Private only) or RemotePort 8768 MUST NOT false-match Public active profile!
        wrong_rules = (
            "Rule Name: Only Private\nEnabled: Yes\nDirection: In\nProfiles: Private\nLocalPort: 8768\nAction: Allow\n\n"
            "Rule Name: Remote Only\nEnabled: Yes\nDirection: In\nProfiles: Public\nRemotePort: 8768\nLocalPort: 9999\nAction: Allow\n"
        )
        parsed_blocked = net_diagnostics.parse_windows_firewall_outputs(pub_prof, wrong_rules, peer_port=8768)
        self.assertFalse(parsed_blocked["port_8768_ok"])
        self.assertIn("LocalSubnet", parsed_blocked["recommended_command"])
        self.assertIn("8768", parsed_blocked["recommended_command"])

        # 3. > 380 KiB netsh rules with Allow rule past old 256 KiB truncation boundary!
        filler_block = (
            "Rule Name: Unrelated App\nEnabled: Yes\nDirection: In\nProfiles: Public\n"
            "Protocol: TCP\nLocalPort: 50000\nAction: Allow\n\n"
        )
        huge_rules = (filler_block * 3500) + (
            "Rule Name: Avalon Peer Late Rule\nEnabled: Yes\nDirection: In\nProfiles: Public\n"
            "Protocol: TCP\nLocalPort: 8768\nAction: Allow\n"
        )
        self.assertGreater(len(huge_rules), 380_000)
        parsed_huge = net_diagnostics.parse_windows_firewall_outputs(pub_prof, huge_rules, peer_port=8768)
        self.assertTrue(parsed_huge["port_8768_ok"])
        self.assertEqual(parsed_huge["matched_by"], "port")

    def test_dns_ssrf_defense_blocks_metadata_wildcard_8768_and_dns_rebinding(self) -> None:
        for bad_url in (
            "https://metadata.google.internal",
            "https://169.254.169.254.nip.io",
            "https://127-0-0-1.sslip.io:8768",
            "http://127.0.0.1:8768",
            "https://[::ffff:169.254.169.254]",
        ):
            with self.assertRaises(ValueError, msg=f"expected SSRF block for {bad_url}"):
                edge_client.validate_rendezvous_url(bad_url)

        # Mocked DNS resolving external domain to cloud metadata IP -> blocked!
        with self.assertRaises(ValueError):
            edge_client.validate_rendezvous_url(
                "https://rebind-attack.example",
                resolver=lambda host: ["169.254.169.254"],
            )
        # Mocked DNS resolving external domain to 127.0.0.1:8768 -> blocked!
        with self.assertRaises(ValueError):
            edge_client.validate_rendezvous_url(
                "https://rebind-local.example:8768",
                resolver=lambda host: ["127.0.0.1"],
            )
        # Public IP passes cleanly
        ok_url = edge_client.validate_rendezvous_url(
            "https://relay.example.com",
            resolver=lambda host: ["93.184.216.34"],
        )
        self.assertEqual(ok_url, "https://relay.example.com")

    def test_edge_client_mcp_resources_prompts_and_edge_relay_version_timeout(self) -> None:
        class _DummyBridge:
            def call(self, name, args):
                return {"tool": name, "args": args}

        cli = edge_client.EdgeClient(
            edge_url="http://127.0.0.1:8790",
            node_id="node-edge-1",
            node_secret="s" * 32,
            mcp_bridge=_DummyBridge(),
            state=self.tmp,
        )
        init_res = cli.handle_envelope({
            "envelope_id": "e-init",
            "kind": "mcp",
            "scopes": ["mcp:read"],
            "payload": {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        })
        self.assertEqual(init_res["status"], 200)
        init_result = init_res["body"]["result"]
        self.assertEqual(init_result["serverInfo"]["version"], "3.5.1")
        self.assertIn("resources", init_result["capabilities"])
        self.assertIn("prompts", init_result["capabilities"])

        for method, extra in (
            ("resources/list", {}),
            ("resources/templates/list", {}),
            ("prompts/list", {}),
        ):
            r = cli.handle_envelope({
                "envelope_id": f"e-{method}",
                "kind": "mcp",
                "scopes": ["mcp:read"],
                "payload": {"jsonrpc": "2.0", "id": 2, "method": method, "params": extra},
            })
            self.assertEqual(r["status"], 200)
            self.assertIn("result", r["body"])

        # Without read scope -> 403 denied!
        denied = cli.handle_envelope({
            "envelope_id": "e-denied",
            "kind": "mcp",
            "scopes": [],
            "payload": {"jsonrpc": "2.0", "id": 3, "method": "prompts/list", "params": {}},
        })
        self.assertEqual(denied["status"], 403)

        # prompts/get with first advertised prompt and its required arguments succeeds
        prompts_r = cli.handle_envelope({
            "envelope_id": "e-pl",
            "kind": "mcp",
            "scopes": ["mcp:read"],
            "payload": {"jsonrpc": "2.0", "id": 4, "method": "prompts/list", "params": {}},
        })
        first_prompt = prompts_r["body"]["result"]["prompts"][0]
        prompt_args = {
            arg["name"]: "sample-value"
            for arg in (first_prompt.get("arguments") or [])
            if isinstance(arg, dict) and arg.get("name")
        }
        get_r = cli.handle_envelope({
            "envelope_id": "e-pg",
            "kind": "mcp",
            "scopes": ["mcp:read"],
            "payload": {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "prompts/get",
                "params": {"name": first_prompt["name"], "arguments": prompt_args},
            },
        })
        self.assertEqual(get_r["status"], 200)
        self.assertIn("messages", get_r["body"]["result"])

        # EdgeRelayHandler version & finite post-TLS socket timeout check
        self.assertIn("3.5", edge_relay.EdgeRelayHandler.server_version)
        src_relay = (Path(__file__).resolve().parent.parent / "desk" / "edge_relay.py").read_text(encoding="utf-8")
        self.assertNotIn("request.settimeout(None)", src_relay)

    def test_publication_check_flags_slash32_host_cidr_and_exempts_network_cidrs(self) -> None:
        bare_32 = f"{'192.168'}.1.25/32"
        cgnat_32 = f"{'100.88'}.1.5/32"
        non_base_24 = f"{'192.168'}.1.25/24"
        self.assertTrue(publication_check._has_private_host_ip(f"host={bare_32}"))
        self.assertTrue(publication_check._has_private_host_ip(f"ts={cgnat_32}"))
        self.assertTrue(publication_check._has_private_host_ip(f"host={non_base_24}"))

        # True network base CIDRs remain exempt
        self.assertFalse(publication_check._has_private_host_ip("subnet 10.0.0.0/8"))
        self.assertFalse(publication_check._has_private_host_ip("subnet 192.168.0.0/16"))
        self.assertFalse(publication_check._has_private_host_ip("subnet 172.16.0.0/12"))
        self.assertFalse(publication_check._has_private_host_ip("subnet 100.64.0.0/10"))

    def test_legacy_v34_owner_self_allowed_kinds_smooth_migration_preserves_custom_denies(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avalon-v34-mig-") as td:
            db_path = Path(td) / "central.sqlite"
            fed = node_federation.NodeFederationStore(db_path, state_dir=Path(td))
            fed.upsert_node(
                node_id="legacy-owner-peer",
                form_id="knight",
                display_name="Legacy Owner Peer",
                role="peer",
                trust_tier="owner_self",
            )
            fed.upsert_node(
                node_id="empty-allowlist-peer",
                form_id="scholar",
                display_name="Zero-Allowed Peer",
                role="peer",
                trust_tier="owner_self",
            )
            fed.upsert_node(
                node_id="narrowed-owner-peer",
                form_id="traveler",
                display_name="Narrowed Owner Peer",
                role="peer",
                trust_tier="owner_self",
            )
            fed.upsert_node(
                node_id="ext-peer",
                form_id="poet",
                display_name="External Peer",
                role="peer",
                trust_tier="external_peer",
            )
            # Simulate legacy v3.4 DB rows directly
            legacy_6 = json.dumps(["ping", "heartbeat", "saber_command", "a2a_jsonrpc", "roundtable", "handoff"])
            with closing(sqlite3.connect(str(db_path))) as conn, conn:
                conn.execute("UPDATE federated_nodes SET allowed_kinds_json=? WHERE node_id=?", (legacy_6, "legacy-owner-peer"))
                conn.execute("UPDATE federated_nodes SET allowed_kinds_json='[]' WHERE node_id=?", ("empty-allowlist-peer",))
                conn.execute("UPDATE federated_nodes SET allowed_kinds_json='[\"ping\"]' WHERE node_id=?", ("narrowed-owner-peer",))

            # Re-open store (simulating v3.5 upgrade restart)
            fed2 = node_federation.NodeFederationStore(db_path, state_dir=Path(td))
            migrated = fed2.get_node("legacy-owner-peer")
            self.assertIsNotNone(migrated)
            self.assertIn("sync_owner_full", migrated.allowed_kinds)
            self.assertIn("sync_shared_room", migrated.allowed_kinds)

            # SEC-P0-01 preserved: empty [] and manually narrowed allowlists NEVER broadened
            empty_node = fed2.get_node("empty-allowlist-peer")
            self.assertEqual(empty_node.allowed_kinds, [])
            narrow_node = fed2.get_node("narrowed-owner-peer")
            self.assertEqual(narrow_node.allowed_kinds, ["ping"])
            ext_node = fed2.get_node("ext-peer")
            self.assertNotIn("sync_owner_full", ext_node.allowed_kinds)
            self.assertNotIn("sync_shared_room", ext_node.allowed_kinds)


if __name__ == "__main__":
    unittest.main()
