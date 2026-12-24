"""2.6 regression cases. Only temporary files, synthetic data and fake transports."""
import json
from pathlib import Path
import runpy
from types import SimpleNamespace

import pytest

from zhuniao import db, execution, memory, outbound_gate, people
from zhuniao.tools import TOOLS, call_tool, net, qq_extras, system


def invoke(name, **args):
    context = execution.service_context("101", "group:7", names=[name])
    return call_tool(name, args, context=context)


def test_literal_memory_forget_keeps_global_and_other_groups(zb_db):
    for scope, text in [("group:7", "原文 %_"), ("group:7", "不匹配"), ("", "全局 %_"), ("group:8", "另一组 %_")]:
        memory.remember(text, where_key=scope)
    assert invoke("forget_memory", keyword="%_", where="group:7")["ok"]
    assert {r["content"] for r in db.rows("SELECT content FROM memories")} == {"不匹配", "全局 %_", "另一组 %_"}
    assert not invoke("forget_memory", keyword="全局", where="  ")["ok"]
    assert not invoke("forget_memory", keyword="全局")["ok"]
    assert not invoke("forget_memory", keyword="全局", where_key="group:7")["ok"]
    assert db.scalar("SELECT count(*) FROM memories") == 3
    assert invoke("forget_memory", keyword="全局", where="*")["ok"]
    assert db.scalar("SELECT count(*) FROM memories") == 2


def test_ambiguous_pending_owner_cannot_clear_everyone(zb_db):
    for uid in ("201", "202"):
        people.touch(uid, "同名")
        people.add_pending(uid, "示例事项")
    for name in ("同名", "%", "同"):
        assert not invoke("forget_promise", person=name, keyword="")["ok"]
    assert not invoke("forget_promise", person="201")["ok"]
    assert all("示例事项" in people.get(uid)["pending"] for uid in ("201", "202"))
    assert invoke("forget_promise", person="201", keyword="示例")["ok"]
    assert people.get("201")["pending"] == "[]" and "示例事项" in people.get("202")["pending"]


def test_legacy_uid_and_matching_nickname_must_not_cross(zb_db):
    people.touch("fixtureA", "青竹")
    people.add_pending("fixtureA", "第一件")
    people.touch("202", "小林", nickname="fixtureA")
    people.add_pending("202", "第二件")
    assert not invoke("forget_promise", person="fixtureA", keyword="")["ok"]
    assert "第一件" in people.get("fixtureA")["pending"]
    assert "第二件" in people.get("202")["pending"]
    people.touch("fixtureB", "小山")
    people.add_pending("fixtureB", "第三件")
    assert invoke("forget_promise", person="fixtureB", keyword="")["ok"]
    assert people.get("fixtureB")["pending"] == "[]"


def test_management_exposes_explicit_empty_contract(zb_db):
    from zhuniao.service.zb import tools_list
    tools = {s["名字"]: s for group in tools_list()["分组"].values() for s in group}
    fields = {p["名字"]: p for p in tools["write_file"]["参数"]}
    assert fields["content"]["必填"] and fields["content"]["允许空串"]
    assert not fields["path"].get("允许空串")


def test_muting_is_addressed_not_inferred(zb_db):
    for args in ({}, {"where": "group:"}, {"where": "  "}, {"where": "private:abc"}):
        assert not invoke("mute", **args)["ok"]
    assert not invoke("list_mutes")["payload"]["列表"]
    assert invoke("mute", where="group:8", qq="201")["ok"]
    item, = invoke("list_mutes")["payload"]["列表"]
    assert item["会话"] == "group:8"
    assert invoke("unmute", id=item["id"])["ok"]
    assert not invoke("list_mutes")["payload"]["列表"]


def test_omitted_is_not_explicit_empty(zb_db, monkeypatch):
    calls = []
    def fake(action, params, **kw):
        calls.append((action, params))
        return {"status": "ok", "retcode": 0, "data": {}}
    monkeypatch.setattr(qq_extras, "_llbot_raw", fake)
    with outbound_gate.standalone_session():
        for args in ({}, {"long_nick": None}):
            assert not invoke("qq_longnick", **args)["ok"]
        assert invoke("qq_longnick", long_nick="")["ok"]
    assert calls == [("set_self_longnick", {"longNick": ""})]


@pytest.mark.parametrize("name, field", [
    ("free_activity_goal", "goal"), ("qq_friend_remark", "remark"), ("qq_group_remark", "remark"),
    ("qq_custom_face_modify", "desc"), ("qq_set_group_name", "group_name"),
    ("qq_set_group_special_title", "special_title"), ("qq_longnick", "long_nick"),
    ("write_file", "content"), ("edit_file", "new_string"), ("preview_file_edit", "new_string"),
    ("activity_note_write", "content"), ("activity_note_edit", "content"), ("mute", "where"),
])
def test_required_on_wire(name, field):
    assert field in TOOLS[name].schema()["function"]["parameters"].get("required", [])


def test_omitted_file_content_cannot_replace_existing_file(zb_db, tmp_path):
    from zhuniao import config, work_grants
    config.patch_config({"workspace_dir": str(tmp_path / "work")}, persist=False)
    if "work_permission_mode" in config.DEFAULTS:
        config.patch_config({"work_permission_mode": "workspace-write"}, persist=False)
    made = invoke("write_file", path="example.txt", content="keep")
    args = dict(path="example.txt", expected_sha256=made["payload"]["sha256"])
    assert not invoke("write_file", **args)["ok"]
    assert not invoke("edit_file", old_string="keep", **args)["ok"]
    assert (tmp_path / "work" / "example.txt").read_text() == "keep"
    assert invoke("edit_file", old_string="keep", new_string="", **args)["ok"]
    assert (tmp_path / "work" / "example.txt").read_text() == ""
    assert {"package_project", "create_project"} <= work_grants.WRITE_TOOLS


def test_project_actions_follow_file_policy_not_material_source(zb_db):
    from zhuniao import config
    readonly = config.get_config().get("work_permission_mode") == "read-only"
    for source in ("private:101", "group:7", "local:inbox", "fixture-activity"):
        ctx = execution.service_context("fixture", source)
        for name in ("write_file", "edit_file", "move_file", "trash_file", "restore_file",
                     "create_project", "package_project"):
            assert ctx.permits(TOOLS[name]) is not readonly
        assert ctx.permits(TOOLS["read_file"])


def test_memory_helpers_and_activity(zb_db):
    assert invoke("list_people")["ok"]
    assert invoke("my_rules")["ok"]
    assert invoke("write_diary", content="周末散步示例")["ok"]
    assert "周末散步示例" in invoke("read_diary")["text"]
    assert invoke("keep_corpus", content="春日清晨散步的示例语料")["ok"]
    assert "春日清晨散步" in invoke("read_corpus", query="春日清晨散步")["text"]
    assert not invoke("free_activity_rest", seconds=3601)["ok"]


def test_gallery_and_cache(zb_db, tmp_path, monkeypatch):
    from PIL import Image
    path = tmp_path / "sample.png"
    Image.new("RGB", (3, 3)).save(path)
    assert invoke("save_to_gallery", path=str(path), reason="合成样本")["ok"]
    assert "合成样本" in invoke("see_gallery")["text"]
    assert "图库 1 张" in invoke("face_stats")["text"]
    monkeypatch.setattr(net, "_bgm_calendar", lambda: [{"weekday": {"id": 1}, "items": [{"name": "样本节目"}]}])
    assert "样本节目" in invoke("anime_schedule", when="season")["text"]
    monkeypatch.setattr(net, "fetch", lambda *a, **k: "<title>样本网页</title>example")
    assert invoke("web_read", url="https://fixture.invalid/")["ok"]
    assert "样本网页" in invoke("web_cache_list")["text"]


@pytest.mark.parametrize("name,args", [
    ("phone_key", {"key": "home"}), ("phone_text", {"text": "demo"}),
    ("phone_open_app", {"app": "fixture"}), ("phone_swipe", {}),
])
def test_device_offline_never_claims_success(zb_db, monkeypatch, name, args):
    monkeypatch.setattr(system, "_phone_ready", lambda: (False, "OFFLINE"))
    monkeypatch.setattr(system, "_adb_run", lambda *a, **k: pytest.fail("unexpected device call"))
    result = invoke(name, **args)
    assert not result["ok"] and "OFFLINE" in result["text"]


def test_catalog_and_counts_after_profile_retirement(zb_db):
    from zhuniao import tools
    before = set(tools.names())
    db.meta_set("person_migration_done_v1", "1")
    active = set(tools.names())
    assert before - active == {"note_person", "read_impressions", "forget_promise", "impression_study_add"}
    assert tools.count() == len(active)
    assert {n for items in tools.by_scope().values() for n in items} == active


def test_recall_missing_scope_is_an_input_error(zb_db):
    from fastapi import HTTPException
    from zhuniao.service.zb import memory_recall
    with pytest.raises(HTTPException) as exc:
        memory_recall(where="")
    assert exc.value.status_code == 400


@pytest.mark.parametrize("statuses, expected", [
    ([], ""), (["rejected"], "rejected"), (["confirmed", "confirmed"], "confirmed"),
    (["confirmed", "unknown", "blocked"], "unknown"), (["confirmed", "not_sent"], "partial"),
    (["blocked", "confirmed"], "partial"), (["confirmed", "rejected"], "partial"),
])
def test_multiple_send_receipts(statuses, expected):
    from zhuniao import loop
    assert loop._delivery_status([{"status": s} for s in statuses]) == expected


def test_single_send_stopped_after_confirmed_prefix():
    from zhuniao import loop
    assert loop._delivery_status([{"status": "blocked", "已确认段": ["A"]}]) == "partial"


@pytest.mark.parametrize("name", [
    "send_message", "send_image", "send_sticker", "send_voice", "owner_push", "qq_forward", "send_file",
])
def test_turn_does_not_import_outbound_details_without_destination_evidence(name):
    from zhuniao.brain import Thought
    call = dict(name=name, ok=True, emitted=True, args={"where": "group:7"}, text="私下配话")
    thought = Thought(calls=[call])
    assert not thought.memory_reply(where="group:7")
    call["raw"] = {"目标" if name == "qq_forward" else "where": "private:8"}
    assert not thought.memory_reply(where="group:7")
    assert "私下配话" in thought.memory_reply(where="private:8")


def plugin_main(name):
    return runpy.run_path(str(Path(__file__).resolve().parents[3] / "plugins" / name / "main.py"))


def test_voice_group_alias_uses_same_media_address_contract(tmp_path):
    voice = plugin_main("org.zhuniao.voice")["Voice"](
        SimpleNamespace(paths=SimpleNamespace(config_dir=tmp_path), state="ACTIVE"))
    for args in ({"group_id": "7"}, {"where": "group:7"}):
        assert voice.send_voice("示例", where_key="local:desktop", **args)["error_code"] == "desktop_boundary"
        assert voice.send_voice("示例", where_key="private:8", **args)["error_code"] == "voice_not_configured"
    for invalid in (True, 7, "７", "0", " 7"):
        assert voice.send_voice("示例", group_id=invalid, where_key="private:8")["error_code"] == "invalid_where"


def test_archive_hits_keep_valid_json_and_resume_at_first_omitted_message(monkeypatch):
    module = plugin_main("org.zhuniao.context-detail")
    monkeypatch.setattr(module["tools"], "_bound_call",
                        lambda _: ({"store_owner": "fixture", "store_session": "test"}, ""))
    rows = [{"content": "needle" + '"斜线\\' * 120} for _ in range(10)]
    wc = module["work_context"]
    monkeypatch.setattr(wc, "search_archives", lambda *a, **k: {
        "archives": [{"id": "a" * 32, "count": len(rows)}], "next_offset": None})
    monkeypatch.setattr(wc, "read_archive", lambda *a, offset, limit: {
        "total": len(rows), "messages": rows[offset:offset + limit]})
    cursor, found = {}, []
    while cursor is not None:
        page = module["search_context_details"]("needle", limit=10, **cursor)
        assert page["ok"] and len(page["text"]) <= 3600
        data = json.loads(page["text"].split("\n", 1)[1])
        assert data == page["payload"] and data["hits"]
        found.extend(hit["message_offset"] for hit in data["hits"])
        cursor = data["cursor"]
        assert cursor is None or cursor["message_offset"] == len(found) < len(rows)
    assert found == list(range(len(rows)))


def test_plugin_cannot_shadow_native_chat_inbox():
    from zhuniao.plugins import PluginContext
    ctx = PluginContext("fixture")
    with pytest.raises(ValueError, match="chat_inbox"):
        ctx.register_tool("chat_inbox", "fixture", [], lambda: None)
    assert ctx.poisoned and not ctx.stage
