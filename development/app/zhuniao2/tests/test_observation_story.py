"""照内置方法登记；取数到意向主请求，材料只能按需展开。"""
import json
import re

import pytest

from zhuniao import config, db, execution, intention_events, method_guides, observation_program, observations, tools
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
    assert "未登记观察" in call("intentions", action="list")["text"]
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
    assert "未登记观察" not in call("intentions", action="list")["text"]
    assert not observations.runs(oid)


def test_lines_then_contains_is_still_a_list_and_guide_repairs_it(runtime):
    lines = [{"op": "lines"}, {"op": "contains", "text": "版本："}]
    broken = {"steps": [*lines, {"op": "between", "start": "版本：", "end": "；"}]}
    sample = "其他行\n版本：合成秘密；日期"
    with pytest.raises(ValueError) as exc:
        observation_program.evaluate(broken, sample)
    message = str(exc.value)
    assert all(part in message for part in ("第 3 步", "between", "期望文本", "实际列表", "输入类型不符"))
    assert "版本" not in message and "合成秘密" not in message
    guide = method_guides.get_guide("attention", "筛行后截取")["text"]
    repaired, = re.findall(r'```json\n([^\n]+)\n```', guide)
    assert observation_program.evaluate(json.loads(repaired), sample) == "合成秘密"


@pytest.mark.parametrize("steps,text,step,expected,actual,reason", [
    ([{"op": "json"}], "合成秘密", 1, "文本", "文本", "无法解析 JSON"),
    ([{"op": "json"}, {"op": "get", "path": ["合成秘密"]}], '{"x":1}', 2, "对象", "对象", "缺少键或下标"),
    ([{"op": "json"}, {"op": "get", "path": ["x", 0]}], '{"x":false}', 2, "列表", "布尔", "输入类型不符"),
    ([{"op": "lines"}, {"op": "contains", "text": "合成秘密"}], "无匹配行", 2, "非空结果", "列表", "结果为空"),
    ([{"op": "合成秘密"}], "任意", 1, "指令对象", "对象", "未知指令或参数"),
])
def test_program_failures_describe_types_not_values(steps, text, step, expected, actual, reason):
    with pytest.raises(ValueError) as exc:
        observation_program.evaluate({"steps": steps}, text)
    message = str(exc.value)
    assert "合成秘密" not in message
    assert all(part in message for part in (f"第 {step} 步", "期望" + expected, "实际" + actual, reason))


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

def test_trial_receipt_keeps_only_the_actionable_step(runtime):
    from zhuniao import paths, work_context
    script = paths.get_paths().workspace_dir / "trial.json"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(json.dumps({"steps": [{"op": "lines"}, {"op": "contains", "text": "x"},
                                          {"op": "between", "start": "x", "end": ";"}]}), encoding="utf8")
    ctx = execution.service_context("fixture", "local:task", names={"observations", "read_file"})
    runtime.model = lambda *a, **kw: reply("ok") if runtime.results else reply(calls=[
        ("observations", dict(action="test", script_path="trial.json", text="x-private-sample;"))])
    assert not runtime.submit_wait_sync("test", context=ctx).error
    history = work_context.load_shared()["messages"]
    receipt, = [m["content"] for m in history if m.get("role") == "tool"]
    assert "试跑失败" in receipt and "第 3 步" in receipt and "between" in receipt
    assert "x-private-sample" not in str(history) and "trial.json" not in str(history)

def test_source_preview_reaches_model_but_not_shared_history(runtime, tmp_path):
    from zhuniao import work_context
    root = tmp_path / "workspace"
    root.mkdir(exist_ok=True)
    (root / "local.json").write_text('["fixture-preview-only"]', encoding="utf8")
    ctx = execution.service_context("fixture", "local:task", names={"observations", "read_file"})
    requests = []

    def model(messages, **kwargs):
        requests.append(str(messages))
        if len(requests) == 1:
            return reply(calls=[("observations", dict(action="preview", rule={"source_ref": "local.json"}))])
        return reply("ok")

    runtime.model = model
    assert not runtime.submit_wait_sync("preview", context=ctx).error
    assert len(requests) == 2 and "fixture-preview-only" in requests[1]
    history = work_context.load_shared()["messages"]
    receipt, = [m["content"] for m in history if m.get("role") == "tool"]
    assert "真实来源预览成功" in receipt and "没有登记规则" in receipt
    assert "fixture-preview-only" not in str(history) and "local.json" not in str(history)


def test_invalid_trial_target_is_not_a_script_failure(runtime):
    ctx = execution.service_context("fixture", "local:task", names={"observations", "read_file"})
    runtime.model = lambda *a, **kw: reply("ok") if runtime.results else reply(calls=[
        ("observations", dict(action="test", id="missing", script_path="missing.json", text="synthetic"))])
    assert not runtime.submit_wait_sync("test", context=ctx).error
    from zhuniao import work_context
    receipt, = [m["content"] for m in work_context.load_shared()["messages"] if m.get("role") == "tool"]
    assert "试跑失败" not in receipt and "试跑通过" not in receipt and "未取得试跑结果" in receipt
