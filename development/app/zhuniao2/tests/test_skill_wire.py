"""Synthetic generation, real skill/QQ routing to an in-memory transport, no service."""
import json
from contextlib import contextmanager

import pytest

from catalog_helpers import directory
from test_daily_impressions_runtime import reply, runtime
from test_method_guides import menu, wire
from test_observation_api import client, rule
from test_send_image_destination import GROUP, PRIVATE, routes
from zhuniao import execution, paths, qq, tools, work_context
from zhuniao.outbound_gate import standalone_session

MARK = "ONLY_THIS_RUN_93"
REF = {"$ref": "input.where"}
DRAW = {"id": "draw", "tool": "generate_image", "args": {
    "prompt": {"$ref": "input.prompt"}, "image_model": {"$ref": "input.model"},
    "loras": {"$ref": "input.loras"}}}
POST = {"id": "post", "tool": "send_image", "args": {
    "path": {"$ref": "draw.payload.path"}, "where": REF}}
SAY = {"id": "say", "tool": "send_message", "args": {"where": REF, "text": "合成通知"}}
INPUT = dict(prompt=MARK, where=PRIVATE, model="anima", loras=["sample"])


@pytest.fixture
def studio(routes, monkeypatch):
    made = []

    def draw(prompt, image_model, loras, *, where_key=""):
        assert where_key == GROUP and prompt == MARK and image_model == "anima" and loras == ["sample"]
        path = paths.get_paths().gallery_dir / "a.png"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"synthetic")
        made.append(path.name)
        return {"ok": True, "text": "合成图片", "payload": {"path": str(path)}}

    spec = tools.ToolSpec("generate_image", "合成绘画", draw,
                          tuple(tools.Param(k, "array" if k == "loras" else "string", required=True)
                                for k in ("prompt", "image_model", "loras")),
                          source="org.zhuniao.image-generation", owner=object())
    monkeypatch.setitem(tools.TOOLS, spec.name, spec)
    return made, routes[1]


@contextmanager
def bound():
    token = qq._cv_where.set(GROUP)
    try:
        with standalone_session():
            yield execution.service_context("101", GROUP, names={
                "skills", "send_image", "send_message", "generate_image", "current_time"})
    finally:
        qq._cv_where.reset(token)


def call(ctx, **args):
    return tools.call_tool("skills", args, context=ctx)


def start(ctx, flow, key="req-01"):
    saved = call(ctx, action="save", expected_revision=0,
                 record=dict(title="绘画寄送", purpose="制作贺图", workflow=flow))
    assert saved["ok"], saved
    return dict(action="run", skill_id=saved["payload"]["skill_id"], revision=1,
                inputs=INPUT, request_id=key)


def test_method_guide_and_simulation_have_no_effects(studio):
    made, fake = studio
    with bound() as ctx:
        guide = call(ctx, action="guide")
        assert guide["ok"] and all(k in guide["text"] for k in ("generate_image", "send_image",
                                                                  "request_id", "resume", "experience_ids"))
        result = call(ctx, action="test", record=dict(
            title="寄送", purpose="绘图", workflow=[DRAW, POST],
            trial=dict(input=INPUT, mock=dict(draw=dict(ok=True, payload=dict(path="a.png")),
                                              post=dict(ok=True, emitted=True)))))
        assert result["ok"] and "completed" in result["text"], result
        assert not made and not fake.attempts
        assert not result["emitted"]


def test_flow_real_dispatch_duplicate_and_read_only_history(studio, client):
    from zhuniao import db, work_events
    made, fake = studio
    with bound() as ctx:
        args = start(ctx, [DRAW, POST, SAY])
        assert not call(ctx, **{**args, "request_id": ""})["ok"]
        assert not made
        first = call(ctx, **args)
        assert first["ok"] and first["emitted"], first
        assert first["payload"]["status"] == "completed"
        assert made == ["a.png"] and [x[:2] for x in fake.delivered] == [(PRIVATE, "image"), (PRIVATE, "text")]
        repeat = call(ctx, **args)
        assert not repeat["emitted"] and len(fake.attempts) == 2 and made == ["a.png"]
        run_id = first["payload"]["run_id"]
        status = call(ctx, action="status", run_id=run_id)
        assert status["ok"] and not status["emitted"] and "completed" in status["text"]
        assert run_id in call(ctx, action="runs", skill_id=args["skill_id"])["text"]
        assert MARK not in str(db.rows("SELECT tool,args,result,error FROM tool_calls"))
        assert MARK not in str(work_events.list_events())
        detail = client.get("/api/zb/skills/" + args["skill_id"]).json()
        assert detail["runs"][0]["run_id"] == run_id and MARK not in json.dumps(detail["runs"])


def test_expand_then_start_skill_and_receive_judgement(wire, runtime):
    ctx = execution.service_context("101", "group:51")
    args = start(ctx, [{"id": "judge", "ask": "是否记下？", "data": {"$ref": "input.prompt"}},
                       {"id": "done", "tool": "current_time"}])

    def answer():
        row = runtime.results[-1][1]["payload"]
        assert row["status"] == "waiting"
        return reply(calls=[("skills", dict(action="resume", run_id=row["run_id"],
                                             request_id="continue", answer={"decided": True}))])

    load = reply(calls=[("load_tools", {"names": ["skills"]})])
    initial, before, waiting, done = wire.run("chat", load, reply(calls=[("skills", args)]), answer, reply("已完成"), ctx=ctx)
    assert "skills" in directory(initial["messages"]) and "skills" not in menu(initial)
    assert "skills" in menu(before)
    assert "是否记下" not in str(before) and "是否记下" in str(waiting)
    assert MARK in str(waiting) and "completed" in str(done)
    assert MARK not in str(work_context.load_shared())
    other, = wire.run("task", reply("完成"))
    assert MARK not in str(other)


def test_trial_matches_the_edited_revision_or_preserves_draft(client):
    url = "/api/zb/skills"
    ctx = execution.service_context("owner", GROUP, names={"skills", "current_time"})
    args = start(ctx, [{"id": "clock", "tool": "current_time"}])
    assert client.get(url).json()["items"][0]["is_workflow"] is True
    draft = dict(record=dict(skill_id=args["skill_id"], title="试改标题"), expected_revision=1)
    assert client.post(url + "/test", json=draft).status_code == 200
    assert call(ctx, action="save", record=dict(skill_id=args["skill_id"], workflow=[
        {"id": "stop", "ask": "另一版流程"}]), expected_revision=1)["ok"]
    assert client.post(url + "/test", json=draft).status_code == 409
    assert call(ctx, action="test", **draft)["error_code"] == "revision_conflict"
    assert len(client.get(url + "/" + args["skill_id"]).json()["history"]) == 2


def test_shared_host_receipt_delegates_dispatch_and_hides_material(runtime, studio):
    made, fake = studio
    with bound() as ctx:
        args = start(ctx, [DRAW, POST])
        answers = iter([reply(calls=[("skills", args)]), reply("结束")])
        requests = []
        checks = []
        def model(messages, **kw):
            requests.append(str(messages))
            return next(answers)
        runtime.model = model
        result = runtime.submit_wait_sync("做图", context=ctx, checkpoint=checks.append)
        assert not result.error and result.spoke and made == ["a.png"], (result.error, runtime.results)
        assert [name for name, _ in runtime.results] == ["generate_image", "send_image", "skills"]
        assert checks.count("tool:skill_step") >= 2
        assert len(fake.delivered) == 1 and "completed" in requests[1]
        saved = str(work_context.load_shared()["messages"])
        assert "已发送" in saved and MARK not in saved and MARK not in str(result.calls)


def test_new_input_during_drawing_does_not_send_stale_image(runtime, studio):
    made, fake = studio
    with bound() as ctx:
        args = start(ctx, [DRAW, POST])
        answers = iter([reply(calls=[("skills", args)]), reply("已停止")])
        runtime.model = lambda *a, **kw: next(answers)
        original = runtime.dependencies

        def dependencies(model):
            deps = original(model)
            invoke = deps.dispatch

            def dispatch(spec, args, **kw):
                result = invoke(spec, args, **kw)
                if spec.name == "generate_image":
                    runtime.session.generation += 1  # 真实主会话接到打断时的代际变化
                return result

            deps.dispatch = dispatch
            return deps

        runtime.dependencies = dependencies
        runtime.submit_wait_sync("做图", context=ctx)
        assert made == ["a.png"] and not fake.attempts
        row = next(item for name, item in runtime.results if name == "skills")
        assert not row["ok"] and row["payload"]["status"] == "failed"


def test_unavailable_or_incomplete_grants_never_start_prior_effect(studio):
    made, fake = studio
    with bound() as ctx:
        args = start(ctx, [DRAW, POST])
        denied = call(ctx.narrow({"skills", "generate_image"}), **args)
        assert not denied["ok"] and not made
        for version, update in enumerate((
                {"dependencies": ["offline_missing"]},
                {"dependencies": [], "trial": {"input": INPUT, "mock": {"draw": {"ok": False}}}},
        ), 1):
            assert call(ctx, action="save", expected_revision=version,
                        record={"skill_id": args["skill_id"], **update})["ok"]
            blocked = call(ctx, **{**args, "request_id": "req-block-" + str(version), "revision": version + 1})
            assert not blocked["ok"] and not made and not fake.attempts


def test_unknown_image_stops_inner_and_outer_calls(runtime, studio):
    _, fake = studio
    fake.fail_on = "image"
    with bound() as ctx:
        args = start(ctx, [DRAW, POST, SAY])
        def model(*a, **kw):
            return reply(calls=[("skills", args), ("current_time", {})])
        runtime.model = model
        result = runtime.submit_wait_sync("合成", context=ctx)
        assert "qq_result_unknown" in result.error, (result.error, runtime.results)
        assert len(fake.attempts) == 1 and not fake.delivered
        assert all(name != "current_time" for name, _ in runtime.results)
        assert "结果未知" in str(work_context.load_shared()["messages"])
        row = next(item for name, item in runtime.results if name == "skills")
        status = call(ctx, action="status", run_id=row["payload"]["run_id"])
        assert status["ok"] and status["payload"]["status"] == "unknown"
        assert not status["emitted"] and status.get("error_code") != "qq_result_unknown"


def test_failed_caption_is_partial_not_an_invitation_to_resend(studio):
    _, fake = studio
    fake.fail_on, fake.failure = "text", {"status": "failed", "retcode": 100}
    with bound() as ctx:
        args = start(ctx, [DRAW, {**POST, "args": {**POST["args"], "say": "配文"}}, SAY])
        result = call(ctx, **args)
        assert not result["ok"] and result["emitted"], result
        assert result["payload"]["status"] == "failed" and "已发送" in result["text"]
        call(ctx, **args)
        assert len(fake.attempts) == 2 and len(fake.delivered) == 1


def test_real_files_branch_resume_old_revision_and_foreign_read(client):
    from zhuniao import config
    config.patch_config({"work_permission_mode": "workspace-write"}, persist=False)
    root = paths.get_paths().workspace_dir
    (root / "a.txt").write_text("旧版", encoding="utf8")
    (root / "b.txt").write_text("新版", encoding="utf8")
    ctx = execution.service_context("owner", GROUP, names={"skills", "read_file", "write_file"})
    flow = [
        {"id": "a", "tool": "read_file", "args": {"path": "a.txt"}},
        {"id": "b", "tool": "read_file", "args": {"path": "b.txt"}},
        {"id": "diff", "if": {"left": {"$ref": "a.payload.sha256"}, "equals": {"$ref": "b.payload.sha256"}},
         "then": "end", "else": "judge"},
        {"id": "judge", "ask": "如何处理？", "data": {"$ref": "b.payload.lines"}},
        {"id": "save", "tool": "write_file", "args": {"path": "draft.txt", "content": {"$ref": "judge.content"}}},
    ]
    args = start(ctx, flow)
    result = call(ctx, **args)
    assert result["ok"] and result["payload"]["status"] == "waiting", result
    rid = result["payload"]["run_id"]
    assert "新版" in result["text"] and not (root / "draft.txt").exists()
    other = execution.service_context("owner", PRIVATE, names={"skills", "read_file", "write_file"})
    assert not call(other, action="status", run_id=rid)["ok"]
    same = execution.service_context("owner", GROUP, names={"skills", "read_file", "write_file"})
    patch = call(same, action="save", expected_revision=1, record={
        "skill_id": args["skill_id"], "workflow": [{"id": "clock", "tool": "current_time"}]})
    assert patch["ok"], patch
    continued = call(same, action="resume", run_id=rid, request_id="continue-1", answer={"content": "新报告"})
    assert continued["ok"] and continued["payload"]["status"] == "completed", continued
    assert (root / "draft.txt").read_text(encoding="utf8") == "新报告"
    (root / "a.txt").write_text("新版", encoding="utf8")
    ended = call(same, **{**args, "request_id": "repeat-next"})
    assert ended["payload"]["status"] == "completed" and ended["payload"]["step"] == "diff"


def test_management_live_experience_labels_do_not_clone_source_body(client):
    from zhuniao import corpus, db, memory_manage
    eid = corpus.record_experience("找画风", "原始经历不可复制")
    ctx = execution.service_context("owner", GROUP, names={"skills"})
    saved = call(ctx, action="save", expected_revision=0, record={
        "experience_ids": [eid], "title": "贺图", "purpose": "选风格", "method": "找合适的画风"})
    url = "/api/zb/skills/" + saved["payload"]["skill_id"]
    view = client.get(url).json()
    assert view["experience_sources"] == [{"id": eid, "title": "找画风", "state": "current"}]
    assert "原始经历不可复制" not in str(view)
    for action, state in [("存疑", "uncertain"), ("推翻", "retracted")]:
        with db.tx() as conn:
            before = conn.execute("SELECT * FROM experiences WHERE id=?", (eid,)).fetchone()
            conn.execute("UPDATE experiences SET body=? WHERE id=?", (action + "后的结论", eid))
            after = conn.execute("SELECT * FROM experiences WHERE id=?", (eid,)).fetchone()
            memory_manage.record_revision(conn, "experiences", before, after, actor="fixture",
                                          action=action, reason="测试")
        assert client.get(url).json()["experience_sources"][0]["state"] == state


def test_learning_suggestion_only_reaches_live_source_until_revision(runtime):
    from zhuniao import db, skills, work_events
    key = skills.save(dict(title="制作生日贺图", purpose="生日贺图", method="正文按需读"),
                      source="fixture", expected_revision=0)["skill_id"]
    ctx = execution.service_context("101", GROUP, names={"learn_experience", "skills"})
    answers = iter([
        reply(calls=[("learn_experience", {"title": "生日贺图", "body": MARK})]),
        reply(calls=[("skills", {"action": "save", "record": {"skill_id": key, "state": "disabled"},
                                  "expected_revision": 1})]),
        reply("收好"), reply("完成")])
    requests = []

    def model(messages, **kw):
        requests.append(str(messages))
        return next(answers)

    runtime.model = model
    result = runtime.submit_wait_sync("记一条经验", context=ctx)
    assert not result.error and "相关技能：" + key in requests[1] and "experience_ids" in requests[1]
    assert "相关技能：" not in requests[2]
    other = execution.service_context("102", PRIVATE, names={"skills"})
    assert not runtime.submit_wait_sync("另一窗口", context=other).error
    history = str(work_context.load_shared())
    assert "记下了经验 #" in history and key not in history and key not in requests[3]
    audit = str((db.rows("SELECT args,result FROM tool_calls"), work_events.list_events(), result.calls))
    assert "相关技能：" not in audit and MARK not in audit
