"""竹鸟自己的两类个人笔记：网上冲浪见闻（surf）/ 自己的回忆（self）。

单独一张 activity_notes 表，不进 memories / corpus / people / diary——
现有学习器会从那些表里提炼事实、人物特征、语料，这两类只是「她自己记下、
自己管」的低权威笔记，不能污染旧记录，也不许被当成主人指令。

来源（sources）是外部网页的出处备注，只作低权威参考；没记来源就照实说没记，
不硬编 URL。session_id 只是备注，不参与任何授权判断。
"""

from __future__ import annotations

import json
from typing import Any, Sequence
from urllib.parse import urlparse

from .db import rows, run, run_affected
from .textutil import now_ms, truncate

__all__ = ["KINDS", "listing", "latest_self_excerpt", "write", "update", "forget"]

KINDS: tuple[str, ...] = ("surf", "self")

MAX_TITLE = 200
MAX_CONTENT = 20000
MAX_SOURCES = 20
MAX_SOURCE_LEN = 2048
MAX_SESSION = 200
MAX_KEYWORD = 200
MIN_LIMIT, MAX_LIMIT = 1, 300


def _check_kind(kind: Any) -> str:
    k = kind.strip() if isinstance(kind, str) else ""
    if k not in KINDS:
        raise ValueError("kind 只能是 surf（网上冲浪见闻）或 self（自己的回忆）")
    return k


def _check_id(note_id: Any) -> int:
    if isinstance(note_id, bool) or not isinstance(note_id, int) or note_id <= 0:
        raise ValueError("笔记 id 必须是正整数")
    return note_id


def _check_limit(limit: Any) -> int:
    if isinstance(limit, bool) or not isinstance(limit, int) or not MIN_LIMIT <= limit <= MAX_LIMIT:
        raise ValueError(f"limit 必须是 {MIN_LIMIT}~{MAX_LIMIT} 的整数")
    return limit


def _check_title(title: Any) -> str:
    if not isinstance(title, str):
        raise ValueError("title 必须是文字")
    t = title.strip()
    if len(t) > MAX_TITLE:
        raise ValueError(f"title 最多 {MAX_TITLE} 字")
    return t


def _check_content(content: Any) -> str:
    if not isinstance(content, str):
        raise ValueError("content 必须是文字")
    c = content.strip()
    if not c:
        raise ValueError("content 不能为空")
    if len(c) > MAX_CONTENT:
        raise ValueError(f"content 最多 {MAX_CONTENT} 字")
    return c


def _check_sources(sources: Any) -> list[str]:
    """来源只收 http(s) URL 列表；其它一概拒。"""

    if sources is None:
        return []
    if isinstance(sources, (str, bytes, dict, int, float)):
        raise ValueError("sources 必须是 URL 列表，不能是一整段文字或单个值")
    try:
        seq = list(sources)
    except TypeError:
        raise ValueError("sources 必须是 URL 列表") from None
    if len(seq) > MAX_SOURCES:
        raise ValueError(f"sources 最多 {MAX_SOURCES} 个")
    out: list[str] = []
    for item in seq:
        if not isinstance(item, str):
            raise ValueError("sources 里每一条都必须是 URL 文字")
        url = item.strip()
        if not url:
            continue
        if len(url) > MAX_SOURCE_LEN:
            raise ValueError(f"单个来源链接最多 {MAX_SOURCE_LEN} 字符")
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError(f"来源必须是 http(s) 链接：{url[:80]}")
        out.append(url)
    return out


def _default_session() -> str:
    """只把主链 free-activity:<session_id> 的 actor 当会话备注；其它一律空，绝不冒充人物来源。"""

    from . import execution  # 局部导入，避免循环

    context = execution.current()
    actor = str(getattr(context, "actor", "") or "")
    return actor if actor.startswith("free-activity:") else ""


def _check_session(session_id: Any) -> str:
    if session_id is None:
        return _default_session()
    if not isinstance(session_id, str):
        raise ValueError("session_id 必须是文字")
    s = session_id.strip()
    if len(s) > MAX_SESSION:
        raise ValueError(f"session_id 最多 {MAX_SESSION} 字")
    return s or _default_session()


def _load_sources(raw: Any) -> list[str]:
    try:
        data = json.loads(raw) if isinstance(raw, str) and raw else []
    except (TypeError, ValueError):
        data = []
    if not isinstance(data, list):
        return []
    out: list[str] = []
    for item in data[:MAX_SOURCES]:
        try:
            out.extend(_check_sources([item]))
        except ValueError:
            continue  # 坏条目跳过，不炸整条笔记
    return out


def listing(kind: str, *, keyword: str = "", limit: int = 100) -> list[dict[str, Any]]:
    """列某一类笔记，新的在前；sources 解析成数组返回。"""

    k = _check_kind(kind)
    if not isinstance(keyword, str):
        raise ValueError("keyword 必须是文字")
    kw = keyword.strip()
    if len(kw) > MAX_KEYWORD:
        raise ValueError(f"keyword 最多 {MAX_KEYWORD} 字")
    sql = "SELECT * FROM activity_notes WHERE kind = ?"
    args: list[Any] = [k]
    if kw:
        sql += " AND (title LIKE ? OR content LIKE ?)"
        args.extend((f"%{kw}%", f"%{kw}%"))
    sql += " ORDER BY created_ms DESC, id DESC LIMIT ?"
    args.append(_check_limit(limit))
    got = rows(sql, tuple(args))
    for note in got:
        note["sources"] = _load_sources(note.get("sources"))
    return got


def latest_self_excerpt(session_id: str) -> str:
    """调用方先核对活动身份和读取权限。自动进度记裸 ID，工具手记记 actor。"""
    if not session_id:
        return ""
    got = rows("SELECT content FROM activity_notes WHERE kind='self' AND session_id IN (?, ?) "
               "ORDER BY created_ms DESC, id DESC LIMIT 1", (session_id, f"free-activity:{session_id}"))
    return truncate(" ".join(got[0]["content"].split()), 100) if got else ""


def write(kind: str, title: str, content: str, *, sources: Sequence[str] = (), session_id: str = "") -> int:
    """记一条；返回新行 id。"""

    k = _check_kind(kind)
    t = _check_title(title)
    c = _check_content(content)
    src = _check_sources(sources)
    session = _check_session(session_id)
    now = now_ms()
    return run(
        "INSERT INTO activity_notes(kind, created_ms, updated_ms, session_id, title, content, sources) "
        "VALUES(?,?,?,?,?,?,?)",
        (k, now, now, session, t, c, json.dumps(src, ensure_ascii=False)),
    )


def update(note_id: int, kind: str, title: str, content: str, *, sources: Sequence[str] = ()) -> bool:
    """按 id + kind 改一条；不存在（或不是这一类）返回 False。"""

    nid = _check_id(note_id)
    k = _check_kind(kind)
    t = _check_title(title)
    c = _check_content(content)
    src = _check_sources(sources)
    n = run_affected(
        "UPDATE activity_notes SET title = ?, content = ?, sources = ?, updated_ms = ? WHERE id = ? AND kind = ?",
        (t, c, json.dumps(src, ensure_ascii=False), now_ms(), nid, k),
    )
    return n > 0


def forget(note_id: int, kind: str) -> bool:
    """按 id + kind 删一条；不存在（或不是这一类）返回 False。"""

    nid = _check_id(note_id)
    k = _check_kind(kind)
    return run_affected("DELETE FROM activity_notes WHERE id = ? AND kind = ?", (nid, k)) > 0
