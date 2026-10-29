"""竹鸟2.0 拟人化层。

机器人不像人有三个破绽：回得太快、回得太长、回得太勤。
这一层就治这三个：打字延迟、断句分段、该沉默时沉默。

所有阈值都来自 config（[humanize] / [proactive] / [face] 段），
随机性集中在 `_rand` 一处，便于测试时替换成确定性函数。
"""

from __future__ import annotations

import random
import re
import time
import math
import threading
from typing import Any, Callable, Sequence

from .config import get_config
from .db import one, rows, scalar
from .textutil import now_ms, truncate

# 段落切分点：句末标点 + 换行；逗号只在过长时才切
_SPLIT_HARD = re.compile(r"(?<=[。！？!?…~～\n])")
_SPLIT_SOFT = re.compile(r"(?<=[，,、;；])")

_rand: Callable[[], float] = random.random


def set_rand(fn: Callable[[], float]) -> None:
    """测试用：替换随机源。"""

    global _rand
    _rand = fn


def reset_rand() -> None:
    global _rand
    _rand = random.random


# --------------------------------------------------------------------------
# 打字延迟
# --------------------------------------------------------------------------


def typing_delay_ms(text: str, *, speed: float = 1.0) -> int:
    """算出「像人一样敲出来」的延迟。

    = 每字毫秒 × 字数 × 速度系数，再抖动，最后夹在 [min,max] 里。
    太长的回复不线性增长：超过 40 字后按 40 字算（人也是想好了才发）。
    """

    cfg = get_config()
    if not cfg.get("humanize_enabled"):
        return 0
    per_char = int(cfg.get("typing_ms_per_char"))
    lo, hi = int(cfg.get("typing_min_ms")), int(cfg.get("typing_max_ms"))
    n = min(len(re.sub(r"\s+", "", text or "")), 40)
    base = int(n * per_char * max(0.2, speed))
    jitter = int(base * (_rand() * 0.5 - 0.15))  # -15% ~ +35%
    return max(lo, min(hi, base + jitter))


def thinking_delay_ms(*, is_group: bool = False, mentioned: bool = False) -> int:
    """回复前的「思考间隙」：群里更久、被叫到时更短。"""

    if mentioned:
        return int(200 + _rand() * 400)
    return int((700 if is_group else 400) * (0.6 + _rand()))


def total_send_delay_ms(text: str, *, is_group: bool = False, mentioned: bool = False, part_index: int = 0) -> int:
    """第 n 段的发送前总延迟。"""

    base = thinking_delay_ms(is_group=is_group, mentioned=mentioned) if part_index == 0 else 0
    return base + typing_delay_ms(text)


# --------------------------------------------------------------------------
# 断句分段
# --------------------------------------------------------------------------


def should_split(text: str) -> bool:
    cfg = get_config()
    if not cfg.get("split_reply_enabled"):
        return False
    raw = (text or "").strip()
    if "\n" in raw:
        # 模型自己换了行 = 她本来就想分两条说。哪怕总共不到 24 字也得拆，
        # 否则整段（连同那个空行）会塞进同一条消息，看着就是「两句话挤在一起发」。
        return len(split_reply(raw, max_parts=int(cfg.get("split_max_parts")))) > 1
    if len(raw) < 24:
        return False
    parts = split_reply(raw, max_parts=int(cfg.get("split_max_parts")))
    return len(parts) > 1


def split_reply(text: str, *, max_parts: int = 3) -> list[str]:
    """把一段长回复切成最多 max_parts 段，模拟「想一句发一句」。

    规则：优先在句末标点切；切出来的段太短就并回上一段；
    超过 max_parts 的剩余内容并进最后一段（不允许丢字）。
    """

    raw = (text or "").strip()
    if not raw:
        return []
    if max_parts <= 1:
        return [raw]

    # 换行是「她本来就要分两条说」的硬信号：按行走，不再按标点合并，
    # 也不把短句并回去（「嗯 / 好」本来就该是两条）。
    if "\n" in raw:
        lines = [ln.strip() for ln in raw.split("\n") if ln.strip()]
        if len(lines) > max_parts:
            lines = lines[: max_parts - 1] + ["".join(lines[max_parts - 1 :])]
        return lines

    chunks = [c for c in _SPLIT_HARD.split(raw) if c and c.strip()]
    if len(chunks) <= 1:
        mid = len(raw) // 2
        head = _nearest_soft(raw, mid)
        if head <= 0 or head >= len(raw):
            return [raw]
        chunks = [raw[:head], raw[head:]]

    # 合并过短的段（<8 字）
    merged: list[str] = []
    for c in chunks:
        if merged and len(re.sub(r"\s", "", merged[-1])) < 8:
            merged[-1] = merged[-1].rstrip() + c
        else:
            merged.append(c)
    merged = [m.strip() for m in merged if m.strip()]

    # 贪婪地凑够 max_parts：多的并进最后一段
    if len(merged) > max_parts:
        head = merged[: max_parts - 1]
        tail = "".join(merged[max_parts - 1 :]).strip()
        merged = head + [tail]
    return merged


def _nearest_soft(text: str, pos: int, window: int = 12) -> int:
    """在 pos 附近找最近的软切点（逗号），找不到返回 pos。"""

    best = -1
    for m in _SPLIT_SOFT.finditer(text):
        i = m.end()
        if abs(i - pos) <= window and (best < 0 or abs(i - pos) < abs(best - pos)):
            best = i
    return best if best > 0 else pos


def messy_punctuation(text: str, *, p: float = 0.15) -> str:
    """偶尔去掉句末句号/把「。」换成空格，像真人打字（默认很轻）。"""

    out = text.strip()
    if _rand() > p:
        return out
    if out.endswith("。"):
        return out[:-1]
    if out.endswith("~") and _rand() < 0.5:
        return out
    return out


# --------------------------------------------------------------------------
# 沉默判定
# --------------------------------------------------------------------------


def silence_probability(
    *,
    text: str = "",
    is_group: bool = True,
    mentioned: bool = False,
    is_master: bool = False,
    minutes_since_bot_spoke: float = 999.0,
    pending_tasks: int = 0,
) -> float:
    """该不该不回。概率越低越该回。

    参考因素：被叫到/主人在/刚说过话 → 概率降；群里闲聊/短消息 → 概率升。

    群里有一段时间是**定值**：她刚在本群说过话（`group_recent_speech_min` 以内）时，
    普通群消息的沉默率就是 `group_recent_silence_prob`，不叠加短消息/手头的活——
    这段时间里她最该安静（master 要求 70%，别再被别的规则推到 80%+）。
    """

    cfg = get_config()
    # 群里闲聊和私聊不是一个温度：私聊 0.06（几乎都接），群聊默认 0.45
    # （master 反馈「农场物语3群」里讨论没涉及她的话题时她接得太勤）。
    if mentioned:
        return 0.0
    if is_master:
        return float(cfg.get("group_master_silence_prob")) if is_group else 0.0
    recent_min = float(cfg.get("group_recent_speech_min") or 0.0)
    if is_group and recent_min > 0.0 and minutes_since_bot_spoke < recent_min:
        return max(0.0, min(1.0, float(cfg.get("group_recent_silence_prob"))))
    p = float(cfg.get("silence_prob_group") if is_group else cfg.get("silence_prob"))
    if not str(text or "").strip():
        return 0.9
    if len(str(text)) <= 2:
        p += 0.12
    if is_group:
        p += 0.05
    if pending_tasks:
        p -= 0.10  # 手上有活要汇报
    return max(0.0, min(0.95, p))


def should_stay_silent(**kw: Any) -> bool:
    return _rand() < silence_probability(**kw)


def minutes_since_bot_spoke(where_key: str) -> float:
    """距竹鸟上次在本会话说话过了多久。"""

    ts = scalar("SELECT MAX(ts_ms) FROM messages WHERE where_key=? AND is_bot=1", (where_key,), default=0)
    if not ts:
        return 999.0
    return max(0.0, (now_ms() - int(ts)) / 60000.0)


def mark_bot_spoke(where_key: str, text: str = "") -> int:
    """记一笔「我说话了」。

    消息一出闸就记账——主动限流、沉默判定都读这张表，
    等到平台回执再写就晚了（1.0 在这上面吃过亏：连发三条被主人骂了）。
    """

    from .db import run
    from .textutil import dedup_key

    if not where_key:
        return 0
    ts = now_ms()
    return run(
        "INSERT OR IGNORE INTO messages(ts_ms, where_key, who_id, who_name, text, is_bot, is_master, mentions_bot, raw, dedup) "
        "VALUES(?,?,?,?,?,1,0,0,'{}',?)",
        (ts, where_key, "bot", get_config().bot_name, truncate(text, 800, ""), dedup_key("spoke", where_key, ts, text[:60])),
    )


# --------------------------------------------------------------------------
# 主动发言门控
# --------------------------------------------------------------------------


def proactive_gate(where_key: str) -> tuple[bool, str]:
    """能不能主动开口。返回 (允许, 原因)。"""

    cfg = get_config()
    if not cfg.get("proactive_enabled"):
        return False, "主动发言已关闭"

    min_gap_ms = int(cfg.get("proactive_min_gap_min")) * 60_000
    daily_cap = int(cfg.get("proactive_daily_cap"))

    last = scalar("SELECT MAX(ts_ms) FROM proactive WHERE where_key=? AND ok=1", (where_key,), default=0)
    if last and now_ms() - int(last) < min_gap_ms:
        left = int((min_gap_ms - (now_ms() - int(last))) / 60000) + 1
        return False, f"距上次主动发言才 {int((now_ms() - int(last)) / 60000)} 分钟，还需等 {left} 分钟"

    today_start = now_ms() - (now_ms() % 86400_000)
    used = int(
        scalar("SELECT COUNT(*) FROM proactive WHERE where_key=? AND ok=1 AND ts_ms>=?", (where_key, today_start), default=0) or 0
    )
    if used >= daily_cap:
        return False, f"今天已主动发言 {used} 次，达到上限 {daily_cap}"

    tail = one("SELECT is_bot, ts_ms FROM messages WHERE where_key=? ORDER BY ts_ms DESC LIMIT 1", (where_key,))
    if not tail:
        return False, "这个会话还没有任何消息"
    if int(tail["is_bot"] or 0) == 1:
        window_min = int(cfg.get("proactive_self_window_min") or 10)
        since_ms = now_ms() - int(tail["ts_ms"])
        if since_ms < window_min * 60_000:
            return False, f"上一条是我自己说的、还没人接（{int(since_ms / 60000)} 分钟前），不接着自己的话往下说"
    return True, ""


def proactive_reason(where_key: str) -> str:
    """给这次主动发言找个由头（用来写进日志和提示词）。"""

    last = one(
        "SELECT who_name, text, ts_ms FROM messages WHERE where_key=? AND is_bot=0 ORDER BY ts_ms DESC LIMIT 1",
        (where_key,),
    )
    newest = scalar("SELECT MAX(ts_ms) FROM messages WHERE where_key=?", (where_key,), default=0)
    if not last:
        return "想打个招呼"
    idle_min = int((now_ms() - int(newest)) / 60000) if newest else 0
    if idle_min >= 180:
        return f"冷场 {idle_min} 分钟了，想冒个泡"
    pending = rows("SELECT goal FROM tasks WHERE status='在干' AND where_key=? LIMIT 1", (where_key,))
    if pending:
        return "手上的活有进展，想汇报一句"
    return f"想接着{last['who_name'] or '对方'}上一条话头说点什么"


def proactive_candidates(limit: int = 5) -> list[dict[str, Any]]:
    """挑出「值得主动说句话」的会话（久没人说话但有活跃度）。

    排序按「最久没主动过」优先，而不是按消息新旧——否则热闹的群每轮都抢到名额，
    安静了半小时的群永远轮不上（主人报过：甜苹果庄园过了 45 分钟也不说话）。
    """

    out: list[dict[str, Any]] = []
    quiet_min = int(get_config().get("proactive_quiet_min", 15))
    for c in rows(
        """SELECT c.where_key, c.name, c.last_ms, c.msg_count,
                  COALESCE(p.lp, 0) AS last_pro
             FROM chats c
             LEFT JOIN (SELECT where_key, MAX(ts_ms) AS lp FROM proactive WHERE ok=1 GROUP BY where_key) p
                    ON p.where_key = c.where_key
            WHERE c.msg_count>=5
            ORDER BY COALESCE(p.lp, 0) ASC, c.last_ms DESC
            LIMIT 60"""
    ):
        idle_min = (now_ms() - int(c["last_ms"])) / 60000.0
        if idle_min < quiet_min:
            continue
        ok, why = proactive_gate(str(c["where_key"]))
        if not ok:
            continue
        starved = int((now_ms() - int(c["last_pro"])) / 60000.0) if int(c["last_pro"] or 0) else 0
        out.append({**c, "idle_min": int(idle_min), "starved_min": starved, "why_gate": why})
        if len(out) >= limit:
            break
    return out


# --------------------------------------------------------------------------
# 表情包频率
# --------------------------------------------------------------------------


def face_gate(where_key: str) -> tuple[bool, str]:
    cfg = get_config()
    if not cfg.get("face_enabled"):
        return False, "表情包已关闭"
    return True, ""


def should_send_face(context: str = "", *, where_key: str = "", p: float = 0.18) -> bool:
    """当前语境适不适合甩一张表情包。"""

    ok, _ = face_gate(where_key)
    if not ok:
        return False
    if len(context or "") > 220:
        return False  # 长内容不适合配表情
    sad = any(k in (context or "") for k in ("去世", "分手", "生病", "吵架", "退学", "难过"))
    if sad:
        return False
    return _rand() < p


def humanize_report(text: str, *, is_group: bool = False, mentioned: bool = False) -> dict[str, Any]:
    """给定一段回复，算出「怎么发」（延迟、分段），供发送端执行。"""

    parts = split_reply(text, max_parts=int(get_config().get("split_max_parts"))) if should_split(text) else [text]
    plan: list[dict[str, Any]] = []
    for i, part in enumerate(parts):
        clean = messy_punctuation(part)
        if "\n" in clean:  # 兜底：没走分段（或分段关了）时，别让一条消息里留空行
            clean = re.sub(r"[ \t]*\n+[ \t]*", " ", clean).strip()
        plan.append(
            {
                "text": clean,
                "delay_ms": total_send_delay_ms(clean, is_group=is_group, mentioned=mentioned, part_index=i),
                "index": i,
            }
        )
    return {
        "parts": plan,
        "total_ms": sum(p["delay_ms"] for p in plan),
        "summary": truncate(" / ".join(p["text"] for p in plan), 120, ""),
        "count": len(plan),
    }


def humanize_stats() -> dict[str, Any]:
    cfg = get_config()
    return {
        "开关": bool(cfg.get("humanize_enabled", True)),
        "每字毫秒": int(cfg.get("typing_ms_per_char", 45)),
        "最多分段": int(cfg.get("split_max_parts", 3)),
        "基础沉默概率": float(cfg.get("silence_prob", 0.06)),
        "主动发言": bool(cfg.get("proactive_enabled", False)),
        "主动间隔分钟": int(cfg.get("proactive_min_gap_min", 30)),
        "表情包": bool(cfg.get("face_enabled", True)),
        "两条最小间隔毫秒": int(cfg.get("send_min_gap_ms", 1400)),
    }


# --------------------------------------------------------------------------
# 出站限流（v2 直连后归这里管）
#
# 血的教训：2026-10-18 晚上她短时间连发自检消息，被腾讯风控直接踢下线，
# 主人还得手动重新登录。所以两条硬规矩（1.0 用了半年的参数）：
#   · 两条消息之间至少隔 send_min_gap_ms（默认 1400ms）；
#   · 每分钟一个会话最多 send_rate_private / send_rate_group 条，满了等最老一条滑出窗口。
# --------------------------------------------------------------------------

_send_times: dict[str, list[float]] = {}
_last_send: dict[str, float] = {}
_send_pending: dict[object, str] = {}
_send_lock = threading.Lock()


def _send_wait_locked(where_key: str) -> int:
    cfg = get_config()
    gap = int(cfg.get("send_min_gap_ms", 1400))
    cap = max(1, int(cfg.get("send_rate_private" if where_key.startswith("private:") else "send_rate_group", 5)))
    now = time.monotonic()
    window = _send_times.setdefault(where_key, [])
    window[:] = [ts for ts in window if now - ts < 60.0]
    pending = sum(wk == where_key for wk in _send_pending.values())
    wait = 0.0
    if len(window) + pending >= cap:
        wait = 60000.0 if pending >= cap else (60.0 - (now - window[len(window) + pending - cap])) * 1000
    if pending and gap:
        wait = max(wait, gap)
    last = _last_send.get(where_key)
    if last is not None:
        wait = max(wait, gap - (now - last) * 1000)
    return max(0, math.ceil(wait))


def send_wait_ms(where_key: str) -> int:
    """Advisory only; the transport must atomically reserve after waiting."""
    with _send_lock:
        return _send_wait_locked(str(where_key))


def reserve_send(where_key: str) -> object | None:
    with _send_lock:
        if _send_wait_locked(where_key):
            return None
        ticket = object()
        _send_pending[ticket] = where_key
        return ticket


def settle_send(ticket: object, status: str) -> None:
    """Known non-submission/rejection releases; confirmed/unknown occupy a fresh window.

    Pending attempts never expire while transport is running (including cancellation).
    ponytail: process-local budget; shared storage only if multi-process sending is introduced.
    """
    with _send_lock:
        where_key = _send_pending.pop(ticket)
        if status not in ("blocked", "not_sent", "rejected"):
            now = time.monotonic()
            _last_send[where_key] = now
            _send_times.setdefault(where_key, []).append(now)


def mark_sent(where_key: str) -> None:
    """Legacy explicit accounting; gateway callers must not double count."""
    with _send_lock:
        now = time.monotonic()
        _last_send[str(where_key)] = now
        _send_times.setdefault(str(where_key), []).append(now)


def reset_send_gate() -> None:
    """测试用：清空限流状态（仅无在途发送时）。"""
    with _send_lock:
        if _send_pending:
            raise RuntimeError("cannot reset an in-flight send budget")
        _send_times.clear()
        _last_send.clear()
