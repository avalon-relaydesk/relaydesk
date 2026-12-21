"""Unit & integration tests for SQLite-persisted 30-day sliding Web Sessions (`web_sessions`)."""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest import mock
from urllib import error as urlerror
from urllib import request as urlrequest

from desk import admin, server
from desk.sqlite_compat import supports_wal_shm


def _http_call(
    url: str,
    *,
    method: str = "GET",
    payload: dict | None = None,
    cookie: str | None = None,
    token: str | None = None,
    timeout: float = 10.0,
) -> tuple[int, dict, dict]:
    body = None
    headers = {"Accept": "application/json"}
    if cookie:
        headers["Cookie"] = cookie
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if payload is not None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urlrequest.Request(url, data=body, headers=headers, method=method)
    opener = urlrequest.build_opener(urlrequest.ProxyHandler({}))
    try:
        with closing(opener.open(req, timeout=timeout)) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else {}, dict(resp.headers.items())
    except urlerror.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        hdrs = dict(exc.headers.items())
        exc.close()
        try:
            parsed = json.loads(raw) if raw else {}
        except ValueError:
            parsed = {"raw": raw}
        return exc.code, parsed, hdrs


def _extract_session_cookie(headers: dict) -> tuple[str, str]:
    raw_cookie = headers.get("Set-Cookie") or headers.get("set-cookie") or ""
    first_part = raw_cookie.split(";", 1)[0].strip()
    token_val = first_part.split("=", 1)[1].strip() if "=" in first_part else ""
    return first_part, token_val


def _cleanup_dir(path: Path) -> None:
    for _ in range(10):
        try:
            shutil.rmtree(path)
            return
        except OSError:
            time.sleep(0.08)
    shutil.rmtree(path, ignore_errors=True)


class PersistentWebSessionsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="avalon-web-sess-"))
        self.state = self.tmp / ".relay"
        admin.init(self.state, seed_demo=True)
        self.owner_tok = (self.state / "tokens" / "owner").read_text(encoding="utf-8").strip()
        self._active_relays: list[tuple[server.Relay, threading.Thread]] = []

    def tearDown(self):
        for relay_srv, th in reversed(self._active_relays):
            try:
                relay_srv.shutdown()
            except Exception:
                pass
            try:
                relay_srv.server_close()
            except Exception:
                pass
            th.join(timeout=3.0)
        self._active_relays.clear()
        _cleanup_dir(self.tmp)

    def _start_relay(self) -> tuple[server.Relay, threading.Thread, str]:
        relay_srv = server.Relay(("127.0.0.1", 0), self.state, enable_peer_runtime=False)
        th = threading.Thread(target=relay_srv.serve_forever, daemon=True)
        th.start()
        self._active_relays.append((relay_srv, th))
        return relay_srv, th, f"http://127.0.0.1:{relay_srv.server_port}"

    def _stop_relay(self, relay_srv: server.Relay, th: threading.Thread) -> None:
        relay_srv.shutdown()
        relay_srv.server_close()
        th.join(timeout=3.0)
        self._active_relays = [(r, t) for r, t in self._active_relays if r is not relay_srv]

    def test_inbox_only_for_local_owner_session(self):
        relay, _, url = self._start_relay()
        endpoint = url + "/api/origin-inbox"
        self.assertEqual(_http_call(endpoint)[0], 401)
        self.assertEqual(_http_call(endpoint, token=self.owner_tok)[0], 403)
        backend = (self.state / "tokens" / "backend").read_text(encoding="utf8").strip()
        self.assertEqual(_http_call(endpoint, token=backend)[0], 403)
        status, _, hdrs = _http_call(url + "/api/login", method="POST", payload={"token": self.owner_tok})
        self.assertEqual(status, 200)
        cookie, _ = _extract_session_cookie(hdrs)
        status, body, headers = _http_call(endpoint, cookie=cookie)
        self.assertEqual((status, body), (200, {"items": []}))
        self.assertIn("no-store", headers["Cache-Control"])
        self.assertFalse((self.state / "origin-return-v1").exists())
        self.assertEqual(_http_call(endpoint + "?key=../secret", cookie=cookie)[0], 400)
        self.assertEqual(_http_call(endpoint, cookie=cookie, method="POST", payload={})[0], 405)
        exchange = endpoint + "/exchange"
        self.assertEqual(_http_call(exchange, method="POST", payload={}, token=self.owner_tok)[0], 403)
        self.assertEqual(_http_call(exchange, method="POST", payload={}, cookie=cookie)[0], 403)
        self.assertEqual(_http_call(exchange, cookie=cookie)[0], 405)
        with mock.patch.object(relay, "authority", "outside.example", create=True):
            self.assertNotEqual(_http_call(endpoint, cookie=cookie)[0], 200)

    def test_login_persists_hash_only_survives_restart_sliding_renews_and_logs_out(self):
        relay1, th1, url1 = self._start_relay()

        # 1. Owner logs in -> gets 30-day session cookie and session_ttl.
        st_login, login_body, hdrs = _http_call(
            f"{url1}/api/login",
            method="POST",
            payload={"token": self.owner_tok},
        )
        self.assertEqual(st_login, 200, login_body)
        self.assertEqual(login_body["id"], "owner")
        self.assertEqual(login_body["session_ttl"], 30 * 24 * 60 * 60)
        raw_set_cookie = hdrs.get("Set-Cookie") or hdrs.get("set-cookie") or ""
        self.assertIn("HttpOnly", raw_set_cookie)
        self.assertIn("SameSite=Strict", raw_set_cookie)
        self.assertIn(f"Max-Age={30 * 24 * 60 * 60}", raw_set_cookie)
        cookie_pair, cookie_val = _extract_session_cookie(hdrs)
        self.assertTrue(len(cookie_val) >= 32)

        # 2. SQLite web_sessions stores ONLY sha256(cookie_val) and NEVER plaintext cookie!
        db_path = self.state / "central.sqlite"
        expected_hash = hashlib.sha256(cookie_val.encode("utf-8")).hexdigest()
        expected_journal = "wal" if supports_wal_shm(db_path) else "delete"
        with closing(sqlite3.connect(db_path)) as conn:
            conn.row_factory = sqlite3.Row
            journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            self.assertEqual(str(journal_mode).lower(), expected_journal)
            rows = conn.execute("SELECT * FROM web_sessions").fetchall()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["session_hash"], expected_hash)
            self.assertEqual(rows[0]["actor"], "owner")
            self.assertGreater(rows[0]["expires_at"], time.time() + 29 * 86400)
        for disk_file in (db_path, self.state / "central.sqlite-wal", self.state / "central.sqlite-journal"):
            if disk_file.is_file():
                self.assertNotIn(cookie_val.encode("utf-8"), disk_file.read_bytes())

        # 3. Simulate FULL Relay restart (stop relay1, boot fresh relay2 with empty memory cache).
        self._stop_relay(relay1, th1)
        relay2, th2, url2 = self._start_relay()
        self.assertEqual(relay2.sessions, {})

        # Original cookie MUST remain valid (200 OK) immediately after restart!
        st_me, me_body, me_hdrs = _http_call(f"{url2}/api/me", cookie=cookie_pair)
        self.assertEqual(st_me, 200, me_body)
        self.assertEqual(me_body["id"], "owner")
        self.assertTrue(me_body["is_owner"])
        # No premature Set-Cookie renewal before OWNER_SESSION_RENEW_INTERVAL.
        self.assertNotIn("Set-Cookie", me_hdrs)

        # 4. Sliding renewal: backdate last_seen_at by > 1 hour -> next request renews DB + Set-Cookie!
        old_last_seen = time.time() - (server.OWNER_SESSION_RENEW_INTERVAL + 120)
        old_expires = time.time() + 10 * 86400
        with closing(sqlite3.connect(db_path)) as conn:
            conn.execute(
                "UPDATE web_sessions SET last_seen_at = ?, expires_at = ? WHERE session_hash = ?",
                (old_last_seen, old_expires, expected_hash),
            )
            conn.commit()
        st_renew, _, renew_hdrs = _http_call(f"{url2}/api/me", cookie=cookie_pair)
        self.assertEqual(st_renew, 200)
        renewed_cookie = renew_hdrs.get("Set-Cookie") or renew_hdrs.get("set-cookie") or ""
        self.assertIn(f"relay_session={cookie_val}", renewed_cookie)
        self.assertIn(f"Max-Age={30 * 24 * 60 * 60}", renewed_cookie)
        with closing(sqlite3.connect(db_path)) as conn:
            row = conn.execute(
                "SELECT expires_at, last_seen_at FROM web_sessions WHERE session_hash = ?",
                (expected_hash,),
            ).fetchone()
            self.assertGreater(row[0], old_expires + 15 * 86400)
            self.assertGreater(row[1], old_last_seen + server.OWNER_SESSION_RENEW_INTERVAL)

        # 5. Logout IMMEDIATELY destroys the session in SQLite and memory.
        st_out, out_body, out_hdrs = _http_call(
            f"{url2}/api/logout",
            method="POST",
            payload={},
            cookie=cookie_pair,
        )
        self.assertEqual(st_out, 200, out_body)
        self.assertTrue(out_body["ok"])
        out_cookie = out_hdrs.get("Set-Cookie") or out_hdrs.get("set-cookie") or ""
        self.assertIn("Max-Age=0", out_cookie)

        st_after_out, _, _ = _http_call(f"{url2}/api/me", cookie=cookie_pair)
        self.assertEqual(st_after_out, 401)
        with closing(sqlite3.connect(db_path)) as conn:
            cnt = conn.execute("SELECT COUNT(*) FROM web_sessions WHERE session_hash = ?", (expected_hash,)).fetchone()[0]
            self.assertEqual(cnt, 0)

    def test_expired_session_rejected_and_auto_pruned_and_revoked_user_invalidated(self):
        # Verify AVALON_OWNER_SESSION_DAYS env override works cleanly.
        with mock.patch.dict(os.environ, {"AVALON_OWNER_SESSION_DAYS": "14"}):
            relay1, th1, url1 = self._start_relay()
            st_l, body_l, hdrs_l = _http_call(
                f"{url1}/api/login",
                method="POST",
                payload={"token": self.owner_tok},
            )
            self.assertEqual(st_l, 200)
            self.assertEqual(body_l["session_ttl"], 14 * 86400)
            cookie1, val1 = _extract_session_cookie(hdrs_l)
            hash1 = hashlib.sha256(val1.encode("utf-8")).hexdigest()

            # Create a second session that stays valid across restart.
            st_l2, _, hdrs_l2 = _http_call(
                f"{url1}/api/login",
                method="POST",
                payload={"token": self.owner_tok},
            )
            self.assertEqual(st_l2, 200)
            cookie2, val2 = _extract_session_cookie(hdrs_l2)
            hash2 = hashlib.sha256(val2.encode("utf-8")).hexdigest()

            # Force session 1 to be expired in SQLite.
            db_path = self.state / "central.sqlite"
            with closing(sqlite3.connect(db_path)) as conn:
                conn.execute(
                    "UPDATE web_sessions SET expires_at = ? WHERE session_hash = ?",
                    (time.time() - 10.0, hash1),
                )
                conn.commit()

            # Expired session 1 immediately returns 401 and gets deleted!
            self.assertEqual(_http_call(f"{url1}/api/me", cookie=cookie1)[0], 401)
            with closing(sqlite3.connect(db_path)) as conn:
                self.assertIsNone(
                    conn.execute("SELECT 1 FROM web_sessions WHERE session_hash = ?", (hash1,)).fetchone()
                )

            # Insert another expired row directly, restart Relay -> startup prune cleans expired while preserving valid session 2!
            with closing(sqlite3.connect(db_path)) as conn:
                conn.execute(
                    "INSERT INTO web_sessions(session_hash, actor, token_hash, created_at, expires_at, last_seen_at) "
                    "VALUES ('deadbeef', 'owner', 'abc', 1.0, 2.0, 1.0)"
                )
                conn.commit()

            self._stop_relay(relay1, th1)
            relay2, th2, url2 = self._start_relay()
            with closing(sqlite3.connect(db_path)) as conn:
                self.assertIsNone(
                    conn.execute("SELECT 1 FROM web_sessions WHERE session_hash = 'deadbeef'").fetchone()
                )
                self.assertIsNotNone(
                    conn.execute("SELECT 1 FROM web_sessions WHERE session_hash = ?", (hash2,)).fetchone()
                )
            self.assertEqual(_http_call(f"{url2}/api/me", cookie=cookie2)[0], 200)

            # Collaborator gets 8h SESSION_SECONDS (not 30d), and revocation immediately invalidates persisted cookie!
            collab = admin.add_collaborator(self.state, "alice", name="Alice")
            relay2.reload_identities()
            st_cl, cl_body, cl_hdrs = _http_call(
                f"{url2}/api/login",
                method="POST",
                payload={"token": collab["token"]},
            )
            self.assertEqual(st_cl, 200, cl_body)
            self.assertEqual(cl_body["session_ttl"], server.SESSION_SECONDS)
            alice_cookie, alice_val = _extract_session_cookie(cl_hdrs)
            alice_hash = hashlib.sha256(alice_val.encode("utf-8")).hexdigest()
            self.assertEqual(_http_call(f"{url2}/api/me", cookie=alice_cookie)[0], 200)

            # Revoke collaborator via owner API -> immediately wipes web_sessions row and rejects cookie!
            st_rev, rev_body, _ = _http_call(
                f"{url2}/api/collaborators/alice/revoke",
                method="POST",
                payload={},
                token=self.owner_tok,
            )
            self.assertEqual(st_rev, 200, rev_body)
            self.assertGreaterEqual(rev_body["sessions_invalidated"], 1)
            self.assertEqual(_http_call(f"{url2}/api/me", cookie=alice_cookie)[0], 401)
            with closing(sqlite3.connect(db_path)) as conn:
                self.assertIsNone(
                    conn.execute("SELECT 1 FROM web_sessions WHERE session_hash = ?", (alice_hash,)).fetchone()
                )


if __name__ == "__main__":
    unittest.main()
