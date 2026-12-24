"""Shared checkpoint limits: synthetic history, temporary DB and fake chat transport."""
import asyncio
import json

import pytest

from zhuniao import chat_windows, db, work_context as wc
from zhuniao.outbound_gate import OutboundGate
from test_chat_windows import say, host, reply, wait_for
from test_daily_impressions_runtime import reply as tool_reply


def size(rows):
    return len(json.dumps(rows, ensure_ascii=False, separators=(',', ':')).encode())


def near_full():
    # Reproduce the incident without copying any real history into the test.
    rows = [dict(role='user', content='别窗材料' * 50, source={'where_key': 'group:99'})
            for _ in range(3057)]
    rows[-1]['content'] += 'x' * (wc.MAX_MESSAGES_JSON - 269 - size(rows))
    assert wc.MAX_MESSAGES_JSON - size(rows) == 269
    wc.save_shared(rows, 0)
    return rows


def test_inbox_tool_followup_then_delivery_near_capacity(host):
    base = near_full()
    requests = []
    def model(ctx, messages, **kw):
        if ctx.where_key == chat_windows.NOTICE:
            return reply('read', 'group:51')
        requests.append(messages)
        if len(requests) == 1:
            return tool_reply(calls=[('recent_chat', {})])
        return say('group:51','合成回复')
    host.model = model

    async def run():
        turn = host.turn
        turn.start(OutboundGate('service'))
        try:
            host.send(91, '合成问题')
            await wait_for(lambda: db.scalar("SELECT delivery FROM chat_inbox") in
                           ('confirmed', 'processing_failed'))
            assert db.scalar('SELECT delivery FROM chat_inbox') == 'confirmed'
            await wait_for(lambda: db.scalar('SELECT processed FROM chat_inbox'))
            host.send(92, '后续消息')
            await wait_for(lambda: db.scalar('SELECT SUM(processed) FROM chat_inbox') == 2)
        finally:
            await turn.stop()

    asyncio.run(run())
    assert len(requests) == 3 and len(host.sent) == 2
    assert '别窗材料' not in str(requests) and '合成问题' in str(requests[0])
    assert any(m['role'] == 'tool' for m in requests[1])
    state = wc.load_shared()
    assert state['messages'][:len(base)] == base and not state['archives']
    assert size(state['messages']) > wc.MAX_MESSAGES_JSON
    assert sum(m.get('source', {}).get('kind') == 'delivery_receipt' for m in state['messages']) == 2


def test_large_baseline_concurrent_delivery_and_archive(zb_db):
    base = near_full()
    event = dict(event_id='fixture', where_key='group:51', message_ids=[12],
                 text='确认', status='confirmed', submitted_text='确认')
    sent = wc.append_delivery(**event)
    assert sent['messages'][:-1] == base and size(sent['messages']) > wc.MAX_MESSAGES_JSON
    group = [dict(role='assistant', tool_calls=[{'id': 'tool-a'}]),
             dict(role='tool', tool_call_id='tool-a', content='只执行一次')]
    committed = wc.append_shared(base + group, base)
    assert committed['messages'] == sent['messages'] + group
    assert wc.append_shared(base + group, base) == wc.append_delivery(**event) == committed
    newer = committed['messages']
    assert wc.append_shared(newer, newer) == committed
    with pytest.raises(ValueError, match='重复'):
        wc.append_shared(group, [])
    with pytest.raises(ValueError, match='上限'):
        wc.append_shared([dict(role='user', content='大' * (wc.MAX_MESSAGES_JSON // 3))], [])
    assert wc.load_shared() == committed
    archived = wc.compress(wc.SHARED_OWNER, wc.SHARED_SESSION, '', keep_last=2,
                           expected_revision=committed['revision'])
    assert archived['messages'] == group
    assert wc.append_shared(newer + [dict(role='user', content='继续')], newer)['messages'] == (
        group + [dict(role='user', content='继续')])
    restored = wc.restore(wc.SHARED_OWNER, wc.SHARED_SESSION, archived['archive_id'],
                          expected_revision=wc.load_shared()['revision'])
    assert restored['messages'] == newer
    assert wc.append_shared([dict(role='user', content='恢复后')], [])['messages'][:-1] == newer
