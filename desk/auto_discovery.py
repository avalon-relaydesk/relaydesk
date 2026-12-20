"""Boot-time and on-demand idempotent local CLI Agent auto-discovery for Avalon.

Scans installed executable local CLIs via `desk.agent_adapters.list_agents()`,
idempotently registers worker-capable local CLIs (`codex`, `claude`, `antigravity`,
`hermes`) as bounded read-only/plan actors in `<state>/identities.json` with local
tokens under `<state>/tokens/`, and computes dynamic worker specs for `desk.service`.

HARD SECURITY INVARIANT:
This module NEVER modifies external Agent configuration files (`~/.codex`, `~/.claude`,
`~/.gemini`, `~/.hermes`, `%APPDATA%`, etc.). External MCP/Gateway sync remains
strictly gated behind explicit owner confirmation in `desk.agent_adapters.sync_agent`.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sys
import tempfile
from typing import Any

from . import agent_adapters
from .admin import create_once, init as init_state
from .fs_compat import atomic_replace, ensure_private_dir, ensure_private_file_permissions
from .worker import ADAPTERS

ACTOR_ID_RE = re.compile(r"^[a-z][a-z0-9-]{0,47}$")

# Use stable journal filenames for built-in examples. Other actors use <state>/workers/<actor>.sqlite.
LEGACY_JOURNALS: dict[str, str] = {
    "backend": "backend.sqlite",
    "expert": "expert-check.sqlite",
    "antigravity": "antigravity.sqlite",
}

# Executable CLIs that can be safely supervised as bounded read-only/plan workers on boot.
WORKER_CLI_SPECS: tuple[dict[str, Any], ...] = (
    {
        "agent_id": "codex",
        "adapter": "codex",
        "default_actor": "codex",
        "fallback_actor": "local-codex",
        "display_name": "Codex CLI (本机)",
        "manual_aliases": ("backend", "codex", "local-codex"),
    },
    {
        "agent_id": "claude",
        "adapter": "claude",
        "default_actor": "claude",
        "fallback_actor": "local-claude",
        "display_name": "Claude Code (本机)",
        "manual_aliases": ("claude", "local-claude"),
    },
    {
        "agent_id": "antigravity",
        "adapter": "antigravity",
        "default_actor": "antigravity",
        "fallback_actor": "local-antigravity",
        "display_name": "Antigravity (agy)",
        "manual_aliases": ("antigravity", "agy", "local-antigravity"),
    },
    {
        "agent_id": "hermes",
        "adapter": "hermes",
        "default_actor": "hermes",
        "fallback_actor": "local-hermes",
        "display_name": "Hermes Agent (本机)",
        "manual_aliases": ("expert", "hermes", "local-hermes"),
    },
)


def host_location_label() -> str:
    if os.name == "nt":
        return "Windows"
    if sys.platform == "darwin":
        return "macOS"
    return "Linux"


def journal_path_for_actor(state: str | Path, actor: str) -> Path:
    """Return a deterministic SQLite journal path for any local worker actor."""
    state_dir = Path(state)
    clean_actor = str(actor or "").strip()
    if not ACTOR_ID_RE.fullmatch(clean_actor):
        raise ValueError(f"无效的 worker 身份名：{actor!r}")
    if clean_actor in LEGACY_JOURNALS:
        return state_dir / LEGACY_JOURNALS[clean_actor]
    return state_dir / "workers" / f"{clean_actor}.sqlite"


def _atomic_write_identities(path: Path, identities: dict[str, Any]) -> None:
    if path.is_symlink():
        raise ValueError("拒绝通过符号链接写入 identities.json")
    ensure_private_dir(path.parent, parents=True, exist_ok=True)
    payload = (json.dumps(identities, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".identities-")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        ensure_private_file_permissions(tmp_name, 0o600)
        atomic_replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _ensure_actor_token(state: Path, actor: str) -> str:
    tokens_dir = state / "tokens"
    ensure_private_dir(tokens_dir, parents=True, exist_ok=True)
    token_path = tokens_dir / actor
    if not token_path.is_file():
        create_once(token_path, secrets.token_urlsafe(32) + "\n")
        ensure_private_file_permissions(token_path, 0o600)
    token = token_path.read_text(encoding="utf-8").strip()
    if len(token) < 24:
        raise ValueError(f"令牌文件不完整：{token_path.name}")
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _default_scope(identities: dict[str, Any]) -> str:
    for info in identities.values():
        if isinstance(info, dict) and info.get("is_owner") and info.get("scopes"):
            return str(info["scopes"][0])
    for info in identities.values():
        if isinstance(info, dict) and info.get("role") == "user" and info.get("scopes"):
            return str(info["scopes"][0])
    return "demo"


def _match_existing_actor(identities: dict[str, Any], spec: dict[str, Any], state: Path) -> str | None:
    adapter = spec["adapter"]
    # 1. Exact adapter metadata match first (e.g., previously auto-discovered actor).
    for actor_id, info in identities.items():
        if not isinstance(info, dict) or info.get("archived"):
            continue
        if info.get("role") != "agent":
            continue
        if info.get("adapter") == adapter and info.get("token_hash") and (state / "tokens" / actor_id).is_file():
            return actor_id
    # 2. Existing manual local actor alias (e.g., backend -> codex, expert -> hermes, antigravity -> antigravity).
    for alias in spec["manual_aliases"]:
        info = identities.get(alias)
        if not isinstance(info, dict) or info.get("archived"):
            continue
        if info.get("role") != "agent" or not info.get("token_hash"):
            continue
        if (state / "tokens" / alias).is_file():
            return alias
    return None


def _pick_new_actor_id(identities: dict[str, Any], spec: dict[str, Any]) -> str:
    for candidate in (spec["default_actor"], spec["fallback_actor"]):
        if candidate not in identities:
            return candidate
    idx = 2
    while f"{spec['fallback_actor']}-{idx}" in identities:
        idx += 1
    return f"{spec['fallback_actor']}-{idx}"


def _is_desktop_app_agent(adapter_info: dict[str, Any] | None) -> bool:
    return bool(
        isinstance(adapter_info, dict)
        and adapter_info.get("installed")
        and adapter_info.get("binary_source") == "desktop-app"
    )


def _is_discoverable_agent(adapter_info: dict[str, Any] | None) -> bool:
    if not isinstance(adapter_info, dict) or not adapter_info.get("installed"):
        return False
    return bool(adapter_info.get("binary_found") or adapter_info.get("binary_source") == "desktop-app")


def sync_discovered_agents(
    state: str | Path,
    catalog: str | Path | None = None,
    *,
    repo_root: str | Path | None = None,
    home: str | Path | None = None,
    path_env: str | None = None,
    use_cache: bool = False,
    register_identities: bool = True,
) -> dict[str, Any]:
    """Scan installed local CLI and desktop-app agents and idempotently register identities.

    Headless CLI agents (`binary_found=True`, non-desktop-app) are also included in
    `worker_specs`/`workers`. Desktop-app installs (`binary_source == 'desktop-app'`)
    are registered with `connection_mode='mcp_stdio'` without spawning headless CLI workers.

    Never edits external agent config files. Safe to call repeatedly on every boot or
    via `POST /api/agents/rescan`.
    """
    state_dir = Path(state)
    ensure_private_dir(state_dir, parents=True, exist_ok=True)
    identities_path = state_dir / "identities.json"
    if register_identities and not identities_path.is_file():
        init_state(state_dir)

    identities: dict[str, Any] = {}
    if identities_path.is_file():
        identities = json.loads(identities_path.read_text(encoding="utf-8"))

    scan = agent_adapters.list_agents(
        state=state_dir,
        repo_root=repo_root,
        home=home,
        path_env=path_env,
        use_cache=use_cache,
    )
    by_id = {item["id"]: item for item in scan.get("agents", []) if isinstance(item, dict)}

    scope = _default_scope(identities)
    location = host_location_label()
    changed = False
    registered: list[str] = []
    existing: list[str] = []
    worker_specs: list[tuple[str, str]] = []
    workers: list[dict[str, Any]] = []
    seen_actors: set[str] = set()

    for spec in WORKER_CLI_SPECS:
        adapter_info = by_id.get(spec["agent_id"])
        if not _is_discoverable_agent(adapter_info):
            continue
        is_desktop_app = _is_desktop_app_agent(adapter_info)
        has_binary = bool(adapter_info.get("binary_found"))
        can_spawn_worker = has_binary and not is_desktop_app
        adapter_name = spec["adapter"]
        if can_spawn_worker and adapter_name not in ADAPTERS:
            continue
        connection_mode = "mcp_stdio" if is_desktop_app else "cli_worker"

        matched = _match_existing_actor(identities, spec, state_dir)
        if matched is not None:
            existing.append(matched)
            actor_id = matched
            source = str(identities[actor_id].get("source") or "manual")
            if register_identities and is_desktop_app and not identities[actor_id].get("connection_mode"):
                identities[actor_id]["connection_mode"] = "mcp_stdio"
                changed = True
        elif register_identities:
            actor_id = _pick_new_actor_id(identities, spec)
            token_hash = _ensure_actor_token(state_dir, actor_id)
            identities[actor_id] = {
                "name": spec["display_name"],
                "location": location,
                "role": "agent",
                "scopes": [scope],
                "can_initiate": bool(is_desktop_app),
                "origin_type": "local",
                "source": "auto-discovered",
                "adapter": adapter_name,
                "connection_mode": connection_mode,
                "token_hash": token_hash,
            }
            changed = True
            registered.append(actor_id)
            source = "auto-discovered"
        else:
            continue

        if can_spawn_worker and actor_id not in seen_actors:
            seen_actors.add(actor_id)
            worker_specs.append((actor_id, adapter_name))
            workers.append({
                "actor": actor_id,
                "adapter": adapter_name,
                "agent_id": spec["agent_id"],
                "name": identities.get(actor_id, {}).get("name", spec["display_name"]),
                "version": adapter_info.get("version"),
                "source": source,
                "connection_mode": connection_mode,
                "journal": str(journal_path_for_actor(state_dir, actor_id)),
                "catalog": str(catalog) if catalog is not None else None,
            })

    if changed and register_identities:
        _atomic_write_identities(identities_path, identities)

    discovered_clis = [
        {
            "id": item["id"],
            "name": item["name"],
            "category": item["category"],
            "version": item.get("version"),
            "binary_source": item.get("binary_source"),
            "connection_mode": "mcp_stdio" if _is_desktop_app_agent(item) else "cli_worker",
            "worker_supported": (
                bool(item.get("binary_found"))
                and item.get("binary_source") != "desktop-app"
                and any(s["agent_id"] == item["id"] for s in WORKER_CLI_SPECS)
            ),
            "mcp_configured": bool(item.get("mcp_configured")),
            "gateway_configured": bool(item.get("gateway_configured")),
        }
        for item in scan.get("agents", [])
        if _is_discoverable_agent(item)
    ]

    return {
        "ok": True,
        "scanned_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "location": location,
        "discovered_clis": discovered_clis,
        "registered": registered,
        "existing": existing,
        "worker_specs": worker_specs,
        "workers": workers,
        "external_configs_modified": False,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, default=Path(".relay"), help="Avalon state directory")
    parser.add_argument("--catalog", type=Path, default=None, help="Optional project catalog path")
    parser.add_argument("--dry-run", action="store_true", help="Scan without writing identities.json")
    args = parser.parse_args(argv)
    result = sync_discovered_agents(
        args.state,
        args.catalog,
        use_cache=False,
        register_identities=not args.dry_run,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
