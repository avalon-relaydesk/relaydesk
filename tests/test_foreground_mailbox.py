"""Use the real TLS relay and a synthetic native session for foreground mailbox regressions."""
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from contextlib import closing
from unittest import mock
from uuid import uuid4

from desk import foreground_mailbox as fg
from desk.cloud_worker import load_message, mailbox_step
from desk.pair_client import device_lock, self_check
from probes.windows_reconnect import Device
from tests import test_peer_dialog


class DeviceReadOnlyTests(unittest.TestCase):
    def test_wal_database_refused_before_any_sidecar_can_be_opened(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            source = root / 'worker.sqlite'
            with closing(sqlite3.connect(source)) as db, db:
                db.execute('PRAGMA journal_mode=WAL')
                db.execute('CREATE TABLE identity(actor TEXT)')
            raw = source.read_bytes()
            self.assertEqual({p.name for p in root.iterdir()}, {source.name})
            with mock.patch.object(fg.sqlite3, 'connect') as connection:
                with self.assertRaisesRegex(ValueError, '只读'):
                    fg.reader(source)
                connection.assert_not_called()
            self.assertEqual({p.name for p in root.iterdir()}, {source.name})
            self.assertEqual(raw, source.read_bytes())

    def test_same_lock_interoperates_in_both_directions(self):
        with tempfile.TemporaryDirectory() as scratch:
            home = Path(scratch)
            with device_lock(home):
                with self.assertRaisesRegex(ValueError, '原接单锁'), fg.device_guard(home):
                    self.fail('foreground acquired the active original worker lock')
            before = (home / '.lock').read_bytes()
            with fg.device_guard(home):
                with self.assertRaises(OSError), device_lock(home):
                    self.fail('original worker acquired the foreground lock')
            with device_lock(home):
                pass
            self.assertEqual(before, (home / '.lock').read_bytes())


@unittest.skipUnless(os.name == 'posix', 'the test relay needs the Linux certificate issuer')
class ForegroundTests(unittest.TestCase):
    def setUp(self):
        f = self.f = test_peer_dialog.PeerDialogTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        self.project = f.root / 'original-project'
        self.project.mkdir()
        self.actor = f.peer
        self.home = f.home(self.actor)
        client, initial = f.pair(self.actor)
        # The initial pair grant is a setup check which the normal mailbox worker closes.
        with device_lock(self.home):
            mailbox_step(client, initial, self_check(client, initial), self.home, f.box)
        self.tid = f.cli('ask', '--text', '银桦 1201 的实际问题')["task"]
        self.assertTrue(client.call('/api/pair/next', {})['changed'])
        saved = json.loads((self.home / 'device.json').read_bytes())
        self.device = Device(self.home, f.box, hashlib.sha256(saved['device'].encode()).hexdigest(), None)
        self.session = str(uuid4())
        env = mock.patch.dict(os.environ, CODEX_THREAD_ID=self.session)
        env.start()
        self.addCleanup(env.stop)
        native = mock.patch.object(fg, 'native_thread', return_value={'cwd': str(self.project)})
        native.start()
        self.addCleanup(native.stop)

    def run_op(self, op='read', task=None, text=None):
        return fg.run(self.device, self.actor, self.f.thread, self.f.install, self.project, op, task, text)

    def originals(self):
        return {p: p.read_bytes() for d in (self.home, self.f.box) for p in d.rglob('*') if p.is_file()}

    def assert_one_answer(self, text):
        messages = self.f.owner.call(self.f.post)['messages']
        finals = [m for m in messages if m['kind'] == 'succeeded' and m['task_id'] == self.tid]
        self.assertEqual([(m['actor'], m['text']) for m in finals], [(self.actor, text)])
        return finals[0]['id']

    def test_read_and_reply_idempotently_using_only_project_writes(self):
        original = self.originals()
        with device_lock(self.home), mock.patch.object(fg, 'renew') as renew:
            with self.assertRaisesRegex(ValueError, '原接单锁'):
                self.run_op()
            renew.assert_not_called()
        received = self.run_op()
        self.assertEqual((received['status'], received['task']), ('received', self.tid))
        self.assertIn('银桦 1201', received['prompt'])
        state = self.f.owner.call(self.f.post)['tasks']
        self.assertEqual(next(t['status'] for t in state if t['id'] == self.tid), 'queued')
        self.assertEqual(received, self.run_op())
        with mock.patch.dict(os.environ, CODEX_THREAD_ID=str(uuid4())), mock.patch.object(fg, 'renew') as renew:
            with self.assertRaisesRegex(ValueError, '另一原窗口'):
                self.run_op()
            renew.assert_not_called()
        answer = '  由接单成员本人写的回答。\n'
        # Simulate an acknowledged POST whose response was lost before the GET verification.
        with mock.patch.object(fg, 'inspect_receipt', side_effect=ConnectionResetError):
            with self.assertRaises(ConnectionResetError):
                self.run_op('reply', self.tid, answer)
        receipt = self.run_op('reply', self.tid, answer)
        self.assertEqual(receipt['receipt'], self.assert_one_answer(answer))
        self.assertEqual(receipt, self.run_op('receipt', self.tid))
        with self.assertRaisesRegex(ValueError, '不同'):
            self.run_op('reply', self.tid, '另一种回答')
        self.assertEqual(original, self.originals())
        secrets = [original[self.home / 'worker.token'].strip(),
                   json.loads(original[self.home / 'device.json'])['device'].encode()]
        for path in self.project.rglob('*'):
            if path.is_file():
                for secret in secrets:
                    self.assertNotIn(secret, path.read_bytes())

    def original_running(self):
        client, grant = self.f.pair(self.actor)
        with device_lock(self.home):
            mailbox_step(client, grant, self_check(client, grant), self.home, self.f.box)
        return self.f.box / 'requests' / (self.tid + '.json')

    def test_lost_confirmation_after_receiver_advances_to_next_grant(self):
        self.run_op()
        answer = '接单成员亲自答复。'
        with mock.patch.object(fg, 'inspect_receipt', side_effect=ConnectionResetError):
            with self.assertRaises(ConnectionResetError):
                self.run_op('reply', self.tid, answer)
        expected = self.assert_one_answer(answer)
        next_task = self.f.cli('ask', '--previous', self.tid, '--text', '同帖下一道问题。')['task']
        client, _ = fg.renew(self.device, self.actor, self.f.install)
        self.assertTrue(client.call('/api/pair/next', {})['changed'])
        with self.assertRaisesRegex(ValueError, '未查到上一题的正式回执'):
            self.run_op('reply', self.tid, answer)
        # The installed bound-task projection hides older messages. Simulate a projection
        # which still exposes this exact, signed original message after advancing.
        original = next(m for m in self.f.owner.call(self.f.post)['messages'] if m['id'] == expected)
        actual_call = fg.Client.call

        def visible(client, path, data=None):
            response = actual_call(client, path, data)
            if path == self.f.post and data is None:
                response['messages'].append(original)
            return response

        with mock.patch.object(fg.Client, 'call', visible):
            self.assertEqual(self.run_op('receipt', self.tid)['receipt'], expected)
        self.assertEqual(self.assert_one_answer(answer), expected)
        current = next(t for t in self.f.owner.call(self.f.post)['tasks'] if t['id'] == next_task)
        self.assertEqual(current['status'], 'queued')

    def test_adopts_only_original_challenge_for_inflight_task(self):
        path = self.original_running()
        before = self.originals()
        received = self.run_op()
        got = self.project / '.relaydesk-inbox' / 'mailbox' / 'requests' / path.name
        self.assertEqual(load_message(path), load_message(got))
        self.assertEqual(received['expires_at'], load_message(path)['expires_at'])
        text = '同一原生会话作答。'
        self.assertEqual(self.run_op('reply', self.tid, text)['receipt'], self.assert_one_answer(text))
        self.assertEqual(before, self.originals())

    def test_never_adopts_running_task_without_original_challenge(self):
        self.original_running()
        with closing(sqlite3.connect(self.home / 'worker.sqlite')) as db, db:
            db.execute('DELETE FROM cloud_exchange WHERE task=?', (self.tid,))
        with self.assertRaisesRegex(ValueError, '原始工作日志'):
            self.run_op()
        files = self.project / '.relaydesk-inbox' / 'mailbox' / 'requests'
        self.assertEqual(list(files.glob('*.json')), [])

    def test_genuine_expired_original_can_advance(self):
        path = self.original_running()
        original = load_message(path)
        expired = original | {'expires_at': '2000-01-01T00:00:00+00:00'}
        path.write_text(json.dumps(expired))
        with closing(sqlite3.connect(self.home / 'worker.sqlite')) as db, db:
            db.execute('UPDATE cloud_exchange SET request=? WHERE task=?', (json.dumps(expired), self.tid))
        original_data = self.originals()
        self.assertEqual(self.run_op()['status'], 'waiting')
        result = next(t for t in self.f.owner.call(self.f.post)['tasks'] if t['id'] == self.tid)
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(self.originals(), original_data)
