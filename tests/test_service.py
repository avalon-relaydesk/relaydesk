from argparse import Namespace
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import uuid
from unittest.mock import patch

from desk.runtime import OwnerBusy, worker_owner
from desk.service import components, quote_systemd, release_worker, render_unit
from desk.store import Fault, Store


class ServiceTests(unittest.TestCase):
    def test_event_wake_requires_an_explicit_handoff_route_and_survives_install(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            catalog = state / "projects.json"
            catalog.write_text('{"projects":[]}', encoding="utf-8")
            args = Namespace(state=state, catalog=catalog, port=8765, pair=True, worker=[],
                             feishu_config=None, worker_catalog=[], wake_handoff_chat=True)
            with self.assertRaisesRegex(ValueError, "交接监听"):
                components(args)
            post = str(uuid.uuid4())
            args.handoff_listener = [("backend", "codex-peer", post, catalog)]
            watcher = components(args)["handoff-backend-codex-peer-" + post]
            self.assertIn("--wake-chat", watcher)
            self.assertNotIn("--open-chat", watcher)
            self.assertIn('"--wake-handoff-chat"', render_unit(args))

    def test_paired_mailbox_has_a_distinct_home_and_keeps_owner_secrets_outside(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = root / "state"
            box = root / "dot"
            home = state / "cloud-devices/dot"
            (home / "connection").mkdir(parents=True)
            (home / "connection/ca.pem").touch()
            (home / "device.json").touch()
            args = Namespace(state=state, catalog=root / "catalog.json", port=8765, pair=True,
                             worker=[], feishu_config=None, worker_catalog=[], cloud_mailbox=[("dot", box)])
            cmd = components(args)["mailbox-dot"]
            self.assertEqual(cmd[cmd.index("--expect-agent") + 1], "dot")
            self.assertEqual(cmd[cmd.index("--home") + 1], str(home))
            self.assertIn(quote_systemd(f"dot={box}"), render_unit(args))
            args.cloud_mailbox = [("dot", state)]
            with self.assertRaises(ValueError):
                components(args)

    def test_two_remote_journals_and_legacy_cannot_take_over_an_owned_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            members = {name: {"role": "agent", "scopes": ["demo"]} for name in ("expert", "backend")}
            members["owner"] = {"role": "user", "scopes": ["demo"]}
            relay = Store(state / "central.sqlite", members)
            thread = relay.handle("owner", "POST", "/api/threads", dict(key="t", scope="demo", title="审查"))["id"]
            job = relay.handle("owner", "POST", f"/api/threads/{thread}/tasks", dict(key="j", target="expert",
                               goal="核查", hint="sample", acceptance="回复", action="inspect", version="v1"))["id"]
            route = f"/api/tasks/{job}/claim"
            original = relay.handle("expert", "POST", route)["task"]
            def claim(instance, route):
                try:
                    relay.handle("expert", "POST", route, {"instance": instance})
                except Fault as error:
                    return error.status
                return 200
            instances = [str(uuid.uuid4()), str(uuid.uuid4())]
            self.assertEqual(claim(instances[0], route), 409)
            with self.assertRaises(OwnerBusy):
                release_worker(state, "expert")
            relay.handle("expert", "POST", f"/api/tasks/{job}/events",
                         dict(lease=original["lease"], key="done", text="结束旧任务", status="failed"))
            with ThreadPoolExecutor(max_workers=2) as pool:
                outcomes = list(pool.map(claim, instances, [route, "/api/claim"]))
            self.assertCountEqual(outcomes, [200, 403])
            winner = instances[outcomes.index(200)]
            loser = instances[outcomes.index(403)]
            reopened = Store(state / "central.sqlite", members)
            for path in (route, "/api/claim"):
                self.assertIsNone(reopened.handle("expert", "POST", path, {"instance": winner})["task"])
                for payload in ({}, {"instance": loser}):
                    with self.assertRaises(Fault) as caught:
                        reopened.handle("expert", "POST", path, payload)
                    self.assertEqual(caught.exception.status, 403)
            self.assertIsNone(reopened.handle("backend", "POST", "/api/claim", {"instance": loser})["task"])
            self.assertTrue(release_worker(state, "expert"))
            self.assertEqual(claim(loser, route), 200)
            self.assertEqual(claim(winner, route), 403)

    def test_guard_covers_another_journal_endpoint_alias_and_rotated_token(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(
                os.environ, {"XDG_STATE_HOME": directory, "LOCALAPPDATA": directory}):
            with worker_owner("backend", "https://relay", "test-one"):
                for args in (("backend", "https://other-url", "test-one"),
                             ("backend", "https://relay", "rotated")):
                    with self.assertRaises(OwnerBusy), worker_owner(*args):
                        self.fail("a second owner entered")
                with worker_owner("expert", "https://relay", "test-two"):
                    pass
            with worker_owner("backend", "https://relay", "rotated"):
                pass

    def test_process_death_releases_guard(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(
                os.environ, {"XDG_STATE_HOME": directory, "LOCALAPPDATA": directory}):
            script = ("from desk.runtime import worker_owner\n"
                      "import os, sys\nwith worker_owner('expert','endpoint','secret'):\n"
                      " print('acquired', flush=True)\n sys.stdin.read(1)\n os._exit(17)\n")
            with subprocess.Popen([sys.executable, "-c", script], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, text=True) as proc:
                try:
                    self.assertEqual(proc.stdout.readline().strip(), "acquired")
                    with self.assertRaises(OwnerBusy), worker_owner("expert", "endpoint", "secret"):
                        self.fail("acquired while active")
                finally:
                    if os.name == "nt":
                        # A Windows venv launcher can have a different PID from the interpreter.
                        # Force the actual lock owner to exit without unwinding context managers.
                        proc.stdin.close()
                        self.assertEqual(proc.wait(timeout=10), 17)
                    else:
                        proc.kill()
                        proc.wait()
            with worker_owner("expert", "endpoint", "secret"):
                pass

    def test_mobile_receives_distinct_local_relay_and_mcp_ports(self):
        from desk.mobile import main as mobile_main

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            args = Namespace(state=root, catalog=root / "catalog", port=19001, pair=False, feishu_config=None,
                             worker=[], worker_catalog=[], mobile_config=root / "mobile.json", mcp_http_port=19075)
            command = components(args)["mobile"]
            with patch.object(sys, "argv", command[command.index("desk.mobile"):]), \
                 patch("desk.mobile.MobileRelay") as factory, patch("builtins.print"):
                mobile_main()
            relay = factory.return_value.__enter__.return_value
            self.assertEqual(relay.local_relay_port, args.port)
            self.assertEqual(relay.mcp_http_port, args.mcp_http_port)

    def test_unit_reproduces_service_choices_without_secrets(self):
        args = Namespace(state=Path("/state data/10%"), catalog=Path("/choices/$catalog"), port=9000,
                         pair=True, feishu_config=Path("/local/file"), worker=["backend=codex", "expert=hermes"],
                         worker_catalog=[("expert", Path("/private/catalog.json"))])
        programs = components(args)
        self.assertEqual(set(programs), {"backend", "expert", "feishu", "pair"})
        self.assertIn(str(args.state / "backend.sqlite"), programs["backend"])
        self.assertIn(str(args.state / "expert-check.sqlite"), programs["expert"])
        expert_cat = Path("/private/catalog.json")
        self.assertIn(str(expert_cat), programs["expert"])
        self.assertNotIn(str(expert_cat), programs["backend"])
        unit = render_unit(args)
        self.assertIn(quote_systemd(str(args.state)), unit)
        self.assertIn(quote_systemd(str(args.catalog), expand_env=True), unit)
        self.assertIn('KillMode=control-group', unit)
        self.assertIn('"--pair"', unit)
        self.assertIn(f'"--worker-catalog" {quote_systemd(f"expert={expert_cat}")}', unit)
        args.mobile_config = Path("/private/mobile.json")
        args.model_gateway_config = Path("/private/models.json")
        args.model_gateway_port = 9200
        self.assertIn(str(args.mobile_config), components(args)["mobile"])
        self.assertIn("9200", components(args)["model-gateway"])
        self.assertIn(f'"--mobile-config" {quote_systemd(str(args.mobile_config))}', render_unit(args))
        self.assertIn('"--model-gateway-port" "9200"', render_unit(args))
        args.model_gateway_port = args.port
        with self.assertRaisesRegex(ValueError, "独立"):
            components(args)
        args.model_gateway_port = 9200
        args.worker = ["backend=fixture", "backend=codex"]
        with self.assertRaises(ValueError):
            components(args)
