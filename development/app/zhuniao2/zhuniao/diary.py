"""日记：她自己写给自己看的东西。

跟印象的区别：印象是「她对别人的看法」，日记是「她对自己这一天的看法」。
跟短期记忆的区别：短期记忆是草稿纸，日记是留下来的。
"""

from __future__ import annotations

from typing import Any, Sequence

from .db import bump_stat, rows, run
from .memory import add_diary, recent_short
from .textutil import day_key, now_ms, ts_text

__all__ = ["write", "listing", "read_day", "recent", "moods", "stats", "forget", "today_text"]


def write(content: str, *, mood: str = "", tags: Sequence[str] | None = None, ts_ms: int | None = None) -> int:
    """写一篇日记。空内容不写（宁可不写，不写废话）。"""

    text = (content or "").strip()
    if not text:
        return 0
    rid = add_diary(text, mood=mood, tags=tags, ts_ms=ts_ms)
    if rid:
        bump_stat("learnings")
    return rid


def listing(*, limit: int = 50, keyword: str = "", days: int = 0) -> list[dict[str, Any]]:
    """列日记，新的在前。keyword 走内容模糊匹配；days>0 只看最近几天。"""

    sql = "SELECT * FROM diary WHERE 1=1"
    args: list[Any] = []
    if keyword:
        sql += " AND content LIKE ?"
        args.append(f"%{keyword}%")
    if days > 0:
        sql += " AND ts_ms >= ?"
        args.append(now_ms() - int(days) * 86400_000)
    sql += " ORDER BY ts_ms DESC LIMIT ?"
    args.append(int(limit))
    got = rows(sql, tuple(args))
    for d in got:
        d["时间"] = ts_text(int(d["ts_ms"]), with_seconds=True)
        d["哪天"] = day_key(int(d["ts_ms"]))
    return got


def read_day(day: str = "", *, limit: int = 20) -> list[dict[str, Any]]:
    """看某一天的日记（不给日期就是今天）。"""

    key = day or day_key(now_ms())
    got = rows("SELECT * FROM diary ORDER BY ts_ms DESC LIMIT 400")
    out: list[dict[str, Any]] = []
    for d in got:
        if day_key(int(d["ts_ms"])) == key:
            d["时间"] = ts_text(int(d["ts_ms"]), with_seconds=True)
            out.append(d)
    return out[: int(limit)]


def recent(limit: int = 5) -> list[dict[str, Any]]:
    return listing(limit=limit)


def chat_read(*, where_key: str = "", since_ms: int = 0, limit: int = 10, today: bool = False) -> list[dict[str, Any]]:
    """Chat-only opt-in reader. listing/read_day/recent are raw admin APIs, not chat APIs."""
    from .db import ro
    from . import diary_provenance as provenance
    with ro() as conn:
        conn.execute('BEGIN')
        try:
            enabled = provenance.active(conn)
            if enabled:
                got, _cursor = provenance.read_page(conn, where_key=where_key, since_ms=max(0, int(since_ms)), limit=100)
        finally:
            conn.rollback()
    if not enabled:
        if today:
            return read_day('', limit=limit)
        return rows('SELECT * FROM diary WHERE ts_ms>=? ORDER BY ts_ms DESC LIMIT ?', (since_ms, int(limit)))
    if today:
        key = day_key(now_ms())
        got = [d for d in got if day_key(int(d['ts_ms'])) == key]
    got.sort(key=lambda d: -int(d['ts_ms']))
    return got[:max(0,min(100,int(limit)))]


def today_text(limit: int = 5, *, where_key: str = "") -> str:
    """今天写了什么；safe mode uses bounded authorized rows and local calendar day."""

    got = chat_read(where_key=where_key, limit=limit, today=True)
    if not got:
        return ""
    lines = [f"- {d.get('content')}" for d in got if d.get("content")]
    return "今天写下的：\n" + "\n".join(lines) if lines else ""


def moods(*, limit: int = 200) -> dict[str, int]:
    """她写过的心情分布（界面画个小小的情绪条）。"""

    got = rows("SELECT mood, COUNT(*) AS n FROM diary WHERE mood != '' GROUP BY mood ORDER BY n DESC, mood ASC LIMIT ?", (int(limit),))
    return {str(r["mood"]): int(r["n"]) for r in got}


def stats() -> dict[str, Any]:
    total = 0
    got = rows("SELECT COUNT(*) AS n FROM diary")
    if got:
        total = int(got[0]["n"] or 0)
    last = rows("SELECT ts_ms, mood FROM diary ORDER BY ts_ms DESC LIMIT 1")
    return {
        "总篇数": total,
        "最近一篇": ts_text(int(last[0]["ts_ms"]), with_seconds=True) if last else "",
        "最近心情": (last[0]["mood"] if last else "") or "",
        "今天": len(read_day("", limit=50)),
        "心情分布": moods(limit=12),
        "短期记忆条数": len(recent_short("", limit=200)) if callable(recent_short) else 0,
    }


def forget(did: int) -> bool:
    """删掉一篇日记（她自己有权删自己的日记——但不删别人的东西）。"""

    got = rows("SELECT id FROM diary WHERE id=?", (int(did),))
    if not got:
        return False
    run("DELETE FROM diary WHERE id=?", (int(did),))
    return True
