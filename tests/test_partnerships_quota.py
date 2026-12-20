"""Exercises use only a temporary relay, synthetic data and reserved domains."""
from datetime import datetime, timezone
from pathlib import Path
import json
import os
import time
import unittest
from unittest.mock import patch

from desk import partnerships
from desk.live_telemetry import LiveTelemetryCollector
from tests import test_allowances as fixtures


class PlacementTests(unittest.TestCase):
    def test_palette_preserves_translated_controls(self):
        html = (Path(__file__).resolve().parents[1] / "web/index.html").read_text(encoding="utf8")
        for control in ("cmd-palette-hint", "cmd-settings-title", "cmd-palette-input",
                        "cmd-palette-list", "workspace-settings", "partner-slot"):
            self.assertEqual(html.count(f'id="{control}"'), 1, control)

    def setUp(self):
        self.offer = {"name": "Sample", "message": "Testing only", "url": "https://sample.example/info",
                      "starts": "2026-06-10", "ends": "2026-06-12"}
        self.start = datetime(2026, 6, 10, tzinfo=timezone.utc)
        self.links = {self.offer["url"]}

    def test_empty_build_and_exact_interval(self):
        self.assertIsNone(partnerships.snapshot()["placement"])
        self.assertIsNone(partnerships.approved(self.offer, set(), self.start))
        self.assertIsNone(partnerships.approved(self.offer, self.links, self.start.replace(day=9)))
        self.assertIsNone(partnerships.approved(self.offer, self.links, self.start.replace(day=12)))
        view = partnerships.approved(self.offer, self.links, self.start)
        self.assertEqual(view["starts_at"], int(self.start.timestamp()))
        self.assertEqual(view["ends_at"] - view["starts_at"], 172800)
        self.assertEqual(set(view), {"name", "message", "url", "starts_at", "ends_at"})

    def test_reject_malformed_or_unreviewed(self):
        opts = [{"url": val} for val in ["http://sample.example", "https://user@sample.example",
                "https://sample.example?track=1", "https://sample.example:9443", "https://sample.example/#x",
                "https://sample.example/../x", "https://sample.example\\evil", "https://127.0.0.1"]]
        for change in opts + [{"ends": "2026-10-01"}, {"starts": "2026-02-30"}, {"name": "<img>"},
                              {"message": "a\u202eb"}, {"name": "\na"}, {"url": []}, {"pixel": "x"},
                              {"ends": "2026-06-10"}, {"starts": None}, {"message": "a" * 91}]:
            test = {**self.offer, **change}
            self.assertIsNone(partnerships.approved(test, {str(test["url"])}, self.start), change)

    def test_suppression_removes_commercial_data(self):
        with patch.object(partnerships, "PLACEMENT", self.offer), patch.object(partnerships, "APPROVED_LINKS", self.links):
            with patch.dict(os.environ, AVALON_HIDE_SPONSORS="0"):
                self.assertIsNotNone(partnerships.snapshot(now=self.start)["placement"])
                self.assertEqual(partnerships.snapshot(hide=True, now=self.start), {"hidden": True, "placement": None})
            with patch.dict(os.environ, AVALON_HIDE_SPONSORS="YES"):
                self.assertEqual(partnerships.snapshot(now=self.start), {"hidden": True, "placement": None})


class OwnerChecks(unittest.TestCase):
    setUp = fixtures.AllowancesHTTPTests.setUp
    _http = fixtures.AllowancesHTTPTests._http

    def test_partnerships_authorization_and_preferences(self):
        endpoint = "/api/partnerships"
        with patch.dict(os.environ, AVALON_HIDE_SPONSORS="0"):
            self.assertIn(self._http("GET", endpoint)[0], (401, 403))
            self.assertEqual(self._http("GET", endpoint, token=self.agent_token)[0], 403)
            self.assertEqual(self._http("POST", endpoint, {}, self.owner_token)[0], 405)
            self.assertEqual(json.loads(self._http("GET", endpoint, token=self.owner_token)[1]),
                             {"hidden": False, "placement": None})
            self.assertEqual(self._http("POST", "/api/gateway/prefs", {"hide_sponsors": True}, self.owner_token)[0], 200)
            self.assertTrue(json.loads(self._http("GET", endpoint, token=self.owner_token)[1])["hidden"])

    def _write(self, stamp, percent, name="live"):
        folder = self.fake_home / ".codex" / "sessions"
        folder.mkdir(exist_ok=True, parents=True)
        path = folder / (name + ".jsonl")
        event = {"type": "event_msg", "payload": {"type": "token_count",
                 "rate_limits": {"primary": {"used_percent": percent, "window_minutes": 10080,
                                             "resets_at": int(time.time()) + 6000}}}}
        if stamp is not None:
            event["timestamp"] = stamp
        with path.open("a", encoding="utf8") as out:
            out.write(json.dumps(event) + "\n")

    def _read(self):
        status, body = self._http("POST", "/api/allowances/refresh", {}, self.owner_token)
        self.assertEqual(status, 200)
        return next(s for s in json.loads(body)["subscriptions"] if s["id"] == "codex")

    def test_reset_visible_only_when_new_sample_arrives(self):
        now = int(time.time())
        self._write(now - 600, 98)
        old = self._read()
        self.assertEqual(old["rate_limit_reported_at"], now - 600)
        self.assertEqual(self._read()["rate_limit_reported_at"], now - 600)
        collector = self.relay.live_telemetry = LiveTelemetryCollector(
            self.state, home_dir=self.fake_home, env={}, allowances_engine=self.relay.allowances)
        def codex():
            return next(a for a in collector.snapshot()["agents"] if a["id"] == "codex")
        self.assertEqual(codex()["remaining_pct"], 2)
        self._write(now - 1, 0)
        self._write(now - 520, 87, "copied")
        new = self._read()
        self.assertEqual(new["rate_limit_reported_at"], now - 1)
        week = next(w for w in new["windows"] if w["label"] == "7d")
        self.assertEqual(week["remaining_pct"], 100)
        self.assertEqual(codex()["remaining_pct"], 100)
        self.assertEqual(codex()["rate_limit_reported_at"], now - 1)

    def test_undated_and_disabled_local_scans(self):
        self._write(None, 22)
        self.assertIsNone(self._read()["rate_limit_reported_at"])
        self.assertEqual(self._http("POST", "/api/allowances/settings", {"local_scan_enabled": False}, self.owner_token)[0], 200)
        self.assertNotIn("rate_limit_reported_at", self._read())
