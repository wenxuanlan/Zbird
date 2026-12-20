"""Inbound ownership helpers: no business imports, IO, or startup side effects."""
from __future__ import annotations

import asyncio
import contextvars
from dataclasses import dataclass
import math
import threading
from typing import Any, Callable

from .inbound_queue import InboundQueue


@dataclass(frozen=True, slots=True)
class Settings:
    """Engineering defaults; production configuration is owned by the service."""
    workers: int = 4
    pending_global: int = 256
    pending_per_chat: int = 32
    pending_bytes: int = 4 << 20
    item_bytes: int = 64 << 10
    command_reserve_global: int = 16
    command_reserve_per_chat: int = 4
    stop_timeout_s: float = 10.0

    def __post_init__(self) -> None:
        self.make_queue()  # Reuse the exact queue type/range/cross-field checks.
        value = self.stop_timeout_s
        if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= 300:
            raise ValueError('stop_timeout_s must be finite in [0, 300]')

    def make_queue(self) -> InboundQueue:
        return InboundQueue(**{name: getattr(self, name) for name in (
            'workers', 'pending_global', 'pending_per_chat', 'pending_bytes',
            'item_bytes', 'command_reserve_global', 'command_reserve_per_chat')})


class ThreadTracker:
    """One event-loop owner; cancellation never means the actual job stopped."""
    def __init__(self, on_cancel: Callable[[], None] | None = None) -> None:
        self._jobs: set[threading.Event] = set()
        self._on_cancel = on_cancel

    def _cancelled(self) -> None:
        if self._on_cancel is not None:
            self._on_cancel()

    def snapshot(self) -> int:
        return len(self._jobs)

    async def run(self, fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any:
        loop = asyncio.get_running_loop()
        ended = threading.Event()
        notified = asyncio.Event()
        context = contextvars.copy_context()
        self._jobs.add(ended)

        def invoke() -> Any:
            try:
                return context.run(fn, *args, **kwargs)
            finally:
                ended.set()
                loop.call_soon_threadsafe(notified.set)

        try:
            future = loop.run_in_executor(None, invoke)
        except BaseException:
            self._jobs.remove(ended)
            raise
        cancelled = False
        try:
            # Shield the executor bridge, and retain it until its result is consumed.
            while not ended.is_set():
                try:
                    await notified.wait()
                except asyncio.CancelledError:
                    cancelled = True
                    self._cancelled()
            while not future.done():
                try:
                    await asyncio.shield(future)
                except asyncio.CancelledError:
                    cancelled = True
                    self._cancelled()
                except BaseException:
                    break
            try:
                result = future.result()
            except BaseException:
                if cancelled:
                    raise asyncio.CancelledError from None
                raise
            if cancelled:
                raise asyncio.CancelledError
            return result
        finally:
            # Reached only after the actual wrapper tail, never bridge cancellation.
            self._jobs.remove(ended)
