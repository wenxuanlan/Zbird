"""One decision engine, separate reading and delivery facts. Synthetic conversations only."""
import asyncio
from dataclasses import replace
import json
import threading
import time

import pytest
from zhuniao.work_grants import WRITE_TOOLS
from catalog_helpers import capabilities, schemas_by_name
from zhuniao.tools.qq_actions import project

from test_chat_windows import host, item, reply, wait_for, say
from test_daily_impressions_runtime import reply as tools_reply
from test_main_session import context, submit
from zhuniao import brain, config, context_budget, db, execution, work_context
from zhuniao.chat_windows import ChatWindows, OBSERVE, recent_page, NOTICE
from zhuniao.outbound_gate import OutboundGate, bind_operation, standalone_session
from zhuniao.tools import TOOLS, call_spec

PEER = "private:203"
OTHER = "group:51"


def state():
    return [tuple(r.values()) for r in db.rows("SELECT seen,processed,delivery FROM chat_inbox ORDER BY id")]


def tool_context():
    names = ("recent_chat", "qq_history", "send_message", "current_time", "no_reply")
    ctx = context("free-activity:fixture", "fixture", {n: TOOLS[n] for n in names})
    return replace(ctx, approval_source=execution.OPEN_POLICY)


@pytest.mark.parametrize("recovered", ["restart", "evicted", "live"])
def test_same_complete_tools_across_recovery_activity_and_ordinary_chat(host, monkeypatch, recovered):
    from zhuniao import execution, free_activity_runtime
    from zhuniao.tools import tool_snapshot
    turn = host.turn
    grants = tool_snapshot()
    turn.context = replace(turn.context, grants=grants)
    menus, actions = [], []
    def model(ctx, messages, **kw):
        if ctx.where_key == NOTICE:
            return reply("read", PEER)
        menus.append(capabilities(messages, kw["tools"]))
        if len(menus) == 1:
            return tools_reply(calls=[("read_file", {"path": "fixture.txt"})])
        return reply(text="done")
    def dispatch(spec, args, **kw):
        actions.append((spec, args))
        return {"ok": True, "text": "fixture"}
    monkeypatch.setattr(turn.context.model, "dispatch", dispatch)
    host.model = model
    async def run():
        if recovered == "restart":
            ChatWindows().receive([item(PEER, 1, text="看看 D:/fixture")])
        turn.start(OutboundGate("service"))
        try:
            if recovered == "evicted":
                turn.windows.receive([item(PEER, 1, text="看看 D:/fixture")])
                turn.windows.receive([item(OTHER, i + 10) for i in range(512)])
                assert turn.windows.take(PEER)[0]["restored"]
            elif recovered == "live":
                host.send(1, "看看 D:/fixture", PEER, uid="203")
            await wait_for(lambda: db.scalar("SELECT processed FROM chat_inbox WHERE id=1"))
            rt = free_activity_runtime.Runtime(turn_loop=turn)
            ctx = rt._context(dict(session_id="fixture"), None, execution.ContinuousBudget(seconds=None))
            result = await turn._think("自由活动", context=ctx, purpose="自由活动", memory_block="")
            assert not result.error
        finally:
            await turn.stop()
    asyncio.run(run())
    assert actions == [(grants["read_file"], {"path": "fixture.txt"})]
    assert len(menus) == 3
    assert menus[0] == menus[1] == menus[2] == (set(project(grants)) - WRITE_TOOLS) | {"chat_inbox"}


def test_scheduled_activity_yields_to_inflight_chat_then_resumes(host, monkeypatch):
    from test_main_integration import autonomous, autonomy_thought
    turn = host.turn
    entered, release = threading.Event(), threading.Event()
    calls = []
    def model(ctx, messages, **kw):
        if ctx.where_key == NOTICE:
            return reply("read", PEER)
        calls.append("chat")
        entered.set()
        assert release.wait(6)
        return say(PEER, "FIRST_ANSWER")
    host.model = model
    def activity(messages, **kw):
        calls.append("activity")
        return reply(text="done")

    async def run():
        turn.start(OutboundGate("service"))
        rt = autonomous(turn.main_runtime, monkeypatch, activity)
        try:
            host.send(1, "OPEN_REQUEST", PEER, uid="203")
            await wait_for(entered.is_set)
            tick = asyncio.create_task(autonomy_thought(rt, tool_context()))
            await wait_for(lambda: tick.done() or turn.main_runtime.status()["pending"] > 1)
            release.set()
            skipped = await tick
            await wait_for(lambda: db.scalar("SELECT processed FROM chat_inbox WHERE id=1")
                           and not turn.windows.reading)
            assert skipped.stopped and not skipped.error and not skipped.rounds
            assert host.sent == [(PEER, "FIRST_ANSWER", "203")]
            assert (await autonomy_thought(rt, tool_context())).text == "done"
            assert calls == ["chat", "activity"]
        finally:
            release.set()
            await turn.stop()
    asyncio.run(run())


def test_activity_read_send_then_ordinary_window_only_opens_fresh_input(host, monkeypatch):
    """Incoming -> real dispatcher -> filtered material -> fake send -> same driver opens chat."""
    from zhuniao import advisor, loop

    turn = host.turn
    ready, resume = threading.Event(), threading.Event()
    activity, private, sent = [], [], []
    question = "A" * 90 + "QUESTION_END"
    def speak(where, text, **kw):
        sent.append((where, text))
        advisor.record_outgoing(where, text)
        return {"status": "confirmed", "ok": True, "payload": {"已确认段": [text]}}
    monkeypatch.setattr(loop, "speak_sync", speak)

    def model(ctx, messages, **kw):
        if ctx.where_key == NOTICE:
            return reply("read", PEER)
        if ctx.where_key == PEER:
            scene = next(m["content"] for m in messages if OBSERVE in str(m.get("content")))
            private.append(json.loads(scene.split(OBSERVE + "\n", 1)[1]))
            return tools_reply(calls=[("no_reply", {})])
        activity.append(str(messages))
        if len(activity) == 1:
            ready.set()
            assert resume.wait(6)
            return tools_reply(calls=[("recent_chat", dict(where=PEER))])
        if len(activity) == 2:
            assert state() == [(0, 0, "")] * 3
            return tools_reply(calls=[("send_message", dict(where=PEER, text="ANSWER"))])
        return reply(text="done")
    host.model = model

    async def run():
        gate = OutboundGate("service")
        turn.start(gate)
        try:
            token = gate.new_operation()
            with bind_operation(token):
                task = asyncio.create_task(turn._think("fixture", context=tool_context(),
                    purpose="自由活动", automatic_recall=False, memory_block="", max_rounds=5))
            await wait_for(ready.is_set)
            stamp = int(time.time()*1000) - 6000000
            host.send(1, "POKE", PEER, uid="203", event_type="poke", ts_ms=stamp)
            host.send(2, question, PEER, uid="203", ts_ms=stamp+1000)
            host.send(3, "POKE_AGAIN", PEER, uid="203", event_type="poke", ts_ms=stamp+2000)
            await wait_for(lambda: len(state()) == 3)
            resume.set()
            outcome = await task
            assert not outcome.error
            assert sent == [(PEER, "ANSWER")]
            assert state() == [(1, 0, "")] * 3  # an unquoted send cannot certify three answers
            assert not turn.windows.unread()
            assert len(turn.windows.history(PEER, unfinished=True)) == 3
            assert "QUESTION_END" in activity[1] and "QUESTION_END" in activity[2]
            assert "QUESTION_END" not in str(work_context.load_shared()["messages"])
            host.send(4, "FRESH", PEER, uid="203", ts_ms=int(time.time()*1000))
            await wait_for(lambda: db.scalar("SELECT processed FROM chat_inbox WHERE id=4"))
            assert [page["new_ids"] for page in private] == [[4]]
            assert [r["content"] for r in private[0]["records"]][-2:] == ["ANSWER", "FRESH"]
        finally:
            resume.set()
            await turn.stop()
    asyncio.run(run())


@pytest.fixture
def desk(zb_db):
    config.patch_config({"workspace_dir": str(zb_db/"workspace")}, persist=False)
    session = brain.MainSession()
    session.windows = ChatWindows()
    session.windows.start(lambda: None, lambda k: True)
    try:
        yield session
    finally:
        session.close()


def test_full_menu_still_checks_explicit_filters_revoke_and_real_spec(desk):
    from zhuniao.tools import ToolSpec
    w = desk.windows
    w.receive([item(PEER, 1, text="查看 D:/example")])
    grants = TOOLS.copy()
    grants["read_document"] = ToolSpec("read_document", "custom", lambda: None)
    revoked = set()
    ctx = replace(context("101", PEER, grants), permission_check=lambda name: name not in revoked)
    menus = []
    def model(messages, **kw):
        menus.append(capabilities(messages, kw["tools"]))
        if len(menus) == 1:
            revoked.add("run_command")
            return tools_reply(calls=[("current_time", {})])
        return reply(text="done")
    submit(desk, w.render(PEER, w.take(PEER)), ctx, model, inbox_ids=[1], memory_block="",
           scene_message_ids=[1], on_messages_seen=w.seen, tool_filter=lambda n: n != "list_directory")
    assert not desk.advance().idle
    assert desk.advance().idle
    assert "run_command" in menus[0] and "run_command" not in menus[1]
    assert all({"read_file", "read_document"} <= m and "list_directory" not in m for m in menus)


def test_opened_chat_adds_filtered_followup_once_without_changing_original_callback(desk):
    w = desk.windows
    w.receive([item(PEER, 1, text="ORIGINAL_REQUEST")])
    pages, seen = [], []
    def on_seen(ids):
        seen.append(ids)
        w.seen([1])
    def chat(messages, **kw):
        scene = next(m["content"] for m in messages if OBSERVE in str(m.get("content")))
        pages.append(json.loads(scene.split(OBSERVE + "\n", 1)[1]))
        if len(pages) == 1:
            later = item(PEER, 2, text="FILTERED_FOLLOWUP")
            later["inc"].update(ts_ms=200, text="RAW_FOLLOWUP")
            w.receive([later, item(PEER, 3, text="UNREAD")])
            w.seen([2])
            db.run("INSERT INTO messages(ts_ms,where_key,is_bot,text,dedup) VALUES(?,?,1,?,?)",
                   (300, PEER, "ALREADY_READING", "sent"))
            return tools_reply(calls=[("current_time", {})])
        assert str(messages).count("UNREAD") == 1 and "RAW_FOLLOWUP" not in str(messages)
        return reply(text="finished")
    ctx = replace(context("101", PEER, TOOLS.copy()), approval_source=execution.OPEN_POLICY)
    submit(desk, w.render(PEER, w.take(PEER)), ctx, chat,
           memory_block="", inbox_ids=[1], scene_message_ids=[1], on_messages_seen=on_seen)
    assert not desk.advance().idle
    assert desk.advance().idle
    assert len(pages) == 2 and len(seen) == 1 and pages[1]["new_ids"] == []
    assert [r["content"] for r in pages[1]["records"]] == [
        "ORIGINAL_REQUEST", "FILTERED_FOLLOWUP", "ALREADY_READING"]
    assert state() == [(1, 0, "")] * 3
    saved = str(work_context.load_shared()["messages"])
    assert "ALREADY_READING" not in saved and "UNREAD" not in saved


def test_grouped_reads_are_one_decision_and_no_implicit_output(desk):
    w = desk.windows
    calls, read = [], []
    def model(messages, **kw):
        calls.append(str(messages))
        assert "load_tools" in schemas_by_name(kw["tools"])
        assert "select_execution_source" not in capabilities(messages, kw["tools"])
        return reply(text="one")
    for i, where in enumerate((PEER, OTHER), 1):
        w.receive([item(where, i, text="TEXT_" + str(i))])
        submit(desk, w.render(where, w.take(where)), context(str(i), where, TOOLS.copy()), model,
               memory_block="", inbox_ids=[i], scene_message_ids=[i],
               on_messages_seen=lambda ids: (read.extend(ids), w.seen(ids)))
    step = desk.advance()
    assert step.idle and len(step.settled) == 2 and step.output is None
    assert all(not entry.thought.text and not entry.thought.error for entry in step.settled)
    assert sorted(read) == [1, 2] and len(calls) == 1
    assert calls[0].count("TEXT_1") == calls[0].count("TEXT_2") == 1
    assert "TEXT_1" not in str(work_context.load_shared())


@pytest.mark.parametrize("name", ["read_file", "search_files", "recent_chat"])
def test_soft_handoff_waits_for_new_material(desk, zb_db, name):
    root = zb_db/"workspace"
    root.mkdir(exist_ok=True)
    (root/"a.md").write_text("FILE_BODY_317", encoding="utf8")
    desk.windows.receive([item(PEER, 1, text="CHAT_BODY_317")])
    seen = []
    def cp(stage):
        if stage == "activity_boundary":
            raise brain.ThinkStopped()
    def model(messages, **kw):
        seen.append(str(messages))
        if len(seen) == 1:
            return tools_reply(calls=[(name, {"read_file": dict(path="a.md"),
                "search_files": dict(query="FILE_BODY"), "recent_chat": dict(where=PEER)}[name])])
        return tools_reply(calls=[("current_time", {})])
    submit(desk, "step", context("free", "activity", TOOLS.copy()), model, call_spec,
           memory_block="", purpose="自由活动", defer_activity_prompt=True,
           activity_brief=lambda: "brief", checkpoint=cp)
    for _ in range(4):
        step = desk.advance()
        if step.idle:
            break
    assert step.idle and step.settled[0].thought.stopped and len(seen) == 2
    assert ("CHAT_BODY_317" if name == "recent_chat" else "FILE_BODY_317") in seen[1]


def drive(session, model):
    submit(session, "fixture", tool_context(), model, call_spec, memory_block="")
    for _ in range(8):
        step = session.advance()
        if step.idle:
            return step.settled[0].thought
    pytest.fail("unsettled session")


def test_directed_read_follows_new_text_but_not_older_holes_or_unopened_chats(desk):
    w = desk.windows
    w.receive([item(PEER, 1, text="SAME"), item(PEER, 2, text="SAME")])
    w.receive([item(OTHER, 3, text="ELSEWHERE")])
    seen = []
    def model(messages, **kw):
        seen.append(str(messages))
        if len(seen) == 1:
            return tools_reply(calls=[("recent_chat", dict(where=PEER, limit=1))])
        if len(seen) == 2:
            w.receive([item(PEER, 4, text="ARRIVED_LATER")])
            return tools_reply(calls=[("current_time", {})])
        return reply(text="done")
    assert not drive(desk, model).error
    assert state() == [(0, 0, ""), (1, 0, ""), (0, 0, ""), (1, 0, "")]
    assert all(m.count("SAME") == 1 and "ELSEWHERE" not in m for m in seen[1:])
    assert "ARRIVED_LATER" not in seen[1] and seen[2].count("ARRIVED_LATER") == 1
    w.start(lambda: None, lambda k: True)
    w.receive([item(PEER, 5, text="AFTER_IDLE")])
    assert [i["inbox_id"] for i in w.take(PEER)] == [1]  # 恢复包不与新凭据混领
    assert next(r for r in w.unread() if r["where_key"] == PEER)["n"] == 2
    followup = []
    assert not drive(desk, lambda m, **k: followup.append(str(m)) or reply(text="done")).error
    assert str(followup).count("SAME") == 1 and "已看过" in str(followup)
    assert "ELSEWHERE" not in str(followup) and "AFTER_IDLE" not in str(followup)
    assert str(followup).count("ARRIVED_LATER") == 1
    assert state() == [(0, 0, ""), (1, 0, ""), (0, 0, ""), (1, 0, ""), (0, 0, "")]


@pytest.mark.parametrize("query", ["global", "preview", "unfinished", "failed", "empty",
                                   "attachment", "truncated", "desktop_without_metadata"])
def test_partial_or_unsubmitted_observations_do_not_consume(desk, query):
    where = "local:desktop" if query == "desktop_without_metadata" else PEER
    incoming = item(where, 1, text="BODY" + ("x" * 20000 if query == "truncated" else ""))
    if query == "attachment":
        incoming["inc"]["图片"] = ["fixture.png"]
    desk.windows.receive([incoming])
    calls = []
    def model(messages, **kw):
        calls.append(str(messages))
        if len(calls) == 1:
            if query in ("preview", "unfinished"):
                return tools_reply(calls=[("chat_inbox", dict(action=query, where=where))])
            return tools_reply(calls=[("recent_chat", {} if query == "global" else dict(where=where))])
        if query == "failed":
            raise RuntimeError("transport")
        if query == "empty":
            return reply(text="")
        return reply(text="done")
    outcome = drive(desk, model)
    assert bool(outcome.error) == (query == "failed")
    assert len(calls) == 2 and "BODY" in calls[-1]
    assert state() == [(0, 0, "")]


def test_gateway_history_is_a_preview_not_an_inbox_ack_or_shared_input(desk, monkeypatch):
    from zhuniao.tools import qq

    desk.windows.receive([item(PEER, 1, text="FULL_TEXT")])
    monkeypatch.setattr(qq, "_ask", lambda *a: (True, {"messages": [
        dict(message_id=1, raw_message="GATEWAY_EXCERPT", user_id="203")]}, ""))
    seen = []
    def model(messages, **kw):
        seen.append(str(messages))
        if len(seen) == 1:
            return tools_reply(calls=[("qq_history", dict(uid="203"))])
        return reply(text="done")
    with standalone_session():
        assert not drive(desk, model).error
    assert "GATEWAY_EXCERPT" in seen[-1] and "FULL_TEXT" not in seen[-1]
    assert "GATEWAY_EXCERPT" not in str(work_context.load_shared()["messages"])
    assert state() == [(0, 0, "")]


def test_same_window_reread_does_not_duplicate_current_input(host):
    requests = []
    def model(ctx, messages, **kw):
        if ctx.where_key == NOTICE:
            return reply("read", PEER)
        requests.append(str(messages))
        if len(requests) == 1:
            return tools_reply(calls=[("recent_chat", dict(where=PEER))])
        return tools_reply(calls=[("no_reply", {})])
    host.model = model
    async def run():
        turn = host.turn
        turn.start(OutboundGate("service"))
        try:
            host.send(1, "UNIQUE_CONTENT", PEER, uid="203")
            await wait_for(lambda: db.scalar("SELECT processed FROM chat_inbox WHERE id=1"))
        finally:
            await turn.stop()
    asyncio.run(run())
    assert len(requests) == 2 and requests[-1].count("UNIQUE_CONTENT") == 1


def test_history_keeps_early_actual_response_when_tail_is_long(desk):
    w = desk.windows
    w.receive([item(PEER, 1, text="EARLY")])
    w.seen([1])
    for i in range(25):
        db.run("INSERT INTO messages(ts_ms,where_key,is_bot,text,dedup) VALUES(?,?,1,?,?)",
               (100002+i, PEER, f"ANSWER_{i}", f"sent{i}"))
    latest = item(PEER, 50, text="NEXT")
    latest["inc"]["ts_ms"] = 100050
    w.receive([latest])
    page = json.loads(w.render(PEER, w.take(PEER)).split("\n", 1)[1])
    texts = [r["content"] for r in page["records"]]
    assert "ANSWER_0" in texts and "ANSWER_24" in texts and len(texts) <= 14
    assert page["new_ids"] == [2]


def test_recent_uses_filtered_packets_and_verified_older_turns_only(desk):
    def log(stamp, body):
        db.run("INSERT INTO messages(ts_ms,where_key,who_name,text,dedup) VALUES(?,?,?,?,?)",
               (stamp, PEER, "AUTHOR", body, body))
    log(1, "LEGACY")
    db.run("INSERT INTO turns(ts_ms,where_key,who,text,reply,tags) VALUES(2,?,?,?,?,?)",
           (PEER, "AUTHOR", "LEGACY", "DRAFT", '["qq_chat_input"]'))
    log(3, "SWALLOWED")
    assert "LEGACY" in recent_page(PEER, 10, delta=False).text
    log(4, "ORIGINAL")
    log(5, "WAITING_FOR_FILTER")
    edited = item(PEER, text="EDITED")
    edited["trigger"] = {"seq": 3}
    edited["inc"]["text"] = "ORIGINAL"
    desktop = item("local:desktop", text="LOCAL")
    desktop["ask"] = "ATTACHMENT_PATH\nLOCAL"
    desk.windows.receive([edited])
    desk.windows.receive([desktop])
    for where in (PEER, ""):
        page = recent_page(where, 10)
        assert page.text.count("EDITED") == 1
        assert all(x not in page.text for x in ("DRAFT", "SWALLOWED", "ORIGINAL",
                                                "WAITING_FOR_FILTER", "ATTACHMENT_PATH"))
        assert json.dumps(page)
    assert "LEGACY" in recent_page(PEER, 10, delta=False).text


@pytest.mark.parametrize("delay", [0, 60, None])
def test_reading_only_the_tail_keeps_prior_review_deadline_and_skip(desk, monkeypatch, delay):
    w = desk.windows
    w.receive([item(PEER, 1), item(PEER, 2)])
    w.acknowledge(w.notices(), decisions={} if delay is None else {PEER: delay})
    due = w.next_alarm()
    w.read_recent(recent_page(PEER, 1))
    assert state() == [(0, 0, ""), (1, 0, "")]
    assert w.next_alarm() == due
    if due:
        monkeypatch.setattr(time, "time", lambda: due + 1)
    assert [r["edge"] for r in w.notices()] == ([1] if due else [])
    w.start(lambda: None, lambda k: True)
    assert [r["edge"] for r in w.notices()] == ([1] if due else [])


def test_first_unread_and_unfinished_include_intervening_actual_sends(desk):
    w = desk.windows
    w.receive([item(PEER, 1, text="FIRST")])
    for i in range(25):
        db.run("INSERT INTO messages(ts_ms,where_key,is_bot,text,dedup) VALUES(?,?,1,?,?)",
               (124+i, PEER, f"BOT_{i}", f"sent{i}"))
    scene = json.loads(w.render(PEER, w.take(PEER)).split("\n", 1)[1])
    w.seen([1])
    unfinished = json.loads(w.act(dict(action="unfinished", where=PEER)))
    for page in (scene, unfinished):
        texts = [r["content"] for r in page["records"]]
        assert texts[:2] == ["FIRST", "BOT_0"] and texts[-1] == "BOT_24"
        assert len(texts) <= 13
    assert state() == [(1, 0, "")]


def test_reserved_batch_is_not_stolen_but_next_full_text_can_be_read(desk):
    w = desk.windows
    w.receive([item(PEER, 1)])
    assert [r["inbox_id"] for r in w.take(PEER, reserve=True)] == [1]
    w.receive([item(PEER, 2)])
    w.read_recent(recent_page(PEER, 2))
    assert state() == [(0, 0, ""), (1, 0, "")]


@pytest.mark.parametrize("failure", [False, True])
def test_full_read_cannot_claim_the_same_row_mid_request(desk, failure):
    w = desk.windows
    w.receive([item(PEER, 1)])
    attempts = []
    def model(messages, **kw):
        if "BODY" not in str(messages):
            return tools_reply(calls=[("recent_chat", dict(where=PEER))])
        attempts.append(w.take(PEER, reserve=True))
        if failure:
            raise RuntimeError("offline")
        return reply(text="done")
    assert bool(drive(desk, model).error) == failure
    assert attempts == [[]]
    assert [r["inbox_id"] for r in w.take(PEER, reserve=True)] == ([1] if failure else [])


def test_no_read_when_snapshot_does_not_fit(desk, monkeypatch):
    desk.windows.receive([item(PEER, text="OUT_OF_BUDGET")])
    estimate = context_budget.estimate_request
    def limited(request, *args, **kw):
        result = estimate(request, *args, **kw)
        if "OUT_OF_BUDGET" in str(request):
            result["occupancy"] = 2
        return result
    monkeypatch.setattr(context_budget, "estimate_request", limited)
    calls = []
    def model(messages, **kw):
        calls.append(str(messages))
        if len(calls) == 1:
            return tools_reply(calls=[("recent_chat", dict(where=PEER))])
        return reply(text="done")
    assert not drive(desk, model).error
    assert len(calls) == 2 and "OUT_OF_BUDGET" not in calls[-1]
    assert state() == [(0, 0, "")]

def test_restored_request_after_activity_and_actual_reply_has_no_second_tail(host, monkeypatch):
    from zhuniao import advisor, execution, loop, free_activity_runtime, message_provenance
    from zhuniao.tools import tool_snapshot
    grants = tool_snapshot()
    turn = host.turn
    turn.context = replace(turn.context, grants=grants)
    actions, sent, menus, chat = [], [], [], []
    def speak(where, text, **kwargs):
        sent.append((where, text))
        advisor.record_outgoing(where, text)
        return {"status": "confirmed", "ok": True, "payload": {"已确认段": [text]}}
    monkeypatch.setattr(loop, "speak_sync", speak)
    def dispatch(spec, args, **kwargs):
        actions.append(spec.name)
        assert grants[spec.name] is spec
        if spec.name in ("run_command", "command_status"):
            return {"ok": True, "text": "job fixture" if spec.name == "run_command" else "RESULT_731"}
        return call_spec(spec, args, **kwargs)
    monkeypatch.setattr(turn.context.model, "dispatch", dispatch)
    def model(ctx, messages, **kw):
        menus.append(capabilities(messages, kw["tools"]))
        if ctx.where_key == PEER:
            chat.append(str(messages))
            assert message_provenance.current.get() is None
            return tools_reply(calls=[("no_reply", {})])
        if not actions:
            return tools_reply(calls=[("recent_chat", dict(where=PEER, limit=1))])
        if len(actions) == 1:
            assert "FOLLOW_731" in str(messages) and "INITIAL_731" not in str(messages)
            return tools_reply(calls=[("run_command", dict(command="fixture-only"))])
        if len(actions) == 2:
            return tools_reply(calls=[("command_status", dict(jid="fixture"))])
        if len(actions) == 3:
            assert "RESULT_731" in str(messages)
            return tools_reply(calls=[("send_message", dict(where=PEER, text="ANSWER_731"))])
        return reply(text="done")
    host.model = model
    async def run():
        old = ChatWindows()
        old.receive([item(PEER, 1, text="INITIAL_731 D:/fixture.md")])
        gate = OutboundGate("service")
        turn.start(gate)
        try:
            assert turn.windows.take(PEER)[0]["restored"]
            host.send(2, "FOLLOW_731 D:/fixture.md", PEER, uid="203")
            await wait_for(lambda: len(state()) == 2)
            rt = free_activity_runtime.Runtime(turn_loop=turn)
            ctx = rt._context(dict(session_id="fixture"), None, execution.ContinuousBudget(seconds=None))
            token = gate.new_operation()
            with bind_operation(token):
                result = await turn._think("活动", context=ctx, purpose="自由活动",
                    defer_activity_prompt=True, memory_block="", automatic_recall=False, max_rounds=6)
            assert not result.error and state() == [(0, 0, ""), (1, 0, "")]
            turn.windows.act(dict(action="read", where=PEER))
            await wait_for(lambda: state()[0][1] and not turn.main_runtime.status()["pending"])
            assert state() == [(1, 1, "no_reply"), (1, 0, "")]
            assert not turn.windows.unread()
        finally:
            await turn.stop()
    asyncio.run(run())
    assert len(chat) == 1 and all(x in chat[0] for x in ("INITIAL_731", "FOLLOW_731", "RESULT_731", "ANSWER_731"))
    assert all(menu == (set(project(grants)) - WRITE_TOOLS) | {"chat_inbox"} for menu in menus)
    assert actions == ["recent_chat", "run_command", "command_status", "send_message", "no_reply"]
    assert sent == [(PEER, "ANSWER_731")] and not host.sent


def test_same_window_overlap_and_recent_page_deduplicate_by_inbox_id(desk):
    w = desk.windows
    w.receive([item(PEER, 1, text="FIRST_ROW_731")])
    ctx = context("101", PEER, {n: TOOLS[n] for n in ("current_time", "recent_chat")})
    wires = []
    def submit_row(n):
        submit(desk, w.render(PEER, w.take(PEER)), ctx, model, call_spec, memory_block="",
               inbox_ids=[n], scene_message_ids=[n], on_messages_seen=w.seen)
    def model(messages, **kw):
        wires.append(str(messages))
        if len(wires) == 1:
            return tools_reply(calls=[("current_time", {})])
        if len(wires) == 2:
            return tools_reply(calls=[("recent_chat", {"where": PEER})])
        return reply(text="ok")
    submit_row(1)
    assert not desk.advance().idle
    w.receive([item(PEER, 2, text="SECOND_ROW_731")])
    submit_row(2)
    assert not desk.advance().idle
    result = desk.advance()
    assert result.idle and len(result.settled) == 2
    assert len(wires) == 3
    assert all(m.count("FIRST_ROW_731") == m.count("SECOND_ROW_731") == 1 for m in wires[1:])

def test_same_named_recent_chat_plugin_cannot_impersonate_window_control(desk):
    ctx = context("101", PEER, {"recent_chat": replace(TOOLS["recent_chat"], handler=lambda: None)})
    menus = []
    def model(messages, **kw):
        menus.append({s["function"]["name"] for s in kw["tools"]})
        return reply(text="ok")
    submit(desk, "fixture", ctx, model, memory_block="")
    assert desk.advance().idle and menus == [{"recent_chat"}]


@pytest.mark.parametrize("where", [PEER, OTHER])
def test_filtered_arrivals_during_selection_and_send_join_one_decision(host, monkeypatch, where):
    """Accepted but still debouncing: never bypass the plugin, never send the stale plan."""
    from zhuniao import loop
    turn, wires = host.turn, []
    other = OTHER if where == PEER else PEER

    def inject(*batch):
        done = threading.Event()
        def accept():
            for n, text in batch:
                host.send(n, text, where, uid="203")
            done.set()
        turn._owner.call_soon_threadsafe(accept)
        assert done.wait(3)

    def model(ctx, messages, **kw):
        wires.append(str(messages))
        if len(wires) == 1:
            inject((2, "SECOND_PART"))
            return reply("read", where)
        if len(wires) == 2:
            inject((3, "SWALLOWED"), (4, "RAW_REWRITE_END"))
            turn.windows.receive([item(other, 5, text="UNOPENED_BODY")])
            return tools_reply(calls=[
                ("send_message", dict(where=other, text="INDEPENDENT")),
                ("send_message", dict(where=where, text="STALE_DRAFT")),
                ("send_message", dict(where=other, text="STALE_REMAINDER")),
                ("no_reply", {})])
        if len(wires) == 3:
            return say(where, "COMBINED")
        return reply(text="略过")

    async def run():
        turn.context.config["private_reply_debounce_s"] = 30
        monkeypatch.setattr(loop, "GROUP_REPLY_WAIT_S", 30)
        host.model = model
        turn.start(OutboundGate("service"))
        try:
            turn.windows.receive([item(where, 1, text="FIRST_PART")])
            await wait_for(lambda: db.scalar("SELECT processed FROM chat_inbox WHERE id=1"))
        finally:
            await turn.stop()

    asyncio.run(run())
    assert [x[:2] for x in host.sent] == [(other, "INDEPENDENT"), (where, "COMBINED")]
    assert len(wires) == 3 and "FIRST_PART" not in wires[0]
    assert all(wires[1].count(s) == 1 for s in ("FIRST_PART", "SECOND_PART"))
    assert all(wires[2].count(s) == 1 for s in ("FIRST_PART", "SECOND_PART", "CLEAN_END"))
    assert "未发送" in wires[2] and "STALE_DRAFT" not in wires[2]
    assert not any(s in str(wires) for s in ("UNOPENED_BODY", "RAW_REWRITE", "SWALLOWED"))
    assert [r["where_key"] for r in turn.windows.unread()] == [other]
    assert state()[:2] == [(1, 1, "confirmed")] * 2
    assert db.scalar("SELECT SUM(processed) FROM chat_inbox") == 2
    saved = work_context.load_shared()["messages"]
    assert brain._persistable(saved) and "STALE_DRAFT" not in str(saved)
    assert "STALE_REMAINDER" not in str(saved) and "CLEAN_END" not in str(saved)


@pytest.mark.parametrize("full", [True, False])
def test_arrival_after_read_before_material_submission_needs_no_extra_round(desk, full):
    w = desk.windows
    w.receive([item(PEER, text="INITIAL_BODY")])
    wires = []
    def model(messages, **kw):
        wires.append(str(messages))
        if not full and len(wires) == 1:
            return tools_reply(calls=[("recent_chat", dict(where=PEER))])
        return reply(text="done")
    if full:
        w.act(dict(action="read", where=PEER))
        batch = w.claim(PEER)
        submit(desk, w.render(PEER, batch), replace(tool_context(), where_key=PEER), model, call_spec, memory_block="",
               inbox_ids=[1], scene_message_ids=[1], on_messages_seen=w.seen)
    else:
        submit(desk, "fixture", tool_context(), model, call_spec, memory_block="")
        assert not desk.advance().idle
    w.receive([item(PEER, 2, text="DURING_PREPARATION")])
    step = desk.advance()
    assert step.idle and not step.settled[0].thought.error
    assert wires[-1].count("INITIAL_BODY") == wires[-1].count("DURING_PREPARATION") == 1
    assert "【聊天通知】" not in wires[-1] and state() == [(1, 0, "")] * 2


def test_desktop_queue_and_inbox_agree_after_recent_chat(host, monkeypatch):
    """桌面标准提交 → 过滤 → 提醒 → 主会话即时阅读，不再另派一轮完整来信。"""
    from zhuniao import persona, private_chat
    monkeypatch.setattr(persona, "master_uid", lambda: "101")
    monkeypatch.setattr(persona, "master_name", lambda: "Fixture")
    monkeypatch.setattr(private_chat, "_BOOTED", False)
    where = private_chat.WHERE
    def model(ctx, messages, **kw):
        if len(host.requests) == 1:
            return tools_reply(calls=[("recent_chat", {"where": where})])
        return reply(text="看过了。")
    host.model = model

    async def go():
        turn = host.turn
        turn.start(OutboundGate("service"))
        try:
            rec = private_chat.create_user_message("RAW_REWRITE", [], request_id="fixture-desktop")
            assert rec["ok"] and turn.submit(rec["incoming"], _credential=rec["credential"]).accepted
            await wait_for(lambda: len(host.requests) >= 2 and not turn.busy)
            assert state() == [(1, 0, "")] and not turn.windows.take(where)
            assert not turn.windows.notices()
            assert private_chat._read()["messages"][-1]["status"] == "seen"
            assert all(source == NOTICE for source, *_ in host.requests)
            actual = str(host.requests[-1][2])
            assert actual.count("CLEAN") == 1 and "RAW_REWRITE" not in actual
        finally:
            await turn.stop()
    asyncio.run(go())


def test_directed_lookup_and_speech_in_one_group_must_present_before_send(desk):
    w = desk.windows
    w.receive([item(PEER, text="FIRST_LOOK")])
    wires, sent = [], []
    def dispatch(spec, args, **kw):
        if spec.name == "send_message":
            sent.append(args["text"])
            return dict(ok=True, text="fixture", emitted=True)
        return call_spec(spec, args, **kw)
    def model(messages, **kw):
        wires.append(str(messages))
        if len(wires) == 1:
            return tools_reply(calls=[("recent_chat", {"where": PEER}),
                                      ("send_message", dict(where=PEER, text="BEFORE_LOOK"))])
        if len(wires) == 2:
            w.receive([item(PEER, 2, text="SECOND_LOOK")])
            return say(PEER, "BEFORE_UPDATE")
        return say(PEER, "FINAL_ONLY")
    submit(desk, "fixture", tool_context(), model, dispatch, memory_block="")
    for _ in range(4):
        step = desk.advance()
        if step.idle:
            break
    assert step.idle and not step.settled[0].thought.error
    assert sent == ["FINAL_ONLY"] and len(wires) == 3
    assert wires[1].count("FIRST_LOOK") == wires[2].count("SECOND_LOOK") == 1
    assert state() == [(1, 0, "")] * 2


def test_read_and_send_in_one_group_waits_for_full_material(host):
    def model(ctx, messages, **kw):
        if ctx.where_key == NOTICE:
            return tools_reply(calls=[("chat_inbox", dict(action="read", where=OTHER)),
                                      ("send_message", dict(where=OTHER, text="BEFORE_FULL_READ")),
                                      ("no_reply", {})])
        return say(OTHER, "AFTER_FULL_READ")
    host.model = model
    async def run():
        host.turn.start(OutboundGate("service"))
        try:
            host.send(1, "FULL_MATERIAL")
            await wait_for(lambda: db.scalar("SELECT processed FROM chat_inbox WHERE id=1"))
        finally:
            await host.turn.stop()
    asyncio.run(run())
    assert [x[:2] for x in host.sent] == [(OTHER, "AFTER_FULL_READ")]
    assert [r[0] for r in host.requests] == [NOTICE, OTHER]
    assert "FULL_MATERIAL" not in str(host.requests[0][2])
    assert str(host.requests[1][2]).count("FULL_MATERIAL") == 1


def test_continuous_arrivals_stop_stale_sends_without_polling_forever(desk):
    w = desk.windows
    wires, sent = [], []
    def model(messages, **kw):
        wires.append(str(messages))
        if len(wires) == 1:
            return tools_reply(calls=[("recent_chat", {"where": PEER})])
        w.receive([item(PEER, len(wires), text="FLOW_" + str(len(wires)))])
        return say(PEER, "OUTDATED")
    def dispatch(spec, args, **kw):
        if spec.name == "send_message":
            sent.append(args)
            return dict(ok=True, text="fixture", emitted=True)
        return call_spec(spec, args, **kw)
    submit(desk, "fixture", tool_context(), model, dispatch, memory_block="")
    for _ in range(6):
        step = desk.advance()
        if step.idle:
            break
    assert step.idle and not step.settled[0].thought.error
    assert not sent and len(wires) == 4
    assert "FLOW_2" in wires[2] and "FLOW_3" in wires[3]
    assert w.notices()[0]["n"] == 1 and state()[-1] == (0, 0, "")


def test_reclaim_can_archive_old_groups_after_switching_windows(desk):
    ctx = context("101", PEER, {n: TOOLS[n] for n in ("current_time", "compress_context")})
    answers = iter([tools_reply(calls=[("current_time", {})]), reply(text="done")])
    submit(desk, "old", ctx, lambda *a, **kw: next(answers), call_spec, memory_block="")
    assert not desk.advance().idle and desk.advance().idle
    answers = iter([tools_reply(calls=[("current_time", {})]),
                    tools_reply(calls=[("compress_context", dict(keep_last=2, release_tokens=800))]),
                    reply(text="done")])
    submit(desk, "new", replace(ctx, where_key=OTHER), lambda *a, **kw: next(answers),
           call_spec, memory_block="")
    assert not desk.advance().idle and not desk.advance().idle
    final = desk.advance()
    assert final.idle and not final.settled[0].thought.error
    stored = work_context.load_shared()
    assert stored["archives"] and brain._persistable(stored["messages"])
    assert len([m for m in stored["messages"] if m.get("name") == "current_time"]) == 1
