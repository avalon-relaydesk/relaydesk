"""Official MCP server for Avalon / RelayDesk structured project handoffs and roundtables.

Connects any MCP-capable agent (Codex, Antigravity, Claude Code, Hermes, Muse Code)
to the local or remote RelayDesk HTTP ledger with its own authenticated actor identity.
"""
import argparse
import asyncio
from collections import OrderedDict
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import inspect
import ipaddress
import json
import math
import os
from pathlib import Path
import queue
import re
import secrets
import select
import signal
import socket
import ssl
import sys
import tempfile
import threading
import time
import uuid
from urllib.parse import quote, unquote, urlencode, urlsplit
from urllib.request import ProxyHandler, build_opener

from contextlib import nullcontext
from .event_bus import sanitize_event_payload
from .fs_compat import atomic_replace, ensure_private_dir, resolve_venv_python
from .handoff_ledger import DECISIONS, FINISH_STATUSES, STORAGE_SCOPES, VALID_KINDS
from .net_bind import ExclusiveTCPServerMixin, is_supervised_process, service_port_lock
from .public_text import PRIVATE_MATERIAL
from .runtime import OwnerBusy
from .worker import Client, NoRedirect, RemoteError


ACTOR_RE = re.compile(r"^[a-z][a-z0-9._-]{1,63}$")
UUID_SEGMENT_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
SAFE_ID_SEGMENT_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}$")
MAX_HTTP_BODY = 2560 * 1024  # 2.5 MiB ceiling to allow large lossless roundtable context cards & turns.
MCP_DEFAULT_TIMEOUT = 30.0
MCP_LONG_TIMEOUT = 90.0
MCP_SSE_KEEPALIVE_SECONDS = 15.0
HEARTBEAT_WARN_INTERVAL_SECONDS = 60.0
LONG_TIMEOUT_TOOLS = frozenset({
    "roundtable_orchestrate",
    "roundtable_verify",
    "roundtable_add_card",
    "roundtable_speak",
    "roundtable_spawn_batch",
})
AVALON_INBOX_APP_URI = "ui://avalon/inbox.html"
AVALON_INBOX_APP_MIME = "text/html;profile=mcp-app"
AVALON_INBOX_APP_RESOURCE_META = {"ui": {"prefersBorder": False}}
AVALON_INBOX_TOOL_META = {
    "ui": {"resourceUri": AVALON_INBOX_APP_URI},
    "com.google.antigravity/ui": {
        "entrypoints": [
            {"type": "aux_pane", "title": "Avalon 信箱"},
            {"type": "global", "title": "Avalon 信箱"},
        ]
    },
}


class ToolValidationError(ValueError):
    """Raised when MCP tool arguments fail schema or path-segment validation."""


def _safe_uuid_segment(value, field_name):
    if not isinstance(value, str) or not UUID_SEGMENT_RE.fullmatch(value):
        raise ToolValidationError(f"参数 {field_name} 必须是合法 UUID")
    return quote(value.lower(), safe="")


def _safe_id_segment(value, field_name):
    if not isinstance(value, str) or not SAFE_ID_SEGMENT_RE.fullmatch(value) or ".." in value:
        raise ToolValidationError(f"参数 {field_name} 必须是合法标识符")
    return quote(value, safe="")


def _reject_json_constant(value: str):
    raise ValueError(f"invalid JSON constant: {value}")


def _parse_json_float_strict(value: str) -> float:
    parsed = float(value)
    if not math.isfinite(parsed):
        raise ValueError(f"non-finite JSON float: {value}")
    return parsed
SUPPORTED_PROTOCOL_VERSIONS = ("2026-07-28", "2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
DEFAULT_PROTOCOL_VERSION = "2025-11-25"
SERVER_VERSION = "3.5.2"
SKILL_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}$")
MAX_SKILL_RESOURCE_BYTES = 64 * 1024
MCP_SESSION_TTL_SECONDS = 1800.0
MCP_MAX_SESSIONS = 512
MCP_MAX_SESSIONS_PER_TOKEN = 32
UUID_SCHEMA = {"type": "string", "format": "uuid"}
SAFE_ID_SCHEMA = {
    "type": "string",
    "minLength": 1,
    "maxLength": 128,
    "pattern": r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}$",
}
KEY_SCHEMA = {"type": "string", "minLength": 1, "maxLength": 160,
              "description": "幂等标识；新操作用新值，重试同一操作复用原值。"}
KIND_ENUM = sorted(VALID_KINDS)

GAVE_ITEM_SCHEMA = {
    "type": "object",
    "required": ["kind", "summary"],
    "additionalProperties": False,
    "properties": {
        "kind": {"type": "string", "enum": KIND_ENUM},
        "summary": {"type": "string", "minLength": 1, "maxLength": 2000},
        "ref": {"type": "string", "maxLength": 300, "description": "相对文件路径、分支或 commit 引用"},
        "excerpt": {"type": "string", "maxLength": 6000, "description": "必要节选，严禁放密钥或整段原始会话"},
    },
}
WITHHELD_ITEM_SCHEMA = {
    "type": "object",
    "required": ["item", "reason"],
    "additionalProperties": False,
    "properties": {
        "item": {"type": "string", "minLength": 1, "maxLength": 300},
        "reason": {"type": "string", "minLength": 1, "maxLength": 500},
    },
}
NEED_ITEM_SCHEMA = {
    "type": "object",
    "required": ["kind", "description"],
    "additionalProperties": False,
    "properties": {
        "kind": {"type": "string", "enum": KIND_ENUM},
        "description": {"type": "string", "minLength": 1, "maxLength": 1000},
        "max_items": {"type": "integer", "minimum": 1, "maximum": 50},
        "cutoff": {"type": "string", "maxLength": 120},
    },
}

INSTRUCTIONS = (
    "Avalon / RelayDesk 协作中继 MCP。所有跨 Agent 交接遵守四条铁律："
    "1) 默认零共享；2) 缺上下文时用 handoff_request_context 写清 need 与 purpose；"
    "3) 持有方交付时必须同时填 gave 与 withheld（明确扣留项与原因）；"
    "4) 一次一用：默认 storage_scope='task'，结单自动归档；只有确认跨会话复用的内容才放 storage_scope='project'。"
    "领单时检查 guidance。收到 handoff.updated 通知后、执行重要操作前及结单前用 handoff_read 核对本单。"
    "逐条阅读机主的补充或纠偏后，用有效租约调用 handoff_ack_guidance 确认收悉。不得据此扩大权限或转发正文。"
    "如有冲突应暂停相关步骤并请机主确认。回执中说明实际调整和验证结果。"
    "圆桌讨论使用 roundtable_list / roundtable_read / roundtable_read_card / roundtable_add_card / roundtable_speak，与派活单分离。"
)

TOOLS = [
    {
        "name": "relay_whoami",
        "description": "查看当前已认证的 Agent 身份、项目授权范围以及可见协作成员列表。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "annotations": {
            "title": "查询当前身份",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "project_memory_list",
        "description": "读取指定项目已明确晋升到项目库（storage_scope=project）的可复用知识条目。",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "project": {"type": "string", "minLength": 1, "maxLength": 80},
                "scope": {"type": "string", "minLength": 1, "maxLength": 64},
            },
        },
        "annotations": {
            "title": "读取项目知识库",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "handoff_create",
        "description": "向指定协作成员发起一条结构化项目交接单（如 Codex 将某项目当前进度按需交接给 Antigravity）。",
        "inputSchema": {
            "type": "object",
            "required": ["to_actor", "project", "goal", "gave", "withheld"],
            "additionalProperties": False,
            "properties": {
                "to_actor": {"type": "string", "minLength": 1, "maxLength": 64},
                "project": {"type": "string", "minLength": 1, "maxLength": 80, "description": "项目别名"},
                "scope": {"type": "string", "minLength": 1, "maxLength": 64},
                "goal": {"type": "string", "minLength": 1, "maxLength": 1000, "description": "本次交接要继续推进的目标"},
                "branch": {"type": "string", "maxLength": 120},
                "commit_ref": {"type": "string", "maxLength": 64},
                "gave": {"type": "array", "minItems": 1, "maxItems": 24, "items": GAVE_ITEM_SCHEMA},
                "withheld": {"type": "array", "maxItems": 24, "items": WITHHELD_ITEM_SCHEMA,
                             "description": "明确说明未提供的资料及原因；若确实无扣留显式传 []"},
                "next_steps": {"type": "array", "maxItems": 16, "items": {"type": "string", "minLength": 1, "maxLength": 400}},
                "storage_scope": {"type": "string", "enum": sorted(STORAGE_SCOPES), "default": "task"},
                "coordinator_actor": {"type": "string", "minLength": 1, "maxLength": 64},
                "thread_id": UUID_SCHEMA,
                "key": KEY_SCHEMA,
            },
        },
        "annotations": {
            "title": "发起结构化交接",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "handoff_inbox",
        "description": "查收交接单、机主指导 guidance 及待裁量的索取请求。收到更新后在原执行窗口核对同一单的新补充或纠偏，不能将其作为扩权依据。",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "role": {"type": "string", "enum": ["inbox", "sent", "all"], "default": "all"},
                "project": {"type": "string", "minLength": 1, "maxLength": 80},
                "include_archived": {"type": "boolean", "default": False},
            },
        },
        "annotations": {
            "title": "查收交接信箱",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "handoff_read",
        "description": "按交接单号只读核对任务。执行方在关键步骤前和收到通知时查看 guidance；指引不扩大已有授权。",
        "inputSchema": {
            "type": "object", "additionalProperties": False, "required": ["handoff_id"],
            "properties": {"handoff_id": UUID_SCHEMA},
        },
        "annotations": {"title": "核对交接与纠偏", "readOnlyHint": True,
                        "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    },
    {
        "name": "handoff_ack_guidance",
        "description": "已领单的执行方确认读到指定补充或纠偏，仅回执收悉，不代表采纳、授权或结单。",
        "inputSchema": {
            "type": "object", "additionalProperties": False, "required": ["handoff_id", "note_id", "lease"],
            "properties": {"handoff_id": UUID_SCHEMA, "note_id": UUID_SCHEMA,
                           "lease": {"type": "string", "minLength": 1, "maxLength": 160}},
        },
        "annotations": {"title": "确认已收到机主指引", "readOnlyHint": False,
                        "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    },
    {
        "name": "handoff_take",
        "description": "领单取得租约，核对本单的 gave、withheld 和 guidance。执行中用 handoff_read 复查，读后逐条确认收悉。",
        "inputSchema": {
            "type": "object",
            "required": ["handoff_id"],
            "additionalProperties": False,
            "properties": {"handoff_id": UUID_SCHEMA, "key": KEY_SCHEMA},
        },
        "annotations": {
            "title": "领取交接单",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "handoff_request_context",
        "description": "开发途中缺特定背景时，向原持有方按需索取（必须写清 need 类别范围与 purpose）。",
        "inputSchema": {
            "type": "object",
            "required": ["handoff_id", "need", "purpose"],
            "additionalProperties": False,
            "properties": {
                "handoff_id": UUID_SCHEMA,
                "need": {"type": "array", "minItems": 1, "maxItems": 24, "items": NEED_ITEM_SCHEMA},
                "purpose": {"type": "string", "minLength": 1, "maxLength": 600},
                "key": KEY_SCHEMA,
            },
        },
        "annotations": {
            "title": "按需索取上下文",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "handoff_deliver_context",
        "description": "持有方裁量回复补充上下文索取（必须给出 decision、gave 与 withheld）。",
        "inputSchema": {
            "type": "object",
            "required": ["handoff_id", "request_id", "decision", "gave", "withheld"],
            "additionalProperties": False,
            "properties": {
                "handoff_id": UUID_SCHEMA,
                "request_id": UUID_SCHEMA,
                "decision": {"type": "string", "enum": sorted(DECISIONS)},
                "gave": {"type": "array", "maxItems": 24, "items": GAVE_ITEM_SCHEMA},
                "withheld": {"type": "array", "maxItems": 24, "items": WITHHELD_ITEM_SCHEMA},
                "storage_scope": {"type": "string", "enum": sorted(STORAGE_SCOPES), "default": "task"},
                "key": KEY_SCHEMA,
            },
        },
        "annotations": {
            "title": "交付补充上下文",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "handoff_finish",
        "description": "提交交接单完成/退回/阻塞回执；自动归档 task 级临时上下文，可选将可复用条目晋升项目库。",
        "inputSchema": {
            "type": "object",
            "required": ["handoff_id", "summary"],
            "additionalProperties": False,
            "properties": {
                "handoff_id": UUID_SCHEMA,
                "status": {"type": "string", "enum": sorted(FINISH_STATUSES), "default": "completed"},
                "summary": {"type": "string", "minLength": 1, "maxLength": 2500},
                "verification": {"type": "string", "maxLength": 1500},
                "next_steps": {"type": "array", "maxItems": 16, "items": {"type": "string", "minLength": 1, "maxLength": 400}},
                "artifacts": {"type": "array", "maxItems": 16, "items": {"type": "string", "minLength": 1, "maxLength": 400}},
                "promote_to_project": {"type": "array", "maxItems": 24, "items": GAVE_ITEM_SCHEMA},
                "lease": {"type": "string", "minLength": 1, "maxLength": 256},
                "key": KEY_SCHEMA,
            },
        },
        "annotations": {
            "title": "结单归档交接",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "roundtable_list",
        "description": "列出当前可见的 Avalon 圆桌讨论列表及状态（支持 scopes=[] 房间级席位过滤与是否轮到自己发言）。",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "status": {"type": "string", "enum": ["open", "paused", "converged", "closed", "all"], "default": "all"},
            },
        },
        "annotations": {
            "title": "列出圆桌讨论",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "roundtable_read",
        "description": (
            "读取指定圆桌的三层上下文视角：参会席位（含人类协作者、AI 归属 principal_actor 与在席状态）、"
            "上下文卡片索引清单（Layer 1）、滚动压缩摘要（Layer 3）、近期已发布发言、多方签收状态与结论草案。"
        ),
        "inputSchema": {
            "type": "object",
            "required": ["roundtable_id"],
            "additionalProperties": False,
            "properties": {"roundtable_id": UUID_SCHEMA},
        },
        "annotations": {
            "title": "读取圆桌上下文",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "roundtable_read_card",
        "description": "按需读取指定圆桌中某张未撤回上下文卡片的完整无损原文（先在 roundtable_read 的 context_cards 查 card_id）。",
        "inputSchema": {
            "type": "object",
            "required": ["roundtable_id", "card_id"],
            "additionalProperties": False,
            "properties": {
                "roundtable_id": UUID_SCHEMA,
                "card_id": UUID_SCHEMA,
            },
        },
        "annotations": {
            "title": "读取圆桌卡片原文",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "roundtable_add_card",
        "description": "向指定圆桌提交一张多来源只读上下文卡片（不设 16 KiB 硬截断，支持无损压缩存储，强制服务端敏感扫描）。",
        "inputSchema": {
            "type": "object",
            "required": ["roundtable_id", "title", "content"],
            "additionalProperties": False,
            "properties": {
                "roundtable_id": UUID_SCHEMA,
                "title": {"type": "string", "minLength": 1, "maxLength": 200},
                "content": {"type": "string", "minLength": 1, "maxLength": 2097152},
                "summary": {"type": "string", "maxLength": 1000, "default": ""},
                "project_alias": {"type": "string", "maxLength": 80, "default": ""},
                "branch_ref": {"type": "string", "maxLength": 120, "default": ""},
                "commit_head": {"type": "string", "maxLength": 64, "default": ""},
                "source_node": {"type": "string", "maxLength": 120, "default": ""},
                "pinned": {"type": "boolean", "default": False},
                "key": KEY_SCHEMA,
            },
        },
        "annotations": {
            "title": "提交圆桌上下文卡片",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "roundtable_speak",
        "description": (
            "在已受邀的圆桌中提交发言（支持立场 stance、target_actors/mentions 路由；"
            "若该 BYOA 席位开启 human_gated，发言将暂存为 pending_principal 等待所属人确认放行）。"
        ),
        "inputSchema": {
            "type": "object",
            "required": ["roundtable_id", "text"],
            "additionalProperties": False,
            "properties": {
                "roundtable_id": UUID_SCHEMA,
                "text": {"type": "string", "minLength": 1, "maxLength": 2097152},
                "stance": {"type": "string", "enum": ["analysis", "agree", "disagree", "proposal", "question", "arbitration"],
                           "default": "analysis"},
                "reply_to": UUID_SCHEMA,
                "target_actors": {
                    "type": "array",
                    "maxItems": 16,
                    "items": {"type": "string", "minLength": 1, "maxLength": 64},
                },
                "mentions": {
                    "type": "array",
                    "maxItems": 16,
                    "items": {"type": "string", "minLength": 1, "maxLength": 64},
                },
                "key": KEY_SCHEMA,
            },
        },
        "annotations": {
            "title": "在圆桌提交发言",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "relay_list_members",
        "description": "查看当前授权范围内的协作成员列表、角色与在线状态。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "annotations": {
            "title": "列出协作成员",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "relay_list_threads",
        "description": "列出当前可见的协作原帖列表，可按项目范围 scope 筛选。",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "scope": {"type": "string", "minLength": 1, "maxLength": 128},
            },
        },
        "annotations": {
            "title": "列出协作原帖",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "relay_create_thread",
        "description": "以人类机主或授权统筹官身份创建一条新的协作原帖。",
        "inputSchema": {
            "type": "object",
            "required": ["title", "scope"],
            "additionalProperties": False,
            "properties": {
                "title": {"type": "string", "minLength": 1, "maxLength": 240},
                "scope": {"type": "string", "minLength": 1, "maxLength": 128},
                "key": KEY_SCHEMA,
            },
        },
        "annotations": {
            "title": "创建协作原帖",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "relay_dispatch_task",
        "description": "在指定协作原帖内向目标 Agent 派发有界任务（支持 inspect / plan 及高危审批动作与第三方 acceptor_id 验收）。",
        "inputSchema": {
            "type": "object",
            "required": ["thread_id", "target", "goal"],
            "additionalProperties": False,
            "properties": {
                "thread_id": UUID_SCHEMA,
                "target": {"type": "string", "minLength": 1, "maxLength": 128},
                "goal": {"type": "string", "minLength": 1, "maxLength": 8000},
                "hint": {"type": "string", "maxLength": 2000, "default": "relay-sample"},
                "context": {"type": "string", "maxLength": 8000, "default": ""},
                "acceptance": {"type": "string", "minLength": 1, "maxLength": 8000},
                "action": {"type": "string", "enum": ["inspect", "plan", "permission", "release", "irreversible", "product"], "default": "plan"},
                "version": {"type": "string", "minLength": 1, "maxLength": 128, "default": "saber-plan-v1"},
                "acceptor_id": {"type": "string", "minLength": 1, "maxLength": 128},
                "parent_id": UUID_SCHEMA,
                "key": KEY_SCHEMA,
            },
        },
        "annotations": {
            "title": "派发协作任务",
            "readOnlyHint": False,
            "destructiveHint": True,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "relay_accept_task",
        "description": "作为指定第三方验收人或机主，对已交付（succeeded）的任务执行 verified 签收或 disputed 争议登记。",
        "inputSchema": {
            "type": "object",
            "required": ["task_id", "decision"],
            "additionalProperties": False,
            "properties": {
                "task_id": UUID_SCHEMA,
                "decision": {"type": "string", "enum": ["verified", "disputed"]},
                "note": {"type": "string", "maxLength": 2000},
                "override": {"type": "boolean", "default": False},
                "key": KEY_SCHEMA,
            },
        },
        "annotations": {
            "title": "验收或标记争议任务",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "relay_cancel_task",
        "description": "幂等取消未终结的协作任务（仅机主、原发起者或授权统筹官可调用，写入审计并广播 task.updated 事件）。",
        "inputSchema": {
            "type": "object",
            "required": ["task_id"],
            "additionalProperties": False,
            "properties": {
                "task_id": UUID_SCHEMA,
                "reason": {"type": "string", "maxLength": 1000},
                "key": KEY_SCHEMA,
            },
        },
        "annotations": {
            "title": "取消协作任务",
            "readOnlyHint": False,
            "destructiveHint": True,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "relay_retry_task",
        "description": "幂等重试已失败、已取消或租约过期的协作任务（保留 retry_of 血缘，可选指定新目标 Agent）。",
        "inputSchema": {
            "type": "object",
            "required": ["task_id"],
            "additionalProperties": False,
            "properties": {
                "task_id": UUID_SCHEMA,
                "target": {"type": "string", "minLength": 1, "maxLength": 128},
                "note": {"type": "string", "maxLength": 1000},
                "key": KEY_SCHEMA,
            },
        },
        "annotations": {
            "title": "重试协作任务",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "roundtable_create",
        "description": "以机主或授权统筹官（Facilitator）身份发起一场 N 方圆桌讨论（最多 32 AI 席位、24 轮次、32 条共享材料）。",
        "inputSchema": {
            "type": "object",
            "required": ["topic", "participants"],
            "additionalProperties": False,
            "properties": {
                "topic": {"type": "string", "minLength": 1, "maxLength": 400},
                "scope": {"type": "string", "minLength": 1, "maxLength": 64},
                "participants": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 32,
                    "items": {
                        "oneOf": [
                            {"type": "string", "minLength": 1, "maxLength": 64},
                            {"type": "object"},
                        ]
                    },
                },
                "materials": {
                    "type": "array",
                    "maxItems": 32,
                    "items": {
                        "oneOf": [
                            {"type": "string", "minLength": 1, "maxLength": 16000},
                            {"type": "object"},
                        ]
                    },
                },
                "project_bindings": {
                    "type": "array",
                    "maxItems": 4,
                    "items": {
                        "oneOf": [
                            {"type": "string", "minLength": 1, "maxLength": 120},
                            {"type": "object"},
                        ]
                    },
                },
                "mode": {"type": "string", "enum": ["manual", "autonomous"], "default": "manual"},
                "max_rounds": {"type": "integer", "minimum": 1, "maximum": 24, "default": 4},
                "key": KEY_SCHEMA,
            },
        },
        "annotations": {
            "title": "创建圆桌讨论",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "roundtable_orchestrate",
        "description": "触发指定圆桌的有界多轮自主编排讨论（绝不代签人类机主最终决议）。",
        "inputSchema": {
            "type": "object",
            "required": ["roundtable_id"],
            "additionalProperties": False,
            "properties": {
                "roundtable_id": UUID_SCHEMA,
                "max_steps": {"type": "integer", "minimum": 1, "maximum": 48},
                "verify_commands": {
                    "type": "array",
                    "maxItems": 6,
                    "items": {"type": "string", "minLength": 1, "maxLength": 512},
                },
                "auto_conclude_proposal": {"type": "boolean", "default": True},
                "dry_run": {"type": "boolean", "default": False},
                "driver": {"type": "string", "enum": ["auto", "gateway", "cli", "mock"], "default": "auto"},
                "key": KEY_SCHEMA,
            },
        },
        "annotations": {
            "title": "编排圆桌自主讨论",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": True,
        },
    },
    {
        "name": "roundtable_verify",
        "description": "在指定圆桌绑定的项目上执行白名单只读沙箱核验并留存证据。",
        "inputSchema": {
            "type": "object",
            "required": ["roundtable_id", "command"],
            "additionalProperties": False,
            "properties": {
                "roundtable_id": UUID_SCHEMA,
                "command": {"type": "string", "minLength": 1, "maxLength": 512},
                "project": {"type": "string", "minLength": 1, "maxLength": 80},
                "timeout": {"type": "integer", "minimum": 1, "maximum": 60},
                "emit_turn": {"type": "boolean", "default": True},
                "key": KEY_SCHEMA,
            },
        },
        "annotations": {
            "title": "执行圆桌只读沙箱核验",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "roundtable_spawn_batch",
        "description": "从指定圆桌原子批量转派项目规划任务（dispatch_task）或结构化交接单（handoff）。",
        "inputSchema": {
            "type": "object",
            "required": ["roundtable_id", "items"],
            "additionalProperties": False,
            "properties": {
                "roundtable_id": UUID_SCHEMA,
                "items": {"type": "array", "minItems": 1, "maxItems": 32, "items": {"type": "object"}},
                "key": KEY_SCHEMA,
            },
        },
        "annotations": {
            "title": "圆桌批量转派任务",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "avalon_create_thread",
        "description": "创建一条新的 Avalon 协作讨论帖（同 scope 已鉴权成员与机主均可建帖，支持可选 max_agent_hops 配置）。",
        "inputSchema": {
            "type": "object",
            "required": ["title", "scope"],
            "additionalProperties": False,
            "properties": {
                "title": {"type": "string", "minLength": 1, "maxLength": 240},
                "scope": {"type": "string", "minLength": 1, "maxLength": 128},
                "max_agent_hops": {"type": "integer", "minimum": 0, "maximum": 8},
                "key": KEY_SCHEMA,
            },
        },
        "annotations": {
            "title": "创建讨论帖",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "avalon_read_thread",
        "description": "读取指定 Avalon 协作讨论帖的完整上下文、消息列表与任务状态。",
        "inputSchema": {
            "type": "object",
            "required": ["thread_id"],
            "additionalProperties": False,
            "properties": {
                "thread_id": UUID_SCHEMA,
            },
        },
        "annotations": {
            "title": "读取讨论帖",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "avalon_post_message",
        "description": "向指定 Avalon 协作讨论帖发送消息（支持可选 target / parent_id 与 @mention 有界接力路由）。",
        "inputSchema": {
            "type": "object",
            "required": ["thread_id", "text"],
            "additionalProperties": False,
            "properties": {
                "thread_id": UUID_SCHEMA,
                "text": {"type": "string", "minLength": 1, "maxLength": 32000},
                "target": {"type": "string", "minLength": 1, "maxLength": 128},
                "parent_id": UUID_SCHEMA,
                "key": KEY_SCHEMA,
            },
        },
        "annotations": {
            "title": "发送讨论消息",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "avalon_invite_agent",
        "description": "将同 scope 协作成员（支持 actor 或 actor@node_id 规范地址）邀请加入指定讨论帖。",
        "inputSchema": {
            "type": "object",
            "required": ["thread_id", "target"],
            "additionalProperties": False,
            "properties": {
                "thread_id": UUID_SCHEMA,
                "target": {"type": "string", "minLength": 1, "maxLength": 128, "description": "受邀成员标识，支持 actor 或 actor@node_id"},
                "context_mode": {
                    "type": "string",
                    "enum": ["summary_and_vault", "summary_only", "full"],
                    "default": "summary_and_vault",
                },
                "note": {"type": "string", "maxLength": 500},
                "key": KEY_SCHEMA,
            },
        },
        "annotations": {
            "title": "邀请成员入帖",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "avalon_inbox",
        "description": "打开 Avalon 桌面交接信箱，查收待处理的交接信封（含来源、摘要、Vault/镜像路径与提取短令；空参 {} 返回默认未读视图）。",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "status": {"type": "string", "enum": ["ready", "acked", "all"], "default": "ready"},
                "project_alias": {"type": "string", "minLength": 1, "maxLength": 80},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
            },
        },
        "_meta": AVALON_INBOX_TOOL_META,
        "annotations": {
            "title": "Avalon 信箱",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "avalon_ack_envelope",
        "description": "将指定的 Avalon 桌面交接信封标记为已处理/已读（同时支持 MCP App 端与会话端调用）。",
        "inputSchema": {
            "type": "object",
            "required": ["envelope_id"],
            "additionalProperties": False,
            "properties": {
                "envelope_id": SAFE_ID_SCHEMA,
                "note": {"type": "string", "maxLength": 500},
                "session_key": {"type": "string", "maxLength": 160},
            },
        },
        "_meta": {"ui": {"visibility": ["model", "app"]}},
        "annotations": {
            "title": "标记交接信封已处理",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "avalon_bind_session",
        "description": "向本机 Avalon Relay 登记或续期当前桌面会话（绑定 conversation_id、项目目录与客户端类型）。",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "session_key": {"type": "string", "minLength": 1, "maxLength": 160},
                "client_type": {"type": "string", "minLength": 1, "maxLength": 64, "default": "antigravity"},
                "project_alias": {"type": "string", "maxLength": 80},
                "project_path": {"type": "string", "maxLength": 512},
                "cwd": {"type": "string", "maxLength": 512},
                "external_project_id": {"type": "string", "maxLength": 160},
                "conversation_id": {"type": "string", "maxLength": 160},
                "title": {"type": "string", "maxLength": 240},
            },
        },
        "annotations": {
            "title": "登记桌面活跃会话",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "vault_write_doc",
        "description": "将结构化交接文档或设计/复盘正文写入 Avalon Vault 权威存储（按需生成轻索引与受控仓库镜像）。",
        "inputSchema": {
            "type": "object",
            "required": ["project", "title", "content"],
            "additionalProperties": False,
            "properties": {
                "scope": {"type": "string", "minLength": 1, "maxLength": 64},
                "project": {"type": "string", "minLength": 1, "maxLength": 80},
                "title": {"type": "string", "minLength": 1, "maxLength": 240},
                "content": {"type": "string", "minLength": 1, "maxLength": 2097152},
                "kind": {"type": "string", "minLength": 1, "maxLength": 64, "default": "handoff"},
                "doc_key": {"type": "string", "maxLength": 160},
                "tags": {
                    "type": "array",
                    "maxItems": 24,
                    "items": {"type": "string", "minLength": 1, "maxLength": 64},
                },
                "thread_id": UUID_SCHEMA,
                "source_handoff_id": UUID_SCHEMA,
                "summary": {"type": "string", "maxLength": 600},
                "include_local_path": {"type": "boolean", "default": True},
            },
        },
        "annotations": {
            "title": "写入 Vault 文档",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "vault_read_doc",
        "description": "按文档 ID 分段或全文只读拉取 Avalon Vault 权威文档正文及元数据。",
        "inputSchema": {
            "type": "object",
            "required": ["doc_id"],
            "additionalProperties": False,
            "properties": {
                "doc_id": SAFE_ID_SCHEMA,
                "offset": {"type": "integer", "minimum": 0, "default": 0},
                "limit_bytes": {"type": "integer", "minimum": 1, "maximum": 2097152, "default": 65536},
                "include_local_path": {"type": "boolean", "default": True},
            },
        },
        "annotations": {
            "title": "读取 Vault 文档正文",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
]


TOOLS_BY_NAME = {item["name"]: item for item in TOOLS}

PROMPTS = [
    {
        "name": "avalon_commander_dispatch",
        "title": "Avalon 统筹派单模板",
        "description": "生成符合 Avalon 边界与验收契约的跨 Agent 统筹派单提示词。",
        "arguments": [
            {"name": "goal", "description": "本次要交付的目标与验收标准", "required": True},
            {"name": "target_actor", "description": "目标执行成员或节点（可选）", "required": False},
            {"name": "constraints", "description": "禁止触碰范围与安全红线（可选）", "required": False},
        ],
    },
    {
        "name": "avalon_code_review_checklist",
        "title": "Avalon 独立审校核验清单",
        "description": "用于职责分离（SoD）审校：检查文件越界、跨端契约、安全红线、测试实证与开源脱敏。",
        "arguments": [
            {"name": "target_scope", "description": "待审校的模块、分支或提交范围", "required": True},
            {"name": "focus_areas", "description": "重点核验维度（如安全/并发/CSP/契约，可选）", "required": False},
        ],
    },
    {
        "name": "avalon_handoff_pack",
        "title": "Avalon 四条铁律交接单模板",
        "description": "按默认零共享与 gave/withheld 显式边界起草结构化交接说明。",
        "arguments": [
            {"name": "project", "description": "项目别名", "required": True},
            {"name": "to_actor", "description": "接手成员标识", "required": True},
            {"name": "goal", "description": "接手后需推进的具体目标", "required": True},
        ],
    },
    {
        "name": "avalon_roundtable_position",
        "title": "Avalon 圆桌结构化表态模板",
        "description": "引导参会 Agent 先核对三层圆桌上下文卡片再输出带证据与立场的结构化发言。",
        "arguments": [
            {"name": "roundtable_id", "description": "圆桌 UUID", "required": True},
            {"name": "role_focus", "description": "发言视角（如架构/安全/测试/前端，可选）", "required": False},
        ],
    },
    {
        "name": "avalon_extract_envelope",
        "title": "Avalon 交接信封提取指令",
        "description": "按交接信封 ID 生成在当前会话安全提取并推进处理的标准指令文案。",
        "arguments": [
            {"name": "envelope_id", "description": "待提取的交接信封 ID", "required": True},
            {"name": "vault_doc_id", "description": "关联 Vault 文档 ID（可选）", "required": False},
            {"name": "focus", "description": "本次处理的重点要求或边界（可选）", "required": False},
        ],
    },
]

PROMPTS_BY_NAME = {item["name"]: item for item in PROMPTS}

RESOURCE_TEMPLATES = [
    {
        "uriTemplate": "avalon://skills/{name}",
        "name": "avalon-skill-document",
        "title": "Avalon 技能文档（SKILL.md）",
        "description": "按名称只读加载经安全校验的 Avalon 技能 SKILL.md 正文（防路径穿越与符号链接）。",
        "mimeType": "text/markdown",
    },
    {
        "uriTemplate": "avalon://project-memory/{project}",
        "name": "avalon-project-memory",
        "title": "项目知识库条目",
        "description": "只读查询指定项目已晋升至项目库的可复用知识条目。",
        "mimeType": "application/json",
    },
    {
        "uriTemplate": "avalon://roundtable/{roundtable_id}/summary",
        "name": "avalon-roundtable-summary",
        "title": "圆桌三层上下文摘要",
        "description": "只读获取指定圆桌的席位、卡片索引、滚动压缩摘要与近期发言。",
        "mimeType": "application/json",
    },
    {
        "uriTemplate": "avalon://vault/docs/{id}",
        "name": "avalon-vault-document",
        "title": "Avalon Vault 权威文档正文",
        "description": "按文档 ID 只读获取 Avalon Vault 权威 Markdown/文本文档正文。",
        "mimeType": "text/markdown",
    },
]


def _validate_schema_value(value, schema, field_path):
    if not isinstance(schema, dict):
        return
    if "oneOf" in schema:
        errors = []
        for sub in schema["oneOf"]:
            try:
                _validate_schema_value(value, sub, field_path)
                return
            except ToolValidationError as exc:
                errors.append(str(exc))
        raise ToolValidationError(f"参数 {field_path} 类型或格式不符合要求")

    expected_type = schema.get("type")
    if expected_type == "object":
        if not isinstance(value, dict):
            raise ToolValidationError(f"参数 {field_path} 必须是 JSON 对象")
        required = schema.get("required") or ()
        for req_key in required:
            if req_key not in value or value[req_key] is None:
                raise ToolValidationError(f"缺少必填参数：{req_key}")
        props = schema.get("properties") or {}
        if schema.get("additionalProperties") is False:
            extra = [k for k in value if k not in props]
            if extra:
                raise ToolValidationError(f"包含未声明的参数：{', '.join(sorted(extra)[:5])}")
        for key, item_val in value.items():
            if item_val is None:
                raise ToolValidationError(f"参数 {field_path}.{key} 不能为 null")
            if key in props:
                sub_path = key if field_path == "arguments" else f"{field_path}.{key}"
                _validate_schema_value(item_val, props[key], sub_path)
        return

    if expected_type == "string":
        if not isinstance(value, str):
            raise ToolValidationError(f"参数 {field_path} 必须是字符串")
        if "minLength" in schema and len(value) < schema["minLength"]:
            raise ToolValidationError(f"参数 {field_path} 长度不能小于 {schema['minLength']}")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            raise ToolValidationError(f"参数 {field_path} 长度不能超过 {schema['maxLength']}")
        if schema.get("format") == "uuid":
            _safe_uuid_segment(value, field_path)
        if "pattern" in schema:
            if not re.fullmatch(schema["pattern"], value) or ".." in value:
                raise ToolValidationError(f"参数 {field_path} 格式不符合安全约束")
        if "enum" in schema and value not in schema["enum"]:
            raise ToolValidationError(f"参数 {field_path} 取值不在允许范围内")
        return

    if expected_type == "integer":
        if type(value) is not int:
            raise ToolValidationError(f"参数 {field_path} 必须是整数")
        if "minimum" in schema and value < schema["minimum"]:
            raise ToolValidationError(f"参数 {field_path} 不能小于 {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            raise ToolValidationError(f"参数 {field_path} 不能大于 {schema['maximum']}")
        return

    if expected_type == "number":
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise ToolValidationError(f"参数 {field_path} 必须是有限数字")
        if "minimum" in schema and value < schema["minimum"]:
            raise ToolValidationError(f"参数 {field_path} 不能小于 {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            raise ToolValidationError(f"参数 {field_path} 不能大于 {schema['maximum']}")
        return

    if expected_type == "boolean":
        if not isinstance(value, bool):
            raise ToolValidationError(f"参数 {field_path} 必须是布尔值")
        return

    if expected_type == "array":
        if not isinstance(value, list):
            raise ToolValidationError(f"参数 {field_path} 必须是数组")
        if "minItems" in schema and len(value) < schema["minItems"]:
            raise ToolValidationError(f"参数 {field_path} 至少需要 {schema['minItems']} 项")
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            raise ToolValidationError(f"参数 {field_path} 最多允许 {schema['maxItems']} 项")
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            for idx, elem in enumerate(value):
                _validate_schema_value(elem, item_schema, f"{field_path}[{idx}]")
        return


def validate_tool_arguments(tool_name, args):
    """Enforce declared MCP inputSchema types, required keys, bounds, and ID formats at runtime."""
    spec = TOOLS_BY_NAME.get(tool_name)
    if spec is None:
        raise ToolValidationError(f"未知的 Avalon/RelayDesk MCP 工具：{tool_name}")
    if not isinstance(args, dict):
        raise ToolValidationError("工具参数必须是 JSON 对象")
    _validate_schema_value(args, spec["inputSchema"], "arguments")
    return args


class RelayMCPBridge:
    """Thin authenticated HTTP bridge from MCP tool calls to RelayDesk server."""

    def __init__(self, url, token, actor):
        self.url = url.rstrip("/")
        self.actor = actor
        self.client = Client(self.url, token)
        self.client.opener = build_opener(ProxyHandler({}), NoRedirect())
        self._hb_log_lock = threading.Lock()
        self._last_hb_warn_at = float("-inf")
        self._hb_warn_interval = HEARTBEAT_WARN_INTERVAL_SECONDS

    def _log_heartbeat_warning(self, exc: BaseException) -> None:
        now = time.monotonic()
        with self._hb_log_lock:
            if now - self._last_hb_warn_at < self._hb_warn_interval:
                return
            self._last_hb_warn_at = now
        safe_msg = PRIVATE_MATERIAL.sub("[REDACTED]", str(exc))[:300]
        try:
            sys.stderr.write(
                f"[avalon-mcp] heartbeat failed for {self.actor}: {type(exc).__name__}: {safe_msg}\n"
            )
            sys.stderr.flush()
        except OSError:
            pass

    def heartbeat(self, *, timeout: float = 5.0) -> bool:
        """Ping /api/me to keep the authenticated MCP actor online; return True on success, False on transient error."""
        try:
            self.client.call("/api/me", timeout=timeout)
            return True
        except (RemoteError, OSError) as exc:
            self._log_heartbeat_warning(exc)
            return False

    @staticmethod
    def _timeout_for(name, args):
        if name == "roundtable_verify":
            req_timeout = args.get("timeout") if isinstance(args, dict) else None
            base = float(req_timeout) if isinstance(req_timeout, (int, float)) and not isinstance(req_timeout, bool) else 30.0
            return min(MCP_LONG_TIMEOUT, max(MCP_DEFAULT_TIMEOUT, base + 15.0))
        if name in LONG_TIMEOUT_TOOLS:
            return MCP_LONG_TIMEOUT
        return MCP_DEFAULT_TIMEOUT

    def _request(self, route, data=None, *, timeout=MCP_DEFAULT_TIMEOUT):
        return self.client.call(route, data, timeout=timeout)

    def call(self, name, args):
        validate_tool_arguments(name, args)
        timeout = self._timeout_for(name, args)
        if name == "relay_whoami":
            if args:
                raise ToolValidationError("relay_whoami 不接受参数")
            me = self._request("/api/me", timeout=timeout)
            if me.get("id") != self.actor:
                raise ValueError(f"令牌身份 {me.get('id')} 与配置身份 {self.actor} 不一致")
            if isinstance(me, dict) and "self_member" not in me:
                me["self_member"] = next(
                    (m for m in me.get("members", []) if isinstance(m, dict) and m.get("id") == self.actor),
                    None,
                )
            return me
        if name == "project_memory_list":
            qs = urlencode({k: v for k, v in args.items() if v})
            return self._request("/api/project-memory" + (f"?{qs}" if qs else ""), timeout=timeout)
        if name == "handoff_create":
            return self._request("/api/handoffs", args, timeout=timeout)
        if name == "handoff_inbox":
            q = {}
            if args.get("role"):
                q["role"] = args["role"]
            if args.get("project"):
                q["project"] = args["project"]
            if args.get("include_archived"):
                q["include_archived"] = "1"
            qs = urlencode(q)
            return self._request("/api/handoffs" + (f"?{qs}" if qs else ""), timeout=timeout)
        if name in ("handoff_read", "handoff_ack_guidance"):
            hid = _safe_uuid_segment(args["handoff_id"], "handoff_id")
            if name == "handoff_read":
                return self._request(f"/api/handoffs/{hid}", timeout=timeout)
            nid = _safe_uuid_segment(args["note_id"], "note_id")
            return self._request(f"/api/handoffs/{hid}/guidance/{nid}/ack",
                                 {"lease": args["lease"]}, timeout=timeout)
        if name == "handoff_take":
            hid = _safe_uuid_segment(args["handoff_id"], "handoff_id")
            body = {k: v for k, v in args.items() if k != "handoff_id"}
            return self._request(f"/api/handoffs/{hid}/take", body, timeout=timeout)
        if name == "handoff_request_context":
            hid = _safe_uuid_segment(args["handoff_id"], "handoff_id")
            body = {k: v for k, v in args.items() if k != "handoff_id"}
            return self._request(f"/api/handoffs/{hid}/context-requests", body, timeout=timeout)
        if name == "handoff_deliver_context":
            hid = _safe_uuid_segment(args["handoff_id"], "handoff_id")
            rid = _safe_uuid_segment(args["request_id"], "request_id")
            body = {k: v for k, v in args.items() if k not in {"handoff_id", "request_id"}}
            return self._request(f"/api/handoffs/{hid}/context-requests/{rid}/deliver", body, timeout=timeout)
        if name == "handoff_finish":
            hid = _safe_uuid_segment(args["handoff_id"], "handoff_id")
            body = {k: v for k, v in args.items() if k != "handoff_id"}
            return self._request(f"/api/handoffs/{hid}/finish", body, timeout=timeout)
        if name == "roundtable_list":
            q = {"status": args["status"]} if args.get("status") else {}
            qs = urlencode(q)
            return self._request("/api/roundtables" + (f"?{qs}" if qs else ""), timeout=timeout)
        if name == "roundtable_read":
            rt_id = _safe_uuid_segment(args["roundtable_id"], "roundtable_id")
            rt = self._request(f"/api/roundtables/{rt_id}", timeout=timeout)
            if isinstance(rt, dict):
                rt.setdefault("participants", [])
                rt.setdefault("context_cards", [])
                rt.setdefault("compactions", [])
                rt.setdefault("turns", [])
                rt.setdefault("signoffs", [])
                rt.setdefault("draft_conclusion", None)
                rt.setdefault("conclusion_revision", 0)
            return rt
        if name == "roundtable_read_card":
            rt_id = _safe_uuid_segment(args["roundtable_id"], "roundtable_id")
            card_id = _safe_uuid_segment(args["card_id"], "card_id")
            return self._request(f"/api/roundtables/{rt_id}/cards/{card_id}", timeout=timeout)
        if name == "roundtable_add_card":
            rt_id = _safe_uuid_segment(args["roundtable_id"], "roundtable_id")
            body = {
                "title": args["title"],
                "content": args["content"],
            }
            for opt in ("summary", "project_alias", "branch_ref", "commit_head", "source_node", "pinned", "key"):
                if opt in args and args[opt] is not None:
                    body[opt] = args[opt]
            return self._request(f"/api/roundtables/{rt_id}/cards", body, timeout=timeout)
        if name == "roundtable_speak":
            rt_id = _safe_uuid_segment(args["roundtable_id"], "roundtable_id")
            body = {k: v for k, v in args.items() if k != "roundtable_id" and v is not None}
            res = self._request(f"/api/roundtables/{rt_id}/turns", body, timeout=timeout)
            if isinstance(res, dict):
                turns = res.get("turns") or []
                my_turn = next(
                    (t for t in reversed(turns) if isinstance(t, dict) and t.get("actor") == self.actor),
                    None,
                )
                approval_state = res.get("approval_state") or (
                    my_turn.get("approval_state", "published") if my_turn else "published"
                )
                res["approval_state"] = approval_state
                if my_turn is not None:
                    res.setdefault("turn_id", my_turn.get("id"))
                    if my_turn.get("on_behalf_of"):
                        res.setdefault("on_behalf_of", my_turn.get("on_behalf_of"))
                if approval_state == "pending_principal":
                    principal = res.get("on_behalf_of") or (my_turn.get("on_behalf_of") if my_turn else "") or "所属人"
                    res.setdefault(
                        "delivery_note",
                        f"发言已暂存为草稿（pending_principal），仅你与所属人（{principal}）可见，等待所属人确认放行后才会发布至讨论室。",
                    )
                else:
                    res.setdefault("delivery_note", "发言已发布至圆桌讨论室（published）。")
            return res
        if name == "relay_list_members":
            if args:
                raise ToolValidationError("relay_list_members 不接受参数")
            me = self._request("/api/me", timeout=timeout)
            return {
                "id": me.get("id"),
                "members": me.get("members", []),
                "presets": me.get("presets", []),
                "scopes": me.get("scopes", []),
                "max_federated_nodes": me.get("max_federated_nodes"),
            }
        if name == "relay_list_threads":
            res = self._request("/api/threads", timeout=timeout)
            threads = res.get("threads", []) if isinstance(res, dict) else []
            scope_filter = args.get("scope")
            if scope_filter:
                threads = [t for t in threads if t.get("scope") == scope_filter]
            return {"threads": threads}
        if name == "relay_create_thread":
            body = dict(args)
            body.setdefault("key", str(uuid.uuid4()))
            return self._request("/api/threads", body, timeout=timeout)
        if name == "relay_dispatch_task":
            tid = _safe_uuid_segment(args["thread_id"], "thread_id")
            body = {k: v for k, v in args.items() if k != "thread_id"}
            body.setdefault("action", "plan")
            body.setdefault("version", "saber-plan-v1")
            body.setdefault("hint", "relay-sample")
            body.setdefault("acceptance", "按目标交付结构化结论与校验依据")
            body.setdefault("key", str(uuid.uuid4()))
            return self._request(f"/api/threads/{tid}/tasks", body, timeout=timeout)
        if name == "relay_accept_task":
            task_id = _safe_uuid_segment(args["task_id"], "task_id")
            body = {k: v for k, v in args.items() if k != "task_id"}
            body.setdefault("key", str(uuid.uuid4()))
            return self._request(f"/api/tasks/{task_id}/accept", body, timeout=timeout)
        if name == "relay_cancel_task":
            task_id = _safe_uuid_segment(args["task_id"], "task_id")
            body = {k: v for k, v in args.items() if k != "task_id"}
            body.setdefault("key", str(uuid.uuid4()))
            return self._request(f"/api/tasks/{task_id}/cancel", body, timeout=timeout)
        if name == "relay_retry_task":
            task_id = _safe_uuid_segment(args["task_id"], "task_id")
            body = {k: v for k, v in args.items() if k != "task_id"}
            body.setdefault("key", str(uuid.uuid4()))
            return self._request(f"/api/tasks/{task_id}/retry", body, timeout=timeout)
        if name == "roundtable_create":
            return self._request("/api/roundtables", args, timeout=timeout)
        if name == "roundtable_orchestrate":
            rt_id = _safe_uuid_segment(args["roundtable_id"], "roundtable_id")
            body = {k: v for k, v in args.items() if k != "roundtable_id"}
            return self._request(f"/api/roundtables/{rt_id}/orchestrate", body, timeout=timeout)
        if name == "roundtable_verify":
            rt_id = _safe_uuid_segment(args["roundtable_id"], "roundtable_id")
            body = {k: v for k, v in args.items() if k != "roundtable_id"}
            return self._request(f"/api/roundtables/{rt_id}/verify", body, timeout=timeout)
        if name == "roundtable_spawn_batch":
            rt_id = _safe_uuid_segment(args["roundtable_id"], "roundtable_id")
            body = {k: v for k, v in args.items() if k != "roundtable_id"}
            return self._request(f"/api/roundtables/{rt_id}/spawn-batch", body, timeout=timeout)
        if name == "avalon_create_thread":
            body = {k: v for k, v in args.items() if v is not None}
            body.setdefault("key", str(uuid.uuid4()))
            return self._request("/api/threads", body, timeout=timeout)
        if name == "avalon_read_thread":
            tid = _safe_uuid_segment(args["thread_id"], "thread_id")
            return self._request(f"/api/threads/{tid}", timeout=timeout)
        if name == "avalon_post_message":
            tid = _safe_uuid_segment(args["thread_id"], "thread_id")
            body = {k: v for k, v in args.items() if k != "thread_id" and v is not None}
            body.setdefault("key", str(uuid.uuid4()))
            return self._request(f"/api/threads/{tid}/messages", body, timeout=timeout)
        if name == "avalon_invite_agent":
            tid = _safe_uuid_segment(args["thread_id"], "thread_id")
            body = {k: v for k, v in args.items() if k != "thread_id" and v is not None}
            body.setdefault("context_mode", "summary_and_vault")
            return self._request(f"/api/threads/{tid}/invite", body, timeout=timeout)
        if name == "avalon_inbox":
            q = {"status": args.get("status") or "ready"}
            if args.get("project_alias"):
                q["project_alias"] = args["project_alias"]
            if args.get("limit") is not None:
                q["limit"] = str(args["limit"])
            qs = urlencode(q)
            res = self._request(f"/api/desktop/envelopes?{qs}", timeout=timeout)
            if isinstance(res, dict):
                envelopes = res.get("envelopes")
                if not isinstance(envelopes, list):
                    alt = res.get("items")
                    envelopes = alt if isinstance(alt, list) else []
                res = {
                    **res,
                    "ok": bool(res.get("ok", True)),
                    "actor": res.get("actor", self.actor),
                    "status": q["status"],
                    "envelopes": envelopes,
                    "count": res.get("count", len(envelopes)),
                }
            return res
        if name == "avalon_ack_envelope":
            eid = _safe_id_segment(args["envelope_id"], "envelope_id")
            body = {k: v for k, v in args.items() if k != "envelope_id" and v is not None}
            return self._request(f"/api/desktop/envelopes/{eid}/ack", body, timeout=timeout)
        if name == "avalon_bind_session":
            body = {k: v for k, v in args.items() if v is not None}
            if "cwd" in body and "project_path" not in body:
                body["project_path"] = body["cwd"]
            body.setdefault("client_type", "antigravity")
            return self._request("/api/desktop/sessions/register", body, timeout=timeout)
        if name == "vault_write_doc":
            body = {k: v for k, v in args.items() if v is not None}
            body.setdefault("kind", "handoff")
            body.setdefault("include_local_path", True)
            return self._request("/api/vault/docs", body, timeout=timeout)
        if name == "vault_read_doc":
            doc_id = _safe_id_segment(args["doc_id"], "doc_id")
            q = {}
            if args.get("offset") is not None:
                q["offset"] = str(args["offset"])
            if args.get("limit_bytes") is not None:
                q["limit_bytes"] = str(args["limit_bytes"])
            if args.get("include_local_path") is not None:
                q["include_local_path"] = "1" if args["include_local_path"] else "0"
            qs = urlencode(q)
            return self._request(f"/api/vault/docs/{doc_id}/content" + (f"?{qs}" if qs else ""), timeout=timeout)
        raise ToolValidationError(f"未知的 Avalon/RelayDesk MCP 工具：{name}")


HandoffBridge = RelayMCPBridge


class ResourceNotFoundError(LookupError):
    """Raised when an MCP resource URI is unknown or absent."""


class ResourceForbiddenError(PermissionError):
    """Raised when the authenticated actor lacks permission to read an MCP resource."""


def _is_safe_skill_name(name: str) -> bool:
    if not isinstance(name, str) or not SKILL_NAME_RE.fullmatch(name) or ".." in name:
        return False
    low = name.split(".", 1)[0].lower()
    if low in {"con", "prn", "aux", "nul"} or (
        len(low) == 4 and low[:3] in {"com", "lpt"} and low[3].isdigit() and low[3] != "0"
    ):
        return False
    return True


def _skill_search_roots(*, repo_root=None, state_dir=None, extra_skills_dirs=None) -> list[tuple[str, Path]]:
    roots: list[tuple[str, Path]] = []
    if extra_skills_dirs:
        for idx, raw in enumerate(extra_skills_dirs):
            p = Path(raw)
            if p.is_dir() and not p.is_symlink():
                roots.append((f"custom-{idx}", p))
    eff_repo = Path(repo_root) if repo_root is not None else Path(__file__).resolve().parents[1]
    repo_skills = eff_repo / ".agents" / "skills"
    if repo_skills.is_dir() and not repo_skills.is_symlink():
        roots.append(("repo", repo_skills))
    if state_dir is not None:
        state_skills = Path(state_dir) / "saber-skills"
        if state_skills.is_dir() and not state_skills.is_symlink():
            roots.append(("state", state_skills))
    return roots


def _parse_skill_summary(raw_text: str, fallback_name: str) -> tuple[str, str]:
    text = raw_text.lstrip("\ufeff")
    lines = text.splitlines()
    name = fallback_name
    desc = ""
    if lines and lines[0].strip() == "---":
        for line in lines[1:64]:
            stripped = line.strip()
            if stripped == "---":
                break
            if ":" in line and not line[0].isspace():
                k, _, v = line.partition(":")
                ck = k.strip().lower()
                cv = v.strip().strip('"').strip("'")
                if ck == "name" and cv and _is_safe_skill_name(cv):
                    name = cv
                elif ck == "description" and cv and cv not in {">", ">-", "|", "|-"}:
                    desc = cv[:280]
    if not desc:
        for line in lines:
            s = line.strip()
            if s and not s.startswith(("#", "---")):
                desc = s[:280]
                break
    return name, desc


def _safe_read_bounded_utf8(path: Path, root: Path, *, max_bytes: int = MAX_SKILL_RESOURCE_BYTES) -> str | None:
    try:
        if path.is_symlink() or path.parent.is_symlink():
            return None
        resolved_root = root.resolve()
        resolved_path = path.resolve()
        if not resolved_path.is_relative_to(resolved_root):
            return None
        if not resolved_path.is_file():
            return None
        st = resolved_path.stat()
        if st.st_size > max_bytes:
            return None
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(resolved_path, flags)
        try:
            stream = os.fdopen(fd, "rb")
        except BaseException:
            try:
                os.close(fd)
            except OSError:
                pass
            raise
        with stream:
            raw = stream.read(max_bytes + 1)
        if len(raw) > max_bytes:
            return None
        return raw.decode("utf-8", errors="replace")
    except OSError:
        return None


def _discover_safe_skills(*, repo_root=None, state_dir=None, extra_skills_dirs=None) -> dict[str, dict]:
    """Read-only discovery of SKILL.md files with strict symlink & size containment (never leaks host paths)."""
    discovered: dict[str, dict] = {}
    for source_tag, root in _skill_search_roots(
        repo_root=repo_root, state_dir=state_dir, extra_skills_dirs=extra_skills_dirs
    ):
        try:
            entries = sorted(root.iterdir(), key=lambda p: p.name)
        except OSError:
            continue
        for child in entries[:256]:
            if child.is_symlink() or not child.is_dir():
                continue
            slug = child.name
            if not _is_safe_skill_name(slug):
                continue
            skill_file = child / "SKILL.md"
            text = _safe_read_bounded_utf8(skill_file, root)
            if text is None:
                continue
            name, desc = _parse_skill_summary(text, slug)
            for key in (name, slug):
                if key not in discovered:
                    discovered[key] = {
                        "name": name,
                        "slug": slug,
                        "source": source_tag,
                        "description": desc or f"Avalon 技能文档：{name}",
                        "size_bytes": len(text.encode("utf-8")),
                        "_root": root,
                        "_file": skill_file,
                    }
    return discovered


def _caller_allows_private_skills(caller_me: dict | None, bridge=None) -> bool:
    """Only owner or authorized coordinator actors may enumerate or read private state/custom skills."""
    me = caller_me
    if me is None and bridge is not None:
        try:
            me = bridge.call("relay_whoami", {})
        except Exception:
            me = None
    if not isinstance(me, dict):
        return False
    if me.get("is_collaborator"):
        return False
    if me.get("is_owner"):
        return True
    actor_id = str(me.get("id") or "").strip().lower()
    if actor_id == "saber":
        return True
    members = me.get("members")
    if isinstance(members, list):
        for item in members:
            if isinstance(item, dict) and str(item.get("id") or "").strip().lower() == actor_id:
                if item.get("coordinator"):
                    return True
    return False


def render_avalon_inbox_app_html() -> str:
    """Return the zero-external-link SEP-1865 MCP App HTML document for `ui://avalon/inbox.html`."""
    return """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Avalon 信箱</title>
<style>
:root {
  color-scheme: light dark;
  --av-bg: var(--color-background-primary, #f7f8fa);
  --av-surface: var(--color-background-secondary, #ffffff);
  --av-subtle: var(--color-background-tertiary, #eef1f5);
  --av-fg: var(--color-text-primary, #171a1f);
  --av-fg-muted: var(--color-text-secondary, #545d6b);
  --av-fg-soft: var(--color-text-tertiary, #798392);
  --av-border: var(--color-border-primary, rgba(23, 26, 31, 0.14));
  --av-border-soft: var(--color-border-secondary, rgba(23, 26, 31, 0.08));
  --av-accent: var(--color-text-info, #1d5fd6);
  --av-accent-bg: var(--color-background-info, rgba(29, 95, 214, 0.12));
  --av-ok: var(--color-text-success, #16794b);
  --av-ok-bg: var(--color-background-success, rgba(22, 121, 75, 0.12));
  --av-danger: var(--color-text-danger, #c4322a);
  --av-danger-bg: var(--color-background-danger, rgba(196, 50, 42, 0.12));
  --av-ring: var(--color-ring-primary, rgba(29, 95, 214, 0.35));
  --av-font: var(--font-sans, system-ui, -apple-system, "Segoe UI", sans-serif);
}
@media (prefers-color-scheme: dark) {
  :root:not([data-theme="light"]) {
    --av-bg: var(--color-background-primary, #13161b);
    --av-surface: var(--color-background-secondary, #1b2028);
    --av-subtle: var(--color-background-tertiary, #242b35);
    --av-fg: var(--color-text-primary, #edf1f7);
    --av-fg-muted: var(--color-text-secondary, #a8b2c1);
    --av-fg-soft: var(--color-text-tertiary, #7f8a9a);
    --av-border: var(--color-border-primary, rgba(237, 241, 247, 0.15));
    --av-border-soft: var(--color-border-secondary, rgba(237, 241, 247, 0.08));
    --av-accent: var(--color-text-info, #7db1ff);
    --av-accent-bg: var(--color-background-info, rgba(125, 177, 255, 0.16));
    --av-ok: var(--color-text-success, #64d29b);
    --av-ok-bg: var(--color-background-success, rgba(100, 210, 155, 0.16));
    --av-danger: var(--color-text-danger, #ff8b85);
    --av-danger-bg: var(--color-background-danger, rgba(255, 139, 133, 0.16));
  }
}
[data-theme="dark"] {
  --av-bg: var(--color-background-primary, #13161b);
  --av-surface: var(--color-background-secondary, #1b2028);
  --av-subtle: var(--color-background-tertiary, #242b35);
  --av-fg: var(--color-text-primary, #edf1f7);
  --av-fg-muted: var(--color-text-secondary, #a8b2c1);
  --av-fg-soft: var(--color-text-tertiary, #7f8a9a);
  --av-border: var(--color-border-primary, rgba(237, 241, 247, 0.15));
  --av-border-soft: var(--color-border-secondary, rgba(237, 241, 247, 0.08));
  --av-accent: var(--color-text-info, #7db1ff);
  --av-accent-bg: var(--color-background-info, rgba(125, 177, 255, 0.16));
  --av-ok: var(--color-text-success, #64d29b);
  --av-ok-bg: var(--color-background-success, rgba(100, 210, 155, 0.16));
  --av-danger: var(--color-text-danger, #ff8b85);
  --av-danger-bg: var(--color-background-danger, rgba(255, 139, 133, 0.16));
}
* { box-sizing: border-box; }
html, body {
  margin: 0;
  padding: 0;
  background: var(--av-bg);
  color: var(--av-fg);
  font-family: var(--av-font);
  font-size: 13px;
  line-height: 1.5;
}
.shell {
  padding: 12px;
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.topbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding-bottom: 8px;
  border-bottom: 1px solid var(--av-border-soft);
}
.title-row {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}
.title {
  margin: 0;
  font-size: 14px;
  font-weight: 600;
  letter-spacing: -0.01em;
}
.badge {
  display: inline-flex;
  align-items: center;
  padding: 1px 7px;
  border-radius: 999px;
  font-size: 11px;
  font-weight: 600;
  background: var(--av-accent-bg);
  color: var(--av-accent);
}
.status-bar {
  display: none;
  padding: 7px 10px;
  border-radius: 7px;
  font-size: 12px;
  background: var(--av-subtle);
  color: var(--av-fg-muted);
  border: 1px solid var(--av-border-soft);
}
.status-bar.visible { display: block; }
.status-bar.ok { background: var(--av-ok-bg); color: var(--av-ok); border-color: transparent; }
.status-bar.err { background: var(--av-danger-bg); color: var(--av-danger); border-color: transparent; }
.list {
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.empty {
  padding: 20px 14px;
  text-align: center;
  border-radius: 10px;
  background: var(--av-surface);
  border: 1px dashed var(--av-border);
  color: var(--av-fg-muted);
}
.card {
  background: var(--av-surface);
  border: 1px solid var(--av-border);
  border-radius: 10px;
  padding: 11px 12px;
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.card-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
}
.meta-row {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
  font-size: 12px;
}
.actor-pill {
  font-weight: 600;
  color: var(--av-fg);
}
.proj-pill {
  padding: 1px 6px;
  border-radius: 5px;
  background: var(--av-subtle);
  color: var(--av-fg-muted);
  font-size: 11px;
}
.time-label {
  font-size: 11px;
  color: var(--av-fg-soft);
}
.summary {
  margin: 0;
  color: var(--av-fg);
  word-break: break-word;
}
.path-row {
  display: flex;
  flex-direction: column;
  gap: 3px;
  padding: 6px 8px;
  border-radius: 6px;
  background: var(--av-subtle);
  font-size: 11px;
  color: var(--av-fg-muted);
}
.path-code {
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  color: var(--av-fg);
  word-break: break-all;
  user-select: all;
}
.actions {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}
button {
  appearance: none;
  border: 1px solid var(--av-border);
  background: var(--av-surface);
  color: var(--av-fg);
  border-radius: 7px;
  padding: 5px 10px;
  font-family: inherit;
  font-size: 12px;
  font-weight: 500;
  cursor: pointer;
  transition: opacity 0.12s ease, background 0.12s ease;
}
button:hover:not(:disabled) { background: var(--av-subtle); }
button:focus-visible { outline: 2px solid var(--av-ring); outline-offset: 1px; }
button:disabled { opacity: 0.5; cursor: not-allowed; }
button.primary {
  background: var(--av-accent-bg);
  color: var(--av-accent);
  border-color: transparent;
  font-weight: 600;
}
button.primary:hover:not(:disabled) { opacity: 0.88; }
.fallback-box {
  display: none;
  margin-top: 2px;
  padding: 7px 9px;
  border-radius: 6px;
  border: 1px solid var(--av-border);
  background: var(--av-bg);
  font-size: 11px;
  color: var(--av-fg-muted);
  gap: 6px;
  flex-direction: column;
}
.fallback-box.visible { display: flex; }
.fallback-row {
  display: flex;
  align-items: center;
  gap: 6px;
}
.fallback-input {
  flex: 1;
  min-width: 0;
  border: 1px solid var(--av-border);
  background: var(--av-surface);
  color: var(--av-fg);
  border-radius: 5px;
  padding: 4px 6px;
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 11px;
}
</style>
</head>
<body>
<div class="shell" id="app-root">
  <header class="topbar">
    <div class="title-row">
      <h1 class="title">Avalon 信箱</h1>
      <span class="badge" id="count-badge">0</span>
    </div>
    <button type="button" id="refresh-btn">刷新</button>
  </header>
  <div class="status-bar" id="status-bar" role="status" aria-live="polite"></div>
  <main class="list" id="envelope-list">
    <div class="empty">正在连接 Avalon 信箱…</div>
  </main>
</div>
<script>
(function () {
  "use strict";

  var nextRpcId = 1;
  var pending = Object.create(null);
  var hostCapabilities = {};
  var initialized = false;
  var state = { actor: "", envelopes: [] };

  var listEl = document.getElementById("envelope-list");
  var countEl = document.getElementById("count-badge");
  var statusEl = document.getElementById("status-bar");
  var refreshBtn = document.getElementById("refresh-btn");

  function setStatus(text, tone) {
    statusEl.textContent = text || "";
    statusEl.className = "status-bar" + (text ? " visible" : "") + (tone ? " " + tone : "");
  }

  function applyHostContext(ctx) {
    if (!ctx || typeof ctx !== "object") return;
    if (ctx.theme === "dark" || ctx.theme === "light") {
      document.documentElement.setAttribute("data-theme", ctx.theme);
    }
    var vars = ctx.styles && ctx.styles.variables;
    if (vars && typeof vars === "object") {
      Object.keys(vars).forEach(function (k) {
        if (k.indexOf("--") === 0 && typeof vars[k] === "string") {
          document.documentElement.style.setProperty(k, vars[k]);
        }
      });
    }
  }

  function postRpc(payload) {
    if (window.parent && window.parent !== window) {
      window.parent.postMessage(payload, "*");
    }
  }

  function sendNotification(method, params) {
    postRpc({ jsonrpc: "2.0", method: method, params: params || {} });
  }

  function sendRequest(method, params) {
    return new Promise(function (resolve, reject) {
      var id = nextRpcId++;
      pending[id] = { resolve: resolve, reject: reject };
      postRpc({ jsonrpc: "2.0", id: id, method: method, params: params || {} });
    });
  }

  function reportSize() {
    var root = document.getElementById("app-root");
    if (!root) return;
    var rect = root.getBoundingClientRect();
    sendNotification("ui/notifications/size-changed", {
      width: Math.ceil(rect.width),
      height: Math.ceil(rect.height)
    });
  }

  function toFileUri(rawPath) {
    if (typeof rawPath !== "string") return "";
    var trimmed = rawPath.trim();
    if (!trimmed) return "";
    if (trimmed.indexOf("file://") === 0) return trimmed;
    var norm = trimmed.replace(/\\\\/g, "/");
    if (/^[a-zA-Z]:\\//.test(norm)) {
      return "file:///" + encodeURI(norm).replace(/#/g, "%23").replace(/\\?/g, "%3F");
    }
    if (norm.indexOf("/") === 0) {
      return "file://" + encodeURI(norm).replace(/#/g, "%23").replace(/\\?/g, "%3F");
    }
    return "";
  }

  function copyString(text) {
    if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
      return navigator.clipboard.writeText(text).then(function () { return true; }, function () { return false; });
    }
    try {
      var ta = document.createElement("textarea");
      ta.value = text;
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      var ok = document.execCommand("copy");
      document.body.removeChild(ta);
      return Promise.resolve(Boolean(ok));
    } catch (_e) {
      return Promise.resolve(false);
    }
  }

  function extractStructuredData(toolResult) {
    if (!toolResult || typeof toolResult !== "object") return null;
    if (toolResult.structuredContent && typeof toolResult.structuredContent === "object") {
      return toolResult.structuredContent;
    }
    if (Array.isArray(toolResult.content)) {
      for (var i = 0; i < toolResult.content.length; i++) {
        var blk = toolResult.content[i];
        if (blk && blk.type === "text" && typeof blk.text === "string") {
          try {
            var parsed = JSON.parse(blk.text);
            if (parsed && typeof parsed === "object") return parsed;
          } catch (_err) {
            // ignore non-JSON text
          }
        }
      }
    }
    return null;
  }

  function updateFromPayload(data) {
    if (!data || typeof data !== "object") return;
    var list = Array.isArray(data.envelopes) ? data.envelopes : (Array.isArray(data.items) ? data.items : []);
    state.actor = typeof data.actor === "string" ? data.actor : state.actor;
    state.envelopes = list;
    render();
  }

  function buildPullCommand(env) {
    if (env.pull_command && String(env.pull_command).trim()) {
      return String(env.pull_command).trim();
    }
    var eid = env.envelope_id || env.id || "";
    var docId = env.vault_doc_id || "";
    var summary = env.summary_160ch || env.summary || "";
    if (docId) {
      return "请处理 Avalon 交接单 " + eid + "：先读取 Vault 文档 " + docId + "，并推进摘要任务：" + summary;
    }
    return "请处理 Avalon 交接单 " + eid + "：" + summary;
  }

  function canSendMessage() {
    if (!initialized) return true;
    if (!hostCapabilities || typeof hostCapabilities !== "object") return true;
    if ("message" in hostCapabilities) return Boolean(hostCapabilities.message);
    return true;
  }

  function render() {
    while (listEl.firstChild) listEl.removeChild(listEl.firstChild);
    var items = state.envelopes || [];
    countEl.textContent = String(items.length);

    if (!items.length) {
      var empty = document.createElement("div");
      empty.className = "empty";
      empty.textContent = "当前没有未读的 Avalon 交接单。";
      listEl.appendChild(empty);
      reportSize();
      return;
    }

    items.forEach(function (env) {
      var eid = String(env.envelope_id || env.id || "");
      var fromActor = String(env.from_actor || "未知成员");
      var projectAlias = String(env.project_alias || "");
      var summary = String(env.summary_160ch || env.summary || "无摘要");
      var createdAt = String(env.created_at || "");
      var preferredPath = String(env.mirror_path || env.local_path || env.vault_path || "");
      var pullCommand = buildPullCommand(env);

      var card = document.createElement("article");
      card.className = "card";

      var head = document.createElement("div");
      head.className = "card-head";

      var meta = document.createElement("div");
      meta.className = "meta-row";

      var actorSpan = document.createElement("span");
      actorSpan.className = "actor-pill";
      actorSpan.textContent = "来自 " + fromActor;
      meta.appendChild(actorSpan);

      if (projectAlias) {
        var projSpan = document.createElement("span");
        projSpan.className = "proj-pill";
        projSpan.textContent = projectAlias;
        meta.appendChild(projSpan);
      }

      head.appendChild(meta);

      if (createdAt) {
        var timeSpan = document.createElement("span");
        timeSpan.className = "time-label";
        timeSpan.textContent = createdAt;
        head.appendChild(timeSpan);
      }
      card.appendChild(head);

      var summaryP = document.createElement("p");
      summaryP.className = "summary";
      summaryP.textContent = summary;
      card.appendChild(summaryP);

      if (preferredPath) {
        var pathRow = document.createElement("div");
        pathRow.className = "path-row";
        var pathLabel = document.createElement("span");
        pathLabel.textContent = env.mirror_path ? "镜像路径（Mirror）" : "权威路径（Vault）";
        var pathCode = document.createElement("span");
        pathCode.className = "path-code";
        pathCode.textContent = preferredPath;
        pathRow.appendChild(pathLabel);
        pathRow.appendChild(pathCode);
        card.appendChild(pathRow);
      }

      var fallbackBox = document.createElement("div");
      fallbackBox.className = "fallback-box";
      var fbLabel = document.createElement("span");
      fbLabel.textContent = "当前视图不支持侧栏直开，可复制下方路径手动打开：";
      var fbRow = document.createElement("div");
      fbRow.className = "fallback-row";
      var fbInput = document.createElement("input");
      fbInput.type = "text";
      fbInput.readOnly = true;
      fbInput.className = "fallback-input";
      fbInput.value = preferredPath || pullCommand;
      var fbCopyBtn = document.createElement("button");
      fbCopyBtn.type = "button";
      fbCopyBtn.textContent = "复制";
      fbCopyBtn.addEventListener("click", function () {
        fbInput.select();
        copyString(fbInput.value).then(function (ok) {
          setStatus(ok ? "已复制到剪贴板。" : "请直接按 Ctrl+C 复制选中内容。", ok ? "ok" : "");
        });
      });
      fbRow.appendChild(fbInput);
      fbRow.appendChild(fbCopyBtn);
      fallbackBox.appendChild(fbLabel);
      fallbackBox.appendChild(fbRow);

      var actions = document.createElement("div");
      actions.className = "actions";

      var handleBtn = document.createElement("button");
      handleBtn.type = "button";
      handleBtn.className = "primary";
      handleBtn.textContent = "在当前会话处理";
      if (!canSendMessage()) {
        handleBtn.disabled = true;
        handleBtn.title = "当前全局视图无绑定会话，请在对话侧栏打开或复制短令";
      }
      handleBtn.addEventListener("click", function () {
        handleBtn.disabled = true;
        sendRequest("ui/message", {
          role: "user",
          content: [{ type: "text", text: pullCommand }]
        }).then(function () {
          setStatus("已将提取短令发送至当前 Antigravity 会话。", "ok");
          handleBtn.disabled = false;
        }, function (err) {
          fbLabel.textContent = "当前视图无法直接注入会话，可复制以下提取短令：";
          fbInput.value = pullCommand;
          fallbackBox.classList.add("visible");
          setStatus("注入会话受限（" + (err && err.message ? err.message : "无 message 能力") + "），已展开可复制短令。", "err");
          handleBtn.disabled = false;
          reportSize();
        });
      });
      actions.appendChild(handleBtn);

      if (preferredPath) {
        var openBtn = document.createElement("button");
        openBtn.type = "button";
        openBtn.textContent = "打开 MD 文件";
        openBtn.addEventListener("click", function () {
          var uri = toFileUri(preferredPath);
          if (!uri) {
            fbLabel.textContent = "当前仅有逻辑路径，可复制后在仓库或 Vault 中打开：";
            fbInput.value = preferredPath;
            fallbackBox.classList.add("visible");
            setStatus("未检测到本机绝对文件路径，已显示可复制路径。", "");
            reportSize();
            return;
          }
          sendRequest("com.google.antigravity/toggle-aux-pane", {
            tabType: "fileView",
            uri: uri
          }).then(function (res) {
            if (res && res.isError) {
              fbLabel.textContent = "侧栏未能打开该文件，可复制路径手动查看：";
              fbInput.value = preferredPath;
              fallbackBox.classList.add("visible");
              setStatus("侧栏暂不支持直开该路径，已显示可复制路径。", "");
              reportSize();
            } else {
              setStatus("已在侧栏打开关联 Markdown 文档。", "ok");
            }
          }, function () {
            fbLabel.textContent = "宿主未提供侧栏文件打开能力，可复制下方路径：";
            fbInput.value = preferredPath;
            fallbackBox.classList.add("visible");
            setStatus("当前宿主不支持侧栏直开，已展开可复制路径。", "");
            reportSize();
          });
        });
        actions.appendChild(openBtn);
      }

      var ackBtn = document.createElement("button");
      ackBtn.type = "button";
      ackBtn.textContent = "标为已处理";
      ackBtn.addEventListener("click", function () {
        if (!eid) return;
        ackBtn.disabled = true;
        sendRequest("tools/call", {
          name: "avalon_ack_envelope",
          arguments: { envelope_id: eid }
        }).then(function (res) {
          if (res && res.isError) {
            setStatus("标记已处理失败，请稍后重试。", "err");
            ackBtn.disabled = false;
            return;
          }
          state.envelopes = state.envelopes.filter(function (x) {
            return String(x.envelope_id || x.id || "") !== eid;
          });
          setStatus("已将交接单 " + eid + " 标记为已处理。", "ok");
          render();
        }, function (err) {
          setStatus("标记已处理失败：" + (err && err.message ? err.message : "调用失败"), "err");
          ackBtn.disabled = false;
        });
      });
      actions.appendChild(ackBtn);

      card.appendChild(actions);
      card.appendChild(fallbackBox);
      listEl.appendChild(card);
    });

    reportSize();
  }

  function refreshInbox() {
    refreshBtn.disabled = true;
    setStatus("正在刷新未读交接单…", "");
    sendRequest("tools/call", {
      name: "avalon_inbox",
      arguments: {}
    }).then(function (res) {
      refreshBtn.disabled = false;
      if (res && res.isError) {
        setStatus("刷新信箱失败，请确认本机 Avalon Relay 正在运行。", "err");
        return;
      }
      var data = extractStructuredData(res);
      if (data) {
        updateFromPayload(data);
        setStatus("已刷新信箱。", "ok");
      } else {
        setStatus("刷新完成，但未返回结构化信箱数据。", "");
      }
    }, function (err) {
      refreshBtn.disabled = false;
      setStatus("刷新失败：" + (err && err.message ? err.message : "请求异常"), "err");
    });
  }

  refreshBtn.addEventListener("click", refreshInbox);

  window.addEventListener("message", function (event) {
    var msg = event && event.data;
    if (!msg || typeof msg !== "object" || msg.jsonrpc !== "2.0") return;

    if (typeof msg.method === "string") {
      if (msg.method === "ping" && msg.id !== undefined) {
        postRpc({ jsonrpc: "2.0", id: msg.id, result: {} });
        return;
      }
      if (msg.method === "ui/notifications/host-context-changed") {
        applyHostContext(msg.params);
        return;
      }
      if (msg.method === "ui/notifications/tool-input") {
        if (!state.envelopes.length) setStatus("正在加载未读交接单…", "");
        return;
      }
      if (msg.method === "ui/notifications/tool-result") {
        var data = extractStructuredData(msg.params);
        if (data) {
          setStatus("", "");
          updateFromPayload(data);
        }
        return;
      }
      if (msg.method === "ui/notifications/tool-cancelled") {
        setStatus("工具调用已取消。", "err");
        return;
      }
      return;
    }

    if (msg.id !== undefined && pending[msg.id]) {
      var entry = pending[msg.id];
      delete pending[msg.id];
      if (msg.error) {
        entry.reject(msg.error);
      } else {
        entry.resolve(msg.result);
      }
    }
  });

  if (typeof ResizeObserver === "function") {
    var ro = new ResizeObserver(function () { reportSize(); });
    ro.observe(document.getElementById("app-root"));
  }

  sendRequest("ui/initialize", {
    appInfo: { name: "avalon-inbox", version: "1.0.0" },
    appCapabilities: {},
    protocolVersion: "2026-01-26"
  }).then(function (res) {
    initialized = true;
    if (res && typeof res === "object") {
      hostCapabilities = res.hostCapabilities || {};
      applyHostContext(res.hostContext);
    }
    sendNotification("ui/notifications/initialized", {});
    reportSize();
  }, function () {
    initialized = false;
  });
})();
</script>
</body>
</html>
"""


def list_mcp_resources(*, repo_root=None, state_dir=None, extra_skills_dirs=None, caller_me=None) -> list[dict]:
    resources = [
        {
            "uri": AVALON_INBOX_APP_URI,
            "name": "avalon-inbox-app",
            "title": "Avalon 信箱",
            "description": "SEP-1865 MCP App 交互式交接信箱：查看未读交接单、在当前会话提取处理、侧栏打开 MD 文档或标为已处理。",
            "mimeType": AVALON_INBOX_APP_MIME,
            "_meta": AVALON_INBOX_APP_RESOURCE_META,
        },
        {
            "uri": "avalon://whoami",
            "name": "avalon-whoami",
            "title": "当前协作身份与可见成员快照",
            "description": "只读返回当前已认证 Bearer Actor 的身份、权限域与可见协作成员列表。",
            "mimeType": "application/json",
        },
        {
            "uri": "avalon://nodes/diagnostics",
            "name": "avalon-nodes-diagnostics",
            "title": "Avalon 3 秒网络与联邦链路诊断",
            "description": "只读获取本机与跨机联邦节点的 3 秒网络诊断报告（含 Tailscale/防火墙/链路评分，严格脱敏）。",
            "mimeType": "application/json",
        },
        {
            "uri": "avalon://skills",
            "name": "avalon-skills-index",
            "title": "Avalon 技能注册表索引",
            "description": "列出当前可用且经过安全校验的 Avalon 技能清单，可按 avalon://skills/{name} 读取全文。",
            "mimeType": "application/json",
        },
    ]
    allow_private = True if caller_me is None else _caller_allows_private_skills(caller_me)
    seen_slugs = set()
    for info in _discover_safe_skills(
        repo_root=repo_root,
        state_dir=state_dir if allow_private else None,
        extra_skills_dirs=extra_skills_dirs if allow_private else None,
    ).values():
        if info["slug"] in seen_slugs:
            continue
        seen_slugs.add(info["slug"])
        resources.append({
            "uri": f"avalon://skills/{info['name']}",
            "name": f"skill-{info['name']}",
            "title": f"技能：{info['name']}",
            "description": info["description"],
            "mimeType": "text/markdown",
        })
    return resources


def read_mcp_resource(
    bridge,
    uri: str,
    *,
    repo_root=None,
    state_dir=None,
    extra_skills_dirs=None,
    caller_me=None,
) -> dict:
    if not isinstance(uri, str) or not uri.strip() or len(uri) > 512:
        raise ToolValidationError("资源 URI 无效")
    clean_uri = uri.strip()
    if any(ch in clean_uri for ch in ("\\", " ", "\t", "\r", "\n", "\x00")):
        raise ToolValidationError("资源 URI 包含非法字符或路径穿越序列")
    parsed = urlsplit(clean_uri)
    if parsed.scheme == "ui":
        if clean_uri == AVALON_INBOX_APP_URI and not parsed.query and not parsed.fragment:
            return {
                "contents": [{
                    "uri": AVALON_INBOX_APP_URI,
                    "mimeType": AVALON_INBOX_APP_MIME,
                    "text": render_avalon_inbox_app_html(),
                    "_meta": AVALON_INBOX_APP_RESOURCE_META,
                }]
            }
        raise ResourceNotFoundError(f"找不到请求的 UI 资源：{clean_uri}")
    if parsed.scheme != "avalon":
        raise ResourceNotFoundError(f"不支持的资源协议：{parsed.scheme or 'unknown'}")

    host = (parsed.hostname or "").lower()
    raw_path = unquote(parsed.path or "")
    # Validate traversal/control characters AFTER percent-decoding to block %2e%2e bypasses.
    if any(ch in raw_path for ch in ("\\", "\t", "\r", "\n", "\x00")) or ".." in raw_path or ".." in clean_uri:
        raise ToolValidationError("资源 URI 包含非法字符或路径穿越序列")
    segments = [seg for seg in raw_path.split("/") if seg]

    if host == "whoami" and not segments:
        data = bridge.call("relay_whoami", {})
        return {
            "contents": [{
                "uri": clean_uri,
                "mimeType": "application/json",
                "text": json.dumps(data, ensure_ascii=False, indent=2),
            }]
        }

    if host == "nodes" and segments == ["diagnostics"]:
        try:
            diag = bridge._request("/api/nodes/diagnostics", timeout=MCP_DEFAULT_TIMEOUT)
        except RemoteError as exc:
            if exc.status in {401, 403}:
                raise ResourceForbiddenError(str(exc)) from None
            if exc.status == 501 and isinstance(exc.body, dict):
                diag = exc.body
            else:
                raise
        return {
            "contents": [{
                "uri": clean_uri,
                "mimeType": "application/json",
                "text": json.dumps(diag, ensure_ascii=False, indent=2),
            }]
        }

    if host == "skills":
        allow_private = _caller_allows_private_skills(caller_me, bridge=bridge)
        if not allow_private:
            raise ResourceForbiddenError("avalon://skills 技能资源仅限本机机主或授权统筹官读取")
        skills_map = _discover_safe_skills(
            repo_root=repo_root, state_dir=state_dir, extra_skills_dirs=extra_skills_dirs
        )
        if not segments:
            seen = set()
            items = []
            for info in skills_map.values():
                if info["slug"] in seen:
                    continue
                seen.add(info["slug"])
                items.append({
                    "name": info["name"],
                    "slug": info["slug"],
                    "source": info["source"],
                    "description": info["description"],
                    "size_bytes": info["size_bytes"],
                    "uri": f"avalon://skills/{info['name']}",
                })
            return {
                "contents": [{
                    "uri": clean_uri,
                    "mimeType": "application/json",
                    "text": json.dumps({"ok": True, "skills": items, "count": len(items)}, ensure_ascii=False, indent=2),
                }]
            }
        if len(segments) == 1:
            skill_name = segments[0]
            if not _is_safe_skill_name(skill_name):
                raise ToolValidationError("技能名称格式无效")
            info = skills_map.get(skill_name)
            if info is None:
                raise ResourceNotFoundError(f"找不到技能资源：{skill_name}")
            content = _safe_read_bounded_utf8(info["_file"], info["_root"])
            if content is None:
                raise ResourceNotFoundError(f"技能资源不可读取或已超出安全大小上限：{skill_name}")
            content = PRIVATE_MATERIAL.sub("[REDACTED]", content)
            return {
                "contents": [{
                    "uri": clean_uri,
                    "mimeType": "text/markdown",
                    "text": content,
                }]
            }
        raise ResourceNotFoundError(f"未知的技能资源路径：{clean_uri}")

    if host == "project-memory" and len(segments) == 1:
        project = segments[0].strip()
        if not project or len(project) > 80:
            raise ToolValidationError("项目名称无效")
        data = bridge.call("project_memory_list", {"project": project})
        return {
            "contents": [{
                "uri": clean_uri,
                "mimeType": "application/json",
                "text": json.dumps(data, ensure_ascii=False, indent=2),
            }]
        }

    if host == "roundtable" and len(segments) == 2 and segments[1] == "summary":
        rt_id = _safe_uuid_segment(segments[0], "roundtable_id")
        data = bridge.call("roundtable_read", {"roundtable_id": rt_id})
        return {
            "contents": [{
                "uri": clean_uri,
                "mimeType": "application/json",
                "text": json.dumps(data, ensure_ascii=False, indent=2),
            }]
        }

    if host == "vault" and len(segments) == 2 and segments[0] == "docs":
        doc_id = _safe_id_segment(segments[1], "id")
        try:
            data = bridge.call("vault_read_doc", {"doc_id": doc_id})
        except RemoteError as exc:
            if exc.status in {401, 403}:
                raise ResourceForbiddenError(str(exc)) from None
            if exc.status == 404:
                raise ResourceNotFoundError(f"找不到 Vault 文档：{doc_id}") from None
            raise
        if isinstance(data, dict) and isinstance(data.get("content"), str):
            body_text = data["content"]
            mime_type = str(data.get("mime_type") or data.get("mimeType") or "text/markdown")
        elif isinstance(data, dict) and isinstance(data.get("text"), str):
            body_text = data["text"]
            mime_type = str(data.get("mime_type") or data.get("mimeType") or "text/markdown")
        else:
            body_text = json.dumps(data, ensure_ascii=False, indent=2)
            mime_type = "application/json"
        return {
            "contents": [{
                "uri": clean_uri,
                "mimeType": mime_type,
                "text": body_text,
            }]
        }

    raise ResourceNotFoundError(f"找不到请求的资源：{clean_uri}")


def get_mcp_prompt(name: str, arguments: dict | None = None) -> dict:
    spec = PROMPTS_BY_NAME.get(name)
    if spec is None:
        raise ToolValidationError(f"未知提示词模板：{name}")
    args = {} if arguments is None else arguments
    if not isinstance(args, dict):
        raise ToolValidationError("prompts/get 的 arguments 必须是 JSON 对象")
    declared = {item["name"]: item for item in spec.get("arguments", ())}
    extra = set(args.keys()) - set(declared.keys())
    if extra:
        raise ToolValidationError(f"包含未声明的提示词参数：{', '.join(sorted(extra))}")
    cleaned = {}
    for arg_name, meta in declared.items():
        val = args.get(arg_name)
        if val is None or val == "":
            if meta.get("required"):
                raise ToolValidationError(f"缺少必填提示词参数：{arg_name}")
            cleaned[arg_name] = ""
        else:
            if not isinstance(val, str) or len(val) > 2000:
                raise ToolValidationError(f"提示词参数 {arg_name} 须为不超过 2000 字的字符串")
            cleaned[arg_name] = val.strip()

    if name == "avalon_commander_dispatch":
        target_line = f"- 目标执行者：{cleaned['target_actor']}\n" if cleaned["target_actor"] else ""
        constraint_line = f"- 约束与红线：{cleaned['constraints']}\n" if cleaned["constraints"] else ""
        text = (
            "请以 Avalon 统筹官身份起草有界派单方案：\n"
            f"- 交付目标：{cleaned['goal']}\n"
            f"{target_line}{constraint_line}"
            "- 要求：\n"
            "  1. 写清独占文件范围与严禁触碰清单；\n"
            "  2. 写明可复现的验证命令与成功验收标准；\n"
            "  3. 涉及发布/权限/不可逆变更时必须触发人类机主审批门禁。"
        )
    elif name == "avalon_code_review_checklist":
        focus_line = f"- 重点关注：{cleaned['focus_areas']}\n" if cleaned["focus_areas"] else ""
        text = (
            "请按 Avalon 职责分离（SoD）审校清单执行只读代码审查：\n"
            f"- 审校范围：{cleaned['target_scope']}\n"
            f"{focus_line}"
            "- 必检项：\n"
            "  1. 文件所有权零越界与接口契约 100% 对齐；\n"
            "  2. 鉴权、CSRF、路径穿越与平台条件导入零漏洞；\n"
            "  3. 单元测试真实覆盖正向与负面边界，且 `probes.publication_check` 0 违规；\n"
            "  4. 发现问题请精确到 `file:line` 给出修复指令，全部过关后签发 PASS。"
        )
    elif name == "avalon_handoff_pack":
        text = (
            "请按 Avalon 四条交接铁律整理结构化交接单：\n"
            f"- 项目：{cleaned['project']}\n"
            f"- 接收成员：{cleaned['to_actor']}\n"
            f"- 推进目标：{cleaned['goal']}\n"
            "- 必须分栏列明：\n"
            "  1. `gave`：本次交付的最小必要上下文（含分支/文件/验证摘要）；\n"
            "  2. `withheld`：明确扣留的无关或敏感资料及原因（严禁附带凭据/私网地址）；\n"
            "  3. `storage_scope`：默认 `task`，仅跨会话可复用知识可晋升 `project`。"
        )
    elif name == "avalon_extract_envelope":
        _safe_id_segment(cleaned["envelope_id"], "envelope_id")
        if cleaned["vault_doc_id"]:
            _safe_id_segment(cleaned["vault_doc_id"], "vault_doc_id")
        doc_line = (
            f"- 关联 Vault 文档：`vault_read_doc(doc_id={cleaned['vault_doc_id']!r})` 或资源 `avalon://vault/docs/{cleaned['vault_doc_id']}`\n"
            if cleaned["vault_doc_id"]
            else ""
        )
        focus_line = f"- 处理重点与边界：{cleaned['focus']}\n" if cleaned["focus"] else ""
        text = (
            f"请提取并处理 Avalon 桌面交接信封 `{cleaned['envelope_id']}`：\n"
            f"{doc_line}{focus_line}"
            "- 执行步骤：\n"
            "  1. 调用 `avalon_inbox` 核对信封来源、项目别名、摘要与关联文档路径；\n"
            "  2. 通过 `vault_read_doc` 或本机镜像 Markdown 读取完整交接正文（严禁泄露任何本地凭据）；\n"
            "  3. 按交接要求在当前工作区推进任务，并通过 `avalon_post_message` 在原帖同步进展；\n"
            f"  4. 确认接手或完成后，调用 `avalon_ack_envelope(envelope_id={cleaned['envelope_id']!r})` 标记该信封已处理。"
        )
    else:
        focus = f"（重点视角：{cleaned['role_focus']}）" if cleaned["role_focus"] else ""
        text = (
            f"请先调用 `roundtable_read` 与按需 `roundtable_read_card` 阅读圆桌 `{cleaned['roundtable_id']}` 的三层上下文，"
            f"随后结合事实依据提交结构化圆桌发言{focus}：\n"
            "1. 明确立场（analysis / proposal / agree / disagree / question）；\n"
            "2. 引用已核验的代码、文档或沙箱证据；\n"
            "3. 标明关键风险假设与下一步可执行建议，绝不代签人类机主最终决议。"
        )

    return {
        "description": spec["description"],
        "messages": [
            {
                "role": "user",
                "content": {"type": "text", "text": text},
            }
        ],
    }


def _build_sdk_model(cls, data: dict):
    """Instantiate an MCP SDK Pydantic model preserving `_meta` aliases across SDK versions."""
    if hasattr(cls, "model_validate"):
        return cls.model_validate(data)
    mapped = dict(data)
    if "_meta" in mapped and "meta" not in mapped:
        mapped["meta"] = mapped.pop("_meta")
    return cls(**mapped)


def build_server(bridge, *, repo_root=None, state_dir=None, extra_skills_dirs=None):
    from mcp import MCPError, types
    from mcp.server.lowlevel import Server

    tools = [_build_sdk_model(types.Tool, item) for item in TOOLS]
    names = {item["name"] for item in TOOLS}

    async def list_tools(_context, params):
        if params and params.cursor is not None:
            raise MCPError(-32602, "工具列表只有一页")
        return types.ListToolsResult(tools=tools)

    async def call_tool(_context, params):
        if params.name not in names:
            raise MCPError(-32602, f"未知工具：{params.name}")
        try:
            value = await asyncio.to_thread(bridge.call, params.name, params.arguments or {})
        except (RemoteError, ValueError, KeyError) as exc:
            return types.CallToolResult(isError=True, content=[types.TextContent(text=str(exc))])
        except OSError:
            return types.CallToolResult(
                isError=True,
                content=[types.TextContent(text="无法连接到中继服务，请核对 relaydesk 是否在运行以及地址配置")],
            )
        return types.CallToolResult(
            content=[types.TextContent(text=json.dumps(value, ensure_ascii=False))],
            structuredContent=value,
        )

    async def list_resources_cb(_context, params):
        if params and getattr(params, "cursor", None) is not None:
            raise MCPError(-32602, "资源列表只有一页")
        me = None
        try:
            me = await asyncio.to_thread(bridge.call, "relay_whoami", {})
        except Exception:
            me = None
        items = list_mcp_resources(
            repo_root=repo_root,
            state_dir=state_dir,
            extra_skills_dirs=extra_skills_dirs,
            caller_me=me,
        )
        return types.ListResourcesResult(resources=[_build_sdk_model(types.Resource, it) for it in items])

    async def list_resource_templates_cb(_context, params):
        if params and getattr(params, "cursor", None) is not None:
            raise MCPError(-32602, "资源模板列表只有一页")
        return types.ListResourceTemplatesResult(
            resourceTemplates=[_build_sdk_model(types.ResourceTemplate, t) for t in RESOURCE_TEMPLATES]
        )

    async def read_resource_cb(_context, params):
        try:
            res = await asyncio.to_thread(
                read_mcp_resource,
                bridge,
                str(params.uri),
                repo_root=repo_root,
                state_dir=state_dir,
                extra_skills_dirs=extra_skills_dirs,
            )
        except ToolValidationError as exc:
            raise MCPError(-32602, str(exc)) from None
        except ResourceNotFoundError as exc:
            raise MCPError(-32002, str(exc)) from None
        except ResourceForbiddenError as exc:
            raise MCPError(-32003, str(exc)) from None
        except (RemoteError, OSError) as exc:
            raise MCPError(-32603, str(exc)) from None
        contents = [
            _build_sdk_model(
                types.TextResourceContents,
                {
                    "uri": c["uri"],
                    "mimeType": c.get("mimeType"),
                    "text": c["text"],
                    **({"_meta": c["_meta"]} if "_meta" in c else {}),
                },
            )
            for c in res["contents"]
        ]
        return types.ReadResourceResult(contents=contents)

    async def list_prompts_cb(_context, params):
        if params and getattr(params, "cursor", None) is not None:
            raise MCPError(-32602, "提示词列表只有一页")
        return types.ListPromptsResult(prompts=[types.Prompt(**p) for p in PROMPTS])

    async def get_prompt_cb(_context, params):
        try:
            res = get_mcp_prompt(params.name, getattr(params, "arguments", None))
        except ToolValidationError as exc:
            raise MCPError(-32602, str(exc)) from None
        msgs = [
            types.PromptMessage(
                role=m["role"],
                content=types.TextContent(type="text", text=m["content"]["text"]),
            )
            for m in res["messages"]
        ]
        return types.GetPromptResult(description=res["description"], messages=msgs)

    server_kwargs = {
        "version": SERVER_VERSION,
        "instructions": INSTRUCTIONS,
        "on_list_tools": list_tools,
        "on_call_tool": call_tool,
    }
    try:
        sig = inspect.signature(Server.__init__)
        if "on_list_resources" in sig.parameters:
            server_kwargs["on_list_resources"] = list_resources_cb
        if "on_list_resource_templates" in sig.parameters:
            server_kwargs["on_list_resource_templates"] = list_resource_templates_cb
        if "on_read_resource" in sig.parameters:
            server_kwargs["on_read_resource"] = read_resource_cb
        if "on_list_prompts" in sig.parameters:
            server_kwargs["on_list_prompts"] = list_prompts_cb
        if "on_get_prompt" in sig.parameters:
            server_kwargs["on_get_prompt"] = get_prompt_cb
    except (TypeError, ValueError):
        pass

    return Server("avalon-relaydesk", **server_kwargs)


async def presence_heartbeat(bridge, interval_seconds):
    """Periodically ping /api/me in a worker thread so live stdio MCP clients stay online."""
    last_warn_at = float("-inf")
    while True:
        try:
            hb_fn = getattr(bridge, "heartbeat", None)
            if callable(hb_fn):
                await asyncio.to_thread(hb_fn)
            else:
                await asyncio.to_thread(bridge.client.call, "/api/me")
        except (RemoteError, OSError) as exc:
            now = time.monotonic()
            if now - last_warn_at >= HEARTBEAT_WARN_INTERVAL_SECONDS:
                last_warn_at = now
                safe_msg = PRIVATE_MATERIAL.sub("[REDACTED]", str(exc))[:300]
                try:
                    sys.stderr.write(
                        f"[avalon-mcp] heartbeat transient error: {type(exc).__name__}: {safe_msg}\n"
                    )
                    sys.stderr.flush()
                except OSError:
                    pass
        await asyncio.sleep(interval_seconds)


async def serve_stdio(bridge, heartbeat_seconds=25.0, *, state_dir=None, repo_root=None, extra_skills_dirs=None):
    from mcp import stdio_server
    server = build_server(bridge, repo_root=repo_root, state_dir=state_dir, extra_skills_dirs=extra_skills_dirs)
    async with stdio_server() as (incoming, outgoing):
        heartbeat_task = None
        if heartbeat_seconds is not None and heartbeat_seconds > 0:
            heartbeat_task = asyncio.create_task(presence_heartbeat(bridge, float(heartbeat_seconds)))
        try:
            await server.run(incoming, outgoing, server.create_initialization_options())
        finally:
            if heartbeat_task is not None:
                heartbeat_task.cancel()
                try:
                    await heartbeat_task
                except asyncio.CancelledError:
                    pass


TOOL_NAMES = frozenset(item["name"] for item in TOOLS)


def _is_loopback_host(host):
    if not host:
        return False
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _validate_mcp_url(raw_url):
    parts = urlsplit(raw_url)
    if not parts.hostname or parts.username or parts.password or parts.query or parts.fragment:
        raise ValueError("MCP URL 格式无效")
    if parts.scheme != "https" and not (parts.scheme == "http" and _is_loopback_host(parts.hostname)):
        raise ValueError("远程 MCP URL 必须使用 HTTPS；本机可使用回环 HTTP")
    return raw_url.rstrip("/")


class MCPSessionRegistry:
    """Bounded thread-safe in-memory registry for MCP Streamable HTTP (`2025-11-25`) sessions.

    Enforces per-`token_hash_prefix` isolation quotas so a low-privilege actor flooding `initialize`
    can never evict the owner's or other actors' sessions, and strictly verifies both `actor` and
    `token_hash_prefix` ownership on every lookup and deletion.
    """

    def __init__(
        self,
        *,
        ttl_seconds: float = MCP_SESSION_TTL_SECONDS,
        max_sessions: int = MCP_MAX_SESSIONS,
        max_sessions_per_token: int = MCP_MAX_SESSIONS_PER_TOKEN,
    ):
        self.ttl_seconds = max(10.0, float(ttl_seconds))
        self.max_sessions = max(16, int(max_sessions))
        self.max_sessions_per_token = max(1, min(self.max_sessions, int(max_sessions_per_token)))
        self._lock = threading.Lock()
        self._sessions: OrderedDict[str, dict] = OrderedDict()
        self._by_token_prefix: dict[str, OrderedDict[str, None]] = {}

    def _remove_locked(self, sid: str) -> dict | None:
        rec = self._sessions.pop(sid, None)
        if rec is None:
            return None
        prefix = str(rec.get("token_hash_prefix") or "")
        bucket = self._by_token_prefix.get(prefix)
        if bucket is not None:
            bucket.pop(sid, None)
            if not bucket:
                self._by_token_prefix.pop(prefix, None)
        cancel_ev = rec.get("cancel_event")
        if isinstance(cancel_ev, threading.Event):
            cancel_ev.set()
        return rec

    def _prune_locked(self, now: float) -> None:
        expired = [sid for sid, rec in self._sessions.items() if (now - rec["last_seen"]) > self.ttl_seconds]
        for sid in expired:
            self._remove_locked(sid)

    def create(self, *, actor: str, token_hash: str, protocol_version: str) -> dict:
        now = time.monotonic()
        sid = secrets.token_urlsafe(32)
        prefix = str(token_hash or "")[:16]
        rec = {
            "session_id": sid,
            "actor": actor,
            "token_hash_prefix": prefix,
            "protocol_version": protocol_version,
            "created_at": now,
            "last_seen": now,
            "cancel_event": threading.Event(),
        }
        with self._lock:
            self._prune_locked(now)
            bucket = self._by_token_prefix.setdefault(prefix, OrderedDict())
            # First enforce the per-token-hash quota strictly inside this caller's own bucket.
            while len(bucket) >= self.max_sessions_per_token:
                oldest_sid, _ = bucket.popitem(last=False)
                self._remove_locked(oldest_sid)
                bucket = self._by_token_prefix.setdefault(prefix, OrderedDict())
            # If the global pool is still at capacity, evict the oldest session from the largest bucket first.
            while len(self._sessions) >= self.max_sessions:
                victim_sid = None
                largest_bucket = max(
                    (b for b in self._by_token_prefix.values() if b),
                    key=len,
                    default=None,
                )
                if largest_bucket is not None and len(largest_bucket) > 1:
                    victim_sid = next(iter(largest_bucket))
                else:
                    victim_sid = next(iter(self._sessions))
                self._remove_locked(victim_sid)
                bucket = self._by_token_prefix.setdefault(prefix, OrderedDict())
            self._sessions[sid] = rec
            bucket[sid] = None
            return dict(rec)

    @staticmethod
    def _matches_owner(rec: dict, *, actor: str | None, token_hash: str | None) -> bool:
        if actor is not None and rec["actor"] != actor:
            return False
        if token_hash is not None:
            expected_prefix = str(rec.get("token_hash_prefix") or "")
            given_prefix = str(token_hash)[:16]
            if not expected_prefix or not hmac.compare_digest(expected_prefix, given_prefix):
                return False
        return True

    def get(
        self,
        session_id: str,
        *,
        actor: str | None = None,
        token_hash: str | None = None,
    ) -> tuple[dict | None, str]:
        if not isinstance(session_id, str) or not session_id.strip() or len(session_id) > 128:
            return None, "not_found"
        sid = session_id.strip()
        now = time.monotonic()
        with self._lock:
            self._prune_locked(now)
            rec = self._sessions.get(sid)
            if rec is None:
                return None, "not_found"
            if not self._matches_owner(rec, actor=actor, token_hash=token_hash):
                return None, "forbidden"
            rec["last_seen"] = now
            self._sessions.move_to_end(sid)
            bucket = self._by_token_prefix.get(str(rec.get("token_hash_prefix") or ""))
            if bucket is not None and sid in bucket:
                bucket.move_to_end(sid)
            return dict(rec), "ok"

    def delete(
        self,
        session_id: str,
        *,
        actor: str | None = None,
        token_hash: str | None = None,
    ) -> str:
        if not isinstance(session_id, str) or not session_id.strip() or len(session_id) > 128:
            return "not_found"
        sid = session_id.strip()
        now = time.monotonic()
        with self._lock:
            self._prune_locked(now)
            rec = self._sessions.get(sid)
            if rec is None:
                return "not_found"
            if not self._matches_owner(rec, actor=actor, token_hash=token_hash):
                return "forbidden"
            self._remove_locked(sid)
            return "deleted"

    def active_count(self, *, token_hash: str | None = None) -> int:
        with self._lock:
            self._prune_locked(time.monotonic())
            if token_hash is not None:
                bucket = self._by_token_prefix.get(str(token_hash)[:16])
                return len(bucket) if bucket else 0
            return len(self._sessions)


_SSE_EOF = object()


def _accepts_event_stream(accept_header: str) -> bool:
    """Return True iff HTTP Accept header explicitly includes `text/event-stream` with q > 0."""
    if not isinstance(accept_header, str) or not accept_header.strip():
        return False
    for raw_part in accept_header.split(","):
        part = raw_part.strip()
        if not part:
            continue
        media, *params = [seg.strip() for seg in part.split(";")]
        if media.lower() != "text/event-stream":
            continue
        q_val = 1.0
        for p in params:
            if "=" in p:
                k, _, v = p.partition("=")
                if k.strip().lower() == "q":
                    try:
                        q_val = float(v.strip())
                    except ValueError:
                        q_val = 0.0
        if q_val > 0.0:
            return True
    return False


def _parse_sse_seq(raw_id) -> int:
    """Parse integer sequence from bare int or `<boot_id>:<seq>` SSE Last-Event-ID."""
    if raw_id is None:
        return 0
    if isinstance(raw_id, int) and not isinstance(raw_id, bool):
        return raw_id if raw_id > 0 else 0
    text = str(raw_id).strip()
    if not text:
        return 0
    if ":" in text:
        _, _, tail = text.rpartition(":")
        text = tail.strip()
    try:
        val = int(text)
        return val if val > 0 else 0
    except ValueError:
        return 0


def _classify_mcp_notification(event_type: str, data, actor: str, is_owner: bool) -> tuple[str, dict] | None:
    """Map a Relay SSE event relevant to `actor` into a standard MCP JSON-RPC notification."""
    if not isinstance(event_type, str) or not event_type:
        return None
    low_ev = event_type.strip().lower()
    if low_ev in {"hello", "stream.resync", "presence.seen", "members.updated", "gateway.updated"}:
        return None

    if low_ev.startswith(("envelope.", "handoff.")) or low_ev in {"envelope", "handoff"}:
        method = "notifications/avalon/envelope"
    elif low_ev.startswith(("message.", "thread.", "roundtable.", "task.")) or low_ev in {"message", "thread", "roundtable", "task"}:
        method = "notifications/avalon/message"
    else:
        return None

    payload = dict(data) if isinstance(data, dict) else {"value": data}
    actors_list = payload.get("actors")
    if isinstance(actors_list, list) and actors_list:
        actor_set = {str(a).strip() for a in actors_list if isinstance(a, str) and a.strip()}
        if actor_set and actor not in actor_set:
            if not (is_owner and not payload.get("strict_actors")):
                return None
    else:
        target = str(
            payload.get("target_actor") or payload.get("to_actor") or payload.get("target") or ""
        ).strip()
        sender = str(payload.get("from_actor") or payload.get("actor") or "").strip()
        mentions_raw = payload.get("mentions")
        mentions = (
            {str(m).strip() for m in mentions_raw if isinstance(m, str) and m.strip()}
            if isinstance(mentions_raw, list)
            else set()
        )
        text_val = payload.get("text") if isinstance(payload.get("text"), str) else ""
        mentioned_in_text = bool(actor and f"@{actor}" in text_val)
        if target and target != actor and sender != actor and actor not in mentions and not mentioned_in_text:
            if not is_owner:
                return None

    params = sanitize_event_payload({**payload, "event": event_type, "actor_context": actor})
    return method, params


def _open_relay_sse_socket(relay_url: str, token: str, last_event_id: str | None = None):
    """Open a direct (no-proxy, no-redirect) HTTP(S) streaming socket to Relay `/api/events/stream`.

    Using a raw socket (with `select.select`) instead of `http.client.HTTPResponse` avoids
    Python `BufferedReader` cross-thread close deadlocks and `SocketIO._io_refs` leaks on teardown.
    """
    parts = urlsplit(relay_url)
    host = parts.hostname
    if not host:
        raise OSError("invalid relay_url")
    if parts.scheme == "https":
        port = parts.port or 443
    elif parts.scheme == "http" and _is_loopback_host(host):
        port = parts.port or 80
    else:
        raise OSError("unsupported relay_url scheme")

    host_hdr = f"[{host}]" if ":" in host else host
    if (parts.scheme == "http" and port != 80) or (parts.scheme == "https" and port != 443):
        host_hdr = f"{host_hdr}:{port}"

    raw_sock = socket.create_connection((host, port), timeout=10.0)
    sock = raw_sock
    try:
        if parts.scheme == "https":
            ctx = ssl.create_default_context()
            sock = ctx.wrap_socket(raw_sock, server_hostname=host)
        req_lines = [
            "GET /api/events/stream HTTP/1.1",
            f"Host: {host_hdr}",
            f"Authorization: Bearer {token}",
            "Accept: text/event-stream",
            "Cache-Control: no-cache",
            "Connection: close",
        ]
        if last_event_id:
            clean_lid = str(last_event_id).replace("\r", "").replace("\n", "").strip()
            if clean_lid:
                req_lines.append(f"Last-Event-ID: {clean_lid}")
        sock.sendall(("\r\n".join(req_lines) + "\r\n\r\n").encode("utf-8"))

        hdr_buf = bytearray()
        sep_idx = -1
        while sep_idx < 0:
            chunk = sock.recv(4096)
            if not chunk:
                raise OSError("upstream closed before HTTP headers")
            hdr_buf.extend(chunk)
            sep_idx = hdr_buf.find(b"\r\n\r\n")
            if len(hdr_buf) > 65536 and sep_idx < 0:
                raise OSError("upstream HTTP headers too large")

        head_bytes = bytes(hdr_buf[:sep_idx])
        leftover = bytes(hdr_buf[sep_idx + 4:])
        head_lines = head_bytes.decode("iso-8859-1", errors="replace").split("\r\n")
        if not head_lines:
            raise OSError("empty upstream status line")
        status_parts = head_lines[0].split(" ", 2)
        if len(status_parts) < 2 or not status_parts[1].isdigit():
            raise OSError("malformed upstream status line")
        status = int(status_parts[1])
        is_chunked = False
        for hdr_line in head_lines[1:]:
            if ":" in hdr_line:
                hk, _, hv = hdr_line.partition(":")
                if hk.strip().lower() == "transfer-encoding" and "chunked" in hv.lower():
                    is_chunked = True
        if status != 200:
            sock.close()
            raise RemoteError(f"中继事件流返回 HTTP {status}", status)
        return sock, leftover, is_chunked
    except Exception:
        try:
            sock.close()
        except OSError:
            pass
        raise


def _pump_upstream_sse_socket(
    sock,
    initial_bytes: bytes,
    is_chunked: bool,
    out_queue: queue.Queue,
    stop_event: threading.Event,
) -> None:
    """Read and parse SSE frames from an upstream socket using `select.select` for fast clean teardown."""
    ev_id = None
    ev_type = "message"
    data_lines: list[str] = []
    raw_buf = bytearray(initial_bytes)
    line_buf = bytearray()

    def _emit_frame():
        nonlocal ev_id, ev_type, data_lines
        if not data_lines:
            ev_id = None
            ev_type = "message"
            return
        raw_data = "\n".join(data_lines)
        try:
            parsed = json.loads(raw_data)
        except ValueError:
            parsed = {"raw": raw_data}
        item = (ev_id, ev_type or "message", parsed)
        ev_id = None
        ev_type = "message"
        data_lines = []
        try:
            out_queue.put_nowait(item)
        except queue.Full:
            try:
                out_queue.get_nowait()
            except queue.Empty:
                pass
            try:
                out_queue.put_nowait(item)
            except queue.Full:
                pass

    def _consume_chunked() -> bool:
        while True:
            crlf = raw_buf.find(b"\r\n")
            if crlf < 0:
                return False
            size_tok = bytes(raw_buf[:crlf]).split(b";", 1)[0].strip()
            try:
                size = int(size_tok, 16)
            except ValueError:
                return True
            if size == 0:
                del raw_buf[: crlf + 2]
                return True
            needed = crlf + 2 + size + 2
            if len(raw_buf) < needed:
                return False
            line_buf.extend(raw_buf[crlf + 2 : crlf + 2 + size])
            del raw_buf[:needed]

    def _drain_lines() -> bool:
        nonlocal ev_id, ev_type
        eof_chunked = False
        if is_chunked:
            eof_chunked = _consume_chunked()
        elif raw_buf:
            line_buf.extend(raw_buf)
            raw_buf.clear()
        while True:
            nl = line_buf.find(b"\n")
            if nl < 0:
                break
            raw_line = bytes(line_buf[:nl])
            del line_buf[: nl + 1]
            line = raw_line.decode("utf-8", errors="replace").rstrip("\r")
            if line == "":
                _emit_frame()
                continue
            if line.startswith(":"):
                continue
            field, sep, value = line.partition(":")
            if not sep:
                continue
            if value.startswith(" "):
                value = value[1:]
            if field == "id":
                ev_id = value.strip() or None
            elif field == "event":
                ev_type = value.strip() or "message"
            elif field == "data":
                data_lines.append(value)
        return eof_chunked

    try:
        if _drain_lines():
            _emit_frame()
            return
        while not stop_event.is_set():
            has_pending = bool(getattr(sock, "pending", None) and sock.pending() > 0)
            if not has_pending:
                readable, _, _ = select.select([sock], [], [], 0.15)
                if not readable:
                    continue
            try:
                chunk = sock.recv(8192)
            except ssl.SSLWantReadError:
                continue
            if not chunk:
                _emit_frame()
                break
            raw_buf.extend(chunk)
            if _drain_lines():
                _emit_frame()
                break
    except (OSError, ValueError):
        pass
    finally:
        try:
            sock.close()
        except OSError:
            pass
        try:
            out_queue.put_nowait(_SSE_EOF)
        except queue.Full:
            pass


class MCPHTTPServer(ExclusiveTCPServerMixin, ThreadingHTTPServer):
    """Unified Streamable HTTP MCP server verifying each Bearer token via RelayDesk /api/me."""

    daemon_threads = True
    request_queue_size = 128
    BEARER_CACHE_TTL = 3.0

    def __init__(
        self,
        address,
        relay_url,
        *,
        state_dir=None,
        repo_root=None,
        skills_dirs=None,
        event_subscriber=None,
        sse_keepalive_seconds: float = MCP_SSE_KEEPALIVE_SECONDS,
    ):
        # Validate relay_url format using Client's URL rules.
        Client(relay_url, "validation-placeholder")
        self.relay_url = relay_url.rstrip("/")
        self._bind_host = address[0]
        self.state_dir = Path(state_dir) if state_dir is not None else None
        self.repo_root = Path(repo_root) if repo_root is not None else Path(__file__).resolve().parents[1]
        self.skills_dirs = list(skills_dirs) if skills_dirs else None
        self.event_subscriber = event_subscriber
        self.sse_keepalive_seconds = max(0.05, float(sse_keepalive_seconds))
        self._stop_event = threading.Event()
        self._bearer_cache_lock = threading.Lock()
        self._bearer_cache: OrderedDict[str, tuple[dict, float]] = OrderedDict()
        self.sessions = MCPSessionRegistry()
        super().__init__(address, MCPHTTPHandler)

    def shutdown(self):
        self._stop_event.set()
        super().shutdown()

    def server_close(self):
        self._stop_event.set()
        super().server_close()

    @staticmethod
    def _token_cache_key(token):
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    def invalidate_bearer(self, token):
        if not token:
            return
        key = self._token_cache_key(token)
        with self._bearer_cache_lock:
            self._bearer_cache.pop(key, None)

    def verify_bearer(self, token):
        if not token or len(token) > 512:
            return None, 401
        cache_key = self._token_cache_key(token)
        now = time.monotonic()
        with self._bearer_cache_lock:
            cached = self._bearer_cache.get(cache_key)
            if cached and cached[1] > now:
                self._bearer_cache.move_to_end(cache_key)
                return cached[0], 200
        client = Client(self.relay_url, token)
        client.opener = build_opener(ProxyHandler({}), NoRedirect())
        try:
            me = client.call("/api/me", timeout=10.0)
        except RemoteError as exc:
            if exc.status in {401, 403}:
                self.invalidate_bearer(token)
                return None, exc.status
            return None, 502
        except OSError:
            return None, 502
        actor = me.get("id") if isinstance(me, dict) else None
        if not isinstance(actor, str) or not actor:
            return None, 401
        with self._bearer_cache_lock:
            self._bearer_cache[cache_key] = (me, time.monotonic() + self.BEARER_CACHE_TTL)
            self._bearer_cache.move_to_end(cache_key)
            while len(self._bearer_cache) > 256:
                self._bearer_cache.popitem(last=False)
        return me, 200


class MCPHTTPHandler(BaseHTTPRequestHandler):
    server_version = "Avalon-MCP-HTTP/3.5"
    sys_version = ""
    timeout = 120

    def log_message(self, fmt, *args):
        pass  # Never log bearer tokens or tool payloads.

    def _cors_headers(self):
        origin = (self.headers.get("Origin") or "").strip()
        if not origin or not self._origin_allowed():
            return {}
        return {
            "Access-Control-Allow-Origin": origin,
            "Access-Control-Expose-Headers": "Mcp-Session-Id, MCP-Protocol-Version",
            "Vary": "Origin",
        }

    def _send_json(self, status, payload, extra_headers=None):
        body = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
        merged = self._cors_headers()
        if extra_headers:
            merged.update(extra_headers)
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in merged.items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _send_empty(self, status, extra_headers=None):
        merged = self._cors_headers()
        if extra_headers:
            merged.update(extra_headers)
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in merged.items():
            self.send_header(k, v)
        self.end_headers()

    def _jsonrpc_error(self, status, req_id, code, message, extra_headers=None):
        self._send_json(status, {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": code, "message": message},
        }, extra_headers=extra_headers)

    def _host_allowed(self):
        host_header = (self.headers.get("Host") or "").strip()
        if not _is_loopback_host(getattr(self.server, "_bind_host", "")):
            return True
        if not host_header:
            return False
        if any(ch in host_header for ch in ("/", "\\", "@", "?", "#", " ", "\t", "\r", "\n")):
            return False
        try:
            parsed = urlsplit(f"http://{host_header}")
            _ = parsed.port
        except ValueError:
            return False
        if parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment:
            return False
        hostname = (parsed.hostname or "").strip().lower().rstrip(".")
        if not hostname:
            return False
        if _is_loopback_host(hostname):
            return True
        client_ip = str(self.client_address[0]) if getattr(self, "client_address", None) else ""
        raw_trusted = os.environ.get("AVALON_TRUSTED_HOSTS", "")
        if raw_trusted.strip() and _is_loopback_host(client_ip):
            trusted = {
                p.strip().lower().rstrip(".")
                for p in raw_trusted.split(",")
                if p.strip() and "*" not in p
            }
            if hostname in trusted:
                return True
        state_dir = getattr(self.server, "state_dir", None)
        if state_dir is not None and _is_loopback_host(client_ip):
            try:
                from . import tailscale_auto

                if tailscale_auto.is_trusted_loopback_proxy_host(state_dir, host_header, client_ip):
                    return True
            except Exception:
                pass
        return False

    def _origin_allowed(self):
        origin = (self.headers.get("Origin") or "").strip()
        if not origin:
            return True
        parsed = urlsplit(origin)
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            return False
        if parsed.scheme == "tauri" and parsed.hostname in {"localhost", "127.0.0.1", "avalon"}:
            return _is_loopback_host(getattr(self.server, "_bind_host", ""))
        if parsed.scheme in {"http", "https"} and parsed.hostname == "tauri.localhost":
            return _is_loopback_host(getattr(self.server, "_bind_host", ""))
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            return False
        return _is_loopback_host(parsed.hostname) or parsed.netloc == self.headers.get("Host")

    def _authenticate(self):
        auth = self.headers.get("Authorization", "")
        if not auth.startswith("Bearer "):
            self._send_json(401, {"error": "需要 Authorization: Bearer <actor_token>"})
            return None, None
        token = auth[7:].strip()
        me, status = self.server.verify_bearer(token)
        if status != 200 or not me:
            msg = "无法连接中继校验身份" if status == 502 else "Actor Bearer 令牌无效或已被撤销"
            self._send_json(status, {"error": msg})
            return None, None
        return token, me

    def do_OPTIONS(self):
        path = urlsplit(self.path).path
        if path != "/mcp":
            self._send_json(404, {"error": "找不到资源"})
            return
        if not self._host_allowed():
            self._send_json(421, {"error": "非法 Host 头"})
            return
        if not self._origin_allowed():
            self._send_json(403, {"error": "非法 Origin"})
            return
        headers = {"Allow": "POST, DELETE, OPTIONS"}
        origin = (self.headers.get("Origin") or "").strip()
        if origin:
            headers.update({
                "Access-Control-Allow-Origin": origin,
                "Access-Control-Allow-Methods": "GET, POST, DELETE, OPTIONS",
                "Access-Control-Allow-Headers": "Authorization, Content-Type, Accept, Last-Event-ID, Mcp-Session-Id, MCP-Protocol-Version",
                "Access-Control-Expose-Headers": "Mcp-Session-Id, MCP-Protocol-Version",
                "Access-Control-Max-Age": "600",
                "Vary": "Origin",
            })
        self._send_empty(204, extra_headers=headers)

    def _stream_mcp_sse(self):
        token, me = self._authenticate()
        if not token or not me:
            return
        header_proto = (self.headers.get("MCP-Protocol-Version") or "").strip()
        if header_proto and header_proto not in SUPPORTED_PROTOCOL_VERSIONS:
            self._send_json(
                400,
                {"error": f"不支持的 MCP-Protocol-Version：{header_proto}"},
                extra_headers={"MCP-Protocol-Version": DEFAULT_PROTOCOL_VERSION},
            )
            return

        raw_last_id = self.headers.get("Last-Event-ID")
        last_event_id = None
        if raw_last_id is not None:
            cleaned_last_id = str(raw_last_id).strip()
            if len(cleaned_last_id) > 128 or any(ch in cleaned_last_id for ch in ("\r", "\n", "\x00")):
                self._send_json(400, {"error": "Last-Event-ID 请求头格式无效"})
                return
            last_event_id = cleaned_last_id or None

        session_id = (self.headers.get("Mcp-Session-Id") or "").strip()
        token_hash = self.server._token_cache_key(token)
        active_session = None
        if session_id:
            active_session, sess_status = self.server.sessions.get(
                session_id,
                actor=me["id"],
                token_hash=token_hash,
            )
            if sess_status == "not_found":
                self._send_json(
                    404,
                    {"error": "Mcp-Session-Id 无效或已过期，请重新执行 initialize"},
                    extra_headers={"MCP-Protocol-Version": header_proto or DEFAULT_PROTOCOL_VERSION},
                )
                return
            if sess_status == "forbidden":
                self._send_json(
                    403,
                    {"error": "Mcp-Session-Id 与当前认证身份或凭证不匹配"},
                    extra_headers={"MCP-Protocol-Version": header_proto or DEFAULT_PROTOCOL_VERSION},
                )
                return
            cancel_ev = active_session.get("cancel_event") if isinstance(active_session, dict) else None
            if isinstance(cancel_ev, threading.Event) and cancel_ev.is_set():
                self._send_json(
                    404,
                    {"error": "MCP 会话已注销或取消，请重新执行 initialize"},
                    extra_headers={"MCP-Protocol-Version": header_proto or DEFAULT_PROTOCOL_VERSION},
                )
                return

        effective_proto = (
            header_proto
            or (active_session["protocol_version"] if active_session else DEFAULT_PROTOCOL_VERSION)
        )
        actor = me["id"]
        is_owner = bool(me.get("is_owner")) or actor == "owner"
        cancel_ev = active_session.get("cancel_event") if isinstance(active_session, dict) else None
        local_stop = threading.Event()
        ev_queue: queue.Queue = queue.Queue(maxsize=256)
        upstream_sock = None
        upstream_sub = None
        pump_thread = None

        subscriber = getattr(self.server, "event_subscriber", None)
        if subscriber is not None:
            if hasattr(subscriber, "subscribe") and callable(subscriber.subscribe):
                upstream_sub = subscriber.subscribe(
                    last_event_id=last_event_id,
                    actor=actor,
                    is_owner=is_owner,
                )

                def _pump_bus():
                    try:
                        while not local_stop.is_set() and not self.server._stop_event.is_set():
                            item = upstream_sub.get(timeout=0.2, stop_event=local_stop)
                            if item is None:
                                if upstream_sub.closed or local_stop.is_set() or self.server._stop_event.is_set():
                                    break
                                continue
                            ev_tuple = (item.get("id"), item.get("event"), item.get("data"))
                            try:
                                ev_queue.put_nowait(ev_tuple)
                            except queue.Full:
                                try:
                                    ev_queue.get_nowait()
                                except queue.Empty:
                                    pass
                                try:
                                    ev_queue.put_nowait(ev_tuple)
                                except queue.Full:
                                    pass
                    finally:
                        try:
                            ev_queue.put_nowait(_SSE_EOF)
                        except queue.Full:
                            pass

                pump_thread = threading.Thread(target=_pump_bus, name=f"avalon-mcp-sse-bus-{actor}", daemon=True)
            else:
                def _pump_callable():
                    try:
                        for raw_item in subscriber(actor, me, last_event_id, local_stop):
                            if local_stop.is_set() or self.server._stop_event.is_set():
                                break
                            if isinstance(raw_item, dict):
                                ev_tuple = (raw_item.get("id"), raw_item.get("event"), raw_item.get("data"))
                            elif isinstance(raw_item, (tuple, list)) and len(raw_item) == 3:
                                ev_tuple = (raw_item[0], raw_item[1], raw_item[2])
                            elif isinstance(raw_item, (tuple, list)) and len(raw_item) == 2:
                                ev_tuple = (None, raw_item[0], raw_item[1])
                            else:
                                continue
                            try:
                                ev_queue.put_nowait(ev_tuple)
                            except queue.Full:
                                pass
                    finally:
                        try:
                            ev_queue.put_nowait(_SSE_EOF)
                        except queue.Full:
                            pass

                pump_thread = threading.Thread(target=_pump_callable, name=f"avalon-mcp-sse-cb-{actor}", daemon=True)
        else:
            try:
                upstream_sock, initial_bytes, is_chunked = _open_relay_sse_socket(
                    self.server.relay_url,
                    token,
                    last_event_id=last_event_id,
                )
            except RemoteError as exc:
                if exc.status in {401, 403}:
                    self.server.invalidate_bearer(token)
                    self._send_json(exc.status, {"error": str(exc)})
                else:
                    self._send_json(502, {"error": "无法订阅中继实时事件流"})
                return
            except OSError:
                self._send_json(502, {"error": "无法连接到中继实时事件流"})
                return
            pump_thread = threading.Thread(
                target=_pump_upstream_sse_socket,
                args=(upstream_sock, initial_bytes, is_chunked, ev_queue, local_stop),
                name=f"avalon-mcp-sse-http-{actor}",
                daemon=True,
            )

        merged = self._cors_headers()
        merged["MCP-Protocol-Version"] = effective_proto
        if active_session:
            merged["Mcp-Session-Id"] = active_session["session_id"]

        self.close_connection = True
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "close")
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in merged.items():
            self.send_header(k, v)
        self.end_headers()

        pump_thread.start()
        initial_last_seq = _parse_sse_seq(last_event_id)
        seq = initial_last_seq
        keepalive_interval = max(0.05, float(getattr(self.server, "sse_keepalive_seconds", MCP_SSE_KEEPALIVE_SECONDS)))
        last_activity = time.monotonic()

        try:
            self.wfile.write(b": connected\n\n")
            self.wfile.flush()
            while not local_stop.is_set() and not self.server._stop_event.is_set():
                if isinstance(cancel_ev, threading.Event) and cancel_ev.is_set():
                    break
                elapsed = time.monotonic() - last_activity
                wait_sec = max(0.02, min(0.2, keepalive_interval - elapsed))
                try:
                    item = ev_queue.get(timeout=wait_sec)
                except queue.Empty:
                    if time.monotonic() - last_activity >= keepalive_interval - 0.005:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
                        last_activity = time.monotonic()
                    continue

                if item is _SSE_EOF:
                    break
                ev_id, ev_type, ev_data = item
                up_seq = _parse_sse_seq(ev_id)
                if initial_last_seq > 0 and up_seq > 0 and up_seq <= initial_last_seq:
                    continue
                classified = _classify_mcp_notification(ev_type, ev_data, actor, is_owner)
                if classified is None:
                    continue
                rpc_method, rpc_params = classified
                seq = max(seq + 1, up_seq) if up_seq > 0 else (seq + 1)
                rpc_msg = {
                    "jsonrpc": "2.0",
                    "method": rpc_method,
                    "params": rpc_params,
                }
                encoded = json.dumps(rpc_msg, ensure_ascii=False, separators=(",", ":"))
                frame = f"id: {seq}\nevent: message\ndata: {encoded}\n\n".encode("utf-8")
                self.wfile.write(frame)
                self.wfile.flush()
                last_activity = time.monotonic()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError, OSError):
            return
        finally:
            local_stop.set()
            if upstream_sub is not None:
                try:
                    upstream_sub.close()
                except Exception:
                    pass
            if pump_thread is not None and pump_thread.is_alive():
                pump_thread.join(timeout=1.0)
            if upstream_sock is not None:
                try:
                    upstream_sock.close()
                except OSError:
                    pass

    def do_GET(self):
        path = urlsplit(self.path).path
        if path == "/healthz":
            self._send_json(200, {
                "service": "avalon-mcp-http",
                "ok": True,
                "transport": "streamable-http",
                "protocol_version": DEFAULT_PROTOCOL_VERSION,
                "endpoint": "/mcp",
            })
            return
        if not self._host_allowed():
            self._send_json(421, {"error": "非法 Host 头"})
            return
        if path == "/mcp":
            if not self._origin_allowed():
                self._send_json(403, {"error": "非法 Origin"})
                return
            if _accepts_event_stream(self.headers.get("Accept") or ""):
                self._stream_mcp_sse()
                return
            self._send_json(405, {"error": "请使用 POST /mcp 发送 Streamable HTTP JSON-RPC 请求"},
                            extra_headers={"Allow": "POST, DELETE, OPTIONS"})
            return
        self._send_json(404, {"error": "找不到资源"})

    def do_DELETE(self):
        path = urlsplit(self.path).path
        if path != "/mcp":
            self._send_json(404, {"error": "找不到资源"})
            return
        if not self._host_allowed():
            self._send_json(421, {"error": "非法 Host 头"})
            return
        if not self._origin_allowed():
            self._send_json(403, {"error": "非法 Origin"})
            return
        token, me = self._authenticate()
        if not token or not me:
            return
        session_id = (self.headers.get("Mcp-Session-Id") or "").strip()
        if session_id:
            outcome = self.server.sessions.delete(
                session_id,
                actor=me["id"],
                token_hash=self.server._token_cache_key(token),
            )
            if outcome == "not_found":
                self._send_json(404, {"error": "MCP 会话不存在或已注销"})
                return
            if outcome == "forbidden":
                self._send_json(403, {"error": "无权注销其他身份的 MCP 会话"})
                return
        self.server.invalidate_bearer(token)
        self._send_empty(204, extra_headers={"MCP-Protocol-Version": DEFAULT_PROTOCOL_VERSION})

    def do_POST(self):
        try:
            self._handle_post()
        except Exception:
            try:
                self._jsonrpc_error(500, None, -32603, "MCP 服务内部错误")
            except OSError:
                pass

    def _handle_post(self):
        path = urlsplit(self.path).path
        if path != "/mcp":
            self._send_json(404, {"error": "找不到资源"})
            return
        if not self._host_allowed():
            self._send_json(421, {"error": "非法 Host 头"})
            return
        if not self._origin_allowed():
            self._send_json(403, {"error": "非法 Origin"})
            return
        token, me = self._authenticate()
        if not token or not me:
            return
        if self.headers.get("Transfer-Encoding"):
            self._send_json(400, {"error": "不支持 Transfer-Encoding 分块请求"})
            return
        if self.headers.get_content_type() != "application/json":
            self._send_json(415, {"error": "请求须使用 application/json"})
            return
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            self._send_json(400, {"error": "请求长度无效"})
            return
        if length <= 0:
            self._send_json(400, {"error": "请求体不能为空"})
            return
        if length > MAX_HTTP_BODY:
            self._send_json(413, {"error": "请求超过上限"})
            return
        try:
            payload = json.loads(
                self.rfile.read(length).decode("utf-8"),
                parse_constant=_reject_json_constant,
                parse_float=_parse_json_float_strict,
            )
        except (UnicodeError, ValueError, RecursionError):
            self._jsonrpc_error(400, None, -32700, "JSON 解析失败")
            return
        if not isinstance(payload, dict) or payload.get("jsonrpc") != "2.0":
            self._jsonrpc_error(400, None, -32600, "请求须为有效的 JSON-RPC 2.0 对象")
            return

        # Validate explicit MCP-Protocol-Version header (per 2025-11-25 Streamable HTTP spec).
        header_proto = (self.headers.get("MCP-Protocol-Version") or "").strip()
        if header_proto and header_proto not in SUPPORTED_PROTOCOL_VERSIONS:
            self._jsonrpc_error(
                400,
                payload.get("id") if isinstance(payload.get("id"), (str, int)) and not isinstance(payload.get("id"), bool) else None,
                -32600,
                f"不支持的 MCP-Protocol-Version：{header_proto}",
                extra_headers={"MCP-Protocol-Version": DEFAULT_PROTOCOL_VERSION},
            )
            return

        # Accept JSON-RPC client responses per Streamable HTTP specification.
        if "method" not in payload and ("result" in payload or "error" in payload):
            self._send_empty(202, extra_headers={"MCP-Protocol-Version": header_proto or DEFAULT_PROTOCOL_VERSION})
            return

        if not isinstance(payload.get("method"), str) or not payload["method"].strip():
            self._jsonrpc_error(400, None, -32600, "请求须包含有效的 method 字段")
            return

        req_id = payload.get("id")
        if "id" in payload and req_id is not None and (isinstance(req_id, bool) or not isinstance(req_id, (str, int))):
            self._jsonrpc_error(400, None, -32600, "JSON-RPC id 须为字符串或整数")
            return

        method = payload["method"]
        has_id = "id" in payload and req_id is not None
        params = payload.get("params")
        if params is None:
            params = {}
        elif not isinstance(params, dict):
            self._jsonrpc_error(200, req_id, -32602, "params 必须是 JSON 对象")
            return

        meta = params.get("_meta")
        meta_proto = (
            str(meta.get("io.modelcontextprotocol/protocolVersion") or "").strip()
            if isinstance(meta, dict)
            else ""
        )
        if meta_proto and meta_proto not in SUPPORTED_PROTOCOL_VERSIONS:
            self._jsonrpc_error(
                400,
                req_id if has_id else None,
                -32600,
                f"不支持的协议版本元数据：{meta_proto}",
                extra_headers={"MCP-Protocol-Version": DEFAULT_PROTOCOL_VERSION},
            )
            return

        # Validate Mcp-Session-Id header for non-initialize requests (dual-mode compatible when omitted).
        session_id = (self.headers.get("Mcp-Session-Id") or "").strip()
        token_hash = self.server._token_cache_key(token)
        active_session = None
        if method != "initialize" and session_id:
            active_session, sess_status = self.server.sessions.get(
                session_id,
                actor=me["id"],
                token_hash=token_hash,
            )
            if sess_status == "not_found":
                self._jsonrpc_error(
                    404,
                    req_id if has_id else None,
                    -32001,
                    "Mcp-Session-Id 无效或已过期，请重新执行 initialize",
                    extra_headers={"MCP-Protocol-Version": header_proto or DEFAULT_PROTOCOL_VERSION},
                )
                return
            if sess_status == "forbidden":
                self._jsonrpc_error(
                    403,
                    req_id if has_id else None,
                    -32003,
                    "Mcp-Session-Id 与当前认证身份或凭证不匹配",
                    extra_headers={"MCP-Protocol-Version": header_proto or DEFAULT_PROTOCOL_VERSION},
                )
                return
            cancel_ev = active_session.get("cancel_event") if isinstance(active_session, dict) else None
            if isinstance(cancel_ev, threading.Event) and cancel_ev.is_set():
                self._jsonrpc_error(
                    404,
                    req_id if has_id else None,
                    -32001,
                    "MCP 会话已注销或取消，请重新执行 initialize",
                    extra_headers={"MCP-Protocol-Version": header_proto or DEFAULT_PROTOCOL_VERSION},
                )
                return

        effective_proto = (
            header_proto
            or meta_proto
            or (active_session["protocol_version"] if active_session else DEFAULT_PROTOCOL_VERSION)
        )
        resp_headers = {"MCP-Protocol-Version": effective_proto}
        if active_session:
            resp_headers["Mcp-Session-Id"] = active_session["session_id"]

        # MCP notifications (no id) return HTTP 202 Accepted with empty body per Streamable HTTP spec.
        if method == "notifications/initialized" or (not has_id and method.startswith("notifications/")):
            if has_id:
                self._send_json(200, {"jsonrpc": "2.0", "id": req_id, "result": {}}, extra_headers=resp_headers)
            else:
                self._send_empty(202, extra_headers=resp_headers)
            return

        required_id_methods = {
            "initialize",
            "ping",
            "tools/list",
            "tools/call",
            "resources/list",
            "resources/templates/list",
            "resources/read",
            "prompts/list",
            "prompts/get",
        }
        if method in required_id_methods and not has_id:
            self._jsonrpc_error(400, None, -32600, f"方法 {method} 必须提供有效的请求 id", extra_headers=resp_headers)
            return

        if method == "initialize":
            requested = params.get("protocolVersion")
            version = requested if requested in SUPPORTED_PROTOCOL_VERSIONS else DEFAULT_PROTOCOL_VERSION
            created_sess = self.server.sessions.create(
                actor=me["id"],
                token_hash=self.server._token_cache_key(token),
                protocol_version=version,
            )
            init_headers = {
                "MCP-Protocol-Version": version,
                "Mcp-Session-Id": created_sess["session_id"],
            }
            self._send_json(200, {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": version,
                    "capabilities": {
                        "tools": {"listChanged": False},
                        "resources": {"subscribe": False, "listChanged": False},
                        "prompts": {"listChanged": False},
                    },
                    "serverInfo": {"name": "avalon-relaydesk", "version": SERVER_VERSION},
                    "instructions": INSTRUCTIONS,
                },
            }, extra_headers=init_headers)
            return

        if method == "ping":
            self._send_json(200, {"jsonrpc": "2.0", "id": req_id, "result": {}}, extra_headers=resp_headers)
            return

        if method == "tools/list":
            if params.get("cursor") is not None:
                self._jsonrpc_error(200, req_id, -32602, "工具列表只有一页", extra_headers=resp_headers)
                return
            self._send_json(200, {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}, extra_headers=resp_headers)
            return

        if method == "resources/list":
            if params.get("cursor") is not None:
                self._jsonrpc_error(200, req_id, -32602, "资源列表只有一页", extra_headers=resp_headers)
                return
            resources = list_mcp_resources(
                repo_root=self.server.repo_root,
                state_dir=self.server.state_dir,
                extra_skills_dirs=self.server.skills_dirs,
                caller_me=me,
            )
            self._send_json(
                200,
                {"jsonrpc": "2.0", "id": req_id, "result": {"resources": resources}},
                extra_headers=resp_headers,
            )
            return

        if method == "resources/templates/list":
            if params.get("cursor") is not None:
                self._jsonrpc_error(200, req_id, -32602, "资源模板列表只有一页", extra_headers=resp_headers)
                return
            self._send_json(
                200,
                {"jsonrpc": "2.0", "id": req_id, "result": {"resourceTemplates": RESOURCE_TEMPLATES}},
                extra_headers=resp_headers,
            )
            return

        if method == "resources/read":
            uri = params.get("uri")
            if not isinstance(uri, str) or not uri.strip():
                self._jsonrpc_error(200, req_id, -32602, "resources/read 必须提供有效的 uri 字符串", extra_headers=resp_headers)
                return
            cancel_ev = active_session.get("cancel_event") if isinstance(active_session, dict) else None
            if isinstance(cancel_ev, threading.Event) and cancel_ev.is_set():
                self._jsonrpc_error(200, req_id, -32001, "MCP 会话已取消，请求已中止", extra_headers=resp_headers)
                return
            bridge = RelayMCPBridge(self.server.relay_url, token, me["id"])
            try:
                res = read_mcp_resource(
                    bridge,
                    uri,
                    repo_root=self.server.repo_root,
                    state_dir=self.server.state_dir,
                    extra_skills_dirs=self.server.skills_dirs,
                    caller_me=me,
                )
            except ToolValidationError as exc:
                self._jsonrpc_error(200, req_id, -32602, str(exc), extra_headers=resp_headers)
                return
            except ResourceNotFoundError as exc:
                self._jsonrpc_error(200, req_id, -32002, str(exc), extra_headers=resp_headers)
                return
            except ResourceForbiddenError as exc:
                self._jsonrpc_error(200, req_id, -32003, str(exc), extra_headers=resp_headers)
                return
            except RemoteError as exc:
                if exc.status in {401, 403}:
                    self.server.invalidate_bearer(token)
                self._jsonrpc_error(200, req_id, -32003 if exc.status in {401, 403} else -32603, str(exc), extra_headers=resp_headers)
                return
            except OSError:
                self._jsonrpc_error(200, req_id, -32603, "无法连接到中继服务读取资源", extra_headers=resp_headers)
                return
            if isinstance(cancel_ev, threading.Event) and cancel_ev.is_set():
                self._jsonrpc_error(200, req_id, -32001, "MCP 会话已取消，结果已丢弃", extra_headers=resp_headers)
                return
            self._send_json(200, {"jsonrpc": "2.0", "id": req_id, "result": res}, extra_headers=resp_headers)
            return

        if method == "prompts/list":
            if params.get("cursor") is not None:
                self._jsonrpc_error(200, req_id, -32602, "提示词列表只有一页", extra_headers=resp_headers)
                return
            self._send_json(
                200,
                {"jsonrpc": "2.0", "id": req_id, "result": {"prompts": PROMPTS}},
                extra_headers=resp_headers,
            )
            return

        if method == "prompts/get":
            prompt_name = params.get("name")
            if not isinstance(prompt_name, str) or not prompt_name.strip():
                self._jsonrpc_error(200, req_id, -32602, "prompts/get 必须提供有效的 name", extra_headers=resp_headers)
                return
            try:
                res = get_mcp_prompt(prompt_name.strip(), params.get("arguments"))
            except ToolValidationError as exc:
                self._jsonrpc_error(200, req_id, -32602, str(exc), extra_headers=resp_headers)
                return
            self._send_json(200, {"jsonrpc": "2.0", "id": req_id, "result": res}, extra_headers=resp_headers)
            return

        if method == "tools/call":
            tool_name = params.get("name")
            if not isinstance(tool_name, str) or tool_name not in TOOL_NAMES:
                self._jsonrpc_error(200, req_id, -32602, f"未知工具：{tool_name}", extra_headers=resp_headers)
                return
            tool_args = params.get("arguments")
            if tool_args is None:
                tool_args = {}
            if not isinstance(tool_args, dict):
                self._jsonrpc_error(200, req_id, -32602, "工具参数必须是 JSON 对象", extra_headers=resp_headers)
                return
            try:
                validate_tool_arguments(tool_name, tool_args)
            except ToolValidationError as exc:
                self._jsonrpc_error(200, req_id, -32602, str(exc), extra_headers=resp_headers)
                return
            cancel_ev = active_session.get("cancel_event") if isinstance(active_session, dict) else None
            if isinstance(cancel_ev, threading.Event) and cancel_ev.is_set():
                self._jsonrpc_error(200, req_id, -32001, "MCP 会话已取消，工具调用已中止", extra_headers=resp_headers)
                return
            bridge = RelayMCPBridge(self.server.relay_url, token, me["id"])
            try:
                value = bridge.call(tool_name, tool_args)
            except ToolValidationError as exc:
                self._jsonrpc_error(200, req_id, -32602, str(exc), extra_headers=resp_headers)
                return
            except RemoteError as exc:
                if exc.status in {401, 403}:
                    self.server.invalidate_bearer(token)
                self._send_json(200, {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": str(exc)}],
                        "isError": True,
                    },
                }, extra_headers=resp_headers)
                return
            except (ValueError, KeyError) as exc:
                self._send_json(200, {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": str(exc)}],
                        "isError": True,
                    },
                }, extra_headers=resp_headers)
                return
            except OSError:
                self._send_json(200, {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": "无法连接到中继服务，请核对 relaydesk 是否在运行以及地址配置"}],
                        "isError": True,
                    },
                }, extra_headers=resp_headers)
                return
            if isinstance(cancel_ev, threading.Event) and cancel_ev.is_set():
                self._jsonrpc_error(200, req_id, -32001, "MCP 会话已取消，结果已丢弃", extra_headers=resp_headers)
                return
            self._send_json(200, {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(value, ensure_ascii=False)}],
                    "structuredContent": value,
                    "isError": False,
                },
            }, extra_headers=resp_headers)
            return

        if not has_id:
            self._send_empty(202, extra_headers=resp_headers)
            return
        self._jsonrpc_error(200, req_id, -32601, f"不支持的方法：{method}", extra_headers=resp_headers)


def serve_stdio_stdlib(
    bridge,
    *,
    heartbeat_seconds=25.0,
    repo_root=None,
    state_dir=None,
    extra_skills_dirs=None,
    stdin=None,
    stdout=None,
):
    """Zero-dependency pure-stdlib MCP Stdio JSON-RPC 2.0 server fallback.

    Used automatically when the optional third-party `mcp` SDK is absent (such as
    Avalon's embedded Windows Python runtime), reusing the exact same tool/resource/prompt
    definitions and validation rules as Streamable HTTP (`serve-http`).
    """
    in_stream = stdin if stdin is not None else sys.stdin
    out_stream = stdout if stdout is not None else sys.stdout
    write_lock = threading.Lock()
    stop_event = threading.Event()
    caller_me_cache = {"value": None}
    hb_warn_state = {"last_at": float("-inf")}

    def _warn_hb(label: str, exc: BaseException, *, rate_limit: bool) -> None:
        now = time.monotonic()
        if rate_limit and (now - hb_warn_state["last_at"] < HEARTBEAT_WARN_INTERVAL_SECONDS):
            return
        hb_warn_state["last_at"] = now
        safe_msg = PRIVATE_MATERIAL.sub("[REDACTED]", str(exc))[:300]
        try:
            sys.stderr.write(f"[avalon-mcp] {label}: {type(exc).__name__}: {safe_msg}\n")
            sys.stderr.flush()
        except OSError:
            pass

    def _send(obj: dict) -> None:
        line = json.dumps(obj, ensure_ascii=False) + "\n"
        with write_lock:
            out_stream.write(line)
            out_stream.flush()

    def _err(req_id, code: int, message: str) -> None:
        _send({"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}})

    def _get_caller_me():
        if caller_me_cache["value"] is None:
            try:
                caller_me_cache["value"] = bridge.call("relay_whoami", {})
            except Exception:
                caller_me_cache["value"] = None
        return caller_me_cache["value"]

    def _hb_loop():
        interval = max(0.05, float(heartbeat_seconds or 25.0))
        while not stop_event.is_set():
            try:
                bridge.heartbeat()
            except (RemoteError, OSError) as exc:
                _warn_hb("heartbeat transient error", exc, rate_limit=True)
            except Exception as exc:
                # Never silently swallow AttributeError/TypeError or other programming bugs.
                _warn_hb("heartbeat fatal error", exc, rate_limit=False)
                raise
            stop_event.wait(interval)

    hb_thread = None
    if heartbeat_seconds and heartbeat_seconds > 0:
        hb_thread = threading.Thread(target=_hb_loop, name="avalon-mcp-stdio-hb", daemon=True)
        hb_thread.start()

    try:
        for raw_line in in_stream:
            line = raw_line.strip()
            if not line:
                continue
            try:
                payload = json.loads(
                    line,
                    parse_constant=_reject_json_constant,
                    parse_float=_parse_json_float_strict,
                )
            except (UnicodeError, ValueError, RecursionError):
                _err(None, -32700, "JSON 解析失败")
                continue
            if not isinstance(payload, dict) or payload.get("jsonrpc") != "2.0":
                _err(None, -32600, "请求须为有效的 JSON-RPC 2.0 对象")
                continue
            if "method" not in payload:
                continue
            method = payload.get("method")
            req_id = payload.get("id")
            has_id = "id" in payload and req_id is not None
            params = payload.get("params")
            if params is None:
                params = {}
            elif not isinstance(params, dict):
                if has_id:
                    _err(req_id, -32602, "params 必须是 JSON 对象")
                continue

            if not isinstance(method, str) or not method.strip():
                if has_id:
                    _err(req_id, -32600, "请求须包含有效的 method 字段")
                continue

            if method == "notifications/initialized" or (not has_id and method.startswith("notifications/")):
                if has_id:
                    _send({"jsonrpc": "2.0", "id": req_id, "result": {}})
                continue

            if not has_id:
                continue

            if method == "initialize":
                requested = params.get("protocolVersion")
                version = requested if requested in SUPPORTED_PROTOCOL_VERSIONS else DEFAULT_PROTOCOL_VERSION
                _send({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": version,
                        "capabilities": {
                            "tools": {"listChanged": False},
                            "resources": {"subscribe": False, "listChanged": False},
                            "prompts": {"listChanged": False},
                        },
                        "serverInfo": {"name": "avalon-relaydesk", "version": SERVER_VERSION},
                        "instructions": INSTRUCTIONS,
                    },
                })
                continue

            if method == "ping":
                _send({"jsonrpc": "2.0", "id": req_id, "result": {}})
                continue

            if method == "tools/list":
                if params.get("cursor") is not None:
                    _err(req_id, -32602, "工具列表只有一页")
                else:
                    _send({"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}})
                continue

            if method == "resources/list":
                if params.get("cursor") is not None:
                    _err(req_id, -32602, "资源列表只有一页")
                else:
                    res_list = list_mcp_resources(
                        repo_root=repo_root,
                        state_dir=state_dir,
                        extra_skills_dirs=extra_skills_dirs,
                        caller_me=_get_caller_me(),
                    )
                    _send({"jsonrpc": "2.0", "id": req_id, "result": {"resources": res_list}})
                continue

            if method == "resources/templates/list":
                if params.get("cursor") is not None:
                    _err(req_id, -32602, "资源模板列表只有一页")
                else:
                    _send({"jsonrpc": "2.0", "id": req_id, "result": {"resourceTemplates": RESOURCE_TEMPLATES}})
                continue

            if method == "resources/read":
                uri = params.get("uri")
                if not isinstance(uri, str) or not uri.strip():
                    _err(req_id, -32602, "resources/read 必须提供有效的 uri 字符串")
                    continue
                try:
                    res = read_mcp_resource(
                        bridge,
                        uri,
                        repo_root=repo_root,
                        state_dir=state_dir,
                        extra_skills_dirs=extra_skills_dirs,
                        caller_me=_get_caller_me(),
                    )
                except ToolValidationError as exc:
                    _err(req_id, -32602, str(exc))
                except ResourceNotFoundError as exc:
                    _err(req_id, -32002, str(exc))
                except ResourceForbiddenError as exc:
                    _err(req_id, -32003, str(exc))
                except (RemoteError, OSError) as exc:
                    _err(req_id, -32603, str(exc))
                else:
                    _send({"jsonrpc": "2.0", "id": req_id, "result": res})
                continue

            if method == "prompts/list":
                if params.get("cursor") is not None:
                    _err(req_id, -32602, "提示词列表只有一页")
                else:
                    _send({"jsonrpc": "2.0", "id": req_id, "result": {"prompts": PROMPTS}})
                continue

            if method == "prompts/get":
                pname = params.get("name")
                if not isinstance(pname, str) or not pname.strip():
                    _err(req_id, -32602, "prompts/get 必须提供有效的 name")
                    continue
                try:
                    res = get_mcp_prompt(pname.strip(), params.get("arguments"))
                except ToolValidationError as exc:
                    _err(req_id, -32602, str(exc))
                else:
                    _send({"jsonrpc": "2.0", "id": req_id, "result": res})
                continue

            if method == "tools/call":
                tool_name = params.get("name")
                if not isinstance(tool_name, str) or tool_name not in TOOL_NAMES:
                    _err(req_id, -32602, f"未知工具：{tool_name}")
                    continue
                tool_args = params.get("arguments")
                if tool_args is None:
                    tool_args = {}
                if not isinstance(tool_args, dict):
                    _err(req_id, -32602, "工具参数必须是 JSON 对象")
                    continue
                try:
                    validate_tool_arguments(tool_name, tool_args)
                except ToolValidationError as exc:
                    _err(req_id, -32602, str(exc))
                    continue
                try:
                    value = bridge.call(tool_name, tool_args)
                except (ToolValidationError, RemoteError, ValueError, KeyError) as exc:
                    _send({
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {"content": [{"type": "text", "text": str(exc)}], "isError": True},
                    })
                except OSError:
                    _send({
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [{"type": "text", "text": "无法连接到中继服务，请核对 relaydesk 是否在运行以及地址配置"}],
                            "isError": True,
                        },
                    })
                else:
                    _send({
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [{"type": "text", "text": json.dumps(value, ensure_ascii=False)}],
                            "structuredContent": value,
                            "isError": False,
                        },
                    })
                continue

            _err(req_id, -32601, f"不支持的方法：{method}")
    finally:
        stop_event.set()
        if hb_thread is not None:
            hb_thread.join(timeout=1.0)


def create_http_server(
    relay_url="http://127.0.0.1:8765",
    host="127.0.0.1",
    port=8775,
    *,
    state_dir=None,
    repo_root=None,
    skills_dirs=None,
    event_subscriber=None,
    sse_keepalive_seconds: float = MCP_SSE_KEEPALIVE_SECONDS,
):
    if not isinstance(port, int) or isinstance(port, bool) or not 0 <= port <= 65535:
        raise ValueError("port 须为 0 至 65535 的整数")
    return MCPHTTPServer(
        (host, port),
        relay_url,
        state_dir=state_dir,
        repo_root=repo_root,
        skills_dirs=skills_dirs,
        event_subscriber=event_subscriber,
        sse_keepalive_seconds=sse_keepalive_seconds,
    )


def init_actor(state, actor, *, name, location=None, scopes=("demo",), can_initiate=True, coordinator=False):
    """Safely add a new independent local agent identity without altering existing credentials."""
    if not ACTOR_RE.fullmatch(actor) or actor in {"owner", "relay"}:
        raise ValueError("actor 须为 2-64 位小写字母/数字/连字符/下划线标识")
    if not location:
        from .auto_discovery import host_location_label

        location = host_location_label()
    state = Path(state).resolve()
    id_path = state / "identities.json"
    if not id_path.is_file():
        raise ValueError(f"尚未初始化状态目录：{state}")
    identities = json.loads(id_path.read_text(encoding="utf-8"))
    if actor in identities:
        token_path = state / "tokens" / actor
        return {"status": "exists", "actor": actor, "token_file": str(token_path),
                "scopes": identities[actor].get("scopes", [])}
    tokens_dir = state / "tokens"
    ensure_private_dir(tokens_dir, parents=False, exist_ok=True)
    token_path = tokens_dir / actor
    token = secrets.token_urlsafe(32)
    fd = os.open(token_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(token + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    identities[actor] = {
        "name": name,
        "location": location,
        "role": "agent",
        "scopes": list(dict.fromkeys(scopes)),
        "can_initiate": bool(can_initiate),
        **({"coordinator": True} if coordinator else {}),
        "token_hash": hashlib.sha256(token.encode()).hexdigest(),
    }
    # Atomic replace of identities.json preserving 0600 permissions.
    fd, tmp_name = tempfile.mkstemp(dir=state, prefix=".identities-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(identities, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_name, 0o600)
        atomic_replace(tmp_name, id_path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise
    return {"status": "created", "actor": actor, "token_file": str(token_path),
            "scopes": identities[actor]["scopes"]}


def client_config(client, *, repo_root=None, state=None, actor, url="http://127.0.0.1:8765",
                  transport="stdio", mcp_url="http://127.0.0.1:8775/mcp"):
    server_name = f"avalon-{actor}"
    if transport == "http":
        endpoint = _validate_mcp_url(mcp_url)
        if client == "codex":
            return (
                f"codex mcp add {server_name} --url {endpoint} --bearer-token-env-var RELAYDESK_ACTOR_TOKEN\n"
                f"codex mcp get {server_name} --json"
            )
        if client in {"antigravity", "claude"}:
            snippet = {
                "mcpServers": {
                    server_name: {
                        "type": "http",
                        "url": endpoint,
                        "headers": {
                            "Authorization": "Bearer ${RELAYDESK_ACTOR_TOKEN}",
                        },
                    }
                }
            }
            return json.dumps(snippet, ensure_ascii=False, indent=2)
        raise ValueError(f"不支持的客户端：{client}")
    if transport != "stdio":
        raise ValueError(f"不支持的传输方式：{transport}")
    root = Path(repo_root or Path(__file__).resolve().parents[1]).resolve()
    python_exe = resolve_venv_python(root, ".mcp-venv")
    if python_exe is None:
        # Config previews may be requested before the venv has been created.
        python_exe = root / ".mcp-venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    state_dir = Path(state or ".relay").resolve()
    token_file = state_dir / "tokens" / actor
    args = ["-P", "-m", "desk.handoff_mcp", "serve", "--url", url, "--actor", actor,
            "--state", str(state_dir), "--token-file", str(token_file)]
    if client == "codex":
        joined = " ".join(
            [f'"{a}"' if " " in a else a for a in [str(python_exe), *args]]
        )
        return (
            f'codex mcp add --env "PYTHONPATH={root}" {server_name} -- {joined}\n'
            f"codex mcp get {server_name} --json"
        )
    if client in {"antigravity", "claude"}:
        snippet = {
            "mcpServers": {
                server_name: {
                    "command": str(python_exe),
                    "args": args,
                    "env": {"PYTHONPATH": str(root)},
                }
            }
        }
        return json.dumps(snippet, ensure_ascii=False, indent=2)
    raise ValueError(f"不支持的客户端：{client}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    serve_cmd = sub.add_parser("serve", help="通过 stdio 启动 Avalon / RelayDesk MCP 服务")
    serve_cmd.add_argument("--url", default="http://127.0.0.1:8765")
    serve_cmd.add_argument("--actor", required=True)
    serve_cmd.add_argument("--token-file", type=Path)
    serve_cmd.add_argument("--state", type=Path, default=Path(".relay"))
    serve_cmd.add_argument("--heartbeat-seconds", type=float, default=25.0)

    http_cmd = sub.add_parser("serve-http", help="通过 Streamable HTTP 启动统一的 Avalon / RelayDesk MCP 服务")
    http_cmd.add_argument("--relay-url", default="http://127.0.0.1:8765")
    http_cmd.add_argument("--host", default="127.0.0.1")
    http_cmd.add_argument("--port", type=int, default=8775)
    http_cmd.add_argument("--state", type=Path, default=None, help="本地 Avalon 状态目录（用于加载 saber-skills 技能资源）")

    init_cmd = sub.add_parser("init-actor", help="安全注册新的本机独立 Agent 身份（如 antigravity）")
    init_cmd.add_argument("--state", type=Path, default=Path(".relay"))
    init_cmd.add_argument("--actor", required=True)
    init_cmd.add_argument("--name", required=True)
    init_cmd.add_argument("--location", default=None)
    init_cmd.add_argument("--scopes", default="demo")

    cfg_cmd = sub.add_parser("client-config", help="输出 Codex / Antigravity / Claude Code 的 MCP 挂载配置")
    cfg_cmd.add_argument("--client", choices=["codex", "antigravity", "claude"], required=True)
    cfg_cmd.add_argument("--actor", required=True)
    cfg_cmd.add_argument("--state", type=Path, default=Path(".relay"))
    cfg_cmd.add_argument("--url", default="http://127.0.0.1:8765")
    cfg_cmd.add_argument("--transport", choices=["stdio", "http"], default="stdio")
    cfg_cmd.add_argument("--mcp-url", default="http://127.0.0.1:8775/mcp")

    args = parser.parse_args(argv)
    if args.command == "init-actor":
        scopes = [s.strip() for s in args.scopes.split(",") if s.strip()]
        result = init_actor(args.state, args.actor, name=args.name, location=args.location, scopes=scopes)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    if args.command == "client-config":
        print(client_config(args.client, repo_root=Path(__file__).resolve().parents[1],
                            state=args.state, actor=args.actor, url=args.url,
                            transport=args.transport, mcp_url=args.mcp_url))
        return
    if args.command == "serve-http":
        try:
            lock_ctx = (
                nullcontext()
                if is_supervised_process() or args.port == 0
                else service_port_lock(args.state, "mcp-http", args.port)
            )
            with lock_ctx, create_http_server(args.relay_url, args.host, args.port, state_dir=args.state) as server:
                stop_once = threading.Event()

                def _graceful_shutdown(_signum, _frame):
                    if stop_once.is_set():
                        return
                    stop_once.set()
                    threading.Thread(target=server.shutdown, daemon=True).start()

                prev_handlers = {}
                for sig in (signal.SIGINT, signal.SIGTERM):
                    try:
                        prev_handlers[sig] = signal.getsignal(sig)
                        signal.signal(sig, _graceful_shutdown)
                    except (ValueError, OSError):
                        pass
                try:
                    print(f"Avalon MCP Streamable HTTP 已启动 http://{args.host}:{server.server_port}/mcp", flush=True)
                    server.serve_forever()
                finally:
                    for sig, prev in prev_handlers.items():
                        try:
                            signal.signal(sig, prev)
                        except (ValueError, OSError):
                            pass
        except (OwnerBusy, OSError, ValueError) as exc:
            parser.exit(2, f"MCP HTTP 启动失败：{exc}\n")
        except KeyboardInterrupt:
            pass
        return
    token_path = args.token_file or (args.state / "tokens" / args.actor)
    try:
        token = token_path.read_text(encoding="utf-8").strip()
        if not token:
            raise ValueError("凭据文件为空")
        bridge = RelayMCPBridge(args.url, token, args.actor)
        try:
            asyncio.run(serve_stdio(bridge, heartbeat_seconds=args.heartbeat_seconds, state_dir=args.state))
        except ImportError:
            serve_stdio_stdlib(bridge, heartbeat_seconds=args.heartbeat_seconds, state_dir=args.state)
    except (OSError, ValueError) as exc:
        parser.exit(2, f"MCP 启动失败：{exc}\n")
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
