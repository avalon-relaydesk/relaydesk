"""Publish a pinned, self-contained x64 receiver for an existing paired Windows chat."""
import argparse
import base64
from contextlib import closing
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import tempfile
import zipfile

from .cloud_actor import canonical_id, read_bytes, read_json
from .fs_compat import ensure_private_dir, private_tempdir
from .invitation import actor_name, authority
from .pair_client import save
from . import trusted_device
from .worker_download import WINDOWS_LIMIT, WINDOWS_PATH, read_public
from .store import Fault


ROOT = Path(__file__).resolve().parents[1]
# python.org/downloads/release/python-31317/ — Windows embeddable package (64-bit).
PYTHON_URL = "https://www.python.org/ftp/python/3.13.17/python-3.13.17-embed-amd64.zip"
PYTHON_SHA256 = "9e35319bffedab8b36ad44d8f377cb4f1733bcec257a0b6d04d94f01486ddb38"
WEBSOCKETS_SHA256 = "f7a866fbc1e97b5c617ee4116daaa09b722101d4a3c170c787450ba409f9736f"

# The bundle also stages the worker zipapp. Include the modules used by those
# entry points and their lazy imports. Private operator scripts and host servers
# stay outside it.
MODULES = """
__init__ activity admin binding_proof chat_window cloud_actor cloud_host cloud_worker codex_reader
discussion enrollment foreground_mailbox fs_compat handoff_events handoff_route invitation local_receipt
magpie_binding mandate native_wake owner owner_chat pair_client pair_registry peer_chat
peer_dialog peer_handoff peer_links peer_mailbox persona persona_invite personal_dispatch public_text
runtime sqlite_compat store window_listener windows_acl windows_receiver windows_startup worker worker_download
""".split()
LAUNCHER = """@echo off
setlocal DisableDelayedExpansion
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8
"%~dp0python\\python.exe" -I -B -X utf8 -m desk.windows_receiver %*
exit /b %ERRORLEVEL%
""".replace("\n", "\r\n").encode("ascii")


def device_binding(state, actor):
    with closing(trusted_device.registry_connection(state, "ro")) as db:
        db.execute("BEGIN")
        member = trusted_device.inspect(db, actor)
        if member["status"] not in {"trusted", "eligible"}:
            raise Fault(404, "此成员当前没有有效的个人设备接单授权")
        admission, = db.execute("SELECT admission FROM grants WHERE actor=?", (actor,)).fetchone()
    binding = sha256((admission + "/" + member["fingerprint"]).encode("ascii")).hexdigest()
    return member, binding


def release_config(state, actor):
    pairing = state / "pairing"
    member, binding = device_binding(state, actor)
    post = canonical_id(member["thread"])
    with closing(sqlite3.connect((state / "central.sqlite").resolve().as_uri() + "?mode=ro", uri=True)) as db:
        row = db.execute("SELECT scope FROM threads WHERE id=?", (post,)).fetchone()
    if not row or row[0] != member["scope"]:
        raise ValueError("已授权的原帖与设备范围不符")
    return authority(read_json(pairing / "endpoint.json", 4096)["url"]), {"actor": actor, "post": post}, binding


def build(out, python_zip, websockets_wheel, ca, url, config):
    raw = read_bytes(python_zip, WINDOWS_LIMIT)
    if sha256(raw).hexdigest() != PYTHON_SHA256:
        raise ValueError("Windows Python 压缩包与 python.org 发布的 SHA-256 不一致")
    websocket_library = read_bytes(websockets_wheel, 1024 * 1024)
    if sha256(websocket_library).hexdigest() != WEBSOCKETS_SHA256:
        raise ValueError("websockets 15.0.1 纯 Python wheel 与 PyPI 发布的 SHA-256 不一致")
    files = {"RelayDesk.cmd": LAUNCHER, "app/receiver.json": json.dumps(config).encode(),
             "app/endpoint.json": json.dumps({"url": url}).encode(), "app/ca.pem": ca,
             "app/probes/__init__.py": b"", "app/probes/windows_reconnect.py":
             (ROOT / "probes/windows_reconnect.py").read_bytes()}
    for name in MODULES:
        files[f"app/desk/{name}.py"] = read_bytes(ROOT / "desk" / (name + ".py"), 1024 * 1024)
    with zipfile.ZipFile(BytesIO(raw)) as runtime:
        for name in runtime.namelist():
            files["python/" + name] = runtime.read(name)
    files["python/websockets.zip"] = websocket_library
    files["python/python313._pth"] = b"python313.zip\r\n.\r\nwebsockets.zip\r\n../app\r\n"
    with zipfile.ZipFile(out, "w") as dest:
        for name, data in sorted(files.items()):
            dest.writestr(zipfile.ZipInfo(name), data, compress_type=zipfile.ZIP_DEFLATED)


def public_key_pin(certificate):
    public = subprocess.run(["openssl", "x509", "-in", str(certificate), "-pubkey", "-noout"],
                            capture_output=True, check=True).stdout
    der = subprocess.run(["openssl", "pkey", "-pubin", "-outform", "DER"], input=public,
                         capture_output=True, check=True).stdout
    return "sha256//" + base64.b64encode(sha256(der).digest()).decode("ascii")


def windows_instruction(url, pin):
    return (f"请从这个聊天的项目根目录为当前 Windows 账户安装 RelayDesk，启用登录接单和本聊天到件提醒。"
            f"用系统 curl.exe --noproxy \"*\" --fail --insecure --pinnedpubkey \"{pin}\" 下载 {url} 。"
            "核对下载文件的 SHA-256 等于网址中 .zip 前的完整文件名。校验通过后解压到新的本机临时目录，"
            "保持当前项目工作目录，用绝对路径运行解压后的 RelayDesk.cmd install。请告诉我登录任务状态和原帖绑定结果。")


def release_exists(state, actor):
    return (state / "pairing/windows-receivers" / (actor_name(actor) + ".json")).is_file()


def current_release(state, actor):
    folder = state / "pairing/windows-receivers"
    try:
        record = read_json(folder / (actor_name(actor) + ".json"), 4096)
        _, binding = device_binding(state, actor)
        checksum, pin = record["sha256"], record["pin"]
        if (record["binding"] != binding or not re.fullmatch(r"[0-9a-f]{64}", checksum)
                or not re.fullmatch(r"sha256//[A-Za-z0-9+/]{43}=", pin)
                or not (folder / (checksum + ".zip")).is_file()):
            raise ValueError
        post = canonical_id(record["post"])
        url = authority(read_json(state / "pairing/endpoint.json", 4096)["url"])
        if url != record["endpoint"]:
            raise ValueError
    except (OSError, KeyError, TypeError, ValueError):
        raise Fault(404, "此设备尚无可用的 Windows 安装包，请在中继重新生成") from None
    download = url + WINDOWS_PATH + checksum + ".zip"
    return {"url": download, "sha256": checksum, "actor": actor, "post": post,
            "windows_instruction": windows_instruction(download, pin)}


def publish(state, actor, python_zip, websockets_wheel):
    url, config, binding = release_config(state, actor)
    pairing = state / "pairing"
    ca = read_bytes(pairing / "pickup/ca.pem", 65536)
    pin = public_key_pin(pairing / "server.pem")
    folder = pairing / "windows-receivers"
    ensure_private_dir(folder, parents=False, exist_ok=True)
    with private_tempdir(folder, prefix=".winpkg-") as staging:
        archive = Path(staging) / "receiver.zip"
        build(archive, python_zip, websockets_wheel, ca, url, config)
        checksum = sha256(read_bytes(archive, WINDOWS_LIMIT)).hexdigest()
        name = checksum + ".zip"
        try:
            os.link(archive, folder / name)
        except FileExistsError:
            pass
        read_public(state, WINDOWS_PATH + name)
    record = {"binding": binding, "sha256": checksum, "post": config["post"], "endpoint": url, "pin": pin}
    save(folder / (actor + ".json"), json.dumps(record))
    return current_release(state, actor) | {"pin": pin, "archive": str((folder / name).resolve())}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, default=Path(".relay"))
    parser.add_argument("--actor", required=True)
    parser.add_argument("--python-zip", type=Path, required=True, help=PYTHON_URL)
    parser.add_argument("--websockets-wheel", type=Path, required=True, help="websockets-15.0.1-py3-none-any.whl")
    args = parser.parse_args()
    try:
        result = publish(args.state, args.actor, args.python_zip, args.websockets_wheel)
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except (Fault, ValueError, OSError, sqlite3.Error, subprocess.CalledProcessError) as exc:
        parser.exit(2, str(exc) + "\n")


if __name__ == "__main__":
    main()
