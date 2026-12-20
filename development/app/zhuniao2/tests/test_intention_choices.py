"""模型可表态，也可以只看；批次回执不改意向正文。"""
from zhuniao import db, execution, intentions, tools, work_events


def test_batch_has_trace_without_a_body(zb_db):
    details = dict(batch_id="batch1", request_id="req1", event_ids=["event1"])
    assert work_events.emit("intention_batch", status="seen", details=details)
    event, = work_events.list_events()["events"]
    assert event["details"] == details and not event["text"]


def test_decision_acknowledges_seen_not_the_intention(zb_db):
    spec = tools.TOOLS["intentions"]
    assert "decide" in spec.schema()["function"]["parameters"]["properties"]["action"]["enum"]
    from zhuniao import intention_events as events
    item = intentions.save(dict(body="合成考期", conditions=[dict(kind="time", next_due_ms=10)]),
                           expected_revision=0, source="fixture")
    events.collect_due(10)
    batch = events.claim_batch(10)
    row, = events.items(batch)
    ctx = execution.service_context("intention:" + batch, "intention:" + batch)

    def decide(ctx, **changes):
        args = dict(action="decide", batch_id=batch, id=item["id"], expected_revision=1, choice="none")
        return tools.call_tool("intentions", {**args, **changes}, context=ctx)["ok"]

    assert not decide(ctx)
    assert events.begin(batch, [row["event_id"]], "request")
    events.finish(batch, "seen")
    assert not decide(ctx, expected_revision=2)
    assert not decide(ctx, choice="delivered")
    assert not decide(execution.service_context("bob", "private:9"))
    assert not db.scalar("SELECT disposition FROM intention_events")
    assert decide(ctx)
    assert db.scalar("SELECT disposition FROM intention_events") == "none"
    assert intentions.get(item["id"])["state"] == "active"
