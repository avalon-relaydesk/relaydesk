"""Avalon Model Gateway LLM adapter and zero-dependency Native-Lite coordinator."""
from __future__ import annotations

import asyncio
from collections.abc import Sequence
from datetime import datetime, timezone
import inspect
import json
import logging
import os
import re
from typing import Any, Callable, get_args, get_origin
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener
import uuid

from .core_memory import estimate_bilingual_tokens
from .guardrails import (
    ACTIVE_FIREWALL,
    GuardrailCircuitBreakerError,
    REDLINE_PATTERNS as _REDLINE_PATTERNS,
    detect_human_redline,
    redact_text_for_audit,
)
from .tools import ACTIVE_COLLECTOR, ACTIVE_TOOL_GUARD, ToolCircuitBreakerError

HAS_GOOGLE_ADK_LLM: bool = False

logger = logging.getLogger("saber_agent.model_adapter")

_ROUNDTABLE_RE = re.compile(r"(圆桌|roundtable|多方讨论|集体评审|辩论|会诊)", re.IGNORECASE)
_ARBITRATE_RE = re.compile(r"(裁决|仲裁|拍板分歧|arbitrat|ruling)", re.IGNORECASE)
_VERIFY_RE = re.compile(r"(验收|核验|签收|accept\s+task|verify\s+task)", re.IGNORECASE)
_READONLY_STATUS_RE = re.compile(
    r"^(?:查看|列出|检查|汇报|状态|谁在线|成员列表|记忆列表|(?:status|roster|members)\b)",
    re.IGNORECASE,
)
_DISPATCH_HINT_RE = re.compile(
    r"(派发|调度|调研|方案|统筹|分析|排查|评估|计划|plan|dispatch|inspect|task|任务|协同|推进)",
    re.IGNORECASE,
)
_CONVERSATIONAL_RE = re.compile(
    r"(你好|您好|在吗|在不在|你是谁|你能做|你能帮|能帮我|帮我做什么|做什么|介绍|能力|功能|怎么用|干嘛|hello|\bhi\b|\bhelp\b|what can you do)",
    re.IGNORECASE,
)
_QUESTION_ONLY_RE = re.compile(
    r"^(?:什么是|解释一下|解释|请问什么是|如何理解|介绍一下|总结一下刚才|刚才我说的|今天天气|为什么)",
    re.IGNORECASE,
)
MAX_TOOL_CALLS_PER_STEP: int = 16
_STEP_CONTINUE = object()
_ID_TOKEN_RE = re.compile(r"\b([a-f0-9]{16,32}|[a-zA-Z0-9_-]{8,36})\b")
_PROJECT_HINT_RE = re.compile(
    r"(?:项目|project|repo|仓库)\s*[:：=]?\s*([a-zA-Z0-9._-]{2,64})",
    re.IGNORECASE,
)
_SCOPE_RE = re.compile(r"(?:scope|范围)\s*[:：=]?\s*([a-zA-Z0-9._-]{2,64})", re.IGNORECASE)
_EXPLICIT_TARGET_RE = re.compile(
    r"(?:交给|指派|派给|派发给|分配给|给|to|target)\s*[:：=]?\s*([a-z][a-z0-9_-]{1,47})\b",
    re.IGNORECASE,
)
_NODE_TARGET_RE = re.compile(
    r"(?:节点|设备|远端|远程|node|peer)\s*[:：=]?\s*([a-z0-9][a-z0-9._-]{1,47})\b",
    re.IGNORECASE,
)


def _annotation_to_json_schema(annotation: Any, default: Any = inspect.Parameter.empty) -> dict[str, Any]:
    """Convert Python type annotations (including PEP 563 strings) into OpenAI JSON Schema."""
    if isinstance(annotation, str):
        ann = annotation.strip()
        if "|" in ann:
            parts = [p.strip() for p in ann.split("|") if p.strip().lower() != "none"]
            ann = parts[0] if parts else "str"
        low = ann.lower()
        if low.startswith("list[") or low.startswith("sequence[") or low == "list":
            if "dict" in low:
                return {"type": "array", "items": {"type": "object"}}
            if "int" in low:
                return {"type": "array", "items": {"type": "integer"}}
            return {"type": "array", "items": {"type": "string"}}
        if low.startswith("dict") or low.startswith("mapping"):
            return {"type": "object"}
        if low == "bool":
            return {"type": "boolean"}
        if low == "int":
            return {"type": "integer"}
        if low == "float":
            return {"type": "number"}
        return {"type": "string"}

    origin = get_origin(annotation)
    if origin is not None:
        args = [a for a in get_args(annotation) if a is not type(None)]
        if origin in (list, tuple, set) or str(origin).endswith("Sequence"):
            item_schema = _annotation_to_json_schema(args[0]) if args else {"type": "string"}
            return {"type": "array", "items": item_schema}
        if origin is dict or str(origin).endswith("Mapping"):
            return {"type": "object"}
        if args:
            return _annotation_to_json_schema(args[0], default=default)

    if annotation is bool:
        return {"type": "boolean"}
    if annotation is int:
        return {"type": "integer"}
    if annotation is float:
        return {"type": "number"}
    if annotation is list:
        return {"type": "array", "items": {"type": "string"}}
    if annotation is dict:
        return {"type": "object"}

    if default is not inspect.Parameter.empty and default is not None:
        if isinstance(default, bool):
            return {"type": "boolean"}
        if isinstance(default, int):
            return {"type": "integer"}
        if isinstance(default, float):
            return {"type": "number"}
        if isinstance(default, list):
            return {"type": "array", "items": {"type": "string"}}
        if isinstance(default, dict):
            return {"type": "object"}
    return {"type": "string"}


def build_openai_tools_schema(
    tools_by_name: dict[str, Callable[..., Any]] | None,
) -> list[dict[str, Any]]:
    """Build standard OpenAI / Avalon Gateway ``tools`` function schemas from Python callables."""
    if not tools_by_name:
        return []
    schemas: list[dict[str, Any]] = []
    for name, fn in tools_by_name.items():
        if not callable(fn):
            continue
        try:
            sig = inspect.signature(fn)
        except (TypeError, ValueError):
            continue
        properties: dict[str, Any] = {}
        required: list[str] = []
        for param_name, param in sig.parameters.items():
            if param.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
                continue
            prop = _annotation_to_json_schema(param.annotation, param.default)
            properties[param_name] = prop
            if param.default is inspect.Parameter.empty:
                required.append(param_name)
        doc = inspect.getdoc(fn) or f"Execute Saber tool {name}."
        first_line = " ".join(doc.splitlines()).strip()[:300]
        schemas.append(
            {
                "type": "function",
                "function": {
                    "name": name,
                    "description": first_line,
                    "parameters": {
                        "type": "object",
                        "properties": properties,
                        "required": required,
                    },
                },
            }
        )
    return schemas


def _estimate_token_count(prompt: str, output: str) -> int:
    prompt_toks = max(16, estimate_bilingual_tokens(prompt) + 20)
    out_toks = max(12, estimate_bilingual_tokens(output) + 10)
    return prompt_toks + out_toks


def _pick_scope(prompt: str, default_scope: str = "demo") -> str:
    match = _SCOPE_RE.search(prompt)
    if match:
        return match.group(1).strip()
    return default_scope


def _pick_project_hint(prompt: str) -> str:
    match = _PROJECT_HINT_RE.search(prompt)
    if match:
        return match.group(1).strip()
    return "relay-sample"


def _extract_candidate_agents(
    roster_result: dict[str, Any] | None, *, actor: str = "saber"
) -> list[str]:
    if not isinstance(roster_result, dict):
        return []
    members = roster_result.get("members") or []
    online_agents: list[str] = []
    other_agents: list[str] = []
    for member in members:
        if not isinstance(member, dict):
            continue
        mid = str(member.get("id") or "").strip()
        role = str(member.get("role") or "agent").strip()
        if not mid or mid == actor or role != "agent":
            continue
        if member.get("recent") or member.get("online"):
            online_agents.append(mid)
        else:
            other_agents.append(mid)
    return online_agents + other_agents


def _extract_explicit_id(prompt: str, prefix_hint: str) -> str:
    pattern = re.compile(
        rf"(?:{prefix_hint})\s*[:：=#]?\s*([a-zA-Z0-9_-]{{6,64}})",
        re.IGNORECASE,
    )
    match = pattern.search(prompt)
    if match:
        return match.group(1).strip()
    return ""


def _match_target_agent(prompt: str, candidates: list[str]) -> str:
    """Resolve target agent dynamically from live roster candidates (including codex-peer & auto-discovered CLIs)."""
    lowered_map = {c.lower(): c for c in candidates if c}
    explicit = _EXPLICIT_TARGET_RE.search(prompt)
    explicit_id = explicit.group(1).lower() if explicit else ""
    if explicit_id and explicit_id in lowered_map:
        return lowered_map[explicit_id]

    # Longest-first exact boundary match against the live roster (so `codex-peer` beats `codex`).
    for cand in sorted(candidates, key=len, reverse=True):
        pat = re.compile(rf"(?<![a-zA-Z0-9_-]){re.escape(cand)}(?![a-zA-Z0-9_-])", re.IGNORECASE)
        if pat.search(prompt):
            return cand

    if explicit_id and not candidates:
        return explicit_id
    if candidates:
        return candidates[0]
    return explicit_id or "backend"


def _match_peer_node(
    prompt: str,
    roster_res: dict[str, Any] | None,
    *,
    self_node_id: str = "",
) -> dict[str, Any] | None:
    if not isinstance(roster_res, dict):
        return None
    nodes = [
        n for n in (roster_res.get("nodes") or [])
        if isinstance(n, dict) and n.get("node_id") and n.get("node_id") != self_node_id
    ]
    if not nodes:
        return None
    # 1. Explicit node_id match
    for node in sorted(nodes, key=lambda item: len(str(item.get("node_id", ""))), reverse=True):
        nid = str(node["node_id"])
        pat = re.compile(rf"(?<![a-zA-Z0-9._-]){re.escape(nid)}(?![a-zA-Z0-9._-])", re.IGNORECASE)
        if pat.search(prompt):
            return node
    # 2. Explicit `节点 <id>` match
    explicit = _NODE_TARGET_RE.search(prompt)
    if explicit:
        want = explicit.group(1).lower()
        for node in nodes:
            if str(node["node_id"]).lower() == want or str(node.get("form_id", "")).lower() == want:
                return node
    # 3. Form Chinese name or display name match (only for non-local spoke nodes)
    for node in nodes:
        if node.get("role") == "hub":
            continue
        for label in (node.get("form_name"), node.get("display_name")):
            text = str(label or "").strip()
            if len(text) >= 2 and text in prompt:
                return node
    return None


def _should_dispatch_fallback_plan(prompt: str, candidates: list[str]) -> bool:
    """Only dispatch a real Relay task in deterministic fallback when prompt expresses explicit dispatch intent."""
    text = str(prompt or "").strip()
    if not text:
        return False
    if _READONLY_STATUS_RE.search(text):
        return False
    explicit = _EXPLICIT_TARGET_RE.search(text)
    has_explicit_candidate = bool(
        explicit and any(c.lower() == explicit.group(1).lower() for c in candidates)
    )
    if _QUESTION_ONLY_RE.search(text) and not has_explicit_candidate:
        return False
    if _DISPATCH_HINT_RE.search(text):
        return True
    return has_explicit_candidate


def _decide_fallback_action(
    prompt: str,
    *,
    scope: str,
    candidates: list[str],
    peer_node: dict[str, Any] | None,
    available_tools: set[str] | dict[str, Any],
    called_tools: set[str],
) -> tuple[str, dict[str, Any]] | None:
    """Shared deterministic fallback intent router used by both NativeCoordinatorEngine and DeterministicCoordinatorLlm."""
    if (
        peer_node is not None
        and "delegate_to_peer_saber" in available_tools
        and "delegate_to_peer_saber" not in called_tools
    ):
        return (
            "delegate_to_peer_saber",
            {
                "node_id": str(peer_node["node_id"]),
                "prompt": prompt[:1500],
                "scope": scope,
            },
        )
    if "delegate_to_peer_saber" in called_tools:
        return None
    if _VERIFY_RE.search(prompt) and "verify_and_accept_task" in available_tools:
        if "verify_and_accept_task" not in called_tools:
            task_id = _extract_explicit_id(prompt, r"task(?:_id)?|任务")
            verdict = "disputed" if any(k in prompt.lower() for k in ("争议", "驳回", "disput")) else "verified"
            if task_id:
                return (
                    "verify_and_accept_task",
                    {
                        "task_id": task_id,
                        "verdict": verdict,
                        "note": f"Saber 第三方核验结论：{verdict}",
                    },
                )
        return None
    if _ARBITRATE_RE.search(prompt) and "issue_arbitration_ruling" in available_tools:
        if "issue_arbitration_ruling" not in called_tools:
            rt_id = _extract_explicit_id(prompt, r"roundtable(?:_id)?|圆桌")
            if rt_id:
                next_speaker = candidates[0] if candidates else ""
                return (
                    "issue_arbitration_ruling",
                    {
                        "roundtable_id": rt_id,
                        "ruling_text": f"Saber 仲裁意见：基于当前证据与约束，建议先收敛方案并按最小改动验证（指令：{prompt[:140]}）。",
                        "next_speaker": next_speaker,
                    },
                )
        return None
    if _ROUNDTABLE_RE.search(prompt) and "convene_roundtable" in available_tools:
        if "convene_roundtable" not in called_tools:
            participants = candidates[:3] if candidates else ["backend", "expert"]
            return (
                "convene_roundtable",
                {
                    "topic": prompt[:240],
                    "participants": participants,
                    "scope": scope,
                    "mode": "autonomous",
                },
            )
        return None
    if (
        "create_and_dispatch_plan" in available_tools
        and "create_and_dispatch_plan" not in called_tools
        and _should_dispatch_fallback_plan(prompt, candidates)
    ):
        target_agent = _match_target_agent(prompt, candidates)
        return (
            "create_and_dispatch_plan",
            {
                "title": f"Saber 统筹：{prompt[:60]}",
                "target_agent": target_agent,
                "goal": prompt[:800],
                "scope": scope,
                "project_hint": _pick_project_hint(prompt),
                "acceptance": "返回只读调研结论与校验摘要，由 Saber 第三方核验签收",
            },
        )
    return None


def _read_http_error_detail(exc: HTTPError, *, max_bytes: int = 1024) -> str:
    """Safely extract a short sanitized detail string from a gateway HTTPError."""
    detail = ""
    try:
        raw = exc.read(max_bytes)
        text = raw.decode("utf-8", errors="replace").strip() if raw else ""
        if text:
            try:
                parsed = json.loads(text)
            except ValueError:
                parsed = None
            if isinstance(parsed, dict):
                err_obj = parsed.get("error")
                if isinstance(err_obj, dict):
                    detail = str(err_obj.get("message") or err_obj.get("detail") or err_obj.get("code") or "").strip()
                elif isinstance(err_obj, str):
                    detail = err_obj.strip()
                if not detail:
                    detail = str(parsed.get("detail") or parsed.get("message") or "").strip()
            else:
                detail = text
    except Exception:
        detail = ""
    if not detail:
        detail = str(getattr(exc, "reason", "") or "").strip()
    return redact_text_for_audit(detail, max_chars=220) if detail else ""


def build_memory_fact(prompt: str, results: dict[str, list[dict[str, Any]]]) -> str:
    if "create_and_dispatch_plan" in results:
        res = results["create_and_dispatch_plan"][-1]
        return (
            f"统筹指令「{prompt[:80]}」已建帖 {res.get('thread_id', '')} "
            f"并派发任务 {res.get('task_id', '')} 给 {res.get('target_agent', '')}。"
        )
    if "convene_roundtable" in results:
        res = results["convene_roundtable"][-1]
        return (
            f"已为议题「{prompt[:80]}」召集圆桌 {res.get('roundtable_id', '')}，"
            f"参会成员：{', '.join(res.get('participants', []))}。"
        )
    if "issue_arbitration_ruling" in results:
        res = results["issue_arbitration_ruling"][-1]
        return f"已对圆桌 {res.get('roundtable_id', '')} 记录仲裁裁决：{prompt[:80]}。"
    if "verify_and_accept_task" in results:
        res = results["verify_and_accept_task"][-1]
        return (
            f"已完成任务 {res.get('task_id', '')} 的第三方核验，"
            f"结论：{res.get('verdict', 'verified')}。"
        )
    if "delegate_to_peer_saber" in results:
        res = results["delegate_to_peer_saber"][-1]
        return (
            f"已将跨节点指令「{prompt[:80]}」委派给远端 Saber 节点 {res.get('node_id', '')} "
            f"（模式：{res.get('mode', 'hub-proxy')}，状态：{res.get('status', 'ok')}）。"
        )
    return f"已完成统筹巡检：{prompt[:80]}。"


def build_executive_summary(
    prompt: str,
    roster_res: dict[str, Any],
    results: dict[str, list[dict[str, Any]]],
    *,
    form_name: str = "圣光骑士",
    history_messages: Sequence[dict[str, str]] | None = None,
) -> str:
    lines: list[str] = []
    valid_history = [
        m
        for m in (history_messages or ())
        if isinstance(m, dict) and str(m.get("content") or "").strip()
    ]
    if valid_history:
        recent_user = [
            str(m.get("content") or "").strip()
            for m in valid_history
            if str(m.get("role") or "").strip().lower() == "user"
        ]
        snippet = (recent_user[-1] if recent_user else str(valid_history[-1].get("content") or "").strip())[:100]
        lines.append(
            f"已承接本会话前文上下文（{len(valid_history)} 条历史消息，最近轮次：「{snippet}」）。"
        )

    mem_res = (results.get("recall_memories") or [{}])[-1]
    recalled = mem_res.get("memories") or []
    if recalled:
        lines.append(f"已召回 {len(recalled)} 条相关长期记忆作为决策上下文。")

    members = roster_res.get("members") or []
    agent_names = [
        str(m.get("id"))
        for m in members
        if isinstance(m, dict) and m.get("role") == "agent"
    ]
    threads = roster_res.get("threads") or []
    lines.append(
        f"已巡检协作台：可见 {len(agent_names)} 位 Agent 成员（{', '.join(agent_names[:5]) or '无'}），"
        f"近期帖子 {len(threads)} 条。"
    )

    if "create_and_dispatch_plan" in results:
        res = results["create_and_dispatch_plan"][-1]
        if res.get("ok"):
            lines.append(
                f"已统筹建帖（`{res.get('thread_id')}`）并向 `{res.get('target_agent')}` "
                f"派发只读规划任务（`{res.get('task_id')}`，action=`{res.get('action')}`，"
                f"验收人=`saber`），后续交付将由 Saber 自动第三方核验。"
            )
        else:
            lines.append(f"统筹派发未成功：{res.get('error', '中继暂不可达')}。")

    if "convene_roundtable" in results:
        res = results["convene_roundtable"][-1]
        if res.get("ok"):
            lines.append(
                f"已召集多方圆桌（`{res.get('roundtable_id')}`），"
                f"参会成员：{', '.join(res.get('participants', []))}，由 Saber 担任 Facilitator。"
            )
        else:
            lines.append(f"圆桌召集未成功：{res.get('error', '中继暂不可达')}。")

    if "issue_arbitration_ruling" in results:
        res = results["issue_arbitration_ruling"][-1]
        if res.get("ok"):
            lines.append(
                f"已向圆桌（`{res.get('roundtable_id')}`）落账仲裁裁决（stance=`arbitration`）。"
            )
        else:
            lines.append(f"仲裁记录未成功：{res.get('error', '中继暂不可达')}。")

    if "verify_and_accept_task" in results:
        res = results["verify_and_accept_task"][-1]
        if res.get("ok"):
            lines.append(
                f"已完成任务 `{res.get('task_id')}` 第三方验收（结论：`{res.get('verdict')}`）。"
            )
        else:
            lines.append(f"第三方验收未成功：{res.get('error', '中继暂不可达')}。")

    if "delegate_to_peer_saber" in results:
        res = results["delegate_to_peer_saber"][-1]
        if res.get("ok"):
            lines.append(
                f"已跨节点委派给 `{res.get('node_id')}`（路由：{res.get('mode', 'hub-proxy')}，"
                f"状态：{res.get('status', 'replied')}）。"
            )
        else:
            lines.append(f"跨节点委派未成功：{res.get('error', '目标节点暂不可达')}。")

    if not any(
        k in results
        for k in (
            "create_and_dispatch_plan",
            "convene_roundtable",
            "issue_arbitration_ruling",
            "verify_and_accept_task",
            "delegate_to_peer_saber",
        )
    ):
        if _CONVERSATIONAL_RE.search(prompt):
            online_agents = [
                str(m.get("name") or m.get("id"))
                for m in members
                if isinstance(m, dict) and m.get("role") == "agent" and m.get("recent")
            ]
            conv_lines = [
                f"你好，我是 **Saber 统筹官**（Avalon 独立第三方个人协调中枢，当前形态：`{form_name}`）。",
                "",
                "我现在可以帮你做这几件事：",
                "1. **跨 Agent 派单与验收**：告诉我目标与负责成员（例如「派 backend 调研 XXX 方案」），我会自动建帖派发只读规划任务，并在交付完成后做第三方自动核验签收。",
                "2. **召集与主持多方圆桌**：例如「召集圆桌评审 XXX 架构」，我可担任 Facilitator 组织最多 32 位 Agent 辩论、落账仲裁意见并生成执行清单。",
                "3. **跨设备多 Saber 联邦委派**：通过 A2A v1.0 向其他电脑上的 Saber 节点（如 Windows 星海旅人）协同委派任务。",
                "4. **长期记忆与巡检守护**：记录你的偏好与核心记忆（支持 SQLite FTS5 检索）、加载本机 `SKILL.md` 技能，并每 30 分钟执行一次只读离线/额度巡检。",
                "5. **红线守卫**：涉及 `master` 合并、对外发布、不可逆写入或预算上限时，自动拦截并交由机主拍板。",
                "",
                f"当前星环在线成员（{len(online_agents)} 位）：{('、'.join(online_agents)) if online_agents else '暂无'}。",
            ]
            if valid_history:
                conv_lines.append(lines[0])
            conv_lines.append(
                "提示：当前模型网关（`:8771`）尚未启用，我正运行在「规则统筹兜底模式」；启用模型网关后即可切换为完整大模型自由推理对话。"
            )
            return "\n".join(conv_lines)
        lines.append(f"当前指令「{prompt[:80]}」已完成只读巡检，未触发额外写操作。")

    return "\n".join(lines)


class NativeCoordinatorEngine:
    """Zero-dependency stdlib coordinator driving Saber multi-step tool_calls loop + OpenAI gateway."""

    def __init__(
        self,
        *,
        model: str = "smart-pool",
        gateway_url: str = "http://127.0.0.1:8771/v1",
        actor: str = "saber",
        default_scope: str = "demo",
        node_id: str = "",
        api_key_env: str = "RELAYDESK_MODEL_KEY",
        timeout_s: float = 20.0,
        prefer_gateway: bool = True,
        max_llm_calls: int = 10,
    ) -> None:
        self.model = model
        self.gateway_url = gateway_url
        self.actor = actor
        self.default_scope = default_scope
        self.node_id = node_id
        self.api_key_env = api_key_env
        self.timeout_s = float(timeout_s)
        self.prefer_gateway = bool(prefer_gateway)
        self.max_llm_calls = max(1, min(int(max_llm_calls or 10), 50))
        self._active_mode = "fallback"

    @property
    def active_mode(self) -> str:
        return self._active_mode

    def _gateway_health_url(self) -> str:
        parsed = urlsplit(self.gateway_url)
        return f"{parsed.scheme}://{parsed.netloc}/healthz"

    def _read_api_key(self) -> str:
        if not self.api_key_env:
            return ""
        return os.environ.get(self.api_key_env, "").strip()

    def probe_gateway(self, *, timeout_s: float = 0.8) -> bool:
        """Probe Avalon Model Gateway reachability on loopback without leaking credentials."""
        if not self.prefer_gateway:
            self._active_mode = "fallback"
            return False
        opener = build_opener(ProxyHandler({}))
        headers = {"X-Avalon-Agent": self.actor}
        api_key = self._read_api_key()
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        for url in (self._gateway_health_url(), f"{self.gateway_url.rstrip('/')}/models"):
            req = Request(url, headers=headers, method="GET")
            try:
                with opener.open(req, timeout=timeout_s) as resp:
                    if 200 <= getattr(resp, "status", 200) < 300:
                        self._active_mode = "gateway"
                        return True
            except HTTPError as exc:
                if exc.code in {401, 403, 429}:
                    self._active_mode = "gateway"
                    return True
                continue
            except (URLError, OSError, TimeoutError):
                continue
        self._active_mode = "fallback"
        return False

    def _post_gateway_completions(
        self,
        messages: list[dict[str, Any]],
        tools_schema: list[dict[str, Any]],
    ) -> dict[str, Any]:
        url = f"{self.gateway_url.rstrip('/')}/chat/completions"
        api_key = self._read_api_key() or "avalon-local-loopback"
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "X-Avalon-Agent": self.actor,
            "Authorization": f"Bearer {api_key}",
        }
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "stream": False,
        }
        if tools_schema:
            payload["tools"] = tools_schema
            payload["tool_choice"] = "auto"
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        opener = build_opener(ProxyHandler({}))
        req = Request(url, data=body, headers=headers, method="POST")
        with opener.open(req, timeout=self.timeout_s) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
        parsed = json.loads(raw) if raw.strip() else {}
        return parsed if isinstance(parsed, dict) else {}

    @staticmethod
    def _build_initial_messages(
        prompt: str,
        system_instruction: str,
        history_messages: Sequence[dict[str, str]] | None = None,
    ) -> list[dict[str, Any]]:
        messages: list[dict[str, Any]] = []
        if system_instruction:
            messages.append({"role": "system", "content": system_instruction})
        if history_messages:
            for item in history_messages:
                if not isinstance(item, dict):
                    continue
                role = str(item.get("role") or "").strip().lower()
                text = str(item.get("content") or "").strip()
                if role in {"user", "assistant"} and text:
                    messages.append({"role": role, "content": text})
        messages.append({"role": "user", "content": prompt})
        return messages

    @staticmethod
    def _parse_tool_call(raw_tc: Any, idx: int) -> tuple[str, str, dict[str, Any], str | None, dict[str, Any]]:
        tc = raw_tc if isinstance(raw_tc, dict) else {}
        call_id = str(tc.get("id") or f"call_{uuid.uuid4().hex[:10]}_{idx}")
        fn_obj = tc.get("function") if isinstance(tc.get("function"), dict) else {}
        fn_name = str(fn_obj.get("name") or tc.get("name") or "").strip()
        raw_args = fn_obj.get("arguments") if "arguments" in fn_obj else tc.get("arguments")
        parse_err: str | None = None
        parsed_args: dict[str, Any] = {}
        if isinstance(raw_args, dict):
            parsed_args = dict(raw_args)
            args_str = json.dumps(parsed_args, ensure_ascii=False)
        elif isinstance(raw_args, str):
            args_str = raw_args
            stripped = raw_args.strip()
            if stripped:
                try:
                    loaded = json.loads(stripped)
                    if isinstance(loaded, dict):
                        parsed_args = loaded
                    else:
                        parse_err = "Tool arguments JSON must be an object"
                except ValueError as exc:
                    parse_err = f"Invalid tool arguments JSON: {exc}"
        elif raw_args is None:
            args_str = "{}"
        else:
            args_str = "{}"
            parse_err = "Unsupported tool arguments type"
        normalized = {
            "id": call_id,
            "type": "function",
            "function": {"name": fn_name, "arguments": args_str},
        }
        return call_id, fn_name, parsed_args, parse_err, normalized

    @staticmethod
    def _record_step_usage(
        data: dict[str, Any],
        messages: list[dict[str, Any]],
        output_text: str,
    ) -> int:
        """Record ONLY genuine API usage tokens (never fabricate fake estimates for daily budget)."""
        del messages, output_text
        usage = data.get("usage") if isinstance(data, dict) else None
        p_tok = 0
        c_tok = 0
        tot = 0
        if isinstance(usage, dict):
            raw_p = usage.get("prompt_tokens")
            raw_c = usage.get("completion_tokens")
            raw_t = usage.get("total_tokens")
            if isinstance(raw_p, int) and not isinstance(raw_p, bool) and raw_p > 0:
                p_tok = raw_p
            if isinstance(raw_c, int) and not isinstance(raw_c, bool) and raw_c > 0:
                c_tok = raw_c
            if isinstance(raw_t, int) and not isinstance(raw_t, bool) and raw_t > 0:
                tot = raw_t
            if tot <= 0 and (p_tok + c_tok) > 0:
                tot = p_tok + c_tok
        col = ACTIVE_COLLECTOR.get()
        if col is not None:
            col.llm_calls += 1
            if tot > 0:
                col.add_usage(
                    prompt_tokens=p_tok,
                    completion_tokens=c_tok,
                    total_tokens=tot,
                    estimated=False,
                )
        return tot

    @staticmethod
    def _format_tool_content(res: Any) -> str:
        raw = json.dumps(res, ensure_ascii=False, default=str)
        if len(raw) > 12_000:
            return raw[:11_980] + "...[truncated]"
        return raw

    @staticmethod
    def _record_invalid_tool_call(
        fn_name: str,
        *,
        error_code: str,
        error_msg: str,
        parsed_args: dict[str, Any],
    ) -> dict[str, Any]:
        """Audit & count malformed/unknown tool calls so they cannot bypass error breakers or audit chains."""
        safe_name = str(fn_name or "unknown_tool").strip()[:128] or "unknown_tool"
        started_at = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        col = ACTIVE_COLLECTOR.get()
        fw = ACTIVE_FIREWALL.get()
        if fw is not None:
            try:
                fw.record_execution_result(
                    safe_name,
                    ok=False,
                    duration_ms=0,
                    args=(),
                    kwargs=parsed_args,
                    reason=f"{error_code}: {error_msg}",
                )
            except GuardrailCircuitBreakerError as cb_exc:
                if col is not None:
                    col.circuit_broken = True
                    col.circuit_break_reason = cb_exc.message
                raise ToolCircuitBreakerError(cb_exc.error_code, cb_exc.message) from cb_exc
        if col is not None:
            col.record(safe_name, False, {"error_code": error_code, "error": error_msg})
            col.record_trace_step(
                tool=safe_name,
                ok=False,
                decision="deny" if error_code == "unknown_tool" else "allow",
                duration_ms=0,
                started_at=started_at,
                args_summary=json.dumps(parsed_args, ensure_ascii=False, default=str)[:240],
                error=error_msg,
            )
        return {"ok": False, "error_code": error_code, "error": error_msg}

    def _handle_gateway_exception(
        self,
        exc: Exception,
        *,
        executed_any_tool: bool,
        total_tokens: int,
    ) -> tuple[str, int] | None:
        """Handle gateway transport/HTTP errors without silently swallowing 401/403/429 auth/rate errors."""
        if isinstance(exc, HTTPError) and exc.code in {401, 403, 429}:
            detail = _read_http_error_detail(exc)
            detail_part = f"（{detail}）" if detail else ""
            logger.warning(
                "Avalon Model Gateway returned HTTP %s%s in native-lite.",
                exc.code,
                detail_part,
            )
            self._active_mode = "gateway"
            if executed_any_tool:
                return (
                    f"模型网关在工具执行后返回 HTTP {exc.code}{detail_part}，已保留已完成的工具执行进度并中止后续推理。",
                    total_tokens,
                )
            return (
                f"模型网关鉴权或限流拒绝请求（HTTP {exc.code}{detail_part}），未静默降级为离线兜底。请检查模型网关令牌、权限或配额配置。",
                total_tokens,
            )
        if executed_any_tool:
            return (
                f"模型网关在多步工具调用期间中断（{type(exc).__name__}），为避免重复派单已安全收口。",
                total_tokens,
            )
        logger.info(
            "Avalon Model Gateway unreachable in native-lite (%s); falling back to deterministic coordinator.",
            type(exc).__name__,
        )
        self._active_mode = "fallback"
        return None

    def _extract_gateway_step(
        self,
        data: dict[str, Any],
        messages: list[dict[str, Any]],
        *,
        executed_any_tool: bool,
        total_tokens: int,
    ) -> tuple[Any, int, str, list[dict[str, Any]], list[tuple[str, str, dict[str, Any], str | None]]]:
        """Parse one OpenAI chat completion step shared by sync and async gateway loops."""
        choices = data.get("choices") if isinstance(data, dict) else None
        if not isinstance(choices, list) or not choices:
            done = ("已完成多步工具调用，但模型未返回额外总结。", total_tokens) if executed_any_tool else None
            return done, total_tokens, "", [], []
        msg = choices[0].get("message") if isinstance(choices[0], dict) else None
        if not isinstance(msg, dict):
            done = ("已完成多步工具调用，但模型返回空消息。", total_tokens) if executed_any_tool else None
            return done, total_tokens, "", [], []

        content = str(msg.get("content") or "").strip()
        raw_tool_calls = msg.get("tool_calls")
        tool_calls = raw_tool_calls if isinstance(raw_tool_calls, list) and raw_tool_calls else []
        if len(tool_calls) > MAX_TOOL_CALLS_PER_STEP:
            logger.warning(
                "Gateway step returned %d tool_calls; truncating to MAX_TOOL_CALLS_PER_STEP=%d.",
                len(tool_calls),
                MAX_TOOL_CALLS_PER_STEP,
            )
            tool_calls = tool_calls[:MAX_TOOL_CALLS_PER_STEP]
        step_toks = self._record_step_usage(
            data,
            messages,
            content or json.dumps(tool_calls, ensure_ascii=False, default=str),
        )
        new_total = total_tokens + step_toks
        self._active_mode = "gateway"

        if not tool_calls:
            if content:
                return (content, new_total), new_total, content, [], []
            if executed_any_tool:
                return ("已完成本轮多步工具调用与统筹处理。", new_total), new_total, "", [], []
            return None, new_total, "", [], []

        normalized_calls: list[dict[str, Any]] = []
        parsed_calls: list[tuple[str, str, dict[str, Any], str | None]] = []
        for idx, raw_tc in enumerate(tool_calls):
            cid, fname, fargs, perr, norm = self._parse_tool_call(raw_tc, idx)
            normalized_calls.append(norm)
            parsed_calls.append((cid, fname, fargs, perr))
        return _STEP_CONTINUE, new_total, content, normalized_calls, parsed_calls

    @staticmethod
    def _check_human_gate_reply(
        fn_name: str,
        tool_res: Any,
        total_tokens: int,
    ) -> tuple[str, int] | None:
        if isinstance(tool_res, dict) and (
            tool_res.get("human_gate_required")
            or tool_res.get("status") == "awaiting_human_gate"
            or fn_name == "request_human_gate"
        ):
            reason = str(tool_res.get("error") or tool_res.get("reason") or "触发机主宪章红线")
            return (
                f"已拦截高风险工具调用 `{fn_name}`：{reason}。本次统筹运行已置为「待机主拍板（awaiting_human_gate）」。",
                total_tokens,
            )
        return None

    def _call_gateway_chat(
        self,
        prompt: str,
        system_instruction: str,
        *,
        history_messages: Sequence[dict[str, str]] | None = None,
        tools_by_name: dict[str, Callable[..., Any]] | None = None,
        max_llm_calls: int | None = None,
    ) -> tuple[str, int] | None:
        """Execute a bounded OpenAI-compatible multi-step ``tool_calls`` loop synchronously."""
        messages = self._build_initial_messages(prompt, system_instruction, history_messages)
        tools_schema = build_openai_tools_schema(tools_by_name)
        total_tokens = 0
        executed_any_tool = False
        eff_max_calls = self.max_llm_calls
        if max_llm_calls is not None and int(max_llm_calls) > 0:
            eff_max_calls = min(eff_max_calls, int(max_llm_calls))

        for _step in range(eff_max_calls):
            try:
                data = self._post_gateway_completions(messages, tools_schema)
            except (HTTPError, URLError, OSError, TimeoutError, ValueError) as exc:
                return self._handle_gateway_exception(
                    exc, executed_any_tool=executed_any_tool, total_tokens=total_tokens
                )

            step_state, total_tokens, content, normalized_calls, parsed_calls = self._extract_gateway_step(
                data, messages, executed_any_tool=executed_any_tool, total_tokens=total_tokens
            )
            if step_state is not _STEP_CONTINUE:
                return step_state

            messages.append(
                {
                    "role": "assistant",
                    "content": content if content else None,
                    "tool_calls": normalized_calls,
                }
            )

            for call_id, fn_name, parsed_args, parse_err in parsed_calls:
                executed_any_tool = True
                if parse_err:
                    tool_res = self._record_invalid_tool_call(
                        fn_name, error_code="invalid_arguments", error_msg=parse_err, parsed_args=parsed_args
                    )
                elif not tools_by_name or fn_name not in tools_by_name:
                    tool_res = self._record_invalid_tool_call(
                        fn_name,
                        error_code="unknown_tool",
                        error_msg=f"未注册的工具：{fn_name}",
                        parsed_args=parsed_args,
                    )
                else:
                    fn = tools_by_name[fn_name]
                    try:
                        raw_out = fn(**parsed_args)
                        tool_res = raw_out if isinstance(raw_out, dict) else {"ok": True, "result": raw_out}
                    except TypeError as exc:
                        tool_res = self._record_invalid_tool_call(
                            fn_name,
                            error_code="invalid_arguments",
                            error_msg=f"工具参数错误：{exc}",
                            parsed_args=parsed_args,
                        )

                gate_reply = self._check_human_gate_reply(fn_name, tool_res, total_tokens)
                if gate_reply is not None:
                    return gate_reply

                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call_id,
                        "name": fn_name,
                        "content": self._format_tool_content(tool_res),
                    }
                )

        raise ToolCircuitBreakerError(
            "max_llm_calls_exceeded",
            f"单次运行模型推理循环超过上限（{eff_max_calls} 轮），断路器已中止循环",
        )

    async def _call_gateway_chat_async(
        self,
        prompt: str,
        system_instruction: str,
        *,
        history_messages: Sequence[dict[str, str]] | None = None,
        tools_by_name: dict[str, Callable[..., Any]] | None = None,
        async_tools_by_name: dict[str, Callable[..., Any]] | None = None,
        max_llm_calls: int | None = None,
    ) -> tuple[str, int] | None:
        """Async non-blocking OpenAI-compatible multi-step ``tool_calls`` loop for native-lite."""
        schema_source = async_tools_by_name or tools_by_name
        messages = self._build_initial_messages(prompt, system_instruction, history_messages)
        tools_schema = build_openai_tools_schema(schema_source)
        total_tokens = 0
        executed_any_tool = False
        eff_max_calls = self.max_llm_calls
        if max_llm_calls is not None and int(max_llm_calls) > 0:
            eff_max_calls = min(eff_max_calls, int(max_llm_calls))

        for _step in range(eff_max_calls):
            try:
                data = await asyncio.to_thread(self._post_gateway_completions, messages, tools_schema)
            except (HTTPError, URLError, OSError, TimeoutError, ValueError) as exc:
                return self._handle_gateway_exception(
                    exc, executed_any_tool=executed_any_tool, total_tokens=total_tokens
                )

            step_state, total_tokens, content, normalized_calls, parsed_calls = self._extract_gateway_step(
                data, messages, executed_any_tool=executed_any_tool, total_tokens=total_tokens
            )
            if step_state is not _STEP_CONTINUE:
                return step_state

            messages.append(
                {
                    "role": "assistant",
                    "content": content if content else None,
                    "tool_calls": normalized_calls,
                }
            )

            for call_id, fn_name, parsed_args, parse_err in parsed_calls:
                executed_any_tool = True
                if parse_err:
                    tool_res = self._record_invalid_tool_call(
                        fn_name, error_code="invalid_arguments", error_msg=parse_err, parsed_args=parsed_args
                    )
                elif async_tools_by_name and fn_name in async_tools_by_name:
                    afn = async_tools_by_name[fn_name]
                    try:
                        if inspect.iscoroutinefunction(afn):
                            raw_out = await afn(**parsed_args)
                        else:
                            raw_out = await asyncio.to_thread(afn, **parsed_args)
                        tool_res = raw_out if isinstance(raw_out, dict) else {"ok": True, "result": raw_out}
                    except TypeError as exc:
                        tool_res = self._record_invalid_tool_call(
                            fn_name,
                            error_code="invalid_arguments",
                            error_msg=f"工具参数错误：{exc}",
                            parsed_args=parsed_args,
                        )
                elif tools_by_name and fn_name in tools_by_name:
                    sfn = tools_by_name[fn_name]
                    try:
                        raw_out = await asyncio.to_thread(sfn, **parsed_args)
                        tool_res = raw_out if isinstance(raw_out, dict) else {"ok": True, "result": raw_out}
                    except TypeError as exc:
                        tool_res = self._record_invalid_tool_call(
                            fn_name,
                            error_code="invalid_arguments",
                            error_msg=f"工具参数错误：{exc}",
                            parsed_args=parsed_args,
                        )
                else:
                    tool_res = self._record_invalid_tool_call(
                        fn_name,
                        error_code="unknown_tool",
                        error_msg=f"未注册的工具：{fn_name}",
                        parsed_args=parsed_args,
                    )

                gate_reply = self._check_human_gate_reply(fn_name, tool_res, total_tokens)
                if gate_reply is not None:
                    return gate_reply

                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call_id,
                        "name": fn_name,
                        "content": self._format_tool_content(tool_res),
                    }
                )

        raise ToolCircuitBreakerError(
            "max_llm_calls_exceeded",
            f"单次运行模型推理循环超过上限（{eff_max_calls} 轮），断路器已中止循环",
        )

    async def execute_turn_async(
        self,
        prompt: str,
        *,
        scope: str | None = None,
        tools_by_name: dict[str, Callable[..., Any]],
        async_tools_by_name: dict[str, Callable[..., Any]] | None = None,
        system_instruction: str = "",
        form_name: str = "圣光骑士",
        history_messages: Sequence[dict[str, str]] | None = None,
        max_llm_calls: int | None = None,
    ) -> tuple[str, int]:
        """Async native-lite turn: redline gate -> async bounded gateway loop -> 0-token deterministic fallback."""
        redline = detect_human_redline(prompt)
        if redline:
            return await asyncio.to_thread(
                self.execute_turn,
                prompt,
                scope=scope,
                tools_by_name=tools_by_name,
                system_instruction=system_instruction,
                form_name=form_name,
                history_messages=history_messages,
                max_llm_calls=max_llm_calls,
            )

        if self.prefer_gateway and await asyncio.to_thread(self.probe_gateway):
            gw_out = await self._call_gateway_chat_async(
                prompt,
                system_instruction,
                history_messages=history_messages,
                tools_by_name=tools_by_name,
                async_tools_by_name=async_tools_by_name,
                max_llm_calls=max_llm_calls,
            )
            if gw_out is not None:
                return gw_out

        # Offline deterministic fallback costs strictly 0 LLM tokens.
        return await asyncio.to_thread(
            self._execute_deterministic_fallback,
            prompt,
            scope=scope,
            tools_by_name=tools_by_name,
            form_name=form_name,
            history_messages=history_messages,
        )

    def _execute_deterministic_fallback(
        self,
        prompt: str,
        *,
        scope: str | None = None,
        tools_by_name: dict[str, Callable[..., Any]],
        form_name: str = "圣光骑士",
        history_messages: Sequence[dict[str, str]] | None = None,
    ) -> tuple[str, int]:
        """Deterministic offline rule coordinator: strictly 0 tokens billed and zero memory flooding."""
        eff_scope = _pick_scope(prompt, scope or self.default_scope)
        results: dict[str, list[dict[str, Any]]] = {}
        called: set[str] = set()
        self._active_mode = "fallback"

        def _invoke(tool_name: str, **kwargs: Any) -> dict[str, Any]:
            fn = tools_by_name[tool_name]
            if not getattr(fn, "_saber_guarded", False):
                fw = ACTIVE_FIREWALL.get()
                if fw is not None:
                    dec = fw.evaluate(tool_name, (), kwargs)
                    if not dec.allowed:
                        if dec.decision == "circuit_broken":
                            raise ToolCircuitBreakerError(dec.code or "circuit_broken", dec.reason)
                        return dec.to_tool_error(tool_name)
                else:
                    guard = ACTIVE_TOOL_GUARD.get()
                    if guard is not None:
                        guard.check_and_record(tool_name, (), kwargs)
            called.add(tool_name)
            raw_res = fn(**kwargs)
            res_dict = raw_res if isinstance(raw_res, dict) else {"result": raw_res}
            results.setdefault(tool_name, []).append(res_dict)
            return res_dict

        roster_res: dict[str, Any] = {}
        if "inspect_roster_and_threads" in tools_by_name:
            roster_res = _invoke("inspect_roster_and_threads", scope=eff_scope)

        candidates = _extract_candidate_agents(roster_res, actor=self.actor)
        peer_node = _match_peer_node(prompt, roster_res, self_node_id=self.node_id)

        action = _decide_fallback_action(
            prompt,
            scope=eff_scope,
            candidates=candidates,
            peer_node=peer_node,
            available_tools=tools_by_name,
            called_tools=called,
        )
        if action is not None:
            action_name, action_kwargs = action
            _invoke(action_name, **action_kwargs)

        summary = build_executive_summary(
            prompt,
            roster_res,
            results,
            form_name=form_name,
            history_messages=history_messages,
        )
        # Offline deterministic fallback uses ZERO LLM API calls -> strictly 0 tokens!
        return summary, 0

    def execute_turn(
        self,
        prompt: str,
        *,
        scope: str | None = None,
        tools_by_name: dict[str, Callable[..., Any]],
        system_instruction: str = "",
        form_name: str = "圣光骑士",
        history_messages: Sequence[dict[str, str]] | None = None,
        max_llm_calls: int | None = None,
    ) -> tuple[str, int]:
        """Run constitutional redline check + bounded gateway tool loop or 0-token deterministic fallback."""
        # 1. Constitutional human redline check ALWAYS runs before any external or write call (0 tokens).
        redline = detect_human_redline(prompt)
        if redline:
            if "request_human_gate" in tools_by_name:
                tools_by_name["request_human_gate"](
                    reason=f"触发机主宪章红线（{redline}），必须由机主显式确认后才能执行。",
                    proposed_action=prompt[:300],
                )
            summary = (
                f"已拦截红线指令（`{redline}`），未自动执行任何不可逆操作。"
                f"本次统筹运行已置为「待机主拍板（awaiting_human_gate）」，"
                f"待机主复核后决定是否放行：{prompt[:120]}"
            )
            return summary, 0

        # 2. If Avalon Model Gateway is enabled & reachable, run bounded multi-step tool_calls loop.
        if self.prefer_gateway and self.probe_gateway():
            gw_out = self._call_gateway_chat(
                prompt,
                system_instruction,
                history_messages=history_messages,
                tools_by_name=tools_by_name,
                max_llm_calls=max_llm_calls,
            )
            if gw_out is not None:
                return gw_out

        # 3. Zero-token deterministic offline coordinator.
        return self._execute_deterministic_fallback(
            prompt,
            scope=scope,
            tools_by_name=tools_by_name,
            form_name=form_name,
            history_messages=history_messages,
        )


class DeterministicCoordinatorLlm(NativeCoordinatorEngine):
    """Zero-dependency 0-token deterministic coordinator (native-lite)."""

    def __init__(
        self,
        *,
        model: str = "saber-deterministic-v1",
        actor: str = "saber",
        default_scope: str = "demo",
        node_id: str = "",
    ) -> None:
        super().__init__(
            model=model,
            actor=actor,
            default_scope=default_scope,
            node_id=node_id,
            prefer_gateway=False,
        )

    @staticmethod
    def _build_memory_fact(prompt: str, results: dict[str, list[dict[str, Any]]]) -> str:
        return build_memory_fact(prompt, results)

    @staticmethod
    def _build_executive_summary(
        prompt: str,
        roster_res: dict[str, Any],
        results: dict[str, list[dict[str, Any]]],
    ) -> str:
        return build_executive_summary(prompt, roster_res, results)


class AvalonGatewayLlm(NativeCoordinatorEngine):
    """Zero-dependency gateway + 0-token deterministic fallback adapter (native-lite)."""

    def __init__(
        self,
        *,
        model: str = "smart-pool",
        gateway_url: str = "http://127.0.0.1:8771/v1",
        actor: str = "saber",
        api_key_env: str = "RELAYDESK_MODEL_KEY",
        timeout_s: float = 20.0,
        prefer_gateway: bool = True,
        fallback_llm: NativeCoordinatorEngine | None = None,
        default_scope: str = "demo",
        node_id: str = "",
    ) -> None:
        eff_scope = getattr(fallback_llm, "default_scope", default_scope)
        eff_node = getattr(fallback_llm, "node_id", node_id)
        super().__init__(
            model=model,
            gateway_url=gateway_url,
            actor=actor,
            default_scope=eff_scope,
            node_id=eff_node,
            api_key_env=api_key_env,
            timeout_s=timeout_s,
            prefer_gateway=prefer_gateway,
        )
        self.fallback_llm = fallback_llm or DeterministicCoordinatorLlm(
            actor=actor,
            default_scope=eff_scope,
            node_id=eff_node,
        )
