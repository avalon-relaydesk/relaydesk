"""Framework-agnostic runtime protocol, A2A TaskState mapping, structured artifacts, and AgentCard signing.

STRICT RULE: ZERO ``google.adk`` / ``google.genai`` imports in this module.
Future runtime backends implement :class:`SaberRuntimeBackend` without touching Core Memory,
Skills, Heartbeat, Guardrails, or Charter.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

SABER_VERSION: str = "3.5.1"

A2A_TASK_STATES: tuple[str, ...] = (
    "submitted",
    "working",
    "input-required",
    "completed",
    "canceled",
    "failed",
)

_RUN_TO_A2A_STATE: dict[str, str] = {
    "draft": "submitted",
    "submitted": "submitted",
    "active": "working",
    "waiting_agents": "working",
    "verifying": "working",
    "working": "working",
    "awaiting_human_gate": "input-required",
    "input-required": "input-required",
    "input_required": "input-required",
    "completed": "completed",
    "arbitrated": "completed",
    "revoked": "canceled",
    "canceled": "canceled",
    "cancelled": "canceled",
    "failed": "failed",
}

_A2A_TO_RUN_STATUS: dict[str, str] = {
    "submitted": "draft",
    "working": "active",
    "input-required": "awaiting_human_gate",
    "completed": "completed",
    "canceled": "revoked",
    "failed": "failed",
}


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _canonical_json_bytes(obj: Any) -> bytes:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")


def map_run_status_to_a2a_state(run_status: str) -> str:
    """Map Saber internal ``saber_runs.status`` to standard A2A TaskState values."""
    key = str(run_status or "").strip().lower()
    return _RUN_TO_A2A_STATE.get(key, "working" if not key else "completed")


def map_a2a_state_to_run_status(a2a_state: str) -> str:
    """Map an A2A TaskState string back to Saber's internal ``saber_runs.status``."""
    key = str(a2a_state or "").strip().lower()
    return _A2A_TO_RUN_STATUS.get(key, "failed")


def build_structured_a2a_artifacts(
    *,
    task_id: str,
    reply_text: str,
    run_obj: Mapping[str, Any] | None = None,
    runtime_mode: str = "native-lite",
    node_id: str = "",
    form_id: str = "knight",
    actions: Sequence[Mapping[str, Any]] | None = None,
    human_gate: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Build standard A2A v1.0 artifacts: human executive report + machine-readable execution receipt."""
    run = dict(run_obj or {})
    run_status = str(run.get("status") or "completed")
    a2a_state = map_run_status_to_a2a_state(run_status)
    tid = str(task_id or run.get("id") or "task_unknown")
    eff_actions = list(actions) if actions is not None else list(run.get("actions") or [])
    eff_trace = list(run.get("tool_trace") or [])

    receipt_data: dict[str, Any] = {
        "schema_version": "avalon-a2a-receipt-v1",
        "run_id": str(run.get("id") or tid),
        "run_status": run_status,
        "a2a_state": a2a_state,
        "engine_mode": str(run.get("engine_mode") or runtime_mode),
        "llm_mode": str(run.get("llm_mode") or ""),
        "node_id": str(node_id or ""),
        "form_id": str(form_id or "knight"),
        "latency_ms": int(run.get("latency_ms") or 0),
        "usage": dict(
            run.get("usage")
            or {
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "total_tokens": int(run.get("tokens_used") or 0),
                "estimated": True,
            }
        ),
        "thread_id": str(run.get("thread_id") or ""),
        "task_ids": list(run.get("task_ids") or []),
        "roundtable_id": str(run.get("roundtable_id") or ""),
        "handoff_ids": list(run.get("handoff_ids") or []),
        "actions_count": len(eff_actions),
        "tool_trace": eff_trace,
    }
    if human_gate:
        receipt_data["human_gate"] = dict(human_gate)
    elif run_status == "awaiting_human_gate":
        receipt_data["human_gate"] = {
            "required": True,
            "reason": str(run.get("summary") or "触发机主宪章红线，等待审批"),
        }

    receipt_data["receipt_sha256"] = hashlib.sha256(_canonical_json_bytes(receipt_data)).hexdigest()

    return [
        {
            "artifactId": f"art_report_{tid}",
            "name": "executive_report",
            "description": "Human-readable coordination summary from Saber.",
            "parts": [{"kind": "text", "text": str(reply_text or "")}],
        },
        {
            "artifactId": f"art_receipt_{tid}",
            "name": "structured_execution_receipt",
            "description": "Machine-verifiable Avalon coordination receipt with trace, usage, and state.",
            "parts": [{"kind": "data", "data": receipt_data}],
            "metadata": {
                "schema_version": "avalon-a2a-receipt-v1",
                "receipt_sha256": receipt_data["receipt_sha256"],
            },
        },
    ]


def sign_agent_card_dict(
    card: Mapping[str, Any],
    *,
    state_dir: str | Path | None = None,
    private_key: Any = None,
    create_key: bool = False,
) -> dict[str, Any]:
    """Optionally attach an Ed25519 signature block to an AgentCard dictionary.

    Reuses ``desk.e2ee`` persistent node identity key (``<state_dir>/node_federation.key``)
    when available; degrades gracefully without raising when cryptography or key is absent.
    """
    out = dict(card)
    out.pop("signature", None)
    try:
        from desk import e2ee as _e2ee
    except Exception:
        return out
    if not _e2ee.crypto_available():
        return out

    key = private_key
    if key is None and state_dir is not None:
        try:
            key = _e2ee.load_or_create_identity_key(state_dir, create=create_key)
        except (FileNotFoundError, OSError, ValueError):
            return out
    if key is None:
        return out

    canonical = _canonical_json_bytes(out)
    payload_sha256 = hashlib.sha256(canonical).hexdigest()
    pub_hex = _e2ee.identity_public_hex(key)
    sig_hex = _e2ee.sign_bytes(key, canonical)
    avalon_meta = out.get("avalon") if isinstance(out.get("avalon"), Mapping) else {}
    kid = str(avalon_meta.get("node_id") or "") or pub_hex[:16]
    out["signature"] = {
        "alg": "Ed25519",
        "kid": kid,
        "public_key": pub_hex,
        "payload_sha256": payload_sha256,
        "sig": sig_hex,
        "signed_at": _utc_now(),
    }
    return out


_AGENT_CARD_SIGNATURE_FIELDS: frozenset[str] = frozenset(
    {"signature", "ed25519_signature", "card_signature"}
)


def verify_agent_card_signature(
    card: Mapping[str, Any],
    *,
    expected_public_key: str = "",
) -> dict[str, Any]:
    """Verify the Ed25519 signature of an AgentCard (supports both nested dict and flat hex formats)."""
    if not isinstance(card, Mapping):
        return {"signed": False, "valid": False, "reason": "invalid_card"}

    raw_sig = card.get("signature")
    if raw_sig is None:
        raw_sig = card.get("ed25519_signature") or card.get("card_signature")

    pub_hex = ""
    sig_hex = ""
    claimed_sha = ""
    kid = ""

    if isinstance(raw_sig, Mapping):
        alg = str(raw_sig.get("alg") or "Ed25519").strip()
        if alg != "Ed25519":
            return {"signed": True, "valid": False, "reason": f"unsupported_alg:{alg}"}
        pub_hex = str(
            raw_sig.get("public_key")
            or raw_sig.get("ed25519_pub")
            or card.get("ed25519_pub")
            or expected_public_key
            or ""
        ).strip().lower()
        sig_hex = str(
            raw_sig.get("sig")
            or raw_sig.get("signature")
            or raw_sig.get("ed25519_signature")
            or ""
        ).strip().lower()
        claimed_sha = str(raw_sig.get("payload_sha256") or "").strip().lower()
        kid = str(raw_sig.get("kid") or "")
    elif isinstance(raw_sig, str) and raw_sig.strip():
        # Flat AgentCard signature format (`card["ed25519_pub"]` + `card["signature"] = <128-hex>`).
        sig_hex = raw_sig.strip().lower()
        pub_hex = str(
            card.get("ed25519_pub")
            or card.get("public_key")
            or expected_public_key
            or ""
        ).strip().lower()
        avalon_meta = card.get("avalon") if isinstance(card.get("avalon"), Mapping) else {}
        kid = str(card.get("node_id") or avalon_meta.get("node_id") or pub_hex[:16])
    else:
        return {"signed": False, "valid": False, "reason": "missing_signature"}

    if not sig_hex or not pub_hex:
        return {"signed": True, "valid": False, "reason": "missing_signature_or_public_key"}

    if expected_public_key:
        exp_norm = str(expected_public_key).strip().lower()
        if pub_hex != exp_norm:
            return {"signed": True, "valid": False, "reason": "public_key_mismatch"}

    unsigned = {k: v for k, v in card.items() if k not in _AGENT_CARD_SIGNATURE_FIELDS}
    canonical = _canonical_json_bytes(unsigned)
    actual_sha = hashlib.sha256(canonical).hexdigest()
    if claimed_sha and actual_sha != claimed_sha:
        return {"signed": True, "valid": False, "reason": "payload_sha256_mismatch"}

    try:
        from desk import e2ee as _e2ee
    except Exception:
        return {"signed": True, "valid": False, "reason": "crypto_unavailable"}
    if not _e2ee.crypto_available():
        return {"signed": True, "valid": False, "reason": "crypto_unavailable"}

    try:
        verified = bool(_e2ee.verify_signature(pub_hex, sig_hex, canonical))
    except Exception:
        verified = False
    if not verified:
        return {"signed": True, "valid": False, "reason": "invalid_ed25519_signature"}
    return {
        "signed": True,
        "valid": True,
        "alg": "Ed25519",
        "kid": kid,
        "public_key": pub_hex,
        "payload_sha256": actual_sha,
        "reason": "",
    }


@dataclass(frozen=True)
class EngineCapabilities:
    """Declares optional capabilities supported by a pluggable Saber runtime backend."""

    engine_name: str
    version: str = ""
    supports_tools: bool = True
    supports_a2a: bool = False
    supports_mcp: bool = False
    supports_compaction: bool = False
    supports_streaming: bool = False
    supports_guardrails: bool = True

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@runtime_checkable
class SaberRuntimeBackend(Protocol):
    """Minimal pluggable execution backend interface for Avalon's Personal Agent Core."""

    @property
    def engine_name(self) -> str:
        """Identifier of the active runtime engine (e.g. ``'google-adk'``, ``'native-lite'``)."""
        ...

    def run_command(
        self,
        prompt: str,
        *,
        scope: str | None = None,
        user_id: str = "owner",
        session_id: str | None = None,
    ) -> dict[str, Any]:
        """Execute one bounded owner coordination command and return structured run output."""
        ...

    def get_status(self, *, probe_gateway: bool = False) -> dict[str, Any]:
        """Return a non-secret runtime & Personal Core health snapshot."""
        ...

    def list_tools(self) -> list[str]:
        """Return the names of tools currently registered on the runtime backend."""
        ...


def describe_backend(backend: SaberRuntimeBackend) -> dict[str, Any]:
    """Return a concise framework-neutral summary of any SaberRuntimeBackend implementation."""
    tools = list(backend.list_tools())
    caps = getattr(backend, "capabilities", None)
    cap_dict = caps.to_dict() if isinstance(caps, EngineCapabilities) else None
    return {
        "engine_name": str(backend.engine_name),
        "tool_count": len(tools),
        "tools": tools,
        "capabilities": cap_dict,
    }
