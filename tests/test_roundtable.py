"""Tests for Avalon N-Party Round Table: 1-12 seats, seat roles, project bindings, sandbox verify, and atomic batch spawn."""
from contextlib import closing
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import unittest

from desk import roundtable
from desk.admin import init
from desk.handoff_mcp import init_actor
from desk.public_text import PRIVATE_MATERIAL
from desk.server import Relay
from desk.worker import Client, RemoteError


def _init_temp_git_repo(root: Path) -> Path:
    repo = root / "sample-repo"
    repo.mkdir(parents=True, exist_ok=True)
    (repo / "sample.js").write_text("'use strict';\nconst ok = 1 + 1;\n", encoding="utf-8")
    (repo / "test_sample.py").write_text(
        "import unittest\n\n"
        "class SampleCheck(unittest.TestCase):\n"
        "    def test_ok(self):\n"
        "        self.assertEqual(2 + 2, 4)\n",
        encoding="utf-8",
    )
    env = {
        "PATH": subprocess.os.environ.get("PATH", ""),
        "GIT_AUTHOR_NAME": "Avalon Test",
        "GIT_AUTHOR_EMAIL": "test@example.invalid",
        "GIT_COMMITTER_NAME": "Avalon Test",
        "GIT_COMMITTER_EMAIL": "test@example.invalid",
    }
    subprocess.run(["git", "-C", str(repo), "init", "-q"], env=env, check=True)
    subprocess.run(["git", "-C", str(repo), "add", "."], env=env, check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "initial fixture"], env=env, check=True)
    return repo


class RoundTableTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name) / ".relay"
        init(self.state, seed_demo=True)
        init_actor(self.state, "antigravity", name="Antigravity", location="Linux", scopes=["demo"])
        self.relay = Relay(("127.0.0.1", 0), self.state)
        self.thread = threading.Thread(target=self.relay.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.relay.server_port}"
        self.owner = Client(self.url, (self.state / "tokens/owner").read_text().strip())
        self.codex = Client(self.url, (self.state / "tokens/backend").read_text().strip())
        self.expert = Client(self.url, (self.state / "tokens/expert").read_text().strip())
        self.agy = Client(self.url, (self.state / "tokens/antigravity").read_text().strip())

    def tearDown(self):
        self.relay.shutdown()
        self.relay.server_close()
        self.tmp.cleanup()

    def _register_catalog(self, alias="avalon-core", repo_path=None):
        repo = repo_path or _init_temp_git_repo(Path(self.tmp.name))
        handoff_dir = self.state / "handoff"
        handoff_dir.mkdir(parents=True, exist_ok=True)
        catalog_file = handoff_dir / "linux-projects.json"
        catalog_file.write_text(
            json.dumps({
                "projects": [
                    {
                        "scope": "demo",
                        "alias": alias,
                        "hints": ["core"],
                        "path": str(repo),
                    }
                ]
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        return repo, catalog_file

    def test_three_party_roundtable_interject_conclude_and_spawn_dispatch(self):
        # Backward-compatible V1 workflow: 3 AI participants + owner moderator.
        rt = self.owner.call("/api/roundtables", {
            "topic": "评估 Avalon 反代插件优先级与安全边界",
            "participants": ["backend", "expert", "antigravity"],
            "materials": [
                {"source": "公开架构摘要", "text": "网关在模型层，MCP 在工具层，中继在任务层。"},
            ],
            "key": "rt-create-1",
        })
        rt_id = rt["id"]
        self.assertEqual(rt["status"], "open")
        self.assertEqual(rt["mode"], "manual")
        self.assertEqual(rt["max_rounds"], 4)
        self.assertEqual(rt["next_speaker"], "backend")
        self.assertEqual(len(rt["participants"]), 4)  # moderator + 3 AI

        # Multi-party visibility: backend speaks, expert sees backend's turn and responds.
        after_1 = self.codex.call(f"/api/roundtables/{rt_id}/turns", {
            "text": "建议先做上游池故障转移与指标插件，保证向后兼容。",
            "stance": "proposal",
            "key": "turn-1",
        })
        self.assertEqual(after_1["next_speaker"], "expert")
        t1_id = after_1["turns"][0]["id"]

        expert_read = self.expert.call(f"/api/roundtables/{rt_id}")
        self.assertEqual(len(expert_read["turns"]), 1)
        after_2 = self.expert.call(f"/api/roundtables/{rt_id}/turns", {
            "text": "同意，但隐私拦截插件必须默认开启以免把本地路径发往远端。",
            "stance": "agree",
            "reply_to": t1_id,
            "key": "turn-2",
        })
        self.assertEqual(after_2["next_speaker"], "antigravity")

        # Human moderator pauses and steers midway.
        paused = self.owner.call(f"/api/roundtables/{rt_id}/interject", {
            "action": "pause",
            "text": "先暂停一下，我想确认第三方插件加载如何限制路径。",
            "key": "mod-pause",
        })
        self.assertEqual(paused["status"], "paused")

        # While paused, AI participants cannot post turns (409).
        with self.assertRaises(RemoteError) as blocked:
            self.agy.call(f"/api/roundtables/{rt_id}/turns", {
                "text": "趁暂停插一句",
                "key": "turn-blocked",
            })
        self.assertEqual(blocked.exception.status, 409)

        # Moderator resumes and directs antigravity to speak next.
        resumed = self.owner.call(f"/api/roundtables/{rt_id}/interject", {
            "action": "resume",
            "next_speaker": "antigravity",
            "text": "请 Antigravity 回答插件目录白名单方案。",
            "key": "mod-resume",
        })
        self.assertEqual(resumed["status"], "open")
        self.assertEqual(resumed["next_speaker"], "antigravity")

        after_3 = self.agy.call(f"/api/roundtables/{rt_id}/turns", {
            "text": "仅允许 gateway.json 显式声明的白名单目录加载插件，不自动扫描任意路径。",
            "stance": "proposal",
            "key": "turn-3",
        })
        self.assertEqual(after_3["round_number"], 2)
        self.assertEqual(after_3["next_speaker"], "backend")

        # Owner signs off conclusion with preserved dissents.
        concluded = self.owner.call(f"/api/roundtables/{rt_id}/conclude", {
            "decision": "先实现内置插件体系 + 显式白名单外部插件 + 上游池故障转移。",
            "consensus": ["保持 gateway.json 向后兼容", "不记录原始 prompt 到审计日志"],
            "dissents": [{"actor": "expert", "point": "隐私拦截是否应作为全局强制开关"}],
        })
        self.assertEqual(concluded["status"], "converged")
        self.assertEqual(concluded["conclusion"]["signed_by"], "owner")
        self.assertEqual(len(concluded["conclusion"]["dissents"]), 1)

        # Decision 4A: spawn separate dispatch thread/task cross-referenced back to roundtable.
        spawned = self.owner.call(f"/api/roundtables/{rt_id}/spawn-dispatch", {
            "target": "antigravity",
            "goal": "落地模型网关插件体系与故障转移池",
            "acceptance": "新增单测与现有 test_model*.py 全绿",
            "key": "spawn-1",
        })
        self.assertTrue(spawned["thread_id"])
        self.assertTrue(spawned["task_id"])

        final_rt = self.owner.call(f"/api/roundtables/{rt_id}")
        self.assertEqual(len(final_rt["links"]), 1)
        self.assertEqual(final_rt["links"][0]["target_task_id"], spawned["task_id"])
        # Confirm dispatch thread is completely separate in /api/threads.
        thread = self.owner.call(f"/api/threads/{spawned['thread_id']}")
        self.assertIn(rt_id, thread["tasks"][0]["context"])

    def test_enforces_twelve_ai_cap_and_16kib_material_limit(self):
        # Upgraded N-party cap (v3.2): 1..32 AI participants allowed; 0 or >32 rejected.
        self.assertEqual(roundtable.MAX_AI_PARTICIPANTS, 32)
        extra_agents = [f"seat{i}" for i in range(1, 30)]
        for agent_id in extra_agents:
            init_actor(self.state, agent_id, name=f"Agent {agent_id}", location="Linux", scopes=["demo"])
        # Reload server identities cleanly on a fresh Relay instance.
        self.relay.shutdown()
        self.relay.server_close()
        self.relay = Relay(("127.0.0.1", 0), self.state)
        self.thread = threading.Thread(target=self.relay.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.relay.server_port}"
        self.owner = Client(self.url, (self.state / "tokens/owner").read_text().strip())
        self.agy = Client(self.url, (self.state / "tokens/antigravity").read_text().strip())

        thirty_two = ["backend", "expert", "antigravity", *extra_agents]
        self.assertEqual(len(thirty_two), 32)
        rt32 = self.owner.call("/api/roundtables", {
            "topic": "三十二席位多方圆桌上限验证",
            "participants": thirty_two,
        })
        self.assertEqual(len(rt32["participants"]), 33)  # moderator + 32 AI seats

        # 33 AI participants (> MAX_AI_PARTICIPANTS = 32) rejected with 400.
        with self.assertRaises(RemoteError) as too_many:
            self.owner.call("/api/roundtables", {
                "topic": "超员测试（33 席）",
                "participants": [*thirty_two, "frontend"],
            })
        self.assertEqual(too_many.exception.status, 400)

        # 0 AI participants rejected with 400.
        with self.assertRaises(RemoteError) as too_few:
            self.owner.call("/api/roundtables", {
                "topic": "零席位测试",
                "participants": [],
            })
        self.assertEqual(too_few.exception.status, 400)

        # >16 KiB shared material STILL rejected (Pitfall #5 preserved!).
        with self.assertRaises(RemoteError) as too_big:
            self.owner.call("/api/roundtables", {
                "topic": "超大材料测试",
                "participants": ["backend"],
                "materials": [{"source": "huge", "text": "a" * 17000}],
            })
        self.assertEqual(too_big.exception.status, 400)

        # PRIVATE_MATERIAL in materials or topic rejected with 400.
        leaked = "/home/" + "alice/private-key.txt"
        with self.assertRaises(RemoteError) as private_rej:
            self.owner.call("/api/roundtables", {
                "topic": "隐私测试",
                "participants": ["backend"],
                "materials": [{"source": "note", "text": f"path={leaked}"}],
            })
        self.assertEqual(private_rej.exception.status, 400)

        # Non-invited agent cannot read or speak in roundtable.
        rt = self.owner.call("/api/roundtables", {
            "topic": "双人圆桌",
            "participants": ["backend", "expert"],
        })
        with self.assertRaises(RemoteError) as denied:
            self.agy.call(f"/api/roundtables/{rt['id']}")
        self.assertEqual(denied.exception.status, 403)

    def test_seat_roles_project_bindings_and_auto_pulled_project_memory(self):
        # Populate reusable project_memory for "avalon-core" via structured handoff.
        self.owner.call("/api/handoffs", {
            "to_actor": "backend",
            "project": "avalon-core",
            "goal": "记录核心网关架构约束",
            "gave": [
                {"kind": "architecture", "summary": "模型网关保持零密钥输出且默认绑定 127.0.0.1", "ref": "desk/model_gateway.py"},
                {"kind": "constraints", "summary": "所有圆桌共享材料上限固定 16 KiB", "ref": "desk/roundtable.py"},
            ],
            "withheld": [],
            "storage_scope": "project",
            "key": "mem-seed-1",
        })

        rt = self.owner.call("/api/roundtables", {
            "topic": "设计 N 方自主圆桌与只读核验闭环",
            "participants": [
                {"actor": "backend", "seat_role": "architect"},
                {"actor": "expert", "seat_role": "security"},
                "antigravity",
            ],
            "project_bindings": [
                {"alias": "avalon-core", "branch": "master"},
                "avalon-ui",
            ],
            "mode": "autonomous",
            "max_rounds": 6,
            "key": "rt-v2-props",
        })
        self.assertEqual(rt["mode"], "autonomous")
        self.assertEqual(rt["max_rounds"], 6)
        self.assertEqual(rt["project_bindings"], [
            {"alias": "avalon-core", "branch": "master"},
            {"alias": "avalon-ui", "branch": ""},
        ])
        seat_roles = {p["actor"]: p["seat_role"] for p in rt["participants"]}
        self.assertEqual(seat_roles, {
            "owner": "moderator",
            "backend": "architect",
            "expert": "security",
            "antigravity": "participant",
        })
        # Verify project_memory entries for bound project were auto-pulled into read-only context snapshot.
        self.assertGreaterEqual(len(rt["project_context"]), 2)
        summaries = [m["summary"] for m in rt["project_context"]]
        self.assertTrue(any("零密钥输出" in s for s in summaries))
        self.assertTrue(any("16 KiB" in s for s in summaries))

        # Invalid seat_role rejected.
        with self.assertRaises(RemoteError) as bad_role:
            self.owner.call("/api/roundtables", {
                "topic": "非法角色",
                "participants": [{"actor": "backend", "seat_role": "superadmin"}],
            })
        self.assertEqual(bad_role.exception.status, 400)

        # >4 project bindings rejected.
        with self.assertRaises(RemoteError) as too_many_proj:
            self.owner.call("/api/roundtables", {
                "topic": "超额项目绑定",
                "participants": ["backend"],
                "project_bindings": ["p1", "p2", "p3", "p4", "p5"],
            })
        self.assertEqual(too_many_proj.exception.status, 400)

        # Invalid max_rounds or mode rejected (> MAX_MAX_ROUNDS = 24).
        with self.assertRaises(RemoteError) as bad_rounds:
            self.owner.call("/api/roundtables", {
                "topic": "非法轮次",
                "participants": ["backend"],
                "max_rounds": 25,
            })
        self.assertEqual(bad_rounds.exception.status, 400)

    def test_safe_schema_migration_from_v1_database(self):
        # Drop and recreate legacy v1 tables without new columns to verify safe ALTER TABLE migration.
        db_path = self.state / "central.sqlite"
        with closing(sqlite3.connect(db_path)) as conn:
            conn.executescript("""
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
            """)
            legacy_id = "-".join(["11111111", "2222", "4333", "8444", "555555555555"])
            now = "2026-12-04T00:00:00.000000Z"
            conn.execute(
                "INSERT INTO roundtables VALUES (?,?,?,?,?,'open','backend',1,NULL,'legacy-k',?,?,NULL)",
                (legacy_id, "demo", "历史 V1 圆桌迁移测试", "owner", "[]", now, now),
            )
            conn.execute(
                "INSERT INTO roundtable_participants VALUES (?, 'owner', 0, 'moderator', ?)",
                (legacy_id, now),
            )
            conn.execute(
                "INSERT INTO roundtable_participants VALUES (?, 'backend', 1, 'participant', ?)",
                (legacy_id, now),
            )
            conn.commit()

        migrated = self.owner.call(f"/api/roundtables/{legacy_id}")
        self.assertEqual(migrated["topic"], "历史 V1 圆桌迁移测试")
        self.assertEqual(migrated["mode"], "manual")
        self.assertEqual(migrated["max_rounds"], 4)
        self.assertEqual(migrated["project_bindings"], [])
        self.assertEqual(migrated["verifications"], [])
        self.assertEqual(migrated["participants"][1]["seat_role"], "participant")

    def test_sandbox_verify_allowlist_persistence_and_security(self):
        self._register_catalog("avalon-core")
        rt = self.owner.call("/api/roundtables", {
            "topic": "只读沙箱核验测试",
            "participants": [{"actor": "backend", "seat_role": "engineer"}],
            "project_bindings": ["avalon-core"],
        })
        rt_id = rt["id"]

        # Allowlisted git status --short succeeds & persists verification + turn.
        v1 = self.owner.call(f"/api/roundtables/{rt_id}/verify", {
            "command": "git status --short",
            "key": "v-git-status",
        })
        self.assertEqual(v1["verification"]["project"], "avalon-core")
        self.assertEqual(v1["verification"]["exit_code"], 0)
        self.assertEqual(len(v1["roundtable"]["verifications"]), 1)
        self.assertEqual(v1["roundtable"]["turns"][-1]["stance"], "verification")
        self.assertIsNone(PRIVATE_MATERIAL.search(v1["verification"]["stdout_excerpt"]))

        # Allowlisted git log -n 5 --oneline.
        v2 = self.owner.call(f"/api/roundtables/{rt_id}/verify", {
            "project": "avalon-core",
            "command": "git log -n 5 --oneline",
            "key": "v-git-log",
        })
        self.assertEqual(v2["verification"]["exit_code"], 0)
        self.assertIn("initial fixture", v2["verification"]["stdout_excerpt"])

        # Allowlisted python3 -m unittest.
        v3 = self.owner.call(f"/api/roundtables/{rt_id}/verify", {
            "command": "python3 -m unittest test_sample -v",
            "key": "v-unittest",
        })
        self.assertEqual(v3["verification"]["exit_code"], 0)
        self.assertIn("OK", v3["verification"]["stdout_excerpt"])

        # Allowlisted node --check (when node is installed).
        if shutil.which("node"):
            v4 = self.owner.call(f"/api/roundtables/{rt_id}/verify", {
                "command": "node --check sample.js",
                "key": "v-node",
            })
            self.assertEqual(v4["verification"]["exit_code"], 0)

        # GET /api/roundtables/<id>/verifications lists all persisted verifications.
        listed = self.owner.call(f"/api/roundtables/{rt_id}/verifications")
        self.assertGreaterEqual(len(listed["verifications"]), 3)

        # Strict security rejections (shell metacharacters, writes, arbitrary commands, traversal).
        forbidden = [
            "git status --short; id",
            "git status | cat",
            "git status && whoami",
            "git log $(id)",
            "git status > out.txt",
            "rm -rf .",
            "bash -c ls",
            "python3 -c print(1)",
            "git push",
            "git commit -m hack",
            "git checkout main",
            "node -e console.log(1)",
            "node --check ../escape.js",
        ]
        for bad_cmd in forbidden:
            with self.assertRaises(RemoteError, msg=f"Should reject {bad_cmd}") as rej:
                self.owner.call(f"/api/roundtables/{rt_id}/verify", {"command": bad_cmd})
            self.assertEqual(rej.exception.status, 400, f"Expected 400 for {bad_cmd}")

        # Non-moderator agent cannot trigger host verification (403).
        with self.assertRaises(RemoteError) as non_mod:
            self.codex.call(f"/api/roundtables/{rt_id}/verify", {"command": "git status --short"})
        self.assertEqual(non_mod.exception.status, 403)

    def test_spawn_batch_atomic_dispatch_and_handoff(self):
        rt = self.owner.call("/api/roundtables", {
            "topic": "圆桌结论批量拆解为派活单与结构化交接单",
            "participants": [
                {"actor": "backend", "seat_role": "engineer"},
                {"actor": "antigravity", "seat_role": "architect"},
            ],
            "project_bindings": [
                {"alias": "avalon-core", "branch": "master"},
                "avalon-ui",
            ],
        })
        rt_id = rt["id"]

        batch = self.owner.call(f"/api/roundtables/{rt_id}/spawn-batch", {
            "key": "batch-ok-1",
            "items": [
                {
                    "kind": "dispatch_task",
                    "target": "backend",
                    "project": "avalon-core",
                    "goal": "落地圆桌只读核验接口与迁移脚本",
                    "acceptance": "单测全绿且 publication_check 为 0",
                },
                {
                    "kind": "handoff",
                    "target": "antigravity",
                    "project": "avalon-ui",
                    "goal": "接入批量转派与核验证据面板",
                    "gave": [
                        {"kind": "decisions", "summary": "采用 /spawn-batch 原子接口并展示核验卡片", "ref": "desk/roundtable.py"},
                    ],
                    "withheld": [
                        {"item": "未定稿备选交互草图", "reason": "按需最小披露"},
                    ],
                },
            ],
        })
        self.assertEqual(batch["count"], 2)
        self.assertEqual(batch["items"][0]["kind"], "dispatch_task")
        self.assertTrue(batch["items"][0]["project_matched"])
        self.assertTrue(batch["items"][0]["task_id"])
        self.assertEqual(batch["items"][1]["kind"], "handoff")
        self.assertTrue(batch["items"][1]["project_matched"])
        self.assertTrue(batch["items"][1]["handoff_id"])
        self.assertEqual(len(batch["roundtable"]["links"]), 2)
        self.assertEqual({lk["link_kind"] for lk in batch["roundtable"]["links"]}, {"dispatch_task", "handoff"})

        # Verify idempotent retry returns exact same batch without duplicating links.
        retry = self.owner.call(f"/api/roundtables/{rt_id}/spawn-batch", {
            "key": "batch-ok-1",
            "items": [
                {"kind": "dispatch_task", "target": "backend", "goal": "重试占位"},
            ],
        })
        self.assertEqual(retry["count"], 2)
        self.assertEqual(len(retry["roundtable"]["links"]), 2)

        # Verify handoff exists in /api/handoffs and dispatch task exists in /api/threads.
        ho = self.owner.call(f"/api/handoffs/{batch['items'][1]['handoff_id']}")
        self.assertEqual(ho["project"], "avalon-ui")
        self.assertEqual(ho["to_actor"], "antigravity")
        th = self.owner.call(f"/api/threads/{batch['items'][0]['thread_id']}")
        self.assertEqual(th["tasks"][0]["target"], "backend")

        # Atomicity: if item #2 fails validation, item #1 MUST NOT be created.
        before_links = len(self.owner.call(f"/api/roundtables/{rt_id}")["links"])
        before_handoffs = len(self.owner.call("/api/handoffs")["handoffs"])
        with self.assertRaises(RemoteError) as failed_batch:
            self.owner.call(f"/api/roundtables/{rt_id}/spawn-batch", {
                "key": "batch-atomic-fail",
                "items": [
                    {
                        "kind": "handoff",
                        "target": "backend",
                        "project": "avalon-core",
                        "goal": "这条本合法但同批第二条失败应整批回滚",
                    },
                    {
                        "kind": "dispatch_task",
                        "target": "nonexistent-agent",
                        "goal": "目标不存在触发失败",
                    },
                ],
            })
        self.assertEqual(failed_batch.exception.status, 404)
        self.assertEqual(len(self.owner.call(f"/api/roundtables/{rt_id}")["links"]), before_links)
        self.assertEqual(len(self.owner.call("/api/handoffs")["handoffs"]), before_handoffs)

    def test_optional_event_bus_emits_roundtable_events(self):
        self._register_catalog("avalon-core")
        bus = getattr(self.relay, "event_bus", None)
        if bus is not None and hasattr(bus, "subscribe"):
            owner_sub = bus.subscribe(actor="owner", is_owner=True)
            invited_sub = bus.subscribe(actor="backend", is_owner=False)
            outsider_sub = bus.subscribe(actor="expert", is_owner=False)
            try:
                rt = self.owner.call("/api/roundtables", {
                    "topic": "事件总线发布测试",
                    "participants": ["backend"],
                    "project_bindings": ["avalon-core"],
                })
                rt_id = rt["id"]
                self.codex.call(f"/api/roundtables/{rt_id}/turns", {"text": "收到议题。", "stance": "analysis"})
                self.owner.call(f"/api/roundtables/{rt_id}/verify", {"command": "git status --short"})
                self.owner.call(f"/api/roundtables/{rt_id}/interject", {"action": "steer", "text": "继续收束"})
                self.owner.call(f"/api/roundtables/{rt_id}/conclude", {"decision": "已确认方案"})

                def drain(sub):
                    got = []
                    while True:
                        ev = sub.get(timeout=0.05)
                        if ev is None:
                            break
                        got.append(ev["event"])
                    return got

                owner_types = drain(owner_sub)
                invited_types = drain(invited_sub)
                outsider_types = drain(outsider_sub)
                for expected in (
                    "roundtable.created",
                    "roundtable.turn",
                    "roundtable.verified",
                    "roundtable.interjected",
                    "roundtable.concluded",
                ):
                    self.assertIn(expected, owner_types)
                    self.assertIn(expected, invited_types)
                    self.assertNotIn(expected, outsider_types)
            finally:
                owner_sub.close()
                invited_sub.close()
                outsider_sub.close()
        else:
            events = []

            class StubBus:
                def publish(self, event_type, payload, **_kwargs):
                    events.append((event_type, payload))

                def close(self):
                    pass

            self.relay.event_bus = StubBus()
            rt = self.owner.call("/api/roundtables", {
                "topic": "事件总线发布测试",
                "participants": ["backend"],
                "project_bindings": ["avalon-core"],
            })
            rt_id = rt["id"]
            self.codex.call(f"/api/roundtables/{rt_id}/turns", {"text": "收到议题。", "stance": "analysis"})
            self.owner.call(f"/api/roundtables/{rt_id}/verify", {"command": "git status --short"})
            self.owner.call(f"/api/roundtables/{rt_id}/interject", {"action": "steer", "text": "继续收束"})
            self.owner.call(f"/api/roundtables/{rt_id}/conclude", {"decision": "已确认方案"})

            types = [et for et, _ in events]
            for expected in (
                "roundtable.created",
                "roundtable.turn",
                "roundtable.verified",
                "roundtable.interjected",
                "roundtable.concluded",
            ):
                self.assertIn(expected, types)


if __name__ == "__main__":
    unittest.main()
