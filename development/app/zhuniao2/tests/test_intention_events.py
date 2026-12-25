"""仅用临时库和合成时钟验证意向事件的领取、提交与处置。"""
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest

from zhuniao import db, intentions


@pytest.fixture
def events(zb_db):
    from zhuniao import intention_events
    return intention_events


def make(*conditions):
    return intentions.save({"title": "考试", "body": "想看看结果", "conditions": list(conditions)},
                           expected_revision=0, source="fixture")


def edit(row, **changes):
    return intentions.save({"id": row["id"], **changes}, expected_revision=row["revision"], source="fixture")


def clock(at, **spec):
    return {"kind": "time", "spec": spec, "next_due_ms": at}


def add(events, row, key, *, scope="", index=0):
    with db.tx() as conn:
        return events.record(conn, id=row["id"], revision=row["revision"],
                             condition_id=row["conditions"][index]["condition_id"],
                             occurrence_key=key, evidence_ref="ref:" + key, due_ms=100, scope=scope)


def rows():
    return db.rows("SELECT * FROM intention_events ORDER BY due_ms,event_id")


def test_routine_clock_collects_and_extends_only_its_scope(events, monkeypatch):
    ordinary = make(clock(10, interval_ms=10))
    memory = make(clock(10, interval_ms=10))
    links = make(clock(10, interval_ms=10))
    monkeypatch.setattr(intentions, "ROUTINE_IDS",
                        {memory["id"]: "memory", links["id"]: "associations"}, raising=False)
    assert events.collect_due(10) == 1
    assert intentions.get(memory["id"])["conditions"][0]["next_due_ms"] == 10
    assert events.collect_due(20, routines=True) == 2
    assert intentions.get(ordinary["id"])["conditions"][0]["next_due_ms"] == 20
    assert events.collect_due(50, routines=True) == 0
    assert events.ROUTINE_SCOPE == "routine:daily"
    batch = events.claim_batch(50)
    assert [e["id"] for e in events.items(batch)] == [ordinary["id"]]
    pending = events.items(events.claim_batch(50, scope=events.ROUTINE_SCOPE))
    assert len(pending) == 2 and {e["id"] for e in pending} == {memory["id"], links["id"]}
    assert all(json.loads(e["evidence_ref"])["count"] == 5 for e in pending)


def test_clock_does_not_extend_pending_range_across_scopes(events, monkeypatch):
    row = make(clock(10, interval_ms=10))
    assert events.collect_due(10) == 1
    previous, = rows()
    # 模拟同一条件在普通范围已留下待看记录；即使时点相邻也不能串批。
    monkeypatch.setattr(intentions, "ROUTINE_IDS", {row["id"]: "memory"})
    assert events.collect_due(20, routines=True) == 1
    assert events.collect_due(30, routines=True) == 0
    old, routine = rows()
    assert old == previous
    assert routine["scope"] == events.ROUTINE_SCOPE and routine["due_ms"] == 20
    assert json.loads(routine["evidence_ref"])["count"] == 2


def test_claim_only_ids_filters_before_limit_and_keeps_facts_together(events):
    first = make(clock(10))
    later = make(clock(20), clock(20), clock(30))
    assert events.collect_due(30) == 4
    assert not events.claim_batch(30, only_ids=[])
    assert not events.claim_batch(19, only_ids=[later["id"]])
    batch = events.claim_batch(30, only_ids=[later["id"]], limit=1)
    picked = events.items(batch)
    assert len(picked) == 2 and all(e["id"] == later["id"] and e["due_ms"] == 20 for e in picked)
    assert [e["id"] for e in events.items(events.claim_batch(30))] == [first["id"], later["id"]]


def test_recovery_never_takes_over_the_other_clock(events):
    scope = "routine:daily"
    a, b, c = (make(clock(500)) for _ in range(3))
    add(events, a, "memory", scope=scope)
    add(events, b, "associations", scope=scope)
    add(events, c, "chat", scope="group:8")
    memory = events.claim_batch(100, scope=scope, only_ids={a["id"]})
    claimed, = events.items(memory)
    assert claimed["id"] == a["id"] and events.begin(memory, [claimed["event_id"]], "submitted")
    other = events.claim_batch(100, scope=scope, only_ids=[b["id"]])
    chat = events.claim_batch(100, scope="group:8")
    events.recover()
    assert events.items(memory) and events.items(other) and not events.items(chat)
    chat = events.claim_batch(100, scope="group:8")
    events.recover(routines=True)
    events.recover(routines=True)
    assert events.items(chat) and not events.items(memory) and not events.items(other)
    assert {r["id"]: r["status"] for r in rows()} == {
        a["id"]: "unknown", b["id"]: "pending", c["id"]: "claimed"}
    assert not events.claim_batch(100, scope=scope, only_ids=[a["id"]])
    assert events.claim_batch(100, scope=scope, only_ids=[b["id"]])


def test_clock_reschedule_catchup_and_coverage(events):
    a = make(clock(1400))
    b = edit(a, conditions=[dict(a["conditions"][0], next_due_ms=1600)])
    assert events.collect_due(1400) == 0
    assert not events.claim_batch(1400)
    assert events.collect_due(1600) == 1
    assert rows()[0]["revision"] == b["revision"]
    assert intentions.get(a["id"])["conditions"][0]["next_due_ms"] is None
    c = make(clock(2000, interval_ms=100), dict(kind="absence", spec={"key": "成绩"}, next_due_ms=2300))
    assert events.collect_due(2450) == 2
    assert events.collect_due(2450) == 0
    batch = events.claim_batch(2450)
    one, repeated, missed = events.items(batch)
    assert [e["due_ms"] for e in (one, repeated, missed)] == [1600, 2000, 2300]
    summary = json.loads(repeated["evidence_ref"])
    assert (summary["first_ms"], summary["last_ms"], summary["count"]) == (2000, 2400, 5)
    assert intentions.get(c["id"])["conditions"][0]["next_due_ms"] == 2500
    assert json.loads(missed["evidence_ref"])["coverage"] == "unknown"
    assert missed["kind"] == "absence" and not events.claim_batch(2450)


@pytest.mark.parametrize("invalid", [0, -1, 1.1, True, 2**63, None])
def test_invalid_intervals_never_enter_queue(zb_db, invalid):
    with pytest.raises(ValueError):
        make(clock(10, interval_ms=invalid))


def test_overflow_and_bad_legacy_period_do_not_block_another_condition(events):
    a = make(clock(2**63-2, interval_ms=100), clock(500))
    db.run("UPDATE intention_conditions SET spec=? WHERE id=? AND position=1",
           ('{"interval_ms":0}', a["id"]))
    make(clock(550))
    assert events.collect_due(550) >= 1
    assert events.collect_due(2**63-1) == 1
    assert events.collect_due(2**63-1) == 0
    assert intentions.get(a["id"])["conditions"][0]["next_due_ms"] is None


def test_scope_dedupe_and_reliable_transition_key(events):
    a = make(dict(kind="event", spec={"key": "version"}), dict(kind="context", spec={"query": "版本"}))
    assert add(events, a, "v:1")
    assert not add(events, a, "v:1")
    assert add(events, a, "v:2")
    assert add(events, a, "v:1", index=1, scope="group:8")
    assert not events.claim_batch(99)
    assert not events.claim_batch(100, scope="private:8")
    assert len(events.items(events.claim_batch(100))) == 2
    assert len(events.items(events.claim_batch(100, scope="group:8"))) == 1
    assert not events.items("")


def test_batch_limit_counts_facts_not_their_matching_conditions(events):
    make(*[clock(100) for _ in range(49)])
    make(clock(200))
    assert events.collect_due(200) == 50
    first = events.claim_batch(100)
    group = events.items(first)
    assert len(group) == 49 and len({r["occurrence_key"] for r in group}) == 1
    assert not events.claim_batch(100)
    assert events.begin(first, [r["event_id"] for r in group], "one-request")
    events.finish(first, "seen")
    assert len(events.items(events.claim_batch(200))) == 1


def test_busy_clock_extends_only_contiguous_pending_ticks(events):
    row = make(clock(100, interval_ms=10))
    for now in range(100, 600, 10):
        events.collect_due(now)
    pending, = rows()
    assert pending["due_ms"] == 100 and pending["occurrence_key"] == "time:100"
    summary = json.loads(pending["evidence_ref"])
    assert (summary["first_ms"], summary["last_ms"], summary["count"]) == (100, 590, 50)
    assert intentions.get(row["id"])["conditions"][0]["next_due_ms"] == 600
    # 在领、已提交的事实不动；只扩充最后一条待看范围。
    batch = events.claim_batch(590)
    events.collect_due(600)
    assert events.begin(batch, [pending["event_id"]], "current")
    events.collect_due(650)
    events.finish(batch, "seen")
    events.collect_due(660)
    seen, following = rows()
    assert seen["status"] == "seen" and seen["evidence_ref"] == pending["evidence_ref"]
    assert following["occurrence_key"] == "time:600"
    summary = json.loads(following["evidence_ref"])
    assert (summary["first_ms"], summary["last_ms"], summary["count"]) == (600, 660, 7)


def test_text_change_invalidates_claim_not_evidence_or_seen_state(events):
    a = make(dict(kind="event", spec={"key": "version"}))
    event_id = add(events, a, "v:1")
    stale = events.claim_batch(100)
    b = edit(a, title="查询版本")
    assert not events.items(stale)
    assert not events.begin(stale, [event_id], "old")
    assert not add(events, a, "v:2")
    assert not add(events, b, "v:1")
    batch = events.claim_batch(100)
    visible, = events.items(batch)
    assert visible["title"] == "查询版本" and visible["revision"] == 2
    assert events.begin(batch, [visible["event_id"]], "request-1")
    assert not events.begin(batch, [visible["event_id"]], "request-2")
    events.finish(batch, "seen")
    c = edit(b, title="新标题")
    assert not add(events, c, "v:1")
    assert not events.claim_batch(100)
    assert rows()[0]["status"] == "seen" and rows()[0]["request_id"] == "request-1"


def test_cancel_or_change_condition_and_reopen_never_replays(events):
    a = make(clock(10), clock(20))
    events.collect_due(20)
    b = edit(a, conditions=[dict(a["conditions"][0], next_due_ms=200), a["conditions"][1]])
    first, second = rows()
    assert first["status"] == "invalid"
    assert second["status"] == "pending" and second["revision"] == b["revision"]
    batch = events.claim_batch(20)
    c = edit(b, state="paused")
    assert not events.begin(batch, [second["event_id"]], "stale")
    assert not events.claim_batch(20)
    edit(c, state="active")
    assert not events.collect_due(20)
    assert not events.claim_batch(20)
    assert events.collect_due(200) == 1


def test_stale_after_claim_makes_entire_unsubmitted_request_rebuild(events):
    a, b = make(clock(1)), make(clock(1))
    events.collect_due(1)
    batch = events.claim_batch(1)
    ids = [r["event_id"] for r in events.items(batch)]
    edit(b, state="closed")
    assert not events.begin(batch, ids, "stale")
    assert not events.items(batch)
    current, = events.items(events.claim_batch(1))
    assert current["id"] == a["id"]


def test_8_due_6_sent_only_presented_are_seen(events):
    for n in range(8):
        make(clock(10+n))
    assert events.collect_due(100) == 8
    batch = events.claim_batch(100)
    visible = events.items(batch)
    assert len(visible) == 8
    assert events.begin(batch, [row["event_id"] for row in visible[:6]], "req")
    assert [row["status"] for row in rows()] == ["claimed"] * 6 + ["pending"] * 2
    events.finish(batch, "seen")
    events.release(batch)
    assert [row["status"] for row in rows()] == ["seen"] * 6 + ["pending"] * 2
    assert all(not r["disposition"] for r in rows())
    assert events.disposition(batch, visible[6]["id"], 1, "none") == 0
    assert events.disposition(batch, visible[0]["id"], 1, "none") == 1
    assert rows()[0]["disposition"] == "none"
    assert intentions.get(visible[0]["id"])["state"] == "active"
    assert len(events.items(events.claim_batch(100))) == 2


def test_restart_and_cancel_separate_unsubmitted_and_unknown(events):
    make(clock(1), clock(2), clock(3))
    events.collect_due(10)
    a = events.claim_batch(10, limit=1)
    b = events.claim_batch(10, limit=1)
    c = events.claim_batch(10, limit=1)
    assert events.begin(a, [events.items(a)[0]["event_id"]], "req")
    assert events.begin(b, [events.items(b)[0]["event_id"]], "req2")
    events.release(b)
    assert c
    events.recover()
    events.recover()
    assert [r["status"] for r in rows()] == ["unknown", "unknown", "pending"]
    d = events.claim_batch(10)
    assert events.begin(d, [events.items(d)[0]["event_id"]], "not-sent")
    events.finish(d, "pending")
    assert rows()[-1]["status"] == "pending" and rows()[-1]["submitted_ms"] is None
    assert len(events.items(events.claim_batch(10))) == 1


def test_reply_after_close_only_settles_its_own_history(events):
    a = make(clock(1))
    events.collect_due(1)
    batch = events.claim_batch(1)
    assert events.begin(batch, [events.items(batch)[0]["event_id"]], "req")
    b = edit(a, state="closed")
    events.finish(batch, "seen")
    assert intentions.get(a["id"]) == b
    assert rows()[0]["revision"] == 1 and rows()[0]["status"] == "seen"
    assert not events.claim_batch(1)


@pytest.mark.parametrize("changed", [False, True])
def test_definitely_unsent_can_cross_only_uninterrupted_text_edits(events, changed):
    a = make(clock(1))
    events.collect_due(1)
    batch = events.claim_batch(1)
    assert events.begin(batch, [events.items(batch)[0]["event_id"]], "attempt")
    b = edit(a, title="中间版本", state="paused" if changed else "active")
    edit(b, title="最终标题", state="active")
    events.finish(batch, "pending")
    if changed:
        assert not events.claim_batch(1)
    else:
        current, = events.items(events.claim_batch(1))
        assert current["revision"] == 3 and current["title"] == "最终标题"


def test_concurrent_clock_and_claim_and_atomic_edit(events):
    a = make(clock(1))
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sum(pool.map(events.collect_due, (10, 10))) == 1
        batch, = filter(bool, pool.map(events.claim_batch, (10, 10)))
    db.run("""CREATE TRIGGER fail_transfer BEFORE UPDATE ON intention_events
              BEGIN SELECT RAISE(ABORT,'transfer failed'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="transfer failed"):
        edit(a, title="不能提交")
    assert intentions.get(a["id"])["revision"] == 1
    assert events.items(batch)[0]["title"] == a["title"]
