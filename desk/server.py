"""Development HTTP relay. Run behind an authenticated tunnel or TLS for remote workers."""
import argparse
from collections import OrderedDict
from contextlib import closing, nullcontext
from datetime import datetime, timezone
import hashlib
import importlib
import inspect
import ipaddress
import json
import math
import mimetypes
import os
import re
import signal
import sqlite3
import ssl
import threading
import time
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from . import activity, allowances, context_inspector, e2ee
from .community import Community
from .binding_proof import relay_public_key_info
from .enrollment import AGENT, PROFILE, identities
from .event_bus import EventBus, format_sse_event, register_bus, unregister_bus
from .fs_compat import atomic_replace, ensure_private_dir
from .member_registry import MemberRegistry, get_max_federated_nodes
from .net_bind import ExclusiveTCPServerMixin, is_supervised_process, service_port_lock
from .node_federation import (
    NodeFederationStore,
    build_local_hub_identity,
    handle_owner_nodes_request,
    handle_pair_rendezvous_request,
)
from .owner import owner_id as resolve_owner_id
from .pair_registry import registered
from .runtime import OwnerBusy
from .server_auth import (
    LOGIN_FAIL_WINDOW_SECONDS,
    LOGIN_MAX_FAILURES,
    MAX_SESSION_CACHE_ENTRIES,
    MAX_SESSIONS_PER_ACTOR,
    OWNER_SESSION_DAYS_DEFAULT,
    OWNER_SESSION_RENEW_INTERVAL,
    SESSION_CACHE_TTL_SECONDS,
    SESSION_SECONDS,
    RelayAuthMixin,
    _is_loopback_hostname,
    _is_tauri_origin,
    _load_saber_internal_token,
    _normalize_netloc,
    _owner_session_seconds,
    _session_hash,
    check_write_origin,
    is_valid_host_header,
)
from .server_routes_nodes import (
    DEFAULT_SABER_PORT,
    MAX_SABER_BODY,
    SAS_VISUAL_LEXICON,
    SAS_VISUAL_TONES,
    _NoSaberRedirect,
    _SAFE_ID_SEGMENT_RE,
    _SAS_DIGITS_HEX_RE,
    _SaberHTTPError,
    _SaberUnavailable,
    _ct_str_eq,
    _parse_port_value,
    _saber_request,
    _verify_sas_code_match,
    build_sas_visual,
    get_sas_lexicon_payload,
    handle_edge_config,
    handle_edge_status,
    handle_nodes_diagnostics,
    handle_nodes_sync,
    handle_owner_nodes,
    handle_pair_request,
    handle_saber_request,
    require_node_privilege,
)
from .server_routes_tasks import (
    GOVERNANCE_MERGE_OPTIONS,
    GOVERNANCE_POLICY_FILE,
    _UUID_RE,
    enrich_route_provenance,
    handle_collaborators_request,
    handle_governance_policy_request,
    handle_members_request,
    handle_roundtable_request,
    handoff_sse_actors,
    lookup_task_meta,
    publish_store_event,
    read_governance_policy,
    roundtable_sse_actors,
    task_sse_actors,
    validate_task_control_route,
    write_governance_policy,
)
from .store import Fault, Store, credential_revision, is_archived, timestamp

WEB = Path(__file__).resolve().parents[1] / "web"
STATIC = {"/": "index.html", "/app.js": "app.js", "/style.css": "style.css", "/mark.svg": "mark.svg"}
STATIC["/origin-inbox.js"] = "origin-inbox.js"
STATIC["/native-bridge.js"] = "native-bridge.js"
STATIC["/markdown.js"] = "markdown.js"
STATIC["/personal.js"] = "personal.js"
STATIC["/peer-links.js"] = "peer-links.js"
STATIC["/roundtable.js"] = "roundtable.js"
STATIC["/gateway-editor.js"] = "gateway-editor.js"
STATIC["/gateway-catalog.js"] = "gateway-catalog.js"
STATIC["/gateway-catalog.css"] = "gateway-catalog.css"
STATIC["/route-groups.css"] = "route-groups.css"
STATIC["/route-groups.js"] = "route-groups.js"
STATIC["/model-fingerprint.js"] = "model-fingerprint.js"
STATIC["/model-fingerprint.css"] = "model-fingerprint.css"
for _asset in (
    "catalog-ui.js", "extensions.js", "extensions.css", "extension-workspace.js", "extension-workspace.css",
    "connection-ports.js", "connection-ports.css", "workspace-data.js", "workspace-data.css", "artifacts.js",
    "external-mcp.js", "external-mcp.css", "extension-permissions.js",
    "link-status.js", "link-status.css",
    "nav-preferences.js", "nav-preferences.css",
):
    STATIC["/" + _asset] = _asset
STATIC["/gateway-whale.svg"] = "gateway-whale.svg"
STATIC["/gateway.js"] = "gateway.js"
STATIC["/saber.js"] = "saber.js"
STATIC["/saber-stage.js"] = "saber-stage.js"
STATIC["/saber-pet.js"] = "saber-pet.js"
STATIC["/composer-mascot.js"] = "composer-mascot.js"
STATIC["/saber-director.js"] = "saber-director.js"
STATIC["/starlight-rig.js"] = "starlight-rig.js"
STATIC["/live2d-bridge.js"] = "live2d-bridge.js"
STATIC["/saber-showcase"] = "saber-showcase.html"
STATIC["/saber-showcase.html"] = "saber-showcase.html"
STATIC["/saber-showcase.css"] = "saber-showcase.css"
STATIC["/saber-showcase.js"] = "saber-showcase.js"
STATIC["/dynamic-island.js"] = "dynamic-island.js"
STATIC["/allowances.js"] = "allowances.js"
STATIC["/partnerships.js"] = "partnerships.js"
STATIC["/partnerships.css"] = "partnerships.css"
STATIC["/agents.js"] = "agents.js"
STATIC["/v35-ui.css"] = "v35-ui.css"
STATIC["/v35-mascot.css"] = "v35-mascot.css"
STATIC["/qr-svg.js"] = "qr-svg.js"
# v3.5.0-rc2 decomposed frontend modules (zero-build static allowlist)
STATIC["/pairing-dialog.js"] = "pairing-dialog.js"
STATIC["/command-palette.js"] = "command-palette.js"
STATIC["/desktop-prefs-ui.js"] = "desktop-prefs-ui.js"
STATIC["/star-ring-canvas.js"] = "star-ring-canvas.js"
STATIC["/sanctuary-commander.js"] = "sanctuary-commander.js"
STATIC["/v36-roster-bar.css"] = "v36-roster-bar.css"
STATIC["/v36-roster-bar.js"] = "v36-roster-bar.js"
STATIC["/telemetry-rail.css"] = "telemetry-rail.css"
STATIC["/telemetry-rail.js"] = "telemetry-rail.js"
STATIC["/i18n.js"] = "i18n.js"
STATIC["/community.js"] = "community.js"
STATIC["/community.css"] = "community.css"
STATIC["/locales/en.json"] = "locales/en.json"
STATIC["/locales/zh-CN.json"] = "locales/zh-CN.json"
STATIC["/rig/saber-knight-rig.json"] = "rig/saber-knight-rig.json"
STATIC["/vendor/modern-normalize.css"] = "vendor/modern-normalize.css"
STATIC["/vendor/marked.umd.js"] = "vendor/marked.umd.js"
STATIC["/vendor/prism-core.js"] = "vendor/prism-core.js"
STATIC["/vendor/prism-clike.min.js"] = "vendor/prism-clike.min.js"
STATIC["/vendor/prism-javascript.min.js"] = "vendor/prism-javascript.min.js"
STATIC["/vendor/prism-typescript.min.js"] = "vendor/prism-typescript.min.js"
STATIC["/vendor/prism-python.min.js"] = "vendor/prism-python.min.js"
STATIC["/vendor/prism-bash.min.js"] = "vendor/prism-bash.min.js"
STATIC["/vendor/prism-json.min.js"] = "vendor/prism-json.min.js"
STATIC["/vendor/prism-css.min.js"] = "vendor/prism-css.min.js"
STATIC["/vendor/prism-diff.min.js"] = "vendor/prism-diff.min.js"
STATIC["/vendor/prism-avalon.css"] = "vendor/prism-avalon.css"
STATIC["/vendor/tabler-sprite.svg"] = "vendor/tabler-sprite.svg"
STATIC["/vendor/LICENSES.txt"] = "vendor/LICENSES.txt"

STATIC_MEDIA_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".mjs": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".webp": "image/webp",
    ".woff2": "font/woff2",
    ".ico": "image/x-icon",
    ".png": "image/png",
    ".txt": "text/plain; charset=utf-8",
}
CONTENT_SECURITY_POLICY = (
    "default-src 'self'; "
    "connect-src 'self' ipc: http://ipc.localhost; "
    "object-src 'none'; "
    "base-uri 'none'; "
    "frame-ancestors 'none'; "
    "form-action 'self'"
)
BRAND_ROOT = Path(__file__).resolve().parents[1] / "assets" / "brand" / "avalon"
APP_ICON_URL = "/brand/avalon.png"
BRAND_ASSETS = {
    APP_ICON_URL: ("identity/logo/avalon.png", "image/png"),
    "/brand/avalon-star.svg": ("identity/logo/avalon-star.svg", "image/svg+xml"),
    "/brand/chevron-dark.svg": ("identity/icons/chevron-dark.svg", "image/svg+xml"),
    "/brand/chevron-light.svg": ("identity/icons/chevron-light.svg", "image/svg+xml"),
    "/brand/fonts/InterVariable.woff2": ("fonts/InterVariable.woff2", "font/woff2"),
    "/brand/fonts/JetBrainsMono-Variable.woff2": ("fonts/JetBrainsMono-Variable.woff2", "font/woff2"),
    "/brand/asset-manifest.json": ("asset-manifest.json", "application/json; charset=utf-8"),
    "/brand/saber-knight-avatar.webp": ("characters/saber/saber-knight-avatar.webp", "image/webp"),
    "/brand/saber-knight-hero.webp": ("characters/saber/saber-knight-hero.webp", "image/webp"),
    "/brand/saber-knight-oath.webp": ("characters/saber/saber-knight-oath.webp", "image/webp"),
    "/brand/saber-knight-oath-avatar.webp": ("characters/saber/saber-knight-oath-avatar.webp", "image/webp"),
    "/brand/saber-penguin-companion.webp": ("characters/saber/saber-penguin-companion.webp", "image/webp"),
    "/brand/saber-traveler.webp": ("characters/saber/saber-traveler.webp", "image/webp"),
    "/brand/saber-scholar.webp": ("characters/saber/saber-scholar.webp", "image/webp"),
    "/brand/saber-explorer.webp": ("characters/saber/saber-explorer.webp", "image/webp"),
    "/brand/saber-poet.webp": ("characters/saber/saber-poet.webp", "image/webp"),
    "/brand/saber-knight-cutout.webp": ("characters/saber/saber-knight-cutout.webp", "image/webp"),
    "/brand/saber-scholar-cutout.webp": ("characters/saber/saber-scholar-cutout.webp", "image/webp"),
    "/brand/saber-traveler-cutout.webp": ("characters/saber/saber-traveler-cutout.webp", "image/webp"),
    "/brand/saber-explorer-cutout.webp": ("characters/saber/saber-explorer-cutout.webp", "image/webp"),
    "/brand/saber-poet-cutout.webp": ("characters/saber/saber-poet-cutout.webp", "image/webp"),
    "/brand/saber-knight-rig-atlas.webp": ("characters/saber/saber-knight-rig-atlas.webp", "image/webp"),
    "/brand/saber-knight-poses-atlas.webp": ("characters/saber/saber-knight-poses-atlas.webp", "image/webp"),
    "/brand/saber-knight-actions-atlas.webp": ("characters/saber/saber-knight-actions-atlas.webp", "image/webp"),
    "/brand/saber-penguin-rig-atlas.webp": ("characters/saber/saber-penguin-rig-atlas.webp", "image/webp"),
    "/brand/saber-knight-reference.webp": ("characters/saber/saber-knight-reference.webp", "image/webp"),
    "/brand/sanctuary-backdrop-knight.webp": ("scenes/sanctuary-backdrop-knight.webp", "image/webp"),
    "/brand/sanctuary-backdrop-orbital.webp": ("scenes/sanctuary-backdrop-orbital.webp", "image/webp"),
    "/brand/sanctuary-backdrop-poet.webp": ("scenes/sanctuary-backdrop-poet.webp", "image/webp"),
    "/brand/sanctuary-depth-knight.webp": ("scenes/sanctuary-depth-knight.webp", "image/webp"),
    "/brand/sanctuary-depth-orbital.webp": ("scenes/sanctuary-depth-orbital.webp", "image/webp"),
    "/brand/sanctuary-depth-poet.webp": ("scenes/sanctuary-depth-poet.webp", "image/webp"),
    "/brand/mascot/saber-mascot-knight.webp": ("mascot/saber-mascot-knight.webp", "image/webp"),
    "/brand/mascot/saber-mascot-knight-blink.webp": ("mascot/saber-mascot-knight-blink.webp", "image/webp"),
    "/brand/mascot/saber-mascot-knight-happy.webp": ("mascot/saber-mascot-knight-happy.webp", "image/webp"),
    "/brand/mascot/saber-mascot-knight-thinking.webp": ("mascot/saber-mascot-knight-thinking.webp", "image/webp"),
    "/brand/mascot/saber-mascot-scholar.webp": ("mascot/saber-mascot-scholar.webp", "image/webp"),
    "/brand/mascot/saber-mascot-scholar-blink.webp": ("mascot/saber-mascot-scholar-blink.webp", "image/webp"),
    "/brand/mascot/saber-mascot-scholar-happy.webp": ("mascot/saber-mascot-scholar-happy.webp", "image/webp"),
    "/brand/mascot/saber-mascot-scholar-thinking.webp": ("mascot/saber-mascot-scholar-thinking.webp", "image/webp"),
    "/brand/mascot/saber-mascot-traveler.webp": ("mascot/saber-mascot-traveler.webp", "image/webp"),
    "/brand/mascot/saber-mascot-traveler-blink.webp": ("mascot/saber-mascot-traveler-blink.webp", "image/webp"),
    "/brand/mascot/saber-mascot-traveler-happy.webp": ("mascot/saber-mascot-traveler-happy.webp", "image/webp"),
    "/brand/mascot/saber-mascot-traveler-thinking.webp": ("mascot/saber-mascot-traveler-thinking.webp", "image/webp"),
    "/brand/mascot/saber-mascot-explorer.webp": ("mascot/saber-mascot-explorer.webp", "image/webp"),
    "/brand/mascot/saber-mascot-explorer-blink.webp": ("mascot/saber-mascot-explorer-blink.webp", "image/webp"),
    "/brand/mascot/saber-mascot-explorer-happy.webp": ("mascot/saber-mascot-explorer-happy.webp", "image/webp"),
    "/brand/mascot/saber-mascot-explorer-thinking.webp": ("mascot/saber-mascot-explorer-thinking.webp", "image/webp"),
    "/brand/mascot/saber-mascot-poet.webp": ("mascot/saber-mascot-poet.webp", "image/webp"),
    "/brand/mascot/saber-mascot-poet-blink.webp": ("mascot/saber-mascot-poet-blink.webp", "image/webp"),
    "/brand/mascot/saber-mascot-poet-happy.webp": ("mascot/saber-mascot-poet-happy.webp", "image/webp"),
    "/brand/mascot/saber-mascot-poet-thinking.webp": ("mascot/saber-mascot-poet-thinking.webp", "image/webp"),
    "/brand/mascot/saber-mascot-paws.webp": ("mascot/saber-mascot-paws.webp", "image/webp"),
    "/brand/mascot/saber-mascot-paws-scholar.webp": ("mascot/saber-mascot-paws-scholar.webp", "image/webp"),
    "/brand/mascot/saber-mascot-paws-traveler.webp": ("mascot/saber-mascot-paws-traveler.webp", "image/webp"),
    "/brand/mascot/saber-mascot-paws-explorer.webp": ("mascot/saber-mascot-paws-explorer.webp", "image/webp"),
    "/brand/mascot/saber-mascot-paws-poet.webp": ("mascot/saber-mascot-paws-poet.webp", "image/webp"),
}
MASCOT_V35_ROUTE_RE = re.compile(
    r"^/brand/mascot/(saber-mascot-(?:(?:knight|scholar|traveler|explorer|poet)(?:-(?:blink|happy|thinking))?|paws(?:-(?:scholar|traveler|explorer|poet))?)\.webp)$"
)
BRAND_CACHE_CONTROL = "public, max-age=3600, must-revalidate"
LIVE2D_PREFIX = "/brand/live2d/"
LIVE2D_MEDIA_TYPES = {
    ".json": "application/json; charset=utf-8",
    ".moc3": "application/octet-stream",
    ".png": "image/png",
    ".webp": "image/webp",
    ".atlas": "text/plain; charset=utf-8",
    ".skel": "application/octet-stream",
}
LIVE2D_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
MAX_LIVE2D_BYTES = 16 * 1024 * 1024
MAX_UNAUTH_BODY = 16 * 1024
MAX_BODY = 64 * 1024
MAX_ROUNDTABLE_LARGE_BODY = int(2.5 * 1024 * 1024)
_ROUNDTABLE_LARGE_BODY_RE = re.compile(r"^/api/roundtables/[a-f0-9-]{8,64}/(?:turns|cards)$")
SSE_TOPIC_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._:*\-]{0,63}$")


def _compute_etag(raw: bytes) -> str:
    return f'"{hashlib.sha256(raw).hexdigest()[:16]}"'


def _if_none_match_matches(header_value: str | None, etag: str) -> bool:
    if not header_value:
        return False
    target = etag.strip()
    if target.startswith("W/"):
        target = target[2:].strip()
    for part in header_value.split(","):
        token = part.strip()
        if not token:
            continue
        if token == "*":
            return True
        if token.startswith("W/"):
            token = token[2:].strip()
        if token == target:
            return True
    return False


def resolve_brand_asset_path(path: str, brand_root: Path | None = None):
    """Resolve a `/brand/*` asset path against static BRAND_ASSETS and v3.5 mascot allowlist."""
    eff_brand = Path(brand_root) if brand_root is not None else BRAND_ROOT
    if path in BRAND_ASSETS:
        rel, media = BRAND_ASSETS[path]
        return eff_brand / rel, media
    match = MASCOT_V35_ROUTE_RE.fullmatch(path)
    if match:
        fname = match.group(1)
        return eff_brand / "mascot" / fname, "image/webp"
    return None


def _reject_json_constant(value: str):
    raise ValueError(f"invalid JSON constant: {value}")


def _parse_json_float_strict(value: str) -> float:
    parsed = float(value)
    if not math.isfinite(parsed):
        raise ValueError(f"non-finite JSON float: {value}")
    return parsed


def parse_live2d_subpath(path):
    """Validate an allowlisted /brand/live2d/* relative path and return (parts, media) or None."""
    if not isinstance(path, str) or not path.startswith(LIVE2D_PREFIX):
        return None
    raw_rel = path[len(LIVE2D_PREFIX):]
    if not raw_rel or "\\" in raw_rel or "\x00" in raw_rel or "%" in raw_rel:
        return None
    parts = raw_rel.split("/")
    if not (1 <= len(parts) <= 6):
        return None
    for seg in parts:
        if seg in {"", ".", ".."} or not LIVE2D_SEGMENT_RE.fullmatch(seg):
            return None
    media = LIVE2D_MEDIA_TYPES.get(Path(parts[-1]).suffix.lower())
    if not media:
        return None
    return tuple(parts), media


def is_allowed_live2d_path(path):
    """Return True when path is a syntactically valid allowlisted /brand/live2d/* asset."""
    return parse_live2d_subpath(path) is not None


def resolve_live2d_asset(path, brand_root=None):
    """Resolve an allowlisted /brand/live2d/* file under assets/brand/avalon/live2d/ safely."""
    parsed = parse_live2d_subpath(path)
    if parsed is None:
        return None
    parts, media = parsed
    root_dir = (Path(brand_root) if brand_root is not None else BRAND_ROOT) / "live2d"
    if root_dir.is_symlink() or not root_dir.is_dir():
        return None
    root_resolved = root_dir.resolve()
    current = root_dir
    for seg in parts:
        current = current / seg
        if current.is_symlink():
            return None
    if not current.is_file():
        return None
    try:
        resolved = current.resolve()
        if not resolved.is_relative_to(root_resolved):
            return None
        if resolved.stat().st_size > MAX_LIVE2D_BYTES:
            return None
    except OSError:
        return None
    return resolved, media


def _is_available_file(path: Path) -> bool:
    try:
        return (not path.is_symlink()) and path.is_file()
    except OSError:
        return False


_MINIMAL_STAR_AVATAR_SVG = b'<svg xmlns="http://www.w3.org/2000/svg" width="64" height="64" viewBox="0 0 64 64" role="img" aria-label="Handoff">\n  <rect width="64" height="64" rx="15" fill="#17283c"/>\n  <g fill="none" stroke-linecap="round" stroke-width="6">\n    <path stroke="#68d7cb" d="M17 23h29"/>\n    <path stroke="#edf6ff" d="M18 41h29"/>\n  </g>\n  <circle fill="#68d7cb" cx="46" cy="23" r="7"/>\n  <circle fill="#edf6ff" cx="18" cy="41" r="7"/>\n</svg>\n'
_MINIMAL_STAR_MASCOT_SVG = _MINIMAL_STAR_AVATAR_SVG
_MINIMAL_STAR_SCENE_SVG = (
    b'<svg xmlns="http://www.w3.org/2000/svg" width="640" height="360" viewBox="0 0 640 360">'
    b'<rect width="640" height="360" fill="#17283c"/></svg>'
)


def _app_icon(path: Path) -> tuple[bytes, str]:
    """Keep the login page and favicon usable in builds without the project logo."""
    fallback = _MINIMAL_STAR_AVATAR_SVG, "image/svg+xml"
    if os.environ.get("AVALON_FOSS_BRAND", "").strip().lower() in {"1", "true", "yes", "on"}:
        return fallback
    try:
        if not _is_available_file(path) or path.resolve() != path.absolute():
            return fallback
        if path.stat().st_size > 8 * 1024 * 1024:
            return fallback
        raw = path.read_bytes()
    except (OSError, RuntimeError):
        return fallback
    # The shared desktop master is a square 1024 px RGB or RGBA PNG.
    if (
        len(raw) < 45
        or not raw.startswith(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")
        or int.from_bytes(raw[16:20], "big") != 1024
        or int.from_bytes(raw[20:24], "big") != 1024
        or raw[25] not in (2, 6)
        or not raw.endswith(b"IEND\xaeB\x60\x82")
    ):
        return fallback
    return raw, "image/png"


def brand_assets_mode(brand_root=None) -> str:
    """Return active brand assets mode ('minimal' for open-source neutral build, else 'full')."""
    raw = os.environ.get("AVALON_BRAND_ASSETS", "").strip().lower()
    if raw in {"minimal", "full"}:
        return raw
    root = Path(brand_root) if brand_root is not None else BRAND_ROOT
    return "minimal" if (root / "community-edition.json").is_file() else "full"


def minimal_brand_fallback(path: str) -> tuple[bytes, str] | None:
    """Return a neutral SVG fallback for allowlisted /brand/* assets in minimal mode."""
    if path not in BRAND_ASSETS and not MASCOT_V35_ROUTE_RE.fullmatch(path):
        return None
    if path.endswith(".webp"):
        if "sanctuary-backdrop-" in path or "sanctuary-depth-" in path:
            return _MINIMAL_STAR_SCENE_SVG, "image/svg+xml"
        if path.startswith("/brand/mascot/"):
            return _MINIMAL_STAR_MASCOT_SVG, "image/svg+xml"
        return _MINIMAL_STAR_AVATAR_SVG, "image/svg+xml"
    if path == "/brand/avalon-star.svg":
        return _MINIMAL_STAR_AVATAR_SVG, "image/svg+xml"
    return None


def render_brand_asset_manifest(brand_root=None, web_root=None) -> bytes:
    """Read asset-manifest.json and dynamically inject `'available': bool` and `brand_assets_mode`."""
    eff_brand = Path(brand_root) if brand_root is not None else BRAND_ROOT
    eff_web = Path(web_root) if web_root is not None else WEB
    mode = brand_assets_mode(eff_brand)
    manifest_file = eff_brand / "asset-manifest.json"
    if manifest_file.is_symlink() or not manifest_file.is_file():
        if mode == "minimal":
            minimal_doc = {
                "brand": "Avalon",
                "brand_assets_mode": "minimal",
                "symbols": [],
                "typography_assets": [],
                "character_assets": [],
                "scene_assets": [],
                "mascot_assets": [],
            }
            return json.dumps(minimal_doc, ensure_ascii=False, indent=2).encode("utf-8")
        raise FileNotFoundError(manifest_file)
    raw = manifest_file.read_bytes()
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return raw
    if not isinstance(doc, dict):
        return raw
    doc["brand_assets_mode"] = mode

    def _url_available(url: str) -> bool:
        clean = str(url or "").strip()
        if mode == "minimal" and minimal_brand_fallback(clean) is not None:
            return True
        resolved_brand = resolve_brand_asset_path(clean, brand_root=eff_brand)
        if resolved_brand is not None:
            return _is_available_file(resolved_brand[0])
        if clean in STATIC:
            return _is_available_file(eff_web / STATIC[clean])
        if clean.startswith(LIVE2D_PREFIX):
            return resolve_live2d_asset(clean, brand_root=eff_brand) is not None
        return False

    def _entry_available(entry: dict) -> bool:
        web_url = str(entry.get("web_url") or "").strip()
        if mode == "minimal" and minimal_brand_fallback(web_url) is not None:
            return True
        if (
            resolve_brand_asset_path(web_url, brand_root=eff_brand) is not None
            or web_url in STATIC
            or web_url.startswith(LIVE2D_PREFIX)
        ):
            return _url_available(web_url)
        rel = str(entry.get("path") or "").strip()
        if rel.startswith("assets/brand/avalon/"):
            return _is_available_file(eff_brand / rel.removeprefix("assets/brand/avalon/"))
        if rel.startswith("web/"):
            return _is_available_file(eff_web / rel.removeprefix("web/"))
        return False

    for section in ("symbols", "typography_assets", "character_assets", "scene_assets", "mascot_assets", "mascot"):
        items = doc.get(section)
        if not isinstance(items, list):
            continue
        for item in items:
            if isinstance(item, dict):
                item["available"] = _entry_available(item)
                if mode == "minimal" and section in ("character_assets", "scene_assets", "mascot_assets", "mascot"):
                    item["minimal_fallback"] = True
                depth_url = str(item.get("depth_url") or "").strip()
                if depth_url:
                    item["depth_available"] = _url_available(depth_url)

    pipeline = doc.get("avatar_pipeline")
    if isinstance(pipeline, dict) and isinstance(pipeline.get("backends"), list):
        for backend in pipeline["backends"]:
            if not isinstance(backend, dict):
                continue
            default_manifest = str(backend.get("default_manifest") or "").strip()
            if default_manifest.startswith(LIVE2D_PREFIX):
                backend["available"] = False if mode == "minimal" else (
                    resolve_live2d_asset(default_manifest, brand_root=eff_brand) is not None
                )

    return json.dumps(doc, ensure_ascii=False, indent=2).encode("utf-8")


class Relay(ExclusiveTCPServerMixin, RelayAuthMixin, ThreadingHTTPServer):
    daemon_threads = True
    allow_windows_setup = True
    request_queue_size = 128

    def __init__(
        self,
        address,
        state,
        lease_seconds=30,
        *,
        enable_peer_runtime=None,
        peer_port=None,
        enable_udp_discovery=None,
        trust_proxy_loopback=None,
        trusted_proxies=None,
    ):
        state = Path(state)
        self.state = state
        self._bind_host = str(address[0]) if isinstance(address, (tuple, list)) and address else ""
        self._trusted_proxies = self._build_trusted_proxies(trust_proxy_loopback, trusted_proxies)
        self.identities = identities(state)
        self._identities_mtime_ns = self._read_identities_mtime_ns()
        self.worker_only = False
        self.lan_seen_path = state / PROFILE / "last_seen"
        self.store = Store(str(state / "central.sqlite"), self.identities, lease_seconds=lease_seconds)
        self.store.pair_database = state / "pairing" / "registry.sqlite"
        # Fine-grained in-memory locks ONLY (never wrap SQLite or filesystem I/O inside these locks).
        self.lock = threading.Lock()
        self._sessions_lock = threading.Lock()
        self._presence_lock = threading.Lock()
        self._login_lock = threading.Lock()
        self._paired_cache_lock = threading.Lock()
        self.sessions = OrderedDict()
        self.community = Community()
        self._session_rev_version = 0
        self._actor_rev_version = {}
        self._login_failures = {}
        self._paired_cache = (None, 0.0, {})
        self.prune_expired_sessions()
        self.seen = {}
        self.last_presence_write = float("-inf")
        self._stop_event = threading.Event()
        self.event_bus = EventBus()
        register_bus(self.event_bus)
        self.store.event_bus = self.event_bus
        self.member_registry = MemberRegistry(state / "central.sqlite", state_dir=self.state)
        self.allowances = allowances.AllowancesEngine(self.state)
        self.node_federation = NodeFederationStore(state / "central.sqlite", state_dir=self.state)
        self._sync_engine_lock = threading.Lock()
        self.sync_engine = None
        self._peer_lock = threading.Lock()
        self._disable_lan_peer = os.environ.get("AVALON_DISABLE_LAN_PEER", "").strip().lower() in {"1", "true", "yes"}
        self.peer_server = None
        self.lan_discovery = None
        self.rendezvous_worker = None
        self.node_transport = None
        self._peer_runtime_enabled = False
        is_main_relay = type(self) is Relay
        if is_main_relay:
            from .peer_transport import NodeTransport

            self.node_transport = NodeTransport(self)
            self._peer_runtime_enabled = (
                bool(enable_peer_runtime)
                if enable_peer_runtime is not None
                else bool(address[1] != 0)
            )
            if hasattr(self.store, "set_sync_hook"):
                self.store.set_sync_hook(self._on_store_sync_mutation)
        super().__init__(address, Handler)
        self._origin_watcher = None
        self._origin_active = None
        if is_main_relay and os.name == "nt" and _is_loopback_hostname(self._bind_host):
            try:
                from .pages_origin import watch_inbox
                from .pages_workbench import ActiveChecks
                root = Path(self.state).absolute() / "origin-return-v1"
                if (root / "active-checks-v1").is_file():
                    self._origin_active = ActiveChecks(root, self.event_bus, self._stop_event)
                self._origin_watcher = watch_inbox(root, self.event_bus, self._stop_event, self._origin_active)
            except (OSError, ImportError, AttributeError):
                pass  # An unsupported desktop signal must never prevent the relay from starting.
        if is_main_relay and self._peer_runtime_enabled:
            self._start_peer_runtime(peer_port=peer_port, enable_udp_discovery=enable_udp_discovery)

    def _build_trusted_proxies(self, trust_proxy_loopback=None, trusted_proxies=None) -> frozenset[str]:
        """Compute the explicit allowlist of reverse-proxy client IPs allowed to assert X-Forwarded-Proto."""
        ips: set[str] = set()
        raw_list = []
        if trusted_proxies is not None:
            raw_list.extend(trusted_proxies if isinstance(trusted_proxies, (list, tuple, set, frozenset)) else [trusted_proxies])
        env_proxies = os.environ.get("AVALON_TRUSTED_PROXIES", "").strip()
        if env_proxies:
            raw_list.extend(part.strip() for part in env_proxies.split(",") if part.strip())
        for item in raw_list:
            try:
                ip_obj = ipaddress.ip_address(str(item).strip().strip("[]"))
                if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
                    ip_obj = ip_obj.ipv4_mapped
                ips.add(str(ip_obj))
            except ValueError:
                continue

        if trust_proxy_loopback is None:
            env_loop = os.environ.get("AVALON_TRUST_PROXY_LOOPBACK", "").strip().lower()
            if env_loop in {"1", "true", "yes"}:
                allow_loopback_proxy = True
            elif env_loop in {"0", "false", "no"}:
                allow_loopback_proxy = False
            else:
                # Only trust loopback reverse proxies by default when the relay itself binds loopback.
                allow_loopback_proxy = _is_loopback_hostname(self._bind_host)
        else:
            allow_loopback_proxy = bool(trust_proxy_loopback)

        if allow_loopback_proxy:
            ips.update({"127.0.0.1", "::1"})
        return frozenset(ips)

    def _on_store_sync_mutation(self, op: dict) -> None:
        """Forward committed Store thread/message mutations into Local-First sync_op_log safely."""
        if self.worker_only or self._stop_event.is_set() or not isinstance(op, dict):
            return
        try:
            engine = self.get_sync_engine()
            if engine is None or not hasattr(engine, "record_local_op"):
                return
            engine.record_local_op(
                entity_type=str(op.get("entity_type") or ""),
                entity_id=str(op.get("entity_id") or ""),
                op_kind=str(op.get("op_kind") or "upsert"),
                payload=op.get("payload") if isinstance(op.get("payload"), dict) else {},
                scope=str(op.get("scope") or "owner_full"),
                room_id=str(op.get("room_id") or ""),
            )
        except Exception:
            # Never fail or block the primary SQLite business write.
            pass

    def _resolve_local_node_id(self) -> str | None:
        try:
            local_node = build_local_hub_identity(self)
            if local_node and getattr(local_node, "node_id", None):
                val = str(local_node.node_id).strip()
                if val:
                    return val
        except Exception:
            pass
        explicit = getattr(self, "node_id", None)
        if isinstance(explicit, str) and explicit.strip():
            return explicit.strip()
        return None

    def get_sync_engine(self):
        """Lazily import and instantiate `desk.sync_engine.SyncEngine` with real local_node_id, event_bus & store."""
        existing = getattr(self, "sync_engine", None)
        if existing is not None:
            return existing
        with self._sync_engine_lock:
            existing = getattr(self, "sync_engine", None)
            if existing is not None:
                return existing
            try:
                mod = importlib.import_module(".sync_engine", __package__)
            except ImportError:
                return None
            engine_cls = getattr(mod, "SyncEngine", None)
            if engine_cls is None:
                return None
            candidate_kwargs = {
                "federation_store": self.node_federation,
                "peer_transport": self.node_transport,
                "local_node_id": self._resolve_local_node_id(),
                "event_bus": self.event_bus,
                "store": self.store,
            }
            kwargs = {}
            try:
                sig = inspect.signature(engine_cls.__init__)
                has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
                for k, v in candidate_kwargs.items():
                    if has_varkw or k in sig.parameters:
                        kwargs[k] = v
            except (TypeError, ValueError):
                kwargs = {
                    "federation_store": self.node_federation,
                    "peer_transport": self.node_transport,
                }
            engine = engine_cls(self.state, **kwargs)
            self.sync_engine = engine
            return engine

    def _local_peer_identity_summary(self):
        local_node = build_local_hub_identity(self)
        ed_pub = ""
        if e2ee.crypto_available():
            try:
                ed_pub = e2ee.identity_public_hex(e2ee.load_or_create_identity_key(self.state, create=True))
            except Exception:
                ed_pub = ""
        return {"node_id": local_node.node_id, "ed25519_pub": ed_pub}

    def _on_peer_envelope(self, from_node_id, plaintext, raw_envelope, source_transport, peer_ip, allow_inline_reply):
        from .peer_transport import handle_incoming_envelope

        return handle_incoming_envelope(
            self,
            from_node_id,
            plaintext,
            raw_envelope,
            source_transport=source_transport,
            peer_ip=peer_ip,
            allow_inline_reply=allow_inline_reply,
        )

    def _on_rendezvous_message(self, from_node_id, plaintext, raw_envelope):
        from .peer_transport import handle_incoming_envelope

        handle_incoming_envelope(
            self,
            from_node_id,
            plaintext,
            raw_envelope,
            source_transport="e2ee_relay",
            allow_inline_reply=False,
        )

    def _start_peer_server_locked(self, *, bind_host, bind_port):
        from .peer_transport import PeerEndpointServer

        try:
            srv = PeerEndpointServer(
                (bind_host, int(bind_port)),
                state_dir=self.state,
                local_identity_fn=self._local_peer_identity_summary,
                envelope_handler=self._on_peer_envelope,
            )
            srv.start_background()
            self.peer_server = srv
            return srv
        except OSError:
            if int(bind_port) != 0:
                try:
                    srv = PeerEndpointServer(
                        ("127.0.0.1", 0),
                        state_dir=self.state,
                        local_identity_fn=self._local_peer_identity_summary,
                        envelope_handler=self._on_peer_envelope,
                    )
                    srv.start_background()
                    self.peer_server = srv
                    return srv
                except OSError:
                    return None
            return None

    def ensure_peer_server(self):
        """Lazily start an ephemeral loopback PeerEndpointServer when direct pairing is invoked."""
        if type(self) is not Relay or self._disable_lan_peer:
            return None
        with self._peer_lock:
            if self.peer_server is not None and self.peer_server.running:
                return self.peer_server
            return self._start_peer_server_locked(bind_host="127.0.0.1", bind_port=0)

    def _start_peer_runtime(self, *, peer_port=None, enable_udp_discovery=None):
        from .node_federation import default_peer_port
        from .peer_transport import DEFAULT_UDP_DISCOVERY_PORT, LanDiscoveryService

        with self._peer_lock:
            if not self._disable_lan_peer:
                eff_port = default_peer_port() if peer_port is None else int(peer_port)
                bind_host = "127.0.0.1" if eff_port == 0 else "0.0.0.0"
                self._start_peer_server_locked(bind_host=bind_host, bind_port=eff_port)
                want_udp = (eff_port != 0) if enable_udp_discovery is None else bool(enable_udp_discovery)
                if want_udp and self.peer_server is not None:
                    udp_port = int(getattr(self, "lan_discovery_bind_port", DEFAULT_UDP_DISCOVERY_PORT))
                    udp_host = "127.0.0.1" if eff_port == 0 else "0.0.0.0"
                    disc = LanDiscoveryService(
                        port=udp_port,
                        bind_host=udp_host,
                        node_id_fn=lambda: build_local_hub_identity(self).node_id,
                        peer_port_fn=lambda: self.peer_server.server_port if self.peer_server else 0,
                        pair_open_fn=lambda: bool(self.peer_server and self.peer_server.rooms.has_active_waiting_room()),
                    )
                    disc.start()
                    self.lan_discovery = disc
            if self.node_transport is not None:
                self.node_transport.start_heartbeat_loop()
        self.sync_rendezvous_worker()
        try:
            sync_eng = self.get_sync_engine()
            if sync_eng is not None and hasattr(sync_eng, "start_background_loop"):
                sync_eng.start_background_loop()
        except Exception:
            pass

    def sync_rendezvous_worker(self):
        """Hot-start, hot-reload, or stop RendezvousWorker to match persisted edge-config.json."""
        if type(self) is not Relay or not self._peer_runtime_enabled:
            return
        edge_client = importlib.import_module(".edge_client", __package__)
        cfg = edge_client.read_edge_config(self.state)
        target_url = str(cfg.get("rendezvous_url") or "").strip() if cfg.get("enabled") else ""

        with self._peer_lock:
            current = self.rendezvous_worker
            if current is not None:
                if target_url and current.rendezvous_url == target_url and current.is_running:
                    return
                try:
                    current.stop(timeout=2.0)
                except Exception:
                    pass
                self.rendezvous_worker = None

            if not target_url or not e2ee.crypto_available():
                return

            local_node = build_local_hub_identity(self)
            poll_wait = float(getattr(self, "_rendezvous_poll_wait", 10.0))
            try:
                worker = edge_client.RendezvousWorker(
                    rendezvous_url=target_url,
                    node_id=local_node.node_id,
                    state=self.state,
                    display_name=local_node.display_name,
                    form_id=local_node.form_id,
                    role_title=local_node.role_title,
                    visual_preset=local_node.visual_preset,
                    persona_meta=local_node.persona_meta,
                    poll_wait=poll_wait,
                    message_handler=self._on_rendezvous_message,
                    endpoints_provider=(
                        self.node_transport._local_candidate_endpoints
                        if self.node_transport is not None
                        else None
                    ),
                    ca_file=getattr(self, "rendezvous_ca_file", None),
                )
                worker.start()
                self.rendezvous_worker = worker
            except Exception:
                self.rendezvous_worker = None

    def _stop_peer_runtime(self):
        sync_eng = getattr(self, "sync_engine", None)
        if sync_eng is not None and hasattr(sync_eng, "stop_background_loop"):
            try:
                sync_eng.stop_background_loop()
            except Exception:
                pass
        with self._peer_lock:
            worker = self.rendezvous_worker
            self.rendezvous_worker = None
            disc = self.lan_discovery
            self.lan_discovery = None
            peer_srv = self.peer_server
            self.peer_server = None
        if worker is not None:
            try:
                worker.stop(timeout=2.0)
            except Exception:
                pass
        if self.node_transport is not None:
            try:
                self.node_transport.stop_heartbeat_loop(timeout=2.0)
            except Exception:
                pass
        if disc is not None:
            try:
                disc.stop(timeout=2.0)
            except Exception:
                pass
        if peer_srv is not None:
            try:
                peer_srv.stop_background(timeout=2.0)
            except Exception:
                pass

    def _stop_managed_gateway(self):
        try:
            from . import gateway_bridge

            gateway_bridge.stop_managed_for_server(self)
        except Exception:
            pass

    def shutdown(self):
        self._stop_event.set()
        self._stop_managed_gateway()
        self._stop_peer_runtime()
        self.event_bus.close()
        super().shutdown()

    def service_actions(self):
        super().service_actions()
        self.community.prune()

    def server_close(self):
        self._stop_event.set()
        watcher = getattr(self, "_origin_watcher", None)
        if watcher and watcher.is_alive():
            from .pages_origin import notify_inbox
            notify_inbox(Path(self.state).absolute() / "origin-return-v1")
            watcher.join(timeout=1)
        if getattr(self, "community", None):
            self.community.close()
        self._stop_managed_gateway()
        self._stop_peer_runtime()
        self.event_bus.close()
        unregister_bus(self.event_bus)
        super().server_close()

    def members(self, actor):
        actor_ident = self.identities.get(actor) or {}
        if self.store.is_collaborator(actor) or actor_ident.get("member_kind") == "byoa_agent":
            co_actors = {actor}
            try:
                with closing(self.store._connect()) as db:
                    cols = {r[1] for r in db.execute("PRAGMA table_info(roundtable_participants)")}
                    if cols:
                        if "status" in cols:
                            rows = db.execute(
                                """SELECT DISTINCT p2.actor
                                   FROM roundtable_participants p1
                                   JOIN roundtable_participants p2
                                     ON p2.roundtable_id = p1.roundtable_id
                                   WHERE p1.actor = ?
                                     AND p1.status = 'active'
                                     AND p2.status = 'active'""",
                                (actor,),
                            ).fetchall()
                        else:
                            rows = db.execute(
                                """SELECT DISTINCT p2.actor
                                   FROM roundtable_participants p1
                                   JOIN roundtable_participants p2
                                     ON p2.roundtable_id = p1.roundtable_id
                                   WHERE p1.actor = ?""",
                                (actor,),
                            ).fetchall()
                        for r in rows:
                            if r["actor"]:
                                co_actors.add(r["actor"])
            except sqlite3.OperationalError:
                pass
            with self.lock:
                out = []
                for key, val in self.identities.items():
                    if key not in co_actors or is_archived(val):
                        continue
                    member_kind = val.get("member_kind") or (
                        "owner"
                        if key == self.store.owner_id
                        else ("human" if val.get("role") == "user" else "host_agent")
                    )
                    out.append({
                        "id": key,
                        "name": val.get("name", key),
                        "location": val.get("location", ""),
                        "role": val.get("role", "agent"),
                        "member_kind": member_kind,
                        "principal_actor": val.get("principal_actor"),
                    })
                return out

        scopes = set(self.identities[actor]["scopes"])
        now = time.monotonic()
        try:
            lan_recent = time.time() - self.lan_seen_path.stat().st_mtime < 45
        except OSError:
            lan_recent = False
        with closing(self.store._connect()) as db:
            revoked = set(map(tuple, db.execute("SELECT actor,revision FROM persona_revocations")))

        def grant_status(key, member):
            if member.get("pairing_status"):
                return member["pairing_status"]
            revision = credential_revision(key, member)
            if (key, revision) in revoked or (member.get("lan_revoked_path") and Path(member["lan_revoked_path"]).exists()):
                return "revoked"
            if "lan_deadline" in member and member["lan_deadline"] <= time.time():
                return "expired"
            return "active" if revision else "unconnected"

        is_owner = actor == self.store.owner_id and not self.worker_only
        can_manage_windows = not self.worker_only and self.allow_windows_setup and actor == self.store.owner_id
        if can_manage_windows:
            from .windows_package import release_exists
        with self.lock:
            identities_items = list(self.identities.items())
            identities_copy = dict(identities_items)
        with self._presence_lock:
            seen_snapshot = dict(self.seen)
        reg_map = self.member_registry.by_id(identities_map=identities_copy)
        out = []
        for key, val in identities_items:
            is_room_member = val.get("member_kind") in {"collaborator", "byoa_agent"}
            if is_archived(val) or (not scopes.intersection(val["scopes"]) and not (is_owner and is_room_member)):
                continue
            reg_item = reg_map.get(key)
            item = {
                "id": key, "name": val["name"], "location": val["location"], "role": val["role"],
                "scopes": sorted(scopes.intersection(val["scopes"])),
                **({"member_kind": val["member_kind"]} if val.get("member_kind") else {}),
                **({"principal_actor": val["principal_actor"]} if val.get("principal_actor") else {}),
                **({"coordinator": True} if val.get("coordinator") else {}),
                **({"source": val["source"]} if val.get("source") else {}),
                **({"adapter": val["adapter"]} if val.get("adapter") else {}),
                **({"grant_status": grant_status(key, val)} if val["role"] == "agent" else {}),
                "task_bound": bool(val.get("bound_task") or val.get("pairing_policy") == "single"),
                **{k: val[k] for k in ("pairing_policy", "pairing_status") if k in val},
                **({"last_seen": val.get("last_seen")} if val.get("pairing_status") else {}),
                **({"windows_receiver": True} if can_manage_windows and val.get("pairing_status") == "paired"
                   and val.get("pairing_policy") == "follow-owner" and release_exists(self.state, key) else {}),
                "recent": (val.get("recent", False) if val.get("pairing_status") else
                           (key == AGENT and lan_recent) or now - seen_snapshot.get(key, float("-inf")) < 45),
            }
            if reg_item and val["role"] == "agent":
                item.update({
                    "display_name": reg_item["display_name"],
                    "role_title": reg_item["role_title"],
                    "persona_prompt": reg_item["persona_prompt"],
                    "capabilities": reg_item["capabilities"],
                    "visual_preset": reg_item["visual_preset"],
                    "accent_tone": reg_item["accent_tone"],
                    "execution_mode": reg_item["execution_mode"],
                    "is_custom": reg_item["is_custom"],
                    "node_id": reg_item.get("node_id"),
                })
            out.append(item)
        return out


class Handler(BaseHTTPRequestHandler):
    server_version = "RelayDesk/0.1"
    sys_version = ""
    timeout = 10

    def log_message(self, fmt, *args):
        pass  # Request bodies, identities and thread IDs are never written to access logs.

    def send_error(self, code, message=None, explain=None):
        """Return structured JSON errors instead of stdlib HTML pages leaking server details."""
        try:
            self.reply(int(code), {"error": str(message or f"HTTP {code}")})
        except (ConnectionError, TimeoutError, OSError):
            pass

    def _is_https_request(self) -> bool:
        if isinstance(getattr(self, "connection", None), ssl.SSLSocket):
            return True
        if getattr(self.server, "authority", ""):
            return True
        if os.environ.get("AVALON_COOKIE_SECURE", "").strip().lower() in {"1", "true", "yes"}:
            return True
        # Never trust client-controllable Origin headers.
        # Only honor X-Forwarded-Proto when the immediate peer IP is in the controlled trusted-proxy allowlist.
        trusted_proxies = getattr(self.server, "_trusted_proxies", frozenset())
        if not trusted_proxies:
            return False
        client_addr = getattr(self, "client_address", None)
        client_ip_raw = str(client_addr[0]).strip().strip("[]") if client_addr and len(client_addr) >= 1 else ""
        try:
            peer_ip = ipaddress.ip_address(client_ip_raw)
            if isinstance(peer_ip, ipaddress.IPv6Address) and peer_ip.ipv4_mapped is not None:
                peer_ip = peer_ip.ipv4_mapped
            normalized_peer = str(peer_ip)
        except ValueError:
            return False
        if normalized_peer not in trusted_proxies:
            return False
        fwd_headers = self.headers.get_all("X-Forwarded-Proto") or []
        if len(fwd_headers) != 1:
            return False
        # Inspect the rightmost hop appended by the trusted local reverse proxy (defeats leftmost client spoofing).
        hops = [part.strip().lower() for part in fwd_headers[0].split(",") if part.strip()]
        return bool(hops) and hops[-1] == "https"

    def _format_session_cookie(self, session, max_age, *, force_secure=False):
        cookie = f"relay_session={session}; HttpOnly; SameSite=Strict; Path=/; Max-Age={int(max_age)}"
        if force_secure or self._is_https_request():
            cookie += "; Secure"
        return cookie

    def reply(
        self,
        status,
        body,
        media="application/json; charset=utf-8",
        cookie=None,
        cache_control="no-store",
        extra_headers=None,
    ):
        if not isinstance(body, bytes):
            body = json.dumps(body, ensure_ascii=False).encode()
        if cookie is None and status < 400:
            pending = getattr(self, "_renew_session_cookie", None)
            if pending:
                self._renew_session_cookie = None
                cookie = self._format_session_cookie(pending[0], pending[1], force_secure=bool(pending[2]))
        self.send_response(status)
        if status != 304:
            self.send_header("Content-Type", media)
            self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache_control)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", CONTENT_SECURITY_POLICY)
        pending_headers = getattr(self, "_pending_extra_headers", None)
        if pending_headers:
            self._pending_extra_headers = None
            for k, v in pending_headers.items():
                if not extra_headers or k not in extra_headers:
                    self.send_header(k, v)
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        if status != 304 and body:
            self.wfile.write(body)

    def _reply_brand_bytes(self, raw: bytes, media: str, *, cache_control: str = BRAND_CACHE_CONTROL):
        etag = _compute_etag(raw)
        self._pending_extra_headers = {"ETag": etag}
        if _if_none_match_matches(self.headers.get("If-None-Match"), etag):
            return self.reply(304, b"", media, cache_control=cache_control)
        return self.reply(200, raw, media, cache_control=cache_control)

    def _check_host_header(self) -> bool:
        """Validate HTTP Host header for all requests (including GET) to defeat DNS Rebinding."""
        hosts = self.headers.get_all("Host", [])
        if len(hosts) != 1:
            return False
        bind_host = getattr(self.server, "_bind_host", "")
        if not bind_host:
            srv_addr = getattr(self.server, "server_address", None)
            if isinstance(srv_addr, (tuple, list)) and srv_addr:
                bind_host = str(srv_addr[0])
        return is_valid_host_header(
            hosts[0],
            bind_host=bind_host,
            allowed_authority=str(getattr(self.server, "authority", "") or ""),
            client_ip=str(self.client_address[0]) if getattr(self, "client_address", None) else None,
        )

    def _check_write_origin(self) -> bool:
        return check_write_origin(self.headers)

    def _desktop_request(self):
        """Do not expose desktop-only aggregations via the mobile or peer relay."""
        return bool(
            not getattr(self.server, "authority", "") and not self.server.worker_only
            and _is_loopback_hostname(getattr(self.server, "_bind_host", ""))
            and _is_loopback_hostname(urlsplit("//" + self.headers.get("Host", "")).hostname)
            and self.client_address and _is_loopback_hostname(str(self.client_address[0]))
            and not any(key.lower() in {"forwarded", "x-real-ip"} or key.lower().startswith("x-forwarded-")
                        for key in self.headers)
        )

    def _read_json_body(self, max_body: int, *, deadline_seconds: float = 15.0):
        """Read and strictly parse a JSON object body with bounded length and total-read deadline."""
        if self.headers.get("Transfer-Encoding"):
            raise Fault(400, "不支持 Transfer-Encoding 分块请求")
        ce = (self.headers.get("Content-Encoding") or "").strip().lower()
        if ce and ce != "identity":
            raise Fault(415, "不支持压缩请求体")
        if self.headers.get_content_type() != "application/json":
            raise Fault(415, "请求须使用 application/json")
        try:
            size = int(self.headers.get("Content-Length", ""))
        except ValueError:
            raise Fault(400, "请求长度无效") from None
        if size < 0:
            raise Fault(400, "请求长度无效")
        if size > max_body:
            raise Fault(413, "请求超过上限")
        chunks = bytearray()
        remaining = size
        deadline = time.monotonic() + max(1.0, float(deadline_seconds))
        while remaining > 0:
            if time.monotonic() > deadline:
                self.close_connection = True
                raise Fault(408, "请求读取超时")
            part = self.rfile.read(min(remaining, 16384))
            if not part:
                raise Fault(400, "请求体不完整")
            chunks.extend(part)
            remaining -= len(part)
        try:
            data = json.loads(
                bytes(chunks),
                parse_constant=_reject_json_constant,
                parse_float=_parse_json_float_strict,
            )
        except (UnicodeError, ValueError, RecursionError):
            raise Fault(400, "请求 JSON 无效") from None
        if not isinstance(data, dict):
            raise Fault(400, "请求须为 JSON 对象")
        return data

    def session_key(self):
        cookies = SimpleCookie()
        try:
            cookies.load(self.headers.get("Cookie", ""))
        except CookieError:
            return None
        return cookies["relay_session"].value if "relay_session" in cookies else None

    def actor(self):
        auth = self.headers.get("Authorization", "")
        if auth:
            self._auth_session_hash = None
            return self.server.authenticate(auth[7:]) if auth.startswith("Bearer ") else None
        key = self.session_key()
        actor, renew_ttl, is_secure = self.server.resolve_session_ex(key)
        self._auth_session_hash = _session_hash(key) if (actor and key) else None
        if actor and renew_ttl:
            self._renew_session_cookie = (key, renew_ttl, is_secure)
        return actor

    def stream_events(self, actor, query=""):
        self.server.store.check_access(actor)
        if self.server.worker_only:
            raise Fault(403, "实时事件流仅面向协作台")
        is_owner = actor == self.server.store.owner_id and not self.server.worker_only
        params = parse_qs(query, keep_blank_values=False)
        last_raw = self.headers.get("Last-Event-ID") or (params.get("last_event_id") or [None])[0]
        last_id = str(last_raw).strip() if last_raw is not None and str(last_raw).strip() else None
        raw_topics = (params.get("topics") or [None])[0]
        topics = None
        if raw_topics:
            parsed_topics = [t.strip() for t in raw_topics.split(",") if t.strip()]
            if len(parsed_topics) > 32 or any(not SSE_TOPIC_RE.fullmatch(t) for t in parsed_topics):
                raise Fault(400, "topics 过滤参数数量超限或格式无效")
            topics = parsed_topics
        once = str((params.get("once") or [""])[0]).strip().lower() in {"1", "true", "yes"}
        members_online = sum(1 for m in self.server.members(actor) if m.get("recent"))
        session_hash = getattr(self, "_auth_session_hash", None)

        with self.server.event_bus.subscribe(
            last_event_id=last_id,
            event_types=topics,
            actor=actor,
            is_owner=is_owner,
            session_hash=session_hash,
        ) as sub:
            self.close_connection = True
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("Connection", "close")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", CONTENT_SECURITY_POLICY)
            pending = getattr(self, "_renew_session_cookie", None)
            if pending:
                self._renew_session_cookie = None
                self.send_header("Set-Cookie", self._format_session_cookie(pending[0], pending[1], force_secure=bool(pending[2])))
            self.end_headers()
            is_collaborator = self.server.store.is_collaborator(actor)
            hello_payload = {
                "actor": actor,
                "is_owner": is_owner,
                "is_collaborator": is_collaborator,
                "boot_id": self.server.event_bus.boot_id,
                "server_seq": sub.snapshot_seq,
                "resync_required": sub.resync_required,
                "members_online": members_online,
                "topics": (
                    ["roundtable.*", "handoff.*", "task.*", "thread.*", "message.*", "saber.*",
                     "nodes.*", "sync.*", "pairing.*", "allowance.*", "gateway.*", "extensions.*", "context.*",
                     "governance.*", "presence.*", "members.*"]
                    if is_owner
                    else (
                        ["roundtable.*"]
                        if is_collaborator
                        else ["roundtable.*", "handoff.*", "task.*", "thread.*", "message.*"]
                    )
                ),
                "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
            }
            try:
                is_agent = self.server.identities.get(actor, {}).get("role") == "agent"
                if is_agent:
                    self.server.record_contact(actor)
                self.wfile.write(b"retry: 3000\n\n")
                self.wfile.write(format_sse_event("hello", hello_payload, event_id=None))
                self.wfile.flush()
                if once:
                    reason = sub.consume_resync_reason()
                    if reason:
                        self.wfile.write(
                            format_sse_event(
                                "stream.resync",
                                {
                                    "type": "stream.resync",
                                    "reason": reason,
                                    "boot_id": self.server.event_bus.boot_id,
                                    "server_seq": sub.snapshot_seq,
                                    "dropped": sub.dropped,
                                    "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
                                },
                                event_id=None,
                            )
                        )
                        self.wfile.flush()
                    return
                last_agent_touch = time.monotonic()
                local_owner = is_owner and session_hash and self._desktop_request()
                for chunk in sub.iter_sse(stop_event=self.server._stop_event):
                    if not local_owner and b"event: origin." in chunk:
                        continue
                    if is_agent and (time.monotonic() - last_agent_touch >= 30.0):
                        last_agent_touch = time.monotonic()
                        self.server.record_contact(actor, publish=False)
                    self.wfile.write(chunk)
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError, OSError):
                return

    # Backward-compatible thin delegates to decomposed route modules
    def _scope_coordinators(self, scope):
        return self.server._scope_coordinators(scope)

    def _saber_port(self):
        configured = getattr(self.server, "saber_port", None)
        if configured is not None:
            return _parse_port_value(configured, DEFAULT_SABER_PORT)
        return _parse_port_value(os.environ.get("AVALON_SABER_PORT"), DEFAULT_SABER_PORT)

    def _handle_saber(self, actor, method, path, data, query):
        return handle_saber_request(self, actor, method, path, data, query)

    def _handoff_sse_actors(self, path, actor, result):
        return handoff_sse_actors(self.server, path, actor, result)

    def _roundtable_sse_actors(self, path, actor, result):
        return roundtable_sse_actors(self.server, path, actor, result)

    def _handle_collaborators(self, actor, method, path, data):
        return handle_collaborators_request(self, actor, method, path, data)

    def _handle_roundtable_request(self, actor, method, path, data, query):
        return handle_roundtable_request(self, actor, method, path, data, query)

    def _lookup_task_meta(self, task_id):
        return lookup_task_meta(self.server, task_id)

    def _task_sse_actors(self, actor, row, extra=()):
        return task_sse_actors(self.server, actor, row, extra=extra)

    def _require_node_privilege(self, actor, *, owner_only=True, label="节点操作"):
        return require_node_privilege(self, actor, owner_only=owner_only, label=label)

    def _handle_nodes_sync(self, actor, method, path, data, query):
        return handle_nodes_sync(self, actor, method, path, data, query)

    def _handle_nodes_diagnostics(self, actor, method, query):
        return handle_nodes_diagnostics(self, actor, method, query)

    def _handle_pair_request(self, actor, method, path, data, query):
        return handle_pair_request(self, actor, method, path, data, query)

    def _enrich_route_provenance(self, actor, path, result):
        return enrich_route_provenance(self, actor, path, result)

    def _publish_store_event(self, actor, path, data, result):
        return publish_store_event(self, actor, path, data, result)

    def dispatch(self, method):
        # Global Host-header validation across GET/POST/PATCH/DELETE (NEW-P1-08 DNS Rebinding guard).
        if not self._check_host_header():
            return self.reply(421, {"error": "非法 Host 头，已拒绝请求"})

        url = urlsplit(self.path)
        path = url.path
        paired = getattr(self.server, "paired_request", None)

        # Lock-free, SQLite-free healthz endpoint for both main hub and worker-only modes.
        if method == "GET" and path == "/healthz":
            if self.server.worker_only:
                return self.reply(
                    200,
                    {"ok": True, "service": "relaydesk", "mode": "paired" if paired else "windows-lan", "version": 1},
                )
            return self.reply(
                200,
                {
                    "ok": True,
                    "service": "avalon-relaydesk",
                    "mode": "hub",
                    "version": 1,
                },
            )

        if self.server.worker_only:
            if paired and method == "GET" and path.startswith("/api/pair/setup/"):
                from .worker_download import CURRENT, current_manifest, read_public

                if path == CURRENT:
                    return self.reply(200, current_manifest(self.server.state))
                return self.reply(200, read_public(self.server.state, path), "application/zip")
            if path in ("/api/login", "/api/logout") or not path.startswith("/api/"):
                return self.reply(404, {"error": "此地址只提供 Windows 接单接口"})

        if method == "GET" and path in STATIC:
            file = WEB / STATIC[path]
            if file.is_symlink() or not file.is_file():
                return self.reply(404, {"error": "找不到资源"})
            media = STATIC_MEDIA_TYPES.get(file.suffix.lower())
            if not media:
                guessed = mimetypes.guess_type(file.name)[0] or "application/octet-stream"
                media = (
                    guessed + "; charset=utf-8"
                    if guessed.startswith(("text/", "application/javascript", "application/json"))
                    else guessed
                )
            return self.reply(200, file.read_bytes(), media)

        if method == "GET":
            brand_match = resolve_brand_asset_path(path, brand_root=BRAND_ROOT)
            if brand_match is not None:
                file, media = brand_match
                if path == APP_ICON_URL:
                    return self._reply_brand_bytes(*_app_icon(file))
                mode = brand_assets_mode()
                if path == "/brand/asset-manifest.json":
                    if (file.is_symlink() or not file.is_file()) and mode != "minimal":
                        return self.reply(404, {"error": "找不到品牌资源"})
                    manifest_bytes = render_brand_asset_manifest()
                    return self._reply_brand_bytes(manifest_bytes, media, cache_control="no-store")
                if mode == "minimal":
                    fallback = minimal_brand_fallback(path)
                    if fallback is not None and (path.endswith(".webp") or file.is_symlink() or not file.is_file()):
                        raw_svg, svg_media = fallback
                        return self._reply_brand_bytes(raw_svg, svg_media, cache_control=BRAND_CACHE_CONTROL)
                if file.is_symlink() or not file.is_file():
                    return self.reply(404, {"error": "找不到品牌资源"})
                cache = BRAND_CACHE_CONTROL if not media.startswith("application/json") else "no-store"
                return self._reply_brand_bytes(file.read_bytes(), media, cache_control=cache)

        if method == "GET" and path.startswith(LIVE2D_PREFIX):
            resolved = resolve_live2d_asset(path)
            if resolved is None:
                return self.reply(404, {"error": "找不到品牌资源"})
            file, media = resolved
            cache = BRAND_CACHE_CONTROL if not media.startswith(("application/json", "text/")) else "no-store"
            return self._reply_brand_bytes(file.read_bytes(), media, cache_control=cache)

        if not path.startswith("/api/"):
            return self.reply(404, {"error": "找不到资源"})

        # Enforce CSRF Origin / Sec-Fetch-Site / Referer validation for all write methods before reading bodies.
        if method in {"POST", "PUT", "PATCH", "DELETE"}:
            if not self._check_write_origin():
                return self.reply(403, {"error": "请求来源与本站不一致"})

        self.server._maybe_reload_identities_if_stale()
        data = {}

        # Early unauthenticated auth-lifecycle endpoints with strict 16 KiB body cap.
        if not paired and method == "POST" and path == "/api/login":
            client_ip = self.client_address[0] if self.client_address else "unknown"
            allowed, retry_after = self.server.check_login_rate_limit(client_ip)
            if not allowed:
                self._pending_extra_headers = {"Retry-After": str(retry_after)}
                return self.reply(429, {"error": "登录失败次数过多，请稍后再试"})
            data = self._read_json_body(MAX_UNAUTH_BODY, deadline_seconds=5.0)
            token = data.get("token")
            actor = self.server.authenticate(token) if isinstance(token, str) else None
            if not actor or self.server.identities[actor]["role"] != "user":
                self.server.record_login_failure(client_ip)
                return self.reply(401, {"error": "个人口令无效，请从中继主机重新获取"})
            try:
                self.server.store.check_access(actor)
            except Fault:
                self.server.record_login_failure(client_ip)
                return self.reply(401, {"error": "该账号授权已失效，请联系机主重新签发"})
            self.server.clear_login_failures(client_ip)
            old_cookie = self.session_key()
            if old_cookie:
                self.server.delete_session(old_cookie)
            is_https = self._is_https_request()
            session, ttl = self.server.create_session(actor, secure=is_https)
            cookie = self._format_session_cookie(session, ttl, force_secure=is_https)
            return self.reply(200, {"id": actor, "session_ttl": ttl}, cookie=cookie)

        if not paired and method == "POST" and path == "/api/logout":
            self._read_json_body(MAX_UNAUTH_BODY, deadline_seconds=5.0)
            old_cookie = self.session_key()
            was_secure = self.server.delete_session(old_cookie) if old_cookie else False
            self._renew_session_cookie = None
            return self.reply(200, {"ok": True}, cookie=self._format_session_cookie("", 0, force_secure=was_secure))

        if paired:
            if method in {"POST", "PATCH"}:
                is_unauth_pair = path in {"/api/pair/join", "/api/pair/renew"}
                pair_limit = MAX_UNAUTH_BODY if is_unauth_pair else MAX_BODY
                data = self._read_json_body(pair_limit, deadline_seconds=10.0)
            result = paired(method, path, data, self.headers.get("Authorization", ""), self.client_address[0])
            return self.reply(200, result)

        # Authenticate BEFORE reading any potentially large POST/PATCH payload or scanning pairing DB!
        actor = self.actor()
        if not actor:
            raw_cl = self.headers.get("Content-Length", "")
            try:
                if raw_cl and int(raw_cl) > MAX_UNAUTH_BODY:
                    self.close_connection = True
                    return self.reply(401, {"error": "请先登录协作台"})
            except ValueError:
                pass
            return self.reply(401, {"error": "请先登录协作台"})

        if path == "/api/community" or path.startswith("/api/community/"):
            self.server.store.check_access(actor)
            if (self.server.worker_only or not getattr(self, "_auth_session_hash", None)
                    or self.server.identities.get(actor, {}).get("role") != "user"):
                raise Fault(403, "human_session_required")
            local = (ipaddress.ip_address(self.client_address[0]).is_loopback
                     and urlsplit("http://" + self.headers.get("Host", "")).hostname
                     in {"localhost", "127.0.0.1", "::1"})
            session = self._auth_session_hash if local or self._is_https_request() else None
            if method == "GET" and path == "/api/community":
                return self.reply(200, self.server.community.profile(session))
            # No API token, agent, private-network HTTP or origin-less automation for GitHub actions.
            if (not session or method != "POST" or not self.headers.get("Origin")
                    or self.headers.get_content_type() != "application/json" or url.query):
                raise Fault(403, "human_session_required")
            body = self._read_json_body(16384, deadline_seconds=5.0)
            action = path.removeprefix("/api/community/")
            return self.reply(200, self.server.community.action(session, action, body))

        if method in {"POST", "PUT", "PATCH", "DELETE"}:
            raw_len = (self.headers.get("Content-Length") or "").strip()
            has_body = bool(raw_len and raw_len != "0")
            if method != "DELETE" or has_body:
                is_large_rt = bool(_ROUNDTABLE_LARGE_BODY_RE.fullmatch(path))
                is_large_vault = path == "/api/vault/docs" or path.startswith("/api/vault/")
                max_body = (
                    int(4 * 1024 * 1024)
                    if is_large_vault
                    else (MAX_ROUNDTABLE_LARGE_BODY if is_large_rt else MAX_BODY)
                )
                data = self._read_json_body(
                    max_body, deadline_seconds=20.0 if (is_large_rt or is_large_vault) else 10.0
                )

        if not self.server.worker_only:
            additions = self.server._cached_registered_pairs()
            if additions:
                with self.server.lock:
                    for member, info in additions.items():
                        identity = self.server.identities.setdefault(member, info)
                        identity.update(
                            pairing_policy=info["pairing_policy"],
                            pairing_status=info["pairing_status"],
                            external_task_only=info["external_task_only"],
                            recent=info["recent"],
                            last_seen=info["last_seen"],
                        )

        if path.startswith("/api/windows-receivers/"):
            from .windows_access import handle

            return self.reply(200, handle(self.server, actor, path.removeprefix("/api/windows-receivers/"), method, data))

        if method == "GET" and path == "/api/me":
            self.server.store.check_access(actor)
            actor_meta = self.server.identities.get(actor, {})
            if actor_meta.get("role") == "agent":
                self.server.record_contact(actor, publish=False)
            is_owner = actor == self.server.store.owner_id and not self.server.worker_only
            desktop_data = is_owner and self._desktop_request()
            is_collaborator = self.server.store.is_collaborator(actor)
            is_member_collab_capable = (not self.server.worker_only) and (not is_collaborator)
            can_create_thread = is_owner or (
                is_member_collab_capable
                and bool(actor_meta.get("can_initiate") or actor_meta.get("coordinator"))
                and not actor_meta.get("byoa_agent")
                and not actor_meta.get("bound_task")
            )
            signing = relay_public_key_info(self.server.state, create=True)
            ui_panels = {
                "persona_invites": is_owner,
                "personal_dispatch": is_owner,
                "mandates": is_owner,
                "peer_links": is_owner,
                "custom_members": is_owner,
                "activity": is_owner,
                "gateway": is_owner,
                "extensions": is_owner,
                "workspace_data": desktop_data,
                "allowances": is_owner,
                "agents": is_owner,
                "context_inspector": is_owner,
                "governance_policy": is_owner,
                "saber_commander": is_owner,
                "node_federation": is_owner,
                "local_first_sync": is_owner,
                "network_diagnostics": is_owner,
                "roundtables": not self.server.worker_only,
                "roundtable_only": is_collaborator,
            }
            capabilities = {
                "threads_read": is_member_collab_capable,
                "threads_create": can_create_thread,
                "thread_invite": is_member_collab_capable,
                "thread_settings": is_owner,
                "project_memory_read": is_member_collab_capable,
                "project_memory_write": is_member_collab_capable,
                "structured_handoffs": is_member_collab_capable,
                "vault_read": is_member_collab_capable,
                "vault_write": is_member_collab_capable,
                "vault_bind_projects": is_owner,
                "desktop_sessions": is_member_collab_capable,
                "desktop_envelopes": is_member_collab_capable,
                "mcp_sse": not self.server.worker_only,
                "tailscale_auto": is_owner,
                "saber_ledger": is_owner,
                "task_cancel_retry": is_member_collab_capable,
                "verifiable_ledger": True,
                "realtime_sse": not self.server.worker_only,
            }
            return self.reply(200, {
                "id": actor,
                "members": self.server.members(actor),
                "is_owner": is_owner,
                "is_collaborator": is_collaborator,
                "brand_assets_mode": brand_assets_mode(),
                "presets": self.server.member_registry.list_presets(),
                "max_federated_nodes": get_max_federated_nodes(),
                "relay_public_key": signing["public_key"],
                "relay_public_key_fingerprint": signing["fingerprint"],
                "relay_signing": signing,
                "ui_panels": ui_panels,
                "capabilities": capabilities,
                "features": {
                    "persona_invites": is_owner,
                    "personal_dispatch": is_owner,
                    "mandates": is_owner,
                    "peer_links": is_owner,
                    "custom_members": is_owner,
                    "threads": is_member_collab_capable,
                    "activity": is_owner,
                    "project_memory": is_member_collab_capable,
                    "structured_handoffs": is_member_collab_capable,
                    "vault": is_member_collab_capable,
                    "roundtables": not self.server.worker_only,
                    "roundtable_only": is_collaborator,
                    "gateway": is_owner,
                    "extensions": is_owner,
                    "workspace_data": desktop_data,
                    "allowances": is_owner,
                    "agents": is_owner,
                    "context_inspector": is_owner,
                    "governance_policy": is_owner,
                    "saber_commander": is_owner,
                    "node_federation": is_owner,
                    "local_first_sync": is_owner,
                    "network_diagnostics": is_owner,
                    "task_cancel_retry": is_member_collab_capable,
                    "verifiable_ledger": True,
                    "realtime_sse": not self.server.worker_only,
                },
                "scopes": self.server.identities[actor]["scopes"],
            })

        if path == "/api/collaborators" or path.startswith("/api/collaborators/"):
            return self.reply(200, self._handle_collaborators(actor, method, path, data))
        if path == "/api/members/personas" or path == "/api/members" or path.startswith("/api/members/"):
            return self.reply(200, handle_members_request(self, actor, method, path, data))
        if path == "/api/governance/policy":
            return self.reply(200, handle_governance_policy_request(self, actor, method, data))
        if path == "/api/events/stream":
            if method != "GET":
                raise Fault(405, "仅支持 GET 订阅实时事件流")
            return self.stream_events(actor, url.query)
        if path in ("/api/origin-inbox", "/api/origin-inbox/exchange"):
            self.server.store.check_access(actor)
            if (actor != self.server.store.owner_id or not self._desktop_request()
                    or not getattr(self, "_auth_session_hash", None)):
                raise Fault(403, "仅供本机已登录的机主查看")
            if path.endswith("/exchange"):
                if method != "POST" or url.query:
                    raise Fault(405, "仅支持明确提交操作")
                if (self.headers.get("Origin") != "http://" + self.headers.get("Host", "")
                        or self.headers.get("Sec-Fetch-Site") != "same-origin"):
                    raise Fault(403, "请使用本机工作台")
                from .pages_workbench import invoke
                try:
                    if self.server._origin_active and data.get("action") in ("follow", "pause"):
                        return self.reply(200, self.server._origin_active.control(data))
                    result = invoke(Path(self.server.state).absolute() / "origin-return-v1", data)
                except (ValueError, KeyError, TypeError):
                    raise Fault(400, "请核对单号，正文不超过 1600 字，勿包含凭据或私人标识") from None
                return self.reply(200, result)
            if method != "GET":
                raise Fault(405, "仅支持查看")
            args = parse_qs(url.query, keep_blank_values=True)
            keys = args.get("key", [])
            if args and (set(args) != {"key"} or len(keys) != 1
                         or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{2,79}", keys[0])):
                raise Fault(400, "交接单号无效")
            from .pages_origin import desktop_inbox

            try:
                result = desktop_inbox(Path(self.server.state).absolute() / "origin-return-v1",
                                       keys[0] if keys else None)
                if self.server._origin_active:
                    for item in result["items"]:
                        item["following"] = self.server._origin_active.state(item["key"])
            except (ValueError, OSError, KeyError, TypeError, sqlite3.Error, RecursionError):
                raise Fault(503, "本机交接记录暂时无法核验") from None
            return self.reply(200, result)
        if path == "/api/partnerships":
            self._require_node_privilege(actor, owner_only=True, label="合作与赞助")
            if method != "GET":
                raise Fault(405, "仅支持 GET 查看公开合作信息")
            from . import partnerships
            from . import model_presets

            prefs = model_presets.load_gateway_prefs(self.server.state)
            return self.reply(200, partnerships.snapshot(hide=prefs["hide_sponsors"]))
        if path == "/api/allowances" or path.startswith("/api/allowances/"):
            return self.reply(200, allowances.handle(self.server, actor, method, path, data, url.query))
        if path == "/api/telemetry/live" or path == "/api/telemetry/budgets":
            from . import live_telemetry

            return self.reply(200, live_telemetry.handle_telemetry_http(self.server, actor, method, path, data))
        if path == "/api/context-anatomy" or path.startswith("/api/context-anatomy/"):
            return self.reply(200, context_inspector.handle(self.server, actor, method, path, data, url.query))
        if path == "/api/agents/rescan":
            self.server.store.check_access(actor)
            if self.server.worker_only or actor != self.server.store.owner_id:
                raise Fault(403, "重扫本机 Agent 仅面向本机机主")
            if method != "POST":
                raise Fault(405, "仅支持 POST 触发本机 Agent 自动扫描")
            from . import auto_discovery

            report = auto_discovery.sync_discovered_agents(
                self.server.state,
                repo_root=WEB.parent,
                use_cache=False,
                register_identities=True,
            )
            self.server.reload_identities()
            self.server.event_bus.publish(
                "presence.seen",
                {"actor": actor, "action": "agents_rescan", "registered": report.get("registered", [])},
                owner_only=True,
            )
            return self.reply(200, report)
        if path.startswith("/api/nodes/pair/"):
            return self.reply(200, self._handle_pair_request(actor, method, path, data, url.query))
        if path == "/api/nodes/diagnostics":
            diag_status, diag_body = self._handle_nodes_diagnostics(actor, method, url.query)
            return self.reply(diag_status, diag_body)
        if path == "/api/nodes/sync" or path.startswith("/api/nodes/sync/"):
            sync_status, sync_body = self._handle_nodes_sync(actor, method, path, data, url.query)
            return self.reply(sync_status, sync_body)
        if path == "/api/roster":
            if method != "GET":
                raise Fault(405, "真实分组名录仅支持 GET 查询")
            self.server.store.check_access(actor)
            from . import node_federation

            return self.reply(200, node_federation.build_roster(self.server, actor))
        if path == "/api/nodes/threads/pull-legacy":
            self._require_node_privilege(actor, owner_only=True, label="按需拉取远端历史旧帖")
            if method != "POST":
                raise Fault(405, "按需拉取历史旧帖仅支持 POST")
            peer_node_id = str(data.get("peer_node_id") or data.get("node_id") or "").strip()
            remote_thread_id = str(data.get("remote_thread_id") or data.get("thread_id") or "").strip()
            if not peer_node_id or not remote_thread_id:
                raise Fault(400, "缺少 peer_node_id 或 remote_thread_id")
            if self.server.node_transport is None:
                raise Fault(503, "节点联邦传输尚未初始化")
            from . import sync_engine

            return self.reply(
                200,
                sync_engine.pull_legacy_thread(
                    self.server.store,
                    self.server.node_transport,
                    peer_node_id,
                    remote_thread_id,
                ),
            )
        if path.startswith("/api/nodes/vault/blob/"):
            if method != "GET":
                raise Fault(405, "Vault 分块拉取仅支持 GET")
            self.server.store.check_access(actor)
            if self.server.store.is_collaborator(actor):
                raise Fault(403, "协作者不可访问节点 Vault 分块接口")
            sha256_hex = path.removeprefix("/api/nodes/vault/blob/").strip().lower()
            from urllib.parse import parse_qs as _parse_qs
            from . import vault as _vault_mod
            import base64 as _b64

            qs = _parse_qs(url.query or "", keep_blank_values=False)
            try:
                offset = max(0, int((qs.get("offset") or ["0"])[0]))
                length = min(131072, max(1, int((qs.get("length") or ["131072"])[0])))
            except ValueError:
                raise Fault(400, "offset 与 length 须为整数") from None
            chunk_res = _vault_mod.read_vault_blob_chunk(
                self.server.store, actor, sha256_hex, offset=offset, length=length
            )
            if isinstance(chunk_res, dict) and isinstance(chunk_res.get("chunk"), (bytes, bytearray)):
                chunk_res = dict(chunk_res)
                chunk_res["data_b64"] = _b64.b64encode(bytes(chunk_res.pop("chunk"))).decode("ascii")
            return self.reply(200, chunk_res)
        if path == "/api/nodes" or path.startswith("/api/nodes/"):
            return self.reply(200, handle_owner_nodes(self, actor, method, path, data))
        if path in {"/api/agents", "/api/agents/sync", "/api/agents/restore"}:
            self.server.store.check_access(actor)
            if self.server.worker_only or actor != self.server.store.owner_id:
                raise Fault(403, "Agent 生态管理仅面向本机机主")
            if path == "/api/agents" and method != "GET":
                raise Fault(405, "仅支持 GET 查询 Agent 生态列表")
            if path == "/api/agents/sync" and method != "POST":
                raise Fault(405, "仅支持 POST 同步 Agent 配置")
            if path == "/api/agents/restore" and method != "POST":
                raise Fault(405, "仅支持 POST 恢复 Agent 配置备份")
            try:
                agent_adapters = importlib.import_module(".agent_adapters", __package__)
            except ImportError:
                if path == "/api/agents":
                    return self.reply(200, {
                        "available": False,
                        "agents": [],
                        "summary": {"total": 0, "installed": 0},
                        "note": "Agent adapters module not yet available.",
                    })
                return self.reply(200, {
                    "available": False,
                    "synced": False,
                    "dry_run": True,
                    "diff": "",
                    "note": "Agent adapters module not yet available.",
                })
            if hasattr(agent_adapters, "handle"):
                from .connection_ports import agent_request, agent_response
                from .external_mcp import guard_agent_write

                payload, query = agent_request(self.server, path, data, url.query)
                with guard_agent_write(self.server, path, payload):
                    result = agent_adapters.handle(self.server, actor, method, path, payload, query)
                return self.reply(200, agent_response(self.server, path, data, url.query, result))
            if path == "/api/agents":
                return self.reply(200, agent_adapters.list_agents(state=self.server.state, repo_root=WEB.parent))
            agent_id = data.get("agent_id") or data.get("id")
            if not isinstance(agent_id, str) or not agent_id.strip():
                raise Fault(400, "缺少 agent_id")
            if path == "/api/agents/restore":
                try:
                    return self.reply(200, agent_adapters.restore_agent(agent_id.strip(), repo_root=WEB.parent))
                except FileNotFoundError:
                    raise Fault(404, "未找到该 Agent 的可恢复备份") from None
                except (ValueError, OSError) as exc:
                    raise Fault(400, str(exc)) from None
            try:
                result = agent_adapters.sync_agent(
                    agent_id.strip(),
                    mode=data.get("mode", "both"),
                    dry_run=bool(data.get("dry_run", True)),
                    state=self.server.state,
                    repo_root=WEB.parent,
                )
            except (ValueError, OSError) as exc:
                raise Fault(400, str(exc)) from None
            return self.reply(200, result)
        if path == "/api/edge/config":
            return self.reply(200, handle_edge_config(self, actor, method, data))
        if path == "/api/edge/status":
            return self.reply(200, handle_edge_status(self, actor, method))
        if path.startswith("/api/saber/"):
            return self.reply(200, self._handle_saber(actor, method, path, data, url.query))
        if path in {"/api/artifacts", "/api/resources/skills"} or path.startswith("/api/artifacts/"):
            if not self._desktop_request():
                raise Fault(403, "资料与成果入口仅在本机工作台开放")
        if path == "/api/artifacts" or path.startswith("/api/artifacts/"):
            from . import artifacts

            return self.reply(200, artifacts.handle(self.server, actor, method, path, url.query))
        if path == "/api/resources/skills":
            from . import resource_library

            return self.reply(200, resource_library.handle(self.server, actor, method, path, url.query))
        if path == "/api/external-mcp" or path.startswith("/api/external-mcp/"):
            if not self._desktop_request():
                raise Fault(403, "外部 MCP 实例只可在本机工作台管理")
            from . import external_mcp

            return self.reply(200, external_mcp.handle(self.server, actor, method, path, data, url.query))
        if path == "/api/extensions" or path.startswith("/api/extensions/"):
            from . import extensions

            if url.query:
                raise Fault(400, "扩展接口不接受 URL 查询参数")
            result = extensions.handle(self.server, actor, method, path, data)
            if path == "/api/extensions" and method == "PUT":
                self.server.event_bus.publish("extensions.updated", {}, owner_only=True)
            return self.reply(200, result)
        if path in {"/api/connections/overview", "/api/connections/verify"}:
            if not self._desktop_request():
                raise Fault(403, "互联状态仅在本机工作台开放")
            from . import link_status

            return self.reply(200, link_status.handle(self.server, actor, method, path, data, url.query))
        if path in ("/api/connections", "/api/connections/check"):
            from . import connection_ports

            if url.query:
                raise Fault(400, "接入检查只使用本机已配置的服务")
            return self.reply(200, connection_ports.handle(self.server, actor, method, path, data))
        if path.startswith("/api/gateway/"):
            from . import gateway_bridge

            result = gateway_bridge.handle(self.server, actor, method, path, data, url.query)
            if path == "/api/gateway/config" and method == "PUT" and result.get("extension_saved"):
                self.server.event_bus.publish("extensions.updated", {}, owner_only=True)
            elif method in {"POST", "PUT", "PATCH", "DELETE"} and path not in {
                "/api/gateway/fingerprint/start", "/api/gateway/fingerprint/cancel",
                "/api/gateway/test", "/api/gateway/discover", "/api/gateway/manifest", "/api/gateway/translate",
            }:
                self.server.event_bus.publish("gateway.updated", {"path": path, "method": method}, owner_only=True)
            return self.reply(200, result)
        if path == "/api/vault/docs" or path.startswith("/api/vault/"):
            from . import vault

            return self.reply(200, vault.handle_vault_http(self.server, actor, method, path, data, url.query))
        if path.startswith("/api/desktop/sessions") or path.startswith("/api/desktop/envelopes") or (
            path.startswith("/api/threads/")
            and path.endswith(("/invite", "/remove", "/participants", "/settings", "/continue"))
        ):
            from . import discussion_v36

            return self.reply(
                200,
                discussion_v36.handle_discussion_v36_http(self.server, actor, method, path, data, url.query),
            )
        if path.startswith("/api/tailscale/"):
            from . import tailscale_auto

            return self.reply(200, tailscale_auto.handle_tailscale_http(self.server, actor, method, path, data))
        if path in {"/api/handoffs", "/api/project-memory"} or path.startswith("/api/handoffs/"):
            if path == "/api/project-memory" and self.server.store.is_collaborator(actor):
                self.server.store.check_access(actor)
                return self.reply(200, {"actor": actor, "items": []})
            from . import handoff_ledger

            result = handoff_ledger.handle(self.server, actor, method, path, data, url.query)
            if method == "POST":
                ev_name = "handoff.created" if path == "/api/handoffs" else "handoff.updated"
                guidance = "/guidance" in path
                recipients = ({self.server.store.owner_id, result["to_actor"]} if guidance
                              else self._handoff_sse_actors(path, actor, result))
                self.server.event_bus.publish(
                    ev_name,
                    {"path": path, "actor": actor,
                     "id": result.get("handoff_id") if guidance else result.get("id") if isinstance(result, dict) else None},
                    actors=recipients,
                    strict_actors=guidance,
                )
            return self.reply(200, result)
        if path == "/api/roundtables" or path.startswith("/api/roundtables/"):
            result = self._handle_roundtable_request(actor, method, path, data, url.query)
            if method in {"POST", "PATCH"}:
                self.server.event_bus.publish(
                    "roundtable.updated",
                    {"path": path, "actor": actor, "id": result.get("id") if isinstance(result, dict) else None},
                    actors=self._roundtable_sse_actors(path, actor, result),
                    strict_actors=True,
                )
            return self.reply(200, result)
        if path == "/api/peer-links" or path.startswith("/api/peer-links/"):
            if self.server.worker_only or actor != self.server.store.owner_id:
                raise Fault(403, "仅机主可管理成员互通")
            from .peer_links import owner_request

            return self.reply(200, owner_request(self.server, actor, method, path, data))
        if path == "/api/dispatch" and self.server.worker_only:
            raise Fault(403, "个人调度台仅面向机主")
        if path == "/api/personas" or path.startswith("/api/personas/"):
            if self.server.worker_only:
                raise Fault(403, "授权管理仅限本机协作台")
            from .persona import handle

            return self.reply(200, handle(self.server, actor, method, path, data))
        if path == "/api/activity":
            if method != "GET" or self.server.worker_only:
                raise Fault(403, "交流动态仅限本机协作台查看")
            data = activity.options(url.query)

        validate_task_control_route(method, path)
        ingress = None
        if self.server.worker_only:
            ingress = "relay-self" if self.client_address[0] == self.server.server_address[0] else "lan-peer"
        result = self.server.store.handle(actor, method, path, data, ingress=ingress)
        if method == "POST" and path.endswith(("/claim", "/renew")):
            self.server.record_contact(actor)
        if method == "POST":
            self._publish_store_event(actor, path, data, result)
        result = self._enrich_route_provenance(actor, path, result)
        return self.reply(200, result)

    def _safe_reply(self, status, body, **kwargs):
        try:
            self.reply(status, body, **kwargs)
        except (ConnectionError, TimeoutError):
            pass

    def run_request(self, method):
        try:
            self.dispatch(method)
        except Fault as error:
            err_body = error.to_response_body() if hasattr(error, "to_response_body") else {"error": str(error)}
            self._safe_reply(error.status, err_body)
        except (ConnectionError, TimeoutError):
            pass
        except sqlite3.OperationalError as error:
            name = getattr(error, "sqlite_errorname", "SQLITE_ERROR")
            print(f"HTTP database error ({name})", flush=True)
            if name.startswith(("SQLITE_BUSY", "SQLITE_LOCKED")):
                self._safe_reply(503, {"error": "中继数据库繁忙，请使用同一请求标识重试"})
            else:
                self._safe_reply(500, {"error": "中继数据库操作失败，请检查本机服务日志"})
        except Exception as error:
            print(f"HTTP handler failed ({type(error).__name__})", flush=True)
            self._safe_reply(500, {"error": "中继处理失败，请使用同一请求标识重试"})

    def do_POST(self):
        self.run_request("POST")

    def do_PUT(self):
        self.run_request("PUT")

    def do_PATCH(self):
        self.run_request("PATCH")

    def do_DELETE(self):
        self.run_request("DELETE")

    def do_GET(self):
        self.run_request("GET")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, default=Path(".relay"))
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--trust-proxy-loopback", action="store_true", default=None)
    parser.add_argument("--no-trust-proxy-loopback", action="store_false", dest="trust_proxy_loopback")
    args = parser.parse_args(argv)
    if args.port < 0 or args.port > 65535:
        parser.exit(2, "中继启动失败：port 须介于 0 和 65535 之间\n")
    lock_ctx = (
        nullcontext(None)
        if is_supervised_process() or args.port == 0
        else service_port_lock(args.state, "relay", args.port)
    )
    try:
        options = {}
        if args.trust_proxy_loopback is not None:
            options["trust_proxy_loopback"] = args.trust_proxy_loopback
        with lock_ctx, Relay(("127.0.0.1", args.port), args.state, **options) as relay:
            stop_watcher = threading.Event()
            shutdown_trigger = threading.Event()
            prev_handlers = {}

            def _shutdown_watcher():
                shutdown_trigger.wait()
                if not stop_watcher.is_set():
                    try:
                        relay.shutdown()
                    except Exception:
                        pass

            threading.Thread(target=_shutdown_watcher, daemon=True).start()
            if threading.current_thread() is threading.main_thread():
                for sig_name in ("SIGTERM", "SIGINT"):
                    sig_obj = getattr(signal, sig_name, None)
                    if sig_obj is None:
                        continue
                    try:
                        prev_handlers[sig_obj] = signal.getsignal(sig_obj)
                        signal.signal(sig_obj, lambda *_: shutdown_trigger.set())
                    except (OSError, ValueError):
                        pass
            print(f"中继已启动 http://127.0.0.1:{relay.server_port}", flush=True)
            try:
                relay.serve_forever()
            except KeyboardInterrupt:
                pass
            finally:
                stop_watcher.set()
                shutdown_trigger.set()
                for sig_obj, prev in prev_handlers.items():
                    try:
                        signal.signal(sig_obj, prev)
                    except (OSError, ValueError):
                        pass
                relay._stop_managed_gateway()
    except (OwnerBusy, OSError, ValueError) as exc:
        parser.exit(2, f"中继启动失败：{exc}\n")


if __name__ == "__main__":
    main()
