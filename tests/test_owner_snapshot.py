import base64
from contextlib import closing
import hashlib
import json
import os
import re
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from desk.owner_snapshot import export
from desk.store import Store


class OwnerSnapshotTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        identities = {'owner': {'role': 'user', 'is_owner': True, 'scopes': ['alpha'], 'name': '机主'},
                      'other': {'role': 'user', 'scopes': ['alpha', 'beta']},
                      'bot': {'role': 'agent', 'scopes': ['alpha']}}
        (self.root / 'identities.json').write_text(json.dumps(identities))
        self.store = Store(self.root / 'central.sqlite', identities)
        self.public = self.post('owner', '/api/threads', title='会话一', scope='alpha')['id']
        self.hidden = self.post('other', '/api/threads', title='其他项目', scope='beta')['id']
        self.target = self.root / 'views' / '协作会话.html'

    def post(self, actor, path, **body):
        return self.store.handle(actor, 'POST', path, {'key': str(uuid4()), **body})

    def test_readonly_projection_escapes_content_hides_private_fields_and_covers_pagination(self):
        def send(actor, thread, text):
            return self.post(actor, f'/api/threads/{thread}/messages', text=text)['id']

        message = send('owner', self.public, '可见正文 <script>malicious()</script> https://internal.local/private')
        send('other', self.hidden, '第二个空间的私有正文')
        task = self.post('other', f'/api/threads/{self.public}/tasks', target='bot', goal='公开目标',
                         hint='不应导出项目线索', action='inspect', version='v1', acceptance='不应导出的附加验收字段')
        claim = self.post('bot', '/api/claim')['task']
        self.post('bot', f'/api/tasks/{task["id"]}/events', lease=claim['lease'], status='clarification', text='当事双方私有澄清')
        for i in range(105):
            send('owner', self.public, f'分页消息 {i:03d}')
        with closing(sqlite3.connect(self.root / 'central.sqlite')) as observer:
            revision = observer.execute('PRAGMA data_version').fetchone()[0]
            counts = export(self.root, self.target)
            self.assertEqual(observer.execute('PRAGMA data_version').fetchone()[0], revision)
        page = self.target.read_text(encoding='utf-8')
        if os.name == 'posix':
            self.assertEqual(self.target.stat().st_mode & 0o777, 0o600)
        else:
            self.assertTrue(self.target.is_file())
        self.assertEqual((counts['threads'], counts['tasks']), (1, 1))
        self.assertEqual(page.count('class="talk"') + page.count('class="progress"'), counts['messages'])
        self.assertLess(page.index('>分页消息 000</p>'), page.index('>分页消息 104</p>'))
        for private in [self.public, self.hidden, message, task['id'], claim['lease'], 'internal.local/private',
                        '<script>malicious()', '第二个空间的私有正文', '当事双方私有澄清', '不应导出']:
            self.assertNotIn(private, page)
        for public in ['&lt;script&gt;malicious()&lt;', '〔已隐去〕', '公开目标', '会话一']:
            self.assertIn(public, page)
        script = re.search(r'<script>(.*?)</script>', page, re.DOTALL)[1]
        digest = base64.b64encode(hashlib.sha256(script.encode()).digest()).decode()
        self.assertIn(f"script-src 'sha256-{digest}'", page)
        self.assertIn("connect-src 'none'", page)
        self.assertTrue(all(url.startswith('#') for url in re.findall(r'href="(.*?)"', page)))

    def test_space_evidence_remains_separate_from_task_state_and_author(self):
        task = self.post('owner', f'/api/threads/{self.public}/tasks', target='bot', goal='核对两个数',
                         hint='项目', action='inspect', version='v1', acceptance='等待对方回复')
        context = {'thread_id': self.public, 'task_id': task['id'], 'at': '2070-11-30T20:15:10Z',
                   'source': 'ChatGPT Space', 'status': 'unverified', 'text': '真实的传入正文。'}
        foreign = dict(context, thread_id=self.hidden, text='其他原帖的私信')
        orphan = dict(context, task_id=str(uuid4()), text='没有关联问题的正文')
        with patch('desk.personal_dispatch.channel_replies', return_value=[context, foreign, orphan], create=True):
            counts = export(self.root, self.target)
        page = self.target.read_text()
        self.assertEqual((counts['channel_replies'], counts['messages'], counts['tasks']), (1, 1, 1))
        self.assertIn('Space 来信</strong><span class="tag wait">来源待核验', page)
        self.assertIn('真实的传入正文。', page)
        self.assertIn('查看关联任务', page)
        self.assertIn('>待领取</span>', page)
        self.assertNotIn('>完成回执</span>', page)
        self.assertNotIn('其他原帖的私信', page)
        self.assertNotIn('没有关联问题的正文', page)

    def test_refuses_to_overwrite_non_html_data(self):
        with self.assertRaisesRegex(ValueError, 'html'):
            export(self.root, self.root / 'central.sqlite')
