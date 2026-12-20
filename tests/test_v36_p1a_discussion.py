"""Comprehensive unit & integration tests for Avalon v3.6 Phase 1A discussion core.

Covers:
1. Schema creation, idempotent legacy DB migration (`max_agent_hops`, `actor_node_id`,
   `turn_chain_id`, `hop_count`), empty-field local-node fallback, and zero WAL thrashing.
2. Unified discussion room permissions: authorized same-scope agents (`can_initiate=True` /
   `coordinator=True`) creating threads with automatic `thread_participants` enrollment;
   `collaborator`, `byoa_agent`, `can_initiate=False`, archived, and cross-scope callers
   strictly blocked with 403.
3. Dynamic participant invitations (`actor` & `actor@node_id`) by owner or same-scope agents,
   system join messages, idempotency, and `thread.participant_added` SSE.
4. Bounded AI-to-AI `@mention` relay controller: default `max_agent_hops=2` circuit breaker,
   0-token limit notice, dynamic per-thread adjustment (`0..8`, e.g., `2 -> 4`), loop detection
   (`visited_actors` across local & remote nodes), 3-second debounce window, email non-matching,
   and one-click human continuation resetting `turn_chain_id` & `hop_count`.
5. Desktop session registry & project-aware session matching (A3-Lite) with actor isolation.
6. DispatchEnvelope creation (160ch summary, 1-line pull command, session auto-matching),
   strict actor isolation, `envelope.ready` / `envelope.acked` SSE isolation, and idempotent ack.
7. All 9 REST endpoints via `handle_discussion_v36_http` plus method/path/security error checks.
"""
from __future__ import annotations

from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import types
import unittest
from unittest.mock import patch
import uuid

from desk import discussion_v36
from desk.event_bus import EventBus
from desk.store import Fault, SCHEMA as STORE_BASE_SCHEMA, Store


def _make_identities() -> dict[str, dict]:
    return {
        "owner": {"role": "user", "is_owner": True, "scopes": ["demo", "other"]},
        "saber": {"role": "agent", "scopes": ["demo"], "coordinator": True, "can_initiate": True},
        "antigravity": {"role": "agent", "scopes": ["demo"], "can_initiate": True},
        "muse": {"role": "agent", "scopes": ["demo"], "can_initiate": True},
        "codex": {"role": "agent", "scopes": ["demo"], "can_initiate": True},
        "backend": {"role": "agent", "scopes": ["demo"], "can_initiate": False},
        "stranger": {"role": "agent", "scopes": ["other"], "can_initiate": True},
        "archived_agent": {"role": "agent", "scopes": ["demo"], "can_initiate": True, "archived": True},
        "collab_alice": {
            "role": "user",
            "is_owner": False,
            "member_kind": "collaborator",
            "scopes": [],
            "can_initiate": False,
        },
        "collab_scoped": {
            "role": "user",
            "is_owner": False,
            "member_kind": "collaborator",
            "scopes": ["demo"],
            "can_initiate": True,
        },
        "byoa_bot": {
            "role": "agent",
            "member_kind": "byoa_agent",
            "principal_actor": "collab_alice",
            "scopes": [],
            "can_initiate": False,
        },
    }


def _drain_events(sub, timeout: float = 0.05) -> list[dict]:
    items = []
    while True:
        ev = sub.get(timeout=timeout)
        if ev is None:
            return items
        items.append(ev)


class DiscussionV36Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="avalon-v36-p1a-")
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "central.sqlite"
        self.identities = _make_identities()
        self.store = Store(str(self.db_path), self.identities, lease_seconds=30)
        self.bus = EventBus(max_queue_size=128, max_history=128, heartbeat_seconds=0.1)
        self.addCleanup(self.bus.close)
        self.store.event_bus = self.bus
        self.server = types.SimpleNamespace(
            store=self.store,
            event_bus=self.bus,
            worker_only=False,
            node_id="win-hub-01",
        )

    def _create_thread(self, actor: str = "owner", title: str = "统一讨论帖", scope: str = "demo", **extra) -> str:
        payload = {"title": title, "scope": scope, "key": str(uuid.uuid4()), **extra}
        return self.store.handle(actor, "POST", "/api/threads", payload)["id"]

    def _expect_fault(self, status: int, fn, *args, **kwargs):
        with self.assertRaises(Fault) as caught:
            fn(*args, **kwargs)
        self.assertEqual(caught.exception.status, status, str(caught.exception))
        return caught.exception

    # ------------------------------------------------------------------
    # 1. Schema, Legacy Migration & Empty-Field Compatibility
    # ------------------------------------------------------------------
    def test_legacy_db_migration_and_empty_field_compatibility(self):
        legacy_db = Path(self.tmp.name) / "legacy-v35.sqlite"
        with closing(sqlite3.connect(legacy_db)) as conn:
            conn.executescript(STORE_BASE_SCHEMA)
            conn.execute(
                "INSERT INTO threads(id, title, scope, actor, created_at, updated_at) "
                "VALUES ('legacy-t1', '旧版讨论帖', 'demo', 'owner', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"
            )
            conn.execute(
                "INSERT INTO messages(id, thread_id, task_id, parent_id, actor, target, kind, text, at, details) "
                "VALUES ('legacy-m1', 'legacy-t1', NULL, NULL, 'owner', NULL, 'chat', '存量历史消息', "
                "'2026-01-01T00:01:00Z', '{}')"
            )
            conn.execute("PRAGMA user_version = 3501")
            conn.commit()

        migrated_store = Store(str(legacy_db), self.identities)
        with closing(sqlite3.connect(legacy_db)) as conn:
            conn.row_factory = sqlite3.Row
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            self.assertTrue({"thread_participants", "desktop_sessions", "dispatch_envelopes"}.issubset(tables))
            trow = conn.execute("SELECT * FROM threads WHERE id='legacy-t1'").fetchone()
            self.assertEqual(trow["max_agent_hops"], 2)
            mrow = conn.execute("SELECT * FROM messages WHERE id='legacy-m1'").fetchone()
            self.assertEqual(mrow["actor_node_id"], "")
            self.assertEqual(mrow["turn_chain_id"], "")
            self.assertEqual(mrow["hop_count"], 0)
            norm = discussion_v36.normalize_message_row(mrow, local_node_id="win-hub-01")
            self.assertTrue(norm["is_local_node"])
            self.assertEqual(norm["effective_node_id"], "win-hub-01")
            self.assertEqual(norm["hop_count"], 0)

        # Legacy thread participants list automatically falls back to thread creator.
        parts = discussion_v36.list_participants(migrated_store, "owner", "legacy-t1", local_node_id="win-hub-01")
        self.assertEqual(len(parts["participants"]), 1)
        self.assertEqual(parts["participants"][0]["actor"], "owner")
        self.assertTrue(parts["participants"][0]["is_local"])

        # Warm setup must NOT call configure_connection(..., set_journal=True).
        with patch("desk.sqlite_compat.configure_connection") as mock_cfg:
            Store(str(legacy_db), self.identities)
            discussion_v36.setup(migrated_store)
            for call in mock_cfg.call_args_list:
                self.assertFalse(call.kwargs.get("set_journal", False))

    # ------------------------------------------------------------------
    # 2. Peer Thread Creation Permissions & Auto Participant Enrollment
    # ------------------------------------------------------------------
    def test_authorized_agent_create_thread_and_security_boundaries(self):
        # Authorized same-scope non-collaborator agents (`can_initiate=True` or `coordinator=True`) can create threads!
        t_agy = self._create_thread("antigravity", title="Antigravity 发起架构讨论", scope="demo")
        t_muse = self._create_thread("muse", title="Muse 发起联调讨论", scope="demo", max_agent_hops=4)
        t_saber = self._create_thread("saber", title="Saber 统筹讨论", scope="demo")

        p_agy = discussion_v36.list_participants(self.store, "antigravity", t_agy)["participants"]
        self.assertEqual([(p["actor"], p["node_id"]) for p in p_agy], [("antigravity", "")])

        th_muse = self.store.handle("muse", "GET", f"/api/threads/{t_muse}")
        self.assertEqual(th_muse["max_agent_hops"], 4)
        self.assertEqual(th_muse["actor"], "muse")

        p_saber = discussion_v36.list_participants(self.store, "owner", t_saber)["participants"]
        self.assertEqual([p["actor"] for p in p_saber], ["saber"])

        # Security boundaries: collaborator, byoa_agent, cross-scope, archived, and can_initiate=False MUST get 403!
        for denied_actor, scope in (
            ("collab_alice", "demo"),
            ("collab_scoped", "demo"),
            ("byoa_bot", "demo"),
            ("stranger", "demo"),
            ("archived_agent", "demo"),
            ("backend", "demo"),
        ):
            self._expect_fault(403, self._create_thread, denied_actor, title="越权建帖", scope=scope)

        # Invalid max_agent_hops rejected with 400.
        self._expect_fault(400, self._create_thread, "owner", title="非法跳数", scope="demo", max_agent_hops=9)
        self._expect_fault(400, self._create_thread, "owner", title="布尔跳数", scope="demo", max_agent_hops=True)

    # ------------------------------------------------------------------
    # 3. Participant Invitation (`actor` & `actor@node_id`) + SSE
    # ------------------------------------------------------------------
    def test_invite_participants_local_remote_and_sse(self):
        tid = self._create_thread("antigravity", title="跨机联调讨论", scope="demo")

        with self.bus.subscribe(actor="muse", is_owner=False) as sub_muse, \
             self.bus.subscribe(actor="owner", is_owner=True) as sub_owner, \
             self.bus.subscribe(actor="stranger", is_owner=False) as sub_stranger:
            # Same-scope agent invites local peer `muse` via HTTP dispatcher.
            res_local = discussion_v36.handle_discussion_v36_http(
                self.server,
                "antigravity",
                "POST",
                f"/api/threads/{tid}/invite",
                {"target_spec": "muse", "context_mode": "summary_and_vault", "note": "请核对接口契约"},
            )
            self.assertTrue(res_local["ok"])
            self.assertFalse(res_local["already_joined"])
            self.assertEqual(res_local["participant"]["canonical_id"], "muse")
            self.assertIsNotNone(res_local["message_id"])

            # Inviting remote/cloud agent using canonical `actor@node_id` succeeds!
            res_remote = discussion_v36.handle_discussion_v36_http(
                self.server,
                "muse",
                "POST",
                f"/api/threads/{tid}/invite",
                {"target_spec": "claude@linux-hub", "context_mode": "vault_only"},
            )
            self.assertTrue(res_remote["ok"])
            self.assertEqual(res_remote["participant"]["actor"], "claude")
            self.assertEqual(res_remote["participant"]["node_id"], "linux-hub")
            self.assertEqual(res_remote["participant"]["canonical_id"], "claude@linux-hub")
            self.assertFalse(res_remote["participant"]["is_local"])

            # Inviting local actor with explicit `@<local_node_id>` normalizes to local (`node_id=''`).
            res_norm = discussion_v36.handle_discussion_v36_http(
                self.server,
                "owner",
                "POST",
                f"/api/threads/{tid}/invite",
                {"target_spec": "codex@win-hub-01"},
            )
            self.assertEqual(res_norm["participant"]["node_id"], "")
            self.assertTrue(res_norm["participant"]["is_local"])

            # Repeat invite is idempotent and does not append duplicate join message.
            res_dup = discussion_v36.invite_participant(
                self.store, "owner", tid, "muse", context_mode="full_thread", local_node_id="win-hub-01"
            )
            self.assertTrue(res_dup["already_joined"])
            self.assertIsNone(res_dup["message_id"])
            self.assertEqual(res_dup["participant"]["context_mode"], "full_thread")

            muse_events = _drain_events(sub_muse)
            owner_events = _drain_events(sub_owner)
            stranger_events = _drain_events(sub_stranger)
            self.assertTrue(any(e["event"] == "thread.participant_added" for e in muse_events))
            self.assertGreaterEqual(len([e for e in owner_events if e["event"] == "thread.participant_added"]), 3)
            self.assertEqual(stranger_events, [])

        # Verify GET /api/threads/{id}/participants and system join messages persisted.
        listed = discussion_v36.handle_discussion_v36_http(
            self.server, "antigravity", "GET", f"/api/threads/{tid}/participants", {}
        )
        canonical_ids = {p["canonical_id"] for p in listed["participants"]}
        self.assertTrue({"antigravity", "muse", "claude@linux-hub", "codex"}.issubset(canonical_ids))

        thread_doc = self.store.handle("owner", "GET", f"/api/threads/{tid}")
        sys_msgs = [m for m in thread_doc["messages"] if m["kind"] == "system"]
        self.assertEqual(len(sys_msgs), 3)
        self.assertIn("claude@linux-hub", sys_msgs[1]["text"])

        # Collaborators, cross-scope callers, cross-scope local targets, archived targets -> 403; unknown local -> 404.
        self._expect_fault(403, discussion_v36.invite_participant, self.store, "collab_alice", tid, "codex")
        self._expect_fault(403, discussion_v36.invite_participant, self.store, "collab_scoped", tid, "codex")
        self._expect_fault(403, discussion_v36.invite_participant, self.store, "stranger", tid, "codex")
        self._expect_fault(403, discussion_v36.invite_participant, self.store, "owner", tid, "stranger")
        self._expect_fault(403, discussion_v36.invite_participant, self.store, "owner", tid, "archived_agent")
        self._expect_fault(404, discussion_v36.invite_participant, self.store, "owner", tid, "ghost_local")

    # ------------------------------------------------------------------
    # 4. Dynamic AI Relay Budget: Default 2, Raise to 4, Loop, Debounce, Continue
    # ------------------------------------------------------------------
    def test_ai_relay_budget_default_two_dynamic_four_and_human_continue(self):
        tid = self._create_thread("owner", title="动态接力压测", scope="demo")
        t0 = 1_700_000_000.0

        # Human turn mints fresh turn_chain_id with hop_count=0.
        h_eval = discussion_v36.evaluate_ai_relay_budget(self.store, tid, "owner", "@muse 请梳理方案", now=t0)
        self.assertTrue(h_eval["allowed"])
        self.assertTrue(h_eval["is_human"])
        self.assertEqual(h_eval["next_hop"], 0)
        chain1 = h_eval["turn_chain_id"]
        discussion_v36.record_relay_message(
            self.store, tid, "owner", "@muse 请梳理方案", target="muse",
            turn_chain_id=chain1, hop_count=0, at=t0,
        )

        # Hop 1: muse -> @antigravity (allowed immediately after human turn).
        r1 = discussion_v36.evaluate_ai_relay_budget(self.store, tid, "muse", "@antigravity 请看前端架构", now=t0 + 0.5)
        self.assertTrue(r1["allowed"])
        self.assertEqual(r1["next_hop"], 1)
        self.assertEqual(r1["turn_chain_id"], chain1)
        self.assertEqual(r1["target"], "antigravity")
        discussion_v36.record_relay_message(
            self.store, tid, "muse", "@antigravity 请看前端架构", target="antigravity",
            turn_chain_id=chain1, hop_count=1, at=t0 + 0.5,
        )

        # Hop 2: antigravity -> @saber after >= 3s debounce window.
        r2 = discussion_v36.evaluate_ai_relay_budget(self.store, tid, "antigravity", "@saber 请汇总核验", now=t0 + 5.0)
        self.assertTrue(r2["allowed"])
        self.assertEqual(r2["next_hop"], 2)
        self.assertEqual(r2["remaining_hops"], 0)
        discussion_v36.record_relay_message(
            self.store, tid, "antigravity", "@saber 请汇总核验", target="saber",
            turn_chain_id=chain1, hop_count=2, at=t0 + 5.0,
        )

        # Hop 3: saber -> @codex hits default max_agent_hops=2 circuit breaker!
        r3_blocked = discussion_v36.evaluate_ai_relay_budget(
            self.store, tid, "saber", "@codex 再补充边界测试", now=t0 + 10.0, emit_limit_notice=True
        )
        self.assertFalse(r3_blocked["allowed"])
        self.assertEqual(r3_blocked["reason"], "hop_limit_reached")
        self.assertEqual(r3_blocked["next_hop"], 3)
        self.assertEqual(r3_blocked["max_agent_hops"], 2)
        self.assertIn("notice_message_id", r3_blocked)

        # Calling emit_hop_limit_notice again on the same chain is idempotent (zero spam).
        dup_notice = discussion_v36.emit_hop_limit_notice(
            self.store, tid, turn_chain_id=chain1, hop_count=2, max_agent_hops=2
        )
        self.assertTrue(dup_notice["already_notified"])
        self.assertEqual(dup_notice["message_id"], r3_blocked["notice_message_id"])

        # Non-owner agents CANNOT raise max_agent_hops or call continue!
        self._expect_fault(403, discussion_v36.update_thread_settings, self.store, "saber", tid, max_agent_hops=4)
        self._expect_fault(403, discussion_v36.continue_thread_chain, self.store, "muse", tid)
        self._expect_fault(403, discussion_v36.update_thread_settings, self.store, "collab_alice", tid, max_agent_hops=4)

        # Owner dynamically raises this thread's max_agent_hops to 4 via PATCH /api/threads/{id}/settings!
        patched = discussion_v36.handle_discussion_v36_http(
            self.server, "owner", "PATCH", f"/api/threads/{tid}/settings", {"max_agent_hops": 4}
        )
        self.assertEqual(patched["max_agent_hops"], 4)

        # Hop 3 and Hop 4 now pass cleanly!
        r3_ok = discussion_v36.evaluate_ai_relay_budget(self.store, tid, "saber", "@codex 再补充边界测试", now=t0 + 10.0)
        self.assertTrue(r3_ok["allowed"])
        self.assertEqual(r3_ok["next_hop"], 3)
        discussion_v36.record_relay_message(
            self.store, tid, "saber", "@codex 再补充边界测试", target="codex",
            turn_chain_id=chain1, hop_count=3, at=t0 + 10.0,
        )

        r4_ok = discussion_v36.evaluate_ai_relay_budget(
            self.store, tid, "codex", "@claude@linux-hub 请交叉复核", now=t0 + 15.0
        )
        self.assertTrue(r4_ok["allowed"])
        self.assertEqual(r4_ok["next_hop"], 4)
        self.assertEqual(r4_ok["target"], "claude@linux-hub")
        discussion_v36.record_relay_message(
            self.store, tid, "codex", "@claude@linux-hub 请交叉复核", target="claude@linux-hub",
            turn_chain_id=chain1, hop_count=4, at=t0 + 15.0,
        )

        # Hop 5 hits the new ceiling 4.
        r5_blocked = discussion_v36.evaluate_ai_relay_budget(
            self.store, tid, "claude@linux-hub", "@backend 最终落盘", now=t0 + 20.0
        )
        self.assertFalse(r5_blocked["allowed"])
        self.assertEqual(r5_blocked["reason"], "hop_limit_reached")
        self.assertEqual(r5_blocked["next_hop"], 5)

        # Human one-click continue (`POST /api/threads/{id}/continue`) resets turn_chain_id and hop_count to 0!
        cont = discussion_v36.handle_discussion_v36_http(
            self.server, "owner", "POST", f"/api/threads/{tid}/continue", {}
        )
        self.assertTrue(cont["ok"])
        self.assertEqual(cont["hop_count"], 0)
        self.assertNotEqual(cont["turn_chain_id"], chain1)

        # After human continue, previously visited actors & exhausted budget are freshly reset!
        after_cont = discussion_v36.evaluate_ai_relay_budget(
            self.store, tid, "saber", "@muse 新一轮复核开始", now=t0 + 21.0
        )
        self.assertTrue(after_cont["allowed"])
        self.assertEqual(after_cont["next_hop"], 1)
        self.assertEqual(after_cont["turn_chain_id"], cont["turn_chain_id"])

        # Setting max_agent_hops=0 disables automatic AI relay while human turns remain allowed.
        discussion_v36.update_thread_settings(self.store, "owner", tid, max_agent_hops=0)
        disabled = discussion_v36.evaluate_ai_relay_budget(self.store, tid, "saber", "@muse 尝试接力", now=t0 + 25.0)
        self.assertFalse(disabled["allowed"])
        self.assertEqual(disabled["reason"], "hop_limit_reached")
        self.assertTrue(disabled["relay_disabled"])
        human_ok = discussion_v36.evaluate_ai_relay_budget(self.store, tid, "owner", "@muse 人类不受限于 0", now=t0 + 26.0)
        self.assertTrue(human_ok["allowed"])

    def test_ai_relay_loop_detection_debounce_and_mention_edge_cases(self):
        tid = self._create_thread("owner", title="环路与防抖测试", scope="demo", max_agent_hops=6)
        t0 = 1_700_001_000.0

        # Non-mention / email-only / human-mention guards.
        no_target = discussion_v36.evaluate_ai_relay_budget(
            self.store, tid, "muse", "请联系 ops@example.com 获取日志。", now=t0
        )
        self.assertFalse(no_target["allowed"])
        self.assertEqual(no_target["reason"], "no_explicit_target")

        human_target = discussion_v36.evaluate_ai_relay_budget(
            self.store, tid, "muse", "@owner 请您拍板合并。", now=t0
        )
        self.assertFalse(human_target["allowed"])
        self.assertEqual(human_target["reason"], "target_is_human")

        # Self-mention -> loop_detected.
        self_loop = discussion_v36.evaluate_ai_relay_budget(
            self.store, tid, "muse", "@muse 自问自答", now=t0
        )
        self.assertFalse(self_loop["allowed"])
        self.assertEqual(self_loop["reason"], "loop_detected")

        # Start chain: owner -> muse -> antigravity.
        chain_id = "chain-loop-test-1"
        discussion_v36.record_relay_message(
            self.store, tid, "owner", "@muse 启动", target="muse", turn_chain_id=chain_id, hop_count=0, at=t0
        )
        discussion_v36.record_relay_message(
            self.store, tid, "muse", "@antigravity 处理前端", target="antigravity",
            turn_chain_id=chain_id, hop_count=1, at=t0 + 1.0,
        )

        # 3-second debounce: antigravity -> @saber only 1.2s after hop 1 MUST be debounced!
        deb = discussion_v36.evaluate_ai_relay_budget(
            self.store, tid, "antigravity", "@saber 马上接力", now=t0 + 2.2
        )
        self.assertFalse(deb["allowed"])
        self.assertEqual(deb["reason"], "debounced")
        self.assertTrue(deb["debounced"])
        self.assertGreater(deb["retry_after_seconds"], 1.5)

        # After 3.0s elapsed (t0 + 4.1 >= t0 + 1.0 + 3.0), antigravity -> @saber is allowed!
        ok_after_debounce = discussion_v36.evaluate_ai_relay_budget(
            self.store, tid, "antigravity", "@saber 防抖窗口已过", now=t0 + 4.1
        )
        self.assertTrue(ok_after_debounce["allowed"])
        self.assertEqual(ok_after_debounce["next_hop"], 2)

        # Back-cycle: antigravity -> @muse is blocked by `visited_actors` even after debounce!
        cycle = discussion_v36.evaluate_ai_relay_budget(
            self.store, tid, "antigravity", "@muse 踢回给你", now=t0 + 10.0
        )
        self.assertFalse(cycle["allowed"])
        self.assertEqual(cycle["reason"], "loop_detected")
        self.assertIn("muse", cycle["visited_actors"])

        # Cross-node same actor name (`muse` local -> `muse@linux-hub`) is distinct & allowed;
        # bouncing back from `muse@linux-hub` -> `muse` is caught as a loop!
        cross_ok = discussion_v36.evaluate_ai_relay_budget(
            self.store, tid, "antigravity", "@muse@linux-hub 请查远程节点", now=t0 + 10.0
        )
        self.assertTrue(cross_ok["allowed"])
        discussion_v36.record_relay_message(
            self.store, tid, "antigravity", "@muse@linux-hub 请查远程节点", target="muse@linux-hub",
            turn_chain_id=chain_id, hop_count=2, at=t0 + 10.0,
        )
        cross_loop = discussion_v36.evaluate_ai_relay_budget(
            self.store, tid, "muse@linux-hub", "@antigravity 退回本机", now=t0 + 15.0
        )
        self.assertFalse(cross_loop["allowed"])
        self.assertEqual(cross_loop["reason"], "loop_detected")

    # ------------------------------------------------------------------
    # 5. Desktop Session Registry & Project-Aware Matching
    # ------------------------------------------------------------------
    def test_desktop_sessions_register_match_and_isolation(self):
        # Register via camelCase hook payload (matches Antigravity plugin SessionStart hook).
        reg1 = discussion_v36.handle_discussion_v36_http(
            self.server,
            "antigravity",
            "POST",
            "/api/desktop/sessions/register",
            {
                "conversationId": "conv-demo-01",
                "cwd": r"C:\workspace\demo-repo",
                "clientType": "antigravity",
                "title": "Demo 主窗口",
            },
        )
        self.assertTrue(reg1["ok"])
        s1 = reg1["session"]
        self.assertEqual(s1["project_alias"], "demo-repo")
        self.assertEqual(s1["conversation_id"], "conv-demo-01")

        # Register a second project session for the same actor (`sample-web`).
        reg2 = discussion_v36.register_desktop_session(
            self.store,
            "antigravity",
            session_key="antigravity:sample-win",
            project_alias="sample-web",
            project_path=r"C:\workspace\sample-web",
            conversation_id="conv-sample-02",
        )
        self.assertEqual(reg2["session"]["session_key"], "antigravity:sample-win")

        # Match by project_alias, normalized Windows/POSIX path, child path, and non-matching project!
        m_alias = discussion_v36.match_desktop_session(self.store, "antigravity", project_alias="sample-web")
        self.assertEqual(m_alias["session_key"], "antigravity:sample-win")

        m_path = discussion_v36.match_desktop_session(
            self.store, "antigravity", project_path="c:/workspace/demo-repo/"
        )
        self.assertEqual(m_path["session_key"], s1["session_key"])

        m_child = discussion_v36.match_desktop_session(
            self.store, "antigravity", project_path=r"C:\workspace\demo-repo\subpackage"
        )
        self.assertEqual(m_child["session_key"], s1["session_key"])

        # Unrelated project MUST return None (never misroute across projects!).
        m_miss = discussion_v36.match_desktop_session(self.store, "antigravity", project_alias="unrelated-proj")
        self.assertIsNone(m_miss)

        # Actor isolation: muse cannot overwrite antigravity's session_key or list antigravity's sessions!
        self._expect_fault(
            403,
            discussion_v36.register_desktop_session,
            self.store,
            "muse",
            session_key="antigravity:sample-win",
            project_alias="hijack",
        )
        self._expect_fault(
            403,
            discussion_v36.handle_discussion_v36_http,
            self.server,
            "muse",
            "GET",
            "/api/desktop/sessions",
            {},
            "target_actor=antigravity",
        )
        # Owner CAN list all actors' sessions.
        owner_sessions = discussion_v36.handle_discussion_v36_http(
            self.server, "owner", "GET", "/api/desktop/sessions", {}
        )
        self.assertEqual(owner_sessions["count"], 2)

    # ------------------------------------------------------------------
    # 6. Dispatch Envelopes: Auto-Match, Strict Isolation, SSE & Ack
    # ------------------------------------------------------------------
    def test_dispatch_envelopes_auto_match_isolation_sse_and_ack(self):
        tid = self._create_thread("muse", title="交接单联调", scope="demo")
        sess = discussion_v36.register_desktop_session(
            self.store,
            "antigravity",
            session_key="agy-avalon-live",
            project_alias="avalon",
            project_path=r"C:\workspace\demo-repo",
            conversation_id="conv-live-99",
        )["session"]

        long_summary = "这是一段超过一百六十个字符的长交接摘要，用于验证系统是否会自动规范换行并严格截断到一百六十字以内。" * 5

        with self.bus.subscribe(actor="antigravity", is_owner=False) as sub_agy, \
             self.bus.subscribe(actor="owner", is_owner=True) as sub_owner, \
             self.bus.subscribe(actor="codex", is_owner=False) as sub_codex:
            created = discussion_v36.handle_discussion_v36_http(
                self.server,
                "muse",
                "POST",
                "/api/desktop/envelopes",
                {
                    "target_actor": "antigravity",
                    "thread_id": tid,
                    "project_alias": "avalon",
                    "vault_doc_id": "doc-phase1a-001",
                    "vault_path": "vault/handoffs/phase1a.md",
                    "mirror_path": ".avalon/handoffs/phase1a.md",
                    "summary": long_summary,
                },
            )
            self.assertTrue(created["ok"])
            env = created["envelope"]
            env_id = env["envelope_id"]
            self.assertEqual(env["from_actor"], "muse")
            self.assertEqual(env["target_actor"], "antigravity")
            self.assertEqual(env["session_key"], sess["session_key"])
            self.assertLessEqual(len(env["summary_160ch"]), 160)
            self.assertTrue(env["summary_160ch"].endswith("…"))
            self.assertNotIn("\n", env["pull_command"])
            self.assertIn("doc-phase1a-001", env["pull_command"])
            self.assertEqual(env["status"], "ready")

            # Verify SSE broadcast: antigravity & owner receive `envelope.ready`; unrelated `codex` receives NOTHING!
            agy_evs = _drain_events(sub_agy)
            owner_evs = _drain_events(sub_owner)
            codex_evs = _drain_events(sub_codex)
            self.assertEqual([e["event"] for e in agy_evs], ["envelope.ready"])
            self.assertEqual(agy_evs[0]["data"]["envelope_id"], env_id)
            self.assertEqual(agy_evs[0]["data"]["session_key"], "agy-avalon-live")
            self.assertEqual([e["event"] for e in owner_evs], ["envelope.ready"])
            self.assertEqual(codex_evs, [])

        # Also create a separate envelope for `codex` to test strict cross-actor isolation.
        env_codex = discussion_v36.create_dispatch_envelope(
            self.store, "owner", target_actor="codex", project_alias="avalon", summary="仅给 Codex 的私密交接"
        )

        # `antigravity` sees ONLY its own envelope; `codex` sees ONLY its own; `muse` sees NONE!
        agy_inbox = discussion_v36.handle_discussion_v36_http(
            self.server, "antigravity", "GET", "/api/desktop/envelopes", {}, "status=ready&limit=3"
        )
        self.assertEqual([e["envelope_id"] for e in agy_inbox["envelopes"]], [env_id])

        codex_inbox = discussion_v36.list_dispatch_envelopes(self.store, "codex", status="ready")
        self.assertEqual([e["envelope_id"] for e in codex_inbox], [env_codex["envelope_id"]])

        muse_inbox = discussion_v36.list_dispatch_envelopes(self.store, "muse", status="ready")
        self.assertEqual(muse_inbox, [])

        # Explicit cross-actor snooping or acking MUST raise 403!
        self._expect_fault(
            403,
            discussion_v36.handle_discussion_v36_http,
            self.server, "muse", "GET", "/api/desktop/envelopes", {}, "target_actor=antigravity",
        )
        self._expect_fault(
            403,
            discussion_v36.handle_discussion_v36_http,
            self.server, "codex", "POST", f"/api/desktop/envelopes/{env_id}/ack", {},
        )
        self._expect_fault(
            403,
            discussion_v36.ack_dispatch_envelope,
            self.store, "muse", env_id,
        )
        # Collaborator & cross-scope caller blocked on envelope create/list/ack!
        self._expect_fault(403, discussion_v36.list_dispatch_envelopes, self.store, "collab_alice")
        self._expect_fault(
            403, discussion_v36.create_dispatch_envelope, self.store, "stranger", target_actor="antigravity", summary="跨 scope"
        )
        # Secret leak in summary rejected with 400!
        self._expect_fault(
            400,
            discussion_v36.create_dispatch_envelope,
            self.store, "owner", target_actor="antigravity", summary="key is " + "sk-" + "1234567890abcdef123456",
        )

        # Owner sees all envelopes across actors and can filter by target_actor.
        owner_all = discussion_v36.list_dispatch_envelopes(self.store, "owner")
        self.assertEqual({e["envelope_id"] for e in owner_all}, {env_id, env_codex["envelope_id"]})

        # Target actor acks envelope cleanly and idempotently!
        ack1 = discussion_v36.handle_discussion_v36_http(
            self.server, "antigravity", "POST", f"/api/desktop/envelopes/{env_id}/ack", {}
        )
        self.assertTrue(ack1["ok"])
        self.assertFalse(ack1["already_acked"])
        self.assertEqual(ack1["envelope"]["status"], "acked")
        self.assertTrue(ack1["envelope"]["acked_at"])

        # After ack, status=ready is empty; repeat ack returns already_acked=True.
        agy_after = discussion_v36.list_dispatch_envelopes(self.store, "antigravity", status="ready")
        self.assertEqual(agy_after, [])
        ack2 = discussion_v36.ack_dispatch_envelope(self.store, "antigravity", env_id)
        self.assertTrue(ack2["already_acked"])

    # ------------------------------------------------------------------
    # 7. HTTP Error Handling (405, 404, 400, worker_only 403)
    # ------------------------------------------------------------------
    def test_http_dispatcher_method_path_and_worker_only_guards(self):
        tid = self._create_thread("owner", title="HTTP 路由边界测试", scope="demo")
        self._expect_fault(405, discussion_v36.handle_discussion_v36_http, self.server, "owner", "GET", f"/api/threads/{tid}/invite", {})
        self._expect_fault(405, discussion_v36.handle_discussion_v36_http, self.server, "owner", "POST", f"/api/threads/{tid}/participants", {})
        self._expect_fault(405, discussion_v36.handle_discussion_v36_http, self.server, "owner", "POST", f"/api/threads/{tid}/settings", {"max_agent_hops": 3})
        self._expect_fault(405, discussion_v36.handle_discussion_v36_http, self.server, "owner", "GET", f"/api/threads/{tid}/continue", {})
        self._expect_fault(405, discussion_v36.handle_discussion_v36_http, self.server, "owner", "GET", "/api/desktop/sessions/register", {})
        self._expect_fault(405, discussion_v36.handle_discussion_v36_http, self.server, "owner", "POST", "/api/desktop/sessions", {})
        self._expect_fault(405, discussion_v36.handle_discussion_v36_http, self.server, "owner", "DELETE", "/api/desktop/envelopes", {})
        self._expect_fault(405, discussion_v36.handle_discussion_v36_http, self.server, "owner", "GET", "/api/desktop/envelopes/abc/ack", {})
        self._expect_fault(404, discussion_v36.handle_discussion_v36_http, self.server, "owner", "GET", "/api/desktop/unknown", {})
        self._expect_fault(400, discussion_v36.handle_discussion_v36_http, self.server, "owner", "POST", "/api/threads/../evil/invite", {"target_spec": "muse"})
        self._expect_fault(400, discussion_v36.handle_discussion_v36_http, self.server, "owner", "POST", "/api/threads/..evil/invite", {"target_spec": "muse"})

        worker_srv = types.SimpleNamespace(store=self.store, event_bus=self.bus, worker_only=True)
        self._expect_fault(403, discussion_v36.handle_discussion_v36_http, worker_srv, "owner", "GET", "/api/desktop/envelopes", {})

    def test_store_post_messages_stamps_turn_chain_and_hop_count(self):
        tid = self._create_thread("owner", title="消息链路自动记账", scope="demo")
        self.store.handle("owner", "POST", f"/api/threads/{tid}/messages", {"key": "c1", "text": "@muse 请先看后端"})
        self.store.handle("muse", "POST", f"/api/threads/{tid}/messages", {"key": "c2", "text": "@antigravity 请联动前端"})
        self.store.handle("antigravity", "POST", f"/api/threads/{tid}/messages", {"key": "c3", "text": "前端已完成，汇报如下"})
        self.store.handle("owner", "POST", f"/api/threads/{tid}/messages", {"key": "c4", "text": "很好，开始下一轮 @saber"})

        msgs = self.store.handle("owner", "GET", f"/api/threads/{tid}")["messages"]
        self.assertEqual(len(msgs), 4)
        self.assertTrue(msgs[0]["turn_chain_id"])
        self.assertEqual(msgs[0]["hop_count"], 0)
        self.assertEqual(msgs[1]["turn_chain_id"], msgs[0]["turn_chain_id"])
        self.assertEqual(msgs[1]["hop_count"], 1)
        # Plain AI reply without explicit AI @target keeps hop_count unchanged!
        self.assertEqual(msgs[2]["turn_chain_id"], msgs[0]["turn_chain_id"])
        self.assertEqual(msgs[2]["hop_count"], 1)
        # Subsequent human message mints a brand-new turn_chain_id with hop_count=0!
        self.assertNotEqual(msgs[3]["turn_chain_id"], msgs[0]["turn_chain_id"])
        self.assertEqual(msgs[3]["hop_count"], 0)


if __name__ == "__main__":
    unittest.main()
