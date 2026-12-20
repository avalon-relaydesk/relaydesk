"""Avalon Saber Personal Coordinating Agent Sidecar (Lean Native-Lite + 3-Tier Router + Work Ledger)."""
from __future__ import annotations

from .agent import HAS_GOOGLE_ADK, default_runtime_mode
from .config import CommanderCharter, SaberConfig
from .ledger import SaberWorkLedger
from .router import SaberDispatchRouter, TierDecision
from .runtime_protocol import SABER_VERSION as __version__

SABER_RUNTIME_MODE = default_runtime_mode()

__all__ = [
    "CommanderCharter",
    "HAS_GOOGLE_ADK",
    "SABER_RUNTIME_MODE",
    "SaberConfig",
    "SaberDispatchRouter",
    "SaberWorkLedger",
    "TierDecision",
    "__version__",
    "default_runtime_mode",
]
