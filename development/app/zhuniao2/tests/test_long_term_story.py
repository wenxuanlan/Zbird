"""公开目录跟踪的端到端合成故事；无外网、真实模型或外发。"""
from contextlib import asynccontextmanager
import json

import httpx

from test_attention_handbook import reader, examples
from test_daily_impressions_runtime import reply, runtime
from test_intention_recall import events, wake
from test_observation_preview import URL, root, preview
from test_observation_skills import run_jobs
from test_observations import register, amend, tick
from zhuniao import continuity, db, intentions, observations, work_context


def test_switch_preview_denied_seen_pause_and_choose_to_resume(events, runtime, root, monkeypatch):
    script = {"steps": [{"op": "html_links", "prefix": "/entry/"}, {"op": "sort"}]}
    (root / "entries.json").write_text(json.dumps(script), encoding="utf8")
    reads = []

    @asynccontextmanager
    async def stream(client, method, url, **kwargs):
        assert method == "GET" and url == URL
        reads.append(url)
        if len(reads) == 1:
            yield httpx.Response(200, stream=httpx.ByteStream(b'<a href="/entry/1">x</a>'))
        else:
            yield httpx.Response(403)

    monkeypatch.setattr(httpx.AsyncClient, "stream", stream)
    terms = dict(report="changes", to="local:desktop")
    row = intentions.save(dict(body="每日关注合成目录", commitment=terms,
                               conditions=[dict(kind="event", spec={"key": "catalog"})]),
                          expected_revision=0, source="fixture")
    local = register(observations, row)
    tick(observations, local, ["first"])
    remote = dict(source_ref=URL, script_path="entries.json")
    assert preview(remote)["ok"]
    rule = amend(observations, local, **remote, mode="semantic", next_due_ms=200)
    run_jobs(200)
    assert len(reads) == 2 and observations.get(rule["observation_id"])["baseline"] is None
    wire = []

    def model(messages, **kwargs):
        wire.append(str(messages))
        return reply(calls=[("intentions", dict(action="save", expected_revision=1,
                    record=dict(id=row["id"], state="paused", reason="合成暂停")))])

    assert not wake(runtime, events.claim_batch(300), model).error
    assert intentions.get(row["id"])["state"] == "paused"
    health, = continuity.read()["items"]
    assert health["failed"] and health["previous_failure"] and health["error_code"] == "http_403"
    assert health["last_event"]["status"] == "seen" and health["last_event"]["receipt"] is None
    assert not observations.claim_due(10_000)
    assert "拒绝访问" in wire[0] and "无变化" not in wire[0]
    work_context.clear_shared(work_context.shared_overview()["revision"])
    assert intentions.get(row["id"])["commitment"] == terms
    assert not events.claim_batch(10_000)
    intentions.save({"id": row["id"], "state": "active"}, expected_revision=2, source="fixture")
    assert tick(observations, rule, ["/entry/1"])["status"] == "baseline"
    assert observations.listing()[0]["last_event_kind"] == "restored"
    check, = observations.runs(rule["observation_id"], 1)
    assert check["recovered"] and check["report_status"] is None
    assert len(reads) == 2
    for _ in range(24):
        assert not tick(observations, rule, ["/entry/1"])["event_id"]
    change = tick(observations, rule, ["/entry/1", "/entry/2"])
    assert change["diff"] == {"added": ["/entry/2"], "removed_count": 0}
    assert db.scalar("SELECT count(*) FROM intention_events") == 3
    assert not db.scalar("SELECT count(*) FROM commitment_reports")


def test_manual_calendar_and_feed_examples(reader):
    root, call = reader
    record, = examples(call, "日历与约定")
    key = call("intentions", **record)["payload"]["id"]
    row = intentions.get(key)
    assert row["conditions"][0]["spec"]["repeat"] == "daily"
    assert row["commitment"] == {"report": "each", "to": ""}
    program, sample = examples(call, "订阅清单")
    (root / sample["script_path"]).write_text(json.dumps(program), encoding="utf8")
    assert json.loads(call("observations", **sample)["text"]) == ["A", "B"]


def test_upgrade_has_no_implicit_conversion_or_reset(zb_db):
    old = intentions.save(dict(body="每天看一看", state="paused"), expected_revision=0, source="fixture")
    with db.tx() as conn:
        conn.execute("DROP TABLE commitment_reports")
    db.init_schema()
    db.init_schema()
    assert not db.scalar("SELECT count(*) FROM commitment_reports")
    assert intentions.get(old["id"]) == old and not continuity.read()["total"]


def test_two_catalog_pages_can_move_entries_without_proving_a_global_addition(root):
    # 两页各自成系列。不能把移到另一页的旧条目说成全站首次出现。
    row = intentions.save(dict(body="合成目录的前两页", commitment=dict(report="changes", to=""),
                         conditions=[dict(kind="event", spec={"key": k}) for k in ("page1", "page2")]),
                         expected_revision=0, source="fixture")
    first = register(observations, row, mode="semantic", next_due_ms=100)
    second = register(observations, row, condition_id=row["conditions"][1]["condition_id"],
                      mode="semantic", next_due_ms=150)
    pages = [first, second]
    before = [["A", "B"], ["C", "D"]]
    for rule, values in zip(pages, before, strict=True):
        assert tick(observations, rule, values)["status"] == "baseline"
    added = []
    for rule, values in zip(pages, [["E", "A"], ["B", "C"]], strict=True):
        run = tick(observations, rule, values)
        assert run["observation_id"] == rule["observation_id"]
        added.extend(observations.get_run(run["run_id"])["diff"]["added"])
    assert added == ["E", "B"]
    assert set(added).difference(*before) == {"E"}
