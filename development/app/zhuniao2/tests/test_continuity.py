"""只读看板：临时库、合成观察和请求回执，不启动宿主。"""
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from test_observations import amend, register, settle, store, tick
from zhuniao import config, db, intention_events, intentions, work_events
from zhuniao.service.intentions_api import router

URL = "/api/zb/intentions/continuity"


@pytest.fixture
def client(zb_db):
    app = FastAPI()
    app.include_router(router)
    with TestClient(app) as api:
        yield api


def read(client, **params):
    result = client.get(URL, params=params)
    assert result.status_code == 200, result.text
    assert "PRIVATE" not in result.text and "catalog.json" not in result.text
    return result.json()


def save(**fields):
    return intentions.save({"body": "PRIVATE" * 1000, **fields}, expected_revision=0, source="fixture")


def promise(due, **fields):
    return save(commitment={"report": "each", "to": "local:desktop"},
                conditions=[dict(kind="time", next_due_ms=due)], **fields)


def test_current_terms_only_order_and_bound_before_return(client):
    save(title="每天都看看")
    promise(1, state="closed")
    old = promise(2)
    intentions.save(dict(id=old["id"], commitment=None), expected_revision=1, source="fixture")
    for i in range(15):
        promise(100 + i)
    first = promise(10, title="甲" * 500 + "PRIVATE")
    result = read(client, limit=2)
    assert result["total"] == 16 and len(result["items"]) == 2
    assert len(read(client)["items"]) <= 8
    a, b = result["items"]
    assert a["id"] == first["id"] and len(a["title"]) <= 60
    assert (a["report"], a["has_destination"], a["next_due_ms"]) == ("each", True, 10)
    assert b["next_due_ms"] == 100
    assert client.get(URL, params={"limit": 999}).status_code == 422


def test_separate_wake_pause_unbound_and_first_check(client, store):
    condition = dict(kind="event", spec={"key": "PRIVATE"})
    missing = save(conditions=[condition], commitment={"report": "changes", "to": ""})
    paused = promise(50, state="paused")
    first = register(store)
    stopped = register(store, state="paused")
    data = read(client)
    assert data["wake_enabled"] is False and data["usage"] is None
    rows = {r["id"]: r for r in data["items"]}
    assert rows[missing["id"]]["unbound"] and not rows[missing["id"]]["has_destination"]
    assert rows[paused["id"]]["state"] == "paused" and rows[paused["id"]]["next_due_ms"] is None
    assert rows[first["id"]]["awaiting_first"] and rows[first["id"]]["next_due_ms"] == 100
    assert rows[stopped["id"]]["observation_paused"] and not rows[stopped["id"]]["unbound"]
    assert rows[stopped["id"]]["next_due_ms"] is None
    config.patch_config({"intention_wake_enabled": True}, persist=False)
    assert read(client)["wake_enabled"] is True
    assert db.scalar("SELECT count(*) FROM observation_runs") == 0


def test_legacy_failure_survives_text_and_rule_revision_but_not_new_series(client, store):
    rule = register(store)
    tick(store, rule, None, "timeout")
    intentions.save({"id": rule["id"], "title": "只改名"}, expected_revision=1, source="fixture")
    changed = amend(store, rule, interval_ms=200)
    for i in range(12):
        promise(i + 1)
    row, = read(client, limit=1)["items"]
    assert row["id"] == rule["id"] and row["report"] is None
    assert row["failed"] and row["previous_failure"] and not row["awaiting_first"]
    assert row["failure_ms"] == 105 and row["error_code"] == "timeout"
    assert row["next_due_ms"] == 200 and row["last_event"]["status"] == "pending"
    assert db.scalar("SELECT count(*) FROM observation_runs") == 1
    amend(store, changed, mode="semantic")
    rows = read(client, limit=16)["items"]
    fresh, = [r for r in rows if r["id"] == rule["id"]]
    assert fresh["awaiting_first"] and not fresh["failed"] and fresh["failure_ms"] is None
    assert fresh["last_event"] is None


def test_running_and_silent_success_are_not_missing_checks_or_delivery(client, store):
    row = save(conditions=[dict(kind="event", spec={"key": "a"}),
                           dict(kind="event", spec={"key": "b"}),
                           dict(kind="time", next_due_ms=175)])
    register(store, row)
    job = store.claim_due(100)
    checking, = read(client)["items"]
    assert checking["running"] and not checking["awaiting_first"] and checking["unbound"]
    settle(store, job, "PRIVATE")
    complete, = read(client)["items"]
    assert complete["last_success_ms"] == 105 and not complete["running"]
    assert complete["next_due_ms"] == 175 and complete["last_event"] is None
    assert not complete["awaiting_first"] and complete["unbound"]


def test_unknown_error_even_if_code_shaped_is_not_projected(client, store):
    rule = register(store)
    tick(store, rule, None, "private_token")
    data = read(client)
    assert data["items"][0]["failed"] and "private_token" not in str(data)


def test_latest_fact_tie_uses_only_its_card_receipt(client):
    row = save(commitment={"report": "each", "to": "local:desktop"}, conditions=[
        dict(kind="person", spec={"uid": "1"}), dict(kind="context", spec={"query": "PRIVATE"}),
        dict(kind="person", spec={"uid": "2"})])
    with db.tx() as conn:
        for key, condition, batch, fact in [
            ("1", 2, "other", "same"), ("2", 0, "now", "other"),
            ("3", 0, "now", "same"), ("4", 1, "now", "same"),
        ]:
            conn.execute("""INSERT INTO intention_events
                (event_id,id,revision,condition_id,occurrence_key,evidence_ref,due_ms,status,batch_id,updated_ms)
                VALUES(?,?,1,?,?,'PRIVATE',100,'seen',?,100)""",
                         (key, row["id"], row["conditions"][condition]["condition_id"], fact, batch))
        conn.executemany("INSERT INTO commitment_reports VALUES(?,?,120)",
                         [("1", "unknown"), ("2", "partial"), ("3", "confirmed")])
    event = read(client)["items"][0]["last_event"]
    assert (event["event_id"], event["receipt"]) == ("3", "confirmed")


@pytest.mark.parametrize("receipt", ["sending", "confirmed", "unknown", "partial", "not_sent"])
def test_latest_event_only_and_no_receipt_inference(client, receipt):
    row = promise(10)
    with db.tx() as conn:
        for due in (20, 10):
            eid = intention_events.record(conn, id=row["id"], revision=1,
                                          condition_id=row["conditions"][0]["condition_id"],
                                          occurrence_key=str(due), evidence_ref="PRIVATE", due_ms=due)
            if due == 20:
                latest = eid
            else:
                conn.execute("INSERT INTO commitment_reports VALUES(?, 'confirmed', 30)", (eid,))
    db.run("UPDATE intention_events SET status='seen',disposition='none' WHERE event_id=?", (latest,))
    event = read(client)["items"][0]["last_event"]
    assert event["status"] == "seen" and event["disposition"] == "none" and event["receipt"] is None
    db.run("INSERT INTO commitment_reports VALUES(?,?,40)", (latest, receipt))
    event = read(client)["items"][0]["last_event"]
    assert event["due_ms"] == 20 and event["receipt_ms"] == 40
    assert event["receipt"] == ("unknown" if receipt == "sending" else receipt)
    assert db.scalar("SELECT status FROM commitment_reports WHERE event_id=?", (latest,)) == receipt


def test_latest_batch_shared_run_dedup_and_missing_usage(client):
    old, run = (SimpleNamespace(id=uuid4().hex) for _ in range(2))

    def batch(ctx):
        work_events.append("intention_batch", context=ctx, status="seen", details={
            "batch_id": uuid4().hex, "event_ids": [uuid4().hex, uuid4().hex], "request_id": uuid4().hex})

    def model(ctx, request, status="returned", **usage):
        work_events.append("model_request", context=ctx, status=status, text="PRIVATE",
                           details=dict(request_id=request, **usage))

    batch(old)
    model(old, uuid4().hex, input=1000)
    batch(run)
    batch(run)
    assert read(client)["usage"]["requests"] is None
    request = uuid4().hex
    for _ in range(2):
        model(run, request, input=100, cached=40, output=2)
    model(run, uuid4().hex, input=50, cached=0, output=3)
    model(old, uuid4().hex, input=1000)
    work_events.append("tool_result", context=run, status="ok")
    totals = read(client)["usage"]
    assert totals["scope"] == "shared_run"
    assert (totals["requests"], totals["failed"], totals["input"], totals["cached"], totals["output"]) == (
        2, 0, 150, 40, 5)
    model(run, uuid4().hex, status="failed", input=7, cached=9)
    totals = read(client)["usage"]
    assert totals["requests"] == 3 and totals["failed"] == 1 and totals["input"] == 157
    assert totals["cached"] is None and totals["output"] is None
    db.run("UPDATE work_events SET ts_ms=1")
    assert read(client)["usage"] is None
