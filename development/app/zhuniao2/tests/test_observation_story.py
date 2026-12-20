"""照内置方法登记；取数到意向主请求，材料只能按需展开。"""
import json
import re

import pytest

from zhuniao import config, db, execution, intention_events, method_guides, observations, tools
from test_daily_impressions_runtime import reply, runtime
from test_observations import amend, register, tick


def test_guide_sample_is_usable(runtime):
    from zhuniao import config
    config.patch_config({"work_permission_mode": "workspace-write"}, persist=False)
    guide = method_guides.get_guide("attention", "先用样本试跑")["text"]
    program, = re.findall(r'```json\n([^\n]+)\n```', guide)
    ctx = execution.service_context("fixture", "private:9",
                                    names={"write_file", "read_file", "observations", "intentions"})

    def call(name, **kwargs):
        result = tools.call_tool(name, kwargs, context=ctx)
        assert result["ok"], result
        return result

    saved = call("intentions", action="save", expected_revision=0, record={
        "body": "关注版本", "conditions": [{"kind": "event", "spec": {"key": "release"}}]})
    row = json.loads(call("intentions", action="get", id=saved["payload"]["id"])["text"])
    call("write_file", path="pick.json", content=program)
    args = dict(action="test", id=row["id"], script_path="pick.json")
    for sample in ['{"version":"A","t":1}', '{"t":2,"version":"A"}']:
        assert json.loads(call("observations", text=sample, **args)["text"]) == "A"
    assert not tools.call_tool("observations", dict(args, text='{"t":3}'), context=ctx)["ok"]
    assert not observations.listing()
    call("write_file", path="catalog.json", content='{"version":"A"}')
    rule = dict(id=row["id"], revision=row["revision"], condition_id=row["conditions"][0]["condition_id"],
                source_ref="catalog.json", script_path="pick.json", interval_ms=3600000)
    oid = call("observations", action="save", expected_revision=0, rule=rule)["payload"]["observation_id"]
    assert observations.get(oid)["program"] == json.loads(program)
    assert not observations.runs(oid)


def test_stable_runs_reference_their_value_not_todays_baseline(runtime, tmp_path):
    (tmp_path / "workspace").mkdir(exist_ok=True)
    r = register(observations)
    first = "甲" * 15000
    tick(observations, r, first)
    repeat = tick(observations, r, first)
    assert repeat["value"] == first
    tick(observations, r, "乙")
    assert observations.get_run(repeat["run_id"])["value"] == first
    assert db.scalar("SELECT count(value) FROM observation_runs") == 2


def test_changed_excerpt_to_main_and_explicit_expansion(runtime, tmp_path):
    config.patch_config({"intention_wake_enabled": True}, persist=False)
    (tmp_path / "workspace").mkdir(exist_ok=True)
    rule = register(observations, mode="semantic")
    old = "不变的合成材料" * 100
    first, change, *rest = [tick(observations, rule, line + "\n" + old)
                            for line in ["初版", "增加分屏", "增加分屏", "增加分屏"]]
    assert first["status"] == "baseline" and all(r["status"] == "unchanged" for r in rest)
    batch = intention_events.claim_batch(600)
    ctx = execution.service_context("intention:" + batch, "intention:" + batch, names={"observations", "read_file"})
    requests = []

    def model(messages, **kw):
        requests.append(str(messages))
        if len(requests) == 1:
            return reply(calls=[("observations", {"action": "result", "run_id": change["run_id"]})])
        return reply("结束")

    runtime.model = model
    assert not runtime.submit_wait_sync("自主机会", context=ctx, intention_batch=batch).error
    before, after = requests
    assert all(x in before for x in ("增加分屏", change["run_id"], "catalog.json")) and old not in before
    assert old in after and not intention_events.claim_batch(700)
    assert db.scalar("SELECT count(*) FROM intention_events WHERE status='seen'") == 1


def test_pause_and_resume_during_inference_retires_old_action(runtime, tmp_path):
    config.patch_config({"intention_wake_enabled": True}, persist=False)
    (tmp_path / "workspace").mkdir(exist_ok=True)
    rule = register(observations, initial=True)
    tick(observations, rule, "初版")
    batch = intention_events.claim_batch(500)
    ctx = execution.service_context("intention:" + batch, "intention:" + batch, names={"intentions"})

    def model(messages, **kw):
        if runtime.results:
            return reply("结束")
        paused = amend(observations, rule, state="paused")
        amend(observations, paused, state="active")
        return reply(calls=[("intentions", dict(action="save", expected_revision=0, record={"body": "过期行动"}))])

    runtime.model = model
    runtime.submit_wait_sync("自主机会", context=ctx, intention_batch=batch)
    assert not runtime.results
    assert db.scalar("SELECT count(*) FROM intentions") == 1


def test_pause_between_two_tools_rechecked_before_second(runtime, tmp_path):
    from zhuniao.brain import ThinkStopped
    from test_intention_wake import runtime as make_clock

    config.patch_config({"intention_wake_enabled": True}, persist=False)
    (tmp_path / "workspace").mkdir(exist_ok=True)
    clock, _ = make_clock([500])
    rule = register(observations, initial=True)
    run = tick(observations, rule, "初版")
    batch = intention_events.claim_batch(500)
    assert intention_events.begin(batch, [run["event_id"]], "fixture")
    intention_events.finish(batch, "seen")
    assert clock._intention_check("tool:read_file", batch)
    amend(observations, rule, state="paused")
    with pytest.raises(ThinkStopped):
        clock._intention_check("tool:write_file", batch)


@pytest.mark.parametrize("remote", [False, True])
@pytest.mark.parametrize("stage", ["before_claim", "before_begin", "after_begin"])
def test_source_revoked_before_delivery_invalidates_only_its_event(runtime, tmp_path, remote, stage):
    (tmp_path / "workspace").mkdir(exist_ok=True)
    url = "https://example.invalid/news"
    config.patch_config({"intention_wake_enabled": True, "observation_urls": [url]}, persist=False)
    r = register(observations, initial=True, source_ref=url if remote else "news.json")
    run = tick(observations, r, "不应在撤权后首次展示")
    if stage != "before_claim":
        batch = intention_events.claim_batch(500)
    if stage == "after_begin":
        assert intention_events.begin(batch, [run["event_id"]], "fixture")
    config.patch_config({"observation_urls": []} if remote else {"workspace_dir": str(tmp_path / "else")},
                        persist=False)
    if stage == "after_begin":
        intention_events.finish(batch, "seen")
        with db.ro() as conn:
            assert not observations.events_current(conn, batch, "fixture")
        assert db.scalar("SELECT status FROM intention_events") == "seen"
    else:
        if stage == "before_begin":
            assert not intention_events.begin(batch, [run["event_id"]], "fixture")
        assert not intention_events.claim_batch(600)
        assert db.scalar("SELECT status FROM intention_events") == "invalid"
    assert observations.get_run(run["run_id"])["status"] == "initial"
