"""普通向量覆盖与增量：只用临时库和合成传输。"""
from contextlib import closing
from types import SimpleNamespace

import pytest

from zhuniao import config, db, embedding as e, embedding_spaces, memory

DAY = 86_400_000
NOW = 600 * DAY


@pytest.fixture()
def calls(zb_db, monkeypatch):
    cfg = config.get_config().with_overrides(
        embedding_enabled=True, embedding_provider="openai", embedding_key="fixture",
        embedding_base_url="https://fixture.invalid/v1", embedding_model="fake-vec",
        person_embedding_enabled=False, embedding_batch=2)
    config.set_config(cfg)
    sent = []
    def fake(url, *, json, **kw):
        sent.append(json["input"])
        return e.httpx.Response(200, json={"data": [{"embedding": [1., 0.]} for _ in json["input"]]})
    monkeypatch.setattr(e.httpx, "post", fake)
    monkeypatch.setattr(e, "time", SimpleNamespace(time=lambda: NOW / 1000,
                        perf_counter=e.time.perf_counter, sleep=lambda t: None))
    monkeypatch.setattr(memory, "now_ms", lambda: NOW)
    monkeypatch.setattr(e, "_MEMO", {})
    monkeypatch.setattr(e, "_SPACE_CONFIGS", {})
    monkeypatch.setattr(e, "_LAST_ERROR", "")
    return sent


def insert(index, text, *, age=0, kind="短期"):
    db.run("INSERT INTO memories(id,ts_ms,kind,content,dedup) VALUES (?,?,?,?,?)",
           (index, NOW-age, kind, text, str(index)))


def dual_install():
    with closing(db.connect()) as conn:
        embedding_spaces.install_schema(conn)


@pytest.mark.parametrize("dual", [False, True])
def test_recall_horizon_matches_incremental_and_dashboard(calls, dual):
    if dual:
        dual_install()
    insert(1, "QQ 可以用吗？")
    insert(2, "网页地址", age=31*DAY)
    insert(3, "shopping", age=400*DAY)
    insert(4, "只保留记录", age=400*DAY+1)
    insert(5, "一串数字 12345678901", age=500*DAY, kind="长期")
    insert(6, "不属于这两类", kind="其他")
    assert {r["id"] for r in memory._chat_memory_candidates("")} == {1, 2, 3, 5}
    assert e.ensure_indexed() == 2
    first = e.status()
    assert first["开了"] and first["short_days"] == 400
    assert (first["记忆总数"], first["已嵌"], first["待嵌"]) == (6, 2, 2)
    block = first["coverage"]["memory"]
    assert {k: block[k] for k in ("total","indexed","pending","blocked","excluded")} == dict(
        total=4, indexed=2, pending=2, blocked=0, excluded=2)
    if dual:
        assert not first["活动空间"] and first["构建空间"]
    assert e.reindex_all(limit=1) == 1
    assert e.ensure_indexed() == 1 and e.ensure_indexed() == 0
    assert calls == [["QQ 可以用吗？", "网页地址"], ["shopping"], ["一串数字 12345678901"]]
    assert e.status()["待嵌"] == 0 and e.status()["已嵌"] == 4
    if dual:
        assert e.status()["活动空间"] == e._cache_identity()
        config.set_config(config.get_config().with_overrides(embedding_model="next"))
        assert e.ensure_indexed() == 2
        progress = e.status()
        assert progress["活动空间"] != progress["构建空间"] and progress["已嵌"] == 2
        assert progress["待嵌"] == 2


def test_query_and_duplicates_no_content_filter_or_duplicate_call(calls):
    insert(1, "  QQ  地址  ")
    insert(2, "QQ 地址")
    assert e.ensure_indexed() == 2
    assert calls == [["QQ 地址"]]
    candidates = db.rows("SELECT * FROM memories")
    assert e.semantic_scores("验证码格式", candidates) == {1: 1., 2: 1.}
    assert calls[-1] == ["验证码格式"]
    assert e.reindex_all() == 0 and len(calls) == 2


@pytest.mark.parametrize("dual", [False, True])
def test_repair_invalid_vector_and_changed_content(calls, dual):
    if dual:
        dual_install()
    insert(1, "甲")
    insert(2, "乙")
    assert e.ensure_indexed() == 2
    db.run("UPDATE memories SET content='丙' WHERE id=1")
    table = "mem_vec_spaces" if dual else "mem_vec"
    db.run(f"UPDATE {table} SET vector=X'00' WHERE rid=2")
    e._MEMO.clear()
    assert e.status()["待嵌"] == 2
    assert e.ensure_indexed() == 2 and e.status()["待嵌"] == 0
    db.run("DELETE FROM memories WHERE id=2")
    assert e.status()["已嵌"] == 1
    db.run("UPDATE memories SET ts_ms=0")
    assert e.status()["已嵌"] == 0 and e.status()["待嵌"] == 0


def test_restricted_sources_are_not_a_backlog(calls):
    insert(1, "QQ")
    with db.tx() as conn:
        e.permissions.install_schema(conn)
        e.permissions.activate_safe_processing(conn)
    assert e.ensure_indexed() == 0
    status = e.status()
    assert not status["待嵌"] and status["coverage"]["memory"]["blocked"] == 1
    assert status["coverage"]["memory"]["state"] == "restricted"
    with pytest.raises(e.ProcessingDenied):
        e.embed(["QQ"])
    assert not calls


@pytest.mark.parametrize("mode", ["off", "model", "age", "content"])
def test_stale_batch_never_publishes(calls, monkeypatch, mode):
    insert(1, "旧段")
    transport = e.httpx.post
    def change(*args, **kwargs):
        if mode == "age":
            db.run("UPDATE memories SET ts_ms=0")
        elif mode == "content":
            db.run("UPDATE memories SET content='新段'")
        else:
            config.set_config(config.get_config().with_overrides(
                **({"embedding_enabled": False} if mode == "off" else {"embedding_model": "new"})))
        return transport(*args, **kwargs)
    monkeypatch.setattr(e.httpx, "post", change)
    assert e.ensure_indexed() == 0
    assert not db.scalar("SELECT count(*) FROM mem_vec")
    assert len(calls) == 1


def test_retry_stops_after_switch_off(calls, monkeypatch):
    insert(1, "原文")
    def pause(*a, **kw):
        calls.append("attempt")
        config.set_config(config.get_config().with_overrides(embedding_enabled=False))
        return e.httpx.Response(429)
    monkeypatch.setattr(e.httpx, "post", pause)
    assert not e.ensure_indexed()
    status = e.status()
    assert calls == ["attempt"] and not status["开了"] and status["coverage"]["memory"]["state"] == "disabled"
    assert "原文" not in str(status) and "fixture" not in str(status)


def test_maintenance_skips_indexed_prefix_and_concurrent_work(calls, monkeypatch):
    from zhuniao import corpus, knowledge_vectors, schedule
    monkeypatch.setattr(schedule, "_since", lambda *_: 0)
    monkeypatch.setattr(corpus, "_sync_kb_files", lambda: None)
    monkeypatch.setattr(knowledge_vectors, "ensure_indexed", lambda: 0)
    insert(1, "旧范围待补", age=310*DAY)
    with db.tx() as conn:
        conn.executemany("INSERT INTO memories(id,ts_ms,kind,content,dedup) VALUES (?,?,'短期','已处理',?)",
                         [(i, NOW, str(i)) for i in range(2, 602)])
        conn.execute("INSERT INTO mem_vec(kind,rid,model,text_hash,dim,vector,ts_ms) "
                     "SELECT 'memories',id,?,?,2,?,? FROM memories WHERE id>1",
                     (e._cache_identity(), e.text_hash("已处理"), e._pack([1., 0.]), NOW))
    send = e.httpx.post
    def concurrent(*args, **kw):
        assert e.reindex_all(limit=1) == 0
        return send(*args, **kw)
    monkeypatch.setattr(e.httpx, "post", concurrent)
    assert schedule.do_maintenance()["向量索引"] == "嵌了 1 条"
    e._MEMO.clear()
    assert "向量索引" not in schedule.do_maintenance()
    assert calls == [["旧范围待补"]]
    assert e.status()["已嵌"] == 601


def test_excluded_is_not_blocked_and_switch_off_blocks_cached_query(calls, monkeypatch):
    from zhuniao import person_book
    insert(1, "转入档案", kind="长期")
    monkeypatch.setattr(person_book, "excluded", lambda _: {1})
    assert e.ensure_indexed() == 0 and calls == []
    block = e.status()["coverage"]["memory"]
    assert (block["total"], block["excluded"], block["blocked"]) == (0, 1, 0)
    assert e.embed(["相同查询"])
    config.set_config(config.get_config().with_overrides(embedding_enabled=False))
    with pytest.raises(e.ProcessingDenied):
        e.embed(["相同查询"])
    assert calls == [["相同查询"]]
