"""Translation is opt-in, one-way through a selected gateway alias and never persisted."""
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from desk import gateway_bridge as bridge
from desk import gateway_profiles as profiles
from desk.gateway_translation import translate
from desk.store import Fault


def reply(text="纯文本译文", **fields):
    message = {"role": "assistant", "content": text, **fields}
    return {"choices": [{"finish_reason": "stop", "message": message}]}


class GatewayTranslationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="avalon-translation-")
        self.addCleanup(tmp.cleanup)
        self.server = SimpleNamespace(state=Path(tmp.name), worker_only=False,
                                      store=SimpleNamespace(owner_id="owner", check_access=Mock()))
        folder = self.server.state / "model-profiles"
        folder.mkdir()
        self.master = "synthetic-master-key-for-translation"
        (folder / "secrets.env").write_text(f'RELAYDESK_MODEL_KEY="{self.master}"\n', encoding="utf-8")
        self.env = {"MY_PRIVATE_VALUE": "not-prefixed-value", "SECOND_VALUE": "other-private-value"}
        self.node = {"name": "synthetic", "model": "native-chat", "protocols": ["chat", "responses"],
                     "base_url": "https://provider.invalid/v1", "api_key_env": "MY_PRIVATE_VALUE"}
        self.config = {"host": "127.0.0.1", "port": 17777, "models": {
            "fixture": {"upstreams": [self.node]},
            "other": self.node | {"api_key_env": "SECOND_VALUE", "protocols": ["messages"]},
        }}
        self.path = folder / "gateway.json"
        self.data = {"alias": "fixture", "description": "Basic support for browsing packages.", "confirm": True}
        self.save()
        health = patch.object(bridge, "_probe_healthz", return_value=True)
        self.health = health.start()
        self.addCleanup(health.stop)
        requester = patch.object(bridge, "_gateway_request", return_value=reply())
        self.request = requester.start()
        self.addCleanup(requester.stop)

    def save(self):
        self.path.write_bytes(profiles.encode_json(self.config))
        self.data["revision"] = profiles.revision(self.server.state)

    def reject(self, data, status):
        with self.assertRaises(Fault) as caught:
            translate(self.server, data, environ=self.env)
        self.assertEqual(caught.exception.status, status)
        for value in [self.master, *self.env.values(), "raw-upstream-details"]:
            self.assertNotIn(value, str(caught.exception))

    def test_only_the_confirmed_description_and_chat_alias_go_into_a_single_request(self):
        before = {p.name: p.read_bytes() for p in self.path.parent.iterdir()}
        result = translate(self.server, self.data, environ=self.env)
        self.assertEqual(result, {"translation": "纯文本译文", "alias": "fixture"})
        self.request.assert_called_once()
        args, kwargs = self.request.call_args
        self.assertEqual(args[:4], (17777, self.master, "POST", "/v1/chat/completions"))
        self.assertEqual(kwargs, {"timeout": 9, "host": "127.0.0.1"})
        payload = args[4]
        self.assertEqual(set(payload), {"model", "messages", "max_tokens", "stream"})
        self.assertEqual(payload["model"], "fixture")
        self.assertIs(payload["stream"], False)
        self.assertTrue(0 < payload["max_tokens"] <= 1024)
        self.assertEqual([m["role"] for m in payload["messages"]], ["system", "user"])
        self.assertIn("简体中文", payload["messages"][0]["content"])
        self.assertEqual(payload["messages"][1]["content"], self.data["description"])
        for value in [self.master, *self.env.values(), self.data["revision"], "provider.invalid"]:
            self.assertNotIn(value, json.dumps(payload))
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.path.parent.iterdir()})

    def test_confirmation_schema_length_and_credential_checks_precede_model_submission(self):
        for raw in (
            None, [], {}, self.data | {"confirm": 1}, self.data | {"confirm": "true"},
            self.data | {"confirm": False}, self.data | {"extra": "ignored"}, self.data | {"alias": []},
            self.data | {"alias": "fixture\n"}, self.data | {"tools": []},
        ):
            self.reject(raw, 400)
        for text in (
            "", "   ", None, True, [], "a" * 301, "before\nafter", "embedded\u2028line", "hidden\u202e",
            self.master, "Visible " + self.env["MY_PRIVATE_VALUE"], self.env["SECOND_VALUE"],
            "Bearer token-12345", "secret=value", "sk-synthetic-test-value", "api_key=not-an-api-key",
            "npm_abcdefghijklmno", "https://user:pass@example.invalid/resource",
        ):
            with self.subTest(description_type=type(text).__name__):
                self.reject(self.data | {"description": text}, 400)
        self.request.assert_not_called()
        translate(self.server, self.data | {"description": "字" * 300}, environ=self.env)
        self.request.assert_called_once()

    def test_non_owner_denied_before_accessing_gateway(self):
        with self.assertRaises(Fault) as caught:
            bridge.handle(self.server, "backend", "POST", "/api/gateway/translate", self.data)
        self.assertEqual(caught.exception.status, 403)
        self.health.assert_not_called()
        self.request.assert_not_called()

    def test_missing_paused_non_chat_and_mixed_protocol_pool_are_rejected(self):
        self.reject(self.data | {"alias": "missing"}, 400)
        self.reject(self.data | {"alias": "other"}, 400)
        self.config["models"]["fixture"]["paused"] = True
        self.save()
        self.reject(self.data, 400)
        self.config["models"]["fixture"] = {"upstreams": [self.node, self.config["models"]["other"]]}
        self.save()
        self.reject(self.data, 400)
        self.config["models"]["fixture"] = {"upstreams": [self.node]}
        self.config["enabled_models_env"] = "ACTIVE_ROUTES"
        self.env["ACTIVE_ROUTES"] = "other"
        self.save()
        self.reject(self.data, 409)
        self.request.assert_not_called()

    def test_offline_unapplied_stale_or_changed_config_cannot_produce_a_translation(self):
        self.health.return_value = False
        self.reject(self.data, 503)
        self.health.return_value = True
        self.server.gateway_pending_reload = True
        self.reject(self.data, 409)
        self.server.gateway_pending_reload = False
        for revision in ("invalid", "", False, None):
            self.reject(self.data | {"revision": revision}, 409)
        self.request.assert_not_called()

        def concurrent_edit(*args, **kwargs):
            (self.path.parent / "gateway.env").write_bytes(b"# concurrent edit\n")
            return reply()

        self.request.side_effect = concurrent_edit
        self.reject(self.data, 409)
        self.request.assert_called_once()

    def test_reject_tools_reflected_keys_incomplete_and_rich_responses(self):
        for response in (
            None, [], {}, {"choices": []}, {"error": "raw-upstream-details", **reply()},
            {"choices": [{"finish_reason": "length", "message": {"content": "incomplete"}}]},
            reply(role="tool"), reply(tool_calls=[{"name": "raw-upstream-details"}]),
            reply(function_call={"name": "raw-upstream-details"}), reply(refusal="not available"),
            reply(""), reply([]), reply("a" * 1001), reply("<script>untrusted</script>"),
            reply(self.master), reply("leaked " + self.env["MY_PRIVATE_VALUE"]), reply(self.env["SECOND_VALUE"]),
            reply("Bearer token123456"),
        ):
            self.request.reset_mock()
            self.request.return_value = response
            self.reject(self.data, 502)
            self.request.assert_called_once()

    def test_timeout_rate_limit_and_provider_errors_never_echo_body_or_retry(self):
        for error, code in (
            (bridge._GatewayUnavailable("raw-upstream-details"), 503), (TimeoutError("raw-upstream-details"), 503),
            (bridge._GatewayHTTPError(429, "raw-upstream-details", body=self.master), 429),
            (bridge._GatewayHTTPError(403, self.master, body="raw-upstream-details"), 502),
        ):
            self.request.reset_mock()
            self.request.side_effect = error
            self.reject(self.data, code)
            self.request.assert_called_once()
