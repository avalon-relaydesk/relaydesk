"""Opt-in, at-most-once local hints for a private desktop handoff.

No watcher, polling, host launch or approval of a new remote identity. A real
connector check supplies the edge. The local queue never carries remote text.
"""
import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import stat
import uuid

from . import native_wake, pages_origin as origin

proof = origin.proof
SCHEMA = """
CREATE TABLE IF NOT EXISTS pages_wake_scope(scope TEXT PRIMARY KEY, since TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS pages_wake_event(
    task TEXT NOT NULL, outgoing INTEGER NOT NULL, scope TEXT NOT NULL,
    event TEXT UNIQUE NOT NULL, kind TEXT NOT NULL, state TEXT NOT NULL, at TEXT NOT NULL,
    PRIMARY KEY(task, outgoing));
"""


def _scope(row, ticket, pin):
    if (not pin or ticket["thread"] != row["session"] or ticket["actor"] != row["actor"]
            or [ticket[k] for k in ("page", "block", "owner")] != json.loads(row["target"])
            or ticket["request_hash"] != proof.request_hash(json.loads(row["request"]))):
        raise ValueError("Unverified binding")
    return proof.digest(json.dumps([row[k] for k in ("host", "session", "journal", "actor", "target")]
                                   + [ticket["mailbox"], pin["conversation"], pin["kind"]]))


def configure(root, actor, key, mode):
    """Only the originating chat may enable its own exact contact and page."""
    origin.bridge.require_experimental_bridge()
    if mode not in {"enable", "disable", "status"}:
        raise ValueError("Unknown action")
    host = origin.desktop()
    box = origin.Mailbox(root / "mailbox", actor)
    with closing(proof.journal(root / "proof", box, readonly=mode == "status")) as db:
        row = origin.route(db, box, key, host)
        if not row:
            raise ValueError("Unknown binding")
        ticket = proof.ticket(db, box, row["task"])
        scope = _scope(row, ticket, proof.source_pin(db, ticket))
        if mode == "status" and not _installed(db):
            return {"enabled": False, "last": None}
        if mode == "enable" and (not row["received"] or origin.current(db, row) is not None):
            raise ValueError("Use a previously acknowledged handoff to opt in")
        if mode != "status":
            db.executescript(SCHEMA)
            with db:
                if mode == "enable":
                    db.execute("INSERT OR IGNORE INTO pages_wake_scope VALUES(?,?)", (scope, proof.stamp()))
                else:
                    db.execute("DELETE FROM pages_wake_scope WHERE scope=?", (scope,))
        event = db.execute("SELECT kind,state,at FROM pages_wake_event WHERE scope=? AND task=? "
                           "ORDER BY outgoing DESC LIMIT 1", (scope, row["task"])).fetchone()
        return {"enabled": bool(_enabled(db, scope)), "last": dict(event) if event else None}


def _installed(db):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='pages_wake_scope'").fetchone()


def _enabled(db, scope):
    return db.execute("SELECT since FROM pages_wake_scope WHERE scope=?", (scope,)).fetchone()


def idle(journal):
    """Only a completed turn counts. Unknown, interrupted and busy all fail closed."""
    with journal.open("rb") as f:
        f.seek(max(0, journal.stat().st_size - 2**20))
        if f.tell():
            f.readline()
        tail = f.read()
    if not tail.endswith(b"\n"):
        return False
    for line in reversed(tail.splitlines()):
        record = json.loads(line)
        if record.get("type") == "turn_context":
            return False
        if record.get("type") != "event_msg":
            continue
        action = record.get("payload", {}).get("type")
        if action in {"task_started", "turn_aborted", "user_message", "task_complete"}:
            return action == "task_complete"
    return False


def _reserve(db, root, key):
    row = db.execute("SELECT * FROM pages_origin WHERE label=?", (key,)).fetchone()
    if not row:
        return
    box = origin.Mailbox(root / "mailbox", row["actor"])
    ticket = proof.ticket(db, box, row["task"])
    scope = _scope(row, ticket, proof.source_pin(db, ticket))
    grant = _enabled(db, scope)
    if not grant or row["registered"] <= grant["since"]:
        return
    pending = db.execute("SELECT pending FROM pages_origin_review WHERE task=?", (row["task"],)).fetchone()
    if pending and pending[0]:
        if pending[0] != 1 or ticket["delivered_at"]:
            return
        kind = "pages-review"
    elif ticket["delivered_at"]:
        current = origin.current(db, row)
        if not current or current["opened"]:
            return
        kind = "pages-inbox"
    else:
        return
    host = origin.desktop_binding(row["session"], None)
    origin.route(db, box, key, host)
    item = origin.desktop_inbox(root, key)["items"][0]
    # Limit a burst of replies to one hint per owner dispatch. A review hint
    # consumes this slot too. Approving a rotated source cannot wake twice.
    outgoing = item["outbound"] + item["owner_sent"]
    if (not item["bound"] or not item["outbound"] or not item["last_sent"]
            or (kind == "pages-inbox" and item["total"] <= item["confirmed"])):
        return
    if kind == "pages-inbox" and proof.created({"createdAt": item["last_reply"]}) <= proof.created(
            {"createdAt": item["last_sent"]}):
        return
    if db.execute("SELECT 1 FROM pages_wake_event WHERE task=? AND outgoing=?",
                  (row["task"], outgoing)).fetchone():
        return
    if not idle(host[2]):
        return
    with host[2].open("rb") as stream:
        project = Path(json.loads(stream.readline(1024 * 1024))["payload"]["cwd"])
    event = str(uuid.uuid4())
    db.execute("INSERT INTO pages_wake_event VALUES(?,?,?,?,?,?,?)",
               (row["task"], outgoing, scope, event, kind, "reserved", proof.stamp()))
    return project, host, event, kind, row["actor"], scope


def after_check(root, key):
    """Run only after the authenticated connector committed its local snapshot."""
    origin.bridge.require_experimental_bridge()
    path = root / "proof/pages.sqlite"
    for folder in (root, path.parent):
        origin.plain(folder, stat.S_ISDIR)
    origin.plain(path, stat.S_ISREG)
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=2)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA trusted_schema=OFF")
        if not _installed(db):
            return
        with db:
            db.execute("BEGIN IMMEDIATE")
            intent = _reserve(db, root, key)
        if not intent:
            return
        project, host, event, kind, actor, scope = intent
        # No write lock across a native call. An interrupted dispatch is never
        # replayed. The original reader still has to prove read and ack.
        result = "suppressed"
        if _enabled(db, scope) and idle(host[2]):
            result = native_wake.dispatch(project, host[1], event, kind=kind, post=key, actor=actor)
        with db:
            db.execute("UPDATE pages_wake_event SET state=? WHERE event=?", (result, event))
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--actor", required=True)
    parser.add_argument("--key", required=True)
    parser.add_argument("mode", choices=("enable", "disable", "status"))
    args = parser.parse_args()
    try:
        print(json.dumps(configure(args.state, args.actor, args.key, args.mode)))
    except (ValueError, OSError, KeyError, TypeError, sqlite3.Error):
        parser.exit(2, "Unable to verify this desktop binding.\n")


if __name__ == "__main__":
    main()
