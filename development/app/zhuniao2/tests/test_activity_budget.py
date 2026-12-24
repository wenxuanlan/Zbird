"""主宿主预算拒绝的合成活动提示不进入共享历史；仅临时库和假模型。"""

import asyncio

import pytest

from zhuniao import brain, config, context_budget, work_context
from zhuniao.chat_windows import ChatWindows
from zhuniao.main_runtime import MainRuntime
from zhuniao.outbound_gate import OutboundGate
from test_daily_impressions_runtime import reply
from test_intention_recall import due, status
from test_main_integration import deps
from test_main_session import context


@pytest.fixture(autouse=True)
def isolated(zb_db):
    config.set_config(config.get_config().with_overrides(workspace_dir=str(zb_db / 'workspace')))


def options(text, model, *, window=50000, deferred=True, memory_block='', reference=''):
    dependencies = deps(model)
    dependencies.config['llm_context_fallback'] = window
    messages = [dict(role='system', content='合成活动')]
    if reference:
        messages.append(dict(role='user', content=reference, _transient=True))
    messages.append(dict(role='user', content=text))
    kw = dict(dependencies=dependencies, messages=messages, memory_block=memory_block,
              shared_context=True, return_conversation=True)
    if deferred:
        kw['defer_activity_prompt'] = True
    return kw


def activity():
    return context('free-activity', 'activity:test')


def test_same_host_repeated_over_budget_then_recovery_uses_only_new_prompt():
    async def check():
        host = MainRuntime(windows=ChatWindows())
        host.start(OutboundGate('service'))
        history = work_context.load_shared()
        requests = []
        observed = []

        def model(messages, **kwargs):
            requests.append(str(messages))
            observed.append(work_context.load_shared()['messages'])
            if len(requests) == 1:
                return reply(calls=[('current_time', {})])
            return reply('合成结束')

        try:
            failures, snapshots = [], []
            for n in range(3):
                prompt = f'预算内不得残留的提示{n}'
                failed = await host.submit_wait(prompt, context=activity(), **options(
                    prompt, model, window=1024, memory_block=f'失败记忆{n}', reference=f'失败引用{n}'))
                failures.append(failed)
                snapshots.append(work_context.load_shared())
            assert not requests
            assert all('context_budget_exceeded' in f.error and not f.rounds for f in failures)
            assert snapshots == [history] * 3
            prompt = '恢复后只提交这一条'
            from zhuniao.tools import TOOLS
            ctx = context('free-activity', 'activity:test', {'current_time': TOOLS['current_time']})
            result = await host.submit_wait(prompt, context=ctx, **options(
                prompt, model, memory_block='恢复记忆', reference='恢复引用'))
            assert not result.error and result.rounds == 2
            assert all(row.count(prompt) == 1 and '不得残留' not in row for row in requests)
            assert all('失败记忆' not in row and '失败引用' not in row for row in requests)
            assert all(row.count('恢复记忆') == row.count('恢复引用') == 1 for row in requests)
            assert requests[0].index('恢复引用') < requests[0].index(prompt) < requests[0].index('恢复记忆')
            for rows in [*observed, work_context.load_shared()['messages']]:
                entry, = [m for m in rows if m['content'] == prompt]
                assert entry['source']['where_key'] == ctx.where_key and entry['source']['input_event_id']
                assert not any(t in str(rows) for t in ('失败记忆', '失败引用', '恢复记忆', '恢复引用'))
            following = '后续普通输入'
            await host.submit_wait(following, context=ctx, **options(following, model, deferred=False))
            assert len(requests) == 3 and requests[-1].count(prompt) == 1 and '不得残留' not in requests[-1]
            assert '恢复记忆' not in requests[-1] and '恢复引用' not in requests[-1]
        finally:
            assert (await host.stop(2))['clean']

    asyncio.run(check())


def test_second_budget_check_still_counts_pending_prompt_and_keeps_identical_user_input(monkeypatch):
    session = brain.MainSession()
    prompt = '【自由活动·继续】这是同文的真实输入'
    seen = []
    estimates = []
    estimate = context_budget.estimate_request

    def too_large_after_hint(messages, *args):
        metrics = estimate(messages, *args)
        estimates.append((str(messages).count(prompt), '【上下文预算提示】' in str(messages)))
        metrics['occupancy'] = 1.1 if estimates[-1][1] else 0.9
        return metrics

    def model(messages, **kwargs):
        seen.append(messages)
        return reply('不会执行')

    monkeypatch.setattr(context_budget, 'estimate_request', too_large_after_hint)
    try:
        session.submit(prompt, context=context(), **options(prompt, model, deferred=False))
        assert 'context_budget_exceeded' in session.advance().settled[0].thought.error
        previous = work_context.load_shared()
        assert [m['content'] for m in previous['messages']] == [prompt]
        session.submit(prompt, context=activity(), **options(prompt, model))
        assert 'context_budget_exceeded' in session.advance().settled[0].thought.error
        assert estimates[-2:] == [(2, False), (2, True)] and not seen
        assert brain.latest_metrics()["hint_in_request"] is False
        assert work_context.load_shared() == previous
    finally:
        session.close()


@pytest.mark.parametrize('next_activity', [False, True])
def test_other_source_cannot_submit_pending_activity_by_preparing_alongside_it(next_activity):
    session = brain.MainSession()
    prompt = '尚未轮到的活动'
    requests = []

    def model(messages, **kwargs):
        requests.append(str(messages))
        return reply('已处理')

    try:
        session.submit(prompt, event_id='parked', context=activity(), **options(
            prompt, model, memory_block='停放记忆', reference='停放引用'))
        session.submit('新到来信', event_id='new', context=context(),
                       **options('新到来信', model, deferred=False, memory_block='来信记忆'))
        first = session.advance()
        assert '新到来信' in requests[0] and prompt not in requests[0]
        assert requests[0].count('来信记忆') == 1
        assert '停放记忆' not in requests[0] and '停放引用' not in requests[0]
        assert prompt not in str(work_context.load_shared())
        if next_activity:
            assert first.idle and not session._snapshot()
            session.submit(prompt, event_id='next-activity', context=activity(), **options(
                prompt, model, memory_block='停放记忆', reference='停放引用'))
            assert session.advance().idle
            assert len(requests) == 2 and requests[1].count(prompt) == 1
            assert requests[1].count('停放记忆') == requests[1].count('停放引用') == 1
            assert str(work_context.load_shared()['messages']).count(prompt) == 1
        else:
            assert first.idle and len(requests) == 1
            session.submit('下一条', context=context(), **options('下一条', model, deferred=False))
            assert session.advance().idle and prompt not in requests[-1]
            assert '停放记忆' not in requests[-1] and '停放引用' not in requests[-1]
        assert not any(t in str(work_context.load_shared()) for t in ('停放记忆', '停放引用', '来信记忆'))
    finally:
        session.close()


def test_intention_page_fit_counts_prompt_but_no_room_does_not_commit(monkeypatch):
    from zhuniao import intention_events

    config.patch_config({'intention_wake_enabled': True}, persist=False)
    batch, _ = due(intention_events)
    session = brain.MainSession()
    prompt = '合成自主机会'
    actor = 'intention:' + batch
    fits = []
    estimate = context_budget.estimate_request

    def limit(messages, *args):
        result = estimate(messages, *args)
        if '【自己的意向线索' in str(messages):
            fits.append(str(messages).count(prompt))
            result['occupancy'] = 1.1
        return result

    monkeypatch.setattr(context_budget, 'estimate_request', limit)
    try:
        session.submit(prompt, context=context(actor, actor), intention_batch=batch,
                       **options(prompt, lambda *a, **kw: pytest.fail('不应提交模型')))
        result = session.advance()
        assert result.idle and result.settled[0].thought.stopped
        assert fits == [1] and status() == ['pending']
        assert prompt not in str(work_context.load_shared())
    finally:
        session.close()
