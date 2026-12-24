"""同一主宿主、自约独立于自由活动窗口；只使用合成模型和临时库。"""
import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace as NS

import pytest

from zhuniao import autonomy_state, brain, config, db, execution, free_activity, intentions
from zhuniao import free_activity_runtime as fa
from zhuniao.main_runtime import MainRuntime
from zhuniao.outbound_gate import OutboundGate


def at(text):
    return int(datetime.fromisoformat("2026-12-" + text + "+08:00").timestamp() * 1000)


def plan(when, body="合成自约内容"):
    return intentions.save(dict(body=body, conditions=[{"kind": "time", "next_due_ms": when}]),
                           expected_revision=0, source="fixture")


def statuses():
    return [row["status"] for row in db.rows("SELECT status FROM intention_events ORDER BY rowid")]


def enable(value=True):
    config.patch_config({"intention_wake_enabled": value}, persist=False)


class Host:
    def __init__(self):
        self.pending = 0
        self.calls = []
        self.busy = asyncio.Event()
        self.go = asyncio.Event()
        self.go.set()
        self.mode = "ok"

    def status(self):
        return dict(pending=self.pending, accepting=True)

    async def submit_wait(self, prompt, *, context, dependencies, **kw):
        from zhuniao import intention_events as ledger
        batch = kw["intention_batch"]
        self.calls.append((prompt, context, kw, ledger.items(batch)))
        self.busy.set()
        await self.go.wait()
        if self.mode == "budget":
            return brain.Thought(error="budget")
        try:
            context.budget.check()
            kw["checkpoint"]("model")
        except (execution.BudgetExceeded, brain.ThinkStopped):
            return brain.Thought(stopped=True)
        kw["on_request_submitted"]([])
        assert autonomy_state.load()["inflight"]
        assert ledger.begin(batch, [event["event_id"] for event in ledger.items(batch)], "request")
        if self.mode == "timeout":
            return brain.Thought(error="请求结果未知")
        ledger.finish(batch, "seen")
        return brain.Thought(text="合成返回，不发送", rounds=1,
                             error="qq_result_unknown" if self.mode == "action-unknown" else "")


def runtime(clock, host=None):
    def forbidden(*args, **kwargs):
        pytest.fail("自主来源不得使用上条聊天的授权或默认外发")
    loop = NS(main_runtime=host or Host(), context=NS(permission=forbidden), speak=forbidden)
    rt = fa.Runtime(turn_loop=loop, now=lambda: clock[0],
                    monotonic=lambda: clock[0] / 1000)
    rt._gate = OutboundGate("service")
    return rt, loop.main_runtime


def test_default_off_and_independent_control(zb_db):
    assert config.DEFAULTS["intention_wake_enabled"] is False
    config.set_config(config.get_config().with_overrides(
        proactive_enabled=True, free_activity_enabled=True, free_activity_windows=[]))
    assert not autonomy_state.intention_enabled()
    clock = [at("15T22:00")]
    rt, host = runtime(clock)
    plan(clock[0])
    asyncio.run(rt._tick())
    assert statuses() == [] and not host.calls
    enable()
    assert autonomy_state.intention_enabled()
    asyncio.run(rt._tick())
    assert statuses() == ["seen"] and len(host.calls) == 1
    enable(False)
    plan(clock[0])
    asyncio.run(rt._tick())
    assert statuses() == ["seen"] and not autonomy_state.intention_enabled()


def test_after_midnight_reschedule_waiting_and_own_origin(zb_db):
    enable()
    clock = [at("15T23:58")]
    rt, host = runtime(clock)
    deadline = at("15T23:59")
    free_activity.mutate(lambda s: s.update(session_key="yesterday", session_id="private:101",
                                            deadline_ms=deadline, ended_ms=deadline,
                                            authorization_id="old", goal="原活动计划"))
    autonomy_state.update(phase="waiting", goal="原活动计划", waiting_window="")
    row = plan(at("16T14:00"))
    async def main():
        await rt._tick()
        clock[0] = at("16T13:59")
        intentions.save(dict(id=row["id"], title="合成改期",
                             conditions=[dict(row["conditions"][0], next_due_ms=at("16T16:00"))]),
                        expected_revision=1, source="fixture")
        clock[0] = at("16T14:00")
        await rt._tick()
        assert not host.calls and not statuses()
        clock[0] = at("16T16:00")
        await rt._tick()
        await rt._tick()
    asyncio.run(main())
    (prompt, context, kw, events), = host.calls
    assert kw["defer_activity_prompt"] is True
    assert context.actor == context.where_key == "intention:" + kw["intention_batch"]
    assert "合成自约内容" not in prompt and not kw.get("on_output") and not kw.get("on_complete")
    assert isinstance(context.budget, execution.ContinuousBudget)
    assert events[0]["revision"] == 2 and events[0]["title"] == "合成改期"
    assert free_activity.load()["deadline_ms"] == deadline
    state = autonomy_state.load()
    # 自约按改期后的时间单独唤醒，不能把已结束的活动计划带回来。
    assert state["phase"] == "waiting" and not state["inflight"]
    assert state["goal"] == free_activity.load()["goal"] == ""
    assert "原活动计划" not in prompt
    assert statuses() == ["seen"]


@pytest.mark.parametrize("stop", ["still", "unknown", "closing", "gate", "wrap"])
def test_blocked_state_never_submits(zb_db, stop):
    enable()
    clock = [at("16T14:00")]
    rt, host = runtime(clock)
    plan(clock[0])
    if stop == "still":
        autonomy_state.update(still=True)
    elif stop == "unknown":
        autonomy_state.update(phase="unknown")
    elif stop == "closing":
        rt.close_admission()
    elif stop == "gate":
        rt._gate = None
    else:
        rt._wrap_pending = True
        rt._wrap_task = NS(done=lambda: False)
    asyncio.run(rt._tick())
    assert not host.calls and not statuses()
    if stop in ("still", "unknown"):
        assert not autonomy_state.intention_enabled()


def test_busy_host_retains_pending_and_continuous_work_is_fair(zb_db, monkeypatch):
    enable()
    clock = [at("16T14:00")]
    rt, host = runtime(clock)
    plan(clock[0])
    host.pending = 1
    asyncio.run(rt._tick())
    assert not host.calls and statuses() == ["pending"]
    host.pending = 0
    work = []
    async def next_work():
        work.append(len(host.calls))
        return True
    monkeypatch.setattr(rt, "_work_tick", next_work)
    async def main():
        await rt._tick()
        assert not host.calls
        await rt._tick()
        plan(clock[0])
        await rt._tick()
        await rt._tick()
    asyncio.run(main())
    assert work == [0, 1] and statuses() == ["seen", "seen"]


@pytest.mark.parametrize("change", ["cancel", "disable", "still", "unknown", "close"])
def test_stop_before_submit_releases_claim_after_host_settles(zb_db, change):
    enable()
    clock = [at("16T14:00")]
    rt, host = runtime(clock)
    plan(clock[0])
    host.go.clear()
    async def main():
        tick = asyncio.create_task(rt._tick())
        await asyncio.wait_for(host.busy.wait(), 2)
        if change == "cancel":
            tick.cancel()
            with pytest.raises(asyncio.CancelledError):
                await tick
        elif change == "disable":
            enable(False)
        elif change == "still":
            autonomy_state.update(still=True)
        elif change == "unknown":
            autonomy_state.update(phase="unknown")
        else:
            rt.close_admission()
        assert statuses() == ["claimed"] and rt._pending_count() == 1
        host.go.set()
        if change != "cancel":
            await tick
        assert (await rt.stop())["clean"]
    asyncio.run(main())
    assert statuses() == ["pending"] and not autonomy_state.load()["inflight"]


def test_budget_failure_backoff_unknown_and_restart(zb_db):
    from zhuniao import intention_events as ledger
    enable()
    clock = [at("16T14:00")]
    rt, host = runtime(clock)
    plan(clock[0])
    host.mode = "budget"
    asyncio.run(rt._tick())
    asyncio.run(rt._tick())
    assert len(host.calls) == 1 and statuses() == ["pending"]
    clock[0] += 120_000
    host.mode = "timeout"
    asyncio.run(rt._tick())
    assert statuses() == ["unknown"]
    plan(clock[0])
    ledger.collect_due(clock[0])
    abandoned = ledger.claim_batch(clock[0])
    assert abandoned
    rt, host = runtime(clock)
    asyncio.run(rt._tick())
    assert len(host.calls) == 1 and statuses() == ["unknown", "seen"]
    plan(clock[0])
    ledger.collect_due(clock[0])
    late = ledger.claim_batch(clock[0])
    assert ledger.begin(late, [event["event_id"] for event in ledger.items(late)], "interrupted")
    autonomy_state.update(inflight=True)
    rt, host = runtime(clock)
    asyncio.run(rt._tick())
    assert statuses() == ["unknown", "seen", "unknown"] and not host.calls
    assert autonomy_state.load()["phase"] == "unknown"


def test_admission_race_and_known_not_submitted_do_not_stop_other_work(zb_db, monkeypatch):
    enable()
    clock = [at("16T14:00")]
    rt, host = runtime(clock)
    plan(clock[0])
    busy = iter([0, 1, 0, 0])
    monkeypatch.setattr(host, "status", lambda: dict(pending=next(busy)))
    asyncio.run(rt._tick())
    assert not host.calls and statuses() == ["pending"]
    async def reject(*args, **kwargs):
        raise RuntimeError("main runtime not accepting")
    monkeypatch.setattr(host, "submit_wait", reject)
    asyncio.run(rt._tick())
    assert statuses() == ["pending"]
    assert autonomy_state.load()["phase"] == "ready"


def test_side_effect_unknown_stops_future_wakes(zb_db):
    enable()
    clock = [at("16T14:00")]
    rt, host = runtime(clock)
    host.mode = "action-unknown"
    plan(clock[0])
    asyncio.run(rt._tick())
    plan(clock[0])
    clock[0] += 120_000
    asyncio.run(rt._tick())
    assert len(host.calls) == 1 and statuses() == ["seen"]
    assert autonomy_state.load()["phase"] == "unknown"


def test_real_main_runtime_only_delivers_current_once(zb_db, monkeypatch):
    enable()
    clock = [int(datetime.now(timezone.utc).timestamp() * 1000)]
    rt, host = runtime(clock, MainRuntime())
    plan(clock[0])
    calls = []
    def model(messages, **kwargs):
        calls.append(str(messages))
        return {"choices": [{"message": {"content": "合成结果，不外发"}}]}
    monkeypatch.setattr(brain, "chat", model)
    async def main():
        host.start(rt._gate)
        try:
            await asyncio.wait_for(rt._tick(), 5)
            await rt._tick()
        finally:
            assert (await host.stop(2))["clean"]
    asyncio.run(main())
    assert len(calls) == 1 and calls[0].count("合成自约内容") == 1
    assert statuses() == ["seen"]


@pytest.mark.parametrize("change", ["pause", "edit", "self-edit", "other"])
def test_late_tool_only_runs_on_current_revision(zb_db, monkeypatch, change):
    from catalog_helpers import directory, schemas_by_name
    from test_daily_impressions_runtime import reply
    enable()
    clock = [at("16T14:00")]
    rt, host = runtime(clock, MainRuntime())
    row = plan(clock[0])
    other = plan(clock[0] + 60_000)
    calls = []
    mark = ("intentions", dict(action="save", expected_revision=0, record={"body": "合成动作"}))
    def model(messages, **kwargs):
        calls.append(messages)
        if len(calls) == 1:
            assert "intentions" in directory(messages)
            return reply(calls=[("load_tools", {"names": ["intentions"]})])
        assert "intentions" in schemas_by_name(kwargs["tools"])
        if len(calls) > 2:
            return reply("结束")
        if change == "self-edit":
            edit = ("intentions", dict(action="save", expected_revision=1,
                                       record={"id": row["id"], "title": "新的想法"}))
            return reply(calls=[edit, mark])
        edit = {"state": "paused"} if change == "pause" else {"title": "新的想法"}
        current = other if change == "other" else row
        intentions.save(dict(id=current["id"], **edit), expected_revision=1, source="management")
        return reply(calls=[mark])
    monkeypatch.setattr(brain, "chat", model)
    async def main():
        host.start(rt._gate)
        try:
            await asyncio.wait_for(rt._tick(), 5)
        finally:
            assert (await host.stop(2))["clean"]
    asyncio.run(main())
    assert statuses() == ["seen"] and not autonomy_state.load()["inflight"]
    assert intentions.get(row["id"])["revision"] == (1 if change == "other" else 2)
    assert intentions.listing()["total"] == (3 if change == "other" else 2)
    assert len(calls) == (3 if change == "other" else 2)
