# SPDX-License-Identifier: Apache-2.0
"""Pure abstract plugin contracts for RelayDesk / Avalon model gateway extensions.

Zero dependencies on ``desk.*`` or any AGPL-licensed module.
"""
from __future__ import annotations

from abc import ABC
from dataclasses import dataclass, field
import time
from typing import Any, Callable, Sequence


SDK_VERSION = "0.1.0"


class PluginError(Exception):
    """Structured HTTP error raised by a plugin to short-circuit a gateway request."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = int(status)
        self.message = str(message)


@dataclass
class PluginContext:
    """Mutable per-request context passed across every middleware hook."""

    protocol: str
    requested_model: str
    alias: str = ""
    headers: dict[str, str] = field(default_factory=dict)
    query: str = ""
    upstream_name: str = ""
    upstream_index: int = 0
    started_at: float = field(default_factory=time.monotonic)
    status: int = 0
    usage: dict[str, Any] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)
    agent: str = "unknown"
    roundtable_id: str = ""
    handoff_id: str = ""
    failover_hops: int = 0


@dataclass(frozen=True)
class UpstreamCandidate:
    """Read-only descriptor of an upstream candidate in routing selection hooks."""

    index: int
    name: str
    model: str
    protocols: tuple[str, ...]
    weight: float = 1.0
    provider: str = ""


@dataclass
class RequestEnvelope:
    """Typed wrapper for an incoming or outgoing gateway request payload."""

    protocol: str
    headers: dict[str, str] = field(default_factory=dict)
    body: dict[str, Any] = field(default_factory=dict)
    query: str = ""


@dataclass
class ResponseEnvelope:
    """Typed wrapper for a gateway response payload."""

    status: int = 200
    body: Any = None
    headers: dict[str, str] = field(default_factory=dict)
    streamed: bool = False


class GatewayPlugin(ABC):
    """Base contract for RelayDesk / Avalon model gateway reverse-proxy plugins."""

    name: str = "base"

    def before_route(self, ctx: PluginContext, payload: dict[str, Any]) -> dict[str, Any]:
        """Inspect or rewrite the client payload before model route resolution."""
        return payload

    def on_select_upstream(
        self,
        ctx: PluginContext,
        candidates: Sequence[tuple[int, Any]],
    ) -> Sequence[tuple[int, Any]]:
        """Filter or reorder candidate upstream targets selected by the router."""
        return candidates

    def before_upstream(
        self,
        ctx: PluginContext,
        outgoing_headers: dict[str, str],
        upstream_body: dict[str, Any],
    ) -> tuple[dict[str, str], dict[str, Any]]:
        """Inspect, transform, or reject outgoing upstream headers and JSON body."""
        return outgoing_headers, upstream_body

    def on_stream_event(self, ctx: PluginContext, chunk: bytes) -> bytes:
        """Transform or observe raw SSE stream chunks (empty ``b''`` signals EOF)."""
        return chunk

    def after_response(self, ctx: PluginContext, result: Any) -> Any:
        """Inspect or transform a completed upstream JSON response."""
        return result

    def on_usage(self, ctx: PluginContext, record: dict[str, Any]) -> None:
        """Observe finalized request usage and latency metrics."""
        return None

    def on_error(self, ctx: PluginContext, status: int, reason: str) -> None:
        """Observe request or upstream errors (including mid-stream failures)."""
        return None

    def status(self) -> dict[str, Any]:
        """Return safe, secret-free plugin health metadata."""
        return {"name": self.name}


PluginFactory = Callable[[dict[str, Any]], GatewayPlugin]
