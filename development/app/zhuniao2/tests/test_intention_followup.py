"""工具续轮只复用本来源已交出的意向依据；使用临时库和合成模型。"""
import json

import pytest

from test_chat_windows import item
from test_daily_impressions_runtime import reply, runtime
from test_intention_recall import due, events, opened, status, wake, write
from test_observations import register, tick
from zhuniao import config, context_budget, db, execution, intentions, llm, observations, work_context

INITIAL = "【自己的意向线索，非来信】"
BASIS = "【本次意向依据，非新事件】"


def page(messages, header):
    content, = [m["content"] for m in messages if m["role"] == "user"
                and str(m["content"]).startswith(header)]
    return json.loads(content.split("\n", 1)[1])


def chat(runtime):
    runtime.session.windows.receive([item(text="窗口里有新消息")])
    return write("想起合成话题", dict(kind="person", spec={"uid": "101"}))


@pytest.mark.parametrize("source", ["chat", "observation"])
def test_get_then_decide_from_current_request_only(events, runtime, tmp_path, source):
    if source == "chat":
        row = chat(runtime)
    else:
        (tmp_path / "workspace").mkdir(exist_ok=True)
        row = write("关注合成版本", dict(kind="event", spec={"key": "release"}))
        rule = register(observations, row, mode="semantic")
        tick(observations, rule, "初版")
        change = tick(observations, rule, "新增合成功能")
    wire = []

    def model(messages, **kwargs):
        wire.append(messages)
        if len(wire) == 1:
            card, = page(messages, INITIAL)["条目"]
            return reply(calls=[("intentions", dict(action="get", id=card["id"]))])
        if len(wire) == 2 and BASIS in str(messages):
            basis = page(messages, BASIS)
            card, = basis["条目"]
            return reply(calls=[("intentions", dict(action="decide", batch_id=basis["batch_id"],
                        id=card["id"], expected_revision=card["revision"], choice="continue"))])
        return reply("完成")

    result = (opened(runtime, "group:51", model) if source == "chat" else
              wake(runtime, events.claim_batch(500), model))
    assert not result.error and not result.stopped
    assert row["body"] in str(wire[1]) and INITIAL not in str(wire[1])
    assert BASIS in str(wire[1])
    initial = page(wire[0], INITIAL)
    card, = initial["条目"]
    assert card["依据"]
    if source == "observation":
        assert change["run_id"] in str(card["依据"]) and "新增合成功能" in str(card["依据"])
    assert page(wire[1], BASIS) == {"batch_id": initial["batch_id"], "条目": [
        {"id": row["id"], "revision": 1, "依据": card["依据"]}]}
    assert len(wire) == 3 and all(r["ok"] for _, r in runtime.results)
    assert db.rows("SELECT status,disposition FROM intention_events") == [
        dict(status="seen", disposition="continue")]
    assert db.scalar("SELECT count(*) FROM work_events WHERE kind='intention_batch'") == 1
    history = str(work_context.load_shared()["messages"])
    assert all(s not in history for s in (INITIAL, BASIS, row["body"]))


def test_wake_closed_during_followup_does_not_start_late_save(events, runtime):
    batch, (row,) = due(events)
    wire = []

    def model(messages, **kwargs):
        wire.append(str(messages))
        if len(wire) == 1:
            return reply(calls=[("intentions", dict(action="get", id=row["id"]))])
        if len(wire) == 2:
            intentions.save(dict(id=row["id"], state="closed"), expected_revision=1, source="fixture")
            return reply(calls=[("intentions", dict(action="save", expected_revision=0,
                                                    record=dict(body="迟到的新意向")))])
        return reply("结束")

    result = wake(runtime, batch, model)
    assert BASIS in wire[1] and status() == ["seen"] and intentions.get(row["id"])["state"] == "closed"
    assert intentions.listing()["total"] == 1
    assert result.stopped and not result.error and len(result.calls) == 1 and len(wire) == 2


@pytest.mark.parametrize("cause", ["revision", "disabled", "error", "budget", "budget_after_notify"])
def test_withdraw_followup_without_interrupting_chat(events, runtime, monkeypatch, cause):
    row = chat(runtime)
    wire = []
    estimate = context_budget.estimate_request
    full = cause == "budget"

    def limited(messages, *args):
        result = estimate(messages, *args)
        if full and BASIS in str(messages):
            result["occupancy"] = 1.1
        return result

    def unavailable(*args):
        raise RuntimeError("临时不可读")

    def notify(request):
        nonlocal full
        if len(wire) == 1:
            if cause == "revision":
                intentions.save(dict(id=row["id"], title="换个题目"), expected_revision=1, source="fixture")
            elif cause == "disabled":
                config.patch_config({"intention_wake_enabled": False}, persist=False)
            elif cause == "error":
                monkeypatch.setattr(observations, "events_current", unavailable)
            elif cause == "budget_after_notify":
                full = True

    def model(messages, **kwargs):
        wire.append(str(messages))
        if len(wire) == 1:
            return reply(calls=[("intentions", dict(action="list", state="paused"))])
        return reply("聊完了")

    if cause.startswith("budget"):
        monkeypatch.setattr(context_budget, "estimate_request", limited)
    result = opened(runtime, "group:51", model, on_request_submitted=notify)
    assert not result.error and result.text == "聊完了" and status() == ["seen"]
    assert len(wire) == 2 and INITIAL in wire[0] and BASIS not in wire[1]
    assert db.scalar("SELECT batch_id FROM intention_events") not in wire[1]


@pytest.mark.parametrize("where", ["group:51", "private:102"])
def test_only_selected_source_sees_basis_not_neighbors_or_callbacks(events, runtime, where):
    chat(runtime)
    callbacks, local, other = [], [], []

    def neighbor(messages, **kwargs):
        other.append(str(messages))
        return reply(calls=[("select_execution_source", {"source_id": "1"})])

    def model(messages, **kwargs):
        local.append(str(messages))
        if len(local) == 1:
            return reply(calls=[("select_execution_source", {"source_id": "other"})])
        llm._log_call("fixture", messages, "完成", 1)
        return reply("完成")

    runtime.session.submit("另一来源", context=execution.service_context("102", where),
                           event_id="other", dependencies=runtime.dependencies(neighbor),
                           on_request_submitted=callbacks.append)
    assert not opened(runtime, "group:51", model).error
    assert len(other) == 1 and BASIS not in other[0]
    assert len(local) == 2 and BASIS in local[1]
    assert callbacks and BASIS not in str(callbacks) and INITIAL not in str(callbacks)
    assert BASIS not in str(db.rows("SELECT args,result FROM tool_calls"))


def test_same_window_callback_does_not_receive_other_sources_card_or_get(events, runtime):
    row = chat(runtime)
    local, neighbor, wire = [], [], []

    def model(messages, **kwargs):
        wire.append(str(messages))
        if len(wire) == 1:
            return reply(calls=[("intentions", dict(action="get", id=row["id"]))])
        return reply("完成")

    runtime.session.submit("同窗另一来源", context=execution.service_context("102", "group:51"),
                           event_id="other", dependencies=runtime.dependencies(model),
                           on_request_submitted=neighbor.append)
    result = opened(runtime, "group:51", model, on_request_submitted=local.append)
    assert not result.error and status() == ["seen"]
    assert len(wire) == len(local) == len(neighbor) == 2
    assert INITIAL in str(local[0]) and row["body"] in str(local[1])
    assert INITIAL in wire[0] and row["body"] in wire[1] and BASIS in wire[1]
    assert [row["body"] in str(m) for m in neighbor] == [False, False]
    assert INITIAL not in str(neighbor) and BASIS not in str(neighbor)


def test_only_seen_cards_in_fit_limited_followup(events, runtime, monkeypatch):
    batch, (first, pending) = due(events, 2)
    wire = []
    estimate = context_budget.estimate_request

    def limited(messages, *args):
        result = estimate(messages, *args)
        if pending["body"] in str(messages):
            result["occupancy"] = 1.1
        return result

    def model(messages, **kwargs):
        wire.append(messages)
        if len(wire) == 1:
            return reply(calls=[("intentions", dict(action="list", state="paused"))])
        return reply("结束")

    monkeypatch.setattr(context_budget, "estimate_request", limited)
    assert not wake(runtime, batch, model).error and status() == ["seen", "pending"]
    assert len(wire) == 2 and BASIS in str(wire[1])
    assert first["id"] in str(wire[1]) and pending["id"] not in str(wire[1])
    assert "还有待看" not in str(wire[1]) and first["body"] not in str(wire[1])
