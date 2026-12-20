from contextlib import closing
import gc
import json
import os
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from dataclasses import replace
import tempfile
import threading
import unittest
from unittest.mock import patch
import uuid

from desk import codex_reader
from desk.store import Store
from desk.worker import Catalog, Client, Journal, VersionAdapter, Worker, read_manifest
from probes.windows import inspect_evidence, native_observation, prepare, ProbeError, SIDEBAR, sidebar_message


class WindowsAcceptanceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.addCleanup(gc.collect)
        self.root = Path(temp.name)
        self.project = self.root / "只读 测试项目"
        self.project.mkdir()
        (self.project / "relay-fixture.json").write_text('{"name":"relay-sample","version":"0.1.0"}')
        self.catalog_path = self.root / "private-catalog.json"
        self.args = SimpleNamespace(project=self.project, catalog=self.catalog_path, scope="windows-lan",
                                    alias="relay-sample", session=None, session_file=None, seed_if_none=False)
        self.baseline = str(uuid.uuid4())
        self.agent = "frontend-lan"
        self.url = "https://192.0.2.23:8766"

    def candidate(self, directory, identifier=None, **fields):
        return {"id": identifier or str(uuid.uuid4()), "cwd": str(directory), "status": {"type": "idle"}} | fields

    def test_utf8_bom_and_crlf_fixture_normalize_on_windows(self):
        (self.project / "relay-fixture.json").write_bytes(
            b'\xef\xbb\xbf{\r\n"name":"relay-sample",\r\n"version":"0.1.0"\r\n}\r\n')
        self.assertEqual(read_manifest(self.project), ("relay-sample", "0.1.0"))

    def test_discovery_restricts_project_excludes_active_and_refuses_ambiguity(self):
        item = self.candidate(self.project, self.baseline)
        with patch("desk.codex_reader._rpc") as rpc:
            rpc.return_value = {"result": {"data": [item, self.candidate(self.project, status={"type":"active"})]}}
            self.assertEqual(codex_reader.discover_test_session(self.project), (self.baseline, "discovered"))
            _, method, params = rpc.call_args.args
            self.assertEqual((method, params["cwd"]), ("thread/list", str(self.project.resolve())))
            rpc.return_value = {"result": {"data": [item], "nextCursor": "next"}}
            self.assertEqual(codex_reader.discover_test_session(self.project), (None, "ambiguous"))
            rpc.return_value = {"result": {"data": [self.candidate(self.root)]}}
            with self.assertRaises(codex_reader.CodexReadError):
                codex_reader.discover_test_session(self.project)

    def test_prepare_keeps_seed_distinct_and_does_not_repeat_native_turn(self):
        self.args.seed_if_none = True
        with patch("desk.codex_reader.discover_test_session", return_value=(None, "none")), \
             patch("desk.codex_reader.read_version", return_value=(self.baseline, "new")) as turn:
            prepare(self.args)
            prepare(self.args)
            self.assertEqual(turn.call_count, 1)
        stored = json.loads(self.catalog_path.read_text())
        self.assertEqual(stored["baseline"], "seeded")
        self.assertEqual(stored["projects"][0]["codex_session"], self.baseline)

    def run_worker(self, failure=None):
        with patch("desk.codex_reader.discover_test_session", return_value=(self.baseline, "discovered")):
            prepare(self.args)
        people = {"owner": dict(role="user", scopes=["windows-lan"]),
                  self.agent: dict(role="agent", scopes=["windows-lan"])}
        store = Store(self.root / "central", people)
        actor = self.agent

        class LocalRelay:
            def call(self, route, data=None):
                return store.handle(actor, "POST" if data is not None else "GET", route, data)

        thread = store.handle("owner", "POST", "/api/threads", {
            "title":"验收", "scope":"windows-lan", "key":"thread"})["id"]
        route = "/api/threads/" + thread
        task = store.handle("owner", "POST", route + "/tasks", dict(
            target=self.agent, goal="读取测试项目版本", hint="relay-sample", context="只读版本核验",
            acceptance="返回版本及校验摘要", action="inspect", version="v1", key="task"))["id"]
        file = self.root / "private.sqlite"
        journal = Journal(file, self.agent, self.url)
        self.addCleanup(journal.db.close)
        worker = Worker(LocalRelay(), self.agent, Catalog(self.catalog_path), journal, VersionAdapter("windows-check"))
        with patch("desk.codex_reader.session_belongs_to", return_value=True), \
             patch("desk.codex_reader.read_version", return_value=(self.baseline, "resume"), side_effect=failure) as turn:
            self.assertTrue(worker.once())
            self.assertFalse(worker.once())
            self.assertEqual(turn.call_count, 1)
        snapshot = store.handle(self.agent, "GET", route)
        self.assertNotIn(self.baseline, json.dumps(snapshot))
        return snapshot, file, task

    def test_verified_ids_and_exact_artifact_without_exporting_native_id(self):
        snapshot, file, task = self.run_worker()
        result = inspect_evidence(snapshot, file, task, self.agent, self.url)
        self.assertTrue(result["same"])
        self.assertTrue(result["accepted"])
        self.assertTrue(result["returned"])
        self.assertIsNotNone(result["artifact"])
        self.assertFalse(result["peer"])
        snapshot["messages"][-1]["ingress"] = "lan-peer"
        self.assertFalse(inspect_evidence(snapshot, file, task, self.agent, self.url)["peer"])
        for msg in snapshot["messages"]:
            if msg["kind"] == "accepted":
                msg["ingress"] = "lan-peer"
        self.assertTrue(inspect_evidence(snapshot, file, task, self.agent, self.url)["peer"])
        snapshot["messages"][-1]["parent_id"] = None
        self.assertIsNone(inspect_evidence(snapshot, file, task, self.agent, self.url)["artifact"])
        with self.assertRaises(ValueError):
            inspect_evidence(snapshot, file, task, self.agent, self.url + "2")

    def test_unknown_native_turn_still_delivers_separate_verified_read(self):
        snapshot, file, task = self.run_worker(codex_reader.CodexOutcomeUnknown("Codex 调用中断"))
        result = inspect_evidence(snapshot, file, task, self.agent, self.url)
        self.assertFalse(result["same"])
        self.assertFalse(result["native_completed"])
        self.assertTrue(result["artifact"])
        details = snapshot["messages"][-1]["details"]
        self.assertIn("受阻", details["blockers"])
        self.assertEqual(details["session"], "")
        self.assertEqual(details["session_mode"], "unverified")

    def test_ambiguous_preparation_does_not_invoke_native_executable(self):
        row = dict(scope="windows-lan", alias="relay-sample", path=str(self.project))
        self.catalog_path.write_text(json.dumps(dict(baseline="ambiguous", projects=[row])))
        project = Catalog(self.catalog_path).projects[0]
        journal = Journal(self.root / "ambiguous.sqlite", self.agent, self.url)
        self.addCleanup(journal.db.close)
        job = journal.plan({"id": "sample", "scope": "windows-lan", "thread_id": "sample"}, project, "windows-check")
        with patch("desk.codex_reader.read_version", side_effect=AssertionError("new model turn")):
            result = VersionAdapter("windows-check").inspect(project, job, journal.db)
        self.assertEqual(result["status"], "succeeded")
        self.assertIn("多个候选", result["details"]["blockers"])

    def test_claim_proof_survives_missing_delivery_but_requires_its_dispatch(self):
        snapshot, file, task = self.run_worker()
        snapshot["messages"] = [m for m in snapshot["messages"] if m["kind"] in ("accepted", "dispatch")]
        accepted = next(m for m in snapshot["messages"] if m["kind"] == "accepted")
        accepted["ingress"] = "lan-peer"
        evidence = inspect_evidence(snapshot, file, task, self.agent, self.url)
        self.assertTrue(evidence["claim_peer"])
        self.assertFalse(evidence["returned"])
        self.assertFalse(evidence["artifact"])
        accepted["parent_id"] = "other-dispatch"
        self.assertFalse(inspect_evidence(snapshot, file, task, self.agent, self.url)["claim_peer"])

    def test_native_readback_only_matches_completed_assistant_final_not_operator_or_old_turn(self):
        marker, version, turn_id = "a" * 32, "0.1.0", str(uuid.uuid4())
        item = {"type": "agentMessage", "phase": "final_answer",
                "text": json.dumps({"version": version, "relay_marker": marker})}
        turn = {"status": "completed", "items": [item], "id": turn_id}
        with patch("desk.codex_reader._rpc") as rpc:
            rpc.return_value = {"result": {"data": [turn]}}
            get = lambda: codex_reader.persisted_result_turn(self.project, self.baseline, version, marker)
            self.assertEqual(get(), turn_id)
            rpc.assert_called_with(self.project, "thread/turns/list", {
                "threadId": self.baseline, "sortDirection": "desc", "limit": 1, "itemsView": "full"})
            for wrong in [item | {"type": "userMessage"}, item | {"phase": "partial_answer"},
                          item | {"phase": "commentary"}, item | {"text": json.dumps({"version": version})},
                          item | {"text": json.dumps({"version": "0.2.0", "relay_marker": marker})},
                          item | {"text": json.dumps({"version": version, "relay_marker": "b" * 32})}]:
                turn["items"] = [wrong]
                self.assertIsNone(get())
            turn.update(items=[item], status="inProgress")
            self.assertIsNone(get())

    def test_readback_caches_matched_turn_and_legacy_receipts_stay_unverified(self):
        snapshot, file, task = self.run_worker()
        project = Catalog(self.catalog_path).projects[0]
        real_turn = str(uuid.uuid4())
        with patch("desk.codex_reader.persisted_result_turn", return_value=real_turn) as read, \
             patch("desk.codex_reader.read_version", side_effect=AssertionError("never replay a model turn")):
            first = native_observation(file, task, snapshot["id"], project)
            second = native_observation(file, task, snapshot["id"], project)
        read.assert_called_once_with(project.path, self.baseline, "0.1.0", first["marker"])
        self.assertEqual(first, second)
        self.assertEqual(first["turn"], real_turn)
        self.assertEqual(first["original"], first["returned"])
        self.assertNotIn(first["marker"], json.dumps(snapshot))
        with closing(sqlite3.connect(file)) as db, db:
            db.execute("DROP TABLE native_turn_proofs")
        with patch("desk.codex_reader._rpc", side_effect=AssertionError("legacy data has no challenge")):
            self.assertFalse(native_observation(file, task, snapshot["id"], project)["turn"])
        self.assertTrue(inspect_evidence(snapshot, file, task, self.agent, self.url)["same"])

    def test_uncertain_native_launch_can_only_reconcile_its_preselected_thread(self):
        snapshot, file, task = self.run_worker(codex_reader.CodexOutcomeUnknown("本机中断"))
        with patch("desk.codex_reader.persisted_result_turn", return_value=str(uuid.uuid4())) as read:
            proof = native_observation(file, task, snapshot["id"], Catalog(self.catalog_path).projects[0])
        self.assertEqual(proof["original"], proof["returned"])
        self.assertEqual(read.call_args.args[1], self.baseline)
        self.assertTrue(proof["turn"])

    def test_ui_observation_needs_both_values_actually_seen_on_windows(self):
        proof = dict(original=self.baseline, returned=self.baseline, marker="a" * 32)
        file = self.root / "private-gui-observation.json"
        record = {"thread_id": "codex://threads/" + self.baseline, "relay_marker": proof["marker"]}
        for variant in (record | {"thread_id": str(uuid.uuid4())}, record | {"relay_marker": "wrong"}):
            file.write_text(json.dumps(variant))
            self.assertIn("未核实", sidebar_message("visible", file, proof, True))
        file.write_text(json.dumps(record))
        self.assertIn("未核实", sidebar_message("visible", file, proof, False))
        self.assertEqual(sidebar_message("visible", file, proof, True), SIDEBAR["visible"])
        self.assertNotIn(self.baseline, SIDEBAR["visible"])
        self.assertNotIn(proof["marker"], SIDEBAR["visible"])

    def test_explicit_magpie_check_never_seeds_when_binding_is_unavailable(self):
        from desk.magpie_binding import BindingUnavailable
        self.args.magpie_binding = self.args.seed_if_none = True
        with patch("desk.magpie_binding.candidate_for", side_effect=BindingUnavailable("缺少本机测试绑定")), \
             patch("desk.codex_reader.discover_test_session", side_effect=AssertionError("may not discover")), \
             patch("desk.codex_reader.read_version", side_effect=AssertionError("may not seed")):
            prepare(self.args)
            self.assertEqual(Catalog(self.catalog_path).projects[0].baseline, "magpie_blocked")
            project = Catalog(self.catalog_path).projects[0]
            journal = Journal(self.root / "blocked.sqlite", self.agent, self.url)
            self.addCleanup(journal.db.close)
            job = journal.plan({"id": "sample", "scope": "windows-lan", "thread_id": "sample"}, project, "windows-check")
            result = VersionAdapter("windows-check").inspect(project, job, journal.db)
        self.assertEqual(result["status"], "succeeded")
        self.assertIn("Magpie", result["details"]["blockers"])

    def test_locked_baseline_cannot_be_relabelled_as_magpie(self):
        with patch("desk.codex_reader.discover_test_session", return_value=(self.baseline, "discovered")):
            prepare(self.args)
        original = self.catalog_path.read_bytes()
        self.args.magpie_binding = True
        with self.assertRaises(ProbeError):
            prepare(self.args)
        self.assertEqual(original, self.catalog_path.read_bytes())

    def test_known_session_status_and_bounded_pagination(self):
        thread = self.candidate(self.project, self.baseline)
        with patch("desk.codex_reader._rpc", return_value={"result": {"thread": thread}}):
            for bad in (None, {}, {"type": "systemError"}, {"type": "active"}, {"type": "unknown"}):
                thread["status"] = bad
                with self.assertRaises(codex_reader.CodexReadError):
                    codex_reader.session_belongs_to(self.project, self.baseline)
            thread["status"] = {"type": "notLoaded"}
            self.assertTrue(codex_reader.session_belongs_to(self.project, self.baseline))
        marker, turn_id = "c" * 32, str(uuid.uuid4())
        match = {"id": turn_id, "status": "completed", "items": [{"type": "agentMessage",
                 "text": json.dumps({"version": "0.1.0", "relay_marker": marker})}]}
        with patch("desk.codex_reader._rpc", side_effect=[
                {"result": {"data": [], "nextCursor": "next"}}, {"result": {"data": [match]}}]) as rpc:
            self.assertEqual(codex_reader.persisted_result_turn(self.project, self.baseline, "0.1.0", marker), turn_id)
            self.assertEqual(rpc.call_args.args[-1]["cursor"], "next")
        with patch("desk.codex_reader._rpc", side_effect=[
                {"result": {"data": [], "nextCursor": str(i)}} for i in range(4)]) as rpc:
            self.assertIsNone(codex_reader.persisted_result_turn(self.project, self.baseline, "0.1.0", marker))
            self.assertEqual(rpc.call_count, 3)

    def test_concurrent_prepare_reserves_before_first_model_call(self):
        self.args.seed_if_none = True
        entered, finish = threading.Event(), threading.Event()

        def seed(*_):
            entered.set()
            if not finish.wait(4):
                raise AssertionError("unexpected wait")
            return self.baseline, "new"

        with patch("desk.codex_reader.discover_test_session", return_value=(None, "none")), \
             patch("desk.codex_reader.read_version", side_effect=seed) as turn:
            thread = threading.Thread(target=prepare, args=(self.args,))
            thread.start()
            try:
                self.assertTrue(entered.wait(4))
                with self.assertRaises(ProbeError):
                    prepare(self.args)
            finally:
                finish.set()
                thread.join(4)
            prepare(self.args)
            turn.assert_called_once()
        self.assertEqual(Catalog(self.catalog_path).projects[0].codex_session, self.baseline)

    def test_interrupted_prepare_preserves_guard_until_operator_reconciles(self):
        self.args.seed_if_none = True
        with patch("desk.codex_reader.discover_test_session", return_value=(None, "none")), \
             patch("desk.codex_reader.read_version", side_effect=KeyboardInterrupt) as run:
            with self.assertRaises(KeyboardInterrupt):
                prepare(self.args)
            with self.assertRaises(ProbeError):
                prepare(self.args)
            run.assert_called_once()
        self.assertFalse(self.catalog_path.exists())

    def test_local_baseline_evidence_survives_wrong_catalog_label(self):
        snapshot, file, task = self.run_worker()
        project = replace(Catalog(self.catalog_path).projects[0], baseline="magpie")
        with patch("desk.codex_reader.persisted_result_turn", return_value=str(uuid.uuid4())):
            result = native_observation(file, task, snapshot["id"], project)
        self.assertEqual(result["baseline"], "discovered")
        running = next(m for m in snapshot["messages"] if m["kind"] == "running")
        self.assertNotIn("新建", running["text"])
        self.assertEqual(running["details"]["session_mode"], "unverified")

    def test_old_provider_never_overrides_the_bound_project_or_a_blocked_baseline(self):
        with patch("desk.magpie_binding.candidate_for", return_value=self.baseline), \
             patch("desk.codex_reader.session_belongs_to", return_value=True):
            self.args.magpie_binding = True
            prepare(self.args)
        project = Catalog(self.catalog_path).projects[0]
        journal = Journal(self.root / "provider.sqlite", self.agent, self.url)
        self.addCleanup(journal.db.close)
        adapter = VersionAdapter("windows-check")
        job = journal.plan({"id": "first", "thread_id": "thread", "scope": "windows-lan"}, project, adapter.name)
        old = str(uuid.uuid4())
        with journal.db:
            journal.db.execute("UPDATE sessions SET provider_id=? WHERE id=?", (old, job["session"]))
        for baseline in ("magpie_blocked", "ambiguous", "blocked", "no_idle"):
            blocked = replace(project, baseline=baseline)
            job = journal.plan({"id": baseline, "thread_id": "thread", "scope": "windows-lan"}, blocked, adapter.name)
            with patch("desk.codex_reader.read_version", side_effect=AssertionError("unexpected new turn")):
                self.assertEqual(adapter.inspect(blocked, job, journal.db)["details"]["session_mode"], "unverified")
        with patch("desk.magpie_binding.candidate_for", return_value=self.baseline), \
             patch("desk.codex_reader.session_belongs_to", return_value=True) as check, \
             patch("desk.codex_reader.persisted_result_turn", return_value=str(uuid.uuid4())) as persisted, \
             patch("desk.codex_reader.read_version", return_value=(self.baseline, "resume")) as run:
            job = journal.plan({"id": "last", "thread_id": "thread", "scope": "windows-lan"}, project, adapter.name)
            result = adapter.inspect(project, job, journal.db)
        check.assert_called_once_with(self.project, self.baseline)
        self.assertEqual(run.call_args.args[1], self.baseline)
        self.assertTrue(run.call_args.kwargs["require_resume"])
        persisted.assert_called_once_with(self.project, self.baseline, "0.1.0", run.call_args.kwargs["marker"])
        self.assertEqual(result["details"]["session_mode"], "resume")
        self.assertTrue(journal.db.execute("SELECT 1 FROM sessions WHERE provider_id=?", (old,)).fetchone())

    def test_native_npm_shim_resolves_as_argv_without_a_command_shell(self):
        npm = self.root / "npm path"
        script = npm / "node_modules/@openai/codex/bin/codex.js"
        script.parent.mkdir(parents=True)
        script.touch()
        installs = {"codex.cmd": str(npm / "codex.cmd"), "node.exe": str(npm / "node.exe")}
        # The absence check must not discover the developer's Store or AppData installation.
        with patch("desk.codex_reader.shutil.which", side_effect=installs.get), \
             patch.dict(codex_reader.os.environ, APPDATA="", LOCALAPPDATA="", USERPROFILE=""), \
             patch.object(codex_reader, "windows_msix_codex_dirs", return_value=[], create=True) as store:
            self.assertEqual(codex_reader._windows_codex_command(), [installs["node.exe"], str(script)])
            script.unlink()
            with self.assertRaises(codex_reader.CodexReadError):
                codex_reader._windows_codex_command()
            if store.called:
                fallback = self.root / "simulated Store"
                fallback.mkdir()
                (fallback / "codex.exe").touch()
                store.return_value = [fallback]
                self.assertEqual(codex_reader._windows_codex_command(), [str(fallback / "codex.exe")])
            installs["codex.exe"] = str(npm / "codex.exe")
            self.assertEqual(codex_reader._windows_codex_command(), [installs["codex.exe"]])

    def test_pinned_ca_never_downgrades_or_allows_plain_lan(self):
        with self.assertRaises(ValueError):
            Client("http://127.0.0.1:8766", "test", self.root / "absent.pem")
        with self.assertRaises(ValueError):
            Client("http://192.0.2.23:8766", "test")
        with self.assertRaises(FileNotFoundError):
            Client(self.url, "test", self.root / "absent.pem")
