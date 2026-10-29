"""屏蔽名单工具：她自己的「不接谁的话」。

红线还在：QQ 侧的删好友 / 禁言 / 踢人一个都不开（见 `tools/qq.py`）。
这里只是**她自己这边不接**——消息照常进库，她不回、不主动搭话。
"""

from __future__ import annotations

from typing import Any

from .. import mutes as _mutes
from . import Param, register


@register(
    "mute",
    "屏蔽：在这个会话里不再接某个人的话。只给 where 就是整段会话都不接。"
    "只影响她自己回不回，不影响 QQ 侧（协议层没有拉黑接口）。想恢复用 unmute。",
    [
        Param("where", "string", "会话：group:群号 或 private:QQ号；不给就用当前会话"),
        Param("qq", "string", "只屏蔽这个人的 QQ 号；不给=整段会话都不接"),
        Param("note", "string", "为什么屏蔽（备注给自己看）"),
    ],
    scope="管理",
)
def mute(where: str = "", qq: str = "", note: str = "", *, where_key: str = "", who: str = "") -> dict[str, Any]:
    target = str(where or "").strip() or where_key
    got = _mutes.add(target, str(qq or "").strip(), note, by_who=str(who or ""))
    return {"ok": bool(got.get("ok")), "text": str(got.get("说明") or ""), "payload": got}


@register(
    "unmute",
    "解除屏蔽：把名单里的某一条撤掉，编号用 list_mutes 看。",
    [Param("id", "int", "要撤掉的那条编号", required=True)],
    scope="管理",
)
def unmute(id: int = 0, *, where_key: str = "") -> dict[str, Any]:  # noqa: A002 - 参数名照模型习惯
    got = _mutes.remove(id)
    return {"ok": bool(got.get("ok")), "text": str(got.get("说明") or ""), "payload": got}


@register(
    "list_mutes",
    "看现在的屏蔽名单（编号、会话、谁、备注、什么时候加的）。",
    [],
    scope="管理",
)
def list_mutes(*, where_key: str = "") -> dict[str, Any]:
    items = _mutes.list_all()
    if not items:
        return {"ok": True, "text": "屏蔽名单是空的。", "payload": {"列表": [], "统计": _mutes.report()}}
    lines = [f"#{r['id']} {r['会话']} / {r['谁']} {'（' + r['备注'] + '）' if r['备注'] else ''}" for r in items]
    return {"ok": True, "text": "屏蔽名单：\n" + "\n".join(lines), "payload": {"列表": items, "统计": _mutes.report()}}
