"""撤销指定人物的旧待办，或按字面关键词清理记忆。"""

from __future__ import annotations

from typing import Any

from .. import memory, people
from ..db import rows
from ..textutil import truncate
from . import Param, register


def _find_people(who: str) -> list[dict[str, Any]]:
    q = str(who or "").strip()
    if not q:
        return []
    if q.isascii() and q.isdecimal():
        return rows("SELECT uid, name FROM people WHERE uid=?", (q,))
    return rows("SELECT uid, name FROM people WHERE uid=? OR name=? OR nickname=? OR call_name=? LIMIT 2",
                (q, q, q, q))


@register(
    "forget_promise",
    "撤掉一件答应别人、但已经不用办的事。主人说「不用管了/别问了/这事不用管了」时用它，"
    "把那条待办从账本上删掉，以后别再翻出来。",
    [
        Param("person", "string", "人物 UID 或完整且唯一的名字", required=True),
        Param("keyword", "string", "待办里的关键词；明确传空串=把这个人的待办全撤", required=True, allow_empty=True),
    ],
    scope="记忆",
)
def forget_promise(person: str, keyword: str) -> dict[str, Any]:
    if not isinstance(person, str):
        return {"ok": False, "text": "请指定人物 UID 或完整名字。"}
    hits = _find_people(person)
    if not hits:
        return {"ok": False, "说明": f"账本里没有「{person}」这个人，撤不了"}
    if len(hits) != 1:
        return {"ok": False, "text": "有同名人物，请指定 UID；未撤销任何待办。"}
    if not isinstance(keyword, str) or (keyword and not keyword.strip()):
        return {"ok": False, "text": "关键词无效，未撤销任何待办。"}
    p = hits[0]
    total = people.drop_pending(str(p["uid"]), keyword)
    if not total:
        return {"ok": True, "text": f"{person} 没有匹配的待办。"}
    return {"ok": True, "text": f"撤掉了 {total} 条待办（{person}）", "撤掉": total}


@register(
    "forget_memory",
    "按关键词删掉自己的记忆。只用于主人明确说这件事不用管、别再提了；拿不准就别删。",
    [
        Param("keyword", "string", "按字面匹配，区分大小写；最多清理最新 20 条", required=True),
        Param("where", "string", "精确会话地址；明确传 * 才匹配所有会话和全局记录", required=True),
    ],
    scope="记忆",
)
def forget_memory(keyword: str, where: str) -> dict[str, Any]:
    kw = str(keyword or "").strip()
    if len(kw) < 2:
        return {"ok": False, "说明": "关键词至少两个字，太短会误删"}
    if not isinstance(keyword, str) or not isinstance(where, str) or not where.strip():
        return {"ok": False, "text": "关键词或会话无效，未删除记忆。"}
    n = memory.forget(kw, where_key="" if where.strip() == "*" else where.strip())
    if not n:
        return {"ok": True, "说明": f"记忆里没有跟「{truncate(kw, 20)}」对得上的条目"}
    return {"ok": True, "说明": f"清掉了 {n} 条跟「{truncate(kw, 20)}」有关的记忆", "删掉": n}
