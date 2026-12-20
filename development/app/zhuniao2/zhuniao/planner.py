"""Calendar and weekly timetable business boundary; records are reference data, not instructions."""
from __future__ import annotations

import re
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from . import db
from .textutil import now_ms

_TABLES = {"events": "calendar_events", "classes": "weekly_classes"}
_COMMON = {"title", "start_time", "end_time", "location", "notes"}


def check_int(value: Any, name: str, minimum: int = 1, maximum: int | None = None) -> int:
    if type(value) is not int or value < minimum or (maximum is not None and value > maximum):
        raise ValueError(f"{name} 必须是 {minimum}~{maximum or '不限'} 的整数")
    return value


def check_date(value: Any) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise ValueError("date 必须是 YYYY-MM-DD")
    try:
        date.fromisoformat(value)
    except ValueError:
        raise ValueError("date 必须是真实日期") from None
    return value


def date_range(start: Any = "", end: Any = "") -> tuple[str, str]:
    if start == "":
        start = datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()
    start = check_date(start)
    end = check_date(start if end == "" else end)
    if not 0 <= (date.fromisoformat(end) - date.fromisoformat(start)).days < 366:
        raise ValueError("日期范围须顺序正确且含首尾最多366天")
    return start, end


def _validate(kind: str, body: Any) -> dict[str, Any]:
    _TABLES[kind]
    day = "date" if kind == "events" else "weekday"
    if not isinstance(body, dict) or body.keys() - (_COMMON | {day}):
        raise ValueError("body 必须是对象且不能含未知字段")
    out: dict[str, Any] = {}
    for key, size in (("title", 200), ("location", 200), ("notes", 2000)):
        value = body.get(key, "")
        if not isinstance(value, str) or len(value) > size or (key == "title" and not value.strip()):
            raise ValueError(f"{key} 必须是文字，最多{size}字" + ("且不能为空" if key == "title" else ""))
        out[key] = value
    out[day] = check_date(body.get(day)) if kind == "events" else check_int(body.get(day), day, 1, 7)
    for key in ("start_time", "end_time"):
        value = body.get(key, "")
        if not isinstance(value, str) or (value != "" and not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", value)):
            raise ValueError(f"{key} 必须是 HH:MM")
        out[key] = value
    start, end = out["start_time"], out["end_time"]
    if not (kind == "events" and start == end == "") and (not start or not end or end <= start):
        raise ValueError("起止时间须同时填写且 end_time > start_time，不支持跨日")
    return out


def list_events(start: str = "", end: str = "") -> list[dict[str, Any]]:
    start, end = date_range(start, end)
    return db.rows("SELECT * FROM calendar_events WHERE date BETWEEN ? AND ? ORDER BY date,start_time,id", (start, end))


def list_classes(weekday: int = 0) -> list[dict[str, Any]]:
    check_int(weekday, "weekday", 0, 7)
    return db.rows("SELECT * FROM weekly_classes" + (" WHERE weekday=?" if weekday else "")
                   + " ORDER BY weekday,start_time,id", (weekday,) if weekday else ())


def create(kind: str, body: dict[str, Any]) -> int:
    values = _validate(kind, body)
    now = now_ms()
    values.update(created_ms=now, updated_ms=now)
    return db.run(f"INSERT INTO {_TABLES[kind]} ({','.join(values)}) VALUES ({','.join('?' for _ in values)})", tuple(values.values()))


def update(kind: str, item_id: int, body: dict[str, Any]) -> bool:
    check_int(item_id, "id")
    values = _validate(kind, body)
    values["updated_ms"] = now_ms()
    return db.run_affected(f"UPDATE {_TABLES[kind]} SET {','.join(key + '=?' for key in values)} WHERE id=?",
                           (*values.values(), item_id)) > 0


def delete(kind: str, item_id: int) -> bool:
    check_int(item_id, "id")
    return db.run_affected(f"DELETE FROM {_TABLES[kind]} WHERE id=?", (item_id,)) > 0
