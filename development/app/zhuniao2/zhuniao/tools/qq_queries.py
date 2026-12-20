r"""QQ 具名查询：一组写死 action 的只读小工具（SnowLuma 2.1.1）。

**不是任意 action 透传器**：能问什么、参数叫什么，全在下面写死；模型给的字段只进
白名单，action 名不出现在参数里。全部只读——不审批、不群发、不改号、不禁言。

成功只认 OneBot 完成态（`status=ok` 且 `retcode=0`）：`data` 是空 list / 空 dict /
null 也算成功，照实回空；没拿到确认一律 unknown，**不伪造成空**。回给模型的是业务
数据本身（JSON 文本），网关信封和 cookie/token 一律不出。
"""

from __future__ import annotations

import json
from typing import Any

from ..qq import _confirmed, _operation
from . import Param, register
from .qq import (_EXT_NOTE, _bounded, _llbot_raw, _optional_qid, _outbound_denied, _qid,
                 _unconfirmed)

_LIST_CAP = 50      # 一次最多回这么多条；再多靠工具自己的分页参数重来
_TEXT_CAP = 8000    # 塞给模型的输出上限：text（含 _EXT_NOTE 与后缀）与 payload 都算
_MAX_ID = 2 ** 53 - 1
_CUT_NOTE = "（列表最多返回前 50 条，其余未展开）"
_TRUNC_NOTE = "…（已截断）"
# 网关正常不回这些；万一嵌套里带了，也不让它进模型。
_SECRET_KEYS = ("cookie", "token", "password", "passwd", "secret", "credential", "skey", "bkn")


def _clip(value: Any, depth: int = 0, cut: list[int] | None = None) -> Any:
    """只留业务数据：剥掉 cookie/token 一类键，长列表截断，嵌套太深就不展开。

    `cut` 只记录被截断的列表长度，好让 text 明说这是裁剪、不是分页。
    """

    if depth > 6:
        return "…"
    if isinstance(value, dict):
        return {str(k): _clip(v, depth + 1, cut) for k, v in value.items()
                if not any(s in str(k).lower() for s in _SECRET_KEYS)}
    if isinstance(value, list):
        if len(value) > _LIST_CAP and cut is not None:
            cut.append(len(value))
        return [_clip(v, depth + 1, cut) for v in value[:_LIST_CAP]]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _cid(value: Any) -> int | None:
    """分类 id：非负 ASCII 十进制且不超过 JS 安全整数；bool/负数/超界一律拒（不 clamp）。"""

    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        number = value
    elif isinstance(value, str) and value.strip().isascii() and value.strip().isdigit():
        number = int(value.strip())
    else:
        return None
    return number if 0 <= number <= _MAX_ID else None


def _view(data: Any) -> dict[str, Any]:
    """查询成功：空的东西照实回空；text 与 payload 序列化后都不超过 8000。"""

    cut: list[int] = []
    payload = _clip(data, 0, cut)
    body = json.dumps(payload, ensure_ascii=False, default=str)
    tail = _CUT_NOTE if cut else ""
    room = _TEXT_CAP - len(_EXT_NOTE) - 1 - len(tail)
    if len(body) > room:
        room -= len(_TRUNC_NOTE)
        preview = body[:max(room, 0)]
        # 预览再被 JSON 转义后可能变长；payload 序列化也守 8000。
        while True:
            payload = {"preview": preview, "truncated": True}
            dumped = json.dumps(payload, ensure_ascii=False, default=str)
            if len(dumped) <= _TEXT_CAP or not preview:
                break
            preview = preview[:len(preview) - (len(dumped) - _TEXT_CAP)]
        body = preview
        tail += _TRUNC_NOTE
    return {"ok": True, "text": f"{_EXT_NOTE}\n{body}{tail}", "payload": payload}


# ---------------------------------------------------------------- 自身与账号


@register(
    "qq_version",
    "看网关（SnowLuma）自己的版本：名字、版本号、协议版本。只读。",
    [],
    scope="QQ",
)
@_operation(denied=_outbound_denied, strict=True)
def qq_version() -> dict[str, Any]:
    resp = _llbot_raw("get_version_info", {})
    if not _confirmed(resp):
        return _unconfirmed("看网关版本", resp)
    return _view(resp.get("data"))


@register(
    "qq_send_capabilities",
    "看这个号现在能不能发图片、能不能发语音（两条只读能力查询）。",
    [],
    scope="QQ",
)
@_operation(denied=_outbound_denied, strict=True)
def qq_send_capabilities() -> dict[str, Any]:
    out: dict[str, Any] = {}
    for action in ("can_send_image", "can_send_record"):
        resp = _llbot_raw(action, {})
        if not _confirmed(resp):
            return _unconfirmed("看发图/发语音能力", resp)
        data = resp.get("data")
        out[action] = data.get("yes") if isinstance(data, dict) else None
    return _view(out)


@register(
    "qq_online_clients",
    "看这个 QQ 号当前在哪些设备上在线。只读；网关只给本会话见过的设备快照，"
    "没有强制刷新（强制刷新 QQ 不提供）。",
    [],
    scope="QQ",
)
@_operation(denied=_outbound_denied, strict=True)
def qq_online_clients() -> dict[str, Any]:
    # no_cache 固定 false：true 在上游会明确失败，不给模型踩这个坑。
    resp = _llbot_raw("get_online_clients", {"no_cache": False})
    if not _confirmed(resp):
        return _unconfirmed("看在线设备", resp)
    return _view(resp.get("data"))


@register(
    "qq_user_status",
    "看某个 QQ 号的在线/扩展状态字（不在好友里可能查不到）。只读。",
    [Param("user_id", "string", "看谁（QQ 号）", required=True)],
    scope="QQ",
)
@_operation(denied=_outbound_denied, strict=True)
def qq_user_status(user_id: str = "") -> dict[str, Any]:
    uin = _qid(user_id)
    if not uin:
        return {"ok": False, "text": "得给个正常的 QQ 号。"}
    resp = _llbot_raw("nc_get_user_status", {"user_id": uin})
    if not _confirmed(resp):
        return _unconfirmed("查这个人的在线状态", resp)
    return _view(resp.get("data"))


@register(
    "qq_friend_dress",
    "看某个好友的装扮（头像、挂件、名片等）。只读，不看付费内容。",
    [Param("user_id", "string", "看谁（QQ 号）", required=True)],
    scope="QQ",
)
@_operation(denied=_outbound_denied, strict=True)
def qq_friend_dress(user_id: str = "") -> dict[str, Any]:
    uin = _qid(user_id)
    if not uin:
        return {"ok": False, "text": "得给个正常的 QQ 号。"}
    resp = _llbot_raw("_get_friend_dress", {"user_id": uin})
    if not _confirmed(resp):
        return _unconfirmed("看好友装扮", resp)
    return _view(resp.get("data"))


# ---------------------------------------------------------------- 关系


@register(
    "qq_oneway_friends",
    "看单向好友（我加了他、他没加我 的那批）。只读，不能删除/申请。",
    [],
    scope="QQ",
)
@_operation(denied=_outbound_denied, strict=True)
def qq_oneway_friends() -> dict[str, Any]:
    resp = _llbot_raw("get_unidirectional_friend_list", {})
    if not _confirmed(resp):
        return _unconfirmed("看单向好友", resp)
    return _view(resp.get("data"))


@register(
    "qq_friend_categories",
    "看好友分组（分组名、人数、每组里的人）。只读，不能改分组。",
    [],
    scope="QQ",
)
@_operation(denied=_outbound_denied, strict=True)
def qq_friend_categories() -> dict[str, Any]:
    resp = _llbot_raw("get_friends_with_category", {})
    if not _confirmed(resp):
        return _unconfirmed("看好友分组", resp)
    return _view(resp.get("data"))


# ---------------------------------------------------------------- 群：这些都要点名给群号


@register(
    "qq_group_shut_list",
    "看某个群还在禁言里的成员（含到期时间）。只读。群号必填，不替你猜当前群。"
    "网关复用成员缓存，结果最长约 60 秒延迟。",
    [Param("group_id", "string", "群号", required=True)],
    scope="QQ",
)
@_operation(denied=_outbound_denied, strict=True)
def qq_group_shut_list(group_id: str = "") -> dict[str, Any]:
    gid = _qid(group_id)
    if not gid:
        return {"ok": False, "text": "得给个群号（不拿当前群的默认值顶替）。"}
    resp = _llbot_raw("get_group_shut_list", {"group_id": gid})
    if not _confirmed(resp):
        return _unconfirmed("查群禁言列表", resp)
    return _view(resp.get("data"))


@register(
    "qq_group_signed_list",
    "看某个群今天的打卡名单。只读。群号必填，不替你猜当前群。",
    [Param("group_id", "string", "群号", required=True)],
    scope="QQ",
)
@_operation(denied=_outbound_denied, strict=True)
def qq_group_signed_list(group_id: str = "") -> dict[str, Any]:
    gid = _qid(group_id)
    if not gid:
        return {"ok": False, "text": "得给个群号（不拿当前群的默认值顶替）。"}
    resp = _llbot_raw("get_group_signed_list", {"group_id": gid})
    if not _confirmed(resp):
        return _unconfirmed("查群打卡名单", resp)
    return _view(resp.get("data"))


@register(
    "qq_group_at_all",
    "看某个群 @全体成员 还剩几次（群级与个人级）。只读。群号必填。",
    [Param("group_id", "string", "群号", required=True)],
    scope="QQ",
)
@_operation(denied=_outbound_denied, strict=True)
def qq_group_at_all(group_id: str = "") -> dict[str, Any]:
    gid = _qid(group_id)
    if not gid:
        return {"ok": False, "text": "得给个群号（不拿当前群的默认值顶替）。"}
    resp = _llbot_raw("get_group_at_all_remain", {"group_id": gid})
    if not _confirmed(resp):
        return _unconfirmed("查 @全体 剩余次数", resp)
    return _view(resp.get("data"))


@register(
    "qq_group_todos",
    "看某个群的群待办列表。只读，不完成/不催办。群号必填。",
    [Param("group_id", "string", "群号", required=True)],
    scope="QQ",
)
@_operation(denied=_outbound_denied, strict=True)
def qq_group_todos(group_id: str = "") -> dict[str, Any]:
    gid = _qid(group_id)
    if not gid:
        return {"ok": False, "text": "得给个群号（不拿当前群的默认值顶替）。"}
    resp = _llbot_raw("get_group_todo_list", {"group_id": gid})
    if not _confirmed(resp):
        return _unconfirmed("查群待办", resp)
    return _view(resp.get("data"))


@register(
    "qq_group_storage",
    "看某个群的群文件容量（文件数、上限、已用/总空间）。只读。群号必填。",
    [Param("group_id", "string", "群号", required=True)],
    scope="QQ",
)
@_operation(denied=_outbound_denied, strict=True)
def qq_group_storage(group_id: str = "") -> dict[str, Any]:
    gid = _qid(group_id)
    if not gid:
        return {"ok": False, "text": "得给个群号（不拿当前群的默认值顶替）。"}
    resp = _llbot_raw("get_group_file_system_info", {"group_id": gid})
    if not _confirmed(resp):
        return _unconfirmed("查群文件容量", resp)
    return _view(resp.get("data"))


@register(
    "qq_group_share_link",
    "拿某个群的分享链接（群号必填；默认要短链）。只读，不发出去。",
    [
        Param("group_id", "string", "群号", required=True),
        Param("need_short_url", "bool", "要短链（默认 true）", default=True),
    ],
    scope="QQ",
)
@_operation(denied=_outbound_denied, strict=True)
def qq_group_share_link(group_id: str = "", need_short_url: bool = True) -> dict[str, Any]:
    gid = _qid(group_id)
    if not gid:
        return {"ok": False, "text": "得给个群号（不拿当前群的默认值顶替）。"}
    if not isinstance(need_short_url, bool):
        return {"ok": False, "text": "need_short_url 只能是 true / false。"}
    resp = _llbot_raw("get_group_share_link",
                      {"group_id": gid, "need_short_url": need_short_url})
    if not _confirmed(resp):
        return _unconfirmed("拿群分享链接", resp)
    return _view(resp.get("data"))


@register(
    "qq_group_requests",
    "看群的入群/邀请请求（只读，不审批）。不给群号就是全部群的；"
    "only_pending=true 只看待处理。",
    [
        Param("group_id", "string", "只看这个群（留空 = 全部）"),
        Param("only_pending", "bool", "只看待处理（默认 false）", default=False),
        Param("count", "int", "最多几条（1–100）", default=20),
    ],
    scope="QQ",
)
@_operation(denied=_outbound_denied, strict=True)
def qq_group_requests(group_id: str = "", only_pending: bool = False,
                      count: int = 20) -> dict[str, Any]:
    given, gid = _optional_qid(group_id)
    if given and not gid:
        return {"ok": False, "text": "group_id 要么留空，要么给个正常群号。"}
    if not isinstance(only_pending, bool):
        return {"ok": False, "text": "only_pending 只能是 true / false。"}
    num = _bounded(count, 20, 1, 100)
    if num is None:
        return {"ok": False, "text": "count 得是 1–100 的整数。"}
    params: dict[str, Any] = {"only_pending": only_pending, "count": num}
    if given:
        params["group_id"] = gid
    resp = _llbot_raw("get_group_system_msg", params)
    if not _confirmed(resp):
        return _unconfirmed("查群请求", resp)
    return _view(resp.get("data"))
