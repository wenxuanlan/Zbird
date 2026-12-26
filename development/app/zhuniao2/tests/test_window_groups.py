"""分窗展示和查阅位置；临时库、合成收件与实际发言记录，不连接网关。"""
import json
from types import SimpleNamespace

import pytest

from test_chat_windows import item, reply
from test_daily_impressions_runtime import reply as tools_reply
from test_window_continuity import desk, drive, state, tool_context
from zhuniao import db
from zhuniao.chat_windows import ChatWindows, RecentViews, project
from zhuniao.tools import TOOLS, call_spec


A, B, C = "private:101", "group:52", "group:53"
SPEC = TOOLS["recent_chat"]


def receive(w, where, stamp, text):
    row = item(where, stamp, text=text)
    row["inc"].update(ts_ms=stamp, text="RAW_NOT_FOR_DISPLAY")
    w.receive([row])


def sent(where, stamp, text):
    db.run("INSERT INTO messages(ts_ms,where_key,is_bot,text,dedup) VALUES(?,?,1,?,?)",
           (stamp, where, text, str(stamp)))


def attach(w, views, where=A, *, covered=(), fits=lambda _: True, **options):
    args = {"where": where, **options}
    result = call_spec(SPEC, args, context=tool_context())
    assert result["ok"] and views.remember(SPEC, args, result, ())
    request = []
    shown = views.attach(SPEC, w, request, fits, covered=covered)
    return shown, request


def finish(w, views, shown, request):
    try:
        views.finish(w, shown, request)
    finally:
        w.release_recent()


def read(w, views, where=A, **options):
    shown, request = attach(w, views, where, **options)
    assert len(shown) == len(request) == 1
    finish(w, views, shown, request)
    return request[0]["content"].split("\n", 1)[1]


def test_shared_tail_is_one_message_with_ordered_blocks_and_no_unopened_body(zb_db):
    w = ChatWindows()
    receive(w, A, 10, "SAME")
    receive(w, B, 20, "GROUP")
    receive(w, A, 30, "SAME")
    receive(w, C, 40, "CLOSED")
    w.seen([1, 2, 3])
    sent(B, 25, "BOT_B")
    sent(A, 15, "BOT_A")
    assert w.metadata(w.notices()) == [dict(where=C, unread=1, at_me=False)]
    message = w.shared_tail(set())
    assert message["role"] == "user"
    assert "CLOSED" not in message["content"] and "RAW_NOT_FOR_DISPLAY" not in message["content"]
    blocks = json.loads(message["content"].split("\n", 1)[1])
    assert [block["where"] for block in blocks] == [A, B]
    assert [[r["content"] for r in block["records"]] for block in blocks] == [
        ["SAME", "BOT_A", "SAME"], ["GROUP", "BOT_B"]]
    assert [r.get("id") for r in blocks[0]["records"]] == [1, None, 3]
    assert blocks[0]["records"][1]["sent_id"] == 2
    assert "BOT_A" not in w.shared_tail({A})["content"]
    assert w.shared_tail({A, B}) is None


def test_shared_tail_preserves_inbox_order_for_timestamp_ties(zb_db):
    w = ChatWindows()
    w.receive([item(A, 1), item(A, 2)])
    w.seen([1, 2])
    block, = json.loads(w.shared_tail(set())["content"].split("\n", 1)[1])
    assert [row["id"] for row in block["records"]] == [1, 2]


def test_projection_omits_only_unverified_legacy_chat_not_cross_window_progress():
    bare = [dict(role="user", source=dict(where_key=where), content="UNVERIFIED") for where in (A, B)]
    progress = [
        dict(role="user", source=dict(where_key=B), content="TEMP", _transient=True),
        dict(role="user", source=dict(where_key=B), content="ARCHIVE", archive_ref="a1"),
        dict(role="user", source=dict(where_key=B), content="PENDING", _unsubmitted=True),
        dict(role="user", source=dict(where_key=B, kind="task_progress"), content="STATUS"),
        dict(role="user", source=dict(where_key=A, input_event_id="event"), content="EVENT"),
        dict(role="user", source=dict(where_key="local:task"), content="WORK"),
        dict(role="assistant", source=dict(where_key=B), content="", tool_calls=[dict(id="tool")]),
        dict(role="tool", source=dict(where_key=B), content="RESULT", tool_call_id="tool"),
    ]
    for where in (A, "local:task"):
        assert list(project(bare + progress, where, "event", "")) == progress


def test_overview_groups_filtered_rows_but_does_not_advance_directed_view(zb_db):
    w, views = ChatWindows(), RecentViews()
    receive(w, A, 10, "FIRST")
    receive(w, B, 20, "GROUP")
    receive(w, A, 30, "LAST")
    receive(w, C, 40, "REVOKED")
    sent(A, 15, "REAL")
    w.available = lambda where: where != C
    text = read(w, views, "")
    assert "REVOKED" not in text and "RAW_NOT_FOR_DISPLAY" not in text
    blocks = json.loads(text)
    assert [block["where"] for block in blocks] == [A, B]
    assert [r["content"] for r in blocks[0]["records"]] == ["FIRST", "REAL", "LAST"]
    assert state() == [(0, 0, "")] * 4
    page = read(w, views, delta=True)
    assert "FIRST" in page and "LAST" in page and "REAL" not in page
    assert "REAL" in read(w, views, delta=False)
    assert state() == [(1, 0, ""), (0, 0, ""), (1, 0, ""), (0, 0, "")]


def test_opened_coalesces_events_and_deduplicates_by_inbox_and_actual_send_id(zb_db):
    w, views = ChatWindows(), RecentViews()

    def event(where, n, seen=False):
        return SimpleNamespace(id=str(n), context=SimpleNamespace(where_key=where), seen=seen,
                               kwargs={"inbox_ids": [n]}, user_text=w.render(where, w.take(where)))

    receive(w, A, 10, "SAME")
    first = event(A, 1, seen=True)
    w.seen([1])
    receive(w, B, 20, "OTHER")
    second = event(B, 2)
    sent(A, 15, "ANSWER")
    receive(w, A, 30, "SAME")
    third = event(A, 3)
    texts, covered = w.opened([first, second, third])
    assert set(texts) == {"1", "2", "3"} and texts["1"] is texts["3"]
    assert "OTHER" not in texts["1"] and "OTHER" in texts["2"]
    scene = json.loads(texts["1"].split("\n", 1)[1])
    assert scene["new_ids"] == [3] and scene["continuing_ids"] == [1]
    assert [r["content"] for r in scene["records"]] == ["SAME", "ANSWER", "SAME"]
    assert covered == {1, 2, 3, ("sent", 1)}
    sent(A, 35, "ANSWER")
    shown, request = attach(w, views, covered=covered, delta=False)
    assert "SAME" not in str(request) and str(request).count("ANSWER") == 1
    assert '"sent_id":2' in str(request)
    finish(w, views, shown, request)
    views.confirm_opened(set(texts.values()))
    assert state() == [(1, 0, ""), (0, 0, ""), (0, 0, "")]  # 只有开窗回调能确认后两条
    w.seen([2, 3])
    assert "没有新增" in read(w, views, delta=True)


def test_delta_keeps_holes_and_concurrent_arrivals_and_tracks_receipt_changes(zb_db):
    w, views = ChatWindows(), RecentViews()
    receive(w, A, 10, "HOLE")
    receive(w, A, 20, "TAIL")
    shown, request = attach(w, views, limit=1)
    assert "TAIL" in str(request) and "HOLE" not in str(request)
    receive(w, A, 30, "LATER")
    finish(w, views, shown, request)
    assert state() == [(0, 0, ""), (1, 0, ""), (0, 0, "")]
    page = read(w, views, delta=True)
    assert "HOLE" in page and "LATER" in page and "TAIL" not in page
    assert state() == [(1, 0, "")] * 3
    w.settle([2], processed=True, delivery="confirmed")
    changed = read(w, views, delta=True)
    assert "confirmed" in changed and all(body not in changed for body in ("HOLE", "TAIL", "LATER"))
    assert "没有新增" in read(w, views, delta=True)
    assert views.tail is None and not w.pending_read()
    assert "TAIL" in read(w, views, delta=False)  # 显式重读仍是完整页
    assert "HOLE" not in read(w, RecentViews(), delta=True)  # 工作切换不复活已读消息


def test_limited_delta_discloses_older_gap_and_only_claims_the_inspected_range(zb_db):
    w, views = ChatWindows(), RecentViews()
    receive(w, A, 10, "EARLY")
    receive(w, A, 20, "LATEST")
    first = read(w, views, delta=True, limit=1)
    assert "LATEST" in first and "EARLY" not in first and "limit" in first
    next_page = read(w, views, delta=True, limit=1)
    assert "EARLY" in next_page and "LATEST" not in next_page
    assert state() == [(1, 0, ""), (1, 0, "")]
    assert "没有新增" in read(w, views, delta=True, limit=2)


@pytest.mark.parametrize("failure", ["invalid", "dropped", "edited", "budget", "revoked"])
def test_unconfirmed_snapshot_reappears_on_delta(zb_db, failure):
    w, views = ChatWindows(), RecentViews()
    assert "没有新增" in read(w, views, A)
    receive(w, A, 10, "UNCONFIRMED")
    sent(A, 20, "RETRY_SEND")
    shown, request = attach(w, views, delta=True, fits=lambda _: failure != "budget")
    if failure == "invalid":
        shown = []  # 主循环无有效返回
    elif failure == "dropped":
        request.clear()
    elif failure == "edited":
        request[0]["content"] = request[0]["content"][:-1]
    elif failure == "revoked":
        w.available = lambda _: False
    finish(w, views, shown, request)
    assert state() == [(0, 0, "")]
    w.available = lambda _: True
    retry = read(w, views, delta=True)
    assert "UNCONFIRMED" in retry and "RETRY_SEND" in retry
    assert state() == [(1, 0, "")]
    assert "没有新增" in read(w, views, delta=True)


def test_delta_recovers_page_overflow_but_does_not_confirm_previews(zb_db):
    w, views = ChatWindows(), RecentViews()
    for i in range(12):
        receive(w, A, i + 1, f"ROW_{i:02d}_" + "x" * 1100)
    receive(w, A, 13, "CLIPPED_" + "z" * 2000)
    attachment = item(A, 14, text="ATTACHMENT")
    attachment["inc"]["图片"] = ["fixture.png"]
    w.receive([attachment])
    first = read(w, views)
    assert "ROW_00_" not in first and "ROW_11_" in first
    assert "缺口" in first
    assert state()[0][0] == 0
    second = read(w, views, delta=True)
    assert "ROW_00_" in second and "ROW_11_" not in second
    assert "CLIPPED_" not in second and "ATTACHMENT" not in second and "预览" in second
    assert state() == [(1, 0, "")] * 12 + [(0, 0, "")] * 2


def test_excerpt_is_not_a_read_and_does_not_repeat_on_delta(zb_db):
    w, views = ChatWindows(), RecentViews()
    assert "没有新增" in read(w, views)
    receive(w, A, 10, "INCOMPLETE_" + "z" * 1600)
    sent(A, 20, "LONG_SEND_" + "x" * 1800)
    shown, request = attach(w, views, delta=True)
    finish(w, views, [], request)  # 失败也不能消耗节选
    page = read(w, views, delta=True)
    assert "INCOMPLETE_" in page and "LONG_SEND_" in page
    followup = []
    views.attach(SPEC, w, followup, lambda _: True)
    assert "INCOMPLETE_" not in str(followup) and "LONG_SEND_" not in str(followup)
    receipt = read(w, views, delta=True)
    assert "没有新增" in receipt and "预览" in receipt
    assert "INCOMPLETE_" not in receipt and "LONG_SEND_" not in receipt and views.tail is None
    assert "INCOMPLETE_" in read(w, views, delta=False)
    assert state() == [(0, 0, "")]
    assert "INCOMPLETE_" in w.render(A, w.take(A))


def test_directed_delta_on_wire_distinguishes_outgoing_only_and_no_change(desk):
    w = desk.windows
    receive(w, A, 10, "BODY_731")
    sent(A, 20, "ACTUAL_731")
    wires = []

    def model(messages, **kw):
        wires.append(str(messages))
        if len(wires) == 2:
            sent(A, 30, "ACTUAL_731")
        if len(wires) <= 4:
            return tools_reply(calls=[("recent_chat", dict(where=A, delta=len(wires) in (2, 3)))])
        return reply(text="done")

    assert not drive(desk, model).error
    assert len(wires) == 5
    assert wires[1].count("BODY_731") == wires[1].count("ACTUAL_731") == 1
    assert wires[2].count("ACTUAL_731") == 1 and "BODY_731" not in wires[2]
    assert "没有新增" in wires[3] and "BODY_731" not in wires[3] and "ACTUAL_731" not in wires[3]
    assert wires[4].count("BODY_731") == 1 and wires[4].count("ACTUAL_731") == 2
    assert state() == [(1, 0, "")]


@pytest.mark.parametrize("failure", ["budget", "drop", "edit", "invalid", "revoked"])
def test_live_update_only_advances_after_successful_presentation(zb_db, failure):
    w, views = ChatWindows(), RecentViews()
    receive(w, A, 1, "BASE")
    read(w, views)
    receive(w, A, 2, "IN_FLIGHT")
    receive(w, B, 3, "ELSEWHERE")
    request = []
    shown = views.attach(SPEC, w, request, lambda x: failure != "budget" or "IN_FLIGHT" not in str(x))
    if failure == "drop":
        request.clear()
    elif failure == "edit":
        next(m for m in request if "IN_FLIGHT" in m["content"])["content"] = "replaced"
    elif failure == "invalid":
        shown = []
    elif failure == "revoked":
        w.available = lambda _: False
    finish(w, views, shown, request)
    assert state() == [(1, 0, ""), (0, 0, ""), (0, 0, "")]
    w.available = lambda _: True
    assert views.recheck(w, A) and not views.recheck(w, B)
    request = []
    shown = views.attach(SPEC, w, request, lambda _: True)
    assert str(request).count("IN_FLIGHT") == 1 and "ELSEWHERE" not in str(request)
    assert str(request).index("BASE") < str(request).index("IN_FLIGHT")
    finish(w, views, shown, request)
    assert not views.recheck(w, A) and state() == [(1, 0, ""), (1, 0, ""), (0, 0, "")]
    assert "没有新增" in read(w, views, delta=True)


def test_followup_preserves_unread_previews_and_does_not_drain_old_backlog(zb_db):
    w, views = ChatWindows(), RecentViews()
    w.receive([item(A, n, text=f"ORIGINAL_{n}") for n in range(1, 26)])
    w.act(dict(action="read", where=A))
    receive(w, A, 26, "DURING_PREPARATION")
    batch = w.claim(A)
    assert len(batch) == 24
    w.seen([i["inbox_id"] for i in batch])
    views.confirm_opened([w.render(A, batch)], windows=w)
    attachment = item(A, 27, text="ATTACHMENT")
    attachment["inc"]["文件"] = [{"path": "PRIVATE_ORIGINAL"}]
    w.receive([attachment])
    receive(w, A, 28, "CUT_" + "x" * 1500)
    receive(w, A, 29, "NEW_TEXT")
    request = []
    shown = views.attach(SPEC, w, request, lambda _: True)
    text = str(request)
    assert "ORIGINAL_25" not in text and "PRIVATE_ORIGINAL" not in text
    assert all(text.count(k) == 1 for k in ("DURING_PREPARATION", "ATTACHMENT", "CUT_", "NEW_TEXT"))
    finish(w, views, shown, request)
    w.release()
    assert [i["inbox_id"] for i in w.take(A)] == [25, 27, 28]
    assert not views.recheck(w, A)
    assert "DURING_PREPARATION" in views.tail.text and "NEW_TEXT" in views.tail.text
    assert "ATTACHMENT" not in views.tail.text and "CUT_" not in views.tail.text


def test_global_overview_does_not_enable_updates_or_block_explicit_speech(zb_db):
    w, views = ChatWindows(), RecentViews()
    receive(w, A, 1, "OVERVIEW")
    read(w, views, "")
    receive(w, A, 2, "AFTER_OVERVIEW")
    request = []
    assert not views.attach(SPEC, w, request, lambda _: True)
    assert not request and not views.recheck(w, A)
    assert state() == [(0, 0, "")] * 2


DESKTOP = "local:desktop"


def desktop_row(w, n, body, *, attachments=(), status="queued", extra=""):
    from zhuniao import private_chat
    mid = f"{n:032x}"
    with db.tx() as conn:
        doc = private_chat._load(conn)
        doc["messages"].append(dict(role="user", id=mid, text=body, status=status,
                                    attachments=list(attachments)))
        private_chat._save(conn, doc)
    incoming = item(DESKTOP, n, text=body)
    incoming["ask"] = "【来源】这是本机桌面的私密对话；地址为 local:desktop，不是 QQ；没有默认收件人。\n" + extra + body
    incoming["inc"].update(message_id=mid, ts_ms=n, attachment_ids=[])
    w.receive([incoming])


def desktop_states():
    from zhuniao import private_chat
    with db.ro() as conn:
        return [m["status"] for m in private_chat._load(conn)["messages"]]


def test_desktop_seen_survives_restart_full_history_is_explicit(zb_db):
    w, views = ChatWindows(), RecentViews()
    desktop_row(w, 10, "OLDER")
    desktop_row(w, 20, "LATER")
    sent(DESKTOP, 30, "ACTUAL")
    page = read(w, views, DESKTOP, limit=1)
    assert "LATER" in page and "OLDER" not in page and "ACTUAL" not in page
    assert state() == [(0, 0, ""), (1, 0, "")] and desktop_states() == ["queued", "seen"]
    assert "OLDER" in read(w, views, DESKTOP, delta=True)
    assert not w.notices() and not w.take(DESKTOP)
    restarted = ChatWindows()
    restarted.start(lambda: None, lambda _: True)
    for opts in ({}, {"delta": True}, {"limit": 80}):
        page = read(restarted, RecentViews(), DESKTOP, **opts)
        assert "没有新增" in page and not any(x in page for x in ("LATER", "OLDER", "ACTUAL"))
    restored = read(restarted, RecentViews(), DESKTOP, delta=False)
    assert "已读历史" in restored and all(s in restored for s in ("LATER", "OLDER", "ACTUAL"))
    assert desktop_states() == ["seen", "seen"] and state() == [(1, 0, "")] * 2


def test_desktop_default_on_wire_does_not_replay_at_different_limits(desk):
    w = desk.windows
    desktop_row(w, 10, "PAST_DESKTOP", status="replied")
    w.seen([1])
    w.settle([1], processed=True, delivery="confirmed")
    desktop_row(w, 20, "NOW_DESKTOP")
    wires = []
    def model(messages, **kw):
        wires.append(str(messages))
        if len(wires) < 4:
            return tools_reply(calls=[("recent_chat", dict(where=DESKTOP, limit=len(wires)*4))])
        return reply(text="done")
    assert not drive(desk, model).error
    assert "PAST_DESKTOP" not in str(wires[1:])
    assert wires[1].count("NOW_DESKTOP") == 1
    assert all("NOW_DESKTOP" not in m and "没有新增" in m for m in wires[2:])
    assert desktop_states() == ["replied", "seen"] and not w.take(DESKTOP)


@pytest.mark.parametrize("mode", ["attachment", "missing", "extra", "clipped", "budget", "edited", "empty", "revoked"])
def test_desktop_incomplete_or_unconfirmed_is_not_consumed(zb_db, mode):
    w, views = ChatWindows(), RecentViews()
    if mode == "missing":
        receive(w, DESKTOP, 1, "INCOMPLETE")
    else:
        desktop_row(w, 10, "INCOMPLETE" + ("x"*1300 if mode == "clipped" else ""),
                    attachments=["fixture"] if mode == "attachment" else (),
                    extra="DO_NOT_EXPOSE\n" if mode == "extra" else "")
    shown, request = attach(w, views, DESKTOP, fits=lambda _: mode != "budget")
    assert "DO_NOT_EXPOSE" not in str(request)
    if mode == "edited":
        request[0]["content"] = "DROPPED"
    elif mode == "empty":
        shown = []
    elif mode == "revoked":
        w.available = lambda _: False
    finish(w, views, shown, request)
    assert state() == [(0, 0, "")] and "seen" not in desktop_states()
    w.available = lambda _: True
    if mode in ("attachment", "missing", "extra", "clipped"):
        assert "INCOMPLETE" not in read(w, views, DESKTOP)
    assert "INCOMPLETE" in w.render(DESKTOP, w.take(DESKTOP))


def test_desktop_ack_does_not_reopen_or_replace_an_existing_result(zb_db):
    w, views = ChatWindows(), RecentViews()
    desktop_row(w, 10, "ACCEPTED")
    desktop_row(w, 20, "FINISHED", status="replied")
    desktop_row(w, 30, "RUNNING", status="running")
    read(w, views, "")
    assert desktop_states() == ["queued", "replied", "running"]
    assert state() == [(0, 0, "")]*3
    read(w, views, DESKTOP)
    assert desktop_states() == ["seen", "replied", "running"]
    assert state() == [(1, 0, "")]*3


def test_desktop_ack_is_atomic_and_failure_can_retry(zb_db, monkeypatch):
    from zhuniao import private_chat
    w, views = ChatWindows(), RecentViews()
    desktop_row(w, 10, "TO_READ")
    shown, request = attach(w, views, DESKTOP)
    def fail(*args):
        raise RuntimeError("offline write failure")
    with monkeypatch.context() as patch:
        patch.setattr(private_chat, "_save", fail)
        with pytest.raises(RuntimeError):
            finish(w, views, shown, request)
    assert state() == [(0, 0, "")] and desktop_states() == ["queued"]
    assert "TO_READ" in read(w, views, DESKTOP)
    assert not w.take(DESKTOP)


def test_desktop_same_words_new_arrival_and_tail_are_distinct(zb_db):
    from zhuniao import loop
    w, views = ChatWindows(), RecentViews()
    desktop_row(w, 10, "SAME")
    shown, request = attach(w, views, DESKTOP)
    assert not w.take(DESKTOP, reserve=True)
    desktop_row(w, 20, "SAME")
    finish(w, views, shown, request)
    assert state() == [(1, 0, ""), (0, 0, "")]
    assert views.recheck(w, DESKTOP)
    request = []
    shown = views.attach(SPEC, w, request, lambda _: True)
    assert len(shown) == 2 and shown[0][1].unread == (2,) and not shown[1][1].unread
    assert "不是实时未读" in request[0]["content"] and '"seen":false' not in request[0]["content"]
    assert "同址新增" in request[1]["content"]
    finish(w, views, shown, request)
    assert not views.recheck(w, DESKTOP) and desktop_states() == ["seen"]*2
    desktop_row(w, 30, "IN_FLIGHT")
    with views.review_speech(w), pytest.MonkeyPatch.context() as patch:
        patch.setattr(loop, "_can_speak", lambda _: True)
        result = loop.speak_sync(DESKTOP, "未提交", explicit_message=True)
        assert result.refresh_reason and not result.submitted_text


def test_complete_desktop_read_follows_new_same_address_only(zb_db):
    w, views = ChatWindows(), RecentViews()
    desktop_row(w, 10, "OPEN")
    batch = w.take(DESKTOP, reserve=True)
    scene = w.render(DESKTOP, batch)
    opening = {}
    event = SimpleNamespace(context=SimpleNamespace(where_key=DESKTOP), user_text=scene,
                            kwargs={"inbox_ids": [1]}, id="e", seen=False)
    opened, _ = w.opened([event], opening=opening)
    assert opening == {DESKTOP: 1}
    w.seen([1])
    views.confirm_opened(opened.values(), windows=w)
    w.release()
    desktop_row(w, 20, "FRESH")
    receive(w, A, 30, "ANOTHER")
    wire = []
    shown = views.attach(SPEC, w, wire, lambda _: True)
    assert "FRESH" in str(wire) and "ANOTHER" not in str(wire) and "OPEN" not in str(wire)
    finish(w, views, shown, wire)
    assert state() == [(1, 0, ""), (1, 0, ""), (0, 0, "")]


def test_delta_requires_a_named_chat(zb_db):
    properties = SPEC.schema()["function"]["parameters"]["properties"]
    assert properties.get("delta", {}).get("type") == "boolean"
    receive(ChatWindows(), C, 10, "NO_ACCIDENTAL_OVERVIEW")
    for where in ("", "local:other"):
        result = call_spec(SPEC, dict(where=where, delta=True), context=tool_context())
        assert not result["ok"] and "NO_ACCIDENTAL_OVERVIEW" not in result["text"]
