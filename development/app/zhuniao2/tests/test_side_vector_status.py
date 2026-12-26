"""仅用临时主库、Markdown 和模拟向量，核对侧库覆盖与只读边界。"""

import logging
import os
import sqlite3
from contextlib import closing

import pytest


@pytest.fixture
def env(zb_db, monkeypatch):
    from zhuniao import config, logx

    monkeypatch.setattr(logx, "get_logger", lambda *a, **kw: logging.getLogger("offline"))
    config.set_config(config.get_config().with_overrides(
        embedding_enabled=True, person_embedding_enabled=True, embedding_provider="cloudflare",
        embedding_account="offline", embedding_key="fake", embedding_model="synthetic",
    ))
    from zhuniao import embedding, knowledge_vectors, people

    calls = []

    def embed(texts, cfg, *, purpose, **kwargs):
        calls.append((purpose, list(texts)))
        return [[1., 0.] for _ in texts]

    monkeypatch.setattr(embedding, "_embed", embed)
    monkeypatch.setattr(knowledge_vectors, "_LAST_ERROR", "")
    people.touch("1", "合成人物")
    root = zb_db / "workspace" / "知识库"
    root.mkdir(parents=True)
    return embedding._config_snapshot(), root, calls


def write_person(content, title="目标", **change):
    from zhuniao import db, person_book

    with db.tx() as conn:
        return person_book.write(conn, "1", [dict(change, title=title, content=content)],
                                 where_key="group:8", actor="chat")[0]


def counts(state, total, indexed, pending, blocked=0):
    return dict(state=state, total=total, indexed=indexed, pending=pending, excluded=0, blocked=blocked)


@pytest.fixture
def readonly(monkeypatch):
    from zhuniao import embedding, knowledge_files, knowledge_vectors, person_search

    def forbid(*args, **kwargs):
        pytest.fail("状态查询不应同步、建库、写缓存或请求向量")

    connect = sqlite3.connect

    def open_ro(path, *args, **kwargs):
        if not kwargs.get("uri") or "mode=ro" not in str(path):
            pytest.fail("状态查询只能使用 SQLite 只读连接")
        return connect(path, *args, **kwargs)

    def guard():
        monkeypatch.setattr(sqlite3, "connect", open_ro)
        monkeypatch.setattr(knowledge_files, "sync", forbid)
        monkeypatch.setattr(knowledge_files, "_connect", forbid)
        monkeypatch.setattr(knowledge_vectors, "_cache", forbid)
        monkeypatch.setattr(person_search, "_sync", forbid)
        monkeypatch.setattr(embedding, "_embed", forbid)

    return guard


def test_knowledge_indexes_heading_continuation_and_number_before_batching(env):
    from zhuniao import knowledge_files, knowledge_vectors as knowledge

    _, root, calls = env
    (root / "a.md").write_bytes("# 联系方式\n甲篇\n\n乙篇\n# 果树\n13800000000".encode("utf8"))
    chunks = knowledge_files.chunks()
    assert knowledge.ensure_indexed(batch=1) == 1
    assert calls == [("index", ["# 联系方式\n甲篇\n\n"])]
    assert knowledge.ensure_indexed(batch=2) == 2
    assert calls[-1] == ("index", ["乙篇\n", "# 果树\n13800000000"])
    assert knowledge.ensure_indexed() == 0
    assert knowledge.semantic_scores("联系方式", chunks) == {c["id"]: 1. for c in chunks}
    assert len(calls) == 3 and calls[-1] == ("query", ["联系方式"])


def test_status_without_side_databases_never_creates_them(env, zb_db, readonly):
    from zhuniao import knowledge_vectors as knowledge, person_search as person

    cfg, root, _ = env
    write_person("周末给果树剪枝")
    (root / "a.md").write_text("果树", encoding="utf8")
    readonly()
    assert knowledge.status() == dict(state="legacy", indexed=0, pending=1, error="")
    assert person.coverage(cfg) == knowledge.coverage(cfg) == counts("enabled", 1, 0, 1)
    off = dict(cfg, embedding_enabled=False)
    assert person.coverage(off) == knowledge.coverage(off) == counts("disabled", 1, 0, 1)
    for name in ("knowledge-index", "knowledge-vectors", "person-vectors"):
        assert not (zb_db / "data" / (name + ".sqlite3")).exists()


def test_person_uses_exact_current_segments_version_and_supplied_config(env, monkeypatch):
    from zhuniao import embedding, person_search as person

    cfg, _, calls = env
    write_person("合成人物姓名", title="姓名")
    row = write_person("今年修剪果树\n今年修剪果树\n短句\n明年学画速写")
    assert person.ensure_indexed(batch=1) == 1
    assert person.coverage(dict(cfg, person_embedding_enabled=False)) == counts("disabled", 2, 1, 1)
    assert person.ensure_indexed() == 1
    write_person("今年修剪果树\n明年学画水彩", id=row["id"], version=1)
    # 旧版的同文片段在维护更新版本前仍不可召回；状态查询不能替维护更新。
    assert person.coverage(cfg) == counts("enabled", 2, 0, 2)
    assert person.ensure_indexed() == 1
    assert len(calls) == 3
    monkeypatch.setattr(embedding, "_config_snapshot", lambda: pytest.fail("不应重读配置"))
    assert person.coverage(cfg) == counts("enabled", 2, 2, 0)
    assert person.coverage(dict(cfg, embedding_model="new")) == counts("enabled", 2, 0, 2)


def test_knowledge_compares_live_files_without_refreshing_stale_index(env, readonly):
    from zhuniao import knowledge_vectors as knowledge

    cfg, root, _ = env
    note = root / "a.md"
    note.write_text("甲" * 901, encoding="utf8")
    old = root / "old.md"
    old.write_text("旧稿", encoding="utf8")
    assert knowledge.ensure_indexed() == 3
    original = note.stat()
    note.write_text("乙" + "甲" * 900, encoding="utf8")
    os.utime(note, ns=(original.st_atime_ns, original.st_mtime_ns))
    old.unlink()
    (root / ".zb-trash").mkdir()
    (root / ".zb-trash" / "old.md").write_text("已移除", encoding="utf8")
    (root / "目录.md").write_text("不索引", encoding="utf8")
    (root / "sub").mkdir()
    (root / "sub" / "new.MD").write_text("# 新稿\n内容", encoding="utf8")
    readonly()
    assert knowledge.coverage(cfg) == counts("enabled", 3, 1, 2)
    assert knowledge.coverage(dict(cfg, embedding_model="new")) == counts("enabled", 3, 0, 3)
    assert knowledge.status() == dict(state="legacy", indexed=1, pending=2, error="")


def test_independent_authority_is_not_a_backlog_or_a_memory_grant(env, readonly):
    from zhuniao import db, embedding, knowledge_vectors as knowledge, person_search as person

    cfg, root, _ = env
    write_person("周末给果树剪枝")
    (root / "a.md").write_text("合成材料", encoding="utf8")
    assert person.ensure_indexed() == knowledge.ensure_indexed() == 1
    with db.tx() as conn:
        p = embedding.permissions
        p.install_schema(conn)
        p.activate_safe_processing(conn)
        for purpose in ("index", "query"):
            p.grant(conn, provider="cloudflare", endpoint=embedding._endpoint(cfg),
                    model="synthetic", purpose=purpose, where_key="group:8")
    readonly()
    assert person.coverage(cfg) == knowledge.coverage(cfg) == counts("restricted", 1, 0, 0, 1)
    assert knowledge.status() == dict(state="pending_authorization", pending=1, indexed=0,
                                      error="ProcessingDenied")
    assert knowledge._LAST_ERROR == ""
    off = dict(cfg, embedding_enabled=False)
    assert person.coverage(off) == knowledge.coverage(off) == counts("disabled", 1, 0, 0, 1)


def test_partial_authority_does_not_fall_back_to_unrestricted(env, readonly):
    from zhuniao import db, embedding, knowledge_vectors as knowledge, person_search as person

    cfg, _, _ = env
    with db.tx() as conn:
        embedding.permissions.install_schema(conn)
        conn.execute("DROP TABLE embedding_processing_grants")
    readonly()
    for result in (person.coverage(cfg), knowledge.coverage(cfg)):
        assert result["state"] == "error" and result["error"]


@pytest.mark.parametrize("side", ["person", "knowledge"])
@pytest.mark.parametrize("damage", ["missing_column", "duplicate_key"])
def test_incomplete_side_table_is_not_an_empty_cache(env, zb_db, readonly, side, damage):
    from zhuniao import knowledge_vectors, person_search

    cfg, root, _ = env
    write_person("合成原文不可外显")
    (root / "a.md").write_text("合成原文不可外显", encoding="utf8")
    index = person_search if side == "person" else knowledge_vectors
    assert index.ensure_indexed() == 1
    path = zb_db / "data" / f"{side}-vectors.sqlite3"
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("ALTER TABLE vectors RENAME TO old")
        if damage == "missing_column":
            conn.execute("CREATE TABLE vectors(model TEXT)")
        else:
            conn.execute("CREATE TABLE vectors AS SELECT * FROM old UNION ALL SELECT * FROM old")
    readonly()
    result = index.coverage(cfg)
    assert result["state"] == "error" and result["error"]
    assert result["total"] == 1 and result["pending"] != 0
    assert "合成原文" not in str(result) and "fake" not in str(result)


def test_missing_person_table_and_unreadable_markdown_are_not_success(env, readonly):
    from zhuniao import db, knowledge_vectors as knowledge, person_search as person

    cfg, root, _ = env
    db.run("DROP TABLE person_book")
    (root / "不可外显.md").write_bytes(b"\xff")
    readonly()
    for result in (person.coverage(cfg), knowledge.coverage(cfg), knowledge.status()):
        assert result["state"] == "error" and result["error"]
        assert "不可外显" not in str(result)


@pytest.mark.parametrize("side", ["person", "knowledge"])
@pytest.mark.parametrize("blob", [b"x", b"\x00\x00\xc0\x7f" * 2])
def test_broken_vector_is_a_repairable_gap_not_coverage(env, zb_db, side, blob):
    from zhuniao import knowledge_vectors, person_search

    cfg, root, _ = env
    write_person("周末给果树剪枝")
    (root / "a.md").write_text("合成材料", encoding="utf8")
    index = person_search if side == "person" else knowledge_vectors
    assert index.ensure_indexed() == 1
    path = zb_db / "data" / f"{side}-vectors.sqlite3"
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("UPDATE vectors SET vector=?", (blob,))
    assert index.coverage(cfg) == counts("enabled", 1, 0, 1)
    assert index.ensure_indexed() == 1
    assert index.coverage(cfg) == counts("enabled", 1, 1, 0)
