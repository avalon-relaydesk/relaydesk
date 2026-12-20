"""Comprehensive unit + live loopback integration tests for Avalon v3.3 Pillar 1:
Official Rendezvous & E2EE Blind Relay Server (`desk/e2ee.py`, `desk/edge_relay.py`,
`desk/edge_client.py`, `desk/node_federation.py`, `desk/service.py`, `desk/server.py`,
`Dockerfile`, `docker-compose.yml`).
"""
from __future__ import annotations

from argparse import Namespace
from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib import error, request

from desk import admin, e2ee, edge_client, edge_relay, node_federation, server as relay_server
from desk.service import components, render_unit


REPO_ROOT = Path(__file__).resolve().parents[1]
SAS_PATTERN = re.compile(r"^\d{3}-\d{3} · [0-9A-F]{4}-[0-9A-F]{4}$")


def _http_json(
    url: str,
    *,
    method: str = "GET",
    body: dict | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict]:
    opener = request.build_opener(request.ProxyHandler({}))
    req_headers = {"Accept": "application/json"}
    if headers:
        req_headers.update(headers)
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req_headers["Content-Type"] = "application/json"
    req = request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with opener.open(req, timeout=15.0) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else {}
    except error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        exc.close()
        try:
            parsed = json.loads(raw) if raw else {}
        except ValueError:
            parsed = {"raw": raw}
        return exc.code, parsed


class E2EECryptoTests(unittest.TestCase):
    def test_identity_key_persistence_permissions_and_no_pynacl_required(self):
        with tempfile.TemporaryDirectory(prefix="v33-e2ee-key-") as tmp:
            state = Path(tmp) / "state"
            # Verify e2ee works even when PyNaCl (`nacl`) is completely absent.
            with patch.dict(sys.modules, {"nacl": None, "nacl.bindings": None}):
                priv1 = e2ee.load_or_create_identity_key(state)
                pub1 = e2ee.identity_public_hex(priv1)
                self.assertEqual(len(pub1), 64)
                key_path = state / "node_federation.key"
                self.assertTrue(key_path.is_file())
                raw = key_path.read_bytes()
                self.assertEqual(len(raw), 64)
                self.assertRegex(raw.decode("ascii"), r"^[0-9a-f]{64}$")
                if os.name == "posix":
                    mode = stat.S_IMODE(key_path.stat().st_mode)
                    self.assertEqual(mode, 0o600)

                # Reload returns identical identity key.
                priv2 = e2ee.load_or_create_identity_key(state)
                self.assertEqual(e2ee.identity_public_hex(priv2), pub1)

                # Symlink refusal (skip symlink creation cleanly on Windows without symlink privilege).
                sym_state = Path(tmp) / "sym"
                sym_state.mkdir()
                try:
                    (sym_state / "node_federation.key").symlink_to(key_path)
                except OSError as exc:
                    if getattr(exc, "winerror", None) == 1314:
                        pass
                    else:
                        raise
                else:
                    with self.assertRaises(e2ee.E2EEError):
                        e2ee.load_or_create_identity_key(sym_state)

    def test_signed_x25519_handshake_mitm_rejection_hkdf_and_sas(self):
        with tempfile.TemporaryDirectory(prefix="v33-handshake-") as tmp:
            ed_a = e2ee.load_or_create_identity_key(Path(tmp) / "a")
            ed_b = e2ee.load_or_create_identity_key(Path(tmp) / "b")
            pub_a = e2ee.identity_public_hex(ed_a)
            pub_b = e2ee.identity_public_hex(ed_b)
            room = "482917"
            exp = int(time.time()) + 300

            x_a_priv, offer_a = e2ee.create_signed_key_offer(ed_a, node_id="node-a", room_code=room, expires_at=exp)
            x_b_priv, offer_b = e2ee.create_signed_key_offer(ed_b, node_id="node-b", room_code=room, expires_at=exp)

            ver_a = e2ee.verify_signed_key_offer(offer_a, expected_room_code=room, expected_node_id="node-a")
            ver_b = e2ee.verify_signed_key_offer(offer_b, expected_room_code=room, expected_node_id="node-b")
            self.assertEqual(ver_a["x25519_pub"], offer_a["x25519_pub"])
            self.assertEqual(ver_b["x25519_pub"], offer_b["x25519_pub"])

            # MITM attacks: swapping x25519_pub, room_code, node_id, or expired timestamp MUST fail!
            _, mitm_x_pub = e2ee.generate_ephemeral_x25519()
            tampered_x = dict(offer_a, x25519_pub=mitm_x_pub)
            with self.assertRaises(e2ee.SignatureError):
                e2ee.verify_signed_key_offer(tampered_x, expected_room_code=room)

            tampered_room = dict(offer_a, room_code="999999")
            with self.assertRaises(e2ee.SignatureError):
                e2ee.verify_signed_key_offer(tampered_room, expected_room_code="999999")

            tampered_node = dict(offer_a, node_id="evil-node")
            with self.assertRaises(e2ee.SignatureError):
                e2ee.verify_signed_key_offer(tampered_node, expected_room_code=room)

            _, expired_offer = e2ee.create_signed_key_offer(
                ed_a, node_id="node-a", room_code=room, expires_at=int(time.time()) - 10
            )
            with self.assertRaises(e2ee.SignatureError):
                e2ee.verify_signed_key_offer(expired_offer, expected_room_code=room)

            # Low-order all-zero X25519 point rejected.
            with self.assertRaises(e2ee.E2EEError):
                e2ee.validate_x25519_pub_hex("00" * 32)

            # Directional HKDF-SHA256: A.tx == B.rx, A.rx == B.tx, A.tx != A.rx.
            tx_a, rx_a = e2ee.derive_directional_keys(
                x_a_priv, offer_b["x25519_pub"], my_ed25519_pub_hex=pub_a, peer_ed25519_pub_hex=pub_b, room_code=room
            )
            tx_b, rx_b = e2ee.derive_directional_keys(
                x_b_priv, offer_a["x25519_pub"], my_ed25519_pub_hex=pub_b, peer_ed25519_pub_hex=pub_a, room_code=room
            )
            self.assertEqual(tx_a, rx_b)
            self.assertEqual(rx_a, tx_b)
            self.assertNotEqual(tx_a, rx_a)
            self.assertEqual(len(tx_a), 32)

            # Different room_code changes derived keys.
            tx_a_other, _ = e2ee.derive_directional_keys(
                x_a_priv, offer_b["x25519_pub"], my_ed25519_pub_hex=pub_a, peer_ed25519_pub_hex=pub_b, room_code="111222"
            )
            self.assertNotEqual(tx_a, tx_a_other)

            # Self-identity key reflection rejected.
            with self.assertRaises(e2ee.E2EEError):
                e2ee.derive_directional_keys(
                    x_a_priv, offer_b["x25519_pub"], my_ed25519_pub_hex=pub_a, peer_ed25519_pub_hex=pub_a, room_code=room
                )

            # SAS visual fingerprint: deterministic, symmetric, strictly emoji-free!
            sas_ab = e2ee.compute_sas_fingerprint(pub_a, pub_b, offer_a["x25519_pub"], offer_b["x25519_pub"])
            sas_ba = e2ee.compute_sas_fingerprint(pub_b, pub_a, offer_b["x25519_pub"], offer_a["x25519_pub"])
            self.assertEqual(sas_ab, sas_ba)
            self.assertRegex(sas_ab, SAS_PATTERN)
            sas_mitm = e2ee.compute_sas_fingerprint(pub_a, pub_b, mitm_x_pub, offer_b["x25519_pub"])
            self.assertNotEqual(sas_ab, sas_mitm)

    def test_aead_chacha20_aesgcm_aad_binding_and_replay_defense(self):
        tx_key = os.urandom(32)
        for cipher in ("chacha20-poly1305", "aes-256-gcm"):
            guard = e2ee.ReplayGuard()
            env1 = e2ee.encrypt_envelope(
                tx_key,
                {"secret": f"payload-{cipher}", "n": 1},
                from_node="node-a",
                to_node="node-b",
                seq=1,
                msg_id="m-001",
                cipher=cipher,
            )
            env2 = e2ee.encrypt_envelope(
                tx_key,
                {"secret": f"payload-{cipher}", "n": 2},
                from_node="node-a",
                to_node="node-b",
                seq=2,
                msg_id="m-002",
                cipher=cipher,
            )
            self.assertNotEqual(env1["nonce"], env2["nonce"])

            # Decrypt seq=1 succeeds.
            pt1 = e2ee.decrypt_envelope_json(
                tx_key, env1, expected_from_node="node-a", expected_to_node="node-b", replay_guard=guard
            )
            self.assertEqual(pt1["n"], 1)

            # Replaying exact env1 fails with ReplayError!
            with self.assertRaises(e2ee.ReplayError):
                e2ee.decrypt_envelope_json(tx_key, env1, replay_guard=guard)

            # Tampering AAD (msg_id or seq or to_node) fails with DecryptionError BEFORE mutating ReplayGuard!
            forged_high_seq = dict(env2, seq=9999)
            with self.assertRaises(e2ee.DecryptionError):
                e2ee.decrypt_envelope_json(tx_key, forged_high_seq, replay_guard=guard)

            tampered_to = dict(env2, to_node="node-c")
            with self.assertRaises(e2ee.DecryptionError):
                e2ee.decrypt_envelope_json(tx_key, tampered_to, replay_guard=guard)

            # Valid env2 (seq=2) STILL succeeds because forged_high_seq did not pollute ReplayGuard!
            pt2 = e2ee.decrypt_envelope_json(tx_key, env2, replay_guard=guard)
            self.assertEqual(pt2["n"], 2)

            # Non-monotonic seq (e.g. seq=2 again with fresh msg_id) fails with ReplayError!
            env_stale = e2ee.encrypt_envelope(
                tx_key, {"stale": True}, from_node="node-a", to_node="node-b", seq=2, msg_id="m-003", cipher=cipher
            )
            with self.assertRaises(e2ee.ReplayError):
                e2ee.decrypt_envelope_json(tx_key, env_stale, replay_guard=guard)


class RendezvousAndBlindRelayTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="v33-rendezvous-")
        self.root = Path(self._tmp.name)
        self.relay_state = self.root / "relay-data"
        self.hub = edge_relay.EdgeHub(
            public_base_url="https://rendezvous.example.invalid",
            state_dir=self.relay_state,
            pair_rate_limit_max=4,
            pair_rate_limit_window=60.0,
        )
        self.server = edge_relay.create_edge_server("127.0.0.1", 0, hub=self.hub)
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self._tmp.cleanup()

    def test_ntfs3_delete_journal_and_healthz_without_edge_secret(self):
        with tempfile.TemporaryDirectory(prefix="v33-ntfs3-") as tmp:
            db_dir = Path(tmp) / "data"
            with patch("desk.sqlite_compat.filesystem_type", return_value="ntfs3"):
                hub = edge_relay.EdgeHub(state_dir=db_dir)
                try:
                    self.assertEqual(hub.rendezvous.registered_nodes_count(), 0)
                finally:
                    hub.close()
            db_file = db_dir / "edge_relay.sqlite"
            self.assertTrue(db_file.is_file())
            with closing(sqlite3.connect(str(db_file))) as conn:
                mode = conn.execute("PRAGMA journal_mode").fetchone()[0].lower()
                self.assertEqual(mode, "delete")
                tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                self.assertTrue({"rendezvous_nodes", "pairing_rooms", "blind_mailboxes"}.issubset(tables))

        # CLI argument parser accepts `serve --host 0.0.0.0 --port 8790 --state /data`.
        parsed = edge_relay.build_arg_parser().parse_args(
            ["serve", "--host", "0.0.0.0", "--port", "8790", "--state", "/data"]
        )
        self.assertEqual(parsed.command, "serve")
        self.assertEqual(parsed.port, 8790)
        self.assertEqual(parsed.state, Path("/data"))

        code, health = _http_json(f"{self.base}/healthz")
        self.assertEqual(code, 200)
        self.assertEqual(health["service"], "avalon-edge-relay")
        self.assertTrue(health["rendezvous"])
        self.assertTrue(health["e2ee_relay"])

    def test_6digit_and_8char_pairing_snoop_rejection_single_use_ttl_and_rate_limit(self):
        cli_a = edge_client.RendezvousClient(rendezvous_url=self.base, node_id="node-alpha", state_dir=self.root / "a")
        cli_b = edge_client.RendezvousClient(rendezvous_url=self.base, node_id="node-beta", state_dir=self.root / "b")
        cli_c = edge_client.RendezvousClient(rendezvous_url=self.base, node_id="node-snooper", state_dir=self.root / "c")

        # 1) 6-digit pairing create
        xa_priv, created = cli_a.pair_create(code_format="6digit", display_name="Alpha", form_id="knight")
        code6 = created["code"]
        self.assertRegex(code6, r"^\d{6}$")
        self.assertEqual(created["status"], "waiting_peer")

        # Unauthenticated status snoop -> 401
        st_unauth, _ = _http_json(f"{self.base}/rendezvous/pair/status?code={code6}")
        self.assertEqual(st_unauth, 401)

        # Authenticated third-party C snooping status (both header and query auth) -> 403!
        with self.assertRaises(edge_client.RendezvousHTTPError) as snoop_hdr:
            cli_c.pair_status(code6, use_query_auth=False)
        self.assertEqual(snoop_hdr.exception.status, 403)
        with self.assertRaises(edge_client.RendezvousHTTPError) as snoop_qs:
            cli_c.pair_status(code6, use_query_auth=True)
        self.assertEqual(snoop_qs.exception.status, 403)

        # Participant A querying via query auth succeeds!
        st_a_qs = cli_a.pair_status(code6, use_query_auth=True)
        self.assertEqual(st_a_qs["status"], "waiting_peer")

        # 2) Node B joins -> single-use room claimed!
        xb_priv, joined = cli_b.pair_join(code=code6, display_name="Beta", form_id="traveler")
        self.assertEqual(joined["status"], "peer_joined")
        self.assertRegex(joined["sas_fingerprint"], SAS_PATTERN)

        # Third-party C attempting to join same single-use room -> 409!
        with self.assertRaises(edge_client.RendezvousHTTPError) as reuse:
            cli_c.pair_join(code=code6, display_name="Intruder")
        self.assertEqual(reuse.exception.status, 409)

        # Third-party C attempting to confirm A/B's room -> 403!
        with self.assertRaises(edge_client.RendezvousHTTPError) as snoop_conf:
            cli_c.pair_confirm(code6)
        self.assertEqual(snoop_conf.exception.status, 403)

        # Both confirm -> status transitions to `confirmed`.
        c1 = cli_a.pair_confirm(code6, sas_fingerprint=joined["sas_fingerprint"])
        self.assertTrue(c1["creator_confirmed"])
        self.assertFalse(c1["joiner_confirmed"])
        c2 = cli_b.pair_confirm(code6, sas_fingerprint=joined["sas_fingerprint"])
        self.assertEqual(c2["status"], "confirmed")
        self.assertTrue(c2["creator_confirmed"])
        self.assertTrue(c2["joiner_confirmed"])

        # 3) 8-char unambiguous alphabet pairing (`23456789ABCDEFGHJKLMNPQRSTUVWXYZ`)
        _, created8 = cli_a.pair_create(code_format="8char", display_name="Alpha")
        code8 = created8["code"]
        self.assertEqual(len(code8), 8)
        self.assertTrue(all(ch in e2ee.ROOM_CODE_ALPHABET_8CHAR for ch in code8))
        # Hyphenated lowercase entry normalizes cleanly.
        hyphenated = f"{code8[:4].lower()}-{code8[4:].lower()}"
        _, joined8 = cli_b.pair_join(code=hyphenated, display_name="Beta")
        self.assertEqual(joined8["code"], code8)
        self.assertEqual(joined8["status"], "peer_joined")

        # 4) TTL expiry enforcement (backdate room expires_at in SQLite and verify 410 on join & confirm!)
        _, exp_room = cli_a.pair_create(code_format="6digit", display_name="Alpha")
        exp_code = exp_room["code"]
        db_file = self.relay_state / "edge_relay.sqlite"
        with closing(sqlite3.connect(str(db_file))) as conn:
            conn.execute("UPDATE pairing_rooms SET expires_at=? WHERE room_code=?", (time.time() - 5.0, exp_code))
            conn.commit()
        with self.assertRaises(edge_client.RendezvousHTTPError) as exp_join:
            cli_b.pair_join(code=exp_code, display_name="Beta")
        self.assertEqual(exp_join.exception.status, 410)
        st_exp = cli_a.pair_status(exp_code)
        self.assertEqual(st_exp["status"], "expired")

        # 5) Rate limiting on repeated invalid room guesses -> 429!
        got_429 = False
        for guess in ("000001", "000002", "000003", "000004", "000005"):
            try:
                cli_c.pair_join(code=guess)
            except edge_client.RendezvousHTTPError as exc:
                if exc.status == 429:
                    got_429 = True
                    break
        self.assertTrue(got_429, "Expected 429 rate-limit after repeated failed pairing guesses")

        # Keep unused vars referenced cleanly.
        self.assertIsNotNone(xa_priv)
        self.assertIsNotNone(xb_priv)

    def test_blind_relay_zero_plaintext_in_sqlite_db_and_long_poll_delivery(self):
        cli_a = edge_client.RendezvousClient(rendezvous_url=self.base, node_id="node-sender", state_dir=self.root / "s")
        cli_b = edge_client.RendezvousClient(rendezvous_url=self.base, node_id="node-recv", state_dir=self.root / "r")
        cli_evil = edge_client.RendezvousClient(rendezvous_url=self.base, node_id="node-recv", state_dir=self.root / "evil")

        # Pair A and B to derive real directional E2EE keys.
        xa_priv, created = cli_a.pair_create(code_format="6digit")
        code = created["code"]
        xb_priv, joined = cli_b.pair_join(code=code)
        st_a = cli_a.pair_status(code)

        tx_a, rx_a = e2ee.derive_directional_keys(
            xa_priv, st_a["peer"]["x25519_pub"],
            my_ed25519_pub_hex=cli_a.ed25519_pub, peer_ed25519_pub_hex=cli_b.ed25519_pub, room_code=code,
        )
        tx_b, rx_b = e2ee.derive_directional_keys(
            xb_priv, joined["peer"]["x25519_pub"],
            my_ed25519_pub_hex=cli_b.ed25519_pub, peer_ed25519_pub_hex=cli_a.ed25519_pub, room_code=code,
        )
        sess_a = e2ee.E2EESession("node-sender", "node-recv", cli_a.ed25519_pub, cli_b.ed25519_pub, tx_a, rx_a, joined["sas_fingerprint"], code)
        sess_b = e2ee.E2EESession("node-recv", "node-sender", cli_b.ed25519_pub, cli_a.ed25519_pub, tx_b, rx_b, joined["sas_fingerprint"], code)

        # Encrypt sensitive plaintext and drop into blind relay mailbox.
        secret_text = "ULTRA-CONFIDENTIAL-PLAIN-TOKEN-99118822-MUST-NEVER-APPEAR-IN-RELAY-DB"
        env = sess_a.encrypt({"command": "status", "secret_note": secret_text})
        send_res = cli_a.relay_send("node-recv", env)
        self.assertTrue(send_res["ok"])
        self.assertTrue(send_res["queued"])

        # BLIND RELAY PROOF: while envelope is stored at rest in edge_relay.sqlite,
        # ZERO bytes of plaintext exist in SQLite rows OR the raw database file!
        db_file = self.relay_state / "edge_relay.sqlite"
        raw_db_bytes = db_file.read_bytes()
        self.assertNotIn(secret_text.encode("utf-8"), raw_db_bytes)
        self.assertNotIn(b"ULTRA-CONFIDENTIAL", raw_db_bytes)
        with closing(sqlite3.connect(str(db_file))) as conn:
            rows = conn.execute("SELECT msg_id, envelope_json FROM blind_mailboxes").fetchall()
            self.assertEqual(len(rows), 1)
            self.assertNotIn(secret_text, rows[0][1])

        # Spoofed node-recv with wrong Ed25519 key CANNOT poll B's mailbox -> 403!
        with self.assertRaises(edge_client.RendezvousHTTPError) as hijack:
            cli_evil.relay_poll(wait=0.0)
        self.assertEqual(hijack.exception.status, 403)

        # Authentic B pulls ciphertext and decrypts exact plaintext!
        polled = cli_b.relay_poll(wait=0.5)
        self.assertEqual(len(polled["messages"]), 1)
        decrypted = sess_b.decrypt_json(polled["messages"][0]["envelope"])
        self.assertEqual(decrypted["secret_note"], secret_text)

        # Long-poll wakeup test: B starts blocking poll, A sends 150ms later, B wakes immediately!
        holder: dict = {}

        def _bg_poll():
            holder["resp"] = cli_b.relay_poll(wait=5.0)

        t = threading.Thread(target=_bg_poll, daemon=True)
        t.start()
        time.sleep(0.15)
        env2 = sess_a.encrypt({"ping": "long-poll-wake"})
        cli_a.relay_send("node-recv", env2)
        t.join(timeout=4.0)
        self.assertEqual(len(holder.get("resp", {}).get("messages", [])), 1)
        self.assertEqual(sess_b.decrypt_json(holder["resp"]["messages"][0]["envelope"])["ping"], "long-poll-wake")


class FederationPathSelectorAndRuntimeTests(unittest.TestCase):
    def test_legacy_federated_nodes_safe_alter_table_migration(self):
        with tempfile.TemporaryDirectory(prefix="v33-migrate-") as tmp:
            db_path = Path(tmp) / "central.sqlite"
            # Create a v3.1 legacy federated_nodes table WITHOUT the 7 v3.3 columns.
            with closing(sqlite3.connect(str(db_path))) as conn:
                conn.executescript("""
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
                    );
                    INSERT INTO federated_nodes VALUES (
                        'legacy-win', 'traveler', 'Legacy Win', 'spoke',
                        'winbox', 'windows', '', '[]', 'win-peer', 1700000000.0, '2026-01-01T00:00:00Z'
                    );
                """)
            # Opening NodeFederationStore safely migrates all 7 columns without losing legacy rows.
            store = node_federation.NodeFederationStore(db_path, state_dir=Path(tmp))
            with closing(sqlite3.connect(str(db_path))) as conn:
                cols = {row[1] for row in conn.execute("PRAGMA table_info(federated_nodes)").fetchall()}
            expected_cols = {
                "peer_ed25519_pub",
                "peer_x25519_pub",
                "sas_fingerprint",
                "candidate_endpoints_json",
                "rendezvous_url",
                "active_transport",
                "last_probe_at",
            }
            self.assertTrue(expected_cols.issubset(cols))
            legacy = store.get_node("legacy-win")
            self.assertIsNotNone(legacy)
            self.assertEqual(legacy.display_name, "Legacy Win")
            self.assertEqual(legacy.active_transport, "")

    def test_ipv4_classification_3tier_fallback_and_ip_change_upgrade(self):
        # IPv4 classifier covers RFC1918 LAN vs Tailscale 100.64.0.0/10 and rejects non-private.
        self.assertEqual(node_federation.classify_ipv4("192.168.10.22"), "lan")
        self.assertEqual(node_federation.classify_ipv4("10.0.5.9"), "lan")
        self.assertEqual(node_federation.classify_ipv4("172.20.1.5"), "lan")
        self.assertEqual(node_federation.classify_ipv4("100.64.12.34"), "tailscale")
        self.assertEqual(node_federation.classify_ipv4("100.127.255.254"), "tailscale")
        self.assertIsNone(node_federation.classify_ipv4("127.0.0.1"))
        self.assertIsNone(node_federation.classify_ipv4("169.254.169.254"))
        self.assertIsNone(node_federation.classify_ipv4("192.0.2.10"))

        eps = [
            {"kind": "lan", "host": "192.168.50.10", "port": 8767, "url": "https://192.168.50.10:8767"},
            {"kind": "tailscale", "host": "100.64.0.42", "port": 8767, "url": "https://100.64.0.42:8767"},
        ]
        rv = "https://rendezvous.example.invalid"

        # Tier 1: LAN reachable -> lan_direct (and Tailscale never probed).
        probed_order: list[tuple[str, float]] = []

        def probe_lan_ok(ep, timeout):
            probed_order.append((ep["kind"], timeout))
            return ep["kind"] == "lan"

        res1 = node_federation.select_best_transport(eps, rendezvous_url=rv, probe_fn=probe_lan_ok)
        self.assertEqual(res1["active_transport"], "lan_direct")
        self.assertEqual(probed_order, [("lan", 1.5)])

        # Tier 2: LAN fails -> Tailscale reachable -> tailscale_direct.
        probed_order.clear()

        def probe_ts_ok(ep, timeout):
            probed_order.append((ep["kind"], timeout))
            return ep["kind"] == "tailscale"

        res2 = node_federation.select_best_transport(eps, rendezvous_url=rv, probe_fn=probe_ts_ok)
        self.assertEqual(res2["active_transport"], "tailscale_direct")
        self.assertEqual(probed_order, [("lan", 1.5), ("tailscale", 2.0)])

        # Tier 3: LAN & Tailscale both fail -> fallback to e2ee_relay.
        res3 = node_federation.select_best_transport(eps, rendezvous_url=rv, probe_fn=lambda ep, to: False)
        self.assertEqual(res3["active_transport"], "e2ee_relay")

        # Live IP change refresh via /rendezvous/register + /rendezvous/resolve upgrades e2ee_relay -> lan_direct!
        with tempfile.TemporaryDirectory(prefix="v33-ip-upgrade-") as tmp:
            root = Path(tmp)
            hub = edge_relay.EdgeHub(state_dir=root / "rv-data")
            rv_srv = edge_relay.create_edge_server("127.0.0.1", 0, hub=hub)
            rv_base = f"http://127.0.0.1:{rv_srv.server_port}"
            rv_thread = threading.Thread(target=rv_srv.serve_forever, daemon=True)
            rv_thread.start()
            try:
                cli_a = edge_client.RendezvousClient(rendezvous_url=rv_base, node_id="hub-a", state_dir=root / "a")
                cli_b = edge_client.RendezvousClient(rendezvous_url=rv_base, node_id="spoke-b", state_dir=root / "b")
                # Register B with stale unreachable IP first.
                cli_b.register(endpoints=[{"kind": "lan", "host": "192.168.1.99", "port": 8767, "url": "https://192.168.1.99:8767"}])
                fed = node_federation.NodeFederationStore(root / "a" / "central.sqlite", state_dir=root / "a")
                fed.upsert_node(
                    node_id="spoke-b",
                    form_id="traveler",
                    display_name="Spoke B",
                    peer_ed25519_pub=cli_b.ed25519_pub,
                    sas_fingerprint="123-456 · ABCD-EF01",
                    candidate_endpoints=[{"kind": "lan", "host": "192.168.1.99", "port": 8767, "url": "https://192.168.1.99:8767"}],
                    rendezvous_url=rv_base,
                    active_transport="e2ee_relay",
                )
                # B reboots on a new LAN IP and re-registers.
                new_lan = "https://192.168.88.25:8767"
                cli_b.register(endpoints=[{"kind": "lan", "host": "192.168.88.25", "port": 8767, "url": new_lan}])

                # Background upgrade prober resolves B's fresh endpoint and upgrades active_transport -> lan_direct!
                upgraded = node_federation.probe_and_upgrade_peers(
                    fed,
                    rendezvous_client=cli_a,
                    probe_fn=lambda ep, to: ep.get("url") == new_lan,
                )
                self.assertEqual(upgraded["spoke-b"]["active_transport"], "lan_direct")
                node_after = fed.get_node("spoke-b")
                self.assertIsNotNone(node_after)
                self.assertEqual(node_after.active_transport, "lan_direct")
                self.assertEqual(node_after.candidate_endpoints[0]["url"], new_lan)
                self.assertTrue(node_after.last_probe_at)
            finally:
                rv_srv.shutdown()
                rv_srv.server_close()
                rv_thread.join(timeout=5)

    def test_cross_process_edge_runtime_json_and_service_supervision(self):
        with tempfile.TemporaryDirectory(prefix="v33-rt-") as tmp:
            state = Path(tmp) / "state"
            state.mkdir()

            # Simulate another process writing edge-runtime.json while _ACTIVE_CLIENTS is empty!
            edge_client.write_edge_runtime_status(
                state,
                pid=os.getpid(),
                connected=True,
                transport="e2ee_relay",
                rendezvous_url="https://rendezvous.example.invalid",
                node_id="demo-linux",
                mode="e2ee-rendezvous",
                last_poll_at="2026-12-08T14:20:00Z",
            )
            rt_file = state / "edge-runtime.json"
            self.assertTrue(rt_file.is_file())
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(rt_file.stat().st_mode), 0o600)

            st_live = edge_client.edge_status(state)
            self.assertTrue(st_live["configured"])
            self.assertTrue(st_live["connected"])
            self.assertEqual(st_live["transport"], "e2ee_relay")
            self.assertEqual(st_live["rendezvous_url"], "https://rendezvous.example.invalid")
            self.assertEqual(st_live["last_poll_at"], "2026-12-08T14:20:00Z")
            self.assertEqual(st_live["active_tunnels"], 1)

            # Dead PID or stale timestamp must NOT report connected=True!
            (state / "edge-runtime.json").write_text(
                json.dumps({
                    "pid": 99999999,
                    "connected": True,
                    "transport": "e2ee_relay",
                    "rendezvous_url": "https://rendezvous.example.invalid",
                    "last_poll_at": "2020-01-01T00:00:00Z",
                    "updated_at": "2020-01-01T00:00:00Z",
                    "updated_epoch": 1577836800.0,
                }),
                encoding="utf-8",
            )
            st_stale = edge_client.edge_status(state)
            self.assertFalse(st_stale["connected"])
            self.assertEqual(st_stale["active_tunnels"], 0)

            # Verify desk/service.py wires --edge-config and --rendezvous-url cleanly.
            catalog = state / "catalog.json"
            catalog.write_text('{"projects":[]}', encoding="utf-8")
            edge_cfg = state / "edge-config.json"
            edge_cfg.write_text('{"rendezvous_url":"https://rendezvous.example.invalid"}', encoding="utf-8")
            args = Namespace(
                state=state,
                catalog=catalog,
                port=8765,
                pair=False,
                worker=["backend=codex"],
                feishu_config=None,
                worker_catalog=[],
                edge_config=edge_cfg,
                rendezvous_url="https://rendezvous.example.invalid",
                node_id="demo-linux",
            )
            progs = components(args)
            self.assertIn("edge-client", progs)
            self.assertIn("desk.edge_client", progs["edge-client"])
            self.assertIn("--edge-config", progs["edge-client"])
            self.assertIn("--rendezvous-url", progs["edge-client"])
            unit = render_unit(args)
            self.assertIn('"--edge-config"', unit)
            self.assertIn('"--rendezvous-url"', unit)


class LiveRelayPairingApiIntegrationTests(unittest.TestCase):
    def test_full_owner_pairing_api_contract_sse_and_non_owner_403(self):
        # Verify STATIC entries in desk/server.py
        self.assertEqual(relay_server.STATIC.get("/native-bridge.js"), "native-bridge.js")
        self.assertEqual(relay_server.STATIC.get("/markdown.js"), "markdown.js")

        with tempfile.TemporaryDirectory(prefix="v33-live-api-") as tmp:
            root = Path(tmp)
            state_a = root / "node-a-state"
            state_b = root / "node-b-state"
            rv_state = root / "rv-state"
            admin.init(state_a, seed_demo=True)
            admin.init(state_b, seed_demo=True)
            owner_a_tok = (state_a / "tokens" / "owner").read_text(encoding="utf-8").strip()
            backend_a_tok = (state_a / "tokens" / "backend").read_text(encoding="utf-8").strip()
            owner_b_tok = (state_b / "tokens" / "owner").read_text(encoding="utf-8").strip()

            rv_hub = edge_relay.EdgeHub(state_dir=rv_state)
            rv_srv = edge_relay.create_edge_server("127.0.0.1", 0, hub=rv_hub)
            rv_url = f"http://127.0.0.1:{rv_srv.server_port}"
            rv_thread = threading.Thread(target=rv_srv.serve_forever, daemon=True)
            rv_thread.start()

            relay_a = relay_server.Relay(("127.0.0.1", 0), state_a)
            relay_a.node_id = "demo-linux"
            relay_a.saber_form = "knight"
            relay_a.node_name = "Linux 圣光骑士"
            relay_a.candidate_endpoints_override = [
                {"kind": "lan", "host": "192.168.10.11", "port": 8767, "url": "https://192.168.10.11:8767"}
            ]
            relay_a._transport_probe_fn = lambda ep, to: False  # Forces e2ee_relay fallback

            relay_b = relay_server.Relay(("127.0.0.1", 0), state_b)
            relay_b.node_id = "demo-windows"
            relay_b.saber_form = "traveler"
            relay_b.node_name = "Windows 星海旅人"
            relay_b.candidate_endpoints_override = [
                {"kind": "tailscale", "host": "100.64.0.77", "port": 8767, "url": "https://100.64.0.77:8767"}
            ]
            relay_b._transport_probe_fn = lambda ep, to: ep.get("kind") == "lan"  # Upgrades to lan_direct

            t_a = threading.Thread(target=relay_a.serve_forever, daemon=True)
            t_b = threading.Thread(target=relay_b.serve_forever, daemon=True)
            t_a.start()
            t_b.start()
            base_a = f"http://127.0.0.1:{relay_a.server_port}"
            base_b = f"http://127.0.0.1:{relay_b.server_port}"
            hdr_a = {"Authorization": f"Bearer {owner_a_tok}"}
            hdr_non_owner = {"Authorization": f"Bearer {backend_a_tok}"}
            hdr_b = {"Authorization": f"Bearer {owner_b_tok}"}

            try:
                # 1) Non-owner MUST receive 403 on ALL new endpoints!
                for method, path, body in (
                    ("GET", "/api/edge/config", None),
                    ("POST", "/api/edge/config", {"rendezvous_url": rv_url}),
                    ("POST", "/api/nodes/pair/start", {"rendezvous_url": rv_url}),
                    ("POST", "/api/nodes/pair/join", {"code": "123456", "rendezvous_url": rv_url}),
                    ("GET", "/api/nodes/pair/status?code=123456", None),
                    ("POST", "/api/nodes/pair/confirm", {"code": "123456"}),
                ):
                    code, _ = _http_json(f"{base_a}{path}", method=method, body=body, headers=hdr_non_owner)
                    self.assertEqual(code, 403, f"Expected 403 for non-owner on {method} {path}")

                # 2) Owner GET/POST /api/edge/config validation + persistence (0o600)
                st, bad_cfg = _http_json(
                    f"{base_a}/api/edge/config",
                    method="POST",
                    body={"rendezvous_url": "ftp://invalid.example.invalid"},
                    headers=hdr_a,
                )
                self.assertEqual(st, 400, bad_cfg)

                st, saved_a = _http_json(
                    f"{base_a}/api/edge/config",
                    method="POST",
                    body={"rendezvous_url": rv_url},
                    headers=hdr_a,
                )
                self.assertEqual(st, 200, saved_a)
                self.assertEqual(saved_a["rendezvous_url"], rv_url)
                self.assertEqual(saved_a["relay_url"], rv_url)
                self.assertTrue(saved_a["enabled"])
                self.assertEqual(saved_a["node_id"], "demo-linux")
                self.assertEqual(len(saved_a["ed25519_pub"]), 64)
                self.assertIn("edge_status", saved_a)
                cfg_file = state_a / "edge-config.json"
                self.assertTrue(cfg_file.is_file())
                if os.name == "posix":
                    self.assertEqual(stat.S_IMODE(cfg_file.stat().st_mode), 0o600)

                st, got_a = _http_json(f"{base_a}/api/edge/config", headers=hdr_a)
                self.assertEqual(st, 200)
                self.assertEqual(got_a["rendezvous_url"], rv_url)

                # Configure B as well.
                st, _ = _http_json(
                    f"{base_b}/api/edge/config",
                    method="POST",
                    body={"rendezvous_url": rv_url},
                    headers=hdr_b,
                )
                self.assertEqual(st, 200)

                # 3) Node A starts 6-digit pairing
                st, started = _http_json(
                    f"{base_a}/api/nodes/pair/start",
                    method="POST",
                    body={"code_format": "6digit"},
                    headers=hdr_a,
                )
                self.assertEqual(st, 200, started)
                self.assertTrue(started["ok"])
                code6 = started["code"]
                self.assertRegex(code6, r"^\d{6}$")
                self.assertEqual(started["code_format"], "6digit")
                self.assertEqual(started["status"], "waiting_peer")
                self.assertEqual(started["node_id"], "demo-linux")
                self.assertEqual(started["rendezvous_url"], rv_url)

                # 4) Node B joins using 6-digit code
                st, joined = _http_json(
                    f"{base_b}/api/nodes/pair/join",
                    method="POST",
                    body={"code": code6},
                    headers=hdr_b,
                )
                self.assertEqual(st, 200, joined)
                self.assertTrue(joined["ok"])
                self.assertEqual(joined["status"], "peer_joined")
                self.assertRegex(joined["sas_fingerprint"], SAS_PATTERN)
                self.assertEqual(joined["peer"]["node_id"], "demo-linux")
                self.assertEqual(joined["peer"]["ed25519_pub"], saved_a["ed25519_pub"])

                # 5) Node A polls status and computes IDENTICAL SAS fingerprint locally!
                st, poll_a = _http_json(
                    f"{base_a}/api/nodes/pair/status?code={code6}",
                    headers=hdr_a,
                )
                self.assertEqual(st, 200, poll_a)
                self.assertEqual(poll_a["status"], "peer_joined")
                self.assertEqual(poll_a["sas_fingerprint"], joined["sas_fingerprint"])
                self.assertEqual(poll_a["peer"]["node_id"], "demo-windows")

                # 6) Subscribe to SSE on Relay A to verify `nodes.updated` is emitted on confirm!
                seen_sse: list[str] = []
                with relay_a.event_bus.subscribe(event_types=["nodes.updated"], actor="owner", is_owner=True) as sub:
                    st, conf_a = _http_json(
                        f"{base_a}/api/nodes/pair/confirm",
                        method="POST",
                        body={"code": code6, "sas_fingerprint": poll_a["sas_fingerprint"]},
                        headers=hdr_a,
                    )
                    self.assertEqual(st, 200, conf_a)
                    self.assertTrue(conf_a["ok"])
                    self.assertEqual(conf_a["active_transport"], "e2ee_relay")
                    self.assertEqual(conf_a["sas_fingerprint"], poll_a["sas_fingerprint"])
                    self.assertEqual(conf_a["node"]["node_id"], "demo-windows")
                    self.assertTrue(conf_a["node"]["has_e2ee"])
                    # Drain queued SSE event
                    ev = sub.get(timeout=2.0)
                    self.assertIsNotNone(ev)
                    seen_sse.append(ev["event"])

                self.assertIn("nodes.updated", seen_sse)

                st, conf_b = _http_json(
                    f"{base_b}/api/nodes/pair/confirm",
                    method="POST",
                    body={"code": code6, "sas_fingerprint": joined["sas_fingerprint"]},
                    headers=hdr_b,
                )
                self.assertEqual(st, 200, conf_b)
                self.assertEqual(conf_b["status"], "confirmed")
                self.assertEqual(conf_b["active_transport"], "lan_direct")

                # 7) GET /api/nodes exposes all enriched v3.3 fields!
                st, nodes_a = _http_json(f"{base_a}/api/nodes", headers=hdr_a)
                self.assertEqual(st, 200)
                node_map = {n["node_id"]: n for n in nodes_a["nodes"]}
                self.assertIn("demo-windows", node_map)
                peer_node = node_map["demo-windows"]
                self.assertEqual(peer_node["sas_fingerprint"], joined["sas_fingerprint"])
                self.assertEqual(peer_node["active_transport"], "e2ee_relay")
                self.assertEqual(peer_node["rendezvous_url"], rv_url)
                self.assertTrue(peer_node["last_probe_at"])
                self.assertTrue(peer_node["has_e2ee"])

                # 8) Persisted E2EE sessions on Node A and Node B can immediately talk E2EE through blind relay!
                sess_a = e2ee.load_e2ee_session(state_a, "demo-windows")
                sess_b = e2ee.load_e2ee_session(state_b, "demo-linux")
                self.assertIsNotNone(sess_a)
                self.assertIsNotNone(sess_b)
                self.assertEqual(sess_a.tx_key, sess_b.rx_key)
                self.assertEqual(sess_a.rx_key, sess_b.tx_key)

                cli_a = edge_client.RendezvousClient(rendezvous_url=rv_url, node_id="demo-linux", state_dir=state_a)
                cli_b = edge_client.RendezvousClient(rendezvous_url=rv_url, node_id="demo-windows", state_dir=state_b)
                cli_a.relay_send("demo-windows", sess_a.encrypt({"hello": "from-knight"}))
                polled_b = cli_b.relay_poll(wait=0.5)
                self.assertEqual(len(polled_b["messages"]), 1)
                self.assertEqual(sess_b.decrypt_json(polled_b["messages"][0]["envelope"]), {"hello": "from-knight"})

                # 9) Clearing edge config with empty string succeeds.
                st, cleared = _http_json(
                    f"{base_a}/api/edge/config",
                    method="POST",
                    body={"rendezvous_url": ""},
                    headers=hdr_a,
                )
                self.assertEqual(st, 200)
                self.assertEqual(cleared["rendezvous_url"], "")
                self.assertFalse(cleared["enabled"])
            finally:
                relay_a.shutdown()
                relay_a.server_close()
                relay_b.shutdown()
                relay_b.server_close()
                rv_srv.shutdown()
                rv_srv.server_close()
                t_a.join(timeout=5)
                t_b.join(timeout=5)
                rv_thread.join(timeout=5)

    def test_dockerfile_and_docker_compose_invariants(self):
        dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
        compose = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
        self.assertIn("FROM python:3.12-slim", dockerfile)
        self.assertIn("requirements-binding.txt", dockerfile)
        self.assertIn("COPY desk/", dockerfile)
        self.assertRegex(dockerfile, r"(?m)^USER\s+(?:avalon|10001:10001)\b")
        self.assertIn("EXPOSE 8790", dockerfile)
        self.assertIn("/data", dockerfile)
        self.assertIn("HEALTHCHECK", dockerfile)
        self.assertIn("http://127.0.0.1:8790/healthz", dockerfile)
        self.assertIn('"desk.edge_relay", "serve", "--host", "0.0.0.0", "--port", "8790", "--state", "/data"', dockerfile)
        self.assertIn("8790:8790", compose)
        self.assertIn("example.invalid", compose)
        self.assertIn("/data", compose)

    def test_rendezvous_worker_writes_runtime_and_decrypts_blind_relay_messages(self):
        with tempfile.TemporaryDirectory(prefix="v33-worker-") as tmp:
            root = Path(tmp)
            state_a = root / "a"
            state_b = root / "b"
            rv_hub = edge_relay.EdgeHub(state_dir=root / "rv")
            rv_srv = edge_relay.create_edge_server("127.0.0.1", 0, hub=rv_hub)
            rv_url = f"http://127.0.0.1:{rv_srv.server_port}"
            rv_thread = threading.Thread(target=rv_srv.serve_forever, daemon=True)
            rv_thread.start()
            received: list[tuple[str, bytes]] = []
            worker_b = edge_client.RendezvousWorker(
                rendezvous_url=rv_url,
                node_id="node-worker-b",
                state=state_b,
                poll_wait=0.2,
                message_handler=lambda sender, pt, env: received.append((sender, pt)),
                endpoints_provider=lambda: [],
            )
            try:
                cli_a = edge_client.RendezvousClient(rendezvous_url=rv_url, node_id="node-worker-a", state_dir=state_a)
                xa_priv, created = cli_a.pair_create(code_format="6digit")
                code = created["code"]
                xb_priv, joined = worker_b.client.pair_join(code=code)
                st_a = cli_a.pair_status(code)
                tx_a, rx_a = e2ee.derive_directional_keys(
                    xa_priv, st_a["peer"]["x25519_pub"],
                    my_ed25519_pub_hex=cli_a.ed25519_pub, peer_ed25519_pub_hex=worker_b.client.ed25519_pub, room_code=code,
                )
                tx_b, rx_b = e2ee.derive_directional_keys(
                    xb_priv, joined["peer"]["x25519_pub"],
                    my_ed25519_pub_hex=worker_b.client.ed25519_pub, peer_ed25519_pub_hex=cli_a.ed25519_pub, room_code=code,
                )
                sess_a = e2ee.E2EESession("node-worker-a", "node-worker-b", cli_a.ed25519_pub, worker_b.client.ed25519_pub, tx_a, rx_a, joined["sas_fingerprint"], code)
                sess_b = e2ee.E2EESession("node-worker-b", "node-worker-a", worker_b.client.ed25519_pub, cli_a.ed25519_pub, tx_b, rx_b, joined["sas_fingerprint"], code)
                e2ee.save_e2ee_session(state_b, sess_b)

                cli_a.relay_send("node-worker-b", sess_a.encrypt({"task": "e2ee-worker-ok"}))
                count = worker_b.poll_once(wait=0.1)
                self.assertEqual(count, 1)
                self.assertEqual(len(received), 1)
                self.assertEqual(received[0][0], "node-worker-a")
                self.assertEqual(json.loads(received[0][1].decode("utf-8")), {"task": "e2ee-worker-ok"})

                # Cross-process edge_status reads atomic edge-runtime.json written by RendezvousWorker!
                st_b = edge_client.edge_status(state_b)
                self.assertTrue(st_b["connected"])
                self.assertEqual(st_b["transport"], "e2ee_relay")
                self.assertEqual(st_b["rendezvous_url"], rv_url)
                self.assertTrue(st_b["last_poll_at"])
            finally:
                worker_b.stop()
                rv_srv.shutdown()
                rv_srv.server_close()
                rv_thread.join(timeout=5)

    @unittest.skipUnless(os.name == "posix", "uses openssl TLS fixture on Linux")
    def test_edge_relay_serve_cli_without_secret_and_tls_flags(self):
        import socket
        import ssl
        import subprocess
        from desk.enrollment import tls_material

        with tempfile.TemporaryDirectory(prefix="v33-cli-tls-") as tmp:
            root = Path(tmp)
            tls_dir = root / "tls"
            tls_dir.mkdir()
            tls_material(tls_dir, "127.0.0.1")
            data_dir = root / "data"

            with socket.socket() as s:
                s.bind(("127.0.0.1", 0))
                port = s.getsockname()[1]

            # Start `desk.edge_relay serve` WITHOUT AVALON_EDGE_SECRET and WITH --tls-cert / --tls-key!
            clean_env = {k: v for k, v in os.environ.items() if k != "AVALON_EDGE_SECRET"}
            with subprocess.Popen(
                [
                    sys.executable, "-m", "desk.edge_relay", "serve",
                    "--host", "127.0.0.1", "--port", str(port),
                    "--state", str(data_dir),
                    "--tls-cert", str(tls_dir / "server.pem"),
                    "--tls-key", str(tls_dir / "server.key"),
                ],
                cwd=REPO_ROOT,
                env=clean_env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            ) as proc:
                try:
                    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
                    ctx.load_verify_locations(cafile=str(tls_dir / "pickup" / "ca.pem"))
                    opener = request.build_opener(request.ProxyHandler({}), request.HTTPSHandler(context=ctx))
                    health = None
                    deadline = time.monotonic() + 8.0
                    while time.monotonic() < deadline:
                        if proc.poll() is not None:
                            self.fail(f"edge_relay exited early: {proc.stderr.read()}")
                        try:
                            with opener.open(f"https://127.0.0.1:{port}/healthz", timeout=2.0) as resp:
                                health = json.loads(resp.read().decode("utf-8"))
                                break
                        except Exception:
                            time.sleep(0.15)
                    self.assertIsNotNone(health, "HTTPS /healthz did not respond in time")
                    self.assertEqual(health["service"], "avalon-edge-relay")
                    self.assertTrue(health["rendezvous"])
                    self.assertTrue((data_dir / "edge_relay.sqlite").is_file())
                finally:
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()
