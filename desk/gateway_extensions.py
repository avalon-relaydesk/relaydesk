"""Declarative provider templates and bundled UI extensions. Never import executable content."""
from __future__ import annotations

import json
import re
import secrets
import unicodedata
from urllib.parse import urlsplit

from . import extension_permissions as permissions
from .model_gateway import MODELS, SUPPORTED_PROTOCOLS
from .store import Fault

MAX_MANIFEST = 16 * 1024
MAX_INSTALLED = 32
VERSION = re.compile(r"(?:0|[1-9]\d{0,5})(?:\.(?:0|[1-9]\d{0,5})){2}", re.ASCII)
LOCAL_ID = re.compile(r"local\.[a-z0-9][a-z0-9_.-]{1,59}")
BUNDLED_ID = re.compile(r"avalon\.[a-z][a-z0-9_-]*(?:\.[a-z0-9][a-z0-9_-]*)*")
PROVIDER_ID = re.compile(r"[a-z][a-z0-9_-]{0,39}")
BUNDLED = {
    "avalon.workspace": {
        "name": "协作速览", "version": "1.0.0", "type": "page",
        "description": "在本机工作台只读查看成员、圆桌和待办，无需启动或配置模型网关。",
        "providers": [],
    },
    "avalon.deepseek": {
        "name": "DeepSeek", "version": "1.0.0", "type": "provider",
        "description": "添加 DeepSeek 官方 Chat 接口，使用自己的 API 密钥。",
        "providers": [{"id": "deepseek", "name": "DeepSeek", "base_url": "https://api.deepseek.com",
                       "protocols": ["chat"], "model": "deepseek-flash"}],
    },
    "avalon.mistral": {
        "name": "Mistral AI", "version": "1.0.0", "type": "provider",
        "description": "通过 Mistral 的 OpenAI 兼容接口接入已授权的模型。",
        "providers": [{"id": "mistral", "name": "Mistral AI", "base_url": "https://api.mistral.ai/openai/v1",
                       "protocols": ["chat"]}],
    },
    "avalon.studio": {
        "name": "LM Studio", "version": "1.0.0", "type": "provider",
        "description": "将本机运行的 LM Studio 加到供应商列表，默认使用 1234 端口。",
        "providers": [{"id": "lm-studio", "name": "LM Studio", "base_url": "http://127.0.0.1:1234/v1",
                       "protocols": ["chat"]}],
    },
    "avalon.whale": {
        "name": "大肥鱼 · 网关小鲸", "version": "1.0.0", "type": "widget",
        "description": "在工作台看网关连接、冷却节点和请求量。点击小鲸即可查看路由。",
        "providers": [],
    },
}


def _version(value):
    if not isinstance(value, str) or not VERSION.fullmatch(value):
        raise Fault(400, "扩展版本请使用三段数字，例如 1.0.0")
    return tuple(map(int, value.split(".")))


def _text(raw, limit):
    from .gateway_changes import contains_credential

    if (not isinstance(raw, str) or not 1 <= len(raw) <= limit or not raw.strip()
            or any(unicodedata.category(c).startswith("C") or c in "<>" for c in raw)
            or contains_credential(raw)):
        raise Fault(400, "扩展文本应简短且仅包含普通文字，请移除控制字符、标记和凭据")
    return raw.strip()


def validate_manifest(raw):
    """Untrusted manifests can only supply display text and publicly visible endpoint hints."""
    from .gateway_bridge import _validate_base_url
    from .gateway_changes import contains_credential

    fields = {"schema", "id", "name", "version", "description"}
    if not isinstance(raw, dict) or type(raw.get("schema")) is not int or raw["schema"] not in (1, 2):
        raise Fault(400, "仅支持 Avalon 清单格式 1 或 2")
    schema = raw["schema"]
    allowed = {"providers"} if schema == 1 else {"providers", "page", "widget"}
    if not fields <= raw.keys() <= fields | allowed:
        raise Fault(400, "不接受代码、路径、密钥或额外字段")
    if not isinstance(raw["id"], str) or not LOCAL_ID.fullmatch(raw["id"]) or contains_credential(raw["id"]):
        raise Fault(400, "导入扩展的标识须以 local. 开头，使用小写字母、数字、点、横线或下划线")
    _version(raw["version"])
    components = permissions.surfaces(raw) if schema == 2 else {}
    templates = raw.get("providers", [])
    if not isinstance(templates, list) or len(templates) > 12 or (not components and not templates):
        if schema == 2:
            raise Fault(400, "请声明页面、组件或供应商模板，模板最多 12 项")
        raise Fault(400, "扩展清单须包含 1 至 12 个供应商模板")
    providers = []
    ids = set()
    for spec in templates:
        required = {"id", "name", "base_url", "protocols"}
        if not isinstance(spec, dict) or not required <= spec.keys() <= required | {"model"}:
            raise Fault(400, "供应商模板只接受 id、name、base_url、protocols 和可选的 model")
        identifier = spec["id"]
        if (not isinstance(identifier, str) or not PROVIDER_ID.fullmatch(identifier) or identifier in ids
                or contains_credential(identifier)):
            raise Fault(400, "模板标识须以小写字母开头，且在同一扩展内唯一")
        ids.add(identifier)
        protocols = spec["protocols"]
        if (not isinstance(protocols, list) or not 1 <= len(protocols) <= 4
                or any(not isinstance(p, str) or p not in SUPPORTED_PROTOCOLS for p in protocols)
                or len(protocols) != len(set(protocols))):
            raise Fault(400, "模板至少需要一种网关支持的原生协议，且不可重复")
        url = _validate_base_url(_text(spec["base_url"], 384))
        parsed = urlsplit(url)
        if (not re.fullmatch(r"[A-Za-z0-9.:\[\]-]+", parsed.netloc)
                or not re.fullmatch(r"[/A-Za-z0-9._~-]*", parsed.path)
                or any(p in (".", "..") for p in parsed.path.split("/"))):
            raise Fault(400, "请填写不含凭据、参数或相对路径的标准接口前缀")
        entry = {"id": identifier, "name": _text(spec["name"], 64), "base_url": url, "protocols": protocols}
        if "model" in spec:
            model = _text(spec["model"], 160)
            if not MODELS.fullmatch(model):
                raise Fault(400, "模板中的模型 ID 格式无效")
            entry["model"] = model
        providers.append(entry)
    label = permissions._label if schema == 2 else _text
    out = {"schema": schema, "id": raw["id"], "name": label(raw["name"], 64),
           "description": label(raw["description"], 240), "version": raw["version"], "providers": providers,
           **components}
    if len(json.dumps(out, ensure_ascii=False).encode()) > MAX_MANIFEST:
        raise Fault(400, "供应商清单不可超过 16 KiB")
    return out


def validate_installed(installed):
    try:
        if not isinstance(installed, dict) or len(installed) > MAX_INSTALLED:
            raise ValueError
        for key, item in installed.items():
            if not isinstance(key, str) or not isinstance(item, dict) or type(item.get("enabled")) is not bool:
                raise ValueError
            if BUNDLED_ID.fullmatch(key):
                # Removed bundles still have a valid receipt, but never supply their own content.
                _text(key, 67)
                if set(item) != {"enabled", "version"}:
                    raise ValueError
                _version(item["version"])
            else:
                if not LOCAL_ID.fullmatch(key) or "manifest" not in item:
                    raise ValueError
                item["manifest"] = validate_manifest(item["manifest"])
                if key != item["manifest"]["id"]:
                    raise ValueError
                if item["manifest"]["schema"] == 2:
                    permissions.validate_receipt(item)
                elif set(item) != {"enabled", "manifest"}:
                    raise ValueError
        return installed
    except (Fault, ValueError, OSError):
        raise Fault(409, "扩展记录无法读取，请检查本地扩展清单，现有记录已保留") from None


def _unavailable(key, entry):
    """A missing or older release must never stand in for the installed bundle."""
    return "version" in entry and (
        key not in BUNDLED or _version(entry["version"]) > _version(BUNDLED[key]["version"])
    )


def catalog(installed):
    items = []
    for key, spec in BUNDLED.items():
        entry = installed.get(key)
        if entry and _unavailable(key, entry):
            continue
        installed_version = entry["version"] if entry else None
        items.append({**spec, "id": key, "source": "bundled", "installed": bool(entry),
                      "enabled": bool(entry and entry["enabled"]), "installed_version": installed_version,
                      "update": bool(entry and _version(installed_version) < _version(spec["version"]))})
    for key, entry in installed.items():
        if _unavailable(key, entry):
            spec = BUNDLED.get(key)
            reason = "扩展由更高版本的 Avalon 安装" if spec else "当前版本的 Avalon 不含此扩展"
            items.append({
                "id": key, "name": spec["name"] if spec else key, "source": "bundled",
                "description": reason + "。本版仅可卸载，已创建的连接不受影响。",
                "type": "unavailable", "unavailable": True, "providers": [],
                "version": entry["version"], "installed_version": entry["version"],
                "installed": True, "enabled": False, "update": False,
            })
        elif key not in BUNDLED:
            spec = entry["manifest"]
            details = permissions.catalog_entry(entry) if spec["schema"] == 2 else dict(spec, type="provider")
            items.append({**details, "source": "local", "installed": True,
                          "enabled": entry["enabled"], "installed_version": spec["version"], "update": False})
    return {"items": items}


def apply_extension(installed, change):
    """Edit only the caller's validated, locked snapshot of the installation receipts."""
    allowed = {"kind", "id", "action"}
    action = change.get("action")
    key = change.get("id")
    if (not isinstance(key, str) or not isinstance(action, str)
            or action not in {"install", "enable", "disable", "uninstall", "update", "authorize", "rollback"}):
        raise Fault(400, "请指定扩展与操作")
    if action in {"authorize", "rollback"}:
        installed[key] = permissions.change_receipt(installed.get(key), change)
        return
    installing = action in {"install", "update"}
    if LOCAL_ID.fullmatch(key) and installing:
        allowed.add("manifest")
    if set(change) != allowed:
        raise Fault(400, "扩展操作字段无效，请检查供应商清单")
    old = installed.get(key)
    if old and _unavailable(key, old) and action != "uninstall":
        raise Fault(409, "本版无法使用该扩展，仅可卸载")
    if installing and key not in BUNDLED and not LOCAL_ID.fullmatch(key):
        raise Fault(400, "仅支持当前内置扩展或 local. 开头的供应商清单")
    if action == "install" and old:
        raise Fault(409, "这个扩展已经安装，更新时请提供更高版本")
    if action != "install" and not old:
        raise Fault(409, "尚未安装这个扩展，请刷新列表")
    if action == "enable" and key in BUNDLED and _version(old["version"]) < _version(BUNDLED[key]["version"]):
        raise Fault(409, "请先更新扩展，再启用当前版本")
    if installing:
        if not old and len(installed) >= MAX_INSTALLED:
            raise Fault(400, "最多同时安装 32 个扩展，请先移除不再使用的扩展")
        item = {"enabled": old["enabled"] if old else True}
        if key in BUNDLED:
            item["version"] = BUNDLED[key]["version"]
        else:
            item["manifest"] = validate_manifest(change["manifest"])
            if key != item["manifest"]["id"]:
                raise Fault(400, "清单与所选扩展标识不一致")
            if old and item["manifest"]["schema"] != old["manifest"]["schema"]:
                raise Fault(409, "不能用不同权限格式覆盖已有清单，请核对来源并另行安装")
            if item["manifest"]["schema"] == 2:
                item = permissions.receipt(item["manifest"], item["enabled"], old["manifest"] if old else None)
        if old and _version(item.get("manifest", item)["version"]) <= _version(old.get("manifest", old)["version"]):
            raise Fault(409, "只允许安装比当前版本更新的扩展")
        installed[key] = item
    elif action == "uninstall":
        del installed[key]
    elif "grants" in old:
        installed[key] = old | {"enabled": action == "enable", "serial": secrets.token_hex(16)}
    else:
        installed[key]["enabled"] = action == "enable"
