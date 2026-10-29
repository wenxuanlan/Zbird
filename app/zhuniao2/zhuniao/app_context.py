"""Instance dependencies for the inbound turn only; trusted callbacks, not a sandbox.

legacy_context explicitly bridges the old single-process modules. Independent
contexts must supply instance-bound storage/advisor/plugins/mandate/gateway.
Other CRUD, maintenance and plugin implementations remain legacy-only.
"""
from dataclasses import dataclass
from types import MappingProxyType, SimpleNamespace
from . import execution


# 旧名称保留兼容；主人批准以运行时完整注册表为准。
# 工作区文件工具（workspace 模块的 WORKSPACE_TOOLS）只并入主人本人的批准，
# 见 _owner_approved——别的身份和 web-management 不因此增权。
OWNER_APPROVED_TOOLS = ('phone_control', 'desktop_screenshot', 'ncm_now', 'open_video', 'watch_video_segment')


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

    def _owner_approved(self, actor):
        """正常聊天里额外批准的 danger 工具：身份来自既有入口路由，不看正文自称。

        phone_control 给真实聊天身份；desktop_screenshot 只给主人。
        工作区文件工具同样只给主人本人（is_master 为真的真 QQ）。
        宿主命令三件套（执行/查询/取消）也只给主人本人，且只给聊天入口：
        命令直接执行；操作者身份来自可信聊天入口，不采信正文自称。
        主人本人批准当前完整注册表；新增 danger 插件也纳入，非主人边界不变。
        """
        who = str(actor or '')
        if who in ('', 'qq-anonymous', 'web-management'):
            return ()
        if not self.is_master(who):
            return ('phone_control',)
        from .tools import tool_snapshot
        return tuple(tool_snapshot() if self.legacy else self.grants)

    def permission(self, actor, where):
        inherited = execution.current()
        approved = self._owner_approved(actor)
        source = 'owner:chat-tool-policy' if approved else ''
        if self.legacy:
            return execution.service_context(actor, where, approved=approved, approval_source=source,
                budget=execution.ContinuousBudget(seconds=None, monotonic=self.clock.monotonic))
        if inherited is not None:
            # 继承当前上下文时只收窄：outermost 给的批准不能在这里被扩出来。
            return inherited.narrow(n for n,s in self.grants.items() if inherited.grants.get(n) is s)
        return execution.ExecutionContext(actor or 'qq-anonymous', where,
            {n:s for n,s in self.grants.items() if not s.danger or n in approved},
            budget=execution.ContinuousBudget(seconds=None, monotonic=self.clock.monotonic),
            approvals=frozenset(approved), approval_source=source)

    def think(self, text, **kwargs):
        from . import brain
        if self.legacy:
            return brain.think(text, **kwargs)
        return brain.think(text, dependencies=self.model, **kwargs)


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
