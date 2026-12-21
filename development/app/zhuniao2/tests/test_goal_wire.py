"""合成任务，经真实工作入口和主宿主，检查模型最终收到的 HTTP 正文。"""
import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
import json
import threading

import httpx
import pytest

from test_chat_windows import host, reply, wait_for
from test_task_delivery import cred
from test_task_delivery_integration import GROUP, GROUP_TEXT, PRIVATE, _tool
from zhuniao import (brain, db, execution, free_activity_runtime as fa, llm, memory,
                     message_provenance as mp, model_usage, persona, qq, task_scene, tasks, work_context, work_runs)
from zhuniao.outbound_gate import OutboundGate
from zhuniao.tools import TOOLS, call_tool


@pytest.fixture
def turn(host, monkeypatch):
    t = host.turn
    names = ("package_project", "read_file", "send_file", "verify_task", "finish_task",
             "compress_context", "task_progress", "revise_delivery", "observations")
    t.context = replace(t.context, grants={**t.context.grants, **{n: TOOLS[n] for n in names}})
    monkeypatch.setattr(qq, "call_sync", lambda *a, **kw: pytest.fail("未安排发送"))
    monkeypatch.setattr(model_usage, "_usage", {})
    monkeypatch.setattr(llm, "settings", lambda: llm.LLMSettings("https://example.invalid/v1", "fake", "offline"))
    client = httpx.Client

    def post(request):
        payload = json.loads(request.content)
        return httpx.Response(200, json=host.model(execution.current(), payload))

    monkeypatch.setattr(httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(post), **kw))
    return t


@asynccontextmanager
async def _running(turn):
    runtime = fa.Runtime(turn_loop=turn)
    gate = OutboundGate("service")
    turn.main_runtime.start(gate)
    fa.install(runtime, gate=gate)
    try:
        yield runtime
    finally:
        assert (await runtime.stop())["clean"]
        assert fa.unbind(runtime)
        assert (await turn.main_runtime.stop(2))["clean"]


def _page(messages, tid, goal):
    header = f"任务编号：{tid}；来源："
    wire = str(messages)
    assert wire.count(goal) == wire.count(header) == 1
    assert "任务现场：" not in wire and "主人已经预授权" not in wire and "主人已经明确预授权" not in wire
    assert wire.count("【怎么用手上的家伙】") == 1
    page, = [m["content"] for m in messages if m["role"] == "user" and header in m["content"]]
    assert goal in page
    return page


def test_live_task_page_survives_switch_and_compression_but_not_revision(host, turn, tmp_path):
    goal, revised = "制作青竹样例网页并打包", "改成翠鸟主题并打包"
    other = "另一个同窗任务"
    tasks.create(other, who="203", where_key=PRIVATE)
    project = tmp_path / "workspace/demo"
    project.mkdir(parents=True)
    (project / "index.html").write_text("<h1>青竹</h1>", encoding="utf8")
    owner = turn.context.permission("203", PRIVATE)
    with mp.bind(cred()):
        task = call_tool("start_task", dict(goal=goal, next_step="打包网页", delivery_file="bamboo.zip"),
                         context=owner)["payload"]
    tid, run_id = task["tid"], task["run_id"]
    arrived, release = threading.Event(), threading.Event()
    work, groups, sequence = [], [], []

    def model(ctx, payload):
        messages = payload["messages"]
        sequence.append(ctx.where_key)
        if ctx.where_key == GROUP:
            groups.append(messages)
            if len(groups) == 1:
                state = next(m["content"] for m in messages if m["content"].startswith("【宿主输入状态"))
                sources = json.loads(state.split("\n", 1)[1])
                source = next(s["source_id"] for s in sources if s["where_key"] == PRIVATE)
                return _tool("select_execution_source", source_id=source)
            return reply(text="散步好。")
        assert (ctx.where_key, ctx.actor, ctx.id) == (PRIVATE, "203", run_id)
        work.append(messages)
        if len(work) == 1:
            return _tool("package_project", path="demo", name="bamboo.zip")
        if len(work) == 2:
            arrived.set()
            assert release.wait(6)
            return reply(text="这句因插话过时")
        if len(work) == 3:
            return _tool("task_progress", tid=tid)
        if len(work) == 4:
            return _tool("compress_context", summary="", keep_last=2, release_tokens=500)
        if len(work) == 5:
            return _tool("verify_task", tid=tid, status="verified", evidence="已对照初版网页")
        return reply(text="记录进度。")

    host.model = model

    async def go():
        async with _running(turn) as runtime:
            pending = asyncio.create_task(runtime._work_tick())
            try:
                await wait_for(lambda: arrived.is_set() or pending.done())
                assert arrived.is_set(), work_runs.get(run_id)["last_error"]
                chat = asyncio.create_task(turn.main_runtime.submit_wait(
                    GROUP_TEXT, context=turn.context.permission("101", GROUP), dependencies=runtime._deps()))
                await wait_for(lambda: turn.main_runtime.status()["pending"] == 2)
            finally:
                release.set()
            assert await pending and not (await chat).error
            assert work_runs.get(run_id)["status"] == "queued"
            verified = task_scene.load(tid)["verification"]
            assert verified["status"] == "verified" and verified["revision"] == 1
            task_scene.control(tid, "pause")
            with mp.bind(cred("m2")):
                assert call_tool("revise_delivery", dict(tid=tid, goal=revised, delivery_file="bird.zip"),
                                 context=owner)["ok"]
            task_scene.control(tid, "resume")
            assert await runtime._work_tick()
            return verified["sha256"][:8]

    digest = asyncio.run(go())
    assert sequence == [PRIVATE, PRIVATE, GROUP, PRIVATE, PRIVATE, PRIVATE, PRIVATE, GROUP, PRIVATE]
    assert GROUP_TEXT in str(groups[0])
    assert all(text not in str(groups) for text in (goal, "任务编号：", "bamboo.zip", digest))
    assert all(text not in str(work) for text in (GROUP_TEXT, other, "这句因插话过时"))
    pages = [_page(m, tid, goal) for m in work[:-1]]
    assert all("约定 v1" in page and "bamboo.zip" in page for page in pages)
    assert all("未核验" in page and digest in page for page in pages[1:-1])
    assert "模型" in pages[-1] and digest in pages[-1] and "未核验" not in pages[-1]
    new = _page(work[-1], tid, revised)
    assert "约定 v2" in new and "bird.zip" in new and "未核验" in new
    assert all(text not in str(work[-1]) for text in (goal, "bamboo.zip", digest, "已对照初版网页"))
    shared = work_context.load_shared()
    archive, = shared["archives"]
    old = work_context.read_archive(work_context.SHARED_OWNER, work_context.SHARED_SESSION, archive["id"])
    logs = db.rows("SELECT args,result FROM tool_calls WHERE tool LIKE 'llm:%'")
    assert logs and old["total"] > 0
    assert all(text not in str((shared, old, logs)) for text in (goal, revised, "任务编号："))


def test_management_uses_real_task_not_queue_copy_or_recall(host, turn, monkeypatch):
    from zhuniao import skills
    monkeypatch.setattr(persona, "master_uid", lambda: "203")
    goal = "管理工作样本"
    skill = skills.save(dict(title="本地核对办法", purpose=goal, method="只供展开阅读的任务方法"),
                        expected_revision=0, source="fixture")
    tid = task_scene.create_management(goal, "核对结果")["tid"]
    run = work_runs.by_tid(tid)
    work_runs.update(run["id"], goal="已过期的排队目标")
    seen, recalled = [], []
    monkeypatch.setattr(memory, "build_memory_block", lambda query, **kw: recalled.append(query) or "")

    def model(ctx, payload):
        seen.append((ctx, payload))
        return reply(text="记录进度。")

    host.model = model

    async def go():
        async with _running(turn) as runtime:
            assert await runtime._work_tick()

    asyncio.run(go())
    (ctx, payload), = seen
    assert (ctx.id, ctx.actor, ctx.where_key) == (run["id"], run["owner"], "management:tasks")
    assert ctx.skill_origin == "task:" + tid
    assert skill["skill_id"] in str(payload["messages"]) and "只供展开阅读的任务方法" not in str(payload)
    assert skill["skill_id"] not in str(work_context.load_shared())
    assert "current_time" in {t["function"]["name"] for t in payload["tools"]}
    _page(payload["messages"], tid, goal)
    assert not recalled and "已过期的排队目标" not in str(payload)
    assert goal not in str(work_context.load_shared())


def test_management_adopts_owner_registered_non_delivery(host, turn, monkeypatch):
    monkeypatch.setattr(persona, "master_uid", lambda: "203")
    owner = turn.context.permission("203", PRIVATE)
    goal = "仅登记的私人整理工作"
    with mp.bind(cred()):
        task = call_tool("start_task", dict(goal=goal, next_step="整理草稿", self_continue=False),
                         context=owner)["payload"]
    tid = task["tid"]
    assert work_runs.by_tid(tid) is None and not task_scene.load(tid).get("delivery")
    task_scene.control(tid, "resume")
    run = work_runs.by_tid(tid)
    seen = []
    host.model = lambda ctx, data: seen.append((ctx, data["messages"])) or reply(text="记录进度。")

    async def go():
        async with _running(turn) as runtime:
            assert await runtime._work_tick()

    asyncio.run(go())
    assert len(seen) == 1, work_runs.get(run["id"])["last_error"]
    (ctx, messages), = seen
    assert (ctx.id, ctx.actor, ctx.where_key) == (run["id"], "203", "management:tasks")
    assert "203 / private:203" in _page(messages, tid, goal)
    assert work_runs.get(run["id"])["status"] == "queued"


def test_mismatched_source_cannot_receive_task(host, turn):
    owner = turn.context.permission("203", PRIVATE)
    tid = tasks.create("原私聊工作", who="203", where_key=PRIVATE)["tid"]
    run = work_runs.enqueue_chat(tid, owner, "m1")
    requests = []
    host.model = lambda ctx, data: requests.append(ctx.where_key) or reply(text="收到。")

    async def go():
        async with _running(turn) as runtime:
            await runtime._work_step({**run, "source_where": GROUP})

    asyncio.run(go())
    assert not requests
    assert work_runs.get(run["id"])["status"] == "paused"


@pytest.mark.parametrize("legacy", [False, True])
def test_progress_page_visible_to_reader_only(host, turn, legacy):
    goal = "仅在查阅结果中展示的任务"
    tid = tasks.create(goal, who="203", where_key=PRIVATE)["tid"]
    ctx = turn.context.permission("203", PRIVATE)
    requests = []

    def model(ctx, payload):
        requests.append(payload["messages"])
        return _tool("task_progress", tid=tid) if len(requests) == 1 else reply(text="知道了。")

    host.model = model

    async def go():
        async with _running(turn) as runtime:
            options = dict(context=ctx, dependencies=runtime._deps(), return_conversation=True, shared_context=True)
            if legacy:
                return brain.think("查一下", **options)
            return await turn.main_runtime.submit_wait("查一下", **options)

    result = asyncio.run(go())
    assert not result.error
    page, = [m for m in requests[1] if m["role"] == "tool" and m["name"] == "task_progress"]
    assert goal in page["content"]
    history = work_context.load_shared()["messages"]
    assert goal not in str((history, result.calls))
    call, = [c for m in history for c in m.get("tool_calls", [])]
    assert json.loads(call["function"]["arguments"]) == {}


@pytest.mark.parametrize("legacy", [False, True])
def test_revision_retires_only_old_task_pages_in_same_source(host, turn, tmp_path, legacy):
    owner = turn.context.permission("203", PRIVATE)

    def incoming(mid, text):
        return mp.issue_qq(dict(where=PRIVATE, uid="203", text=text, 名字="甲", 是群=False,
                                at_me=False, ts_ms=10000 + mid, message_id=mid))

    with mp.bind(incoming(11, "请把初稿写到 draft.md，发回本私聊。")):
        task = call_tool("start_task", dict(goal="写初稿", next_step="核对", delivery_file="draft.md"),
                         context=owner)["payload"]
    tid = task["tid"]
    path = tmp_path / "workspace/files/draft.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("初稿内容", encoding="utf8")
    assert call_tool("verify_task", dict(tid=tid, status="verified", evidence="已核对初稿内容"), context=owner)["ok"]
    digest = task_scene.load(tid)["verification"]["sha256"][:8]
    task_scene.control(tid, "pause")

    requests = []
    actions = iter([_tool("observations", action="list"), _tool("task_progress", tid=tid),
                    _tool("revise_delivery", tid=tid, goal="整理定稿", delivery_file="final.md"),
                    _tool("task_progress", tid=tid), reply(text="已改约。")])

    def model(ctx, payload):
        requests.append(payload["messages"])
        answer = next(actions)
        for call in answer["choices"][0]["message"].get("tool_calls", []):
            call["id"] += str(len(requests))
        return answer

    host.model = model

    async def go():
        text = "先查进度，改成整理定稿交 final.md，再看当前进度。"
        async with _running(turn) as runtime:
            with mp.bind(incoming(12, text)):
                options = dict(context=owner, dependencies=runtime._deps(), shared_context=True)
                if legacy:
                    return brain.think(text, **options)
                return await turn.main_runtime.submit_wait(text, **options)

    result = asyncio.run(go())
    assert not result.error and all(c["ok"] for c in result.calls)
    assert task_scene.load(tid)["delivery"]["revision"] == 2
    before, changed, after = requests[2:]
    assert all(token in str(before) for token in ("约定 v1", "已核验", digest))
    assert all("已更新文件交付约定" in str(req) and "观察摘要" in str(req) for req in (changed, after))
    assert all(token not in str((changed, after)) for token in ("约定 v1", digest, "已核对初稿内容"))
    pages = [m["content"] for m in after if m.get("name") == "task_progress" and "任务编号：" in m["content"]]
    assert len(pages) == 1 and all(token in pages[0] for token in ("约定 v2", "final.md", "未核验"))
