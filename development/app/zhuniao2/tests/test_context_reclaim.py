"""Synthetic model, budget and archive checks; only temporary workspaces."""
import json
from types import SimpleNamespace

import pytest

from zhuniao import brain, context_budget as budget, execution, tools, work_context as wc


class Config(dict):
    __getattr__ = dict.get


def history(n):
    return [dict(role="user", content=f"old-{idx} " + "文" * 1000) for idx in range(n)]


def run(n, window, **args):
    wc.save_shared(history(n), 0)
    seen = []
    cfg = Config(llm_temperature=.1, llm_max_tokens=2400, llm_context_fallback=window)
    ctx = execution.service_context("fixture", "local:desktop", names={"compress_context"})

    def model(messages, **kw):
        seen.append(messages)
        msg = {"role": "assistant", "content": "done"}
        if len(seen) == 1:
            msg.update(content="", tool_calls=[dict(id="fold", type="function", function=dict(
                name="compress_context", arguments=json.dumps(args)))])
        return {"choices": [{"message": msg}], "usage": {
            "prompt_tokens": 16000 if len(seen) == 1 else 11000, "completion_tokens": 20,
            "prompt_cache_hit_tokens": 4000 if len(seen) == 1 else 0}}

    def dispatch(spec, args, **kwargs):
        return tools.call_spec(spec, args, audit=lambda *a, **k: None, **kwargs)

    deps = SimpleNamespace(config=cfg, chat=model, dispatch=dispatch,
                           compose=lambda text, **kw: [dict(role="system", content="fixed"),
                                                       dict(role="user", content=text)])
    out = brain.think("current", context=ctx, dependencies=deps, max_rounds=3)
    assert not out.error and out.calls[0]["ok"], (out.error, out.calls)
    return seen, wc.load_shared()


def test_low_pressure_old_keep_last_does_not_empty_the_desk(zb_db):
    seen, state = run(16, 38000, keep_last=2)
    assert not any("【上下文预算提示】" in str(m) for m in seen[0])
    assert state["archives"] == [], str(state["archives"])
    assert "old-0 " in str(seen[1]), [m["content"][:18] for m in seen[1]]
    assert "未归档" in str(seen[1])


def test_one_request_reclaims_only_enough_and_records_measured_followup(zb_db):
    seen, state = run(16, 26000, keep_last=2)
    assert "【上下文预算提示】" in str(seen[0])
    assert "请用 compress_context" not in str(seen[0])
    assert "old-0 " not in str(seen[1]) and "old-9 " in str(seen[1])
    archive, = state["archives"]
    m = archive["budget"]
    assert m["trigger"] == "after_hint" and m["window"] == 26000
    assert m["input_actual"] == 16000 and m["cached_actual"] == 4000
    assert m["next_input_actual"] == 11000 and m["next_cached_actual"] == 0
    assert 0.54 <= m["remaining_estimate"] / 26000 <= .60
    assert m["next_total_estimate"] > 0 and m["output_reserve"] == 2400
    assert "current" in str(seen[1])
    assert "old-0 " not in str(m)


def test_model_can_volunteer_a_small_amount_below_target(zb_db):
    seen, state = run(16, 850000, release_tokens=1200)
    item, = state["archives"]
    assert item["count"] == 2 and item["budget"]["trigger"] == "model"
    assert "old-1 " not in str(seen[1]) and "old-2 " in str(seen[1])


def test_projected_groups_ignore_hidden_windows_and_keep_video(zb_db):
    msgs = history(1) + [dict(role="user", content="video", source={"kind": "video_submission_receipt"}),
        dict(role="user", content="different window"),
        dict(role="assistant", tool_calls=[dict(id="a", function=dict(name="read_file", arguments="{}"))]),
        dict(role="tool", content="old reply", tool_call_id="a")] + history(4)
    wc.save_shared(msgs, 0)
    old = wc.load_shared()
    plan = budget.Reclaim({i: 3000 for i in range(len(msgs)) if i != 2},
                          dict(window=30000, total_estimate=23000, safety_tokens=1900, output_reserve=2400),
                          "local:desktop")
    done = wc.compress(wc.SHARED_OWNER, wc.SHARED_SESSION, "", keep_last=2,
                       expected_revision=old["revision"], reclaim=plan)
    assert done["messages"] == msgs[1:3] + msgs[5:]
    wc._normalize_messages(done["messages"])
    assert wc.read_archive(wc.SHARED_OWNER, wc.SHARED_SESSION, done["archive_id"])["messages"] == [msgs[0], *msgs[3:5]]
    assert wc.restore(wc.SHARED_OWNER, wc.SHARED_SESSION, done["archive_id"],
                      expected_revision=done["revision"])["messages"] == msgs


def test_policy_and_unknowns():
    cap = budget.capacity({})
    assert cap["hint_percent"] == 75 and cap["target_percent"] == 60
    assert not budget.needs_hint({"occupancy": .74999}) and budget.needs_hint({"occupancy": .75})
    assert budget.request_usage({}, 12)["cached_actual"] is None
    assert budget.request_usage(10, 12)["cached_actual"] is None
