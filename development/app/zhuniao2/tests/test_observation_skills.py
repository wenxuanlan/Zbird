"""技能版观察：合成材料、临时主库、工作区和假时钟。"""
import asyncio
import json
from shutil import copyfile

import pytest

from zhuniao import config, db, intention_events as events, observations as store
from test_observations import amend, evidence, register, settle, tick


@pytest.fixture
def root(zb_db):
    folder = zb_db / "样本"
    folder.mkdir()
    config.patch_config({"workspace_dir": str(folder), "intention_wake_enabled": True}, persist=False)
    (folder / "catalog.json").write_text('{"version":"A"}', encoding="utf-8")
    (folder / "pick.json").write_text('{"steps":[{"op":"json"},{"op":"get","path":["version"]}]}',
                                    encoding="utf-8")
    return folder


def test_stale_skill_selection_returns_current_rule_before_resolving_skill(root):
    rule = register(store)
    updated = amend(store, rule, interval_ms=200)
    result = amend(store, rule, skill_id="a" * 32, skill_revision=1)
    assert result == {"conflict": True, "current": updated}
    assert store.get(rule["observation_id"]) == updated


@pytest.fixture
def pin(root):
    from zhuniao import skills
    skill = skills.save(dict(title="提取版本", purpose="取稳定版本字段", script_path="pick.json",
                             dependencies=["write_file"], samples=[dict(text='{"version":"A"}', expected="A")]),
                        expected_revision=0, source="fixture", now_ms=10)
    assert skill["verification"] == "passed"
    return dict(skill_id=skill["skill_id"], skill_revision=1)


def edit_skill(pin, revision=1, **changes):
    from zhuniao import skills
    return skills.save(dict(skill_id=pin["skill_id"], **changes), expected_revision=revision,
                       source="fixture", now_ms=300 + revision)


def run_jobs(*stamps):
    from zhuniao import observation_jobs
    from zhuniao.outbound_gate import OutboundGate

    async def run():
        gate = OutboundGate("service")
        jobs = observation_jobs.Jobs(now=lambda: now + 5)
        for now in stamps:
            assert jobs.tick(now, gate=gate)
            await asyncio.wait_for(jobs.wait(), 2)
    asyncio.run(run())


def test_old_pin_survives_failed_upgrade_reuse_restart_and_restore(root, pin):
    from zhuniao import memory_backup, skills
    first = register(store, **pin)
    (root / "pick.json").write_text('{"steps":[{"op":"json"}]}', encoding="utf-8")
    bad = edit_skill(pin, script_path="pick.json")
    assert bad["verification"] == "failed"
    with pytest.raises(ValueError):
        register(store, **dict(pin, skill_revision=2))
    (root / "pick.json").write_text("失效的同名文件", encoding="utf-8")
    second = register(store, **pin)
    for rule in first, second:
        assert rule["script_path"] == "" and rule["skill_available"] is True
        assert rule["script_version"] != bad["script_version"]
        assert store.get(rule["observation_id"]) == rule
    run_jobs(100, 100)
    assert [store.get(r["observation_id"])["baseline"] for r in (first, second)] == ["A", "A"]
    backup = memory_backup.run_if_due(now_ms=1_800_000_000_000)
    assert backup["ok"]
    bundle = memory_backup.backup_root() / backup["dir"]
    assert not list(bundle.rglob("pick.json"))
    restored = copyfile(bundle / "data" / "zhuniao.db", root.parent / "restored.db")
    edit_skill(pin, revision=2, state="disabled")
    assert [row["state"] for row in store.listing()] == ["paused", "paused"]
    db.bind_db(restored)
    db.init_schema()
    assert not db.rows("PRAGMA foreign_key_check")
    assert skills.read_skill(pin["skill_id"], 1)["program"] == first["program"]
    (root / "catalog.json").write_text('{"version":"B"}', encoding="utf-8")
    run_jobs(200, 200)
    assert len(store.listing()) == 2
    for row in store.listing():
        assert row["skill_id"] == pin["skill_id"] and row["skill_revision"] == 1 and row["skill_available"]
        assert "program" not in row and "samples" not in row
        assert store.get(row["observation_id"])["baseline"] == "B"
        assert [r["status"] for r in store.runs(row["observation_id"])] == ["changed", "baseline"]


def test_skill_selection_is_explicit_and_mutually_exclusive(pin):
    rule = register(store, **pin)
    for bad in ({"skill_id": pin["skill_id"]}, {"skill_revision": 1}, dict(pin, script_path=""),
                dict(pin, script_path="pick.json"), dict(pin, skill_revision=True),
                dict(pin, skill_revision=0), dict(pin, skill_available=True)):
        with pytest.raises(ValueError):
            amend(store, rule, **bad)
    assert store.get(rule["observation_id"]) == rule


def test_frequency_inherits_pin_new_revision_restarts_series_even_with_identical_program(pin):
    rule = register(store, initial=True, **pin)
    tick(store, rule, "A")
    tuned = amend(store, rule, interval_ms=250)
    assert tuned["skill_revision"] == 1 and tuned["baseline"] == "A" and len(evidence()) == 1
    assert amend(store, rule, **pin) == {"conflict": True, "current": tuned}
    edit_skill(pin, title="同程序，换版")
    job = store.claim_due(200)
    changed = amend(store, tuned, **dict(pin, skill_revision=2))
    assert changed["script_version"] == rule["script_version"] and changed["baseline"] is None
    assert not evidence() and settle(store, job, "迟到")["status"] == "stale"
    tick(store, changed, "B")
    direct = amend(store, changed, script_path="pick.json")
    assert "skill_id" not in direct and direct["baseline"] is None and not evidence()
    assert store.get(rule["observation_id"]) == direct
    assert db.rows("SELECT skill_revision FROM observation_skills ORDER BY rule_revision") == [
        {"skill_revision": 1}, {"skill_revision": 1}, {"skill_revision": 2}]
    edit_skill(pin, revision=2, state="disabled")
    assert store.get(rule["observation_id"]) == direct


def test_disable_is_atomic_and_reenable_does_not_resurrect_events_or_inflight(pin):
    rule = register(store, initial=True, **pin)
    early = tick(store, rule, "A")
    batch = events.claim_batch(105)
    assert events.begin(batch, [early["event_id"]], "seen-later")
    later = tick(store, rule, "B")
    claimed = events.claim_batch(205)
    job = store.claim_due(300)
    unrelated = register(store)
    edit_skill(pin, state="disabled")
    assert not store.is_current(job)
    paused = store.get(rule["observation_id"])
    assert paused["state"] == "paused" and paused["rule_revision"] == paused["delivery_from"] == 2
    assert paused["skill_available"] is False and paused["baseline"] == "B"
    assert store.listing(id=rule["id"])[0]["skill_available"] is False
    version = db.one("""SELECT snapshot, source, skill_id, skill_revision FROM observation_versions
                        JOIN observation_skills USING(observation_id,rule_revision) WHERE rule_revision=2""")
    assert version["source"].startswith("system") and version["skill_id"] == pin["skill_id"]
    assert version["skill_revision"] == 1 and json.loads(version["snapshot"])["baseline"] == "B"
    assert not events.begin(claimed, [later["event_id"]], "late")
    assert not evidence() and store.get(unrelated["observation_id"]) == unrelated
    with pytest.raises(ValueError):
        amend(store, paused, state="active")
    edit_skill(pin, revision=2, state="active")
    assert settle(store, job, "迟到")["status"] == "stale"
    assert store.get(rule["observation_id"])["state"] == "paused"
    assert store.claim_due(500)["observation_id"] == unrelated["observation_id"]
    assert not store.claim_due(500)
    resumed = amend(store, paused, state="active")
    assert resumed["baseline"] == "B"
    events.finish(batch, "seen")
    with db.ro() as conn:
        assert not store.events_current(conn, batch, "seen-later")
    assert db.scalar("SELECT status FROM intention_events WHERE event_id=?", (early["event_id"],)) == "seen"


def test_disable_rolls_back_with_failed_rule_version_write(pin):
    import sqlite3
    from zhuniao import skills
    rule = register(store, **pin)
    db.run("CREATE TRIGGER reject_pause BEFORE INSERT ON observation_versions BEGIN SELECT RAISE(ABORT,'fail'); END")
    with pytest.raises(sqlite3.IntegrityError):
        edit_skill(pin, state="disabled")
    assert store.get(rule["observation_id"]) == rule
    assert skills.read_skill(pin["skill_id"])["state"] == "active"


def test_disabled_inflight_is_stale_even_if_restart_precedes_reply(pin):
    rule = register(store, **pin)
    job = store.claim_due(100)
    edit_skill(pin, state="disabled")
    store.recover(400)
    assert store.get_run(job["run_id"])["status"] == "stale"
    switched = amend(store, store.get(rule["observation_id"]), state="active", script_path="")
    assert "skill_id" not in switched and store.claim_due(500)["rule_revision"] == 3


def test_disable_between_loading_and_writing_prevents_new_binding(pin, monkeypatch):
    from zhuniao import skills
    binding = skills.binding

    def racing_load(*args, **kwargs):
        data = binding(*args, **kwargs)
        edit_skill(pin, state="disabled")
        return data

    monkeypatch.setattr(skills, "binding", racing_load)
    with pytest.raises(ValueError):
        register(store, **pin)
    assert not store.listing()


def test_read_and_run_use_only_metadata_to_recheck_the_pinned_skill(pin, monkeypatch):
    from zhuniao import skills
    rule = register(store, **pin)

    def forbidden(*args, **kwargs):
        pytest.fail("读取观察和执行时不加载完整技能样本")

    monkeypatch.setattr(skills, "read_skill", forbidden)
    assert store.get(rule["observation_id"]) == rule
    assert store.listing()[0]["skill_available"] is True
    run_jobs(100)
    assert store.get(rule["observation_id"])["baseline"] == "A"


def test_missing_dependency_does_not_read_or_replace_baseline_and_can_switch_to_plain_json(root, pin, monkeypatch):
    from zhuniao import observation_jobs, tools
    rule = register(store, **pin)
    run_jobs(100)
    (root / "catalog.json").write_text('{"version":"B"}', encoding="utf-8")
    monkeypatch.delitem(tools.TOOLS, "write_file")
    with monkeypatch.context() as m:
        async def forbidden(job):
            pytest.fail("依赖失效时不取数")
        m.setattr(observation_jobs, "read_source", forbidden)
        run_jobs(200, 300)
    row = store.get(rule["observation_id"])
    assert row["skill_available"] is False and row["baseline"] == "A" and row["last_success_ms"] == 105
    assert row["next_due_ms"] == 500 and row["failure_count"] == 2
    assert row["last_error"] == "skill_unavailable" and len(evidence()) == 1
    paused = amend(store, row, state="paused")
    plain = amend(store, paused, state="active", script_path="")
    assert "skill_id" not in plain and plain["baseline"] is None and not evidence()
    run_jobs(500)
    assert store.get(rule["observation_id"])["baseline"] == {"version": "B"}


def test_dependency_lost_while_processing_rejects_result(root, pin, monkeypatch):
    from zhuniao import observation_program, tools
    rule = register(store, **pin)
    run_jobs(100)
    (root / "catalog.json").write_text('{"version":"B"}', encoding="utf-8")
    evaluate = observation_program.evaluate

    def during_read(*args):
        monkeypatch.delitem(tools.TOOLS, "write_file")
        return evaluate(*args)

    monkeypatch.setattr(observation_program, "evaluate", during_read)
    run_jobs(200)
    after = store.get(rule["observation_id"])
    assert after["baseline"] == "A" and after["last_error"] == "skill_unavailable"
