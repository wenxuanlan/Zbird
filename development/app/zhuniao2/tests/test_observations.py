"""临时库、工作区与合成时钟。无网络、模型或真实服务。"""
from concurrent.futures import ThreadPoolExecutor
import json
import sqlite3

import pytest

from zhuniao import config, db, execution, intention_events as events, intentions


@pytest.fixture
def store(zb_db):
    from zhuniao import observations
    root = zb_db / "workspace"
    root.mkdir()
    config.patch_config({"workspace_dir": str(root)}, persist=False)
    (root / "catalog.json").write_text('{"version":"A"}', encoding="utf-8")
    return observations


def intent(*more):
    return intentions.save(dict(body="关注目录", conditions=[
        dict(kind="event", spec={"key": "release"}), *more]), expected_revision=0, source="fixture")


def register(store, row=None, **overrides):
    row = row or intent()
    rule = dict(id=row["id"], revision=row["revision"], condition_id=row["conditions"][0]["condition_id"],
                interval_ms=100, source_ref="catalog.json", next_due_ms=100)
    return store.save({**rule, **overrides}, expected_revision=0, source="fixture", now_ms=100)


def amend(store, rule, **overrides):
    return store.save(dict(observation_id=rule["observation_id"], **overrides),
                      expected_revision=rule["rule_revision"], source="operator", now_ms=150)


def settle(store, job, value, error="", finished=None):
    return store.apply_sample(job["observation_id"], job["rule_revision"], job["run_id"],
                              dict(ok=not error, value=value, error=error, elapsed_ms=5,
                                   finished_ms=job["scheduled_ms"] + 5 if finished is None else finished))


def tick(store, rule, value, error=""):
    job = store.claim_due(store.get(rule["observation_id"])["next_due_ms"])
    assert job and store.is_current(job)
    return settle(store, job, value, error)


def evidence():
    return [json.loads(row["evidence_ref"]) for row in db.rows(
        "SELECT evidence_ref FROM intention_events WHERE status='pending' ORDER BY rowid")]


def test_first_success_then_24_equal_checks_cost_no_inference(store, monkeypatch):
    from zhuniao import brain, llm
    def forbidden(*a, **kw):
        pytest.fail("取数和比较不得启动模型")
    monkeypatch.setattr(brain, "chat", forbidden)
    monkeypatch.setattr(llm, "chat", forbidden)
    r = register(store)
    assert tick(store, r, {"version": "A", "n": 1})["status"] == "baseline"
    for _ in range(24):
        assert tick(store, r, {"n": 1, "version": "A"})["status"] == "unchanged"
    assert len(store.runs(r["observation_id"], 30)) == 25
    assert not evidence() and db.scalar("SELECT count(*) FROM tool_calls") == 0
    assert "program" not in store.listing(id=r["id"])[0]


def test_listing_separates_latest_run_latest_event_and_baseline_without_material(store):
    rule = register(store)

    def summary():
        row, = store.listing(id=rule["id"])
        assert not {"program", "baseline", "value", "diff", "evidence_ref"} & row.keys()
        assert "合成秘密" not in str(row)
        return row

    assert summary()["last_run_status"] is None and summary()["last_success_ms"] is None
    job = store.claim_due(100)
    assert summary()["last_run_status"] == "running" and summary()["last_run_ms"] == 100
    settle(store, job, None, "timeout")
    failed = summary()
    assert failed["last_run_status"] == "failed" and failed["last_error"] == "timeout"
    assert failed["last_success_ms"] is None and failed["last_event_kind"] == "failed"
    first = tick(store, rule, "合成秘密 A")
    assert summary()["last_run_status"] == "baseline" and summary()["last_success_ms"] == first["finished_ms"]
    change = tick(store, rule, "合成秘密 B")
    assert summary()["last_run_status"] == "changed" and summary()["last_event_status"] == "pending"
    same = tick(store, rule, "合成秘密 B")
    row = summary()
    assert row["last_run_status"] == "unchanged" and row["last_run_ms"] == same["finished_ms"]
    assert row["last_event_kind"] == "changed" and row["last_event_ms"] == change["finished_ms"]
    batch = events.claim_batch(500)
    assert summary()["last_event_status"] == "claimed"
    assert events.begin(batch, [item["event_id"] for item in events.items(batch)], "fixture")
    events.finish(batch, "seen")
    assert summary()["last_event_status"] == "seen"
    amend(store, rule, mode="semantic")
    fresh = summary()
    assert fresh["last_run_status"] is fresh["last_event_status"] is fresh["last_success_ms"] is None


def test_loss_failure_backoff_recovery_and_a_b_a(store):
    rule = register(store)
    a, b = {"version": "A"}, {"version": "B"}
    base = tick(store, rule, a)
    failed = tick(store, rule, None, "timeout")
    again = tick(store, rule, None, "timeout")
    assert failed["status"] == again["status"] == "failed" and len(evidence()) == 1
    key = rule["observation_id"]
    assert store.get(key)["next_due_ms"] >= again["scheduled_ms"] + 200
    for bad in ("", [], None, "B", {"version": []}, {"html": "oops"}):
        assert tick(store, rule, bad)["status"] == "failed"
        assert store.get(key)["baseline"] == a
        assert store.get(key)["last_success_ms"] == base["finished_ms"]
    first = tick(store, rule, b)
    same = tick(store, rule, b)
    second = tick(store, rule, a)
    assert [first["status"], same["status"], second["status"]] == ["changed", "unchanged", "changed"]
    assert [r["run_id"] for r in evidence() if r["status"] == "changed"] == [first["run_id"], second["run_id"]]
    assert store.get(key)["baseline"] == a
    assert store.get_run(second["run_id"]) == second
    assert store.get(key)["failure_count"] == 0


def test_summary_carries_pending_event_but_not_prior_revision_run_or_withdrawn_evidence(store):
    rule = register(store, initial=True)
    tick(store, rule, "首个结果")
    intentions.save({"id": rule["id"], "body": "只改意向正文"}, expected_revision=1, source="operator")
    carried, = store.listing(id=rule["id"])
    assert carried["revision"] == 2 and carried["last_run_status"] is None
    assert carried["last_event_kind"] == "initial" and carried["last_event_status"] == "pending"
    slower = amend(store, carried, interval_ms=200)
    assert store.listing()[0]["last_event_status"] == "pending"
    paused = amend(store, slower, state="paused")
    amend(store, paused, state="active")
    fresh, = store.listing()
    assert fresh["last_success_ms"] == 105 and fresh["last_event_status"] is None


def test_requested_initial_and_semantic_diff_are_retrievable_not_whole_text(store):
    r = register(store, initial=True, mode="semantic")
    tail = "很长但完全没变化的其他说明" * 100
    assert tick(store, r, "原来的一段\n" + tail)["status"] == "initial"
    updated = "新增说明：只展示这一段\n" + tail
    for status in ("changed", "unchanged", "unchanged"):
        assert tick(store, r, updated)["status"] == status
    initial, change = evidence()
    assert initial["status"] == "initial" and change["source_ref"] == "catalog.json"
    assert "新增说明" in str(change) and "完全没变化" not in str(change)
    full = store.get_run(change["run_id"])
    assert full["value"] == updated and "完全没变化" not in str(full["diff"])


def test_optimistic_updates_versions_and_script_pin(store, zb_db):
    path = zb_db / "workspace" / "extract.json"
    path.write_text('{"steps":[{"op":"json"}]}', encoding="utf-8")
    ctx = execution.service_context("fixture")
    with execution.bind(ctx):
        r = register(store, script_path=path.name)
    assert r["context_id"] == ctx.id
    tick(store, r, "A")
    path.write_text('{"steps":[{"op":"json"},{"op":"get","path":["version"]}]}', encoding="utf-8")
    job = store.claim_due(200)
    assert job["program"] == r["program"]
    new = amend(store, r, script_path=path.name)
    assert new["script_version"] != r["script_version"] and new["baseline"] is None
    assert settle(store, job, "stale")["status"] == "stale"
    assert store.get(r["observation_id"]) == new
    assert amend(store, r, state="paused") == {"conflict": True, "current": new}
    assert db.scalar("SELECT count(*) FROM observation_versions") == 2
    assert tick(store, new, "B")["status"] == "baseline" and not evidence()


def test_intention_pause_reopen_rebind_and_cancellation(store):
    a = intent()
    r = register(store, a)
    tick(store, r, "A")
    job = store.claim_due(200)
    b = intentions.save({"id": a["id"], "state": "paused"}, expected_revision=1, source="operator")
    assert not store.is_current(job)
    c = intentions.save({"id": a["id"], "state": "active"}, expected_revision=2, source="operator")
    assert not store.is_current(job)
    assert settle(store, job, "B")["status"] == "stale"
    assert store.get(r["observation_id"])["revision"] == 3
    with pytest.raises(ValueError):
        amend(store, r, revision=b["revision"])
    assert tick(store, r, "B")["status"] == "changed"
    condition = dict(c["conditions"][0], spec={"key": "other"})
    d = intentions.save({"id": a["id"], "conditions": [condition]}, expected_revision=3, source="operator")
    assert not store.claim_due(10_000) and not evidence()
    with pytest.raises(ValueError):
        amend(store, r, state="active")
    bound = amend(store, r, revision=d["revision"], condition_id=condition["condition_id"])
    new_job = store.claim_due(10_000)
    assert new_job
    paused = amend(store, bound, state="paused")
    assert not store.is_current(new_job)
    assert settle(store, new_job, "C")["status"] == "stale"
    assert not store.claim_due(20_000) and store.get(r["observation_id"]) == paused
    assert not evidence()


def test_rule_pause_invalidates_unsent_facts_only(store):
    r = register(store, initial=True)
    tick(store, r, "A")
    batch = events.claim_batch(105)
    item, = events.items(batch)
    p = amend(store, r, state="paused")
    assert not events.begin(batch, [item["event_id"]], "late") and not evidence()
    a = amend(store, p, state="active")
    assert tick(store, a, "A")["status"] == "unchanged"
    assert not evidence()


@pytest.mark.parametrize("status", ["pending", "seen"])
@pytest.mark.parametrize("edit", ["pause", "mode", "frequency"])
def test_guard_submitted_observations_without_discarding_other_batch_facts(store, status, edit):
    r = register(store, initial=True)
    run = tick(store, r, "A")
    intentions.save(dict(body="无关委托", conditions=[dict(kind="time", next_due_ms=105)]),
                    expected_revision=0, source="fixture")
    assert events.collect_due(105) == 1
    batch = events.claim_batch(105)
    ids = [row["event_id"] for row in events.items(batch)]
    assert len(ids) == 2 and events.begin(batch, ids, "request")
    with db.ro() as conn:
        assert store.events_current(conn, batch, "request")
    if edit == "pause":
        amend(store, amend(store, r, state="paused"), state="active")
    elif edit == "mode":
        amend(store, r, mode="semantic")
    else:
        amend(store, r, interval_ms=200)
    with db.ro() as conn:
        assert store.events_current(conn, batch, "request") is (edit == "frequency")
    events.finish(batch, status)
    if status == "seen":
        with db.ro() as conn:
            assert store.events_current(conn, batch, "request") is (edit == "frequency")
        assert db.scalar("SELECT count(*) FROM intention_events WHERE status='seen' AND request_id='request'") == 2
    else:
        assert db.scalar("SELECT status FROM intention_events WHERE event_id=?", (run["event_id"],)) == (
            "pending" if edit == "frequency" else "invalid")
        assert db.scalar("SELECT status FROM intention_events WHERE event_id!=?", (run["event_id"],)) == "pending"


def test_race_idempotence_rollback_and_restart(store):
    r = register(store)
    with ThreadPoolExecutor(max_workers=2) as pool:
        job, = filter(bool, pool.map(store.claim_due, [1200, 1200]))
    assert not store.claim_due(1300)
    base = settle(store, job, "A")
    assert settle(store, job, "B") == base
    assert not store.claim_due(1200)
    job2 = store.claim_due(1300)
    db.run("CREATE TRIGGER reject_change BEFORE INSERT ON intention_events BEGIN SELECT RAISE(ABORT,'fail'); END")
    with pytest.raises(sqlite3.IntegrityError):
        settle(store, job2, "B")
    assert store.get(r["observation_id"])["baseline"] == "A" and store.is_current(job2)
    store.recover(1400)
    assert settle(store, job2, "B")["status"] == "unknown"
    assert not store.claim_due(1300)
    job3 = store.claim_due(1400)
    assert settle(store, job3, None, "cancelled")["status"] == "cancelled"
    assert not evidence()


def test_outage_at_deadline_keeps_uncertainty_and_actual_change_suppresses_absence(store):
    a = intent(dict(kind="absence", spec={"key": "release"}, next_due_ms=800))
    r = register(store, a)
    tick(store, r, "A")
    tick(store, r, None, "timeout")
    tick(store, r, None, "timeout")
    tick(store, r, "A")
    events.collect_due(800)
    absence = evidence()[-1]
    assert absence["coverage"] == "partial" and absence["failed"] == 2 and absence["successful"] == 2
    b = intent(dict(kind="absence", spec={"key": "release"}, next_due_ms=700))
    amend(store, r, state="paused")
    second = register(store, b)
    tick(store, second, "A")
    tick(store, second, "B")
    assert events.collect_due(700) == 0


def test_rejects_forged_fields_stale_binding_and_wrong_workspace(store, zb_db):
    for invalid in ({"source": "forge"}, {"interval_ms": True}, {"revision": 2},
                    {"state": "running"}, {"program": {}}, {"script_version": "forge"},
                    {"workspace_key": "forge"}, {"condition_id": "missing"}, {"initial": "true"}):
        with pytest.raises(ValueError):
            register(store, **invalid)
    r = register(store)
    config.patch_config({"workspace_dir": str(zb_db / "different")}, persist=False)
    assert not store.claim_due(100)
    assert store.get(r["observation_id"])["baseline"] is None


def test_pure_time_needs_no_script(store):
    intentions.save(dict(body="下周想再看看", conditions=[dict(kind="time", next_due_ms=600_000)]),
                    expected_revision=0, source="fixture")
    assert not store.claim_due(600_000) and not store.listing()
    assert events.collect_due(600_000) == 1


def test_merged_absences_preserve_earlier_gaps_and_ignore_prior_period_changes(store):
    a = intent(dict(kind="absence", spec={"key": "release", "interval_ms": 200}, next_due_ms=250))
    r = register(store, a)
    tick(store, r, False)
    tick(store, r, True)
    assert events.collect_due(250) == 0
    tick(store, r, None, "timeout")
    tick(store, r, True)
    assert events.collect_due(450) == 1
    tick(store, r, True)
    tick(store, r, True)
    assert events.collect_due(650) == 0
    merged = evidence()[-1]
    assert merged["first_ms"] == 450 and merged["last_ms"] == 650 and merged["count"] == 2
    assert merged["coverage"] == "partial" and merged["failed"] == 1 and merged["successful"] == 3
    assert merged["first_success_ms"] == 405 and merged["last_success_ms"] == 605


def test_changed_fact_excludes_unrelated_fields_and_broken_results(store):
    r = register(store)
    unchanged = {"other": "不变的内容"}
    tick(store, r, dict(unchanged, version=0))
    for bad in (float("nan"), object(), "X" * 65537, dict(unchanged, version=True)):
        assert tick(store, r, bad)["status"] == "failed"
    result = tick(store, r, dict(unchanged, version=1))
    assert result["diff"] == {"version": {"before": 0, "after": 1}}
    assert "不变的内容" not in str(evidence()[-1])
    assert len(db.scalar("SELECT evidence_ref FROM intention_events WHERE event_id=?", (result["event_id"],))) <= 320


def test_heterogeneous_arrays_validate_more_than_the_last_example(store):
    r = register(store)
    old = [{"id": 1, "v": "A"}, {"id": 2}]
    assert tick(store, r, old)["status"] == "baseline"
    broken = [{"id": 1, "v": False}, {"id": 2}]
    for bad in (broken, broken + [{"id": 3}], [{"id": 1, "v": False}]):
        assert tick(store, r, bad)["status"] == "failed"
        assert store.get(r["observation_id"])["baseline"] == old
    assert tick(store, r, [*reversed(old), {"id": 3, "v": "C"}])["status"] == "changed"
    assert tick(store, r, [{"id": 4}])["status"] == "changed"
    assert tick(store, r, [{"id": 5}, {"id": 6}])["status"] == "changed"


@pytest.mark.parametrize("values,first,last,count,successes,failures", [
    ("ABBB", 450, 450, 1, 2, 0),  # 首期变化，不吞第二期
    ("AAAB", 250, 250, 1, 2, 0),  # 末期变化
    ("AABCAAA-", 250, 850, 2, 3, 1),  # 中间两个周期有变化，其中一期两次
    ("ABCD--", 650, 650, 1, 0, 2),  # 剩余周期全部失败
])
def test_clock_catchup_excludes_only_changed_periods(store, values, first, last, count, successes, failures):
    a = intent(dict(kind="absence", spec={"key": "release", "interval_ms": 200}, next_due_ms=250))
    r = register(store, a)
    for v in values:
        tick(store, r, v, "timeout" if v == "-" else "")
    until = 50 + len(values)*100
    assert events.collect_due(until) == 1
    assert events.collect_due(until) == 0
    row, = db.rows("SELECT * FROM intention_events WHERE occurrence_key LIKE 'absence:%'")
    item = json.loads(row["evidence_ref"])
    assert row["due_ms"] == first and row["occurrence_key"] == f"absence:{first}"
    assert (item["first_ms"], item["last_ms"], item["count"]) == (first, last, count)
    assert (item["successful"], item["failed"]) == (successes, failures)
    assert item["coverage"] == ("unknown" if not successes else "partial" if failures or first == 250 else "sampled")
    assert intentions.get(a["id"])["conditions"][1]["next_due_ms"] == until + 200
    # 数十亿个未运行的周期只延长一次；末期变化时隔开，不合并到过去。
    expected = int(last != until)
    assert events.collect_due(until + 10**12) == expected
    latest = evidence()[-1]
    assert latest["count"] == 10**12 // 200 + (count if not expected else 0)
    assert latest["coverage"] == ("partial" if successes and not expected else "unknown")
