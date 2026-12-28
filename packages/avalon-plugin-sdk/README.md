# avalon-plugin-sdk

**License:** Apache-2.0 (Stage 0 standalone package — zero AGPL / `desk.*` dependencies)

Pure Python standard-library contracts for writing RelayDesk / Avalon model gateway middleware plugins without importing any AGPL-licensed server internals.

## Exports

- `GatewayPlugin` — base class for 7 lifecycle hooks (`before_route`, `on_select_upstream`, `before_upstream`, `on_stream_event`, `after_response`, `on_usage`, `on_error`) and a `status` method
- `PluginContext` — per-request correlation, protocol, routing, and metadata context
- `RequestEnvelope` / `ResponseEnvelope` / `UpstreamCandidate` — typed request/response/candidate envelopes
- `PluginError` — structured HTTP error raised by plugins to short-circuit requests

## Example

```python
from avalon_plugin_sdk import GatewayPlugin, PluginContext, PluginError

class HeaderTagPlugin(GatewayPlugin):
    name = "header_tag"

    def before_upstream(self, ctx: PluginContext, outgoing_headers: dict, upstream_body: dict):
        merged = dict(outgoing_headers)
        merged["X-Plugin-Tag"] = "demo"
        return merged, upstream_body


def create_plugin(options):
    return HeaderTagPlugin()
```

The host loads one trusted Python module from an explicit `plugin_dir`. The
module must export `create_plugin(options)` and return a `GatewayPlugin`. This
gateway uses SDK 0.1.0 for the plugin class, request context and exceptions.
Source builds include the SDK. Distributors using a separate environment must
install this package in the same interpreter as the gateway.

From the source root, try [the response counter](examples/response_counter.py)
without an upstream service or credentials.

```sh
python -m unittest tests.test_plugin_contract
```

For a local gateway, copy only the reviewed example into a trusted directory and
add these fields to the existing gateway configuration.

```json
{
  "plugin_dir": "/srv/example/plugins",
  "plugins": [{"type": "external", "module": "response_counter"}]
}
```

Plugins run inside the gateway. A module can access sensitive data, including
upstream authorization headers. Never load unreviewed code. Use
`--disable-external-plugins` to block external loading before module execution.

## What the response counter counts

The `examples/response_counter.py` example counts calls to its own `after_response` hook. Each call adds 1, whatever result object it receives. It does not count tokens, bytes, streamed chunks, retries, or requests that fail before `after_response` runs. The count lives in memory on the plugin instance, so it starts at 0 when the plugin is created and resets when the plugin is recreated.

This synthetic example runs from the SDK package root and calls the hook twice:

```python
from examples.response_counter import create_plugin

plugin = create_plugin({})
result = {"data": [1, 2]}
print(plugin.status())  # {'name': 'response_counter', 'after_response_calls': 0}
returned = plugin.after_response(None, result)
print(returned is result, result)  # True {'data': [1, 2]}
returned = plugin.after_response(None, result)
print(returned is result, result)  # True {'data': [1, 2]}
print(plugin.status())  # {'name': 'response_counter', 'after_response_calls': 2}
print(create_plugin({}).status())  # {'name': 'response_counter', 'after_response_calls': 0}
```

The second argument is not inspected by the example, which is why passing the same result object twice still adds 2 and leaves its contents intact. In the gateway, `after_response` receives the real response envelope. A production counter that must survive restarts, or that must count only successful responses, needs its own storage and its own success check.
