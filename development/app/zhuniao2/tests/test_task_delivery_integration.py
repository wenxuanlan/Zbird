"""复用分窗隔离宿主：真实主循环、后台工作与文件工具；模拟模型和 QQ 传输。"""
import asyncio
from dataclasses import replace
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import re
from zipfile import ZipFile

import httpx
import pytest

from test_chat_windows import say, host, reply, wait_for
from zhuniao import db, execution, free_activity_runtime, llm, model_usage, qq, task_scene, tasks, work_runs
from zhuniao.chat_windows import NOTICE
from zhuniao.outbound_gate import OutboundGate
from zhuniao.tools import TOOLS


PRIVATE, GROUP = "private:203", "group:51"
ACK = "已登记，尚未完成。"
SAMPLES = "样本甲=2，样本乙=3"
GROUP_TEXT = "群乙插话：下午有人散步吗？"
REPORT = "files/report.md"


def test_dashboard_resume_matches_delivery_and_run_in_writer(zb_db, monkeypatch):
    from fastapi import HTTPException
    from zhuniao.service import zb

    ctx = execution.management_context("management:tasks")
    tid = tasks.create("合成归档", where_key=PRIVATE, who=ctx.actor)["tid"]
    wakes = []
    monkeypatch.setattr(free_activity_runtime, "wake", lambda: wakes.append(tid))
    expected = dict(expected_delivery_revision=1, expected_run_id="missing")
    with pytest.raises(HTTPException):
        zb.task_scene_action(tid, "resume", expected)
    assert task_scene.latest_run(tid) is None and not tasks.get(tid)["self_continue"]

    run = work_runs.enqueue_chat(tid, ctx, "m")
    expected["expected_run_id"] = run["id"]
    task_scene.control(tid, "pause")
    wakes.clear()
    with db.tx() as conn:
        task_scene.save(tid, {"delivery": {"revision": 1, "status": "pending"}}, conn)
    for body in [
        dict(expected, expected_delivery_revision=True), dict(expected, expected_delivery_revision=None),
        dict(expected, expected_run_id="other"), {"expected_run_id": run["id"]}, {"expected_delivery_revision": 1},
    ]:
        with pytest.raises(HTTPException) as err:
            zb.task_scene_action(tid, "resume", body)
        assert err.value.status_code == 400

    # 在进入真实写事务前改约，预读通过也不能按旧版续办。
    from contextlib import contextmanager
    writer = task_scene.write_scope

    @contextmanager
    def revise_first():
        with db.tx() as conn:
            task_scene.save(tid, {"delivery": {"revision": 2, "status": "pending"}}, conn)
        with writer() as conn:
            yield conn

    with monkeypatch.context() as patch:
        patch.setattr(task_scene, "write_scope", revise_first)
        with pytest.raises(HTTPException):
            zb.task_scene_action(tid, "resume", expected)
    assert work_runs.get(run["id"])["status"] == "paused"
    assert not wakes and not tasks.get(tid)["self_continue"]
    expected["expected_delivery_revision"] = 2
    assert zb.task_scene_action(tid, "resume", expected)["run"]["status"] == "queued"
    assert wakes == [tid]
    task_scene.control(tid, "pause")
    assert zb.task_scene_action(tid, "resume", {})["run"]["status"] == "queued"


def _tool(name, /, **args):
    call = dict(id="call_" + name, type="function",
                function=dict(name=name, arguments=json.dumps(args, ensure_ascii=False)))
    return {"choices": [{"message": {"content": "", "tool_calls": [call]}}]}


def _check_usage(costs, notice, chat, work):
    # 固定的模拟用量只用于核对分账，绝不估算真实套餐。选窗故意缺报缓存。
    counts = {"notice": notice, "chat": chat, "work": work}
    assert set(costs) == set(counts)  # 没有其他调用
    for kind, count in counts.items():
        row = costs[kind]
        assert row["attempts"] == row["returned"] == count
        assert row["failed"] == row["retries"] == 0
        assert row["missing_input"] == row["missing_output"] == 0
        assert (row["input"], row["output"]) == (40 * count, 6 * count)
        assert (row["cached"], row["missing_cached"]) == ((0, count) if kind == "notice" else (25 * count, 0))


@pytest.mark.parametrize("path", ["direct", "reply", "silent", "wait", "local", "project"])
def test_private_report_from_window_to_completion(host, tmp_path, monkeypatch, path):
    project = path == "project"
    interrupted = path in ("reply", "silent", "project")
    remote = path != "local"
    goal = f"请汇总{SAMPLES}，生成 report.md，" + ("发回此私聊。" if remote else "仅留在本地。")
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    t = host.turn
    names = ["wait_task", "write_file", "read_file", "verify_task", "send_file", "finish_task"]
    filename = "demo.zip" if project else "report.md"
    if project:
        goal = f"用{SAMPLES}做个网页和说明，核对后给网页补上总数，再改好标题，等 ready.flag 出现后打包成 demo.zip 发回此私聊。"
        names.extend(["create_project", "edit_file", "package_project"])
        revisions = iter([("待统计", "合计：5"), ("草稿", "样本统计")])
    t.context = replace(t.context, grants={**t.context.grants, **{n: TOOLS[n] for n in names}})
    submissions, requests = [], []

    def gateway(action, *, file, detailed, **kwargs):
        # 在实际提交瞬间读网关收到的路径，而不是事后读取约定文件。
        assert detailed and Path(file).resolve().is_relative_to(tmp_path)
        payload = Path(file).read_bytes()
        submissions.append((action, kwargs, payload))
        return dict(ok=True, status="confirmed")

    steps = (["wait_task"] if path == "wait" else []) + ["write_file", "verify_task"]
    if project:
        steps = ["create_project", "read_file", "edit_file", "read_file", "edit_file",
                 "wait_task", "package_project", "verify_task"]
    if remote:
        steps.append("send_file")
    steps.append("finish_task")
    actions = iter(steps)

    def model(request):
        ctx = execution.current()
        messages = json.loads(request.content)["messages"]
        wire = str(messages)
        requests.append((ctx.where_key, ctx.actor, ctx.id, wire))
        if ctx.where_key == NOTICE:
            page, = [m["content"] for m in messages if m["content"].startswith("【聊天通知】")]
            where = json.loads(page.removeprefix("【聊天通知】"))[0]["where"]
            response = reply("read", where)
        elif ctx.where_key == GROUP:
            response = _tool("no_reply") if path == "silent" else say(GROUP, "我去。")
        elif task := re.search(r"任务编号：([^；]+)；", wire):
            # 不从测试数据库给模型补题，必须在真实后台请求中找得到任务号和数据。
            tid = task[1]
            action = next(actions)
            if action == "create_project":
                assert SAMPLES in wire
                response = _tool(action, path="demo", files={
                    "README.md": SAMPLES + "\n", "web/index.html": "<h1>草稿</h1>待统计\n"})
            elif action == "read_file":
                response = _tool(action, path="demo/web/index.html")
            elif action == "edit_file":
                old, new = next(revisions)
                read, = [m["content"] for m in messages if m["role"] == "user"
                         and "【本轮新读的文件材料" in m["content"]]
                assert old not in next(m["content"] for m in reversed(messages) if m["role"] == "tool")
                assert old in read
                response = _tool(action, path="demo/web/index.html", old_string=old, new_string=new,
                                 expected_sha256=re.search(r"sha256=([0-9a-f]{64})", read)[1])
            elif action == "package_project":
                response = _tool(action, path="demo", name=filename)
            elif action == "wait_task":
                response = _tool(action, tid=tid, kind="file", value="ready.flag")
            elif action == "write_file":
                a, b = map(int, re.search(r"样本甲=(\d+)，样本乙=(\d+)", wire).groups())
                response = _tool(action, path=REPORT, content=f"{a}+{b}\n合计：{a+b}\n")
            elif action == "verify_task":
                response = _tool(action, tid=tid, status="verified", evidence="已核对两条样本的合计")
            elif action == "send_file":
                response = _tool(action, name=filename)
            else:
                response = _tool(action, tid=tid, result="网关已接受提交" if remote else "仅本地整理")
        elif any(m["role"] == "tool" for m in messages):
            response = say(ctx.where_key, ACK)
        else:
            response = _tool("start_task", goal=goal, next_step="创建网页与说明" if project else "相加后写入报告",
                             delivery_file=filename if remote else "",
                             delivery_contains="合计：5" if remote and not project else "")
        if project:
            for call in response["choices"][0]["message"].get("tool_calls", []):
                call["id"] += f"_{len(requests)}"
        usage = dict(prompt_tokens=40, completion_tokens=6, total_tokens=46)
        if ctx.where_key != NOTICE:
            usage.update(prompt_cache_hit_tokens=25)
        return httpx.Response(200, json={**response, "usage": usage})

    monkeypatch.setattr(qq, "call_sync", gateway)
    monkeypatch.setattr(model_usage, "_usage", {})
    monkeypatch.setattr(llm, "settings", lambda: llm.LLMSettings("https://example.invalid/v1", "fake", "offline"))
    monkeypatch.setattr(llm, "_log_call", lambda *args: None)
    client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(model), **kw))
    host.model = lambda ctx, messages, **kw: llm.chat(messages, **kw)

    def settled(count):
        return not t.main_runtime.status()["pending"] and db.scalar("SELECT SUM(processed) FROM chat_inbox") == count

    async def go():
        gate = OutboundGate("service")
        runtime = free_activity_runtime.Runtime(turn_loop=t)
        # 只缩短每拍结束后的等待，工作由 Runtime 自己从队列取走。
        ticks = 0
        original_wait = runtime._wait

        async def short_wait(delay):
            nonlocal ticks
            ticks += 1
            await original_wait(min(delay, .05))

        monkeypatch.setattr(runtime, "_wait", short_wait)
        t.start(gate)
        free_activity_runtime.install(runtime, gate=gate)
        try:
            host.send(41, goal, PRIVATE, uid="203")
            await wait_for(lambda: settled(1))
            expected_speech = [(PRIVATE, ACK, "203")]
            assert host.sent == expected_speech
            run, = work_runs.list_runs()
            tid = run["tid"]
            assert (run["owner"], run["source_where"], run["message_id"]) == ("203", PRIVATE, "41")
            assert run["status"] == "queued" and tasks.get(tid)["status"] == tasks.OPEN
            assert not submissions and not (workspace / "files" / filename).exists()
            if project:
                await runtime.start()
                await wait_for(lambda: ticks >= 1)
                current = work_runs.get(run["id"])
                assert current["status"] == "waiting", (current["last_error"], requests[-1][-1][-500:], db.rows(
                    "SELECT tool,status FROM work_events WHERE kind='tool_result' ORDER BY id"))
                assert (workspace / "demo/web/index.html").read_bytes() == "<h1>样本统计</h1>合计：5\n".encode()
            if interrupted:
                host.send(42, GROUP_TEXT, GROUP, at_me=True)
                await wait_for(lambda: settled(2))
                if path in ("reply", "project"):
                    expected_speech.append((GROUP, "我去。", "101"))
                assert host.sent == expected_speech and not submissions
                assert db.scalar("SELECT seen FROM chat_inbox WHERE where_key=?", (GROUP,)) == 1
                assert not t.windows.pending_read() and not t.windows.unread()
                if project:
                    assert not (workspace / "files" / filename).exists()
                    (workspace / "ready.flag").touch()
                else:
                    assert work_runs.next_pending()["id"] == run["id"]
            # 插话路径让群窗先结算；之后不再投递任何消息，也不调用续办。
            if project:
                await wait_for(lambda: work_runs.get(run["id"])["status"] not in ("waiting", "queued", "running"))
            else:
                await runtime.start()
                await wait_for(lambda: ticks >= 1)
            if path == "wait":
                assert work_runs.get(run["id"])["status"] == "waiting"
                assert task_scene.load(tid)["wait"]["kind"] == "file"
                before = model_usage.snapshot(), len(requests)
                first = ticks
                await wait_for(lambda: ticks >= first + 3)
                assert (model_usage.snapshot(), len(requests)) == before
                assert work_runs.get(run["id"])["status"] == "waiting"
                assert not submissions and not (workspace / REPORT).exists()
                (workspace / "ready.flag").touch()
                await wait_for(lambda: ticks >= first + 4)
                assert task_scene.load(tid)["wait"]["status"] == "ready"
            final = work_runs.get(run["id"])
            assert final["status"] == "completed", (final["last_error"], len(requests), db.rows(
                "SELECT tool,status,text FROM work_events WHERE kind='tool_result' ORDER BY id"))
            assert tasks.get(tid)["status"] == tasks.DONE
            last = ticks
            await wait_for(lambda: ticks > last)
            assert work_runs.next_pending() is None
            assert host.sent == expected_speech
            return run
        finally:
            stopped = await runtime.stop()
            unbound = free_activity_runtime.unbind(runtime)
            assert (await t.stop())["clean"] and stopped["clean"] and unbound

    run = asyncio.run(go())
    expected = (workspace / "files" / filename).read_bytes()
    assert submissions == ([("upload_private_file", dict(user_id=203, name=filename), expected)] if remote else [])
    if project:
        with ZipFile(BytesIO(submissions[0][2])) as archive:
            assert sorted(archive.namelist()) == ["README.md", "web/index.html"]
            assert archive.read("README.md") == (SAMPLES + "\n").encode()
            assert archive.read("web/index.html") == "<h1>样本统计</h1>合计：5\n".encode()
    else:
        assert expected == "2+3\n合计：5\n".encode()
    scene = task_scene.load(run["tid"])
    assert scene["verification"]["status"] == "verified"
    assert scene["verification"]["source"] == "model"
    if remote:
        receipt = scene["delivery"]["receipt"]
        assert receipt["status"] == "confirmed" and receipt["action_id"]
        assert (receipt["tid"], receipt["run_id"], receipt["message_id"]) == (run["tid"], run["id"], "41")
        assert receipt["target"] == PRIVATE and receipt["revision"] == scene["delivery"]["revision"]
        assert receipt["sha256"] == scene["verification"]["sha256"] == sha256(expected).hexdigest()
    else:
        assert not scene.get("delivery")
    events = db.rows("SELECT run_id,tool,status FROM work_events WHERE kind='tool_result' ORDER BY id")
    communication = ["start_task", "send_message", "no_reply"]
    before = steps.index("wait_task") + 1 if project else 0
    group_tools = (["no_reply"] if path == "silent" else ["send_message", "no_reply"]) if interrupted else []
    assert [e["tool"] for e in events] == communication + steps[:before] + group_tools + steps[before:]
    assert all(e["status"] == "ok" for e in events)
    assert [e["tool"] for e in events if e["run_id"] == run["id"]] == steps
    assert requests[1][:2] == (PRIVATE, "203") and goal in requests[1][3]
    group_seen = False
    for where, actor, run_id, wire in requests:
        if where == GROUP:
            group_seen = True
            assert GROUP_TEXT in wire and SAMPLES in wire and "任务编号：" not in wire
            assert "start_task" in wire and "已看过" in wire
        if run_id == run["id"]:
            assert (where, actor) == (PRIVATE, "203")
            assert (GROUP_TEXT in wire) == group_seen

    # 插话增加两次整段开销，不计入原私聊任务。等待仅增加一次发起等待的调用。
    assert len(requests) == 3 + 2 * interrupted + len(steps)
    _check_usage(model_usage.snapshot(), notice=1 + interrupted, chat=2 + interrupted, work=len(steps))
    _check_usage(model_usage.for_tasks([run["tid"]])[run["tid"]], notice=1, chat=2, work=len(steps))
