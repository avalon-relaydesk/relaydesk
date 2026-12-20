"""Prepare a private native test-session baseline, then report the four Windows observations."""
import argparse
from contextlib import closing
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import platform
import sqlite3
import sys
import tempfile
from urllib.parse import urlsplit
import uuid

from desk import codex_reader, magpie_binding
from desk.fs_compat import atomic_replace, ensure_private_dir
from desk.worker import Catalog, Client, RemoteError, read_manifest


BASELINES = {
    "magpie": "Magpie 本地绑定与 Codex 项目、原生 ID 均已核对，本机 API 未报告活动",
    "magpie_blocked": "Magpie 本地绑定未通过核对",
    "specified": "本机已确认的专用会话",
    "discovered": "按测试目录找到的既有会话",
    "seeded": "联调前单独建立的测试基线",
    "none": "目录内没有既有会话",
    "no_idle": "目录内没有可确认空闲的专用会话",
    "ambiguous": "同目录有多条候选，未指定唯一会话",
    "missing": "指定会话不存在或所属目录不同",
    "blocked": "原生基线查询或创建受阻",
}
SIDEBAR = {
    "visible": "操作者已在 Windows 桌面项目栏展开该项目并核对本轮原生会话及交付",
    "missing": "操作者已检查项目栏，未找到本轮原生会话及交付",
    "unavailable": "本机桌面或其项目栏不可访问",
    "unverified": "尚未目视核对 Windows 桌面项目栏",
}


class ProbeError(ValueError):
    """Operator guidance suitable for copying into a handoff."""


def prepare(args):
    directory = args.project.resolve(strict=True)
    name, version = read_manifest(directory)
    if name != "relay-sample":
        raise ProbeError("所选目录的清单未标识为 relay-sample，请核对合成测试项目")
    use_magpie = getattr(args, "magpie_binding", False)
    record = getattr(args, "magpie_record", None)
    if record and not use_magpie:
        raise ProbeError("--magpie-record 需与 --magpie-binding 同用")
    catalog = args.catalog
    if catalog.exists():
        saved = json.loads(catalog.read_text(encoding="utf-8"))
        existing = Catalog(catalog).projects
        if (len(existing) != 1 or existing[0].path != directory or existing[0].scope != args.scope
                or existing[0].alias != args.alias or saved.get("baseline") not in BASELINES):
            raise ProbeError("已有目录表属于另一联调，请使用独立的本地目录表")
        if use_magpie:
            if saved["baseline"] not in {"magpie", "magpie_blocked"}:
                raise ProbeError("此票据已有其他基线；按原记录继续，独立比对绑定不能改写本单基线")
            if saved["baseline"] == "magpie":
                try:
                    current = magpie_binding.candidate_for(directory, record or existing[0].magpie_record)
                except magpie_binding.BindingUnavailable as error:
                    raise ProbeError(str(error)) from error
                if current != existing[0].codex_session:
                    raise ProbeError("Magpie 当前绑定与本票据的原准备记录不同，需核对原日志")
        print("已复用本机准备记录：" + BASELINES[saved["baseline"]])
        return
    ensure_private_dir(catalog.parent, parents=True, exist_ok=True)
    lock = catalog.with_name(catalog.name + ".prepare.lock")
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        raise ProbeError("基线准备正在进行或此前被中断。请检查原进程和专用会话，按交接文档恢复。") from None
    os.close(fd)
    # A crash before publishing the complete catalog deliberately leaves the reservation.
    # Another process can read a finished catalog, but cannot seed a second model turn.
    if catalog.exists():
        lock.unlink()
        return prepare(args)
    create_catalog(args, directory, version, use_magpie, record)
    lock.unlink()


def create_catalog(args, directory, version, use_magpie, record):
    catalog = args.catalog
    candidate = args.session
    if args.session_file:
        candidate = args.session_file.read_text(encoding="utf-8-sig").strip()
    note = ""
    try:
        if use_magpie:
            candidate = magpie_binding.candidate_for(directory, record)
            if not codex_reader.session_belongs_to(directory, candidate):
                raise magpie_binding.BindingUnavailable("Magpie 绑定的测试会话与本机所选项目不匹配")
            source = "magpie"
        elif candidate:
            candidate = str(uuid.UUID(candidate))
            source = "specified"
            if not codex_reader.session_belongs_to(directory, candidate):
                candidate, source = None, "missing"
        else:
            candidate, source = codex_reader.discover_test_session(directory)
            if args.seed_if_none and source == "none":
                candidate, _ = codex_reader.read_version(directory, None, version)
                source = "seeded"
    except (codex_reader.CodexReadError, codex_reader.CodexOutcomeUnknown, magpie_binding.BindingUnavailable) as error:
        candidate, source = None, "magpie_blocked" if use_magpie else "blocked"
        note = str(error)
    project = dict(scope=args.scope, path=str(directory), alias=args.alias, hints=[])
    if source == "magpie" and record:
        project["magpie_record"] = str(record.resolve(strict=True))
    if candidate:
        project["codex_session"] = candidate
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(dir=catalog.parent, mode="w", encoding="utf-8", delete=False) as out:
            tmp_path = Path(out.name)
            json.dump({"baseline": source, "baseline_reason": note, "projects": [project]}, out, ensure_ascii=False)
            out.flush()
            os.fsync(out.fileno())
        atomic_replace(tmp_path, catalog)
    except BaseException:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise
    print("已准备本地目录表：" + BASELINES[source])
    if note:
        print(note)


def check_journal_identity(db, agent, url):
    identity = db.execute("SELECT agent,endpoint FROM identity WHERE id=1").fetchone()
    if identity != (agent, url.rstrip("/")):
        raise ProbeError("本机工作日志与指定身份或中继不匹配")


def inspect_evidence(snapshot, journal, task_id, agent, url):
    """Verify a durable local receipt against the exact relay thread. Never expose private IDs."""
    records = [m for m in snapshot["messages"] if m["task_id"] == task_id]
    task = next((t for t in snapshot["tasks"] if t["id"] == task_id and t["target"] == agent), None)
    if task is None:
        raise ProbeError("原帖没有指派给此身份的指定任务")
    result = next((m for m in reversed(records) if m["actor"] == agent and m["kind"] in
                   {"succeeded", "failed", "decision", "clarification"}), None)
    with closing(sqlite3.connect(journal.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        check_journal_identity(db, agent, url)
        job = db.execute("SELECT event FROM jobs WHERE id=? AND thread_id=?", (task_id, snapshot["id"])).fetchone()
        native = db.execute("SELECT candidate,returned FROM native_checks WHERE task_id=?", (task_id,)).fetchone()
    by_id = {m["id"]: m for m in records}

    def dispatch_chain(item):
        ids = set()
        while item and item["id"] not in ids:
            ids.add(item["id"])
            if item["kind"] == "dispatch" and item["actor"] == task["actor"] and item["target"] == agent:
                return ids
            item = by_id.get(item["parent_id"])
        return set()

    claims = [m for m in records if m["kind"] == "accepted" and m["actor"] == agent and dispatch_chain(m)]
    accepted = bool(claims)
    claim_peer = bool(job and any(m.get("ingress") == "lan-peer" for m in claims))
    chain_ids = dispatch_chain(result)
    attached = any(m["id"] in chain_ids for m in claims)
    peer = bool(attached and result.get("ingress") == "lan-peer" and any(
        m["id"] in chain_ids and m.get("ingress") == "lan-peer" for m in claims))
    details = result["details"] if result else {}
    digest = details.get("artifact", "")
    body = details.get("artifact_body")
    local = json.loads(job[0]) if job and job[0] else None
    delivered = (task["status"] == "succeeded" and attached and result and result["kind"] == "succeeded"
                 and local and local["status"] == "succeeded" and local.get("details") == details
                 and isinstance(body, str) and digest == "sha256:" + hashlib.sha256(body.encode()).hexdigest())
    # An arbitrary chat/CLI list entry is not evidence for the local provider's returned UUID.
    same = bool(native and native[0] and native[0] == native[1] and details.get("session_mode") == "resume")
    return {
        "accepted": accepted, "claim_peer": claim_peer, "returned": bool(result), "artifact": digest if delivered else None,
        "same": same, "peer": peer, "native_completed": bool(native and native[1]), "status": task["status"],
        "parent": result["id"] if result else None, "target": task["actor"],
    }


def native_observation(journal, task_id, thread_id, project):
    """Prove the saved final reply using the private per-task challenge. Reporting never starts a turn."""
    available = {"baseline": None, "original": None, "returned": None, "marker": None, "turn": None,
                 "reason": "本任务尚无带验收标记的原生回执"}
    with closing(sqlite3.connect(journal.resolve().as_uri() + "?mode=rw", uri=True)) as db, db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='native_turn_proofs'").fetchone():
            available["reason"] = "旧版回执未记录本轮验收标记"
            return available
        row = db.execute("""
            SELECT j.project,n.candidate,n.returned,p.marker,p.version,p.verified_turn,p.baseline,p.blocker
            FROM jobs j JOIN native_turn_proofs p ON j.id=p.task_id LEFT JOIN native_checks n ON j.id=n.task_id
            WHERE j.id=? AND j.thread_id=?""", (task_id, thread_id)).fetchone()
        if not row:
            return available
        directory, candidate, returned, marker, version, turn, baseline, blocker = row
        available["baseline"] = baseline
        if not codex_reader.same_project(directory, project.path):
            available["reason"] = "本机执行目录与准备记录不一致"
            return available
        if candidate and candidate != project.codex_session:
            available["reason"] = "领取前的目录表与本次原生会话基线不一致"
            return available
        available.update(original=candidate, returned=returned, marker=marker)
        # After a lost CLI response, the unpredictable saved marker can still identify the result
        # in the exact preselected session; no fallback session is guessed.
        session = returned or candidate
        if not session:
            available["reason"] = blocker or "未取得可核对的原生会话"
            return available
        if not turn:
            try:
                turn = codex_reader.persisted_result_turn(project.path, session, version, marker)
            except (codex_reader.CodexOutcomeUnknown, codex_reader.CodexReadError) as error:
                available["reason"] = str(error)
                return available
            if not turn:
                available["reason"] = blocker or "指定会话的近期回合未找到匹配本次版本与标记的已完成回复"
                return available
            db.execute("UPDATE native_turn_proofs SET verified_turn=? WHERE task_id=?", (turn, task_id))
        available.update(turn=turn, returned=session)
        return available


def sidebar_message(choice, observation, native, windows):
    if choice != "visible":
        return SIDEBAR[choice]
    if not windows or not native["original"] or not native["marker"]:
        return "未核实。缺少 Windows 本机的既有会话基线或本轮标记"
    try:
        if observation:
            seen = json.loads(observation.read_text(encoding="utf-8-sig"))
            opened, marker = seen["thread_id"], seen["relay_marker"]
        elif sys.stdin.isatty():
            from getpass import getpass
            opened = getpass("从项目栏打开后，在此输入该会话的 ID 或 codex://threads/ 链接（本机隐藏输入）：")
            marker = getpass("输入桌面中本轮助手最终回复的 relay_marker（本机隐藏输入）：")
        else:
            return "未核实。缺少操作者从项目栏打开会话后取得的本地观察记录"
        if opened.startswith("codex://threads/"):
            opened = opened.removeprefix("codex://threads/")
        if str(uuid.UUID(opened.strip())) == native["original"] and marker == native["marker"]:
            return SIDEBAR["visible"]
    except (AttributeError, KeyError, OSError, TypeError, ValueError, EOFError):
        pass
    return "未核实。桌面观察的会话标识或最终回复标记与本轮记录不符"


def native_lines(args, thread_id, task_id, windows, same):
    baseline = Catalog(args.catalog).projects[0]
    native = native_observation(args.journal, task_id, thread_id, baseline)
    if native["turn"] and native["original"] and native["original"] == native["returned"]:
        continuity = "本机已从领取前的同一原生 UUID 读到本轮已完成的版本与唯一标记"
    elif native["turn"]:
        continuity = "检测到本轮已完成的版本与标记，原生 ID 属于新会话"
    else:
        continuity = "未核实。" + native["reason"]
        if same:
            continuity += "。CLI 曾返回相同 UUID"
    if not windows:
        continuity += "。当前核对环境为非 Windows"
    return [
        "原会话新增结果：" + continuity + "。基线来源：" + BASELINES.get(native["baseline"], "本任务日志未记录来源"),
        "桌面项目栏：" + sidebar_message(args.sidebar, args.sidebar_observation, native, windows),
    ]


def report(args):
    client = Client(args.url, args.token_file.read_text(encoding="utf-8-sig").strip(), args.ca_file)
    endpoint = "/api/threads/" + str(uuid.UUID(args.thread))
    task_id = str(uuid.UUID(args.task))
    windows = platform.system() == "Windows"
    try:
        thread = client.call(endpoint)
    except RemoteError:
        with closing(sqlite3.connect(args.journal.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            check_journal_identity(db, args.agent, args.url)
        print(f"联调验收 · {task_id}（本机记录）")
        print("Windows 真机接单和共享原帖交付：当前无法向中继核实。")
        print(*native_lines(args, str(uuid.UUID(args.thread)), task_id, windows, False), sep="\n")
        raise
    if thread.get("id") != str(uuid.UUID(args.thread)):
        raise ProbeError("返回的原帖 ID 与指定目标不同")
    result = inspect_evidence(thread, args.journal, task_id, args.agent, args.url)
    # The source OS and direct LAN address are explicit prerequisites of a cross-machine claim.
    host = urlsplit(args.url).hostname
    try:
        address = ipaddress.ip_address(host)
        lan = address.is_private and not address.is_loopback
    except ValueError:
        lan = False
    if result["claim_peer"] and windows and lan and args.ca_file:
        transport = "已核对。Windows 本机日志与中继的局域网对端接单事件一致"
    elif result["accepted"]:
        transport = "已见原帖接单；缺少 Windows 本机或局域网对端证据"
    else:
        transport = "尚未观察到该身份接单"
    delivered = ("已核对同一任务、发件身份、原帖因果关系及本机回执摘要"
                 if result["artifact"] else "尚未核实本机回执与原帖交付的匹配")
    lines = [
        f"联调验收 · {task_id}", "Windows 真机接单：" + transport + "。任务状态 " + result["status"],
        *native_lines(args, thread["id"], task_id, windows, result["same"]),
        "共享原帖交付：" + delivered,
    ]
    if result["artifact"]:
        lines.append("附件 " + result["artifact"])
    # Only controlled strings and an independently verified digest can enter the ordinary chat.
    message = "\n".join(lines)
    print(message)
    if args.post:
        if not result["parent"]:
            raise ProbeError("尚未收到指定代理的任务回帖，稍后重新读取")
        key = "windows-report-" + hashlib.sha256((task_id + message).encode()).hexdigest()
        client.call(endpoint + "/messages", dict(text=message, target=result["target"], key=key,
                                                parent_id=result["parent"]))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    setup = sub.add_parser("prepare", help="只在操作员选定的本机合成项目中寻找原生会话")
    setup.add_argument("--project", type=Path, required=True)
    setup.add_argument("--catalog", type=Path, required=True)
    setup.add_argument("--scope", default="windows-lan")
    setup.add_argument("--alias", default="relay-sample")
    ids = setup.add_mutually_exclusive_group()
    ids.add_argument("--session", help="明确属于此专用项目的空闲测试 UUID，仅本机使用")
    ids.add_argument("--session-file", type=Path)
    ids.add_argument("--magpie-binding", action="store_true", help="仅使用当前合成项目的本地 Magpie 绑定")
    setup.add_argument("--magpie-record", type=Path, help="本机私有 Magpie 绑定文件")
    setup.add_argument("--seed-if-none", action="store_true", help="确认无候选时先建一次独立只读测试基线")
    check = sub.add_parser("report", help="核对原帖与本机回执；--post 显式回复原帖")
    for field in ("url", "thread", "task"):
        check.add_argument("--" + field, required=True)
    for field in ("token-file", "journal", "catalog"):
        check.add_argument("--" + field, type=Path, required=True)
    check.add_argument("--ca-file", type=Path)
    check.add_argument("--agent", default="frontend-lan")
    check.add_argument("--sidebar", choices=SIDEBAR, default="unverified")
    check.add_argument("--sidebar-observation", type=Path, help="仅本机读取的桌面人工观察 JSON")
    check.add_argument("--post", action="store_true")
    args = parser.parse_args()
    try:
        (prepare if args.action == "prepare" else report)(args)
    except (RemoteError, ProbeError) as error:
        parser.exit(2, str(error) + "\n")
    except (ValueError, OSError, KeyError, TypeError, sqlite3.Error) as error:
        # Do not echo raw config/JSON content, filesystem paths or credentials in pasted logs.
        parser.exit(2, f"本机参数、清单、凭证文件或工作日志无法用于该操作（{type(error).__name__}）。\n")


if __name__ == "__main__":
    main()
