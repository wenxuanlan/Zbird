"""Filtered inbox + real main driver. Temporary databases and synthetic model/gateway only."""
import asyncio
from dataclasses import replace
import json
import threading
from types import SimpleNamespace as NS

import pytest
from catalog_helpers import capabilities, schemas_by_name

from zhuniao import brain, config, db, execution, face_pool, loop, message_provenance as mp, work_context
from zhuniao.app_context import legacy_context
from zhuniao.chat_windows import ChatWindows, NOTICE, project
from zhuniao.outbound_gate import OutboundGate
from zhuniao.tools import TOOLS, call_spec


def item(where='group:51', n=1, at=False, text='BODY'):
    inc = dict(ts_ms=123, message_id=n, at_me=at)
    return dict(where=where, uid=str(n+100), name='AUTHOR', text=text, inc=inc,
                ask=text, mentioned=at, is_group=where.startswith('group:'))


def reply(action='', where='', text=''):
    calls = [] if not action else [dict(id='w', type='function', function=dict(name='chat_inbox',
        arguments=json.dumps(dict(action=action, where=where))))]
    return {'choices': [{'message': {'content': text, 'tool_calls': calls}}]}


def say(where, text):
    from test_daily_impressions_runtime import reply as tools_reply
    return tools_reply(calls=[('send_message', dict(where=where, text=text)), ('no_reply', {})])


def notice(w, model):
    session = brain.MainSession()
    session.windows = w
    deps = NS(config=config.get_config(), chat=model, dispatch=call_spec,
              compose=lambda text, **kw: [dict(role='system', content='fixed'), dict(role='user', content=text)])
    ctx = execution.service_context('window-notice', NOTICE, names={'recent_chat', 'current_time'})
    try:
        session.submit('', context=ctx, window_notice=True, automatic_recall=False, dependencies=deps)
        for _ in range(6):
            step = session.advance()
            assert not step.output
            if step.idle:
                return step.settled[0].thought
        pytest.fail('notification did not settle')
    finally:
        session.close()


def test_notice_is_full_main_request_with_progress_and_no_implicit_speech(zb_db):
    w = ChatWindows()
    w.receive([item(n=1, text='OPENED'), item(n=2, text='UNREAD')])
    w.seen([1])
    requests = []
    def model(messages, **kw):
        requests.append(messages)
        assert {s['function']['name'] for s in kw['tools']} == {'chat_inbox', 'recent_chat', 'current_time'}
        if len(requests) == 1:
            from test_daily_impressions_runtime import reply as tool_reply
            return tool_reply(calls=[('current_time', {})])
        return reply('read', 'group:51')
    result = notice(w, model)
    assert not result.error and len(requests) == 2
    assert all('OPENED' in str(req) and 'UNREAD' not in str(req) for req in requests)
    assert any(m.get('name') == 'current_time' for m in requests[1])
    assert w.pending_read() == 'group:51' and w.unread()[0]['n'] == 1


def test_metadata_merge_one_shot_restart_and_unfinished(zb_db):
    w = ChatWindows()
    w.receive([item(n=i, at=i == 7) for i in range(100)])
    w.receive([item('private:120', n=20)])
    rows = w.notices()
    assert w.metadata(rows) == [dict(where='group:51', unread=100, at_me=True),
                                dict(where='private:120', unread=1, at_me=False)]
    calls = []
    def choose(messages, **kw):
        calls.append(json.dumps(messages))
        return reply('read', 'group:51')
    notice(w, choose)
    assert w.costs()['notice']['attempts'] == w.costs()['notice']['missing_cached'] == 1
    assert len(calls) == 1 and 'AUTHOR' not in calls[0] and 'BODY' not in calls[0]
    assert w.notices() == [] and w.pending_read() == 'group:51'
    assert 'BODY' in w.act(dict(action='preview', where='private:120'))
    assert not w.history('private:120')
    w.receive([item('private:120', n=20)])
    w.acknowledge(rows)  # Late acknowledgement does not swallow arrivals.
    assert w.metadata(w.notices()) == [dict(where='private:120', unread=2, at_me=False)]
    w.act(dict(action='watch', where='private:120'))
    w.seen([1, 3])
    w.settle([1], delivery='unknown')
    w.settle([3], processed=True, delivery='processed_without_send')
    w2 = ChatWindows()
    w2.start(lambda: None, lambda k: True)
    assert not w2.pending_read() and len(w2.unread()) == 2
    assert w2.take('group:51')[0]['inbox_id'] == 2
    assert all(i['credential'] is None and i['restored'] for i in w2.take('group:51'))
    assert w2.history('group:51', before=4, unfinished=True)[0]['delivery'] == 'unknown'
    assert w2.history('group:51', before=3)[0]['id'] == 1
    assert w2.notices()[0]['where_key'] == 'private:120'
    w2.act(dict(action='read', where='private:120'))
    assert w2.pending_read() == 'private:120'


def test_projection_preserves_complete_tool_groups_across_windows():
    messages = []
    for i, where in enumerate(('group:1', 'private:1')):
        source = dict(where_key=where)
        messages += [dict(role='assistant', content='', source=source,
                         tool_calls=[dict(id=str(i), type='function', function=dict(name='x', arguments='{}'))]),
                     dict(role='tool', content=where, tool_call_id=str(i)),
                     dict(role='user', content='memory '+where, _transient=True, _window_owner=where)]
    view = list(project(messages, 'group:1', 'event', ''))
    assert brain._persistable(view) and view == messages
    assert list(project(messages, 'local:task', 'event', '')) == view


def test_new_messages_in_flight_and_no_repeated_idle_charge(zb_db):
    w = ChatWindows()
    w.receive([item()])
    calls = []
    def broken(messages, **kw):
        calls.append(kw)
        raise RuntimeError('offline')
    assert notice(w, broken).error
    assert not notice(w, broken).error
    assert len(calls) == 1 and len(w.notices()) == 1
    w.receive([item(n=7)])
    def model(messages, **kw):
        w.receive([item(n=8)])
        return reply(text='略过')
    notice(w, model)
    assert w.notices()[0]['n'] == 3
    w.act(dict(action='mode', mode='quiet'))
    w.expire()
    assert w.notices() and not w.pending_read()


def test_one_decision_sees_both_ordinary_inputs_across_windows(zb_db):
    session = brain.MainSession()
    session.windows = ChatWindows()
    seen = []
    def model(messages, **kw):
        seen.append((execution.current().where_key, str(messages)))
        return reply(text='done')
    deps = NS(config=config.get_config(), chat=model, dispatch=None,
              compose=lambda text, **kw: [dict(role='system', content='prefix'),dict(role='user', content=text)])
    for where, text in [('local:job', 'PENDING_JOB'), ('group:1', 'ONLY_GROUP')]:
        session.submit(text, context=execution.service_context('actor', where, names=()),
                       event_id=where, dependencies=deps)
    first = session.advance()
    assert first.idle and {s.source_id for s in first.settled} == {'group:1', 'local:job'}
    assert session.advance().idle and len(seen) == 1
    assert seen[0][0] == 'group:1'
    assert seen[0][1].count('PENDING_JOB') == seen[0][1].count('ONLY_GROUP') == 1
    session.close()


@pytest.fixture
def host(zb_db, tmp_path, monkeypatch):
    config.set_config(config.get_config().with_overrides(workspace_dir=str(tmp_path/'workspace')))
    with db.tx() as conn:
        mp.install_schema(conn)
    monkeypatch.setattr(loop, 'GROUP_REPLY_WAIT_S', 0)
    monkeypatch.setattr(face_pool, 'enqueue_incoming', lambda *a, **kw: None)
    requests, sent = [], []
    bot = NS()
    def model(messages, **kw):
        ctx = execution.current()
        requests.append((ctx.where_key, ctx.actor, messages, kw))
        return bot.model(ctx, messages, **kw)
    def incoming(inc):
        if inc['text'] == 'SWALLOWED':
            return None
        return {**inc, 'text': inc['text'].replace('RAW_REWRITE', 'CLEAN')}
    deps = NS(config=config.get_config(), chat=model,
              dispatch=lambda spec, args, **k: call_spec(spec, args, audit=lambda *a, **kw: None, **k),
              compose=lambda text, **kw: [dict(role='system', content='STATIC'), dict(role='user', content=text)])
    ctx = replace(legacy_context(), legacy=False, model=deps,
        config={'private_reply_debounce_s': 0, 'auto_recall_enabled': False},
        grants={n: TOOLS[n] for n in ['recent_chat', 'no_reply', 'start_task', 'send_message']},
        plugins=NS(run_on_incoming=incoming, run_on_command=lambda *a: None,
                   run_on_outgoing=lambda *a: None), is_master=lambda uid: False)
    bot.turn = turn = loop.Loop(ctx, windows=ChatWindows())
    bot.requests, bot.sent = requests, sent
    def speak_sync(where, said, **kw):
        sent.append((where, said, execution.current().actor))
        result = loop.SendResult('confirmed')
        result.append(said)
        result.submitted_text.append(said)
        return result
    async def speak(where, said, **kw):
        return speak_sync(where, said, **kw)
    monkeypatch.setattr(turn, 'speak', speak)
    bot.real_speak_sync = loop.speak_sync
    monkeypatch.setattr(loop, 'speak_sync', speak_sync)
    async def delegate(*a, **kw):
        return False
    monkeypatch.setattr(turn, '_delegate', delegate)
    def send(n, text, where='group:51', uid='101', **kw):
        payload = dict(where=where, uid=uid, text=text, 名字='ALIAS'+uid, 是群=where.startswith('group:'),
                       at_me=False, ts_ms=100000+n, message_id=n)
        payload.update(kw)
        assert turn.submit(payload, _credential=mp.issue_qq(payload)).accepted
    bot.send = send
    return bot


async def wait_for(predicate):
    async with asyncio.timeout(6):
        while not predicate():
            await asyncio.sleep(.025)


def test_real_loop_notice_open_reply_increment_and_switch(host, monkeypatch):
    def model(ctx, messages, **kw):
        if ctx.where_key == NOTICE:
            return reply('read', 'group:51')
        return {**say(ctx.where_key, 'OUT_'+ctx.where_key), 'usage': dict(prompt_tokens=40, completion_tokens=6,
                                                                prompt_cache_hit_tokens=25)}
    host.model = model
    async def go():
        t = host.turn
        # This scenario needs a single initial notification snapshot. Don't assume
        # concurrent storage of the three accepted rows finishes within 350 ms.
        attend = t._attend
        async def after_initial_batch():
            await wait_for(lambda: db.scalar("SELECT COUNT(*) FROM chat_inbox") == 3)
            await attend()
        monkeypatch.setattr(t, "_attend", after_initial_batch)
        t.start(OutboundGate('service'))
        try:
            host.send(1, 'SWALLOWED')
            host.send(2, 'RAW_REWRITE')
            host.send(3, '你明天去吧', uid='102', 引用id='2', 引用={'谁':'ALIAS101', 'uid':'101','内容':'你好'})
            host.send(4, 'PRIVATE_MARK', 'private:203', uid='203')
            await wait_for(lambda: db.scalar('SELECT SUM(processed) FROM chat_inbox') == 2)
            assert len(host.requests) == 2
            source, actor, first, options = host.requests[0]
            assert source == NOTICE and actor == 'window-notice'
            assert 'ALIAS' not in str(first) and 'PRIVATE_MARK' not in str(first)
            assert {x['function']['name'] for x in options['tools']} == set(t.context.grants) | {'chat_inbox'}
            assert options['tools'] == host.requests[1][3]['tools']
            source, actor, second, options = host.requests[1]
            assert (source, actor) == ('group:51', '102')
            assert 'chat_inbox' in [t['function']['name'] for t in options['tools']]
            wire = str(second)
            for excluded in ('SWALLOWED', 'RAW_REWRITE', 'PRIVATE_MARK'):
                assert excluded not in wire
            assert all(x in wire for x in ('CLEAN', 'ALIAS101', 'ALIAS102', '你明天去吧', '可能指别人'))
            assert host.sent == [('group:51', 'OUT_group:51', '102')]
            host.send(5, 'NEXT')
            await wait_for(lambda: db.scalar('SELECT SUM(processed) FROM chat_inbox') == 3)
            assert len(host.requests) == 4 and str(host.requests[3][2]).count('CLEAN') == 1
            assert host.requests[2][0] == NOTICE and 'NEXT' not in str(host.requests[2][2])
            assert 'NEXT' not in str(work_context.load_shared())
            t.windows.act(dict(action='read', where='private:203'))
            await wait_for(lambda: db.scalar('SELECT SUM(processed) FROM chat_inbox') == 4)
            assert host.sent[-1] == ('private:203', 'OUT_private:203', '203')
            last = str(host.requests[-1][2])
            assert 'PRIVATE_MARK' in last and last.count('CLEAN') == 1 and 'OUT_group:51' in last
            assert db.scalar("SELECT COUNT(*) FROM chat_inbox WHERE delivery='confirmed'") == 4
            cost = t.main_runtime.status()['window_usage']
            assert cost['notice']['attempts'] == 2 and cost['chat']['attempts'] == 3
            assert cost['chat']['input'] == 120 and cost['chat']['cached'] == 75 and cost['chat']['output'] == 18
        finally:
            assert (await t.stop())['clean']
    asyncio.run(go())


def test_notice_failure_records_safe_cause_once_and_keeps_unread(host, monkeypatch):
    import httpx
    from zhuniao import llm, task_dashboard, work_events
    calls = []
    def upstream(request):
        payload = json.loads(request.content)
        calls.append(payload)
        assert request.headers.get('x-opencode-session')
        assert 'store' not in payload
        assert {'chat_inbox', 'recent_chat'} <= {s['function']['name'] for s in payload['tools']}
        return httpx.Response(400, json={'error': {'param': 'store', 'message': 'PRIVATE-CANARY'}})
    client_type = httpx.Client
    monkeypatch.setattr(httpx, 'Client', lambda **kw: client_type(transport=httpx.MockTransport(upstream), **kw))
    monkeypatch.setattr(llm, 'settings', lambda: llm.LLMSettings(
        'https://opencode.ai/inference/go/openai/v1', 'fixture-credential', 'deepseek-v4.1-flash'))
    host.model = lambda ctx, messages, **kw: llm.chat(messages, **kw)
    async def go():
        t = host.turn
        t.start(OutboundGate('service'))
        try:
            host.send(101, 'fixture-notification')
            await wait_for(lambda: db.scalar("SELECT count(*) FROM work_events WHERE kind='progress' AND status='failed'"))
            await asyncio.sleep(.45)
            failures = [e for e in work_events.list_events()['events'] if e['status'] == 'failed']
            # 一次失败请求有一份 HTTP 计量和一份选窗诊断，不是重试两次。
            measurement, = [e for e in failures if e['kind'] == 'model_request']
            assert measurement['details']['kind'] == 'notice' and not measurement['details']['retry']
            assert measurement['details']['input'] is None and not measurement['text']
            events = [e for e in failures if e['kind'] == 'progress']
            assert len(failures) == 2
            assert len(calls) == len(events) == 1 and not host.sent
            assert len(t.windows.notices()) == 1
            assert db.one('SELECT seen,notified,processed FROM chat_inbox') == dict(seen=0,notified=0,processed=0)
            assert db.scalar("SELECT text FROM work_events WHERE kind='progress' AND status='failed'") == 'selection_store'
            assert events[0]['details']['code'] == 'selection_store'
            assert 'HTTP 400' in events[0]['text'] and 'store' in events[0]['text']
            assert task_dashboard._attention_copy('progress', 'failed', 'selection_store')[1] == events[0]['text']
            assert 'PRIVATE-CANARY' not in str(failures) and 'fixture-credential' not in str(failures)
        finally:
            await t.stop()
    asyncio.run(go())


def test_notice_errors_do_not_expose_response_or_invent_status(zb_db):
    from zhuniao import llm, work_events
    from zhuniao.chat_windows import notice_error
    for status in (400, 401, 402, 403, 404, 429):
        assert notice_error(llm.LLMError('private', status_code=status)) == f'selection_http_{status}'
    assert notice_error(llm.LLMError('private', status_code=503)) == 'selection_upstream'
    assert notice_error(llm.LLMError('private', stage='request')) == 'selection_request'
    assert notice_error(llm.LLMError('private', stage='prepare')) == 'selection_prepare'
    assert notice_error(RuntimeError('private')) == 'selection_local'
    work_events.emit('progress', status='failed', text='selection_failed', details=dict(stage='window_notice'))
    previous = work_events.list_events()['events'][0]
    assert previous['details']['code'] == 'selection_failed' and 'HTTP' not in previous['text']


def test_model_failure_unread_no_automatic_retry(host):
    def model(ctx, *a, **kw):
        if ctx.where_key == NOTICE:
            return reply('read', 'group:51')
        raise RuntimeError('synthetic failure')
    host.model = model
    async def go():
        t = host.turn
        t.start(OutboundGate('service'))
        try:
            host.send(1, 'FAILED')
            await wait_for(lambda: bool(t.windows.paused))
            await asyncio.sleep(.45)
            assert len(host.requests) == 2 and not host.sent
            assert t.windows.costs()['chat']['failed'] == 1
            assert db.scalar('SELECT seen FROM chat_inbox') == 0
            assert db.scalar('SELECT processed FROM chat_inbox') == 0
        finally:
            await t.stop()
    asyncio.run(go())


def test_task_owner_survives_group_notice_and_only_original_private_receives(host):
    from zhuniao import work_runs
    started, proceed = threading.Event(), threading.Event()
    def model(ctx, messages, **kw):
        if ctx.where_key == NOTICE:
            return reply('read', 'private:203')
        if not started.is_set():
            assert execution.trusted_chat_owner()[1] == '41'
            started.set()
            assert proceed.wait(5)
            return {'choices': [{'message': {'content': '', 'tool_calls': [dict(id='task', type='function',
                function=dict(name='start_task', arguments=json.dumps({'goal':'比对合成样本',
                                                                       'next_step':'核对数据'})))]}}]}
        assert 'GROUP_ONLY' not in str(messages)
        assert execution.trusted_chat_owner()[1] == '41'
        return say('private:203', '已经登记，尚未完成。')
    host.model = model
    async def go():
        t = host.turn
        t.start(OutboundGate('service'))
        try:
            host.send(41, '登记一个任务', 'private:203', uid='203')
            await wait_for(started.is_set)
            host.send(42, 'GROUP_ONLY', at_me=True)
            await wait_for(lambda: db.scalar('SELECT COUNT(*) FROM chat_inbox') == 2)
            proceed.set()
            await wait_for(lambda: len(host.sent) == 1)
            rows = work_runs.list_runs()
            assert len(rows) == 1
            row = rows[0]
            assert row['source_where'] == 'private:203' and row['owner'] == '203'
            assert row['status'] == 'queued' and row['message_id'] == '41'
            assert host.sent == [('private:203', '已经登记，尚未完成。', '203')]
            assert t.windows.metadata(t.windows.unread()) == [dict(where='group:51', unread=1, at_me=True)]
            assert '聊天通知' in str(host.requests[-1][2])
        finally:
            proceed.set()
            await t.stop()
    asyncio.run(go())


def test_mixed_delivery_does_not_mark_input_fully_processed(host, monkeypatch):
    from test_daily_impressions_runtime import reply as tools_reply

    def send(where, said, **kw):
        host.sent.append((where, said))
        result = loop.SendResult("confirmed" if said == "FIRST" else "rejected")
        if result.status == "confirmed":
            result.append(said)
        return result

    monkeypatch.setattr(loop, "speak_sync", send)
    host.model = lambda ctx, *a, **kw: (reply("read", "group:51") if ctx.where_key == NOTICE else
        tools_reply(calls=[("send_message", dict(where="group:51", text="FIRST")),
                           ("send_message", dict(where="group:51", text="SECOND")), ("no_reply", {})]))

    async def go():
        t = host.turn
        t.start(OutboundGate("service"))
        try:
            host.send(5, "TEST")
            await wait_for(lambda: db.scalar("SELECT delivery FROM chat_inbox"))
            assert host.sent == [("group:51", "FIRST"), ("group:51", "SECOND")]
            assert db.one("SELECT seen,processed,delivery FROM chat_inbox") == dict(
                seen=1, processed=0, delivery="partial")
            assert t.windows.history("group:51", unfinished=True)[0]["delivery"] == "partial"
        finally:
            await t.stop()
    asyncio.run(go())


def test_unknown_delivery_is_not_replayed_after_reopen(host, monkeypatch):
    def unknown(where, said, **kw):
        host.sent.append((where, said))
        return loop.SendResult('unknown')
    monkeypatch.setattr(loop, 'speak_sync', unknown)
    host.model = lambda ctx, *a, **kw: (reply('read', 'group:51') if ctx.where_key == NOTICE
                                         else say('group:51','ONE_ATTEMPT'))
    async def go():
        t = host.turn
        t.start(OutboundGate('service'))
        try:
            host.send(5, 'TEST')
            await wait_for(lambda: db.scalar('SELECT delivery FROM chat_inbox') == 'unknown')
            assert db.one('SELECT seen,delivery FROM chat_inbox') == dict(seen=1,delivery='unknown')
            assert t.windows.history('group:51', unfinished=True)[0]['delivery'] == 'unknown'
            now = json.loads(t.windows.act(dict(action='read', where='group:51')))
            assert not now['records'] and 'TEST' not in str(now)
            history = json.loads(t.windows.act(dict(action='history', where='group:51')))
            assert 'TEST' in str(history) and 'unknown' in str(history)
            await asyncio.sleep(.45)
            assert host.sent == [('group:51','ONE_ATTEMPT')] and len(host.requests) == 2
        finally:
            await t.stop()
    asyncio.run(go())


def test_busy_boundary_only_metadata_and_no_preemption(host):
    busy, release = threading.Event(), threading.Event()
    def model(ctx, *a, **kw):
        if not busy.is_set():
            busy.set()
            assert release.wait(5)
            return reply('list')
        return reply(text='DONE')
    host.model = model
    async def go():
        t = host.turn
        t.start(OutboundGate('service'))
        try:
            ctx = t.context.permission('work', 'local:work')
            work = asyncio.create_task(t._think('work', context=ctx, automatic_recall=False))
            await wait_for(busy.is_set)
            generation = t.main_runtime._session.generation
            host.send(2, 'BUSY_MARK')
            await wait_for(lambda: bool(t.windows.unread()))
            await asyncio.sleep(.45)
            assert t.main_runtime._session.generation == generation
            release.set()
            result = await work
            assert not result.error
            await asyncio.sleep(.45)
            assert len(host.requests) == 2 and not host.sent
            wire = str(host.requests[-1][2])
            assert '聊天通知' in wire and 'BUSY_MARK' not in wire and 'ALIAS101' not in wire
            assert t.windows.unread()[0]['n'] == 1 and not t.windows.notices()
        finally:
            release.set()
            await t.stop()
    asyncio.run(go())


def test_window_full_schema_filter_and_live_revocation(zb_db, tmp_path):
    from zhuniao import tools
    config.set_config(config.get_config().with_overrides(workspace_dir=str(tmp_path/'workspace')))
    # Measure the real built-ins, no fake repeated documents.
    full = [s.schema() for s in tools.tool_snapshot().values()]
    direct = {s['function']['name']: s['function'] for s in full}
    params = direct['send_message']['parameters']['properties']
    assert params['reply_row']['type'] == 'integer' and params['mentions']['items']['type'] == 'string'
    session = brain.MainSession()
    session.windows = ChatWindows()
    grants = {f'custom_{n}': tools.ToolSpec(f'custom_{n}', 'fixture', lambda: None) for n in range(25)}
    grants.update(recent_chat=TOOLS['recent_chat'], start_task=TOOLS['start_task'])
    requests, executed, menus = [], [], []
    revoke = set()
    def model(messages, **kw):
        schemas = kw['tools']
        requests.append(schemas_by_name(schemas))
        menus.append(capabilities(messages, schemas))
        step = len(requests)
        if step in (1, 2, 3):
            if step == 1:
                revoke.add('custom_9')
            name, args = [('custom_9', {}), ('load_tools', {'names':['custom_1']}), ('custom_1', {})][step-1]
            return {'choices':[{'message':{'content':'', 'tool_calls':[
                {'id':str(step), 'type':'function', 'function':{'name':name,'arguments':json.dumps(args)}}]}}]}
        return reply(text='done')
    def dispatch(spec, args, context):
        executed.append((spec.name, set(context.grants)))
        return {'ok':True, 'text':'ok'}
    deps = NS(config=config.get_config(), chat=model, dispatch=dispatch,
              compose=lambda text, **kw: [dict(role='system', content='stable'),dict(role='user',content=text)])
    for i in (1, 2):
        context = execution.ExecutionContext('a', 'group:1', grants, execution.ContinuousBudget(seconds=None),
                                             permission_check=lambda name: name not in revoke)
        session.submit('input', context=context, dependencies=deps, inbox_ids=[i],
                       scene_message_ids=[i], on_messages_seen=lambda ids: None,
                       tool_filter=lambda name: name != 'custom_5')
        for _ in range(5):
            advance = session.advance()
            if advance.idle:
                break
        assert advance.idle and advance.output is None and not advance.settled[0].thought.error
    session.close()
    assert len(menus) == 5
    expected = (set(grants) - {'custom_5'}) | {'chat_inbox'}
    assert menus == [expected, *[expected - {'custom_9'}] * 4]
    for i, req in enumerate(requests):
        assert 'load_tools' in req and 'custom_2' not in req
        assert req.get('custom_1') == (grants['custom_1'].schema() if i in (2, 3) else None)
    assert len(executed) == 1 and executed[0][0] == 'custom_1'
    assert 'custom_2' in executed[0][1] and 'custom_9' not in executed[0][1] and 'custom_5' not in executed[0][1]


def test_bilateral_history_has_no_orphans_raw_replay_or_wrong_time(zb_db):
    w = ChatWindows()
    def msg(n, bot, body, name='A', where='group:51'):
        db.run('INSERT INTO messages(ts_ms,where_key,who_name,text,is_bot,dedup) VALUES(?,?,?,?,?,?)',
               (n,where,name,body,int(bot),str(n)))
    def turn(n, text):
        db.run('INSERT INTO turns(ts_ms,where_key,who,text,reply,tags) VALUES(?,?,?,?,?,?)',
               (n,'group:51','A',text,'PRIVATE_DRAFT','["聊天","qq_chat_input"]'))
    def receive(n, text):
        a = item(n=n, text=text)
        a['inc']['ts_ms'] = n
        w.receive([a])
    msg(1, True, 'ORPHAN')
    msg(2, False, 'SWALLOWED')
    msg(3, False, 'PLUGIN_ORIGINAL')
    turn(4,'PLUGIN_CHANGED')
    receive(100,'FIRST')
    def current():
        return json.loads(w.render('group:51',w.take('group:51')).split('\n',1)[1])
    assert [r['content'] for r in current()['records']] == ['FIRST']
    msg(5,False,'TAGGED')
    msg(6,True,'ACTUAL')
    msg(7,True,'OTHER',where='private:99')
    turn(8,'TAGGED')
    scene = current()
    assert [r['content'] for r in scene['records']] == ['TAGGED','ACTUAL','FIRST']
    assert scene['new_ids'] == [1] and 'PRIVATE_DRAFT' not in str(scene)
    w.seen([1])
    msg(120,True,'BOT_A')
    receive(130,'SECOND')
    w.seen([2])
    msg(140,True,'BOT_B')
    earlier = w.act(dict(action='history',where='group:51',before=2))
    assert 'BOT_A' in earlier and 'BOT_B' not in earlier and 'SECOND' not in earlier
    preview = w.act(dict(action='preview',where='group:51'))
    assert 'BOT_A' in preview and 'BOT_B' in preview and 'SECOND' in preview
    receive(150,'THIRD')
    scene = current()
    assert scene['new_ids']==[3] and [r['content'] for r in scene['records']][-5:]==[
        'FIRST','BOT_A','SECOND','BOT_B','THIRD']
    assert w.recall_context('group:51',3) == ['FIRST','SECOND']
    images = [dict(role='user', source=dict(where_key='group:51', kind='image_submission_receipt',
                                           input_event_id=k), content=k) for k in ['obsolete','current']]
    assert list(project(images,'group:51','current','')) == images[1:]


def test_review_deadlines_restart_skip_no_poll_or_mark_seen(zb_db, monkeypatch):
    from zhuniao import chat_windows
    clock = [1000.]
    monkeypatch.setattr(chat_windows, 'time', NS(time=lambda:clock[0]))
    w = ChatWindows()
    w.receive([item()])
    w.receive([item(where='private:2')])
    cases = []
    def model(messages, **kw):
        cases.append(next(m['content'] for m in messages if '【聊天通知】' in m['content']))
        return reply('read', 'group:51')
    notice(w, model)
    w.seen([1])
    assert not w.notices() and w.next_alarm() == 1300
    w = ChatWindows()
    w.start(lambda: None, lambda k: True)
    clock[0] = 1301
    w.expire()
    assert not w.next_alarm()
    assert w.metadata(w.notices()) == [dict(where='private:2',unread=1,at_me=False)]
    w.act(dict(action='mode',mode='quiet'))
    assert w.notices()  # old mode commands cannot suppress a reminder
    notice(w, lambda *a, **k: reply('defer','private:2'))
    assert w.next_alarm() == 1601 and not w.notices()
    clock[0] = 1602
    notice(w, lambda *a, **k: reply('skip','private:2'))
    assert not w.notices() and not w.next_alarm()
    w.start(lambda: None, lambda k: True)
    assert not w.notices() and w.unread()[0]['n']==1
    w.receive([item(where='private:2', n=3)])
    assert w.notices()[0]['n']==2
    w.acknowledge(w.notices())
    clock[0] += 301
    assert w.notices()
    w.acknowledge(w.notices())
    clock[0] += 10000
    assert not w.notices() and not w.next_alarm()
    assert db.scalar("SELECT SUM(processed) FROM chat_inbox")==0


def test_idle_reminder_drives_real_loop_without_new_arrivals(host, monkeypatch):
    from zhuniao import chat_windows
    monkeypatch.setattr(chat_windows, 'REVISIT_SECONDS', .12)
    selections = []
    def model(ctx, messages, **kw):
        if ctx.where_key == NOTICE:
            selections.append(messages)
            return reply(text='稍后考虑') if len(selections)==1 else reply('read','group:51')
        return say('group:51','REVISITED')
    host.model = model
    async def go():
        t = host.turn
        t.start(OutboundGate('service'))
        try:
            host.send(1, 'WAITING')
            await wait_for(lambda: db.scalar('SELECT SUM(processed) FROM chat_inbox')==1)
            await asyncio.sleep(.45)
            assert len(selections)==2 and 'WAITING' not in str(selections)
            assert len(host.sent)==1 and not t.windows.reviews
        finally:
            await t.stop()
    asyncio.run(go())


def test_local_scene_recall_no_extra_generation(zb_db, monkeypatch):
    from zhuniao import advisor, memory
    config.set_config(config.get_config().with_overrides(heuristic_recall_enabled=True,auto_recall_enabled=True))
    seen = []
    monkeypatch.setattr(memory,'impression_of',lambda *a,**kw: pytest.fail('unexpected extra LLM impression'))
    monkeypatch.setattr(memory,'build_memory_block',lambda *a,**kw:'MAIN')
    monkeypatch.setattr(memory,'recall',lambda q,**kw: seen.append(q) or [])
    assert advisor.recall_for_window('group:51','new',['previous'])=='MAIN'
    assert seen==['previous new']


def test_health_single_flight_and_http_costs_by_purpose(zb_db, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    import httpx
    from zhuniao import llm, model_usage
    cfg = llm.LLMSettings('https://example.invalid/v1','test-key','fixture')
    monkeypatch.setattr(llm,'settings',lambda:cfg)
    monkeypatch.setattr(llm,'_HEALTH_CACHE',{})
    monkeypatch.setattr(model_usage,'_usage',{})
    hit, release = threading.Event(), threading.Event()
    calls = []
    def post(request):
        calls.append(1)
        hit.set()
        assert release.wait(4)
        return httpx.Response(200,json={**reply(text='ok'),'usage':{
            'prompt_tokens':21,'completion_tokens':3,'prompt_tokens_details':{'cached_tokens':11}}})
    base = httpx.Client
    monkeypatch.setattr(httpx,'Client',lambda **kw:base(transport=httpx.MockTransport(post),**kw))
    with ThreadPoolExecutor(max_workers=6) as pool:
        probes = [pool.submit(llm.health) for _ in range(6)]
        assert hit.wait(4)
        release.set()
        assert all(p.result(timeout=5)['ok'] for p in probes)
    assert len(calls)==1
    cfg.api_key='new-key'
    assert llm.health()['ok'] and len(calls)==2
    request = [dict(role='user',content='NEVER_LOG')]
    w = ChatWindows()
    w.call('notice',llm.chat,request)
    w.call('chat',llm.chat,request)
    llm.chat(request,session_key='impression')
    llm.chat(request)
    costs=model_usage.snapshot()
    assert set(costs)=={'chat','notice','health','impression','other'}
    assert costs['health']['input']==42 and costs['health']['cached']==22
    assert all(c['attempts']==c['returned'] and c['failed']==0 for c in costs.values())
    assert 'NEVER_LOG' not in str(costs) and 'new-key' not in str(costs)


def test_preview_settles_once_and_skip_does_not_subscribe(zb_db):
    w = ChatWindows()
    w.receive([item()])
    notice(w, lambda *a,**k: reply('preview','group:51'))
    assert w.costs()['notice']['attempts']==2 and w.next_alarm()
    assert not w.notices() and w.unread()[0]['n']==1
    w.act(dict(action='watch', where='group:51'))
    assert not w.pending_read()
    w.receive([item(n=2)])
    previous = w.notices()
    w.act(dict(action='skip',where='group:51'), notices=previous)
    assert not w.pending_read() and not w.notices() and w.unread()[0]['n']==2
    w.start(lambda:None,lambda key:True)
    assert not w.pending_read() and not w.next_alarm()
    w.receive([item(n=3)])
    assert not w.pending_read() and w.notices()
    w.act(dict(action='defer',where='group:51',minutes=9),notices=w.notices())
    due = w.next_alarm()
    w.acknowledge(previous)
    assert w.next_alarm()==due and not w.pending_read()
    w.act(dict(action='read',where='group:51'))
    assert w.pending_read()=='group:51'
    assert db.scalar('SELECT sum(seen) FROM chat_inbox')==0


def test_window_recall_binding_and_cache_prefix(zb_db, monkeypatch):
    from zhuniao import persona, memory
    w = ChatWindows()
    turn = loop.Loop(windows=w)
    w.receive([item(n=1,text='FILTERED')])
    w.receive([item(where='private:7',n=2,text='OTHER')])
    w.seen([1,2])
    w.receive([item(n=3,text='LATEST')])
    observed = []
    monkeypatch.setattr(memory,'build_memory_block',lambda q,**kw: 'main')
    monkeypatch.setattr(memory,'heuristic_block',lambda where,**kw: observed.append(kw['impress']) or 'natural')
    part=w.take('group:51')
    turn._recall_batch(part)
    assert part[0]['plan']['记忆']=='main\n\nnatural' and observed==['FILTERED\nLATEST']
    monkeypatch.setattr(persona,'state_block',lambda where_key:'DYNAMIC'+where_key)
    a,b=[brain.compose_system(where_key='group:'+actor,uid=actor,window_view=True,
                              memory_block='',automatic_recall=False) for actor in ('222','333')]
    assert a.split('【聊天身份边界】')[0] == b.split('【聊天身份边界】')[0]
    assert '【怎么用手上的家伙】' in a.split('【聊天身份边界】')[0]
    assert 'DYNAMICgroup:222' in a and 'DYNAMICgroup:333' in b
    assert 'DYNAMIC' not in a.split('【聊天身份边界】')[0]


def test_two_presented_messages_no_handle_or_separate_tail(zb_db):
    session = brain.MainSession()
    session.windows=ChatWindows()
    captured=[]
    def model(messages, **kw):
        captured.append(str(messages))
        return reply(text='ok')
    deps=NS(config=config.get_config(),chat=model,dispatch=None,
            compose=lambda text,**kw:[dict(role='system',content='fixed'),dict(role='user',content=text)])
    for key,actor,text in [('private:9','PRIVATE_ACTOR','PRIVATE_SUBJECT'),('group:2','GROUP_ACTOR','GROUP_SUBJECT')]:
        session.submit(text,context=execution.service_context(actor,key,names=()),
                       dependencies=deps,purpose=text, event_id='handle-'+key)
    session.advance()
    assert '【宿主输入状态' not in captured[0]
    assert captured[0].count('GROUP_SUBJECT') == captured[0].count('PRIVATE_SUBJECT') == 1
    assert 'PRIVATE_ACTOR' in captured[0] and 'GROUP_ACTOR' in captured[0]
    assert session.advance().idle and len(captured) == 1
    session.close()
