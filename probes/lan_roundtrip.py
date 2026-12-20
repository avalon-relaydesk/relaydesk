"""Rehearse one independent TLS ticket on Linux. The actual Windows queue is never used."""
import argparse
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import threading

from desk.enrollment import prepare
from desk.codex_reader import read_version
from desk.lan import LanRelay
from desk.worker import Client, Journal, RemoteError

ROOT = Path(__file__).resolve().parents[1]


def prepare_magpie(checkout, project, tmp):
    upstream = checkout / "skills/magpie-codex-collab/chat-session.mjs"
    source = upstream.read_bytes()
    # Execute only the audited stand-alone module from upstream bc5e67c.
    if hashlib.sha256(source).hexdigest() != "513992935b149a1e41a968abb05e95c99aab2011d484eb33441191c3c05c9f8c":
        raise ValueError("上游 Magpie 模块与已核对的版本不符")
    module = tmp / "chat-session.mjs"
    module.write_bytes(source)
    expected = json.loads((project / "relay-fixture.json").read_text())["version"]
    thread, mode = read_version(project, None, expected)
    assert mode == "new"
    folder = tmp / "test-bindings"
    subprocess.run(["node", ROOT / "probes/magpie_fixture.mjs", module, project, folder],
                   input=thread, text=True, check=True, timeout=20)
    return str(folder)


def run(address, cidr, native, magpie_checkout=None):
    with tempfile.TemporaryDirectory(prefix="relaydesk-private-control-") as stage:
        tmp = Path(stage)
        state, project = tmp / "relay", tmp / "test-checkout"
        project.mkdir()
        subprocess.run(["git", "init", "-q", str(project)], check=True)
        shutil.copyfile(ROOT / "fixtures/sample/relay-fixture.json", project / "relay-fixture.json")
        env = dict(os.environ)
        selection = "--seed-if-none"
        if magpie_checkout:
            env["MAGPIE_CHAT_SESSION_DIR"] = prepare_magpie(magpie_checkout, project, tmp)
            selection = "--magpie-binding"
        with socket.socket() as reservation:
            reservation.bind((address, 0))
            port = reservation.getsockname()[1]
        grant = prepare(state, address, cidr, port)
        assert prepare(state, address, cidr, port)["task"] == grant["task"]
        pickup = state / "windows-lan/pickup"
        ca, credential = pickup / "ca.pem", pickup / "frontend.token"
        url = grant["url"]
        if not native:
            env["RELAY_CODEX_EXE"] = str(tmp / "intentionally-unavailable")
        def cli(*args):
            subprocess.run([sys.executable, "-m", *map(str, args)], check=True, cwd=ROOT, env=env,
                           stdin=subprocess.DEVNULL, timeout=240)
        with LanRelay(state) as relay:
            relay.allowed_network = ipaddress.ip_network(address + "/32")
            serving = threading.Thread(target=relay.serve_forever, daemon=True)
            serving.start()
            try:
                catalog, journal = tmp / "catalog.json", tmp / "worker.sqlite"
                cli("probes.windows", "prepare", "--project", project, "--catalog", catalog, selection)
                args = ["--ca-file", ca, "--agent", grant["agent"], "--url", url,
                        "--token-file", credential, "--catalog", catalog, "--journal", journal]
                cli("desk.worker", *args, "--adapter", "windows-check", "--once")
                cli("probes.windows", "report", *args, "--thread", grant["thread"], "--task", grant["task"],
                    "--sidebar", "unverified", "--post")
                client = Client(url, credential.read_text().strip(), ca)
                thread = client.call("/api/threads/" + grant["thread"])
                task, = thread["tasks"]
                result = next(m for m in thread["messages"] if m["kind"] == "succeeded")
                assert task["id"] == grant["task"] and result["actor"] == grant["agent"]
                assert result["ingress"] == "relay-self"
                assert result["details"]["artifact"].startswith("sha256:") and "0.1.0" in result["text"]
                if native:
                    assert result["details"]["session_mode"] == "resume"
                else:
                    assert result["details"]["session_mode"] == "unverified"
                report = thread["messages"][-1]
                assert report["kind"] == "chat" and report["parent_id"] == result["id"]
                if magpie_checkout:
                    assert "基线来源：Magpie 本地绑定" in report["text"]
                    assert "本机已从领取前的同一原生 UUID" in report["text"]
                    assert "共享原帖交付：已核对" in report["text"]
                    assert "桌面项目栏：尚未目视" in report["text"]
                    assert "Windows 真机接单：已见原帖接单" in report["text"]
                book = Journal(journal, grant["agent"], url)
                try:
                    assert client.call("/api/claim", {"instance": book.instance}) == {"task": None}
                finally:
                    book.db.close()
                print(json.dumps({"same_host_control": True, "task": task["id"], "ingress": result["ingress"],
                                  "session_mode": result["details"]["session_mode"], "status": task["status"]}))
                (state / "windows-lan/revoked").touch()
                try:
                    client.call("/api/me")
                except RemoteError:
                    print("revoked credential: rejected")
                else:
                    raise AssertionError("revocation did not take effect")
            finally:
                relay.shutdown()
                serving.join()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--address", required=True)
    parser.add_argument("--cidr", required=True)
    parser.add_argument("--native", action="store_true", help="Run two real read-only synthetic Codex turns")
    parser.add_argument("--magpie-checkout", type=Path, help="Create a binding with the audited upstream v1 writer")
    args = parser.parse_args()
    if args.magpie_checkout and not args.native:
        parser.error("--magpie-checkout requires --native")
    run(args.address, args.cidr, args.native, args.magpie_checkout)
