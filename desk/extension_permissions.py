"""Host-rendered extension capabilities. Manifests are data, never code or API paths."""
from datetime import datetime, timezone
import hashlib
import json
import re
import secrets

from . import gateway_profiles as files
from .store import Fault


METRICS = ("members", "roundtables")
DESTINATIONS = ("desk", "roundtable", "discussion", "grants")
AUDIT_LIMIT = 128
_ACTIONS = {"install", "update", "uninstall", "enable", "disable", "authorize", "rollback",
            "page", "widget", "navigate"}


def _label(value, limit):
    from .gateway_extensions import _text

    value = _text(value, limit)
    if re.search(r"(?i)://|www\.|(?:javascript|data|vbscript|file)\s*:", value):
        raise Fault(400, "页面和组件仅支持普通文字，不能包含链接或脚本")
    return value


def _choices(value, allowed):
    if (not isinstance(value, list) or len(value) > len(allowed)
            or any(v not in allowed for v in value) or len(set(value)) != len(value)):
        raise Fault(400, "扩展只支持内置统计与工作台入口，选项不可重复")
    return list(value)


def surfaces(raw):
    result = {}
    if "page" in raw:
        page = raw["page"]
        if not isinstance(page, dict) or page.keys() != {"title", "intro", "metrics", "links"}:
            raise Fault(400, "页面只接受 title、intro、metrics 和 links")
        result["page"] = {
            "title": _label(page["title"], 48), "intro": _label(page["intro"], 240),
            "metrics": _choices(page["metrics"], METRICS), "links": _choices(page["links"], DESTINATIONS),
        }
    if "widget" in raw:
        widget = raw["widget"]
        if (not isinstance(widget, dict) or widget.keys() != {"label", "metric"}
                or widget["metric"] not in METRICS):
            raise Fault(400, "组件只接受 label 和一种内置 metric")
        result["widget"] = {"label": _label(widget["label"], 24), "metric": widget["metric"]}
    return result


def requested(manifest):
    """Infer the exact set from the validated controls instead of trusting a permission list."""
    rights = []
    if "page" in manifest:
        page = manifest["page"]
        rights.append("page")
        rights.extend("summary." + name for name in page["metrics"])
        rights.extend("open." + target for target in page["links"])
    if "widget" in manifest:
        rights.extend(("widget", "summary." + manifest["widget"]["metric"]))
    rights.extend("provider." + template["id"] for template in manifest["providers"])
    return list(dict.fromkeys(rights))


def digest(manifest):
    data = json.dumps(manifest, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def _grants(manifest, grants):
    allowed = requested(manifest)
    if (not isinstance(grants, list) or len(grants) > len(allowed)
            or any(key not in allowed for key in grants) or len(grants) != len(set(grants))):
        raise Fault(400, "只能授予当前版本声明的权限，且不可重复")
    return [key for key in allowed if key in grants]


def receipt(manifest, enabled, previous=None):
    # A fresh serial invalidates an old browser even after uninstall + identical reinstall.
    result = {"enabled": enabled, "manifest": manifest, "digest": digest(manifest),
              "grants": [], "serial": secrets.token_hex(16)}
    if previous:
        result["previous"] = previous
    return result


def validate_receipt(item):
    from .gateway_extensions import validate_manifest

    manifest = item["manifest"]
    required = {"manifest", "enabled", "digest", "grants", "serial"}
    if (not required <= item.keys() <= required | {"previous"} or item["digest"] != digest(manifest)
            or not isinstance(item["serial"], str) or not re.fullmatch(r"[a-f0-9]{32}", item["serial"])):
        raise ValueError("invalid extension receipt")
    item["grants"] = _grants(manifest, item["grants"])
    if "previous" in item:
        prior = validate_manifest(item["previous"])
        if prior["schema"] != 2 or prior["id"] != manifest["id"] or prior["version"] == manifest["version"]:
            raise ValueError("invalid extension history")
        item["previous"] = prior


def change_receipt(old, change):
    action = change["action"]
    expected = {"kind", "id", "action", "digest"}
    if action == "authorize":
        expected.add("grants")
    if set(change) != expected:
        raise Fault(400, "请确认扩展版本和权限字段")
    if not old or "grants" not in old or old["digest"] != change["digest"]:
        raise Fault(409, "此扩展版本已变化，请重新核对")
    if action == "rollback":
        if "previous" not in old:
            raise Fault(409, "尚无可恢复的版本")
        return receipt(old["previous"], old["enabled"], old["manifest"])
    return old | {"grants": _grants(old["manifest"], change["grants"]), "serial": secrets.token_hex(16)}


def catalog_entry(item):
    manifest = item["manifest"]
    types = [key for key in ("page", "widget") if key in manifest]
    if manifest["providers"]:
        types.append("provider")
    return {
        **{key: manifest[key] for key in ("id", "name", "version", "description", "schema")},
        "type": types[0], "types": types, "requested": requested(manifest), "digest": item["digest"],
        "grants": item["grants"], "previous_version": item.get("previous", {}).get("version"),
        "widget_label": manifest["widget"]["label"] if item["enabled"] and "widget" in item["grants"] else "",
        "providers": [p for p in manifest["providers"] if item["enabled"] and "provider." + p["id"] in item["grants"]],
    }


def _summary(server, actor, name):
    if name == "members":
        return sum(1 for entry in server.members(actor) if entry["id"] != actor)
    from .roundtable import list_roundtables

    return len(list_roundtables(server.store, actor)["roundtables"])


def project(server, actor, item, data):
    """Only the host resolves counters and navigation. No request data goes to the author."""
    action = data["surface"]
    manifest = item["manifest"]
    if action == "review":
        return {"manifest": manifest, "previous": item.get("previous")}, []
    grants = item["grants"]
    needed = "page" if action == "navigate" else action
    if not item["enabled"] or needed not in grants:
        raise Fault(403, "此扩展已停用或没有相应权限")
    if action == "navigate":
        target = data["target"]
        if target not in manifest["page"]["links"] or "open." + target not in grants:
            raise Fault(403, "未授权此工作台入口")
        return {"target": target}, ["page", "open." + target]
    used = [action]
    component = manifest[action]
    if action == "page":
        result = {"title": component["title"], "intro": component["intro"],
                  "links": [target for target in component["links"] if "open." + target in grants]}
        metrics = component["metrics"]
    else:
        result = {"title": component["label"]}
        metrics = [component["metric"]]
    result["metrics"] = {}
    for name in metrics:
        if "summary." + name in grants:
            used.append("summary." + name)
            result["metrics"][name] = _summary(server, actor, name)
    return result, used


def audit_rows(path):
    from .gateway_extensions import LOCAL_ID, VERSION

    raw = files._bytes(path)
    if raw is None:
        return []
    content = files.read_object(raw, path.name)
    rows = content.get("events")
    valid = isinstance(rows, list) and len(rows) <= AUDIT_LIMIT
    if valid:
        for row in rows:
            if (not isinstance(row, dict) or row.keys() != {"at", "id", "version", "action", "added", "removed", "used"}
                    or not all(isinstance(row[key], str) for key in ("at", "id", "version", "action"))
                    or not LOCAL_ID.fullmatch(row["id"]) or not VERSION.fullmatch(row["version"])
                    or row["action"] not in _ACTIONS or not re.fullmatch(r"[0-9:+T-]{19,25}", row["at"])
                    or any(not isinstance(row[key], list) or len(row[key]) > 20
                           or any(not isinstance(v, str) or not re.fullmatch(r"[a-z][a-z0-9._-]{0,48}", v)
                                  for v in row[key]) for key in ("added", "removed", "used"))):
                valid = False
                break
    if not valid:
        raise Fault(409, "扩展审计记录损坏，请核对本地记录")
    return rows


def audit_change(folder, action, old, new, used=()):
    entry = new or old
    if not entry or "grants" not in entry:
        return {}
    path = folder / "audit.json"
    history = audit_rows(path)
    before, after = set((old or {}).get("grants", [])), set((new or {}).get("grants", []))
    event = {
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "id": entry["manifest"]["id"],
        "version": entry["manifest"]["version"], "action": action,
        "added": sorted(after - before), "removed": sorted(before - after), "used": list(used),
    }
    return {path: files.encode_json({"events": [event, *history[:AUDIT_LIMIT - 1]]})}
