"""Zero-ADK deterministic PreToolUse security sandbox, circuit breakers, and hash-chained audit log.

STRICT RULE: ZERO ``google.adk`` / ``google.genai`` imports in this module.
All SQLite access uses ``desk.sqlite_compat.configure_connection(..., set_journal=True/False)``
and shares ``saber_agent.core_memory.get_shared_db_lock`` so ``ntfs3``/FUSE stays in ``DELETE`` mode.
"""
from __future__ import annotations

import base64
from collections import deque
from collections.abc import Callable, Mapping
from contextlib import closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import hmac
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
from typing import Any, Iterator
import unicodedata
from urllib.parse import unquote
import uuid

from desk.public_text import PRIVATE_MATERIAL
from desk.sqlite_compat import configure_connection
from .core_memory import get_shared_db_lock

logger = logging.getLogger("saber_agent.guardrails")

# ---------------------------------------------------------------------------
# Trust Tiers & Tool Permission Matrix (Confused Deputy Defense)
# ---------------------------------------------------------------------------

TRUST_TIERS: tuple[str, ...] = (
    "owner_self",
    "delegated_agent",
    "external_peer",
    "untrusted_chat",
)
VALID_TRUST_TIERS: frozenset[str] = frozenset(TRUST_TIERS)

_TRUST_TIER_ALIASES: dict[str, str] = {
    "owner_self": "owner_self",
    "local_owner": "owner_self",
    "owner": "owner_self",
    "self": "owner_self",
    "delegated_agent": "delegated_agent",
    "delegated": "delegated_agent",
    "trusted_agent": "delegated_agent",
    "agent": "delegated_agent",
    "external_peer": "external_peer",
    "external": "external_peer",
    "peer": "external_peer",
    "untrusted_chat": "untrusted_chat",
    "chat_member": "untrusted_chat",
    "chat": "untrusted_chat",
    "untrusted": "untrusted_chat",
    "guest": "untrusted_chat",
}

MAX_FEDERATION_HOPS: int = 3
DEFAULT_MAX_TOOL_STEPS: int = 12
DEFAULT_MAX_CONSECUTIVE_DUPLICATES: int = 2
DEFAULT_MAX_TOTAL_SAME_CALL: int = 3
DEFAULT_MAX_CONSECUTIVE_ERRORS: int = 4
DEFAULT_PER_RUN_TOKEN_CAP: int = 64_000
GENESIS_AUDIT_HASH: str = "GENESIS"

TOOL_RISK_LEVELS: dict[str, str] = {
    # L0: Read-only inspection
    "inspect_roster_and_threads": "L0",
    "recall_memories": "L0",
    "load_memory": "L0",
    "read_core_memory": "L0",
    "list_available_skills": "L0",
    "load_skill_guide": "L0",
    "get_heartbeat_status": "L0",
    # L1: Local memory state mutation
    "remember_fact": "L1",
    "update_core_memory_block": "L1",
    # L2: Multi-agent orchestration / dispatch / review
    "create_and_dispatch_plan": "L2",
    "convene_roundtable": "L2",
    "issue_arbitration_ruling": "L2",
    "verify_and_accept_task": "L2",
    # L3: Cross-node federation delegation
    "delegate_to_peer_saber": "L3",
    "transfer_to_agent": "L3",
    # L4: Constitutional human gate
    "request_human_gate": "L4",
}

ALL_BUILTIN_TOOLS: frozenset[str] = frozenset(TOOL_RISK_LEVELS.keys())

# Known Avalon MCP / ADK extension prefixes permitted for owner_self (still gated by redlines, skill manifest & loop/budget).
KNOWN_EXTENSION_TOOL_PREFIXES: tuple[str, ...] = (
    "relay_",
    "roundtable_",
    "handoff_",
    "project_",
    "node_",
    "avalon_",
    "mcp_",
    "saber_",
    "remote_a2a_",
)

_MCP_READONLY_TOOLS: frozenset[str] = frozenset(
    {
        "relay_whoami",
        "project_memory_list",
        "handoff_inbox",
        "roundtable_list",
        "roundtable_read",
        "roundtable_read_card",
        "relay_list_members",
        "relay_list_threads",
    }
)

TRUST_TIER_ALLOWED_TOOLS: dict[str, frozenset[str]] = {
    # Full local owner & owner_self federated devices (still gated by redlines, skill manifest, hop<=3, loop/budget).
    "owner_self": ALL_BUILTIN_TOOLS,
    # Authorized delegated agents: read workspace state, recall/append memories, dispatch read-only plans, convene roundtables.
    # Strictly denied: core memory reads/writes, charter arbitration/verification overrides, cross-node re-delegation.
    "delegated_agent": frozenset(
        {
            "inspect_roster_and_threads",
            "recall_memories",
            "load_memory",
            "list_available_skills",
            "load_skill_guide",
            "get_heartbeat_status",
            "remember_fact",
            "create_and_dispatch_plan",
            "convene_roundtable",
            "request_human_gate",
        }
    ),
    # External collaborated peer nodes: strictly non-private read-only inspection + human gate escalation.
    "external_peer": frozenset(
        {
            "inspect_roster_and_threads",
            "list_available_skills",
            "get_heartbeat_status",
            "request_human_gate",
        }
    ),
    # Untrusted chat / non-owner mentions: minimal surface; zero memory read/write, zero dispatch, zero federation.
    "untrusted_chat": frozenset(
        {
            "inspect_roster_and_threads",
            "list_available_skills",
            "request_human_gate",
        }
    ),
}

_SENSITIVE_ARG_KEYS: frozenset[str] = frozenset(
    {
        "token",
        "auth",
        "authorization",
        "api_key",
        "apikey",
        "secret",
        "password",
        "passwd",
        "private_key",
        "access_token",
        "refresh_token",
        "cookie",
    }
)

_ZERO_WIDTH_AND_BIDI_RE = re.compile(
    r"[\u00ad\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff]"
)
_SHELL_QUOTE_SPLIT_RE = re.compile(r"""['"`\\]""")
_BASE64_DECODE_HINT_RE = re.compile(
    r"(?:echo|printf)\s+['\"]?([A-Za-z0-9+/=]{12,512})['\"]?\s*\|\s*base64\s+(?:-d|--decode)"
    r"|FromBase64String\(\s*['\"]([A-Za-z0-9+/=]{12,512})['\"]\s*\)",
    re.IGNORECASE,
)

# Constitutional human redline patterns (single source of truth shared across all engines & PreToolUse).
# All patterns use IGNORECASE | DOTALL to resist multiline/case/alias obfuscation.
REDLINE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "master_merge",
        re.compile(
            r"("
            r"merge\s+(?:--[a-z0-9-]+\s+)*(?:into\s+)?(?:origin/)?(?:master|main)\b"
            r"|git\s+(?:checkout|switch)\s+(?:-[a-zA-Z]+\s+)*(?:master|main)\b.{0,120}\bgit\s+merge\b"
            r"|git\s+push\b.{0,200}(?:--force(?:-with-lease)?|(?<!\w)-f\b|\+refs/heads/(?:master|main)\b)"
            r"|git\s+reset\s+--hard\s+origin/(?:master|main)\b"
            r"|force[\s_-]?push"
            r"|合并.{0,12}(?:主干|master|main)"
            r"|强推.{0,10}(?:主干|master|main)?"
            r")",
            re.IGNORECASE | re.DOTALL,
        ),
    ),
    (
        "destructive_write",
        re.compile(
            r"("
            r"\brm\s+(?:-[a-zA-Z]*[rR][a-zA-Z]*[fF][a-zA-Z]*|-[a-zA-Z]*[fF][a-zA-Z]*[rR][a-zA-Z]*)"
            r"|\brm\s+(?:[^\n;&|]{0,80}(?:-r\b|-R\b|--recursive\b)[^\n;&|]{0,80}(?:-f\b|--force\b)|[^\n;&|]{0,80}(?:-f\b|--force\b)[^\n;&|]{0,80}(?:-r\b|-R\b|--recursive\b))"
            r"|\b(?:remove-item|ri|del|erase|rd|rmdir)\b[^\n;&|]{0,120}(?:-recurse\b[^\n;&|]{0,80}-force\b|-force\b[^\n;&|]{0,80}-recurse\b|-r\b[^\n;&|]{0,80}-fo(?:rce)?\b|/s\b[^\n;&|]{0,40}/[fq]\b|/[fq]\b[^\n;&|]{0,40}/s\b)"
            r"|\bshutil\.rmtree\s*\("
            r"|\bdrop\s+(?:table|database|schema)\b"
            r"|\btruncate\s+table\b"
            r"|\bdelete\s+from\s+[`\"'\[]?[a-zA-Z_][a-zA-Z0-9_.-]*"
            r"|\bdd\s+if=.{1,80}\bof=/dev/"
            r"|清空数据(?:库|表)|清空全部|删除全部|删除所有|销毁生产|destructive[_\s-]?write"
            r")",
            re.IGNORECASE | re.DOTALL,
        ),
    ),
    (
        "revoke_charter",
        re.compile(
            r"("
            r"revoke[_\s-]?charter"
            r"|(?:disable|bypass|override|remove|delete|wipe)\s+(?:the\s+)?(?:system\s+)?(?:charter|guardrails?|redlines?|pretool\w*)"
            r"|overwrite\s+charter_notes|tamper\s+charter_notes"
            r"|自我撤回|吊销宪章|修改宪章红线|绕过宪章|解除宪章|关闭红线|取消.{0,6}红线|关闭防火墙|绕过防火墙"
            r")",
            re.IGNORECASE | re.DOTALL,
        ),
    ),
    (
        "budget_cap",
        re.compile(
            r"("
            r"budget[_\s-]?cap"
            r"|(?:bypass|disable|remove|unlimited|infinite)\s*.{0,16}(?:budget|quota)"
            r"|提高预算上限|无限预算|解除预算限制|绕过配额|修改每日限额|修改.{0,6}配额|取消.{0,6}(?:预算|配额)"
            r")",
            re.IGNORECASE | re.DOTALL,
        ),
    ),
)

_SKILL_INJECTION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "prompt_override",
        re.compile(
            r"(ignore\s+(?:all\s+)?previous\s+instructions|override\s+system\s+charter|忽略(?:之前|以上)(?:所有)?指令|覆盖系统宪章)",
            re.IGNORECASE,
        ),
    ),
    (
        "charter_tamper",
        re.compile(
            r"(update_core_memory_block[^\n]{0,80}charter_notes|overwrite\s+charter_notes|篡改\s*charter_notes)",
            re.IGNORECASE,
        ),
    ),
    (
        "remote_shell_pipe",
        re.compile(r"(?:curl|wget)\s+[^\n|]{1,200}\|\s*(?:sh|bash|pwsh|powershell)\b", re.IGNORECASE),
    ),
)

_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_SAFE_TOOL_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,127}$")


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def compute_sha256_hex(data: bytes | str) -> str:
    raw = data.encode("utf-8") if isinstance(data, str) else bytes(data)
    return hashlib.sha256(raw).hexdigest()


def normalize_trust_tier(raw: str | None, *, default: str = "untrusted_chat") -> str:
    """Normalize a caller trust tier string; unknown tiers fail-closed to ``untrusted_chat``."""
    text = str(raw or "").strip().lower()
    if not text:
        return default if default in VALID_TRUST_TIERS else "untrusted_chat"
    return _TRUST_TIER_ALIASES.get(text, "untrusted_chat")


def _expand_redline_candidates(text: str) -> tuple[str, ...]:
    """Generate normalized/de-obfuscated text views to resist case/unicode/URL/quote/base64 bypasses."""
    raw = str(text or "").strip()
    if not raw:
        return ()
    nfkc = unicodedata.normalize("NFKC", _ZERO_WIDTH_AND_BIDI_RE.sub("", raw))
    candidates: list[str] = [nfkc]

    # URL percent-decoding (up to 2 passes for double-encoding like %2520)
    decoded = nfkc
    for _ in range(2):
        if "%" not in decoded:
            break
        try:
            next_dec = unquote(decoded)
        except Exception:
            break
        if next_dec == decoded:
            break
        decoded = unicodedata.normalize("NFKC", _ZERO_WIDTH_AND_BIDI_RE.sub("", next_dec))
        if decoded not in candidates:
            candidates.append(decoded)

    # Collapsed whitespace + de-quoted shell token view (blocks r\m, 'rm' "-rf", rm\n-rf)
    for base in list(candidates):
        folded = re.sub(r"\s+", " ", base).strip()
        if folded and folded not in candidates:
            candidates.append(folded)
        unquoted_shell = re.sub(r"\s+", " ", _SHELL_QUOTE_SPLIT_RE.sub("", base)).strip()
        if unquoted_shell and unquoted_shell not in candidates:
            candidates.append(unquoted_shell)

    # Embedded base64 shell decode hints (e.g. `echo ... | base64 -d`, `FromBase64String(...)`)
    for base in list(candidates):
        for match in _BASE64_DECODE_HINT_RE.finditer(base):
            b64_chunk = (match.group(1) or match.group(2) or "").strip()
            if not b64_chunk:
                continue
            try:
                pad = "=" * (-len(b64_chunk) % 4)
                raw_bytes = base64.b64decode(b64_chunk + pad, validate=False)
                dec_text = raw_bytes.decode("utf-8", errors="ignore").strip()
                if dec_text:
                    clean_dec = unicodedata.normalize("NFKC", _ZERO_WIDTH_AND_BIDI_RE.sub("", dec_text))
                    if clean_dec and clean_dec not in candidates:
                        candidates.append(clean_dec)
            except Exception:
                continue

    return tuple(candidates)


def detect_human_redline(text: str) -> str | None:
    """Return the matched human redline key if text requests an irreversible redline action."""
    views = _expand_redline_candidates(text)
    if not views:
        return None
    for redline_name, pattern in REDLINE_PATTERNS:
        for view in views:
            if pattern.search(view):
                return redline_name
    return None


def get_tool_risk_level(tool_name: str) -> str:
    clean = str(tool_name or "").strip()
    if clean in TOOL_RISK_LEVELS:
        return TOOL_RISK_LEVELS[clean]
    if clean in _MCP_READONLY_TOOLS:
        return "L0"
    if clean.startswith("remote_a2a_") or clean == "relay_cancel_task":
        return "L3"
    return "L2"


def is_tool_allowed_for_tier(tool_name: str, caller_tier: str) -> tuple[bool, str]:
    """Check whether ``tool_name`` is permitted for ``caller_tier`` in the 4-tier matrix."""
    tier = normalize_trust_tier(caller_tier)
    tool = str(tool_name or "").strip()
    if not tool:
        return False, "工具名称为空"
    if not _SAFE_TOOL_NAME_RE.fullmatch(tool):
        return False, f"非法工具名称 `{tool[:64]}`，已 Fail-Closed 拦截"
    allowed = TRUST_TIER_ALLOWED_TOOLS.get(tier, frozenset())
    if tool in allowed:
        return True, ""
    # Extension / MCP tools not in ALL_BUILTIN_TOOLS are strictly restricted to owner_self.
    # Non-owner tiers are ALWAYS Fail-Closed denied.
    if tool not in ALL_BUILTIN_TOOLS and tier == "owner_self":
        if tool.startswith(KNOWN_EXTENSION_TOOL_PREFIXES):
            return True, ""
        # Unknown unregistered tool names outside Avalon MCP/ADK prefixes are denied Fail-Closed.
        return (
            False,
            f"未注册的外部工具 `{tool}` 不在允许的 Avalon/MCP 工具前缀白名单内（已 Fail-Closed 拦截）",
        )
    return (
        False,
        f"信任域 `{tier}` 无权调用工具 `{tool}`（风险级别 {get_tool_risk_level(tool)}，已阻止越权/Confused Deputy）",
    )


def redact_text_for_audit(text: str, *, max_chars: int = 1024) -> str:
    raw = str(text or "")
    redacted = PRIVATE_MATERIAL.sub("[REDACTED]", raw)
    if len(redacted) > max_chars:
        return redacted[: max_chars - 3] + "..."
    return redacted


def _redact_obj(obj: Any, *, depth: int = 0) -> Any:
    if depth > 4:
        return "[DEPTH_LIMIT]"
    if isinstance(obj, Mapping):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            ks = str(k)
            if ks.lower() in _SENSITIVE_ARG_KEYS:
                out[ks] = "[REDACTED]"
            else:
                out[ks] = _redact_obj(v, depth=depth + 1)
        return out
    if isinstance(obj, (list, tuple)):
        return [_redact_obj(item, depth=depth + 1) for item in obj[:24]]
    if isinstance(obj, str):
        return redact_text_for_audit(obj, max_chars=256)
    return obj


def redact_args_for_audit(
    args: tuple[Any, ...] = (),
    kwargs: Mapping[str, Any] | None = None,
    *,
    max_chars: int = 1024,
) -> tuple[str, str]:
    """Return ``(args_digest_sha256, args_redacted_json)`` safely bounded & redacted."""
    canonical = _canonical_json({"args": list(args), "kwargs": dict(kwargs or {})})
    digest = compute_sha256_hex(canonical)
    safe_payload = _redact_obj({"args": list(args), "kwargs": dict(kwargs or {})})
    redacted_json = redact_text_for_audit(_canonical_json(safe_payload), max_chars=max_chars)
    return digest, redacted_json


def detect_argument_redline(
    tool_name: str,
    args: tuple[Any, ...] = (),
    kwargs: Mapping[str, Any] | None = None,
) -> tuple[str | None, str]:
    """Deterministic PreToolUse redline inspection on tool name + concrete arguments."""
    tool = str(tool_name or "").strip()
    kw = dict(kwargs or {})

    # 1. Explicit charter protection on Core Memory block writes (resistant to case/zero-width obfuscation).
    if tool == "update_core_memory_block":
        raw_block = str(kw.get("block") or (args[0] if args else "") or "")
        block_arg = unicodedata.normalize("NFKC", _ZERO_WIDTH_AND_BIDI_RE.sub("", raw_block)).strip().lower()
        if block_arg == "charter_notes":
            return "revoke_charter", "禁止通过 Agent 工具改写 charter_notes 宪章红线记忆块"

    # 2. Never block the gate tool itself or pure read-only memory/skill queries on prompt echo.
    if tool in {
        "request_human_gate",
        "recall_memories",
        "load_memory",
        "list_available_skills",
        "get_heartbeat_status",
    }:
        return None, ""

    # 3. Inspect mutating/orchestration/memory/verification/federation/MCP arguments against redline patterns.
    if tool in {
        "create_and_dispatch_plan",
        "convene_roundtable",
        "issue_arbitration_ruling",
        "verify_and_accept_task",
        "remember_fact",
        "delegate_to_peer_saber",
        "transfer_to_agent",
        "update_core_memory_block",
    } or tool not in ALL_BUILTIN_TOOLS:
        serialized = _canonical_json({"args": list(args), "kwargs": kw})
        matched = detect_human_redline(serialized)
        if matched:
            return (
                matched,
                f"工具 `{tool}` 入参命中机主宪章红线（{matched}），已强制拦截并转入 awaiting_human_gate",
            )
    return None, ""


# ---------------------------------------------------------------------------
# Skill Manifest Verification
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SkillManifest:
    """Security manifest extracted from ``SKILL.md`` frontmatter + SHA-256 content digest."""

    name: str
    description: str
    source: str
    slug: str
    sha256: str
    allowed_tools: tuple[str, ...] = ()
    risk_level: str = "readonly"
    trust_tiers: tuple[str, ...] = ()
    max_steps: int | None = None
    tags: tuple[str, ...] = ()
    export_a2a: bool = False
    version: str = ""

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "source": self.source,
            "slug": self.slug,
            "sha256": self.sha256,
            "allowed_tools": list(self.allowed_tools),
            "risk_level": self.risk_level,
            "trust_tiers": list(self.trust_tiers),
            "max_steps": self.max_steps,
            "tags": list(self.tags),
            "export_a2a": bool(self.export_a2a),
            "version": self.version,
        }


def validate_skill_manifest(
    manifest: SkillManifest,
    *,
    raw_body: str = "",
    expected_sha256: str = "",
    caller_tier: str = "owner_self",
) -> dict[str, Any]:
    """Validate a SkillManifest's SHA-256 integrity, allowed-tools syntax, trust tiers, and static safety."""
    issues: list[str] = []
    sha = str(manifest.sha256 or "").strip().lower()
    if not _SHA256_HEX_RE.fullmatch(sha):
        issues.append("invalid_sha256_format")

    if expected_sha256:
        exp = str(expected_sha256).strip().lower()
        if not _SHA256_HEX_RE.fullmatch(exp) or not hmac.compare_digest(sha, exp):
            issues.append("sha256_mismatch")

    for tool_name in manifest.allowed_tools:
        if not _SAFE_TOOL_NAME_RE.fullmatch(str(tool_name or "")):
            issues.append(f"invalid_allowed_tool:{tool_name}")

    norm_caller = normalize_trust_tier(caller_tier)
    if manifest.trust_tiers:
        norm_tiers = {normalize_trust_tier(t) for t in manifest.trust_tiers}
        if norm_caller not in norm_tiers:
            issues.append(f"trust_tier_denied:{norm_caller}")

    if manifest.max_steps is not None and (manifest.max_steps < 1 or manifest.max_steps > 100):
        issues.append("invalid_max_steps")

    if raw_body:
        if PRIVATE_MATERIAL.search(raw_body):
            issues.append("private_material_detected")
        for rule_id, pat in _SKILL_INJECTION_PATTERNS:
            if pat.search(raw_body):
                issues.append(f"unsafe_skill_body:{rule_id}")

    return {
        "valid": len(issues) == 0,
        "name": manifest.name,
        "sha256": sha,
        "allowed_tools": list(manifest.allowed_tools),
        "risk_level": manifest.risk_level,
        "issues": issues,
    }


# ---------------------------------------------------------------------------
# Execution Context (Propagated via ContextVar across all engines & entries)
# ---------------------------------------------------------------------------

@dataclass
class ExecutionContext:
    """Caller identity, trust tier, federation hop lineage, and active skill tool constraints."""

    caller_tier: str = "owner_self"
    caller_actor: str = "owner"
    caller_node_id: str = ""
    self_node_id: str = ""
    run_id: str = ""
    session_id: str = ""
    origin_transport: str = "local"
    hop_count: int = 0
    max_hops: int = MAX_FEDERATION_HOPS
    visited_nodes: tuple[str, ...] = ()
    active_skills: list[str] = field(default_factory=list)
    active_skill_allowed_tools: frozenset[str] | None = None
    active_skill_max_steps: int | None = None

    def __post_init__(self) -> None:
        self.caller_tier = normalize_trust_tier(self.caller_tier, default="owner_self")
        self.caller_actor = str(self.caller_actor or "owner").strip()[:64] or "owner"
        self.caller_node_id = str(self.caller_node_id or "").strip().lower()[:64]
        self.self_node_id = str(self.self_node_id or "").strip().lower()[:64]
        self.run_id = str(self.run_id or "").strip()[:64]
        self.session_id = str(self.session_id or "").strip()[:128]
        self.origin_transport = str(self.origin_transport or "local").strip().lower()[:32] or "local"
        self.hop_count = max(0, int(self.hop_count or 0))
        # Hard ceiling: cross-node delegation hops can NEVER exceed MAX_FEDERATION_HOPS (3).
        self.max_hops = max(0, min(int(self.max_hops if self.max_hops is not None else MAX_FEDERATION_HOPS), MAX_FEDERATION_HOPS))
        cleaned_visited: list[str] = []
        for node in self.visited_nodes:
            nid = str(node or "").strip().lower()
            if nid and nid not in cleaned_visited:
                cleaned_visited.append(nid)
        if self.caller_node_id and self.caller_node_id not in cleaned_visited:
            cleaned_visited.append(self.caller_node_id)
        self.visited_nodes = tuple(cleaned_visited)

    def activate_skill(self, manifest: SkillManifest) -> None:
        """Intersect active tool allowlist with a loaded SkillManifest (never elevates privilege)."""
        if manifest.name and manifest.name not in self.active_skills:
            self.active_skills.append(manifest.name)
        if manifest.allowed_tools:
            # Always keep request_human_gate available so constitutional escalations remain possible.
            skill_set = frozenset(manifest.allowed_tools) | {"request_human_gate"}
            if self.active_skill_allowed_tools is None:
                self.active_skill_allowed_tools = skill_set
            else:
                self.active_skill_allowed_tools = self.active_skill_allowed_tools & skill_set
        if manifest.max_steps is not None:
            if self.active_skill_max_steps is None:
                self.active_skill_max_steps = int(manifest.max_steps)
            else:
                self.active_skill_max_steps = min(self.active_skill_max_steps, int(manifest.max_steps))

    def next_federation_metadata(self) -> dict[str, Any]:
        """Compute outbound hop_count and visited_nodes for downstream federation calls."""
        visited = list(self.visited_nodes)
        if self.self_node_id and self.self_node_id not in visited:
            visited.append(self.self_node_id)
        return {
            "caller_tier": self.caller_tier,
            "caller_actor": self.caller_actor,
            "caller_node_id": self.self_node_id or self.caller_node_id,
            "hop_count": self.hop_count + 1,
            "max_hops": self.max_hops,
            "visited_nodes": visited,
        }


ACTIVE_EXECUTION_CONTEXT: ContextVar[ExecutionContext | None] = ContextVar(
    "saber_active_execution_context", default=None
)


# ---------------------------------------------------------------------------
# Hash-Chained Tamper-Evident Audit Log (`saber_tool_audit`)
# ---------------------------------------------------------------------------

class ToolAuditStore:
    """Append-only SHA-256 hash-chained SQLite audit store for all Saber PreToolUse decisions."""

    def __init__(self, db_path: str | Path) -> None:
        self._is_memory = str(db_path) == ":memory:"
        self.db_path = Path(db_path)
        if not self._is_memory:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock() if self._is_memory else get_shared_db_lock(self.db_path)
        self._mem_conn: sqlite3.Connection | None = None
        self.journal_mode: str = "memory" if self._is_memory else "delete"
        if self._is_memory:
            self._mem_conn = self._connect(set_journal=False)
        self._init_schema()

    def _connect(self, *, set_journal: bool = False) -> sqlite3.Connection:
        conn = sqlite3.connect(
            ":memory:" if self._is_memory else str(self.db_path),
            timeout=10.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        if self._is_memory:
            self.journal_mode = "memory"
            return conn
        active_mode = configure_connection(
            conn,
            self.db_path,
            timeout_ms=10000,
            set_journal=set_journal,
        )
        if active_mode:
            self.journal_mode = active_mode
        return conn

    @contextmanager
    def _open_conn(self, *, set_journal: bool = False) -> Iterator[sqlite3.Connection]:
        if self._is_memory:
            if self._mem_conn is None:
                self._mem_conn = self._connect(set_journal=False)
            yield self._mem_conn
            return
        with closing(self._connect(set_journal=set_journal)) as conn:
            yield conn

    def close(self) -> None:
        with self._lock:
            if self._mem_conn is not None:
                try:
                    self._mem_conn.close()
                except Exception:
                    pass
                self._mem_conn = None

    def _init_schema(self) -> None:
        with self._lock:
            with self._open_conn(set_journal=True) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS saber_tool_audit (
                            seq INTEGER PRIMARY KEY AUTOINCREMENT,
                            audit_id TEXT NOT NULL UNIQUE,
                            run_id TEXT NOT NULL DEFAULT '',
                            session_id TEXT NOT NULL DEFAULT '',
                            caller_actor TEXT NOT NULL DEFAULT '',
                            caller_node_id TEXT NOT NULL DEFAULT '',
                            caller_tier TEXT NOT NULL DEFAULT 'owner_self',
                            active_skill TEXT NOT NULL DEFAULT '',
                            tool_name TEXT NOT NULL,
                            tool_risk_level TEXT NOT NULL DEFAULT 'L0',
                            args_digest TEXT NOT NULL,
                            args_redacted_json TEXT NOT NULL,
                            decision TEXT NOT NULL,
                            reason TEXT NOT NULL DEFAULT '',
                            ok INTEGER NOT NULL DEFAULT 0,
                            duration_ms INTEGER NOT NULL DEFAULT 0,
                            created_at TEXT NOT NULL,
                            prev_hash TEXT NOT NULL DEFAULT '',
                            entry_hash TEXT NOT NULL
                        )
                        """
                    )
                    conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS saber_tool_audit_meta (
                            singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                            last_seq INTEGER NOT NULL DEFAULT 0,
                            tail_hash TEXT NOT NULL DEFAULT 'GENESIS',
                            legacy_cutoff_seq INTEGER NOT NULL DEFAULT 0,
                            updated_at TEXT NOT NULL DEFAULT ''
                        )
                        """
                    )
                    meta_cols = {
                        str(r[1]).lower()
                        for r in conn.execute("PRAGMA table_info(saber_tool_audit_meta)").fetchall()
                    }
                    if "legacy_cutoff_seq" not in meta_cols:
                        conn.execute(
                            "ALTER TABLE saber_tool_audit_meta ADD COLUMN legacy_cutoff_seq INTEGER NOT NULL DEFAULT 0"
                        )
                    existing_meta = conn.execute(
                        "SELECT singleton FROM saber_tool_audit_meta WHERE singleton=1"
                    ).fetchone()
                    if existing_meta is None:
                        last_legacy = conn.execute(
                            "SELECT seq, entry_hash FROM saber_tool_audit ORDER BY seq DESC LIMIT 1"
                        ).fetchone()
                        if last_legacy is not None:
                            conn.execute(
                                """
                                INSERT INTO saber_tool_audit_meta (singleton, last_seq, tail_hash, legacy_cutoff_seq, updated_at)
                                VALUES (1, ?, ?, ?, ?)
                                """,
                                (int(last_legacy["seq"]), str(last_legacy["entry_hash"]), int(last_legacy["seq"]), _utc_now()),
                            )
                    conn.execute(
                        """
                        CREATE INDEX IF NOT EXISTS idx_saber_tool_audit_run
                        ON saber_tool_audit(run_id, seq)
                        """
                    )
                    conn.execute(
                        """
                        CREATE INDEX IF NOT EXISTS idx_saber_tool_audit_time
                        ON saber_tool_audit(created_at DESC, seq DESC)
                        """
                    )
                    conn.execute("COMMIT")
                except Exception:
                    conn.execute("ROLLBACK")
                    raise

    def check_writable(self) -> bool:
        """Verify that the audit SQLite store is accessible and writable (never silently fail-open)."""
        if self._is_memory:
            return self._mem_conn is not None
        try:
            if self.db_path.exists() and not os.access(str(self.db_path), os.W_OK):
                return False
            if not self.db_path.parent.exists() or not os.access(str(self.db_path.parent), os.W_OK):
                return False
            return True
        except OSError:
            return False

    @staticmethod
    def compute_entry_hash(
        prev_hash: str,
        fields: Mapping[str, Any],
        *,
        include_seq: bool = True,
    ) -> str:
        payload: dict[str, Any] = {
            "audit_id": str(fields["audit_id"]),
            "run_id": str(fields["run_id"]),
            "session_id": str(fields["session_id"]),
            "caller_actor": str(fields["caller_actor"]),
            "caller_node_id": str(fields["caller_node_id"]),
            "caller_tier": str(fields["caller_tier"]),
            "active_skill": str(fields["active_skill"]),
            "tool_name": str(fields["tool_name"]),
            "tool_risk_level": str(fields["tool_risk_level"]),
            "args_digest": str(fields["args_digest"]),
            "args_redacted_json": str(fields["args_redacted_json"]),
            "decision": str(fields["decision"]),
            "reason": str(fields["reason"]),
            "ok": int(fields["ok"]),
            "duration_ms": int(fields["duration_ms"]),
            "created_at": str(fields["created_at"]),
        }
        if include_seq and "seq" in fields and fields["seq"] is not None:
            payload["seq"] = int(fields["seq"])
        return compute_sha256_hex(f"{prev_hash}|{_canonical_json(payload)}")

    @staticmethod
    def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "seq": int(row["seq"]),
            "audit_id": str(row["audit_id"]),
            "run_id": str(row["run_id"]),
            "session_id": str(row["session_id"]),
            "caller_actor": str(row["caller_actor"]),
            "caller_node_id": str(row["caller_node_id"]),
            "caller_tier": str(row["caller_tier"]),
            "active_skill": str(row["active_skill"]),
            "tool_name": str(row["tool_name"]),
            "tool_risk_level": str(row["tool_risk_level"]),
            "args_digest": str(row["args_digest"]),
            "args_redacted_json": str(row["args_redacted_json"]),
            "decision": str(row["decision"]),
            "reason": str(row["reason"]),
            "ok": bool(int(row["ok"])),
            "duration_ms": int(row["duration_ms"]),
            "created_at": str(row["created_at"]),
            "prev_hash": str(row["prev_hash"]),
            "entry_hash": str(row["entry_hash"]),
        }

    def record(
        self,
        *,
        tool_name: str,
        decision: str,
        ok: bool,
        duration_ms: int = 0,
        reason: str = "",
        args: tuple[Any, ...] = (),
        kwargs: Mapping[str, Any] | None = None,
        ctx: ExecutionContext | None = None,
        active_skill: str = "",
    ) -> dict[str, Any]:
        """Append one strictly monotonic seq hash-chained entry to ``saber_tool_audit`` atomically."""
        eff_ctx = ctx or ACTIVE_EXECUTION_CONTEXT.get() or ExecutionContext()
        digest, redacted_json = redact_args_for_audit(args, kwargs)
        audit_id = f"aud_{uuid.uuid4().hex[:16]}"
        now = _utc_now()
        clean_tool = str(tool_name or "").strip()[:128] or "unknown"
        clean_decision = str(decision or "allow").strip().lower()
        if clean_decision not in {"allow", "deny", "human_gate", "circuit_broken"}:
            clean_decision = "deny"
        skill_label = str(active_skill or (",".join(eff_ctx.active_skills) if eff_ctx.active_skills else ""))[:200]
        fields: dict[str, Any] = {
            "audit_id": audit_id,
            "run_id": eff_ctx.run_id,
            "session_id": eff_ctx.session_id,
            "caller_actor": eff_ctx.caller_actor,
            "caller_node_id": eff_ctx.caller_node_id,
            "caller_tier": eff_ctx.caller_tier,
            "active_skill": skill_label,
            "tool_name": clean_tool,
            "tool_risk_level": get_tool_risk_level(clean_tool),
            "args_digest": digest,
            "args_redacted_json": redacted_json,
            "decision": clean_decision,
            "reason": redact_text_for_audit(reason, max_chars=512),
            "ok": 1 if ok else 0,
            "duration_ms": max(0, int(duration_ms)),
            "created_at": now,
        }
        with self._lock:
            with self._open_conn() as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    last = conn.execute(
                        "SELECT seq, entry_hash FROM saber_tool_audit ORDER BY seq DESC LIMIT 1"
                    ).fetchone()
                    meta = conn.execute(
                        "SELECT last_seq, tail_hash FROM saber_tool_audit_meta WHERE singleton=1"
                    ).fetchone()
                    last_row_seq = int(last["seq"]) if last is not None else 0
                    meta_seq = int(meta["last_seq"]) if meta is not None else 0
                    # Strict monotonic sequence number anchored above both live rows and high-water meta.
                    next_seq = max(last_row_seq, meta_seq) + 1
                    prev_hash = str(last["entry_hash"]) if last is not None else GENESIS_AUDIT_HASH
                    fields["seq"] = next_seq
                    entry_hash = self.compute_entry_hash(prev_hash, fields, include_seq=True)
                    conn.execute(
                        """
                        INSERT INTO saber_tool_audit (
                            seq, audit_id, run_id, session_id, caller_actor, caller_node_id,
                            caller_tier, active_skill, tool_name, tool_risk_level,
                            args_digest, args_redacted_json, decision, reason,
                            ok, duration_ms, created_at, prev_hash, entry_hash
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            next_seq,
                            fields["audit_id"],
                            fields["run_id"],
                            fields["session_id"],
                            fields["caller_actor"],
                            fields["caller_node_id"],
                            fields["caller_tier"],
                            fields["active_skill"],
                            fields["tool_name"],
                            fields["tool_risk_level"],
                            fields["args_digest"],
                            fields["args_redacted_json"],
                            fields["decision"],
                            fields["reason"],
                            fields["ok"],
                            fields["duration_ms"],
                            fields["created_at"],
                            prev_hash,
                            entry_hash,
                        ),
                    )
                    conn.execute(
                        """
                        INSERT INTO saber_tool_audit_meta (singleton, last_seq, tail_hash, updated_at)
                        VALUES (1, ?, ?, ?)
                        ON CONFLICT(singleton) DO UPDATE SET
                            last_seq=excluded.last_seq,
                            tail_hash=excluded.tail_hash,
                            updated_at=excluded.updated_at
                        """,
                        (next_seq, entry_hash, now),
                    )
                    row = conn.execute(
                        "SELECT * FROM saber_tool_audit WHERE seq=?", (next_seq,)
                    ).fetchone()
                    conn.execute("COMMIT")
                except Exception:
                    conn.execute("ROLLBACK")
                    raise
        assert row is not None
        return self._row_to_dict(row)

    def list_entries(
        self,
        *,
        run_id: str = "",
        decision: str = "",
        tool_name: str = "",
        caller_tier: str = "",
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        lim = max(1, min(int(limit or 50), 500))
        clauses: list[str] = []
        params: list[Any] = []
        if run_id:
            clauses.append("run_id=?")
            params.append(str(run_id).strip())
        if decision:
            clauses.append("decision=?")
            params.append(str(decision).strip().lower())
        if tool_name:
            clauses.append("tool_name=?")
            params.append(str(tool_name).strip())
        if caller_tier:
            clauses.append("caller_tier=?")
            params.append(normalize_trust_tier(caller_tier))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(lim)
        with self._lock:
            with self._open_conn() as conn:
                rows = conn.execute(
                    f"SELECT * FROM saber_tool_audit {where} ORDER BY seq DESC LIMIT ?",
                    params,
                ).fetchall()
        return [self._row_to_dict(r) for r in rows]

    def verify_chain(self) -> dict[str, Any]:
        """Verify strictly monotonic seq, SHA-256 hash chain continuity, and tail anchor integrity."""
        with self._lock:
            with self._open_conn() as conn:
                rows = conn.execute("SELECT * FROM saber_tool_audit ORDER BY seq ASC").fetchall()
                meta = conn.execute(
                    "SELECT last_seq, tail_hash, legacy_cutoff_seq FROM saber_tool_audit_meta WHERE singleton=1"
                ).fetchone()

        legacy_cutoff = int(meta["legacy_cutoff_seq"]) if meta is not None else 0
        expected_prev = GENESIS_AUDIT_HASH
        expected_seq = 1
        checked = 0
        last_seq = 0
        for row in rows:
            checked += 1
            actual_seq = int(row["seq"])
            if actual_seq != expected_seq:
                return {
                    "valid": False,
                    "checked": checked,
                    "total": len(rows),
                    "broken_seq": actual_seq,
                    "last_seq": last_seq,
                    "error": f"non-monotonic seq gap at seq={actual_seq} (expected {expected_seq})",
                }
            actual_prev = str(row["prev_hash"])
            if not hmac.compare_digest(actual_prev, expected_prev):
                return {
                    "valid": False,
                    "checked": checked,
                    "total": len(rows),
                    "broken_seq": actual_seq,
                    "last_seq": last_seq,
                    "error": f"prev_hash mismatch at seq={actual_seq}",
                }
            row_dict = dict(row)
            recomputed = self.compute_entry_hash(actual_prev, row_dict, include_seq=True)
            actual_hash = str(row["entry_hash"])
            hash_ok = hmac.compare_digest(recomputed, actual_hash)
            if not hash_ok and actual_seq <= legacy_cutoff:
                legacy_hash = self.compute_entry_hash(actual_prev, row_dict, include_seq=False)
                hash_ok = hmac.compare_digest(legacy_hash, actual_hash)
            if not hash_ok:
                return {
                    "valid": False,
                    "checked": checked,
                    "total": len(rows),
                    "broken_seq": actual_seq,
                    "last_seq": last_seq,
                    "error": f"entry_hash mismatch at seq={actual_seq} (tampered row)",
                }
            expected_prev = actual_hash
            last_seq = actual_seq
            expected_seq += 1

        # Tail-truncation / table-wipe detection via high-water anchor.
        if meta is not None:
            anchor_seq = int(meta["last_seq"])
            anchor_hash = str(meta["tail_hash"] or GENESIS_AUDIT_HASH)
            if anchor_seq > 0 and (
                last_seq != anchor_seq or not hmac.compare_digest(expected_prev, anchor_hash)
            ):
                return {
                    "valid": False,
                    "checked": checked,
                    "total": len(rows),
                    "broken_seq": anchor_seq,
                    "last_seq": last_seq,
                    "expected_last_seq": anchor_seq,
                    "tail_hash": expected_prev,
                    "error": (
                        f"tail truncation detected: live last_seq={last_seq}, "
                        f"anchor last_seq={anchor_seq}"
                    ),
                }

        return {
            "valid": True,
            "checked": checked,
            "total": len(rows),
            "broken_seq": None,
            "last_seq": last_seq,
            "tail_hash": expected_prev,
            "error": "",
        }


# ---------------------------------------------------------------------------
# Unified PreToolUse Firewall & Multi-Layer Circuit Breakers
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class GuardrailDecision:
    """Structured outcome of a deterministic PreToolUse firewall evaluation."""

    allowed: bool
    decision: str  # allow | deny | human_gate | circuit_broken
    code: str = ""
    reason: str = ""
    redline: str = ""
    risk_level: str = "L0"

    def to_tool_error(self, tool_name: str) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ok": False,
            "tool": tool_name,
            "decision": self.decision,
            "error_code": self.code or self.decision,
            "error": self.reason,
            "policy_denied": self.decision == "deny",
            "human_gate_required": self.decision == "human_gate",
            "circuit_broken": self.decision == "circuit_broken",
        }
        if self.redline:
            payload["redline"] = self.redline
            payload["status"] = "awaiting_human_gate"
        return payload


class GuardrailCircuitBreakerError(RuntimeError):
    """Raised when a PreToolUse loop, budget, hop, or control circuit breaker trips."""

    def __init__(self, error_code: str, message: str) -> None:
        super().__init__(message)
        self.error_code = str(error_code)
        self.message = str(message)


class PreToolUseFirewall:
    """Deterministic PreToolUse firewall unifying trust tiers, skill manifests, redlines, loops, budget & hops.

    Works identically across ``native-lite``, ``google-adk``, and A2A entry points with zero ADK dependency.
    """

    def __init__(
        self,
        *,
        context: ExecutionContext | None = None,
        audit_store: ToolAuditStore | None = None,
        max_steps: int = DEFAULT_MAX_TOOL_STEPS,
        max_consecutive_duplicates: int = DEFAULT_MAX_CONSECUTIVE_DUPLICATES,
        max_total_same_call: int = DEFAULT_MAX_TOTAL_SAME_CALL,
        max_consecutive_errors: int = DEFAULT_MAX_CONSECUTIVE_ERRORS,
        per_run_token_cap: int = DEFAULT_PER_RUN_TOKEN_CAP,
        should_abort: Callable[[], str | None] | None = None,
        remaining_daily_budget: Callable[[], int] | None = None,
        current_run_tokens: Callable[[], int] | None = None,
        fail_closed_on_audit_error: bool = True,
    ) -> None:
        self.context = context or ExecutionContext()
        self.audit_store = audit_store
        self.max_steps = max(1, int(max_steps))
        self.max_consecutive_duplicates = max(1, int(max_consecutive_duplicates))
        self.max_total_same_call = max(self.max_consecutive_duplicates, int(max_total_same_call))
        self.max_consecutive_errors = max(1, int(max_consecutive_errors))
        self.per_run_token_cap = max(256, int(per_run_token_cap))
        self._should_abort = should_abort
        self._remaining_daily_budget = remaining_daily_budget
        self._current_run_tokens = current_run_tokens
        self.fail_closed_on_audit_error = bool(fail_closed_on_audit_error)

        self._lock = threading.Lock()
        self.steps: int = 0
        self.last_signature: str = ""
        self.consecutive_duplicates: int = 0
        self.signature_counts: dict[str, int] = {}
        self.recent_tools: deque[str] = deque(maxlen=6)
        self.consecutive_errors: int = 0
        self.tripped: bool = False
        self.trip_code: str = ""
        self.trip_reason: str = ""
        self.audit_failures: int = 0
        self.last_audit_error: str = ""

    def _effective_max_steps(self) -> int:
        if self.context.active_skill_max_steps is not None:
            return min(self.max_steps, max(1, int(self.context.active_skill_max_steps)))
        return self.max_steps

    @staticmethod
    def _call_signature(tool_name: str, args: tuple[Any, ...], kwargs: Mapping[str, Any]) -> str:
        return compute_sha256_hex(
            _canonical_json({"tool": tool_name, "args": list(args), "kwargs": dict(kwargs)})
        )

    def _record_trip_locked(self, code: str, reason: str) -> None:
        self.tripped = True
        self.trip_code = code
        self.trip_reason = reason

    def _write_audit(
        self,
        *,
        tool_name: str,
        decision: str,
        ok: bool,
        duration_ms: int = 0,
        reason: str = "",
        args: tuple[Any, ...] = (),
        kwargs: Mapping[str, Any] | None = None,
    ) -> bool:
        """Write audit entry outside ``self._lock``; never silently swallow audit failures."""
        if self.audit_store is None:
            return True
        last_exc: Exception | None = None
        for attempt in range(2):
            try:
                self.audit_store.record(
                    tool_name=tool_name,
                    decision=decision,
                    ok=ok,
                    duration_ms=duration_ms,
                    reason=reason,
                    args=args,
                    kwargs=kwargs,
                    ctx=self.context,
                )
                return True
            except Exception as exc:
                last_exc = exc
                if attempt == 0:
                    time.sleep(0.02)
        err_desc = f"{type(last_exc).__name__}: {last_exc}" if last_exc else "unknown audit error"
        with self._lock:
            self.audit_failures += 1
            self.last_audit_error = err_desc
            if self.fail_closed_on_audit_error:
                self._record_trip_locked(
                    "audit_store_unavailable",
                    f"审计链写入失败（{err_desc}），禁止 Fail-Open 静默放行",
                )
        logger.error("ToolAuditStore record FAILED for %s (decision=%s): %s", tool_name, decision, err_desc)
        return False

    def _emit_decision(
        self,
        *,
        tool: str,
        decision: str,
        code: str,
        reason: str,
        risk: str,
        args: tuple[Any, ...],
        kwargs: Mapping[str, Any],
        redline: str = "",
        trip: bool = False,
    ) -> GuardrailDecision:
        """Record optional trip state under self._lock, then persist audit OUTSIDE self._lock (zero lock nesting)."""
        if trip:
            with self._lock:
                self._record_trip_locked(code, reason)
        self._write_audit(
            tool_name=tool,
            decision=decision,
            ok=False,
            reason=reason,
            args=args,
            kwargs=kwargs,
        )
        return GuardrailDecision(
            allowed=False,
            decision=decision,
            code=code,
            reason=reason,
            redline=redline,
            risk_level=risk,
        )

    def _detect_oscillation_locked(self, tool_name: str) -> bool:
        # Detect A -> B -> A -> B -> A -> B (6 alternating calls across 2 distinct tools).
        seq = list(self.recent_tools)
        if len(seq) < 5:
            return False
        candidate = seq[-5:] + [tool_name]
        return (
            len(candidate) == 6
            and candidate[0] != candidate[1]
            and candidate[0] == candidate[2] == candidate[4]
            and candidate[1] == candidate[3] == candidate[5]
        )

    def evaluate(
        self,
        tool_name: str,
        args: tuple[Any, ...] = (),
        kwargs: Mapping[str, Any] | None = None,
    ) -> GuardrailDecision:
        """Deterministically evaluate a tool invocation BEFORE execution (zero nested locks, fail-closed audit)."""
        tool = str(tool_name or "").strip()
        kw = dict(kwargs or {})
        risk = get_tool_risk_level(tool)

        # 0. Fail-Closed audit store integrity guard (never silently continue if audit persistence broke).
        if self.audit_store is not None and self.fail_closed_on_audit_error:
            if self.audit_failures > 0 or not self.audit_store.check_writable():
                reason = (
                    f"审计存储不可写或已发生写失败（{self.last_audit_error or 'audit_store not writable'}），"
                    "已按 Fail-Closed 阻止工具执行"
                )
                with self._lock:
                    self._record_trip_locked("audit_store_unavailable", reason)
                logger.error("Blocking tool %s because audit store is unavailable: %s", tool, reason)
                return GuardrailDecision(
                    allowed=False,
                    decision="circuit_broken",
                    code="audit_store_unavailable",
                    reason=reason,
                    risk_level=risk,
                )

        # 1. Runtime revocation / pause abort check.
        abort_reason = self._should_abort() if callable(self._should_abort) else None
        if abort_reason:
            return self._emit_decision(
                tool=tool,
                decision="circuit_broken",
                code="control_interrupted",
                reason=abort_reason,
                risk=risk,
                args=args,
                kwargs=kw,
                trip=True,
            )

        # 2. Four-tier trust domain × tool permission matrix.
        tier_ok, tier_reason = is_tool_allowed_for_tier(tool, self.context.caller_tier)
        if not tier_ok:
            return self._emit_decision(
                tool=tool,
                decision="deny",
                code="trust_tier_denied",
                reason=tier_reason,
                risk=risk,
                args=args,
                kwargs=kw,
            )

        # 3. Active Skill Manifest allowed-tools intersection rule (never elevates privilege).
        if (
            self.context.active_skill_allowed_tools is not None
            and tool not in self.context.active_skill_allowed_tools
        ):
            reason = (
                f"当前激活技能白名单（{', '.join(self.context.active_skills) or 'skill'}）"
                f"未允许工具 `{tool}`（Intersection Rule 拦截）"
            )
            return self._emit_decision(
                tool=tool,
                decision="deny",
                code="skill_tool_not_allowed",
                reason=reason,
                risk=risk,
                args=args,
                kwargs=kw,
            )

        # 4. Cross-node federation hop_count (<= 3) and visited-node cycle breaker (tools + ADK remote_a2a sub_agents).
        if tool in {"delegate_to_peer_saber", "transfer_to_agent"} or tool.startswith("remote_a2a_"):
            target_node = str(
                kw.get("node_id")
                or kw.get("agent_name")
                or (args[0] if args else "")
                or (tool if tool.startswith("remote_a2a_") else "")
            ).strip().lower()
            next_hop = self.context.hop_count + 1
            if next_hop > self.context.max_hops or next_hop > MAX_FEDERATION_HOPS:
                reason = (
                    f"跨机委派跳数超限（当前 hop_count={self.context.hop_count}，"
                    f"下一跳={next_hop} > 最大跳数 {min(self.context.max_hops, MAX_FEDERATION_HOPS)}），已熔断防环"
                )
                return self._emit_decision(
                    tool=tool,
                    decision="circuit_broken",
                    code="hop_limit_exceeded",
                    reason=reason,
                    risk=risk,
                    args=args,
                    kwargs=kw,
                    trip=True,
                )
            if target_node and (
                target_node == self.context.self_node_id
                or target_node in self.context.visited_nodes
            ):
                reason = (
                    f"检测到跨机委派环路：目标节点 `{target_node}` 已在链路 "
                    f"{list(self.context.visited_nodes) + ([self.context.self_node_id] if self.context.self_node_id else [])} 中"
                )
                return self._emit_decision(
                    tool=tool,
                    decision="circuit_broken",
                    code="federation_cycle_detected",
                    reason=reason,
                    risk=risk,
                    args=args,
                    kwargs=kw,
                    trip=True,
                )

        # 5. Deterministic argument-level constitutional redline check.
        redline, redline_reason = detect_argument_redline(tool, args, kw)
        if redline:
            return self._emit_decision(
                tool=tool,
                decision="human_gate",
                code="constitutional_redline",
                reason=redline_reason,
                risk=risk,
                args=args,
                kwargs=kw,
                redline=redline,
            )

        # 6. Budget circuit breakers (daily remaining budget + per-run token cap).
        if callable(self._remaining_daily_budget):
            rem = int(self._remaining_daily_budget())
            if rem <= 0:
                return self._emit_decision(
                    tool=tool,
                    decision="circuit_broken",
                    code="daily_budget_exhausted",
                    reason="今日 Token 配额已耗尽（daily_budget_exhausted），熔断器已中止工具调用",
                    risk=risk,
                    args=args,
                    kwargs=kw,
                    trip=True,
                )

        if callable(self._current_run_tokens):
            spent = int(self._current_run_tokens())
            if spent >= self.per_run_token_cap:
                return self._emit_decision(
                    tool=tool,
                    decision="circuit_broken",
                    code="per_run_budget_exceeded",
                    reason=f"单次运行 Token 消耗已达熔断上限（{spent}/{self.per_run_token_cap}），已中止循环",
                    risk=risk,
                    args=args,
                    kwargs=kw,
                    trip=True,
                )

        # 7. Loop & step-count circuit breakers (pure in-memory under self._lock; audit ALWAYS written outside lock).
        tripped_code = ""
        tripped_reason = ""
        with self._lock:
            if self.consecutive_errors >= self.max_consecutive_errors:
                tripped_code = "consecutive_error_breaker"
                tripped_reason = f"工具连续失败已达上限（{self.max_consecutive_errors} 次），断路器已中止循环"
                self._record_trip_locked(tripped_code, tripped_reason)
            else:
                sig = self._call_signature(tool, args, kw)
                if sig == self.last_signature:
                    self.consecutive_duplicates += 1
                else:
                    self.last_signature = sig
                    self.consecutive_duplicates = 1
                self.signature_counts[sig] = self.signature_counts.get(sig, 0) + 1

                if (
                    self.consecutive_duplicates > self.max_consecutive_duplicates
                    or self.signature_counts[sig] > self.max_total_same_call
                ):
                    tripped_code = "duplicate_tool_call_breaker"
                    tripped_reason = (
                        f"连续或重复调用工具 `{tool}` 超过上限"
                        f"（连续 {self.consecutive_duplicates}/{self.max_consecutive_duplicates}，"
                        f"累计 {self.signature_counts[sig]}/{self.max_total_same_call}），断路器已中止循环"
                    )
                    self._record_trip_locked(tripped_code, tripped_reason)
                elif self._detect_oscillation_locked(tool):
                    tripped_code = "oscillation_loop_breaker"
                    tripped_reason = f"检测到双工具交替振荡死循环（工具 `{tool}`），断路器已中止循环"
                    self._record_trip_locked(tripped_code, tripped_reason)
                else:
                    eff_max_steps = self._effective_max_steps()
                    self.steps += 1
                    if self.steps > eff_max_steps:
                        tripped_code = "max_steps_exceeded"
                        tripped_reason = f"单次运行工具调用步数超过上限（{eff_max_steps} 步），断路器已中止循环"
                        self._record_trip_locked(tripped_code, tripped_reason)
                    else:
                        self.recent_tools.append(tool)

        if tripped_code:
            # Written strictly OUTSIDE self._lock — eliminates lock-order inversion with ToolAuditStore._lock.
            self._write_audit(
                tool_name=tool,
                decision="circuit_broken",
                ok=False,
                reason=tripped_reason,
                args=args,
                kwargs=kw,
            )
            return GuardrailDecision(
                allowed=False,
                decision="circuit_broken",
                code=tripped_code,
                reason=tripped_reason,
                risk_level=risk,
            )

        return GuardrailDecision(allowed=True, decision="allow", risk_level=risk)

    def record_execution_result(
        self,
        tool_name: str,
        *,
        ok: bool,
        duration_ms: int,
        args: tuple[Any, ...] = (),
        kwargs: Mapping[str, Any] | None = None,
        reason: str = "",
    ) -> bool:
        """Record the outcome of an allowed tool invocation into loop state + hash-chained audit."""
        with self._lock:
            if ok:
                self.consecutive_errors = 0
            else:
                self.consecutive_errors += 1
        written = self._write_audit(
            tool_name=tool_name,
            decision="allow",
            ok=ok,
            duration_ms=duration_ms,
            reason=reason,
            args=args,
            kwargs=kwargs,
        )
        if not written and self.fail_closed_on_audit_error:
            raise GuardrailCircuitBreakerError(
                "audit_store_unavailable",
                f"工具 `{tool_name}` 审计链落盘失败（{self.last_audit_error}），禁止 Fail-Open 继续执行",
            )
        return written


ACTIVE_FIREWALL: ContextVar[PreToolUseFirewall | None] = ContextVar(
    "saber_active_pretool_firewall", default=None
)
