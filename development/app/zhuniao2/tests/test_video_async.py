"""Offline production host + synthetic video. No account, ffmpeg or network."""
import asyncio
from copy import deepcopy
from dataclasses import replace
import threading
from types import SimpleNamespace

import pytest

from test_chat_windows import host, wait_for, say, NOTICE
from test_main_session import Cfg, reply
from test_video_continuity import (session, _tool, _actor, _images, _receipts, _plain,
                                   _event, VIDEO, COARSE, WHERE, ACTOR)
from zhuniao import video_watch, execution
from zhuniao.main_runtime import MainRuntime
from zhuniao.outbound_gate import OutboundGate, bind_operation
from zhuniao.tools import TOOLS, call_spec


def actor(*more):
    ctx = _actor()
    return replace(ctx, grants={**ctx.grants, **{n: TOOLS[n] for n in ('no_reply', *more)}})


def submit(runtime, gate, ctx, model, **kw):
    deps = SimpleNamespace(config=Cfg(llm_temperature=.2, llm_max_tokens=100), chat=model,
        dispatch=call_spec, compose=lambda text, **kw: [{'role': 'system', 'content': 'fixed'}])
    with bind_operation(gate.new_operation()):
        return asyncio.create_task(runtime.submit_wait('继续', context=ctx, dependencies=deps,
            messages=[{'role': 'user', 'content': '继续'}], memory_block='', **kw))


@pytest.fixture
def blocked(session, monkeypatch):
    original = video_watch.open_video
    job = SimpleNamespace(release=threading.Event(), starts=[], fail=False)
    def slow(*args):
        job.starts.append((execution.current().actor, threading.get_ident()))
        if not job.release.wait(10):
            raise AssertionError('worker stuck')
        if job.fail:
            raise video_watch.VideoError('invalid_video_url')
        return original(*args)
    monkeypatch.setattr(video_watch, 'open_video', slow)
    try:
        yield job
    finally:
        job.release.set()


@pytest.mark.parametrize('fail', [False, True])
def test_worker_never_blocks_model_or_same_window_and_wakes_once(blocked, fail):
    blocked.fail = fail
    requests, outputs, second = [], [], []
    async def output(thought):
        outputs.append(thought.text)
    def model(messages, **kw):
        requests.append(deepcopy(messages))
        return {1: _tool('open_video', url='BV1111111111'), 2: _tool('current_time'),
                3: _tool('open_video', url='BV1111111111'), 4: _tool('no_reply'),
                5: reply('处理结束')}[len(requests)]
    async def go():
        runtime, gate, ctx = MainRuntime(), OutboundGate('service'), actor()
        runtime.start(gate)
        try:
            first = submit(runtime, gate, ctx, model, on_output=output)
            await asyncio.wait_for(wait_for(lambda: len(requests) >= 4 and blocked.starts), 3)
            await wait_for(lambda: runtime.status().get('video_waiting'))
            assert ctx.budget.suspended_seconds == 0 and not first.done()
            assert 'job_id=' in str(requests[1]) and '自动通知' in str(requests[1])
            assert 'current_time' in str(requests[2])
            assert not any(_images(r) for r in requests)
            other = await submit(runtime, gate, actor(), lambda messages, **kw:
                                 second.append(messages) or reply('先回答新消息'))
            assert other.text == '先回答新消息' and not first.done() and not outputs
            assert len(requests) == 4 and len(blocked.starts) == 1
            blocked.release.set()
            thought = await asyncio.wait_for(first, 4)
            assert not thought.error and not thought.stopped
            assert len(requests) == 5 and outputs == ['处理结束']
            assert len(blocked.starts) == 1 and blocked.starts[0][0] == ACTOR
            assert '完成后自动通知' not in thought.memory_reply()
            assert [c['video_state'] for c in thought.calls if c['name'] == 'open_video'] == [
                'failed' if fail else 'submitted'] * 2
            if fail:
                assert not _images(requests[-1]) and '视频任务失败' in str(requests[-1])
                assert not _receipts()
            else:
                assert '视频材料就绪' in str(requests[-1]) and VIDEO in str(requests[-1])
                assert _images(requests[-1]) and COARSE in str(requests[-1])
                assert len(_receipts()) == 1
        finally:
            blocked.release.set()
            assert (await runtime.stop(4))['clean']
            gate.close()
    asyncio.run(go())


def test_shutdown_waits_for_actual_worker_and_discards_late_result(blocked):
    async def go():
        runtime, gate, seen = MainRuntime(), OutboundGate('service'), []
        runtime.start(gate)
        def model(messages, **kw):
            seen.append(messages)
            return _tool('open_video', url='BV1111111111') if len(seen) == 1 else reply('未交付草稿')
        task = submit(runtime, gate, actor(), model)
        try:
            await asyncio.wait_for(wait_for(lambda: blocked.starts and len(seen) == 2), 3)
            assert not (await runtime.stop(.05))['clean']
        finally:
            blocked.release.set()
            assert (await runtime.stop(4))['clean']
            gate.close()
        result = await task
        assert result.stopped and not result.text and len(seen) == 2
        assert not _receipts()
    asyncio.run(go())


def test_real_window_can_chat_while_video_is_parked(host, monkeypatch):
    t = host.turn
    t.context = replace(t.context, grants={**t.context.grants, 'open_video': TOOLS['open_video']})
    where = 'private:203'
    release = threading.Event()
    def slow(*args):
        release.wait(10)
        raise video_watch.VideoError('invalid_video_url')
    monkeypatch.setattr(video_watch, 'open_video', slow)
    def model(ctx, messages, **kw):
        if ctx.where_key == NOTICE:
            return _tool('chat_inbox', action='read', where=where)
        if '视频任务失败' in str(messages):
            return say(where, '视频失败回来了')
        if '后来消息' in str(messages):
            return say(where, '先聊')
        if 'job_id=' in str(messages):
            return _tool('no_reply')
        return _tool('open_video', url='BV1111111111')
    host.model = model
    async def go():
        gate = OutboundGate('service')
        t.start(gate)
        try:
            host.send(1, '看看视频', where, uid='203')
            await wait_for(lambda: t.main_runtime.status().get('video_waiting'))
            host.send(2, '后来消息', where, uid='203')
            await wait_for(lambda: host.sent)
            assert host.sent == [(where, '先聊', '203')]
            release.set()
            await wait_for(lambda: len(host.sent) == 2 and not t.main_runtime.status()['pending'])
            assert host.sent[-1] == (where, '视频失败回来了', '203')
        finally:
            release.set()
            await t.stop()
            gate.close()
    asyncio.run(go())


def test_video_controls_park_restore_and_query_without_resampling(session, monkeypatch):
    monkeypatch.setattr(video_watch, 'resolve_observation', lambda payload, **kw: payload['frames'])
    ctx = replace(actor('video_context', 'video_status'), where_key='private:203')
    _, full, hidden, status, restored = _event(session, ctx,
        _tool('open_video', url='BV1111111111'), _tool('video_context', action='park'),
        _tool('video_status'), _tool('video_context', action='restore', video_id=VIDEO), reply('好'))
    assert _images(full) and _images(full) == _images(restored)
    assert not _images(hidden) and not _images(status)
    assert VIDEO in str(status) and '附图采样' in _plain(status)
    other = replace(ctx, skill_origin='activity:other')
    _, denied = _event(session, other, _tool('video_status'), reply('好'))
    assert VIDEO not in _plain(denied) and not _images(denied)


def test_cached_transcript_clips_pages_and_stays_out_of_shared_history(session, monkeypatch):
    import time
    from zhuniao import work_context
    ctx = actor('video_transcript')
    _event(session, ctx, _tool('open_video', url='BV1111111111'), reply('已看'))
    line = dict(start=7, end=9, text='缓存台词甲')
    video_watch._save(video_watch._root() / VIDEO, dict(actor=ACTOR, where_key=WHERE, created=time.time(),
        duration_s=120, subtitles=[dict(start=1, end=2, text='早于范围'), line],
        asr_chunks={'0:60': [line, dict(start=22, end=25, text='缓存台词乙')]}))
    monkeypatch.setattr(video_watch, '_asr', lambda *a: pytest.fail('transcript must not run ASR'))
    args = dict(video_id=VIDEO, start=5, end=30)
    _, page = _event(session, ctx, _tool('video_transcript', **args), reply('好'))
    assert not _images(page)
    assert _plain(page).count('缓存台词甲') == 1 and '缓存台词乙' in _plain(page)
    assert '早于范围' not in _plain(page) and '缓存台词' not in str(work_context.load_shared())
    gate = OutboundGate('service')
    try:
        with bind_operation(gate.new_operation()):
            for bad in (replace(ctx, actor='other'), ctx.narrow({'video_transcript'})):
                result = call_spec(TOOLS['video_transcript'], args, context=bad)
                assert not result['ok'] and '缓存台词' not in str(result)
    finally:
        gate.close()


@pytest.mark.parametrize('cancel', [True, False])
def test_cancel_or_revoke_while_video_parked(blocked, cancel):
    async def go():
        runtime, gate = MainRuntime(), OutboundGate('service')
        runtime.start(gate)
        allowed = True
        ctx = replace(actor(), permission_check=lambda name: allowed or name != 'open_video')
        seen = []
        def model(messages, **kw):
            seen.append(messages)
            return [_tool('open_video', url='BV1111111111'), _tool('no_reply'), reply('未取得')][len(seen)-1]
        task = submit(runtime, gate, ctx, model)
        try:
            await wait_for(lambda: blocked.starts and runtime.status()['video_waiting'])
            if cancel:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
                await wait_for(lambda: not runtime.status()['pending'])
            else:
                allowed = False
                blocked.release.set()
                assert (await task).text == '未取得'
                assert '视频任务失败' in str(seen[-1]) and VIDEO not in str(seen[-1])
        finally:
            blocked.release.set()
            assert (await runtime.stop(4))['clean']
            gate.close()
        assert len(seen) == (2 if cancel else 3)
        assert all(not _images(page) for page in seen) and not _receipts()
    asyncio.run(go())


def test_completed_during_model_call_does_not_interrupt_or_notify_other_source(blocked):
    async def go():
        runtime, gate = MainRuntime(), OutboundGate('service')
        runtime.start(gate)
        seen, other = [], []
        def model(messages, **kw):
            seen.append(deepcopy(messages))
            if len(seen) == 1:
                return _tool('open_video', url='BV1111111111')
            if len(seen) == 2:
                blocked.release.set()
                # Force the completion to race the model response, not a parked source.
                runtime._session.process.current_input.video_jobs[0].future.result(4)
                return _tool('current_time')
            if len(seen) == 3:
                return _tool('current_time')
            return reply('好')
        try:
            task = submit(runtime, gate, actor(), model)
            result = await asyncio.wait_for(task, 6)
            assert result.text == '好' and len(seen) == 4
            assert [c['name'] for c in result.calls] == ['open_video', 'current_time', 'current_time']
            assert _images(seen[2]) and '视频材料就绪' in str(seen[2])
            assert '视频材料就绪' not in str(seen[3])
            await submit(runtime, gate, _actor('other', 'other-activity'),
                         lambda messages, **kw: other.append(messages) or reply('ok'))
            assert not _images(other[0]) and COARSE not in str(other) and '视频材料就绪' not in str(other)
        finally:
            blocked.release.set()
            assert (await runtime.stop(4))['clean']
            gate.close()
    asyncio.run(go())


def test_deadline_retires_parked_lease_before_uncooperative_worker_returns(blocked):
    async def go():
        runtime, gate = MainRuntime(), OutboundGate('service')
        runtime.start(gate)
        answers = iter([_tool('open_video', url='BV1111111111'), _tool('no_reply')])
        ctx = replace(actor(), budget=execution.ContinuousBudget(seconds=1.5))
        task = submit(runtime, gate, ctx, lambda *a, **kw: next(answers))
        try:
            await wait_for(lambda: runtime.status()['video_waiting'])
            result = await asyncio.wait_for(task, 3)
            assert result.stopped and ctx.budget.suspended_seconds == 0
            assert not runtime.status()['pending'] and not _receipts()
            assert not (await runtime.stop(.05))['clean']
        finally:
            blocked.release.set()
            assert (await runtime.stop(4))['clean']
            gate.close()
    asyncio.run(go())


def test_queue_bound_and_cancel_skip_pending_jobs(blocked):
    async def go():
        runtime, gate = MainRuntime(), OutboundGate('service')
        runtime.start(gate)
        seen = []
        def model(messages, **kw):
            seen.append(messages)
            if len(seen) == 1:
                result = reply()
                calls = result['choices'][0]['message']['tool_calls']
                for value in '1234':
                    calls.extend(_tool('open_video', url='BV' + value*10)['choices'][0]['message']['tool_calls'])
                return result
            return _tool('no_reply')
        try:
            task = submit(runtime, gate, actor(), model)
            await wait_for(lambda: blocked.starts and runtime.status()['video_waiting'])
            assert len(seen) == 2 and '已满' in _plain(seen[-1])
            assert '视频后台取材中' in _plain(seen[-1])
            assert runtime.status()['video_active']
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            await wait_for(lambda: not runtime.status()['pending'])
        finally:
            blocked.release.set()
            assert (await runtime.stop(4))['clean']
            gate.close()
        assert len(blocked.starts) == 1 and len(seen) == 2
    asyncio.run(go())


def test_segment_completion_with_pause_and_status(blocked, monkeypatch):
    from test_video_continuity import DETAIL
    original = video_watch.watch_video_segment
    def slow(*args):
        blocked.starts.append(True)
        assert blocked.release.wait(10)
        return original(*args)
    monkeypatch.setattr(video_watch, 'watch_video_segment', slow)
    async def go():
        runtime, gate = MainRuntime(), OutboundGate('service')
        runtime.start(gate)
        seen = []
        def model(messages, **kw):
            seen.append(messages)
            if len(seen) == 1:
                return _tool('watch_video_segment', video_id=VIDEO, start=40, end=50, detail=True)
            if len(seen) == 2:
                return _tool('video_status')
            return _tool('no_reply') if len(seen) == 3 else reply('好')
        try:
            task = submit(runtime, gate, actor('video_status'), model)
            await wait_for(lambda: runtime.status()['video_waiting'] and blocked.starts)
            assert 'watch_video_segment：' in _plain(seen[2])
            blocked.release.set()
            assert (await asyncio.wait_for(task, 4)).text == '好'
            assert DETAIL in str(seen[-1]) and len(_images(seen[-1])) == 2
            assert '已暂歇' in _plain(seen[-1]) and '已结束本轮，不再回复' not in _plain(seen[-1])
        finally:
            blocked.release.set()
            assert (await runtime.stop(4))['clean']
            gate.close()
    asyncio.run(go())


def test_qq_timeout_notes_are_per_source_and_exclude_previous_film(session, monkeypatch):
    import httpx
    from test_video_continuity import OTHER
    from zhuniao.llm import LLMError
    monkeypatch.setattr(video_watch, 'resolve_observation', lambda payload, **kw: payload['frames'])
    first, second = _actor('11', 'private:11'), _actor('22', 'private:22')
    _event(session, first, _tool('open_video', url='BV1111111111'), reply('已看甲'))
    for user in first, second:
        timeout = LLMError('timeout', stage='request')
        timeout.__cause__ = httpx.ReadTimeout('offline')
        _event(session, user, _tool('open_video', url='BV2222222222'), timeout)
    for user in first, second:
        page, = _event(session, user, reply('好'))
        assert _plain(page).count('视频请求读取超时') == 1 and OTHER in _plain(page)
        assert not _images(page) and COARSE not in str(page)
        again, = _event(session, user, reply('好'))
        assert '视频请求读取超时' not in _plain(again)


def test_active_recent_chat_takes_priority_over_historical_video(session, monkeypatch):
    from test_chat_windows import item
    from zhuniao import context_budget
    ctx = actor('recent_chat')
    _event(session, ctx, _tool('open_video', url='BV1111111111'), reply('已看'))
    session.windows.receive([item('private:203', n=k, text='FRESH_CHAT_%s' % k) for k in range(1, 10)])
    estimate = context_budget.estimate_request
    def limit(request, *args, **kw):
        metrics = estimate(request, *args, **kw)
        if _images(request) and 'FRESH_CHAT_' in str(request):
            metrics['occupancy'] = 2
        return metrics
    monkeypatch.setattr(context_budget, 'estimate_request', limit)
    _, page = _event(session, ctx, _tool('recent_chat', where='private:203', limit=9), reply('好'))
    assert not _images(page) and _plain(page).count('FRESH_CHAT_') == 9
    assert not session.windows.unread()
    later, = _event(session, ctx, reply('之后'))
    assert _images(later)


def test_other_source_keeps_its_tool_result_when_video_finishes(blocked):
    async def go():
        runtime, gate = MainRuntime(), OutboundGate('service')
        runtime.start(gate)
        first, other = [], []
        def video(messages, **kw):
            first.append(messages)
            if len(first) == 1:
                start = _tool('open_video', url='BV1111111111')
                start['choices'][0]['message']['tool_calls'].extend(
                    _tool('no_reply')['choices'][0]['message']['tool_calls'])
                return start
            return reply('已看')
        def second(messages, **kw):
            other.append(messages)
            if len(other) == 1:
                blocked.release.set()
                runtime._session._snapshot()[0].video_jobs[0].future.result(4)
                return _tool('current_time')
            return reply('新问题答完')
        try:
            waiting = submit(runtime, gate, actor(), video)
            await wait_for(lambda: runtime.status()['video_waiting'] and blocked.starts)
            current = submit(runtime, gate, _actor('other', 'other-activity'), second)
            assert (await asyncio.wait_for(current, 5)).text == '新问题答完'
            assert (await asyncio.wait_for(waiting, 5)).text == '已看'
            assert len(other) == len(first) == 2
            assert _images(first[-1]) and COARSE not in str(other)
        finally:
            blocked.release.set()
            assert (await runtime.stop(4))['clean']
            gate.close()
    asyncio.run(go())
