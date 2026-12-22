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


def test_memory_index_reference_comes_only_from_explicit_database_record(zb_db, tmp_path, monkeypatch):
    saved = associations.save_record(kind="memory_index", term="小明", aliases=["明哥"],
                                     explanation="人物档案和共同经历检索线索。",
                                     recall_query="小明 人物经历")
    hint, versions = _association_reference(["最近聊到小明"], set())
    assert "记忆索引「小明」" in hint
    assert 'recall_memory 查询「小明 人物经历」' in hint
    assert versions == {(saved["id"], 1)}
    assert _association_reference(["小林"], set())[0] == ""

    # A file with matching text is inert: the matching path does not read it or
    # manufacture temporary rows. Keeping the bytes here models the archive.
    archive = tmp_path / "记忆库关键词.md"
    archive.write_text("- 旧档案词：NEVER-INJECT-ARCHIVE-BODY\n", encoding="utf-8")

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
    context = execution.ExecutionContext("test-owner", "private:memory-index", {})
    result = think("最近提到小明", context=context, dependencies=deps)
    wire = str(captured)
    assert result.ok and len(captured) > 0
    assert "记忆索引「小明」" in wire and 'recall_memory 查询「小明 人物经历」' in wire
    assert "NEVER-INJECT-ARCHIVE-BODY" not in wire
    assert "旧档案词" not in wire
    assert archive.read_text(encoding="utf-8") == "- 旧档案词：NEVER-INJECT-ARCHIVE-BODY\n"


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


def test_context_index_lists_only_database_records_and_rejects_retired_legacy_id(
        context_client, zb_db, tmp_path):
    root = "/api/zb/work-scene/context-associations"
    source = tmp_path / "记忆库关键词.md"
    archived_bytes = "- 合成人物：只用于旧档案\n".encode("utf-8")
    source.write_bytes(archived_bytes)
    saved = associations.save_record(kind="memory_index", term="正式人物", aliases=[],
                                     explanation="正式数据库索引。", recall_query="正式人物经历")
    listing = context_client.get(root)
    assert listing.status_code == 200
    assert [item["id"] for item in listing.json()["records"]] == [saved["id"]]
    assert all(item["term"] != "合成人物" for item in listing.json()["records"])
    assert context_client.get(f"{root}/legacy:memory-keywords/source").status_code == 404
    assert source.read_bytes() == archived_bytes
