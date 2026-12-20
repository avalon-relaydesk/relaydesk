import io
import json
import os
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from desk import binding_proof as proof
from desk.store import Fault


class BindingProofTests(unittest.TestCase):
    def setUp(self):
        self.dir = TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.root = Path(self.dir.name)
        self.subject = proof.private_key(self.root / "subject" / "key", create=True)
        self.device = proof.private_key(self.root / "device" / "key", create=True)
        self.challenge = {"version": 1, "nonce": "f" * 64, "agent": "agent-a", "task": "task-a",
                          "subject_id": "principal-a", "device_id": "device-a"}
        self.keys = [proof.public_details(key)["public_key"] for key in (self.subject, self.device)]
        self.bundle = proof.sign(self.challenge, "subject", self.subject) | proof.sign(self.challenge, "device", self.device)

    def mandate_challenge(self):
        return self.challenge | {"version": 2, "issuer_id": "issuer-a", "scope": "single-readonly-question",
                                 "question": "请核对这条公开说明。\n请保留第二行。", "can_redelegate": False,
                                 "expires_at": "2026-12-12T12:00:00.000001Z"}

    def test_v2_exact_terms_verified_and_downgrade_rejected(self):
        terms = self.mandate_challenge()
        bundle = proof.sign(terms, "subject", self.subject) | proof.sign(terms, "device", self.device)
        proof.verify_binding(bundle, *self.keys, terms)
        for change in ({"question": terms["question"] + " "}, {"expires_at": "2026-12-13T12:00:00Z"},
                       {"issuer_id": "another"}, {"scope": "browse"}, {"can_redelegate": True},
                       {"can_redelegate": 0}, {"expires_at": "2026-02-30T00:00:00Z"},
                       {"expires_at": "2026-12-12T00:00:00+08:00"}, {"version": 1}):
            with self.subTest(change=change), self.assertRaises(Fault):
                proof.verify_binding(bundle, *self.keys, terms | change)
        with self.assertRaises(Fault):
            proof.verify_binding(bundle, *self.keys, self.challenge)
        with self.assertRaises(Fault):
            proof.verify_binding(self.bundle, *self.keys, terms)
        with self.assertRaises(Fault):
            proof.signing_bytes({k: v for k, v in terms.items() if k != "question"}, "subject")

    def test_v1_evidence_coverage_and_v2_preview_and_evidence_terms(self):
        record = {"id": "mandate-a", "issuer_id": "issuer-a", "thread_id": "thread-a",
                  "subject_id": self.challenge["subject_id"], "device_id": self.challenge["device_id"],
                  "agent": self.challenge["agent"], "task_id": self.challenge["task"], "question": "旧问题",
                  "proof_at": "2026-01-01T00:00:00Z", "challenge": self.challenge, "receipts": [],
                  "subject_key": self.keys[0], "device_key": self.keys[1], **self.bundle}
        self.assertIn("未纳入签名", proof.check_evidence(record, self.challenge["task"])["signature_coverage"])
        terms = self.mandate_challenge()
        record.update(challenge=terms)
        record.update({k: terms[k] for k in proof.TERM_FIELDS})
        for role, key in zip(proof.ROLES, (self.subject, self.device)):
            record.update(proof.sign(terms, role, key))
        self.assertIn("v2", proof.check_evidence(record, terms["task"])["signature_coverage"])
        for k in proof.TERM_FIELDS:
            with self.subTest(missing=k), self.assertRaises(Fault):
                proof.check_evidence({name: v for name, v in record.items() if name != k}, terms["task"])
            with self.subTest(changed=k), self.assertRaises(Fault):
                proof.check_evidence(record | {k: 0 if k == "can_redelegate" else "changed"}, terms["task"])
        terms["question"] = "问" * 3999 + "\x1b"
        challenge_file = self.root / "v2.json"
        challenge_file.write_text(json.dumps({"challenge": terms}, ensure_ascii=False), encoding="utf-8")
        preview, signature = io.StringIO(), io.StringIO()
        with redirect_stderr(preview), redirect_stdout(signature):
            proof.main(["sign", "--role", "subject", "--key", str(self.root / "subject" / "key"),
                        "--challenge", str(challenge_file)])
        self.assertEqual(json.loads(signature.getvalue()), proof.sign(terms, "subject", self.subject))
        self.assertIn(terms["issuer_id"], preview.getvalue())
        self.assertIn(terms["expires_at"], preview.getvalue())
        self.assertIn("禁止", preview.getvalue())
        self.assertIn("问" * 3999, preview.getvalue())
        self.assertNotIn("\x1b", preview.getvalue())

    def test_binding_signatures_cover_role_and_every_challenge_field(self):
        proof.verify_binding(self.bundle, *self.keys, self.challenge)
        for field in ("nonce", "agent", "task", "subject_id", "device_id"):
            with self.subTest(field=field), self.assertRaises(Fault) as caught:
                proof.verify_binding(self.bundle, *self.keys, self.challenge | {field: self.challenge[field] + "b"})
            self.assertEqual(caught.exception.status, 403)
        swapped = {"subject_signature": self.bundle["device_signature"],
                   "device_signature": self.bundle["subject_signature"]}
        with self.assertRaises(Fault) as caught:
            proof.verify_binding(swapped, *reversed(self.keys), self.challenge)
        self.assertEqual(caught.exception.status, 403)

    def test_public_keys_and_proof_fields_are_strict(self):
        for bad in ("00" * 32, "01" + "00" * 31, "FF" * 32, "abc", None):
            with self.subTest(bad=bad), self.assertRaises(Fault):
                proof.validate_public_key(bad)
        with self.assertRaises(Fault):
            proof.verify_binding(self.bundle, self.keys[0], self.keys[0], self.challenge)
        for malformed in ({"subject_signature": self.bundle["subject_signature"]}, self.bundle | {"extra": "scope"},
                          self.bundle | {"subject_signature": self.bundle["subject_signature"].upper()}):
            with self.assertRaises(Fault):
                proof.verify_binding(malformed, *self.keys, self.challenge)
        for bad in (self.challenge | {"version": True}, self.challenge | {"extra": "ignored"},
                    self.challenge | {"nonce": ""}):
            with self.assertRaises(Fault):
                proof.verify_binding(self.bundle, *self.keys, bad)

    def test_reopen_retains_identity_and_rejects_shared_key_file(self):
        path = self.root / "subject" / "key"
        self.assertEqual(proof.public_details(proof.private_key(path, create=True))["public_key"], self.keys[0])
        if os.name == "posix":
            path.chmod(0o644)
            with self.assertRaises(Fault):
                proof.private_key(path)

    def test_commands_use_two_local_signers_and_paired_receipt(self):
        def cli(*args):
            output = io.StringIO()
            with redirect_stdout(output), redirect_stderr(io.StringIO()):
                proof.main(args)
            return json.loads(output.getvalue())

        self.assertEqual(cli("keygen", "--key", str(self.root / "subject" / "key"))["public_key"], self.keys[0])
        challenge_file = self.root / "challenge.json"
        remote = ["--package", str(self.root), "--home", str(self.root / "paired"), "--actor", self.challenge["agent"]]
        client = Mock()
        evidence = {"id": "mandate-a", "issuer_id": "issuer-a", "thread_id": "thread-a",
                    "subject_id": self.challenge["subject_id"], "device_id": self.challenge["device_id"],
                    "agent": self.challenge["agent"], "task_id": self.challenge["task"], "question": "本次测试问题",
                    "proof_at": "2026-01-01T00:00:00Z", "status": "active", "challenge": self.challenge,
                    "receipts": [], "subject_key": self.keys[0], "device_key": self.keys[1], **self.bundle}
        answered = evidence | {"receipts": [{"id": "receipt-a", "at": "2026-01-01T00:00:10Z", "answer": "合成答复"}]}
        client.call.side_effect = [{"challenge": self.challenge}, {"challenge": self.challenge}, {"status": "active"},
                                   evidence, {"challenge": self.challenge}, answered, {"challenge": self.challenge}, evidence]
        grant = {"actor": self.challenge["agent"], "task": self.challenge["task"], "thread": "thread-a"}
        with patch("desk.pair_client.connect", return_value=(client, grant)):
            challenge_file.write_text(json.dumps(cli("challenge", *remote)), encoding="utf-8")
            for role in proof.ROLES:
                record = cli("sign", "--challenge", str(challenge_file), "--role", role,
                             "--key", str(self.root / role / "key"))
                (self.root / (role + ".proof")).write_text(json.dumps(record), encoding="utf-8")
            receipt = cli("submit", *remote, "--subject-proof", str(self.root / "subject.proof"), "--device-proof",
                          str(self.root / "device.proof"))
            self.assertEqual(cli("evidence", *remote), answered | {"signature_coverage": proof.signature_coverage(1)})
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                proof.main(["evidence", *remote])
        self.assertEqual(receipt, evidence | {"signature_coverage": proof.signature_coverage(1)})
        self.assertEqual(cli("read-evidence", "--home", str(self.root / "paired"), "--task", self.challenge["task"]),
                         answered | {"signature_coverage": proof.signature_coverage(1)})
        path, actual = client.call.call_args_list[2].args
        self.assertEqual(path, "/api/pair/binding")
        proof.verify_binding(actual, *self.keys, self.challenge)


if __name__ == "__main__":
    unittest.main()
