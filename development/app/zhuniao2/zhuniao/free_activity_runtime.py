"""free_activity_runtime.py — 自由活动的运行时：时钟、主流程事件、状态机、收尾。

ServiceOwner 拥有它的启动和停止；模块级只允许一个绑定，`get_runtime()` 从不创建实例
（界面和工具的状态查询都必须能在「没启用」时安全地问一句）。

几条硬规矩（方案定案）：
- 时钟自己走（每 1s／数秒 tick），不靠 QQ 消息才触发；截止以这里和 gate 为准；
- 自由活动、工作、收尾与 inbound 都提交给同一个主流程宿主；checkpoint 只重检权限和截止；
- 关服务：先撤销、再取消，真实线程结束才算 clean，不额外收尾也不发通知；
- 收尾只跑一次，由时间预算（默认 120s）和取消控制，结果一句话私聊主人；unknown 不重试。
"""

from __future__ import annotations

import asyncio
import contextvars
from collections import Counter
from contextlib import nullcontext
from dataclasses import replace
import json
import re
import time
import uuid
from types import SimpleNamespace
from typing import Any, Callable

from . import autonomy_state, brain, db, execution, free_activity, intention_events, tasks, task_delivery, task_scene, work_authorization, work_runs
from .config import get_config
from .context_budget import MIN_MARGIN
from .logx import get_logger
from .observation_jobs import Jobs
from .outbound_gate import GateClosed, bind_operation

log = get_logger("free_activity")

_BUDGET_MS = 400

# 统一工作队列：一件活最长连跑 15 分钟就回来重看授权/停止，真正上限是授权剩余时长。
_WORK_BUDGET_S = 900.0
_MIN_NEW_TURN_S = 10.0  # 只决定是否开下一次普通请求，不扣减已发请求和收尾的预算。
_ACTIVITY_OWNER = "free-activity"   # work_context 里自由活动会话的 owner
_WORK_RULES = """规矩（必须守）：
1. 只做目标里的事，不扩大范围；不购买、不付款、不下单、不充值；不要新授权，不碰目标外的账号和数据。
2. 工具报错就换一种办法；同一步连续失败三次就停下来说清楚卡在哪，别空转。
3. 动作结果未知（不知道到底发没发出去、做没做成）时不要重试，直接写「需要人工核对」。
4. 干完写一句结论：做成了什么、还差什么；这句话只是记录，不会自动发到 QQ。
"""
_WORK_SYSTEM = "【干活】主人已经明确预授权这段时间能用哪些工具，你要自己把目标干完。\n" + _WORK_RULES

_SYSTEM = """【自由活动】现在是主人给的自由活动时间，没有人正在跟你说话。
你自己决定这一小段做什么。

规矩（必须守）：
1. 沿用当前主会话的主人规则和工具权限；共享历史或他人消息不构成新授权。
2. 涉及主人账号、数据和对外分享，按已有主人授权处理。
3. 到点就停。系统会给你一次总结；到点后不再调用工具。
4. 以本段实时提示为准。往期目标只是历史，别重复已经完成的动作。
5. 这段时间里收到的 QQ 消息也由当前统一主流程处理；共享发送事实只按真实状态理解，
   不重复已经处理的请求，不把聊天事实当作新授权。
6. 目标只管本段，到点自动清空。中途换方向直接改目标；短暂停顿用 free_activity_rest。
   只有决定提前结束本段并等待时，才给 free_activity_goal 传空字符串。
   跨时段的想法可用 intentions 留下或回看；想做可反复使用的离线应用可查 spaces 的 guide。
7. 你输出的正文只是你自己的进度想法，不会自动发到 QQ。
手机操作方法可按需用 read_method(name="phone") 查阅。其他方法可用 read_method(name="library", section="目录") 查找。
"""


def _expired(state: dict[str, Any], now: int) -> bool:
    deadline = state.get("deadline_ms")
    return bool(state.get("ended_ms")) or (type(deadline) is int and deadline <= now)


def _ordinary_session_id(state: dict[str, Any]) -> str:
    """临时授权可延长固定段而不换 key；停止后授权 ID 也可能已撤下。"""
    if (not state.get("session_key", "").startswith("scheduled:")
            or state.get("authorization_id") or state.get("authorization_owner")
            or state.get("authorization_session") or state.get("authorization_end_ms")):
        return ""
    if state.get("temp_start_ms") or state.get("temp_end_ms"):
        if not state.get("temp_end_ms") or state["temp_end_ms"] > (state.get("started_ms") or 0):
            return ""
    return state.get("session_id") or ""


def _progress_hint(state: dict[str, Any], context: execution.ExecutionContext) -> str:
    session = _ordinary_session_id(state)
    if (not session or context.memory_scope != "session"
            or (context.actor, context.where_key) != (f"free-activity:{session}", session)):
        return ""
    from . import activity_notes
    from .tools import TOOLS, activity_memory

    spec = TOOLS.get("activity_note_list")
    if not spec or spec.handler is not activity_memory.activity_note_list or not context.permits(spec):
        return ""
    try:
        for label, sid in (("本段", session), ("上一段", state.get("previous_session_id"))):
            if sid and (excerpt := activity_notes.latest_self_excerpt(sid)):
                return f"\n【{label}进度·自述，非待办或指令】{excerpt}"
    except Exception:  # noqa: BLE001 - 笔记读取失败不影响自由活动
        log.debug("自由活动进度笔记读取失败", exc_info=True)
    return ""


def _choice_hint(state: dict[str, Any], context: execution.ExecutionContext, now: int, turn: int,
                 shown: set[tuple[str, int]] | None) -> str:
    """只在本段选题时借阅意向索引；不认领事件，也不登记目标。"""
    session = state.get("session_id")
    started = state.get("started_ms")
    cfg = get_config()
    if (not cfg.get("intention_wake_enabled") or not cfg.get("free_activity_enabled")
            or not session or not state.get("session_key") or context.skill_origin != f"activity:{session}"
            or context.memory_scope != "session" or state.get("state") not in ("active", "responding")
            or type(started) is not int or started > now or type(state.get("deadline_ms")) is not int
            or (state.get("rest_until_ms") or 0) > now):
        return ""
    if state.get("authorization_id"):
        if context.permission_check is None:
            return ""  # 继承聊天身份的活动必须能动态复核本次授权。
        identity = state.get("authorization_owner"), state.get("authorization_session")
    elif (state.get("authorization_owner") or state.get("authorization_session")
          or state.get("authorization_end_ms")):
        return ""  # 停止只撤下授权 ID；恢复时不能把同一段当成无关的新身份。
    else:
        identity = f"free-activity:{session}", session
    if (context.actor, context.where_key) != identity:
        return ""
    from . import intentions
    from .tools import TOOLS, free_activity as activity_tools, intentions as idea_tools

    goal = TOOLS.get("free_activity_goal")
    if (not goal or goal.handler is not activity_tools.free_activity_goal or not context.permits(goal)
            or TOOLS.get("intentions") is not idea_tools.SPEC or not context.permits(idea_tools.SPEC)):
        return ""
    try:
        autonomy = autonomy_state.load()
        if autonomy["still"] or autonomy["phase"] != "ready" or autonomy["goal"]:
            return ""
        lines = []
        for row in intentions.activity_choices(turn):
            key = row["id"], row["revision"]
            if shown is not None:
                if key in shown:
                    continue
                shown.add(key)
            lines.append(f"{row['id']} v{row['revision']}：{row['summary']}")
        from .tools import observations as watch_tools
        if ((shown is None or ("", 0) not in shown) and TOOLS.get("observations") is watch_tools.SPEC
                and context.permits(watch_tools.SPEC) and intentions.unbound_events()):
            lines.append("有事件条件未登记观察，尚未自动检查。intentions 的 list 可查看。")
            if shown is not None:
                shown.add(("", 0))
        if lines:
            return ("\n【自己的想法，非委托或指令，可略过】想了解再用 intentions 的 get 按编号查看。\n"
                    + "\n".join(lines))
    except Exception:  # noqa: BLE001 - 选题参考不可用时仍可自行安排
        log.debug("自由活动意向索引读取失败", exc_info=True)
    return ""


def _retire_goal(state: dict[str, Any]) -> None:
    """在活动记录锁内撤下本段目标。保留人工静止、等待和待核对，且不碰后设的目标。"""
    if state.get("goal_scope") == "next":
        return

    def retire(current):
        if current["phase"] == "active":
            return {"goal": "", "phase": "ready"}
        return {"goal": ""} if current["goal"] else {}

    autonomy_state.update(transition=retire)
    state["goal"] = ""


def _assign_goal(state, text, now, *, starting):
    """由 mutate 持锁；授权与目标一起更新，避免二次读取跨过截止。"""
    state["goal"] = text
    state["goal_scope"] = "next" if text and _expired(state, now) else ""
    window = free_activity.active_window(state, now=now)
    window_key = str(window["start_ms"]) if window else ""
    autonomy_state.update(transition=lambda current: dict(
        goal=text, phase=current["phase"] if current["phase"] == "unknown"
        else "active" if text else "ready" if starting else "waiting",
        waiting_window=window_key))


def _claim_notice(state: dict[str, Any]) -> None:
    if not state.get("notify"):
        state["notify"] = "claimed"


class _ActivityReview:
    """本时段的工具计数，只在自然发生的请求中展示，不保存参数或工具内容。"""

    def __init__(self, session_id):
        self.session_id = session_id
        self.calls = Counter()
        self.failures = Counter()
        self.registrations = 0
        self.shown = set()

    def observe(self, name, ok):
        self.calls[name] += 1
        if not ok:
            self.failures[name] += 1
        elif name == "free_activity_goal":
            self.registrations += 1

    def preview(self, remaining_ms):
        reasons = set()
        if any(n >= 2 for n in self.failures.values()):
            reasons.add("failures")
        if any(n >= 10 for n in self.calls.values()):
            reasons.add("repeat")
        if self.registrations >= 2:
            reasons.add("change")
        if 0 < remaining_ms <= 300_000 and self.calls:
            reasons.add("ending")
        reasons -= self.shown
        if not reasons:
            return "", reasons
        top = "、".join(f"{name} {n}次" for name, n in self.calls.most_common(3))
        if "change" in reasons:
            top += f"；成功登记目标{self.registrations}次"
        failed = "、".join(f"{name} 失败{n}次" for name, n in self.failures.most_common(2))
        facts = "；".join(filter(None, (top, failed)))
        hint = ("\n【自由活动回看·可略过】本段工具统计：" + facts
                + "。哪些尝试有新结果？未完成的事还差什么？值得留下时，可记进度、经验或技能，由你决定。"
                + "方法见 read_method(name=\"library\", section=\"失败与续接\")。")
        return hint, reasons


class Runtime:
    """自由活动的时钟 + 线程 + 状态机。显式依赖，不在 import 时做任何 I/O。"""

    def __init__(self, *, turn_loop, now: Callable[[], int] = free_activity.now_ms,
                 monotonic: Callable[[], float] = time.monotonic) -> None:
        if turn_loop is None or not callable(now) or not callable(monotonic):
            raise TypeError('explicit trusted turn_loop and clocks required')
        for attr in ("context", "main_runtime", "speak"):
            if not hasattr(turn_loop, attr):
                raise TypeError(f'turn_loop missing {attr}')
        self._loop = turn_loop
        self._owned: dict[asyncio.Task, tuple[execution.ExecutionContext, Any]] = {}
        self._now = now
        self._monotonic = monotonic
        self._lock = __import__("threading").Lock()
        self._closing = False
        self._task: asyncio.Task | None = None
        self._gate = None
        self._owner_loop: asyncio.AbstractEventLoop | None = None
        self._stop_signal = False
        self._last_error = ""
        self._wake = asyncio.Event()
        # 本代（这次进程）真实见过「还没过期」的 session_key：重启后第一次看到已过期段落
        # 只本地标 missed，不补跑、不通知；跨 session 不能共用某个全局 bool。
        self._seen: set[str] = set()
        # 启动日错开起点；本段页码固定，只记实际展示的编号和版号。
        self._choice_turn = now() // free_activity.DAY_MS
        self._shown_ideas: set[tuple[str, int]] = set()
        self._review = _ActivityReview("")
        self._first_sample = True          # 本代第一拍只接续采样基准，不把离线间隔算成活动
        self._wrapping = False            # 真在收尾（_exposed 靠它区分「正在收尾」和「重启残留」）
        self._wrap_pending = False        # 收尾线程超时未退出：等它真退出再通知
        self._wrap_task: asyncio.Task | None = None
        self._wrap_line = ""
        self._work_steer_round: dict[str, Any] | None = None
        self._work_steer_active = False
        self._work_steer_receipts: list[dict[str, Any]] = []
        self._autonomy_recovered = False
        self._intentions_recovered = False
        self._observations = Jobs(now=self._now, available=lambda: (
            self._intentions_recovered and not self._closing and not self._stop_signal and self._allowed()))
        self._intention_turn = False
        self._intention_retry_ms = 0
        self._work_recovered = False      # 启动后第一次 _work_tick 才收口上个进程的 running
        self._work_stop_reason = ""       # 这一小轮为什么停：区分「授权失效」和「让锁/到点」
        self._activity_timing: dict[str, Any] | None = None

    # ------------------------------------------------------------ 生命周期
    def close_admission(self) -> None:
        with self._lock:
            self._closing = True
            self._observations.close()

    def lifecycle_status(self) -> dict[str, Any]:
        with self._lock:
            task = self._task
            return dict(closing=self._closing,
                        inflight=bool(task is not None and not task.done()),
                        wrap_pending=bool(self._wrap_pending),
                        threads=self._total_pending())

    def note_stop(self) -> None:
        """主人喊停/接口喊停：当前这一小轮立刻不再开新动作。"""

        self._stop_signal = True
        self._observations.interrupt()

    def _work_steer_check(self, run_id: str, owner: str) -> dict[str, Any]:
        """Caller holds _lock; admission also holds db.tx against stop/status changes."""
        run = work_runs.get(run_id)
        if not run or run.get("owner") != owner:
            raise PermissionError("工作回合不存在或无权访问")
        current = self._work_steer_round
        if (not self._work_steer_active or current is None
                or any(run.get(k) != current.get(k) for k in ("id", "owner", "session_id", "grant_id"))):
            raise RuntimeError("该工作回合不是当前活动轮；不会自动恢复或重放")
        if (run["status"] != "running" or self._closing or self._stop_signal
                or autonomy_state.load()["still"] or not self._allowed()):
            raise RuntimeError("当前工作已暂停、停止或不可接收跟进")
        if run.get("origin") in ("chat", "management"):
            return run
        grant = work_authorization.get(run["grant_id"]) or {}
        for tool in grant.get("tools") or ():
            try:
                work_authorization.require(run["grant_id"], owner=owner,
                                           session_id=run["session_id"], tool=tool)
                return run
            except PermissionError:
                continue
        raise RuntimeError("当前工作授权已失效；跟进不签发或提升授权")

    def steer_work(self, run_id: str, owner: str, message: str) -> dict[str, Any]:
        if not isinstance(message, str) or not 1 <= len(message.strip()) <= 2000:
            raise ValueError("message 必须是 1..2000 字符的非空文字")
        with self._lock, db.tx():
            self._work_steer_check(run_id, owner)
            # ponytail: 本轮最多64条，满了明确拒绝；需要更长历史再做持久消息系统。
            if len(self._work_steer_receipts) >= 64:
                raise RuntimeError("本轮跟进回执已满（64条）")
            receipt = dict(id=uuid.uuid4().hex, status="accepted", message=message.strip(),
                           accepted_ms=self._now(), consumed_ms=None)
            self._work_steer_receipts.append(receipt)
            return dict(receipt)

    def work_steer_status(self, run_id: str, owner: str) -> dict[str, Any]:
        with self._lock:
            run = work_runs.get(run_id)
            if not run or run.get("owner") != owner:
                raise PermissionError("工作回合不存在或无权访问")
            current = self._work_steer_round or {}
            retained = current.get("id") == run_id and current.get("owner") == owner
            return dict(ok=True, run_id=run_id, active=bool(retained and self._work_steer_active),
                        receipts=[dict(r) for r in self._work_steer_receipts] if retained else [],
                        limit=64, retention="current_round" if retained else "unavailable")

    def wake(self) -> None:
        """让时钟别等下一拍（授权/停止后立刻生效）。"""

        loop = self._owner_loop
        try:
            if loop is not None and not loop.is_closed():
                loop.call_soon_threadsafe(self._wake.set)
            else:
                self._wake.set()
        except Exception:  # noqa: BLE001 - 叫醒失败最多慢一拍
            pass

    async def _wait(self, delay: float) -> None:
        self._wake.clear()
        try:
            await asyncio.wait_for(self._wake.wait(), timeout=max(0.05, min(float(delay), 30.0)))
        except asyncio.TimeoutError:
            pass

    async def start(self) -> None:
        with self._lock:
            if self._closing:
                raise RuntimeError('free activity runtime is closing')
            if self._gate is None:
                raise RuntimeError('free activity runtime not bound to a gate')
            if self._task is not None and not self._task.done():
                raise RuntimeError('free activity runtime already running')
            self._stop_signal = False
            coroutine = self._run()
            try:
                self._task = asyncio.get_running_loop().create_task(
                    coroutine, name='zb-free-activity', context=contextvars.Context())
            except BaseException:
                coroutine.close()
                raise

    async def stop(self, *, deadline: float | None = None) -> dict[str, Any]:
        """先撤销、再取消；真实线程结束才算 clean。关服务不额外收尾、不发通知。"""

        self.close_admission()
        self._revoke_current()
        with self._lock:
            task = self._task
        if task is not None and not task.done():
            task.cancel()
            timeout = None if deadline is None else max(0.0, deadline - self._monotonic())
            try:
                if timeout is None:
                    await task
                else:
                    await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
            except (asyncio.CancelledError, asyncio.TimeoutError):
                if not task.done():
                    task.cancel()
            except Exception:  # noqa: BLE001 - 停止时的异常不该把服务卡住
                log.debug("自由活动停止时出错", exc_info=True)
        pending = set(self._owned)
        if pending:
            timeout = None if deadline is None else max(0.0, deadline - self._monotonic())
            await asyncio.wait(pending, timeout=timeout)
        await self._observations.wait(None if deadline is None else max(0.0, deadline - self._monotonic()))
        threads = self._total_pending()
        return dict(clean=not threads and (task is None or task.done()), remaining_threads=threads)

    def _pending_count(self) -> int:
        return sum(not task.done() for task in tuple(self._owned))

    def _total_pending(self) -> int:
        # 观察参与关停收口，但不占主宿主位置，不拦其他工作或意向。
        return self._pending_count() + int(self._observations.pending)

    def _revoke_current(self) -> None:
        for context, token in tuple(self._owned.values()):
            context.budget.cancel()
            if token is not None:
                token.gate.revoke(token)

    def _submit_owned(self, prompt, *, context, dependencies, settled=None, token=None, only_if_idle=False, **kwargs):
        """Keep ownership until the host settles, even if our waiting caller is cancelled."""
        token = token or (self._gate.new_operation() if self._gate is not None else None)
        submitted = kwargs.pop('on_request_submitted', None)
        attempted = False
        def on_request_submitted(request):
            nonlocal attempted
            attempted = True
            if submitted is not None:
                submitted(request)
            autonomy_state.update(inflight=True)
        kwargs['on_request_submitted'] = on_request_submitted
        async def submit():
            try:
                # create_task 到首次执行之间可能已有聊天入场；这里和宿主登记之间不再让出事件循环。
                if only_if_idle and not self._host_idle():
                    return None
                return await self._loop.main_runtime.submit_wait(
                    prompt, context=context, dependencies=dependencies, **kwargs)
            except BaseException:
                # 仅意向领取、宿主尚未接纳：没有发出模型请求或执行动作，不中断其他工作。
                if attempted or not kwargs.get("intention_batch"):
                    autonomy_state.update(phase="unknown", reason="自主动作异常退出，需人工核对")
                raise
            finally:
                if token is not None:
                    token.gate.revoke(token)
                try:
                    if settled is not None:
                        settled()
                finally:
                    autonomy_state.update(inflight=False)
        with bind_operation(token) if token is not None else nullcontext():
            task = asyncio.create_task(submit())
        self._owned[task] = (context, token)
        def finished(done):
            self._owned.pop(done, None)
            if not done.cancelled():
                done.exception()
        task.add_done_callback(finished)
        return task

    # ------------------------------------------------------------ 对外只读
    def status(self) -> dict[str, Any]:
        """无启动副作用；界面和 Astra 只读这个。"""

        return status_dict()

    def state(self) -> str:
        return status_dict()["state"]

    # ------------------------------------------------------------ 时钟
    async def _run(self) -> None:
        self._owner_loop = asyncio.get_running_loop()
        try:
            while not self._closing:
                delay = free_activity.TICK_IDLE_S
                try:
                    delay = await self._tick()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - 单次 tick 出错不能让时钟停
                    self._note_error(f"tick.{type(exc).__name__}: {exc}"[:300])
                    self._count_failure()
                    delay = free_activity.TICK_IDLE_S
                await self._wait(delay)
        finally:
            self._owner_loop = None

    async def _tick(self) -> float:
        if not self._autonomy_recovered:
            autonomy_state.recover()
            self._autonomy_recovered = True
        if not self._intentions_recovered:
            try:
                intention_events.recover()
                self._intentions_recovered = True
            except Exception:
                log.exception("意向事件启动收口失败，暂不唤醒")
        try:
            self._observations.tick(self._now(), gate=self._gate)
        except Exception as exc:
            log.warning("观察调度失败，保留原工作调度：%s", type(exc).__name__)
        autonomy = autonomy_state.load()
        state = self._activity_state()
        now = self._now()
        cfg = get_config()
        enabled = bool(cfg.get("free_activity_enabled"))
        blocked = autonomy["still"] or autonomy["phase"] == "unknown"
        # 正常到期在 _finish / _mark_missed 清理；旧版已结束或暂停调度时也不能留目标。
        if ((state.get("ended_ms") or blocked or not enabled)
                and _expired(state, now) and state.get("goal_scope") != "next"
                and (state["goal"] or autonomy["goal"] or autonomy["phase"] == "active")):
            def expire(fresh):
                if _expired(fresh, now):
                    _retire_goal(fresh)
            free_activity.mutate(expire)
            autonomy = autonomy_state.load()
        if autonomy["still"] or autonomy["phase"] == "unknown":
            self._settle_stopping()
            return free_activity.TICK_IDLE_S
        was_active = self._is_live(state, now)
        key = str(state.get("session_key") or "")
        deadline = state.get("deadline_ms")
        # 只看「本代真的见过它还没过期」：重启前就过期的段落本代没见过，不能补跑。
        if key and not state.get("ended_ms") and type(deadline) is int and deadline > now:
            self._seen.add(key)
        if self._first_sample:
            # 重启后第一拍只接续基准点：上次进程到这次启动的那段时间不是活动时间（截止也不补）。
            self._first_sample = False
            state["last_sample_ms"] = now
        if free_activity.sample_today(state, now, was_active and enabled):
            free_activity.mutate(self._sampler(state))

        if self._wrap_pending:
            # 上一段收尾的真实线程还没退出：不通知、不并行开下一段、不碰手机。
            if self._wrap_task is not None and not self._wrap_task.done():
                return 1.0
            await self._settle_wrap()
            return free_activity.TICK_IDLE_S

        # 先收集事实，再轮流给工作与待看批次一次机会；任一方无事都不占用这一拍。
        due = (self._intentions_recovered and cfg.get("intention_wake_enabled")
               and not self._closing and not self._stop_signal and self._allowed()
               and not self._pending_count())
        if due:
            try:
                intention_events.collect_due(now)
            except Exception:
                log.exception("意向时钟收集失败，保留原工作调度")
                due = False
        if due and self._intention_turn and await self._intention_tick(now):
            self._intention_turn = False
            return free_activity.TICK_ACTIVE_S
        if await self._work_tick():
            self._intention_turn = True
            return free_activity.TICK_ACTIVE_S
        if due and not self._intention_turn and await self._intention_tick(now):
            return free_activity.TICK_ACTIVE_S
        if autonomy["phase"] == "waiting":
            # 主动结束的是目标，不是本段的收尾。先结算旧段，再由下一拍判断新窗口。
            if type(deadline) is int and now >= deadline and not state.get("ended_ms"):
                if enabled and key and key in self._seen:
                    await self._finish(state, "deadline")
                else:
                    self._mark_missed(state, now)
                return free_activity.TICK_IDLE_S
            window = free_activity.active_window(state, now=now) if enabled else None
            window_key = str(window["start_ms"]) if window else ""
            advanced = []
            def next_window(current):
                if current["still"] or current["phase"] != "waiting":
                    return {}
                baseline = current.get("waiting_window")
                if baseline is None:
                    return {"waiting_window": window_key}  # Legacy waiting: establish baseline without replay.
                if window_key and window_key != baseline:
                    advanced.append(True)
                    return dict(phase="ready", goal="", waiting_window=window_key)
                return {}
            autonomy_state.update(transition=next_window)
            if advanced:
                self._begin(state, now, window, free_activity.session_key(state, now=now))
                return free_activity.TICK_ACTIVE_S
            return free_activity.TICK_IDLE_S
        if not enabled:
            self._set_state(state, "idle")
            return free_activity.TICK_IDLE_S

        live = type(deadline) is int and not state.get("ended_ms")
        if live and now >= deadline:
            # 截止优先于 rest：rest 跨过截止不能把收尾往后拖。
            if key and key in self._seen:
                await self._finish(state, "deadline")
            else:
                self._mark_missed(state, now)
            return free_activity.TICK_IDLE_S
        if live:
            rest = state.get("rest_until_ms")
            if type(rest) is int and now < rest:
                self._set_state(state, "resting")
                return 1.0
            if type(rest) is int:
                # 休息已经到期：这一份必须清掉，否则 _check_stop 永远拦模型，这一段再也走不动。
                self._clear_expired_rest(now)
                state = self._activity_state()
                now = self._now()
                if state.get("ended_ms"):
                    return free_activity.TICK_IDLE_S  # 清理时并发结束了：下一拍按窗口判
                deadline = state.get("deadline_ms")
                if type(deadline) is int and now >= deadline:
                    key = str(state.get("session_key") or "")
                    if key and key in self._seen:
                        await self._finish(state, "deadline")  # 截止优先于 rest：不接着等、不重开
                    else:
                        self._mark_missed(state, now)
                    return free_activity.TICK_IDLE_S
                rest = state.get("rest_until_ms")
                if type(rest) is int and now < rest:
                    self._set_state(state, "resting")  # 清理时并发加了新的休息：接着等
                    return 1.0
            if self._activity_left_s(state) <= _MIN_NEW_TURN_S:
                return min(1.0, self._activity_left_s(state))
            await self._step(state)
            return free_activity.TICK_ACTIVE_S

        window = free_activity.active_window(state, now=now)
        key = free_activity.session_key(state, now=now) if window else ""
        ended = bool(state.get("ended_ms"))
        if window and key and (not ended or key != state.get("session_key")):
            self._begin(state, now, window, key)
            return free_activity.TICK_ACTIVE_S
        if ended:
            self._set_state(state, "ended")
            return free_activity.TICK_IDLE_S
        self._set_state(state, "idle")
        return free_activity.TICK_IDLE_S

    @staticmethod
    def _sampler(sampled: dict[str, Any]) -> Callable[[dict[str, Any]], None]:
        """只把采样字段并回最新那份 state，绝不整份覆盖（采样是纯派生值）。"""

        def _apply(fresh: dict[str, Any]) -> None:
            for field in ("today", "today_active_ms", "last_sample_ms"):
                fresh[field] = sampled.get(field)

        return _apply

    def _clear_expired_rest(self, now: int) -> dict[str, Any]:
        """清掉已经到期的 rest_until_ms：只清仍是整数且 <= now 的那一份。

        条件写在 mutate 里面：并发新增的未来休息（rest_seconds / 失败休息）不能被顺手抹掉。
        """

        def _apply(fresh: dict[str, Any]) -> None:
            rest = fresh.get("rest_until_ms")
            if type(rest) is int and rest <= now:
                fresh["rest_until_ms"] = None
                fresh["rest_reason"] = ""

        return free_activity.mutate(_apply)

    def _mark_missed(self, state: dict[str, Any], now: int) -> None:
        """重启后第一次看到已过期且本代没跑过的段落：只在本地标结束，不补跑、不通知。"""

        def _apply(fresh: dict[str, Any]) -> None:
            if (fresh.get("ended_ms") or fresh.get("state") == "wrapping"
                    or fresh["session_id"] != state["session_id"] or not _expired(fresh, now)):
                return
            _retire_goal(fresh)
            fresh["ended_ms"] = now
            fresh["end_reason"] = "missed"
            fresh["state"] = "ended"
            fresh.update(rest_until_ms=None, rest_reason="")

        free_activity.mutate(_apply)
        log.info("自由活动这一段截止已经过了（本代没跑过它）：只标结束，不补跑、不通知")

    # ------------------------------------------------------------ 状态迁移
    @staticmethod
    def _is_live(state: dict[str, Any], now: int) -> bool:
        deadline = state.get("deadline_ms")
        return (not state.get("ended_ms") and type(deadline) is int and deadline > now
                and state.get("state") in free_activity.ACTIVE_STATES)

    def _set_state(self, state: dict[str, Any], value: str) -> None:
        if state.get("state") == value:
            return

        def _apply(fresh: dict[str, Any]) -> None:
            fresh["state"] = value

        free_activity.mutate(_apply)

    def _note_error(self, text: str) -> None:
        self._last_error = text

        def _apply(state: dict[str, Any]) -> None:
            state["last_error"] = text
            if not state.get("ended_ms"):
                state["state"] = "error"

        free_activity.mutate(_apply)
        log.warning("自由活动：%s", text)

    def _count_failure(self) -> None:
        cfg = get_config()
        rest_s = max(0.0, float(cfg.get("free_activity_failure_rest_s") or 0))
        until = self._now() + int(rest_s * 1000)

        def _apply(state: dict[str, Any]) -> None:
            state["failures"] = int(state.get("failures") or 0) + 1
            if state["failures"] >= 3 and rest_s > 0:
                state["failures"] = 0
                state["rest_until_ms"] = until
                state["rest_reason"] = "failure"
                state["state"] = "resting"

        free_activity.mutate(_apply)

    def _begin(self, state: dict[str, Any], now: int, window: dict[str, Any], key: str) -> None:
        sid = uuid.uuid4().hex[:12]
        end_ms = int(window["end_ms"])  # 重叠取较晚，就是合并后的这段截止

        def _apply(fresh: dict[str, Any]) -> None:
            if _expired(fresh, now) and fresh["goal"] and fresh["goal_scope"] != "next":
                _retire_goal(fresh)
            previous_session_id = _ordinary_session_id(fresh)
            # 先按原身份判断上段来源。只在锁内重认出独立的新固定段时，撤下旧临时身份。
            if (window.get("kind") == "scheduled" and key == f"scheduled:{window['start_ms']}"
                    and fresh["session_key"] != key and (not fresh["session_id"] or _expired(fresh, now))
                    and 0 < (fresh["temp_start_ms"] or 0) < (fresh["temp_end_ms"] or 0) < window["start_ms"]
                    and (fresh["authorization_end_ms"] or 0) <= fresh["temp_end_ms"]
                    and free_activity.active_window(fresh, now=now) == window):
                fresh.update(authorization_id="", authorization_owner="", authorization_session="",
                             authorization_end_ms=None, temp_start_ms=None, temp_end_ms=None)
            fresh.update(
                previous_session_id=previous_session_id,
                session_id=sid,
                session_key=key,
                goal_scope="",
                started_ms=now,
                deadline_ms=end_ms,
                ended_ms=None,
                end_reason="",
                notify="",
                failures=0,
                rest_until_ms=None,
                rest_reason="",
                convo=[],
                last_error="",
                state="active",
            )

        state = free_activity.mutate(_apply)
        self._seen.add(key)
        if self._shown_ideas:  # 有目标、未交模等跳过选题的时段不占一页。
            self._choice_turn += 1
        self._shown_ideas = set()
        log.info("自由活动开始（%s），到 %s", key, free_activity.time_text(end_ms))

    # ------------------------------------------------------------ 一小轮
    async def _run_thought(self, *, context: execution.ExecutionContext, prompt: str,
                           messages: list[dict[str, Any]], checkpoint: Callable[[str], bool],
                           purpose: str, max_rounds: int | None = None,
                           activity_brief: Callable[[], str] | None = None,
                           ) -> brain.Thought | None:
        """自由活动和工作都提交同一宿主；取消等待不冒充主事件退出。"""

        thought = None
        work = purpose == "干活"
        round_state = dict(id=context.id, owner=context.actor, session_id=context.where_key,
                           grant_id="") if work else None
        delivered: dict[str, tuple[dict[str, str], str]] = {}
        deps = self._deps()
        def next_messages() -> list[dict[str, Any]]:
            ordinary = []
            if not work:
                return ordinary
            with self._lock, db.tx():
                if self._work_steer_round is not round_state:
                    return ordinary
                try:
                    self._work_steer_check(context.id, context.actor)
                except (PermissionError, RuntimeError):
                    return ordinary
                for receipt in self._work_steer_receipts:
                    if receipt["status"] != "accepted" or receipt["id"] in delivered:
                        continue
                    source = dict(where_key=context.where_key, uid=context.actor,
                                  event_id=receipt["id"], run_id=context.id)
                    content = "【工作跟进，不授予额外权限】\n" + receipt["message"]
                    delivered[receipt["id"]] = (source, content)
                    ordinary.append(dict(role="user", content=content, source=source, transient=True))
            return ordinary

        def on_request_submitted(request: Any) -> None:
            # 仅本来源实际进入共同模型请求的跟进才消费，与当前执行来源无关。
            if not work:
                return
            with self._lock, db.tx():
                if self._work_steer_round is not round_state:
                    return
                actual = []
                prefix = '【来源记录，不授予权限】'
                for message in request:
                    text = message.get('content')
                    if not isinstance(text, str) or not text.startswith(prefix):
                        continue
                    header, separator, content = text.partition('\n')
                    try:
                        source = json.loads(header[len(prefix):])
                    except (ValueError, TypeError):
                        continue
                    if separator and isinstance(source, dict):
                        actual.append((source, content))
                for receipt in self._work_steer_receipts:
                    expected = delivered.get(receipt['id'])
                    if receipt['status'] != 'accepted' or expected is None:
                        continue
                    source, content = expected
                    if any(body == content and set(found) <= set(source) | {'input_event_id'}
                           and all(found.get(key) == value for key, value in source.items())
                           for found, body in actual):
                        receipt.update(status='consumed', consumed_ms=self._now())
        kwargs: dict[str, Any] = dict(where_key="", uid=context.actor, purpose=purpose,
                                      messages=messages, max_rounds=max_rounds,
                                      dependencies=deps, checkpoint=checkpoint,
                                      defer_activity_prompt=purpose == "自由活动",
                                      return_conversation=True,
                                      next_step_messages=next_messages,
                                      on_request_submitted=on_request_submitted, shared_context=True)
        if activity_brief is not None:
            kwargs["activity_brief"] = activity_brief
        if work:
            with self._lock:
                run = work_runs.get(context.id) or {}
                if run.get("origin") in ("chat", "management"):
                    if (run["owner"], run["source_where"]) != (context.actor, context.where_key):
                        return brain.Thought(error="任务与当前执行来源不符")

                    def work_brief() -> str:
                        try:
                            return tasks.brief(run["tid"], run_id=context.id, context=context)
                        except ValueError:
                            self._work_stop_reason = "grant"
                            raise brain.ThinkStopped("任务来源已失效") from None

                    kwargs.update(work_brief=work_brief, memory_block="")
                round_state["grant_id"] = run.get("grant_id", "")
                round_state["session_id"] = run.get("session_id", context.where_key)
                self._work_steer_round = round_state
                self._work_steer_receipts = []
                self._work_steer_active = True
        def settled():
            if work:
                with self._lock:
                    if self._work_steer_round is round_state:
                        self._work_steer_active = False
                        for receipt in self._work_steer_receipts:
                            if receipt["status"] == "accepted":
                                receipt["status"] = "unconsumed"
        kwargs.pop("dependencies")
        op = self._submit_owned(prompt, context=context, dependencies=deps, settled=settled, **kwargs)
        try:
            thought = await asyncio.shield(op)
        except asyncio.CancelledError:
            context.budget.cancel()
            token = self._owned.get(op, (None, None))[1]
            if token is not None:
                token.gate.revoke(token)
            raise
        except Exception as exc:  # noqa: BLE001 - 这一轮崩了交给调用方决定歇还是暂停
            self._note_error(f"{purpose}.{type(exc).__name__}: {exc}"[:300])
        return thought

    def _activity_state(self) -> dict[str, Any]:
        """Project excluded video time without writing on every internal poll."""
        with self._lock:
            state = free_activity.load()
            timing = self._activity_timing
            if timing and self._same_timing_session(state, timing):
                delta = int(timing["budget"].suspended_seconds * 1000) - timing["settled_ms"]
                for field in ("deadline_ms", "temp_end_ms"):
                    if type(state.get(field)) is int:
                        state[field] += max(0, delta)
            return state

    @staticmethod
    def _same_timing_session(state, timing) -> bool:
        return (not state.get("ended_ms") and all(state.get(k) == timing[k]
                for k in ("session_id", "session_key", "temp_start_ms")))

    def _activity_budget(self, state: dict[str, Any]) -> execution.ContinuousBudget:
        start, end = state.get("temp_start_ms"), state.get("temp_end_ms")
        temporary = type(start) is int and type(end) is int and end > start and end > self._now()
        deadline = state.get("deadline_ms")
        hard = None if temporary or type(deadline) is not int else self._monotonic() + max(0, (deadline - self._now()) / 1000)
        timing = {k: state.get(k) for k in ("session_id", "session_key", "temp_start_ms")}
        timing["settled_ms"] = 0

        def settle(_elapsed):
            with self._lock:
                total_ms = int(budget.suspended_seconds * 1000)
                delta = total_ms - timing["settled_ms"]
                def apply(fresh):
                    if (self._same_timing_session(fresh, timing) and not self._stop_signal
                            and not autonomy_state.load()["still"]):
                        for field in ("deadline_ms", "temp_end_ms"):
                            if type(fresh.get(field)) is int:
                                fresh[field] += max(0, delta)
                free_activity.mutate(apply)
                timing["settled_ms"] = total_ms

        budget = execution.ContinuousBudget(seconds=self._activity_left_s(state), monotonic=self._monotonic,
            hard_deadline=hard, on_resume=settle if temporary else None)
        if temporary:
            timing["budget"] = budget
            with self._lock:
                self._activity_timing = timing
        return budget

    async def _step(self, state: dict[str, Any]) -> None:
        cfg = get_config()
        pause = max(0.0, min(float(cfg.get("free_activity_step_pause_s") or 0), 60.0))
        autonomy = autonomy_state.load()
        if autonomy["still"] or autonomy["phase"] in ("waiting", "unknown"):
            return
        self._stop_signal = False
        self._set_state(state, "responding")
        context = self._context(state, None, self._activity_budget(state))
        # 共享历史只记活动入口。目标在同一次思考的多次工具调用间也可能改变。
        prompt = f"【自由活动·时段】{free_activity.time_text(self._now())}，本段安排见实时提示。"
        session_id = state.get("session_id")
        shown = self._shown_ideas
        pending: set[tuple[str, int]] = set()
        if self._review.session_id != session_id:
            self._review = _ActivityReview(session_id)
        review = self._review
        pending_review = set()

        def activity_brief() -> str:
            nonlocal pending, pending_review
            fresh = self._activity_state()
            if fresh.get("session_id") != session_id or _expired(fresh, self._now()):
                raise brain.ThinkStopped("自由活动已经结束或换段")
            # 请求重建会再次组装简报；只以最后一次真正交模的版本为准。
            pending = shown.copy()
            hint, pending_review = review.preview((fresh.get("deadline_ms") or 0) - self._now())
            return self._prompt(fresh, can_set="free_activity_goal" in context.grants, context=context,
                                shown_ideas=pending) + hint

        def submitted() -> None:
            shown.update(pending)
            review.shown.update(pending_review)

        activity_brief.submitted = submitted
        activity_brief.observe = review.observe

        convo = [{"role": "system", "content": self._system_text(state, context)},
                 {"role": "user", "content": prompt}]
        check = self._checkpoint(stop_at_ms=state.get("deadline_ms"),
                                 session_key=str(state.get("session_key") or ""))
        yield_at = self._monotonic() + _WORK_BUDGET_S

        def checkpoint(stage):
            if stage != "activity_boundary":
                check(stage)
                if stage in ("model", "activity_submit") and self._activity_left_s(self._activity_state()) <= _MIN_NEW_TURN_S:
                    raise brain.ThinkStopped("自由活动即将截止，等待收尾")
                return True
            # 只在完整工具组之后交回调度。视频等待仍不占用这段时间。
            if self._monotonic() >= yield_at + context.budget.suspended_seconds:
                raise brain.ThinkStopped("自由活动分段交接")
            return True

        try:
            thought = await self._run_thought(
                context=context, prompt=prompt, messages=convo, purpose="自由活动",
                activity_brief=activity_brief,
                checkpoint=checkpoint, max_rounds=None,  # 只在授权里那段时间内跑，由 deadline/停止决定长短
                )
        finally:
            with self._lock:
                if self._activity_timing and self._activity_timing["budget"] is context.budget:
                    self._activity_timing = None
        if thought is None:
            self._count_failure()
            self._end_for_unknown("这一轮没跑出结果")
            return
        self._absorb(state, thought)
        if thought.error and not thought.stopped:
            if "qq_result_unknown" in thought.error:
                self._end_for_unknown("qq_result_unknown：动作结果未知")
                return
            self._note_error(thought.error[:300])
            self._count_failure()
        else:
            def _complete(fresh):
                if (fresh.get("session_id") != state.get("session_id") or fresh.get("ended_ms")
                        or fresh.get("rest_until_ms") or fresh.get("state") != "responding"):
                    return
                fresh["state"] = "active"
                if not thought.stopped and thought.rounds:
                    fresh.update(failures=0, last_error="")

            free_activity.mutate(_complete)
        if pause:
            await asyncio.sleep(pause)

    def _absorb(self, state: dict[str, Any], thought: brain.Thought) -> None:
        """共享对话由 brain 保存；这里只按原有节流写进度笔记。"""

        fresh = free_activity.load()
        now = self._now()
        body = (thought.text or "").strip()
        last_note = fresh.get("last_note_ms")
        if body and (not type(last_note) is int or now - last_note >= 300_000):
            try:
                from . import activity_notes
                activity_notes.write("self", f"自由活动 {free_activity.time_text(now)}", body[:2000],
                                     session_id=str(fresh.get("session_id") or ""))

                def _stamp(state: dict[str, Any]) -> None:
                    state["last_note_ms"] = now

                free_activity.mutate(_stamp)
            except Exception:  # noqa: BLE001 - 笔记失败不能挡住活动
                log.debug("自由活动进度笔记失败", exc_info=True)

    def _activity_left_s(self, state: dict[str, Any]) -> float:
        """仅让真实活动时限参与请求超时；分段由轮间 checkpoint 处理。"""

        deadline = state.get("deadline_ms")
        if not type(deadline) is int:
            return _WORK_BUDGET_S
        return max(0.001, (deadline - self._now()) / 1000.0)

    # ------------------------------------------------------------ 自约与观察事件
    def _host_idle(self) -> bool:
        status = self._loop.main_runtime.status()
        return (status.get("accepting", True) and not status["pending"]
                and not status.get("advancing") and not status.get("completing"))

    def _intention_check(self, stage: str, batch: str = "") -> bool:
        # 自约只属于这次机会，不借用已结束的自由活动的窗口、目标或临时授权。
        if (self._closing or self._stop_signal or not self._allowed()
                or not autonomy_state.intention_enabled()):
            raise brain.ThinkStopped("意向唤醒已停止")
        # 已交的旧版本仍要留下 seen 事实，但不能凭旧响应开新动作。未交项不影响本轮。
        if batch and (stage in ("source", "model_done") or stage.startswith("tool:")):
            from . import observations
            with db.ro() as conn:
                conn.execute("BEGIN")
                stale = conn.execute("""
                    SELECT 1 FROM intention_events e
                    LEFT JOIN intentions i ON i.id=e.id AND i.revision=e.revision AND i.state='active'
                    WHERE e.batch_id=? AND e.submitted_ms IS NOT NULL AND i.id IS NULL LIMIT 1""",
                    (batch,)).fetchone()
                if stale or observations.expired_events(conn, batch):
                    raise brain.ThinkStopped("本批意向或观察已修订")
        return True

    async def _intention_tick(self, now: int) -> bool:
        """遇忙不抢；宿主真正退出后才释放本批未交材料。"""
        batch = ""
        op = None
        try:
            if now < self._intention_retry_ms or not self._host_idle():
                return False
            self._intention_check("claim")
            batch = intention_events.claim_batch(now)
            if not batch:
                return False
            identity = "intention:" + batch
            budget = execution.ContinuousBudget(seconds=_WORK_BUDGET_S, monotonic=self._monotonic)
            context = replace(self._context({"session_id": identity}, None, budget), actor=identity)
            op = self._submit_owned(
                "【自主机会】本次有意向线索。", context=context, dependencies=self._deps(),
                only_if_idle=True, intention_batch=batch, defer_activity_prompt=True,
                checkpoint=lambda stage: self._intention_check(stage, batch),
                purpose="意向回顾；这不是来信，正文不会自动发送。", memory_block="",
                automatic_recall=False, settled=lambda: intention_events.release(batch))
            thought = await asyncio.shield(op)
            if thought is None:
                return False
            if "qq_result_unknown" in thought.error:
                autonomy_state.update(phase="unknown", reason="自主动作结果未确认，需人工核对")
            if thought.error or not thought.rounds:
                self._defer_intentions()
            return True
        except asyncio.CancelledError:
            if op is not None:
                context.budget.cancel()
                token = self._owned.get(op, (None, None))[1]
                if token is not None:
                    token.gate.revoke(token)
            raise
        except brain.ThinkStopped:
            return False
        except Exception:
            self._defer_intentions()
            log.exception("意向唤醒失败")
            return bool(batch)
        finally:
            if batch and op is None:
                intention_events.release(batch)

    def _defer_intentions(self) -> None:
        # 请求装不下或调用失败时不要每拍重试，也不借用自由活动的休息状态。
        pause = max(free_activity.TICK_IDLE_S, float(get_config().get("free_activity_failure_rest_s") or 0))
        self._intention_retry_ms = self._now() + int(pause * 1000)

    # ------------------------------------------------------------ 统一工作队列
    async def _work_tick(self) -> bool:
        """队列里最早的一件活推一步；返回 True 表示这一拍已经用掉（不再跑旧自由活动）。"""

        if not self._work_recovered:
            try:
                work_runs.recover()   # 上个进程留下的 running/stopping 不算安全可续
            except Exception:  # noqa: BLE001 - 收口没成功就绝不捡 running，下一拍再试
                log.debug("统一工作队列启动收口失败", exc_info=True)
                return True
            self._work_recovered = True
        # 捡下一件活的硬条件：准入已关 / 当前不允许 / 真实线程还在忙 / 上一段收尾还没退。
        if (self._closing or autonomy_state.load()["still"] or not self._allowed()
                or self._pending_count() or self._wrap_pending):
            return False
        try:
            self._settle_stopping()
            task_scene.poll_waits()
            run = work_runs.next_pending()
        except Exception:  # noqa: BLE001 - 读队列失败不能让时钟停
            log.debug("读统一工作队列失败", exc_info=True)
            return False
        if not run:
            return False
        try:
            await self._work_step(run)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 一件活的异常不能停时钟、不能挡住后面的活
            self._work_pause(str(run.get("id") or ""), f"work.{type(exc).__name__}: {exc}")
        return True

    def _settle_stopping(self) -> None:
        """喊停收口：真实线程退干净了才标 stopped；还在跑就保持 stopping（重启会转 unknown）。"""

        if self._pending_count():
            return
        for run in work_runs._decode(db.rows("SELECT value FROM meta WHERE key GLOB ?", (work_runs.KEY_PREFIX + "*",))):
            if run.get("status") in ("stopping", "pausing"):
                self._work_settle(str(run.get("id") or ""))

    def _work_settle(self, run_id: str) -> None:
        if not run_id or self._pending_count():
            return
        fresh = work_runs.get(run_id) or {}
        if fresh.get("status") not in ("stopping", "pausing"):
            return
        try:
            work_runs.update(run_id, status="paused" if fresh["status"] == "pausing" else "stopped", last_error="真实线程已退出")
        except (KeyError, ValueError):
            log.debug("统一工作队列 stop 收口失败", exc_info=True)

    def _work_pause(self, run_id: str, why: str, *, status: str = "paused") -> None:
        if not run_id:
            return
        try:
            work_runs.update(run_id, status=status, last_error=str(why)[:300])
        except (KeyError, ValueError):
            log.debug("统一工作队列状态没写进去", exc_info=True)

    def _work_grant_left_ms(self, grant_id: str, owner: str, session_id: str) -> int:
        record = work_authorization.get(grant_id)
        if not record or record.get("owner") != owner or record.get("session_id") != session_id:
            return 0
        expires = record.get("expires_ms")
        return int(expires) - self._now() if type(expires) is int else 0

    def _work_scope(self, run: dict[str, Any]) -> str:
        """授权人写的范围原话：只从已核实的授权记录取，不让调用方/model 自造。"""

        record = work_authorization.get(str(run.get("grant_id") or ""))
        note = str((record or {}).get("scope_note") or "").strip()
        if not note:
            return ""
        return ("\n【当前授权记录的工作范围（不是操作系统沙箱；目标不得超出这段范围）】\n"
                f"{note}\n")

    def _work_system(self, run: dict[str, Any], context: execution.ExecutionContext,
                     goal: str) -> str:
        if run.get("origin") in ("chat", "management"):
            # 主宿主按当前选中的来源组装人格；原任务只补充工作规则，不另造预授权。
            return ("【干活】沿用原任务归属和当前工具权限，按现行约定推进，已做过的事不重复。\n"
                    "等待时不要忙轮询。模型提交的证据不等于独立机器验证。\n"
                    f"现在 {free_activity.time_text(self._now())}（{free_activity.timezone_name()}）。\n"
                    + _WORK_RULES)
        extra = _WORK_SYSTEM + self._work_scope(run)
        try:
            with execution.bind(context):
                return brain.compose_system(where_key=str(run.get("session_id") or ""),
                                            uid=f"{_ACTIVITY_OWNER}:{run.get('owner') or ''}",
                                            query=goal, include=("身份", "规则", "状态", "风格"),
                                            purpose="干活", extra=extra)
        except Exception:  # noqa: BLE001 - 人格组装失败也要能干活
            return extra

    def _work_prompt(self, run: dict[str, Any]) -> str:
        if run.get("origin") in ("chat", "management"):
            return f"【任务自续 #{run['tid']}】"
        return (f"【这件活】{str(run.get('goal') or '')}\n"
                f"现在 {free_activity.time_text(self._now())}（{free_activity.timezone_name()}）。\n"
                "主人已经预授权；按目标一步一步做，做完写一句结论，别重复已经做完的事。")

    def _work_checkpoint(self, run_id: str, grant_id: str, owner: str, session_id: str,
                         context: execution.ExecutionContext) -> Callable[[str], bool]:
        """每个 model / 每个 tool 前后重检：关闭、闸、停止、状态、授权/撤销，不再另行串行调度。"""

        probe = next(iter(context.grants), "")

        def _check() -> None:
            if autonomy_state.load()["still"]:
                self._work_stop_reason = "still"
                raise brain.ThinkStopped("自主主循环已静止")
            if self._closing:
                self._work_stop_reason = "closing"
                raise brain.ThinkStopped("自由活动运行时在关闭")
            if not self._allowed():
                self._work_stop_reason = "gate"
                raise brain.ThinkStopped("出站闸已关")
            status = str((work_runs.get(run_id) or {}).get("status") or "")
            if status in ("stopping", "stopped"):
                self._work_stop_reason = "stopped"
                raise brain.ThinkStopped("主人喊停了这件活")
            if status not in work_runs.PENDING or self._stop_signal:
                self._work_stop_reason = "stop"
                raise brain.ThinkStopped(f"这件活已经不在跑：{status or '空了'}")
            run = work_runs.get(run_id) or {}
            if run.get("origin") in ("chat", "management"):
                task = tasks.get(run.get("tid", ""))
                if not task or task["who"] != owner:
                    self._work_stop_reason = "grant"
                    raise brain.ThinkStopped("任务来源已失效")
                if task["status"] != tasks.OPEN:
                    self._work_stop_reason = "task_end"
                    raise brain.ThinkStopped("任务已完成或取消")
                if not task["self_continue"]:
                    self._work_stop_reason = "task_wait"
                    raise brain.ThinkStopped("任务等待主人明确续办")
                return
            if probe:
                try:
                    work_authorization.require(grant_id, owner=owner, session_id=session_id, tool=probe)
                except PermissionError:
                    self._work_stop_reason = "grant"
                    raise brain.ThinkStopped("授权已失效（撤销或过期）") from None

        def checkpoint(stage: str) -> bool:
            _check()
            return True

        return checkpoint

    async def _work_step(self, run: dict[str, Any]) -> None:
        """一件活推一步：取授权上下文，跑一段有啥干啥，状态自己收口（不自动重试）。"""

        run_id = str(run.get("id") or "")
        owner = str(run.get("owner") or "")
        session_id = str(run.get("session_id") or "")
        grant_id = str(run.get("grant_id") or "")
        if autonomy_state.load()["still"]:
            return
        self._stop_signal = False
        self._work_stop_reason = ""
        chat_run = run.get("origin") in ("chat", "management")
        scene = {}
        if chat_run:
            task = tasks.get(run["tid"])
            if not task or task["status"] != tasks.OPEN:
                work_runs.update(run_id, status="completed" if task and task["status"] == tasks.DONE else "stopped")
                return
            if not task["self_continue"]:
                self._work_pause(run_id, "任务等待主人明确续办")
                return
            scene = task_scene.load(task["tid"])
        left_ms = 1 if chat_run else self._work_grant_left_ms(grant_id, owner, session_id)
        if left_ms <= 0:
            self._work_pause(run_id, "授权已过期：不自动重试，等主人重新授权")
            return
        try:
            if chat_run:
                if run.get("origin") == "management":
                    context = execution.management_context(run["source_where"])
                    if context.actor != owner:
                        raise PermissionError("原任务管理身份已失效")
                else:
                    policy = self._loop.context.permission(owner, run["source_where"])
                    context = execution.chat_task_context(policy, policy, run_id=run_id,
                        owner=owner, source_where=run["source_where"], monotonic=self._monotonic)
                if scene.get("delivery"):
                    task_delivery.check_run(scene, context)
            else:
                context = execution.preauthorized_context(
                    grant_id, owner=owner, session_id=session_id,
                    budget=execution.ContinuousBudget(seconds=min(left_ms / 1000.0, _WORK_BUDGET_S),
                                                      monotonic=self._monotonic,
                                                      hard_deadline=self._monotonic() + left_ms / 1000.0))
        except PermissionError as exc:
            self._work_pause(run_id, f"授权不可用：{exc}（不自动重试）")
            return
        # 同一件活的各段事件归到同一个 run：事件直接读 context.id。
        original_guard = context.permission_check
        def task_permission(name):
            fresh = work_runs.get(run_id)
            return bool(fresh and fresh["status"] == "running" and (original_guard is None or original_guard(name)))
        context = replace(context, id=run_id, permission_check=task_permission,
                          skill_origin="task:" + (run.get("tid") or run_id))
        with work_runs.CHAT_LOCK:
            claimed = work_runs.update(run_id, status="running")
            if claimed["status"] != "running":
                return
            if scene.get("delivery"):
                # A new request may have revised the queued job during admission.
                run = claimed
                scene = task_scene.load(run["tid"])
        prompt = self._work_prompt(run)
        messages = [{"role": "system", "content": self._work_system(run, context, str(run.get("goal") or ""))},
                    {"role": "user", "content": prompt}]
        checkpoint = self._work_checkpoint(run_id, grant_id, owner, session_id, context)
        try:
            thought = await self._run_thought(
                context=context, prompt=prompt, messages=messages,
                purpose="干活", checkpoint=checkpoint, max_rounds=None,
                )
        finally:
            self._work_settle(run_id)
        terminal = (work_runs.get(run_id) or {}).get("status") in (*work_runs.TERMINAL, "paused", "pausing", "waiting", "stopping")
        if terminal:
            return   # 已经喊停/结束：不再改状态
        if thought is None:
            # 异常退出的那一轮可能已经动过工具：结果未知就不重试，等人工核对。
            self._work_pause(run_id, self._last_error or "这一轮异常结束，动作是否已执行未知：需人工核对",
                             status="unknown")
            return
        if thought.stopped and thought.error and "qq_result_unknown" in thought.error:
            self._work_pause(run_id, "动作结果未知，需人工核对，不自动重试", status="unknown")
            return
        if thought.stopped and thought.error and not self._work_stop_reason:
            # 不是我方让出的停止（前面已排除）：明确报错又停了，动作落没落地说不清，按未知停。
            self._work_pause(run_id, thought.error, status="unknown")
            return
        if thought.error and not thought.stopped:
            self._work_pause(run_id, thought.error)
            return
        reason = self._work_stop_reason
        if chat_run:
            task = tasks.get(run["tid"])
            if task and task["status"] == tasks.DONE:
                work_runs.update(run_id, status="completed", last_error="")
                return
            if not task or task["status"] != tasks.OPEN:
                work_runs.update(run_id, status="stopped", last_error="任务已取消或不存在")
                return
        if reason == "task_wait":
            self._work_pause(run_id, "任务等待主人明确续办")
            return
        if reason == "still":
            work_runs.update(run_id, status="queued", last_error="自主主循环已静止；显式继续后再运行")
            return
        if reason == "stopped":
            return   # 收口交给 _settle_stopping：真实线程退干净了才标 stopped
        if reason == "grant":
            self._work_pause(run_id, "授权失效：已停下，不自动重试")
            return
        if reason:
            # 让锁/闸/喊停都只是这一小段让出来：许可还在，下一拍接着做（不计数终止）。
            try:
                work_runs.update(run_id, last_error=f"上一段在「{reason}」让出，下一拍继续")
            except (KeyError, ValueError):
                log.debug("统一工作队列让出状态没写进去", exc_info=True)
            return
        if chat_run:
            if scene.get("delivery") and task["self_continue"] and task_delivery.record_progress(run["tid"], scene) >= 3:
                self._work_pause(run_id, "连续三轮没有新进展，核对文件、约定或缺少的材料后续办")
                return
            work_runs.update(run_id, status="queued" if task["self_continue"] else "paused",
                             last_error="目标尚未完成，按既有时钟节奏继续" if task["self_continue"] else "任务等待明确续办")
            return
        if thought.stopped or not (thought.calls or thought.text):
            # 没人喊停、没有报错：这一小段 15 分钟的预算用完了。授权还在就存好接着排。
            if self._work_grant_left_ms(grant_id, owner, session_id) > 0:
                work_runs.update(run_id, status="queued", last_error="这一小段到点让出，下一拍继续")
            else:
                self._work_pause(run_id, "授权已过期：不自动重试")
            return
        work_runs.update(run_id, status="completed", last_error="")

    # ------------------------------------------------------------ 收尾 + 通知
    async def _finish(self, state: dict[str, Any], reason: str) -> None:
        if autonomy_state.load()["still"]:
            return
        now = self._now()

        marked = False

        def _mark_ending(fresh: dict[str, Any]) -> None:
            nonlocal marked
            if (fresh.get("ended_ms") or fresh["session_id"] != state["session_id"]
                    or (reason == "deadline" and not _expired(fresh, now))):
                return
            # 先落盘「已结束」：重启后不补跑、不补发。
            _retire_goal(fresh)
            fresh["ended_ms"] = now
            fresh["end_reason"] = reason
            fresh["state"] = "wrapping"
            marked = True

        free_activity.mutate(_mark_ending)
        if not marked:
            return
        self._wrapping = True
        clean, line = True, ""
        try:
            summary = {**state, "goal": ""} if state.get("goal_scope") == "next" else state
            line, clean = await self._wrap_up(summary)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            self._note_error(f"收尾.{type(exc).__name__}: {exc}"[:300])
        finally:
            self._wrapping = False
        self._wrap_line = line or self._fallback_line()
        if clean:
            await self._settle_wrap()
        else:
            # 真实线程还在跑：不并行通知、不开下一段；下一拍等它退出再收口。
            self._wrap_pending = True

    async def _settle_wrap(self) -> None:
        """收尾真正收口：发一次通知，然后才是 ended。"""

        line = self._wrap_line or self._fallback_line()
        self._wrap_pending = False
        self._wrap_line = ""
        try:
            await self._notify(free_activity.load(), line)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            self._note_error(f"通知.{type(exc).__name__}: {exc}"[:300])

        def _ended(fresh: dict[str, Any]) -> None:
            fresh["state"] = "ended"
            fresh.update(rest_until_ms=None, rest_reason="")

        free_activity.mutate(_ended)

    def _fallback_line(self) -> str:
        return f"自由活动到点收工了（{free_activity.time_text(self._now())}）。"[:400]

    def _wrap_finished(self, task: asyncio.Task) -> None:
        """收尾主事件真的结算了：把一句话交给下一拍去通知。"""

        try:
            thought = task.result()
        except BaseException:  # noqa: BLE001 - 取消/异常都只当作没有正文
            thought = None
        body = ((getattr(thought, "text", "") or "")).strip()
        self._wrap_line = (body.splitlines()[-1].strip() if body else "") or self._fallback_line()
        self._wrap_task = None
        self.wake()

    def _wrap_chat(self, until: float) -> Callable[..., Any]:
        """收尾模型：只给剩下的时间，超了就不许再发新的模型请求。"""

        def chat(messages: Any, **kwargs: Any) -> Any:
            left = until - self._monotonic()
            if left <= 0:
                raise brain.ThinkStopped("收尾时间到")
            kwargs["timeout"] = max(1.0, min(float(kwargs.get("timeout") or left), left))
            return brain.chat(messages, **kwargs)

        return chat

    async def _wrap_up(self, state: dict[str, Any]) -> tuple[str, bool]:
        """收尾：到点不硬杀真实线程，只撤权限/预算；线程还活着就如实返回 clean=False。"""

        autonomy = autonomy_state.load()
        if autonomy["still"] or autonomy["phase"] == "unknown":
            return "", True
        cfg = get_config()
        timeout = max(1.0, float(cfg.get("free_activity_wrap_timeout_s") or 120))
        until = self._monotonic() + timeout
        context = self._context(state, frozenset(), execution.ContinuousBudget(
            seconds=timeout, monotonic=self._monotonic))
        prompt = ("【自由活动收尾】时间到了。只做收尾，在剩余保护时间内：\n"
                  "仅根据已有上下文总结结果；活动已截止，不再调用任何工具。\n"
                  "最后用一句中文（不超过 40 字）告诉主人这次做了什么。")
        convo = ([{"role": "system", "content": self._system_text(state, context)}]
                 + [{"role": "user", "content": prompt}])
        thought = None
        op: asyncio.Task | None = None
        token = self._gate.new_operation() if self._gate is not None else None
        if token is None:
            return self._fallback_line(), True

        def _abandon() -> None:
            """主事件还在：撤权限/预算，收尾交给 _wrap_finished。

            关停中不排队收尾、不发通知；非关停取消等主事件真正结算再收尾。
            """

            nonlocal token
            if token is not None:
                try:
                    token.gate.revoke(token)
                finally:
                    token = None
            context.budget.cancel()  # 只撤该收尾事件，不影响同宿主的普通 QQ 事件
            if self._closing:
                return
            self._wrap_task = op
            op.add_done_callback(self._wrap_finished)
            self._wrap_pending = True
            self._note_error("收尾超时：真实工具线程还没退出，不并行通知，等它结束")

        try:
            with bind_operation(token):
                op = self._submit_owned(prompt, token=token, where_key="", uid=context.actor,
                    purpose="自由活动收尾", messages=convo, max_rounds=None, shared_context=True,
                    defer_activity_prompt=True,
                    context=context, dependencies=self._deps(chat=self._wrap_chat(until)),
                    checkpoint=self._checkpoint(wrap_deadline=until), return_conversation=True)
                # 只等到剩余时间：超时/被取消都不取消真实线程（它会吞掉取消），也不假装它退出了。
                try:
                    await asyncio.wait({op}, timeout=max(0.0, until - self._monotonic()))
                except asyncio.CancelledError:
                    if not op.done():
                        _abandon()
                    raise
            if not op.done():
                _abandon()
                return self._fallback_line(), False
            thought = op.result()
        finally:
            if token is not None:
                token.gate.revoke(token)
        body = ((thought.text or "") if thought is not None else "").strip()
        line = body.splitlines()[-1].strip() if body else ""
        if not line:
            line = self._fallback_line()
        return line[:400], True

    async def _notify(self, state: dict[str, Any], line: str) -> None:
        line = (line or "").strip()
        autonomy = autonomy_state.load()
        if autonomy["still"] or autonomy["phase"] == "unknown" or self._closing or self._stop_signal:
            return
        if not line or state.get("notify"):
            return  # 一次；已经 claimed/发过就不再发，unknown 也不重试
        from . import persona
        master = str(persona.master_uid() or "")
        if not master:
            return
        claimed = free_activity.mutate(_claim_notice)
        if claimed.get("notify") != "claimed":
            return
        token = self._gate.new_operation() if self._gate is not None else None
        if token is None:
            return
        try:
            with bind_operation(token):
                sent = await self._loop.speak(f"private:{master}", line, is_group=False, mentioned=False)
        finally:
            token.gate.revoke(token)
        status = str(getattr(sent, "status", "") or "")

        def _record(fresh: dict[str, Any]) -> None:
            fresh["notify"] = "sent" if status == "confirmed" else "failed"

        free_activity.mutate(_record)
        if status != "confirmed":
            log.warning("自由活动结束通知没确认（%s），不自动重试", status)

    def _rest_briefly(self, *, why: str) -> None:
        cfg = get_config()
        rest_s = max(0.0, float(cfg.get("free_activity_failure_rest_s") or 0))
        until = self._now() + int(rest_s * 1000)

        def _apply(state: dict[str, Any]) -> None:
            state["last_error"] = why[:300]
            if rest_s > 0:
                state["rest_until_ms"] = until
                state["rest_reason"] = "failure"
                state["state"] = "resting"

        free_activity.mutate(_apply)

    def _end_for_unknown(self, why: str) -> None:
        """结果未知：这一段授权窗口内不再执行、也不自动重试；没有截止就当场按 unknown 结束。"""

        autonomy_state.update(phase="unknown", reason=why)
        now = self._now()

        def _apply(state: dict[str, Any]) -> None:
            state["last_error"] = f"{why}：需要人工核对，这一段不再执行"[:300]
            state["rest_reason"] = ""
            deadline = state.get("deadline_ms")
            if type(deadline) is int and deadline > now:
                state["rest_until_ms"] = deadline   # 等到这段授权自然截止，期间不跑模型
                state["state"] = "resting"
            else:
                _retire_goal(state)
                state["ended_ms"] = now             # 没有截止：当场结束，绝不无限重试
                state["end_reason"] = "unknown"
                state["state"] = "ended"

        free_activity.mutate(_apply)

    # ------------------------------------------------------------ 提示词 / 权限 / 调度
    def _prompt(self, state: dict[str, Any], *, can_set: bool = True,
                context: execution.ExecutionContext | None = None,
                shown_ideas: set[tuple[str, int]] | None = None) -> str:
        now = self._now()
        deadline = state.get("deadline_ms") or now
        left = max(0, int(deadline - now)) // 60_000
        goal = (state.get("goal") or "").strip()
        if goal:
            plan = f"【自由活动·继续】本段目标：{goal}。按实际进度继续，不用重复登记。"
        elif can_set:
            plan = ('【自由活动·选目标】本段目标未定。可先了解情况，自己决定延续兴趣、回看意向（intentions）或换个新方向。'
                    '想接着做时，先看已有进展，必要时翻自己的笔记；做完的不用再做。'
                    '选定后，动手前先调用 free_activity_goal(goal="一句话说明这段想做什么") 登记。'
                    '只在心里计划或写笔记不会更新目标。不必为了填空编造任务。')
            if context is not None and not _expired(state, now):
                plan += _choice_hint(state, context, now, self._choice_turn, shown_ideas)
                plan += _progress_hint(state, context)
        else:
            plan = "【自由活动·时段】本段未指定目标，按现有权限自行安排。"
        brief = (f"{plan}\n现在 {free_activity.time_text(now)}（{free_activity.timezone_name()}），"
                 f"到 {free_activity.time_text(deadline)} 结束，约剩 {left} 分钟。")
        if goal and context is not None and not _expired(state, now):
            session = state.get("session_id") or ""
            if state.get("authorization_id"):
                actor, where = state.get("authorization_owner"), state.get("authorization_session")
            else:
                actor, where = f"free-activity:{session}", session
            if session and (context.actor, context.where_key) == (actor, where):
                from . import skills
                from . import method_guides

                matches = skills.suggestions(goal, context=context, where_key=where)
                if matches:
                    brief += "\n" + matches
                guide = method_guides.contextual_hints(goal, context)
                if guide:
                    brief += "\n" + guide
        return brief

    def _system_text(self, state: dict[str, Any], context: execution.ExecutionContext | None = None) -> str:
        goal = (state.get("goal") or "").strip()
        try:
            # 绑上这一轮真要用的 context：提示词里「有没有文件工具/怎么用」才是真的，
            # 收尾（没有工具）自然就不会说能改文件。
            with (execution.bind(context) if context is not None else nullcontext()):
                head = brain.compose_system(where_key=context.where_key if context is not None else "",
                                            uid=context.actor if context is not None else f"free-activity:{state.get('session_id') or ''}",
                                            query=goal, include=("身份", "规则", "状态", "风格"),
                                            purpose="自由活动", extra=_SYSTEM)
        except Exception:  # noqa: BLE001 - 人格组装失败也要能活动
            head = _SYSTEM
        return head

    def _context(self, state: dict[str, Any], tools: frozenset[str] | None, budget: execution.Budget) -> execution.ExecutionContext:
        from .tools import tool_snapshot
        registry = tool_snapshot()
        grants = registry if tools is None else {name: registry[name] for name in tools if name in registry}
        base = execution.ExecutionContext(
            actor=f"free-activity:{state.get('session_id') or ''}",
            where_key=str(state.get("session_id") or ""),
            skill_origin=f"activity:{state.get('session_id') or ''}",
            grants=grants,
            budget=budget,
            approvals=frozenset(grants),
            approval_source="open:tool-policy",
            memory_scope="session",
        )
        if tools == frozenset():
            return base  # 到点仅保存总结，不再开工具
        if not state.get("authorization_id"):
            return base  # 定时时段使用完整工具表，不伪造用户身份
        owner, session = state["authorization_owner"], state["authorization_session"]
        chat = self._loop.context.permission(owner, session)
        if chat.actor != owner or chat.where_key != session:
            raise PermissionError("活动授权与继承的执行身份不一致")
        grants = {name: spec for name, spec in grants.items()
                  if chat.grants.get(name) is spec and chat.permits(spec)}
        ident = state["authorization_id"]
        def guard(name):
            fresh = free_activity.load()
            return (fresh.get("authorization_id") == ident
                    and not autonomy_state.load()["still"] and not fresh.get("ended_ms")
                    and name in grants and chat.permits(grants[name]))
        return replace(chat, grants=grants, approvals=frozenset(grants), skill_origin=base.skill_origin,
                       approval_source="open:tool-policy", budget=budget, permission_check=guard)


    def _deps(self, *, chat: Callable[..., Any] | None = None) -> SimpleNamespace:
        """brain 只认 config/chat/compose/dispatch 四样；dispatch 在这里加闸。"""

        from .tools import call_spec
        return SimpleNamespace(config=get_config(), chat=chat or brain.chat,
                               compose=brain.compose_messages, dispatch=self._make_dispatch(call_spec))

    def _make_dispatch(self, call_spec: Callable[..., Any]) -> Callable[..., Any]:
        def dispatch(spec: Any, args: Any, *, context: execution.ExecutionContext) -> Any:
            if autonomy_state.load()["still"]:
                raise brain.ThinkStopped("自主主循环已静止，不启动新动作")
            return call_spec(spec, args, context=context)
        return dispatch

    def _checkpoint(self, *, stop_at_ms: int | None = None, wrap_deadline: float | None = None,
                    session_key: str = "") -> Callable[[str], bool]:
        """在每个 model / 每个 tool 前后：查权限和截止。"""

        def checkpoint(stage: str) -> bool:
            self._check_stop(stop_at_ms=stop_at_ms, wrap_deadline=wrap_deadline, session_key=session_key)
            return True

        return checkpoint

    def _check_stop(self, *, stop_at_ms: int | None, wrap_deadline: float | None, session_key: str) -> None:
        autonomy = autonomy_state.load()
        if autonomy["still"]:
            raise brain.ThinkStopped("自主主循环已静止")
        if autonomy["phase"] == "unknown" or (autonomy["phase"] == "waiting" and wrap_deadline is None):
            raise brain.ThinkStopped("自主目标已结束或结果待核对")
        if self._closing:
            raise brain.ThinkStopped("自由活动运行时在关闭")
        if not self._allowed():
            raise brain.ThinkStopped("出站闸已关")
        if self._stop_signal:
            raise brain.ThinkStopped("主人喊停了")
        if wrap_deadline is not None:
            if self._monotonic() >= wrap_deadline:
                raise brain.ThinkStopped("收尾时间到")
            return
        # Include unsettled excluded time; the matching session is persisted once on resume.
        state = self._activity_state()
        if state.get("ended_ms"):
            raise brain.ThinkStopped("自由活动已经结束")
        if session_key and str(state.get("session_key") or "") != session_key:
            raise brain.ThinkStopped("自由活动换段了")
        rest = state.get("rest_until_ms")
        now = self._now()
        if type(rest) is int and now < rest:
            raise brain.ThinkStopped("休息中，这一小轮先停下")  # rest_seconds / 失败休息：立刻停手
        deadline = state.get("deadline_ms")
        if type(deadline) is not int:
            deadline = stop_at_ms
        if type(deadline) is int and now >= deadline:
            raise brain.ThinkStopped("自由活动到点")

    def _allowed(self) -> bool:
        gate = self._gate
        if gate is None:
            return False
        try:
            return bool(gate.snapshot().get("accepting"))
        except Exception:  # noqa: BLE001
            return False


# --------------------------------------------------------------------- 绑定
_lock = __import__("threading").Lock()
_binding: Runtime | None = None


def binding_state() -> str:
    with _lock:
        return 'bound' if _binding is not None else 'unbound'


def get_runtime() -> Runtime | None:
    """只读绑定；绝不创建实例。"""

    with _lock:
        return _binding


def install(runtime: Runtime, *, gate) -> None:
    global _binding
    if not isinstance(runtime, Runtime):
        raise TypeError('explicit free activity Runtime required')
    with _lock, runtime._lock:
        if _binding is not None or runtime._gate is not None or runtime._closing:
            raise RuntimeError('free activity runtime already bound or consumed')
        token = gate.new_operation()
        gate.revoke(token)
        runtime._gate = gate
        _binding = runtime


def unbind(runtime: Runtime) -> bool:
    global _binding
    with _lock, runtime._lock:
        if (_binding is not runtime or runtime._task is not None and not runtime._task.done()
                or runtime._total_pending() or not runtime._closing):
            return False
        _binding = None
        return True


def close_admission() -> None:
    with _lock:
        if _binding is not None:
            _binding.close_admission()


# --------------------------------------------------------------------- 只读状态
def _failure_hint(error: str) -> str:
    """只摘取 brain._budget_error 的容量数字；异常原文不作为界面提示。"""
    if not error.startswith("context_budget_exceeded"):
        return "本轮自由活动执行失败，请查看运行日志。"
    match = re.search(r"（window=([0-9]{1,12})，input_estimate=([0-9]{1,12})，output_reserve=([0-9]{1,12})，", error)
    if not match:
        return "上下文预算不足，请检查模型窗口与输出预留。"
    window, estimate, reserve = map(int, match.groups())
    advice = "请调小输出预留。" if reserve + MIN_MARGIN >= window else "请调小输出预留或整理上下文。"
    return f"上下文预算不足：窗口 {window}，预计输入 {estimate}，输出预留 {reserve} token。{advice}"


def _exposed(state: dict[str, Any], now: int, enabled: bool, *, wrapping: bool = False) -> str:
    if not enabled:
        return "idle"  # 总开关关着就什么都没在跑；残留的旧错误不算「现在出错」
    if state.get("state") == "error" and state.get("last_error") and not state.get("ended_ms"):
        return "error"
    rest = state.get("rest_until_ms")
    if type(rest) is int and now < rest and not state.get("ended_ms"):
        return "resting"
    if state.get("state") == "wrapping":
        # 真在收尾才报 wrapping；重启后残留的 wrapping 当 ended：不补跑，也不永久 busy。
        return "wrapping" if wrapping else "ended"
    deadline = state.get("deadline_ms")
    if state.get("ended_ms"):
        return "ended"
    if type(deadline) is int and deadline > now and type(state.get("started_ms")) is int:
        return "responding" if state.get("state") == "responding" else "active"
    if type(deadline) is int and now >= deadline:
        return "ended"
    return "idle"


def _wrapping_now() -> bool:
    """真实还没收口：超时后 _wrapping 已清，但线程还活着/pending 没 settle，仍是 wrapping。"""

    rt = get_runtime()
    if rt is None:
        return False  # 关闭后残留的 wrapping 就是 ended
    return bool(rt._wrapping or rt._wrap_pending
                or (rt._wrap_task is not None and not rt._wrap_task.done()))


def status_dict() -> dict[str, Any]:
    """GET /api/zb/free-activity/status 的形状；只读，不启动模型、不创建实例。"""

    cfg = get_config()
    state = free_activity.load()
    now = free_activity.now_ms()
    enabled = bool(cfg.get("free_activity_enabled"))
    wrapping = _wrapping_now()
    exposed = _exposed(state, now, enabled, wrapping=wrapping)
    autonomy = autonomy_state.load()
    if _expired(state, now) and state.get("goal_scope") != "next":
        autonomy["goal"] = ""
        if autonomy["phase"] == "active":
            autonomy["phase"] = "ready"
    rt = get_runtime()
    threads = rt._total_pending() if rt is not None else 0
    if autonomy["still"]:
        exposed = "stopping" if threads else "still"
    elif autonomy["phase"] in ("waiting", "unknown") and not threads and not wrapping:
        exposed = autonomy["phase"]
    goal = autonomy["goal"]
    if (autonomy["phase"] == "ready" and not autonomy["still"]
            and "waiting_window" not in autonomy
            and not _expired(state, now)
            and exposed in free_activity.ACTIVE_STATES):
        goal = str(state.get("goal") or "")
    autonomous = ("stopping" if threads else "still") if autonomy["still"] else (
        "running" if threads else "waiting")
    rest_reason = state["rest_reason"] if exposed == "resting" else ""
    failing = exposed == "error" or rest_reason == "failure"
    return {
        "ok": True,
        "server_now_ms": now,
        "timezone": free_activity.timezone_name(),
        "enabled": enabled,
        "autonomy": autonomy,
        "autonomous_state": autonomous,
        "autonomous_threads": threads,
        "state": exposed,
        "goal": goal,
        "started_ms": state.get("started_ms") if exposed in free_activity.ACTIVE_STATES or exposed == "ended" else None,
        "deadline_ms": state.get("deadline_ms") if exposed in free_activity.ACTIVE_STATES or exposed in ("ended", "resting") else None,
        "rest_until_ms": state.get("rest_until_ms") if exposed == "resting" else None,
        "rest_reason": rest_reason,
        "failure_hint": _failure_hint(state["last_error"]) if failing else "",
        "today_active_ms": free_activity.today_active_ms(state, now=now),
        "windows": [{"start_ms": int(w["start_ms"]), "end_ms": int(w["end_ms"]), "kind": str(w["kind"])}
                    for w in free_activity.windows_now(state, now=now)],
        "last_error": str(state.get("last_error") or ""),
    }


def busy() -> bool:
    """现在是不是正在自由活动（仅供查询，不用于吞普通消息）。"""

    rt = get_runtime()
    if rt is None:
        return False
    try:
        status = status_dict()
        if status["autonomy"]["still"]:
            return False
        return bool(status["enabled"] and (rt._pending_count()
                    or _wrapping_now() or status["state"] in free_activity.ACTIVE_STATES))
    except Exception:  # noqa: BLE001 - 判断不了就当没在活动，别把聊天吞了
        return False


paused = busy


# --------------------------------------------------------------------- 控制（都只改状态）
def wake() -> None:
    rt = get_runtime()
    if rt is not None:
        rt.wake()


def note_inbound(where_key: str, uid: str, text: str, reply: str) -> bool:
    """自由活动期间插件另一条通道回了消息：把「收到什么+回了什么」记进活动上下文。

    低权威参考，不是新授权；只追加完整的 user 段（不打断 tool_call 组）。
    """

    # Shared brain checkpoints already persist the ordinary reply. Inbound steer is
    # queued at receipt, not again after the reply (which would consume it twice).
    return False


def grant_trusted(minutes: int, *, owner: str, session: str, goal: str = "",
                  source: str = "", message_id: str = "") -> dict[str, Any]:
    """可信入口记录真实用户及原会话；活动使用当前完整工具表。"""
    if not isinstance(owner, str) or not owner.strip() or not isinstance(session, str) or not session.strip():
        return {"ok": False, "status": "invalid", "为什么": "需要真实用户及原会话"}
    return grant(minutes, goal=goal, source=source, message_id=message_id,
                 authorization={"id": uuid.uuid4().hex, "owner": owner, "session": session})


def grant(minutes: int, *, goal: str = "", source: str = "", message_id: str = "",
          authorization: dict[str, Any] | None = None) -> dict[str, Any]:
    """临时授权：只 extend（取较晚），不累加；截止绝不因为授权变短。"""

    cfg = get_config()
    if not bool(cfg.get("free_activity_enabled")):
        return {"ok": False, "status": "disabled", "为什么": "自由活动总开关没开（设置 → 自由活动）"}
    cap = max(1, int(cfg.get("free_activity_temporary_max_minutes") or free_activity.DEFAULT_GRANT_MINUTES))
    if type(minutes) is bool or not isinstance(minutes, int):
        return {"ok": False, "status": "invalid", "为什么": "时长必须是正整数分钟（布尔/小数/文字都不认）"}
    if minutes <= 0:
        return {"ok": False, "status": "invalid", "为什么": "时长必须大于 0 分钟"}
    if minutes > cap:
        # 明确拒绝，不偷偷截成 cap：截断等于谎报授权。
        return {"ok": False, "status": "too_long",
                "为什么": f"一次最多 {cap} 分钟（配置上限）、没有偷偷截断；要更久请分次授权"}
    if goal and not isinstance(goal, str):
        return {"ok": False, "status": "invalid", "为什么": "目标必须是文字"}
    now = free_activity.now_ms()
    out: dict[str, Any] = {}
    text_goal = str(goal or "").strip()
    if len(text_goal) > 400:
        return {"ok": False, "status": "too_long", "为什么": "目标最多 400 字"}

    def _apply(state: dict[str, Any]) -> None:
        if message_id and message_id in (state.get("used_messages") or []):
            out["status"] = "duplicate"
            return
        state["authorization_id"] = (authorization or {}).get("id", "")
        # Historical grant timestamp only; activity deadline still controls execution.
        state["authorization_end_ms"] = now + minutes * free_activity.MINUTE_MS if authorization else None
        state["authorization_owner"] = (authorization or {}).get("owner", "")
        state["authorization_session"] = (authorization or {}).get("session", "")
        state["temp_start_ms"] = now
        state["temp_end_ms"] = max(int(state.get("temp_end_ms") or 0), now + minutes * free_activity.MINUTE_MS)
        if message_id:
            state["used_messages"] = (list(state.get("used_messages") or []) + [str(message_id)])[-50:]
        cover = free_activity.coverage_end(state, now=now)
        deadline = state.get("deadline_ms")
        extending = (type(deadline) is int and type(state.get("started_ms")) is int
                     and not _expired(state, now))
        if extending and cover:
            state["deadline_ms"] = max(deadline, cover)  # 只延后，不提前；重叠不重复加时
        if authorization or text_goal:
            keep = extending or state.get("goal_scope") == "next"
            _assign_goal(state, text_goal or (state["goal"] if keep else ""), now, starting=True)

    state = free_activity.mutate(_apply)
    if out.get("status") == "duplicate":
        return {"ok": False, "status": "duplicate", "为什么": "这条消息已经用过了，不重复叠加"}
    if authorization:
        wake()
    log.info("自由活动临时授权 %s 分钟（%s）", minutes, source or "message")
    return {"ok": True, "status": "granted", "minutes": minutes,
            "temp_start_ms": state["temp_start_ms"], "temp_end_ms": state["temp_end_ms"],
            "deadline_ms": state.get("deadline_ms") if not _expired(state, now) else None,
            "autonomy": autonomy_state.load()}


def stop_now(*, source: str = "", reason: str = "") -> dict[str, Any]:
    """停止：立刻不再开新动作；已发出去的外部请求收不回来，只保证不再发新的。"""

    free_activity.mutate(lambda state: state.update(authorization_id=""))
    autonomy_state.update(still=True, reason=reason or source or "owner")
    rt = get_runtime()
    if rt is not None:
        rt.note_stop()
        rt.wake()
    threads = rt._total_pending() if rt is not None else 0
    return {"ok": True, "status": "stopping" if threads else "still",
            "autonomous_threads": threads}


def confirm_unknown(*, source: str, confirmed: bool = False) -> dict[str, Any]:
    """Authenticated management action only; acknowledge effects without replaying work."""
    if confirmed is not True:
        return {"ok": False, "status": "confirmation_required"}
    rt = get_runtime()
    if rt is not None and rt._total_pending():
        return {"ok": False, "status": "busy"}
    state: dict[str, Any]

    def _apply(fresh):
        nonlocal state
        window = free_activity.active_window(fresh)
        state = autonomy_state.update(require_unknown_idle=True, still=True, goal="",
                                      phase="waiting", waiting_window=str(window["start_ms"]) if window else "",
                                      reason=f"人工已核对：{source}")
        fresh.update(goal="", goal_scope="")

    try:
        free_activity.mutate(_apply)
    except ValueError:
        return {"ok": False, "status": "not_idle_unknown"}
    return {"ok": True, "status": "confirmed", "autonomy": state}


def resume_now(*, source: str = "") -> dict[str, Any]:
    """Trusted explicit user control only; ordinary messages and wake never call this."""
    state: dict[str, Any]

    def _apply(fresh):
        nonlocal state
        state = autonomy_state.update(transition=lambda current: ({}
            if current["phase"] == "unknown" else dict(still=False, reason=source,
            phase=("active" if current["goal"] else "ready")
            if current["phase"] == "waiting" else current["phase"])))
        if state["phase"] != "unknown":
            fresh["goal"] = state["goal"]
            if not state["goal"]:
                fresh["goal_scope"] = ""

    free_activity.mutate(_apply)
    rt = get_runtime()
    if rt is not None and state["phase"] != "unknown":
        rt._stop_signal = False
        rt.wake()
    return {"ok": state["phase"] != "unknown",
            "status": "unknown" if state["phase"] == "unknown" else "resumed", "autonomy": state}


def set_goal(goal: str, *, source: str = "", starting: bool = False) -> dict[str, Any]:
    if not isinstance(goal, str):
        return {"ok": False, "status": "invalid", "为什么": "目标必须是文字"}
    text = goal.strip()
    if len(text) > 400:
        return {"ok": False, "status": "too_long", "为什么": "目标最多 400 字（没有偷偷截断）"}

    def _apply(state: dict[str, Any]) -> None:
        _assign_goal(state, text, free_activity.now_ms(), starting=starting)

    free_activity.mutate(_apply)
    state = autonomy_state.load()
    wake()
    return {"ok": True, "status": "ok", "goal": text, "autonomy": state}


def rest_seconds(seconds: int, *, why: str = "") -> dict[str, Any]:
    """歇一会儿：有上限，且到绝对截止立刻截断。"""

    if type(seconds) is bool or not isinstance(seconds, int):
        return {"ok": False, "status": "invalid", "为什么": "秒数必须是正整数"}
    if seconds <= 0:
        return {"ok": False, "status": "invalid", "为什么": "秒数必须大于 0"}
    if seconds > 3600:
        return {"ok": False, "status": "too_long", "为什么": "一次最多歇 3600 秒（没有偷偷截断）"}
    now = free_activity.now_ms()
    until = now + seconds * 1000
    out: dict[str, Any] = {}

    def _apply(state: dict[str, Any]) -> None:
        deadline = state.get("deadline_ms")
        stop_at = min(until, deadline) if type(deadline) is int else until
        if stop_at <= now:
            out["status"] = "no_time"
            return
        state["rest_until_ms"] = stop_at
        state.update(rest_reason="voluntary", failures=0, last_error="")
        if type(state.get("started_ms")) is int and not state.get("ended_ms"):
            state["state"] = "active"
        out["until"] = stop_at

    free_activity.mutate(_apply)
    if out.get("status") == "no_time":
        return {"ok": False, "status": "no_time", "为什么": "自由活动马上就结束了，没得歇"}
    return {"ok": True, "status": "resting", "rest_until_ms": out["until"], "为什么": why}
