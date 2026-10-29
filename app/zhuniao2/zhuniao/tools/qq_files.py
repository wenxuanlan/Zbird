r"""QQ 文件：私聊文件直链（只读）+ 群文件/群文件夹管理（写，危险）。

只走本机 SnowLuma 的 OneBot HTTP 口（与 `tools.qq` 同一条路、同一套确认语义）：
每次调用只发一次请求，成功只认 `_confirmed`（`status=ok` 且 `retcode==0`，`data` 为空也算成功），
其余一律按回执分类返回，**不自动重试**——未知结果当成「可能已经做过了」。
移动、改名、建文件夹、改名文件夹、删文件、删文件夹**不可撤销**，全部 `danger=True`：
默认聊天与自由活动都不批准，别把它们加进批准名单。
上传不在这里：`tools.media.send_file` 已经包了 upload_group_file / upload_private_file。
file_id、folder_id、文件夹路径都是不透明字符串（空白、中文、斜杠都合法，按原样传），
不要拿 `_token` 去卡；名字才是「非空、无路径分隔符、无控制字符」的那一类。
"""

from __future__ import annotations

import json
from typing import Any

from ..qq import _confirmed, _operation
from ..textutil import truncate
from . import Param, register
from .qq import (
    _EXT_NOTE,
    _llbot_raw,
    _optional_qid,
    _outbound_denied,
    _qid,
    _unconfirmed,
)

MAX_OPAQUE = 1024   # file_id / folder_id / 文件夹路径
MAX_NAME = 255      # 文件、文件夹名字
MAX_HASH = 256      # 私聊文件的 file_hash
MAX_PAYLOAD = 8_000  # 回给模型的外来 payload / text 上限（字符）
MAX_PREVIEW = 1_000  # 截断预览长度：再包一层 JSON 也远小于 MAX_PAYLOAD


def _bad(why: str) -> dict[str, Any]:
    return {"ok": False, "text": why}


def _bounded(data: Any) -> Any:
    """外来结果有界：序列化超长只回预览，且预览包成 JSON 后仍 <= MAX_PAYLOAD。"""

    if data is None:
        return None
    try:
        text = json.dumps(data, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        text = str(data)
    if len(text) <= MAX_PAYLOAD:
        return data
    return {"preview": text[:MAX_PREVIEW], "truncated": True}


def _opaque(value: Any, limit: int = MAX_OPAQUE) -> str:
    """不透明编号/路径：非空 str，<= limit。空白、中文、斜杠路径都合法，原样传。"""

    if not isinstance(value, str) or not value or len(value) > limit:
        return ""
    return value


def _name(value: Any) -> str:
    """文件/文件夹名字：非空（全空白也不行）str，<= 255，不带路径分隔符和控制字符。"""

    if not isinstance(value, str) or not value.strip() or len(value) > MAX_NAME:
        return ""
    if "/" in value or "\\" in value:
        return ""
    if any(ord(c) < 32 or ord(c) == 127 for c in value):
        return ""
    return value


def _write(action: str, payload: dict[str, Any], doing: str) -> dict[str, Any]:
    """单次写：只发一次，成功只认 confirmed（空 data 也算）；没确认就报未知，不重试。"""

    resp = _llbot_raw(action, payload)
    if not _confirmed(resp):
        got = _unconfirmed(doing, resp)
        got["text"] = truncate(got["text"] + "（不会自动重试）", MAX_PAYLOAD)
        return got
    data = resp.get("data")
    return {"ok": True, "text": doing + "成功。" + _EXT_NOTE, "payload": _bounded(data)}


def _extra(extra: dict[str, Any]) -> dict[str, Any] | None:
    if not extra:
        return None
    return _bad("不认识的参数：" + "、".join(sorted(extra)) + "。")


# ---------------------------------------------------------------- 只读


@register(
    "qq_private_file_url",
    "取私聊文件的下载链接（只读；不自动重试）。user_id 不填就用自己；file_hash 上游给了才带。",
    [
        Param("file_id", "string", "文件编号（上游给的 file_id，原样填）", required=True),
        Param("user_id", "string", "文件属于谁的 QQ 号；不填就用自己"),
        Param("file_hash", "string", "上游给的 file_hash；没有就不填"),
    ],
    scope="QQ",
)
@_operation(denied=_outbound_denied, strict=True)
def qq_private_file_url(file_id: str = "", user_id: str = "", file_hash: str = "",
                        *, where_key: str = "", who: str = "",
                        **extra: Any) -> dict[str, Any]:
    if (bad := _extra(extra)) is not None:
        return bad
    fid = _opaque(file_id)
    if not fid:
        return _bad("file_id 得是 1~1024 字符的字符串。")
    params: dict[str, Any] = {"file_id": fid}
    given, uid = _optional_qid(user_id)
    if given:
        if not uid:
            return _bad("user_id 得是正常的 QQ 号。")
        params["user_id"] = uid
    if file_hash not in (None, ""):
        digest = _opaque(file_hash, MAX_HASH)
        if not digest:
            return _bad("file_hash 得是 1~256 字符的字符串。")
        params["file_hash"] = digest

    resp = _llbot_raw("get_private_file_url", params)
    if not _confirmed(resp):
        got = _unconfirmed("取私聊文件链接", resp)
        got["text"] = truncate(got["text"] + "（不会自动重试）", MAX_PAYLOAD)
        return got
    data = resp.get("data")
    url = str(data.get("url") or "") if isinstance(data, dict) else ""
    if not url:
        return {"ok": True, "text": "网关说成了，但没给出链接。", "payload": _bounded(data)}
    return {"ok": True,
            "text": truncate(_EXT_NOTE + "\n私聊文件链接：" + url, MAX_PAYLOAD),
            "payload": _bounded({"file_id": fid, "url": url})}


# ---------------------------------------------------------------- 群文件管理（危险）


@register(
    "qq_file_move",
    "把群文件挪到另一个文件夹（危险、不可撤销；不自动重试）。",
    [
        Param("group_id", "string", "群号", required=True),
        Param("file_id", "string", "文件编号", required=True),
        Param("parent_directory", "string", "文件现在所在的文件夹路径", required=True),
        Param("target_directory", "string", "要挪到的文件夹路径", required=True),
    ],
    scope="QQ",
    danger=True,
)
@_operation(denied=_outbound_denied, strict=True)
def qq_file_move(group_id: str = "", file_id: str = "", parent_directory: str = "",
                 target_directory: str = "", *, where_key: str = "", who: str = "",
                 **extra: Any) -> dict[str, Any]:
    if (bad := _extra(extra)) is not None:
        return bad
    gid, fid = _qid(group_id), _opaque(file_id)
    src, dst = _opaque(parent_directory), _opaque(target_directory)
    if not gid:
        return _bad("群号得是正常的数字。")
    if not fid:
        return _bad("file_id 得是 1~1024 字符的字符串。")
    if not src or not dst:
        return _bad("文件夹路径得是 1~1024 字符的字符串。")
    return _write("move_group_file", {"group_id": gid, "file_id": fid,
                                      "parent_directory": src, "target_directory": dst}, "移动群文件")


@register(
    "qq_file_rename",
    "改群文件的名字（危险、不可撤销；不自动重试）。",
    [
        Param("group_id", "string", "群号", required=True),
        Param("file_id", "string", "文件编号", required=True),
        Param("new_name", "string", "新名字（不带 / \\ 和控制字符，<=255）", required=True),
        Param("current_parent_directory", "string", "文件现在所在的文件夹路径", default="/"),
    ],
    scope="QQ",
    danger=True,
)
@_operation(denied=_outbound_denied, strict=True)
def qq_file_rename(group_id: str = "", file_id: str = "", new_name: str = "",
                   current_parent_directory: str = "/", *, where_key: str = "",
                   who: str = "", **extra: Any) -> dict[str, Any]:
    if (bad := _extra(extra)) is not None:
        return bad
    gid, fid, name = _qid(group_id), _opaque(file_id), _name(new_name)
    parent = _opaque(current_parent_directory)
    if not gid:
        return _bad("群号得是正常的数字。")
    if not fid:
        return _bad("file_id 得是 1~1024 字符的字符串。")
    if not name:
        return _bad("新名字得是 1~255 字符、不带 / \\ 和控制字符的字符串。")
    if not parent:
        return _bad("文件夹路径得是 1~1024 字符的字符串。")
    return _write("rename_group_file", {"group_id": gid, "file_id": fid, "new_name": name,
                                        "current_parent_directory": parent}, "改群文件名字")


@register(
    "qq_folder_create",
    "在群里建一个群文件文件夹（危险、不好撤销；不自动重试）。",
    [
        Param("group_id", "string", "群号", required=True),
        Param("name", "string", "文件夹名字（不带 / \\ 和控制字符，<=255）", required=True),
        Param("parent_id", "string", "建在哪个文件夹下", default="/"),
    ],
    scope="QQ",
    danger=True,
)
@_operation(denied=_outbound_denied, strict=True)
def qq_folder_create(group_id: str = "", name: str = "", parent_id: str = "/",
                     *, where_key: str = "", who: str = "",
                     **extra: Any) -> dict[str, Any]:
    if (bad := _extra(extra)) is not None:
        return bad
    gid, folder_name, parent = _qid(group_id), _name(name), _opaque(parent_id)
    if not gid:
        return _bad("群号得是正常的数字。")
    if not folder_name:
        return _bad("文件夹名字得是 1~255 字符、不带 / \\ 和控制字符的字符串。")
    if not parent:
        return _bad("父文件夹得是 1~1024 字符的字符串。")
    return _write("create_group_file_folder", {"group_id": gid, "name": folder_name,
                                              "parent_id": parent}, "建群文件文件夹")


@register(
    "qq_folder_rename",
    "改群文件文件夹的名字（危险、不可撤销；不自动重试）。",
    [
        Param("group_id", "string", "群号", required=True),
        Param("folder_id", "string", "文件夹编号", required=True),
        Param("new_folder_name", "string", "新名字（不带 / \\ 和控制字符，<=255）", required=True),
    ],
    scope="QQ",
    danger=True,
)
@_operation(denied=_outbound_denied, strict=True)
def qq_folder_rename(group_id: str = "", folder_id: str = "", new_folder_name: str = "",
                     *, where_key: str = "", who: str = "",
                     **extra: Any) -> dict[str, Any]:
    if (bad := _extra(extra)) is not None:
        return bad
    gid, fid, name = _qid(group_id), _opaque(folder_id), _name(new_folder_name)
    if not gid:
        return _bad("群号得是正常的数字。")
    if not fid:
        return _bad("folder_id 得是 1~1024 字符的字符串。")
    if not name:
        return _bad("新名字得是 1~255 字符、不带 / \\ 和控制字符的字符串。")
    return _write("rename_group_file_folder", {"group_id": gid, "folder_id": fid,
                                               "new_folder_name": name}, "改群文件文件夹名字")


@register(
    "qq_file_delete",
    "删掉一个群文件（危险、不可撤销；不自动重试）。",
    [
        Param("group_id", "string", "群号", required=True),
        Param("file_id", "string", "文件编号", required=True),
    ],
    scope="QQ",
    danger=True,
)
@_operation(denied=_outbound_denied, strict=True)
def qq_file_delete(group_id: str = "", file_id: str = "", *, where_key: str = "",
                   who: str = "", **extra: Any) -> dict[str, Any]:
    if (bad := _extra(extra)) is not None:
        return bad
    gid, fid = _qid(group_id), _opaque(file_id)
    if not gid:
        return _bad("群号得是正常的数字。")
    if not fid:
        return _bad("file_id 得是 1~1024 字符的字符串。")
    return _write("delete_group_file", {"group_id": gid, "file_id": fid}, "删群文件")


@register(
    "qq_folder_delete",
    "删掉一个群文件文件夹（危险、不可撤销；不自动重试）。",
    [
        Param("group_id", "string", "群号", required=True),
        Param("folder_id", "string", "文件夹编号", required=True),
    ],
    scope="QQ",
    danger=True,
)
@_operation(denied=_outbound_denied, strict=True)
def qq_folder_delete(group_id: str = "", folder_id: str = "", *, where_key: str = "",
                     who: str = "", **extra: Any) -> dict[str, Any]:
    if (bad := _extra(extra)) is not None:
        return bad
    gid, fid = _qid(group_id), _opaque(folder_id)
    if not gid:
        return _bad("群号得是正常的数字。")
    if not fid:
        return _bad("folder_id 得是 1~1024 字符的字符串。")
    return _write("delete_group_file_folder", {"group_id": gid, "folder_id": fid}, "删群文件文件夹")
