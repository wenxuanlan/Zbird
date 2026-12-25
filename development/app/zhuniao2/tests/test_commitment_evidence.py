"""临时库中的意向版本、同批事件和合成反馈回执，不调用发送工具。"""
import pytest

from zhuniao import autonomy_evidence, db, intention_events, intentions


@pytest.fixture
def intention(zb_db):
    return intentions.save(dict(
        body="合成正文", commitment={"report": "each", "to": "local:desktop"},
        conditions=[dict(kind="event", spec={"key": key}) for key in ("first", "second")],
    ), expected_revision=0, source="fixture")


def present(row):
    # 两个条件命中同一事实、同一请求，回执仍然只属于实际关联的 event_id。
    with db.tx() as conn:
        ids = [intention_events.record(
            conn, id=row["id"], revision=row["revision"], condition_id=condition["condition_id"],
            occurrence_key=f"sample:{row['revision']}", evidence_ref="合成材料", due_ms=100,
        ) for condition in row["conditions"]]
    batch = intention_events.claim_batch(100)
    assert intention_events.begin(batch, ids, "a" * 32)
    intention_events.finish(batch, "seen")
    return sorted(ids)


def test_report_stays_with_exact_event_and_version(intention):
    key = intention["id"]
    first, sibling = present(intention)
    before = autonomy_evidence.read(key, 1)["events"]
    assert all("report_status" not in e and "report_ms" not in e for e in before)
    db.run("INSERT INTO commitment_reports(event_id,status,updated_ms) VALUES(?,'confirmed',1234)", (first,))
    updated = intentions.save(dict(id=key, body="改写合成正文"), expected_revision=1, source="fixture")
    current, other = present(updated)
    db.run("INSERT INTO commitment_reports(event_id,status,updated_ms) VALUES(?,'partial',5678)", (current,))

    old = autonomy_evidence.read(key, 1)
    assert old["events"] == [dict(e, report_status="confirmed", report_ms=1234)
                             if e["event_id"] == first else e for e in before]
    assert {e["event_id"] for e in old["events"]} == {first, sibling}
    assert all(e["shared_count"] == 2 for e in old["events"])
    latest = autonomy_evidence.read(key, None)
    events = {e["event_id"]: e for e in latest["events"]}
    assert set(events) == {current, other}
    assert events[current]["report_status"] == "partial" and events[current]["report_ms"] == 5678
    assert "report_status" not in events[other] and "report_ms" not in events[other]
    for private in ("合成正文", "合成材料", "local:desktop"):
        assert private not in str((old, latest))


@pytest.mark.parametrize("stored,expected", [
    ("sending", "unknown"), ("unknown", "unknown"), ("not_sent", "not_sent"),
])
def test_receipt_is_distinct_from_seen_and_does_not_change_the_ledger(intention, stored, expected):
    event_id, _ = present(intention)
    db.run("INSERT INTO commitment_reports(event_id,status,updated_ms) VALUES(?,?,200)", (event_id, stored))
    rows = autonomy_evidence.read(intention["id"], 1)["events"]
    event = next(e for e in rows if e["event_id"] == event_id)
    assert event["status"] == "seen" and event["disposition"] == ""
    assert event["report_status"] == expected and event["report_ms"] == 200
    assert db.scalar("SELECT status FROM commitment_reports WHERE event_id=?", (event_id,)) == stored
