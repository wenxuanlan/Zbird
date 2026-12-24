"""合成文件、真实工具和主会话，检查送给模型的副本，而非只测工具返回。"""
from dataclasses import replace
from hashlib import sha256

import pytest

from test_daily_impressions_runtime import reply
from test_main_session import context
from test_video_continuity import _event, _plain
from zhuniao import brain, config, work_context, work_events
from zhuniao.chat_windows import ChatWindows
from zhuniao.tools import TOOLS, workspace


@pytest.fixture
def desk(zb_db):
    root = zb_db / "fixture"
    root.mkdir()
    config.patch_config({"workspace_dir": str(root)}, persist=False)
    path = root / "notes.md"
    path.write_bytes(b"first731\nsecond731\nthird731\nfourth731\nfifth731")
    session = brain.MainSession()
    session.windows = ChatWindows()
    ctx = context("reader", "local:fixture", {n: TOOLS[n] for n in ("read_file", "search_files", "current_time")})
    try:
        yield session, ctx, path
    finally:
        session.close()


def read(offset, limit):
    return "read_file", dict(path="notes.md", offset=offset, limit=limit)


def test_same_version_unions_overlaps_without_filling_gaps(desk):
    session, ctx, path = desk
    digest = sha256(path.read_bytes()).hexdigest()
    _, first, combined, again = _event(session, ctx, reply(calls=[read(1, 2)]),
                                      reply(calls=[read(2, 2), read(3, 2), read(5, 1)]),
                                      reply(calls=[read(2, 1)]), reply("完成"))
    assert "first731" in _plain(first) and "second731" in _plain(first)
    combined_text = _plain(combined)
    assert "first731" not in combined_text
    assert all(combined_text.count(line) == 1 for line in
               ("second731", "third731", "fourth731", "fifth731")), combined_text
    again_text = _plain(again)
    assert all(again_text.count(line) == 1 for line in ("second731",))
    assert all(again_text.count(line) == 0 for line in ("first731", "third731", "fourth731", "fifth731"))
    assert "行 2/5" in again_text and again_text.count(digest) == 1
    stored = work_context.load_shared()["messages"]
    assert "second731" not in str(stored) and len([m for m in stored if m["role"] == "tool"]) == 5
    fresh, = _event(session, replace(ctx, id="another"), reply("其他输入"))
    assert _plain(fresh).count("second731") == 1 and "上次已读" in _plain(fresh)
    records = [e["details"] for e in work_events.list_events()["events"]
               if e["details"].get("phase") == "file_material"]
    assert any(r["merged_lines"] == 5 and r["shown_lines"] == 4 for r in records)
    assert all(e["text"] == "" and "path" not in e["details"] for e in work_events.list_events()["events"]
               if e["details"].get("phase") == "file_material")


def test_search_body_continues_without_polluting_shared_history(desk):
    session, ctx, _ = desk
    _, found, later = _event(session, ctx, reply(calls=[("search_files", {"query": "731"})]),
                             reply(calls=[("current_time", {})]), reply("完成"))
    assert "notes.md:2" in _plain(found) and "second731" in _plain(found)
    assert _plain(later).count("second731") == 1 and "second731" not in str(work_context.load_shared())


@pytest.mark.parametrize("change", ["edit", "revoke", "workspace", "archive", "idle"])
def test_revalidate_visible_receipt_and_source(desk, change):
    session, ctx, path = desk
    allowed = [True]
    ctx = replace(ctx, permission_check=lambda name: allowed[0] or name == "current_time")
    def update():
        if change == "edit":
            path.write_bytes(b"replacement731")
        if change == "workspace":
            config.patch_config({"workspace_dir": str(path.parent / "other")}, persist=False)
        if change == "revoke":
            allowed[0] = False
    from test_main_session import submit
    from zhuniao.tools import call_spec
    seen = []
    def model(messages, **kw):
        seen.append(_plain(messages))
        if len(seen) == 1:
            return reply(calls=[read(1, 3)])
        if len(seen) == 2:
            update()
        if change == "archive" and len(seen) == 3:
            return reply(calls=[("compress_context", {"summary": "", "keep_last": 2, "release_tokens": 500})])
        if change == "edit" and len(seen) == 3:
            return reply(calls=[read(1, 3)])
        return reply(calls=[("current_time", {})]) if len(seen) < 5 else reply("结束")
    if change == "archive":
        ctx = replace(ctx, grants={**ctx.grants, "compress_context": TOOLS["compress_context"]})
    submit(session, "材料", ctx, model, call_spec, memory_block="")
    for _ in range(6):
        step = session.advance()
        if step.idle:
            break
    assert step.idle and not step.settled[0].thought.error
    assert "second731" in seen[1] and ("second731" in seen[4]) == (change == "idle")
    if change == "archive":
        assert work_context.load_shared()["archives"]
        assert "second731" in seen[2] and "second731" not in seen[3]
    elif change != "idle":
        assert "second731" not in seen[2]
    if change == "edit":
        assert "replacement731" not in seen[2] and "replacement731" in seen[3]


def test_old_successful_pages_fold_only_on_wire(desk):
    session, ctx, _ = desk
    original = []
    for i, (name, args) in enumerate((read(1, 2), ("search_files", dict(query="731")),
                                      read(0, 1))):
        result = getattr(workspace, name)(**args)
        original.extend([dict(role="assistant", tool_calls=[dict(id=str(i), function=dict(name=name, arguments="{}"))]),
                         dict(role="tool", name=name, tool_call_id=str(i), content=result["text"])])
    work_context.save_shared(original, expected_revision=0)
    projected, = _event(session, ctx, reply("完成"), text="普通输入")
    assert "second731" not in str(projected) and "正整数" in str(projected), projected
    assert "second731" in str(work_context.load_shared())
    assert [m["tool_call_id"] for m in projected if m["role"] == "tool"] == ["0", "1", "2"]

def test_last_page_follows_open_main_across_windows_but_expires_with_its_grant(desk):
    session, ctx, _ = desk
    live = [True]
    original = replace(ctx, approval_source="open:tool-policy", skill_origin="activity:fixture",
                       permission_check=lambda name: live[0] or name != "search_files")
    _event(session, original, reply(calls=[("search_files", {"query": "731"})]), reply("done"))
    later = replace(ctx, approval_source="open:tool-policy", actor="peer", where_key="private:9")
    restricted = replace(later, skill_origin="task:another")
    assert "second731" not in _plain(_event(session, restricted, reply("work"))[0])
    assert "second731" in _plain(_event(session, later, reply("continue"))[0])
    live[0] = False
    assert "second731" not in _plain(_event(session, later, reply("revoked"))[0])
    live[0] = True
    assert "second731" not in _plain(_event(session, later, reply("still revoked"))[0])


def test_last_page_is_optional_under_budget_pressure(desk, monkeypatch):
    from zhuniao import context_budget
    session, ctx, _ = desk
    _event(session, ctx, reply(calls=[read(1, 2)]), reply("done"))
    real = context_budget.estimate_request
    def limited(messages, *a, **kw):
        result = real(messages, *a, **kw)
        if "second731" in _plain(messages):
            result["occupancy"] = 2
        return result
    with monkeypatch.context() as m:
        m.setattr(context_budget, "estimate_request", limited)
        assert "second731" not in _plain(_event(session, ctx, reply("tight"))[0])
    assert "second731" in _plain(_event(session, ctx, reply("room"))[0])
