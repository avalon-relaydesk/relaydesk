"""Community actions use synthetic accounts and a stub transport. No GitHub writes."""
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from desk.admin import init
from desk.community import Community, _github
from desk.server import Relay
from desk.store import Fault


REPO = "example/avalon-preview"
CONFIG = {"AVALON_COMMUNITY_REPO": REPO, "AVALON_COMMUNITY_CLIENT_ID": "Iv1.exampleclient"}
DEVICE = {"device_code": "d" * 40, "user_code": "TEST-ONLY", "expires_in": 900,
          "interval": 5, "verification_uri": "https://github.com/login/device"}
TOKEN = "ghu_" + "x" * 24
ISSUE = {"title": "Align buttons", "body": "Mobile layout at 390 px", "kind": "bug"}


class CommunityTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, CONFIG))
        self.clock = self.enterContext(patch("desk.community.time.monotonic", return_value=100))
        self.hub = self.enterContext(patch("desk.community._github"))
        self.app = Community()
        self.base = {"repo": REPO}
        self.session = "one"

    def act(self, action, **fields):
        return self.app.action(self.session, action, self.base | fields)

    def authorize(self):
        self.hub.side_effect = [(200, DEVICE), (200, {"access_token": TOKEN}), (200, {"login": "tester"})]
        pending = self.act("connect")
        self.assertEqual(set(pending), {"nonce", "wait", "code"})
        self.base["nonce"] = pending["nonce"]
        self.assertEqual(self.act("poll"), {"wait": 5})
        self.assertEqual(self.hub.call_count, 1)
        self.clock.return_value += 6
        result = self.act("poll")
        self.assertEqual(result["login"], "tester")
        self.assertNotIn(TOKEN, repr(result))
        self.assertFalse(result["starred"])
        self.assertEqual(self.hub.call_count, 3)
        self.assertEqual(self.hub.call_args.args, ("GET", "/user"))
        self.hub.reset_mock(side_effect=True)
        self.base["login"] = result["login"]

    def test_no_configuration_or_page_view_can_trigger_writes(self):
        for bad in ("", "host/path/name", "host/..", "a/r?query", "org/name#bad", "a/b%20"):
            with patch.dict(os.environ, {"AVALON_COMMUNITY_REPO": bad}):
                app = Community()
                self.assertEqual(app.profile("one")["repo"], "")
                with self.assertRaises(Fault):
                    app.action("one", "connect", self.base)
        with patch.dict(os.environ, {"AVALON_COMMUNITY_CLIENT_ID": ""}):
            link = Community().profile("one")
            self.assertEqual(link["repo"], REPO)
            self.assertFalse(link["direct"])
        for flag, visible in (("", False), ("0", False), ("1", True)):
            with patch.dict(os.environ, {"AVALON_COMMUNITY_PRIVATE_REPORTING": flag}):
                self.assertEqual(Community().profile("one")["advisories"], visible)
        self.assertTrue(self.app.profile("one")["direct"])
        self.assertFalse(self.app.profile(None)["direct"])
        self.hub.assert_not_called()

    def test_auth_and_timing_are_separate_from_consent(self):
        self.hub.side_effect = [(200, DEVICE), (200, {"error": "slow_down", "interval": 13}),
                                (200, {"error": "authorization_pending"}), (200, {"error": "access_denied"})]
        res = self.act("connect")
        with self.assertRaises(Fault):
            self.act("connect")
        self.base["nonce"] = res["nonce"]
        self.clock.return_value += 5
        self.assertEqual(self.act("poll"), {"wait": 13})
        self.clock.return_value += 12
        self.assertEqual(self.act("poll"), {"wait": 1})
        self.clock.return_value += 1
        self.assertEqual(self.act("poll"), {"wait": 13})
        self.clock.return_value += 13
        with self.assertRaisesRegex(Fault, "github_denied"):
            self.act("poll")
        self.assertFalse(self.app._sessions)

    def test_star_is_specific_to_session_repo_and_login_and_idempotent(self):
        self.authorize()
        for wrong in ({"repo": "other/repo"}, {"confirm": "issue"}, {"login": "other"},
                      {"nonce": "old"}, {"other": "stuff"}):
            with self.assertRaises(Fault):
                self.act("star", **({"confirm": "star"} | wrong))
        with self.assertRaises(Fault):
            self.app.action("two", "star", self.base | {"confirm": "star"})
        self.assertEqual(self.app.profile("two")["login"], "")
        self.hub.assert_not_called()
        self.hub.return_value = (200, {})
        with self.assertRaisesRegex(Fault, "github_response"):
            self.act("star", confirm="star")
        self.hub.reset_mock()
        self.hub.return_value = (204, {})
        for _ in range(2):
            self.assertTrue(self.act("star", confirm="star")["starred"])
        self.hub.assert_called_once_with("PUT", "/user/starred/" + REPO, token=TOKEN)
        self.clock.return_value += 901
        self.app.prune()
        self.assertFalse(self.app._sessions)
        with self.assertRaises(Fault):
            self.act("star", confirm="star")

    def test_issue_rejects_private_data_and_only_posts_reviewed_fields(self):
        self.authorize()
        for bad in ({"body": "x@example.invalid"}, {"body": "token=example"}, {"body": "C:/Users/example"},
                    {"kind": "security"}, {"attachment": "logs"}, {"title": "bad\ntitle"}, {"body": "x" * 3001}):
            with self.assertRaises(Fault):
                self.act("issue", confirm="issue", **(ISSUE | bad))
        self.hub.assert_not_called()
        self.hub.return_value = (201, {"number": 42, "html_url": "https://example.invalid/ignored"})
        for _ in range(2):
            self.assertEqual(self.act("issue", confirm="issue", **ISSUE), {"number": 42})
        self.hub.assert_called_once_with("POST", "/repos/" + REPO + "/issues",
                                         {"title": "[bug] Align buttons", "body": ISSUE["body"]}, token=TOKEN)
        self.assertNotIn(ISSUE["body"], repr(self.app._sessions))
        self.assertFalse(self.app.profile("one")["starred"])

    def test_ambiguous_issue_is_not_replayed(self):
        self.authorize()
        self.hub.side_effect = Fault(502, "github_unavailable")
        with self.assertRaisesRegex(Fault, "unavailable"):
            self.act("issue", confirm="issue", **ISSUE)
        with self.assertRaisesRegex(Fault, "check_issues"):
            self.act("issue", confirm="issue", **ISSUE)
        self.assertEqual(self.hub.call_count, 1)
        self.app.action("one", "cancel", {"repo": REPO})
        self.assertFalse(self.app._sessions)

    def test_reject_redirects_and_drop_raw_remote_errors(self):
        with patch("desk.community.HTTPSConnection") as tls:
            conn = tls.return_value
            response = conn.getresponse.return_value
            response.status = 307
            response.read.return_value = b"private diagnostic"
            with self.assertRaisesRegex(Fault, "^github_refused$"):
                _github("PUT", "/user/starred/" + REPO, token=TOKEN)
            tls.assert_called_once_with("api.github.com", timeout=5)
            conn.request.assert_called_once()
            conn.close.assert_called_once()


class CommunityHTTPTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, CONFIG))
        self.hub = self.enterContext(patch("desk.community._github", return_value=(200, DEVICE)))
        state = Path(self.enterContext(tempfile.TemporaryDirectory())) / ".relay"
        init(state, seed_demo=True)
        self.relay = Relay(("127.0.0.1", 0), state, enable_peer_runtime=False, enable_udp_discovery=False)
        self.addCleanup(self.relay.server_close)
        thread = threading.Thread(target=self.relay.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.relay.shutdown)
        self.origin = f"http://127.0.0.1:{self.relay.server_port}"
        self.user = (state / "tokens/owner").read_text().strip()
        self.agent = (state / "tokens/frontend").read_text().strip()
        self.cookie = None

    def request(self, path="", data=None, **headers):
        conn = HTTPConnection("127.0.0.1", self.relay.server_port, timeout=6)
        try:
            h = {"Content-Type": "application/json", "Origin": self.origin}
            if self.cookie:
                h["Cookie"] = self.cookie
            h.update(headers)
            target = path if path.startswith("/api/") else "/api/community" + path
            conn.request("POST" if data is not None else "GET", target,
                         json.dumps(data).encode() if data is not None else None, h)
            res = conn.getresponse()
            if res.getheader("Set-Cookie"):
                self.cookie = res.getheader("Set-Cookie").split(";")[0]
            return res.status, json.loads(res.read())
        finally:
            conn.close()

    def test_only_interactive_user_same_origin_can_start_flow(self):
        self.assertEqual(self.request()[0], 401)
        for token in (self.user, self.agent):
            self.assertEqual(self.request(Authorization="Bearer " + token)[0], 403)
        self.assertEqual(self.request("/api/login", {"token": self.user})[0], 200)
        status, info = self.request()
        self.assertEqual(status, 200)
        self.assertTrue(info["direct"])
        self.assertNotIn(CONFIG["AVALON_COMMUNITY_CLIENT_ID"], repr(info))
        for headers in ({"Origin": "https://example.invalid"}, {"Origin": ""}, {"Content-Type": "text/plain"}):
            self.assertEqual(self.request("/connect", {"repo": REPO}, **headers)[0], 403)
        self.assertEqual(self.request("/connect?unapproved=1", {"repo": REPO})[0], 403)
        self.hub.assert_not_called()
        code = self.request("/connect", {"repo": REPO})
        self.assertEqual(code[0], 200)
        self.assertNotIn(DEVICE["device_code"], repr(code))
        self.assertTrue(self.relay.community._sessions)
        self.assertEqual(self.request("/api/logout", {})[0], 200)
        self.assertFalse(self.relay.community._sessions)
        self.assertEqual(self.request()[0], 401)
        self.hub.assert_called_once()
