"""Unified Personal & Coding Agent Adapter Hub for Avalon / RelayDesk.

Detects local and isolated project-local CLI agents, inspects MCP/Gateway readiness
read-only (never exposing secrets or raw host home paths), generates accurate setup
snippets, and performs atomic backup-first surgical config sync with rollback.
"""
from __future__ import annotations

import argparse
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import stat
import subprocess
import sys
import threading
import time
import tomllib
from urllib.parse import parse_qs, urlsplit

from . import fs_compat, model_config
from .fs_compat import ensure_private_dir, windows_creationflags
from .model_gateway import MODELS
from .public_text import PRIVATE_MATERIAL
from .store import Fault, timestamp


_PREVIEW_KEY = secrets.token_bytes(32)


DEFAULT_GATEWAY_HOST = "127.0.0.1"
DEFAULT_GATEWAY_PORT = 8771
DEFAULT_MCP_URL = "http://127.0.0.1:8775/mcp"
DEFAULT_MODEL = "smart-pool"
VALID_MODES = frozenset({"mcp", "gateway", "both"})
GATEWAY_GUIDE_ONLY_AGENTS = frozenset({
    "cursor",
    "windsurf",
    "cline",
    "roo_code",
    "qwen_code",
    "trae",
    "nanobot",
    "zeroclaw",
})
ENV_ONLY_GATEWAY_AGENTS = frozenset({"antigravity"})
SYNC_BEGIN = "# BEGIN AVALON AGENT SYNC"
SYNC_END = "# END AVALON AGENT SYNC"
ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
HOME_PATH_RE = re.compile(r"(?:/home/[^/\s]+|/Users/[^/\s]+|/root|[A-Za-z]:\\Users\\[^\\\s]+)")
VERSION_CACHE_TTL = 60.0

_PROBE_LOCK = threading.Lock()
_PROBE_CACHE: dict[tuple[str, str], tuple[float, str | None]] = {}


AGENT_SPECS: tuple[dict, ...] = (
    {
        "id": "codex",
        "name": "Codex CLI",
        "category": "coding",
        "binaries": ("codex",),
        "local_rel_bins": (),
        "config_rel": ".codex/config.toml",
        "format": "toml",
        "mcp_supported": True,
        "gateway_supported": True,
        "roundtable_supported": True,
        "sync_supported": True,
        "notes": "支持 Streamable HTTP MCP、模型网关 Responses 协议与圆桌多方协作。",
    },
    {
        "id": "antigravity",
        "name": "Antigravity (agy)",
        "category": "coding",
        "binaries": ("agy", "antigravity"),
        "local_rel_bins": (),
        "config_rel": ".gemini/config/mcp_config.json",
        "alt_config_rel": ".gemini/antigravity/mcp_config.json",
        "format": "json",
        "mcp_supported": True,
        "gateway_supported": True,
        "roundtable_supported": True,
        "sync_supported": True,
        "notes": "支持 `agy mcp add` 与 mcp_config.json 接入 Avalon MCP 交接和圆桌。",
    },
    {
        "id": "claude",
        "name": "Claude Code",
        "category": "coding",
        "binaries": ("claude",),
        "local_rel_bins": (),
        "config_rel": ".claude/settings.json",
        "alt_mcp_rel": ".claude.json",
        "format": "json",
        "mcp_supported": True,
        "gateway_supported": True,
        "roundtable_supported": True,
        "sync_supported": True,
        "notes": "支持 Anthropic Messages 模型网关代理、HTTP MCP 与圆桌协作。",
    },
    {
        "id": "claude-desktop",
        "name": "Claude Desktop",
        "category": "personal",
        "binaries": (),
        "local_rel_bins": (),
        "config_rel": ".config/Claude/claude_desktop_config.json",
        "format": "json",
        "mcp_supported": True,
        "gateway_supported": False,
        "roundtable_supported": True,
        "sync_supported": True,
        "notes": "支持 Claude Desktop MCP JSON（claude_desktop_config.json）接入 Avalon 交接与圆桌协同。",
    },
    {
        "id": "hermes",
        "name": "Hermes Agent",
        "category": "personal",
        "binaries": ("hermes",),
        "local_rel_bins": (),
        "config_rel": ".hermes/config.yaml",
        "alt_config_rel": ".config/hermes/config.yaml",
        "format": "yaml",
        "mcp_supported": True,
        "gateway_supported": True,
        "roundtable_supported": True,
        "sync_supported": True,
        "notes": "支持自定义模型别名接入网关，以及 `hermes mcp add` 挂载 Avalon MCP。",
    },
    {
        "id": "opencode",
        "name": "OpenCode",
        "category": "coding",
        "binaries": ("opencode",),
        "local_rel_bins": (),
        "config_rel": ".config/opencode/opencode.json",
        "format": "json",
        "mcp_supported": True,
        "gateway_supported": True,
        "roundtable_supported": True,
        "sync_supported": True,
        "notes": "支持远程 Streamable HTTP MCP（opencode.json `mcp`）与 OpenAI 兼容网关。",
    },
    {
        "id": "openclaw",
        "name": "OpenClaw",
        "category": "personal",
        "binaries": ("openclaw",),
        "local_rel_bins": (),
        "config_rel": ".openclaw/openclaw.json",
        "alt_config_rel": ".config/openclaw/config.json",
        "format": "json",
        "mcp_supported": True,
        "gateway_supported": True,
        "roundtable_supported": True,
        "sync_supported": True,
        "notes": "支持 `openclaw mcp add --transport streamable-http` 与多通道协作桥接。",
    },
    {
        "id": "gemini-cli",
        "name": "Gemini CLI",
        "category": "coding",
        "binaries": ("gemini",),
        "local_rel_bins": (".relay/agent-tools/npm/node_modules/.bin/gemini",),
        "config_rel": ".gemini/settings.json",
        "format": "json",
        "mcp_supported": True,
        "gateway_supported": True,
        "roundtable_supported": True,
        "sync_supported": True,
        "notes": "支持 Google Gemini `/v1beta` 模型网关翻译与 `gemini mcp add --transport http`。",
    },
    {
        "id": "goose",
        "name": "Goose CLI",
        "category": "coding",
        "binaries": ("goose",),
        "local_rel_bins": (".relay/agent-tools/bin/goose",),
        "config_rel": ".config/goose/config.yaml",
        "format": "yaml",
        "mcp_supported": True,
        "gateway_supported": True,
        "roundtable_supported": True,
        "sync_supported": True,
        "notes": "支持 Goose YAML `extensions` (streamable_http) 与 OpenAI 兼容网关。",
    },
    {
        "id": "aider",
        "name": "Aider",
        "category": "coding",
        "binaries": ("aider",),
        "local_rel_bins": (".relay/agent-tools/aider-venv/bin/aider",),
        "config_rel": ".aider.conf.yml",
        "format": "yaml",
        "mcp_supported": False,
        "gateway_supported": True,
        "roundtable_supported": True,
        "sync_supported": True,
        "notes": "支持通过 OpenAI 兼容网关路由模型，并可通过交接单/圆桌脚本参与项目协作。",
    },
    {
        "id": "windows-peer",
        "name": "Windows Paired Receiver",
        "category": "bridge",
        "binaries": (),
        "local_rel_bins": (),
        "config_rel": None,
        "format": "bridge",
        "mcp_supported": False,
        "gateway_supported": False,
        "roundtable_supported": True,
        "sync_supported": False,
        "notes": "通过局域网配对授权接入 Windows 端 Codex 接单与跨设备任务协同。",
    },
    {
        "id": "feishu",
        "name": "Feishu / Lark Bridge",
        "category": "bridge",
        "binaries": (),
        "local_rel_bins": (),
        "config_rel": None,
        "format": "bridge",
        "mcp_supported": False,
        "gateway_supported": False,
        "roundtable_supported": True,
        "sync_supported": False,
        "notes": "通过飞书长连接/事件桥接推送提醒并同步圆桌与交接进展。",
    },
    {
        "id": "email-instinct",
        "name": "Email / Instinct Bridge",
        "category": "bridge",
        "binaries": (),
        "local_rel_bins": (),
        "config_rel": None,
        "format": "bridge",
        "mcp_supported": False,
        "gateway_supported": False,
        "roundtable_supported": True,
        "sync_supported": False,
        "notes": "通过 Maildir/EML 队列与只读净化 HTML 简报让邮件型个人助理（如 Instinct）安全参与讨论。",
    },
    {
        "id": "edge-remote",
        "name": "Cloud Edge MCP Connector",
        "category": "cloud",
        "binaries": (),
        "local_rel_bins": (),
        "config_rel": None,
        "format": "cloud",
        "mcp_supported": True,
        "gateway_supported": False,
        "roundtable_supported": True,
        "sync_supported": False,
        "notes": "零公网入站端口的纯出站云边缘中继，支持 Meta Muse / 远端 OAuth 2.1 MCP 客户端安全接入。",
    },
    {
        "id": "cursor",
        "name": "Cursor",
        "category": "coding",
        "binaries": ("cursor", "cursor-agent"),
        "local_rel_bins": (),
        "config_rel": ".cursor/mcp.json",
        "alt_config_rel": ".config/Cursor/User/mcp.json",
        "format": "json",
        "mcp_supported": True,
        "gateway_supported": True,
        "roundtable_supported": True,
        "sync_supported": True,
        "notes": "支持 Cursor MCP JSON (`~/.cursor/mcp.json`) 与 OpenAI 兼容模型网关。",
    },
    {
        "id": "copilot",
        "name": "GitHub Copilot CLI",
        "category": "coding",
        "binaries": ("copilot", "github-copilot-cli"),
        "local_rel_bins": (),
        "config_rel": ".copilot/mcp-config.json",
        "alt_config_rel": ".config/github-copilot/mcp.json",
        "format": "json",
        "mcp_supported": True,
        "gateway_supported": False,
        "roundtable_supported": True,
        "sync_supported": True,
        "notes": "支持 GitHub Copilot CLI MCP 配置与圆桌多方协作。",
    },
    {
        "id": "windsurf",
        "name": "Windsurf (Codeium)",
        "category": "coding",
        "binaries": ("windsurf",),
        "local_rel_bins": (),
        "config_rel": ".codeium/windsurf/mcp_config.json",
        "alt_config_rel": ".windsurf/mcp_config.json",
        "format": "json",
        "mcp_supported": True,
        "gateway_supported": True,
        "roundtable_supported": True,
        "sync_supported": True,
        "notes": "支持 Windsurf Cascade MCP (`mcp_config.json`) 与模型网关接入。",
    },
    {
        "id": "cline",
        "name": "Cline",
        "category": "coding",
        "binaries": ("cline",),
        "local_rel_bins": (),
        "config_rel": ".cline/mcp_settings.json",
        "alt_config_rel": ".config/Code/User/globalStorage/saoudrizwan.claude-dev/settings/cline_mcp_settings.json",
        "format": "json",
        "mcp_supported": True,
        "gateway_supported": True,
        "roundtable_supported": True,
        "sync_supported": True,
        "notes": "支持 Cline MCP (`mcpServers`) 与 OpenAI/Anthropic 兼容模型网关。",
    },
    {
        "id": "roo_code",
        "name": "Roo Code",
        "category": "coding",
        "binaries": ("roo", "roo-code"),
        "local_rel_bins": (),
        "config_rel": ".roo/mcp.json",
        "alt_config_rel": ".config/Code/User/globalStorage/rooveterinaryinc.roo-cline/settings/mcp_settings.json",
        "format": "json",
        "mcp_supported": True,
        "gateway_supported": True,
        "roundtable_supported": True,
        "sync_supported": True,
        "notes": "支持 Roo Code MCP (`mcpServers`) 与自定义模型网关接入。",
    },
    {
        "id": "qwen_code",
        "name": "Qwen Code",
        "category": "coding",
        "binaries": ("qwen", "qwen-code"),
        "local_rel_bins": (),
        "config_rel": ".qwen/settings.json",
        "format": "json",
        "mcp_supported": True,
        "gateway_supported": True,
        "roundtable_supported": True,
        "sync_supported": True,
        "notes": "支持 Qwen Code HTTP MCP (`~/.qwen/settings.json`) 与 OpenAI 兼容模型网关。",
    },
    {
        "id": "trae",
        "name": "Trae",
        "category": "coding",
        "binaries": ("trae", "trae-cli"),
        "local_rel_bins": (),
        "config_rel": ".trae/mcp.json",
        "alt_config_rel": ".config/Trae/User/mcp.json",
        "format": "json",
        "mcp_supported": True,
        "gateway_supported": True,
        "roundtable_supported": True,
        "sync_supported": True,
        "notes": "支持 Trae MCP JSON 与 OpenAI 兼容模型网关接入。",
    },
    {
        "id": "kiro",
        "name": "Kiro",
        "category": "coding",
        "binaries": ("kiro", "kiro-cli"),
        "local_rel_bins": (),
        "config_rel": ".kiro/settings/mcp.json",
        "format": "json",
        "mcp_supported": True,
        "gateway_supported": False,
        "roundtable_supported": True,
        "sync_supported": True,
        "notes": "支持 Kiro MCP (`~/.kiro/settings/mcp.json`) 与圆桌协同。",
    },
    {
        "id": "nanobot",
        "name": "Nanobot",
        "category": "personal",
        "binaries": ("nanobot",),
        "local_rel_bins": (),
        "config_rel": ".nanobot/config.json",
        "alt_config_rel": ".config/nanobot/config.json",
        "format": "json",
        "mcp_supported": True,
        "gateway_supported": True,
        "roundtable_supported": True,
        "sync_supported": True,
        "notes": "轻量级个人 Agent，支持 HTTP MCP 与 OpenAI 兼容网关接入 Avalon。",
    },
    {
        "id": "zeroclaw",
        "name": "ZeroClaw",
        "category": "personal",
        "binaries": ("zeroclaw",),
        "local_rel_bins": (),
        "config_rel": ".zeroclaw/config.json",
        "alt_config_rel": ".config/zeroclaw/config.json",
        "format": "json",
        "mcp_supported": True,
        "gateway_supported": True,
        "roundtable_supported": True,
        "sync_supported": True,
        "notes": "低开销个人 Agent，支持 Streamable HTTP MCP 与 OpenAI 兼容模型网关。",
    },
)

AGENT_MAP: dict[str, dict] = {spec["id"]: spec for spec in AGENT_SPECS}


def _repo_root(repo_root=None) -> Path:
    if repo_root is not None:
        return Path(repo_root).expanduser().resolve()
    return Path(__file__).resolve().parents[1]


def _state_dir(state=None, repo_root=None) -> Path:
    if state is not None:
        return Path(state).expanduser().resolve()
    return _repo_root(repo_root) / ".relay"


def _home_dir(home=None) -> Path:
    if home is not None:
        return Path(home).expanduser().resolve()
    return Path.home().resolve()


def mask_path(path_or_text: str | Path | None, *, home: Path | None = None, repo_root: Path | None = None) -> str:
    """Mask host user home directories and private path prefixes for safe public API display."""
    if path_or_text is None:
        return ""
    text = str(path_or_text)
    if home is not None:
        home_str = str(home.resolve())
        if text == home_str:
            text = "~"
        elif text.startswith(home_str + os.sep):
            text = "~/" + text[len(home_str) + 1 :].replace("\\", "/")
        elif home_str in text:
            text = text.replace(home_str, "~")
    if repo_root is not None:
        root_str = str(repo_root.resolve())
        if root_str in text:
            text = text.replace(root_str, "$AVALON_REPO")
    text = HOME_PATH_RE.sub("~", text)
    return text


def sanitize_version(raw: str | None, *, home: Path | None = None) -> str | None:
    """Keep only a short, privacy-safe single-line version string."""
    if not raw:
        return None
    cleaned = ANSI_RE.sub("", raw)
    for line in cleaned.splitlines():
        candidate = line.strip()
        if not candidate:
            continue
        if candidate.lower().startswith(("npm warn", "warning:", "install directory:")):
            continue
        candidate = re.sub(r"\s+Install directory:.*$", "", candidate, flags=re.I)
        candidate = mask_path(candidate, home=home)
        if PRIVATE_MATERIAL.search(candidate):
            candidate = PRIVATE_MATERIAL.sub("[REDACTED]", candidate)
        return candidate[:120]
    return None


def _validate_mcp_url(mcp_url: str) -> str:
    if not isinstance(mcp_url, str) or not mcp_url.strip():
        raise ValueError("mcp_url 不能为空")
    if re.search(r"""[\x00-\x20\x7f\\'"<>#?@]""", mcp_url):
        raise ValueError("mcp_url 不允许包含凭据、查询参数、片段或控制字符")
    parsed = urlsplit(mcp_url.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.port == 0 or parsed.netloc.endswith(":"):
        raise ValueError("mcp_url 必须是合法的 http/https 地址")
    if parsed.username or parsed.password:
        raise ValueError("mcp_url 不允许内嵌凭据")
    if parsed.scheme == "http" and (parsed.hostname or "").lower() not in {"127.0.0.1", "localhost", "::1"}:
        raise ValueError("非本机回环地址的 mcp_url 必须使用 https")
    return mcp_url.strip()


def _validate_port(port: int) -> int:
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("gateway_port 须为 1 至 65535 的整数")
    return port


def _normalize_gateway_host(host: str | None) -> str:
    raw = str(DEFAULT_GATEWAY_HOST if host is None else host).strip() or DEFAULT_GATEWAY_HOST
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in raw) or any(
        ch in raw for ch in ("/", "\\", "@", "?", "#")
    ):
        raise ValueError("gateway_host 格式无效")
    if raw == "0.0.0.0":
        return "127.0.0.1"
    if raw == "::":
        return "::1"
    return raw


def _format_gateway_base_url(host: str | None, port: int) -> str:
    eff_host = _normalize_gateway_host(host)
    eff_port = _validate_port(port)
    url_host = f"[{eff_host}]" if ":" in eff_host and not eff_host.startswith("[") else eff_host
    return f"http://{url_host}:{eff_port}"


def _validate_model(model: str) -> str:
    if not isinstance(model, str) or not MODELS.fullmatch(model):
        raise ValueError("model 别名格式无效")
    return model


WINDOWS_CONFIG_RELS: dict[str, tuple[tuple[str, str], ...]] = {
    "codex": (("APPDATA", "codex/config.toml"), ("LOCALAPPDATA", "codex/config.toml")),
    "antigravity": (("APPDATA", "gemini/config/mcp_config.json"), ("LOCALAPPDATA", "gemini/antigravity/mcp_config.json")),
    "claude": (("APPDATA", "Claude/settings.json"), ("APPDATA", "claude/settings.json")),
    "claude-desktop": (("APPDATA", "Claude/claude_desktop_config.json"),),
    "hermes": (("APPDATA", "hermes/config.yaml"), ("LOCALAPPDATA", "hermes/config.yaml")),
    "opencode": (("APPDATA", "opencode/opencode.json"), ("LOCALAPPDATA", "opencode/opencode.json")),
    "openclaw": (("APPDATA", "openclaw/openclaw.json"), ("LOCALAPPDATA", "openclaw/config.json")),
    "gemini-cli": (("APPDATA", "gemini/settings.json"), ("LOCALAPPDATA", "gemini/settings.json")),
    "goose": (("APPDATA", "Block/goose/config/config.yaml"), ("APPDATA", "goose/config.yaml")),
    "cursor": (("APPDATA", "Cursor/User/mcp.json"), ("LOCALAPPDATA", "Cursor/mcp.json")),
    "copilot": (("APPDATA", "github-copilot/mcp.json"), ("LOCALAPPDATA", "github-copilot/mcp.json")),
    "windsurf": (("APPDATA", "Windsurf/mcp_config.json"), ("LOCALAPPDATA", "Windsurf/mcp_config.json")),
    "cline": (("APPDATA", "Code/User/globalStorage/saoudrizwan.claude-dev/settings/cline_mcp_settings.json"),),
    "roo_code": (("APPDATA", "Code/User/globalStorage/rooveterinaryinc.roo-cline/settings/mcp_settings.json"),),
    "qwen_code": (("APPDATA", "qwen/settings.json"), ("LOCALAPPDATA", "qwen/settings.json")),
    "trae": (("APPDATA", "Trae/User/mcp.json"), ("LOCALAPPDATA", "Trae/mcp.json")),
    "kiro": (("APPDATA", "Kiro/User/mcp.json"), ("LOCALAPPDATA", "Kiro/mcp.json")),
    "nanobot": (("APPDATA", "nanobot/config.json"), ("LOCALAPPDATA", "nanobot/config.json")),
    "zeroclaw": (("APPDATA", "zeroclaw/config.json"), ("LOCALAPPDATA", "zeroclaw/config.json")),
}

MACOS_CONFIG_RELS: dict[str, tuple[str, ...]] = {
    "cursor": (
        "Library/Application Support/Cursor/User/mcp.json",
    ),
    "cline": (
        "Library/Application Support/Code/User/globalStorage/saoudrizwan.claude-dev/settings/cline_mcp_settings.json",
    ),
    "roo_code": (
        "Library/Application Support/Code/User/globalStorage/rooveterinaryinc.roo-cline/settings/mcp_settings.json",
    ),
    "claude-desktop": (
        "Library/Application Support/Claude/claude_desktop_config.json",
    ),
    "antigravity": (
        "Library/Application Support/Antigravity/User/mcp_config.json",
        "Library/Application Support/Antigravity/mcp_config.json",
    ),
    "trae": (
        "Library/Application Support/Trae/User/mcp.json",
    ),
    "kiro": (
        "Library/Application Support/Kiro/User/mcp.json",
    ),
    "windsurf": (
        "Library/Application Support/Windsurf/User/mcp.json",
        "Library/Application Support/Windsurf/mcp_config.json",
    ),
    "goose": (
        "Library/Application Support/Block/goose/config/config.yaml",
    ),
}

MACOS_APP_BUNDLES: dict[str, tuple[str, ...]] = {
    "cursor": ("Cursor.app",),
    "claude-desktop": ("Claude.app",),
    "antigravity": ("Antigravity.app",),
    "trae": ("Trae.app",),
    "kiro": ("Kiro.app",),
    "windsurf": ("Windsurf.app",),
    "goose": ("Goose.app",),
}

MACOS_APP_SUPPORT_DIRS: dict[str, tuple[str, ...]] = {
    "cursor": ("Library/Application Support/Cursor",),
    "cline": ("Library/Application Support/Code/User/globalStorage/saoudrizwan.claude-dev",),
    "roo_code": ("Library/Application Support/Code/User/globalStorage/rooveterinaryinc.roo-cline",),
    "claude-desktop": ("Library/Application Support/Claude",),
    "antigravity": ("Library/Application Support/Antigravity",),
    "trae": ("Library/Application Support/Trae",),
    "kiro": ("Library/Application Support/Kiro",),
    "windsurf": ("Library/Application Support/Windsurf",),
    "goose": ("Library/Application Support/Block/goose",),
}

_PROBE_ENV_KEYS = frozenset({
    "PATH", "HOME", "USER", "LANG", "LC_ALL", "NODE_ENV",
    # Windows shell & npm/Python CLI runtime essentials
    "SYSTEMROOT", "SystemRoot", "COMSPEC", "ComSpec", "PATHEXT",
    "USERPROFILE", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA",
    "HOMEDRIVE", "HOMEPATH", "TEMP", "TMP",
})


def _macos_extra_search_dirs(home: Path | None = None) -> list[str]:
    if sys.platform != "darwin":
        return []
    fn = getattr(fs_compat, "macos_extra_search_dirs", None)
    if callable(fn):
        return [str(d) for d in fn(home=home)]
    base_home = home if home is not None else Path.home()
    candidates = [
        Path("/opt/homebrew/bin"),
        Path("/opt/homebrew/sbin"),
        Path("/usr/local/bin"),
        Path("/usr/local/sbin"),
        base_home / ".local" / "bin",
        base_home / ".cargo" / "bin",
        base_home / ".npm-global" / "bin",
        base_home / ".bun" / "bin",
        Path("/Applications/Cursor.app/Contents/Resources/app/bin"),
        Path("/Applications/Visual Studio Code.app/Contents/Resources/app/bin"),
        Path("/Applications/Windsurf.app/Contents/Resources/app/bin"),
        Path("/Applications/Trae.app/Contents/Resources/app/bin"),
        Path("/Applications/Kiro.app/Contents/Resources/app/bin"),
    ]
    return [str(d) for d in candidates if d.is_dir()]


def _merge_path_dirs(base_path: str, extra_dirs: list[str]) -> str:
    parts = [p for p in (base_path or "").split(os.pathsep) if p]
    seen = set(parts)
    for d in extra_dirs:
        if d and d not in seen:
            parts.append(d)
            seen.add(d)
    return os.pathsep.join(parts)


def _augment_probe_env_for_macos(
    env: dict[str, str],
    *,
    home: Path | None = None,
    extra_dirs: list[str] | None = None,
) -> dict[str, str]:
    if sys.platform != "darwin":
        return env
    fn = getattr(fs_compat, "augmented_path_env", None)
    if callable(fn):
        return fn(env, extra_dirs=extra_dirs, home=home)
    merged = dict(env)
    additions = list(extra_dirs or []) + _macos_extra_search_dirs(home=home)
    merged["PATH"] = _merge_path_dirs(merged.get("PATH", ""), additions)
    return merged


def _windows_extra_search_dirs(home: Path | None = None) -> list[str]:
    if os.name != "nt":
        return []
    dirs: list[Path] = []
    appdata = os.environ.get("APPDATA")
    localappdata = os.environ.get("LOCALAPPDATA")
    userprofile = os.environ.get("USERPROFILE") or (str(home) if home is not None else "")
    if appdata:
        dirs.append(Path(appdata) / "npm")
    if localappdata:
        dirs.extend([
            Path(localappdata) / "Microsoft" / "WindowsApps",
            Path(localappdata) / "Programs" / "codex",
            Path(localappdata) / "Programs" / "claude",
            Path(localappdata) / "Programs" / "antigravity",
            Path(localappdata) / "Programs" / "hermes",
            Path(localappdata) / "Programs" / "opencode",
            Path(localappdata) / "Programs" / "cursor",
            Path(localappdata) / "Programs" / "Windsurf",
            Path(localappdata) / "Programs" / "Trae",
            Path(localappdata) / "Programs" / "Kiro",
            Path(localappdata) / "Programs" / "qwen",
            Path(localappdata) / "Programs" / "nanobot",
            Path(localappdata) / "Programs" / "zeroclaw",
        ])
    if userprofile:
        dirs.extend([
            Path(userprofile) / ".local" / "bin",
            Path(userprofile) / ".cargo" / "bin",
        ])
    try:
        from . import codex_reader
        dirs.extend(codex_reader.windows_msix_codex_dirs())
    except Exception:
        pass
    return [str(d) for d in dirs if d.is_dir()]


def _find_binary(
    spec: dict,
    *,
    root: Path,
    path_env: str | None = None,
    home: Path | None = None,
) -> tuple[Path | None, str]:
    if spec.get("id") == "codex" and path_env is None:
        override = os.environ.get("RELAY_CODEX_EXE", "").strip()
        if override:
            cand = Path(override)
            if cand.is_absolute() and cand.is_file() and (os.name != "nt" or cand.suffix.lower() == ".exe"):
                return cand, "env"
    effective_path = path_env
    use_fs_which = False
    if effective_path is None:
        if os.name == "nt":
            extra = _windows_extra_search_dirs(home=home)
            base = os.environ.get("PATH", "")
            if extra:
                effective_path = _merge_path_dirs(base, extra)
        elif sys.platform == "darwin":
            if callable(getattr(fs_compat, "which_cross_platform", None)):
                use_fs_which = True
            else:
                extra = _macos_extra_search_dirs(home=home)
                base = os.environ.get("PATH", "")
                if extra:
                    effective_path = _merge_path_dirs(base, extra)
    for name in spec.get("binaries", ()):
        if use_fs_which:
            found = fs_compat.which_cross_platform(name)
        else:
            found = shutil.which(name, path=effective_path)
        if found:
            return Path(found), "system"
    for rel in spec.get("local_rel_bins", ()):
        candidate = root / rel
        candidates = [candidate]
        if os.name == "nt" and not candidate.suffix:
            candidates = [
                candidate.with_suffix(".exe"),
                candidate.with_suffix(".cmd"),
                candidate.with_suffix(".bat"),
                candidate,
            ]
        for item in candidates:
            if item.is_file() and (os.name == "nt" or os.access(item, os.X_OK)):
                return item, "project-local"
    return None, "none"


def _build_probe_env(base_env: dict[str, str] | None = None) -> dict[str, str]:
    source = os.environ if base_env is None else base_env
    allowed_upper = {k.upper() for k in _PROBE_ENV_KEYS}
    return {k: v for k, v in source.items() if k.upper() in allowed_upper}


def _probe_version(binary: Path, *, home: Path, use_cache: bool = True) -> str | None:
    try:
        st = binary.stat()
        cache_key = (str(binary), f"{st.st_mtime_ns}:{st.st_size}")
    except OSError:
        cache_key = (str(binary), "missing")
    now = time.monotonic()
    if use_cache:
        with _PROBE_LOCK:
            cached = _PROBE_CACHE.get(cache_key)
            if cached and now - cached[0] < VERSION_CACHE_TTL:
                return cached[1]
    version = None
    env = _build_probe_env()
    if sys.platform == "darwin":
        env = _augment_probe_env_for_macos(env, home=home, extra_dirs=[str(binary.parent)])
    if os.name == "nt" and binary.suffix.lower() in {".cmd", ".bat"}:
        comspec = env.get("COMSPEC") or env.get("ComSpec") or "cmd.exe"
        cmd = [comspec, "/d", "/c", "call", str(binary), "--version"]
    else:
        cmd = [str(binary), "--version"]
    try:
        proc = subprocess.run(
            cmd,
            # Some clients wait for piped input even on --version.
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=4.0,
            check=False,
            env=env,
            creationflags=windows_creationflags(),
        )
        combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
        version = sanitize_version(combined, home=home)
    except (OSError, subprocess.SubprocessError):
        version = None
    if use_cache:
        with _PROBE_LOCK:
            _PROBE_CACHE[cache_key] = (now, version)
    return version


def _resolve_config_path(spec: dict, *, home: Path) -> Path | None:
    rel = spec.get("config_rel")
    if not rel:
        return None
    if spec["id"] == "codex" and os.environ.get("CODEX_HOME") and home == Path.home().resolve():
        folder = Path(os.environ["CODEX_HOME"])
        if not folder.is_absolute() or not folder.is_relative_to(home) or ".." in folder.parts:
            return None
        return folder / "config.toml"
    primary = home / rel
    if primary.exists():
        return primary
    alt_rel = spec.get("alt_config_rel")
    if alt_rel:
        alt = home / alt_rel
        if alt.exists():
            return alt
    agent_id = spec["id"]
    if sys.platform == "darwin":
        mac_rels = MACOS_CONFIG_RELS.get(agent_id, ())
        for mac_rel in mac_rels:
            candidate = home / mac_rel
            if candidate.exists():
                return candidate
        if agent_id == "claude-desktop" and mac_rels:
            return home / mac_rels[0]
        if agent_id in {"cline", "roo_code"} and mac_rels:
            for mac_rel in mac_rels:
                candidate = home / mac_rel
                if candidate.parent.is_dir() or candidate.parent.parent.is_dir():
                    return candidate
    if os.name == "nt":
        for env_key, win_rel in WINDOWS_CONFIG_RELS.get(agent_id, ()):
            env_base = os.environ.get(env_key)
            if env_base:
                candidate = Path(env_base) / win_rel
                if candidate.is_relative_to(home) and ".." not in candidate.parts and candidate.exists():
                    return candidate
            # Also support test homes containing AppData/Roaming or AppData/Local
            fallback_sub = "AppData/Roaming" if env_key == "APPDATA" else "AppData/Local"
            candidate2 = home / fallback_sub / win_rel
            if candidate2.exists():
                return candidate2
        if agent_id == "claude-desktop":
            appdata = os.environ.get("APPDATA")
            if appdata:
                try:
                    appdata_path = Path(appdata).resolve()
                    home_resolved = home.resolve()
                    if appdata_path == home_resolved or home_resolved in appdata_path.parents:
                        return appdata_path / "Claude" / "claude_desktop_config.json"
                except OSError:
                    pass
            return home / "AppData" / "Roaming" / "Claude" / "claude_desktop_config.json"
    return primary


def _check_client_target(home: Path, target: Path | None) -> Path:
    if target is None or not target.is_relative_to(home) or ".." in target.parts:
        raise ValueError("请手动核对客户端配置目录，无法自动写入。")
    folder = home
    for part in target.relative_to(home).parts[:-1]:
        folder /= part
        if os.path.lexists(folder) and (folder.is_symlink() or not folder.is_dir() or
                getattr(folder.lstat(), "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)):
            raise ValueError("客户端配置目录包含链接或特殊文件，请在本机手动核对。")
    for path in (target, model_config._backup_path(target), model_config._created_marker_path(target)):
        if not os.path.lexists(path):
            continue
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or
                getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)):
            raise ValueError("拒绝写入符号链接路径、硬链接或特殊文件。")
        if info.st_size > 2 * 1024 * 1024:
            raise ValueError("客户端配置超过 2 MiB，请手动核对。")
    return target


def _read_text_safe(path: Path | None) -> str:
    if path is None:
        return ""
    try:
        if not path.is_file() or path.is_symlink() or path.stat().st_size > 2 * 1024 * 1024:
            return ""
        return path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ""


def _detect_mcp_configured(spec: dict, *, home: Path, state: Path) -> bool:
    agent_id = spec["id"]
    if agent_id == "edge-remote":
        cfg = state / "edge.json"
        return cfg.is_file() and not cfg.is_symlink()
    if not spec.get("mcp_supported"):
        return False
    paths: list[Path | None] = [_resolve_config_path(spec, home=home)]
    if spec.get("alt_mcp_rel"):
        paths.append(home / spec["alt_mcp_rel"])
    if sys.platform == "darwin":
        for mac_rel in MACOS_CONFIG_RELS.get(agent_id, ()):
            cand = home / mac_rel
            if cand not in paths:
                paths.append(cand)
    markers = (
        f"avalon-{agent_id}",
        "avalon-relaydesk",
        "desk.handoff_mcp",
        ":8775/mcp",
    )
    for path in paths:
        text = _read_text_safe(path)
        if text and any(m in text for m in markers):
            return True
    return False


def _detect_gateway_configured(
    spec: dict,
    *,
    home: Path,
    gateway_host: str = DEFAULT_GATEWAY_HOST,
    gateway_port: int = DEFAULT_GATEWAY_PORT,
) -> bool:
    if not spec.get("gateway_supported"):
        return False
    agent_id = spec["id"]
    if agent_id in GATEWAY_GUIDE_ONLY_AGENTS or agent_id in ENV_ONLY_GATEWAY_AGENTS:
        # IDE / env-only agents configure custom LLM providers in UI settings or env vars, never inside mcp.json.
        return False
    text = _read_text_safe(_resolve_config_path(spec, home=home))
    if not text:
        return False
    eff_host = _normalize_gateway_host(gateway_host)
    eff_port = _validate_port(gateway_port)
    base_url = _format_gateway_base_url(eff_host, eff_port)
    url_host = f"[{eff_host}]" if ":" in eff_host and not eff_host.startswith("[") else eff_host
    markers = [
        model_config.MANAGED_BEGIN,
        SYNC_BEGIN,
        "[model_providers.relaydesk]",
        "Avalon Gateway",
        "RELAYDESK_MODEL_KEY",
        '"avalon_gateway"',
        base_url,
        f"{url_host}:{eff_port}",
    ]
    if eff_host in {"127.0.0.1", "localhost", "::1"}:
        markers.extend([
            f"127.0.0.1:{eff_port}",
            f"localhost:{eff_port}",
        ])
    return any(marker in text for marker in markers)


def _bridge_installed_status(agent_id: str, *, state: Path) -> tuple[bool, str | None]:
    if agent_id == "windows-peer":
        pair_dir = state / "pairing"
        reg = pair_dir / "registry.sqlite"
        if not reg.is_file() or reg.is_symlink():
            return False, "unpaired"
        try:
            from .pair_registry import registered

            peers = registered(pair_dir)
            paired = [info for info in peers.values() if info.get("pairing_status") == "paired"]
            recent = sum(1 for info in paired if info.get("recent"))
            if paired:
                suffix = f" ({recent} online)" if recent else ""
                return True, f"{len(paired)} paired{suffix}"
            return False, f"{len(peers)} registered" if peers else "unpaired"
        except Exception:
            return False, "registry-detected"
    if agent_id == "feishu":
        cfg = state / "feishu.json"
        if cfg.is_file() and not cfg.is_symlink():
            return True, "configured"
        return False, "unconfigured"
    if agent_id == "email-instinct":
        mail_root = state / "email-bridge"
        return True, "ready (maildir/eml)" if mail_root.is_dir() else "builtin"
    if agent_id == "edge-remote":
        cfg = state / "edge.json"
        if cfg.is_file() and not cfg.is_symlink():
            return True, "edge-outbound"
        return True, "local-only (zero inbound)"
    return False, None


def build_mcp_snippet(agent_id: str, *, mcp_url: str = DEFAULT_MCP_URL, actor: str | None = None) -> str:
    """Return a clean, secret-free MCP connection snippet for the given agent."""
    endpoint = _validate_mcp_url(mcp_url)
    quoted_endpoint = shlex.quote(endpoint)
    server_name = f"avalon-{actor or agent_id}"
    quoted_server = shlex.quote(server_name)
    token_expr = "${RELAYDESK_ACTOR_TOKEN:?请先设置令牌}"
    if agent_id == "codex":
        return (
            f"codex mcp add {quoted_server} --url {quoted_endpoint} --bearer-token-env-var RELAYDESK_ACTOR_TOKEN\n"
            f"# Or in ~/.codex/config.toml:\n"
            f"[mcp_servers.{server_name}]\n"
            f'url = {json.dumps(endpoint)}\n'
            f'bearer_token_env_var = "RELAYDESK_ACTOR_TOKEN"\n'
        )
    if agent_id == "antigravity":
        return (
            f'agy mcp add --type http --header "Authorization: Bearer {token_expr}" '
            f"{quoted_server} {quoted_endpoint}\n"
        )
    if agent_id == "claude":
        return (
            f'claude mcp add --transport http {quoted_server} {quoted_endpoint} '
            f'--header "Authorization: Bearer {token_expr}"\n'
        )
    if agent_id == "hermes":
        return (
            f"hermes mcp add {quoted_server} --url {quoted_endpoint} --auth header\n"
            f"# Header: Authorization: Bearer {token_expr}\n"
        )
    if agent_id == "opencode":
        return (
            f'opencode mcp add {quoted_server} --url {quoted_endpoint} '
            f'--header "Authorization=Bearer {token_expr}"\n'
        )
    if agent_id == "openclaw":
        return (
            f"openclaw mcp add {quoted_server} --transport streamable-http --url {quoted_endpoint} "
            f'--header "Authorization=Bearer {token_expr}"\n'
        )
    if agent_id == "gemini-cli":
        return (
            f'gemini mcp add --transport http --header "Authorization: Bearer {token_expr}" '
            f"{quoted_server} {quoted_endpoint}\n"
        )
    if agent_id == "goose":
        return (
            "extensions:\n"
            f"  {server_name}:\n"
            "    type: streamable_http\n"
            f"    uri: {endpoint}\n"
            "    enabled: true\n"
            "    headers:\n"
            '      Authorization: "Bearer ${RELAYDESK_ACTOR_TOKEN}"\n'
        )
    if agent_id == "edge-remote":
        return (
            "# Zero-inbound-port remote MCP connector (Edge Relay -> Outbound Tunnel -> Local Avalon)\n"
            "python3 -m desk.edge_client --edge-url https://edge.example.invalid --node-id local-avalon\n"
        )
    if agent_id in {
        "cursor", "copilot", "windsurf", "cline", "roo_code",
        "qwen_code", "trae", "kiro", "nanobot", "zeroclaw", "claude-desktop",
    }:
        return json.dumps(
            {
                "mcpServers": {
                    server_name: {
                        "type": "http",
                        "url": endpoint,
                        "headers": {"Authorization": "Bearer ${RELAYDESK_ACTOR_TOKEN}"},
                    }
                }
            },
            ensure_ascii=False,
            indent=2,
        ) + "\n"
    return ""


def _resolve_live_gateway_context(state=None) -> tuple[str, int, str]:
    """Read live gateway host, port, and default route alias from state if available."""
    host = DEFAULT_GATEWAY_HOST
    port = DEFAULT_GATEWAY_PORT
    alias = DEFAULT_MODEL
    if state is not None:
        try:
            from . import gateway_bridge

            live_host, live_port, _, _ = gateway_bridge.gateway_settings_full(state)
            host = _normalize_gateway_host(live_host)
            port = int(live_port)
            alias = gateway_bridge.default_route_alias(state, fallback=DEFAULT_MODEL)
        except Exception:
            pass
    return host, port, alias


def _resolve_live_gateway_defaults(state=None) -> tuple[int, str]:
    """Read live gateway port and default route alias from state if available."""
    _, port, alias = _resolve_live_gateway_context(state)
    return port, alias


def _gateway_sync_mode(spec: dict) -> str:
    if not spec.get("gateway_supported"):
        return "none"
    aid = spec["id"]
    if aid in GATEWAY_GUIDE_ONLY_AGENTS or aid in ENV_ONLY_GATEWAY_AGENTS:
        return "gateway_guide"
    return "file_sync"


def _mcp_sync_mode(spec: dict) -> str:
    if spec.get("mcp_supported") and spec.get("sync_supported"):
        return "mcp_sync"
    return "none"


def build_gateway_guide(
    agent_id: str,
    *,
    gateway_host: str = DEFAULT_GATEWAY_HOST,
    gateway_port: int = DEFAULT_GATEWAY_PORT,
    model: str | None = None,
    alias: str | None = None,
) -> dict | None:
    """Return structured, zero-secret model gateway setup instructions for any gateway-capable agent."""
    spec = AGENT_MAP.get(agent_id)
    if not spec or not spec.get("gateway_supported"):
        return None
    eff_host = _normalize_gateway_host(gateway_host)
    port = _validate_port(gateway_port)
    eff_alias = _validate_model(alias if alias is not None else (model or DEFAULT_MODEL))
    base = _format_gateway_base_url(eff_host, port)
    openai_url = f"{base}/v1"
    gemini_url = f"{base}/v1beta"
    sync_mode = _gateway_sync_mode(spec)
    key_hint = "填写本地模型网关主密钥（RELAYDESK_MODEL_KEY）或在「密钥与权限」为该 Agent 单独签发的 avk_* 密钥"

    guide_table = {
        "cursor": (
            "openai",
            openai_url,
            [
                "打开 Cursor Settings -> Models。",
                f"开启 Override OpenAI Base URL，填入：{openai_url}",
                "在 OpenAI API Key 中填入网关主密钥或为 Cursor 签发的 avk_* 密钥。",
                f"点击 Add Custom Model，填入路由别名：{eff_alias} 并启用。",
            ],
        ),
        "windsurf": (
            "openai",
            openai_url,
            [
                "打开 Windsurf Settings -> Custom OpenAI-Compatible Provider。",
                f"Base URL 填入：{openai_url}",
                "API Key 填入网关主密钥或为 Windsurf 签发的 avk_* 密钥。",
                f"Model Name 填入路由别名：{eff_alias}",
            ],
        ),
        "cline": (
            "openai",
            openai_url,
            [
                "打开 VS Code Cline 扩展设置 -> API Provider 选择 OpenAI Compatible。",
                f"Base URL 填入：{openai_url}（如需原生 Anthropic 协议则选 Anthropic 并填 {base}）。",
                "API Key 填入网关主密钥或为 Cline 签发的 avk_* 密钥。",
                f"Model ID 填入路由别名：{eff_alias}",
            ],
        ),
        "roo_code": (
            "openai",
            openai_url,
            [
                "打开 Roo Code Providers 设置 -> API Provider 选择 OpenAI Compatible。",
                f"Base URL 填入：{openai_url}",
                "API Key 填入网关主密钥或为 Roo Code 签发的 avk_* 密钥。",
                f"Model 填入路由别名：{eff_alias}",
            ],
        ),
        "qwen_code": (
            "openai",
            openai_url,
            [
                "通过环境变量或 Qwen Code Provider 设置指向本地模型网关（勿写入 mcp.json）。",
                f"OPENAI_BASE_URL={openai_url}",
                "OPENAI_API_KEY=<网关密钥或 avk_* 密钥>",
                f"OPENAI_MODEL={eff_alias}",
            ],
        ),
        "trae": (
            "openai",
            openai_url,
            [
                "打开 Trae 设置 -> 模型管理 -> 添加自定义 OpenAI 兼容模型。",
                f"API Base URL 填入：{openai_url}",
                "API Key 填入网关主密钥或为 Trae 签发的 avk_* 密钥。",
                f"模型标识填入路由别名：{eff_alias}",
            ],
        ),
        "nanobot": (
            "openai",
            openai_url,
            [
                "在 Nanobot 模型提供商设置中选择 OpenAI Compatible（MCP 仍可由 Avalon 自动同步）。",
                f"Base URL 填入：{openai_url}",
                "API Key 填入网关主密钥或为 Nanobot 签发的 avk_* 密钥。",
                f"Model 填入路由别名：{eff_alias}",
            ],
        ),
        "zeroclaw": (
            "openai",
            openai_url,
            [
                "在 ZeroClaw 模型配置中选择 OpenAI Compatible 端点（勿将无效键写入 MCP 节）。",
                f"Base URL 填入：{openai_url}",
                "API Key 填入网关主密钥或为 ZeroClaw 签发的 avk_* 密钥。",
                f"Model 填入路由别名：{eff_alias}",
            ],
        ),
        "antigravity": (
            "gemini",
            gemini_url,
            [
                "Antigravity 通过环境变量接入本地模型网关（mcp_config.json 仅负责 MCP 同步）。",
                f"GOOGLE_GEMINI_BASE_URL={gemini_url}",
                "GEMINI_API_KEY=<网关密钥>",
                f"GEMINI_MODEL={eff_alias}",
            ],
        ),
        "claude": (
            "anthropic",
            base,
            [
                f"ANTHROPIC_BASE_URL={base}",
                "ANTHROPIC_AUTH_TOKEN=<网关密钥>（支持原子写入 ~/.claude/settings.json 或会话级环境变量）",
                f"Model Alias={eff_alias}",
            ],
        ),
        "gemini-cli": (
            "gemini",
            gemini_url,
            [
                f"GOOGLE_GEMINI_BASE_URL={gemini_url}",
                "GEMINI_API_KEY=<网关密钥>",
                f"GEMINI_MODEL={eff_alias}",
            ],
        ),
    }

    if agent_id in guide_table:
        protocol, base_url, steps = guide_table[agent_id]
    else:
        protocol = "openai"
        base_url = openai_url
        steps = [
            f"Base URL: {openai_url}",
            "API Key Env: RELAYDESK_MODEL_KEY",
            f"Model Alias: {eff_alias}",
        ]

    return {
        "mode": sync_mode,
        "title": f"{spec['name']} 模型网关接入指引",
        "protocol": protocol,
        "base_url": base_url,
        "api_key_env": "RELAYDESK_MODEL_KEY",
        "api_key_hint": key_hint,
        "model": eff_alias,
        "alias": eff_alias,
        "steps": steps,
    }


def build_gateway_snippet(
    agent_id: str,
    *,
    gateway_host: str = DEFAULT_GATEWAY_HOST,
    gateway_port: int = DEFAULT_GATEWAY_PORT,
    model: str = DEFAULT_MODEL,
    alias: str | None = None,
) -> str:
    """Return a clean, secret-free model gateway snippet or IDE setup guide for the given agent."""
    eff_host = _normalize_gateway_host(gateway_host)
    port = _validate_port(gateway_port)
    eff_alias = _validate_model(alias if alias is not None else model)
    url = _format_gateway_base_url(eff_host, port)
    if agent_id in {"codex", "hermes", "claude"}:
        return model_config.snippet(agent_id, eff_alias, port, host=eff_host)
    if agent_id == "gemini-cli":
        return model_config.snippet("gemini", eff_alias, port, host=eff_host)
    if agent_id == "antigravity":
        return model_config.snippet("gemini", eff_alias, port, host=eff_host)
    if agent_id == "opencode":
        return json.dumps(
            {
                "provider": {
                    "avalon": {
                        "name": "Avalon Gateway",
                        "options": {"baseURL": f"{url}/v1", "apiKey": "{env:RELAYDESK_MODEL_KEY}"},
                        "models": {eff_alias: {"name": eff_alias}},
                    }
                }
            },
            ensure_ascii=False,
            indent=2,
        ) + "\n"
    if agent_id == "openclaw":
        return json.dumps(
            {
                "models": {
                    "providers": {
                        "avalon": {
                            "baseUrl": f"{url}/v1",
                            "api": "openai-completions",
                            "apiKey": "${RELAYDESK_MODEL_KEY}",
                            "models": [{"id": eff_alias, "name": f"Avalon ({eff_alias})"}],
                        }
                    }
                }
            },
            ensure_ascii=False,
            indent=2,
        ) + "\n"
    if agent_id == "goose":
        return (
            "GOOSE_PROVIDER: openai\n"
            f"OPENAI_HOST: {url}\n"
            f"GOOSE_MODEL: {eff_alias}\n"
            '# Export OPENAI_API_KEY="$RELAYDESK_MODEL_KEY"\n'
        )
    if agent_id == "aider":
        return (
            f"openai-api-base: {url}/v1\n"
            f"model: openai/{eff_alias}\n"
            '# Export OPENAI_API_KEY="$RELAYDESK_MODEL_KEY"\n'
        )
    if agent_id in GATEWAY_GUIDE_ONLY_AGENTS:
        guide = build_gateway_guide(agent_id, gateway_host=eff_host, gateway_port=port, alias=eff_alias)
        assert guide is not None
        lines = [
            f"# {guide['title']}（请在 IDE 设置中填写，不会向 mcp.json 写入无效字段）",
            f"Base URL:    {guide['base_url']}",
            f"API Key Env: {guide['api_key_env']}  # {guide['api_key_hint']}",
            f"Model Alias: {guide['model']}",
            "",
            "# 配置步骤：",
            *(f"# {i}. {step}" for i, step in enumerate(guide["steps"], 1)),
        ]
        return "\n".join(lines) + "\n"
    return ""


def _has_macos_bundle_or_support(
    agent_id: str,
    *,
    home: Path,
    use_host_env: bool = True,
) -> bool:
    if sys.platform != "darwin":
        return False
    for rel in MACOS_APP_SUPPORT_DIRS.get(agent_id, ()):
        if (home / rel).is_dir():
            return True
    for rel in MACOS_CONFIG_RELS.get(agent_id, ()):
        if (home / rel).is_file():
            return True
    for bundle in MACOS_APP_BUNDLES.get(agent_id, ()):
        if (home / "Applications" / bundle).exists():
            return True
        if use_host_env and (Path("/Applications") / bundle).exists():
            return True
    return False


def _detect_desktop_app_fallback(
    spec: dict,
    *,
    home: Path,
    use_host_env: bool = True,
) -> tuple[bool, str | None, str | None]:
    """Detect desktop-only app installs (no headless CLI on PATH) for MCP onboarding."""
    agent_id = spec.get("id")
    if agent_id == "antigravity":
        agy_note = (
            "已检测到本机 Antigravity 桌面端，支持通过 mcp_config.json 接入 Avalon MCP"
            "（如需后台无头自动派单 worker，可再安装 agy CLI）。"
        )
        if (home / ".gemini" / "antigravity").is_dir():
            return True, "desktop-mcp", agy_note
        if use_host_env and os.name == "nt":
            localappdata = os.environ.get("LOCALAPPDATA")
            if localappdata and (Path(localappdata) / "Antigravity").is_dir():
                return True, "desktop-mcp", agy_note
        if _has_macos_bundle_or_support("antigravity", home=home, use_host_env=use_host_env):
            return True, "desktop-mcp", agy_note
        return False, None, None

    if agent_id == "claude-desktop":
        if _has_macos_bundle_or_support("claude-desktop", home=home, use_host_env=use_host_env):
            return True, "desktop-app", None
        if (home / ".config" / "Claude" / "claude_desktop_config.json").is_file() or (home / ".config" / "Claude").is_dir():
            return True, "desktop-app", None
        if os.name == "nt":
            if (home / "AppData" / "Roaming" / "Claude" / "claude_desktop_config.json").is_file() or (
                home / "AppData" / "Roaming" / "Claude"
            ).is_dir():
                return True, "desktop-app", None
            if use_host_env:
                appdata = os.environ.get("APPDATA")
                localappdata = os.environ.get("LOCALAPPDATA")
                if appdata and (Path(appdata) / "Claude").is_dir():
                    return True, "desktop-app", None
                if localappdata and (Path(localappdata) / "AnthropicClaude").is_dir():
                    return True, "desktop-app", None
        return False, None, None

    if agent_id and _has_macos_bundle_or_support(agent_id, home=home, use_host_env=use_host_env):
        return True, "desktop-app", None

    return False, None, None


def list_agents(
    state=None,
    repo_root=None,
    *,
    home=None,
    path_env: str | None = None,
    gateway_host: str | None = None,
    gateway_port: int | None = None,
    mcp_url: str = DEFAULT_MCP_URL,
    model: str | None = None,
    alias: str | None = None,
    use_cache: bool = True,
) -> dict:
    """List all supported local, downloaded, remote, and bridge agents with masked paths."""
    root = _repo_root(repo_root)
    state_path = _state_dir(state, root)
    home_path = _home_dir(home)
    allow_cache = use_cache and home is None and path_env is None

    live_host, live_port, live_alias = _resolve_live_gateway_context(state_path)
    eff_host = _normalize_gateway_host(live_host if gateway_host is None else gateway_host)
    eff_port = _validate_port(live_port if gateway_port is None else gateway_port)
    eff_alias = _validate_model(
        alias if (isinstance(alias, str) and alias.strip()) else (model if (isinstance(model, str) and model.strip()) else live_alias)
    )

    agents = []
    for spec in AGENT_SPECS:
        agent_id = spec["id"]
        cfg_path = _resolve_config_path(spec, home=home_path)
        cfg_display = mask_path(cfg_path, home=home_path, repo_root=root) if cfg_path else (
            "需手动管理自定义目录" if agent_id == "codex" else "internal")
        notes = spec["notes"]

        if spec["category"] in {"coding", "personal"}:
            binary, source = _find_binary(spec, root=root, path_env=path_env, home=home_path)
            binary_found = binary is not None
            version = _probe_version(binary, home=home_path, use_cache=allow_cache) if binary else None
            installed = binary_found
            if not binary_found:
                desk_ok, desk_ver, desk_note = _detect_desktop_app_fallback(
                    spec,
                    home=home_path,
                    use_host_env=(home is None and path_env is None),
                )
                if desk_ok:
                    installed = True
                    source = "desktop-app"
                    version = desk_ver
                    if desk_note:
                        notes = desk_note
        else:
            binary = None
            source = "builtin"
            binary_found = False
            installed, version = _bridge_installed_status(agent_id, state=state_path)

        mcp_configured = _detect_mcp_configured(spec, home=home_path, state=state_path)
        gateway_configured = _detect_gateway_configured(
            spec,
            home=home_path,
            gateway_host=eff_host,
            gateway_port=eff_port,
        )
        mcp_snippet = build_mcp_snippet(agent_id, mcp_url=mcp_url) if spec["mcp_supported"] else ""
        gateway_snippet = (
            build_gateway_snippet(agent_id, gateway_host=eff_host, gateway_port=eff_port, alias=eff_alias)
            if spec["gateway_supported"]
            else ""
        )
        gateway_guide = (
            build_gateway_guide(agent_id, gateway_host=eff_host, gateway_port=eff_port, alias=eff_alias)
            if spec["gateway_supported"]
            else None
        )
        has_backup = False
        if cfg_path is not None and spec.get("sync_supported"):
            bk = model_config._backup_path(cfg_path)
            cm = model_config._created_marker_path(cfg_path)
            has_backup = (bk.is_file() and not bk.is_symlink()) or (cm.is_file() and not cm.is_symlink())

        agents.append(
            {
                "id": agent_id,
                "name": spec["name"],
                "category": spec["category"],
                "installed": bool(installed),
                "version": version,
                "binary_found": bool(binary_found),
                "binary_source": source,
                "mcp_supported": bool(spec["mcp_supported"]),
                "gateway_supported": bool(spec["gateway_supported"]),
                "roundtable_supported": bool(spec["roundtable_supported"]),
                "mcp_configured": bool(mcp_configured),
                "gateway_configured": bool(gateway_configured),
                "sync_supported": bool(spec["sync_supported"]),
                "mcp_sync_mode": _mcp_sync_mode(spec),
                "gateway_sync_mode": _gateway_sync_mode(spec),
                "has_backup": bool(has_backup),
                "config_path_display": cfg_display,
                "mcp_snippet": mcp_snippet,
                "gateway_snippet": gateway_snippet,
                "gateway_guide": gateway_guide,
                "notes": notes,
            }
        )

    summary = {
        "total": len(agents),
        "installed": sum(1 for item in agents if item["installed"]),
        "local_binaries": sum(1 for item in agents if item["binary_found"]),
        "mcp_ready": sum(1 for item in agents if item["mcp_supported"]),
        "mcp_configured": sum(1 for item in agents if item["mcp_configured"]),
        "gateway_configured": sum(1 for item in agents if item["gateway_configured"]),
    }
    return {
        "available": True,
        "updated_at": timestamp(),
        "gateway_host": eff_host,
        "gateway_port": eff_port,
        "gateway_alias": eff_alias,
        "summary": summary,
        "agents": agents,
    }


_YAML_KEYS = {
    "hermes": (("model_aliases",), ("mcp_servers",)),
    "goose": (("GOOSE_PROVIDER", "OPENAI_HOST", "GOOSE_MODEL"), ("extensions",)),
    "aider": (("openai-api-base", "model"), ()),
}


def _upsert_sync_block(orig_text: str, body: str, agent_id: str, mode: str) -> str:
    """Keep the other half of older, shared Avalon YAML blocks on a partial sync."""
    gateway_keys, mcp_keys = _YAML_KEYS[agent_id]
    pattern = re.compile(rf"^{re.escape(SYNC_BEGIN)}\r?\n(.*?)^{re.escape(SYNC_END)}(?:\r?\n|\Z)", re.M | re.S)
    block_match = pattern.search(orig_text)
    if any(orig_text.count(tag) != int(bool(block_match)) for tag in (SYNC_BEGIN, SYNC_END)):
        raise ValueError("现有 Avalon 同步标记不完整或重复，请先手动核对。")
    outside = pattern.sub("", orig_text, count=1)
    if block_match:
        # Only parse the top-level keys the old writer generated. Never load
        # arbitrary YAML tags, or discard an unrecognized top-level field.
        existing = {}
        current = None
        for line in block_match[1].splitlines():
            if line and not line[0].isspace():
                current = line.partition(":")[0]
                if current not in gateway_keys + mcp_keys or current in existing:
                    raise ValueError("同步区存在未知字段或重复键，请核对后再同步。")
                existing[current] = []
            if current is not None:
                existing[current].append(line)
        keep = gateway_keys if mode == "mcp" else mcp_keys if mode == "gateway" else ()
        saved = "\n".join(line for key in keep for line in existing.get(key, ())).rstrip("\n")
        if saved:
            body = saved + "\n" + body if mode == "mcp" else body + "\n" + saved
    for key in gateway_keys + mcp_keys:
        if re.search(rf"^{re.escape(key)}:", body, re.M) and re.search(
                rf"""^(?:['"]?{re.escape(key)}['"]?)[ \t]*:""", outside, re.M):
            raise ValueError("原配置已自行管理相同的 YAML 顶层字段，请手动合并，避免覆盖。")
    block = f"{SYNC_BEGIN}\n{body.rstrip()}\n{SYNC_END}\n"
    if block_match:
        return orig_text[:block_match.start()] + block + orig_text[block_match.end():]
    if orig_text and not orig_text.endswith("\n"):
        orig_text += "\n"
    if orig_text.strip():
        return orig_text + "\n" + block
    return block


def _render_codex_toml(
    orig_text: str,
    *,
    mode: str,
    mcp_url: str,
    gateway_port: int,
    model: str,
    server_name: str,
    gateway_host: str = DEFAULT_GATEWAY_HOST,
) -> str:
    patched = orig_text
    if mode in {"gateway", "both"}:
        patched = model_config._patch_codex_toml(
            patched,
            model=model,
            port=gateway_port,
            env_key="RELAYDESK_MODEL_KEY",
            host=gateway_host,
        )
    elif patched.strip():
        try:
            tomllib.loads(patched)
        except tomllib.TOMLDecodeError as exc:
            raise ValueError(f"现有 codex config.toml 格式无效：{exc}") from None

    if mode in {"mcp", "both"}:
        section_header = f"mcp_servers.{server_name}"
        lines = patched.splitlines(keepends=True)
        cleaned = []
        skip = False
        header_re = re.compile(rf"^\s*\[\s*{re.escape(section_header)}\s*\]\s*(?:#.*)?$")
        for ln in lines:
            if re.match(r"^\s*\[", ln):
                skip = bool(header_re.match(ln))
            if not skip:
                cleaned.append(ln)
        mcp_block = (
            f"[{section_header}]\n"
            f'url = {json.dumps(mcp_url)}\n'
            'bearer_token_env_var = "RELAYDESK_ACTOR_TOKEN"\n'
        )
        base = "".join(cleaned).rstrip("\n")
        patched = (base + "\n\n" + mcp_block) if base else mcp_block
    tomllib.loads(patched)
    return patched


def _unique_fields(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("配置存在重复 JSON 键，请先手动核对。")
    return obj


def _render_json_config(
    agent_id: str,
    orig_text: str,
    *,
    mode: str,
    mcp_url: str,
    gateway_port: int,
    model: str,
    server_name: str,
    gateway_host: str = DEFAULT_GATEWAY_HOST,
) -> str:
    if orig_text.strip():
        try:
            data = json.loads(orig_text, object_pairs_hook=_unique_fields)
        except (ValueError, RecursionError):
            raise ValueError(f"{agent_id} 配置 JSON 无效或存在重复键，请先手动核对。") from None
        if not isinstance(data, dict):
            raise ValueError(f"{agent_id} 配置文件顶层必须是 JSON 对象")
    else:
        data = {}

    def check_map(*keys):
        current = data
        for key in keys:
            if key not in current:
                return
            current = current[key]
            if not isinstance(current, dict):
                raise ValueError(f"{agent_id} 现有 {key} 格式不兼容，请手动核对。")

    if mode in {"gateway", "both"}:
        if agent_id == "openclaw":
            check_map("models", "providers")
        elif agent_id == "opencode":
            check_map("provider")

    gateway_url = _format_gateway_base_url(gateway_host, gateway_port)
    if mode in {"mcp", "both"}:
        if agent_id == "openclaw":
            check_map("mcp", "servers")
        else:
            check_map("mcp" if agent_id == "opencode" else "mcpServers")
        if agent_id == "antigravity":
            servers = dict(data.get("mcpServers") or {}) if isinstance(data.get("mcpServers"), dict) else {}
            servers[server_name] = {
                "disabled": False,
                "serverUrl": mcp_url,
                "headers": {"Authorization": "Bearer ${RELAYDESK_ACTOR_TOKEN}"},
            }
            data["mcpServers"] = servers
        elif agent_id in {"claude", "gemini-cli"}:
            servers = dict(data.get("mcpServers") or {}) if isinstance(data.get("mcpServers"), dict) else {}
            servers[server_name] = {
                "type": "http",
                "url": mcp_url,
                "headers": {"Authorization": "Bearer ${RELAYDESK_ACTOR_TOKEN}"},
            }
            data["mcpServers"] = servers
        elif agent_id == "opencode":
            mcp_map = dict(data.get("mcp") or {}) if isinstance(data.get("mcp"), dict) else {}
            mcp_map[server_name] = {
                "type": "remote",
                "url": mcp_url,
                "headers": {"Authorization": "Bearer ${RELAYDESK_ACTOR_TOKEN}"},
                "enabled": True,
            }
            data["mcp"] = mcp_map
        elif agent_id == "openclaw":
            mcp_section = dict(data.get("mcp") or {}) if isinstance(data.get("mcp"), dict) else {}
            servers = dict(mcp_section.get("servers") or {}) if isinstance(mcp_section.get("servers"), dict) else {}
            servers[server_name] = {
                "transport": "streamable-http",
                "url": mcp_url,
                "headers": {"Authorization": "Bearer ${RELAYDESK_ACTOR_TOKEN}"},
            }
            mcp_section["servers"] = servers
            data["mcp"] = mcp_section
        elif agent_id in {
            "cursor", "copilot", "windsurf", "cline", "roo_code",
            "qwen_code", "trae", "kiro", "nanobot", "zeroclaw", "claude-desktop",
        }:
            servers = dict(data.get("mcpServers") or {}) if isinstance(data.get("mcpServers"), dict) else {}
            servers[server_name] = {
                "type": "http",
                "url": mcp_url,
                "headers": {"Authorization": "Bearer ${RELAYDESK_ACTOR_TOKEN}"},
            }
            data["mcpServers"] = servers

    if mode in {"gateway", "both"}:
        if agent_id in {"claude", "gemini-cli"}:
            client_key = "claude" if agent_id == "claude" else "gemini"
            merged = json.loads(
                model_config._patch_json_settings(
                    json.dumps(data, ensure_ascii=False),
                    client=client_key,
                    model=model,
                    port=gateway_port,
                    env_key="RELAYDESK_MODEL_KEY",
                    host=gateway_host,
                )
            )
            data = merged
        elif agent_id == "opencode":
            providers = dict(data.get("provider") or {}) if isinstance(data.get("provider"), dict) else {}
            providers["avalon"] = {
                "name": "Avalon Gateway",
                "options": {"baseURL": f"{gateway_url}/v1", "apiKey": "{env:RELAYDESK_MODEL_KEY}"},
                "models": {model: {"name": model}},
            }
            data["provider"] = providers
        elif agent_id == "openclaw":
            models_section = dict(data.get("models") or {}) if isinstance(data.get("models"), dict) else {}
            providers = dict(models_section.get("providers") or {}) if isinstance(models_section.get("providers"), dict) else {}
            providers["avalon"] = {
                "baseUrl": f"{gateway_url}/v1",
                "api": "openai-completions",
                "apiKey": "${RELAYDESK_MODEL_KEY}",
                "models": [{"id": model, "name": f"Avalon ({model})"}],
            }
            models_section["providers"] = providers
            data["models"] = models_section
        # IDE agents (cursor/windsurf/cline/roo_code/qwen_code/trae/nanobot/zeroclaw) intentionally
        # do NOT write invalid top-level `avalon_gateway` keys into their mcp.json/settings files;
        # they use `gateway_guide` UI instructions instead.

    return json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n"


def _render_yaml_config(
    agent_id: str,
    orig_text: str,
    *,
    mode: str,
    mcp_url: str,
    gateway_port: int,
    model: str,
    server_name: str,
    gateway_host: str = DEFAULT_GATEWAY_HOST,
) -> str:
    gateway_url = _format_gateway_base_url(gateway_host, gateway_port)
    sections: list[str] = []
    if agent_id == "hermes":
        if mode in {"gateway", "both"}:
            sections.append(
                "model_aliases:\n"
                "  relaydesk:\n"
                "    provider: custom\n"
                f"    model: {json.dumps(model)}\n"
                f'    base_url: "{gateway_url}/v1"\n'
                "    key_env: RELAYDESK_MODEL_KEY"
            )
        if mode in {"mcp", "both"}:
            sections.append(
                "mcp_servers:\n"
                f"  {server_name}:\n"
                f'    url: "{mcp_url}"\n'
                "    headers:\n"
                '      Authorization: "Bearer ${RELAYDESK_ACTOR_TOKEN}"'
            )
    elif agent_id == "goose":
        if mode in {"gateway", "both"}:
            sections.append(
                "GOOSE_PROVIDER: openai\n"
                f"OPENAI_HOST: {gateway_url}\n"
                f"GOOSE_MODEL: {model}"
            )
        if mode in {"mcp", "both"}:
            sections.append(
                "extensions:\n"
                f"  {server_name}:\n"
                "    type: streamable_http\n"
                f"    uri: {mcp_url}\n"
                "    enabled: true\n"
                "    headers:\n"
                '      Authorization: "Bearer ${RELAYDESK_ACTOR_TOKEN}"'
            )
    elif agent_id == "aider":
        sections.append(
            f"openai-api-base: {gateway_url}/v1\n"
            f"model: openai/{model}"
        )
    else:
        raise ValueError(f"不支持的 YAML Agent：{agent_id}")
    return _upsert_sync_block(orig_text, "\n".join(sections), agent_id, mode)


def sync_agent(
    agent_id: str,
    *,
    mode: str = "both",
    dry_run: bool = True,
    state=None,
    repo_root=None,
    home=None,
    gateway_host: str | None = None,
    gateway_port: int | None = None,
    mcp_url: str = DEFAULT_MCP_URL,
    model: str | None = None,
    alias: str | None = None,
    actor: str | None = None,
    expected_revision: str | None = None,
) -> dict:
    """Preview or atomically apply MCP / Gateway config sync for a supported local agent."""
    spec = AGENT_MAP.get(agent_id)
    if not spec:
        raise ValueError(f"未知 Agent：{agent_id}")
    if mode not in VALID_MODES:
        raise ValueError(f"mode 必须为 mcp / gateway / both，收到：{mode}")
    if not isinstance(dry_run, bool):
        raise ValueError("dry_run 必须是布尔值")

    root = _repo_root(repo_root)
    state_path = _state_dir(state, root) if state is not None else None
    live_host, live_port, live_alias = _resolve_live_gateway_context(state_path)

    endpoint = _validate_mcp_url(mcp_url)
    eff_host = _normalize_gateway_host(live_host if gateway_host is None else gateway_host)
    port = _validate_port(live_port if gateway_port is None else gateway_port)
    raw_alias = alias if (isinstance(alias, str) and alias.strip()) else (model if (isinstance(model, str) and model.strip()) else live_alias)
    eff_alias = _validate_model(raw_alias)
    home_path = _home_dir(home)

    warnings: list[str] = []
    effective_mode = mode
    if mode == "mcp" and not spec["mcp_supported"]:
        raise ValueError(f"{spec['name']} 不支持原生 MCP 配置同步")
    if mode == "gateway" and not spec["gateway_supported"]:
        raise ValueError(f"{spec['name']} 不支持模型网关配置同步")
    if mode == "both":
        if spec["mcp_supported"] and not spec["gateway_supported"]:
            effective_mode = "mcp"
        elif spec["gateway_supported"] and not spec["mcp_supported"]:
            effective_mode = "gateway"
            warnings.append(f"{spec['name']} 仅支持模型网关配置，已自动切换为 gateway 模式")

    mcp_sync_mode = _mcp_sync_mode(spec)
    gw_sync_mode = _gateway_sync_mode(spec)
    is_guide_only = gw_sync_mode == "gateway_guide"
    guide_note = (
        f"请通过环境变量配置 {spec['name']} 的模型地址与密钥。"
        if agent_id in ENV_ONLY_GATEWAY_AGENTS
        else f"请在 {spec['name']} 设置中手动填写模型地址与密钥。"
    )

    mcp_snip = build_mcp_snippet(agent_id, mcp_url=endpoint, actor=actor) if spec["mcp_supported"] else ""
    gw_snip = build_gateway_snippet(agent_id, gateway_host=eff_host, gateway_port=port, alias=eff_alias) if spec["gateway_supported"] else ""
    gw_guide = build_gateway_guide(agent_id, gateway_host=eff_host, gateway_port=port, alias=eff_alias) if spec["gateway_supported"] else None

    if not spec["sync_supported"]:
        return {
            "available": True,
            "agent_id": agent_id,
            "name": spec["name"],
            "mode": effective_mode,
            "gateway_host": eff_host,
            "gateway_port": port,
            "alias": eff_alias,
            "mcp_sync_mode": mcp_sync_mode,
            "gateway_sync_mode": gw_sync_mode,
            "dry_run": True,
            "applied": False,
            "synced": False,
            "changed": False,
            "has_backup": False,
            "config_path_display": "internal",
            "backup_display": None,
            "diff": "",
            "mcp_sync": {
                "supported": bool(spec["mcp_supported"]),
                "applied": False,
                "changed": False,
                "config_path_display": "internal",
            },
            "mcp_snippet": mcp_snip,
            "gateway_snippet": gw_snip,
            "gateway_guide": gw_guide,
            "warnings": [f"{spec['name']} 为桥接/云端适配器，无需修改本机配置文件"],
        }

    target = _check_client_target(home_path, _resolve_config_path(spec, home=home_path))
    backup = model_config._backup_path(target)
    created_marker = model_config._created_marker_path(target)

    display_path = mask_path(target, home=home_path, repo_root=root)

    # A gateway guide (UI or environment) must never create or rewrite an MCP file.
    if is_guide_only and effective_mode == "gateway":
        warnings.append(guide_note + "仅查看网关指引，不写入 MCP 配置。")
        has_bk = (backup.is_file() and not backup.is_symlink()) or (created_marker.is_file() and not created_marker.is_symlink())
        return {
            "available": True,
            "agent_id": agent_id,
            "name": spec["name"],
            "mode": effective_mode,
            "gateway_host": eff_host,
            "gateway_port": port,
            "alias": eff_alias,
            "mcp_sync_mode": mcp_sync_mode,
            "gateway_sync_mode": gw_sync_mode,
            "dry_run": dry_run,
            "applied": False,
            "synced": False,
            "changed": False,
            "has_backup": has_bk,
            "config_path_display": display_path,
            "backup_display": mask_path(backup, home=home_path, repo_root=root) if backup.is_file() else None,
            "diff": "",
            "mcp_sync": {
                "supported": bool(spec["mcp_supported"]),
                "applied": False,
                "changed": False,
                "config_path_display": display_path,
            },
            "mcp_snippet": mcp_snip,
            "gateway_snippet": gw_snip,
            "gateway_guide": gw_guide,
            "warnings": warnings,
        }

    existed = target.exists()
    if existed:
        if not target.is_file():
            raise ValueError(f"配置路径不是常规文件：{display_path}")
        orig_bytes = target.read_bytes()
        orig_mode = stat.S_IMODE(target.stat().st_mode) if os.name != "nt" else 0o600
        orig_text = orig_bytes.decode("utf-8")
    else:
        orig_bytes = b""
        orig_mode = 0o600
        orig_text = ""

    file_mode = "mcp" if (is_guide_only and effective_mode == "both") else effective_mode

    server_name = f"avalon-{actor or agent_id}"
    fmt = spec["format"]
    def render(text):
        options = dict(mode=file_mode, mcp_url=endpoint, gateway_host=eff_host,
                       gateway_port=port, model=eff_alias, server_name=server_name)
        if fmt == "toml":
            return _render_codex_toml(text, **options)
        if fmt == "json":
            return _render_json_config(agent_id, text, **options)
        if fmt == "yaml":
            return _render_yaml_config(agent_id, text, **options)
        raise ValueError(f"不支持的配置格式：{fmt}")

    # An ordinary diff exposes unrelated servers, paths and credentials when
    # clients serialize their entire JSON configuration on a single line.
    section = render("")
    fields = json.dumps([str(target), existed, agent_id, effective_mode, file_mode, section,
                         gw_guide if effective_mode == "both" else None], ensure_ascii=True).encode()
    revision = hmac.new(_PREVIEW_KEY, fields + b"\0" + orig_bytes, digestmod="sha256").hexdigest()
    if expected_revision is not None and (
        not isinstance(expected_revision, str) or not re.fullmatch("[0-9a-f]{64}", expected_revision)
        or not hmac.compare_digest(revision, expected_revision)
    ):
        raise Fault(409, "客户端配置或接入选项已变化，请重新预览后再同步。")
    patched_text = render(orig_text)
    changed = patched_text != orig_text
    diff_text = section if changed else ""

    applied = False
    backup_display = None
    if not dry_run and changed:
        _check_client_target(home_path, target)
        if target.is_symlink() or target.exists() != existed or (existed and target.read_bytes() != orig_bytes):
            raise Fault(409, "写入前配置发生变化，请重新预览。")
        if existed and not backup.exists() and not created_marker.exists():
            model_config._atomic_write(backup, orig_bytes, mode=orig_mode)
        model_config._atomic_write(target, patched_text.encode("utf-8"), mode=orig_mode)
        if not existed and not backup.exists() and not created_marker.exists():
            model_config._atomic_write(created_marker, b"avalon-created\n", mode=0o600)
        applied = True
    if is_guide_only and effective_mode == "both":
        if applied:
            sync_notice = f"已将 MCP 同步至 {display_path}。"
        elif changed:
            sync_notice = "仅预览 MCP 配置，确认后才会写入文件。"
        else:
            sync_notice = "MCP 配置已一致，无需写入。"
        warnings.append(sync_notice + guide_note)
    if backup.exists():
        backup_display = mask_path(backup, home=home_path, repo_root=root)
    has_bk = (backup.is_file() and not backup.is_symlink()) or (created_marker.is_file() and not created_marker.is_symlink())

    return {
        "available": True,
        "agent_id": agent_id,
        "name": spec["name"],
        "mode": effective_mode,
        "gateway_host": eff_host,
        "gateway_port": port,
        "alias": eff_alias,
        "mcp_sync_mode": mcp_sync_mode,
        "gateway_sync_mode": gw_sync_mode,
        "dry_run": dry_run,
        "applied": applied,
        "synced": applied,
        "changed": changed,
        "has_backup": has_bk,
        "config_path_display": display_path,
        "backup_display": backup_display,
        "diff": diff_text,
        "config_revision": revision,
        "mcp_sync": {
            "supported": bool(spec["mcp_supported"]),
            "applied": bool(applied and file_mode in {"mcp", "both"}),
            "changed": bool(changed and file_mode in {"mcp", "both"}),
            "config_path_display": display_path,
        },
        "mcp_snippet": mcp_snip,
        "gateway_snippet": gw_snip,
        "gateway_guide": gw_guide,
        "warnings": warnings,
    }


def restore_agent(agent_id: str, *, home=None, repo_root=None) -> dict:
    """Roll back an agent config file using its .avalon-backup or .avalon-created marker."""
    spec = AGENT_MAP.get(agent_id)
    if not spec or not spec.get("sync_supported"):
        raise ValueError(f"不支持回滚该 Agent：{agent_id}")
    root = _repo_root(repo_root)
    home_path = _home_dir(home)
    target = _check_client_target(home_path, _resolve_config_path(spec, home=home_path))
    result = model_config.restore_agent_config(target)
    display_path = mask_path(target, home=home_path, repo_root=root)
    status = result["status"]
    return {
        "ok": True,
        "agent_id": agent_id,
        "name": spec["name"],
        "restored": True,
        "status": status,
        "config_path_display": display_path,
        "restored_path_display": display_path,
        "backup_removed": True,
        "message": (
            f"已恢复 {display_path} 的原始备份"
            if status == "restored"
            else f"已移除 Avalon 新建的 {display_path}"
        ),
    }


def handle(server, actor, method, path, data, query="") -> dict:
    """HTTP router for `/api/agents`, `/api/agents/sync`, and `/api/agents/restore`."""
    if getattr(server, "worker_only", False) or actor != server.store.owner_id:
        raise Fault(403, "Agent 生态适配仅限本机机主管理")
    # This adapter supplies an Avalon actor credential. Only the relay's own MCP
    # endpoint can receive that configuration, including via legacy HTTP calls.
    if path in ("/api/agents", "/api/agents/sync"):
        from .connection_ports import _mcp

        supplied = parse_qs(query or "", keep_blank_values=True).get("mcp_url")
        expected = _mcp(server, False)["url"]
        if ((supplied is not None and supplied != [expected])
                or (isinstance(data, dict) and "mcp_url" in data and data["mcp_url"] != expected)):
            raise Fault(400, "仅允许使用当前 Avalon 协作 MCP 地址。外部服务请在「资源库 → MCP 接入」单独登记。")
    state = getattr(server, "state", None)
    if method == "GET" and path == "/api/agents":
        params = parse_qs(query or "", keep_blank_values=False)
        raw_host = (params.get("gateway_host") or params.get("host") or [None])[0]
        raw_port = (params.get("gateway_port") or params.get("port") or [None])[0]
        gw_port = None
        if raw_port is not None:
            try:
                gw_port = _validate_port(int(str(raw_port).strip()))
            except ValueError as exc:
                raise Fault(400, str(exc)) from None
        raw_alias = (params.get("alias") or params.get("model") or [None])[0]
        raw_mcp = (params.get("mcp_url") or [expected])[0]
        kwargs: dict = {"state": state}
        if raw_host is not None:
            kwargs["gateway_host"] = raw_host.strip()
        if gw_port is not None:
            kwargs["gateway_port"] = gw_port
        if raw_alias is not None:
            kwargs["alias"] = raw_alias.strip()
        if raw_mcp is not None:
            kwargs["mcp_url"] = raw_mcp.strip()
        try:
            return list_agents(**kwargs)
        except ValueError as exc:
            raise Fault(400, str(exc)) from None

    if method == "POST" and path == "/api/agents/sync":
        if not isinstance(data, dict):
            raise Fault(400, "请求须为 JSON 对象")
        agent_id = data.get("agent_id") or data.get("id")
        if not isinstance(agent_id, str) or not agent_id.strip():
            raise Fault(400, "缺少 agent_id")
        mode = data.get("mode", "both")
        dry_run = data.get("dry_run", True)
        gateway_host = data.get("gateway_host") or data.get("host")
        gateway_port = data.get("gateway_port")
        mcp_url = data.get("mcp_url", expected)
        if dry_run is False and not data.get("expected_revision"):
            raise Fault(409, "写入前请重新预览本次配置。")
        alias = data.get("alias")
        model = data.get("model")
        try:
            return sync_agent(
                agent_id.strip(),
                mode=mode,
                dry_run=dry_run,
                state=state,
                gateway_host=gateway_host,
                gateway_port=gateway_port,
                mcp_url=mcp_url,
                model=model,
                alias=alias,
                expected_revision=data.get("expected_revision"),
            )
        except (ValueError, OSError) as exc:
            raise Fault(400, str(exc)) from None

    if method == "POST" and path == "/api/agents/restore":
        if not isinstance(data, dict):
            raise Fault(400, "请求须为 JSON 对象")
        agent_id = data.get("agent_id") or data.get("id")
        if not isinstance(agent_id, str) or not agent_id.strip():
            raise Fault(400, "缺少 agent_id")
        try:
            return restore_agent(agent_id.strip())
        except FileNotFoundError:
            raise Fault(404, "未找到该 Agent 的可恢复备份") from None
        except (ValueError, OSError) as exc:
            raise Fault(400, str(exc)) from None

    raise Fault(404, "找不到 Agent 生态接口")


def cli_adapter_status(state=None, repo_root=None, *, as_json: bool = False) -> str:
    """Format a privacy-safe status summary for `python3 -m desk.agent_adapters status`."""
    report = list_agents(state=state, repo_root=repo_root)
    if as_json:
        return json.dumps(report, ensure_ascii=False, indent=2)
    lines = [
        f"Avalon Agent Ecosystem ({report['summary']['installed']}/{report['summary']['total']} ready, "
        f"{report['summary']['local_binaries']} local CLIs):",
    ]
    for item in report["agents"]:
        badge = "INSTALLED" if item["installed"] else "missing  "
        ver = item["version"] or "-"
        caps = []
        if item["mcp_supported"]:
            caps.append("MCP*" if item["mcp_configured"] else "MCP")
        if item["gateway_supported"]:
            caps.append("GW*" if item["gateway_configured"] else "GW")
        if item["roundtable_supported"]:
            caps.append("RT")
        lines.append(
            f"  [{badge}] {item['id']:<14} ({item['category']:<8}) "
            f"ver={ver:<32} caps={','.join(caps):<12} cfg={item['config_path_display']}"
        )
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Avalon unified personal & coding agent adapter hub")
    sub = parser.add_subparsers(dest="command", required=True)

    st = sub.add_parser("status", help="Inspect local and bridge agent adapter status")
    st.add_argument("--state", type=Path, default=Path(".relay"))
    st.add_argument("--json", action="store_true", dest="as_json")

    sy = sub.add_parser("sync", help="Preview or apply atomic config sync for a local agent")
    sy.add_argument("agent_id", choices=sorted(AGENT_MAP))
    sy.add_argument("--mode", choices=["mcp", "gateway", "both"], default="both")
    sy.add_argument("--apply", action="store_true", help="Write changes atomically with .avalon-backup")
    sy.add_argument("--state", type=Path, default=Path(".relay"))
    sy.add_argument("--gateway-port", type=int, default=DEFAULT_GATEWAY_PORT)
    sy.add_argument("--mcp-url", default=DEFAULT_MCP_URL)
    sy.add_argument("--model", default=DEFAULT_MODEL)

    args = parser.parse_args(argv)
    if args.command == "status":
        print(cli_adapter_status(state=args.state, as_json=args.as_json))
        return 0
    result = sync_agent(
        args.agent_id,
        mode=args.mode,
        dry_run=not args.apply,
        state=args.state,
        gateway_port=args.gateway_port,
        mcp_url=args.mcp_url,
        model=args.model,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
