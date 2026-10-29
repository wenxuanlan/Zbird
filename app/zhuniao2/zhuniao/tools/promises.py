"""撤销已取消的待办及关联记忆，避免后续重复提醒。"""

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
    got = rows(
        "SELECT * FROM people WHERE name LIKE ? OR nickname LIKE ? OR call_name LIKE ? OR uid = ? LIMIT 10",
        (f"%{q}%", f"%{q}%", f"%{q}%", q),
    )
    return [dict(r) for r in got]


@register(
    "forget_promise",
    "撤掉一件答应别人、但已经不用办的事。主人说「不用管了/别问了/这事不用管了」时用它，"
    "把那条待办从账本上删掉，以后别再翻出来。",
    [
        Param("person", "string", "待办关联的人员名称", required=True),
        Param("keyword", "string", "待办关键词；留空=把这个人的待办全撤"),
    ],
    scope="记忆",
)
def forget_promise(person: str = "", keyword: str = "") -> dict[str, Any]:
    hits = _find_people(person)
    if not hits:
        return {"ok": False, "说明": f"账本里没有「{person}」这个人，撤不了"}
    total = 0
    names: list[str] = []
    for p in hits:
        n = people.drop_pending(str(p["uid"]), keyword)
        if n:
            total += n
            names.append(str(p.get("name") or p.get("uid")))
    if not total:
        return {"ok": True, "说明": f"{'、'.join(names) or person} 那里没有对得上的待办，本来就干净"}
    return {"ok": True, "说明": f"撤掉了 {total} 条待办（{'、'.join(names)}）", "撤掉": total}


@register(
    "forget_memory",
    "按关键词删掉自己的记忆。只用于主人明确说这件事不用管、别再提了；拿不准就别删。",
    [
        Param("keyword", "string", "要清掉的那件事的关键词", required=True),
        Param("where", "string", "限定在哪个会话；留空=所有会话"),
    ],
    scope="记忆",
)
def forget_memory(keyword: str = "", where: str = "") -> dict[str, Any]:
    kw = str(keyword or "").strip()
    if len(kw) < 2:
        return {"ok": False, "说明": "关键词至少两个字，太短会误删"}
    n = memory.forget(kw, where_key=str(where or "").strip())
    if not n:
        return {"ok": True, "说明": f"记忆里没有跟「{truncate(kw, 20)}」对得上的条目"}
    return {"ok": True, "说明": f"清掉了 {n} 条跟「{truncate(kw, 20)}」有关的记忆", "删掉": n}
