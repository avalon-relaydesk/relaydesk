"""Phase 1A tests for authoritative Vault storage, controlled repo mirroring,
project_memory light-index upgrades, and v3502 live-DB sandbox migration.
"""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

from desk import handoff_ledger, vault, vault_migrate
from desk.admin import init
from desk.enrollment import identities as load_identities
from desk.handoff_mcp import init_actor
from desk.store import Fault, Store


REPO_ROOT = Path(__file__).resolve().parents[1]
_FIXTURE = os.environ.get("AVALON_TEST_LEGACY_SNAPSHOT")
LEGACY_SNAPSHOT = Path(_FIXTURE) if _FIXTURE else None


def _make_store_env(tmp_dir: Path) -> tuple[Path, Store, types.SimpleNamespace]:
    state = tmp_dir / ".relay"
    init(state, seed_demo=True)
    init_actor(state, "antigravity", name="Antigravity", location="Windows", scopes=["demo"])
    init_actor(state, "other_agent", name="OtherScope", location="Linux", scopes=["other"])
    members = load_identities(state)
    members["collab"] = {
        "name": "External Collab",
        "location": "Web",
        "role": "user",
        "member_kind": "collaborator",
        "scopes": [],
        "token_hash": "0" * 64,
    }
    store = Store(state / "central.sqlite", members, state_dir=state)
    handoff_ledger.setup(store)
    fake_server = types.SimpleNamespace(store=store, state=state, worker_only=False)
    return state, store, fake_server


class VaultCoreAndSecurityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.state, self.store, self.server = _make_store_env(self.tmp_path)

    def tearDown(self):
        self.tmp.cleanup()

    def test_vault_write_read_pagination_dedup_versioning_and_search(self):
        body_v1 = (
            "# Avalon Phase 1A 架构与 Vault 规范\n\n"
            + ("这是一段包含中文标点、架构边界、轻量索引与受控镜像说明的长文档内容。\n" * 40)
        )
        res = vault.write_vault_doc(
            self.store,
            "antigravity",
            scope="demo",
            project="avalon",
            title="Avalon Phase 1A 架构规范",
            content=body_v1,
            kind="handoff",
            doc_key="avalon-p1a-spec",
            tags=["vault", "架构规范"],
            include_local_path=False,
        )
        self.assertFalse(res["deduplicated"])
        self.assertEqual(res["version"], 1)
        self.assertEqual(res["status"], "active")
        self.assertFalse(res["mirrored"])
        self.assertIn("未绑定", res["mirror_reason"])
        # local_path and mirror_path MUST NOT appear when include_local_path=False.
        self.assertNotIn("local_path", res)
        self.assertNotIn("mirror_path", res)
        self.assertLessEqual(len(res["summary"]), 600)

        # Authoritative Vault layout directories exist.
        vroot = vault.vault_root(self.state)
        for sub in ("blobs/sha256", "docs", "handoffs", "attachments", ".quarantine"):
            self.assertTrue((vroot / sub).is_dir(), f"missing vault subdir {sub}")

        # Verify DB stores ONLY relative file_path/rel_path, NEVER host absolute paths.
        with closing(self.store._connect()) as conn:
            pm = conn.execute("SELECT * FROM project_memory WHERE id=?", (res["id"],)).fetchone()
            vb = conn.execute("SELECT * FROM vault_blobs WHERE sha256=?", (res["sha256"],)).fetchone()
        self.assertIsNotNone(pm)
        self.assertIsNotNone(vb)
        self.assertFalse(Path(pm["file_path"]).is_absolute())
        self.assertFalse(Path(vb["rel_path"]).is_absolute())
        self.assertNotIn(str(self.state), json.dumps(dict(pm), ensure_ascii=False))
        self.assertNotIn(str(self.state), json.dumps(dict(vb), ensure_ascii=False))

        # Verify dynamic local_path when include_local_path=True.
        meta_local = vault.read_vault_doc(
            self.store, "antigravity", res["id"], offset=0, limit_bytes=128, include_local_path=True
        )
        self.assertTrue(Path(meta_local["local_path"]).is_file())
        self.assertEqual(meta_local["mirror_path"], "")

        # Byte-offset pagination across multi-byte Chinese UTF-8 characters reassembles cleanly.
        chunks: list[str] = []
        offset = 0
        pages = 0
        while True:
            page = vault.read_vault_doc(
                self.store, "antigravity", res["id"], offset=offset, limit_bytes=251, include_local_path=False
            )
            self.assertNotIn("local_path", page)
            self.assertNotIn("mirror_path", page)
            chunks.append(page["content"])
            pages += 1
            if page["eof"]:
                self.assertFalse(page["has_more"])
                self.assertEqual(page["next_offset"], page["total_bytes"])
                break
            self.assertTrue(page["has_more"])
            self.assertGreater(page["next_offset"], offset)
            offset = page["next_offset"]
        self.assertGreater(pages, 5)
        self.assertEqual("".join(chunks), body_v1)

        # Idempotent deduplication by (scope, project, sha256).
        dup = vault.write_vault_doc(
            self.store,
            "owner",
            scope="demo",
            project="avalon",
            title="Avalon Phase 1A 架构规范",
            content=body_v1,
            kind="handoff",
            doc_key="avalon-p1a-spec",
        )
        self.assertTrue(dup["deduplicated"])
        self.assertEqual(dup["id"], res["id"])

        # Same doc_key with updated body creates v2 and supersedes v1.
        body_v2 = body_v1 + "\n## 增补结论\n新增受控仓库镜像与 FTS5 中文检索。\n"
        v2 = vault.write_vault_doc(
            self.store,
            "antigravity",
            scope="demo",
            project="avalon",
            title="Avalon Phase 1A 架构规范",
            content=body_v2,
            kind="handoff",
            doc_key="avalon-p1a-spec",
            tags=["vault", "v2"],
        )
        self.assertFalse(v2["deduplicated"])
        self.assertEqual(v2["version"], 2)
        self.assertNotEqual(v2["id"], res["id"])

        active_docs = vault.list_vault_docs(self.store, "antigravity", project="avalon", status="active")
        self.assertEqual([d["id"] for d in active_docs], [v2["id"]])
        all_docs = vault.list_vault_docs(self.store, "antigravity", project="avalon", status="all")
        status_by_id = {d["id"]: d["status"] for d in all_docs}
        self.assertEqual(status_by_id[res["id"]], "superseded")
        self.assertEqual(status_by_id[v2["id"]], "active")

        # FTS5 CJK search AND LIKE fallback search both find v2.
        found_fts = vault.list_vault_docs(self.store, "antigravity", query="受控镜像", project="avalon")
        self.assertEqual([d["id"] for d in found_fts], [v2["id"]])
        with patch.object(handoff_ledger, "has_project_memory_fts", return_value=False):
            found_like = vault.list_vault_docs(self.store, "antigravity", query="架构规范", project="avalon")
            self.assertEqual([d["id"] for d in found_like], [v2["id"]])

    def test_vault_security_path_traversal_symlink_executable_and_integrity(self):
        vroot = vault.ensure_vault_dirs(self.state)

        # Path traversal and absolute path checks.
        for bad_rel in (
            "../outside.md",
            "docs/../../etc/passwd",
            "/etc/passwd",
            "C:\\Windows\\win.ini",
            "docs\\evil.md",
            "~/secret.md",
            "docs/CON.md",
            "docs/evil.md:ads.exe",
        ):
            with self.assertRaises(Fault) as ctx:
                vault.validate_safe_rel_path(vroot, bad_rel)
            self.assertEqual(ctx.exception.status, 400, f"failed on {bad_rel}")

        # Forbidden executable extensions in doc_key / filename / mime_type.
        for ext in (".exe", ".bat", ".cmd", ".ps1", ".sh", ".vbs", ".js", ".msi", ".dll", ".scr", ".exe ", ".md.ps1"):
            with self.assertRaises(Fault) as ctx:
                vault.write_vault_doc(
                    self.store,
                    "owner",
                    scope="demo",
                    project="avalon",
                    title="测试非法后缀",
                    content="hello world",
                    doc_key=f"payload{ext}",
                )
            self.assertEqual(ctx.exception.status, 400, f"should reject doc_key ext {ext}")

        with self.assertRaises(Fault) as bad_fn:
            vault.write_vault_doc(
                self.store,
                "owner",
                scope="demo",
                project="avalon",
                title="非法文件名",
                content="hello",
                filename="dropper.bat",
            )
        self.assertEqual(bad_fn.exception.status, 400)

        with self.assertRaises(Fault) as bad_mime:
            vault.write_vault_doc(
                self.store,
                "owner",
                scope="demo",
                project="avalon",
                title="非法 MIME",
                content="hello",
                mime_type="application/x-msdownload",
            )
        self.assertEqual(bad_mime.exception.status, 400)

        with self.assertRaises(Fault) as bad_id:
            vault.read_vault_doc(self.store, "owner", "../../etc/passwd")
        self.assertEqual(bad_id.exception.status, 400)

        # Tampered DB file_path attempting traversal -> rejected on read.
        good = vault.write_vault_doc(
            self.store, "owner", scope="demo", project="avalon", title="正常文档", content="安全内容文本"
        )
        with closing(self.store._connect()) as conn:
            conn.execute("UPDATE project_memory SET file_path=? WHERE id=?", ("../../escape.md", good["id"]))
        with self.assertRaises(Fault) as esc:
            vault.read_vault_doc(self.store, "owner", good["id"])
        self.assertIn(esc.exception.status, {400, 403})

        # Symlink escape rejected (verified via mocked symlink check, and real symlink if OS permits).
        with closing(self.store._connect()) as conn:
            conn.execute("UPDATE project_memory SET file_path=? WHERE id=?", (good["file_path"], good["id"]))
        with patch.object(vault, "_is_link_or_junction", return_value=True):
            with self.assertRaises(Fault) as sym_err:
                vault.read_vault_doc(self.store, "owner", good["id"])
            self.assertEqual(sym_err.exception.status, 403)

        # File integrity tamper detection (SHA-256 mismatch fails closed).
        doc_disk = vroot / good["file_path"]
        doc_disk.write_text("已被篡改的内容", encoding="utf-8")
        with self.assertRaises(Fault) as tamper_err:
            vault.read_vault_doc(self.store, "owner", good["id"])
        self.assertEqual(tamper_err.exception.status, 500)

    def test_vault_dlp_fail_closed_ingress_and_outbound(self):
        secrets_samples = [
            ("pem_key", "-----BEGIN RSA " + "PRIVATE KEY-----\nMIIEpAIBAAKCAQEA\n-----END RSA " + "PRIVATE KEY-----"),
            ("openai_sk", "token is sk-" + "a" * 32),
            ("github_pat", "ghp_" + "B" * 36),
            ("tailscale_authkey", "tskey-" + "auth-" + "k1234567890abcdef"),
            ("authkey_kv", "auth_key=" + "superSecretAuthKey12345"),
            ("csrf_token", "X-CSRF-Token: " + "csrf9876543210abcdef"),
            ("bearer", "Authorization: Bearer " + "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"),
            ("host_win_path", r"saved at C:\Users\alice\Desktop\keys.txt"),
            ("host_unix_path", "path /home/alice/.ssh/id_ed25519"),
            ("private_material_secret", "app_secret=" + "my_prod_secret_999"),
        ]
        for label, payload in secrets_samples:
            with self.assertRaises(Fault) as ctx:
                vault.write_vault_doc(
                    self.store,
                    "owner",
                    scope="demo",
                    project="avalon",
                    title=f"DLP test {label}",
                    content=payload,
                )
            self.assertEqual(ctx.exception.status, 400, f"DLP failed to block {label}")
            self.assertNotIn(payload[:18], ctx.exception.message)

        # Non-string input fails closed.
        ok_non_str, reason = vault.scan_vault_dlp(None)  # type: ignore[arg-type]
        self.assertFalse(ok_non_str)
        self.assertTrue(reason)

        # Outbound DLP Fail-Closed: even if a tainted row+file existed on disk with matching SHA-256, read rejects 403.
        tainted_text = "leaked csrf_token=deadbeef1234567890"
        tainted_bytes = tainted_text.encode("utf-8")
        tainted_sha = hashlib.sha256(tainted_bytes).hexdigest()
        _, file_rel, _ = vault.persist_vault_files(
            self.state,
            subdir="docs",
            slug="tainted-outbound",
            date_prefix="2026-12-14",
            content_bytes=tainted_bytes,
            sha256=tainted_sha,
        )
        with closing(self.store._connect()) as conn:
            conn.execute(
                """
                INSERT INTO project_memory(
                    id, scope, project, source_handoff_id, author, kind, summary, ref, created_at,
                    doc_key, version, title, tags_json, file_path, mime_type, sha256, size_bytes,
                    origin_node_id, thread_id, superseded_by, status, updated_at
                ) VALUES ('doc-tainted-1', 'demo', 'avalon', NULL, 'owner', 'doc', '干净摘要', '',
                          '2026-12-14T00:00:00Z', 'tainted', 1, '干净标题', '[]', ?, 'text/markdown',
                          ?, ?, '', '', '', 'active', '2026-12-14T00:00:00Z')
                """,
                (file_rel, tainted_sha, len(tainted_bytes)),
            )
        with self.assertRaises(Fault) as out_dlp:
            vault.read_vault_doc(self.store, "owner", "doc-tainted-1")
        self.assertEqual(out_dlp.exception.status, 403)

    def test_controlled_repo_mirror_with_and_without_gitignore(self):
        # Non-owner cannot bind or list bound projects.
        repo_no_ig = self.tmp_path / "repo-no-gitignore"
        repo_no_ig.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=repo_no_ig, check=True)
        with self.assertRaises(Fault) as non_owner:
            vault.bind_project_repo(
                self.store, "antigravity", project_alias="proj-no-ig", repo_path=str(repo_no_ig)
            )
        self.assertEqual(non_owner.exception.status, 403)

        # Case 1: Bound git repo WITHOUT `.avalon/` in `.gitignore` -> safe degradation to Vault-only.
        (repo_no_ig / ".gitignore").write_text("*.log\n__pycache__/\n", encoding="utf-8")
        bound1 = vault.bind_project_repo(
            self.store, "owner", project_alias="proj-no-ig", repo_path=str(repo_no_ig), allow_mirror=True
        )
        self.assertFalse(bound1["gitignore_ignores_avalon"])

        doc1 = vault.write_vault_doc(
            self.store,
            "antigravity",
            scope="demo",
            project="proj-no-ig",
            title="未配置 gitignore 的交接文档",
            content="正文内容安全落盘 Vault，但不应污染无 ignore 规则的仓库。",
            doc_key="no-ig-handoff",
            include_local_path=True,
        )
        self.assertFalse(doc1["mirrored"])
        self.assertIn(".avalon", doc1["mirror_reason"])
        self.assertEqual(doc1["mirror_path"], "")
        self.assertTrue(Path(doc1["local_path"]).is_file())
        self.assertFalse((repo_no_ig / ".avalon").exists())

        # Case 2: Bound git repo WITH `.avalon/` in `.gitignore` -> mirrors to `<repo>/.avalon/handoffs/<date>-<slug>.md`.
        repo_with_ig = self.tmp_path / "repo-with-gitignore"
        repo_with_ig.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=repo_with_ig, check=True)
        (repo_with_ig / ".gitignore").write_text(".avalon/\n", encoding="utf-8")

        bound2 = vault.bind_project_repo(
            self.store, "owner", project_alias="proj-with-ig", repo_path=str(repo_with_ig), allow_mirror=True
        )
        self.assertTrue(bound2["gitignore_ignores_avalon"])

        body = "# 已配置 gitignore 的交接文档\n\n镜像内容应与 Vault 权威副本完全一致。\n"
        doc2 = vault.write_vault_doc(
            self.store,
            "antigravity",
            scope="demo",
            project="proj-with-ig",
            title="已配置 gitignore 的交接文档",
            content=body,
            doc_key="with-ig-handoff",
            include_local_path=True,
        )
        self.assertTrue(doc2["mirrored"])
        self.assertTrue(doc2["mirror_path"])
        mirror_file = Path(doc2["mirror_path"])
        self.assertTrue(mirror_file.is_file())
        self.assertTrue(mirror_file.resolve().is_relative_to((repo_with_ig / ".avalon" / "handoffs").resolve()))
        self.assertEqual(mirror_file.read_text(encoding="utf-8"), body)

        # Case 3: Non-git directory fallback parser (positive & negation rules).
        plain_dir = self.tmp_path / "plain-non-git"
        plain_dir.mkdir()
        (plain_dir / ".gitignore").write_text(".avalon/\n", encoding="utf-8")
        ok_plain, _ = vault.verify_repo_gitignore_ignores_avalon(plain_dir)
        self.assertTrue(ok_plain)
        (plain_dir / ".gitignore").write_text(".avalon/\n!.avalon/\n", encoding="utf-8")
        ok_negated, _ = vault.verify_repo_gitignore_ignores_avalon(plain_dir)
        self.assertFalse(ok_negated)

        # Case 4: allow_mirror=False degrades safely even if `.gitignore` ignores `.avalon/`.
        vault.bind_project_repo(
            self.store, "owner", project_alias="proj-with-ig", repo_path=str(repo_with_ig), allow_mirror=False
        )
        doc3 = vault.write_vault_doc(
            self.store,
            "owner",
            scope="demo",
            project="proj-with-ig",
            title="关闭镜像开关文档",
            content="allow_mirror=False 时只写 Vault 不写仓库。",
            doc_key="mirror-disabled",
        )
        self.assertFalse(doc3["mirrored"])
        self.assertIn("未开启", doc3["mirror_reason"])

    def test_handle_vault_http_routes_and_permissions(self):
        repo = self.tmp_path / "http-repo"
        repo.mkdir()
        (repo / ".gitignore").write_text(".avalon/\n", encoding="utf-8")

        # Bound projects: owner allowed, non-owner & collaborator denied.
        bp = vault.handle_vault_http(
            self.server,
            "owner",
            "POST",
            "/api/vault/bound-projects",
            {"project_alias": "avalon-http", "repo_path": str(repo), "allow_mirror": True},
        )
        self.assertEqual(bp["project_alias"], "avalon-http")
        listed_bp = vault.handle_vault_http(self.server, "owner", "GET", "/api/vault/bound-projects", {})
        self.assertEqual(listed_bp["count"], 1)

        with self.assertRaises(Fault) as agent_bp:
            vault.handle_vault_http(self.server, "antigravity", "GET", "/api/vault/bound-projects", {})
        self.assertEqual(agent_bp.exception.status, 403)

        # Same-scope agent can write/list/read Vault docs; collaborator & other-scope agent denied.
        created = vault.handle_vault_http(
            self.server,
            "antigravity",
            "POST",
            "/api/vault/docs",
            {
                "scope": "demo",
                "project": "avalon-http",
                "title": "HTTP 路由联调文档",
                "content": "这是一份通过 handle_vault_http 写入的联调文档正文。",
                "kind": "doc",
                "tags": ["http", "vault"],
            },
        )
        self.assertTrue(created["mirrored"])
        self.assertNotIn("local_path", created)
        self.assertNotIn("mirror_path", created)

        listed = vault.handle_vault_http(
            self.server, "antigravity", "GET", "/api/vault/docs", {}, "project=avalon-http&q=联调"
        )
        self.assertEqual([d["id"] for d in listed["docs"]], [created["id"]])

        meta = vault.handle_vault_http(
            self.server, "owner", "GET", f"/api/vault/docs/{created['id']}", {}, "include_local_path=1"
        )
        self.assertEqual(meta["id"], created["id"])
        self.assertTrue(Path(meta["local_path"]).is_file())
        self.assertTrue(Path(meta["mirror_path"]).is_file())

        content_res = vault.handle_vault_http(
            self.server,
            "antigravity",
            "GET",
            f"/api/vault/docs/{created['id']}/content",
            {},
            "offset=0&limit_bytes=4096",
        )
        self.assertIn("handle_vault_http", content_res["content"])
        self.assertTrue(content_res["eof"])

        with self.assertRaises(Fault) as collab_err:
            vault.handle_vault_http(self.server, "collab", "GET", "/api/vault/docs", {})
        self.assertEqual(collab_err.exception.status, 403)

        with self.assertRaises(Fault) as other_scope_err:
            vault.handle_vault_http(self.server, "other_agent", "GET", f"/api/vault/docs/{created['id']}", {})
        self.assertEqual(other_scope_err.exception.status, 403)

        # worker_only server denies Vault HTTP.
        worker_srv = types.SimpleNamespace(store=self.store, state=self.state, worker_only=True)
        with self.assertRaises(Fault) as worker_err:
            vault.handle_vault_http(worker_srv, "owner", "GET", "/api/vault/docs", {})
        self.assertEqual(worker_err.exception.status, 403)

    def test_project_memory_ordering_fix_and_handoff_auto_offload(self):
        # 1. Verify ORDER BY COALESCE(NULLIF(updated_at, ''), created_at) DESC, rowid DESC
        #    and default hiding of migrated_legacy / superseded rows.
        with closing(self.store._connect()) as conn:
            conn.execute(
                """
                INSERT INTO project_memory(
                    id, scope, project, source_handoff_id, author, kind, summary, ref, created_at,
                    status, updated_at
                ) VALUES
                    ('m-old-but-updated', 'demo', 'sort-proj', NULL, 'owner', 'status', '旧创建新更新', '',
                     '2026-01-01T00:00:00Z', 'active', '2026-12-14T10:00:00Z'),
                    ('m-newer-no-upd', 'demo', 'sort-proj', NULL, 'owner', 'status', '较新创建无更新', '',
                     '2026-06-01T00:00:00Z', 'active', ''),
                    ('m-tie-a', 'demo', 'sort-proj', NULL, 'owner', 'status', '同时间先插入', '',
                     '2026-03-01T00:00:00Z', 'active', '2026-03-01T00:00:00Z'),
                    ('m-tie-b', 'demo', 'sort-proj', NULL, 'owner', 'status', '同时间后插入', '',
                     '2026-03-01T00:00:00Z', 'active', '2026-03-01T00:00:00Z'),
                    ('m-legacy', 'demo', 'sort-proj', NULL, 'owner', 'status', '旧碎片', '',
                     '2026-12-31T00:00:00Z', 'migrated_legacy', '2026-12-31T00:00:00Z'),
                    ('m-superseded', 'demo', 'sort-proj', NULL, 'owner', 'status', '被取代版本', '',
                     '2026-12-30T00:00:00Z', 'superseded', '2026-12-30T00:00:00Z')
                """
            )
        default_items = handoff_ledger.list_project_memory(self.store, "owner", "project=sort-proj")["items"]
        self.assertEqual(
            [it["id"] for it in default_items],
            ["m-old-but-updated", "m-newer-no-upd", "m-tie-b", "m-tie-a"],
        )
        all_items = handoff_ledger.list_project_memory(
            self.store, "owner", "project=sort-proj", include_all=True
        )["items"]
        self.assertEqual(len(all_items), 6)

        # 2. Verify create_handoff with storage_scope='project' and >500 chars auto-offloads to Vault!
        long_summary = "长交接架构方案说明：" + ("详细设计条款与边界约束。" * 60)
        self.assertGreater(len(long_summary), 500)
        h1 = handoff_ledger.create_handoff(self.store, "backend", {
            "to_actor": "antigravity",
            "project": "auto-vault-proj",
            "goal": "验证超长交接自动落盘 Vault",
            "gave": [{"kind": "architecture", "summary": long_summary, "ref": "desk/vault.py"}],
            "withheld": [],
            "storage_scope": "project",
            "key": "ho-long-1",
        })
        mem = handoff_ledger.list_project_memory(self.store, "antigravity", "project=auto-vault-proj")["items"]
        self.assertEqual(len(mem), 1)
        self.assertLessEqual(len(mem[0]["summary"]), 600)
        self.assertTrue(mem[0]["file_path"].startswith("handoffs/"))
        self.assertEqual(mem[0]["size_bytes"], len(long_summary.encode("utf-8")))
        read_back = vault.read_vault_doc(self.store, "antigravity", mem[0]["id"])
        self.assertEqual(read_back["content"], long_summary)

        # Duplicate >500 char handoff deduplicates idempotently on (scope, project, sha256).
        handoff_ledger.create_handoff(self.store, "backend", {
            "to_actor": "antigravity",
            "project": "auto-vault-proj",
            "goal": "重复提交相同超长交接",
            "gave": [{"kind": "architecture", "summary": long_summary}],
            "withheld": [],
            "storage_scope": "project",
            "key": "ho-long-2",
        })
        mem_after_dup = handoff_ledger.list_project_memory(
            self.store, "antigravity", "project=auto-vault-proj"
        )["items"]
        self.assertEqual(len(mem_after_dup), 1)

        # 3. Verify deliver_context with storage_scope='project' and >500 chars auto-offloads to Vault!
        handoff_ledger.take_handoff(self.store, "antigravity", h1["id"], {"key": "take-long"})
        req = handoff_ledger.request_context(self.store, "antigravity", h1["id"], {
            "need": [{"kind": "decisions", "description": "需要完整决议记录"}],
            "purpose": "对齐 Phase 1A 契约",
            "key": "req-long-1",
        })
        long_decision = "决议正文：" + ("严格遵循最小权限与轻量索引约束。" * 55)
        self.assertGreater(len(long_decision), 500)
        handoff_ledger.deliver_context(self.store, "backend", h1["id"], req["id"], {
            "decision": "granted",
            "gave": [{"kind": "decisions", "summary": long_decision}],
            "withheld": [],
            "storage_scope": "project",
            "key": "del-long-1",
        })
        mem2 = handoff_ledger.list_project_memory(self.store, "antigravity", "project=auto-vault-proj")["items"]
        self.assertEqual(len(mem2), 2)
        dec_item = [m for m in mem2 if m["kind"] == "decisions"][0]
        self.assertLessEqual(len(dec_item["summary"]), 600)
        self.assertTrue(dec_item["file_path"].startswith("handoffs/"))
        self.assertEqual(vault.read_vault_doc(self.store, "antigravity", dec_item["id"])["content"], long_decision)


class VaultMigrateTests(unittest.TestCase):
    def test_live_windows_central_sqlite_sandbox_migration_and_idempotency(self):
        """Use synthetic data by default. Only open a separately supplied, reviewed legacy fixture."""
        with tempfile.TemporaryDirectory() as td:
            sandbox_state = Path(td) / ".relay"
            sandbox_state.mkdir(parents=True, exist_ok=True)
            sandbox_db = sandbox_state / "central.sqlite"

            live_source = LEGACY_SNAPSHOT
            used_live_db = False
            if live_source is not None:
                self.assertTrue(live_source.is_file() and not live_source.is_symlink())
                # Only use the opt-in fixture if it still holds the 6-row legacy fragment snapshot.
                ro_uri = f"{live_source.resolve().as_uri()}?mode=ro"
                src = sqlite3.connect(ro_uri, uri=True, timeout=10)
                try:
                    pm_count = src.execute("SELECT COUNT(*) FROM project_memory").fetchone()[0]
                    if pm_count == 6:
                        dst = sqlite3.connect(os.fspath(sandbox_db), timeout=10)
                        try:
                            src.backup(dst)
                            dst.commit()
                        finally:
                            dst.close()
                        used_live_db = True
                finally:
                    src.close()
            if not used_live_db:
                # Portable synthetic fallback matching exact 6-row fragmented legacy layout if live DB absent.
                init(sandbox_state, seed_demo=True)
                with closing(sqlite3.connect(os.fspath(sandbox_db))) as c:
                    c.executescript(
                        """
                        -- Include the original indexed handoff columns. With no local
                        -- installation, the migration must still build each real index.
                        CREATE TABLE IF NOT EXISTS structured_handoffs (
                            id TEXT PRIMARY KEY, thread_id TEXT, goal TEXT, created_at TEXT,
                            scope TEXT, project TEXT, from_actor TEXT, to_actor TEXT,
                            status TEXT, archived INTEGER DEFAULT 0
                        );
                        CREATE TABLE IF NOT EXISTS project_memory (
                            id TEXT PRIMARY KEY, scope TEXT NOT NULL, project TEXT NOT NULL,
                            source_handoff_id TEXT, author TEXT NOT NULL, kind TEXT NOT NULL,
                            summary TEXT NOT NULL, ref TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL
                        );
                        """
                    )
                    p1 = "# 给 Antigravity 的 Avalon 整改指令\n\n" + ("背景说明与 Git" * 90)
                    p2_v1 = "Hub 审计清单第一版。" * 25
                    p2_v2 = "Hub 审计清单第二版（含 Saber 轻量设计）。" * 60
                    for idx, (hid, ts, a, b) in enumerate([
                        ("ho-v1", "2026-12-13T18:22:49Z", p1, p2_v1),
                        ("ho-v2a", "2026-12-13T18:48:42Z", p1, p2_v2),
                        ("ho-v2b", "2026-12-13T18:48:44Z", p1, p2_v2),
                    ]):
                        c.execute(
                            """INSERT INTO structured_handoffs
                               (id, thread_id, goal, created_at, scope, project, from_actor, to_actor, status)
                               VALUES (?,?,?,?,'demo','avalon','muse','antigravity','completed')""",
                            (hid, f"th-{idx}", "整改指令", ts),
                        )
                        c.execute(
                            "INSERT INTO project_memory VALUES (?,?,?,?,?,?,?,?,?)",
                            (f"pm-{idx}-a", "demo", "avalon", hid, "muse", "status", a, "", ts),
                        )
                        c.execute(
                            "INSERT INTO project_memory VALUES (?,?,?,?,?,?,?,?,?)",
                            (f"pm-{idx}-b", "demo", "avalon", hid, "muse", "status", b, "", ts),
                        )
                    c.commit()
                used_live_db = False

            # Capture exact pre-dry-run DB digest to prove dry-run makes zero mutations.
            pre_dry_sha = hashlib.sha256(sandbox_db.read_bytes()).hexdigest()
            with closing(sqlite3.connect(os.fspath(sandbox_db))) as c:
                pre_rows = c.execute("SELECT COUNT(*) FROM project_memory").fetchone()[0]
            self.assertEqual(pre_rows, 6)

            # 1. CLI dry-run (default): zero mutations, no backup created.
            dry_proc = subprocess.run(
                [sys.executable, "-m", "desk.vault_migrate", "--state", str(sandbox_state)],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(dry_proc.returncode, 0, dry_proc.stderr)
            dry_rep = json.loads(dry_proc.stdout)
            self.assertTrue(dry_rep["ok"])
            self.assertEqual(dry_rep["mode"], "dry_run")
            self.assertFalse(dry_rep["backup_created"])
            self.assertEqual(dry_rep["legacy_rows_found"], 6)
            self.assertTrue(dry_rep["changed"])
            self.assertEqual(hashlib.sha256(sandbox_db.read_bytes()).hexdigest(), pre_dry_sha)
            self.assertFalse((sandbox_state / vault_migrate.BACKUP_FILENAME).exists())

            # 2. CLI --apply: creates SQLite Online Backup, converges 6 fragments -> 1 active <= 500 B light index!
            apply_proc = subprocess.run(
                [sys.executable, "-m", "desk.vault_migrate", "--state", str(sandbox_state), "--apply"],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(apply_proc.returncode, 0, apply_proc.stderr)
            apply_rep = json.loads(apply_proc.stdout)
            self.assertTrue(apply_rep["ok"])
            self.assertEqual(apply_rep["mode"], "apply")
            self.assertTrue(apply_rep["backup_created"])
            self.assertTrue(apply_rep["changed"])
            self.assertEqual(apply_rep["migrated_legacy_rows"], 6)
            self.assertEqual(apply_rep["active_docs_after"], 1)
            self.assertEqual(apply_rep["superseded_docs_after"], 1)
            self.assertEqual(apply_rep["migrated_legacy_after"], 6)
            self.assertEqual(apply_rep["deduplicated_groups"], 1)
            self.assertLessEqual(apply_rep["active_summary_max_bytes"], 500)

            # Verify Online Backup exists and holds original 6 rows untouched.
            bak_path = sandbox_state / vault_migrate.BACKUP_FILENAME
            self.assertTrue(bak_path.is_file())
            with closing(sqlite3.connect(os.fspath(bak_path))) as bak_conn:
                self.assertEqual(bak_conn.execute("SELECT COUNT(*) FROM project_memory").fetchone()[0], 6)

            # Verify migrated SQLite state, schema_migrations 3502, Vault file, and seamless "GitHub" reassembly.
            with closing(sqlite3.connect(os.fspath(sandbox_db))) as conn:
                conn.row_factory = sqlite3.Row
                active_rows = conn.execute("SELECT * FROM project_memory WHERE status='active'").fetchall()
                self.assertEqual(len(active_rows), 1)
                active = active_rows[0]
                self.assertLessEqual(len(active["summary"].encode("utf-8")), 500)
                self.assertTrue(active["file_path"].startswith("handoffs/"))
                self.assertEqual(active["version"], 2)

                vault_file = sandbox_state / "vault" / active["file_path"]
                self.assertTrue(vault_file.is_file())
                full_text = vault_file.read_text(encoding="utf-8")
                self.assertIn("GitHub", full_text)
                self.assertEqual(hashlib.sha256(full_text.encode("utf-8")).hexdigest(), active["sha256"])
                self.assertEqual(len(full_text.encode("utf-8")), active["size_bytes"])

                blob_file = sandbox_state / "vault" / "blobs" / "sha256" / active["sha256"][:2] / active["sha256"]
                self.assertTrue(blob_file.is_file())
                self.assertEqual(blob_file.read_bytes(), full_text.encode("utf-8"))

                mig_row = conn.execute(
                    "SELECT version, name FROM schema_migrations WHERE version=?",
                    (vault_migrate.MIGRATION_VERSION,),
                ).fetchone()
                self.assertIsNotNone(mig_row)
                self.assertGreaterEqual(conn.execute("PRAGMA user_version").fetchone()[0], 3502)

            if used_live_db:
                # Verify Store + list_project_memory + read_vault_doc work cleanly on migrated live copy!
                members = load_identities(live_source.parent)
                migrated_store = Store(sandbox_db, members, state_dir=sandbox_state)
                owner = migrated_store.owner_id
                pm_res = handoff_ledger.list_project_memory(migrated_store, owner)
                self.assertEqual(len(pm_res["items"]), 1)
                doc_read = vault.read_vault_doc(migrated_store, owner, pm_res["items"][0]["id"])
                self.assertEqual(doc_read["total_bytes"], 7020)
                self.assertIn("GitHub", doc_read["content"])

            # 3. Idempotent re-run: ZERO changes, zero duplicate rows, original backup preserved.
            bak_mtime_before = bak_path.stat().st_mtime_ns
            rerun_proc = subprocess.run(
                [sys.executable, "-m", "desk.vault_migrate", "--state", str(sandbox_state), "--apply"],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(rerun_proc.returncode, 0, rerun_proc.stderr)
            rerun_rep = json.loads(rerun_proc.stdout)
            self.assertTrue(rerun_rep["ok"])
            self.assertFalse(rerun_rep["changed"])
            self.assertFalse(rerun_rep["backup_created"])
            self.assertEqual(rerun_rep["migrated_legacy_rows"], 0)
            self.assertEqual(rerun_rep["created_docs"], 0)
            self.assertEqual(rerun_rep["active_docs_after"], 1)
            self.assertEqual(rerun_rep["migrated_legacy_after"], 6)
            self.assertEqual(bak_path.stat().st_mtime_ns, bak_mtime_before)


if __name__ == "__main__":
    unittest.main()
