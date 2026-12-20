#!/usr/bin/env python3
"""Ultra-thin zero-dependency Antigravity lifecycle hook for Avalon desktop bridge.

Security & latency guarantees:
- 100% Python stdlib, zero third-party imports.
- Hard HTTP timeout <= 0.35s (fail-open: any error outputs `{}` and exits 0).
- Zero hardcoded tokens or secrets; dynamically reads the local actor token from
  `AVALON_TOKEN_FILE`, `AVALON_STATE_DIR`, `~/Library/Application Support/Avalon/.relay`,
  `%LOCALAPPDATA%\\Avalon\\.relay`, or `~/.relay`.
- `SessionStart` / `Stop`: registers `(conversationId, cwd, workspacePaths)` to local Relay
  and emits `{}`.
- `PreInvocation`: fetches up to 3 unread `status=ready` desktop envelopes, deduplicates
  already-reminded envelopes per conversation locally, and emits a non-blocking
  `injectSteps` reminder with `metadata.user_markdown`.
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
from urllib import error as url_error
from urllib import parse as url_parse
from urllib import request as url_request


DEFAULT_RELAY_URL = "http://127.0.0.1:8765"
DEFAULT_ACTOR = "antigravity"
MAX_HTTP_TIMEOUT_SECONDS = 0.35
DEFAULT_DEDUP_TTL_SECONDS = 3600.0
MAX_REMIND_ITEMS = 3
MAX_STATE_CONVERSATIONS = 128
MAX_STATE_ENTRIES_PER_CONV = 64
MAX_HTTP_RESPONSE_BYTES = 128 * 1024

_SECRET_REDACT_RE = re.compile(
    r"(?i)(?:Bearer\s+[A-Za-z0-9_.-]{8,}|sk-[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9]{20,}"
    r"|tskey-(?:auth|api|client)-[A-Za-z0-9_-]{12,}"
    r"|-----BEGIN [A-Z ]*(?:PRIVATE KEY|CERTIFICATE)-----[\s\S]*)"
)


class _NoRedirect(url_request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise url_error.HTTPError(args[0].full_url, 302, "Redirect blocked", {}, None)


def _effective_timeout() -> float:
    raw = (os.environ.get("AVALON_HOOK_TIMEOUT") or "").strip()
    if raw:
        try:
            val = float(raw)
            if 0.05 <= val <= MAX_HTTP_TIMEOUT_SECONDS:
                return val
            if val > MAX_HTTP_TIMEOUT_SECONDS:
                return MAX_HTTP_TIMEOUT_SECONDS
            return 0.05
        except ValueError:
            pass
    return MAX_HTTP_TIMEOUT_SECONDS


def _is_loopback_host(host: str) -> bool:
    if not host:
        return False
    low = host.strip().lower()
    if low == "localhost":
        return True
    try:
        return ipaddress.ip_address(low).is_loopback
    except ValueError:
        return False


def _resolve_relay_url() -> str | None:
    raw = (os.environ.get("AVALON_RELAY_URL") or DEFAULT_RELAY_URL).strip().rstrip("/")
    if not raw:
        return None
    parts = url_parse.urlsplit(raw)
    if not parts.hostname or parts.username or parts.password or parts.query or parts.fragment:
        return None
    if parts.scheme == "http" and not _is_loopback_host(parts.hostname):
        return None
    if parts.scheme not in ("http", "https"):
        return None
    return raw


def _candidate_token_paths(actor: str) -> list[Path]:
    explicit_file = (os.environ.get("AVALON_TOKEN_FILE") or "").strip()
    if explicit_file:
        return [Path(explicit_file)]

    state_env = (os.environ.get("AVALON_STATE_DIR") or "").strip()
    if state_env:
        return [Path(state_env) / "tokens" / actor]

    paths: list[Path] = []
    local_app_data = (os.environ.get("LOCALAPPDATA") or "").strip()
    if local_app_data:
        paths.append(Path(local_app_data) / "Avalon" / ".relay" / "tokens" / actor)

    home = Path.home()
    mac_managed = home / "Library" / "Application Support" / "Avalon" / ".relay" / "tokens" / actor
    if sys.platform == "darwin":
        paths.append(mac_managed)
    paths.append(home / ".relay" / "tokens" / actor)
    if sys.platform != "darwin":
        paths.append(mac_managed)
    paths.append(home / "AppData" / "Local" / "Avalon" / ".relay" / "tokens" / actor)
    return paths


def _load_actor_token() -> str | None:
    actor = (os.environ.get("AVALON_ACTOR") or DEFAULT_ACTOR).strip() or DEFAULT_ACTOR
    if not re.fullmatch(r"[a-z][a-z0-9._-]{0,63}", actor):
        return None
    seen: set[str] = set()
    for path in _candidate_token_paths(actor):
        key = str(path)
        if key in seen:
            continue
        seen.add(key)
        try:
            if not path.is_file():
                continue
            token = path.read_text(encoding="utf-8").strip()
            if token and len(token) <= 512:
                return token
        except OSError:
            continue
    return None


def _http_json(
    relay_url: str,
    token: str,
    method: str,
    route: str,
    body: dict | None = None,
    *,
    timeout: float,
) -> dict | None:
    eff_timeout = min(MAX_HTTP_TIMEOUT_SECONDS, max(0.05, float(timeout)))
    payload = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    }
    if payload is not None:
        headers["Content-Type"] = "application/json"
    req = url_request.Request(
        relay_url + route,
        data=payload,
        headers=headers,
        method=method,
    )
    opener = url_request.build_opener(url_request.ProxyHandler({}), _NoRedirect())
    try:
        with opener.open(req, timeout=eff_timeout) as resp:
            raw = resp.read(MAX_HTTP_RESPONSE_BYTES + 1)
            if len(raw) > MAX_HTTP_RESPONSE_BYTES:
                return None
            if not raw:
                return {}
            parsed = json.loads(raw.decode("utf-8"))
            return parsed if isinstance(parsed, dict) else None
    except (url_error.URLError, TimeoutError, OSError, ValueError):
        return None


def _sanitize_text(value: object, *, limit: int = 220) -> str:
    text = str(value or "").replace("\r", " ").replace("\n", " ").strip()
    text = _SECRET_REDACT_RE.sub("[REDACTED]", text)
    if len(text) > limit:
        return text[: limit - 1] + "…"
    return text


def _extract_session_context(payload: dict) -> dict:
    conv_id = str(payload.get("conversationId") or "").strip()
    cwd = str(payload.get("cwd") or "").strip()
    ws_raw = payload.get("workspacePaths")
    workspace_paths = [str(p).strip() for p in ws_raw if isinstance(p, str) and str(p).strip()] if isinstance(ws_raw, list) else []
    project_path = cwd or (workspace_paths[0] if workspace_paths else "")
    project_alias = ""
    if project_path:
        try:
            project_alias = Path(project_path).name.strip()[:80]
        except Exception:
            project_alias = ""
    if conv_id:
        session_key = f"antigravity:{conv_id[:120]}"
    elif project_path:
        digest = hashlib.sha256(project_path.encode("utf-8")).hexdigest()[:16]
        session_key = f"antigravity:cwd:{digest}"
    else:
        session_key = "antigravity:default"
    return {
        "session_key": session_key,
        "client_type": "antigravity",
        "conversation_id": conv_id[:160],
        "project_path": project_path[:512],
        "project_alias": project_alias,
        "title": project_alias or "Antigravity Session",
    }


def _dedup_state_path() -> Path:
    explicit = (os.environ.get("AVALON_HOOK_STATE_FILE") or "").strip()
    if explicit:
        return Path(explicit)
    plugin_data = (os.environ.get("PLUGIN_DATA") or "").strip()
    if plugin_data:
        return Path(plugin_data) / "reminded-envelopes.json"
    return Path(tempfile.gettempdir()) / "avalon-antigravity-hook" / "reminded-envelopes.json"


def _dedup_ttl_seconds() -> float:
    raw = (os.environ.get("AVALON_HOOK_DEDUP_TTL") or "").strip()
    if raw:
        try:
            return max(0.0, float(raw))
        except ValueError:
            pass
    return DEFAULT_DEDUP_TTL_SECONDS


def _load_dedup_state(path: Path) -> dict:
    try:
        if not path.is_file():
            return {"conversations": {}}
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
        if isinstance(data, dict) and isinstance(data.get("conversations"), dict):
            return data
    except (OSError, ValueError):
        pass
    return {"conversations": {}}


def _save_dedup_state(path: Path, state: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        # Bound memory & disk footprint.
        convs = state.get("conversations")
        if isinstance(convs, dict) and len(convs) > MAX_STATE_CONVERSATIONS:
            items = sorted(
                convs.items(),
                key=lambda kv: max(
                    (float(v.get("reminded_at", 0.0)) for v in kv[1].values() if isinstance(v, dict)),
                    default=0.0,
                ) if isinstance(kv[1], dict) else 0.0,
                reverse=True,
            )[:MAX_STATE_CONVERSATIONS]
            state = {"conversations": dict(items)}
        fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".avalon-hook-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(state, fh, ensure_ascii=False)
            os.replace(tmp_name, path)
        except OSError:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
    except OSError:
        pass


def _handle_session_register(payload: dict, relay_url: str, token: str, timeout: float) -> dict:
    ctx = _extract_session_context(payload)
    _http_json(
        relay_url,
        token,
        "POST",
        "/api/desktop/sessions/register",
        ctx,
        timeout=timeout,
    )
    return {}


def _normalize_envelope(item: dict) -> dict | None:
    if not isinstance(item, dict):
        return None
    env_id = str(item.get("envelope_id") or item.get("id") or "").strip()
    if not env_id:
        return None
    status = str(item.get("status") or "ready").strip().lower()
    if status != "ready":
        return None
    return {
        "envelope_id": env_id,
        "from_actor": _sanitize_text(item.get("from_actor") or "unknown", limit=64),
        "project_alias": _sanitize_text(item.get("project_alias") or "", limit=80),
        "summary": _sanitize_text(item.get("summary_160ch") or item.get("summary") or "收到新的 Avalon 交接单", limit=180),
        "pull_command": _sanitize_text(item.get("pull_command") or f"调用 avalon_inbox 查看并处理交接单 {env_id}", limit=220),
        "mirror_path": _sanitize_text(item.get("mirror_path") or "", limit=260),
        "vault_path": _sanitize_text(item.get("local_path") or item.get("vault_path") or "", limit=260),
        "updated_at": str(item.get("updated_at") or item.get("created_at") or "").strip()[:64],
    }


def _handle_pre_invocation(payload: dict, relay_url: str, token: str, timeout: float) -> dict:
    resp = _http_json(
        relay_url,
        token,
        "GET",
        f"/api/desktop/envelopes?status=ready&limit={MAX_REMIND_ITEMS}",
        None,
        timeout=timeout,
    )
    if not isinstance(resp, dict):
        return {}
    raw_items = resp.get("envelopes")
    if not isinstance(raw_items, list):
        raw_items = resp.get("items")
    if not isinstance(raw_items, list) or not raw_items:
        return {}

    envelopes = []
    for item in raw_items[:MAX_REMIND_ITEMS]:
        norm = _normalize_envelope(item)
        if norm is not None:
            envelopes.append(norm)
    if not envelopes:
        return {}

    conv_key = str(payload.get("conversationId") or "").strip() or "_global"
    state_path = _dedup_state_path()
    ttl = _dedup_ttl_seconds()
    now = time.time()
    state = _load_dedup_state(state_path)
    convs = state.setdefault("conversations", {})
    conv_bucket = convs.get(conv_key)
    if not isinstance(conv_bucket, dict):
        conv_bucket = {}
        convs[conv_key] = conv_bucket

    fresh: list[dict] = []
    for env in envelopes:
        prev = conv_bucket.get(env["envelope_id"])
        if isinstance(prev, dict):
            prev_ts = float(prev.get("reminded_at") or 0.0)
            prev_upd = str(prev.get("updated_at") or "")
            if prev_upd == env["updated_at"] and (now - prev_ts) < ttl:
                continue
        fresh.append(env)

    if not fresh:
        return {}

    for env in fresh:
        conv_bucket[env["envelope_id"]] = {
            "updated_at": env["updated_at"],
            "reminded_at": now,
        }
    if len(conv_bucket) > MAX_STATE_ENTRIES_PER_CONV:
        trimmed = sorted(
            conv_bucket.items(),
            key=lambda kv: float(kv[1].get("reminded_at", 0.0)) if isinstance(kv[1], dict) else 0.0,
            reverse=True,
        )[:MAX_STATE_ENTRIES_PER_CONV]
        convs[conv_key] = dict(trimmed)
    _save_dedup_state(state_path, state)

    md_lines = [f"**Avalon 信箱有 {len(fresh)} 条未读交接单**（可从侧栏「Avalon 信箱」打开，或复制下方短令提取）："]
    sys_parts = []
    for env in fresh:
        proj_tag = f" · `{env['project_alias']}`" if env["project_alias"] else ""
        md_lines.append(f"- **来自 `{env['from_actor']}`{proj_tag}**：{env['summary']}")
        md_lines.append(f"  - 提取短令：`{env['pull_command']}`")
        path_hint = env["mirror_path"] or env["vault_path"]
        if path_hint:
            md_lines.append(f"  - 文档路径：`{path_hint}`")
        sys_parts.append(f"[{env['envelope_id']}] 来自 {env['from_actor']}：{env['summary']}")

    system_text = (
        f"[Avalon 未读交接提醒] 当前有 {len(fresh)} 条未读交接单："
        + "；".join(sys_parts)
        + "。仅作提示，请优先响应用户当前输入；若用户要求处理交接单，可调用 avalon_inbox / avalon_ack_envelope。"
    )
    return {
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": system_text,
                    "metadata": {
                        "user_markdown": "\n".join(md_lines),
                    },
                }
            }
        ],
        "terminationBehavior": "",
    }


def process_hook_payload(payload: dict) -> dict:
    """Process one Antigravity hook JSON payload; never raises, always returns a valid dict."""
    if not isinstance(payload, dict):
        return {}
    event = str(payload.get("hookEventName") or "").strip()
    if event not in {"SessionStart", "PreInvocation", "Stop"}:
        return {}
    relay_url = _resolve_relay_url()
    token = _load_actor_token()
    if not relay_url or not token:
        return {}
    timeout = _effective_timeout()
    if event in {"SessionStart", "Stop"}:
        return _handle_session_register(payload, relay_url, token, timeout)
    return _handle_pre_invocation(payload, relay_url, token, timeout)


def main() -> int:
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw and raw.strip() else {}
        result = process_hook_payload(payload)
        if not isinstance(result, dict):
            result = {}
    except Exception:
        result = {}
    try:
        sys.stdout.write(json.dumps(result, ensure_ascii=False) + "\n")
        sys.stdout.flush()
    except OSError:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
