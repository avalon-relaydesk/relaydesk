"""Tests for Avalon Autonomous Round Table Orchestrator, Drivers, Project Context Loader & Sandbox Verify."""
from contextlib import closing
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest

from desk.admin import init
from desk.handoff_mcp import init_actor
from desk.public_text import PRIVATE_MATERIAL
from desk.roundtable_orchestrator import (
    CallableDriver,
    DriverError,
    LocalCLIDriver,
    MockDriver,
    ModelGatewayDriver,
    TurnOutput,
    load_project_context,
    parse_structured_turn,
    run_sandbox_verify,
    validate_verify_command,
)
from desk.server import Relay
from desk.worker import Client, RemoteError


def _make_git_repo(base: Path, name="avalon-core") -> Path:
    repo = base / name
    repo.mkdir(parents=True, exist_ok=True)
    (repo / "README.md").write_text("# Avalon Core\n", encoding="utf-8")
    (repo / "app.js").write_text("'use strict';\nconst x = 42;\n", encoding="utf-8")
    env = {
        "PATH": subprocess.os.environ.get("PATH", ""),
        "GIT_AUTHOR_NAME": "Avalon Test",
        "GIT_AUTHOR_EMAIL": "test@example.invalid",
        "GIT_COMMITTER_NAME": "Avalon Test",
        "GIT_COMMITTER_EMAIL": "test@example.invalid",
    }
    subprocess.run(["git", "-C", str(repo), "init", "-q"], env=env, check=True)
    subprocess.run(["git", "-C", str(repo), "add", "."], env=env, check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "seed avalon core"], env=env, check=True)
    # Create one untracked file to test dirty_count.
    (repo / "draft.txt").write_text("pending note\n", encoding="utf-8")
    return repo


class RoundTableOrchestratorTests(unittest.TestCase):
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

    def tearDown(self):
        self.relay.shutdown()
        self.thread.join(timeout=5)
        self.relay.server_close()
        self.tmp.cleanup()

    def _setup_catalog_and_memory(self, alias="avalon-core"):
        repo = _make_git_repo(Path(self.tmp.name), alias)
        handoff_dir = self.state / "handoff"
        handoff_dir.mkdir(parents=True, exist_ok=True)
        catalog = handoff_dir / "linux-projects.json"
        catalog.write_text(
            json.dumps({
                "projects": [
                    {"scope": "demo", "alias": alias, "hints": ["core"], "path": str(repo)},
                ]
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        self.owner.call("/api/handoffs", {
            "to_actor": "backend",
            "project": alias,
            "goal": "同步架构约束入项目库",
            "gave": [
                {"kind": "architecture", "summary": "自主圆桌绝不代签机主最终决议", "ref": "desk/roundtable.py"},
            ],
            "withheld": [],
            "storage_scope": "project",
            "key": f"seed-mem-{alias}",
        })
        return repo, catalog

    def test_orchestrate_multi_round_convergence_and_never_auto_signs(self):
        self._setup_catalog_and_memory("avalon-core")
        rt = self.owner.call("/api/roundtables", {
            "topic": "评审四方自主圆桌收敛协议与只读沙箱策略",
            "participants": [
                {"actor": "backend", "seat_role": "architect"},
                {"actor": "expert", "seat_role": "security"},
                {"actor": "antigravity", "seat_role": "engineer"},
                {"actor": "frontend", "seat_role": "reviewer"},
            ],
            "project_bindings": [{"alias": "avalon-core", "branch": "master"}],
            "mode": "autonomous",
            "max_rounds": 6,
            "materials": [{"source": "设计基线", "text": "只读沙箱禁止任何写盘或 Shell 元字符。"}],
        })
        rt_id = rt["id"]

        driver = MockDriver(
            responses={
                "backend": [
                    {"stance": "proposal", "text": "建议先执行只读核验再进入两轮交叉评议。", "agree_to_conclude": False},
                    {"stance": "agree", "text": "采纳安全席位关于 8 KiB 输出截断的补充，同意收敛。", "agree_to_conclude": True},
                ],
                "expert": [
                    {
                        "stance": "disagree",
                        "text": "沙箱输出必须经 PRIVATE_MATERIAL 清洗并限制 8 KiB，否则存在隐私风险。",
                        "agree_to_conclude": False,
                        "suggested_verify": {"project": "avalon-core", "command": "git status --short"},
                    },
                    {"stance": "agree", "text": "清洗与截断边界明确，无阻塞分歧，同意提交机主签收。", "agree_to_conclude": True},
                ],
                "antigravity": [
                    {"stance": "analysis", "text": "实现上可通过 subprocess shell=False 与白名单参数校验落地。", "agree_to_conclude": False},
                    {"stance": "agree", "text": "工程边界清晰，同意收敛方案。", "agree_to_conclude": True},
                ],
                "frontend": [
                    {"stance": "question", "text": "需确认暂停后是否立刻中断下一席位调用？", "agree_to_conclude": False},
                    {"stance": "agree", "text": "每步前重载 SQLite 状态可确保立刻停止，同意收敛。", "agree_to_conclude": True},
                ],
            }
        )
        self.relay.roundtable_driver = driver

        res = self.owner.call(f"/api/roundtables/{rt_id}/orchestrate", {
            "verify_commands": ["git status --short", "git log -n 5 --oneline"],
            "auto_conclude_proposal": True,
        })

        self.assertFalse(res["dry_run"])
        self.assertEqual(res["stopped_reason"], "consensus")
        self.assertTrue(res["consensus_reached"])
        self.assertEqual(res["steps_run"], 8)  # 2 rounds * 4 seats -> early stop before max_rounds=6
        self.assertEqual(len(res["verifications_run"]), 2)

        # Verify prompts fed transcript, seat roles, bound project git summary, project_memory & verification evidence.
        last_prompt = driver.calls[-1]["prompt"]
        self.assertIn("席位角色：reviewer", last_prompt)
        self.assertIn("avalon-core", last_prompt)
        self.assertIn("自主圆桌绝不代签机主最终决议", last_prompt)
        self.assertIn("【只读沙箱核验证据】", last_prompt)
        self.assertIn("沙箱输出必须经 PRIVATE_MATERIAL 清洗", last_prompt)

        # Verify consensus_proposal structure & strict rule: NEVER auto-signs!
        proposal = res["consensus_proposal"]
        self.assertTrue(proposal["consensus_reached"])
        self.assertTrue(proposal["ready_for_signoff"])
        self.assertFalse(proposal["auto_signed"])
        self.assertEqual(proposal["evidence_count"], 2)
        self.assertTrue(proposal["decision"])
        self.assertTrue(proposal["consensus"])
        self.assertTrue(any(d["actor"] == "expert" for d in proposal["dissents"]))
        self.assertEqual(len(proposal["suggested_verifications"]), 1)

        # Roundtable MUST remain open with conclusion=None until human owner explicitly signs off!
        live_rt = self.owner.call(f"/api/roundtables/{rt_id}")
        self.assertEqual(live_rt["status"], "open")
        self.assertIsNone(live_rt["conclusion"])

        # Human owner signs off using the proposal.
        signed = self.owner.call(f"/api/roundtables/{rt_id}/conclude", {
            "decision": proposal["decision"],
            "consensus": proposal["consensus"][:5],
            "dissents": proposal["dissents"][:5],
        })
        self.assertEqual(signed["status"], "converged")
        self.assertEqual(signed["conclusion"]["signed_by"], "owner")

    def test_orchestrate_stops_immediately_on_human_pause(self):
        rt = self.owner.call("/api/roundtables", {
            "topic": "人工暂停立即中断测试",
            "participants": ["backend", "expert", "antigravity"],
            "mode": "autonomous",
            "max_rounds": 4,
        })
        rt_id = rt["id"]

        # Case 1: pause injected midway during turn 1 -> orchestrator must stop right away.
        calls = []

        def pause_midway(actor, seat_role, prompt, context):
            calls.append(actor)
            if len(calls) == 1:
                # Simulate human pausing right after first turn finishes (before second turn).
                return {"stance": "analysis", "text": "第一席位发言完成。", "agree_to_conclude": False}
            # On second driver invocation, human pauses BEFORE turn is persisted!
            self.owner.call(f"/api/roundtables/{rt_id}/interject", {
                "action": "pause",
                "text": "人工介入暂停，请停下。",
                "key": "pause-midway",
            })
            return {"stance": "analysis", "text": "这条不应落库。", "agree_to_conclude": False}

        self.relay.roundtable_driver = CallableDriver(pause_midway)
        res = self.owner.call(f"/api/roundtables/{rt_id}/orchestrate", {"max_steps": 10})
        self.assertEqual(res["stopped_reason"], "paused")
        self.assertEqual(res["steps_run"], 1)
        self.assertEqual(res["roundtable"]["status"], "paused")
        # Only turn 1 + moderator pause interjection should exist; turn 2 must NOT be persisted.
        texts = [t["text"] for t in res["roundtable"]["turns"]]
        self.assertIn("第一席位发言完成。", texts)
        self.assertNotIn("这条不应落库。", texts)

        # Case 2: calling orchestrate while already paused stops immediately with 0 steps.
        res2 = self.owner.call(f"/api/roundtables/{rt_id}/orchestrate", {"max_steps": 5})
        self.assertEqual(res2["stopped_reason"], "paused")
        self.assertEqual(res2["steps_run"], 0)

    def test_orchestrate_respects_human_steering_and_resets_consensus(self):
        rt = self.owner.call("/api/roundtables", {
            "topic": "主持人中途定向插话重置共识测试",
            "participants": ["backend", "expert", "antigravity"],
            "mode": "autonomous",
            "max_rounds": 4,
        })
        rt_id = rt["id"]
        seen = []

        def steer_driver(actor, seat_role, prompt, context):
            seen.append((actor, "[主持人插话]" in prompt))
            if len(seen) == 1:
                # Seat 1 initially agrees, then human steers directly to antigravity.
                self.owner.call(f"/api/roundtables/{rt_id}/interject", {
                    "action": "steer",
                    "next_speaker": "antigravity",
                    "text": "请 antigravity 先补充边界条件。",
                    "key": "steer-1",
                })
                return {"stance": "agree", "text": "backend 初步同意。", "agree_to_conclude": True}
            return {"stance": "agree", "text": f"{actor} 响应主持人后同意收敛。", "agree_to_conclude": True}

        self.relay.roundtable_driver = CallableDriver(steer_driver)
        res = self.owner.call(f"/api/roundtables/{rt_id}/orchestrate", {"max_steps": 6})
        # After step 1, human steered next_speaker to antigravity (note: add_turn runs after driver,
        # let's verify moderator interjection appears in subsequent prompts and consensus completes cleanly).
        self.assertEqual(res["stopped_reason"], "consensus")
        self.assertTrue(any(has_mod for _, has_mod in seen[1:]))
        # Because moderator interjected after backend's first agree, backend had to confirm again after interjection.
        self.assertGreaterEqual(res["steps_run"], 4)

    def test_orchestrate_stops_at_max_rounds_and_max_steps(self):
        rt = self.owner.call("/api/roundtables", {
            "topic": "轮次与步数上限边界测试",
            "participants": ["backend", "expert"],
            "mode": "autonomous",
            "max_rounds": 2,
        })
        rt_id = rt["id"]
        self.relay.roundtable_driver = CallableDriver(
            lambda actor, role, prompt, ctx: {"stance": "analysis", "text": f"{actor} 仍有待商榷。", "agree_to_conclude": False}
        )

        # First cap by max_steps=1.
        r1 = self.owner.call(f"/api/roundtables/{rt_id}/orchestrate", {"max_steps": 1})
        self.assertEqual(r1["stopped_reason"], "max_steps")
        self.assertEqual(r1["steps_run"], 1)
        self.assertFalse(r1["consensus_reached"])

        # Continue until max_rounds=2 is exhausted (3 remaining turns: R1 expert, R2 backend, R2 expert).
        r2 = self.owner.call(f"/api/roundtables/{rt_id}/orchestrate", {"max_steps": 20})
        self.assertEqual(r2["stopped_reason"], "max_rounds")
        self.assertEqual(r2["steps_run"], 3)
        self.assertEqual(len(r2["roundtable"]["turns"]), 4)
        self.assertFalse(r2["consensus_reached"])

    def test_orchestrate_dry_run_makes_zero_db_mutations(self):
        self._setup_catalog_and_memory("avalon-core")
        rt = self.owner.call("/api/roundtables", {
            "topic": "Dry-Run 预览不落库测试",
            "participants": [{"actor": "backend", "seat_role": "architect"}, {"actor": "expert", "seat_role": "reviewer"}],
            "project_bindings": ["avalon-core"],
            "mode": "autonomous",
            "max_rounds": 3,
        })
        rt_id = rt["id"]

        res = self.owner.call(f"/api/roundtables/{rt_id}/orchestrate", {
            "dry_run": True,
            "verify_commands": ["git status --short"],
            "auto_conclude_proposal": True,
        })
        self.assertTrue(res["dry_run"])
        self.assertEqual(res["driver"], "mock")
        self.assertEqual(res["stopped_reason"], "consensus")
        self.assertGreaterEqual(len(res["simulated_turns"]), 2)
        self.assertEqual(len(res["planned_verifications"]), 1)
        self.assertTrue(res["consensus_proposal"]["consensus_reached"])
        self.assertFalse(res["consensus_proposal"]["auto_signed"])

        # DB remains completely untouched!
        live = self.owner.call(f"/api/roundtables/{rt_id}")
        self.assertEqual(len(live["turns"]), 0)
        self.assertEqual(len(live["verifications"]), 0)
        self.assertEqual(live["status"], "open")

        # Disallowed verify_commands rejected even in dry_run!
        with self.assertRaises(RemoteError) as bad_cmd:
            self.owner.call(f"/api/roundtables/{rt_id}/orchestrate", {
                "dry_run": True,
                "verify_commands": ["rm -rf ."],
            })
        self.assertEqual(bad_cmd.exception.status, 400)

    def test_project_context_loader_bounds_16kib_and_filters_private_material(self):
        repo, catalog = self._setup_catalog_and_memory("avalon-core")
        # Seed lots of project_memory entries to exceed 16 KiB + inject a tainted row directly into SQLite.
        for i in range(45):
            self.owner.call("/api/handoffs", {
                "to_actor": "backend",
                "project": "avalon-core",
                "goal": f"项目记忆条目 {i}",
                "gave": [{"kind": "architecture", "summary": f"公开架构记录 #{i}: " + ("架构说明" * 90)}],
                "withheld": [],
                "storage_scope": "project",
                "key": f"bulk-mem-{i}",
            })
        # Also directly insert a private-path memory row into SQLite to verify loader filters it out.
        leaked_path = "/home/" + "bob/secret-credentials.env"
        with closing(self.relay.store._connect()) as conn, conn:
            conn.execute(
                "INSERT INTO project_memory(id,scope,project,source_handoff_id,author,kind,summary,ref,created_at) "
                "VALUES (?,?,?,NULL,?,?,?,?,?)",
                ("mem-tainted-1", "demo", "avalon-core", "owner", "constraints",
                 f"不应该泄露的路径 {leaked_path}", "", "2099-01-01T00:00:00Z"),
            )
            conn.commit()

        ctx = load_project_context(
            self.relay.store,
            "demo",
            [{"alias": "avalon-core", "branch": "master"}],
            catalog_path=catalog,
        )
        self.assertLessEqual(ctx["total_bytes"], 16 * 1024)
        self.assertTrue(ctx["truncated"])
        self.assertEqual(len(ctx["projects"]), 1)
        git_info = ctx["projects"][0]["git"]
        self.assertIsNotNone(git_info)
        self.assertEqual(git_info["dirty_count"], 1)
        self.assertTrue(git_info["head"])
        serialized = json.dumps(ctx, ensure_ascii=False)
        self.assertNotIn(str(repo), serialized)
        self.assertNotIn(leaked_path, serialized)
        self.assertIsNone(PRIVATE_MATERIAL.search(serialized))

    def test_local_cli_driver_readonly_ephemeral_and_timeout(self):
        recorded = []

        def fake_runner(argv, **kwargs):
            recorded.append((argv, kwargs))
            leaked_tok = "sk-" + "x" * 28
            payload = json.dumps({
                "stance": "proposal",
                "text": f"只读建议完成，不应保留 {leaked_tok}。",
                "agree_to_conclude": True,
            }, ensure_ascii=False)
            return subprocess.CompletedProcess(argv, 0, stdout=f"```json\n{payload}\n```".encode("utf-8"), stderr=b"")

        def fake_which(exe):
            if exe in {"codex", "claude", "agy"}:
                return f"/usr/bin/{exe}"
            return None

        driver = LocalCLIDriver(timeout=15, which_fn=fake_which, runner=fake_runner)
        self.assertTrue(driver.is_available("backend"))
        out = driver.generate_turn(
            actor="backend",
            seat_role="architect",
            prompt="圆桌提示词",
            context={"roundtable_id": "rt-demo"},
        )
        self.assertEqual(out.stance, "proposal")
        self.assertTrue(out.agree_to_conclude)
        self.assertNotIn("sk-" + "x" * 28, out.text)
        self.assertIsNone(PRIVATE_MATERIAL.search(out.text))

        argv, kwargs = recorded[0]
        self.assertEqual(argv, ["/usr/bin/codex", "exec", "--sandbox", "read-only", "--ephemeral", "-"])
        self.assertFalse(kwargs["shell"])
        self.assertEqual(kwargs["timeout"], 15)
        self.assertEqual(kwargs["creationflags"], getattr(subprocess, "CREATE_NO_WINDOW", 0))

        # Verify antigravity resolves to agy profile.
        cli_name, _, args = driver.resolve_cli("antigravity")
        self.assertEqual(cli_name, "agy")
        self.assertIn("--sandbox", args)

        # Verify TimeoutExpired raises clean DriverError.
        def timeout_runner(argv, **kwargs):
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

        slow_driver = LocalCLIDriver(timeout=5, which_fn=fake_which, runner=timeout_runner)
        with self.assertRaises(DriverError):
            slow_driver.generate_turn(actor="backend", seat_role="engineer", prompt="p", context={})

    def test_model_gateway_driver_loopback_and_roundtable_header(self):
        captured = {}

        class StubGatewayHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                captured["path"] = self.path
                captured["auth"] = self.headers.get("Authorization")
                captured["rt_header"] = self.headers.get("X-Avalon-Roundtable")
                captured["agent_header"] = self.headers.get("X-Avalon-Agent")
                captured["body"] = json.loads(self.rfile.read(length).decode("utf-8"))
                resp = {
                    "id": "chatcmpl-demo",
                    "model": "smart-pool",
                    "choices": [{
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": json.dumps({
                                "stance": "agree",
                                "text": "经网关模型分析，边界清晰可收敛。",
                                "agree_to_conclude": True,
                            }, ensure_ascii=False),
                        },
                    }],
                }
                raw = json.dumps(resp, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        gw_server = HTTPServer(("127.0.0.1", 0), StubGatewayHandler)
        gw_thread = threading.Thread(target=gw_server.serve_forever, daemon=True)
        gw_thread.start()
        try:
            gw_port = gw_server.server_port
            driver = ModelGatewayDriver(port=gw_port, key="demo-loopback-key", model="smart-pool")
            self.assertTrue(driver.is_available())
            turn = driver.generate_turn(
                actor="expert",
                seat_role="security",
                prompt="安全评审提示词",
                context={"roundtable_id": "rt-demo-42"},
            )
            self.assertEqual(turn.stance, "agree")
            self.assertTrue(turn.agree_to_conclude)
            self.assertEqual(captured["path"], "/v1/chat/completions")
            self.assertEqual(captured["auth"], "Bearer demo-loopback-key")
            self.assertEqual(captured["rt_header"], "rt-demo-42")
            self.assertEqual(captured["agent_header"], "expert")
        finally:
            gw_server.shutdown()
            gw_server.server_close()

    def test_parse_structured_turn_and_verify_output_scrubbing(self):
        # Disagree MUST force agree_to_conclude=False.
        t1 = parse_structured_turn({
            "stance": "disagree",
            "text": "存在安全隐患",
            "agree_to_conclude": True,
        })
        self.assertEqual(t1.stance, "disagree")
        self.assertFalse(t1.agree_to_conclude)

        # Plain prose fallback wraps safely and scrubs private paths.
        t2 = parse_structured_turn("建议检查 " + "/home/" + "alice/project.txt 后再决定。")
        self.assertEqual(t2.stance, "analysis")
        self.assertFalse(t2.agree_to_conclude)
        self.assertIsNone(PRIVATE_MATERIAL.search(t2.text))

        # Verify command validator allows python3 -m probes.publication_check and rejects extra args.
        argv, disp = validate_verify_command("python3 -m probes.publication_check")
        self.assertEqual(argv[1:], ["-m", "probes.publication_check"])
        self.assertEqual(disp, "python3 -m probes.publication_check")

        # Verify sandbox runner caps output at <= 8 KiB.
        repo = _make_git_repo(Path(self.tmp.name), "cap-repo")
        ev = run_sandbox_verify("cap-repo", repo, "git log -n 5 --oneline")
        self.assertEqual(ev["exit_code"], 0)
        self.assertLessEqual(len(ev["stdout_excerpt"].encode("utf-8")), 8 * 1024)
        self.assertIsNone(PRIVATE_MATERIAL.search(ev["stdout_excerpt"]))


if __name__ == "__main__":
    unittest.main()
