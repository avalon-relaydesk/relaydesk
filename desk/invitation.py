"""Create a private invitation, join with a verified worker package, or invite an existing cloud member."""
import argparse
from contextlib import closing
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
from urllib.parse import urlsplit

from .cloud_actor import read_bytes, read_json
from .enrollment import PRIVATE_V4, enrollment_lock
from .pair_client import ROOT, DeviceDenied, device_lock, private_directory, serve_device
from .pair_registry import ACTOR, CODE_ALPHABET, digest, registered
from .runtime import OwnerBusy
from .store import Fault
from .worker import RemoteError

ADAPTERS = ("codex", "hermes", "magpie", "mailbox", "fixture")
FIELDS = {"v", "actor", "url", "ca_sha256", "code", "until", "adapter", "policy"}
CODE = re.compile(f"[{CODE_ALPHABET}]{{4}}(?:-[{CODE_ALPHABET}]{{4}}){{3}}")
MAX_SIZE = 4096


def actor_name(value):
    if not isinstance(value, str) or not ACTOR.fullmatch(value) or value in {"owner", "relay"}:
        raise ValueError("成员名无效")
    return value


def authority(url):
    try:
        parts = urlsplit(url)
        host = ipaddress.IPv4Address(parts.hostname or "")
        port = parts.port
    except ValueError:
        raise ValueError("邀请中的中继地址无效") from None
    if (url != f"https://{host}:{port}" or port is None or not 1024 <= port <= 65535
            or not (host == ipaddress.IPv4Address("127.0.0.1") or any(host in net for net in PRIVATE_V4))):
        raise ValueError("邀请需要家庭私网中继的规范 HTTPS 地址")
    return url


def read_invite(path):
    data = read_json(path, MAX_SIZE)
    if set(data) != FIELDS or type(data["v"]) is not int or data["v"] != 1:
        raise ValueError("邀请文件版本或字段无效")
    actor_name(data["actor"])
    if (not isinstance(data["url"], str) or not isinstance(data["ca_sha256"], str)
            or not re.fullmatch("[0-9a-f]{64}", data["ca_sha256"]) or type(data["until"]) is not int
            or not isinstance(data["code"], str) or not CODE.fullmatch(data["code"])
            or data["adapter"] not in ADAPTERS or data["policy"] not in ("single", "follow-owner")):
        raise ValueError("邀请内容无效")
    authority(data["url"])
    return data


def fingerprint(ca):
    return hashlib.sha256(read_bytes(ca, 32768)).hexdigest()


def grant_row(state, actor):
    with closing(sqlite3.connect((state / "pairing/registry.sqlite").resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        return db.execute("SELECT * FROM grants WHERE actor=?", (actor,)).fetchone()


def publish(path, data):
    private_directory(path.parent)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        stage = Path(stream.name)
        try:
            stream.write((json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode())
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            stream.close()
            stage.unlink(missing_ok=True)
            raise
    try:
        try:
            os.link(stage, path)
        except FileExistsError:
            if read_json(path, MAX_SIZE) != data:
                raise ValueError("邀请目标已有其他内容，请核对私有邀请目录") from None
    finally:
        stage.unlink(missing_ok=True)


def generation(row):
    return int(row["code_until"] * 1_000_000)


def pending_code(directory, row):
    if row["code_until"] <= time.time() or not row["code_hash"]:
        return None
    actor = row["actor"]
    raw = directory / (actor + ".txt")
    candidates = []
    if raw.exists():
        candidates.append(read_bytes(raw, 128).decode("ascii").strip())
    for path in directory.glob(f"{actor}-{generation(row)}-*.relay-invite.json"):
        candidates.append(read_invite(path)["code"])
    return next((c for c in candidates if CODE.fullmatch(c) and
                 secrets.compare_digest(digest(c.replace("-", "")), row["code_hash"])), None)


def create(state, actor, adapter, follow=False, replace_code=False):
    from .pair import issue, settings
    actor_name(actor)
    if adapter not in ADAPTERS:
        raise ValueError("请选择受支持的成员适配器")
    url = authority(settings(state)["url"])
    pin = fingerprint(state / "pairing/pickup/ca.pem")
    directory = state / "pairing/invitations"
    private_directory(directory)
    with enrollment_lock(state):
        row = grant_row(state, actor)
        if row and (row["device_hash"] or row["revoked"] or row["device_until"] <= time.time()):
            raise ValueError("该成员已有设备、已撤销或设备期限已结束，请核对现有授权")
        if row and follow and row["follow_after"] is None:
            raise ValueError("该成员的既有授权限于单任务，请机主核对授权策略")
        continuous = (row["follow_after"] is not None) if row else follow
        code = pending_code(directory, row) if row else None
        if code is None:
            if row and row["code_until"] > time.time() and not replace_code:
                raise ValueError("尚有可兑码，但缺少私有明文副本；机主可用 --replace-code 明确重发")
            code = issue(state, actor, follow_owner=continuous)
            row = grant_row(state, actor)
        path = directory / f"{actor}-{generation(row)}-{adapter}.relay-invite.json"
        data = dict(v=1, actor=actor, url=url, ca_sha256=pin, code=code, until=int(row["code_until"]),
                    adapter=adapter, policy="follow-owner" if continuous else "single")
        publish(path, data)
        return path


def join(path, package, home=None, mailbox=None, catalog=None, once=False):
    data = read_invite(path)
    actor = data["actor"]
    endpoint = read_json(package / "endpoint.json", MAX_SIZE)
    if endpoint != {"url": data["url"]} or not secrets.compare_digest(fingerprint(package / "ca.pem"), data["ca_sha256"]):
        raise ValueError("邀请的中继地址或证书指纹与已核验的接入包不符")
    base = (Path(os.environ["LOCALAPPDATA"]) if os.name == "nt" else
            Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share"))
    home = home or base / "RelayDesk" / actor
    if mailbox and data["adapter"] != "mailbox":
        raise ValueError("本邀请选择了其他适配器")
    if data["adapter"] == "mailbox":
        from .cloud_host import check_paths
        mailbox = mailbox or base / "RelayDesk-mailboxes" / actor
        check_paths(mailbox, home)
        if path.resolve().is_relative_to(mailbox.resolve()):
            raise ValueError("请把私有邀请移到成员交换邮箱之外")
        if catalog:
            raise ValueError("邮箱成员仅交换本次会商的公开文本")
    if (home.is_symlink() or home.resolve().is_relative_to(package.resolve())
            or package.resolve().is_relative_to(home.resolve()) or path.resolve().is_relative_to(home.resolve())):
        raise ValueError("设备凭据需要与邀请文件和接入包分开的独占目录")
    if not home.exists() and data["until"] <= time.time():
        raise ValueError("邀请已到期，请机主重发")
    private_directory(home)
    if not (home / "device.json").exists() and any(
            entry.name not in {".lock", "invitation-binding.json"} for entry in home.iterdir()):
        raise ValueError("首次加入需使用新的成员专属目录")
    with device_lock(home):
        bound = {"actor": actor, "url": data["url"], "ca_sha256": data["ca_sha256"]}
        marker = home / "invitation-binding.json"
        device = home / "device.json"
        if marker.exists() and read_json(marker, MAX_SIZE) != bound:
            raise ValueError("设备目录已绑定其他成员或中继")
        saved = read_json(device, MAX_SIZE) if device.exists() else None
        if saved is not None:
            if (saved.get("actor", actor if marker.exists() else None), saved.get("url"), saved.get("ca_hash")) != (
                    actor, data["url"], data["ca_sha256"]):
                raise ValueError("设备目录属于其他成员或中继")
        if data["until"] <= time.time() and saved is None:
            raise ValueError("邀请已到期，请机主重发")
        publish(marker, bound)

        def code():
            if data["until"] <= time.time():
                raise ValueError("邀请已到期，请机主重发")
            return data["code"]

        args = SimpleNamespace(operation="join", adapter=data["adapter"], package=package, catalog=catalog,
                               watch=not once and data["policy"] == "follow-owner", expect_agent=actor, mailbox=mailbox,
                               poll=5, report_only=False)
        try:
            serve_device(args, home, code)
        except DeviceDenied:
            if mailbox:
                from .cloud_worker import withdraw_mailbox
                withdraw_mailbox(home, mailbox)
            raise


def cloud_message(state, actor, page=None):
    actor_name(actor)
    member = registered(state / "pairing").get(actor, {})
    if member.get("pairing_status") != "paired" or member.get("pairing_policy") != "follow-owner":
        raise ValueError("此指令需要该成员已有有效的持续接单授权")
    if page:
        parts = urlsplit(page)
        if (parts.scheme != "https" or parts.netloc != "chatgpt.com" or
                not re.fullmatch(r"/space/page_[a-f0-9]{32}", parts.path) or parts.query or parts.fragment
                or page != f"https://chatgpt.com{parts.path}"):
            raise ValueError("请使用无查询参数的私有 ChatGPT Space 页面正式地址")
        route = f"在已获准的私有页面 {page} 查收明确交给 {actor} 的开放问题，在原问题的评论内回复"
    else:
        route = (f"从已绑定给 {actor} 的 RelayDesk inbox 工具查收问题，把当次 task、challenge 与自己的原文"
                 "交给同一邮箱的 reply 工具")
    return (f"请以你现有的个人 Agent 身份 {actor} 加入 RelayDesk。{route}。由当前个人对话独立形成答复，"
            "只使用该问题允许公开的资料。请先核对入口可用；以后在本对话运行且有新任务时继续查收。"
            "若你的宿主需要单独设置触发器，请告诉主人可用的方式，按主人确认的频率或事件持续检查。")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    make = commands.add_parser("create")
    make.add_argument("--actor", required=True)
    make.add_argument("--state", type=Path, default=Path(".relay"))
    make.add_argument("--adapter", choices=ADAPTERS, required=True)
    make.add_argument("--follow-owner", action="store_true", help="为新成员授权同范围后续只读派单")
    make.add_argument("--replace-code", action="store_true", help="已有有效码但机主缺少明文副本时明确重新签发")
    use = commands.add_parser("join")
    use.add_argument("file", type=Path)
    use.add_argument("--package", type=Path, default=ROOT)
    use.add_argument("--home", type=Path)
    use.add_argument("--mailbox", type=Path)
    use.add_argument("--catalog", type=Path)
    use.add_argument("--once", action="store_true")
    note = commands.add_parser("message")
    note.add_argument("--actor", required=True)
    note.add_argument("--state", type=Path, default=Path(".relay"))
    routes = note.add_mutually_exclusive_group(required=True)
    routes.add_argument("--page")
    routes.add_argument("--mailbox-tool", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.action == "create":
            print(create(args.state, args.actor, args.adapter, args.follow_owner, args.replace_code).resolve())
        elif args.action == "join":
            join(args.file, args.package, args.home, args.mailbox, args.catalog, args.once)
        else:
            print(cloud_message(args.state, args.actor, args.page))
    except DeviceDenied as exc:
        parser.exit(3, f"{exc}\n")
    except (Fault, OwnerBusy, RemoteError, ValueError, OSError, sqlite3.Error, subprocess.SubprocessError) as exc:
        parser.exit(2, f"{exc}\n")
    except KeyboardInterrupt:
        return


if __name__ == "__main__":
    main()
