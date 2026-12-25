"""意向的民用时间周期。只计算时点，不持有时钟或数据库。"""
import time
from bisect import bisect_right
from calendar import monthrange, timegm
from datetime import UTC, date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MS = timedelta(milliseconds=1)
_MAX_MS = (datetime.max.replace(tzinfo=UTC) - _EPOCH) // _MS


def _local_offset(seconds: int) -> int:
    """与署理共用本机 localtime；不用当前固定偏移，也不依赖 Windows 的 tm_gmtoff。"""
    return timegm(time.localtime(seconds)) - seconds


def local_ms(wall: datetime) -> int:
    """把本机墙钟读数换成绝对毫秒。重叠取第一次，缺口按跳变幅度顺延。"""
    seconds, millis = divmod((wall.replace(tzinfo=UTC) - _EPOCH) // _MS, 1000)
    # 从前后两侧取偏移，回投目标确认。只用 localtime，避免 mktime 的歧义处理因平台而异。
    forward = None
    for probe in (seconds - 86400, seconds + 86400):
        try:
            offset = _local_offset(probe)
            candidate = seconds - offset
            actual = _local_offset(candidate)
        except (OverflowError, OSError, ValueError):
            continue  # 系统时钟边界的一侧可能不可用。
        if actual == offset:
            return candidate * 1000 + millis
        if actual > offset:
            forward = candidate
    if forward is not None:
        return forward * 1000 + millis
    raise ValueError("本机时区无法表示该时刻")


def _anchor(spec: dict) -> datetime:
    if "interval_ms" in spec:
        raise ValueError("日历重复不能与 interval_ms 混用")
    if spec.get("repeat") not in ("daily", "weekly", "monthly", "month_end"):
        raise ValueError("spec.repeat 须为 daily、weekly、monthly 或 month_end")
    try:
        zone = None if spec.get("zone") == "local" else ZoneInfo(spec.get("zone"))
    except (TypeError, ValueError, ZoneInfoNotFoundError, OSError) as exc:
        raise ValueError("spec.zone 须为 IANA 时区或 local") from exc
    try:
        at = datetime.fromisoformat(spec.get("at"))
        if at.tzinfo is None or not 0 <= (at - _EPOCH) // _MS <= _MAX_MS:
            raise ValueError
        if zone is None:
            seconds = (at - _EPOCH) // timedelta(seconds=1)
            zone = timezone(timedelta(seconds=_local_offset(seconds)))
        local = at.astimezone(zone)
    except (TypeError, ValueError, OverflowError, OSError) as exc:
        raise ValueError("spec.at 须为带时区且在有效范围内的 ISO 日期时间") from exc
    if spec["repeat"] == "month_end" and local.day != monthrange(local.year, local.month)[1]:
        raise ValueError("month_end 的 spec.at 在指定时区须为月末")
    return local


def validate(kind: str, spec: dict) -> None:
    """旧条件不解释为日历；指定任一日历字段就必须有完整的时间规则。"""
    if "repeat" not in spec and "zone" not in spec:
        return
    if kind != "time":
        raise ValueError("只有 time 条件可指定 repeat 和 zone")
    _anchor(spec)


def due_range(spec: dict, first_ms: int, now_ms: int) -> dict:
    """从已到期游标算到 now_ms（含）。对有限序号二分，不逐期补跑。"""
    anchor = _anchor(spec)
    repeat = spec["repeat"]
    days = {"daily": 1, "weekly": 7}.get(repeat)
    if days:
        limit = (date.max - anchor.date()).days // days
    else:
        limit = (date.max.year - anchor.year) * 12 + 12 - anchor.month

    def instant(index):
        # 首次尊重 at 指定的实际瞬间。后续 fold=0：重叠取第一次，缺口按跳变幅度顺延。
        if index == 0:
            local = anchor
        elif days:
            local = anchor + timedelta(days=index * days)
        else:
            year, month = divmod(anchor.month - 1 + index, 12)
            year += anchor.year
            month += 1
            end = monthrange(year, month)[1]
            day = end if repeat == "month_end" else min(anchor.day, end)
            local = anchor.replace(year=year, month=month, day=day, fold=0)
        if index and spec["zone"] == "local":
            try:
                return local_ms(local)
            except ValueError:
                # Windows 的 localtime 上界可能早于 date.max，二分时把越界序号排在最后。
                return _MAX_MS + 1
        return (local - _EPOCH) // _MS

    # 游标本身计一次；即使单独改过游标，其后也仍按原锚点排期。
    indices = range(limit + 1)
    start = bisect_right(indices, first_ms, key=instant)
    stop = bisect_right(indices, min(now_ms, _MAX_MS), lo=start, key=instant)
    last = instant(stop - 1) if stop > start else first_ms
    following = instant(stop) if stop <= limit else None
    if following is not None and following > _MAX_MS:
        following = None
    return dict(first_ms=first_ms, last_ms=last, count=1 + stop - start,
                repeat=repeat, zone=spec["zone"], next_due_ms=following)
