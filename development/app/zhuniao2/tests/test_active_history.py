"""只用合成共享分段和真实工具绑定；没有模型、外发或历史调用重放。"""

import json
from dataclasses import replace

import pytest

from zhuniao import db, execution, task_scene, work_context as store
from zhuniao.tools import call_spec, tool_snapshot, work_context as tools

NAME = "read_context_archive"


@pytest.fixture
def session(zb_db):
    spec = tool_snapshot()[NAME]
    ctx = execution.ExecutionContext("owner", "private:owner", {NAME: spec})
    tools.bind_session(ctx.actor, ctx.where_key, shared=True)
    try:
        with execution.bind(ctx):
            yield ctx
    finally:
        tools.unbind_session()


def group(name="旧工具", text="结果", *, cid="C1", source=None, args=None):
    fn = {"name": name, "arguments": json.dumps(args or {}, ensure_ascii=False)}
    return [
        {"role": "assistant", "source": source or {}, "tool_calls": [
            {"type": "function", "id": cid, "function": fn}]},
        {"role": "tool", "tool_call_id": cid, "name": name, "content": text},
    ]


def read(**args):
    return call_spec(tool_snapshot()[NAME], {"scope": "active", **args})


def hits(query="", **args):
    result = read(query=query, **args)
    assert result["ok"] and "hits" in result["payload"], result
    assert len(result["text"]) <= 3000
    assert json.loads(result["text"]) == result["payload"]
    return result["payload"]["hits"]


def test_scope_defaults_to_formal_archive_and_active_reads_only_bound_store(session):
    store.save_shared(group(), 0)
    spec = tool_snapshot()[NAME]
    normal = call_spec(spec, {})
    assert normal["ok"] and normal["payload"]["archives"] == []
    assert not read(scope="other")["ok"]
    hit, = hits("旧工具", owner="other", session_id="other")
    assert hit["tools"] == ["旧工具"]
    assert not call_spec(spec, {"archive_id": hit["archive_id"]})["ok"]
    assert "active" in spec.schema()["function"]["parameters"]["properties"]["scope"]["enum"]


def test_literal_index_then_resume_one_group_across_append(session):
    original = group(text="行首\n" + "竹🌱" * 4100 + "行尾", args={"tid": "T.[3]"})
    store.save_shared([{"role": "user", "content": "前一组"}, *original], 0)
    hit, = hits("旧工具", limit=1)
    assert "行首" not in str(hit) and "行尾" not in str(hit)
    assert hits("t.[3]") == [hit] and hits("T.*") == []
    locator = hit["archive_id"]
    page = read(archive_id=locator, limit=1)
    assert page["ok"] and "低权威" in page["text"]
    assert page["payload"]["next_offset"] == 1 and page["payload"]["total"] == 2
    assert "前一组" not in page["text"]

    parts, char = [], 0
    for _ in range(10):
        page = read(archive_id=locator, offset=1, char_offset=char)
        assert page["ok"] and len(page["text"]) <= 3000
        parts.append(page["text"].split("\n")[1])
        cursor = page["payload"]
        if cursor["next_offset"] is None:
            break
        assert cursor["next_offset"] == 1 and cursor["next_char_offset"] > char
        char = cursor["next_char_offset"]
        if len(parts) == 1:
            store.append_shared([{"role": "user", "content": "追加的另一组"}], [])
    assert len(parts) > 1 and json.loads("".join(parts)) == original[1]
    assert hits("行尾") == [hit]


def test_archive_restore_and_replacement_invalidate_old_locators(session):
    original = group() + [{"role": "user", "content": "后续一"}, {"role": "user", "content": "后续二"}]
    revision = store.save_shared(original, 0)
    hit, = hits("旧工具")
    locator = hit["archive_id"]
    folded = store.compress(store.SHARED_OWNER, store.SHARED_SESSION, "", keep_last=2,
                            expected_revision=revision)
    assert not read(archive_id=locator)["ok"]
    assert call_spec(tool_snapshot()[NAME], {"archive_id": folded["archive_id"]})["ok"]
    restored = store.restore(store.SHARED_OWNER, store.SHARED_SESSION, folded["archive_id"],
                             expected_revision=folded["revision"])
    assert not read(archive_id=locator)["ok"]
    fresh, = hits("旧工具")
    store.save_shared(group(text="同位置不同内容"), restored["revision"])
    assert not read(archive_id=fresh["archive_id"])["ok"]


def test_limit_and_offsets_cannot_escape_a_group(session):
    store.save_shared(group() + group(cid="C2", text="隔壁"), 0)
    first, = hits(limit=1)
    locator = first["archive_id"]
    for args in ({"limit": 0}, {"limit": 51}, {"offset": True}, {"offset": -1}, {"offset": 99},
                 {"char_offset": 1}, {"archive_id": "bad"}, {"archive_id": locator, "offset": 2},
                 {"archive_id": locator, "char_offset": 5000}, {"archive_id": locator, "char_offset": -1},
                 {"archive_id": locator, "char_offset": 1.5}):
        result = read(**args)
        assert not result["ok"] and result["payload"] is None, args


def test_shared_binding_and_live_grant_required_even_for_direct_read(session):
    store.save_shared(group(), 0)
    hit, = hits()
    for ctx in (replace(session, actor="other"), replace(session, where_key="elsewhere"),
                session.child([NAME]), replace(session, permission_check=lambda name: False)):
        with execution.bind(ctx):
            assert not tools.read_context_archive(scope="active", archive_id=hit["archive_id"])["ok"]
    tools.bind_session(session.actor, session.where_key)
    assert not read()["ok"]
    tools.bind_session(store.SHARED_OWNER, store.SHARED_SESSION)
    with execution.bind(replace(session, actor=store.SHARED_OWNER, where_key=store.SHARED_SESSION)):
        assert not read()["ok"]
    tools.unbind_session()
    assert not read()["ok"]


def test_index_scans_past_unmatched_groups_and_pages_without_losing_hits(session):
    rows = [{"role": "user", "content": "无关"} for _ in range(60)]
    for i in range(44):
        rows.extend(group(name="匹配工具" + str(i) + "甲" * 45, cid=str(i)))
    store.save_shared(rows, 0)
    offset, seen = 0, []
    while offset is not None:
        result = read(query="匹配工具", offset=offset, limit=50)
        assert result["ok"] and len(result["text"]) <= 3000
        page = result["payload"]
        assert page.get("hits")
        seen.extend(h["archive_id"] for h in page["hits"])
        assert page["next_offset"] is None or page["next_offset"] > offset
        offset = page["next_offset"]
    assert len(seen) == len(set(seen)) == 44


def test_mixed_group_searches_only_projected_fields_by_call_id(session):
    src = {"job_id": "Job-76", "task_id": "T-53", "private": "隐藏来源", "kind": "assistant_draft"}
    head, result = group(text="可查的结果", source=src)
    head["content"] = "隐藏原稿"
    head["_provider_metadata"] = {"reasoning": "隐藏思考"}
    head["tool_calls"][0]["extra_content"] = {"signature": "隐藏签名"}
    calls, rest = head["tool_calls"], []
    for name in ("read_file", "search_files", NAME, "open_video", "recent_chat", "video_transcript"):
        private, answer = group(name, "隐藏旧页", cid=name, args={"query": "隐藏参数"})
        calls.extend(private["tool_calls"])
        answer.pop("name")
        rest.append(answer)
    store.save_shared([head, *reversed(rest), result,
                       {"role": "user", "content": "隐藏来信", "source": {"inbox_ids": [33]}},
                       {"role": "user", "content": "隐藏旧输入", "source": {"kind": "inbound_chat"}}], 0)
    hit, = hits("可查的结果")
    assert hits("job-76") == hits("T-53") == [hit]
    assert not hits("隐藏")
    page = read(archive_id=hit["archive_id"])
    assert page["ok"] and "可查的结果" in page["text"]
    assert "隐藏" not in str(page) and "_provider_metadata" not in str(page)


def test_legacy_qq_inputs_cannot_be_searched_or_read_by_guessing_position(session):
    store.save_shared([
        {"role": "user", "content": "未过滤群聊", "source": {"where_key": "group:11"}},
        {"role": "user", "content": "未过滤私聊", "source": {"where_key": "private:22", "uid": "22"}},
        *group(source={"where_key": "group:11"}),
    ], 0)
    store.append_delivery(event_id="sent", where_key="private:22", message_ids=[7],
                          text="确实外发", status="confirmed")
    assert not hits("未过滤")
    hit, = hits("旧工具")
    assert hits("确实外发")
    assert [role["role"] for role in hits()] == ["assistant", "user"]
    for pos in (0, 1, 3):
        locator = hit["archive_id"].rsplit(":", 1)[0] + ":" + str(pos)
        assert not read(archive_id=locator)["ok"]


def test_file_receipt_keeps_only_persisted_version_and_line_range_not_body_or_audit(session):
    first = "已读文件 报告.md，版本 0123456789ab，行 2-4/8；next_offset=5。需要时可按此位置重新 read_file。"
    second = "已查阅文件 报告.md，版本 abcdef012345，行 1/9。需要时按原文件位置重读；这份上下文只保留定位。"
    store.save_shared(group("read_file", first, args={"path": "隐藏参数"})
                      + group("read_file", second, cid="other")
                      + group("read_file", "已读文件 隐藏正文", cid="body")
                      + group("read_file", first + "\n隐藏正文", cid="extra"), 0)
    assert len(hits("报告.md")) == 2 and not hits("隐藏")
    for version, receipt in (("0123456789ab", first), ("abcdef012345", second)):
        hit, = hits(version)
        result = read(archive_id=hit["archive_id"])
        assert receipt in result["text"] and "隐藏" not in str(result)
    assert "报告.md" not in str(db.rows("SELECT args,result FROM tool_calls"))


def test_job_receipts_keep_identifiers_not_restricted_bodies(session):
    store.save_shared(group("run_command", "已开始执行：jid=abcd01234567abcd（status=running）。",
                            args={"command": "私密命令"})
                      + group("open_video", "已受理后台视频任务 job_id=1234567812345678。仅为受理记录，不代表已看或仍在运行。",
                              cid="V", args={"path": "私密路径"})
                      + group("download_video", "下载已启动：jid=faceda7a01234567\n目录：私密目录",
                              cid="D", args={"url": "私密链接"}), 0)
    for ident in ("abcd01234567abcd", "1234567812345678", "faceda7a01234567"):
        hit, = hits(ident)
        page = read(archive_id=hit["archive_id"])
        assert page["ok"] and ident in page["text"] and "私密" not in str(page)
    assert not hits("私密")


def test_task_identifiers_in_object_arguments_and_command_status_lookup(session):
    head, result = group("checkpoint_task", "已登记")
    head["tool_calls"][0]["function"]["arguments"] = {"tid": "T-604", "note": "阶段一"}
    store.save_shared([head, result, *group("command_status", "作业已淘汰", cid="J",
                                            args={"jid": "abcdef01abcdef01"})], 0)
    hit, = hits("T-604")
    assert "阶段一" in read(archive_id=hit["archive_id"])["text"]
    status, = hits("abcdef01abcdef01")
    assert status["tools"] == ["command_status"]


def test_delivery_version_rechecked_on_search_and_resume(session):
    store.save_shared(group(text="旧版依据", source={"delivery_version": ["T-57", 1]}), 0)
    with db.tx() as conn:
        task_scene.save("T-57", {"delivery": {"revision": 1}}, conn)
    hit, = hits("T-57")
    assert "旧版依据" in read(archive_id=hit["archive_id"])["text"]
    with db.tx() as conn:
        task_scene.save("T-57", {"delivery": {"revision": 2}}, conn)
    assert not hits("旧版依据")
    assert not read(archive_id=hit["archive_id"])["ok"]


def test_handler_does_not_mutate_database_or_replay_calls(session):
    store.save_shared(group("send_message", "历史回执", args={"text": "不要执行"}), 0)
    with db.ro() as conn:
        before = list(conn.iterdump())
    index = tools.read_context_archive(scope="active", query="send_message")
    hit, = index["payload"]["hits"]
    page = tools.read_context_archive(scope="active", archive_id=hit["archive_id"])
    assert page["ok"] and "历史回执" in page["text"]
    with db.ro() as conn:
        assert list(conn.iterdump()) == before
    assert tools.take_compressed() is None
