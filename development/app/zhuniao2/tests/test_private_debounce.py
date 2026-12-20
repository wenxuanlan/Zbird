"""私聊尾沿防抖（batch 只问一次模型）的离线测试。

假时钟（只替换 loop 模块里的 time 名字，不碰 asyncio 的时钟）、假网关、
假模型、临时 zb_db：不真睡 8 秒、不连 QQ、不调模型。
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace as NS

import pytest

from zhuniao import advisor, config as config_mod, db as db_mod, loop as loop_mod, message_provenance
from zhuniao.db import scalar
from zhuniao import brain, execution
from zhuniao.execution import ExecutionContext
from zhuniao.main_runtime import MainRuntime
from zhuniao.inbound_queue import InboundQueue
from zhuniao.inbound_runtime import Settings, ThreadTracker
from zhuniao.loop import Loop
from zhuniao.outbound_gate import OutboundGate
from zhuniao.textutil import now_ms

WHERE = "private:30003"
UID = "30003"
NAME = "主人"


def _inc(text: str, mid: str, *, where: str = WHERE, uid: str = UID, **extra) -> dict:
    return {
        "where": where, "uid": uid, "名字": NAME, "text": text,
        "是群": where.startswith("group:"), "at_me": False,
        "ts_ms": now_ms(), "message_id": mid, **extra,
    }


async def _noop(*_a, **_k):
    return None


def _batch_parts(ask):
    return [(json.loads(metadata)["index"], text)
            for metadata, text in (part.split("\n", 1) for part in ask.split("\n\n")[1:])]


def _qq_body(text, *, where=WHERE, mid):
    header = '【当前 QQ 消息元数据：message_id 是本会话的平台引用 ID，null 表示无可用引用】'
    line, metadata, body = text.split("\n", 2)
    assert line == header
    source = json.loads(metadata)
    assert isinstance(source, dict)
    assert source['where'] == where and source['message_id'] == mid
    return body


def _qq_batch(ask):
    return [(index, _qq_body(text, mid=str(index)))
            for index, text in _batch_parts(ask)]


class _Harness:
    def __init__(self, config=None, think=None, rewrite=None, block=None):
        self.asks: list[str] = []
        self.kwargs: list[dict] = []
        self.sent: list[tuple[str, str]] = []
        self.cred_in_think: list[object] = []
        self.turns: list[tuple] = []
        self._think = think or (lambda ask, **kw: NS(error="", reasoned_only=False, spoke=False, text="嗯",
                                                     calls=[], memory_reply=lambda: "记住了"))
        self._rewrite = rewrite
        self._block = block
        self.turn = None
        self.gate = None
        self.config = {"private_reply_debounce_s": 8.0}
        self.config.update(config or {})

    def think(self, ask, **kw):
        self.asks.append(ask)
        self.kwargs.append(kw)
        self.cred_in_think.append(message_provenance.current.get())
        if self._block is not None:
            self._block(ask)
        kw["on_messages_seen"](kw["scene_message_ids"])
        return self._think(ask, **kw)

    def run_on_incoming(self, msg):
        if self._rewrite is not None:
            return self._rewrite(msg)
        return msg

    def build(self, *, workers: bool = False):
        harness = self

        class _Gw:
            def can_speak(self, where_key):
                return True

            def report(self, text, *, is_group, mentioned):
                return {"parts": [{"text": text, "delay_ms": 0}]}

            def wait(self, where_key):
                return 0

            async def send(self, where_key, text, *, executor=None, reply_to="", detailed=False):
                harness.sent.append((text, reply_to))
                return {"ok": True, "status": "confirmed"}

        class Session:
            def __init__(self):
                self.pending = []
                self.sequence = 0

            def submit(self, text, *, context, event_id, bindings, **kwargs):
                self.sequence += 1
                identity = event_id or f'debounce-{self.sequence}'
                self.pending.append((identity, text, context, bindings, kwargs))
                return identity

            def advance(self):
                if not self.pending:
                    return brain.MainAdvance(idle=True)
                identity, text, context, bindings, kwargs = self.pending.pop(0)
                def run():
                    with execution.bind(context):
                        return harness.think(text, context=context, **kwargs)
                thought = bindings.run(run)
                return brain.MainAdvance(
                    output=brain.MainOutput(identity, thought) if thought.text and not thought.reasoned_only else None,
                    settled=[brain.MainSettlement(identity, thought)], idle=not self.pending)

            def close(self):
                result = [brain.MainSettlement(item[0], brain.Thought(stopped=True))
                          for item in self.pending]
                self.pending.clear()
                return result

        ctx = NS(
            legacy=True,
            config=self.config,
            permission=lambda actor, where: ExecutionContext(actor, where, {}),
            storage=NS(record_images=lambda *a: None, is_muted=lambda *a: False,
                       add_turn=lambda *a, **k: harness.turns.append(a)),
            plugins=NS(run_on_incoming=harness.run_on_incoming, run_on_outgoing=lambda *a: None,
                       run_on_command=lambda *a: None),
            is_master=lambda uid: False,
            advisor=advisor,
            mandate=NS(parse_decision=lambda text: None),
            gateway=_Gw(),
            clock=NS(sleep=_noop),
            executor_factory=lambda on_cancel=None: ThreadTracker(on_cancel),
        )
        self.turn = Loop(context=ctx)
        self.turn.main_runtime = MainRuntime(Session)
        self.gate = OutboundGate("service")
        if workers:  # 真实 start()：worker 自己到期、自己领批
            self.turn.start(self.gate)
        else:  # 只装队列，由测试直接驱动 _serve，避免 worker 抢同一批
            settings = Settings()
            self.turn._owner = asyncio.get_running_loop()
            self.turn._gate = self.gate
            self.turn._settings = settings
            self.turn._queue = settings.make_queue()
            self.turn._wake = asyncio.Event()
            self.turn.main_runtime.start(self.gate)
        return self

    def submit(self, inc):
        return self.turn.submit(inc, _credential=message_provenance.issue_qq(inc))


@asynccontextmanager
async def running(h, clock):
    """同一个事件循环里起、同一个循环里停，不跨 loop 收拾旧任务。"""
    try:
        yield h
    finally:
        await h.turn.stop(deadline=clock["now"] + 5)


@pytest.fixture()
def harness(zb_db, monkeypatch):
    clock = {"now": 1000.0}
    monkeypatch.setattr(loop_mod, "time", NS(monotonic=lambda: clock["now"]))
    conn = sqlite3.connect(db_mod.db_path())
    conn.execute("BEGIN")
    message_provenance.install_schema(conn)
    conn.commit()
    conn.close()

    def make(**kw):
        return _Harness(**kw).build(), clock

    return make


@pytest.fixture()
def harness_workers(zb_db, monkeypatch):
    clock = {"now": 1000.0}
    monkeypatch.setattr(loop_mod, "time", NS(monotonic=lambda: clock["now"]))
    conn = sqlite3.connect(db_mod.db_path())
    conn.execute("BEGIN")
    message_provenance.install_schema(conn)
    conn.commit()
    conn.close()

    def make(**kw):
        return _Harness(**kw).build(workers=True), clock

    return make


def _rows(where: str = WHERE) -> int:
    return int(scalar("SELECT COUNT(*) FROM messages WHERE where_key=? AND is_bot=0", (where,)) or 0)


def test_tail_edge_waits_eight_seconds_then_asks_once(harness):
    async def check():
        h, clock = harness()
        async with running(h, clock):
            assert h.submit(_inc("在吗", "1")).accepted
            clock["now"] += 7.99
            assert await h.turn._serve() is False
            assert not h.asks
            clock["now"] += 0.01
            assert await h.turn._serve() is True
            assert len(h.asks) == 1
            assert [_qq_body(h.asks[0], mid="1")] == ["在吗"]
            assert h.sent and h.sent[0][0] == "嗯"
            assert _rows() == 1

    asyncio.run(check())


def test_new_message_extends_window_and_merges_in_order(harness):
    async def check():
        h, clock = harness()
        async with running(h, clock):
            assert h.submit(_inc("第一句", "1")).accepted
            clock["now"] += 7
            assert h.submit(_inc("第二句", "2")).accepted
            clock["now"] += 7.99
            assert await h.turn._serve() is False
            assert not h.asks
            clock["now"] += 0.01
            assert await h.turn._serve() is True
            assert len(h.asks) == 1  # 只问一次模型
            ask = h.asks[0]
            assert _qq_batch(ask) == [(1, "第一句"), (2, "第二句")]
            # 历史仍按条：两条真人原文各一行，没有合成出来的新真人行
            assert _rows() == 2
            # 合并问句只进 turn（一条），不进 messages
            assert len(h.turns) == 1
            assert h.turns[0][2] == "第一句\n第二句"

    asyncio.run(check())


@pytest.mark.parametrize('incoming', [[('在吗', '1')], [('第一句', '1'), ('第二句', '2')]])
def test_normal_qq_model_request_has_no_poke_hint(harness, incoming):
    async def check():
        h, clock = harness()
        requests = []

        def model(messages, **kwargs):
            requests.append(messages)
            return {'choices': [{'message': {'content': '嗯'}}]}

        await h.turn.main_runtime.stop(0)
        h.turn.context.legacy = False
        h.turn.context.model = NS(
            config=config_mod.get_config(), chat=model,
            dispatch=lambda *a, **k: pytest.fail('Unexpected tool dispatch'),
            compose=lambda text, **kw: [{'role': 'system', 'content': '离线测试'},
                                        {'role': 'user', 'content': text}],
        )
        h.turn.main_runtime = MainRuntime()
        h.turn.main_runtime.start(h.gate)
        async with running(h, clock):
            for text, mid in incoming:
                assert h.submit(_inc(text, mid)).accepted
            clock['now'] += 8
            assert await h.turn._serve() is True
            assert len(requests) == 1
            user = '\n'.join(m['content'] for m in requests[0] if m['role'] == 'user')
            assert '戳' not in user
            assert user.count('【当前 QQ 消息元数据：') == len(incoming)
            for text, mid in incoming:
                assert text in user
                assert f'"message_id": "{mid}"' in user

    asyncio.run(check())


def test_two_private_chats_are_independent_and_group_waits_five_seconds(harness):
    async def check():
        h, clock = harness()
        async with running(h, clock):
            assert h.submit(_inc("私聊甲", "1")).accepted
            assert h.submit(_inc("私聊乙", "2", where="private:40004", uid="40004")).accepted
            assert h.submit(_inc("群里说话", "3", where="group:50005", uid="50005", at_me=True)).accepted

            assert await h.turn._serve() is False
            clock["now"] += 5  # 群首条固定窗口，不沿用私聊的 8 秒尾沿
            assert await h.turn._serve() is True
            assert len(h.asks) == 1
            assert [_qq_body(h.asks[0], where="group:50005", mid="3")] == ["群里说话"]

            clock["now"] += 3
            assert await h.turn._serve() is True
            assert await h.turn._serve() is True
            assert len(h.asks) == 3
            assert {_qq_body(ask, where=where, mid=mid) for ask, where, mid in
                    zip(h.asks[1:], [WHERE, "private:40004"], ["1", "2"])} == {"私聊甲", "私聊乙"}  # 两个会话各一批，互不合并

    asyncio.run(check())


def test_waiting_holds_neither_worker_slot_nor_step_lock(harness):
    async def check():
        h, clock = harness()
        async with running(h, clock):
            assert h.submit(_inc("等一下", "1")).accepted
            state = h.turn.snapshot()
            assert state["running"] == 0 and state["pending"] == 1
            assert h.turn.step_lock.locked() is False
            started = time.monotonic()
            assert await h.turn._serve() is False  # 没到点就是立刻返回，不在这里睡
            assert time.monotonic() - started < 1.0
            assert h.turn.step_lock.locked() is False
            clock["now"] += 8
            assert await h.turn._serve() is True

    asyncio.run(check())


def test_message_arriving_during_think_becomes_next_batch(harness):
    import threading

    entered, release, seen = threading.Event(), threading.Event(), []

    def block(ask):
        seen.append(ask)
        if len(seen) == 1:
            entered.set()
            release.wait(10)

    async def check():
        h, clock = harness(block=block)
        async with running(h, clock):
            assert h.submit(_inc("第一句", "1")).accepted
            clock["now"] += 8
            serving = asyncio.ensure_future(h.turn._serve())
            for _ in range(500):
                if entered.is_set():
                    break
                await asyncio.sleep(0.01)
            assert entered.is_set(), "第一批没进模型"
            # 模型跑着的时候又来一条：先进队列，等这一批真正结束
            assert h.submit(_inc("第二句", "2")).accepted
            assert h.turn.snapshot()["pending"] == 1
            release.set()
            assert await serving is True
            assert len(h.asks) == 1  # 不把运行中新到的塞进这一批

            # 新消息自己的尾沿仍是完整的：不到点不处理
            clock["now"] += 7.99
            assert await h.turn._serve() is False
            clock["now"] += 0.01
            assert await h.turn._serve() is True
            assert _qq_body(h.asks[1], mid="2") == "第二句"
            assert _rows() == 2

    asyncio.run(check())


def test_zero_turns_merging_off_and_answers_each_message(harness):
    async def check():
        h, clock = harness(config={"private_reply_debounce_s": 0})
        async with running(h, clock):
            assert h.submit(_inc("第一句", "1")).accepted
            assert h.submit(_inc("第二句", "2")).accepted
            clock["now"] += 0.001
            assert await h.turn._serve() is True
            assert await h.turn._serve() is True
            assert [_qq_body(ask, mid=str(i)) for i, ask in enumerate(h.asks, 1)] == ["第一句", "第二句"]  # 0 = 逐条照旧，不合并不等待

    asyncio.run(check())


@pytest.mark.parametrize("bad", [-1, -0.5, float("nan"), float("inf"), True, False])
def test_config_rejects_invalid_debounce(bad):
    with pytest.raises(ValueError):
        config_mod.validate_config({"private_reply_debounce_s": bad})
    # 合法值（0 也是合法的「关掉」）不抛
    assert config_mod.validate_config({"private_reply_debounce_s": 0}) is None
    assert config_mod.validate_config({"private_reply_debounce_s": 8.0}) is None


def test_worker_fires_batch_after_deadline_when_woken(harness_workers):
    """真实 start() 的 worker：假时钟推进后叫醒它，它自己到期领批、只问一次。"""

    async def check():
        h, clock = harness_workers()
        async with running(h, clock):
            assert h.submit(_inc("第一句", "1")).accepted
            assert h.submit(_inc("第二句", "2")).accepted
            for _ in range(50):  # 让 worker 先跑一圈：没到点，它不该动
                await asyncio.sleep(0.01)
            assert not h.asks
            clock["now"] += 8
            h.turn._wake.set()  # 假时钟推进后叫醒 worker 重算
            for _ in range(500):
                if h.asks:
                    break
                await asyncio.sleep(0.01)
            assert len(h.asks) == 1
            assert _qq_batch(h.asks[0]) == [(1, "第一句"), (2, "第二句")]

    asyncio.run(check())


def test_waiting_for_lock_does_not_think_before_deadline(harness):
    async def check():
        h, clock = harness()
        async with running(h, clock):
            assert h.submit(_inc("第一句", "1")).accepted
            clock["now"] += 8
            await h.turn.step_lock.acquire()  # 模拟短领取锁暂时被占用
            try:
                serving = asyncio.ensure_future(h.turn._serve())
                await asyncio.sleep(0.05)
                assert not serving.done()  # 卡在锁上，没有抢跑
                assert h.submit(_inc("第二句", "2")).accepted  # 等锁期间又收一条
            finally:
                h.turn.step_lock.release()
            assert await serving is False  # 拿到锁后按新尾沿重算：还没到点
            assert not h.asks
            clock["now"] += 8
            assert await h.turn._serve() is True
            assert _qq_batch(h.asks[0]) == [(1, "第一句"), (2, "第二句")]

    asyncio.run(check())


def test_merged_ask_keeps_quote_marker_images_and_faces(harness):
    async def check():
        h, clock = harness()
        async with running(h, clock):
            first = _inc("看这个", "1", 图片=["https://x/1.jpg"], 图片是表情=[True],
                         引用={"内容": "之前那句", "uid": "90009", "谁": "某人"})
            assert h.submit(first).accepted
            assert h.submit(_inc("还有这个", "2")).accepted
            clock["now"] += 8
            assert await h.turn._serve() is True
            ask = h.asks[0]
            assert ask.count("【被引用的历史消息") == 1
            assert "【引用结束；以下是本轮消息】" in ask
            assert "之前那句" in ask
            kw = h.kwargs[0]
            assert kw["image_urls"] == ["https://x/1.jpg"]
            assert kw["image_faces"] == [True]
            assert kw["quote_image_urls"] == [] and kw["quote_image_faces"] == []

    asyncio.run(check())


def test_image_flags_stay_aligned_and_forward_keeps_dicts(harness):
    async def check():
        h, clock = harness()
        async with running(h, clock):
            fwd = {"url": "https://x/f.jpg", "label": "转发图片1", "face": False}
            # 第一条压根没有 图片/图片是表情 这两个键：不能把它后面的 True 贴到自己的图上
            assert h.submit(_inc("第一条没图", "1")).accepted
            second = _inc("第二条有表情图", "2", 图片=["", "https://x/a.jpg"], 图片是表情=[True, False],
                          转发图片=[fwd], 引用={"内容": "被引的话", "图片": ["https://x/q.jpg"]})
            assert h.submit(second).accepted
            clock["now"] += 8
            assert await h.turn._serve() is True
            kw = h.kwargs[0]
            # 空地址连同它那一位 flag 一起丢掉：剩下的仍是这张图自己的 False
            assert kw["image_urls"] == ["https://x/a.jpg"]
            assert kw["image_faces"] == [False]
            assert kw["quote_image_urls"] == ["https://x/q.jpg"]
            assert kw["quote_image_faces"] == [False]
            assert kw["forward_image_urls"] == [fwd]
            assert isinstance(kw["forward_image_urls"][0], dict)

    asyncio.run(check())


def test_rewritten_last_message_is_not_trusted_for_the_batch(harness):
    def rewrite(msg):
        return dict(msg, text="插件改过的话") if msg.get("message_id") == "2" else msg

    async def check():
        h, clock = harness(rewrite=rewrite)
        async with running(h, clock):
            assert h.submit(_inc("第一句", "1")).accepted
            assert h.submit(_inc("第二句", "2")).accepted
            clock["now"] += 8
            assert await h.turn._serve() is True
            # 最后一条被改过：模型拿不到 QQ 凭证，绝不回退到上一条的原文
            assert h.cred_in_think == [None]
            assert "插件改过的话" in h.asks[0]

    asyncio.run(check())


def test_private_command_also_waits_for_the_tail_edge(harness):
    async def check():
        h, clock = harness()
        async with running(h, clock):
            assert h.submit(_inc("/whoami", "1")).accepted
            clock["now"] += 7.99
            assert await h.turn._serve() is False  # 私聊新消息统一等尾沿，命令不当例外
            clock["now"] += 0.01
            assert await h.turn._serve() is True

    asyncio.run(check())


def test_wait_timeout_is_capped_so_shorter_setting_takes_effect(harness):
    async def check():
        h, clock = harness()
        async with running(h, clock):
            assert h.submit(_inc("等一下", "1")).accepted
            assert h.turn._wait_timeout() == 1.0  # 最多等 1 秒就回来重算
            h.config["private_reply_debounce_s"] = 0.5  # 用户把 8 改成 0.5
            assert h.turn._wait_timeout() == 0.5  # 立刻按新值算，不用等旧 deadline
            h.config["private_reply_debounce_s"] = 0  # 关掉
            assert h.turn._wait_timeout() is None

    asyncio.run(check())


def test_start_and_stop_leave_no_debounce_state(harness):
    async def check():
        h, clock = harness()
        try:
            assert h.submit(_inc("等一下", "1")).accepted
            assert h.turn._debounce_seen  # 正常有尾沿
        finally:
            await h.turn.stop(deadline=clock["now"] + 5)
        assert h.turn._debounce_seen == {} and h.turn._debounce_last == {}

    asyncio.run(check())


def _queue(**kw):
    base = dict(workers=2, pending_global=8, pending_per_chat=8, pending_bytes=1 << 20,
                item_bytes=4096, command_reserve_global=0, command_reserve_per_chat=0)
    base.update(kw)
    return InboundQueue(**base)


def test_queue_take_single_batch_skip_compat_and_finish_contracts():
    q = _queue()
    assert q.submit("private:1", {"a": 1}, message_id="m1", is_command=False).accepted
    assert q.submit("private:2", {"a": 2}, message_id="m2", is_command=False).accepted

    # take_batch 跳过 not-ready 的会话，直接取到第二个
    batch = q.take_batch(ready=lambda chat, head: chat == "private:2")
    assert [lease.message_id for lease in batch] == ["m2"]
    assert q.snapshot().running_bytes == batch[0].size_bytes
    assert q.finish(batch[0]).finished is True
    assert q.snapshot().running_bytes == 0

    # 同会话三条：每条都跟首条比，不做邻接链（另开队列，避免被上面那条 pending 干扰）
    q3 = _queue()
    for mid in ("a1", "a2", "a3"):
        assert q3.submit("private:3", {"b": mid}, message_id=mid, is_command=False).accepted
    pairs = []

    def compat(first, nxt):
        pairs.append((first.message_id, nxt.message_id))
        return True

    batch = q3.take_batch(compatible=compat)
    assert pairs == [("a1", "a2"), ("a1", "a3")]
    assert [lease.message_id for lease in batch] == ["a1", "a2", "a3"]
    expect = sum(lease.size_bytes for lease in batch)
    assert q3.snapshot().running_bytes == expect

    # finish 只认首 lease：None/伪对象/批内第二条/重复都不成立
    assert q3.finish(None).finished is False
    assert q3.finish(object()).finished is False
    assert q3.finish(batch[1]).finished is False
    assert q3.snapshot().running_bytes == expect
    assert q3.finish(batch[0]).finished is True
    assert q3.snapshot().running_bytes == 0
    assert q3.finish(batch[0]).finished is False

    # 单条 take 仍保留原语义
    q4 = _queue()
    assert q4.submit("private:4", {"c": 1}, message_id="m4", is_command=False).accepted
    lease = q4.take()
    assert lease is not None and lease.message_id == "m4"
    assert q4.finish(lease).finished is True


def test_queue_rejects_when_capacity_is_full():
    q = _queue(pending_global=1, pending_per_chat=1)
    assert q.submit("private:1", {"a": 1}, message_id="m1", is_command=False).accepted
    res = q.submit("private:1", {"a": 2}, message_id="m2", is_command=False)
    assert res.accepted is False and res.reason == "pending_global"


def test_plugin_swallow_first_leaves_only_valid_item_in_think(harness):
    def rewrite(msg):
        return None if msg.get("message_id") == "1" else msg

    async def check():
        h, clock = harness(rewrite=rewrite)
        async with running(h, clock):
            assert h.submit(_inc("第一句", "1")).accepted
            assert h.submit(_inc("第二句", "2")).accepted
            clock["now"] += 8
            assert await h.turn._serve() is True
            assert len(h.asks) == 1
            assert "第二句" in h.asks[0] and "第一句" not in h.asks[0]
            # 历史仍按收件各一条：插件吞掉的是「回复」，不是「发生过」
            assert _rows() == 2

    asyncio.run(check())


def test_stop_cancels_waiting_item_and_restart_starts_clean(harness_workers):
    async def check():
        h, clock = harness_workers()
        assert h.submit(_inc("等一下", "1")).accepted
        assert h.turn._tokens and h.turn._credentials and h.turn._received
        await h.turn.stop(deadline=clock["now"])
        for _ in range(100):
            if not any(not task.done() for task in h.turn._workers):
                break
            await asyncio.sleep(0.01)
        # 四个内部表都清干净，尾沿不残留
        assert h.turn._tokens == {} and h.turn._credentials == {}
        assert h.turn._received == {}
        assert h.turn._debounce_seen == {} and h.turn._debounce_last == {}
        assert not h.asks
        # fresh gate 重开：新会话从干净状态开始，没有旧消息
        h.turn.start(OutboundGate("service"))
        assert h.turn.snapshot()["pending"] == 0
        assert h.submit(_inc("新的一句", "2")).accepted
        assert h.turn.snapshot()["pending"] == 1
        await h.turn.stop(deadline=clock["now"])

    asyncio.run(check())
