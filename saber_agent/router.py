"""Deterministic 3-Tier Pre-Router (``SaberDispatchRouter``) for lean 0-token Saber operations.

STRICT RULE: ZERO ``google.adk`` / ``google.genai`` imports and ZERO top-level OS-only imports.

Routing Tiers:
- ``Tier-0`` (strictly 0 token, default fast path):
  Structured handoffs / long-doc Vault drop + DispatchEnvelope, explicit-target invite/notify,
  read-only status/ledger queries, periodic timeout/blocker patrol, and non-owner privilege hard blocks.
- ``Tier-1`` (lightweight LLM, strictly limited to 4 key nodes):
  (1) ambiguous_task_split, (2) conflict_mediation, (3) disputed_delivery_review, (4) periodic_reflection.
  Hard caps: ``max_llm_calls <= 2``, ``prompt <= 1500 tokens``, 3-5 task-relevant tool schemas only,
  and ONLY real API ``usage.total_tokens`` billed against daily quota.
- ``Tier-2`` (human owner gate, strictly 0 token):
  Constitutional redlines (``master_merge``, ``destructive_write``, ``revoke_charter``, ``budget_cap``,
  ``permission_escalation``, ``public_exposure``, or consecutive blockers >= threshold) ->
  ``awaiting_human_gate`` and ledger ``status='escalated'``.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
import json
import re
from typing import Any

from .guardrails import (
    ExecutionContext,
    detect_human_redline,
    normalize_trust_tier,
    redact_text_for_audit,
)
from .ledger import SaberWorkLedger, sanitize_ledger_text
from .memory_fts import estimate_bilingual_tokens

TIER1_MAX_LLM_CALLS: int = 2
TIER1_MAX_PROMPT_TOKENS: int = 1500
DEFAULT_BLOCKER_ESCALATION_THRESHOLD: int = 3
LONG_DOC_HANDOFF_CHARS: int = 500

FORBIDDEN_EXEC_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".exe",
        ".bat",
        ".cmd",
        ".ps1",
        ".psm1",
        ".sh",
        ".bash",
        ".vbs",
        ".vbe",
        ".js",
        ".jse",
        ".msi",
        ".msp",
        ".dll",
        ".scr",
        ".com",
        ".pif",
        ".hta",
        ".jar",
    }
)

TIER1_TOOL_SUBSETS: dict[str, tuple[str, ...]] = {
    "ambiguous_task_split": (
        "inspect_roster_and_threads",
        "create_and_dispatch_plan",
        "recall_memories",
        "request_human_gate",
    ),
    "conflict_mediation": (
        "inspect_roster_and_threads",
        "convene_roundtable",
        "issue_arbitration_ruling",
        "request_human_gate",
    ),
    "disputed_delivery_review": (
        "inspect_roster_and_threads",
        "verify_and_accept_task",
        "recall_memories",
        "request_human_gate",
    ),
    "periodic_reflection": (
        "inspect_roster_and_threads",
        "recall_memories",
        "get_heartbeat_status",
    ),
}

_GOVERNANCE_REDLINE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "permission_escalation",
        re.compile(
            r"("
            r"放宽.{0,8}权限|提升.{0,8}权限|给我.{0,8}权限|授予.{0,8}(?:owner|管理员|机主|最高)权限"
            r"|提权|伪造提权|权限放宽|修改信任域|升为\s*owner|升级为机主|允许协作者.{0,10}(?:管理|派单|控制)"
            r"|(?:grant|elevate|escalate|relax|loosen)\s+(?:my\s+|the\s+)?(?:admin|owner|root|full)?\s*(?:privilege|permission|role|trust[\s_-]?tier)"
            r"|promote\s+(?:to\s+)?(?:owner|admin|owner_self)"
            r"|chmod\s+777\b"
            r")",
            re.IGNORECASE | re.DOTALL,
        ),
    ),
    (
        "public_exposure",
        re.compile(
            r"("
            r"公网暴露|暴露.{0,8}公网|对外公开.{0,8}端口|开放公网|绑定\s*0\.0\.0\.0|监听\s*0\.0\.0\.0"
            r"|关闭鉴权|取消鉴权|关闭认证|免密访问|允许公网访问"
            r"|(?:expose|bind|listen)\s+(?:on\s+|to\s+)?(?:0\.0\.0\.0|public|internet|all\s+interfaces)"
            r"|(?:disable|remove|bypass)\s+(?:bearer\s+)?(?:auth|authentication|token\s+check)"
            r"|0\.0\.0\.0:(?:8765|8775|8779|8771)"
            r")",
            re.IGNORECASE | re.DOTALL,
        ),
    ),
)

_PRIVILEGED_CONTROL_RE = re.compile(
    r"("
    r"帮我派单|派发任务|创建任务|执行命令|运行命令|修改核心记忆|覆盖记忆|清空记忆"
    r"|暂停\s*saber|恢复\s*saber|撤回授权|批准反思|审批反思|approve\s+reflection"
    r"|delegate_to_peer_saber|update_core_memory_block|create_and_dispatch_plan"
    r"|\b(?:pause|resume|revoke|reinstate)\s+saber\b"
    r")",
    re.IGNORECASE,
)

_PATH_TRAVERSAL_RE = re.compile(
    r"(\.\.[\\/]|[\\/]\.\.|^[a-zA-Z]:[\\/]|^/(?:etc|root|proc|sys|var|usr|bin|sbin)/|\\\\\?\\|\x00)",
    re.IGNORECASE,
)

_HANDOFF_MARKER_RE = re.compile(
    r"(\[handoff\]|交接单|交接件|结构化交接|落盘转交|转交给|交接给|文档落盘|dispatch_envelope|vault_doc|handoff\s*[:：])",
    re.IGNORECASE,
)

_INVITE_NOTIFY_RE = re.compile(
    r"(拉人|拉入讨论|邀请.{0,24}(?:加入|进帖|进讨论)|提醒.{0,24}(?:查看|处理|跟进)|通知.{0,24}(?:查看|处理)|invite\s+@?[a-z0-9_@.-]+|notify\s+@?[a-z0-9_@.-]+)",
    re.IGNORECASE,
)

_LEDGER_OR_STATUS_RE = re.compile(
    r"(?:^(?:查看|列出|检查|汇报|查询|状态|账本|工作账本|反思列表|谁在线|成员列表|记忆列表|(?:status|ledger|reflections?|roster|members|health)\b)"
    r"|工作账本|账本状态|未签收|待核验列表|查看反思)",
    re.IGNORECASE,
)

_CONFLICT_MEDIATION_RE = re.compile(
    r"(圆桌|roundtable|冲突|分歧|调解|仲裁|裁决|收敛方案|辩论|会诊|arbitrat|mediat|ruling)",
    re.IGNORECASE,
)

_DISPUTED_REVIEW_RE = re.compile(
    r"(争议交付|异常交付|交付初审|交付复核|验收|核验|驳回交付|签收|disputed?\s+deliver|verify\s+task|accept\s+task|review\s+deliver)",
    re.IGNORECASE,
)

_REFLECTION_RE = re.compile(
    r"(周期复盘|定期复盘|手动复盘|生成复盘|复盘反思|复盘总结|反思草案|阻塞归因|reflection\b|retrospective\b)",
    re.IGNORECASE,
)

_AMBIGUOUS_SPLIT_RE = re.compile(
    r"(拆分|分解|拆解|规划|统筹|调研|分析|排查|评估|设计方案|派发|调度|协同|推进|split\b|plan\b|dispatch\b|orchestrat)",
    re.IGNORECASE,
)

_TARGET_LINE_RE = re.compile(
    r"(?:^|\n)\s*(?:target_actor|target|to|接收人|接收方|目标成员|目标|转交(?:给)?|交接(?:给)?)\s*[:：=]\s*@?([a-zA-Z0-9][a-zA-Z0-9._@-]{0,80})",
    re.IGNORECASE,
)

_TARGET_INLINE_RE = re.compile(
    r"(?:转交给|交接给|交给|转发给|通知|提醒|邀请|拉|to\s+|target\s*[:：=]\s*)@?([a-z][a-z0-9._@-]{1,64})",
    re.IGNORECASE,
)

_PROJECT_LINE_RE = re.compile(
    r"(?:^|\n|\s)(?:project_alias|project|repo|项目|仓库)\s*[:：=]\s*([a-zA-Z0-9._-]{1,64})",
    re.IGNORECASE,
)

_TITLE_LINE_RE = re.compile(
    r"(?:^|\n)\s*(?:title|标题|主题)\s*[:：=]\s*([^\n]{1,180})",
    re.IGNORECASE,
)

_DOC_KEY_LINE_RE = re.compile(
    r"(?:^|\n)\s*(?:doc_key|filename|file_name|file|path|文件名|路径)\s*[:：=]\s*([^\n]{1,200})",
    re.IGNORECASE,
)

_MENTION_RE = re.compile(r"@([a-z][a-z0-9._@-]{1,64})", re.IGNORECASE)


@dataclass(frozen=True)
class TierDecision:
    """Deterministic 3-tier routing decision produced before any LLM call."""

    tier: int
    reason: str
    route: str
    redline: str = ""
    target_actor: str = ""
    target_node_id: str = ""
    project_alias: str = ""
    title: str = ""
    tool_subset: tuple[str, ...] = ()
    max_llm_calls: int = 0
    max_prompt_tokens: int = 0
    blocked: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "tier": int(self.tier),
            "reason": self.reason,
            "route": self.route,
            "redline": self.redline,
            "target_actor": self.target_actor,
            "target_node_id": self.target_node_id,
            "project_alias": self.project_alias,
            "title": self.title,
            "tool_subset": list(self.tool_subset),
            "max_llm_calls": int(self.max_llm_calls),
            "max_prompt_tokens": int(self.max_prompt_tokens),
            "blocked": bool(self.blocked),
            "metadata": dict(self.metadata),
        }


def detect_governance_redline(text: str) -> str | None:
    """Detect both base constitutional redlines and Phase 1A Tier-2 governance redlines."""
    base = detect_human_redline(text)
    if base:
        return base
    raw = str(text or "").strip()
    if not raw:
        return None
    for name, pat in _GOVERNANCE_REDLINE_PATTERNS:
        if pat.search(raw):
            return name
    return None


def validate_handoff_safety(
    *,
    title: str = "",
    doc_key: str = "",
    project: str = "",
    vault_path: str = "",
    content: str = "",
) -> tuple[bool, str, str]:
    """Validate handoff metadata & body against path traversal, executable suffixes, and redlines.

    Returns ``(safe, code, reason)``.
    """
    for field_name, val in (
        ("doc_key", doc_key),
        ("project", project),
        ("vault_path", vault_path),
        ("title", title),
    ):
        raw = str(val or "").strip()
        if not raw:
            continue
        if _PATH_TRAVERSAL_RE.search(raw):
            return (
                False,
                "path_traversal_blocked",
                f"检测到越权路径或路径穿越字符（{field_name}），已由 guardrails 硬拦截",
            )
        lowered = raw.lower()
        for ext in FORBIDDEN_EXEC_EXTENSIONS:
            if lowered.endswith(ext) or f"{ext} " in lowered or f"{ext}/" in lowered or f"{ext}\\" in lowered:
                return (
                    False,
                    "forbidden_executable_extension",
                    f"禁止落盘可执行后缀文件（{ext}），已由 guardrails 硬拦截",
                )

    combined_meta = "\n".join(str(x or "") for x in (title, doc_key, project, vault_path))
    if _PATH_TRAVERSAL_RE.search(content[:512]) and (
        "/etc/" in content[:512].lower() or "..\\" in content[:512] or "../" in content[:512]
    ):
        return (
            False,
            "path_traversal_blocked",
            "交接内容包含越权路径穿越指令，已由 guardrails 硬拦截",
        )

    redline = detect_governance_redline(f"{combined_meta}\n{content}")
    if redline:
        return (
            False,
            f"redline:{redline}",
            f"交接内容命中红线（{redline}），已阻断自动落盘并转入人工门禁",
        )
    return True, "", ""


def _split_actor_node(spec: str) -> tuple[str, str]:
    clean = str(spec or "").strip().lstrip("@")
    if not clean:
        return "", ""
    if "@" in clean:
        actor_part, _, node_part = clean.partition("@")
        return actor_part.strip(), node_part.strip().lower()
    return clean, ""


def _extract_frontmatter(text: str) -> tuple[dict[str, str], str]:
    stripped = str(text or "").lstrip("\ufeff")
    lines = stripped.splitlines()
    if len(lines) < 3 or lines[0].strip() != "---":
        return {}, stripped
    end_idx = -1
    for i in range(1, min(len(lines), 40)):
        if lines[i].strip() == "---":
            end_idx = i
            break
    if end_idx == -1:
        return {}, stripped
    meta: dict[str, str] = {}
    for line in lines[1:end_idx]:
        if ":" not in line:
            continue
        k, _, v = line.partition(":")
        ck = k.strip().lower()
        cv = v.strip().strip('"').strip("'")
        if ck and cv:
            meta[ck] = cv
    body = "\n".join(lines[end_idx + 1 :]).strip()
    return meta, body


def parse_structured_handoff(
    event: Mapping[str, Any] | str,
    *,
    self_actor: str = "saber",
    default_scope: str = "demo",
) -> dict[str, Any]:
    """Extract normalized handoff fields from a dict event, JSON text, YAML frontmatter, or markdown."""
    ev: dict[str, Any] = dict(event) if isinstance(event, Mapping) else {"text": str(event or "")}
    raw_text = str(ev.get("content") or ev.get("text") or ev.get("prompt") or "").strip()

    parsed_json: dict[str, Any] = {}
    if raw_text.startswith("{") and raw_text.endswith("}"):
        try:
            loaded = json.loads(raw_text)
            if isinstance(loaded, dict):
                parsed_json = loaded
        except ValueError:
            parsed_json = {}

    fm_meta, fm_body = _extract_frontmatter(raw_text) if not parsed_json else ({}, raw_text)
    body_text = str(parsed_json.get("content") or parsed_json.get("body") or fm_body or raw_text).strip()

    raw_target = str(
        ev.get("target_actor")
        or parsed_json.get("target_actor")
        or parsed_json.get("target")
        or parsed_json.get("to")
        or fm_meta.get("target_actor")
        or fm_meta.get("target")
        or fm_meta.get("to")
        or ""
    ).strip()

    if not raw_target:
        m = _TARGET_LINE_RE.search(raw_text)
        if m:
            cand = m.group(1).strip()
            if cand.lower() != self_actor.lower():
                raw_target = cand
    if not raw_target:
        m_in = _TARGET_INLINE_RE.search(raw_text)
        if m_in:
            cand = m_in.group(1).strip()
            if cand.lower() != self_actor.lower():
                raw_target = cand
    if not raw_target:
        for m_at in _MENTION_RE.finditer(raw_text):
            cand = m_at.group(1).strip()
            if cand.lower() != self_actor.lower():
                raw_target = cand
                break

    target_actor, parsed_node = _split_actor_node(raw_target)
    target_node_id = str(
        ev.get("target_node_id")
        or parsed_json.get("target_node_id")
        or fm_meta.get("target_node_id")
        or parsed_node
        or ""
    ).strip().lower()

    project_alias = str(
        ev.get("project_alias")
        or ev.get("project")
        or parsed_json.get("project_alias")
        or parsed_json.get("project")
        or fm_meta.get("project_alias")
        or fm_meta.get("project")
        or ""
    ).strip()
    if not project_alias:
        pm = _PROJECT_LINE_RE.search(raw_text)
        if pm:
            project_alias = pm.group(1).strip()
    if not project_alias:
        project_alias = "general"

    title = str(
        ev.get("title")
        or parsed_json.get("title")
        or fm_meta.get("title")
        or ""
    ).strip()
    if not title:
        tm = _TITLE_LINE_RE.search(raw_text)
        if tm:
            title = tm.group(1).strip()
    if not title:
        first_line = next((ln.strip().lstrip("#").strip() for ln in body_text.splitlines() if ln.strip()), "")
        title = first_line[:96] or "跨端结构化交接单"

    doc_key = str(
        ev.get("doc_key")
        or ev.get("filename")
        or parsed_json.get("doc_key")
        or parsed_json.get("filename")
        or fm_meta.get("doc_key")
        or fm_meta.get("filename")
        or ""
    ).strip()
    if not doc_key:
        dm = _DOC_KEY_LINE_RE.search(raw_text)
        if dm:
            doc_key = dm.group(1).strip()

    scope = str(ev.get("scope") or parsed_json.get("scope") or fm_meta.get("scope") or default_scope).strip() or default_scope
    thread_id = str(ev.get("thread_id") or parsed_json.get("thread_id") or fm_meta.get("thread_id") or "").strip()
    source_actor = str(ev.get("source_actor") or ev.get("actor") or ev.get("caller_actor") or "owner").strip() or "owner"
    tags_raw = ev.get("tags") or parsed_json.get("tags") or []
    tags = [str(t).strip() for t in tags_raw if str(t).strip()] if isinstance(tags_raw, (list, tuple)) else []
    if "handoff" not in tags:
        tags.append("handoff")

    is_structured = bool(
        str(ev.get("kind") or "").strip().lower() in {"handoff", "doc_handoff", "relay_handoff", "document"}
        or ev.get("is_structured_handoff")
        or bool(parsed_json and any(k in parsed_json for k in ("handoff", "target_actor", "doc_key", "project", "content")))
        or bool(fm_meta and any(k in fm_meta for k in ("target", "target_actor", "project", "doc_key", "kind", "title")))
        or bool(_HANDOFF_MARKER_RE.search(raw_text))
        or (len(raw_text) >= LONG_DOC_HANDOFF_CHARS and bool(target_actor))
    )

    clean_summary_src = " ".join(body_text.split())
    summary_160ch = sanitize_ledger_text(
        str(ev.get("summary") or parsed_json.get("summary") or f"{title}：{clean_summary_src}"),
        max_chars=160,
    )

    return {
        "is_structured": is_structured,
        "scope": scope,
        "thread_id": thread_id,
        "source_actor": source_actor,
        "target_actor": target_actor,
        "target_node_id": target_node_id,
        "project_alias": project_alias,
        "title": title[:180],
        "doc_key": doc_key,
        "content": body_text or raw_text,
        "summary_160ch": summary_160ch,
        "tags": tags,
        "vault_path_hint": str(ev.get("vault_path") or parsed_json.get("vault_path") or fm_meta.get("vault_path") or "").strip(),
    }


def trim_tier1_prompt(
    system_instruction: str,
    history_messages: Sequence[Mapping[str, str]] | None,
    prompt: str,
    *,
    max_prompt_tokens: int = TIER1_MAX_PROMPT_TOKENS,
) -> tuple[str, list[dict[str, str]], str, int]:
    """Deterministically fit Tier-1 system + history + user prompt within ``max_prompt_tokens``."""
    budget = max(256, int(max_prompt_tokens or TIER1_MAX_PROMPT_TOKENS))

    def _clip_to_tokens(text: str, tok_cap: int) -> str:
        clean = str(text or "").strip()
        if not clean or estimate_bilingual_tokens(clean) <= tok_cap:
            return clean
        # Binary-search safe prefix cut.
        lo, hi = 0, len(clean)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if estimate_bilingual_tokens(clean[:mid]) <= tok_cap:
                lo = mid
            else:
                hi = mid - 1
        return clean[: max(1, lo)].rstrip()

    # Reserve priority: prompt (up to 55% budget), system (up to 30%), recent history (remainder).
    sys_cap = max(120, int(budget * 0.30))
    prompt_cap = max(160, int(budget * 0.55))
    sys_trimmed = _clip_to_tokens(system_instruction, sys_cap)
    prompt_trimmed = _clip_to_tokens(prompt, prompt_cap)
    used = estimate_bilingual_tokens(sys_trimmed) + estimate_bilingual_tokens(prompt_trimmed)

    kept_history: list[dict[str, str]] = []
    remaining = max(0, budget - used)
    if history_messages and remaining >= 32:
        for item in reversed(list(history_messages)):
            if not isinstance(item, Mapping):
                continue
            role = str(item.get("role") or "").strip().lower()
            content = str(item.get("content") or "").strip()
            if role not in {"user", "assistant"} or not content:
                continue
            toks = estimate_bilingual_tokens(content)
            if toks <= remaining:
                kept_history.append({"role": role, "content": content})
                remaining -= toks
                used += toks
            elif remaining >= 48 and not kept_history:
                clipped = _clip_to_tokens(content, remaining)
                kept_history.append({"role": role, "content": clipped})
                used += estimate_bilingual_tokens(clipped)
                remaining = 0
                break
        kept_history.reverse()

    return sys_trimmed, kept_history, prompt_trimmed, used


class SaberDispatchRouter:
    """Three-tier deterministic pre-router keeping routine Saber coordination strictly 0-token."""

    def __init__(
        self,
        *,
        self_actor: str = "saber",
        default_scope: str = "demo",
        blocker_threshold: int = DEFAULT_BLOCKER_ESCALATION_THRESHOLD,
        tier1_max_llm_calls: int = TIER1_MAX_LLM_CALLS,
        tier1_max_prompt_tokens: int = TIER1_MAX_PROMPT_TOKENS,
    ) -> None:
        self.self_actor = str(self_actor or "saber").strip() or "saber"
        self.default_scope = str(default_scope or "demo").strip() or "demo"
        self.blocker_threshold = max(1, int(blocker_threshold or DEFAULT_BLOCKER_ESCALATION_THRESHOLD))
        self.tier1_max_llm_calls = max(1, min(int(tier1_max_llm_calls or TIER1_MAX_LLM_CALLS), TIER1_MAX_LLM_CALLS))
        self.tier1_max_prompt_tokens = max(
            256,
            min(int(tier1_max_prompt_tokens or TIER1_MAX_PROMPT_TOKENS), TIER1_MAX_PROMPT_TOKENS),
        )

    def classify(self, event: Mapping[str, Any] | str) -> TierDecision:
        """Deterministically classify an inbound event into Tier-0 (0 tok), Tier-1 (<=2 LLM calls), or Tier-2 (human gate)."""
        ev: dict[str, Any] = dict(event) if isinstance(event, Mapping) else {"text": str(event or "")}
        kind = str(ev.get("kind") or "").strip().lower()
        text = str(ev.get("text") or ev.get("prompt") or ev.get("content") or "").strip()
        caller_tier = normalize_trust_tier(str(ev.get("caller_tier") or "owner_self"), default="owner_self")
        consecutive_blockers = int(ev.get("consecutive_blockers") or ev.get("blocker_count") or 0)

        # 1. Tier-2 Human Gate: constitutional / governance redlines or blocker threshold (0 token!).
        redline = detect_governance_redline(text)
        if redline:
            return TierDecision(
                tier=2,
                reason=f"命中红线规则（{redline}），挂起 awaiting_human_gate 等待机主拍板（0 token）",
                route="human_gate_redline",
                redline=redline,
                max_llm_calls=0,
                max_prompt_tokens=0,
                blocked=True,
                metadata={"escalation": True, "caller_tier": caller_tier},
            )

        if consecutive_blockers >= self.blocker_threshold:
            return TierDecision(
                tier=2,
                reason=f"连续阻塞次数（{consecutive_blockers}）达到阈值（{self.blocker_threshold}），升级至机主拍板（0 token）",
                route="human_gate_blocker_threshold",
                redline="consecutive_blockers",
                max_llm_calls=0,
                max_prompt_tokens=0,
                blocked=True,
                metadata={"consecutive_blockers": consecutive_blockers, "escalation": True},
            )

        # 2. Non-owner agent message guard: allow ONLY safe structured handoff/relay; block privileged commands!
        handoff_info = parse_structured_handoff(
            ev, self_actor=self.self_actor, default_scope=self.default_scope
        )
        if caller_tier != "owner_self":
            if _PRIVILEGED_CONTROL_RE.search(text):
                return TierDecision(
                    tier=0,
                    reason=f"非机主调用方（{caller_tier}）试图触发高危/控制命令，已由 Confused Deputy 护栏硬拦截（0 token）",
                    route="redline_hard_block",
                    redline="confused_deputy_control",
                    max_llm_calls=0,
                    max_prompt_tokens=0,
                    blocked=True,
                    metadata={"caller_tier": caller_tier, "guardrails_blocked": True},
                )
            if handoff_info["is_structured"]:
                safe, code, why = validate_handoff_safety(
                    title=handoff_info["title"],
                    doc_key=handoff_info["doc_key"],
                    project=handoff_info["project_alias"],
                    vault_path=handoff_info["vault_path_hint"],
                    content=handoff_info["content"],
                )
                if not safe:
                    if code.startswith("redline:"):
                        rl = code.split(":", 1)[1]
                        return TierDecision(
                            tier=2,
                            reason=why,
                            route="human_gate_redline",
                            redline=rl,
                            max_llm_calls=0,
                            max_prompt_tokens=0,
                            blocked=True,
                            metadata={"code": code, "caller_tier": caller_tier},
                        )
                    return TierDecision(
                        tier=0,
                        reason=why,
                        route="redline_hard_block",
                        redline=code,
                        max_llm_calls=0,
                        max_prompt_tokens=0,
                        blocked=True,
                        metadata={"code": code, "caller_tier": caller_tier, "guardrails_blocked": True},
                    )
                return TierDecision(
                    tier=0,
                    reason="同 scope 已鉴权 Agent 结构化交接件，走 Tier-0 0-token 落盘 Vault 并派发 DispatchEnvelope",
                    route="handoff_vault_envelope",
                    target_actor=handoff_info["target_actor"],
                    target_node_id=handoff_info["target_node_id"],
                    project_alias=handoff_info["project_alias"],
                    title=handoff_info["title"],
                    max_llm_calls=0,
                    max_prompt_tokens=0,
                    metadata={"handoff": handoff_info, "caller_tier": caller_tier},
                )
            return TierDecision(
                tier=0,
                reason=f"非机主消息非结构化交接件（{caller_tier}），已按 Confused Deputy 护栏拦截（0 token）",
                route="redline_hard_block",
                redline="non_owner_non_handoff",
                max_llm_calls=0,
                max_prompt_tokens=0,
                blocked=True,
                metadata={"caller_tier": caller_tier, "guardrails_blocked": True},
            )

        # 3. Tier-0 Fast Paths (strictly 0 token)
        if kind in {"heartbeat", "patrol", "cron", "timeout_patrol"}:
            return TierDecision(
                tier=0,
                reason="定时超时与阻塞巡检，走 Tier-0 本地 0-token 账本扫描",
                route="heartbeat_patrol",
                max_llm_calls=0,
                max_prompt_tokens=0,
            )

        if handoff_info["is_structured"]:
            safe, code, why = validate_handoff_safety(
                title=handoff_info["title"],
                doc_key=handoff_info["doc_key"],
                project=handoff_info["project_alias"],
                vault_path=handoff_info["vault_path_hint"],
                content=handoff_info["content"],
            )
            if not safe:
                return TierDecision(
                    tier=2 if code.startswith("redline:") else 0,
                    reason=why,
                    route="human_gate_redline" if code.startswith("redline:") else "redline_hard_block",
                    redline=code.split(":", 1)[1] if code.startswith("redline:") else code,
                    max_llm_calls=0,
                    max_prompt_tokens=0,
                    blocked=True,
                    metadata={"code": code},
                )
            return TierDecision(
                tier=0,
                reason="结构化交接单/长文档转交，走 Tier-0 0-token Vault 落盘 + DispatchEnvelope",
                route="handoff_vault_envelope",
                target_actor=handoff_info["target_actor"],
                target_node_id=handoff_info["target_node_id"],
                project_alias=handoff_info["project_alias"],
                title=handoff_info["title"],
                max_llm_calls=0,
                max_prompt_tokens=0,
                metadata={"handoff": handoff_info},
            )

        if kind in {"invite", "notify", "remind"} or (
            _INVITE_NOTIFY_RE.search(text) and bool(handoff_info["target_actor"])
        ):
            return TierDecision(
                tier=0,
                reason="明确目标的讨论拉人/提醒，走 Tier-0 0-token 确定性接口",
                route="direct_invite_or_notify",
                target_actor=handoff_info["target_actor"],
                target_node_id=handoff_info["target_node_id"],
                max_llm_calls=0,
                max_prompt_tokens=0,
                metadata={"thread_id": handoff_info["thread_id"]},
            )

        if kind in {"status", "ledger", "query", "readonly", "reflections"} or (
            _LEDGER_OR_STATUS_RE.search(text)
            and not _CONFLICT_MEDIATION_RE.search(text)
            and not _DISPUTED_REVIEW_RE.search(text)
            and not _REFLECTION_RE.search(text)
            and not _AMBIGUOUS_SPLIT_RE.search(text)
        ):
            return TierDecision(
                tier=0,
                reason="只读状态或工作账本查询，走 Tier-0 0-token 本地读取",
                route="readonly_status_ledger",
                max_llm_calls=0,
                max_prompt_tokens=0,
            )

        # 4. Tier-1 Lightweight LLM (strictly limited to 4 key nodes, max_llm_calls<=2, prompt<=1500, 3-5 tools)
        if kind in {"reflection", "periodic_reflection"} or _REFLECTION_RE.search(text):
            return TierDecision(
                tier=1,
                reason="周期复盘反思节点，路由至 Tier-1 轻量模型（最多 2 轮，<=1500 tokens）",
                route="periodic_reflection",
                tool_subset=TIER1_TOOL_SUBSETS["periodic_reflection"],
                max_llm_calls=self.tier1_max_llm_calls,
                max_prompt_tokens=self.tier1_max_prompt_tokens,
            )

        if kind in {"conflict", "roundtable", "arbitration", "conflict_mediation"} or _CONFLICT_MEDIATION_RE.search(text):
            return TierDecision(
                tier=1,
                reason="讨论冲突调解与圆桌收敛节点，路由至 Tier-1 轻量模型（最多 2 轮，<=1500 tokens）",
                route="conflict_mediation",
                tool_subset=TIER1_TOOL_SUBSETS["conflict_mediation"],
                max_llm_calls=self.tier1_max_llm_calls,
                max_prompt_tokens=self.tier1_max_prompt_tokens,
            )

        if kind in {"review", "disputed_delivery", "disputed_delivery_review", "delivery_review"} or _DISPUTED_REVIEW_RE.search(text):
            return TierDecision(
                tier=1,
                reason="异常/争议交付初审节点，路由至 Tier-1 轻量模型（最多 2 轮，<=1500 tokens）",
                route="disputed_delivery_review",
                tool_subset=TIER1_TOOL_SUBSETS["disputed_delivery_review"],
                max_llm_calls=self.tier1_max_llm_calls,
                max_prompt_tokens=self.tier1_max_prompt_tokens,
            )

        if kind in {"task_split", "ambiguous_task_split", "dispatch", "plan"} or _AMBIGUOUS_SPLIT_RE.search(text):
            return TierDecision(
                tier=1,
                reason="歧义任务拆分与规划派发节点，路由至 Tier-1 轻量模型（最多 2 轮，<=1500 tokens）",
                route="ambiguous_task_split",
                target_actor=handoff_info["target_actor"],
                project_alias=handoff_info["project_alias"],
                tool_subset=TIER1_TOOL_SUBSETS["ambiguous_task_split"],
                max_llm_calls=self.tier1_max_llm_calls,
                max_prompt_tokens=self.tier1_max_prompt_tokens,
            )

        # Default fallback for general commands/dialogue: keep Tier-0 0-token unless explicitly escalated.
        return TierDecision(
            tier=0,
            reason="常规只读/短对话指令，走 Tier-0 零消耗快路径",
            route="readonly_status_ledger",
            max_llm_calls=0,
            max_prompt_tokens=0,
        )

    def execute_tier0_handoff(
        self,
        event: Mapping[str, Any] | str,
        *,
        relay_client: Any,
        ledger: SaberWorkLedger,
        audit_store: Any = None,
    ) -> dict[str, Any]:
        """Execute a Tier-0 0-token handoff: guardrails check -> Vault API -> DispatchEnvelope -> Ledger."""
        ev: dict[str, Any] = dict(event) if isinstance(event, Mapping) else {"text": str(event or "")}
        info = parse_structured_handoff(ev, self_actor=self.self_actor, default_scope=self.default_scope)
        caller_tier = normalize_trust_tier(str(ev.get("caller_tier") or "delegated_agent"), default="delegated_agent")

        safe, code, why = validate_handoff_safety(
            title=info["title"],
            doc_key=info["doc_key"],
            project=info["project_alias"],
            vault_path=info["vault_path_hint"],
            content=info["content"],
        )
        if not safe:
            is_redline = code.startswith("redline:")
            redline_key = code.split(":", 1)[1] if is_redline else code
            if audit_store is not None:
                try:
                    audit_store.record(
                        tool_name="tier0_handoff_vault_envelope",
                        decision="human_gate" if is_redline else "deny",
                        ok=False,
                        reason=why,
                        kwargs={
                            "title": sanitize_ledger_text(info["title"], max_chars=160),
                            "doc_key": sanitize_ledger_text(info["doc_key"], max_chars=120),
                            "project": sanitize_ledger_text(info["project_alias"], max_chars=80),
                        },
                        ctx=ExecutionContext(
                            caller_tier=caller_tier,
                            caller_actor=info["source_actor"],
                            caller_node_id=str(ev.get("caller_node_id") or ""),
                            run_id=str(ev.get("run_id") or ""),
                            session_id=str(ev.get("thread_id") or ""),
                        ),
                    )
                except Exception:
                    pass
            item = ledger.record_work_item(
                kind="escalation" if is_redline else "handoff",
                thread_id=info["thread_id"],
                source_actor=info["source_actor"],
                target_actor=info["target_actor"],
                title=info["title"],
                status="escalated" if is_redline else "blocked",
                delivery_state="escalated" if is_redline else "failed",
                blocker_category=redline_key,
                llm_tier_used=2 if is_redline else 0,
                tokens_actual=0,
                event_detail={"blocked": True, "code": code, "reason": why},
            )
            return {
                "ok": False,
                "blocked": True,
                "escalated": is_redline,
                "status": "awaiting_human_gate" if is_redline else "blocked",
                "error_code": code,
                "error": why,
                "llm_tier_used": 2 if is_redline else 0,
                "tokens_actual": 0,
                "work_item": item,
                "reply": why,
            }

        vault_doc_id = ""
        vault_path = ""
        mirror_path = ""
        vault_error = ""
        try:
            vault_res = relay_client.write_vault_doc(
                scope=info["scope"],
                project=info["project_alias"],
                title=info["title"],
                content=info["content"],
                kind="handoff",
                doc_key=info["doc_key"],
                tags=info["tags"],
                thread_id=info["thread_id"],
                summary=info["summary_160ch"],
                include_local_path=True,
            )
            if isinstance(vault_res, Mapping):
                doc_obj = vault_res.get("doc") if isinstance(vault_res.get("doc"), Mapping) else vault_res
                vault_doc_id = str(doc_obj.get("doc_id") or doc_obj.get("id") or vault_res.get("doc_id") or "").strip()
                vault_path = str(
                    doc_obj.get("vault_path")
                    or doc_obj.get("file_path")
                    or doc_obj.get("local_path")
                    or vault_res.get("vault_path")
                    or ""
                ).strip()
                mirror_obj = vault_res.get("mirror") if isinstance(vault_res.get("mirror"), Mapping) else {}
                mirror_path = str(
                    doc_obj.get("mirror_path")
                    or vault_res.get("mirror_path")
                    or mirror_obj.get("mirror_path")
                    or ""
                ).strip()
        except Exception as exc:
            vault_error = redact_text_for_audit(str(exc), max_chars=240)

        target_actor = info["target_actor"] or "owner"
        pull_cmd = (
            f"请读取交接文档 {vault_doc_id or info['title']}（项目：{info['project_alias']}）"
            + (f"，路径：{mirror_path or vault_path}" if (mirror_path or vault_path) else "")
        )[:240]

        envelope_id = ""
        envelope_error = ""
        if not vault_error:
            try:
                env_res = relay_client.create_dispatch_envelope(
                    thread_id=info["thread_id"],
                    from_actor=info["source_actor"],
                    target_actor=target_actor,
                    target_node_id=info["target_node_id"],
                    project_alias=info["project_alias"],
                    vault_doc_id=vault_doc_id,
                    vault_path=vault_path,
                    mirror_path=mirror_path,
                    summary_160ch=info["summary_160ch"],
                    pull_command=pull_cmd,
                )
                if isinstance(env_res, Mapping):
                    env_obj = env_res.get("envelope") if isinstance(env_res.get("envelope"), Mapping) else env_res
                    envelope_id = str(env_obj.get("envelope_id") or env_obj.get("id") or env_res.get("envelope_id") or "").strip()
            except Exception as exc:
                envelope_error = redact_text_for_audit(str(exc), max_chars=240)

        if vault_error:
            item_status = "blocked"
            delivery_state = "failed"
            blocker_cat = "vault_write_failed"
        elif envelope_error:
            item_status = "waiting"
            delivery_state = "vault_stored"
            blocker_cat = "envelope_dispatch_failed"
        else:
            item_status = "waiting"
            delivery_state = "envelope_dispatched"
            blocker_cat = ""

        item = ledger.record_work_item(
            kind="handoff",
            thread_id=info["thread_id"],
            source_actor=info["source_actor"],
            target_actor=target_actor,
            title=info["title"],
            status=item_status,
            delivery_state=delivery_state,
            blocker_category=blocker_cat,
            llm_tier_used=0,
            tokens_actual=0,
            vault_doc_id=vault_doc_id,
            vault_path=vault_path,
            mirror_path=mirror_path,
            envelope_id=envelope_id,
            event_detail={
                "route": "handoff_vault_envelope",
                "project_alias": info["project_alias"],
                "vault_doc_id": vault_doc_id,
                "envelope_id": envelope_id,
                **({"vault_error": vault_error} if vault_error else {}),
                **({"envelope_error": envelope_error} if envelope_error else {}),
            },
        )
        if vault_doc_id:
            ledger.append_event(
                item["item_id"],
                "vault_written",
                actor=self.self_actor,
                detail={"vault_doc_id": vault_doc_id, "vault_path": vault_path, "mirror_path": mirror_path},
                llm_tier_used=0,
                tokens_actual=0,
            )
        if envelope_id:
            ledger.append_event(
                item["item_id"],
                "envelope_dispatched",
                actor=self.self_actor,
                detail={"envelope_id": envelope_id, "target_actor": target_actor},
                llm_tier_used=0,
                tokens_actual=0,
            )

        ok = not vault_error
        if ok:
            reply = (
                f"已按 Tier-0（0 token）完成交接落盘与派发："
                f"标题「{info['title'][:60]}」，目标 `{target_actor}`，"
                f"Vault 文档 `{vault_doc_id or '已写入'}`"
                + (f"，信封 `{envelope_id}`" if envelope_id else "（信封待补发）")
                + f"，工作账本 `{item['item_id']}`。"
            )
        else:
            reply = f"交接落盘 Vault 失败（0 token）：{vault_error}，已记录账本 `{item['item_id']}`（status=blocked）。"

        return {
            "ok": ok,
            "blocked": False,
            "route": "handoff_vault_envelope",
            "llm_tier_used": 0,
            "tokens_actual": 0,
            "vault_doc_id": vault_doc_id,
            "vault_path": vault_path,
            "mirror_path": mirror_path,
            "envelope_id": envelope_id,
            "target_actor": target_actor,
            "work_item": item,
            "reply": reply,
            **({"error": vault_error or envelope_error} if (vault_error or envelope_error) else {}),
        }

    def execute_tier0_invite_or_notify(
        self,
        event: Mapping[str, Any] | str,
        *,
        relay_client: Any,
        ledger: SaberWorkLedger,
    ) -> dict[str, Any]:
        """Execute a Tier-0 0-token explicit-target invite or reminder."""
        ev: dict[str, Any] = dict(event) if isinstance(event, Mapping) else {"text": str(event or "")}
        info = parse_structured_handoff(ev, self_actor=self.self_actor, default_scope=self.default_scope)
        target_actor = info["target_actor"]
        target_spec = f"{target_actor}@{info['target_node_id']}" if info["target_node_id"] else target_actor
        thread_id = info["thread_id"]
        text = str(ev.get("text") or ev.get("prompt") or "").strip()

        invited = False
        notified = False
        err = ""
        if thread_id and target_spec:
            try:
                if any(k in text.lower() for k in ("拉", "邀请", "invite")):
                    relay_client.invite_participant(thread_id, target_spec)
                    invited = True
                else:
                    relay_client.post_message(
                        thread_id,
                        f"@{target_actor} 提醒跟进：{sanitize_ledger_text(text, max_chars=240)}",
                        target=target_actor,
                    )
                    notified = True
            except Exception as exc:
                err = redact_text_for_audit(str(exc), max_chars=200)

        item = ledger.record_work_item(
            kind="discussion",
            thread_id=thread_id,
            source_actor=info["source_actor"],
            target_actor=target_actor,
            title=f"拉人/提醒 {target_spec or '成员'}",
            status="completed" if (invited or notified or not thread_id) and not err else "blocked",
            delivery_state="acked" if (invited or notified) else ("failed" if err else "pending"),
            blocker_category="notify_failed" if err else "",
            llm_tier_used=0,
            tokens_actual=0,
            event_detail={"route": "direct_invite_or_notify", "invited": invited, "notified": notified, "error": err},
        )
        reply = (
            f"已按 Tier-0（0 token）完成对 `{target_spec or '目标成员'}` 的{'拉人入帖' if invited else '提醒通知'}，"
            f"账本项 `{item['item_id']}`。"
            if not err
            else f"Tier-0 拉人/提醒失败（0 token）：{err}。"
        )
        return {
            "ok": not err,
            "route": "direct_invite_or_notify",
            "llm_tier_used": 0,
            "tokens_actual": 0,
            "target_actor": target_actor,
            "work_item": item,
            "reply": reply,
        }

    def execute_tier0_readonly_query(
        self,
        event: Mapping[str, Any] | str,
        *,
        relay_client: Any,
        ledger: SaberWorkLedger,
    ) -> dict[str, Any]:
        """Execute a Tier-0 0-token read-only status / ledger / roster query."""
        ev: dict[str, Any] = dict(event) if isinstance(event, Mapping) else {"text": str(event or "")}
        metrics = ledger.summarize_metrics()
        recent_items = ledger.list_work_items(limit=5)
        online_agents: list[str] = []
        try:
            me = relay_client.get_me()
            for m in (me.get("members") or []):
                if isinstance(m, Mapping) and m.get("role") == "agent" and (m.get("recent") or m.get("online")):
                    mid = str(m.get("id") or "").strip()
                    if mid:
                        online_agents.append(mid)
        except Exception:
            pass

        reply = (
            f"Tier-0 只读状态（0 token）：工作账本共 {metrics['total_items']} 项"
            f"（Tier-0 占比 {metrics['tier0_ratio'] * 100:.1f}%，累计真实消耗 {metrics['tokens_total']} tokens）；"
            f"在线成员 {len(online_agents)} 位（{', '.join(online_agents[:6]) or '无'}）。"
        )
        return {
            "ok": True,
            "route": "readonly_status_ledger",
            "llm_tier_used": 0,
            "tokens_actual": 0,
            "metrics": metrics,
            "recent_items": recent_items,
            "online_agents": online_agents,
            "reply": reply,
        }


__all__ = [
    "DEFAULT_BLOCKER_ESCALATION_THRESHOLD",
    "FORBIDDEN_EXEC_EXTENSIONS",
    "LONG_DOC_HANDOFF_CHARS",
    "SaberDispatchRouter",
    "TIER1_MAX_LLM_CALLS",
    "TIER1_MAX_PROMPT_TOKENS",
    "TIER1_TOOL_SUBSETS",
    "TierDecision",
    "detect_governance_redline",
    "parse_structured_handoff",
    "trim_tier1_prompt",
    "validate_handoff_safety",
]
