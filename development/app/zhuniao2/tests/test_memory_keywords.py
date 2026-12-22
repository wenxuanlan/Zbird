"""Retired memory-keyword runtime; the historical Markdown file remains archive-only."""

from __future__ import annotations

import pytest

from zhuniao import associations, persona
from zhuniao.paths import get_paths
from zhuniao.service import zb


def test_archived_file_is_not_exposed_or_edited_by_settings(zb_db, monkeypatch):
    path = get_paths().memory_keywords_file
    archived = "- 旧档案词：仅用于留存，不再参与匹配\n".encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(archived)
    monkeypatch.setattr(zb.llm, "health", lambda: {})
    monkeypatch.setattr(zb, "_mute_state", lambda: {})

    settings = zb.settings()
    assert "记忆库关键词" not in settings
    assert str(path) not in str(settings)
    with pytest.raises(zb.HTTPException) as rejected:
        zb.settings_put({"记忆库关键词": "不可写回"})
    assert rejected.value.status_code == 400
    assert path.read_bytes() == archived
    assert not hasattr(persona, "memory_keywords_text")
    assert not hasattr(persona, "save_memory_keywords")


def test_archived_terms_do_not_match_but_explicit_memory_index_does(zb_db, tmp_path):
    archived = tmp_path / "记忆库关键词.md"
    archived.write_text("- 旧档案词：只在归档文件中\n", encoding="utf-8")
    assert associations.match_text("旧档案词") == []

    current = associations.save_record(kind="memory_index", term="新索引词", aliases=[],
                                       explanation="正式维护的记忆检索线索。",
                                       recall_query="新索引词 相关记忆")
    assert [row["id"] for row in associations.match_text("提到新索引词")] == [current["id"]]
    assert archived.read_text(encoding="utf-8") == "- 旧档案词：只在归档文件中\n"
