"""Comprehensive tests for D3 (verifiable ledger), D4 (hard revocation), D5 (two-stage acceptance),
D6 (Tailscale/ZeroTier CGNAT /32 + /24), and D7 (configurable governance merge policy)."""
from contextlib import closing, redirect_stderr, redirect_stdout
from http.client import HTTPConnection
import io
import json
import os
from pathlib import Path
import secrets
import sqlite3
import stat
import tempfile
import threading
import unittest
from unittest.mock import patch
import uuid

from desk import binding_proof as bp
from desk import local_receipt, peer_dialog, persona
from desk.admin import init
from desk.enrollment import check_network, identities
from desk.owner import owner_id
from desk.pair import PairRelay, assign, network as pair_network
from desk.pair_registry import Registry
from desk.server import Relay, read_governance_policy
from desk.store import Fault, Store


class HardRevocationAndLedgerMandateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.server = object.__new__(PairRelay)
        self.server.state = init(self.root / "relay", seed_demo=True)
        self.server.identities = identities(self.server.state)
        self.server.identities["reader"] = {"role": "user", "scopes": ["demo"]}
        self.owner = owner_id(self.server.identities)
        self.server.worker_only = False
        self.server.server_address = ("127.0.0.1", 0)
        self.store = self.server.store = Store(self.server.state / "central.sqlite", self.server.identities)
        folder = self.server.state / "pairing"
        folder.mkdir()
        self.server.registry = Registry(folder)
        peer_dialog.prepare(self.store)
        self.thread = self.store.handle(
            self.owner, "POST", "/api/threads", {"key": "t", "scope": "demo", "title": "Ledger Test"}
        )["id"]
        self.owner_key = bp.private_key(self.root / "owner" / "k", create=True)
        self.subject_key = bp.private_key(self.root / "subject" / "k", create=True)
        self.device_key = bp.private_key(self.root / "device" / "k", create=True)
        self.issuer = self.owner_api(
            "subjects",
            {"kind": "person", "label": "签发方", "is_owner": True,
             "public_key": bp.public_details(self.owner_key)["public_key"]},
        )["id"]
        self.subject = self.owner_api(
            "subjects",
            {"kind": "organization", "label": "第三方受托", "is_owner": False,
             "public_key": bp.public_details(self.subject_key)["public_key"]},
        )["id"]
        self.device = self.owner_api(
            "devices",
            {"label": "远端设备", "public_key": bp.public_details(self.device_key)["public_key"]},
        )["id"]

    def owner_api(self, path, body=None):
        return persona.handle(
            self.server, self.owner, "GET" if body is None else "POST", "/api/personas/" + path, body or {}
        )

    def issue_and_bind(self, agent, *, acceptor_id=None, subject=None):
        payload = {
            "key": "mandate-" + agent,
            "issuer_id": self.issuer,
            "subject_id": subject or self.subject,
            "device_id": self.device,
            "id": agent,
            "thread_id": self.thread,
            "question": "请只读核对发布摘要",
        }
        if acceptor_id is not None:
            payload["acceptor_id"] = acceptor_id
        inv = self.owner_api("mandates", payload)
        keys = {"device": secrets.token_urlsafe(32), "access": secrets.token_urlsafe(32)}
        self.server.registry.exchange(keys | {"code": inv["code"], "expected_actor": agent}, True)
        challenge = self.call(keys, "/api/pair/binding")["challenge"]
        subj_k = self.owner_key if subject == self.issuer else self.subject_key
        proof = bp.sign(challenge, "subject", subj_k) | bp.sign(challenge, "device", self.device_key)
        self.call(keys, "/api/pair/binding", proof)
        mandate = next(m for m in self.owner_api("mandates")["mandates"] if m["id"] == inv["mandate_id"])
        return inv, keys, mandate

    def call(self, keys, path, body=None):
        return self.server.paired_request(
            "GET" if body is None else "POST", path, body or {}, "Bearer " + keys["access"], "127.0.0.1"
        )

    def deny(self, expected_status, fn, /, *args, **kwargs):
        with self.assertRaises(Fault) as caught:
            fn(*args, **kwargs)
        self.assertEqual(caught.exception.status, expected_status)

    def test_d4_revoke_in_flight_inspect_sets_revoked_and_clears_lease(self):
        inv, keys, mandate = self.issue_and_bind("inflight-read")
        task = self.call(keys, "/api/claim", {})["task"]
        events = f"/api/tasks/{task['id']}/events"
        self.call(keys, events, {"key": "run", "lease": task["lease"], "status": "running", "text": "执行中"})

        revoked = self.owner_api(f"mandates/{mandate['id']}/revoke", {"revision": mandate["revision"]})
        self.assertEqual(revoked["status"], "revoked")
        self.assertEqual(revoked["task_status"], "revoked")

        # Repeat revoke is idempotent and does not insert duplicate relay messages.
        again = self.owner_api(f"mandates/{mandate['id']}/revoke", {"revision": mandate["revision"]})
        self.assertEqual(again, revoked)

        with closing(self.store._connect()) as db:
            row = db.execute("SELECT status,lease,lease_end,recovery_required,finished_at FROM tasks WHERE id=?",
                             (task["id"],)).fetchone()
            self.assertEqual(row["status"], "revoked")
            self.assertIsNone(row["lease"])
            self.assertIsNone(row["lease_end"])
            self.assertEqual(row["recovery_required"], 0)
            self.assertIsNotNone(row["finished_at"])
            relay_msgs = db.execute(
                "SELECT actor,kind,text FROM messages WHERE task_id=? AND actor='relay' AND kind='revoked'",
                (task["id"],),
            ).fetchall()
            self.assertEqual(len(relay_msgs), 1)

        # Open worklist excludes revoked tasks.
        worklist = self.store.handle(self.owner, "GET", "/api/dispatch")
        self.assertNotIn(task["id"], [t["id"] for t in worklist["tasks"]])

        # Late submit / renew / claim still strictly 401.
        for path, body in (
            (events, {"key": "late", "lease": task["lease"], "status": "succeeded", "text": "迟到"}),
            (f"/api/tasks/{task['id']}/renew", {"lease": task["lease"]}),
            ("/api/claim", {}),
        ):
            self.deny(401, self.call, keys, path, body)

    def test_d4_revoke_in_flight_mutating_task_sets_revoked_in_flight(self):
        inv, keys, mandate = self.issue_and_bind("inflight-mutate")
        task = self.call(keys, "/api/claim", {})["task"]
        events = f"/api/tasks/{task['id']}/events"
        self.call(keys, events, {"key": "run", "lease": task["lease"], "status": "running", "text": "开始变更"})
        # Simulate a non-inspect mutating action in flight.
        with closing(self.store._connect()) as db, db:
            db.execute("UPDATE tasks SET action='release' WHERE id=?", (task["id"],))

        revoked = self.owner_api(f"mandates/{mandate['id']}/revoke", {"revision": mandate["revision"]})
        self.assertEqual(revoked["task_status"], "revoked_in_flight")
        with closing(self.store._connect()) as db:
            row = db.execute("SELECT status,lease,lease_end,finished_at FROM tasks WHERE id=?",
                             (task["id"],)).fetchone()
            self.assertEqual(row["status"], "revoked_in_flight")
            self.assertIsNone(row["lease"])
            self.assertIsNone(row["lease_end"])
            self.assertIsNotNone(row["finished_at"])
            msg = db.execute("SELECT kind,text FROM messages WHERE task_id=? ORDER BY rowid DESC LIMIT 1",
                             (task["id"],)).fetchone()
            self.assertEqual(msg["kind"], "revoked_in_flight")
            self.assertIn("revoked_in_flight", msg["text"])

        worklist = self.store.handle(self.owner, "GET", "/api/dispatch")
        self.assertNotIn(task["id"], [t["id"] for t in worklist["tasks"]])
        self.deny(401, self.call, keys, events, {"key": "late", "lease": task["lease"], "status": "succeeded", "text": "迟到"})

    def test_d3_bilateral_mandate_receipt_survives_revoke_and_verifies_offline(self):
        inv, keys, mandate = self.issue_and_bind("bilateral-reader")
        me = self.call(keys, "/api/me")
        self.assertEqual(me["mandate_id"], mandate["id"])
        self.assertTrue(me["relay_signing"]["available"])
        relay_pub = me["relay_public_key"]
        self.assertEqual(len(relay_pub), 64)
        self.assertEqual(me["relay_public_key_fingerprint"], bp.fingerprint(relay_pub))

        # Verify relay signing key file exists with strict 0600 permissions.
        key_file = self.server.state / "relay_signing.key"
        self.assertTrue(key_file.is_file())
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(key_file.stat().st_mode), 0o600)

        task = self.call(keys, "/api/claim", {})["task"]
        events = f"/api/tasks/{task['id']}/events"
        self.call(keys, events, {"key": "run", "lease": task["lease"], "status": "running", "text": "处理中"})

        answer = "已核对公开版本摘要：v2.0"
        req_sha = bp.request_digest(task["goal"], task["hint"], task["context"])
        ans_sha = bp.answer_digest(answer)
        dev_sig = bp.sign_receipt(
            {
                "task_id": task["id"],
                "thread_id": task["thread_id"],
                "mandate_id": mandate["id"],
                "actor": "bilateral-reader",
                "request_sha256": req_sha,
                "answer_sha256": ans_sha,
                "external_anchor": None,
            },
            self.device_key,
            role="device",
        )

        # Tampered signature is strictly rejected with 403 before committing.
        tampered_sig = ("0" if dev_sig[0] != "0" else "1") + dev_sig[1:]
        self.deny(
            403,
            self.call,
            keys,
            events,
            {"key": "bad-sig", "lease": task["lease"], "status": "succeeded", "text": answer,
             "details": {"device_signature": tampered_sig}},
        )

        # Mismatched device_public_key for bound mandate rejected with 403.
        other_key = bp.private_key(self.root / "other" / "k", create=True)
        self.deny(
            403,
            self.call,
            keys,
            events,
            {"key": "wrong-pub", "lease": task["lease"], "status": "succeeded", "text": answer,
             "details": {"device_public_key": bp.public_details(other_key)["public_key"], "device_signature": dev_sig}},
        )

        # Valid bilateral submission (omitting device_public_key -> resolved from bound relay_devices!).
        res = self.call(
            keys,
            events,
            {"key": "done", "lease": task["lease"], "status": "succeeded", "text": answer,
             "details": {"device_signature": dev_sig}},
        )
        self.assertEqual(res["status"], "succeeded")
        vr = res["verifiable_receipt"]
        self.assertEqual(vr["proof_tier"], "bilateral_signed")
        self.assertEqual(vr["mandate_id"], mandate["id"])
        self.assertEqual(vr["ledger_seq"], 1)
        self.assertEqual(vr["device_public_key"], bp.public_details(self.device_key)["public_key"])
        self.assertEqual(vr["relay_public_key"], relay_pub)

        # Paired device can fetch GET /api/tasks/{id}/receipt for its bound task.
        fetched = self.call(keys, f"/api/tasks/{task['id']}/receipt")
        self.assertEqual(fetched["ledger_seq"], vr["ledger_seq"])
        self.assertEqual(fetched["relay_signature"], vr["relay_signature"])

        # Offline verification via binding_proof, local_receipt, and CLI verify-receipt.
        dev_pub = bp.public_details(self.device_key)["public_key"]
        verified = bp.verify_receipt(fetched, relay_public_key=relay_pub, device_public_key=dev_pub)
        self.assertTrue(verified["valid"])
        self.assertTrue(verified["relay_verified"])
        self.assertTrue(verified["device_verified"])
        self.assertEqual(verified["proof_tier"], "bilateral_signed")

        receipt_path = self.root / "receipt.json"
        receipt_path.write_text(json.dumps(fetched, ensure_ascii=False), encoding="utf-8")
        local_checked = local_receipt.verify_verifiable_receipt(
            receipt_path, relay_public_key=relay_pub, device_public_key=dev_pub,
            expected_task=task["id"], expected_text=answer,
        )
        self.assertTrue(local_checked["valid"])

        cli_out = io.StringIO()
        with redirect_stdout(cli_out), redirect_stderr(io.StringIO()):
            bp.main(["verify-receipt", "--receipt", str(receipt_path), "--relay-key", relay_pub, "--device-key", dev_pub])
        self.assertTrue(json.loads(cli_out.getvalue())["device_verified"])

        # Revoking AFTER succeeded leaves task succeeded and verifiable receipt intact!
        revoked = self.owner_api(f"mandates/{mandate['id']}/revoke", {"revision": mandate["revision"]})
        self.assertEqual(revoked["task_status"], "succeeded")
        evidence = self.owner_api(f"mandates/{mandate['id']}/evidence")
        self.assertEqual(evidence["task_status"], "succeeded")
        self.assertEqual(evidence["verifiable_receipt"]["relay_signature"], vr["relay_signature"])
        self.assertEqual(evidence["relay_public_key"], relay_pub)
        self.assertTrue(bp.verify_receipt(evidence["verifiable_receipt"], relay_public_key=relay_pub, device_public_key=dev_pub)["valid"])

        # Late calls after revoke still return 401.
        self.deny(401, self.call, keys, f"/api/tasks/{task['id']}/receipt")

    def test_d5_mandate_explicit_third_party_subject_acceptor_cannot_be_overridden_by_owner(self):
        inv, keys, mandate = self.issue_and_bind("third-party-acc", acceptor_id=self.subject)
        task = self.call(keys, "/api/claim", {})["task"]
        events = f"/api/tasks/{task['id']}/events"
        self.call(keys, events, {"key": "run", "lease": task["lease"], "status": "running", "text": "开始"})
        self.call(keys, events, {"key": "done", "lease": task["lease"], "status": "succeeded", "text": "交付结果"})

        ev = self.owner_api(f"mandates/{mandate['id']}/evidence")
        self.assertEqual(ev["acceptor_id"], self.subject)
        self.assertEqual(ev["acceptance_status"], "pending")

        # Owner cannot override a distinct third-party registered subject even with override=True.
        self.deny(
            403,
            self.store.handle,
            self.owner,
            "POST",
            f"/api/tasks/{task['id']}/accept",
            {"key": "try-override", "decision": "verified", "override": True},
        )


class AcceptanceLedgerAndReceiptTiersTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.people = {
            "owner": {"role": "user", "is_owner": True, "scopes": ["sample"]},
            "reader": {"role": "user", "scopes": ["sample"]},
            "auditor": {"role": "user", "scopes": ["sample"]},
            "backend": {"role": "agent", "scopes": ["sample"], "token_hash": secrets.token_hex(32)},
            "expert": {"role": "agent", "scopes": ["sample"], "can_initiate": True, "token_hash": secrets.token_hex(32)},
            "outsider": {"role": "user", "scopes": ["other"]},
        }
        self.db_path = self.root / "central.sqlite"
        self.store = Store(self.db_path, self.people, lease_seconds=30)
        self.thread = self.post("owner", "/api/threads", title="验收测试帖", scope="sample")["id"]
        self.url = "/api/threads/" + self.thread

    def post(self, actor, path, **fields):
        fields.setdefault("key", uuid.uuid4().hex)
        return self.store.handle(actor, "POST", path, fields)

    def dispatch_and_succeed(self, sender="owner", target="backend", *, acceptor_id=None, text="交付完成", details=None):
        payload = dict(
            goal="核对模块版本", hint="sample", context="ctx", acceptance="返回版本",
            action="inspect", version="v1", target=target,
        )
        if acceptor_id is not None:
            payload["acceptor_id"] = acceptor_id
        created = self.post(sender, self.url + "/tasks", **payload)
        task = self.store.handle(target, "POST", f"/api/tasks/{created['id']}/claim")["task"]
        self.post(target, f"/api/tasks/{task['id']}/events", lease=task["lease"], status="running", text="处理中")
        ev_args = dict(lease=task["lease"], status="succeeded", text=text)
        if details is not None:
            ev_args["details"] = details
        res = self.post(target, f"/api/tasks/{task['id']}/events", **ev_args)
        return task, res

    def deny(self, expected_status, fn, /, *args, **kwargs):
        with self.assertRaises(Fault) as caught:
            fn(*args, **kwargs)
        self.assertEqual(caught.exception.status, expected_status)

    def test_d3_three_proof_tiers_monotonic_seq_and_tamper_detection(self):
        # 1. relay_signed
        t1, r1 = self.dispatch_and_succeed(text="结果一")
        vr1 = r1["verifiable_receipt"]
        self.assertEqual(vr1["proof_tier"], "relay_signed")
        self.assertEqual(vr1["ledger_seq"], 1)
        relay_pub = vr1["relay_public_key"]
        v1 = bp.verify_receipt(vr1, relay_public_key=relay_pub)
        self.assertTrue(v1["relay_verified"])
        self.assertFalse(v1["device_verified"])

        # 2. platform_anchored
        anchor = {"platform": "dots", "external_post": "dot-thread-99", "observed_at": "2026-12-04T12:00:00Z"}
        t2, r2 = self.dispatch_and_succeed(text="结果二", details={"external_anchor": anchor})
        vr2 = r2["verifiable_receipt"]
        self.assertEqual(vr2["proof_tier"], "platform_anchored")
        self.assertEqual(vr2["ledger_seq"], 2)
        self.assertEqual(vr2["external_anchor"], anchor)
        self.assertTrue(bp.verify_receipt(vr2, relay_public_key=relay_pub)["valid"])
        # Tampering with external_anchor invalidates relay signature!
        self.deny(403, bp.verify_receipt, vr2 | {"external_anchor": anchor | {"external_post": "tampered"}}, relay_pub)

        # 3. bilateral_signed (local agent)
        dev_key = bp.private_key(self.root / "backend_dev" / "k", create=True)
        dev_pub = bp.public_details(dev_key)["public_key"]
        created = self.post(
            "owner", self.url + "/tasks", goal="双签任务", hint="h", context="c",
            acceptance="a", action="inspect", version="v1", target="backend",
        )
        t3 = self.store.handle("backend", "POST", f"/api/tasks/{created['id']}/claim")["task"]
        self.post("backend", f"/api/tasks/{t3['id']}/events", lease=t3["lease"], status="running", text="执行")
        ans3 = "双签交付正文"
        sig3 = bp.sign_receipt(
            {
                "task_id": t3["id"], "thread_id": t3["thread_id"], "mandate_id": None, "actor": "backend",
                "request_sha256": bp.request_digest(t3["goal"], t3["hint"], t3["context"]),
                "answer_sha256": bp.answer_digest(ans3), "external_anchor": None,
            },
            dev_key,
            role="device",
        )
        r3 = self.post(
            "backend", f"/api/tasks/{t3['id']}/events", lease=t3["lease"], status="succeeded", text=ans3,
            details={"device_public_key": dev_pub, "device_signature": sig3},
        )
        vr3 = r3["verifiable_receipt"]
        self.assertEqual(vr3["proof_tier"], "bilateral_signed")
        self.assertEqual(vr3["ledger_seq"], 3)
        v3 = bp.verify_receipt(vr3, relay_public_key=relay_pub, device_public_key=dev_pub)
        self.assertTrue(v3["relay_verified"] and v3["device_verified"])

        # Tampering checks on ledger_seq, answer, request_sha256
        self.deny(403, bp.verify_receipt, vr3 | {"ledger_seq": 99}, relay_pub, dev_pub)
        self.deny(403, bp.verify_receipt, vr3 | {"answer": "被篡改正文"}, relay_pub, dev_pub)
        self.deny(403, bp.verify_receipt, vr3 | {"request_sha256": "0" * 64}, relay_pub, dev_pub)

        # GET /api/tasks/{id}/receipt authorization checks
        self.assertEqual(self.store.handle("owner", "GET", f"/api/tasks/{t3['id']}/receipt")["ledger_seq"], 3)
        self.assertEqual(self.store.handle("backend", "GET", f"/api/tasks/{t3['id']}/receipt")["ledger_seq"], 3)
        self.deny(403, self.store.handle, "reader", "GET", f"/api/tasks/{t3['id']}/receipt")
        self.deny(403, self.store.handle, "outsider", "GET", f"/api/tasks/{t3['id']}/receipt")

    def test_d3_graceful_fallback_without_optional_crypto_deps(self):
        with patch("desk.binding_proof.crypto_core_ed25519_is_valid_point", None):
            info = bp.relay_public_key_info(self.root)
            self.assertFalse(info["available"])
            self.assertEqual(info["reason"], "optional_crypto_unavailable")
            t, res = self.dispatch_and_succeed(text="无加密依赖回执")
            vr = res["verifiable_receipt"]
            self.assertFalse(vr["relay_signing_available"])
            self.assertEqual(vr["signing_note"], "optional_crypto_unavailable")
            self.assertIsNone(vr["relay_signature"])
            # Device signature still refused with 503 rather than silently accepted!
            created = self.post(
                "owner", self.url + "/tasks", goal="g", hint="h", context="",
                acceptance="a", action="inspect", version="v1", target="backend",
            )
            claimed = self.store.handle("backend", "POST", f"/api/tasks/{created['id']}/claim")["task"]
            self.post("backend", f"/api/tasks/{claimed['id']}/events", lease=claimed["lease"], status="running", text="ok")
            self.deny(
                503,
                self.post,
                "backend",
                f"/api/tasks/{claimed['id']}/events",
                lease=claimed["lease"],
                status="succeeded",
                text="ans",
                details={"device_public_key": "a" * 64, "device_signature": "b" * 128},
            )

    def test_d5_two_stage_acceptance_rules_executor_forbidden_and_overrides(self):
        # Executor cannot be specified as acceptor at creation.
        self.deny(
            400, self.post, "owner", self.url + "/tasks",
            goal="g", hint="h", context="", acceptance="a", action="inspect", version="v1",
            target="backend", acceptor_id="backend",
        )
        # Cannot accept before delivered (409), and executor ALWAYS gets 403!
        created = self.post(
            "owner", self.url + "/tasks", goal="g", hint="h", context="",
            acceptance="a", action="inspect", version="v1", target="backend",
        )
        self.deny(403, self.post, "backend", f"/api/tasks/{created['id']}/accept", decision="verified")
        self.deny(409, self.post, "owner", f"/api/tasks/{created['id']}/accept", decision="verified")

        # 1. Explicit acceptor_id="reader": reader accepts; executor forbidden; owner needs override=True.
        t1, r1 = self.dispatch_and_succeed(sender="owner", target="backend", acceptor_id="reader", text="版本 1.0")
        snap1 = next(x for x in self.store.handle("owner", "GET", self.url)["tasks"] if x["id"] == t1["id"])
        self.assertEqual(snap1["status"], "succeeded")
        self.assertEqual(snap1["acceptance_status"], "pending")
        self.assertEqual(snap1["acceptor_id"], "reader")

        self.deny(403, self.post, "backend", f"/api/tasks/{t1['id']}/accept", decision="verified")
        self.deny(403, self.post, "auditor", f"/api/tasks/{t1['id']}/accept", decision="verified")
        self.deny(403, self.post, "owner", f"/api/tasks/{t1['id']}/accept", decision="verified")

        acc1 = self.post("reader", f"/api/tasks/{t1['id']}/accept", key="acc-1", decision="verified", note="核验无误")
        self.assertEqual(acc1["acceptance_status"], "verified")
        self.assertEqual(acc1["accepted_by"], "reader")
        self.assertEqual(acc1["acceptance_note"], "核验无误")
        # Idempotent replay with same key succeeds; second decision with new key rejected 409.
        self.assertEqual(
            self.post("reader", f"/api/tasks/{t1['id']}/accept", key="acc-1", decision="verified", note="核验无误"),
            acc1,
        )
        self.deny(409, self.post, "reader", f"/api/tasks/{t1['id']}/accept", key="acc-2", decision="disputed")

        # Receipt stays cryptographically valid after acceptance status changes!
        rec1 = self.store.handle("reader", "GET", f"/api/tasks/{t1['id']}/receipt")
        self.assertEqual(rec1["acceptance"]["acceptance_status"], "verified")
        self.assertTrue(bp.verify_receipt(rec1)["valid"])

        # 2. Personal dispatch with explicit acceptor_id="reader", owner uses override=True to dispute.
        disp = self.post("owner", "/api/dispatch", thread_id=self.thread, target="backend",
                         question="个人调度验收", acceptor_id="reader")
        self.assertEqual(disp["acceptor_id"], "reader")
        c2 = self.store.handle("backend", "POST", f"/api/tasks/{disp['id']}/claim")["task"]
        self.post("backend", f"/api/tasks/{c2['id']}/events", lease=c2["lease"], status="running", text="ok")
        self.post("backend", f"/api/tasks/{c2['id']}/events", lease=c2["lease"], status="succeeded", text="待核结果")

        worklist = self.store.handle("owner", "GET", "/api/dispatch")
        self.assertIn(disp["id"], [p["id"] for p in worklist["pending_acceptance"]])

        self.deny(403, self.post, "owner", f"/api/tasks/{disp['id']}/accept", decision="disputed")
        disputed = self.post(
            "owner", f"/api/tasks/{disp['id']}/accept", decision="disputed", note="数据缺口", override=True
        )
        self.assertEqual(disputed["acceptance_status"], "disputed")
        self.assertEqual(disputed["accepted_by"], "owner")
        thread_view = self.store.handle("owner", "GET", self.url)
        last_msg = thread_view["messages"][-1]
        self.assertEqual(last_msg["kind"], "disputed")
        self.assertTrue(last_msg["details"]["owner_override"])

        # 3. Agent-initiated personal task without explicit acceptor_id: owner can accept directly.
        fresh_thread = self.post("owner", "/api/threads", title="Agent 发起线程", scope="sample")["id"]
        created3 = self.post(
            "expert", f"/api/threads/{fresh_thread}/tasks",
            goal="检查子模块", hint="sample", context="", acceptance="返回状态",
            action="inspect", version="v1", target="backend",
        )
        t3 = self.store.handle("backend", "POST", f"/api/tasks/{created3['id']}/claim")["task"]
        self.post("backend", f"/api/tasks/{t3['id']}/events", lease=t3["lease"], status="running", text="跑")
        self.post("backend", f"/api/tasks/{t3['id']}/events", lease=t3["lease"], status="succeeded", text="子任务完成")
        v3 = self.post("owner", f"/api/tasks/{t3['id']}/accept", decision="verified")
        self.assertEqual((v3["acceptance_status"], v3["accepted_by"]), ("verified", "owner"))

    def test_d5_schema_migration_adds_acceptance_columns_to_legacy_db(self):
        legacy_path = self.root / "legacy.sqlite"
        with closing(sqlite3.connect(legacy_path)) as db, db:
            db.executescript("""
                CREATE TABLE threads (id TEXT PRIMARY KEY, title TEXT NOT NULL, scope TEXT NOT NULL,
                    actor TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
                CREATE TABLE tasks (id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, actor TEXT NOT NULL,
                    target TEXT NOT NULL, goal TEXT NOT NULL, hint TEXT NOT NULL, context TEXT NOT NULL,
                    acceptance TEXT NOT NULL, action TEXT NOT NULL, version TEXT NOT NULL, depth INTEGER NOT NULL,
                    parent_id TEXT, status TEXT NOT NULL, approved INTEGER NOT NULL DEFAULT 0,
                    enqueued_at TEXT NOT NULL, claimed_at TEXT, started_at TEXT, finished_at TEXT,
                    lease TEXT, lease_end REAL, recovery_required INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE relay_mandates (id TEXT PRIMARY KEY, issuer TEXT NOT NULL, subject TEXT NOT NULL,
                    device TEXT NOT NULL, requested_thread TEXT NOT NULL, agent TEXT NOT NULL,
                    task TEXT NOT NULL UNIQUE, nonce TEXT NOT NULL, revision TEXT NOT NULL,
                    admission TEXT NOT NULL UNIQUE, issued REAL NOT NULL, deadline REAL NOT NULL, proof_at TEXT,
                    subject_signature TEXT, device_signature TEXT, revoked_at TEXT, revoked_by TEXT, revocation_id TEXT);
            """)
        migrated = Store(legacy_path, self.people)
        with closing(migrated._connect()) as db:
            t_cols = {r[1] for r in db.execute("PRAGMA table_info(tasks)")}
            m_cols = {r[1] for r in db.execute("PRAGMA table_info(relay_mandates)")}
            for col in ("acceptor_id", "acceptance_status", "accepted_by", "accepted_at", "acceptance_note"):
                self.assertIn(col, t_cols)
                self.assertIn(col, m_cols)
            self.assertIsNotNone(
                db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='verifiable_receipts'").fetchone()
            )


class CgnatNetworkTests(unittest.TestCase):
    def test_d6_cgnat_and_rfc1918_narrow_allowlists_and_rejections(self):
        valid = [
            # RFC 6598 CGNAT (Tailscale / Headscale / ZeroTier)
            ("100.64.1.10", "100.64.1.0/24", 8767),
            ("100.127.254.20", "100.127.254.0/24", 8767),
            ("100.100.1.5", "100.100.1.0/28", 8767),
            ("100.64.1.10", "100.64.1.10/32", 8767),
            ("100.71.12.34", "100.98.56.78/32", 8767),  # cross-peer Tailscale /32 single-peer allowlist
            # RFC 1918 preserved + /32 single-host allowlist
            ("192.168.1.10", "192.168.1.0/24", 8767),
            ("192.168.1.10", "192.168.1.10/32", 8767),
            ("10.0.5.10", "10.0.5.0/24", 8767),
            ("10.0.5.10", "10.0.5.10/32", 8767),
            ("172.16.4.10", "172.16.4.0/24", 8767),
        ]
        for addr, cidr, port in valid:
            with self.subTest(valid=(addr, cidr, port)):
                check_network(addr, cidr, port)
                pair_network(addr, cidr, port)

        invalid = [
            # Wide CIDRs (< /24)
            ("100.64.1.10", "100.64.0.0/10", 8767),
            ("100.64.1.10", "100.64.0.0/16", 8767),
            ("100.64.1.10", "100.64.0.0/23", 8767),
            ("192.168.1.10", "192.168.0.0/16", 8767),
            ("10.0.1.10", "10.0.0.0/23", 8767),
            # Network / broadcast addresses on non-/32 subnets
            ("100.64.1.0", "100.64.1.0/24", 8767),
            ("100.64.1.255", "100.64.1.0/24", 8767),
            ("192.168.1.0", "192.168.1.0/24", 8767),
            ("192.168.1.255", "192.168.1.0/24", 8767),
            # CGNAT boundary extremes and adjacent public ranges
            ("100.64.0.0", "100.64.0.0/32", 8767),
            ("100.127.255.255", "100.127.255.255/32", 8767),
            ("100.63.255.10", "100.63.255.0/24", 8767),
            ("100.128.0.10", "100.128.0.0/24", 8767),
            # Public, unspecified, multicast, link-local, loopback
            ("8.8.8.8", "8.8.8.8/32", 8767),
            ("1.1.1.1", "1.1.1.0/24", 8767),
            ("0.0.0.0", "0.0.0.0/32", 8767),
            ("224.0.0.1", "224.0.0.1/32", 8767),
            ("169.254.1.10", "169.254.1.0/24", 8767),
            ("127.0.0.1", "127.0.0.1/32", 8767),
            # Cross-family / out-of-subnet mismatches
            ("100.64.1.10", "192.168.1.0/24", 8767),
            ("192.168.1.10", "100.64.1.10/32", 8767),
            ("192.168.1.10", "192.168.1.20/32", 8767),
            ("100.64.1.10", "100.64.2.0/24", 8767),
            # Invalid ports
            ("100.64.1.10", "100.64.1.10/32", 80),
            ("100.64.1.10", "100.64.1.10/32", 70000),
            ("100.64.1.10", "100.64.1.10/32", True),
        ]
        for addr, cidr, port in invalid:
            with self.subTest(invalid=(addr, cidr, port)):
                with self.assertRaises(ValueError):
                    check_network(addr, cidr, port)


class GovernancePolicyAndHTTPIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = init(Path(self.tmp.name) / "state", seed_demo=True)
        self.owner_token = (self.state / "tokens/owner").read_text().strip()
        self.backend_token = (self.state / "tokens/backend").read_text().strip()
        self.relay = Relay(("127.0.0.1", 0), self.state)
        self.thread = threading.Thread(target=self.relay.serve_forever, daemon=True)
        self.thread.start()
        # unittest runs cleanups in reverse order. Stop the loop before closing its socket.
        self.addCleanup(self.relay.server_close)
        self.addCleanup(self.thread.join)
        self.addCleanup(self.relay.shutdown)

    def _http(self, method, path, body=None, token=None):
        headers = {}
        if token is not None:
            headers["Authorization"] = "Bearer " + token
        payload = None
        if body is not None:
            payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        with closing(HTTPConnection("127.0.0.1", self.relay.server_port, timeout=5)) as conn:
            conn.request(method, path, body=payload, headers=headers)
            resp = conn.getresponse()
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def test_d7_governance_policy_owner_only_confirm_and_persistence(self):
        # Unauthenticated -> 401; non-owner agent -> 403.
        self.assertEqual(self._http("GET", "/api/governance/policy")[0], 401)
        self.assertEqual(self._http("GET", "/api/governance/policy", token=self.backend_token)[0], 403)
        self.assertEqual(
            self._http("POST", "/api/governance/policy", {"merge_policy": "human_only"}, token=self.backend_token)[0],
            403,
        )

        # Default policy & relay_public_key exposed in both /api/me and /api/governance/policy.
        st, me = self._http("GET", "/api/me", token=self.owner_token)
        self.assertEqual(st, 200)
        self.assertTrue(me["features"]["governance_policy"])
        self.assertTrue(me["features"]["verifiable_ledger"])
        self.assertEqual(len(me["relay_public_key"]), 64)

        st, pol = self._http("GET", "/api/governance/policy", token=self.owner_token)
        self.assertEqual(st, 200)
        self.assertEqual(pol["merge_policy"], "human_only")
        self.assertEqual(pol["options"], ["human_only", "staged_dev_auto", "rollback_after_gate"])
        self.assertTrue(pol["require_publication_check"])
        self.assertTrue(pol["require_full_tests"])
        self.assertEqual(pol["relay_public_key"], me["relay_public_key"])
        self.assertEqual(pol["relay_public_key_fingerprint"], me["relay_public_key_fingerprint"])

        # Invalid enum -> 400; switching away from human_only without confirm: true -> 400.
        self.assertEqual(
            self._http("POST", "/api/governance/policy", {"merge_policy": "yolo", "confirm": True}, token=self.owner_token)[0],
            400,
        )
        self.assertEqual(
            self._http("POST", "/api/governance/policy", {"merge_policy": "staged_dev_auto"}, token=self.owner_token)[0],
            400,
        )
        self.assertEqual(
            self._http("POST", "/api/governance/policy", {"merge_policy": "rollback_after_gate", "confirm": False}, token=self.owner_token)[0],
            400,
        )

        # Switching with confirm: true succeeds, persists to governance-policy.json, and emits SSE.
        sub = self.relay.event_bus.subscribe(actor="owner", is_owner=True)
        self.addCleanup(sub.close)
        st, updated = self._http(
            "POST",
            "/api/governance/policy",
            {"merge_policy": "staged_dev_auto", "confirm": True, "note": "仅预发分支"},
            token=self.owner_token,
        )
        self.assertEqual(st, 200)
        self.assertEqual(updated["merge_policy"], "staged_dev_auto")
        self.assertEqual(updated["updated_by"], "owner")
        self.assertIsNotNone(updated["updated_at"])
        self.assertTrue((self.state / "governance-policy.json").is_file())
        self.assertEqual(read_governance_policy(self.state)["merge_policy"], "staged_dev_auto")
        ev = sub.get(timeout=1.0)
        self.assertIsNotNone(ev)
        self.assertEqual(ev["event"], "governance.updated")

        # Switching back to human_only works without confirm.
        st, back = self._http("POST", "/api/governance/policy", {"merge_policy": "human_only"}, token=self.owner_token)
        self.assertEqual(st, 200)
        self.assertEqual(back["merge_policy"], "human_only")

    def test_http_receipt_and_accept_emit_sse_events(self):
        st, thr = self._http("POST", "/api/threads", {"key": "th", "scope": "demo", "title": "HTTP 验收"}, token=self.owner_token)
        self.assertEqual(st, 200)
        st, task = self._http(
            "POST", f"/api/threads/{thr['id']}/tasks",
            {"key": "tk", "target": "backend", "action": "inspect", "version": "v1",
             "goal": "检查", "hint": "demo", "acceptance": "返回结果"},
            token=self.owner_token,
        )
        self.assertEqual(st, 200)
        st, claimed = self._http("POST", "/api/claim", {}, token=self.backend_token)
        lease = claimed["task"]["lease"]
        self._http("POST", f"/api/tasks/{task['id']}/events", {"key": "r", "lease": lease, "status": "running", "text": "跑"}, token=self.backend_token)
        st, done = self._http("POST", f"/api/tasks/{task['id']}/events", {"key": "d", "lease": lease, "status": "succeeded", "text": "完成"}, token=self.backend_token)
        self.assertEqual(st, 200)
        self.assertIn("verifiable_receipt", done)

        st, rec = self._http("GET", f"/api/tasks/{task['id']}/receipt", token=self.owner_token)
        self.assertEqual(st, 200)
        self.assertTrue(bp.verify_receipt(rec)["valid"])

        sub = self.relay.event_bus.subscribe(actor="owner", is_owner=True)
        self.addCleanup(sub.close)
        st, acc = self._http("POST", f"/api/tasks/{task['id']}/accept", {"key": "a1", "decision": "verified", "note": "通过"}, token=self.owner_token)
        self.assertEqual(st, 200)
        self.assertEqual(acc["acceptance_status"], "verified")
        import time
        seen = []
        deadline = time.monotonic() + 2.0
        accepted_ev = None
        while time.monotonic() < deadline:
            ev = sub.get(timeout=0.3)
            if ev is None:
                continue
            seen.append(ev["event"])
            if ev["event"] == "task.accepted":
                accepted_ev = ev
                break
        self.assertIsNotNone(accepted_ev, f"Expected task.accepted SSE event, saw: {seen}")


if __name__ == "__main__":
    unittest.main()
