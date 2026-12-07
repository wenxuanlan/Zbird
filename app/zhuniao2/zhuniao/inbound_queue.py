"""Stdlib-only synchronous inbound queue for ONE event-loop owner (Loop).

No IO, tasks, waiters, clocks or locks; NOT thread-safe. The integration owner creates
exactly ``workers`` workers and calls finish only after real work has stopped.
Pending admission budgets exclude active batches but include parked batches; parked
batches still count as running until finish (suspend never frees their identity/bytes).
A batch can hold up to pending_global items in one
running slot, so conservatively resident count <= pending_global * (workers + 1) and
encoded payload <= pending_bytes * (workers + 1) (the current owner is fully serial,
hence smaller in practice, but the queue itself is generic). This is a bound, not a
per-item guarantee: a batch occupies the same running capacity as any turn.
Command reserves protect counts, NOT bytes, and confer
no authorization. Every rejection and explicit pending cancellation is returned;
the integration owner must consume these results, including command notices.
"""
from __future__ import annotations

import logging

from collections import deque
from dataclasses import dataclass
import json
import math
from typing import Any


log = logging.getLogger(__name__)


class _Invalid(ValueError):
    pass


class _Oversize(ValueError):
    pass


def _freeze(value: Any, limit: int) -> bytes:
    """Encode exact JSON builtins, bounded during traversal; never call user hooks."""
    output = bytearray()
    ancestors: set[int] = set()

    def emit(data: bytes) -> None:
        if len(output) + len(data) > limit:
            raise _Oversize
        output.extend(data)

    def string(text: str) -> None:
        emit(b'"')
        for start in range(0, len(text), 1024):
            # ASCII escaping also handles lone surrogates deterministically.
            emit(json.dumps(text[start:start + 1024], ensure_ascii=True)[1:-1].encode('ascii'))
        emit(b'"')

    def visit(obj: Any, depth: int) -> None:
        if depth > 64:
            raise _Invalid('nesting exceeds 64')
        kind = type(obj)
        if obj is None:
            emit(b'null')
        elif kind is bool:
            emit(b'true' if obj else b'false')
        elif kind is str:
            string(obj)
        elif kind is int:
            if obj.bit_length() > limit * 4:
                raise _Oversize
            try:
                emit(str(obj).encode('ascii'))
            except ValueError as exc:
                raise _Invalid('integer encoding limit') from exc
        elif kind is float:
            if not math.isfinite(obj):
                raise _Invalid('non-finite number')
            emit(json.dumps(obj, allow_nan=False).encode('ascii'))
        elif kind in (dict, list):
            if id(obj) in ancestors:
                raise _Invalid('cycle')
            if len(obj) > limit:
                raise _Oversize
            ancestors.add(id(obj))
            try:
                if kind is dict:
                    if any(type(key) is not str for key in obj):
                        raise _Invalid('non-string key')
                    emit(b'{')
                    # Sorting is bounded by the item limit, not arbitrary input size.
                    for index, key in enumerate(sorted(obj)):
                        if index:
                            emit(b',')
                        string(key)
                        emit(b':')
                        visit(obj[key], depth + 1)
                    emit(b'}')
                else:
                    emit(b'[')
                    for index, child in enumerate(obj):
                        if index:
                            emit(b',')
                        visit(child, depth + 1)
                    emit(b']')
            finally:
                ancestors.remove(id(obj))
        else:
            raise _Invalid('not an exact JSON builtin')

    visit(value, 0)
    return bytes(output)


@dataclass(frozen=True, slots=True)
class Submission:
    accepted: bool
    reason: str
    message_id: str
    is_command: bool
    size_bytes: int = 0


@dataclass(frozen=True, slots=True, eq=False)
class Lease:
    """Identity capability. Copies/reconstructions cannot finish the original."""
    chat_key: str
    message_id: str
    is_command: bool
    encoded: bytes

    @property
    def payload(self) -> Any:
        """Return a fresh mutable decode, never the stored representation."""
        return json.loads(self.encoded)['payload']

    @property
    def size_bytes(self) -> int:
        return len(self.encoded)


@dataclass(frozen=True, slots=True)
class FinishResult:
    finished: bool
    reason: str


@dataclass(frozen=True, slots=True)
class Cancellation:
    chat_key: str
    message_id: str
    is_command: bool
    size_bytes: int
    reason: str = 'closed_pending_not_executed'


@dataclass(frozen=True, slots=True)
class CloseResult:
    already_closed: bool
    cancelled: tuple[Cancellation, ...]
    remaining_pending: int
    remaining_running: int


@dataclass(frozen=True, slots=True)
class Snapshot:
    accepting: bool
    pending: int
    pending_bytes: int
    running: int
    running_bytes: int
    chat_states: int
    ready_chats: int

    @property
    def busy(self) -> int:
        return self.pending + self.running


@dataclass(frozen=True, slots=True)
class ChatBacklog:
    """Read-only grouping of one chat's message ids; never carries payloads."""

    chat_key: str
    pending_ids: tuple[str, ...]
    running_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _Limits:
    workers: int
    pending_global: int
    pending_per_chat: int
    pending_bytes: int
    item_bytes: int
    command_reserve_global: int
    command_reserve_per_chat: int


class InboundQueue:
    def __init__(self, *, workers: int, pending_global: int,
                 pending_per_chat: int, pending_bytes: int, item_bytes: int,
                 command_reserve_global: int, command_reserve_per_chat: int) -> None:
        values = locals().copy()
        values.pop('self')
        maxima = dict(workers=4096, pending_global=1_000_000,
                      pending_per_chat=1_000_000, pending_bytes=1 << 30,
                      item_bytes=16 << 20, command_reserve_global=1_000_000,
                      command_reserve_per_chat=1_000_000)
        for name, value in values.items():
            minimum = 0 if name.startswith('command_reserve') else 1
            if type(value) is not int or not minimum <= value <= maxima[name]:
                raise ValueError(f'{name} must be an integer in [{minimum}, {maxima[name]}]')
        if command_reserve_global > pending_global or command_reserve_per_chat > pending_per_chat:
            raise ValueError('command reserve exceeds corresponding capacity')
        if item_bytes > pending_bytes:
            raise ValueError('item_bytes exceeds pending_bytes')
        self._limits = _Limits(**values)
        self._pending: dict[str, deque[Lease]] = {}
        self._ready: deque[str] = deque()
        self._active: dict[str, tuple[Lease, ...]] = {}
        self._parked: dict[Lease, tuple[Lease, ...]] = {}
        self._count = self._bytes = self._running_bytes = 0
        self._accepting = True

    def submit(self, chat_key: str, payload: Any, *, message_id: str,
               is_command: bool) -> Submission:
        # Metadata is explicit; classification is neither parsing nor permission.
        if type(chat_key) is not str or not chat_key or type(message_id) is not str or type(is_command) is not bool:
            raise ValueError('chat_key must be nonempty str, message_id str, is_command bool')
        def reject(reason: str, size: int = 0) -> Submission:
            return Submission(False, reason, message_id, is_command, size)
        if not self._accepting:
            return reject('closed')
        limits = self._limits
        try:
            encoded = _freeze(dict(chat_key=chat_key, message_id=message_id,
                                   is_command=is_command, payload=payload), limits.item_bytes)
        except _Oversize:
            return reject('item_bytes')
        except _Invalid:
            return reject('invalid_payload')
        size = len(encoded)
        global_cap = limits.pending_global - (0 if is_command else limits.command_reserve_global)
        chat_cap = limits.pending_per_chat - (0 if is_command else limits.command_reserve_per_chat)
        parked = [item for batch in self._parked.values() for item in batch]
        if self._count + len(parked) >= global_cap:
            return reject('pending_global', size)
        queue = self._pending.get(chat_key)
        if (len(queue) if queue else 0) + sum(item.chat_key == chat_key for item in parked) >= chat_cap:
            return reject('pending_per_chat', size)
        if self._bytes + sum(item.size_bytes for item in parked) + size > limits.pending_bytes:
            return reject('pending_bytes', size)
        if queue is None:
            queue = self._pending[chat_key] = deque()
            if chat_key not in self._active:
                self._ready.append(chat_key)
        queue.append(Lease(chat_key, message_id, is_command, encoded))
        self._count += 1
        self._bytes += size
        return Submission(True, 'accepted', message_id, is_command, size)

    def take(self) -> Lease | None:
        if len(self._active) >= self._limits.workers or not self._ready:
            return None
        chat = self._ready.popleft()
        queue = self._pending[chat]
        lease = queue.popleft()
        if not queue:
            del self._pending[chat]
        self._count -= 1
        self._bytes -= lease.size_bytes
        self._active[chat] = (lease,)
        self._running_bytes += lease.size_bytes
        return lease

    def take_batch(self, *, ready=None, compatible=None, limit=None, score=None) -> tuple[Lease, ...]:
        """一次领走同一会话的一批（默认单条）；ready/compatible 由调用方按业务判断。

        score(chat_key, frozen_pending) 可选，分数最高的 ready 会话先领取；同分保持原顺序。
        ready(chat_key, head_lease) 说这条会话现在能不能处理；
        compatible(first, next) 说下一条能不能并进首条这一批（每条都跟首条比，
        不做邻接链，避免不同来源被 Linked 进同一批）。
        """

        if any(fn is not None and not callable(fn) for fn in (ready, compatible, score)):
            raise ValueError('ready/compatible/score must be callable or None')
        if len(self._active) >= self._limits.workers or not self._ready:
            return ()
        candidates = []
        for candidate in tuple(self._ready):
            queue = self._pending.get(candidate)
            if not queue:
                self._ready.remove(candidate)
                continue
            if candidate in self._active:
                continue
            try:
                if ready is not None and not ready(candidate, queue[0]):
                    continue
                rank = score(candidate, tuple(queue)) if score is not None else 0
            except Exception:
                log.warning('ready/score 判断出错，跳过会话（%s）', candidate, exc_info=True)
                continue
            candidates.append((rank, candidate))
        if not candidates:
            return ()
        chat = max(candidates, key=lambda item: item[0])[1]
        queue = self._pending[chat]
        # Freeze the prefix before ownership changes; late arrivals stay pending.
        frozen = tuple(queue)
        count = len(frozen) if limit is None else max(1, min(len(frozen), limit(frozen)))
        self._ready.remove(chat)
        first = queue.popleft()
        batch = [first]
        self._count -= 1
        self._bytes -= first.size_bytes
        while queue and len(batch) < count:
            nxt = queue[0]
            try:
                merge = compatible is not None and bool(compatible(first, nxt))
            except Exception:  # noqa: BLE001 - 判断出错就按不能合并处理
                log.warning('compatible 判断出错，单独处理（%s）', chat, exc_info=True)
                merge = False
            if not merge:
                break
            queue.popleft()
            batch.append(nxt)
            self._count -= 1
            self._bytes -= nxt.size_bytes
        if not queue:
            del self._pending[chat]
        leases = tuple(batch)
        self._active[chat] = leases
        self._running_bytes += sum(item.size_bytes for item in leases)
        return leases

    def suspend(self, lease: Lease) -> FinishResult:
        """Park the exact active batch without ending its running ownership."""
        active = self._active.get(lease.chat_key) if type(lease) is Lease else None
        if not active or active[0] is not lease:
            return FinishResult(False, 'invalid_or_finished_lease')
        del self._active[lease.chat_key]
        self._parked[lease] = active
        if lease.chat_key in self._pending:
            self._ready.append(lease.chat_key)
        return FinishResult(True, 'suspended')

    def resume(self, lease: Lease) -> FinishResult:
        parked = self._parked.get(lease) if type(lease) is Lease else None
        if not parked:
            return FinishResult(False, 'invalid_or_finished_lease')
        if lease.chat_key in self._active or len(self._active) >= self._limits.workers:
            return FinishResult(False, 'active_slot_busy')
        del self._parked[lease]
        self._active[lease.chat_key] = parked
        if lease.chat_key in self._ready:
            self._ready.remove(lease.chat_key)
        return FinishResult(True, 'resumed')

    def finish(self, lease: Lease, *, outcome: str = 'completed') -> FinishResult:
        """Finish only the exact active or parked batch, after real work stops."""
        if outcome not in ('completed', 'failed', 'cancelled'):
            raise ValueError('unknown finish outcome')
        if type(lease) is not Lease:
            return FinishResult(False, 'invalid_or_finished_lease')
        active = self._active.get(lease.chat_key)
        if active and active[0] is lease:
            del self._active[lease.chat_key]
            if lease.chat_key in self._pending:
                self._ready.append(lease.chat_key)
        else:
            active = self._parked.pop(lease, None)
        if not active:
            return FinishResult(False, 'invalid_or_finished_lease')
        self._running_bytes -= sum(item.size_bytes for item in active)
        return FinishResult(True, outcome)

    def close(self, *, clear_pending: bool = False) -> CloseResult:
        """Reject new work; optionally audit/discard pending, never release running.

        Repeated calls may escalate drain to discard. Cancellation order is
        per-chat FIFO, not a promised global enqueue order. No retained audit log.
        """
        if type(clear_pending) is not bool:
            raise ValueError('clear_pending must be bool')
        already = not self._accepting
        self._accepting = False
        cancelled = ()
        if clear_pending:
            cancelled = tuple(Cancellation(item.chat_key, item.message_id,
                                          item.is_command, item.size_bytes)
                              for queue in self._pending.values() for item in queue)
            self._pending.clear()
            self._ready.clear()
            self._count = self._bytes = 0
        return CloseResult(already, cancelled, self._count, len(self._active) + len(self._parked))

    def snapshot(self) -> Snapshot:
        return Snapshot(self._accepting, self._count, self._bytes,
                        len(self._active) + len(self._parked), self._running_bytes,
                        len(self._pending.keys() | self._active.keys() | {item.chat_key for item in self._parked}), len(self._ready))

    def backlog(self) -> tuple[ChatBacklog, ...]:
        """Read-only per-chat view: ids and counts only, no payload/credential bytes.

        Same single-owner thread as every other call; O(pending + running) and it
        never mutates queue state, so an observer cannot affect delivery.
        """
        chats = []
        for chat_key in self._pending.keys() | self._active.keys() | {item.chat_key for item in self._parked}:
            queue = self._pending.get(chat_key)
            active = self._active.get(chat_key)
            chats.append(ChatBacklog(
                chat_key,
                tuple(item.message_id for item in queue) if queue else (),
                tuple(item.message_id for batch in ((active,) if active else ()) for item in batch)
                + tuple(item.message_id for batch in self._parked.values() for item in batch if item.chat_key == chat_key)))
        return tuple(chats)
