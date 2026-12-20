"""Verify a synthetic v1 binding against a fresh real Codex session and an in-process relay."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from contextlib import closing
from types import SimpleNamespace

from desk import codex_reader
from desk.magpie_binding import candidate_for
from desk.store import Store, timestamp
from desk.worker import Catalog, Journal, VersionAdapter, Worker
from probes.windows import prepare

ROOT = Path(__file__).resolve().parents[1]


def synthetic_binding(directory, session):
    project = str(directory.resolve())
    name = hashlib.sha256(project.encode()).hexdigest()[:40] + ".json"
    record = directory.parent / name
    record.write_text(
        json.dumps(
            {
                "version": 1,
                "linkedRoot": project,
                "generation": 1,
                "pending": None,
                "nativeThreadId": session,
                "active": {
                    "generation": 1,
                    "taskId": "fixture.closed",
                    "url": "https://chatgpt.com/c/synthetic-probe",
                },
                "checkpoint": {"taskId": "fixture.closed", "protocolState": "DONE", "waitingFor": "none"},
            }
        )
    )
    return record


class LocalWorkerClient:
    def __init__(self, store):
        self.store = store

    def call(self, path, data=None):
        return self.store.handle("test-agent", "GET" if data is None else "POST", path, data)


def check():
    os.umask(0o077)
    with tempfile.TemporaryDirectory(prefix="relaydesk-native-v02-") as temp:
        work = Path(temp)
        project = work / "test-project"
        project.mkdir()
        subprocess.run(["git", "init", "-q", str(project)], check=True)
        fixture = project / "relay-fixture.json"
        shutil.copyfile(ROOT / "fixtures/sample/relay-fixture.json", fixture)
        version = json.loads(fixture.read_text())["version"]
        session, mode = codex_reader.read_version(project, None, version)
        assert mode == "new"
        print("seed=new_native_session", flush=True)
        binding = synthetic_binding(project, session)
        assert candidate_for(project, binding) == session
        catalog = work / "catalog.json"
        prepare(
            SimpleNamespace(
                project=project,
                magpie_binding=True,
                magpie_record=binding,
                catalog=catalog,
                scope="demo",
                alias="relay-sample",
                session=None,
                session_file=None,
                seed_if_none=False,
            )
        )
        assert json.loads(catalog.read_text())["baseline"] == "magpie"
        identities = {
            "owner": {"role": "user", "scopes": ["demo"]},
            "test-agent": {"role": "agent", "scopes": ["demo"]},
        }
        store = Store(work / "relay.sqlite", identities)
        thread = store.handle(
            "owner",
            "POST",
            "/api/threads",
            {"key": "probe.thread", "scope": "demo", "title": "原生续接验收"},
        )["id"]
        task = store.handle(
            "owner",
            "POST",
            "/api/threads/" + thread + "/tasks",
            {
                "key": "probe.version",
                "target": "test-agent",
                "goal": "读取测试项目版本",
                "hint": "relay-sample",
                "context": "",
                "acceptance": "返回版本及校验摘要",
                "action": "inspect",
                "version": "v1",
            },
        )["id"]
        journal = Journal(work / "worker.sqlite", "test-agent", "in-process")
        with closing(journal.db):
            worker = Worker(
                LocalWorkerClient(store),
                "test-agent",
                Catalog(catalog),
                journal,
                VersionAdapter("windows-check"),
            )
            assert worker.once()
            snapshot = store.handle("owner", "GET", "/api/threads/" + thread)
            receipt = next(
                m for m in snapshot["messages"] if m["kind"] == "succeeded" and m["task_id"] == task
            )
            proof = journal.db.execute(
                "SELECT * FROM native_turn_proofs WHERE task_id=?", (task,)
            ).fetchone()
            observed = journal.db.execute("SELECT * FROM native_checks WHERE task_id=?", (task,)).fetchone()
            if proof["blocker"]:
                raise codex_reader.CodexReadError(proof["blocker"])
            assert (
                receipt["details"]["session_mode"] == "resume"
                and observed["candidate"] == observed["returned"] == session
            )
            assert proof["verified_turn"] and proof["version"] == version
            # Independent of the worker matcher: load the saved native turn again in a new app-server process.
            raw = codex_reader._rpc(
                project,
                "thread/turns/list",
                {"threadId": session, "sortDirection": "desc", "limit": 4, "itemsView": "full"},
            )
            turn = next(t for t in raw["result"]["data"] if t["id"] == proof["verified_turn"])
            assert turn["status"] == "completed"
            finals = [
                i
                for i in turn["items"]
                if i.get("type") == "agentMessage" and i.get("phase") in (None, "final_answer")
            ]
            reply = json.loads(finals[-1]["text"])
            assert reply == {"version": version, "relay_marker": proof["marker"]}
            public = json.dumps(snapshot, ensure_ascii=False)
            assert all(
                value not in public
                for value in (session, proof["verified_turn"], proof["marker"], str(project))
            )
            print(
                json.dumps(
                    {
                        "utc": timestamp(),
                        "source": "synthetic Magpie v1 record / real Linux Codex",
                        "task_id": task,
                        "public_receipt_id": receipt["id"],
                        "same_native_session": True,
                        "persisted_status": turn["status"],
                        "version": reply["version"],
                        "marker_sha256": hashlib.sha256(reply["relay_marker"].encode()).hexdigest(),
                        "native_ids_absent_from_post": True,
                        "same_thread_delivery": True,
                    },
                    ensure_ascii=False,
                )
            )


if __name__ == "__main__":
    try:
        check()
    except (codex_reader.CodexReadError, codex_reader.CodexOutcomeUnknown) as error:
        raise SystemExit(f"{timestamp()} 未证实：{error}") from None
