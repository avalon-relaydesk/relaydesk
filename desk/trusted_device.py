"""机主在中继本机核对已配对设备，并决定是否允许它持续接单至撤销。"""
import argparse
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import re
import sqlite3
import time

from .invitation import actor_name
from .pair_registry import Registry, UNTIL_REVOKED, grant_revision
from .store import Fault


LABELS = {
    "unpaired": "等待设备首次认证", "expired": "设备授权已到期", "revoked": "设备授权已撤销",
    "restricted": "单任务或委托授权", "eligible": "设备已配对，按期到期", "trusted": "可持续接单至机主撤销",
}


def registry_connection(state, mode):
    path = (state / "pairing" / "registry.sqlite").resolve()
    if not path.is_file():
        raise Fault(404, "此状态目录尚未配置配对中继")
    db = sqlite3.connect(path.as_uri() + "?mode=" + mode, uri=True, timeout=10)
    db.row_factory = sqlite3.Row
    return db


def inspect(db, actor):
    row = db.execute("""SELECT actor,scope,thread,task,admission,code_until,device_until,follow_after,
        revoked,awaiting_device,external_task_only,mandate_id,device_hash,code_hash IS NOT NULL AS pending_code
        FROM grants WHERE actor=?""", (actor_name(actor),)).fetchone()
    if row is None:
        raise Fault(404, "该成员没有配对授权")
    device = row["device_hash"] or ""
    fingerprint = "rd1-" + device if re.fullmatch(r"[a-f0-9]{64}", device) else None
    if row["revoked"]:
        status = "revoked"
    elif row["device_until"] <= time.time():
        status = "expired"
    elif row["external_task_only"] or row["mandate_id"] is not None or row["follow_after"] is None:
        status = "restricted"
    elif row["awaiting_device"] or row["pending_code"] or not fingerprint or not row["admission"]:
        status = "unpaired"
    else:
        status = "trusted" if row["device_until"] == UNTIL_REVOKED else "eligible"
    return {"actor": actor, "scope": row["scope"], "thread": row["thread"], "status": status,
            "revision": grant_revision(row), "fingerprint": fingerprint, "device_until": row["device_until"]}


def status(state, actor):
    with closing(registry_connection(state, "ro")) as db:
        return inspect(db, actor)


def enable(state, actor, *, expected_revision, expected_fingerprint):
    with closing(registry_connection(state, "rw")) as db, db:
        db.execute("BEGIN IMMEDIATE")
        current = inspect(db, actor)
        if current["status"] not in {"eligible", "trusted"}:
            raise Fault(403, "需要已完成认证且仍有效的跟随机主派单设备")
        if expected_fingerprint != current["fingerprint"]:
            raise Fault(409, "确认期间设备或授权已变更，请重新查看当前设备")
        db.execute("""CREATE TABLE IF NOT EXISTS trusted_device_confirmations(
            actor TEXT PRIMARY KEY, reviewed_revision TEXT NOT NULL, applied_revision TEXT NOT NULL)""")
        if expected_revision != current["revision"]:
            # A successful POST may have lost its response. Only its original review of
            # this exact admission can be replayed against the already applied revision.
            if current["status"] == "trusted" and db.execute("""SELECT 1 FROM trusted_device_confirmations
                WHERE actor=? AND reviewed_revision=? AND applied_revision=?""",
                (actor, expected_revision, current["revision"])).fetchone():
                return current
            raise Fault(409, "确认期间设备或授权已变更，请重新查看当前设备")
        if current["status"] == "eligible":
            db.execute("UPDATE grants SET device_until=? WHERE actor=?", (UNTIL_REVOKED, actor))
            Registry.audit(db, actor, "trust-until-revoked")
            current = inspect(db, actor)
            db.execute("INSERT OR REPLACE INTO trusted_device_confirmations VALUES(?,?,?)",
                       (actor, expected_revision, current["revision"]))
        return current


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=["status", "enable"])
    parser.add_argument("--actor", required=True, help="本次核对的设备成员")
    parser.add_argument("--state", type=Path, default=Path(".relay"))
    args = parser.parse_args(argv)
    try:
        seen = status(args.state, args.actor)
        deadline = ("机主撤销时结束" if seen["device_until"] == UNTIL_REVOKED else
                    datetime.fromtimestamp(seen["device_until"], timezone.utc).astimezone().isoformat(timespec="seconds"))
        print(f"成员 {args.actor} · {LABELS[seen['status']]}\n项目范围 {seen['scope']}\n"
              f"当前原帖 {seen['thread']}\n公开设备指纹 {seen['fingerprint'] or '尚无'}\n设备期限 {deadline}")
        if args.operation == "enable" and seen["status"] != "trusted":
            if seen["status"] != "eligible":
                raise Fault(403, "请先在目标设备上完成有效的跟随机主派单配对")
            print("允许这台设备持续接收该范围内的只读派单。原有对话和交接邀请可随该授权继续，"
                  "双向互通保留自己的截止时间。机主可以在协作台收回设备授权。")
            if input("确认请键入上方成员名并按回车，直接回车取消：").strip() != args.actor:
                parser.exit(1, "已取消。\n")
            enable(args.state, args.actor, expected_revision=seen["revision"], expected_fingerprint=seen["fingerprint"])
            print(f"已允许 {args.actor} 持续接单至机主撤销。")
    except (EOFError, KeyboardInterrupt):
        parser.exit(1, "已取消。\n")
    except (Fault, OSError, ValueError, sqlite3.Error) as exc:
        parser.exit(2, str(exc) + "\n")


if __name__ == "__main__":
    main()
