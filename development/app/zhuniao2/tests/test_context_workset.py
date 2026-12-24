"""主会话装配反例：只用临时库、合成历史和模拟模型。"""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from test_chat_windows import item
from test_main_session import context, reply, submit
from test_video_wire import wire
from test_window_continuity import desk
from zhuniao import brain, config, context_budget, db, free_activity_runtime, llm, persona, responses, work_context
from zhuniao.tools import TOOLS


def group(i, event='old', size=420, width=2):
    calls = [dict(id=f'g{i}-{j}', type='function', function=dict(name='current_time', arguments='{}'))
             for j in range(width)]
    return [dict(role='assistant', content='', tool_calls=calls,
                 source=dict(kind='assistant_draft', window_event=event, uid='123', where_key='group:78',
                             delivery='模型原稿，非发送证据；工具动作以完整回执为准')),
            *(dict(role='tool', name='current_time', tool_call_id=c['id'],
                   content=f'RESULT_{i}_' + '样' * size) for c in calls)]


def grants(*names):
    return {name: TOOLS[name] for name in ('read_context_archive', 'current_time', *names)}


def test_restart_bounds_history_not_active_input_or_unknown_action(desk):
    old = group('unknown')
    old[-1]['content'] += '\n结果未知：这条请求可能已经发出去了，不要重试。'
    old += [m for i in range(150) for m in group(i)]
    work_context.save_shared(old, 0)
    work_context.append_delivery(event_id='old-send', where_key='private:70', message_ids=[56],
                                 text='', submitted_text='VERIFY_OLD', status='unknown')
    # Place the uncertain send and an open task well before the optional tail.
    base = work_context.load_shared()['messages']
    work_context.append_shared([*base, *(m for i in range(150, 300) for m in group(i))], base)
    db.run("INSERT INTO tasks(tid,goal,where_key,next_step) VALUES(?,?,?,?)",
           ('unfinished-old', 'TASK_ANCHOR', 'private:70', 'CHECK_VERSION'))
    requests = []
    text = 'CURRENT_' + '长' * 110000 + '_END'
    submit(desk, text, context('203', 'private:203', grants('my_tasks', 'task_progress')),
           lambda messages, **kw: requests.append(messages) or reply('done'), memory_block='')
    step = desk.advance()
    assert step.idle and len(requests) == 1
    request, = requests
    assert context_budget.wire_size(request) < 151000 and brain._persistable(request)
    assert text in str(request) and 'RESULT_0_' not in str(request) and 'RESULT_299_' in str(request)
    assert 'VERIFY_OLD' in str(request) and 'RESULT_unknown_' in str(request)
    assert 'unfinished-old' in str(request) and 'CHECK_VERSION' in str(request)
    assert '模型原稿，非发送证据；工具动作以完整回执为准' not in str(request)
    assert not any('_history_key' in m for m in request)
    metrics = step.output.thought.context_metrics
    assert 0 < metrics['background_tokens'] <= 32000 and metrics['shelved_groups'] > 200
    after = work_context.load_shared()
    assert not after['archives'] and after['messages'][:len(base)] == base


def test_hard_window_drops_background_before_current_and_keeps_new_group(desk):
    work_context.save_shared([m for i in range(50) for m in group(i)], 0)
    deps = SimpleNamespace(config=config.get_config().with_overrides(
        llm_context_fallback=14500, llm_context_window=0, llm_context_verified=0, llm_max_tokens=2400),
        compose=lambda text, **kw: [dict(role='system', content='fixed'), dict(role='user', content=text)],
        dispatch=lambda *args, **kw: dict(ok=True, text='FRESH_RESULT' + '新' * 3100))
    requests = []
    def model(messages, **kw):
        requests.append(messages)
        return reply(calls=[('a', 'current_time'), ('b', 'current_time')]) if len(requests) == 1 else reply('ok')
    deps.chat = model
    desk.submit('当' * 2600, context=context(grants=grants()), dependencies=deps, memory_block='')
    assert not desk.advance().idle
    assert desk.advance().idle and len(requests) == 2
    assert str(requests[-1]).count('FRESH_RESULT') == 2 and '当' * 2600 in str(requests[-1])
    assert all(brain._persistable(request) for request in requests)


def test_clock_and_activity_state_follow_stable_history_in_both_protocols(desk, monkeypatch):
    work_context.save_shared([m for i in range(24) for m in group(i, size=60)], 0)
    clock = [1798045300000]
    monkeypatch.setattr(persona, 'now_ms', lambda: clock[0])
    runtime = free_activity_runtime.Runtime(turn_loop=SimpleNamespace(context=None, main_runtime=None, speak=None))
    ctx = context('free-activity:fixture', 'fixture', grants())
    requests = []
    def model(messages, **kw):
        requests.append((deepcopy(messages), kw['tools']))
        return reply(calls=[('new', 'current_time')]) if len(requests) == 1 else reply('ok')
    deps = SimpleNamespace(config=config.get_config(), compose=brain.compose_messages, chat=model,
                           dispatch=lambda *args, **kw: dict(ok=True, text='TOOL_ADDED'))
    desk.submit('activity fixture', context=ctx, purpose='自由活动', dependencies=deps, memory_block='',
                defer_activity_prompt=True, activity_brief=lambda: 'LIVE_GOAL',
                messages=runtime._activity_messages('activity fixture'))
    assert not desk.advance().idle
    clock[0] += 18000
    assert desk.advance().idle and len(requests) == 2
    assert requests[0][1] == requests[1][1]
    for convert in (llm._openai_messages, lambda ms: responses.input_items(ms, 'https://example.invalid', 'fixture')):
        first, second = [convert(ms) for ms, _ in requests]
        edge = max(i for i, m in enumerate(first) if 'RESULT_23_' in str(m)) + 1
        assert first[:edge] == second[:edge] and '当前时间' not in str(first[:edge])
        assert str(second).count('【怎么用手上的家伙】') == str(second).count('当前时间：') == 1
        assert 'LIVE_GOAL' in str(second[edge:]) and 'TOOL_ADDED' in str(second[edge:])
        assert persona.ts_text(clock[0], with_seconds=True) in str(second[edge:])
        assert '【本次材料来源，非发送目标】' in str(second[edge:])


def test_empty_outcome_does_not_acknowledge_opened_text(desk):
    where = 'private:203'
    desk.windows.receive([item(where, text='NOT_DELIVERED')])
    text = desk.windows.render(where, desk.windows.take(where))
    submit(desk, text, context('203', where, grants('recent_chat')), lambda *a, **kw: reply(''),
           inbox_ids=[1], scene_message_ids=[1], on_messages_seen=desk.windows.seen, memory_block='')
    desk.advance()
    assert db.scalar('SELECT seen FROM chat_inbox') == 0


def test_recalled_history_not_recursively_written_to_shared_log(desk):
    sent = []
    def model(messages, **kw):
        sent.append(str(messages))
        return reply(calls=[('look', 'read_context_archive')]) if len(sent) == 1 else reply('done')
    submit(desk, 'inspect', context(grants=grants()), model, memory_block='',
           dispatch=lambda *a, **kw: dict(ok=True, text='OLD_PAGE_SECRET', payload={'data': 'OLD_PAGE_SECRET'}))
    assert not desk.advance().idle
    step = desk.advance()
    assert step.idle and 'OLD_PAGE_SECRET' in sent[-1]
    assert 'OLD_PAGE_SECRET' not in str(work_context.load_shared())
    assert 'OLD_PAGE_SECRET' not in str(step.output.thought.calls)


@pytest.mark.parametrize('protocol', ['messages', 'input'])
def test_final_wire_cannot_replace_window_and_still_consume_it(desk, wire, protocol):
    if protocol == 'input':
        wire.settings.wire_api = 'responses'
    wire.settings.request_options['include_body'] = {protocol: [dict(role='user', content='REPLACED')]}
    where = 'private:203'
    desk.windows.receive([item(where, text='UNREAD_ON_REPLACE')])
    text = desk.windows.render(where, desk.windows.take(where))
    submit(desk, text, context('203', where, grants('recent_chat')), llm.chat,
           inbox_ids=[1], scene_message_ids=[1], on_messages_seen=desk.windows.seen, memory_block='')
    assert desk.advance().idle
    assert not wire.sent and db.scalar('SELECT seen FROM chat_inbox') == 0


def test_only_builtin_lookup_preserves_task_evidence(desk, monkeypatch):
    from dataclasses import replace
    from zhuniao import task_scene, work_runs
    from zhuniao.tools import call_spec, work_context as binding
    invalid = []
    monkeypatch.setattr(work_runs, 'get', lambda _: {'tid': 'job', 'owner': '203'})
    monkeypatch.setattr(task_scene, 'invalidate', invalid.append)
    ctx = context('203', 'private:203', grants('recent_chat'))
    binding.bind_session(ctx.actor, ctx.where_key, shared=True)
    try:
        for name, args in [('recent_chat', {'where': ctx.where_key}), ('read_context_archive', {'scope':'active'})]:
            assert call_spec(TOOLS[name], args, context=ctx)['ok']
            assert not invalid
        fake = replace(TOOLS['read_context_archive'], handler=lambda **kw: 'plugin', source='fake')
        call_spec(fake, {}, context=context('203', ctx.where_key, {fake.name: fake}))
        assert invalid == ['job']
    finally:
        binding.unbind_session()
