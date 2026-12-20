# SPDX-License-Identifier: Apache-2.0
"""Standalone Apache-2.0 plugin SDK for RelayDesk / Avalon model gateway."""

from .sdk import (
    SDK_VERSION,
    GatewayPlugin,
    PluginContext,
    PluginError,
    PluginFactory,
    RequestEnvelope,
    ResponseEnvelope,
    UpstreamCandidate,
)

__version__ = SDK_VERSION

__all__ = [
    "GatewayPlugin",
    "PluginContext",
    "PluginError",
    "PluginFactory",
    "RequestEnvelope",
    "ResponseEnvelope",
    "SDK_VERSION",
    "UpstreamCandidate",
    "__version__",
]
