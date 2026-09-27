# -*- coding: utf-8 -*-
"""v1.0.3 重复转发修复 单测：转发去重集合 + 补偿扫描 in-flight 保护

覆盖 22:36/22:37 那个 bug：补偿扫描先补转、正常事件后到又转一次 → 重复。
运行：MAIN_DIR=/app python test_dedup_fix.py（容器内）或本机（带桩）。
"""

import asyncio
import importlib.util
import os
import sys
import types
from datetime import datetime, timedelta, timezone

MAIN_DIR = os.environ.get('MAIN_DIR', '/app')
sys.path.insert(0, MAIN_DIR)

# ---- 最小桩（同 test_reconcile_fix.py）
if 'flask' not in sys.modules:
    flask = types.ModuleType('flask')

    class _App:
        def __init__(self, *a, **k):
            self.config = {}
            self.secret_key = None

        def route(self, *a, **k):
            def deco(fn):
                return fn
            return deco

        def __getattr__(self, n):
            def any_fn(*a, **k):
                return None
            return any_fn

    flask.Flask = _App
    for n in ('Response', 'jsonify', 'redirect', 'render_template', 'stream_with_context'):
        setattr(flask, n, lambda *a, **k: None)
    flask.request = types.SimpleNamespace(args={}, form={}, get_json=lambda *a, **k: {}, remote_addr='127.0.0.1')
    flask.session = {}
    sys.modules['flask'] = flask

if 'telethon' not in sys.modules:
    telethon = types.ModuleType('telethon')
    errors = types.ModuleType('telethon.errors')
    events = types.ModuleType('telethon.events')

    class _Ev:
        class Event:
            pass
    events.NewMessage = _Ev
    telethon.errors = errors
    telethon.events = events
    telethon.TelegramClient = object
    sys.modules['telethon'] = telethon
    sys.modules['telethon.errors'] = errors
    sys.modules['telethon.events'] = events

spec = importlib.util.spec_from_file_location('tgmain', os.path.join(MAIN_DIR, 'main.py'))
M = importlib.util.module_from_spec(spec)
spec.loader.exec_module(M)

PASS, FAIL = [], []


def check(name, cond, extra=''):
    (PASS if cond else FAIL).append(name)
    print(('  ✅ ' if cond else '  ❌ ') + name + ('  ' + extra if extra else ''))


class FakeFile:
    def __init__(self, name=''):
        self.name = name
        self.size = 100


class FakeMsg:
    def __init__(self, mid, gid=None, text='', chat_id=-1003436294431, date=None):
        self.id = mid
        self.grouped_id = gid
        self.message = text
        self.chat_id = chat_id
        self.media = None
        self.file = FakeFile()
        self.date = date or datetime(2026, 9, 20, 10, 0, 0, tzinfo=timezone.utc)


class FakeClient:
    def __init__(self, store):
        self.store = store
        self.connected = True

    def is_connected(self):
        return True

    async def get_messages(self, entity, limit=None, min_id=None, ids=None):
        if ids is not None:
            idx = {m.id: m for m in self.store}
            return [idx.get(i) for i in ids]
        if min_id is not None:
            got = [m for m in self.store if m.id > min_id]
            return got[:limit] if limit else got
        if limit:
            return self.store[-limit:]
        return list(self.store)


TMP = '/tmp/tgdedup_test'
os.makedirs(TMP, exist_ok=True)
M.DATA_DIR = TMP
M.STATE_PATH = os.path.join(TMP, 'state.json')

SRC = '-1003436294431'
TGT = '-1003632724343'
RULE = {'id': 'r_fc2', 'enabled': True, 'name': 'FC2', 'source': SRC, 'target': TGT,
        'mode': 'forward', 'whitelist': ['fc2'], 'blacklist': []}

M.rule_matches = lambda rule, text: (True, '命中白名单 /fc2/') if 'fc2' in (text or '').lower() \
    else (False, '未命中白名单')

_FAKE_CFG = {'web': {}, 'tg': {}, 'rules': [RULE], 'media_max_mb': 1800,
             'log_max_lines': 500, 'reconcile_seconds': 300}
M.load_config = lambda: _FAKE_CFG

delivered = []


def reset():
    p = os.path.join(TMP, 'state.json')
    if os.path.exists(p):
        os.remove(p)
    M._STATE = {'processed': {}}
    M.save_state()
    delivered.clear()


def make_worker(store):
    w = M.Worker()
    w.client = FakeClient(store)

    async def fake_deliver_group(rule, msgs, why=''):
        delivered.append(('group', tuple(m.id for m in msgs), why))

    async def fake_deliver(rule, msg, why=''):
        delivered.append(('single', (msg.id,), why))

    w._deliver_group = fake_deliver_group
    w._deliver = fake_deliver

    async def fake_resolve(chat_id):
        return chat_id
    w._resolve = fake_resolve
    return w


async def t1_forwarded_set_basic():
    print('\n[1] 去重集合基本读写')
    w = M.Worker()
    w._forwarded_key = lambda m: '3436294431'
    check('初始未转发', not w._already_forwarded('3436294431', [1666, 1667]))
    w._mark_forwarded('3436294431', [1666, 1667])
    check('标记后已转发', w._already_forwarded('3436294431', [1666]))
    check('部分命中也算已转发', w._already_forwarded('3436294431', [1666, 1668]))
    check('未标记的 id 不算', not w._already_forwarded('3436294431', [1700]))


async def t2_forwarded_expire():
    print('\n[2] 去重集合过期淘汰')
    w = M.Worker()
    w._forwarded_keep = 1.0          # 保留 1 秒
    w._mark_forwarded('3436294431', [2000])
    check('未过期时已转发', w._already_forwarded('3436294431', [2000]))
    await asyncio.sleep(1.3)
    w._mark_forwarded('3436294431', [2001])   # 触发一次淘汰
    check('过期后不再算已转发', not w._already_forwarded('3436294431', [2000]))
    check('新标记仍有效', w._already_forwarded('3436294431', [2001]))


async def t3_deliver_group_dedup():
    print('\n[3] _deliver_group：先补扫后事件 → 第二次被跳过（核心场景）')
    w = M.Worker()
    w.client = FakeClient([])
    calls = []

    async def fake_forward(target, msgs):
        calls.append([m.id for m in msgs])
    w.client.forward_messages = fake_forward
    msgs = [FakeMsg(1666, 'gA', 'FC2PPV-4851122 fc2'),
            FakeMsg(1667, 'gA', '')]
    await w._deliver_group(RULE, msgs, '补扫｜命中白名单 /fc2/')
    await w._deliver_group(RULE, msgs, '命中白名单 /fc2/')
    check('只转发一次', len(calls) == 1, 'calls=%s' % calls)
    check('转发的是补扫那一次', calls == [[1666, 1667]])


async def t4_deliver_single_dedup():
    print('\n[4] _deliver：单条消息去重')
    w = M.Worker()
    w.client = FakeClient([])
    calls = []

    async def fake_forward(target, msg):
        calls.append(msg.id)
    w.client.forward_messages = fake_forward
    m = FakeMsg(3000, None, 'FC2PPV-0001 fc2')
    await w._deliver(RULE, m, '补扫｜命中白名单 /fc2/')
    await w._deliver(RULE, m, '命中白名单 /fc2/')
    check('单条只转发一次', len(calls) == 1, 'calls=%s' % calls)


async def t5_reconcile_inflight_skip():
    print('\n[5] 补偿扫描 in-flight：消息太新 → 跳过不补')
    reset()
    now = datetime.now(timezone.utc)
    store = [
        FakeMsg(1666, 'gN', 'FC2PPV-4851122 fc2', date=now - timedelta(seconds=30)),
        FakeMsg(1667, 'gN', '', date=now - timedelta(seconds=30)),
    ]
    M.bump_watermark(SRC, 1665, flush=True)
    w = make_worker(store)
    n = await w._reconcile_source(RULE)
    check('太新不补转', n == 0, '实际 %d' % n)
    check('水位线没被抬（仍 1665）', M.get_watermark(SRC) == 1665)


async def t6_reconcile_after_timeout():
    print('\n[6] 补偿扫描 in-flight：超时后补转')
    reset()
    now = datetime.now(timezone.utc)
    store = [
        FakeMsg(1666, 'gO', 'FC2PPV-4851122 fc2', date=now - timedelta(seconds=700)),
        FakeMsg(1667, 'gO', '', date=now - timedelta(seconds=700)),
    ]
    M.bump_watermark(SRC, 1665, flush=True)
    w = make_worker(store)
    n = await w._reconcile_source(RULE)
    check('超时后补转 1 组', n == 1, '实际 %d' % n)
    check('水位线抬到 1667', M.get_watermark(SRC) == 1667)


async def t7_e2e_no_duplicate():
    print('\n[7] 端到端：补扫先转 → 事件后到被去重（复现 22:36/22:37）')
    reset()
    now = datetime.now(timezone.utc)
    msgs = [FakeMsg(1666, 'gA', 'FC2PPV-4851122 fc2', date=now - timedelta(seconds=700)),
            FakeMsg(1667, 'gA', '', date=now - timedelta(seconds=700))]
    w = M.Worker()
    w.client = FakeClient(msgs)
    calls = []

    async def fake_forward(target, grp):
        calls.append([m.id for m in grp])
    w.client.forward_messages = fake_forward

    async def fake_resolve(cid):
        return cid
    w._resolve = fake_resolve
    w._albums = {}

    # 1) 补偿扫描补转（走真实 _deliver_group，会 mark）
    M.bump_watermark(SRC, 1665, flush=True)
    await w._reconcile_source(RULE)
    # 2) 正常事件（模拟 _flush_album 调 _deliver_group）
    await w._deliver_group(RULE, msgs, '命中白名单 /fc2/')
    await w._deliver_group(RULE, msgs, '命中白名单 /fc2/')
    check('总转发次数=1（只有补扫那一次）', len(calls) == 1, 'calls=%s' % calls)


async def t8_restart_no_duplicate():
    print('\n[8] 重启不重复：正常转发落盘水位线 → 重启（清内存）→ 补偿扫描不重复')
    reset()
    now = datetime.now(timezone.utc)
    msgs = [FakeMsg(1666, 'gA', 'FC2PPV-4851122 fc2', date=now - timedelta(seconds=700)),
            FakeMsg(1667, 'gA', '', date=now - timedelta(seconds=700))]
    w = M.Worker()
    w.client = FakeClient(msgs)
    calls = []

    async def fake_forward(target, grp):
        calls.append([m.id for m in grp])
    w.client.forward_messages = fake_forward
    w._albums = {}

    # 正常流程转发（模拟 _flush_album：转发 + bump_watermark flush=True）
    await w._deliver_group(RULE, msgs, '命中白名单 /fc2/')
    M.bump_watermark(w._norm_id(SRC), 1667, flush=True)   # 正常流程落盘

    # 模拟重启：清空内存去重集合 + 内存水位线缓存，只留磁盘 state.json
    w._forwarded = {}
    M._STATE = None
    check('磁盘水位线=1667', M.get_watermark(SRC) == 1667)

    # 重启后补偿扫描
    w2 = M.Worker()
    w2.client = FakeClient(msgs)
    w2._albums = {}
    calls2 = []

    async def fake_forward2(target, grp):
        calls2.append([m.id for m in grp])
    w2.client.forward_messages = fake_forward2

    async def fake_resolve2(cid):
        return cid
    w2._resolve = fake_resolve2
    n = await w2._reconcile_source(RULE)
    check('重启后补偿扫描不再重复转发', n == 0 and len(calls2) == 0,
          'n=%d calls2=%s' % (n, calls2))


async def main():
    print('=' * 60)
    print('v1.0.3 重复转发修复 单测')
    print('=' * 60)
    for fn in (t1_forwarded_set_basic, t2_forwarded_expire, t3_deliver_group_dedup,
               t4_deliver_single_dedup, t5_reconcile_inflight_skip,
               t6_reconcile_after_timeout, t7_e2e_no_duplicate, t8_restart_no_duplicate):
        try:
            await fn()
        except Exception:
            import traceback
            traceback.print_exc()
            FAIL.append(fn.__name__ + '(异常)')
    print('\n' + '=' * 60)
    print('通过 %d / 失败 %d' % (len(PASS), len(FAIL)))
    if FAIL:
        for f in FAIL:
            print('  ❌ ' + f)
    print('=' * 60)
    return 1 if FAIL else 0


if __name__ == '__main__':
    sys.exit(asyncio.run(main()))
