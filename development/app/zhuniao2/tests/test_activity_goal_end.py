"""Activity goals are scoped to one live window. Synthetic clock, no transport."""
import asyncio
from dataclasses import replace

import pytest

from test_free_activity import _at, _cred, _on, _state, _FakeLoop
from zhuniao import activity_notes, autonomy_state, execution, free_activity as activity, free_activity_runtime as fa
from zhuniao.tools.free_activity import free_activity_goal, free_activity_start


@pytest.fixture
def clock(zb_db, monkeypatch):
    _on(free_activity_windows=['22:00-01:00', '09:00-10:00'])
    now = [_at(2026, 1, 2, 22)]
    monkeypatch.setattr(activity, 'now_ms', lambda: now[0])
    monkeypatch.setattr(fa, 'get_runtime', lambda: None)
    return now


def host(clock, monkeypatch):
    rt = fa.Runtime(turn_loop=_FakeLoop(), now=lambda: clock[0])
    async def idle():
        return False
    async def step(state):
        rt.prompts.append(rt._prompt(state))
    async def wrap(state):
        rt.summaries.append(state['goal'])
        return '本段总结', True
    async def notify(state, line):
        rt.notices.append(line)
    rt.prompts, rt.summaries, rt.notices = [], [], []
    for name, fn in [('_work_tick', idle), ('_step', step), ('_wrap_up', wrap), ('_notify', notify)]:
        monkeypatch.setattr(rt, name, fn)
    return rt


def tick(rt):
    asyncio.run(rt._tick())


def cleared():
    assert activity.load()['goal'] == ''
    assert not activity.load()['goal_scope']
    assert autonomy_state.load()['goal'] == ''
    assert fa.status_dict()['goal'] == ''


def test_goal_registration_reaches_shared_model_and_live_status(clock, monkeypatch):
    """走真实活动时钟、主会话和工具，模型仅返回合成调用。"""
    from zhuniao import brain, config, skills, work_context
    from zhuniao.chat_windows import ChatWindows
    from zhuniao.main_runtime import MainRuntime
    from zhuniao.outbound_gate import OutboundGate
    from test_method_guides import reply

    config.patch_config(dict(llm_model='fixture', llm_base_url='https://example.invalid',
                             llm_context_window=850000, llm_max_tokens=4096), persist=False)
    loop = _FakeLoop()
    main = loop.main_runtime = MainRuntime(windows=ChatWindows())
    rt = fa.Runtime(turn_loop=loop, now=lambda: clock[0])
    rt._gate = OutboundGate('standalone')
    goal = '整理本段的合成图鉴'
    skill = skills.save(dict(title=goal, purpose='编制一个临时图鉴', method='正文只在展开后显示'),
                        expected_revision=0, source='fixture')
    contexts = []
    requests = []
    responses = iter((reply(calls=[('free_activity_goal', {'goal': goal})]),
                      reply('登记好了'), reply('按本段进度继续')))

    def model(messages, **kwargs):
        contexts.append(execution.current())
        requests.append([m.get('content', '') for m in messages])
        return next(responses)

    monkeypatch.setattr(brain, 'chat', model)

    async def scenario():
        main.start(rt._gate)
        try:
            await rt._tick()
            activity_notes.write('self', '', '本段草图731', session_id=activity.load()['session_id'])
            await rt._tick()
            assert len(requests) == 2, fa.status_dict()['last_error']
            assert fa.status_dict()['goal'] == autonomy_state.load()['goal'] == goal
            await rt._tick()
            assert len(requests) == 3
            assert 'free_activity_goal(' in str(requests[0])
            assert '【自由活动·选目标】' in str(requests[0])
            assert str(requests[0]).count('本段草图731') == 1
            assert skill['skill_id'] not in str(requests[0])
            assert all(ctx.skill_origin == 'activity:' + ctx.where_key for ctx in contexts)
            for request in requests[1:]:
                assert '本段草图731' not in str(request)
                assert str(request).count(skill['skill_id']) == 1 and '正文只在展开后显示' not in str(request)
                assert '【自由活动·选目标】' not in str(request)
                assert str(request).count(f'【自由活动·继续】本段目标：{goal}') == 1
            history = str(work_context.load_shared()['messages'])
            assert '本段草图731' not in history
            assert skill['skill_id'] not in history
            assert '【自由活动·选目标】' not in history and '【自由活动·继续】' not in history
        finally:
            assert (await main.stop(2))['clean']

    asyncio.run(scenario())


@pytest.mark.parametrize('restart', [True, False])
def test_deadline_retires_both_copies_and_next_prompt_is_independent(clock, monkeypatch, restart):
    rt = host(clock, monkeypatch)
    tick(rt)
    fa.set_goal('核对晚间清单')
    clock[0] = _at(2026, 1, 3, 0, 15)
    tick(rt)
    assert '核对晚间清单' in rt.prompts[-1]
    if restart:
        rt = host(clock, monkeypatch)
    clock[0] = _at(2026, 1, 3, 1)
    tick(rt)
    assert rt.summaries == ([] if restart else ['核对晚间清单'])
    assert rt.notices == ([] if restart else ['本段总结'])
    cleared()
    assert autonomy_state.load()['phase'] == 'ready'
    clock[0] = _at(2026, 1, 3, 9)
    tick(rt)
    tick(rt)
    assert '核对晚间清单' not in rt.prompts[-1] and '接着上次' not in rt.prompts[-1]


def test_legacy_ended_record_cannot_seed_new_window(clock, monkeypatch):
    _state(state='ended', session_key='old', ended_ms=clock[0]-1, goal='旧计划')
    autonomy_state.update(phase='active', goal='旧计划')
    assert fa.status_dict()['goal'] == ''
    rt = host(clock, monkeypatch)
    tick(rt)
    tick(rt)
    cleared()
    assert '旧计划' not in rt.prompts[-1]


def test_goal_explicitly_set_during_wrap_survives_even_if_same_text(clock, monkeypatch):
    rt = host(clock, monkeypatch)
    tick(rt)
    fa.set_goal('阅读')
    async def replace(state):
        assert state['goal'] == '阅读'
        cleared()
        fa.set_goal('阅读')
        return '完成', True
    monkeypatch.setattr(rt, '_wrap_up', replace)
    clock[0] = _at(2026, 1, 3, 1)
    tick(rt)
    assert rt.notices == ['完成']
    clock[0] = _at(2026, 1, 3, 9)
    newer = host(clock, monkeypatch)
    tick(newer)
    tick(newer)
    assert '阅读' in newer.prompts[-1]
    assert autonomy_state.load()['goal'] == '阅读'


def test_expired_session_and_late_new_grant_get_distinct_goals(clock, monkeypatch):
    rt = host(clock, monkeypatch)
    tick(rt)
    first = activity.load()['session_id']
    fa.set_goal('上段')
    clock[0] = _at(2026, 1, 3, 2)
    assert fa.grant_trusted(10, owner='owner', session='private:owner', goal='新段')['ok']
    tick(rt)
    tick(rt)
    tick(rt)
    assert activity.load()['session_id'] != first
    assert '新段' in rt.prompts[-1] and '上段' not in rt.prompts[-1]
    assert activity.load()['goal'] == autonomy_state.load()['goal'] == '新段'


def test_unknown_effects_remain_blocked_after_expiry(clock, monkeypatch):
    rt = host(clock, monkeypatch)
    tick(rt)
    fa.set_goal('核对事项')
    rt._end_for_unknown('核对回执')
    clock[0] = _at(2026, 1, 3, 9)
    tick(rt)
    assert not rt.prompts and not rt.notices
    state = autonomy_state.load()
    assert state['phase'] == 'unknown' and state['reason'] == '核对回执'
    cleared()


@pytest.mark.parametrize('expired', [False, True])
def test_confirm_unknown_retires_even_a_goal_changed_while_blocked(clock, monkeypatch, expired):
    rt = host(clock, monkeypatch)
    tick(rt)
    fa.set_goal('原目标')
    rt._end_for_unknown('回执不明')
    if expired:
        clock[0] = _at(2026, 1, 3, 2)
    fa.set_goal('待核对时的改动')
    assert not fa.resume_now()['ok'] and autonomy_state.load()['phase'] == 'unknown'
    autonomy_state.update(inflight=True)
    assert not fa.confirm_unknown(source='test', confirmed=True)['ok']
    assert activity.load()['goal'] == '待核对时的改动'
    assert activity.load()['goal_scope'] == ('next' if expired else '')
    autonomy_state.update(inflight=False)
    confirmed = fa.confirm_unknown(source='test', confirmed=True)
    assert confirmed['ok'] and confirmed['autonomy']['still']
    assert confirmed['autonomy']['phase'] == 'waiting'
    cleared()
    assert fa.resume_now()['ok']
    cleared()


def test_resume_cannot_overwrite_a_goal_accepted_before_its_activity_lock(clock, monkeypatch):
    fa.set_goal('旧快照')
    fa.stop_now()
    mutate = activity.mutate

    def before_lock(fn):
        monkeypatch.setattr(activity, 'mutate', mutate)
        fa.set_goal('刚登记')
        return mutate(fn)

    monkeypatch.setattr(activity, 'mutate', before_lock)
    assert fa.resume_now()['ok']
    assert activity.load()['goal'] == autonomy_state.load()['goal'] == '刚登记'


def test_goal_receipts_leave_details_in_payload_and_explain_pending_review(clock):
    from zhuniao import message_provenance

    receipt = free_activity_goal('GOAL731')
    assert receipt['payload']['goal'] == 'GOAL731' and 'GOAL731' not in receipt['text']
    assert '已结束' in free_activity_goal('')['text']
    autonomy_state.update(phase='unknown', reason='回执不明')
    pending = free_activity_goal('GOAL732')
    cred = _cred('123', '开始自由活动', message_id='pending')
    with message_provenance.bind(cred), execution.bind(execution.ExecutionContext('123', 'private:123', {})):
        grant = free_activity_start(minutes=5, goal='GOAL733')
    for result in (pending, grant):
        assert result['ok'] and result['payload']['autonomy']['phase'] == 'unknown'
        assert '核对' in result['text'] and '未启动' in result['text'] and '清空' in result['text']
        assert 'GOAL73' not in result['text']


def test_choice_shows_one_live_self_excerpt_not_an_inherited_goal(clock, monkeypatch):
    rt = host(clock, monkeypatch)
    tick(rt)
    previous = activity.load()['session_id']
    fa.set_goal('上一段的目标731')
    activity_notes.write('self', '', '更早的笔记', session_id=previous)
    note = activity_notes.write('self', '', '前段草稿\n' + '甲' * 110 + '超长尾部',
                                session_id='free-activity:' + previous)
    activity_notes.write('surf', '', '见闻731', session_id=previous)
    activity_notes.write('self', '', '别处的经历', session_id='other')
    activity_notes.write('self', '', '未标来源')
    clock[0] = _at(2026, 1, 3, 9)
    tick(rt)
    tick(rt)
    state = activity.load()
    ctx = rt._context(state, None, execution.Budget())

    def brief():
        return rt._prompt(activity.load(), context=ctx)

    prompt = brief()
    assert '目标未定' in prompt and '意向' in prompt and '换' in prompt
    assert '自述' in prompt and '非待办' in prompt and prompt.count('前段草稿') == 1
    assert '前段草稿 甲' in prompt and '超长尾部' not in prompt
    for old in ('上一段的目标731', '更早的笔记', '见闻731', '别处的经历', '未标来源'):
        assert old not in prompt
    assert activity_notes.update(note, 'self', '', '前段修订')
    assert '前段修订' in brief() and '前段草稿' not in brief()
    current = activity_notes.write('self', '', '本段进度', session_id=state['session_id'])
    activity_notes.write('self', '', '前段补记', session_id=previous)
    assert '本段进度' in brief() and '前段补记' not in brief()
    assert activity_notes.forget(current, 'self')
    assert '前段补记' in brief() and '本段进度' not in brief()
    cleared()


def test_progress_requires_live_authorized_activity_and_note_access(clock, monkeypatch):
    rt = host(clock, monkeypatch)
    tick(rt)
    state = activity.load()
    ctx = rt._context(state, None, execution.Budget())
    with execution.bind(ctx):
        activity_notes.write('self', '', '本段手记731')
    assert '本段手记731' in rt._prompt(state, context=ctx)
    for denied in (None, replace(ctx, actor='other'), replace(ctx, where_key='other'),
                   ctx.narrow({'free_activity_goal'}), replace(ctx, memory_scope='none'),
                   replace(ctx, permission_check=lambda name: name != 'activity_note_list')):
        assert '本段手记731' not in rt._prompt(state, context=denied)
    assert '本段手记731' not in rt._prompt(state, context=ctx, can_set=False)
    assert '本段手记731' not in rt._prompt(dict(state, deadline_ms=clock[0]), context=ctx)
    assert '本段手记731' not in rt._prompt(dict(state, authorization_id='temporary'), context=ctx)

    def unavailable(*args):
        raise RuntimeError('临时库不可用')

    monkeypatch.setattr(activity_notes, 'rows', unavailable)
    assert '目标未定' in rt._prompt(state, context=ctx)


@pytest.mark.parametrize('extend,stop', [(False, True), (True, True), (True, False)])
def test_temporary_activity_does_not_surface_notes_even_after_window_change(clock, monkeypatch, extend, stop):
    rt = host(clock, monkeypatch)
    if extend:
        tick(rt)
        assert fa.grant_trusted(10, owner='123', session='private:123')['ok']
        clock[0] += 11 * activity.MINUTE_MS
        tick(rt)
        # 临时授权时间虽已过，仍在同一个合并段内，不换身份。
        assert rt._context(activity.load(), None, execution.Budget()).actor == '123'
    else:
        clock[0] = _at(2026, 1, 2, 13)
        assert fa.grant(10)['ok']
        tick(rt)
    if stop:
        fa.stop_now()
        assert fa.resume_now()['ok']
    state = activity.load()
    old_session = state['session_id']
    activity_notes.write('self', '', '临时活动手记', session_id=old_session)
    ctx = rt._context(state, None, execution.Budget())
    assert '临时活动手记' not in rt._prompt(state, context=ctx)
    clock[0] = _at(2026, 1, 3, 9)
    tick(rt)
    tick(rt)
    state = activity.load()
    assert state['session_id'] != old_session
    assert not state.get('previous_session_id')
    current = rt._context(state, None, execution.Budget())
    assert (current.actor, current.where_key) == ('free-activity:' + state['session_id'], state['session_id'])
    assert '临时活动手记' not in rt._prompt(state, context=current)
    activity_notes.write('self', '', '固定段新手记', session_id=state['session_id'])
    assert '固定段新手记' in rt._prompt(state, context=current)


@pytest.mark.parametrize('minutes', [10, 15])
def test_scheduled_key_inside_touching_or_overlapping_grant_keeps_identity(clock, monkeypatch, minutes):
    rt = host(clock, monkeypatch)
    clock[0] = _at(2026, 1, 3, 8, 50)
    assert fa.grant_trusted(minutes, owner='123', session='private:123')['ok']
    original = activity.load()['authorization_id']
    clock[0] = _at(2026, 1, 3, 9, 6)
    tick(rt)
    state = activity.load()
    assert state['session_key'].startswith('scheduled:')
    assert state['authorization_id'] == original
    assert rt._context(state, None, execution.Budget()).actor == '123'


def test_new_grant_between_window_lookup_and_begin_is_not_retired(clock, monkeypatch):
    rt = host(clock, monkeypatch)
    tick(rt)
    assert fa.grant_trusted(10, owner='123', session='private:123')['ok']
    clock[0] = _at(2026, 1, 3, 9)
    tick(rt)
    old = activity.load()
    window, key = activity.active_window(old), activity.session_key(old)
    assert fa.grant_trusted(10, owner='456', session='private:456')['ok']
    granted = activity.load()
    rt._begin(old, clock[0], window, key)
    fresh = activity.load()
    assert fresh['authorization_id'] == granted['authorization_id']
    assert fresh['temp_end_ms'] == granted['temp_end_ms']
    assert rt._context(fresh, None, execution.Budget()).actor == '456'


def test_temporary_extension_keeps_live_goal_and_rejects_stale_finish(clock, monkeypatch):
    clock[0] = _at(2026, 1, 2, 13)
    rt = host(clock, monkeypatch)
    kw = dict(owner='owner', session='private:owner')
    assert fa.grant_trusted(10, **kw, goal='查资料')['ok']
    tick(rt)
    old = activity.load()
    clock[0] += 5 * 60000
    assert fa.grant_trusted(15, **kw)['ok']
    clock[0] = old['deadline_ms']
    asyncio.run(rt._finish(old, 'deadline'))
    tick(rt)
    assert activity.load()['session_id'] == old['session_id']
    assert '查资料' in rt.prompts[-1] and not rt.summaries
    clock[0] += 10 * 60000
    tick(rt)
    assert rt.summaries == ['查资料']
    cleared()


def test_still_does_not_keep_expired_goal_or_start_work(clock, monkeypatch):
    rt = host(clock, monkeypatch)
    tick(rt)
    fa.set_goal('休息前的目标')
    fa.stop_now()
    tick(rt)
    assert activity.load()['goal'] == '休息前的目标'
    clock[0] = _at(2026, 1, 3, 1)
    tick(rt)
    cleared()
    assert autonomy_state.load()['still'] and not rt.prompts and not rt.notices
