"""Real driver, synthetic notices. No QQ connection, gateway, subprocess or model."""
import asyncio
from types import SimpleNamespace

import pytest

from test_daily_impressions_runtime import reply
from test_main_session import Cfg, submit
from zhuniao import brain, execution, qq, tools, work_context
from zhuniao.main_runtime import MainRuntime
from zhuniao.outbound_gate import OutboundGate


def test_two_adapters_share_owner_without_forwarding_body_or_draft(zb_db, monkeypatch):
    from zhuniao.inputs import Notice, NoticePort
    def forbidden(*a, **kw):
        pytest.fail('ordinary inputs must not call a QQ adapter')
    monkeypatch.setattr(qq, 'self_ban_notice', forbidden)
    wires, identities, read = [], [], []
    def inspect_event(ref):
        read.append(ref)
        return {'text': 'SYNTHETIC_BODY', 'ok': True}
    spec = tools.ToolSpec('fixture_lookup', 'Inspect a fixture', inspect_event,
                          params=(tools.Param('ref', 'string', required=True),))
    def model(messages, **kwargs):
        ctx = execution.current()
        identities.append((execution.job_owner(ctx), ctx.source, tuple(ctx.grants)))
        wires.append(str(messages))
        if len(wires) == 2:
            return reply(calls=[('fixture_lookup', {'ref': '7'})])
        return reply('INTERNAL_DRAFT')
    deps = SimpleNamespace(config=Cfg(llm_temperature=.2, llm_max_tokens=100),
        compose=lambda text, **kw: [{'role':'system','content':'fixed'}, {'role':'user','content':text}],
        chat=model, dispatch=tools.call_spec)

    async def run():
        runtime = MainRuntime()
        runtime.start(OutboundGate('service'))
        try:
            port = NoticePort(runtime, grants=lambda: {spec.name: spec}, dependencies=deps)
            local = Notice('local', 'a', 'timer', '', '7')
            mail = Notice('mail', 'a', 'user', 'inbox', '7')
            assert await port.submit(local)
            assert not read and not await port.submit(local)
            assert await port.submit(mail)
            assert read == ['7'] and not await port.submit(mail)
            with pytest.raises(ValueError):
                Notice('group:5', 'a', 'user', '', '7')
            with pytest.raises(PermissionError), execution.bind(execution.readonly_context()):
                await port.submit(Notice('mail', 'a', 'other', '', '8'))
        finally:
            assert (await runtime.stop(5))['clean']
        runtime.start(OutboundGate('service'))
        try:
            with pytest.raises(RuntimeError):
                await port.submit(Notice('mail', 'a', 'user', 'inbox', '9'))
        finally:
            assert (await runtime.stop(5))['clean']
    asyncio.run(run())
    assert len(wires) == 3 and 'SYNTHETIC_BODY' not in str(wires[:2]) and 'SYNTHETIC_BODY' in wires[2]
    assert 'mail' in wires[1] and 'timer' in wires[0]
    assert identities[0][0] and all(x[0] is identities[0][0] for x in identities)
    assert identities[0][1] != identities[1][1]
    assert all(x[2] == ('fixture_lookup',) for x in identities)
    assert all(x.get('source', {}).get('delivery') != 'confirmed' for x in work_context.load_shared()['messages'])


@pytest.mark.parametrize('code', ['phone_result_unknown', 'tool_result_unknown', 'local_result_unknown', 'qq_result_unknown'])
def test_unknown_does_not_become_qq_or_run_a_second_action(zb_db, code):
    session = brain.MainSession()
    calls = []
    def act():
        calls.append('issued')
        return {'ok': False, 'status': 'unknown', 'error_code': code, 'text': 'unconfirmed'}
    ctx = execution.main_input(execution.InputSource('local', ''), {'fixture': tools.ToolSpec('fixture', 'fixture', act)},
                               execution.Budget())
    try:
        submit(session, 'test', ctx, lambda *a, **kw: reply(calls=[('fixture', {}), ('fixture', {})]),
               tools.call_spec, memory_block='')
        result = session.advance()
        thought = result.settled[0].thought
        assert calls == ['issued'] and thought.error.startswith(code)
        assert thought.calls[0]['error_code'] == code and not thought.spoke
    finally:
        session.close()


@pytest.mark.parametrize("source", ["event:mail:inbox", "private:8", "group:7", ""])
def test_only_explicit_main_tool_action_can_reach_desktop(zb_db, monkeypatch, source):
    from zhuniao import outbound_gate, private_chat
    from dataclasses import replace
    monkeypatch.setattr(private_chat, "_master_uid", lambda: "42")
    monkeypatch.setattr(qq, "_sync_transport", lambda: pytest.fail("not a QQ action"))
    spec = tools.TOOLS["send_message"]
    ctx = execution.main_input(execution.InputSource("8", source), {spec.name: spec}, execution.Budget())
    main = ctx.for_decision(object())
    with outbound_gate.standalone_session() as gate:
        with execution.bind(main):
            assert not private_chat.can_send(private_chat.WHERE)  # No action was selected.
        args = {"where": "local:desktop", "text": "FIXTURE"}
        for other in (ctx, main.child([spec.name]), replace(main, permission_check=lambda n: False)):
            assert not tools.call_spec(spec, args, context=other)["ok"]
        assert not tools.call_spec(spec, {"text": "no target"}, context=main)["ok"]
        result = tools.call_spec(spec, args, context=main)
        assert result["ok"] and result["payload"]["where"] == "local:desktop"
        gate.revoke(outbound_gate.current_operation())
        assert not tools.call_spec(spec, args, context=main)["ok"]
    assert [m["text"] for m in private_chat._read()["messages"]] == ["FIXTURE"]


def test_desktop_attachment_boundary_belongs_to_material_not_new_input(zb_db, monkeypatch):
    from zhuniao import outbound_gate, private_chat
    from zhuniao.tools import media
    from zhuniao.paths import get_paths
    spec = tools.TOOLS["send_file"]
    base = get_paths().workspace_dir
    private = base / "private-chat" / "original.txt"
    product = base / "files" / "result.txt"
    for path in (private, product):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("fixture")
    calls = []
    def confirmed(*a, **kw):
        calls.append((a, kw))
        return None, None
    monkeypatch.setattr(media, "_send_once", confirmed)
    monkeypatch.setattr(media, "_record_sent", lambda *a, **kw: "")
    with outbound_gate.standalone_session():
        owner = object()
        for source in ("local:desktop", "private:8", ""):
            ctx = execution.main_input(execution.InputSource("8", source), {spec.name: spec},
                                       execution.Budget()).for_decision(owner)
            def send(path):
                return tools.call_spec(spec, {"where": "private:8", "name": str(path)}, context=ctx)
            assert not send(private)["ok"]
            assert send(product)["ok"]
    assert len(calls) == 3


def test_skill_judgement_and_idempotency_follow_subject_not_incoming_address(zb_db):
    from test_skill_wire import start, call
    from zhuniao import db
    owner = object()
    def context(actor, address, principal=owner):
        return execution.main_input(execution.InputSource(actor, address), tools.tool_snapshot(),
                                    execution.Budget()).for_decision(principal)
    first, second = context("timer", ""), context("42", "private:42")
    args = start(first, [{"id": "judge", "ask": "continue?", "data": {"$ref": "input.prompt"}},
                         {"id": "clock", "tool": "current_time"}])
    result = call(first, **args)
    rid = result["payload"]["run_id"]
    assert result["payload"]["status"] == "waiting"
    for other in [context("timer", "", object()), first.child(["skills", "current_time"])]:
        assert not call(other, action="status", run_id=rid)["ok"]
    assert call(second, **args)["payload"]["run_id"] == rid
    assert call(second, action="status", run_id=rid)["ok"]
    assert rid in call(second, action="runs")["text"]
    resume = dict(action="resume", run_id=rid, step="judge", request_id="resume", answer={"ok": True})
    assert call(second, **resume)["payload"]["status"] == "completed"
    assert call(first, **resume)["payload"]["replayed"]
    assert db.scalar("SELECT COUNT(*) FROM skill_run_steps WHERE run_id=?", (rid,)) == 1
    row = db.one("SELECT actor,where_key FROM skill_runs WHERE run_id=?", (rid,))
    assert (row["actor"], row["where_key"]) == ("timer", "")
