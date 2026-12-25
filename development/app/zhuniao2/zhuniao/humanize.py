"""竹鸟2.0 拟人化层。

发送节奏：打字延迟、断句分段和传输节奏。
是否参与回复由主模型自主决定。

所有阈值都来自 config（[humanize] / [face] 段），
随机性集中在 `_rand` 一处，便于测试时替换成确定性函数。
"""

from __future__ import annotations

import random
import re
import time
import math
import threading
from typing import Any, Callable

from .config import get_config
from .textutil import now_ms, truncate

# 段落切分点：句末标点 + 换行；逗号只在过长时才切
_SPLIT_HARD = re.compile(r"(?<=[。！？!?…~～\n])")
_SPLIT_SOFT = re.compile(r"(?<=[，,、;；])")
_QUOTES = {"“": "”", "‘": "’", "「": "」", "『": "』", '"': '"', "'": "'",
           "（": "）", "(": ")", "【": "】", "[": "]", "《": "》"}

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


def _message_parts(text: str) -> list[str]:
    """显式拆分优先尊重行；单行只在引号外的句末切，不补切、拼短句或改字。"""
    if "\n" in text or "\r" in text:
        return [line for line in text.splitlines() if line.strip()]

    parts, closing = [], []
    start = 0
    ended = False
    for i, char in enumerate(text):
        if closing and char == closing[-1]:
            closing.pop()
            continue
        # 连续标点和右引号随上句。英文句点不切开小数或域名。
        if char in "。！？!?…~～" or (char == "." and (
                ended or text.startswith("..", i) or text[i+1:i+2].isspace())):
            ended = True
            continue
        if ended and char.isspace():
            continue
        if ended and not closing:
            parts.append(text[start:i])
            start = i
        ended = False
        if char in _QUOTES and not (char == "'" and i and text[i-1].isalnum()):
            closing.append(_QUOTES[char])
    if text[start:].strip():
        parts.append(text[start:])
    return parts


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


def mark_bot_spoke(where_key: str, text: str = "") -> int:
    """记一笔「我说话了」。

    消息一出闸就记账，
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


def humanize_report(text: str, *, is_group: bool = False, mentioned: bool = False,
                    explicit_split: bool = False) -> dict[str, Any]:
    """给定一段回复，算出「怎么发」（延迟、分段），供发送端执行。"""

    if explicit_split:
        parts = _message_parts(text)
    else:
        parts = split_reply(text, max_parts=int(get_config().get("split_max_parts"))) if should_split(text) else [text]
    plan: list[dict[str, Any]] = []
    for i, part in enumerate(parts):
        clean = part if explicit_split else messy_punctuation(part)
        if not explicit_split and "\n" in clean:  # 旧自动模式才收拢空行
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
