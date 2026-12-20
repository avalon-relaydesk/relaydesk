"""Forward one owner-authorized public question, then reconcile the provider's task and RelayDesk's receipt."""
import argparse
from datetime import datetime, timezone
from getpass import getpass
import hashlib
from http.client import HTTPException
import json
from pathlib import Path
import secrets
import time
from urllib import error, parse, request
import uuid

from .cloud_worker import get_lease, strict_object
from .pair_client import connect, device_lock, private_directory, save, self_check, transient
from .public_text import PRIVATE_MATERIAL
from .worker import NoRedirect, RemoteError


class ProtocolError(ValueError):
    """The provider's records cannot establish the requested exchange."""


def stamp():
    return datetime.now(timezone.utc).isoformat()


def sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def https_origin(url):
    parts = parse.urlsplit(url)
    if (parts.scheme != "https" or not parts.hostname or parts.username is not None or parts.password is not None
            or parts.query or parts.fragment or any(c.isspace() or ord(c) < 32 for c in url) or "\\" in url):
        raise ValueError("请使用机主确认的 HTTPS 地址，凭据须单独提供")
    return parts.hostname.lower(), parts.port or 443


class Provider:
    def __init__(self, card, rpc, skill, token=None):
        if https_origin(card) != https_origin(rpc):
            raise ValueError("厂商名片与任务接口须由同一 HTTPS 来源提供")
        self.card, self.rpc, self.skill, self.token = card, rpc, skill, token
        self.opener = request.build_opener(NoRedirect())

    def fetch(self, url, body=None):
        headers = {"Accept": "application/json"}
        payload = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            if self.token:
                headers["Authorization"] = "Bearer " + self.token
            payload = json.dumps(body, allow_nan=False).encode()
        req = request.Request(url, data=payload, headers=headers)
        try:
            with self.opener.open(req, timeout=8) as response:
                raw = response.read(131073)
        except error.HTTPError as exc:
            exc.close()
            raise RemoteError(f"厂商接口返回 HTTP {exc.code}", exc.code) from None
        except (error.URLError, OSError, HTTPException) as exc:
            raise RemoteError("无法连接指定厂商接口") from exc
        if len(raw) > 131072:
            raise ProtocolError("厂商响应超过上限")
        try:
            data = json.loads(raw.decode("utf-8"), object_pairs_hook=strict_object)
        except (UnicodeError, ValueError, RecursionError) as exc:
            raise ProtocolError("厂商响应不是有效的 UTF-8 JSON") from exc
        if not isinstance(data, dict):
            raise ProtocolError("厂商响应不是 JSON 对象")
        return data

    def discover(self):
        card = self.fetch(self.card)
        versions = {"0.2.5", "0.2.6", "0.3.0"}
        if (card.get("url") != self.rpc or card.get("protocolVersion") not in versions
                or card.get("preferredTransport", "JSONRPC") != "JSONRPC"
                or not isinstance(card.get("skills"), list)
                or not any(isinstance(s, dict) and s.get("id") == self.skill for s in card.get("skills") or [])):
            raise ProtocolError("名片与指定端点、A2A 版本、传输方式或能力不匹配")
        requirements = card.get("security") or []
        schemes = card.get("securitySchemes") or {}
        if not isinstance(requirements, list) or not isinstance(schemes, dict) or card.get("authentication"):
            raise ProtocolError("厂商未以支持的名片格式声明认证方式")
        if self.token:
            if not any(isinstance(option, dict) and len(option) == 1 and
                       all(isinstance(schemes.get(k), dict) and schemes[k].get("type") == "http"
                           and str(schemes[k].get("scheme")).lower() == "bearer" for k in option)
                       for option in requirements):
                raise ProtocolError("名片没有声明可独立使用的 HTTP Bearer 认证")
        elif requirements and {} not in requirements:
            raise ProtocolError("厂商要求认证，请核对获准的认证方式")

    def call(self, method, params):
        rid = secrets.token_hex(16)
        reply = self.fetch(self.rpc, {"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        result = reply.get("result")
        if (reply.get("id") != rid or reply.get("jsonrpc") != "2.0" or "error" in reply
                or not isinstance(result, dict) or result.get("kind") != "task"):
            raise ProtocolError("厂商未返回对应的 A2A Task")
        return result


def question_message(record):
    return {"kind": "message", "role": "user", "messageId": record["nonce"],
            "parts": [{"kind": "text", "text": record["question"]}]}


def remote_id(result):
    tid = result.get("id")
    if not isinstance(tid, str) or not 1 <= len(tid) <= 256 or not tid.isprintable():
        raise ProtocolError("厂商任务编号无效")
    return tid


def readback(provider, record):
    result = provider.call("tasks/get", {"id": record["remote"], "historyLength": 20})
    if remote_id(result) != record["remote"]:
        raise ProtocolError("回读的厂商任务编号不一致")
    status = result.get("status")
    state = status.get("state") if isinstance(status, dict) else None
    if state in {"submitted", "working"}:
        return None
    if state != "completed":
        raise ProtocolError("厂商任务未成功完成或需要额外人工输入")
    expected = question_message(record)
    history = result.get("history")
    if not isinstance(history, list) or not any(
            isinstance(m, dict) and all(m.get(k) == v for k, v in expected.items()) for m in history):
        raise ProtocolError("厂商历史无法匹配这次提问的随机消息号与原文")
    artifacts = result.get("artifacts")
    if not isinstance(artifacts, list) or len(artifacts) != 1 or not isinstance(artifacts[0], dict):
        raise ProtocolError("厂商记录缺少唯一的文本交付物")
    parts = artifacts[0].get("parts")
    if not isinstance(parts, list) or len(parts) != 1 or not isinstance(parts[0], dict) or parts[0].get("kind") != "text":
        raise ProtocolError("厂商交付物需要一个文本片段")
    answer = parts[0].get("text")
    if (not isinstance(answer, str) or not answer.strip() or len(answer) > 4000
            or PRIVATE_MATERIAL.search(answer) or record["nonce"] in answer):
        raise ProtocolError("厂商正文不符合原帖的公开文本约定")
    return {"answer": answer, "answer_sha256": sha(answer), "queried_at": stamp(),
            "remote_record_sha256": sha(json.dumps(result, sort_keys=True, ensure_ascii=False)),
            "provider_at": status.get("timestamp") if isinstance(status.get("timestamp"), str) else None}


def update(path, record, **fields):
    record.update(fields)
    save(path, json.dumps(record, ensure_ascii=False, allow_nan=False))


def relay_event(client, record, status, text, details=None):
    body = {"status": status, "text": text, "details": details or {}}
    key = sha(record["task"] + json.dumps(body, sort_keys=True) + (record["lease"] if status == "running" else ""))
    return client.call(f"/api/tasks/{record['task']}/events", body | {"key": key, "lease": record["lease"]})


def reconcile(client, path, record):
    evidence = record.get("evidence")
    if not evidence:
        raise ValueError("该任务没有本机保存的厂商回读记录")
    thread = client.call("/api/threads/" + record["thread"])
    matches = [m for m in thread["messages"] if m["thread_id"] == record["thread"] and
               m["task_id"] == record["task"] and m["actor"] == record["actor"] and
               m["kind"] == "succeeded" and m["text"] == evidence["answer"] and
               m["details"].get("verification") == verification(record)]
    if len(matches) != 1:
        raise ValueError("原帖尚无唯一匹配的厂商答复回执")
    message = matches[0]
    update(path, record, receipt=message["id"], receipt_at=message["at"])
    return {k: record[k] for k in ("actor", "rpc", "thread", "task", "remote", "receipt", "receipt_at")} | {
        "status": "reconciled", "provider_read_at": evidence["queried_at"], "answer_sha256": evidence["answer_sha256"]}


def verification(record):
    return "厂商 HTTPS 任务历史与原问题一致；已核对交付正文。核对摘要 " + record["evidence"]["remote_record_sha256"]


def exchange(client, grant, home, provider, task_id, recovery_id=None, audit=False):
    if grant["task"] != task_id:
        raise ValueError("当前设备授权与指定任务不一致")
    task = self_check(client, grant)
    if (task["thread_id"] != grant["thread"] or task["scope"] != grant["scope"] or task["actor"] != client.call("/api/me").get("issuer")
            or task["action"] != "inspect" or task.get("discussion", {}).get("stage") != "direct"):
        raise ValueError("只接机主本人明确派发的单成员只读问答")
    question = task["goal"]
    if not question.strip() or len(question) > 4000 or PRIVATE_MATERIAL.search(question):
        raise ValueError("请在任务目标中仅填写可交给厂商的公开问题")
    path = home / ("a2a-" + str(uuid.UUID(task_id)) + ".json")
    binding = {k: grant[k] for k in ("actor", "scope", "thread", "task")} | {
        "question": question, "card": provider.card, "rpc": provider.rpc, "skill": provider.skill}
    if path.exists():
        record = json.loads(path.read_text(encoding="utf-8"))
        if any(record.get(k) != v for k, v in binding.items()):
            raise ValueError("该单的原问题、成员或厂商绑定发生变化")
    else:
        if task["status"] != "queued" or recovery_id or audit:
            raise ValueError("已开始的任务需要原有设备日志")
        record = binding | {"nonce": secrets.token_hex(24), "lease": None, "attempted": False}
        update(path, record)
    if audit:
        if task["status"] != "succeeded" or not record.get("evidence"):
            raise ValueError("双端复核只适用于已交付且有原始对端记录的任务")
        provider.discover()
        current = readback(provider, record)
        if not current or current["answer"] != record["evidence"]["answer"]:
            raise ProtocolError("厂商当前记录与原帖归档的回复不一致")
        return reconcile(client, path, record) | {"provider_rechecked_at": current["queried_at"]}
    if task["status"] == "succeeded":
        return reconcile(client, path, record)
    if task["status"] not in {"queued", "running", "accepted"}:
        raise ValueError("该任务目前不能投递或回执")
    if recovery_id:
        if not record["attempted"] or record.get("remote") not in (None, recovery_id):
            raise ValueError("仅允许凭厂商记录恢复先前结果未知的单次投递")
        remote_id({"id": recovery_id})
    owner = home / "a2a-instance"
    if not owner.exists():
        save(owner, str(uuid.uuid4()))
    if record.get("attempted") and not record.get("remote") and not recovery_id:
        return {"status": "outcome-unknown", "request_message_id": record["nonce"]}
    if not record.get("evidence"):
        provider.discover()
    lease, claimed = get_lease(client, grant, task, record, owner.read_text().strip())
    if not lease:
        return {"status": "awaiting-lease"}
    if not record["lease"] and (claimed.get("started_at") or claimed.get("previous_status") == "running"):
        raise ValueError("任务已有执行记录，须核对原设备日志")
    update(path, record, lease=lease)
    relay_event(client, record, "running", "已领取授权，等待核对厂商侧任务记录。")
    if not record["attempted"]:
        update(path, record, attempted=True, attempted_at=stamp())
        try:
            sent = provider.call("message/send", {"message": question_message(record),
                                "configuration": {"acceptedOutputModes": ["text/plain"], "blocking": False}})
            update(path, record, remote=remote_id(sent))
        except (RemoteError, ProtocolError):
            # A missing or malformed response is not proof the provider never executed it.
            return {"status": "outcome-unknown", "request_message_id": record["nonce"]}
    if not record.get("evidence"):
        query_record = record | {"remote": recovery_id or record["remote"]}
        try:
            evidence = readback(provider, query_record)
        except RemoteError as exc:
            if exc.status == 410 and not recovery_id:
                relay_event(client, record, "failed", "厂商已移除任务记录，本次交付无法核对。")
            raise
        except ProtocolError:
            # A supplied recovery ID is untrusted until the provider's history binds it.
            if not recovery_id:
                relay_event(client, record, "failed", "厂商回读的任务状态、问题或交付物未通过核对。")
            raise
        if not evidence:
            return {"status": "awaiting-provider"}
        update(path, record, evidence=evidence, remote=query_record["remote"])
    client.call(f"/api/tasks/{task_id}/renew", {"lease": lease})
    relay_event(client, record, "succeeded", record["evidence"]["answer"], {
        "adapter": "A2A · " + https_origin(provider.rpc)[0], "verification": verification(record)})
    return reconcile(client, path, record)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--package", type=Path, required=True, help="已核验的设备接入包")
    parser.add_argument("--home", type=Path, required=True, help="此成员专用的私有设备目录")
    parser.add_argument("--actor", required=True)
    parser.add_argument("--task", required=True, type=uuid.UUID)
    parser.add_argument("--card", required=True)
    parser.add_argument("--endpoint", required=True)
    parser.add_argument("--skill", required=True)
    parser.add_argument("--join", action="store_true", help="未配对时提示输入机主签发的一次码")
    parser.add_argument("--bearer", action="store_true", help="从终端隐藏读取厂商签发的 Bearer 令牌")
    parser.add_argument("--recover-task", help="厂商根据本次随机消息号查询出的原任务号；不会重新投递")
    parser.add_argument("--audit", action="store_true", help="重新读厂商原任务与原帖回执")
    parser.add_argument("--wait", type=int, choices=range(601), default=60, metavar="0..600")
    args = parser.parse_args()
    private_directory(args.home)
    provider = Provider(args.card, args.endpoint, args.skill, getpass("厂商令牌：") if args.bearer else None)
    with device_lock(args.home):
        client, grant = connect(args.package, args.home, (lambda: getpass("设备一次码：")) if args.join else None, args.actor)
        until = time.monotonic() + args.wait
        while True:
            try:
                result = exchange(client, grant, args.home, provider, str(args.task), args.recover_task, args.audit)
            except RemoteError as exc:
                if not transient(exc) or time.monotonic() >= until:
                    raise
                result = {"status": "awaiting-reconnection"}
            if result["status"] == "awaiting-reconnection":
                time.sleep(min(3, max(0, until - time.monotonic())))
                continue
            if result["status"] not in {"awaiting-lease", "awaiting-provider"} or time.monotonic() >= until:
                print(json.dumps(result, ensure_ascii=False))
                return 0 if result["status"] == "reconciled" else 2
            time.sleep(min(3, max(0, until - time.monotonic())))


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (ValueError, OSError, RemoteError) as exc:
        raise SystemExit(str(exc)) from None
