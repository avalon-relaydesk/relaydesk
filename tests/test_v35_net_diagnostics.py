"""Comprehensive unit tests for v3.5 Multi-NIC Discovery, Happy Eyeballs, Health Scoring, AgentCard & 3-Second Diagnostics."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import tempfile
import threading
import time
import unittest
from unittest import mock

from desk import e2ee, net_diagnostics, node_federation, peer_transport
from desk.store import Fault


def _cleanup_dir(path: Path) -> None:
    for _ in range(10):
        try:
            shutil.rmtree(path)
            return
        except OSError:
            time.sleep(0.05)
    shutil.rmtree(path, ignore_errors=True)


class MultiNicAndHappyEyeballsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="v35-net-he-"))

    def tearDown(self):
        _cleanup_dir(self.tmp)

    def test_virtual_interface_classification_and_physical_lan_discovery_filtering(self):
        virtual_cases = [
            ("docker0", "Docker Bridge", "172.17.0.1"),
            ("br-9f8e7d6c", "Container Bridge", "172.24.0.1"),
            ("vEthernet (WSL)", "Hyper-V Virtual Ethernet Adapter", "172.28.144.1"),
            ("VMnet8", "VMware Virtual Ethernet Adapter", "192.168.183.1"),
            ("Clash", "Clash Meta Wintun Adapter", "198.18.0.1"),
            ("tailscale0", "Tailscale Tunnel", "100.88.12.34"),
            ("utun3", "WireGuard Tunnel", "10.99.0.2"),
        ]
        for name, desc, ip in virtual_cases:
            is_virt, reason = node_federation.classify_interface_virtual(name, desc, ip)
            self.assertTrue(is_virt, f"{name}/{desc}/{ip} must be classified virtual")
            self.assertTrue(reason)

        is_virt_phys, reason_phys = node_federation.classify_interface_virtual(
            "Ethernet", "Intel(R) Ethernet Controller I226-V", "192.168.200.24", if_type=6
        )
        self.assertFalse(is_virt_phys)
        self.assertEqual(reason_phys, "")

        # Physical LAN discovery filter excludes Docker/WSL/Hyper-V/Tailscale and keeps real physical NICs only.
        mixed_ifaces = [
            {"ip": "172.17.0.1", "kind": "lan", "interface": "docker0", "prefixlen": 16, "is_virtual": True},
            {"ip": "172.28.144.1", "kind": "lan", "interface": "vEthernet (WSL)", "prefixlen": 20, "is_virtual": True},
            {"ip": "100.88.12.34", "kind": "tailscale", "interface": "tailscale0", "prefixlen": 32, "is_virtual": True},
            {"ip": "192.168.200.24", "kind": "lan", "interface": "Wi-Fi", "prefixlen": 24, "is_virtual": False},
            {"ip": "10.0.12.5", "kind": "lan", "interface": "eth0", "prefixlen": 16, "is_virtual": False},
        ]
        phys = peer_transport._filter_physical_lan_interfaces(local_lan_interfaces=mixed_ifaces)
        self.assertEqual([item["ip"] for item in phys], ["192.168.200.24", "10.0.12.5"])

        # Directed broadcast skips /16 to avoid flooding and includes /24 real physical broadcast only.
        targets = peer_transport._directed_broadcast_targets([], local_lan_interfaces=mixed_ifaces)
        self.assertIn("255.255.255.255", targets)
        self.assertIn("192.168.200.255", targets)
        self.assertNotIn("10.0.255.255", targets)
        self.assertNotIn("172.17.255.255", targets)

    def test_happy_eyeballs_concurrent_precheck_wins_fast_without_touching_tx_seq(self):
        tracker = peer_transport.EndpointHealthTracker()
        eps = [
            {"kind": "lan", "host": "172.17.0.1", "port": 8768, "url": "http://172.17.0.1:8768"},
            {"kind": "lan", "host": "172.28.144.1", "port": 8768, "url": "http://172.28.144.1:8768"},
            {"kind": "lan", "host": "192.168.200.88", "port": 8768, "url": "http://192.168.200.88:8768"},
        ]

        def _fake_probe(url: str, timeout: float):
            if "192.168.200.88" in url:
                time.sleep(0.02)
                return {"ok": True, "node_id": "peer-fast"}
            # Simulate stalled blackhole virtual bridges
            time.sleep(0.8)
            return None

        with mock.patch.object(peer_transport, "encrypt_for_peer") as enc_mock:
            t0 = time.monotonic()
            winner = peer_transport.happy_eyeballs_precheck(
                eps,
                probe_fn=_fake_probe,
                stagger_seconds=0.05,
                timeout=0.9,
                health_tracker=tracker,
                peer_node_id="peer-fast",
            )
            elapsed = time.monotonic() - t0
            self.assertEqual(enc_mock.call_count, 0, "Happy Eyeballs precheck MUST NEVER encrypt or burn tx_seq!")

        self.assertIsNotNone(winner)
        assert winner is not None
        self.assertEqual(winner["url"], "http://192.168.200.88:8768")
        # Must finish dramatically faster than sequential 0.8s + 0.8s wait!
        self.assertLess(elapsed, 0.55)
        health = tracker.get_peer_health("peer-fast", active_transport="lan_direct")
        self.assertIsNotNone(health["ewma_rtt_ms"])
        self.assertGreaterEqual(health["health_score"], 90)
        self.assertFalse(health["circuit_open"])

    def test_ewma_circuit_breaker_and_hysteresis_direct_upgrade(self):
        tracker = peer_transport.EndpointHealthTracker(
            ewma_alpha=0.3,
            failure_threshold=2,
            cooldown_schedule=(10.0, 30.0),
            hysteresis_successes=2,
        )
        ep_url = "http://192.168.200.50:8768"

        # EWMA computation verification: first=20ms, second=120ms -> 0.3*120 + 0.7*20 = 50.0ms.
        tracker.record_success("peer-1", ep_url, route_kind="lan_direct", rtt_ms=20.0, now_mono=100.0)
        tracker.record_success("peer-1", ep_url, route_kind="lan_direct", rtt_ms=120.0, now_mono=101.0)
        h1 = tracker.get_peer_health("peer-1", active_transport="lan_direct", now_mono=102.0)
        self.assertAlmostEqual(h1["ewma_rtt_ms"], 50.0, places=2)
        self.assertEqual(h1["health_score"], 100)
        self.assertFalse(h1["circuit_open"])

        # 2 consecutive failures open the circuit breaker for 10s cooldown.
        open1 = tracker.record_failure("peer-1", ep_url, route_kind="lan_direct", error="timeout", now_mono=110.0)
        self.assertFalse(open1)
        open2 = tracker.record_failure("peer-1", ep_url, route_kind="lan_direct", error="timeout", now_mono=111.0)
        self.assertTrue(open2)
        self.assertTrue(tracker.is_circuit_open("peer-1", ep_url, now_mono=115.0))
        self.assertFalse(tracker.is_circuit_open("peer-1", ep_url, now_mono=122.0))

        h_open = tracker.get_peer_health("peer-1", active_transport="lan_direct", now_mono=115.0)
        self.assertTrue(h_open["circuit_open"])
        self.assertLess(h_open["health_score"], h1["health_score"])

        # Hysteresis upgrade from blind relay -> direct requires 2 consecutive successful probes!
        p1 = tracker.record_direct_upgrade_probe("peer-1", ep_url, ok=True, route_kind="lan_direct", rtt_ms=8.0, now_mono=130.0)
        self.assertFalse(p1["should_upgrade"])
        self.assertEqual(p1["streak"], 1)

        # Single glitch resets streak to 0.
        p_fail = tracker.record_direct_upgrade_probe("peer-1", ep_url, ok=False, route_kind="lan_direct", now_mono=131.0)
        self.assertFalse(p_fail["should_upgrade"])
        self.assertEqual(p_fail["streak"], 0)

        # Two consecutive successes trigger upgrade.
        p2 = tracker.record_direct_upgrade_probe("peer-1", ep_url, ok=True, route_kind="lan_direct", rtt_ms=6.0, now_mono=132.0)
        self.assertFalse(p2["should_upgrade"])
        p3 = tracker.record_direct_upgrade_probe("peer-1", ep_url, ok=True, route_kind="lan_direct", rtt_ms=5.0, now_mono=133.0)
        self.assertTrue(p3["should_upgrade"])
        self.assertEqual(p3["streak"], 2)


class SignedAgentCardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="v35-agent-card-"))

    def tearDown(self):
        _cleanup_dir(self.tmp)

    def test_agent_card_ed25519_signing_persistence_and_tamper_rejection(self):
        fed = node_federation.NodeFederationStore(self.tmp / "central.sqlite", state_dir=self.tmp)
        peer_priv = e2ee.load_or_create_identity_key(self.tmp / "peer-keys", create=True)
        peer_pub = e2ee.identity_public_hex(peer_priv)
        other_priv = e2ee.load_or_create_identity_key(self.tmp / "other-keys", create=True)

        fed.upsert_node(
            node_id="saber-scholar-1",
            form_id="scholar",
            display_name="智慧学者",
            peer_ed25519_pub=peer_pub,
            trust_tier="owner_self",
        )

        raw_card = {
            "name": "saber",
            "node_id": "saber-scholar-1",
            "engine": "native-lite",
            "version": "3.5.0",
            "skills": [{"id": "form_scholar", "tags": ["avalon", "scholar"]}],
        }
        signed = node_federation.sign_agent_card(raw_card, ed25519_priv=peer_priv, node_id="saber-scholar-1")
        ok, reason = node_federation.verify_agent_card(
            signed,
            expected_ed25519_pub=peer_pub,
            expected_node_id="saber-scholar-1",
        )
        self.assertTrue(ok, reason)

        saved = fed.save_node_agent_card("saber-scholar-1", signed, require_valid_signature=True)
        self.assertIsNotNone(saved)
        assert saved is not None
        self.assertTrue(saved.agent_card_verified)
        self.assertEqual(saved.agent_card["engine"], "native-lite")

        fetched = fed.get_node_agent_card("saber-scholar-1")
        self.assertIsNotNone(fetched)
        self.assertTrue(fetched["verified"])

        # Tampered card MUST fail Ed25519 verification!
        tampered = dict(signed)
        tampered["engine"] = "hijacked-engine"
        ok_bad, reason_bad = node_federation.verify_agent_card(
            tampered,
            expected_ed25519_pub=peer_pub,
            expected_node_id="saber-scholar-1",
        )
        self.assertFalse(ok_bad)
        self.assertEqual(reason_bad, "invalid_signature")
        with self.assertRaises(Fault) as err:
            fed.save_node_agent_card("saber-scholar-1", tampered, require_valid_signature=True)
        self.assertEqual(err.exception.status, 403)

        # Card signed by a different key MUST fail public_key_mismatch!
        wrong_signed = node_federation.sign_agent_card(raw_card, ed25519_priv=other_priv, node_id="saber-scholar-1")
        ok_wrong, reason_wrong = node_federation.verify_agent_card(
            wrong_signed,
            expected_ed25519_pub=peer_pub,
            expected_node_id="saber-scholar-1",
        )
        self.assertFalse(ok_wrong)
        self.assertEqual(reason_wrong, "public_key_mismatch")

        # Upsert with an unverified card MUST NOT downgrade/overwrite an already verified AgentCard.
        kept = fed.upsert_node(
            node_id="saber-scholar-1",
            form_id="scholar",
            display_name="智慧学者",
            agent_card=tampered,
        )
        self.assertTrue(kept.agent_card_verified)
        self.assertEqual(kept.agent_card["engine"], "native-lite")

        # Cross-branch interoperability: Saber nested dict signature format (`signature: {alg, public_key, sig, payload_sha256}`).
        import hashlib

        saber_card = {
            "name": "saber",
            "node_id": "saber-scholar-1",
            "engine_mode": "native-lite",
            "version": "3.5.0",
            "skills": [{"id": "form_scholar", "tags": ["avalon", "scholar"]}],
        }
        canonical = node_federation.canonical_agent_card_bytes(saber_card)
        nested_signed = {
            **saber_card,
            "signature": {
                "alg": "Ed25519",
                "public_key": peer_pub,
                "sig": e2ee.sign_bytes(peer_priv, canonical),
                "payload_sha256": hashlib.sha256(canonical).hexdigest(),
            },
        }
        ok_nested, reason_nested = node_federation.verify_agent_card(
            nested_signed,
            expected_ed25519_pub=peer_pub,
            expected_node_id="saber-scholar-1",
        )
        self.assertTrue(ok_nested, reason_nested)
        saved_nested = fed.save_node_agent_card("saber-scholar-1", nested_signed, require_valid_signature=True)
        self.assertIsNotNone(saved_nested)
        self.assertTrue(saved_nested.agent_card_verified)
        self.assertEqual(saved_nested.agent_card["engine_mode"], "native-lite")

        # Tampered nested payload or non-Ed25519 alg MUST be rejected!
        bad_nested = dict(nested_signed)
        bad_nested["engine_mode"] = "tampered-mode"
        ok_nbad, _ = node_federation.verify_agent_card(bad_nested, expected_ed25519_pub=peer_pub)
        self.assertFalse(ok_nbad)

        bad_alg = dict(nested_signed)
        bad_alg["signature"] = {**nested_signed["signature"], "alg": "RS256"}
        ok_alg, reason_alg = node_federation.verify_agent_card(bad_alg, expected_ed25519_pub=peer_pub)
        self.assertFalse(ok_alg)
        self.assertEqual(reason_alg, "unsupported_signature_alg")


class NetworkDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="v35-net-diag-"))

    def tearDown(self):
        _cleanup_dir(self.tmp)

    def test_tailscale_status_json_p2p_vs_peer_relay_vs_derp_and_uninstalled_guide(self):
        # 1. P2P direct peer
        p2p_json = {
            "BackendState": "Running",
            "Self": {"TailscaleIPs": ["100.70.1.1"], "DNSName": "hub.tailnet.ts.net.", "Online": True, "Relay": "tok"},
            "Peer": {
                "p1": {
                    "HostName": "win-node",
                    "TailscaleIPs": ["100.70.1.2"],
                    "Online": True,
                    "Active": True,
                    "CurAddr": "203.0.113.10:41641",
                    "Relay": "tok",
                }
            },
        }
        p2p = node_federation.parse_tailscale_status_json(p2p_json)
        self.assertTrue(p2p["running"])
        self.assertEqual(p2p["relay_mode"], "p2p")
        self.assertEqual(p2p["self_ip"], "100.70.1.1")
        self.assertEqual(p2p["peers"][0]["relay_mode"], "p2p")
        self.assertTrue(p2p["peers"][0]["has_direct_addr"])

        # 2. DERP relayed peer
        derp_json = {
            "BackendState": "Running",
            "Self": {"TailscaleIPs": ["100.70.1.1"], "Online": True, "Relay": "hkg"},
            "Peer": {
                "p1": {
                    "HostName": "mac-node",
                    "TailscaleIPs": ["100.70.1.9"],
                    "Online": True,
                    "Active": True,
                    "CurAddr": "",
                    "PeerRelay": "",
                    "Relay": "hkg",
                }
            },
        }
        derp = node_federation.parse_tailscale_status_json(derp_json)
        self.assertEqual(derp["relay_mode"], "derp")
        self.assertEqual(derp["derp_region"], "hkg")
        self.assertEqual(derp["peers"][0]["relay_mode"], "derp")

        # 3. PeerRelay mode
        pr_json = {
            "BackendState": "Running",
            "Self": {"TailscaleIPs": ["100.70.1.1"], "Online": True, "Relay": "tok"},
            "Peer": {
                "p1": {
                    "HostName": "edge-node",
                    "TailscaleIPs": ["100.70.1.7"],
                    "Online": True,
                    "Active": True,
                    "CurAddr": "",
                    "PeerRelay": "198.51.100.5:41641",
                    "Relay": "tok",
                }
            },
        }
        pr = node_federation.parse_tailscale_status_json(pr_json)
        self.assertEqual(pr["relay_mode"], "peer_relay")

        # 4. Uninstalled friendly guide
        with mock.patch.object(node_federation, "_find_tailscale_cli", return_value=None), mock.patch.object(
            node_federation, "enumerate_local_ipv4_addresses", return_value=[]
        ):
            uninst = node_federation.probe_tailscale_status()
            self.assertFalse(uninst["installed"])
            self.assertFalse(uninst["running"])
            self.assertEqual(uninst["backend_state"], "NotInstalled")
            self.assertIn("未安装 Tailscale", uninst["guide_hint_zh"])

    def test_windows_firewall_parser_and_non_windows_safe_skip(self):
        # Public profile blocking inbound without :8768 rule -> port_8768_ok=False
        en_public = (
            "Public Profile Settings:\n"
            "State                                 ON\n"
            "Firewall Policy                       BlockInbound,AllowOutbound\n"
        )
        res_pub = net_diagnostics.parse_windows_firewall_outputs(en_public, "")
        self.assertTrue(res_pub["checked"])
        self.assertEqual(res_pub["profile"], "Public")
        self.assertFalse(res_pub["port_8768_ok"])

        # Chinese output with explicit enabled Allow rule for 8768 -> port_8768_ok=True
        zh_private = "专用配置文件 设置:\n状态 启用\n防火墙策略 阻止入站,允许出站\n"
        zh_rules = (
            "规则名称: Avalon Peer\n"
            "已启用: 是\n"
            "方向: 入\n"
            "本地端口: 8768\n"
            "操作: 允许\n"
        )
        res_ok = net_diagnostics.parse_windows_firewall_outputs(zh_private, zh_rules, peer_port=8768)
        self.assertTrue(res_ok["checked"])
        self.assertEqual(res_ok["profile"], "Private")
        self.assertTrue(res_ok["port_8768_ok"])

        # Non-Windows safely skips firewall probe
        with mock.patch.object(net_diagnostics.os, "name", "posix"):
            non_win = net_diagnostics._probe_windows_firewall(8768)
            self.assertFalse(non_win["checked"])
            self.assertEqual(non_win["profile"], "non_windows")
            self.assertIsNone(non_win["port_8768_ok"])

        # GB18030-encoded Windows netsh output decodes cleanly without mojibake.
        gb_bytes = "公用配置文件 设置:\n状态 启用\n防火墙策略 阻止入站,允许出站\n".encode("gb18030")
        gb_parsed = net_diagnostics.parse_windows_firewall_outputs(net_diagnostics._decode_cmd_output(gb_bytes), "")
        self.assertEqual(gb_parsed["profile"], "Public")
        self.assertFalse(gb_parsed["port_8768_ok"])

    def test_six_layer_decision_tree_and_full_diagnostics_contract_with_secret_scrubbing(self):
        # Blocked: port not listening and no relay
        st_blk, msg_blk = net_diagnostics.evaluate_diagnostics_decision_tree(
            peer_port_info={"listening": False, "port": 8768},
            physical_lan_count=1,
            virtual_iface_count=0,
            proxy_tun_detected=False,
            firewall={"checked": False, "profile": "non_windows", "port_8768_ok": None},
            tailscale={"installed": False, "running": False, "backend_state": "NotInstalled", "relay_mode": "none", "derp_region": ""},
            relay_enabled=False,
            relay_connected=False,
            peers=[],
        )
        self.assertEqual(st_blk, "blocked")
        self.assertIn("8768", msg_blk)

        # Degraded: Windows Public firewall blocking :8768
        st_fw, msg_fw = net_diagnostics.evaluate_diagnostics_decision_tree(
            peer_port_info={"listening": True, "port": 8768},
            physical_lan_count=1,
            virtual_iface_count=0,
            proxy_tun_detected=False,
            firewall={"checked": True, "profile": "Public", "port_8768_ok": False},
            tailscale={"installed": False, "running": False, "backend_state": "NotInstalled", "relay_mode": "none", "derp_region": ""},
            relay_enabled=False,
            relay_connected=False,
            peers=[],
        )
        self.assertEqual(st_fw, "degraded")
        self.assertIn("Public", msg_fw)

        # Degraded: Tailscale via DERP region
        st_derp, msg_derp = net_diagnostics.evaluate_diagnostics_decision_tree(
            peer_port_info={"listening": True, "port": 8768},
            physical_lan_count=1,
            virtual_iface_count=0,
            proxy_tun_detected=False,
            firewall={"checked": True, "profile": "Private", "port_8768_ok": True},
            tailscale={"installed": True, "running": True, "backend_state": "Running", "relay_mode": "derp", "derp_region": "hkg"},
            relay_enabled=False,
            relay_connected=False,
            peers=[],
        )
        self.assertEqual(st_derp, "degraded")
        self.assertIn("DERP", msg_derp)
        self.assertIn("hkg", msg_derp)

        # Healthy: LAN + Tailscale P2P
        st_ok, msg_ok = net_diagnostics.evaluate_diagnostics_decision_tree(
            peer_port_info={"listening": True, "port": 8768},
            physical_lan_count=1,
            virtual_iface_count=1,
            proxy_tun_detected=False,
            firewall={"checked": True, "profile": "Private", "port_8768_ok": True},
            tailscale={"installed": True, "running": True, "backend_state": "Running", "relay_mode": "p2p", "derp_region": ""},
            relay_enabled=False,
            relay_connected=False,
            peers=[{"node_id": "p1", "route_kind": "lan_direct", "ewma_rtt_ms": 4.2, "health_score": 100, "circuit_open": False}],
        )
        self.assertEqual(st_ok, "healthy")
        self.assertIn("健康", msg_ok)

        # End-to-end run_network_diagnostics frozen contract & strict redaction check
        fed = node_federation.NodeFederationStore(self.tmp / "central.sqlite", state_dir=self.tmp)
        fed.upsert_node(
            node_id="peer-win-1",
            form_id="traveler",
            display_name="星海旅人",
            active_transport="lan_direct",
            trust_tier="owner_self",
        )
        fake_transport = mock.MagicMock()
        fake_transport.server = None
        tracker = peer_transport.EndpointHealthTracker()
        tracker.record_success("peer-win-1", "http://192.168.200.20:8768", route_kind="lan_direct", rtt_ms=5.5)
        fake_transport.health_tracker = tracker

        fake_secret = "Bearer " + "secret_token_" + "9876543210"
        with mock.patch.object(
            net_diagnostics, "_probe_local_peer_port", return_value={"listening": True, "port": 8768, "healthz_ok": True, "source": "mock"}
        ), mock.patch.object(
            node_federation,
            "enumerate_local_network_interfaces",
            return_value=[{"ip": "192.168.200.10", "kind": "lan", "interface": "Ethernet", "is_virtual": False, "virtual_reason": ""}],
        ), mock.patch.object(
            net_diagnostics,
            "_probe_windows_firewall",
            return_value={"checked": True, "profile": "Private", "port_8768_ok": True, "note": f"ok {fake_secret}"},
        ), mock.patch.object(
            node_federation,
            "probe_tailscale_status",
            return_value={
                "installed": True,
                "running": True,
                "online": True,
                "backend_state": "Running",
                "ip": "100.77.1.2",
                "self_ip": "100.77.1.2",
                "relay_mode": "p2p",
                "derp_region": "",
                "peers": [],
                "guide_hint_zh": "P2P ok",
            },
        ):
            diag = net_diagnostics.run_network_diagnostics(self.tmp, federation_store=fed, peer_transport=fake_transport)

        self.assertTrue(diag["ok"])
        self.assertEqual(diag["overall_status"], "healthy")
        self.assertIsInstance(diag["summary_zh"], str)
        self.assertEqual(len(diag["checks"]), 6)
        allowed_check_statuses = {"ok", "warn", "fail", "skip"}
        for chk in diag["checks"]:
            self.assertIn(chk["status"], allowed_check_statuses, f"Unexpected check status: {chk}")
        self.assertEqual(diag["tailscale"]["relay_mode"], "p2p")
        self.assertTrue(diag["firewall"]["port_8768_ok"])
        self.assertEqual(len(diag["peers"]), 1)
        self.assertEqual(diag["peers"][0]["node_id"], "peer-win-1")
        self.assertEqual(diag["peers"][0]["health_score"], 100)
        self.assertAlmostEqual(diag["peers"][0]["ewma_rtt_ms"], 5.5, places=1)
        # Strict redaction: NO raw Bearer token or private credential may ever survive in diagnostics JSON!
        dumped = json.dumps(diag, ensure_ascii=False)
        self.assertNotIn(fake_secret, dumped)
        self.assertIn("[REDACTED]", dumped)

        # Verify blocked/skipped check statuses use frontend-aligned 'fail' and 'skip' (never 'error'/'skipped').
        tracker_broken = peer_transport.EndpointHealthTracker(failure_threshold=2)
        tracker_broken.record_failure("peer-win-1", "http://192.168.200.20:8768", route_kind="lan_direct", error="timeout")
        tracker_broken.record_failure("peer-win-1", "http://192.168.200.20:8768", route_kind="lan_direct", error="timeout")
        fake_transport.health_tracker = tracker_broken
        with mock.patch.object(
            net_diagnostics, "_probe_local_peer_port", return_value={"listening": False, "port": 8768, "healthz_ok": False, "source": "mock"}
        ), mock.patch.object(
            node_federation,
            "enumerate_local_network_interfaces",
            return_value=[{"ip": "192.168.200.10", "kind": "lan", "interface": "Ethernet", "is_virtual": False, "virtual_reason": ""}],
        ), mock.patch.object(
            net_diagnostics,
            "_probe_windows_firewall",
            return_value={"checked": False, "profile": "non_windows", "port_8768_ok": None, "note": "skipped"},
        ), mock.patch.object(
            node_federation,
            "probe_tailscale_status",
            return_value={
                "installed": False,
                "running": False,
                "online": False,
                "backend_state": "NotInstalled",
                "ip": "",
                "self_ip": "",
                "relay_mode": "none",
                "derp_region": "",
                "peers": [],
                "guide_hint_zh": "未安装 Tailscale",
            },
        ):
            diag_blk = net_diagnostics.run_network_diagnostics(self.tmp, federation_store=fed, peer_transport=fake_transport)
        by_id = {c["id"]: c["status"] for c in diag_blk["checks"]}
        self.assertEqual(diag_blk["overall_status"], "blocked")
        self.assertEqual(by_id["peer_port_listen"], "fail")
        self.assertEqual(by_id["firewall"], "skip")
        self.assertEqual(by_id["tailscale"], "skip")
        self.assertEqual(by_id["peer_mesh"], "fail")
        for chk in diag_blk["checks"]:
            self.assertIn(chk["status"], allowed_check_statuses)

    def test_run_network_diagnostics_with_peer_transport_none_and_firewall_blocked(self):
        """Regression guard: peer_transport=None MUST NOT shadow module import on firewall warn or fallback peer score."""
        fed = node_federation.NodeFederationStore(self.tmp / "central-none.sqlite", state_dir=self.tmp)
        fed.upsert_node(
            node_id="peer-win-none",
            form_id="knight",
            display_name="圣光骑士",
            active_transport="lan_direct",
            trust_tier="owner_self",
        )
        with mock.patch.object(
            net_diagnostics,
            "_probe_local_peer_port",
            return_value={"listening": True, "port": 8768, "healthz_ok": True, "source": "mock"},
        ), mock.patch.object(
            node_federation,
            "enumerate_local_network_interfaces",
            return_value=[{"ip": "192.168.200.10", "kind": "lan", "interface": "Ethernet", "is_virtual": False, "virtual_reason": ""}],
        ), mock.patch.object(
            net_diagnostics,
            "_probe_windows_firewall",
            return_value={"checked": True, "profile": "Public", "port_8768_ok": False, "note": "Public profile blocks :8768"},
        ), mock.patch.object(
            node_federation,
            "probe_tailscale_status",
            return_value={
                "installed": False,
                "running": False,
                "online": False,
                "backend_state": "NotInstalled",
                "ip": "",
                "self_ip": "",
                "relay_mode": "none",
                "derp_region": "",
                "peers": [],
                "guide_hint_zh": "未安装 Tailscale",
            },
        ):
            diag = net_diagnostics.run_network_diagnostics(
                self.tmp,
                federation_store=fed,
                peer_transport=None,
            )
        self.assertTrue(diag["ok"])
        self.assertEqual(diag["overall_status"], "degraded")
        fw_chk = next(c for c in diag["checks"] if c["id"] == "firewall")
        self.assertEqual(fw_chk["status"], "warn")
        self.assertIn(str(peer_transport.DEFAULT_UDP_DISCOVERY_PORT), fw_chk["action_hint"])
        self.assertEqual(len(diag["peers"]), 1)
        self.assertEqual(diag["peers"][0]["node_id"], "peer-win-none")
        self.assertGreaterEqual(diag["peers"][0]["health_score"], 60)


if __name__ == "__main__":
    unittest.main()
