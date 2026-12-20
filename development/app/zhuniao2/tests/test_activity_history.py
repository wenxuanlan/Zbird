"""Look at the actual model wire, including escaped function arguments, not just the scheduler."""
import asyncio
from copy import deepcopy
import json

import pytest

from test_activity_goal_end import clock, cleared
from test_free_activity import _FakeLoop, _at
from test_main_session import context, submit
from test_method_guides import reply
from zhuniao import (autonomy_state, brain, config, free_activity as activity,
                     free_activity_runtime as fa, work_context)
from zhuniao.chat_windows import ChatWindows
from zhuniao.main_runtime import MainRuntime
from zhuniao.outbound_gate import OutboundGate
from zhuniao.tools import TOOLS, call_spec

OLD = '合成的旧目标OLD731'
NEW = '合成的新目标NEW731'
GOAL, STATUS, START = 'free_activity_goal', 'free_activity_status', 'free_activity_start'


@pytest.mark.parametrize('route', ['expired', 'confirm_resume'])
def test_new_choice_after_deadline_or_confirmed_restart(clock, monkeypatch, route):
    config.patch_config(dict(llm_model='fixture', llm_base_url='https://example.invalid',
                             llm_context_window=850000, llm_max_tokens=4096), persist=False)
    loop = _FakeLoop()
    main = loop.main_runtime = MainRuntime(windows=ChatWindows())
    rt = fa.Runtime(turn_loop=loop, now=lambda: clock[0])
    rt._gate = OutboundGate('standalone')
    requests = []
    answers = iter((reply(calls=[(GOAL, {'goal': OLD})]), reply(calls=[(STATUS, {})]),
                    reply(calls=[(GOAL, {'goal': NEW})]), reply('记录了一项合成进展'), reply('重新选择')))

    def model(messages, **kwargs):
        requests.append(deepcopy(messages))
        return next(answers)

    async def wrap(state):
        return '合成收尾', True

    async def notify(*args):
        pass

    monkeypatch.setattr(brain, 'chat', model)
    rt._wrap_up, rt._notify = wrap, notify

    async def scenario():
        main.start(rt._gate)
        try:
            await rt._tick()
            await rt._tick()
            assert len(requests) == 4 and activity.load()['goal'] == NEW, fa.status_dict()['last_error']
            sid = activity.load()['session_id']
            if route == 'expired':
                clock[0] = _at(2026, 1, 3, 1)
                await rt._tick()
                cleared()
                clock[0] = _at(2026, 1, 3, 9)
                await rt._tick()
            else:
                autonomy_state.update(phase='unknown', inflight=False)
                assert fa.confirm_unknown(source='fixture', confirmed=True)['ok']
                assert fa.resume_now(source='fixture')['ok']
            cleared()
            await rt._tick()
            assert len(requests) == 5 and (sid == activity.load()['session_id']) == (route == 'confirm_resume')
            assert str(requests[-1]).count('【自由活动·选目标】') == 1
            assert 'OLD731' not in str(requests[-1]) and 'NEW731' not in str(requests[-1])
            assert '记录了一项合成进展' in str(requests[-1])
            for request in requests[1:3]:
                assert str(request).count('OLD731') == 1  # live brief only
            assert 'OLD731' not in str(requests[3]) and str(requests[3]).count('NEW731') == 1
            stored = work_context.load_shared()['messages']
            assert 'OLD731' not in str(stored) and 'NEW731' not in str(stored)
            assert brain._persistable(stored)
        finally:
            assert (await main.stop(2))['clean']

    asyncio.run(scenario())


def run(session, *answers, text='普通输入', dispatch=call_spec):
    seen = []
    ctx = context('local-user', 'local:fixture', {name: TOOLS[name] for name in (GOAL, STATUS, START, 'current_time')})

    def model(messages, **kwargs):
        seen.append(deepcopy(messages))
        return answers[len(seen) - 1]

    submit(session, text, ctx, model, dispatch, memory_block='')
    for _ in answers:
        step = session.advance()
        if step.idle:
            break
    assert step.idle and len(step.settled) == 1
    thought = step.settled[0].thought
    assert not thought.error and len(seen) == len(answers), thought.error
    return seen, thought


def test_status_is_temporary_even_within_one_source(clock):
    fa.set_goal(OLD)
    session = brain.MainSession()
    try:
        requests, thought = run(session, reply(calls=[(STATUS, {})]),
                                reply(calls=[(GOAL, {'goal': NEW})]),
                                reply(calls=[(STATUS, {})]), reply('查完了'))
        assert OLD in str(requests[1])
        assert 'OLD731' not in str(requests[2:])
        assert NEW in str(requests[-1])
        later, _ = run(session, reply('别的事情'))
        copies = str((thought.calls, thought.memory_reply(), thought.conversation, later))
        assert 'OLD731' not in copies and 'NEW731' not in copies
        invalid, _ = run(session, reply(calls=[(GOAL, {})]), reply('没有修改'))
        assert '还差参数' in str(invalid[-1]) and activity.load()['goal'] == NEW
    finally:
        session.close()


def test_status_expires_without_another_goal_call(clock):
    activity.mutate(lambda s: s.update(state='active', session_id='test', started_ms=clock[0],
                                       deadline_ms=clock[0] + 60_000))
    fa.set_goal(OLD)
    session = brain.MainSession()

    def dispatch(spec, args, **kwargs):
        if spec.name == 'current_time':
            clock[0] += 120_000
        return call_spec(spec, args, **kwargs)

    try:
        requests, _ = run(session, reply(calls=[(STATUS, {})]), reply(calls=[('current_time', {})]),
                          reply('时间到了'), dispatch=dispatch)
        assert OLD in str(requests[1]) and 'OLD731' not in str(requests[2])
    finally:
        session.close()


def test_same_window_callback_only_sees_the_query_fact(clock):
    fa.set_goal(OLD)
    session = brain.MainSession()
    local, other = [], []
    answers = iter((reply(calls=[(STATUS, {})]), reply('已查询')))

    def model(*args, **kwargs):
        return next(answers)

    try:
        submit(session, '邻居', context('neighbor', 'local:fixture'), model, memory_block='',
               on_request_submitted=other.append)
        ctx = context('reader', 'local:fixture', {STATUS: TOOLS[STATUS]})
        submit(session, '读取', ctx, model, call_spec, memory_block='', on_request_submitted=local.append)
        assert not session.advance().idle
        assert session.advance().idle
        assert OLD in str(local) and other and 'OLD731' not in str(other)
        assert '当时已查询自由活动状态' in str(other)
    finally:
        session.close()


def test_activation_details_are_immediate_not_future_instructions(clock):
    autonomy_state.update(phase='unknown', inflight=False)
    session = brain.MainSession()
    try:
        wire, thought = run(session, reply(calls=[(GOAL, {'goal': OLD})]), reply('待核对'))
        assert '核对时会清空目标' in str(wire[-1])
        assert fa.confirm_unknown(source='fixture', confirmed=True)['ok']
        assert fa.resume_now(source='fixture')['ok']
        later, _ = run(session, reply('核对完毕'))
        assert '核对时会清空目标' not in str((later, thought.memory_reply()))
        assert '当时' in str(later) and '未启动' in str(later)
    finally:
        session.close()


def test_legacy_projection_preserves_real_words_pairing_and_source(clock):
    uid = 'free-activity:old'
    source = dict(uid=uid, where_key='old', input_event_id='old-id')
    legacy = '【自由活动·继续】本段目标：' + OLD
    real = '【自由活动·继续】本段目标：这是用户原话'
    items = [(GOAL, {'goal': OLD}, '目标已保存：' + OLD + '；已交给自主调度，在活动时段内继续。'),
             (STATUS, {}, '自由活动：active；目标：' + OLD + '；截止：00:30；现在 23:42'),
             (START, {'goal': OLD, 'minutes': 5}, '活动时段已保存：5 分钟，到 00:30。'),
             ('current_time', {}, '无关工具事实')]
    calls = [dict(id=str(i), type='function', function=dict(name=name, arguments=json.dumps(args)))
             for i, (name, args, _) in enumerate(items)]
    # Two deployed templates put the clock *before* the goal, not after it.
    timed = '【自由活动·继续】现在 01-02 22:00（Asia/Shanghai），这次活动到 01-03 01:00 结束，还剩约 180 分钟。\n'
    prior = [dict(role='user', content=legacy, source=source),
             dict(role='user', content=timed + '本段目标：' + OLD + '。按本段实际进度继续。', source=source),
             dict(role='user', content=timed + '这次的目标：' + OLD + '\n接着上次的进度持续推进。', source=source),
             dict(role='user', content='【自由活动收尾】时间到了。只做收尾，在剩余保护时间内：', source=source),
             dict(role='user', content='【自由活动·时段】01-01 20:00，本段安排见实时提示。', source=source),
             dict(role='assistant', content='保留这段自述', tool_calls=calls),
             *(dict(role='tool', name=name, content=body, tool_call_id=str(i))
               for i, (name, _, body) in enumerate(items)),
             dict(role='user', content=real, source=dict(uid='user', where_key='local:fixture')),
             dict(role='user', content=real, source=dict(**source, kind='inbound_chat'))]
    work_context.save_shared(prior, expected_revision=work_context.load_shared()['revision'])
    before = deepcopy(work_context.load_shared()['messages'])
    session = brain.MainSession()
    session.windows = ChatWindows()
    try:
        requests, _ = run(session, reply('新的一次'), text=real)
        wire = requests[0]
        assert 'OLD731' not in str(wire)
        assert '时间到了。只做收尾' not in str(wire) and '01-01 20:00' not in str(wire)
        assert '到 00:30' not in str(wire)
        assert '保留这段自述' in str(wire) and '无关工具事实' in str(wire)
        assert str(wire).count(real) == 3
        assert [m['tool_call_id'] for m in wire if m['role'] == 'tool'] == [c['id'] for c in calls]
        assert work_context.load_shared()['messages'][:len(before)] == before
    finally:
        session.close()
