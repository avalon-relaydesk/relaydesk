"""Comprehensive tests for Avalon Multi-Human + Multi-Agent Roundtable security, migration, orchestration & sign-off."""
from contextlib import closing
from http.client import HTTPResponse, HTTPSConnection
from http.server import ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import sqlite3
import ssl
import stat
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
from urllib import error, request

from desk import event_bus, member_registry, roundtable
from desk.admin import add_byoa_agent, add_collaborator, init, revoke_actor_identity
from desk.handoff_mcp import init_actor
from desk.mobile import MobileRelay, settings as mobile_settings
from desk.owner import ensure_explicit_owner, installation_owner, owner_id
from desk.roundtable_orchestrator import CallableDriver, LocalCLIDriver, MockDriver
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
    got = []
    while True:
        ev = sub.get(timeout=0.05)
        if ev is None:
            break
        got.append(ev)
    return got


def _init_temp_git_repo(root: Path, name="avalon-core") -> Path:
    repo = root / name
    repo.mkdir(parents=True, exist_ok=True)
    (repo / "README.md").write_text("# Demo Repo\n", encoding="utf-8")
    env = {
        "PATH": os.environ.get("PATH", ""),
        "GIT_AUTHOR_NAME": "Avalon Test",
        "GIT_AUTHOR_EMAIL": "test@example.invalid",
        "GIT_COMMITTER_NAME": "Avalon Test",
        "GIT_COMMITTER_EMAIL": "test@example.invalid",
    }
    subprocess.run(["git", "-C", str(repo), "init", "-q"], env=env, check=True)
    subprocess.run(["git", "-C", str(repo), "add", "."], env=env, check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "initial commit"], env=env, check=True)
    return repo


class _HTTPBuffer:
    def __init__(self, message: bytes):
        self.input = io.BytesIO(message)
        self.output = io.BytesIO()

    def makefile(self, mode, *args):
        return self.input

    def sendall(self, data: bytes):
        self.output.write(data)

    def settimeout(self, value):
        pass


class OwnerBackfillAndIdentityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name) / ".relay"
        init(self.state, seed_demo=True)

    def tearDown(self):
        self.tmp.cleanup()

    def test_ensure_explicit_owner_backfills_legacy_and_prevents_collapse(self):
        ident_path = self.state / "identities.json"
        data = json.loads(ident_path.read_text(encoding="utf-8"))
        # Simulate legacy single-user installation lacking is_owner.
        data["owner"].pop("is_owner", None)
        ident_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        self.assertEqual(owner_id(data), "owner")

        # Backfill is atomic and idempotent.
        backfilled = ensure_explicit_owner(self.state)
        self.assertEqual(backfilled, "owner")
        after = json.loads(ident_path.read_text(encoding="utf-8"))
        self.assertTrue(after["owner"].get("is_owner") is True)
        self.assertEqual(ensure_explicit_owner(self.state), "owner")

        # Reset back to legacy (no is_owner) and verify add_collaborator protects owner_id automatically!
        after["owner"].pop("is_owner", None)
        ident_path.write_text(json.dumps(after, ensure_ascii=False, indent=2), encoding="utf-8")

        add_collaborator(self.state, "aaa-alice", name="Alice", location="Remote")
        identities = json.loads(ident_path.read_text(encoding="utf-8"))
        self.assertTrue(identities["owner"]["is_owner"] is True)
        self.assertFalse(identities["aaa-alice"]["is_owner"])
        self.assertEqual(identities["aaa-alice"]["role"], "user")
        self.assertEqual(identities["aaa-alice"]["member_kind"], "collaborator")
        self.assertEqual(identities["aaa-alice"]["scopes"], [])
        self.assertEqual(owner_id(identities), "owner")
        self.assertEqual(installation_owner(self.state), "owner")

        tok_file = self.state / "tokens" / "aaa-alice"
        self.assertTrue(tok_file.is_file())
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(tok_file.stat().st_mode), 0o600)

        # Verify MemberRegistry._default_scopes prefers is_owner=True even when collaborator sorts first.
        reg = member_registry.MemberRegistry(self.state / "central.sqlite", state_dir=self.state)
        custom_ids = {
            "aaa-alice": identities["aaa-alice"],
            "owner": {**identities["owner"], "scopes": ["owner-private-scope"]},
        }
        scopes = reg._default_scopes(custom_ids)
        self.assertEqual(scopes, ["owner-private-scope"])

        # Verify add_byoa_agent & revoke_actor_identity.
        add_byoa_agent(self.state, "alice-codex", name="Alice Codex", principal_actor="aaa-alice")
        identities = json.loads(ident_path.read_text(encoding="utf-8"))
        self.assertEqual(identities["alice-codex"]["role"], "agent")
        self.assertEqual(identities["alice-codex"]["member_kind"], "byoa_agent")
        self.assertEqual(identities["alice-codex"]["principal_actor"], "aaa-alice")
        self.assertEqual(identities["alice-codex"]["scopes"], [])

        revoke_actor_identity(self.state, "aaa-alice")
        identities = json.loads(ident_path.read_text(encoding="utf-8"))
        self.assertFalse(identities["aaa-alice"].get("token_hash"))
        self.assertFalse(tok_file.exists())


class SafeSchemaMigrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name) / ".relay"
        init(self.state, seed_demo=True)
        add_collaborator(self.state, "alice", name="Alice")
        self.relay = Relay(("127.0.0.1", 0), self.state)
        self.thread = threading.Thread(target=self.relay.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.relay.server_port}"
        self.owner = Client(self.url, (self.state / "tokens/owner").read_text(encoding="utf-8").strip())

    def tearDown(self):
        self.relay.shutdown()
        self.thread.join(timeout=5)
        self.relay.server_close()
        self.tmp.cleanup()

    def _seed_v1_tables_with_reply_to(self, legacy_rt_id: str, t1_id: str, t2_id: str):
        db_path = self.state / "central.sqlite"
        with closing(sqlite3.connect(db_path)) as conn:
            conn.execute("PRAGMA foreign_keys = OFF")
            conn.executescript("""
                DROP TABLE IF EXISTS roundtable_signoffs;
                DROP TABLE IF EXISTS roundtable_compactions;
                DROP TABLE IF EXISTS roundtable_context_cards;
                DROP TABLE IF EXISTS roundtable_invites;
                DROP TABLE IF EXISTS roundtable_batches;
                DROP TABLE IF EXISTS roundtable_verifications;
                DROP TABLE IF EXISTS roundtable_links;
                DROP TABLE IF EXISTS roundtable_turns;
                DROP TABLE IF EXISTS roundtable_participants;
                DROP TABLE IF EXISTS roundtables;
                CREATE TABLE roundtables (
                    id TEXT PRIMARY KEY,
                    scope TEXT NOT NULL,
                    topic TEXT NOT NULL,
                    moderator TEXT NOT NULL,
                    materials_json TEXT NOT NULL,
                    status TEXT NOT NULL CHECK (status IN ('open', 'paused', 'converged', 'closed')),
                    next_speaker TEXT,
                    round_number INTEGER NOT NULL DEFAULT 1,
                    conclusion_json TEXT,
                    request_key TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    concluded_at TEXT,
                    UNIQUE(moderator, request_key)
                );
                CREATE TABLE roundtable_participants (
                    roundtable_id TEXT NOT NULL REFERENCES roundtables(id),
                    actor TEXT NOT NULL,
                    seat INTEGER NOT NULL,
                    role TEXT NOT NULL CHECK (role IN ('moderator', 'participant')),
                    added_at TEXT NOT NULL,
                    PRIMARY KEY(roundtable_id, actor)
                );
                CREATE TABLE roundtable_turns (
                    id TEXT PRIMARY KEY,
                    roundtable_id TEXT NOT NULL REFERENCES roundtables(id),
                    seq INTEGER NOT NULL,
                    round_number INTEGER NOT NULL,
                    actor TEXT NOT NULL,
                    role TEXT NOT NULL CHECK (role IN ('moderator', 'participant')),
                    stance TEXT NOT NULL,
                    text TEXT NOT NULL,
                    reply_to TEXT REFERENCES roundtable_turns(id),
                    request_key TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    UNIQUE(roundtable_id, actor, request_key)
                );
            """)
            conn.execute("PRAGMA foreign_keys = ON")
            now = "2026-12-04T00:00:00.000000Z"
            conn.execute(
                "INSERT INTO roundtables VALUES (?,?,?,?,?,'open','backend',1,NULL,?,?,?,NULL)",
                (legacy_rt_id, "demo", "历史 V1 含自引用 reply_to 迁移测试", "owner", "[]", f"k-{legacy_rt_id}", now, now),
            )
            conn.execute(
                "INSERT INTO roundtable_participants VALUES (?, 'owner', 0, 'moderator', ?)",
                (legacy_rt_id, now),
            )
            conn.execute(
                "INSERT INTO roundtable_participants VALUES (?, 'backend', 1, 'participant', ?)",
                (legacy_rt_id, now),
            )
            conn.execute(
                "INSERT INTO roundtable_turns VALUES (?,?,1,1,'backend','participant','proposal','首条发言',NULL,'tk1',?)",
                (t1_id, legacy_rt_id, now),
            )
            # Live non-null self-referencing reply_to -> tests PRAGMA foreign_keys=OFF outside transaction!
            conn.execute(
                "INSERT INTO roundtable_turns VALUES (?,?,2,1,'owner','moderator','analysis','回复首条发言',?,'tk2',?)",
                (t2_id, legacy_rt_id, t1_id, now),
            )
            conn.commit()

    def test_v1_to_v3_migration_preserves_reply_to_fk_clean_and_midprocess_rebuild(self):
        rt_id_1 = "-".join(["aaaaaaaa", "1111", "4222", "8333", "444444444444"])
        t1_id = "-".join(["bbbbbbbb", "1111", "4222", "8333", "000000000001"])
        t2_id = "-".join(["bbbbbbbb", "1111", "4222", "8333", "000000000002"])
        self._seed_v1_tables_with_reply_to(rt_id_1, t1_id, t2_id)

        # Trigger migration via live HTTP request on Relay (which has PRAGMA foreign_keys=ON globally).
        migrated = self.owner.call(f"/api/roundtables/{rt_id_1}")
        self.assertEqual(migrated["topic"], "历史 V1 含自引用 reply_to 迁移测试")
        self.assertEqual(len(migrated["turns"]), 2)
        self.assertEqual(migrated["turns"][1]["reply_to"], t1_id)

        with closing(self.relay.store._connect()) as conn:
            self.assertEqual(conn.execute("PRAGMA foreign_keys").fetchone()[0], 1)
            self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            self.assertTrue({
                "roundtable_invites",
                "roundtable_context_cards",
                "roundtable_compactions",
                "roundtable_signoffs",
            } <= tables)

        # Invite human alice into migrated roundtable to verify 'human' role CHECK constraint is active.
        invited = self.owner.call(f"/api/roundtables/{rt_id_1}/participants", {"actor": "alice", "role": "human"})
        self.assertTrue(any(p["actor"] == "alice" and p["role"] == "human" for p in invited["participants"]))

        # Mid-process V1 rebuild: recreate V1 tables again on the SAME live Relay and verify re-migration still runs!
        rt_id_2 = "-".join(["cccccccc", "1111", "4222", "8333", "555555555555"])
        t3_id = "-".join(["dddddddd", "1111", "4222", "8333", "000000000003"])
        t4_id = "-".join(["dddddddd", "1111", "4222", "8333", "000000000004"])
        self._seed_v1_tables_with_reply_to(rt_id_2, t3_id, t4_id)

        remigrated = self.owner.call(f"/api/roundtables/{rt_id_2}")
        self.assertEqual(remigrated["id"], rt_id_2)
        self.assertEqual(remigrated["turns"][1]["reply_to"], t3_id)
        with closing(self.relay.store._connect()) as conn:
            self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])


class MultiHumanRoundtableTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name) / ".relay"
        init(self.state, seed_demo=True)
        init_actor(self.state, "antigravity", name="Antigravity", location="Linux", scopes=["demo"])
        add_collaborator(self.state, "alice", name="Alice", location="Partner A")
        add_collaborator(self.state, "bob", name="Bob", location="Partner B")
        add_collaborator(self.state, "carol", name="Carol", location="Partner C")
        add_byoa_agent(self.state, "alice-codex", name="Alice Codex", principal_actor="alice", location="Alice Host")

        self.relay = Relay(("127.0.0.1", 0), self.state)
        self.thread = threading.Thread(target=self.relay.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.relay.server_port}"

        self.owner_tok = (self.state / "tokens/owner").read_text(encoding="utf-8").strip()
        self.alice_tok = (self.state / "tokens/alice").read_text(encoding="utf-8").strip()
        self.bob_tok = (self.state / "tokens/bob").read_text(encoding="utf-8").strip()
        self.carol_tok = (self.state / "tokens/carol").read_text(encoding="utf-8").strip()
        self.backend_tok = (self.state / "tokens/backend").read_text(encoding="utf-8").strip()

        self.owner = Client(self.url, self.owner_tok)
        self.alice = Client(self.url, self.alice_tok)
        self.bob = Client(self.url, self.bob_tok)
        self.carol = Client(self.url, self.carol_tok)
        self.backend = Client(self.url, self.backend_tok)
        self.expert = Client(self.url, (self.state / "tokens/expert").read_text(encoding="utf-8").strip())
        self.agy = Client(self.url, (self.state / "tokens/antigravity").read_text(encoding="utf-8").strip())

    def tearDown(self):
        self.relay.shutdown()
        self.thread.join(timeout=5)
        self.relay.server_close()
        self.tmp.cleanup()

    def _setup_catalog_and_memory(self, alias="avalon-core"):
        repo = _init_temp_git_repo(Path(self.tmp.name), alias)
        handoff_dir = self.state / "handoff"
        handoff_dir.mkdir(parents=True, exist_ok=True)
        catalog = handoff_dir / "linux-projects.json"
        catalog.write_text(
            json.dumps({
                "projects": [{"scope": "demo", "alias": alias, "hints": ["core"], "path": str(repo)}],
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        self.owner.call("/api/handoffs", {
            "to_actor": "backend",
            "project": alias,
            "goal": "记录宿主私有项目记忆",
            "gave": [{"kind": "architecture", "summary": "HOST_ONLY_PROJECT_MEMORY_TOKEN_991", "ref": "desk/server.py"}],
            "withheld": [],
            "storage_scope": "project",
            "key": f"mem-{alias}",
        })
        return repo, catalog

    def test_room_scoped_zero_trust_isolation_and_sse_fencing(self):
        self._setup_catalog_and_memory("avalon-core")

        # Owner creates private thread, private handoff, RT1 (with alice), and RT2 (with bob only).
        thread = self.owner.call("/api/threads", {"title": "机主私人原帖", "scope": "demo", "key": "owner-th-1"})
        tid = thread["id"]
        rt1 = self.owner.call("/api/roundtables", {
            "topic": "Alice 受邀圆桌",
            "visibility": "multi_human",
            "humans": ["alice"],
            "participants": ["backend"],
            "key": "zt-rt-1",
        })
        rt2 = self.owner.call("/api/roundtables", {
            "topic": "Bob 专属圆桌（Alice 未受邀）",
            "visibility": "multi_human",
            "humans": ["bob"],
            "participants": ["expert"],
            "key": "zt-rt-2",
        })

        # 1. /api/me capability flags for collaborator vs owner.
        alice_me = self.alice.call("/api/me")
        self.assertTrue(alice_me.get("is_collaborator"))
        self.assertTrue(alice_me["features"]["roundtable_only"])
        self.assertFalse(alice_me["features"]["threads"])
        self.assertFalse(alice_me["features"]["activity"])
        self.assertFalse(alice_me["features"]["project_memory"])

        # 2. Alice (scopes: []) reads & writes invited RT1 cleanly.
        self.assertEqual([r["id"] for r in self.alice.call("/api/roundtables")["roundtables"]], [rt1["id"]])
        rt1_alice = self.alice.call(f"/api/roundtables/{rt1['id']}")
        self.assertEqual(rt1_alice["id"], rt1["id"])
        posted = self.alice.call(f"/api/roundtables/{rt1['id']}/turns", {
            "text": "Alice 在受邀圆桌自由发言。",
            "stance": "analysis",
            "key": "alice-rt1-turn",
        })
        self.assertEqual(posted["turns"][-1]["role"], "human")

        # 3. Zero leak on /api/threads, /api/threads/{id}, /api/activity, /api/project-memory, uninvited RT2.
        self.assertEqual(self.alice.call("/api/threads"), {"threads": []})
        with self.assertRaises(RemoteError) as th_deny:
            self.alice.call(f"/api/threads/{tid}")
        self.assertEqual(th_deny.exception.status, 403)

        act = self.alice.call("/api/activity")
        self.assertEqual(act["events"], [])

        try:
            pm = self.alice.call("/api/project-memory")
            self.assertEqual(pm.get("items", pm.get("entries", pm.get("memory", []))), [])
        except RemoteError as exc:
            self.assertEqual(exc.status, 403)

        with self.assertRaises(RemoteError) as rt2_read:
            self.alice.call(f"/api/roundtables/{rt2['id']}")
        self.assertEqual(rt2_read.exception.status, 403)

        with self.assertRaises(RemoteError) as rt2_write:
            self.alice.call(f"/api/roundtables/{rt2['id']}/turns", {"text": "越权发言", "key": "sneak"})
        self.assertEqual(rt2_write.exception.status, 403)

        # 4. Collaborator blocked (403) from creating threads, dispatching, and creating roundtables on Hub!
        for route, payload in [
            ("/api/threads", {"title": "私建原帖", "scope": "demo", "key": "bad-th"}),
            ("/api/dispatch", {"thread_id": tid, "target": "backend", "question": "越权派单", "key": "bad-dp"}),
            ("/api/roundtables", {"topic": "协作者私建圆桌", "visibility": "multi_human", "participants": ["backend"]}),
        ]:
            with self.assertRaises(RemoteError, msg=f"Expected 403 for {route}") as blocked:
                self.alice.call(route, payload)
            self.assertEqual(blocked.exception.status, 403, f"Expected 403 for {route}")

        # 5. Relay.members(alice) leaks ZERO host private agents / bob / persona_prompt / node_id!
        alice_members = self.relay.members("alice")
        member_ids = {m["id"] for m in alice_members}
        self.assertIn("alice", member_ids)
        self.assertIn("owner", member_ids)
        self.assertIn("backend", member_ids)
        self.assertNotIn("bob", member_ids)
        self.assertNotIn("expert", member_ids)
        self.assertNotIn("antigravity", member_ids)
        for card in alice_members:
            self.assertNotIn("persona_prompt", card)
            self.assertNotIn("node_id", card)

        # 6. SSE fencing: global presence.seen / members.updated are owner_only; roundtable.* enforces strict_actors!
        bus = self.relay.event_bus
        owner_sub = bus.subscribe(actor="owner", is_owner=True)
        alice_sub = bus.subscribe(actor="alice", is_owner=False)
        bob_sub = bus.subscribe(actor="bob", is_owner=False)
        self.addCleanup(owner_sub.close)
        self.addCleanup(alice_sub.close)
        self.addCleanup(bob_sub.close)

        bus.publish("presence.seen", {"actor": "expert", "status": "online"}, owner_only=True)
        bus.publish("members.updated", {"actor": "antigravity"}, owner_only=True)
        self.bob.call(f"/api/roundtables/{rt2['id']}/turns", {"text": "Bob 在 RT2 发言", "key": "bob-rt2-t1"})
        # Strict actors test: even is_owner=True must NOT receive roundtable.* event if omitted from actors!
        bus.publish("roundtable.turn", {"roundtable_id": rt1["id"], "note": "alice-only"}, actors=["alice"], strict_actors=True)

        owner_evs = _drain_bus(owner_sub)
        alice_evs = _drain_bus(alice_sub)
        bob_evs = _drain_bus(bob_sub)

        self.assertIn("presence.seen", [e["event"] for e in owner_evs])
        self.assertIn("members.updated", [e["event"] for e in owner_evs])
        self.assertFalse(any(e["data"].get("note") == "alice-only" for e in owner_evs))

        self.assertNotIn("presence.seen", [e["event"] for e in alice_evs])
        self.assertNotIn("members.updated", [e["event"] for e in alice_evs])
        self.assertFalse(any(e["data"].get("roundtable_id") == rt2["id"] for e in alice_evs))
        self.assertTrue(any(e["data"].get("note") == "alice-only" for e in alice_evs))

        self.assertNotIn("presence.seen", [e["event"] for e in bob_evs])
        self.assertTrue(any(e["data"].get("roundtable_id") == rt2["id"] for e in bob_evs))

    def test_human_free_turns_when_paused_no_round_advance_and_clears_ai_agreement(self):
        rt = self.owner.call("/api/roundtables", {
            "topic": "人类免轮次插话与打断过早共识测试",
            "visibility": "multi_human",
            "humans": ["alice"],
            "participants": ["backend", "expert"],
            "mode": "autonomous",
            "max_rounds": 3,
            "key": "rt-free-human",
        })
        rt_id = rt["id"]
        orig_next = rt["next_speaker"]

        # Pause roundtable -> AI blocked (409), humans still speak freely!
        self.owner.call(f"/api/roundtables/{rt_id}/interject", {"action": "pause", "text": "先由人类讨论", "key": "p1"})
        with self.assertRaises(RemoteError) as ai_blocked:
            self.backend.call(f"/api/roundtables/{rt_id}/turns", {"text": "AI 暂停期禁发", "key": "ai-p-block"})
        self.assertEqual(ai_blocked.exception.status, 409)

        h1 = self.alice.call(f"/api/roundtables/{rt_id}/turns", {
            "text": "Alice 在暂停期间自由发言 1。",
            "stance": "analysis",
            "key": "h-paused-1",
        })
        h2 = self.owner.call(f"/api/roundtables/{rt_id}/turns", {
            "text": "Owner 在暂停期间自由回复 2。",
            "stance": "analysis",
            "key": "h-paused-2",
        })
        self.assertEqual(h1["turns"][-1]["role"], "human")
        self.assertEqual(h2["round_number"], 1)
        self.assertEqual(h2["next_speaker"], orig_next)

        # Resume and verify collaborator human turn clears AI premature seat_agreement!
        self.owner.call(f"/api/roundtables/{rt_id}/interject", {"action": "resume", "key": "r1"})
        seen_calls = []

        def interrupt_driver(actor, seat_role, prompt, ctx):
            seen_calls.append(actor)
            if len(seen_calls) == 1:
                # Seat 1 agrees, then human collaborator alice posts a new question!
                self.alice.call(f"/api/roundtables/{rt_id}/turns", {
                    "text": "等等，关于降级重试阈值还没有明确！",
                    "stance": "question",
                    "key": "alice-interrupt-consensus",
                })
                return {"stance": "agree", "text": "backend 初步同意收敛。", "agree_to_conclude": True}
            return {"stance": "agree", "text": f"{actor} 回应 Alice 阈值疑问后同意收敛。", "agree_to_conclude": True}

        self.relay.roundtable_driver = CallableDriver(interrupt_driver)
        res = self.owner.call(f"/api/roundtables/{rt_id}/orchestrate", {"max_steps": 6})
        self.assertEqual(res["stopped_reason"], "consensus")
        # Because alice's human turn reset seat_agreement after step 1, backend had to re-confirm -> >= 3 steps!
        self.assertGreaterEqual(res["steps_run"], 3)

    def test_command_discuss_sync_async_and_can_command_ai_permission(self):
        rt = self.owner.call("/api/roundtables", {
            "topic": "显式人控指挥 AI 研讨测试",
            "visibility": "multi_human",
            "humans": ["alice"],
            "participants": ["backend", "expert"],
            "key": "rt-cmd-discuss",
        })
        rt_id = rt["id"]

        # Humans chat freely first without triggering AI.
        self.owner.call(f"/api/roundtables/{rt_id}/turns", {"text": "我们先对一下目标接口。", "key": "chat-1"})
        self.alice.call(f"/api/roundtables/{rt_id}/turns", {"text": "希望对比令牌桶与漏桶限流。", "key": "chat-2"})

        prompts_seen = []

        def cmd_driver(actor, seat_role, prompt, ctx):
            prompts_seen.append((actor, prompt))
            return {"stance": "proposal", "text": f"{actor} 完成限流算法分析。", "agree_to_conclude": False}

        self.relay.roundtable_driver = CallableDriver(cmd_driver)

        # Alice without can_command_ai gets 403.
        with self.assertRaises(RemoteError) as denied:
            self.alice.call(f"/api/roundtables/{rt_id}/command-discuss", {
                "directive": "请对比算法",
                "async_run": False,
                "key": "cmd-denied",
            })
        self.assertEqual(denied.exception.status, 403)

        # Owner invokes synchronous command-discuss.
        sync_res = self.owner.call(f"/api/roundtables/{rt_id}/command-discuss", {
            "directive": "请结合前文对比令牌桶与漏桶，各用一段总结。",
            "target_actors": ["backend", "expert"],
            "rounds": 1,
            "async_run": False,
            "key": "cmd-sync-1",
        })
        self.assertGreaterEqual(sync_res.get("steps_run", len(prompts_seen)), 2)
        self.assertTrue(any("希望对比令牌桶与漏桶限流" in p for _, p in prompts_seen))
        self.assertTrue(any("请结合前文对比令牌桶与漏桶" in p for _, p in prompts_seen))

        # Grant alice can_command_ai=1 via PATCH, then run async_run=True!
        _patch_json(self.url, self.owner_tok, f"/api/roundtables/{rt_id}/participants/alice", {"can_command_ai": True})
        before_count = len(prompts_seen)
        async_res = self.alice.call(f"/api/roundtables/{rt_id}/command-discuss", {
            "directive": "再补充并发突发流量下的内存占用。",
            "target_actors": ["backend"],
            "rounds": 1,
            "async_run": True,
            "key": "cmd-async-1",
        })
        self.assertTrue(async_res.get("accepted") or async_res.get("async") or async_res.get("status") in ("running", "queued", "started", "completed", "open"))

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and len(prompts_seen) <= before_count:
            time.sleep(0.05)
        self.assertGreater(len(prompts_seen), before_count, "Async command-discuss should execute backend turn")
        # Wait for the async worker thread to finish persisting the turn before tearDown cleans up central.sqlite.
        expected_turns = len(sync_res.get("roundtable", {}).get("turns", [])) + 1
        while time.monotonic() < deadline:
            rt_now = self.owner.call(f"/api/roundtables/{rt_id}")
            if len(rt_now.get("turns", [])) >= expected_turns and not getattr(self.relay, "_rt_active_runs", None):
                break
            time.sleep(0.05)

    def test_mention_policy_gating_and_agent_to_agent_block(self):
        triggered = []

        def mention_driver(actor, seat_role, prompt, ctx):
            triggered.append(actor)
            return {"stance": "analysis", "text": f"{actor} 响应点名完成。", "agree_to_conclude": False}

        self.relay.roundtable_driver = CallableDriver(mention_driver)

        # 1. moderator_only: alice @backend blocked, owner @backend triggers!
        rt_mod = self.owner.call("/api/roundtables", {
            "topic": "点名策略 moderator_only",
            "visibility": "multi_human",
            "humans": ["alice"],
            "participants": ["backend", "expert"],
            "mention_trigger_policy": "moderator_only",
            "key": "rt-pol-mod",
        })
        self.alice.call(f"/api/roundtables/{rt_mod['id']}/turns", {"text": "@backend 请看下", "key": "m1"})
        time.sleep(0.25)
        self.assertEqual(triggered, [])

        self.owner.call(f"/api/roundtables/{rt_mod['id']}/turns", {"text": "@backend 请主持人点名回答", "key": "m2"})
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline and len(triggered) < 1:
            time.sleep(0.05)
        self.assertEqual(triggered, ["backend"])

        # 2. Agent-to-Agent auto-loop HARD BLOCK: backend @expert MUST NOT auto-trigger expert!
        triggered.clear()
        self.backend.call(f"/api/roundtables/{rt_mod['id']}/turns", {"text": "@expert 请你继续接力", "key": "a2a-block"})
        time.sleep(0.3)
        self.assertEqual(triggered, [], "Agent-to-Agent @mention auto-trigger must be blocked!")

        # 3. allowlisted_humans with budget=1: first @backend triggers, second exceeds budget!
        rt_budget = self.owner.call("/api/roundtables", {
            "topic": "点名策略 allowlisted_humans 预算",
            "visibility": "multi_human",
            "humans": ["alice"],
            "participants": ["backend"],
            "mention_trigger_policy": "allowlisted_humans",
            "mention_budget_per_human": 1,
            "key": "rt-pol-budget",
        })
        self.alice.call(f"/api/roundtables/{rt_budget['id']}/turns", {"text": "@backend 第一次点名", "key": "b1"})
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline and len(triggered) < 1:
            time.sleep(0.05)
        self.assertEqual(triggered, ["backend"])

        self.alice.call(f"/api/roundtables/{rt_budget['id']}/turns", {"text": "@backend 超预算第二次点名", "key": "b2"})
        time.sleep(0.3)
        self.assertEqual(len(triggered), 1, "Second @mention exceeding mention_budget_per_human must NOT trigger!")

        # 4. manual_confirm: emits roundtable.mention_pending_confirm SSE to moderator without burning compute!
        triggered.clear()
        owner_sub = self.relay.event_bus.subscribe(actor="owner", is_owner=True)
        self.addCleanup(owner_sub.close)
        rt_confirm = self.owner.call("/api/roundtables", {
            "topic": "点名策略 manual_confirm",
            "visibility": "multi_human",
            "humans": ["alice"],
            "participants": ["backend"],
            "mention_trigger_policy": "manual_confirm",
            "key": "rt-pol-confirm",
        })
        _drain_bus(owner_sub)
        self.alice.call(f"/api/roundtables/{rt_confirm['id']}/turns", {"text": "@backend 请确认后回答", "key": "c1"})
        time.sleep(0.25)
        self.assertEqual(triggered, [], "manual_confirm must NOT auto-invoke AI driver!")
        ev_names = [e["event"] for e in _drain_bus(owner_sub)]
        self.assertIn("roundtable.mention_pending_confirm", ev_names)

    def test_step_count_round_increment_and_empty_host_local_ai_safety(self):
        # 1. Step-count round increment with 3 AI seats (no modulo tail-jump bug!).
        rt = self.owner.call("/api/roundtables", {
            "topic": "跳轮步数计数防取模早衰测试",
            "visibility": "multi_human",
            "humans": ["alice"],
            "participants": ["backend", "expert", "antigravity"],
            "max_rounds": 4,
            "key": "rt-step-count",
        })
        rt_id = rt["id"]
        # Tail seat (antigravity, index 2) speaks first -> old modulo logic would wrongly jump to round 2 immediately!
        r1 = self.agy.call(f"/api/roundtables/{rt_id}/turns", {"text": "尾席位先发言", "key": "sc-1"})
        self.assertEqual(r1["round_number"], 1, "Single AI turn by tail seat must NOT prematurely jump round_number!")
        r2 = self.backend.call(f"/api/roundtables/{rt_id}/turns", {"text": "首席位发言", "key": "sc-2"})
        self.assertEqual(r2["round_number"], 1)
        r3 = self.expert.call(f"/api/roundtables/{rt_id}/turns", {"text": "中席位发言完成第 1 轮 3 步", "key": "sc-3"})
        self.assertEqual(r3["round_number"], 2, "After 3 active AI turns (len=3), round_number should increment to 2")

        # 2. Empty host_local AI seats (human-only or BYOA-only) must NOT raise IndexError / HTTP 500!
        rt_no_local = self.owner.call("/api/roundtables", {
            "topic": "无宿主机本地 AI 席位安全边界测试",
            "visibility": "multi_human",
            "humans": ["alice"],
            "participants": [
                {"actor": "alice-codex", "seat_role": "engineer", "agent_mode": "byoa_mcp", "principal_actor": "alice"},
            ],
            "key": "rt-no-local",
        })
        res = self.owner.call(f"/api/roundtables/{rt_no_local['id']}/orchestrate", {"max_steps": 3})
        self.assertEqual(res["stopped_reason"], "no_local_ai_seats")
        self.assertEqual(res["steps_run"], 0)
        self.assertFalse(res["consensus_reached"])

        # Pure human multi_human room (participants=[]) also works cleanly without IndexError!
        rt_humans_only = self.owner.call("/api/roundtables", {
            "topic": "纯人类多人圆桌测试",
            "visibility": "multi_human",
            "humans": ["alice"],
            "participants": [],
            "key": "rt-humans-only",
        })
        res_h = self.owner.call(f"/api/roundtables/{rt_humans_only['id']}/orchestrate", {"max_steps": 2})
        self.assertEqual(res_h["stopped_reason"], "no_local_ai_seats")
        self.assertEqual(res_h["steps_run"], 0)

    def test_cli_isolation_profiles_and_zero_share_default_context(self):
        # 1. ISOLATED_CLI_PROFILES argv, env stripping & private tempdir assertions.
        recorded = []

        def fake_runner(argv, **kwargs):
            recorded.append((argv, kwargs))
            payload = json.dumps({"stance": "analysis", "text": "沙箱分析完成。", "agree_to_conclude": True}, ensure_ascii=False)
            return subprocess.CompletedProcess(argv, 0, stdout=payload.encode("utf-8"), stderr=b"")

        def fake_which(exe):
            if exe in {"codex", "claude", "hermes", "agy"}:
                return f"/usr/bin/{exe}"
            return None

        fake_env = {
            **os.environ,
            "RELAY_TOKEN": "should-be-stripped-relay",
            "RELAY_URL": "http://127.0.0.1:8765",
            "FEISHU_APP_SECRET": "should-be-stripped-feishu",
        }
        with patch.dict(os.environ, fake_env, clear=False):
            iso_driver = LocalCLIDriver(timeout=10, isolated=True, which_fn=fake_which, runner=fake_runner)
            iso_driver.generate_turn(actor="backend", seat_role="architect", prompt="test", context={"roundtable_id": "rt-1"})
            iso_driver.generate_turn(actor="claude", seat_role="security", prompt="test", context={"roundtable_id": "rt-1"})
            iso_driver.generate_turn(actor="hermes", seat_role="reviewer", prompt="test", context={"roundtable_id": "rt-1"})

        # Check codex isolated flags + env strip + private tempdir cwd.
        codex_argv, codex_kwargs = recorded[0]
        for expected_flag in (
            "--ignore-user-config",
            "--ignore-rules",
            "shell_tool",
            "apps",
            "hooks",
            "multi_agent",
            "--skip-git-repo-check",
            "--sandbox",
            "read-only",
            "--ephemeral",
        ):
            self.assertIn(expected_flag, codex_argv, f"Missing isolated codex flag {expected_flag}: {codex_argv}")
        self.assertTrue(any("web_search" in arg and "disabled" in arg for arg in codex_argv))
        self.assertNotEqual(Path(codex_kwargs["cwd"]).resolve(), Path.cwd().resolve())
        self.assertNotIn("RELAY_TOKEN", codex_kwargs["env"])
        self.assertNotIn("RELAY_URL", codex_kwargs["env"])
        self.assertNotIn("FEISHU_APP_SECRET", codex_kwargs["env"])

        # Check claude isolated flags (--tools "" --no-session-persistence).
        claude_argv, _ = recorded[1]
        self.assertIn("--tools", claude_argv)
        self.assertIn("", claude_argv)
        self.assertIn("--no-session-persistence", claude_argv)

        # Check hermes isolated flags (--in <private_tempdir>, --ignore-rules, --toolsets "").
        hermes_argv, hermes_kwargs = recorded[2]
        self.assertIn("--ignore-rules", hermes_argv)
        self.assertIn("--toolsets", hermes_argv)
        self.assertIn("--in", hermes_argv)
        self.assertIn(hermes_kwargs["cwd"], hermes_argv)

        # Legacy isolated=False preserves classic codex argv.
        legacy_rec = []
        legacy_driver = LocalCLIDriver(
            timeout=10,
            isolated=False,
            which_fn=fake_which,
            runner=lambda a, **k: (legacy_rec.append(a), subprocess.CompletedProcess(a, 0, stdout=b'{"stance":"analysis","text":"ok","agree_to_conclude":true}', stderr=b""))[1],
        )
        legacy_driver.generate_turn(actor="backend", seat_role="architect", prompt="test", context={})
        self.assertEqual(legacy_rec[0], ["/usr/bin/codex", "exec", "--sandbox", "read-only", "--ephemeral", "-"])

        # 2. Multi-human default share_project_memory=0 & share_host_git=0 zero auto-injection vs owner_only!
        self._setup_catalog_and_memory("avalon-core")
        rt_mh = self.owner.call("/api/roundtables", {
            "topic": "多人室默认零共享宿主上下文测试",
            "visibility": "multi_human",
            "humans": ["alice"],
            "participants": ["backend"],
            "project_bindings": ["avalon-core"],
            "key": "rt-zero-share",
        })
        self.assertEqual(rt_mh["share_project_memory"], 0)
        self.assertEqual(rt_mh["share_host_git"], 0)
        self.assertEqual(rt_mh["project_context"], [])

        captured_prompts = []
        self.relay.roundtable_driver = CallableDriver(
            lambda actor, role, prompt, ctx: (captured_prompts.append(prompt), {"stance": "agree", "text": "ok", "agree_to_conclude": True})[1]
        )
        self.owner.call(f"/api/roundtables/{rt_mh['id']}/orchestrate", {"max_steps": 1})
        self.assertEqual(len(captured_prompts), 1)
        self.assertNotIn("HOST_ONLY_PROJECT_MEMORY_TOKEN_991", captured_prompts[0])
        self.assertNotIn("initial commit", captured_prompts[0])

        # Legacy owner_only still auto-injects project_memory!
        rt_single = self.owner.call("/api/roundtables", {
            "topic": "单人老圆桌保留自动注入测试",
            "participants": ["backend"],
            "project_bindings": ["avalon-core"],
            "key": "rt-owner-only-share",
        })
        self.assertEqual(rt_single["share_project_memory"], 1)
        self.assertTrue(any("HOST_ONLY_PROJECT_MEMORY_TOKEN_991" in m["summary"] for m in rt_single["project_context"]))

    def test_three_state_signoff_stale_triggers_audit_trail_dynamic_membership_and_policies(self):
        # 1. Three-state signoff with all_active_humans policy.
        rt = self.owner.call("/api/roundtables", {
            "topic": "三态多方独立签收与 Stale 状态机测试",
            "visibility": "multi_human",
            "humans": ["alice", "bob"],
            "participants": ["backend"],
            "signoff_policy": "all_active_humans",
            "key": "rt-signoff-full",
        })
        rt_id = rt["id"]

        # Draft rev 1 -> status stays 'open', conclusion_revision=1, owner=signed, alice/bob=pending.
        draft1 = self.owner.call(f"/api/roundtables/{rt_id}/conclude", {
            "decision": "第一版结论草案：采用房间级零信任隔离。",
            "consensus": ["scopes 为空列表", "三层压缩"],
            "dissents": [],
        })
        self.assertEqual(draft1["status"], "open")
        self.assertEqual(draft1["conclusion_revision"], 1)
        self.assertIsNotNone(draft1["draft_conclusion"])
        s1 = {s["actor"]: s["decision"] for s in draft1["signoffs"]}
        self.assertEqual(s1, {"owner": "signed", "alice": "pending", "bob": "pending"})

        # AI agent cannot sign off (403).
        with self.assertRaises(RemoteError) as ai_sign:
            self.backend.call(f"/api/roundtables/{rt_id}/signoff", {"decision": "signed"})
        self.assertEqual(ai_sign.exception.status, 403)

        # Reserved without dissent_text rejected (400); with dissent_text accepted.
        with self.assertRaises(RemoteError) as bad_res:
            self.alice.call(f"/api/roundtables/{rt_id}/signoff", {"decision": "reserved"})
        self.assertEqual(bad_res.exception.status, 400)

        self.alice.call(f"/api/roundtables/{rt_id}/signoff", {
            "decision": "reserved",
            "dissent_text": "保留异议：希望后续开放单人导出 JSON。",
            "reserved_points": ["支持导出 JSON 审计包"],
        })
        self.bob.call(f"/api/roundtables/{rt_id}/signoff", {
            "decision": "objected",
            "dissent_text": "阻塞反对：需要补齐撤权级联测试。",
        })

        # Finalize blocked while bob objected!
        with self.assertRaises(RemoteError) as blocked_fin:
            self.owner.call(f"/api/roundtables/{rt_id}/finalize", {})
        self.assertIn(blocked_fin.exception.status, (400, 409))

        # Substantive add_turn marks signed/reserved as stale!
        after_turn = self.alice.call(f"/api/roundtables/{rt_id}/turns", {
            "text": "补充一条实质讨论意见，应使旧签收变 stale。",
            "stance": "analysis",
            "key": "trigger-stale-turn",
        })
        s_after_turn = {s["actor"]: s["decision"] for s in after_turn["signoffs"]}
        self.assertEqual(s_after_turn["owner"], "stale")
        self.assertEqual(s_after_turn["alice"], "stale")

        # Re-sign owner & alice; pure pause/resume without text must NOT mark stale; steer WITH text MUST mark stale!
        self.owner.call(f"/api/roundtables/{rt_id}/signoff", {"decision": "signed"})
        self.alice.call(f"/api/roundtables/{rt_id}/signoff", {"decision": "signed"})
        after_pause = self.owner.call(f"/api/roundtables/{rt_id}/interject", {"action": "pause", "key": "pure-pause"})
        self.assertEqual({s["actor"]: s["decision"] for s in after_pause["signoffs"]}["owner"], "signed")
        self.owner.call(f"/api/roundtables/{rt_id}/interject", {"action": "resume", "key": "pure-resume"})

        after_steer = self.owner.call(f"/api/roundtables/{rt_id}/interject", {
            "action": "steer",
            "text": "主持人补充定向修订要求，触发 stale。",
            "key": "steer-stale",
        })
        s_after_steer = {s["actor"]: s["decision"] for s in after_steer["signoffs"]}
        self.assertEqual(s_after_steer["owner"], "stale")
        self.assertEqual(s_after_steer["alice"], "stale")

        # New revision (rev 2) preserves full rev 1 history in roundtable_signoffs!
        draft2 = self.owner.call(f"/api/roundtables/{rt_id}/conclude", {
            "decision": "第二版结论草案：已补齐撤权级联与导出规划。",
            "consensus": ["房间级零信任", "原子级联撤销"],
        })
        self.assertEqual(draft2["conclusion_revision"], 2)
        with closing(sqlite3.connect(self.state / "central.sqlite")) as conn:
            rev1_rows = conn.execute(
                "SELECT actor, decision FROM roundtable_signoffs WHERE roundtable_id = ? AND conclusion_revision = 1",
                (rt_id,),
            ).fetchall()
            rev2_rows = conn.execute(
                "SELECT actor, decision FROM roundtable_signoffs WHERE roundtable_id = ? AND conclusion_revision = 2",
                (rt_id,),
            ).fetchall()
            self.assertEqual(len(rev1_rows), 3)
            self.assertEqual(len(rev2_rows), 3)

        # Dynamic join during pending rev 2 -> carol gets pending automatically!
        after_join = self.owner.call(f"/api/roundtables/{rt_id}/participants", {"actor": "carol", "role": "human"})
        self.assertEqual({s["actor"]: s["decision"] for s in after_join["signoffs"]}["carol"], "pending")

        # Dynamic remove bob & carol, alice signs reserved -> finalize succeeds and converges!
        self.owner.call(f"/api/roundtables/{rt_id}/participants/bob/remove", {})
        self.owner.call(f"/api/roundtables/{rt_id}/participants/carol/remove", {})
        self.alice.call(f"/api/roundtables/{rt_id}/signoff", {
            "decision": "reserved",
            "dissent_text": "保留二期导出诉求",
        })
        finalized = self.owner.call(f"/api/roundtables/{rt_id}/finalize", {})
        self.assertEqual(finalized["status"], "converged")
        self.assertIsNotNone(finalized["conclusion"])

        # 2. moderator_final policy allows owner to finalize while collaborator is still pending, preserving true record!
        rt_mf = self.owner.call("/api/roundtables", {
            "topic": "moderator_final 定稿策略测试",
            "visibility": "multi_human",
            "humans": ["alice"],
            "participants": ["backend"],
            "signoff_policy": "moderator_final",
            "key": "rt-mod-final",
        })
        self.owner.call(f"/api/roundtables/{rt_mf['id']}/conclude", {"decision": "主持人定稿方案"})
        fin_mf = self.owner.call(f"/api/roundtables/{rt_mf['id']}/finalize", {})
        self.assertEqual(fin_mf["status"], "converged")
        mf_signoffs = {s["actor"]: s["decision"] for s in fin_mf["signoffs"]}
        self.assertEqual(mf_signoffs["alice"], "pending")

        # 3. Single-human V1 fast-path converges in one conclude call!
        rt_v1 = self.owner.call("/api/roundtables", {
            "topic": "单人类 V1 快速闭环",
            "participants": ["backend"],
            "key": "rt-v1-fast",
        })
        v1_done = self.owner.call(f"/api/roundtables/{rt_v1['id']}/conclude", {"decision": "单人一步定稿"})
        self.assertEqual(v1_done["status"], "converged")
        self.assertEqual(v1_done["conclusion"]["signed_by"], "owner")

    def test_invite_code_create_and_redeem_flow(self):
        rt = self.owner.call("/api/roundtables", {
            "topic": "16 位短码邀请与兑换测试",
            "visibility": "multi_human",
            "humans": [],
            "participants": ["backend"],
            "key": "rt-invite-flow",
        })
        inv = self.owner.call(f"/api/roundtables/{rt['id']}/invites", {
            "target_role": "human",
            "max_uses": 1,
            "key": "inv-alice-1",
        })
        code = inv.get("code") or inv.get("invite", {}).get("code")
        self.assertTrue(code and len(code) >= 12)

        redeemed = self.alice.call("/api/roundtables/redeem-invite", {"code": code})
        rt_after = redeemed.get("roundtable", redeemed)
        self.assertEqual(rt_after["id"], rt["id"])
        self.assertTrue(any(p["actor"] == "alice" and p["status"] == "active" for p in rt_after["participants"]))

    def test_collaborator_http_management_and_cascading_identity_revoke(self):
        # Collaborator cannot call /api/collaborators endpoints (403).
        with self.assertRaises(RemoteError) as denied_list:
            self.alice.call("/api/collaborators")
        self.assertEqual(denied_list.exception.status, 403)
        with self.assertRaises(RemoteError) as denied_create:
            self.alice.call("/api/collaborators", {"actor": "dave", "name": "Dave"})
        self.assertEqual(denied_create.exception.status, 403)

        # Owner creates collaborator dave + BYOA dave-codex via HTTP API.
        created = self.owner.call("/api/collaborators", {"actor": "dave", "name": "Dave", "location": "Partner D"})
        self.assertTrue(created["ok"])
        self.assertEqual(created["scopes"], [])
        self.assertTrue(created["token"])

        byoa = self.owner.call("/api/collaborators/dave/byoa", {"actor": "dave-codex", "name": "Dave Codex"})
        self.assertTrue(byoa["ok"])
        self.assertEqual(byoa["principal_actor"], "dave")
        self.assertEqual(byoa["scopes"], [])

        # Invite dave & dave-codex to a roundtable, then revoke dave via /api/collaborators/dave/revoke!
        rt = self.owner.call("/api/roundtables", {
            "topic": "协作者身份吊销级联测试",
            "visibility": "multi_human",
            "humans": ["dave"],
            "participants": [
                {"actor": "dave-codex", "seat_role": "engineer", "agent_mode": "byoa_mcp", "principal_actor": "dave"},
            ],
            "key": "rt-dave-revoke",
        })
        dave_client = Client(self.url, created["token"])
        dave_agent = Client(self.url, byoa["token"])
        self.assertEqual(dave_client.call(f"/api/roundtables/{rt['id']}")["id"], rt["id"])
        self.assertEqual(dave_agent.call(f"/api/roundtables/{rt['id']}")["id"], rt["id"])

        rev = self.owner.call("/api/collaborators/dave/revoke", {})
        self.assertTrue(rev["ok"])
        self.assertIn("dave-codex", rev["cascaded_byoa"])

        # Both dave and dave-codex tokens immediately fail with 401/403!
        for client in (dave_client, dave_agent):
            with self.assertRaises(RemoteError) as auth_err:
                client.call(f"/api/roundtables/{rt['id']}")
            self.assertIn(auth_err.exception.status, (401, 403))


class MobileCollaboratorGatewayTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        folder = Path(temp.name)
        self.state = init(folder / "state", seed_demo=True)
        add_collaborator(self.state, "alice", name="Alice", location="Partner Mobile")
        add_byoa_agent(self.state, "alice-codex", name="Alice Codex", principal_actor="alice")
        self.owner_tok = (self.state / "tokens/owner").read_text(encoding="utf-8").strip()
        self.alice_tok = (self.state / "tokens/alice").read_text(encoding="utf-8").strip()

        import shutil
        openssl_bin = shutil.which("openssl")
        if openssl_bin:
            subprocess.run([
                openssl_bin, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1",
                "-keyout", str(folder / "test.key"), "-out", str(folder / "test.pem"),
            ], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, check=True, timeout=20)
        else:
            from datetime import datetime, timedelta, timezone
            import ipaddress
            from cryptography import x509
            from cryptography.hazmat.primitives import hashes, serialization
            from cryptography.hazmat.primitives.asymmetric import rsa
            from cryptography.x509.oid import NameOID
            priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
            subj = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
            now = datetime.now(timezone.utc)
            cert_obj = (
                x509.CertificateBuilder()
                .subject_name(subj)
                .issuer_name(subj)
                .public_key(priv.public_key())
                .serial_number(x509.random_serial_number())
                .not_valid_before(now - timedelta(minutes=5))
                .not_valid_after(now + timedelta(days=1))
                .add_extension(
                    x509.SubjectAlternativeName(
                        [x509.DNSName("localhost"), x509.IPAddress(ipaddress.IPv4Address("127.0.0.1"))]
                    ),
                    critical=False,
                )
                .sign(priv, hashes.SHA256())
            )
            (folder / "test.key").write_bytes(
                priv.private_bytes(
                    serialization.Encoding.PEM,
                    serialization.PrivateFormat.TraditionalOpenSSL,
                    serialization.NoEncryption(),
                )
            )
            (folder / "test.pem").write_bytes(cert_obj.public_bytes(serialization.Encoding.PEM))
        self.config = folder / "mobile.json"
        self.config.write_text(json.dumps({
            "listen": "127.0.0.1", "port": 8443, "origin": "https://localhost",
            "certfile": "test.pem", "keyfile": "test.key",
        }), encoding="utf-8")
        ip, _, host, cert, key = mobile_settings(self.config)
        self.memory_tls = False
        with patch("desk.mobile.settings", return_value=(ip, 0, host, cert, key)):
            try:
                self.server = MobileRelay(self.state, self.config)
            except PermissionError as exc:
                if exc.errno not in (1, 13):
                    raise
                self.memory_tls = True

                def local_socket(server, address, handler):
                    server.server_address = address
                    server.RequestHandlerClass = handler
                    server.socket = Mock()
                    server.server_port = 443

                def record_context(context, raw_socket, **kwargs):
                    raw_socket.context = context
                    return raw_socket

                with patch.object(ThreadingHTTPServer, "__init__", local_socket), \
                     patch.object(ssl.SSLContext, "wrap_socket", record_context):
                    self.server = MobileRelay(self.state, self.config)
        self.addCleanup(self.server.server_close)
        if not self.memory_tls:
            thread = threading.Thread(target=self.server.serve_forever, daemon=True)
            thread.start()
            self.addCleanup(thread.join)
            self.addCleanup(self.server.shutdown)
        self.tls = ssl.create_default_context(cafile=str(cert))

    def request(self, path, data=None, cookie=None, method=None, **extras):
        if method is None:
            method = "GET" if data is None else "POST"
        headers = {"Host": "localhost", **extras}
        if cookie:
            headers["Cookie"] = cookie
        if data is not None:
            headers["Content-Type"] = "application/json"
            headers.setdefault("Origin", "https://localhost")
        body = b"" if data is None else json.dumps(data, ensure_ascii=False).encode("utf-8")
        if self.memory_tls:
            headers["Content-Length"] = str(len(body))
            lines = [f"{method} {path} HTTP/1.1", *(f"{k}: {v}" for k, v in headers.items()), "", ""]
            resp = self._memory_response("\r\n".join(lines).encode("utf-8") + body)
            return resp.status, resp.read(), resp.getheader("Set-Cookie", "")
        with closing(HTTPSConnection("127.0.0.1", self.server.server_port, context=self.tls, timeout=5)) as client:
            client.request(method, path, None if data is None else body, headers)
            resp = client.getresponse()
            return resp.status, resp.read(), resp.getheader("Set-Cookie", "")

    def _memory_response(self, req_bytes: bytes):
        ci, co, si, so = (ssl.MemoryBIO() for _ in range(4))
        client = self.tls.wrap_bio(ci, co, server_hostname="localhost")
        server = self.server.socket.context.wrap_bio(si, so, server_side=True)
        complete = set()
        for _ in range(12):
            for party, outgoing, incoming in ((client, co, si), (server, so, ci)):
                try:
                    party.do_handshake()
                    complete.add(party)
                except ssl.SSLWantReadError:
                    pass
                incoming.write(outgoing.read())
            if len(complete) == 2:
                break
        client.write(req_bytes)
        si.write(co.read())
        stream = _HTTPBuffer(server.read(len(req_bytes)))
        self.server.RequestHandlerClass(stream, ("test-peer", 0), self.server)
        plaintext = stream.output.getvalue()
        server.write(plaintext)
        ci.write(so.read())
        answer = bytearray()
        while len(answer) < len(plaintext):
            answer.extend(client.read(len(plaintext) - len(answer)))
        resp = HTTPResponse(_HTTPBuffer(answer))
        resp.begin()
        return resp

    def test_collaborator_cookie_login_narrow_allowlist_bearer_block_and_session_invalidation(self):
        # 1. Owner logs in and creates a multi_human roundtable inviting alice + alice-codex.
        st, _, owner_cookie_raw = self.request("/api/login", {"token": self.owner_tok})
        self.assertEqual(st, 200)
        owner_cookie = owner_cookie_raw.split(";")[0]

        st, rt_raw, _ = self.request("/api/roundtables", {
            "topic": "移动端协作者窄白名单验证",
            "visibility": "multi_human",
            "humans": ["alice"],
            "participants": [
                {"actor": "alice-codex", "seat_role": "engineer", "agent_mode": "byoa_mcp", "principal_actor": "alice"},
            ],
            "key": "mob-rt-1",
        }, cookie=owner_cookie)
        self.assertEqual(st, 200, rt_raw)
        rt_id = json.loads(rt_raw)["id"]

        # 2. Authorization Bearer header is STILL hard-blocked (401) for BOTH owner & collaborator!
        self.assertEqual(self.request("/api/me", Authorization="Bearer " + self.alice_tok)[0], 401)
        self.assertEqual(self.request("/api/roundtables", Authorization="Bearer " + self.alice_tok)[0], 401)

        # 3. Collaborator logs in via HTTPS cookie.
        st, _, alice_cookie_raw = self.request("/api/login", {"token": self.alice_tok})
        self.assertEqual(st, 200)
        self.assertIn("; Secure", alice_cookie_raw)
        self.assertIn("HttpOnly", alice_cookie_raw)
        alice_cookie = alice_cookie_raw.split(";")[0]

        # 4. Allowed narrow roundtable routes succeed.
        st, me_raw, _ = self.request("/api/me", cookie=alice_cookie)
        self.assertEqual(st, 200)
        self.assertTrue(json.loads(me_raw)["features"]["roundtable_only"])

        self.assertEqual(self.request("/api/roundtables", cookie=alice_cookie)[0], 200)
        self.assertEqual(self.request(f"/api/roundtables/{rt_id}", cookie=alice_cookie)[0], 200)
        self.assertEqual(
            self.request(f"/api/roundtables/{rt_id}/turns", {"text": "手机端协作者发言", "key": "mob-t1"}, cookie=alice_cookie)[0],
            200,
        )
        self.assertEqual(
            self.request(f"/api/roundtables/{rt_id}/cards", {"title": "手机卡片", "content": "移动端提交内容", "key": "mob-c1"}, cookie=alice_cookie)[0],
            200,
        )
        # PATCH participant speak_policy allowed on MobileHandler!
        st_patch, patch_raw, _ = self.request(
            f"/api/roundtables/{rt_id}/participants/alice-codex",
            {"speak_policy": "human_gated"},
            cookie=alice_cookie,
            method="PATCH",
        )
        self.assertEqual(st_patch, 200, patch_raw)

        # 5. Non-roundtable routes STRICTLY blocked (404 / 403) for collaborator!
        for blocked_get in (
            "/api/threads",
            "/api/activity",
            "/api/project-memory",
            "/api/gateway/status",
            "/api/members",
            "/api/governance/policy",
            "/api/dispatch",
        ):
            st_blk, _, _ = self.request(blocked_get, cookie=alice_cookie)
            self.assertIn(st_blk, (403, 404), f"Collaborator must be blocked from GET {blocked_get}, got {st_blk}")

        for blocked_post, body in (
            ("/api/threads", {"title": "x", "scope": "demo", "key": "m-b1"}),
            ("/api/dispatch", {"thread_id": rt_id, "target": "backend", "question": "x", "key": "m-b2"}),
            ("/api/governance/policy", {"merge_policy": "human_only"}),
        ):
            st_blk, _, _ = self.request(blocked_post, body, cookie=alice_cookie)
            self.assertIn(st_blk, (403, 404), f"Collaborator must be blocked from POST {blocked_post}, got {st_blk}")

        # 6. Revocation IMMEDIATELY invalidates alice's active Cookie session via invalidate_actor_sessions!
        st_rem, rem_raw, _ = self.request(f"/api/roundtables/{rt_id}/participants/alice/remove", {}, cookie=owner_cookie)
        self.assertEqual(st_rem, 200, rem_raw)
        # Active cookie must now fail with 401!
        self.assertEqual(self.request("/api/me", cookie=alice_cookie)[0], 401)
        self.assertEqual(self.request("/api/roundtables", cookie=alice_cookie)[0], 401)


if __name__ == "__main__":
    unittest.main()
