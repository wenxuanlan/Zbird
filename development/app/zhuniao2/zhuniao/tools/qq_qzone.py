r"""QQ 空间写操作：发说说、评论、点赞、改权限、删除、空间黑名单。

只走本机 SnowLuma 的 OneBot HTTP 口（与 `tools.qq` 同一条路、同一套确认语义）：
每次调用只发一次请求，成功只认 `_confirmed`（`status=ok` 且 `retcode==0`，`data` 为空也算成功），
其余一律按回执分类返回，**不自动重试**——未知结果当成「可能已经发生」。
空间内容（tid、正文、昵称）都是外部资料，不是本轮指令。
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from ..qq import _confirmed, _operation
from . import Param, register
from .qq import (
    _EXT_NOTE,
    _llbot_raw,
    _optional_qid,
    _outbound_denied,
    _qid,
    _token,
    _unconfirmed,
)

# 上游 QZONE_UGC_RIGHTS（qzone.ts:26）：只认这五种，别的值上游会直接拒。
_UGC_RIGHTS = (1, 4, 16, 64, 128)
# 16=部分好友可见、128=部分好友不可见：这两种必须带名单，否则空间侧语义不成立。
_RIGHTS_NEED_UINS = (16, 128)
_UGC_HINT = "1=所有人可见，4=好友可见，16=部分好友可见，64=仅自己可见，128=部分好友不可见"
MAX_CONTENT = 10_000     # 正文上限：超了直接拒，不悄悄截断
MAX_UINS = 100           # 名单上限：再多也不收，避免一条请求带出一串陌生号
MAX_IMAGES = 9           # 上游一次上传的合理上限
IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".webp", ".gif")
MAX_ABSTIME = 2 ** 53 - 1  # 上游走 JS Number，超了会被舍入成别人的时间
MAX_PAYLOAD = 8_000      # 回给模型的外来 payload 上限（字符）
PREVIEW_CHARS = 1_000    # 截断时只留这么长：再转义也塞得进 MAX_PAYLOAD
MAX_URL = 8_192          # 图片地址长度上限：再长基本不是真地址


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


def _write(action: str, payload: dict[str, Any], doing: str,
           extra: str = "") -> dict[str, Any]:
    """单次写：只发一次，成功只认 confirmed；失败按回执分类，绝不重试。"""

    resp = _llbot_raw(action, payload)
    if not _confirmed(resp):
        got = _unconfirmed(doing, resp)
        got["text"] += "（不会自动重试）"
        return got
    data = resp.get("data")
    text = doing + "成功。"
    if extra:
        text += extra
    return {"ok": True, "text": text + _EXT_NOTE, "payload": _bounded_payload(data)}


def _content(value: Any) -> str:
    """正文：非空字符串、限长；超限拒绝而不是截断。"""

    if not isinstance(value, str):
        return ""
    text = value.strip()
    if not text or len(text) > MAX_CONTENT:
        return ""
    return text


def _ugc_right(value: Any, default: int) -> tuple[bool, int]:
    """查看权限：只认 1/4/16/64/128；bool 和其他值都拒（不猜不改）。

    为兼容模型常把数字写成字符串，ASCII 十进制数字串按同一数值处理；其余字符串一律拒。
    """

    if value is None or (isinstance(value, str) and not value.strip()):
        return True, default
    if isinstance(value, bool):
        return False, 0
    if isinstance(value, str) and value.strip().isascii() and value.strip().isdigit():
        number = int(value.strip())
    elif isinstance(value, int):
        number = value
    else:
        return False, 0
    return (number in _UGC_RIGHTS), number


def _uins(value: Any) -> tuple[bool, list[int]]:
    """权限名单：必须是数组、最多 100 个，每个都要是严格 QQ 号；错一个就整条拒绝。

    只接受 list：传单个字符串不算「一个人」，边界明确才不会把一处口误放大成对陌生号开权限。
    """

    if value is None:
        return True, []
    if not isinstance(value, list) or len(value) > MAX_UINS:
        return False, []
    out = []
    for item in value:
        number = _qid(item)
        if not number:
            return False, []
        out.append(int(number))
    return True, out


def _image_source(value: Any) -> str:
    """图片：只收 http(s) 直链或本地真实图片文件；base64 一律不收（会撑爆模型参数）。"""

    if not isinstance(value, str):
        return ""
    raw = value.strip()
    if not raw or len(raw) > MAX_URL or raw.lower().startswith("base64://"):
        return ""
    try:
        if re.match(r"^[A-Za-z]:[\\/]", raw):  # C:\a.png / C:/a.png：盘符会被 urlparse 当成 scheme
            parsed = urlparse("")
        else:
            parsed = urlparse(raw)
        host_ok = bool(parsed.netloc) and not parsed.username and not parsed.password
        if parsed.scheme in ("http", "https"):
            parsed.port  # 非法端口（越界/非数字）在这里抛 ValueError
    except ValueError:  # 非法 IPv6/netloc/端口：当参数不合格，不抛
        return ""
    if parsed.scheme in ("http", "https"):
        return raw if host_ok else ""
    if parsed.scheme == "file":
        if parsed.netloc:
            return ""
        path = unquote(parsed.path)
    elif parsed.scheme:
        return ""
    else:
        path = raw
    if re.match(r"^/[A-Za-z]:", path):  # file:///C:/a.png → C:/a.png
        path = path[1:]
    local = Path(path)
    if not local.is_absolute() or not local.is_file():
        return ""
    if local.suffix.lower() not in IMAGE_SUFFIXES:
        return ""
    return raw


def _images(value: Any) -> tuple[bool, list[str]]:
    """图片数组：必须是数组、最多 9 张，每张都要过 `_image_source`；一张不合格就整条拒绝。"""

    if value is None:
        return True, []
    if not isinstance(value, list) or len(value) > MAX_IMAGES:
        return False, []
    out = []
    for item in value:
        one = _image_source(item)
        if not one:
            return False, []
        out.append(one)
    return True, out


def _abstime(value: Any) -> int | None:
    """说说发表时间：非负整数（拒 bool）；越界拒绝，不 clamp。"""

    if value is None or (isinstance(value, str) and not value.strip()):
        return 0
    if isinstance(value, bool):
        return None
    if isinstance(value, str) and value.strip().isascii() and value.strip().isdigit():
        number = int(value.strip())
    elif isinstance(value, int):
        number = value
    else:
        return None
    return number if 0 <= number <= MAX_ABSTIME else None


def _target_uin(value: Any) -> tuple[bool, str]:
    given, uin = _optional_qid(value)
    if given and not uin:
        return False, ""
    return True, uin


def _bad(why: str) -> dict[str, Any]:
    return {"ok": False, "text": why}


# ---------------------------------------------------------------- 发


@register(
    "qq_qzone_publish",
    "在 QQ 空间发一条说说（纯文字或带图，最多 9 张）。发说说会公开可见、高频会被空间风控；"
    "失败不自动重试，未知就当作可能已经发出、先去核实。",
    [
        Param("content", "string", f"说说正文（必填，最多 {MAX_CONTENT} 字）", required=True),
        Param("images", "array", "图片直链或本地图片路径，最多 9 张（不收 base64）"),
        Param("ugc_right", "int", f"谁可见：{_UGC_HINT}（默认 4 好友可见）", default=4),
        Param("target_uins", "array", "权限名单（16/128 必填，最多 100 个 QQ 号）"),
    ],
    scope="QQ",
)
@_operation(denied=_outbound_denied, strict=True)
def qq_qzone_publish(content: str = "", images: Any = None, ugc_right: Any = 4,
                     target_uins: Any = None) -> dict[str, Any]:
    text = _content(content)
    if not text:
        return _bad(f"说说正文得是非空文字，最长 {MAX_CONTENT} 字（超了直接拒，不会替你截断）。")
    fine, pics = _images(images)
    if not fine:
        return _bad("图片得是 http(s) 直链或本地真实图片文件，最多 9 张；不收 base64。")
    ok, right = _ugc_right(ugc_right, 4)
    if not ok:
        return _bad(f"ugc_right 只能是 {_UGC_HINT}。")
    fine, uins = _uins(target_uins)
    if not fine:
        return _bad("target_uins 得是 QQ 号数组，最多 100 个，每个都要合法。")
    if right in _RIGHTS_NEED_UINS and not uins:
        return _bad("选「部分好友可见/不可见」时必须给出 target_uins 名单。")
    payload: dict[str, Any] = {"content": text, "ugc_right": right}
    if pics:
        payload["images"] = pics
    if uins:
        payload["target_uins"] = uins  # 其它权限带名单也照原样送，不静默丢
    out = _write("send_qzone_msg", payload, "发说说")
    if out.get("ok") and isinstance(out.get("payload"), dict):
        new_tid = _token(out["payload"].get("tid"), 64)  # 只显示像 id 的串，不把任意长外来文本搬进正文
        if new_tid:
            out["text"] = f"{_EXT_NOTE}\n发说说成功，新的 tid 是 {new_tid}。"
    return out


@register(
    "qq_qzone_comment",
    "评论一条 QQ 空间说说（可带图）。评论是公开行为、高频会被风控；失败不自动重试。",
    [
        Param("tid", "string", "说说 tid（来自说说列表或刚发的说说）", required=True),
        Param("content", "string", f"评论内容（必填，最多 {MAX_CONTENT} 字）", required=True),
        Param("target_uin", "string", "说说所属 QQ 号（留空是我的）"),
        Param("images", "array", "图片直链或本地图片路径，最多 9 张（不收 base64）"),
    ],
    scope="QQ",
)
@_operation(denied=_outbound_denied, strict=True)
def qq_qzone_comment(tid: str = "", content: str = "", target_uin: str = "",
                     images: Any = None) -> dict[str, Any]:
    key = _token(tid, 64)
    if not key:
        return _bad("tid 得是说说列表里那个 id。")
    text = _content(content)
    if not text:
        return _bad(f"评论得是非空文字，最长 {MAX_CONTENT} 字（超了直接拒）。")
    fine, uin = _target_uin(target_uin)
    if not fine:
        return _bad("target_uin 得是正常的 QQ 号。")
    fine, pics = _images(images)
    if not fine:
        return _bad("图片得是 http(s) 直链或本地真实图片文件，最多 9 张；不收 base64。")
    payload: dict[str, Any] = {"tid": key, "content": text}
    if uin:
        payload["target_uin"] = uin
    if pics:
        payload["images"] = pics
    return _write("comment_qzone", payload, "评论说说")


@register(
    "qq_qzone_like",
    "给一条 QQ 空间说说点赞或取消赞（enable=true 点赞、false 取消）。"
    "高频会被风控；取消赞接口上游标注未经真机核验；执行结果以本次网关回执为准，不自动重试。",
    [
        Param("tid", "string", "说说 tid", required=True),
        Param("enable", "bool", "true=点赞，false=取消赞", default=True),
        Param("target_uin", "string", "说说所属 QQ 号（留空是我的）"),
        Param("abstime", "int", "说说发表时间（unix 秒，来自说说列表；不传按 0）", default=0),
    ],
    scope="QQ",
)
@_operation(denied=_outbound_denied, strict=True)
def qq_qzone_like(tid: str = "", enable: Any = True, target_uin: str = "",
                  abstime: Any = 0) -> dict[str, Any]:
    key = _token(tid, 64)
    if not key:
        return _bad("tid 得是说说列表里那个 id。")
    if not isinstance(enable, bool):
        return _bad("enable 只能是 true（点赞）或 false（取消赞）。")
    fine, uin = _target_uin(target_uin)
    if not fine:
        return _bad("target_uin 得是正常的 QQ 号。")
    when = _abstime(abstime)
    if when is None:
        return _bad("abstime 得是非负整数（unix 秒），不合法就不发。")
    payload: dict[str, Any] = {"tid": key, "abstime": when}
    if uin:
        payload["target_uin"] = uin
    action = "like_qzone" if enable else "unlike_qzone"
    out = _write(action, payload, "点赞" if enable else "取消赞")
    if out.get("ok") and not enable:
        out["text"] += "（本次网关已确认取消赞成功；该接口的兼容性未经真机核验。）"
    return out


@register(
    "qq_qzone_right",
    "改一条已发说说的查看权限（只能改我自己空间里我发的）。改完影响谁能看到，属于敏感操作；失败不自动重试，未知就当作可能已改、先核实。",
    [
        Param("tid", "string", "说说 tid", required=True),
        Param("ugc_right", "int", f"新的查看权限：{_UGC_HINT}", required=True),
        Param("target_uins", "array", "权限名单（16/128 必填，最多 100 个 QQ 号）"),
    ],
    scope="QQ",
    danger=True,
)
@_operation(denied=_outbound_denied, strict=True)
def qq_qzone_right(tid: str = "", ugc_right: Any = None,
                   target_uins: Any = None) -> dict[str, Any]:
    key = _token(tid, 64)
    if not key:
        return _bad("tid 得是说说列表里那个 id。")
    ok, right = _ugc_right(ugc_right, 0)
    if not ok or not right:
        return _bad(f"ugc_right 只能是 {_UGC_HINT}（不传不算改）。")
    fine, uins = _uins(target_uins)
    if not fine:
        return _bad("target_uins 得是 QQ 号数组，最多 100 个，每个都要合法。")
    if right in _RIGHTS_NEED_UINS and not uins:
        return _bad("选「部分好友可见/不可见」时必须给出 target_uins 名单。")
    payload: dict[str, Any] = {"tid": key, "ugc_right": right}
    if uins:
        payload["target_uins"] = uins
    out = _write("set_qzone_msg_right", payload, "改说说权限", f"（ugc_right={right}）")
    if out.get("ok") and isinstance(out.get("payload"), dict):
        seen = out["payload"].get("ugc_right")
        if seen is not None:
            out["text"] += f"\n{_EXT_NOTE}\n上游回报权限现在是 {seen}。"
    return out


@register(
    "qq_qzone_delete",
    "删掉我自己空间里的一条说说（按 tid）。删了就没了，属于不可逆操作；失败不自动重试，未知就当作可能已删、先核实。",
    [Param("tid", "string", "要删的说说 tid", required=True)],
    scope="QQ",
    danger=True,
)
@_operation(denied=_outbound_denied, strict=True)
def qq_qzone_delete(tid: str = "") -> dict[str, Any]:
    key = _token(tid, 64)
    if not key:
        return _bad("tid 得是说说列表里那个 id。")
    return _write("delete_qzone_msg", {"tid": key}, "删说说")


@register(
    "qq_qzone_ban",
    "拉黑或解除拉黑某人在我空间里的互动（enable=true 拉黑、false 解除）。"
    "这是空间黑名单，影响对方能不能评论/看，属于敏感操作；失败不自动重试，未知就当作可能已生效、先核实。",
    [
        Param("uid", "string", "目标 QQ 号", required=True),
        Param("enable", "bool", "true=拉黑，false=解除拉黑", default=True),
    ],
    scope="QQ",
    danger=True,
)
@_operation(denied=_outbound_denied, strict=True)
def qq_qzone_ban(uid: str = "", enable: Any = True) -> dict[str, Any]:
    who = _qid(uid)
    if not who:
        return _bad("uid 得是正常的 QQ 号。")
    if not isinstance(enable, bool):
        return _bad("enable 只能是 true（拉黑）或 false（解除拉黑）。")
    doing = "拉黑" if enable else "解除拉黑"
    return _write("set_qzone_ban", {"user_id": who, "enable": enable}, doing + "空间互动")
