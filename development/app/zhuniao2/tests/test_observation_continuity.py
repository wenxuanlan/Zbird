"""临时库里的观察换版、反馈节奏与恢复。HTTP 仅返回合成响应。"""
from contextlib import asynccontextmanager
import json

import httpx
import pytest

from zhuniao import config, db, intention_events, intentions, observations as store
from test_observation_api import MARK, URL as API, auth, call, client, rule
from test_observation_preview import URL, preview, root
from test_observation_skills import run_jobs
from test_observations import amend, evidence, register, settle, tick


def commitment(row, report):
    # 直接构造约定快照，不依赖意向编辑入口或任何收件人。
    value = None if report is None else {"report": report, "to": ""}
    db.run("""UPDATE intention_versions SET snapshot=json_set(snapshot,'$.commitment',json(?))
              WHERE id=? AND revision=?""", (json.dumps(value), row["id"], row["revision"]))


def test_api_history_follows_series_not_source_replacement_and_never_resumes(rule, client):
    local = store.save(rule, expected_revision=0, source="fixture")
    key = local["id"]

    def summary():
        item, = client.get(API, params={"id": key}).json()["items"]
        assert MARK not in str(item)
        return item

    tick(store, local, MARK)
    config.patch_config({"observation_urls": [URL]}, persist=False)
    remote = amend(store, local, source_ref=URL, script_path="", interval_ms=100, next_due_ms=200)
    fresh = summary()
    assert fresh["last_success_ms"] is fresh["last_run_status"] is fresh.get("previous_run_status") is None
    failed = tick(store, remote, None, "http_status")
    intentions.save(dict(id=key, body="只改标题说明"), expected_revision=1, source="fixture")
    item = summary()
    assert item["last_run_status"] is item["last_run_ms"] is None
    assert (item.get("previous_run_status"), item.get("previous_run_ms")) == ("failed", 205)
    assert item["last_event_status"] == "pending" and item["last_error"] == "http_status"
    active = call("list", auth(), id=key)
    assert all(s in active["text"] for s in ("本版还未运行", "failed", "205", "http_status", "下次=300"))
    assert not any(s in str(active) for s in (URL, "source.json", "pick.json", MARK))

    paused = amend(store, remote, state="paused")
    amend(store, paused, interval_ms=300)
    intentions.save(dict(id=key, state="paused"), expected_revision=2, source="fixture")
    text = call("list", auth(), id=key)["text"]
    assert "意向已暂停" in text and "规则已暂停" in text and "下次=" not in text
    intentions.save(dict(id=key, state="active"), expected_revision=3, source="fixture")
    assert not store.claim_due(100_000)
    item = summary()
    assert item["state"] == "paused" and item["previous_run_ms"] == failed["finished_ms"]
    assert item["last_event_status"] is None and not evidence()
    text = call("list", auth(), id=key)["text"]
    assert "规则已暂停" in text and "http_status" in text and "下次=" not in text


def test_current_run_hides_previous_and_other_intention_cannot_inherit_it(root):
    first = register(store)
    tick(store, first, MARK)
    edited = amend(store, first, interval_ms=500)
    assert store.listing()[0].get("previous_run_status") == "baseline"
    job = store.claim_due(200)
    current, = store.listing()
    assert current["last_run_status"] == "running"
    assert current.get("previous_run_status") is current.get("previous_run_ms") is None
    settle(store, job, MARK)
    other = intentions.save(dict(body="另一项", conditions=[dict(kind="event", spec={"key": "release"})]),
                            expected_revision=0, source="fixture")
    amend(store, edited, id=other["id"], revision=1, condition_id=other["conditions"][0]["condition_id"])
    row, = store.listing(id=other["id"])
    assert row["last_run_status"] is row.get("previous_run_status") is row.get("previous_run_ms") is None


@pytest.mark.parametrize("code,error", [(403, "http_403"), (429, "http_429"), (503, "http_status")])
def test_http_status_in_preview_and_scheduled_summary_has_no_response_or_path(root, monkeypatch, code, error):
    @asynccontextmanager
    async def stream(*args, **kwargs):
        yield httpx.Response(code, text=MARK)

    monkeypatch.setattr(httpx.AsyncClient, "stream", stream)
    config.patch_config({"intention_wake_enabled": True}, persist=False)
    result = preview(dict(source_ref=URL))
    assert result["error_code"] == error and MARK not in str(result)
    remote = register(store, source_ref=URL)
    run_jobs(100)
    assert store.get(remote["observation_id"])["last_error"] == error
    for result in (call("list", auth()), call("runs", auth("web_read"), observation_id=remote["observation_id"])):
        assert result["ok"] and error in result["text"]
        assert URL not in str(result) and MARK not in str(result)


def test_unrecognized_failure_text_is_not_a_tool_summary(root):
    row = register(store)
    tick(store, row, None, "catalog.json: " + MARK)
    for result in (call("list", auth()), call("runs", observation_id=row["observation_id"])):
        assert result["ok"] and "故障" in result["text"]
        assert MARK not in str(result) and "catalog.json" not in str(result)


def test_each_records_first_check_not_an_update_then_each_unchanged_and_change(root):
    row = register(store)
    commitment(row, "each")
    runs = [tick(store, row, s) for s in (MARK, MARK, "新版")]
    facts = evidence()
    assert [f["status"] for f in facts] == ["baseline", "unchanged", "changed"]
    assert [f["run_id"] for f in facts] == [r["run_id"] for r in runs]
    assert "首检" in facts[0]["summary"] and "无变化" in facts[1]["summary"]
    assert all(MARK not in f["summary"] for f in facts[:2])
    assert runs[2]["diff"] == {"before": MARK, "after": "新版"}
    assert store.get_run(runs[1]["run_id"])["value"] == MARK
    amend(store, row, state="paused")
    assert not intention_events.claim_batch(1000)


@pytest.mark.parametrize("report", ["changes", "each"])
def test_recovery_marks_one_fact_per_outage_without_changing_run_status(root, report):
    row = register(store)
    commitment(row, report)
    first = tick(store, row, None, "http_status")
    again = tick(store, row, None, "http_status")
    assert first["event_id"] and not again["event_id"]
    assert store.get(row["observation_id"])["next_due_ms"] == 400
    assert tick(store, row, None, "http_429")["event_id"]
    for status, value in (("baseline", "A"), ("unchanged", "A"), ("changed", '"B"' * 500)):
        run = tick(store, row, value)
        assert run["status"] == status and run["event_id"]
        fact, = [f for f in evidence() if f["run_id"] == run["run_id"]]
        assert fact["status"] == status and fact.get("recovered") is True
        assert store.get(row["observation_id"])["failure_count"] == 0
        repeat = tick(store, row, value)
        assert bool(repeat["event_id"]) is (report == "each")
        if report == "each":
            assert "recovered" not in evidence()[-1]
        else:
            assert evidence()[-1] == fact
        assert tick(store, row, None, "http_429")["event_id"]
    assert db.scalar("SELECT max(length(evidence_ref)) FROM intention_events") <= 320


def test_recovery_never_crosses_source_and_initial_stays_initial(root):
    row = register(store, initial=True)
    commitment(row, "changes")
    assert tick(store, row, None, "timeout")["event_id"]
    remote = amend(store, row, source_ref=URL)
    initial = tick(store, remote, "A")
    fact, = evidence()
    assert fact["run_id"] == initial["run_id"] and fact["status"] == "initial" and "recovered" not in fact
    assert tick(store, remote, None, "http_status")["event_id"]
    local = amend(store, remote, source_ref="catalog.json")
    assert not evidence() and store.listing()[0].get("previous_run_status") is None
    assert tick(store, local, None, "http_status")["event_id"]
    assert not tick(store, local, None, "cancelled")["event_id"]
    recovered = tick(store, local, "B")
    failed, fact = evidence()
    assert failed["status"] == "failed" and fact["run_id"] == recovered["run_id"]
    assert fact["status"] == "initial" and fact["recovered"] is True


def test_changes_without_change_is_silent_and_revision_uses_only_current_commitment(root, monkeypatch):
    from zhuniao import brain, llm

    def forbidden(*args, **kwargs):
        pytest.fail("确定性检查不调用模型")

    monkeypatch.setattr(brain, "chat", forbidden)
    monkeypatch.setattr(llm, "chat", forbidden)
    row = register(store)
    commitment(row, "changes")
    assert tick(store, row, "A")["status"] == "baseline"
    for _ in range(24):
        assert not tick(store, row, "A")["event_id"]
    assert not intention_events.claim_batch(10000)
    job = store.claim_due(2600)
    newer = intentions.save(dict(id=row["id"], body="再看看"), expected_revision=1, source="fixture")
    commitment(newer, "each")
    assert settle(store, job, "B")["status"] == "stale" and not evidence()
    assert tick(store, row, "A")["event_id"]
    cleared = intentions.save(dict(id=row["id"], body="普通想法"), expected_revision=2, source="fixture")
    commitment(cleared, None)
    assert tick(store, row, None, "timeout")["event_id"]
    assert not tick(store, row, "A")["event_id"]
    assert db.scalar("SELECT count(*) FROM tool_calls") == 0
