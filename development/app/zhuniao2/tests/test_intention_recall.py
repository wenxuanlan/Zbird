"""主会话序列化边界；只用本地合成聊天、临时库和假模型。"""

import json
from types import SimpleNamespace

import pytest

from zhuniao import config, context_budget, db, execution, intentions, work_context
from zhuniao.chat_windows import ChatWindows
from zhuniao.llm import LLMError
from test_chat_windows import item
from test_daily_impressions_runtime import reply, runtime


@pytest.fixture
def events(runtime):
    from zhuniao import intention_events
    config.patch_config({"intention_wake_enabled": True}, persist=False)
    runtime.session.windows = ChatWindows()
    return intention_events


def write(body, *conditions):
    return intentions.save(dict(body=body, conditions=list(conditions)),
                           expected_revision=0, source="fixture")


def due(events, count=1):
    rows = [write(f"合成意向第{i}号", {"kind": "time", "next_due_ms": 100 + i})
            for i in range(count)]
    events.collect_due(500)
    return events.claim_batch(500), rows


def wake(runtime, batch, model, **kwargs):
    runtime.model = model
    ctx = execution.service_context("intention:" + batch, "intention:" + batch, names={"intentions"})
    return runtime.submit_wait_sync("自主机会", context=ctx, intention_batch=batch, **kwargs)


def opened(runtime, where, model, **kwargs):
    windows = runtime.session.windows
    rows = windows.take(where)
    ids = [r["inbox_id"] for r in rows]
    runtime.model = model
    ctx = execution.service_context(rows[-1]["uid"], where, names={"intentions"})
    return runtime.submit_wait_sync(windows.render(where, rows), context=ctx, inbox_ids=ids,
                                    scene_message_ids=[], on_messages_seen=lambda _: windows.seen(ids),
                                    **kwargs)


def status():
    return [r["status"] for r in db.rows("SELECT status FROM intention_events ORDER BY due_ms")]


def test_budget_of_six_does_not_settle_all_or_persist_hints(events, runtime, monkeypatch):
    batch, rows = due(events, 8)
    wire = []
    estimate = context_budget.estimate_request
    def limited(messages, *args):
        result = estimate(messages, *args)
        if str(messages).count("合成意向第") > 6:
            result["occupancy"] = 1.1
        return result
    monkeypatch.setattr(context_budget, "estimate_request", limited)
    def model(messages, **kw):
        wire.append(str(messages))
        return reply("结束")
    assert not wake(runtime, batch, model).error
    assert len(wire) == 1 and wire[0].count("合成意向第") == 6 and batch in wire[0]
    assert all(row["id"] in wire[0] for row in rows[:6])
    assert rows[-1]["id"] not in wire[0] and "还有" in wire[0]
    assert status() == ["seen"] * 6 + ["pending"] * 2
    assert "合成意向第" not in str(work_context.load_shared()["messages"])
    assert not wake(runtime, events.claim_batch(500), model).error
    assert len(wire) == 2 and wire[1].count("合成意向第") == 2 and not events.claim_batch(500)
    assert "合成意向第" not in str(db.rows("SELECT * FROM work_events"))


def test_never_opened_window_cannot_lend_identity_or_body(events, runtime):
    group, other = "group:57", "private:345"
    windows = runtime.session.windows
    windows.receive([item(group, n=1, text="只属于群内的 Moonlight")])
    windows.receive([item(other, n=2, text="私聊内容")])
    written = write("想聊月光", dict(kind="person", spec={"uid": "101"}),
                    dict(kind="context", spec={"query": "moonlight"}))
    requests = []
    def model(messages, **kw):
        requests.append(str(messages))
        return reply("好")
    assert not opened(runtime, other, model).error
    assert not status()
    assert not any(piece in requests[0] for piece in ("想聊月光", "只属于群内", "Moonlight", written["id"]))
    assert not opened(runtime, group, model).error
    assert len(requests) == 2 and requests[-1].count("想聊月光") == 1
    assert "person" in requests[-1] and "context" in requests[-1]
    assert status() == ["seen", "seen"]
    evidence = db.rows("SELECT scope,occurrence_key,evidence_ref FROM intention_events")
    assert len({r["occurrence_key"] for r in evidence}) == 1
    assert all(r["scope"] == group and "Moonlight" not in r["evidence_ref"] for r in evidence)
    windows.receive([item(group, n=4, text="后续新话题")])
    assert not opened(runtime, group, model).error
    assert "想聊月光" not in requests[-1] and len(status()) == 2


@pytest.mark.parametrize("new_match", [False, True])
def test_window_backlog_keeps_its_original_evidence_on_both_pages(events, runtime, monkeypatch, new_match):
    windows = runtime.session.windows
    where = "group:51"
    old = write("先前话题", dict(kind="person", spec={"uid": "101"}))
    fresh = write("新话题", dict(kind="person", spec={"uid": "102"}))
    windows.receive([item(where, n=1)])
    estimate = context_budget.estimate_request

    def limited(messages, *args):
        result = estimate(messages, *args)
        if old["body"] in str(messages):
            result["occupancy"] = 1.1
        return result

    with monkeypatch.context() as patch:
        patch.setattr(context_budget, "estimate_request", limited)
        assert not opened(runtime, where, lambda *a, **kw: reply("结束")).error
    assert status() == ["pending"]
    old_line = db.scalar("SELECT id FROM chat_inbox")
    windows.receive([item(where, n=2 if new_match else 3)])
    pages = []

    def model(messages, **kw):
        first = not pages
        for msg in messages:
            text = msg.get("content")
            if isinstance(text, str) and text.startswith(("【自己的意向线索", "【本次意向依据")):
                pages.append(json.loads(text.split("\n", 1)[1])["条目"])
        return reply(calls=[("intentions", {"action": "list"})]) if first and pages else reply("结束")

    assert not opened(runtime, where, model).error
    assert len(pages) == 2 and status() == ["seen"] * (1 + new_match)
    for cards in pages:
        by_id = {card["id"]: card for card in cards}
        previous = by_id[old["id"]]
        assert "此前查阅时留下的线索，非本次命中" in str(previous)
        assert json.loads(previous["依据"][0][1]) == {"窗口行": old_line}
        if new_match:
            current = by_id[fresh["id"]]
            assert "非本次命中" not in str(current)
            assert json.loads(current["依据"][0][1]) == {"窗口行": db.scalar("SELECT max(id) FROM chat_inbox")}


def test_recheck_title_between_assembly_and_submission(events, runtime):
    batch, (row,) = due(events)
    def edit(_):
        intentions.save(dict(id=row["id"], title="改后标题"), expected_revision=1, source="fixture")
    requests = []
    def model(messages, **kw):
        requests.append(str(messages))
        return reply("好")
    wake(runtime, batch, model, on_request_submitted=edit)
    assert not requests
    assert not wake(runtime, events.claim_batch(500), model).error
    assert len(requests) == 1 and "改后标题" in requests[0]
    assert status().count("seen") == 1


@pytest.mark.parametrize("stage,state", [("budget", "pending"), ("prepare", "pending"),
                                          ("request", "unknown"), ("response", "unknown")])
def test_submission_uncertainty(events, runtime, stage, state):
    batch, _ = due(events)
    def fail(*args, **kwargs):
        raise LLMError("fixture", stage=stage)
    assert wake(runtime, batch, fail).error
    assert status() == [state]
    assert bool(events.claim_batch(500)) == (state == "pending")


def test_empty_provider_reply_does_not_prove_seen(events, runtime):
    batch, _ = due(events)
    wake(runtime, batch, lambda messages, **kwargs: reply(""))
    assert status() == ["unknown"]


def test_wrong_source_cannot_borrow_a_wake_batch(events, runtime):
    batch, _ = due(events)
    with pytest.raises(ValueError):
        runtime.session.submit("来信", context=execution.service_context("101", "private:101"),
                               intention_batch=batch)
    assert status() == ["claimed"]


def test_tool_followup_does_not_resubmit_batch(events, runtime):
    batch, _ = due(events)
    requests = []
    def model(messages, **kw):
        requests.append(str(messages))
        if len(requests) == 1:
            return reply(calls=[("intentions", dict(action="list", state="paused"))])
        return reply("完成")
    result = wake(runtime, batch, model)
    assert not result.error and len(requests) == 2
    assert "合成意向第" in requests[0] and "合成意向第" not in requests[1]
    assert status() == ["seen"]


def test_rebuilding_before_submission_keeps_one_valid_batch(events, runtime, monkeypatch):
    from zhuniao import brain
    batch, _ = due(events)
    attempts, submitted = [], []
    notify = runtime.session.notify_submitted
    def rebuild(request):
        attempts.append(str(request))
        if len(attempts) == 1:
            raise brain._RebuildRequest()
        notify(request)
    def model(messages, **kw):
        submitted.append(str(messages))
        return reply("好")
    monkeypatch.setattr(runtime.session, "notify_submitted", rebuild)
    assert not wake(runtime, batch, model).error
    assert len(attempts) == 2 and len(submitted) == 1 and "合成意向第" in submitted[0]
    assert status() == ["seen"]


@pytest.mark.parametrize("cause", ["cancel", "mutate", "no_space"])
def test_unsubmitted_batch_released_without_empty_model_call(events, runtime, monkeypatch, cause):
    batch, _ = due(events)
    def before(messages):
        if cause == "cancel":
            execution.current().budget.cancel()
        if cause == "mutate":
            for m in messages:
                if "合成意向第" in str(m):
                    m["content"] = "剔除全部意向"
    if cause == "no_space":
        estimate = context_budget.estimate_request
        def limited(messages, *args):
            return dict(estimate(messages, *args), occupancy=1.1 if "合成意向第" in str(messages) else .1)
        monkeypatch.setattr(context_budget, "estimate_request", limited)
    calls = []
    def model(messages, **kw):
        calls.append(messages)
        return reply("好")
    wake(runtime, batch, model, on_request_submitted=before)
    assert not calls and status() == ["pending"]


def test_closed_while_model_was_busy_records_seen_but_does_not_start_an_action(events, runtime):
    batch, (row,) = due(events)
    def model(messages, **kw):
        intentions.save(dict(id=row["id"], state="closed"), expected_revision=1, source="fixture")
        return reply(calls=[("intentions", dict(action="save", expected_revision=0,
                                                record=dict(body="迟到的新动作")))])
    result = wake(runtime, batch, model)
    assert status() == ["seen"] and intentions.get(row["id"])["state"] == "closed"
    assert result.stopped and not result.calls and intentions.listing()["total"] == 1


def test_chat_change_before_submission_only_removes_stale_hint(events, runtime):
    windows = runtime.session.windows
    windows.receive([item(text="原有对话未受影响")])
    row = write("旧意向", dict(kind="person", spec={"uid": "101"}))
    def pause(_):
        intentions.save(dict(id=row["id"], state="paused"), expected_revision=1, source="fixture")
    requests = []
    def model(messages, **kw):
        requests.append(str(messages))
        return reply("好")
    assert not opened(runtime, "group:51", model, on_request_submitted=pause).error
    assert len(requests) == 1 and "原有对话未受影响" in requests[0] and "旧意向" not in requests[0]
    assert "seen" not in status()


def test_disabled_chat_has_no_event(events, runtime):
    config.patch_config({"intention_wake_enabled": False}, persist=False)
    runtime.session.windows.receive([item(text="开始了")])
    write("不出现", dict(kind="person", spec={"uid": "101"}))
    requests = []
    def model(messages, **kw):
        requests.append(str(messages))
        return reply("好")
    assert not opened(runtime, "group:51", model).error
    assert not status() and len(requests) == 1 and "不出现" not in requests[0]


def test_conflicting_edit_receipt_is_local_to_source(runtime):
    row = write("临时冲突摘要")
    requests = []
    def model(messages, **kw):
        requests.append(json.dumps(messages, ensure_ascii=False))
        if len(requests) == 1:
            return reply(calls=[("intentions", dict(action="save", expected_revision=4,
                                                    record=dict(id=row["id"], state="paused")))])
        return reply("完成")
    runtime.model = model
    ctx = execution.service_context("101", "private:101", names={"intentions"})
    assert not runtime.submit_wait_sync("改一下", context=ctx).error
    assert "重读" in requests[1]
    assert "重读" not in str(work_context.load_shared()["messages"])


@pytest.mark.parametrize("wire", ["messages", "input", "contents"])
@pytest.mark.parametrize("replace", [True, False])
def test_final_protocol_payload_and_advanced_overrides(events, runtime, monkeypatch, wire, replace):
    """走真实 llm.chat 直到最终 payload，仅替换 HTTP 传输。"""
    from zhuniao import llm, plugins
    batch, _ = due(events)
    sent, reserved = [], []
    settings = llm.LLMSettings("https://offline.invalid", "fixture", "fixture",
                               wire_api="responses" if wire == "input" else "chat_completions")
    if replace:
        fake = {"role": "user", "content": "另一份请求"}
        if wire == "contents":
            fake = {"role": "user", "parts": [{"text": "另一份请求"}]}
        settings.request_options["include_body"] = {wire: [fake]}

    class Adapter:
        def prepare(self, *, messages, **kwargs):
            parts = [{"text": m["content"]} for m in messages if m.get("role") == "user"]
            return dict(url="https://offline.invalid/models/test:generateContent",
                        payload={"contents": [{"role": "user", "parts": parts}]})

        def convert(self, data, **kwargs):
            return data

    class Client:
        def __init__(self, **kwargs): pass
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def post(self, url, *, json, **kwargs):
            sent.append(json)
            if wire == "input":
                result = {"status": "completed", "output": [dict(type="message", role="assistant",
                          content=[dict(type="output_text", text="完成")])]}
            else:
                result = reply("完成")
            return SimpleNamespace(status_code=200, json=lambda: result)

    reserve = execution.Budget.reserve
    def reserve_once(self, payload, tokens):
        reserved.append(payload)
        return reserve(self, payload, tokens)

    monkeypatch.setattr(execution.Budget, "reserve", reserve_once)
    monkeypatch.setattr(plugins, "model_adapter", lambda *a: Adapter() if wire == "contents" else None)
    monkeypatch.setattr(llm, "settings", lambda: settings)
    monkeypatch.setattr(llm.httpx, "Client", Client)
    response = wake(runtime, batch, llm.chat)
    if replace:
        assert not sent and not reserved and "llm.prepare" in response.error
        assert status() == ["pending"]
    else:
        assert not response.error and status() == ["seen"]
        assert len(sent) == 1 and sent == reserved
        assert "合成意向第" in str(sent[0][wire]) and batch in str(sent[0][wire])
        audit, = db.rows("SELECT args,result,ok FROM tool_calls WHERE tool='llm:fixture'")
        assert audit["ok"] and not audit["args"] and not audit["result"]
    # 同一条线路的普通调用依然允许高级请求选项，不能继承上次凭证。
    assert llm.chat([dict(role="user", content="普通对话")], retries=0) == "完成"
    assert "合成意向第" not in str(sent[-1])
    assert db.scalar("SELECT result FROM tool_calls WHERE tool='llm:fixture' ORDER BY id DESC LIMIT 1") == "完成"


def test_intention_tool_receipt_not_in_llm_audit(zb_db):
    from zhuniao import llm
    llm._log_call("fixture", [dict(role="tool", name="intentions", content="先看意向"),
                              dict(role="user", content="临时正文")], "返回正文", 12)
    row, = db.rows("SELECT args,result,ok,ms FROM tool_calls WHERE tool='llm:fixture'")
    assert row == dict(args="", result="", ok=1, ms=12)


def test_intention_guard_only_accepts_complete_user_material_and_always_resets():
    from zhuniao import llm
    expected = "本批完整材料"
    payload = {"messages": [dict(role="user", content=expected[:-1]),
                            dict(role="tool", content=expected)],
               "tools": [dict(description=expected)], "input": [dict(role="user", content=expected)]}
    assert not llm._has_intention_page(payload, "https://offline.invalid/chat/completions", expected)
    assert llm._has_intention_page(payload, "https://offline.invalid/responses", expected)
    with pytest.raises(RuntimeError), llm.intention_payload(expected):
        assert llm._INTENTION_PAGE.get() == expected
        raise RuntimeError()
    assert not llm._INTENTION_PAGE.get()
