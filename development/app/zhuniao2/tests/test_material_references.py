"""Synthetic OneBot receipts only; never start a host or contact a gateway."""
import asyncio
from collections import OrderedDict
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from zhuniao import execution, file_url, forward_messages as forwards, main_runtime, qq, tools
from zhuniao import qq_file_attachments as attachments
from zhuniao.brain import MainSession
from zhuniao.tools import qq_files
from zhuniao.tools.qq import qq_read_forward
from test_daily_impressions_runtime import reply
from test_main_session import submit


@pytest.fixture
def host(zb_db, monkeypatch):
    runtime = SimpleNamespace(_session=MainSession())
    monkeypatch.setattr(main_runtime, 'current', lambda: runtime)
    monkeypatch.setitem(qq.ONLINE, 'qq号', '900')
    monkeypatch.setattr(attachments, '_ITEMS', {})
    monkeypatch.setattr(forwards, '_VIEWS', OrderedDict())
    monkeypatch.setattr(forwards, '_LATEST', {})
    runtime.gateway = Mock(return_value={'status': 'ok', 'retcode': 0,
                                         'data': {'url': 'https://example.invalid/sample'}})

    def download(url, root, check, **kw):
        check()
        path = file_url._reserve(root)
        path.write_bytes(b'synthetic document')
        return path

    runtime.download = Mock(side_effect=download)
    monkeypatch.setattr(qq_files, '_llbot_raw', runtime.gateway)
    monkeypatch.setattr(file_url, 'download_resource', runtime.download)
    try:
        yield runtime
    finally:
        runtime._session.close()


def context(host, actor='222', where='group:333'):
    ctx = execution.service_context(actor, where, names={
        'read_qq_attachment', 'download_qq_attachment', 'qq_read_forward'},
        approval_source=execution.OPEN_POLICY)
    return ctx.for_decision(host._session._owner)


def event(**fields):
    return dict(dict(post_type='message', message_type='private', user_id=111, self_id=900,
                     sender={'nickname': 'test', 'user_id': 111}, message_id=-7, message=[
                         {'type': 'file', 'data': {'file': 'sample.txt', 'file_id': 'file-A',
                                                   'file_hash': 'hash-A'}}]), **fields)


def attachment(**kw):
    packet = event(**kw)
    received = qq.normalize(packet)
    attachments.receive(received, packet)
    return received['文件'][0]['attachment_id']


def forward(body='first', **kw):
    received = qq.normalize(event(message=[{'type': 'forward', 'data': {'id': 'card'}}], **kw))
    call = AsyncMock(return_value={'messages': [{'message': body}]})
    asyncio.run(forwards.receive(received, call))
    call.assert_awaited_once_with('get_forward_msg', message_id='card', id='card')
    return received


def read_card(ctx, ident):
    with execution.bind(ctx):
        return qq_read_forward.__wrapped__(ident)


@pytest.mark.parametrize('name', ['read_qq_attachment', 'download_qq_attachment'])
def test_private_attachment_uses_receipt_not_requester(host, name):
    ident = attachment()
    ctx = context(host, 'activity', '')
    result = tools.call_spec(tools.TOOLS[name], {'attachment_id': ident, 'who': '777',
                             'where_key': 'private:777'}, context=ctx, audit=Mock())
    assert result['ok'], result
    assert result['payload']['source'] == dict(account='900', where='private:111', uid='111', message_id='-7')
    assert 'hash-A' not in str(result) and 'example.invalid' not in str(result)
    if name == 'read_qq_attachment':
        assert 'synthetic document' in result['text'] and '低权威' in result['text']
        assert '仅当前发送者的私聊可读' not in result['text']
    else:
        assert Path(result['payload']['path']).read_bytes() == b'synthetic document'
    host.gateway.assert_called_once()
    assert host.gateway.call_args.args == ('get_private_file_url',
        dict(file_id='file-A', file_hash='hash-A', user_id='111'))
    assert ctx.actor == 'activity' and ctx.where_key == '' and not result.get('emitted')


def test_attachment_denies_other_owner_account_forgery_expiry_and_revocation(host, monkeypatch):
    ident = attachment()
    main = context(host)
    other = replace(context(host, '111', 'private:111'), main_owner=object())
    for ctx, key in [(other, ident), (main.child(['read_qq_attachment']), ident),
                     (main, 'file-A'), (main, 'unknown')]:
        with execution.bind(ctx):
            assert qq_files.read_qq_attachment(key)['error_code'] == 'qq_attachment_unavailable'
    for account in ('901', ''):
        monkeypatch.setitem(qq.ONLINE, 'qq号', account)
        with execution.bind(context(host, '111', 'private:111')):
            assert not qq_files.download_qq_attachment(ident)['ok']
    monkeypatch.setitem(qq.ONLINE, 'qq号', '900')
    assert not attachment(self_id=901)
    assert not attachment(message_type='group', group_id=333)
    assert not attachment(sender={'user_id': 222})
    packet = event()
    incoming = dict(qq.normalize(packet), message_id=-8)
    attachments.receive(incoming, packet)
    assert not incoming['文件'][0]['attachment_id']
    denied = replace(main, permission_check=lambda name: False)
    result = tools.call_spec(tools.TOOLS['read_qq_attachment'], {'attachment_id': ident},
                             context=denied, audit=Mock())
    assert result['error_code'] == 'execution_capability_denied'
    attachments._ITEMS[ident] = replace(attachments._ITEMS[ident], expires=0)
    with execution.bind(main):
        assert not qq_files.read_qq_attachment(ident)['ok']
    host.gateway.assert_not_called()
    host.download.assert_not_called()


def test_original_delegation_only_and_cancelled_budget(host):
    ident = attachment()
    scoped = context(host, '111', 'private:111').child(['read_qq_attachment'])
    with execution.bind(scoped):
        assert qq_files.read_qq_attachment(ident)['ok']
    main = context(host)
    main.budget.cancel()
    with execution.bind(main), pytest.raises(execution.BudgetExceeded):
        qq_files.read_qq_attachment(ident)
    host.gateway.assert_called_once()


def test_forward_reference_does_not_guess_source_or_use_latest_duplicate(host, monkeypatch):
    first = forward()
    second = forward('second', message_type='group', group_id=444, message_id=-8)
    ref = first['转发引用']
    assert ref.startswith('qqf:') and ref in first['合并转发']
    assert ref != second['转发引用']
    main = context(host)
    for ident, body, address in [(ref, 'first', 'private:111'),
                                 (second['转发引用'], 'second', 'group:444')]:
        result = read_card(main, ident)
        assert result['ok'] and body in result['text'] and address in result['text']
        assert '低权威' in result['text'] and not result.get('emitted')
    original = context(host, '111', 'private:111')
    assert read_card(original.child(['qq_read_forward']), 'card')['ok']
    assert not read_card(main.child(['qq_read_forward']), ref)['ok']
    assert not read_card(main, 'card')['ok']
    assert not read_card(main, ref + '0')['ok']
    assert not read_card(replace(original, main_owner=object()), ref)['ok']
    assert not read_card(replace(original, main_owner=object()), 'card')['ok']
    monkeypatch.setitem(qq.ONLINE, 'qq号', '901')
    assert not read_card(original, ref)['ok']
    assert not read_card(original, 'card')['ok']


def test_no_late_claim_of_unbound_receipts(host, monkeypatch):
    main = context(host)
    with monkeypatch.context() as patch:
        patch.setattr(main_runtime, 'current', Mock(side_effect=RuntimeError('unbound')))
        ident = attachment()
        received = forward()
    assert not received.get('转发引用')
    with execution.bind(main):
        assert not qq_files.read_qq_attachment(ident)['ok']
    assert not read_card(main, 'card')['ok']
    host.gateway.assert_not_called()


def test_real_main_dispatch_after_different_input(host):
    ident = attachment()
    ref = forward(message_id=8)['转发引用']
    session = host._session
    results = []

    def dispatch(spec, args, **kw):
        result = tools.call_spec(spec, args, audit=Mock(), **kw)
        results.append((spec.name, result))
        return result

    def model(messages, **kw):
        assert ident in str(messages) and ref in str(messages)
        if not results:
            return reply(calls=[('read_qq_attachment', {'attachment_id': ident}),
                                ('qq_read_forward', {'转发id': ref})])
        return reply('done')

    names = {'read_qq_attachment', 'qq_read_forward'}
    original = execution.service_context('111', 'private:111', names=names, approval_source=execution.OPEN_POLICY)
    later = execution.service_context('222', 'group:333', names=names, approval_source=execution.OPEN_POLICY)
    submit(session, f'{ident} {ref}', original, lambda *a, **kw: reply('noted'), memory_block='')
    assert session.advance().idle
    host.gateway.assert_not_called()
    submit(session, 'read both', later, model, dispatch, memory_block='')
    for _ in range(3):
        step = session.advance()
        if step.idle:
            break
    assert step.idle and not step.settled[0].thought.error
    assert [name for name, result in results] == ['read_qq_attachment', 'qq_read_forward']
    assert all(result['ok'] and not result.get('emitted') for _, result in results)
    assert 'synthetic document' in results[0][1]['text'] and 'first' in results[1][1]['text']


def test_account_change_during_gateway_lookup_stops_download(host, monkeypatch):
    ident = attachment()

    def changed(*args, **kw):
        monkeypatch.setitem(qq.ONLINE, 'qq号', '901')
        return host.gateway.return_value

    host.gateway.side_effect = changed
    with execution.bind(context(host)):
        assert not qq_files.download_qq_attachment(ident)['ok']
    host.gateway.assert_called_once()
    host.download.assert_not_called()


def test_forward_repeated_card_has_distinct_bounded_receipts(host):
    first = forward('original')
    latest = forward('updated', message_id=8)
    ref = first['转发引用']
    assert not forwards.read('private:111', ref)
    assert 'original' in read_card(context(host), ref)['text']
    assert 'updated' in read_card(context(host), latest['转发引用'])['text']
    assert 'updated' in read_card(context(host, '111', 'private:111'), 'card')['text']
    received = qq.normalize(event(message=[{'type': 'node', 'data': {'content': 'x' * 1000}}] * 40))
    call = AsyncMock()
    asyncio.run(forwards.receive(received, call))
    call.assert_not_awaited()
    assert len(received['合并转发']) <= forwards.MAX_CHARS
    with execution.bind(context(host)):
        text = forwards.read('group:333', received['转发引用'])
        assert 'xxx' in text and len(text) <= forwards.MAX_CHARS
        assert '超出部分未读取' in text
