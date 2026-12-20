"""Resolve the SDK once so a trusted plugin and the gateway share Python types."""
import importlib.util
from pathlib import Path
import sys


def _resolve_sdk():
    package = "avalon_plugin_sdk"
    # Preserve identity when an embedding application imported the SDK first.
    if package in sys.modules:
        return sys.modules[package]

    root = Path(__file__).resolve().parents[1]
    entry = root / "packages" / "avalon-plugin-sdk" / package / "__init__.py"
    if not entry.is_file():
        # A distributor can install the standalone package in the interpreter instead.
        import avalon_plugin_sdk
        return avalon_plugin_sdk

    # Do not add arbitrary plugin or working directories to sys.path. Python must
    # see the public package name before resolving the SDK's relative imports.
    if entry.resolve() != entry:
        raise ImportError("Refusing linked plugin SDK files")
    spec = importlib.util.spec_from_file_location(package, entry)
    if not spec or not spec.loader:
        raise ImportError("Cannot load the bundled Avalon plugin SDK")
    module = importlib.util.module_from_spec(spec)
    existing = sys.modules.setdefault(package, module)
    if existing is not module:
        return existing
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(package, None)
        sys.modules.pop(package + ".sdk", None)
        raise
    return module


_sdk = _resolve_sdk()
if _sdk.SDK_VERSION != "0.1.0":
    raise ImportError("This gateway requires avalon-plugin-sdk 0.1.0")
GatewayPlugin = _sdk.GatewayPlugin
PluginContext = _sdk.PluginContext
PluginError = _sdk.PluginError
