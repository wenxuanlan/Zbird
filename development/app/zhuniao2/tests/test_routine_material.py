"""周期材料层：临时库、合成消息与同步假宿主，不启动时钟、模型或发送。"""
from contextvars import copy_context
from dataclasses import replace
import json
from types import SimpleNamespace

import pytest

from zhuniao import daily_impressions as daily, db, execution, main_runtime, profile_entries
from zhuniao.brain import Thought
from zhuniao.tools.basic import impression_study_page


NOW = 2 * daily.DAY_MS
BATCH = 'fixture-batch'
TOPICS = ('memory', 'associations')
KEYS = ('fixture_memory', 'fixture_associations')


@pytest.fixture
def host(zb_db, monkeypatch):
    stub = SimpleNamespace(requests=[], respond=lambda ctx: Thought(rounds=1, text='暂不整理。'))

    def submit(text, *, context, **kwargs):
        stub.requests.append((text, context, kwargs))
        with execution.bind(context):
            return stub.respond(context)

    stub.submit_wait_sync = submit
    monkeypatch.setattr(main_runtime, 'current', lambda: stub)
    monkeypatch.setattr(daily, 'now_ms', lambda: NOW)
    return stub


def routine(topics=TOPICS):
    return daily.run(since_ms=NOW-100, batch=BATCH, topics=topics,
                     coverage_keys=tuple(KEYS[TOPICS.index(t)] for t in topics))


def message(mid, text, stamp=NOW):
    db.run("""INSERT INTO messages(id,ts_ms,where_key,who_id,text,dedup)
              VALUES(?,?,'group:5','101',?,?)""", (mid, stamp, text, str(mid)))


def page(ctx, **options):
    receipt = impression_study_page(**options)
    assert receipt['ok'], receipt
    rows = json.loads(daily.current_page(ctx).split('\n', 1)[1])['消息']
    daily.mark_page_submitted(ctx)
    return rows


def test_only_bound_context_and_batch_share_the_request(host):
    def respond(ctx):
        assert daily.bound_batch(ctx, BATCH)
        host.bindings = copy_context()
        for key in ('', 'another'):
            assert not daily.bound_batch(ctx, key)
        for change in (dict(id='other'), dict(actor='other'), dict(where_key='other'), dict(depth=1)):
            assert not daily.bound_batch(replace(ctx, **change), BATCH)
        assert not daily.bound_batch(None, BATCH)
        assert daily.read_page()['ok']  # 取了页但尚未随请求提交。
        return Thought(rounds=2, calls=[dict(name='no_reply', ok=True)])

    host.respond = respond
    result = routine()
    assert result['status'] == 'skipped' and result['ok'] is False, result
    assert result['changes_by_topic'] == {'memory': 0, 'associations': 0}
    (text, ctx, options), = host.requests
    assert (ctx.actor, ctx.where_key, ctx.depth) == (daily.ACTOR, daily.WHERE, 0)
    assert not daily.bound_batch(ctx, BATCH)
    assert not host.bindings.run(daily.bound_batch, ctx, BATCH)
    assert options['automatic_recall'] is False and options['intention_batch'] == BATCH
    assert '记忆' in text and '联想词' in text and '一次' in options['purpose']
    assert not any(db.meta_get(k) for k in (*KEYS, daily.KEY_COVERAGE))


def test_manual_and_legacy_entry_keep_their_receipts_and_no_batch(host):
    def respond(ctx):
        assert not daily.bound_batch(ctx, '') and not daily.bound_batch(ctx, BATCH)
        assert not impression_study_page(window='recent')['ok']
        assert page(ctx) == []
        return Thought(rounds=2, text='没有新材料。')

    host.respond = respond
    for uid in ('', '101'):
        out = daily.run(uid)
        assert out['ok'] and 'changes_by_topic' not in out
        assert ('分类新增' in out) == (not uid)
    assert not db.meta_get(daily.KEY_COVERAGE)
    assert daily.run(since_ms=NOW-100)['ok']
    assert json.loads(db.meta_get(daily.KEY_COVERAGE))['until'] == NOW
    assert all('intention_batch' not in opts for _, _, opts in host.requests)


def test_two_topics_resume_one_frozen_page_and_commit_both_progress_keys(host, monkeypatch):
    db.meta_set(daily.KEY_IMPRESSION_HISTORY_FLOOR_MS, str(NOW-10))
    db.meta_set(daily.KEY_DAILY_STUDY_SKIP_THROUGH, json.dumps({'group:5': [NOW-9, 2]}))
    message(1, '历史起点之前', NOW-10)
    message(2, '已排除', NOW-9)
    message(3, '甲' * 400 + '乙' * 400 + '尾段')
    db.meta_set(daily.KEY_COVERAGE, '旧入口')

    def first(ctx):
        rows = page(ctx)
        assert [(r['id'], r['offset']) for r in rows] == [(3, 0)]
        assert not daily.read_page(message_id='1', offset=400)['ok']
        assert db.meta_get(KEYS[0]) == db.meta_get(KEYS[1]) != ''
        assert page(ctx, message_id='3', offset=800)[0]['text'] == '尾段'
        return Thought(rounds=3, text='先看到这里。')

    host.respond = first
    out = routine()
    assert not out['ok'] and out['status'] == 'partial' and out['remaining'] == 1, out
    saved = json.loads(db.meta_get(KEYS[0]))
    assert saved == json.loads(db.meta_get(KEYS[1]))
    assert saved['remaining'] == 1 and saved['progress']['3'][1] == 400
    assert saved['since'] == NOW-10 and saved['until'] == NOW
    assert db.meta_get(daily.KEY_COVERAGE) == '旧入口'

    monkeypatch.setattr(daily, 'now_ms', lambda: NOW+100)
    message(4, '下个窗口', NOW+1)

    def resume(ctx):
        rows = page(ctx)
        assert [(r['id'], r['text']) for r in rows] == [(3, '乙' * 400)]
        assert daily.read_page(message_id='3', skip_tail=True)['ok']
        return Thought(rounds=2, text='余文暂略。')

    host.respond = resume
    out = routine()
    assert out['ok'] and out['until_ms'] == NOW, out
    assert db.meta_get(KEYS[0]) == db.meta_get(KEYS[1])
    assert json.loads(db.meta_get(KEYS[0]))['progress']['3'][1] == -2
    assert out['changes_by_topic'] == {'memory': 0, 'associations': 0}


@pytest.fixture
def frozen(host, monkeypatch):
    message(1, '旧' * 400 + '旧尾')

    def start(ctx):
        assert page(ctx)[0]['next_offset'] == 400
        return Thought(rounds=2, text='下次继续。')

    host.respond = start
    assert routine()['status'] == 'partial'
    saved = json.loads(db.meta_get(KEYS[0]))
    assert 'recent_until' not in saved and saved['until'] == NOW
    monkeypatch.setattr(daily, 'now_ms', lambda: NOW+100)
    return host


def test_recent_and_resume_share_fragments_but_not_the_frozen_cutoff(frozen, monkeypatch):
    message(2, '筛选以外也要核对', NOW+1)
    message(3, '新' * 400 + '中' * 400 + '新尾', NOW+50)
    db.run("UPDATE messages SET where_key='group:6' WHERE id=3")

    def alternate(ctx):
        for bad in ('', 'latest', None, True):
            assert not impression_study_page(window=bad)['ok']
        rows = page(ctx, window='recent', where_key_filter='group:6')
        assert [(r['id'], r['offset']) for r in rows] == [(3, 0)]
        assert page(ctx, message_id='3', offset=800)[0]['text'] == '新尾'
        assert [r['text'] for r in page(ctx, window='resume')] == ['旧尾']
        section = profile_entries.PROFILE_SECTIONS[0]
        assert not daily.add('101', '不同会话', section, ['1', '3'])['ok']
        assert daily.add('101', '新材料', section, ['3'])['ok']
        return Thought(rounds=4, text='先到这里。')

    frozen.respond = alternate
    out = routine()
    assert out.get('status') == 'partial' and out['remaining'] == 2, out
    assert out['until_ms'] == NOW
    assert db.meta_get(KEYS[0]) == db.meta_get(KEYS[1])
    saved = json.loads(db.meta_get(KEYS[0]))
    assert (saved['until'], saved['recent_until']) == (NOW, NOW+100)
    assert saved['progress']['3'][1] == 400

    monkeypatch.setattr(daily, 'now_ms', lambda: NOW+200)
    message(4, '不自动扩大', NOW+101)

    def resume(ctx):
        assert [(r['id'], r['offset']) for r in page(ctx)] == [(3, 400), (2, 0)]
        assert page(ctx, message_id='3', offset=800)[0]['text'] == '新尾'
        return Thought(rounds=3, text='读完。')

    frozen.respond = resume
    out = routine()
    assert out['ok'] and out['until_ms'] == NOW+100, out
    assert db.meta_get(KEYS[0]) == db.meta_get(KEYS[1])
    assert json.loads(db.meta_get(KEYS[0]))['until'] == NOW+100


def test_recent_first_page_and_restart_do_not_erase_earlier_gaps(frozen, monkeypatch):
    for mid in range(2, 9):
        message(mid, '同一时间的消息', NOW+1)

    def newest(ctx):
        assert [r['id'] for r in page(ctx, window='recent')] == [8, 7, 6, 5, 4, 3]
        assert not impression_study_page(window='recent', before_id=3)['ok']
        assert impression_study_page(window='recent', before_ts_ms=NOW+1, before_id=3)['ok']
        # 下一页仅取出，未随请求提交；重启后 2 仍未读。
        rows = json.loads(daily.current_page(ctx).split('\n', 1)[1])['消息']
        assert [r['id'] for r in rows] == [2]
        return Thought(rounds=2, text='只看最新页。')

    frozen.respond = newest
    out = routine()
    assert out.get('status') == 'partial' and out['remaining'] == 2, out
    assert out['until_ms'] == NOW
    monkeypatch.setattr(daily, 'now_ms', lambda: NOW+200)
    message(9, '又有更新', NOW+150)

    def next_round(ctx):
        assert [r['id'] for r in page(ctx, window='recent')] == [9, 2]
        assert [r['text'] for r in page(ctx)] == ['旧尾']
        return Thought(rounds=3, text='新旧都看了。')

    frozen.respond = next_round
    out = routine()
    assert out['ok'] and out['until_ms'] == NOW+200, out


def test_resume_rechecks_changed_newer_material_before_declaring_completion(frozen):
    message(2, '变更后的消息', NOW+1)
    saved = json.loads(db.meta_get(KEYS[0]))
    saved['recent_until'] = NOW+50
    saved['progress']['2'] = ['stale', -1]
    for key in KEYS:
        db.meta_set(key, json.dumps(saved))

    def old_only(ctx):
        assert [r['text'] for r in page(ctx)] == ['旧尾']
        return Thought(rounds=2, text='原范围读完。')

    frozen.respond = old_only
    out = routine()
    assert out.get('status') == 'partial' and out['remaining'] == 1, out
    assert out['until_ms'] == NOW

    def recheck(ctx):
        assert [r['text'] for r in page(ctx)] == ['变更后的消息']
        db.run("UPDATE messages SET text='' WHERE id=2")
        assert not daily.add('101', '已撤回', profile_entries.PROFILE_SECTIONS[0], ['2'])['ok']
        return Thought(rounds=2, text='已撤回。')

    frozen.respond = recheck
    out = routine()
    assert out['ok'] and out['until_ms'] == NOW+50, out


def test_empty_replaced_or_unsubmitted_recent_page_does_not_expand_coverage(frozen):
    message(2, '新材料', NOW+1)
    saved = db.meta_get(KEYS[0])

    def no_body(ctx):
        assert page(ctx, window='recent', uid='999') == []
        assert impression_study_page(window='recent')['ok']
        assert '新材料' in daily.current_page(ctx)
        return Thought(rounds=2, text='先不看。')

    frozen.respond = no_body
    out = routine()
    assert out.get('status') == 'skipped', out
    assert db.meta_get(KEYS[0]) == db.meta_get(KEYS[1]) == saved

    def only_old(ctx):
        assert impression_study_page(window='recent')['ok']
        assert [r['id'] for r in page(ctx)] == [1]
        assert not impression_study_page(message_id='2')['ok']
        assert impression_study_page(window='recent')['ok']
        return Thought(rounds=2, text='看完原范围。')

    frozen.respond = only_old
    out = routine()
    assert out['ok'] and out['until_ms'] == NOW, out
    assert 'recent_until' not in json.loads(db.meta_get(KEYS[0]))


def test_failure_after_recent_submission_keeps_both_checkpoints_and_old_watermark(frozen):
    message(2, '新页', NOW+1)

    def interrupted(ctx):
        assert [r['id'] for r in page(ctx, window='recent')] == [2]
        return Thought(error='中断')

    frozen.respond = interrupted
    out = routine()
    assert not out['ok'] and out['until_ms'] == NOW, out
    assert db.meta_get(KEYS[0]) == db.meta_get(KEYS[1])
    saved = json.loads(db.meta_get(KEYS[0]))
    assert saved['recent_until'] == NOW+100 and saved['progress']['2'][1] == -1

    db.run("""CREATE TRIGGER reject_promotion BEFORE UPDATE ON meta
              WHEN NEW.key='fixture_associations'
              AND json_extract(NEW.value,'$.until') > json_extract(OLD.value,'$.until')
              BEGIN SELECT RAISE(ABORT,'fixture'); END""")

    def finish(ctx):
        assert [r['id'] for r in page(ctx)] == [1]
        return Thought(rounds=2, text='看完。')

    frozen.respond = finish
    out = routine()
    assert not out['ok'] and out['until_ms'] == NOW, out
    assert db.meta_get(KEYS[0]) == db.meta_get(KEYS[1])
    saved = json.loads(db.meta_get(KEYS[0]))
    assert (saved['until'], saved['recent_until']) == (NOW, NOW+100)
    assert saved['progress']['1'][1] == -1


def test_failed_second_key_rolls_back_first_page(host):
    db.run("""CREATE TRIGGER reject_coverage BEFORE INSERT ON meta WHEN NEW.key='fixture_associations'
              BEGIN SELECT RAISE(ABORT,'fixture'); END""")

    def respond(ctx):
        page(ctx)
        return Thought(rounds=2, text='读过了。')

    host.respond = respond
    out = routine()
    assert not out['ok'] and out.get('status') != 'skipped'
    assert not any(db.meta_get(k) for k in KEYS)


def test_failed_partial_write_keeps_both_previously_submitted_checkpoints(host):
    message(1, '甲' * 401)
    db.run("""CREATE TRIGGER reject_partial BEFORE UPDATE ON meta
              WHEN NEW.key='fixture_associations' AND json_extract(NEW.value,'$.remaining') IS NOT NULL
              BEGIN SELECT RAISE(ABORT,'fixture'); END""")

    def respond(ctx):
        page(ctx)
        return Thought(rounds=2, text='看到这里。')

    host.respond = respond
    out = routine()
    assert not out['ok'] and out.get('status') not in ('partial', 'skipped')
    assert db.meta_get(KEYS[0]) == db.meta_get(KEYS[1])
    saved = json.loads(db.meta_get(KEYS[0]))
    assert saved['progress']['1'][1] == 400 and 'remaining' not in saved


def test_mismatched_topics_or_keys_do_not_reach_the_host(host):
    for topics, keys in (((), ()), (TOPICS, KEYS[:1]), (TOPICS, ('same', 'same')),
                         (('other',), KEYS[:1]), (('memory',), 'x')):
        assert not daily.run(batch=BATCH, topics=topics, coverage_keys=keys)['ok']
    assert not host.requests


def word(action, ok=True):
    return dict(name='association_words', args={'action': action}, ok=ok)


@pytest.mark.parametrize('calls,changes', [
    ([word('list'), word('get')], 0),
    ([word('list'), word('save'), word('save', False), word('delete'), word('delete', False)], 2),
])
def test_word_library_alone_does_not_advance_message_coverage(host, monkeypatch, calls, changes):
    from zhuniao import study
    message(1, '未读消息')
    saved = json.dumps(dict(since=NOW-100, until=NOW, progress={'1': ['old', 400]}, remaining=1))
    db.meta_set(KEYS[1], saved)
    monkeypatch.setattr(study, 'source_rows', lambda *a: pytest.fail('仅整理词库时不读取消息'))
    host.respond = lambda ctx: Thought(rounds=2, text='只看词库。', calls=calls)
    out = routine(('associations',))
    assert out['status'] == 'skipped' and out['ok'] is False
    assert out['changes_by_topic'] == {'associations': changes}
    assert db.meta_get(KEYS[1]) == saved and not db.meta_get(KEYS[0]) and not db.meta_get(daily.KEY_COVERAGE)
    text, _, opts = host.requests[0]
    assert '联想词' in text and 'association_words' in opts['purpose'] and 'revise_person' not in opts['purpose']


def test_changes_count_real_inserts_not_duplicate_successes_or_reads(host):
    message(1, '合成材料')

    def respond(ctx):
        assert page(ctx)[0]['id'] == 1
        section = profile_entries.PROFILE_SECTIONS[0]
        for _ in range(2):
            assert daily.add('101', '合成印象', section, ['1'])['ok']
        db.run("UPDATE messages SET text='已变更' WHERE id=1")
        assert not daily.add('101', '过期资料', section, ['1'])['ok']
        return Thought(rounds=3, text='到这里。', calls=[
            dict(name='impression_study_add', ok=True), dict(name='impression_study_add', ok=True),
            dict(name='inspect_memory', ok=True), dict(name='edit_memory', ok=True),
            dict(name='edit_memory', ok=False), dict(name='write_file', ok=False),
            dict(name='edit_file', ok=True, args={'redacted': True, 'reason': 'workspace_file_privacy'}),
            word('get'), word('save'), word('delete', False),
        ])

    host.respond = respond
    out = routine()
    assert out['status'] == 'partial' and out['remaining'] == 1, out
    assert out['新增'] == out['分类新增']['印象'] == 1 and out['文件写入成功'] == 1
    assert out['changes_by_topic'] == {'memory': 2, 'associations': 1}


def test_memory_only_never_moves_other_topic_and_errors_are_not_skips(host):
    db.meta_set(KEYS[1], '独立进度')
    for outcome in (Thought(error='失败'), Thought(stopped=True), Thought(rounds=1, reasoned_only=True)):
        host.respond = lambda ctx: outcome
        out = routine(('memory',))
        assert not out['ok'] and out.get('status') != 'skipped'
    assert not db.meta_get(KEYS[0])

    def respond(ctx):
        assert page(ctx) == []
        return Thought(rounds=2, text='读完无改动。')

    host.respond = respond
    out = routine(('memory',))
    assert out['ok'] and out['changes_by_topic'] == {'memory': 0}, out
    assert db.meta_get(KEYS[0]) and db.meta_get(KEYS[1]) == '独立进度'
    text, _, opts = host.requests[-1]
    assert '记忆' in text and 'association_words' not in opts['purpose']
