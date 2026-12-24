"""Synthetic requests only. Exercise the HTTP boundary, not global usage deltas."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json

import httpx
import pytest

from zhuniao import brain, db, execution, free_activity_runtime, llm, message_provenance, model_usage
from zhuniao import task_dashboard, task_scene, tasks, work_runs
from zhuniao.chat_windows import ChatWindows, NOTICE
from zhuniao.outbound_gate import OutboundGate
from zhuniao.tools import TOOLS
from test_chat_task_continuation import owner_context, receipt, start
from test_chat_windows import say, host, item, reply, wait_for, notice as drive_notice


@pytest.fixture
def wire(zb_db, monkeypatch):
    """No networking, paid models, call logging or real credentials."""
    cfg = llm.LLMSettings('https://example.invalid/v1', 'dummy-key', 'fixture')
    monkeypatch.setattr(llm, 'settings', lambda: cfg)
    monkeypatch.setattr(llm, '_log_call', lambda *a: None)
    monkeypatch.setattr(model_usage, '_usage', {})
    responses = []
    def post(request):
        return responses.pop(0)
    client = httpx.Client
    monkeypatch.setattr(httpx, 'Client', lambda **kw: client(transport=httpx.MockTransport(post), **kw))
    return responses


def response(prompt=24, output=5, cached=10):
    return httpx.Response(200, json={**reply(text='ok'), 'usage': {
        'prompt_tokens': prompt, 'completion_tokens': output, 'prompt_cache_hit_tokens': cached}})


REQUEST = [{'role': 'user', 'content': 'DUMMY_PRIVATE_CONTENT'}]


def test_retry_is_one_extra_http_attempt_and_failure_has_three_gaps(wire, monkeypatch):
    monkeypatch.setattr(llm.time, 'sleep', lambda _: None)
    wire.extend([httpx.Response(503), response()])
    assert llm.chat(REQUEST) == 'ok'
    usage = model_usage.snapshot()['other']
    assert (usage['attempts'], usage['returned'], usage['failed'], usage.get('retries')) == (2, 1, 1, 1)
    assert usage['missing_input'] == usage['missing_cached'] == usage['missing_output'] == 1
    assert usage['input'] == 24


def test_malformed_reply_still_reports_received_usage_and_partial_gaps(wire):
    wire.append(httpx.Response(200, json={'usage': {'prompt_tokens': 11}}))
    with pytest.raises(llm.LLMError):
        llm.chat(REQUEST, retries=0)
    usage = model_usage.snapshot()['other']
    assert usage['input'] == 11 and usage['failed'] == 1 and usage['missing_input'] == 0
    assert usage['missing_output'] == usage['missing_cached'] == 1


def test_meter_fault_does_not_retry_or_skip_budget_settlement(wire, monkeypatch):
    ctx = owner_context(monkeypatch)
    def broken(*a, **kw):
        raise RuntimeError('statistics unavailable')
    wire.append(httpx.Response(200, json={**reply(text='ok'), 'usage': {
        'prompt_tokens': 11, 'completion_tokens': 3, 'total_tokens': 14}}))
    monkeypatch.setattr(model_usage, 'finish', broken)
    with execution.bind(ctx):
        assert llm.chat(REQUEST) == 'ok'
    assert ctx.budget.calls == 1 and ctx.budget.tokens == 14


def test_database_write_failure_drops_only_task_receipt(wire, monkeypatch):
    ctx = owner_context(monkeypatch)
    tid = start(ctx)['tid']
    run = work_runs.by_tid(tid)
    work_runs.update(run['id'], status='running')
    def broken(*args, **kwargs):
        raise OSError('statistics unavailable')
    monkeypatch.setattr(db, 'tx', broken)
    wire.append(response())
    with execution.bind(replace(ctx, id=run['id'])):
        assert llm.chat(REQUEST) == 'ok'
    assert model_usage.snapshot()['work']['returned'] == 1
    assert model_usage.for_tasks([tid]) == {}


def test_task_attribution_requires_exact_source_and_run(wire, monkeypatch):
    ctx = owner_context(monkeypatch)
    tid = start(ctx)['tid']
    run = work_runs.by_tid(tid)
    work_runs.update(run['id'], status='running')
    wire.extend([response(), response(100), response(101), response(102), response(103)])
    worker = replace(ctx, id=run['id'])
    with execution.bind(worker):
        llm.chat(REQUEST)
    for invalid in [ctx, replace(worker, where_key='group:51'), replace(worker, actor='other')]:
        with execution.bind(invalid):
            llm.chat(REQUEST)
    with execution.bind(worker):
        llm.chat(REQUEST, session_key='health')
    assert model_usage.snapshot().get('work', {}).get('input') == 24
    assert model_usage.snapshot()['other']['input'] == 303
    assert model_usage.snapshot()['health']['input'] == 103
    monkeypatch.setattr(model_usage, '_usage', {})
    usage = model_usage.for_tasks([tid, 'unknown'])
    assert list(usage) == [tid] and list(usage[tid]) == ['work']
    assert usage[tid]['work']['input'] == 24
    assert all(type(v) is int for v in usage[tid]['work'].values())


def test_run_with_foreign_tid_cannot_pollute_task(wire, monkeypatch):
    ctx = owner_context(monkeypatch)
    tid = start(ctx)['tid']
    foreign = tasks.create('外部任务', who='guest', where_key='private:456')['tid']
    run = work_runs.by_tid(tid)
    db.meta_set(work_runs.KEY_PREFIX + run['id'], json.dumps(dict(run, tid=foreign, status='running')))
    wire.append(response())
    with execution.bind(replace(ctx, id=run['id'])):
        assert llm.chat(REQUEST) == 'ok'
    assert model_usage.snapshot()['work']['attempts'] == 1
    assert not model_usage.for_tasks([tid, foreign])


def test_task_meter_is_atomic_and_strips_non_numeric_meta(wire, monkeypatch):
    ctx = owner_context(monkeypatch)
    tid = start(ctx)['tid']
    run = work_runs.by_tid(tid)
    work_runs.update(run['id'], status='running')
    wire.extend(response(30) for _ in range(8))
    def call(_):
        with execution.bind(replace(ctx, id=run['id'])):
            return llm.chat(REQUEST)
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert list(pool.map(call, range(8))) == ['ok'] * 8
    usage = model_usage.for_tasks([tid])[tid]
    assert usage['work']['attempts'] == 8 and usage['work']['input'] == 240
    data = json.loads(db.meta_get('task_usage:' + tid))
    assert data == usage
    data['work']['PRIVATE'] = 'secret'
    data['chat'] = dict(data['work'], failed=True)
    data['private'] = data['work']
    db.meta_set('task_usage:' + tid, json.dumps(data))
    db.meta_set('task_usage:broken', '{')
    assert model_usage.for_tasks([tid, 'broken']) == {tid: usage, 'broken': {}}
    assert model_usage.for_tasks([]) == {}


def test_registration_ambiguity_or_missing_provenance_stays_global(wire, monkeypatch):
    ctx = owner_context(monkeypatch)
    first = start(ctx)['tid']
    second = start(ctx, mid='2')['tid']
    wire.extend([response(), response()])
    for proof, tids in [(receipt(), (first, second)), (None, (first,))]:
        with execution.bind(ctx), message_provenance.bind(proof), model_usage.chat_turn() as turn:
            llm.chat(REQUEST)
            for tid in tids:
                model_usage.bind_task(tid)
            turn.commit()
    assert model_usage.for_tasks([first, second]) == {}
    assert model_usage.snapshot()['other']['attempts'] == 2


def test_selection_preview_belongs_to_exact_window_and_batch_once(wire):
    w = ChatWindows()
    w.receive([item('private:203')])
    w.receive([item('group:51')])
    for action in ['preview', 'read']:
        wire.append(httpx.Response(200, json={**reply(action, 'private:203'), 'usage': {'prompt_tokens': 12}}))
    assert not drive_notice(w, llm.chat).error
    first, second = w.unread()
    assert not w.take_selection_cost('group:51', second['edge'])
    notice = w.take_selection_cost('private:203', first['edge'])['notice']
    assert notice['attempts'] == 2 and notice['input'] == 24 and notice['missing_output'] == 2
    assert not w.take_selection_cost('private:203', first['edge'])
    w.receive([item('group:51', n=42)])
    wire.append(httpx.Response(200, json=reply('read', 'group:51')))
    assert not drive_notice(w, llm.chat).error
    w.receive([item('group:51', n=43)])
    assert not w.take_selection_cost('group:51', w.unread()[-1]['edge'])


def test_registration_turn_collects_before_and_after_but_never_other_window(wire, monkeypatch):
    ctx = owner_context(monkeypatch)
    tid = start(ctx)['tid']
    w = ChatWindows()
    wire.extend([response(), response(100), response(32), response(45), httpx.Response(503)])
    with execution.bind(ctx), message_provenance.bind(receipt()), model_usage.chat_turn() as turn:
        w.call('chat', llm.chat, REQUEST, raw=True)
        with execution.bind(replace(ctx, where_key='group:51')):
            w.call('chat', llm.chat, REQUEST, raw=True)
        model_usage.bind_task(tid)
        model_usage.bind_task(tid)
        llm.chat(REQUEST)
        w.call('chat', llm.chat, REQUEST, raw=True)
        with pytest.raises(llm.LLMError):
            w.call('chat', llm.chat, REQUEST, raw=True)
        turn.commit()
    usage = model_usage.for_tasks([tid])[tid]
    assert usage['chat']['attempts'] == 3 and usage['chat']['input'] == 69
    assert usage['chat']['failed'] == 1 and usage['chat']['retries'] == 0
    assert usage['chat']['missing_cached'] == 1
    assert usage['other']['input'] == 32
    assert model_usage.snapshot()['chat']['input'] == 169
    assert w.costs()['chat']['missing_output'] == 1
    assert 'DUMMY_PRIVATE_CONTENT' not in json.dumps(usage)


def tool(name, **args):
    result = reply()
    result['choices'][0]['message']['tool_calls'].append(dict(
        id=name, type='function', function=dict(name=name, arguments=json.dumps(args))))
    return result


def test_successful_private_resume_counts_only_its_source(host, wire):
    turn = host.turn
    turn.context = replace(turn.context, grants={**turn.context.grants, 'resume_task': TOOLS['resume_task']})
    private = 'private:203'
    ctx = turn.context.permission('203', private)
    proof = message_provenance.Credential((private, '203', '登记', '甲', False, False, 1, '41'))
    with execution.bind(ctx), message_provenance.bind(proof):
        from zhuniao.tools import task_tools
        tid = task_tools.start_task('本地整理', '整理资料', self_continue=False)['payload']['tid']
    foreign = tasks.create('另一件事', who='456', where_key='private:456')['tid']
    rejected = tool('resume_task', tid=foreign)
    rejected['choices'][0]['message']['tool_calls'][0]['id'] = 'rejected'
    for body in [reply('read', private), rejected,
                 tool('resume_task', tid=tid), say(private,'已续办')]:
        wire.append(httpx.Response(200, json=body))
    host.model = lambda ctx, messages, **kw: llm.chat(messages, **kw)
    async def go():
        turn.start(OutboundGate('service'))
        try:
            host.send(42, '请继续', private, uid='203')
            await wait_for(lambda: len(host.requests) >= 2 and not turn.main_runtime.status()['pending'])
            assert len(host.sent) == 1, (len(host.requests), db.rows('SELECT tool,status,text FROM work_events'))
            assert work_runs.by_tid(tid)['status'] == 'queued'
            assert not work_runs.by_tid(foreign)
        finally:
            assert (await turn.stop())['clean']
    asyncio.run(go())
    usage = model_usage.for_tasks([tid, foreign])
    assert list(usage) == [tid]
    assert usage[tid]['notice']['attempts'] == 1
    assert usage[tid]['chat']['attempts'] == usage[tid]['chat']['missing_input'] == 3


@pytest.mark.parametrize('path', ['direct', 'interruption', 'wait'])
def test_same_request_to_completion(host, wire, monkeypatch, path):
    """Real shared host, tools and clock ticks; fixed synthetic provider reports."""
    turn = host.turn
    grants = {name: TOOLS[name] for name in ('wait_task', 'verify_task', 'finish_task')}
    turn.context = replace(turn.context, grants={**turn.context.grants, **grants})
    runtime = free_activity_runtime.Runtime(turn_loop=turn)
    runtime._deps = lambda: turn.context.model
    private, group = 'private:203', 'group:51'
    notices = iter([private, group])
    accepting = iter([tool('start_task', goal='本地核算 3+4', next_step='相加', delivery_file=''),
                      say('private:203','已登记')])
    work_actions = iter((['wait_task'] if path == 'wait' else []) + ['verify_task', 'finish_task'])

    def model(ctx, messages, **options):
        run = work_runs.get(ctx.id)
        if run:
            cost = (70, 6, 20)
            action = next(work_actions)
            args = dict(wait_task=dict(kind='time', value='2099-01-01T00:00:00+00:00'),
                        verify_task=dict(status='verified', evidence='3+4=7'),
                        finish_task=dict(result='7'))[action]
            body = tool(action, tid=run['tid'], **args)
        elif ctx.where_key == NOTICE:
            cost = (20, 2, 4)
            body = reply('read', next(notices))
        elif ctx.where_key == private:
            cost = (40, 4, 8)
            body = next(accepting)
        else:
            assert ctx.where_key == group
            cost = (100, 3, 30)
            body = say('group:51','群里好')
        p, c, cached = cost
        wire.append(httpx.Response(200, json={**body, 'usage': {
            'prompt_tokens': p, 'completion_tokens': c, 'prompt_cache_hit_tokens': cached}}))
        return llm.chat(messages, **options)

    host.model = model
    async def go():
        runtime._owner_loop = asyncio.get_running_loop()
        runtime._gate = OutboundGate('service')
        turn.start(runtime._gate)
        try:
            host.send(41, '请在本地算 3+4，不外发。', private, uid='203')
            await wait_for(lambda: len(host.sent) == 1 and not turn.main_runtime.status()['pending'])
            run, = work_runs.list_runs()
            if path == 'interruption':
                host.send(42, '合成群插话', group, at_me=True)
                await wait_for(lambda: len(host.sent) == 2 and not turn.main_runtime.status()['pending'])
            if path == 'wait':
                assert await runtime._work_tick()
                assert work_runs.get(run['id'])['status'] == 'waiting'
                count = len(host.requests)
                before = model_usage.snapshot()
                for _ in range(3):
                    assert not await runtime._work_tick()
                assert len(host.requests) == count and model_usage.snapshot() == before
                monkeypatch.setattr(task_scene, 'now_ms', lambda: 4_200_000_000_000)
            assert await runtime._work_tick()
            assert work_runs.get(run['id'])['status'] == 'completed', work_runs.get(run['id'])
            assert tasks.get(run['tid'])['status'] == tasks.DONE
            return run['tid']
        finally:
            assert (await turn.stop())['clean']

    tid = asyncio.run(go())
    summary = model_usage.for_tasks([tid])[tid]
    assert task_dashboard.tables()['tasks'][0]['usage'] == summary
    assert task_scene.view(tasks.get(tid))['usage'] == summary
    total = model_usage.snapshot()
    assert set(summary) == {'notice', 'chat', 'work'}
    def metrics(row):
        return tuple(row[k] for k in ('attempts', 'input', 'output', 'cached'))
    assert metrics(summary['notice']) == (1, 20, 2, 4)
    assert metrics(summary['chat']) == (2, 80, 8, 16)
    assert metrics(summary['work']) == ((3, 210, 18, 60) if path == 'wait' else (2, 140, 12, 40))
    assert metrics(total['notice']) == ((2, 40, 4, 8) if path == 'interruption' else (1, 20, 2, 4))
    assert metrics(total['chat']) == ((3, 180, 11, 46) if path == 'interruption' else (2, 80, 8, 16))
    assert total['work'] == summary['work']
    assert set(total) == set(summary)
    for row in total.values():
        assert row['returned'] == row['attempts']
        assert row['failed'] == row['retries'] == 0
        assert row['missing_input'] == row['missing_output'] == row['missing_cached'] == 0
