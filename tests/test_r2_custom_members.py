"""Comprehensive R2 tests for custom Avalon members, ceiling lift, federation, Windows bundle & Saber ADK."""
from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener
import zipfile

from desk import admin, e2ee, node_federation, persona, windows_avalon_bundle
from desk.edge_client import RendezvousClient
from desk.edge_relay import EdgeHub, RendezvousStore
from desk.handoff_mcp import RelayMCPBridge
from desk.member_registry import MemberRegistry, merge_local_personas
from desk.node_federation import NodeFederationStore, SpokeFederationClient, handle_pair_node_request
from desk import service as desk_service
from desk.server import Relay
from desk.store import Fault, Store
from saber_agent.config import SaberConfig

try:
    import google.adk  # noqa: F401
    HAS_ADK = True
except ImportError:
    HAS_ADK = False


REPO_ROOT = Path(__file__).resolve().parents[1]


def _http_json(
    url: str,
    *,
    method: str = "GET",
    body: dict | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict]:
    opener = build_opener(ProxyHandler({}))
    req_headers = {"Accept": "application/json"}
    if headers:
        req_headers.update(headers)
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req_headers["Content-Type"] = "application/json"
    req = Request(url, data=data, headers=req_headers, method=method)
    try:
        with opener.open(req, timeout=20.0) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else {}
    except HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw) if raw else {}
        except ValueError:
            parsed = {"raw": raw}
        return exc.code, parsed


class R2CustomMembersRegistryAndApiTests(unittest.TestCase):
    def test_member_registry_ntfs3_delete_journal_and_pair_audits_compat(self):
        with tempfile.TemporaryDirectory(prefix="r2-ntfs3-") as tmp:
            root = Path(tmp)
            db_path = root / "central.sqlite"
            with patch("desk.sqlite_compat.filesystem_type", return_value="ntfs3"):
                reg = MemberRegistry(db_path, state_dir=root)
                with closing(sqlite3.connect(str(db_path))) as conn:
                    mode = conn.execute("PRAGMA journal_mode").fetchone()[0].lower()
                    self.assertEqual(mode, "delete")
                presets = reg.list_presets()
                self.assertEqual(len(presets), 5)

                # Verify persona.pair_audits also respects ntfs3 DELETE mode
                pairing_dir = root / "pairing"
                pairing_dir.mkdir()
                reg_db = pairing_dir / "registry.sqlite"
                with closing(sqlite3.connect(str(reg_db))) as conn:
                    conn.execute("CREATE TABLE audit (actor TEXT, operation TEXT, at REAL)")
                    conn.execute("INSERT INTO audit VALUES ('peer-a', 'issue', 1700000000.0)")
                    conn.commit()
                audits = persona.pair_audits(pairing_dir, ["peer-a"])
                self.assertEqual(len(audits["peer-a"]), 1)
                with closing(sqlite3.connect(str(reg_db))) as conn:
                    mode2 = conn.execute("PRAGMA journal_mode").fetchone()[0].lower()
                    self.assertEqual(mode2, "delete")

    def test_custom_member_crud_auth_mcp_archive_restore_and_acceptor_guard(self):
        with tempfile.TemporaryDirectory(prefix="r2-crud-") as tmp:
            state = Path(tmp) / ".relay"
            admin.init(state, seed_demo=True)
            owner_tok = (state / "tokens" / "owner").read_text(encoding="utf-8").strip()
            backend_tok = (state / "tokens" / "backend").read_text(encoding="utf-8").strip()

            with Relay(("127.0.0.1", 0), state) as relay:
                thread = threading.Thread(target=relay.serve_forever, daemon=True)
                thread.start()
                base = f"http://127.0.0.1:{relay.server_port}"
                try:
                    # 1. /api/me exposes custom_members feature, 5 presets, and max_federated_nodes=32
                    code, me = _http_json(f"{base}/api/me", headers={"Authorization": f"Bearer {owner_tok}"})
                    self.assertEqual(code, 200)
                    self.assertTrue(me["features"]["custom_members"])
                    self.assertEqual(len(me["presets"]), 5)
                    self.assertEqual(me["max_federated_nodes"], 32)

                    # 2. Unauthenticated & non-owner access rejected (401 / 403 / 405)
                    self.assertEqual(_http_json(f"{base}/api/members/personas")[0], 401)
                    self.assertEqual(
                        _http_json(f"{base}/api/members/personas", headers={"Authorization": f"Bearer {backend_tok}"})[0],
                        403,
                    )
                    self.assertEqual(
                        _http_json(
                            f"{base}/api/members",
                            method="POST",
                            headers={"Authorization": f"Bearer {backend_tok}"},
                            body={"id": "denied-actor", "display_name": "Denied"},
                        )[0],
                        403,
                    )
                    self.assertEqual(
                        _http_json(
                            f"{base}/api/members/personas",
                            method="POST",
                            headers={"Authorization": f"Bearer {owner_tok}"},
                            body={},
                        )[0],
                        405,
                    )

                    # 3. PRIVATE_MATERIAL rejected (400) and token never returned on error
                    code, bad = _http_json(
                        f"{base}/api/members",
                        method="POST",
                        headers={"Authorization": f"Bearer {owner_tok}"},
                        body={
                            "id": "leak-check",
                            "display_name": "Leak Check",
                            "persona_prompt": "Secret path /home/someone/secret",
                        },
                    )
                    self.assertEqual(code, 400)
                    self.assertIn("私有", bad.get("error", ""))

                    # 4. Create custom member (with dot in slug)
                    code, created = _http_json(
                        f"{base}/api/members",
                        method="POST",
                        headers={"Authorization": f"Bearer {owner_tok}"},
                        body={
                            "id": "sec.reviewer",
                            "display_name": "安全审计官",
                            "role_title": "架构安全审查",
                            "persona_prompt": "负责威胁建模、接口鉴权检查与发布门禁复核。",
                            "capabilities": ["威胁建模", "鉴权核验"],
                            "visual_preset": "scholar",
                            "accent_tone": "teal",
                            "execution_mode": "local_cli",
                            "adapter": "codex",
                            "coordinator": True,
                        },
                    )
                    self.assertEqual(code, 200, created)
                    self.assertTrue(created["ok"])
                    self.assertTrue(created["token_issued"])
                    self.assertNotIn("token", created["member"])
                    tok_path = state / "tokens" / "sec.reviewer"
                    self.assertTrue(tok_path.is_file())
                    if os.name == "posix":
                        self.assertEqual(tok_path.stat().st_mode & 0o777, 0o600)
                    custom_tok = tok_path.read_text(encoding="utf-8").strip()

                    # 5. Immediate token auth + /api/me + MCP relay_whoami & relay_list_members
                    code, custom_me = _http_json(f"{base}/api/me", headers={"Authorization": f"Bearer {custom_tok}"})
                    self.assertEqual(code, 200)
                    self.assertEqual(custom_me["id"], "sec.reviewer")
                    self.assertEqual(len(custom_me["presets"]), 5)

                    bridge = RelayMCPBridge(base, custom_tok, "sec.reviewer")
                    who = bridge.call("relay_whoami", {})
                    self.assertEqual(who["id"], "sec.reviewer")
                    self.assertEqual(who["self_member"]["display_name"], "安全审计官")
                    self.assertEqual(who["self_member"]["visual_preset"], "scholar")
                    roster = bridge.call("relay_list_members", {})
                    self.assertEqual(roster["max_federated_nodes"], 32)
                    self.assertTrue(any(m["id"] == "sec.reviewer" and m["is_custom"] for m in roster["members"]))

                    # 6. PATCH updates custom member and pre-existing member (`backend`)
                    code, patched = _http_json(
                        f"{base}/api/members/sec.reviewer",
                        method="PATCH",
                        headers={"Authorization": f"Bearer {owner_tok}"},
                        body={"display_name": "首席安全审计官", "role_title": "零信任复核官"},
                    )
                    self.assertEqual(code, 200, patched)
                    self.assertEqual(patched["member"]["display_name"], "首席安全审计官")

                    code, patched_backend = _http_json(
                        f"{base}/api/members/backend",
                        method="PATCH",
                        headers={"Authorization": f"Bearer {owner_tok}"},
                        body={"role_title": "核心服务端工程师", "visual_preset": "knight"},
                    )
                    self.assertEqual(code, 200, patched_backend)
                    self.assertEqual(patched_backend["member"]["role_title"], "核心服务端工程师")

                    # Owner cannot be modified or archived via member API
                    self.assertEqual(
                        _http_json(
                            f"{base}/api/members/owner",
                            method="PATCH",
                            headers={"Authorization": f"Bearer {owner_tok}"},
                            body={"display_name": "No"},
                        )[0],
                        403,
                    )

                    # 7. Historical thread + message authored by sec.reviewer before archiving
                    code, thread_res = _http_json(
                        f"{base}/api/threads",
                        method="POST",
                        headers={"Authorization": f"Bearer {owner_tok}"},
                        body={"key": "r2-hist-t", "scope": "demo", "title": "R2 成员历史留痕"},
                    )
                    self.assertEqual(code, 200)
                    tid = thread_res["id"]
                    code, _ = _http_json(
                        f"{base}/api/threads/{tid}/messages",
                        method="POST",
                        headers={"Authorization": f"Bearer {custom_tok}"},
                        body={"key": "r2-hist-m", "text": "自定义成员的历史评审意见"},
                    )
                    self.assertEqual(code, 200)

                    # 8. Archive sec.reviewer -> blocks auth (401), dispatch (403), acceptor (403), hides from /api/me & /api/personas
                    code, arch = _http_json(
                        f"{base}/api/members/sec.reviewer/archive",
                        method="POST",
                        headers={"Authorization": f"Bearer {owner_tok}"},
                        body={"archived": True},
                    )
                    self.assertEqual(code, 200, arch)
                    self.assertTrue(arch["member"]["archived"])

                    self.assertEqual(
                        _http_json(f"{base}/api/me", headers={"Authorization": f"Bearer {custom_tok}"})[0],
                        401,
                    )
                    code, me_after = _http_json(f"{base}/api/me", headers={"Authorization": f"Bearer {owner_tok}"})
                    self.assertNotIn("sec.reviewer", {m["id"] for m in me_after["members"]})

                    code, personas_resp = _http_json(f"{base}/api/personas", headers={"Authorization": f"Bearer {owner_tok}"})
                    self.assertEqual(code, 200)
                    self.assertNotIn("sec.reviewer", {m["id"] for m in personas_resp["members"]})

                    # Dispatch target=sec.reviewer -> 403
                    code, disp_err = _http_json(
                        f"{base}/api/threads/{tid}/tasks",
                        method="POST",
                        headers={"Authorization": f"Bearer {owner_tok}"},
                        body={
                            "key": "r2-arch-target",
                            "target": "sec.reviewer",
                            "action": "inspect",
                            "version": "v1",
                            "goal": "检查",
                            "hint": "relay-sample",
                            "acceptance": "结果",
                        },
                    )
                    self.assertEqual(code, 403)

                    # Dispatch with acceptor_id=sec.reviewer -> 403
                    code, acc_err = _http_json(
                        f"{base}/api/threads/{tid}/tasks",
                        method="POST",
                        headers={"Authorization": f"Bearer {owner_tok}"},
                        body={
                            "key": "r2-arch-acceptor",
                            "target": "backend",
                            "acceptor_id": "sec.reviewer",
                            "action": "inspect",
                            "version": "v1",
                            "goal": "检查",
                            "hint": "relay-sample",
                            "acceptance": "结果",
                        },
                    )
                    self.assertEqual(code, 403)
                    self.assertIn("归档", acc_err.get("error", ""))

                    # Historical messages remain intact
                    code, thread_view = _http_json(
                        f"{base}/api/threads/{tid}",
                        headers={"Authorization": f"Bearer {owner_tok}"},
                    )
                    self.assertEqual(code, 200)
                    self.assertTrue(any(m["actor"] == "sec.reviewer" for m in thread_view["messages"]))

                    # 9. Restore sec.reviewer -> auth & dispatch work again
                    code, rest = _http_json(
                        f"{base}/api/members/sec.reviewer/archive",
                        method="POST",
                        headers={"Authorization": f"Bearer {owner_tok}"},
                        body={"archived": False},
                    )
                    self.assertEqual(code, 200)
                    self.assertFalse(rest["member"]["archived"])
                    self.assertEqual(
                        _http_json(f"{base}/api/me", headers={"Authorization": f"Bearer {custom_tok}"})[0],
                        200,
                    )
                    code, disp_ok = _http_json(
                        f"{base}/api/threads/{tid}/tasks",
                        method="POST",
                        headers={"Authorization": f"Bearer {owner_tok}"},
                        body={
                            "key": "r2-restored-target",
                            "target": "sec.reviewer",
                            "action": "inspect",
                            "version": "v1",
                            "goal": "恢复后核验",
                            "hint": "relay-sample",
                            "acceptance": "结果",
                        },
                    )
                    self.assertEqual(code, 200, disp_ok)
                finally:
                    relay.shutdown()
                    thread.join(timeout=5)


class R2FederationRendezvousWindowsSaberTests(unittest.TestCase):
    def test_ensure_saber_custom_form_idempotent_without_token_rotation(self):
        with tempfile.TemporaryDirectory(prefix="r2-admin-saber-") as tmp:
            state = Path(tmp) / ".relay"
            res1 = admin.ensure_saber_identity(
                state,
                form_id="custom-sentinel_v2",
                display_name="守望哨兵",
                role_title="发布守门员",
                visual_preset="explorer",
            )
            self.assertTrue(res1["created"])
            tok1 = (state / "tokens" / "saber").read_text(encoding="utf-8")
            res2 = admin.ensure_saber_identity(state, form_id="custom-sentinel_v2")
            self.assertFalse(res2["created"])
            self.assertEqual((state / "tokens" / "saber").read_text(encoding="utf-8"), tok1)

            reg = MemberRegistry(state / "central.sqlite", state_dir=state)
            saber_row = reg.get_member("saber")
            self.assertIsNotNone(saber_row)
            self.assertEqual(saber_row["display_name"], "守望哨兵")
            self.assertEqual(saber_row["visual_preset"], "explorer")

    def test_rendezvous_long_form_id_32_chars_and_metadata_propagation(self):
        long_form = "custom-arch-reviewer-node-012345"  # 32 chars (max allowed)
        self.assertEqual(len(long_form), 32)
        with tempfile.TemporaryDirectory(prefix="r2-rv-meta-") as tmp:
            root = Path(tmp)
            hub_state = root / "hub"
            spoke_state = root / "spoke"
            admin.init(hub_state, seed_demo=True)
            admin.init(spoke_state, seed_demo=True)

            # Verify RendezvousStore migrates an older edge_relay.sqlite cleanly
            legacy_db = root / "legacy-edge.sqlite"
            with closing(sqlite3.connect(legacy_db)) as conn, conn:
                conn.executescript(
                    """
                    CREATE TABLE rendezvous_nodes (
                        node_id TEXT PRIMARY KEY, ed25519_pub TEXT NOT NULL,
                        display_name TEXT NOT NULL DEFAULT '', form_id TEXT NOT NULL DEFAULT 'knight',
                        endpoints_json TEXT NOT NULL DEFAULT '[]', created_at REAL NOT NULL, updated_at REAL NOT NULL
                    );
                    CREATE TABLE pairing_rooms (
                        room_code TEXT PRIMARY KEY, code_format TEXT NOT NULL, status TEXT NOT NULL,
                        creator_node_id TEXT NOT NULL, creator_ed25519_pub TEXT NOT NULL,
                        creator_x25519_pub TEXT NOT NULL, creator_offer_sig TEXT NOT NULL,
                        creator_offer_expires TEXT NOT NULL, creator_display_name TEXT NOT NULL DEFAULT '',
                        creator_form TEXT NOT NULL DEFAULT 'knight', creator_endpoints_json TEXT NOT NULL DEFAULT '[]',
                        creator_confirmed INTEGER NOT NULL DEFAULT 0, joiner_node_id TEXT, joiner_ed25519_pub TEXT,
                        joiner_x25519_pub TEXT, joiner_offer_sig TEXT, joiner_offer_expires TEXT,
                        joiner_display_name TEXT NOT NULL DEFAULT '', joiner_form TEXT NOT NULL DEFAULT 'traveler',
                        joiner_endpoints_json TEXT NOT NULL DEFAULT '[]', joiner_confirmed INTEGER NOT NULL DEFAULT 0,
                        sas_fingerprint TEXT, created_at REAL NOT NULL, expires_at REAL NOT NULL, updated_at REAL NOT NULL
                    );
                    """
                )
            migrated_store = RendezvousStore(legacy_db)
            with closing(sqlite3.connect(legacy_db)) as conn:
                cols = {r[1] for r in conn.execute("PRAGMA table_info(rendezvous_nodes)")}
                self.assertIn("role_title", cols)
                self.assertIn("persona_meta_json", cols)

            # Live Rendezvous + Relay pair/confirm flow preserving 32-char form_id
            from http.server import ThreadingHTTPServer
            from desk.edge_relay import EdgeRelayHandler

            edge_hub = EdgeHub(state_dir=root / "edge-state")
            rv_server = ThreadingHTTPServer(("127.0.0.1", 0), EdgeRelayHandler)
            rv_server.hub = edge_hub
            rv_thread = threading.Thread(target=rv_server.serve_forever, daemon=True)
            rv_thread.start()
            rv_url = f"http://127.0.0.1:{rv_server.server_port}"

            try:
                owner_tok = (hub_state / "tokens" / "owner").read_text(encoding="utf-8").strip()
                with Relay(("127.0.0.1", 0), hub_state) as hub_relay:
                    hub_relay.saber_form = "knight"
                    hub_relay.node_id = "linux-hub"
                    hub_relay.candidate_endpoints_override = [{"kind": "lan", "host": "127.0.0.1", "port": 8767}]
                    relay_thread = threading.Thread(target=hub_relay.serve_forever, daemon=True)
                    relay_thread.start()
                    hub_base = f"http://127.0.0.1:{hub_relay.server_port}"
                    try:
                        # Hub creates pairing room via /api/nodes/pair/start
                        code, started = _http_json(
                            f"{hub_base}/api/nodes/pair/start",
                            method="POST",
                            headers={"Authorization": f"Bearer {owner_tok}"},
                            body={"rendezvous_url": rv_url, "code_format": "6digit"},
                        )
                        self.assertEqual(code, 200, started)
                        room_code = started["code"]

                        # Spoke joins via RendezvousClient with 32-char custom form_id + persona_meta
                        spoke_client = RendezvousClient(
                            rendezvous_url=rv_url,
                            node_id="win-custom-spoke",
                            state_dir=spoke_state,
                        )
                        _, join_res = spoke_client.pair_join(
                            code=room_code,
                            display_name="Windows 架构审阅官",
                            form_id=long_form,
                            role_title="跨端代码审查",
                            visual_preset="scholar",
                            persona_meta={"persona_prompt": "专职跨端架构核验", "visual_preset": "scholar"},
                            endpoints=[{"kind": "tailscale", "host": "100.64.0.22", "port": 8767}],
                        )
                        self.assertEqual(join_res["status"], "peer_joined")

                        # Hub confirms pairing -> must preserve full 32-char form_id (NOT truncated to 24 or wiped to traveler!)
                        code, confirmed = _http_json(
                            f"{hub_base}/api/nodes/pair/confirm",
                            method="POST",
                            headers={"Authorization": f"Bearer {owner_tok}"},
                            body={"code": room_code, "rendezvous_url": rv_url},
                        )
                        self.assertEqual(code, 200, confirmed)
                        node_info = confirmed["node"]
                        self.assertEqual(node_info["form_id"], long_form)
                        self.assertEqual(node_info["display_name"], "Windows 架构审阅官")
                        self.assertEqual(node_info["role_title"], "跨端代码审查")
                        self.assertEqual(node_info["visual_preset"], "scholar")
                        self.assertEqual(node_info["persona_meta"].get("persona_prompt"), "专职跨端架构核验")

                        # /api/nodes exposes custom form and max_nodes=32
                        code, nodes_resp = _http_json(
                            f"{hub_base}/api/nodes",
                            headers={"Authorization": f"Bearer {owner_tok}"},
                        )
                        self.assertEqual(code, 200)
                        self.assertEqual(nodes_resp["max_nodes"], 32)
                        self.assertTrue(any(f["id"] == long_form for f in nodes_resp["forms"]))
                    finally:
                        hub_relay.shutdown()
                        relay_thread.join(timeout=5)
            finally:
                rv_server.shutdown()
                rv_server.server_close()
                rv_thread.join(timeout=5)

    def test_windows_bundle_custom_personas_and_saber_config_loading(self):
        with tempfile.TemporaryDirectory(prefix="r2-win-saber-") as tmp:
            root = Path(tmp)
            state = root / ".relay"
            admin.init(state, seed_demo=True)
            reg = MemberRegistry(state / "central.sqlite", state_dir=state)
            reg.create_member({
                "id": "custom-architect",
                "display_name": "蓝图建筑师",
                "role_title": "系统蓝图与边界设计",
                "persona_prompt": "负责跨端架构设计、接口契约核验与可维护性评审。",
                "capabilities": ["架构设计", "契约评审"],
                "visual_preset": "scholar",
                "accent_tone": "teal",
                "execution_mode": "saber_sidecar",
            })

            # 1. Build Windows portable bundle with custom default_form & exported state_dir personas
            zip_path = root / "Avalon-Custom.zip"
            meta = windows_avalon_bundle.build_portable_bundle(
                zip_path,
                root=REPO_ROOT,
                default_form="custom-architect",
                state_dir=state,
            )
            self.assertTrue(meta["ok"])
            self.assertEqual(meta["default_form"], "custom-architect")
            check = windows_avalon_bundle.verify_bundle_zip(zip_path)
            self.assertTrue(check["ok"], check["issues"])

            with zipfile.ZipFile(zip_path, "r") as zf:
                cat = json.loads(zf.read("avalon-personas.json").decode("utf-8"))
                self.assertEqual(cat["schema"], "avalon.personas.v1")
                self.assertEqual(len(cat["presets"]), 5)
                custom_entries = {m["id"]: m for m in cat["members"]}
                self.assertIn("custom-architect", custom_entries)
                self.assertEqual(custom_entries["custom-architect"]["display_name"], "蓝图建筑师")
                self.assertEqual(custom_entries["custom-architect"]["visual_preset"], "scholar")

                ps1_text = zf.read("Install-Avalon.ps1").decode("utf-8-sig")
                self.assertNotIn("ValidateSet", ps1_text)
                self.assertIn("^[a-z][a-z0-9_-]{1,31}$", ps1_text)
                self.assertIn("$PersonaJson", ps1_text)
                repair_text = zf.read("Avalon-Repair.ps1").decode("utf-8-sig")
                self.assertNotIn("ValidateSet", repair_text)
                self.assertIn("-PersonaJson", repair_text)

            # 2. merge_local_personas merges bundle catalog + CLI overrides into .relay/personas.json
            win_state = root / "win-relay"
            merged = merge_local_personas(
                win_state,
                form_id="win-custom-ops",
                persona_json=json.dumps({
                    "id": "win-custom-ops",
                    "display_name": "前线运维官",
                    "role_title": "Windows 运维巡检",
                    "persona_prompt": "负责 Windows 计划任务与健康巡检。",
                    "visual_preset": "traveler",
                }, ensure_ascii=False),
            )
            self.assertTrue(merged["ok"])
            self.assertEqual(merged["persona"]["display_name"], "前线运维官")

            # 3. SaberConfig resolves custom persona from central.sqlite, state_dir/personas.json, and --persona-file
            cfg_from_db = SaberConfig(state_dir=state, form_id="custom-architect", enable_sse=False)
            self.assertEqual(cfg_from_db.form_profile["name"], "蓝图建筑师")
            self.assertEqual(cfg_from_db.form_profile["role"], "系统蓝图与边界设计")
            self.assertEqual(cfg_from_db.form_profile["visual_preset"], "scholar")

            cfg_from_personas = SaberConfig(state_dir=win_state, form_id="win-custom-ops", enable_sse=False)
            self.assertEqual(cfg_from_personas.form_profile["name"], "前线运维官")
            self.assertEqual(cfg_from_personas.form_profile["visual_preset"], "traveler")

            standalone_persona_file = root / "explicit-persona.json"
            standalone_persona_file.write_text(
                json.dumps({
                    "id": "release-captain",
                    "display_name": "发布舰长",
                    "role_title": "发布门禁",
                    "persona_prompt": "把关所有发布验证门槛。",
                    "visual_preset": "poet",
                }, ensure_ascii=False),
                encoding="utf-8",
            )
            cfg_from_file = SaberConfig(
                state_dir=root / "fresh-saber",
                form_id="release-captain",
                persona_file=standalone_persona_file,
                enable_sse=False,
            )
            self.assertEqual(cfg_from_file.form_profile["name"], "发布舰长")
            self.assertEqual(cfg_from_file.form_profile["visual_preset"], "poet")

            # Fallback when unknown custom form has no catalog entry
            cfg_fallback = SaberConfig(
                state_dir=root / "fallback-saber",
                form_id="unregistered-scout",
                visual_preset="explorer",
                enable_sse=False,
            )
            self.assertEqual(cfg_fallback.form_profile["id"], "unregistered-scout")
            self.assertEqual(cfg_fallback.form_profile["visual_preset"], "explorer")
            self.assertEqual(cfg_fallback.form_profile["name"], "unregistered-scout")

            # 4. desk.service.components accepts custom --saber-form without error
            svc_args = type("Args", (), {
                "state": win_state,
                "port": 8765,
                "catalog": REPO_ROOT / "fixtures" / "catalog.json",
                "worker": [],
                "worker_catalog": [],
                "auto_discover_agents": False,
                "feishu_config": None,
                "mobile_config": None,
                "model_gateway_config": None,
                "mcp_http_port": None,
                "saber": True,
                "saber_port": 8779,
                "saber_python": None,
                "saber_form": "win-custom-ops",
                "node_id": "win-ops-node",
                "node_name": "前线运维节点",
                "hub_link": None,
                "edge_config": None,
                "rendezvous_url": None,
                "pair": False,
                "cloud_mailbox": [],
                "pages_ticket": [],
                "handoff_listener": [],
                "open_handoff_chat": False,
                "wake_handoff_chat": False,
            })()
            admin.init(win_state, seed_demo=True)
            comps = desk_service.components(svc_args)
            self.assertIn("saber", comps)
            self.assertIn("win-custom-ops", comps["saber"])
            self.assertIn("--persona-file", comps["saber"])

            # 5. handle_pair_node_request propagates role_title, visual_preset, persona_meta
            fed_store = NodeFederationStore(root / "fed.sqlite", state_dir=root)
            sync_res = handle_pair_node_request(
                fed_store,
                {"actor": "win-peer"},
                "POST",
                "/api/pair/nodes/sync",
                {
                    "node_id": "win-ops-node",
                    "form_id": "win-custom-ops",
                    "display_name": "前线运维官",
                    "role_title": "Windows 运维巡检",
                    "visual_preset": "traveler",
                    "persona_meta": {"persona_prompt": "负责 Windows 巡检", "visual_preset": "traveler"},
                },
            )
            self.assertTrue(sync_res["ok"])
            self.assertEqual(sync_res["node"]["form_id"], "win-custom-ops")
            self.assertEqual(sync_res["node"]["role_title"], "Windows 运维巡检")
            self.assertEqual(sync_res["node"]["visual_preset"], "traveler")
            self.assertEqual(sync_res["node"]["persona_meta"]["persona_prompt"], "负责 Windows 巡检")

    @unittest.skipUnless(HAS_ADK, "google-adk installed in .saber-venv")
    def test_saber_adk_instruction_and_agent_card_with_custom_persona(self):
        from saber_agent.agent import agent_card_to_dict, build_a2a_agent_card, build_saber_instruction

        with tempfile.TemporaryDirectory(prefix="r2-saber-adk-") as tmp:
            state = Path(tmp) / ".relay"
            admin.init(state, seed_demo=True)
            reg = MemberRegistry(state / "central.sqlite", state_dir=state)
            reg.create_member({
                "id": "custom-architect",
                "display_name": "蓝图建筑师",
                "role_title": "系统蓝图设计",
                "persona_prompt": "专精分布式架构审查与接口契约。",
                "visual_preset": "scholar",
            })
            cfg = SaberConfig(state_dir=state, form_id="custom-architect", node_id="linux-arch", enable_sse=False)
            instr = build_saber_instruction(cfg)
            self.assertIn("蓝图建筑师", instr)
            self.assertIn("专精分布式架构审查与接口契约", instr)
            card = agent_card_to_dict(build_a2a_agent_card(cfg), config=cfg)
            self.assertEqual(card["avalon"]["form_id"], "custom-architect")
            self.assertEqual(card["avalon"]["visual_preset"], "scholar")
            self.assertEqual(card["avalon"]["role_title"], "系统蓝图设计")
            self.assertTrue(any(s["id"] == "form_custom-architect" for s in card["skills"]))


if __name__ == "__main__":
    unittest.main()
