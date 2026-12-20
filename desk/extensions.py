"""Owner-only workspace extensions. No model process is needed for local installation."""
from contextlib import contextmanager
import hmac
from pathlib import Path
import re
import secrets
import sqlite3
import threading

from . import extension_permissions as permissions
from . import gateway_extensions as catalog
from . import gateway_profiles as files
from .fs_compat import ensure_private_dir
from .runtime import OwnerBusy, owner_file
from .store import Fault


_REVISION_KEY = secrets.token_bytes(32)
_lock = threading.RLock()


def _read(state):
    # Old receipts are a read-only migration source. An empty new receipt takes
    # precedence as well, so uninstalling the last item cannot revive old data.
    root = Path(state)
    for path in (root / "extensions" / "installed.json", root / "model-profiles" / "gateway-extensions.json"):
        try:
            files._check_path(path.parent, directory=True)
            raw = files._bytes(path)
        except OSError:
            raise Fault(409, "无法读取扩展记录，请检查本机目录权限") from None
        if raw is not None:
            items = catalog.validate_installed(files.read_object(raw, path.name))
            if path.name != "installed.json" and any("grants" in item for item in items.values()):
                raise Fault(409, "旧版网关收据不能授予工作台扩展权限")
            return items, _revision(raw)
    return {}, _revision(b"")


def _revision(raw):
    return hmac.new(_REVISION_KEY, raw, digestmod="sha256").hexdigest()


@contextmanager
def _writer(state):
    folder = Path(state) / "extensions"
    with _lock:
        try:
            files._check_path(folder, directory=True)
            ensure_private_dir(folder, parents=True, exist_ok=True)
            guard = folder / "edit.sqlite"
            files._check_path(guard)
            with owner_file(guard):
                yield folder / "installed.json"
        except OwnerBusy:
            raise Fault(409, "另一窗口正在保存扩展，请刷新后重试") from None
        except (OSError, sqlite3.Error):
            raise Fault(409, "无法保存扩展，请检查本机目录权限后重试") from None


def _public(server, installed, revision, environ):
    rows = catalog.catalog(installed)["items"]
    response = {"ok": True, "revision": revision, "items": rows}
    if any(row["source"] == "local" for row in rows):
        from . import gateway_bridge as bridge
        from .gateway_changes import contains_credential

        # Only locally supplied public metadata needs comparison with custom
        # credentials. Bundles are still available when a profile needs repair.
        try:
            masks = bridge._catalog_credentials(server, environ)
        except (Fault, OSError):
            masks = None
            response["warning"] = "暂时无法核对凭据，已隐藏本地导入的扩展。"
        visible = []
        for row in rows:
            if row["source"] != "local":
                visible.append(row)
                continue
            if masks is None:
                continue
            if row.get("schema") == 2:
                item = installed[row["id"]]
                if contains_credential(item["manifest"], masks):
                    # A credential may have changed since installation. Keep a safe
                    # revoke/uninstall control without exposing any manifest content.
                    row = {
                        "id": row["id"], "schema": 2, "digest": item["digest"], "source": "local",
                        "name": "已隐藏的扩展", "description": "清单中可能包含本机凭据。仅可撤销权限或卸载。",
                        "type": "restricted", "restricted": True, "has_grants": bool(item["grants"]),
                        "installed": True, "enabled": False, "providers": [], "grants": [], "requested": [],
                    }
                elif "previous" in item and contains_credential(item["previous"], masks):
                    row["previous_version"] = None
                    row["history_hidden"] = True
            if not contains_credential(row, masks):
                visible.append(row)
        response["items"] = visible
        if masks is not None and len(response["items"]) < len(rows):
            response["warning"] = "为保护本机凭据，已隐藏部分导入扩展。请在本机核对清单内容。"
    for row in response["items"]:
        if row["enabled"] and not row["update"] and row["providers"]:
            # A draft depends on its source extension, not the entire directory.
            # Cover same-version replacements after an uninstall/reinstall too.
            source = [row["id"], row["version"], row["providers"]]
            if row.get("schema") == 2:
                source.append(installed[row["id"]]["serial"])
            row["template_revision"] = _revision(files.encode_json(source))
    return response


def snapshot(server, environ=None):
    installed, revision = _read(server.state)
    return _public(server, installed, revision, environ)


@contextmanager
def using_template(server, expected, environ=None):
    """Under the gateway writer lock, keep the selected template valid through commit."""
    if not isinstance(expected, str) or not re.fullmatch(r"[0-9a-f]{64}", expected):
        raise Fault(400, "供应商模板版本无效，请重新选择模板。")
    with _writer(server.state):
        if not any(row.get("template_revision") == expected for row in snapshot(server, environ)["items"]):
            raise Fault(409, "供应商模板已变更、停用或卸载，请关闭此窗口并重新选择模板。")
        yield


@contextmanager
def _migration_lock(state, gateway_locked):
    """Only the first write from an old receipt needs the legacy writer lock."""
    folder = Path(state) / "extensions"
    legacy = Path(state) / "model-profiles"
    files._check_path(folder, directory=True)
    if not gateway_locked and not (folder / "installed.json").exists():
        files._check_path(legacy, directory=True)
        if (legacy / "gateway-extensions.json").exists():
            # Lock order is identical in the legacy API and template editor.
            with files.writer_lock(state):
                yield
            return
    yield


def save(server, data, environ=None, *, gateway_locked=False):
    from . import gateway_bridge as bridge

    if not isinstance(data, dict) or set(data) - {"revision", "change"}:
        raise Fault(400, "请只提交一项扩展变更")
    change = data.get("change")
    if not isinstance(change, dict) or change.get("kind") != "extension":
        raise Fault(400, "请指定扩展操作")
    expected = data.get("revision")
    if not isinstance(expected, str) or not expected:
        raise Fault(409, "缺少扩展版本，请刷新后重试")
    with _migration_lock(server.state, gateway_locked), _writer(server.state) as path:
        installed, revision = _read(server.state)
        if expected != revision:
            raise Fault(409, "扩展已由其他窗口或进程修改，请刷新并核对最新内容后重试")
        key = change.get("id")
        if not isinstance(key, str):
            raise Fault(400, "请指定扩展标识")
        old = installed.get(key)
        manifest = change.get("manifest")
        if gateway_locked and ("grants" in (old or {}) or (isinstance(manifest, dict) and manifest.get("schema") == 2)
                               or change.get("action") in ("authorize", "rollback")):
            raise Fault(403, "请在工作台扩展页管理需要授权的插件")
        if "manifest" in change:
            bridge._check_catalog_request(server, change["manifest"], environ)
        catalog.apply_extension(installed, change)
        entry = installed.get(key)
        action = change["action"]
        adding = action == "authorize" and set(entry["grants"]) - set(old["grants"])
        if entry and "manifest" in entry and (action in ("enable", "rollback") or adding):
            bridge._check_catalog_request(server, entry["manifest"], environ)
        raw = files.encode_json(installed)
        audit = permissions.audit_change(path.parent, action, old, entry)
        # Also guard against manual edits outside the two writers.
        if _read(server.state)[1] != expected:
            raise Fault(409, "保存期间扩展记录已改变，请刷新后重试")
        files.commit({path: raw, **audit})
    return _public(server, installed, _revision(raw), environ)


def _render(server, actor, data):
    from . import gateway_bridge as bridge

    fields = {"id", "revision", "surface"}
    if not isinstance(data, dict) or data.get("surface") not in ("page", "widget", "navigate", "review"):
        raise Fault(400, "无效的扩展操作")
    if data["surface"] == "navigate":
        fields.add("target")
    if data.keys() != fields or any(not isinstance(value, str) for value in data.values()):
        raise Fault(400, "请提交扩展标识、当前版本和已声明的操作")
    with _writer(server.state) as path:
        installed, revision = _read(server.state)
        if data["revision"] != revision:
            raise Fault(409, "扩展已变更，请刷新后重试")
        item = installed.get(data["id"])
        if not item or "grants" not in item:
            raise Fault(404, "此扩展不可用")
        bridge._check_catalog_request(server, item["manifest"])
        if data["surface"] == "review" and item.get("previous"):
            try:
                bridge._check_catalog_request(server, item["previous"])
            except Fault as exc:
                if exc.status != 400:
                    raise
                return {"manifest": item["manifest"], "previous": None, "history_hidden": True}
        result, used = permissions.project(server, actor, item, data)
        if used:
            files.commit(permissions.audit_change(path.parent, data["surface"], item, item, used))
        return result


def handle(server, actor, method, path, data):
    server.store.check_access(actor)
    if server.worker_only or not actor or actor != server.store.owner_id:
        raise Fault(403, "只有本机机主可以管理扩展")
    if path == "/api/extensions":
        if method == "GET":
            return snapshot(server)
        if method == "PUT":
            return save(server, data)
        raise Fault(405, "扩展目录仅支持 GET / PUT")
    if path == "/api/extensions/audit":
        if method != "GET":
            raise Fault(405, "审计记录仅支持 GET")
        from . import gateway_bridge as bridge

        folder = Path(server.state) / "extensions"
        files._check_path(folder, directory=True)
        rows = permissions.audit_rows(folder / "audit.json")
        if rows:
            bridge._check_catalog_request(server, rows)
        return {"events": rows}
    if path == "/api/extensions/render":
        if method != "POST":
            raise Fault(405, "扩展操作仅支持 POST")
        return _render(server, actor, data)
    if path not in {"/api/extensions/manifest", "/api/extensions/discover", "/api/extensions/translate"}:
        raise Fault(404, "未找到扩展接口")
    if method != "POST":
        raise Fault(405, "此扩展操作仅支持 POST")
    from . import gateway_bridge as bridge

    if path == "/api/extensions/translate":
        from .gateway_translation import translate

        if isinstance(data, dict) and isinstance(data.get("revision"), str):
            data = data | {"revision": data["revision"].partition(".")[0]}
        return translate(server, data)
    bridge._check_catalog_request(server, data)
    if path == "/api/extensions/manifest":
        return catalog.validate_manifest(data)
    from .gateway_registry import discover

    result = discover(data)
    if "manifest" in result:
        # A package can supply new public fields after the outbound query check.
        bridge._check_catalog_request(server, result["manifest"])
    return result
