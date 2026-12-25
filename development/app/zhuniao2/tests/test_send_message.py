"""Real tool + transport + window receipts, isolated storage and synthetic replies only."""
import asyncio
from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace

import pytest

from zhuniao import chat_windows, config, db, humanize, loop, plugins, private_chat, qq
from zhuniao.execution import ExecutionContext
from zhuniao.outbound_gate import OutboundGate, standalone_session
from zhuniao.tools import TOOLS, call_spec
from test_chat_windows import host, reply, wait_for
from test_daily_impressions_runtime import reply as tool_reply


def _gateway(monkeypatch):
    config.patch_config(dict(send_min_gap_ms=0, master_id='42'), persist=False)
    for attr in ('_send_times', '_send_pending', '_last_send'):
        monkeypatch.setattr(humanize, attr, {})
    calls, replies = [], []
    def post(url, *, json, **kw):
        action = url.rsplit('/', 1)[1]
        calls.append((action, json))
        response = replies.pop(0) if replies else dict(status='ok', retcode=0, data={'message_id': -77, 'secret': 'CANARY'})
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: response)
    monkeypatch.setattr(qq, '_sync_transport', lambda: nullcontext(SimpleNamespace(post=post)))
    monkeypatch.setattr(plugins, 'run_reply_polish', lambda w,t: '改写'+t)
    spec = TOOLS['send_message']
    def invoke(source='group:51', **args):
        ctx = ExecutionContext('42', source, {'send_message':spec})
        key = qq._cv_where.set(source)
        try:
            with standalone_session():
                return call_spec(spec, args, context=ctx)
        finally:
            qq._cv_where.reset(key)
    return SimpleNamespace(calls=calls, replies=replies, send=invoke)


@pytest.fixture
def gateway(zb_db, monkeypatch):
    # Existing transport/commitment tests supply a fixed three-part plan.
    monkeypatch.setattr(humanize, 'humanize_report', lambda *a,**k: dict(parts=[{'text':'一'},{'text':'二'},{'text':'三'}]))
    return _gateway(monkeypatch)


@pytest.fixture
def wire(zb_db, monkeypatch):
    """Use the actual splitter, timing policy, gateway quota and ledger on a synthetic clock."""
    stub = _gateway(monkeypatch)
    config.patch_config(dict(split_reply_enabled=True, split_max_parts=2, humanize_enabled=False,
                             send_min_gap_ms=1250, send_rate_group=2), persist=False)
    monkeypatch.setattr(humanize, '_rand', lambda: 0.0)
    stub.now = 0.0
    stub.posted = []

    def sleep(seconds):
        stub.now += seconds

    clock = SimpleNamespace(monotonic=lambda: stub.now, time=loop.time.time, sleep=sleep)
    for module in (humanize, loop, qq):
        monkeypatch.setattr(module, 'time', clock)
    monkeypatch.setattr(plugins, 'run_on_outgoing',
                        lambda w, t: stub.posted.append((stub.now, w, t)))
    return stub


@pytest.mark.parametrize('enabled', [True, False])
def test_chosen_lines_override_automatic_split_settings_and_wait_for_quota(wire, enabled):
    config.patch_config(dict(split_reply_enabled=enabled), persist=False)
    body = '好。\r\n她说：“走吧！”再见。\n\n    第三行……\n最后一行。'
    expected = ['好。', '她说：“走吧！”再见。', '    第三行……', '最后一行。']
    result = wire.send(where='group:51', text=body, split=True)
    assert result['ok'] and result['payload']['已确认段'] == expected, result
    assert wire.calls == [('send_group_msg', dict(group_id=51, message=[qq.seg_text(s)])) for s in expected]
    assert [(w, t) for _, w, t in wire.posted] == [('group:51', s) for s in expected]
    stamps = [stamp for stamp, _, _ in wire.posted]
    assert all(b - a >= 1.249 for a, b in zip(stamps, stamps[1:]))
    assert stamps[2] - stamps[0] >= 60 and stamps[3] - stamps[1] >= 60


@pytest.mark.parametrize('parts', [
    ['好。', '真的？！', '嗯……', '再见～'],
    ['她说：“真的吗？！可以呀……”', '「出发！」', '回来啦。'],
    ['等等...', '“好了！”', '就这样。'],
    ['这段没有标点也没有换行哪怕篇幅已经超过二十四个字也不应该拦腰截开'],
])
def test_split_short_sentences_preserves_punctuation_and_quotes(wire, parts):
    result = wire.send(where='private:52', text=''.join(parts), split=True)
    assert result['ok'] and result['payload']['已确认段'] == parts, result
    assert wire.calls == [('send_private_msg', dict(user_id=52, message=[qq.seg_text(s)])) for s in parts]


def test_independent_default_calls_are_literal_and_polish_is_opt_in(wire, monkeypatch):
    calls = []

    def polish(where, text):
        calls.append((where, text))
        return '润色。\n下一句！\n结束。'

    monkeypatch.setattr(plugins, 'run_reply_polish', polish)
    bodies = ['  保留缩进。\n还有一行！\n', '第二次。', '第三次……']
    for body in bodies:
        assert wire.send(where='group:51', text=body)['ok']
    assert [p['message'] for _, p in wire.calls] == [[qq.seg_text(s)] for s in bodies]
    assert not calls and wire.posted[2][0] >= 60
    result = wire.send(where='private:52', text='原稿。', polish=True, split=True)
    assert calls == [('private:52', '原稿。')]
    assert result['payload']['已确认段'] == ['润色。', '下一句！', '结束。']


def test_real_plan_stops_and_keeps_first_receipt_on_unknown_or_revocation(wire, monkeypatch):
    wire.replies.extend([dict(status='ok', retcode=0, data={'message_id': 31}), {}])
    result = wire.send(where='group:51', text='第一。\n第二！\n第三？', split=True, mentions=['8'])
    assert result['status'] == 'unknown' and result['payload']['已确认段'] == ['@8 第一。']
    assert len(wire.calls) == 2 and wire.calls[1][1]['message'] == [qq.seg_text('第二！')]
    assert len(wire.posted) == 1 and len(humanize._send_times['group:51']) == 2

    def revoke(where, text):
        token = loop.current_operation()
        token.gate.revoke(token)

    monkeypatch.setattr(plugins, 'run_on_outgoing', revoke)
    result = wire.send(where='private:52', text='甲。乙。丙。', split=True)
    assert result['status'] == 'blocked' and result['payload']['已确认段'] == ['甲。']
    assert len(wire.calls) == 3


@pytest.mark.parametrize('cancel', [True, False])
def test_split_rechecks_execution_after_rate_wait(wire, monkeypatch, cancel):
    spec = TOOLS['send_message']
    allowed = True
    ctx = ExecutionContext('42', 'group:51', {spec.name: spec}, permission_check=lambda _: allowed)
    sleep = loop.time.sleep

    def wait(seconds):
        nonlocal allowed
        sleep(seconds)
        if wire.calls:
            if cancel:
                ctx.budget.cancel()
            else:
                allowed = False

    monkeypatch.setattr(loop.time, 'sleep', wait)
    with standalone_session():
        result = call_spec(spec, dict(where='group:51', text='甲。\n乙！\n丙？', split=True), context=ctx)
    assert len(wire.calls) == 1 and result['status'] == 'blocked'
    assert result['emitted'] and result['payload']['已确认段'] == ['甲。']


@pytest.mark.parametrize('unknown', [False, True])
def test_one_model_turn_can_send_three_independent_messages_until_unknown(gateway, host, monkeypatch, unknown):
    monkeypatch.setattr(loop, 'speak_sync', host.real_speak_sync)
    where = 'group:51'
    bodies = ['第一句！', '“第二句。”', '第三句……']
    if unknown:
        gateway.replies.extend([dict(status='ok', retcode=0, data={'message_id': 1}), {}])

    def model(ctx, messages, **kw):
        if ctx.where_key == chat_windows.NOTICE:
            return reply('read', where)
        calls = [('send_message', dict(where=where, text=text)) for text in bodies]
        return tool_reply(calls=[*calls, ('no_reply', {})])

    async def run():
        host.model = model
        host.turn.start(OutboundGate('service'))
        try:
            host.send(1, '合成来信')
            await wait_for(lambda: db.scalar('SELECT delivery FROM chat_inbox WHERE id=1'))
        finally:
            await host.turn.stop()

    asyncio.run(run())
    assert db.scalar('SELECT delivery FROM chat_inbox WHERE id=1') == ('unknown' if unknown else 'confirmed')
    assert [p['message'] for _, p in gateway.calls] == [[qq.seg_text(s)] for s in (bodies[:2] if unknown else bodies)]


def test_update_during_polish_stops_before_first_gateway_submission(gateway, host, monkeypatch):
    from test_chat_windows import item, say
    turn, wires = host.turn, []
    where = 'group:51'
    monkeypatch.setattr(loop, 'speak_sync', host.real_speak_sync)

    def polish(target, text):
        turn.windows.receive([item(target, 2, text='WHILE_POLISHING')])
        return text
    monkeypatch.setattr(plugins, 'run_reply_polish', polish)

    def model(ctx, messages, **kw):
        if ctx.where_key == chat_windows.NOTICE:
            return reply('read', where)
        wires.append(str(messages))
        if len(wires) == 1:
            return tool_reply(calls=[('send_message', dict(where=where, text='OLD_PLAN', polish=True)),
                                     ('no_reply', {})])
        return say(where, 'REVISED')

    async def run():
        host.model = model
        turn.start(OutboundGate('service'))
        try:
            host.send(1, 'ORIGINAL')
            await wait_for(lambda: db.scalar('SELECT processed FROM chat_inbox WHERE id=1'))
        finally:
            await turn.stop()
    asyncio.run(run())
    assert gateway.calls == [('send_group_msg', dict(group_id=51, message=[qq.seg_text('REVISED')]))]
    assert len(wires) == 2 and wires[1].count('WHILE_POLISHING') == 1 and 'OLD_PLAN' not in wires[1]
    assert db.scalar('SELECT delivery FROM chat_inbox WHERE id=1') == 'confirmed'
    assert db.scalar('SELECT COUNT(*) FROM messages WHERE is_bot=1') == 1


def test_default_literal_body_and_explicit_target_from_activity(gateway):
    body = '示例：\n    a = 1\n\n[CQ:at,qq=111]'
    got = gateway.send(source='activity:session', where='private:52', text=body)
    assert gateway.calls == [('send_private_msg', dict(user_id=52, message=[qq.seg_text(body)]))]
    assert got['ok'] and got['emitted'] and got['payload']['已确认段']==[body]
    assert got['payload']['message_ids']==['-77'] and got['payload']['where']=='private:52'
    assert 'private:52' in got['text'] and '-77' in got['text']
    assert body not in got['text'] and 'CANARY' not in str(got)
    assert db.scalar('SELECT text FROM messages WHERE is_bot=1 AND where_key=?',('private:52',))==body


def test_bound_window_seen_row_quote_at_and_record(gateway):
    windows = chat_windows.ChatWindows()
    windows._insert([dict(where='group:51', uid='8', name='甲', text='问', ask='问', mentioned=False,
                          is_group=True, inc={'message_id':'-91', 'ts_ms':1})])
    row = db.scalar('SELECT id FROM chat_inbox')
    args = dict(where='group:51', text='答', reply_row=row, mentions=['08','8','9'])
    assert not gateway.send(**args)['ok']
    windows.seen([row])
    assert not gateway.send(**dict(args, where='group:52'))['ok']
    assert not gateway.send(**args, reply_to='-91')['ok']
    assert not gateway.calls
    gateway.replies.append(dict(status='ok', retcode=0, data=dict(message_id=-91, time=1,
                                                                message_type='group',group_id=51)))
    got = gateway.send(**args)
    assert got['ok'] and got['payload']['reply_to']=='-91'
    assert [a for a,_ in gateway.calls]==['get_msg','send_group_msg']
    segs = gateway.calls[-1][1]['message']
    assert segs[0] == qq.seg_reply('-91')
    assert [s for s in segs if s['type']=='at']==[qq.seg_at('8'),qq.seg_at('9')]
    assert segs[-1]==qq.seg_text('答')
    assert windows.timeline('group:51')[-1]['content']=='@8 @9 答'
    assert not db.scalar('SELECT processed FROM chat_inbox')


@pytest.mark.parametrize('args', [
    dict(where='current',source='activity:000'),dict(where='local:desktop',where_key='local:desktop'),
    dict(where='group:0'),dict(where='group:１１'),dict(where='group:9007199254740992'),
    dict(text=None),dict(text=['x']),dict(split='false'),dict(polish=1),dict(reply_to=False),
    dict(reply_to=0),dict(reply_row=True),dict(mentions=['all']),dict(mentions=['1','0']),
    dict(mentions='42'),dict(mentions=[True]),dict(mentions=['1'],where='private:2'),
    dict(reply_row=None),dict(mentions=None),dict(reply_id='4'),dict(text='<think>秘密</think>')])
def test_no_silent_fallback(gateway,args):
    result=gateway.send(**(dict(where='group:51',text='x')|args))
    assert not gateway.calls and not result['ok'] and not result.get('emitted')


def test_partial_unknown_keeps_only_confirmed_prefix(gateway):
    gateway.replies.extend([dict(status='ok',retcode=0,data={'message_id':23}),{}])
    result=gateway.send(where='group:51',text='一二三',split=True,mentions=['8'])
    assert not result['ok'] and result['emitted'] and result['error_code']=='qq_result_unknown'
    assert result['payload']['已确认段']==['@8 一'] and result['payload']['message_ids']==['23']
    assert '未知' in result['text'] and 'group:51' in result['text']
    assert len(gateway.calls)==2 and gateway.calls[1][1]['message']==[qq.seg_text('二')]
    assert db.scalar('SELECT COUNT(*) FROM messages WHERE is_bot=1')==1


def test_desktop_and_optional_polish(gateway,monkeypatch):
    monkeypatch.setattr(private_chat,'_master_uid',lambda:'42')
    result=gateway.send(source='local:desktop',where='local:desktop',text='好',polish=True)
    assert result['ok'] and not gateway.calls
    assert result['payload']['已确认段']==['改写好']
    assert result['payload']['message_ids']==[private_chat._read()['messages'][-1]['id']]


def test_real_quote_failure_never_drops_reference(gateway):
    gateway.replies.append(dict(status='ok',retcode=0,data=dict(message_id=7,time=1,message_type='group',group_id=52)))
    result=gateway.send(where='group:51',text='回复',reply_to='7',mentions=['9'])
    assert not result['ok'] and not result['emitted'] and result['error_code']=='qq_reply_invalid'
    assert [a for a,_ in gateway.calls]==['get_msg']
    assert '正文完全未发送' in result['text']


def test_poke_cannot_be_used_as_a_quote(gateway):
    windows = chat_windows.ChatWindows()
    windows._insert([dict(where='group:51', uid='8', name='甲', text='戳', ask='戳', mentioned=True,
                          is_group=True, inc=dict(event_type='poke', message_id=91, ts_ms=1))])
    row = db.scalar('SELECT id FROM chat_inbox')
    windows.seen([row])
    result = gateway.send(where='group:51', reply_row=row, text='答')
    assert result['error_code'] == 'qq_reply_invalid' and not gateway.calls


def test_first_segment_only_and_missing_receipt_id(gateway):
    gateway.replies.extend([
        dict(status='ok', retcode=0, data=dict(message_id=7, time=1, message_type='group', group_id=51)),
        dict(status='ok', retcode=0, data={}),
        dict(status='ok', retcode=0, data={'message_id': 8}),
        dict(status='ok', retcode=0, data={'message_id': 9}),
    ])
    sent = gateway.send(where='group:51', text='一二三', split=True, reply_to='7', mentions=['8'])
    assert sent['ok'] and sent['payload']['message_ids'] == ['', '8', '9']
    assert sent['payload']['已确认段'] == ['@8 一', '二', '三']
    assert [p['message'] for _, p in gateway.calls[1:]] == [
        [qq.seg_reply('7'), qq.seg_at('8'), qq.seg_text(' '), qq.seg_text('一')],
        [qq.seg_text('二')], [qq.seg_text('三')]]


@pytest.mark.parametrize('receipt', [True, dict(ok=True, status='unknown'), dict(ok=False, status='confirmed')])
def test_inconsistent_or_legacy_receipt_is_not_success(gateway, monkeypatch, receipt):
    monkeypatch.setattr(loop, 'speak_sync', lambda *a, **kw: receipt)
    result = gateway.send(where='group:51', text='测试')
    assert not result['ok'] and not result['emitted'] and result['error_code'] == 'qq_result_unknown'


def test_silence_then_ledger_failure_does_not_duplicate(gateway, monkeypatch):
    monkeypatch.setattr(loop, '_can_speak', lambda w: False)
    assert not gateway.send(where='group:51', text='测试')['ok']
    assert not gateway.calls
    monkeypatch.setattr(loop, '_can_speak', lambda w: True)
    def broken(*a):
        raise RuntimeError('ledger')
    monkeypatch.setattr(loop.advisor, 'record_outgoing', broken)
    result = gateway.send(where='group:51', text='测试')
    assert result['ok'] and result['emitted'] and '记账异常' in result['text']
    assert len(gateway.calls) == 1


@pytest.mark.parametrize('cross_window', [False, True])
def test_main_window_turn_after_explicit_send(gateway, host, cross_window, monkeypatch):
    monkeypatch.setattr(loop, 'speak_sync', host.real_speak_sync)
    turn = host.turn
    turn.context = replace(turn.context, grants={**turn.context.grants, 'send_message': TOOLS['send_message']})
    seen = []
    if not cross_window:
        gateway.replies.append(dict(status='ok', retcode=0, data=dict(
            message_id=91, time=1, message_type='group', group_id=51)))

    def model(ctx, messages, **kw):
        if ctx.where_key == chat_windows.NOTICE:
            return reply('read', 'group:51')
        seen.append((ctx.where_key, messages))
        if len(seen) == 1:
            args = (dict(where='private:52', text='合成私聊') if cross_window else
                    dict(where='group:51', reply_row=db.scalar('SELECT id FROM chat_inbox'),
                         mentions=['101'], text='合成群答'))
            return tool_reply(calls=[('send_message', args)])
        if len(seen) == 2 and cross_window:
            return reply(text='已转告')
        return tool_reply(calls=[('no_reply', {})])

    host.model = model
    async def run():
        turn.start(OutboundGate('service'))
        try:
            host.send(91, '合成提问')
            await wait_for(lambda: db.scalar('SELECT SUM(processed) FROM chat_inbox') == 1)
            assert len(seen) == 2
            receipts = [m['content'] for m in seen[1][1] if m['role'] == 'tool']
            target = 'private:52' if cross_window else 'group:51'
            assert any(target in r and '-77' in r for r in receipts), receipts
            assert not host.sent
            assert db.scalar('SELECT delivery FROM chat_inbox') == (
                'processed_without_send' if cross_window else 'confirmed')
            host.send(92, '合成后续')
            await wait_for(lambda: db.scalar('SELECT SUM(processed) FROM chat_inbox') == 2)
            assert [w for w, _ in seen] == ['group:51'] * 3
            assert [a for a, _ in gateway.calls] == (
                ['send_private_msg'] if cross_window else ['get_msg', 'send_group_msg'])
            assert str(seen[2][1]).count('@101 合成群答') == (0 if cross_window else 1)
            assert db.scalar('SELECT COUNT(*) FROM messages WHERE where_key=? AND is_bot=1', (target,)) == 1
            history = str(db.rows("SELECT reply FROM turns WHERE where_key='group:51'"))
            assert '合成私聊' not in history and '已转告' not in history
            if not cross_window:
                assert '合成群答' in history
        finally:
            await turn.stop()
    asyncio.run(run())
