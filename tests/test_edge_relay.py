"""Tests for Zero-Inbound-Port Cloud Edge Relay (desk.edge_relay + desk.edge_client)."""
import base64
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from urllib import error, parse, request

from desk import edge_client, edge_relay, email_bridge, handoff_mcp, server as relay_server
from desk.admin import init as init_demo_state


class _StubBridge:
    """In-process stand-in for desk.handoff_mcp.RelayMCPBridge."""

    def __init__(self):
        self.calls = []

    def call(self, tool_name, arguments):
        self.calls.append((tool_name, arguments))
        if tool_name == "relay_whoami":
            return {"actor": "edge-demo", "scopes": ["demo"], "members": ["owner", "backend"]}
        if tool_name == "roundtable_list":
            return {"roundtables": [{"id": "rt-1", "topic": "Architecture review", "status": "open"}]}
        return {"ok": True, "tool": tool_name}


def _http_json(url, *, method="GET", body=None, headers=None):
    data = None
    req_headers = dict(headers or {})
    if body is not None:
        if isinstance(body, (dict, list)):
            data = json.dumps(body).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json")
        elif isinstance(body, str):
            data = body.encode("utf-8")
        else:
            data = body
    req = request.Request(url, data=data, method=method, headers=req_headers)
    try:
        with request.urlopen(req, timeout=10) as resp:
            raw = resp.read()
            return resp.status, dict(resp.headers), json.loads(raw.decode("utf-8")) if raw else {}
    except error.HTTPError as exc:
        raw = exc.read()
        parsed = json.loads(raw.decode("utf-8")) if raw else {}
        return exc.code, dict(exc.headers), parsed


class EdgeRelayTests(unittest.TestCase):
    def setUp(self):
        self.node_secret = "edge-node-shared-secret-for-unit-test-only"
        self.client_secret = "oauth-client-secret-for-unit-test-only"
        self.hub = edge_relay.EdgeHub(
            public_base_url="https://edge.example.invalid",
            signing_secret="jwt-signing-secret-for-unit-test-only",
            token_ttl=300,
            request_timeout=3.0,
        )
        self.hub.register_node("local-node", self.node_secret)
        self.hub.register_oauth_client(
            "muse-connector",
            node_id="local-node",
            client_secret=self.client_secret,
            redirect_uris=("https://connector.example.invalid/callback",),
            scopes=("mcp:read", "mcp:tools", "webhook:ingest"),
            allow_client_credentials=True,
        )
        self.server = edge_relay.create_edge_server("127.0.0.1", 0, hub=self.hub)
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)

    def test_oauth_discovery_and_pkce_s256_flow(self):
        status, _, pr = _http_json(f"{self.base}/.well-known/oauth-protected-resource")
        self.assertEqual(status, 200)
        self.assertEqual(pr["resource"], "https://edge.example.invalid/mcp")
        self.assertEqual(pr["authorization_servers"], ["https://edge.example.invalid"])

        status, _, meta = _http_json(f"{self.base}/.well-known/oauth-authorization-server")
        self.assertEqual(status, 200)
        self.assertEqual(meta["code_challenge_methods_supported"], ["S256"])

        verifier = "verifier-string-with-high-entropy-0123456789abcdef"
        challenge = edge_relay.pkce_s256_challenge(verifier)

        # OAuth 2.1 must reject plain PKCE.
        with self.assertRaises(ValueError):
            self.hub.issue_authorization_code(
                client_id="muse-connector",
                redirect_uri="https://connector.example.invalid/callback",
                code_challenge=challenge,
                code_challenge_method="plain",
            )

        code = self.hub.issue_authorization_code(
            client_id="muse-connector",
            redirect_uri="https://connector.example.invalid/callback",
            code_challenge=challenge,
            scope="mcp:read",
        )

        # Wrong verifier fails and consumes single-use code.
        bad_form = parse.urlencode({
            "grant_type": "authorization_code",
            "code": code,
            "client_id": "muse-connector",
            "client_secret": self.client_secret,
            "redirect_uri": "https://connector.example.invalid/callback",
            "code_verifier": "wrong-verifier-value-0000000000000000",
        })
        st_bad, _, body_bad = _http_json(
            f"{self.base}/oauth/token",
            method="POST",
            body=bad_form,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        self.assertEqual(st_bad, 400)
        self.assertEqual(body_bad["error"], "invalid_grant")

        # Valid PKCE exchange returns signed short-lived Bearer token.
        code2 = self.hub.issue_authorization_code(
            client_id="muse-connector",
            redirect_uri="https://connector.example.invalid/callback",
            code_challenge=challenge,
            scope="mcp:read",
        )
        ok_form = parse.urlencode({
            "grant_type": "authorization_code",
            "code": code2,
            "client_id": "muse-connector",
            "client_secret": self.client_secret,
            "redirect_uri": "https://connector.example.invalid/callback",
            "code_verifier": verifier,
        })
        st_ok, _, body_ok = _http_json(
            f"{self.base}/oauth/token",
            method="POST",
            body=ok_form,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        self.assertEqual(st_ok, 200)
        self.assertEqual(body_ok["token_type"], "Bearer")
        self.assertTrue(body_ok["access_token"].startswith("ave."))

    def test_oauth_client_credentials_and_mcp_requires_bearer(self):
        # Unauthenticated /mcp must return 401 with resource_metadata challenge.
        st, hdrs, _ = _http_json(
            f"{self.base}/mcp",
            method="POST",
            body={"jsonrpc": "2.0", "id": 1, "method": "ping"},
        )
        self.assertEqual(st, 401)
        self.assertIn("resource_metadata=", hdrs.get("WWW-Authenticate", ""))

        # Client credentials via Basic Auth.
        basic = base64.b64encode(f"muse-connector:{self.client_secret}".encode()).decode("ascii")
        st_tok, _, tok = _http_json(
            f"{self.base}/oauth/token",
            method="POST",
            body="grant_type=client_credentials&scope=mcp%3Aread",
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Authorization": f"Basic {basic}",
            },
        )
        self.assertEqual(st_tok, 200)
        self.assertEqual(tok["scope"], "mcp:read")

    def test_outbound_only_mcp_roundtrip_and_local_mandate_allowlist(self):
        # Issue token with mcp:read + mcp:tools.
        tok = self.hub.sign_access_token(
            sub="muse-user",
            node_id="local-node",
            scopes=("mcp:read", "mcp:tools"),
            client_id="muse-connector",
        )["access_token"]

        stub = _StubBridge()
        # Local node ONLY allows read tools (`relay_whoami`, `roundtable_list`) — write tools MUST be blocked locally!
        client = edge_client.EdgeClient(
            edge_url=self.base,
            node_id="local-node",
            node_secret=self.node_secret,
            mcp_bridge=stub,
            allowed_tools={"relay_whoami", "roundtable_list"},
            poll_wait=0.2,
        )
        client.start()
        try:
            # Wait briefly for outbound poll to establish connectivity.
            deadline = time.monotonic() + 3.0
            while not client.connected and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(client.connected)

            # Check edge_status while tunnel is active.
            status_payload = edge_client.edge_status()
            self.assertTrue(status_payload["configured"])
            self.assertTrue(status_payload["connected"])
            self.assertEqual(status_payload["mode"], "edge-outbound")
            self.assertEqual(status_payload["inbound_ports"], 0)
            self.assertEqual(status_payload["active_tunnels"], 1)
            self.assertNotIn(self.node_secret, json.dumps(status_payload))

            auth_hdr = {"Authorization": f"Bearer {tok}"}

            # 1) initialize
            st_init, hdr_init, body_init = _http_json(
                f"{self.base}/mcp",
                method="POST",
                headers=auth_hdr,
                body={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
            )
            self.assertEqual(st_init, 200)
            self.assertEqual(hdr_init.get("MCP-Protocol-Version"), "2025-03-26")
            self.assertEqual(body_init["result"]["serverInfo"]["name"], "avalon-relaydesk-edge")

            # 2) tools/list must only expose locally allowlisted tools!
            st_list, _, body_list = _http_json(
                f"{self.base}/mcp",
                method="POST",
                headers=auth_hdr,
                body={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            )
            self.assertEqual(st_list, 200)
            names = {t["name"] for t in body_list["result"]["tools"]}
            self.assertEqual(names, {"relay_whoami", "roundtable_list"})

            # 3) Allowed tool call succeeds end-to-end.
            st_call, _, body_call = _http_json(
                f"{self.base}/mcp",
                method="POST",
                headers=auth_hdr,
                body={"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "relay_whoami", "arguments": {}}},
            )
            self.assertEqual(st_call, 200)
            self.assertFalse(body_call["result"]["isError"])
            self.assertEqual(body_call["result"]["structuredContent"]["actor"], "edge-demo")

            # 4) Non-allowlisted write tool is blocked locally with 403 / -32003 and NEVER hits stub!
            st_deny, _, body_deny = _http_json(
                f"{self.base}/mcp",
                method="POST",
                headers=auth_hdr,
                body={"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "handoff_create", "arguments": {}}},
            )
            self.assertEqual(st_deny, 403)
            self.assertEqual(body_deny["error"]["code"], -32003)
            self.assertEqual([c[0] for c in stub.calls], ["relay_whoami"])
        finally:
            client.stop()

    def test_webhooks_queued_and_delivered_to_local_email_bridge(self):
        with tempfile.TemporaryDirectory(prefix="avalon-edge-wh-") as tmp:
            bridge = email_bridge.EmailBridge(Path(tmp) / "mail")
            received = []

            def on_webhook(env):
                if env["kind"] == "webhook_email":
                    parsed = bridge.ingest_raw_eml(env["payload"]["raw_eml"])
                    received.append(parsed)
                else:
                    received.append(env)

            # Reject unsigned webhook.
            st_unauth, _, _ = _http_json(
                f"{self.base}/webhook/bot",
                method="POST",
                body={"text": "hello"},
            )
            self.assertEqual(st_unauth, 401)

            # Valid HMAC-signed email webhook.
            raw_eml = (
                b"From: Instinct Assistant <assistant@example.invalid>\r\n"
                b"To: avalon@example.invalid\r\n"
                b"Subject: [Avalon][RT:demo42] Consensus note\r\n"
                b"\r\n"
                b"I agree with option B.\r\n"
            )
            sig = edge_relay.compute_webhook_signature(self.node_secret, raw_eml)
            st_email, _, body_email = _http_json(
                f"{self.base}/webhook/email",
                method="POST",
                body=raw_eml,
                headers={
                    "Content-Type": "message/rfc822",
                    "X-Avalon-Node": "local-node",
                    "X-Avalon-Signature": sig,
                },
            )
            self.assertEqual(st_email, 202)
            self.assertTrue(body_email["queued"])

            # Local client pulls outbound and delivers to EmailBridge.
            client = edge_client.EdgeClient(
                edge_url=self.base,
                node_id="local-node",
                node_secret=self.node_secret,
                mcp_bridge=_StubBridge(),
                webhook_handler=on_webhook,
            )
            count = client.poll_once(wait=0.2)
            self.assertEqual(count, 1)
            self.assertEqual(len(received), 1)
            self.assertEqual(received[0]["target_kind"], "roundtable")
            self.assertEqual(received[0]["target_id"], "demo42")
            self.assertIn("option B", received[0]["body"])

    def test_hmac_replay_protection_and_offline_node_timeout(self):
        # Stale timestamp on /edge/poll must be rejected.
        body = b'{"wait":0}'
        old_ts = str(int(time.time()) - 600)
        sig = edge_relay.compute_edge_signature(self.node_secret, "POST", "/edge/poll", old_ts, body)
        st, _, _ = _http_json(
            f"{self.base}/edge/poll",
            method="POST",
            body=body,
            headers={
                "Content-Type": "application/json",
                "X-Avalon-Node": "local-node",
                "X-Avalon-Timestamp": old_ts,
                "X-Avalon-Signature": sig,
            },
        )
        self.assertEqual(st, 401)

        # Offline local node causes bounded 504 on /mcp.
        self.hub.request_timeout = 0.25
        tok = self.hub.sign_access_token(
            sub="muse-user", node_id="local-node", scopes=("mcp:read",), client_id="muse-connector"
        )["access_token"]
        st_to, _, body_to = _http_json(
            f"{self.base}/mcp",
            method="POST",
            headers={"Authorization": f"Bearer {tok}"},
            body={"jsonrpc": "2.0", "id": 99, "method": "ping"},
        )
        self.assertEqual(st_to, 504)
        self.assertEqual(body_to["error"]["code"], -32001)

    def test_edge_status_local_only_and_configured_offline(self):
        with tempfile.TemporaryDirectory(prefix="avalon-edge-st-") as tmp:
            state = Path(tmp)
            st_local = edge_client.edge_status(state)
            self.assertFalse(st_local["configured"])
            self.assertFalse(st_local["connected"])
            self.assertEqual(st_local["mode"], "local-only")
            self.assertEqual(st_local["inbound_ports"], 0)
            self.assertEqual(st_local["active_tunnels"], 0)

            (state / "edge.json").write_text(
                json.dumps({
                    "edge_url": "https://user:pass@edge.example.invalid:8443/relay?token=secret",
                    "node_id": "home-avalon",
                    "allowed_tools": ["relay_whoami", "roundtable_read"],
                }),
                encoding="utf-8",
            )
            st_cfg = edge_client.edge_status(state)
            self.assertTrue(st_cfg["configured"])
            self.assertFalse(st_cfg["connected"])
            self.assertEqual(st_cfg["mode"], "edge-outbound")
            self.assertEqual(st_cfg["edge_url"], "https://edge.example.invalid:8443/relay")
            self.assertNotIn("pass", json.dumps(st_cfg))
            self.assertNotIn("secret", json.dumps(st_cfg))

    def test_edge_client_forwards_to_real_loopback_handoff_mcp_http_server(self):
        with tempfile.TemporaryDirectory(prefix="avalon-edge-e2e-") as tmp:
            state = Path(tmp) / "state"
            init_demo_state(state, seed_demo=True)
            token = (state / "tokens" / "backend").read_text(encoding="utf-8").strip()

            relay = relay_server.Relay(("127.0.0.1", 0), state)
            relay_thread = threading.Thread(target=relay.serve_forever, daemon=True)
            relay_thread.start()

            mcp_srv = handoff_mcp.create_http_server(f"http://127.0.0.1:{relay.server_port}", "127.0.0.1", 0)
            mcp_thread = threading.Thread(target=mcp_srv.serve_forever, daemon=True)
            mcp_thread.start()

            client = edge_client.EdgeClient(
                edge_url=self.base,
                node_id="local-node",
                node_secret=self.node_secret,
                local_mcp_url=f"http://127.0.0.1:{mcp_srv.server_port}/mcp",
                local_actor_token=token,
                allowed_tools={"relay_whoami", "roundtable_list"},
                poll_wait=0.2,
            )
            client.start()
            try:
                tok = self.hub.sign_access_token(
                    sub="remote-muse",
                    node_id="local-node",
                    scopes=("mcp:read",),
                    client_id="muse-connector",
                )["access_token"]
                st, _, body = _http_json(
                    f"{self.base}/mcp",
                    method="POST",
                    headers={"Authorization": f"Bearer {tok}"},
                    body={"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "relay_whoami", "arguments": {}}},
                )
                self.assertEqual(st, 200)
                self.assertFalse(body["result"]["isError"])
                self.assertEqual(body["result"]["structuredContent"]["id"], "backend")

                # Verify tools/list through real loopback HTTP server is still filtered to local allowlist!
                st_l, _, body_l = _http_json(
                    f"{self.base}/mcp",
                    method="POST",
                    headers={"Authorization": f"Bearer {tok}"},
                    body={"jsonrpc": "2.0", "id": 8, "method": "tools/list"},
                )
                self.assertEqual(st_l, 200)
                tool_names = {t["name"] for t in body_l["result"]["tools"]}
                self.assertEqual(tool_names, {"relay_whoami", "roundtable_list"})
            finally:
                client.stop()
                mcp_srv.shutdown()
                mcp_srv.server_close()
                mcp_thread.join(timeout=3)
                relay.shutdown()
                relay.server_close()
                relay_thread.join(timeout=3)


if __name__ == "__main__":
    unittest.main()
