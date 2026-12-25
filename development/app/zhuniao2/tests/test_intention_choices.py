"""模型可表态，也可以只看；批次回执不改意向正文。"""
from dataclasses import replace

import pytest

from test_chat_windows import item
from test_intention_recall import events, runtime, write
from zhuniao import commitments, db, execution, intention_recall, intentions, tools, work_events


def test_batch_has_trace_without_a_body(zb_db):
    details = dict(batch_id="batch1", request_id="req1", event_ids=["event1"])
    assert work_events.emit("intention_batch", status="seen", details=details)
    event, = work_events.list_events()["events"]
    assert event["details"] == details and not event["text"]


@pytest.mark.parametrize("chat", [False, True])
def test_decision_acknowledges_seen_not_the_intention(events, runtime, chat):
    spec = tools.TOOLS["intentions"]
    assert "decide" in spec.schema()["function"]["parameters"]["properties"]["action"]["enum"]
    request = []
    if chat:
        target = write("合成话题", dict(kind="person", spec={"uid": "101"}))
        where = "group:51"
        windows = runtime.session.windows
        windows.receive([item(where)])
        rows = windows.take(where)
        text = windows.render(where, rows)
        request.append(dict(role="user", content="来源\n" + text))
        page = intention_recall.prepare("", where, [rows[0]["inbox_id"]], text, request, lambda _: True)
    else:
        target = write("合成考期", dict(kind="time", next_due_ms=10))
        events.collect_due(10)
        page = intention_recall.prepare(events.claim_batch(10), "", [], "", request, lambda _: True)
        where = "intention:" + page.batch
    ctx = execution.main_input(execution.InputSource("101" if chat else where, where),
                               {"intentions": spec}, execution.Budget()).for_decision(object())

    def decide(ctx, **changes):
        args = dict(action="decide", batch_id=page.batch, id=target["id"], expected_revision=1, choice="none")
        return tools.call_tool("intentions", {**args, **changes}, context=ctx)["ok"]

    assert page.begin(request)
    with commitments.presenting(page, ctx):
        assert not decide(ctx)
    assert page.finish("seen", ctx)
    assert not decide(ctx)  # 同一窗口或同名自主来源，不等于当前实际呈现。
    for other in (replace(page, request_id="other"), replace(page, batch="other"), replace(page, ids=[])):
        with commitments.presenting(other, ctx):
            assert not decide(ctx)
    with commitments.presenting(page, ctx):
        assert not decide(replace(ctx))
        assert not decide(ctx, expected_revision=2)
        assert not decide(ctx, choice="delivered")
        assert not db.scalar("SELECT disposition FROM intention_events")
        assert decide(ctx)
        assert not decide(ctx, choice="close")
    assert db.scalar("SELECT disposition FROM intention_events") == "none"
    assert intentions.get(target["id"])["state"] == "active"
