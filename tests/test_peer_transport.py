import io
import json
import os
import secrets
import shutil
import socket
import tempfile
import threading
import time
import unittest
from argparse import Namespace
from contextlib import closing
from pathlib import Path
from unittest import mock
from urllib import error as urlerror
from urllib import request as urlrequest

from desk import admin, e2ee, edge_client, edge_relay, node_federation, peer_transport, server, service
from desk.store import Fault


def _http_json(
    url: str,
    *,
    method: str = "GET",
    payload: dict | None = None,
    token: str | None = None,
    timeout: float = 15.0,
) -> tuple[int, dict, dict]:
    body = None
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if payload is not None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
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


def _http_raw(url: str, *, timeout: float = 10.0) -> tuple[int, bytes, dict]:
    req = urlrequest.Request(url, method="GET")
    opener = urlrequest.build_opener(urlrequest.ProxyHandler({}))
    try:
        with closing(opener.open(req, timeout=timeout)) as resp:
            return resp.status, resp.read(), dict(resp.headers.items())
    except urlerror.HTTPError as exc:
        data = exc.read()
        hdrs = dict(exc.headers.items())
        exc.close()
        return exc.code, data, hdrs


def _start_relay_node(
    state_dir: Path,
    *,
    node_id: str,
    display_name: str,
    form_id: str = "knight",
    enable_peer_runtime: bool = True,
    enable_udp_discovery: bool = False,
    allow_loopback_peers: bool = True,
) -> tuple[server.Relay, threading.Thread, str, str, str]:
    admin.init(state_dir, seed_demo=True)
    owner_token = (state_dir / "tokens" / "owner").read_text(encoding="utf-8").strip()
    worker_token = (state_dir / "tokens" / "backend").read_text(encoding="utf-8").strip()
    relay_srv = server.Relay(
        ("127.0.0.1", 0),
        state_dir,
        enable_peer_runtime=enable_peer_runtime,
        peer_port=0,
        enable_udp_discovery=enable_udp_discovery,
    )
    relay_srv.allow_loopback_peers = allow_loopback_peers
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
        relay_srv.node_transport.lan_timeout = 0.6
        relay_srv.node_transport.tailscale_timeout = 0.6
        relay_srv.node_transport.heartbeat_interval = 30.0
    th = threading.Thread(target=relay_srv.serve_forever, daemon=True)
    th.start()
    base_url = f"http://127.0.0.1:{relay_srv.server_port}"
    return relay_srv, th, base_url, owner_token, worker_token


def _cleanup_dir(path: Path) -> None:
    for _ in range(10):
        try:
            shutil.rmtree(path)
            return
        except OSError:
            time.sleep(0.08)
    shutil.rmtree(path, ignore_errors=True)


class PairKeyAndPrivateIPSecurityTests(unittest.TestCase):
    def test_private_ip_allowlist_and_classifier(self):
        allowed = [
            ("127.0.0.1", "lan"),
            ("::1", "lan"),
            ("10.0.1.25", "lan"),
            ("172.16.4.8", "lan"),
            ("172.31.255.1", "lan"),
            ("192.168.200.24", "lan"),
            ("100.64.0.1", "tailscale"),
            ("100.100.100.100", "tailscale"),
            ("100.127.255.254", "tailscale"),
            ("fd12:3456:789a::1", "lan"),
            ("fe80::1", "lan"),
            ("::ffff:192.168.1.9", "lan"),
            ("::ffff:100.77.1.5", "tailscale"),
        ]
        for ip, expected_kind in allowed:
            self.assertTrue(peer_transport.is_allowed_private_peer_ip(ip), f"{ip} should be allowed")
            self.assertEqual(
                peer_transport.classify_peer_ip(ip, allow_loopback=True),
                expected_kind,
                f"{ip} should classify as {expected_kind}",
            )

        rejected = [
            "8.8.8.8",
            "1.1.1.1",
            "203.0.113.5",
            "169.254.169.254",  # AWS/cloud metadata link-local must be rejected
            "100.128.0.1",      # outside CGNAT/Tailscale 100.64.0.0/10
            "2606:4700::1",
            "::ffff:8.8.8.8",
            "not-an-ip",
            "",
        ]
        for ip in rejected:
            self.assertFalse(peer_transport.is_allowed_private_peer_ip(ip), f"{ip} must be rejected")
            self.assertIsNone(peer_transport.classify_peer_ip(ip, allow_loopback=True))

        # Loopback disabled by default in classify_peer_ip unless explicitly allowed.
        self.assertIsNone(peer_transport.classify_peer_ip("127.0.0.1", allow_loopback=False))
        self.assertIsNone(peer_transport.classify_peer_ip("::1", allow_loopback=False))

    def test_virtual_bridge_demotion_same_subnet_priority_and_last_good_cache(self):
        # Docker / container / VM virtual bridges are flagged; real LAN hosts are not.
        for v_ip in ("172.17.0.1", "172.18.0.1", "172.19.0.1", "172.20.0.1", "172.28.144.1", "192.168.122.1", "192.168.56.1", "192.168.137.1"):
            self.assertTrue(peer_transport.is_virtual_bridge_ipv4(v_ip), f"{v_ip} should be flagged virtual")
        for r_ip in ("192.168.200.24", "192.168.200.89", "10.0.0.15", "172.16.4.8", "127.0.0.1"):
            self.assertFalse(peer_transport.is_virtual_bridge_ipv4(r_ip), f"{r_ip} must not be flagged virtual")

        # enumerate_candidate_endpoints puts real LAN ahead of Docker bridges while keeping bridges as fallback.
        eps = node_federation.enumerate_candidate_endpoints(
            port=8768,
            scheme="http",
            addresses=[
                {"ip": "172.17.0.1", "kind": "lan"},
                {"ip": "172.18.0.1", "kind": "lan"},
                {"ip": "172.19.0.1", "kind": "lan"},
                {"ip": "172.20.0.1", "kind": "lan"},
                {"ip": "192.168.200.24", "kind": "lan"},
                {"ip": "100.88.1.2", "kind": "tailscale"},
            ],
        )
        self.assertEqual([e["host"] for e in eps[:2]], ["192.168.200.24", "172.17.0.1"])
        self.assertEqual(len(eps), 6)  # bridges demoted, never dropped
        self.assertEqual(eps[-1]["kind"], "tailscale")

        # sort_peer_endpoints prioritizes last_good_url -> same /24 subnet -> other real LAN -> virtual bridges.
        lan_candidates = [
            {"kind": "lan", "host": "172.17.0.1", "port": 8768, "url": "http://172.17.0.1:8768"},
            {"kind": "lan", "host": "172.18.0.1", "port": 8768, "url": "http://172.18.0.1:8768"},
            {"kind": "lan", "host": "192.168.9.10", "port": 8768, "url": "http://192.168.9.10:8768"},
            {"kind": "lan", "host": "192.168.200.24", "port": 8768, "url": "http://192.168.200.24:8768"},
        ]
        sorted_subnet = peer_transport.sort_peer_endpoints(
            lan_candidates,
            local_lan_ips=["192.168.200.89"],
        )
        self.assertEqual(
            [e["host"] for e in sorted_subnet],
            ["192.168.200.24", "192.168.9.10", "172.17.0.1", "172.18.0.1"],
        )

        sorted_cached = peer_transport.sort_peer_endpoints(
            lan_candidates,
            last_good_url="http://192.168.9.10:8768",
            local_lan_ips=["192.168.200.89"],
        )
        self.assertEqual(sorted_cached[0]["host"], "192.168.9.10")
        self.assertEqual(sorted_cached[1]["host"], "192.168.200.24")

    def test_pair_key_roundtrip_expiry_malformed_and_public_ip_ssrf_rejection(self):
        priv = e2ee.Ed25519PrivateKey.generate()
        pub_hex = e2ee.identity_public_hex(priv)
        now = int(time.time())

        key = node_federation.encode_pair_key(
            code="482913",
            node_id="saber-linux-hub",
            display_name="圣光骑士 · 工作站",
            ed25519_pub=pub_hex,
            eps=[
                {"kind": "lan", "host": "192.168.200.24", "port": 8768, "url": "http://192.168.200.24:8768"},
                {"kind": "tailscale", "host": "100.88.12.3", "port": 8768, "url": "http://100.88.12.3:8768"},
            ],
            rv="https://relay.example.org",
            exp=now + 300,
        )
        self.assertTrue(key.startswith("avalon-pair://v1/"))

        decoded = node_federation.decode_pair_key(key, now=now)
        self.assertEqual(decoded["code"], "482913")
        self.assertEqual(decoded["node_id"], "saber-linux-hub")
        self.assertEqual(decoded["display_name"], "圣光骑士 · 工作站")
        self.assertEqual(decoded["ed25519_pub"], pub_hex)
        self.assertEqual(decoded["rv"], "https://relay.example.org")
        self.assertEqual(len(decoded["eps"]), 2)
        self.assertEqual(decoded["eps"][0]["kind"], "lan")
        self.assertEqual(decoded["eps"][1]["kind"], "tailscale")

        # Expired key -> 410
        with self.assertRaises(Fault) as exp_ctx:
            node_federation.decode_pair_key(key, now=now + 301)
        self.assertEqual(exp_ctx.exception.status, 410)

        # Malformed / truncated / wrong scheme -> 400
        for bad in (
            "",
            "http://example.com",
            "avalon-pair://v1/!!!not-base64!!!",
            "avalon-pair://v2/e30",
            key[:-10],
        ):
            with self.assertRaises(Fault) as bad_ctx:
                node_federation.decode_pair_key(bad, now=now)
            self.assertEqual(bad_ctx.exception.status, 400)

        # Tampered key containing public IP SSRF target (both dict and string forms) -> 403
        import base64
        for evil_eps in (
            [{"kind": "lan", "host": "8.8.8.8", "port": 8768, "url": "http://8.8.8.8:8768"}],
            ["http://8.8.8.8:8768"],
        ):
            evil_payload = {
                "v": 1,
                "code": "482913",
                "node_id": "evil-node",
                "display_name": "Evil",
                "ed25519_pub": pub_hex,
                "eps": evil_eps,
                "rv": "",
                "exp": now + 300,
            }
            evil_b64 = base64.urlsafe_b64encode(json.dumps(evil_payload).encode("utf-8")).decode("ascii").rstrip("=")
            with self.assertRaises(Fault) as ssrf_ctx:
                node_federation.decode_pair_key(f"avalon-pair://v1/{evil_b64}", now=now)
            self.assertEqual(ssrf_ctx.exception.status, 403)

        # Cloud metadata IP inside eps -> 403
        imds_payload = dict(evil_payload, eps=[{"url": "http://169.254.169.254:8768"}])
        imds_b64 = base64.urlsafe_b64encode(json.dumps(imds_payload).encode("utf-8")).decode("ascii").rstrip("=")
        with self.assertRaises(Fault) as imds_ctx:
            node_federation.decode_pair_key(f"avalon-pair://v1/{imds_b64}", now=now)
        self.assertEqual(imds_ctx.exception.status, 403)


class PeerEndpointServerDefenseAndDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="avalon-peer-srv-"))
        self.state_dir = self.tmp / "state"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.host_priv = e2ee.load_or_create_identity_key(self.state_dir, create=True)
        self.host_pub = e2ee.identity_public_hex(self.host_priv)
        self.srv = peer_transport.PeerEndpointServer(
            ("127.0.0.1", 0),
            state_dir=self.state_dir,
            local_identity_fn=lambda: {"node_id": "host-node", "ed25519_pub": self.host_pub},
        )
        self.srv.start_background()
        self.base_url = f"http://127.0.0.1:{self.srv.server_port}"

    def tearDown(self):
        self.srv.stop_background()
        _cleanup_dir(self.tmp)

    def test_public_ip_rejected_with_http_403_on_get_and_post(self):
        # Invoke the actual _PeerEndpointHandler directly with simulated public client_address.
        for pub_ip in ("8.8.8.8", "203.0.113.42", "169.254.169.254", "2606:4700::1"):
            for method_name, path in (("do_GET", "/peer/healthz"), ("do_POST", "/peer/pair/join"), ("do_POST", "/peer/envelope")):
                handler = peer_transport._PeerEndpointHandler.__new__(peer_transport._PeerEndpointHandler)
                handler.server = self.srv
                handler.client_address = (pub_ip, 55123)
                handler.path = path
                handler.headers = {}
                handler.rfile = io.BytesIO(b"{}")
                handler.wfile = io.BytesIO()
                captured: list[tuple[int, dict]] = []
                handler._send_json = lambda code, body: captured.append((code, body))
                getattr(handler, method_name)()
                self.assertEqual(len(captured), 1, f"{method_name} {path} from {pub_ip} should emit 1 response")
                self.assertEqual(captured[0][0], 403, f"{method_name} {path} from {pub_ip} must return 403")
                self.assertIn("private", captured[0][1].get("error", "").lower())

        # Loopback healthz succeeds with 200.
        st, body, _ = _http_json(f"{self.base_url}/peer/healthz")
        self.assertEqual(st, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["node_id"], "host-node")
        self.assertFalse(body["pair_open"])

    def test_five_wrong_room_codes_auto_destroy_active_room(self):
        # Creator opens a real room with 6-digit code.
        real_code = "619428"
        exp = int(time.time()) + 300
        _, offer = e2ee.create_signed_key_offer(
            self.host_priv,
            node_id="host-node",
            room_code=real_code,
            expires_at=exp,
        )
        self.srv.rooms.create_room(
            code=real_code,
            code_format="6digit",
            expires_epoch=exp,
            creator_node_id="host-node",
            creator_ed25519_pub=self.host_pub,
            creator_x25519_pub=offer["x25519_pub"],
            offer_signature=offer["signature"],
            offer_expires_at=exp,
            display_name="Host Node",
            form_id="knight",
            endpoints=[{"kind": "lan", "host": "127.0.0.1", "port": self.srv.server_port, "url": self.base_url}],
        )
        self.assertTrue(self.srv.rooms.has_active_waiting_room())

        attacker_priv = e2ee.Ed25519PrivateKey.generate()
        # First 4 wrong attempts -> HTTP 404.
        for idx in range(4):
            wrong_code = f"10000{idx}"
            _, bad_offer = e2ee.create_signed_key_offer(
                attacker_priv,
                node_id="attacker",
                room_code=wrong_code,
                expires_at=exp,
            )
            with self.assertRaises(peer_transport.PeerHTTPError) as ctx:
                peer_transport.peer_signed_post(
                    self.base_url,
                    "/peer/pair/join",
                    {"code": wrong_code, "display_name": "Bad", "form": "traveler", "offer": bad_offer},
                    node_id="attacker",
                    ed25519_priv=attacker_priv,
                    allow_loopback=True,
                )
            self.assertEqual(ctx.exception.status, 404)
            self.assertTrue(self.srv.rooms.has_active_waiting_room())

        # 5th wrong attempt -> HTTP 429 and active room is destroyed!
        wrong5 = "100004"
        _, bad_offer5 = e2ee.create_signed_key_offer(
            attacker_priv,
            node_id="attacker",
            room_code=wrong5,
            expires_at=exp,
        )
        with self.assertRaises(peer_transport.PeerHTTPError) as ctx5:
            peer_transport.peer_signed_post(
                self.base_url,
                "/peer/pair/join",
                {"code": wrong5, "display_name": "Bad", "form": "traveler", "offer": bad_offer5},
                node_id="attacker",
                ed25519_priv=attacker_priv,
                allow_loopback=True,
            )
        self.assertEqual(ctx5.exception.status, 429)
        self.assertTrue(ctx5.exception.payload.get("destroyed"))
        self.assertFalse(self.srv.rooms.has_active_waiting_room())

        # Even guessing the real code afterwards fails with 404 (room destroyed) or 429 (per-IP rate limit).
        _, real_try = e2ee.create_signed_key_offer(
            attacker_priv,
            node_id="attacker",
            room_code=real_code,
            expires_at=exp,
        )
        with self.assertRaises(peer_transport.PeerHTTPError) as ctx_after:
            peer_transport.peer_signed_post(
                self.base_url,
                "/peer/pair/join",
                {"code": real_code, "display_name": "Late", "form": "traveler", "offer": real_try},
                node_id="attacker",
                ed25519_priv=attacker_priv,
                allow_loopback=True,
            )
        self.assertIn(ctx_after.exception.status, {404, 429})

    def test_udp_discovery_never_leaks_room_code_and_tolerates_bind_failure(self):
        secret_code = "947261"
        exp = int(time.time()) + 300
        _, offer = e2ee.create_signed_key_offer(
            self.host_priv,
            node_id="host-node",
            room_code=secret_code,
            expires_at=exp,
        )
        self.srv.rooms.create_room(
            code=secret_code,
            code_format="6digit",
            expires_epoch=exp,
            creator_node_id="host-node",
            creator_ed25519_pub=self.host_pub,
            creator_x25519_pub=offer["x25519_pub"],
            offer_signature=offer["signature"],
            offer_expires_at=exp,
            display_name="Host Node",
            form_id="knight",
            endpoints=[],
        )

        disc = peer_transport.LanDiscoveryService(
            node_id_fn=lambda: "host-node",
            peer_port_fn=lambda: self.srv.server_port,
            pair_open_fn=lambda: self.srv.rooms.has_active_waiting_room(),
            bind_host="127.0.0.1",
            port=0,
        )
        self.assertTrue(disc.start())
        try:
            self.assertTrue(disc.running)
            self.assertGreater(disc.bound_port, 0)

            # Raw UDP discover packet must never return room code or hash!
            probe_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                probe_sock.settimeout(1.5)
                probe_sock.sendto(
                    json.dumps(
                        {
                            "service": peer_transport.DISCOVERY_SERVICE_TAG,
                            "op": "discover",
                            "from_node": "joiner-node",
                        }
                    ).encode("utf-8"),
                    ("127.0.0.1", disc.bound_port),
                )
                raw_resp, _ = probe_sock.recvfrom(2048)
            finally:
                probe_sock.close()

            raw_text = raw_resp.decode("utf-8")
            self.assertNotIn(secret_code, raw_text)
            self.assertNotIn("code", raw_text.lower())
            self.assertNotIn("hash", raw_text.lower())
            parsed = json.loads(raw_text)
            self.assertEqual(parsed["service"], "avalon-pair-v1")
            self.assertEqual(parsed["node_id"], "host-node")
            self.assertEqual(parsed["peer_port"], self.srv.server_port)
            self.assertTrue(parsed["pair_open"])

            # High-level discover_lan_pairing_peers finds it on loopback.
            found = peer_transport.discover_lan_pairing_peers(
                local_node_id="joiner-node",
                local_lan_ips=[],
                discovery_port=disc.bound_port,
                timeout=0.8,
                include_loopback=True,
                only_pair_open=True,
            )
            self.assertEqual(len(found), 1)
            self.assertEqual(found[0]["node_id"], "host-node")
            self.assertEqual(found[0]["port"], self.srv.server_port)
        finally:
            disc.stop()

        # Bind failure must not raise and must set running=False cleanly.
        bad_disc = peer_transport.LanDiscoveryService(
            node_id_fn=lambda: "host-node",
            peer_port_fn=lambda: 8768,
            pair_open_fn=lambda: False,
            bind_host="203.0.113.199",  # unassignable non-local IP triggers OSError on bind
            port=0,
        )
        self.assertFalse(bad_disc.start())
        self.assertFalse(bad_disc.running)


class DualLiveNodeEndToEndPairingAndFallbackTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="avalon-e2e-pair-"))
        self.srv_a, self.th_a, self.url_a, self.tok_a, self.worker_tok_a = _start_relay_node(
            self.tmp / "node-a",
            node_id="avalon-win-a",
            display_name="Windows 节点 A",
            form_id="knight",
        )
        self.srv_b, self.th_b, self.url_b, self.tok_b, self.worker_tok_b = _start_relay_node(
            self.tmp / "node-b",
            node_id="avalon-linux-b",
            display_name="Linux 节点 B",
            form_id="traveler",
        )
        self.blind_hub: edge_relay.EdgeHub | None = None
        self.blind_relay = None
        self.blind_relay_th: threading.Thread | None = None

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
        if self.blind_relay is not None:
            try:
                self.blind_relay.shutdown()
            except Exception:
                pass
            try:
                self.blind_relay.server_close()
            except Exception:
                pass
        if self.blind_hub is not None:
            try:
                self.blind_hub.close()
            except Exception:
                pass
        for th in (self.th_a, self.th_b, self.blind_relay_th):
            if th is not None:
                th.join(timeout=3.0)
        _cleanup_dir(self.tmp)

    def _start_blind_relay(self) -> tuple[str, Path]:
        db_dir = self.tmp / "blind-relay"
        db_dir.mkdir(parents=True, exist_ok=True)
        self.blind_hub = edge_relay.EdgeHub(state_dir=db_dir)
        self.blind_relay = edge_relay.create_edge_server("127.0.0.1", 0, hub=self.blind_hub)
        self.blind_relay_th = threading.Thread(target=self.blind_relay.serve_forever, daemon=True)
        self.blind_relay_th.start()
        return f"http://127.0.0.1:{self.blind_relay.server_port}", db_dir / "edge_relay.sqlite"

    def test_network_readiness_and_edge_config_relay_profiles(self):
        # Owner GET /api/nodes/network returns exact frontend contract.
        st, net, _ = _http_json(f"{self.url_a}/api/nodes/network", token=self.tok_a)
        self.assertEqual(st, 200)
        for key in (
            "ok",
            "lan_ready",
            "lan_ips",
            "peer_port",
            "peer_server_running",
            "udp_discovery_running",
            "tailscale",
            "relay_profile",
            "official_rendezvous_url",
            "official_rendezvous_available",
            "rendezvous_url",
            "rendezvous_connected",
            "candidate_endpoints",
        ):
            self.assertIn(key, net, f"missing contract key {key}")
        self.assertTrue(net["ok"])
        self.assertTrue(net["peer_server_running"])
        self.assertEqual(net["peer_port"], self.srv_a.peer_server.server_port)
        self.assertEqual(net["relay_profile"], "direct_only")
        self.assertFalse(net["official_rendezvous_available"])
        for ts_key in ("installed", "online", "ip", "dns_name"):
            self.assertIn(ts_key, net["tailscale"])

        # Unauthenticated request rejected with 401; non-owner worker token rejected with 403.
        st_unauth, _, _ = _http_json(f"{self.url_a}/api/nodes/network")
        self.assertEqual(st_unauth, 401)
        st_worker, _, _ = _http_json(f"{self.url_a}/api/nodes/network", token=self.worker_tok_a)
        self.assertEqual(st_worker, 403)

        # Official public profile when AVALON_OFFICIAL_RENDEZVOUS_URL is configured.
        blind_url, _ = self._start_blind_relay()
        with mock.patch.dict(os.environ, {"AVALON_OFFICIAL_RENDEZVOUS_URL": blind_url}):
            st_cfg, cfg_get, _ = _http_json(f"{self.url_a}/api/edge/config", token=self.tok_a)
            self.assertEqual(st_cfg, 200)
            self.assertTrue(cfg_get["official_rendezvous_available"])
            self.assertEqual(cfg_get["official_rendezvous_url"], blind_url)

            st_post, cfg_saved, _ = _http_json(
                f"{self.url_a}/api/edge/config",
                method="POST",
                payload={"relay_profile": "official_public", "enabled": True},
                token=self.tok_a,
            )
            self.assertEqual(st_post, 200)
            self.assertEqual(cfg_saved["relay_profile"], "official_public")
            self.assertEqual(cfg_saved["rendezvous_url"], blind_url)
            self.assertIsNotNone(self.srv_a.rendezvous_worker)
            self.assertTrue(self.srv_a.rendezvous_worker.is_running)

            # Switch back to direct_only -> hot-stops RendezvousWorker!
            st_off, cfg_off, _ = _http_json(
                f"{self.url_a}/api/edge/config",
                method="POST",
                payload={"relay_profile": "direct_only", "rendezvous_url": "", "enabled": False},
                token=self.tok_a,
            )
            self.assertEqual(st_off, 200)
            self.assertEqual(cfg_off["relay_profile"], "direct_only")
            self.assertEqual(cfg_off["rendezvous_url"], "")
            self.assertIsNone(self.srv_a.rendezvous_worker)

    def test_tampered_pair_key_ed25519_pub_rejected_as_mitm(self):
        # Node A opens direct room.
        st_start, start_res, _ = _http_json(
            f"{self.url_a}/api/nodes/pair/start",
            method="POST",
            payload={"code_format": "6digit", "ttl_seconds": 300},
            token=self.tok_a,
        )
        self.assertEqual(st_start, 200)
        decoded = node_federation.decode_pair_key(start_res["pair_key"], allow_loopback=True)

        # Tamper ed25519_pub in pair_key to a different key while keeping Node A's endpoint & code.
        other_pub = e2ee.identity_public_hex(e2ee.Ed25519PrivateKey.generate())
        tampered_key = node_federation.encode_pair_key(
            code=decoded["code"],
            node_id=decoded["node_id"],
            display_name=decoded["display_name"],
            ed25519_pub=other_pub,
            eps=decoded["eps"],
            rv="",
            exp=decoded["exp"],
        )

        # Node B attempts join with tampered key -> must reject with HTTP 403!
        st_join, join_res, _ = _http_json(
            f"{self.url_b}/api/nodes/pair/join",
            method="POST",
            payload={"input": tampered_key},
            token=self.tok_b,
        )
        self.assertEqual(st_join, 403)
        self.assertIn("中间人", str(join_res.get("error", "")))

    def test_full_lan_direct_pairing_heartbeat_ping_command_and_e2ee_relay_fallback(self):
        # Attach a deterministic local Saber command handler on Node B.
        def _fake_b_saber(cmd_payload: dict) -> dict:
            return {
                "reply": f"NodeB-Saber-ACK:{cmd_payload.get('prompt', '')}",
                "scope": cmd_payload.get("scope", "demo"),
            }

        self.srv_b.local_saber_command_handler = _fake_b_saber

        # 1. Node A starts direct pairing WITHOUT any rendezvous_url.
        st_start, start_res, _ = _http_json(
            f"{self.url_a}/api/nodes/pair/start",
            method="POST",
            payload={"code_format": "6digit", "ttl_seconds": 300},
            token=self.tok_a,
        )
        self.assertEqual(st_start, 200, start_res)
        self.assertTrue(start_res["ok"])
        self.assertEqual(start_res["mode"], "direct")
        self.assertEqual(start_res["rendezvous_url"], "")
        self.assertTrue(start_res["pair_key"].startswith("avalon-pair://v1/"))
        code = start_res["code"]
        self.assertEqual(len(code), 6)

        # 2. Node B joins with full pair_key (also sending code like web/app.js does).
        st_join, join_res, _ = _http_json(
            f"{self.url_b}/api/nodes/pair/join",
            method="POST",
            payload={"input": start_res["pair_key"], "code": code},
            token=self.tok_b,
        )
        self.assertEqual(st_join, 200, join_res)
        self.assertTrue(join_res["ok"])
        self.assertEqual(join_res["transport_used"], "lan_direct")
        self.assertTrue(join_res["sas_fingerprint"])
        sas_b = join_res["sas_fingerprint"]

        # 3. Node A checks status -> sees peer_joined & identical SAS fingerprint.
        st_status, status_res, _ = _http_json(
            f"{self.url_a}/api/nodes/pair/status?code={code}",
            token=self.tok_a,
        )
        self.assertEqual(st_status, 200, status_res)
        self.assertEqual(status_res["status"], "peer_joined")
        self.assertEqual(status_res["sas_fingerprint"], sas_b)

        # 4. Both nodes confirm pairing (declaring owner_self for cross-device Saber commands) -> derives bidirectional HKDF keys & triggers first E2EE heartbeat!
        st_ca, conf_a, _ = _http_json(
            f"{self.url_a}/api/nodes/pair/confirm",
            method="POST",
            payload={"code": code, "trust_tier": "owner_self"},
            token=self.tok_a,
        )
        self.assertEqual(st_ca, 200, conf_a)
        st_cb, conf_b, _ = _http_json(
            f"{self.url_b}/api/nodes/pair/confirm",
            method="POST",
            payload={"code": code, "trust_tier": "owner_self"},
            token=self.tok_b,
        )
        self.assertEqual(st_cb, 200, conf_b)
        self.assertEqual(conf_b["status"], "confirmed")
        self.assertEqual(conf_b["active_transport"], "lan_direct")

        # Verify both sides have persisted E2EE sessions and online peer records.
        self.assertIsNotNone(e2ee.load_e2ee_session(self.srv_a.state, "avalon-linux-b"))
        self.assertIsNotNone(e2ee.load_e2ee_session(self.srv_b.state, "avalon-win-a"))

        # Wait briefly for immediate post-confirm heartbeat to settle.
        time.sleep(0.25)
        st_nodes, nodes_a, _ = _http_json(f"{self.url_a}/api/nodes", token=self.tok_a)
        self.assertEqual(st_nodes, 200)
        peer_b_row = next((n for n in nodes_a["nodes"] if n["node_id"] == "avalon-linux-b"), None)
        self.assertIsNotNone(peer_b_row)
        self.assertEqual(peer_b_row["status"], "online")
        self.assertEqual(peer_b_row["active_transport"], "lan_direct")
        self.assertGreater(peer_b_row["last_seen"], 0)

        # 5. LAN Direct E2EE Ping with Ed25519 signature verification!
        st_ping, ping_res, _ = _http_json(
            f"{self.url_a}/api/nodes/avalon-linux-b/command",
            method="POST",
            payload={"kind": "ping", "prompt": "lan-direct-ping-check", "wait_seconds": 5},
            token=self.tok_a,
        )
        self.assertEqual(st_ping, 200, ping_res)
        self.assertTrue(ping_res["ok"])
        self.assertEqual(ping_res["status"], "replied")
        self.assertEqual(ping_res["active_transport"], "lan_direct")
        self.assertTrue(ping_res["verified_signature"])
        self.assertGreaterEqual(ping_res["latency_ms"], 0)
        self.assertTrue(ping_res["reply"]["pong"])
        self.assertEqual(ping_res["reply"]["echo"], "lan-direct-ping-check")

        # 6. LAN Direct normal Saber command with signed receipt!
        st_cmd, cmd_res, _ = _http_json(
            f"{self.url_a}/api/nodes/avalon-linux-b/command",
            method="POST",
            payload={"prompt": "audit-repo-v34", "wait_seconds": 5},
            token=self.tok_a,
        )
        self.assertEqual(st_cmd, 200, cmd_res)
        self.assertTrue(cmd_res["ok"])
        self.assertEqual(cmd_res["status"], "replied")
        self.assertEqual(cmd_res["active_transport"], "lan_direct")
        self.assertTrue(cmd_res["verified_signature"])
        self.assertEqual(cmd_res["reply"]["reply"], "NodeB-Saber-ACK:audit-repo-v34")

        # 7. Disconnect BOTH direct peer endpoints -> auto-fallback to Tier 3 e2ee_relay blind relay!
        blind_url, blind_db_path = self._start_blind_relay()
        self.srv_a.peer_server.stop_background()
        self.srv_b.peer_server.stop_background()

        # Hot-configure custom blind relay on both Node A and Node B via /api/edge/config.
        for base_u, tok in ((self.url_a, self.tok_a), (self.url_b, self.tok_b)):
            st_c, res_c, _ = _http_json(
                f"{base_u}/api/edge/config",
                method="POST",
                payload={"relay_profile": "custom", "rendezvous_url": blind_url, "enabled": True},
                token=tok,
            )
            self.assertEqual(st_c, 200, res_c)
            self.assertEqual(res_c["relay_profile"], "custom")
            self.assertEqual(res_c["rendezvous_url"], blind_url)

        # Wait for both RendezvousWorkers to register with blind relay.
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if (
                self.srv_a.rendezvous_worker
                and self.srv_a.rendezvous_worker.is_running
                and self.srv_b.rendezvous_worker
                and self.srv_b.rendezvous_worker.is_running
            ):
                break
            time.sleep(0.05)
        time.sleep(0.25)

        # Send E2EE ping from A -> B: LAN direct fails -> automatically falls back to e2ee_relay!
        secret_ping_marker = "ZERO_PLAINTEXT_RELAY_PING_9921"
        st_rping, rping_res, _ = _http_json(
            f"{self.url_a}/api/nodes/avalon-linux-b/command",
            method="POST",
            payload={"kind": "ping", "prompt": secret_ping_marker, "wait_seconds": 8},
            token=self.tok_a,
        )
        self.assertEqual(st_rping, 200, rping_res)
        self.assertTrue(rping_res["ok"])
        self.assertEqual(rping_res["status"], "replied")
        self.assertEqual(rping_res["active_transport"], "e2ee_relay")
        self.assertTrue(rping_res["verified_signature"])
        self.assertTrue(rping_res["reply"]["pong"])
        self.assertEqual(rping_res["reply"]["echo"], secret_ping_marker)
        self.assertEqual(rping_res["reply"]["transport"], "e2ee_relay")

        # Send normal command over e2ee_relay -> signed receipt arrives end-to-end!
        secret_cmd_marker = "sample-command-" + secrets.token_hex(8)
        st_rcmd, rcmd_res, _ = _http_json(
            f"{self.url_a}/api/nodes/avalon-linux-b/command",
            method="POST",
            payload={"prompt": secret_cmd_marker, "wait_seconds": 8},
            token=self.tok_a,
        )
        self.assertEqual(st_rcmd, 200, rcmd_res)
        self.assertTrue(rcmd_res["ok"])
        self.assertEqual(rcmd_res["status"], "replied")
        self.assertEqual(rcmd_res["active_transport"], "e2ee_relay")
        self.assertTrue(rcmd_res["verified_signature"])
        self.assertEqual(rcmd_res["reply"]["reply"], f"NodeB-Saber-ACK:{secret_cmd_marker}")

        # Verify blind relay SQLite DB contains ZERO plaintext of our ping or command payloads!
        raw_db_bytes = blind_db_path.read_bytes()
        self.assertNotIn(secret_ping_marker.encode("utf-8"), raw_db_bytes)
        self.assertNotIn(secret_cmd_marker.encode("utf-8"), raw_db_bytes)
        self.assertNotIn(b"NodeB-Saber-ACK", raw_db_bytes)

    def test_short_6digit_code_zero_config_lan_pairing_via_udp_discovery(self):
        # Start a loopback LanDiscoveryService for Node A on an ephemeral UDP port.
        disc_a = peer_transport.LanDiscoveryService(
            node_id_fn=lambda: "avalon-win-a",
            peer_port_fn=lambda: self.srv_a.peer_server.server_port,
            pair_open_fn=lambda: self.srv_a.peer_server.rooms.has_active_waiting_room(),
            bind_host="127.0.0.1",
            port=0,
        )
        self.assertTrue(disc_a.start())
        try:
            self.srv_b.lan_discovery_port_override = disc_a.bound_port

            # Node A starts pairing (direct only, no relay URL).
            st_s, start_res, _ = _http_json(
                f"{self.url_a}/api/nodes/pair/start",
                method="POST",
                payload={"code_format": "6digit", "ttl_seconds": 300},
                token=self.tok_a,
            )
            self.assertEqual(st_s, 200)
            short_code = start_res["code"]

            # Node B joins using ONLY the 6-digit short code (no pair_key, no rendezvous_url)!
            st_j, join_res, _ = _http_json(
                f"{self.url_b}/api/nodes/pair/join",
                method="POST",
                payload={"input": short_code},
                token=self.tok_b,
            )
            self.assertEqual(st_j, 200, join_res)
            self.assertTrue(join_res["ok"])
            self.assertEqual(join_res["transport_used"], "lan_direct")
            self.assertEqual(join_res["peer"]["node_id"], "avalon-win-a")
            self.assertTrue(join_res["sas_fingerprint"])
        finally:
            disc_a.stop()

    def test_pair_start_fast_fallback_on_offline_saved_relay_and_aborted_connection_silence(self):
        # 1. Start a black-hole TCP listener that accepts connections and stalls without replying.
        stall_stop = threading.Event()
        stall_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        stall_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        stall_sock.bind(("127.0.0.1", 0))
        stall_port = stall_sock.getsockname()[1]
        stall_sock.listen(4)
        stall_sock.settimeout(0.2)
        accepted_conns: list[socket.socket] = []

        def _stall_loop() -> None:
            while not stall_stop.is_set():
                try:
                    conn, _ = stall_sock.accept()
                    accepted_conns.append(conn)
                except socket.timeout:
                    continue
                except OSError:
                    break

        stall_th = threading.Thread(target=_stall_loop, daemon=True)
        stall_th.start()
        try:
            # Persist unresponsive saved relay in Node A's edge-config.json.
            edge_client.write_edge_config(
                self.srv_a.state,
                rendezvous_url=f"http://127.0.0.1:{stall_port}",
                relay_profile="custom",
                enabled=True,
            )

            # POST /api/nodes/pair/start {} must fall back to direct mode in <= 2s (never 10s!).
            t0 = time.monotonic()
            st_s, start_res, _ = _http_json(
                f"{self.url_a}/api/nodes/pair/start",
                method="POST",
                payload={},
                token=self.tok_a,
                timeout=5.0,
            )
            elapsed = time.monotonic() - t0
            self.assertEqual(st_s, 200, start_res)
            self.assertTrue(start_res["ok"])
            self.assertEqual(start_res["mode"], "direct")
            self.assertEqual(start_res["rendezvous_url"], "")
            self.assertEqual(
                start_res.get("relay_warning"),
                "盲中继当前不可达，已自动生成局域网/Tailscale 直连钥匙",
            )
            self.assertTrue(start_res["pair_key"].startswith("avalon-pair://v1/"))
            self.assertLess(elapsed, 4.5, f"pair/start fallback took too long: {elapsed:.2f}s")

            # Explicit offline rendezvous_url with live local peer_srv must ALSO fall back within ~2s with relay_warning!
            t_exp = time.monotonic()
            st_exp, exp_res, _ = _http_json(
                f"{self.url_a}/api/nodes/pair/start",
                method="POST",
                payload={"rendezvous_url": f"http://127.0.0.1:{stall_port}"},
                token=self.tok_a,
                timeout=5.0,
            )
            elapsed_exp = time.monotonic() - t_exp
            self.assertEqual(st_exp, 200, exp_res)
            self.assertTrue(exp_res["ok"])
            self.assertEqual(exp_res["mode"], "direct")
            self.assertEqual(exp_res["rendezvous_url"], "")
            self.assertEqual(
                exp_res.get("relay_warning"),
                "盲中继当前不可达，已自动生成局域网/Tailscale 直连钥匙",
            )
            self.assertTrue(exp_res["pair_key"].startswith("avalon-pair://v1/"))
            self.assertLess(elapsed_exp, 4.5, f"explicit offline rv fallback took too long: {elapsed_exp:.2f}s")

            # Explicit relay_only=True with offline relay must return 502 instead of falling back to direct.
            st_ro, ro_res, _ = _http_json(
                f"{self.url_a}/api/nodes/pair/start",
                method="POST",
                payload={"rendezvous_url": "http://127.0.0.1:1", "relay_only": True},
                token=self.tok_a,
                timeout=5.0,
            )
            self.assertEqual(st_ro, 502, ro_res)

            # Subsequent /api/nodes/pair/status poll for this direct session must NOT re-probe the dead saved relay.
            t1 = time.monotonic()
            st_p, status_res, _ = _http_json(
                f"{self.url_a}/api/nodes/pair/status?code={start_res['code']}",
                token=self.tok_a,
                timeout=3.0,
            )
            poll_elapsed = time.monotonic() - t1
            self.assertEqual(st_p, 200, status_res)
            self.assertEqual(status_res["status"], "waiting_peer")
            self.assertLess(poll_elapsed, 1.5, f"direct pair/status stalled: {poll_elapsed:.2f}s")
        finally:
            stall_stop.set()
            try:
                stall_sock.close()
            except OSError:
                pass
            for c in accepted_conns:
                try:
                    c.close()
                except OSError:
                    pass
            stall_th.join(timeout=2.0)

        # 2. Verify Handler.run_request silently swallows Windows ConnectionAbortedError (WinError 10053)
        # without logging "HTTP handler failed" or calling self.reply(500, ...).
        from contextlib import redirect_stdout

        fake_handler = server.Handler.__new__(server.Handler)
        replied: list[tuple[int, object]] = []
        fake_handler.dispatch = mock.MagicMock(side_effect=ConnectionAbortedError(10053, "aborted"))
        fake_handler.reply = mock.MagicMock(side_effect=lambda st, body, **kw: replied.append((st, body)))
        stdout_buf = io.StringIO()
        with redirect_stdout(stdout_buf):
            fake_handler.run_request("POST")
        self.assertEqual(replied, [])
        self.assertEqual(stdout_buf.getvalue(), "")

        # Also verify Fault -> _safe_reply swallows ConnectionAbortedError cleanly.
        fake_handler2 = server.Handler.__new__(server.Handler)
        fake_handler2.dispatch = mock.MagicMock(side_effect=Fault(400, "bad req"))
        fake_handler2.reply = mock.MagicMock(side_effect=ConnectionAbortedError(10053, "aborted"))
        stdout_buf2 = io.StringIO()
        with redirect_stdout(stdout_buf2):
            fake_handler2.run_request("POST")
        self.assertEqual(stdout_buf2.getvalue(), "")

    def test_multi_candidate_virtual_bridges_skipped_fast_and_slow_node_command_succeeds(self):
        # 1. Pair Node A <-> Node B over LAN direct.
        st_s, start_res, _ = _http_json(
            f"{self.url_a}/api/nodes/pair/start",
            method="POST",
            payload={"code_format": "6digit", "ttl_seconds": 300},
            token=self.tok_a,
        )
        self.assertEqual(st_s, 200, start_res)
        code = start_res["code"]

        st_j, join_res, _ = _http_json(
            f"{self.url_b}/api/nodes/pair/join",
            method="POST",
            payload={"input": start_res["pair_key"]},
            token=self.tok_b,
        )
        self.assertEqual(st_j, 200, join_res)
        st_ca, _, _ = _http_json(
            f"{self.url_a}/api/nodes/pair/confirm",
            method="POST",
            payload={"code": code, "trust_tier": "owner_self"},
            token=self.tok_a,
        )
        st_cb, _, _ = _http_json(
            f"{self.url_b}/api/nodes/pair/confirm",
            method="POST",
            payload={"code": code, "trust_tier": "owner_self"},
            token=self.tok_b,
        )
        self.assertEqual(st_ca, 200)
        self.assertEqual(st_cb, 200)

        # 2. Overwrite Node B's candidate_endpoints on Node A so 3 unreachable Docker virtual bridges
        # come BEFORE Node B's real reachable endpoint (mimicking Linux multi-bridge host).
        real_b_port = self.srv_b.peer_server.server_port
        real_b_url = f"http://127.0.0.1:{real_b_port}"
        poisoned_eps = [
            {"kind": "lan", "host": "172.17.0.1", "port": 8768, "url": "http://172.17.0.1:8768"},
            {"kind": "lan", "host": "172.18.0.1", "port": 8768, "url": "http://172.18.0.1:8768"},
            {"kind": "lan", "host": "172.20.0.1", "port": 8768, "url": "http://172.20.0.1:8768"},
            {"kind": "lan", "host": "127.0.0.1", "port": real_b_port, "url": real_b_url},
        ]
        self.srv_a.node_federation.update_node_transport(
            "avalon-linux-b",
            node_federation.TRANSPORT_LAN_DIRECT,
            candidate_endpoints=poisoned_eps,
        )
        # Clear any cached last_good_url from confirm heartbeat so sorting is genuinely tested from scratch!
        self.srv_a.node_transport._last_good_urls.clear()
        cache_file = self.srv_a.state / peer_transport.LAST_GOOD_ENDPOINTS_FILE
        if cache_file.exists():
            cache_file.unlink()

        t_ping = time.monotonic()
        st_ping, ping_res, _ = _http_json(
            f"{self.url_a}/api/nodes/avalon-linux-b/command",
            method="POST",
            payload={"kind": "ping", "prompt": "fast-skip-virtual", "wait_seconds": 5},
            token=self.tok_a,
        )
        ping_elapsed = time.monotonic() - t_ping
        self.assertEqual(st_ping, 200, ping_res)
        self.assertTrue(ping_res["ok"])
        self.assertEqual(ping_res["status"], "replied")
        self.assertEqual(ping_res["active_transport"], "lan_direct")
        self.assertTrue(ping_res["verified_signature"])
        # Must NOT burn 3 x 1.5s = 4.5s on Docker bridges!
        self.assertLess(ping_elapsed, 1.5, f"ping should prioritize real LAN over virtual bridges: {ping_elapsed:.2f}s")
        # Persisted last_good_url must now point directly to real_b_url.
        self.assertEqual(peer_transport.get_last_good_endpoint(self.srv_a.state, "avalon-linux-b"), real_b_url)

        # 3. Simulate a slow real node_command (2.5s > 1.5s LAN_DIRECT_TIMEOUT and > 0.6s lan_timeout) on Node B!
        def _slow_saber_handler(cmd_payload: dict) -> dict:
            time.sleep(2.5)
            return {"reply": f"SLOW_SABER_OK:{cmd_payload.get('prompt', '')}"}

        self.srv_b.local_saber_command_handler = _slow_saber_handler
        t_cmd = time.monotonic()
        st_cmd, cmd_res, _ = _http_json(
            f"{self.url_a}/api/nodes/avalon-linux-b/command",
            method="POST",
            payload={"prompt": "deep-audit-query", "wait_seconds": 10},
            token=self.tok_a,
            timeout=15.0,
        )
        cmd_elapsed = time.monotonic() - t_cmd
        self.assertEqual(st_cmd, 200, cmd_res)
        self.assertTrue(cmd_res["ok"])
        self.assertEqual(cmd_res["status"], "replied")
        self.assertEqual(cmd_res["active_transport"], "lan_direct")
        self.assertTrue(cmd_res["verified_signature"])
        self.assertEqual(cmd_res["reply"]["reply"], "SLOW_SABER_OK:deep-audit-query")
        self.assertGreaterEqual(cmd_elapsed, 2.3)


class StaticMimeManifestAndServiceCliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="avalon-mime-"))
        self.srv, self.th, self.url, self.tok, _ = _start_relay_node(
            self.tmp / "state",
            node_id="mime-check-node",
            display_name="MIME Node",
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

    def test_explicit_static_mime_types_and_dynamic_manifest_availability(self):
        checks = [
            ("/", "text/html"),
            ("/app.js", "application/javascript"),
            ("/style.css", "text/css"),
            ("/mark.svg", "image/svg+xml"),
            ("/brand/avalon-star.svg", "image/svg+xml"),
            ("/brand/fonts/InterVariable.woff2", "font/woff2"),
        ]
        for path, expected_prefix in checks:
            st, body, hdrs = _http_raw(f"{self.url}{path}")
            self.assertEqual(st, 200, f"{path} expected 200, got {st}")
            self.assertGreater(len(body), 0)
            ctype = hdrs.get("Content-Type") or hdrs.get("content-type") or ""
            self.assertTrue(
                ctype.lower().startswith(expected_prefix),
                f"{path} Content-Type {ctype!r} should start with {expected_prefix!r}",
            )

        # Static allowlist includes Phase 2 composer mascot script.
        self.assertEqual(server.STATIC.get("/composer-mascot.js"), "composer-mascot.js")

        # Strict CSP permits Tauri v2 loopback IPC (`ipc:` and `http://ipc.localhost`) on both standard and SSE responses.
        _, _, hdrs_root = _http_raw(f"{self.url}/")
        csp_root = hdrs_root.get("Content-Security-Policy") or hdrs_root.get("content-security-policy") or ""
        for directive in (
            "default-src 'self'",
            "connect-src 'self' ipc: http://ipc.localhost",
            "object-src 'none'",
            "base-uri 'none'",
            "frame-ancestors 'none'",
            "form-action 'self'",
        ):
            self.assertIn(directive, csp_root)

        sse_req = urlrequest.Request(
            f"{self.url}/api/events/stream?once=1",
            headers={"Authorization": f"Bearer {self.tok}"},
            method="GET",
        )
        with closing(urlrequest.build_opener(urlrequest.ProxyHandler({})).open(sse_req, timeout=5.0)) as sse_resp:
            csp_sse = sse_resp.headers.get("Content-Security-Policy") or ""
            self.assertIn("default-src 'self'", csp_sse)
            self.assertIn("connect-src 'self' ipc: http://ipc.localhost", csp_sse)

        # Dynamic /brand/asset-manifest.json availability injection.
        st_m, manifest, hdrs_m = _http_json(f"{self.url}/brand/asset-manifest.json")
        self.assertEqual(st_m, 200)
        ctype_m = hdrs_m.get("Content-Type") or hdrs_m.get("content-type") or ""
        self.assertTrue(ctype_m.lower().startswith("application/json"))

        # Symbols & locked OFL fonts exist on disk -> available == True.
        symbols_by_id = {item["id"]: item for item in manifest.get("symbols", [])}
        self.assertTrue(symbols_by_id["avalon-star"]["available"])
        self.assertTrue(symbols_by_id["web-mark"]["available"])

        fonts_by_id = {item["id"]: item for item in manifest.get("typography_assets", [])}
        self.assertTrue(fonts_by_id["inter-variable"]["available"])
        self.assertTrue(fonts_by_id["jetbrains-mono-variable"]["available"])

        # In the source edition, the neutral images are generated at request time.
        repo_root = Path(__file__).resolve().parent.parent
        self.assertEqual(manifest["brand_assets_mode"], "minimal")
        for section in ("character_assets", "scene_assets"):
            self.assertTrue(manifest[section])
            for item in manifest[section]:
                self.assertFalse((repo_root / item["path"]).exists())
                self.assertIs(item["minimal_fallback"], True)
                for key, flag in (("web_url", "available"), ("depth_url", "depth_available")):
                    if key == "depth_url" and not item.get(key):
                        continue
                    path = item[key]
                    expected = server.minimal_brand_fallback(path)
                    self.assertIsNotNone(expected, path)
                    self.assertIs(item[flag], True, path)
                    status, payload, headers = _http_raw(f"{self.url}{path}")
                    self.assertEqual(status, 200, path)
                    self.assertEqual(payload, expected[0], path)
                    mime = headers.get("Content-Type") or headers.get("content-type") or ""
                    self.assertEqual(mime.split(";")[0], "image/svg+xml", path)
                    self.assertNotIn(b"<script", payload.lower())

        # Live2D/Spine backends carry available boolean.
        backends = {b["id"]: b for b in manifest.get("avatar_pipeline", {}).get("backends", [])}
        self.assertIn("available", backends["live2d-cubism"])
        self.assertIsInstance(backends["live2d-cubism"]["available"], bool)
        self.assertIn("available", backends["spine-skeleton"])
        self.assertIsInstance(backends["spine-skeleton"]["available"], bool)

    def test_service_cli_peer_port_and_no_lan_peer_arguments(self):
        st_dir = self.tmp / "st"
        cat_path = self.tmp / "catalog.json"
        cat_path.write_text('{"projects":[]}', encoding="utf-8")

        args_default = Namespace(
            state=st_dir,
            catalog=cat_path,
            port=8765,
            peer_port=8768,
            no_lan_peer=False,
            pair=False,
            worker=[],
            worker_catalog=[],
            feishu_config=None,
        )
        argv_default = service.build_service_argv(args_default)
        self.assertNotIn("--peer-port", argv_default)
        self.assertNotIn("--no-lan-peer", argv_default)

        # Custom peer port and --no-lan-peer roundtrip through build_service_argv and render_unit.
        args_custom = Namespace(
            state=st_dir,
            catalog=cat_path,
            port=8765,
            peer_port=9768,
            no_lan_peer=True,
            pair=False,
            worker=[],
            worker_catalog=[],
            feishu_config=None,
        )
        argv_custom = service.build_service_argv(args_custom)
        self.assertIn("--peer-port", argv_custom)
        self.assertIn("9768", argv_custom)
        self.assertIn("--no-lan-peer", argv_custom)
        unit = service.render_unit(args_custom)
        self.assertIn('"--peer-port"', unit)
        self.assertIn('"9768"', unit)
        self.assertIn('"--no-lan-peer"', unit)

        # Colliding --port and --peer-port rejected by service.main validation.
        with self.assertRaises(SystemExit):
            service.main(["run", "--state", str(st_dir), "--port", "8768", "--peer-port", "8768"])

    def test_tailscale_probe_json_and_socket_fallback(self):
        fake_proc = mock.MagicMock()
        fake_proc.returncode = 0
        fake_proc.stdout = json.dumps(
            {
                "BackendState": "Running",
                "TailscaleIPs": ["100.64.0.77", "2001:db8::1"],
                "Self": {
                    "DNSName": "avalon-win.example.test.",
                    "TailscaleIPs": ["100.64.0.77"],
                    "Online": True,
                },
            }
        ).encode("utf-8")
        with mock.patch.object(node_federation, "_find_tailscale_cli", return_value="tailscale"), mock.patch(
            "subprocess.run", return_value=fake_proc
        ) as run_mock:
            ts = node_federation.probe_tailscale_status(timeout=1.5)
            self.assertTrue(ts["installed"])
            self.assertTrue(ts["online"])
            self.assertEqual(ts["ip"], "100.64.0.77")
            self.assertEqual(ts["dns_name"], "avalon-win.example.test")
            self.assertLessEqual(run_mock.call_args.kwargs.get("timeout", 99), 1.5)

        # Fallback to socket-enumerated 100.64.0.0/10 when CLI is absent.
        with mock.patch.object(node_federation, "_find_tailscale_cli", return_value=None), mock.patch.object(
            node_federation,
            "enumerate_local_ipv4_addresses",
            return_value=[{"ip": "100.64.0.91", "kind": "tailscale"}],
        ):
            ts_fb = node_federation.probe_tailscale_status(timeout=1.5)
            self.assertFalse(ts_fb["installed"])
            self.assertTrue(ts_fb["online"])
            self.assertEqual(ts_fb["ip"], "100.64.0.91")
            self.assertEqual(ts_fb["dns_name"], "")


if __name__ == "__main__":
    unittest.main()
