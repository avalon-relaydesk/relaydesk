"""Manage the current Windows user's RelayDesk mailbox worker at logon."""
import argparse
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from datetime import datetime, timezone
import errno
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
import uuid
import zipfile

from .cloud_actor import canonical_id, read_json
from . import codex_reader
from .cloud_host import check_paths
from .fs_compat import atomic_replace
from .invitation import authority
from .pair_client import DeviceDenied, device_lock, private_directory, save, serve_device
from .pair_registry import ACTOR
from .peer_chat import device_home
from .runtime import OwnerBusy, owner_file
from .store import Fault
from .worker import RemoteError


ROOT = Path(__file__).resolve().parents[1]

# Powershell only bridges the native Task Scheduler COM API. All paths and arguments
# are data, including for the direct executable action. Nothing comes from the relay.
SCHEDULER = r"""
$ErrorActionPreference='Stop'
$utf8=[Text.UTF8Encoding]::new($false)
$OutputEncoding=$utf8
try {
    [Console]::InputEncoding=$utf8
    [Console]::OutputEncoding=$utf8
} catch { }
try {
    $sid=[Security.Principal.WindowsIdentity]::GetCurrent().User.Value
    $prefix=if ($env:RDS_TASK_PREFIX) { $env:RDS_TASK_PREFIX } else { 'RelayDesk-Mailbox-' }
    $name=$prefix+$sid+'-'+$env:RDS_ACTOR
    $markPrefix=if ($env:RDS_MARK_PREFIX) { $env:RDS_MARK_PREFIX } else { 'RelayDesk mailbox (current user) ' }
    $mark=$markPrefix+$env:RDS_MARK
    $atStartup=$env:RDS_AT_STARTUP -eq '1'
    $triggerType=if ($atStartup) { 8 } else { 9 }
    # TASK_LOGON_S4U (2) allows BootTrigger to run unattended before desktop logon without storing a password;
    # TASK_LOGON_INTERACTIVE_TOKEN (3) is used for interactive LogonTrigger tasks.
    $logonType=if ($atStartup) { 2 } else { 3 }
    $s=New-Object -ComObject 'Schedule.Service'
    $s.Connect()
    $folder=$s.GetFolder('\')
    $task=$null
    try { $task=$folder.GetTask($name) } catch {
        if ($_.Exception.GetBaseException().HResult -ne -2147024894) { throw }
    }
    if ($null -ne $task) {
        if ($task.Definition.RegistrationInfo.Description -ne $mark) { exit 21 }
        $user=$task.Definition.Principal.UserId
        if ($user -ne $sid -and ([Security.Principal.NTAccount]::new($user)).Translate(
                [Security.Principal.SecurityIdentifier]).Value -ne $sid) { exit 21 }
    }
    if ($env:RDS_MODE -eq 'uninstall') {
        if ($null -ne $task) {
            if ($task.State -in 2,4) { $task.Stop(0) }
            $folder.DeleteTask($name,0)
        }
        @{installed=$false}|ConvertTo-Json -Compress
        exit 0
    }
    if ($env:RDS_MODE -eq 'install') {
        $same=$false
        if ($null -ne $task) {
            $old=$task.Definition
            $tr1=if ($old.Triggers.Count -ge 1) { $old.Triggers.Item(1) } else { $null }
            $tr2=if ($old.Triggers.Count -ge 2) { $old.Triggers.Item(2) } else { $null }
            $same=$old.Actions.Count -eq 1 -and $old.Actions.Item(1).Path -eq $env:RDS_EXE -and
                $old.Actions.Item(1).Arguments -ceq $env:RDS_ARGS -and $old.Actions.Item(1).WorkingDirectory -eq $env:RDS_DIR -and
                $old.Triggers.Count -eq 2 -and $null -ne $tr1 -and $tr1.Type -eq $triggerType -and
                $tr1.Enabled -and $tr1.Delay -eq 'PT15S' -and
                $null -ne $tr2 -and $tr2.Type -eq 1 -and $tr2.Enabled -and
                $tr2.Repetition.Interval -eq 'PT5M' -and !$tr2.Repetition.StopAtDurationEnd -and
                $task.Enabled -and $old.Principal.RunLevel -eq 0 -and
                $old.Principal.LogonType -eq $logonType -and $old.Settings.MultipleInstances -eq 2 -and
                $old.Settings.RestartCount -eq 999 -and $old.Settings.RestartInterval -eq 'PT1M' -and
                !$old.Settings.DisallowStartIfOnBatteries -and !$old.Settings.StopIfGoingOnBatteries
        }
        if (!$same) {
            $d=$s.NewTask(0)
            $d.RegistrationInfo.Description=$mark
            $d.Principal.UserId=$sid
            $d.Principal.LogonType=$logonType
            $d.Principal.RunLevel=0
            $d.Settings.MultipleInstances=2
            $d.Settings.ExecutionTimeLimit='PT0S'
            $d.Settings.StartWhenAvailable=$true
            $d.Settings.DisallowStartIfOnBatteries=$false
            $d.Settings.StopIfGoingOnBatteries=$false
            $d.Settings.RestartCount=999
            $d.Settings.RestartInterval='PT1M'
            # Primary boot/logon trigger with 15s network/profile readiness delay.
            $tr=$d.Triggers.Create($triggerType)
            $tr.Delay='PT15S'
            if (!$atStartup) {
                $tr.UserId=$sid
            }
            # Secondary 5-minute periodic watchdog trigger (MultipleInstances=2 IgnoreNew prevents overlap).
            $wd=$d.Triggers.Create(1)
            $wd.StartBoundary=(Get-Date).AddMinutes(1).ToString('yyyy-MM-ddTHH:mm:ss')
            $wd.Repetition.Interval='PT5M'
            $wd.Repetition.StopAtDurationEnd=$false
            $wd.Enabled=$true
            $a=$d.Actions.Create(0)
            $a.Path=$env:RDS_EXE
            $a.Arguments=$env:RDS_ARGS
            $a.WorkingDirectory=$env:RDS_DIR
            # CREATE and UPDATE are separate; a concurrently created name is never overwritten.
            $flag=if ($null -eq $task) { 2 } else { 4 }
            $task=$folder.RegisterTaskDefinition($name,$d,$flag,$sid,$null,$logonType,$null)
            if ($task.State -in 2,4) {
                $task.Stop(0)
                for ($i=0;$i -lt 50 -and $task.State -in 2,4;$i++) { Start-Sleep -Milliseconds 100 }
                if ($task.State -in 2,4) { exit 22 }
            }
        }
        if ($task.State -notin 2,4) { $null=$task.Run($null) }
    }
    if ($null -eq $task) {
        @{installed=$false}|ConvertTo-Json -Compress
    } else {
        @{installed=$true;enabled=[bool]$task.Enabled;state=[int]$task.State;
          last_result=[long]$task.LastTaskResult;last_run=$task.LastRunTime.ToString('s')}|ConvertTo-Json -Compress
    }
} catch {
    [Console]::Out.WriteLine(('0x{0:X8}' -f $_.Exception.GetBaseException().HResult))
    exit 23
}
"""


def scheduler(mode, actor, marker, directory, exe="", arguments="", *,
              at_startup=False, task_prefix="RelayDesk-Mailbox-",
              mark_prefix="RelayDesk mailbox (current user) "):
    shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    env = dict(os.environ, RDS_MODE=mode, RDS_ACTOR=actor, RDS_MARK=marker, RDS_DIR=str(directory),
               RDS_EXE=str(exe), RDS_ARGS=arguments,
               RDS_AT_STARTUP="1" if at_startup else "0",
               RDS_TASK_PREFIX=task_prefix,
               RDS_MARK_PREFIX=mark_prefix)
    result = subprocess.run([str(shell), "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", SCHEDULER],
                            env=env, capture_output=True, timeout=45, check=False,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if result.returncode == 21:
        raise ValueError("同名计划任务由其他安装管理，已保留原任务")
    if result.returncode == 22:
        raise ValueError("原计划任务仍在停止，请稍后重新运行 install")
    if result.returncode:
        code = result.stdout.strip().decode("ascii", errors="replace")
        detail = code if len(code) == 10 and code.startswith("0x") and all(c in "0123456789ABCDEF" for c in code[2:]) else ""
        raise ValueError(f"Windows 任务计划程序调用失败 {detail}".strip())
    info = json.loads(result.stdout.decode("utf-8-sig"))
    if "state" in info:
        info["state"] = {0: "unknown", 1: "disabled", 2: "queued", 3: "ready", 4: "running"}.get(info["state"], "unknown")
    return info


def render_windows_task_xml(task_name, exe, arguments, working_dir, *,
                            description="Avalon Windows Service", at_startup=False):
    """Render an auditable Windows Task Scheduler 1.2 XML definition (useful for inspection/tests/offline import)."""
    from xml.sax.saxutils import escape

    trigger_xml = (
        "    <BootTrigger>\n"
        "      <Enabled>true</Enabled>\n"
        "      <Delay>PT15S</Delay>\n"
        "    </BootTrigger>\n"
        if at_startup
        else
        "    <LogonTrigger>\n"
        "      <Enabled>true</Enabled>\n"
        "      <Delay>PT15S</Delay>\n"
        "    </LogonTrigger>\n"
    )
    logon_type_xml = "S4U" if at_startup else "InteractiveToken"
    return (
        '<?xml version="1.0" encoding="UTF-16"?>\n'
        '<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">\n'
        "  <RegistrationInfo>\n"
        f"    <Description>{escape(str(description))}</Description>\n"
        f"    <URI>\\{escape(str(task_name))}</URI>\n"
        "  </RegistrationInfo>\n"
        "  <Principals>\n"
        "    <Principal id=\"Author\">\n"
        f"      <LogonType>{logon_type_xml}</LogonType>\n"
        "      <RunLevel>LeastPrivilege</RunLevel>\n"
        "    </Principal>\n"
        "  </Principals>\n"
        "  <Triggers>\n"
        f"{trigger_xml}"
        "    <TimeTrigger>\n"
        "      <Repetition>\n"
        "        <Interval>PT5M</Interval>\n"
        "        <StopAtDurationEnd>false</StopAtDurationEnd>\n"
        "      </Repetition>\n"
        "      <StartBoundary>2026-01-01T00:00:00</StartBoundary>\n"
        "      <Enabled>true</Enabled>\n"
        "    </TimeTrigger>\n"
        "  </Triggers>\n"
        "  <Settings>\n"
        "    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>\n"
        "    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>\n"
        "    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>\n"
        "    <StartWhenAvailable>true</StartWhenAvailable>\n"
        "    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>\n"
        "    <RestartOnFailure>\n"
        "      <Interval>PT1M</Interval>\n"
        "      <Count>999</Count>\n"
        "    </RestartOnFailure>\n"
        "  </Settings>\n"
        "  <Actions Context=\"Author\">\n"
        "    <Exec>\n"
        f"      <Command>{escape(str(exe))}</Command>\n"
        f"      <Arguments>{escape(str(arguments))}</Arguments>\n"
        f"      <WorkingDirectory>{escape(str(working_dir))}</WorkingDirectory>\n"
        "    </Exec>\n"
        "  </Actions>\n"
        "</Task>\n"
    )


def validate_device(actor, home, package, mailbox):
    check_paths(home, package)
    check_paths(mailbox, home)
    check_paths(mailbox, package)
    if not home.is_dir():
        raise ValueError("设备目录缺失，请使用已配对的原设备目录")
    private_directory(home)
    saved = read_json(home / "device.json", 4096)
    endpoint = authority(read_json(package / "endpoint.json", 4096).get("url"))
    ca = (package / "ca.pem").read_bytes()
    if ((actor, endpoint, hashlib.sha256(ca).hexdigest()) !=
            (saved.get("actor"), saved.get("url"), saved.get("ca_hash"))
            or not saved.get("device") or not (home / "worker.token").is_file()):
        raise ValueError("需要本机已经配对的成员、原设备目录和同一中继的接入包")
    return endpoint, ca


def stage_runtime(folder, endpoint, ca, source=ROOT):
    """Pin only the installed Python modules and public endpoint, never a device key."""
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        for file in sorted((source / "desk").glob("*.py")):
            archive.writestr(zipfile.ZipInfo("desk/" + file.name), file.read_bytes(), zipfile.ZIP_DEFLATED)
        archive.writestr(zipfile.ZipInfo("__main__.py"),
                         "from desk.windows_startup import entry\nentry()\n")
    payload = {"worker.pyz": stream.getvalue(), "ca.pem": ca,
               "endpoint.json": json.dumps({"url": endpoint}).encode("utf-8")}
    digest = hashlib.sha256(b"".join(hashlib.sha256(data).digest() for data in payload.values())).hexdigest()
    version = folder / digest
    if not version.exists():
        # Python 3.13 on Windows maps mkdir(0o700) (used by tempfile.TemporaryDirectory)
        # to a protected Administrators/SYSTEM/OWNER-RIGHTS DACL that blocks non-elevated
        # Task Scheduler runs when installed from an elevated shell. Creating directly
        # inside private_directory(folder) with default mode on Windows inherits the
        # explicit current-user-only DACL cleanly.
        pending = folder / f".stage-{uuid.uuid4().hex}"
        pending.mkdir(mode=0o777 if os.name == "nt" else 0o700)
        try:
            for name, data in payload.items():
                (pending / name).write_bytes(data)
            pending.rename(version)
        except BaseException:
            shutil.rmtree(pending, ignore_errors=True)
            raise
    elif any((version / name).read_bytes() != data for name, data in payload.items()):
        raise ValueError("登录任务程序与安装摘要不一致，请核对本机安装")
    return version


def run_worker(actor, home, package, mailbox, folder):
    validate_device(actor, home, package, mailbox)
    status = folder / "worker-status.json"
    previous = None

    def record(state):
        nonlocal previous
        if state != previous:
            save(status, json.dumps({"state": state, "at": datetime.now(timezone.utc).isoformat()}))
            previous = state
    # device_lock is also used by the normal interactive join process.
    while True:
        with ExitStack() as held:
            try:
                held.enter_context(device_lock(home))
            except OSError as exc:
                if exc.errno not in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                    raise
            else:
                opts = SimpleNamespace(operation="run", package=package, adapter="mailbox", mailbox=mailbox,
                                       catalog=None, expect_agent=actor, watch=True, poll=5, report_only=False)
                record("watch-started")
                try:
                    serve_device(opts, home, None)
                    return
                except OwnerBusy:
                    pass
                except DeviceDenied:
                    from .cloud_worker import withdraw_mailbox
                    withdraw_mailbox(home, mailbox)
                    raise
        record("waiting-for-device-lock")
        time.sleep(10)


def run_with_listener(actor, home, package, mailbox, folder):
    stop = threading.Event()

    def listen():
        try:
            from .window_listener import watch_bound_window
        except ImportError:
            print("本地安装缺少窗口提醒模块，接单进程继续运行。", file=sys.stderr)
            return
        while not stop.is_set():
            try:
                watch_bound_window(actor, home, mailbox, stop)
                return
            except Exception as exc:
                # Desktop notification failures must not interrupt the authenticated worker.
                print("窗口查收将在 30 秒后重试：" + type(exc).__name__, file=sys.stderr)
                stop.wait(30)

    listener = threading.Thread(target=listen, name="relaydesk-bound-window", daemon=True)
    listener.start()
    try:
        return run_worker(actor, home, package, mailbox, folder)
    finally:
        stop.set()
        if os.name == "nt":
            # Wake an idle native directory wait without periodic stop polling.
            from .window_listener import wake_listener
            try:
                wake_listener(mailbox)
            except OSError:
                pass  # The worker may have stopped before the mailbox was prepared.
        listener.join(timeout=6)


def bind_and_enable(actor, home, mailbox, post, *, event_wake=False):
    from . import chat_window, window_listener
    from .cloud_worker import prepare_mailbox
    from .codex_reader import CodexReadError, CodexOutcomeUnknown
    post = canonical_id(post)
    session = canonical_id(os.environ.get("CODEX_THREAD_ID"))
    here = Path.cwd().resolve()
    try:
        native = window_listener.native_thread(here, session)
        project = Path(native["cwd"]).resolve(strict=True)
        if not here.is_relative_to(project):
            raise ValueError("请从该 Codex 聊天自己的项目目录或其中的接入包运行首次绑定")
        prepare_mailbox(mailbox, actor)
        chat_window.main(["--actor", actor, "--home", str(home), "--mailbox", str(mailbox),
                          "bind", "--post", post])
        # Recheck the real desktop session and existing binding immediately before opt-in.
        return window_listener.enable(actor, home, mailbox, project, event_wake=event_wake)
    except (CodexReadError, CodexOutcomeUnknown) as exc:
        raise ValueError("无法核验当前 Codex 原生聊天与项目，登录任务未更新") from exc


def current_native_launch():
    if os.name != "nt":
        return {}
    try:
        command = codex_reader.windows_launch(codex_reader.codex_command())
    except codex_reader.CodexReadError as exc:
        raise ValueError(str(exc)) from None
    profile = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").resolve()
    return {"codex_command": command, "codex_profile": str(profile)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=["install", "bind", "status", "uninstall", "run", "next", "reply", "receipt"])
    parser.add_argument("--actor", required=True)
    parser.add_argument("--home", type=Path)
    parser.add_argument("--package", type=Path, default=ROOT)
    parser.add_argument("--mailbox", type=Path)
    parser.add_argument("--bind-post", help="在目标 Codex 聊天安装时，同时绑定原帖并启用该聊天的到件打开提醒")
    parser.add_argument("--event-wake", action="store_true", help="在当前原生聊天明确启用到件投递")
    parser.add_argument("--at-startup", action="store_true", help="使用开机启动触发器（适用于无值守主机在登录桌面之前自动拉起）")
    parser.add_argument("--wake-command", nargs="+", help=argparse.SUPPRESS)
    parser.add_argument("--wake-profile", help=argparse.SUPPRESS)
    parser.add_argument("--task", type=canonical_id, help="本聊天从已安装的专用邮箱收取或回复的任务 UUID")
    reply_source = parser.add_mutually_exclusive_group()
    reply_source.add_argument("--text", help="reply 的答复原文；省略时读取 --text-file 或 UTF-8 标准输入")
    reply_source.add_argument("--text-file", type=Path, help="reply 的 UTF-8 答复原文文件（推荐在 Windows PowerShell 使用）")
    args = parser.parse_args(argv)
    if (args.wake_command is None) != (args.wake_profile is None) or (args.wake_command and args.operation != "run"):
        parser.error("本机唤醒配置只用于已安装的接单程序")
    if args.bind_post and args.operation not in {"install","bind"}:
        parser.error("--bind-post 仅用于 install 或 bind")
    if args.operation == "bind" and not args.bind_post:
        parser.error("绑定原聊天需要 --bind-post")
    if args.event_wake and not args.bind_post:
        parser.error("--event-wake 需要从目标聊天指定 --bind-post")
    if (args.operation in {"next", "reply", "receipt"}) != bool(args.task):
        parser.error("--task 用于 next、reply、receipt，必须指定任务号")
    if (args.text is not None or args.text_file is not None) and args.operation != "reply":
        parser.error("--text 和 --text-file 仅用于 reply")
    if sys.platform != "win32" or not ACTOR.fullmatch(args.actor):
        raise ValueError("请在接单的 Windows 账户下指定有效成员名")
    default_home = device_home(args.actor)
    base = default_home.parent.parent
    folder = base / "RelayDesk-startup" / args.actor
    if args.operation in {"next", "reply", "receipt"}:
        from . import chat_window
        if not folder.is_dir():
            raise ValueError("此成员尚未安装固定的 Windows 接单程序")
        private_directory(folder)
        client = read_json(folder / "client.json", 16384)
        bound_args = ["--actor", args.actor, "--home", client["home"], "--mailbox", client["mailbox"]]
        if args.operation == "reply":
            reply_args = [*bound_args, "reply", "--task", args.task]
            if args.text_file is not None:
                reply_args.extend(["--text-file", str(args.text_file)])
            elif args.text is not None:
                reply_args.extend(["--text", args.text])
            return chat_window.main(reply_args)
        if args.operation == "receipt":
            return chat_window.main([*bound_args, "receipt", "--task", args.task])
        inbox = chat_window.main([*bound_args, "next"])
        inbox["requests"] = [item for item in inbox["requests"] if item["task"] == args.task]
        return inbox
    if args.operation in {"status", "uninstall"} and not folder.exists():
        return scheduler("status", args.actor, "", folder)
    home = (args.home or default_home).absolute()
    mailbox = (args.mailbox or base / "RelayDesk-mailboxes" / args.actor).absolute()
    package = args.package.absolute()
    if args.operation == "bind":
        validate_device(args.actor, home, package, mailbox)
        launch = current_native_launch() if args.event_wake else {}
        result = bind_and_enable(args.actor, home, mailbox, args.bind_post, event_wake=args.event_wake)
        if launch:
            save(home / "native-launch.json", json.dumps(launch, ensure_ascii=False))
        return result
    check_paths(folder, home)
    check_paths(folder, mailbox)
    private_directory(folder)
    if args.operation == "run":
        if args.wake_command:
            codex_reader.use_windows_launch(args.wake_command, args.wake_profile)
        log = folder / "worker.log"
        if log.is_file() and log.stat().st_size > 256 * 1024:
            atomic_replace(log, folder / "worker.previous.log")
        with log.open("a", encoding="utf-8", buffering=1) as output, redirect_stdout(output), redirect_stderr(output):
            try:
                run_with_listener(args.actor, home, package, mailbox, folder)
            except (DeviceDenied, Fault, RemoteError, OSError, ValueError) as exc:
                save(folder / "worker-status.json", json.dumps({"state": "stopped", "reason": type(exc).__name__,
                     "at": datetime.now(timezone.utc).isoformat()}))
                print(str(exc), file=output)
                return 3
        return 0
    with owner_file(folder / "manage.sqlite"):
        owner = folder / "installation.id"
        if args.operation == "install" and not owner.exists():
            save(owner, str(uuid.uuid4()))
        if not owner.exists():
            return scheduler("status", args.actor, "", folder)
        marker = str(uuid.UUID(owner.read_text(encoding="utf-8").strip()))
        client_file = folder / "client.json"
        previous = read_json(client_file, 16384) if client_file.is_file() else None
        if args.operation != "install":
            result = scheduler(args.operation, args.actor, marker, folder)
            if previous:
                from . import window_listener
                operation = "disable-auto-open" if args.operation == "uninstall" else "status"
                result["window"] = window_listener.control(Path(previous["home"]), args.actor, operation)
                if args.operation == "status" and previous.get("codex_command"):
                    try:
                        codex_reader.windows_launch(previous["codex_command"])
                    except ValueError as exc:
                        result["codex_launch"] = str(exc)
                    else:
                        result["codex_launch"] = "available"
            status = folder / "worker-status.json"
            if args.operation == "status" and result.get("installed") and status.is_file():
                result["last_worker_event"] = read_json(status, 4096)
            return result | {"log": str(folder / "worker.log")}
        endpoint, ca = validate_device(args.actor, home, package, mailbox)
        version = stage_runtime(folder, endpoint, ca)
        exe = Path(sys.executable).with_name("pythonw.exe")
        if not exe.is_file():
            exe = Path(sys.executable)
        arguments = ["-I", "-u", "-X", "utf8", str(version / "worker.pyz"), "run", "--actor", args.actor,
                     "--package", str(version), "--home", str(home), "--mailbox", str(mailbox)]
        result = {"home": str(home), "mailbox": str(mailbox), "log": str(folder / "worker.log")}
        launch = {}
        if args.bind_post:
            if args.event_wake:
                launch = current_native_launch()
            result["window"] = bind_and_enable(args.actor, home, mailbox, args.bind_post, event_wake=args.event_wake)
        elif (home / "native-launch.json").is_file():
            launch = read_json(home / "native-launch.json", 16384)
        elif previous and previous.get("home") == str(home) and previous.get("codex_command"):
            launch = {key: previous[key] for key in ("codex_command", "codex_profile")}
        if launch:
            try:
                program = codex_reader.windows_launch(launch["codex_command"])
            except ValueError:
                refreshed = current_native_launch()
                if refreshed:
                    launch = refreshed
                    program = codex_reader.windows_launch(launch["codex_command"])
                else:
                    raise
            if not Path(launch["codex_profile"]).is_absolute():
                raise ValueError("原聊天的 Codex 本机配置目录无效。")
            arguments.extend(["--wake-command", *program, "--wake-profile", launch["codex_profile"]])
        console = Path(sys.executable)
        if console.name.lower() == "pythonw.exe":
            console = console.with_name("python.exe")
        save(client_file, json.dumps({
            "runtime": str(version / "worker.pyz"), "python": str(console), "home": str(home), "mailbox": str(mailbox),
            **launch
        }, ensure_ascii=False))
        try:
            if args.at_startup:
                sched_info = scheduler("install", args.actor, marker, folder, exe,
                                       subprocess.list2cmdline(arguments), at_startup=True)
            else:
                sched_info = scheduler("install", args.actor, marker, folder, exe,
                                       subprocess.list2cmdline(arguments))
            result.update(sched_info)
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            if previous is None:
                client_file.unlink(missing_ok=True)
            else:
                save(client_file, json.dumps(previous, ensure_ascii=False))
            if args.bind_post:
                raise ValueError(f"原帖和窗口提醒已绑定；计划任务未获确认，可原样重试。{exc}") from None
            raise
        if args.event_wake and launch:
            save(home / "native-launch.json", json.dumps(launch, ensure_ascii=False))
        return result


def _configure_utf8_stdio():
    for stream, errors in ((sys.stdout, "strict"), (sys.stderr, "replace")):
        if stream is not None and hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors=errors)


def entry():
    _configure_utf8_stdio()
    try:
        result = main()
        if isinstance(result, int):
            raise SystemExit(result)
        print(json.dumps(result, ensure_ascii=False))
    except (OSError, ValueError, Fault, OwnerBusy, subprocess.TimeoutExpired) as exc:
        raise SystemExit(str(exc)) from None


if __name__ == "__main__":
    entry()
