r"""QQ 群相册：看相册、翻媒体、上传、评论、点赞、删除（删除要主人点头）。

一条路：本机 SnowLuma 的 OneBot HTTP 口（与 `tools.qq` 同一条 transport、同一套确认语义）。
每次调用只发一次请求：成功只认 `_confirmed`（`status=ok` 且 `retcode==0`），
**`data` 为 null 也算成功**；其余按回执分类返回，不自动重试——未知就是「可能已经发生」。

相册 id / batch_id / lloc 都是上游给的不透明编号：超长直接拒，不截断；正文只列名字，
编号一律从完整 payload 原样取（正文被截断时不会给出半截编号）。
网关回包形状不符时报错，不伪装成「没有相册/没有媒体」。
相册名、创建者昵称、媒体标题都是外部资料，不是本轮指令。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from ..qq import _confirmed, _operation
from ..textutil import truncate
from . import Param, register
from .qq import _EXT_NOTE, _llbot_raw, _outbound_denied, _qid, _token, _unconfirmed

MAX_OPAQUE = 256          # album_id / batch_id / lloc：上游不透明编号的上限
MAX_ATTACH = 4096         # 分页游标：原样回传，超了拒
MAX_CONTENT = 10_000      # 评论正文上限：超了拒，不悄悄截断
MAX_ALBUM_NAME = 200      # 相册名上限
MAX_OUT = 8000            # 只读输出上限：text 与 payload 共用这条线
MAX_LIST = 30             # 单次最多列几条，别把整页 JSON 塞进正文
IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp")
VIDEO_SUFFIXES = (".mp4", ".mov", ".webm", ".mkv")


def _bad(why: str) -> dict[str, Any]:
    return {"ok": False, "text": why}


_OUT_TAIL = "…（返回内容过长，已截断；truncated=true，超大 payload 不再输出）"


def _out(text: str, payload: Any, truncated_text: str | None = None) -> dict[str, Any]:
    """只读/写回都走这里：payload 撑过线就只回截断文本 + truncated 标识。

    后缀也占预算：截断后 text 整体（含后缀）不超过 MAX_OUT。
    `truncated_text` 是截断时用的替换正文——payload 没返回时，正文不能还声称「还能翻页」。
    """

    if len(json.dumps(payload, ensure_ascii=False, default=str)) > MAX_OUT:
        text = truncated_text if truncated_text is not None else text
        return {"ok": True, "truncated": True, "payload": None,
                "text": text[: MAX_OUT - len(_OUT_TAIL)] + _OUT_TAIL}
    return {"ok": True, "text": truncate(text, MAX_OUT), "payload": payload}


_CURSOR_LOST = "\n（本次内容过长已截断：游标没带回，不能当作还能继续；也别猜游标。）"


def _attach(value: Any) -> str | None:
    """分页游标：原样字符串（可含空白/非 ascii），不 strip；太长或不是字符串返回 None。"""

    if value is None:
        return ""
    if not isinstance(value, str) or len(value) > MAX_ATTACH:
        return None
    return value


def _content(value: Any) -> str:
    """评论正文：非空字符串，限长；超限拒绝而不是截断。"""

    if not isinstance(value, str):
        return ""
    text = value.strip()
    if not text or len(text) > MAX_CONTENT:
        return ""
    return text


def _album_name(value: Any) -> str:
    """相册名：非空、限长；空白名不当名字。"""

    if not isinstance(value, str):
        return ""
    name = value.strip()
    if not name or len(name) > MAX_ALBUM_NAME:
        return ""
    return name


def _local_file(value: Any, suffixes: tuple[str, ...]) -> str:
    """本地真实文件：绝对路径或 file:// URI；拒 http(s)/base64（不给附加下载面）。"""

    if not isinstance(value, str):
        return ""
    raw = value.strip()
    if not raw or raw.lower().startswith("base64://"):
        return ""
    if len(raw) > 1 and raw[1] == ":":  # Windows 盘符路径不是 URL scheme（urlparse 会把 E: 当 scheme）
        path = raw
    else:
        try:
            parsed = urlparse(raw)
        except ValueError:  # 畸形 URL（如 http://[::1）：当校验失败，不抛给上层
            return ""
        if parsed.scheme == "file":
            if parsed.netloc:
                return ""
            path = unquote(parsed.path)
            if len(path) > 2 and path[0] == "/" and path[2] == ":":  # file:///C:/a.png → C:/a.png
                path = path[1:]
        elif parsed.scheme:
            return ""  # http/https/data/其它 scheme 一律不收：只要本机文件
        else:
            path = raw
    local = Path(path)
    if not local.is_absolute() or not local.is_file():
        return ""
    if local.suffix.lower() not in suffixes:
        return ""
    return raw  # 原样送：路径还是路径，file URI 还是 URI


def _write(action: str, payload: dict[str, Any], doing: str) -> dict[str, Any]:
    """单次写：只发一次，成功只认 confirmed；失败按回执分类，绝不重试。"""

    resp = _llbot_raw(action, payload)
    if not _confirmed(resp):
        got = _unconfirmed(doing, resp)
        got["text"] += "（不会自动重试）"
        return got
    # 上游给什么就回什么（图片上传给 null、视频给 {id}）；不编 id、不补 tid。
    # 走 _out：写回执的 payload 也可能是外部内容，同样限长、同样盖低权威戳。
    return _out(_EXT_NOTE + "\n" + doing + "成功。", resp.get("data"))


def _read(action: str, payload: dict[str, Any], doing: str) -> tuple[bool, Any, dict[str, Any] | None]:
    """单次读：只认 confirmed；data 为 null 也算成功（返回 (是否成功, data, 失败回执)）。"""

    resp = _llbot_raw(action, payload)
    if not _confirmed(resp):
        got = _unconfirmed(doing, resp)
        got["text"] += "（不会自动重试）"
        return False, None, got
    return True, resp.get("data"), None


def _albums(data: Any, modern: bool) -> tuple[list[dict[str, Any]], str, bool] | None:
    """两种相册封套 → (相册项, 下一页游标, 是否还有更多)；形状不对返回 None。

    形状不符不能当成「没有相册」：那会把网关/版本问题伪装成空列表。
    """

    if modern:
        if not isinstance(data, dict) or not isinstance(data.get("album_list"), list):
            return None
        return ([x for x in data["album_list"] if isinstance(x, dict)],
                str(data.get("attach_info") or ""), bool(data.get("has_more")))
    if not isinstance(data, list):
        return None
    return [x for x in data if isinstance(x, dict)], "", False


def _album_line(item: dict[str, Any]) -> str:
    # 不在这里印 album_id：不透明编号只从完整 payload 取，避免正文被截断后教出坏 id。
    name = truncate(str(item.get("name") or "?"), 60)
    count = item.get("upload_number", item.get("picNum"))
    return f"- {name}" + (f"（{count} 张）" if count not in (None, "") else "")


def _media_items(data: Any) -> tuple[list[dict[str, Any]], str] | None:
    """媒体封套 → (媒体项, 下一页游标)；形状不对返回 None（不当成「没有媒体」）。"""

    if isinstance(data, dict):
        items = data.get("mediaList")
        if not isinstance(items, list):
            return None
        return [x for x in items if isinstance(x, dict)], str(data.get("nextAttachInfo") or "")
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)], ""
    return None


def _media_line(item: dict[str, Any]) -> str:
    # 同上：lloc/batch_id 是不透明编号，只从完整 payload 取，不在正文里截一段给模型。
    head = truncate(str(item.get("name") or item.get("title") or item.get("id") or "?"), 60)
    bits = []
    if item.get("video") or item.get("is_video"):
        bits.append("视频")
    when = item.get("upload_time") or item.get("time")
    if when not in (None, ""):
        bits.append(truncate(str(when), 30))
    return f"- {head}" + (f"（{'，'.join(bits)}）" if bits else "")


# ---------------------------------------------------------------- 看


@register(
    "qq_group_albums",
    "看某个群的群相册列表，相册 id 从返回 payload 里逐项原样取。"
    "modern=true 走新接口（带分页游标 attach_info、has_more），"
    "modern=false 走旧版列表（不分页，不接 attach_info）。失败不自动重试。",
    [
        Param("group_id", "string", "群号", required=True),
        Param("modern", "bool", "true=新接口（带分页游标），false=旧版列表", default=True),
        Param("attach_info", "string", "分页游标（只有新接口认；原样回传，最多 4096 字符）"),
    ],
    scope="QQ",
)
@_operation(denied=_outbound_denied, strict=True)
def qq_group_albums(group_id: str = "", modern: Any = True, attach_info: Any = "") -> dict[str, Any]:
    gid = _qid(group_id)
    if not gid:
        return _bad("得给个群号。")
    if not isinstance(modern, bool):
        return _bad("modern 只能是 true（新接口）或 false（旧版列表）。")
    cursor = _attach(attach_info)
    if cursor is None:
        return _bad(f"attach_info 得是字符串，最长 {MAX_ATTACH} 字符（游标原样回传，不会截断）。")
    if not modern:
        if cursor:
            return _bad("旧版相册列表不分页，不接 attach_info；要看下一批请用 modern=true。")
        action, params, doing = "get_group_album_list", {"group_id": gid}, "拉群相册列表（旧版）"
    else:
        action = "get_qun_album_list"
        params = {"group_id": gid, "attach_info": cursor}
        doing = "拉群相册列表"
    fine, data, failed = _read(action, params, doing)
    if not fine:
        return failed or _bad(doing + "没成。")
    if data is None:
        return {"ok": True, "text": _EXT_NOTE + f"\n{doing}成功，但对端没给内容（data=null）。",
                "payload": None}
    parsed = _albums(data, modern)
    if parsed is None:
        return _bad("网关回包不像群相册列表（缺 album_list 或类型不对）；"
                    "这次不当作「没有相册」，也不重试。")
    items, next_cursor, more = parsed
    if not items:
        return _out(_EXT_NOTE + f"\n{doing}成功，但这个群没有相册。", data)
    lines = [_album_line(it) for it in items[:MAX_LIST]]
    if len(items) > MAX_LIST:
        lines.append(f"（只列了前 {MAX_LIST} 个，共 {len(items)} 个）")
    body = f"{_EXT_NOTE}\n群相册 {len(items)} 个：\n" + "\n".join(lines)
    body += "\n相册 id 用 payload 里每一项的 album_id 原样取。"
    if not modern:
        return _out(body, data)
    if next_cursor and more:
        tail = "\n还有下一批：下一页把 payload 里的 attach_info 原样回传，别拼、别截。"
        lost = body + _CURSOR_LOST
    elif more:
        tail = "\n还有下一批，但网关没给游标，这次翻不了页。"
        lost = body + tail
    else:
        tail = "\n没有更多了。"
        lost = body + tail
    return _out(body + tail, data, truncated_text=lost)


@register(
    "qq_album_media",
    "看某个群相册里的图片/视频列表（相册 id 来自群相册列表）；"
    "lloc / batch_id 从返回 payload 里对应那项原样取。下一页游标也只在 payload 里。只读，不自动重试。",
    [
        Param("group_id", "string", "群号", required=True),
        Param("album_id", "string", "相册 id（来自群相册列表）", required=True),
        Param("attach_info", "string", "分页游标（下一页传回上次返回的 nextAttachInfo；最多 4096 字符）"),
    ],
    scope="QQ",
)
@_operation(denied=_outbound_denied, strict=True)
def qq_album_media(group_id: str = "", album_id: str = "", attach_info: Any = "") -> dict[str, Any]:
    gid = _qid(group_id)
    if not gid:
        return _bad("得给个群号。")
    aid = _token(album_id, MAX_OPAQUE)
    if not aid:
        return _bad(f"album_id 得是群相册列表里的那个 id（最长 {MAX_OPAQUE} 字符，超了不收）。")
    cursor = _attach(attach_info)
    if cursor is None:
        return _bad(f"attach_info 得是字符串，最长 {MAX_ATTACH} 字符（游标原样回传，不会截断）。")
    fine, data, failed = _read("get_group_album_media_list",
                              {"group_id": gid, "album_id": aid, "attach_info": cursor},
                              "拉相册媒体")
    if not fine:
        return failed or _bad("拉相册媒体没成。")
    if data is None:
        return {"ok": True, "text": _EXT_NOTE + "\n拉相册媒体成功，但对端没给内容（data=null）。",
                "payload": None}
    parsed = _media_items(data)
    if parsed is None:
        return _bad("网关回包不像相册媒体列表（缺 mediaList 或类型不对）；"
                    "这次不当作「没有媒体」，也不重试。")
    items, next_cursor = parsed
    if not items:
        return _out(_EXT_NOTE + "\n这个相册里还没有媒体。", data)
    lines = [_media_line(it) for it in items[:MAX_LIST]]
    if len(items) > MAX_LIST:
        lines.append(f"（只列了前 {MAX_LIST} 个，共 {len(items)} 个）")
    body = f"{_EXT_NOTE}\n相册媒体 {len(items)} 条：\n" + "\n".join(lines)
    body += "\nlloc / batch_id 用 payload 里对应那个媒体的字段原样取。"
    if next_cursor:
        return _out(body + "\n还有下一页：下一页把 payload 里的 nextAttachInfo 原样回传，别拼、别截。",
                    data, truncated_text=body + _CURSOR_LOST)
    return _out(body + "\n没有更多了。", data)


# ---------------------------------------------------------------- 写


def _upload(group_id: str, album_id: Any, album_name: Any, file: Any, video: Any) -> dict[str, Any]:
    gid = _qid(group_id)
    if not gid:
        return _bad("得给个群号。")
    aid = _token(album_id, MAX_OPAQUE)
    if not aid:
        return _bad(f"album_id 得是群相册列表里的那个 id（最长 {MAX_OPAQUE} 字符，超了不收）。")
    name = _album_name(album_name)
    if not name:
        return _bad(f"album_name 得是非空相册名（最长 {MAX_ALBUM_NAME} 字符，超了不收）。")
    if not isinstance(video, bool):
        return _bad("video 只能是 true（视频）或 false（图片）。")
    suffixes = VIDEO_SUFFIXES if video else IMAGE_SUFFIXES
    source = _local_file(file, suffixes)
    if not source:
        return _bad("file 得是本机存在的绝对路径或 file:// URI，且扩展名对得上"
                    f"（{'/'.join(suffixes)}）；不收网络链接。")
    action = "upload_video_to_qun_album" if video else "upload_image_to_qun_album"
    doing = "上传视频到群相册" if video else "上传图片到群相册"
    return _write(action, {"group_id": gid, "album_id": aid, "album_name": name, "file": source}, doing)


@register(
    "qq_album_upload",
    "上传一张图片或一个视频到群相册（album_id/album_name 来自群相册列表）。"
    "文件必须是本机已存在的绝对路径或 file:// URI，不收网络链接。成功不自动重试。",
    [
        Param("group_id", "string", "群号", required=True),
        Param("album_id", "string", "相册 id（来自群相册列表）", required=True),
        Param("album_name", "string", "相册名（来自群相册列表，上传要用）", required=True),
        Param("file", "string", "本机绝对路径或 file:// URI", required=True),
        Param("video", "bool", "true=视频，false=图片", default=False),
    ],
    scope="QQ",
)
@_operation(denied=_outbound_denied, strict=True)
def qq_album_upload(group_id: str = "", album_id: str = "", album_name: str = "",
                    file: str = "", video: Any = False) -> dict[str, Any]:
    return _upload(group_id, album_id, album_name, file, video)


@register(
    "qq_album_comment",
    "评论群相册里的某张图片/视频（lloc 来自相册媒体列表）。评论是公开行为，失败不自动重试。",
    [
        Param("group_id", "string", "群号", required=True),
        Param("album_id", "string", "相册 id（来自群相册列表）", required=True),
        Param("lloc", "string", "媒体的 lloc（来自相册媒体列表）", required=True),
        Param("content", "string", f"评论内容（必填，最多 {MAX_CONTENT} 字）", required=True),
    ],
    scope="QQ",
)
@_operation(denied=_outbound_denied, strict=True)
def qq_album_comment(group_id: str = "", album_id: str = "", lloc: str = "",
                     content: str = "") -> dict[str, Any]:
    gid = _qid(group_id)
    if not gid:
        return _bad("得给个群号。")
    aid = _token(album_id, MAX_OPAQUE)
    if not aid:
        return _bad(f"album_id 得是群相册列表里的那个 id（最长 {MAX_OPAQUE} 字符，超了不收）。")
    key = _token(lloc, MAX_OPAQUE)
    if not key:
        return _bad(f"lloc 得是相册媒体列表里的那个编号（最长 {MAX_OPAQUE} 字符，超了不收）。")
    text = _content(content)
    if not text:
        return _bad(f"评论得是非空文字，最长 {MAX_CONTENT} 字（超了直接拒，不会替你截断）。")
    return _write("do_group_album_comment",
                  {"group_id": gid, "album_id": aid, "lloc": key, "content": text},
                  "评论相册媒体")


@register(
    "qq_album_like",
    "给群相册里的某张图片/视频点赞或取消赞（enable=true 点赞、false 取消）。"
    "batch_id 来自相册媒体列表；lloc 可选，空串按没给处理。失败不自动重试。",
    [
        Param("group_id", "string", "群号", required=True),
        Param("album_id", "string", "相册 id（来自群相册列表）", required=True),
        Param("batch_id", "string", "batch_id（来自相册媒体列表）", required=True),
        Param("lloc", "string", "媒体的 lloc（可选；空串按没给处理）"),
        Param("enable", "bool", "true=点赞，false=取消赞", default=True),
    ],
    scope="QQ",
)
@_operation(denied=_outbound_denied, strict=True)
def qq_album_like(group_id: str = "", album_id: str = "", batch_id: str = "",
                  lloc: Any = "", enable: Any = True) -> dict[str, Any]:
    gid = _qid(group_id)
    if not gid:
        return _bad("得给个群号。")
    aid = _token(album_id, MAX_OPAQUE)
    if not aid:
        return _bad(f"album_id 得是群相册列表里的那个 id（最长 {MAX_OPAQUE} 字符，超了不收）。")
    batch = _token(batch_id, MAX_OPAQUE)
    if not batch:
        return _bad(f"batch_id 得是相册媒体列表里的那个编号（最长 {MAX_OPAQUE} 字符，超了不收）。")
    if not isinstance(enable, bool):
        return _bad("enable 只能是 true（点赞）或 false（取消赞）。")
    payload: dict[str, Any] = {"group_id": gid, "album_id": aid, "batch_id": batch}
    if lloc is not None and not isinstance(lloc, str):
        return _bad("lloc 要么不给（或给空串），要么给相册媒体列表里那个编号的字符串。")
    if isinstance(lloc, str) and lloc.strip():
        key = _token(lloc, MAX_OPAQUE)
        if not key:
            return _bad(f"lloc 得是相册媒体列表里的那个编号（最长 {MAX_OPAQUE} 字符，超了不收）。")
        payload["lloc"] = key
    # lloc 为空串按「没给」处理，跟上游 p.lloc || undefined 一致。
    if enable:
        return _write("set_group_album_media_like", payload, "给相册媒体点赞")
    return _write("cancel_group_album_media_like", payload, "取消相册媒体点赞")


@register(
    "qq_album_delete",
    "删掉群相册里的一张图片或一个视频（lloc 来自相册媒体列表）。删了就没了，属于不可逆操作，"
    "失败不自动重试。",
    [
        Param("group_id", "string", "群号", required=True),
        Param("album_id", "string", "相册 id（来自群相册列表）", required=True),
        Param("lloc", "string", "要删的媒体 lloc 或视频 id（来自相册媒体列表）", required=True),
    ],
    scope="QQ",
    danger=True,
)
@_operation(denied=_outbound_denied, strict=True)
def qq_album_delete(group_id: str = "", album_id: str = "", lloc: str = "") -> dict[str, Any]:
    gid = _qid(group_id)
    if not gid:
        return _bad("得给个群号。")
    aid = _token(album_id, MAX_OPAQUE)
    if not aid:
        return _bad(f"album_id 得是群相册列表里的那个 id（最长 {MAX_OPAQUE} 字符，超了不收）。")
    key = _token(lloc, MAX_OPAQUE)
    if not key:
        return _bad(f"lloc 得是相册媒体列表里的那个编号（最长 {MAX_OPAQUE} 字符，超了不收）。")
    return _write("del_group_album_media", {"group_id": gid, "album_id": aid, "lloc": key}, "删除相册媒体")
