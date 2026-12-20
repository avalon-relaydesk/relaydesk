"""Offline lifecycle and capability checks for untrusted declarative extensions."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from desk import extension_permissions, extensions, gateway_bridge as bridge, gateway_profiles as files, gateway_registry
from desk.store import Fault


ROOT = "/api/extensions"
ID = "local.team-check"


def example(version=1):
    path = Path(__file__).resolve().parents[1] / "fixtures" / f"avalon-workbench-v{version}.json"
    return json.loads(path.read_text(encoding="utf-8"))


class PermissionTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name)
        self.server = SimpleNamespace(
            state=self.state, worker_only=False,
            store=SimpleNamespace(owner_id="owner", check_access=Mock()),
            members=Mock(return_value=[{"id": "owner"}, {"id": "private-member", "name": "private-name"}]),
        )
        self.rooms = self.enterContext(patch("desk.roundtable.list_roundtables", return_value={
            "roundtables": [{"title": "confidential title"}],
        }))
        self.credentials = self.enterContext(patch.object(bridge, "_catalog_credentials", return_value=["private-key-fixture"]))
        self.read = self.enterContext(patch.object(gateway_registry, "_read", side_effect=AssertionError("network")))
        self.enterContext(patch.object(bridge, "_probe_healthz", return_value=False))
        self.enterContext(patch.object(bridge, "_gateway_request", side_effect=AssertionError("model request")))

    def call(self, suffix="", method="GET", data=None, actor="owner"):
        return extensions.handle(self.server, actor, method, ROOT + suffix, data or {})

    def change(self, action, revision=None, **fields):
        change = {"kind": "extension", "action": action, "id": ID, **fields}
        return self.call("", "PUT", {"revision": revision or self.call()["revision"], "change": change})

    def row(self):
        return next(item for item in self.call()["items"] if item["id"] == ID)

    def grant(self, *rights, **fields):
        return self.change("authorize", grants=list(rights), digest=self.row()["digest"], **fields)

    def render(self, surface, **fields):
        return self.call("/render", "POST", {"id": ID, "revision": self.call()["revision"], "surface": surface, **fields})

    def reject(self, status, func, *args, **kwargs):
        with self.assertRaises(Fault) as caught:
            func(*args, **kwargs)
        self.assertEqual(caught.exception.status, status)

    def test_zero_partial_full_revoke_and_audit(self):
        self.change("install", manifest=example(2))
        self.assertEqual(self.row()["grants"], [])
        self.assertNotIn("template_revision", self.row())
        self.assertEqual(self.row()["providers"], [])
        self.assertEqual(self.render("review")["manifest"], example(2))
        for surface in ("page", "widget"):
            self.reject(403, self.render, surface)
        self.grant("page", "open.desk", "widget")
        self.assertEqual(self.render("page")["links"], ["desk"])
        self.assertEqual(self.render("widget")["metrics"], {})
        self.server.members.assert_not_called()
        self.rooms.assert_not_called()
        self.reject(403, self.render, "navigate", target="grants")
        self.assertEqual(self.render("navigate", target="desk"), {"target": "desk"})
        self.grant(*self.row()["requested"])
        page = self.render("page")
        self.assertEqual(page["metrics"], {"members": 1, "roundtables": 1})
        self.assertEqual(self.render("widget")["metrics"], {"roundtables": 1})
        self.assertNotIn("confidential", str(page))
        self.assertNotIn("private-", str(page))
        before = self.row()["template_revision"]
        with extensions.using_template(self.server, before):
            pass
        self.grant("page", "summary.members")
        self.assertEqual(self.render("page")["metrics"], {"members": 1})
        self.reject(403, self.render, "widget")
        self.assertEqual(self.row()["providers"], [])
        self.grant("provider.studio")
        with self.assertRaises(Fault):
            with extensions.using_template(self.server, before):
                self.fail("revocation must invalidate previously drafted templates")
        self.change("uninstall")
        events = self.call("/audit")["events"]
        self.assertEqual(events[0]["action"], "uninstall")
        self.assertIn("provider.studio", events[0]["removed"])
        self.assertTrue(any("open.desk" in event["used"] for event in events))
        self.assertFalse(any(value in str(events) for value in ("confidential", "localhost", "127.0.0.1", "private-")))

    def test_disable_update_rollback_and_stale_versions_never_reuse_grants(self):
        self.change("install", manifest=example())
        self.grant("page", "summary.members")
        old_digest = self.row()["digest"]
        stale = self.call()["revision"]
        self.change("disable")
        self.reject(403, self.render, "page")
        self.change("enable")
        self.reject(409, self.render, "page", revision=stale)
        self.assertEqual(self.render("page")["metrics"], {"members": 1})
        self.change("disable")
        self.change("update", manifest=example(2))
        self.assertFalse(self.row()["enabled"])
        self.assertEqual(self.row()["grants"], [])
        self.reject(409, self.change, "authorize", grants=["page"], digest=old_digest)
        self.change("enable")
        self.reject(403, self.render, "page")
        self.grant(*self.row()["requested"])
        current = self.row()
        stale = self.call()["revision"]
        self.assertEqual(current["previous_version"], "1.0.0")
        self.change("rollback", digest=current["digest"])
        self.assertEqual(self.row()["version"], "1.0.0")
        self.assertEqual(self.row()["grants"], [])
        self.reject(409, self.render, "navigate", target="desk", revision=stale)
        self.reject(409, self.change, "uninstall", revision=stale)
        self.change("rollback", digest=self.row()["digest"])
        self.assertEqual(self.row()["version"], "2.0.0")
        self.reject(403, self.render, "widget")
        self.change("uninstall")
        self.reject(404, self.render, "page")
        self.change("install", manifest=example(2))
        self.assertEqual(self.row()["grants"], [])
        self.reject(403, self.render, "page")
        self.grant(*self.row()["requested"])
        self.reject(409, self.render, "page", revision=stale)

    def test_capability_and_payload_validation(self):
        sample = example()
        bad = ({"script": "start.js"}, {"permissions": ["all"]}, {"id": "avalon.workspace"},
               {"page": sample["page"] | {"links": ["https://example.invalid/"]}},
               {"page": sample["page"] | {"metrics": ["files"]}}, {"page": sample["page"] | {"intro": "<img>"}},
               {"page": sample["page"] | {"title": "private-key-fixture"}},
               {"widget": {"label": "x", "metric": "messages"}},
               {"widget": sample["widget"] | {"icon": "file:///icon.png"}})
        for change in bad:
            with self.subTest(change=change):
                self.reject(400, self.call, "/manifest", "POST", sample | change)
                self.reject(400, self.change, "install", manifest=sample | change)
        self.change("install", manifest=sample)
        for grants in (["summary.roundtables"], ["provider.studio"], ["page", "page"], ["*"], [[]]):
            with self.subTest(grants=grants):
                self.reject(400, self.grant, *grants)
        self.grant("page", "open.desk")
        self.reject(400, self.render, "page", url="http://localhost")
        self.reject(400, self.render, "request")
        self.reject(403, self.render, "navigate", target="https://example.invalid/")
        self.reject(403, self.call, "/audit", actor="viewer")
        self.reject(403, self.call, "/render", "POST", actor="viewer")
        self.reject(405, self.call, "/render")
        self.server.worker_only = True
        self.reject(403, self.call, "/render", "POST")
        self.read.assert_not_called()

    def test_old_gateway_cannot_manage_v2_and_schema1_stays_compatible(self):
        def legacy(action, **fields):
            revision = files.revision(self.state) + "." + self.call()["revision"]
            return bridge.put_config(self.server, {"revision": revision, "change": {
                "kind": "extension", "action": action, "id": ID, **fields,
            }}, environ={})
        self.reject(403, legacy, "install", manifest=example())
        self.change("install", manifest=example())
        self.reject(403, legacy, "authorize", digest=self.row()["digest"], grants=["page"])
        self.reject(403, legacy, "enable")
        self.reject(403, legacy, "uninstall")
        provider = {k: v for k, v in example(2).items() if k not in ("page", "widget")}
        provider["schema"] = 1
        self.reject(409, self.change, "update", manifest=provider)
        self.change("uninstall")
        legacy("install", manifest=provider)
        self.assertIn("template_revision", self.row())
        legacy("uninstall")

    def test_registry_metadata_has_no_executable_authority(self):
        selected = {"source": "npm", "name": "fixture", "version": "2.0.0"}
        package = {**selected, "dist": {"tarball": "https://invalid.example/test"},
                   "scripts": {"install": "ignored"}, "avalon": example(2)}
        self.read.side_effect = None
        self.read.return_value = package
        result = self.call("/discover", "POST", selected)
        self.assertEqual(result, {**selected, "manifest": example(2)})
        self.read.assert_called_once()
        self.assertNotIn(ID, {item["id"] for item in self.call()["items"]})
        self.read.return_value = package | {"avalon": example(2) | {"scripts": {"install": "ignored"}}}
        self.reject(400, self.call, "/discover", "POST", selected)

    def test_bounded_log_and_selective_template_projection(self):
        sample = example(2)
        sample["providers"].append({**sample["providers"][0], "id": "another"})
        with patch.object(extension_permissions, "AUDIT_LIMIT", 3):
            self.change("install", manifest=sample)
            self.grant("provider.another")
            self.assertEqual([p["id"] for p in self.row()["providers"]], ["another"])
            self.change("disable")
            self.assertFalse(self.row()["providers"])
            self.change("enable")
            self.grant()
            self.assertEqual([e["action"] for e in self.call("/audit")["events"]], ["authorize", "enable", "disable"])
            self.assertFalse(self.row()["providers"])

    def test_corrupt_receipt_and_changed_credentials_fail_closed(self):
        self.change("install", manifest=example())
        self.grant("page")
        self.credentials.return_value = ["local.team-check"]
        self.reject(400, self.render, "page")
        self.assertFalse(any(row["id"] == ID for row in self.call()["items"]))
        self.credentials.return_value = []
        path = self.state / "extensions" / "installed.json"
        receipt = json.loads(path.read_bytes())
        receipt[ID]["manifest"]["page"]["title"] = "replacement"
        path.write_bytes(files.encode_json(receipt))
        self.reject(409, self.call)

    def test_rotated_secret_in_old_or_current_page_cannot_prevent_revocation(self):
        original = example()
        original["page"]["intro"] = "prior-fixture-value"
        self.change("install", manifest=original)
        self.change("update", manifest=example(2))
        self.grant("page", "summary.members", "provider.studio")
        self.credentials.return_value = ["prior-fixture-value"]
        detail = self.render("review")
        self.assertTrue(detail["history_hidden"])
        self.assertIsNone(detail["previous"])
        self.assertIsNone(self.row()["previous_version"])
        self.assertNotIn("prior-fixture-value", str(detail))
        self.reject(400, self.change, "rollback", digest=self.row()["digest"])
        self.grant("page", "provider.studio")
        self.credentials.return_value = [example(2)["page"]["intro"]]
        restricted = self.row()
        self.assertTrue(restricted["restricted"])
        self.assertTrue(restricted["has_grants"])
        self.assertFalse(restricted["enabled"])
        self.assertFalse(restricted["providers"])
        self.assertNotIn("template_revision", restricted)
        self.reject(400, self.render, "page")
        self.reject(400, self.grant, "summary.members")
        self.grant()
        self.assertFalse(self.row()["has_grants"])
        self.credentials.return_value = []
        self.assertFalse(self.row()["grants"])

    def test_audit_write_failure_undoes_permission_change(self):
        self.change("install", manifest=example())
        saved = self.call()
        original = files.atomic_write_bytes
        def fail_audit(path, *args, **kwargs):
            if path.name == "audit.json":
                raise OSError("fixture")
            return original(path, *args, **kwargs)
        with patch.object(files, "atomic_write_bytes", side_effect=fail_audit):
            self.reject(500, self.grant, "page")
        self.assertEqual(self.call(), saved)
        self.reject(403, self.render, "page")
