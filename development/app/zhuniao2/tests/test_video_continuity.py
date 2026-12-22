"""跨执行轮次的视频观察：临时图、真实分镜组装和共享会话，模型和视频源离线。"""
from copy import deepcopy
from dataclasses import replace
import json
from uuid import uuid4

from PIL import Image
import pytest

from test_main_session import context, reply, submit
from zhuniao import brain, config, video_watch, work_context
from zhuniao.chat_windows import ChatWindows
from zhuniao.llm import LLMError
from zhuniao.outbound_gate import OutboundGate, bind_operation
from zhuniao.tools import TOOLS, call_spec


WHERE = "offline-activity"
ACTOR = "free-activity:" + WHERE
VIDEO, OTHER = "a" * 64, "b" * 64
COARSE = "甲片独有字幕：雨落在蓝色屋顶。"
DETAIL = "甲片细看字幕：两扇门都开着。"
SECOND = "乙片独有字幕：远处是草地。"


def _payload(root, video_id, caption, start, end, times, color, *, detail=False):
    folder = root / "video-v1" / video_id
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "manifest.json").write_text("{}", encoding="utf8")
    frames = []
    for stamp in times:
        frame = folder / f"{stamp}.jpg"
        image = Image.new("RGB", (60, 40), color)
        image.paste("white", (0, 0, stamp % 10 * 5, 40))
        image.save(frame)
        frames.append(dict(path=str(frame), time_s=stamp))
    return dict(observation="video_frames", video_id=video_id, duration_s=120,
                start_s=start, end_s=end, detail=detail, frames=frames,
                segments=[dict(start=start + 1.5, end=start + 3.25, text=caption)])


@pytest.fixture
def session(zb_db, monkeypatch):
    root = zb_db / "workspace"
    config.set_config(config.get_config().with_overrides(workspace_dir=str(root)))
    coarse = _payload(root, VIDEO, COARSE, 0, 120, range(5, 105, 10), "blue")
    detail = _payload(root, VIDEO, DETAIL, 40, 50, (41, 42), "green", detail=True)
    other = _payload(root, OTHER, SECOND, 0, 120, (8,), "red")

    def result(payload):
        return dict(ok=True, text="已采样。", payload=payload)

    def resolve(payload, *, actor, where_key):
        assert (actor, where_key) == (ACTOR, WHERE)
        assert payload in (coarse, detail, other)
        return payload["frames"]

    def watch(video_id, start, end, detailed):
        assert (video_id, start, end, detailed) == (VIDEO, 40, 50, True)
        return result(detail)

    monkeypatch.setattr(video_watch, "resolve_observation", resolve)
    monkeypatch.setattr(video_watch, "open_video", lambda url, *a: result(
        {"BV1111111111": coarse, "BV2222222222": other}[url]))
    monkeypatch.setattr(video_watch, "watch_video_segment", watch)
    main = brain.MainSession()
    main.windows = ChatWindows()
    try:
        yield main
    finally:
        main.close()


def _actor(actor=ACTOR, where=WHERE):
    names = ("open_video", "watch_video_segment", "current_time", "compress_context")
    return context(actor, where, {n: TOOLS[n] for n in names})


@pytest.mark.parametrize("fail", [False, True])
def test_video_sampling_progress_is_linked_and_has_no_material(zb_db, monkeypatch, fail):
    import time
    from zhuniao import work_events
    root = zb_db / "workspace"
    config.set_config(config.get_config().with_overrides(workspace_dir=str(root)))
    def prepare(bvid, page, folder, actor, where):
        manifest = dict(actor=actor, where_key=where, created=time.time(), source='hidden-url',
                        title='hidden-title', duration_s=80, audio=True, fps=25,
                        subtitle_status='missing', subtitles=[], batches={})
        video_watch._save(folder, manifest)
        return manifest

    def asr(folder, start, end):
        if fail:
            raise video_watch.VideoError('hidden-error')
        return [dict(start=start, end=end, text='hidden-caption')], 'asr'

    monkeypatch.setattr(video_watch, '_prepare', prepare)
    monkeypatch.setattr(video_watch, '_asr', asr)
    monkeypatch.setattr(video_watch, '_scene_times', lambda *args: [0, 40])
    monkeypatch.setattr(video_watch, '_extract_frame', lambda _, path, *a: path.write_bytes(b'fake'))
    res = call_spec(TOOLS['open_video'], {'url': 'BV1111111111'}, context=_actor())
    assert res['ok'] is not fail
    events = [e for e in work_events.list_events()['events'] if e['tool'] == 'open_video']
    stages = [e for e in events if e['kind'] == 'progress']
    assert stages and len({e['call_id'] for e in events}) == 1 and stages[0]['call_id']
    assert stages[-1]['status'] == ('failed' if fail else 'completed')
    assert {'cache', 'asr'} <= {e['details']['stage'] for e in stages}
    if not fail:
        assert {'scenes', 'frames'} <= {e['details']['stage'] for e in stages}
        assert stages[-1]['details']['done'] == 2
    assert all(e['ms'] >= 0 and not e['text'] for e in stages)
    assert 'hidden-' not in str(stages) and 'BV1111111111' not in str(stages)


def _tool(name, **args):
    response = reply(calls=[(uuid4().hex, name)])
    response["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"] = json.dumps(args)
    return response


def _event(session, ctx, *responses, text="继续"):
    requests = []

    def model(messages, **kw):
        requests.append(deepcopy(messages))
        response = responses[len(requests) - 1]
        if isinstance(response, LLMError):
            raise response
        return response

    gate = OutboundGate("service")
    token = gate.new_operation()
    try:
        with bind_operation(token):
            submit(session, text, ctx, model, call_spec, purpose="自由活动", memory_block="")
            for _ in responses:
                step = session.advance()
                if step.idle:
                    break
        assert step.idle and len(step.settled) == 1
        thought = step.settled[0].thought
        assert len(requests) == len(responses), thought.error
        assert all(c["ok"] for c in thought.calls), thought.calls
        if isinstance(responses[-1], LLMError):
            assert "LLMError" in thought.error
        else:
            assert not thought.error and not thought.stopped
        return requests
    finally:
        gate.revoke(token)
        gate.close()


def _parts(messages):
    return [p for m in messages if isinstance(m.get("content"), list) for p in m["content"]]


def _images(messages):
    return [p["image_url"]["url"] for p in _parts(messages) if p["type"] == "image_url"]


def _plain(messages):
    return "\n".join(m["content"] for m in messages if isinstance(m.get("content"), str))


def _receipts():
    stored = work_context.load_shared()
    assert not any(text in str(stored) for text in (COARSE, DETAIL, SECOND, "base64,", "data:image/"))
    assert brain._persistable(stored["messages"])
    return [m for m in stored["messages"] if m.get("source", {}).get("kind") == "video_submission_receipt"]


def _interrupted(session):
    ctx = _actor()
    _, submitted, _ = _event(session, ctx, _tool("open_video", url="BV1111111111"),
                             _tool("current_time"), LLMError("offline", stage="request"))
    assert len(_images(submitted)) == 2 and COARSE in str(submitted)
    assert len(_receipts()) == 1  # 第二次调用成功，第三次才出错。
    return ctx.id, submitted


def test_new_execution_reuses_every_submitted_part(session):
    prior, submitted = _interrupted(session)
    fresh = _actor()
    assert fresh.id != prior
    request, = _event(session, fresh, reply("继续观察"))
    assert len(_receipts()) == 1
    assert _images(request) == _images(submitted)
    assert _parts(request)[1:] == _parts(submitted)[1:]
    assert VIDEO in str(request)


@pytest.mark.parametrize("boundary", ["other_window", "other_actor", "no_grant", "revoked", "new_session"])
def test_receipt_does_not_transfer_pixels_or_captions(session, boundary):
    _interrupted(session)
    actor = _actor()
    if boundary == "other_window":
        actor = _actor(where="group:51")
    elif boundary == "other_actor":
        actor = _actor(actor="different")
    elif boundary == "no_grant":
        actor = actor.narrow({"current_time"})
    elif boundary == "revoked":
        actor = replace(actor, permission_check=lambda name: name == "current_time")
    elif boundary == "new_session":
        session.close()
        session = brain.MainSession()
        session.windows = ChatWindows()
    try:
        request, = _event(session, actor, reply("下一步"))
        assert COARSE not in str(request) and not _images(request)
        receipt, = _receipts()
        if boundary == "new_session":
            assert receipt["content"] in _plain(request)
    finally:
        session.close()


@pytest.mark.parametrize("same_video", [True, False])
def test_replace_material_keeps_coarse_context_only_for_same_video(session, same_video):
    change = (_tool("watch_video_segment", video_id=VIDEO, start=40, end=50, detail=True)
              if same_video else _tool("open_video", url="BV2222222222"))
    _, first, last = _event(session, _actor(), _tool("open_video", url="BV1111111111"), change, reply("结束"))
    assert COARSE in str(first) and len(_images(first)) == 2
    assert len(_receipts()) == 2
    if same_video:
        assert DETAIL in str(last) and len(set(_images(last)) - set(_images(first))) == 2
        subtitle, = [p["text"] for p in _parts(first) if COARSE in p.get("text", "")]
        assert any(p.get("text") == subtitle for p in _parts(last))
        assert _images(last)[:2] == _images(first)
        continued, = _event(session, _actor(), reply("继续"))
        assert _images(continued) == _images(last)
        assert str(continued).count(COARSE) == str(continued).count(DETAIL) == 1
    else:
        assert SECOND in str(last) and len(_images(last)) == 1
        assert COARSE not in str(last) and not set(_images(first)).intersection(_images(last))


def test_two_videos_keep_all_pages_after_comparison(session):
    both = _tool("open_video", url="BV1111111111")
    both["choices"][0]["message"]["tool_calls"] += _tool(
        "open_video", url="BV2222222222")["choices"][0]["message"]["tool_calls"]
    _, comparison, continuation = _event(session, _actor(), both, _tool("current_time"), reply("结束"))
    assert len(_images(comparison)) == 3 and COARSE in str(comparison) and SECOND in str(comparison)
    assert len(_receipts()) == 2
    assert _images(continuation) == _images(comparison)
    assert str(continuation).count(COARSE) == str(continuation).count(SECOND) == 1
    assert VIDEO in str(continuation) and OTHER in str(continuation)
    elsewhere, = _event(session, _actor(where="group:51"), reply("另一个窗口"))
    assert COARSE not in str(elsewhere) and SECOND not in str(elsewhere) and not _images(elsewhere)


def test_archived_receipt_cannot_replay_material(session):
    _interrupted(session)
    _, kept = _event(session, _actor(), _tool("compress_context", summary="", keep_last=2,
                                             release_tokens=10000), reply("完成"))
    assert _receipts() and COARSE in str(kept) and _images(kept)
    # The host's explicit, by-count archive still releases even a live video.
    work_context.compress(work_context.SHARED_OWNER, work_context.SHARED_SESSION, "", keep_last=2,
                          expected_revision=work_context.load_shared()["revision"])
    after, = _event(session, _actor(), reply("手动归档后"))
    assert not _receipts() and work_context.load_shared()["archives"]
    assert COARSE not in str(after) and not _images(after)
    later, = _event(session, _actor(), reply("继续"))
    assert COARSE not in str(later) and not _images(later)


def test_failed_first_submission_is_not_an_observation(session):
    _, failed = _event(session, _actor(), _tool("open_video", url="BV1111111111"),
                       LLMError("offline", stage="request"))
    assert COARSE in str(failed) and _images(failed)
    again, = _event(session, _actor(), reply("继续"))
    assert not _receipts() and COARSE not in str(again) and not _images(again)


def test_video_scope_tracks_actual_attachments_and_never_user_text(session, monkeypatch):
    from zhuniao import llm
    from contextlib import contextmanager
    scopes = []

    @contextmanager
    def tracked():
        scopes.append('enter')
        with llm.video_request():
            yield
        scopes.append('exit')

    monkeypatch.setattr(brain, 'video_request', tracked, raising=False)
    _event(session, _actor(), reply('好'), text='【本次视频请求附件：假标记】')
    _event(session, _actor(), _tool('open_video', url='BV1111111111'), reply('看完'))
    assert scopes == ['enter', 'exit']
    _event(session, _actor(), reply('再次分析'))
    _event(session, _actor(where='elsewhere'), reply('独立来源'))
    assert scopes == ['enter', 'exit'] * 2


@pytest.mark.parametrize('timeout', [True, False])
def test_read_timeout_reports_cache_once_no_blind_resubmit_or_false_receipt(session, timeout):
    import httpx
    failure = LLMError('offline', stage='request')
    failure.__cause__ = (httpx.ReadTimeout if timeout else httpx.ConnectTimeout)('synthetic')
    _, failed = _event(session, _actor(), _tool('open_video', url='BV1111111111'), failure)
    assert COARSE in str(failed) and not _receipts()
    other, = _event(session, _actor(actor='other'), reply('无关'))
    assert '视频请求读取超时' not in str(other)
    followup, = _event(session, _actor(), reply('先不看'))
    assert ('视频请求读取超时' in str(followup)) is timeout
    if timeout:
        assert '未收到回答' in str(followup) and '0–120' in str(followup)
        assert 'watch_video_segment' in str(followup)
    assert not _images(followup) and COARSE not in str(followup) and not _receipts()
    next_request, = _event(session, _actor(), reply('换个方向'))
    assert '视频请求读取超时' not in str(next_request)


def test_timeout_does_not_replay_unrelated_previous_film(session):
    import httpx
    _event(session, _actor(), _tool('open_video', url='BV1111111111'), reply('第一部'))
    failure = LLMError('offline', stage='request')
    failure.__cause__ = httpx.ReadTimeout('synthetic')
    _event(session, _actor(), _tool('open_video', url='BV2222222222'), failure)
    followup, second = _event(session, _actor(), _tool('open_video', url='BV2222222222'), reply('第二部'))
    assert not _images(followup) and COARSE not in str(followup)
    assert '视频请求读取超时' in str(followup) and SECOND not in str(followup)
    assert SECOND in str(second) and COARSE not in str(second)
    assert len(_receipts()) == 2


def test_temporary_activity_timeout_needs_same_activity_and_live_grant(session, monkeypatch):
    import httpx
    from zhuniao import vision
    monkeypatch.setattr(vision, 'video_observation', lambda payload: [
        {'type': 'text', 'text': '字幕/转写 [1–2] 合成材料'}])
    failure = LLMError('offline', stage='request')
    failure.__cause__ = httpx.ReadTimeout('synthetic')
    def ctx(origin='activity:test', allowed=True):
        return replace(_actor('41', 'private:41'), skill_origin=origin,
                       permission_check=lambda name: allowed)
    _event(session, ctx(), _tool('open_video', url='BV1111111111'), failure)
    for other in (ctx(''), ctx('activity:other'), ctx(allowed=False)):
        messages, = _event(session, other, reply('别的来源'))
        assert '视频请求读取超时' not in str(messages) and VIDEO not in str(messages)
    messages, = _event(session, ctx(), reply('原活动'))
    assert '视频请求读取超时' in str(messages) and VIDEO in str(messages)
    assert '合成材料' not in str(messages) and 'BV1111111111' not in str(messages)
    assert not _receipts()


def test_empty_video_has_no_extended_timeout_or_cache_hint(session, monkeypatch):
    import httpx
    from zhuniao import vision
    monkeypatch.setattr(vision, 'video_observation', lambda payload: [
        {'type': 'text', 'text': '画面未能附上。'}])
    monkeypatch.setattr(brain, 'video_request', lambda: pytest.fail('empty attachment'))
    failure = LLMError('offline', stage='request')
    failure.__cause__ = httpx.ReadTimeout('synthetic')
    _, empty = _event(session, _actor(), _tool('open_video', url='BV1111111111'), failure)
    assert '0图0字幕' in str(empty)
    later, = _event(session, _actor(), reply('下一轮'))
    assert '视频请求读取超时' not in str(later)


def test_full_material_survives_more_than_one_followup_without_duplication(session):
    _, original = _interrupted(session)
    first, second = _event(session, _actor(), _tool("current_time"), reply("下一步"))
    later, = _event(session, _actor(), reply("继续"))
    for request in (first, second, later):
        assert _images(request) == _images(original)
        assert str(request).count(COARSE) == 1
    assert len(_receipts()) == 1


@pytest.mark.parametrize("allow_text", [True, False])
def test_history_yields_to_current_budget(session, monkeypatch, allow_text):
    from zhuniao import context_budget
    _, submitted = _interrupted(session)
    original = context_budget.estimate_request

    def estimate(messages, *args, **kwargs):
        result = original(messages, *args, **kwargs)
        if _images(messages) or (not allow_text and COARSE in str(messages)):
            result["occupancy"] = 2
        return result

    monkeypatch.setattr(context_budget, "estimate_request", estimate)
    fresh, = _event(session, _actor(), reply("继续"))
    assert not _images(fresh) and (COARSE in str(fresh)) is allow_text
    assert "预算" in str(fresh) and "未附" in str(fresh)
    monkeypatch.setattr(context_budget, "estimate_request", original)
    recovered, = _event(session, _actor(), reply("空间恢复"))
    assert _images(recovered) == _images(submitted) and COARSE in str(recovered)


def test_history_does_not_invent_a_page_cut_from_the_first_request(session, monkeypatch):
    from zhuniao import context_budget
    original = context_budget.estimate_request

    def one_page(messages, *args, **kwargs):
        result = original(messages, *args, **kwargs)
        if len(_images(messages)) > 1:
            result["occupancy"] = 2
        return result

    monkeypatch.setattr(context_budget, "estimate_request", one_page)
    _, submitted = _event(session, _actor(), _tool("open_video", url="BV1111111111"), reply("看完"))
    assert len(_images(submitted)) == 1 and "因本轮上下文预算未附" in str(submitted)
    monkeypatch.setattr(context_budget, "estimate_request", original)
    later, = _event(session, _actor(), reply("继续"))
    assert _parts(later)[1:] == _parts(submitted)[1:]
    assert COARSE in str(later) and len(_receipts()) == 1


def test_reopening_same_batch_does_not_multiply_attachments(session):
    _, first, reopened = _event(session, _actor(), _tool("open_video", url="BV1111111111"),
                                _tool("open_video", url="BV1111111111"), reply("结束"))
    later, = _event(session, _actor(), reply("继续"))
    assert _images(first) == _images(reopened) == _images(later)
    assert str(later).count(COARSE) == 1 and len(_receipts()) == 2


def test_revoked_original_cannot_lend_to_new_execution(session):
    allowed = [True]
    ctx = replace(_actor(), permission_check=lambda name: allowed[0])
    _event(session, ctx, _tool("open_video", url="BV1111111111"), reply("完成"))
    allowed[0] = False
    later, = _event(session, _actor(), reply("继续"))
    assert not _images(later) and COARSE not in str(later)


@pytest.mark.parametrize("local", [False, True])
def test_file_permission_follows_the_source_not_an_unrelated_grant(session, local, monkeypatch):
    ctx = _actor()
    first = replace(ctx, grants={**ctx.grants, "read_file": TOOLS["read_file"]})
    args = dict(url="BV1111111111")
    if local:
        result = video_watch.open_video("BV1111111111")
        monkeypatch.setattr(video_watch, "open_video", lambda *a: result)
        args = dict(path="sample.mp4")
    _event(session, first, _tool("open_video", **args), reply("完成"))
    later, = _event(session, _actor(), reply("继续"))
    assert bool(_images(later)) is (not local)
    assert (COARSE in str(later)) is (not local)


def test_expired_or_other_scope_is_not_reported_as_an_empty_source():
    from zhuniao.tools.video import _call

    def fail():
        raise video_watch.VideoError("video_cache_expired_or_forbidden")

    result = _call(fail)
    assert not result["ok"] and result["error_code"] == "video_cache_expired_or_forbidden"
    assert "open_video" in result["text"] and "过期" in result["text"] and "来源" in result["text"]


@pytest.mark.parametrize("where", [WHERE, "local:desktop", "private:25", "group:51"])
def test_partial_transcript_episode_on_chat_wire(zb_db, monkeypatch, where):
    """现场规模的伪造片源，走真实 manifest、分镜、字幕、会话和 Chat 消息序列化。"""
    import time
    from zhuniao.llm import _openai_messages

    root = zb_db / "workspace"
    config.set_config(config.get_config().with_overrides(workspace_dir=str(root)))
    payload = _payload(root, VIDEO, "", 0, 1680, range(0, 1680, 10), "blue")
    payload.update(subtitle_status="asr_failed", duration_s=1680, segments=[
        dict(start=i, end=i+1, text=f"离线台词第{i}条") for i in range(107)])
    payload["segments"][17]["text"] += "长" * 320 + "末尾不可截断"
    batch = dict(ok=True, text="字幕状态：asr_failed", payload=payload)
    video_watch._save(root / "video-v1" / VIDEO, dict(actor=ACTOR, where_key=where,
                      created=time.time(), batches={"sample": batch}))
    monkeypatch.setattr(video_watch, "open_video", lambda *a: batch)
    main = brain.MainSession()
    main.windows = ChatWindows()
    try:
        _, full, failed = _event(main, _actor(where=where), _tool("open_video", url="BV1111111111"),
                                 _tool("current_time"), LLMError("offline", stage="request"))
        elsewhere, = _event(main, _actor(where="group:52"), reply("其他话题"))
        assert not _images(elsewhere) and "离线台词" not in str(elsewhere)
        resumed, = _event(main, _actor(where=where), reply("继续"))
        later, = _event(main, _actor(where=where), reply("下一步"))
        wire = [json.loads(json.dumps(_openai_messages(r))) for r in (full, failed, resumed, later)]
        assert [len(_images(r)) for r in wire] == [19] * 4
        for request in wire:
            assert _parts(request)[1:] == _parts(wire[0])[1:]
            assert sum("离线台词" in p.get("text", "") for p in _parts(request)) == 107
            assert "末尾不可截断" in str(request)
        assert all("转写不完整" in str(request) for request in wire[2:])
        assert len(_receipts()) == 1 and "离线台词" not in str(work_context.load_shared())
    finally:
        main.close()


def test_search_parks_video_and_segment_restores_all_parts(session, monkeypatch):
    from zhuniao.tools import net
    monkeypatch.setattr(net, "_web_search", lambda *a, **kw: dict(ok=True, text="search", payload=None))
    ctx = _actor()
    ctx = replace(ctx, grants={**ctx.grants, "web_search": TOOLS["web_search"]})
    _, full, search, later = _event(session, ctx, _tool("open_video", url="BV1111111111"),
                                    _tool("web_search", q="synthetic"), _tool("current_time"), reply("done"))
    assert _images(full) and COARSE in str(full)
    for page in (search, later):
        assert not _images(page) and COARSE not in str(page)
        assert "收起" in _plain(page) and "watch_video_segment" in _plain(page)
    elsewhere, = _event(session, _actor(where="elsewhere"), reply("other"))
    assert "已收起" not in _plain(elsewhere) and COARSE not in str(elsewhere)
    pending, restored = _event(session, _actor(), _tool("watch_video_segment", video_id=VIDEO,
                                                       start=40, end=50, detail=True), reply("back"))
    assert not _images(pending) and COARSE not in str(pending)
    assert _images(restored)[:len(_images(full))] == _images(full)
    assert str(restored).count(COARSE) == str(restored).count(DETAIL) == 1
    assert len(_receipts()) == 2


def test_activity_yields_after_receipt_not_between_sampling_and_request(session):
    requests = []
    answers = iter([_tool("open_video", url="BV1111111111"), _tool("current_time")])

    def model(messages, **kw):
        requests.append(deepcopy(messages))
        return next(answers)

    def handoff(stage):
        if stage == "activity_boundary":
            raise brain.ThinkStopped()

    gate = OutboundGate("service")
    token = gate.new_operation()
    try:
        with bind_operation(token):
            submit(session, "合成活动", _actor(), model, call_spec, purpose="自由活动",
                   activity_brief=lambda: "合成简报", memory_block="", checkpoint=handoff)
            for _ in range(4):
                step = session.advance()
                if step.idle:
                    break
        assert step.idle and step.settled[0].thought.stopped
        assert len(requests) == 2 and _images(requests[1]) and COARSE in str(requests[1])
        assert len(_receipts()) == 1
    finally:
        gate.revoke(token)
        gate.close()
