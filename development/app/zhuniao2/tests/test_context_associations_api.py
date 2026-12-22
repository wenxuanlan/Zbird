"""联想词上下文投影、主人来源预览和变版确认；仅用合成文件与临时库。"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from zhuniao import associations, execution, persona
from zhuniao.brain import _association_reference, think
from zhuniao.outbound_gate import OutboundGate
from zhuniao.service.manual import ManualOwner, classify
from zhuniao.service.work_scene_api import router


def _record(path, *, term="玻璃海"):
    return associations.save_record(
        term=term, aliases=["璃海"], explanation="作品里的海面意象，来源位置可用于继续查阅。",
        source_path=str(path), anchor="第 2 节",
    )


@pytest.fixture
def context_client(zb_db, monkeypatch):
    monkeypatch.setattr(persona, "master_uid", lambda: "test-owner")
    app = FastAPI()
    app.include_router(router)
    app.state.manual_owner = ManualOwner(gate=OutboundGate("service"))
    with TestClient(app) as client:
        yield client


def test_association_reference_is_exact_limited_and_revision_deduplicated(zb_db, tmp_path):
    source = tmp_path / "notes.md"
    source.write_text("合成来源", encoding="utf-8")
    record = _record(source)
    hint, versions = _association_reference(["玻璃海旁"], set())
    assert "玻璃海：作品里的海面意象" in hint
    assert versions == {(record["id"], 1)}
    assert _association_reference(["玻璃海旁"], versions) == ("", set())
    assert _association_reference(["璃海"], set())[0]
    ascii_source = tmp_path / "ascii.md"
    ascii_source.write_text("synthetic", encoding="utf-8")
    ascii_record = associations.save_record(term="GlassTerm", aliases=[], explanation="合成说明",
                                            source_path=str(ascii_source))
    assert _association_reference(["GlassTermish"], set()) == ("", set())
    assert _association_reference(["glassTerm."], set())[1] == {(ascii_record["id"], 1)}


def test_legacy_memory_keywords_are_matched_as_temporary_recall_hints(zb_db, tmp_path):
    source = tmp_path / "记忆库关键词.md"
    old = "# 人物\n- 小明：常一起讨论游戏与人物经历\n整段普通说明不应当作为触发词。\n"
    hint, versions = _association_reference(
        ["最近聊到小明"], set(), legacy_markdown=old, legacy_source_path=str(source))
    assert "记忆索引「小明」" in hint
    assert 'recall_memory 查询「小明」' in hint
    assert str(source) not in hint
    assert versions and next(iter(versions))[0].startswith("legacy:")
    assert _association_reference(["小林"], set(), legacy_markdown=old)[0] == ""
    saved = associations.save_record(kind="memory_index", term="小明", aliases=[], explanation="正式索引。",
                                     recall_query="小明 人物经历")
    merged, merged_versions = _association_reference(["最近聊到小明"], set(), legacy_markdown=old)
    assert merged.count("记忆索引「小明」") == 1
    assert "正式索引" in merged and "旧版记忆库关键词" not in merged
    assert merged_versions == {(saved["id"], 1)}


def test_legacy_keyword_file_is_not_injected_wholesale_into_model_request(zb_db, tmp_path, monkeypatch):
    legacy = "- 小明：人物档案和共同经历检索线索\n这是普通说明句。 NEVER-INJECT-ENTIRE-LEGACY-BODY\n"
    monkeypatch.setattr(persona, "memory_keywords_text", lambda: legacy)

    class Config(dict):
        __getattr__ = dict.get

    captured = []
    def model(messages, **_kwargs):
        captured.extend(dict(item) for item in messages)
        return {"choices": [{"message": {"content": "好"}}]}

    deps = type("Deps", (), {
        "config": Config(llm_temperature=0.1, llm_max_tokens=400),
        "chat": staticmethod(model),
        "dispatch": staticmethod(lambda *_a, **_k: {"ok": False, "text": "未授予", "payload": None}),
        "compose": staticmethod(lambda text, **_kw: [{"role": "system", "content": "合成测试"},
                                                        {"role": "user", "content": text}]),
    })()
    context = execution.ExecutionContext("test-owner", "private:legacy-index", {})
    result = think("最近提到小明", context=context, dependencies=deps)
    wire = str(captured)
    assert result.ok and len(captured) > 0
    assert "记忆索引「小明」" in wire and "recall_memory 查询「小明」" in wire
    assert "NEVER-INJECT-ENTIRE-LEGACY-BODY" not in wire
    assert "这是普通说明句" not in wire
    assert all(message.get("role") != "system" or "记忆库关键词" not in str(message.get("content"))
               for message in captured)


def test_model_reference_stays_request_only_and_is_not_repeated_in_tool_rounds(zb_db, tmp_path):
    source = tmp_path / "notes.md"
    source.write_text("SYNTHETIC-ORIGINAL-BODY-9D2", encoding="utf-8")
    _record(source)

    class Config(dict):
        __getattr__ = dict.get

    requests = []

    def model(messages, **_kwargs):
        requests.append([dict(item) for item in messages])
        if len(requests) == 1:
            return {"choices": [{"message": {"tool_calls": [{
                "id": "synthetic-call", "function": {"name": "ungranted", "arguments": "{}"},
            }]}}]}
        return {"choices": [{"message": {"content": "收到。"}}]}

    deps = type("Deps", (), {
        "config": Config(llm_temperature=0.1, llm_max_tokens=400),
        "chat": staticmethod(model),
        "dispatch": staticmethod(lambda *_a, **_k: {"ok": False, "text": "未授予", "payload": None}),
        "compose": staticmethod(lambda text, **_kw: [{"role": "system", "content": "合成测试"},
                                                        {"role": "user", "content": text}]),
    })()
    context = execution.ExecutionContext("test-owner", "private:synthetic", {})
    result = think("请解释玻璃海", context=context, dependencies=deps, return_conversation=True)
    assert result.ok, result.error
    assert len(requests) == 2
    assert sum("【联想词参考】" in str(m.get("content")) for m in requests[0]) == 1
    assert all("【联想词参考】" not in str(m.get("content")) for m in requests[1])
    assert all("【联想词参考】" not in str(m.get("content")) for m in result.conversation)
    assert str(source) not in str(requests[0]) and "SYNTHETIC-ORIGINAL-BODY-9D2" not in str(requests[0])
    assert type(result.context_metrics["input_estimate"]) is int
    assert type(result.context_metrics["output_reserve"]) is int
    assert not any(key.startswith("_association") for key in result.context_metrics)

    no_hit_requests = []
    plain_deps = type("Deps", (), {
        "config": deps.config,
        "chat": staticmethod(lambda messages, **_kwargs: (
            no_hit_requests.append([dict(item) for item in messages])
            or {"choices": [{"message": {"content": "普通回复"}}]}
        )),
        "dispatch": staticmethod(deps.dispatch),
        "compose": staticmethod(deps.compose),
    })()
    plain_context = execution.ExecutionContext("test-owner", "private:synthetic-no-hit", {})
    plain = think("只谈普通话题", context=plain_context, dependencies=plain_deps)
    assert plain.ok and len(no_hit_requests) == 1
    assert all("【联想词参考】" not in str(m.get("content")) for m in no_hit_requests[0])


def test_context_association_api_preview_changed_confirmation_and_download(context_client, zb_db, tmp_path):
    source = tmp_path / "原文.md"
    source.write_text("旧版合成正文", encoding="utf-8")
    record = _record(source)
    root = "/api/zb/work-scene/context-associations"
    assert classify("GET", "/api/zb/work-scene/context-associations") == "business"
    assert classify("GET", "/api/zb/work-scene/context-associations/{association_id}/source") == "business"

    listing = context_client.get(root)
    assert listing.status_code == 200
    found = next(item for item in listing.json()["records"] if item["id"] == record["id"])
    assert found["source_path"] == str(source)
    preview = context_client.get(f"{root}/{record['id']}/source", params={"path": str(tmp_path / "evil.md")})
    assert preview.status_code == 200 and preview.json()["text"] == "旧版合成正文"

    source.write_text("新版本合成正文变长", encoding="utf-8")
    changed = context_client.get(f"{root}/{record['id']}/source")
    assert changed.status_code == 409
    detail = changed.json()["detail"]
    assert detail["status"] == "changed" and detail["current"]["file_size"] > detail["saved"]["file_size"]
    accepted = context_client.get(f"{root}/{record['id']}/source", params={"accept_changed": "true"})
    assert accepted.status_code == 200
    assert accepted.json()["changed"] is True and accepted.json()["text"] == "新版本合成正文变长"

    html = tmp_path / "合成页面.html"
    html.write_text("<script>not inline</script>", encoding="utf-8")
    unsafe = associations.save_record(term="合成HTML", aliases=[], explanation="合成说明", source_path=str(html))
    not_inline = context_client.get(f"{root}/{unsafe['id']}/source")
    assert not_inline.status_code == 200 and not_inline.json()["kind"] == "download"
    download = context_client.get(f"{root}/{unsafe['id']}/source/download")
    assert download.status_code == 200
    assert "attachment" in download.headers["content-disposition"].lower()
    assert download.headers["content-type"] == "application/octet-stream"
    assert download.headers["x-content-type-options"] == "nosniff"
    assert download.content == b"<script>not inline</script>"

    missing = context_client.get(f"{root}/{'f' * 32}/source")
    assert missing.status_code == 404


def test_legacy_memory_index_appears_in_context_page_and_opens_only_by_stable_id(
        context_client, monkeypatch, tmp_path):
    from types import SimpleNamespace
    from zhuniao import paths

    source = tmp_path / "记忆库关键词.md"
    source.write_text("- 合成人物：只用于记忆检索线索\n", encoding="utf-8")
    monkeypatch.setattr(persona, "memory_keywords_text", lambda: source.read_text(encoding="utf-8"))
    monkeypatch.setattr(paths, "get_paths", lambda: SimpleNamespace(memory_keywords_file=source))

    root = "/api/zb/work-scene/context-associations"
    listing = context_client.get(root)
    assert listing.status_code == 200
    row = next(item for item in listing.json()["records"] if item["term"] == "合成人物")
    assert row["kind"] == "memory_index" and row["id"].startswith("legacy:")
    assert str(source) == row["source_path"]
    preview = context_client.get(f"{root}/{row['id']}/source")
    assert preview.status_code == 200
    assert "合成人物" in preview.json()["text"]
