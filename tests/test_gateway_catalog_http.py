"""Exercise owner catalog operations across a real relay, managed gateway and loopback API."""
from contextlib import closing
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import tempfile
import threading
import unittest
from unittest.mock import patch

from desk import gateway_bridge
from desk.admin import init
from desk.runtime import OwnerBusy, owner_file
from desk.server import Relay


HOST = "127.0.0.1"
PACK = "avalon.deepseek"
PATHS = {
    "chat": "/v1/chat/completions",
    "responses": "/v1/responses",
    "messages": "/v1/messages",
    "gemini": "/v1beta/models/model-gemini:generateContent",
}
# Deliberately avoid well-known credential prefixes. Redaction must use the actual bound values.
KEYS = {protocol: "opaque-test-provider-value-" + protocol for protocol in PATHS}


class LoopbackProvider(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.server.calls.append((self.path, {}, None))
        self.send_error(405)

    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.calls.append((self.path, self.headers, data))
        protocol = next((p for p, path in PATHS.items() if path == self.path), None)
        if protocol is None:
            self.send_error(404)
            return
        # Even an upstream that reflects a credential into its answer must be safe to preview.
        text = f"pong {protocol} {KEYS[protocol]}"
        answer = {
            "chat": {"choices": [{"message": {"role": "assistant", "content": text}}]},
            "responses": {"output_text": text},
            "messages": {"content": [{"type": "text", "text": text}]},
            "gemini": {"candidates": [{"content": {"parts": [{"text": text}]}}]},
        }[protocol]
        body = json.dumps(answer).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class GatewayCatalogHTTPTests(unittest.TestCase):
    def _serve(self, server):
        thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 3)
        self.addCleanup(server.shutdown)
        return server

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="avalon-catalog-http-")
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name) / ".relay"
        self.upstream = self._serve(ThreadingHTTPServer((HOST, 0), LoopbackProvider))
        self.upstream.calls = []
        with socket.socket() as sock:
            sock.bind((HOST, 0))
            self.port = sock.getsockname()[1]
        env = patch.dict(os.environ, {
            "RELAYDESK_MODEL_PORT": str(self.port), "RELAYDESK_MODEL_HOST": HOST,
            "AVALON_STATE_DIR": str(self.state), "RELAYDESK_STATE_DIR": str(self.state),
            "AVALON_DISABLE_LAN_PEER": "1", "PYTHONDONTWRITEBYTECODE": "1",
        })
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("RELAYDESK_MODEL_KEY", None)
        init(self.state, seed_demo=True)
        self.relay = self._serve(Relay((HOST, 0), self.state, enable_peer_runtime=False))
        self.addCleanup(gateway_bridge.stop_managed_for_state, self.state)
        self.master = None
        self.tokens = {who: (self.state / "tokens" / who).read_text(encoding="utf-8").strip()
                       for who in ("owner", "backend")}

    def http(self, method, endpoint, data=None, *, actor="owner", expected=200, extra_headers=None):
        headers = {"Content-Type": "application/json", **(extra_headers or {})}
        if actor:
            headers["Authorization"] = "Bearer " + self.tokens[actor]
        with closing(HTTPConnection(HOST, self.relay.server_port, timeout=20)) as conn:
            path = endpoint if endpoint.startswith("/api/") else "/api/gateway/" + endpoint
            conn.request(method, path, None if data is None else json.dumps(data), headers)
            response = conn.getresponse()
            raw = response.read()
        for key in (*KEYS.values(), self.master):
            if key:
                self.assertNotIn(key.encode(), raw)
        self.assertEqual(response.status, expected, raw)
        return json.loads(raw)

    def change(self, kind, action, **fields):
        previous = self.config["revision"]
        self.config = self.http("PUT", "config", {
            "revision": previous, "change": {"kind": kind, "action": action, **fields},
        })
        self.assertNotEqual(previous, self.config["revision"])
        if kind != "extension" and self.config["running"]:
            self.assertTrue(self.config["reloaded"], self.config.get("reload_error"))

    def pack(self):
        return next(item for item in self.config["extensions"]["items"] if item["id"] == PACK)

    def probe(self, protocol, *, send=True, status=200):
        before = len(self.upstream.calls)
        result = self.http("POST", "test", {
            "alias": "test-" + protocol, "protocol": protocol, "send_message": send,
        })
        self.assertEqual(result["status_code"], status, result)
        self.assertEqual(result["ok"], status == 200)
        if not send or status != 200:
            self.assertEqual(len(self.upstream.calls), before)
            return
        self.assertEqual(len(self.upstream.calls), before + 1)
        self.assertIn("pong " + protocol, result["preview"])
        path, headers, data = self.upstream.calls[-1]
        self.assertEqual(path, PATHS[protocol])
        credential = {"gemini": "x-goog-api-key", "messages": "x-api-key"}.get(protocol, "Authorization")
        prefix = "Bearer " if credential == "Authorization" else ""
        self.assertEqual(headers.get(credential), prefix + KEYS[protocol])
        if protocol != "gemini":
            self.assertEqual(data["model"], "model-" + protocol)
        if protocol in {"chat", "messages"}:
            self.assertEqual(data["messages"][0]["content"], "ping")
        elif protocol == "responses":
            self.assertEqual(data["input"], "ping")
        else:
            self.assertEqual(data["contents"][0]["parts"][0]["text"], "ping")

    def test_extension_http_is_owner_only_and_can_manage_a_page_before_gateway_init(self):
        center = "/api/extensions"
        self.assertTrue(self.http("GET", "/api/me")["features"]["extensions"])
        self.assertFalse(self.http("GET", "/api/me", actor="backend")["features"]["extensions"])
        self.http("GET", center, actor=None, expected=401)
        self.http("GET", center, actor="backend", expected=403)
        self.http("PUT", center, {}, actor="backend", expected=403)
        for action in ("manifest", "translate", "discover"):
            self.http("POST", center + "/" + action, {}, actor="backend", expected=403)
        self.http("GET", center + "?source=other", expected=400)
        self.http("POST", center, {}, expected=405)
        self.http("POST", center + "/unknown", {}, expected=404)
        before = self.http("GET", center)
        change = {"kind": "extension", "action": "install", "id": "avalon.workspace"}
        data = {"revision": before["revision"], "change": change}
        bus = self.relay.event_bus
        with patch.object(bus, "publish", wraps=bus.publish) as publish:
            after = self.http("PUT", center, data)
            publish.assert_any_call("extensions.updated", {}, owner_only=True)
            self.assertNotIn("gateway.updated", [c.args[0] for c in publish.call_args_list if c.args])
        self.assertNotEqual(before["revision"], after["revision"])
        page = next(item for item in after["items"] if item["id"] == change["id"])
        self.assertTrue(page["installed"] and page["enabled"])
        self.http("PUT", center, data, expected=409)
        self.assertTrue((self.state / "extensions" / "installed.json").is_file())
        self.assertFalse((self.state / "model-profiles" / "gateway.json").exists())
        self.assertFalse(self.http("GET", "config")["initialized"])
        self.assertEqual(self.upstream.calls, [])

    def test_provider_draft_rechecks_only_its_originating_extension_at_commit(self):
        self.enterContext(patch.object(gateway_bridge, "_probe_healthz", return_value=False))
        self.master = self.http("POST", "init", {"auto_start": False, "port": self.port})["master_key"]
        center = "/api/extensions"
        source = "local.draft"
        provider = {"id": "fixture", "name": "Fixture", "model": "test-model", "protocols": ["chat"],
                    "base_url": f"http://{HOST}:{self.upstream.server_port}/v1"}
        manifest = {"schema": 1, "id": source, "name": "Fixture", "description": "Fixture template",
                    "version": "1.0.0", "providers": [provider]}

        def edit(action, key=source, **fields):
            revision = self.http("GET", center)["revision"]
            return self.http("PUT", center, {"revision": revision, "change": {
                "kind": "extension", "action": action, "id": key, **fields}})

        def draft():
            cfg = self.http("GET", "config")
            row = next(item for item in cfg["extensions"]["items"] if item["id"] == source)
            node = dict(row["providers"][0], api_key=KEYS["chat"])
            del node["id"]
            return {"revision": cfg["gateway_revision"], "change": {
                "kind": "route", "action": "create", "alias": "draft-test",
                "template_revision": row["template_revision"], "route": {"upstreams": [node]}}}

        def gateway_files():
            return [(self.state / "model-profiles" / key).read_bytes() for key in ("gateway.json", "secrets.env")]

        def rejected(payload):
            err = self.http("PUT", "config", payload, expected=409)
            self.assertEqual(err["error"], "供应商模板已变更、停用或卸载，请关闭此窗口并重新选择模板。")
            self.assertEqual(gateway_files(), before)

        edit("install", manifest=manifest)
        before = gateway_files()
        old = draft()
        disabled = edit("disable")
        self.assertNotIn("template_revision", next(row for row in disabled["items"] if row["id"] == source))
        rejected(old)
        edit("uninstall")
        rejected(old)
        # Same id/version but a replacement address must also invalidate a draft.
        replacement = manifest | {"providers": [provider | {"base_url": provider["base_url"] + "/new"}]}
        edit("install", manifest=replacement)
        rejected(old)
        second = draft()
        edit("update", manifest=replacement | {"version": "2.0.0"})
        rejected(second)
        current = draft()
        edit("install", "avalon.workspace")
        self.assertEqual(draft(), current)

        # A competing process cannot disable the selected template between the
        # successful check and the atomic write of the route and its credential.
        save_profile = gateway_bridge._save_profile
        guard = self.state / "extensions" / "edit.sqlite"

        def save_under_lock(*args):
            with self.assertRaises(OwnerBusy), owner_file(guard):
                pass
            return save_profile(*args)

        with patch.object(gateway_bridge, "_save_profile", side_effect=save_under_lock):
            saved = self.http("PUT", "config", current)
        self.assertTrue(saved["routes"]["draft-test"]["upstreams"][0]["has_api_key"])
        self.assertNotIn(b"template_revision", b"".join(gateway_files()))
        # New templates are independent from existing connections and old clients.
        edit("uninstall")
        self.config = saved
        self.change("route", "pause", alias="draft-test")
        self.assertTrue(self.config["routes"]["draft-test"]["paused"])
        self.change("route", "create", alias="manual-test", route=old["change"]["route"])
        self.assertIn("manual-test", self.config["routes"])
        self.assertEqual(self.upstream.calls, [])

    def test_template_revision_is_optional_and_valid_only_for_new_supplier_routes(self):
        self.enterContext(patch.object(gateway_bridge, "_probe_healthz", return_value=False))
        self.master = self.http("POST", "init", {"auto_start": False, "port": self.port})["master_key"]
        self.config = self.http("GET", "config")
        self.change("extension", "install", id="avalon.studio")
        row = next(item for item in self.config["extensions"]["items"] if item["id"] == "avalon.studio")
        token = row["template_revision"]
        revision = self.config["gateway_revision"]
        route = {"upstreams": [{"name": "Studio", "model": "fixture", "protocols": ["chat"],
                                "base_url": row["providers"][0]["base_url"]}]}
        change = {"kind": "route", "action": "create", "alias": "studio-test", "route": route}
        for bad in (None, "", [], 42):
            self.http("PUT", "config", {"revision": revision, "change": change | {"template_revision": bad}},
                      expected=400)
        self.http("PUT", "config", {"revision": revision, "change": change | {
            "action": "update", "template_revision": token}}, expected=400)
        self.change("route", "create", alias="studio-test", route=route, template_revision=token)
        self.assertIn("studio-test", self.config["routes"])
        self.assertEqual(self.upstream.calls, [])

    def test_desktop_views_enforce_direct_loopback_and_owner_access(self):
        self.assertTrue(self.http("GET", "/api/me")["features"]["workspace_data"])
        self.assertFalse(self.http("GET", "/api/me", actor="backend")["features"]["workspace_data"])
        for path in ("/api/resources/skills", "/api/artifacts"):
            self.assertIsInstance(self.http("GET", path)["items"], list)
            self.http("GET", path, actor="backend", expected=403)
            self.http("GET", path, actor=None, expected=401)
            self.http("POST", path, {}, expected=405)
            for forwarded in ({"X-Forwarded-For": "192.168.0.9"}, {"Forwarded": "for=10.0.0.2"}):
                self.http("GET", path, extra_headers=forwarded, expected=403)
                self.assertFalse(self.http("GET", "/api/me", extra_headers=forwarded)["features"]["workspace_data"])
        self.assertFalse((self.state / "model-profiles" / "gateway.json").exists())
        self.assertEqual(self.upstream.calls, [])

    def test_connection_http_checks_only_configured_endpoints_and_agent_defaults(self):
        path = "/api/connections"
        self.http("GET", path, actor="backend", expected=403)
        self.http("POST", path + "/check", {}, actor="backend", expected=403)
        self.http("GET", path + "/check", expected=405)
        self.http("POST", path + "/check?port=8080", {}, expected=400)
        self.http("POST", path + "/check", {"port": self.upstream.server_port}, expected=400)
        initial = self.http("GET", path)["connections"]
        self.assertEqual([i["status"] for i in initial], ["unchecked", "candidate", "candidate"])
        checked = self.http("POST", path + "/check", {})["connections"]
        self.assertEqual([i["status"] for i in checked], ["verified", "candidate", "candidate"])
        self.assertEqual(checked[0]["url"], f"http://{HOST}:{self.relay.server_port}/")
        self.assertEqual(self.upstream.calls, [])
        self.relay.mcp_http_port = 19303
        self.relay.model_gateway_port = 19302
        expected = f"http://{HOST}:19303/mcp"
        with patch("desk.agent_adapters.list_agents", return_value={"agents": []}) as listed:
            directory = self.http("GET", "/api/agents")
            self.assertEqual(directory["mcp_connection"]["url"], expected)
            self.assertEqual(listed.call_args.kwargs["mcp_url"], expected)
            self.assertEqual(listed.call_args.kwargs["gateway_port"], 19302)
        with patch("desk.agent_adapters.sync_agent", return_value={"ok": True}) as synced:
            response = self.http("POST", "/api/agents/sync", {"agent_id": "codex", "dry_run": True})
            self.assertEqual(response["mcp_connection"]["source"], "mcp_service")
            self.http("POST", "/api/agents/sync", {
                "agent_id": "codex", "dry_run": False, "expected_mcp_url": f"http://{HOST}:19304/mcp",
            }, expected=409)
            self.assertEqual(synced.call_count, 1)
            self.assertEqual(synced.call_args.kwargs["mcp_url"], expected)
            self.assertEqual(synced.call_args.kwargs["gateway_port"], 19302)

    def test_route_group_hot_reload_filtered_models_and_legacy_writer_guards(self):
        started = self.http("POST", "init", {"auto_start": True, "port": self.port})
        self.master = started["master_key"]
        self.config = self.http("GET", "config")
        members = ["writer", "reviewer"]
        endpoint = f"http://{HOST}:{self.upstream.server_port}/v1"
        for name in members:
            self.change("route", "create", alias=name, route={"upstreams": [{
                "name": "studio", "base_url": endpoint, "model": "fixture-" + name,
                "protocols": ["chat"], "api_key": KEYS["chat"],
            }]})
        secrets = self.state / "model-profiles" / "secrets.env"
        before = secrets.read_bytes()
        alias = "group/daily"
        spec = {"members": members, "strategy": "rotate"}
        stale = {"revision": self.config["revision"], "change": {
            "kind": "group", "action": "create", "alias": alias, "group": spec,
        }}
        self.http("PUT", "config", stale, actor="backend", expected=403)
        self.change("group", "create", alias=alias, group=spec)
        self.http("PUT", "config", stale, expected=409)
        self.assertEqual(self.config["route_groups"][alias], spec | {"paused": False})
        self.assertEqual(self.http("GET", "status")["route_groups"], self.config["route_groups"])
        self.assertNotIn("fixture-", json.dumps(self.config["route_groups"]))
        for rules in ({"routing_rules": [{"alias": "writer", "to": alias}]},
                      {"plugins": [{"type": "rate_limit", "per_alias": {alias: 1}}]},
                      {"plugins": [{"type": "header_inject", "aliases": [alias], "headers": {"X-Study": "a"}}]},
                      {"plugins": [{"type": "model_rewrite", "rules": [{"match": "writer", "to": alias}]}]}):
            self.http("PUT", "config", {"revision": self.config["revision"], **rules}, expected=409)
        self.http("PUT", "config", {"revision": self.config["revision"], "change": {
            "kind": "plugin", "action": "install", "id": "rate_limit", "options": {"per_alias": {alias: 1}},
        }}, expected=409)
        self.assertEqual(self.http("GET", "config")["revision"], self.config["revision"])

        def issue(grants):
            return self.http("POST", "keys", {
                "label": "Studio", "agent_id": "client", "allowed_aliases": grants,
            })["plaintext_key"]

        def call(token, status, model=None, listing=False):
            count = len(self.upstream.calls)
            with closing(HTTPConnection(HOST, self.port, timeout=6)) as client:
                headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json"}
                if listing:
                    client.request("GET", "/v1/models", headers=headers)
                else:
                    client.request("POST", PATHS["chat"], json.dumps({
                        "model": alias, "messages": [{"role": "user", "content": "hello"}],
                    }), headers)
                response = client.getresponse()
                raw = response.read()
            self.assertEqual(response.status, status)
            self.assertEqual(len(self.upstream.calls), count + int(bool(model)))
            if listing:
                return [row["id"] for row in json.loads(raw)["data"]]
            if model:
                _, outgoing, payload = self.upstream.calls[-1]
                self.assertEqual(payload["model"], "fixture-" + model)
                self.assertEqual(outgoing.get("Authorization"), "Bearer " + KEYS["chat"])

        for grant in ([alias], members):
            denied = issue(grant)
            self.assertNotIn(alias, call(denied, 200, listing=True))
            call(denied, 403)
        limited = issue([alias, "reviewer"])
        self.assertCountEqual(call(limited, 200, listing=True), [alias, "reviewer"])
        call(self.master, 200, "writer")
        call(limited, 200, "reviewer")
        call(self.master, 200, "reviewer")
        self.change("group", "pause", alias=alias)
        self.assertNotIn(alias, call(limited, 200, listing=True))
        call(limited, 503)
        self.http("PUT", "config", {"revision": self.config["revision"], "change": {
            "kind": "route", "action": "delete", "alias": "reviewer",
        }}, expected=409)
        # A pre-groups client can still submit a whole routes object. Never let it
        # orphan a paused group's reference or change a secret on a refused write.
        self.http("PUT", "config", {"revision": self.config["revision"], "routes": {
            "writer": {"upstreams": [{"name": "studio", "model": "changed",
                                      "base_url": endpoint, "protocols": ["chat"]}]},
        }}, expected=409)
        self.assertEqual(self.http("GET", "config")["revision"], self.config["revision"])
        self.change("group", "update", alias=alias, group={"members": members[::-1], "strategy": "order"})
        self.assertTrue(self.config["route_groups"][alias]["paused"])
        self.change("group", "resume", alias=alias)
        call(self.master, 200, "reviewer")
        self.change("route", "pause", alias="reviewer")
        call(self.master, 200, "writer")
        call(limited, 503)
        self.change("group", "delete", alias=alias)
        self.assertNotIn(alias, call(self.master, 200, listing=True))
        self.assertTrue(set(members) <= self.config["routes"].keys())
        self.assertEqual(secrets.read_bytes(), before)

    def test_two_agent_keys_share_a_provider_with_separate_permissions_and_budgets(self):
        started = self.http("POST", "init", {"auto_start": True, "port": self.port})
        self.master = started["master_key"]
        self.config = self.http("GET", "config")
        for alias in ("studio", "reserved"):
            self.change("route", "create", alias=alias, route={"upstreams": [{
                "name": "shared fixture", "base_url": f"http://{HOST}:{self.upstream.server_port}/v1",
                "model": "fixture-" + alias, "protocols": ["chat"], "api_key": KEYS["chat"],
            }]})
        self.change("plugin", "install", id="agent_budget", options={"default_rpm": 1})
        actors = {}
        for agent in ("writer", "reviewer"):
            actors[agent] = self.http("POST", "keys", {
                "label": "Fixture " + agent, "agent_id": agent, "allowed_aliases": ["studio"],
            })
        listed = json.dumps(self.http("GET", "keys"))
        for actor in actors.values():
            self.assertNotIn(actor["plaintext_key"], listed)

        def send(agent, alias, expected):
            token = actors[agent]["plaintext_key"]
            before = len(self.upstream.calls)
            with closing(HTTPConnection(HOST, self.port, timeout=6)) as conn:
                conn.request("POST", PATHS["chat"], json.dumps({
                    "model": alias, "messages": [{"role": "user", "content": "hello"}],
                }), {"Authorization": "Bearer " + token, "Content-Type": "application/json"})
                response = conn.getresponse()
                response.read()
            self.assertEqual(response.status, expected)
            self.assertEqual(len(self.upstream.calls), before + int(expected == 200))
            if expected == 200:
                _, headers, payload = self.upstream.calls[-1]
                self.assertEqual(payload["model"], "fixture-studio")
                self.assertEqual(headers.get("Authorization"), "Bearer " + KEYS["chat"])
                self.assertNotIn(token, str(headers))

        send("writer", "studio", 200)
        send("writer", "studio", 429)
        send("reviewer", "studio", 200)
        send("reviewer", "reserved", 403)
        self.change("route", "pause", alias="studio")
        self.change("route", "resume", alias="studio")
        send("writer", "studio", 429)
        self.http("DELETE", "keys/" + actors["writer"]["key"]["key_id"])
        send("writer", "studio", 401)
        self.change("plugin", "disable", id="agent_budget")
        send("reviewer", "studio", 200)
        self.assertEqual(len(self.upstream.calls), 3)

    def test_owner_first_install_then_native_probes_rate_limit_and_restart(self):
        self.config = self.http("GET", "config")
        stale = self.config["revision"]
        self.assertFalse(self.config["initialized"])
        self.assertFalse(self.pack()["installed"])
        install = {"kind": "extension", "action": "install", "id": PACK}
        for actor, code in ((None, 401), ("backend", 403)):
            self.http("GET", "config", actor=actor, expected=code)
            self.http("PUT", "config", {"revision": stale, "change": install}, actor=actor, expected=code)
        self.http("PUT", "config", {"change": install}, expected=409)
        self.change("extension", "install", id=PACK)
        self.assertTrue(self.pack()["enabled"])
        self.assertFalse(self.config["initialized"])
        self.http("PUT", "config", {"revision": stale, "change": install | {"action": "uninstall"}}, expected=409)

        started = self.http("POST", "init", {"port": self.port, "auto_start": True})
        self.assertTrue(started["managed_running"], started.get("start_error"))
        self.master = started["master_key"]
        self.assertTrue(self.master)
        self.config = self.http("GET", "config")
        self.assertTrue(self.pack()["installed"])
        self.assertTrue(self.config["initialized"])
        self.change("extension", "disable", id=PACK)
        self.assertFalse(self.pack()["enabled"])
        self.change("extension", "enable", id=PACK)
        self.assertTrue(self.pack()["enabled"])

        for protocol, key in KEYS.items():
            alias = "test-" + protocol
            base = f"http://{HOST}:{self.upstream.server_port}" + ("/v1beta" if protocol == "gemini" else "/v1")
            node = {"name": alias, "provider": "fixture", "base_url": base, "model": "model-" + protocol,
                    "protocols": [protocol], "api_key": key}
            self.change("route", "create", alias=alias, route={"upstreams": [node]})
            public = self.config["routes"][alias]["upstreams"][0]
            self.assertTrue(public["has_api_key"])
            self.assertNotIn("api_key", public)
            self.assertEqual(public["base_url"], base)
        self.assertEqual(self.upstream.calls, [])
        self.http("POST", "test", {"alias": "test-chat", "send_message": "false"}, expected=400)
        self.http("POST", "test", {"alias": "test-chat", "send_message": True}, actor="backend", expected=403)
        self.assertEqual(self.upstream.calls, [])
        for protocol in KEYS:
            with self.subTest(protocol=protocol):
                self.probe(protocol, send=False)
                self.probe(protocol)

        self.change("plugin", "install", id="rate_limit", options={"rpm": 1})
        self.probe("chat")
        self.probe("chat", status=429)
        self.change("plugin", "disable", id="rate_limit")
        self.probe("chat")
        self.probe("chat")
        stopped = self.http("POST", "stop", {})
        self.assertFalse(stopped["running"])
        self.assertTrue(self.http("POST", "start", {})["managed_running"])
        self.config = self.http("GET", "config")
        self.assertTrue(self.pack()["enabled"])
        installed = next(p for p in self.config["plugins"] if p["type"] == "rate_limit")
        self.assertIs(installed["enabled"], False)
        status = self.http("GET", "status")
        self.assertNotIn("rate_limit", {p["name"] for p in status["plugins"]})
        self.probe("chat")
        self.change("plugin", "enable", id="rate_limit")
        self.probe("chat")
        self.probe("chat", status=429)
        self.change("plugin", "uninstall", id="rate_limit")
        self.change("extension", "uninstall", id=PACK)
        self.assertFalse(self.pack()["installed"])
        self.assertNotIn("rate_limit", {p["type"] for p in self.config["plugins"]})
        self.probe("chat")
        self.probe("chat")
        self.assertFalse(self.http("POST", "stop", {})["managed_running"])
