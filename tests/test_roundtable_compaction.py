"""Tests for Avalon Roundtable lossless zlib context cards, rolling compaction & 3-tier prompt assembly."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
import zlib

from desk import roundtable
from desk.admin import add_byoa_agent, add_collaborator, init
from desk.handoff_mcp import init_actor
from desk.roundtable_compaction import (
    INLINE_COMPRESS_THRESHOLD,
    MAX_UNCOMPRESSED_TEXT_BYTES,
    assemble_layered_prompt_context,
    decode_large_text,
    encode_large_text,
    extract_card_summary,
    maybe_compact_turns,
)
from desk.roundtable_orchestrator import build_debate_prompt
from desk.server import Relay
from desk.worker import Client, RemoteError


class RoundtableCompactionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name) / ".relay"
        init(self.state, seed_demo=True)
        init_actor(self.state, "antigravity", name="Antigravity", location="Linux", scopes=["demo"])
        add_collaborator(self.state, "alice", name="Alice", location="Partner Desk")
        add_byoa_agent(self.state, "alice-codex", name="Alice Codex", principal_actor="alice", location="Alice Laptop")
        self.relay = Relay(("127.0.0.1", 0), self.state)
        self.thread = threading.Thread(target=self.relay.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.relay.server_port}"
        self.owner = Client(self.url, (self.state / "tokens/owner").read_text(encoding="utf-8").strip())
        self.alice = Client(self.url, (self.state / "tokens/alice").read_text(encoding="utf-8").strip())
        self.alice_agent = Client(self.url, (self.state / "tokens/alice-codex").read_text(encoding="utf-8").strip())
        self.backend = Client(self.url, (self.state / "tokens/backend").read_text(encoding="utf-8").strip())

    def tearDown(self):
        self.relay.shutdown()
        self.relay.server_close()
        self.tmp.cleanup()

    def _create_multi_human_rt(self, key="rt-compact-1"):
        return self.owner.call("/api/roundtables", {
            "topic": "大文档与长讨论分层压缩验证圆桌",
            "visibility": "multi_human",
            "humans": ["alice"],
            "participants": [
                {"actor": "backend", "seat_role": "architect"},
                {"actor": "alice-codex", "seat_role": "engineer", "agent_mode": "byoa_mcp", "principal_actor": "alice"},
            ],
            "key": key,
        })

    def test_encode_decode_large_text_helpers_and_summary(self):
        small = "短上下文内容，无需压缩。"
        text_col, gz_col, bsize = encode_large_text(small)
        self.assertIsNone(gz_col)
        self.assertEqual(bsize, len(small.encode("utf-8")))
        self.assertEqual(decode_large_text(text_col, gz_col), small)

        big = ("def reconcile_ledger(batch_id: str) -> dict:\n"
               "    # 跨节点幂等核对与回滚保护\n"
               "    return {'ok': True, 'batch': batch_id}\n") * 1200
        self.assertGreater(len(big.encode("utf-8")), 120 * 1024)
        self.assertLessEqual(len(big.encode("utf-8")), MAX_UNCOMPRESSED_TEXT_BYTES)
        t_col, g_col, big_bytes = encode_large_text(big)
        self.assertIsNotNone(g_col)
        self.assertGreater(big_bytes, INLINE_COMPRESS_THRESHOLD)
        self.assertLess(len(g_col), big_bytes)
        self.assertEqual(zlib.decompress(g_col).decode("utf-8"), big)
        self.assertEqual(decode_large_text(t_col, g_col), big)

        summary = extract_card_summary("支付幂等设计", big, max_chars=480)
        self.assertTrue(summary)
        self.assertLessEqual(len(summary), 520)

    def test_large_multi_source_context_cards_lossless_zlib_privacy_pin_and_withdraw(self):
        rt = self._create_multi_human_rt("rt-cards-1")
        rt_id = rt["id"]

        # >120 KiB multi-source card with CJK + code blocks.
        large_content = "\n".join(
            f"## 章节 {i:03d}\n"
            f"模块 payments/idempotency_{i:03d}.py 处理幂等键校验与状态机转移，防止重复扣款。\n"
            f"```python\n"
            f"def check_idempotency_{i:03d}(key: str, amount: int) -> bool:\n"
            f"    return bool(key and amount > 0)\n"
            f"```\n"
            for i in range(620)
        )
        raw_bytes = len(large_content.encode("utf-8"))
        self.assertGreater(raw_bytes, 120 * 1024)

        created = self.alice.call(f"/api/roundtables/{rt_id}/cards", {
            "title": "支付幂等改造完整设计稿",
            "content": large_content,
            "source_node": "partner-workstation-a",
            "project_alias": "payments-core",
            "branch_ref": "feat/idempotency-v2",
            "commit_head": "a1b2c3d4",
            "key": "card-large-1",
        })
        card = created.get("card", created)
        cid = card["id"]
        self.assertEqual(card["owner_actor"], "alice")
        self.assertEqual(card["source_node"], "partner-workstation-a")
        self.assertEqual(card["project_alias"], "payments-core")
        self.assertEqual(card["branch_ref"], "feat/idempotency-v2")
        self.assertEqual(card["commit_head"], "a1b2c3d4")
        self.assertEqual(card["byte_size"], raw_bytes)

        # Verify SQLite stores lossless zlib blob smaller than original.
        with closing(sqlite3.connect(self.state / "central.sqlite")) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT content_gzip, byte_size, pinned, withdrawn_at FROM roundtable_context_cards WHERE id = ?",
                (cid,),
            ).fetchone()
            self.assertIsNotNone(row)
            self.assertIsNotNone(row["content_gzip"])
            self.assertEqual(row["byte_size"], raw_bytes)
            self.assertLess(len(row["content_gzip"]), raw_bytes)
            self.assertEqual(zlib.decompress(row["content_gzip"]).decode("utf-8"), large_content)

        # Full lossless retrieval via GET /cards/{cid}.
        fetched = self.owner.call(f"/api/roundtables/{rt_id}/cards/{cid}")
        fetched_card = fetched.get("card", fetched)
        self.assertEqual(fetched_card["content"], large_content)
        self.assertEqual(fetched_card["byte_size"], raw_bytes)

        # List manifest returns lightweight index with metadata & summary.
        listed = self.owner.call(f"/api/roundtables/{rt_id}/cards")
        cards_list = listed.get("cards", [])
        self.assertEqual(len(cards_list), 1)
        self.assertEqual(cards_list[0]["id"], cid)
        self.assertTrue(cards_list[0]["summary"])

        # PRIVATE_MATERIAL rejection on context cards (home path & API secret).
        leaked_home = "/home/" + "alice/private-secrets.env"
        with self.assertRaises(RemoteError) as bad_path:
            self.alice.call(f"/api/roundtables/{rt_id}/cards", {
                "title": "含路径泄露的卡片",
                "content": f"请检查 {leaked_home} 配置文件",
                "key": "card-leak-1",
            })
        self.assertEqual(bad_path.exception.status, 400)

        leaked_key = "sk-" + "a" * 28
        with self.assertRaises(RemoteError) as bad_key:
            self.alice.call(f"/api/roundtables/{rt_id}/cards", {
                "title": "含密钥泄露的卡片",
                "content": f"token={leaked_key}",
                "key": "card-leak-2",
            })
        self.assertEqual(bad_key.exception.status, 400)

        # Pin and unpin card.
        pinned_res = self.owner.call(f"/api/roundtables/{rt_id}/cards/{cid}/pin", {"pinned": True})
        pinned_card = pinned_res.get("card", pinned_res)
        self.assertTrue(pinned_card["pinned"])

        # Withdraw card -> tombstone set, excluded from active context.
        withdrawn_res = self.alice.call(f"/api/roundtables/{rt_id}/cards/{cid}/withdraw", {})
        withdrawn_card = withdrawn_res.get("card", withdrawn_res)
        self.assertTrue(withdrawn_card.get("withdrawn_at"))
        self.assertEqual(withdrawn_card.get("withdrawn_by"), "alice")

    def test_long_discussion_triggers_rolling_compaction_preserving_attribution_and_dissents(self):
        rt = self._create_multi_human_rt("rt-rolling-compact")
        rt_id = rt["id"]

        # Create 22 substantial turns (>16 turn raw window and >24 KiB budget) with attribution & dissents.
        filler = "架构边界分析：需要保证多人类并发讨论与幂等落库一致，避免跨节点状态漂移。" * 25
        for i in range(1, 23):
            if i == 3:
                self.alice.call(f"/api/roundtables/{rt_id}/turns", {
                    "text": f"[关键异议 #{i}] 反对直接共享宿主机 git 历史，必须改为只读卡片提交。{filler}",
                    "stance": "disagree",
                    "key": f"turn-long-{i}",
                })
            elif i % 3 == 0:
                self.alice_agent.call(f"/api/roundtables/{rt_id}/turns", {
                    "text": f"[BYOA 分析 #{i}] 建议采用分层摘要与按需拉取卡片原文。{filler}",
                    "stance": "proposal",
                    "key": f"turn-long-{i}",
                })
            elif i % 2 == 0:
                self.alice.call(f"/api/roundtables/{rt_id}/turns", {
                    "text": f"[Alice 讨论 #{i}] 同意对长讨论自动做滚动结构化摘要。{filler}",
                    "stance": "analysis",
                    "key": f"turn-long-{i}",
                })
            else:
                self.owner.call(f"/api/roundtables/{rt_id}/turns", {
                    "text": f"[Owner 讨论 #{i}] 确认保留各方立场归属与异议记录。{filler}",
                    "stance": "analysis",
                    "key": f"turn-long-{i}",
                })

        # Trigger compaction via HTTP endpoint (or automatic trigger).
        compact_res = self.owner.call(f"/api/roundtables/{rt_id}/compact", {})
        with closing(sqlite3.connect(self.state / "central.sqlite")) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT * FROM roundtable_compactions WHERE roundtable_id = ? ORDER BY seq_to ASC",
                (rt_id,),
            ).fetchall()
            self.assertGreaterEqual(len(rows), 1, f"Expected compaction row, got response: {compact_res}")
            latest = rows[-1]
            self.assertLessEqual(latest["seq_from"], latest["seq_to"])
            self.assertGreater(latest["source_bytes"], 0)
            self.assertGreater(latest["compacted_bytes"], 0)
            # Rolling compactions span from early turns through later turns, preserving attribution & dissents.
            self.assertEqual(rows[0]["seq_from"], 1)
            all_summaries = "\n".join(r["summary_json"] for r in rows)
            self.assertIn("alice", all_summaries)
            self.assertIn("反对直接共享宿主机 git 历史", all_summaries)
            self.assertIn("alice-codex", all_summaries)

        # Calling maybe_compact_turns again immediately without new turns should not duplicate already-compacted seqs.
        with closing(self.relay.store._connect()) as conn:
            second = maybe_compact_turns(conn, rt_id, raw_window_turns=16, raw_budget_bytes=24576)
            conn.commit()
        self.assertIsNone(second)

    def test_three_tier_assemble_layered_prompt_context_skips_excluded_redacted_withdrawn_and_pending(self):
        rt = self._create_multi_human_rt("rt-layered-3tier")
        rt_id = rt["id"]

        # 1. Add active normal card, active pinned card, and a withdrawn card.
        c_normal = self.owner.call(f"/api/roundtables/{rt_id}/cards", {
            "title": "常规设计卡片",
            "content": "NORMAL_CARD_BODY: 模块接口契约与错误码规范。",
            "project_alias": "avalon-core",
            "branch_ref": "main",
            "commit_head": "1111aaa",
            "key": "c-normal",
        })
        c_normal_id = c_normal.get("card", c_normal)["id"]

        c_pinned = self.owner.call(f"/api/roundtables/{rt_id}/cards", {
            "title": "置顶红线规范",
            "content": "PINNED_CARD_SECRET_FREE_SPEC: 所有多人圆桌默认零共享宿主记忆。",
            "project_alias": "avalon-core",
            "branch_ref": "main",
            "commit_head": "2222bbb",
            "pinned": True,
            "key": "c-pinned",
        })
        c_pinned_id = c_pinned.get("card", c_pinned)["id"]
        self.owner.call(f"/api/roundtables/{rt_id}/cards/{c_pinned_id}/pin", {"pinned": True})

        c_withdrawn = self.alice.call(f"/api/roundtables/{rt_id}/cards", {
            "title": "已撤回敏感草案卡片",
            "content": "WITHDRAWN_CARD_MUST_NOT_APPEAR_IN_PROMPT_XYZ",
            "key": "c-withdrawn",
        })
        c_withdrawn_id = c_withdrawn.get("card", c_withdrawn)["id"]
        self.alice.call(f"/api/roundtables/{rt_id}/cards/{c_withdrawn_id}/withdraw", {})

        # 2. Add normal published turns, redacted turn, excluded_from_context turn, and pending_principal draft.
        t_ok = self.owner.call(f"/api/roundtables/{rt_id}/turns", {
            "text": "VISIBLE_PUBLISHED_TURN_ALPHA: 请围绕置顶红线展开讨论。",
            "stance": "analysis",
            "key": "t-ok",
        })
        t_redact_resp = self.alice.call(f"/api/roundtables/{rt_id}/turns", {
            "text": "REDACTED_TURN_MUST_NOT_LEAK_BETA",
            "stance": "analysis",
            "key": "t-redact",
        })
        t_redact_id = t_redact_resp["turns"][-1]["id"]
        self.alice.call(f"/api/roundtables/{rt_id}/turns/{t_redact_id}/redact", {
            "redacted": True,
            "excluded_from_context": True,
        })

        t_excl_resp = self.alice.call(f"/api/roundtables/{rt_id}/turns", {
            "text": "EXCLUDED_TURN_MUST_NOT_LEAK_GAMMA",
            "stance": "analysis",
            "key": "t-excl",
        })
        t_excl_id = t_excl_resp["turns"][-1]["id"]
        with closing(sqlite3.connect(self.state / "central.sqlite")) as conn:
            conn.execute("UPDATE roundtable_turns SET excluded_from_context = 1 WHERE id = ?", (t_excl_id,))
            conn.commit()

        # Enable human_gated on alice-codex and post a pending_principal draft.
        with closing(sqlite3.connect(self.state / "central.sqlite")) as conn:
            conn.execute(
                "UPDATE roundtable_participants SET speak_policy = 'human_gated' "
                "WHERE roundtable_id = ? AND actor = 'alice-codex'",
                (rt_id,),
            )
            conn.commit()
        self.alice_agent.call(f"/api/roundtables/{rt_id}/turns", {
            "text": "PENDING_DRAFT_MUST_NOT_LEAK_DELTA",
            "stance": "proposal",
            "key": "t-pending",
        })

        # Fetch full RT details + full card rows + compactions and test assemble_layered_prompt_context & build_debate_prompt.
        rt_view = self.owner.call(f"/api/roundtables/{rt_id}")
        with closing(sqlite3.connect(self.state / "central.sqlite")) as conn:
            conn.row_factory = sqlite3.Row
            all_cards = [dict(r) for r in conn.execute(
                "SELECT * FROM roundtable_context_cards WHERE roundtable_id = ? ORDER BY created_at ASC", (rt_id,)
            ).fetchall()]
            all_turns = [dict(r) for r in conn.execute(
                "SELECT * FROM roundtable_turns WHERE roundtable_id = ? ORDER BY seq ASC", (rt_id,)
            ).fetchall()]
            all_compactions = [dict(r) for r in conn.execute(
                "SELECT * FROM roundtable_compactions WHERE roundtable_id = ? ORDER BY seq_to ASC", (rt_id,)
            ).fetchall()]

        layered = assemble_layered_prompt_context(rt_view, all_cards, all_compactions, all_turns)
        combined = json.dumps(layered, ensure_ascii=False)

        # Layer 1 manifest has normal & pinned cards, skips withdrawn.
        self.assertIn(c_normal_id, layered["card_manifest_text"])
        self.assertIn(c_pinned_id, layered["card_manifest_text"])
        self.assertNotIn(c_withdrawn_id, layered["card_manifest_text"])
        self.assertNotIn("WITHDRAWN_CARD_MUST_NOT_APPEAR_IN_PROMPT_XYZ", combined)

        # Layer 2 has pinned card text & published turn, skips redacted, excluded & pending_principal.
        self.assertIn("PINNED_CARD_SECRET_FREE_SPEC", layered["pinned_cards_text"])
        self.assertIn("VISIBLE_PUBLISHED_TURN_ALPHA", combined)
        self.assertNotIn("REDACTED_TURN_MUST_NOT_LEAK_BETA", combined)
        self.assertNotIn("EXCLUDED_TURN_MUST_NOT_LEAK_GAMMA", combined)
        self.assertNotIn("PENDING_DRAFT_MUST_NOT_LEAK_DELTA", combined)

        # Also verify build_debate_prompt enforces the exact same privacy filtering.
        prompt = build_debate_prompt(
            rt_view,
            actor="backend",
            seat_role="architect",
            project_context={"projects": [], "total_bytes": 0, "truncated": False},
            store=self.relay.store,
        )
        self.assertIn("VISIBLE_PUBLISHED_TURN_ALPHA", prompt)
        self.assertIn("PINNED_CARD_SECRET_FREE_SPEC", prompt)
        self.assertNotIn("WITHDRAWN_CARD_MUST_NOT_APPEAR_IN_PROMPT_XYZ", prompt)
        self.assertNotIn("REDACTED_TURN_MUST_NOT_LEAK_BETA", prompt)
        self.assertNotIn("EXCLUDED_TURN_MUST_NOT_LEAK_GAMMA", prompt)
        self.assertNotIn("PENDING_DRAFT_MUST_NOT_LEAK_DELTA", prompt)

    def test_legacy_inline_materials_over_16kib_still_rejected_400(self):
        # Legacy owner_only inline materials > 16 KiB still rejected with 400.
        with self.assertRaises(RemoteError) as rej1:
            self.owner.call("/api/roundtables", {
                "topic": "老接口 inline materials 16 KiB 红线回归",
                "participants": ["backend"],
                "materials": [{"source": "huge", "text": "x" * 17000}],
            })
        self.assertEqual(rej1.exception.status, 400)

        # Multi-human inline materials > 16 KiB also rejected with 400 (must use context cards instead).
        with self.assertRaises(RemoteError) as rej2:
            self.owner.call("/api/roundtables", {
                "topic": "多人室 inline materials 16 KiB 红线回归",
                "visibility": "multi_human",
                "humans": ["alice"],
                "participants": ["backend"],
                "materials": [{"source": "huge", "text": "y" * 17000}],
            })
        self.assertEqual(rej2.exception.status, 400)

        # Large multi-human turn (>20 KiB) succeeds cleanly via zlib lossless storage!
        rt = self._create_multi_human_rt("rt-large-turn")
        big_turn = ("多人深度技术分析内容：阐述分布式一致性和状态机收敛细节。\n" * 400).strip()
        self.assertGreater(len(big_turn.encode("utf-8")), 20 * 1024)
        res = self.alice.call(f"/api/roundtables/{rt['id']}/turns", {
            "text": big_turn,
            "stance": "analysis",
            "key": "big-turn-1",
        })
        self.assertEqual(res["turns"][-1]["text"], big_turn)


if __name__ == "__main__":
    unittest.main()
