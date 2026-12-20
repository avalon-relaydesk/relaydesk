"""Avalon v3.6 Phase 1B verification suite:
1. Structured member metadata (`origin_type`, `host_node_id`, `connection_mode`) & legacy identities.json compat.
2. Purified federation broadcast (`build_local_hub_identity`, `SpokeFederationClient._collect_local_agents`,
   and `NodeFederationStore.upsert_node`) eliminating reverse pollution (`muse`/cloud/federated/archived).
3. Single authoritative 3-group roster (`build_roster`) with zero fake members and zero `node_id=None`,
   plus deterministic canonical address & bare `@actor` disambiguation (`resolve_target_address` / 409).
4. Hot-reloaded Tailscale `runtime-network.json` loopback proxy Host validation (200 on loopback +
   `allow_funnel=False`, 421 on non-loopback or `allow_funnel=True` with empty `AVALON_TRUSTED_HOSTS`).
"""
from __future__ import annotations

from contextlib import closing
import http.client
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from desk import admin, node_federation, tailscale_auto
from desk.fs_compat import atomic_write_text
from desk.handoff_mcp import init_actor
from desk.member_registry import (
    CONNECTION_MODES,
    DisambiguationFault,
    MemberRegistry,
    ORIGIN_TYPES,
    build_roster,
    derive_member_metadata,
    resolve_target_address,
)
from desk.node_federation import (
    NodeFederationStore,
    SpokeFederationClient,
    build_local_hub_identity,
)
from desk.server import Relay
from desk.server_auth import is_valid_host_header
from desk.store import Fault, Store, timestamp


def _raw_http_get(
    port: int,
    path: str,
    *,
    host_header: str,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10.0)
    try:
        req_headers = {"Accept": "application/json", "Host": host_header}
        if headers:
            req_headers.update(headers)
        conn.putrequest("GET", path, skip_host=True)
        for k, v in req_headers.items():
            conn.putheader(k, v)
        conn.endheaders()
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace")
        try:
            body = json.loads(raw) if raw else {}
        except ValueError:
            body = {"raw": raw}
        return resp.status, body
    finally:
        conn.close()


class TestStructuredMemberMetadata(unittest.TestCase):
    def test_legacy_identities_deterministic_derivation_and_zero_null_node_id(self):
        with tempfile.TemporaryDirectory(prefix="v36-p1b-meta-") as tmp:
            state = Path(tmp) / ".relay"
            admin.init(state, include_saber=True)
            init_actor(state, "antigravity", name="Antigravity (agy)", location="Windows", scopes=["demo"])
            init_actor(state, "muse", name="Muse Code", location="Windows", scopes=["demo"])
            init_actor(state, "claude", name="Claude Code (本机)", location="Windows", scopes=["demo"])

            id_path = state / "identities.json"
            raw_ids = json.loads(id_path.read_text(encoding="utf-8"))
            # Simulate legacy identities.json without explicit origin_type/host_node_id
            raw_ids["claude"]["source"] = "auto-discovered"
            raw_ids["claude"]["adapter"] = "claude"
            raw_ids["claude"]["connection_mode"] = "cli_worker"
            raw_ids["cloud-helper"] = {
                "name": "云端分析助手",
                "location": "云端",
                "role": "agent",
                "scopes": ["demo"],
            }
            raw_ids["paired-win"] = {
                "name": "远端伙伴",
                "location": "LAN",
                "role": "agent",
                "scopes": ["demo"],
                "pairing_status": "paired",
                "node_id": "demo-linux",
            }
            raw_ids["ghost-demo"] = {
                "name": "已归档假成员",
                "location": "Linux",
                "role": "agent",
                "scopes": ["demo"],
                "archived": True,
            }
            id_path.write_text(json.dumps(raw_ids, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

            with patch.dict(os.environ, {"AVALON_NODE_ID": "win-node-example"}):
                reg = MemberRegistry(state / "central.sqlite", state_dir=state)
                active_members = {m["id"]: m for m in reg.list_members(include_archived=False)}
                self.assertNotIn("ghost-demo", active_members)

                # Local members: non-null host_node_id & node_id == local node_id
                self.assertEqual(active_members["saber"]["origin_type"], "local")
                self.assertEqual(active_members["saber"]["host_node_id"], "win-node-example")
                self.assertEqual(active_members["saber"]["node_id"], "win-node-example")
                self.assertEqual(active_members["saber"]["connection_mode"], "saber_sidecar")

                self.assertEqual(active_members["antigravity"]["origin_type"], "local")
                self.assertEqual(active_members["antigravity"]["host_node_id"], "win-node-example")
                self.assertEqual(active_members["antigravity"]["connection_mode"], "mcp_stdio")
                self.assertEqual(
                    active_members["antigravity"]["canonical_address"],
                    "antigravity@win-node-example",
                )

                # Legacy auto_discovery connection_mode="cli_worker" normalizes to "worker_poll"
                self.assertEqual(active_members["claude"]["origin_type"], "local")
                self.assertEqual(active_members["claude"]["connection_mode"], "worker_poll")

                # Cloud detection: muse (even with location="Windows") and 云端 location
                self.assertEqual(active_members["muse"]["origin_type"], "cloud")
                self.assertEqual(active_members["muse"]["host_node_id"], "cloud")
                self.assertEqual(active_members["muse"]["connection_mode"], "cloud_api")
                self.assertEqual(active_members["muse"]["canonical_address"], "muse@cloud")

                self.assertEqual(active_members["cloud-helper"]["origin_type"], "cloud")
                self.assertEqual(active_members["cloud-helper"]["host_node_id"], "cloud")
                self.assertEqual(active_members["cloud-helper"]["connection_mode"], "cloud_api")

                # Paired remote -> federated + peer node_id
                self.assertEqual(active_members["paired-win"]["origin_type"], "federated")
                self.assertEqual(active_members["paired-win"]["host_node_id"], "demo-linux")
                self.assertEqual(active_members["paired-win"]["canonical_address"], "paired-win@demo-linux")

                for m in active_members.values():
                    self.assertIn(m["origin_type"], ORIGIN_TYPES)
                    self.assertIn(m["connection_mode"], CONNECTION_MODES)
                    self.assertTrue(m["host_node_id"])
                    self.assertIsNotNone(m["node_id"])

                # Verify Relay.list_identities enriches identically without breaking reload_identities no-op
                with Relay(("127.0.0.1", 0), state) as relay:
                    relay.node_id = "win-node-example"
                    self.assertFalse(relay.reload_identities())
                    listed = relay.list_identities()
                    self.assertNotIn("ghost-demo", listed)
                    self.assertEqual(listed["owner"]["origin_type"], "local")
                    self.assertEqual(listed["owner"]["host_node_id"], "win-node-example")
                    self.assertEqual(listed["muse"]["origin_type"], "cloud")
                    self.assertEqual(listed["muse"]["host_node_id"], "cloud")
                    self.assertEqual(listed["claude"]["connection_mode"], "worker_poll")
                    self.assertEqual(listed["paired-win"]["origin_type"], "federated")
                    self.assertEqual(listed["paired-win"]["host_node_id"], "demo-linux")

                    # Relay.members(owner) never emits node_id=None for agents
                    for item in relay.members("owner"):
                        if item["role"] == "agent":
                            self.assertIsNotNone(item.get("node_id"))
                            self.assertTrue(str(item.get("node_id")).strip())

    def test_legacy_sqlite_table_migration_and_explicit_member_creation(self):
        with tempfile.TemporaryDirectory(prefix="v36-p1b-mig-") as tmp:
            state = Path(tmp) / ".relay"
            admin.init(state)
            db_path = state / "central.sqlite"
            # Pre-create legacy avalon_members table WITHOUT origin_type / host_node_id / connection_mode
            with closing(sqlite3.connect(str(db_path))) as conn, conn:
                conn.executescript(
                    """
                    CREATE TABLE avalon_members (
                        id TEXT PRIMARY KEY,
                        display_name TEXT NOT NULL,
                        role_title TEXT NOT NULL,
                        persona_prompt TEXT NOT NULL,
                        capabilities_json TEXT NOT NULL,
                        visual_preset TEXT NOT NULL,
                        accent_tone TEXT NOT NULL,
                        execution_mode TEXT NOT NULL,
                        adapter TEXT NOT NULL,
                        scopes_json TEXT NOT NULL,
                        coordinator INTEGER NOT NULL DEFAULT 0,
                        is_preset INTEGER NOT NULL DEFAULT 0,
                        archived INTEGER NOT NULL DEFAULT 0,
                        node_id TEXT,
                        principal_actor TEXT,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );
                    INSERT INTO avalon_members VALUES (
                        'legacy-remote', '远端哨兵', '巡检', '提示', '[]',
                        'traveler', 'gold', 'remote_spoke', '', '["demo"]',
                        0, 0, 0, 'demo-linux', NULL, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z'
                    );
                    """
                )

            reg = MemberRegistry(db_path, state_dir=state, local_node_id="win-knight")
            with closing(sqlite3.connect(str(db_path))) as conn:
                cols = {r[1] for r in conn.execute("PRAGMA table_info(avalon_members)").fetchall()}
                self.assertTrue({"origin_type", "host_node_id", "connection_mode"}.issubset(cols))

            legacy = reg.get_member("legacy-remote")
            self.assertIsNotNone(legacy)
            self.assertEqual(legacy["origin_type"], "federated")
            self.assertEqual(legacy["host_node_id"], "demo-linux")
            self.assertEqual(legacy["connection_mode"], "pull_only")

            created_cloud = reg.create_member({
                "id": "cloud-oracle",
                "display_name": "云端先知",
                "origin_type": "cloud",
                "connection_mode": "mcp_http",
            })
            self.assertEqual(created_cloud["origin_type"], "cloud")
            self.assertEqual(created_cloud["host_node_id"], "cloud")
            self.assertEqual(created_cloud["connection_mode"], "mcp_http")
            self.assertEqual(created_cloud["canonical_address"], "cloud-oracle@cloud")

            disk_ids = json.loads((state / "identities.json").read_text(encoding="utf-8"))
            self.assertEqual(disk_ids["cloud-oracle"]["origin_type"], "cloud")
            self.assertEqual(disk_ids["cloud-oracle"]["host_node_id"], "cloud")
            self.assertEqual(disk_ids["cloud-oracle"]["connection_mode"], "mcp_http")

            # Verify cloud vs local-install name heuristic
            uninstalled_cloud = derive_member_metadata(
                "saas-bot",
                {"name": "云端评审助手", "location": "", "role": "agent"},
                local_node_id="win-knight",
            )
            self.assertEqual(uninstalled_cloud["origin_type"], "cloud")
            self.assertEqual(uninstalled_cloud["host_node_id"], "cloud")
            self.assertEqual(uninstalled_cloud["connection_mode"], "cloud_api")

            installed_local = derive_member_metadata(
                "codex",
                {
                    "name": "Codex 云端同步工具",
                    "location": "Windows",
                    "role": "agent",
                    "source": "auto-discovered",
                    "adapter": "codex",
                },
                local_node_id="win-knight",
            )
            self.assertEqual(installed_local["origin_type"], "local")
            self.assertEqual(installed_local["host_node_id"], "win-knight")
            self.assertEqual(installed_local["connection_mode"], "worker_poll")


class TestPurifiedFederationBroadcast(unittest.TestCase):
    def test_hub_identity_and_spoke_collector_strictly_exclude_muse_cloud_federated_and_archived(self):
        with tempfile.TemporaryDirectory(prefix="v36-p1b-fed-pure-") as tmp:
            state = Path(tmp) / ".relay"
            admin.init(state, include_saber=True)
            init_actor(state, "antigravity", name="Antigravity", location="Windows", scopes=["demo"])
            init_actor(state, "codex", name="Codex CLI", location="Windows", scopes=["demo"])
            init_actor(state, "muse", name="Muse Code", location="Windows", scopes=["demo"])
            init_actor(state, "cloud-bot", name="云端代理", location="云端", scopes=["demo"])
            init_actor(state, "archived-bot", name="历史假成员", location="Windows", scopes=["demo"])

            id_path = state / "identities.json"
            raw_ids = json.loads(id_path.read_text(encoding="utf-8"))
            raw_ids["antigravity"]["connection_mode"] = "mcp_stdio"
            raw_ids["antigravity"]["adapter"] = "antigravity"
            raw_ids["codex"]["adapter"] = "codex"
            raw_ids["codex"]["connection_mode"] = "cli_worker"
            raw_ids["archived-bot"]["archived"] = True
            raw_ids["paired-remote"] = {
                "name": "配对远端",
                "location": "LAN",
                "role": "agent",
                "scopes": ["demo"],
                "pairing_status": "paired",
                "node_id": "demo-linux",
            }
            id_path.write_text(json.dumps(raw_ids, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

            # 1. Verify build_local_hub_identity(server) purifies local_agents and reports accurate online/mode
            with Relay(("127.0.0.1", 0), state) as relay:
                relay.node_id = "win-node-example"
                relay.record_contact("antigravity", publish=False)
                relay.record_contact("saber", publish=False)
                # Leave codex offline!

                hub_ident = build_local_hub_identity(relay)
                agents_by_id = {a["id"]: a for a in hub_ident.local_agents}
                self.assertEqual(set(agents_by_id.keys()), {"saber", "antigravity", "codex"})
                for forbidden in ("muse", "cloud-bot", "archived-bot", "paired-remote", "owner"):
                    self.assertNotIn(forbidden, agents_by_id)

                self.assertTrue(agents_by_id["antigravity"]["online"])
                self.assertEqual(agents_by_id["antigravity"]["connection_mode"], "mcp_stdio")
                self.assertEqual(agents_by_id["antigravity"]["origin_type"], "local")
                self.assertTrue(agents_by_id["saber"]["online"])
                self.assertEqual(agents_by_id["saber"]["connection_mode"], "saber_sidecar")
                self.assertFalse(agents_by_id["codex"]["online"])
                self.assertEqual(agents_by_id["codex"]["connection_mode"], "worker_poll")

            # 2. Verify SpokeFederationClient._collect_local_agents() purifies & tracks real presence
            store = Store(state / "central.sqlite", raw_ids)
            from desk import discussion_v36

            discussion_v36.setup(store)
            with closing(store._connect()) as conn, conn:
                conn.execute(
                    "INSERT INTO desktop_sessions("
                    "session_key, actor, client_type, project_alias, project_path, "
                    "external_project_id, conversation_id, title, last_seen_at, updated_at"
                    ") VALUES ('sess-agy-1', 'antigravity', 'antigravity', 'avalon', '', '', '', 'Work', ?, ?)",
                    (timestamp(), timestamp()),
                )

            spoke = SpokeFederationClient(
                hub_url="https://127.0.0.1:8767",
                node_id="win-node-example",
                state_dir=state,
            )
            collected = {a["id"]: a for a in spoke._collect_local_agents()}
            self.assertEqual(set(collected.keys()), {"saber", "antigravity", "codex"})
            for forbidden in ("muse", "cloud-bot", "archived-bot", "paired-remote", "owner"):
                self.assertNotIn(forbidden, collected)
            self.assertTrue(collected["antigravity"]["online"])
            self.assertFalse(collected["saber"]["online"])
            self.assertFalse(collected["codex"]["online"])
            self.assertEqual(collected["antigravity"]["connection_mode"], "mcp_stdio")
            self.assertEqual(collected["saber"]["connection_mode"], "saber_sidecar")
            self.assertEqual(collected["codex"]["connection_mode"], "worker_poll")

            # 3. Inbound defense-in-depth: upsert_node strips polluted entries even from older peers
            fed_store = NodeFederationStore(state / "fed-in.sqlite", state_dir=state)
            peer = fed_store.upsert_node(
                node_id="demo-linux",
                form_id="knight",
                display_name="Linux Knight",
                local_agents=[
                    {"id": "expert", "name": "Expert", "online": True, "connection_mode": "worker_poll"},
                    {"id": "muse", "name": "Muse Code", "online": True, "source": "local"},
                    {"id": "cloud-x", "name": "云端成员", "location": "云端", "online": True},
                    {"id": "fed-x", "name": "Remote", "origin_type": "federated", "online": True},
                    {"id": "arch-x", "name": "Old", "archived": True, "online": True},
                    {"id": "pair-x", "name": "Paired", "pairing_status": "paired", "online": True},
                ],
            )
            self.assertEqual([a["id"] for a in peer.local_agents], ["expert"])
            self.assertEqual(peer.local_agents[0]["connection_mode"], "worker_poll")

            # 4. Pair sync endpoint purifies local_agents AND clears stale list when all entries are polluted
            sync_ok = node_federation.handle_pair_node_request(
                fed_store,
                {"actor": "win-peer"},
                "POST",
                "/api/pair/nodes/sync",
                {
                    "node_id": "win-spoke-sync",
                    "form_id": "traveler",
                    "local_agents": [
                        {"id": "codex", "name": "Codex", "online": True, "connection_mode": "worker_poll"},
                        {"id": "muse", "name": "Muse", "online": True},
                    ],
                },
            )
            self.assertEqual([a["id"] for a in sync_ok["node"]["local_agents"]], ["codex"])

            sync_clear = node_federation.handle_pair_node_request(
                fed_store,
                {"actor": "win-peer"},
                "POST",
                "/api/pair/nodes/sync",
                {
                    "node_id": "win-spoke-sync",
                    "form_id": "traveler",
                    "local_agents": [{"id": "muse", "name": "Muse", "online": True}],
                },
            )
            self.assertEqual(sync_clear["node"]["local_agents"], [])


class TestGroupedRosterAndDisambiguation(unittest.TestCase):
    def _build_two_node_relay(self, state: Path) -> Relay:
        admin.init(state, include_saber=True)
        init_actor(state, "antigravity", name="Antigravity (Win)", location="Windows", scopes=["demo"])
        init_actor(state, "muse", name="Muse Code", location="Windows", scopes=["demo"])
        init_actor(state, "fake-demo", name="已归档成员", location="Linux", scopes=["demo"])

        id_path = state / "identities.json"
        raw_ids = json.loads(id_path.read_text(encoding="utf-8"))
        raw_ids["antigravity"]["connection_mode"] = "mcp_stdio"
        raw_ids["antigravity"]["adapter"] = "antigravity"
        raw_ids["fake-demo"]["archived"] = True
        id_path.write_text(json.dumps(raw_ids, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        relay = Relay(("127.0.0.1", 0), state)
        relay.node_id = "win-node-example"
        relay.node_name = "Windows 中枢"
        relay.record_contact("saber", publish=False)
        relay.record_contact("antigravity", publish=False)

        # Register online federated Linux node with `expert` AND a same-name `antigravity`
        relay.node_federation.upsert_node(
            node_id="demo-linux",
            form_id="knight",
            display_name="Linux 主机",
            active_transport="tailscale_direct",
            trust_tier="owner_self",
            local_agents=[
                {"id": "expert", "name": "Expert (Linux)", "online": True, "connection_mode": "worker_poll"},
                {"id": "antigravity", "name": "Antigravity (Linux)", "online": True, "connection_mode": "mcp_stdio"},
            ],
        )
        # Also simulate an offline federated node whose cached agent was previously online
        relay.node_federation.upsert_node(
            node_id="mac-scholar",
            form_id="scholar",
            display_name="Mac 学者",
            active_transport="lan_direct",
            trust_tier="owner_self",
            local_agents=[
                {"id": "claude", "name": "Claude (Mac)", "online": True, "connection_mode": "worker_poll"},
            ],
            now=time.time() - 600.0,
        )
        # Also simulate a revoked node (must be hidden from roster)
        relay.node_federation.upsert_node(
            node_id="revoked-peer",
            form_id="poet",
            display_name="已吊销节点",
            local_agents=[{"id": "poetbot", "name": "Poet", "online": True}],
        )
        relay.node_federation.revoke_node("revoked-peer")

        # Inject a raw legacy polluted `muse` directly into demo-linux SQLite column to test read-side defense
        with closing(sqlite3.connect(str(state / "central.sqlite"))) as conn, conn:
            row = conn.execute(
                "SELECT local_agents FROM federated_nodes WHERE node_id='demo-linux'"
            ).fetchone()
            polluted = json.loads(row[0]) + [{"id": "muse", "name": "Muse Polluted", "online": True}]
            conn.execute(
                "UPDATE federated_nodes SET local_agents=? WHERE node_id='demo-linux'",
                (json.dumps(polluted, ensure_ascii=False),),
            )
        return relay

    def test_build_roster_three_groups_zero_fake_zero_null_and_reexport(self):
        self.assertIs(node_federation.build_roster, build_roster)
        self.assertIs(node_federation.resolve_target_address, resolve_target_address)
        self.assertIs(node_federation.DisambiguationFault, DisambiguationFault)

        with tempfile.TemporaryDirectory(prefix="v36-p1b-roster-") as tmp:
            state = Path(tmp) / ".relay"
            with self._build_two_node_relay(state) as relay:
                roster = build_roster(relay, "owner")
                self.assertTrue(roster["ok"])

                # Local node group
                local_grp = roster["local_node"]
                self.assertEqual(local_grp["node_id"], "win-node-example")
                self.assertEqual(local_grp["display_name"], "Windows 中枢")
                local_ids = {m["id"] for m in local_grp["members"]}
                self.assertEqual(local_ids, {"owner", "saber", "antigravity"})
                self.assertNotIn("muse", local_ids)
                self.assertNotIn("fake-demo", local_ids)

                # Federated nodes group
                fed_by_node = {n["node_id"]: n for n in roster["federated_nodes"]}
                self.assertEqual(set(fed_by_node.keys()), {"demo-linux", "mac-scholar"})
                self.assertNotIn("revoked-peer", fed_by_node)

                linux_node = fed_by_node["demo-linux"]
                self.assertTrue(linux_node["online"])
                self.assertEqual(linux_node["transport"], "tailscale_direct")
                linux_member_ids = {m["id"] for m in linux_node["members"]}
                self.assertEqual(linux_member_ids, {"expert", "antigravity"})
                # Legacy polluted muse in federated_nodes SQLite MUST be filtered out!
                self.assertNotIn("muse", linux_member_ids)

                mac_node = fed_by_node["mac-scholar"]
                self.assertFalse(mac_node["online"])
                self.assertEqual(len(mac_node["members"]), 1)
                self.assertFalse(mac_node["members"][0]["online"])
                self.assertEqual(mac_node["members"][0]["presence_label"], "节点离线")

                # Cloud group
                cloud_ids = {m["id"] for m in roster["cloud_agents"]}
                self.assertEqual(cloud_ids, {"muse"})
                muse_entry = roster["cloud_agents"][0]
                self.assertEqual(muse_entry["origin_type"], "cloud")
                self.assertEqual(muse_entry["host_node_id"], "cloud")
                self.assertEqual(muse_entry["canonical_address"], "muse@cloud")
                self.assertEqual(muse_entry["connection_mode"], "cloud_api")

                # All members flat list invariants: required keys, zero None host_node_id/node_id, unique addresses
                required_keys = {
                    "id",
                    "name",
                    "role",
                    "origin_type",
                    "host_node_id",
                    "canonical_address",
                    "connection_mode",
                    "online",
                    "presence_label",
                }
                all_members = roster["all_members"]
                addresses = [m["canonical_address"] for m in all_members]
                self.assertEqual(len(addresses), len(set(addresses)))
                self.assertIn("antigravity@win-node-example", addresses)
                self.assertIn("antigravity@demo-linux", addresses)
                self.assertIn("expert@demo-linux", addresses)
                self.assertIn("muse@cloud", addresses)
                for m in all_members:
                    self.assertTrue(required_keys.issubset(m.keys()), f"Missing keys in {m}")
                    self.assertIsNotNone(m["host_node_id"])
                    self.assertIsNotNone(m["node_id"])
                    self.assertTrue(str(m["host_node_id"]).strip())
                    self.assertIn(m["origin_type"], ORIGIN_TYPES)
                    self.assertIn(m["connection_mode"], CONNECTION_MODES)
                    self.assertEqual(m["canonical_address"], f"{m['id']}@{m['host_node_id']}")
                    self.assertTrue(m["presence_label"])

    def test_resolve_target_address_exact_routing_and_409_disambiguation(self):
        with tempfile.TemporaryDirectory(prefix="v36-p1b-disambig-") as tmp:
            state = Path(tmp) / ".relay"
            with self._build_two_node_relay(state) as relay:
                # 1. Explicit actor@node_id exact routing
                r_local = resolve_target_address(relay, "owner", "antigravity@win-node-example")
                self.assertTrue(r_local["is_local"])
                self.assertEqual(r_local["canonical_address"], "antigravity@win-node-example")
                self.assertEqual(r_local["resolution_source"], "explicit")

                r_remote = resolve_target_address(relay, "owner", "@antigravity@demo-linux")
                self.assertFalse(r_remote["is_local"])
                self.assertEqual(r_remote["host_node_id"], "demo-linux")
                self.assertEqual(r_remote["canonical_address"], "antigravity@demo-linux")
                self.assertEqual(r_remote["origin_type"], "federated")

                r_cloud = resolve_target_address(relay, "owner", "muse@cloud")
                self.assertEqual(r_cloud["origin_type"], "cloud")
                self.assertEqual(r_cloud["canonical_address"], "muse@cloud")

                # Explicit missing node or archived member -> 404 (never falls back to another node!)
                with self.assertRaises(Fault) as miss_node:
                    resolve_target_address(relay, "owner", "antigravity@ghost-node")
                self.assertEqual(miss_node.exception.status, 404)

                with self.assertRaises(Fault) as arch_err:
                    resolve_target_address(relay, "owner", "fake-demo@win-node-example")
                self.assertEqual(arch_err.exception.status, 404)

                # 2. Bare unique actors resolve globally without ambiguity
                r_expert = resolve_target_address(relay, "owner", "@expert")
                self.assertEqual(r_expert["canonical_address"], "expert@demo-linux")
                self.assertEqual(r_expert["resolution_source"], "global_unique")

                r_muse = resolve_target_address(relay, "owner", "muse")
                self.assertEqual(r_muse["canonical_address"], "muse@cloud")
                self.assertEqual(r_muse["resolution_source"], "global_unique")

                # 3. Bare @antigravity with BOTH local & remote online -> MUST raise 409 DisambiguationFault!
                with self.assertRaises(DisambiguationFault) as ambig:
                    resolve_target_address(relay, "owner", "@antigravity")
                self.assertIsInstance(ambig.exception, Fault)
                self.assertEqual(ambig.exception.status, 409)
                self.assertEqual(
                    ambig.exception.candidates,
                    ["antigravity@win-node-example", "antigravity@demo-linux"],
                )
                body = ambig.exception.to_response_body()
                self.assertEqual(body["error_code"], "target_ambiguous")
                self.assertEqual(
                    body["candidates"],
                    ["antigravity@win-node-example", "antigravity@demo-linux"],
                )
                self.assertIn("antigravity@win-node-example", ambig.exception.message)
                self.assertIn("antigravity@demo-linux", ambig.exception.message)

                # 4. Bare @antigravity with unique thread_participant -> resolves without cross-routing!
                r_tp_remote = resolve_target_address(
                    relay,
                    "owner",
                    "antigravity",
                    thread_participants=[
                        {"actor": "owner", "node_id": ""},
                        {"actor": "antigravity", "node_id": "demo-linux"},
                    ],
                )
                self.assertEqual(r_tp_remote["canonical_address"], "antigravity@demo-linux")
                self.assertEqual(r_tp_remote["resolution_source"], "thread_participant")

                r_tp_local = resolve_target_address(
                    relay,
                    "owner",
                    "antigravity",
                    thread_participants=[{"actor": "antigravity", "node_id": ""}],
                )
                self.assertEqual(r_tp_local["canonical_address"], "antigravity@win-node-example")
                self.assertEqual(r_tp_local["resolution_source"], "thread_participant")

                # String-format thread_participants also resolves deterministically
                r_tp_str = resolve_target_address(
                    relay,
                    "owner",
                    "@antigravity",
                    thread_participants=["owner", "antigravity@demo-linux"],
                )
                self.assertEqual(r_tp_str["canonical_address"], "antigravity@demo-linux")
                self.assertEqual(r_tp_str["resolution_source"], "thread_participant")

                # Malformed specs raise 400; unknown bare actor raises 404
                for bad_spec in ("", "   ", "a@b@c", "../evil", "antigravity@bad node"):
                    with self.assertRaises(Fault) as bad_err:
                        resolve_target_address(relay, "owner", bad_spec)
                    self.assertEqual(bad_err.exception.status, 400)
                with self.assertRaises(Fault) as miss_bare:
                    resolve_target_address(relay, "owner", "does-not-exist")
                self.assertEqual(miss_bare.exception.status, 404)

                # Both local & remote enrolled in same thread -> bare @antigravity still returns 409!
                with self.assertRaises(DisambiguationFault) as tp_ambig:
                    resolve_target_address(
                        relay,
                        "owner",
                        "antigravity",
                        thread_participants=[
                            {"actor": "antigravity", "node_id": ""},
                            {"actor": "antigravity", "node_id": "demo-linux"},
                        ],
                    )
                self.assertEqual(tp_ambig.exception.status, 409)
                self.assertEqual(len(tp_ambig.exception.candidates), 2)

                # 5. If remote antigravity goes offline while local stays online -> unique online match!
                relay.node_federation.upsert_node(
                    node_id="demo-linux",
                    form_id="knight",
                    display_name="Linux 主机",
                    active_transport="tailscale_direct",
                    trust_tier="owner_self",
                    local_agents=[
                        {"id": "expert", "name": "Expert (Linux)", "online": True, "connection_mode": "worker_poll"},
                        {"id": "antigravity", "name": "Antigravity (Linux)", "online": False, "connection_mode": "mcp_stdio"},
                    ],
                )
                r_unique_online = resolve_target_address(relay, "owner", "antigravity")
                self.assertEqual(r_unique_online["canonical_address"], "antigravity@win-node-example")
                self.assertEqual(r_unique_online["resolution_source"], "global_unique_online")

                # 6. If BOTH local & remote antigravity are offline -> still raises 409 (never blindly guesses!)
                with relay._presence_lock:
                    relay.seen["antigravity"] = time.monotonic() - 120.0
                with self.assertRaises(DisambiguationFault) as both_offline:
                    resolve_target_address(relay, "owner", "antigravity")
                self.assertEqual(both_offline.exception.status, 409)
                self.assertEqual(
                    both_offline.exception.candidates,
                    ["antigravity@win-node-example", "antigravity@demo-linux"],
                )


class TestDynamicTailscaleTrustedHostHotReload(unittest.TestCase):
    def setUp(self) -> None:
        tailscale_auto.clear_runtime_trusted_hosts_cache()

    def tearDown(self) -> None:
        tailscale_auto.clear_runtime_trusted_hosts_cache()

    def test_empty_env_hot_reloads_runtime_network_on_loopback_and_blocks_non_loopback_or_funnel(self):
        with tempfile.TemporaryDirectory(prefix="v36-p1b-host-") as tmp:
            state = Path(tmp) / ".relay"
            admin.init(state)
            owner_tok = (state / "tokens" / "owner").read_text(encoding="utf-8").strip()
            fqdn = "win-hub.example.test"
            runtime_path = state / tailscale_auto.RUNTIME_NETWORK_FILENAME

            old_env = os.environ.get("AVALON_TRUSTED_HOSTS")
            os.environ.pop("AVALON_TRUSTED_HOSTS", None)
            try:
                with Relay(("127.0.0.1", 0), state) as relay:
                    srv_thread = threading.Thread(target=relay.serve_forever, daemon=True)
                    srv_thread.start()
                    port = relay.server_port
                    try:
                        # 1. Before runtime-network.json exists -> 421 rejected
                        st0, _ = _raw_http_get(port, "/healthz", host_header=fqdn)
                        self.assertEqual(st0, 421)

                        # 2. Write 0600 runtime-network.json with allow_funnel=False -> hot-reloads immediately -> 200!
                        atomic_write_text(
                            runtime_path,
                            json.dumps(
                                {
                                    "version": 1,
                                    "tailscale_fqdn": fqdn,
                                    "tailscale_ip": "192.0.2.23",
                                    "allow_funnel": False,
                                    "updated_at": timestamp(),
                                },
                                ensure_ascii=False,
                                indent=2,
                            )
                            + "\n",
                            mode=0o600,
                            create_parents=True,
                        )
                        st_ok, body_ok = _raw_http_get(port, "/healthz", host_header=fqdn)
                        self.assertEqual(st_ok, 200, body_ok)
                        self.assertTrue(body_ok.get("ok"))

                        st_me, body_me = _raw_http_get(
                            port,
                            "/api/me",
                            host_header=f"{fqdn}:443",
                            headers={"Authorization": f"Bearer {owner_tok}"},
                        )
                        self.assertEqual(st_me, 200, body_me)
                        self.assertEqual(body_me.get("id"), "owner")

                        # Unmatched domain still blocked -> 421
                        st_evil, _ = _raw_http_get(port, "/healthz", host_header="evil.example.test")
                        self.assertEqual(st_evil, 421)

                        # IPv6 loopback client_ip allowed, non-loopback client_ip HARD REJECTED (anti-DNS-Rebinding)
                        self.assertTrue(
                            is_valid_host_header(fqdn, bind_host="127.0.0.1", client_ip="::1", state_dir=state)
                        )
                        for non_loopback in ("192.0.2.5", "198.51.100.50", "203.0.113.23", "192.0.2.88"):
                            self.assertFalse(
                                is_valid_host_header(
                                    fqdn,
                                    bind_host="127.0.0.1",
                                    client_ip=non_loopback,
                                    state_dir=state,
                                ),
                                f"Expected non-loopback client {non_loopback} to be rejected",
                            )
                            self.assertFalse(
                                is_valid_host_header(
                                    fqdn,
                                    bind_host="0.0.0.0",
                                    client_ip=non_loopback,
                                    state_dir=state,
                                ),
                                f"Expected non-loopback client {non_loopback} on 0.0.0.0 to be rejected",
                            )

                        # Live HTTP server receiving a non-loopback client_address MUST return HTTP 421!
                        orig_finish = relay.finish_request

                        def _spoofed_non_loopback_finish(request, client_address):
                            return orig_finish(request, ("198.51.100.50", client_address[1]))

                        with patch.object(relay, "finish_request", side_effect=_spoofed_non_loopback_finish):
                            st_non_lb, _ = _raw_http_get(port, "/healthz", host_header=fqdn)
                            self.assertEqual(st_non_lb, 421)

                        # 3. Flip allow_funnel=True on disk -> hot-reload MUST immediately fail closed with 421!
                        atomic_write_text(
                            runtime_path,
                            json.dumps(
                                {
                                    "version": 1,
                                    "tailscale_fqdn": fqdn,
                                    "tailscale_ip": "192.0.2.23",
                                    "allow_funnel": True,
                                    "updated_at": timestamp(),
                                },
                                ensure_ascii=False,
                                indent=2,
                            )
                            + "\n",
                            mode=0o600,
                            create_parents=True,
                        )
                        st_funnel, _ = _raw_http_get(port, "/healthz", host_header=fqdn)
                        self.assertEqual(st_funnel, 421)
                        self.assertFalse(
                            is_valid_host_header(fqdn, bind_host="127.0.0.1", client_ip="127.0.0.1", state_dir=state)
                        )
                    finally:
                        relay.shutdown()
                        srv_thread.join(timeout=5)
            finally:
                if old_env is None:
                    os.environ.pop("AVALON_TRUSTED_HOSTS", None)
                else:
                    os.environ["AVALON_TRUSTED_HOSTS"] = old_env


if __name__ == "__main__":
    unittest.main()
