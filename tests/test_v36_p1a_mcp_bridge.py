"""Phase 1A tests for standard GET /mcp SSE, 9 new MCP tools, SEP-1865 inbox app,
Vault resource/prompt, thin Antigravity lifecycle hook plugin, and native-bridge sendNotification.
"""
from __future__ import annotations

from contextlib import closing
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from urllib.parse import parse_qs, urlsplit
import uuid

from desk.admin import init
from desk.event_bus import EventBus
from desk.handoff_mcp import (
    AVALON_INBOX_APP_MIME,
    AVALON_INBOX_APP_RESOURCE_META,
    AVALON_INBOX_APP_URI,
    AVALON_INBOX_TOOL_META,
    DEFAULT_PROTOCOL_VERSION,
    PROMPTS_BY_NAME,
    RESOURCE_TEMPLATES,
    TOOL_NAMES,
    TOOLS,
    TOOLS_BY_NAME,
    RelayMCPBridge,
    ToolValidationError,
    _build_sdk_model,
    create_http_server,
    init_actor,
    list_mcp_resources,
    render_avalon_inbox_app_html,
    serve_stdio_stdlib,
    validate_tool_arguments,
)
from desk.server import Relay


REPO_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = REPO_ROOT / "integrations" / "antigravity-plugin"
HOOK_SCRIPT = PLUGIN_DIR / "scripts" / "avalon_hook.py"
INSTALL_SCRIPT = PLUGIN_DIR / "install_local.py"


def _http_req(
    port: int,
    method: str,
    path: str,
    *,
    token: str | None = None,
    body: dict | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    req_headers: dict[str, str] = dict(headers or {})
    if token is not None:
        req_headers["Authorization"] = f"Bearer {token}"
    raw_body: bytes | None = None
    if body is not None:
        raw_body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    with closing(HTTPConnection("127.0.0.1", port, timeout=10)) as conn:
        if "Host" in req_headers or "host" in req_headers:
            conn.putrequest(method, path, skip_host=True)
            for k, v in req_headers.items():
                conn.putheader(k, v)
            if raw_body is not None:
                conn.putheader("Content-Length", str(len(raw_body)))
            conn.endheaders(raw_body)
        else:
            conn.request(method, path, body=raw_body, headers=req_headers)
        resp = conn.getresponse()
        data = resp.read()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, resp_headers, data


def _read_sse_events(resp, *, count: int, timeout: float = 4.0) -> tuple[list[dict], list[str]]:
    """Read `count` parsed SSE data events (plus any comment lines) from an open HTTPResponse."""
    events: list[dict] = []
    comments: list[str] = []
    done = threading.Event()

    def _reader():
        ev_id = None
        ev_type = None
        data_lines: list[str] = []
        try:
            while len(events) < count and not done.is_set():
                raw = resp.fp.readline(65536)
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                if line == "":
                    if data_lines:
                        events.append({
                            "id": ev_id,
                            "event": ev_type or "message",
                            "data": json.loads("\n".join(data_lines)),
                        })
                    ev_id = None
                    ev_type = None
                    data_lines = []
                    continue
                if line.startswith(":"):
                    comments.append(line[1:].strip())
                    continue
                field, sep, value = line.partition(":")
                if not sep:
                    continue
                if value.startswith(" "):
                    value = value[1:]
                if field == "id":
                    ev_id = value.strip()
                elif field == "event":
                    ev_type = value.strip()
                elif field == "data":
                    data_lines.append(value)
        except OSError:
            pass
        finally:
            done.set()

    t = threading.Thread(target=_reader, daemon=True)
    t.start()
    done.wait(timeout)
    return events, comments


class _MockPhase1ARelayHandler(BaseHTTPRequestHandler):
    """Lightweight stub Relay serving v3.6 Phase 1A routes for isolated MCP bridge & hook tests."""

    def log_message(self, fmt, *args):
        return

    def _check_auth(self) -> str | None:
        auth = self.headers.get("Authorization", "")
        if not auth.startswith("Bearer "):
            self._reply(401, {"error": "unauthorized"})
            return None
        tok = auth[7:].strip()
        actor = self.server.tokens.get(tok)
        if not actor:
            self._reply(401, {"error": "invalid token"})
            return None
        return actor

    def _reply(self, status: int, payload: dict) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError, OSError):
            return

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length <= 0:
            return {}
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def do_GET(self):
        actor = self._check_auth()
        if not actor:
            return
        if self.server.delay_seconds > 0:
            time.sleep(self.server.delay_seconds)
        parsed = urlsplit(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query, keep_blank_values=False)
        self.server.recorded.append(("GET", path, qs, None, actor))

        if path == "/api/me":
            self._reply(200, {
                "id": actor,
                "is_owner": actor == "owner",
                "is_collaborator": False,
                "scopes": ["demo"],
                "members": [{"id": actor, "role": "user" if actor == "owner" else "agent"}],
            })
            return

        if path.startswith("/api/threads/"):
            tid = path.split("/")[3]
            self._reply(200, {
                "id": tid,
                "title": "Phase 1A 协作帖",
                "scope": "demo",
                "messages": [{"id": str(uuid.uuid4()), "actor": actor, "text": "hello"}],
                "tasks": [],
            })
            return

        if path == "/api/desktop/envelopes":
            status = (qs.get("status") or ["ready"])[0]
            limit = int((qs.get("limit") or ["20"])[0])
            items = [e for e in self.server.envelopes if status == "all" or e["status"] == status]
            self._reply(200, {"ok": True, "actor": actor, "envelopes": items[:limit], "count": len(items[:limit])})
            return

        if path.startswith("/api/vault/docs/") and path.endswith("/content"):
            doc_id = path.split("/")[4]
            if doc_id == "forbidden-doc":
                self._reply(403, {"error": "forbidden"})
                return
            doc = self.server.vault_docs.get(doc_id)
            if not doc:
                self._reply(404, {"error": "not found"})
                return
            self._reply(200, {
                "ok": True,
                "doc_id": doc_id,
                "title": doc["title"],
                "mime_type": "text/markdown",
                "content": doc["content"],
                "offset": int((qs.get("offset") or ["0"])[0]),
                "limit_bytes": int((qs.get("limit_bytes") or ["65536"])[0]),
            })
            return

        self._reply(404, {"error": f"unknown GET {path}"})

    def do_POST(self):
        actor = self._check_auth()
        if not actor:
            return
        if self.server.delay_seconds > 0:
            time.sleep(self.server.delay_seconds)
        parsed = urlsplit(self.path)
        path = parsed.path
        body = self._read_json()
        self.server.recorded.append(("POST", path, {}, body, actor))

        if path == "/api/threads":
            tid = str(uuid.uuid4())
            self._reply(200, {"id": tid, "title": body.get("title"), "scope": body.get("scope")})
            return

        if path.startswith("/api/threads/") and path.endswith("/messages"):
            self._reply(200, {"id": str(uuid.uuid4()), "thread_id": path.split("/")[3], "text": body.get("text")})
            return

        if path.startswith("/api/threads/") and path.endswith("/invite"):
            self._reply(200, {
                "ok": True,
                "thread_id": path.split("/")[3],
                "participant": {"actor": body.get("target"), "context_mode": body.get("context_mode")},
            })
            return

        if path == "/api/desktop/sessions/register":
            self.server.sessions.append({**body, "actor": actor})
            self._reply(200, {"ok": True, "session_key": body.get("session_key") or "sess-1", "actor": actor})
            return

        if path.startswith("/api/desktop/envelopes/") and path.endswith("/ack"):
            eid = path.split("/")[4]
            for env in self.server.envelopes:
                if env["envelope_id"] == eid:
                    env["status"] = "acked"
            self._reply(200, {"ok": True, "envelope_id": eid, "status": "acked"})
            return

        if path == "/api/vault/docs":
            doc_id = f"vdoc-{len(self.server.vault_docs) + 1}"
            self.server.vault_docs[doc_id] = {
                "title": body.get("title", ""),
                "content": body.get("content", ""),
                "project": body.get("project", ""),
            }
            self._reply(200, {
                "ok": True,
                "doc_id": doc_id,
                "vault_path": f"vault/handoffs/{doc_id}.md",
                "mirrored": False,
            })
            return

        self._reply(404, {"error": f"unknown POST {path}"})


class TestPhase1AMCPStreamableSSE(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="avalon-p1a-sse-")
        self.state = Path(self.tmp.name) / ".relay"
        init(self.state, seed_demo=True)
        init_actor(self.state, "antigravity", name="Antigravity", location="Windows", scopes=["demo"])
        self.relay = Relay(("127.0.0.1", 0), self.state)
        self.relay.event_bus.heartbeat_seconds = 0.2
        self.relay_thread = threading.Thread(target=self.relay.serve_forever, daemon=True)
        self.relay_thread.start()
        self.relay_url = f"http://127.0.0.1:{self.relay.server_port}"

        self.owner_token = (self.state / "tokens" / "owner").read_text(encoding="utf-8").strip()
        self.backend_token = (self.state / "tokens" / "backend").read_text(encoding="utf-8").strip()
        self.agy_token = (self.state / "tokens" / "antigravity").read_text(encoding="utf-8").strip()

        self.mcp = create_http_server(
            self.relay_url,
            "127.0.0.1",
            0,
            state_dir=self.state,
            sse_keepalive_seconds=0.18,
        )
        self.mcp_thread = threading.Thread(target=self.mcp.serve_forever, daemon=True)
        self.mcp_thread.start()
        self.mcp_port = self.mcp.server_port

    def tearDown(self):
        self.mcp.shutdown()
        self.mcp.server_close()
        self.relay.shutdown()
        self.relay.server_close()
        self.tmp.cleanup()

    def _init_session(self, token: str) -> str:
        st, hdrs, _ = _http_req(
            self.mcp_port,
            "POST",
            "/mcp",
            token=token,
            body={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": DEFAULT_PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "p1a-sse-test"},
                },
            },
        )
        self.assertEqual(st, 200)
        return hdrs["mcp-session-id"]

    def test_non_sse_get_remains_405_and_sse_auth_guards(self):
        # Plain GET /mcp and Accept: application/json or */* keep returning 405.
        for accept in (None, "application/json", "*/*", "text/event-stream;q=0"):
            hdrs = {"Accept": accept} if accept is not None else {}
            st, rh, _ = _http_req(self.mcp_port, "GET", "/mcp", token=self.agy_token, headers=hdrs)
            self.assertEqual(st, 405, f"Expected 405 for Accept={accept!r}")
            self.assertEqual(rh.get("allow"), "POST, DELETE, OPTIONS")

        # SSE GET enforces auth (401), Origin (403), Host (421), protocol version (400), session checks (404/403).
        sse_hdr = {"Accept": "text/event-stream"}
        self.assertEqual(_http_req(self.mcp_port, "GET", "/mcp", headers=sse_hdr)[0], 401)
        self.assertEqual(
            _http_req(self.mcp_port, "GET", "/mcp", token=self.agy_token, headers={**sse_hdr, "Origin": "https://evil.example"})[0],
            403,
        )
        self.assertEqual(
            _http_req(self.mcp_port, "GET", "/mcp", token=self.agy_token, headers={**sse_hdr, "Host": "evil.example:8775"})[0],
            421,
        )
        self.assertEqual(
            _http_req(self.mcp_port, "GET", "/mcp", token=self.agy_token, headers={**sse_hdr, "MCP-Protocol-Version": "1999-01-01"})[0],
            400,
        )
        self.assertEqual(
            _http_req(self.mcp_port, "GET", "/mcp", token=self.agy_token, headers={**sse_hdr, "Mcp-Session-Id": "missing-sid"})[0],
            404,
        )
        owner_sid = self._init_session(self.owner_token)
        self.assertEqual(
            _http_req(self.mcp_port, "GET", "/mcp", token=self.agy_token, headers={**sse_hdr, "Mcp-Session-Id": owner_sid})[0],
            403,
        )

    def test_get_mcp_sse_bridges_relay_stream_notifications_last_event_id_keepalive_and_cleanup(self):
        agy_sid = self._init_session(self.agy_token)
        conn = HTTPConnection("127.0.0.1", self.mcp_port, timeout=5)
        try:
            conn.request(
                "GET",
                "/mcp",
                headers={
                    "Authorization": f"Bearer {self.agy_token}",
                    "Accept": "application/json, text/event-stream",
                    "Mcp-Session-Id": agy_sid,
                    "MCP-Protocol-Version": DEFAULT_PROTOCOL_VERSION,
                },
            )
            resp = conn.getresponse()
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.getheader("Content-Type"), "text/event-stream")
            self.assertEqual(resp.getheader("Cache-Control"), "no-cache")
            self.assertEqual(resp.getheader("MCP-Protocol-Version"), DEFAULT_PROTOCOL_VERSION)
            self.assertEqual(resp.getheader("Mcp-Session-Id"), agy_sid)

            # Give the Relay subscriber a moment to settle, then publish events on Relay EventBus.
            time.sleep(0.08)
            # 1) Unrelated envelope targeted at backend MUST NOT reach antigravity.
            self.relay.event_bus.publish(
                "envelope.ready",
                {
                    "envelope_id": "env-other",
                    "from_actor": "owner",
                    "target_actor": "backend",
                    "summary_160ch": "only for backend",
                },
            )
            # 2) Envelope targeted at antigravity MUST arrive as notifications/avalon/envelope.
            self.relay.event_bus.publish(
                "envelope.ready",
                {
                    "envelope_id": "env-agy-1",
                    "from_actor": "backend",
                    "target_actor": "antigravity",
                    "project_alias": "avalon",
                    "summary_160ch": "后端接口已就绪，请衔接前端",
                    "pull_command": "调用 avalon_inbox 提取 env-agy-1",
                    "token": "should-never-appear-in-sse",
                },
                actors={"owner", "antigravity"},
            )
            # 3) Thread message mentioning antigravity MUST arrive as notifications/avalon/message.
            self.relay.event_bus.publish(
                "message.created",
                {
                    "thread_id": str(uuid.uuid4()),
                    "actor": "backend",
                    "target": "antigravity",
                    "text": "@antigravity 请核对交接文档",
                },
                actors={"owner", "antigravity", "backend"},
            )

            events, comments = _read_sse_events(resp, count=2, timeout=3.0)
            self.assertEqual(len(events), 2, f"Expected 2 MCP notifications, got {events}")
            self.assertIn("connected", comments)

            ev1, ev2 = events
            self.assertEqual(ev1["event"], "message")
            self.assertEqual(ev1["data"]["jsonrpc"], "2.0")
            self.assertEqual(ev1["data"]["method"], "notifications/avalon/envelope")
            self.assertEqual(ev1["data"]["params"]["envelope_id"], "env-agy-1")
            self.assertNotIn("token", ev1["data"]["params"])

            self.assertEqual(ev2["data"]["method"], "notifications/avalon/message")
            self.assertIn("@antigravity", ev2["data"]["params"]["text"])

            id1 = int(ev1["id"])
            id2 = int(ev2["id"])
            self.assertGreater(id1, 0)
            self.assertGreater(id2, id1)

            # Wait briefly to confirm : keepalive heartbeat arrives while idle.
            _, idle_comments = _read_sse_events(resp, count=1, timeout=0.45)
            self.assertTrue(any("keepalive" in c for c in idle_comments), f"Expected keepalive comment, got {idle_comments}")
        finally:
            conn.close()

        # Verify Last-Event-ID replay skips already-delivered id1 & id2 and pushes newer id3.
        self.relay.event_bus.publish(
            "envelope.ready",
            {
                "envelope_id": "env-agy-2",
                "from_actor": "owner",
                "target_actor": "antigravity",
                "summary_160ch": "断线重连后的第二条交接单",
            },
            actors={"owner", "antigravity"},
        )
        conn2 = HTTPConnection("127.0.0.1", self.mcp_port, timeout=5)
        try:
            conn2.request(
                "GET",
                "/mcp",
                headers={
                    "Authorization": f"Bearer {self.agy_token}",
                    "Accept": "text/event-stream",
                    "Mcp-Session-Id": agy_sid,
                    "Last-Event-ID": str(id2),
                },
            )
            resp2 = conn2.getresponse()
            self.assertEqual(resp2.status, 200)
            replayed, _ = _read_sse_events(resp2, count=1, timeout=3.0)
            self.assertEqual(len(replayed), 1)
            self.assertEqual(replayed[0]["data"]["method"], "notifications/avalon/envelope")
            self.assertEqual(replayed[0]["data"]["params"]["envelope_id"], "env-agy-2")
            self.assertGreater(int(replayed[0]["id"]), id2)
        finally:
            conn2.close()

        # DELETE /mcp cleanly tears down an active SSE stream via session cancel_event.
        conn3 = HTTPConnection("127.0.0.1", self.mcp_port, timeout=5)
        try:
            conn3.request(
                "GET",
                "/mcp",
                headers={
                    "Authorization": f"Bearer {self.agy_token}",
                    "Accept": "text/event-stream",
                    "Mcp-Session-Id": agy_sid,
                },
            )
            resp3 = conn3.getresponse()
            self.assertEqual(resp3.status, 200)
            st_del, _, _ = _http_req(
                self.mcp_port, "DELETE", "/mcp", token=self.agy_token, headers={"Mcp-Session-Id": agy_sid}
            )
            self.assertEqual(st_del, 204)
            # Stream should reach EOF promptly after session deletion.
            tail = resp3.read(4096)
            self.assertIsInstance(tail, bytes)
        finally:
            conn3.close()

        # Verify Relay event_bus has zero leaked subscribers after client disconnects.
        deadline = time.monotonic() + 2.0
        while self.relay.event_bus.subscriber_count() > 0 and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual(self.relay.event_bus.subscriber_count(), 0)

    def test_injected_event_subscriber_bus_pushes_notifications(self):
        custom_bus = EventBus()
        srv = create_http_server(
            self.relay_url,
            "127.0.0.1",
            0,
            state_dir=self.state,
            event_subscriber=custom_bus,
            sse_keepalive_seconds=0.5,
        )
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.addCleanup(custom_bus.close)

        conn = HTTPConnection("127.0.0.1", srv.server_port, timeout=5)
        try:
            conn.request(
                "GET",
                "/mcp",
                headers={
                    "Authorization": f"Bearer {self.agy_token}",
                    "Accept": "text/event-stream",
                },
            )
            resp = conn.getresponse()
            self.assertEqual(resp.status, 200)
            time.sleep(0.05)
            custom_bus.publish(
                "envelope.ready",
                {"envelope_id": "env-injected-1", "from_actor": "saber", "target_actor": "antigravity"},
            )
            events, _ = _read_sse_events(resp, count=1, timeout=2.0)
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0]["data"]["method"], "notifications/avalon/envelope")
            self.assertEqual(events[0]["data"]["params"]["envelope_id"], "env-injected-1")
        finally:
            conn.close()


class TestPhase1AMCPToolsResourcesAndPrompts(unittest.TestCase):
    def setUp(self):
        self.mock_relay = ThreadingHTTPServer(("127.0.0.1", 0), _MockPhase1ARelayHandler)
        self.agy_token = "local-demo-agy-bearer-value"
        self.mock_relay.tokens = {self.agy_token: "antigravity"}
        self.mock_relay.delay_seconds = 0.0
        self.mock_relay.recorded = []
        self.mock_relay.sessions = []
        self.mock_relay.vault_docs = {
            "vdoc-seed": {
                "title": "架构交接",
                "content": "# 架构交接\n\n已完成 Vault 权威落盘与镜像校验。\n",
                "project": "avalon",
            }
        }
        self.mock_relay.envelopes = [
            {
                "envelope_id": "env-ready-1",
                "thread_id": str(uuid.uuid4()),
                "from_actor": "codex",
                "target_actor": "antigravity",
                "project_alias": "avalon",
                "vault_doc_id": "vdoc-seed",
                "vault_path": "vault/handoffs/vdoc-seed.md",
                "mirror_path": "/home/alice/avalon/.avalon/handoffs/vdoc-seed.md",
                "summary_160ch": "Phase 1A 契约已就绪，请检查前端信箱集成",
                "pull_command": "请读取 vdoc-seed 并处理 env-ready-1",
                "status": "ready",
                "created_at": "2026-12-14T04:00:00Z",
                "updated_at": "2026-12-14T04:00:00Z",
            }
        ]
        self.relay_thread = threading.Thread(target=self.mock_relay.serve_forever, daemon=True)
        self.relay_thread.start()
        self.relay_url = f"http://127.0.0.1:{self.mock_relay.server_port}"

        self.mcp = create_http_server(self.relay_url, "127.0.0.1", 0)
        self.mcp_thread = threading.Thread(target=self.mcp.serve_forever, daemon=True)
        self.mcp_thread.start()
        self.mcp_port = self.mcp.server_port

    def tearDown(self):
        self.mcp.shutdown()
        self.mcp.server_close()
        self.mock_relay.shutdown()
        self.mock_relay.server_close()

    def _rpc(self, method: str, params: dict | None = None, req_id: int = 1) -> dict:
        payload = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            payload["params"] = params
        st, _, raw = _http_req(self.mcp_port, "POST", "/mcp", token=self.agy_token, body=payload)
        self.assertEqual(st, 200)
        return json.loads(raw)

    def test_nine_new_tools_metadata_annotations_and_validation(self):
        new_tools = (
            "avalon_create_thread",
            "avalon_read_thread",
            "avalon_post_message",
            "avalon_invite_agent",
            "avalon_inbox",
            "avalon_ack_envelope",
            "avalon_bind_session",
            "vault_write_doc",
            "vault_read_doc",
        )
        for name in new_tools:
            self.assertIn(name, TOOL_NAMES)
            spec = TOOLS_BY_NAME[name]
            ann = spec["annotations"]
            for key in ("title", "readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint"):
                self.assertIn(key, ann, f"Missing annotation {key} on {name}")

        # Exact SEP-1865 _meta contract on avalon_inbox & app visibility on avalon_ack_envelope.
        self.assertEqual(TOOLS_BY_NAME["avalon_inbox"]["_meta"], AVALON_INBOX_TOOL_META)
        self.assertEqual(TOOLS_BY_NAME["avalon_inbox"]["_meta"]["ui"]["resourceUri"], "ui://avalon/inbox.html")
        self.assertEqual(
            TOOLS_BY_NAME["avalon_inbox"]["_meta"]["com.google.antigravity/ui"]["entrypoints"],
            [
                {"type": "aux_pane", "title": "Avalon 信箱"},
                {"type": "global", "title": "Avalon 信箱"},
            ],
        )
        self.assertIn("app", TOOLS_BY_NAME["avalon_ack_envelope"]["_meta"]["ui"]["visibility"])

        # Empty {} args MUST validate cleanly for avalon_inbox.
        self.assertEqual(validate_tool_arguments("avalon_inbox", {}), {})

        # Negative validation checks: traversal IDs, invalid UUIDs, unknown fields.
        for bad_tool, bad_args in (
            ("vault_read_doc", {"doc_id": "../secret"}),
            ("avalon_ack_envelope", {"envelope_id": "../../etc/passwd"}),
            ("avalon_read_thread", {"thread_id": "not-a-uuid"}),
            ("avalon_inbox", {"unexpected_key": 1}),
            ("avalon_create_thread", {"title": "only title"}),
        ):
            with self.assertRaises(ToolValidationError, msg=f"Should reject {bad_tool}({bad_args})"):
                validate_tool_arguments(bad_tool, bad_args)

        # SDK model helper preserves `_meta` for both Pydantic-v2 style and kwargs fallback.
        class _FakePydantic:
            @classmethod
            def model_validate(cls, data):
                return ("validated", data)

        class _FakeKwargs:
            def __init__(self, **kw):
                self.kw = kw

        self.assertEqual(_build_sdk_model(_FakePydantic, {"name": "avalon_inbox", "_meta": AVALON_INBOX_TOOL_META})[1]["_meta"], AVALON_INBOX_TOOL_META)
        self.assertEqual(_build_sdk_model(_FakeKwargs, {"name": "avalon_inbox", "_meta": AVALON_INBOX_TOOL_META}).kw["meta"], AVALON_INBOX_TOOL_META)

    def test_all_nine_tools_over_http_and_stdlib_stdio(self):
        tid = str(uuid.uuid4())

        # 1) Streamable HTTP calls for all 9 tools.
        calls = [
            ("avalon_create_thread", {"title": "联调讨论", "scope": "demo", "max_agent_hops": 3}),
            ("avalon_read_thread", {"thread_id": tid}),
            ("avalon_post_message", {"thread_id": tid, "text": "@codex 已就绪", "target": "codex"}),
            ("avalon_invite_agent", {"thread_id": tid, "target": "codex@node-linux", "context_mode": "summary_and_vault"}),
            ("avalon_inbox", {}),
            ("avalon_bind_session", {"session_key": "agy:conv-1", "cwd": "/home/alice/avalon", "conversation_id": "conv-1"}),
            ("vault_write_doc", {"project": "avalon", "title": "设计纪要", "content": "# 设计\n内容"}),
            ("vault_read_doc", {"doc_id": "vdoc-seed", "offset": 0, "limit_bytes": 4096}),
            ("avalon_ack_envelope", {"envelope_id": "env-ready-1", "note": "已接手处理"}),
        ]
        for idx, (tname, targs) in enumerate(calls, start=10):
            resp = self._rpc("tools/call", {"name": tname, "arguments": targs}, req_id=idx)
            self.assertNotIn("error", resp, f"Tool {tname} returned JSON-RPC error: {resp}")
            result = resp["result"]
            self.assertFalse(result["isError"], f"Tool {tname} failed: {result}")
            self.assertTrue(result["content"] and result["content"][0]["type"] == "text")
            self.assertIsInstance(result["structuredContent"], dict)
            if tname == "avalon_inbox":
                self.assertEqual(result["structuredContent"]["status"], "ready")
                self.assertEqual(result["structuredContent"]["count"], 1)
                self.assertEqual(result["structuredContent"]["envelopes"][0]["envelope_id"], "env-ready-1")
            elif tname == "vault_read_doc":
                self.assertIn("Vault 权威落盘", result["structuredContent"]["content"])
            elif tname == "avalon_ack_envelope":
                self.assertEqual(result["structuredContent"]["status"], "acked")

        # Verify expected HTTP routes were invoked on Relay.
        routes = [(m, p) for m, p, _, _, _ in self.mock_relay.recorded]
        self.assertIn(("POST", "/api/threads"), routes)
        self.assertIn(("GET", f"/api/threads/{tid}"), routes)
        self.assertIn(("POST", f"/api/threads/{tid}/messages"), routes)
        self.assertIn(("POST", f"/api/threads/{tid}/invite"), routes)
        self.assertIn(("GET", "/api/desktop/envelopes"), routes)
        self.assertIn(("POST", "/api/desktop/sessions/register"), routes)
        self.assertIn(("POST", "/api/vault/docs"), routes)
        self.assertIn(("GET", "/api/vault/docs/vdoc-seed/content"), routes)
        self.assertIn(("POST", "/api/desktop/envelopes/env-ready-1/ack"), routes)

        # 2) Pure stdlib stdio mode (`serve_stdio_stdlib`) supports all 9 tools, resources, and prompts.
        self.mock_relay.envelopes[0]["status"] = "ready"
        bridge = RelayMCPBridge(self.relay_url, self.agy_token, "antigravity")
        stdio_reqs = [
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "avalon_inbox", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "vault_read_doc", "arguments": {"doc_id": "vdoc-seed"}}},
            {"jsonrpc": "2.0", "id": 4, "method": "resources/list", "params": {}},
            {"jsonrpc": "2.0", "id": 5, "method": "resources/read", "params": {"uri": AVALON_INBOX_APP_URI}},
            {"jsonrpc": "2.0", "id": 6, "method": "resources/read", "params": {"uri": "avalon://vault/docs/vdoc-seed"}},
            {"jsonrpc": "2.0", "id": 7, "method": "prompts/get", "params": {"name": "avalon_extract_envelope", "arguments": {"envelope_id": "env-ready-1", "vault_doc_id": "vdoc-seed"}}},
        ]
        in_buf = io.StringIO("\n".join(json.dumps(r, ensure_ascii=False) for r in stdio_reqs) + "\n")
        out_buf = io.StringIO()
        serve_stdio_stdlib(bridge, heartbeat_seconds=0, stdin=in_buf, stdout=out_buf)
        responses = [json.loads(line) for line in out_buf.getvalue().splitlines() if line.strip()]
        self.assertEqual(len(responses), len(stdio_reqs))

        # Check tools/list exposes avalon_inbox _meta.
        listed_tools = {t["name"]: t for t in responses[0]["result"]["tools"]}
        self.assertEqual(listed_tools["avalon_inbox"]["_meta"], AVALON_INBOX_TOOL_META)
        # Check avalon_inbox {} over stdio.
        self.assertEqual(responses[1]["result"]["structuredContent"]["count"], 1)
        # Check vault_read_doc over stdio.
        self.assertIn("架构交接", responses[2]["result"]["structuredContent"]["content"])
        # Check ui://avalon/inbox.html in resources/list & resources/read.
        res_map = {r["uri"]: r for r in responses[3]["result"]["resources"]}
        self.assertIn(AVALON_INBOX_APP_URI, res_map)
        self.assertEqual(res_map[AVALON_INBOX_APP_URI]["mimeType"], AVALON_INBOX_APP_MIME)
        self.assertEqual(res_map[AVALON_INBOX_APP_URI]["_meta"], AVALON_INBOX_APP_RESOURCE_META)

        app_content = responses[4]["result"]["contents"][0]
        self.assertEqual(app_content["mimeType"], "text/html;profile=mcp-app")
        self.assertEqual(app_content["_meta"], {"ui": {"prefersBorder": False}})
        self.assertIn("ui/initialize", app_content["text"])
        self.assertIn("ui/notifications/initialized", app_content["text"])
        self.assertIn("ui/notifications/tool-result", app_content["text"])
        self.assertIn("ui/message", app_content["text"])
        self.assertIn("com.google.antigravity/toggle-aux-pane", app_content["text"])
        self.assertIn("avalon_ack_envelope", app_content["text"])
        self.assertIn("--color-background-primary", app_content["text"])
        self.assertNotRegex(app_content["text"], r"https?://")

        # Check avalon://vault/docs/{id} read over stdio.
        vault_res = responses[5]["result"]["contents"][0]
        self.assertEqual(vault_res["mimeType"], "text/markdown")
        self.assertIn("已完成 Vault 权威落盘", vault_res["text"])

        # Check avalon_extract_envelope prompt over stdio.
        prompt_text = responses[6]["result"]["messages"][0]["content"]["text"]
        self.assertIn("env-ready-1", prompt_text)
        self.assertIn("vdoc-seed", prompt_text)
        self.assertIn("avalon_ack_envelope", prompt_text)

    def test_resources_and_prompts_over_http_and_security_edges(self):
        # resources/list & resources/templates/list
        rl = self._rpc("resources/list", req_id=1)
        uris = {r["uri"]: r for r in rl["result"]["resources"]}
        self.assertIn(AVALON_INBOX_APP_URI, uris)
        self.assertEqual(uris[AVALON_INBOX_APP_URI]["mimeType"], AVALON_INBOX_APP_MIME)

        rt = self._rpc("resources/templates/list", req_id=2)
        tpls = {t["uriTemplate"] for t in rt["result"]["resourceTemplates"]}
        self.assertIn("avalon://vault/docs/{id}", tpls)

        # resources/read ui://avalon/inbox.html & unknown ui:// resource
        ui_res = self._rpc("resources/read", {"uri": AVALON_INBOX_APP_URI}, req_id=3)
        self.assertEqual(ui_res["result"]["contents"][0]["mimeType"], AVALON_INBOX_APP_MIME)
        self.assertEqual(ui_res["result"]["contents"][0]["text"], render_avalon_inbox_app_html())
        ui_404 = self._rpc("resources/read", {"uri": "ui://avalon/other.html"}, req_id=4)
        self.assertEqual(ui_404["error"]["code"], -32002)

        # resources/read avalon://vault/docs/{id}: ok, 404 (-32002), 403 (-32003), traversal (-32602)
        v_ok = self._rpc("resources/read", {"uri": "avalon://vault/docs/vdoc-seed"}, req_id=5)
        self.assertIn("架构交接", v_ok["result"]["contents"][0]["text"])
        v_404 = self._rpc("resources/read", {"uri": "avalon://vault/docs/no-such-doc"}, req_id=6)
        self.assertEqual(v_404["error"]["code"], -32002)
        v_403 = self._rpc("resources/read", {"uri": "avalon://vault/docs/forbidden-doc"}, req_id=7)
        self.assertEqual(v_403["error"]["code"], -32003)
        v_trav = self._rpc("resources/read", {"uri": "avalon://vault/docs/%2e%2e/tokens/owner"}, req_id=8)
        self.assertEqual(v_trav["error"]["code"], -32602)

        # prompts/list & prompts/get avalon_extract_envelope
        self.assertIn("avalon_extract_envelope", PROMPTS_BY_NAME)
        pg_ok = self._rpc(
            "prompts/get",
            {"name": "avalon_extract_envelope", "arguments": {"envelope_id": "env-ready-1"}},
            req_id=9,
        )
        self.assertIn("env-ready-1", pg_ok["result"]["messages"][0]["content"]["text"])
        pg_bad = self._rpc(
            "prompts/get",
            {"name": "avalon_extract_envelope", "arguments": {"envelope_id": "../bad"}},
            req_id=10,
        )
        self.assertEqual(pg_bad["error"]["code"], -32602)


class TestPhase1AAntigravityPluginAndNativeBridge(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="avalon-p1a-plugin-")
        self.state = Path(self.tmp.name) / ".relay"
        (self.state / "tokens").mkdir(parents=True, exist_ok=True)
        self.secret_token = "local-test-antigravity-token-xyz"
        (self.state / "tokens" / "antigravity").write_text(self.secret_token + "\n", encoding="utf-8")
        self.dedup_file = Path(self.tmp.name) / "dedup.json"

        self.mock_relay = ThreadingHTTPServer(("127.0.0.1", 0), _MockPhase1ARelayHandler)
        self.mock_relay.tokens = {self.secret_token: "antigravity"}
        self.mock_relay.delay_seconds = 0.0
        self.mock_relay.recorded = []
        self.mock_relay.sessions = []
        self.mock_relay.vault_docs = {}
        self.mock_relay.envelopes = [
            {
                "envelope_id": "env-hook-1",
                "from_actor": "codex",
                "target_actor": "antigravity",
                "project_alias": "avalon",
                "summary_160ch": "核心 API 已交付，请验收前端面板",
                "pull_command": "调用 avalon_inbox 拉取 env-hook-1",
                "mirror_path": "/home/alice/avalon/.avalon/handoffs/env-hook-1.md",
                "status": "ready",
                "updated_at": "2026-12-14T04:10:00Z",
            }
        ]
        self.relay_thread = threading.Thread(target=self.mock_relay.serve_forever, daemon=True)
        self.relay_thread.start()
        self.relay_url = f"http://127.0.0.1:{self.mock_relay.server_port}"

    def tearDown(self):
        self.mock_relay.shutdown()
        self.mock_relay.server_close()
        self.tmp.cleanup()

    def _run_hook(self, payload: dict | str, *, env_overrides: dict[str, str] | None = None) -> tuple[int, dict, float]:
        env = dict(os.environ)
        env["AVALON_RELAY_URL"] = self.relay_url
        env["AVALON_STATE_DIR"] = str(self.state)
        env["AVALON_HOOK_STATE_FILE"] = str(self.dedup_file)
        if env_overrides:
            env.update(env_overrides)
        stdin_text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
        t0 = time.monotonic()
        proc = subprocess.run(
            [sys.executable, str(HOOK_SCRIPT)],
            input=stdin_text,
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            cwd=str(PLUGIN_DIR),
            timeout=5,
        )
        elapsed = time.monotonic() - t0
        out = json.loads(proc.stdout.strip())
        return proc.returncode, out, elapsed

    def test_plugin_manifest_hooks_schema_and_zero_secrets(self):
        plugin_meta = json.loads((PLUGIN_DIR / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(plugin_meta["name"], "avalon")
        self.assertEqual(plugin_meta["version"], "1.0.0")
        self.assertTrue(plugin_meta["description"])

        hooks_cfg = json.loads((PLUGIN_DIR / "hooks.json").read_text(encoding="utf-8"))
        self.assertIn("avalon-desktop-bridge", hooks_cfg)
        spec = hooks_cfg["avalon-desktop-bridge"]
        for ev in ("SessionStart", "PreInvocation", "Stop"):
            handlers = spec[ev]
            self.assertIsInstance(handlers, list)
            self.assertEqual(len(handlers), 1)
            self.assertNotIn("matcher", handlers[0])
            self.assertNotIn("hooks", handlers[0])
            self.assertEqual(handlers[0]["type"], "command")
            self.assertEqual(handlers[0]["timeout"], 3)
            self.assertIn("scripts/avalon_hook.py", handlers[0]["command"])

        # Confirm zero hardcoded secrets across all plugin files.
        for path in PLUGIN_DIR.rglob("*"):
            if path.is_file():
                txt = path.read_text(encoding="utf-8")
                self.assertNotRegex(txt, r"Bearer\s+[A-Za-z0-9_.-]{16,}")
                self.assertNotRegex(txt, r"sk-[A-Za-z0-9_-]{20,}")

    def test_hook_session_start_stop_and_pre_invocation_with_dedup(self):
        conv_id = "conv-demo-001"
        ws = "/home/alice/avalon"

        # 1) SessionStart registers session and outputs {}.
        rc, out, _ = self._run_hook({
            "hookEventName": "SessionStart",
            "conversationId": conv_id,
            "cwd": ws,
            "workspacePaths": [ws],
        })
        self.assertEqual(rc, 0)
        self.assertEqual(out, {})
        self.assertEqual(len(self.mock_relay.sessions), 1)
        self.assertEqual(self.mock_relay.sessions[0]["conversation_id"], conv_id)
        self.assertEqual(self.mock_relay.sessions[0]["project_path"], ws)
        self.assertEqual(self.mock_relay.sessions[0]["project_alias"], "avalon")

        # 2) PreInvocation injects non-blocking systemMessage + metadata.user_markdown.
        rc, out, _ = self._run_hook({
            "hookEventName": "PreInvocation",
            "conversationId": conv_id,
            "cwd": ws,
            "invocationNum": 1,
        })
        self.assertEqual(rc, 0)
        self.assertEqual(out["terminationBehavior"], "")
        self.assertEqual(len(out["injectSteps"]), 1)
        sys_msg = out["injectSteps"][0]["systemMessage"]
        self.assertIn("env-hook-1", sys_msg["systemMessage"])
        user_md = sys_msg["metadata"]["user_markdown"]
        self.assertIn("codex", user_md)
        self.assertIn("核心 API 已交付", user_md)
        self.assertIn("avalon_inbox", user_md)
        # Zero token leakage in stdout!
        self.assertNotIn(self.secret_token, json.dumps(out, ensure_ascii=False))

        # 3) Second PreInvocation in same conversation with unchanged envelope is deduplicated -> {}.
        rc2, out2, _ = self._run_hook({
            "hookEventName": "PreInvocation",
            "conversationId": conv_id,
            "cwd": ws,
            "invocationNum": 2,
        })
        self.assertEqual(rc2, 0)
        self.assertEqual(out2, {})

        # 4) Different conversationId or updated envelope triggers reminder again.
        rc3, out3, _ = self._run_hook({
            "hookEventName": "PreInvocation",
            "conversationId": "conv-demo-002",
            "cwd": ws,
            "invocationNum": 1,
        })
        self.assertEqual(rc3, 0)
        self.assertEqual(len(out3["injectSteps"]), 1)

        # 5) Stop registers session and outputs {}.
        rc_stop, out_stop, _ = self._run_hook({
            "hookEventName": "Stop",
            "conversationId": conv_id,
            "cwd": ws,
            "terminationReason": "NO_TOOL_CALL",
        })
        self.assertEqual(rc_stop, 0)
        self.assertEqual(out_stop, {})
        self.assertEqual(len(self.mock_relay.sessions), 2)

    def test_hook_fail_open_on_timeout_missing_token_and_bad_input(self):
        # 1) Slow Relay (> 0.35s) MUST abort promptly and return {} without blocking!
        self.mock_relay.delay_seconds = 1.2
        rc, out, elapsed = self._run_hook({
            "hookEventName": "PreInvocation",
            "conversationId": "conv-slow",
        })
        self.assertEqual(rc, 0)
        self.assertEqual(out, {})
        self.assertLess(elapsed, 1.15, f"Hook took too long ({elapsed:.2f}s) on slow Relay")

        # 2) Missing token directory -> silent {}
        empty_state = Path(self.tmp.name) / "no-tokens"
        empty_state.mkdir(exist_ok=True)
        rc_no_tok, out_no_tok, _ = self._run_hook(
            {"hookEventName": "PreInvocation", "conversationId": "conv-notok"},
            env_overrides={"AVALON_STATE_DIR": str(empty_state)},
        )
        self.assertEqual(rc_no_tok, 0)
        self.assertEqual(out_no_tok, {})

        # 3) Malformed stdin JSON -> silent {}
        rc_bad, out_bad, _ = self._run_hook("{not valid json")
        self.assertEqual(rc_bad, 0)
        self.assertEqual(out_bad, {})

    def test_install_local_dry_run_and_safe_install_preserves_siblings(self):
        plugins_root = Path(self.tmp.name) / "plugins"
        sibling = plugins_root / "other-plugin"
        sibling.mkdir(parents=True, exist_ok=True)
        (sibling / "plugin.json").write_text('{"name": "other-plugin"}\n', encoding="utf-8")
        target = plugins_root / "avalon"

        # --dry-run writes nothing
        dry = subprocess.run(
            [sys.executable, str(INSTALL_SCRIPT), "--target-dir", str(target), "--dry-run", "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        )
        dry_report = json.loads(dry.stdout)
        self.assertTrue(dry_report["ok"])
        self.assertTrue(dry_report["dry_run"])
        self.assertFalse(target.exists())

        # Real install writes plugin files, pins absolute Python path, and leaves sibling intact
        real = subprocess.run(
            [sys.executable, str(INSTALL_SCRIPT), "--target-dir", str(target), "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        )
        real_report = json.loads(real.stdout)
        self.assertTrue(real_report["ok"])
        self.assertFalse(real_report["dry_run"])
        self.assertTrue((target / "plugin.json").is_file())
        self.assertTrue((target / "hooks.json").is_file())
        self.assertTrue((target / "scripts" / "avalon_hook.py").is_file())
        self.assertEqual((sibling / "plugin.json").read_text(encoding="utf-8"), '{"name": "other-plugin"}\n')

        installed_hooks = json.loads((target / "hooks.json").read_text(encoding="utf-8"))
        pinned_exe = str(Path(sys.executable).resolve())
        for ev in ("SessionStart", "PreInvocation", "Stop"):
            cmd = installed_hooks["avalon-desktop-bridge"][ev][0]["command"]
            self.assertIn(pinned_exe, cmd)
            self.assertIn("scripts/avalon_hook.py", cmd)

    def test_native_bridge_exposes_send_notification(self):
        bridge_js = (REPO_ROOT / "web" / "native-bridge.js").read_text(encoding="utf-8")
        self.assertIn("sendNotification(", bridge_js)
        self.assertIn("send_native_notification", bridge_js)

        node_script = (
            "const fs = require('fs');\n"
            "const vm = require('vm');\n"
            "const calls = [];\n"
            "const sandbox = { window: { __TAURI__: { core: { invoke: (cmd, args) => { calls.push([cmd, args]); return Promise.resolve('ok'); } } } }, navigator: {} };\n"
            "sandbox.globalThis = sandbox;\n"
            f"vm.runInNewContext(fs.readFileSync({json.dumps(str(REPO_ROOT / 'web' / 'native-bridge.js'))}, 'utf8'), sandbox);\n"
            "sandbox.window.__AVALON_NATIVE__.sendNotification('Avalon 交接', '收到新交接单').then((res) => {\n"
            "  console.log(JSON.stringify({ res, calls }));\n"
            "});\n"
        )
        proc = subprocess.run(["node", "-e", node_script], capture_output=True, text=True, encoding="utf-8", timeout=5)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        parsed = json.loads(proc.stdout.strip())
        self.assertEqual(parsed["res"], "ok")
        self.assertEqual(parsed["calls"], [["send_native_notification", {"title": "Avalon 交接", "body": "收到新交接单"}]])


if __name__ == "__main__":
    unittest.main()
