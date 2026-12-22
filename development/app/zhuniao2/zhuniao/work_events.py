"""运行现场：真实收件、执行关联、工具摘要与发送回执。

展示原文有界；工具摘要沿 tool_record 脱敏，不保存原始参数、QQ响应、凭证或媒体地址。
消息有数据库行时只存引用；旧事件没有来源/关联就保持未知，绝不按时间猜因果。
事件旁路失败不改变业务事实；缺少事件不等于动作没发生。
"""
from __future__ import annotations

from contextlib import contextmanager
import json
import sqlite3
import time
from typing import Any

from . import db
from .textutil import now_ms, truncate

KINDS = frozenset({"tool_start", "tool_result", "progress", "context_compressed", "subagent_message",
                   "message_received", "input_prepare", "turn_input", "message_sent", "intention_batch",
                   "model_request", "vector_request", "observation_script"})
MAX_TEXT = 2000

# 工作现场只留最近 5 天：不跑定时清理，下一次写入时在同一事务里顺带淘汰更早的行。
RETENTION_MS = 5 * 24 * 60 * 60 * 1000


def _meter_tx():
    """只尝试写入已有主库一次，不让争抢写锁耗尽观察作业的时限。"""
    uri = db.db_path().resolve().as_uri() + "?mode=rw"
    return db._transaction(sqlite3.connect(uri, uri=True, timeout=0, isolation_level=None), retries=1)


def append(kind: str, *, context: Any, tool: str = "", status: str = "", text: str = "",
           ms: int = 0, call_id: str = "", details: dict | None = None) -> int:
    if kind not in KINDS:
        raise ValueError(f"不认识的事件类型：{kind}")
    now = now_ms()
    fast = kind == "progress" and (details or {}).get("phase") in ("video_sampling", "activity_review", "file_material")
    tx = _meter_tx if fast or kind in ("vector_request", "observation_script") else db.tx
    with tx() as conn:
        cur = conn.execute(
            "INSERT INTO work_events(ts_ms, run_id, parent_id, kind, tool, status, text, ms, call_id, details) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (now, str(getattr(context, "id", "") or ""), str(getattr(context, "parent_id", "") or ""),
             kind, truncate(tool, 200, ""), truncate(status, 200, ""), truncate(text, MAX_TEXT, ""),
             max(0, int(ms or 0)), truncate(call_id, 64, ""), json.dumps(details or {}, ensure_ascii=False)))
        # 严格早于截止时间才删：刚好 5 天、未来时间都保留。删除失败随事务回滚，插入不会留下。
        conn.execute("DELETE FROM work_events WHERE ts_ms < ?", (now - RETENTION_MS,))
        return cur.lastrowid or 0


def emit(kind: str, *, context: Any = None, **kwargs: Any) -> int | None:
    """Only trusted Python producers pass bounded display fields; never raw transport data."""
    try:
        from . import execution
        return append(kind, context=context or execution.current(), **kwargs)
    except Exception:
        return None


@contextmanager
def observation_script(mode: str, link: dict):
    """只包围解释器调用。取数、试跑准备、结果交付各自结算。"""
    started = time.perf_counter()
    status = "failed"
    try:
        yield
        status = "ok"
    finally:
        try:
            from . import execution
            ctx = execution.current()
            if ctx and ctx.id:
                append("observation_script", context=ctx, status=status,
                       ms=int((time.perf_counter() - started) * 1000),
                       details=dict(mode=mode, id=link.get("id", ""), revision=link.get("revision", 0),
                                    run_id=link["run_id"] if mode == "scheduled" else ""))
        except Exception:
            pass  # 计量不能遮住解释器原有的结果或异常。


def content_type(text: str) -> str:
    image, file = "[图片]" in text or "[表情]" in text, "[文件]" in text
    rest = text.replace("[图片]", "").replace("[表情]", "").replace("[文件]", "").strip()
    return "mixed" if (image or file) and (rest or image and file) else "image" if image else "file" if file else "text"


def list_events(after: int = 0, limit: int = 100, *, latest: bool = False) -> dict[str, Any]:
    """纯读游标；一页一次批量获取引用消息，缺失明确标注。

    latest=True 时只取游标之后最新的 limit 条（id 倒序取再翻回时间正序），
    页面进入即可直接看到最新窗口，不必从最早逐页翻历史。
    只展示最近 5 天：静默超过 5 天的旧事件不显示；物理行由下一次写入顺带淘汰。
    """
    if type(after) is not int or after < 0:
        raise ValueError("after 必须是非负整数")
    if type(limit) is not int or not 1 <= limit <= 200:
        raise ValueError("limit 必须是 1..200 的整数")
    if type(latest) is not bool:
        raise ValueError("latest 必须是布尔值")
    cutoff = now_ms() - RETENTION_MS
    if latest:
        got = db.rows("SELECT id, ts_ms, run_id, parent_id, kind, tool, status, text, ms, call_id, details "
                      "FROM work_events WHERE id > ? AND ts_ms >= ? ORDER BY id DESC LIMIT ?",
                      (after, cutoff, limit))
        got.reverse()
    else:
        got = db.rows("SELECT id, ts_ms, run_id, parent_id, kind, tool, status, text, ms, call_id, details "
                      "FROM work_events WHERE id > ? AND ts_ms >= ? ORDER BY id ASC LIMIT ?",
                      (after, cutoff, limit))
    ids = set()
    for row in got:
        try:
            details = json.loads(row["details"])
        except (TypeError, ValueError):
            details = {}
        row["details"] = details if isinstance(details, dict) else {}
        if (row['kind'] == 'progress' and row['status'] == 'failed'
                and row['details'].get('stage') == 'window_notice'):
            from .chat_windows import NOTICE_ERRORS
            code = row['text'] if row['text'] in NOTICE_ERRORS else 'selection_failed'
            row['details']['code'] = code
            row['text'] = NOTICE_ERRORS[code]
        if row["kind"] == "message_received" and type(row["details"].get("message_id")) is int:
            ids.add(row["details"]["message_id"])
    messages = {m["id"]: m for m in db.rows(
        "SELECT id, where_key, text FROM messages WHERE id IN (" + ",".join("?" for _ in ids) + ")", tuple(ids))} if ids else {}
    for row in got:
        if row["kind"] != "message_received" or not row["details"].get("message_id"):
            continue
        message = messages.get(row["details"]["message_id"])
        if message is None or message["where_key"] != row["details"].get("where_key"):
            row["text"] = "原消息内容不可用"
            row["details"]["content_unavailable"] = True
        else:
            row["text"] = truncate(message["text"], MAX_TEXT, "")
            row["details"]["truncated"] = bool(row["details"].get("truncated") or len(message["text"]) > MAX_TEXT)
    return {"events": got, "next_after": int(got[-1]["id"]) if got else after}
