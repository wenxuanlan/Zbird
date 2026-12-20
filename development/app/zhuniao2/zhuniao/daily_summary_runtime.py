"""Explicit, one-generation daily producer binding. No I/O on import/install.

connection_scope lends an idle dedicated existing-DB connection and owns cleanup;
callbacks are trusted Python, never request/model supplied. Fixed approved range,
no discovery, DDL, retries, threads, default model or processing permission.
"""
from datetime import datetime
from threading import Lock
from zoneinfo import ZoneInfo

from .outbound_gate import GateClosed, current_operation
from .memory_privacy import trusted_target


class Runtime:
    def __init__(self, *, connection_scope, where_key, day, timezone, since_ms,
                 until_ms, ask_json, authorize_model):
        if any(not callable(cb) for cb in (connection_scope, ask_json, authorize_model)):
            raise TypeError('explicit trusted callbacks required')
        if trusted_target(where_key) is None:
            raise ValueError('explicit valid domain required')
        ZoneInfo(timezone)
        if (datetime.strptime(day, '%Y-%m-%d').strftime('%Y-%m-%d') != day
                or type(since_ms) is not int or type(until_ms) is not int
                or since_ms < 0 or until_ms <= since_ms):
            raise ValueError('explicit day/timezone/range required')
        self._scope = connection_scope
        self._where = where_key
        self._options = dict(day=day, timezone=timezone, since_ms=since_ms, until_ms=until_ms)
        self._ask, self._authorize = ask_json, authorize_model
        self._lock = Lock()
        self._running = self._closing = False
        self._gate = None

    def close_admission(self):
        with self._lock:
            self._closing = True

    def lifecycle_status(self):
        with self._lock:
            return dict(closing=self._closing, inflight=self._running)

    def _allowed(self, token):
        with self._lock:
            if self._closing or self._gate is None or token is None or token.gate is not self._gate:
                return False
            try:
                self._gate.check(token)
            except GateClosed:
                return False
            return self._gate.snapshot()['accepting'] is True

    def run(self):
        token = current_operation()
        if not self._allowed(token):
            return dict(ok=False, status='closed')
        with self._lock:
            if self._closing:
                return dict(ok=False, status='closed')
            if self._running:
                return dict(ok=False, status='busy')
            self._running = True
        try:
            from .study import summarize_daily
            def authorize(plan):
                return self._allowed(token) and self._authorize(plan) is True and self._allowed(token)
            def ask(prompt, **kwargs):
                if not self._allowed(token):
                    raise PermissionError('daily runtime operation closed')
                return self._ask(prompt, **kwargs)
            if not self._allowed(token):
                return dict(ok=False, status='closed')
            with self._scope() as connection:
                return summarize_daily(self._where, connection=connection, **self._options,
                                       ask_json=ask, authorize_model=authorize)
            raise RuntimeError('connection_scope suppressed an exception')
        finally:
            with self._lock:
                self._running = False


_lock = Lock()
_binding = None


def binding_state():
    with _lock:
        return 'bound' if _binding is not None else 'unbound'


def install(runtime, *, gate):
    global _binding
    if not isinstance(runtime, Runtime):
        raise TypeError('explicit daily Runtime required')
    with _lock, runtime._lock:
        if _binding is not None or runtime._gate is not None or runtime._closing:
            raise RuntimeError('daily runtime already bound or consumed')
        token = gate.new_operation()
        gate.revoke(token)
        runtime._gate = gate
        _binding = runtime


def unbind(runtime):
    global _binding
    with _lock, runtime._lock:
        if _binding is not runtime or runtime._running or not runtime._closing:
            return False
        _binding = None
        return True


def close_admission():
    with _lock:
        if _binding is not None:
            _binding.close_admission()


def delegate_if_bound():
    with _lock:
        runtime = _binding
    return runtime.run() if runtime is not None else None
