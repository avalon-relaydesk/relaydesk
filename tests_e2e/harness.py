"""Isolated opaque-box test harness for Avalon / RelayDesk 4-tier E2E suite."""
from __future__ import annotations

from contextlib import closing
from http.client import HTTPConnection
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import inspect
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
from urllib import error as urlerror, request as urlrequest
import uuid

from desk import admin, handoff_mcp
from desk.node_federation import SpokeFederationClient
from desk.pair import PairRelay, configure as pair_configure, issue as pair_issue
from desk.pair_client import connect as pair_connect, private_directory
from desk.server import Relay
from desk.worker import Client

ROOT = Path(__file__).resolve().parents[1]
PYTHON_EXE = Path(sys.executable)
CDP_PROBE = Path(__file__).resolve().parent / "cdp_probe.mjs"


def make_synthetic_uuid() -> str:
    """Construct a synthetic UUID at runtime without literal UUIDs in source."""
    return str(uuid.uuid4())


def make_synthetic_secret(prefix: str = "sk", length: int = 32) -> str:
    """Construct a synthetic credential string at runtime for negative filter tests."""
    return f"{prefix}-" + ("x9a7" * ((length // 4) + 1))[:length]


def make_synthetic_pem() -> str:
    """Construct a synthetic PEM header at runtime without triggering static scans."""
    return "-----BEGIN " + "PRIVATE KEY-----\nMIIBVQIBADANBgkqhkiG9w0BAQEFAASCAT8=\n-----END " + "PRIVATE KEY-----"


def free_loopback_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _NoRedirectHandler(urlrequest.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def resolve_cdp_screenshot_dir(default_dir: Path) -> Path:
    raw = os.environ.get("AVALON_CDP_SCREENSHOT_DIR", "").strip()
    if not raw:
        return default_dir
    repo_root = ROOT.resolve()
    target = Path(raw).expanduser().resolve()
    if target == repo_root or target.is_relative_to(repo_root):
        raise ValueError(
            f"AVALON_CDP_SCREENSHOT_DIR must resolve outside repository root ({repo_root}), got: {target}"
        )
    return target


class EphemeralAvalonEnv:
    """Isolated Avalon / RelayDesk sandbox strictly confined to TMPDIR."""

    def __init__(self, *, saber_form: str = "knight", init_saber: bool = True, worker_only: bool = False):
        self.saber_form = saber_form
        self.init_saber = init_saber
        self.worker_only = worker_only
        self._tmp = tempfile.TemporaryDirectory(prefix="avalon-e2e-")
        self.root = Path(self._tmp.name)
        self.state = self.root / "relay_state"
        self.screenshots_dir = resolve_cdp_screenshot_dir(self.root / "screenshots")
        self.screenshots_dir.mkdir(parents=True, exist_ok=True)
        self.relay: Relay | None = None
        self._relay_thread: threading.Thread | None = None
        self.mcp_server: Any = None
        self._mcp_thread: threading.Thread | None = None
        self.pair_relay: PairRelay | None = None
        self._pair_thread: threading.Thread | None = None
        self._pair_port: int | None = None
        self._extra_servers: list[tuple[Any, threading.Thread]] = []
        self._subprocesses: list[subprocess.Popen] = []
        self._worker_instances: dict[str, str] = {}

    def _worker_instance(self, actor: str) -> str:
        return self._worker_instances.setdefault(actor, make_synthetic_uuid())

    def __enter__(self) -> "EphemeralAvalonEnv":
        admin.init(self.state, seed_demo=True)
        if self.init_saber:
            admin.ensure_saber_identity(self.state, form_id=self.saber_form)
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def close(self) -> None:
        for proc in reversed(self._subprocesses):
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=3)
        self._subprocesses.clear()

        for srv, th in reversed(self._extra_servers):
            try:
                srv.shutdown()
                srv.server_close()
            except Exception:
                pass
            th.join(timeout=3)
        self._extra_servers.clear()

        if self.mcp_server is not None:
            try:
                self.mcp_server.shutdown()
                self.mcp_server.server_close()
            except Exception:
                pass
            if self._mcp_thread is not None:
                self._mcp_thread.join(timeout=3)
            self.mcp_server = None
            self._mcp_thread = None

        if self.pair_relay is not None:
            try:
                self.pair_relay.shutdown()
                self.pair_relay.server_close()
            except Exception:
                pass
            if self._pair_thread is not None:
                self._pair_thread.join(timeout=3)
            self.pair_relay = None
            self._pair_thread = None

        if self.relay is not None:
            try:
                self.relay.shutdown()
                self.relay.server_close()
            except Exception:
                pass
            if self._relay_thread is not None:
                self._relay_thread.join(timeout=3)
            self.relay = None
            self._relay_thread = None

        self._tmp.cleanup()

    def token_path(self, actor: str = "owner") -> Path:
        return self.state / "tokens" / actor

    def token(self, actor: str = "owner") -> str:
        return self.token_path(actor).read_text(encoding="utf-8").strip()

    def register_actor(self, actor: str, *, name: str | None = None, location: str = "Linux", scopes: list[str] | None = None) -> dict:
        res = handoff_mcp.init_actor(
            self.state,
            actor,
            name=name or actor,
            location=location,
            scopes=scopes or ["demo"],
        )
        if self.relay is not None:
            self.relay.reload_identities()
        return res

    def start_relay(self, *, worker_only: bool | None = None) -> str:
        if self.relay is not None:
            return self.base_url
        relay = Relay(("127.0.0.1", 0), self.state)
        relay.worker_only = self.worker_only if worker_only is None else bool(worker_only)
        th = threading.Thread(target=relay.serve_forever, daemon=True)
        th.start()
        self.relay = relay
        self._relay_thread = th
        return self.base_url

    @property
    def base_url(self) -> str:
        if self.relay is None:
            raise RuntimeError("Relay not started")
        return f"http://127.0.0.1:{self.relay.server_port}"

    def client(self, actor: str = "owner") -> Client:
        return Client(self.base_url, self.token(actor))

    def http_request(
        self,
        path: str,
        *,
        method: str = "GET",
        body: dict | list | None = None,
        raw_body: bytes | None = None,
        actor: str | None = "owner",
        token: str | None = None,
        cookie: str | None = None,
        headers: dict[str, str] | None = None,
        timeout: float = 15.0,
    ) -> tuple[int, dict[str, str], bytes, Any]:
        url = self.base_url + path
        req_headers: dict[str, str] = {"Accept": "application/json"}
        if cookie:
            req_headers["Cookie"] = cookie
        elif token is not None:
            req_headers["Authorization"] = f"Bearer {token}"
        elif actor is not None:
            req_headers["Authorization"] = f"Bearer {self.token(actor)}"

        data = raw_body
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json")
        elif method in {"POST", "PATCH", "PUT"} and data is None:
            data = b"{}"
            req_headers.setdefault("Content-Type", "application/json")

        if headers:
            req_headers.update(headers)

        req = urlrequest.Request(url, data=data, headers=req_headers, method=method)
        opener = urlrequest.build_opener(urlrequest.ProxyHandler({}), _NoRedirectHandler())
        try:
            with closing(opener.open(req, timeout=timeout)) as resp:
                raw = resp.read()
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                parsed = None
                ctype = resp_headers.get("content-type", "")
                if "json" in ctype or raw.startswith((b"{", b"[")):
                    try:
                        parsed = json.loads(raw.decode("utf-8"))
                    except ValueError:
                        parsed = None
                return int(resp.status), resp_headers, raw, parsed
        except urlerror.HTTPError as exc:
            raw = exc.read()
            resp_headers = {k.lower(): v for k, v in exc.headers.items()}
            exc.close()
            try:
                parsed = json.loads(raw.decode("utf-8")) if raw else {}
            except ValueError:
                parsed = {"raw": raw.decode("utf-8", errors="replace")}
            return int(exc.code), resp_headers, raw, parsed

    def http_json(
        self,
        path: str,
        *,
        method: str = "GET",
        body: dict | None = None,
        actor: str | None = "owner",
        token: str | None = None,
        cookie: str | None = None,
        headers: dict[str, str] | None = None,
        timeout: float = 15.0,
    ) -> tuple[int, Any]:
        status, _, _, parsed = self.http_request(
            path,
            method=method,
            body=body,
            actor=actor,
            token=token,
            cookie=cookie,
            headers=headers,
            timeout=timeout,
        )
        return status, parsed

    def login_cookie(self, actor: str = "owner") -> str:
        status, hdrs, _, parsed = self.http_request(
            "/api/login",
            method="POST",
            body={"token": self.token(actor)},
            actor=None,
        )
        if status != 200:
            raise AssertionError(f"Login failed ({status}): {parsed}")
        set_cookie = hdrs.get("set-cookie", "")
        cookie = SimpleCookie()
        cookie.load(set_cookie)
        if "relay_session" not in cookie:
            raise AssertionError(f"Missing relay_session cookie in {set_cookie!r}")
        return f"relay_session={cookie['relay_session'].value}"

    def read_sse(
        self,
        path: str = "/api/events/stream?once=1",
        *,
        actor: str = "owner",
        max_events: int = 1,
        timeout: float = 10.0,
    ) -> tuple[int, dict[str, str], list[dict[str, Any]]]:
        assert self.relay is not None
        conn = HTTPConnection("127.0.0.1", self.relay.server_port, timeout=timeout)
        events: list[dict[str, Any]] = []
        try:
            conn.request(
                "GET",
                path,
                headers={"Authorization": f"Bearer {self.token(actor)}", "Accept": "text/event-stream"},
            )
            resp = conn.getresponse()
            hdrs = {k.lower(): v for k, v in resp.getheaders()}
            cur_event = "message"
            cur_id = None
            cur_data: list[str] = []
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline and len(events) < max_events:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                if conn.sock is not None:
                    conn.sock.settimeout(remaining)
                try:
                    line_bytes = resp.fp.readline()
                except (TimeoutError, socket.timeout):
                    break
                if not line_bytes:
                    break
                line = line_bytes.decode("utf-8", errors="replace").rstrip("\r\n")
                if line == "":
                    if cur_data:
                        raw_data = "\n".join(cur_data)
                        try:
                            payload = json.loads(raw_data)
                        except ValueError:
                            payload = raw_data
                        events.append({"event": cur_event, "id": cur_id, "data": payload})
                        cur_event = "message"
                        cur_id = None
                        cur_data = []
                elif line.startswith("event:"):
                    cur_event = line[6:].strip()
                elif line.startswith("id:"):
                    cur_id = line[3:].strip()
                elif line.startswith("data:"):
                    cur_data.append(line[5:].strip())
            return int(resp.status), hdrs, events
        finally:
            conn.close()

    def start_mcp_http(self) -> int:
        self.start_relay()
        if self.mcp_server is not None:
            return int(self.mcp_server.server_port)
        srv = handoff_mcp.create_http_server(self.base_url, "127.0.0.1", 0)
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        self.mcp_server = srv
        self._mcp_thread = th
        return int(srv.server_port)

    def mcp_call(
        self,
        method: str,
        *,
        params: dict | None = None,
        actor: str = "backend",
        req_id: int | None = 1,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, Any]:
        port = self.start_mcp_http()
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if req_id is not None:
            payload["id"] = req_id
        if params is not None:
            payload["params"] = params
        req_headers = {"Content-Type": "application/json", "Authorization": f"Bearer {self.token(actor)}"}
        if headers:
            req_headers.update(headers)
        with closing(HTTPConnection("127.0.0.1", port, timeout=10)) as conn:
            conn.request("POST", "/mcp", body=json.dumps(payload, ensure_ascii=False).encode("utf-8"), headers=req_headers)
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8", errors="replace")
            return int(resp.status), json.loads(raw) if raw else {}

    def mcp_tool(self, name: str, arguments: dict | None = None, *, actor: str = "backend", req_id: int = 10) -> tuple[int, dict]:
        return self.mcp_call("tools/call", params={"name": name, "arguments": arguments or {}}, actor=actor, req_id=req_id)

    def start_pair_federation(self) -> int:
        self.start_relay()
        if self.pair_relay is not None and self._pair_port is not None:
            return self._pair_port
        pair_port = free_loopback_port()
        pair_configure(self.state, "127.0.0.1", "127.0.0.1/32", pair_port)
        pair_srv = PairRelay(self.state)
        th = threading.Thread(target=pair_srv.serve_forever, daemon=True)
        th.start()
        self.pair_relay = pair_srv
        self._pair_thread = th
        self._pair_port = pair_port
        return pair_port

    def create_paired_spoke(
        self,
        *,
        node_id: str,
        actor: str,
        form_id: str,
        display_name: str,
        role_title: str = "",
        visual_preset: str = "traveler",
        local_saber_reply: str = "spoke done",
    ) -> tuple[SpokeFederationClient, dict]:
        pair_port = self.start_pair_federation()
        spoke_root = self.root / f"spoke-{node_id}"
        spoke_state = spoke_root / "relay"
        spoke_device = spoke_root / "device"
        join_pkg = spoke_root / "join_pkg"
        join_pkg.mkdir(parents=True, exist_ok=True)
        private_directory(spoke_device)
        admin.init(spoke_state, seed_demo=True)

        class _MockLocalSaber(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                out = json.dumps({
                    "reply": f"{local_saber_reply}: {body.get('prompt', '')}",
                    "run": {"id": f"run-{node_id}", "status": "completed"},
                }, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

        mock_srv = ThreadingHTTPServer(("127.0.0.1", 0), _MockLocalSaber)
        mock_th = threading.Thread(target=mock_srv.serve_forever, daemon=True)
        mock_th.start()
        self._extra_servers.append((mock_srv, mock_th))

        code = pair_issue(self.state, actor, follow_owner=True)
        pickup = self.state / "pairing" / "pickup"
        (join_pkg / "ca.pem").write_bytes((pickup / "ca.pem").read_bytes())
        (join_pkg / "endpoint.json").write_text(
            json.dumps({"url": f"https://127.0.0.1:{pair_port}"}),
            encoding="utf-8",
        )
        pair_connect(join_pkg, spoke_device, lambda: code, actor)

        kwargs: dict[str, Any] = {
            "hub_url": f"https://127.0.0.1:{pair_port}",
            "node_id": node_id,
            "form_id": form_id,
            "display_name": display_name,
            "ca_file": join_pkg / "ca.pem",
            "device_home": spoke_device,
            "state_dir": spoke_state,
            "local_saber_url": f"http://127.0.0.1:{mock_srv.server_address[1]}",
        }
        spoke_sig = inspect.signature(SpokeFederationClient.__init__).parameters
        if "role_title" in spoke_sig:
            kwargs["role_title"] = role_title
        if "visual_preset" in spoke_sig:
            kwargs["visual_preset"] = visual_preset
        if "persona_meta" in spoke_sig:
            kwargs["persona_meta"] = {
                "display_name": display_name,
                "role_title": role_title,
                "visual_preset": visual_preset,
                "form_id": form_id,
            }
        client = SpokeFederationClient(**kwargs)
        sync_res = client.sync_once(wait_seconds=0.0)
        return client, {"sync": sync_res, "join_pkg": join_pkg, "device": spoke_device, "role_title": role_title, "visual_preset": visual_preset}

    def create_temp_git_repo(self, name: str = "sample-repo", files: dict[str, str] | None = None) -> Path:
        repo = self.root / name
        repo.mkdir(parents=True, exist_ok=True)
        default_files = {
            "README.md": "# Sample Sandbox Repo\n",
            "app.py": "def add(a, b):\n    return a + b\n",
            "test_sample.py": (
                "import unittest\n"
                "from app import add\n\n"
                "class SampleTests(unittest.TestCase):\n"
                "    def test_add(self):\n"
                "        self.assertEqual(add(2, 3), 5)\n\n"
                "if __name__ == '__main__':\n"
                "    unittest.main()\n"
            ),
        }
        if files:
            default_files.update(files)
        for rel, content in default_files.items():
            target = repo / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        env = {**os.environ, "GIT_AUTHOR_NAME": "Avalon Test", "GIT_AUTHOR_EMAIL": "test@localhost",
               "GIT_COMMITTER_NAME": "Avalon Test", "GIT_COMMITTER_EMAIL": "test@localhost"}
        subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True, env=env)
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True, env=env)
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True, env=env)
        return repo

    def make_synthetic_codex_stub(self, name: str = "synthetic-codex", reply_text: str = '{"version":"0.1.0"}') -> Path:
        stub = self.root / name
        stub.write_text(
            f"#!{PYTHON_EXE}\n"
            "import json, uuid\n"
            f"for ev in ({{\"type\": \"thread.started\", \"thread_id\": str(uuid.uuid4())}}, "
            f"{{\"type\": \"item.completed\", \"item\": {{\"type\": \"agent_message\", \"text\": {reply_text!r}}}}}, "
            "{\"type\": \"turn.completed\"}):\n"
            "    print(json.dumps(ev))\n",
            encoding="utf-8",
        )
        stub.chmod(0o700)
        return stub

    def claim_and_complete_task(
        self,
        actor: str,
        *,
        task_id: str | None = None,
        output_text: str = "task completed",
        final_status: str = "succeeded",
        details: dict | None = None,
    ) -> dict:
        instance_id = self._worker_instance(actor)
        if task_id:
            st, claim = self.http_json(
                f"/api/tasks/{task_id}/claim",
                method="POST",
                body={"key": f"claim-{make_synthetic_uuid()}", "instance": instance_id},
                actor=actor,
            )
        else:
            st, claim = self.http_json(
                "/api/claim",
                method="POST",
                body={"key": f"claim-{make_synthetic_uuid()}", "instance": instance_id},
                actor=actor,
            )
        if st != 200 or not claim.get("task"):
            raise AssertionError(f"Worker {actor} failed to claim task (status={st}, resp={claim})")
        tid = claim["task"]["id"]
        lease = claim["lease"] if "lease" in claim else claim["task"]["lease"]
        st_run, _ = self.http_json(
            f"/api/tasks/{tid}/events",
            method="POST",
            body={"lease": lease, "key": f"run-{make_synthetic_uuid()}", "status": "running", "text": "working"},
            actor=actor,
        )
        if st_run != 200:
            raise AssertionError(f"Worker {actor} running event failed ({st_run})")
        st_done, done_resp = self.http_json(
            f"/api/tasks/{tid}/events",
            method="POST",
            body={
                "lease": lease,
                "key": f"done-{make_synthetic_uuid()}",
                "status": final_status,
                "text": output_text,
                **({"details": details} if details else {}),
            },
            actor=actor,
        )
        if st_done != 200:
            raise AssertionError(f"Worker {actor} finish event failed ({st_done}): {done_resp}")
        return {"task": claim["task"], "lease": lease, "done": done_resp}

    def run_cdp(
        self,
        *,
        mode: str = "baseline",
        viewport: str = "1440x900",
        scheme: str = "dark",
        actor: str | None = "owner",
        screenshots: bool = True,
        extra_args: list[str] | None = None,
        timeout: float = 45.0,
    ) -> tuple[int, dict[str, Any]]:
        self.start_relay()
        cmd = [
            "node",
            str(CDP_PROBE),
            "--url",
            self.base_url,
            "--mode",
            mode,
            "--viewport",
            viewport,
            "--scheme",
            scheme,
        ]
        if actor:
            cmd.extend(["--token-file", str(self.token_path(actor))])
        if screenshots:
            shot_dir = resolve_cdp_screenshot_dir(self.screenshots_dir)
            shot_dir.mkdir(parents=True, exist_ok=True)
            cmd.extend(["--screenshots", str(shot_dir)])
        if extra_args:
            cmd.extend(extra_args)

        proc = subprocess.run(
            cmd,
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=timeout,
            env={**os.environ, "TMPDIR": os.environ.get("TMPDIR", tempfile.gettempdir())},
        )
        try:
            report = json.loads(proc.stdout) if proc.stdout.strip() else {"ok": False, "stderr": proc.stderr}
        except ValueError:
            report = {"ok": False, "stdout": proc.stdout, "stderr": proc.stderr}
        return int(proc.returncode), report
