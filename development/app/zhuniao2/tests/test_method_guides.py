"""实际主会话、窗口、内置工具和协议，只有 HTTP 传输由合成响应代替。"""
from dataclasses import replace
import json
import re
from types import SimpleNamespace

import pytest
from catalog_helpers import directory

from zhuniao import (brain, config, context_budget, execution, free_activity_runtime as fa,
                     intention_events, intentions, llm, paths, plugins, tools, work_context)
from zhuniao.chat_windows import ChatWindows
from test_chat_windows import item
from test_daily_impressions_runtime import reply, runtime


OLD = "只在展开后才显示的样本甲"
NEW = "修订后的样本乙"
PHONE = "未选中的手机方法样本丙"
READ = ("read_method", {"name": "attention", "section": "试跑"})
FULL = ("read_method", {"name": "attention"})


@pytest.fixture
def wire(runtime, monkeypatch):
    root = paths.get_paths().workspace_dir / "规范方法"
    root.mkdir(parents=True)
    (root / "phone.md").write_text(f"# 手机\n\n## 观察\n\n{PHONE}", encoding="utf8")
    path = root / "attention.md"
    def edit(mark):
        path.write_text(f"# 长期关注\n\n## 试跑\n\n{mark}\n\n## 另一章\n\n其它章节标记", encoding="utf8")
    edit(OLD)
    requests = []
    answers = []
    class Client:
        def __init__(self, **kwargs): pass
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def post(self, url, *, json, **kwargs):
            requests.append(json)
            answer = answers.pop(0)
            if callable(answer):
                answer = answer()
            return SimpleNamespace(status_code=200, json=lambda: answer)

    runtime.session.windows = windows = ChatWindows()
    settings = llm.LLMSettings("https://offline.invalid", "fixture", "fixture")
    monkeypatch.setattr(llm, "settings", lambda: settings)
    monkeypatch.setattr(llm.httpx, "Client", Client)
    monkeypatch.setattr(plugins, "model_adapter", lambda *a: None)
    deps = runtime.dependencies(llm.chat)
    deps.compose = brain.compose_messages
    monkeypatch.setattr(runtime, "dependencies", lambda _: deps)

    def run(kind, *steps, ctx=None, **kw):
        start = len(requests)
        answers.extend(steps)
        where = "local:task"
        text = "合成材料"
        if kind == "chat":
            where = "group:51"
            windows.receive([item(where, n=runtime.counter + 1)])
            rows = windows.take(where)
            ids = [row["inbox_id"] for row in rows]
            text = windows.render(where, rows)
            kw.update(inbox_ids=ids, scene_message_ids=[], on_messages_seen=lambda _: windows.seen(ids))
        elif kind == "wake":
            config.patch_config({"intention_wake_enabled": True}, persist=False)
            intentions.save({"body": "合成自约", "conditions": [{"kind": "time", "next_due_ms": 1}]},
                            expected_revision=0, source="fixture")
            intention_events.collect_due(1)
            kw["intention_batch"] = batch = intention_events.claim_batch(1)
            where = "intention:" + batch
        elif kind == "activity":
            where = "free-activity:fixture"
            kw["system_extra"] = fa._SYSTEM
        else:
            kw["system_extra"] = fa._WORK_SYSTEM
        if ctx is None:
            ctx = execution.service_context("101" if kind == "chat" else where, where,
                                            names=None if kind == "chat" else {"read_method", "current_time"})
        result = runtime.submit_wait_sync(text, context=ctx, automatic_recall=False, memory_block="", **kw)
        assert not result.error and not answers, (result.error, runtime.results)
        assert len(requests) - start == len(steps)
        return requests[start:]
    return SimpleNamespace(run=run, edit=edit, path=path, deps=deps, answers=answers, requests=requests)


def menu(request):
    return {s["function"]["name"] for s in request.get("tools", [])}


@pytest.mark.parametrize("source", ["chat", "activity", "wake", "task"])
def test_actual_request_reads_only_the_selected_section(wire, source):
    before, after = wire.run(source, reply(calls=[READ]), reply("结束"))
    assert "read_method" in menu(before)
    # This fixture deliberately grants only two tools outside the chat case.
    assert ("load_tools" in menu(before)) == (source == "chat")
    assert OLD not in str(before) and PHONE not in str(before)
    assert PHONE not in str(after) and "其它章节标记" not in str(after)
    assert str(after).count(OLD) == 1
    assert OLD not in str(work_context.load_shared()["messages"])
    other, = wire.run("task", reply("结束"))
    assert OLD not in str(other)


def test_subsequent_calls_deduplicate_and_recheck_even_without_source_change(wire):
    def change():
        wire.edit(NEW)
        return reply(calls=[("current_time", {})])
    reqs = wire.run("task", reply(calls=[READ]), reply(calls=[READ]), change,
                    reply(calls=[READ]), reply("结束"))
    assert [str(req).count(OLD) for req in reqs] == [0, 1, 1, 0, 0]
    assert "重新" in str(reqs[3]) and str(reqs[4]).count(NEW) == 1
    history = str(work_context.load_shared()["messages"])
    assert "attention" in history and OLD not in history and NEW not in history
    other, = wire.run("activity", reply("完成"))
    assert OLD not in str(other) and NEW not in str(other)


def test_long_chapter_continuation_and_repeated_first_page(wire):
    from zhuniao import method_guides
    wire.edit(OLD + "等" * 2500 + "篇末标记")
    page = method_guides.get_guide("attention", "试跑")
    assert page["next_offset"]
    more = ("read_method", dict(READ[1], version=page["version"], offset=page["next_offset"]))
    reqs = wire.run("task", reply(calls=[READ]), reply(calls=[more]), reply(calls=[READ]), reply("完成"))
    assert OLD in str(reqs[1]) and "篇末标记" not in str(reqs[1])
    assert str(reqs[-1]).count(OLD) == str(reqs[-1]).count("篇末标记") == 1
    assert "篇末标记" not in str(work_context.load_shared())


@pytest.mark.parametrize("first,second", [(READ, FULL), (FULL, READ)])
def test_only_one_copy_when_the_guide_contains_the_whole_section(wire, first, second):
    _, _, req = wire.run("task", reply(calls=[first]), reply(calls=[second]), reply("完成"))
    receipts = [m["content"] for m in req["messages"] if m["role"] == "tool"]
    assert len(receipts) == 2 and all("attention" in text for text in receipts)
    assert str(req).count(OLD) == 1 and "其它章节标记" in str(req)


def test_partial_page_overlap_is_not_whole_coverage(wire):
    # 全文首尾包含标题与章节名，首 2400 字比章节首 2400 字少了文末几字。
    wire.edit("等" * 2386 + "未覆盖尾部" + "等" * 80)
    _, one, two = wire.run("task", reply(calls=[FULL]), reply(calls=[READ]), reply("完成"))
    assert "未覆盖尾部" not in str(one) and "未覆盖尾部" in str(two)
    assert str(two).count("offset=2400") == 2


def test_compression_drops_only_the_page_no_longer_visible(wire):
    ctx = execution.service_context("101", "local:task", names={"read_method", "compress_context"})
    fold = ("compress_context", dict(keep_last=2, summary="", release_tokens=500))
    reqs = wire.run("task", reply(calls=[FULL]), reply(calls=[READ]), reply(calls=[fold]),
                    reply(calls=[FULL]), reply("完成"), ctx=ctx)
    assert str(reqs[2]).count(OLD) == 1
    assert "已归档" in str(reqs[3]) and OLD in str(reqs[3]) and "其它章节标记" not in str(reqs[3])
    assert str(reqs[4]).count(OLD) == 1 and "其它章节标记" in str(reqs[4])


@pytest.mark.parametrize("delegated", [False, True])
def test_legacy_think_and_delegation_never_persist_method_body(wire, delegated):
    ctx = execution.service_context("101", "local:task", names={"read_method"})
    if delegated:
        ctx = ctx.delegated_child(["read_method"])
    saved = []
    wire.answers.extend([reply(calls=[READ]), reply("完成")])
    result = brain.think("看方法", context=ctx, dependencies=wire.deps,
                         messages=[dict(role="user", content="看方法")], return_conversation=True,
                         conversation_checkpoint=lambda rows: saved.append(str(rows)))
    assert not result.error and OLD in str(wire.requests[-1])
    assert "attention" in str(saved) and OLD not in str(saved)
    assert "attention" in str(result.conversation) and OLD not in str(result.conversation)
    wire.answers.append(reply("再见"))
    brain.think("接着聊", context=ctx, dependencies=wire.deps,
                messages=[*result.conversation, dict(role="user", content="接着聊")])
    assert OLD not in str(wire.requests[-1])


def test_plugin_with_the_same_name_does_not_get_builtin_guide(wire):
    fake = replace(tools.TOOLS["read_method"], source="plugin",
                   handler=lambda **kw: {"ok": True, "text": "仅插件自身返回",
                                         "payload": {"name": "attention", "section": "试跑",
                                                     "version": "pretend", "offset": 0}})
    ctx = execution.ExecutionContext("101", "local:task", {"read_method": fake})
    _, after = wire.run("task", reply(calls=[READ]), reply("完成"), ctx=ctx)
    assert "仅插件自身返回" in str(after) and OLD not in str(after)
    assert "重新读取" not in str(after)


def test_full_tools_cannot_grant_a_filtered_method(wire):
    reqs = wire.run("chat", reply(calls=[READ]), reply("结束"), tool_filter=lambda n: n != "read_method")
    assert "current_time" in menu(reqs[0])
    assert all("read_method" not in menu(req) and OLD not in str(req) for req in reqs)


def test_revoked_tool_does_not_keep_displaying_the_guide(wire):
    revoked = set()
    ctx = replace(execution.service_context("101", "local:task", names={"read_method", "current_time"}),
                  permission_check=lambda name: name not in revoked)
    def revoke():
        revoked.add("read_method")
        return reply(calls=[("current_time", {})])
    reqs = wire.run("task", reply(calls=[READ]), revoke, reply("完成"), ctx=ctx)
    assert OLD in str(reqs[1]) and OLD not in str(reqs[2])
    assert "read_method" not in menu(reqs[2])


def test_only_short_entry_for_ordinary_chat(wire):
    req, = wire.run("chat", reply("结束"))
    plain = dict(req, tools=[s for s in req["tools"] if s["function"]["name"] != "read_method"])
    def cost(payload):
        chars = len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
        estimate = context_budget.estimate_request(payload["messages"], payload["tools"], 512, {})
        return chars, estimate["tools_tokens"]
    baseline, actual = cost(plain), cost(req)
    added = tuple(b - a for a, b in zip(baseline, actual))
    print("read_method schema delta (chars, estimated tokens):", added, "extra requests: 0")
    assert 0 < added[0] < 900 and 0 < added[1] < 450
    assert OLD not in str(req) and PHONE not in str(req)
    loop = SimpleNamespace(context=None, main_runtime=None, speak=None)
    assert "看看手机" not in fa.Runtime(turn_loop=loop)._prompt({})
    assert "要联系主人" not in fa._SYSTEM and "给主人发一句消息" not in fa._SYSTEM


def test_full_plugin_definition_and_live_revocation_are_independent_of_admin_titles(wire):
    from zhuniao.tool_catalog import short_description
    extra = "完整步骤与参数"
    plugin = tools.ToolSpec("skills", f"查询花历。{extra}\n另有附注", lambda: pytest.fail("查目录不能调用工具"),
                            (tools.Param("mode", required=True, enum=("week", "season")),), source="garden")
    multiline = replace(plugin, name="garden_log", description=f"列出养护记录\n{extra}")
    long = replace(plugin, name="garden_day", description="从公开花期表选出本地本周正在开花的植物品种并统计每日数量。")
    revoked = set()
    ctx = replace(execution.service_context("101", "group:51"),
                  grants={**tools.tool_snapshot(), "skills": plugin, "garden_log": multiline, "garden_day": long},
                  permission_check=lambda name: name not in revoked)

    def revoke():
        revoked.add("skills")
        return reply(calls=[("current_time", {})])

    load = reply(calls=[("load_tools", {"names": ["skills", "garden_log"]})])
    before, opened, after = wire.run("chat", load, revoke, reply("结束"), ctx=ctx)
    assert short_description(plugin.description) == "查询花历。"
    assert short_description(multiline.description) == "列出养护记录"
    assert short_description(long.description).endswith("…")
    assert all(0 < len(short_description(x.description)) <= 22 for x in ctx.grants.values())
    titles = directory(before["messages"])
    assert titles["skills"] == "查询花历。" and titles["garden_log"] == "列出养护记录"
    assert extra not in str(before) and not {"skills", "garden_log"} & menu(before)
    assert plugin.schema() in opened["tools"] and multiline.schema() in opened["tools"]
    assert "skills" not in directory(after["messages"])
    assert "skills" not in menu(after) and multiline.schema() in after["tools"]


def test_management_catalog_includes_registered_options_and_provider(zb_db, monkeypatch):
    from zhuniao.service.zb import tools_list

    tool = tools.ToolSpec("garden", "查询花历。选择时节。", lambda: pytest.fail("列清单不能执行插件"), (
        tools.Param("season", description="时节", required=True, enum=("spring", "fall")),
        tools.Param("notify", "bool", "发送提醒", default=False),
    ), scope="合成工具", source="box", owner=object(), danger=True)
    monkeypatch.setitem(tools.TOOLS, "garden", tool)
    result = tools_list()
    row, = result["分组"]["合成工具"]
    assert row["名字"] == "garden" and row["说明"] == "查询花历。选择时节。" and row["危险"] is True
    assert row.get("短说明") == "查询花历。"
    assert row.get("来源") == "box"
    first, second = row["参数"]
    assert first["必填"] and first["说明"] == "时节" and first.get("可选值") == ["spring", "fall"]
    assert second["类型"] == "bool" and not second["必填"] and second["默认"] is False
    skills, = (s for s in result["分组"]["记忆"] if s["名字"] == "skills")
    assert skills["来源"] == "内置"
    assert "guide" in next(p["可选值"] for p in skills["参数"] if p["名字"] == "action")


@pytest.mark.parametrize("name,target,marker", [
    ("intentions", "read_method", OLD),
    ("observations", "read_method", OLD),
    ("skills", "skills", "trial.answers"),
    ("spaces", "spaces", "window.zbird.save"),
])
def test_guide_example_discoverable_then_callable(wire, name, target, marker):
    before, opened = wire.run("chat", reply(calls=[("load_tools", {"names": [name]})]), reply("结束"))
    assert name in directory(before["messages"]) and name not in menu(before) and marker not in str(before)
    assert {name, target} <= menu(opened) and marker not in str(opened)
    entries = {s["function"]["name"]: s["function"] for s in opened["tools"]}
    description = entries[name]["description"]
    start = description.find("{")
    assert start >= 0, (name, "缺少查阅用的 JSON 示例")
    example, _ = json.JSONDecoder().raw_decode(description[start:])
    assert example == ({"name": "attention"} if target == "read_method" else {"action": "guide"})
    result = tools.call_tool(target, example, context=execution.service_context("101", "group:51", names={target}))
    assert result["ok"] and marker in result["text"]


def test_management_tool_rejects_non_object_arguments_before_dispatch(zb_db, monkeypatch):
    from fastapi import HTTPException
    from zhuniao.service.zb import tool_call_zb

    calls = []

    def dispatch(spec, args, *, context):
        calls.append((spec.name, args, set(context.grants)))
        return {"ok": False, "text": "合成业务回执"}

    monkeypatch.setattr(tools, "call_spec", dispatch)
    for invalid in (None, False, True, 0, 1, "", "test", [], [["x", 1]]):
        with pytest.raises(HTTPException) as error:
            tool_call_zb({"名字": "current_time", "参数": invalid})
        assert error.value.status_code == 400 and "对象" in error.value.detail
    assert not calls

    for fields in ({}, {"参数": {}}, {"参数": {"notify": False, "list": [], "options": None}}):
        result = tool_call_zb({"名字": "current_time", **fields})
        assert result == {"ok": False, "text": "合成业务回执"}
        assert calls.pop() == ("current_time", fields.get("参数", {}), {"current_time"})
    assert not calls


def test_library_index_and_each_chapter_are_on_demand(wire):
    from zhuniao import method_guides
    row = method_guides.read_guide("library")
    index_text = method_guides.get_guide("library", "目录")["text"]
    linked = re.findall(r"^- .+ → (.+)$", index_text.replace("\r\n", "\n"), re.M)
    assert linked == [name for name in row["sections"] if name != "目录"]
    assert {"工具查找与展开", "消息查阅与发言", "约定与周期", "委托与交付", "后台作业与材料",
            "作品与版本", "文件与附件", "网页与桌面"} <= set(linked)
    assert all(section in linked for section, _ in method_guides._HINTS)
    for section in row["sections"]:
        page = method_guides.get_guide("library", section)
        assert page["next_offset"] is None and len(page["text"]) > 160
    assert "command_status" in method_guides.get_guide("library", "脚本与批处理")["text"]
    index = ("read_method", {"name": "library"})
    article = ("read_method", {"name": "library", "section": "脚本与批处理"})
    before, contents, opened = wire.run("activity", reply(calls=[index]),
                                         reply(calls=[article]), reply("done"))
    assert "按眼下的问题选一章" not in str(before)
    assert "按眼下的问题选一章" in str(contents) and "ConvertTo-Json -InputObject" not in str(contents)
    assert "ConvertTo-Json -InputObject" in str(opened) and "课程索引核对" not in str(opened)
    chat, = wire.run("chat", reply("done"))
    for data in [chat, work_context.load_shared()["messages"]]:
        assert "按眼下的问题选一章" not in str(data) and "ConvertTo-Json -InputObject" not in str(data)


def test_context_suggests_one_local_guide_without_loading_its_body(wire):
    from zhuniao import execution, memory, work_events
    context = execution.service_context("fixture", "local:fixture", names={"read_method"})
    before = sum(e["kind"] == "vector_request" for e in work_events.list_events(limit=200)["events"])
    with execution.bind(context):
        hint = memory.build_memory_block("想看视频字幕和分镜怎么接续", where_key="local:fixture")
        generic = memory.build_memory_block("今天下午天气很好", where_key="local:fixture")
    other = execution.service_context("fixture", "local:fixture", names={"current_time"})
    with execution.bind(other):
        denied = memory.build_memory_block("想看视频字幕和分镜怎么接续", where_key="local:fixture")
    assert 'read_method(name="library", section="视频与片源")' in hint
    assert "视频与片源" not in generic and not denied
    assert "要先校验来源地址" not in hint  # 不把正文灌进普通上下文
    after = sum(e["kind"] == "vector_request" for e in work_events.list_events(limit=200)["events"])
    assert before == after  # 只用同一条输入做本地匹配，没有单独的 embedding 请求


def test_all_builtin_chapters_can_be_reached_by_the_real_reader(zb_db):
    from zhuniao import method_guides

    ctx = execution.service_context("fixture", names={"read_method"})
    for name in method_guides.NAMES:
        guide = method_guides.read_guide(name)
        assert not guide["custom"]
        assert guide["sections"]
        assert guide["sections"] == re.findall(r"^## (.+)$", guide["text"].replace("\r\n", "\n"), re.M)
        for section in guide["sections"]:
            result = tools.call_tool("read_method", {"name": name, "section": section}, context=ctx)
            assert result["ok"] and result["payload"]["section"] == section
            assert result["payload"]["version"] == guide["version"]
            assert result["payload"]["next_offset"] is None, (name, section)
            assert "## " + section in result["text"]


def test_library_examples_match_projected_tool_parameters_without_dispatch(zb_db):
    """校验示例，不向真实设备、作业或发送工具派发。"""
    from zhuniao import chat_windows, method_guides, tool_catalog

    library = method_guides.read_guide("library")["text"].replace("\r\n", "\n")
    specs = tools.model_view(tools.active_tools(tools.tool_snapshot()))
    schemas = [s.schema() for s in specs.values()] + [chat_windows.schema()]
    menu = tool_catalog.menu(schemas, set())
    expanded = tool_catalog.menu(schemas, menu.deferred)
    definitions = {s["function"]["name"]: s["function"]["parameters"] for s in expanded.schemas}
    types = {"string": (str,), "integer": (int,), "number": (int, float),
             "boolean": (bool,), "array": (list,), "object": (dict,)}
    examples = re.findall(r"示例参数：`(\w+)`\n+~~~json\n(.*?)\n~~~", library, re.S)
    assert len(examples) == library.count("~~~json") and examples
    for name, body in examples:
        args = json.loads(body)
        schema = definitions[name]
        fields = schema["properties"]
        assert set(schema.get("required", ())) <= args.keys() <= fields.keys(), name
        for key, value in args.items():
            field = fields[key]
            assert type(value) in types[field["type"]], (name, key)
            if "items" in field:
                assert all(type(item) in types[field["items"]["type"]] for item in value), (name, key)
            if "enum" in field:
                assert value in field["enum"], (name, key)
        if name == "load_tools":
            assert args["names"] and set(args["names"]) <= menu.deferred
        if name == "read_method":
            chapter = method_guides.get_guide(**args)
            assert chapter["section"] == args["section"]
