"""Offline main-session/real-tool tests, using an isolated database and a synthetic model."""
from contextvars import Context
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from catalog_helpers import directory, schemas_by_name

from zhuniao import brain, config, daily_impressions as daily, db, execution, main_runtime
from zhuniao import impression_provenance as ip, message_cold as cold, message_provenance as mp
from zhuniao import profile_entries as pe, work_context
from zhuniao.tools import TOOLS, call_spec

PAGE = 'impression_study_page'
ADD = 'impression_study_add'
NOW = 2 * daily.DAY_MS


def reply(text='', calls=()):
    return {'choices': [{'message': {'content': text, 'tool_calls': [
        {'id': uuid4().hex, 'type': 'function', 'function': {'name': name, 'arguments': json.dumps(args)}}
        for name, args in calls]}}]}


def message(conn, n, ts, *, uid='101', where='group:5', text='', verified=True):
    text = text or f'RAW FIXTURE {n}'
    payload = {'where': where, 'uid': uid, 'text': text, '名字': 'Fixture',
               '是群': where.startswith('group:'), 'at_me': True, 'ts_ms': ts, 'message_id': n}
    receipt = mp.issue_qq(payload) if verified else None
    assert not verified or receipt is not None
    assert mp.insert_message(conn, dict(ts_ms=ts, where_key=where, who_id=uid, who_name='Fixture',
                                       text=text, is_bot=0, is_master=0, mentions_bot=1,
                                       raw='', dedup=str(n)), receipt)
    return int(conn.execute('SELECT id FROM messages WHERE dedup=?', (str(n),)).fetchone()[0])


def material(messages):
    items = [m['content'] for m in messages if isinstance(m.get('content'), str)
             and m['content'].startswith('【本印象整理来源的临时资料')]
    assert len(items) == 1
    return json.loads(items[0].split('\n', 1)[1])


@pytest.fixture
def runtime(monkeypatch, zb_db, tmp_path):
    config.set_config(config.get_config().with_overrides(workspace_dir=str(tmp_path / 'workspace')))
    monkeypatch.setattr(daily, 'now_ms', lambda: NOW)
    class Host:
        def __init__(self):
            self.session = brain.MainSession()
            self.results = []
            self.submissions = []
            self.ordinary_outputs = []
            self.counter = 0
            self.model = None

        def dependencies(self, model):
            def dispatch(spec, args, **kwargs):
                result = call_spec(spec, args, audit=lambda *a, **k: None, **kwargs)
                self.results.append((spec.name, result))
                return result
            return SimpleNamespace(config=config.get_config(), chat=model, dispatch=dispatch,
                                   compose=lambda text, **kw: [{'role': 'system', 'content': 'fixture'},
                                                               {'role': 'user', 'content': text}])

        def submit_wait_sync(self, text, *, context, **kwargs):
            self.counter += 1
            key = str(self.counter)
            if context.actor == daily.ACTOR:
                kwargs.setdefault('on_request_submitted', self.submissions.append)
            self.session.submit(text, context=context, event_id=key, dependencies=self.dependencies(self.model), **kwargs)
            for _ in range(20):
                item = self.session.advance()
                for settled in item.settled:
                    if settled.source_id != key and context.actor == daily.ACTOR:
                        assert not settled.thought.error
                        self.ordinary_outputs.append(settled.thought.text)
                    if settled.source_id == key:
                        self.thought = settled.thought
                        return settled.thought
            pytest.fail('main session did not settle')

    host = Host()
    monkeypatch.setattr(main_runtime, 'current', lambda: host)
    yield host
    host.session.close()


def add(rids, *, uid='101', content='喜欢跑步'):
    return ADD, dict(uid=uid, content=content, section=pe.PROFILE_SECTIONS[0], message_ids=list(map(str, rids)))


def study_model(model, *names):
    """Simulate one explicit, read-only schema request before the study steps."""
    def respond(messages, **kw):
        visible = schemas_by_name(kw['tools'])
        if PAGE not in visible:
            assert 'load_tools' in visible and {PAGE, *names} <= directory(messages).keys()
            return reply(calls=[('load_tools', dict(names=[PAGE, *names]))])
        assert {PAGE, *names} <= visible.keys()
        return model(messages, **kw)
    return respond


def test_hot_cold_pagination_verified_write_and_private_wire(runtime):
    with mp.existing_writer(db.db_path()) as conn:
        mp.install_schema(conn)
        cold.install_schema(conn)
        cold.activate(conn)
        ip.install_schema(conn)
        ip.activate_safe_readers(conn)
        pe.install_schema(conn)
        stale = message(conn, 900, NOW - daily.DAY_MS - 1, text='OLDER FIXTURE')
        other = message(conn, 901, NOW - 1, uid='102')
        source = message(conn, 902, NOW - 2, text='A' * 400 + 'LONG TAIL MARKER')
        mixed = message(conn, 903, NOW - 3, where='private:101')
        extra = [message(conn, n, NOW - 4) for n in range(904, 908)]
        conn.execute('INSERT INTO message_cold SELECT * FROM messages WHERE id=?', (source,))
        conn.execute('DELETE FROM messages WHERE id=?', (source,))
        assert mp.verified_receipt(conn, source, 'group:5')
    i = 0

    def model(messages, **kw):
        nonlocal i
        i += 1
        if i == 1:
            assert execution.current().actor == daily.ACTOR
            return reply(calls=[(PAGE, {}), add([source])])  # Same tool group: page not yet shown.
        if i == 2:
            first = material(messages)['消息']
            assert [r['id'] for r in first] == [other, source, mixed, *reversed(extra[1:])]
            assert first[1]['next_offset'] == 400
            return reply(calls=[(PAGE, dict(before_ts_ms=first[-1]['ts_ms'], before_id=first[-1]['id']))])
        if i == 3:
            assert [r['id'] for r in material(messages)['消息']] == [extra[0]]
            return reply(calls=[(PAGE, dict(message_id=str(source), offset=400))])
        if i == 4:
            assert material(messages)['消息'][0]['text'] == 'LONG TAIL MARKER'
            return reply(calls=[add([stale]), add([other]), add([source, mixed]), add([source]), add([source])])
        return reply(calls=[('no_reply', {})])

    ordinary_requests = []
    def ordinary_model(messages, **kwargs):
        assert i == 0 and execution.current().actor == '102'
        return reply('ordinary answer')
    runtime.session.submit('OVERLAPPING ORDINARY SOURCE',
                           context=execution.service_context('102', 'private:102'),
                           event_id='ordinary', dependencies=runtime.dependencies(ordinary_model),
                           on_request_submitted=ordinary_requests.append)
    runtime.model = study_model(model, ADD)
    result = daily.run()
    assert {key: result[key] for key in ('ok', '新增', '为什么', 'until_ms')} == {
        'ok': True, '新增': 1, '为什么': '本次整理已结束。', 'until_ms': NOW}, (runtime.thought.error, runtime.results)
    # 普通输入先完成；一次展开和五次整理提交的回调仍不能看见临时页。
    assert runtime.ordinary_outputs == ['ordinary answer']
    assert len(ordinary_requests) == 1 and runtime.submissions[:1] == ordinary_requests
    assert len(runtime.submissions[1:]) == i + 1 == 6
    assert runtime.session.advance().idle
    assert 'OVERLAPPING ORDINARY SOURCE' in str(ordinary_requests[-1])
    assert all('临时资料' not in str(request) and 'LONG TAIL MARKER' not in str(request)
               for request in ordinary_requests + runtime.submissions)
    assert [result['ok'] for key, result in runtime.results if key == ADD] == [False, False, False, False, True, True]
    assert db.scalar('SELECT count(*) FROM impressions') == 1
    assert db.scalar('SELECT count(*) FROM impression_sources') == 1
    with db.ro() as conn:
        history = pe.history(conn, '101')
        assert json.loads(history[0]['evidence'])[0]['quote'] == 'LONG TAIL MARKER'
    assert 'LONG TAIL MARKER' not in str(work_context.load_shared())
    assert daily.current_page(execution.service_context(daily.ACTOR, daily.WHERE)) == ''


def test_manual_filters_old_and_ordinary_source_never_gets_page(runtime):
    with mp.existing_writer(db.db_path()) as conn:
        old = message(conn, 920, 1, text='MANUAL ONLY RAW')
        message(conn, 921, NOW, uid='102', text='OTHER PERSON RAW')
    normal = execution.service_context('102', 'private:102')
    phase = 0
    ordinary_calls = []

    def ordinary_model(messages, **kwargs):
        ordinary_calls.append(phase)
        assert 'MANUAL ONLY RAW' not in str(messages)
        assert 'OTHER PERSON RAW' not in str(messages)
        assert not call_spec(TOOLS[PAGE], {}, context=normal, audit=lambda *a, **k: None)['ok']
        assert not call_spec(TOOLS[ADD], add([old])[1], context=normal, audit=lambda *a, **k: None)['ok']
        return reply('ordinary')

    def model(messages, **kwargs):
        nonlocal phase
        phase += 1
        if phase == 1:
            return reply(calls=[(PAGE, {'uid': '102'}), (PAGE, {})])
        if phase == 2:
            rows = material(messages)['消息']
            assert [(r['uid'], r['id']) for r in rows] == [('101', old)]
            return reply(calls=[add([old])])  # No optional schemas, legacy still writes.
        if phase == 3:
            runtime.session.submit('ordinary input', context=normal, bindings=Context(),
                                   dependencies=runtime.dependencies(ordinary_model))
            return reply('draft superseded by ordinary input')
        assert 'MANUAL ONLY RAW' not in str(messages)
        return reply('study finished')

    runtime.model = study_model(model, ADD)
    out = daily.run('101')
    assert out['ok'] and out['新增'] == 1
    assert runtime.ordinary_outputs == ['ordinary']
    assert phase == 4 and ordinary_calls == [3] and runtime.thought.text == 'study finished'
    assert [key for key, _ in runtime.results].count(ADD) == 1
    assert db.scalar('SELECT count(*) FROM impressions') == 1
    assert 'MANUAL ONLY RAW' not in str(work_context.load_shared())


def test_zero_success_and_unprocessed_failure(runtime):
    runtime.model = lambda *a, **k: reply('never inspected')
    assert daily.run(since_ms=NOW - 10)['ok'] is False
    runtime.model = study_model(lambda msgs, **kw: (reply('nothing worth noting')
        if any('【本印象整理来源的临时资料' in str(m.get('content')) for m in msgs) else reply(calls=[(PAGE, {})])))
    out = daily.run(since_ms=NOW - 10)
    assert out['ok'] and out['新增'] == 0 and out['until_ms'] == NOW


def test_daily_preserves_two_unseen_at_same_millisecond(runtime, monkeypatch):
    from zhuniao import schedule
    config.set_config(config.get_config().with_overrides(worker_enabled=True, learn_enabled=True,
                                                         impression_study_hour=0))
    monkeypatch.setattr(schedule, 'now_ms', lambda: daily.now_ms())
    with mp.existing_writer(db.db_path()) as conn:
        ids = [message(conn, 1200+i, NOW-1) for i in range(8)]
    pages = []
    def model(messages, **kw):
        if not any('【本印象整理来源的临时资料' in m.get('content', '') for m in messages):
            return reply(calls=[(PAGE, {})])
        pages.append([r['id'] for r in material(messages)['消息']])
        return reply('这页不写。')
    runtime.model = study_model(model)
    first = schedule.do_daily_impressions()
    assert first['status'] == 'partial' and first['remaining'] == 2
    assert not db.meta_get(schedule.KEY_IMPRESSION_SUCCESS_MS)
    assert schedule.do_daily_impressions()['status'] == 'already_attempted'
    saved = db.meta_get(daily.KEY_COVERAGE)
    assert daily.run()['ok'] and db.meta_get(daily.KEY_COVERAGE) == saved
    monkeypatch.setattr(daily, 'now_ms', lambda: NOW + daily.DAY_MS)
    second = schedule.do_daily_impressions()
    assert second['ok'] and second['until_ms'] == NOW
    assert db.meta_get(schedule.KEY_IMPRESSION_SUCCESS_MS) == str(NOW)
    assert not db.meta_get(daily.KEY_COVERAGE)
    assert pages == [ids[:-7:-1], ids[:-7:-1], ids[1::-1]]


def test_daily_filter_fragment_failure_and_explicit_skip(runtime):
    with mp.existing_writer(db.db_path()) as conn:
        message(conn, 1300, NOW-2, uid='102')
        mid = message(conn, 1301, NOW-1, text='X'*400+'Y'*400+'END')
    def first(messages, **kw):
        if not any('【本印象整理来源的临时资料' in m.get('content', '') for m in messages):
            return reply(calls=[(PAGE, {'uid': '101'})])
        return reply('只看第一片')
    runtime.model = study_model(first)
    assert daily.run(since_ms=NOW-10)['remaining'] == 2
    saved = db.meta_get(daily.KEY_COVERAGE)
    def fail(messages, **kw):
        if any('【本印象整理来源的临时资料' in m.get('content', '') for m in messages):
            raise RuntimeError('synthetic failure')
        return reply(calls=[(PAGE, {})])
    runtime.model = study_model(fail)
    assert not daily.run(since_ms=NOW-10)['ok']
    assert db.meta_get(daily.KEY_COVERAGE) == saved
    seq = 0
    def rest(messages, **kw):
        nonlocal seq
        seq += 1
        if seq == 1:
            return reply(calls=[(PAGE, {})])
        if seq == 2:
            rows = material(messages)['消息']
            assert len(rows) == 2 and rows[0]['text'] == 'Y'*400
            return reply(calls=[(PAGE, {'message_id': str(mid), 'skip_tail': True})])
        assert not any('【本印象整理来源的临时资料' in m.get('content', '') for m in messages)
        return reply('跳过最后一片。')
    runtime.model = study_model(rest)
    result = daily.run(since_ms=NOW-10)
    assert result['ok'] and json.loads(db.meta_get(daily.KEY_COVERAGE))['progress'][str(mid)][1] == -2


def test_dedicated_history_floor_applies_to_manual_and_daily(runtime, monkeypatch):
    tz = timezone(timedelta(hours=8))
    midnight = int(datetime(2026, 11, 27, tzinfo=tz).timestamp() * 1000)
    monkeypatch.setattr(daily, 'now_ms', lambda: midnight + 12 * 3_600_000)
    with mp.existing_writer(db.db_path()) as conn:
        old = message(conn, 960, midnight - daily.DAY_MS - 1)
        yesterday = message(conn, 961, midnight - 1)
        boundary = message(conn, 962, midnight)
        today = message(conn, 963, midnight + 1)
    db.meta_set('daily_impressions_first_day', '2026-11-27')

    def expect_rows(expected, *args, **kwargs):
        def model(messages, **kw):
            if not any(str(m.get('content')).startswith('【本印象整理来源的临时资料') for m in messages):
                return reply(calls=[(PAGE, {})])
            assert [r['id'] for r in material(messages)['消息']] == expected
            return reply('nothing worth adding')
        runtime.model = study_model(model)
        out = daily.run(*args, **kwargs)
        assert out['ok'] and out['新增'] == 0, (out, runtime.thought.error)

    expect_rows([today, boundary, yesterday, old], '101')
    expect_rows([today, boundary, yesterday])
    db.meta_set(daily.KEY_IMPRESSION_HISTORY_FLOOR_MS, str(midnight - 1))
    expect_rows([today, boundary], '101')
    expect_rows([today, boundary])
    expect_rows([today, boundary], since_ms=midnight - daily.DAY_MS * 2)
    expect_rows([today], since_ms=midnight)
    db.meta_set(daily.KEY_IMPRESSION_HISTORY_FLOOR_MS, 'invalid')
    before = runtime.counter
    assert not daily.run('101')['ok'] and not daily.run()['ok']
    assert runtime.counter == before  # Invalid explicit configuration cannot disclose old material.


def test_daily_products_real_source_skip_detail_and_md(runtime, monkeypatch):
    from zhuniao import corpus_provenance as cp, expression_learning as el, memories_provenance as lp, people, work_grants

    people.touch('101', 'Fixture')
    with mp.existing_writer(db.db_path()) as conn:
        mp.install_schema(conn)
        ip.install_schema(conn)
        ip.activate_safe_readers(conn)
        cp.install_schema(conn)
        cp.activate_safe_readers(conn)
        lp.install_schema(conn)
        lp.activate_safe_readers(conn)
        el.install_schema(conn)
        pe.install_schema(conn)
        old = message(conn, 970, NOW - 2)
        edge = message(conn, 971, NOW - 1)
        group = message(conn, 972, NOW - 1, text='我们用「蘑菇灯」表示等待核验。')
        other = message(conn, 973, NOW - 1, where='private:101')
    db.meta_set(daily.KEY_DAILY_STUDY_SKIP_THROUGH, json.dumps({'group:5': [NOW - 1, edge]}))

    def product(kind, rows, content, **kwargs):
        return 'daily_study_add_product', dict(kind=kind, content=content, message_ids=list(map(str, rows)), **kwargs)

    edits = [add([group]), product('档案', [group], '爱核验', uid='101', section=pe.PROFILE_SECTIONS[2]),
             product('记住', [other], '对照内网预约计划', uid='101'), product('事件', [group], '群里约定核验术语'),
             product('说法', [group], '蘑菇灯', section='黑话', topic='等结果核验时')]
    text = '# Fixture\n\n复核数据应记录输入、方法和结果。'
    md_args = {'path': '知识库/fixture.md', 'content': text}
    ordinary_calls = iter([reply(calls=[(PAGE, {'where_key_filter': 'group:5'})]),
                           reply(calls=[(PAGE, {'message_id': str(edge)}), product('事件', [old], '不能写旧事件'),
                                        (PAGE, {})])])
    def ordinary_next(messages, **kw):
        result = next(ordinary_calls, None)
        if result is not None:
            if any('临时资料' in str(m.get('content')) for m in messages):
                assert [r['id'] for r in material(messages)['消息']] == [group]
            return result
        if not any(call[0] == 'write_file' for call in runtime.results):
            assert [r['id'] for r in material(messages)['消息']] == [other, group]
            return reply(calls=[product('事件', [other], '不能把私聊写作群事件'),
                                product('记住', [other, group], '不能把两源混用'), *edits, *edits,
                                ('write_file', md_args)])
        return reply('done')

    runtime.model = study_model(ordinary_next, ADD, 'daily_study_add_product', 'write_file')
    out = daily.run()
    assert out['ok'], (out, runtime.thought.error, runtime.results)
    assert out['新增'] == 1 and out['分类新增'] == {'印象': 1, '档案': 1, '记住': 1, '事件': 1, '知识': None, '说法': 1}
    assert out['文件写入成功'] == 1
    from pathlib import Path
    assert (Path(config.get_config().get('workspace_dir')) / md_args['path']).read_text(encoding='utf-8') == text
    with db.ro() as conn:
        assert conn.execute('SELECT where_key FROM memories_sources').fetchone()[0] == 'private:101'
        assert conn.execute('SELECT group_id FROM group_events').fetchone()[0] == 'group:5'
        assert conn.execute('SELECT where_key FROM corpus_sources').fetchone()[0] == 'group:5'
        assert conn.execute('SELECT observed_count,last_attempt,meaning FROM expression_state').fetchone()[:] == (1, 0, '')
        assert len(pe.current_entries(conn, '101')) == 2
    # Use the same real call_spec/permissions with a stale workspace policy.
    from dataclasses import replace
    real_context = execution.service_context
    monkeypatch.setattr(execution, 'service_context', lambda *a, **k: replace(real_context(*a, **k), file_policy=work_grants.Selection()))
    refused = {'path': '知识库/refused.md', 'content': text}
    steps = iter([reply(calls=[(PAGE, {})]), reply(calls=[('write_file', refused)]), reply('done')])
    runtime.model = study_model(lambda *a, **k: next(steps))
    out = daily.run()
    assert out['ok'] and not out['文件写入成功'] and out['分类新增']['知识'] is None
    assert not (Path(config.get_config().get('workspace_dir')) / refused['path']).exists()

    def manual_model(messages, **kw):
        if any('临时资料' in str(m.get('content')) for m in messages):
            assert [r['id'] for r in material(messages)['消息']] == [other, group]
        return next(steps)
    steps = iter([reply(calls=[(PAGE, {})]), reply(calls=edits[1:]), reply('manual done')])
    runtime.model = study_model(manual_model, 'daily_study_add_product')
    out = daily.run('101')
    assert out['ok'] and '分类新增' not in out
    assert all(not got['ok'] for _, got in runtime.results[-4:])


def test_revoked_correction_cannot_be_relearned(runtime):
    with mp.existing_writer(db.db_path()) as conn:
        mp.install_schema(conn)
        ip.install_schema(conn)
        pe.install_schema(conn)
        rid = message(conn, 930, NOW)
        pe.change(conn, '101', 'impression', '喜欢跑步', actor='fixture-editor', action='revoked')
    calls = iter([reply(calls=[(PAGE, {})]), reply(calls=[add([rid])]), reply('already corrected')])
    runtime.model = study_model(lambda *a, **k: next(calls), ADD)
    assert daily.run()['新增'] == 0
    assert runtime.results[-1][0] == ADD and not runtime.results[-1][1]['ok']
    assert db.scalar('SELECT count(*) FROM impressions') == 0
