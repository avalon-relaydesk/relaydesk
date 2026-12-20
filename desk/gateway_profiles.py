"""Private gateway profile edits and shared atomic file helpers."""
from __future__ import annotations

from contextlib import contextmanager
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import stat
import threading

from .fs_compat import atomic_write_bytes, ensure_private_dir
from .runtime import OwnerBusy, owner_file
from .store import Fault

PROFILE_LIMIT = 2 * 1024 * 1024
_PROFILE_FILES = ("gateway.json", "secrets.env", "gateway-bridge.json", "gateway.env")
# A revision is an opaque concurrency token. Never publish an unkeyed digest of user secrets.
_REVISION_KEY = secrets.token_bytes(32)
_lock = threading.RLock()


def _check_path(path: Path, *, directory=False):
    if not os.path.lexists(path):
        return
    info = path.lstat()
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    if (not kind(info.st_mode) or getattr(info, "st_file_attributes", 0)
            & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)):
        raise Fault(409, f"请检查 {path.name}，拒绝读取链接或特殊文件")
    if not directory and info.st_size > PROFILE_LIMIT:
        raise Fault(409, f"{path.name} 超出本地网关配置大小限制")


def _bytes(path):
    _check_path(path)
    try:
        with path.open("rb") as fh:
            data = fh.read(PROFILE_LIMIT + 1)
    except FileNotFoundError:
        return None
    except OSError:
        raise Fault(409, f"无法读取 {path.name}，请先检查本机权限") from None
    if len(data) > PROFILE_LIMIT:
        raise Fault(409, f"{path.name} 超出本地网关配置大小限制")
    return data


def _env_lines(raw, name):
    """Keep untouched text, whitespace and line endings exactly as the local operator wrote them."""
    from .model_gateway import unescape_env_double_quoted

    seen = set()
    try:
        for line in raw.decode("utf-8").splitlines(keepends=True):
            text = line.strip()
            if not text or text.startswith("#"):
                yield line, None, None
                continue
            key, equal, value = text.removeprefix("export ").partition("=")
            key, value = key.strip(), value.strip()
            if (not equal or not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]*", key)
                    or key in seen or "\0" in value):
                raise ValueError
            seen.add(key)
            if value and value[0] in {'"', "'"}:
                if len(value) < 2 or value[0] != value[-1]:
                    raise ValueError
                value = unescape_env_double_quoted(value[1:-1]) if value[0] == '"' else value[1:-1]
            yield line, key, value
    except (ValueError, UnicodeError):
        raise Fault(409, f"{name} 存在无效或重复的变量，请在本机检查，原文件已保留") from None


def read_env(path):
    path = Path(path)
    return {k: v for _, k, v in _env_lines(_bytes(path) or b"", path.name) if k is not None}


def merge_env(path, values):
    """Edit assigned values only. Input is a complete snapshot, with removed managed names absent."""
    from .gateway_bridge import _secrets_text

    raw = _bytes(path)
    if raw is None:
        return _secrets_text(values).encode("utf-8")
    pending = dict(values)
    lines = []
    newline = "\r\n" if b"\r\n" in raw else "\n"
    for line, key, value in _env_lines(raw, path.name):
        if key is None:
            lines.append(line)
        elif key in pending:
            updated = pending.pop(key)
            if updated == value:
                lines.append(line)
            else:
                lines.append(_secrets_text({key: updated}).split("\n", 1)[1].replace("\n", newline))
    if pending:
        if lines and not lines[-1].endswith(("\r", "\n")):
            lines.append(newline)
        lines.append(_secrets_text(pending).split("\n", 1)[1].replace("\n", newline))
    return "".join(lines).encode("utf-8")


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate key")
    return obj


def _invalid(value):
    raise ValueError("non-finite number")


def read_object(raw: bytes, name: str) -> dict:
    try:
        result = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique, parse_constant=_invalid)
        if not isinstance(result, dict):
            raise ValueError("not an object")
        # Reject unpaired surrogates and numbers that overflowed while parsing.
        json.dumps(result, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (ValueError, RecursionError, UnicodeError):
        raise Fault(409, f"{name} 格式异常，为避免覆盖请先在本机检查该文件") from None
    return result


def _check_gateway_shape(cfg):
    """Reject malformed containers before an unrelated edit can persist them.

    Keep validation structural. The native gateway handles routing semantics,
    and manual profiles can reference environment values unavailable to this UI.
    """
    routes, plugins = cfg.get("models"), cfg.get("plugins", [])
    error = "gateway.json 的路由或插件配置异常，已保留原文件，请先在本机检查"
    if not isinstance(routes, dict) or not routes or not isinstance(plugins, list):
        raise Fault(409, error)
    if "route_groups" in cfg:
        from .route_groups import validate

        try:
            validate(cfg["route_groups"], routes)
        except ValueError:
            raise Fault(409, "路由组配置异常，已保留原文件，请在本机检查") from None
    for entry in plugins:
        name = entry.get("type") if isinstance(entry, dict) else entry
        if not isinstance(name, str) or not name.strip():
            raise Fault(409, error)
    for route in routes.values():
        if not isinstance(route, dict):
            raise Fault(409, error)
        for field in ("retry_statuses", "rules"):
            if route.get(field) is not None and not isinstance(route[field], list):
                raise Fault(409, error)
        nodes = route.get("upstreams", [route])
        if not isinstance(nodes, list) or not nodes:
            raise Fault(409, error)
        for node in nodes:
            if not isinstance(node, dict):
                raise Fault(409, error)
            protocols = node.get("protocols", ["chat"])
            if (not isinstance(protocols, list) or not protocols
                    or any(not isinstance(p, str) or not p for p in protocols)):
                raise Fault(409, error)
            for ref in ("base_url_env", "model_env", "api_key_env"):
                if ref in node and not isinstance(node[ref], str):
                    raise Fault(409, error)


def revision(state) -> str:
    directory = Path(state) / "model-profiles"
    _check_path(directory, directory=True)
    digest = hmac.new(_REVISION_KEY, digestmod="sha256")
    for name in _PROFILE_FILES:
        data = _bytes(directory / name)
        if data is None:
            digest.update(b"-")
            continue
        digest.update(len(data).to_bytes(8, "big"))
        digest.update(data)
        if name.endswith(".json"):
            obj = read_object(data, name)
            if name == "gateway.json":
                _check_gateway_shape(obj)
        elif name.endswith(".env"):
            for _ in _env_lines(data, name):
                pass
    return digest.hexdigest()


@contextmanager
def reading(state):
    with _lock:
        initial = revision(state)
        yield initial
        if initial != revision(state):
            raise Fault(409, "网关配置刚刚发生变化，请刷新后重试")


@contextmanager
def writer_lock(state):
    """Coordinate edits with earlier releases, without reading unrelated profiles."""
    directory = Path(state) / "model-profiles"
    with _lock:
        _check_path(directory, directory=True)
        ensure_private_dir(directory, parents=True, exist_ok=True)
        lock_file = directory / "gateway-edit.sqlite"
        _check_path(lock_file)
        try:
            with owner_file(lock_file):
                yield
        except OwnerBusy:
            raise Fault(409, "其他窗口正在保存网关配置，请稍后刷新再试") from None


@contextmanager
def writing(state, expected=None):
    with writer_lock(state):
        current = revision(state)
        if expected is not None and current != expected:
            raise Fault(409, "网关配置已由其他窗口或进程修改，请刷新并核对最新内容后重试")
        yield


def encode_json(obj) -> bytes:
    try:
        data = (json.dumps(obj, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")
    except (TypeError, ValueError, RecursionError):
        raise Fault(400, "网关配置中有无法保存的字段") from None
    if len(data) > PROFILE_LIMIT:
        raise Fault(400, "网关配置过大，请减少条目后重试")
    return data


def commit(changes: dict[Path, bytes]):
    """Validate every destination first, and undo earlier replacements on I/O failure."""
    before = {path: _bytes(path) for path in changes}
    written = []
    try:
        for path, data in changes.items():
            if before[path] == data:
                continue
            if len(data) > PROFILE_LIMIT:
                raise Fault(400, f"{path.name} 超出本地网关配置大小限制")
            atomic_write_bytes(path, data, mode=0o600)
            written.append(path)
    except (OSError, Fault) as exc:
        restore({path: before[path] for path in written})
        if isinstance(exc, Fault):
            raise
        raise Fault(500, "无法保存网关配置，已保留原版本。请检查本机目录权限和磁盘空间") from None
    return {path: before[path] for path in written}


def restore(originals):
    """Undo replacements made under the same writer lock."""
    for path, raw in reversed(originals.items()):
        try:
            if raw is None:
                path.unlink(missing_ok=True)
            else:
                atomic_write_bytes(path, raw, mode=0o600)
        except OSError:
            raise Fault(500, "网关配置恢复未完成，请检查本机配置文件再启动") from None
