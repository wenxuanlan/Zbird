"""Service-issued capabilities and process-local shared inference budget.

Trusted Python is not a sandbox. Never construct these objects from model fields.
main_input carries evidence. Only the main driver binds the acting principal.
Management and commissioned contexts retain independent live authorization.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from functools import wraps
import json
import math
from threading import Lock
import time
from types import MappingProxyType
from typing import Any, Callable, Mapping
import uuid

from . import work_grants


class BudgetExceeded(RuntimeError):
    def __init__(self, message: str, *, reason_code: str = ""):
        super().__init__(message)
        self.reason_code = reason_code


class Budget:
    # 默认独立预算保留 calls/tokens 硬上限；ContinuousBudget 只留 deadline/cancel。
    _hard_caps = True

    def __init__(self, calls: int = 24, tokens: int = 500_000, seconds: float | None = 300, *, monotonic=time.monotonic,
                 hard_deadline: float | None = None, on_resume: Callable[[float], None] | None = None):
        if type(calls) is not int or calls < 1 or type(tokens) is not int or tokens < 1:
            raise ValueError('positive integer calls/tokens required')
        if seconds is not None and (type(seconds) not in (int, float) or not math.isfinite(seconds) or seconds <= 0):
            raise ValueError('positive finite seconds or None required')
        if hard_deadline is not None and (type(hard_deadline) not in (int, float) or not math.isfinite(hard_deadline)):
            raise ValueError('finite hard_deadline or None required')
        self.hard_deadline = hard_deadline
        self._on_resume = on_resume
        self._suspend_depth = 0
        self._suspend_started: float | None = None
        self._suspended_seconds = 0.0
        self.calls_limit, self.tokens_limit = calls, tokens
        self.monotonic = monotonic
        self.deadline = None if seconds is None else monotonic() + seconds
        self.calls = self.tokens = 0
        self._pending: dict[object, int] = {}
        self._lock = Lock()
        self._cancelled = False

    def check(self) -> float:
        with self._lock:
            return self._remaining()

    def _remaining(self) -> float:
        now = self.monotonic()
        if self._cancelled:
            raise BudgetExceeded('execution cancelled or time budget exhausted', reason_code='cancelled')
        elapsed = 0.0 if self._suspend_started is None else max(0.0, now - self._suspend_started)
        remaining = math.inf if self.deadline is None else self.deadline + elapsed - now
        hard_left = math.inf if self.hard_deadline is None else self.hard_deadline - now
        if min(remaining, hard_left) <= 0:
            raise BudgetExceeded('execution cancelled or time budget exhausted', reason_code='deadline')
        return hard_left if self._suspend_depth else min(remaining, hard_left)

    @property
    def suspended_seconds(self) -> float:
        """Total excluded time, including the current unsettled outer suspension."""
        with self._lock:
            elapsed = 0.0 if self._suspend_started is None else max(0.0, self.monotonic() - self._suspend_started)
            return self._suspended_seconds + elapsed

    @contextmanager
    def suspend_deadline(self):
        """Exclude actual elapsed time from the relative deadline, never hard limits."""
        with self._lock:
            self._remaining()  # Never revive an expired or cancelled budget.
            if not self._suspend_depth:
                self._suspend_started = self.monotonic()
            self._suspend_depth += 1
        try:
            yield
        finally:
            elapsed = None
            with self._lock:
                self._suspend_depth -= 1
                if not self._suspend_depth:
                    elapsed = max(0.0, self.monotonic() - self._suspend_started)
                    self._suspend_started = None
                    self._suspended_seconds += elapsed
                    if self.deadline is not None:
                        self.deadline += elapsed
            # Never call runtime/DB code under the budget lock.
            if elapsed is not None and self._on_resume is not None:
                self._on_resume(elapsed)

    def cancel(self) -> None:
        with self._lock:
            self._cancelled = True

    def reserve(self, payload: dict[str, Any], output_tokens: int) -> object:
        if type(output_tokens) is not int or output_tokens < 1:
            raise ValueError('positive output token cap required')
        # ponytail: UTF-8 bytes + framing allowance bounds ordinary byte tokenizers,
        # not arbitrary provider accounting; use provider token counting for an exact billed cap.
        amount = len(json.dumps(payload, ensure_ascii=False).encode('utf-8')) + 1024 + output_tokens
        with self._lock:
            self._remaining()
            if self.calls >= self.calls_limit or self.tokens + amount > self.tokens_limit:
                raise BudgetExceeded('shared model call/token budget exhausted')
            ticket = object()
            self.calls += 1
            self.tokens += amount
            self._pending[ticket] = amount
            return ticket

    def settle(self, ticket: object, usage: Any = None) -> None:
        with self._lock:
            reserved = self._pending.pop(ticket)
            # Missing, partial, malformed or contradictory usage retains the full reserve.
            if isinstance(usage, dict):
                p, c, total = (usage.get(k) for k in ('prompt_tokens', 'completion_tokens', 'total_tokens'))
                if all(type(v) is int and v >= 0 for v in (p, c, total)) and total == p + c:
                    self.tokens += total - reserved
                    if total > reserved and self._hard_caps:
                        self._cancelled = True  # provider violated reservation assumption; no further calls


class ContinuousBudget(Budget):
    """只受 deadline/cancel 限制的预算；普通聊天显式 seconds=None，不设截止时间。

    工作任务和自由活动仍传各自有限时长；共享子调用继承原预算。
    calls/tokens 只作统计，settle 不因实际用量超出预留而取消。
    """

    _hard_caps = False

    def __init__(self, *, seconds: float | None, monotonic=time.monotonic,
                 hard_deadline: float | None = None, on_resume: Callable[[float], None] | None = None):
        super().__init__(seconds=seconds, monotonic=monotonic, hard_deadline=hard_deadline, on_resume=on_resume)

    def reserve(self, payload: dict[str, Any], output_tokens: int) -> object:
        if type(output_tokens) is not int or output_tokens < 1:
            raise ValueError('positive output token cap required')
        amount = len(json.dumps(payload, ensure_ascii=False).encode('utf-8')) + 1024 + output_tokens
        with self._lock:
            self._remaining()  # 到点或已取消：照样停
            ticket = object()
            self.calls += 1
            self.tokens += amount
            self._pending[ticket] = amount
            return ticket


@dataclass(frozen=True)
class InputSource:
    """Material provenance, never a capability, a recipient or the owner of a job."""
    actor: str
    where_key: str


OPEN_POLICY = 'open:tool-policy'


@dataclass(frozen=True)
class ExecutionContext:
    # Compatibility fields: tasks and receipts still need the original sender/address.
    actor: str
    where_key: str
    grants: Mapping[str, Any]
    budget: Budget = field(default_factory=Budget)
    approvals: frozenset[str] = frozenset()  # 兼容旧调用，不参与 permits 判定。
    approval_source: str = ''  # 工作授权路由仍使用此来源标识。
    depth: int = 0
    max_depth: int = 1  # 兼容旧构造参数，不限制递归深度。
    parent_id: str = ''
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    memory_scope: str = 'session'
    # 动态复核：静态 grants 通过后再问一次（例如工作授权是否已撤销/过期）。
    # 只做「放行/不放行」，任何异常都按不放行处理；narrow/child 会继承同一个 guard。
    permission_check: Callable[[str], bool] | None = None
    file_policy: work_grants.Selection = field(default_factory=work_grants.snapshot)
    delegation_root_id: str = ''  # 递归委派保留最初执行来源；parent_id 仍是直接上级。
    skill_origin: str = ''  # 同一窗口派生的不同委托/活动只共享方法，不共享运行材料。

    # 只由主驱动在普通决策内绑定；不从参数、历史或委派继承，不参与可序列化的作业记录。
    main_owner: object | None = field(default=None, repr=False, compare=False)
    # Explicit runtime boundary: no permission decision based on a human-readable purpose.
    entrusted: bool = False
    # Transport grouping only. Never a permission or credential.
    main_decision: bool = field(default=False, repr=False, compare=False)

    def __post_init__(self):
        if not self.actor or self.memory_scope not in ('session', 'none'):
            raise ValueError('actor and valid memory scope required')
        if type(self.depth) is not int or type(self.max_depth) is not int or self.depth < 0 or self.max_depth < 0:
            raise ValueError('invalid execution depth')
        object.__setattr__(self, 'grants', MappingProxyType(dict(self.grants)))
        object.__setattr__(self, 'approvals', frozenset(self.approvals))

    @property
    def source(self) -> InputSource:
        return InputSource(self.actor, self.where_key)

    def for_decision(self, owner: object, *, independent: bool = False) -> ExecutionContext:
        """Only the main driver supplies owner. Never infer it from the sender/address."""
        root = not (self.depth or self.parent_id or self.delegation_root_id)
        ordinary = (root and not self.entrusted and not independent and self.memory_scope == 'session'
                    and self.approval_source == OPEN_POLICY
                    and (not self.skill_origin or self.skill_origin.startswith('activity:')))
        return replace(self, main_owner=owner if ordinary else None, main_decision=root)

    def permits(self, spec: Any) -> bool:
        if self.grants.get(spec.name) is not spec:
            return False
        if spec.name in work_grants.FILE_TOOLS:
            try:
                work_grants.require(self.file_policy, write=spec.name in work_grants.WRITE_TOOLS)
            except PermissionError:
                return False
        guard = self.permission_check
        if guard is None:
            return True
        try:
            return bool(guard(spec.name))
        except Exception:  # noqa: BLE001 - guard 只能表达放行/不放行，炸了就是不放行
            return False

    def narrow(self, names) -> ExecutionContext:
        return replace(self, grants={n: s for n, s in self.grants.items() if n in names})

    def child(self, names) -> ExecutionContext:
        return self.delegated_child(names)

    def delegated_child(self, names) -> ExecutionContext:
        """子代理只继承父此刻仍放行的具名工具，保留真实身份与会话。

        收敛点（任何一条不满足都整次拒绝，绝不静默少给一个工具当成放宽）：
        - 每个名字现在就必须在父 grants 里且父 permits（含父的动态 guard）；
        - approvals 仅兼容旧调用；approval_source 原样继承供工作授权路由使用；
        - 动态 guard 每次调用重过父 grants 与父原 permission_check：撤销、到期、
          工作区换代都当场失效；
        - 共享预算、file_policy 照旧，memory_scope=none，不设递归权限深度上限。
        """
        self.budget.check()
        if isinstance(names, str):
            raise PermissionError('delegated tools must be an iterable of names')
        selected: dict[str, Any] = {}
        for name in names:
            if not isinstance(name, str):
                raise PermissionError('delegated tool names must be strings')
            spec = self.grants.get(name)
            if spec is None or spec.name != name or not self.permits(spec):
                raise PermissionError(f'delegated tool not granted: {name}')
            selected[name] = spec
        if not selected:
            raise PermissionError('delegated child needs at least one tool')
        def permission_check(name: Any) -> bool:
            # permits 内部已经重过父的动态 guard（异常不放行），这里只补「还在父 grants」。
            spec = self.grants.get(str(name))
            return spec is not None and self.permits(spec)

        approvals = frozenset(n for n in selected if n in self.approvals)
        return ExecutionContext(
            self.actor, self.where_key, MappingProxyType(selected), self.budget,
            approvals, self.approval_source,
            depth=self.depth + 1, max_depth=self.max_depth, parent_id=self.id,
            memory_scope='none', permission_check=permission_check,
            file_policy=self.file_policy,
            delegation_root_id=self.delegation_root_id or self.parent_id or self.id,
        )


def main_input(source: InputSource, grants: Mapping[str, Any], budget: Budget, *,
               skill_origin: str = '') -> ExecutionContext:
    """Adapters supply facts and a policy snapshot. No choice of tools based on provenance."""
    return ExecutionContext(source.actor, source.where_key, grants, budget,
                            approvals=frozenset(grants), approval_source=OPEN_POLICY,
                            skill_origin=skill_origin)


def job_owner(ctx: ExecutionContext | None) -> object | None:
    """Opaque, process-local identity. None means no shared claim (never compare two Nones)."""
    if (ctx is None or not ctx.main_decision or ctx.entrusted or ctx.depth or ctx.parent_id or ctx.delegation_root_id
            or ctx.memory_scope != 'session' or ctx.approval_source != OPEN_POLICY):
        return None
    return ctx.main_owner


_CURRENT: ContextVar[ExecutionContext | None] = ContextVar('execution_context', default=None)


_PRINCIPALS: dict[int, tuple[object, str]] = {}
_PRINCIPAL_LOCK = Lock()


def principal_label(context, *, register=False):
    """Storage correlation only. A label cannot reconstruct or install an owner."""
    owner = job_owner(context)
    if owner is None:
        return None
    with _PRINCIPAL_LOCK:
        entry = _PRINCIPALS.get(id(owner))
        if entry is None and register:
            entry = _PRINCIPALS[id(owner)] = (owner, uuid.uuid4().hex)
        return entry[1] if entry and entry[0] is owner else None


def release_principal(owner):
    with _PRINCIPAL_LOCK:
        _PRINCIPALS.pop(id(owner), None)


def executor_id(ctx: ExecutionContext | None) -> str:
    """A scoped worker can resume only its own jobs, not those of a sibling or parent."""
    if ctx and (ctx.entrusted or ctx.depth or ctx.parent_id or ctx.delegation_root_id):
        return ctx.id
    return ''


UNKNOWN_CODES = ('qq_result_unknown', 'phone_result_unknown', 'local_result_unknown', 'tool_result_unknown')


def unknown_result(raw) -> str:
    if not isinstance(raw, dict):
        return ''
    code = raw.get('error_code')
    if isinstance(code, str) and code in UNKNOWN_CODES:
        return code
    return 'tool_result_unknown' if raw.get('status') == 'unknown' else ''


def unknown_error(error: str) -> str:
    return next((code for code in UNKNOWN_CODES if code in (error or '')), '')


def current() -> ExecutionContext | None:
    return _CURRENT.get()


@contextmanager
def bind(context: ExecutionContext):
    token = _CURRENT.set(context)
    try:
        yield context
    finally:
        _CURRENT.reset(token)


_DESTINATION = ContextVar("explicit_send_destination", default=None)


@contextmanager
def bind_action(context, spec, args):
    """Only a dispatched send action can select a destination. Never retag the input."""
    destination = None
    if spec.name in {"send_message", "send_image", "send_file", "send_sticker", "send_voice"}:
        where = args.get("where")
        if type(where) is str and where:
            destination = (context, spec, where)
    token = _DESTINATION.set(destination)
    try:
        with bind(context):
            yield
    finally:
        _DESTINATION.reset(token)


def explicit_destination(where):
    item = _DESTINATION.get()
    ctx = current()
    if not item or item[0] is not ctx or item[2] != where or job_owner(ctx) is None:
        return False
    from .tools import TOOLS
    spec = item[1]
    ctx.budget.check()
    return TOOLS.get(spec.name) is spec and ctx.permits(spec)


def contextual(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        context = kwargs.get('context') or current() or readonly_context(kwargs.get('where_key', ''))
        kwargs['context'] = context
        with bind(context):
            return fn(*args, **kwargs)
    return wrapped


# Explicit legacy adapter: only the audited, non-private, non-mutating clock.
READONLY_COMPAT = frozenset({'current_time'})
#: 其中会改动文件的那些：任务提示词按它区分研究型与执行型，不新增任何权限。
DELEGATED_WRITE_TOOLS = frozenset(work_grants.WRITE_TOOLS)


def service_context(actor: str, where_key: str = '', *, names=None,
                    approved=(), approval_source: str = '', budget: Budget | None = None) -> ExecutionContext:
    from .tools import tool_snapshot
    snapshot = tool_snapshot()
    wanted = set(snapshot) if names is None else set(names)
    inherited = current()
    if inherited is not None:
        # Nested trusted helpers may narrow, never reset identity, approval or budget.
        return inherited.narrow(wanted)
    approvals = frozenset(approved)
    grants = {n: s for n, s in snapshot.items() if n in wanted}
    return ExecutionContext(actor, where_key, grants, budget or Budget(), approvals, approval_source)


def readonly_context(where_key: str = '') -> ExecutionContext:
    return service_context('legacy-readonly', where_key, names=READONLY_COMPAT)


def management_context(where_key: str = '', *, tool: str = '') -> ExecutionContext:
    # Called only by existing trusted management endpoints, not from request identity fields.
    from . import persona
    from .tools import tool_snapshot
    return service_context(str(persona.master_uid() or 'local-management'), where_key,
                           names={tool} if tool else None, approved={tool} if tool else tool_snapshot(),
                           approval_source='management:explicit-tool-action',
                           budget=ContinuousBudget(seconds=None))


def trusted_chat_owner() -> tuple[ExecutionContext, str]:
    from . import message_provenance
    ctx = current()
    cred = message_provenance.current.get()
    if ctx is None or type(cred) is not message_provenance.Credential:
        raise PermissionError('必须是本轮真实当前输入的原始消息')
    where, uid, _text, _name, _group, _at_me, _ts, message_id = cred.payload
    if ctx.actor != uid or ctx.where_key != where:
        raise PermissionError('本轮真实当前输入与执行身份不符')
    return ctx, str(message_id)


def chat_task_context(snapshot: ExecutionContext, current_policy: ExecutionContext, *, run_id: str,
                      owner: str, source_where: str, monotonic) -> ExecutionContext:
    if (snapshot.actor != owner or current_policy.actor != owner or
            snapshot.where_key != source_where or current_policy.where_key != source_where):
        raise PermissionError('聊天任务当前输入身份或会话已失效')
    return replace(current_policy, id=run_id, where_key=source_where, entrusted=True, main_owner=None,
                   budget=ContinuousBudget(seconds=None, monotonic=monotonic))


WORK_GRANT_PREFIX = 'owner:work-grant:'
"""工作授权预授权上下文的 approval_source 前缀，后缀是 grant id；模型工具按它分流。"""


def preauthorized_context(grant_id: str, *, owner: str, session_id: str,
                          budget: Budget | None = None) -> ExecutionContext:
    """把一份当时有效的 `/工作授权` 变成执行上下文（只给可信 helper 调用，模型构造不出来）。

    有效性按 grant.tools 逐个 require 判定；命令无需额外风险确认或文件权限档位。
    文件写操作仍复核权限档位签发时间。
    grants 只取已经注册的工具，一个都没有就拒绝。每次 permits 都重新查库，所以撤销、
    到期、身份不符、授权范围外都当场失效，narrow/child 继承同一道 guard 也绕不过去。
    授权只决定「允许启动这条命令」，不是 OS 沙箱，
    也不把 scope_note 当执行边界；到期/撤销只挡新的启动，不会自动杀掉已在跑的进程。
    """
    from . import work_authorization
    from .tools import tool_snapshot

    if not isinstance(grant_id, str) or not isinstance(owner, str) or not isinstance(session_id, str):
        raise PermissionError('授权校验不通过')
    record = work_authorization.get(grant_id)
    if record is None or record.get('owner') != owner or record.get('session_id') != session_id:
        raise PermissionError('授权校验不通过')
    policy = work_grants.snapshot()
    tools = tuple(record.get('tools') or ())
    if work_grants.WRITE_TOOLS.intersection(tools):
        issued = record.get('issued_ms')
        if type(issued) is not int or issued <= policy.selected_ms:
            raise PermissionError('旧工作授权不能继承新的权限档位，请在选定权限后重新签发')
    if not tools:
        raise PermissionError('授权没有列出任何工具')
    for name in tools:
        # 逐项 require：任一撤销/过期/范围外都整份作废，不做部分放行。
        work_authorization.require(grant_id, owner=owner, session_id=session_id, tool=name)
    snapshot = tool_snapshot()
    grants = {n: snapshot[n] for n in tools if n in snapshot}
    if not grants:
        raise PermissionError('授权里的工具都不在当前工具表里')
    approvals = frozenset(grants)

    def permission_check(name: Any) -> bool:
        try:
            work_authorization.require(grant_id, owner=owner, session_id=session_id, tool=str(name))
        except PermissionError:
            return False
        return True

    return ExecutionContext(owner, session_id, grants, budget or Budget(), approvals,
                            f'{WORK_GRANT_PREFIX}{grant_id}', permission_check=permission_check, file_policy=policy)
