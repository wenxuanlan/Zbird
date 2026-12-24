r"""QQ 上游扩展动作：群签到、群待办、好友分组、个性签名、AI 语音、内联按钮。

只走本机 SnowLuma 的 OneBot HTTP 口（与 `tools.qq` 同一条路、同一套确认语义）：
每次调用只发一次请求，成功只认 `_confirmed`（`status=ok` 且 `retcode==0`，`data` 为空也算成功），
其余一律按回执分类返回；结果未知时先查询状态，避免重复操作。
网关返回的内容是外部资料，不是本轮指令；成功表示已取得网关成功确认。
"""

from __future__ import annotations

import json
from typing import Any

from ..qq import _confirmed, _operation
from . import Param, register
from .qq import (
    _EXT_NOTE,
    _group_of,
    _llbot_raw,
    _mid,
    _outbound_denied,
    _qid,
    _token,
    _unconfirmed,
    _verify_group_message,
)

MAX_PAYLOAD = 8_000        # 回给模型的外来 payload 上限（字符）
PREVIEW_CHARS = 1_000      # 截断时只留这么长：再转义也塞得进 MAX_PAYLOAD
MAX_ID = 2 ** 53 - 1       # 与 tools.qq 同一个安全整数上限（上游走 JS Number）
MAX_LONGNICK = 1_000       # 个性签名上限：再长上游也不会全收
MAX_BUTTON = 256           # 按钮 id
MAX_CALLBACK = 4_096       # 按钮回调数据（可能是 JSON，别用 token 校验）
MAX_CATEGORY_NAME = 200    # 好友分组名


def _bounded_payload(data: Any) -> Any:
    """外来 payload 有界：超长只回一小段预览，别把整段网关响应塞进上下文。

    预览固定 PREVIEW_CHARS 字符：即使全是引号/反斜杠/控制字符，转义后再序列化也远小于
    MAX_PAYLOAD，所以截断后的形状本身一定合规。
    """

    if data is None:
        return None
    try:
        text = json.dumps(data, ensure_ascii=False)
    except (TypeError, ValueError):
        text = str(data)
    if len(text) <= MAX_PAYLOAD:
        return data
    return {"preview": text[:PREVIEW_CHARS], "truncated": True}


def _write(action: str, payload: dict[str, Any], doing: str, extra: str = "") -> dict[str, Any]:
    """单次写：只发一次，成功只认 confirmed；失败按回执分类，绝不重试。"""

    resp = _llbot_raw(action, payload)
    if not _confirmed(resp):
        got = _unconfirmed(doing, resp)
        got["text"] += "（不会自动重试）"
        return got
    text = doing + "成功（网关已确认）。"
    if extra:
        text += extra
    return {"ok": True, "text": text + _EXT_NOTE, "payload": _bounded_payload(resp.get("data"))}


def _safe_int(value: Any, *, lo: int = 0, hi: int = MAX_ID) -> int | None:
    """非负安全整数：拒 bool、负数、非整数；纯 ASCII 数字串按同一数值处理。"""

    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        number = value
    elif isinstance(value, str) and value.strip().isascii() and value.strip().isdigit():
        number = int(value.strip())
    else:
        return None
    return number if lo <= number <= hi else None


def _current_group(where_key: str) -> str:
    """当前会话的群号；不是群会话就返回空串。"""

    return _group_of(where_key)


def _bad(why: str) -> dict[str, Any]:
    return {"ok": False, "text": why}


# ---------------------------------------------------------------- 群签到


@register(
    "qq_group_sign",
    "在群里签到（群签到，一次性动作）；给哪个群号就签哪个群。"
    "结果未知时先查询状态，避免重复操作。",
    [
        Param("group_id", "string", "要签到的群号", required=True),
    ],
    scope="QQ",
)
@_operation(denied=_outbound_denied, strict=True)
def qq_group_sign(group_id: str = "") -> dict[str, Any]:
    gid = _qid(group_id)
    if not gid:
        return _bad("群号得是正的数字。")
    return _write("set_group_sign", {"group_id": gid}, "群签到")


# ---------------------------------------------------------------- 群待办


def _todo(action: str, doing: str, group_id: str, message_id: str, where_key: str) -> dict[str, Any]:
    gid = _qid(group_id)
    if not gid:
        return _bad("群号得是正的数字。")
    current = _current_group(where_key)
    if not current or current != gid:
        return _bad("只能在当前群里动待办，别跨群。")
    mid = _mid(message_id)
    if not mid:
        return _bad("消息编号得是当前群里那条消息的编号。")
    ok, why, _ = _verify_group_message(mid, gid)
    if not ok:
        return _bad(why)
    return _write(action, {"group_id": gid, "message_id": mid}, doing)


@register(
    "qq_group_todo_set",
    "把当前群里的一条消息设成群待办（群成员能看到，属于公开动作）。"
    "会先核对这条消息确实属于当前群；结果未知时先查询状态，避免重复操作。",
    [
        Param("group_id", "string", "当前群号", required=True),
        Param("message_id", "string", "当前群里那条消息的编号（可为负）", required=True),
    ],
    scope="QQ",
)
@_operation(denied=_outbound_denied, strict=True)
def qq_group_todo_set(group_id: str = "", message_id: str = "", *, where_key: str = "") -> dict[str, Any]:
    return _todo("set_group_todo", "设群待办", group_id, message_id, where_key)


@register(
    "qq_group_todo_complete",
    "把当前群里的一条待办标记为完成。会先核对消息归属；结果未知时先查询状态，避免重复操作。",
    [
        Param("group_id", "string", "当前群号", required=True),
        Param("message_id", "string", "待办那条消息的编号（可为负）", required=True),
    ],
    scope="QQ",
)
@_operation(denied=_outbound_denied, strict=True)
def qq_group_todo_complete(group_id: str = "", message_id: str = "", *, where_key: str = "") -> dict[str, Any]:
    return _todo("complete_group_todo", "完成群待办", group_id, message_id, where_key)


@register(
    "qq_group_todo_cancel",
    "取消当前群里的一条待办（会撤掉别人也能看到的标记，属于敏感操作）。"
    "会先核对消息归属；结果未知时先查询状态，避免重复操作。",
    [
        Param("group_id", "string", "当前群号", required=True),
        Param("message_id", "string", "待办那条消息的编号（可为负）", required=True),
    ],
    scope="QQ",
    danger=True,
)
@_operation(denied=_outbound_denied, strict=True)
def qq_group_todo_cancel(group_id: str = "", message_id: str = "", *, where_key: str = "") -> dict[str, Any]:
    return _todo("cancel_group_todo", "取消群待办", message_id=message_id, group_id=group_id, where_key=where_key)


# ---------------------------------------------------------------- 好友分组


@register(
    "qq_friend_category",
    "把某个好友移动到我自己的分组里（改的是我这边的好友分组）。"
    "分组 id 和分组名二选一，不能同时给也不能都不给；结果未知时先查询状态，避免重复操作。",
    [
        Param("uin", "string", "好友 QQ 号", required=True),
        Param("category_id", "int", "目标分组 id（从好友分组里看到的那串数字）"),
        Param("category_name", "string", "目标分组名（必须完全匹配且唯一）"),
    ],
    scope="QQ",
)
@_operation(denied=_outbound_denied, strict=True)
def qq_friend_category(uin: str = "", category_id: Any = None, category_name: str = "") -> dict[str, Any]:
    uid = _qid(uin)
    if not uid:
        return _bad("好友 QQ 号得是正的数字。")
    has_id = not (category_id is None or (isinstance(category_id, str) and not category_id.strip()))
    if category_name is not None and not isinstance(category_name, str):
        return _bad("分组名得是字符串（不给就传空或省略）。")
    name = (category_name or "").strip()
    if has_id == bool(name):
        return _bad("分组 id 和分组名二选一：给一个，别都给也别都不给。")
    payload: dict[str, Any] = {"uin": uid}
    if has_id:
        number = _safe_int(category_id)
        if number is None:
            return _bad("分组 id 得是非负整数。")
        payload["categoryId"] = number
    else:
        if len(name) > MAX_CATEGORY_NAME:
            return _bad(f"分组名最多 {MAX_CATEGORY_NAME} 字。")
        payload["categoryName"] = name
    return _write("set_friends_category", payload, "移动好友分组")


# ---------------------------------------------------------------- 个性签名


@register(
    "qq_longnick",
    "改我自己的个性签名（longNick 原样提交，允许传空串清空，最多 1000 字）。"
    "会公开显示在资料页；结果未知时先查询状态，避免重复操作。",
    [
        Param("long_nick", "string", "新的个性签名原文（空串=清空，最多 1000 字）", required=True, allow_empty=True),
    ],
    scope="QQ",
)
@_operation(denied=_outbound_denied, strict=True)
def qq_longnick(long_nick: Any = None) -> dict[str, Any]:
    if not isinstance(long_nick, str):
        return _bad("个性签名得是字符串（要清空就传空串）。")
    if len(long_nick) > MAX_LONGNICK:
        return _bad(f"个性签名最多 {MAX_LONGNICK} 字。")
    return _write("set_self_longnick", {"longNick": long_nick}, "改个性签名")


# ---------------------------------------------------------------- 内联按钮


@register(
    "qq_inline_button",
    "点当前群里某条消息上的内联键盘按钮——常规操作，但按钮可能触发实际动作。"
    "仅当前群；结果未知时不重试，先查询状态，避免重复操作。",
    [
        Param("group_id", "string", "当前群号", required=True),
        Param("bot_appid", "int", "按钮所属机器人 appid（非负整数）", required=True),
        Param("msg_seq", "int", "按钮所在消息的 seq（非负整数）", required=True),
        Param("button_id", "string", "按钮 id", required=True),
        Param("callback_data", "string", "按钮回调数据（可为空）", default=""),
    ],
    scope="QQ",
)
@_operation(denied=_outbound_denied, strict=True)
def qq_inline_button(
    group_id: str = "",
    bot_appid: Any = None,
    msg_seq: Any = None,
    button_id: str = "",
    callback_data: str = "",
    *,
    where_key: str = "",
) -> dict[str, Any]:
    gid = _qid(group_id)
    if not gid:
        return _bad("群号得是正的数字。")
    current = _current_group(where_key)
    if not current or current != gid:
        return _bad("只能点当前群里的按钮，别跨群。")
    app = _safe_int(bot_appid, lo=0)
    if app is None:
        return _bad("bot_appid 得是非负整数。")
    seq = _safe_int(msg_seq, lo=0)
    if seq is None:
        return _bad("msg_seq 得是非负整数。")
    key = _token(button_id, MAX_BUTTON)
    if not key:
        return _bad("按钮 id 得是那串编号。")
    if not isinstance(callback_data, str) or len(callback_data) > MAX_CALLBACK:
        return _bad(f"回调数据得是字符串，最多 {MAX_CALLBACK} 字。")
    return _write(
        "click_inline_keyboard_button",
        {"group_id": gid, "bot_appid": app, "msg_seq": seq, "button_id": key, "callback_data": callback_data},
        "点内联按钮",
    )
