"""End-to-end and unit tests for Dual-Layer Federation Trust Tiers, Node Revocation/Delete, and Saber Health."""
from __future__ import annotations

from argparse import Namespace
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from urllib import error as urlerror
from urllib import request as urlrequest

from desk import admin, e2ee, node_federation, peer_transport, server, service
from desk.sqlite_compat import configure_connection


def _http_json(
    url: str,
    *,
    method: str = "GET",
    payload: dict | None = None,
    token: str | None = None,
    extra_headers: dict[str, str] | None = None,
    timeout: float = 15.0,
) -> tuple[int, dict, dict]:
    body = None
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if payload is not None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if extra_headers:
        headers.update(extra_headers)
    req = urlrequest.Request(url, data=body, headers=headers, method=method)
    opener = urlrequest.build_opener(urlrequest.ProxyHandler({}))
    try:
        with closing(opener.open(req, timeout=timeout)) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else {}, dict(resp.headers.items())
    except urlerror.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        hdrs = dict(exc.headers.items())
        exc.close()
        try:
            parsed = json.loads(raw) if raw else {}
        except ValueError:
            parsed = {"raw": raw}
        return exc.code, parsed, hdrs


def _cleanup_dir(path: Path) -> None:
    for _ in range(10):
        try:
            shutil.rmtree(path)
            return
        except OSError:
            time.sleep(0.08)
    shutil.rmtree(path, ignore_errors=True)


def _start_relay_node(
    state_dir: Path,
    *,
    node_id: str,
    display_name: str,
    form_id: str = "knight",
    enable_peer_runtime: bool = True,
) -> tuple[server.Relay, threading.Thread, str, str, str]:
    admin.init(state_dir, seed_demo=True)
    owner_token = (state_dir / "tokens" / "owner").read_text(encoding="utf-8").strip()
    worker_token = (state_dir / "tokens" / "backend").read_text(encoding="utf-8").strip()
    relay_srv = server.Relay(
        ("127.0.0.1", 0),
        state_dir,
        enable_peer_runtime=enable_peer_runtime,
        peer_port=0,
        enable_udp_discovery=False,
    )
    relay_srv.allow_loopback_peers = True
    relay_srv.node_id = node_id
    relay_srv.node_name = display_name
    relay_srv.saber_form = form_id
    peer_port = relay_srv.peer_server.server_port if relay_srv.peer_server is not None else 0
    if peer_port > 0:
        relay_srv.candidate_endpoints_override = [
            {
                "kind": "lan",
                "host": "127.0.0.1",
                "port": peer_port,
                "url": f"http://127.0.0.1:{peer_port}",
            }
        ]
    if relay_srv.node_transport is not None:
        relay_srv.node_transport.lan_timeout = 0.8
        relay_srv.node_transport.tailscale_timeout = 0.8
        relay_srv.node_transport.heartbeat_interval = 60.0
    th = threading.Thread(target=relay_srv.serve_forever, daemon=True)
    th.start()
    return relay_srv, th, f"http://127.0.0.1:{relay_srv.server_port}", owner_token, worker_token


class TrustTierMigrationTests(unittest.TestCase):
    def test_lossless_migration_adds_trust_columns_with_conservative_defaults(self):
        tmp = Path(tempfile.mkdtemp(prefix="avalon-trust-mig-"))
        try:
            db_path = tmp / "central.sqlite"
            # Create a legacy pre-Phase-4 federated_nodes table without trust_tier / allowed_kinds_json / revoked_at.
            with closing(sqlite3.connect(db_path, isolation_level=None)) as conn:
                configure_connection(conn, db_path, set_journal=True)
                conn.execute(
                    """
                    CREATE TABLE federated_nodes (
                        node_id TEXT PRIMARY KEY,
                        form_id TEXT NOT NULL,
                        display_name TEXT NOT NULL,
                        role TEXT NOT NULL,
                        hostname TEXT NOT NULL,
                        os_family TEXT NOT NULL,
                        saber_a2a_url TEXT NOT NULL DEFAULT '',
                        local_agents TEXT NOT NULL DEFAULT '[]',
                        paired_actor TEXT NOT NULL DEFAULT '',
                        last_seen REAL NOT NULL,
                        updated_at TEXT NOT NULL
                    )
                    """
                )
                conn.execute(
                    """
                    INSERT INTO federated_nodes(
                        node_id, form_id, display_name, role, hostname, os_family, last_seen, updated_at
                    ) VALUES ('legacy-peer', 'traveler', 'Legacy Peer', 'spoke', 'legacy-host', 'linux', ?, '2026-01-01T00:00:00Z')
                    """,
                    (time.time(),),
                )

            fed = node_federation.NodeFederationStore(db_path, state_dir=tmp)
            node = fed.get_node("legacy-peer")
            self.assertIsNotNone(node)
            assert node is not None
            self.assertEqual(node.trust_tier, "external_peer")
            self.assertEqual(node.allowed_kinds, ["ping", "heartbeat"])
            self.assertEqual(node.revoked_at, "")
            as_dict = node.to_dict()
            self.assertEqual(as_dict["trust_tier"], "external_peer")
            self.assertEqual(as_dict["allowed_kinds"], ["ping", "heartbeat"])
            self.assertFalse(as_dict["revoked"])
        finally:
            _cleanup_dir(tmp)


class DualNodeTrustTierEnforcementTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="avalon-trust-e2e-"))
        self.srv_a, self.th_a, self.url_a, self.tok_a, self.worker_tok_a = _start_relay_node(
            self.tmp / "node-a",
            node_id="owner-win-a",
            display_name="Windows 主节点 A",
            form_id="knight",
        )
        self.srv_b, self.th_b, self.url_b, self.tok_b, self.worker_tok_b = _start_relay_node(
            self.tmp / "node-b",
            node_id="peer-linux-b",
            display_name="Linux 节点 B",
            form_id="traveler",
        )
        self.b_saber_calls: list[dict] = []

        def _fake_b_saber(cmd_payload: dict) -> dict:
            self.b_saber_calls.append(dict(cmd_payload))
            return {"reply": f"B_EXECUTED:{cmd_payload.get('prompt', '')}"}

        self.srv_b.local_saber_command_handler = _fake_b_saber

    def tearDown(self):
        for srv in (self.srv_a, self.srv_b):
            try:
                srv.shutdown()
            except Exception:
                pass
            try:
                srv.server_close()
            except Exception:
                pass
        for th in (self.th_a, self.th_b):
            th.join(timeout=3.0)
        _cleanup_dir(self.tmp)

    def _pair_nodes(
        self,
        *,
        start_tier: str | None = None,
        join_tier: str | None = None,
        confirm_a_tier: str | None = None,
        confirm_b_tier: str | None = None,
    ) -> tuple[dict, dict]:
        start_body: dict = {"code_format": "6digit", "ttl_seconds": 300}
        if start_tier is not None:
            start_body["trust_tier"] = start_tier
        st_s, res_s, _ = _http_json(
            f"{self.url_a}/api/nodes/pair/start",
            method="POST",
            payload=start_body,
            token=self.tok_a,
        )
        self.assertEqual(st_s, 200, res_s)
        code = res_s["code"]

        join_body: dict = {"input": res_s["pair_key"]}
        if join_tier is not None:
            join_body["trust_tier"] = join_tier
        st_j, res_j, _ = _http_json(
            f"{self.url_b}/api/nodes/pair/join",
            method="POST",
            payload=join_body,
            token=self.tok_b,
        )
        self.assertEqual(st_j, 200, res_j)

        ca_body: dict = {"code": code}
        if confirm_a_tier is not None:
            ca_body["trust_tier"] = confirm_a_tier
        st_ca, conf_a, _ = _http_json(
            f"{self.url_a}/api/nodes/pair/confirm",
            method="POST",
            payload=ca_body,
            token=self.tok_a,
        )
        self.assertEqual(st_ca, 200, conf_a)

        cb_body: dict = {"code": code}
        if confirm_b_tier is not None:
            cb_body["trust_tier"] = confirm_b_tier
        st_cb, conf_b, _ = _http_json(
            f"{self.url_b}/api/nodes/pair/confirm",
            method="POST",
            payload=cb_body,
            token=self.tok_b,
        )
        self.assertEqual(st_cb, 200, conf_b)
        time.sleep(0.15)
        return conf_a, conf_b

    def test_external_peer_blocks_saber_command_allows_ping_and_dynamic_patch_and_delete(self):
        # 1. Invalid trust_tier rejected with 400 on pair/start.
        st_bad, _, _ = _http_json(
            f"{self.url_a}/api/nodes/pair/start",
            method="POST",
            payload={"trust_tier": "super_admin"},
            token=self.tok_a,
        )
        self.assertEqual(st_bad, 400)

        # 2. Default conservative pairing: both sides default to external_peer.
        conf_a, conf_b = self._pair_nodes()
        self.assertEqual(conf_a["node"]["trust_tier"], "external_peer")
        self.assertEqual(conf_a["node"]["allowed_kinds"], ["ping", "heartbeat"])
        self.assertFalse(conf_a["node"]["revoked"])
        self.assertEqual(conf_b["node"]["trust_tier"], "external_peer")

        # GET /api/nodes exposes trust_tier, allowed_kinds, revoked on local hub and remote peer.
        st_list, nodes_b, _ = _http_json(f"{self.url_b}/api/nodes", token=self.tok_b)
        self.assertEqual(st_list, 200)
        b_map = {n["node_id"]: n for n in nodes_b["nodes"]}
        self.assertEqual(b_map["peer-linux-b"]["trust_tier"], "owner_self")
        self.assertEqual(b_map["owner-win-a"]["trust_tier"], "external_peer")
        self.assertEqual(b_map["owner-win-a"]["allowed_kinds"], ["ping", "heartbeat"])
        self.assertFalse(b_map["owner-win-a"]["revoked"])

        # 3. external_peer: ping is ALLOWED and returns verified Ed25519 signature.
        st_ping, ping_res, _ = _http_json(
            f"{self.url_a}/api/nodes/peer-linux-b/command",
            method="POST",
            payload={"kind": "ping", "prompt": "ext-ping", "wait_seconds": 5},
            token=self.tok_a,
        )
        self.assertEqual(st_ping, 200, ping_res)
        self.assertTrue(ping_res["ok"])
        self.assertEqual(ping_res["status"], "replied")
        self.assertTrue(ping_res["verified_signature"])
        self.assertTrue(ping_res["reply"]["pong"])

        # 4. external_peer: saber_command is HARD-BLOCKED with signed rejection receipt & audit log!
        with self.srv_b.event_bus.subscribe(event_types=["nodes.updated"], actor="owner", is_owner=True) as sub_b:
            st_cmd, cmd_res, _ = _http_json(
                f"{self.url_a}/api/nodes/peer-linux-b/command",
                method="POST",
                payload={"prompt": "unauthorized-exec", "wait_seconds": 5},
                token=self.tok_a,
            )
            self.assertEqual(st_cmd, 200, cmd_res)
            self.assertFalse(cmd_res["ok"])
            self.assertEqual(cmd_res["status"], "rejected")
            self.assertTrue(cmd_res.get("policy_denied"))
            self.assertTrue(cmd_res["verified_signature"])
            self.assertEqual(
                cmd_res["error"],
                "外部协作节点未获授权执行本机 Saber 指令（当前信任级别：external_peer）",
            )
            self.assertTrue(cmd_res["reply"]["policy_denied"])
            # Local Saber on B MUST NOT have been invoked!
            self.assertEqual(len(self.b_saber_calls), 0)

            # Policy denial audit recorded in SQLite on B!
            audits = self.srv_b.node_federation.list_policy_audit(node_id="owner-win-a")
            self.assertGreaterEqual(len(audits), 1)
            self.assertEqual(audits[0]["decision"], "rejected")
            self.assertEqual(audits[0]["kind"], "saber_command")
            self.assertEqual(audits[0]["trust_tier"], "external_peer")

            # SSE policy_denied notification pushed to owner on B.
            ev = sub_b.get(timeout=2.0)
            self.assertIsNotNone(ev)
            self.assertEqual(ev["data"]["action"], "policy_denied")

        # 5. Non-owner worker MUST get 403 on PATCH /trust and DELETE /api/nodes/<id>.
        st_w_patch, _, _ = _http_json(
            f"{self.url_b}/api/nodes/owner-win-a/trust",
            method="PATCH",
            payload={"trust_tier": "owner_self"},
            token=self.worker_tok_b,
        )
        self.assertEqual(st_w_patch, 403)
        st_w_del, _, _ = _http_json(
            f"{self.url_b}/api/nodes/owner-win-a",
            method="DELETE",
            token=self.worker_tok_b,
        )
        self.assertEqual(st_w_del, 403)

        # 6. Dynamic upgrade on B: PATCH /api/nodes/owner-win-a/trust -> owner_self (immediate effect!).
        with self.srv_b.event_bus.subscribe(event_types=["nodes.updated"], actor="owner", is_owner=True) as sub_b:
            st_up, up_res, _ = _http_json(
                f"{self.url_b}/api/nodes/owner-win-a/trust",
                method="PATCH",
                payload={"trust_tier": "owner_self"},
                token=self.tok_b,
            )
            self.assertEqual(st_up, 200, up_res)
            self.assertTrue(up_res["ok"])
            self.assertEqual(up_res["node"]["trust_tier"], "owner_self")
            self.assertIn("saber_command", up_res["node"]["allowed_kinds"])
            self.assertIn("a2a_jsonrpc", up_res["node"]["allowed_kinds"])
            ev = sub_b.get(timeout=2.0)
            self.assertIsNotNone(ev)
            self.assertEqual(ev["data"]["action"], "trust_updated")

        # Heartbeat from A must NOT downgrade B's owner_self trust_tier!
        self.srv_a.node_transport.send_heartbeat("peer-linux-b")
        peer_a_on_b = self.srv_b.node_federation.get_node("owner-win-a")
        self.assertIsNotNone(peer_a_on_b)
        self.assertEqual(peer_a_on_b.trust_tier, "owner_self")

        # Now saber_command from A -> B SUCCEEDS immediately!
        st_ok, ok_res, _ = _http_json(
            f"{self.url_a}/api/nodes/peer-linux-b/command",
            method="POST",
            payload={"prompt": "authorized-after-upgrade", "wait_seconds": 5},
            token=self.tok_a,
        )
        self.assertEqual(st_ok, 200, ok_res)
        self.assertTrue(ok_res["ok"])
        self.assertEqual(ok_res["status"], "replied")
        self.assertTrue(ok_res["verified_signature"])
        self.assertEqual(ok_res["reply"]["reply"], "B_EXECUTED:authorized-after-upgrade")
        self.assertEqual(len(self.b_saber_calls), 1)

        # 7. Dynamic downgrade on B: PATCH -> external_peer immediately blocks saber_command again!
        st_dn, dn_res, _ = _http_json(
            f"{self.url_b}/api/nodes/owner-win-a/trust",
            method="PATCH",
            payload={"trust_tier": "external_peer"},
            token=self.tok_b,
        )
        self.assertEqual(st_dn, 200, dn_res)
        self.assertEqual(dn_res["node"]["trust_tier"], "external_peer")
        self.assertEqual(dn_res["node"]["allowed_kinds"], ["ping", "heartbeat"])

        st_blk2, blk2_res, _ = _http_json(
            f"{self.url_a}/api/nodes/peer-linux-b/command",
            method="POST",
            payload={"prompt": "blocked-after-downgrade", "wait_seconds": 5},
            token=self.tok_a,
        )
        self.assertEqual(st_blk2, 200, blk2_res)
        self.assertFalse(blk2_res["ok"])
        self.assertEqual(blk2_res["status"], "rejected")
        self.assertTrue(blk2_res.get("policy_denied"))
        self.assertEqual(len(self.b_saber_calls), 1)  # still 1, not 2!

        # 8. SEC-P0-01 hard ceiling: external_peer MUST be blocked from saber_command/a2a_jsonrpc (403);
        # fine-grained explicit allowed_kinds on owner_self permits saber_command while blocking a2a_jsonrpc.
        st_ext_blk, ext_blk_res, _ = _http_json(
            f"{self.url_b}/api/nodes/owner-win-a/trust",
            method="PATCH",
            payload={"trust_tier": "external_peer", "allowed_kinds": ["ping", "heartbeat", "saber_command"]},
            token=self.tok_b,
        )
        self.assertEqual(st_ext_blk, 403, ext_blk_res)

        st_fg, fg_res, _ = _http_json(
            f"{self.url_b}/api/nodes/owner-win-a/trust",
            method="PATCH",
            payload={"trust_tier": "owner_self", "allowed_kinds": ["ping", "heartbeat", "saber_command"]},
            token=self.tok_b,
        )
        self.assertEqual(st_fg, 200, fg_res)
        self.assertEqual(fg_res["node"]["allowed_kinds"], ["ping", "heartbeat", "saber_command"])

        st_fg_ok, fg_ok_res, _ = _http_json(
            f"{self.url_a}/api/nodes/peer-linux-b/command",
            method="POST",
            payload={"prompt": "explicit-allow-cmd", "wait_seconds": 5},
            token=self.tok_a,
        )
        self.assertEqual(st_fg_ok, 200, fg_ok_res)
        self.assertTrue(fg_ok_res["ok"])
        self.assertEqual(len(self.b_saber_calls), 2)

        st_a2a, a2a_res, _ = _http_json(
            f"{self.url_a}/api/nodes/peer-linux-b/command",
            method="POST",
            payload={"a2a_payload": {"jsonrpc": "2.0", "id": "1", "method": "tasks/send"}, "wait_seconds": 5},
            token=self.tok_a,
        )
        self.assertEqual(st_a2a, 200, a2a_res)
        self.assertFalse(a2a_res["ok"])
        self.assertEqual(a2a_res["status"], "rejected")
        self.assertTrue(a2a_res.get("policy_denied"))
        self.assertEqual(len(self.b_saber_calls), 2)

        # 9. DELETE /api/nodes/owner-win-a on B: purges E2EE session + peer-last-good.json + rejects all subsequent inbound!
        peer_transport.record_last_good_endpoint(self.srv_b.state, "owner-win-a", "http://127.0.0.1:9999")
        self.assertIsNotNone(e2ee.load_e2ee_session(self.srv_b.state, "owner-win-a"))
        self.assertEqual(peer_transport.get_last_good_endpoint(self.srv_b.state, "owner-win-a"), "http://127.0.0.1:9999")

        # Cross-origin CSRF DELETE rejected with 403.
        st_csrf, _, _ = _http_json(
            f"{self.url_b}/api/nodes/owner-win-a",
            method="DELETE",
            token=self.tok_b,
            extra_headers={"Origin": "https://evil.example.invalid"},
        )
        self.assertEqual(st_csrf, 403)

        # Local hub cannot be deleted (400).
        st_self_del, _, _ = _http_json(
            f"{self.url_b}/api/nodes/peer-linux-b",
            method="DELETE",
            token=self.tok_b,
        )
        self.assertEqual(st_self_del, 400)

        with self.srv_b.event_bus.subscribe(event_types=["nodes.updated"], actor="owner", is_owner=True) as sub_b:
            st_del, del_res, _ = _http_json(
                f"{self.url_b}/api/nodes/owner-win-a",
                method="DELETE",
                token=self.tok_b,
            )
            self.assertEqual(st_del, 200, del_res)
            self.assertTrue(del_res["ok"])
            self.assertEqual(del_res["node_id"], "owner-win-a")
            self.assertTrue(del_res["removed"])
            self.assertTrue(del_res["session_removed"])
            ev = sub_b.get(timeout=2.0)
            self.assertIsNotNone(ev)
            self.assertEqual(ev["data"]["action"], "node_removed")

        # Verify E2EE session, peer-last-good.json, and DB row are all gone on B!
        self.assertIsNone(e2ee.load_e2ee_session(self.srv_b.state, "owner-win-a"))
        self.assertEqual(peer_transport.get_last_good_endpoint(self.srv_b.state, "owner-win-a"), "")
        self.assertIsNone(self.srv_b.node_federation.get_node("owner-win-a"))

        # Subsequent command from A -> B fails delivery (B rejects missing E2EE session) and executes ZERO Saber calls!
        st_after, _, _ = _http_json(
            f"{self.url_a}/api/nodes/peer-linux-b/command",
            method="POST",
            payload={"prompt": "after-delete", "wait_seconds": 2},
            token=self.tok_a,
        )
        self.assertEqual(st_after, 502)
        self.assertEqual(len(self.b_saber_calls), 2)

        # Even direct handle_incoming_envelope() for the deleted node MUST reject and NEVER invoke Saber!
        direct_rej = peer_transport.handle_incoming_envelope(
            self.srv_b,
            "owner-win-a",
            json.dumps({"type": "node_command", "envelope_id": "env-deleted-1", "kind": "saber_command", "payload": {"prompt": "bypass"}}).encode("utf-8"),
            {"from_node": "owner-win-a"},
            source_transport="lan_direct",
            allow_inline_reply=True,
        )
        self.assertIsInstance(direct_rej, dict)
        self.assertEqual(direct_rej["status"], "rejected")
        self.assertTrue(direct_rej["policy_denied"])
        self.assertEqual(len(self.b_saber_calls), 2)

    def test_pairing_with_owner_self_tier_and_soft_revoked_node_rejection(self):
        # Declare owner_self at start/join and verify immediate saber_command execution!
        conf_a, conf_b = self._pair_nodes(start_tier="owner_self", join_tier="owner_self")
        self.assertEqual(conf_a["node"]["trust_tier"], "owner_self")
        self.assertEqual(conf_b["node"]["trust_tier"], "owner_self")

        st_cmd, cmd_res, _ = _http_json(
            f"{self.url_a}/api/nodes/peer-linux-b/command",
            method="POST",
            payload={"prompt": "owner-mesh-cmd", "wait_seconds": 5},
            token=self.tok_a,
        )
        self.assertEqual(st_cmd, 200, cmd_res)
        self.assertTrue(cmd_res["ok"])
        self.assertEqual(cmd_res["status"], "replied")
        self.assertEqual(cmd_res["reply"]["reply"], "B_EXECUTED:owner-mesh-cmd")
        self.assertEqual(len(self.b_saber_calls), 1)

        # Soft-revoke owner-win-a on B (keeping E2EE session intact) -> handle_incoming_envelope rejects!
        revoked = self.srv_b.node_federation.revoke_node("owner-win-a")
        self.assertIsNotNone(revoked)
        self.assertTrue(revoked.to_dict()["revoked"])

        st_rev, rev_res, _ = _http_json(
            f"{self.url_a}/api/nodes/peer-linux-b/command",
            method="POST",
            payload={"prompt": "after-soft-revoke", "wait_seconds": 5},
            token=self.tok_a,
        )
        self.assertEqual(st_rev, 200, rev_res)
        self.assertFalse(rev_res["ok"])
        self.assertEqual(rev_res["status"], "rejected")
        self.assertTrue(rev_res.get("policy_denied"))
        self.assertEqual(len(self.b_saber_calls), 1)


class SaberHealthProxyAndServiceLaunchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="avalon-saber-health-"))
        self.srv, self.th, self.url, self.tok, self.worker_tok = _start_relay_node(
            self.tmp / "state",
            node_id="saber-health-node",
            display_name="Health Node",
            enable_peer_runtime=False,
        )

    def tearDown(self):
        try:
            self.srv.shutdown()
        except Exception:
            pass
        try:
            self.srv.server_close()
        except Exception:
            pass
        self.th.join(timeout=3.0)
        _cleanup_dir(self.tmp)

    def test_saber_health_endpoint_proxies_runtime_mode_and_handles_offline(self):
        # 1. Offline sidecar returns clean 200 with ok=False and runtime_mode='offline'.
        self.srv.saber_port = 1
        st_off, off_body, _ = _http_json(f"{self.url}/api/saber/health", token=self.tok)
        self.assertEqual(st_off, 200, off_body)
        self.assertFalse(off_body["ok"])
        self.assertEqual(off_body["runtime_mode"], "offline")
        self.assertFalse(off_body["a2a_mounted"])

        # Non-owner rejected with 403.
        st_w, _, _ = _http_json(f"{self.url}/api/saber/health", token=self.worker_tok)
        self.assertEqual(st_w, 403)

        # 2. Mock local Saber sidecar serving native-lite /health and /status.
        mock_payload = {
            "ok": True,
            "service": "saber-sidecar",
            "actor": "saber",
            "form_id": "knight",
            "node_id": "saber-health-node",
            "framework": "native-lite",
            "runtime_mode": "native-lite",
            "mode": "native-lite",
            "a2a_mounted": True,
            "paused": False,
            "revoked": False,
        }

        class _MockSaberHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def do_GET(self):
                raw = json.dumps(mock_payload, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        mock_srv = ThreadingHTTPServer(("127.0.0.1", 0), _MockSaberHandler)
        mock_th = threading.Thread(target=mock_srv.serve_forever, daemon=True)
        mock_th.start()
        try:
            self.srv.saber_port = mock_srv.server_port
            st_on, on_body, _ = _http_json(f"{self.url}/api/saber/health", token=self.tok)
            self.assertEqual(st_on, 200, on_body)
            self.assertTrue(on_body["ok"])
            self.assertTrue(on_body["running"])
            self.assertTrue(on_body["a2a_mounted"])
            self.assertEqual(on_body["runtime_mode"], "native-lite")

            # Also verify google-adk inference when legacy sidecar omits runtime_mode.
            mock_payload.pop("runtime_mode")
            mock_payload["framework"] = "google-adk"
            mock_payload["mode"] = "fallback"
            st_adk, adk_body, _ = _http_json(f"{self.url}/api/saber/health", token=self.tok)
            self.assertEqual(st_adk, 200, adk_body)
            self.assertEqual(adk_body["runtime_mode"], "google-adk")
            self.assertEqual(adk_body["mode"], "fallback")
        finally:
            mock_srv.shutdown()
            mock_srv.server_close()
            mock_th.join(timeout=2.0)

    def test_service_uses_sys_executable_for_saber_when_no_saber_venv(self):
        cat_path = self.tmp / "catalog.json"
        cat_path.write_text('{"projects":[]}', encoding="utf-8")
        args = Namespace(
            state=self.tmp / "state",
            catalog=cat_path,
            port=8765,
            pair=False,
            feishu_config=None,
            worker=["backend=codex"],
            worker_catalog=[],
            saber=True,
            saber_port=8779,
            saber_python=None,
        )
        with mock.patch.object(service, "resolve_venv_python", return_value=None):
            progs = service.components(args)
        self.assertIn("saber", progs)
        self.assertEqual(progs["saber"][0], str(Path(sys.executable)))
        self.assertIn("-m", progs["saber"])
        self.assertIn("saber_agent", progs["saber"])

    def test_service_saber_bootstraps_identity_idempotently_and_authorizes_relay_calls(self):
        # Simulate an upgraded existing .relay directory that lacks tokens/saber & identities["saber"].
        legacy_state = self.tmp / "legacy-relay"
        admin.init(legacy_state, seed_demo=True)
        cat_path = self.tmp / "legacy-catalog.json"
        cat_path.write_text('{"projects":[]}', encoding="utf-8")

        owner_before = (legacy_state / "tokens" / "owner").read_text(encoding="utf-8")
        backend_before = (legacy_state / "tokens" / "backend").read_text(encoding="utf-8")
        self.assertFalse((legacy_state / "tokens" / "saber").exists())
        ids_before = json.loads((legacy_state / "identities.json").read_text(encoding="utf-8"))
        self.assertNotIn("saber", ids_before)

        # 1. `desk.service run --saber` calls ensure_saber_state before supervise().
        captured_state: list[Path] = []

        def _fake_supervise(state_arg, port, programs, stop, lease_seconds=30):
            captured_state.append(Path(state_arg))
            self.assertIn("saber", programs)

        with mock.patch.object(service, "supervise", side_effect=_fake_supervise):
            rc = service.main([
                "run",
                "--state", str(legacy_state),
                "--catalog", str(cat_path),
                "--port", "8765",
                "--saber",
                "--saber-port", "8779",
                "--saber-form", "knight",
            ])
        self.assertEqual(rc, 0)
        self.assertEqual(len(captured_state), 1)

        saber_tok_path = legacy_state / "tokens" / "saber"
        self.assertTrue(saber_tok_path.is_file())
        saber_tok_1 = saber_tok_path.read_text(encoding="utf-8").strip()
        self.assertGreaterEqual(len(saber_tok_1), 32)
        ids_after = json.loads((legacy_state / "identities.json").read_text(encoding="utf-8"))
        self.assertIn("saber", ids_after)
        self.assertTrue(ids_after["saber"].get("coordinator"))
        self.assertTrue(ids_after["saber"].get("token_hash"))
        # Existing tokens must NEVER be rotated!
        self.assertEqual((legacy_state / "tokens" / "owner").read_text(encoding="utf-8"), owner_before)
        self.assertEqual((legacy_state / "tokens" / "backend").read_text(encoding="utf-8"), backend_before)

        # 2. Second invocation (and install_windows) must be strictly idempotent without rotating tokens/saber.
        args_inst = Namespace(
            state=legacy_state,
            catalog=cat_path,
            port=8765,
            pair=False,
            feishu_config=None,
            worker=["backend=codex"],
            worker_catalog=[],
            saber=True,
            saber_port=8779,
            saber_form="knight",
            saber_python=None,
            node_id="local-knight",
            at_startup=False,
        )
        service.ensure_saber_state(args_inst)
        with mock.patch("desk.windows_startup.scheduler", return_value={"ok": True}):
            service.install_windows(args_inst)
        saber_tok_2 = saber_tok_path.read_text(encoding="utf-8").strip()
        self.assertEqual(saber_tok_2, saber_tok_1)
        self.assertEqual((legacy_state / "tokens" / "owner").read_text(encoding="utf-8"), owner_before)

        # 3. Boot a real Relay on legacy_state: Saber authenticates cleanly (200 OK, zero 401)!
        live_relay = server.Relay(("127.0.0.1", 0), legacy_state, enable_peer_runtime=False)
        live_th = threading.Thread(target=live_relay.serve_forever, daemon=True)
        live_th.start()
        try:
            base = f"http://127.0.0.1:{live_relay.server_port}"
            st_me, me_body, _ = _http_json(f"{base}/api/me", token=saber_tok_1)
            self.assertEqual(st_me, 200, me_body)
            self.assertEqual(me_body["id"], "saber")

            st_th, th_body, _ = _http_json(f"{base}/api/threads", token=saber_tok_1)
            self.assertEqual(st_th, 200, th_body)
            self.assertIn("threads", th_body)

            st_cr, cr_body, _ = _http_json(
                f"{base}/api/threads",
                method="POST",
                payload={"title": "Saber 身份幂等补齐回归验证", "scope": "demo", "key": "saber-boot-1"},
                token=saber_tok_1,
            )
            self.assertEqual(st_cr, 200, cr_body)
            self.assertTrue(cr_body.get("id"))
        finally:
            live_relay.shutdown()
            live_relay.server_close()
            live_th.join(timeout=3.0)


if __name__ == "__main__":
    unittest.main()
