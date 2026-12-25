from __future__ import annotations

from contextlib import contextmanager

import pytest

from zhuniao import associations, db, execution, tools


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


def test_memory_index_matches_only_formal_database_records(zb_db):
    index = associations.save_record(
        kind="memory_index", term="小明", aliases=["明哥"],
        explanation="和小明有关的人物、共同经历和近期互动。", recall_query="小明 明哥 人物经历",
    )
    assert index["kind"] == "memory_index" and index["source_path"] == ""
    assert index["recall_query"] == "小明 明哥 人物经历"
    assert [row["id"] for row in associations.match_text("最近提到明哥", 8)] == [index["id"]]

    # The retired Markdown file has no parser/matcher path. Only explicit DB rows
    # participate, and no legacy synthetic IDs/revisions are manufactured.
    assert [row["id"] for row in associations.match_text("小明最近聊到明哥")] == [index["id"]]
    assert associations.match_text("旧文件里的某个人物") == []
    assert all(row["id"] != "legacy:memory-keywords" and row["revision"] > 0
               for row in associations.match_text("最近提到明哥"))
    with pytest.raises(associations.AssociationError, match="source_path"):
        associations.save_record(kind="source_link", term="没来源", explanation="说明")


def test_schema_three_association_table_gets_memory_index_columns(tmp_path):
    import sqlite3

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
    spec = tools.TOOLS.get("association_words")
    assert spec is not None
    assert "不读取原文" in spec.description
    path = source(tmp_path, content="PRIVATE SOURCE TEXT")
    result = spec.handler(action="save", term="testterm", aliases=[], explanation="brief",
                          source_path=str(path), expected_revision=0)
    assert result["ok"] is True
    assert "PRIVATE SOURCE TEXT" not in str(result)


def call(action, **fields):
    ctx = execution.service_context("fixture", names={"association_words"})
    return tools.call_tool("association_words", dict(action=action, **fields), context=ctx)


def test_scan_reaches_older_than_500_and_never_skips_an_undisplayed_id(zb_db):
    ids = [f"word-{i:04}" for i in range(503)]
    with db.tx() as conn:
        conn.executemany("""INSERT INTO association_words
            (id,revision,term,aliases_json,explanation,file_size,file_mtime_ns,created_ms,updated_ms)
            VALUES(?,1,?,'[]','合成',0,0,0,?)""",
                         [(key, f"术语{i}", i) for i, key in enumerate(ids)])
    recent = call("list", limit=500)["payload"]["items"]
    assert [r["id"] for r in recent] == list(reversed(ids[-500:]))
    assert recent == associations.list_records()
    first = associations.scan_records(limit=500)
    assert [r["id"] for r in first["items"]] == ids[:500]
    assert first["next_cursor"] == ids[499]
    assert call("search", query="术语0")["payload"]["items"][0]["id"] == ids[0]

    cursor, seen = "", []
    while True:
        page = call("scan", limit=500, cursor=cursor)
        assert page["ok"], page
        items = page["payload"]["items"]
        assert items and len(page["text"]) <= 3600
        for item in items:
            assert item["id"] in page["text"] and item["term"] in page["text"]
            seen.append(item["id"])
        cursor = page["payload"]["next_cursor"]
        if cursor is None:
            break
        assert cursor == seen[-1] and f"cursor={cursor}" in page["text"] and len(seen) < len(ids)
    assert seen == ids
    assert db.scalar("SELECT count(*) FROM association_words") == 503


def test_id_cursor_survives_revision_and_deleted_boundary(zb_db):
    for key in ("c", "a", "b"):
        associations.save_record(record_id=key, term=key, explanation="合成")
    first = call("scan", limit=2)
    assert first["ok"] and [r["id"] for r in first["payload"]["items"]] == ["a", "b"]
    assert call("list", cursor="", limit=2)["payload"] == first["payload"]
    associations.save_record(record_id="a", expected_revision=1, term="新主词", explanation="修订")
    associations.delete_record("b", 1)
    after = call("list", cursor=first["payload"]["next_cursor"], limit=1)
    assert [r["id"] for r in after["payload"]["items"]] == ["c"]
    assert after["payload"]["next_cursor"] is None
    assert call("scan", cursor="c")["payload"] == {"items": [], "next_cursor": None}


def test_long_aliases_leave_room_for_next_cursor_and_stay_on_one_page(zb_db):
    for key in ("a", "b"):
        aliases = [key + str(i).zfill(3) + "长" * 116 for i in range(20)]
        associations.save_record(record_id=key, term=key, aliases=aliases, explanation="合成")
    first = call("scan", limit=2)
    assert first["payload"]["next_cursor"] == "a" and "cursor=a" in first["text"]
    second = call("scan", cursor="a")
    assert second["payload"]["next_cursor"] is None
    for page, key in ((first, "a"), (second, "b")):
        item, = page["payload"]["items"]
        assert item["id"] == key and len(page["text"]) <= 3600
        assert all(alias in page["text"] for alias in item["aliases"])


def test_search_uses_save_uniqueness_not_substrings_and_does_not_open_source(zb_db, tmp_path, monkeypatch):
    path = source(tmp_path, content="不应读取的合成原文")
    saved = save(path, term="Straße", aliases=["春日", "100%_例"])
    monkeypatch.setattr(associations, "_safe_local_file", lambda *_: pytest.fail("查重不接触来源文件"))
    for query in (" STRASSE ", "春日", "100%_例"):
        result = call("search", query=query)
        assert result["ok"], result
        item, = result["payload"]["items"]
        assert item == {k: saved[k] for k in ("id", "term", "revision", "kind", "aliases")}
        assert all(s in result["text"] for s in (saved["id"], "v1", "Straße", "春日"))
        assert str(path) not in str(result) and "不应读取的合成原文" not in str(result)
    for query in ("STRASS", "春日里", "%", "一份合成说明。"):
        result = call("search", query=query)
        assert result["ok"] and result["payload"]["items"] == []
    duplicate = call("save", term="另一个主词", aliases=["STRASSE"], explanation="合成")
    assert not duplicate["ok"] and "已经" in duplicate["text"]
    assert associations.get_record(saved["id"]) == saved


def test_registered_receipts_allow_get_and_protect_stale_edits(zb_db):
    params = tools.TOOLS["association_words"].schema()["function"]["parameters"]["properties"]
    assert {"scan", "search"} <= set(params["action"]["enum"]) and {"query", "cursor"} <= params.keys()
    created = call("save", kind="memory_index", term="夏天", aliases=["夏日"], explanation="合成记忆",
                   recall_query="夏天 合成")
    key = created["payload"]["id"]
    assert key in created["text"]
    current = call("get", id=key)
    assert all(x in current["text"] for x in ("夏日", "合成记忆", "夏天 合成", "v1"))
    edit = dict(id=key, expected_revision=1, term="新词", explanation="新说明")
    assert call("save", **edit)["ok"]
    assert not call("search", query="夏日")["payload"]["items"]
    for conflict in (call("save", **edit), call("delete", id=key, expected_revision=1)):
        assert not conflict["ok"] and "v2" in conflict["text"] and "get" in conflict["text"]
        assert conflict.get("error_code") == "revision_conflict"
    assert call("search", query="新词")["payload"]["items"][0]["revision"] == 2


def test_save_receipt_does_not_claim_the_following_writers_revision(zb_db, monkeypatch):
    original = db.tx

    @contextmanager
    def followed_by_edit():
        with original() as conn:
            yield conn
        with original() as conn:
            conn.execute("UPDATE association_words SET revision=2,explanation='下次修订' WHERE id='sample'")

    monkeypatch.setattr(db, "tx", followed_by_edit)
    saved = associations.save_record(record_id="sample", term="春天", explanation="本次写入")
    assert (saved["revision"], saved["explanation"]) == (1, "本次写入")
    assert associations.get_record("sample")["revision"] == 2


@pytest.mark.parametrize("action,fields", [
    ("scan", {"cursor": True}), ("scan", {"cursor": " "}), ("list", {"cursor": "a" * 81}),
    ("scan", {"limit": 0}), ("scan", {"limit": 501}), ("scan", {"limit": True}),
    ("search", {}), ("search", {"query": " "}), ("search", {"query": 3}), ("search", {"query": "长" * 121}),
])
def test_bad_lookup_never_silently_restarts_listing(zb_db, action, fields):
    result = call(action, **fields)
    assert not result["ok"] and result["payload"] is None
    assert next(iter(fields), "query") in result["text"]
