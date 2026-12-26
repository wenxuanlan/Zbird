"""竹鸟2.0 记忆系统。

四层记忆（对应 1.0 的四个落点，但统一进 SQLite）：
- 短期（memories.kind='短期'）：一场对话里刚聊过的事，注入上下文用。
- 长期（memories.kind='长期'）：从短期里提炼出来的事实、偏好、约定。
- 印象（impressions 表）：竹鸟对某个人的看法。
- 知识（corpus 表）：外部学来的语料，见 corpus.py。

召回打分（替代 1.0 的 memory.js 打分）：
    score = 2.0*关键词重合 + 1.5*同会话 + 0.8*重要度 + 1.2*exp(-Δt/半衰期)
           + 复用加成 - 近似重复惩罚
           + 2.2*语义相似度（embedding 开了才有；通道挂了自动退回纯关键词，不炸聊天）
所有分数都在 `_score()` + `recall()` 的语义项里，便于单测与调参。
"""

from __future__ import annotations

from .study_batch import BatchWrite
from .mirror_projection import projected
from .db import _batch_rows

import math
import re
import time
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Iterable, Mapping, Sequence

from . import people
from .config import get_config
from .db import bump_stat, mirror, one, rows, run, scalar, tx, upsert_dedup
from .embedding import semantic_scores
from .textutil import (
    as_list,
    containment,
    dedup_key,
    extract_keywords,
    jaccard,
    jdumps,
    jloads,
    now_ms,
    norm_text,
    sim_key,
    ts_text,
    truncate,
)

SHORT = "短期"
LONG = "长期"
SHORT_RECALL_DAYS = 400


def short_recall_since(now: int) -> int:
    """普通召回、向量补建、覆盖检查及双空间切换共用的短期下限（含）。"""
    return now - SHORT_RECALL_DAYS * 86_400_000



# 近似重复判定阈值（骨架相似度）
NEAR_DUP = 0.82


# --------------------------------------------------------------------------
# 写入
# --------------------------------------------------------------------------


_MARK_RE = re.compile(r"\[(?:reply|回复|quote|引用)\]", re.I)
_ONLY_MARK_RE = re.compile(
    r"^(?:\[(?:图片|表情|语音|视频|文件|reply|回复|quote|引用)\]\s*)+$", re.I
)


def clean_line(text: str) -> str:
    """把从聊天流里捞出来的句子收拾干净——记账、想起来、质量体检都用它。

    清的都是真踩过的脏：引用段留下的 `[reply]` 前缀；同一个人的名字连写两遍
    （`Schließlich：Schließlich：…`）；以及只有 `[图片]`/`[表情]` 的空话（返回空串＝别记）。
    """

    s = _MARK_RE.sub("", str(text or ""))
    dup = re.match(r"^\s*([^：:\n]{1,24})[：:]\s*\1[：:]\s*(.+)$", s, re.S)
    if dup:
        s = f"{dup.group(1)}：{dup.group(2)}"
    s = " ".join(s.split())
    if _ONLY_MARK_RE.match(s):
        return ""
    return s.strip()


@projected
def remember(
    content: str, *, kind: str = LONG, where_key: str = "", subject: str = "",
    importance: int = 3, source: str = "", tags: Sequence[str] | None = None,
    expires_ms: int | None = None, ts_ms: int | None = None,
    extra: dict[str, Any] | None = None, _batch: BatchWrite | None = None,
    _evidence: str = "", _study_subject: str | None = None, _incoming: tuple | None = None,
) -> int:
    """Write; unknown rows cannot suppress a new verified learning after install."""
    from contextlib import nullcontext
    from . import memories_provenance as provenance
    from .message_provenance import existing_writer, _hash
    from .db import db_path
    original = content or ""
    content = clean_line(original)
    if not content:
        return 0
    ts = ts_ms or now_ms()
    tag_values = list(tags or ())
    extra_value = extra or {}
    with (existing_writer(db_path()) if _batch is None else nullcontext(_batch._conn)) as conn:
        installed = provenance.schema_present(conn)
        full = provenance.full_payload(original, subject, source, tag_values, extra_value, _study_subject, _incoming)
        # SHORT additionally requires the exact original credential payload.
        evidence = _evidence if kind == LONG or (kind == SHORT and _incoming is not None) else ""
        if kind == LONG:
            # “喜欢 / 不喜欢”及日期变更可能有近乎相同的字面。长期事实只按完整
            # 正文和主体去重；旧库没有凭证时不改写旧键，也不虚构消息来源。
            content = truncate(content, 1200, '')
            if subject:
                from . import person_book
                if content in person_book.retired(conn, subject, where_key):
                    return 0
            if not installed and conn.execute(
                'SELECT 1 FROM memories WHERE kind=? AND where_key=? AND subject=? AND content=?',
                (LONG, where_key, subject, content),
            ).fetchone():
                return 0
            from .memory_manage import was_replaced
            if was_replaced(conn, subject, where_key, content):
                return 0
        if installed:
            key = dedup_key('memories-v2', _hash([kind,where_key,full,evidence]), prefix='m')
        elif kind == LONG:
            # Only discard trailing speech particles, not numbers, names or polarity.
            stem = re.sub(r'(?<=[\u4e00-\u9fff])[呀啊啦]?[。！!]*$', '', content)
            key = dedup_key('long-v3', where_key, subject, stem, prefix='m')
        else:
            key = dedup_key(kind, where_key, sim_key(content), prefix='m')
        if kind == SHORT:
            if installed:
                # Same evidence+payload exact duplicates are covered by UNIQUE below.
                # Near duplicates require the same evidence and a currently valid binding;
                # unknown history is deliberately never a suppressor of trusted input.
                new_source = provenance.verified_source(conn,evidence) if evidence else None
                if new_source is not None and new_source.kind == 'session' and new_source.where_key == where_key:
                    recent = conn.execute('SELECT m.*,s.* FROM memories m JOIN memories_sources s ON s.memories_id=m.id WHERE m.kind=? AND m.where_key=? AND s.evidence_json=? ORDER BY m.ts_ms DESC LIMIT 40', (kind,where_key,evidence)).fetchall()
                    cache = {}
                    for raw in recent:
                        old = dict(zip(provenance.FIELDS,raw[:14]))
                        if provenance.validate(conn,old,raw[14:],cache) is not None and jaccard(content,old['content']) >= NEAR_DUP:
                            return 0
            elif any(jaccard(content,r[0]) >= NEAR_DUP for r in conn.execute('SELECT content FROM memories WHERE kind=? AND where_key=? ORDER BY ts_ms DESC LIMIT 40',(kind,where_key))):
                return 0
        cur = conn.execute('INSERT INTO memories(ts_ms,kind,where_key,subject,content,importance,source,expires_ms,tags,extra,dedup) VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(dedup) DO NOTHING',
                           (ts,kind,where_key,subject,truncate(content,1200,''),max(1,min(5,int(importance))),source,expires_ms,jdumps(tag_values),jdumps(extra_value),key))
        if cur.rowcount != 1:return 0
        rid = int(cur.lastrowid or 0)
        if installed and evidence:
            provenance.persist(conn,rid,full,evidence)
        if kind == SHORT:
            _batch.enqueue("short-term", {"t": ts, "key": where_key, "kind": source, "text": truncate(original, 400, "")})
    if rid:
        bump_stat("learnings" if kind == LONG else "msgs_in", 0, **({"_batch": _batch} if _batch is not None else {}))
    return rid


def _is_near_dup(content: str, *, kind: str, where_key: str, _batch: BatchWrite | None = None) -> bool:
    recent = (rows if _batch is None else _batch_rows)(
        "SELECT content FROM memories WHERE kind=? AND where_key=? ORDER BY ts_ms DESC LIMIT 40",
        (kind, where_key),
        **({"_batch": _batch} if _batch is not None else {}),
    )
    for r in recent:
        if jaccard(content, r["content"]) >= NEAR_DUP:
            return True
    return False


def add_short(text: str, *, where_key: str, kind: str = "聊过", importance: int = 2, ts_ms: int | None = None, _evidence: str = "", _incoming: tuple | None = None) -> int:
    """记一条短期记忆，同时镜像到 1.0 风格的 data/mirror/short-term.jsonl。"""

    ts = ts_ms or now_ms()
    rid = remember(
        text,
        kind=SHORT,
        where_key=where_key,
        importance=importance,
        source=kind,
        tags=[kind],
        ts_ms=ts,
        _evidence=_evidence,
        _incoming=_incoming,
    )
    return rid


@projected
def add_impression(
    who: str,
    content: str,
    *,
    section: int | str,
    nickname: str = "",
    kind: str = "印象",
    ts_ms: int | None = None,
    mirror_to_jsonl: bool = True,
    _batch: BatchWrite | None = None,
    _evidence: str = "",
    _quotes: list | None = None,
) -> int:
    """记一条显式分栏印象；正文、分类、可选证据在同一事务提交。"""
    from . import profile_entries
    section = profile_entries.validate_section(section)
    content = (content or "").strip()
    if not content:
        return 0
    ts = ts_ms or now_ms()
    from contextlib import nullcontext
    from . import impression_provenance as provenance
    from .message_provenance import existing_writer, _hash
    from .db import db_path

    # Reuse the original transaction. Only the classification table may be created;
    # provenance and evidence journals still require explicit installation.
    with (existing_writer(db_path()) if _batch is None else nullcontext(_batch._conn)) as conn:
        people.require_legacy(conn)
        installed = provenance.schema_present(conn)
        key = (dedup_key("imp-v2", who, _hash([content, _evidence])) if installed
               else dedup_key("imp", who, sim_key(content)))
        cur = conn.execute('INSERT INTO impressions (ts_ms,who,nickname,kind,content,dedup) '
                           'VALUES (?,?,?,?,?,?) ON CONFLICT(dedup) DO NOTHING',
                           (ts, str(who), nickname, kind, truncate(content, 600, ""), key))
        rid = cur.lastrowid if cur.rowcount == 1 else 0
        stored = conn.execute('SELECT id,content FROM impressions WHERE dedup=?', (key,)).fetchone()
        profile_entries.set_classification(conn, str(who), 'impression', stored[1], section,
                                           projection_id=stored[0])
        if rid and installed and _evidence:
            provenance.persist(conn, rid, content, _evidence)
        if rid and _evidence and profile_entries.installed(conn):
            profile_entries.add(conn, str(who), 'impression', truncate(content, 600, ''),
                                quotes=_quotes, encoded=_evidence, projection_id=rid)
    if rid and mirror_to_jsonl:
        (mirror if _batch is None else _batch.enqueue)(
            "impressions",
            {
                "时间": ts_text(ts, with_seconds=True),
                "是谁": str(who),
                "昵称": nickname,
                "类型": kind,
                "印象": truncate(content, 600, ""),
            },
        )
    return rid


@projected
def add_diary(content: str, *, mood: str = "", tags: Sequence[str] | None = None, ts_ms: int | None = None, _batch: BatchWrite | None = None, _evidence: str = "") -> int:
    """写一篇日记。"""

    full_content = content or ""
    content = full_content.strip()
    if not content:
        return 0
    from contextlib import nullcontext
    from . import diary_provenance as provenance
    from .message_provenance import existing_writer, _hash
    from .db import db_path
    ts = ts_ms or now_ms()
    tag_values = list(tags or ())
    with (existing_writer(db_path()) if _batch is None else nullcontext(_batch._conn)) as conn:
        installed = provenance.schema_present(conn)
        full = provenance.full_payload(full_content, mood, tag_values)
        dk = dedup_key('diary-v2', _hash([full, _evidence])) if installed else dedup_key('diary', sim_key(content))
        cur = conn.execute('INSERT INTO diary(ts_ms,mood,content,tags,dedup) VALUES(?,?,?,?,?) ON CONFLICT(dedup) DO NOTHING',
                           (ts, mood, truncate(content,1500,''), jdumps(tag_values), dk))
        if cur.rowcount != 1:
            return 0
        rid = int(cur.lastrowid or 0)
        if installed and _evidence:
            provenance.persist(conn, rid, full, _evidence)
    if rid:
        (mirror if _batch is None else _batch.enqueue)("diary", {"时间": ts_text(ts), "心情": mood, "内容": truncate(content, 1500, "")})
    return rid


@projected
def add_group_event(group_id: str, event: str, present: Iterable[str] = (), *, ts_ms: int | None = None, _batch: BatchWrite | None = None) -> int:
    """记一条群事件（1.0 的 group-events.jsonl）。"""

    event = (event or "").strip()
    if not event:
        return 0
    ts = ts_ms or now_ms()
    people = [str(p) for p in present if str(p).strip()]
    rid = upsert_dedup(
        "group_events",
        {"ts_ms": ts, "group_id": str(group_id), "event": truncate(event, 800, ""), "present": jdumps(people)},
        dedup=dedup_key("ge", group_id, sim_key(event)),
        **({"_batch": _batch} if _batch is not None else {}),
    )
    if rid:
        (mirror if _batch is None else _batch.enqueue)(
            "group-events",
            {
                "时间": ts_text(ts, with_seconds=True),
                "群": str(group_id),
                "事件": truncate(event, 800, ""),
                "在场": people,
            },
        )
    return rid


def record_images(where_key: str, who_id: str, who_name: str, urls: Iterable[str]) -> int:
    """把一条消息里带的图记下来（她之后想存表情包/收图库时找得到原图）。"""

    n = 0
    for u in urls:
        u = str(u or "").strip()
        if not u:
            continue
        try:
            run(
                "INSERT INTO chat_images(ts_ms, where_key, who_id, who_name, url) VALUES(?,?,?,?,?)",
                (now_ms(), str(where_key), str(who_id), str(who_name), u[:1200]),
            )
            n += 1
        except Exception:  # noqa: BLE001 - 记图失败不影响聊天
            pass
    return n


def recent_images(where_key: str = "", limit: int = 8, *, only_unsaved: bool = False) -> list[dict[str, Any]]:
    """最近收过的图（默认含已存的，最前面是最新的）。"""

    sql = "SELECT id, ts_ms, where_key, who_id, who_name, url, saved FROM chat_images WHERE 1=1"
    params: list[Any] = []
    if where_key:
        sql += " AND where_key=?"
        params.append(str(where_key))
    if only_unsaved:
        sql += " AND saved=0"
    sql += " ORDER BY ts_ms DESC LIMIT ?"
    params.append(max(1, min(50, int(limit or 8))))
    return [dict(r) for r in rows(sql, tuple(params))]


def add_turn(where_key: str, who: str, text: str, reply: str, *, score: float = 0.0, tags: Sequence[str] | None = None) -> int:
    """记一轮问答（供复盘/学习用）。"""

    ts = now_ms()
    # 工具回执在 brain 中有独立预算；落库不能再按普通短回答截断。
    reply_limit = 6000 if "[本轮工具执行记录" in reply else 800
    saved_reply = truncate(reply, reply_limit, "")
    from .mirror_projection import write_scope
    with write_scope() as writer:
        rid = writer.execute(
            "INSERT INTO turns(ts_ms, where_key, who, text, reply, score, tags) VALUES(?,?,?,?,?,?,?)",
            (ts, where_key, who, truncate(text, 800, ""), saved_reply, float(score), jdumps(list(tags or []))),
        ).lastrowid
        writer.enqueue("turns", {"t": ts, "where": where_key, "who": who, "text": truncate(text, 800, ""), "reply": saved_reply})
    return rid


def recent_messages(where_key: str, limit: int | None = None) -> list[dict[str, Any]]:
    """同会话原始消息窗口；包括未获回复的人话，不用问答轮次代替。"""
    if not where_key:
        return []
    size = (60 if where_key.startswith("group:") else 40) if limit is None else int(limit)
    if size <= 0:
        return []
    out = rows(
        "SELECT id, ts_ms, who_id, who_name, text, is_bot FROM messages "
        "WHERE where_key=? ORDER BY ts_ms DESC, id DESC LIMIT ?",
        (where_key, min(size, 200)),
    )
    out.reverse()
    return out


def recent_turns(where_key: str, limit: int = 8) -> list[dict[str, Any]]:
    """某个会话最近的几轮问答（按时间正序返回，装提示词用）。"""

    out = rows(
        "SELECT ts_ms, who, text, reply, tags FROM turns WHERE where_key=? AND reply<>'' ORDER BY ts_ms DESC LIMIT ?",
        (where_key, int(limit)),
    )
    out.reverse()
    return out


def turns_since(ts_ms: int, *, where_key: str = "", limit: int = 300) -> list[dict[str, Any]]:
    """从某时刻起的对话流水（学习/整理用）。"""

    if where_key:
        return rows(
            "SELECT * FROM turns WHERE ts_ms>? AND where_key=? ORDER BY ts_ms ASC LIMIT ?",
            (int(ts_ms), where_key, int(limit)),
        )
    return rows("SELECT * FROM turns WHERE ts_ms>? ORDER BY ts_ms ASC LIMIT ?", (int(ts_ms), int(limit)))


def last_turn_ms(where_key: str = "") -> int:
    if where_key:
        return int(scalar("SELECT COALESCE(MAX(ts_ms),0) FROM turns WHERE where_key=?", (where_key,), default=0) or 0)
    return int(scalar("SELECT COALESCE(MAX(ts_ms),0) FROM turns", default=0) or 0)


def add_proactive(where_key: str, reason: str, text: str, *, ok: bool = True) -> int:
    """写入旧版主动发言账，仅供历史记录兼容。"""

    ts = now_ms()
    rid = run(
        "INSERT INTO proactive(ts_ms, where_key, reason, text, ok) VALUES(?,?,?,?,?)",
        (ts, where_key, truncate(reason, 200, ""), truncate(text, 800, ""), 1 if ok else 0),
    )
    if ok:
        bump_stat("proactive")
    return rid


# --------------------------------------------------------------------------
# 读取 / 召回
# --------------------------------------------------------------------------


def recent_short(where_key: str, limit: int | None = None, *, only_days: int = 7) -> list[dict[str, Any]]:
    """取某会话最近的短期记忆（倒序）。"""

    limit = limit or int(get_config().get("short_term_limit"))
    since = now_ms() - only_days * 86400_000
    return rows(
        "SELECT * FROM memories WHERE kind=? AND where_key=? AND ts_ms>=? ORDER BY ts_ms DESC LIMIT ?",
        (SHORT, where_key, since, limit),
    )


def recent_long(where_key: str = "", limit: int = 20) -> list[dict[str, Any]]:
    if where_key:
        return rows(
            "SELECT * FROM memories WHERE kind=? AND (where_key=? OR where_key='') ORDER BY ts_ms DESC LIMIT ?",
            (LONG, where_key, limit),
        )
    return rows("SELECT * FROM memories WHERE kind=? ORDER BY ts_ms DESC LIMIT ?", (LONG, limit))


def _chat_memory_candidates(where_key: str, kinds=(LONG, SHORT), *, cross_chat=False) -> list[dict[str, Any]]:
    """Shared recall candidates retain source labels; they never convey authority."""
    marks = ",".join("?" for _ in kinds)
    if not marks:
        return []
    from .db import ro
    from . import memories_provenance as provenance
    from . import daily_summaries, person_book
    with ro() as conn:
        conn.execute('BEGIN')
        safe = provenance.active(conn)
        scoped = daily_summaries.active(conn)
        selected = [dict(r) for r in conn.execute(f"SELECT * FROM memories WHERE kind IN ({marks}) AND "
                    "(kind=? OR ts_ms>=?) ORDER BY ts_ms DESC", (*kinds, LONG, short_recall_since(now_ms())))]
        if LONG in kinds:
            linked = person_book.excluded(conn)
            selected = [r for r in selected if r['id'] not in linked]
        # General facts can be shared. Window excerpts, personal material and the
        # opt-in reviewed summary feed retain the original conversation boundary.
        if where_key and not cross_chat:
            selected = [r for r in selected if r['where_key'] in ('', where_key)
                        or (not scoped and r['kind'] == LONG and not r['subject'])]
        if safe:
            selected = [r for r in selected if provenance.validate(conn, r,
                        conn.execute('SELECT * FROM memories_sources WHERE memories_id=?', (r['id'],)).fetchone(), {}) is not None]
        from .memory_manage import reviewed
        return reviewed('memories', selected, conn=conn)


def chat_recent_long(where_key: str = "", limit: int = 20) -> list[dict[str, Any]]:
    got = _chat_memory_candidates(where_key, (LONG,))
    got.sort(key=lambda m: int(m['ts_ms']),reverse=True)
    return got[:max(0,int(limit))]


def chat_recent_short(where_key: str, limit: int | None = None, *, only_days: int = 7) -> list[dict[str, Any]]:
    since = now_ms()-only_days*86400_000
    return [r for r in _chat_memory_candidates(where_key, (SHORT,)) if r['ts_ms'] >= since][:(limit or int(get_config().get('short_term_limit')))]


def delete_impression(iid: int) -> int:
    from .db import tx
    from . import profile_entries
    with tx() as conn:
        people.require_legacy(conn)
        row = conn.execute('SELECT who,content FROM impressions WHERE id=?', (iid,)).fetchone()
        if row and profile_entries.installed(conn):
            profile_entries.change(conn, row[0], 'impression', row[1], actor='management',
                                   action='revoked', projection_id=iid)
        return conn.execute('DELETE FROM impressions WHERE id=?', (iid,)).rowcount


def _current_impressions(conn, records):
    from . import profile_entries
    return [r for r in records if profile_entries.visible_values(
        conn, str(r['who']), 'impression', [r['content']], projection_id=r['id'])]


def safe_impressions_active() -> bool:
    from .db import ro
    from .impression_provenance import active
    with ro() as conn:
        return active(conn)


def chat_impressions(where_key: str, *, who: str = "", limit: int = 20) -> list[dict[str, Any]]:
    """Explicit activation preserves legacy availability until policy opt-in.

    Safe mode scans at most 100 candidates; use provenance.read_page for paging.
    """
    from .db import ro
    from . import impression_provenance as provenance
    with ro() as conn:
        conn.execute('BEGIN')
        if people.legacy_retired(conn):
            return []
        try:
            sql = 'SELECT * FROM impressions ' + ('WHERE who=? ' if who else '') + 'ORDER BY ts_ms DESC LIMIT ?'
            records = [dict(r) for r in conn.execute(sql, (who, limit) if who else (limit,))]
            if provenance.active(conn):
                records = [r for r in records if provenance._validated(conn, r,
                    conn.execute('SELECT * FROM impression_sources WHERE impression_id=?', (r['id'],)).fetchone()) is not None]
            return _current_impressions(conn, records)
        finally:
            conn.rollback()


def impressions_of(who: str, limit: int = 20) -> list[dict[str, Any]]:
    from .db import ro
    with ro() as conn:
        conn.execute('BEGIN')
        if people.legacy_retired(conn):
            return []
        return _current_impressions(conn, [dict(r) for r in conn.execute('SELECT * FROM impressions WHERE who=? ORDER BY ts_ms DESC LIMIT ?', (str(who), limit))])


def recent_impressions(limit: int = 30) -> list[dict[str, Any]]:
    from .db import ro
    with ro() as conn:
        conn.execute('BEGIN')
        if people.legacy_retired(conn):
            return []
        return _current_impressions(conn, [dict(r) for r in conn.execute('SELECT * FROM impressions ORDER BY ts_ms DESC LIMIT ?', (limit,))])


def _score(
    mem: dict[str, Any],
    *,
    keywords: Sequence[str],
    where_key: str,
    now: int,
    halflife_h: float,
    query: str = "",
) -> float:
    """召回打分 —— 全部权重集中在这里，方便调参与单测。"""

    content = (mem.get("content") or "").lower()
    hits = sum(1 for k in keywords if k and k in content)
    kw = 2.0 * min(3, hits) / 3.0

    same = 1.5 if where_key and mem.get("where_key") == where_key else 0.0
    imp = 0.8 * float(mem.get("importance") or 3) / 5.0

    dt_h = max(0.0, (now - int(mem.get("ts_ms") or now)) / 3600_000)
    fresh = 1.2 * math.exp(-dt_h / max(1.0, halflife_h))

    # 复用加成：旧公式 0.05*次数 在 8 次就顶到天花板 0.4，几乎拉不开差距；
    # log1p 让它随次数缓慢增长、长期常用记忆持续占优（数据质量三件之一）。
    reuse = 0.15 * math.log1p(float(mem.get("use_count") or 0))

    kind = mem.get("kind")
    kind_bonus = 0.5 if kind == LONG else 0.2

    # subject 维度：这条记忆「关于谁/哪个话题」。当前消息里出现 subject，
    # 或 subject 命中关键词，都说明这条更可能是这轮要用的（数据质量三件之一）。
    subj = str(mem.get("subject") or "").strip().lower()
    subj_bonus = 0.0
    if subj and query:
        q = query.lower()
        if subj in q:
            subj_bonus = 0.8
        elif any(k and (k in subj or subj in k) for k in keywords):
            subj_bonus = 0.35

    return kw + same + imp + fresh + reuse + kind_bonus + subj_bonus


def recall(
    query: str,
    *,
    where_key: str = "",
    limit: int | None = None,
    kinds: Sequence[str] = (LONG, SHORT),
    min_score: float = 0.9,
    mark: bool = True,
    cross_chat: bool = False,
) -> list[dict[str, Any]]:
    """按当前消息召回记忆，返回带 _score 的列表（默认顺手 mark_used）。"""

    limit = limit or int(get_config().get("recall_limit"))
    keywords = extract_keywords(query) if query else []
    now = now_ms()
    halflife = float(get_config().get("recall_halflife_hours"))

    if not kinds:
        return []
    candidates = _chat_memory_candidates(where_key, kinds, cross_chat=cross_chat)
    from . import daily_summaries
    from .db import ro
    with ro() as conn:
        conn.execute('BEGIN')
        try:
            extra_candidates = daily_summaries.candidates(conn, where_key, query, same_session=not cross_chat)
        finally:
            conn.rollback()
    candidates.sort(key=lambda m: int(m["ts_ms"]), reverse=True)
    scored: list[tuple[float, dict[str, Any]]] = []
    # 语义加分（A_memorix 思路的向量召回）：没开/没配/通道挂了 → 空 dict，纯关键词照跑。
    # 全量长期可能超出SQL参数上限；每批600个ID，给模型等固定参数留出余量。
    sims: dict[int, float] = {}
    if query:
        for start in range(0, len(candidates), 600):
            sims.update(semantic_scores(query, candidates[start : start + 600], where_key=where_key))
    sim_w = float(get_config().get("embedding_weight", 2.2))
    for m in candidates + extra_candidates:
        s = _score(m, keywords=keywords, where_key=where_key, now=now, halflife_h=halflife, query=query)
        sim = sims.get(int(m["id"])) if not m.get('source_kind') else None
        if sim is not None:
            s += sim_w * sim
            m["_sim"] = sim
        if s >= min_score:
            m["_score"] = round(s, 3)
            scored.append((s, m))
    scored.sort(key=lambda x: x[0], reverse=True)
    picked, seen, used_chars = [], set(), 0
    for _, m in scored:
        body = clean_line(m.get('content') or '')
        key = (m.get("subject"), norm_text(body)) if m.get("kind") == LONG else sim_key(body)
        if not body or not key or key in seen:
            continue
        # Candidates have passed full-source gates before this display budget.
        body = truncate(body, 1400 if m.get('source_kind') == 'summary' else 400, '')
        if used_chars + len(body) > 2400:
            continue
        picked.append(dict(m, content=body))
        seen.add(key)
        used_chars += len(body)
        if len(picked) >= max(1, min(10, int(limit))):
            break
    if mark:
        # 自然拉起那条路要「超量取再筛」，取出来的候选不等于真用过——它传 mark=False，
        # 筛完了自己标记。不这样的话，一次自然拉起会把几十条记忆全标成"用过"。
        mark_recalled(picked)
    return picked


def mark_recalled(records) -> None:
    """Mixed source identities must never address the memories integer namespace."""
    mark_used([r['id'] for r in records if not r.get('source_kind') and type(r.get('id')) is int])


def mark_used(ids: Sequence[int]) -> None:
    """标记记忆被用过（影响后续打分的复用加成）。"""

    ids = [i for i in ids if type(i) is int and i > 0]
    if not ids:
        return
    now = now_ms()
    with tx() as conn:
        for i in ids:
            conn.execute("UPDATE memories SET use_count=use_count+1, last_used_ms=? WHERE id=?", (now, int(i)))


def forget(keyword: str, *, where_key: str = "", limit: int = 20) -> int:
    """按关键词删记忆（主人说「不用管了」时，把那件过期的事真的清掉）。

    只删命中的行，不做模糊替换；关键词少于 2 个字不动手，防止误删。
    """

    kw = str(keyword or "").strip()
    if len(kw) < 2:
        return 0
    # Literal text, not a LIKE pattern. Match and delete in a single statement.
    sql = "SELECT id FROM memories WHERE instr(content, ?) > 0"
    params: list[Any] = [kw]
    if where_key:
        sql += " AND where_key=?"
        params.append(where_key)
    sql += " ORDER BY ts_ms DESC, id DESC LIMIT ?"
    params.append(max(1, min(100, int(limit))))
    with tx() as conn:
        return conn.execute(f"DELETE FROM memories WHERE id IN ({sql})", tuple(params)).rowcount


_included = ContextVar('automatic_recall_ids', default=None)


@contextmanager
def recall_pass():
    """主召回、聊天近况与启发补充只计一次；不在不同窗口或请求之间共享。"""
    token = _included.set(set())
    try:
        yield
    finally:
        _included.reset(token)


def build_memory_block(
    query: str = "",
    *,
    where_key: str = "",
    limit: int | None = None,
    include_short_days: int = 3,
    max_chars: int = 1400,
) -> str:
    """拼出要注入提示词的「记忆」段落（中文，无 Markdown 标题）。"""

    limit = limit or int(get_config().get("recall_limit"))
    # mark=False：召回出来的候选不等于真的进了提示词（下面会按字数截断），
    # 只有真正渲染进 prompt 的那几条才算「用过」（数据质量三件之一）。
    from .person_runtime import highlights
    profiles = highlights(query, where_key, limit=min(3, limit), automatic=True) if query else []
    picked = recall(query, where_key=where_key, limit=limit, mark=False) if query else []
    from . import execution
    context = execution.current()
    guides = ""
    if context is not None:
        from . import method_guides
        guides = method_guides.contextual_hints(query, context)
    skills_hint = ""
    if context is not None:
        try:
            from . import skills
            skills_hint = skills.suggestions(query, limit=1, context=context, where_key=where_key)
        except (OSError, ValueError, RuntimeError):
            skills_hint = ""
    if not picked and not profiles:
        picked = chat_recent_long(where_key, limit=limit)
    if not picked and not profiles and not guides and not skills_hint:
        return ""

    lines = [truncate(line, min(max_chars // max(len(profiles), 1), 300)) for line in profiles]
    used = sum(map(len, lines))
    used_ids: list[int] = []
    shorts = chat_recent_short(where_key, limit=8, only_days=include_short_days)
    recent = {s['id'] for s in shorts}
    seen = _included.get()
    for m in picked:
        if len(lines) >= limit:
            break
        body = clean_line(m["content"])
        if m['id'] in recent:
            continue
        if not body or any(body in line for line in profiles):
            continue
        line = f"- [{ts_text(int(m['ts_ms']))} 来源={m.get('where_key') or '未知'}] {truncate(body, 220, '')}"
        if used + len(line) > max_chars:
            break
        lines.append(line)
        used += len(line)
        if seen is not None:
            seen.add(m['id'])
        if not m.get('source_kind'):
            used_ids.append(int(m["id"]))

    if shorts:
        lines.append("最近聊过：")
        for s in reversed(shorts):
            body = clean_line(s["content"])
            if not body:
                continue
            line = f"- [来源={s.get('where_key') or '未知'}] {truncate(body, 160, '')}"
            if used + len(line) > max_chars:
                break
            lines.append(line)
            used += len(line)
            used_ids.append(int(s["id"]))
            if seen is not None:
                seen.add(s['id'])

    hints = [item for item in (guides, skills_hint) if item]
    if hints:
        suffix = "可复用方法：" + "；".join(hints)
        if used + len(suffix) <= max_chars:
            lines.append(suffix)
    mark_used(used_ids)
    return "\n".join(lines)


# --------------------------------------------------------------------------
# 维护
# --------------------------------------------------------------------------


def purge_expired() -> int:
    """清理过期的短期记忆。"""

    now = now_ms()
    hours = int(get_config().get("short_term_hours"))
    cutoff = now - hours * 3600_000
    with tx() as conn:
        cur = conn.execute(
            "DELETE FROM memories WHERE kind=? AND ts_ms < ? "
            "AND id NOT IN (SELECT id FROM memories WHERE kind=? ORDER BY ts_ms DESC LIMIT 300)",
            (SHORT, cutoff, SHORT),
        )
        n = cur.rowcount or 0
    with tx() as conn:
        cur = conn.execute("DELETE FROM memories WHERE expires_ms IS NOT NULL AND expires_ms < ?", (now,))
        n += cur.rowcount or 0
    return n


def memory_stats() -> dict[str, Any]:
    out: dict[str, Any] = {}
    for r in rows("SELECT kind, COUNT(*) AS n FROM memories GROUP BY kind"):
        out[r["kind"]] = r["n"]
    if not people.legacy_retired():
        out["印象"] = int(one("SELECT COUNT(*) AS n FROM impressions")["n"])
    out["日记"] = int(one("SELECT COUNT(*) AS n FROM diary")["n"])
    out["轮次"] = int(one("SELECT COUNT(*) AS n FROM turns")["n"])
    return out


# --------------------------------------------------------------------------
# 记忆质量：账本值不值钱，看她记的东西干不干净
# --------------------------------------------------------------------------

PLACEHOLDER_NAMES = ("某人", "?", "？", "未知", "有人", "匿名")


def quality_report() -> dict[str, Any]:
    """账本体检：哪些地方在灌水、哪些地方在烂。

    只在**读**上做判断，不改任何东西——先看清再动手（`tidy` 才是动手的那个）。
    """

    cfg = get_config()
    now = now_ms()
    short_cut = now - int(cfg.get("short_term_hours", 72)) * 3600_000

    legacy = not people.legacy_retired()
    dup_imp = _dup_impression_groups() if legacy else []
    short_total = int(scalar("SELECT COUNT(*) FROM memories WHERE kind=?", (SHORT,)) or 0)
    short_old = int(scalar("SELECT COUNT(*) FROM memories WHERE kind=? AND ts_ms<?", (SHORT, short_cut)) or 0)
    long_total = int(scalar("SELECT COUNT(*) FROM memories WHERE kind=?", (LONG,)) or 0)

    people_total = int(scalar("SELECT COUNT(*) FROM people") or 0)
    # 注意：1.0 老账里有「uid 直接存名字」的行（示例用户 / Jack…），那些不算没名字——
    # 显示名就是 uid，主人看得见。只算 uid 是号码、名字列又空的那些。
    nameless = rows(
        "SELECT uid FROM people WHERE uid GLOB '[0-9]*' AND (COALESCE(name,'')='' OR name IN "
        "('" + "','".join(PLACEHOLDER_NAMES) + "')) LIMIT 50"
    )
    cold = int(
        scalar(
            "SELECT COUNT(*) FROM people WHERE last_seen_ms < ?",
            (now - 30 * 86_400_000,),
        )
        or 0
    )
    untagged_faces = int(
        scalar("SELECT COUNT(*) FROM faces WHERE COALESCE(tags,'')='' AND status!='弃用'") or 0
    )
    unseen_faces = int(scalar("SELECT COUNT(*) FROM faces WHERE COALESCE(looked_ms,0)=0") or 0)
    stale_proactive = int(
        scalar("SELECT COUNT(*) FROM proactive WHERE ts_ms < ?", (now - 7 * 86_400_000,)) or 0
    )

    # 打分：一眼看出「该收拾了没有」
    score = 100
    score -= min(30, len(dup_imp) * 3)
    score -= min(20, (short_old // 20) * 2)
    score -= min(20, len(nameless) * 2)
    score -= min(15, (untagged_faces // 20) * 3)

    return {
        "分": max(0, score),
        **({"印象": int(scalar("SELECT COUNT(*) FROM impressions") or 0),
            "重复印象": len(dup_imp), "重复细节": dup_imp[:8]} if legacy else {}),
        "短期": short_total,
        "过期短期": short_old,
        "长期": long_total,
        "人物": people_total,
        "没名字的档案": len(nameless),
        "没名字的 uid": [str(r["uid"]) for r in nameless][:20],
        "一个月没露面的": cold,
        "表情包没标签的": untagged_faces,
        "表情包没看过的": unseen_faces,
        "七天前的主动发言": stale_proactive,
    }


def _dup_impression_groups() -> list[dict[str, Any]]:
    """同一个人名下、说话几乎一样的印象。

    判据两个一起看（都踩过）：
    - jaccard ≥ 0.86：几乎一个字不差；
    - containment ≥ 0.86：一句是另一句的「加料版」（`他爱喝奶茶` / `他爱喝奶茶，一天两杯`）。
    """

    from .db import ro
    from .impression_provenance import schema_present
    with ro() as conn:
        # Bound rows are not eligible for legacy approximate merging.
        suffix = (' WHERE id NOT IN (SELECT impression_id FROM impression_sources)'
                  if schema_present(conn) else '')
        got = [dict(r) for r in conn.execute('SELECT id,ts_ms,who,nickname,content FROM impressions' + suffix + ' ORDER BY who,id DESC')]
    by_who: dict[str, list[dict[str, Any]]] = {}
    for r in got:
        by_who.setdefault(str(r["who"]), []).append(r)
    dups: list[dict[str, Any]] = []
    for who, items in by_who.items():
        kept: list[dict[str, Any]] = []
        for r in items:
            text = str(r["content"])
            hit = next(
                (
                    k
                    for k in kept
                    if jaccard(sim_key(text), sim_key(str(k["content"]))) >= 0.86
                    or containment(text, str(k["content"])) >= 0.86
                ),
                None,
            )
            if hit is None:
                kept.append(r)
            else:
                dups.append(
                    {
                        "谁": who,
                        "留着": str(hit["content"])[:60],
                        "多余": str(r["content"])[:60],
                        "多出来的 id": int(r["id"]),
                    }
                )
    return dups


def tidy(*, dry_run: bool = True) -> dict[str, Any]:
    """收拾账本：合并重复印象、清掉过期短期记忆、把占位名字抹掉。

    `dry_run=True` 只看不动；动手前先看清楚——账本删错了是洗不回来的。
    """

    out: dict[str, Any] = {"dry_run": dry_run}

    # ① 重复印象：同一人几乎一样的，留最新那条
    legacy = not people.legacy_retired()
    dups = _dup_impression_groups() if legacy else []
    if legacy:
        out["重复印象"] = len(dups)
    if dups and not dry_run:
        ids = [int(d["多出来的 id"]) for d in dups]
        with tx() as conn:
            people.require_legacy(conn)
            for i in range(0, len(ids), 200):
                chunk = ids[i : i + 200]
                conn.execute(
                    "DELETE FROM impressions WHERE id IN (" + ",".join("?" * len(chunk)) + ")",
                    chunk,
                )
        out["删掉的重复印象"] = len(ids)

    # ② 过期短期记忆：这里**真删**（purge_expired 会留最新 300 条兜底，体检要的是「过期就该清」）
    cutoff = now_ms() - int(get_config().get("short_term_hours", 72)) * 3600_000
    expired = int(scalar("SELECT COUNT(*) FROM memories WHERE kind=? AND ts_ms<?", (SHORT, cutoff)) or 0)
    out["过期短期"] = expired
    if expired and not dry_run:
        with tx() as conn:
            conn.execute("DELETE FROM memories WHERE kind=? AND ts_ms<?", (SHORT, cutoff))

    # ③ 占位名字：抹掉，等平台下次报真名自动补回来
    ph = "','".join(PLACEHOLDER_NAMES)
    bad = rows(f"SELECT uid FROM people WHERE name IN ('{ph}')")
    out["占位名字档案"] = len(bad)
    if bad and not dry_run:
        with tx() as conn:
            for r in bad:
                conn.execute("UPDATE people SET name='' WHERE uid=?", (str(r["uid"]),))
        out["抹掉的占位名字"] = len(bad)

    return out


def pending_short_since(ts_ms: int, *, limit: int = 200) -> list[dict[str, Any]]:
    """取某时刻之后的新短期记忆（供提炼工序消费）。"""

    return rows(
        "SELECT * FROM memories WHERE kind=? AND ts_ms>=? ORDER BY ts_ms ASC LIMIT ?",
        (SHORT, int(ts_ms), limit),
    )


def last_consolidate_ms() -> int:
    row = one("SELECT value FROM meta WHERE key='last_consolidate_ms'")
    return int(row["value"]) if row and str(row["value"]).isdigit() else 0


# ── 启发式记忆自然拉起 ────────────────────────────────────────────────────────
#
# 学的是内圈 `src/maisaka/memory/heuristic_injector.py` 的做法（它是两级的）：
#   1) 先用最近这一窗对话，让模型写一句「现在是什么局面」——不拿原话去搜，原话
#      又短又碎，命中率低；印象里有话题、有情绪、有在场的人，检索才抓得住。
#   2) 拿这句印象去搜长期记忆，**超量取**（limit×4）再过滤、去重、截断。
# 另外它有一条我们必须抄的纪律：**越界默认拒绝**——别处记的东西不许在这个场合
# 冒出来（群里的私房话、私聊里别人说的话），除非显式开了跨场合。

HEURISTIC_MARKER = "【想起来的-内部参考】"

# 检索时要跳过的纯噪音（上传提示、纯 @ 之类）——想起这些对她没用
RECALL_NOISE = ("[文件", "[图片", "[语音", "[视频", "[表情")

_IMPRESSION_CACHE: dict[str, dict[str, Any]] = {}


def _msg_count(where_key: str) -> int:
    return int(scalar("SELECT COUNT(1) FROM messages WHERE where_key=? AND is_bot=0", (where_key,)) or 0)


def active_people(where_key: str, *, window: int = 40) -> set[str]:
    """这个场合里「在场」的人：uid、群名片、档案里的名字全收，用来卡人物事实。"""

    out: set[str] = set()
    for m in rows(
        "SELECT who_id, who_name FROM messages WHERE where_key=? ORDER BY ts_ms DESC LIMIT ?",
        (where_key, int(window)),
    ):
        for k in ("who_id", "who_name"):
            v = str(m.get(k) or "").strip()
            if v:
                out.add(v)
    if out:
        for p in rows("SELECT uid, name, nickname, call_name, aliases FROM people"):
            names = {
                str(p.get("uid") or ""),
                str(p.get("name") or ""),
                str(p.get("nickname") or ""),
                str(p.get("call_name") or ""),
            }
            names |= {str(a).strip() for a in as_list(p.get("aliases"))}
            names = {n for n in names if n}
            if names & out:
                out |= names
    return out


def impression_of(
    where_key: str,
    *,
    window: int = 20,
    force: bool = False,
    min_new: int = 6,
    ttl_s: int = 600,
) -> str:
    """用最近这段对话写一句「现在是什么局面」，拿去检索长期记忆（失败返回空串）。

    带闸门：同一场合 TTL 内不重算，新消息不够也不重算——这函数会真调一次模型，
    不能每句话都调。
    """

    if not where_key:
        return ""
    if not bool(get_config().get("heuristic_impression")):
        return ""
    now = now_ms()
    st = _IMPRESSION_CACHE.setdefault(str(where_key), {})
    total = _msg_count(where_key)
    if not force and st.get("text"):
        fresh = (now - int(st.get("at") or 0)) < int(ttl_s) * 1000
        grew = total - int(st.get("count") or 0) >= int(min_new)
        if fresh and not grew:
            return str(st.get("text") or "")
    since = now - 3 * 86400_000
    win = rows(
        "SELECT who_name, text, is_bot FROM messages WHERE where_key=? AND ts_ms>=? "
        "ORDER BY ts_ms DESC LIMIT ?",
        (where_key, since, int(window)),
    )
    if len(win) < 3:
        return ""
    lines = []
    for m in reversed(win):
        who = "她" if m.get("is_bot") else (str(m.get("who_name") or "某人").strip() or "某人")
        text = " ".join(str(m.get("text") or "").split())
        if not text:
            continue
        lines.append(f"- {who}：{text[:120]}")
    if not lines:
        return ""
    from . import llm  # 局部导入：memory 是底层，llm 要连网，别在 import 期就拉起来

    prompt = (
        "下面是一段聊天记录。用**一句中文**写清楚「现在是个什么局面」："
        "在聊什么、什么气氛、谁在场。不要评价、不要建议、不要复述原话，只写局面。\n\n"
        + "\n".join(lines)
    )
    # 印象是「顺手看一眼」的活：先用配置里的轻量模型（llm_cheap_model，快且不烧思考），
    # 不行再退回她说话用的大脑。max_tokens 给小了会全花在思考上、正文空手而归
    # （实测 deepseek-v4.1-flash：1200 料都不够，2000 才吐出一句话）。
    utility = (get_config().llm_cheap_model or "").strip()
    text = ""
    for _model in ([utility] if utility else []) + [None]:
        try:
            got = llm.chat(
                [{"role": "user", "content": prompt}],
                model=_model,
                temperature=0.2,
                max_tokens=2000,
                retries=0,
                timeout=40.0,
                connect_timeout=0.7,
                fallback_reasoning=False,
                session_key='impression',
            )
            text = " ".join(str(got or "").split())
        except Exception:  # noqa: BLE001 - 印象拿不到就退回原话，不耽误这一轮
            text = ""
        if text:
            break
    # 模型有时会先吐一个英文残字再写正文（实测出现过「mode、Schließlich、…」），砍掉它
    text = re.sub(r"^[A-Za-z][A-Za-z0-9_.\- ]{0,20}[、,，:：]\s*", "", text).strip()
    if len(text) > 200:
        text = text[:200]
    _IMPRESSION_CACHE[str(where_key)] = {"text": text, "at": now, "count": total}
    return text


def _scope_allowed(m: Mapping[str, Any], *, where_key: str, people: set[str], cross_chat: bool = False) -> bool:
    """这条记忆允许在这个场合被想起来吗——**默认拒绝**。

    · 本场合记的 → 放行
    · 别处记的 → 只有开了跨场合才放行
    · 没写场合、但挂着某个人（人物事实/印象） → 这个人得在场
    · 没写场合、也没挂人（自己攒的通用常识） → 放行
    """

    w = str(m.get("where_key") or "").strip()
    if w and w == where_key:
        return True
    if w and w != where_key:
        return bool(cross_chat)
    subject = str(m.get("subject") or "").strip()
    if subject:
        return subject in people
    return True


def heuristic_recall(
    where_key: str,
    *,
    impress: str = "",
    limit: int = 4,
    window: int = 20,
    cross_chat: bool = False,
) -> list[dict[str, Any]]:
    """自然拉起：印象 → 检索（超量）→ 越界过滤 → 去重 → 截断。"""

    if not bool(get_config().get("heuristic_recall_enabled")):
        return []
    limit = max(1, int(limit))
    recap = str(impress or "").strip() or impression_of(where_key, window=window)
    if not recap:
        # 印象拿不到就退回最近几句原话——宁可降级成关键词搜，也不要空手
        recap = " ".join(
            str(r.get("text") or "")
            for r in rows(
                "SELECT text FROM messages WHERE where_key=? ORDER BY ts_ms DESC LIMIT 6",
                (where_key,),
            )
        )
    recap = " ".join(recap.split())
    if not recap:
        return []
    picked = recall(recap, where_key=where_key, limit=max(limit * 4, limit), min_score=0.5, mark=False, cross_chat=cross_chat)
    people = active_people(where_key, window=int(window) * 2)
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for m in picked:
        if _included.get() is not None and m['id'] in _included.get():
            continue
        content = clean_line(m.get("content") or "")
        # 噪音：上传提示，以及「只 @ 了一下」这种没信息量的行
        if not content or any(content.startswith(p) for p in RECALL_NOISE):
            continue
        m = dict(m, content=content)
        if content.startswith("@") and len(content) <= 16:
            continue
        if not _scope_allowed(m, where_key=where_key, people=people, cross_chat=cross_chat):
            continue
        key = str(m.get("dedup") or m.get("content") or "")
        if not key or key in seen:
            continue
        seen.add(key)
        out.append(m)
        if len(out) >= limit:
            break
    mark_recalled(out)
    return out


def heuristic_block(
    where_key: str,
    *,
    limit: int = 4,
    window: int = 20,
    cross_chat: bool = False,
    impress: str = "",
) -> str:
    """给提示词用的「想起来的」块；没有就返回空串。"""

    hits = heuristic_recall(where_key, impress=impress, limit=limit, window=window, cross_chat=cross_chat)
    if not hits:
        return ""
    lines = [
        HEURISTIC_MARKER,
        "这是顺着眼下这个场合自然想起来的旧事。只当背景理解，别逐字念给谁听；"
        "跟眼前正在聊的冲突时，以眼前为准。",
        "",
    ]
    for i, m in enumerate(hits, start=1):
        content = clean_line(m.get("content") or "")
        if not content:
            continue
        if len(content) > 180:
            content = content[:180].rstrip() + "…"
        marks = []
        subject = str(m.get("subject") or "").strip()
        if subject and subject not in where_key:
            marks.append(f"关于{subject}")
        w = str(m.get("where_key") or "").strip()
        if w and w != where_key:
            marks.append("别处记的")
        tag = f"（{'·'.join(marks)}）" if marks else ""
        lines.append(f"{i}. {tag}{content}")
    return "\n".join(lines).strip() if len(lines) > 3 else ""
