"""Tests for structured project handoff ledger and the four information-passing rules."""
from contextlib import closing
import json
from pathlib import Path
import tempfile
import threading
import unittest
from urllib import error, request

from desk.admin import init
from desk.handoff_mcp import RelayMCPBridge, init_actor
from desk.server import Relay
from desk.worker import Client, RemoteError


class HandoffDemoTests(unittest.TestCase):
    def test_demo_real_events_receipt_and_cleanup(self):
        from desk.handoff_demo import read_sample, sample
        with sample() as (url, state, receiver, packet, events):
            owner = RelayMCPBridge(url, (state / "tokens/owner").read_text().strip(), "owner")
            path = "/api/handoffs/" + packet["id"]
            text = "演示只改布局"
            note = owner.client.call(path + "/guidance", {"kind": "correction", "key": "demo-only", "text": text})
            event = events.get(timeout=2)
            self.assertEqual(event["event"], "handoff.updated")
            self.assertEqual(event["data"]["id"], packet["id"])
            self.assertNotIn(text, str(event))
            self.assertTrue(read_sample(receiver, packet))
            self.assertEqual(events.get(timeout=2)["data"]["actor"], receiver.actor)
            stored = owner.client.call(path)["guidance"][0]
            self.assertEqual(stored["id"], note["id"])
            self.assertTrue(stored["acknowledged_at"])
        self.assertFalse(state.exists())


class StructuredHandoffTests(unittest.TestCase):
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
        self.agy = Client(self.url, (self.state / "tokens/antigravity").read_text().strip())
        self.expert = Client(self.url, (self.state / "tokens/expert").read_text().strip())

    def tearDown(self):
        self.relay.shutdown()
        self.relay.server_close()
        self.tmp.cleanup()

    def test_full_codex_to_antigravity_handoff_and_four_rules(self):
        # 1. Codex pushes a structured handoff to Antigravity (storage_scope=task by default).
        created = self.codex.call("/api/handoffs", {
            "to_actor": "antigravity",
            "project": "avalon-core",
            "goal": "继续实现圆桌与反代插件模块",
            "branch": "master",
            "commit_ref": "ec7f29f",
            "gave": [
                {"kind": "status", "summary": "已完成基线入库与 AGPL-3.0 许可证"},
                {"kind": "files", "summary": "核心入口在 desk/server.py", "ref": "desk/server.py"},
            ],
            "withheld": [
                {"item": "本机未提交调试草稿", "reason": "与本次续接目标无关，避免污染上下文"},
            ],
            "next_steps": ["编写单测并验证"],
            "storage_scope": "task",
            "key": "handoff-k1",
        })
        hid = created["id"]
        self.assertEqual(created["status"], "open")
        self.assertFalse(created["archived"])
        self.assertEqual(len(created["gave"]), 2)
        self.assertEqual(len(created["withheld"]), 1)

        # Idempotent retry returns the same handoff.
        again = self.codex.call("/api/handoffs", {
            "to_actor": "antigravity",
            "project": "avalon-core",
            "goal": "继续实现圆桌与反代插件模块",
            "gave": [{"kind": "status", "summary": "重复提交"}],
            "withheld": [],
            "key": "handoff-k1",
        })
        self.assertEqual(again["id"], hid)

        # Rule 1 (Default zero-sharing): Expert is neither sender nor recipient -> 403 and empty inbox.
        self.assertEqual(self.expert.call("/api/handoffs")["handoffs"], [])
        with self.assertRaises(RemoteError) as denied:
            self.expert.call(f"/api/handoffs/{hid}")
        self.assertEqual(denied.exception.status, 403)

        # Owner CAN audit the handoff and its linked relay thread.
        owner_view = self.owner.call(f"/api/handoffs/{hid}")
        self.assertEqual(owner_view["id"], hid)
        post = self.owner.call(f"/api/threads/{created['thread_id']}")
        self.assertTrue(any(m["details"].get("handoff_id") == hid for m in post["messages"]))

        # Antigravity sees it in inbox and claims lease via take.
        inbox = self.agy.call("/api/handoffs?role=inbox")
        self.assertEqual([h["id"] for h in inbox["handoffs"]], [hid])
        taken = self.agy.call(f"/api/handoffs/{hid}/take", {"key": "take-1"})
        self.assertEqual(taken["status"], "taken")
        self.assertTrue(taken["lease"])

        # Rule 2 (Explicit need): empty need or missing purpose is rejected.
        with self.assertRaises(RemoteError) as bad_need:
            self.agy.call(f"/api/handoffs/{hid}/context-requests", {
                "need": [], "purpose": "补看上下文", "key": "req-bad",
            })
        self.assertEqual(bad_need.exception.status, 400)

        # Valid pull request with structured need.
        ctx_req = self.agy.call(f"/api/handoffs/{hid}/context-requests", {
            "need": [
                {"kind": "decisions", "description": "模型网关插件接口的取舍结论", "max_items": 3},
            ],
            "purpose": "确保新增反代插件不破坏现有路由契约",
            "key": "req-1",
        })
        rid = ctx_req["id"]
        self.assertEqual(ctx_req["status"], "pending")

        # Codex sees pending context request awaiting holder judgment.
        codex_inbox = self.codex.call("/api/handoffs")
        self.assertEqual([r["id"] for r in codex_inbox["pending_context_requests"]], [rid])

        # Rule 3 (Holder judgment): partial decision without withheld is rejected; third party rejected.
        with self.assertRaises(RemoteError) as no_withheld:
            self.codex.call(f"/api/handoffs/{hid}/context-requests/{rid}/deliver", {
                "decision": "partial",
                "gave": [{"kind": "decisions", "summary": "保持单上游向后兼容"}],
                "withheld": [],
                "key": "del-bad",
            })
        self.assertEqual(no_withheld.exception.status, 400)

        with self.assertRaises(RemoteError) as wrong_holder:
            self.expert.call(f"/api/handoffs/{hid}/context-requests/{rid}/deliver", {
                "decision": "granted",
                "gave": [{"kind": "decisions", "summary": "越权交付"}],
                "withheld": [],
                "key": "del-expert",
            })
        self.assertEqual(wrong_holder.exception.status, 403)

        delivered = self.codex.call(f"/api/handoffs/{hid}/context-requests/{rid}/deliver", {
            "decision": "partial",
            "gave": [{"kind": "decisions", "summary": "保持现有单上游 gateway.json 语法 100% 兼容"}],
            "withheld": [{"item": "个人测试密钥名列表", "reason": "仅限本机运维，无需进入开发上下文"}],
            "storage_scope": "task",
            "key": "del-1",
        })
        self.assertEqual(delivered["status"], "partial")
        self.assertEqual(len(delivered["gave"]), 1)

        # Project memory is still empty because everything so far is storage_scope="task".
        self.assertEqual(self.agy.call("/api/project-memory?project=avalon-core")["items"], [])

        # Rule 4 (One-task-one-use) + Storage Criterion: finish auto-archives task context,
        # while explicitly promoted entries enter project_memory.
        finished = self.agy.call(f"/api/handoffs/{hid}/finish", {
            "status": "completed",
            "summary": "已接手并完成模型网关插件与单测",
            "verification": "unittest 100% pass",
            "artifacts": ["desk/model_plugins.py"],
            "lease": taken["lease"],
            "promote_to_project": [
                {"kind": "architecture", "summary": "网关兼容单上游与 upstreams 故障转移池", "ref": "desk/model_gateway.py"},
            ],
            "key": "fin-1",
        })
        self.assertEqual(finished["status"], "completed")
        self.assertTrue(finished["archived"])
        # Task-scoped gave payload is withheld from active view once archived.
        self.assertEqual(finished["gave"], [])
        self.assertEqual(self.agy.call("/api/handoffs?role=inbox")["handoffs"], [])

        # Only the explicitly promoted item exists in project memory.
        mem = self.agy.call("/api/project-memory?project=avalon-core")["items"]
        self.assertEqual(len(mem), 1)
        self.assertEqual(mem[0]["kind"], "architecture")

    def test_guidance_visible_only_to_owner_and_executor_with_explicit_ack(self):
        packet = self.codex.call("/api/handoffs", {
            "to_actor": "antigravity", "project": "sample", "goal": "核对样例",
            "gave": [{"kind": "files", "summary": "只读样例"}], "withheld": [],
            "key": "guidance-sample"})
        h = packet["id"]
        path = f"/api/handoffs/{h}/guidance"
        agent = RelayMCPBridge(self.url, (self.state / "tokens/antigravity").read_text().strip(), "antigravity")
        body = {"kind": "context", "text": "只读核对版本，不修改源文件", "key": "note-one"}
        for client in (self.codex, self.agy, self.expert):
            with self.assertRaises(RemoteError) as exc:
                client.call(path, body)
            self.assertEqual(exc.exception.status, 403)
        for bad in ({"text": "Bearer " + "example"}, {"kind": "force"}, {"text": " "},
                    {"target": "expert"}, {"text": "q"*1001}, {"key": ""}):
            with self.assertRaises(RemoteError) as exc:
                self.owner.call(path, body | bad)
            self.assertEqual(exc.exception.status, 400)
        note = self.owner.call(path, body)
        self.assertEqual(note, self.owner.call(path, body))
        with self.assertRaises(RemoteError) as exc:
            self.owner.call(path, body | {"text": "different"})
        self.assertEqual(exc.exception.status, 409)
        self.assertNotIn("guidance", self.codex.call(f"/api/handoffs/{h}"))
        taken = agent.call("handoff_take", {"handoff_id": h})
        self.assertEqual([n["text"] for n in taken["guidance"]], [body["text"]])
        correction = self.owner.call(path, {"kind": "correction", "key": "note-two", "text": "改为核对第二份样例"})
        self.assertEqual(len(agent.call("handoff_inbox", {"role": "inbox"})["handoffs"][0]["guidance"]), 2)
        self.assertIsNone(agent.call("handoff_read", {"handoff_id": h})["guidance"][1]["acknowledged_at"])
        with self.assertRaises(RemoteError) as unfinished:
            self.agy.call(f"/api/handoffs/{h}/finish", {"status": "completed", "summary": "过早完成",
                                                       "lease": taken["lease"]})
        self.assertEqual(unfinished.exception.status, 409)
        ack = f"{path}/{correction['id']}/ack"
        for client, lease, status in ((self.owner, taken["lease"], 403), (self.agy, "expired", 409)):
            with self.assertRaises(RemoteError) as exc:
                client.call(ack, {"lease": lease})
            self.assertEqual(exc.exception.status, status)
        args = {"handoff_id": h, "note_id": correction["id"], "lease": taken["lease"]}
        received = agent.call("handoff_ack_guidance", args)
        self.assertTrue(received["acknowledged_at"])
        self.assertEqual(received, agent.call("handoff_ack_guidance", args))
        current = self.owner.call(f"/api/handoffs/{h}")
        self.assertIsNone(current["guidance"][0]["acknowledged_at"])
        self.assertEqual(current["guidance"][1]["acknowledged_at"], received["acknowledged_at"])
        thread = self.owner.call("/api/threads/" + packet["thread_id"])
        self.assertNotIn(body["text"], str(thread))
        self.assertNotIn("第二份样例", str(thread))
        self.assertEqual(sum(m["details"].get("action") == "guidance" for m in thread["messages"]), 2)
        self.assertFalse(thread["tasks"])
        agent.call("handoff_finish", {"handoff_id": h, "summary": "已核验", "lease": taken["lease"]})
        with self.assertRaises(RemoteError) as exc:
            self.owner.call(path, body | {"key": "too-late"})
        self.assertEqual(exc.exception.status, 409)
        with closing(self.relay.store._connect()) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM handoff_guidance").fetchone()[0], 0)

    def test_private_material_and_missing_withheld_rejected(self):
        # Missing withheld rejected.
        with self.assertRaises(RemoteError) as exc1:
            self.codex.call("/api/handoffs", {
                "to_actor": "antigravity",
                "project": "p1",
                "goal": "续接任务",
                "gave": [{"kind": "status", "summary": "ok"}],
            })
        self.assertEqual(exc1.exception.status, 400)

        # Secret/private key rejected by PRIVATE_MATERIAL scanner.
        with self.assertRaises(RemoteError) as exc2:
            self.codex.call("/api/handoffs", {
                "to_actor": "antigravity",
                "project": "p1",
                "goal": "续接任务",
                "gave": [{"kind": "status", "summary": "token is sk-" + "a" * 30}],
                "withheld": [],
            })
        self.assertEqual(exc2.exception.status, 400)


if __name__ == "__main__":
    unittest.main()
