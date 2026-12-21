"""从模型真正读到的手册取范例，不在测试里另写一套实现。"""
import asyncio
import json
import re

import pytest

from zhuniao import config, db, execution, tools, work_events
from zhuniao import observation_jobs, observations
from zhuniao.outbound_gate import OutboundGate


@pytest.fixture
def reader(zb_db):
    root = zb_db / "catalog"
    root.mkdir()
    config.patch_config({"workspace_dir": str(root), "intention_wake_enabled": True,
                         "observation_urls": ["https://example.invalid/catalog"]}, persist=False)
    ctx = execution.service_context("fixture", names={
        "read_method", "observations", "skills", "read_file", "web_read", "intentions"})

    def call(tool, **args):
        result = tools.call_tool(tool, args, context=ctx)
        assert result["ok"], result
        return result
    return root, call


def examples(call, section):
    page = call("read_method", name="attention", section=section)
    assert page["payload"]["next_offset"] is None
    return [json.loads(raw) for raw in re.findall(r"```json\n(.+?)\n```", page["text"], re.S)]


def test_chapter_index_and_paths_are_short(reader):
    _, call = reader
    first = call("read_method", name="attention")["text"]
    for section in ("网页清单", "来源与时效", "登记与展开", "复用个人技能", "故障定位"):
        assert section in first
        assert call("read_method", name="attention", section=section)["payload"]["next_offset"] is None
    assert "preview" in first and "test" in first and "save" in first
    assert "html_links" not in tools.TOOLS["observations"].description.splitlines()[0]


def test_web_recipe_preview_schedule_diff_and_reuse(reader, monkeypatch):
    root, call = reader
    script, sample, preview = examples(call, "网页清单")
    (root / sample["script_path"]).write_text(json.dumps(script), encoding="utf-8")
    ids = json.loads(call("observations", **sample)["text"])
    assert ids == ["/entry/1", "/entry/2"]
    source = sample["text"]
    reads = []

    class Client:
        headers = {}
        status_code = 200

        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        def stream(self, method, url, **kwargs):
            assert (method, url) == ("GET", "https://example.invalid/catalog")
            reads.append(url)
            return self

        async def aiter_raw(self):
            yield source.encode()

    monkeypatch.setattr(observation_jobs.httpx, "AsyncClient", Client)
    assert "/entry/2" in call("observations", **preview)["text"]
    assert not observations.listing() and not db.scalar("SELECT count(*) FROM observation_runs")
    receipts = work_events.list_events()["events"]
    assert any(e["kind"] == "tool_result" and e["details"].get("action") == "preview" for e in receipts)
    assert "/entry/" not in str(receipts)
    create, save = examples(call, "登记与展开")
    key = call("intentions", **create)["payload"]["id"]
    record = json.loads(call("intentions", action="get", id=key)["text"])
    save["rule"].update(id=key, revision=record["revision"], condition_id=record["conditions"][0]["condition_id"])
    oid = call("observations", **save)["payload"]["observation_id"]
    assert len(reads) == 1

    async def check():
        due = observations.get(oid)["next_due_ms"]
        job = observation_jobs.Jobs(now=lambda: due)
        assert job.tick(due, gate=OutboundGate("service"))
        await job.wait(3)
        assert not job.pending
        return observations.get_run(observations.runs(oid)[0]["run_id"])

    assert asyncio.run(check())["status"] == "baseline"
    source = '<a href="/entry/1">改名</a><a href="/entry/2">乙</a>'
    assert asyncio.run(check())["status"] == "unchanged"
    source += '<a href="/entry/4">丁</a><a href="/entry/3">丙</a>'
    changed = asyncio.run(check())
    assert changed["status"] == "changed" and changed["diff"]["added"] == ["/entry/3", "/entry/4"]
    assert len(reads) == 4 and db.scalar("SELECT count(*) FROM intention_events") == 1
    assert not any(e["kind"] == "model_request" for e in work_events.list_events()["events"])
    skill, = examples(call, "复用个人技能")
    assert call("skills", action="test", record=skill)["payload"]["verification"] == "passed"
    result = call("skills", action="save", record=skill, expected_revision=0)["payload"]
    assert result["verification"] == "passed"
    ref = dict(source_ref=preview["rule"]["source_ref"], skill_id=result["skill_id"],
               skill_revision=result["revision"])
    assert "/entry/4" in call("observations", action="preview", rule=ref)["text"]


def test_freshness_is_visible_without_returning_program(reader):
    root, call = reader
    program, = examples(call, "来源与时效")
    name = "fresh.json"
    (root / name).write_text(json.dumps(program), encoding="utf-8")
    (root / "local.json").write_text('{"version":"v1"}', encoding="utf-8")
    create, save = examples(call, "登记与展开")
    key = call("intentions", **create)["payload"]["id"]
    record = json.loads(call("intentions", action="get", id=key)["text"])
    rule = save["rule"]
    rule.update(id=key, revision=record["revision"], condition_id=record["conditions"][0]["condition_id"],
                script_path=name)
    with pytest.raises(ValueError, match="max_age_ms"):
        observations.save(rule, expected_revision=0, source="fixture")
    assert not observations.listing()
    rule["source_ref"] = "local.json"
    call("observations", **save)
    summary, = observations.listing()
    assert summary["max_age_ms"] == program["max_age_ms"] and "program" not in summary
    listing = call("observations", action="list", id=key)["text"]
    assert "工作区文件" in listing and str(program["max_age_ms"]) in listing


def test_unconfirmed_save_points_to_manual_before_retry(reader):
    _, call = reader
    _, save = examples(call, "登记与展开")
    save["rule"]["source_ref"] = "https://example.invalid/catalog?other=1"
    ctx = execution.service_context("fixture", names={"observations", "web_read", "read_file"})
    failed = tools.call_tool("observations", save, context=ctx)
    assert not failed["ok"] and not observations.listing()
    assert "来源与时效" in failed["text"] and "允许持续观察的公开 HTTPS 地址" in failed["text"]
