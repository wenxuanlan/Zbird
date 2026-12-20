"""实际主会话、窗口、内置工具和协议，只有 HTTP 传输由合成响应代替。"""
from dataclasses import replace
import json
from types import SimpleNamespace

import pytest

from zhuniao import (brain, config, context_budget, execution, free_activity_runtime as fa,
                     intention_events, intentions, llm, paths, plugins, tools, work_context)
from zhuniao.chat_windows import ChatWindows
from test_chat_windows import item
from test_daily_impressions_runtime import reply, runtime


OLD = "只在展开后才显示的样本甲"
NEW = "修订后的样本乙"
READ = ("read_method", {"name": "attention", "section": "试跑"})
FULL = ("read_method", {"name": "attention"})


@pytest.fixture
def wire(runtime, monkeypatch):
    root = paths.get_paths().workspace_dir / "规范方法"
    root.mkdir(parents=True)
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
    assert ("load_tools" in menu(before)) == (source == "chat")
    assert OLD not in str(before) and "先 phone_dump" not in str(before)
    assert "先 phone_dump" not in str(after) and "其它章节标记" not in str(after)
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
    fold = ("compress_context", dict(keep_last=2, summary=""))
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


def test_load_tools_cannot_grant_a_filtered_method(wire):
    reqs = wire.run("chat", reply(calls=[("load_tools", dict(names=["read_method"]))]),
                    reply(calls=[READ]), reply("结束"), tool_filter=lambda n: n != "read_method")
    assert "load_tools" in menu(reqs[0])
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
    assert OLD not in str(req) and "先 phone_dump" not in str(req)
    loop = SimpleNamespace(context=None, main_runtime=None, speak=None)
    assert "看看手机" not in fa.Runtime(turn_loop=loop)._prompt({})
    assert "要联系主人" not in fa._SYSTEM and "给主人发一句消息" not in fa._SYSTEM
