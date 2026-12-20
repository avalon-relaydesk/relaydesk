"""Install the paired Windows receiver from its portable CPython distribution."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import uuid

from . import windows_startup
from .cloud_actor import canonical_id
from .invitation import actor_name, authority
from .pair_client import private_directory
from .runtime import OwnerBusy, owner_file
from .store import Fault
from probes import windows_reconnect as reconnect


PACKAGE = Path(__file__).resolve().parents[1]


def distribution_files(root):
    """Include distributed program files only. A running interpreter may have created pyc files."""
    python = root / "python"
    files = [path for path in python.iterdir() if path.is_file() and path.suffix.lower() in
             {".exe", ".dll", ".pyd", "._pth", ".zip", ".txt", ".cat"}]
    files.extend((root / "app/desk").glob("*.py"))
    files.append(root / "app/probes/windows_reconnect.py")
    if (root / "app/probes/__init__.py").is_file():
        files.append(root / "app/probes/__init__.py")
    files.extend(root / "app" / name for name in ["receiver.json", "ca.pem", "endpoint.json"])
    if not (python / "python.exe").is_file() or not any(path.suffix == "._pth" for path in files):
        raise ValueError("未找到安装包自带的 Windows Python。请完整解压，再运行 RelayDesk.cmd。")
    for file in files:
        reconnect.ordinary(file)
    return sorted(file.relative_to(root) for file in files)


def content_id(root, files):
    manifest = hashlib.sha256()
    for name in files:
        with (root / name).open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").digest()
        manifest.update(name.as_posix().encode("utf-8") + b"\0" + digest)
    return manifest.hexdigest()


def stage(root, folder):
    files = distribution_files(root)
    version = content_id(root, files)
    dest = folder / version
    reconnect.ordinary(dest)
    if dest.exists():
        if distribution_files(dest) != files or content_id(dest, files) != version:
            raise ValueError("已安装的组件与发行版本不符，请核对安装目录。")
        return dest
    # Python 3.13 on Windows maps mkdir(0o700) (used by tempfile.TemporaryDirectory)
    # to a protected Administrators/SYSTEM/OWNER-RIGHTS DACL that blocks non-elevated
    # Task Scheduler runs when installed elevated. Creating directly inside
    # private_directory(folder) with default mode on Windows inherits the user-only DACL.
    pending = folder / f".stage-{uuid.uuid4().hex}"
    pending.mkdir(mode=0o777 if os.name == "nt" else 0o700)
    try:
        for name in files:
            (pending / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(root / name, pending / name)
        if content_id(pending, files) != version:
            raise ValueError("复制期间安装文件发生变化，请重新解压。")
        pending.rename(dest)
    finally:
        if pending.exists():
            shutil.rmtree(pending, ignore_errors=True)
    return dest


def install(package, base, actor, post):
    if not os.environ.get("CODEX_THREAD_ID"):
        raise ValueError("请在要接收任务的原 Windows Codex 项目聊天中，让该聊天从自己的项目目录运行 RelayDesk.cmd install。")
    url = authority(reconnect.json_file(package / "endpoint.json").get("url"))
    ca = reconnect.sha((package / "ca.pem").read_bytes())
    devices, configured = reconnect.candidates(base, actor, url, ca, post)
    if configured is not None:
        devices = [device for device in devices if device.home == configured]
        if not devices:
            raise ValueError("现有登录任务指向的设备与成员、中继或原帖不一致，请核对原账户及安装包。")
    device = reconnect.choose(devices)
    reconnect.check_window(device, actor)
    windows_startup.validate_device(actor, device.home, package, device.mailbox)
    folder = base / "RelayDesk-receiver" / actor
    reconnect.ordinary(folder)
    private_directory(folder)
    with owner_file(folder / "install.sqlite"):
        version = stage(package.parent, folder)
        # Run installation with the permanent interpreter so the Scheduler action, native
        # callback and future logons do not depend on the copy in Downloads.
        command = [str(version / "python/python.exe"), "-I", "-B", "-X", "utf8", "-m",
                   "desk.windows_startup", "install", "--actor", actor, "--package", str(version / "app"),
                   "--home", str(device.home), "--mailbox", str(device.mailbox), "--bind-post", post, "--event-wake"]
        result = subprocess.run(command, check=False, stdout=subprocess.PIPE, encoding="utf-8",
                                env=dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8"),
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if result.returncode:
            raise ValueError("安装未完成。根据上一行给出的原因处理后，可在同一个原聊天重新运行安装命令。")
        scheduler = json.loads(result.stdout)
        launcher = folder / "RelayDesk.cmd"
        script = ('@echo off\r\nsetlocal DisableDelayedExpansion\r\n'
                  'set PYTHONUTF8=1\r\nset PYTHONIOENCODING=utf-8\r\n'
                  f'"%~dp0{version.name}\\python\\python.exe" -I -B -X utf8 -m desk.windows_receiver %*\r\n'
                  'exit /b %ERRORLEVEL%\r\n')
        reconnect.stable_write(launcher, script.encode("ascii"))
    if (not scheduler.get("installed") or not scheduler.get("enabled")
            or scheduler.get("state") not in {"running", "queued"}):
        raise ValueError(f"登录任务未确认启动，调度状态为 {scheduler.get('state', 'unknown')}。"
                         f"请运行 \"{launcher}\" status 查看本机记录。")
    return {"installed": True, "scheduler_state": scheduler["state"], "actor": actor, "post": post,
            "launcher": str(launcher)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("install", "status", "uninstall"), nargs="?", default="install")
    args = parser.parse_args(argv)
    if sys.platform != "win32":
        raise ValueError("请在已配对的 Windows 用户下运行接收器。")
    conf = reconnect.json_file(PACKAGE / "receiver.json")
    actor = actor_name(conf.get("actor"))
    post = canonical_id(conf.get("post"))
    if args.operation == "install":
        return install(PACKAGE, Path(os.environ["LOCALAPPDATA"]), actor, post)
    return windows_startup.main([args.operation, "--actor", actor])


def _configure_utf8_stdio():
    for stream, errors in ((sys.stdout, "strict"), (sys.stderr, "replace")):
        if stream is not None and hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors=errors)


if __name__ == "__main__":
    _configure_utf8_stdio()
    try:
        print(json.dumps(main(), ensure_ascii=False))
    except (ValueError, OSError, sqlite3.Error, OwnerBusy, Fault, subprocess.SubprocessError) as error:
        raise SystemExit(str(error)) from None
