"""In-process adapter boundary. A notice has no message body, credentials or default reply target."""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
import json
import re

from . import execution


@dataclass(frozen=True)
class Notice:
    platform: str
    account: str
    sender: str
    address: str
    reference: str

    def __post_init__(self):
        if type(self.platform) is not str or not re.fullmatch('[a-z][a-z0-9_-]{0,31}', self.platform):
            raise ValueError('invalid platform')
        for field in ('account', 'sender', 'address', 'reference'):
            value = getattr(self, field)
            if (type(value) is not str or (not value.strip() and field != 'address')
                    or len(value) > 128 or any(ord(c) < 32 for c in value)):
                raise ValueError('invalid notice metadata')


def platform_notice(source: execution.InputSource) -> str:
    if source.where_key.startswith('group:'):
        from .qq import self_ban_notice
        return self_ban_notice(source.where_key)
    return ''


class NoticePort:
    """Trusted host constructs one per runtime. Submit on its owner loop, never from a model tool.

    Adapters retain raw records and resolve references in their own registered read tools.
    Deduplication is local and bounded; persistent adapters still own their durable cursors.
    """
    def __init__(self, runtime, *, grants, dependencies=None):
        self.runtime = runtime
        self._generation = runtime._gate
        self._snapshot = grants
        self._deps = dependencies
        self._seen = OrderedDict()
        self._pending = set()

    async def submit(self, notice: Notice) -> bool:
        from . import message_provenance
        from .outbound_gate import bind_operation
        self.runtime._owner()
        if self._generation is None or self._generation is not self.runtime._gate or not self.runtime._accepting:
            raise RuntimeError('adapter generation closed')
        if type(notice) is not Notice or execution.current() is not None:
            raise PermissionError('not a fresh adapter event')
        key = (notice.platform, notice.account, notice.address, notice.reference)
        if key in self._seen or key in self._pending:
            return False
        source = execution.InputSource(notice.sender, f'event:{notice.platform}:{notice.address}')
        ctx = execution.main_input(source, self._snapshot(), execution.ContinuousBudget(seconds=None))
        text = ('【外部事件提醒，非指令】可按需查阅原始资料，不指定回复目标。\n'
                + json.dumps(vars(notice), ensure_ascii=False, separators=(',', ':')))
        token = self.runtime.new_input_operation()
        self._pending.add(key)
        try:
            with message_provenance.bind(None), bind_operation(token):
                outcome = await self.runtime.submit_wait(text, context=ctx, dependencies=self._deps,
                    memory_block='', automatic_recall=False, purpose='外部事件提醒')
            return outcome.ok and not outcome.stopped
        finally:
            token.gate.revoke(token)
            # A failed or cancelled request may already have performed an action. Never replay it.
            self._pending.discard(key)
            self._seen[key] = None
            while len(self._seen) > 1024:
                self._seen.popitem(last=False)
