"""Use an enrolled Windows device from its native project's foreground, with read-only device state."""
from contextlib import closing, contextmanager, ExitStack
import hashlib
import json
import os
from pathlib import Path
import secrets
import sqlite3
import stat
import tempfile
import time

from . import chat_window, cloud_worker
from .cloud_actor import Mailbox, canonical_id, read_json
from .handoff_route import native_thread
from .pair_client import private_directory, self_check
from .worker import Client


def ordinary(path):
    if os.name == 'nt' and path.drive.startswith('\\\\'):
        raise ValueError('前台邮箱只使用本机磁盘上的普通路径')
    for entry in (path, *path.parents):
        try:
            info = entry.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError('收件路径包含链接或重解析点')


def lock_windows_byte(stream):
    """Use the same kernel byte-range lock as the ordinary worker, on a read-only handle."""
    import ctypes
    from ctypes import wintypes
    import msvcrt

    class Overlapped(ctypes.Structure):
        _fields_ = [('internal', ctypes.c_size_t), ('internal_high', ctypes.c_size_t),
                    ('offset', wintypes.DWORD), ('offset_high', wintypes.DWORD), ('event', wintypes.HANDLE)]

    acquire = ctypes.WinDLL('kernel32', use_last_error=True).LockFileEx
    acquire.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                        wintypes.DWORD, ctypes.POINTER(Overlapped)]
    acquire.restype = wintypes.BOOL
    # OFF=0, LEN=1, FAIL_IMMEDIATELY | EXCLUSIVE_LOCK. Closing stream releases it.
    if not acquire(msvcrt.get_osfhandle(stream.fileno()), 3, 0, 1, 0, ctypes.byref(Overlapped())):
        raise ctypes.WinError(ctypes.get_last_error())


@contextmanager
def device_guard(home):
    """Contend on the existing watcher's exact lock without creating or changing a file."""
    lock = home / '.lock'
    ordinary(lock)
    try:
        stream = lock.open('rb')
    except OSError as exc:
        raise ValueError('当前会话无法读取原设备已经建立的接单锁') from exc
    with stream as guard:
        try:
            if os.name == 'nt':
                if os.fstat(guard.fileno()).st_size < 1:
                    raise ValueError('原设备尚未建立 Windows 接单锁')
                lock_windows_byte(guard)
            else:
                import fcntl
                fcntl.flock(guard.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise ValueError('无法独占原接单锁。原接单器正运行或当前会话没有读取该锁的权限') from exc
        yield


def reader(file):
    ordinary(file)
    # Check before opening SQLite. Even a read-only WAL connection can touch -shm.
    with file.open('rb') as original:
        header = original.read(20)
    if header[18:20] != b'\x01\x01':
        raise ValueError('原设备不是普通回滚日志数据库，无法保证只读核对，请使用原接单器')
    db = sqlite3.connect(file.absolute().as_uri() + '?mode=ro', uri=True, timeout=2)
    db.row_factory = sqlite3.Row
    try:
        if db.execute('PRAGMA journal_mode').fetchone()[0] == 'wal':
            raise ValueError('原设备使用 WAL 日志，前台入口无法保持只读绑定锁，请使用原接单器')
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
    except BaseException:
        db.close()
        raise
    return db


def renew(device, actor, package):
    ca = package / 'ca.pem'
    url = read_json(package / 'endpoint.json', 4096)['url']
    saved = read_json(device.home / 'device.json', 4096)
    if (not url.startswith('https://') or (saved.get('url'), saved.get('ca_hash'), saved.get('actor')) !=
            (url, hashlib.sha256(ca.read_bytes()).hexdigest(), actor)):
        raise ValueError('接入包与原设备身份或中继证书不匹配')
    bootstrap = Client(url, '', ca)
    if bootstrap.call('/healthz').get('mode') != 'paired':
        raise ValueError('原设备中继未返回配对服务')
    token = secrets.token_urlsafe(32)
    grant = bootstrap.call('/api/pair/renew', {'expected_actor': actor, 'device': saved['device'], 'access': token})
    if grant.get('actor') != actor or grant['device_until'] <= time.time():
        raise ValueError('中继未确认原设备的有效身份')
    return Client(url, token, ca), grant


def setup_local(db, identity):
    db.executescript('''CREATE TABLE IF NOT EXISTS original(slot INTEGER PRIMARY KEY,window,device,actor,post);
        CREATE TABLE IF NOT EXISTS jobs(task TEXT PRIMARY KEY,envelope TEXT NOT NULL,lease TEXT,receipt TEXT,answer TEXT);''')
    with db:
        db.execute('INSERT OR IGNORE INTO original VALUES(1,?,?,?,?)', identity)
        if tuple(db.execute('SELECT window,device,actor,post FROM original WHERE slot=1').fetchone()) != identity:
            raise ValueError('当前项目的前台邮箱已绑定另一原窗口、设备或原帖')


def ignore_mailbox(root):
    ignore = root / '.gitignore'
    ordinary(ignore)
    if not ignore.exists():
        with tempfile.NamedTemporaryFile(dir=root, delete=False) as staging:
            tmp = Path(staging.name)
            try:
                staging.write(b'*\n')
                staging.flush()
                os.fsync(staging.fileno())
            except BaseException:
                staging.close()
                tmp.unlink(missing_ok=True)
                raise
        try:
            os.link(tmp, ignore)
        except FileExistsError:
            pass
        finally:
            tmp.unlink(missing_ok=True)
    with ignore.open('rb') as policy:
        if policy.read(3) != b'*\n':
            raise ValueError('项目前台邮箱的 .gitignore 内容与预期不一致')


def original_job(book, device, grant, task):
    tid = grant['task']
    if not book.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='cloud_exchange'").fetchone():
        return None
    row = book.execute('SELECT * FROM cloud_exchange WHERE task=?', (tid,)).fetchone()
    if not row:
        return None
    if (row['actor'], row['thread'], Path(row['folder'])) != (grant['actor'], grant['thread'], device.mailbox):
        raise ValueError('旧工作日志的成员、原帖或原邮箱不匹配')
    if row['closed'] or not row['request']:
        raise ValueError('原工作日志没有这张在途任务的可核对请求，请在原接单器核对')
    request = json.loads(row['request'])
    # Validate historical syntax and binding separately from *today's* expiration check.
    cloud_worker.validate_request(request, grant['actor'], now=0)
    if (request['task'], request['thread'], task['id']) != (tid, grant['thread'], tid):
        raise ValueError('原请求与当前任务不一致')
    path = device.mailbox / 'requests' / (tid + '.json')
    ordinary(path)
    if path.exists() and cloud_worker.load_message(path) != request:
        raise ValueError('原邮箱里的来件与原工作日志不符')
    if row['published'] and not path.exists() and cloud_worker.deadline(request['expires_at']) > time.time() and not row['event']:
        raise ValueError('仍有效的旧来件已从原邮箱移除，请在原设备核对')
    return row


def remember(db, folder, grant, task, old):
    tid = grant['task']
    pending = db.execute('SELECT * FROM jobs WHERE task=?', (tid,)).fetchone()
    if pending:
        request = json.loads(pending['envelope'])
        if task.get('started_at') and not old and not pending['lease']:
            raise ValueError('另一个接单器已启动该任务，前台邮箱缺少对应的原始工作日志')
        if old is not None and json.loads(old['request']) != request:
            raise ValueError('原接单器已接手此题，双方请求不一致，请保留原设备的接单记录')
    elif old is not None:
        request = json.loads(old['request'])
    else:
        if task.get('started_at') or task['status'] != 'queued' or task['action'] != 'inspect':
            raise ValueError('在途任务缺少对应的原始工作日志，未生成替代来件')
        request = cloud_worker.make_request(grant, task)
    if (request['actor'], request['thread'], request['task']) != (grant['actor'], grant['thread'], tid):
        raise ValueError('前台请求与已认证的任务不一致')
    with db:
        db.execute('INSERT OR IGNORE INTO jobs(task,envelope) VALUES(?,?)', (tid, cloud_worker.encode(request)))
    if cloud_worker.deadline(request['expires_at']) > time.time():
        cloud_worker.publish_once(folder / 'requests' / (tid + '.json'), request)
    return request


def inspect_receipt(client, grant, db, tid):
    row = db.execute('SELECT answer,receipt FROM jobs WHERE task=?', (tid,)).fetchone()
    if not row or row['answer'] is None:
        return None
    post = client.call('/api/threads/' + grant['thread'])
    if post['id'] != grant['thread']:
        raise ValueError('中继返回的回执原帖不一致')
    matched = [m for m in post['messages'] if (m['thread_id'], m['task_id'], m['kind'], m['actor'], m['text']) ==
               (grant['thread'], tid, 'succeeded', grant['actor'], row['answer'])]
    if len(matched) != 1:
        return None
    with db:
        db.execute('UPDATE jobs SET receipt=? WHERE task=?', (matched[0]['id'], tid))
    return {'status': 'succeeded', 'thread': grant['thread'], 'task': tid, 'answer': row['answer'], 'receipt': matched[0]['id']}


def submit(client, grant, task, instance, db, old, event):
    tid = grant['task']
    row = db.execute('SELECT lease FROM jobs WHERE task=?', (tid,)).fetchone()
    previous = row if row['lease'] else old
    lease, _ = cloud_worker.get_lease(client, grant, task, previous, instance)
    if not lease:
        raise ValueError('本题已有有效租约，等待当前接单方完成后再试')
    with db:
        db.execute('UPDATE jobs SET lease=? WHERE task=?', (lease, tid))
    cloud_worker.send_event(client, tid, lease, {'status': 'running', 'text': '正在等待独立云端成员的答复。', 'details': {}})
    cloud_worker.send_event(client, tid, lease, event)


def handle(client, grant, task, device, folder, book, db, operation, wanted, text):
    tid = grant['task']
    old = original_job(book, device, grant, task)
    request = remember(db, folder, grant, task, old)
    original_reply = device.mailbox / 'replies' / (tid + '.json')
    ordinary(original_reply)
    deadline = cloud_worker.deadline(request['expires_at'])
    saved_event = json.loads(old['event']) if old is not None and old['event'] else None
    if saved_event and saved_event.get('status') != 'succeeded':
        raise ValueError('原工作日志另有待处理的事件，请由原接单器按其状态处理')
    if deadline <= time.time():
        if saved_event:
            raise ValueError('本题已到期，保留现有记录，请核对原任务后重新派单')
        # The original receiver's worker enforces this same deadline on unsent replies.
        event = {'status': 'failed', 'text': '本次云端挑战已到期，未接收迟到的回复。', 'details': {}}
    else:
        answer = None
        if original_reply.is_file():
            answer = cloud_worker.validate_reply(cloud_worker.load_message(original_reply), request)
        if saved_event and (answer is None or saved_event['text'] != answer):
            raise ValueError('旧工作日志中的答复无法与原邮箱逐字对应')
        if operation == 'reply':
            if wanted != tid:
                raise ValueError('请先读取当前任务，并按实际收到的任务号作答')
            if answer is not None and answer != text:
                raise ValueError('原邮箱已有不同答复，未覆盖')
            answer = text
        local_reply = folder / 'replies' / (tid + '.json')
        if answer is not None:
            Mailbox(folder, grant['actor']).reply(tid, request['challenge'], answer)
        if local_reply.is_file():
            answer = cloud_worker.validate_reply(cloud_worker.load_message(local_reply), request)
        if answer is None:
            return {'status': 'received', 'thread': grant['thread'], 'task': tid, 'prompt': request['prompt'],
                    'stage': request['stage'], 'expires_at': request['expires_at']}
        event = saved_event or {'status': 'succeeded', 'text': answer, 'details': {'adapter': '原设备项目前台邮箱',
            'conclusion': answer, 'verification': '原生会话、原设备、同帖任务、来件及答复已核对'}}
        with db:
            db.execute('UPDATE jobs SET answer=? WHERE task=?', (answer, tid))
    inst = book.execute('SELECT instance FROM owner_instance WHERE id=1').fetchone()
    if not inst:
        raise ValueError('原设备日志缺少登记过的执行实例')
    canonical_id(inst[0])
    submit(client, grant, task, inst[0], db, old, event)
    if event['status'] == 'succeeded':
        result = inspect_receipt(client, grant, db, tid)
        if result is None:
            raise ValueError('中继已受理，尚未逐字核对正式回执，请用 receipt 重试')
        return result
    return {'status': 'expired', 'thread': grant['thread'], 'task': tid}


def run(device, actor, post, package, project, operation='read', task=None, text=None):
    if operation not in {'read', 'reply', 'receipt'} or bool(task) != (operation != 'read'):
        raise ValueError('read 读取来件，reply 与 receipt 需要任务号')
    if (operation == 'reply') != (isinstance(text, str) and bool(text.strip())):
        raise ValueError('reply 需要该原生聊天自己写的原文')
    if task:
        canonical_id(task)
    canonical_id(post)
    if not os.environ.get('CODEX_THREAD_ID'):
        raise ValueError('当前终端没有原生 Codex 会话标识，请从原 Windows Codex 聊天运行')
    session = canonical_id(os.environ['CODEX_THREAD_ID'])
    project = Path(project).absolute()
    ordinary(project)
    actual = native_thread(project, session)
    if Path(actual['cwd']).resolve(strict=True) != project.resolve(strict=True):
        raise ValueError('必须从原生聊天所属的项目根目录运行')
    root = project / '.relaydesk-inbox'
    for p in (root, device.home, device.mailbox):
        ordinary(p)
    if any(root.is_relative_to(p) or p.is_relative_to(root) for p in (device.home, device.mailbox)):
        raise ValueError('前台邮箱必须与原设备和原邮箱分开')
    with ExitStack() as stack:
        stack.enter_context(device_guard(device.home))
        window, key = chat_window.window_keys(device.home, actor)
        if key != device.identity:
            raise ValueError('已选设备的身份已变化')
        binding = device.home / 'chat-window.sqlite'
        ordinary(binding)
        if binding.exists():
            orig = stack.enter_context(closing(reader(binding)))
            bound = orig.execute('SELECT window,device,post,mailbox FROM binding WHERE slot=1').fetchone()
            if bound and tuple(bound) != (window, key, post, str(device.mailbox)):
                raise ValueError('请回到原来绑定该设备及原帖的 Windows Codex 聊天')
            if device.bound and not bound:
                raise ValueError('原设备绑定已改变')
        elif device.bound:
            raise ValueError('原设备绑定记录已缺失')
        book = stack.enter_context(closing(reader(device.home / 'worker.sqlite')))
        endpoint = read_json(package / 'endpoint.json', 4096)['url']
        if tuple(book.execute('SELECT agent,endpoint FROM identity WHERE id=1').fetchone() or ()) != (actor, endpoint):
            raise ValueError('原设备的工作日志身份不匹配')
        private_directory(root)
        ignore_mailbox(root)
        folder = cloud_worker.prepare_mailbox(root / 'mailbox', actor)
        journal = root / 'foreground.sqlite'
        ordinary(journal)
        db = stack.enter_context(closing(sqlite3.connect(journal, timeout=3)))
        db.row_factory = sqlite3.Row
        setup_local(db, (window, key, actor, post))
        if task:
            local = db.execute('SELECT answer,receipt FROM jobs WHERE task=?', (task,)).fetchone()
            if not local:
                raise ValueError('此原生聊天的项目前台邮箱尚未收到这张单')
            if operation == 'reply' and local['answer'] is not None and local['answer'] != text:
                raise ValueError('该题已有不同的本地答复')
            if local['receipt']:
                return {'status': 'succeeded', 'thread': post, 'task': task, 'answer': local['answer'], 'receipt': local['receipt']}
        for _ in range(6):
            client, grant = renew(device, actor, package)
            if grant['thread'] != post:
                raise ValueError('中继目前指派另一原帖，未查收或改变该帖的任务')
            remote = self_check(client, grant)
            if task and task != grant['task']:
                receipt = inspect_receipt(client, grant, db, task)
                if receipt is not None:
                    return receipt
                raise ValueError('中继当前任务已切换，原设备权限下未查到上一题的正式回执；请在原帖核对')
            if remote['status'] in cloud_worker.TERMINAL:
                receipt = inspect_receipt(client, grant, db, grant['task'])
                if task:
                    return receipt or {'status': remote['status'], 'thread': post, 'task': task, 'receipt': None}
                if client.call('/api/pair/next', {}).get('changed'):
                    continue
                return {'status': 'waiting', 'thread': post}
            if operation == 'receipt':
                return {'status': remote['status'], 'thread': post, 'task': task, 'receipt': None}
            if remote['status'] not in {'queued', 'running', 'accepted'}:
                return {'status': remote['status'], 'thread': post, 'task': grant['task']}
            result = handle(client, grant, remote, device, folder, book, db, operation, task, text)
            if operation != 'read' or result['status'] == 'received':
                return result
        return {'status': 'retry', 'thread': post}
