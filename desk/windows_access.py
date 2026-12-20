"""Authenticated owner view of the Windows receiver published for a single paired member."""
import re

from . import trusted_device, windows_package
from .pair_registry import ACTOR
from .store import Fault


def handle(server, owner, actor, method, data):
    if (server.worker_only or not server.allow_windows_setup or owner != server.store.owner_id
            or server.identities[owner]["role"] != "user"):
        raise Fault(403, "只有机主可以在本机协作台管理 Windows 接入")
    server.store.check_access(owner)
    if not ACTOR.fullmatch(actor) or actor in {"owner", "relay"}:
        raise Fault(404, "找不到该接单设备")
    grant = trusted_device.status(server.state, actor)
    if grant["scope"] not in server.identities[owner]["scopes"]:
        raise Fault(403, "此设备超出机主的项目授权范围")
    release = windows_package.current_release(server.state, actor)
    if method == "POST":
        if (set(data) != {"fingerprint", "revision"} or not isinstance(data["fingerprint"], str)
                or not re.fullmatch(r"rd1-[0-9a-f]{64}", data["fingerprint"])
                or not isinstance(data["revision"], str) or not re.fullmatch(r"[0-9a-f]{64}", data["revision"])):
            raise Fault(400, "长期接单须提交已核对的设备指纹和授权版本")
        grant = trusted_device.enable(server.state, actor, expected_revision=data["revision"],
                                      expected_fingerprint=data["fingerprint"])
    elif method != "GET" or data:
        raise Fault(400, "Windows 接入请求格式不符")
    return release | {"scope": grant["scope"], "fingerprint": grant["fingerprint"],
                      "revision": grant["revision"], "status": grant["status"]}
