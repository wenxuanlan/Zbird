"""屏蔽名单：她自己这一侧「不接谁的话」。

**先划清边界**：QQ 协议层没有「拉黑」这个接口——LLBot 只给了
`delete_friend` / `set_group_ban` / `set_group_kick`，而且按 `tools/qq.py`
的红线，删好友/禁言/踢人一个都不在她手里。所以「拉黑」这件事落在她自己
这一侧：消息照常进库（她记得发生过什么），只是**不回、不主动搭话**。

两种粒度：
- 会话级（`who_id` 为空）：这个群 / 这个私聊，她整个都不接
- 人级（`who_id` 非空）：只在这个会话里不接这个人

会话写法：`group:群号` / `private:QQ号`；只给一串数字按私聊算。
"""

from __future__ import annotations

from typing import Any

from . import db as _db
from .db import one, rows, run_affected, upsert_dedup
from .textutil import dedup_key, now_ms, truncate, ts_text


def _norm_where(where_key: str) -> str:
    """把 `group:123` / `12345` 统一成库里认的写法。"""

    wk = (where_key or "").strip()
    if not wk:
        return ""
    if wk.startswith("group:") or wk.startswith("private:"):
        return wk
    if wk.isdigit():
        return f"private:{wk}"
    return ""  # 认不出来就不收，免得多一条永远匹配不上的名单


def add(where_key: str, who_id: str = "", note: str = "", *, by_who: str = "") -> dict[str, Any]:
    """加一条屏蔽。返回 {ok, id, 说明}。"""

    wk = _norm_where(where_key)
    if not wk:
        return {"ok": False, "说明": "会话写法不对：要 `group:群号` 或 `private:QQ号`"}
    who = (str(who_id or "")).strip()
    dedup = dedup_key("mute", wk, who)
    ts = now_ms()
    rid = upsert_dedup(
        "mutes",
        {
            "ts_ms": ts,
            "where_key": wk,
            "who_id": who,
            "note": truncate(note, 200, ""),
            "by_who": truncate(by_who, 60, ""),
        },
        dedup=dedup,
    )
    if rid:
        scope = f"{wk} 里的 {who}" if who else f"{wk} 整段"
        return {"ok": True, "id": rid, "说明": f"记下了：{scope} 她不再接话"}
    old = one("SELECT id FROM mutes WHERE dedup=?", (dedup,))
    return {"ok": True, "id": int((old or {}).get("id") or 0), "说明": "名单里本来就有这条"}


def remove(mid: int) -> dict[str, Any]:
    """撤一条。返回 {ok, 说明}。"""

    try:
        mid = int(mid)
    except (TypeError, ValueError):
        return {"ok": False, "说明": "编号不对"}
    n = run_affected("DELETE FROM mutes WHERE id=?", (mid,))
    return {"ok": bool(n), "说明": "撤掉了" if n else f"没有编号 {mid} 这条"}


def list_all(limit: int = 200) -> list[dict[str, Any]]:
    """名单（界面直接显示，字段用中文）。"""

    out: list[dict[str, Any]] = []
    for r in rows(
        "SELECT id, ts_ms, where_key, who_id, note, by_who FROM mutes ORDER BY id DESC LIMIT ?",
        (max(1, int(limit)),),
    ):
        out.append(
            {
                "id": int(r["id"]),
                "会话": str(r["where_key"]),
                "谁": str(r["who_id"]) or "（整段会话）",
                "备注": str(r["note"]),
                "加的人": str(r["by_who"]),
                "时间": ts_text(int(r["ts_ms"])),
            }
        )
    return out


def is_muted(where_key: str, who_id: str = "") -> str:
    """这条消息该不该不接？该 → 返回一句为什么；不该 → 空串。"""

    wk = _norm_where(where_key) or (where_key or "").strip()
    if not wk:
        return ""
    who = (str(who_id or "")).strip()
    r = one(
        "SELECT note, who_id FROM mutes WHERE where_key=? AND (who_id='' OR who_id=?) LIMIT 1",
        (wk, who),
    )
    if not r:
        return ""
    note = str(r.get("note") or "").strip()
    return f"屏蔽名单：{wk} {'整段' if not r.get('who_id') else r.get('who_id')}{('（' + note + '）') if note else ''}"


def muted_sessions() -> set[str]:
    """整段被屏蔽的会话（主动说话要跳过）。"""

    return {str(r["where_key"]) for r in rows("SELECT DISTINCT where_key FROM mutes")}


def report() -> dict[str, Any]:
    total = int(_db.scalar("SELECT COUNT(*) FROM mutes", default=0) or 0)
    whole = int(_db.scalar("SELECT COUNT(*) FROM mutes WHERE who_id=''", default=0) or 0)
    return {"总数": total, "整段会话": whole, "只挡某个人": total - whole}


__all__ = ["add", "remove", "list_all", "is_muted", "muted_sessions", "report"]
