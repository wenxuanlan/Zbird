"""可选收件入口。只接受服务装配时显式交给本进程的适配器。"""
from __future__ import annotations

from typing import Any, Protocol


class Adapter(Protocol):
    """在主运行时已绑定后同步启动；两步异步回收共用服务的绝对截止时间。"""

    def start(self, *, runtime: Any, gate: Any) -> None: ...

    async def stop_receiving(self, *, deadline: float) -> dict[str, Any]: ...

    async def close_transports(self, *, deadline: float) -> dict[str, Any]: ...


class Ingress:
    """一次服务运行的入口。键同时用作停机任务名，重试只收集未完成项。"""

    def __init__(self, qq: Any, qq_enabled: bool, adapters: tuple[Adapter, ...]) -> None:
        self.qq = qq
        self.qq_enabled = qq is not None and qq_enabled
        self.adapters = tuple(adapters)
        self.receivers: dict[str, Any] = {}
        self.transports: dict[str, Any] = {}

    def preflight(self) -> None:
        qq = self.qq
        if qq is None:
            return
        if (qq.client() is not None or getattr(qq, '_close_task', None) is not None
                or getattr(qq, '_sync', None) is not None or getattr(qq, '_sync_users', 0)):
            raise RuntimeError('external plugins/QQ/schedule resources already exist')

        # 旧替身没有配置接口；显式注入时保持原来的启用语义。
        read = getattr(qq, 'get_config_safe', None)
        if self.qq_enabled and read is not None:
            self.qq_enabled = bool(read('qq_enabled', True))

    def claim_shared(self) -> None:
        # 插件和调度器可在开始收件前借用共享传输；禁收或启动失败仍须回收。
        if self.qq is not None:
            self.transports['transports'] = self.qq
            if self.qq_enabled:
                self.receivers['receive'] = self.qq

    def start(self, *, runtime: Any, gate: Any, on_qq_incoming: Any, on_qq_request: Any) -> None:
        if self.qq_enabled:
            self.qq.start(on_qq_incoming, gate=gate, on_request=on_qq_request)
        for index, adapter in enumerate(self.adapters):
            # 先登记再启动：部分启动也要回收，但不接管尚未尝试的适配器。
            self.receivers[f'receive:{index}'] = adapter
            self.transports[f'transports:{index}'] = adapter
            adapter.start(runtime=runtime, gate=gate)

    def submit_qq(self, turn_loop: Any, incoming: dict[str, Any]) -> Any:
        # 只有已启用的 QQ 传输回调可以签发出处；消息正文不能声明凭据。
        if not self.qq_enabled:
            return None
        from ..message_provenance import issue_qq
        return turn_loop.submit(incoming, _credential=issue_qq(incoming))
