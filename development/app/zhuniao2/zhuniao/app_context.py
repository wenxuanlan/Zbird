"""Instance dependencies for the inbound turn only; trusted callbacks, not a sandbox.

legacy_context explicitly bridges the old single-process modules. Independent
contexts must supply instance-bound storage/advisor/plugins/mandate/gateway.
Other CRUD, maintenance and plugin implementations remain legacy-only.
"""
from dataclasses import dataclass
from types import MappingProxyType, SimpleNamespace
from . import execution


@dataclass(frozen=True)
class Model:
    config: object
    request: object
    compose: object
    dispatch: object

    def chat(self, messages, **kwargs):
        # Injected transports use the same conservative reservation policy as llm.
        context = execution.current()
        ticket = context.budget.reserve({'messages': messages, **kwargs}, kwargs['max_tokens'])
        response = None
        try:
            response = self.request(messages, **kwargs)
            return response
        finally:
            context.budget.settle(ticket, response.get('usage') if isinstance(response, dict) else None)


@dataclass(frozen=True)
class AppContext:
    config: object
    clock: object
    storage: object
    advisor: object
    plugins: object
    mandate: object
    gateway: object
    model: object
    grants: object
    executor_factory: object
    is_master: object
    legacy: bool = False

    def __post_init__(self):
        for obj, names in ((self.clock, ('monotonic','sleep')), (self.storage, ('record_images','is_muted','add_turn')),
                           (self.advisor, ('plan','record_outgoing')), (self.plugins, ('run_on_incoming','run_on_command','run_on_outgoing')),
                           (self.mandate, ('parse_decision','decide','classify','place')),
                           (self.gateway, ('can_speak','report','wait','send'))):
            if any(not callable(getattr(obj, n, None)) for n in names):
                raise ValueError('incomplete turn dependencies')
        if not self.legacy and (self.model is None or not callable(self.model.chat)):
            raise ValueError('instance model required')
        object.__setattr__(self, 'grants', MappingProxyType(dict(self.grants)))

    def permission(self, actor, where):
        inherited = execution.current()
        grants = self.grants
        if self.legacy:
            from .tools import tool_snapshot
            grants = tool_snapshot()
        if inherited is not None:
            # 沿用 legacy 按名字、非 legacy 按 spec 身份收窄，保留身份、预算和生命周期。
            return inherited.narrow(grants if self.legacy else
                (n for n,s in grants.items() if inherited.grants.get(n) is s))
        return execution.ExecutionContext(actor or 'qq-anonymous', where, grants,
            budget=execution.ContinuousBudget(seconds=None, monotonic=self.clock.monotonic),
            approvals=frozenset(grants), approval_source='open:tool-policy')

    def think(self, text, **kwargs):
        from . import brain
        if self.legacy:
            return brain.think(text, **kwargs)
        return brain.think(text, dependencies=self.model, **kwargs)

    def think_steps(self, text, **kwargs):
        from . import brain
        if self.legacy:
            return brain.think_steps(text, **kwargs)
        return brain.think_steps(text, dependencies=self.model, **kwargs)


def legacy_context():
    """The only implicit/global assembly, retained for existing production callers."""
    import asyncio, time
    from . import advisor, plugins, mandate, memory, mutes, humanize, qq
    from .config import get_config
    from .tools import tool_snapshot
    from .inbound_runtime import ThreadTracker
    from .loop import persona_is_master
    class Config:
        def get(self, *args): return get_config().get(*args)
    async def send(where, text, *, executor, **kwargs):
        client=qq.client()
        return await client.send_text(where,text,**kwargs) if client is not None else await executor.run(qq.send_text_sync,where,text,**kwargs)
    return AppContext(Config(), SimpleNamespace(monotonic=time.monotonic,sleep=asyncio.sleep),
        SimpleNamespace(record_images=memory.record_images,is_muted=mutes.is_muted,add_turn=memory.add_turn),
        advisor,plugins,mandate,
        SimpleNamespace(can_speak=qq.can_speak,report=humanize.humanize_report,wait=humanize.send_wait_ms,send=send),
        None,tool_snapshot(),ThreadTracker,persona_is_master,True)
