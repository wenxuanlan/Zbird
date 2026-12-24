"""仅用合成的会话、分镜标签和像素占位符检查请求投影。"""
from copy import deepcopy
from dataclasses import replace

import pytest

from zhuniao import chat_windows, execution, video_context, visual_batches
from zhuniao.outbound_gate import OutboundGate, bind_operation
from zhuniao.tools import TOOLS


@pytest.fixture
def owner(zb_db):
    grants = {name: TOOLS[name] for name in ('open_video', 'watch_video_segment', 'read_file')}
    gate = OutboundGate('service')
    token = gate.new_operation()
    try:
        with bind_operation(token):
            yield execution.ExecutionContext('41', 'private:41', grants)
    finally:
        gate.revoke(token)
        gate.close()


def material(call, video='A', start=0, end=90, detail=False):
    return dict(tool='watch_video_segment' if detail or start else 'open_video',
                call_id=call, model_tool_call_id=call, video_id=video, run_id='original',
                start_s=start, end_s=end, detail=detail, local=False)


def group(owner, **source):
    draft = dict(kind='assistant_draft', uid=owner.actor, where_key=owner.where_key,
                 window_event='original')
    draft.update(source)
    return [
        dict(role='assistant', source=draft, content='不应复活的旧原稿',
             tool_calls=[dict(id='reused', function=dict(name='open_video', arguments='{}'))]),
        dict(role='tool', name='open_video', tool_call_id='reused', content='不应复活的旧工具正文'),
    ]


def test_private_timeout_uses_unprojected_live_group_not_previous_film(owner):
    history, conversation = {}, []
    record(history, conversation, batch(owner, 'old'))
    conversation.extend(group(owner))
    wire = list(chat_windows.project(conversation, owner.where_key, 'followup', '继续'))
    assert [m['tool_call_id'] for m in wire if m['role'] == 'tool'] == ['reused']
    assert '不应复活' not in str(wire)
    item = material('reused', 'B')
    notice = video_context.TimeoutNotice(owner, [item])
    pending = notice.visible(owner, wire, conversation)
    assert pending == [item]
    assert not replay(history, conversation, owner, pending=pending)
    assert 'video_id=B' in notice.message(pending)['content']
    assert '不应复活' not in str(wire + [notice.message(pending)])
    item.pop('run_id')  # 旧版合成材料仍可由唯一的完整调用组核对。
    assert notice.visible(owner, wire, conversation) == [item]


@pytest.mark.parametrize('source', [
    dict(window_event='other'), dict(uid='other'), dict(where_key='group:41'),
    dict(kind='other'), dict(window_event=None),
])
def test_reused_call_id_cannot_replace_archived_group(owner, source):
    notice = video_context.TimeoutNotice(owner, [material('reused')])
    other = group(owner, **source)
    assert notice.visible(owner, other, other) == []


def test_timeout_requires_intact_group_origin_and_local_permission(owner):
    item = dict(material('reused'), local=True)
    notice = video_context.TimeoutNotice(owner, [item])
    raw = group(owner)
    assert not notice.visible(owner, raw, [])
    assert not notice.visible(owner, raw, raw[1:])
    assert not notice.visible(owner, raw, raw[:1])
    assert not notice.visible(replace(owner, skill_origin='activity:other'), raw, raw)
    assert not notice.visible(owner.narrow({'open_video'}), raw, raw)
    raw[0]['tool_calls'][0]['function']['name'] = 'watch_video_segment'
    assert not notice.visible(owner, raw, raw)


def text(value):
    return {'type': 'text', 'text': value}


def batch(owner, call, stamps=(0, 10, 20), *, captions=('字幕/转写 [1–3 秒] 台词',), **kwargs):
    info = material(call, **kwargs)
    payload = [text('视频 ' + info['video_id']), *map(text, captions)]
    for i, stamp in enumerate(stamps, 1):
        prefix = '细看：' if info['detail'] else '稀疏分镜（从左到右、从上到下）：'
        payload.extend([text(f'{prefix}#{i} 视频帧 {stamp} 秒'),
                        dict(type='image_url', image_url={'url': f'pixels-{stamp}'})])
    return visual_batches.Batch(info, payload, owner, owner.grants[info['tool']])


def images(messages):
    return [p['image_url']['url'] for m in messages if isinstance(m['content'], list)
            for p in m['content'] if p['type'] == 'image_url']


def plan(*batches, limit=100):
    return visual_batches.plan(batches, lambda messages: len(images(messages)) <= limit)


def record(history, conversation, b, limit=100):
    [(selected, parts)], _ = plan(b, limit=limit)
    source = dict(kind='video_submission_receipt', video_ref=selected.call_id,
                  where_key=b.context.where_key, run_id=b.material['run_id'])
    conversation.append(dict(role='user', source=source, content='历史回执'))
    video_context.remember(history, source, b.context, b.material, parts)
    return parts


def replay(history, conversation, ctx, current=(), *, pending=(), fits=lambda messages: True):
    visible = [m['source'] for m in conversation if m.get('source', {}).get('kind') == 'video_submission_receipt']
    return video_context.messages(history, ctx, current, visible, conversation, fits, pending=pending)


@pytest.mark.parametrize('old,new', [(1, 3), (3, 1)])
def test_reopened_range_replays_only_missing_pages_then_recovers_full_history(owner, old, new):
    history, conversation = {}, []
    record(history, conversation, batch(owner, 'first'), old)
    second = batch(owner, 'second')
    [(_, parts)], wire = plan(second, limit=new)
    extra = replay(history, conversation, owner, [(second.material, parts)])
    assert sorted(images(extra + wire)) == ['pixels-0', 'pixels-10', 'pixels-20']
    assert str(extra + wire).count('台词') == 1
    record(history, conversation, second, new)
    limited = replay(history, conversation, owner, fits=lambda msgs: not images(msgs))
    assert not images(limited) and str(limited).count('台词') == 1
    restored = replay(history, conversation, owner)
    assert images(restored) == ['pixels-0', 'pixels-10', 'pixels-20']
    assert str(restored).count('台词') == 1 and '预算未附' not in str(restored)
    # 去重不能将一个回执的页借给另一个回执。
    conversation.pop(0 if old > new else 1)
    assert images(replay(history, conversation, owner)) == ['pixels-0']


def test_duplicate_opens_share_one_attachment_not_two_budgets_or_false_counts(owner):
    queue = []
    for call in ('one', 'two'):
        visual_batches.enqueue(queue, 'compare', batch(owner, call))
    selected, wire = plan(*queue, limit=3)
    assert [b.call_id for b, _ in selected] == ['one', 'two']
    assert images(wire) == ['pixels-0', 'pixels-10', 'pixels-20']
    assert str(wire).count('台词') == 1 and '待提交' not in str(wire)
    assert [visual_batches.video_counts(parts) for _, parts in selected] == [
        dict(image_parts=3, subtitle_parts=1), dict(image_parts=0, subtitle_parts=0)]
    for b, parts in selected:
        assert f'model_tool_call_id={b.call_id}' in parts[0]['text']
        assert any(m['content'] is parts for m in wire)


def test_repeat_after_deferred_comparison_does_not_resubmit_first_film(owner):
    queue = []
    for call, video in (('first', 'A'), ('other', 'B'), ('repeat', 'A')):
        visual_batches.enqueue(queue, 'compare', batch(owner, call, video=video))
    first, wire = plan(*queue, limit=3)
    assert len(images(wire)) == 3 and '待提交' in str(wire)
    for b, _ in first:
        b.material['completed'] = True
    second, wire = plan(*(b for b in queue if not b.done))
    assert [b.call_id for b, _ in first + second] == ['first', 'other', 'repeat']
    assert len(images(wire)) == 3 and str(wire).count('台词') == 1
    assert 'first' in str(wire) and 'repeat' in str(wire)


def test_complementary_budget_samples_have_only_real_gaps(owner):
    history, conversation = {}, []
    for count in (3, 4):
        record(history, conversation, batch(owner, str(count), stamps=range(0, 90, 10)), count)
    restored = replay(history, conversation, owner)
    assert sorted(images(restored)) == ['pixels-0', 'pixels-30', 'pixels-40', 'pixels-50', 'pixels-80']
    gaps = [p['text'] for m in restored for p in m['content'] if '预算未附' in p.get('text', '')]
    assert len(gaps) == 4
    assert all(any(f'视频帧 {stamp} 秒' in gap for gap in gaps) for stamp in (10, 20, 60, 70))
    conversation.pop()
    restored = replay(history, conversation, owner)
    assert str(restored).count('预算未附') == 6 and len(images(restored)) == 3


@pytest.mark.parametrize('failed_first', [True, False])
def test_same_page_count_prefers_repaired_storyboard(owner, failed_first):
    history, conversation = {}, []
    full = batch(owner, 'full', stamps=(0,))
    full.payload[-2]['text'] += '；#2 视频帧 5 秒'
    failed = batch(owner, 'partial', stamps=(0,))
    failed.payload[-2:] = [text('#2 视频帧 5 秒未能附上。'), full.payload[-2],
                           dict(type='image_url', image_url={'url': 'missing-cell'})]
    for b in ([failed, full] if failed_first else [full, failed]):
        record(history, conversation, b)
    restored = replay(history, conversation, owner)
    assert images(restored) == ['pixels-0'] and '未能附上' not in str(restored)
    assert 'model_tool_call_id=full' in str(restored)


def test_overlapping_subtitles_and_identical_pixels_keep_distinct_times_and_detail(owner):
    history, conversation = {}, []
    record(history, conversation, batch(owner, 'coarse', stamps=(0,), end=10))
    detail = batch(owner, 'zoom', stamps=(0,), end=10, detail=True)
    segment = batch(owner, 'clip', stamps=(2,), start=2, end=12,
                    captions=('字幕/转写 [2–3 秒] 台词', '字幕/转写 [6–7 秒] 台词'))
    segment.payload[-1] = deepcopy(detail.payload[-1])
    record(history, conversation, detail)
    record(history, conversation, segment)
    again = replay(history, conversation, owner)
    assert images(again) == ['pixels-0'] * 3
    assert '细看：' in str(again) and '视频帧 2 秒' in str(again)
    assert str(again).count('台词') == 2 and '[6–7 秒]' in str(again)


def test_page_dedup_uses_timestamps_not_identical_pixels(owner):
    history, conversation = {}, []
    record(history, conversation, batch(owner, 'one', stamps=(0, 10)))
    changed = batch(owner, 'two', stamps=(0, 20))
    changed.payload[-1]['image_url']['url'] = 'pixels-10'
    record(history, conversation, changed)
    again = replay(history, conversation, owner)
    assert sorted(images(again)) == ['pixels-0', 'pixels-10', 'pixels-10']
    assert '视频帧 10 秒' in str(again) and '视频帧 20 秒' in str(again)
    assert str(again).count('台词') == 1


def test_recovery_cannot_borrow_revoked_pages_or_cross_activity(owner):
    history, conversation = {}, []
    allowed = [True]
    first = replace(owner, permission_check=lambda name: allowed[0])
    record(history, conversation, batch(first, 'full'))
    record(history, conversation, batch(owner, 'limited'), 1)
    allowed[0] = False
    assert images(replay(history, conversation, owner)) == ['pixels-0']
    other = replace(owner, skill_origin='activity:other')
    assert not replay(history, conversation, other)
    record(history, conversation, batch(other, 'unrelated', video='B'))
    assert images(replay(history, conversation, owner)) == ['pixels-0']


@pytest.mark.parametrize('limit,expected', [(2, [0, 80]), (3, [0, 40, 80]), (5, [0, 20, 40, 60, 80])])
def test_budget_keeps_endpoints_and_spreads_coarse_pages(owner, limit, expected):
    b = batch(owner, 'skim', stamps=range(0, 90, 10))
    before = deepcopy(b.payload)
    [(_, parts)], wire = plan(b, limit=limit)
    assert images(wire) == [f'pixels-{stamp}' for stamp in expected]
    assert str(wire).count('因本轮上下文预算未附') == 9 - limit
    assert b.payload == before and '台词' in str(parts)
    assert images(plan(b)[1]) == [f'pixels-{i}' for i in range(0, 90, 10)]


def test_coverage_reports_real_samples_budget_and_failed_cells_only(owner):
    b = batch(owner, 'skim', stamps=(0, 10, 20), captions=('字幕/转写 [1–2 秒] #1 视频帧 999 秒',))
    b.payload[2]['text'] += '；#2 视频帧 4.5 秒；#3 视频帧 7 秒'
    b.payload.insert(2, text('#2 视频帧 4.5 秒未能附上。'))
    [(_, parts)], _ = plan(b, limit=2)
    summary = visual_batches.coverage(parts)
    attached, omitted = summary.split('未附', 1)
    assert all(t in attached for t in ('0', '7', '20')) and '4.5' not in attached
    assert '10' in omitted and '4.5' in omitted
    assert '999' not in summary and 'pixels' not in summary and len(summary) < 160
    long = batch(owner, 'long', stamps=range(0, 2100, 10), end=2100)
    summary = visual_batches.coverage(long.payload)
    assert len(summary) < 200 and '1050' in summary and '2090' in summary
