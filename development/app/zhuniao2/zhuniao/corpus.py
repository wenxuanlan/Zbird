"""竹鸟2.0 语料 / 知识层。

四张表各管一件事（别混，混了她的人格就假了）：
- corpus     她「怎么说」——梗、黑话、口头禅、段子，是说话的味道，不是事实；
- knowledge  一问一答的速查（主人教过的、踩过的坑），命中就照答；
- kb         她「知道什么」——世界知识/机制/做法/资料，长条目，可检索可引用；
- experiences 经验教训：做过什么事、结果如何、以后再遇到怎么办。

「关于人的东西」（印象/档案/日记/群事件/长期记忆）不在这个模块，见 memory.py / people.py。

镜像到 data/mirror/*.jsonl，1.0 时代按行读的脚本照样能用。
"""

from __future__ import annotations

from .study_batch import BatchWrite
from .mirror_projection import projected, write_scope
from .db import _batch_one, _write_scope

import sqlite3
from typing import Any, Iterable, Sequence

from .db import bump_stat, mirror, one, rows, run, scalar, tx
from .textutil import dedup_key, extract_keywords, jaccard, norm_text, now_ms, truncate

SECTIONS = ("番剧", "游戏", "技术", "音乐", "电影", "书", "生活", "爱好", "梗", "黑话", "口头禅", "段子", "杂")
# 表达层（怎么说）的分栏；其余分栏是 1.0 遗留的话题栏，只读展示，新东西别往里写
EXPRESSION_SECTIONS = ("梗", "黑话", "口头禅", "段子")


# --------------------------------------------------------------------------
# corpus：她学到的料
# --------------------------------------------------------------------------


@projected
def keep(
    content: str,
    *,
    section: str = "杂",
    topic: str = "",
    source: str = "",
    weight: int = 3,
    tags: Sequence[str] | None = None,
    _batch: BatchWrite | None = None,
    _evidence: str = "",
) -> int:
    """记一条语料。返回 id（重复返回已有 id，不为旧行补签）。"""

    text = norm_text(content)
    if len(text) < 2:
        return 0
    if section not in SECTIONS:
        section = "杂"
    from contextlib import nullcontext
    from . import corpus_provenance as provenance
    from .message_provenance import existing_writer, _hash
    from .db import db_path
    ts = now_ms()
    tag_values = list(tags or ())
    with (existing_writer(db_path()) if _batch is None else nullcontext(_batch._conn)) as conn:
        installed = provenance.schema_present(conn)
        full = provenance.full_payload(content, topic, source, tag_values, section)
        dk = (dedup_key('corpus-v2', _hash([full, _evidence])) if installed else dedup_key('corpus', text))
        cur = conn.execute(
            "INSERT INTO corpus(ts_ms, section, topic, content, source, weight, tags, dedup) "
            "VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(dedup) DO NOTHING",
            (ts, section, truncate(topic, 60, ""), text, source, int(weight), ",".join(tag_values), dk),
        )
        if cur.rowcount != 1:
            return int(conn.execute('SELECT id FROM corpus WHERE dedup COLLATE BINARY=?', (dk,)).fetchone()[0])
        cid = int(cur.lastrowid or 0)
        if installed and _evidence:
            provenance.persist(conn, cid, full, _evidence)
    if cid:
        bump_stat("learnings", **({"_batch": _batch} if _batch is not None else {}))
        (mirror if _batch is None else _batch.enqueue)("corpus", {
            "时间": _ts_text(ts), "分栏": section, "主题": topic, "内容": text, "来源": source,
        })
    return cid


def _ts_text(ms: int) -> str:
    from .textutil import ts_text

    return ts_text(ms)


def search(query: str, *, section: str = "", limit: int = 8) -> list[dict[str, Any]]:
    """按关键词检索语料（无向量库，用 LIkE 粗筛 + jaccard 精排）。"""

    kws = extract_keywords(query, limit=6)
    like_args = [f"%{k}%" for k in kws] or [f"%{truncate(query, 12, '')}%"]
    clause = " OR ".join(["content LIKE ?"] * len(like_args))
    if kws:
        clause += " OR " + " OR ".join(["topic LIKE ?"] * len(like_args))
        like_args = like_args + like_args
    sql = f"SELECT * FROM corpus WHERE ({clause})"
    args: list[Any] = list(like_args)
    if section:
        sql += " AND section=?"
        args.append(section)
    sql += " ORDER BY weight DESC, use_count ASC, ts_ms DESC LIMIT 120"
    cands = rows(sql, tuple(args))
    if not cands:
        return []
    scored = []
    for c in cands:
        s = jaccard(query, f"{c['topic']} {c['content']}")
        s += 0.05 * int(c["weight"] or 0)
        s -= 0.02 * int(c["use_count"] or 0)
        scored.append((s, c))
    scored.sort(key=lambda x: -x[0])
    return [c for _, c in scored[:limit]]


def chat_search(query: str, *, where_key: str = "", section: str = "", limit: int = 8) -> list[dict[str, Any]]:
    """Shared reference retrieval; sources do not confer execution authority."""
    candidates = _shared_candidates('corpus')
    if candidates is None:
        return search(query, section=section, limit=limit)
    candidates = [c for c in candidates if not section or c['section'] == section]
    return sorted(candidates, key=lambda c: jaccard(query, c['topic']+' '+c['content']), reverse=True)[:limit]


def mark_used(ids: Iterable[int]) -> None:
    ids = [int(i) for i in ids]
    if not ids:
        return
    with tx() as conn:
        for i in ids:
            conn.execute("UPDATE corpus SET use_count=use_count+1, last_used_ms=? WHERE id=?", (now_ms(), i))


def listing(*, section: str = "", keyword: str = "", limit: int = 100, offset: int = 0) -> list[dict[str, Any]]:
    where: list[str] = []
    args: list[Any] = []
    if section:
        where.append("section=?")
        args.append(section)
    if keyword:
        where.append("(content LIKE ? OR topic LIKE ?)")
        args.extend([f"%{keyword}%"] * 2)
    sql = "SELECT * FROM corpus"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY ts_ms DESC LIMIT ? OFFSET ?"
    args.extend([int(limit), int(offset)])
    return rows(sql, tuple(args))


def counts() -> dict[str, int]:
    out = {s: 0 for s in SECTIONS}
    for r in rows("SELECT section, COUNT(*) AS n FROM corpus GROUP BY section"):
        out[str(r["section"])] = int(r["n"])
    return out


def stats() -> dict[str, Any]:
    total = int(scalar("SELECT COUNT(*) FROM corpus", default=0) or 0)
    used = int(scalar("SELECT COUNT(*) FROM corpus WHERE use_count>0", default=0) or 0)
    return {
        "总数": total,
        "用过的": used,
        "按分栏": {k: v for k, v in counts().items() if v},
        "最近": [truncate(str(r["content"]), 40) for r in rows("SELECT content FROM corpus ORDER BY ts_ms DESC LIMIT 5")],
    }


def remove(cid: int) -> bool:
    if not one("SELECT id FROM corpus WHERE id=?", (int(cid),)):
        return False
    run("DELETE FROM corpus WHERE id=?", (int(cid),))
    return True


# --------------------------------------------------------------------------
# knowledge：一问一答
# --------------------------------------------------------------------------


def teach(question: str, answer: str, *, where_key: str = "", taught_by: str = "", _evidence: str = "") -> int:
    """主人教的一句话知识。同样问题再教一次会覆盖答案。"""

    q = norm_text(question)
    a = norm_text(answer)
    if not q or not a:
        return 0
    from . import learning_provenance as provenance
    with write_scope() as conn:
        tracked = provenance.installed(conn)
        dk = dedup_key('know-session', where_key, q) if tracked else dedup_key('know', q)
        exist = conn.execute("SELECT * FROM knowledge WHERE dedup=?", (dk,)).fetchone()
        ts = now_ms()
        if exist:
            kid = int(exist["id"])
            from . import memory_manage
            if exist['answer'] == a:
                return kid
            if memory_manage.previously_revised(conn, 'knowledge', kid, a):
                return 0
            conn.execute("UPDATE knowledge SET answer=?, ts_ms=?, taught_by=? WHERE id=?", (a, ts, taught_by, kid))
            memory_manage.record_revision(conn, 'knowledge', exist,
                conn.execute("SELECT * FROM knowledge WHERE id=?", (kid,)).fetchone(),
                actor=taught_by or 'teach', action='变化', reason='同一问题有新回答')
        else:
            kid = int(conn.execute("INSERT INTO knowledge(ts_ms, question, answer, where_key, taught_by, dedup) VALUES(?,?,?,?,?,?)", (ts,q,a,where_key,taught_by,dk)).lastrowid)
        if tracked:
            provenance.revoke(conn, 'knowledge', kid)
            if _evidence: provenance.persist(conn._conn, 'knowledge', kid, _evidence)
        conn.enqueue("knowledge", {"时间": _ts_text(ts), "问": q, "答": a, "谁教的": taught_by})
    return kid


def _learning_candidates(kind, where_key):
    from .db import ro
    from . import learning_provenance as provenance
    with ro() as conn:
        conn.execute('BEGIN')
        if not provenance.active(conn):
            return None
        out = []
        for binding in conn.execute('SELECT * FROM learning_sources WHERE kind=?', (kind,)):
            value = provenance.row(conn, kind, binding[1])
            source = provenance.validate(conn, kind, value, binding)
            if source is not None:
                out.append(dict(value, where_key=source.where_key))
        return out


def answer_for(question: str, *, min_score: float = 0.6, where_key: str = '') -> dict[str, Any] | None:
    """问一句，看有没有教过的答案。"""

    q = norm_text(question)
    if not q:
        return None
    cands = _learning_candidates('knowledge', where_key)
    if cands is None:
        cands = rows("SELECT * FROM knowledge ORDER BY hits DESC, ts_ms DESC LIMIT 200")
    best: tuple[float, dict[str, Any]] | None = None
    from .memory_manage import reviewed
    for c in reviewed('knowledge', cands):
        s = jaccard(q, str(c["question"]))
        if q in str(c["question"]) or str(c["question"]) in q:
            s = max(s, 0.9)
        if best is None or s > best[0]:
            best = (s, c)
    if best and best[0] >= min_score:
        run("UPDATE knowledge SET hits=hits+1 WHERE id=?", (int(best[1]["id"]),))
        return {**best[1], "score": round(best[0], 3)}
    return None


def knowledge_list(*, keyword: str = "", limit: int = 100) -> list[dict[str, Any]]:
    if keyword:
        return rows(
            "SELECT * FROM knowledge WHERE question LIKE ? OR answer LIKE ? ORDER BY ts_ms DESC LIMIT ?",
            (f"%{keyword}%", f"%{keyword}%", int(limit)),
        )
    return rows("SELECT * FROM knowledge ORDER BY ts_ms DESC LIMIT ?", (int(limit),))


def forget_knowledge(kid: int) -> bool:
    if not one("SELECT id FROM knowledge WHERE id=?", (int(kid),)):
        return False
    run("DELETE FROM knowledge WHERE id=?", (int(kid),))
    return True


# --------------------------------------------------------------------------
# experiences：经验教训
# --------------------------------------------------------------------------


def record_experience(
    title: str,
    body: str,
    *,
    kind: str = "教训",
    evidence: str = "",
    status: str = "已解决",
    tags: Sequence[str] | None = None,
    where_key: str = '',
    _evidence: str = '',
) -> int:
    """记一条经验。修过的坑、踩过的雷、验证过的做法都算。"""

    t = norm_text(title)
    if not t:
        return 0
    from . import learning_provenance as provenance
    with write_scope() as conn:
        tracked = provenance.installed(conn)
        dk = dedup_key('exp-session', where_key, t) if tracked else dedup_key('exp', t)
        exist = conn.execute("SELECT * FROM experiences WHERE dedup=?", (dk,)).fetchone()
        ts = now_ms()
        if exist:
            eid = int(exist["id"])
            kind = exist["kind"]
            from . import memory_manage
            if exist['body'] == norm_text(body) and exist['evidence'] == norm_text(evidence) and exist['status'] == status:
                return eid
            if memory_manage.previously_revised(conn, 'experiences', eid, norm_text(body)):
                return 0
            conn.execute("UPDATE experiences SET body=?, evidence=?, status=?, ts_ms=? WHERE id=?", (norm_text(body),norm_text(evidence),status,ts,eid))
            memory_manage.record_revision(conn, 'experiences', exist,
                conn.execute("SELECT * FROM experiences WHERE id=?", (eid,)).fetchone(),
                actor='learn_experience', action='变化', reason='同题经验更新')
        else:
            eid = int(conn.execute("INSERT INTO experiences(ts_ms,kind,title,body,evidence,status,tags,dedup) VALUES(?,?,?,?,?,?,?,?)", (ts,kind,t,norm_text(body),norm_text(evidence),status,",".join(tags or ()),dk)).lastrowid)
            bump_stat("learnings", _batch=conn)
        if tracked:
            provenance.revoke(conn, 'experiences', eid)
            if _evidence: provenance.persist(conn._conn, 'experiences', eid, _evidence)
        conn.enqueue("experiences", {"时间": _ts_text(ts), "类型": kind, "标题": t, "内容": norm_text(body), "证据": norm_text(evidence)})
    return eid


def experiences(*, kind: str = "", limit: int = 100) -> list[dict[str, Any]]:
    if kind:
        return rows("SELECT * FROM experiences WHERE kind=? ORDER BY ts_ms DESC LIMIT ?", (kind, int(limit)))
    return rows("SELECT * FROM experiences ORDER BY ts_ms DESC LIMIT ?", (int(limit),))


def corpus_block(query: str, *, limit: int = 2, max_chars: int = 420, where_key: str = "") -> str:
    """把相关语料拼成一段给模型看的「我记得的事」。

    只把料存在库里是不够的——得让它真的进到提示词里，她才算「知道」。
    """

    hits = chat_search(query, where_key=where_key, limit=limit)
    if not hits:
        return ""
    lines = []
    for h in hits:
        head = f"[{h['section']}] {h['topic'] or '杂'}：" if h.get("topic") else f"[{h['section']}]："
        lines.append(f"- {head}{truncate(str(h['content']), 140)}")
    if not lines:
        return ""
    return "【我攒下的料】\n" + truncate("\n".join(lines), max_chars)


def experience_block(query: str, *, limit: int = 3, max_chars: int = 500, where_key: str = '') -> str:
    """把相关经验拼成一段给模型看的提醒（改代码/查问题时最有用）。"""

    rows_ = search_experience(query, limit=limit, where_key=where_key)
    if not rows_:
        return ""
    lines = []
    for r in rows_:
        lines.append(f"- {r['title']}：{truncate(str(r['body']), 120)}")
    return truncate("\n".join(lines), max_chars)


def search_experience(query: str, *, limit: int = 5, where_key: str = '') -> list[dict[str, Any]]:
    kws = extract_keywords(query, limit=5)
    if not kws:
        return []
    clause = " OR ".join(["title LIKE ?"] * len(kws) + ["body LIKE ?"] * len(kws))
    args = [f"%{k}%" for k in kws] + [f"%{k}%" for k in kws]
    cands = _learning_candidates('experiences', where_key)
    if cands is None:
        cands = rows(f"SELECT * FROM experiences WHERE {clause} ORDER BY ts_ms DESC LIMIT 80", tuple(args))
    from .memory_manage import reviewed
    scored = [(jaccard(query, f"{c['title']} {c['body']}"), c) for c in reviewed('experiences', cands)]
    scored.sort(key=lambda x: -x[0])
    return [c for s, c in scored[:limit] if s > 0.05]


def corpus_report() -> dict[str, Any]:
    return {
        "语料": stats(),
        "知识": int(scalar("SELECT COUNT(*) FROM knowledge", default=0) or 0),
        "知识库": int(scalar("SELECT COUNT(*) FROM kb", default=0) or 0),
        "经验": int(scalar("SELECT COUNT(*) FROM experiences", default=0) or 0),
    }


# --------------------------------------------------------------------------
# kb：本地知识库（长条目）
#
# 和另外两层的分工，别混：
# - corpus   = 她「怎么说」——梗、黑话、口头禅，是味道，不是事实；
# - knowledge= 一问一答的速查（主人教过的东西）；
# - kb       = 她「知道什么」——世界知识、机制、做法、资料，一条几十到几百字，
#              从对话/上网查资料/文件里学来，可检索、可引用。
# --------------------------------------------------------------------------


@projected
def _legacy_kb_keep(title: str, body: str, *, source: str = "", tags: Sequence[str] | None = None,
            where_key: str = "", _batch: BatchWrite | None = None, _evidence: str = "") -> int:
    """Write knowledge; duplicate returns id, never re-signs an existing row."""
    from contextlib import nullcontext
    from . import kb_provenance as provenance
    from .message_provenance import existing_writer, _hash
    from .db import db_path
    t=norm_text(title);b=norm_text(body)
    if len(b)<20:return 0
    if not t:t=truncate(b,24,'')
    tag_values=list(tags or ());ts=now_ms()
    with (existing_writer(db_path()) if _batch is None else nullcontext(_batch._conn)) as conn:
        installed=provenance.schema_present(conn)
        full=provenance.full_payload(title,body,source,tag_values)
        dk=dedup_key('kb-v2',_hash([where_key,full,_evidence])) if installed else dedup_key('kb',norm_text(t+' '+b[:400]))
        cur=conn.execute('INSERT INTO kb(ts_ms,title,body,source,tags,where_key,hits,dedup) VALUES(?,?,?,?,?,?,0,?) ON CONFLICT(dedup) DO NOTHING',(ts,truncate(t,80,''),b,source,','.join(tag_values),where_key,dk))
        if cur.rowcount!=1:return int(conn.execute('SELECT id FROM kb WHERE dedup COLLATE BINARY=?',(dk,)).fetchone()[0])
        kid=int(cur.lastrowid or 0)
        if installed and _evidence:provenance.persist(conn,kid,full,_evidence)
    if kid:
        bump_stat('learnings',**({'_batch':_batch} if _batch is not None else {}))
        (mirror if _batch is None else _batch.enqueue)('kb',{'时间':_ts_text(ts),'标题':t,'正文':b,'来源':source,'标签':','.join(tag_values)})
    return kid


def kb_keep(title: str, body: str, *, source: str = "", tags: Sequence[str] | None = None,
            where_key: str = "", _batch: BatchWrite | None = None, _evidence: str = "") -> int:
    kid = _legacy_kb_keep(title, body, source=source, tags=tags, where_key=where_key,
                          _batch=_batch, _evidence=_evidence)
    if _batch is None:
        _sync_kb_files()
    return kid


def _sync_kb_files() -> None:
    from . import knowledge_files, kb_provenance
    from .db import ro
    with ro() as conn:
        if kb_provenance.active(conn):
            return  # Existing signed-source readers remain authoritative in safe mode.
        result = knowledge_files.migrate_legacy(conn)
    if result["sync"].get("complete") is False:
        raise RuntimeError("knowledge file sync incomplete")
    if result.get("conflicts"):
        raise RuntimeError(f"knowledge migration conflicts: {result['conflicts']}")


def _kb_documents() -> list[dict[str, Any]]:
    from . import knowledge_files
    _sync_kb_files()
    return [dict(doc, doc_id=doc["id"], id=doc.get("legacy_id") or doc["id"])
            for doc in knowledge_files._documents()]


def _kb_safe_mode() -> bool:
    from . import kb_provenance
    from .db import ro
    with ro() as conn:
        return kb_provenance.active(conn)


def kb_list(*, keyword: str = "", limit: int = 100) -> list[dict[str, Any]]:
    if _kb_safe_mode():
        if keyword:
            return rows("SELECT * FROM kb WHERE title LIKE ? OR body LIKE ? ORDER BY ts_ms DESC LIMIT ?",
                        (f"%{keyword}%", f"%{keyword}%", int(limit)))
        return rows("SELECT * FROM kb ORDER BY ts_ms DESC LIMIT ?", (int(limit),))
    docs = _kb_documents()
    if keyword:
        docs = [doc for doc in docs if keyword.lower() in (doc["title"] + " " + doc["body"]).lower()]
    return sorted(docs, key=lambda doc: doc["ts_ms"], reverse=True)[:int(limit)]


def kb_search(query: str, *, limit: int = 3, min_score: float = 0.02, where_key: str = "") -> list[dict[str, Any]]:
    """检索当前知识MD分块；向量失败时保留关键词检索。"""
    if _kb_safe_mode():
        kws = extract_keywords(query, limit=6)
        if not kws:
            return []
        clause = " OR ".join(["title LIKE ?"] * len(kws) + ["body LIKE ?"] * len(kws))
        args = [f"%{keyword}%" for keyword in kws] * 2
        from .memory_manage import reviewed
        cands = reviewed('kb', rows(f"SELECT * FROM kb WHERE {clause} ORDER BY ts_ms DESC LIMIT 80", tuple(args)))
        scored = sorted(((jaccard(query, f"{row['title']} {str(row['body'])[:400]}"), row)
                         for row in cands), key=lambda item: -item[0])
        out = [row for score, row in scored[:limit] if score > min_score]
        if out:
            with tx() as conn:
                for row in out:
                    conn.execute("UPDATE kb SET hits=hits+1 WHERE id=?", (int(row["id"]),))
        return out
    from . import knowledge_files, knowledge_vectors
    docs = {doc["doc_id"]: doc for doc in _kb_documents()}
    chunks = knowledge_files._chunks()
    try:
        sims = knowledge_vectors.semantic_scores(query, chunks, where_key=where_key)
    except Exception:
        sims = {}
    ranked = []
    for chunk in chunks:
        doc = docs.get(chunk["doc_id"])
        if doc is None:
            continue
        score = max(jaccard(query, chunk["title"] + " " + chunk["heading"] + " " + chunk["content"]),
                    float(sims.get(chunk["id"], 0)))
        if score > min_score:
            ranked.append((score, dict(doc, body=chunk["content"], heading=chunk["heading"])))
    ranked.sort(key=lambda item: -item[0])
    out, seen = [], set()
    for score, doc in ranked:
        if doc["doc_id"] not in seen:
            seen.add(doc["doc_id"])
            if knowledge_files.matches_hash(doc["doc_id"], doc["content_hash"]):
                out.append(doc)
        if len(out) >= max(0, int(limit)):
            break
    return out if limit > 0 else []


def chat_kb_search(query: str, *, where_key: str = "", limit: int = 3, min_score: float = 0.02) -> list[dict[str, Any]]:
    """Shared knowledge references use the existing ranking implementation."""
    candidates = _shared_candidates('kb')
    if candidates is None:
        return kb_search(query, limit=limit, min_score=min_score, where_key=where_key)
    from .memory_manage import reviewed
    scored = sorted(((jaccard(query, c['title']+' '+c['body'][:400]), c) for c in reviewed('kb', candidates)), key=lambda x: -x[0])
    return [c for score, c in scored[:limit] if score > min_score]


def _shared_candidates(kind):
    from .db import ro
    from . import corpus_provenance, kb_provenance
    provenance = corpus_provenance if kind == 'corpus' else kb_provenance
    with ro() as conn:
        conn.execute('BEGIN')
        if not provenance.active(conn):
            return None
        out = []
        for raw in conn.execute('SELECT m.*,s.* FROM '+kind+' m JOIN '+kind+'_sources s ON s.'+kind+'_id=m.id ORDER BY m.id DESC LIMIT 200'):
            n = len(provenance.FIELDS)
            row = dict(zip(provenance.FIELDS, raw[:n]))
            source = provenance.validate(conn, row, raw[n:], {})
            if source is not None:
                out.append(dict(row, where_key=source.where_key))
        return out


def kb_forget(kid: int | str) -> bool:
    if _kb_safe_mode():
        if not one("SELECT id FROM kb WHERE id=?", (int(kid),)):
            return False
        run("DELETE FROM kb WHERE id=?", (int(kid),))
        return True
    from . import knowledge_files
    for doc in _kb_documents():
        if str(doc["id"]) == str(kid) or doc["doc_id"] == str(kid):
            return knowledge_files.delete(doc["doc_id"])
    return False


def kb_block(query: str, *, limit: int = 2, max_chars: int = 700, where_key: str = "") -> str:
    """把命中的知识库条目拼成一段进提示词。"""

    try:
        hits = chat_kb_search(query, limit=limit, where_key=where_key) if query else []
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        return f"【知识库读取不可用：{type(exc).__name__}；未据此判断没有知识】"
    if not hits:
        return ""
    lines = [f"- {h['title']}（{h.get('path') or '旧知识库'} / {h.get('heading') or '正文'}）：{truncate(str(h['body']), 220)}" for h in hits]
    return "【知识库里查到的】\n" + truncate("\n".join(lines), max_chars)


def kb_stats() -> dict[str, Any]:
    docs = (rows("SELECT * FROM kb ORDER BY ts_ms DESC") if _kb_safe_mode()
            else sorted(_kb_documents(), key=lambda doc: doc["ts_ms"], reverse=True))
    tags: dict[str, int] = {}
    for doc in docs:
        values = doc["tags"] if isinstance(doc["tags"], list) else str(doc["tags"] or "").split(",")
        for tag in values:
            if tag.strip():
                tags[tag.strip()] = tags.get(tag.strip(), 0) + 1
    return {
        "总数": len(docs),
        "按标签": dict(sorted(tags.items(), key=lambda item: -item[1])[:12]),
        "最近": [str(doc["title"]) for doc in docs[:5]],
    }
