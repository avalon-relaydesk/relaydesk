"""Local owner view of the MCP skill index. This is never a resource reader."""
import re
import unicodedata

from . import handoff_mcp
from .server_auth import _is_loopback_hostname
from .store import Fault
from .vault import scan_vault_dlp


# Metadata is authored locally, but may contain copied URLs, file references,
# credentials or markup. Do not interpolate it into errors or URI components.
_PRIVATE = re.compile(
    r"[/\\<>@]|%[0-9a-f]{2}|\b(?:\d{1,3}\.){3}\d{1,3}\b|[a-z0-9]{40,}"
    r"|(?:avk[_-]|avm[_-]|gh[pousr]_|github_pat_|sk_live_)[a-z0-9_-]{12,}"
    r"|\b(?:basic|bearer)\s+\S+"
    r"|(?:token|secret|password|api[_-]?key|authorization|密码|密钥|令牌)\s*[:=]"
    r"|\beyJ[a-z0-9_-]+\.[a-z0-9_-]+\.[a-z0-9_-]+",
    re.IGNORECASE,
)


def _public(text):
    if not isinstance(text, str) or not text.strip() or len(text) > 280:
        return False
    normal = unicodedata.normalize("NFKC", text)
    return (normal.isprintable() and not _PRIVATE.search(normal)
            and scan_vault_dlp(normal)[0])


def _description(info):
    # The MCP index can fall back to the first line of the skill *body*.
    # Only publish a matching, explicit description in closed front matter.
    description = info["description"]
    if not _public(description):
        return ""
    raw = handoff_mcp._safe_read_bounded_utf8(info["_file"], info["_root"])
    lines = raw.lstrip("\ufeff").splitlines() if raw else []
    if not lines or lines[0].strip() != "---":
        return ""
    declared = ""
    for line in lines[1:64]:
        if line.strip() == "---":
            return description if declared == description else ""
        key, _, value = line.partition(":")
        if key.rstrip().lower() == "description":
            declared = value.strip().strip('"').strip("'")
    return ""


def handle(server, actor, method, path, query):
    store = server.store
    address = getattr(server, "server_address", None)
    host = address[0] if address else getattr(server, "_bind_host", "")
    if (not actor or actor != store.owner_id or server.worker_only
            or getattr(server, "authority", "") or not _is_loopback_hostname(host)):
        raise Fault(403, "技能目录仅限本机机主查看")
    store.check_access(actor)
    caller = {"id": actor, "is_owner": True, "is_collaborator": store.is_collaborator(actor)}
    if not handoff_mcp._caller_allows_private_skills(caller):
        raise Fault(403, "技能目录仅限本机机主查看")
    if path != "/api/resources/skills":
        raise Fault(404, "没有此资源目录")
    if method != "GET":
        raise Fault(405, "技能目录仅支持读取")
    if query:
        raise Fault(400, "技能目录不接受查询参数")

    items = []
    try:
        # Use the same name/slug resolution and roots as avalon://skills.
        # Only the canonical name may appear in the public URI.
        skills = handoff_mcp._discover_safe_skills(state_dir=server.state)
        for key, info in skills.items():
            name = info["name"]
            if key != name or not handoff_mcp._is_safe_skill_name(name) or not _public(name):
                continue
            items.append({"name": name, "uri": f"avalon://skills/{name}",
                          "description": _description(info)})
    except (OSError, ValueError, RuntimeError):
        raise Fault(503, "暂时无法读取技能目录") from None
    return {"items": items}
