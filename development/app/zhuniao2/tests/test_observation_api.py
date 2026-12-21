"""合成输入的规则管理、试跑、回执与主会话隔离。"""
from contextlib import nullcontext
from dataclasses import replace
import json

import pytest
from fastapi.testclient import TestClient

from zhuniao import brain, config, db, execution, intentions, llm, tools, work_context, work_events
from test_daily_impressions_runtime import reply, runtime

URL = "/api/zb/observations"
MARK = "只在材料里出现的合成值"


@pytest.fixture
def rule(zb_db):
    folder = zb_db / "workspace"
    folder.mkdir(exist_ok=True)
    config.patch_config(dict(workspace_dir=str(folder), webapi_token="fixture-token"), persist=False)
    (folder / "source.json").write_text('{"n":"A"}', encoding="utf-8")
    (folder / "pick.json").write_text('{"steps":[{"op":"json"},{"op":"get","path":["n"]}]}',
                                     encoding="utf-8")
    intent = intentions.save(dict(body="追踪合成版本",
                                  conditions=[dict(kind="event", spec={"key": "version"})]),
                             expected_revision=0, source="fixture")
    return dict(id=intent["id"], revision=1, condition_id=intent["conditions"][0]["condition_id"],
                source_ref="source.json", script_path="pick.json", mode="fact", interval_ms=60_000,
                next_due_ms=100)


@pytest.fixture
def client(rule):
    from zhuniao.outbound_gate import OutboundGate
    from zhuniao.service.app import create_app
    from zhuniao.service.manual import ManualOwner

    app = create_app()
    app.router.lifespan_context = lambda _: nullcontext()
    app.state.manual_owner = ManualOwner(gate=OutboundGate("service"))
    with TestClient(app, headers={"x-zb-token": "fixture-token"}) as api:
        yield api


def auth(*names):
    return execution.service_context("fixture", "private:8", names={"observations", *names})


def call(action, ctx=None, **kwargs):
    return tools.call_tool("observations", dict(action=action, **kwargs), context=ctx or auth("read_file"))


def test_tool_and_api_share_revisions_and_conflicts(rule, client):
    assert client.get(URL, headers={"x-zb-token": "wrong"}).status_code == 401
    assert client.get(URL + "/missing").status_code == 404
    assert client.get(URL).json() == {"items": []}
    for wrong in ({"rule": rule}, {"rule": rule, "expected_revision": False},
                  {"rule": rule, "expected_revision": 0, "source": "fake"},
                  {"rule": dict(rule, source="fake"), "expected_revision": 0}):
        assert client.post(URL, json=wrong).status_code == 422
    created = client.post(URL, json={"rule": rule, "expected_revision": 0})
    assert created.status_code == 200, created.text
    oid = created.json()["observation_id"]
    row, = client.get(URL, params={"id": rule["id"]}).json()["items"]
    assert row["observation_id"] == oid and "program" not in row and "baseline" not in row
    assert client.get(URL, params={"id": "else"}).json()["items"] == []
    assert "pick.json" in call("get", observation_id=oid)["text"]
    assert oid in call("list", id=rule["id"])["text"]
    patch = dict(observation_id=oid, state="paused")
    result = call("save", expected_revision=1, rule=patch, source="fake", actor="fake", where_key="fake")
    assert result["ok"], result
    current = client.get(URL + "/" + oid).json()
    assert current["state"] == "paused" and current["rule_revision"] == 2
    assert "fixture" in current["source"] and "fake" not in current["source"]
    stale = dict(rule=patch, expected_revision=1)
    assert not call("save", **stale)["ok"]
    conflict = client.post(URL, json=stale)
    assert conflict.status_code == 409 and conflict.json()["current"]["rule_revision"] == 2
    client.portal.call(client.app.state.manual_owner.begin_closing)
    assert client.post(URL, json=stale).status_code == 503


def test_source_permissions_and_workspace_change(rule, tmp_path):
    assert not call("save", auth(), expected_revision=0, rule=rule)["ok"]
    assert not call("test", auth(), script_path="pick.json", text='{"n":"A"}')["ok"]
    config.patch_config({"observation_urls": ["https://fixture.invalid/a"]}, persist=False)
    remote = dict(rule, source_ref="https://fixture.invalid/a")
    assert not call("save", auth("read_file"), expected_revision=0, rule=remote)["ok"]
    assert not call("save", auth("web_read"), expected_revision=0, rule=remote)["ok"]
    fake = replace(tools.TOOLS["read_file"], source="plugin", handler=lambda **kw: "")
    ctx = auth("read_file")
    assert not call("save", replace(ctx, grants={**ctx.grants, "read_file": fake}),
                    expected_revision=0, rule=rule)["ok"]
    assert not call("save", ctx, expected_revision=0, rule=dict(rule, source="fake"))["ok"]
    assert call("save", auth("web_read", "read_file"), expected_revision=0, rule=remote)["ok"]
    config.patch_config({"workspace_dir": str(tmp_path / "else")}, persist=False)
    assert not call("test", ctx, script_path="pick.json", text='{"n":"A"}')["ok"]


@pytest.mark.parametrize("state,label", [
    ("paused", "意向已暂停"), ("closed", "意向已结束"), ("old", "未绑定当前意向"), ("rule", "规则已暂停"),
])
def test_summary_does_not_present_disabled_or_stale_rules_as_scheduled(rule, client, state, label):
    oid = call("save", rule=rule, expected_revision=0)["payload"]["observation_id"]
    key = rule["id"]
    active = call("list", id=key)["text"]
    assert "待基线" in active and "下次=100" in active
    if state == "rule":
        assert call("save", rule=dict(observation_id=oid, state="paused"), expected_revision=1)["ok"]
    else:
        edit = ({"conditions": [dict(kind="event", spec={"key": "another"})]} if state == "old"
                else {"state": state})
        intentions.save(dict(id=key, **edit), expected_revision=1, source="fixture")
    row, = client.get(URL, params={"id": key}).json()["items"]
    assert row["current_revision"] == (1 if state == "rule" else 2)
    assert row["revision"] == (1 if state in ("old", "rule") else 2)
    assert row["intention_state"] == ("active" if state in ("old", "rule") else state)
    for params in ({}, {"id": key}):
        result = call("list", **params)
        assert result["ok"] and label in result["text"] and oid in result["text"]
        assert all(part not in result["text"] for part in ("active", "待基线", "下次="))


def test_historical_result_uses_its_own_source_not_the_replacement(rule):
    from zhuniao import observations as store
    url = "https://fixture.invalid/changes"
    config.patch_config({"observation_urls": [url]}, persist=False)
    ctx = auth("read_file", "web_read")
    saved = call("save", ctx, rule=dict(rule, source_ref=url), expected_revision=0)
    oid = saved["payload"]["observation_id"]
    rid = store.claim_due(100)["run_id"]
    store.apply_sample(oid, 1, rid, dict(ok=True, value=MARK, elapsed_ms=10, finished_ms=110))
    assert not call("save", auth("read_file"), rule=dict(observation_id=oid, interval_ms=30_000),
                    expected_revision=1)["ok"]
    assert call("save", ctx, rule=dict(observation_id=oid, source_ref="source.json"), expected_revision=1)["ok"]
    assert MARK not in call("get", auth("read_file"), observation_id=oid)["text"]
    assert not call("result", auth("read_file"), run_id=rid)["ok"]
    assert MARK in call("result", ctx, run_id=rid)["text"]
    config.patch_config({"observation_urls": []}, persist=False)
    assert not call("result", ctx, run_id=rid)["ok"]


def test_rule_page_cannot_mix_different_baselines_of_the_same_revision(rule):
    from zhuniao import observations as store
    oid = call("save", rule=rule, expected_revision=0)["payload"]["observation_id"]
    for stamp in (100, 60100):
        rid = store.claim_due(stamp)["run_id"]
        store.apply_sample(oid, 1, rid, dict(ok=True, value="甲" * 3800 + str(stamp),
                                           elapsed_ms=5, finished_ms=stamp + 5))
        if stamp == 100:
            first = call("get", observation_id=oid)["payload"]
            params = dict(observation_id=oid, offset=first["next_offset"], page_version=first["page_version"])
            assert params["offset"] and call("get", **params)["ok"]
    assert not call("get", **params)["ok"]
    first = call("runs", observation_id=oid, limit=1)
    assert rid in first["text"] and first["payload"]["next_offset"] == 1
    assert rid not in call("runs", observation_id=oid, limit=1, offset=1)["text"]


def test_trial_has_no_baseline_and_results_are_paged_and_traceable(rule, client):
    from zhuniao import observations as store
    ctx = auth("read_file")
    text = json.dumps({"n": MARK}, ensure_ascii=False)
    trial = call("test", ctx, script_path="pick.json", text=text)
    assert trial["ok"] and MARK in trial["text"] and store.listing() == []
    assert trial["payload"]["trial_status"] == "passed"
    missing = call("test", ctx, script_path="pick.json", text="missing")
    assert not missing["ok"] and missing["payload"]["trial_status"] == "failed"
    assert not db.scalar("SELECT count(*) FROM meta WHERE key LIKE 'observation_trial:%'")
    made = call("save", ctx, rule=rule, expected_revision=0)
    assert made["ok"], made
    oid = made["payload"]["observation_id"]
    job = store.claim_due(100)
    rid = job["run_id"]
    value = MARK + "甲" * 3800 + "材料末尾"
    store.apply_sample(oid, 1, rid, dict(ok=True, value=value, elapsed_ms=25, finished_ms=101))
    assert not call("result", auth(), run_id=rid)["ok"]
    summary = call("runs", ctx, observation_id=oid)
    assert summary["ok"] and rid in summary["text"] and MARK not in str(summary)
    assert MARK not in str(call("list", ctx))
    assert MARK not in str(client.get(URL).json())
    assert client.get(URL + "/" + oid).json()["runs"][0]["run_id"] == rid
    path = f"{URL}/{oid}/runs/{rid}"
    assert client.get(path, headers={"x-zb-token": "wrong"}).status_code == 401
    assert client.get(f"{URL}/another/runs/{rid}").status_code == 404
    assert client.get(f"{URL}/{oid}/runs/missing").status_code == 404
    evidence = client.get(path).json()
    assert evidence["value"] == value and evidence["rule_revision"] == 1
    assert evidence["run_id"] == rid and evidence["observation_id"] == oid
    assert "workspace_key" not in evidence and "program" not in evidence
    assert store.get(oid)["rule_revision"] == 1 and len(store.runs(oid)) == 1
    first = call("result", ctx, run_id=rid)
    assert first["ok"] and MARK in first["text"] and len(first["text"]) <= 3600
    offset = first["payload"]["next_offset"]
    assert offset and f"offset={offset}" in first["text"]
    assert "材料末尾" in call("result", ctx, run_id=rid, offset=offset)["text"]
    assert not call("result", ctx, run_id=rid, offset=True)["ok"]
    events = work_events.list_events()["events"]
    assert MARK not in str(events)
    assert any(e["run_id"] == ctx.id and e["details"].get("observation_id") == oid
               and e["details"].get("run_id") == rid for e in events)
    llm._log_call("fixture", [dict(role="tool", name="observations", content=MARK)], MARK, 3)
    assert MARK not in str(db.rows("SELECT args,result FROM tool_calls"))


def test_bound_trial_can_be_reopened_without_saving_input_or_registering(rule, client, zb_db):
    from zhuniao import observation_program

    key = rule["id"]
    program = {"steps": [{"op": "lines"}, {"op": "contains", "text": MARK},
                         {"op": "between", "start": "秘密标记", "end": "结束"}]}
    path = zb_db / "workspace" / "private.json"
    path.write_text(json.dumps(program, ensure_ascii=False), encoding="utf-8")
    bad = call("test", id=key, revision=99, script_path=path.name, text="秘密标记" + MARK + "结束")
    diagnostic = dict(step=3, op="between", expected="文本", actual="列表", reason="输入类型不符")
    assert not bad["ok"] and bad["payload"] == dict(id=key, revision=1, diagnostic=diagnostic, trial_status="failed")
    assert "第 3 步" in bad["text"] and "get" in bad["text"] and "试跑" in bad["text"]
    for forged in (dict(diagnostic, step=True), dict(diagnostic, expected=[]),
                   dict(diagnostic, op=MARK), dict(diagnostic, reason=MARK), dict(diagnostic, value=MARK)):
        assert not observation_program.diagnostic_text(forged)

    def listing():
        return client.get(URL, params={"id": key}).json()

    trial = listing()["trial"]
    assert trial["updated_ms"] > 0
    assert trial == dict(id=key, revision=1, status="failed", diagnostic=diagnostic, updated_ms=trial["updated_ms"])
    failed, = db.rows("SELECT value FROM meta WHERE key LIKE 'observation_trial:%'")
    assert json.loads(failed["value"]) == dict(status="failed", diagnostic=diagnostic)
    assert listing()["items"] == []
    assert not client.get(URL, params={"id": "other"}).json().get("trial")
    assert call("test", text='"无绑定"')["ok"]
    assert not call("test", auth(), id=key, script_path=path.name, text=MARK)["ok"]
    assert not call("test", id=key, text='"错误续页"', offset=1)["ok"]
    recalled = call("list", id=key)
    assert recalled["payload"]["trial"] == trial
    assert "试跑失败" in recalled["text"] and "第 3 步" in recalled["text"] and "between" in recalled["text"]
    assert "没有登记观察规则" in recalled["text"]
    assert MARK not in str(call("list"))
    assert not db.scalar("SELECT count(*) FROM observation_runs")
    assert not db.scalar("SELECT count(*) FROM intention_events")
    assert call("test", id=key, text=json.dumps(MARK))["ok"]
    latest = listing()["trial"]
    assert latest["status"] == "ok" and "diagnostic" not in latest
    assert "试跑通过" in call("list", id=key)["text"] and not listing()["items"]
    records = db.rows("SELECT key,value FROM meta WHERE key LIKE 'observation_trial:%'")
    assert len(records) == 1
    assert json.loads(records[0]["value"]) == {"status": "ok"}
    for secret in (MARK, "秘密标记", path.name):
        assert secret not in str([bad, recalled, records, latest, work_events.list_events()])
    intentions.save({"id": key, "body": "改动意向"}, expected_revision=1, source="fixture")
    assert not listing().get("trial") and "试跑通过" not in call("list", id=key)["text"]


def test_only_first_evaluation_marks_a_trial_not_reads_preparation_or_continuation(rule, zb_db):
    key = rule["id"]
    sample = json.dumps("A" * 3000)
    first = call("test", id=key, text=sample)
    assert first["ok"] and first["payload"]["trial_status"] == "passed"
    receipt = call("list", id=key)["payload"]["trial"]
    page = call("test", id=key, text=sample, offset=first["payload"]["next_offset"],
                page_version=first["payload"]["page_version"])
    assert page["ok"]
    invalid = zb_db / "workspace" / "broken.json"
    invalid.write_text(json.dumps({"steps": [{"op": MARK}]}), encoding="utf-8")
    malformed = call("test", id=key, script_path=invalid.name, text=MARK)
    assert not malformed["ok"] and "试跑准备失败" in malformed["text"] and MARK not in str(malformed)
    assert malformed["payload"]["diagnostic"]["step"] == 1
    missing = call("test", id=key)
    assert not missing["ok"] and "试跑准备失败" in missing["text"]
    for result in (page, malformed, missing, call("list", id=key), call("test", id=MARK, text=sample),
                   call("test", id=key, text=sample, script_path="missing.json"),
                   call("test", auth(), id=key, text=sample, script_path="pick.json"),
                   call("test", id=key, offset=1, text=MARK)):
        assert "trial_status" not in (result["payload"] or {})
    assert call("list", id=key)["payload"]["trial"] == receipt


def test_unexpected_trial_errors_and_damaged_receipts_never_echo_material(rule, monkeypatch):
    from zhuniao import observation_program

    def unexpected(*args):
        raise ValueError(MARK)

    key = rule["id"]
    with monkeypatch.context() as read:
        read.setattr(observation_program, "load_program", unexpected)
        unreadable = call("test", id=key, text=MARK)
    assert not unreadable["ok"] and MARK not in str(unreadable) and "trial_status" not in unreadable["payload"]
    assert not db.meta_get(f"observation_trial:{key}:1")
    monkeypatch.setattr(observation_program, "evaluate", unexpected)
    bad = call("test", id=key, text=MARK)
    assert not bad["ok"] and MARK not in str(bad)
    meta_key = f"observation_trial:{key}:1"
    assert json.loads(db.meta_get(meta_key)) == {"status": "failed"}
    db.meta_set(meta_key, json.dumps(dict(status="failed", diagnostic={"reason": MARK}, body=MARK), ensure_ascii=False))
    assert MARK not in str(call("list", id=key))
    db.meta_set(meta_key, MARK)
    assert call("list", id=key)["ok"] and not call("list", id=key)["payload"].get("trial")


def test_trial_does_not_replace_a_formal_baseline_or_add_a_formal_run(rule, client):
    from zhuniao import observations as store

    oid = call("save", rule=rule, expected_revision=0)["payload"]["observation_id"]
    job = store.claim_due(100)
    store.apply_sample(oid, 1, job["run_id"], dict(ok=True, value=MARK, finished_ms=103, elapsed_ms=3))
    assert not call("test", id=rule["id"], text=MARK)["ok"]
    assert call("test", id=rule["id"], text='"另一个样本"')["ok"]
    response = client.get(URL, params={"id": rule["id"]}).json()
    row, = response["items"]
    assert row["last_run_status"] == "baseline" and row["last_run_ms"] == 103
    assert response["trial"]["status"] == "ok" and MARK not in str(response)
    assert store.get(oid)["baseline"] == MARK and len(store.runs(oid)) == 1


def test_trial_does_not_invalidate_delivery_and_a_plugin_cannot_claim_exemption(rule, monkeypatch):
    from zhuniao import task_scene, work_runs
    invalid = []
    monkeypatch.setattr(work_runs, "get", lambda _: {"tid": "job", "owner": "fixture"})
    monkeypatch.setattr(task_scene, "invalidate", invalid.append)
    assert call("test", script_path="pick.json", text='{"n":"A"}')["ok"]
    assert call("list")["ok"] and not invalid
    fake = replace(tools.TOOLS["observations"], source="plugin", handler=lambda action: "ok")
    ctx = execution.ExecutionContext("fixture", "", {"observations": fake})
    assert tools.call_spec(fake, {"action": "list"}, context=ctx)["ok"] and invalid == ["job"]
    assert call("save", rule=rule, expected_revision=0)["ok"] and invalid == ["job", "job"]


@pytest.mark.parametrize("delegated", [False, True])
def test_trial_material_is_live_only_for_this_origin(runtime, rule, delegated):
    ctx = auth("read_file")
    answers = iter([reply(calls=[("observations", dict(action="test", script_path="pick.json",
                                                        text=json.dumps({"n": MARK}, ensure_ascii=False)))]),
                    reply("完成"), reply("下一轮")])
    requests, saved = [], []
    def model(messages, **kw):
        requests.append(str(messages))
        return next(answers)
    if delegated:
        ctx = ctx.delegated_child(["observations", "read_file"])
        result = brain.think("试跑", context=ctx, dependencies=runtime.dependencies(model),
                             messages=[dict(role="user", content="试跑")], return_conversation=True,
                             conversation_checkpoint=lambda rows: saved.append(str(rows)))
        saved.append(result.conversation)
    else:
        runtime.model = model
        result = runtime.submit_wait_sync("试跑", context=ctx)
        saved.append(work_context.load_shared())
        other = execution.service_context("other", "private:9", names={"observations", "read_file"})
        assert not runtime.submit_wait_sync("另一条消息", context=other).error
        assert MARK not in requests[2]
    assert not result.error and MARK in requests[1]
    assert MARK not in str(result.calls) and MARK not in str(saved)
    assert MARK not in json.dumps(saved, ensure_ascii=False)
