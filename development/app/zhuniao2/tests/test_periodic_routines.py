"""内置周期事务：临时库、真实主会话、合成模型，不使用外部服务。"""
import json

import pytest

from zhuniao import (autonomy_state, config, daily_impressions as daily, db, intention_events as events,
                     intentions, message_provenance as mp, schedule, study)
from test_daily_impressions_runtime import NOW, PAGE, material, message, reply, runtime, study_model


@pytest.fixture
def clock(zb_db, monkeypatch):
    from zhuniao import routines
    config.set_config(config.get_config().with_overrides(
        worker_enabled=True, learn_enabled=True, impression_study_hour=0, intention_wake_enabled=False))
    ticks = [NOW]
    for module in (schedule, daily, intentions):
        monkeypatch.setattr(module, "now_ms", lambda: ticks[0])
    return ticks


def rows():
    return {r["routine"]: r for r in intentions.listing()["items"] if r.get("routine")}


def edit(topic, **record):
    r = rows()[topic]
    return intentions.save(dict(record, id=r["id"]), expected_revision=r["revision"], source="test")


def test_seed_is_not_a_title_match_or_a_second_wakeup(clock):
    from zhuniao import routines
    normal = intentions.save({"body": "联想词整理", "conditions": [{"kind": "time", "next_due_ms": NOW}]},
                              expected_revision=0, source="test")
    for _ in range(2):
        routines.ensure(NOW, 0)
    assert intentions.listing()["total"] == 3 and set(rows()) == {"memory", "associations"}
    assert events.collect_due(NOW) == 1
    assert [i["id"] for i in events.items(events.claim_batch(NOW))] == [normal["id"]]
    assert events.collect_due(NOW, routines=True) == 2
    assert not events.claim_batch(NOW)
    assert events.collect_due(NOW + 3*daily.DAY_MS, routines=True) == 0
    assert all(json.loads(r["evidence_ref"])["count"] == 4 for r in db.rows(
        "SELECT evidence_ref FROM intention_events WHERE status='pending'"))
    edit("associations", state="paused")
    edit("memory", state="closed")
    routines.ensure(NOW, 2)
    assert rows()["associations"]["state"] == "paused" and rows()["memory"]["state"] == "closed"
    assert not events.claim_batch(NOW, scope=events.ROUTINE_SCOPE)
    for bad in (dict(conditions=[]), dict(commitment={"report":"each","to":""})):
        with pytest.raises(ValueError):
            edit("memory", **bad)


def test_upgrade_does_not_repeat_today_or_replace_custom_schedule(clock):
    from zhuniao import routines
    db.meta_set(schedule.KEY_IMPRESSION_ATTEMPT_DAY, schedule._local_day(NOW))
    db.meta_set(schedule.KEY_IMPRESSION_SUCCESS_MS, str(NOW - 200))
    routines.ensure(NOW, 0)
    assert events.collect_due(NOW, routines=True) == 0
    a = edit("associations", conditions=[dict(kind="time", spec={
        "at":"2027-02-01T10:00:00+08:00", "repeat":"weekly", "zone":"Asia/Shanghai"})])
    routines.ensure(NOW, 16)
    assert rows()["associations"]["conditions"] == a["conditions"]
    assert rows()["memory"]["conditions"][0]["spec"]["repeat"] == "daily"
    status = {r["routine"]: r for r in study.report()["routines"]}
    assert status["memory"]["last_success_ms"] == NOW - 200
    assert status["associations"]["last_success_ms"] is None  # 不冒领旧人物整理的完成事实


def test_joint_run_uses_one_page_and_one_request_per_step(clock, runtime):
    with mp.existing_writer(db.db_path()) as conn:
        mid = message(conn, 1901, NOW - 1)
    pages = []
    seen = []
    def model(messages, **kw):
        seen.append(str(messages))
        if len(seen) == 1:
            return reply(calls=[(PAGE, {})])
        if len(seen) == 2:
            pages.extend(r["id"] for r in material(messages)["消息"])
            return reply(calls=[("association_words", dict(action="save", kind="memory_index", term="风铃册",
                aliases=[], explanation="花历的昵称", recall_query="花历", expected_revision=0))])
        return reply("已看。")
    runtime.model = study_model(model, "association_words")
    outcome = schedule.do_daily_impressions()
    assert outcome["status"] == "completed", (outcome, runtime.results)
    assert runtime.counter == 1 and pages == [mid]
    events_seen = db.rows("SELECT id,request_id FROM intention_events WHERE status='seen'")
    assert len(events_seen) == 2 and len({r["request_id"] for r in events_seen}) == 1
    report = {r["routine"]: r for r in study.report()["routines"]}
    assert report["associations"]["last"]["changes"] == 1
    assert report["memory"]["last"]["changes"] == 0
    assert all(r["last"]["shared"] and r["last_success_ms"] == NOW for r in report.values())
    assert schedule.do_daily_impressions()["status"] == "already_attempted"
    assert runtime.counter == 1


def test_pause_is_independent_and_skip_is_not_completion(clock, runtime):
    from zhuniao import routines
    routines.ensure(NOW, 0)
    edit("memory", state="paused")
    runtime.model = lambda *a, **k: reply("今天先不了。")
    assert schedule.do_daily_impressions()["status"] == "skipped"
    assert not db.meta_get(schedule.KEY_IMPRESSION_SUCCESS_MS)
    state = {r["routine"]: r for r in study.report()["routines"]}
    assert not state["memory"].get("last") and state["associations"]["last"]["status"] == "skipped"
    assert not any(r["last_success_ms"] for r in state.values())
    clock[0] += daily.DAY_MS
    autonomy_state.update(still=True)
    assert not schedule.do_daily_impressions()["ok"]
    autonomy_state.update(still=False)
    config.patch_config({"learn_enabled": False}, persist=False)
    assert schedule.do_daily_impressions()["status"] == "disabled"
    assert runtime.counter == 1


def test_restart_and_busy_preserve_pending_opportunity(clock, runtime, monkeypatch):
    from zhuniao import routines
    routines.ensure(NOW, 0)
    monkeypatch.setattr(runtime, "activity_available", lambda: False, raising=False)
    assert schedule.do_daily_impressions()["status"] == "busy"
    assert not runtime.counter
    batch = events.claim_batch(NOW, scope=events.ROUTINE_SCOPE)
    assert batch
    events.recover()
    assert len(events.items(batch)) == 2
    assert events.begin(batch, [item["event_id"] for item in events.items(batch)], "request")
    routines.recover()
    assert not events.claim_batch(NOW, scope=events.ROUTINE_SCOPE)
    assert {r["status"] for r in db.rows("SELECT status FROM intention_events")} == {"unknown"}


def test_without_submitted_page_cannot_complete(clock, monkeypatch):
    monkeypatch.setattr(daily, "run", lambda **kw: dict(ok=True, until_ms=NOW))
    assert schedule.do_daily_impressions()["status"] == "failed"
    assert not db.meta_get(schedule.KEY_IMPRESSION_SUCCESS_MS)
    assert not schedule.do_daily_impressions()["ok"]


def test_failure_after_submission_is_unknown_not_a_retry(clock, runtime):
    def fail(*a, **kw):
        raise RuntimeError("offline transport interruption")
    runtime.model = fail
    assert schedule.do_daily_impressions()["status"] == "unknown"
    assert schedule.do_daily_impressions()["status"] == "already_attempted"
    assert runtime.counter == 1
    assert {r["last"]["status"] for r in study.report()["routines"]} == {"unknown"}


def test_busy_at_registration_returns_the_opportunity(clock, runtime, monkeypatch):
    from zhuniao import main_runtime
    def busy(*a, **kw):
        raise main_runtime.ContextBusy("occupied")
    with monkeypatch.context() as patch:
        patch.setattr(runtime, "submit_wait_sync", busy)
        assert schedule.do_daily_impressions()["status"] == "busy"
    assert not db.meta_get(schedule.KEY_IMPRESSION_ATTEMPT_DAY)
    assert not db.rows("SELECT * FROM routine_runs")
    runtime.model = lambda *a, **kw: reply("先不看。")
    assert schedule.do_daily_impressions()["status"] == "skipped"
    assert runtime.counter == 1


def test_joint_read_can_visit_recent_then_return_to_unfinished_tail(clock, runtime, monkeypatch):
    from catalog_helpers import schemas_by_name
    from zhuniao import routines
    monkeypatch.setattr(daily, "now_ms", lambda: clock[0])
    with mp.existing_writer(db.db_path()) as conn:
        old = message(conn, 1990, NOW - 1, text="A"*400 + "未读结尾")

    def read_once(**args):
        shown = []
        def model(messages, **kw):
            schema = schemas_by_name(kw["tools"])[PAGE]["function"]["parameters"]
            assert set(schema["properties"]["window"]["enum"]) == {"resume", "recent"}
            if not shown:
                shown.append(None)
                return reply(calls=[(PAGE, args)])
            shown.extend((r["id"], r["text"]) for r in material(messages)["消息"])
            return reply("看到了。")
        runtime.model = study_model(model)
        result = schedule.do_daily_impressions()
        return result["status"], shown[1:]

    assert read_once() == ("partial", [(old, "A"*400)])
    clock[0] += daily.DAY_MS
    recent_until = clock[0]
    with mp.existing_writer(db.db_path()) as conn:
        new = message(conn, 1991, clock[0]-1, text="这一天的新内容")
    assert read_once(window="recent") == ("partial", [(new, "这一天的新内容")])
    for key in routines._COVERAGE.values():
        saved = json.loads(db.meta_get(key))
        assert saved["until"] == NOW and saved["recent_until"] == recent_until
    assert not any(r["last_success_ms"] for r in study.report()["routines"])
    clock[0] += daily.DAY_MS
    assert read_once(window="resume") == ("completed", [(old, "未读结尾")])
    assert all(r["last_success_ms"] == recent_until for r in study.report()["routines"])
    assert not any(db.meta_get(k) for k in routines._COVERAGE.values())


def test_different_progress_resumes_only_its_own_pages(clock, runtime, monkeypatch):
    from zhuniao import routines
    monkeypatch.setattr(daily, "now_ms", lambda: clock[0])
    with mp.existing_writer(db.db_path()) as conn:
        mid = message(conn, 1972, NOW - 1, text="A"*400 + "tail")
    def read_once(**args):
        pages = []
        def model(messages, **kw):
            if not pages:
                pages.append(None)
                return reply(calls=[(PAGE, args)])
            pages.append(material(messages)["消息"])
            return reply("好。")
        runtime.model = study_model(model)
        return schedule.do_daily_impressions(), pages

    assert read_once()[0]["status"] == "partial"
    key = routines._COVERAGE["associations"]
    frozen = db.meta_get(key)
    edit("associations", state="paused")
    clock[0] += daily.DAY_MS
    outcome, pages = read_once()
    assert pages[-1][0]["id"] == mid and pages[-1][0]["text"] == "tail"
    assert outcome["status"] == "completed" and outcome["until_ms"] == NOW
    assert db.meta_get(key) == frozen and not db.meta_get(db.DAILY_READ_COVERAGE)
    edit("associations", state="active")
    assert read_once()[0]["status"] == "completed"
    assert not db.meta_get(key)
    assert runtime.counter == 3
    assert all(not row["last"]["shared"] for row in study.report()["routines"])


def test_unsubmitted_rename_before_handoff_preserves_both_pending(clock, monkeypatch):
    def revise(**kwargs):
        edit("memory", title="慢慢想")
        return dict(ok=False)
    monkeypatch.setattr(daily, "run", revise)
    assert schedule.do_daily_impressions()["status"] == "invalidated"
    assert [r["status"] for r in db.rows("SELECT status FROM intention_events")] == ["pending"]*2


def test_unknown_tool_after_seen_stops_autonomous_actions(clock, runtime, monkeypatch):
    def unknown(text, *, intention_batch, **kwargs):
        from zhuniao.brain import Thought
        ids = [e["event_id"] for e in events.items(intention_batch)]
        assert events.begin(intention_batch, ids, "request")
        events.finish(intention_batch, "seen")
        return Thought(rounds=1, error="qq_result_unknown", stopped=True)
    monkeypatch.setattr(runtime, "submit_wait_sync", unknown)
    assert schedule.do_daily_impressions()["status"] == "unknown"
    assert autonomy_state.load()["phase"] == "unknown"
    assert schedule.do_daily_impressions()["status"] == "disabled"


def test_pending_lower_bound_and_calendar_survive_busy_restore(clock, runtime, monkeypatch):
    from zhuniao import routines
    monkeypatch.setattr(runtime, "activity_available", lambda: False, raising=False)
    assert schedule.do_daily_impressions()["status"] == "busy"
    assert db.meta_get(schedule.KEY_IMPRESSION_COVERAGE_START_MS) == str(NOW - daily.DAY_MS)
    config.patch_config({"impression_study_hour": 14}, persist=False)
    routines.start(NOW)
    assert db.scalar("SELECT count(*) FROM intention_events WHERE status='pending'") == 2
    assert schedule.do_daily_impressions()["status"] == "busy"
    assert all(r["revision"] == 1 for r in rows().values())
    assert not db.meta_get(schedule.KEY_IMPRESSION_ATTEMPT_DAY)


def test_malformed_watermark_cannot_break_status(clock, runtime):
    from zhuniao import routines
    routines.ensure(NOW, 0)
    db.meta_set(schedule.KEY_IMPRESSION_SUCCESS_MS, "broken")
    assert all(not row["last_success_ms"] for row in study.report()["routines"])
    runtime.model = lambda *a, **kw: reply("暂缓。")
    assert schedule.do_daily_impressions()["status"] == "skipped"
    assert db.meta_get(schedule.KEY_IMPRESSION_SUCCESS_MS) == "broken"
    assert {r["routine"] for r in study.report()["routines"] if r.get("last")} == {"associations"}


def test_revision_changed_during_generation_stops_before_action(clock, runtime):
    def model(*args, **kw):
        edit("associations", state="paused")
        return reply(calls=[("association_words", dict(action="save", kind="memory_index", term="旧版",
            explanation="不应写入", expected_revision=0))])
    runtime.model = study_model(model, "association_words")
    assert not schedule.do_daily_impressions()["ok"]
    assert not db.rows("SELECT * FROM association_words")
    assert not db.meta_get(schedule.KEY_IMPRESSION_SUCCESS_MS)
