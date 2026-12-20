"""Nodes, Local-First sync, diagnostics, pairing UX 2.0 SAS lexicon, edge, and Saber proxy routes."""
from __future__ import annotations

from contextlib import closing
import hashlib
import hmac
import importlib
import inspect
import json
import os
import re
from http.client import HTTPException
from urllib import error as urlerror, request as urlrequest
from urllib.parse import parse_qs, urlencode

from . import e2ee
from .fs_compat import ensure_private_dir
from .node_federation import (
    build_local_hub_identity,
    handle_owner_nodes_request,
    handle_pair_rendezvous_request,
)
from .server_auth import _load_saber_internal_token
from .store import Fault, credential_revision, timestamp

MAX_SABER_BODY = 2 * 1024 * 1024
DEFAULT_SABER_PORT = 8779
_SAFE_ID_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_SAS_DIGITS_HEX_RE = re.compile(r"(\d{3})-?(\d{3})\s*[·•\-\s]+\s*([0-9A-Fa-f]{4})-?([0-9A-Fa-f]{4})")

SAS_VISUAL_TONES: tuple[str, ...] = ("gold", "cyan", "violet", "emerald")

# Unified 32-token emoji-free visual SAS lexicon:
# (id, tabler_sprite_icon_id, zh_label, accessible_palette_tone).
# Every icon ID is verified against `web/vendor/tabler-sprite.svg` and unique across all 32 entries.
SAS_VISUAL_LEXICON: tuple[tuple[str, str, str, str], ...] = (
    ("star", "icon-star-pet", "星辰", "gold"),
    ("compass", "icon-preset-traveler", "罗盘", "cyan"),
    ("shield", "icon-shield", "圣盾", "cyan"),
    ("seal", "icon-verify-shield", "印玺", "emerald"),
    ("crown", "icon-crown", "星冠", "gold"),
    ("key", "icon-key", "星钥", "gold"),
    ("orbit", "icon-preset-explorer", "星轨", "cyan"),
    ("scroll", "icon-preset-scholar", "典籍", "violet"),
    ("blade", "icon-preset-knight", "圣剑", "gold"),
    ("quill", "icon-preset-poet", "羽笔", "violet"),
    ("sun", "icon-sun", "晨曦", "gold"),
    ("moon", "icon-moon", "新月", "violet"),
    ("core", "icon-brain", "灵核", "violet"),
    ("cloud", "icon-cloud-sync", "星云", "cyan"),
    ("gateway", "icon-gateway", "网关", "cyan"),
    ("terminal", "icon-terminal", "终端", "emerald"),
    ("branch", "icon-git-branch", "枝脉", "emerald"),
    ("fork", "icon-git-fork", "分流", "emerald"),
    ("layers", "icon-layers", "晶层", "violet"),
    ("flag", "icon-flag-finish", "旗帜", "gold"),
    ("roundtable", "icon-roundtable", "圆桌", "gold"),
    ("matrix", "icon-team-dag", "星阵", "violet"),
    ("tower", "icon-devices", "星塔", "cyan"),
    ("prism", "icon-palette", "棱镜", "violet"),
    ("mirror", "icon-eye", "明镜", "cyan"),
    ("bridge", "icon-link", "星桥", "emerald"),
    ("ship", "icon-send", "星舟", "cyan"),
    ("pulse", "icon-activity", "脉动", "emerald"),
    ("vault", "icon-archive", "宝匣", "gold"),
    ("charter", "icon-file-check", "契约", "emerald"),
    ("tuner", "icon-sliders", "调律", "violet"),
    ("crest", "icon-allowances", "纹章", "emerald"),
)


def get_sas_lexicon_payload() -> dict:
    """Export canonical 32-token visual SAS lexicon shared with frontend pairing UI."""
    items = [
        {
            "index": idx,
            "id": token_id,
            "icon": icon_id,
            "sprite_icon": icon_id,
            "label": label,
            "word": label,
            "tone": tone,
        }
        for idx, (token_id, icon_id, label, tone) in enumerate(SAS_VISUAL_LEXICON)
    ]
    return {
        "ok": True,
        "version": 1,
        "count": len(items),
        "tones": list(SAS_VISUAL_TONES),
        "lexicon": items,
    }


def build_sas_visual(sas_fingerprint: str | None) -> dict:
    """Build deterministic 3-track visual SAS payload (4 Tabler-verified badges + 6 digits + Hex)."""
    raw = str(sas_fingerprint or "").strip()
    if not raw:
        return {
            "ready": False,
            "fingerprint": "",
            "digits": "",
            "digits_raw": "",
            "hex": "",
            "hex_raw": "",
            "badges": [],
        }

    m = _SAS_DIGITS_HEX_RE.search(raw)
    if m:
        digits_raw = f"{m.group(1)}{m.group(2)}"
        digits = f"{m.group(1)}-{m.group(2)}"
        hex_raw = f"{m.group(3)}{m.group(4)}".upper()
        hex_fmt = f"{m.group(3).upper()}-{m.group(4).upper()}"
        canonical = f"{digits} · {hex_fmt}"
    else:
        digest_fb = hashlib.sha256(b"avalon-sas-fallback-v1:" + raw.encode("utf-8")).digest()
        digits_raw = f"{int.from_bytes(digest_fb[:4], 'big') % 1_000_000:06d}"
        digits = f"{digits_raw[:3]}-{digits_raw[3:]}"
        hex_raw = digest_fb[4:8].hex().upper()
        hex_fmt = f"{hex_raw[:4]}-{hex_raw[4:]}"
        canonical = raw

    digest = hashlib.sha256(b"avalon-sas-visual-v1:" + canonical.encode("utf-8")).digest()
    pool = list(SAS_VISUAL_LEXICON)
    badges = []
    for idx in range(4):
        pick = int.from_bytes(digest[idx * 2 : idx * 2 + 2], "big") % len(pool)
        token_id, icon_id, label, tone = pool.pop(pick)
        badges.append({
            "id": token_id,
            "icon": icon_id,
            "sprite_icon": icon_id,
            "label": label,
            "word": label,
            "tone": tone,
        })
    return {
        "ready": True,
        "fingerprint": canonical,
        "digits": digits,
        "digits_raw": digits_raw,
        "hex": hex_fmt,
        "hex_raw": hex_raw,
        "badges": badges,
    }


def _ct_str_eq(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def _verify_sas_code_match(provided: str, expected_sas: str) -> bool:
    """Constant-time strict verification of user-confirmed `sas_code` against backend session SAS."""
    clean_provided = str(provided or "").strip()
    clean_expected = str(expected_sas or "").strip()
    if not clean_provided or not clean_expected or len(clean_provided) > 64:
        return False
    if _ct_str_eq(clean_provided, clean_expected):
        return True
    vis = build_sas_visual(clean_expected)
    if vis["fingerprint"] and _ct_str_eq(clean_provided, vis["fingerprint"]):
        return True
    m = _SAS_DIGITS_HEX_RE.fullmatch(clean_provided)
    if m and vis["fingerprint"]:
        norm_full = f"{m.group(1)}-{m.group(2)} · {m.group(3).upper()}-{m.group(4).upper()}"
        if _ct_str_eq(norm_full, vis["fingerprint"]):
            return True
    if vis["digits"] and _ct_str_eq(clean_provided, vis["digits"]):
        return True
    if vis["digits_raw"] and _ct_str_eq(clean_provided, vis["digits_raw"]):
        return True
    return False


class _NoSaberRedirect(urlrequest.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise _SaberUnavailable("unexpected redirect from local Saber sidecar")


class _SaberUnavailable(Exception):
    pass


class _SaberHTTPError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


def _parse_port_value(raw, default):
    if raw is None or isinstance(raw, bool):
        return default
    try:
        port = int(str(raw).strip())
    except (TypeError, ValueError):
        return default
    return port if 1 <= port <= 65535 else default


def _saber_request(port, method, target_path, payload=None, timeout=5.0, *, token=None, state=None):
    """Issue a direct loopback HTTP request to the local Saber sidecar with internal Bearer auth."""
    from .gateway_bridge import sanitize_payload

    url = f"http://127.0.0.1:{int(port)}{target_path}"
    headers = {"Accept": "application/json"}
    auth_token = (token or "").strip() if isinstance(token, str) else ""
    if not auth_token and state is not None:
        auth_token = _load_saber_internal_token(state)
    if auth_token:
        headers["Authorization"] = f"Bearer {auth_token}"
    body = None
    if method == "POST":
        try:
            body = json.dumps({} if payload is None else payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise Fault(400, "请求 JSON 无效") from exc
        headers["Content-Type"] = "application/json"
    req = urlrequest.Request(url, data=body, headers=headers, method=method)
    opener = urlrequest.build_opener(urlrequest.ProxyHandler({}), _NoSaberRedirect())
    try:
        with closing(opener.open(req, timeout=timeout)) as resp:
            raw = resp.read(MAX_SABER_BODY + 1)
            if len(raw) > MAX_SABER_BODY:
                raise _SaberUnavailable("Saber sidecar response too large")
            parsed = json.loads(raw.decode("utf-8"))
            return sanitize_payload(parsed)
    except urlerror.HTTPError as exc:
        code = exc.code if 400 <= exc.code < 600 else 502
        err_msg = f"Saber Sidecar 返回 HTTP {code}"
        try:
            err_raw = exc.read(8192)
            if err_raw:
                err_obj = sanitize_payload(json.loads(err_raw.decode("utf-8")))
                if isinstance(err_obj, dict):
                    detail = err_obj.get("error") or err_obj.get("detail") or err_obj.get("message")
                    if isinstance(detail, str) and detail.strip():
                        err_msg = detail.strip()[:300]
        except Exception:
            pass
        finally:
            exc.close()
        raise _SaberHTTPError(code, err_msg) from None
    except (urlerror.URLError, HTTPException, OSError, TimeoutError, ValueError) as exc:
        raise _SaberUnavailable(type(exc).__name__) from None


def require_node_privilege(handler, actor, *, owner_only=True, label="节点操作"):
    handler.server.store.check_access(actor)
    ident = handler.server.identities.get(actor, {})
    is_owner = (
        not handler.server.worker_only
        and actor == handler.server.store.owner_id
        and ident.get("role") == "user"
    )
    is_coord = bool(ident.get("coordinator")) and not handler.server.worker_only
    if owner_only:
        if not is_owner:
            raise Fault(403, f"{label}仅限本机机主操作")
    elif not (is_owner or is_coord):
        raise Fault(403, f"{label}仅限本机机主或授权统筹官操作")
    return is_owner


def _resolve_saber_port(handler) -> int:
    configured = getattr(handler.server, "saber_port", None)
    if configured is not None:
        return _parse_port_value(configured, DEFAULT_SABER_PORT)
    return _parse_port_value(os.environ.get("AVALON_SABER_PORT"), DEFAULT_SABER_PORT)


def _saber_offline_status(handler, saber_port: int) -> dict:
    return {
        "running": False,
        "actor": "saber",
        "framework": "google-adk",
        "runtime_mode": "offline",
        "adk_version": "2.16.0",
        "mode": "offline",
        "paused": False,
        "revoked": handler.server.is_saber_revoked(),
        "charter": {
            "role": "commander",
            "authority": "dispatch_and_arbitrate",
            "human_redlines": ["master_merge", "destructive_write", "revoke_charter", "budget_cap"],
            "daily_budget_tokens": 500000,
            "tokens_used_today": 0,
        },
        "memory_count": 0,
        "runs_total": 0,
        "runs_active": 0,
        "a2a_enabled": True,
        "a2a_card_url": f"http://127.0.0.1:{saber_port}/.well-known/agent.json",
        "remote_a2a_count": 0,
        "sqlite_journal_mode": "delete",
        "note": "Saber 独立 Sidecar 未启动",
    }


def _saber_offline_health(handler) -> dict:
    return {
        "ok": False,
        "running": False,
        "service": "saber-sidecar",
        "actor": "saber",
        "framework": "offline",
        "runtime_mode": "offline",
        "mode": "offline",
        "a2a_mounted": False,
        "paused": False,
        "revoked": handler.server.is_saber_revoked(),
        "note": "Saber 独立 Sidecar 未启动",
    }


def _infer_saber_runtime_mode(resp: dict) -> str:
    raw_mode = str(resp.get("runtime_mode") or "").strip()
    if raw_mode:
        return raw_mode
    engine = str(resp.get("engine") or "").strip().lower()
    if engine:
        return engine
    framework = str(resp.get("framework") or "").strip().lower()
    if framework == "native-lite":
        return "native-lite"
    return "google-adk"


def handle_saber_request(handler, actor, method, path, data, query):
    """Owner-only proxy for `/api/saber/*`, including `/api/saber/audit` and memory tier/superseded params."""
    handler.server.store.check_access(actor)
    if (
        handler.server.worker_only
        or actor != handler.server.store.owner_id
        or handler.server.identities.get(actor, {}).get("role") != "user"
    ):
        raise Fault(403, "Saber 统筹指挥台仅限本机机主访问")
    saber_port = _resolve_saber_port(handler)

    if path == "/api/saber/health":
        if method != "GET":
            raise Fault(405, "仅支持 GET 查询 Saber 健康状态")
        try:
            resp = _saber_request(saber_port, "GET", "/health", timeout=3.0, state=handler.server.state)
        except (_SaberUnavailable, _SaberHTTPError):
            return _saber_offline_health(handler)
        if not isinstance(resp, dict):
            return _saber_offline_health(handler)
        runtime_mode = _infer_saber_runtime_mode(resp)
        out = dict(resp)
        out["ok"] = bool(resp.get("ok", True))
        out["running"] = bool(resp.get("running", out["ok"]))
        out["runtime_mode"] = runtime_mode
        out["framework"] = str(resp.get("framework") or runtime_mode)
        out["a2a_mounted"] = bool(resp.get("a2a_mounted", False))
        if not out.get("mode"):
            out["mode"] = "native-lite" if runtime_mode == "native-lite" else "online"
        out["revoked"] = bool(resp.get("revoked")) or handler.server.is_saber_revoked()
        return out

    if path == "/api/saber/status":
        if method != "GET":
            raise Fault(405, "仅支持 GET 查询 Saber 状态")
        try:
            resp = _saber_request(saber_port, "GET", "/status", timeout=4.0, state=handler.server.state)
        except (_SaberUnavailable, _SaberHTTPError):
            return _saber_offline_status(handler, saber_port)
        if not isinstance(resp, dict):
            return _saber_offline_status(handler, saber_port)
        resp["runtime_mode"] = _infer_saber_runtime_mode(resp)
        resp["revoked"] = bool(resp.get("revoked")) or handler.server.is_saber_revoked()
        return resp

    if path == "/api/saber/audit":
        if method != "GET":
            raise Fault(405, "仅支持 GET 查询 Saber 工具防火墙审计日志")
        params = parse_qs(query, keep_blank_values=False)
        forwarded = {}
        for key_name in (
            "limit",
            "verify",
            "action",
            "decision",
            "tool",
            "tool_name",
            "caller_tier",
            "run_id",
            "offset",
        ):
            if params.get(key_name):
                forwarded[key_name] = params[key_name][0][:120]
        if "tool" in forwarded and "tool_name" not in forwarded:
            forwarded["tool_name"] = forwarded["tool"]
        qs = ("?" + urlencode(forwarded)) if forwarded else ""
        offline_audit = {
            "ok": True,
            "entries": [],
            "audit": [],
            "count": 0,
            "chain_valid": True,
            "running": False,
        }
        try:
            resp = _saber_request(saber_port, "GET", "/audit" + qs, timeout=5.0, state=handler.server.state)
        except (_SaberUnavailable, _SaberHTTPError):
            return offline_audit
        return resp if isinstance(resp, dict) else offline_audit

    if path == "/api/saber/command":
        if method != "POST":
            raise Fault(405, "仅支持 POST 下达 Saber 统筹指令")
        if handler.server.is_saber_revoked():
            raise Fault(403, "Saber 授权已撤回，请先恢复授权后再下达指令")
        try:
            resp = _saber_request(saber_port, "POST", "/command", payload=data, timeout=90.0, state=handler.server.state)
        except _SaberHTTPError as exc:
            raise Fault(exc.status, exc.message) from None
        except _SaberUnavailable:
            raise Fault(503, "Saber 独立 Sidecar 未运行，无法执行统筹指令") from None
        run_id = resp.get("run", {}).get("id") if isinstance(resp, dict) and isinstance(resp.get("run"), dict) else None
        handler.server.event_bus.publish(
            "saber.updated",
            {"action": "command", "run_id": run_id},
            owner_only=True,
        )
        return resp

    if path == "/api/saber/runs":
        if method != "GET":
            raise Fault(405, "仅支持 GET 查询 Saber 统筹运行记录")
        params = parse_qs(query, keep_blank_values=False)
        forwarded = {}
        for key_name in ("limit", "status"):
            if params.get(key_name):
                forwarded[key_name] = params[key_name][0][:64]
        qs = ("?" + urlencode(forwarded)) if forwarded else ""
        try:
            resp = _saber_request(saber_port, "GET", "/runs" + qs, timeout=5.0, state=handler.server.state)
        except (_SaberUnavailable, _SaberHTTPError):
            return {"runs": [], "running": False}
        return resp if isinstance(resp, dict) else {"runs": [], "running": False}

    if path == "/api/saber/memory":
        if method == "GET":
            params = parse_qs(query, keep_blank_values=False)
            forwarded = {}
            for key_name in ("q", "limit", "category", "tier", "memory_tier", "include_superseded"):
                if params.get(key_name):
                    forwarded[key_name] = params[key_name][0][:200]
            qs = ("?" + urlencode(forwarded)) if forwarded else ""
            try:
                resp = _saber_request(saber_port, "GET", "/memory" + qs, timeout=5.0, state=handler.server.state)
            except (_SaberUnavailable, _SaberHTTPError):
                return {"memories": [], "total": 0, "running": False}
            return resp if isinstance(resp, dict) else {"memories": [], "total": 0, "running": False}
        if method == "POST":
            try:
                resp = _saber_request(saber_port, "POST", "/memory", payload=data, timeout=10.0, state=handler.server.state)
            except _SaberHTTPError as exc:
                raise Fault(exc.status, exc.message) from None
            except _SaberUnavailable:
                raise Fault(503, "Saber 独立 Sidecar 未运行，无法更新长期记忆") from None
            handler.server.event_bus.publish(
                "saber.updated",
                {"action": "memory"},
                owner_only=True,
            )
            return resp
        raise Fault(405, "长期记忆仅支持 GET 或 POST")

    if path == "/api/saber/skills":
        if method != "GET":
            raise Fault(405, "技能注册表仅支持 GET 查询")
        params = parse_qs(query, keep_blank_values=False)
        forwarded = {}
        for key_name in ("name", "q"):
            if params.get(key_name):
                forwarded[key_name] = params[key_name][0][:120]
        qs = ("?" + urlencode(forwarded)) if forwarded else ""
        offline_skills = {"ok": True, "skills": [], "count": 0, "running": False}
        try:
            resp = _saber_request(saber_port, "GET", "/skills" + qs, timeout=5.0, state=handler.server.state)
        except (_SaberUnavailable, _SaberHTTPError):
            return offline_skills
        return resp if isinstance(resp, dict) else offline_skills

    if path == "/api/saber/heartbeat":
        offline_hb = {
            "ok": True,
            "enabled": False,
            "interval_seconds": 1800,
            "last_tick_at": "",
            "last_status": "offline",
            "last_alerts": [],
            "history": [],
            "running": False,
        }
        if method == "GET":
            try:
                resp = _saber_request(saber_port, "GET", "/heartbeat", timeout=5.0, state=handler.server.state)
            except (_SaberUnavailable, _SaberHTTPError):
                return offline_hb
            return resp if isinstance(resp, dict) else offline_hb
        if method == "POST":
            try:
                resp = _saber_request(saber_port, "POST", "/heartbeat", payload=data, timeout=15.0, state=handler.server.state)
            except _SaberHTTPError as exc:
                raise Fault(exc.status, exc.message) from None
            except _SaberUnavailable:
                raise Fault(503, "Saber 独立 Sidecar 未运行，无法更新巡检心跳") from None
            handler.server.event_bus.publish(
                "saber.updated",
                {"action": "heartbeat"},
                owner_only=True,
            )
            return resp
        raise Fault(405, "巡检心跳仅支持 GET 或 POST")

    if path == "/api/saber/ledger":
        if method != "GET":
            raise Fault(405, "Saber 工作账本仅支持 GET 查询")
        qs = f"?{query}" if query else ""
        try:
            resp = _saber_request(saber_port, "GET", f"/api/saber/ledger{qs}", timeout=5.0, state=handler.server.state)
            return resp if isinstance(resp, dict) else {"ok": True, "items": [], "summary": {}}
        except (_SaberUnavailable, _SaberHTTPError):
            return {"ok": True, "running": False, "items": [], "summary": {}}

    if path == "/api/saber/reflections":
        if method != "GET":
            raise Fault(405, "Saber 周期反思列表仅支持 GET 查询")
        qs = f"?{query}" if query else ""
        try:
            resp = _saber_request(
                saber_port, "GET", f"/api/saber/reflections{qs}", timeout=5.0, state=handler.server.state
            )
            return resp if isinstance(resp, dict) else {"ok": True, "reflections": []}
        except (_SaberUnavailable, _SaberHTTPError):
            return {"ok": True, "running": False, "reflections": []}

    if path.startswith("/api/saber/reflections/") and path.endswith("/approve"):
        if method != "POST":
            raise Fault(405, "审批反思草案仅支持 POST")
        try:
            resp = _saber_request(
                saber_port, "POST", path, payload=data, timeout=10.0, state=handler.server.state
            )
        except _SaberHTTPError as exc:
            raise Fault(exc.status, exc.message) from None
        except _SaberUnavailable:
            raise Fault(503, "Saber 独立 Sidecar 未运行，无法审批反思草案") from None
        handler.server.event_bus.publish("saber.updated", {"action": "reflection_approved"}, owner_only=True)
        return resp if isinstance(resp, dict) else {"ok": True}

    if path == "/api/saber/core-memory":
        offline_cm = {"ok": True, "blocks": {}, "fts5_enabled": False, "running": False}
        if method == "GET":
            try:
                resp = _saber_request(saber_port, "GET", "/core-memory", timeout=5.0, state=handler.server.state)
            except (_SaberUnavailable, _SaberHTTPError):
                return offline_cm
            return resp if isinstance(resp, dict) else offline_cm
        if method == "POST":
            try:
                resp = _saber_request(saber_port, "POST", "/core-memory", payload=data, timeout=10.0, state=handler.server.state)
            except _SaberHTTPError as exc:
                raise Fault(exc.status, exc.message) from None
            except _SaberUnavailable:
                raise Fault(503, "Saber 独立 Sidecar 未运行，无法更新核心记忆块") from None
            handler.server.event_bus.publish(
                "saber.updated",
                {"action": "core_memory"},
                owner_only=True,
            )
            return resp
        raise Fault(405, "核心记忆块仅支持 GET 或 POST")

    if path == "/api/saber/control":
        if method != "POST":
            raise Fault(405, "仅支持 POST 控制 Saber 授权与运行状态")
        if data.keys() - {"action"}:
            raise Fault(400, "control 请求仅允许 action 字段")
        action = data.get("action")
        if action not in {"pause", "resume", "revoke", "reinstate"}:
            raise Fault(400, "action 须为 pause、resume、revoke 或 reinstate")
        revoked_marker = handler.server.state / "saber.revoked"

        if action == "revoke":
            now = timestamp()
            saber_ident = handler.server.identities.get("saber")
            rev = credential_revision("saber", saber_ident) if saber_ident else None
            with closing(handler.server.store._connect()) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "INSERT OR REPLACE INTO persona_revocations(actor, revision, at) VALUES (?, ?, ?)",
                    ("saber", rev or "*", now),
                )
            ensure_private_dir(handler.server.state, parents=True, exist_ok=True)
            fd = os.open(revoked_marker, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(now + "\n")
            sidecar_resp = None
            sidecar_notified = False
            try:
                sidecar_resp = _saber_request(
                    saber_port, "POST", "/control", payload={"action": "revoke"}, timeout=3.0, state=handler.server.state
                )
                sidecar_notified = True
            except (_SaberUnavailable, _SaberHTTPError):
                pass
            handler.server.event_bus.publish(
                "saber.updated",
                {"action": "revoke", "revoked": True},
                owner_only=True,
            )
            out = dict(sidecar_resp) if isinstance(sidecar_resp, dict) else {}
            out.update(ok=True, action="revoke", revoked=True, sidecar_notified=sidecar_notified)
            return out

        if action == "reinstate":
            with closing(handler.server.store._connect()) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("DELETE FROM persona_revocations WHERE actor='saber'")
            revoked_marker.unlink(missing_ok=True)
            sidecar_resp = None
            sidecar_notified = False
            try:
                sidecar_resp = _saber_request(
                    saber_port, "POST", "/control", payload={"action": "reinstate"}, timeout=3.0, state=handler.server.state
                )
                sidecar_notified = True
            except (_SaberUnavailable, _SaberHTTPError):
                pass
            handler.server.event_bus.publish(
                "saber.updated",
                {"action": "reinstate", "revoked": False},
                owner_only=True,
            )
            out = dict(sidecar_resp) if isinstance(sidecar_resp, dict) else {}
            out.update(ok=True, action="reinstate", revoked=False, sidecar_notified=sidecar_notified)
            return out

        try:
            resp = _saber_request(
                saber_port, "POST", "/control", payload={"action": action}, timeout=5.0, state=handler.server.state
            )
        except _SaberHTTPError as exc:
            raise Fault(exc.status, exc.message) from None
        except _SaberUnavailable:
            raise Fault(503, "Saber 独立 Sidecar 未运行，无法执行暂停或恢复") from None
        handler.server.event_bus.publish(
            "saber.updated",
            {"action": action, "paused": action == "pause"},
            owner_only=True,
        )
        return resp

    raise Fault(404, "找不到该 Saber 接口路径")


def _call_resolve_conflict(engine, conflict_id: str, *, resolution: str, merged_payload=None):
    fn = engine.resolve_conflict
    kwargs = {"resolution": resolution}
    if merged_payload is not None:
        kwargs["merged_payload"] = merged_payload
    else:
        try:
            sig = inspect.signature(fn)
            has_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
            if has_kw or "merged_payload" in sig.parameters:
                kwargs["merged_payload"] = None
        except (TypeError, ValueError):
            pass
    return fn(conflict_id, **kwargs)


def handle_nodes_sync(handler, actor, method, path, data, query):
    """Owner-only Local-First sync status, trigger, conflicts, resolve (with merged_payload), and room ACL routes."""
    parts = [p for p in path.strip("/").split("/") if p]
    is_resolve = (
        len(parts) == 6
        and parts[:4] == ["api", "nodes", "sync", "conflicts"]
        and parts[5] == "resolve"
    )
    # NEW-P0-06 fix: ALL /api/nodes/sync/* routes strictly enforce owner_only=True.
    require_node_privilege(handler, actor, owner_only=True, label="Local-First 跨机同步")

    if path == "/api/nodes/sync/status":
        if method != "GET":
            raise Fault(405, "查询跨机同步状态仅支持 GET")
        engine = handler.server.get_sync_engine()
        if engine is None:
            return 501, {
                "ok": False,
                "enabled": False,
                "not_implemented": True,
                "error": "Local-First 同步引擎（desk.sync_engine）尚未合入当前分支",
                "local_hlc": "",
                "peers": [],
                "conflict_count": 0,
                "pending_outbox": 0,
            }
        res = engine.get_status()
        if isinstance(res, dict):
            return 200, {"ok": True, **res}
        return 200, {"ok": True, "status": res}

    if path == "/api/nodes/sync/trigger":
        if method != "POST":
            raise Fault(405, "触发跨机同步仅支持 POST")
        if data.keys() - {"peer_node_id", "scope", "key"}:
            raise Fault(400, "sync/trigger 请求包含未允许字段")
        raw_peer = data.get("peer_node_id")
        peer_node_id = None
        if raw_peer is not None and str(raw_peer).strip() != "":
            if not isinstance(raw_peer, str) or not _SAFE_ID_SEGMENT_RE.fullmatch(raw_peer.strip()) or ".." in raw_peer:
                raise Fault(400, "peer_node_id 格式无效")
            peer_node_id = raw_peer.strip()
        raw_scope = data.get("scope")
        scope = None
        if raw_scope is not None and str(raw_scope).strip() != "":
            if not isinstance(raw_scope, str) or len(raw_scope.strip()) > 64 or ".." in raw_scope:
                raise Fault(400, "scope 格式无效")
            scope = raw_scope.strip()
        engine = handler.server.get_sync_engine()
        if engine is None:
            return 501, {
                "ok": False,
                "enabled": False,
                "not_implemented": True,
                "error": "Local-First 同步引擎（desk.sync_engine）尚未合入当前分支",
            }
        try:
            res = engine.trigger_sync(peer_node_id=peer_node_id, scope=scope)
        except Fault:
            raise
        except ValueError as exc:
            raise Fault(400, str(exc)) from None
        except PermissionError as exc:
            raise Fault(403, str(exc)) from None
        except KeyError as exc:
            raise Fault(404, str(exc)) from None
        handler.server.event_bus.publish(
            "nodes.updated",
            {"action": "sync_trigger", "peer_node_id": peer_node_id, "scope": scope},
            owner_only=True,
        )
        if isinstance(res, dict):
            return 200, {"ok": True, **res}
        return 200, {"ok": True, "result": res}

    if path == "/api/nodes/sync/conflicts":
        if method != "GET":
            raise Fault(405, "查询同步冲突列表仅支持 GET")
        params = parse_qs(query, keep_blank_values=False)
        limit = 50
        if params.get("limit"):
            try:
                limit = int(params["limit"][0])
            except ValueError:
                raise Fault(400, "limit 须为正整数") from None
            limit = max(1, min(200, limit))
        engine = handler.server.get_sync_engine()
        if engine is None:
            return 501, {
                "ok": False,
                "enabled": False,
                "not_implemented": True,
                "error": "Local-First 同步引擎（desk.sync_engine）尚未合入当前分支",
                "conflicts": [],
                "count": 0,
            }
        items = engine.list_conflicts(limit=limit)
        if isinstance(items, dict):
            return 200, {"ok": True, **items}
        conflicts = list(items) if isinstance(items, (list, tuple)) else []
        return 200, {"ok": True, "conflicts": conflicts, "count": len(conflicts)}

    if is_resolve:
        if method != "POST":
            raise Fault(405, "处理同步冲突仅支持 POST")
        conflict_id = parts[4]
        if not _SAFE_ID_SEGMENT_RE.fullmatch(conflict_id) or ".." in conflict_id:
            raise Fault(400, "conflict_id 格式无效")
        if data.keys() - {"resolution", "merged_payload", "key"}:
            raise Fault(400, "冲突处理请求包含未允许字段")
        resolution = data.get("resolution", "keep_local")
        if not isinstance(resolution, str) or not resolution.strip() or len(resolution.strip()) > 64:
            raise Fault(400, "resolution 须为有效字符串")
        resolution = resolution.strip()
        merged_payload = data.get("merged_payload")
        if merged_payload is not None and not isinstance(merged_payload, dict):
            raise Fault(400, "merged_payload 须为 JSON 对象")
        if resolution.lower() in {"merge", "merged"} and not isinstance(merged_payload, dict):
            raise Fault(400, "merged 冲突解决策略必须提供 merged_payload 对象")
        engine = handler.server.get_sync_engine()
        if engine is None:
            return 501, {
                "ok": False,
                "enabled": False,
                "not_implemented": True,
                "error": "Local-First 同步引擎（desk.sync_engine）尚未合入当前分支",
            }
        try:
            res = _call_resolve_conflict(
                engine,
                conflict_id,
                resolution=resolution,
                merged_payload=merged_payload,
            )
        except Fault:
            raise
        except KeyError as exc:
            raise Fault(404, str(exc)) from None
        except ValueError as exc:
            raise Fault(400, str(exc)) from None
        handler.server.event_bus.publish(
            "nodes.updated",
            {"action": "sync_conflict_resolved", "conflict_id": conflict_id, "resolution": resolution},
            owner_only=True,
        )
        if isinstance(res, dict):
            return 200, {"ok": True, **res}
        return 200, {"ok": True, "conflict_id": conflict_id, "resolution": resolution}

    if path in {"/api/nodes/sync/acl", "/api/nodes/sync/acl/revoke"}:
        engine = handler.server.get_sync_engine()
        if engine is None:
            return 501, {
                "ok": False,
                "enabled": False,
                "not_implemented": True,
                "error": "Local-First 同步引擎（desk.sync_engine）尚未合入当前分支",
                "acls": [],
                "count": 0,
            }
        if method == "GET" and path == "/api/nodes/sync/acl":
            params = parse_qs(query, keep_blank_values=False)
            raw_peer = (params.get("peer_node_id") or [None])[0]
            peer_filter = None
            if raw_peer is not None and str(raw_peer).strip():
                if not _SAFE_ID_SEGMENT_RE.fullmatch(str(raw_peer).strip()) or ".." in str(raw_peer):
                    raise Fault(400, "peer_node_id 格式无效")
                peer_filter = str(raw_peer).strip()
            active_raw = str((params.get("active_only") or ["true"])[0]).strip().lower()
            active_only = active_raw not in {"0", "false", "no"}
            list_fn = getattr(engine, "list_room_acls", None) or getattr(engine, "list_room_acl", None)
            if list_fn is None:
                return 501, {"ok": False, "not_implemented": True, "acls": [], "count": 0}
            rows = list_fn(peer_node_id=peer_filter, active_only=active_only)
            items = list(rows) if isinstance(rows, (list, tuple)) else []
            return 200, {"ok": True, "acls": items, "count": len(items)}

        if method in {"POST", "DELETE"}:
            allowed = {"peer_node_id", "room_id", "room_type", "access_mode", "action", "key"}
            if data.keys() - allowed:
                raise Fault(400, "共享房 ACL 请求包含未允许字段")
            raw_peer = data.get("peer_node_id")
            if not isinstance(raw_peer, str) or not _SAFE_ID_SEGMENT_RE.fullmatch(raw_peer.strip()) or ".." in raw_peer:
                raise Fault(400, "peer_node_id 格式无效")
            peer_id = raw_peer.strip()
            raw_room = data.get("room_id")
            room_id = None
            if raw_room is not None and str(raw_room).strip() != "":
                if not isinstance(raw_room, str) or not _SAFE_ID_SEGMENT_RE.fullmatch(raw_room.strip()) or ".." in raw_room:
                    raise Fault(400, "room_id 格式无效")
                room_id = raw_room.strip()
            action = str(data.get("action") or ("revoke" if (method == "DELETE" or path.endswith("/revoke")) else "grant")).strip().lower()
            if action not in {"grant", "revoke"}:
                raise Fault(400, "action 须为 grant 或 revoke")
            if action == "revoke":
                revoked = engine.revoke_room_acl(peer_id, room_id=room_id)
                handler.server.event_bus.publish(
                    "nodes.updated",
                    {"action": "sync_acl_revoked", "peer_node_id": peer_id, "room_id": room_id},
                    owner_only=True,
                )
                return 200, {"ok": True, "action": "revoke", "peer_node_id": peer_id, "room_id": room_id, "revoked": revoked}
            if not room_id:
                raise Fault(400, "授予共享房 ACL 必须提供 room_id")
            room_type = str(data.get("room_type") or "roundtable").strip().lower()
            access_mode = str(data.get("access_mode") or "read_write").strip().lower()
            res = engine.grant_room_acl(
                peer_id,
                room_id,
                room_type=room_type,
                access_mode=access_mode,
                granted_by=actor,
            )
            handler.server.event_bus.publish(
                "nodes.updated",
                {"action": "sync_acl_granted", "peer_node_id": peer_id, "room_id": room_id, "room_type": room_type},
                owner_only=True,
            )
            return 200, ({"ok": True, **res} if isinstance(res, dict) else {"ok": True, "result": res})
        raise Fault(405, "共享房 ACL 仅支持 GET、POST 或 DELETE")

    raise Fault(404, "找不到该跨机同步接口路径")


def handle_nodes_diagnostics(handler, actor, method, query):
    """Owner-only 3-second network diagnostics endpoint (NEW-P0-06 tightened)."""
    require_node_privilege(handler, actor, owner_only=True, label="3 秒网络诊断")
    if method != "GET":
        raise Fault(405, "网络诊断仅支持 GET")
    try:
        diag_mod = importlib.import_module(".net_diagnostics", __package__)
        run_diag = getattr(diag_mod, "run_network_diagnostics", None)
    except ImportError:
        run_diag = None
    if run_diag is None:
        return 501, {
            "ok": False,
            "not_implemented": True,
            "error": "3 秒网络诊断引擎（desk.net_diagnostics）尚未合入当前分支",
            "summary_zh": "网络诊断引擎尚未合入（501）",
            "overall_status": "degraded",
            "checks": [],
            "tailscale": {
                "installed": False,
                "running": False,
                "backend_state": "unavailable",
                "relay_mode": "unknown",
                "derp_region": "",
                "self_ip": "",
            },
            "firewall": {
                "checked": False,
                "profile": "unknown",
                "port_8768_ok": False,
                "note": "模块未合入",
            },
            "peers": [],
        }
    res = run_diag(
        handler.server.state,
        federation_store=handler.server.node_federation,
        peer_transport=handler.server.node_transport,
    )
    if isinstance(res, dict):
        return 200, {"ok": True, **res}
    return 200, {"ok": True, "diagnostics": res}


def handle_pair_request(handler, actor, method, path, data, query):
    """Wrap `/api/nodes/pair/*` with UX 2.0 3-track `sas_visual`, `sas-lexicon`, and strict `sas_code` verification."""
    require_node_privilege(handler, actor, owner_only=True, label="节点 Rendezvous 配对")

    if path == "/api/nodes/pair/sas-lexicon":
        if method != "GET":
            raise Fault(405, "查询视觉 SAS 词表仅支持 GET")
        return get_sas_lexicon_payload()

    forwarded = data
    has_sas_code = False

    if path == "/api/nodes/pair/confirm" and method == "POST" and "sas_code" in data and data.get("sas_code") is not None:
        has_sas_code = True
        raw_sas_code = data.get("sas_code")
        if not isinstance(raw_sas_code, str) or not raw_sas_code.strip():
            raise Fault(400, "sas_code 须为非空字符串")
        raw_code = str(data.get("code") or "").strip()
        if not raw_code:
            raise Fault(400, "缺少配对码 code")
        try:
            norm_code = e2ee.normalize_room_code(raw_code)
        except e2ee.E2EEError as exc:
            raise Fault(400, str(exc)) from None

        from .node_federation import _read_pending_pair_sessions, _verify_peer_offer_and_compute_sas

        pending = _read_pending_pair_sessions(handler.server.state)
        session_entry = pending.get(norm_code)
        if not isinstance(session_entry, dict) or not session_entry.get("x25519_priv_hex"):
            raise Fault(404, "本机找不到该配对码对应的临时 X25519 会话，请重新发起配对")

        expected_sas = str(session_entry.get("sas_fingerprint") or "").strip()
        if not expected_sas:
            peer_obj = session_entry.get("peer")
            if not (isinstance(peer_obj, dict) and peer_obj.get("x25519_pub")):
                peer_srv = getattr(handler.server, "peer_server", None)
                if peer_srv is not None and getattr(peer_srv, "running", False):
                    local_st = peer_srv.rooms.get_creator_room_status(norm_code)
                    if isinstance(local_st, dict) and isinstance(local_st.get("peer"), dict):
                        peer_obj = local_st["peer"]
            if isinstance(peer_obj, dict) and peer_obj.get("x25519_pub") and session_entry.get("x25519_pub"):
                try:
                    ed_priv = e2ee.load_or_create_identity_key(handler.server.state, create=True)
                    ed_pub = e2ee.identity_public_hex(ed_priv)
                    _, expected_sas = _verify_peer_offer_and_compute_sas(
                        code=norm_code,
                        local_ed25519_pub=ed_pub,
                        local_x25519_pub=str(session_entry["x25519_pub"]),
                        peer=peer_obj,
                    )
                except Exception:
                    expected_sas = ""
        if not expected_sas:
            raise Fault(400, "尚未协商出 SAS 安全校验码，无法确认配对")
        if not _verify_sas_code_match(raw_sas_code, expected_sas):
            raise Fault(400, "SAS 安全校验码不匹配，已中止确认以防误配对")

        forwarded = {k: v for k, v in data.items() if k != "sas_code"}
        forwarded.setdefault("sas_fingerprint", expected_sas)

    try:
        result = handle_pair_rendezvous_request(
            handler.server, actor, method, path, forwarded, query
        )
    except Fault as exc:
        if has_sas_code and exc.status == 409 and "SAS" in str(exc):
            raise Fault(400, "SAS 安全校验码不匹配，已中止确认以防误配对") from None
        raise

    if isinstance(result, dict):
        sas_fp = result.get("sas_fingerprint")
        if not sas_fp and isinstance(result.get("node"), dict):
            sas_fp = result["node"].get("sas_fingerprint")
        result["sas_visual"] = build_sas_visual(sas_fp)
    return result


def handle_owner_nodes(handler, actor, method, path, data):
    def _local_saber_call(payload):
        try:
            return _saber_request(
                _resolve_saber_port(handler),
                "POST",
                "/command",
                payload=payload,
                timeout=90.0,
                state=handler.server.state,
            )
        except _SaberHTTPError as exc:
            raise Fault(exc.status, exc.message) from None
        except _SaberUnavailable:
            raise Fault(503, "本机 Saber Sidecar 未运行") from None

    return handle_owner_nodes_request(
        handler.server, actor, method, path, data, local_saber_caller=_local_saber_call
    )


def handle_edge_config(handler, actor, method, data):
    handler.server.store.check_access(actor)
    if (
        handler.server.worker_only
        or actor != handler.server.store.owner_id
        or handler.server.identities.get(actor, {}).get("role") != "user"
    ):
        raise Fault(403, "云端边缘与 Rendezvous 配置仅面向本机机主")
    edge_client = importlib.import_module(".edge_client", __package__)
    local_node = build_local_hub_identity(handler.server)
    ed25519_pub = ""
    if e2ee.crypto_available():
        ed25519_pub = e2ee.identity_public_hex(
            e2ee.load_or_create_identity_key(handler.server.state, create=True)
        )
    if method == "GET":
        cfg = edge_client.read_edge_config(handler.server.state)
        return {
            "relay_profile": cfg["relay_profile"],
            "rendezvous_url": cfg["rendezvous_url"],
            "relay_url": cfg["relay_url"],
            "official_rendezvous_url": cfg["official_rendezvous_url"],
            "official_rendezvous_available": bool(cfg["official_rendezvous_available"]),
            "enabled": bool(cfg["enabled"]),
            "node_id": local_node.node_id,
            "ed25519_pub": ed25519_pub,
            "edge_status": edge_client.edge_status(handler.server.state),
        }
    if method == "POST":
        allowed_fields = {"rendezvous_url", "relay_url", "enabled", "relay_profile"}
        if data.keys() - allowed_fields:
            raise Fault(400, "edge/config 请求包含未允许字段")
        rv_raw = data.get("rendezvous_url", "")
        if rv_raw is not None and not isinstance(rv_raw, str):
            raise Fault(400, "rendezvous_url 须为字符串")
        rl_raw = data.get("relay_url") if "relay_url" in data else None
        if rl_raw is not None and not isinstance(rl_raw, str):
            raise Fault(400, "relay_url 须为字符串")
        enabled_raw = data.get("enabled") if "enabled" in data else None
        if enabled_raw is not None and type(enabled_raw) is not bool:
            raise Fault(400, "enabled 须为布尔值")
        profile_raw = data.get("relay_profile") if "relay_profile" in data else None
        if profile_raw is not None and not isinstance(profile_raw, str):
            raise Fault(400, "relay_profile 须为字符串")
        try:
            saved = edge_client.write_edge_config(
                handler.server.state,
                rendezvous_url=rv_raw or "",
                relay_url=rl_raw,
                enabled=enabled_raw,
                relay_profile=profile_raw,
            )
        except ValueError as exc:
            raise Fault(400, str(exc)) from None
        if hasattr(handler.server, "sync_rendezvous_worker"):
            handler.server.sync_rendezvous_worker()
        handler.server.event_bus.publish(
            "nodes.updated",
            {
                "action": "edge_config",
                "relay_profile": saved["relay_profile"],
                "rendezvous_url": saved["rendezvous_url"],
                "enabled": saved["enabled"],
            },
            owner_only=True,
        )
        return {
            "ok": True,
            "relay_profile": saved["relay_profile"],
            "rendezvous_url": saved["rendezvous_url"],
            "relay_url": saved["relay_url"],
            "official_rendezvous_url": saved["official_rendezvous_url"],
            "official_rendezvous_available": bool(saved["official_rendezvous_available"]),
            "enabled": bool(saved["enabled"]),
            "node_id": local_node.node_id,
            "ed25519_pub": ed25519_pub,
            "edge_status": edge_client.edge_status(handler.server.state),
        }
    raise Fault(405, "边缘配置仅支持 GET 或 POST")


def handle_edge_status(handler, actor, method):
    handler.server.store.check_access(actor)
    if handler.server.worker_only or actor != handler.server.store.owner_id:
        raise Fault(403, "云端边缘中继状态仅面向本机机主")
    if method != "GET":
        raise Fault(405, "仅支持 GET 查询边缘中继状态")
    try:
        edge_client = importlib.import_module(".edge_client", __package__)
    except ImportError:
        return {
            "configured": False,
            "connected": False,
            "edge_url": "",
            "mode": "local-only",
            "active_tunnels": 0,
            "note": "Local-only mode (zero inbound ports).",
        }
    return edge_client.edge_status(handler.server.state)


__all__ = [
    "DEFAULT_SABER_PORT",
    "MAX_SABER_BODY",
    "SAS_VISUAL_LEXICON",
    "SAS_VISUAL_TONES",
    "_NoSaberRedirect",
    "_SAFE_ID_SEGMENT_RE",
    "_SAS_DIGITS_HEX_RE",
    "_SaberHTTPError",
    "_SaberUnavailable",
    "_ct_str_eq",
    "_parse_port_value",
    "_saber_request",
    "_verify_sas_code_match",
    "build_sas_visual",
    "get_sas_lexicon_payload",
    "handle_edge_config",
    "handle_edge_status",
    "handle_nodes_diagnostics",
    "handle_nodes_sync",
    "handle_owner_nodes",
    "handle_pair_request",
    "handle_saber_request",
    "require_node_privilege",
]
