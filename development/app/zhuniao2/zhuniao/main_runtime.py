"""Single-loop host for one main session; no business IO or import-time startup."""
from __future__ import annotations

import asyncio
import copy
from contextvars import Context, copy_context
from dataclasses import dataclass
from typing import Any
import threading

_binding_lock = threading.Lock()
_current = None


def install(runtime):
    global _current
    with _binding_lock:
        if _current is not None and _current is not runtime:
            raise RuntimeError('main runtime binding occupied')
        if not runtime.status()['accepting']:
            raise RuntimeError('main runtime not accepting')
        _current = runtime


def current():
    with _binding_lock:
        if _current is None:
            raise RuntimeError('main runtime unavailable')
        return _current


def unbind(runtime):
    global _current
    with _binding_lock:
        if _current is runtime and runtime._clean():
            _current = None
            return True
        return False

from .inbound_runtime import ThreadTracker
from .outbound_gate import current_operation


def _session_factory():
    from .brain import MainSession
    return MainSession()


@dataclass
class _Pending:
    future: asyncio.Future
    context: Any
    token: Any
    bindings: Any
    on_complete: Any
    on_output: Any
    video_wait: asyncio.Event | None = None
    output: Any = None
    output_error: Any = None
    output_suppressed: bool = False

    def cancel(self):
        self.context.budget.cancel()
        if self.token is not None:
            self.token.gate.revoke(self.token)


class ContextBusy(RuntimeError):
    """The current input still owns model, tool or delivery state."""


class MainRuntime:
    def __init__(self, session_factory=None, *, windows=None):
        self.windows = windows
        self._factory = session_factory or _session_factory
        self._loop = self._session = self._driver = self._wake = None
        self._tracker = ThreadTracker()
        self._pending = {}
        self._waiting = ()
        self._clearing = None
        self._accepting = self._advancing = self._completing = False
        self._gate = None
        self._closed = False

    def _clean(self):
        return (self._driver is not None and self._driver.done() and self._closed
                and not self._pending and not self._completing and not self._tracker.snapshot())

    def start(self, gate):
        if self._session is not None and not self._clean():
            raise RuntimeError('previous main runtime generation has not settled')
        if gate is self._gate or not gate.snapshot()['accepting']:
            raise ValueError('start requires a fresh accepting gate')
        self._loop = asyncio.get_running_loop()
        self._session = self._factory()
        if self.windows is not None:
            self._session.windows = self.windows
        self._closed = False
        self._gate = gate
        self._wake = asyncio.Event()
        self._waiting = ()
        if hasattr(self._session, 'video_pool'):
            from .video_jobs import VideoPool
            self._session.video_pool = VideoPool(lambda: self._loop.call_soon_threadsafe(self._wake.set))
        self._accepting = True
        self._driver = self._loop.create_task(self._drive(), context=Context())

    def new_input_operation(self):
        self._owner()
        if not self._accepting:
            raise RuntimeError('main runtime not accepting')
        return self._gate.new_operation()

    def notice_port(self, *, dependencies=None):
        from .inputs import NoticePort
        from .tools import tool_snapshot
        return NoticePort(self, grants=tool_snapshot, dependencies=dependencies)

    def _owner(self):
        if asyncio.get_running_loop() is not self._loop:
            raise RuntimeError('main runtime requires its owner loop')

    async def clear_context(self, expected_revision: int):
        """Reserve an idle boundary before offloading SQLite. Never cancel or replay a job."""
        self._owner()
        if not self._accepting or self._clearing is not None or self._pending or self._advancing or self._completing:
            raise ContextBusy("主过程仍有请求、工具或回执待处理，请等本轮结束后再清空。")
        done = self._clearing = asyncio.Event()
        try:
            return await self._tracker.run(self._session.clear_context, expected_revision)
        finally:
            self._clearing = None
            done.set()

    def activity_available(self):
        # 已请求的材料准备及交付也是忙碌；后台取材暂歇不占主驱动。
        return not (self._advancing or self._completing or len(self._pending) > len(self._waiting)
                    or (self.windows is not None and self.windows.reading))

    async def submit_wait(self, user_text, *, context, event_id=None, on_complete=None, on_output=None,
                          video_wait=None, **think_kwargs):
        self._owner()
        if not self._accepting:
            raise RuntimeError('main runtime not accepting')
        bindings = copy_context()
        token = current_operation()
        if token is not None and token.gate is not self._gate:
            raise RuntimeError('main runtime operation belongs to another generation')
        if isinstance(event_id, str) and event_id in self._pending:
            raise ValueError('duplicate event_id still settling')
        # 普通活动只是一次空闲推进机会，不能作为插话使已生成的回答和工具计划失效。
        # 与登记同一事件循环，中间无 await；纯后台视频等待不占住主过程。
        idle_only = (think_kwargs.get("window_notice") or
                     (think_kwargs.get("defer_activity_prompt") and think_kwargs.get("purpose") == "自由活动"))
        if think_kwargs.get("intention_batch") and context.actor == "impression-study":
            # 整理在工作线程择机发起，最终以主驱动登记前的空闲状态为准。
            if not self.activity_available():
                raise ContextBusy("主过程已在处理其他事务")
        if idle_only and not self.activity_available():
            from .brain import Thought
            return Thought(stopped=True)
        identity = self._session.submit(user_text, context=context, event_id=event_id,
                                        bindings=bindings, **think_kwargs)
        future = self._loop.create_future()
        future.add_done_callback(lambda done: None if done.cancelled() else done.exception())
        pending = _Pending(future, context, token, bindings, on_complete, on_output, video_wait)
        self._pending[identity] = pending
        self._wake.set()
        try:
            return await asyncio.shield(future)
        except asyncio.CancelledError:
            pending.cancel()
            self._wake.set()
            # The real advance still owns this event until completion/close.
            future.cancel()
            raise

    def submit_wait_sync(self, user_text, *, context, event_id=None, **think_kwargs):
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is self._loop and loop is not None:
            raise RuntimeError('cannot synchronously wait on main runtime owner loop')
        if self._loop is None or not self._loop.is_running():
            raise RuntimeError('main runtime owner loop not running')
        return asyncio.run_coroutine_threadsafe(self.submit_wait(
            user_text, context=context, event_id=event_id, **think_kwargs), self._loop).result()

    async def _callback(self, lease, callback, thought):
        self._completing = True
        try:
            async def run():
                return await callback(thought)
            return await self._loop.create_task(run(), context=lease.bindings.copy())
        finally:
            self._completing = False

    async def _output(self, output):
        lease = self._pending.get(output.source_id)
        if lease is None:
            return
        if lease.future.cancelled() or not self._accepting:
            lease.output_suppressed = True
            return
        thought = copy.deepcopy(output.thought)
        try:
            if lease.on_output is not None:
                await self._callback(lease, lease.on_output, thought)
            lease.output = thought
        except BaseException as exc:
            # A failed delivery belongs to this source, never the process/other sources.
            lease.output_error = exc

    async def _settle(self, settlement):
        lease = self._pending.get(settlement.source_id)
        if lease is None:
            return
        thought = copy.deepcopy(settlement.thought)
        if lease.output is not None:
            thought.text = lease.output.text
            thought.reasoned_only = lease.output.reasoned_only
            if lease.output.error:
                thought.error = '\n'.join(x for x in (thought.error, lease.output.error) if x)
        if lease.output_suppressed or lease.output_error is not None:
            thought.text = ''
            if lease.output_suppressed:
                thought.stopped = True
            if lease.output_error is not None:
                thought.error = '\n'.join(x for x in (thought.error,
                    'output delivery result unknown: ' + type(lease.output_error).__name__) if x)
        try:
            if lease.on_complete is not None:
                await self._callback(lease, lease.on_complete, thought)
            if not lease.future.done():
                if lease.output_error is not None:
                    lease.future.set_exception(lease.output_error)
                else:
                    lease.future.set_result(thought)
        except asyncio.CancelledError:
            lease.cancel()
            lease.future.cancel()
        except Exception as exc:
            if not lease.future.done():
                lease.future.set_exception(exc)
        finally:
            self._pending.pop(settlement.source_id, None)

    async def _wait_for_work(self):
        # No model polling. A queued job or a slow external reader must not hold
        # an expired source open until the worker next checks its own budget.
        from .execution import BudgetExceeded
        timeout = float('inf')
        for identity in self._waiting:
            try:
                timeout = min(timeout, self._pending[identity].context.budget.check())
            except BudgetExceeded:
                return
        if timeout == float('inf'):
            await self._wake.wait()
        else:
            try:
                await asyncio.wait_for(self._wake.wait(), timeout)
            except asyncio.TimeoutError:
                pass  # advance() retires expired sources under their original bindings.

    async def _drive(self):
        error = None
        try:
            while self._accepting:
                await self._wait_for_work()
                # submit() can enqueue during a clear, but neither advance nor close
                # may touch the old engine while the worker replaces it.
                while self._clearing is not None:
                    await self._clearing.wait()
                while self._accepting:
                    self._wake.clear()  # New submissions during advance must remain visible.
                    self._advancing = True
                    try:
                        advance = await self._tracker.run(self._session.advance)
                    finally:
                        self._advancing = False
                    self._waiting = getattr(advance, 'video_waiting', ())
                    for identity in self._waiting:
                        lease = self._pending.get(identity)
                        if lease is not None and lease.video_wait is not None:
                            lease.video_wait.set()
                    if advance.output is not None:
                        await self._output(advance.output)
                    for settlement in advance.settled:
                        await self._settle(settlement)
                    if advance.idle and not self._wake.is_set():
                        if self.windows is not None:
                            self.windows.wake()
                        break
        except BaseException as exc:
            error = exc
            self._accepting = False
            for pending in self._pending.values():
                pending.cancel()
        finally:
            try:
                try:
                    for settlement in self._session.close():
                        await self._settle(settlement)
                finally:
                    pool = getattr(self._session, 'video_pool', None)
                    if pool:
                        await self._tracker.run(pool.shutdown)
                    self._waiting = ()
                self._closed = True
            except BaseException as exc:
                error = error or exc
            error = error or RuntimeError('main session stopped')
            for pending in self._pending.values():
                if not pending.future.done():
                    pending.future.set_exception(error)
            self._pending.clear()

    def status(self):
        pool = getattr(self._session, 'video_pool', None)
        return dict(pending=len(self._pending), video_waiting=len(self._waiting), video_active=bool(pool and pool.active()),
                    advancing=self._advancing, completing=self._completing,
                    threads=self._tracker.snapshot(), accepting=self._accepting,
                    **({'window_usage': self.windows.costs()} if self.windows is not None else {}))

    async def stop(self, timeout):
        self._owner()
        self._accepting = False
        for pending in self._pending.values():
            pending.cancel()
        self._wake.set()
        done, _ = await asyncio.wait({self._driver}, timeout=timeout)
        return dict(clean=self._clean(), **self.status())
