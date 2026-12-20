"""Lean Native-Lite Saber runtime with deterministic 3-tier 0-token router & persistent work ledger.

Zero ``google.adk`` / ``google.genai`` imports. Retains ``HAS_GOOGLE_ADK = False`` and
``default_runtime_mode() -> "native-lite"`` exports for backward compatibility.
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
import inspect
import logging
import threading
import time
from typing import Any
import uuid

from .config import SaberConfig
from .core_memory import ContextWindowManager, CoreMemoryStore, MEMORY_TIERS, estimate_bilingual_tokens
from .guardrails import (
    ACTIVE_EXECUTION_CONTEXT,
    ACTIVE_FIREWALL,
    ExecutionContext,
    GuardrailCircuitBreakerError,
    PreToolUseFirewall,
    ToolAuditStore,
    normalize_trust_tier,
)
from .heartbeat import SaberHeartbeatEngine
from .ledger import SaberWorkLedger
from .model_adapter import (
    AvalonGatewayLlm,
    DeterministicCoordinatorLlm,
    NativeCoordinatorEngine,
)
from .router import (
    SaberDispatchRouter,
    TIER1_MAX_LLM_CALLS,
    TIER1_MAX_PROMPT_TOKENS,
    TierDecision,
    detect_governance_redline,
    trim_tier1_prompt,
)
from .runtime_protocol import (
    A2A_TASK_STATES,
    SABER_VERSION,
    EngineCapabilities,
    SaberRuntimeBackend,
    build_structured_a2a_artifacts,
    map_a2a_state_to_run_status,
    map_run_status_to_a2a_state,
    sign_agent_card_dict,
    verify_agent_card_signature,
)
from .skills_loader import SkillsRegistry, sanitize_prompt_xml
from .storage import (
    AvalonSqliteMemoryService,
    AvalonSqliteSessionService,
    CoordinationRunStore,
    Event as StorageEvent,
    types as storage_types,
)
from .tools import (
    ACTIVE_COLLECTOR,
    RelayClient,
    RunActionCollector,
    ToolCircuitBreakerError,
    build_saber_tools,
    wrap_tool_async,
    wrap_tool_sync,
)

logger = logging.getLogger("saber_agent.agent")

HAS_GOOGLE_ADK: bool = False


def default_runtime_mode() -> str:
    return "native-lite"


SABER_INSTRUCTION = """你是 Saber（阿瓦隆个人统筹官，native-lite 轻量协同内核）。
你的职责与边界：
- 优先采用确定性零消耗规则完成交接落盘、信封派发、拉人提醒、状态/账本查询与超时巡检；仅在歧义任务拆分、讨论冲突调解、异常/争议交付初审、周期复盘 4 类节点调用轻量模型。
- 严守机主宪章红线：凡涉及主干合入（master_merge）、破坏性写入（destructive_write）、吊销/修改宪章（revoke_charter）、绕过预算（budget_cap）、权限放宽（permission_escalation）或公网暴露（public_exposure），绝不自动执行，必须挂起 awaiting_human_gate 等待机主拍板。
- 仅在确实必要时调用提供的受限工具子集（最多 2 轮推理），禁止强制多步记忆召回或每轮自动写记忆灌水，直接用简明清晰的中文向机主汇报结论。
"""


def _extract_raw_session_messages(events: Any) -> list[dict[str, str]]:
    raw_messages: list[dict[str, str]] = []
    if not events:
        return raw_messages
    for ev in events:
        content = getattr(ev, "content", None)
        parts = getattr(content, "parts", None) if content is not None else None
        if not parts:
            continue
        texts = [
            str(getattr(part, "text", "")).strip()
            for part in parts
            if getattr(part, "text", None) and not getattr(part, "thought", False)
        ]
        joined = "\n".join(t for t in texts if t).strip()
        if not joined:
            continue
        author = str(getattr(ev, "author", "") or "").strip().lower()
        role_attr = str(getattr(content, "role", "") or "").strip().lower()
        role = "user" if (author == "user" or role_attr == "user") else "assistant"
        raw_messages.append({"role": role, "content": joined})
    return raw_messages


def extract_compacted_history_messages(
    events: Any,
    *,
    max_turns: int = 10,
    max_history_tokens: int = 6000,
    max_total_chars: int = 12_000,
    system_instruction: str = "",
    current_prompt: str = "",
) -> tuple[list[dict[str, str]], dict[str, Any]]:
    """Extract and importance-compact session history within token & character budgets."""
    raw = _extract_raw_session_messages(events)
    mgr = ContextWindowManager(
        max_turns=max_turns,
        max_history_tokens=max_history_tokens,
        max_total_chars=max_total_chars,
    )
    return mgr.compact_messages(
        raw,
        system_tokens=estimate_bilingual_tokens(system_instruction),
        prompt_tokens=estimate_bilingual_tokens(current_prompt),
    )


def extract_session_history_messages(
    events: Any,
    *,
    max_turns: int = 10,
    max_total_chars: int = 12_000,
    max_history_tokens: int = 6000,
) -> list[dict[str, str]]:
    """Extract recent bounded user/assistant history."""
    msgs, _ = extract_compacted_history_messages(
        events,
        max_turns=max_turns,
        max_history_tokens=max_history_tokens,
        max_total_chars=max_total_chars,
    )
    return msgs


def build_saber_instruction(
    config: SaberConfig,
    *,
    core_memory: CoreMemoryStore | None = None,
    skills_registry: SkillsRegistry | None = None,
    session_id: str = "",
    inject_skills_xml: bool = False,
) -> str:
    """Build compact Saber system instruction (skills XML injection disabled by default)."""
    del skills_registry, inject_skills_xml
    profile = config.form_profile
    safe_name = sanitize_prompt_xml(profile["name"], single_line=True)
    safe_en = sanitize_prompt_xml(profile["en"], single_line=True)
    safe_role = sanitize_prompt_xml(profile["role"], single_line=True)
    safe_persona = sanitize_prompt_xml(profile["persona"], single_line=False)
    safe_node_name = sanitize_prompt_xml(config.node_name, single_line=True)
    node_desc = f"节点标识：{config.node_id}（{safe_node_name}）"
    parts = [
        SABER_INSTRUCTION.rstrip(),
        f"当前形态定位：{safe_name}（{safe_en} · {safe_role}）。",
        safe_persona,
        f"{node_desc}。",
    ]
    if core_memory is not None:
        core_block = core_memory.render_prompt_block()
        if core_block:
            parts.append(core_block)
        if session_id and hasattr(core_memory, "render_working_memory_block"):
            wm_block = core_memory.render_working_memory_block(session_id=session_id)
            if wm_block:
                parts.append(wm_block)
    return "\n".join(parts) + "\n"


class SaberControlError(RuntimeError):
    """Raised when Saber is paused, revoked, or over daily token budget."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = int(status)
        self.message = str(message)


def build_mcp_toolset(config: SaberConfig) -> Any:
    """Backward-compatible stub: ADK McpToolset removed in lean native-lite runtime."""
    del config
    return None


def build_remote_a2a_agents(
    config: SaberConfig,
    *,
    before_agent_callback: Callable[..., Any] | None = None,
) -> list[Any]:
    """Backward-compatible stub: ADK RemoteA2aAgent removed in lean native-lite runtime."""
    del config, before_agent_callback
    return []


def _collect_live_skill_entries(
    skills_registry: SkillsRegistry | None,
) -> tuple[list[dict[str, Any]], list[str]]:
    if skills_registry is None:
        return [], []
    try:
        discovered = skills_registry.list_skills()
    except Exception:
        return [], []
    extra_skills: list[dict[str, Any]] = []
    all_tags: list[str] = []
    for item in discovered[:32]:
        sname = str(item.get("name") or "").strip()
        if not sname:
            continue
        item_tags = [str(t).strip() for t in (item.get("tags") or []) if str(t).strip()]
        merged_tags = list(dict.fromkeys(["skill-md", str(item.get("source") or "repo"), sname, *item_tags]))
        for t in merged_tags:
            if t not in all_tags:
                all_tags.append(t)
        extra_skills.append(
            {
                "id": f"skill_{item.get('slug') or sname}",
                "name": sname,
                "description": str(item.get("description") or f"Local skill {sname}"),
                "tags": merged_tags,
                "sha256": str(item.get("sha256") or ""),
                "allowed_tools": list(item.get("allowed_tools") or []),
            }
        )
    return extra_skills, all_tags


def _build_native_a2a_card_dict(
    config: SaberConfig,
    *,
    skills_registry: SkillsRegistry | None = None,
    supported_tools: Sequence[str] | None = None,
    runtime_mode: str = "native-lite",
) -> dict[str, Any]:
    """Build a standard A2A v1.0 AgentCard dictionary in pure stdlib native-lite mode."""
    profile = config.form_profile
    node_tag = f" [form={config.form_id}, node={config.node_id}]"
    builtin_skills: list[dict[str, Any]] = [
        {
            "id": f"form_{config.form_id}",
            "name": profile["skill_name"],
            "description": profile["skill_desc"],
            "tags": ["avalon", "saber", config.form_id, "personal-agent", config.node_id],
            "examples": [f"以「{profile['name']}」形态执行跨节点协同任务"],
        },
        {
            "id": "coordinate_and_dispatch",
            "name": "Cross-Agent Coordination & Dispatch",
            "description": "Route structured handoffs at 0-token via Vault + DispatchEnvelope and split ambiguous tasks via bounded Tier-1 reasoning.",
            "tags": ["avalon", "coordination", "dispatch", "tier0-vault"],
            "examples": ["跨 Agent 交接落盘并派发 DispatchEnvelope"],
        },
        {
            "id": "facilitate_roundtable_and_arbitrate",
            "name": "Roundtable Facilitation & Arbitration",
            "description": "Convene multi-agent roundtables as Facilitator and issue formal arbitration rulings without bypassing human conclusion gates.",
            "tags": ["avalon", "roundtable", "arbitration", "facilitator"],
            "examples": ["召集 backend 和 expert 召开圆桌评审 API 方案"],
        },
        {
            "id": "third_party_verification",
            "name": "Evidence-Backed Delivery Verification",
            "description": "Track deliveries as pending_review in the work ledger and accept only with explicit machine evidence or human confirmation.",
            "tags": ["avalon", "verification", "ledger"],
            "examples": ["核验并签收带机器证据的任务交付结果"],
        },
        {
            "id": "personal_memory_and_redline_guard",
            "name": "Work Ledger & Constitutional Redline Guard",
            "description": "Maintain persistent work ledger and enforce human redlines (master_merge, destructive_write, revoke_charter, budget_cap, permission_escalation, public_exposure).",
            "tags": ["avalon", "ledger", "governance", "redline"],
            "examples": ["触及红线时零消耗挂起等待机主拍板"],
        },
    ]
    live_skills, live_skill_tags = _collect_live_skill_entries(skills_registry)
    all_skills = [*builtin_skills, *live_skills]
    skill_tags = list(
        dict.fromkeys([*[t for sk in builtin_skills for t in sk.get("tags", [])], *live_skill_tags])
    )
    eff_tools = list(supported_tools) if supported_tools is not None else []
    eff_mode = str(runtime_mode or "native-lite")
    return {
        "name": config.actor,
        "description": (
            f"Saber ({profile['name']} · {profile['en']}){node_tag} — Avalon v{SABER_VERSION} "
            f"Personal Coordinating Agent Sidecar ({eff_mode}). {profile['skill_desc']}"
        ),
        "version": SABER_VERSION,
        "url": config.rpc_url,
        "engine_mode": eff_mode,
        "supportedInterfaces": [
            {
                "url": config.rpc_url,
                "protocolBinding": "JSONRPC",
                "protocolVersion": "1.0",
            }
        ],
        "capabilities": {
            "streaming": False,
            "stateTransitionHistory": True,
            "tools": True,
            "guardrails": True,
            "compaction": True,
            "three_tier_router": True,
            "work_ledger": True,
        },
        "defaultInputModes": ["text/plain"],
        "defaultOutputModes": ["text/plain", "application/json"],
        "supportsAuthenticatedExtendedCard": False,
        "securitySchemes": {
            "bearerAuth": {
                "type": "http",
                "scheme": "bearer",
            }
        },
        "security": [{"bearerAuth": []}] if config.a2a_auth_required else [],
        "skills": all_skills,
        "skill_tags": skill_tags,
        "supported_tools": eff_tools,
        "avalon": {
            "schema_version": "avalon-card-v2",
            "form_id": config.form_id,
            "form_name": profile["name"],
            "role_title": profile["role"],
            "visual_preset": profile.get("visual_preset", "knight"),
            "node_id": config.node_id,
            "node_name": config.node_name,
            "runtime_mode": eff_mode,
            "engine_mode": eff_mode,
            "skill_tags": skill_tags,
            "supported_tools": eff_tools,
            "guardrails_enabled": True,
            "memory_tiers": list(MEMORY_TIERS),
            "a2a_task_states": list(A2A_TASK_STATES),
        },
    }


def build_a2a_agent_card(
    config: SaberConfig,
    *,
    force_native_lite: bool = True,
    skills_registry: SkillsRegistry | None = None,
    supported_tools: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Build a standard A2A v1.0 AgentCard dictionary (always native-lite)."""
    del force_native_lite
    return _build_native_a2a_card_dict(
        config,
        skills_registry=skills_registry,
        supported_tools=supported_tools,
        runtime_mode="native-lite",
    )


def agent_card_to_dict(
    card: Any,
    *,
    config: SaberConfig | None = None,
    skills_registry: SkillsRegistry | None = None,
    supported_tools: Sequence[str] | None = None,
    runtime_mode: str | None = None,
    sign: bool = True,
    create_key: bool = False,
) -> dict[str, Any]:
    """Serialize an A2A AgentCard dict enriched with live skills, tools & optional Ed25519 signature."""
    data = dict(card) if isinstance(card, Mapping) else {}
    eff_mode = str(runtime_mode or "native-lite")

    if config is not None:
        if "url" not in data:
            data["url"] = config.rpc_url
        data["version"] = SABER_VERSION
        data["engine_mode"] = eff_mode

        live_skills, live_skill_tags = _collect_live_skill_entries(skills_registry)
        existing_skills = list(data.get("skills") or [])
        existing_ids = {str(s.get("id") or "") for s in existing_skills if isinstance(s, dict)}
        for lsk in live_skills:
            if lsk["id"] not in existing_ids:
                existing_skills.append(lsk)
                existing_ids.add(lsk["id"])
        data["skills"] = existing_skills

        all_tags = list(
            dict.fromkeys(
                [
                    *[
                        str(t)
                        for s in existing_skills
                        if isinstance(s, dict)
                        for t in (s.get("tags") or [])
                        if str(t).strip()
                    ],
                    *live_skill_tags,
                ]
            )
        )
        eff_tools = list(supported_tools) if supported_tools is not None else list(data.get("supported_tools") or [])
        data["skill_tags"] = all_tags
        data["supported_tools"] = eff_tools
        data.setdefault("securitySchemes", {"bearerAuth": {"type": "http", "scheme": "bearer"}})
        data.setdefault("security", [{"bearerAuth": []}] if config.a2a_auth_required else [])

        avalon_meta = dict(data.get("avalon") or {}) if isinstance(data.get("avalon"), dict) else {}
        avalon_meta.update(
            {
                "schema_version": "avalon-card-v2",
                "form_id": config.form_id,
                "form_name": config.form_profile["name"],
                "role_title": config.form_profile["role"],
                "visual_preset": config.form_profile.get("visual_preset", "knight"),
                "node_id": config.node_id,
                "node_name": config.node_name,
                "runtime_mode": eff_mode,
                "engine_mode": eff_mode,
                "skill_tags": all_tags,
                "supported_tools": eff_tools,
                "guardrails_enabled": True,
                "memory_tiers": list(MEMORY_TIERS),
                "a2a_task_states": list(A2A_TASK_STATES),
            }
        )
        data["avalon"] = avalon_meta

        if sign:
            data = sign_agent_card_dict(data, state_dir=config.state_dir, create_key=create_key)
    return data


def build_a2a_app(
    agent: Any,
    config: SaberConfig,
    *,
    runner: Any = None,
    agent_card: Any = None,
    lifespan: Any = None,
):
    """Backward-compatible stub: Google ADK Starlette A2A wrapper removed in lean native-lite runtime."""
    del agent, config, runner, agent_card, lifespan
    raise RuntimeError("google-adk runtime has been removed; use SaberDaemonServer native-lite mode instead.")


class SaberRuntime:
    """Lean zero-ADK Native-Lite Saber runtime with 3-tier 0-token routing & persistent work ledger."""

    def __init__(
        self,
        config: SaberConfig,
        *,
        llm: Any = None,
        relay_client: RelayClient | None = None,
        force_native_lite: bool = True,
    ) -> None:
        del force_native_lite
        self.config = config
        self._use_adk: bool = False
        self.runtime_mode: str = "native-lite"
        assert config.db_path is not None
        profile = config.form_profile
        node_identity_default = (
            f"节点标识：{config.node_id}（{config.node_name}），"
            f"形态：{profile['name']}（{profile['en']} · {profile['role']}）。"
        )
        self.session_service = AvalonSqliteSessionService(config.db_path)
        # Hot-path free-text memory_sync_bridge disabled (`enable_sync_emit=False`);
        # historical `saber_memories` table stays intact and readable.
        self.core_memory = CoreMemoryStore(
            config.db_path,
            default_app_name=config.app_name,
            default_user_id="owner",
            default_blocks={"node_identity": node_identity_default},
            state_dir=config.state_dir,
            origin_node_id=config.node_id,
            enable_sync_emit=False,
        )
        self.memory_service = AvalonSqliteMemoryService(
            config.db_path,
            default_app_name=config.app_name,
            default_user_id="owner",
            core_memory=self.core_memory,
        )
        self.run_store = CoordinationRunStore(config.db_path)
        self.audit_store = ToolAuditStore(config.db_path)
        self.ledger = SaberWorkLedger(config.db_path)
        self.router = SaberDispatchRouter(
            self_actor=config.actor,
            default_scope=config.default_scope,
            tier1_max_llm_calls=config.tier1_max_llm_calls,
            tier1_max_prompt_tokens=config.tier1_max_prompt_tokens,
        )
        self.relay_client = relay_client or RelayClient(config)
        self.skills_registry = SkillsRegistry(
            repo_root=config.workspace_root,
            state_dir=config.state_dir,
        )
        self.heartbeat_engine = SaberHeartbeatEngine(
            config.db_path,
            relay_client=self.relay_client,
            ledger=self.ledger,
            is_paused=self.is_paused,
            is_revoked=self.is_revoked,
            actor=config.actor,
            default_enabled=config.enable_heartbeat,
            default_interval_seconds=config.heartbeat_interval_seconds,
        )

        raw_function_tools = build_saber_tools(
            config=config,
            relay=self.relay_client,
            memory_service=self.memory_service,
            run_store=self.run_store,
            core_memory=self.core_memory,
            skills_registry=self.skills_registry,
            heartbeat_engine=self.heartbeat_engine,
        )

        def _timeout_for_tool(tool_name: str) -> float:
            if tool_name == "delegate_to_peer_saber":
                return max(float(config.per_tool_timeout_s), float(config.peer_command_timeout_s) + 15.0)
            return float(config.per_tool_timeout_s)

        self._raw_tools_by_name = {fn.__name__: fn for fn in raw_function_tools}
        self._tools_by_name = {
            fn.__name__: wrap_tool_sync(fn, timeout_s=_timeout_for_tool(fn.__name__))
            for fn in raw_function_tools
        }
        self._async_tools = [
            wrap_tool_async(fn, timeout_s=_timeout_for_tool(fn.__name__))
            for fn in raw_function_tools
        ]
        self._async_tools_by_name = {fn.__name__: fn for fn in self._async_tools}
        self._system_instruction = build_saber_instruction(
            config,
            core_memory=self.core_memory,
            skills_registry=None,
            inject_skills_xml=False,
        )

        self._custom_llm_injected: bool = llm is not None
        self.llm: Any = (
            llm
            if llm is not None
            else NativeCoordinatorEngine(
                model=config.model,
                gateway_url=config.gateway_url,
                actor=config.actor,
                default_scope=config.default_scope,
                node_id=config.node_id,
                api_key_env=config.gateway_key_env,
                timeout_s=config.gateway_timeout_s,
                prefer_gateway=config.prefer_gateway,
                max_llm_calls=min(config.max_llm_calls, config.tier1_max_llm_calls),
            )
        )
        self._tool_names: list[str] = [fn.__name__ for fn in raw_function_tools]
        self.mcp_toolset = None
        self.remote_a2a_agents: list[Any] = []
        self.agent = None
        self.events_compaction_config = None
        self.adk_app = None
        self.runner = None

        self.a2a_card = build_a2a_agent_card(
            config,
            force_native_lite=True,
            skills_registry=self.skills_registry,
            supported_tools=self._tool_names,
        )
        self._a2a_app: Any = None
        self._exec_lock = threading.Lock()
        self._instruction_lock = threading.Lock()
        self._session_locks_guard = threading.Lock()
        self._session_locks: dict[str, threading.Lock] = {}
        self._asgi_loop: asyncio.AbstractEventLoop | None = None
        self.last_seen = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")

    @property
    def engine_name(self) -> str:
        return self.runtime_mode

    @property
    def capabilities(self) -> EngineCapabilities:
        return EngineCapabilities(
            engine_name=self.engine_name,
            version=f"native-lite-{SABER_VERSION}",
            supports_tools=True,
            supports_a2a=True,
            supports_mcp=False,
            supports_compaction=True,
            supports_streaming=False,
            supports_guardrails=True,
        )

    def list_tools(self) -> list[str]:
        return list(self._tool_names)

    def bind_event_loop(self, loop: asyncio.AbstractEventLoop | None) -> None:
        self._asgi_loop = loop

    def unbind_event_loop(self) -> None:
        self._asgi_loop = None

    def _get_session_lock(self, session_id: str) -> threading.Lock:
        key = str(session_id or "default").strip() or "default"
        with self._session_locks_guard:
            lock = self._session_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._session_locks[key] = lock
            return lock

    def refresh_instruction(self, *, session_id: str = "") -> str:
        """Rebuild lean Saber system instruction from Core/Working Memory (no skills XML dump)."""
        updated = build_saber_instruction(
            self.config,
            core_memory=self.core_memory,
            skills_registry=None,
            session_id=session_id,
            inject_skills_xml=False,
        )
        with self._instruction_lock:
            self._system_instruction = updated
        return updated

    def remaining_daily_budget(self) -> int:
        used = int(self.run_store.tokens_used_today())
        cap = int(self.config.charter.daily_budget_tokens)
        return max(0, cap - used)

    def get_a2a_app(self):
        return None

    def get_a2a_card_dict(self, *, sign: bool = True, create_key: bool = False) -> dict[str, Any]:
        return agent_card_to_dict(
            self.a2a_card,
            config=self.config,
            skills_registry=self.skills_registry,
            supported_tools=self.list_tools(),
            runtime_mode=self.runtime_mode,
            sign=sign,
            create_key=create_key,
        )

    def _touch_last_seen(self) -> None:
        self.last_seen = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")

    def is_paused(self) -> bool:
        return bool(self.run_store.get_control_flags().get("paused", False))

    def is_revoked(self) -> bool:
        flags = self.run_store.get_control_flags()
        return bool(flags.get("revoked", False)) or self.config.is_revoked_marker_present()

    def apply_control(self, action: str) -> dict[str, Any]:
        act = str(action or "").strip().lower()
        if act not in {"pause", "resume", "revoke", "reinstate"}:
            raise ValueError("action 必须为 pause、resume、revoke 或 reinstate")
        if act == "pause":
            self.run_store.set_control_flags(paused=True)
        elif act == "resume":
            self.run_store.set_control_flags(paused=False)
        elif act == "revoke":
            self.run_store.set_control_flags(revoked=True)
            self.config.state_dir.mkdir(parents=True, exist_ok=True)
            try:
                self.config.revocation_marker.write_text(
                    f"revoked_at={self.last_seen}\n", encoding="utf-8"
                )
            except OSError:
                pass
            for run in self.run_store.list_runs(limit=50):
                if run["status"] in {"draft", "active", "waiting_agents", "verifying"}:
                    self.run_store.update_run(
                        run["id"],
                        status="revoked",
                        summary=run["summary"] or "机主已撤回 Saber 统筹授权。",
                    )
        elif act == "reinstate":
            self.run_store.set_control_flags(revoked=False)
            try:
                if self.config.revocation_marker.exists():
                    self.config.revocation_marker.unlink()
            except OSError:
                pass
        self._touch_last_seen()
        return {
            "ok": True,
            "action": act,
            "paused": self.is_paused(),
            "revoked": self.is_revoked(),
        }

    def current_mode(self) -> str:
        if hasattr(self.llm, "active_mode"):
            return str(self.llm.active_mode)
        if isinstance(self.llm, DeterministicCoordinatorLlm):
            return "fallback"
        return "gateway"

    def status_snapshot(self, *, probe_gateway: bool = False) -> dict[str, Any]:
        if probe_gateway and hasattr(self.llm, "probe_gateway"):
            self.llm.probe_gateway(timeout_s=0.4)
        runs_total, runs_active = self.run_store.count_runs()
        tokens_today = self.run_store.tokens_used_today()
        memory_count = self.memory_service.count_memories(
            app_name=self.config.app_name,
            user_id="owner",
        )
        hb_state = self.heartbeat_engine.get_state(history_limit=1)
        core_blocks = self.core_memory.get_blocks()
        skills_count = self.skills_registry.count_skills()
        ledger_metrics = self.ledger.summarize_metrics()
        personal_core = {
            "engine": self.engine_name,
            "runtime_mode": self.runtime_mode,
            "core_blocks": len(core_blocks),
            "fts5_enabled": bool(self.core_memory.fts5_enabled),
            "skills_count": int(skills_count),
            "skills_xml_injected": False,
            "memory_sync_hotpath": False,
            "heartbeat_enabled": bool(hb_state["enabled"]),
            "heartbeat_interval_seconds": int(hb_state["interval_seconds"]),
            "heartbeat_last_tick_at": str(hb_state["last_tick_at"]),
            "heartbeat_last_status": str(hb_state["last_status"]),
            "compaction_enabled": True,
            "guardrails_enabled": True,
            "router_enabled": True,
            "tier1_max_llm_calls": int(self.config.tier1_max_llm_calls),
            "tier1_max_prompt_tokens": int(self.config.tier1_max_prompt_tokens),
            "memory_tiers": list(MEMORY_TIERS),
        }
        return {
            "ok": True,
            "running": True,
            "actor": self.config.actor,
            "form_id": self.config.form_id,
            "form_name": self.config.form_profile["name"],
            "form_en": self.config.form_profile["en"],
            "role_title": self.config.form_profile["role"],
            "visual_preset": self.config.form_profile.get("visual_preset", "knight"),
            "node_id": self.config.node_id,
            "node_name": self.config.node_name,
            "framework": "native-lite",
            "runtime_mode": self.runtime_mode,
            "adk_version": "native-lite",
            "mode": self.current_mode(),
            "model": self.config.model,
            "paused": self.is_paused(),
            "revoked": self.is_revoked(),
            "charter": self.config.charter.to_dict(tokens_used_today=tokens_today),
            "memory_count": memory_count,
            "ledger": ledger_metrics,
            "personal_core": personal_core,
            "runs_total": runs_total,
            "runs_active": runs_active,
            "a2a_enabled": True,
            "a2a_mounted": True,
            "a2a_auth_required": self.config.a2a_auth_required,
            "a2a_card_url": self.config.a2a_card_url,
            "a2a_rpc_url": self.config.rpc_url,
            "remote_a2a_count": 0,
            "mcp_attached": False,
            "sqlite_journal_mode": self.session_service.journal_mode,
            "last_seen": self.last_seen,
        }

    def get_status(self, *, probe_gateway: bool = False) -> dict[str, Any]:
        return self.status_snapshot(probe_gateway=probe_gateway)

    async def _append_lite_session_turn(
        self,
        existing_session: Any,
        user_text: str,
        reply_text: str,
    ) -> None:
        try:
            user_ev = StorageEvent(
                author="user",
                content=storage_types.Content(
                    role="user",
                    parts=[storage_types.Part.from_text(text=user_text)],
                ),
                id=f"u_{uuid.uuid4().hex[:14]}",
                timestamp=time.time(),
            )
            await self.session_service.append_event(existing_session, user_ev)
            model_ev = StorageEvent(
                author=self.config.actor,
                content=storage_types.Content(
                    role="model",
                    parts=[storage_types.Part.from_text(text=reply_text or "已完成本轮处理。")],
                ),
                id=f"m_{uuid.uuid4().hex[:14]}",
                timestamp=time.time(),
            )
            await self.session_service.append_event(existing_session, model_ev)
        except Exception as sess_exc:
            logger.debug("Session event append skipped: %s", sess_exc)

    def _select_tier1_tools(
        self, decision: TierDecision
    ) -> tuple[dict[str, Callable[..., Any]], dict[str, Callable[..., Any]]]:
        """Inject ONLY the 3-5 task-relevant tool schemas for Tier-1 reasoning."""
        if self._custom_llm_injected:
            return dict(self._tools_by_name), dict(self._async_tools_by_name)
        allowed = set(decision.tool_subset)
        if not allowed:
            return dict(self._tools_by_name), dict(self._async_tools_by_name)
        sync_sub = {k: v for k, v in self._tools_by_name.items() if k in allowed}
        async_sub = {k: v for k, v in self._async_tools_by_name.items() if k in allowed}
        return sync_sub, async_sub

    def _call_native_turn(
        self,
        prompt: str,
        *,
        scope: str,
        tools_by_name: dict[str, Callable[..., Any]],
        system_instruction: str,
        form_name: str,
        history_messages: list[dict[str, str]],
        max_llm_calls: int | None = None,
    ) -> tuple[str, int]:
        kwargs: dict[str, Any] = {
            "scope": scope,
            "tools_by_name": tools_by_name,
            "system_instruction": system_instruction,
            "form_name": form_name,
        }
        try:
            sig = inspect.signature(self.llm.execute_turn)
            params = sig.parameters
            has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            accepts_history = "history_messages" in params or has_var_kw
            accepts_max_calls = "max_llm_calls" in params or has_var_kw
        except (TypeError, ValueError):
            accepts_history = True
            accepts_max_calls = False
        if accepts_history:
            kwargs["history_messages"] = history_messages
        if accepts_max_calls and max_llm_calls is not None:
            kwargs["max_llm_calls"] = max_llm_calls
        return self.llm.execute_turn(prompt, **kwargs)

    def _use_async_native_engine(self) -> bool:
        return (
            isinstance(self.llm, NativeCoordinatorEngine)
            and type(self.llm).execute_turn is NativeCoordinatorEngine.execute_turn
        )

    async def execute_command_async(
        self,
        prompt: str,
        *,
        scope: str | None = None,
        user_id: str = "owner",
        session_id: str | None = None,
        caller_tier: str = "owner_self",
        caller_actor: str = "",
        caller_node_id: str = "",
        origin_transport: str = "local",
        hop_count: int = 0,
        visited_nodes: Sequence[str] = (),
        event_kind: str = "",
        thread_id: str = "",
        target_actor: str = "",
        project_alias: str = "",
        consecutive_blockers: int = 0,
    ) -> dict[str, Any]:
        t_start = time.perf_counter()
        clean_prompt = str(prompt or "").strip()
        if not clean_prompt:
            raise SaberControlError(400, "指令 prompt 不能为空")
        if self.is_revoked():
            raise SaberControlError(403, "Saber 统筹授权已被机主撤回（revoked），拒绝执行指令")
        if self.is_paused():
            raise SaberControlError(403, "Saber 当前处于暂停状态（paused），请先恢复后再下达指令")

        eff_scope = str(scope or self.config.default_scope).strip() or self.config.default_scope
        sid = str(session_id or f"saber-{eff_scope}").strip()
        eff_tier = normalize_trust_tier(caller_tier, default="owner_self")

        route_event: dict[str, Any] = {
            "kind": event_kind,
            "text": clean_prompt,
            "prompt": clean_prompt,
            "scope": eff_scope,
            "caller_tier": eff_tier,
            "caller_actor": caller_actor or user_id,
            "source_actor": caller_actor or user_id,
            "caller_node_id": caller_node_id,
            "thread_id": thread_id,
            "target_actor": target_actor,
            "project_alias": project_alias,
            "consecutive_blockers": consecutive_blockers,
        }
        decision = self.router.classify(route_event)

        # LLM daily budget applies ONLY to LLM-bearing paths (never couples to 0-token Tier-0/Tier-2).
        needs_llm_budget = decision.tier == 1 or (
            self._custom_llm_injected and decision.tier == 0 and not decision.blocked and decision.route == "readonly_status_ledger"
        )
        if needs_llm_budget:
            used_today = self.run_store.tokens_used_today()
            if used_today >= self.config.charter.daily_budget_tokens:
                raise SaberControlError(
                    429,
                    f"今日 Token 配额已达宪章上限（{used_today}/{self.config.charter.daily_budget_tokens}），等待机主调整",
                )

        session_lock = self._get_session_lock(sid)
        await asyncio.to_thread(session_lock.acquire)
        try:
            if self.is_revoked():
                raise SaberControlError(403, "Saber 统筹授权已被机主撤回（revoked），拒绝执行指令")
            if self.is_paused():
                raise SaberControlError(403, "Saber 当前处于暂停状态（paused），请先恢复后再下达指令")
            if needs_llm_budget:
                used_today = self.run_store.tokens_used_today()
                if used_today >= self.config.charter.daily_budget_tokens:
                    raise SaberControlError(
                        429,
                        f"今日 Token 配额已达宪章上限（{used_today}/{self.config.charter.daily_budget_tokens}），等待机主调整",
                    )

            try:
                await asyncio.to_thread(
                    self.core_memory.clear_working_memory,
                    session_id=sid,
                    expired_only=True,
                )
            except Exception:
                logger.debug("Working memory expired cleanup skipped for session %s", sid, exc_info=True)
            system_instruction = await asyncio.to_thread(self.refresh_instruction, session_id=sid)

            run = await asyncio.to_thread(
                self.run_store.create_run,
                clean_prompt,
                scope=eff_scope,
                status="active",
                engine_mode=self.runtime_mode,
                llm_mode=self.current_mode(),
                model_used=self.config.model,
            )
            run_id = run["id"]
            existing_session = await self.session_service.get_session(
                app_name=self.config.app_name,
                user_id=user_id,
                session_id=sid,
            )
            if existing_session is None:
                existing_session = await self.session_service.create_session(
                    app_name=self.config.app_name,
                    user_id=user_id,
                    session_id=sid,
                    state={"scope": eff_scope},
                )

            def _abort_reason() -> str | None:
                if self.is_revoked():
                    return "Saber 统筹授权在执行期间被机主撤回（revoked）"
                if self.is_paused():
                    return "Saber 在执行期间被机主暂停（paused）"
                return None

            collector = RunActionCollector(run_id=run_id, scope=eff_scope)
            exec_ctx = ExecutionContext(
                caller_tier=eff_tier,
                caller_actor=caller_actor or user_id,
                caller_node_id=caller_node_id,
                self_node_id=self.config.node_id,
                run_id=run_id,
                session_id=sid,
                origin_transport=origin_transport,
                hop_count=hop_count,
                visited_nodes=tuple(visited_nodes),
            )
            firewall = PreToolUseFirewall(
                context=exec_ctx,
                audit_store=self.audit_store,
                max_steps=self.config.max_tool_steps,
                max_consecutive_duplicates=self.config.max_repeat_tool_calls,
                per_run_token_cap=self.config.per_run_token_cap,
                should_abort=_abort_reason,
                remaining_daily_budget=self.remaining_daily_budget,
                current_run_tokens=lambda: collector.tokens_spent,
            )
            ctx_token = ACTIVE_EXECUTION_CONTEXT.set(exec_ctx)
            fw_token = ACTIVE_FIREWALL.set(firewall)
            col_token = ACTIVE_COLLECTOR.set(collector)

            reply_chunks: list[str] = []
            tokens_spent = 0
            tokens_recorded = False
            circuit_broken = False
            circuit_break_reason = ""
            effective_tier_used = decision.tier
            work_item: dict[str, Any] | None = None
            tier0_extra: dict[str, Any] = {}
            compaction_stats: dict[str, Any] = {
                "compacted": False,
                "compacted_count": 0,
                "kept_count": 0,
            }

            try:
                # 1. Tier-2 Human Gate (0 tokens, awaiting_human_gate, ledger status='escalated')
                if decision.tier == 2:
                    effective_tier_used = 2
                    redline_key = decision.redline or detect_governance_redline(clean_prompt) or "redline"
                    if "request_human_gate" in self._tools_by_name:
                        await asyncio.to_thread(
                            self._tools_by_name["request_human_gate"],
                            reason=decision.reason,
                            proposed_action=clean_prompt[:300],
                        )
                    else:
                        collector.human_gate_requested = True
                        collector.human_gate_reason = decision.reason
                    work_item = await asyncio.to_thread(
                        self.ledger.record_work_item,
                        kind="escalation",
                        thread_id=thread_id,
                        source_actor=caller_actor or user_id,
                        target_actor="owner",
                        title=clean_prompt[:120],
                        status="escalated",
                        delivery_state="escalated",
                        blocker_category=redline_key,
                        llm_tier_used=2,
                        tokens_actual=0,
                        event_detail={"run_id": run_id, "route": decision.route, "redline": redline_key},
                    )
                    gate_summary = (
                        f"已拦截红线指令（`{redline_key}`），未自动执行任何不可逆操作（0 token）。"
                        f"本次统筹运行已置为「待机主拍板（awaiting_human_gate）」，账本项 `{work_item['item_id']}` 已标为 `escalated`。"
                    )
                    reply_chunks.append(gate_summary)
                    tokens_spent = 0
                    await self._append_lite_session_turn(existing_session, clean_prompt, gate_summary)

                # 2. Tier-0 Guardrails / Confused Deputy hard block (0 tokens)
                elif decision.tier == 0 and decision.blocked:
                    effective_tier_used = 0
                    lowered_p = clean_prompt.lower()
                    if any(k in lowered_p for k in ("派发", "派单", "dispatch", "create_and_dispatch_plan")):
                        audit_tool = "create_and_dispatch_plan"
                    elif any(k in lowered_p for k in ("delegate_to_peer_saber", "跨节点委派")):
                        audit_tool = "delegate_to_peer_saber"
                    elif any(k in lowered_p for k in ("核心记忆", "update_core_memory_block")):
                        audit_tool = "update_core_memory_block"
                    else:
                        audit_tool = "saber_router_guard"
                    await asyncio.to_thread(
                        self.audit_store.record,
                        tool_name=audit_tool,
                        decision="deny",
                        ok=False,
                        reason=decision.reason,
                        kwargs={"prompt": clean_prompt[:240]},
                        ctx=exec_ctx,
                    )
                    work_item = await asyncio.to_thread(
                        self.ledger.record_work_item,
                        kind="escalation",
                        thread_id=thread_id,
                        source_actor=caller_actor or user_id,
                        target_actor=decision.target_actor,
                        title=clean_prompt[:120],
                        status="blocked",
                        delivery_state="failed",
                        blocker_category=decision.redline or "policy_denied",
                        llm_tier_used=0,
                        tokens_actual=0,
                        event_detail={"run_id": run_id, "route": decision.route, "blocked": True},
                    )
                    reply_chunks.append(decision.reason)
                    tokens_spent = 0

                # 3. Tier-0 Deterministic 0-token Fast Paths
                elif decision.tier == 0 and not (
                    self._custom_llm_injected and decision.route == "readonly_status_ledger" and not event_kind
                ):
                    effective_tier_used = 0
                    tokens_spent = 0
                    if decision.route == "handoff_vault_envelope":
                        t0_res = await asyncio.to_thread(
                            self.router.execute_tier0_handoff,
                            {**route_event, "run_id": run_id},
                            relay_client=self.relay_client,
                            ledger=self.ledger,
                            audit_store=self.audit_store,
                        )
                        work_item = t0_res.get("work_item")
                        if t0_res.get("escalated"):
                            collector.human_gate_requested = True
                            collector.human_gate_reason = str(t0_res.get("error") or "")
                            effective_tier_used = 2
                        tier0_extra = {
                            "vault_doc_id": t0_res.get("vault_doc_id", ""),
                            "vault_path": t0_res.get("vault_path", ""),
                            "mirror_path": t0_res.get("mirror_path", ""),
                            "envelope_id": t0_res.get("envelope_id", ""),
                        }
                        reply_chunks.append(str(t0_res.get("reply") or "已完成 Tier-0 交接落盘。"))
                    elif decision.route == "direct_invite_or_notify":
                        t0_res = await asyncio.to_thread(
                            self.router.execute_tier0_invite_or_notify,
                            route_event,
                            relay_client=self.relay_client,
                            ledger=self.ledger,
                        )
                        work_item = t0_res.get("work_item")
                        reply_chunks.append(str(t0_res.get("reply") or "已完成 Tier-0 拉人/提醒。"))
                    elif decision.route == "heartbeat_patrol":
                        hb_tick = await asyncio.to_thread(
                            self.heartbeat_engine.run_tick_now, trigger="router"
                        )
                        tier0_extra = {"heartbeat_tick": hb_tick}
                        reply_chunks.append(str(hb_tick.get("summary") or "已完成 Tier-0 账本巡检。"))
                    else:
                        t0_res = await asyncio.to_thread(
                            self.router.execute_tier0_readonly_query,
                            route_event,
                            relay_client=self.relay_client,
                            ledger=self.ledger,
                        )
                        reply_text_t0 = str(t0_res.get("reply") or "")
                        history_msgs = extract_session_history_messages(
                            existing_session.events, max_turns=self.config.native_history_turns
                        )
                        if history_msgs and any(k in clean_prompt for k in ("刚才", "之前", "上一轮", "前文")):
                            prev_users = [m["content"] for m in history_msgs if m.get("role") == "user"]
                            if prev_users:
                                reply_text_t0 = (
                                    f"已承接本会话前文上下文（{len(history_msgs)} 条历史消息，最近轮次：「{prev_users[-1][:80]}」）。\n"
                                    + reply_text_t0
                                )
                        reply_chunks.append(reply_text_t0)
                    await self._append_lite_session_turn(existing_session, clean_prompt, "\n".join(reply_chunks))

                # 4. Tier-1 Lightweight LLM (strictly <= 2 LLM calls, <= 1500 prompt tokens, 3-5 tools, real usage only)
                else:
                    history_messages, compaction_stats = extract_compacted_history_messages(
                        existing_session.events,
                        max_turns=self.config.native_history_turns,
                        max_history_tokens=min(self.config.max_history_tokens, decision.max_prompt_tokens or TIER1_MAX_PROMPT_TOKENS),
                        system_instruction=system_instruction,
                        current_prompt=clean_prompt,
                    )
                    eff_max_calls = (
                        decision.max_llm_calls if decision.tier == 1 else self.config.tier1_max_llm_calls
                    )
                    eff_prompt_cap = decision.max_prompt_tokens or self.config.tier1_max_prompt_tokens
                    trimmed_sys, trimmed_hist, trimmed_prompt, prompt_tok_est = trim_tier1_prompt(
                        system_instruction,
                        history_messages,
                        clean_prompt,
                        max_prompt_tokens=eff_prompt_cap,
                    )
                    tier1_sync_tools, tier1_async_tools = self._select_tier1_tools(decision)
                    tier0_extra["tier1_prompt_tokens_budget"] = prompt_tok_est
                    tier0_extra["tier1_tools_injected"] = sorted(tier1_sync_tools.keys())

                    if self._use_async_native_engine():
                        native_reply, native_tokens = await asyncio.wait_for(
                            self.llm.execute_turn_async(
                                trimmed_prompt,
                                scope=eff_scope,
                                tools_by_name=tier1_sync_tools,
                                async_tools_by_name=tier1_async_tools,
                                system_instruction=trimmed_sys,
                                form_name=self.config.form_profile["name"],
                                history_messages=trimmed_hist,
                                max_llm_calls=eff_max_calls,
                            ),
                            timeout=self.config.run_timeout_s,
                        )
                    else:
                        native_reply, native_tokens = await asyncio.wait_for(
                            asyncio.to_thread(
                                self._call_native_turn,
                                trimmed_prompt,
                                scope=eff_scope,
                                tools_by_name=tier1_sync_tools,
                                system_instruction=trimmed_sys,
                                form_name=self.config.form_profile["name"],
                                history_messages=trimmed_hist,
                                max_llm_calls=eff_max_calls,
                            ),
                            timeout=self.config.run_timeout_s,
                        )
                    # Only real API usage (or explicitly reported non-fallback spend) counts.
                    tokens_spent = max(int(native_tokens or 0), collector.tokens_spent)
                    if collector.llm_calls == 0 and tokens_spent == 0:
                        effective_tier_used = 0
                    else:
                        effective_tier_used = 1
                    if native_reply:
                        reply_chunks.append(native_reply.strip())
                    await self._append_lite_session_turn(
                        existing_session, clean_prompt, native_reply or "已完成本轮统筹处理。"
                    )
            except (ToolCircuitBreakerError, GuardrailCircuitBreakerError) as cb_exc:
                circuit_broken = True
                circuit_break_reason = cb_exc.message
                tokens_spent = max(tokens_spent, collector.tokens_spent)
                reply_chunks.append(f"已中止执行（{cb_exc.error_code}）：{cb_exc.message}")
            except asyncio.TimeoutError:
                latency_ms = max(0, int((time.perf_counter() - t_start) * 1000))
                tokens_spent = max(tokens_spent, collector.tokens_spent)
                timeout_msg = f"执行超时（超过 {self.config.run_timeout_s:.1f}s 上限），已中止本次统筹运行"
                failed_run = self.run_store.update_run(
                    run_id,
                    status="failed",
                    summary=timeout_msg,
                    thread_id=collector.thread_id,
                    task_ids=collector.task_ids,
                    roundtable_id=collector.roundtable_id,
                    handoff_ids=collector.handoff_ids,
                    actions=collector.actions,
                    tool_trace=collector.tool_trace,
                    latency_ms=latency_ms,
                    tokens_used=tokens_spent,
                    usage=collector.usage_dict(override_total=tokens_spent),
                    engine_mode=self.runtime_mode,
                    llm_mode=self.current_mode(),
                    model_used=self.config.model,
                )
                self._touch_last_seen()
                raise SaberControlError(504, failed_run["summary"]) from None
            except Exception as exc:
                latency_ms = max(0, int((time.perf_counter() - t_start) * 1000))
                logger.exception("Saber runtime (%s) failed for run %s", self.runtime_mode, run_id)
                tokens_spent = max(tokens_spent, collector.tokens_spent)
                failed_run = self.run_store.update_run(
                    run_id,
                    status="failed",
                    summary=f"执行异常：{type(exc).__name__}: {exc}",
                    thread_id=collector.thread_id,
                    task_ids=collector.task_ids,
                    roundtable_id=collector.roundtable_id,
                    handoff_ids=collector.handoff_ids,
                    actions=collector.actions,
                    tool_trace=collector.tool_trace,
                    latency_ms=latency_ms,
                    tokens_used=tokens_spent,
                    usage=collector.usage_dict(override_total=tokens_spent),
                    engine_mode=self.runtime_mode,
                    llm_mode=self.current_mode(),
                    model_used=self.config.model,
                )
                self._touch_last_seen()
                raise SaberControlError(500, failed_run["summary"]) from None
            finally:
                billable_tokens = max(tokens_spent, collector.tokens_spent)
                if billable_tokens > 0 and not tokens_recorded:
                    tokens_recorded = True
                    try:
                        self.run_store.record_tokens(billable_tokens)
                    except Exception:
                        logger.debug("Failed to record tokens for run %s", run_id, exc_info=True)
                ACTIVE_COLLECTOR.reset(col_token)
                ACTIVE_FIREWALL.reset(fw_token)
                ACTIVE_EXECUTION_CONTEXT.reset(ctx_token)

            reply_text = "\n".join(chunk for chunk in reply_chunks if chunk).strip()
            if not reply_text:
                reply_text = "已完成本轮统筹处理。"

            latency_ms = max(0, int((time.perf_counter() - t_start) * 1000))
            billable_tokens = max(tokens_spent, collector.tokens_spent)
            usage_summary = collector.usage_dict(override_total=billable_tokens)

            if circuit_broken or collector.circuit_broken or (decision.tier == 0 and decision.blocked):
                final_status = "failed"
            elif collector.human_gate_requested or decision.tier == 2:
                final_status = "awaiting_human_gate"
            elif collector.ruling:
                final_status = "arbitrated"
            elif collector.task_ids or collector.roundtable_id:
                dispatched = any(
                    a.get("tool") in {"create_and_dispatch_plan", "convene_roundtable"} and a.get("ok")
                    for a in collector.actions
                )
                final_status = "waiting_agents" if dispatched else "completed"
            else:
                final_status = "completed"

            final_run = self.run_store.update_run(
                run_id,
                status=final_status,
                summary=reply_text[:1000],
                ruling=collector.ruling,
                thread_id=collector.thread_id or thread_id,
                task_ids=collector.task_ids,
                roundtable_id=collector.roundtable_id,
                handoff_ids=collector.handoff_ids,
                actions=collector.actions,
                tool_trace=collector.tool_trace,
                latency_ms=latency_ms,
                tokens_used=billable_tokens,
                usage=usage_summary,
                engine_mode=self.runtime_mode,
                llm_mode=self.current_mode(),
                model_used=self.config.model,
            )

            # Record Tier-1 work item into persistent ledger (structured, no free-text memory flooding!).
            if work_item is None and decision.tier == 1:
                wi_status = (
                    "escalated"
                    if final_status == "awaiting_human_gate"
                    else ("waiting" if final_status == "waiting_agents" else ("blocked" if final_status == "failed" else "completed"))
                )
                wi_delivery = (
                    "escalated"
                    if final_status == "awaiting_human_gate"
                    else ("failed" if final_status == "failed" else ("pending" if final_status == "waiting_agents" else "acked"))
                )
                work_item = self.ledger.record_work_item(
                    kind=decision.route,
                    thread_id=final_run["thread_id"],
                    source_actor=caller_actor or user_id,
                    target_actor=decision.target_actor,
                    title=clean_prompt[:120],
                    status=wi_status,
                    delivery_state=wi_delivery,
                    blocker_category="circuit_broken" if (circuit_broken or collector.circuit_broken) else "",
                    llm_tier_used=effective_tier_used,
                    tokens_actual=billable_tokens,
                    event_detail={"run_id": run_id, "route": decision.route, "llm_calls": collector.llm_calls},
                )
                if decision.route == "periodic_reflection" and final_status == "completed":
                    tier0_extra["reflection"] = self.ledger.create_reflection(summary=reply_text[:1200])

            # Keep bounded session-scoped working memory (does NOT flood long-term `saber_memories`).
            if eff_tier in {"owner_self", "delegated_agent"} and final_status in {
                "completed",
                "waiting_agents",
                "arbitrated",
                "awaiting_human_gate",
            }:
                try:
                    focus_summary = f"指令「{clean_prompt[:120]}」→ 状态 {final_status}：{reply_text[:200]}"
                    self.core_memory.set_working_memory(
                        "last_turn_focus",
                        focus_summary,
                        session_id=sid,
                        scope=eff_scope,
                        ttl_seconds=3600,
                    )
                except Exception:
                    logger.debug("Working memory update skipped for session %s", sid, exc_info=True)

            self._touch_last_seen()
            out_payload: dict[str, Any] = {
                "run": final_run,
                "reply": reply_text,
                "actions": collector.actions,
                "tool_trace": collector.tool_trace,
                "latency_ms": latency_ms,
                "usage": usage_summary,
                "context_compaction": compaction_stats,
                "caller_tier": eff_tier,
                "thread_id": final_run["thread_id"],
                "task_ids": final_run["task_ids"],
                "roundtable_id": final_run["roundtable_id"],
                "runtime_mode": self.runtime_mode,
                "tier": decision.tier,
                "route": decision.route,
                "llm_tier_used": effective_tier_used,
                "tokens_actual": billable_tokens,
                **({"work_item": work_item} if work_item is not None else {}),
                **tier0_extra,
            }
            if circuit_broken or collector.circuit_broken:
                out_payload["circuit_broken"] = True
                out_payload["circuit_break_reason"] = circuit_break_reason or collector.circuit_break_reason
            return out_payload
        finally:
            session_lock.release()

    def execute_command(
        self,
        prompt: str,
        *,
        scope: str | None = None,
        user_id: str = "owner",
        session_id: str | None = None,
        caller_tier: str = "owner_self",
        caller_actor: str = "",
        caller_node_id: str = "",
        origin_transport: str = "local",
        hop_count: int = 0,
        visited_nodes: Sequence[str] = (),
        event_kind: str = "",
        thread_id: str = "",
        target_actor: str = "",
        project_alias: str = "",
        consecutive_blockers: int = 0,
    ) -> dict[str, Any]:
        """Thread-safe synchronous entry point."""
        coro = self.execute_command_async(
            prompt,
            scope=scope,
            user_id=user_id,
            session_id=session_id,
            caller_tier=caller_tier,
            caller_actor=caller_actor,
            caller_node_id=caller_node_id,
            origin_transport=origin_transport,
            hop_count=hop_count,
            visited_nodes=visited_nodes,
            event_kind=event_kind,
            thread_id=thread_id,
            target_actor=target_actor,
            project_alias=project_alias,
            consecutive_blockers=consecutive_blockers,
        )
        loop = self._asgi_loop
        if loop is not None and loop.is_running():
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is not loop:
                fut = asyncio.run_coroutine_threadsafe(coro, loop)
                return fut.result(timeout=max(5.0, float(self.config.run_timeout_s) + 15.0))
        return asyncio.run(coro)

    def run_command(
        self,
        prompt: str,
        *,
        scope: str | None = None,
        user_id: str = "owner",
        session_id: str | None = None,
        caller_tier: str = "owner_self",
        caller_actor: str = "",
        caller_node_id: str = "",
        origin_transport: str = "local",
        hop_count: int = 0,
        visited_nodes: Sequence[str] = (),
    ) -> dict[str, Any]:
        return self.execute_command(
            prompt,
            scope=scope,
            user_id=user_id,
            session_id=session_id,
            caller_tier=caller_tier,
            caller_actor=caller_actor,
            caller_node_id=caller_node_id,
            origin_transport=origin_transport,
            hop_count=hop_count,
            visited_nodes=visited_nodes,
        )

    def _build_a2a_task_result(
        self,
        *,
        req_id: Any,
        out: dict[str, Any],
        scope: str,
        ctx_id: str | None,
    ) -> dict[str, Any]:
        run_obj = out.get("run") if isinstance(out.get("run"), dict) else {}
        run_status = str(run_obj.get("status") or "completed")
        a2a_state = map_run_status_to_a2a_state(run_status)
        reply_text = str(out.get("reply") or "")
        task_id = str(run_obj.get("id") or f"task_{uuid.uuid4().hex[:12]}")
        artifacts = build_structured_a2a_artifacts(
            task_id=task_id,
            reply_text=reply_text,
            run_obj=run_obj,
            runtime_mode=self.runtime_mode,
            node_id=self.config.node_id,
            form_id=self.config.form_id,
            actions=out.get("actions") if isinstance(out.get("actions"), list) else None,
        )
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "id": task_id,
                "contextId": ctx_id or f"saber-{scope}",
                "status": {
                    "state": a2a_state,
                    "message": {
                        "role": "agent",
                        "parts": [{"kind": "text", "text": reply_text}],
                    },
                },
                "artifacts": artifacts,
                "metadata": {
                    "runtime_mode": self.runtime_mode,
                    "engine_mode": self.runtime_mode,
                    "run_status": run_status,
                    "a2a_state": a2a_state,
                    "tier": out.get("tier", 0),
                    "route": out.get("route", ""),
                    "llm_tier_used": out.get("llm_tier_used", 0),
                    "tokens_actual": out.get("tokens_actual", 0),
                    "latency_ms": out.get("latency_ms", run_obj.get("latency_ms", 0)),
                    "usage": out.get("usage", run_obj.get("usage", {})),
                    "tool_trace": out.get("tool_trace", run_obj.get("tool_trace", [])),
                    "run": run_obj or out.get("run"),
                    "thread_id": out.get("thread_id"),
                    "task_ids": out.get("task_ids"),
                    "roundtable_id": out.get("roundtable_id"),
                },
            },
        }

    def _parse_a2a_message_params(
        self,
        payload: dict[str, Any],
        *,
        caller_context: Mapping[str, Any] | None = None,
    ) -> tuple[str, str, str | None, dict[str, Any], dict[str, Any] | None]:
        req_id = payload.get("id")
        params = payload.get("params") if isinstance(payload.get("params"), dict) else {}
        msg_obj = params.get("message") if isinstance(params.get("message"), dict) else {}
        parts = msg_obj.get("parts") if isinstance(msg_obj.get("parts"), list) else []
        chunks: list[str] = []
        for p in parts:
            if isinstance(p, dict):
                txt = p.get("text")
                if isinstance(txt, str) and txt.strip():
                    chunks.append(txt.strip())
        prompt = "\n".join(chunks).strip() or str(params.get("prompt") or "").strip()
        if not prompt:
            return "", self.config.default_scope, None, {}, {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32602, "message": "Invalid params: empty A2A message text"},
            }
        meta = params.get("metadata") if isinstance(params.get("metadata"), dict) else {}
        scope = str(meta.get("scope") or self.config.default_scope).strip() or self.config.default_scope
        ctx_id = str(msg_obj.get("contextId") or msg_obj.get("context_id") or "").strip() or None

        ext = dict(caller_context or {})
        tier_verified_by_header = bool(ext.get("tier_verified_by_header", False))
        caller_actor = str(ext.get("caller_actor") or meta.get("caller_actor") or "owner")
        caller_node_id = str(ext.get("caller_node_id") or meta.get("caller_node_id") or "").strip()

        def _parse_hop(raw: Any) -> int | None:
            if raw is None or raw == "":
                return None
            try:
                return max(0, int(raw))
            except (TypeError, ValueError):
                return None

        ext_hop = _parse_hop(ext.get("hop_count"))
        meta_hop = _parse_hop(meta.get("hop_count"))
        if ext_hop is not None and meta_hop is not None:
            hop_count = max(ext_hop, meta_hop)
        elif ext_hop is not None:
            hop_count = ext_hop
        elif meta_hop is not None:
            hop_count = meta_hop
        else:
            hop_count = 0

        def _parse_visited(raw: Any) -> list[str]:
            if isinstance(raw, str):
                return [s.strip().lower() for s in raw.split(",") if s.strip()]
            if isinstance(raw, (list, tuple)):
                return [str(v).strip().lower() for v in raw if str(v).strip()]
            return []

        merged_visited: list[str] = []
        for source in (ext.get("visited_nodes"), meta.get("visited_nodes")):
            for nid in _parse_visited(source):
                if nid not in merged_visited:
                    merged_visited.append(nid)
        visited = tuple(merged_visited)

        self_node = str(self.config.node_id or "").strip().lower()
        is_cross_node = bool(
            (caller_node_id and caller_node_id.lower() != self_node)
            or hop_count > 0
            or bool(visited)
        )
        if tier_verified_by_header and ext.get("caller_tier"):
            caller_tier = normalize_trust_tier(ext.get("caller_tier"), default="external_peer")
        elif is_cross_node:
            req_tier = normalize_trust_tier(
                ext.get("caller_tier") or meta.get("caller_tier"),
                default="external_peer",
            )
            caller_tier = "untrusted_chat" if req_tier == "untrusted_chat" else "external_peer"
        else:
            caller_tier = normalize_trust_tier(
                ext.get("caller_tier") or meta.get("caller_tier"),
                default="owner_self",
            )

        call_ctx = {
            "caller_tier": caller_tier,
            "caller_actor": caller_actor,
            "caller_node_id": caller_node_id,
            "origin_transport": str(ext.get("origin_transport") or "a2a"),
            "hop_count": hop_count,
            "visited_nodes": visited,
        }
        return prompt, scope, ctx_id, call_ctx, None

    def _handle_a2a_tasks_get(self, req_id: Any, params: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        task_id = str(params.get("id") or params.get("taskId") or "").strip()
        if not task_id:
            return 200, {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32602, "message": "Invalid params: missing task id"},
            }
        run = self.run_store.get_run(task_id)
        if run is None:
            return 200, {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32004, "message": f"Task not found: {task_id}"},
            }
        a2a_state = map_run_status_to_a2a_state(run["status"])
        artifacts = build_structured_a2a_artifacts(
            task_id=run["id"],
            reply_text=run["summary"],
            run_obj=run,
            runtime_mode=self.runtime_mode,
            node_id=self.config.node_id,
            form_id=self.config.form_id,
        )
        return 200, {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "id": run["id"],
                "status": {
                    "state": a2a_state,
                    "message": {
                        "role": "agent",
                        "parts": [{"kind": "text", "text": run["summary"]}],
                    },
                },
                "artifacts": artifacts,
                "metadata": {
                    "runtime_mode": self.runtime_mode,
                    "engine_mode": self.runtime_mode,
                    "run_status": run["status"],
                    "a2a_state": a2a_state,
                    "run": run,
                },
            },
        }

    def _handle_a2a_tasks_cancel(self, req_id: Any, params: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        task_id = str(params.get("id") or params.get("taskId") or "").strip()
        if not task_id:
            return 200, {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32602, "message": "Invalid params: missing task id"},
            }
        run = self.run_store.get_run(task_id)
        if run is None:
            return 200, {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32004, "message": f"Task not found: {task_id}"},
            }
        if run["status"] in {"completed", "arbitrated", "failed", "revoked"}:
            updated = run
        else:
            updated = self.run_store.update_run(
                task_id,
                status="revoked",
                summary=run["summary"] or "任务已通过 A2A tasks/cancel 取消。",
            )
        a2a_state = map_run_status_to_a2a_state(updated["status"])
        artifacts = build_structured_a2a_artifacts(
            task_id=updated["id"],
            reply_text=updated["summary"],
            run_obj=updated,
            runtime_mode=self.runtime_mode,
            node_id=self.config.node_id,
            form_id=self.config.form_id,
        )
        return 200, {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "id": updated["id"],
                "status": {
                    "state": a2a_state,
                    "message": {
                        "role": "agent",
                        "parts": [{"kind": "text", "text": updated["summary"]}],
                    },
                },
                "artifacts": artifacts,
                "metadata": {
                    "runtime_mode": self.runtime_mode,
                    "engine_mode": self.runtime_mode,
                    "run_status": updated["status"],
                    "a2a_state": a2a_state,
                    "run": updated,
                },
            },
        }

    async def handle_a2a_jsonrpc_async(
        self,
        payload: dict[str, Any],
        *,
        caller_context: Mapping[str, Any] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        req_id = payload.get("id")
        method = str(payload.get("method") or "").strip()
        params = payload.get("params") if isinstance(payload.get("params"), dict) else {}

        if method in {"agent/getCard", "GetAgentCard", "agent/card"}:
            return 200, {"jsonrpc": "2.0", "id": req_id, "result": self.get_a2a_card_dict()}
        if method in {"tasks/get", "GetTask"}:
            return await asyncio.to_thread(self._handle_a2a_tasks_get, req_id, params)
        if method in {"tasks/cancel", "CancelTask"}:
            return await asyncio.to_thread(self._handle_a2a_tasks_cancel, req_id, params)
        if method in {"message/send", "SendMessage", "tasks/send"}:
            prompt, scope, ctx_id, call_ctx, err = self._parse_a2a_message_params(
                payload, caller_context=caller_context
            )
            if err is not None:
                return 200, err
            try:
                out = await self.execute_command_async(
                    prompt,
                    scope=scope,
                    session_id=ctx_id,
                    **call_ctx,
                )
            except SaberControlError as exc:
                if exc.status >= 500:
                    fail_id = f"task_{uuid.uuid4().hex[:12]}"
                    return 200, {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "id": fail_id,
                            "contextId": ctx_id or f"saber-{scope}",
                            "status": {
                                "state": "failed",
                                "message": {
                                    "role": "agent",
                                    "parts": [{"kind": "text", "text": exc.message}],
                                },
                            },
                            "artifacts": build_structured_a2a_artifacts(
                                task_id=fail_id,
                                reply_text=exc.message,
                                run_obj={"id": fail_id, "status": "failed", "summary": exc.message},
                                runtime_mode=self.runtime_mode,
                                node_id=self.config.node_id,
                                form_id=self.config.form_id,
                            ),
                            "metadata": {"runtime_mode": self.runtime_mode, "run_status": "failed", "a2a_state": "failed"},
                        },
                    }
                return exc.status, {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32003, "message": exc.message},
                }
            return 200, self._build_a2a_task_result(req_id=req_id, out=out, scope=scope, ctx_id=ctx_id)

        return 200, {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method or '(empty)'}"},
        }

    def handle_a2a_jsonrpc(
        self,
        payload: dict[str, Any],
        *,
        caller_context: Mapping[str, Any] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        return asyncio.run(self.handle_a2a_jsonrpc_async(payload, caller_context=caller_context))
