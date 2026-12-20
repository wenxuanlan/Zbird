"""用真实主会话、真实工具与合成模型复核实际请求。"""
from zhuniao import db, execution, intentions, tools, work_context
from test_daily_impressions_runtime import reply, runtime


def test_current_intention_is_not_a_permanent_chat_receipt(runtime):
    old, new = "合成旧的约定甲", "合成新的约定乙"
    row = intentions.save({"body": old}, expected_revision=0, source="fixture")
    key = row["id"]
    ctx = execution.service_context("101", "private:101", names={"intentions"})
    steps = iter([reply(calls=[("intentions", dict(action="get", id=key))]),
                  reply(calls=[("intentions", dict(action="save", expected_revision=1,
                                                   record=dict(id=key, body=new)))]),
                  reply("完成")])
    wire = []
    def model(messages, **kw):
        wire.append((str(messages), kw["tools"]))
        return next(steps)
    runtime.model = model
    thought = runtime.submit_wait_sync("换个想法", context=ctx)
    assert not thought.error, thought.error
    spec = next(s["function"] for s in wire[0][1] if s["function"]["name"] == "intentions")
    assert spec["parameters"]["properties"]["record"]["type"] == "object"
    assert old in wire[1][0] and intentions.get(key)["body"] == new
    assert old not in wire[2][0] and "v2" in wire[2][0]
    assert all(text not in str(work_context.load_shared()["messages"]) for text in (old, new))
    assert tools.call_tool("intentions", dict(action="get", id=key), context=ctx)["ok"]
    assert new not in str(db.rows("SELECT args,result FROM tool_calls WHERE tool='intentions'"))
