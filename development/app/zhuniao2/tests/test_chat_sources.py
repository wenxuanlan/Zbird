"""查阅契约：真实主会话、临时库、合成第三来源；无网关、服务或模型外发。"""
import asyncio

import pytest

from test_chat_windows import host, item, reply, wait_for
from test_daily_impressions_runtime import reply as tools_reply
from test_window_continuity import desk, drive, state, tool_context
from test_window_groups import SPEC, attach, desktop_row, finish, read, receive, sent
from zhuniao.chat_windows import ChatInbox, RecentViews, opened_records
from zhuniao.tools import call_spec

ROOM = "relay:room:a"
OTHER = "relay:room:b"


@pytest.fixture
def relay():
    from zhuniao.chat_sources import ChatSource, registered
    with registered(ChatSource("relay")):
        yield


@pytest.mark.parametrize("where", ["private:101", "group:52", "local:desktop", ROOM])
def test_one_default_before_and_after_restart(zb_db, relay, where):
    w, views = ChatInbox(), RecentViews()
    def add(stamp, body):
        if where == "local:desktop":
            desktop_row(w, stamp, body)
        else:
            receive(w, where, stamp, body)
    add(1, "FIRST_IN")
    add(2, "LAST_IN")
    sent(where, 3, "PAST_SEND")
    assert "LAST_IN" in read(w, views, where, limit=1)
    assert state() == [(0, 0, ""), (1, 0, "")]
    assert "FIRST_IN" in read(w, views, where, limit=1)
    sent(where, 4, "LATER_SEND")
    change = read(w, views, where, delta=True)
    assert "LATER_SEND" in change and "PAST_SEND" not in change and "LAST_IN" not in change
    w.settle([2], processed=True, delivery="confirmed")
    change = read(w, views, where, delta=True)
    assert "confirmed" in change and "LAST_IN" not in change and "LATER_SEND" not in change
    assert "没有新增" in read(w, views, where, limit=80)
    for options in ({}, {"delta": True}):
        page = read(ChatInbox(), RecentViews(), where, **options)
        assert "没有新增" in page and "LAST_IN" not in page and "LATER_SEND" not in page
    history = read(w, views, where, delta=False)
    assert "已读历史" in history and "FIRST_IN" in history and "PAST_SEND" in history
    assert state() == [(1, 0, ""), (1, 1, "confirmed")]


def test_third_source_on_wire_keeps_identical_new_rows_distinct(desk, relay):
    w = desk.windows
    receive(w, ROOM, 5, "SAME_BODY")
    receive(w, OTHER, 5, "UNOPENED")
    wires = []
    def model(messages, **kw):
        wires.append(str(messages))
        if len(wires) == 1:
            return tools_reply(calls=[("recent_chat", {"where": ROOM})])
        if len(wires) == 2:
            receive(w, ROOM, 6, "SAME_BODY")
            return tools_reply(calls=[("current_time", {})])
        if len(wires) == 3:
            return tools_reply(calls=[("recent_chat", {"where": ROOM, "limit": 50})])
        return reply(text="done")
    assert not drive(desk, model).error
    assert wires[1].count("SAME_BODY") == 1 and wires[2].count("SAME_BODY") == 2
    assert "同址新增" in wires[2] and "上次查阅" in wires[2]
    assert "没有新增" in wires[-1] and "SAME_BODY" not in wires[-1]
    assert "UNOPENED" not in str(wires) and "RAW_NOT_FOR_DISPLAY" not in str(wires)
    assert state() == [(1, 0, ""), (0, 0, ""), (1, 0, "")]


def test_third_channel_preview_full_read_and_recheck(zb_db, relay):
    w, views = ChatInbox(), RecentViews()
    partial = item(ROOM, 1, text="PREVIEW")
    partial["inc"]["has_attachments"] = True
    w.receive([partial])
    assert "预览" in read(w, views, ROOM) and state() == [(0, 0, "")]
    assert "PREVIEW" not in read(w, views, ROOM)
    w.act({"action": "read", "where": ROOM})
    assert views.recheck(w, ROOM)
    batch = w.claim(ROOM)
    scene = w.render(ROOM, batch)
    assert opened_records(ROOM, [1], scene)[0]["content"] == "PREVIEW"
    views.confirm_opened([scene], windows=w)
    w.seen([1])
    w.release()
    receive(w, ROOM, 9, "SECOND_MESSAGE")
    assert views.recheck(w, ROOM) and not views.recheck(w, OTHER)
    wire = []
    shown = views.attach(SPEC, w, wire, lambda _: True)
    assert "SECOND_MESSAGE" in str(wire)
    finish(w, views, shown, wire)
    assert not views.recheck(w, ROOM)
    assert state() == [(1, 0, "")]*2


def test_registered_adapter_through_real_filtered_loop(host):
    """声明来源即可经同一接收过滤、提醒与主会话读取，不能代投其他平台。"""
    from zhuniao.chat_sources import ChatSource
    from zhuniao.chat_windows import NOTICE
    from zhuniao.outbound_gate import OutboundGate
    from zhuniao.service.ingress import Ingress

    class Adapter:
        chat_source = ChatSource("relay")
        def start(self, *, runtime, gate, on_incoming):
            self.submit = on_incoming

    adapter = Adapter()
    ingress = Ingress(None, False, (adapter,))
    def model(ctx, messages, **kw):
        if len(host.requests) == 1:
            return tools_reply(calls=[("recent_chat", {"where": ROOM})])
        return reply(text="看过了。")
    host.model = model

    async def run():
        gate = OutboundGate("service")
        ingress.register_sources()
        try:
            host.turn.start(gate)
            ingress.start(runtime=host.turn.main_runtime, gate=gate, on_incoming=host.turn.submit,
                          on_qq_incoming=None, on_qq_request=None)
            event = dict(where=ROOM, uid="relay-user", text="RAW_REWRITE", 名字="Fixture",
                         是群=False, at_me=False, ts_ms=100, message_id="relay-one")
            assert adapter.submit(dict(event, where="private:101")) is None
            assert adapter.submit(event).accepted
            # 入站队列空闲不代表模型的第二次请求已返回，等查阅确认真正落库。
            await wait_for(lambda: len(host.requests) >= 2 and not host.turn.busy
                           and any(seen for seen, _, _ in state()))
            assert all(source == NOTICE for source, *_ in host.requests)
            wire = str(host.requests[-1][2])
            assert "RAW_REWRITE" not in wire and wire.count("CLEAN") == 1
            assert state() == [(1, 0, "")] and not host.turn.windows.notices()
        finally:
            await host.turn.stop()
            ingress.release_sources()
    asyncio.run(run())


def test_uninstalled_source_cannot_read_or_ack_a_pending_page(zb_db):
    from zhuniao.chat_sources import ChatSource, registered
    w, views = ChatInbox(), RecentViews()
    with registered(ChatSource("relay")):
        receive(w, ROOM, 10, "THIRD_ONLY")
        shown, request = attach(w, views, ROOM)
    finish(w, views, shown, request)
    assert not w.notices() and state() == [(0, 0, "")]
    assert ROOM not in w.act({"action": "list"})
    assert "THIRD_ONLY" not in read(w, views, "")
    for args in ({"where": ROOM}, {"where": ROOM, "delta": False}, {"where": "local:inbox"},
                 {"where": None}, {"where": "unregistered:x"}, {"where": 0}, {"where": "private:"}):
        res = call_spec(SPEC, args, context=tool_context())
        assert not res["ok"] and "THIRD_ONLY" not in str(res)
    with registered(ChatSource("relay")):
        assert "THIRD_ONLY" in read(w, views, ROOM)
