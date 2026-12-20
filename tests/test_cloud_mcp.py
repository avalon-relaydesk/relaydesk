from datetime import datetime, timedelta, timezone
import importlib.metadata
import json
import os
from pathlib import Path
import queue
import secrets
import subprocess
import sys
import tempfile
import threading
import unittest
import uuid

from desk.cloud_actor import MailboxError
from desk.cloud_mcp import TOOLS, mailbox_call
from desk.pair_client import private_directory

ROOT = Path(__file__).resolve().parents[1]


def sdk_python():
    if os.getenv("RELAY_MCP_TEST_PYTHON"):
        return os.environ["RELAY_MCP_TEST_PYTHON"]
    try:
        return sys.executable if importlib.metadata.version("mcp").startswith("2.") else None
    except importlib.metadata.PackageNotFoundError:
        return None


class PersonalMailboxMCPTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.box = Path(tmp.name) / "mailbox"
        private_directory(self.box)
        (self.box / ".relaydesk-member.json").write_text('{"v":1,"actor":"dot"}')
        private_directory(self.box / "requests")
        self.task = str(uuid.uuid4())
        self.request = dict(v=1, actor="dot", task=self.task, thread=str(uuid.uuid4()), stage="direct",
                           challenge=secrets.token_urlsafe(32), prompt="核对合成色卡",
                           expires_at=(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat())
        self.source = self.box / "requests" / (self.task + ".json")
        self.source.write_text(json.dumps(self.request))
        self.answer = dict(task=self.task, challenge=self.request["challenge"], text="第一行原文。\n第二行。")

    def test_fixed_identity_and_exactly_two_tools(self):
        self.assertEqual([t["name"] for t in TOOLS], ["inbox", "reply"])
        for name, arguments in (("inbox", {"actor": "other"}), ("reply", self.answer | {"file": "data"}),
                                ("shell", {"command": "example"})):
            with self.assertRaises(MailboxError):
                mailbox_call(self.box, "dot", name, arguments)
        with self.assertRaises(MailboxError):
            mailbox_call(self.box, "other", "inbox", {})
        self.assertFalse((self.box / "replies").exists())

    def test_private_prompt_refused(self):
        self.source.write_text(json.dumps(self.request | {"prompt": "Bearer never-forward"}))
        with self.assertRaises(MailboxError):
            mailbox_call(self.box, "dot", "inbox", {})

    def process(self, extra=()):
        executable = sdk_python()
        if not executable:
            self.skipTest("Optional official SDK required; set RELAY_MCP_TEST_PYTHON for the wire tests")
        proc = subprocess.Popen([executable, "-P", "-m", "desk.cloud_mcp", "--actor", "dot",
                                 "--mailbox", str(self.box), *extra], cwd=self.box, stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, encoding="utf-8",
                                env=dict(os.environ, PYTHONPATH=str(ROOT), PYTHONDONTWRITEBYTECODE="1"))
        lines = queue.Queue()

        def read_lines():
            for line in proc.stdout:
                lines.put(line)
            lines.put(None)

        reader = threading.Thread(target=read_lines, daemon=True)
        reader.start()

        def cleanup():
            proc.stdin.close()
            try:
                proc.wait(timeout=4)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            reader.join(timeout=2)
            proc.stdout.close()
        self.addCleanup(cleanup)
        return proc, lines

    def rpc(self, wire, method, params=None, request_id=1):
        proc, lines = wire
        packet = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            packet["params"] = params
        if request_id is not None:
            packet["id"] = request_id
        proc.stdin.write(json.dumps(packet) + "\n")
        proc.stdin.flush()
        if request_id is not None:
            try:
                line = lines.get(timeout=8)
            except queue.Empty:
                self.fail(f"SDK server timed out on {method}")
            self.assertTrue(line, "SDK server exited before responding")
            result = json.loads(line)
            self.assertEqual(result["id"], request_id)
            return result

    def test_initialize_initialized_tools_and_exact_reply_on_stdio(self):
        proc = self.process()
        init = self.rpc(proc, "initialize", {"protocolVersion": "2025-11-25", "capabilities": {},
                        "clientInfo": {"name": "relaydesk-interoperability-test", "version": "1"}})["result"]
        self.assertEqual(init["protocolVersion"], "2025-11-25")
        self.assertIn("tools", init["capabilities"])
        self.rpc(proc, "notifications/initialized", request_id=None)
        self.assertEqual([t["name"] for t in self.rpc(proc, "tools/list", {}, 2)["result"]["tools"]], ["inbox", "reply"])
        def tool(name, arguments, req_id):
            return self.rpc(proc, "tools/call", dict(name=name, arguments=arguments), req_id)["result"]
        read = tool("inbox", {}, 3)
        self.assertEqual(json.loads(read["content"][0]["text"])["requests"], [self.request])
        self.assertTrue(tool("reply", self.answer | {"challenge": "expired"}, 4)["isError"])
        self.assertTrue(tool("reply", self.answer | {"actor": "other"}, 5)["isError"])
        for i, expected in enumerate(("submitted", "already-submitted"), 6):
            self.assertEqual(json.loads(tool("reply", self.answer, i)["content"][0]["text"])["status"], expected)
        self.assertTrue(tool("reply", self.answer | {"text": "覆盖尝试"}, 8)["isError"])
        self.assertEqual(json.loads(tool("inbox", {}, 9)["content"][0]["text"])["requests"], [])
        self.assertEqual(json.loads((self.box / "replies" / (self.task + ".json")).read_text())["text"], self.answer["text"])
        self.assertIn("error", self.rpc(proc, "invalid/method", {}, 10))

    def test_modern_discovery_and_unsupported_version(self):
        proc = self.process()
        meta = {"io.modelcontextprotocol/protocolVersion": "2026-07-28",
                "io.modelcontextprotocol/clientCapabilities": {}}
        discovery = self.rpc(proc, "server/discover", {"_meta": meta})["result"]
        self.assertIn("2026-07-28", discovery["supportedVersions"])
        listed = self.rpc(proc, "tools/list", {"_meta": meta}, 2)["result"]
        self.assertEqual([tool["name"] for tool in listed["tools"]], ["inbox", "reply"])
        result = self.rpc(proc, "tools/call", {"_meta": meta, "name": "inbox", "arguments": {}}, 3)
        self.assertEqual(result["result"]["structuredContent"]["requests"], [self.request])
        bad = meta | {"io.modelcontextprotocol/protocolVersion": "1900-01-01"}
        error = self.rpc(proc, "server/discover", {"_meta": bad}, 4)["error"]
        self.assertEqual(error["code"], -32022)
        self.assertIn("2026-07-28", error["data"]["supported"])

    def test_explicit_contact_tools_available_on_stdio(self):
        link = str(uuid.uuid4())
        proc = self.process(["--peer-home", str(self.box / "device"), "--peer-package", str(self.box / "package"),
                             "--peer-link", link])
        meta = {"io.modelcontextprotocol/protocolVersion": "2026-07-28",
                "io.modelcontextprotocol/clientCapabilities": {}}
        listed = self.rpc(proc, "tools/list", {"_meta": meta})["result"]["tools"]
        self.assertEqual({t["name"] for t in listed}, {
            "inbox", "reply", "peer_contacts", "peer_inbox", "peer_message", "peer_dispatch", "peer_take", "peer_answer"})
        denied = self.rpc(proc, "tools/call", {"_meta": meta, "name": "peer_inbox",
                          "arguments": {"link": str(uuid.uuid4())}}, 2)["result"]
        self.assertTrue(denied["isError"])
        self.assertIn("机主指定", denied["content"][0]["text"])
