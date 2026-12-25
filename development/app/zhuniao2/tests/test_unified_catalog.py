"""Fold definitions, never grants. No live QQ / network / command tools."""
from dataclasses import replace

import pytest
from zhuniao.work_grants import WRITE_TOOLS
from catalog_helpers import capabilities, directory, schemas_by_name
from test_chat_windows import item
from test_daily_impressions_runtime import reply
from test_main_session import context, submit
from test_window_continuity import desk
from zhuniao import brain, context_budget, execution, llm, responses, work_context
from zhuniao.tools import ToolSpec, tool_snapshot
from zhuniao.tools.qq_actions import project


def test_same_folded_menu_for_every_window_notice_and_activity(desk):
    grants = tool_snapshot()
    menus = []
    def model(messages, **kw):
        schemas = schemas_by_name(kw['tools'])
        assert capabilities(messages, kw['tools']) == (set(project(grants)) - WRITE_TOOLS) | {'chat_inbox'}
        assert str(messages).index('【可查的工具目录') < str(messages).index('【本次材料来源，非发送目标】')
        menus.append((schemas, directory(messages), set(execution.current().grants), brain.latest_metrics()))
        return reply('略过')
    for actor, where in [('203', 'private:203'), ('304', 'group:78'), ('free-activity:x', 'x'),
                         ('window-notice', 'local:inbox')]:
        notice = where == 'local:inbox'
        if notice:
            desk.windows.receive([item('group:77', 91, text='UNOPENED')])
        submit(desk, 'fixture', context(actor, where, grants), model, window_notice=notice, memory_block='')
        assert desk.advance().idle
    assert len(menus) == 4
    for schemas, index, actual, metrics in menus:
        assert (schemas, index) == menus[0][:2] and actual == (set(grants) - WRITE_TOOLS)
        assert {'read_file', 'search_files', 'command_status', 'run_command', 'recent_chat', 'chat_inbox', 'load_tools'} <= schemas.keys()
        assert set(schemas) - {'load_tools'} | set(index) == (set(project(grants)) - WRITE_TOOLS) | {'chat_inbox'}
        assert 'calendar_list' in index and 'calendar_list' not in schemas
        assert 'select_execution_source' not in index
        assert metrics['deferred_tools'] == len(index) and metrics['catalog_tokens_estimate'] > 0
        assert metrics['tools_tokens'] + metrics['catalog_tokens_estimate'] < 0.5 * context_budget.estimate_request(
            [], [s.schema() for s in grants.values()], 1, {})['tools_tokens']
    assert '【可查的工具目录' not in str(work_context.load_shared())


def test_shared_expansion_across_interruptions_resets_at_settlement(desk):
    grants = tool_snapshot()
    requests, actions = [], []
    names = ['calendar_list', 'web_read']
    def model(messages, **kw):
        requests.append((schemas_by_name(kw['tools']), directory(messages)))
        for converted in (llm._openai_messages(messages), responses.input_items(messages, 'https://example.invalid', 'test')):
            assert directory(converted) == directory(messages)
        if len(requests) == 1:
            return reply(calls=[('load_tools', {'names': names})])
        if len(requests) == 2:
            return reply(calls=[('calendar_list', {})])
        return reply('done')
    def dispatch(spec, args, context):
        actions.append((spec, set(context.grants)))
        return {'ok': True, 'text': 'RESULT'}
    for actor, where in [('203','private:203'), ('301','group:12')]:
        submit(desk, 'input', context(actor, where, grants), model, dispatch, memory_block='')
        assert not desk.advance().idle
    assert desk.advance().idle
    submit(desk, 'new', context('203', 'private:203', grants), model, dispatch, memory_block='')
    assert desk.advance().idle
    assert actions == [(grants['calendar_list'], (set(grants) - WRITE_TOOLS))]
    assert len(requests) == 4
    for i, (schemas, index) in enumerate(requests):
        assert index == requests[0][1]
        for name in names:
            if i in (1,2):
                assert schemas[name] == grants[name].schema()
            else:
                assert name not in schemas and name in index


def test_guessed_tools_and_same_batch_parallel_calls_never_execute_before_expansion(desk):
    actions, requests = [], []
    def model(messages, **kw):
        requests.append((messages, schemas_by_name(kw['tools'])))
        if len(requests) == 1:
            return reply(calls=[('load_tools', {'names':['web_read']}), ('web_read', {'url':'HIDDEN_ARGUMENT'}),
                                ('web_read', {'url':'OTHER'}), ('calendar_list', {})])
        return reply('done')
    def dispatch(spec, args, context):
        actions.append(spec.name)
        return {'ok': True, 'text': 'bad'}
    submit(desk, 'inspect', context(grants=tool_snapshot()), model, dispatch, memory_block='')
    assert not desk.advance().idle and desk.advance().idle
    assert not actions and 'HIDDEN_ARGUMENT' not in str(work_context.load_shared())
    followup, schemas = requests[1]
    assert {'calendar_list','web_read'} <= schemas.keys()
    assert brain._persistable(followup) and sum(m['role'] == 'tool' for m in followup) == 4
    assert '未授予工具' not in str(followup)


def test_expansion_is_not_a_failed_media_operation(desk):
    calls, requests = [], []
    def model(messages, **kw):
        requests.append((messages, schemas_by_name(kw['tools'])))
        if len(requests) == 1:
            return reply(calls=[('open_video', {}), ('read_image', {})])
        return reply('done')
    submit(desk, 'inspect', context(grants=tool_snapshot()), model,
           lambda spec, *a, **kw: calls.append(spec) or {}, memory_block='')
    assert not desk.advance().idle and desk.advance().idle
    assert not calls and {'open_video', 'read_image'} <= requests[1][1].keys()
    results = [m['content'] for m in requests[1][0] if m['role'] == 'tool']
    assert len(results) == 2 and all('未执行' in text for text in results)
    assert '生成失败' not in str(results) and '未能附上' not in str(results)


def test_cancel_after_load_does_not_dispatch_or_keep_expansion(desk):
    ctx = context(grants=tool_snapshot())
    requests = []
    def model(messages, **kw):
        requests.append(schemas_by_name(kw['tools']))
        if len(requests) == 1:
            return reply(calls=[('load_tools', {'names':['web_read']})])
        return reply('done')
    def dispatch(*a, **kw):
        pytest.fail('no real tool requested')
    submit(desk, 'inspect', ctx, model, dispatch, memory_block='')
    assert not desk.advance().idle and 'web_read' in desk.process.expanded_tools
    ctx.budget.cancel()
    result = desk.advance()
    assert result.idle and result.settled[0].thought.stopped
    submit(desk, 'other', context(grants=tool_snapshot()), model, dispatch, memory_block='')
    assert desk.advance().idle and len(requests) == 2 and 'web_read' not in requests[-1]


def test_new_parameters_reach_activity_before_soft_handoff_but_reloading_does_not_delay_it(desk):
    requests = []
    def model(messages, **kw):
        requests.append(schemas_by_name(kw['tools']))
        return reply(calls=[('load_tools', {'names': ['calendar_list']})])
    def checkpoint(stage):
        if stage == 'activity_boundary':
            raise brain.ThinkStopped()
    submit(desk, 'step', context('free', 'activity', tool_snapshot()), model,
           memory_block='', purpose='自由活动', defer_activity_prompt=True,
           activity_brief=lambda: 'brief', checkpoint=checkpoint)
    assert not desk.advance().idle
    assert not desk.advance().idle
    step = desk.advance()
    assert step.idle and step.settled[0].thought.stopped
    assert len(requests) == 2 and 'calendar_list' not in requests[0] and 'calendar_list' in requests[1]


def test_initial_notice_can_expand_without_reading_or_executing(desk):
    desk.windows.receive([item('group:77', 91, text='UNOPENED_BODY')])
    requests = []
    def model(messages, **kw):
        requests.append((messages, schemas_by_name(kw['tools'])))
        assert 'UNOPENED_BODY' not in str(messages) and '【聊天通知】' in str(messages)
        assert str(messages).index('【可查的工具目录') < str(messages).index('【本次材料来源，非发送目标】')
        assert execution.current().delegated_child(['calendar_list']).grants.keys() == {'calendar_list'}
        if len(requests) == 1:
            return reply(calls=[('load_tools', {'names':['calendar_list']})])
        return reply('略过')
    submit(desk, 'notice', context('window-notice', 'local:inbox', tool_snapshot()), model,
           window_notice=True, memory_block='')
    assert not desk.advance().idle and desk.advance().idle
    assert len(requests) == 2 and 'calendar_list' not in requests[0][1] and 'calendar_list' in requests[1][1]
    assert desk.windows.unread()[0]['n'] == 1


@pytest.mark.parametrize('names', [[], 'web_read', [1], ['web_read', 'missing'], ['web_read', 'filtered']])
def test_invalid_load_is_atomic(desk, names):
    menus = []
    def model(messages, **kw):
        menus.append((schemas_by_name(kw['tools']), directory(messages)))
        return reply(calls=[('load_tools', {'names': names})]) if len(menus) == 1 else reply('done')
    grants = dict(tool_snapshot(), filtered=ToolSpec('filtered', 'hidden', lambda: None))
    submit(desk, 'test', context(grants=grants), model, memory_block='', tool_filter=lambda n: n != 'filtered')
    assert not desk.advance().idle
    step = desk.advance()
    assert step.idle and not step.settled[0].thought.calls[0]['ok']
    assert menus[0] == menus[1] and 'filtered' not in menus[0][1] and 'web_read' not in menus[1][0]


def test_revoked_after_expansion_does_not_run_or_appear_again(desk):
    revoked, requests, actions = set(), [], []
    name = 'calendar_list'
    ctx = replace(context(grants=tool_snapshot()), permission_check=lambda n: n not in revoked)
    def model(messages, **kw):
        requests.append((schemas_by_name(kw['tools']), directory(messages)))
        if len(requests) == 1:
            return reply(calls=[('load_tools', {'names':[name]})])
        if len(requests) == 2:
            revoked.add(name)
            return reply(calls=[(name, {})])
        return reply('done')
    submit(desk, 'test', ctx, model, lambda spec, *a, **kw: actions.append(spec.name) or {}, memory_block='')
    assert not desk.advance().idle and not desk.advance().idle and desk.advance().idle
    assert not actions and name in requests[1][0]
    assert name not in requests[2][0] and name not in requests[2][1]


def test_same_named_plugin_is_not_treated_as_a_loader(desk):
    spec = ToolSpec('load_tools','existing', lambda: None)
    grants = dict(tool_snapshot(), load_tools=spec)
    calls = []
    def model(messages, **kw):
        assert schemas_by_name(kw['tools'])['load_tools'] == spec.schema() and not directory(messages)
        return reply('done') if calls else reply(calls=[('load_tools', {})])
    submit(desk, 'test', context(grants=grants), model,
           lambda s, *a, **kw: calls.append(s) or dict(ok=True, text='ok'), memory_block='')
    assert not desk.advance().idle and desk.advance().idle
    assert calls == [spec]
