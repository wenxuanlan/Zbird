"""Narrow QQ send admission. No configuration, I/O or task ownership.

Service callers MUST bind an operation at entry, before any waits/threads.
A closed generation is never reopened. C owns real thread lifetime/restart.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import threading
import time
from typing import Iterator, Literal


class GateClosed(RuntimeError):
    pass


@dataclass(eq=False)
class OperationToken:
    gate: OutboundGate
    _revoked: bool = False


class Permit:
    def __init__(self, gate: OutboundGate) -> None:
        self._gate = gate
        self._released = False

    def release(self) -> None:
        with self._gate._condition:
            if not self._released:
                self._released = True
                self._gate._inflight -= 1
                self._gate._condition.notify_all()

    def __enter__(self) -> Permit:
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()


class OutboundGate:
    def __init__(self, kind: Literal['service', 'standalone']) -> None:
        if kind not in ('service', 'standalone'):
            raise ValueError('invalid outbound gate kind')
        self.kind = kind
        self._condition = threading.Condition()
        self._accepting = True
        self._closed = False
        self._inflight = 0

    def new_operation(self) -> OperationToken:
        with self._condition:
            if not self._accepting or self._closed:
                raise GateClosed('outbound operations closed')
            return OperationToken(self)

    def stop_accepting(self) -> None:
        with self._condition:
            self._accepting = False

    def close(self) -> None:
        with self._condition:
            self._accepting = False
            self._closed = True
            self._condition.notify_all()

    def revoke(self, token: OperationToken) -> None:
        with self._condition:
            if token.gate is not self:
                raise ValueError('foreign operation')
            token._revoked = True

    def check(self, token: OperationToken) -> None:
        """Check binding without reserving network work."""
        with self._condition:
            if token.gate is not self or token._revoked or self._closed:
                raise GateClosed('outbound operation revoked or closed')

    def acquire(self, token: OperationToken) -> Permit:
        with self._condition:
            if token.gate is not self or token._revoked or self._closed:
                raise GateClosed('outbound operation revoked or closed')
            self._inflight += 1
            return Permit(self)

    def snapshot(self) -> dict[str, object]:
        with self._condition:
            return dict(kind=self.kind, accepting=self._accepting,
                        closed=self._closed, inflight=self._inflight)

    def wait_idle(self, deadline: float) -> bool:
        with self._condition:
            while self._inflight:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._condition.wait(remaining)
            return True


_current: ContextVar[OperationToken | None] = ContextVar('qq_operation', default=None)
_mode_lock = threading.Lock()
_bootstrap = OutboundGate('standalone')
_service: OutboundGate | None = None


def start_service() -> OutboundGate:
    """C must additionally prohibit restart while its real threads remain."""
    global _service
    with _mode_lock:
        if _service is not None:
            state = _service.snapshot()
            if not state['closed'] or state['inflight']:
                raise GateClosed('previous service generation has not settled')
        _bootstrap.close()
        _service = OutboundGate('service')
        return _service


def service_gate() -> OutboundGate | None:
    with _mode_lock:
        return _service


def current_operation() -> OperationToken | None:
    return _current.get()


@contextmanager
def bind_operation(token: OperationToken) -> Iterator[OperationToken]:
    existing = _current.get()
    if existing is not None and existing is not token:
        raise GateClosed('cannot replace a bound outbound operation')
    reset = _current.set(token)
    try:
        yield token
    finally:
        _current.reset(reset)


@contextmanager
def operation_scope() -> Iterator[OperationToken]:
    """Capture once for a whole retry/fallback. Never borrow a newer service."""
    token = _current.get()
    if token is None:
        with _mode_lock:
            if _service is not None:
                raise GateClosed('service operation binding required')
            token = _bootstrap.new_operation()
    with bind_operation(token):
        yield token


@contextmanager
def standalone_session() -> Iterator[OutboundGate]:
    if _current.get() is not None:
        raise GateClosed('bound operation cannot become standalone')
    gate = OutboundGate('standalone')
    try:
        with bind_operation(gate.new_operation()):
            yield gate
    finally:
        gate.close()


def permit() -> Permit:
    token = _current.get()
    if token is None:
        raise GateClosed('outbound operation binding required')
    return token.gate.acquire(token)
