"""Resolve the relay owner from the trusted installation roster."""
import json
import os
from pathlib import Path
import tempfile
import threading

from .fs_compat import atomic_replace, ensure_private_file_permissions

_OWNER_WRITE_LOCK = threading.Lock()


def owner_id(identities):
    users = [actor for actor, info in identities.items() if info.get("role") == "user"]
    marked = [actor for actor in users if identities[actor].get("is_owner") is True]
    if len(marked) == 1:
        return marked[0]
    if marked or any("is_owner" in identities[actor] for actor in users):
        return None
    # Original single-user installations retain their stored ID and existing receipts.
    return users[0] if len(users) == 1 else None


def installation_owner(state):
    identities = json.loads((Path(state) / "identities.json").read_text(encoding="utf-8"))
    actor = owner_id(identities)
    if not actor:
        raise ValueError("请在本机身份目录的唯一机主用户上显式设置 is_owner")
    return actor


def ensure_explicit_owner(state):
    """Idempotently persist explicit is_owner=true on a legacy single-user identities.json."""
    state_dir = Path(state)
    id_path = state_dir / "identities.json"
    with _OWNER_WRITE_LOCK:
        if id_path.is_symlink():
            raise ValueError("拒绝通过符号链接读写 identities.json")
        identities = json.loads(id_path.read_text(encoding="utf-8"))
        if not isinstance(identities, dict):
            raise ValueError("identities.json 格式无效")
        actor = owner_id(identities)
        if not actor:
            raise ValueError("请在本机身份目录的唯一机主用户上显式设置 is_owner")
        if identities[actor].get("is_owner") is True:
            return actor
        identities[actor]["is_owner"] = True
        payload = (json.dumps(identities, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        fd, tmp_name = tempfile.mkstemp(dir=state_dir, prefix=".identities-")
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            ensure_private_file_permissions(tmp_name, 0o600)
            atomic_replace(tmp_name, id_path)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        return actor
