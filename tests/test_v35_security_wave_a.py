"""Red-team regression test suite for Avalon v3.5 Wave A (SEC-P0-01 ~ SEC-P0-09)."""
from __future__ import annotations

from contextlib import closing
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import ssl
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from desk import (
    admin,
    binding_proof,
    e2ee,
    edge_client,
    edge_relay,
    email_bridge,
    node_federation,
    peer_transport,
    roundtable_orchestrator,
    server as relay_server,
)
from desk.store import Fault, Store
from probes import publication_check


def _cleanup_dir(path: Path) -> None:
    for _ in range(10):
        try:
            for child in sorted(path.rglob("*"), reverse=True):
                if child.is_file() or child.is_symlink():
                    try:
                        os.chmod(child, 0o600)
                    except OSError:
                        pass
            shutil.rmtree(path)
            return
        except OSError:
            time.sleep(0.06)
    shutil.rmtree(path, ignore_errors=True)


def _make_dummy_relay(state: Path, *, node_id: str = "hub-local") -> tuple[relay_server.Relay, list[dict]]:
    admin.init(state, seed_demo=True)
    srv = relay_server.Relay(("127.0.0.1", 0), state, enable_peer_runtime=False)
    srv.node_id = node_id
    srv.node_name = "Local Hub"
    srv.saber_form = "knight"
    saber_calls: list[dict] = []

    def _fake_saber(payload: dict) -> dict:
        saber_calls.append(dict(payload))
        return {"reply": f"EXECUTED:{payload.get('prompt', '')}"}

    srv.local_saber_command_handler = _fake_saber
    return srv, saber_calls


def _make_git_repo(root: Path, name: str = "demo-repo") -> Path:
    repo = root / name
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "--quiet"], cwd=repo, check=True, capture_output=True)
    (repo / "README.md").write_text("# demo\n", encoding="utf-8")
    return repo


# ---------------------------------------------------------------------------
# SEC-P0-01: Dual-Layer Trust Tier Ceiling, Empty allowed_kinds & Dispatch
# ---------------------------------------------------------------------------

class SecP001TrustTierAndDispatchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="v35-sec01-"))
        self.srv, self.saber_calls = _make_dummy_relay(self.tmp / "state")
        self.fed = self.srv.node_federation
        self.peer_priv = e2ee.load_or_create_identity_key(self.tmp / "peer-state", create=True)
        self.peer_pub = e2ee.identity_public_hex(self.peer_priv)
        self.fed.upsert_node(
            node_id="ext-peer-1",
            form_id="traveler",
            display_name="External Peer 1",
            peer_ed25519_pub=self.peer_pub,
            trust_tier="external_peer",
            allowed_kinds=["ping", "heartbeat", "roundtable", "handoff"],
        )

    def tearDown(self):
        try:
            self.srv.server_close()
        except Exception:
            pass
        _cleanup_dir(self.tmp)

    def test_external_peer_node_command_blocks_non_command_and_unknown_kinds(self):
        for bad_kind in ("roundtable", "handoff", "heartbeat", "saber_command", "a2a_jsonrpc", "evil_unknown"):
            res = peer_transport.handle_incoming_envelope(
                self.srv,
                "ext-peer-1",
                json.dumps({
                    "type": "node_command",
                    "envelope_id": f"env-{bad_kind}",
                    "kind": bad_kind,
                    "payload": {"prompt": "attempt-rce"},
                }).encode("utf-8"),
                {"from_node": "ext-peer-1"},
                source_transport="lan_direct",
                allow_inline_reply=True,
            )
            self.assertIsInstance(res, dict, f"kind={bad_kind} should return signed rejection")
            self.assertEqual(res["status"], "rejected", f"kind={bad_kind} must be rejected")
            self.assertTrue(res.get("policy_denied"), f"kind={bad_kind} must flag policy_denied")
        self.assertEqual(len(self.saber_calls), 0, "Local Saber must NEVER be invoked")

        # ping still works for external_peer when allowed
        ping_res = peer_transport.handle_incoming_envelope(
            self.srv,
            "ext-peer-1",
            json.dumps({
                "type": "node_command",
                "envelope_id": "env-ping-ok",
                "kind": "ping",
                "payload": {"prompt": "hi"},
            }).encode("utf-8"),
            {"from_node": "ext-peer-1"},
            source_transport="lan_direct",
            allow_inline_reply=True,
        )
        self.assertIsInstance(ping_res, dict)
        self.assertEqual(ping_res["status"], "replied")
        self.assertTrue(ping_res["reply"]["pong"])

    def test_empty_allowed_kinds_means_zero_allowed_never_default_fallback(self):
        updated = self.fed.update_node_trust("ext-peer-1", allowed_kinds=[])
        self.assertIsNotNone(updated)
        assert updated is not None
        self.assertEqual(updated.allowed_kinds, [])
        reloaded = self.fed.get_node("ext-peer-1")
        assert reloaded is not None
        self.assertEqual(reloaded.allowed_kinds, [])
        self.assertFalse(node_federation.is_kind_allowed_for_node(reloaded, "ping"))
        self.assertFalse(node_federation.is_kind_allowed_for_node(reloaded, "heartbeat"))

        # Even ping and heartbeat_ack are blocked when allowed_kinds=[]
        ping_res = peer_transport.handle_incoming_envelope(
            self.srv,
            "ext-peer-1",
            json.dumps({"type": "node_command", "envelope_id": "env-empty-ping", "kind": "ping", "payload": {}}).encode("utf-8"),
            {"from_node": "ext-peer-1"},
            source_transport="lan_direct",
            allow_inline_reply=True,
        )
        self.assertEqual(ping_res["status"], "rejected")
        self.assertTrue(ping_res["policy_denied"])

        hb_ack_res = peer_transport.handle_incoming_envelope(
            self.srv,
            "ext-peer-1",
            json.dumps({"type": "heartbeat_ack", "node_id": "ext-peer-1"}).encode("utf-8"),
            {"from_node": "ext-peer-1"},
            source_transport="lan_direct",
            allow_inline_reply=True,
        )
        self.assertIsNone(hb_ack_res)
        audits = self.fed.list_policy_audit(node_id="ext-peer-1")
        self.assertTrue(any(a["msg_type"] == "heartbeat_ack" and a["decision"] == "rejected" for a in audits))

    def test_external_peer_hard_ceiling_and_saber_revoked_and_probe_healthz(self):
        for forbidden in ("saber_command", "a2a_jsonrpc"):
            with self.assertRaises(Fault) as err:
                node_federation.normalize_allowed_kinds([forbidden], trust_tier="external_peer")
            self.assertEqual(err.exception.status, 403)
        # Defense-in-depth even if DB row was tampered directly
        self.assertEqual(
            node_federation.effective_allowed_kinds("external_peer", ["ping", "saber_command", "a2a_jsonrpc"]),
            ["ping"],
        )

        # Upgrade to owner_self, then revoke local Saber -> remote & local commands must both be blocked!
        self.fed.update_node_trust("ext-peer-1", trust_tier="owner_self")
        self.srv.is_saber_revoked = lambda: True  # type: ignore[assignment]
        rev_res = peer_transport.handle_incoming_envelope(
            self.srv,
            "ext-peer-1",
            json.dumps({
                "type": "node_command",
                "envelope_id": "env-revoked-saber",
                "kind": "saber_command",
                "payload": {"prompt": "should-fail"},
            }).encode("utf-8"),
            {"from_node": "ext-peer-1"},
            source_transport="lan_direct",
            allow_inline_reply=True,
        )
        self.assertEqual(rev_res["status"], "rejected")
        self.assertTrue(rev_res["policy_denied"])
        self.assertEqual(len(self.saber_calls), 0)

        with self.assertRaises(Fault) as loc_err:
            node_federation.handle_owner_nodes_request(
                self.srv,
                "owner",
                "POST",
                f"/api/nodes/{self.srv.node_id}/command",
                {"prompt": "local-revoked"},
                local_saber_caller=self.srv.local_saber_command_handler,
            )
        self.assertEqual(loc_err.exception.status, 403)

        # probe_peer_healthz must work cleanly without NameError!
        local_priv = e2ee.load_or_create_identity_key(self.tmp / "state", create=True)
        local_pub = e2ee.identity_public_hex(local_priv)
        peer_srv = peer_transport.PeerEndpointServer(
            ("127.0.0.1", 0),
            state_dir=self.tmp / "state",
            local_identity_fn=lambda: {"node_id": "hub-local", "ed25519_pub": local_pub},
        )
        th = threading.Thread(target=peer_srv.serve_forever, daemon=True)
        th.start()
        try:
            health = peer_transport.probe_peer_healthz(
                f"http://127.0.0.1:{peer_srv.server_port}",
                allow_loopback=True,
            )
            self.assertTrue(health["ok"])
            self.assertEqual(health["node_id"], "hub-local")
        finally:
            peer_srv.shutdown()
            peer_srv.server_close()
            th.join(timeout=3.0)


# ---------------------------------------------------------------------------
# SEC-P0-02: Anti-Enumeration Uniform Responses & Rate Limiting
# ---------------------------------------------------------------------------

class SecP002PairingAntiEnumerationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="v35-sec02-"))

    def tearDown(self):
        _cleanup_dir(self.tmp)

    def test_peer_pair_status_missing_vs_non_member_indistinguishable(self):
        host_priv = e2ee.load_or_create_identity_key(self.tmp / "host", create=True)
        host_pub = e2ee.identity_public_hex(host_priv)
        att_priv = e2ee.load_or_create_identity_key(self.tmp / "att", create=True)

        srv = peer_transport.PeerEndpointServer(
            ("127.0.0.1", 0),
            state_dir=self.tmp / "host",
            local_identity_fn=lambda: {"node_id": "host-a", "ed25519_pub": host_pub},
        )
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            code = "482913"
            exp = int(time.time()) + 300
            _, offer = e2ee.create_signed_key_offer(host_priv, node_id="host-a", room_code=code, expires_at=exp)
            srv.rooms.create_room(
                code=code,
                code_format="6digit",
                creator_node_id="host-a",
                creator_ed25519_pub=host_pub,
                creator_x25519_pub=offer["x25519_pub"],
                offer_signature=offer["signature"],
                offer_expires_at=exp,
                expires_epoch=float(exp),
            )
            base = f"http://127.0.0.1:{srv.server_port}"
            with self.assertRaises(peer_transport.PeerHTTPError) as miss_err:
                peer_transport.peer_signed_post(
                    base, "/peer/pair/status", {"code": "111111"}, node_id="att-node", ed25519_priv=att_priv, allow_loopback=True
                )
            with self.assertRaises(peer_transport.PeerHTTPError) as active_err:
                peer_transport.peer_signed_post(
                    base, "/peer/pair/status", {"code": code}, node_id="att-node", ed25519_priv=att_priv, allow_loopback=True
                )
            self.assertEqual(miss_err.exception.status, 403)
            self.assertEqual(active_err.exception.status, 403)
            self.assertEqual(miss_err.exception.payload, active_err.exception.payload)
        finally:
            srv.shutdown()
            srv.server_close()
            th.join(timeout=3.0)

    def test_rendezvous_pair_status_and_confirm_uniform_anti_enumeration(self):
        hub = edge_relay.EdgeHub(state_dir=self.tmp / "rv", pair_rate_limit_max=4)
        srv = edge_relay.create_edge_server("127.0.0.1", 0, hub=hub)
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            base = f"http://127.0.0.1:{srv.server_port}"
            cli_a = edge_client.RendezvousClient(rendezvous_url=base, node_id="node-a", state_dir=self.tmp / "a")
            cli_c = edge_client.RendezvousClient(rendezvous_url=base, node_id="node-c", state_dir=self.tmp / "c")
            _, created = cli_a.pair_create(code_format="6digit")
            active_code = created["code"]
            missing_code = "000000" if active_code != "000000" else "999999"

            # Status on missing vs active room -> identical 403 + payload
            with self.assertRaises(edge_client.RendezvousHTTPError) as s_miss:
                cli_c.pair_status(missing_code)
            with self.assertRaises(edge_client.RendezvousHTTPError) as s_act:
                cli_c.pair_status(active_code)
            self.assertEqual(s_miss.exception.status, 403)
            self.assertEqual(s_act.exception.status, 403)
            self.assertEqual(s_miss.exception.payload, s_act.exception.payload)

            # Confirm on missing vs active room -> identical 403 + payload
            with self.assertRaises(edge_client.RendezvousHTTPError) as c_miss:
                cli_c.pair_confirm(missing_code)
            with self.assertRaises(edge_client.RendezvousHTTPError) as c_act:
                cli_c.pair_confirm(active_code)
            self.assertEqual(c_miss.exception.status, 403)
            self.assertEqual(c_act.exception.status, 403)
            self.assertEqual(c_miss.exception.payload, c_act.exception.payload)

            # Next probe from attacker hits 429, while legitimate creator still queries 200!
            with self.assertRaises(edge_client.RendezvousHTTPError) as rate_err:
                cli_c.pair_status(active_code)
            self.assertEqual(rate_err.exception.status, 429)
            self.assertEqual(cli_a.pair_status(active_code)["status"], "waiting_peer")
        finally:
            srv.shutdown()
            srv.server_close()
            th.join(timeout=3.0)


# ---------------------------------------------------------------------------
# SEC-P0-03: SSRF Prevention & direct_only Enforcement
# ---------------------------------------------------------------------------

class SecP003SsrfAndDirectOnlyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="v35-sec03-"))

    def tearDown(self):
        _cleanup_dir(self.tmp)

    def test_probe_endpoint_and_sanitizers_block_host_url_mismatch_and_metadata(self):
        with patch("urllib.request.OpenerDirector.open") as mock_open, patch("socket.create_connection") as mock_sock:
            for bad_ep in (
                {"host": "192.168.1.5", "port": 8768, "url": "http://169.254.169.254/latest/meta-data/"},
                {"host": "192.168.1.5", "port": 8768, "url": "http://127.0.0.1:8765/api/me"},
                {"host": "192.168.1.5", "port": 8768, "url": "http://8.8.8.8:8768"},
                {"host": "169.254.169.254", "port": 80, "url": "http://169.254.169.254:80"},
                {"host": "192.168.1.5", "port": 8768, "url": "http://192.168.1.5:8768/evil?x=1"},
            ):
                self.assertFalse(
                    node_federation.default_probe_endpoint(bad_ep, 0.5, allow_loopback=True),
                    f"Must reject SSRF endpoint {bad_ep}",
                )
            self.assertEqual(mock_open.call_count, 0)
            self.assertEqual(mock_sock.call_count, 0)

        sanitized = peer_transport._sanitize_endpoints_list([
            {"kind": "lan", "host": "192.168.1.5", "port": 8768, "url": "http://169.254.169.254:80"},
            {"kind": "lan", "host": "169.254.169.254", "port": 80, "url": "http://169.254.169.254:80"},
            {"kind": "lan", "host": "192.168.1.5", "port": 8768, "url": "http://192.168.1.5:8768/path"},
            {"kind": "lan", "host": "192.168.1.5", "port": 8768, "url": "http://192.168.1.5:8768"},
        ])
        self.assertEqual(len(sanitized), 1)
        self.assertEqual(sanitized[0]["url"], "http://192.168.1.5:8768")

        with self.assertRaises(ValueError):
            edge_relay._sanitize_endpoints(
                [{"kind": "lan", "host": "192.168.1.5", "port": 8768, "url": "http://169.254.169.254:80"}],
                strict=True,
            )

        # strict=True must reject null/empty/bool/NaN/inf/out-of-range ports with ValueError;
        # strict=False falls back invalid port on host-only LAN entry to 8767.
        for bad_port in (None, "", True, False, float("inf"), float("nan"), 0, 65536):
            with self.assertRaises(ValueError, msg=f"strict=True must reject port={bad_port!r}"):
                edge_relay._sanitize_endpoints(
                    [{"kind": "lan", "host": "192.168.1.10", "port": bad_port}],
                    strict=True,
                )
        fallback_eps = edge_relay._sanitize_endpoints(
            [{"kind": "lan", "host": "192.168.1.10", "port": float("inf")}],
            strict=False,
        )
        self.assertEqual(len(fallback_eps), 1)
        self.assertEqual(fallback_eps[0]["port"], 8767)
        self.assertEqual(fallback_eps[0]["url"], "https://192.168.1.10:8767")

        # Spoofed kind="lan" on public/metadata IP must never be probed by select_best_transport
        probed = []
        choice = node_federation.select_best_transport(
            [
                {"kind": "lan", "host": "169.254.169.254", "url": "http://169.254.169.254:80"},
                {"kind": "lan", "host": "8.8.8.8", "url": "http://8.8.8.8:8768"},
            ],
            probe_fn=lambda ep, to: probed.append(ep) or True,
        )
        self.assertEqual(probed, [])
        self.assertEqual(choice["active_transport"], "")

    def test_validate_rendezvous_url_and_pair_key_reject_metadata_and_public_http(self):
        for bad_rv in (
            "http://169.254.169.254/latest",
            "https://169.254.169.254:443",
            "http://relay.example.invalid:8790",
            "http://127.0.0.1:8765",
            "http://127.0.0.1:8779",
            "http://0.0.0.0:8790",
        ):
            with self.assertRaises(ValueError, msg=f"Should reject {bad_rv}"):
                edge_client.validate_rendezvous_url(bad_rv)

        # Owner-explicit loopback self-hosted Rendezvous URL on non-sensitive port is permitted on
        # default Relay(("127.0.0.1", 0)) without allow_loopback_peers=True, while sensitive ports &
        # metadata remain rejected (400).
        rv_hub = edge_relay.EdgeHub(state_dir=self.tmp / "self-rv")
        rv_srv = edge_relay.create_edge_server("127.0.0.1", 0, hub=rv_hub)
        rv_th = threading.Thread(target=rv_srv.serve_forever, daemon=True)
        rv_th.start()
        srv_default, _ = _make_dummy_relay(self.tmp / "default-relay", node_id="node-default-rv")
        try:
            rv_url = f"http://127.0.0.1:{rv_srv.server_port}"
            started = node_federation.handle_pair_rendezvous_request(
                srv_default,
                "owner",
                "POST",
                "/api/nodes/pair/start",
                {"rendezvous_url": rv_url, "relay_only": True},
            )
            self.assertTrue(started["ok"])
            self.assertEqual(started["rendezvous_url"], rv_url)
            for forbidden_rv in ("http://127.0.0.1:8765", "http://127.0.0.1:8779", "http://169.254.169.254"):
                with self.assertRaises(Fault) as ferr:
                    node_federation.handle_pair_rendezvous_request(
                        srv_default,
                        "owner",
                        "POST",
                        "/api/nodes/pair/start",
                        {"rendezvous_url": forbidden_rv, "relay_only": True},
                    )
                self.assertEqual(ferr.exception.status, 400)
        finally:
            srv_default.server_close()
            rv_srv.shutdown()
            rv_srv.server_close()
            rv_th.join(timeout=3.0)

        # Forged avalon-pair:// key with metadata rv must be rejected by decode_pair_key
        priv = e2ee.load_or_create_identity_key(self.tmp / "k", create=True)
        pub = e2ee.identity_public_hex(priv)
        forged_payload = {
            "v": 1,
            "code": "123456",
            "node_id": "node-x",
            "display_name": "X",
            "ed25519_pub": pub,
            "eps": [{"kind": "lan", "host": "192.168.1.9", "port": 8768, "url": "http://169.254.169.254:80"}],
            "rv": "https://169.254.169.254",
            "exp": int(time.time()) + 300,
        }
        raw = json.dumps(forged_payload, separators=(",", ":")).encode("utf-8")
        forged_key = node_federation.PAIR_KEY_PREFIX + node_federation._b64url_encode_nopad(raw)
        with self.assertRaises(Fault) as err:
            node_federation.decode_pair_key(forged_key)
        self.assertIn(err.exception.status, {400, 403})

    def test_direct_only_blocks_tier3_fallback_and_pair_join_key_rv(self):
        srv, _ = _make_dummy_relay(self.tmp / "direct-node", node_id="node-direct")
        try:
            edge_client.write_edge_config(
                srv.state,
                relay_profile="direct_only",
                rendezvous_url="",
                enabled=False,
            )
            priv_a = e2ee.load_or_create_identity_key(srv.state, create=True)
            priv_b = e2ee.load_or_create_identity_key(self.tmp / "peer-b", create=True)
            pub_a = e2ee.identity_public_hex(priv_a)
            pub_b = e2ee.identity_public_hex(priv_b)
            # Save E2EE session + peer with unreachable LAN + an embedded rendezvous_url
            srv.node_federation.upsert_node(
                node_id="peer-b",
                form_id="traveler",
                display_name="Peer B",
                peer_ed25519_pub=pub_b,
                candidate_endpoints=[{"kind": "lan", "host": "127.0.0.1", "port": 1, "url": "http://127.0.0.1:1"}],
                rendezvous_url="https://relay.example.invalid",
            )
            sess = e2ee.E2EESession("node-direct", "peer-b", pub_a, pub_b, b"\x01" * 32, b"\x02" * 32, "111-222 · AAAA-BBBB", "123456")
            e2ee.save_e2ee_session(srv.state, sess)
            transport = peer_transport.NodeTransport(srv, lan_timeout=0.1, tailscale_timeout=0.1)
            with patch("desk.edge_client.RendezvousClient.relay_send") as mock_rv:
                with self.assertRaises(Fault) as err:
                    transport.send_envelope("peer-b", {"type": "heartbeat"})
                self.assertEqual(err.exception.status, 502)
                self.assertEqual(mock_rv.call_count, 0, "direct_only must NEVER call Tier 3 relay_send")

            # Also pair/join with avalon-pair:// key embedding rv must raise 403 in direct_only mode
            pair_key = node_federation.encode_pair_key(
                code="654321",
                node_id="peer-b",
                display_name="Peer B",
                ed25519_pub=pub_b,
                eps=[{"kind": "lan", "host": "127.0.0.1", "port": 1, "url": "http://127.0.0.1:1"}],
                rv="https://relay.example.invalid",
                exp=int(time.time()) + 300,
            )
            srv.allow_loopback_peers = True
            with self.assertRaises(Fault) as join_err:
                node_federation.handle_pair_rendezvous_request(
                    srv, "owner", "POST", "/api/nodes/pair/join", {"input": pair_key}
                )
            self.assertEqual(join_err.exception.status, 403)
        finally:
            srv.server_close()


# ---------------------------------------------------------------------------
# SEC-P0-04: Hub-Spoke Hijack Protection & Pure-Cryptography Signatures
# ---------------------------------------------------------------------------

class SecP004HubSpokeHijackAndSignatureTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="v35-sec04-"))
        self.fed = node_federation.NodeFederationStore(self.tmp / "central.sqlite", state_dir=self.tmp)

    def tearDown(self):
        _cleanup_dir(self.tmp)

    def test_pair_sync_cannot_hijack_e2ee_owner_self_or_revoked_or_flood_ids(self):
        peer_priv = e2ee.load_or_create_identity_key(self.tmp / "e2ee-peer", create=True)
        peer_pub = e2ee.identity_public_hex(peer_priv)
        self.fed.upsert_node(
            node_id="owner-e2ee-pc",
            form_id="knight",
            display_name="Owner E2EE PC",
            peer_ed25519_pub=peer_pub,
            paired_actor="",
            trust_tier="owner_self",
        )
        # Low-privilege paired device attempting to hijack empty paired_actor E2EE node -> 403!
        with self.assertRaises(Fault) as hijack:
            node_federation.handle_pair_node_request(
                self.fed,
                {"actor": "guest-worker"},
                "POST",
                "/api/pair/nodes/sync",
                {"node_id": "owner-e2ee-pc", "form_id": "traveler"},
            )
        self.assertEqual(hijack.exception.status, 403)

        # Register normal Hub-Spoke node -> single paired_actor cannot flood multiple node_ids!
        ok_res = node_federation.handle_pair_node_request(
            self.fed,
            {"actor": "spoke-dev-1"},
            "POST",
            "/api/pair/nodes/sync",
            {"node_id": "spoke-node-1", "form_id": "traveler"},
        )
        self.assertTrue(ok_res["ok"])
        with self.assertRaises(Fault) as flood:
            node_federation.handle_pair_node_request(
                self.fed,
                {"actor": "spoke-dev-1"},
                "POST",
                "/api/pair/nodes/sync",
                {"node_id": "spoke-node-2", "form_id": "traveler"},
            )
        self.assertEqual(flood.exception.status, 403)

        # Revoked node cannot sync -> 403!
        self.fed.revoke_node("spoke-node-1")
        with self.assertRaises(Fault) as rev:
            node_federation.handle_pair_node_request(
                self.fed,
                {"actor": "spoke-dev-1"},
                "POST",
                "/api/pair/nodes/sync",
                {"node_id": "spoke-node-1", "form_id": "traveler"},
            )
        self.assertEqual(rev.exception.status, 403)

    def test_a2a_reply_requires_ed25519_signature_without_pynacl_and_no_e2ee_downgrade(self):
        # Register spoke-node-a via pair sync
        node_federation.handle_pair_node_request(
            self.fed,
            {"actor": "spoke-actor-a"},
            "POST",
            "/api/pair/nodes/sync",
            {"node_id": "spoke-node-a", "form_id": "traveler"},
        )
        env = self.fed.enqueue_envelope(
            target_node_id="spoke-node-a",
            sender_actor="owner",
            kind="saber_command",
            payload={"prompt": "check"},
        )

        # Unsigned reply via /api/pair/nodes/a2a-reply -> 400!
        with self.assertRaises(Fault) as nosig:
            node_federation.handle_pair_node_request(
                self.fed,
                {"actor": "spoke-actor-a"},
                "POST",
                "/api/pair/nodes/a2a-reply",
                {"envelope_id": env["envelope_id"], "node_id": "spoke-node-a", "status": "replied", "reply": {"ok": True}},
            )
        self.assertEqual(nosig.exception.status, 400)

        # Pure cryptography signing works even when PyNaCl (`binding_proof.crypto_core_ed25519_is_valid_point`) is absent!
        with patch.object(binding_proof, "crypto_core_ed25519_is_valid_point", None):
            sig = node_federation.sign_node_reply(
                self.tmp / "spoke-a-state",
                env["envelope_id"],
                "spoke-node-a",
                "replied",
                {"ok": True},
            )
            self.assertTrue(sig["public_key"])
            self.assertTrue(sig["signature"])
            self.assertTrue(
                node_federation.verify_node_reply_signature(
                    sig["public_key"], sig["signature"], env["envelope_id"], "spoke-node-a", "replied", {"ok": True}
                )
            )
            acked = node_federation.handle_pair_node_request(
                self.fed,
                {"actor": "spoke-actor-a"},
                "POST",
                "/api/pair/nodes/a2a-reply",
                {
                    "envelope_id": env["envelope_id"],
                    "node_id": "spoke-node-a",
                    "status": "replied",
                    "reply": {"ok": True},
                    "device_public_key": sig["public_key"],
                    "device_signature": sig["signature"],
                },
            )
            self.assertTrue(acked["ok"])
            self.assertTrue(acked["receipt"]["device_signature_verified"])

        # E2EE node missing local E2EE session MUST fail closed (503) instead of downgrading to plaintext hub-proxy
        srv, _ = _make_dummy_relay(self.tmp / "hub-srv")
        try:
            p_priv = e2ee.load_or_create_identity_key(self.tmp / "p-key", create=True)
            srv.node_federation.upsert_node(
                node_id="e2ee-missing-sess",
                form_id="traveler",
                display_name="E2EE Peer",
                peer_ed25519_pub=e2ee.identity_public_hex(p_priv),
                trust_tier="owner_self",
            )
            with self.assertRaises(Fault) as down_err:
                node_federation.handle_owner_nodes_request(
                    srv,
                    "owner",
                    "POST",
                    "/api/nodes/e2ee-missing-sess/command",
                    {"prompt": "hi", "wait_seconds": 1},
                )
            self.assertEqual(down_err.exception.status, 503)
        finally:
            srv.server_close()


# ---------------------------------------------------------------------------
# SEC-P0-05: Local Saber :8779 Bearer Token Coordination
# ---------------------------------------------------------------------------

class SecP005LocalSaberBearerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="v35-sec05-"))
        self.captured_auth: list[str] = []
        captured = self.captured_auth

        class _MockSaber(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def do_POST(self):
                captured.append(str(self.headers.get("Authorization") or ""))
                length = int(self.headers.get("Content-Length", "0"))
                _ = self.rfile.read(length)
                raw = json.dumps({"ok": True, "reply": "saber-ok"}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.mock_saber = ThreadingHTTPServer(("127.0.0.1", 0), _MockSaber)
        self.th = threading.Thread(target=self.mock_saber.serve_forever, daemon=True)
        self.th.start()

    def tearDown(self):
        self.mock_saber.shutdown()
        self.mock_saber.server_close()
        self.th.join(timeout=3.0)
        _cleanup_dir(self.tmp)

    def test_peer_transport_and_spoke_client_send_saber_and_owner_fallback_bearer(self):
        state = self.tmp / "state"
        tok_dir = state / "tokens"
        tok_dir.mkdir(parents=True)
        (tok_dir / "saber").write_text("test-saber-bearer-111\n", encoding="utf-8")
        (tok_dir / "owner").write_text("test-owner-bearer-222\n", encoding="utf-8")

        port = self.mock_saber.server_port
        # 1) Both prefer tokens/saber
        peer_transport._call_local_saber_http(state, port, "/command", {"prompt": "a"})
        spoke = node_federation.SpokeFederationClient(
            hub_url="https://127.0.0.1:8767",
            node_id="spoke-tok",
            state_dir=state,
            local_saber_url=f"http://127.0.0.1:{port}",
        )
        st, _ = spoke._execute_local_saber({"kind": "saber_command", "payload": {"prompt": "b"}})
        self.assertEqual(st, "replied")
        self.assertEqual(self.captured_auth, ["Bearer test-saber-bearer-111", "Bearer test-saber-bearer-111"])

        # 2) Fallback to tokens/owner when tokens/saber absent
        (tok_dir / "saber").unlink()
        self.captured_auth.clear()
        peer_transport._call_local_saber_http(state, port, "/command", {"prompt": "c"})
        st2, _ = spoke._execute_local_saber({"kind": "a2a_jsonrpc", "payload": {"jsonrpc": "2.0"}})
        self.assertEqual(st2, "replied")
        self.assertEqual(self.captured_auth, ["Bearer test-owner-bearer-222", "Bearer test-owner-bearer-222"])

        # 3) Spoke kind allowlist blocks non-command kinds without calling HTTP
        self.captured_auth.clear()
        st_rej, body_rej = spoke._execute_local_saber({"kind": "roundtable", "payload": {"prompt": "bad"}})
        self.assertEqual(st_rej, "rejected")
        self.assertTrue(body_rej.get("policy_denied"))
        self.assertEqual(self.captured_auth, [])
        st_ping, body_ping = spoke._execute_local_saber({"kind": "ping", "payload": {"prompt": "hi"}})
        self.assertEqual(st_ping, "replied")
        self.assertTrue(body_ping.get("pong"))


# ---------------------------------------------------------------------------
# SEC-P0-07: email_bridge Path Traversal Prevention
# ---------------------------------------------------------------------------

class SecP007EmailBridgeTraversalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="v35-sec07-"))
        self.bridge = email_bridge.EmailBridge(self.tmp / "mail")

    def tearDown(self):
        _cleanup_dir(self.tmp)

    def test_queue_brief_email_blocks_path_traversal_ids(self):
        for bad_id in ("../../escape", "../pwn", "sub/dir", "sub\\dir", "a.b", "id with spaces"):
            with self.assertRaises(ValueError, msg=f"Must reject id={bad_id!r}"):
                self.bridge.queue_brief_email(
                    {"id": bad_id, "topic": "Test", "turns": []},
                    to_address="partner@example.invalid",
                )
        self.assertFalse((self.tmp / "escape.html").exists())
        self.assertFalse((self.tmp / "mail" / "pwn.html").exists())

        # Valid safe ID works and stays inside briefs_dir
        res = self.bridge.queue_brief_email(
            {"id": "rt_safe-01", "topic": "Safe Brief", "turns": []},
            to_address="partner@example.invalid",
        )
        self.assertEqual(res["target_id"], "rt_safe-01")
        self.assertTrue((self.bridge.briefs_dir / "rt-rt_safe-01.html").is_file())

    def test_ingest_raw_eml_confines_traversal_filename(self):
        raw = b"From: a@example.invalid\r\nTo: b@example.invalid\r\nSubject: Hi\r\n\r\nHello\r\n"
        parsed = self.bridge.ingest_raw_eml(raw, filename="../../evil.eml")
        stored = self.bridge.inbox_cur / parsed["stored_file"]
        self.assertTrue(stored.is_file())
        self.assertTrue(stored.resolve().is_relative_to(self.bridge.inbox_cur.resolve()))


# ---------------------------------------------------------------------------
# SEC-P0-08: Nonce Replay, 64-Bit Window, File Lock, Last-Good, TLS & Rollback
# ---------------------------------------------------------------------------

class SecP008ReplayLockTlsLastGoodTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="v35-sec08-"))

    def tearDown(self):
        _cleanup_dir(self.tmp)

    def test_http_ed25519_binds_node_id_and_rejects_nonce_replay(self):
        priv = e2ee.load_or_create_identity_key(self.tmp / "k", create=True)
        cache = e2ee.RequestNonceCache()
        hdrs = e2ee.sign_rendezvous_headers(
            node_id="node-real",
            ed25519_priv=priv,
            method="POST",
            path="/peer/envelope",
            body=b'{"x":1}',
        )
        # Tampered X-Avalon-Node MUST fail!
        self.assertFalse(
            e2ee.verify_rendezvous_request(
                node_id="node-forged",
                pub_hex=hdrs["X-Avalon-PubKey"],
                timestamp_str=hdrs["X-Avalon-Timestamp"],
                signature_hex=hdrs["X-Avalon-Signature"],
                method="POST",
                path="/peer/envelope",
                body=b'{"x":1}',
                nonce=hdrs["X-Avalon-Nonce"],
                nonce_cache=cache,
            )
        )
        # First legitimate verification succeeds
        self.assertTrue(
            e2ee.verify_rendezvous_request(
                node_id="node-real",
                pub_hex=hdrs["X-Avalon-PubKey"],
                timestamp_str=hdrs["X-Avalon-Timestamp"],
                signature_hex=hdrs["X-Avalon-Signature"],
                method="POST",
                path="/peer/envelope",
                body=b'{"x":1}',
                nonce=hdrs["X-Avalon-Nonce"],
                nonce_cache=cache,
            )
        )
        # Exact replay with same X-Avalon-Nonce MUST fail!
        self.assertFalse(
            e2ee.verify_rendezvous_request(
                node_id="node-real",
                pub_hex=hdrs["X-Avalon-PubKey"],
                timestamp_str=hdrs["X-Avalon-Timestamp"],
                signature_hex=hdrs["X-Avalon-Signature"],
                method="POST",
                path="/peer/envelope",
                body=b'{"x":1}',
                nonce=hdrs["X-Avalon-Nonce"],
                nonce_cache=cache,
            )
        )

    def test_64bit_sliding_window_out_of_order_and_concurrent_tx_rx_persistence(self):
        k_tx, k_rx = b"\x11" * 32, b"\x22" * 32
        pub_a, pub_b = "aa" * 32, "bb" * 32
        sender = e2ee.E2EESession("a", "b", pub_a, pub_b, k_tx, k_rx, "111-222 · AAAA-BBBB", "123456")
        receiver = e2ee.E2EESession("b", "a", pub_b, pub_a, k_rx, k_tx, "111-222 · AAAA-BBBB", "123456")

        envs = [sender.encrypt({"n": i}) for i in range(1, 6)]
        # Out-of-order delivery: 1, 3, 2, 5, 4 -> all succeed!
        for idx in (0, 2, 1, 4, 3):
            self.assertEqual(receiver.decrypt_json(envs[idx])["n"], idx + 1)
        # Replaying seq 2 or 3 fails!
        with self.assertRaises(e2ee.ReplayError):
            receiver.decrypt_json(envs[1])
        with self.assertRaises(e2ee.ReplayError):
            receiver.decrypt_json(envs[2])
        # Advance > 64 messages and ensure seq 1 is rejected as outside sliding window
        for _ in range(70):
            e_next = sender.encrypt({"pad": 1})
        self.assertEqual(receiver.decrypt_json(e_next)["pad"], 1)
        with self.assertRaises(e2ee.ReplayError):
            receiver.decrypt_json(envs[0])

        # Concurrent TX & RX persistence under e2ee_sessions_lock loses zero updates
        state = self.tmp / "sess-lock"
        state.mkdir()
        e2ee.save_e2ee_session(state, sender)
        e2ee.save_e2ee_session(state, e2ee.E2EESession("a", "b", pub_a, pub_b, k_tx, k_rx, "111-222 · AAAA-BBBB", "123456"))
        peer_sender = e2ee.E2EESession("b", "a", pub_b, pub_a, k_rx, k_tx, "111-222 · AAAA-BBBB", "123456")
        incoming = [peer_sender.encrypt({"m": i}) for i in range(1, 16)]

        errors: list[BaseException] = []

        def _tx_worker():
            try:
                for i in range(15):
                    peer_transport.encrypt_for_peer(state, "b", {"tx": i})
            except BaseException as exc:
                errors.append(exc)

        def _rx_worker():
            try:
                for env in incoming:
                    peer_transport.decrypt_from_peer(state, "b", env)
            except BaseException as exc:
                errors.append(exc)

        t1 = threading.Thread(target=_tx_worker)
        t2 = threading.Thread(target=_rx_worker)
        t1.start()
        t2.start()
        t1.join(timeout=10.0)
        t2.join(timeout=10.0)
        self.assertEqual(errors, [])
        final_sess = e2ee.load_e2ee_session(state, "b")
        assert final_sess is not None
        self.assertEqual(final_sess.tx_seq, 15)
        self.assertEqual(final_sess.to_storage_dict()["rx_highest_seq"], 15)

    def test_read_timeout_never_poisons_peer_last_good_json(self):
        srv, _ = _make_dummy_relay(self.tmp / "lg-hub", node_id="lg-hub")
        try:
            priv_a = e2ee.load_or_create_identity_key(srv.state, create=True)
            priv_b = e2ee.load_or_create_identity_key(self.tmp / "lg-peer", create=True)
            pub_a, pub_b = e2ee.identity_public_hex(priv_a), e2ee.identity_public_hex(priv_b)
            srv.allow_loopback_peers = True
            srv.node_federation.upsert_node(
                node_id="lg-peer",
                form_id="traveler",
                display_name="LG Peer",
                peer_ed25519_pub=pub_b,
                candidate_endpoints=[{"kind": "lan", "host": "127.0.0.1", "port": 18768, "url": "http://127.0.0.1:18768"}],
            )
            e2ee.save_e2ee_session(
                srv.state,
                e2ee.E2EESession("lg-hub", "lg-peer", pub_a, pub_b, b"\x03" * 32, b"\x04" * 32, "111-222 · CCCC-DDDD", "123456"),
            )
            peer_transport.record_last_good_endpoint(srv.state, "lg-peer", "http://127.0.0.1:18768")
            transport = peer_transport.NodeTransport(srv, lan_timeout=0.5, tailscale_timeout=0.5)
            with patch.object(peer_transport, "peer_signed_post", side_effect=peer_transport.PeerReadTimeoutError("slow")):
                with self.assertRaises(Fault):
                    transport.send_envelope("lg-peer", {"type": "node_command", "kind": "ping"})
            self.assertEqual(peer_transport.get_last_good_endpoint(srv.state, "lg-peer"), "")
        finally:
            srv.server_close()

    def test_unregistered_mailbox_poll_403_and_memory_store_rollback_and_nonblocking_tls(self):
        # 1) Unregistered node cannot poll blind mailbox (403)
        hub = edge_relay.EdgeHub(state_dir=self.tmp / "rv-mail")
        srv = edge_relay.create_edge_server("127.0.0.1", 0, hub=hub)
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            base = f"http://127.0.0.1:{srv.server_port}"
            unreg = edge_client.RendezvousClient(rendezvous_url=base, node_id="unregistered-ghost", state_dir=self.tmp / "ghost")
            with self.assertRaises(edge_client.RendezvousHTTPError) as err:
                unreg.relay_poll(wait=0.0)
            self.assertEqual(err.exception.status, 403)
        finally:
            srv.shutdown()
            srv.server_close()
            th.join(timeout=3.0)

        # 2) :memory: RendezvousStore recovers cleanly after SQL exception inside _write_tx (no transaction poisoning)
        mem = edge_relay.RendezvousStore(":memory:")
        try:
            with mem._connect() as conn:
                with self.assertRaises(sqlite3.OperationalError):
                    with mem._write_tx(conn):
                        conn.execute("INSERT INTO nonexistent_table VALUES (1)")
                # Subsequent write transaction must succeed cleanly!
                with mem._write_tx(conn):
                    conn.execute("DELETE FROM pairing_rooms WHERE 1=0")
        finally:
            mem.close()

        # 3) Real live TLS EdgeRelayServer: a stalled raw TCP client (no ClientHello)
        #    MUST NOT block concurrent HTTPS /healthz requests on the accept loop!
        from datetime import datetime, timedelta, timezone
        import ipaddress
        from urllib import request as urlrequest
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.x509.oid import NameOID

        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        subj = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
        now_dt = datetime.now(timezone.utc)
        cert = (
            x509.CertificateBuilder()
            .subject_name(subj)
            .issuer_name(subj)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now_dt - timedelta(minutes=5))
            .not_valid_after(now_dt + timedelta(hours=1))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.IPv4Address("127.0.0.1"))]), critical=False)
            .sign(key, hashes.SHA256())
        )
        cert_file = self.tmp / "srv.pem"
        key_file = self.tmp / "srv.key"
        cert_file.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        key_file.write_bytes(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.TraditionalOpenSSL,
                serialization.NoEncryption(),
            )
        )
        hub2 = edge_relay.EdgeHub(state_dir=self.tmp / "rv-tls")
        tls_srv = edge_relay.create_edge_server("127.0.0.1", 0, hub=hub2, tls_cert=cert_file, tls_key=key_file)
        tls_th = threading.Thread(target=tls_srv.serve_forever, daemon=True)
        tls_th.start()
        stalled_sock = socket.create_connection(("127.0.0.1", tls_srv.server_port), timeout=2.0)
        try:
            # Leave stalled_sock silent (no TLS ClientHello) and immediately hit HTTPS /healthz!
            client_ctx = ssl.create_default_context(cafile=str(cert_file))
            opener = urlrequest.build_opener(urlrequest.ProxyHandler({}), urlrequest.HTTPSHandler(context=client_ctx))
            t0 = time.monotonic()
            with opener.open(f"https://127.0.0.1:{tls_srv.server_port}/healthz", timeout=2.5) as resp:
                self.assertEqual(resp.status, 200)
                body = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(body.get("service"), "avalon-edge-relay")
            self.assertLess(time.monotonic() - t0, 2.0, "Stalled TCP client must not block TLS accept loop")
        finally:
            try:
                stalled_sock.close()
            except OSError:
                pass
            tls_srv.shutdown()
            tls_srv.server_close()
            tls_th.join(timeout=3.0)


# ---------------------------------------------------------------------------
# SEC-P0-09: publication_check Case-Insensitivity, Rules & WebP Metadata Scan
# ---------------------------------------------------------------------------

class SecP009PublicationCheckTests(unittest.TestCase):
    def test_case_insensitive_path_issue_and_v3_runtime_files(self):
        for bad_path in (
            ".ENV",
            "prod.env",
            "Identities.JSON",
            "GATEWAY.ENV",
            "e2ee-sessions.json",
            "peer-last-good.json",
            "desktop-prefs.json",
            "DOCS/EVIDENCE/capture.md",
            "docs/V0.2-draft.md",
            "docs/foo-ACCEPTANCE.MD",
        ):
            self.assertIsNotNone(publication_check.path_issue(Path(bad_path)), f"Must flag {bad_path}")
        self.assertIsNone(publication_check.path_issue(Path(".env.example")))
        self.assertIsNone(publication_check.path_issue(Path("README.md")))

    def test_high_risk_patterns_short_markers_resilience_and_webp_metadata(self):
        # Construct synthetic test fixtures via concatenation so this file never triggers self-scan
        samples = {
            "私钥标记": "-----BEGIN PGP " + "PRIVATE KEY BLOCK-----",
            "私钥标记_age": "AGE-SECRET-" + "KEY-1" + "Q" * 30,
            "服务凭据格式_gemini": "AIza" + "SyB1234567890abcdefghijklmnopqrstuv",
            "服务凭据格式_ts": "tskey-" + "auth-" + "k1234567890abcdef",
            "服务凭据格式_hf": "hf_" + "aBcDeFgHiJkLmNoPqRsTuVwXyZ",
            "服务凭据格式_jwt": ("eyJ" + "hbGciOiJIUzI1NiJ9.") + ("eyJ" + "zdWIiOiIxMjM0NTY3ODkwIn0.") + "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c",
            "配对钥匙凭据": ("avalon-pair://" + "v1/") + ("A" * 48),
            "本机用户目录路径": ("/home/" + "realdevoperator99" + "/secret.txt"),
            "私网或 Tailscale IP 地址": ("192.168." + "44.99"),
        }
        for label, payload in samples.items():
            expected = label.split("_", 1)[0]
            reasons = publication_check.check_text(payload.encode("utf-8"), set())
            self.assertIn(expected, reasons, f"Sample {label} must trigger {expected}, got {reasons}")

        # Short ASCII marker must use word-boundary matching (no substring false positive)
        self.assertEqual(publication_check.check_text(b"public list library", {"li"}), set())
        self.assertIn("与本机私有标记匹配", publication_check.check_text(b"operator li note", {"li"}))

        # Corrupted .relay JSON must never crash local_markers
        with tempfile.TemporaryDirectory(prefix="v35-pub-") as tmp:
            root = Path(tmp)
            (root / ".relay").mkdir()
            (root / ".relay" / "identities.json").write_text("{corrupt json", encoding="utf-8")
            (root / ".relay" / "gateway.env").write_text(
                "API_SECRET=" + ("s" * 28) + "\n", encoding="utf-8"
            )
            markers = publication_check.local_markers(root)
            self.assertIn("s" * 28, markers)

        # WebP RIFF with leaked XMP chunk must be rejected by check_whitelisted_brand_asset
        leaked_xmp = (("/home/" + "realdevoperator99" + "/blender.blend").encode("utf-8"))
        if len(leaked_xmp) % 2 == 1:
            leaked_xmp += b" "
        xmp_chunk = b"XMP " + len(leaked_xmp).to_bytes(4, "little") + leaked_xmp
        vp8_chunk = b"VP8 " + (4).to_bytes(4, "little") + b"\x00\x00\x00\x00"
        body = b"WEBP" + vp8_chunk + xmp_chunk
        fake_webp = b"RIFF" + len(body).to_bytes(4, "little") + body
        rel = "assets/brand/avalon/mascot/test.webp"
        wl = {
            rel: {
                "path": rel,
                "sha256": hashlib.sha256(fake_webp).hexdigest(),
                "bytes": len(fake_webp),
                "license": "MIT",
            }
        }
        issues = publication_check.check_whitelisted_brand_asset(Path(rel), fake_webp, wl)
        self.assertIn("白名单图片元数据包含敏感或本机信息", issues)


if __name__ == "__main__":
    unittest.main()
