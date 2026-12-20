"""Render the installation owner's visible conversations as a standalone, offline HTML file."""
import argparse
import base64
import hashlib
import html
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import activity, personal_dispatch
from .fs_compat import atomic_replace, ensure_private_dir
from .owner import owner_id
from .public_text import PRIVATE_MATERIAL
from .store import Store, TASK_ACCESS

ROOT = Path(__file__).resolve().parent.parent
try:
    LOCAL_TIME = ZoneInfo('Asia/Shanghai')
except (ZoneInfoNotFoundError, KeyError, OSError):
    LOCAL_TIME = timezone(timedelta(hours=8))
MASK = '〔已隐去〕'
REDACTIONS = (
    PRIVATE_MATERIAL,
    re.compile(r'(?i)(?:https?|wss?|ssh|file)://[^\s<>，。；、]+|\b(?:localhost|[a-z0-9-]+\.local)(?::\d+)?'),
    re.compile(r'(?i)(?:\b\d{1,3}\.){3}\d{1,3}(?::\d+)?|(?<!\w)(?:[a-f\d]{0,4}:){3,}[a-f\d:]+'),
    re.compile(r'(?i)[\w.+-]+@[\w.-]+\.[a-z]{2,}|\b(?:sk|gh[psoaru]|github_pat|xox[baprs])[-_][A-Za-z0-9_.-]+'),
    re.compile(r'(?i)(?:[a-z]:[\\/]|\\\\[^\s]+|(?<![\w/])(?:~?/|\.\.?/)|(?:\w+[\\/]){1,})[\w\-\\/.\u3400-\u9fff]+'),
    re.compile(r'(?i)\b[A-F0-9]{8,}\b|\b[A-Za-z0-9_-]{21,}(?:\.[A-Za-z0-9_-]+)*\b|\b[A-Z0-9]{4}[- ][A-Z0-9]{4}(?:[- ][A-Z0-9]{4})?\b'),
    re.compile(r'(?i)(?:随机标记|挑战(?:码|值)?|会话\s*(?:id|号|标识)|凭据|配对码|设备码|密码|密钥|令牌|access[_ -]?token|secret|challenge|nonce|authorization|bearer|password|api[_ -]?key|session[_ -]?id)\s*(?:(?:是|为)\s*|[=：:]\s*)[\x21-\x7e]+'),
)
LABELS = {'accepted': '已接单', 'chat': '留言', 'dispatch': '派单', 'failed': '失败', 'peer_reply': '同伴回复',
          'peer_chat': '成员消息', 'running': '执行中', 'succeeded': '完成回执', 'waiting_peer': '等待同伴',
          'queued': '待领取', 'decision': '待决策', 'followup': '追问', 'approved': '已批准', 'declined': '已拒绝',
          'clarification': '待澄清', 'clarified': '已澄清', 'elapsed': '租约已过期'}
PROGRESS = {'accepted', 'running', 'queued'}


def safe(value):
    text = str(value or '')
    for pattern in REDACTIONS:
        text = pattern.sub(MASK, text)
    return html.escape(text, quote=True)


def moment(value):
    return datetime.fromisoformat(value.replace('Z', '+00:00'))


def stamp(value, fmt='%m-%d %H:%M'):
    return moment(value).astimezone(LOCAL_TIME).strftime(fmt)


def load(state):
    identities = json.loads((state / 'identities.json').read_text(encoding='utf-8'))
    owner = owner_id(identities)
    if not owner or identities[owner].get('bound_task'):
        raise ValueError('无法确认本次导出的机主身份')
    scopes = identities[owner]['scopes']
    slots = ','.join('?' for _ in scopes) or 'NULL'
    grouped = defaultdict(list)
    work = defaultdict(list)
    channel = defaultdict(list)
    uri = (state / 'central.sqlite').resolve().as_uri() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        threads = list(db.execute(f'SELECT id, title, actor, updated_at FROM threads WHERE scope IN ({slots}) '
                                  'ORDER BY updated_at DESC, rowid DESC', scopes))
        cursor = None
        while True:
            result = activity.page(db, identities[owner], owner, {'limit': 100, 'before': cursor}, owner)
            for event in result['events']:
                grouped[event['thread_id']].append(event)
            cursor = result['next_cursor']
            if cursor is None:
                break
        for events in grouped.values():
            events.reverse()
        rows = db.execute('SELECT t.id, t.thread_id, t.actor, t.target, t.goal, t.status, t.lease_end, t.approved, '
                          't.enqueued_at, t.finished_at FROM tasks t JOIN threads p ON p.id=t.thread_id '
                          f'WHERE p.scope IN ({slots})' + TASK_ACCESS + 'ORDER BY t.rowid DESC', [*scopes, owner, owner])
        for row in rows:
            work[row['thread_id']].append(Store._public_task(row, owner))
        task_refs = {(tid, task['id']) for tid, tasks in work.items() for task in tasks}
        for incoming in personal_dispatch.channel_replies(state, db, scopes):
            if (incoming['thread_id'], incoming['task_id']) in task_refs:
                channel[incoming['thread_id']].append(incoming)
    names = {key: info.get('name', key) for key, info in identities.items()}
    names.setdefault('relay', '中继')
    result = []
    for row in threads:
        thread = dict(row)
        thread['channel_replies'] = channel[row['id']]
        for incoming in thread['channel_replies']:
            if moment(incoming['at']) > moment(thread['updated_at']):
                thread['updated_at'] = incoming['at']
        result.append((thread, grouped[row['id']], work[row['id']]))
    result.sort(key=lambda item: moment(item[0]['updated_at']), reverse=True)
    return result, names


def avatar(actor, names):
    name = safe(names.get(actor, actor))
    if actor == 'relay':
        initials = '↔'
    elif (name == actor and '-' in name and name.isascii()):
        initials = ''.join(w[:1].upper() for w in name.split('-')[:2])
    elif name[:1].isascii():
        initials = name[:1].upper()
    else:
        initials = name[:1]
    tone = int.from_bytes(hashlib.sha256(actor.encode()).digest()[:2], 'big') % 6
    return f'<span class="face a{tone}" aria-hidden="true">{initials}</span>'


def badge(status):
    label = safe(LABELS.get(status, status))
    theme = {'failed': 'danger', 'succeeded': 'success', 'elapsed': 'wait', 'waiting_peer': 'wait', 'dispatch': 'order'}.get(status, 'neutral')
    return f'<span class="tag {theme}">{label}</span>'


def message_body(text):
    if len(text) <= 210 and text.count('\n') < 5:
        return f'<p class="body-text">{safe(text)}</p>'
    # Stop at the last complete paragraph or sentence in the excerpt when possible.
    head = text.lstrip()[:210]
    endings = list(re.finditer(r'[。！？!?](?:[”」])?|\n\s*\n', head))
    usable = [match.end() for match in endings if match.end() >= 52]
    excerpt = head[:usable[-1]] if usable else head
    return (f'<div class="message-copy"><p class="body-text excerpt">{safe(excerpt.rstrip())}…</p>'
            '<details class="long-copy"><summary><span>展开全文</span><span>收起全文</span></summary>'
            f'<p class="body-text full">{safe(text)}</p></details></div>')


def render_thread(number, thread, events, tasks, names):
    def name(actor):
        return safe(names.get(actor, actor))

    title = safe(thread['title'])
    marker = f'thread-{number}'
    event_ids = {ev['id']: f'{marker}-m{i}' for i, ev in enumerate(events, 1)}
    task_ids = {task['id']: f'{marker}-t{i}' for i, task in enumerate(tasks, 1)}
    participants = dict.fromkeys(person for ev in events for person in (ev['actor'], ev['target']) if person and person != 'relay')
    if thread['actor'] and thread['actor'] != 'relay':
        participants[thread['actor']] = None
    count = f'{len(events)} 条记录 · {len(tasks)} 项任务'
    latest = events[-1] if events else None
    preview = (name(latest['actor']) + ' · ' + safe(latest['text'])) if latest else '暂无消息'
    incoming = sorted(thread.get('channel_replies', ()), key=lambda item: moment(item['at']))
    if incoming:
        newest = incoming[-1]
        if latest is None or moment(newest['at']) >= moment(latest['at']):
            preview = 'Space 来信 · ' + safe(newest['text'])
        count += f' · <a href="#{marker}-channel-{len(incoming)}">{len(incoming)} 条来源待核验的 Space 来信</a>'
    path = (f'<label class="pick" for="choose-{number}" title="{title}" data-name="{title}"><span class="pick-line">'
            f'<span class="pick-title">{title}</span></span><span class="preview">{preview}</span>'
            f'<time>{stamp(thread["updated_at"])}</time></label>')
    by_id = {ev['id']: ev for ev in events}
    repeated = set()
    for ev in events:
        parent = by_id.get(ev['parent_id'])
        if (parent and parent['kind'] == 'succeeded' and ev['kind'] in {'dispatch', 'peer_reply'}
                and parent['actor'] == ev['actor'] and parent['text'] == ev['text']):
            repeated.add(parent['id'])
    date = ''
    messages = []
    stream = [(ev, None) for ev in events]
    stream.extend((item, i) for i, item in enumerate(incoming, 1))
    stream.sort(key=lambda item: moment(item[0]['at']))
    for event, channel_number in stream:
        day = stamp(event['at'], '%Y 年 %m 月 %d 日')
        if day != date:
            messages.append(f'<div class="day"><span>{day}</span></div>')
            date = day
        at = stamp(event['at'], '%H:%M')
        if channel_number is not None:
            linked = task_ids.get(event['task_id'])
            ref = f'<a href="#{linked}">查看关联任务</a>' if linked else ''
            messages.append(f'<article class="talk channel-reply" data-author="Space 来信" id="{marker}-channel-{channel_number}">'
                            '<span class="face a1" aria-hidden="true">S</span><div class="talk-body">'
                            '<div class="speaker"><strong>Space 来信</strong><span class="tag wait">来源待核验</span>'
                            f'<time>{at}</time></div>{message_body(event["text"])}<div class="refs">{ref}</div></div></article>')
            continue
        kind = event['kind']
        anchor = event_ids[event['id']]
        if kind in PROGRESS:
            messages.append(f'<details class="progress" id="{anchor}"><summary><span>{name(event["actor"])} · '
                            f'{safe(LABELS[kind])}</span><time>{at}</time></summary><p>{safe(event["text"])}</p></details>')
            continue
        target = f'<span class="to">→ {name(event["target"])}</span>' if event['target'] else ''
        backlink = ''
        if event['parent_id'] in event_ids:
            backlink = f'<a href="#{event_ids[event["parent_id"]]}">查看上文</a>'
        if event['task_id'] in task_ids:
            backlink += f'<a href="#{task_ids[event["task_id"]]}">查看任务</a>'
        links = f'<div class="refs">{backlink}</div>' if backlink else ''
        duplicate = ' data-transport-copy' if event['id'] in repeated else ''
        messages.append(f'<article class="talk" id="{anchor}" data-author="{name(event["actor"])}"{duplicate}>{avatar(event["actor"], names)}<div class="talk-body"><div class="speaker">'
                        f'<strong>{name(event["actor"])}</strong>{target}{badge(kind)}<time>{at}</time></div>'
                        f'{message_body(event["text"])}{links}</div></article>')
    roster = ''.join(f'<li>{avatar(person, names)}<span>{name(person)}</span></li>' for person in participants)
    task_rows = []
    for task in tasks:
        state = 'elapsed' if task['lease_state'] == 'elapsed' else task['status']
        # Use a short, genuine first line as the label; details always carry the complete goal.
        route = f'{name(task["actor"])} → {name(task["target"])}'
        created = stamp(task['enqueued_at'])
        ended = f'<div>结束 {stamp(task["finished_at"])}</div>' if task['finished_at'] else ''
        goal = safe(task['goal'])
        task_rows.append(f'<details class="work" id="{task_ids[task["id"]]}"><summary>{badge(state)}<span class="goal">{goal}</span>'
                         f'<span class="task-route">{route}</span></summary><div class="work-detail"><p>{goal}</p><div>派发 {created}</div>{ended}</div></details>')
    time_hint = stamp(thread['updated_at'])
    sidebar = (f'<aside class="inspector" aria-label="会话详情"><h2>本帖任务 <span>{len(tasks)}</span></h2>'
               f'<div class="task-list">{"".join(task_rows) or "<p class=quiet>暂无任务</p>"}</div>'
               f'<h2>会话成员 <span>{len(participants)}</span></h2><ul class="people">{roster}</ul></aside>')
    first_msg = ''.join(messages) or '<p class="quiet">暂无消息</p>'
    section = (f'<section id="{marker}" class="room" aria-labelledby="{marker}-title"><div class="room-head">'
               f'<div><h1 id="{marker}-title">{title}</h1><div class="meta">{count}<span>最近更新 {time_hint}</span></div></div>'
               f'<a href="#{marker}-work" class="jump-tasks">任务 ({len(tasks)})</a></div>'
               f'<div class="room-tools" hidden><div class="modes" aria-label="显示记录"><button type="button" data-progress="off" aria-pressed="true">对话</button>'
               f'<button type="button" data-progress="on" aria-pressed="false">完整记录</button></div><button class="latest" type="button">最新消息 ↓</button></div>'
               f'<div class="room-grid"><main class="feed" aria-label="原帖交流" tabindex="0">{first_msg}</main>'
               f'<div id="{marker}-work" class="rail"><a class="back" href="#{marker}">返回消息</a>{sidebar}</div></div></section>')
    css = (f'#choose-{number}:checked~.shell #{marker}{{display:flex}}'
           f'#choose-{number}:checked~.shell label[for="choose-{number}"]{{background:var(--chosen);color:var(--ink)}}'
           f'#choose-{number}:focus-visible~.shell label[for="choose-{number}"]{{outline:2px solid var(--accent);outline-offset:-2px}}')
    return path, section, css


def render(threads, names, when):
    template = Path(__file__).with_name('owner_snapshot.html').read_text(encoding='utf-8')
    parts = [render_thread(i, thread, events, tasks, names) for i, (thread, events, tasks) in enumerate(threads, 1)]
    chooser = ''.join(f'<input class="vis" type="radio" name="room" id="choose-{i}" aria-label="{safe(t[0]["title"])}"{(" checked" if i == 1 else "")}>' for i, t in enumerate(threads, 1))
    scripts = re.search(r'<script>(.*?)</script>', template, re.DOTALL).group(1)
    allowed_script = base64.b64encode(hashlib.sha256(scripts.encode()).digest()).decode()
    theme = (ROOT / 'web/style.css').read_text(encoding='utf-8').split('}', 1)[0] + '}'
    if not theme.strip().startswith(':root'):
        raise ValueError('无法读取协作台的主题变量')
    tokens = {'THEME': theme, 'PICKS': chooser, 'NAV': ''.join(p[0] for p in parts), 'ROOMS': ''.join(p[1] for p in parts) or '<section class="empty-room"><h1>暂无会话</h1></section>',
              'SWITCH': ''.join(p[2] for p in parts), 'SCRIPT': allowed_script, 'COUNT': str(len(threads)),
              'TIME': when.astimezone(LOCAL_TIME).strftime('%m-%d %H:%M'), 'MARK': (ROOT / 'web/mark.svg').read_text(encoding='utf-8')}
    return re.sub(r'@@([A-Z]+)@@', lambda m: tokens[m[1]], template)


def export(state, target):
    if target.suffix.lower() != '.html':
        raise ValueError('只读会话导出需要 .html 文件名')
    threads, names = load(state)
    page = render(threads, names, datetime.now(timezone.utc))
    ensure_private_dir(target.parent, parents=True, exist_ok=True)
    stage = None
    try:
        with tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=target.parent, delete=False) as handle:
            stage = Path(handle.name)
            handle.write(page)
            handle.flush()
            os.fsync(handle.fileno())
        atomic_replace(stage, target)
    finally:
        if stage:
            stage.unlink(missing_ok=True)
    return {'threads': len(threads), 'messages': sum(len(events) for _, events, _ in threads),
            'tasks': sum(len(tasks) for _, _, tasks in threads),
            'channel_replies': sum(len(t['channel_replies']) for t, _, _ in threads)}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state', type=Path, default=Path('.relay'))
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    print(json.dumps(export(args.state, args.output or args.state / 'views' / '协作会话.html')))
