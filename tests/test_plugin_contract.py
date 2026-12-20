"""Integration checks for the public SDK and the real model-gateway loader."""
from pathlib import Path
import io
import json
import unittest
import tempfile
from unittest.mock import patch
from types import SimpleNamespace

from desk.model_gateway import Gateway, Handler
from desk import model_plugins as host
import avalon_plugin_sdk as sdk


ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "packages" / "avalon-plugin-sdk" / "examples"


class PluginContractTests(unittest.TestCase):
    def test_contract_identity_and_real_example(self):
        for key in ("GatewayPlugin", "PluginContext", "PluginError"):
            self.assertIs(getattr(host, key), getattr(sdk, key))
        specs = [{"type": "external", "module": "response_counter"}]
        counter, = host.load_plugins(specs, plugin_dir=EXAMPLES)
        self.assertEqual(counter.status()["after_response_calls"], 0)
        context = host.PluginContext(protocol="chat", requested_model="sample")
        result = {"choices": []}
        self.assertIs(counter.after_response(context, result), result)
        self.assertEqual(counter.status(), {"name": "response_counter", "after_response_calls": 1})

    def test_error_crosses_gateway_boundary_without_live_upstream(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "guard.py").write_text(
                "from avalon_plugin_sdk import GatewayPlugin, PluginContext, PluginError\n"
                "class Guard(GatewayPlugin):\n"
                "    def before_route(self, ctx, payload):\n"
                "        assert isinstance(ctx, PluginContext)\n"
                "        raise PluginError(429, 'example quota')\n"
                "def create_plugin(options): return Guard()\n", encoding="utf-8")
            local = "example-local-test-0123456789"
            gateway = Gateway({
                "models": {"alpha": {"model": "m1", "base_url_env": "BASE", "api_key_env": "KEY",
                                     "protocols": ["chat"]}},
                "plugin_dir": tmp, "plugins": [{"type": "external", "module": "guard"}],
            }, {"RELAYDESK_MODEL_KEY": local, "BASE": "https://api.example.test/v1", "KEY": "example"})
            raw = json.dumps({"model": "alpha", "messages": []}).encode()
            incoming = io.BytesIO((
                "POST /v1/chat/completions HTTP/1.0\r\n"
                f"Authorization: Bearer {local}\r\nContent-Type: application/json\r\n"
                f"Content-Length: {len(raw)}\r\n\r\n").encode() + raw)
            output = bytearray()
            sock = SimpleNamespace(makefile=lambda *a: incoming, settimeout=lambda *a: None,
                                   sendall=output.extend)
            with patch("desk.model_gateway.request.build_opener") as opener:
                Handler(sock, ("127.0.0.1", 1), SimpleNamespace(gateway=gateway))
                opener.return_value.open.assert_not_called()
            self.assertIn(b" 429 ", bytes(output).splitlines()[0])
            self.assertIn(b"example quota", output)

    def test_loading_guards_and_legacy_host(self):
        with tempfile.TemporaryDirectory() as tmp:
            entry = Path(tmp) / "example.py"
            spec = [{"type": "external", "module": "example"}]
            entry.write_text("raise AssertionError('must not execute')\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "disabled"):
                host.load_plugins(spec, plugin_dir=tmp, allow_external=False)
            for module in ("../example", "/example", "bad.name"):
                with self.assertRaises(ValueError):
                    host.load_external_plugin(tmp, module, {})
            entry.write_text("def create_plugin(options): return object()\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "GatewayPlugin"):
                host.load_plugins(spec, plugin_dir=tmp)
            entry.write_text("from desk.model_plugins import GatewayPlugin\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "create_plugin"):
                host.load_plugins(spec, plugin_dir=tmp)
            entry.write_text("from desk.model_plugins import GatewayPlugin\n"
                             "def create_plugin(options): return GatewayPlugin()\n", encoding="utf-8")
            self.assertIsInstance(host.load_plugins(spec, plugin_dir=tmp)[0], host.GatewayPlugin)
