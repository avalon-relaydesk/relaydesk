"""Route groups use only the gateway and synthetic providers on loopback."""

from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from desk.model_gateway import Gateway, Handler
from desk.route_groups import validate


DAILY = "group/daily"
MASTER = "synthetic-gateway-key-for-tests"
CHAT = "/v1/chat/completions"


class GroupConfigTests(unittest.TestCase):
    def test_defaults_limits_and_legacy_alias(self):
        models = {str(i): {} for i in range(16)}
        models["group/legacy"] = {"stays": "strict"}
        groups = {DAILY: {"members": ["group/legacy", "1"]}}
        result = validate(groups, models)
        self.assertEqual(result[DAILY], {"members": ["group/legacy", "1"], "strategy": "order", "paused": False})
        groups[DAILY]["members"].reverse()
        self.assertEqual(result[DAILY]["members"][0], "group/legacy")
        with self.assertRaises(ValueError):
            validate({DAILY: dict(groups[DAILY], strategy="rotate")}, models)
        maximum = {"group/" + str(i).zfill(64): {"members": list(models)[:16]} for i in range(32)}
        self.assertEqual(len(validate(maximum, models)), 32)
        with self.assertRaises(ValueError):
            validate(maximum | groups, models)
        with self.assertRaises(ValueError):
            validate({DAILY: {"members": list(models)}}, models)

    def test_reject_ambiguous_or_malformed_groups(self):
        models = {"a": {}, "b": {}, "auto/x": {}, "group/legacy": {}}
        pair = {"members": ["a", "b"]}
        invalid = [None, [], {DAILY: None}, {DAILY: {}}, {DAILY: {"members": "ab"}},
                   {DAILY: pair | {"api_key_env": "X"}}, {DAILY: pair | {"strategy": []}},
                   {DAILY: pair | {"paused": 0}}, {DAILY: pair | {"strategy": "random"}},
                   {DAILY: {"members": ["a", "group/other"]}, "group/other": pair},
                   {DAILY: {"members": ["a", "group/other"]}, "group/other": {"members": ["b", DAILY]}}]
        for alias in (0, "group/", "daily", "group/-1", "group/a/b", "group/legacy", "group/" + "x" * 65):
            invalid.append({alias: pair})
        for members in ([], ["a"], ["a", "a"], ["a", DAILY], ["a", "absent"], ["a", []], ["b", "auto/x"]):
            invalid.append({DAILY: {"members": members}})
        for groups in invalid:
            with self.subTest(groups=groups), self.assertRaises(ValueError):
                validate(groups, models)


class Provider(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        model = payload.get("model", self.path)
        self.server.calls.append((model, self.path, self.headers))
        body = json.dumps({
            "choices": [{"message": {"role": "assistant", "content": "fixture"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 2, "completion_tokens": 1},
        }).encode()
        self.send_response(503 if model.startswith("fail-") else 200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def route(model, *protocols, **fields):
    return {"base_url_env": "BASE", "api_key_env": "UPSTREAM", "model": model,
            "protocols": list(protocols or ("chat",)), **fields}


class GroupWireTests(unittest.TestCase):
    def serve(self, handler):
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        return server

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.keys = Path(temp.name) / "keys.json"
        self.upstream = self.serve(Provider)
        self.upstream.calls = []
        self.server = self.serve(Handler)
        self.env = {"BASE": f"http://127.0.0.1:{self.upstream.server_port}/v1",
                    "UPSTREAM": "synthetic-provider-key", "RELAYDESK_MODEL_KEY": MASTER}
        self.models = {"a": route("first"), "b": route("second"), "outside": route("outside")}

    def configure(self, strategy="order", paused=False, **config):
        groups = {DAILY: {"members": ["a", "b"], "strategy": strategy, "paused": paused}}
        gateway = Gateway({"models": self.models, "route_groups": groups, **config}, self.env, keys_path=self.keys)
        self.addCleanup(gateway.close)
        self.server.gateway = gateway
        return gateway

    def key(self, aliases, **limits):
        return self.server.gateway.key_store.create_key("fixture", "tester", allowed_aliases=aliases, **limits)[1]

    def call(self, path=CHAT, *, alias=DAILY, key=MASTER, status=200, body=None, headers=None):
        client = HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            method = "GET" if path.endswith("/models") else "POST"
            if method == "POST":
                body = json.dumps(body or {"model": alias, "messages": [{"role": "user", "content": "hello"}]})
            client.request(method, path, body, {"Authorization": "Bearer " + key,
                                                "Content-Type": "application/json", **(headers or {})})
            result = client.getresponse()
            data = result.read()
            self.assertEqual(result.status, status, data)
            self.assertNotIn(self.env["UPSTREAM"].encode(), data)
            return json.loads(data)
        finally:
            client.close()

    def aliases(self, key=MASTER):
        aliases = [row["id"] for row in self.call("/v1/models", key=key)["data"]]
        beta = [row["displayName"] for row in self.call("/v1beta/models", key=key)["models"]]
        self.assertEqual(aliases, beta)
        return aliases

    def hits(self):
        return [name for name, _, _ in self.upstream.calls]

    def test_group_and_leaf_permissions_share_one_authentication(self):
        gateway = self.configure()
        for aliases in ([], [DAILY], ["a"], [DAILY, "outside"]):
            with self.subTest(allowed=aliases):
                key = self.key(aliases)
                self.assertNotIn(DAILY, self.aliases(key))
                self.call(key=key, status=403)
        self.assertFalse(self.hits())
        key = self.key(["group/*", "b"])
        self.assertEqual(self.aliases(key), ["b", DAILY])
        with patch.object(gateway.key_store, "verify_key", wraps=gateway.key_store.verify_key) as check:
            self.call(key=key)
            self.assertEqual(check.call_count, 1)
        self.assertEqual(self.hits(), ["second"])
        self.assertEqual(self.upstream.calls[0][2]["Authorization"], "Bearer synthetic-provider-key")
        self.assertNotIn(DAILY, gateway.pools)
        self.assertNotIn(DAILY, gateway.status_snapshot()["routes"])
        self.assertIn(DAILY, gateway.status_snapshot()["route_groups"])

    def test_pause_disabled_routes_and_ordinary_group_prefix(self):
        self.models["group/legacy"] = route("legacy")
        self.configure(paused=True)
        self.assertNotIn(DAILY, self.aliases())
        self.call(status=503)
        self.call(alias="group/legacy")
        self.call(alias="a")
        self.models["a"]["paused"] = True
        self.configure()
        self.call()
        self.models["b"]["api_key_env"] = "UNAVAILABLE"
        self.env["ACTIVE"] = "a,outside"
        self.configure(enabled_models_env="ACTIVE")
        self.assertNotIn(DAILY, self.aliases())
        self.call(status=503)
        self.assertEqual(self.hits(), ["legacy", "first", "second"])

    def test_rotation_with_one_permitted_member_and_concurrent_requests(self):
        self.configure(strategy="rotate")
        self.call()
        self.call(key=self.key([DAILY, "a"]))
        self.call()
        self.assertEqual(self.hits(), ["first", "first", "second"])
        with ThreadPoolExecutor(max_workers=4) as executor:
            list(executor.map(lambda _: self.call(), range(8)))
        self.assertEqual(self.hits().count("first"), 6)
        self.assertEqual(self.hits().count("second"), 5)

    def test_rotation_isolated_by_key_and_eligible_members(self):
        self.models["a"]["protocols"].append("messages")
        self.models["b"]["protocols"].append("messages")
        self.configure(route_groups={DAILY: {"members": ["a", "b", "outside"], "strategy": "rotate"}})
        pair = self.key([DAILY, "a", "b"])
        other = self.key([DAILY, "a", "b"])
        self.call()
        self.call(key=pair)
        self.call(key=other)
        self.call()
        self.call("/v1/messages")
        self.call(key=pair)
        self.call()
        self.call("/v1/messages")
        self.assertEqual(self.hits(), ["first", "first", "first", "second", "first", "second", "outside", "second"])

    def test_rejected_budget_does_not_advance_rotation(self):
        gateway = self.configure(strategy="rotate")
        meta, key = gateway.key_store.create_key("restricted", "tester", [DAILY, "a", "b"], daily_token_limit=3)
        self.call(key=key)
        self.call(key=key, status=429)
        gateway.key_store.update_key(meta["key_id"], {"daily_token_limit": 6})
        self.call(key=key)
        self.assertEqual(self.hits(), ["first", "second"])

    def test_native_protocol_preferred_and_count_never_translated(self):
        self.models["b"] = route("second", "messages", "responses", "gemini")
        self.configure()
        self.call("/v1/messages")
        self.call("/v1/messages/count_tokens")
        self.call("/v1/messages/count_tokens", key=self.key([DAILY, "a"]), status=422)
        self.call("/v1/responses", body={"input": "hello", "model": DAILY})
        self.call("/v1beta/models/group%2Fdaily:generateContent",
                  body={"contents": [{"role": "user", "parts": [{"text": "hi"}]}]})
        self.assertEqual(self.hits(), ["second", "second", "second", "/v1/models/second:generateContent"])
        self.assertEqual(self.upstream.calls[0][2]["x-api-key"], self.env["UPSTREAM"])

    def test_strict_native_selection_precedes_pinning_and_respects_old_pins(self):
        self.models["a"] = {"stays": "strict", "upstreams": [route("chat"), route("native", "messages")]}
        self.models["b"] = route("other", "messages")
        self.configure()
        new, old = {"X-Avalon-Session": "new"}, {"X-Avalon-Session": "old"}
        self.call("/v1/messages/count_tokens", headers=new)
        self.call("/v1/messages/count_tokens", headers=new)
        self.call(headers=old)
        self.call("/v1/messages/count_tokens", headers=old, status=422)
        self.call(headers=old)
        self.assertEqual(self.hits(), ["native", "native", "chat", "chat"])

    def test_bound_agent_overrides_missing_and_spoofed_headers_in_rules(self):
        self.configure(routing_rules=[{"alias": "a", "agent": "tester", "action": "pause"}])
        key = self.key([DAILY, "a"])
        self.assertNotIn(DAILY, self.aliases(key))
        for headers in ({}, {"X-Avalon-Agent": "spoofed"}):
            self.call(key=key, headers=headers, status=503)
            self.call(alias="a", key=key, headers=headers, status=503)
        self.call()
        self.call(headers={"X-Avalon-Agent": "tester"})
        self.configure(routing_rules=[{"alias": "outside", "min_tokens": 7, "to": "b"},
                                      {"alias": DAILY, "agent": "tester", "action": "pause"},
                                      {"alias": "a", "has_images": True, "to": "b"}])
        self.assertNotIn(DAILY, self.aliases(key))
        self.assertIn(DAILY, self.aliases())
        self.call(key=key, status=503)
        self.assertEqual(self.hits(), ["first", "second"])

    def test_group_rule_destinations_rejected_but_legacy_route_works(self):
        self.models["group/legacy"] = route("legacy")
        self.configure(routing_rules=[{"alias": "a", "to": DAILY}, {"alias": "outside", "to": "group/legacy"}])
        key = self.key([DAILY, "a"])
        self.assertNotIn(DAILY, self.aliases(key))
        self.call(key=key, status=503)
        self.call(alias="a", status=503)
        self.call()
        self.call(alias="outside")
        self.assertEqual(self.hits(), ["second", "legacy"])

    def test_member_only_plugins_cannot_target_groups(self):
        for plugin in ({"type": "rate_limit", "per_alias": {DAILY: 1}},
                       {"type": "header_inject", "headers": {"X-Title": "demo"}, "aliases": [DAILY]}):
            with self.subTest(plugin=plugin), self.assertRaises(ValueError):
                self.configure(plugins=[plugin])
        self.models["group/legacy"] = route("legacy")
        self.configure(plugins=[{"type": "rate_limit", "per_alias": {"group/legacy": 1}}])
        self.call(alias="group/legacy")
        self.call(alias="group/legacy", status=429)

    def test_group_and_member_rewrites_cannot_escape(self):
        rewrite = {"type": "model_rewrite", "rules": [{"match": DAILY, "to": "outside"}]}
        self.configure(plugins=[rewrite])
        self.call(status=403)
        self.assertNotIn(DAILY, self.aliases())
        self.configure(routing_rules=[{"alias": DAILY, "to": "a"}])
        self.call(status=403)
        self.assertNotIn(DAILY, self.aliases())
        self.configure(plugins=[rewrite | {"rules": [{"match": "a", "to": DAILY}]}])
        self.call(alias="a", status=403)
        self.models["a"]["rules"] = [{"to": "outside"}]
        self.configure()
        self.call(key=self.key([DAILY, "a", "outside"]), status=503)
        self.call()
        self.models["a"].pop("rules")
        self.configure(plugins=[rewrite | {"rules": [{"match": "a", "to": "b"}]}])
        self.call(key=self.key([DAILY, "a"]), status=503)
        self.assertEqual(self.hits(), ["second"])

    def test_conditional_pause_preference_and_locked_member(self):
        self.models["a"] = {"stays": "strict", "upstreams": [route("one"), route("two", name="backup")],
                            "rules": [{"prefer_upstream": "backup"}]}
        self.configure()
        self.call()
        self.configure(routing_rules=[{"alias": "a", "action": "pause"}])
        self.call()
        self.configure(routing_rules=[{"alias": DAILY, "action": "pause"}])
        self.call(status=503)
        self.assertNotIn(DAILY, self.aliases())
        self.assertEqual(self.hits(), ["two", "second"])

    def test_failover_and_rate_limits_stay_in_the_original_pool(self):
        self.models["a"] = {"upstreams": [route("fail-first"), route("recovered")]}
        gateway = self.configure(plugins=[{"type": "rate_limit", "rpm": 1}])
        self.call()
        entry, = gateway.usage_report()["recent"]
        self.assertEqual((entry["alias"], entry["model"], entry["failover_hops"]), ("a", "recovered", 1))
        self.call(alias="a", status=429)
        self.models["a"] = route("fail-alone")
        self.configure()
        self.call(status=503)
        self.assertEqual(self.hits(), ["fail-first", "recovered", "fail-alone"])

    def test_key_budget_is_shared_with_direct_calls_and_counts_one_completion(self):
        gateway = self.configure()
        key = self.key([DAILY, "a", "b"], daily_token_limit=3)
        self.call(key=key)
        entry, = gateway.usage_report()["recent"]
        self.assertEqual((entry["alias"], entry["agent"], entry["prompt_tokens"], entry["completion_tokens"]),
                         ("a", "tester", 2, 1))
        self.call(alias="b", key=key, status=429)
        self.assertEqual(self.hits(), ["first"])
