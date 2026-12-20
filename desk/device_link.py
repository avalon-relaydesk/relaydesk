"""Bind a locally generated device secret by its public fingerprint on the relay host."""
import argparse
import hashlib
from pathlib import Path
import re
import secrets
import sqlite3
import subprocess
import time
from types import SimpleNamespace

from .cloud_actor import read_json
from .cloud_host import check_paths
from .invitation import actor_name, authority
from .pair_client import ROOT, DeviceDenied, connect, device_lock, private_directory, save, serve_device, transient
from .pair_registry import Registry, digest, safe_secret
from .peer_chat import device_home
from .runtime import OwnerBusy
from .store import Fault, as_json
from .worker import RemoteError


def prepare_device(home, package, actor):
    url = authority(read_json(package / "endpoint.json", 4096).get("url"))
    ca_hash = hashlib.sha256((package / "ca.pem").read_bytes()).hexdigest()
    device = home / "device.json"
    binding = {"url": url, "ca_hash": ca_hash, "actor": actor}
    marker = home / "invitation-binding.json"
    if marker.exists() and read_json(marker, 4096) != {"url": url, "ca_sha256": ca_hash, "actor": actor}:
        raise ValueError("设备目录已经绑定其他中继或成员")
    if device.exists():
        saved = read_json(device, 4096)
        if saved.get("actor") is None and marker.exists():
            saved["actor"] = actor
        if any(saved.get(key) != value for key, value in binding.items()):
            raise ValueError("设备目录已经绑定其他中继或成员")
        secret = safe_secret(saved.get("device"))
    else:
        if any(p.name not in {".lock", "invitation-binding.json"} for p in home.iterdir()):
            raise ValueError("首次加入需要新的成员专属目录")
        secret = secrets.token_urlsafe(32)
        save(device, as_json(binding | {"device": secret}))
    return "rd1-" + digest(secret)


def approve(state, actor, fingerprint):
    actor_name(actor)
    if not re.fullmatch(r"rd1-[a-f0-9]{64}", fingerprint):
        raise ValueError("请核对 Windows 显示的完整公开设备指纹 rd1-…")
    if not (state / "pairing" / "registry.sqlite").is_file():
        raise ValueError("此目录尚未初始化配对端点")
    registry = Registry(state / "pairing")
    public_hash = fingerprint[4:]
    with registry.transaction() as db:
        grant = db.execute("SELECT * FROM grants WHERE actor=?", (actor,)).fetchone()
        if not grant or grant["revoked"] or grant["device_until"] <= time.time():
            raise Fault(403, "这位成员需要机主先签发有效的入会授权")
        if grant["device_hash"] is not None:
            if secrets.compare_digest(grant["device_hash"], public_hash):
                return
            raise Fault(409, "这位成员已有其他配对设备，请机主先核对原授权")
        try:
            db.execute("UPDATE grants SET device_hash=?,code_hash=NULL,awaiting_device=1 WHERE actor=?", (public_hash, actor))
        except sqlite3.IntegrityError:
            raise Fault(409, "这台设备已与其他成员配对") from None
        registry.audit(db, actor, "owner-confirmed-device")


def join(args):
    actor = actor_name(args.actor)
    home = args.home or device_home(actor)
    package = args.package.resolve(strict=True)
    if home.is_symlink() or home.resolve().is_relative_to(package) or package.is_relative_to(home.resolve()):
        raise ValueError("设备状态目录需要与接入包分开")
    mailbox = None
    if args.adapter == "mailbox":
        mailbox = args.mailbox or device_home(actor).parent.parent / "RelayDesk-mailboxes" / actor
        check_paths(mailbox, home)
        if mailbox.resolve().is_relative_to(package) or package.is_relative_to(mailbox.resolve()):
            raise ValueError("成员邮箱需要与接入包分开")
    elif args.mailbox:
        raise ValueError("指定 --mailbox 时请选择邮箱适配器")
    private_directory(home)
    with device_lock(home):
        fingerprint = prepare_device(home, package, actor)
        print(f"{actor} public device fingerprint: {fingerprint}", flush=True)
        until = time.monotonic() + args.wait
        # Probe renew with our own stored secret. Only the local owner can approve its digest.
        while True:
            try:
                connect(package, home, None, actor)
                break
            except RemoteError as exc:
                if exc.status == 401 and (home / "worker.token").exists():
                    if mailbox:
                        from .cloud_worker import withdraw_mailbox
                        withdraw_mailbox(home, mailbox)
                    raise DeviceDenied("该设备原有授权已撤销或到期") from None
                if exc.status != 401 and not transient(exc):
                    raise
                remaining = until - time.monotonic()
                if remaining <= 0:
                    raise ValueError("等候超时。请核对机主已批准此指纹，且设备能访问私网中继；可用同一目录重试") from None
                time.sleep(min(5, remaining))
        options = SimpleNamespace(operation="run", adapter=args.adapter, package=package, catalog=None,
                                  watch=not args.once, expect_agent=actor, mailbox=mailbox, poll=5, report_only=False)
        try:
            serve_device(options, home, None)
        except DeviceDenied:
            if mailbox:
                from .cloud_worker import withdraw_mailbox
                withdraw_mailbox(home, mailbox)
            raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    local = sub.add_parser("approve")
    local.add_argument("--actor", required=True)
    local.add_argument("--fingerprint", required=True)
    local.add_argument("--state", type=Path, default=Path(".relay"))
    remote = sub.add_parser("join")
    remote.add_argument("--actor", required=True)
    remote.add_argument("--adapter", choices=("mailbox", "codex", "hermes", "magpie", "fixture"), default="mailbox")
    remote.add_argument("--home", type=Path)
    remote.add_argument("--mailbox", type=Path)
    remote.add_argument("--package", type=Path, default=ROOT)
    remote.add_argument("--once", action="store_true")
    remote.add_argument("--wait", type=int, default=900, help="首次等候机主确认的秒数，可原样重试")
    args = parser.parse_args()
    try:
        if args.action == "approve":
            approve(args.state, args.actor, args.fingerprint)
            print(f"已确认 {args.actor} 的设备指纹。")
        elif 0 <= args.wait <= 86400:
            join(args)
        else:
            parser.error("--wait 应为 0 至 86400 秒")
    except KeyboardInterrupt:
        pass
    except DeviceDenied as exc:
        parser.exit(3, str(exc) + "\n")
    except (Fault, OSError, ValueError, OwnerBusy, RemoteError, subprocess.SubprocessError) as exc:
        parser.exit(2, str(exc) + "\n")


if __name__ == "__main__":
    main()
