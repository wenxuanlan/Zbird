from __future__ import annotations

import pytest

from zhuniao import associations


def source(tmp_path, name="reference.md", content="源材料第一行\n"):
    path = tmp_path / name
    path.write_text(content, encoding="utf-8")
    return path


def save(path, **overrides):
    values = dict(term="整合包", aliases=["modpack", "包体"], explanation="一份合成说明。",
                  source_path=str(path), anchor="第 3 行", expected_revision=0)
    values.update(overrides)
    return associations.save_record(**values)


def test_cas_store_match_and_delete(zb_db, tmp_path):
    path = source(tmp_path)
    first = save(path)
    assert first["revision"] == 1
    assert associations.get_record(first["id"])["term"] == "整合包"
    assert associations.list_records() == [first]
    assert [x["id"] for x in associations.match_text("最近这个 modpack 版本") ] == [first["id"]]
    assert associations.match_text("somemodpackname") == []  # ASCII 字母内部不算独立术语
    assert associations.match_text("聊到包体结构")

    second = save(path, record_id=first["id"], expected_revision=1,
                  explanation="修订后的说明。", aliases=["modpack", "整合包"])
    assert second["revision"] == 2
    with pytest.raises(associations.Conflict):
        save(path, record_id=first["id"], expected_revision=1)
    with pytest.raises(associations.Conflict):
        associations.delete_record(first["id"], expected_revision=1)
    assert associations.delete_record(first["id"], expected_revision=2)
    assert associations.get_record(first["id"]) is None


def test_duplicate_term_is_rejected(zb_db, tmp_path):
    path = source(tmp_path)
    save(path)
    with pytest.raises(associations.AssociationError, match="已经"):
        save(path, term="另一个词", aliases=["MODPACK"])


def test_memory_index_without_file_and_legacy_keyword_cards(zb_db):
    index = associations.save_record(
        kind="memory_index", term="小明", aliases=["明哥"],
        explanation="和小明有关的人物、共同经历和近期互动。", recall_query="小明 明哥 人物经历",
    )
    assert index["kind"] == "memory_index" and index["source_path"] == ""
    assert index["recall_query"] == "小明 明哥 人物经历"
    assert [row["id"] for row in associations.match_text("最近提到明哥", 8)] == [index["id"]]

    old = """# 人物
- 小明：同学，常一起讨论游戏
人物与素材
旧的说明文字应该忽略，因为它是完整句子。
## 项目
整合包：关注整合包更新与兼容情况
"""
    matches = associations.match_legacy_text("小明最近聊到整合包", old)
    assert [row["term"] for row in matches] == ["小明", "整合包"]
    assert associations.match_legacy_text("找到人物与素材", old)[0]["term"] == "人物与素材"
    assert all(row["kind"] == "memory_index" and row["revision"] == 0 for row in matches)
    assert associations.match_legacy_text("最近提到小林", old) == []
    with pytest.raises(associations.AssociationError, match="source_path"):
        associations.save_record(kind="source_link", term="没来源", explanation="说明")


def test_schema_three_association_table_gets_memory_index_columns(tmp_path):
    import sqlite3
    from zhuniao import db

    path = tmp_path / "old-schema.sqlite3"
    with sqlite3.connect(path) as conn:
        conn.execute("""CREATE TABLE association_words (
            id TEXT PRIMARY KEY, revision INTEGER NOT NULL, term TEXT NOT NULL,
            aliases_json TEXT NOT NULL, explanation TEXT NOT NULL, source_path TEXT NOT NULL,
            anchor TEXT NOT NULL DEFAULT '', file_size INTEGER NOT NULL, file_mtime_ns INTEGER NOT NULL,
            file_dev INTEGER NOT NULL DEFAULT 0, file_ino INTEGER NOT NULL DEFAULT 0,
            created_ms INTEGER NOT NULL, updated_ms INTEGER NOT NULL)""")
        conn.execute("PRAGMA user_version=3")
    assert db.init_schema(path) == db.SCHEMA_VERSION
    columns = db.table_columns("association_words", db_file=path)
    assert {"kind", "recall_query"}.issubset(columns)


def test_source_only_opens_by_id_and_rejects_changed_file(zb_db, tmp_path):
    path = source(tmp_path)
    record = save(path)
    info = associations.source_snapshot(record["id"])
    assert info["status"] == "current"
    loaded_record, payload = associations.load_source(record["id"], max_bytes=1000)
    assert loaded_record["id"] == record["id"]
    assert payload.decode("utf-8").replace("\r\n", "\n") == "源材料第一行\n"

    path.write_text("文件已经换版了，长度也不一样。\n", encoding="utf-8")
    assert associations.source_snapshot(record["id"])["status"] == "changed"
    with pytest.raises(associations.SourceChanged):
        associations.load_source(record["id"])
    current_record, current_stream = associations.open_source(record["id"], accept_changed=True)
    try:
        assert current_record["opened_current_version"] is True
        assert "已经换版" in current_stream.read().decode("utf-8")
    finally:
        current_stream.close()


@pytest.mark.parametrize("raw", ["\\\\server\\share\\file.txt", "//server/share/file.txt", "relative.txt"])
def test_rejects_unc_and_relative_path(zb_db, tmp_path, raw):
    with pytest.raises(associations.AssociationError):
        save(tmp_path / "not-used.txt", source_path=raw)


def test_rejects_directory_and_hardlink(zb_db, tmp_path):
    with pytest.raises(associations.AssociationError, match="普通文件"):
        save(tmp_path)
    path = source(tmp_path)
    alias = tmp_path / "hardlink.md"
    try:
        import os
        os.link(path, alias)
    except (OSError, NotImplementedError):
        pytest.skip("当前文件系统不支持创建合成硬链接")
    with pytest.raises(associations.AssociationError, match="硬链接"):
        save(alias)


def test_rejects_symlink_or_reparse_link(zb_db, tmp_path):
    target = source(tmp_path)
    link = tmp_path / "reference-link.md"
    try:
        link.symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("当前权限不允许建立合成符号链接")
    with pytest.raises(associations.AssociationError, match="符号链接"):
        save(link)


def test_tool_is_registered_and_does_not_read_source(zb_db, tmp_path):
    from zhuniao import tools

    spec = tools.TOOLS.get("association_words")
    assert spec is not None
    assert "不读取原文" in spec.description
    path = source(tmp_path, content="PRIVATE SOURCE TEXT")
    result = spec.handler(action="save", term="testterm", aliases=[], explanation="brief",
                          source_path=str(path), expected_revision=0)
    assert result["ok"] is True
    assert "PRIVATE SOURCE TEXT" not in str(result)
