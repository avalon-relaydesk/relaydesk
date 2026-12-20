"""One-entry, reversible edits for two known Streamable HTTP clients.

Never back up a client's unrelated credentials into the registry. The receipt
tracks only which empty containers Avalon may remove on the last disconnect.
"""
from dataclasses import dataclass
import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
import tempfile
import tomllib

from . import gateway_profiles as files
from .agent_adapters import AGENT_MAP, _resolve_config_path
from .external_mcp_transport import token_variable
from .fs_compat import ensure_private_dir
from .model_config import _backup_path, _created_marker_path
from .store import Fault

CLIENTS = {"codex": "Codex", "cursor": "Cursor"}
_KEY = secrets.token_bytes(32)
_STALE = "客户端配置已变化，请重新预览。"


def _target(client):
    home = Path.home().resolve()
    target = _resolve_config_path(AGENT_MAP[client], home=home)
    if target is None:
        raise Fault(409, "客户端使用自定义目录，请在本机手动管理。")
    return home, target


def _read(home, target):
    if not target.is_relative_to(home) or ".." in target.parts:
        raise Fault(409, "请在本机核对客户端配置目录。")
    folder = home
    files._check_path(folder, directory=True)
    for component in target.relative_to(home).parts[:-1]:
        folder /= component
        files._check_path(folder, directory=True)
    files._check_path(target)
    if target.exists() and target.stat().st_nlink != 1:
        raise Fault(409, "不支持链接文件，请在本机手动管理。")
    return files._bytes(target)


def _binding(path):
    return hashlib.sha256(os.fsencode(os.path.normcase(path))).hexdigest()


def _unsafe_snapshot(raw, client, local_url, addresses):
    if not raw:
        return False
    try:
        data = _parse(raw.decode(), client)
        # Check parsed keys and values, including escaped names and credentials
        # still present under a renamed or manually edited entry.
        value = json.dumps(data, default=str).lower()
        if "avalon-ext-" in value or "avalon_mcp_" in value:
            return True
        entries = data.get("mcp_servers" if client == "codex" else "mcpServers", {})
        if not isinstance(entries, dict):
            return True
        for spec in entries.values():
            if not isinstance(spec, dict):
                continue
            url = spec.get("url")
            if not isinstance(url, str):
                continue
            if "RELAYDESK_ACTOR_TOKEN" in json.dumps(spec, default=str) and url != local_url:
                return True
            if url in addresses and any(k in spec for k in ("headers", "http_headers", "bearer_token_env_var")):
                return True
        return False
    except (Fault, ValueError, TypeError, RecursionError, OverflowError):
        return True


def guard_snapshot(client, items, local_url):
    """Never let a whole-file agent backup overwrite or resurrect a single-entry grant."""
    home, target = _target(client)
    affected = [i for i in items if client in i["clients"] and i["clients"][client]["location"] == _binding(target)]
    if affected:
        raise Fault(409, "请先在「资源库 → MCP 接入」撤销此客户端的外部接入，完成同步或恢复后再逐项接入。")
    urls = {i["url"] for i in items}
    if _unsafe_snapshot(_read(home, _backup_path(target)), client, local_url, urls):
        raise Fault(409, "旧备份可能恢复已撤销的外部接入或身份信息，请先在本机核对 .avalon-backup 文件。")
    if _unsafe_snapshot(_read(home, target), client, local_url, urls):
        raise Fault(409, "当前客户端配置包含外部 MCP 接入或无法安全核对，请先在本机检查。")
    files._check_path(_created_marker_path(target))


def _fields(text, start):
    """The full document has already passed strict JSON and duplicate-key checks."""
    decoder = json.JSONDecoder()
    pos = start + 1
    while True:
        while text[pos].isspace():
            pos += 1
        if text[pos] == "}":
            return
        key, offset = decoder.raw_decode(text, pos)
        value = text.index(":", offset) + 1
        while text[value].isspace():
            value += 1
        _, end = decoder.raw_decode(text, value)
        yield key, pos, value, end
        pos = end
        while text[pos].isspace():
            pos += 1
        if text[pos] == "}":
            return
        pos += 1


def _cursor_edit(text, entries, key, spec, removing, container):
    root = text.index("{")
    if entries is None or (removing and container and len(entries) == 1):
        key, spec = "mcpServers", {key: spec}
        start = root
    else:
        start = next(v for k, _, v, _ in _fields(text, root) if k == "mcpServers")
    fields = list(_fields(text, start))
    if removing:
        for i, (k, left, _, right) in enumerate(fields):
            if k == key:
                if i:
                    left = text.rindex(",", fields[i - 1][3], left)
                elif len(fields) > 1:
                    right = text.index(",", right) + 1
                return text[:left] + text[right:]
        raise ValueError
    _, end = json.JSONDecoder().raw_decode(text, start)
    pair = json.dumps({key: spec}, ensure_ascii=False)[1:-1]
    return text[:end - 1] + ("," if fields else "") + pair + text[end - 1:]


def _parse(text, client):
    if client == "codex":
        return tomllib.loads(text)
    return files.read_object(text.encode(), "mcp.json")


def _patch(raw, item, client, flags, removing):
    key = "avalon-ext-" + item["id"]
    spec = {"url": item["url"]}
    if item["auth"]:
        if client != "codex":
            raise Fault(400, "专属环境变量接入仅支持 Codex。")
        spec["bearer_token_env_var"] = token_variable(item)
    codex = client == "codex"
    group = "mcp_servers" if codex else "mcpServers"
    fragment = (f"[mcp_servers.{key}]\n" + "".join(f"{k} = {json.dumps(v)}\n" for k, v in spec.items())
                if codex else json.dumps({group: {key: spec}}, indent=2))
    base = "" if codex else "{}"
    text = raw.decode() if raw is not None else base
    data = _parse(text, client)
    entries = data.get(group)
    if group in data and not isinstance(entries, dict):
        raise ValueError
    if removing:
        if entries is None or key not in entries:
            # A renamed entry can still point to the old endpoint or retain
            # its dedicated identity. Never claim it was disconnected.
            references = json.dumps(data, default=str)
            variable = token_variable(item)
            if key in references or item["url"] in references or (variable and variable in references):
                raise Fault(409, "配置中仍有此实例的地址或身份引用，请先在客户端核对被更名的条目。")
            return raw, "此条目已不在客户端文件中，只清除接入记录。", flags
        if entries[key] != spec:
            raise Fault(409, "该条目已被其他程序修改，请手动核对后再撤销。")
    else:
        if entries is not None and key in entries:
            raise Fault(409, "客户端已有同名条目，无法覆盖。")
        if flags is None:
            flags = {"created": raw is None, "container": entries is None}

    if codex:
        block = "\n" + fragment
        if removing and text.count(block) != 1:
            raise ValueError
        updated = text.replace(block, "", 1) if removing else text + block
    else:
        updated = _cursor_edit(text, entries, key, spec, removing, flags["container"])
    # Verify the edit affected precisely one entry, including on unusual TOML layouts.
    if removing:
        del entries[key]
        if not entries and flags["container"]:
            del data[group]
    else:
        data.setdefault(group, {})[key] = spec
    if _parse(updated, client) != data:
        raise ValueError
    sign = "- " if removing else "+ "
    diff = "\n".join(sign + line for line in fragment.splitlines())
    after = None if removing and flags["created"] and updated == base else updated.encode()
    if after is not None and len(after) > files.PROFILE_LIMIT:
        raise ValueError
    return after, diff, flags


@dataclass
class Edit:
    home: Path
    target: Path
    before: bytes | None
    after: bytes | None
    flags: dict
    response: dict

    def commit(self):
        def unchanged():
            if _read(self.home, self.target) != self.before:
                raise Fault(409, _STALE)

        unchanged()
        if self.before == self.after:
            return
        if self.after is None:
            self.target.unlink()
            return
        if not self.target.parent.exists():
            ensure_private_dir(self.target.parent)
        unchanged()
        fd, name = tempfile.mkstemp(dir=self.target.parent, prefix=".avalon-mcp-")
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(self.after)
                handle.flush()
                os.fsync(handle.fileno())
            unchanged()
            if self.before is None:
                # Atomic create without clobbering a file created by another process.
                if os.name == "nt":
                    os.rename(name, self.target)
                else:
                    os.link(name, self.target)
            else:
                os.replace(name, self.target)
        finally:
            Path(name).unlink(missing_ok=True)


def prepare(items, item, client, revision):
    if not isinstance(client, str) or client not in CLIENTS:
        raise Fault(400, "请选择支持的客户端。")
    home, target = _target(client)
    location = _binding(target)
    flags = next((i["clients"][client] for i in items if client in i["clients"]), None)
    if flags and flags["location"] != location:
        raise Fault(409, "客户端目录已变化，请切回原配置目录后再管理接入。")
    raw = _read(home, target)
    removing = client in item["clients"]
    op = "revert" if removing else "apply"
    try:
        after, diff, flags = _patch(raw, item, client, flags, removing)
        flags = {**flags, "location": location}
    except (ValueError, IndexError, TypeError, RecursionError, OverflowError, StopIteration):
        raise Fault(409, "客户端配置格式异常或受管条目已变更，未改动文件。") from None
    binding = json.dumps([revision, item["id"], client, op, str(target), raw is None]).encode()
    ticket = hmac.new(_KEY, binding + b"\0" + (raw or b""), "sha256").hexdigest()
    label = "$CODEX_HOME/config.toml" if client == "codex" and os.environ.get("CODEX_HOME") else "~/" + target.relative_to(home).as_posix()
    return Edit(home, target, raw, after, flags, {
        "operation": op, "client": client, "diff": diff, "target": label, "preview": ticket,
    })
