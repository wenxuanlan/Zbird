"""统一工作队列：同一个 Runtime 的时钟推一件「带授权的活」。

全部用临时 DB + 假模型 + 真 Runtime 的线程/锁结构；不连网、不调真实服务、不发消息。
"""

from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace

import pytest

from zhuniao import (brain, free_activity, free_activity_runtime as fa, work_authorization,
                     work_context, work_runs)
from zhuniao.inbound_runtime import ThreadTracker
from zhuniao.outbound_gate import OutboundGate
from zhuniao.textutil import now_ms

OWNER = "owner-1"
SESSION = "work-sess-1"


class _Host:
    """Only model/think is fake; retain executor and captured context until it exits."""

    def __init__(self):
        self.think = lambda *a, **k: pytest.fail("explicit host callable required")
        self.tracker = ThreadTracker()

    async def submit_wait(self, prompt, *, context, dependencies, **kwargs):
        def execute():
            messages = kwargs.get('messages', [])
            callback = kwargs.get('on_request_submitted')
            if callback is not None:
                callback(messages)
            dependencies.chat(messages)
            return self.think(prompt, context=context, dependencies=dependencies, **kwargs)
        return await self.tracker.run(execute)


class _Loop:
    """Runtime 使用同一 main_runtime，外部模型只经明确的宿主 callable。"""

    def __init__(self) -> None:
        self.context = SimpleNamespace(size=lambda: 1)
        self.main_runtime = _Host()
        self.spoken: list = []

    async def speak(self, *a, **kw):
        self.spoken.append((a, kw))
        return None


def _runtime():
    fake = _Loop()
    runtime = fa.Runtime(turn_loop=fake)
    runtime._gate = OutboundGate("standalone")
    runtime._deps = lambda: SimpleNamespace(chat=lambda *a, **k: {})
    return fake, runtime


def _grant(session: str = SESSION, *, minutes: int = 10) -> dict:
    return work_authorization.issue(
        owner=OWNER, session_id=session, scope_note="把这件事干完",
        tools=["current_time"], expires_ms=now_ms() + minutes * 60_000)


def _enqueue(grant: dict, *, session: str = SESSION, goal: str = "量一下进度", tid: str = "tid-1"):
    return work_runs.enqueue(owner=OWNER, session_id=session, goal=goal,
                             grant_id=grant["id"], tid=tid)


def test_queued_work_runs_on_the_same_clock_and_completes(zb_db, monkeypatch):
    grant = _grant()
    run = _enqueue(grant)
    fake, runtime = _runtime()
    seen: dict = {}

    def fake_think(prompt, **kwargs):
        from zhuniao.tools import work_context as work_session

        seen["max_rounds"] = kwargs.get("max_rounds")
        seen["actor"] = kwargs["context"].actor
        seen["where_key"] = kwargs["context"].where_key
        seen["bound"] = work_session.bound_session()   # 压缩/归档工具靠这个绑定
        seen["run_id"] = kwargs["context"].id
        seen["prompt"] = prompt
        seen["system"] = kwargs["messages"][0]["content"]
        convo = list(kwargs["messages"]) + [
            {"role": "assistant", "content": "量完了，今天做了三成。"}]
        assert kwargs["shared_context"] is True
        assert "conversation_checkpoint" not in kwargs
        return brain.Thought(text="量完了，今天做了三成。", rounds=1, conversation=convo)

    monkeypatch.setattr(runtime._loop.main_runtime, "think", fake_think)

    async def main():
        runtime._owner_loop = asyncio.get_running_loop()
        assert await runtime._work_tick() is True    # 队列里有一件，就用掉这一拍
        assert await runtime._work_tick() is False   # 完成后不自己造第二件

    asyncio.run(main())

    done = work_runs.get(run["id"])
    assert done["status"] == "completed", done["last_error"]
    assert seen["max_rounds"] is None                   # 不再按轮数 give_up
    assert seen["run_id"] == run["id"]                  # 事件归到这件活
    assert seen["actor"] == OWNER                       # 预授权身份就是主人
    assert seen["where_key"] == SESSION                 # 执行身份仍是那个工作会话
    assert seen["bound"] is None  # brain内部绑定共享会话；Runtime不再绑定私有历史
    assert "量一下进度" in seen["prompt"]
    # 授权人写的范围必须进系统提示（从已核实授权记录取，不让调用方自造）。
    assert "当前授权记录的工作范围" in seen["system"]
    assert "把这件事干完" in seen["system"]
    assert runtime._pending_count() == 0                # 真实宿主事件已结算
    assert len(seen["system"]) > 0  # 共享持久化由brain集成测试覆盖


def test_same_session_takes_one_work_per_its_lifetime(zb_db):
    first = _enqueue(_grant(), tid="tid-1")
    work_runs.update(first["id"], status="completed")
    # 同一个会话就算上一件已结束，也不准再排第二件：一件活一把钥匙。
    with pytest.raises(PermissionError):
        _enqueue(_grant(), goal="另一件活", tid="tid-2")


def test_same_tid_is_not_rebuilt_while_open(zb_db):
    grant = _grant()
    first = _enqueue(grant)
    again = _enqueue(grant)
    assert again["id"] == first["id"]
    assert len(work_runs.list_runs()) == 1


def test_new_session_passes_only_current_input_to_shared_brain(zb_db, monkeypatch):
    prompts: list = []

    def fake_think(prompt, **kwargs):
        prompts.append(list(kwargs["messages"]))
        convo = list(kwargs["messages"]) + [{"role": "assistant", "content": f"结论{len(prompts)}"}]
        assert kwargs["shared_context"] is True
        assert "conversation_checkpoint" not in kwargs
        return brain.Thought(text=f"结论{len(prompts)}", rounds=1, conversation=convo)

    async def main():
        _fake, runtime = _runtime()
        monkeypatch.setattr(runtime._loop.main_runtime, "think", fake_think)
        runtime._owner_loop = asyncio.get_running_loop()
        one = _enqueue(_grant("s-1"), session="s-1", goal="第一件活", tid="tid-1")
        assert await runtime._work_tick() is True
        assert work_runs.get(one["id"])["status"] == "completed"
        two = _enqueue(_grant("s-2"), session="s-2", goal="第二件活", tid="tid-2")
        assert await runtime._work_tick() is True
        assert work_runs.get(two["id"])["status"] == "completed"

    asyncio.run(main())

    second = prompts[-1]
    assert "第一件活" not in str(second)          # 新会话不串上一件的对话
    assert len(second) == 2  # 不向brain重复提供共享旧消息


def test_revoked_grant_stops_before_the_next_action(zb_db, monkeypatch):
    grant = _grant()
    run = _enqueue(grant)
    _fake, runtime = _runtime()
    calls: list = []

    def fake_think(prompt, **kwargs):
        calls.append("model")
        try:
            kwargs["checkpoint"]("model")
            work_authorization.revoke(grant["id"], owner=OWNER, session_id=SESSION)
            kwargs["checkpoint"]("tool:current_time")   # 撤销后必须停，不许再跑工具
        except brain.ThinkStopped:
            return brain.Thought(stopped=True, rounds=1)
        calls.append("tool")
        return brain.Thought(text="不该跑到这里")

    monkeypatch.setattr(runtime._loop.main_runtime, "think", fake_think)

    async def main():
        runtime._owner_loop = asyncio.get_running_loop()
        assert await runtime._work_tick() is True

    asyncio.run(main())

    assert calls == ["model"]
    fresh = work_runs.get(run["id"])
    assert fresh["status"] == "paused"
    assert "授权" in fresh["last_error"]
    assert work_runs.next_pending() is None      # 暂停的活不会被自动重试


def test_work_without_a_live_grant_never_runs(zb_db, monkeypatch):
    grant = _grant()
    run = _enqueue(grant)
    work_authorization.revoke(grant["id"], owner=OWNER, session_id=SESSION)
    _fake, runtime = _runtime()
    called: list = []
    monkeypatch.setattr(runtime._loop.main_runtime, "think", lambda *a, **k: called.append(1))

    async def main():
        runtime._owner_loop = asyncio.get_running_loop()
        assert await runtime._work_tick() is True   # 这一拍用掉了，但什么都没执行
        assert await runtime._work_tick() is False  # 不静默转回旧自由活动执行

    asyncio.run(main())

    assert not called
    assert work_runs.get(run["id"])["status"] == "paused"


def test_stop_keeps_the_real_thread_and_lock_until_it_ends(zb_db, monkeypatch):
    run = _enqueue(_grant())
    _fake, runtime = _runtime()
    release = threading.Event()
    entered = threading.Event()

    def fake_think(prompt, **kwargs):
        entered.set()
        assert release.wait(5.0)
        return brain.Thought(stopped=True)

    monkeypatch.setattr(runtime._loop.main_runtime, "think", fake_think)

    async def main():
        runtime._owner_loop = asyncio.get_running_loop()
        task = asyncio.create_task(runtime._work_tick())
        for _ in range(200):
            if entered.is_set():
                break
            await asyncio.sleep(0.01)
        assert entered.is_set() and runtime._pending_count() == 1
        stopped = work_runs.stop(run["id"])
        assert stopped["status"] == "stopping" and stopped["stopped"] is False
        await asyncio.sleep(0.05)
        assert work_runs.get(run["id"])["status"] == "stopping"  # 线程没退就不标 stopped
        release.set()
        await task
        assert runtime._pending_count() == 0

    asyncio.run(main())
    assert work_runs.get(run["id"])["status"] == "stopped"


def test_save_failure_leaves_unknown_and_is_not_retried(zb_db, monkeypatch):
    run = _enqueue(_grant())
    _fake, runtime = _runtime()

    def fake_think(prompt, **kwargs):
        assert kwargs["shared_context"] is True
        raise work_context.Conflict(1, 2)  # 共享提交失败由brain向Runtime报告

    monkeypatch.setattr(runtime._loop.main_runtime, "think", fake_think)

    async def main():
        runtime._owner_loop = asyncio.get_running_loop()
        assert await runtime._work_tick() is True

    asyncio.run(main())

    fresh = work_runs.get(run["id"])
    assert fresh["status"] == "unknown"        # 工具可能已经跑了：不确定就停
    assert work_runs.next_pending() is None    # 不重放


def test_restart_marks_running_as_unknown_not_resumed(zb_db):
    run = _enqueue(_grant())
    work_runs.update(run["id"], status="running")
    work_runs.recover()
    assert work_runs.get(run["id"])["status"] == "unknown"
    assert work_runs.next_pending() is None     # 崩溃留下的运行不自动续


def test_runner_is_only_a_queue_entry(zb_db):
    from zhuniao import runner, tasks

    tid = tasks.create("量一下进度")["tid"]
    grant = _grant()
    _enqueue(grant, tid=tid)
    queued = runner.run(tid, max_steps=3)   # 旧次数参数不再生效
    assert queued["ok"] is True and queued["排队"]
    assert work_runs.next_pending()["id"] == queued["排队"]
    assert not hasattr(runner, "auto_pick")


def test_runner_refuses_a_task_without_preauthorization(zb_db):
    from zhuniao import runner, tasks

    tid = tasks.create("没人授权的活")["tid"]
    out = runner.run(tid)
    assert out["ok"] is False and "预授权" in out["为什么"]


def test_activity_unknown_side_effect_stops_until_deadline(zb_db, monkeypatch):
    """旧自由活动：会话落盘失败/结果未知 ⇒ 这一段授权窗口内不再跑模型，也不无限重试。"""

    calls = {"n": 0}
    clock = {"t": 1_000_000_000_000}

    def fake_think(prompt, **kwargs):
        calls["n"] += 1
        convo = list(kwargs["messages"]) + [{"role": "assistant", "content": "做了一点"}]
        assert kwargs["shared_context"] is True
        assert "conversation_checkpoint" not in kwargs
        raise work_context.Conflict(1, 2)  # 假共享brain提交失败，动作结果未知

    _loop, runtime = _runtime()
    runtime._now = lambda: clock["t"]                  # type: ignore[assignment]
    runtime._monotonic = lambda: clock["t"] / 1000     # type: ignore[assignment]
    runtime._deps = lambda: SimpleNamespace(chat=lambda *a, **k: {})
    runtime._system_text = lambda state, context: "sys"   # type: ignore[assignment]
    monkeypatch.setattr(runtime._loop.main_runtime, "think", fake_think)
    monkeypatch.setattr(fa, "get_config",
                        lambda: {"free_activity_enabled": True, "free_activity_step_pause_s": 0})

    deadline = clock["t"] + 3_600_000
    state = free_activity.empty_state()
    state.update(state="active", session_key="k1", session_id="s1", deadline_ms=deadline,
                 goal="随便干点", convo=[], ended_ms=None)
    free_activity.save(state)

    asyncio.run(runtime._tick())
    assert calls["n"] == 1                              # 这一轮跑了
    fresh = free_activity.load()
    assert fresh["rest_until_ms"] == deadline           # 这一段授权窗口内不再执行
    assert "人工核对" in (fresh.get("last_error") or "")
    assert not fresh.get("ended_ms")                    # 没到截止：不提前结束活动

    clock["t"] += 60_000
    asyncio.run(runtime._tick())
    assert calls["n"] == 1                              # 第二个 tick 不再跑模型（不重做未知动作）
