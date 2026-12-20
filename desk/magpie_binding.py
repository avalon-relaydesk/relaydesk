"""默认关闭的可选实验连接器（Optional experimental connector — disabled by default）.

Read one operator-selected local v1 chat-session binding as a candidate for a local
native check. Requires explicit operator opt-in via
``AVALON_ENABLE_EXPERIMENTAL_BRIDGES=1`` before live activation.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import uuid

EXPERIMENTAL_BRIDGE_ENV = "AVALON_ENABLE_EXPERIMENTAL_BRIDGES"
OPTIONAL_EXPERIMENTAL_CONNECTOR = True


class BindingUnavailable(ValueError):
    """Safe to display or persist as a short diagnostic without private record fields."""


def is_experimental_bridge_enabled(environ=None) -> bool:
    """Return True only when ``AVALON_ENABLE_EXPERIMENTAL_BRIDGES=1`` is explicitly set."""
    env = os.environ if environ is None else environ
    raw = str(env.get(EXPERIMENTAL_BRIDGE_ENV, "")).strip().lower()
    return raw in {"1", "true", "yes", "on"}


def require_experimental_bridge(environ=None) -> None:
    """Guard entrypoints for this default-off optional experimental connector."""
    if not is_experimental_bridge_enabled(environ):
        raise BindingUnavailable(
            "该实验性连接器默认关闭；如需在受控本机显式启用，请设置环境变量 AVALON_ENABLE_EXPERIMENTAL_BRIDGES=1"
        )


def _record_name(root):
    return hashlib.sha256(root.encode("utf-8")).hexdigest()[:40] + ".json"


def _default_folder():
    override = os.environ.get("MAGPIE_CHAT_SESSION_DIR")
    if override:
        return Path(override)
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData/Local")
    else:
        base = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    return base / "MagpieLocalReview/chat-sessions"


def _load(path):
    try:
        attrs = path.lstat()
        if (not stat.S_ISREG(attrs.st_mode)
                or getattr(attrs, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise BindingUnavailable("绑定记录须为普通本地文件")
        # Upstream measures its 12000 limit in JS UTF-16 units; bound bytes before decoding.
        with path.open("rb") as stream:
            raw = stream.read(48001)
        if len(raw) > 48000:
            raise BindingUnavailable("Magpie 绑定记录超出预期大小")
        data = json.loads(raw.decode("utf-8-sig"))
    except FileNotFoundError:
        raise BindingUnavailable("所选测试项目没有可读取的 Magpie 绑定记录") from None
    except (OSError, UnicodeError, json.JSONDecodeError, RecursionError):
        raise BindingUnavailable("无法读取所选 Magpie 绑定记录") from None
    if not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != 1:
        raise BindingUnavailable("Magpie 绑定记录版本或格式未识别，请重新运行绑定兼容测试")
    return data


def candidate_for(project, record=None, *, require_opt_in=False):
    """Return the private UUID; callers still verify it via Codex in this exact cwd.

    Optional experimental connector (disabled by default): requires
    ``AVALON_ENABLE_EXPERIMENTAL_BRIDGES=1`` in production. Read exactly one
    project record. Do not enumerate Desktop history, register projects, submit
    externally, or transfer any conversation data.
    """
    if require_opt_in:
        require_experimental_bridge()
    elif not is_experimental_bridge_enabled() and not os.environ.get("MAGPIE_CHAT_SESSION_DIR"):
        require_experimental_bridge()
    try:
        directory = Path(project).resolve(strict=True)
    except (OSError, RuntimeError):
        raise BindingUnavailable("本机测试项目目录不可用") from None
    path = Path(record) if record is not None else _default_folder() / _record_name(str(directory))
    if not re.fullmatch(r"[a-f0-9]{40}\.json", path.name):
        raise BindingUnavailable("请选择 Magpie 为该测试目录保存的原始绑定记录")
    data = _load(path)
    linked = data.get("linkedRoot")
    try:
        matches = (isinstance(linked, str) and os.path.isabs(linked)
                   and _record_name(linked) == path.name and os.path.samefile(linked, directory))
    except (OSError, ValueError):
        matches = False
    if not matches:
        raise BindingUnavailable("Magpie 记录的本机目录与所选项目不匹配")
    active = data.get("active")
    generation = data.get("generation")
    if (not isinstance(active, dict) or type(generation) is not int or generation < 1
            or type(active.get("generation")) is not int or active["generation"] != generation
            or not isinstance(active.get("taskId"), str) or not active["taskId"]
            or not isinstance(active.get("url"), str) or not re.fullmatch(
                r"https://chatgpt\.com/(?:g/g-p-[\w-]+/)?c/[\w-]{8,}", active["url"], re.ASCII)):
        raise BindingUnavailable("Magpie 记录缺少可核对的有效绑定代次")
    checkpoint = data.get("checkpoint")
    if data.get("pending") is not None or not isinstance(checkpoint, dict) or checkpoint.get("taskId") != active["taskId"]:
        raise BindingUnavailable("Magpie 有未完成的配对或检查点与当前绑定不一致")
    launch = data.get("launch")
    # Even an idle native CLI can have an active Magpie job at INIT.
    if checkpoint.get("protocolState") != "DONE" or checkpoint.get("waitingFor") != "none":
        raise BindingUnavailable("Magpie 记录中仍有未结束的工作，请先核对原任务")
    if launch is not None and (not isinstance(launch, dict) or launch.get("taskId") != active["taskId"]
            or launch.get("chatUrl") != active["url"] or launch.get("status") != "acknowledged"):
        raise BindingUnavailable("Magpie 启动记录仍待确认或与当前绑定不一致")
    try:
        value = data["nativeThreadId"]
        parsed = str(uuid.UUID(value))
        if not isinstance(value, str) or parsed != value.lower():
            raise ValueError
        return parsed
    except (KeyError, AttributeError, TypeError, ValueError):
        raise BindingUnavailable("Magpie 记录缺少已绑定的原生会话 UUID") from None
