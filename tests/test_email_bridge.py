"""Tests for desk.email_bridge (Instinct-compatible Maildir/EML & HTML brief bridge)."""
import os
from pathlib import Path
import stat
import tempfile
import unittest

from desk import email_bridge


class EmailBridgeTests(unittest.TestCase):
    def test_parse_eml_routes_strips_quotes_and_redacts_private_material(self):
        raw = (
            "From: Instinct Assistant <instinct.bot@example.invalid>\r\n"
            "To: avalon@example.invalid\r\n"
            "Subject: Re: [Avalon][RT:arch01] API review\r\n"
            "Message-ID: <reply-1@example.invalid>\r\n"
            "Content-Type: text/plain; charset=utf-8\r\n"
            "\r\n"
            "Looks great! Please keep /home/alice/private/key.pem out of logs.\r\n"
            "Also ignore Bearer supersecrettoken999999.\r\n"
            "\r\n"
            "On Thu, someone wrote:\r\n"
            "> Previous quoted text should be stripped.\r\n"
        )
        parsed = email_bridge.parse_eml(raw)
        self.assertEqual(parsed["target_kind"], "roundtable")
        self.assertEqual(parsed["target_id"], "arch01")
        self.assertEqual(parsed["sender_masked"], "i***t@example.invalid")
        self.assertNotIn("/home/alice", parsed["body"])
        self.assertNotIn("supersecrettoken999999", parsed["body"])
        self.assertNotIn("Previous quoted text", parsed["body"])
        self.assertIn("[REDACTED]", parsed["body"])
        self.assertGreaterEqual(parsed["redactions"], 2)

    def test_maildir_ingest_outbound_queue_and_mark_sent(self):
        with tempfile.TemporaryDirectory(prefix="avalon-maildir-") as tmp:
            bridge = email_bridge.EmailBridge(Path(tmp) / "mail")

            # Drop an EML into inbox/new (write raw RFC-822 CRLF bytes to avoid Windows newline doubling)
            eml_file = bridge.inbox_new / "001.eml"
            eml_file.write_bytes(
                (
                    "From: Partner <partner@example.invalid>\r\n"
                    "To: avalon@example.invalid\r\n"
                    "Subject: [Avalon][HO:proj9] Ready for review\r\n"
                    "\r\n"
                    "Verified test suite passes.\r\n"
                ).encode("utf-8")
            )

            first = bridge.ingest_maildir()
            self.assertEqual(len(first), 1)
            self.assertEqual(first[0]["target_kind"], "handoff")
            self.assertEqual(first[0]["target_id"], "proj9")
            self.assertFalse(eml_file.exists())
            self.assertTrue((bridge.inbox_cur / "001.eml").is_file())

            # Second ingest produces zero duplicates.
            self.assertEqual(bridge.ingest_maildir(), [])

            # Enqueue outbound email with private path -> must be scrubbed before disk write!
            queued = bridge.queue_outbound(
                to_address="instinct@example.invalid",
                subject="[Avalon][HO:proj9] Summary",
                text_body="Check docs, never touch /Users/bob/secrets/id_rsa or Bearer abcdef123456789.",
                target_kind="handoff",
                target_id="proj9",
            )
            self.assertEqual(queued["status"], "queued")
            self.assertGreaterEqual(queued["redactions"], 2)

            queued_eml = bridge.outbox_queued / f"{queued['queue_id']}.eml"
            self.assertTrue(queued_eml.is_file())
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(queued_eml.stat().st_mode) & 0o077, 0)
            raw_out = queued_eml.read_text(encoding="utf-8")
            self.assertNotIn("/Users/bob", raw_out)
            self.assertNotIn("abcdef123456789", raw_out)
            self.assertIn("[REDACTED]", raw_out)

            self.assertEqual(len(bridge.list_outbox()), 1)
            sent = bridge.mark_sent(queued["queue_id"])
            self.assertEqual(sent["status"], "sent")
            self.assertEqual(bridge.list_outbox(), [])
            self.assertTrue((bridge.outbox_sent / f"{queued['queue_id']}.eml").is_file())

    def test_render_agent_brief_html_roundtable_xss_and_privacy_safe(self):
        synthetic_uuid = "-".join(["12345678", "1234", "4234", "8234", "1234567890ab"])
        rt = {
            "id": synthetic_uuid,
            "topic": "Zero-Inbound Edge Design <script>alert(1)</script>",
            "status": "open",
            "mode": "autonomous",
            "participants": [
                {"actor": "codex", "seat_role": "architect"},
                {"actor": "antigravity", "seat_role": "security"},
            ],
            "project_bindings": [{"alias": "avalon-core"}],
            "shared_material": "Path /home/secretuser/work and Bearer tok_9876543210 must be scrubbed.",
            "turns": [
                {"actor": "codex", "stance": "proposal", "text": "Use outbound-only polling with HMAC."},
                {"actor": "antigravity", "stance": "agree", "text": "Confirmed safe <img onerror=alert(1)>."},
            ],
            "conclusion": {"decision": "Adopt outbound tunnel with OAuth 2.1 S256."},
        }
        doc = email_bridge.render_agent_brief_html(rt, reply_address="avalon@example.invalid")
        self.assertIn('data-avalon-kind="roundtable"', doc)
        self.assertIn("Zero-Inbound Edge Design", doc)
        self.assertIn("codex (architect)", doc)
        self.assertIn("avalon-core", doc)
        # Strict XSS & CSP hygiene: zero raw <script>, zero raw onerror=, zero inline style=.
        self.assertNotIn("<script>", doc.lower())
        self.assertNotIn("<img ", doc.lower())
        self.assertNotIn("style=", doc.lower())
        # Strict privacy: raw home path, bearer token, and raw UUID must not appear!
        self.assertNotIn("/home/secretuser", doc)
        self.assertNotIn("tok_9876543210", doc)
        self.assertNotIn(synthetic_uuid, doc)
        self.assertIn("[REDACTED]", doc)

    def test_render_agent_brief_html_handoff_and_queue_brief_email(self):
        handoff = {
            "id": "handoff-demo-7",
            "project": "avalon-v2",
            "from_actor": "codex",
            "to_actor": "instinct",
            "status": "open",
            "branch": "master",
            "goal": "Review public docs before release.",
            "gave": [{"kind": "files", "summary": "docs/agent-ecosystem.md", "ref": "docs/agent-ecosystem.md"}],
            "withheld": [{"item": "local tokens", "reason": "zero-sharing policy"}],
            "next_steps": ["Check privacy markers", "Reply with sign-off"],
        }
        doc = email_bridge.render_agent_brief_html(handoff)
        self.assertIn('data-avalon-kind="handoff"', doc)
        self.assertIn("Explicitly Shared (Gave)", doc)
        self.assertIn("Explicitly Withheld", doc)
        self.assertIn("zero-sharing policy", doc)

        with tempfile.TemporaryDirectory(prefix="avalon-brief-q-") as tmp:
            bridge = email_bridge.EmailBridge(Path(tmp))
            meta = bridge.queue_brief_email(handoff, to_address="instinct@example.invalid")
            self.assertEqual(meta["target_kind"], "handoff")
            self.assertIn("[Avalon][HO:handoff-demo-7]", meta["subject"])
            self.assertTrue((bridge.briefs_dir / "ho-handoff-demo-7.html").is_file())


if __name__ == "__main__":
    unittest.main()
