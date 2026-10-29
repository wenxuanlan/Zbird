"""free_activity.py — 自由活动的纯规则：时段、状态形状、主人原话授权解析。

这里不建时钟、不开线程、不碰模型：状态只落在 meta 表的一个 key 里（JSON 字符串）。
真正驱动它的是 free_activity_runtime.Runtime；工具和接口都只调这里的纯函数。

几条硬规矩（方案定案）：
- 截止是绝对截止，活动自己不能延期；重叠时段取较晚的结束，不重复加时；
- 同一段固定时段结束后不马上又开同一段；重启保留原截止，过期不补跑；
- 临时授权只 extend（取 max），不累加。
"""

from __future__ import annotations

import json
import re
import threading
from datetime import date, datetime, timedelta
from typing import Any, Callable
from zoneinfo import ZoneInfo

from . import db
from .config import get_config
from .logx import get_logger
from .textutil import now_ms, ts_text

log = get_logger("free_activity")

META_KEY = "free_activity_state"
VERSION = 1
TICK_ACTIVE_S = 1.0
TICK_IDLE_S = 5.0
DEFAULT_GRANT_MINUTES = 60  # 主人只说「去自由活动吧」时的临时授权
SAMPLE_GAP_CAP_MS = 120_000  # 采样间隔超了说明进程在睡/刚重启，那段不计入今日累计
ACTIVE_STATES = ("active", "responding", "wrapping")
STATES = ("idle", "active", "resting", "responding", "wrapping", "ended", "error")
MINUTE_MS = 60_000
DAY_MS = 86_400_000

_HHMM = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")
_STOP = re.compile(r"(停止|结束|取消|别|不要|不用|收工)[^。！？\n]{0,8}(自由活动|自己活动|自由时间)")


# --------------------------------------------------------------------- 状态
def empty_state() -> dict[str, Any]:
    """唯一状态的完整形状；旧版本缺的字段由 load() 补齐。"""

    return {
        "version": VERSION,
        "session_id": "",
        "session_key": "",  # 'scheduled:<start_ms>' / 'temporary:<start_ms>'
        "state": "idle",
        "goal": "",
        "authorization_id": "",
        "authorization_end_ms": None,
        "authorization_owner": "",
        "authorization_session": "",
        "started_ms": None,
        "deadline_ms": None,
        "ended_ms": None,
        "end_reason": "",
        "temp_start_ms": None,
        "temp_end_ms": None,
        "convo": [],
        "today": "",
        "today_active_ms": 0,
        "last_sample_ms": None,
        "rest_until_ms": None,
        "failures": 0,
        "last_error": "",
        "notify": "",  # '' | 'claimed' | 'sent' | 'failed'：先落盘再发，unknown 不重试
        "last_note_ms": None,
        "used_messages": [],
    }


def _norm(state: dict[str, Any]) -> dict[str, Any]:
    base = empty_state()
    for key, want in base.items():
        got = state.get(key, want)
        if want is None:
            base[key] = got if got in (None, 0) or type(got) is int else None
        elif type(want) is int:
            base[key] = got if type(got) is int and got >= 0 else 0
        elif type(want) is str:
            base[key] = got if type(got) is str else ""
        elif type(want) is list:
            base[key] = got if type(got) is list else []
    base["started_ms"] = _opt_ms(base["started_ms"])
    base["deadline_ms"] = _opt_ms(base["deadline_ms"])
    base["ended_ms"] = _opt_ms(base["ended_ms"])
    base["temp_start_ms"] = _opt_ms(base["temp_start_ms"])
    base["temp_end_ms"] = _opt_ms(base["temp_end_ms"])
    base["rest_until_ms"] = _opt_ms(base["rest_until_ms"])
    base["last_sample_ms"] = _opt_ms(base["last_sample_ms"])
    base["last_note_ms"] = _opt_ms(base["last_note_ms"])
    base["state"] = base["state"] if base["state"] in STATES else "idle"
    base["convo"] = [m for m in base["convo"] if isinstance(m, dict) and m.get("role") in ("system", "user", "assistant", "tool")]
    base["used_messages"] = [str(x) for x in base["used_messages"] if isinstance(x, (str, int))][-50:]
    return base


def _opt_ms(value: Any) -> int | None:
    if type(value) is int and value > 0:
        return value
    return None


def load() -> dict[str, Any]:
    raw = db.meta_get(META_KEY, "")
    if not raw:
        return empty_state()
    try:
        got = json.loads(raw)
    except Exception:  # noqa: BLE001 - 状态坏了不能把服务带崩
        log.warning("自由活动状态读不出来，按空状态继续")
        return empty_state()
    return _norm(got if isinstance(got, dict) else {})


def save(state: dict[str, Any]) -> None:
    db.meta_set(META_KEY, json.dumps(state, ensure_ascii=False, separators=(",", ":")))


# 整份 JSON 的 read-modify-write 会在 HTTP threadpool / 模型工具线程 / 事件循环之间互相覆盖
# （grant 刚延的截止、主人刚喊的停、刚设的目标都可能被旧快照整份回存抹掉）。
# ponytail: 只做「单进程一把 threading.RLock」；真要多进程/多实例同时写同一个库，
# 再升级成进程间文件锁或 DB 事务，别现在造 repository/层。
_STATE_LOCK = threading.RLock()


def mutate(fn: Callable[[dict[str, Any]], Any]) -> dict[str, Any]:
    """原子 load -> fn(state) -> save：fn 就地改并返回 None，或返回一份新 state。"""

    with _STATE_LOCK:
        state = load()
        got = fn(state)
        if isinstance(got, dict):
            state = got
        save(state)
        return state


# --------------------------------------------------------------------- 时区/时间
def timezone_name() -> str:
    return str(get_config().get("free_activity_timezone") or "Asia/Shanghai")


def zone(name: str | None = None) -> ZoneInfo:
    return ZoneInfo(name or timezone_name())


def parse_hhmm(text: Any) -> tuple[int, int] | None:
    """'22:00' -> (22, 0)；格式不对返回 None（配置校验也用这个）。"""

    if type(text) is not str:
        return None
    hit = _HHMM.match(text.strip())
    if not hit:
        return None
    return int(hit.group(1)), int(hit.group(2))


def hhmm_text(hour: int, minute: int) -> str:
    return f"{hour:02d}:{minute:02d}"


def day_key(ms: int, tz: ZoneInfo | None = None) -> str:
    return datetime.fromtimestamp(ms / 1000, tz or zone()).strftime("%Y-%m-%d")


def time_text(ms: int, tz: ZoneInfo | None = None) -> str:
    return datetime.fromtimestamp(ms / 1000, tz or zone()).strftime("%m-%d %H:%M")


def today_start_ms(ms: int, tz: ZoneInfo | None = None) -> int:
    here = tz or zone()
    d = datetime.fromtimestamp(ms / 1000, here).date()
    return int(datetime(d.year, d.month, d.day, tzinfo=here).timestamp() * 1000)


# --------------------------------------------------------------------- 时段
def _fixed_windows(now: int, here: ZoneInfo, start: str, end: str) -> list[dict[str, Any]]:
    sm, em = parse_hhmm(start), parse_hhmm(end)
    if sm is None or em is None:
        return []
    start_min, end_min = sm[0] * 60 + sm[1], em[0] * 60 + em[1]
    if start_min == end_min:
        return []  # 起点=终点：这段不启用（和安静时段同一个约定）
    today = datetime.fromtimestamp(now / 1000, here).date()
    out: list[dict[str, Any]] = []
    for offset in (-1, 0, 1):
        d: date = today + timedelta(days=offset)
        begin = datetime(d.year, d.month, d.day, start_min // 60, start_min % 60, tzinfo=here)
        if end_min > start_min:
            finish = datetime(d.year, d.month, d.day, end_min // 60, end_min % 60, tzinfo=here)
        else:  # 跨日
            nxt = d + timedelta(days=1)
            finish = datetime(nxt.year, nxt.month, nxt.day, end_min // 60, end_min % 60, tzinfo=here)
        out.append({"start_ms": int(begin.timestamp() * 1000),
                    "end_ms": int(finish.timestamp() * 1000),
                    "kind": "scheduled"})
    return out


def _temp_window(state: dict[str, Any]) -> list[dict[str, Any]]:
    begin, end = state.get("temp_start_ms"), state.get("temp_end_ms")
    if type(begin) is int and type(end) is int and end > begin:
        return [{"start_ms": begin, "end_ms": end, "kind": "temporary"}]
    return []


def merge(intervals: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """重叠/相接的时段并成一段，取较晚结束（不重复加时）；并进来的临时授权算临时。"""

    items = sorted((dict(w) for w in intervals if int(w.get("end_ms") or 0) > int(w.get("start_ms") or 0)),
                   key=lambda w: (w["start_ms"], w["end_ms"]))
    out: list[dict[str, Any]] = []
    for win in items:
        if out and win["start_ms"] <= out[-1]["end_ms"]:
            last = out[-1]
            last["end_ms"] = max(last["end_ms"], win["end_ms"])
            if win["kind"] == "temporary":
                last["kind"] = "temporary"
        else:
            out.append(dict(win))
    return out


def scheduled_windows(now: int, here: ZoneInfo, cfg: Any = None) -> list[dict[str, Any]]:
    """配置里的每日固定时段（可任意多段）展开后合并：重叠/相接的段并成一段。

    时间线、active_window、session_key 都走这里，不各算一套。
    """

    items = (cfg or get_config()).get("free_activity_windows")
    out: list[dict[str, Any]] = []
    for item in items if isinstance(items, list) else []:
        begin, _, finish = str(item).partition("-")
        out.extend(_fixed_windows(now, here, begin, finish))
    return merge(out)


def windows_now(state: dict[str, Any], *, now: int | None = None, horizon_h: int = 24) -> list[dict[str, Any]]:
    """当前 + 未来 24h 的自由时段（合并后）。界面和状态接口都按这个口径给。"""

    cfg = get_config()
    here = zone()
    now = now_ms() if now is None else int(now)
    raw = scheduled_windows(now, here, cfg) + _temp_window(state)
    limit = now + horizon_h * 3600_000
    return [w for w in merge(raw) if w["end_ms"] > now and w["start_ms"] <= limit]


def active_window(state: dict[str, Any], *, now: int | None = None) -> dict[str, Any] | None:
    """此刻正落在哪一段里（合并后的绝对截止）。"""

    now = now_ms() if now is None else int(now)
    for win in windows_now(state, now=now):
        if win["start_ms"] <= now < win["end_ms"]:
            return win
    return None


def coverage_end(state: dict[str, Any], *, now: int | None = None) -> int | None:
    win = active_window(state, now=now)
    return win["end_ms"] if win else None


def session_key(state: dict[str, Any], *, now: int | None = None) -> str:
    """这次活动的身份：同一段固定时段只开一次；临时授权每次授权是新的。"""

    now = now_ms() if now is None else int(now)
    temp = _temp_window(state)
    if any(w["start_ms"] <= now < w["end_ms"] for w in temp):
        return f"temporary:{temp[0]['start_ms']}"
    for win in scheduled_windows(now, zone()):
        if win["start_ms"] <= now < win["end_ms"]:
            return f"scheduled:{win['start_ms']}"
    return ""


# --------------------------------------------------------------------- 今日累计
def sample_today(state: dict[str, Any], now: int, active: bool) -> bool:
    """把「这会儿在活动」的时间累进今日账；返回有没有改动。"""

    changed = False
    today = day_key(now)
    if state.get("today") != today:
        state["today"] = today
        state["today_active_ms"] = 0
        state["last_sample_ms"] = None
        changed = True
    last = state.get("last_sample_ms")
    if active:
        if type(last) is int:
            gap = now - last
            if 0 < gap <= SAMPLE_GAP_CAP_MS:
                state["today_active_ms"] = int(state.get("today_active_ms") or 0) + gap
                changed = True
        state["last_sample_ms"] = now
        changed = True
    elif type(last) is int:
        state["last_sample_ms"] = None
        changed = True
    return changed


def today_active_ms(state: dict[str, Any], *, now: int | None = None) -> int:
    now = now_ms() if now is None else int(now)
    if state.get("today") != day_key(now):
        return 0
    return int(state.get("today_active_ms") or 0)


# --------------------------------------------------------------------- 主人原话授权
def requests_stop(text: str) -> bool:
    """只保留即时喊停；启动意图由模型理解并调用工具。"""

    return bool(_STOP.search((text or "").strip()))


# --------------------------------------------------------------------- 会话（协议安全）
def trim_incomplete(convo: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """丢掉尾巴上没配套的 tool_call 组：宁可整组丢，也不能留半截让下一轮重放。"""

    out = list(convo)
    while out:
        last = out[-1]
        role = last.get("role")
        if role == "assistant" and last.get("tool_calls"):
            out.pop()
            continue
        if role == "tool":
            idx = len(out) - 1
            while idx >= 0 and out[idx].get("role") == "tool":
                idx -= 1
            if idx < 0 or out[idx].get("role") != "assistant" or not out[idx].get("tool_calls"):
                out.pop()  # 没有归属的 tool 结果
                continue
            want = {str(c.get("id")) for c in out[idx]["tool_calls"]}
            have = {str(m.get("tool_call_id")) for m in out[idx + 1:]}
            if want - have:
                out = out[:idx]  # 这一组没跑完：整组丢掉
                continue
        break
    return out


def bound(convo: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    """只留最近 limit 条，且永远从完整组开始。"""

    out = trim_incomplete(convo)
    limit = max(2, int(limit))
    while len(out) > limit:
        out.pop(0)
        while out and out[0].get("role") == "tool":
            out.pop(0)
        out = trim_incomplete(out)
    return out


# --------------------------------------------------------------------- 工具的文本
def state_note(state: dict[str, Any], *, now: int | None = None) -> str:
    """给模型/界面看的一句现状。"""

    now = now_ms() if now is None else int(now)
    deadline = state.get("deadline_ms")
    if state.get("ended_ms"):
        return "这次自由活动已经结束了" + (f"（{time_text(now)}）" if now else "")
    if type(deadline) is int and deadline > now:
        left = max(0, deadline - now) // 60_000
        return f"这次自由活动到 {time_text(deadline)} 结束，还剩约 {left} 分钟"
    return "现在没有在自由活动"
