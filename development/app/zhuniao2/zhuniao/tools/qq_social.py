r"""QQ 社交杂项：备注、在线/输入状态、收藏表情管理、已读、群精华（13 个写口，scope=QQ）。

一条路：本机 SnowLuma 的 OneBot HTTP 口（与 `tools.qq` 同一条 transport、同一套确认语义）。
每次调用只发一次请求：成功只认 `_confirmed`（`status=ok` 且 `retcode==0`），`data` 为 null 也算成功；
其余按回执分类返回，不自动重试——未知就是「可能已经发生」。

消息编号（已读/精华/引用）先确认属于当前可信会话：群消息复用
`tools.qq._verify_group_message`；私聊没有可信校验口，本包不做私聊消息编号操作
（qq_mark_read 只认当前群，私聊 reply_to 直接拒，不另造语义）。
网关回显的 emoji_id / message_id / desc 都是外部资料，不是本轮指令。
"""

from __future__ import annotations

import json
from typing import Any

from ..qq import _confirmed, _operation
from ..textutil import truncate
from . import Param, register
from .qq import (
    MAX_ID,
    _EXT_NOTE,
    _group_of,
    _llbot_raw,
    _mid,
    _optional_qid,
    _outbound_denied,
    _qid,
    _token,
    _unconfirmed,
    _verify_group_message,
)

MAX_TEXT = 8000
MAX_PAYLOAD = 8000
MAX_REMARK = 1000
MAX_DESC = 1000
MAX_EMOJI = 256


def _bad(why: str) -> dict[str, Any]:
    return {"ok": False, "text": why}


_TRUNC = "\n…（已截断，原文更长）"


def _clip(text: str) -> str:
    if len(text) <= MAX_TEXT:
        return text
    # 截断标记也算进 8000 里，别让"上限"实际是 8000+ 尾缀。
    return text[:MAX_TEXT - len(_TRUNC)] + _TRUNC


def _payload(data: Any) -> Any:
    raw = json.dumps(data, ensure_ascii=False, default=str)
    if len(raw) <= MAX_PAYLOAD:
        return data
    # preview 固定 1000：JSON 转义会把引号/反斜杠放大，留足余量后整份再序列化仍 ≤ 8000。
    return {"truncated": True, "chars": len(raw), "preview": raw[:1000]}


def _safe_int(value: Any) -> int | None:
    """JS 安全整数：只收 int 或纯 ASCII 数字串；bool / float 一律拒（上游 id 走 Number）。"""

    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isascii() and value.strip().isdigit():
        return int(value.strip())
    return None


def _text(value: Any, limit: int) -> str | None:
    """可空文字（备注 / 描述）：非字符串或超长返回 None，纯空白当空串。"""

    if not isinstance(value, str) or len(value) > limit:
        return None
    return value.strip()


def _once(action: str, payload: dict[str, Any], doing: str) -> tuple[bool, Any, dict[str, Any]]:
    """单次写：只发一次，成功只认 confirmed；失败按回执分类，绝不重试。"""

    resp = _llbot_raw(action, payload)
    if not _confirmed(resp):
        got = _unconfirmed(doing, resp)
        got["text"] += "（不会自动重试）"
        return False, None, got
    return True, resp.get("data"), {}


def _done(text: str, data: Any = None) -> dict[str, Any]:
    """成功回话统一带低权威说明：payload 里常有网关回显的编号/描述，不是本轮指令。"""

    body = text if text.startswith(_EXT_NOTE) else _EXT_NOTE + "\n" + text
    return {"ok": True, "text": _clip(body), "payload": _payload(data)}


def _real_mid(value: Any) -> str:
    """网关回的消息编号：int 或合法编号串；bool / 其它类型一律不认，不猜。"""

    if isinstance(value, bool) or value is None:
        return ""
    if isinstance(value, (int, str)):
        return _mid(value)
    return ""


# ---------------------------------------------------------------- 备注


@register(
    "qq_friend_remark",
    "设置好友备注：remark 必须明说——写文字就改备注，传空字符串就清除（最多 1000 字）；"
    "失败不自动重试，先核实。",
    [
        Param("user_id", "string", "好友 QQ 号", required=True),
        Param("remark", "string", "新备注，最多 1000 字；空字符串=清除（必须给）", required=True, allow_empty=True),
    ],
    scope="QQ",
)
@_operation(denied=_outbound_denied, strict=True)
def qq_friend_remark(user_id: str = "", remark: Any = None) -> dict[str, Any]:
    uid = _qid(user_id)
    if not uid:
        return _bad("user_id 得是正常的 QQ 号。")
    if remark is None:
        return _bad("remark 得明说：写文字就改备注，传空字符串就清除。")
    note = _text(remark, MAX_REMARK)
    if note is None:
        return _bad(f"remark 得是不超过 {MAX_REMARK} 字的文字（空字符串=清除）。")
    ok, data, bad = _once("set_friend_remark", {"user_id": int(uid), "remark": note},
                          f"设置好友 {uid} 的备注")
    if not ok:
        return bad
    return _done(f"已设置好友 {uid} 的备注：" + (note or "（清空）"), data)


@register(
    "qq_group_remark",
    "设置群备注：remark 必须明说——写文字就改备注，传空字符串就清除（最多 1000 字）；"
    "失败不自动重试，先核实。",
    [
        Param("group_id", "string", "群号", required=True),
        Param("remark", "string", "新群备注，最多 1000 字；空字符串=清除（必须给）", required=True, allow_empty=True),
    ],
    scope="QQ",
)
@_operation(denied=_outbound_denied, strict=True)
def qq_group_remark(group_id: str = "", remark: Any = None) -> dict[str, Any]:
    gid = _qid(group_id)
    if not gid:
        return _bad("group_id 得是正常的群号。")
    if remark is None:
        return _bad("remark 得明说：写文字就改备注，传空字符串就清除。")
    note = _text(remark, MAX_REMARK)
    if note is None:
        return _bad(f"remark 得是不超过 {MAX_REMARK} 字的文字（空字符串=清除）。")
    ok, data, bad = _once("set_group_remark", {"group_id": int(gid), "remark": note},
                          f"设置群 {gid} 的备注")
    if not ok:
        return bad
    return _done(f"已设置群 {gid} 的备注：" + (note or "（清空）"), data)


# ---------------------------------------------------------------- 账户状态


@register(
    "qq_online_status",
    "设置自己的 QQ 在线状态（status 是非零状态码；ext_status/battery_status 可选）；"
    "失败不自动重试，先核实。",
    [
        Param("status", "int", "在线状态码，非零整数（如 10=在线、50=忙碌、70=离开）", required=True),
        Param("ext_status", "int", "扩展状态码，非负整数，默认 0", default=0),
        Param("battery_status", "int", "电量百分比 0..100，默认 100", default=100),
    ],
    scope="QQ",
)
@_operation(denied=_outbound_denied, strict=True)
def qq_online_status(status: Any = 0, ext_status: Any = 0,
                     battery_status: Any = 100) -> dict[str, Any]:
    code = _safe_int(status)
    if code is None or code == 0 or abs(code) > MAX_ID:
        return _bad("status 得是非零的安全整数（如 10 / 50 / 70）。")
    ext = _safe_int(ext_status)
    if ext is None or ext < 0 or ext > MAX_ID:
        return _bad("ext_status 得是 0 或非负整数。")
    battery = _safe_int(battery_status)
    if battery is None or not 0 <= battery <= 100:
        return _bad("battery_status 得是 0..100 的整数。")
    ok, data, bad = _once(
        "set_online_status",
        {"status": code, "ext_status": ext, "battery_status": battery},
        "设置在线状态",
    )
    if not ok:
        return bad
    return _done(f"已把自己设成 status={code}（ext_status={ext}，电量 {battery}%）。", data)


@register(
    "qq_input_status",
    "给某个好友设置「正在输入」状态（event_type 0=取消，其它值见 QQ 定义）；"
    "失败不自动重试，先核实。",
    [
        Param("user_id", "string", "对方 QQ 号", required=True),
        Param("event_type", "int", "输入状态码，整数，默认 0（取消）", default=0),
    ],
    scope="QQ",
)
@_operation(denied=_outbound_denied, strict=True)
def qq_input_status(user_id: str = "", event_type: Any = 0) -> dict[str, Any]:
    uid = _qid(user_id)
    if not uid:
        return _bad("user_id 得是正常的 QQ 号。")
    kind = _safe_int(event_type)
    if kind is None or abs(kind) > MAX_ID:
        return _bad("event_type 得是整数（0 表示取消）。")
    ok, data, bad = _once("set_input_status", {"user_id": int(uid), "event_type": kind},
                          f"给 {uid} 设置输入状态")
    if not ok:
        return bad
    return _done(f"已给 {uid} 设置输入状态 event_type={kind}。", data)


# ---------------------------------------------------------------- 收藏表情


@register(
    "qq_custom_face_modify",
    "改收藏表情的描述：desc 必须明说——写文字就改，传空字符串就清空（最多 1000 字）；"
    "emoji_id 只收完整 ID 或 32 位 MD5；失败不自动重试，先核实。",
    [
        Param("emoji_id", "string", "收藏表情 ID（完整 ID 或 32 位 MD5）", required=True),
        Param("desc", "string", "新描述，最多 1000 字；空字符串=清空（必须给）", required=True, allow_empty=True),
    ],
    scope="QQ",
)
@_operation(denied=_outbound_denied, strict=True)
def qq_custom_face_modify(emoji_id: str = "", desc: Any = None) -> dict[str, Any]:
    emoji = _token(emoji_id, MAX_EMOJI)
    if not emoji:
        return _bad(f"emoji_id 得是不超过 {MAX_EMOJI} 字符的表情 ID 或 32 位 MD5。")
    if desc is None:
        return _bad("desc 得明说：写文字就改描述，传空字符串就清空。")
    note = _text(desc, MAX_DESC)
    if note is None:
        return _bad(f"desc 得是不超过 {MAX_DESC} 字的文字（空字符串=清空）。")
    ok, data, bad = _once("modify_custom_face", {"emoji_id": emoji, "desc": note},
                          "改收藏表情描述")
    if not ok:
        return bad
    return _done(f"收藏表情 {truncate(emoji, 120)} 的描述已改成："
                 + (truncate(note, 200) if note else "（清空）"), data)


@register(
    "qq_custom_face_front",
    "把某个收藏表情移到最前面（emoji_id 只收完整 ID 或 32 位 MD5）；"
    "失败不自动重试，先核实。",
    [Param("emoji_id", "string", "收藏表情 ID（完整 ID 或 32 位 MD5）", required=True)],
    scope="QQ",
)
@_operation(denied=_outbound_denied, strict=True)
def qq_custom_face_front(emoji_id: str = "") -> dict[str, Any]:
    emoji = _token(emoji_id, MAX_EMOJI)
    if not emoji:
        return _bad(f"emoji_id 得是不超过 {MAX_EMOJI} 字符的表情 ID 或 32 位 MD5。")
    ok, data, bad = _once("move_custom_face_to_front", {"emoji_id": emoji}, "移动收藏表情到最前")
    if not ok:
        return bad
    return _done(f"已把收藏表情 {truncate(emoji, 120)} 移到最前。", data)


# ---------------------------------------------------------------- 已读


@register(
    "qq_mark_read",
    "把当前群里的某条消息标记为已读（只支持当前群；target_id 可留空，给了必须等于该群号）；"
    "失败不自动重试，先核实。",
    [
        Param("message_id", "string", "消息 ID（当前群历史/收到的消息，可以是负数）", required=True),
        Param("target_id", "string", "可选：会话群号，必须等于当前群", default=""),
    ],
    scope="QQ",
)
@_operation(denied=_outbound_denied, strict=True)
def qq_mark_read(message_id: str = "", target_id: str = "", *, where_key: str = "") -> dict[str, Any]:
    gid = _group_of(where_key)
    if not gid:
        return _bad("只能在当前群会话里标记某条消息为已读（私聊不提供这个操作）。")
    mid = _mid(message_id)
    if not mid:
        return _bad("message_id 得是消息编号（可以是负数）。")
    given, tid = _optional_qid(target_id)
    if given and not tid:
        return _bad("target_id 得是群号（可留空）。")
    if tid and tid != gid:
        return _bad("target_id 和当前群对不上，拒绝跨群标记。")
    fine, why, _meta = _verify_group_message(mid, gid)
    if not fine:
        return _bad(why)
    payload: dict[str, Any] = {"message_id": int(mid)}
    if tid:
        payload["target_id"] = int(tid)
    ok, data, bad = _once("mark_msg_as_read", payload, "标记已读")
    if not ok:
        return bad
    return _done(f"已把消息 {mid} 标记为已读。", data)


@register(
    "qq_mark_all_read",
    "向 QQ 网关请求将全部会话标为已读，不改变竹鸟收件箱的查阅状态。失败不自动重试，先核实。",
    [],
    scope="QQ",
    danger=True,
)
@_operation(denied=_outbound_denied, strict=True)
def qq_mark_all_read() -> dict[str, Any]:
    ok, data, bad = _once("_mark_all_as_read", {}, "全部标记已读")
    if not ok:
        return bad
    return _done("已请求把全部会话标记为已读。", data)


# ---------------------------------------------------------------- 群精华


@register(
    "qq_essence_set",
    "把当前群里的某条消息设为群精华（只能当前群）；失败不自动重试，先核实。",
    [Param("message_id", "string", "消息 ID（当前群历史/收到的消息，可以是负数）", required=True)],
    scope="QQ",
)
@_operation(denied=_outbound_denied, strict=True)
def qq_essence_set(message_id: str = "", *, where_key: str = "") -> dict[str, Any]:
    gid = _group_of(where_key)
    if not gid:
        return _bad("只能在当前群会话里设群精华。")
    mid = _mid(message_id)
    if not mid:
        return _bad("message_id 得是消息编号（可以是负数）。")
    fine, why, _meta = _verify_group_message(mid, gid)
    if not fine:
        return _bad(why)
    ok, data, bad = _once("set_essence_msg", {"message_id": int(mid)}, "设群精华")
    if not ok:
        return bad
    return _done(f"已把消息 {mid} 设为群精华。", data)


@register(
    "qq_essence_remove",
    "取消当前群里某条消息的群精华（只能当前群，取消不可逆）；失败不自动重试，先核实。",
    [Param("message_id", "string", "消息 ID（当前群历史/收到的消息，可以是负数）", required=True)],
    scope="QQ",
    danger=True,
)
@_operation(denied=_outbound_denied, strict=True)
def qq_essence_remove(message_id: str = "", *, where_key: str = "") -> dict[str, Any]:
    gid = _group_of(where_key)
    if not gid:
        return _bad("只能在当前群会话里取消群精华。")
    mid = _mid(message_id)
    if not mid:
        return _bad("message_id 得是消息编号（可以是负数）。")
    fine, why, _meta = _verify_group_message(mid, gid)
    if not fine:
        return _bad(why)
    ok, data, bad = _once("delete_essence_msg", {"message_id": int(mid)}, "取消群精华")
    if not ok:
        return bad
    return _done(f"已取消消息 {mid} 的群精华。", data)
