"""Reconnect a previously paired Windows mailbox with an owner-verified worker archive."""
import argparse
from contextlib import closing
from dataclasses import dataclass
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import sqlite3
import stat
import subprocess
import sys
import tempfile
import uuid
import zipfile


def sha(data):
    return hashlib.sha256(data).hexdigest()


def ordinary(path):
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("须使用本机普通绝对路径")
    if os.name == "nt" and path.drive.startswith("\\\\"):
        raise ValueError("设备和邮箱须位于本机磁盘")
    for part in (path, *path.parents):
        try:
            info = part.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError("设备路径包含链接或重解析点")


def json_file(path):
    ordinary(path)
    if not path.is_file() or path.stat().st_size > 16384:
        raise ValueError("本地配置文件格式或大小不符")
    with path.open("rb") as stream:
        data = json.loads(stream.read(16385).decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("本地配置应为对象")
    return data


@dataclass(frozen=True)
class Device:
    home: Path
    mailbox: Path
    identity: str
    window: str | None

    @property
    def bound(self):
        return self.window is not None


def device_at(home, default_box, fixed_box, actor, url, ca_hash, post, *, project_only=False):
    saved = json_file(home / "device.json")
    if (saved.get("actor"), saved.get("url"), saved.get("ca_hash")) != (actor, url, ca_hash):
        return None
    token = home / "worker.token"
    ordinary(token)
    if not isinstance(saved.get("device"), str) or not saved["device"] or not token.is_file() or not token.stat().st_size:
        return None
    identity = sha(saved["device"].encode())
    db_file = home / "chat-window.sqlite"
    ordinary(db_file)
    mailbox, window = fixed_box or default_box, None
    if db_file.exists():
        # Discovery is a hint. The foreground receiver rechecks the authoritative
        # binding under the real device lock before it contacts the relay.
        search_mode = "?mode=ro&immutable=1" if project_only else "?mode=ro"
        with closing(sqlite3.connect(db_file.as_uri() + search_mode, uri=True, timeout=3)) as db:
            row = db.execute("SELECT window,device,post,mailbox FROM binding WHERE slot=1").fetchone()
        if row:
            if row[1:3] != (identity, post) or not re.fullmatch("[0-9a-f]{64}", row[0] or ""):
                return None
            bound_mailbox = Path(row[3])
            if fixed_box and bound_mailbox != fixed_box:
                return None
            mailbox, window = bound_mailbox, row[0]
    ordinary(mailbox)
    if home.is_relative_to(mailbox) or mailbox.is_relative_to(home):
        return None
    marker = mailbox / ".relaydesk-member.json"
    ordinary(marker)
    if marker.exists() and json_file(marker) != {"v": 1, "actor": actor}:
        return None
    return Device(home, mailbox, identity, window)


def candidates(base, actor, url, ca_hash, post, *, project_only=False):
    default_box = base / "RelayDesk-mailboxes" / actor
    client = base / "RelayDesk-startup" / actor / "client.json"
    ordinary(client)
    config_home = config_box = None
    if client.exists():
        cfg = json_file(client)
        config_home, config_box = Path(cfg["home"]), Path(cfg["mailbox"])
        ordinary(config_home)
        ordinary(config_box)
    root = base / "RelayDesk"
    ordinary(root)
    homes = [config_home] if config_home is not None else []
    if root.is_dir():
        homes.extend(sorted(root.iterdir()))
    result = []
    for home in dict.fromkeys(homes):
        try:
            ordinary(home)
            if not (home / "device.json").is_file():
                continue
            fixed_box = config_box if home == config_home else None
            device = device_at(home, default_box, fixed_box, actor, url, ca_hash, post, project_only=project_only)
        except (OSError, ValueError, TypeError, sqlite3.Error):
            continue
        if device:
            result.append(device)
    return result, config_home


def choose(devices, choose_number=input):
    if not devices:
        raise ValueError("未找到与原成员、中继和原帖一致的既有设备。请用原配对的 Windows 账户检查原设备目录。")
    pool = [device for device in devices if device.bound] or devices
    if len(pool) == 1:
        return pool[0]
    print("有多份符合条件的原设备。请按当时使用的目录选序号，无法确认请直接回车退出。")
    for number, device in enumerate(pool, 1):
        print(f"  {number}. {device.home}")
    try:
        index = int(choose_number("原设备序号：").strip())
    except (EOFError, ValueError):
        index = 0
    if not 1 <= index <= len(pool):
        raise ValueError("已停止，未选择设备")
    return pool[index - 1]


def verified_package(worker, expected, dest):
    if not re.fullmatch("[a-f0-9]{64}", expected) or worker.stat().st_size > 16 * 1024 * 1024:
        raise ValueError("worker.zip 摘要或大小不符")
    data = worker.read_bytes()
    if sha(data) != expected:
        raise ValueError("worker.zip SHA-256 与机主核定版本不一致")
    ordinary(dest)
    if dest.exists() and any(dest.iterdir()):
        raise ValueError("运行时解包目录应为空")
    with zipfile.ZipFile(BytesIO(data)) as bundle:
        files = {}
        seen = set()
        for entry in bundle.infolist():
            name = entry.filename
            path = PurePosixPath(name)
            windows = PureWindowsPath(name)
            if (not name or "\\" in name or windows.drive or ":" in name or path.is_absolute()
                    or ".." in path.parts or path.as_posix() != name.rstrip("/")
                    or any(part.endswith((" ", ".")) or PureWindowsPath(part).is_reserved() for part in path.parts)
                    or name.casefold() in seen or stat.S_ISLNK(entry.external_attr >> 16)):
                raise ValueError("worker.zip 含不安全路径或重复条目")
            seen.add(name.casefold())
            if name in {"ca.pem", "endpoint.json"} or re.fullmatch(r"desk/[a-z0-9_]+\.py", name):
                if entry.file_size > 2 * 1024 * 1024:
                    raise ValueError("worker.zip 条目过大")
                files[name] = bundle.read(entry)
        if not {"endpoint.json", "ca.pem", "desk/__init__.py", "desk/windows_startup.py"}.issubset(files):
            raise ValueError("worker.zip 缺少恢复入口")
    dest.mkdir(exist_ok=True)
    for name, raw in files.items():
        target = dest / name
        target.parent.mkdir(exist_ok=True)
        with target.open("xb") as out:
            out.write(raw)
    return data


def stable_write(path, data):
    ordinary(path)
    if path.is_file() and path.stat().st_size == len(data) and path.read_bytes() == data:
        return
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temp:
        temp.write(data)
    try:
        os.replace(temp.name, path)
    finally:
        Path(temp.name).unlink(missing_ok=True)


def selection(path, device):
    data = {"home": str(device.home), "mailbox": str(device.mailbox), "identity": device.identity}
    stable_write(path, json.dumps(data, ensure_ascii=False).encode())


def restore_selection(path, devices):
    saved = json_file(path)
    matching = [d for d in devices if (str(d.home), str(d.mailbox), d.identity) ==
                (saved.get("home"), saved.get("mailbox"), saved.get("identity"))]
    if len(matching) != 1:
        raise ValueError("上次选择的原设备或邮箱已变化，请双击 Start.cmd 再次核对")
    return matching[0]


def check_window(device, actor):
    from desk import chat_window
    window, key = chat_window.window_keys(device.home, actor)
    if device.identity != key or device.bound and device.window != window:
        raise ValueError("原帖已经绑定在另一个原生聊天，请回到当时的聊天")


def handover(device, actor, post, operation, task, text):
    from desk import chat_window
    from desk.cloud_worker import prepare_mailbox
    check_window(device, actor)
    common = ["--actor", actor, "--home", str(device.home), "--mailbox", str(device.mailbox)]
    if not device.bound:
        if operation != "next":
            raise ValueError("请先在原目标聊天运行 Take-Over.cmd")
        from desk.handoff_route import native_thread
        native = native_thread(Path.cwd(), os.environ["CODEX_THREAD_ID"])
        if not Path.cwd().resolve().is_relative_to(Path(native["cwd"]).resolve(strict=True)):
            raise ValueError("请从目标原生聊天自己的项目目录调用接手入口")
        prepare_mailbox(device.mailbox, actor)
        chat_window.main([*common, "bind", "--post", post])
    args = [*common, operation]
    if task:
        args.extend(["--task", task])
    if text is not None:
        args.extend(["--text", text])
    output = chat_window.main(args)
    print(json.dumps(output, ensure_ascii=False))


def enable_inbox(device, actor, post, client_file, package):
    from desk import chat_window, windows_startup
    # Native wake references this installed per-user runtime when the chat reads a task.
    # Never subscribe the restored mailbox using another device's callback configuration.
    if not client_file.is_file():
        raise ValueError("原 Windows 账户的收件程序尚未就绪，请核对设备目录后重新运行恢复包")
    client = json_file(client_file)
    runtime = Path(client["runtime"])
    ordinary(runtime)
    if (Path(client["home"]) != device.home or Path(client["mailbox"]) != device.mailbox
            or runtime.name != "worker.pyz" or runtime.parent.parent != client_file.parent
            or not re.fullmatch("[0-9a-f]{64}", runtime.parent.name) or not runtime.is_file()):
        raise ValueError("原聊天的到件程序与这台设备、邮箱不一致，请先恢复原设备的接单程序")
    check_window(device, actor)
    endpoint, ca = windows_startup.validate_device(actor, device.home, package, device.mailbox)
    version = windows_startup.stage_runtime(client_file.parent, endpoint, ca, source=package)
    if runtime.parent != version:
        raise ValueError("固定收件程序与本次核准版本不同，请在原设备完成更新后再启用")
    subscription = windows_startup.bind_and_enable(actor, device.home, device.mailbox, post, event_wake=True)
    pending = chat_window.main(["--actor", actor, "--home", str(device.home),
                                "--mailbox", str(device.mailbox), "next"])
    print(json.dumps(subscription | {"requests": pending["requests"]}, ensure_ascii=False), flush=True)


def dialog_action(device, actor, post, peer, package, operation, task=None, text=None):
    from desk import chat_window, peer_chat
    from desk.public_text import PRIVATE_MATERIAL
    if operation not in {"ask-dot", "read-dot"}:
        raise ValueError("未知的原帖操作")
    if not device.bound:
        raise ValueError("请先从原目标聊天运行 Take-Over.cmd 确认绑定")
    if operation == "ask-dot" and (not isinstance(text, str) or not text.strip() or len(text) > 4000
                                   or PRIVATE_MATERIAL.search(text)):
        raise ValueError("请提供可发到原帖的公开问题，字数为 1 至 4000")
    if operation == "read-dot" and str(uuid.UUID(task)) != task:
        raise ValueError("请提供原问题的任务号")
    path = device.home / "chat-window.sqlite"
    ordinary(path)
    args = ["--actor", actor, "--home", str(device.home), "--package", str(package)]
    # Keep unbind/rebind out of the window between local verification and the remote operation.
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=8)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        window, key = chat_window.window_keys(device.home, actor)
        bound = db.execute("SELECT window,device,post,mailbox FROM binding WHERE slot=1").fetchone()
        if (key != device.identity or window != device.window
                or bound != (window, key, post, str(device.mailbox.resolve()))):
            raise ValueError("当前聊天、设备、邮箱或原帖与原先绑定的不一致")
        me = peer_chat.paired_call(device.home, package, actor, "/api/me")
        if me.get("id") != actor:
            raise ValueError("中继未确认原成员身份")
        routes = peer_chat.main(["list", *args])["dialogs"]
        matches = [r["id"] for r in routes if r.get("thread") == post and r.get("peer") == peer
                   and r.get("lead", actor) == actor]
        if len(matches) != 1 or str(uuid.UUID(matches[0])) != matches[0]:
            raise ValueError("未找到唯一有效的本成员到指定同伴的原帖邀请")
        if operation == "ask-dot":
            result = peer_chat.main(["ask", *args, "--dialog", matches[0], "--text", text])
        else:
            result = peer_chat.main(["read", *args, "--dialog", matches[0], "--task", task])
    if operation == "read-dot" and result.get("task") != task:
        raise ValueError("回执中的任务与查询不一致")
    if operation == "ask-dot" and result.get("question") != text.strip():
        raise ValueError("中继记录的问题与提交的正文不一致")
    return {k: result.get(k) for k in ("task", "question", "status", "answer", "receipt")} | {
            "thread": post, "lead": actor, "peer": peer}


def connection_status(home, package, actor):
    from desk.peer_chat import paired_call
    from desk.worker import RemoteError
    try:
        signed_in = paired_call(home, package, actor, "/api/me").get("id") == actor
    except RemoteError:
        signed_in = False
    if signed_in:
        print("中继已通过 /api/me 确认当前设备的原成员身份。")
    else:
        print("当前仍未确认原成员在线。请检查局域网、原设备授权和旧接单进程占用情况。")


def project_session(conf):
    session = os.environ.get("CODEX_THREAD_ID", "")
    if not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", session):
        raise ValueError("当前终端没有原生 Codex 会话。请在原 Windows Codex 的项目聊天中运行查收。")
    project = Path.cwd()
    ordinary(project)
    fingerprint = sha(str(project.resolve()).casefold().encode("utf-8"))
    if fingerprint != conf.get("project_sha256"):
        raise ValueError("当前工作目录与机主选定的原 Windows 项目不一致。请从原项目根目录运行。")
    return project


def project_action(args, here, base, conf):
    project = project_session(conf)
    client_file = here / "foreground_mailbox.py"
    ordinary(client_file)
    client_code = client_file.read_bytes()
    if sha(client_code) != conf.get("foreground_sha256"):
        raise ValueError("前台接收器不属于此恢复包，请重新完整解压。")
    # The extracted runtime contains public program code and the pinned relay CA.
    with tempfile.TemporaryDirectory(prefix=".relaydesk-runtime-", dir=project) as directory:
        package = Path(directory) / "runtime"
        verified_package(here / "worker.zip", conf["worker_sha256"], package)
        with (package / "desk" / "foreground_mailbox.py").open("xb") as stream:
            stream.write(client_code)
        sys.path.insert(0, str(package))
        from desk import foreground_mailbox
        actor, post = conf["actor"], conf["post"]
        url = json_file(package / "endpoint.json")["url"]
        ca_hash = sha((package / "ca.pem").read_bytes())
        devices, _ = candidates(base, actor, url, ca_hash, post, project_only=True)
        device = choose(devices)
        operation = args.operation.removeprefix("project-")
        result = foreground_mailbox.run(device, actor, post, package, project, operation, args.task, args.text)
        print(json.dumps(result, ensure_ascii=False))


def run(args):
    if sys.platform != "win32" or sys.version_info < (3, 11):
        raise ValueError("请在原 Windows 账户使用 Python 3.11 或更新版本")
    here = Path(__file__).absolute().parent
    base = Path(os.environ["LOCALAPPDATA"])
    conf = json_file(here / "reconnect.json")
    actor, post, expected = conf["actor"], conf["post"], conf["worker_sha256"]
    if not re.fullmatch("[a-z][a-z0-9-]{0,47}", actor) or str(uuid.UUID(post)) != post:
        raise ValueError("恢复说明中的成员或原帖无效")
    if args.operation.startswith("project-"):
        return project_action(args, here, base, conf)
    stable = base / "RelayDesk-Reconnect"
    ordinary(stable)
    with tempfile.TemporaryDirectory() as session:
        package = Path(session) / "runtime"
        raw = verified_package(here / "worker.zip", expected, package)
        sys.path.insert(0, str(package))
        from desk import windows_startup
        from desk.pair_client import private_directory
        from desk.runtime import owner_file
        from desk.cloud_host import check_paths
        url = json_file(package / "endpoint.json")["url"]
        ca_hash = sha((package / "ca.pem").read_bytes())
        devices, previous = candidates(base, actor, url, ca_hash, post)
        path = stable / "selection.json"
        subscribe = args.operation == "enable-inbox"
        if args.operation != "start" and not subscribe:
            device = restore_selection(path, devices)
            windows_startup.validate_device(actor, device.home, package, device.mailbox)
            if args.operation in ("ask-dot", "read-dot"):
                result = dialog_action(device, actor, post, conf["peer"], package, args.operation, args.task, args.text)
                print(json.dumps(result, ensure_ascii=False))
                return
            return handover(device, actor, post, args.operation, args.task, args.text)
        device = restore_selection(path, devices) if subscribe and path.exists() else choose(devices)
        if subscribe:
            from desk.window_listener import native_thread
            check_window(device, actor)
            native = native_thread(Path.cwd(), os.environ["CODEX_THREAD_ID"])
            if not Path.cwd().resolve().is_relative_to(Path(native["cwd"]).resolve(strict=True)):
                raise ValueError("请从原 Windows Codex 聊天自己的项目目录开启到件通知")
            if previous is not None and previous != device.home:
                raise ValueError("当前账户已有另一个设备的接单程序，请选择与原聊天一致的设备")
        check_paths(stable, device.home)
        check_paths(stable, device.mailbox)
        windows_startup.validate_device(actor, device.home, package, device.mailbox)
        private_directory(stable)
        with owner_file(stable / "recover.sqlite"):
            for name in ("reconnect.py", "reconnect.json", "Take-Over.cmd", "Enable-Inbox.cmd"):
                stable_write(stable / name, (here / name).read_bytes())
            stable_write(stable / "worker.zip", raw)
            selection(path, device)
            if not subscribe:
                print("已核对原设备。原聊天手动查收一次：", flush=True)
                print(r"& (Join-Path $env:LOCALAPPDATA 'RelayDesk-Reconnect\Take-Over.cmd')", flush=True)
                print("如要开启原聊天的到件通知，运行：", flush=True)
                print(r"& (Join-Path $env:LOCALAPPDATA 'RelayDesk-Reconnect\Enable-Inbox.cmd')", flush=True)
            scheduled = False
            if previous is None or previous == device.home:
                try:
                    info = windows_startup.main(["install", "--actor", actor, "--package", str(package),
                        "--home", str(device.home), "--mailbox", str(device.mailbox)])
                except (ValueError, OSError, subprocess.SubprocessError) as error:
                    print("登录任务未能确认运行。", type(error).__name__, flush=True)
                else:
                    scheduled = info.get("installed") and info.get("enabled") and info.get("state") in ("running", "queued")
                    if not scheduled:
                        print("登录任务当前状态：" + str(info.get("state", "未确认")), flush=True)
            else:
                print("已有登录任务配置指向另一设备。其配置已保留。", flush=True)
            if subscribe:
                enable_inbox(device, actor, post, base / "RelayDesk-startup" / actor / "client.json", package)
            if scheduled:
                print("Windows 计划任务已确认启动或排队。", flush=True)
                connection_status(device.home, package, actor)
                print("若原手动接单进程仍占用同一设备，请在旧接单终端按 Ctrl+C 完成交接。")
                return
            print("改在当前窗口接单，请保持窗口打开。若旧接单窗口仍在运行，请在旧窗口按 Ctrl+C 交接。", flush=True)
        windows_startup.run_with_listener(actor, device.home, package, device.mailbox, stable)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", nargs="?", default="next",
                        choices=("start", "enable-inbox", "next", "reply", "receipt", "ask-dot", "read-dot",
                                 "project-read", "project-reply", "project-receipt"))
    parser.add_argument("--task")
    parser.add_argument("--text")
    args = parser.parse_args()
    if ((args.operation in ("reply", "receipt", "read-dot", "project-reply", "project-receipt")) != bool(args.task)
            or args.text is not None and args.operation not in ("reply", "ask-dot", "project-reply")
            or args.operation in ("ask-dot", "project-reply") and args.text is None):
        parser.error("回信或查回执需要 --task；project-reply 和 ask-dot 需要 --text")
    try:
        run(args)
    except KeyboardInterrupt:
        raise SystemExit("已结束当前前台恢复") from None
    except Exception as error:
        # A remote response, credential or native session ID must never be echoed on errors.
        if type(error).__name__ == "RemoteError" and type(error).__module__ == "desk.worker":
            message = {401: "原设备短期登录未确认，请检查接单进程及永久授权",
                       403: "原成员没有有效的同帖邀请或当前授权",
                       404: "原中继缺少这条路径，或该邀请没有此任务",
                       409: "原帖拒绝了此次请求，请核对任务数及原问题状态"}.get(
                           getattr(error, "status", None), "当前无法连接原中继")
        elif isinstance(error, PermissionError) and args.operation.startswith("project-"):
            message = "当前会话无法读取原设备记录或写入本项目的收件目录。请核对原 Windows 用户、原项目和可用权限。"
        elif isinstance(error, FileNotFoundError) and args.operation.startswith("project-"):
            message = "找不到完整接入包、原设备记录或本机 Codex。请核对解压目录和原 Windows 账户。"
        elif type(error).__module__ == "desk.codex_reader" and type(error).__name__ in ("CodexReadError", "CodexOutcomeUnknown"):
            message = str(error)
        elif isinstance(error, ValueError) and type(error).__module__ in ("builtins", "desk.cloud_actor", "desk.handoff_route"):
            message = str(error) if not isinstance(error, (UnicodeError, json.JSONDecodeError)) else "本地文件格式无效"
        else:
            message = "请复核原设备、邮箱、原聊天和私网连接"
        print(f"未完成（{type(error).__name__}）：{message}", file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
