"""Look at the actual model wire, including escaped function arguments, not just the scheduler."""
import asyncio
from copy import deepcopy
from dataclasses import replace
import json

import pytest

from test_activity_goal_end import clock, cleared
from test_free_activity import _FakeLoop, _at
from test_main_session import context, submit
from test_method_guides import reply
from zhuniao import (activity_notes, autonomy_state, brain, config, db, execution, free_activity as activity,
                     free_activity_runtime as fa, intentions, work_context)
from zhuniao.chat_windows import ChatWindows
from zhuniao.main_runtime import MainRuntime
from zhuniao.outbound_gate import OutboundGate
from zhuniao.tools import TOOLS, call_spec

OLD = '合成的旧目标OLD731'
NEW = '合成的新目标NEW731'
GOAL, STATUS, START = 'free_activity_goal', 'free_activity_status', 'free_activity_start'


def begin(rt, now):
    state = activity.load()
    rt._begin(state, now, activity.active_window(state, now=now), activity.session_key(state, now=now))
    state = activity.load()
    return state, rt._context(state, None, execution.ContinuousBudget(seconds=None))


def test_waiting_after_goal_wraps_without_restarting(choice_host, clock, monkeypatch):
    rt, main = choice_host
    seen = []

    def model(messages, **kwargs):
        seen.append((str(messages), kwargs.get('tools')))
        return reply('合成的收尾')

    monkeypatch.setattr(brain, 'chat', model)

    async def scenario():
        main.start(rt._gate)
        try:
            state, _ = begin(rt, clock[0])
            fa.set_goal('合成目标')
            fa.set_goal('')
            await rt._tick()
            assert not seen
            clock[0] = state['deadline_ms']
            await rt._tick()
            await rt._tick()
            assert activity.load()['state'] == 'ended'
            assert len(seen) == 1 and '自由活动收尾' in seen[0][0] and not seen[0][1]
            assert [text for _, text in rt._loop.sent] == ['合成的收尾']
            assert autonomy_state.load()['phase'] == 'waiting'
        finally:
            assert (await main.stop(2))['clean']

    asyncio.run(scenario())


@pytest.mark.parametrize('first', [True, False])
def test_no_new_request_in_final_seconds(choice_host, clock, monkeypatch, first):
    rt, main = choice_host
    seen = []

    def model(messages, **kwargs):
        seen.append(str(messages))
        clock[0] = activity.load()['deadline_ms'] - 4879
        return reply(calls=[('current_time', {})]) if len(seen) == 1 else reply('多余')

    monkeypatch.setattr(brain, 'chat', model)

    async def scenario():
        main.start(rt._gate)
        try:
            state, _ = begin(rt, clock[0])
            clock[0] = state['deadline_ms'] - (4879 if first else 25000)
            await rt._tick()
            await rt._tick()
            assert len(seen) == (0 if first else 1)
            assert rt._review.calls['current_time'] == (0 if first else 1)
            assert not activity.load()['failures'] and not activity.load()['ended_ms']
        finally:
            assert (await main.stop(2))['clean']

    asyncio.run(scenario())


def idea(body, **fields):
    return intentions.save(dict(body=body, **fields), expected_revision=0, source='fixture')


def test_explicit_activity_goal_gets_one_local_guide_hint(clock):
    rt = fa.Runtime(turn_loop=_FakeLoop(), now=lambda: clock[0])
    state, context = begin(rt, clock[0])
    fa.set_goal("继续核对视频字幕和分镜")
    prompt = rt._prompt(activity.load(), context=context)
    assert prompt.count('read_method(name="library", section="视频与片源")') == 1
    assert "要先校验来源地址" not in prompt
    denied = context.narrow({"current_time"})
    assert 'read_method(name="library"' not in rt._prompt(activity.load(), context=denied)


@pytest.fixture
def choice_host(clock):
    config.patch_config(dict(intention_wake_enabled=True, llm_model='fixture',
                             llm_base_url='https://example.invalid', llm_context_window=850000,
                             llm_max_tokens=4096), persist=False)
    loop = _FakeLoop()
    main = loop.main_runtime = MainRuntime(windows=ChatWindows())
    rt = fa.Runtime(turn_loop=loop, now=lambda: clock[0])
    rt._gate = OutboundGate('standalone')
    return rt, main


def test_choice_rotates_only_across_windows_that_showed_an_idea(clock, choice_host, monkeypatch):
    rt, main = choice_host
    ideas = [idea('仅展开后才读正文', title=f'想法{i}\n短标题') for i in range(4)]
    ideas.append(idea('无标题摘要' + '甲' * 160 + '过长尾部', reason='不展示原因'))
    for state in ('paused', 'closed'):
        idea('不入选' + state, state=state)
    idea('不入选有条件的意向', conditions=[dict(kind='event', spec=dict(key='launch'))])
    requests = []

    def model(messages, **kwargs):
        requests.append([m.get('content') for m in messages if m['role'] == 'user'])
        return reply('本次另选方向')

    monkeypatch.setattr(brain, 'chat', model)

    async def scenario():
        main.start(rt._gate)
        try:
            # 五个候选共三页。每次选题中间隔一个已有目标段和一个没有交模的段。
            for i, (day, hour) in enumerate(((2, 22), (3, 9), (3, 22), (4, 9), (4, 22), (5, 9), (5, 22))):
                clock[0] = _at(2026, 1, day, hour)
                state, ctx = begin(rt, clock[0])
                if i % 3 == 1:
                    fa.set_goal(NEW)
                    await rt._step(activity.load())
                elif i % 3 == 0:
                    activity_notes.write('self', '', '上次已完成底稿', session_id=state['session_id'])
                    prompt = rt._prompt(state, context=ctx)
                    assert prompt == rt._prompt(state, context=ctx)
                    await rt._step(state)
                    assert prompt in requests[-1]
                    cleared()
            await rt._step(activity.load())  # 同段再选仍是原页，不能继续推送下一页。
        finally:
            assert (await main.stop(2))['clean']

    asyncio.run(scenario())
    assert len(requests) == 6
    assert not any(row['id'] in str(requests[1::2]) for row in ideas)
    shown = []
    for messages in requests[::2]:
        prompt, = [text for text in messages if text.startswith('【自由活动·选目标】')]
        current = [row for row in ideas if row['id'] in prompt]
        assert 1 <= len(current) <= 2
        for row in current:
            assert prompt.count(row['id']) == 1
            assert (row['title'].replace('\n', ' ') or '无标题摘要') in prompt
            shown.append(row['id'])
        assert '上次已完成底稿' in prompt and '非委托' in prompt and '可略过' in prompt
        assert all(text not in prompt for text in ('不入选', '仅展开后才读正文', '过长尾部', '不展示原因'))
    assert sorted(shown) == sorted(row['id'] for row in ideas)
    assert not db.scalar('SELECT count(*) FROM intention_events')


def test_choice_requires_current_activity_identity_permissions_and_switches(clock):
    config.patch_config(dict(intention_wake_enabled=True), persist=False)
    rt = fa.Runtime(turn_loop=_FakeLoop(), now=lambda: clock[0])
    row = idea('授权内的想法731')
    state, ctx = begin(rt, clock[0])
    assert row['body'] in rt._prompt(state, context=ctx)
    for denied in (None, replace(ctx, actor='other'), replace(ctx, where_key='other'),
                   replace(ctx, skill_origin='task:other'), replace(ctx, memory_scope='none'),
                   ctx.narrow({GOAL}), ctx.narrow({'intentions'}),
                   replace(ctx, permission_check=lambda name: name != GOAL),
                   replace(ctx, permission_check=lambda name: name != 'intentions')):
        assert row['body'] not in rt._prompt(state, context=denied)
    assert row['body'] not in rt._prompt(state, context=ctx, can_set=False)
    for changed in (dict(goal=NEW), dict(ended_ms=clock[0]), dict(deadline_ms=clock[0]),
                    dict(deadline_ms=None), dict(state='wrapping'), dict(started_ms=clock[0] + 1)):
        assert row['body'] not in rt._prompt({**state, **changed}, context=ctx)
    for switch in ('intention_wake_enabled', 'free_activity_enabled'):
        config.patch_config({switch: False}, persist=False)
        assert row['body'] not in rt._prompt(state, context=ctx)
        config.patch_config({switch: True}, persist=False)

    assert fa.grant_trusted(5, owner='123', session='private:123')['ok']
    granted = activity.load()
    current = rt._context(granted, None, execution.Budget())
    assert row['body'] not in rt._prompt(granted, context=ctx)
    assert row['body'] in rt._prompt(granted, context=current)
    assert row['body'] not in rt._prompt(granted, context=replace(current, permission_check=None))
    assert fa.grant_trusted(5, owner='123', session='private:123')['ok']
    assert row['body'] not in rt._prompt(activity.load(), context=current)
    fa.stop_now()
    assert fa.resume_now()['ok']
    revoked = activity.load()
    assert row['body'] not in rt._prompt(revoked, context=rt._context(revoked, None, execution.Budget()))


def test_choice_ignores_missing_window_and_tracks_only_current_conditions(clock):
    config.patch_config(dict(intention_wake_enabled=True), persist=False)
    rt = fa.Runtime(turn_loop=_FakeLoop(), now=lambda: clock[0])
    state, ctx = begin(rt, clock[0])
    condition = dict(kind='person', spec=dict(uid='731'))
    row = idea('修订条件731', conditions=[condition])
    assert row['id'] not in rt._prompt(state, context=ctx)
    intentions.save(dict(id=row['id'], conditions=[]), expected_revision=1, source='fixture')
    assert row['id'] in rt._prompt(state, context=ctx)
    assert row['id'] not in rt._prompt(dict(state, session_key=''), context=ctx)
    intentions.save(dict(id=row['id'], conditions=[condition]), expected_revision=2, source='fixture')
    assert row['id'] not in rt._prompt(state, context=ctx)


@pytest.mark.parametrize('rebuild', [False, True])
def test_choice_is_temporary_and_only_revised_ideas_can_reappear_in_same_activity(choice_host, monkeypatch, rebuild):
    rt, main = choice_host
    row = idea('原始想法731')
    requests = []

    def model(messages, **kwargs):
        requests.append(str(messages))
        if len(requests) == 1:
            return reply(calls=[('current_time', {})])
        if len(requests) == 4:
            intentions.save(dict(id=row['id'], state='paused'), expected_revision=2, source='fixture')
            return reply(calls=[('current_time', {})])
        return reply('本次另选方向')

    monkeypatch.setattr(brain, 'chat', model)

    async def scenario():
        main.start(rt._gate)
        try:
            if rebuild:
                notify = main._session.notify_submitted

                def rebuild_once(request):
                    monkeypatch.setattr(main._session, 'notify_submitted', notify)
                    raise brain._RebuildRequest()

                monkeypatch.setattr(main._session, 'notify_submitted', rebuild_once)
            await rt._tick()
            await rt._tick()
            assert len(requests) == 2, fa.status_dict()['last_error']
            assert requests[0].count(row['body']) == 1 and row['body'] not in requests[1]
            await rt._tick()
            assert len(requests) == 3 and row['id'] not in requests[2]
            intentions.save(dict(id=row['id'], body='新想法731'), expected_revision=1, source='fixture')
            await rt._tick()
            assert len(requests) == 5 and row['body'] not in str(requests[3:])
            assert '新想法731' in requests[3] and '新想法731' not in requests[4]
            assert row['id'] not in requests[4]
            cleared()
            stored = str(work_context.load_shared()['messages'])
            assert all(text not in stored for text in (row['id'], row['body'], '新想法731'))
        finally:
            assert (await main.stop(2))['clean']

    asyncio.run(scenario())


@pytest.mark.parametrize('purpose', ['普通聊天', '干活'])
def test_switching_away_from_choice_hides_ideas_even_with_same_identity(clock, purpose):
    config.patch_config(dict(intention_wake_enabled=True), persist=False)
    assert fa.grant_trusted(5, owner='123', session='private:123')['ok']
    rt = fa.Runtime(turn_loop=_FakeLoop(), now=lambda: clock[0])
    state, ctx = begin(rt, clock[0])
    row = idea('只供自由活动选题731')
    session = brain.MainSession()
    requests, callbacks = [], []

    def model(messages, **kw):
        requests.append(str(messages))
        if len(requests) == 1:
            return reply(calls=[('select_execution_source', {'source_id': 'other'})])
        return reply('已处理')

    try:
        submit(session, '同窗输入', context(ctx.actor, ctx.where_key, ctx.grants), model,
               purpose=purpose, event_id='other', memory_block='', on_request_submitted=callbacks.append)
        submit(session, '本段入口', ctx, model, purpose='自由活动', memory_block='',
               defer_activity_prompt=True, activity_brief=lambda: rt._prompt(state, context=ctx))
        assert not session.advance().idle and session.advance().idle
        assert len(requests) == 2 and row['body'] in requests[0]
        assert callbacks and row['body'] not in str((requests[1], callbacks, work_context.load_shared()))
    finally:
        session.close()

def test_unbound_event_is_a_setup_fact_not_a_goal_or_an_event(clock):
    config.patch_config(dict(intention_wake_enabled=True), persist=False)
    rt = fa.Runtime(turn_loop=_FakeLoop(), now=lambda: clock[0])
    state, ctx = begin(rt, clock[0])
    row = idea('不能当作已发生', conditions=[dict(kind='event', spec=dict(key='flower'))])
    shown = set()
    assert '未登记观察' not in rt._prompt(state, context=ctx.narrow({GOAL, "intentions"}))
    first = rt._prompt(state, context=ctx, shown_ideas=shown)
    assert '未登记观察' in first and row['body'] not in first and row['id'] not in first
    assert '未登记观察' not in rt._prompt(state, context=ctx, shown_ideas=shown)
    intentions.save(dict(id=row['id'], state='paused'), expected_revision=1, source='fixture')
    assert '未登记观察' not in rt._prompt(state, context=ctx)
    assert not db.scalar('SELECT count(*) FROM intention_events')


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



def test_handoff_is_between_turns_and_excludes_video_wait(choice_host, clock, monkeypatch):
    rt, _ = choice_host
    now = [0.0]
    rt._monotonic = lambda: now[0]
    state, _ = begin(rt, clock[0])
    deadline = state["deadline_ms"]
    observed = []

    async def drive(*, context, checkpoint, **kwargs):
        budget = context.budget
        checkpoint("model")
        now[0] += 894
        with budget.suspend_deadline():
            now[0] += 25
        checkpoint("activity_boundary")
        observed.append(budget.check())
        assert observed[-1] > 120
        now[0] += 20
        checkpoint("model_done")
        checkpoint("tool:current_time")
        checkpoint("tool_done:current_time")
        with pytest.raises(brain.ThinkStopped):
            checkpoint("activity_boundary")
        assert budget.check() > 120
        now[0] = (deadline - state["started_ms"]) / 1000
        with pytest.raises(execution.BudgetExceeded):
            budget.check()
        return brain.Thought(rounds=1, stopped=True)

    monkeypatch.setattr(rt, "_run_thought", drive)
    asyncio.run(rt._step(state))
    assert observed and activity.load()["failures"] == 0


def test_review_offers_facts_once_per_trigger_without_writing(choice_host, clock, monkeypatch):
    rt, _ = choice_host
    state, _ = begin(rt, clock[0])
    before = [db.scalar("SELECT count(*) FROM " + name) for name in
              ("activity_notes", "experiences", "skill_versions", "intentions")]

    async def drive(*, activity_brief, **kwargs):
        hint = "【自由活动回看"
        assert hint not in activity_brief()
        for _ in range(2):
            activity_brief.observe("open_video", False)
        first = activity_brief()
        assert hint in first and "open_video" in first and "失败2次" in first
        assert hint in activity_brief()  # request rebuilt, not consumed
        activity_brief.submitted()
        assert hint not in activity_brief()
        for _ in range(10):
            activity_brief.observe("command_status", True)
        assert "command_status" in activity_brief()
        activity_brief.submitted()
        clock[0] = state["deadline_ms"] - 90000
        assert "未完成" in activity_brief() and hint in activity_brief()
        activity_brief.submitted()
        assert hint not in activity_brief()
        return brain.Thought(rounds=1)

    monkeypatch.setattr(rt, "_run_thought", drive)
    asyncio.run(rt._step(state))
    assert before == [db.scalar("SELECT count(*) FROM " + name) for name in
                      ("activity_notes", "experiences", "skill_versions", "intentions")]


def test_real_activity_reads_transient_page_before_soft_handoff(clock, choice_host, monkeypatch):
    rt, main = choice_host
    elapsed = [0.0]
    rt._monotonic = lambda: elapsed[0]
    seen = []

    def model(messages, **kwargs):
        seen.append(str(messages))
        if len(seen) == 1:
            elapsed[0] = 901
            return reply(calls=[("read_method", {"name": "library", "section": "脚本与批处理"})])
        if len(seen) == 2:
            return reply(calls=[("current_time", {})])
        return reply("结束")

    monkeypatch.setattr(brain, "chat", model)

    async def scenario():
        main.start(rt._gate)
        try:
            state, _ = begin(rt, clock[0])
            await rt._step(state)
            assert len(seen) == 2 and "ConvertTo-Json -InputObject" in seen[1]
            assert not activity.load()["failures"] and rt._review.calls["current_time"] == 1
            await rt._step(activity.load())
            assert len(seen) == 3 and "ConvertTo-Json -InputObject" not in seen[-1]
        finally:
            assert (await main.stop(2))["clean"]

    asyncio.run(scenario())


def test_real_activity_review_stays_out_of_shared_history(clock, choice_host, monkeypatch):
    rt, main = choice_host
    seen = []

    def model(messages, **kwargs):
        seen.append(str(messages))
        if len(seen) <= 2:
            return reply(calls=[(GOAL, {"goal": "合成目标" + str(len(seen))})])
        if len(seen) == 3:
            return reply(calls=[("current_time", {})])
        return reply("结束")

    monkeypatch.setattr(brain, "chat", model)

    async def scenario():
        main.start(rt._gate)
        try:
            state, _ = begin(rt, clock[0])
            await rt._step(state)
            assert ["【自由活动回看" in page for page in seen] == [False, False, True, False]
            assert "成功登记目标2次" in seen[2]
            assert "【自由活动回看" not in str(work_context.load_shared())
            assert not db.scalar("SELECT count(*) FROM experiences")
        finally:
            assert (await main.stop(2))["clean"]

    asyncio.run(scenario())
