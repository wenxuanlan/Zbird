"""群动作只认显式目标；全部使用合成消息，在 OneBot 调用边界截获请求。"""

import pytest

from zhuniao import outbound_gate
from zhuniao.tools import TOOLS, qq


MESSAGE = {"group_id": "123", "message_id": "-42"}
BUTTON = {"group_id": "123", "bot_appid": 7, "msg_seq": 8, "button_id": "b", "callback_data": "ok"}
CASES = [
    ("qq_message_reactions", MESSAGE, "get_msg_emoji_likes", {"message_id": "-42"}),
    ("qq_react", {**MESSAGE, "emoji_id": "14"}, "set_group_reaction",
     {**MESSAGE, "code": "14", "is_set": True}),
    ("qq_group_todo_set", MESSAGE, "set_group_todo", MESSAGE),
    ("qq_group_todo_complete", MESSAGE, "complete_group_todo", MESSAGE),
    ("qq_group_todo_cancel", MESSAGE, "cancel_group_todo", MESSAGE),
    ("qq_mark_read", MESSAGE, "mark_msg_as_read", {"message_id": -42}),
    ("qq_essence_set", MESSAGE, "set_essence_msg", {"message_id": -42}),
    ("qq_essence_remove", MESSAGE, "delete_essence_msg", {"message_id": -42}),
    ("qq_inline_button", BUTTON, "click_inline_keyboard_button", BUTTON),
]
LOOKUP = ("get_msg", {"message_id": "-42"})


@pytest.mark.parametrize("family,action,expected", [
    ("qq_group_todo", "set", "set_group_todo"),
    ("qq_group_todo", "complete", "complete_group_todo"),
    ("qq_group_todo", "cancel", "cancel_group_todo"),
    ("qq_manage_essence", "set", "set_essence_msg"),
    ("qq_manage_essence", "remove", "delete_essence_msg"),
    ("qq_group_tag", "add", "add_group_tag"),
    ("qq_group_tag", "delete", "delete_group_tag"),
])
def test_group_family_has_one_action_and_cannot_bypass_revoked_member(zb_db, gateway, family, action, expected):
    from dataclasses import replace
    from zhuniao import execution, tools
    calls, _ = gateway
    ctx = execution.service_context('fixture', '')
    args = dict(group_class=7, name='tag') if family == 'qq_group_tag' else MESSAGE
    old = {'set_essence_msg': 'qq_essence_set', 'delete_essence_msg': 'qq_essence_remove'}.get(expected)
    old = old or ('qq_' + expected if family == 'qq_group_tag' else family + '_' + action)
    denied = replace(ctx, permission_check=lambda n: n != old)
    for subject, verb in [(denied, action), (ctx, 'other'), (ctx, ''), (ctx, 1)]:
        assert not tools.call_tool(family, dict(args, action=verb), context=subject)['ok']
        assert not calls
    assert tools.call_tool(family, dict(args, action=action), context=ctx)['ok']
    assert [a for a, _ in calls] == ([] if family == 'qq_group_tag' else ['get_msg']) + [expected]


@pytest.mark.parametrize("mode", ["explicit", "hidden", "revoked"])
def test_driver_expands_only_public_name_and_rechecks_member(zb_db, gateway, mode):
    from dataclasses import replace
    from catalog_helpers import directory, schemas_by_name
    from test_daily_impressions_runtime import reply
    from test_main_session import submit
    from zhuniao import brain, execution, tools

    calls, _ = gateway
    old, family = "qq_group_todo_set", "qq_group_todo"
    steps, blocked = [], set()
    ctx = execution.main_input(execution.InputSource("fixture", ""), tools.tool_snapshot(), execution.Budget())
    ctx = replace(ctx, permission_check=lambda name: name not in blocked)
    session = brain.MainSession()
    def model(messages, **kwargs):
        steps.append((directory(messages), schemas_by_name(kwargs["tools"])))
        if len(steps) == 1:
            return reply(calls=[("load_tools", {"names": [family]})])
        if len(steps) == 2:
            if mode == "hidden":
                return reply(calls=[(old, MESSAGE)])
            if mode == "revoked":
                blocked.add(old)
            return reply(calls=[(family, dict(MESSAGE, action="set"))])
        return reply("done")
    try:
        submit(session, "fixture", ctx, model, tools.call_spec, memory_block="")
        for _ in range(4):
            result = session.advance()
            if result.idle:
                break
        assert result.idle and len(steps) >= 2
        assert family in steps[0][0] and family not in steps[0][1]
        assert steps[1][1][family] == TOOLS[family].schema()
        assert all(old not in names and old not in direct for names, direct in steps)
        expected = mode == "explicit"
        assert calls == ([LOOKUP, ("set_group_todo", MESSAGE)] if expected else [])
        assert result.settled[0].thought.calls[-1]["ok"] is expected
    finally:
        session.close()


def test_group_families_projection_and_partial_policy(zb_db):
    from zhuniao.tools import qq_actions
    from zhuniao import tools
    all_tools = tools.tool_snapshot()
    view = qq_actions.project(all_tools)
    assert set(all_tools) - set(view) == {
        'qq_group_todo_set', 'qq_group_todo_complete', 'qq_group_todo_cancel',
        'qq_essence_set', 'qq_essence_remove', 'qq_add_group_tag', 'qq_delete_group_tag'}
    assert 'qq_group_todo' in view
    del all_tools['qq_group_todo_cancel']
    partial = qq_actions.project(all_tools)
    assert 'qq_group_todo' not in partial and 'qq_group_todo_set' in partial


@pytest.fixture
def gateway(monkeypatch):
    calls = []
    replies = {
        "get_msg": {"status": "ok", "retcode": 0, "data": {
            "message_type": "group", "message_id": -42, "group_id": 123, "target_id": 123,
        }},
        "get_msg_emoji_likes": {"status": "ok", "retcode": 0, "data": []},
    }

    def raw(action, *, timeout, **params):
        calls.append((action, params))
        return replies.get(action, {"status": "ok", "retcode": 0, "data": None})

    monkeypatch.setattr(qq, "_call_sync_raw", raw)
    with outbound_gate.standalone_session():
        yield calls, replies


@pytest.mark.parametrize("name,args,action,body", CASES)
@pytest.mark.parametrize("source", ["", "activity", "private:456", "group:789"])
def test_explicit_target_works_from_any_source(gateway, name, args, action, body, source):
    calls, _ = gateway
    spec = TOOLS[name]
    schema = spec.schema()["function"]["parameters"]
    assert "group_id" in schema["properties"]
    assert ("group_id" in schema["required"]) == (name != "qq_mark_read")
    result = spec.handler(**args, where_key=source)
    if name == "qq_message_reactions":
        assert result.get("ok") is not False and "还没有表情回应" in result["text"]
    else:
        assert result["ok"] is True, result
    assert calls == ([LOOKUP] if "message_id" in args else []) + [(action, body)]


@pytest.mark.parametrize("name,args", [(name, args) for name, args, _, _ in CASES])
def test_source_group_never_supplies_missing_target(gateway, name, args):
    calls, _ = gateway
    legacy = dict(args)
    del legacy["group_id"]
    result = TOOLS[name].handler(**legacy, where_key="group:123")
    assert result["ok"] is False and "group_id" in result["text"]
    assert calls == []


@pytest.mark.parametrize("name,args", [(name, args) for name, args, _, _ in CASES if "message_id" in args])
def test_gateway_group_must_match_even_if_source_matches_message(gateway, name, args):
    calls, _ = gateway
    result = TOOLS[name].handler(**{**args, "group_id": "789"}, where_key="group:123")
    assert result["ok"] is False
    assert calls == [LOOKUP]


@pytest.mark.parametrize("fields", [
    {"message_id": -43}, {"message_type": "private"}, {"group_id": None}, {"target_id": 789},
])
def test_inconsistent_message_reference_never_writes(gateway, fields):
    calls, replies = gateway
    replies["get_msg"]["data"].update(fields)
    result = TOOLS["qq_react"].handler(**MESSAGE, emoji_id="14")
    assert result["ok"] is False
    assert calls == [LOOKUP]


@pytest.mark.parametrize("reply", [
    None, {"status": "failed", "retcode": 1}, {"status": "ok", "retcode": 0, "data": None},
])
def test_unverified_lookup_stops_without_retry(gateway, reply):
    calls, replies = gateway
    replies["get_msg"] = reply
    result = TOOLS["qq_group_todo_cancel"].handler(**MESSAGE)
    assert result["ok"] is False
    assert calls == [LOOKUP]


@pytest.mark.parametrize("field", ["bot_appid", "msg_seq", "button_id"])
def test_button_needs_complete_reference(gateway, field):
    calls, _ = gateway
    args = dict(BUTTON)
    del args[field]
    assert TOOLS["qq_inline_button"].handler(**args, where_key="group:123")["ok"] is False
    assert calls == []


def test_mark_read_legacy_target_is_explicit_and_checked(gateway):
    calls, _ = gateway
    mark = TOOLS["qq_mark_read"].handler
    assert mark(message_id="-42", target_id="123", where_key="private:456")["ok"] is True
    assert calls == [LOOKUP, ("mark_msg_as_read", {"message_id": -42, "target_id": 123})]
    calls.clear()
    for group, target in [("123", "789"), ("123", False), ("bad", "123")]:
        assert mark(message_id="-42", group_id=group, target_id=target)["ok"] is False
    assert calls == []
    assert mark(message_id="-42", target_id="789", where_key="group:123")["ok"] is False
    assert calls == [LOOKUP]


@pytest.mark.parametrize("name,args,action,body", [case for case in CASES if case[0] != "qq_message_reactions"])
@pytest.mark.parametrize("reply,status", [(None, "unknown"), ({"status": "failed", "retcode": 1}, "rejected")])
def test_no_retry_after_unconfirmed_write(gateway, name, args, action, body, reply, status):
    calls, replies = gateway
    replies[action] = reply
    result = TOOLS[name].handler(**args)
    assert result["ok"] is False and result["status"] == status
    if status == "unknown":
        assert result["error_code"] == "qq_result_unknown"
    assert calls == ([LOOKUP] if "message_id" in args else []) + [(action, body)]
