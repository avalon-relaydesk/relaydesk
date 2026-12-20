"""Local owner registry. Merely opening a page never contacts an MCP endpoint or a client."""
from contextlib import contextmanager
import hmac
import os
from pathlib import Path
import re
import secrets
import sqlite3
import threading
import time

from . import external_mcp_clients as clients, external_mcp_transport as transport
from . import gateway_bridge, gateway_profiles as files
from .fs_compat import atomic_write_bytes, ensure_private_dir
from .gateway_changes import contains_credential
from .runtime import OwnerBusy, owner_file
from .server_auth import _is_loopback_hostname
from .store import Fault

_ROOT = "/api/external-mcp"
_KEY = secrets.token_bytes(32)
_LOCK = threading.Lock()
_LIMIT = 32
_LIFETIME = 600
_AUTH_CHECKS = {}
_STATES = {"ok", "blocked", "offline", "invalid", "denied", "expired", "missing_token", "timeout"}


def _require(ok, message="请检查实例参数。", status=400):
    if not ok:
        raise Fault(status, message)


def _local_owner(server, actor):
    address = getattr(server, "server_address", None)
    host = address[0] if address else getattr(server, "_bind_host", "")
    store = server.store
    if (not actor or actor != store.owner_id or server.worker_only or getattr(server, "authority", "")
            or not _is_loopback_hostname(host) or store.is_collaborator(actor)):
        raise Fault(403, "仅本机机主可管理外部 MCP。")
    store.check_access(actor)


def _address(server, url, auth):
    address = getattr(server, "server_address", None)
    ports = {getattr(server, name, None) for name in (
        "mcp_http_port", "mcp_port", "server_port", "saber_port", "model_gateway_port")}
    if address:
        ports.add(address[1])
    ports.add(getattr(getattr(server, "peer_server", None), "server_port", None))
    ports.add(gateway_bridge._managed_info(server.state)[3])
    endpoint = transport.endpoint(url, ports)
    _require(type(auth) is bool and (not auth or endpoint.startswith("https://")),
             "带 Bearer 身份的实例只允许公网 HTTPS。")
    return endpoint


def _known(server, exclude=""):
    # Startup values only. A broken model profile must never disable MCP management.
    values = [getattr(server, "model_gateway_key", None)]
    values.extend(value for name, value in os.environ.items() if name != exclude and
                  (name.startswith("AVALON_MCP_") or name.endswith(("_KEY", "_TOKEN", "_SECRET", "_PASSWORD"))))
    return tuple(value for value in values if isinstance(value, str) and len(value) >= 8)


def _protect(server, name, url):
    _require(not contains_credential([name, url], _known(server)),
             "名称或地址中可能有本机凭据，请移除后重试。")


def _check_token(server, row):
    variable = transport.token_variable(row)
    if variable:
        value = os.environ.get(variable, "")
        _require(not value or value not in _known(server, exclude=variable),
                 "专属变量不可复用其他服务的身份令牌。")


def _identity(row):
    """A token change or process restart invalidates a previous authenticated check."""
    variable = transport.token_variable(row)
    value = os.environ.get(variable, "")
    return hmac.new(_KEY, (variable + "\0" + value).encode("utf-8", "surrogatepass"), "sha256").digest() if value else None


def _hide_names(info, known):
    if not info or info["status"] != "ok":
        return info
    visible = [name for name in info["tools"] if not contains_credential(name, known)]
    return {**info, "tools": visible, "hidden": info["hidden"] + len(info["tools"]) - len(visible)}


def _name(value):
    _require(isinstance(value, str) and 1 <= len(value.strip()) <= 48
             and re.fullmatch(r"[\w .()（）-]+", value) and not transport.sensitive(value),
             "名称请使用 1 至 48 个文字、数字、空格或简单标点，不要含凭据。")
    return value.strip()


def _valid_check(info):
    if info is None:
        return True
    if (not isinstance(info, dict) or type(info.get("at")) is not int
            or info.get("status") not in _STATES):
        return False
    if info["status"] != "ok":
        return set(info) == {"at", "status"}
    return (set(info) == {"at", "status", "tools", "protocol", "hidden"}
            and info["protocol"] in transport._PROTOCOLS and type(info["hidden"]) is int
            and isinstance(info["tools"], list) and 0 <= info["hidden"] <= 128 - len(info["tools"])
            and all(map(transport.visible_name, info["tools"])))


def _validate(record):
    try:
        items = record["items"]
        if (not isinstance(items, list) or len(items) > _LIMIT or set(record) != {"items", "nonce"}
                or not re.fullmatch(r"[0-9a-f]{24}", record["nonce"])):
            raise ValueError
        seen, addresses = set(), set()
        for row in items:
            if (not isinstance(row, dict) or set(row) != {"id", "name", "url", "auth", "enabled", "clients", "check"}
                    or not re.fullmatch(r"[a-f0-9]{20}", row["id"]) or row["id"] in seen
                    or type(row["auth"]) is not bool or type(row["enabled"]) is not bool
                    or _name(row["name"]) != row["name"] or transport.endpoint(row["url"]) != row["url"]
                    or row["url"] in addresses or (row["auth"] and not row["url"].startswith("https://"))
                    or not isinstance(row["clients"], dict) or not _valid_check(row["check"])):
                raise ValueError
            for key, flags in row["clients"].items():
                if (key not in clients.CLIENTS or not isinstance(flags, dict)
                        or set(flags) != {"created", "container", "location"}
                        or not re.fullmatch(r"[0-9a-f]{64}", flags["location"])
                        or type(flags["created"]) is not bool or type(flags["container"]) is not bool):
                    raise ValueError
            seen.add(row["id"])
            addresses.add(row["url"])
        return items
    except (ValueError, TypeError, KeyError, Fault):
        raise Fault(409, "外部 MCP 记录格式异常，请先在本机检查，已保留原文件。") from None


def _revision(raw):
    return hmac.new(_KEY, raw or b"", "sha256").hexdigest()


def _read(path):
    files._check_path(path.parent, directory=True)
    raw = files._bytes(path)
    return ([] if raw is None else _validate(files.read_object(raw, path.name))), _revision(raw)


def _save(path, items):
    record = {"items": items, "nonce": secrets.token_hex(12)}
    _validate(record)
    raw = files.encode_json(record)
    files._check_path(path)
    atomic_write_bytes(path, raw)
    return _revision(raw)


@contextmanager
def _writer(path):
    if not _LOCK.acquire(blocking=False):
        raise Fault(409, "另一项 MCP 操作正在进行，请稍后刷新。")
    try:
        files._check_path(path.parent, directory=True)
        ensure_private_dir(path.parent)
        guard = path.parent / "edit.sqlite"
        files._check_path(guard)
        with owner_file(guard):
            yield
    finally:
        _LOCK.release()


def _fresh(row):
    info = row["check"]
    return bool(row["enabled"] and info and info["status"] == "ok"
                and (not row["auth"] or _AUTH_CHECKS.get(row["id"], b"") == _identity(row))
                and 0 <= time.time() - info["at"] < _LIFETIME)


@contextmanager
def guard_agent_write(server, path, payload):
    """Serialize potentially overlapping local client writes with the instance registry."""
    data = payload if isinstance(payload, dict) else {}
    key = data.get("agent_id") or data.get("id")
    client = key.strip() if isinstance(key, str) else ""
    writing = path == "/api/agents/restore" or (path == "/api/agents/sync" and data.get("dry_run", True) is not True)
    if client not in clients.CLIENTS or not writing:
        yield
        return
    from .connection_ports import _mcp

    registry = Path(server.state) / "external-mcp" / "instances.json"
    try:
        with _writer(registry):
            items, _ = _read(registry)
            clients.guard_snapshot(client, items, _mcp(server, False)["url"])
            yield
    except (OwnerBusy, OSError, sqlite3.Error):
        raise Fault(409, "无法独占核对客户端配置，请稍后再试。") from None


def _public(server, items, revision):
    result, known = [], _known(server)
    for row in items:
        hidden = contains_credential([row["name"], row["url"]], known)
        entry = {**row, "clients": sorted(row["clients"]), "verified": _fresh(row),
                 "token_env": transport.token_variable(row), "check": _hide_names(row["check"], known)}
        if hidden:
            entry.update(name="已隐藏敏感登记", url="", token_env="", verified=False, check=None, redacted=True)
        result.append(entry)
    return {"items": result, "revision": revision, "limit": _LIMIT}


def _match(supplied, expected):
    return (isinstance(supplied, str) and supplied.isascii() and len(supplied) == len(expected)
            and hmac.compare_digest(supplied, expected))


def _edit(server, data, items, row):
    action = data["action"]
    if action in ("create", "update"):
        allowed = {"revision", "action", "name", "url", "auth"}
        if action == "update":
            allowed.add("id")
        _require(not data.keys() - allowed and {"name", "url"} <= data.keys())
        name, auth = _name(data["name"]), data.get("auth", row["auth"] if row else False)
        url = _address(server, data["url"], auth)
        _protect(server, name, url)
        _require(not any(i is not row and i["url"] == url for i in items), "该地址已经登记。", 409)
        if not row:
            _require(len(items) < _LIMIT, "外部 MCP 数量已达上限。")
            row = {"id": secrets.token_hex(10), "enabled": True, "clients": {}, "check": None}
            items.append(row)
        elif row["url"] != url or row["auth"] != auth:
            _require(not row["clients"], "请先逐项撤销客户端接入，再修改地址或身份。", 409)
            row["check"] = None
            _AUTH_CHECKS.pop(row["id"], None)
        row.update(name=name, url=url, auth=auth)
    else:
        _require(set(data) == {"revision", "action", "id"} and action in ("enable", "disable", "delete"))
        _require(not row["clients"], "请先逐项撤销客户端接入。", 409)
        _AUTH_CHECKS.pop(row["id"], None)
        if action == "delete":
            items.remove(row)
        else:
            row.update(enabled=action == "enable", check=None)


def _change(server, path, op, data):
    items, revision = _read(path)
    _require(_match(data.get("revision"), revision), "实例列表已变化，请刷新后再操作。", 409)
    row = None
    if op != "edit" or data.get("action") != "create":
        row = next((r for r in items if r["id"] == data.get("id")), None)
        _require(row, "实例不存在，请刷新。", 404)
    if op == "edit":
        _require("action" in data)
        _edit(server, data, items, row)
    elif op == "check":
        _require(set(data) == {"revision", "id"})
        _require(row["enabled"], "该实例已停用。", 409)
        _address(server, row["url"], row["auth"])
        _protect(server, row["name"], row["url"])
        _check_token(server, row)
        identity = _identity(row) if row["auth"] else None
        result = _hide_names(transport.check(row), _known(server))
        if row["auth"]:
            _AUTH_CHECKS.pop(row["id"], None)
            if result["status"] == "ok" and identity:
                if len(_AUTH_CHECKS) >= _LIMIT:
                    _AUTH_CHECKS.pop(next(iter(_AUTH_CHECKS)))
                _AUTH_CHECKS[row["id"]] = identity
        row["check"] = {**result, "at": int(time.time())}
    else:
        keys = {"revision", "id", "client"}
        _require(set(data) == (keys if op == "preview" else keys | {"confirm", "preview"}))
        client = data["client"]
        _require(isinstance(client, str) and client in clients.CLIENTS)
        if client not in row["clients"]:
            _require(_fresh(row), "请先检查该实例，核对成功后十分钟内可接入。", 409)
            _address(server, row["url"], row["auth"])
            _protect(server, row["name"], row["url"])
            _check_token(server, row)
        edit = clients.prepare(items, row, client, revision)
        if op == "preview":
            if contains_credential(edit.response["diff"], _known(server)):
                _require(edit.response["operation"] == "revert", "无法安全显示本次预览。")
                edit.response["diff"] = "- 仅移除此实例的受管条目，已隐藏敏感信息。"
            return edit.response
        _require(data["confirm"] is True and edit.response["operation"] == op
                 and _match(data["preview"], edit.response["preview"]), "客户端配置已变化，请重新预览。", 409)
        if op == "apply":
            # Record ownership before adding the entry. A crash can leave a
            # receipt without a file, which can safely be cleared via Revert.
            row["clients"][client] = edit.flags
            revision = _save(path, items)
            try:
                edit.commit()
            except (Fault, OSError):
                del row["clients"][client]
                _save(path, items)
                raise
            return _public(server, items, revision)
        edit.commit()
        del row["clients"][client]
    return _public(server, items, _save(path, items))


def handle(server, actor, method, path, data, query=""):
    _local_owner(server, actor)
    _require(not query, "此接口不接受查询参数。")
    registry = Path(server.state) / "external-mcp" / "instances.json"
    try:
        if path == _ROOT and method == "GET":
            return _public(server, *_read(registry))
        op = path.removeprefix(_ROOT + "/")
        if path == _ROOT:
            _require(method == "PUT", "请使用 GET 或 PUT。", 405)
            op = "edit"
        else:
            _require(path.startswith(_ROOT + "/") and op in {"check", "preview", "apply", "revert"},
                     "没有此 MCP 操作。", 404)
            _require(method == "POST", "此操作仅支持 POST。", 405)
        _require(isinstance(data, dict))
        with _writer(registry):
            return _change(server, registry, op, data)
    except OwnerBusy:
        raise Fault(409, "另一窗口正在修改外部 MCP，请稍后刷新。") from None
    except (OSError, sqlite3.Error):
        raise Fault(409, "无法访问外部 MCP 记录或客户端配置，请核对本机权限后刷新。") from None
