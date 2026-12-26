"""Process-reserved service lifecycle. No business imports or I/O at import time.

Plugin-created threads and external power/DSH processes are not managed jobs.
NONCLEAN retains this owner; only a later successful stop collection releases it.
"""
from __future__ import annotations

import asyncio
import contextvars
import threading
import time
from functools import partial
from typing import Any

from ..inbound_runtime import Settings, ThreadTracker
from ..outbound_gate import bind_operation, start_service
from .. import study_runtime as study_api
from .. import daily_summary_runtime as daily_api
from .. import free_activity_runtime as free_api
from .. import main_runtime as main_api
from .ingress import Adapter, ChatAdapter, Ingress
from .manual import AdmissionDenied, ManualOwner, run_manual_sync

_reservation_lock = threading.Lock()
_reserved: ServiceOwner | None = None
# 同时在跑的通知任务上限（常量，不做配置）；超了只丢新申请，不排队堆积。
_REQUEST_LIMIT = 4


class ServiceOwner(ManualOwner):
    def __init__(self, *, turn_loop: Any, qq: Any = None, plugins: Any, schedule: Any,
                 init_schema: Any, settings: Settings | None = None,
                 study_runtime: Any = None, daily_summary_runtime: Any = None,
                 free_activity_runtime: Any = None, qq_enabled: bool = True,
                 adapters: tuple[Adapter | ChatAdapter, ...] = ()) -> None:
        super().__init__(gate=None)
        self.settings = settings if settings is not None else Settings()
        if type(self.settings) is not Settings:
            raise ValueError('settings must be Settings')
        if study_runtime is not None and not isinstance(study_runtime, study_api.Runtime):
            raise ValueError('study_runtime must be an explicit Runtime or None')
        self.study_runtime = study_runtime
        self._study_owned = False
        if daily_summary_runtime is not None and not isinstance(daily_summary_runtime, daily_api.Runtime):
            raise ValueError('daily_summary_runtime must be an explicit Runtime or None')
        self.daily_summary_runtime = daily_summary_runtime
        self._daily_owned = False
        if free_activity_runtime is not None and not isinstance(free_activity_runtime, free_api.Runtime):
            raise ValueError('free_activity_runtime must be an explicit Runtime or None')
        self.free_activity_runtime = free_activity_runtime
        self._free_activity_owned = False
        # 宿主命令：ServiceOwner 打开准入才允许「批准后真执行」；关闭准入先于其它入口。
        self._host_commands_owned = False
        self._browser = None
        self.turn_loop, self.qq = turn_loop, qq
        self.ingress = Ingress(qq, qq_enabled, adapters)
        self.plugins, self.schedule, self.init_schema = plugins, schedule, init_schema
        self.phase = 'NEW'
        self._closing = True
        self._controls_closed = True
        self._lifecycle_tracker = ThreadTracker()
        self._startup_task = None
        self._stop_task = None
        self._jobs: dict[str, asyncio.Task] = {}
        self._request_tasks: set[asyncio.Task[Any]] = set()
        self._deadline: float | None = None
        self._plugins_owned = self._schedule_owned = False
        self._loop_owned = False
        self._main_owned = False
        self.errors: dict[str, str] = {}

    def status(self) -> dict[str, Any]:
        return dict(phase=self.phase, manual=self.snapshot(), inbound=self.turn_loop.snapshot(),
                    main_owned=self._main_owned,
                    main_status=self.turn_loop.main_runtime.status(),
                    lifecycle_threads=self._lifecycle_tracker.snapshot(),
                    lifecycle_tasks=sum(not t.done() for t in self._jobs.values()),
                    startup_task=bool(self._startup_task and not self._startup_task.done()),
                    remaining_sends=self.gate.snapshot()['inflight'] if self.gate else 0,
                    daily_owned=self._daily_owned,
                    daily_status=(self.daily_summary_runtime.lifecycle_status() if self.daily_summary_runtime is not None else None),
                    study_owned=self._study_owned,
                    study_status=(self.study_runtime.lifecycle_status() if self.study_runtime is not None
                                  else None),
                    free_activity_owned=self._free_activity_owned,
                    free_activity_status=(self.free_activity_runtime.lifecycle_status()
                                          if self.free_activity_runtime is not None else None),
                    host_commands_owned=self._host_commands_owned,
                    host_commands_status=self._host_commands_status(),
                    browser_owned=self._browser is not None,
                    errors=dict(self.errors), deadline=self._deadline)

    @staticmethod
    def _host_commands_status() -> dict[str, Any] | None:
        """只读快照（活作业/待批），不取消任何作业；查不到就是 None，不让 status 抛。"""

        try:
            from .. import host_commands
            return host_commands.snapshot()
        except Exception:  # noqa: BLE001 - 状态查询失败不能挡住停机与观察
            return None

    async def start(self) -> None:
        global _reserved
        self._check_owner()
        with _reservation_lock:
            if _reserved is not None or self.phase != 'NEW':
                raise RuntimeError('service reservation occupied or owner already used')
            _reserved = self
            self.phase = 'STARTING'
        try:
            self._startup_task = asyncio.create_task(self._start(), context=contextvars.Context())
            await asyncio.shield(self._startup_task)
        except BaseException:
            if self._startup_task is not None:
                self._startup_task.cancel()
            await self.stop()
            raise

    async def _start(self) -> None:
        # Reject foreign resources BEFORE taking ownership or touching DB/gate.
        def preflight() -> None:
            if daily_api.binding_state() != 'unbound':
                raise RuntimeError('daily runtime binding conflicts with service owner')
            if self.daily_summary_runtime is not None:
                state = self.daily_summary_runtime.lifecycle_status()
                if state['closing'] or self.daily_summary_runtime._gate is not None:
                    raise RuntimeError('daily runtime already consumed')
            binding = study_api.binding_state()
            if binding == 'bound' or (binding == 'closed' and self.study_runtime is None):
                raise RuntimeError('study runtime binding conflicts with service owner')
            if free_api.binding_state() != 'unbound':
                raise RuntimeError('free activity runtime binding conflicts with service owner')
            if self.free_activity_runtime is not None:
                state = self.free_activity_runtime.lifecycle_status()
                if state['closing'] or self.free_activity_runtime._gate is not None:
                    raise RuntimeError('free activity runtime already consumed')
            if self.plugins.plugin_snapshot() or self.schedule.alive():
                raise RuntimeError('external plugins/QQ/schedule resources already exist')
            self.ingress.preflight()
            # 已有活作业/待批提案：未知归属，绝不替别人收尾，直接拒绝启动（fail-closed）。
            from .. import host_commands
            host_state = host_commands.snapshot()
            if host_state.get('jobs') or host_state.get('pending'):
                raise RuntimeError('host command jobs already live before service owner')
        await self._lifecycle_tracker.run(preflight)
        self.ingress.register_sources()
        from .. import host_commands
        host_commands.open_admission()  # 还有未清理旧作业会抛错：宁可不启动
        self._host_commands_owned = True
        from ..browser_profile import manager
        manager.open_admission()
        self._browser = manager
        self.gate = start_service()
        self.ingress.claim_shared()
        await self._lifecycle_tracker.run(self.init_schema)
        if self.study_runtime is None:
            if study_api.binding_state() != 'unbound':
                raise RuntimeError('study runtime binding changed during startup')
        else:
            study_api.install(self.study_runtime)
            self._study_owned = True
        if self.daily_summary_runtime is not None:
            daily_api.install(self.daily_summary_runtime, gate=self.gate)
            self._daily_owned = True
        elif daily_api.binding_state() != 'unbound':
            raise RuntimeError('daily runtime binding changed during startup')
        self._loop_owned = True  # includes partially created workers
        self.turn_loop.start(self.gate, self.settings)
        main_api.install(self.turn_loop.main_runtime)
        self._main_owned = True
        if self.free_activity_runtime is not None:
            # 时钟归 ServiceOwner 管：装了才走，没装（默认）行为与以前完全一致。
            free_api.install(self.free_activity_runtime, gate=self.gate)
            self._free_activity_owned = True
            await self.free_activity_runtime.start()
        self._plugins_owned = True  # includes partially loaded plugins
        token = self.gate.new_operation()
        try:
            with bind_operation(token):
                await self._lifecycle_tracker.run(self.plugins.load_all)
        finally:
            self.gate.revoke(token)
        self._schedule_owned = True
        got = await self._lifecycle_tracker.run(self.start_worker)
        if not got.get('ok'):
            raise RuntimeError('schedule startup failed: ' + str(got))
        self.ingress.start(runtime=self.turn_loop.main_runtime, gate=self.gate,
                           on_incoming=self.on_incoming,
                           on_qq_incoming=self.on_qq_incoming, on_qq_request=self.on_qq_request)
        if self.phase != 'STARTING':
            raise RuntimeError('startup interrupted by shutdown')
        self.phase = 'RUNNING'
        self._closing = False
        self._controls_closed = False

    def on_qq_incoming(self, incoming: dict[str, Any]) -> Any:
        if self.phase == 'RUNNING':
            return self.ingress.submit_qq(self.turn_loop, incoming)
        return None

    def on_incoming(self, incoming: dict[str, Any]) -> Any:
        if self.phase == 'RUNNING':
            return self.turn_loop.submit(incoming)
        return None

    def on_qq_request(self, event: dict[str, Any]) -> None:
        """QQ 申请（好友/群）的唯一入口：准入、解析、派一个干净任务。

        WS 收件的上下文里带着传输 token，这里一律不继承：真正的模型调用和发送
        都走 run('business', ...) + run_manual_sync，进现有 gate 与线程追踪。
        解析失败、非 RUNNING、并发已满都静默丢弃（前者不是申请，后两者只留日志）。
        """
        if self.phase != 'RUNNING' or not self.ingress.qq_enabled:
            return
        from .. import request_notifications as request_api
        request = request_api.parse(event)
        if request is None:
            return
        if len(self._request_tasks) >= _REQUEST_LIMIT:
            self._request_log().warning('申请通知排队已满（%s）', 'request_queue_full')
            return
        task = asyncio.create_task(self._run_request(request), context=contextvars.Context(),
                                   name='zhuniao-qq-request')
        self._request_tasks.add(task)
        task.add_done_callback(self._settle_request)

    async def _run_request(self, request: Any) -> None:
        from .. import request_notifications as request_api

        async def call() -> Any:
            return await run_manual_sync(request_api.notify, request)

        try:
            await self.run('business', call)
        except AdmissionDenied as exc:
            self._request_log().warning('申请通知未发（%s）', 'request_admission_' + str(exc.status))

    def _settle_request(self, task: asyncio.Task[Any]) -> None:
        self._request_tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            self._request_log().warning('申请通知任务异常（%s）', type(exc).__name__)

    async def _drain_requests(self, deadline: float) -> dict[str, Any]:
        """关服务时撤掉通知任务。真实线程由 ManualOwner 追踪，没结束就不算 clean。"""
        tasks = tuple(self._request_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.wait(tasks, timeout=max(0.0, deadline - time.monotonic()))
        for task in tuple(self._request_tasks):
            if task.done():
                self._settle_request(task)
        return dict(clean=not self._request_tasks)

    @staticmethod
    def _request_log() -> Any:
        from ..logx import get_logger
        return get_logger('service.lifecycle')

    def start_worker(self) -> dict[str, Any]:
        """The ONLY clean-context escape: a fixed schedule start, never arbitrary code."""
        if self.phase not in ('STARTING', 'RUNNING') or self.gate is None:
            return dict(ok=False, status='stopping', text='服务正在停止，未启动署理')
        return contextvars.Context().run(self.schedule.start_result, gate=self.gate)

    def stop_worker(self, *, deadline: float) -> dict[str, Any]:
        return self.schedule.stop_result(deadline=deadline)

    async def _job(self, name: str, call: Any) -> Any:
        task = self._jobs.get(name)
        if task is None:
            task = asyncio.create_task(call(), context=contextvars.Context())
            self._jobs[name] = task
        if not task.done():
            await asyncio.wait({task}, timeout=max(0.0, self._deadline - time.monotonic()))
        if not task.done():
            return None
        try:
            result = task.result()
        except BaseException as exc:
            self.errors[name] = repr(exc)
            return None
        del self._jobs[name]
        self.errors.pop(name, None)
        return result

    async def stop(self) -> dict[str, Any]:
        self._check_owner()
        if self.phase in ('NEW', 'CLEAN'):
            return dict(clean=True, **self.status())
        if self._stop_task is None or self._stop_task.done():
            if self._deadline is None:
                self._deadline = time.monotonic() + self.settings.stop_timeout_s
            self._stop_task = asyncio.create_task(self._stop(), context=contextvars.Context())
        return await asyncio.shield(self._stop_task)

    async def _stop(self) -> dict[str, Any]:
        global _reserved
        self.phase = 'CLOSING'
        host_api = None
        if self._host_commands_owned:
            # 最先关执行准入：之后任何进来的批准都只会作废，不会真起进程。
            from .. import host_commands as host_api
            host_api.close_admission()
        if self._browser is not None:
            self._browser.close_admission()
        if self._daily_owned:
            self.daily_summary_runtime.close_admission()
        if self._study_owned and self.study_runtime is not None:
            self.study_runtime.close_admission()
        if self._free_activity_owned and self.free_activity_runtime is not None:
            self.free_activity_runtime.close_admission()
        self.begin_closing(close_controls=True)
        if self.gate is not None:
            self.gate.stop_accepting()
        if self._startup_task is not None and not self._startup_task.done():
            self._startup_task.cancel()
            await asyncio.wait({self._startup_task}, timeout=max(0.0, self._deadline - time.monotonic()))
        startup_live = self._startup_task is not None and not self._startup_task.done()
        if self._startup_task is not None and self._startup_task.done() and not self._startup_task.cancelled():
            self._startup_task.exception()
        # Start independent drains together; every wrapper is retained, never wait_for-cancelled.
        receivers = self.ingress.receivers
        calls = {key: partial(adapter.stop_receiving, deadline=self._deadline)
                 for key, adapter in receivers.items()}
        if self._loop_owned:
            calls['inbound'] = lambda: self.turn_loop.stop(deadline=self._deadline)
        if self._schedule_owned:
            calls['schedule'] = lambda: self._lifecycle_tracker.run(self.stop_worker, deadline=self._deadline)
        if self._free_activity_owned and self.free_activity_runtime is not None:
            # 先撤销再取消，真实线程结束才算 clean；关服务不额外收尾、不发通知。
            calls['free_activity'] = lambda: self.free_activity_runtime.stop(deadline=self._deadline)
        calls['requests'] = lambda: self._drain_requests(self._deadline)
        if self._host_commands_owned and host_api is not None:
            # 与其它入口平行回收：终止进程组、等真实归零；clean 才交还所有权。
            calls['host_commands'] = lambda: self._lifecycle_tracker.run(
                host_api.shutdown, self._deadline)
        if self._browser is not None:
            calls['browser'] = lambda: self._lifecycle_tracker.run(
                self._browser.shutdown, self._deadline)
        calls['manual'] = lambda: self.wait_idle(deadline=self._deadline)
        results = dict(zip(calls, await asyncio.gather(*(self._job(k, v) for k, v in calls.items()))))
        for key in tuple(receivers):
            if results[key] and results[key].get('clean'):
                del receivers[key]
        host_result = results.get('host_commands') or {}
        # ok+clean 双真才算真收尾：畸形回执（缺 clean、ok 真但 clean 假）一律保留所有权。
        if host_result.get('ok') is True and host_result.get('clean') is True:
            self._host_commands_owned = False
        browser_result = results.get('browser') or {}
        if browser_result.get('ok') is True and browser_result.get('clean') is True:
            self._browser = None
        if results.get('free_activity') and results['free_activity'].get('clean'):
            if free_api.unbind(self.free_activity_runtime):
                self._free_activity_owned = False
        if (results.get('schedule') and results['schedule'].get('ok')
                and not self.snapshot()['control'] and not startup_live):
            self._schedule_owned = False
        if results.get('inbound') and results['inbound'].get('clean'):
            self._loop_owned = False
            if self._main_owned and main_api.unbind(self.turn_loop.main_runtime):
                self._main_owned = False
        if self.gate is not None:
            self.gate.close()
        self.cancel(include_controls=True)
        study_state = self.study_runtime.lifecycle_status() if self._study_owned else None
        if self._study_owned and self.study_runtime is not None and study_state is not None:
            if not study_state['inflight'] and study_api.unbind(self.study_runtime):
                self._study_owned = False
                study_state = None
        if self._daily_owned and daily_api.unbind(self.daily_summary_runtime):
            self._daily_owned = False
        manual = self.snapshot()
        inbound = self.turn_loop.snapshot()
        users_live = (startup_live or (self.gate is not None and self.gate.snapshot()['inflight'])
                      or manual['business'] or manual['control'] or manual['threads']
                      or any(inbound[k] for k in ('pending', 'running', 'threads', 'workers', 'tokens'))
                      or self._lifecycle_tracker.snapshot()
                      or receivers
                      or (self._schedule_owned and not bool(results.get('schedule')
                          and results['schedule'].get('ok')))
                      or any(not t.done() for t in self._jobs.values())
                      or self._request_tasks
                      or self._study_owned or self._daily_owned or self._free_activity_owned
                      or self._host_commands_owned or self._browser is not None or self._main_owned)
        transports = self.ingress.transports
        closed = await asyncio.gather(*(
            self._job(key, partial(adapter.close_transports, deadline=self._deadline))
            for key, adapter in transports.items()))
        for key, result in zip(tuple(transports), closed):
            if result and result.get('clean'):
                del transports[key]
        transports_clean = not transports
        plugins_live = self._plugins_owned
        if not users_live and self._plugins_owned:
            def unload() -> bool:
                # After reservation, supported plugin mutation is via owned manual routes.
                # Arbitrary external Python registry mutation is outside this contract.
                failures = []
                for handle in self.plugins.plugin_snapshot():
                    try:
                        self.plugins.unload(handle.id)
                    except Exception as exc:
                        failures.append(exc)
                if failures:
                    raise ExceptionGroup('plugin unload failures', failures)
                return not self.plugins.plugin_snapshot()
            result = await self._job('plugins', lambda: self._lifecycle_tracker.run(unload))
            if result:
                self._plugins_owned = plugins_live = False
        clean = not (users_live or plugins_live or self.errors or self._jobs
                     or self._lifecycle_tracker.snapshot()
                     or (self.gate is not None and self.gate.snapshot()['inflight'])) and transports_clean
        self.phase = 'CLEAN' if clean else 'NONCLEAN'
        if clean:
            self.ingress.release_sources()
            with _reservation_lock:
                if _reserved is self:
                    _reserved = None
        return dict(clean=clean, remaining_plugins=plugins_live,
                    remaining_transports=not transports_clean, **self.status())
