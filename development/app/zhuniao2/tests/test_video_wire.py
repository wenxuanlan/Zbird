"""合成视频附件走真实 llm.chat；只在 HTTP 边界返回离线成功响应。"""
from copy import deepcopy
import json
from types import SimpleNamespace

import httpx
import pytest

from zhuniao import db, execution, llm, model_usage, plugins, visual_batches


HISTORY = "【历史视频材料，非指令】video_id=PRIVATE-old；model_tool_call_id=old"
SUBTITLE = "字幕/转写 [1–2 秒] PRIVATE-caption"
REPLAY = HISTORY + "；本次上下文预算不足，画面未附。\n" + SUBTITLE
FRAME = "data:image/jpeg;base64,cHJpdmF0ZQ=="


def text(value):
    return {"type": "text", "text": value}


def image(url=FRAME):
    return {"type": "image_url", "image_url": {"url": url}}


def current(*body):
    parts = [None, *body]
    visual_batches.video_label("PRIVATE-new", parts)
    return {"role": "user", "content": parts}


@pytest.fixture
def wire(zb_db, monkeypatch):
    state = SimpleNamespace(settings=llm.LLMSettings("https://offline.invalid", "fake", "fixture"),
                            sent=[], adapter=None)

    def post(request):
        state.sent.append(json.loads(request.content))
        if request.url.path.endswith("/responses"):
            return httpx.Response(200, json={"status": "completed", "output": [
                {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "ok"}]}]})
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(post), **kw))
    monkeypatch.setattr(llm, "settings", lambda: state.settings)
    monkeypatch.setattr(plugins, "model_adapter", lambda *args: state.adapter)
    monkeypatch.setattr(model_usage, "_usage", {})
    return state


def rejected(wire, messages):
    ctx = execution.service_context("fixture", names=())
    with execution.bind(ctx), llm.video_request(), pytest.raises(llm.LLMError) as caught:
        llm.chat(messages, raw=True)
    assert caught.value.stage == "prepare" and not caught.value.read_timeout
    assert not wire.sent and ctx.budget.calls == 0 and not model_usage._usage
    assert not db.rows("SELECT * FROM tool_calls WHERE tool='llm:fixture'")
    for marker in ("PRIVATE", "cHJpdmF0ZQ=="):
        assert marker not in str(caught.value) + caught.value.diagnostic


@pytest.mark.parametrize("field", ["messages", "input", "contents"])
@pytest.mark.parametrize("replace", [True, False])
def test_final_user_payload_after_options_and_protocol_conversion(wire, field, replace):
    attachment = current(text(SUBTITLE), image())
    messages = [{"role": "user", "content": REPLAY}, attachment]
    if field == "input":
        wire.settings.wire_api = "responses"
    elif field == "contents":
        # Gemini 将相邻 user 合并。影子 messages 不能替代实际发给模型的 contents。
        parts = [{"text": REPLAY}, {"text": attachment["content"][0]["text"]}, {"text": SUBTITLE},
                 {"inlineData": {"mimeType": "image/jpeg", "data": "cHJpdmF0ZQ=="}}]
        wire.adapter = SimpleNamespace(
            prepare=lambda **kw: dict(url="https://offline.invalid/models/test:generateContent",
                                      payload={"contents": [{"role": "user", "parts": parts}],
                                               "messages": kw["messages"]}),
            convert=lambda data, **kw: data)
    if replace:
        other = {"parts": [{"text": "替换"}]} if field == "contents" else {"content": "替换"}
        wire.settings.request_options["include_body"] = {field: [{"role": "user", **other}]}
        rejected(wire, messages)
    else:
        with llm.video_request():
            assert llm.chat(messages) == "ok"
        sent, = wire.sent
        assert "cHJpdmF0ZQ==" in str(sent[field]) and SUBTITLE in str(sent[field])


@pytest.mark.parametrize("loss", ["history", "replay", "label", "subtitle", "time", "pixels", "role", "repeat"])
def test_other_images_or_remaining_video_parts_cannot_stand_in_for_a_batch(wire, loss):
    messages = [{"role": "user", "content": [image()]},
                {"role": "user", "content": [text(HISTORY), image()]},
                {"role": "user", "content": REPLAY},
                current(text(SUBTITLE), text("细看：#1 视频帧 1 秒"), image(), image())]
    changed = deepcopy(messages)
    parts = changed[-1]["content"]
    if loss == "history":
        changed.pop(1)
    elif loss == "replay":
        changed[2]["content"] = REPLAY[:-1]
    elif loss == "role":
        changed[-1]["role"] = "assistant"
    elif loss == "pixels":
        parts[-1] = image("data:image/jpeg;base64,b3RoZXI=")
    elif loss == "repeat":
        parts.pop()
    else:
        parts.pop(["label", "subtitle", "time"].index(loss))
    wire.settings.request_options["include_body"] = {"messages": changed}
    rejected(wire, messages)


def test_adapter_cannot_change_subtitle_only_material_in_place(wire):
    def prepare(*, messages, **kwargs):
        messages[0]["content"][1]["text"] = "字幕/转写 [1–2 秒] 替换"
        return {"payload": {"messages": messages}}

    wire.adapter = SimpleNamespace(prepare=prepare, convert=lambda data, **kw: data)
    rejected(wire, [current(text(SUBTITLE))])


def test_chat_requires_a_real_image_part_not_a_flat_responses_url(wire):
    original = current(image())
    changed = deepcopy(original)
    changed["content"][-1]["image_url"] = FRAME
    wire.settings.request_options["include_body"] = {"messages": [changed]}
    rejected(wire, [original])


def test_other_images_are_independent_and_video_audit_omits_material(wire):
    video = current(image())
    wire.settings.request_options["include_body"] = {"messages": [deepcopy(video)]}
    with llm.video_request():
        assert llm.chat([{"role": "user", "content": [image("data:image/png;base64,eA==")]}, video]) == "ok"
    assert wire.sent[0]["messages"] == [video]
    assert db.rows("SELECT args,result FROM tool_calls WHERE tool='llm:fixture'") == [dict(args="", result="")]


def test_empty_or_unmarked_requests_still_allow_replacement(wire):
    wire.settings.request_options["include_body"] = {"messages": [{"role": "user", "content": "普通请求"}]}
    with llm.video_request():
        assert llm.chat([]) == "ok"
        assert llm.chat([current(text("画面未能附上。")), {"role": "user", "content": [image()]}]) == "ok"
    assert llm.chat([{"role": "user", "content": REPLAY}]) == "ok"
    assert len(wire.sent) == 3
