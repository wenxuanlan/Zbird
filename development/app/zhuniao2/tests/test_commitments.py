"""约定是显式选择；呈现不等于交付。"""

from concurrent.futures import ThreadPoolExecutor

import pytest

from test_daily_impressions_runtime import reply, runtime
from test_intention_followup import INITIAL, BASIS, page
from test_intention_recall import events, wake
from zhuniao import db, execution, intentions, loop, work_context
from zhuniao.outbound_gate import standalone_session


TERMS = {"report": "changes", "to": "local:desktop"}


def test_optional_versioned_and_removable(zb_db):
    a = intentions.save({"body": "每天想走一走"}, expected_revision=0, source="fixture")
    assert "commitment" not in a
    key = a["id"]
    b = intentions.save({"id": key, "commitment": TERMS}, expected_revision=1, source="fixture")
    assert intentions.listing(limit=1)["items"] == [b]
    c = intentions.save({"id": key, "state": "paused"}, expected_revision=2, source="fixture")
    assert c["commitment"] == TERMS
    stale = intentions.save({"id": key, "commitment": None}, expected_revision=2, source="fixture")
    assert stale == {"conflict": True, "current": c}
    d = intentions.save({"id": key, "commitment": None}, expected_revision=3, source="fixture")
    assert "commitment" not in d
    assert intentions.get(key, history=True) == dict(d, history=[a, b, c, d])


@pytest.mark.parametrize("terms", [
    [], {}, False, {"report": "each", "to": None}, dict(TERMS, where="x"),
    dict(TERMS, report="force"), dict(TERMS, to="last"), dict(TERMS, to="group:１２３"),
])
def test_no_implicit_recipient_or_permission(zb_db, terms):
    with pytest.raises(ValueError):
        intentions.save({"body": "sample", "commitment": terms}, expected_revision=0, source="fixture")
    assert not intentions.listing()["total"]


def scheduled(events, terms=TERMS):
    row = intentions.save({"body": "合成约定", "commitment": terms,
                           "conditions": [{"kind": "time", "next_due_ms": 300}]},
                          expected_revision=0, source="fixture")
    events.collect_due(500)
    return row


def test_report_tied_to_one_explicit_card_only(events, runtime, monkeypatch):
    row = scheduled(events)
    scheduled(events, dict(report="each", to="group:51"))
    batch = events.claim_batch(500)
    wire, sends = [], []

    def transport(where, text, **kwargs):
        sends.append((where, text))
        return dict(ok=True, status="confirmed", payload={"已确认段": [text]})

    def model(messages, **kwargs):
        wire.append(messages)
        if len(wire) == 1:
            return reply(calls=[("intentions", {"action": "get", "id": row["id"]})])
        if len(wire) == 2:
            card = next(c for c in page(messages, BASIS)["条目"] if c["id"] == row["id"])
            args = dict(where="local:desktop", text="合成反馈", event_id=card["event_id"])
            return reply(calls=[("send_message", dict(args, where="group:51")),
                                ("send_message", args), ("send_message", args)])
        return reply("结束")

    monkeypatch.setattr(loop, "speak_sync", transport)
    runtime.model = model
    from zhuniao.tools import TOOLS
    identity = "intention:" + batch
    ctx = execution.main_input(execution.InputSource(identity, identity),
                               {n: TOOLS[n] for n in ("intentions", "send_message")}, execution.Budget())
    with standalone_session():
        result = runtime.submit_wait_sync("合成机会", context=ctx, intention_batch=batch)
    first = next(c for c in page(wire[0], INITIAL)["条目"] if c["id"] == row["id"])
    assert first["commitment"] == TERMS
    assert not result.error and not result.stopped
    assert sends == [("local:desktop", "合成反馈")], runtime.results
    assert first["event_id"] not in str(work_context.load_shared()["messages"])
    assert db.rows("SELECT event_id,status FROM commitment_reports") == [
        {"event_id": first["event_id"], "status": "confirmed"}]


def test_no_automatic_speech_or_task(events, runtime):
    scheduled(events, dict(report="each", to=""))
    batch = events.claim_batch(500)
    assert not wake(runtime, batch, lambda *a, **k: reply("本次不行动")).error
    assert db.scalar("SELECT status FROM intention_events") == "seen"
    assert not db.scalar("SELECT count(*) FROM commitment_reports")
    assert not runtime.results


def test_one_optional_cost_hint_with_no_extra_request(events, runtime):
    scheduled(events)
    wire = []

    def model(messages, **kwargs):
        wire.append(str(messages))
        if len(wire) <= 6:
            return reply(calls=[("intentions", {"action": "get", "id": "missing"})])
        return reply("换个办法")

    result = wake(runtime, events.claim_batch(500), model)
    assert not result.error and not result.stopped and len(wire) == 7
    assert sum("本批用量" in msg for msg in wire) == 1


def prepared(events, terms=TERMS):
    from zhuniao import intention_recall
    row = scheduled(events, terms)
    batch = events.claim_batch(500)
    request = []
    card = intention_recall.prepare(batch, "", [], "", request, lambda _: True)
    assert card.begin(request)
    assert card.finish("seen", None)
    return row, card, card.ids[0]


@pytest.mark.parametrize("receipt,status", [
    (dict(ok=False, status="unknown"), "unknown"),
    (dict(ok=False, status="not_sent", emitted=True), "partial"),
    (dict(ok=True, status="confirmed"), "confirmed"),
    (dict(ok=True, status="rejected"), "unknown"),
])
def test_single_reservation_and_durable_ambiguity(events, receipt, status):
    from zhuniao import commitments
    _, card, key = prepared(events)
    with ThreadPoolExecutor(2) as workers:
        outcomes = list(workers.map(lambda _: commitments.reserve(card, key, TERMS["to"]), range(2)))
    assert outcomes.count("") == 1
    events.recover()
    assert commitments.reserve(card, key, TERMS["to"])
    commitments.finish(key, receipt)
    assert db.scalar("SELECT status FROM commitment_reports") == status
    assert commitments.reserve(card, key, TERMS["to"])


def test_unsent_recheck_and_revision(events):
    from zhuniao import commitments
    row, card, key = prepared(events)
    assert commitments.reserve(None, key, TERMS["to"])
    assert commitments.reserve(card, "missing", TERMS["to"])
    assert not commitments.reserve(card, key, TERMS["to"])
    commitments.finish(key, dict(ok=False, error_code="chat_refresh_required", emitted=False))
    assert not commitments.reserve(card, key, TERMS["to"])
    commitments.finish(key, dict(ok=False, status="blocked"))
    intentions.save({"id": row["id"], "commitment": None}, expected_revision=1, source="management")
    assert commitments.reserve(card, key, TERMS["to"])
    _, other, k2 = prepared(events, dict(report="each", to=""))
    assert commitments.reserve(other, k2, TERMS["to"])


def test_new_message_after_directed_read_on_wake_reopens_decision(events, runtime, monkeypatch):
    from test_chat_windows import item
    from zhuniao.tools import TOOLS

    where = "group:51"
    scheduled(events, dict(TERMS, to=where))
    batch = events.claim_batch(500)
    identity = "intention:" + batch
    ctx = execution.main_input(execution.InputSource(identity, identity),
                               {n: TOOLS[n] for n in ("recent_chat", "send_message")}, execution.Budget())
    runtime.session.windows.receive([item(where, 1, text="OLD_CATALOG")])
    wire, sends = [], []

    def transport(where, text, **kwargs):
        sends.append(text)
        return dict(ok=True, status="confirmed", payload={"已确认段": [text]})

    def model(messages, **kwargs):
        wire.append(str(messages))
        if len(wire) == 1:
            return reply(calls=[("recent_chat", dict(where=where))])
        if len(wire) == 2:
            runtime.session.windows.receive([item(where, 2, text="NEW_CATALOG")])
            key = page(messages, BASIS)["条目"][0]["event_id"]
            return reply(calls=[("send_message", dict(where=where, text="过时内容", event_id=key))])
        return reply("本次不发")

    monkeypatch.setattr(loop, "speak_sync", transport)
    runtime.model = model
    with standalone_session():
        result = runtime.submit_wait_sync("合成机会", context=ctx, intention_batch=batch)
    assert not result.error and "OLD_CATALOG" in wire[1]
    assert not sends and len(wire) == 3 and wire[2].count("NEW_CATALOG") == 1
    assert not db.scalar("SELECT count(*) FROM commitment_reports")
