"""One process. Reading a record neither subscribes nor addresses a reply."""
import asyncio
from dataclasses import replace
import json

from zhuniao import db, execution, llm
from zhuniao.chat_windows import ChatWindows, NOTICE, schema
from zhuniao.outbound_gate import OutboundGate
from test_chat_windows import host, item, reply, wait_for
from test_daily_impressions_runtime import reply as actions

A = 'group:51'
B = 'private:203'


def test_preference_cannot_select_or_silence_any_conversation(zb_db):
    saved = json.dumps(dict(main=A, watching=[B], mode='quiet', until=9999999999))
    db.meta_set('chat_windows_v1', saved)
    w = ChatWindows()
    w.receive([item(A), item(B)])
    w.start(lambda: None, lambda _: True)
    assert len(w.notices()) == 2
    assert not w.pending_read()
    assert set(json.loads(w.act(dict(action='list')))) == {'conversations', 'unread'}
    for old in ('open', 'watch', 'mode', 'unwatch'):
        w.act(dict(action=old, where=B, mode='chat'))
    assert not w.pending_read() and db.meta_get('chat_windows_v1') == saved
    assert schema()['function']['name'] == 'chat_inbox'


def test_read_uses_call_time_not_notice_edge_without_consumed_rows_or_subscription(zb_db):
    w = ChatWindows()
    w.receive([item(A), item(A, 2), item(B)])
    rows = w.notices()
    w.receive([item(A, 4)])
    for _ in range(2):
        w.act(dict(action='read', where=A), notices=rows)
    w.act(dict(action='read', where=B), notices=rows)
    w.receive([item(A, 5), item(B, 6)])
    w.seen([1])
    assert w.pending_read() == A
    assert [i['inbox_id'] for i in w.claim(A)] == [2, 4]
    w.seen([2, 4])
    w.release()
    assert w.pending_read() == B
    w.seen([3])
    assert not w.claim(B) and not w.pending_read()
    assert [r['edge'] for r in w.notices()] == [5, 6]


def test_selection_cost_moves_only_to_the_batch_actually_requested(zb_db):
    w = ChatWindows()
    w.receive([item(A)])
    notice = w.begin_notice()
    notice.costs["notice"] = {"attempts": 1}
    w.receive([item(A, 2)])
    notice.act(w, dict(action="read", where=A))
    w.receive([item(A, 3)])
    w.finish_notice(notice)
    assert [r["inbox_id"] for r in w.claim(A)] == [1, 2]
    assert w.take_selection_cost(A, 2) == notice.costs
    assert w.take_selection_cost(A, 2) is None
    assert w.notices()[0]["edge"] == 3


def test_no_plain_speech_or_subscription_after_requested_read(host):
    def model(ctx, messages, **kw):
        if ctx.where_key == NOTICE:
            if len(host.requests) == 1:
                return actions(calls=[('chat_inbox', dict(action='read', where=A))])
            return reply(text='略过')
        return reply(text='DRAFT_NOT_SENT')
    host.model = model
    async def run():
        t = host.turn
        t.start(OutboundGate('service'))
        try:
            host.send(1, 'READ_THIS')
            await wait_for(lambda: db.scalar('SELECT SUM(processed) FROM chat_inbox') == 1)
            host.send(2, 'LATER_UNREAD')
            await wait_for(lambda: len(host.requests) >= 3)
            assert [r[0] for r in host.requests] == [NOTICE, A, NOTICE]
            assert 'LATER_UNREAD' not in str(host.requests[-1][2])
            assert not host.sent and t.windows.unread()[0]['n'] == 1
            assert not db.scalar('SELECT COUNT(*) FROM turns')
        finally:
            await t.stop()
    asyncio.run(run())


def test_same_main_transport_across_sources_only():
    base = execution.service_context('one', A, names=())
    main = replace(base, main_decision=True)
    assert len({llm.go_session_id(replace(main, where_key=k)) for k in (A, B, NOTICE, 'local:activity')}) == 1
    assert llm.go_session_id(base) != llm.go_session_id(main)
    assert llm.go_session_id(None, 'health') != llm.go_session_id(main)


def test_busy_read_waits_for_a_safe_boundary_and_keeps_activity(host):
    import threading
    from test_window_continuity import tool_context
    from zhuniao.outbound_gate import bind_operation

    t = host.turn
    t.context = replace(t.context, grants=tool_context().grants)
    entered, received, queued, release = [threading.Event() for _ in range(4)]
    activity, sources = [], []
    def model(ctx, messages, **kw):
        sources.append(llm.go_session_id(ctx))
        if ctx.where_key == A:
            assert 'READ_AT_BOUNDARY' in str(messages)
            return reply(text='NOT_A_REPLY')
        assert ctx.where_key == 'fixture' and 'READ_AT_BOUNDARY' not in str(messages)
        activity.append((ctx.id, ctx.actor, set(ctx.grants)))
        if len(activity) == 1:
            entered.set()
            assert received.wait(5)
            return actions(calls=[('current_time', {})])
        if len(activity) == 2:
            assert '【聊天通知】' in str(messages)
            return actions(calls=[('chat_inbox', dict(action='read', where=A))])
        queued.set()
        assert release.wait(5)
        return reply(text='ACTIVITY_CONTINUES')
    host.model = model
    async def go():
        gate = OutboundGate('service')
        t.start(gate)
        try:
            with bind_operation(gate.new_operation()):
                task = asyncio.create_task(t._think('work', context=tool_context(), purpose='自由活动',
                                                    automatic_recall=False, memory_block=''))
            await wait_for(entered.is_set)
            host.send(1, 'READ_AT_BOUNDARY')
            await wait_for(lambda: t.windows.unread())
            received.set()
            await wait_for(queued.is_set)
            await asyncio.sleep(.5)
            assert t.windows.pending_read() == A and not t.windows.reading
            assert t.main_runtime.status()['pending'] == 1 and len(host.requests) == 3
            assert activity == [activity[0]] * 3
            release.set()
            assert (await task).text == 'ACTIVITY_CONTINUES'
            await wait_for(lambda: db.scalar('SELECT SUM(processed) FROM chat_inbox') == 1)
            assert [r[0] for r in host.requests] == ['fixture'] * 3 + [A]
            assert len(set(sources)) == 1 and not host.sent
        finally:
            release.set()
            received.set()
            await t.stop()
    asyncio.run(go())


def test_failure_does_not_hide_later_arrivals_and_no_background_replay(zb_db):
    w = ChatWindows()
    w.receive([item(A)])
    w.act(dict(action='read', where=A))
    claimed = w.claim(A)
    w.receive([item(A, 2)])
    assert w.metadata(w.notices()) == [dict(where=A, unread=1, at_me=False)]
    w.pause_failed(claimed)
    w.release()
    assert not w.pending_read()
    assert w.notices()[0]['n'] == 2
    assert w.unread()[0]['edge'] == 2


def test_no_inferred_tool_destination_even_with_real_source(zb_db):
    from zhuniao.tools import TOOLS, call_spec
    from zhuniao.tools import media
    specs = {n: TOOLS[n] for n in ('send_message', 'send_file', 'send_sticker', 'owner_push', 'qq_forward')}
    ctx = execution.ExecutionContext('101', A, specs)
    for name, args in [('send_message', dict(where='current', text='no')),
                       ('send_file', dict(name='fixture')), ('send_sticker', {}),
                       ('qq_forward', dict(source=A)), ('owner_push', dict(path='fixture'))]:
        result = call_spec(specs[name], args, context=ctx)
        assert not result['ok'] and not result.get('emitted')
        assert 'where' in result['text'] or result.get('error_code') == 'invalid_where'
    assert media._media_address(B, A) == (B, None)
    assert media._media_address('local:desktop', A)[1]['error_code'] == 'desktop_boundary'


def test_compat_adapter_agrees_on_main_session_and_keeps_auxiliary_distinct():
    from pathlib import Path
    import runpy
    wire = runpy.run_path(str(Path(__file__).resolve().parents[3] / 'plugins/gemini-compat/wire.py'))
    ctx = replace(execution.service_context('one', A, names=()), main_decision=True)
    for key in ('', 'health'):
        assert wire['go_session_id'](ctx, key) == llm.go_session_id(ctx, key)
    assert llm.go_session_id(ctx) != llm.go_session_id(ctx, 'health')
