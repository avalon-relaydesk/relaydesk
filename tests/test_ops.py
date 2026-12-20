"""Tests for AI operations doctor and quota-aware retry executor."""
import json
from pathlib import Path
import sys
import tempfile
import unittest

from desk.ops import doctor, retry_exec


class OpsToolkitTests(unittest.TestCase):
    def test_retry_exec_retries_on_quota_hit_and_records_journal(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            marker = tmp_path / "count.txt"
            journal = tmp_path / "ops-journal.jsonl"
            script = tmp_path / "flaky.py"
            script.write_text(
                "import pathlib, sys\n"
                f"p = pathlib.Path({str(marker)!r})\n"
                "n = int(p.read_text()) if p.exists() else 0\n"
                "p.write_text(str(n + 1))\n"
                "if n < 2:\n"
                "    sys.stderr.write('HTTP 429 quota exceeded\\n')\n"
                "    sys.exit(1)\n"
                "print('recovered')\n",
                encoding="utf-8",
            )
            sleeps = []
            res = retry_exec(
                [sys.executable, str(script)],
                max_attempts=4,
                base_delay=2.0,
                journal_path=journal,
                sleep_fn=sleeps.append,
            )
            self.assertTrue(res["ok"])
            self.assertEqual(len(res["attempts"]), 3)
            self.assertEqual(sleeps, [2.0, 4.0])
            self.assertIn("recovered", res["stdout"])
            rows = [json.loads(line) for line in journal.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(rows), 3)
            self.assertTrue(rows[0]["quota_hit"])
            self.assertFalse(rows[2]["quota_hit"])

    def test_retry_exec_does_not_retry_non_quota_error(self):
        res = retry_exec([sys.executable, "-c", "import sys; sys.stderr.write('syntax error'); sys.exit(2)"],
                         max_attempts=3, sleep_fn=lambda _: None)
        self.assertFalse(res["ok"])
        self.assertEqual(len(res["attempts"]), 1)

    def test_doctor_reports_repository_health(self):
        report = doctor()
        self.assertIn("publication_check", report)
        self.assertEqual(report["publication_check"]["issues"], 0)
        self.assertTrue(report["healthy"])


if __name__ == "__main__":
    unittest.main()
