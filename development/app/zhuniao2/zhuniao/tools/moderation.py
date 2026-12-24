"""本地收件屏蔽，不修改 QQ 群或好友关系。"""

from __future__ import annotations

import re
from typing import Any

from .. import mutes as _mutes
from . import Param, register


@register(
    "mute",
    "本地屏蔽明确指定的会话或其中某人，不修改 QQ 侧。只给 where 就是整段会话都不接。想恢复用 unmute。",
    [
        Param("where", "string", "目标会话：group:群号 或 private:QQ号", required=True),
        Param("qq", "string", "只屏蔽这个人的 QQ 号；不给=整段会话都不接"),
        Param("note", "string", "为什么屏蔽（备注给自己看）"),
    ],
    scope="管理",
)
def mute(where: str = "", qq: str = "", note: str = "", *, where_key: str = "", who: str = "") -> dict[str, Any]:
    target = str(where or "").strip()
    if not re.fullmatch(r"(?:group|private):[1-9][0-9]*", target):
        return {"ok": False, "text": "请明确指定 group:群号 或 private:QQ号，未屏蔽。"}
    if qq != "" and not re.fullmatch(r"[1-9][0-9]*", str(qq).strip()):
        return {"ok": False, "text": "成员 QQ 号无效，未屏蔽。"}
    got = _mutes.add(target, str(qq).strip(), note, by_who=str(who or ""))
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
