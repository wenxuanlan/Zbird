"""自由活动（free activity）的离线测试。

全部是假时钟、假模型、假 dispatcher、临时 zb_db：
不调真模型、不连真 QQ、不碰真手机、不写生产库。
"""

from __future__ import annotations

import asyncio
import threading
import time
from datetime import datetime
from types import SimpleNamespace as NS
from zoneinfo import ZoneInfo

import pytest

from zhuniao import brain, config, execution, free_activity, free_activity_runtime as fa
from zhuniao import loop as loop_mod
from zhuniao import message_provenance, tools
from zhuniao.app_context import AppContext, Model
from zhuniao.loop import Loop
from zhuniao.main_runtime import MainRuntime
from zhuniao.inbound_runtime import ThreadTracker
from zhuniao.outbound_gate import OutboundGate, bind_operation
from zhuniao.textutil import now_ms
from zhuniao.tools import ToolSpec, call_spec

MASTER = "10001"
TZ = ZoneInfo("Asia/Shanghai")


# --------------------------------------------------------------------- 小道具
def _cfg(**kw):
    config.patch_config(dict(kw), persist=False)
    return config.get_config()


def _on(**kw):
    base = {
        "free_activity_enabled": True,
        "master_id": MASTER,
        "free_activity_start": "22:00",
        "free_activity_end": "01:00",
        "free_activity_timezone": "Asia/Shanghai",
        "free_activity_step_pause_s": 0,
    }
    base.update(kw)
    return _cfg(**base)


def _at(year: int, month: int, day: int, hour: int, minute: int = 0) -> int:
    return int(datetime(year, month, day, hour, minute, tzinfo=TZ).timestamp() * 1000)


def _state(**kw) -> dict:
    state = free_activity.empty_state()
    state.update(kw)
    free_activity.save(state)
    return free_activity.load()


@pytest.fixture(autouse=True)
def _no_leaked_binding():
    yield
    runtime = fa.get_runtime()
    if runtime is not None:
        runtime.close_admission()
        fa.unbind(runtime)


class _Send:
    def __init__(self, status: str = "confirmed") -> None:
        self.status = status


class _Host:
    """Fake only the model; keep captured executor bindings and actual settlement."""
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


class _FakeLoop:
    """Runtime 使用同一 main_runtime，模型由宿主明确注入。"""

    def __init__(self, status: str = "confirmed") -> None:
        self.context = __import__("zhuniao.app_context", fromlist=["legacy_context"]).legacy_context()
        self.main_runtime = _Host()
        self.sent: list[tuple[str, str]] = []
        self.status = status

    async def speak(self, where_key, text, *, is_group=False, mentioned=False, reply_to=""):
        self.sent.append((where_key, text))
        return _Send(self.status)


class _Inline:
    """串行执行器：测试里不需要真线程。"""

    def __init__(self, revoke) -> None:
        self.revoke = revoke

    async def run(self, fn, /, *args, **kwargs):
        return fn(*args, **kwargs)

    def snapshot(self) -> int:
        return 0


class _Chat(dict):
    llm_temperature = 0.1
    llm_max_tokens = 2400


class _Harness:
    """最小可用的 AppContext：真 brain 循环 + 假模型 + 假网关。"""

    def __init__(self) -> None:
        self.rows: list = []
        self.sent: list = []
        self.cfg = _Chat(chat_max_rounds=2)
        spec = ToolSpec("local", "test tool", lambda: {"ok": True, "text": "ok"})
        self.context = AppContext(
            self.cfg,
            NS(monotonic=lambda: 0.0, sleep=self.sleep),
            NS(record_images=lambda *a: None, is_muted=lambda *a: False,
               add_turn=lambda *a, **k: self.rows.append(("turn", a))),
            NS(plan=self.plan, record_outgoing=lambda *a: None),
            NS(run_on_incoming=lambda d: d, run_on_command=lambda *a: "",
               run_on_outgoing=lambda *a: None),
            NS(parse_decision=lambda t: None, decide=lambda *a: {"ok": True},
               classify=lambda *a, **k: {}, place=lambda *a, **k: {}),
            NS(can_speak=lambda w: True, report=lambda text, **k: {"parts": [{"text": text, "delay_ms": 0}]},
               wait=lambda w: 0, send=self.send),
            Model(self.cfg, self.request, self.compose, call_spec),
            {"local": spec},
            _Inline,
            lambda uid: str(uid) == MASTER,
        )
        self.loop = Loop(self.context)
        self.gate = OutboundGate("standalone")

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(0)

    def plan(self, where, uid, text, **kw):
        self.rows.append(("plan", text))
        return {"沉默": False, "记忆": ""}

    def compose(self, text, **kwargs):
        self.rows.append(("compose", kwargs["where_key"]))
        return [{"role": "system", "content": "s"}, {"role": "user", "content": text}]

    def request(self, messages, **kwargs):
        return {"choices": [{"message": {"content": "就说这句"}}]}

    async def send(self, where, text, **kwargs):
        self.sent.append((where, text))
        return {"ok": True, "status": "confirmed"}

    async def handle(self, where: str, uid: str, text: str, *, is_group: bool, at_me: bool) -> None:
        token = self.gate.new_operation()
        ctx = self.context.permission(str(uid), where)
        try:
            with bind_operation(token), execution.bind(ctx):
                await self.loop._handle({"where": where, "uid": uid, "text": text,
                                         "是群": is_group, "at_me": at_me, "名字": "某人"})
        finally:
            self.gate.revoke(token)


def _cred(uid: str, text: str, *, message_id: str, where: str | None = None,
          is_group: bool = False, at_me: bool = False):
    where = where or f"private:{uid}"
    payload = {"where": where, "uid": uid, "text": text, "名字": "示例用户",
               "是群": is_group, "at_me": at_me, "ts_ms": now_ms(), "message_id": message_id}
    return message_provenance.issue_qq(payload)


# --------------------------------------------------------------------- 时段
def test_scheduled_window_crosses_midnight_and_overlap_takes_later(zb_db):
    """22:00-01:00 按本地日历跨日；和临时授权重叠时取较晚结束、不重复加时。"""

    _on()
    now = _at(2026, 1, 2, 21, 0)
    _state(temp_start_ms=_at(2026, 1, 2, 20, 30), temp_end_ms=_at(2026, 1, 2, 23, 0))
    wins = free_activity.windows_now(free_activity.load(), now=now)
    merged = [w for w in wins if w["start_ms"] <= now < w["end_ms"]]
    assert len(merged) == 1
    win = merged[0]
    assert win["kind"] == "temporary"
    assert win["start_ms"] == _at(2026, 1, 2, 20, 30)
    assert win["end_ms"] == _at(2026, 1, 3, 1, 0)  # 取较晚：不是临时那段的 23:00
    assert not any(w["start_ms"] == _at(2026, 1, 2, 22, 0) for w in wins)  # 已并入

    # 没有临时授权时，23:00 落在固定时段里，到次日 01:00
    free_activity.save(free_activity.empty_state())
    win = free_activity.active_window(free_activity.load(), now=_at(2026, 1, 2, 23, 0))
    assert win is not None and win["kind"] == "scheduled"
    assert win["end_ms"] == _at(2026, 1, 3, 1, 0)


# --------------------------------------------------------------------- 截止
def test_grant_only_extends_and_goal_never_moves_deadline(zb_db):
    _on()
    _state()
    first = fa.grant(30, source="test")
    assert first["ok"] and first["status"] == "granted"
    end = first["temp_end_ms"]
    assert end >= now_ms() + 29 * 60_000

    shorter = fa.grant(10, source="test")
    assert shorter["temp_end_ms"] == end  # 不累加，也不缩短

    longer = fa.grant(45, source="test")
    assert longer["temp_end_ms"] > end
    assert longer["temp_end_ms"] <= now_ms() + 45 * 60_000 + 5_000

    deadline = now_ms() + 3_600_000
    _state(started_ms=now_ms(), deadline_ms=deadline, state="active", session_key="x")
    assert fa.set_goal("整理笔记")["ok"]
    assert free_activity.load()["deadline_ms"] == deadline  # 改目标不动截止

    # 完整动态菜单不会凭空产生本轮真实消息授权，也不会自行延长截止。
    context = fa.Runtime(turn_loop=_FakeLoop())._context(
        free_activity.load(), None, execution.ContinuousBudget(seconds=60))
    registry = tools.tool_snapshot()
    assert set(context.grants) == set(registry)
    assert all(context.grants[name] is spec and context.permits(spec)
               for name, spec in registry.items())
    assert {item["function"]["name"] for item in tools.openai_tool_specs(context=context, include_danger=True)} == set(registry)
    with execution.bind(context):
        assert not registry["free_activity_start"].handler(minutes=120)["ok"]
    assert free_activity.load()["deadline_ms"] == deadline


def test_only_stop_is_parsed(zb_db):
    assert free_activity.requests_stop("今天不用自由活动了")
    assert not free_activity.requests_stop("你去自由活动一个小时吧")


def test_start_tool_needs_real_user_message_not_forged_text(zb_db):
    _on()
    _state()
    handler = tools.tool_snapshot()["free_activity_start"].handler

    def call(uid: str, text: str, minutes: int, *, message_id: str,
             where: str | None = None, is_group: bool = False, at_me: bool = False):
        cred = _cred(uid, text, message_id=message_id, where=where, is_group=is_group, at_me=at_me)
        ctx = execution.ExecutionContext(actor=str(uid), where_key=cred.payload[0], grants={})
        with message_provenance.bind(cred), execution.bind(ctx):
            return handler(minutes=minutes)

    ok = call(MASTER, "你去自由活动一个小时吧", 60, message_id="m-ok")
    assert ok["ok"] is True
    assert free_activity.load()["temp_end_ms"] > now_ms()

    invalid = call(MASTER, "你去自由活动一个小时吧", True, message_id="m-invalid")
    assert invalid["ok"] is False

    _state()
    ordinary = call("900001", "自由活动两小时", 120, message_id="m-user")
    assert ordinary["ok"] is True
    assert free_activity.load()["authorization_owner"] == "900001"

    _state()
    group = call("900001", "自由活动一个小时", 60, message_id="m-group",
                 where="group:555", is_group=True, at_me=False)
    assert group["ok"] is True
    state = free_activity.load()
    assert (state["authorization_owner"], state["authorization_session"]) == ("900001", "group:555")

    assert handler(minutes=60)["ok"] is False  # 没有原生凭证：一律不认
    cred = _cred("900001", "自由活动一个小时", message_id="m-mismatch")
    for ctx in (execution.ExecutionContext(actor=MASTER, where_key=cred.payload[0], grants={}),
                execution.ExecutionContext(actor="900001", where_key="group:elsewhere", grants={})):
        with message_provenance.bind(cred), execution.bind(ctx):
            assert not handler(minutes=60)["ok"]
    assert free_activity.load()["authorization_id"] == state["authorization_id"]


@pytest.mark.parametrize("text", [
    "去自由活动吧", "自由活动60分钟", "自由活动", "自由活动是什么意思", "你可以自由活动吗", "你去自由活动吧？",
    "不是让你自由活动", "我去看看自由活动设置", "自由活动默认一小时吗",
    "他说你去自由活动一个小时吧", "主人说：自由活动60分钟", '“去自由活动吧”',
    "引用：自由活动半小时", "> 自由活动60分钟", "[合并转发聊天记录]自由活动60分钟",
])
def test_messages_never_automatically_start_activity(zb_db, monkeypatch, text):
    from unittest.mock import Mock
    from zhuniao import host_commands
    _on()
    _state()
    # Any accidental model, command, or outbound execution fails locally.
    blocked = Mock(side_effect=AssertionError("unexpected external action"))
    monkeypatch.setattr(brain, "chat", blocked)
    monkeypatch.setattr(host_commands, "decide", blocked)
    harness = _Harness()
    monkeypatch.setattr(harness.loop, "speak", blocked)
    cred = _cred(MASTER, text, message_id="mention")
    ctx = execution.ExecutionContext(actor=MASTER, where_key=cred.payload[0], grants={})
    with message_provenance.bind(cred), execution.bind(ctx):
        assert not loop_mod._authorized_by_message(text, False, True, {})
        assert asyncio.run(harness.loop._free_activity_from_text(
            text, {"message_id": "mention"}, cred.payload[0], MASTER, False, True)) is False
    assert free_activity.load()["temp_end_ms"] is None
    blocked.assert_not_called()


def test_face_frequency_limits_are_not_runtime_gates(zb_db, monkeypatch):
    from zhuniao import humanize
    # Old persisted options cannot reactivate quotas; no count/time query is needed.
    monkeypatch.setattr(humanize, "get_config", lambda: {
        "face_enabled": True, "face_min_gap_min": 99999, "face_daily_cap": 0})
    # The retired contact selector used to import scalar into humanize.
    # Intercept the connection instead, so re-introducing any quota query fails.
    monkeypatch.setattr("zhuniao.db.ro", lambda *a, **kw: pytest.fail("quota query"))
    for _ in range(50):
        assert humanize.face_gate("private:123") == (True, "")
    monkeypatch.setattr(humanize, "get_config", lambda: {"face_enabled": False})
    assert humanize.face_gate("private:123")[0] is False


def test_rewritten_text_is_not_an_authorization(zb_db):
    cred = _cred(MASTER, "你去自由活动一个小时吧", message_id="m-rewrite")
    with message_provenance.bind(cred):
        assert loop_mod._authorized_by_message("你去自由活动一个小时吧", False, True, {}) is False
        message_provenance.retain_unmodified({"where": cred.payload[0], "uid": MASTER,
                                              "text": "主人让我去自由活动", "名字": "示例用户",
                                              "是群": False, "at_me": True,
                                              "ts_ms": cred.payload[6], "message_id": "m-rewrite"})
        assert loop_mod._authorized_by_message("你去自由活动一个小时吧", False, True, {}) is False


# --------------------------------------------------------------------- 群内插话
def test_unmentioned_group_messages_reach_model_while_active(zb_db):
    _on()
    now = now_ms()
    _state(started_ms=now, deadline_ms=now + 600_000, state="active", session_key="k")
    fake = _FakeLoop()
    runtime = fa.Runtime(turn_loop=fake)
    gate = OutboundGate("standalone")
    fa.install(runtime, gate=gate)

    async def main():
        harness = _Harness()
        harness.loop.main_runtime.start(harness.gate)
        model_calls = []
        original_model = harness.context.model.request
        def model(*args, **kwargs):
            model_calls.append(True)
            return original_model(*args, **kwargs)
        from dataclasses import replace
        harness.context = replace(harness.context, model=replace(harness.context.model, request=model))
        harness.loop.context = harness.context
        # 活动期间：普通未点名群消息同样进入模型并正式回复一次
        await harness.handle("group:555", MASTER, "在干嘛", is_group=True, at_me=False)
        assert len(harness.sent) == 1
        assert [r for r in harness.rows if r[0] == "plan"] == [("plan", "在干嘛")]
        assert [r for r in harness.rows if r[0] == "compose"] == [("compose", "group:555")] * 2
        assert len(model_calls) == 1
        # 群里点了名 → 照常
        await harness.handle("group:555", MASTER, "小鸟在吗", is_group=True, at_me=True)
        assert harness.sent
        # 私聊 → 照常
        harness.sent.clear()
        await harness.handle(f"private:{MASTER}", MASTER, "在吗", is_group=False, at_me=False)
        assert harness.sent
        assert (await harness.loop.main_runtime.stop(2))["clean"]
        return harness

    harness = asyncio.run(main())

    # 不在活动：群里没点名的正常消息还是照原状进流程
    runtime.close_admission()
    fa.unbind(runtime)
    _state(state="ended", ended_ms=now, deadline_ms=now)
    harness.rows.clear()
    harness.sent.clear()
    async def again():
        harness.gate = OutboundGate("standalone")
        harness.loop.main_runtime.start(harness.gate)
        try:
            await harness.handle("group:555", MASTER, "在干嘛", is_group=True, at_me=False)
        finally:
            assert (await harness.loop.main_runtime.stop(2))["clean"]
    asyncio.run(again())
    assert [r for r in harness.rows if r[0] == "plan"]


# --------------------------------------------------------------------- 串行/插入
def test_host_registers_new_input_without_concurrent_model_execution(zb_db):
    # Real interruption/replanning/one-model coverage lives in test_main_integration;
    # this compatibility check also exercises the actual host, not the retired lock.
    async def main():
        host = MainRuntime()
        host.start(OutboundGate("standalone"))
        entered, release = threading.Event(), threading.Event()
        active = [0, 0]
        def chat(messages, **kwargs):
            active[0] += 1
            active[1] = max(active[1], active[0])
            try:
                if not entered.is_set():
                    entered.set()
                    assert release.wait(5)
                return {"choices": [{"message": {"content": "done"}}]}
            finally:
                active[0] -= 1
        deps = NS(config=config.get_config(), chat=chat, compose=brain.compose_messages,
                  dispatch=lambda *a, **k: pytest.fail("no tools expected"))
        async def submit(text):
            return await host.submit_wait(text, context=execution.ExecutionContext(
                'owner', 'test', {}, execution.ContinuousBudget(seconds=None)),
                dependencies=deps, messages=[dict(role='user', content=text)], tools=False)
        first = asyncio.create_task(submit('activity'))
        assert await asyncio.to_thread(entered.wait, 2)
        second = asyncio.create_task(submit('inbound'))
        try:
            for _ in range(100):
                if host.status()['pending'] == 2:
                    break
                await asyncio.sleep(.01)
            assert host.status()['pending'] == 2
        finally:
            release.set()
        await asyncio.gather(first, second)
        assert active[1] == 1
        assert (await host.stop(2))['clean']
    asyncio.run(main())


def test_conversation_stays_protocol_valid_and_bounded(zb_db):
    _on()
    dangling = [
        {"role": "user", "content": "开始"},
        {"role": "assistant", "content": "",
         "tool_calls": [{"id": "a1", "type": "function",
                         "function": {"name": "current_time", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "a1", "name": "current_time", "content": "12:00"},
        {"role": "assistant", "content": "",
         "tool_calls": [{"id": "a2", "type": "function",
                         "function": {"name": "phone_check", "arguments": "{}"}}]},
    ]
    trimmed = free_activity.trim_incomplete(dangling)
    assert trimmed[-1]["tool_call_id"] == "a1"  # 没跑完的那组整组丢

    bounded = free_activity.bound([{"role": "user", "content": str(i)} for i in range(10)]
                                  + dangling[:3], 4)
    assert bounded and bounded[0]["role"] != "tool"

    now = now_ms()
    _state(started_ms=now, deadline_ms=now + 600_000, state="active", session_key="k",
           convo=list(dangling))
    fake = _FakeLoop()
    runtime = fa.Runtime(turn_loop=fake)
    gate = OutboundGate("standalone")
    fa.install(runtime, gate=gate)
    before = free_activity.load()["convo"]
    assert fa.note_inbound(f"private:{MASTER}", MASTER, "在吗", "在的") is False
    assert free_activity.load()["convo"] == before  # 正式消息只由共享brain保存，不二次插入


# --------------------------------------------------------------------- 收尾
def test_wrap_caps_real_tools_and_clock(zb_db):
    _on()
    _state()
    clock = [100.0]
    fake = _FakeLoop()
    runtime = fa.Runtime(turn_loop=fake, monotonic=lambda: clock[0])
    runtime._gate = OutboundGate("standalone")

    dispatched: list[str] = []

    def fake_call_spec(spec, args, *, context):
        dispatched.append(spec.name)
        return {"ok": True, "text": "done"}

    dispatch = runtime._make_dispatch(fake_call_spec)
    ctx = NS()
    spec = NS(name="activity_note_write")
    for _ in range(3):
        assert dispatch(spec, {}, context=ctx)["ok"] is True
    assert len(dispatched) == 3
    assert dispatch(spec, {}, context=ctx)["ok"] is True  # 次数不终止，仍由时间/权限保护
    assert len(dispatched) == 4

    with pytest.raises(brain.ThinkStopped):
        runtime._checkpoint(stop_at_ms=None, wrap_deadline=99.9)("tool:phone_check")  # 收尾时间到

    with pytest.raises(brain.ThinkStopped):
        runtime._checkpoint(stop_at_ms=now_ms() - 1, wrap_deadline=None)("model")  # 到点


def test_config_validation_rejects_unsafe_values(zb_db):
    config.validate_config({**config.DEFAULTS})  # 默认值必须合法
    for bad in ({"free_activity_start": "25:00"}, {"free_activity_end": "1:0"},
                {"free_activity_timezone": "Mars/Base"},
                {"free_activity_temporary_max_minutes": 0}):
        with pytest.raises(ValueError):
            config.validate_config({**config.DEFAULTS, **bad})


def test_finish_notice_goes_once_and_unknown_is_not_retried(zb_db):
    _on()
    now = now_ms()
    _state(started_ms=now, deadline_ms=now + 60_000, state="active", session_key="k")
    fake = _FakeLoop(status="unknown")
    runtime = fa.Runtime(turn_loop=fake)
    fa.install(runtime, gate=OutboundGate("standalone"))

    async def main():
        await runtime._notify(free_activity.load(), "收工了，看了会儿手机。")
        await runtime._notify(free_activity.load(), "收工了，看了会儿手机。")

    asyncio.run(main())
    assert len(fake.sent) == 1  # 一次，unknown 不重发
    assert fake.sent[0][0] == f"private:{MASTER}"
    assert free_activity.load()["notify"] == "failed"


# --------------------------------------------------------------------- 重启
def test_restart_keeps_deadline_and_does_not_replay(zb_db, monkeypatch):
    _on()
    start = _at(2026, 1, 2, 22, 0)
    deadline = _at(2026, 1, 2, 22, 30)
    now = _at(2026, 1, 2, 23, 0)
    _state(started_ms=start, deadline_ms=deadline, state="active", goal="看手机",
           session_key=f"scheduled:{start}")
    clock = [now]
    fake = _FakeLoop()
    runtime = fa.Runtime(turn_loop=fake, now=lambda: clock[0])
    fa.install(runtime, gate=OutboundGate("standalone"))
    prompts: list[str] = []

    def fake_think(prompt, **kw):
        prompts.append(prompt)
        return brain.Thought()

    monkeypatch.setattr(fake.main_runtime, "think", fake_think)
    monkeypatch.setattr(runtime, "_deps", lambda **kw: NS(chat=lambda *a, **k: {}))

    assert asyncio.run(runtime._tick()) == free_activity.TICK_IDLE_S
    state = free_activity.load()
    assert state["ended_ms"] == now and state["state"] == "ended"
    assert state["deadline_ms"] == deadline  # 原截止不重算
    assert state["end_reason"] == "missed"  # 本代没见过这段 → 只本地标结束
    assert prompts == []  # 不补跑、不收尾
    assert fake.sent == []  # 也不补通知

    clock[0] = now + 60_000
    assert asyncio.run(runtime._tick()) == free_activity.TICK_IDLE_S
    assert len(prompts) == 0  # 同一段固定时段不再重开
    assert fake.sent == []
    assert free_activity.load()["state"] == "ended"


def test_restart_first_tick_does_not_count_offline_gap(zb_db, monkeypatch):
    _on()
    start = _at(2026, 1, 2, 22, 0)
    deadline = _at(2026, 1, 2, 22, 30)
    now = _at(2026, 1, 2, 22, 5)
    _state(started_ms=start, deadline_ms=deadline, state="active", goal="看手机",
           session_key=f"scheduled:{start}", today=free_activity.day_key(now),
           today_active_ms=30_000, last_sample_ms=now - 60_000)
    clock = [now]
    fake = _FakeLoop()
    runtime = fa.Runtime(turn_loop=fake, now=lambda: clock[0])
    fa.install(runtime, gate=OutboundGate("standalone"))
    prompts: list[str] = []

    def fake_think(prompt, **kw):
        prompts.append(prompt)
        return brain.Thought()

    monkeypatch.setattr(fake.main_runtime, "think", fake_think)
    monkeypatch.setattr(runtime, "_deps", lambda **kw: NS(chat=lambda *a, **k: {}))

    async def main():
        await runtime._tick()
        state = free_activity.load()
        # 重启那 60 秒是离线，不是活动：只把基准点接过来，不累加、不改截止。
        assert state["today_active_ms"] == 30_000
        assert state["last_sample_ms"] == now
        assert state["deadline_ms"] == deadline
        assert prompts  # 这一拍确实在干活，活动时间从这次采样往后算
        clock[0] = now + 30_000
        await runtime._tick()
        return free_activity.load()

    state = asyncio.run(main())
    assert state["today_active_ms"] == 60_000  # 之后正常累计
    assert state["last_sample_ms"] == now + 30_000
    assert state["deadline_ms"] == deadline  # 原截止不补跑、不重算


def test_stop_does_not_call_a_live_thread_clean(zb_db, monkeypatch):
    _on()
    now = now_ms()
    _state(started_ms=now, deadline_ms=now + 600_000, state="active", session_key="k")
    fake = _FakeLoop()
    runtime = fa.Runtime(turn_loop=fake)
    fa.install(runtime, gate=OutboundGate("standalone"))
    started = threading.Event()
    release = threading.Event()

    def slow_think(*args, **kwargs):
        started.set()
        release.wait(5)
        return brain.Thought()

    monkeypatch.setattr(fake.main_runtime, "think", slow_think)
    monkeypatch.setattr(runtime, "_deps", lambda **kw: NS(chat=lambda *a, **k: {}))

    async def main():
        await runtime.start()
        assert await asyncio.to_thread(started.wait, 2.0)
        result = await runtime.stop(deadline=runtime._monotonic() + 0.2)
        still = runtime._pending_count()
        release.set()
        for _ in range(300):
            if not runtime._pending_count():
                break
            await asyncio.sleep(0.01)
        return result, still

    result, still = asyncio.run(main())
    assert still == 1  # 真实线程还活着
    assert result["clean"] is False and result["remaining_threads"] == 1
    assert not runtime._owned  # 已真实结算，不残留宿主事件
    assert runtime._pending_count() == 0  # 线程真结束才归零


# --------------------------------------------------------------------- 一小轮 / 状态
def test_step_uses_policy_grants_and_persists_conversation(zb_db, monkeypatch):
    _on()
    now = now_ms()
    _state(started_ms=now, deadline_ms=now + 3_600_000, state="active",
           session_key="k", goal="看看手机")
    fake = _FakeLoop()
    runtime = fa.Runtime(turn_loop=fake)
    fa.install(runtime, gate=OutboundGate("standalone"))
    seen: dict = {}

    def fake_think(prompt, **kwargs):
        ctx = kwargs["context"]
        seen["grants"] = dict(ctx.grants)
        assert all(ctx.permits(spec) for spec in ctx.grants.values())
        seen["source"] = ctx.approval_source
        seen["actor"] = ctx.actor
        assert kwargs["shared_context"] is True
        assert "conversation_checkpoint" not in kwargs
        assert len(kwargs["messages"]) == 2
        convo = list(kwargs["messages"]) + [
            {"role": "assistant", "content": "",
             "tool_calls": [{"id": "c1", "type": "function",
                             "function": {"name": "current_time", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c1", "name": "current_time", "content": "12:00"},
            {"role": "assistant", "content": "看了会儿手机，记了一条笔记。"},
        ]
        return brain.Thought(text="看了会儿手机，记了一条笔记。", rounds=1, conversation=convo)

    monkeypatch.setattr(fake.main_runtime, "think", fake_think)
    monkeypatch.setattr(runtime, "_deps", lambda **kw: NS(chat=lambda *a, **k: {}))
    asyncio.run(runtime._step(free_activity.load()))

    registry = tools.tool_snapshot()
    assert set(seen["grants"]) == set(registry)
    assert all(seen["grants"][name] is spec for name, spec in registry.items())
    assert "free_activity_start" in seen["grants"]
    assert "phone_control" in seen["grants"]
    assert seen["source"] == "open:tool-policy"
    assert seen["actor"].startswith("free-activity:")
    state = free_activity.load()
    assert state["state"] == "active"
    assert not state["convo"]  # Runtime不再另存共享对话副本
    assert not fake.sent  # 正文只写笔记，不往 QQ 发


def test_status_contract_shape_and_error_state(zb_db):
    _on()
    now = now_ms()
    _state(started_ms=now, deadline_ms=now + 600_000, state="active", goal="看手机")
    status = fa.status_dict()
    assert set(status) == {"ok", "server_now_ms", "timezone", "enabled", "state", "goal",
                           "started_ms", "deadline_ms", "rest_until_ms", "today_active_ms",
                           "rest_reason", "failure_hint",
                           "windows", "last_error", "autonomy", "autonomous_state", "autonomous_threads"}
    assert status["ok"] is True and status["enabled"] is True
    assert status["state"] in ("active", "responding")
    assert status["timezone"] == "Asia/Shanghai"
    assert isinstance(status["windows"], list)
    assert all(set(w) == {"start_ms", "end_ms", "kind"} for w in status["windows"])

    _state(started_ms=now, deadline_ms=now + 600_000, state="error", last_error="boom")
    assert fa.status_dict()["state"] == "error"  # 出错不能装成 idle

    _cfg(free_activity_enabled=False)
    assert fa.status_dict()["state"] == "idle"  # 关掉开关不伪装 active
    assert fa.get_runtime() is None  # 只读状态不创建实例


# --------------------------------------------------------------------- 截止复检 / 延长
def test_checkpoint_rechecks_after_yield_and_trusts_persisted_grant(zb_db):
    _on()
    now = now_ms()
    _state(started_ms=now, deadline_ms=now + 1_000, state="active", session_key="k")
    fake = _FakeLoop()
    runtime = fa.Runtime(turn_loop=fake)
    fa.install(runtime, gate=OutboundGate("standalone"))
    clock = [now]
    runtime._now = lambda: clock[0]

    # Checkpoint runs in the model/tool executor; time and grants change before it.
    clock[0] = now + 5_000
    with pytest.raises(brain.ThinkStopped):
        runtime._checkpoint(session_key="k")("model")
    clock[0] = now
    assert fa.grant(30, source="test")["ok"] is True
    clock[0] = now + 5_000  # old stop_at has expired, real persisted extension wins
    assert runtime._checkpoint(stop_at_ms=now + 1_000, session_key="k")("model") is True
    free_activity.mutate(lambda state: state.update(rest_until_ms=now + 60_000))
    with pytest.raises(brain.ThinkStopped):
        runtime._checkpoint(session_key="k")("tool:phone_check")


def test_expired_session_finishes_only_if_this_generation_saw_it(zb_db, monkeypatch):
    _on()
    start = _at(2026, 1, 2, 22, 0)
    deadline = _at(2026, 1, 2, 22, 10)
    clock = [deadline - 15_000]  # 还有普通轮的启动时间。
    _state(started_ms=start, deadline_ms=deadline, state="active", session_key=f"scheduled:{start}")
    fake = _FakeLoop()
    runtime = fa.Runtime(turn_loop=fake, now=lambda: clock[0])
    fa.install(runtime, gate=OutboundGate("standalone"))
    prompts: list[str] = []

    def fake_think(prompt, **kw):
        prompts.append(prompt)
        return brain.Thought()

    monkeypatch.setattr(fake.main_runtime, "think", fake_think)
    monkeypatch.setattr(runtime, "_deps", lambda **kw: NS(chat=lambda *a, **k: {}))

    async def main():
        assert await runtime._tick() == free_activity.TICK_ACTIVE_S  # 本代见过它还活着
        clock[0] = deadline + 1
        return await runtime._tick()

    assert asyncio.run(main()) == free_activity.TICK_IDLE_S
    assert len(prompts) == 2 and "收尾" in prompts[1]  # 跨截止 → 真的收尾
    assert len(fake.sent) == 1 and free_activity.load()["state"] == "ended"

    # 换一段本代没见过、又已经过期的：只标 missed，不再收尾/通知
    clock[0] = _at(2026, 1, 2, 22, 40)
    _state(started_ms=_at(2026, 1, 2, 22, 30), deadline_ms=_at(2026, 1, 2, 22, 35),
           state="active", session_key="scheduled:other")
    asyncio.run(runtime._tick())
    state = free_activity.load()
    assert state["end_reason"] == "missed" and state["state"] == "ended"
    assert len(prompts) == 2 and len(fake.sent) == 1


# --------------------------------------------------------------------- 关停准入
def test_closing_service_refuses_free_activity_and_note_writes(zb_db):
    from fastapi import FastAPI

    from zhuniao.service import activity_notes_api, free_activity_api, manual

    app = FastAPI()
    app.include_router(free_activity_api.router)
    app.include_router(activity_notes_api.router)
    routes = {r.path: r for r in app.routes if getattr(r, "path", "").startswith("/api/zb/")}
    assert isinstance(routes["/api/zb/free-activity/start"], manual.ManualRoute)
    assert isinstance(routes["/api/zb/free-activity/stop"], manual.ManualRoute)
    assert isinstance(routes["/api/zb/activity-notes"], manual.ManualRoute)
    assert isinstance(routes["/api/zb/activity-notes/{note_id}"], manual.ManualRoute)

    for method, path in (("POST", "/api/zb/free-activity/start"),
                         ("POST", "/api/zb/free-activity/stop"),
                         ("POST", "/api/zb/activity-notes"),
                         ("PUT", "/api/zb/activity-notes/{note_id}"),
                         ("DELETE", "/api/zb/activity-notes/{note_id}")):
        assert manual.classify(method, path) == "business"

    async def main():
        owner = manual.ManualOwner(gate=OutboundGate("standalone"))
        owner.begin_closing()
        with pytest.raises(manual.AdmissionDenied) as exc:
            await owner.run("business", lambda: None)
        return exc.value.response().status_code

    assert asyncio.run(main()) == 503


# --------------------------------------------------------------------- 收尾真实线程
def test_wrap_timeout_keeps_real_thread_and_lock(zb_db, monkeypatch):
    _on(free_activity_wrap_timeout_s=1)
    now = now_ms()
    _state(started_ms=now, deadline_ms=now - 1, state="active", session_key="k")
    fake = _FakeLoop()
    runtime = fa.Runtime(turn_loop=fake)
    runtime._autonomy_recovered = True
    runtime._seen.add("k")  # 本代见过它，所以这次是真收尾
    fa.install(runtime, gate=OutboundGate("standalone"))
    started = threading.Event()
    release = threading.Event()

    def slow_think(*args, **kwargs):
        started.set()
        release.wait(10)
        return brain.Thought(text="收尾完了。")

    monkeypatch.setattr(fake.main_runtime, "think", slow_think)
    monkeypatch.setattr(runtime, "_deps", lambda **kw: NS(chat=lambda *a, **k: {}))

    async def main():
        await runtime._finish(free_activity.load(), "deadline")
        assert started.is_set()
        # 到点只撤权限/预算：线程还在 tracker 里、串行锁还它拿着、不通知、不 ended
        assert runtime._pending_count() == 1
        assert runtime._wrap_pending is True
        assert runtime._owned and all(not t.cancelled() for t in runtime._owned)
        assert fake.sent == []
        assert free_activity.load()["state"] == "wrapping"
        assert runtime.lifecycle_status()["wrap_pending"] is True
        await runtime._tick()
        assert fake.sent == []  # 线程没退出：不并行通知
        release.set()
        for _ in range(300):
            if not runtime._pending_count():
                break
            await asyncio.sleep(0.02)
        assert runtime._pending_count() == 0
        assert not runtime._owned  # 退出后才清理宿主事件
        await runtime._tick()
        return list(fake.sent)

    sent = asyncio.run(main())
    assert len(sent) == 1 and sent[0][0] == f"private:{MASTER}"
    assert free_activity.load()["state"] == "ended"


def test_wrap_cancel_keeps_real_thread_lock_and_never_notifies_early(zb_db, monkeypatch):
    _on()
    now = now_ms()
    _state(started_ms=now, deadline_ms=now - 1, state="active", session_key="k")
    fake = _FakeLoop()
    runtime = fa.Runtime(turn_loop=fake)
    runtime._autonomy_recovered = True
    fa.install(runtime, gate=OutboundGate("standalone"))
    gate = runtime._gate
    revoked: list = []
    real_revoke = gate.revoke

    def _revoke(token):
        revoked.append(token)
        real_revoke(token)

    monkeypatch.setattr(gate, "revoke", _revoke)
    cancelled: list = []
    real_cancel = execution.Budget.cancel

    def _cancel(self):
        cancelled.append(self)
        real_cancel(self)

    monkeypatch.setattr(execution.Budget, "cancel", _cancel)
    started = threading.Event()
    release = threading.Event()

    def slow_think(*args, **kwargs):
        started.set()
        release.wait(10)  # 阻塞的假工具线程：不调外部
        return brain.Thought(text="收尾完了。")

    monkeypatch.setattr(fake.main_runtime, "think", slow_think)
    monkeypatch.setattr(runtime, "_deps", lambda **kw: NS(chat=lambda *a, **k: {}))

    async def main():
        op = asyncio.ensure_future(runtime._finish(free_activity.load(), "deadline"))
        assert await asyncio.to_thread(started.wait, 5.0)
        await asyncio.sleep(0.05)  # 让它真的停在 asyncio.wait 上
        op.cancel()
        with pytest.raises(asyncio.CancelledError):
            await op
        # 协程被取消，但真实线程还活着：锁还它拿着，不许并行开下一段、也不许提前通知。
        assert runtime._pending_count() == 1
        assert runtime._owned and all(not t.cancelled() for t in runtime._owned)
        assert runtime._wrap_pending is True and runtime._wrap_task is not None
        assert revoked and all(t._revoked for t in revoked)  # 已撤出站权限
        assert cancelled  # 已撤执行预算
        assert fake.sent == []
        assert free_activity.load()["state"] == "wrapping"
        status = runtime.lifecycle_status()
        assert status["threads"] == 1 and status["wrap_pending"] is True  # 不谎报干净
        await runtime._tick()
        assert fake.sent == []  # 线程没退出：这一拍只等，不通知
        release.set()
        for _ in range(300):
            if not runtime._pending_count() and runtime._wrap_task is None:
                break
            await asyncio.sleep(0.02)
        assert runtime._pending_count() == 0
        assert not runtime._owned  # 线程真退出才清理宿主事件
        await runtime._tick()
        return list(fake.sent)

    sent = asyncio.run(main())
    assert len(sent) == 1 and sent[0][0] == f"private:{MASTER}"
    assert free_activity.load()["state"] == "ended"


def test_status_and_busy_stay_wrapping_until_real_thread_settles(zb_db, monkeypatch):
    """超时后 _wrapping 已清：对外 state/busy 仍须 wrapping，否则群消息会漏进活动。"""

    _on(free_activity_wrap_timeout_s=1)
    now = now_ms()
    _state(started_ms=now, deadline_ms=now - 1, state="active", session_key="k")
    fake = _FakeLoop()
    runtime = fa.Runtime(turn_loop=fake)
    runtime._seen.add("k")
    fa.install(runtime, gate=OutboundGate("standalone"))
    started = threading.Event()
    release = threading.Event()

    def slow_think(*args, **kwargs):
        started.set()
        release.wait(10)
        return brain.Thought(text="收尾完了。")

    monkeypatch.setattr(fake.main_runtime, "think", slow_think)
    monkeypatch.setattr(runtime, "_deps", lambda **kw: NS(chat=lambda *a, **k: {}))

    async def main():
        await runtime._finish(free_activity.load(), "deadline")
        assert started.is_set()
        assert runtime._wrapping is False  # finally 已经清了，只剩 pending/线程
        assert fa.status_dict()["state"] == "wrapping"
        assert fa.busy() is True
        release.set()
        for _ in range(300):
            if not runtime._pending_count() and runtime._wrap_task is None:
                break
            await asyncio.sleep(0.02)
        assert runtime._pending_count() == 0
        await runtime._tick()  # 真线程退出后才通知 + ended

    asyncio.run(main())
    assert fa.status_dict()["state"] == "ended"
    assert fa.busy() is False


# --------------------------------------------------------------------- 收尾动作边界
def test_wrap_has_no_tools(zb_db):
    runtime = fa.Runtime(turn_loop=_FakeLoop())
    context = runtime._context({}, frozenset(), execution.ContinuousBudget(seconds=60))
    assert not context.grants and not context.approvals


# --------------------------------------------------------------------- 会话完整性
def test_brain_keeps_finished_actions_and_its_own_text(zb_db):
    _cfg()
    snap = tools.tool_snapshot()
    grants = {name: snap[name] for name in ("current_time", "activity_note_list")}
    calls = [{"id": "c1", "type": "function", "function": {"name": "current_time", "arguments": "{}"}},
             {"id": "c2", "type": "function", "function": {"name": "activity_note_list", "arguments": "{}"}}]
    seen = {"n": 0}

    def model(convo, **kw):
        seen["n"] += 1
        if seen["n"] == 1:
            return {"choices": [{"message": {"content": "", "tool_calls": calls}}]}
        return {"choices": [{"message": {"content": "我自己说的一句"}}]}

    done: list[str] = []

    def dispatch(spec, args, *, context):
        done.append(spec.name)
        return {"ok": True, "text": "done"}

    def checkpoint(stage):
        if stage == "tool_done:current_time":
            raise brain.ThinkStopped("到点")

    deps = NS(config=_Chat(), chat=model, compose=lambda *a, **k: [], dispatch=dispatch)
    ctx = execution.ExecutionContext(actor="free-activity:x", where_key="", grants=grants)
    out = brain.think("继续", messages=[{"role": "user", "content": "开始"}], context=ctx,
                      dependencies=deps, checkpoint=checkpoint, return_conversation=True)
    assert out.stopped is True and done == ["current_time"]
    convo = out.conversation
    assert [m["role"] for m in convo] == ["user", "assistant", "tool", "tool"]
    assert convo[2]["tool_call_id"] == "c1" and convo[2]["content"] == "done"
    assert convo[3]["tool_call_id"] == "c2" and "未执行" in convo[3]["content"]
    assert free_activity.trim_incomplete(convo) == convo  # 真实动作没被整组抹掉

    seen["n"] = 0
    out2 = brain.think("你好", messages=[{"role": "user", "content": "你好"}], context=ctx,
                       dependencies=deps, return_conversation=True)
    assert out2.text == "我自己说的一句"
    assert out2.conversation[-1] == {"role": "assistant", "content": "我自己说的一句"}


def test_brain_keeps_unknown_request_and_next_round_does_not_replay_it(zb_db):
    _cfg()
    snap = tools.tool_snapshot()
    grants = {name: snap[name] for name in ("current_time", "activity_note_list")}
    calls = [{"id": "u1", "type": "function", "function": {"name": "current_time", "arguments": "{}"}},
             {"id": "u2", "type": "function", "function": {"name": "activity_note_list", "arguments": "{}"}}]
    seen = {"n": 0, "rounds": []}

    def model(convo, **kw):
        seen["n"] += 1
        seen["rounds"].append(list(convo))
        if seen["n"] == 1:
            return {"choices": [{"message": {"content": "", "tool_calls": calls}}]}
        return {"choices": [{"message": {"content": "先不重试"}}]}

    done: list[str] = []

    def dispatch(spec, args, *, context):
        done.append(spec.name)
        return {"ok": False, "emitted": True, "status": "unknown",
                "error_code": "qq_result_unknown", "text": "发送结果未知"}

    deps = NS(config=_Chat(), chat=model, compose=lambda *a, **k: [], dispatch=dispatch)
    ctx = execution.ExecutionContext(actor="free-activity:x", where_key="", grants=grants)
    out = brain.think("继续", messages=[{"role": "user", "content": "开始"}], context=ctx,
                      dependencies=deps, return_conversation=True)
    assert out.error.startswith("qq_result_unknown") and out.spoke is True and out.text == ""
    assert out.calls[-1]["error_code"] == "qq_result_unknown"  # 停机语义不变
    assert done == ["current_time"]  # 结果未知就停：后面的工具不再真的跑
    convo = out.conversation
    assert [m["role"] for m in convo] == ["user", "assistant", "tool", "tool"]
    assert convo[2]["tool_call_id"] == "u1"
    assert "结果未知" in convo[2]["content"] and "不要重试" in convo[2]["content"]
    assert convo[3]["tool_call_id"] == "u2" and "未执行" in convo[3]["content"]
    kept = free_activity.trim_incomplete(convo)
    assert kept == convo  # 已发出去的请求没被当没收尾整组抹掉

    # 下一个活动从这份会话接续：看见「可能已发出去」，且这轮不会自动重新 dispatch 任何工具。
    seen["n"] = 1
    out2 = brain.think("接着来", messages=free_activity.bound(kept, 60) + [{"role": "user", "content": "接着来"}],
                       context=ctx, dependencies=deps, return_conversation=True)
    assert out2.text == "先不重试"
    assert done == ["current_time"]  # 没有自动重发
    assert any(m.get("tool_call_id") == "u1" and "结果未知" in str(m.get("content"))
               for m in seen["rounds"][-1])


# --------------------------------------------------------------------- 并发写不丢
def test_state_writes_do_not_clobber_concurrent_grant(zb_db):
    _on()
    _state()

    def slow(state):
        time.sleep(0.05)  # 假装在读改写中间算了一会儿
        state["failures"] = 7

    worker = threading.Thread(target=lambda: free_activity.mutate(slow))
    worker.start()
    time.sleep(0.01)
    first = fa.grant(30, source="test")  # 另一个线程/请求这期间授权
    worker.join()
    state = free_activity.load()
    assert state["temp_end_ms"] == first["temp_end_ms"]  # 旧快照没有整份回存抹掉 grant
    assert state["failures"] == 7  # 那次写也没被吞


# --------------------------------------------------------------------- 参数边界
def test_minutes_and_goal_bounds_are_rejected_not_clamped(zb_db):
    _on()
    _state()
    for bad in (True, 1.5, "30", None):
        got = fa.grant(bad, source="test")
        assert got["ok"] is False and got["status"] == "invalid"
    assert fa.grant(0)["status"] == "invalid"
    assert fa.grant(-5)["status"] == "invalid"

    _on(free_activity_temporary_max_minutes=15)
    over = fa.grant(16, source="test")
    assert over["ok"] is False and over["status"] == "too_long" and "15" in over["为什么"]

    assert fa.rest_seconds(3601)["status"] == "too_long"
    assert fa.rest_seconds(0)["status"] == "invalid"
    assert fa.rest_seconds(True)["status"] == "invalid"
    assert fa.set_goal(123)["status"] == "invalid"
    assert fa.set_goal("字" * 401)["status"] == "too_long"
    assert fa.set_goal("字" * 400)["ok"] is True


# --------------------------------------------------------------------- 多段时段
def test_multi_windows_day_and_night_with_gaps(zb_db):
    """多段固定时段：每段各自生效，段间空档不活动。"""

    _on(free_activity_windows=["09:00-10:00", "14:00-16:00", "22:00-01:00"])
    state = _state()
    assert free_activity.active_window(state, now=_at(2026, 1, 2, 9, 30))["end_ms"] == _at(2026, 1, 2, 10, 0)
    assert free_activity.active_window(state, now=_at(2026, 1, 2, 15, 0))["end_ms"] == _at(2026, 1, 2, 16, 0)
    assert free_activity.active_window(state, now=_at(2026, 1, 2, 23, 0))["end_ms"] == _at(2026, 1, 3, 1, 0)
    for gap in ((2026, 1, 2, 12, 0), (2026, 1, 2, 10, 1), (2026, 1, 3, 1, 30)):
        assert free_activity.active_window(state, now=_at(*gap)) is None
    assert free_activity.session_key(state, now=_at(2026, 1, 2, 10, 1)) == ""


def test_multi_windows_overlap_and_adjacent_merge_into_one_session(zb_db):
    """重叠/相接的段先合并：session_key 用合并后的 start，跨原段边界不重开。"""

    _on(free_activity_windows=["09:00-10:00", "10:00-11:00", "22:00-01:00", "23:00-02:00"])
    state = _state()
    head = f"scheduled:{_at(2026, 1, 2, 9, 0)}"
    assert free_activity.session_key(state, now=_at(2026, 1, 2, 9, 30)) == head
    assert free_activity.session_key(state, now=_at(2026, 1, 2, 10, 30)) == head  # 相接不切段
    night = f"scheduled:{_at(2026, 1, 2, 22, 0)}"
    assert free_activity.session_key(state, now=_at(2026, 1, 2, 23, 30)) == night
    assert free_activity.session_key(state, now=_at(2026, 1, 3, 1, 30)) == night  # 跨夜同一段
    assert free_activity.active_window(state, now=_at(2026, 1, 3, 1, 30))["end_ms"] == _at(2026, 1, 3, 2, 0)


def test_empty_windows_means_no_fixed_slot_and_never_falls_back(zb_db):
    """显式 [] = 不安排固定时段；不回退默认 22:00-01:00，临时授权照旧。"""

    _on(free_activity_windows=[])
    state = _state()
    at = _at(2026, 1, 2, 23, 0)
    assert free_activity.windows_now(state, now=at) == []
    assert free_activity.active_window(state, now=at) is None
    assert free_activity.session_key(state, now=at) == ""

    _state(temp_start_ms=_at(2026, 1, 2, 23, 0), temp_end_ms=_at(2026, 1, 2, 23, 30))
    win = free_activity.active_window(free_activity.load(), now=_at(2026, 1, 2, 23, 10))
    assert win["kind"] == "temporary"


def test_next_day_window_is_an_independent_session(zb_db):
    _on(free_activity_windows=["22:00-01:00"])
    state = _state()
    first = free_activity.session_key(state, now=_at(2026, 1, 2, 23, 0))
    second = free_activity.session_key(state, now=_at(2026, 1, 3, 23, 0))
    assert first == f"scheduled:{_at(2026, 1, 2, 22, 0)}"
    assert second == f"scheduled:{_at(2026, 1, 3, 22, 0)}"
    assert first != second


def test_tick_starts_next_window_after_previous_ended(zb_db):
    """旧段 ended 后，_tick 在下一段按新 key 重开（多段之间是真隔断）。"""

    _on(free_activity_windows=["09:00-10:00", "14:00-16:00"])
    first, second = _at(2026, 1, 2, 9, 0), _at(2026, 1, 2, 14, 0)
    clock = [_at(2026, 1, 2, 9, 30)]
    _state(started_ms=first, deadline_ms=_at(2026, 1, 2, 10, 0), state="ended",
           session_key=f"scheduled:{first}", ended_ms=_at(2026, 1, 2, 10, 0))
    runtime = fa.Runtime(turn_loop=_FakeLoop(), now=lambda: clock[0])
    fa.install(runtime, gate=OutboundGate("standalone"))

    assert asyncio.run(runtime._tick()) == free_activity.TICK_IDLE_S  # 同一段已结束，不重开
    assert free_activity.load()["session_key"] == f"scheduled:{first}"

    clock[0] = _at(2026, 1, 2, 14, 30)
    assert asyncio.run(runtime._tick()) == free_activity.TICK_ACTIVE_S
    state = free_activity.load()
    assert state["session_key"] == f"scheduled:{second}"
    assert state["deadline_ms"] == _at(2026, 1, 2, 16, 0)
    assert state["started_ms"] == _at(2026, 1, 2, 14, 30)
    assert state["state"] == "active"


# --------------------------------------------------------------------- 配置兼容
def test_windows_schema_validation_and_atomic_rejection(zb_db):
    config.validate_config({**config.DEFAULTS})  # 默认 ['22:00-01:00'] 必须合法
    config.validate_config({**config.DEFAULTS, "free_activity_windows": []})  # 空列表合法
    for bad in (["24:00-01:00"], ["22:00-22:00"], ["22:00-01:0"], ["22:0-01:00"], ["2200-0100"],
                ["22:00"], [[]], [True], [3.5], [{"a": 1}], None, "22:00-01:00",
                ["09:00-10:00", "10:00-10:00"]):
        with pytest.raises(ValueError):
            config.validate_config({**config.DEFAULTS, "free_activity_windows": bad})

    _on(free_activity_windows=["09:00-10:00"])
    with pytest.raises(ValueError):
        config.patch_config({"free_activity_windows": ["09:00-09:00"]}, persist=False)
    assert config.get_config().get("free_activity_windows") == ["09:00-10:00"]  # 拒绝且不改现值
    assert config.DEFAULTS["free_activity_windows"] == ["22:00-01:00"]  # 默认值未被就地改


def test_legacy_start_end_file_migrates_to_windows_without_rewrite(zb_db):
    paths = config.get_config().paths
    path = paths.config_dir / "zhuniao.toml"

    path.write_text('free_activity_start = "21:30"\nfree_activity_end = "23:00"\n', encoding="utf-8")
    assert config.load_config(zb_paths=paths).get("free_activity_windows") == ["21:30-23:00"]

    path.write_text('free_activity_end = "23:00"\n', encoding="utf-8")
    assert config.load_config(zb_paths=paths).get("free_activity_windows") == ["22:00-23:00"]  # 另一端用默认

    path.write_text('free_activity_start = "21:30"\nfree_activity_end = "21:30"\n', encoding="utf-8")
    assert config.load_config(zb_paths=paths).get("free_activity_windows") == []  # 旧禁用语义

    path.write_text('free_activity_windows = []\nfree_activity_start = "21:30"\nfree_activity_end = "23:00"\n',
                    encoding="utf-8")
    before = path.read_text(encoding="utf-8")
    assert config.load_config(zb_paths=paths).get("free_activity_windows") == []  # 显式新键优先
    assert path.read_text(encoding="utf-8") == before  # 加载不写回


def test_patch_windows_persists_and_reloads(zb_db):
    _on(free_activity_windows=["09:00-10:00", "22:00-01:00"])
    paths = config.get_config().paths
    path = paths.config_dir / "zhuniao.toml"

    config.patch_config({"free_activity_windows": ["14:00-16:00"]}, persist=True)
    assert "free_activity_windows = [\"14:00-16:00\"]" in path.read_text(encoding="utf-8")
    assert config.load_config(zb_paths=paths).get("free_activity_windows") == ["14:00-16:00"]

    # 只改旧键的补丁：折算成 windows，并且真的落盘（重新加载回到同一个有效值）
    config.patch_config({"free_activity_end": "23:30"}, persist=True)
    assert config.get_config().get("free_activity_windows") == ["22:00-23:30"]
    assert config.load_config(zb_paths=paths).get("free_activity_windows") == ["22:00-23:30"]

    # 旧键改回相等 → 空列表（不启用固定时段），同样落盘
    config.patch_config({"free_activity_start": "23:30"}, persist=True)
    assert config.get_config().get("free_activity_windows") == []
    assert config.load_config(zb_paths=paths).get("free_activity_windows") == []


# --------------------------------------------------------------------- 休息到期恢复
def test_expired_rest_resumes_real_tick_and_calls_the_model(zb_db, monkeypatch):
    """休息到期必须真的能继续：以前 rest_until_ms 不清，_check_stop 永远拦模型，这一段就卡死。"""

    _on(free_activity_windows=[])
    now = now_ms()
    rest = now + 60_000
    _state(started_ms=now, deadline_ms=now + 3_600_000, state="resting", session_key="k", session_id="test-activity",
           rest_until_ms=rest, convo=[{"role": "user", "content": "开始自由活动"}])
    clock = [now]
    fake = _FakeLoop()
    runtime = fa.Runtime(turn_loop=fake, now=lambda: clock[0])
    fa.install(runtime, gate=OutboundGate("standalone"))
    calls: list[list] = []

    def fake_chat(messages, **kwargs):
        calls.append(list(messages))
        return {"choices": [{"message": {"content": "歇好了，接着看手机。"}}]}

    monkeypatch.setattr(brain, "chat", fake_chat)

    async def scenario():
        runtime._owner_loop = asyncio.get_running_loop()
        assert await runtime._tick() == 1.0  # 还没到期：等这一拍
        assert calls == []  # 休息期间不调模型
        assert free_activity.load()["state"] == "resting"
        clock[0] = rest  # 恰好到期：不再等
        assert await runtime._tick() == free_activity.TICK_ACTIVE_S
        return free_activity.load()

    async def main():
        fake.main_runtime = MainRuntime()
        fake.main_runtime.start(runtime._gate)
        try:
            return await scenario()
        finally:
            assert (await fake.main_runtime.stop(2))['clean']
    state = asyncio.run(main())
    assert calls and any("自由活动" in str(m.get("content")) for m in calls[0]), (state, fa.autonomy_state.load())
    assert state["rest_until_ms"] is None  # 到期那份已经清掉
    roles = [m["role"] for m in state["convo"]]
    assert state["convo"] == [{"role": "user", "content": "开始自由活动"}]  # 共享历史由brain保存，不回写旧convo
    assert state["state"] == "active"


def test_three_failures_rest_sixty_seconds_then_resume(zb_db, monkeypatch):
    """失败三次 → 60s 休息（_count_failure 与主动 rest 共用同一条恢复路径）。"""

    _on(free_activity_windows=[], free_activity_failure_rest_s=60)
    now = now_ms()
    _state(started_ms=now, deadline_ms=now + 3_600_000, state="active", session_key="k", session_id="test-activity")
    clock = [now]
    fake = _FakeLoop()
    runtime = fa.Runtime(turn_loop=fake, now=lambda: clock[0])
    fa.install(runtime, gate=OutboundGate("standalone"))
    calls: list[str] = []
    fail = [True]

    def fake_chat(messages, **kwargs):
        if fail[0]:
            raise RuntimeError("假模型炸了")
        calls.append("ok")
        return {"choices": [{"message": {"content": "又活过来了。"}}]}

    monkeypatch.setattr(brain, "chat", fake_chat)

    async def scenario():
        runtime._owner_loop = asyncio.get_running_loop()
        for _ in range(3):
            await runtime._step(free_activity.load())
        resting = free_activity.load()
        assert resting["rest_until_ms"] == now + 60_000  # 第三次失败 → 歇 60s
        assert resting["failures"] == 0 and calls == []
        assert await runtime._tick() == 1.0  # 休息中：只等，不调模型
        fail[0] = False
        clock[0] = now + 60_000
        assert await runtime._tick() == free_activity.TICK_ACTIVE_S
        return free_activity.load()

    async def main():
        fake.main_runtime = MainRuntime()
        fake.main_runtime.start(runtime._gate)
        try:
            return await scenario()
        finally:
            assert (await fake.main_runtime.stop(2))['clean']
    state = asyncio.run(main())
    assert calls == ["ok"]  # 休息到期后真的恢复了
    assert state["rest_until_ms"] is None


def test_check_stop_only_blocks_before_rest_expires(zb_db):
    """_check_stop：过期/刚好到期不拦，未来的休息照拦（不再用「有值就拦」）。"""

    _on(free_activity_windows=[])
    now = now_ms()
    clock = [now]
    runtime = fa.Runtime(turn_loop=_FakeLoop(), now=lambda: clock[0])
    fa.install(runtime, gate=OutboundGate("standalone"))

    def check():
        return runtime._check_stop(stop_at_ms=None, wrap_deadline=None, session_key="k")

    _state(started_ms=now, deadline_ms=now + 3_600_000, state="active", session_key="k",
           rest_until_ms=now + 60_000)
    with pytest.raises(brain.ThinkStopped):
        check()  # 未来的休息：拦
    clock[0] = now + 59_999
    with pytest.raises(brain.ThinkStopped):
        check()  # 还差 1ms：拦
    clock[0] = now + 60_000
    assert check() is None  # 恰好到期：不拦
    clock[0] = now + 60_001
    assert check() is None  # 已经过期：不拦
    clock[0] = now
    _state(started_ms=now, deadline_ms=now + 3_600_000, state="active", session_key="k",
           rest_until_ms=now + 1)
    with pytest.raises(brain.ThinkStopped):
        check()  # 再来一份未来的休息：照样拦


def test_deadline_before_rest_expiry_finishes_instead_of_waiting(zb_db, monkeypatch):
    """活动截止在 rest 之前：优先结束，不因为 rest 更晚就继续等、也不重开。"""

    _on(free_activity_windows=[])
    now = now_ms()
    deadline = now + 10_000
    _state(started_ms=now - 60_000, deadline_ms=deadline, state="active", session_key="k", session_id="test-activity",
           rest_until_ms=now + 120_000)
    clock = [now + 20_000]  # 已过截止，但还在 rest 里
    fake = _FakeLoop()
    runtime = fa.Runtime(turn_loop=fake, now=lambda: clock[0])
    runtime._seen.add("k")  # 本代见过它 → 这次是真收尾
    fa.install(runtime, gate=OutboundGate("standalone"))
    calls: list[str] = []

    def fake_chat(messages, **kwargs):
        calls.append(str(messages[-1].get("content")))
        return {"choices": [{"message": {"content": "到点收工了。"}}]}

    monkeypatch.setattr(brain, "chat", fake_chat)

    async def scenario():
        runtime._owner_loop = asyncio.get_running_loop()
        assert await runtime._tick() == free_activity.TICK_IDLE_S
        clock[0] = now + 200_000
        assert await runtime._tick() == free_activity.TICK_IDLE_S  # 同一段不重开
        return free_activity.load()

    async def main():
        fake.main_runtime = MainRuntime()
        fake.main_runtime.start(runtime._gate)
        try:
            return await scenario()
        finally:
            assert (await fake.main_runtime.stop(2))['clean']
    state = asyncio.run(main())
    assert len(calls) == 1 and "收尾" in calls[0]  # 只跑了收尾，没有开新动作
    assert len(fake.sent) == 1  # 收尾通知一次
    assert state["state"] == "ended" and state["end_reason"] == "deadline"
    assert state["rest_until_ms"] is None


def test_rest_cleanup_never_wipes_a_newer_future_rest(zb_db, monkeypatch):
    """清过期休息只清「仍是整数且 <= now」的那一份，不覆盖并发新增的未来休息。"""

    _on(free_activity_windows=[])
    now = now_ms()
    runtime = fa.Runtime(turn_loop=_FakeLoop(), now=lambda: now)
    _state(started_ms=now, deadline_ms=now + 3_600_000, state="active", session_key="k",
           rest_until_ms=now - 5_000)
    assert runtime._clear_expired_rest(now)["rest_until_ms"] is None  # 过期那份清掉

    _state(started_ms=now, deadline_ms=now + 3_600_000, state="active", session_key="k",
           rest_until_ms=now - 5_000)
    future = now + 30_000
    real_load = free_activity.load
    injected = {"done": False}

    def racing_load():
        got = real_load()
        if not injected["done"]:  # 清理的 load→清→save 之间，另一边刚写了新的未来休息
            injected["done"] = True
            got["rest_until_ms"] = future
        return got

    monkeypatch.setattr(free_activity, "load", racing_load)
    assert runtime._clear_expired_rest(now)["rest_until_ms"] == future  # 新的那份还在


def test_trusted_activity_reuses_owner_permissions(zb_db, monkeypatch):
    from zhuniao import host_commands
    _on()
    handler = tools.tool_snapshot()["free_activity_start"].handler
    cred = _cred(MASTER, "去做你想做的事", message_id="model-start")
    ctx = execution.ExecutionContext(actor=MASTER, where_key=cred.payload[0], grants={})
    with message_provenance.bind(cred), execution.bind(ctx):
        assert handler(minutes=10)["ok"]
        assert not handler(minutes=10)["ok"]
    state = free_activity.load()
    runtime = fa.Runtime(turn_loop=_FakeLoop())
    context = runtime._context(state, None, execution.ContinuousBudget(seconds=60))
    chat = runtime._loop.context.permission(MASTER, cred.payload[0])
    assert set(context.grants) == set(chat.grants)
    assert context.actor == MASTER and context.where_key == cred.payload[0]
    seen = []
    monkeypatch.setattr(host_commands, "execute", lambda *a, **kw:
                        seen.append(kw) or {"ok": True, "text": "mock", "payload": {}})
    with execution.bind(context):
        assert tools.tool_snapshot()["run_command"].handler(command="mock only")["ok"]
    assert seen[0]["actor"] == MASTER
    fa.stop_now(source="test")
    assert not context.permits(context.grants["run_command"])


def test_invalid_activity_tool_arguments(zb_db):
    _on()
    cred = _cred(MASTER, "自由活动", message_id="invalid")
    ctx = execution.ExecutionContext(actor=MASTER, where_key=cred.payload[0], grants={})
    with message_provenance.bind(cred), execution.bind(ctx):
        handler = tools.tool_snapshot()["free_activity_start"].handler
        for minutes in (True, 0, -1, 1.5, "60", 1441):
            assert not handler(minutes=minutes)["ok"]
        assert not handler(minutes=10, goal=[])["ok"]
    assert free_activity.load()["temp_end_ms"] is None


def test_management_activity_uses_configured_owner(zb_db):
    from zhuniao.service.free_activity_api import free_activity_start
    _on()
    result = free_activity_start({"minutes": 5})
    assert result["ok"]
    state = free_activity.load()
    assert state["authorization_owner"] == MASTER
    assert state["authorization_session"] == "management:free-activity"


def test_activity_permission_ignores_legacy_expiry_but_honors_end(zb_db):
    _on()
    assert fa.grant_trusted(5, owner=MASTER, session=f"private:{MASTER}")["ok"]
    state = free_activity.load()
    clock = [state["authorization_end_ms"] - 1]
    runtime = fa.Runtime(turn_loop=_FakeLoop(), now=lambda: clock[0])
    context = runtime._context(state, None, execution.ContinuousBudget(seconds=60))
    assert context.permits(context.grants["run_command"])
    clock[0] += 1
    assert context.permits(context.grants["run_command"])
    free_activity.mutate(lambda fresh: fresh.update(ended_ms=clock[0]))
    assert not context.permits(context.grants["run_command"])
