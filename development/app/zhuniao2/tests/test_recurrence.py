"""临时库和合成时钟：日历只给一次待看的机会，不替竹鸟作决定。"""
import json
import time
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from zhuniao import db, intention_events as events, intentions


def ms(iso):
    elapsed = datetime.fromisoformat(iso) - datetime.fromisoformat("1970-01-01T00:00Z")
    return elapsed // timedelta(milliseconds=1)


def schedule(at, repeat="daily", zone="America/New_York"):
    spec = dict(at=at, repeat=repeat, zone=zone)
    return intentions.save(dict(body="想再看看", conditions=[dict(kind="time", spec=spec)]),
                           expected_revision=0, source="fixture")


def cursor(row):
    return intentions.get(row["id"])["conditions"][0]["next_due_ms"]


def records():
    return db.rows("SELECT * FROM intention_events ORDER BY due_ms")


def test_local_month_end_uses_schedule_clock_in_both_directions(zb_db, monkeypatch):
    from zhuniao import schedule as scheduler

    monkeypatch.setattr(scheduler.time, "localtime", time.gmtime)
    at = "2024-02-29T23:00:00.789Z"
    row = schedule(at, "month_end", "local")
    assert events.collect_due(ms("2024-04-30T23:00:00.788Z")) == 1
    assert cursor(row) == ms("2024-04-30T23:00:00.789Z")
    assert json.loads(records()[0]["evidence_ref"])["count"] == 2
    with pytest.raises(ValueError):
        schedule("2024-02-28T23:00Z", "month_end", "local")


@pytest.mark.parametrize("at,second,third", [
    ("2024-03-09T14:00Z", "2024-03-10T13:00Z", "2024-03-11T13:00Z"),
    ("2024-03-09T07:30Z", "2024-03-10T07:30Z", "2024-03-11T06:30Z"),
    ("2024-11-02T05:30Z", "2024-11-03T05:30Z", "2024-11-04T06:30Z"),
    ("2024-11-03T01:30-05:00", "2024-11-04T06:30Z", "2024-11-05T06:30Z"),
])
def test_local_wall_clock_rechecks_dst_without_changing_machine_timezone(monkeypatch, at, second, third):
    from zhuniao import recurrence

    zone = ZoneInfo("America/New_York")
    epoch = datetime(1970, 1, 1, tzinfo=UTC)
    monkeypatch.setattr(time, "localtime", lambda s: (epoch + timedelta(seconds=s)).astimezone(zone).timetuple())
    spec = dict(at=at, repeat="daily", zone="local")
    assert recurrence.due_range(spec, ms(at), ms(at))["next_due_ms"] == ms(second)
    result = recurrence.due_range(spec, ms(at), ms(third) - 1)
    assert (result["count"], result["last_ms"], result["next_due_ms"]) == (2, ms(second), ms(third))


def test_local_platform_limit_does_not_shorten_valid_calendar_or_loop(monkeypatch):
    from zhuniao import recurrence

    probes = []

    def bounded(seconds):
        probes.append(seconds)
        if not 0 <= seconds < 2**31:
            raise OSError("platform time limit")
        return time.gmtime(seconds)

    monkeypatch.setattr(time, "localtime", bounded)
    spec = dict(at="1970-01-01T00:00Z", repeat="daily", zone="local")
    result = recurrence.due_range(spec, 0, 2**63 - 1)
    assert result["last_ms"] == ms("2038-01-19T00:00Z")
    assert result["count"] == 24856 and result["next_due_ms"] is None
    assert len(probes) < 300


def test_calendar_validation_only_reserves_repeat_and_zone():
    from zhuniao import recurrence

    for kind in intentions.CONDITION_KINDS:
        assert recurrence.validate(kind, {"tz": "展示", "interval_ms": 50}) is None
    spec = dict(at="2024-02-28T16:10Z", repeat="month_end", zone="Asia/Shanghai")
    assert recurrence.validate("time", spec) is None  # 当地已是闰年二月末
    for kind in ("absence", "event", "person", "context"):
        with pytest.raises(ValueError):
            recurrence.validate(kind, spec)
    for invalid in (
        {"repeat": "daily"}, {"zone": "UTC"}, {"zone": "UTC", "repeat": "weekly"},
        {"at": spec["at"], "repeat": "daily"}, {"at": spec["at"], "zone": "UTC"},
        dict(spec, interval_ms=None), dict(spec, interval_ms=10), dict(spec, repeat="yearly"),
        dict(spec, repeat=[]), dict(spec, repeat=None), dict(spec, zone=None),
        dict(spec, zone="No/Such_Zone"), dict(spec, zone="../UTC"), dict(spec, zone="UTC"),
        dict(spec, at=None), dict(spec, at="2024-02-29T00:10"), dict(spec, at="not a date"),
        dict(spec, at="9999-12-31T23:00Z"),
    ):
        with pytest.raises(ValueError):
            recurrence.validate("time", invalid)


@pytest.mark.parametrize("change", [{"repeat": "weekly"}, {"zone": "Asia/Shanghai"}])
def test_save_rejects_mixed_rules_and_retires_pending_evidence_on_rule_change(zb_db, change):
    row = schedule("2024-05-01T00:00Z")
    assert events.collect_due(cursor(row)) == 1
    condition, = intentions.get(row["id"])["conditions"]

    def edit(**fields):
        new = dict(condition, spec={**condition["spec"], **fields})
        return intentions.save(dict(id=row["id"], conditions=[new]), expected_revision=1, source="fixture")

    with pytest.raises(ValueError):
        edit(interval_ms=1000)
    assert records()[0]["status"] == "pending"
    edit(**change)
    assert records()[0]["status"] == "invalid"


@pytest.mark.parametrize("at,repeat,zone,second,third", [
    ("2024-01-31T09:00Z", "monthly", "UTC", "2024-02-29T09:00Z", "2024-03-31T09:00Z"),
    ("2025-01-30T09:00Z", "monthly", "UTC", "2025-02-28T09:00Z", "2025-03-30T09:00Z"),
    ("2024-02-28T16:10Z", "month_end", "Asia/Shanghai", "2024-03-30T16:10Z", "2024-04-29T16:10Z"),
    ("2024-03-03T14:00Z", "weekly", "America/New_York", "2024-03-10T13:00Z", "2024-03-17T13:00Z"),
    # 春季不存在的 02:30 顺延到 03:30，次日仍是 02:30；秋季重复的 01:30 只取第一次。
    ("2024-03-09T07:30Z", "daily", "America/New_York", "2024-03-10T07:30Z", "2024-03-11T06:30Z"),
    ("2024-11-02T05:30Z", "daily", "America/New_York", "2024-11-03T05:30Z", "2024-11-04T06:30Z"),
    ("2024-11-03T01:30-05:00", "daily", "America/New_York", "2024-11-04T06:30Z", "2024-11-05T06:30Z"),
])
def test_civil_anchor_survives_short_months_gaps_and_folds(zb_db, at, repeat, zone, second, third):
    row = schedule(at, repeat, zone)
    assert events.collect_due(ms(at) - 1) == 0
    assert events.collect_due(ms(at)) == 1
    assert cursor(row) == ms(second)
    assert events.collect_due(ms(third) - 1) == 0  # 忙碌中仅延长原机会
    assert cursor(row) == ms(third)
    event, = records()
    evidence = json.loads(event["evidence_ref"])
    assert (evidence["first_ms"], evidence["last_ms"], evidence["count"]) == (ms(at), ms(second), 2)
    assert (evidence["repeat"], evidence["zone"]) == (repeat, zone)
    assert "interval_ms" not in evidence


def test_offline_restart_text_edit_and_submission_keep_opportunities_distinct(zb_db):
    at = "2024-03-08T14:00:00.123Z"
    row = schedule(at)
    now = ms("2024-03-11T13:00:00.123Z")
    assert events.collect_due(now) == 1
    event, = events.items(events.claim_batch(now))
    evidence = json.loads(event["evidence_ref"])
    assert (evidence["first_ms"], evidence["last_ms"], evidence["count"]) == (ms(at), now, 4)
    events.recover()
    assert events.collect_due(now) == 0
    intentions.save(dict(id=row["id"], body="补记", conditions=row["conditions"]),
                    expected_revision=1, source="fixture")
    tomorrow = ms("2024-03-12T13:00:00.123Z")
    assert cursor(row) == tomorrow
    assert events.collect_due(tomorrow) == 0
    batch = events.claim_batch(tomorrow)
    pending, = events.items(batch)
    assert pending["event_id"] == event["event_id"] and pending["revision"] == 2
    assert json.loads(pending["evidence_ref"])["count"] == 5
    assert events.begin(batch, [event["event_id"]], "synthetic")
    later = ms("2024-03-14T13:00:00.123Z")
    assert events.collect_due(later) == 1
    events.recover()
    assert events.collect_due(later) == 0
    old, new = records()
    assert old["status"] == "unknown" and old["evidence_ref"] == pending["evidence_ref"]
    assert new["status"] == "pending" and new["disposition"] == ""
    assert new["due_ms"] == ms("2024-03-13T13:00:00.123Z")
    assert json.loads(new["evidence_ref"])["count"] == 2


@pytest.mark.parametrize("now", [2**63 - 1, 2**63])
def test_exhausted_calendar_stops_even_at_sqlite_limit(zb_db, now):
    row = schedule("1970-01-01T00:00Z", zone="UTC")
    assert events.collect_due(-(2**63) - 1) == 0
    assert events.collect_due(now) == 1
    assert events.collect_due(now) == 0
    assert cursor(row) is None
    event, = records()
    evidence = json.loads(event["evidence_ref"])
    assert (evidence["last_ms"], evidence["count"]) == (ms("9999-12-31T00:00Z"), 2932897)


def test_bad_legacy_fields_cannot_stop_the_clock_or_override_interval(zb_db):
    row = intentions.save(dict(body="旧记录", conditions=[
        dict(kind="time", next_due_ms=10), dict(kind="time", next_due_ms=20),
        dict(kind="time", next_due_ms=30), dict(kind="time", next_due_ms=40),
        dict(kind="absence", next_due_ms=50, spec={"key": "未见", "interval_ms": 10}),
    ]), expected_revision=0, source="fixture")
    for index, raw in enumerate((
        '{"at":"1970-01-01T00:00Z","repeat":"daily","zone":"Unknown/Zone"}',
        '[]', 'broken', '{"repeat":"daily","zone":"UTC","interval_ms":10}',
    )):
        db.run("UPDATE intention_conditions SET spec=? WHERE id=? AND position=?", (raw, row["id"], index))
    events.collect_due(60)
    assert events.collect_due(60) == 0
    due = db.rows("SELECT next_due_ms FROM intention_conditions ORDER BY position")
    assert [r["next_due_ms"] for r in due] == [None, None, None, 70, 70]
    summaries = {r["due_ms"]: json.loads(r["evidence_ref"]) for r in records()}
    assert summaries[40]["count"] == 3 and summaries[50]["coverage"] == "unknown"


def test_invalid_old_counts_do_not_overwrite_evidence_or_block_next_tick(zb_db):
    intentions.save(dict(body="旧截止", conditions=[
        dict(kind="absence", next_due_ms=10, spec={"key": "检查", "interval_ms": 10}),
    ]), expected_revision=0, source="fixture")
    assert events.collect_due(10) == 1
    old = json.loads(records()[0]["evidence_ref"])
    old["failed"] = "unknown"
    db.run("UPDATE intention_events SET evidence_ref=?", (json.dumps(old),))
    assert events.collect_due(20) == 1
    previous, current = records()
    assert json.loads(previous["evidence_ref"]) == old and current["due_ms"] == 20


@pytest.mark.parametrize("old,new,day", [
    ("daily", "weekly", "08"), ("weekly", "daily", "02"), ("daily", "monthly", "01"),
])
def test_change_calendar_with_same_anchor_after_first_tick(zb_db, old, new, day):
    row = schedule("2027-01-01T09:00Z", old, "UTC")
    assert events.collect_due(cursor(row)) == 1
    cond, = intentions.get(row["id"])["conditions"]
    cond["spec"]["repeat"] = new
    intentions.save(dict(id=row["id"], conditions=[cond]), expected_revision=1, source="fixture")
    month = "02" if new == "monthly" else "01"
    assert cursor(row) == ms(f"2027-{month}-{day}T09:00Z")
    assert events.collect_due(cursor(row)) == 1
    assert len(records()) == 2
