"""意向存储：版本、条件进度、委托独立性和旧库升级。"""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from zhuniao import db, tasks


@pytest.fixture
def store(zb_db):
    from zhuniao import intentions
    return intentions


def test_edit_conflict_does_not_revive_closed_intent(store):
    a = store.save({"body": "考完后想知道结果"}, expected_revision=0, source="fixture")
    assert a["title"] == "" and a["conditions"] == [] and a["links"] == []
    assert a["state"] == "active" and a["revision"] == 1
    key = a["id"]
    b = store.save({"id": key, "state": "closed", "reason": "考试取消"},
                   expected_revision=1, source="operator")
    stale = store.save({"id": key, "state": "active"}, expected_revision=1, source="fixture")
    assert stale == {"conflict": True, "current": b}
    assert b["state"] == "closed" and b["body"] == a["body"] and b["revision"] == 2
    assert store.get(key, history=True) == dict(b, history=[a, b])
    assert store.get("missing") is None


def test_concurrent_edits_do_not_split_history(store):
    a = store.save({"body": "试试看"}, expected_revision=0, source="fixture")
    gate = Barrier(2)

    def edit(title):
        gate.wait(timeout=5)
        return store.save({"id": a["id"], "title": title},
                          expected_revision=1, source=title)

    with ThreadPoolExecutor(2) as workers:
        results = list(workers.map(edit, ("one", "two")))
    winner, = (r for r in results if not r.get("conflict"))
    assert winner["source"] == winner["title"]
    assert {"conflict": True, "current": winner} in results
    assert store.get(a["id"], history=True)["history"] == [a, winner]


def test_task_and_intention_are_independent(store):
    tid = tasks.create("交画", who="fixture")["tid"]
    links = [{"kind": "task", "ref": tid}, {"kind": "person", "ref": "不存在的 UID"}]
    a = store.save({"body": "还想再画一张", "links": links},
                   expected_revision=0, source="fixture")
    key = a["id"]
    store.save({"id": key, "state": "closed"}, expected_revision=1, source="fixture")
    assert tasks.get(tid)["status"] == tasks.OPEN
    reopened = store.save({"id": key, "state": "active"}, expected_revision=2, source="fixture")
    assert tasks.finish(tid, "已交")["ok"]
    assert store.get(key) == reopened
    assert reopened["links"] == links and reopened["state"] == "active"
    assert len(store.listing()["items"]) == 1


def test_due_and_conditions_roundtrip_and_clear(store):
    spec = {"at": "2026-12-15T08:00:00+08:00", "tz": "Asia/Shanghai", "text": "早八点"}
    conditions = [
        {"kind": "time", "spec": spec},
        {"kind": "person", "spec": {"uid": "33"}},
        {"kind": "context", "spec": {"query": "考试"}},
        {"kind": "event", "spec": {"key": "公布"}},
        {"kind": "absence", "spec": {"key": "公布"}, "next_due_ms": 1_800_000_000_000},
    ]
    a = store.save({"body": "查成绩", "next_thought": "看一看",
                    "links": [{"kind": "memory", "ref": "10"}], "conditions": conditions},
                   expected_revision=0, source="fixture")
    key = a["id"]
    assert store.get(key) == a
    assert len({c["condition_id"] for c in a["conditions"]}) == 5
    assert a["conditions"][0]["next_due_ms"] == 1_797_292_800_000
    assert a["conditions"][0]["spec"] == spec
    assert a["conditions"][1]["next_due_ms"] is None
    b = store.save({"id": key, "title": "新标题"}, expected_revision=1, source="operator")
    assert b["links"] == a["links"] and b["conditions"] == a["conditions"]
    c = store.save({"id": key, "links": [], "conditions": [], "next_thought": ""},
                   expected_revision=2, source="operator")
    assert c["links"] == c["conditions"] == [] and c["next_thought"] == ""
    assert store.get(key, history=True)["history"] == [a, b, c]


def test_scheduled_progress_survives_text_edits_pause_and_reopen(store):
    conditions = [
        {"kind": "time", "spec": {"at": "2030-01-01T00:00:00Z", "interval_ms": 60_000}},
        {"kind": "time", "next_due_ms": 500},
    ]
    a = store.save({"body": "回顾", "conditions": conditions}, expected_revision=0, source="fixture")
    key = a["id"]
    # 模拟时钟推进周期，并消费另一条单次时间；编辑者仍持有推进前的完整表单。
    db.run("UPDATE intention_conditions SET next_due_ms=next_due_ms+60000 WHERE id=? AND revision=1",
           (key,))
    db.run("UPDATE intention_conditions SET next_due_ms=NULL WHERE id=? AND condition_id=?",
           (key, a["conditions"][1]["condition_id"]))
    progressed = store.get(key)["conditions"]
    assert progressed[0]["next_due_ms"] == a["conditions"][0]["next_due_ms"] + 60_000
    assert progressed[1]["next_due_ms"] is None
    b = store.save({"id": key, "conditions": a["conditions"], "body": "回顾近期"},
                   expected_revision=1, source="operator")
    assert b["conditions"] == progressed
    for revision, state in enumerate(("paused", "closed", "active"), 2):
        saved = store.save({"id": key, "state": state}, expected_revision=revision, source="operator")
        assert saved["conditions"] == progressed
    assert store.get(key, history=True)["history"][0] == a
    changed = dict(progressed[0], spec={"at": "2030-01-02T00:00:00Z"})
    c = store.save({"id": key, "conditions": [changed]}, expected_revision=5, source="operator")
    assert c["conditions"][0]["next_due_ms"] == a["conditions"][0]["next_due_ms"] + 86_400_000


def test_edit_does_not_rewind_a_mid_cycle_form(store):
    a = store.save({"body": "过段时间回看", "conditions": [
        {"kind": "time", "spec": {"interval_ms": 60_000}, "next_due_ms": 60_000}]},
        expected_revision=0, source="fixture")
    key = a["id"]
    db.run("UPDATE intention_conditions SET next_due_ms=120000 WHERE id=?", (key,))
    form = store.get(key)["conditions"]
    db.run("UPDATE intention_conditions SET next_due_ms=180000 WHERE id=?", (key,))
    edited = store.save({"id": key, "conditions": [*form, {"kind": "person", "spec": {"uid": "7"}}]},
                        expected_revision=1, source="operator")
    assert edited["conditions"][0] == dict(form[0], next_due_ms=180000)


@pytest.mark.parametrize("keep_id", [True, False])
@pytest.mark.parametrize("kind", ["time", "absence"])
def test_explanation_and_zone_edits_do_not_reset_consumed_time(store, keep_id, kind):
    spec = {"at": "2030-01-01T00:00:00Z"}
    if kind == "absence":
        spec["key"] = "成绩"
    a = store.save({"body": "回看", "conditions": [{"kind": kind, "spec": spec}]},
                   expected_revision=0, source="fixture")
    db.run("UPDATE intention_conditions SET next_due_ms=NULL WHERE id=?", (a["id"],))
    old = store.get(a["id"])["conditions"][0]
    condition = dict(old, spec={**spec, "text": "元旦", "tz": "Asia/Shanghai",
                                "at": "2030-01-01T08:00:00+08:00"})
    if not keep_id:
        del condition["condition_id"]
    b = store.save({"id": a["id"], "conditions": [condition]}, expected_revision=1, source="fixture")
    assert b["conditions"] == [dict(old, spec=condition["spec"])]
    assert store.same_condition(old, b["conditions"][0])
    reworded = dict(condition, spec={**condition["spec"], "text": "补记说明"})
    c = store.save({"id": a["id"], "conditions": [reworded]}, expected_revision=2, source="fixture")
    assert c["conditions"] == [dict(old, spec=reworded["spec"])]


@pytest.mark.parametrize("at, due", [
    ("2030-01-01T00:00:00Z", 10),
    ("1969-12-31T23:59:59Z", None),
])
def test_invalid_initial_time_rejected(store, at, due):
    with pytest.raises(ValueError):
        store.save({"body": "试约", "conditions": [
            {"kind": "time", "spec": {"at": at}, "next_due_ms": due}]},
            expected_revision=0, source="fixture")
    assert store.listing()["total"] == 0


def test_reschedule_with_at_or_only_milliseconds(store):
    a = store.save({"body": "明日再看", "conditions": [
        {"kind": "time", "spec": {"at": "1970-01-01T00:00:01Z"}},
        {"kind": "time", "next_due_ms": 2000}]}, expected_revision=0, source="fixture")
    first, second = a["conditions"]
    b = store.save({"id": a["id"], "conditions": [
        dict(first, spec={"at": "1970-01-01T00:00:03Z"}), dict(second, next_due_ms=4000)]},
        expected_revision=1, source="operator")
    assert [c["next_due_ms"] for c in b["conditions"]] == [3000, 4000]


def test_condition_identity_uses_semantic_fields_and_progress(store):
    for kind, key in (("person", "uid"), ("context", "query"), ("event", "key"), ("absence", "key")):
        old = {"condition_id": "a", "kind": kind, "spec": {key: "42"},
               "next_due_ms": 10 if kind == "absence" else None}
        assert store.same_condition(old, dict(old, condition_id="b", spec={key: "42", "text": "改说明"}))
        assert not store.same_condition(old, dict(old, spec={key: "43"}))
    old = {"condition_id": "a", "kind": "time", "next_due_ms": 1000,
           "spec": {"at": "1970-01-01T00:00:01Z", "interval_ms": 100}}
    assert not store.same_condition(old, dict(old, next_due_ms=1100))
    assert not store.same_condition(old, dict(old, spec={**old["spec"], "interval_ms": 200}))
    assert not store.same_condition(old, dict(old, spec={**old["spec"], "at": "1970-01-01T00:00:03Z"}))


def test_pagination_frozen_clock_and_state(store, monkeypatch):
    monkeypatch.setattr(store, "now_ms", lambda: 1700000000000)
    data = [store.save({"body": str(n), "state": "active" if n < 3 else "paused"},
                       expected_revision=0, source="fixture") for n in range(4)]
    page = store.listing(state="active", limit=2)
    assert page["total"] == 3 and len(page["items"]) == 2 and page["next_cursor"]
    rest = store.listing(state="active", cursor=page["next_cursor"], limit=2)
    assert rest["next_cursor"] is None and rest["total"] == 3
    assert sorted(row["body"] for row in page["items"] + rest["items"]) == ["0", "1", "2"]
    assert store.listing(state="paused")["items"] == data[3:]
    assert store.listing()["total"] == 4
    for args in ({"cursor": "bad"}, {"state": "done"}, {"limit": 0}, {"limit": True}):
        with pytest.raises(ValueError):
            store.listing(**args)


def test_bad_payloads_are_not_coerced_or_persisted(store):
    for patch in (
        {"body": "  "}, {"title": 1}, {"state": "done"}, {"source": "forged"},
        {"links": [{"kind": "person", "ref": ""}]}, {"links": {}},
        {"links": [{"kind": "unknown", "ref": "1"}]}, {"conditions": None},
        {"conditions": [{"kind": "time", "spec": {"at": "2030-01-01T08:00:00"}}]},
        {"conditions": [{"kind": "time", "next_due_ms": True}]},
        {"conditions": [{"kind": "time", "next_due_ms": 2**65}]},
        {"conditions": [{"kind": "person", "spec": {"uid": 123}}]},
        {"conditions": [{"kind": "context", "spec": {"query": ""}}]},
        {"conditions": [{"kind": "event", "spec": {"key": "x", "value": float("nan")}}]},
        {"conditions": [{"kind": "absence", "spec": {"key": "x"}}]},
    ):
        with pytest.raises(ValueError):
            store.save({"body": "test", **patch}, expected_revision=0, source="fixture")
    for version in (False, -1, "0"):
        with pytest.raises(ValueError):
            store.save({"body": "test"}, expected_revision=version, source="fixture")
    assert store.listing()["total"] == 0


def test_failed_condition_insert_rolls_back_entire_edit(store):
    a = store.save({"body": "保留"}, expected_revision=0, source="fixture")
    db.run("""CREATE TRIGGER fail_insert BEFORE INSERT ON intention_conditions
              BEGIN SELECT RAISE(ABORT,'test failure'); END""")
    import sqlite3
    with pytest.raises(sqlite3.IntegrityError, match="test failure"):
        store.save({"id": a["id"], "title": "丢弃", "links": [{"kind": "source", "ref": "x"}],
                    "conditions": [{"kind": "time", "next_due_ms": 10}]},
                   expected_revision=1, source="fixture")
    assert store.get(a["id"], history=True) == dict(a, history=[a])
    assert db.scalar("SELECT count(*) FROM intention_links") == 0


def test_existing_database_reinit_and_snapshot_restore(zb_root, monkeypatch):
    from zhuniao import intentions as store, memory_backup
    # 以不含新表的旧 schema 创建合成库，明确不接触实际数据。
    with monkeypatch.context() as patch:
        patch.setattr(db, "SCHEMA_STATEMENTS",
                      tuple(s for s in db.SCHEMA_STATEMENTS if "intention" not in s))
        assert db.init_schema() == db.SCHEMA_VERSION
        tid = tasks.create("已存在", who="fixture")["tid"]
        assert not db.table_columns("intentions")
    db.init_schema()
    assert store.listing()["total"] == 0
    a = store.save({"body": "备份", "conditions": [{"kind": "person", "spec": {"uid": "42"}}]},
                   expected_revision=0, source="fixture")
    b = store.save({"id": a["id"], "body": "恢复"}, expected_revision=1, source="operator")
    assert db.init_schema() == db.SCHEMA_VERSION
    restored = zb_root / "restored.db"
    info = memory_backup._snapshot_db(db.db_path(), restored, lambda: None)
    assert info["rows"]["intention_versions"] == 2
    db.bind_db(restored)
    db.init_schema()
    assert tasks.get(tid)["goal"] == "已存在"
    assert store.get(a["id"], history=True) == dict(b, history=[a, b])
