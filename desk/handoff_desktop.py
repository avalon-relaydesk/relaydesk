"""Request the locally bound Codex chat once for a received handoff."""
import json
import os
import subprocess
import sys
import time

from .cloud_actor import canonical_id
from .handoff_route import post_bindings


def graphical_launcher():
    if sys.platform == "darwin":
        return ["open"]
    if os.environ.get("WAYLAND_DISPLAY") or os.environ.get("DISPLAY"):
        return ["gio", "open"]
    # A lingering user service may start before desktop login. A transient
    # process gets the current user manager environment after graphical login.
    active = subprocess.run(["systemctl", "--user", "is-active", "--quiet", "graphical-session.target"],
                            timeout=4, check=False, capture_output=True)
    if active.returncode == 0:
        return ["systemd-run", "--user", "--quiet", "--wait", "--collect", "--", "gio", "open"]
    return None


def open_pending(db, args):
    identity = (args.actor, args.sender, args.post)
    db.execute("""CREATE TABLE IF NOT EXISTS desktop_open(
        actor TEXT,sender TEXT,post TEXT,message TEXT,state TEXT NOT NULL,attempt REAL NOT NULL,
        PRIMARY KEY(actor,sender,post,message))""")
    now = time.time()
    sql = """SELECT d.message,d.local_route FROM deliveries d
        LEFT JOIN desktop_open o USING(actor,sender,post,message)
        WHERE d.actor=? AND d.sender=? AND d.post=? AND d.ack_message IS NOT NULL AND d.claimed_at IS NULL
          AND (o.state IS NULL OR (o.state='retry' AND o.attempt<=?))
        ORDER BY d.accepted_at,d.message"""
    with db:
        db.execute("BEGIN IMMEDIATE")
        rows = db.execute(sql, (*identity, now - 60)).fetchall()
        if not rows:
            return
        bound, fingerprint = post_bindings(args.post, args.state, None, None)
        messages = []
        chosen = None
        for message, raw in rows:
            route = json.loads(raw)
            if route.get("status") != "selected" or route.get("post") != args.post:
                continue
            session = canonical_id(route["session"])
            if fingerprint(session) in bound and (chosen is None or chosen == session):
                chosen = session
                messages.append((*identity, message))
        if not messages:
            return
        try:
            launcher = graphical_launcher()
        except (OSError, subprocess.SubprocessError):
            return
        if launcher is None:
            return
        # Record the intent before asking the OS. An interruption after dispatch
        # must not steal focus again. A known launch failure can be retried.
        db.executemany("INSERT OR REPLACE INTO desktop_open VALUES(?,?,?,?,'requested',?)",
                       [(*key, now) for key in messages])
    try:
        result = subprocess.run([*launcher, "codex://threads/" + chosen], capture_output=True, timeout=12)
        retry = result.returncode != 0
    except subprocess.TimeoutExpired:
        return  # The desktop may already have accepted the request.
    except OSError:
        retry = True
    if retry:
        with db:
            db.executemany("""UPDATE desktop_open SET state='retry'
                WHERE actor=? AND sender=? AND post=? AND message=? AND attempt=?""",
                           [(*key, now) for key in messages])


WAKE_TABLE = """CREATE TABLE IF NOT EXISTS native_wakes(
    actor TEXT,sender TEXT,post TEXT,message TEXT,state TEXT NOT NULL,attempts INTEGER NOT NULL,
    due REAL NOT NULL, PRIMARY KEY(actor,sender,post,message))"""


def wake_pending(db, args):
    """Only a confirmed, locally bound, still unclaimed handoff may start a turn."""
    from . import native_wake
    identity = (args.actor, args.sender, args.post)
    db.execute(WAKE_TABLE)
    due = """SELECT d.message,d.local_route,COALESCE(w.attempts,0) FROM deliveries d
        LEFT JOIN native_wakes w USING(actor,sender,post,message)
        WHERE d.actor=? AND d.sender=? AND d.post=? AND d.claimed_at IS NULL AND d.ack_message IS NOT NULL
          AND (w.state IS NULL OR (w.state IN ('unavailable','busy') AND w.due<=?))
        ORDER BY d.accepted_at,d.message"""
    candidates = db.execute(due, (*identity, time.time())).fetchall()
    if not candidates:
        return
    for message, raw, previous_attempts in candidates:
        route = json.loads(raw)
        if route.get("status") != "selected" or route.get("post") != args.post:
            continue
        session = canonical_id(route["session"])
        with db:
            db.execute("BEGIN IMMEDIATE")
            bound, fingerprint = post_bindings(args.post, args.state, None, None)
            if fingerprint(session) not in bound:
                continue
            # Recheck inside the lock: another watcher or a manual claim may have won.
            if not db.execute(f"SELECT 1 FROM ({due}) WHERE message=?", (*identity, time.time(), message)).fetchone():
                continue
            key = (*identity, message)
            attempts = previous_attempts + 1
            db.execute("INSERT OR REPLACE INTO native_wakes VALUES(?,?,?,?,'dispatching',?,0)", (*key, attempts))
        # No retry after a crash here: the native host may already have started the turn.
        status = native_wake.dispatch(route["project_dir"], session, message, kind="handoff",
                                      post=args.post, actor=args.actor, sender=args.sender)
        with db:
            delay = min(300, 10 * (2 ** min(attempts - 1, 5)))
            db.execute("""UPDATE native_wakes SET state=?,due=?
                WHERE actor=? AND sender=? AND post=? AND message=? AND state='dispatching'""",
                       (status, time.time() + delay, *key))
