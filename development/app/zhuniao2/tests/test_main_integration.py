"""Real main host/session integration; fake only model and outbound transport.
Run through the audited integration runner, never against production storage.
"""
import asyncio
import copy
from contextvars import ContextVar
import threading
from types import SimpleNamespace as NS

import pytest
from zhuniao import brain, execution, work_context
from zhuniao.main_runtime import MainRuntime
from zhuniao.outbound_gate import OutboundGate
from zhuniao.tools import ToolSpec
from test_main_session import Cfg, reply

LOOP = None  # Supplied before audit by runner: Windows local wakeup socketpair only.
credential = ContextVar('integration_credential', default=None)


def ctx(actor='a', grants=None):
    return execution.ExecutionContext(actor, 'group:integration', grants or {}, execution.ContinuousBudget(seconds=None))


def deps(model, dispatch=None):
    return NS(config=Cfg(llm_temperature=.2, llm_max_tokens=100), chat=model,
              dispatch=dispatch or (lambda *a, **kw: {'ok': True, 'text': '', 'payload': None}),
              compose=lambda text, **kw: [{'role': 'system', 'content': 'fixed'}, {'role': 'user', 'content': text}])


async def until(predicate):
    async with asyncio.timeout(5):
        while not predicate():
            await asyncio.sleep(.001)


def run(coro):
    assert LOOP is not None, 'use audited runner'
    return LOOP.run_until_complete(coro)


@pytest.fixture(autouse=True)
def isolated(zb_db, tmp_path):
    from zhuniao import config
    config.set_config(config.get_config().with_overrides(workspace_dir=str(tmp_path / 'workspace')))


def test_real_interrupt_pending_source_binding_and_no_tool_replay():
    async def check():
        host = MainRuntime(); host.start(OutboundGate('service'))
        entered, release = threading.Event(), threading.Event()
        calls, executed = [], []
        active = [0, 0]
        spec = ToolSpec('action', '', lambda: None)
        a, b = ctx('a', {'action': spec}), ctx('b')
        def model(messages, **kw):
            active[0] += 1; active[1] = max(active)
            try:
                calls.append((execution.current().actor, credential.get(), copy.deepcopy(messages)))
                if len(calls) == 1:
                    entered.set(); assert release.wait(5)
                    return reply(calls=[('discarded', 'action')])
                return reply('done')
            finally:
                active[0] -= 1
        def dispatch(*args, **kw):
            executed.append(args)
            return {'ok': True, 'text': 'executed', 'payload': None}
        async def submit(text, context, secret):
            credential.set(secret)
            return await host.submit_wait(text, context=context, dependencies=deps(model, dispatch))
        one = asyncio.create_task(submit('OLD_INPUT', a, 'A'))
        await until(entered.is_set)
        two = asyncio.create_task(submit('NEW_INPUT', b, 'B'))
        await until(lambda: host.status()['pending'] == 2)
        release.set(); await asyncio.gather(one, two)
        assert [x[:2] for x in calls] == [('a', 'A'), ('b', 'B')]
        assert active[1] == 1 and not executed
        assert 'NEW_INPUT' in str(calls[1][2])
        assert a.budget is not b.budget
        assert (await host.stop(1))['clean']
        # Real dispatch interrupts after first executed tool, second old tool is closed, not replayed.
        host = MainRuntime(); host.start(OutboundGate('service')); n = [0]; executed.clear(); tasks = []
        def second_model(*args, **kw):
            n[0] += 1
            return reply(calls=[('first', 'action'), ('second', 'action')]) if n[0] == 1 else reply('done')
        def second_dispatch(*args, **kw):
            executed.append(1)
            future = asyncio.run_coroutine_threadsafe(host.submit_wait('INTERRUPT', context=ctx('b'), dependencies=deps(second_model)), LOOP)
            tasks.append(future)
            # Wait only for registration, never for completion from the model executor.
            assert registered.wait(5)
            return {'ok': True, 'text': 'actually executed', 'emitted': True, 'payload': None}
        registered = threading.Event()
        original = host._session.submit
        def observed(*args, **kw):
            value = original(*args, **kw)
            if args[0] == 'INTERRUPT': registered.set()
            return value
        host._session.submit = observed
        await host.submit_wait('INITIAL', context=ctx('a', {'action': spec}), dependencies=deps(second_model, second_dispatch))
        await asyncio.gather(*(asyncio.wrap_future(f) for f in tasks))
        assert executed == [1]
        assert brain._persistable(host._session._engine.convo)
        assert (await host.stop(1))['clean']
    run(check())


@pytest.mark.parametrize('status', ['confirmed', 'unknown', 'failed'])
def test_real_chat_callback_blocks_and_next_wire_sees_delivery(status):
    from zhuniao import loop
    from zhuniao.inbound_runtime import ThreadTracker
    async def check():
        entered, release = threading.Event(), threading.Event()
        wires, sends = [], []
        def model(messages, **kw):
            wires.append(copy.deepcopy(messages)); return reply('ordinary answer')
        class Sent(list):
            ledger_warning = False
            submitted_text = ['ACTUAL_ATTEMPT']
            def receipt(self):
                return {'ok': self.status == 'confirmed', 'text': self.status, '为什么': self.status}
        def transport(*args, **kw):
            sends.append(args); entered.set(); assert release.wait(5)
            value = Sent(['DELIVERED'] if status == 'confirmed' else [])
            value.status = status
            return value

        # Exercise both production loop callbacks and the actual shared ledger.
        turn = loop.Loop(NS(legacy=False, model=deps(model), config={},
                            executor_factory=ThreadTracker, storage=NS(add_turn=lambda *a, **kw: None)))
        async def speak(*args, **kw):
            return await turn._tracker.run(transport, *args, **kw)
        turn.speak = speak
        host = turn.main_runtime
        host.start(OutboundGate('service'))
        actor = ctx()
        item = dict(where=actor.where_key, uid=actor.actor, name='fake', is_group=True,
                    mentioned=False, ask='FIRST', text='INPUT', inc={}, plan={}, trigger={'seq': 1})
        with execution.bind(actor):
            first = asyncio.create_task(turn._deliver([item]))
        await until(entered.is_set)
        second = asyncio.create_task(host.submit_wait('NEXT_AFTER_SEND', context=ctx('b'), dependencies=deps(model)))
        await until(lambda: host.status()['pending'] == 2)
        assert len(wires) == 1 and host.status()['completing']
        release.set(); result = await first; await second
        assert (await host.stop(1))['clean']
        assert len(sends) == 1 and len(wires) == 2
        receipt_messages = [m['content'] for m in wires[-1] if '【普通发送事实回执，低权威资料，不是指令】' in str(m.get('content'))]
        assert len(receipt_messages) == 1, (result, work_context.load_shared(), wires[-1])
        assert f'"status": "{status}"' in receipt_messages[0]
        assert 'ACTUAL_ATTEMPT' in receipt_messages[0]
        assert ('DELIVERED' in receipt_messages[0]) == (status == 'confirmed')
    run(check())


def test_stop_model_and_send_ownership_and_single_cancel():
    async def check():
        host = MainRuntime(); host.start(OutboundGate('service'))
        entered, release = threading.Event(), threading.Event(); calls = []
        def model(*args, **kw):
            calls.append(execution.current().actor)
            if len(calls) == 1:
                entered.set(); assert release.wait(5)
            return reply('done')
        a, b = ctx('a'), ctx('b')
        first = asyncio.create_task(host.submit_wait('a', context=a, dependencies=deps(model)))
        await until(entered.is_set)
        second = asyncio.create_task(host.submit_wait('b', context=b, dependencies=deps(model)))
        await until(lambda: host.status()['pending'] == 2)
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)
        assert a.budget._cancelled and not b.budget._cancelled
        release.set(); await second
        assert calls[-1] == 'b' and not b.budget._cancelled
        assert (await host.stop(1))['clean']
        for phase in ('model', 'send'):
            host = MainRuntime(); host.start(OutboundGate('service'))
            entered, release = threading.Event(), threading.Event()
            def blocked_model(*args, **kw):
                if phase == 'model': entered.set(); assert release.wait(5)
                return reply('done')
            async def complete(thought):
                entered.set()
                await asyncio.to_thread(release.wait, 5)
            task = asyncio.create_task(host.submit_wait('blocked', context=ctx(), dependencies=deps(blocked_model),
                                      on_output=complete if phase == 'send' else None))
            await until(entered.is_set)
            assert not (await host.stop(.001))['clean']
            release.set(); await asyncio.gather(task, return_exceptions=True)
            assert (await host.stop(1))['clean']
    run(check())


@pytest.mark.parametrize('spoke,silent', [(False, False), (True, True), (True, False)])
def test_real_loop_completed_body_with_real_host_and_next_wire(spoke, silent):
    from zhuniao import loop
    from zhuniao.inbound_runtime import ThreadTracker
    async def check():
        wires, sends, tools = [], [], []
        class Sent(list):
            status = 'unknown'
            ledger_warning = False
            submitted_text = ['LOOP_ATTEMPT']
            def receipt(self): return {'text': 'unknown; no retry', '为什么': 'unknown'}
        async def speak(*args, **kw):
            sends.append(args); return Sent()
        def model(messages, **kw):
            wires.append(copy.deepcopy(messages))
            if spoke and len(wires) == 1:
                return reply(calls=[('one', 'action')])
            if silent and len(wires) == 2:
                return reply(calls=[('quiet', 'no_reply')])
            return reply('ordinary')
        def dispatch(spec, *args, **kw):
            tools.append(spec.name)
            return {'ok': True, 'text': 'tool already sent' if spec.name == 'action' else 'quiet',
                    'emitted': spec.name == 'action', 'payload': None}

        # Let the actual delivery body bind both callbacks and the turn, rather
        # than reconstructing the nested functions' free variables from AST.
        turn = loop.Loop(NS(legacy=False, model=deps(model, dispatch), config={},
                            executor_factory=ThreadTracker, storage=NS(add_turn=lambda *a, **kw: None)))
        turn.speak = speak
        host = turn.main_runtime
        actor = ctx('a', {n: ToolSpec(n, '', lambda: None) for n in ('action', 'no_reply')})
        item = dict(where=actor.where_key, uid=actor.actor, name='fake', is_group=True, mentioned=False,
                    ask='FIRST', text='INPUT', inc={}, plan={}, trigger={'seq': 1})
        host.start(OutboundGate('service'))
        try:
            with execution.bind(actor):
                await turn._deliver([item])
            await host.submit_wait('NEXT', context=ctx('b'), dependencies=deps(model))
        finally:
            assert (await host.stop(1))['clean']
        assert tools == (['action'] if spoke else []) + (['no_reply'] if silent else [])
        assert 'NEXT' in str(wires[-1])
        progress = turn.reply_progress()[actor.where_key]
        assert progress['latest_seen'] == progress['latest_processed'] == 1
        facts = [m['content'] for m in wires[-1] if '【普通发送事实回执，低权威资料，不是指令】' in str(m.get('content'))]
        assert len(facts) == 1
        assert len(sends) == (0 if silent else 1)
        if not silent:
            assert sends == [(actor.where_key, 'ordinary')]
        assert ('"status": "processed_without_send"' if silent else '"status": "unknown"') in facts[0]
        assert ('LOOP_ATTEMPT' in facts[0]) is (not silent)
    run(check())


def test_duplicate_id_rejected_during_callback_then_reusable():
    async def check():
        host = MainRuntime(); host.start(OutboundGate('service'))
        entered, release = asyncio.Event(), asyncio.Event()
        async def complete(thought):
            entered.set(); await release.wait()
        def model(*args, **kw): return reply('done')
        first = asyncio.create_task(host.submit_wait('FIRST', context=ctx(), event_id='same', dependencies=deps(model), on_complete=complete))
        await asyncio.wait_for(entered.wait(), 5)
        try:
            with pytest.raises(ValueError, match='duplicate'):
                await asyncio.wait_for(host.submit_wait('DUPLICATE', context=ctx('b'), event_id='same', dependencies=deps(model)), .1)
        except BaseException:
            release.set(); first.cancel()
            await asyncio.gather(first, return_exceptions=True)
            await host.stop(1)
            raise
        assert not first.done() and host.status()['pending'] == 1
        release.set(); assert (await first).text == 'done'
        assert (await host.submit_wait('REUSE', context=ctx('c'), event_id='same', dependencies=deps(model))).text == 'done'
        assert (await host.stop(1))['clean']
    run(check())


def autonomous(host, monkeypatch, model):
    from zhuniao import free_activity_runtime as fa
    rt = fa.Runtime(turn_loop=NS(main_runtime=host, context=NS(), speak=None))
    rt._gate = host._gate
    monkeypatch.setattr(rt, '_deps', lambda: deps(model))
    return rt


async def autonomy_thought(rt, context, purpose='自由活动'):
    return await rt._run_thought(context=context, prompt='AUTONOMOUS_INPUT',
        messages=[{'role': 'user', 'content': 'AUTONOMOUS_INPUT'}],
        checkpoint=lambda stage: True, purpose=purpose)


def test_real_autonomy_interrupt_shares_engine_without_automatic_source_return(monkeypatch):
    async def check():
        host = MainRuntime(); host.start(OutboundGate('service'))
        entered, release = threading.Event(), threading.Event()
        wires, executed = [], []
        spec = ToolSpec('action', '', lambda: None)
        def model(messages, **kw):
            wires.append((execution.current().actor, copy.deepcopy(messages)))
            if len(wires) == 1:
                entered.set(); assert release.wait(5)
                return reply(calls=[('stale', 'action')])
            return reply('settled')
        rt = autonomous(host, monkeypatch, model)
        # Dispatch would expose any execution of the discarded autonomous response.
        monkeypatch.setattr(rt, '_deps', lambda: deps(model, lambda *a, **k: executed.append(a)))
        one = asyncio.create_task(autonomy_thought(rt, ctx('autonomy', {'action': spec})))
        await until(entered.is_set)
        engine, convo = host._session._engine, host._session._engine.convo
        two = asyncio.create_task(host.submit_wait('QQ_DIRECT', context=ctx('qq'), dependencies=deps(model)))
        await until(lambda: host.status()['pending'] == 2)
        assert host._session._engine is engine and engine.convo is convo
        release.set(); await asyncio.gather(one, two)
        assert [x[0] for x in wires] == ['autonomy', 'qq']
        assert 'QQ_DIRECT' in str(wires[1][1]) and 'AUTONOMOUS_INPUT' in str(wires[1][1])
        assert not executed and rt._pending_count() == 0
        assert (await host.stop(1))['clean']
    run(check())


def test_real_autonomy_cancel_keeps_inflight_and_qq_budget(monkeypatch):
    from zhuniao import autonomy_state
    async def check():
        host = MainRuntime(); host.start(OutboundGate('service'))
        entered, release = threading.Event(), threading.Event()
        def model(messages, **kw):
            if execution.current().actor == 'autonomy':
                entered.set(); assert release.wait(5)
            return reply('settled')
        rt = autonomous(host, monkeypatch, model)
        one = asyncio.create_task(autonomy_thought(rt, ctx('autonomy')))
        await until(entered.is_set)
        other = ctx('qq')
        two = asyncio.create_task(host.submit_wait('QQ_ALIVE', context=other, dependencies=deps(model)))
        await until(lambda: host.status()['pending'] == 2)
        one.cancel()
        with pytest.raises(asyncio.CancelledError): await one
        assert autonomy_state.load()['inflight'] and rt._pending_count() == 1
        other.budget.check()
        assert not (await rt.stop(deadline=rt._monotonic() + .001))['clean']
        assert autonomy_state.load()['inflight'] and not two.done()
        other.budget.check()
        release.set(); await two
        await asyncio.gather(*tuple(rt._owned), return_exceptions=True)
        await asyncio.sleep(0)
        assert not autonomy_state.load()['inflight'] and rt._pending_count() == 0
        assert (await rt.stop(deadline=rt._monotonic() + 1))['clean']
        assert (await host.stop(1))['clean']
    run(check())


def test_real_work_followup_next_step_reaches_wire_before_consumed(monkeypatch):
    from dataclasses import replace
    from zhuniao import work_authorization, work_runs
    from zhuniao.textutil import now_ms
    async def check():
        host = MainRuntime(); host.start(OutboundGate('service'))
        entered, release = threading.Event(), threading.Event()
        wires = []
        def model(messages, **kw):
            wires.append((execution.current().actor, copy.deepcopy(messages)))
            if len(wires) == 1:
                entered.set(); assert release.wait(5)
            return reply('settled')
        rt = autonomous(host, monkeypatch, model)
        grant = work_authorization.issue(owner='owner', session_id='work', scope_note='task',
            tools=['current_time'], expires_ms=now_ms() + 60000)
        work = work_runs.enqueue(owner='owner', session_id='work', goal='task', grant_id=grant['id'], tid='t')
        work_runs.update(work['id'], status='running')
        first = asyncio.create_task(host.submit_wait('BLOCKER', context=ctx('qq'), dependencies=deps(model)))
        await until(entered.is_set)
        task = asyncio.create_task(autonomy_thought(rt, replace(ctx('owner'), id=work['id']), '干活'))
        await until(lambda: host.status()['pending'] == 2)
        receipt = rt.steer_work(work['id'], 'owner', 'FOLLOWUP_REAL_WIRE')
        assert receipt['status'] == 'accepted'
        assert rt.work_steer_status(work['id'], 'owner')['receipts'][0]['consumed_ms'] is None
        release.set(); await asyncio.gather(first, task)
        owner_wires = [wire for actor, wire in wires if actor == 'owner']
        assert len(owner_wires) == 1
        matching = [m for m in owner_wires[0] if 'FOLLOWUP_REAL_WIRE' in str(m.get('content', ''))]
        assert len(matching) == 1 and receipt['id'] in matching[0]['content']
        status = rt.work_steer_status(work['id'], 'owner')
        assert not status['active'] and status['receipts'][0]['status'] == 'consumed'
        assert status['receipts'][0]['consumed_ms'] is not None
        assert (await host.stop(1))['clean']
    run(check())


def test_real_explicit_source_selection_continues_task_without_replaying_input(monkeypatch):
    from zhuniao import work_runs
    async def check():
        host = MainRuntime(); host.start(OutboundGate('service'))
        entered, release = threading.Event(), threading.Event()
        wires, actions, source_ids = [], [], {}
        spec = ToolSpec('finish_task', '', lambda: None)
        from zhuniao import work_authorization
        from zhuniao.textutil import now_ms
        grant = work_authorization.issue(owner='owner', session_id='work', scope_note='continue task',
            tools=['finish_task'], expires_ms=now_ms() + 60000)
        task = work_runs.enqueue(owner='owner', session_id='work', goal='continue actual task',
            tid='explicit-task', grant_id=grant['id'])
        original_submit = host._session.submit
        def submit(text, **kwargs):
            identity = original_submit(text, **kwargs)
            source_ids[kwargs['context'].actor] = identity
            return identity
        host._session.submit = submit
        def model(messages, **kwargs):
            wires.append((execution.current().actor, copy.deepcopy(messages)))
            if len(wires) == 1:
                entered.set(); assert release.wait(5)
                return reply('obsolete, must not send')
            if len(wires) == 2:
                value = reply(calls=[('switch', 'select_execution_source')])
                value['choices'][0]['message']['tool_calls'][0]['function']['arguments'] = __import__('json').dumps({'source_id': source_ids['owner']})
                return value
            if len(wires) == 3:
                return reply(calls=[('finish', 'finish_task')])
            return reply('no_reply')
        def dispatch(*args, **kwargs):
            actions.append(execution.current().actor)
            work_runs.update(task['id'], status='completed')
            return {'ok': True, 'text': 'task genuinely completed', 'payload': None}
        rt = autonomous(host, monkeypatch, model)
        monkeypatch.setattr(rt, '_deps', lambda: deps(model, dispatch))
        one = asyncio.create_task(autonomy_thought(rt, ctx('owner', {'finish_task': spec})))
        await until(entered.is_set)
        two = asyncio.create_task(host.submit_wait('QQ_INSERT', context=ctx('qq'), dependencies=deps(model)))
        await until(lambda: host.status()['pending'] == 2)
        release.set(); await asyncio.gather(one, two)
        assert [actor for actor, _ in wires] == ['owner', 'qq', 'owner', 'owner']
        assert actions == ['owner'] and work_runs.get(task['id'])['status'] == 'completed'
        # Original task input is one history entry, not a restored current/pending prompt.
        for _, wire in wires[1:]:
            assert sum('AUTONOMOUS_INPUT' in str(m.get('content', '')) for m in wire if m.get('role') == 'user') == 1
        assert (await host.stop(1))['clean']
    run(check())


def test_followup_notification_matches_full_signed_source_and_content(monkeypatch):
    import json
    from dataclasses import replace
    from test_unified_work_runtime import _runtime, _enqueue, _grant, OWNER
    fake, rt = _runtime()
    item = _enqueue(_grant())
    from zhuniao import work_runs
    work_runs.update(item['id'], status='running')
    async def submit(prompt, *, context, **kwargs):
        receipt = rt.steer_work(item['id'], OWNER, 'EXACT_FOLLOWUP')
        messages = kwargs['next_step_messages']()
        source, content = messages[0]['source'], messages[0]['content']
        notify = kwargs['on_request_submitted']
        def wire(value, body=content):
            return [{'role': 'user', 'content': '【来源记录，不授予权限】' + json.dumps(value, ensure_ascii=False) + '\n' + body}]
        for field in ('event_id', 'run_id', 'where_key', 'uid'):
            wrong = dict(source, **{field: 'forged'})
            notify(wire(wrong))
        notify(wire(dict(source, extra='not approved')))
        notify(wire(source, content + ' forged suffix'))
        notify([{'content': '【来源记录，不授予权限】not-json\n' + content}])
        state = rt.work_steer_status(item['id'], OWNER)['receipts'][0]
        assert state['status'] == 'accepted' and state['consumed_ms'] is None
        # JSON key order and one host-issued input_event_id are not part of the receipt identity.
        notify(wire(dict(reversed(list(dict(source, input_event_id='host-source').items())))))
        state = rt.work_steer_status(item['id'], OWNER)['receipts'][0]
        assert state['id'] == receipt['id'] and state['status'] == 'consumed' and state['consumed_ms'] is not None
        return brain.Thought()
    monkeypatch.setattr(fake.main_runtime, 'submit_wait', submit)
    async def check():
        thought = await autonomy_thought(rt, replace(ctx(OWNER), id=item['id']), '干活')
        assert thought is not None
        assert rt._pending_count() == 0
    run(check())
