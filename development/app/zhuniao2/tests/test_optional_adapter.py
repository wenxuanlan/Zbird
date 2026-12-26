"""平台可选：只驱动 ServiceOwner，所有外部入口、作业和存储均为替身。"""
import asyncio
from types import SimpleNamespace as NS

import pytest

from zhuniao import browser_profile, host_commands, main_runtime, message_provenance
from zhuniao.chat_sources import ChatSource, lookup, registered
from zhuniao.outbound_gate import OutboundGate
from zhuniao.service import lifecycle


@pytest.fixture
def local(monkeypatch):
    log = []
    runtime = NS(accepting=False)
    runtime.status = lambda: {"accepting": runtime.accepting}
    runtime._clean = lambda: not runtime.accepting

    def start(gate, settings):
        runtime.accepting = True
        log.append("loop.start")

    async def stop(*, deadline):
        runtime.accepting = False
        log.append("loop.stop")
        return {"clean": True}

    turn = NS(main_runtime=runtime, start=start, stop=stop,
              submit=lambda event, **kw: (event, kw),
              snapshot=lambda: dict(pending=0, running=0, threads=0, workers=0, tokens=0))
    plugins = NS(plugin_snapshot=lambda: [], load_all=lambda: log.append("plugins"))
    schedule = NS(alive=lambda: False, start_result=lambda **kw: {"ok": True},
                  stop_result=lambda **kw: {"ok": True})
    for module in (lifecycle.study_api, lifecycle.free_api, lifecycle.daily_api):
        monkeypatch.setattr(module, "binding_state", lambda: "unbound")
    monkeypatch.setattr(lifecycle, "_reserved", None)
    monkeypatch.setattr(main_runtime, "_current", None)
    monkeypatch.setattr(lifecycle, "start_service", lambda: OutboundGate("service"))
    monkeypatch.setattr(browser_profile, "manager", NS(open_admission=lambda: None,
                        close_admission=lambda: None, shutdown=lambda deadline: dict(ok=True, clean=True)))
    monkeypatch.setattr(host_commands, "snapshot", lambda: {})
    monkeypatch.setattr(host_commands, "open_admission", lambda: None)
    monkeypatch.setattr(host_commands, "close_admission", lambda: log.append("admission.closed"))
    monkeypatch.setattr(host_commands, "shutdown", lambda deadline: dict(ok=True, clean=True))

    def owner(**kw):
        return lifecycle.ServiceOwner(turn_loop=turn, plugins=plugins, schedule=schedule,
                                      init_schema=lambda: None, **kw)

    return NS(owner=owner, log=log, turn=turn, plugins=plugins, schedule=schedule)


class Adapter:
    def __init__(self, log):
        self.log = log
        self.clean = True

    def start(self, *, runtime, gate):
        assert runtime is main_runtime.current() and runtime.status()["accepting"]
        self.gate = gate
        self.log.append("adapter.start")

    async def stop_receiving(self, *, deadline):
        self.log.append("receive")
        return {"clean": True}

    async def close_transports(self, *, deadline):
        self.log.append("close")
        return {"clean": self.clean}


class ChatAdapter(Adapter):
    def __init__(self, log, source):
        super().__init__(log)
        self.chat_source = source

    def start(self, *, runtime, gate, on_incoming):
        super().start(runtime=runtime, gate=gate)
        self.incoming = on_incoming


class QQ(Adapter):
    def client(self):
        return None

    def start(self, on_incoming, *, gate, on_request):
        self.incoming, self.request = on_incoming, on_request
        self.log.append("qq.start")


EVENT = {"where": "private:123", "uid": "123", "text": "本地材料", "名字": "甲",
         "是群": False, "at_me": False, "ts_ms": 10, "message_id": "m1"}
RELAY = dict(EVENT, where="relay:123")


def test_chat_sources_registered_before_loop_and_callbacks_scoped_to_owner(local):
    relay = ChatSource("relay")
    other = ChatSource("other")
    other_event = dict(EVENT, where="other:123")
    start_loop = local.turn.start

    def start(gate, settings):
        assert lookup(RELAY["where"]) is relay
        assert lookup(other_event["where"]) is other
        start_loop(gate, settings)

    local.turn.start = start

    class Relay(ChatAdapter):
        def start(self, **kw):
            super().start(**kw)
            assert self.incoming(RELAY) is None  # STARTING

        async def stop_receiving(self, *, deadline):
            assert lookup(RELAY["where"]) is relay
            assert self.incoming(RELAY) is None  # CLOSING
            return await super().stop_receiving(deadline=deadline)

    async def case():
        first = Relay(local.log, relay)
        second = ChatAdapter(local.log, other)
        legacy = Adapter(local.log)  # 严格旧签名，不能收到 on_incoming。
        stale = None
        for _ in range(2):
            owner = local.owner(adapters=(first, legacy, second))
            await owner.start()
            try:
                assert legacy.gate is owner.gate
                assert first.incoming(RELAY) == (RELAY, {})
                assert second.incoming(other_event) == (other_event, {})
                for rejected in (None, "relay:123", {}, EVENT, dict(EVENT, where="group:123"),
                                 dict(EVENT, where="desktop"), dict(EVENT, where="desktop:local"), other_event):
                    assert first.incoming(rejected) is None
                assert second.incoming(RELAY) is None
                if stale is not None:
                    assert stale(RELAY) is None  # 同一来源对象重新注册也不能复活上代回调。
                stale = first.incoming
            finally:
                result = await owner.stop()
            assert result["clean"] and stale(RELAY) is None
            assert lookup(RELAY["where"]) is lookup(other_event["where"]) is None
    asyncio.run(case())


@pytest.mark.parametrize("conflict", ["relay", "other"], ids=["already-registered", "same-batch"])
def test_source_conflict_does_not_start_loop_or_release_foreign_source(local, conflict):
    async def case():
        foreign = ChatSource("relay")
        with registered(foreign):
            owner = local.owner(adapters=(ChatAdapter(local.log, ChatSource("other")),
                                          ChatAdapter(local.log, ChatSource(conflict))))
            with pytest.raises(ValueError):
                await owner.start()
            assert owner.phase == "CLEAN" and lifecycle._reserved is None
            assert "loop.start" not in local.log and "adapter.start" not in local.log
            assert lookup(RELAY["where"]) is foreign
            assert lookup("other:123") is None
    asyncio.run(case())


def test_source_start_failure_collects_partial_adapter_and_releases_sources(local):
    class Broken(ChatAdapter):
        def start(self, **kw):
            super().start(**kw)
            assert lookup(RELAY["where"]) is self.chat_source
            raise RuntimeError("partial chat start")

    async def case():
        broken = Broken(local.log, ChatSource("relay"))
        owner = local.owner(adapters=(broken, ChatAdapter(local.log, ChatSource("other"))))
        with pytest.raises(RuntimeError, match="partial chat start"):
            await owner.start()
        assert owner.phase == "CLEAN" and lifecycle._reserved is None
        assert local.log.count("receive") == local.log.count("close") == 1
        assert broken.incoming(RELAY) is None
        assert lookup(RELAY["where"]) is lookup("other:123") is None
    asyncio.run(case())


def test_chat_source_retained_but_callback_closed_while_service_nonclean(local):
    async def case():
        relay = ChatAdapter(local.log, ChatSource("relay"))
        pending = Adapter(local.log)
        pending.clean = False
        owner = local.owner(adapters=(relay, pending))
        await owner.start()
        try:
            assert not (await owner.stop())["clean"]
            assert owner.phase == "NONCLEAN" and lookup(RELAY["where"]) is relay.chat_source
            assert relay.incoming(RELAY) is None
        finally:
            pending.clean = True
            result = await owner.stop()
        assert result["clean"] and lookup(RELAY["where"]) is None
    asyncio.run(case())


def test_local_service_without_qq(local):
    async def case():
        owner = local.owner()
        await owner.start()
        try:
            assert owner.on_incoming(EVENT) == (EVENT, {})
            assert owner.on_qq_incoming(EVENT) is None
        finally:
            result = await owner.stop()
        assert result["clean"] and not result["remaining_transports"]
        assert owner.on_incoming(EVENT) is None
    asyncio.run(case())


@pytest.mark.parametrize("options, enabled", [({}, False), ({"qq": None}, True)])
def test_disabled_qq_app_starts_only_explicit_adapter(local, monkeypatch, options, enabled):
    from zhuniao import loop, qq, plugins, schedule, free_activity_runtime
    from zhuniao.service import app
    from zhuniao.tools import qq as qq_tools

    monkeypatch.setattr(app, "get_config", lambda: {"qq_enabled": enabled})
    monkeypatch.setattr(app, "init_schema", lambda: None)
    # Start from a fresh transport fixture, not an idle mock HTTP client cached by
    # another suite. Foreign transports are exercised separately below.
    monkeypatch.setattr(qq, "_sync", None)
    assert not qq._sync_users
    monkeypatch.setattr(loop, "Loop", lambda **kw: local.turn)
    monkeypatch.setattr(free_activity_runtime, "Runtime", lambda **kw: None)
    for module, fake in ((plugins, local.plugins), (schedule, local.schedule)):
        for name, value in vars(fake).items():
            monkeypatch.setattr(module, name, value)
    monkeypatch.setattr(qq, "start", lambda *a, **kw: pytest.fail("disabled QQ started"))
    monkeypatch.setattr(qq_tools, "_llbot", lambda *a: pytest.fail("disabled QQ queried"))
    monkeypatch.setattr(qq, "stop_receiving", Adapter([]).stop_receiving)
    monkeypatch.setattr(qq, "close_transports", Adapter([]).close_transports)
    adapter = Adapter(local.log)
    service = app.create_app(adapters=(adapter,), **options)

    async def case():
        owner = service.state.manual_owner
        await owner.start()
        try:
            assert adapter.gate is owner.gate
            assert owner.on_incoming(EVENT) == (EVENT, {})
            assert owner.on_qq_incoming(EVENT) is None
            wire = next(r.endpoint for r in service.routes if r.path == "/api/qq")
            assert (await wire())["QQ"]["在线"] is False
        finally:
            result = await owner.stop()
        assert result["clean"]
        assert local.log.index("plugins") < local.log.index("adapter.start")
        assert local.log.index("admission.closed") < local.log.index("receive") < local.log.index("close")
    asyncio.run(case())


def test_disabled_transport_skips_receive_but_collects_plugin_borrow(local):
    qq = QQ(local.log)
    qq.get_config_safe = lambda key, default: False if key == "qq_enabled" else default
    local.plugins.load_all = lambda: setattr(qq, "_sync", object())

    async def case():
        owner = local.owner(qq=qq)
        await owner.start()
        try:
            assert owner.on_qq_incoming(EVENT) is None
        finally:
            result = await owner.stop()
        assert result["clean"] and "close" in local.log
        assert "qq.start" not in local.log and "receive" not in local.log
    asyncio.run(case())


def test_failed_plugin_load_still_collects_shared_transport_before_qq_start(local):
    qq = QQ(local.log)

    def broken_load():
        qq._sync = object()
        raise RuntimeError("plugin failed")

    local.plugins.load_all = broken_load

    async def case():
        owner = local.owner(qq=qq)
        with pytest.raises(RuntimeError, match="plugin failed"):
            await owner.start()
        assert owner.phase == "CLEAN" and "qq.start" not in local.log
        assert local.log.index("receive") < local.log.index("close")
    asyncio.run(case())


def test_only_qq_callback_issues_credential_and_requests_stay_separate(local, monkeypatch):
    from zhuniao import request_notifications
    requests = []
    monkeypatch.setattr(request_notifications, "parse", requests.append)
    qq = QQ(local.log)

    async def case():
        owner = local.owner(qq=qq, adapters=(Adapter(local.log),))
        await owner.start()
        try:
            assert owner.on_incoming(EVENT) == (EVENT, {})
            _, kwargs = qq.incoming(EVENT)
            assert isinstance(kwargs["_credential"], message_provenance.Credential)
            qq.request({"post_type": "request"})
            assert requests == [{"post_type": "request"}]
        finally:
            result = await owner.stop()
        assert result["clean"] and local.log.count("close") == 2
        assert qq.incoming(EVENT) is None
        qq.request({})
        assert len(requests) == 1
    asyncio.run(case())


def test_foreign_qq_transport_not_adopted(local):
    qq = QQ(local.log)
    qq._sync = object()

    async def case():
        owner = local.owner(qq=qq)
        with pytest.raises(RuntimeError, match="external"):
            await owner.start()
        assert not local.log and lifecycle._reserved is None
    asyncio.run(case())


def test_start_failure_collects_partial_adapter_and_early_qq_transport(local):
    class Broken(Adapter):
        def start(self, **kw):
            raise RuntimeError("partial start")

    async def case():
        owner = local.owner(qq=QQ(local.log), adapters=(Broken(local.log), Adapter(local.log)))
        with pytest.raises(RuntimeError, match="partial start"):
            await owner.start()
        assert owner.phase == "CLEAN" and lifecycle._reserved is None
        assert local.log.count("receive") == local.log.count("close") == 2
        assert "adapter.start" not in local.log
    asyncio.run(case())


def test_unclean_adapter_retains_reservation_until_collected(local):
    async def case():
        adapter = Adapter(local.log)
        adapter.clean = False
        owner = local.owner(adapters=(adapter,))
        await owner.start()
        first = await owner.stop()
        assert not first["clean"] and first["remaining_transports"]
        assert lifecycle._reserved is owner
        adapter.clean = True
        assert (await owner.stop())["clean"] and lifecycle._reserved is None
    asyncio.run(case())
