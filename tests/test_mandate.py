"""Two independent signing roles, a real temporary registry and the actual paired dispatch path."""
from contextlib import closing
from pathlib import Path
import secrets
import tempfile
import unittest
from unittest.mock import patch

from desk import peer_dialog, persona
from desk.admin import init
from desk.binding_proof import private_key, public_details, sign, verify_binding
from desk.enrollment import identities
from desk.owner import owner_id
from desk.pair import PairRelay
from desk.pair_registry import Registry
from desk.store import Fault, Store


class MandateTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.server = object.__new__(PairRelay)
        self.server.state = init(self.root / "relay", seed_demo=True)
        self.server.identities = identities(self.server.state)
        self.owner = owner_id(self.server.identities)
        self.server.worker_only = False
        self.server.server_address = ("relay", 0)
        self.store = self.server.store = Store(self.server.state / "central.sqlite", self.server.identities)
        folder = self.server.state / "pairing"
        folder.mkdir()
        self.server.registry = Registry(folder)
        peer_dialog.prepare(self.store)
        self.thread = self.store.handle(self.owner, "POST", "/api/threads", {
            "key": "thread", "scope": "demo", "title": "private title"})["id"]
        self.subject_key = self.key("subject")
        self.device_key = self.key("device")
        self.owner_key = self.key("owner")
        self.issuer = self.owner_api("subjects", {"kind": "person", "label": "签发方", "is_owner": True,
                                                "public_key": public_details(self.owner_key)["public_key"]})["id"]
        self.subject = self.subject_for(self.subject_key)
        self.device = self.device_for(self.device_key)
        self.invite = self.issue("sample-reader")
        self.keys = self.join(self.invite)

    def key(self, name):
        return private_key(self.root/name/"signing.key", create=True)

    def subject_for(self, key, label="受托方", kind="organization"):
        body = {"kind": kind, "label": label, "is_owner": False, "public_key": public_details(key)["public_key"]}
        return self.owner_api("subjects", body)["id"]

    def device_for(self, key, label="共享设备"):
        return self.owner_api("devices", {"label": label, "public_key": public_details(key)["public_key"]})["id"]

    def issue(self, agent, device=None, subject=None):
        return self.owner_api("mandates", {"key": agent, "issuer_id": self.issuer, "subject_id": subject or self.subject,
            "device_id": device or self.device, "id": agent, "thread_id": self.thread, "question": "请核对公开发行说明"})

    def join(self, invite):
        keys = dict(device=secrets.token_urlsafe(), access=secrets.token_urlsafe())
        self.server.registry.exchange(keys | {"code": invite["code"], "expected_actor": invite["id"]}, True)
        return keys

    def owner_api(self, path, body=None):
        return persona.handle(self.server, self.owner, "GET" if body is None else "POST", "/api/personas/" + path, body or {})

    def call(self, keys, path, body=None):
        return self.server.paired_request("GET" if body is None else "POST", path, body or {},
                                          "Bearer " + keys["access"], "outbound-device")

    def deny(self, status, fn, *args):
        with self.assertRaises(Fault) as error:
            fn(*args)
        self.assertEqual(error.exception.status, status)

    def prepare_proof(self, keys, subject, device):
        challenge = self.call(keys, "/api/pair/binding")["challenge"]
        return sign(challenge, "subject", subject) | sign(challenge, "device", device)

    def test_authorize_sign_work_revoke_recheck_and_evidence(self):
        mandate = self.owner_api("mandates")["mandates"][0]
        self.assertEqual(mandate["status"], "pending-proof")
        self.deny(403, self.call, self.keys, "/api/claim", {})
        self.deny(403, self.call, self.keys, "/api/threads/" + self.thread)
        proof = self.prepare_proof(self.keys, self.subject_key, self.device_key)
        self.deny(403, self.call, self.keys, "/api/pair/binding", proof | {"device_signature": proof["subject_signature"]})
        ack = self.call(self.keys, "/api/pair/binding", proof)
        self.assertEqual(ack["status"], "active")
        task = self.call(self.keys, "/api/claim", {})["task"]
        events = "/api/tasks/" + task["id"] + "/events"
        self.call(self.keys, events, {"status": "running", "key": "run", "text": "已领取", "lease": task["lease"]})
        done = {"status": "succeeded", "key": "done", "text": "已核对发行记录", "lease": task["lease"]}
        receipt = self.call(self.keys, events, done)
        external = self.call(self.keys, "/api/pair/binding/evidence")
        verify_binding(proof, external["subject_key"], external["device_key"], external["challenge"])
        self.assertEqual(external["receipts"], [{"id": receipt["id"], "at": external["receipts"][0]["at"], "answer": done["text"]}])
        path = "mandates/" + mandate["id"]
        withdrawn = self.owner_api(path + "/revoke", {"revision": mandate["revision"]})
        self.assertTrue(withdrawn["revocation"]["credential_invalidated"])
        again = self.owner_api(path + "/evidence")
        self.assertEqual(again["revocation"], withdrawn["revocation"])
        self.assertEqual(again["receipts"][0]["id"], receipt["id"])
        for route, body in [("/api/claim", {}), (events, done), ("/api/pair/binding/evidence", None)]:
            self.deny(401, self.call, self.keys, route, body)
        self.deny(401, self.server.registry.exchange, self.keys, False)

    def test_multi_device_and_shared_device_do_not_transfer_one_subjects_proof(self):
        old_proof = self.prepare_proof(self.keys, self.subject_key, self.device_key)
        self.call(self.keys, "/api/pair/binding", old_proof)
        other_key = self.key("second-device")
        other_device = self.device_for(other_key, "第二设备")
        next_keys = self.join(self.issue("second-reader", device=other_device))
        self.deny(403, self.call, next_keys, "/api/pair/binding", old_proof)
        self.call(next_keys, "/api/pair/binding", self.prepare_proof(next_keys, self.subject_key, other_key))
        housemate_key = self.key("another-subject")
        housemate = self.subject_for(housemate_key, "第二主体", kind="person")
        shared = self.join(self.issue("third-reader", subject=housemate))
        self.deny(403, self.call, shared, "/api/pair/binding", self.prepare_proof(shared, self.subject_key, self.device_key))
        self.call(shared, "/api/pair/binding", self.prepare_proof(shared, housemate_key, self.device_key))
        active = self.owner_api("mandates")["mandates"]
        self.assertEqual(len(active), 3)
        self.assertTrue(all(m["status"] == "active" for m in active))
        self.assertEqual(sum(m["subject_id"] == self.subject for m in active), 2)
        self.assertEqual(sum(m["device_id"] == self.device for m in active), 2)
        self.assertEqual(len(self.owner_api("mandates")["subjects"]), 3)

    def test_revoke_or_expire_between_claim_and_result_stops_commit(self):
        self.call(self.keys, "/api/pair/binding", self.prepare_proof(self.keys, self.subject_key, self.device_key))
        task = self.call(self.keys, "/api/claim", {})["task"]
        p = "/api/tasks/" + task["id"] + "/events"
        self.call(self.keys, p, {"key": "on", "status": "running", "lease": task["lease"], "text": "已开始"})
        original = self.server.registry.bound(self.keys["access"])
        with patch("desk.mandate.time.time", return_value=original["device_until"] + 1):
            self.deny(401, self.call, self.keys, p, {"key": "late", "status": "succeeded", "lease": task["lease"], "text": "迟到"})
        m = self.owner_api("mandates")["mandates"][0]
        self.owner_api("mandates/" + m["id"] + "/revoke", {"revision": m["revision"]})
        with closing(self.store._connect()) as db:
            peer_dialog.attach(db, self.server.registry)
            db.execute("BEGIN IMMEDIATE")
            self.deny(401, peer_dialog.guard_bound, self.store, db, original, "POST", p)
        self.deny(401, self.call, self.keys, p, {"key": "late", "lease": task["lease"],
                                                "status": "succeeded", "text": "收回后首次交付"})
        self.assertEqual(self.owner_api("mandates/" + m["id"] + "/evidence")["receipts"], [])
        self.assertEqual(self.owner_api("mandates/" + m["id"] + "/evidence")["task_status"], "revoked")

    def test_same_owner_can_verify_a_separate_agent_on_a_selected_device(self):
        task = self.issue("another-owned-agent", subject=self.issuer)
        keys = self.join(task)
        proof = self.prepare_proof(keys, self.owner_key, self.device_key)
        self.call(keys, "/api/pair/binding", proof)
        report = self.call(keys, "/api/pair/binding/evidence")
        self.assertEqual(report["issuer_id"], report["subject_id"])
        self.assertEqual(report["device_id"], self.device)

    def test_same_agent_new_explicit_mandate_after_prior_completion_and_withdrawal(self):
        old = self.owner_api("mandates")["mandates"][0]
        proof = self.prepare_proof(self.keys, self.subject_key, self.device_key)
        self.call(self.keys, "/api/pair/binding", proof)
        target = {"issuer_id": self.issuer, "subject_id": self.subject, "device_id": self.device,
                  "id": "sample-reader", "thread_id": self.thread, "question": "请再次核对下一公开版本", "key": "next"}
        self.deny(409, self.owner_api, "mandates", target)
        held = self.call(self.keys, "/api/claim", {})["task"]
        self.call(self.keys, "/api/tasks/"+held["id"]+"/events", {
            "key":"stop", "status":"failed","text":"本题结束","lease":held["lease"]})
        self.deny(409, self.owner_api, "mandates", target)
        old_path = "mandates/"+old["id"]+"/revoke"
        archived = self.owner_api(old_path, {"revision":old["revision"]})
        another = self.device_for(self.key("alternate"), "另台设备")
        self.deny(409, self.owner_api, "mandates", target | {"device_id": another})
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(3) as pool:
            invites = list(pool.map(lambda _: self.owner_api("mandates",target), range(3)))
        self.assertEqual(invites, [invites[0]]*3)
        fresh = invites[0]
        self.assertNotEqual(old["id"], fresh["mandate_id"])
        self.assertNotEqual(held["id"], fresh["task_id"])
        keys = self.join(fresh)
        self.deny(401, self.server.registry.exchange, self.keys, False)
        self.deny(401, self.call, self.keys, "/api/claim", {})
        self.deny(403, self.call, keys, "/api/pair/binding", proof)
        self.call(keys,"/api/pair/binding",self.prepare_proof(keys,self.subject_key,self.device_key))
        self.assertEqual(self.owner_api(old_path, {"revision":old["revision"]}), archived)
        self.assertEqual(self.call(keys, "/api/claim", {})["task"]["id"],fresh["task_id"])
        rows = self.owner_api("mandates")["mandates"]
        self.assertEqual([(r["agent"],r["status"]) for r in rows],[("sample-reader","active"),("sample-reader","revoked")])

    def test_repeat_after_rolling_back_only_the_paired_registry(self):
        self.call(self.keys, "/api/pair/binding", self.prepare_proof(self.keys, self.subject_key, self.device_key))
        held = self.call(self.keys, "/api/claim", {})["task"]
        self.call(self.keys, "/api/tasks/" + held["id"] + "/events",
                  {"key": "done", "status": "failed", "text": "已结束", "lease": held["lease"]})
        old = self.owner_api("mandates")["mandates"][0]
        self.owner_api("mandates/" + old["id"] + "/revoke", {"revision": old["revision"]})
        with self.server.registry.transaction() as db:
            grant = dict(db.execute("SELECT * FROM grants WHERE actor=?", (held["target"],)).fetchone())
        target = {"issuer_id": self.issuer, "subject_id": self.subject, "device_id": self.device,
                  "id": held["target"], "thread_id": self.thread, "question": "核对新的版本", "key": "retryable"}
        saved = self.owner_api("mandates", target)
        with self.server.registry.transaction() as db:
            db.execute("DELETE FROM grants WHERE actor=?", (held["target"],))
            cols = ",".join(grant)
            db.execute(f"INSERT INTO grants({cols}) VALUES({','.join('?' for _ in grant)})", tuple(grant.values()))
        self.assertEqual(saved, self.owner_api("mandates", target))
        self.assertEqual(len(self.owner_api("mandates")["mandates"]), 2)
        self.join(saved)

    def test_preupgrade_admission_schema_keeps_history_and_removes_unique_agent_constraint(self):
        with closing(self.store._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("ALTER TABLE persona_invitations RENAME TO new_invites")
            db.execute("""CREATE TABLE persona_invitations(
                owner TEXT,request_key TEXT,actor TEXT UNIQUE,thread TEXT,question TEXT,task TEXT UNIQUE,
                admission TEXT UNIQUE,issued_at REAL,binding_selection TEXT,PRIMARY KEY(owner,request_key))""")
            fields = "owner,request_key,actor,thread,question,task,admission,issued_at,binding_selection"
            db.execute(f"INSERT INTO persona_invitations({fields}) SELECT {fields} FROM new_invites")
            db.execute("DROP TABLE new_invites")
            db.execute("ALTER TABLE relay_mandates DROP COLUMN signature_version")
            db.commit()
        migrated = Store(self.store.db_path, self.server.identities)
        with closing(migrated._connect()) as db:
            self.assertEqual(db.execute("SELECT signature_version FROM relay_mandates").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT task FROM persona_invitations").fetchone()[0], self.invite["task_id"])
            unique = [tuple(c[2] for c in db.execute(f"PRAGMA index_info({r[1]})")) for r in
                      db.execute("PRAGMA index_list(persona_invitations)") if r[2]]
            self.assertNotIn(("actor",), unique)
        self.assertEqual(self.call(self.keys, "/api/pair/binding")["challenge"]["version"], 1)
        self.call(self.keys, "/api/pair/binding", self.prepare_proof(self.keys, self.subject_key, self.device_key))

    def test_expired_proven_mandate_can_be_repeated_by_same_agent_identity(self):
        self.call(self.keys,"/api/pair/binding",self.prepare_proof(self.keys,self.subject_key,self.device_key))
        held = self.call(self.keys,"/api/claim",{})["task"]
        self.call(self.keys, "/api/tasks/"+held["id"]+"/events",
                  {"key":"stop","status":"failed","text":"结束","lease":held["lease"]})
        import time
        future = time.time() + 8*86400
        with patch("time.time",return_value=future):
            fresh = self.owner_api("mandates", {
                "issuer_id": self.issuer, "subject_id": self.subject, "device_id": self.device,
                "id":"sample-reader","thread_id":self.thread,"question":"新问题","key":"after-expiry"})
            self.assertNotEqual(self.invite["task_id"], fresh["task_id"])
            self.assertEqual(self.owner_api("mandates")["mandates"][-1]["status"], "expired")

    def test_other_legacy_grant_cannot_be_bound_or_change_existing_selection(self):
        self.deny(409, self.owner_api, "invite", {"key": "sample-reader", "id": "sample-reader",
                  "thread_id": self.thread, "question": "请核对公开发行说明"})
        self.deny(403, self.owner_api, "mandates", {"issuer_id": self.subject, "subject_id": self.issuer,
            "device_id": self.device, "id": "other-read", "key": "other-read", "thread_id": self.thread, "question": "核对"})
