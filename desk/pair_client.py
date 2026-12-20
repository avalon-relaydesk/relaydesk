"""Pair an independently installed worker and finish one scoped inspection."""
import argparse
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
import getpass
import hashlib
import json
import os
from pathlib import Path
import secrets
import stat
import subprocess
import sys
import time
import ssl
import tempfile
from types import SimpleNamespace

from .fs_compat import atomic_write_text
from .runtime import OwnerBusy, worker_owner
from .worker import ADAPTERS, Catalog, Client, Journal, RemoteError, VersionAdapter, Worker

ROOT = Path(__file__).resolve().parents[1]


def private_directory(path):
    if os.name == "nt":
        from . import windows_acl
        windows_acl.private_directory(path)
        return
    path.mkdir(parents=True, mode=0o700, exist_ok=True)
    st = path.lstat()
    if not stat.S_ISDIR(st.st_mode) or path.is_symlink():
        raise ValueError("设备状态目录必须为当前用户拥有的普通目录")
    if st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise ValueError("设备状态目录需归当前用户独占（0700）")


def save(path, text):
    atomic_write_text(path, text, encoding="utf-8", mode=0o600, create_parents=True)


@contextmanager
def device_lock(path):
    with (path / ".lock").open("a+b") as lock:
        if os.name == "nt":
            import msvcrt
            if lock.seek(0, 2) == 0:
                lock.write(b"0")
                lock.flush()
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield  # Closing the descriptor releases the OS lock, including after process death.


def connect(package, home, ask, expected_actor=None):
    ca = package / "ca.pem"
    url = json.loads((package / "endpoint.json").read_text(encoding="utf-8"))["url"]
    ca_hash = hashlib.sha256(ca.read_bytes()).hexdigest()
    if not url.startswith("https://"):
        raise ValueError("接入包必须指定 HTTPS")
    bootstrap = Client(url, "", ca)
    if bootstrap.call("/healthz").get("mode") != "paired":
        raise ValueError("接入包与所连接的中继不符")
    state = home / "device.json"
    if state.exists():
        saved = json.loads(state.read_text(encoding="utf-8"))
        if (saved["url"], saved["ca_hash"]) != (url, ca_hash):
            raise ValueError("已配对设备的中继地址或 CA 发生变化，请由机主核对")
        device = saved["device"]
    else:
        device = secrets.token_urlsafe(32)
        saved = {"device": device, "url": url, "ca_hash": ca_hash}
        save(state, json.dumps(saved))
    access = secrets.token_urlsafe(32)
    body = {"access": access, "device": device}
    if expected_actor and saved.get("actor", expected_actor) != expected_actor:
        raise ValueError("设备目录属于另一成员")
    if expected_actor or "actor" in saved:
        body["expected_actor"] = expected_actor or saved["actor"]
    try:
        # If the join response disappeared, the saved device secret still recovers it.
        grant = bootstrap.call("/api/pair/renew", body)
    except RemoteError as exc:
        if exc.status != 401 or ask is None:
            raise
        if "actor" in saved:
            # A locally retained old journal remains available after explicit re-admission.
            device = secrets.token_urlsafe(32)
            body["device"] = device
            saved["device"] = device
            save(state, json.dumps(saved))
        grant = bootstrap.call("/api/pair/join", body | {"code": ask().strip()})
    if saved.get("actor", grant["actor"]) != grant["actor"]:
        raise ValueError("续票返回的成员身份不匹配")
    save(state, json.dumps(saved | {"actor": grant["actor"], "scope": grant["scope"]}))
    save(home / "worker.token", access + "\n")
    client = Client(url, access, ca)
    return client, grant


def self_check(client, grant):
    me = client.call("/api/me")
    thread = client.call("/api/threads/" + grant["thread"])
    tasks = [t for t in thread.get("tasks", []) if t["id"] == grant["task"] and t["target"] == grant["actor"]]
    if (me["id"], me["scopes"], me["bound"]) != (grant["actor"], [grant["scope"]], grant["task"]) or len(tasks) != 1:
        raise ValueError("核实身份、项目、原帖或任务时不一致")
    return tasks[0]


def run(args, home, client, grant, task):
    if args.adapter == "mailbox":
        from .cloud_worker import mailbox_step
        mailbox_step(client, grant, task, home, args.mailbox)
        return
    catalog, journal = home / "catalog.json", home / "worker.sqlite"
    adapter = args.adapter or ("windows-check" if os.name == "nt" else "fixture")
    if args.catalog and adapter == "windows-check":
        raise ValueError("Windows 原生验收使用 --project 生成本次绑定目录表")
    if args.catalog:
        catalog = args.catalog.resolve(strict=True)
    if adapter == "windows-check":
        if os.name != "nt":
            raise ValueError("请在 Windows 原生桌面用户下执行 Windows 验收")
        from probes import windows
        if args.project or not catalog.exists():
            if not args.project and args.watch and not sys.stdin.isatty():
                raise ValueError("后台 Windows 服务首次启动时请指定 --project")
            project = args.project or Path(input("本机已绑定的 relay-sample 测试仓库目录：").strip())
            windows.prepare(SimpleNamespace(project=project, catalog=catalog, scope=grant["scope"],
                alias="relay-sample", session=None, session_file=None, magpie_binding=True,
                magpie_record=args.magpie_record, seed_if_none=False))
    elif not catalog.exists():
        sample = (args.package / "fixtures/sample").resolve(strict=True)
        save(catalog, json.dumps({"projects": [{"alias": "relay-sample", "scope": grant["scope"],
                                                "hints": ["sample"], "path": str(sample)}]}))
    elif not args.catalog and json.loads(catalog.read_text(encoding="utf-8")).get("baseline"):
        raise ValueError("已有 Windows 验收目录表，不能切换执行适配器")
    if task.get("started_at") and not journal.is_file():
        raise ValueError("已有启动记录，请先恢复原有设备日志")
    book = Journal(journal, grant["actor"], client.url)
    claimed = False
    try:
        if not args.report_only:
            claimed = Worker(client, grant["actor"], Catalog(catalog), book, VersionAdapter(adapter)).once()
    finally:
        book.db.close()
    if adapter == "windows-check" and (claimed or args.report_only or task["status"] in {"succeeded", "failed"}):
        windows.report(SimpleNamespace(url=client.url, token_file=home / "worker.token",
                       ca_file=args.package / "ca.pem", thread=grant["thread"], task=grant["task"],
                       journal=journal, catalog=catalog, agent=grant["actor"], sidebar=args.sidebar,
                       sidebar_observation=args.sidebar_observation, post=True))


class DeviceDenied(Exception):
    pass


def transient(error):
    cause = getattr(error.__cause__, "reason", None)
    if isinstance(cause, ssl.SSLCertVerificationError):
        return False
    return error.status in {None, 408, 429, 500, 502, 503, 504}


def serve_device(args, home, ask):
    client = grant = None
    previous = None
    retry = args.poll
    acquired = False
    peer_retry_at = 0.0
    with ExitStack() as owners:
        cached = home / "device.json"
        token_file = home / "worker.token"
        if args.operation != "check" and cached.is_file() and token_file.is_file():
            known = json.loads(cached.read_text(encoding="utf-8"))
            if "actor" in known:
                owners.enter_context(worker_owner(known["actor"], known["url"], token_file.read_text(encoding="utf-8-sig").strip()))
                acquired = True
        while True:
            if grant and grant["device_until"] <= time.time():
                # A sleeping client may still hold the deadline from before the owner
                # extended this very device. Ask the authority before processing work.
                client = None
            # Renew early enough to finish a bounded model turn. At the absolute
            # device deadline, rotating cannot extend the session.
            if grant and grant["access_until"] < time.time() + 300 and grant["access_until"] < grant["device_until"]:
                client = None
            try:
                if client is None:
                    try:
                        client, grant = connect(args.package, home, ask, getattr(args, "expect_agent", None))
                    except RemoteError as error:
                        if error.status == 401:
                            raise DeviceDenied("配对码或设备授权无效、已撤销或到期；请机主核对后重新签发") from None
                        raise
                    ask = None
                    if not acquired and args.operation != "check":
                        owners.enter_context(worker_owner(grant["actor"], client.url, client.token))
                        acquired = True
                if args.watch and args.adapter == "mailbox" and time.monotonic() >= peer_retry_at:
                    from .peer_mailbox import poll
                    try:
                        poll(client, grant, home, args.mailbox)
                    except RemoteError as error:
                        if not transient(error):
                            raise
                        # A brief peer API outage must not starve the ordinary task's lease.
                        peer_retry_at = time.monotonic() + min(5, args.poll)
                settled = previous is not None and previous[0] == grant["task"] and previous[1] in {"succeeded", "failed"}
                if not settled:
                    task = self_check(client, grant)
                    if args.operation != "check" and (not args.watch or task["status"] not in {"waiting_peer", "decision", "clarification"}):
                        run(args, home, client, grant, task)
                        task = self_check(client, grant)
                    observation = (task["id"], task["status"])
                    if observation != previous:
                        print(json.dumps({"at": datetime.now(timezone.utc).isoformat(), "agent": grant["actor"],
                            "thread_id": grant["thread"], "task_id": task["id"], "status": task["status"]}), flush=True)
                    previous = observation
                if not args.watch:
                    return
                if previous and previous[1] in {"succeeded", "failed"}:
                    if client.call("/api/pair/next", {})["changed"]:
                        client = None
                        continue
                retry = args.poll
            except RemoteError as error:
                if not args.watch:
                    raise
                if error.status == 401 and client is not None:
                    # Manual or automatic re-assignment invalidates only the old work token.
                    client = None
                    continue
                if not transient(error):
                    raise
                if retry == args.poll:
                    print("与中继的连接暂时中断，正在重试。", file=sys.stderr, flush=True)
                time.sleep(retry)
                retry = min(60, retry * 2)
                continue
            # A live mailbox needs to renew its lease while the external agent is thinking.
            time.sleep(min(5, args.poll) if args.adapter == "mailbox" else args.poll)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("operation", choices=["join", "check", "run"], nargs="?", default="join")
    p.add_argument("--package", type=Path, default=ROOT)
    p.add_argument("--home", type=Path, help="成员私有目录；一般无需指定")
    p.add_argument("--adapter", choices=(*ADAPTERS, "mailbox"))
    p.add_argument("--mailbox", type=Path, help="此成员独享的云端问答交换目录")
    p.add_argument("--expect-agent", help="仅兑换为这个成员签发的码")
    p.add_argument("--catalog", type=Path, help="本设备批准用于讨论的本地目录表")
    p.add_argument("--watch", action="store_true", help="常驻并主动等待下一项已授权任务")
    p.add_argument("--poll", type=int, default=5, choices=range(1, 61), metavar="1..60")
    p.add_argument("--project", type=Path, help="已绑定 Magpie 的合成 Windows 项目")
    p.add_argument("--magpie-record", type=Path)
    p.add_argument("--sidebar", choices=["unverified", "visible", "missing", "unavailable"], default="unverified")
    p.add_argument("--sidebar-observation", type=Path)
    p.add_argument("--report-only", action="store_true")
    args = p.parse_args()
    if (args.adapter == "mailbox") != bool(args.mailbox):
        p.error("--adapter mailbox 与 --mailbox DIR 必须一同指定")
    if args.mailbox and (args.catalog or args.project or args.report_only):
        p.error("邮箱成员只交换本次会商的公开文本")
    if args.watch and (args.operation == "check" or args.report_only):
        p.error("--watch 仅与 join 或 run 的工作模式组合")
    endpoint = (args.package / "endpoint.json").read_bytes()
    base = Path(os.environ["LOCALAPPDATA"]) if os.name == "nt" else Path.home() / ".local/share"
    home = args.home or base / "RelayDesk" / hashlib.sha256(endpoint).hexdigest()[:16]
    if args.mailbox:
        from .cloud_host import check_paths
        check_paths(args.mailbox, home)
    private_directory(home)
    with device_lock(home):
        ask = (lambda: getpass.getpass("输入一次性配对码：")) if args.operation == "join" else None
        try:
            serve_device(args, home, ask)
        except DeviceDenied:
            if args.mailbox:
                from .cloud_worker import withdraw_mailbox
                withdraw_mailbox(home, args.mailbox)
            raise


if __name__ == "__main__":
    try:
        main()
    except DeviceDenied as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(3) from None
    except KeyboardInterrupt:
        pass
    except (OwnerBusy, RemoteError, ValueError, OSError, subprocess.SubprocessError) as exc:
        raise SystemExit(str(exc)) from None
