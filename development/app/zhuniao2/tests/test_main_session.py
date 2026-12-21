"""Single main decision engine; only fake model/dispatch and temporary storage."""
from contextvars import ContextVar, copy_context
from types import SimpleNamespace as NS

import pytest

from zhuniao import brain, config, execution
from zhuniao.tools import ToolSpec


class Cfg(dict):
    __getattr__ = dict.get


def reply(text='', calls=()):
    return {'choices': [{'message': {'content': text, 'tool_calls': [
        {'id': cid, 'type': 'function', 'function': {'name': name, 'arguments': '{}'}}
        for cid, name in calls]}}],
        'usage': {'prompt_tokens': 10, 'completion_tokens': 2, 'prompt_tokens_details': {'cached_tokens': 0}}}


@pytest.fixture(autouse=True)
def isolated(zb_db, tmp_path):
    config.set_config(config.get_config().with_overrides(workspace_dir=str(tmp_path / 'workspace')))


def context(actor='a', where='private:a', grants=None):
    return execution.ExecutionContext(actor, where, grants or {}, execution.ContinuousBudget(seconds=None))


def submit(session, text, ctx, model, dispatch=None, **kw):
    deps = NS(config=Cfg(llm_temperature=.2, llm_max_tokens=100), chat=model,
              dispatch=dispatch or (lambda *a, **k: {'ok': True, 'text': '', 'payload': None}),
              compose=lambda text, **kw: [{'role': 'system', 'content': 'fixed'}, {'role': 'user', 'content': text}])
    return session.submit(text, context=ctx, dependencies=deps,
                          messages=[{'role': 'user', 'content': text}], **kw)


def test_main_inputs_always_share_history_and_external_delivery(monkeypatch):
    from zhuniao import work_context
    loaded = []; original = work_context.load_shared
    def load():
        loaded.append(True)
        return original()
    monkeypatch.setattr(work_context, 'load_shared', load)
    s = brain.MainSession(); seen = []; c = context()
    def model(messages, **kw):
        seen.append(messages)
        return reply('done')
    submit(s, 'DEFAULT_SHARED_FIRST', c, model)
    assert s.advance().idle
    work_context.append_delivery(event_id='between-main-events', where_key=c.where_key,
        message_ids=[], text='EXTERNAL_DELIVERY', status='confirmed')
    submit(s, 'DEFAULT_SHARED_SECOND', c, model, shared_context=False)
    assert s.advance().idle
    assert len(loaded) == 1
    assert 'DEFAULT_SHARED_FIRST' in str(seen[-1]) and 'EXTERNAL_DELIVERY' in str(seen[-1])
    assert 'DEFAULT_SHARED_SECOND' in str(seen[-1])
    s.close()


def test_continuous_conversation_idle_identity_and_close():
    s = brain.MainSession(); seen = []; c = context()
    def model(messages, **kw):
        seen.append(messages)
        assert execution.current().actor == 'a'
        return reply('answer')
    assert s.advance().idle
    one = submit(s, 'FIRST', c, model)
    assert s.advance().idle
    two = submit(s, 'SECOND', c, model)
    r = s.advance()
    assert r.output.source_id == two and r.idle
    assert any(m.get('content') == 'answer' for m in seen[-1])
    assert any('FIRST' in str(m.get('content')) for m in seen[-1])
    assert execution.current() is None
    assert s.advance().idle and len(seen) == 2
    submit(s, 'again', c, model, event_id=one)
    with pytest.raises(ValueError, match='duplicate'):
        submit(s, 'duplicate active', c, model, event_id=one)
    assert len(s.close()) == 1 and s.close() == []
    assert len(seen) == 2


def test_model_arrival_discards_unsent_draft_and_accounts_request():
    s = brain.MainSession(); c = context(); dispatched = []; count = [0]
    spec = ToolSpec('send_message', '', lambda: None)
    c = context(grants={'send_message': spec})
    def model(messages, **kw):
        count[0] += 1
        if count[0] == 1:
            submit(s, 'NEW', c, model)
            return reply(calls=[('old', 'send_message')])
        return reply('done')
    first = submit(s, 'OLD', c, model, lambda *a, **kw: dispatched.append(1))
    r = s.advance()
    assert not r.idle and s.receipts[first].rounds == 1
    assert not dispatched and not any(m.get('tool_calls') for m in s._engine.convo)
    result = s.advance()
    assert result.idle and result.output.source_id != first
    assert {v.source_id for v in result.settled} >= {first}
    assert s.advance().idle
    assert len(dispatched) == 0
    s.close()


def test_tool_arrival_completes_protocol_without_replay():
    s = brain.MainSession(); spec = ToolSpec('action', '', lambda: None)
    c = context(grants={'action': spec}); executed = []; n = [0]
    def model(messages, **kw):
        n[0] += 1
        return reply(calls=[('one', 'action'), ('two', 'action')]) if n[0] == 1 else reply('done')
    def dispatch(*a, **kw):
        executed.append(1)
        submit(s, 'interrupt', c, model)
        return {'ok': True, 'text': 'actually done', 'emitted': True, 'payload': None}
    event = submit(s, 'initial', c, model, dispatch)
    r = s.advance()
    assert not r.idle and executed == [1]
    assert brain._persistable(s._engine.convo)
    assert s._engine.convo[-1]['tool_call_id'] == 'two'
    assert '未执行' in s._engine.convo[-1]['content']
    assert s.advance().idle
    assert s.advance().idle  # No old-source tail is resumed.
    assert executed == [1]
    s.close()


def test_host_binding_authority_isolated_and_submit_no_io():
    marker = ContextVar('test_host_binding', default='outside')
    s = brain.MainSession(); observations = []
    def bound(value):
        env = copy_context(); env.run(marker.set, value); return env
    def model(messages, **kw):
        observations.append((marker.get(), execution.current().actor, [x['function']['name'] for x in kw['tools'] or []]))
        return reply('done')
    a = ToolSpec('a_only', '', lambda: None); b = ToolSpec('b_only', '', lambda: None)
    submit(s, 'a', context(grants={'a_only': a}), model, bindings=bound('A'))
    submit(s, 'b', context('b', 'private:b', {'b_only': b}), model, bindings=bound('B'))
    assert not observations
    s.advance(); s.advance()
    assert len(observations) == 1
    assert observations[0][:2] == ('B', 'b') and 'b_only' in observations[0][2] and 'a_only' not in observations[0][2]
    assert marker.get() == 'outside' and execution.current() is None
    s.close()


def test_unknown_terminal_no_retry_and_close_busy():
    s = brain.MainSession(); spec = ToolSpec('action', '', lambda: None)
    c = context(grants={'action': spec}); calls = []
    def model(*a, **kw):
        with pytest.raises(RuntimeError, match='busy'):
            s.close()
        return reply(calls=[('one', 'action'), ('two', 'action')])
    def dispatch(*a, **kw):
        calls.append(1)
        return {'ok': False, 'text': 'unknown', 'error_code': 'qq_result_unknown'}
    submit(s, 'go', c, model, dispatch)
    r = s.advance()
    assert r.idle and 'qq_result_unknown' in r.settled[0].thought.error
    assert calls == [1] and brain._persistable(s._engine.convo)
    assert s.advance().idle
    s.close()
    assert calls == [1]


def test_source_media_retained_not_attached_to_new_context(monkeypatch):
    from zhuniao.tools import images
    from zhuniao.outbound_gate import GateClosed
    s = brain.MainSession(); spec = images.SPEC; c = context(grants={'read_image': spec})
    other = context(grants={'read_image': spec}); requests = []; count = [0]
    parts = [{'type': 'text', 'text': 'owned pixels'}, {'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,FAKE'}}]
    prepared = images._Prepared(c, parts, {}); prepared.dispatched = spec
    monkeypatch.setattr(images, 'check', lambda *a: None)
    def accept(payload, ctx, actual):
        return payload is prepared and payload.owner == (ctx.id, ctx.actor, ctx.where_key) and actual is spec
    monkeypatch.setattr(images, 'accept', accept)
    def model(messages, **kw):
        requests.append(messages); count[0] += 1
        return reply(calls=[('image', 'read_image')]) if count[0] == 1 else reply('done')
    def dispatch(*a, **kw):
        return {'ok': True, 'text': '', 'payload': prepared}
    submit(s, 'read', c, model, dispatch)
    assert not s.advance().idle
    submit(s, 'other context', other, model)
    s.advance()
    assert any(m.get('content') == parts for m in requests[-1])
    assert s.advance().idle
    submit(s, 'same context later', c, model)
    s.advance()
    assert any(m.get('content') == parts for m in requests[-1])
    assert not s._engine.media and s._engine.image_history
    s.close()


def test_shared_load_once_and_real_compression(monkeypatch):
    from zhuniao import work_context as store
    from zhuniao.tools import call_spec, tool_snapshot
    s = brain.MainSession(); original = store.load_shared; loads = []
    def load():
        loads.append(1); return original()
    monkeypatch.setattr(store, 'load_shared', load)
    spec = tool_snapshot()['compress_context']; c = context(grants={'compress_context': spec})
    count = [0]
    def model(messages, **kw):
        count[0] += 1
        if count[0] == 2:
            return {'choices': [{'message': {'content': '', 'tool_calls': [{'id': 'compress', 'type': 'function',
                'function': {'name': 'compress_context', 'arguments': '{"summary":"kept decision","keep_last":2,"release_tokens":500}'}}]}}]}
        return reply('done')
    submit(s, 'first shared', c, model, shared_context=True)
    assert s.advance().idle
    submit(s, 'second shared', c, model, call_spec, shared_context=True)
    assert not s.advance().idle
    assert s.advance().idle
    assert loads == [1]
    assert brain._persistable(s._engine.convo)
    assert s._engine.shared_revision > 0
    assert s._engine._media_fields
    s.close()


def test_current_image_binding_preserved_with_original_context(monkeypatch):
    from zhuniao import vision
    s = brain.MainSession(); c = context(); other = context(); observed = []
    def current_images(*a, **kw):
        ctx = execution.current()
        vision._CURRENT_IMAGES.set(((ctx.id, ctx.actor, ctx.where_key), (b'owned-image',)))
        return [{'type': 'text', 'text': 'inbound pixels'}]
    monkeypatch.setattr(vision, 'current_images', current_images)
    def model(*a, **kw):
        try:
            observed.append(vision._bound_images()[1])
        except ValueError:
            observed.append(None)
        return reply('done')
    submit(s, 'image', c, model, image_urls=['fake:never-downloaded'])
    s.advance()
    submit(s, 'same context', c, model)
    s.advance()
    submit(s, 'new context', other, model)
    s.advance()
    assert observed == [(b'owned-image',), (), ()]  # Retired current:N slots are not inherited by new inputs.
    s.close()


@pytest.mark.parametrize('kind', ['inbound', 'read_image'])
def test_image_submission_provenance_survives_other_source_failure(monkeypatch, kind):
    from zhuniao import vision, work_context
    from zhuniao.tools import images, call_spec, tool_snapshot
    s = brain.MainSession(); spec = images.SPEC
    private = context('owner', 'private:owner', {'read_image': spec})
    group = context('group-user', 'group:room', {'read_image': spec})
    parts = [{'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,PRIVATE_PIXELS'}}]
    prepared = images._Prepared(private, parts, {}); prepared.dispatched = spec
    monkeypatch.setattr(images, 'check', lambda *a: None)
    monkeypatch.setattr(images, 'accept', lambda p, ctx, actual: p is prepared and p.owner == (ctx.id, ctx.actor, ctx.where_key) and actual is spec)
    monkeypatch.setattr(vision, 'current_images', lambda *a, **k: list(parts))
    seen = []; calls = [0]
    def model(messages, **kw):
        seen.append(messages); calls[0] += 1
        return reply(calls=[('private-read', 'read_image')]) if kind == 'read_image' and calls[0] == 1 else reply('done')
    original = submit(s, 'private image', private, model,
        lambda *a, **k: {'ok': True, 'text': '', 'payload': prepared},
        scene_message_ids=[101], **({'image_urls': ['fake:image']} if kind == 'inbound' else {}))
    if kind == 'read_image':
        assert not s.advance().idle
    assert s.advance().idle
    receipts = [m for m in s._engine.convo if (m.get('source') or {}).get('kind') == 'image_submission_receipt']
    assert len(receipts) == 1
    source = receipts[0]['source']
    assert source['run_id'] == original and source['actor'] == 'owner' and source['where_key'] == private.where_key
    assert source['scene_message_ids'] == [101] and source['image_kind'] == kind
    assert source.get('tool_call_id') == ('private-read' if kind == 'read_image' else None)
    group_count = [0]
    def group_model(messages, **kw):
        seen.append(messages); group_count[0] += 1
        return reply(calls=[('group-read', 'read_image')]) if group_count[0] == 1 else reply('done')
    group_event = submit(s, 'group read', group, group_model,
        lambda *a, **k: {'ok': False, 'text': 'UNSEEN', 'payload': None}, scene_message_ids=[202])
    assert not s.advance().idle
    assert s.advance().idle
    assert str(seen[-1]).count('data:image/png;base64,PRIVATE_PIXELS') == 1
    assert sum('【图片提交事实' in str(m.get('content')) for m in seen[-1]) == 1
    failure = next(m['content'] for m in seen[-1] if m.get('tool_call_id') == 'group-read')
    assert '本次图片未能附上。' in failure and group_event in failure and 'group:room' in failure
    assert '仍随本轮' not in failure
    submit(s, 'private return', private, model)
    assert s.advance().idle
    assert any(m.get('content') == parts for m in seen[-1])
    labels = [m['content'] for m in seen[-1] if str(m.get('content', '')).startswith('【历史图片附件')]
    assert len(labels) == 1 and original in labels[0] and '101' in labels[0]
    assert sum((m.get('source') or {}).get('kind') == 'image_submission_receipt' for m in s._engine.convo) == 1
    # Use the real registered compressor; retained material must not resurrect archived receipt.
    for i in range(5):
        submit(s, f'after image {i}', group, lambda *a, **k: reply('done'))
        assert s.advance().idle
    from zhuniao.tools import work_context as work_tools
    work_tools.bind_session(group.actor, group.where_key, shared=True)
    compact = tool_snapshot()['compress_context']
    assert call_spec(compact, {'summary': 'IMAGE_ARCHIVED', 'keep_last': 2},
        context=context(group.actor, group.where_key, {'compress_context': compact}))['ok']
    compressed = work_context.load_shared()['messages']
    work_tools.unbind_session()
    assert '【图片提交事实' not in str(compressed)
    submit(s, 'private after archive', private, model)
    assert s.advance().idle
    assert not any(m.get('content') == parts for m in seen[-1])
    assert '【图片提交事实' not in str(seen[-1]) and '【图片提交事实' not in str(s._engine.convo)
    # Restore the actual archived anchor in the same shared session, using the real store API.
    archives = work_context.search_archives(work_context.SHARED_OWNER, work_context.SHARED_SESSION, '')
    archive = next(a for a in archives['archives'] if '图片提交事实' in str(work_context.read_archive(
        work_context.SHARED_OWNER, work_context.SHARED_SESSION, a['id'])))
    restored = work_context.restore(work_context.SHARED_OWNER, work_context.SHARED_SESSION, archive['id'],
        expected_revision=work_context.load_shared()['revision'])
    submit(s, 'private restored', private, model)
    assert s.advance().idle
    assert any(m.get('content') == parts for m in seen[-1])
    s.close()


@pytest.mark.parametrize('failure', ['zero_pixels', 'model_error'])
def test_image_submission_receipt_requires_pixels_and_normal_model_return(monkeypatch, failure):
    from zhuniao import vision
    monkeypatch.setattr(vision, 'current_images', lambda *a, **k:
        [{'type': 'text', 'text': 'download failed'}] if failure == 'zero_pixels' else
        [{'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,FAKE'}}])
    s = brain.MainSession()
    def model(*a, **kw):
        if failure == 'model_error':
            raise RuntimeError('fake model failed')
        return reply('done')
    submit(s, 'image', context(), model, image_urls=['fake:image'])
    s.advance()
    assert not any((m.get('source') or {}).get('kind') == 'image_submission_receipt' for m in s._engine.convo)
    s.close()


def test_image_receipt_precedes_interrupted_response_and_checkpoint_failure(monkeypatch):
    from zhuniao import vision
    parts = [{'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,FAKE'}}]
    monkeypatch.setattr(vision, 'current_images', lambda *a, **k: parts)
    s = brain.MainSession(); c = context(); seen = []; first = [True]; group_round = [0]
    from zhuniao.tools import images
    group = context('other', 'group:other', {'read_image': images.SPEC})
    def group_model(messages, **kw):
        seen.append(messages); group_round[0] += 1
        return reply(calls=[('group-read', 'read_image')]) if group_round[0] == 1 else reply('group done')
    def model(messages, **kw):
        seen.append(messages)
        if first[0]:
            first[0] = False
            submit(s, 'interrupt', group, group_model,
                lambda *a, **k: {'ok': False, 'text': 'UNSEEN', 'payload': None})
            return reply('discarded')
        return reply('private done')
    event = submit(s, 'image', c, model, image_urls=['fake:image'])
    result = s.advance()
    assert not result.idle
    receipts = [m for m in s._engine.convo if (m.get('source') or {}).get('kind') == 'image_submission_receipt']
    assert len(receipts) == 1 and receipts[0]['source']['run_id'] == event
    assert 'discarded' not in str(s._engine.convo)
    assert not s.advance().idle  # Fresh group input executes its failed read_image.
    result = s.advance()  # One current decision settles both admitted sources.
    assert result.idle and result.output.source_id != event
    assert {v.source_id for v in result.settled} >= {event}
    assert any(m.get('content') == parts for m in seen[-1])
    assert s.advance().idle
    assert sum(m.get('content') == parts for m in seen[-1]) == 1
    assert sum('【图片提交事实' in str(m.get('content')) for m in seen[-1]) == 1
    assert 'group:other' in next(m['content'] for m in seen[-1] if m.get('tool_call_id') == 'group-read')
    assert s.advance().idle
    s.close()
    s = brain.MainSession()
    def checkpoint(messages):
        if any((m.get('source') or {}).get('kind') == 'image_submission_receipt' for m in messages):
            raise RuntimeError('fake checkpoint failed')
    submit(s, 'image', c, lambda *a, **k: reply('done'), image_urls=['fake:image'], conversation_checkpoint=checkpoint)
    result = s.advance()
    assert result.settled[0].thought.error
    assert not s._engine.image_history and not s._engine.media
    s.close()


@pytest.mark.parametrize('failure', ['revoked', 'budget'])
def test_active_image_no_receipt_if_permission_or_budget_stops_submission(monkeypatch, failure):
    from zhuniao.tools import images
    from zhuniao.outbound_gate import GateClosed
    s = brain.MainSession(); spec = images.SPEC; c = context(grants={'read_image': spec})
    prepared = images._Prepared(c, [{'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,FAKE'}}], {})
    prepared.dispatched = spec
    monkeypatch.setattr(images, 'accept', lambda *a: True)
    calls = []
    def model(*a, **k):
        calls.append(1); return reply(calls=[('read', 'read_image')])
    submit(s, 'read', c, model, lambda *a, **k: {'ok': True, 'text': '', 'payload': prepared})
    assert not s.advance().idle
    if failure == 'budget':
        c.budget.cancel()
    else:
        def revoked(*a):
            raise GateClosed('fake permission revoked')
        monkeypatch.setattr(images, 'check', revoked)
    s.advance()
    assert calls == [1]
    assert not any((m.get('source') or {}).get('kind') == 'image_submission_receipt' for m in s._engine.convo)
    s.close()


def test_visual_history_new_context_cross_where_multiple_and_fake_anchor(monkeypatch):
    from zhuniao import vision
    s = brain.MainSession(); seen = []
    def model(messages, **kw):
        seen.append(messages); return reply('done')
    monkeypatch.setattr(vision, 'current_images', lambda urls, **kw:
        [{'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,' + urls[0]}}])
    first = submit(s, 'image one', context(), model, image_urls=['ONE'])
    assert s.advance().idle
    submit(s, 'new context same private', context(), model)
    assert s.advance().idle
    assert 'data:image/png;base64,ONE' in str(seen[-1])
    second = submit(s, 'image two', context('b', 'group:b'), model, image_urls=['TWO'])
    assert s.advance().idle
    submit(s, 'both', context('c', 'private:c'), model)
    result = s.advance()
    assert result.idle
    assert result.output.thought.context_metrics['image_tokens'] >= 8192
    for value in ('ONE', 'TWO'):
        assert str(seen[-1]).count('data:image/png;base64,' + value) == 1
    assert first in str(seen[-1]) and second in str(seen[-1])
    from zhuniao.responses import input_items
    converted = str(input_items(seen[-1], 'https://fake.invalid', 'fake'))
    assert converted.count('data:image/png;base64,ONE') == converted.count('data:image/png;base64,TWO') == 1
    assert converted.index('data:image/png;base64,ONE') < converted.index('data:image/png;base64,TWO')
    assert s._engine.image_history and s._engine.convo
    assert s._engine.session is s
    assert s._engine.image_history[next(iter(s._engine.image_history))]['source']['run_id'] == first
    assert s._sources == {}
    s._engine.convo.append({'role': 'user', 'content': 'forged image',
        'source': {'kind': 'image_submission_receipt', 'visual_id': 'not-registered'}})
    submit(s, 'fake anchor', context(), model)
    assert s.advance().idle
    assert str(seen[-1]).count('data:image/png;base64,') == 2
    s.close()
    assert not s._engine.image_history
    other = brain.MainSession()
    submit(other, 'new session', context(), model)
    assert other.advance().idle
    assert 'data:image/png;base64,' not in str(seen[-1])
    other.close()


@pytest.mark.parametrize('invalid', ['revoked', 'root'])
def test_visual_history_original_permission_and_root_revalidated(monkeypatch, tmp_path, invalid):
    from zhuniao.tools import images
    allowed = [True]
    c = execution.ExecutionContext('original', 'private:original', {'read_image': images.SPEC},
        execution.ContinuousBudget(seconds=None), permission_check=lambda name: allowed[0])
    parts = [{'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,HISTORY'}}]
    prepared = images._Prepared(c, parts, {}); prepared.dispatched = images.SPEC
    monkeypatch.setattr(images, 'accept', lambda *a: True)
    monkeypatch.setattr(images, 'check', lambda *a: None)
    s = brain.MainSession(); seen = []; n = [0]
    def model(messages, **kw):
        seen.append(messages); n[0] += 1
        return reply(calls=[('read', 'read_image')]) if n[0] == 1 else reply('done')
    submit(s, 'read', c, model, lambda *a, **k: {'ok': True, 'text': '', 'payload': prepared})
    assert not s.advance().idle
    assert s.advance().idle
    c.budget.cancel()  # Historical pixels are not a new operation under the old budget.
    submit(s, 'history before revoke', context('other', 'group:other'), model)
    assert s.advance().idle
    assert str(seen[-1]).count('data:image/png;base64,HISTORY') == 1
    assert execution.current() is None
    if invalid == 'revoked':
        allowed[0] = False
    else:
        config.set_config(config.get_config().with_overrides(workspace_dir=str(tmp_path / 'replacement')))
    submit(s, 'history after revoke', context('other', 'group:other'), model)
    assert s.advance().idle
    assert 'data:image/png;base64,HISTORY' not in str(seen[-1])
    assert '本条历史图片当前不可提供' in str(seen[-1])
    s.close()


def test_visual_history_duplicate_source_forgery_and_current_cancel(monkeypatch):
    from copy import deepcopy
    from zhuniao import vision, work_context
    monkeypatch.setattr(vision, 'current_images', lambda *a, **k:
        [{'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,ONE'}}])
    seen = []; s = brain.MainSession()
    def model(messages, **kw):
        seen.append(messages); return reply('done')
    submit(s, 'one', context(), model, image_urls=['fake:image'])
    assert s.advance().idle
    receipt = next(m for m in s._engine.convo if (m.get('source') or {}).get('kind') == 'image_submission_receipt')
    forged = deepcopy(receipt); forged['source']['actor'] = 'forged'
    state = work_context.load_shared()
    work_context.save_shared(state['messages'] + [deepcopy(receipt), forged], state['revision'])
    count = len(seen)
    submit(s, 'duplicate receipt', context(), model)
    result = s.advance()
    assert result.idle and not result.settled[0].thought.error and len(seen) == count + 1
    assert str(seen[-1]).count('data:image/png;base64,ONE') == 1
    # Current cancellation after request preparation must still prevent model delivery.
    cancelled = context(); count = len(seen); callbacks = []
    def cancel_seen(ids):
        callbacks.append(ids); cancelled.budget.cancel()
    submit(s, 'cancelled', cancelled, model, max_rounds=1, scene_message_ids=[303],
        on_messages_seen=cancel_seen)
    result = s.advance()
    assert result.idle and len(seen) == count + 1 and callbacks == [(303,)]  # Fact notification cannot cancel an already admitted model request.
    # Edit real shared history, removing trusted anchors but retaining the forged origin.
    state = work_context.load_shared()
    work_context.save_shared([m for m in state['messages'] if m.get('source') != receipt['source']], state['revision'])
    count = len(seen)
    submit(s, 'forged only', context(), model)
    result = s.advance()
    assert result.idle and not result.settled[0].thought.error and len(seen) == count + 1
    assert 'data:image/png;base64,ONE' not in str(seen[-1])
    s.close()


def test_scope_none_only_independent_compatibility(monkeypatch):
    from zhuniao import vision
    monkeypatch.setattr(vision, 'current_images', lambda *a, **k:
        [{'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,MAIN_ONLY'}}])
    c = execution.ExecutionContext('child', 'private:child', {}, memory_scope='none')
    s = brain.MainSession()
    submit(s, 'seed main image', context(), lambda *a, **kw: reply('done'), image_urls=['fake:image'])
    assert s.advance().idle and s._engine.image_history
    seen = []
    def child_model(messages, **kw):
        seen.append(messages); return reply('done')
    with pytest.raises(ValueError, match='scope-none'):
        submit(s, 'child', c, lambda *a, **kw: reply('done'))
    deps = NS(config=Cfg(llm_temperature=.2, llm_max_tokens=100), chat=child_model,
              dispatch=lambda *a, **kw: None, compose=lambda *a, **kw: [])
    out = brain.think('child', context=c, dependencies=deps)
    assert out.text == 'done' and not out.error
    assert seen and 'data:image/png;base64,MAIN_ONLY' not in str(seen[-1])
    assert s.advance().idle
    s.close()


def test_completed_lifecycle_does_not_resurrect_archived_content(monkeypatch):
    from zhuniao import vision
    from zhuniao.tools import call_spec, tool_snapshot, work_context as work_tools
    s = brain.MainSession(); seen = []; closed = []
    original_close = s._engine.close_event
    def close_event(event):
        closed.append((event.id, event.bindings.get(vision._CURRENT_IMAGES)))
        original_close(event)
        assert event.bindings.get(vision._CURRENT_IMAGES) is None
    monkeypatch.setattr(s._engine, 'close_event', close_event)
    def model(messages, **kw):
        seen.append(messages)
        return reply('complete once')
    c = context(); old = 'ARCHIVE_OLD_EVENT_CONTENT'
    first = submit(s, old, c, model)
    result = s.advance()
    assert result.output.source_id == first and result.idle and result.output.thought.text == 'complete once'
    assert not s.sources_status() and not s._sources
    assert old in str(s._engine.convo) and brain._persistable(s._engine.convo)
    assert closed[0][0] == first and closed[0][1] is not None
    # Real registered compactor, with enough complete conversation groups to archive old text.
    for i in range(4):
        submit(s, f'newer group {i}', c, model)
        assert s.advance().idle
    spec = tool_snapshot()['compress_context']
    work_tools.bind_session(c.actor, c.where_key, shared=True)
    from zhuniao import work_context
    out = call_spec(spec, {'summary': 'ARCHIVED_DECISION', 'keep_last': 2},
                    context=context(grants={'compress_context': spec}))
    assert out['ok']
    compressed = work_context.load_shared()['messages']
    s._engine.convo[:] = compressed
    s._engine.shared_baseline = list(compressed)
    work_tools.unbind_session()
    assert old not in str(s._engine.convo)
    pending = submit(s, 'NEW_PENDING_MUST_STAY_VISIBLE', c, model)
    assert list(s._inbox) == [pending] and pending in s._sources
    assert not s.sources_status()  # Not selectable until actual admission.
    assert s.advance().output.source_id == pending
    statuses = [m['content'] for m in seen[-1] if str(m.get('content', '')).startswith('【宿主输入状态')]
    assert len(statuses) == 1 and old not in statuses[0] and first not in statuses[0]
    assert pending in statuses[0] and 'NEW_PENDING_MUST_STAY_VISIBLE' in str(seen[-1])
    assert old not in str(seen[-1])
    assert s.advance().idle
    remaining = submit(s, 'cancel me', c, model)
    returned = s.close()
    assert len(returned) == 1 and returned[0].source_id == remaining and returned[0].thought.stopped
    assert closed[-1][0] == remaining
    assert not s._sources and not s._inbox and s.process.source is None
    assert s.close() == []


def test_shared_advance_refreshes_external_delivery_without_reviving_archive():
    from zhuniao import work_context
    from zhuniao.tools import call_spec, tool_snapshot
    s = brain.MainSession(); seen = []; rounds = [0]
    spec = tool_snapshot()['compress_context']; c = context(grants={'compress_context': spec})
    def model(messages, **kw):
        seen.append(messages); rounds[0] += 1
        if rounds[0] == 7:
            return {'choices': [{'message': {'content': '', 'tool_calls': [{'id': 'archive', 'type': 'function',
                'function': {'name': 'compress_context', 'arguments': '{"summary":"DECISION_ONLY","keep_last":2,"release_tokens":500}'}}]}}]}
        return reply('done')
    for i in range(6):
        submit(s, 'OLD_TO_ARCHIVE' if i == 0 else f'group {i}', c, model, shared_context=True)
        assert s.advance().idle
    submit(s, 'compress then resume', c, model, call_spec, shared_context=True)
    assert not s.advance().idle
    assert 'OLD_TO_ARCHIVE' not in str(work_context.load_shared()['messages'])
    for status in ('confirmed', 'unknown', 'processed_without_send'):
        work_context.append_delivery(event_id='external-' + status, where_key=c.where_key,
            message_ids=[], text='CONFIRMED_TEXT' if status == 'confirmed' else '',
            submitted_text='SUBMITTED_UNKNOWN' if status == 'unknown' else '', status=status)
    assert s.advance().idle
    request = seen[-1]
    assert 'OLD_TO_ARCHIVE' not in str(request)
    receipts = [m for m in request if '【普通发送事实回执' in str(m.get('content', ''))]
    assert len(receipts) == 3
    for status in ('confirmed', 'unknown', 'processed_without_send'):
        assert sum('"event_id": "external-' + status + '"' in m['content'] for m in receipts) == 1
    s.close()
