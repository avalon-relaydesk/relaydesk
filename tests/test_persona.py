"""Authority cards, withdrawal fences and late reports, with real temporary stores."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from pathlib import Path
import secrets
import tempfile
import time
import unittest
from unittest.mock import patch

from desk import peer_dialog, persona
from desk.admin import init
from desk.enrollment import AGENT, PROFILE, identities
from desk.pair import PairRelay
from desk.pair_registry import Registry, digest, identity
from desk.store import Fault, Store, timestamp


class PersonaTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = init(Path(temp.name), seed_demo=True)
        self.server = object.__new__(PairRelay)
        self.server.state = self.state
        self.server.identities = identities(self.state)
        self.server.worker_only = False
        self.server.server_address = ("127.0.0.1", 0)
        self.store = Store(self.state / "central.sqlite", self.server.identities)
        self.server.store = self.store
        directory = self.state / "pairing"
        directory.mkdir()
        self.registry = self.server.registry = Registry(directory)
        peer_dialog.prepare(self.store)
        self.thread = self.store.handle("owner", "POST", "/api/threads",
                                        {"key": "thread", "scope": "demo", "title": "Private test subject"})["id"]

    def grant(self):
        self.server.identities["outside"] = identity("demo")
        task = self.task("outside")
        code = self.registry.issue("outside", "demo", self.thread, task)
        keys = dict(device=secrets.token_urlsafe(), access=secrets.token_urlsafe())
        self.registry.exchange(keys | {"code": code}, True)
        return task, keys

    def task(self, target):
        return self.store.handle("owner", "POST", f"/api/threads/{self.thread}/tasks",
                                 dict(key=secrets.token_urlsafe(), target=target, action="inspect", version="v",
                                      goal="Private test request", hint="Private project", acceptance="Read"))["id"]

    def roster(self):
        return {r["id"]: r for r in persona.handle(self.server, "owner", "GET", "/api/personas", {})["members"]}

    def revoke(self, actor, revision):
        return persona.handle(self.server, "owner", "POST", f"/api/personas/{actor}/revoke",
                              {"revision": revision})

    def denied(self, code, operation, *args):
        with self.assertRaises(Fault) as caught:
            operation(*args)
        self.assertEqual(caught.exception.status, code)

    def device(self, keys, method, path, data=None):
        return self.server.paired_request(method, path, {} if data is None else data,
                                          "Bearer " + keys["access"], "127.0.0.1")

    def invite(self, **options):
        body = {"id": "new-vendor", "thread_id": self.thread, "question": "请核对公开版本",
                "key": "one-owner-click"} | options
        return persona.handle(self.server, "owner", "POST", "/api/personas/invite", body)

    def test_owner_invites_a_new_member_once_for_the_real_question(self):
        self.store.handle("owner", "POST", f"/api/threads/{self.thread}/messages",
                          {"key": "private-history", "text": "private unrelated chat"})
        sibling = self.task("expert")
        with ThreadPoolExecutor(4) as pool:
            replies = list(pool.map(lambda _: self.invite(), range(4)))
        result = replies[0]
        self.assertTrue(all(r == result for r in replies))
        self.assertRegex(result["code"], r"[A-Z2-9]{4}(?:-[A-Z2-9]{4}){3}")
        self.assertLess(result["expires_at"], result["device_expires_at"])
        with self.registry.transaction() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM audit WHERE actor='new-vendor' AND operation='issue'").fetchone()[0], 1)
            # Deployed versions that cannot filter external thread views cannot redeem the new code.
            self.assertIsNone(db.execute("SELECT actor FROM grants WHERE code_hash=?",
                                         (digest(result["code"].replace("-", "")),)).fetchone())
        keys = dict(device=secrets.token_urlsafe(), access=secrets.token_urlsafe())
        g = self.registry.exchange(keys | {"expected_actor": "new-vendor", "code": result["code"]}, True)
        with self.registry.transaction() as db:
            self.assertIsNone(db.execute("SELECT actor FROM grants WHERE device_hash=? OR access_hash=?",
                                         (digest(keys["device"]), digest(keys["access"]))).fetchone())
        keys["access"] = secrets.token_urlsafe()
        self.registry.exchange(keys, False)
        self.assertEqual(g["task"], result["task_id"])
        self.denied(409, self.invite)
        self.denied(409, self.registry.issue, "new-vendor", "demo", self.thread, result["task_id"])
        path = f"/api/threads/{self.thread}"
        thread = self.device(keys, "GET", path)
        self.assertEqual([t["id"] for t in thread["tasks"]], [result["task_id"]])
        self.assertEqual(thread["tasks"][0]["discussion"]["stage"], "direct")
        self.assertEqual(thread["tasks"][0]["goal"], "请核对公开版本")
        self.assertNotIn("private", json.dumps(thread).lower())
        self.assertNotIn("private", json.dumps(self.device(keys, "GET", "/api/threads")).lower())
        self.assertNotIn(sibling, json.dumps(thread))
        self.assertEqual([m["kind"] for m in thread["messages"]], ["dispatch"])
        self.store.handle("owner", "POST", path + "/messages", {
            "key": "internal-comment", "text": "private internal note", "parent_id": thread["messages"][0]["id"]})
        self.assertNotIn("private", json.dumps(self.device(keys, "GET", path)).lower())
        self.denied(403, self.device, keys, "POST", path + "/messages", {
            "key": "outside", "text": "broadcast", "target": "owner"})
        lease = self.device(keys, "POST", "/api/claim")["task"]["lease"]
        events = "/api/tasks/" + result["task_id"] + "/events"
        self.device(keys, "POST", events, {"key": "go", "lease": lease, "text": "已领取", "status": "running"})
        receipt = self.device(keys, "POST", events, {"key": "done", "lease": lease,
                                                   "text": "成员的回答", "status": "succeeded"})
        post = self.store.handle("owner", "GET", path)
        self.assertEqual(post["messages"][-1]["id"], receipt["id"])
        self.assertEqual(post["messages"][-1]["actor"], "new-vendor")
        for secret in (result["code"], result["code"].replace("-", "")):
            self.assertNotIn(secret, json.dumps(post))
            self.assertNotIn(secret, json.dumps(self.roster()))

    def test_invite_rejects_reuse_bad_scope_and_non_owner_before_any_post(self):
        for options in ({"id": "expert"}, {"question": "share /home/user/private"}, {"thread_id": "absent"}):
            with self.assertRaises(Fault):
                self.invite(**options)
        self.denied(403, persona.handle, self.server, "expert", "POST", "/api/personas/invite", {})
        with closing(self.store._connect()) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM persona_invitations").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 0)
        one = self.invite()
        for options in ({"id": "another-vendor"}, {"question": "a different question"}, {"key": "other-key"}):
            with self.assertRaises(Fault) as caught:
                self.invite(**options)
            self.assertEqual(caught.exception.status, 409)
        self.revoke("new-vendor", self.roster()["new-vendor"]["revision"])
        self.denied(409, self.invite)
        with self.assertRaises(Fault):
            self.registry.exchange(dict(device=secrets.token_urlsafe(), access=secrets.token_urlsafe(),
                                        code=one["code"]), True)

    def test_issue_failure_rolls_back_task_and_recovers_same_confirmed_intent(self):
        with patch.object(Registry, "write_grant", side_effect=RuntimeError("interrupted")):
            with self.assertRaises(RuntimeError):
                self.invite()
        with closing(self.store._connect()) as db:
            intent = db.execute("SELECT * FROM persona_invitations").fetchone()
            self.assertEqual(db.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 0)
        with self.registry.transaction() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM grants").fetchone()[0], 0)
        result = self.invite()
        self.assertEqual(result["task_id"], intent["task"])
        self.assertEqual(result, self.invite())

    def test_reconcile_either_database_after_partial_host_recovery(self):
        saved = self.invite()
        task = saved["task_id"]
        # Emulate restoring only the registry file to its pre-publication snapshot.
        with self.registry.transaction() as db:
            db.execute("DELETE FROM audit WHERE actor='new-vendor'")
            db.execute("DELETE FROM grants WHERE actor='new-vendor'")
        self.assertEqual(saved, self.invite())
        # Conversely the durable intent can rebuild just the post side, with the original task ID.
        with closing(self.store._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM messages WHERE task_id=?", (task,))
            db.execute("DELETE FROM discussion_steps WHERE task_id=?", (task,))
            db.execute("DELETE FROM tasks WHERE id=?", (task,))
        self.assertEqual(saved, self.invite())
        with self.registry.transaction() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM audit WHERE actor='new-vendor'").fetchone()[0], 1)
        with patch("desk.persona_invite.time.time", return_value=time.time() + 901):
            self.denied(409, self.invite)

    def test_card_describes_real_grant_and_has_no_private_fields(self):
        task, keys = self.grant()
        outside = self.roster()["outside"]
        self.assertEqual((outside["status"], outside["scopes"]), ("paired", ["demo"]))
        self.assertEqual(outside["audit"][0]["operation"], "设备完成配对")
        self.assertRegex(outside["expires_at"], r"Z$")
        card = self.device(keys, "GET", "/api/pair/card")
        self.assertEqual(card, outside["card"])
        public = json.dumps(card)
        for secret in (*keys.values(), self.thread, task, "demo", "Private", "127.0.0.1", str(self.state)):
            self.assertNotIn(secret, public)
        self.denied(403, persona.handle, self.server, "outside", "GET", "/api/personas", {})
        self.denied(403, self.device, keys, "GET", "/api/personas/expert/card")
        self.assertEqual(self.roster()["guest"]["status"], "unconnected")

    def test_owner_revokes_static_credential_on_every_running_store_and_replay(self):
        task = self.task("expert")
        second = Store(self.store.db_path, identities(self.state))
        lease = second.handle("expert", "POST", f"/api/tasks/{task}/claim")["task"]["lease"]
        path = f"/api/tasks/{task}/events"
        running = dict(key="run", lease=lease, text="working", status="running")
        second.handle("expert", "POST", path, running)
        revision = self.roster()["expert"]["revision"]
        with ThreadPoolExecutor(2) as pool:
            self.assertEqual([r["status"] for r in pool.map(lambda _: self.revoke("expert", revision), (1, 2))],
                             ["revoked", "revoked"])
        self.denied(403, second.handle, "expert", "POST", path, running)
        self.denied(403, second.handle, "expert", "POST", path,
                    dict(key="late", lease=lease, text="late", status="succeeded"))
        self.denied(403, second.check_access, "expert")
        self.denied(403, self.task, "expert")
        self.assertEqual(len(self.roster()["expert"]["audit"]), 1)
        self.assertFalse(self.roster()["expert"]["revocable"])
        self.assertEqual(self.roster()["expert"]["activity"]["completed"], 0)

    def test_declared_business_skills_do_not_expand_or_survive_the_grant(self):
        task, keys = self.grant()
        sample = {"id": "release-check", "name": "版本核对", "description": "根据公开发行说明回答版本问题。"}
        updated = self.device(keys, "POST", "/api/pair/card", {"skills": [sample]})
        self.assertEqual(updated["declaredSkills"], [sample])
        self.assertEqual(self.roster()["outside"]["card"], updated)
        self.denied(400, self.device, keys, "POST", "/api/pair/card",
                    {"skills": [sample | {"description": "地址 192.0.2.2"}]})
        self.denied(403, self.device, keys, "POST", f"/api/threads/{self.thread}/tasks", {})
        self.revoke("outside", self.roster()["outside"]["revision"])
        self.denied(401, self.device, keys, "POST", "/api/pair/card", {"skills": []})
        self.registry.issue("outside", "demo", self.thread, task)
        self.assertEqual(self.roster()["outside"]["declared_skills"], [])

    def test_prechecked_device_late_receipt_and_stale_browser_reissue(self):
        task, keys = self.grant()
        lease = self.device(keys, "POST", "/api/claim")["task"]["lease"]
        path = f"/api/tasks/{task}/events"
        self.device(keys, "POST", path, dict(key="start", lease=lease, text="start", status="running"))
        authority = self.registry.bound(keys["access"])
        revision = self.roster()["outside"]["revision"]
        self.revoke("outside", revision)
        self.denied(401, self.device, keys, "GET", "/api/pair/card")
        self.denied(401, self.registry.exchange, keys, False)
        with self.assertRaises(Fault) as caught:
            self.store.handle("outside", "POST", path, dict(key="late", lease=lease, text="late", status="succeeded"),
                              paired=(self.registry, authority))
        self.assertEqual(caught.exception.status, 401)
        reissued = self.registry.issue("outside", "demo", self.thread, task)
        fresh = dict(device=secrets.token_urlsafe(), access=secrets.token_urlsafe())
        self.registry.exchange(fresh | {"code": reissued}, True)
        self.denied(409, self.revoke, "outside", revision)
        self.denied(403, self.device, fresh, "POST", path,
                    dict(key="late", lease=lease, text="late", status="succeeded"))
        self.assertEqual(self.device(fresh, "GET", "/api/pair/card")["status"], "paired")

    def test_fractional_device_deadline_is_checked_again_inside_receipt_transaction(self):
        task, keys = self.grant()
        lease = self.device(keys, "POST", "/api/claim")["task"]["lease"]
        path = f"/api/tasks/{task}/events"
        self.device(keys, "POST", path, dict(key="start", lease=lease, text="start", status="running"))
        grant = self.registry.bound(keys["access"])
        cutoff = int(time.time()) + 0.2
        with self.registry.transaction() as db:
            db.execute("UPDATE grants SET device_until=? WHERE actor='outside'", (cutoff,))
        with patch("desk.peer_dialog.time.time", return_value=cutoff + 0.05):
            with self.assertRaises(Fault) as caught:
                self.store.handle("outside", "POST", path, dict(key="late", lease=lease, text="late", status="succeeded"),
                                  paired=(self.registry, grant))
            self.assertEqual(caught.exception.status, 401)
        with closing(self.store._connect()) as db:
            self.assertEqual(db.execute("SELECT status FROM tasks WHERE id=?", (task,)).fetchone()[0], "running")

    def test_legacy_lease_migrates_only_under_its_original_grant(self):
        task, keys = self.grant()
        lease = self.device(keys, "POST", "/api/claim")["task"]["lease"]
        path = f"/api/tasks/{task}/renew"
        with closing(self.store._connect()) as db:
            db.execute("DELETE FROM paired_leases")
        self.device(keys, "POST", path, {"lease": lease})
        with closing(self.store._connect()) as db:
            self.assertIsNotNone(db.execute("SELECT admission FROM paired_leases WHERE task=?", (task,)).fetchone())
            db.execute("DELETE FROM paired_leases")
        self.registry.revoke("outside")
        code = self.registry.issue("outside", "demo", self.thread, task)
        fresh = dict(access=secrets.token_urlsafe(), device=secrets.token_urlsafe())
        self.registry.exchange(fresh | {"code": code}, True)
        self.denied(403, self.device, fresh, "POST", path, {"lease": lease})

    def test_legacy_lan_withdrawal_and_expiry_reach_existing_credentials(self):
        folder = self.state / PROFILE
        folder.mkdir()
        grant = dict(task="bound-task", thread=self.thread, expires=timestamp(time.time() + 600),
                     token_hash=secrets.token_hex(32))
        (folder / "grant.json").write_text(json.dumps(grant))
        lan = Store(self.store.db_path, identities(self.state))
        lan.check_access(AGENT)
        before = self.roster()[AGENT]
        self.assertEqual(before["kind"], "lan")
        self.revoke(AGENT, before["revision"])
        self.assertTrue((folder / "revoked").exists())
        self.denied(403, lan.check_access, AGENT)
        self.assertEqual(self.roster()[AGENT]["status"], "revoked")
        # A separate, expired pre-registry profile is also denied without a browser request.
        (folder / "revoked").unlink()
        grant.update(expires=timestamp(time.time() - 1), token_hash=secrets.token_hex(32))
        (folder / "grant.json").write_text(json.dumps(grant))
        old = Store(self.store.db_path, identities(self.state))
        self.denied(403, old.check_access, AGENT)
        self.assertEqual(self.roster()[AGENT]["status"], "expired")


if __name__ == "__main__":
    unittest.main()
