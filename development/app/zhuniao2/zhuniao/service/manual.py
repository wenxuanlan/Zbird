"""Explicit manual route admission. No startup, config reads, or business imports.

Install route_class BEFORE registration and provide app.state.manual_owner.
HTTP cancellation revokes permission, never pretends a real thread has exited.
"""
from __future__ import annotations

import asyncio
import contextvars
import inspect
import math
import time
from dataclasses import dataclass, field
from functools import wraps
from typing import Any, Callable, Literal

from fastapi.routing import APIRoute
from starlette.requests import Request
from starlette.responses import JSONResponse

from ..inbound_runtime import ThreadTracker
from ..outbound_gate import OutboundGate, GateClosed, bind_operation, current_operation

Kind = Literal['business', 'control']
BUSINESS_ROUTES = frozenset({
    ('POST', '/api/tools/call'), ('POST', '/api/say'), ('POST', '/api/talk'),
    ('POST', '/api/zb/tool'), ('POST', '/api/zb/think'),
    ('POST', '/api/tasks/{tid}/run'), ('POST', '/api/zb/tasks/{tid}/{动作}'),
    ('POST', '/api/worker/tick'), ('POST', '/api/zb/tick'),
    ('POST', '/api/zb/owner/study'),
    ('GET', '/api/zb/groups'), ('POST', '/api/zb/groups/{group_id}'),
    ('POST', '/api/zb/groups/{group_id}/participation'),
    ('POST', '/api/zb/setup/owner'),
    ('POST', '/api/study'), ('POST', '/api/zb/study/now'), ('POST', '/api/zb/people/{uid}/study'),
    ('POST', '/api/zb/plan'), ('POST', '/api/test/llm'), ('GET', '/api/zb/models/test'),
    ('GET', '/api/health'), ('GET', '/api/zb/overview'), ('GET', '/api/zb/settings'),
    ('GET', '/api/zb/memory/recall'), ('POST', '/api/zb/embedding/reindex'),
    ('POST', '/api/zb/embedding/selftest'), ('POST', '/api/faces/collect'),
    ('POST', '/api/memory/tidy'), ('POST', '/api/zb/memory/tidy'),
    ('POST', '/api/zb/plugin-settings/{pid}'),
    ('POST', '/api/zb/image-loras/install'),
    ('POST', '/api/zb/helpers/活'), ('POST', '/api/zb/plugins/{pid}/{action}'),
    ('POST', '/api/zb/plugins/{pid}/{动作}'), ('GET', '/api/qq'),
    ('POST', '/api/zb/commissions/{cid}'),
    ('POST', '/api/zb/backup/zip/download'), ('POST', '/api/zb/backup/zip/inspect'),
    ('POST', '/api/zb/backup/zip/restore/{ident}'),
    ('GET', '/api/zb/system'), ('GET', '/api/zb/power'), ('GET', '/api/zb/helpers'),
    # 自由活动：状态只读也算管理入口（要过 token 与关闭期检查），start/stop 是管理动作
    ('GET', '/api/zb/free-activity/status'),
    ('POST', '/api/zb/free-activity/start'), ('POST', '/api/zb/free-activity/stop'),
    # 个人笔记的写入口（GET 只读）；{note_id} 是最终 path 里的真实参数名
    ('POST', '/api/zb/activity-notes'),
    ('PUT', '/api/zb/activity-notes/{note_id}'),
    ('DELETE', '/api/zb/activity-notes/{note_id}'),
    ('POST', '/api/zb/intentions'),
    ('POST', '/api/zb/observations'),
    ('POST', '/api/zb/skills'),
    ('POST', '/api/zb/skills/test'),
    ('POST', '/api/zb/method-guides'),
    ('GET', '/api/zb/browser'), ('POST', '/api/zb/browser/control'),
    ('POST', '/api/zb/browser/view'), ('POST', '/api/zb/browser/input'),
    ('GET', '/api/zb/spaces'), ('GET', '/api/zb/spaces/{space_id}'),
    ('POST', '/api/zb/spaces'), ('GET', '/api/zb/spaces/{space_id}/frame/{version}'),
    ('POST', '/api/zb/spaces/{space_id}/state'), ('GET', '/api/zb/spaces/{space_id}/backup'),
    ('POST', '/api/zb/spaces/restore'),
    # 日历/每周课表写入口；GET 纯读不登记。
    ('POST', '/api/zb/planner/events'),
    ('PUT', '/api/zb/planner/events/{item_id}'),
    ('DELETE', '/api/zb/planner/events/{item_id}'),
    ('POST', '/api/zb/planner/classes'),
    ('PUT', '/api/zb/planner/classes/{item_id}'),
    ('DELETE', '/api/zb/planner/classes/{item_id}'),
    # 工作现场管理入口：发/撤授权、建工作回合、请求停止（GET 纯读不登记）
    ('POST', '/api/zb/work-scene/authorization'),
    ('POST', '/api/zb/work-scene/authorization/{grant_id}/revoke'),
    ('POST', '/api/zb/work-scene/runs'),
    ('POST', '/api/zb/work-scene/runs/{run_id}/stop'),
    ('POST', '/api/zb/work-scene/context/clear'),
    # 上下文联想词只读目录和来源：仍需主人手动准入；源码端点不接收任意路径。
    ('GET', '/api/zb/work-scene/context-associations'),
    ('GET', '/api/zb/work-scene/context-associations/{association_id}/source'),
    ('GET', '/api/zb/work-scene/context-associations/{association_id}/source/download'),
    ('POST', '/api/zb/task-scene'),
    ('POST', '/api/zb/task-scene/{tid}/{action}'),
    # 模型方案：保存并应用 / 激活都会改全局 llm_* 配置，关停期拒绝写（GET 纯读不登记）
    ('POST', '/api/zb/models/profiles'),
    ('POST', '/api/zb/models/profiles/discover'),
    ('POST', '/api/zb/models/profiles/{profile_id}/activate'),
    ('DELETE', '/api/zb/models/profiles/{profile_id}'),
    # 本地私聊：读历史与读附件是纯读，但同样走 ManualRoute 的准入与关闭期检查；
    # 写消息/上传附件是业务动作（自己还会再验 header 口令）。
    ('GET', '/api/zb/private-chat'),
    ('POST', '/api/zb/private-chat/messages'),
    ('POST', '/api/zb/private-chat/attachments'),
    ('GET', '/api/zb/private-chat/attachments/{attachment_id}'),
})
CONTROL_ROUTES = frozenset({('POST', '/api/zb/power'), ('GET', '/api/zb/helpers/relay/restart')})


def classify(method: str, path: str) -> Kind | None:
    key = (method.upper(), path)
    if key in CONTROL_ROUTES:
        return 'control'
    return 'business' if key in BUSINESS_ROUTES else None


class AdmissionDenied(Exception):
    def __init__(self, status: str) -> None:
        self.status = status
        super().__init__(status)

    def response(self) -> JSONResponse:
        return JSONResponse({'ok': False, '为什么': '手动操作繁忙' if self.status == 'busy' else '服务正在停止',
                             'status': self.status}, status_code=503)


@dataclass(eq=False)
class _Entry:
    owner: ManualOwner
    kind: Kind
    token: Any
    tracker: ThreadTracker = field(init=False)
    task: asyncio.Task[Any] | None = None

    def __post_init__(self) -> None:
        self.tracker = ThreadTracker(self.revoke)

    def revoke(self) -> None:
        self.token.gate.revoke(self.token)


_entry: contextvars.ContextVar[_Entry | None] = contextvars.ContextVar('manual_entry', default=None)


def current_manual_owner() -> ManualOwner:
    entry = _entry.get()
    if entry is None:
        raise RuntimeError('manual owner binding required')
    return entry.owner


async def run_manual_sync(fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any:
    entry = _entry.get()
    if entry is None:
        raise RuntimeError('manual admission required before submitting work')
    return await entry.tracker.run(fn, *args, **kwargs)


class ManualOwner:
    """Single event-loop owner. Constructing does not start tasks or service gates."""
    def __init__(self, *, gate: Any, business_limit: int = 8, control_limit: int = 1) -> None:
        for value in (business_limit, control_limit):
            if type(value) is not int or not 1 <= value <= 4096:
                raise ValueError('manual capacities must be integers in [1, 4096]')
        self.gate = gate
        self.business_limit, self.control_limit = business_limit, control_limit
        self._loop: asyncio.AbstractEventLoop | None = None
        self._entries: set[_Entry] = set()
        self._closing = False
        self._controls_closed = False
        # Bound deny token also blocks bootstrap operation_scope, not merely permit().
        deny = OutboundGate('service')
        self._control_token = deny.new_operation()
        deny.close()

    def _check_owner(self) -> None:
        loop = asyncio.get_running_loop()
        if self._loop is None:
            self._loop = loop
        elif self._loop is not loop:
            raise RuntimeError('manual owner used from a different event loop')

    def snapshot(self) -> dict[str, Any]:
        self._check_owner()
        return dict(closing=self._closing, controls_closed=self._controls_closed,
                    business=sum(e.kind == 'business' for e in self._entries),
                    control=sum(e.kind == 'control' for e in self._entries),
                    threads=sum(e.tracker.snapshot() for e in self._entries))

    def begin_closing(self, *, close_controls: bool = False) -> None:
        self._check_owner()
        self._closing = True
        self._controls_closed |= close_controls

    def revoke(self, *, include_controls: bool = False) -> None:
        self._check_owner()
        for entry in self._entries:
            if include_controls or entry.kind == 'business':
                entry.revoke()

    def cancel(self, *, include_controls: bool = False) -> None:
        self._check_owner()
        for entry in tuple(self._entries):
            if include_controls or entry.kind == 'business':
                entry.revoke()
                if entry.task is not None:
                    entry.task.cancel()

    async def wait_idle(self, *, deadline: float) -> bool:
        self._check_owner()
        if type(deadline) not in (float, int) or not math.isfinite(deadline):
            raise ValueError('deadline must be finite monotonic absolute time')
        tasks = [e.task for e in self._entries if e.task is not None]
        if tasks:
            await asyncio.wait(tasks, timeout=max(0.0, deadline - time.monotonic()))
        # Done callback may still be queued; settle only genuinely completed tasks.
        for entry in tuple(self._entries):
            if entry.task is not None and entry.task.done():
                self._settle(entry)
        return not self._entries

    def _settle(self, entry: _Entry) -> None:
        if entry not in self._entries or entry.task is None or not entry.task.done():
            return
        if entry.tracker.snapshot():
            return  # Never release a real job, even on an ownership violation.
        entry.revoke()
        self._entries.remove(entry)
        if not entry.task.cancelled():
            entry.task.exception()  # Consume failures after an HTTP client leaves.

    async def run(self, kind: Kind, call: Callable[[], Any]) -> Any:
        if _entry.get() is not None or current_operation() is not None:
            raise RuntimeError('manual admission is an outer entry; nested admission is forbidden')
        self._check_owner()
        if kind not in ('business', 'control'):
            raise ValueError('unknown manual admission kind')
        if (kind == 'business' and self._closing) or (kind == 'control' and self._controls_closed):
            raise AdmissionDenied('stopping')
        limit = self.business_limit if kind == 'business' else self.control_limit
        if sum(e.kind == kind for e in self._entries) >= limit:
            raise AdmissionDenied('busy')
        try:
            token = self.gate.new_operation() if kind == 'business' else self._control_token
        except GateClosed:
            raise AdmissionDenied('stopping') from None
        entry = _Entry(self, kind, token)
        self._entries.add(entry)

        async def owned() -> Any:
            reset = _entry.set(entry)
            try:
                with bind_operation(token):
                    return await call()
            finally:
                _entry.reset(reset)

        try:
            # Control cannot inherit a request's business token, even pre-service.
            context = contextvars.Context() if kind == 'control' else contextvars.copy_context()
            entry.task = asyncio.create_task(owned(), context=context)
            entry.task.add_done_callback(lambda _: self._settle(entry))
        except BaseException:
            entry.revoke()
            self._entries.remove(entry)
            raise
        try:
            return await asyncio.shield(entry.task)
        except asyncio.CancelledError:
            entry.revoke()
            entry.task.cancel()
            raise


def _endpoint_wrapper(endpoint: Callable[..., Any]) -> Callable[..., Any]:
    # Unwrap only our wrapper, never arbitrary user decorators.
    original = getattr(endpoint, '_manual_original', endpoint)

    @wraps(original)
    async def wrapped(*args: Any, **kwargs: Any) -> Any:
        if inspect.iscoroutinefunction(original):
            return await original(*args, **kwargs)
        if _entry.get() is not None:
            return await run_manual_sync(original, *args, **kwargs)
        # Non-classified routes retain Starlette's ordinary sync execution semantics.
        from starlette.concurrency import run_in_threadpool
        return await run_in_threadpool(original, *args, **kwargs)

    wrapped.__signature__ = inspect.signature(original, eval_str=True)  # type: ignore[attr-defined]
    wrapped._manual_original = original  # type: ignore[attr-defined]
    return wrapped


class ManualRoute(APIRoute):
    """Reclassify at each APIRouter include using the final prefix-expanded path."""
    def __init__(self, path: str, endpoint: Callable[..., Any], **kwargs: Any) -> None:
        # include_router preserves this route type and re-evaluates the expanded path.
        original = getattr(endpoint, '_manual_original', endpoint)
        methods = kwargs.get('methods') or ['GET']
        selected = any(classify(method, path) is not None for method in methods)
        super().__init__(path, _endpoint_wrapper(original) if selected else original, **kwargs)

    def get_route_handler(self) -> Callable[..., Any]:
        original = super().get_route_handler()
        kinds = {method: classify(method, self.path) for method in self.methods}

        async def handler(request: Request) -> Any:
            kind = kinds.get(request.method)
            if kind is None:
                return await original(request)
            owner = getattr(request.app.state, 'manual_owner', None)
            if owner is None:
                return AdmissionDenied('stopping').response()
            try:
                return await owner.run(kind, lambda: original(request))
            except AdmissionDenied as exc:
                return exc.response()
        return handler
