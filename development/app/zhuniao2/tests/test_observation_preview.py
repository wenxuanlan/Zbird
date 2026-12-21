"""预览经过正式取数边界，但只有调用者收到一次短结果。使用临时库、工作区与假 HTTP。"""
import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from hashlib import sha256
import json
import os

import httpx
import pytest

from zhuniao import config, db, execution, observations as store, outbound_gate, tools, work_events
from test_observations import register
from test_observation_skills import run_jobs


URL = "https://fixture.invalid/catalog"
MARK = "不应出现在回执里的合成原文"
PICK = '{"steps":[{"op":"json"},{"op":"get","path":["items"]}]}'


@pytest.fixture
def root(zb_db, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("不应发起请求")

    monkeypatch.setattr(httpx.AsyncClient, "stream", forbidden)
    folder = zb_db / "workspace"
    folder.mkdir()
    config.patch_config(dict(workspace_dir=str(folder), observation_urls=[URL]), persist=False)
    (folder / "catalog.json").write_text(json.dumps({"items": ["一", "二"], "extra": MARK}), encoding="utf-8")
    (folder / "pick.json").write_text(PICK, encoding="utf-8")
    with outbound_gate.standalone_session():
        yield folder


def auth(*names):
    return execution.service_context("fixture", "private:8", names={"observations", *names})


def preview(rule, ctx=None, **other):
    return tools.call_tool("observations", dict(action="preview", rule=rule, **other),
                           context=ctx or auth("read_file", "web_read"))


def test_local_preview_reads_once_shows_only_result_and_writes_no_observation_state(root, monkeypatch):
    from zhuniao import observation_program as program
    opened = []

    def track(path, mode):
        opened.append(path.name)
        return open(path, mode)

    monkeypatch.setattr(program, "open", track, raising=False)
    result = preview(dict(source_ref="catalog.json", script_path="pick.json"), auth("read_file"))
    assert result["ok"], result
    assert opened == ["pick.json", "catalog.json"]
    assert '["一","二"]' in result["text"] and MARK not in str(result)
    assert all(s in result["text"] for s in ("外部数据", "2 项", "未截断", "未登记", "基线"))
    assert result["payload"] == dict(script_version=sha256(PICK.encode()).hexdigest(), total=2, truncated=False)
    assert not store.listing() and not db.scalar("SELECT count(*) FROM observation_runs")
    assert not db.scalar("SELECT count(*) FROM intention_events")
    assert not db.scalar("SELECT count(*) FROM meta WHERE key LIKE 'observation_trial:%'")
    assert '["一","二"]' not in str(work_events.list_events())
    assert MARK not in str(db.rows("SELECT args,result,error FROM tool_calls"))


def test_preview_is_bounded_without_pagination_even_for_raw_json(root):
    (root / "catalog.json").write_text(json.dumps(["长" * 2000, MARK, 3]), encoding="utf-8")
    result = preview(dict(source_ref="catalog.json"))
    assert result["ok"] and "长" in result["text"] and len(result["text"]) <= 800 and MARK not in str(result)
    assert "已截断" in result["text"] and "3 项" in result["text"] and "offset" not in result["text"]
    assert result["payload"]["truncated"] is True and result["payload"]["total"] == 3
    assert "next_offset" not in result["payload"] and "page_version" not in result["payload"]


def test_preview_rejects_extra_or_ambiguous_fields_before_reading(root, monkeypatch):
    from zhuniao import observation_jobs as jobs
    monkeypatch.setattr(jobs, "read_source", lambda job: pytest.fail("参数错误不取数"))
    rule = dict(source_ref="catalog.json")
    for more in (dict(offset=0), dict(limit=6), dict(page_version=""), dict(text="样本"), dict(id="i"),
                 dict(observation_id="o"), dict(run_id="r"), dict(script_path="pick.json"),
                 dict(expected_revision=0), dict(interval_ms=1), dict(headers={})):
        assert preview(rule, **more).get("error_code") == "invalid_preview", more
    for bad in (None, {}, dict(source_ref=""), dict(rule, state="paused"), dict(rule, initial=True),
                dict(rule, interval_ms=1), dict(rule, mode="fact"), dict(rule, program={}),
                dict(rule, script_path=None), dict(rule, skill_id="x"), dict(rule, skill_revision=1),
                dict(rule, skill_id="x", skill_revision=1, script_path="")):
        assert preview(bad).get("error_code") == "invalid_preview", bad


def test_pinned_preview_uses_verified_snapshot_and_rechecks_dependency(root, monkeypatch):
    from zhuniao import skills, observation_program
    skill = skills.save(dict(title="条目", purpose="只取条目", script_path="pick.json",
                             dependencies=["write_file"], samples=[dict(text='{"items":[1]}', expected=[1])]),
                        expected_revision=0, source="fixture")
    rule = dict(source_ref="catalog.json", skill_id=skill["skill_id"], skill_revision=1)
    (root / "pick.json").unlink()
    result = preview(rule, auth("read_file"))
    assert result["ok"] and '["一","二"]' in result["text"] and MARK not in str(result)
    assert result["payload"]["script_version"] == skill["script_version"]
    evaluate = observation_program.evaluate

    def changed(*args):
        monkeypatch.delitem(tools.TOOLS, "write_file")
        return evaluate(*args)

    monkeypatch.setattr(observation_program, "evaluate", changed)
    for _ in range(2):
        denied = preview(rule)
        assert not denied["ok"] and denied["error_code"] == "skill_unavailable"
        assert "一" not in str(denied.get("payload"))


def test_preview_never_reads_an_unapproved_source_or_borrows_permissions(root, monkeypatch):
    from zhuniao import observation_jobs as jobs
    monkeypatch.setattr(jobs, "read_source", lambda job: pytest.fail("拒绝后仍取数"))
    bad = preview(dict(source_ref=URL + "?q=" + MARK))
    assert not bad["ok"] and MARK not in str(bad)
    assert "允许持续观察的公开 HTTPS 地址" in bad["text"] and "来源与时效" in bad["text"]
    for rule, ctx in ((dict(source_ref=URL), auth("read_file")),
                      (dict(source_ref=URL, script_path="pick.json"), auth("web_read")),
                      (dict(source_ref="catalog.json"), auth("web_read")),
                      (dict(source_ref="../catalog.json"), auth("read_file"))):
        assert not preview(rule, ctx)["ok"]
    trial = tools.call_tool("observations", dict(action="test", rule=dict(source_ref=URL), text='"样本"'),
                            context=auth())
    assert trial["ok"] and "样本" in trial["text"]


def test_https_uses_current_gate_and_context_for_one_get(root, monkeypatch):
    token = outbound_gate.current_operation()
    ctx = auth("web_read")
    calls = []

    @asynccontextmanager
    async def stream(client, method, url, **kwargs):
        calls.append((method, url, execution.current() is ctx, outbound_gate.current_operation() is token,
                      token.gate.snapshot()["inflight"], client.trust_env, client.follow_redirects))
        yield httpx.Response(200, stream=httpx.ByteStream(b'["one","two"]'))

    monkeypatch.setattr(httpx.AsyncClient, "stream", stream)
    monkeypatch.setattr(execution, "service_context", lambda *a, **kw: pytest.fail("不可新建授权"))
    result = preview(dict(source_ref=URL), ctx)
    assert result["ok"] and '["one","two"]' in result["text"], result
    assert calls == [("GET", URL, True, True, 1, False, False)]
    assert not token.gate.snapshot()["inflight"]
    token.gate.check(token)


@pytest.mark.parametrize("change", ["remove_restore", "stop_accepting"])
def test_revoke_during_http_client_setup_prevents_get(root, monkeypatch, change):
    enter = httpx.AsyncClient.__aenter__
    calls = []

    async def changing(client):
        if change == "stop_accepting":
            outbound_gate.current_operation().gate.stop_accepting()
        else:
            config.patch_config(dict(observation_urls=[]), persist=False)
            config.patch_config(dict(observation_urls=[URL]), persist=False)
        return await enter(client)

    @asynccontextmanager
    async def stream(client, method, url, **kwargs):
        calls.append((method, url))
        yield httpx.Response(200, stream=httpx.ByteStream(b'["late"]'))

    monkeypatch.setattr(httpx.AsyncClient, "__aenter__", changing)
    monkeypatch.setattr(httpx.AsyncClient, "stream", stream)
    result = preview(dict(source_ref=URL))
    assert not result["ok"] and result["error_code"] == "cancelled" and not calls


@pytest.mark.parametrize("change", ["remove_restore", "gate", "permission", "timeout"])
def test_preview_discards_inflight_result_on_change_or_timeout(root, monkeypatch, change):
    from zhuniao import observation_jobs as jobs
    token = outbound_gate.current_operation()
    revoked = set()
    ctx = replace(auth("web_read"), permission_check=lambda name: name not in revoked)
    cancelled = []

    async def blocked(job):
        if change == "remove_restore":
            config.patch_config(dict(observation_urls=[]), persist=False)
            config.patch_config(dict(observation_urls=[URL]), persist=False)
        elif change == "gate":
            token.gate.revoke(token)
        elif change == "permission":
            revoked.add("web_read")
        try:
            await asyncio.sleep(1)
        except asyncio.CancelledError:
            cancelled.append(True)
            raise
        return json.dumps(MARK)

    monkeypatch.setattr(jobs, "read_source", blocked)
    if change == "timeout":
        monkeypatch.setattr(jobs, "TIMEOUT_S", 0.1)
    result = preview(dict(source_ref=URL), ctx)
    assert not result["ok"] and cancelled == [True] and MARK not in str(result)
    if change == "timeout":
        assert result["error_code"] == "timeout"


def test_preview_rejects_sync_call_inside_event_loop_without_starting_io(root):
    async def main():
        result = preview(dict(source_ref=URL))
        assert not result["ok"] and "工作线程" in result["text"]

    asyncio.run(main())


def test_preview_diagnostics_hide_raw_source_and_exception(root, monkeypatch):
    from zhuniao import observation_program
    (root / "catalog.json").write_text(json.dumps({"other": MARK}), encoding="utf-8")
    result = preview(dict(source_ref="catalog.json", script_path="pick.json"))
    assert not result["ok"] and "第 2 步 get" in result["text"] and MARK not in str(result)
    assert result["payload"]["diagnostic"]["reason"] == "缺少键或下标"
    assert result["payload"]["script_version"] == sha256(PICK.encode()).hexdigest()

    def unexpected(*args):
        raise ValueError(MARK)

    monkeypatch.setattr(observation_program, "evaluate", unexpected)
    failed = preview(dict(source_ref="catalog.json"))
    assert not failed["ok"] and MARK not in str(failed)
    assert not db.scalar("SELECT count(*) FROM meta WHERE key LIKE 'observation_trial:%'")


@pytest.fixture
def fresh_rule(root):
    config.patch_config(dict(intention_wake_enabled=True), persist=False)
    (root / "pick.json").write_text(json.dumps(dict(json.loads(PICK), max_age_ms=60_000)), encoding="utf-8")
    return dict(source_ref="catalog.json", script_path="pick.json")


def test_scheduled_stale_source_never_replaces_good_baseline(root, fresh_rule):
    saved = register(store, **fresh_rule)
    run_jobs(100)
    (root / "catalog.json").write_text(json.dumps({"items": [MARK]}), encoding="utf-8")
    os.utime(root / "catalog.json", (1_600_000_000, 1_600_000_000))
    run_jobs(200)
    row = store.get(saved["observation_id"])
    assert row["last_error"] == "stale_source" and row["baseline"] == ["一", "二"]
    assert row["failure_count"] == 1


def test_preview_checks_local_freshness_and_rejects_remote_constraint_without_get(root, fresh_rule):
    assert preview(fresh_rule)["ok"]
    os.utime(root / "catalog.json", (1_600_000_000, 1_600_000_000))
    failed = preview(fresh_rule)
    assert not failed["ok"] and failed["error_code"] == "stale_source" and MARK not in str(failed)
    denied = preview(dict(fresh_rule, source_ref=URL))
    assert not denied["ok"] and "max_age_ms" in denied["text"]
