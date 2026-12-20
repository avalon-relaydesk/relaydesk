from contextlib import ExitStack, nullcontext
from argparse import Namespace
import errno
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import tempfile
import threading
import sys
import unittest
from unittest.mock import patch
import uuid

from desk import admin, handoff_events, handoff_inbox, owner_chat, peer_handoff
from desk.pair import PairRelay, configure, issue
from desk.server import Relay
from desk.service import components, quote_systemd, render_unit
from desk.worker import Client, RemoteError


class HandoffInboxTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "linux", "Linux wake mechanism")
    def test_denied_local_notifications_use_only_committed_route_updates(self):
        route = ("state", "receiver", "sender", "post")
        with patch.object(socket, "socket", side_effect=PermissionError(errno.EPERM, "restricted")), \
                patch.object(handoff_events, "cursor", side_effect=[1, 1, 2, 2]) as cursor:
            with handoff_events.subscribed(*route) as wait:
                self.assertFalse(wait(0))
                self.assertTrue(wait(0))
                self.assertFalse(wait(0))
            self.assertTrue(all(call.args == route for call in cursor.call_args_list))
        with patch.object(socket, "socket", side_effect=OSError(errno.EADDRINUSE, "busy")), \
                self.assertRaises(OSError):
            with handoff_events.subscribed(*route):
                self.fail("a second subscriber must not steal an existing socket")

    def test_idle_waits_only_reconcile_cursor_and_recover_a_missed_hint(self):
        class EndWatch(Exception):
            pass

        args = Namespace(state=Path("."), actor="backend", sender="codex-peer", post=str(uuid.uuid4()),
                         open_chat=False, wake_chat=False, once=False, interval=60)
        cursors = iter([3, 3, 3, 4, 4])
        waits = []

        def wait(seconds):
            waits.append(seconds)
            if len(waits) == 5:
                raise EndWatch

        with patch.object(handoff_events, "subscribed", return_value=nullcontext(wait)), \
                patch.object(handoff_events, "cursor", side_effect=lambda *_: next(cursors)), \
                patch.object(handoff_inbox, "watch_pass") as read_post, self.assertRaises(EndWatch):
            handoff_inbox.listen(args, None, None)
        self.assertEqual(waits, [60] * 5)
        self.assertEqual(read_post.call_count, 2)

    def test_service_limits_listener_to_configured_source_and_preserves_settings(self):
        with tempfile.TemporaryDirectory() as directory:
            catalog = Path(directory) / "local catalog.json"
            catalog.write_text('{"projects":[]}', encoding="utf-8")
            post = str(uuid.uuid4())
            args = Namespace(worker=None, worker_catalog=[], port=8765, state=Path(directory), catalog=catalog,
                             pair=True, feishu_config=None, cloud_mailbox=[], pages_ticket=[], handoff_listener=[],
                             open_handoff_chat=False)
            self.assertFalse(any(k.startswith("handoff-") for k in components(args)))
            args.open_handoff_chat = True
            with self.assertRaisesRegex(ValueError, "显式指定"):
                components(args)
            args.handoff_listener.append(("backend", "codex-peer", post, catalog))
            listener = components(args)[f"handoff-backend-codex-peer-{post}"]
            self.assertEqual(listener[listener.index("--post") + 1], post)
            self.assertEqual(listener[listener.index("--catalog") + 1], str(catalog.resolve()))
            self.assertEqual(listener[-2:], ["watch", "--open-chat"])
            unit = render_unit(args)
            self.assertIn(f'"--handoff-listener" "backend" "codex-peer" "{post}" {quote_systemd(str(catalog))}', unit)
            self.assertIn('"--open-handoff-chat"', unit)
            self.assertIn('"--pair"', unit)
            args.wake_handoff_chat = True
            self.assertEqual(components(args)[f"handoff-backend-codex-peer-{post}"][-2:], ["--open-chat", "--wake-chat"])
            self.assertIn('"--wake-handoff-chat"', render_unit(args))
            args.handoff_listener *= 2
            with self.assertRaisesRegex(ValueError, "唯一"):
                components(args)

    def test_formal_handoff_routes_locally_and_replies_to_exact_message(self):
        with ExitStack() as cleanup:
            root = Path(cleanup.enter_context(tempfile.TemporaryDirectory()))
            state = root / "state"
            with socket.socket() as reservation:
                reservation.bind(("127.0.0.1", 0))
                port = reservation.getsockname()[1]
            admin.init(state, seed_demo=True)
            configure(state, "127.0.0.1", "127.0.0.1/32", port)
            local = cleanup.enter_context(Relay(("127.0.0.1", 0), state))
            paired = cleanup.enter_context(PairRelay(state))
            for server in (local, paired):
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                cleanup.callback(thread.join)
                cleanup.callback(server.shutdown)
            owner = owner_chat.local_client(state, local.server_port)
            post = owner.call("/api/threads", {"key": "create", "scope": "demo", "title": "交接"})["id"]
            text = "请核查 RelayDesk 的重启与项目关联"
            # A real owner post with the same body and a self-asserted delivery tag.
            copied = owner.call(f"/api/threads/{post}/messages", {
                "key": "copy", "target": "backend", "text": text, "details": {"via": "peer-handoff"},
            })["id"]
            args = ["--state", str(state), "--port", str(local.server_port), "--actor", "backend",
                    "--post", post, "--sender", "codex-peer"]
            self.assertEqual(handoff_inbox.main([*args, "read"])["handoffs"], [])
            with self.assertRaisesRegex(ValueError, "正式交给"):
                handoff_inbox.main([*args, "ack", "--message", copied, "--text", "收到"])

            code = issue(state, "codex-peer", follow_owner=True)
            peer_handoff.allow(paired.store, paired.registry, post, "codex-peer", "backend")
            url = f"https://127.0.0.1:{port}"
            ca = state / "pairing/pickup/ca.pem"
            token = secrets.token_urlsafe(32)
            Client(url, "", ca).call("/api/pair/join", {
                "code": code, "device": secrets.token_urlsafe(32), "access": token,
            })
            peer = Client(url, token, ca)
            params = {"thread": post, "peer": "backend"}
            notice = (state, "backend", "codex-peer", post)
            with handoff_events.subscribed(*notice) as wait:
                self.assertEqual(handoff_events.cursor(*notice), 0)
                original = peer.call("/api/pair/dialogs/handoff-post", params | {"key": "first", "text": text})["message"]
                if sys.platform == "linux":
                    self.assertTrue(wait(1), "a committed handoff should wake the subscribed listener")
                    self.assertFalse(wait(0))
                self.assertGreater(handoff_events.cursor(*notice), 0)
            repository = root / "local-project"
            subprocess.run(["git", "init", "-q", repository], check=True)
            session = str(uuid.uuid4())
            catalog = root / "private.json"
            catalog.write_text(json.dumps({"projects": [{"scope": "demo", "alias": "RelayDesk",
                "path": str(repository), "codex_session": session}]}), encoding="utf-8")
            native = {"result": {"thread": {"id": session, "cwd": str(repository), "name": "Linux 验收"}}}
            with patch("desk.codex_reader._rpc", return_value=native):
                result = handoff_inbox.main([*args, "--catalog", str(catalog), "read", "--message", original])
            self.assertEqual([item["id"] for item in result["handoffs"]], [original])
            route = result["handoffs"][0]["local_route"]
            self.assertEqual((route["status"], route["project"], route["repo_root"], route["session"]),
                             ("selected", "RelayDesk", str(repository.resolve()), session))

            with self.assertRaisesRegex(ValueError, "私人标识"):
                handoff_inbox.main([*args, "ack", "--message", original, "--text", session])
            ack = [*args, "ack", "--message", original, "--text", "已收到 Windows 端的重启与项目关联事项"]
            receipt = handoff_inbox.main(ack)
            self.assertEqual(handoff_inbox.main(ack), receipt)
            with self.assertRaises(RemoteError) as conflict:
                handoff_inbox.main([*ack[:-1], "不同的回执"])
            self.assertEqual(conflict.exception.status, 409)
            read = peer.call("/api/pair/dialogs/handoff-read", params | {"message": original})
            self.assertEqual([(m["id"], m["actor"], m["target"], m["parent_id"], m["text"]) for m in read["replies"]],
                             [(receipt["message"], "backend", "codex-peer", original, ack[-1])])
            self.assertNotIn(session, json.dumps(read))
            self.assertNotIn(str(repository), json.dumps(read))

            # A fresh watcher preserves the manual receipt. The next delivery is
            # durable even if the process stops just after sending its receipt.
            second = peer.call("/api/pair/dialogs/handoff-post", params | {"key": "second", "text": text})["message"]
            watch = [*args, "--catalog", str(catalog), "watch", "--once"]
            real_send = handoff_inbox.send_receipt
            def lose_response(*values, **options):
                real_send(*values, **options)
                raise OSError("lost HTTP response")
            with patch("desk.codex_reader._rpc", return_value=native), \
                    patch.object(handoff_inbox, "send_receipt", side_effect=lose_response), self.assertRaises(OSError):
                handoff_inbox.main(watch)
            self.assertEqual(len(handoff_inbox.main([*args, "pending"])["items"]), 2)
            handoff_inbox.main(watch)
            handoff_inbox.main(watch)
            second_read = peer.call("/api/pair/dialogs/handoff-read", params | {"message": second})
            self.assertEqual(len(second_read["replies"]), 1)
            auto = second_read["replies"][0]
            self.assertIn("Linux 中继已收到交接", auto["text"])
            self.assertIn("RelayDesk", auto["text"])
            self.assertNotIn(session, auto["text"])
            self.assertNotIn(str(repository), auto["text"])
            self.assertEqual(len(peer.call("/api/pair/dialogs/handoff-read",
                                           params | {"message": original})["replies"]), 1)
            pending = handoff_inbox.main([*args, "pending"])["items"]
            self.assertEqual([m["ack_message"] for m in pending], [receipt["message"], auto["id"]])
            claim = [*args, "claim", "--message", second]
            with patch.dict(os.environ, {"CODEX_THREAD_ID": str(uuid.uuid4())}), self.assertRaises(ValueError):
                handoff_inbox.main(claim)
            with patch.dict(os.environ, {"CODEX_THREAD_ID": session}):
                self.assertEqual(handoff_inbox.main(claim)["status"], "claimed")
                self.assertEqual(handoff_inbox.main(claim)["text"], text)
            native_ack = [*args, "ack", "--message", second, "--text", "接收会话已核对"]
            self.assertEqual(handoff_inbox.main(native_ack), handoff_inbox.main(native_ack))
            actual = peer.call("/api/pair/dialogs/handoff-read", params | {"message": second})
            self.assertEqual([m["text"] for m in actual["replies"]], [auto["text"], native_ack[-1]])
            self.assertEqual([m["message"] for m in handoff_inbox.main([*args, "pending"])["items"]], [original])
            undecided = peer.call("/api/pair/dialogs/handoff-post", params | {"key": "other", "text": "待分类"})["message"]
            handoff_inbox.main(watch)
            outstanding = handoff_inbox.main([*args, "pending"])["items"]
            self.assertEqual(outstanding[-1]["local_route"]["status"], "needs-context")
            unsure = peer.call("/api/pair/dialogs/handoff-read", params | {"message": undecided})
            self.assertIn("需在本机核对", unsure["replies"][0]["text"])
            config = json.loads(catalog.read_text(encoding="utf-8"))
            config["projects"][0]["hints"] = ["待分类"]
            catalog.write_text(json.dumps(config), encoding="utf-8")
            with patch.dict(os.environ, {"CODEX_THREAD_ID": session}), patch("desk.codex_reader._rpc", return_value=native):
                fixed = handoff_inbox.main([*args, "--catalog", str(catalog), "claim", "--message", undecided])
            self.assertEqual(fixed["local_route"]["session"], session)
            self.assertEqual(len(peer.call("/api/pair/dialogs/handoff-read", params | {"message": undecided})["replies"]), 1)

            # A new short chat message may use the sole locally pinned chat.
            # Only its locally generated receipt instruction reaches the native adapter.
            with patch.dict(os.environ, {"CODEX_THREAD_ID": session}):
                handoff_inbox.main([*args, "claim", "--message", original])
            bindings = owner_chat.journal(state)
            with bindings:
                bindings.execute("INSERT INTO bindings VALUES(?,?,?,?)",
                                 (owner_chat.digest(["owner-chat", session]), post, local.server_port, 0))
            bindings.close()
            item = peer.call("/api/pair/dialogs/handoff-post", params | {"key": "short", "text": "在吗？"})["message"]
            with patch("desk.codex_reader._rpc", return_value=native), \
                    patch("desk.native_wake.dispatch", return_value="queued") as wake:
                handoff_inbox.main([*watch, "--wake-chat"])
                handoff_inbox.main([*watch, "--wake-chat"])
            wake.assert_called_once_with(str(repository), session, item, kind="handoff", post=post,
                                         actor="backend", sender="codex-peer")
            queued = handoff_inbox.main([*args, "pending"])["items"]
            self.assertEqual([(row["message"], row["wake_status"]) for row in queued], [(item, "queued")])


if __name__ == "__main__":
    unittest.main()
