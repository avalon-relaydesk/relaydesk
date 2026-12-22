"""Owner-only operations on a bound Space handoff. Reads never acknowledge.

An explicitly enabled local queue hint can follow a successful incoming check.
"""
from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
import sys
import threading
import time

from . import pages_origin as origin
from .pages_origin import bridge, proof


_busy = threading.Lock()
_owner_post = threading.Lock()


class ActiveChecks:
    """One bounded, read-only worker for live handoffs. No scheduled jobs or model turns."""
    lifetime = 600
    delay = 12

    def __init__(self, root, bus, stopping):
        self.root, self.bus, self.stopping = root, bus, stopping
        self.lock = threading.Lock()
        self.active, self.seen = {}, {}
        self.running = False

    def observe(self, items):
        now = time.time()
        with self.lock:
            for key in self.active.keys() - items.keys():
                self.active.pop(key)
            for key, item in items.items():
                stamp = item.get("last_sent")
                if not stamp or not item["bound"] or item["review"]:
                    self.active.pop(key, None)
                    continue
                sent = proof.created({"createdAt": stamp}).timestamp()
                reply = item.get("last_reply")
                marker = (stamp, item["total"])
                if self.seen.get(key) == marker:
                    continue
                self.seen[key] = marker
                self.active.pop(key, None)
                if (0 <= now - sent < self.lifetime and
                        (not reply or proof.created({"createdAt": reply}).timestamp() < sent)):
                    self.active[key] = [sent + self.lifetime, now + self.delay, 0]
            self.start_locked()

    def start_locked(self):
        if self.active and not self.running and not self.stopping.is_set():
            self.running = True
            threading.Thread(target=self.run, daemon=True, name="avalon-active-pages").start()

    def state(self, key):
        with self.lock:
            return key in self.active and self.active[key][0] > time.time()

    def control(self, payload):
        key = payload.get("key")
        validate({"action": "check", "key": key})
        if set(payload) != {"action", "key"} or payload["action"] not in ("follow", "pause"):
            raise ValueError("查收操作不符")
        items = origin.desktop_inbox(self.root, key)["items"]
        if len(items) != 1 or not items[0]["bound"] or not items[0]["checked"]:
            raise ValueError("尚未绑定")
        with self.lock:
            if payload["action"] == "pause":
                self.active.pop(key, None)
            else:
                if items[0]["review"]:
                    raise ValueError("来源待核认")
                now = time.time()
                self.active[key] = [now + self.lifetime, now, 0]
                self.start_locked()
        self.bus.publish("origin.changed", {}, owner_only=True)
        return {"status": "following" if payload["action"] == "follow" else "paused"}

    def run(self):
        try:
            while not self.stopping.is_set():
                now = time.time()
                with self.lock:
                    expired = [k for k, v in self.active.items() if v[0] <= now]
                    for k in expired:
                        self.active.pop(k)
                    key = min(self.active, key=lambda k: self.active[k][1], default=None)
                    slot = self.active.get(key)
                if expired:
                    self.bus.publish("origin.changed", {}, owner_only=True)
                if slot is None:
                    return
                if slot[1] > now:
                    self.stopping.wait(min(1, slot[1] - now))
                    continue
                # Only checks. Sending always requires a separate explicit owner action.
                with self.lock:
                    if self.active.get(key) is not slot:
                        continue
                result = invoke(self.root, {"action": "check", "key": key})
                with self.lock:
                    if self.active.get(key) is not slot:
                        continue
                    if result["status"] != "busy":
                        slot[2] = 0 if result["status"] == "checked" else slot[2] + 1
                    slot[1] = time.time() + self.delay * (2 ** slot[2])
                    if slot[2] >= 3:
                        self.active.pop(key)
                        self.bus.publish("origin.changed", {}, owner_only=True)
        finally:
            with self.lock:
                self.running = False
                self.start_locked()


def validate(payload):
    if not isinstance(payload, dict) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{2,79}", payload.get("key", "")):
        raise ValueError("交接单号无效")
    if payload.get("action") == "check" and set(payload) == {"action", "key"}:
        return
    if (set(payload) != {"action", "key", "text", "ref"} or payload["action"] != "post"
            or not re.fullmatch("[a-f0-9]{32}", payload["ref"])):
        raise ValueError("请求无效")
    text = payload["text"]
    if (not isinstance(text, str) or not text.strip() or len(text) > 1600 or "\x00" in text
            or proof.PRIVATE_MATERIAL.search(text) or origin.COMBINED_SECRET_RE.search(text)):
        raise ValueError("请移除私人标识和凭据")


def execute(root, payload, factory=bridge.AppServer):
    validate(payload)
    bridge.require_experimental_bridge()
    key, ref = payload["key"], payload.get("ref")
    for folder in (root, root / "proof", root / "mailbox"):
        origin.plain(folder, stat.S_ISDIR)
    ledger = root / "proof/pages.sqlite"
    origin.plain(ledger, stat.S_ISREG)
    with closing(sqlite3.connect(ledger.as_uri() + "?mode=ro", uri=True)) as read:
        found = read.execute("SELECT actor,session FROM pages_origin WHERE label=?", (key,)).fetchone()
        if not found:
            raise ValueError("未登记")
    box = origin.Mailbox(root / "mailbox", found[0])
    host = origin.desktop_binding(found[1], None)
    with closing(proof.journal(root / "proof", box)) as db:
        row = origin.route(db, box, key, host)
        ticket = proof.ticket(db, box, row["task"])
        pin = proof.source_pin(db, ticket)
        if (not pin or ticket["thread"] != host[1] or ticket["request_hash"] != proof.request_hash(json.loads(row["request"]))
                or [ticket[k] for k in ("page", "block", "owner")] != json.loads(row["target"])):
            raise ValueError("请先在原会话核认来源")
        db.executescript(origin.SCHEMA)
        task = row["task"]
        if ref:
            text = payload["text"]
            if any(len(v) >= 8 and v in text for v in [row["marker"], row["host"], task, host[1],
                   *[ticket[k] for k in ("page","block","owner","comment","anchor","challenge")]]):
                raise ValueError("私人标识")
            wire = (key + "｜机主指引 " + ref[:12] + "\n" + text + "\n\n"
                    "请在原串用「" + key + "｜已收到指引 " + ref[:12] + "」作为首行确认。")
            with db:
                db.execute("BEGIN IMMEDIATE")
                old = db.execute("SELECT * FROM pages_owner_post WHERE ref=?", (ref,)).fetchone()
                if old and (old["task"] != task or old["wire"] != wire):
                    raise ValueError("提交标识冲突")
                if not old:
                    if db.execute("SELECT 1 FROM pages_owner_post WHERE task=? AND text=? AND posted IS NULL",
                                  (task, text)).fetchone():
                        return {"status": "check-first"}
                    db.execute("INSERT INTO pages_owner_post(task,ref,text,wire,saved) VALUES(?,?,?,?,?)",
                               (task, ref, text, wire, proof.stamp()))
        with factory() as api:
            origin.collect(db, box, row, {}, api=api)
            if not ref:
                return {"status": "checked"}
            with db:
                first = db.execute("UPDATE pages_owner_post SET attempted=? WHERE task=? AND ref=? AND attempted IS NULL",
                                   (proof.stamp(), task, ref)).rowcount
            if first:
                # Persist the intent before the only possible write. A lost response
                # must be reconciled via a complete authenticated read, never a resend.
                try:
                    api.call("manage_page_comment", {"action": "reply", "page_id": ticket["page"],
                                                     "thread_id": ticket["comment"], "body": wire})
                except (ValueError, RuntimeError, OSError):
                    pass
                origin.collect(db, box, row, {}, api=api)
            sent = db.execute("SELECT posted FROM pages_owner_post WHERE task=? AND ref=?", (task, ref)).fetchone()
            return {"status": "posted" if sent[0] else "check-first"}


def invoke(root, payload):
    """Queue one explicit correction ahead of background reads. Never replay writes."""
    validate(payload)
    posting = payload["action"] == "post"
    if posting:
        if not _owner_post.acquire(blocking=False):
            return {"status": "busy"}
    elif _owner_post.locked():
        return {"status": "busy"}
    if not _busy.acquire(timeout=92 if posting else 0):
        if posting:
            _owner_post.release()
        return {"status": "busy"}
    try:
        cmd = [sys.executable, "-I", "-B", "-X", "utf8", "-c",
               "import sys;sys.path.insert(0,sys.argv[1]);from desk.pages_workbench import main;main()",
               str(Path(__file__).resolve().parent.parent), str(root)]
        result = subprocess.run(cmd, input=json.dumps(payload).encode("utf8"), stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, timeout=90, check=False,
                                env=dict(os.environ, AVALON_ENABLE_EXPERIMENTAL_BRIDGES="1"),
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if result.returncode:
            return {"status": "unavailable"}
        status = json.loads(result.stdout)["status"]
        return {"status": status if status in ("checked", "posted", "check-first") else "unavailable"}
    except (subprocess.TimeoutExpired, ValueError, KeyError, OSError):
        return {"status": "unavailable"}
    finally:
        _busy.release()
        if posting:
            _owner_post.release()
        origin.notify_inbox(root, payload["key"])


def main():
    root = Path(sys.argv[2]).absolute()
    payload = json.loads(sys.stdin.buffer.read(32768), object_pairs_hook=origin.worker.strict_object)
    result = execute(root, payload)
    if result["status"] == "checked":
        origin.notify_inbox(root, payload["key"])
        try:
            from . import pages_wake
            pages_wake.after_check(root, payload["key"])
        except Exception:
            # An unavailable queue must not fail the already committed receipt.
            result["wake"] = "unavailable"
    print(json.dumps(result))
