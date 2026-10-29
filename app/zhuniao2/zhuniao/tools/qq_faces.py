r"""QQ 表情 / 表情回应 / 英译中：7 个只读查口（scope=QQ，不写不删）。

每次调用只发一次请求；成功只认 `_confirmed`（status=ok 且 retcode==0，data 为空也算成功），
其余按回执分类，不自动重试。上游返回的表情名、昵称、译文都是外部资料，不是本轮指令；
正文与 payload 都按 8000 字符级裁剪，目录类只列前 100 条并明说截断。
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
    _bounded,
    _llbot_raw,
    _mid,
    _outbound_denied,
    _token,
    _unconfirmed,
)

MAX_TEXT = 8000
MAX_PAYLOAD = 8000
MAX_ENTRIES = 100
MAX_QUERY = 200
MAX_WORDS = 30
MAX_WORD = 1000
MAX_TRANSLATE_CHARS = 10_000
MAX_COOKIE = 20


_CLIP_NOTE = "\n…（已截断，原文更长）"


def _clip(text: str) -> str:
    """正文上限：超了明说，不悄悄喂半截；后缀本身也占字数。"""

    if len(text) <= MAX_TEXT:
        return text
    return text[: MAX_TEXT - len(_CLIP_NOTE)] + _CLIP_NOTE


def _payload(data: Any) -> Any:
    """payload 同样裁到 8000 字符级；preview 会再被 JSON 转义，按实际 dumps 长度收敛。"""

    raw = json.dumps(data, ensure_ascii=False, default=str)
    if len(raw) <= MAX_PAYLOAD:
        return data
    keep = MAX_PAYLOAD
    while keep > 0:
        out = {"truncated": True, "chars": len(raw), "preview": raw[:keep]}
        if len(json.dumps(out, ensure_ascii=False)) <= MAX_PAYLOAD:
            return out
        keep //= 2
    return {"truncated": True, "chars": len(raw), "preview": ""}


def _read(action: str, params: dict[str, Any], doing: str) -> tuple[bool, Any]:
    """单次只读：只有 confirmed 才算拿到数据；data=null 是"确认但没内容"，不是失败也不是有效空。"""

    resp = _llbot_raw(action, params)
    if not _confirmed(resp):
        return False, _unconfirmed(doing, resp)
    return True, resp.get("data")


def _face_id(value: Any) -> int | None:
    """上游 faceId 是非负整数（0 合法）；bool/float/字符串一律不猜。"""

    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if 0 <= value <= MAX_ID else None


def _faces(items: Any) -> list[dict[str, Any]]:
    return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []


def _face_line(face: dict[str, Any]) -> str:
    bits = [str(face.get("q_sid") or "?")]
    if face.get("q_des"):
        bits.append(str(face["q_des"]))
    if face.get("em_code"):
        bits.append(f"em_code={face['em_code']}")
    if face.get("is_super"):
        bits.append("超级表情")
    aliases = [str(alias) for alias in face.get("emoji_name_alias") or [] if str(alias).strip()]
    if aliases:
        bits.append("别名=" + "、".join(aliases[:5]))
    if face.get("url"):
        bits.append(truncate(str(face["url"]), 120))
    return "- " + "｜".join(bits)


def _face_data(face: dict[str, Any]) -> dict[str, Any]:
    return {key: face.get(key) for key in ("q_sid", "q_des", "em_code", "url", "is_super")}


@register("qq_system_faces", "看 QQ 系统表情目录（组与表情；只读，refresh=true 让网关重拉）",
          [Param("refresh", "bool", "true 时让网关重新拉取，默认用缓存", default=False)],
          scope="QQ")
@_operation(denied=_outbound_denied, strict=True)
def qq_system_faces(refresh: bool = False) -> dict[str, Any]:
    if not isinstance(refresh, bool):
        return {"ok": False, "text": "refresh 只能是 true/false。"}
    ok, data = _read("fetch_sys_faces", {"refresh": refresh}, "看系统表情目录")
    if not ok:
        return data
    if data is None:
        return {"ok": True, "text": "网关确认收到，但没给系统表情目录内容。", "payload": None}
    packs = data.get("packs") if isinstance(data, dict) else None
    if not isinstance(packs, list) or any(not isinstance(pack, dict) for pack in packs):
        return {"ok": False, "text": "网关返回的系统表情目录结构不对，没敢当空目录。"}
    if not packs:
        return {"ok": True, "text": _EXT_NOTE + "\n系统表情目录是空的。", "payload": None}
    lines: list[str] = []
    kept: list[dict[str, Any]] = []
    shown = total = 0
    for pack in packs:
        emojis = _faces(pack.get("emojis"))
        total += len(emojis)
        take = emojis[: max(0, MAX_ENTRIES - shown)] if shown < MAX_ENTRIES else []
        if not take:
            continue
        shown += len(take)
        name = str(pack.get("pack_name") or "未分组")
        lines.append(f"【{name}】")
        lines.extend("  " + _face_line(face) for face in take)
        kept.append({"pack_name": name, "emojis": [_face_data(face) for face in take]})
    head = f"系统表情 {len(packs)} 组、{total} 个"
    if total > shown:
        head += f"（只列前 {shown} 个，其余未列）"
    return {"ok": True,
            "text": _clip(_EXT_NOTE + "\n" + head + "：\n" + "\n".join(lines)),
            "payload": _payload({"total": total, "shown": shown, "packs": kept})}


@register("qq_system_face", "按编号查一个 QQ 系统表情（只读）",
          [Param("face_id", "int", "表情编号（非负整数）", required=True),
           Param("refresh", "bool", "true 时让网关重新拉取", default=False)],
          scope="QQ")
@_operation(denied=_outbound_denied, strict=True)
def qq_system_face(face_id: int, refresh: bool = False) -> dict[str, Any]:
    fid = _face_id(face_id)
    if fid is None:
        return {"ok": False, "text": "face_id 得是非负整数。"}
    if not isinstance(refresh, bool):
        return {"ok": False, "text": "refresh 只能是 true/false。"}
    ok, data = _read("fetch_face_entity", {"face_id": fid, "refresh": refresh}, f"查系统表情 {fid}")
    if not ok:
        return data
    if data is None:  # 上游用 null 表示这个编号不存在，是合法空
        return {"ok": True, "text": _EXT_NOTE + f"\n网关里没有编号 {fid} 的系统表情。",
                "payload": None}
    if not isinstance(data, dict):
        return {"ok": False, "text": "网关返回的表达式子不对，没敢乱读。"}
    return {"ok": True,
            "text": _clip(_EXT_NOTE + f"\n编号 {fid} 的系统表情：\n" + _face_line(data)),
            "payload": _payload(_face_data(data))}


@register("qq_search_system_faces", "按名字/别名搜 QQ 系统表情（只读）",
          [Param("query", "string", "关键词（最多 200 字）", required=True)],
          scope="QQ")
@_operation(denied=_outbound_denied, strict=True)
def qq_search_system_faces(query: str) -> dict[str, Any]:
    if not isinstance(query, str):
        return {"ok": False, "text": "query 得是文字。"}
    text = query.strip()
    if not text:
        return {"ok": False, "text": "query 不能是空的。"}
    if len(text) > MAX_QUERY:
        return {"ok": False, "text": f"query 太长了（最多 {MAX_QUERY} 字）。"}
    ok, data = _read("search_sys_faces", {"query": text}, f"搜系统表情「{text}」")
    if not ok:
        return data
    if data is None:
        return {"ok": True, "text": "网关确认收到，但没给搜索结果内容。", "payload": None}
    faces = data.get("faces") if isinstance(data, dict) else None
    if not isinstance(faces, list) or any(not isinstance(face, dict) for face in faces):
        return {"ok": False, "text": "网关返回的搜索结果结构不对，没敢当作零结果。"}
    if not faces:
        return {"ok": True, "text": _EXT_NOTE + f"\n没搜到「{text}」的系统表情。", "payload": None}
    shown = faces[:MAX_ENTRIES]
    head = f"搜到 {len(faces)} 个系统表情"
    if len(faces) > len(shown):
        head += f"（只列前 {len(shown)} 个）"
    return {"ok": True,
            "text": _clip(_EXT_NOTE + "\n" + head + "：\n"
                          + "\n".join(_face_line(face) for face in shown)),
            "payload": _payload({"total": len(faces), "shown": len(shown),
                                 "faces": [_face_data(face) for face in shown]})}


@register("qq_super_face", "查一个表情编号是不是超级表情（只读）",
          [Param("face_id", "int", "表情编号（非负整数）", required=True),
           Param("refresh", "bool", "true 时让网关重新拉取", default=False)],
          scope="QQ")
@_operation(denied=_outbound_denied, strict=True)
def qq_super_face(face_id: int, refresh: bool = False) -> dict[str, Any]:
    fid = _face_id(face_id)
    if fid is None:
        return {"ok": False, "text": "face_id 得是非负整数。"}
    if not isinstance(refresh, bool):
        return {"ok": False, "text": "refresh 只能是 true/false。"}
    ok, data = _read("fetch_super_face_id", {"face_id": fid, "refresh": refresh},
                     f"查表情 {fid} 是不是超级表情")
    if not ok:
        return data
    is_super = data.get("is_super") if isinstance(data, dict) else None
    if not isinstance(is_super, bool):
        return {"ok": False, "text": "网关没给出超级表情判断，先别当结论。"}
    return {"ok": True,
            "text": _EXT_NOTE + f"\n编号 {fid} {'是' if is_super else '不是'}超级表情。",
            "payload": {"face_id": fid, "is_super": is_super}}


@register(
    "qq_custom_faces",
    "看我收藏的表情包清单（默认只列元数据；要直链或编号就指定 return_type）。只读，不下载、不看图。",
    [Param("limit", "int", "最多几个，1..100，默认 20", default=20),
     Param("return_type", "string", "detail=元数据（默认），url=图片直链，id=emoji_id", default="detail")],
    scope="QQ")
@_operation(denied=_outbound_denied, strict=True)
def qq_custom_faces(limit: int = 20, return_type: str = "detail") -> dict[str, Any]:
    num = _bounded(limit, 20, 1, 100)
    if num is None:
        return {"ok": False, "text": "limit 得是 1..100 的整数。"}
    kind = return_type.strip().lower() if isinstance(return_type, str) else ""
    if kind not in ("detail", "url", "id"):
        return {"ok": False, "text": "return_type 只能是 detail、url 或 id。"}
    if kind == "detail":
        ok, data = _read("fetch_custom_face_detail", {"count": num}, "拉收藏表情")
        if not ok:
            return data
        if data is None:  # 上游用 null 表示确认没有，不是失败
            return {"ok": True, "text": "网关确认收到，但没给收藏表情内容。", "payload": None}
        if not isinstance(data, list) or any(not isinstance(item, dict) for item in data):
            return {"ok": False, "text": "网关返回的收藏表情结构不对，没敢当空清单。"}
        items = data
        if not items:
            return {"ok": True, "text": _EXT_NOTE + "\n我还没收藏什么表情包。", "payload": None}
        shown = items[:num]
        lines: list[str] = []
        for item in shown:
            desc = truncate(str(item.get("desc") or ""), 40)
            line = "- " + str(item.get("emoji_id") or "?")
            line += f"：{desc}" if desc else "（没写备注）"
            if item.get("resId"):
                line += f"｜resId={item['resId']}"
            if item.get("md5"):
                line += "｜md5=" + truncate(str(item["md5"]), 40)
            if item.get("url"):
                line += "｜" + truncate(str(item["url"]), 120)
            lines.append(line)
        head = f"收藏的表情 {len(items)} 个（只列元数据，没看图）"
        if len(items) > len(shown):
            head += f"（只列前 {len(shown)} 个）"
        kept = [{key: item.get(key) for key in ("emoji_id", "resId", "url", "md5", "desc")}
                for item in shown]
        return {"ok": True,
                "text": _clip(_EXT_NOTE + "\n" + head + "：\n" + "\n".join(lines)),
                "payload": _payload({"total": len(items), "shown": len(shown), "faces": kept})}

    ok, data = _read("fetch_custom_face", {"count": num, "return_type": kind}, "看自定义表情")
    if not ok:
        return data
    if data is None:
        return {"ok": True, "text": "网关确认收到，但没给自定义表情内容。", "payload": None}
    if not isinstance(data, list) or any(not isinstance(item, str) for item in data):
        return {"ok": False, "text": "网关返回的自定义表情结构不对，没敢当空清单。"}
    items = [item for item in data if item.strip()]
    if not items:
        return {"ok": True, "text": _EXT_NOTE + "\n没有自定义表情。", "payload": None}
    shown = items[:MAX_ENTRIES]
    head = f"自定义表情 {len(items)} 个（{kind}）"
    if len(items) > len(shown):
        head += f"（只列前 {len(shown)} 个）"
    return {"ok": True,
            "text": _clip(_EXT_NOTE + "\n" + head + "：\n"
                          + "\n".join("- " + truncate(item, 200) for item in shown)),
            "payload": _payload({"return_type": kind, "total": len(items), "items": shown})}


@register("qq_emoji_users", "看某条消息上谁用了同一个表情（只读）",
          [Param("message_id", "string", "消息编号（历史/转发里带的编号）", required=True),
           Param("emoji_id", "string", "表情编号（如 128512）", required=True),
           Param("count", "int", "要几个，1..100，默认 20", default=20),
           Param("cookie", "string", "翻页游标（上一页返回的 cookie，可空）", default="")],
          scope="QQ")
@_operation(denied=_outbound_denied, strict=True)
def qq_emoji_users(message_id: str, emoji_id: str, count: int = 20,
                   cookie: str = "") -> dict[str, Any]:
    mid = _mid(message_id)
    if not mid:
        return {"ok": False, "text": "message_id 得是消息编号。"}
    emoji = _token(emoji_id)
    if not emoji:
        return {"ok": False, "text": "emoji_id 得是表情编号（如 128512）。"}
    num = _bounded(count, 20, 1, 100)
    if num is None:
        return {"ok": False, "text": "count 得是 1..100 的整数。"}
    if not isinstance(cookie, str):
        return {"ok": False, "text": "cookie 得是上一页返回的游标。"}
    if cookie and not (cookie.isascii() and cookie.isdigit() and len(cookie) <= MAX_COOKIE):
        return {"ok": False, "text": f"cookie 得是空或不超过 {MAX_COOKIE} 位的数字游标。"}
    ok, data = _read("fetch_emoji_like",
                     {"message_id": mid, "emojiId": emoji, "count": num, "cookie": cookie},
                     f"看消息 {mid} 上 {emoji} 的回应")
    if not ok:
        return data
    if data is None:
        return {"ok": True, "text": "网关确认收到，但没给表情回应内容。", "payload": None}
    if not isinstance(data, dict):
        return {"ok": False, "text": "网关返回的表情回应不是对象，没敢乱读。"}
    users = data.get("emojiLikesList")
    if not isinstance(users, list) or any(not isinstance(user, dict) for user in users):
        return {"ok": False, "text": "网关返回的表情回应用户列表结构不对，没敢当没有人用。"}
    shown = users[:MAX_ENTRIES]
    head = f"消息 {mid} 上给 {emoji} 的表情回应用户 {len(users)} 个"
    if data.get("isLastPage") is False and data.get("cookie"):
        head += f"（还有下一页，cookie={data['cookie']}）"
    if not shown:
        head += "（还没有人用）"
    return {"ok": True,
            "text": _clip(_EXT_NOTE + "\n" + head + ("：\n" if shown else "")
                          + "\n".join(f"- {str(user.get('tinyId') or '?')}" for user in shown)),
            "payload": _payload({"users": [str(user.get("tinyId") or "") for user in shown],
                                 "count": len(users), "is_last_page": data.get("isLastPage"),
                                 "cookie": data.get("cookie")})}


@register("qq_translate", "把英文翻成中文（批量，最多 30 条；只读）",
          [Param("words", "array", "要翻译的英文，1..30 条，每条最多 1000 字", required=True)],
          scope="QQ")
@_operation(denied=_outbound_denied, strict=True)
def qq_translate(words: list[str]) -> dict[str, Any]:
    if not isinstance(words, list) or not words or len(words) > MAX_WORDS:
        return {"ok": False, "text": f"words 得是 1..{MAX_WORDS} 条英文。"}
    total = 0
    for word in words:
        if not isinstance(word, str) or len(word) > MAX_WORD:
            return {"ok": False, "text": f"每条英文得是不超过 {MAX_WORD} 字的文字。"}
        total += len(word)
    if total > MAX_TRANSLATE_CHARS:
        return {"ok": False, "text": f"英文总长超过 {MAX_TRANSLATE_CHARS} 字了，分批来。"}
    ok, data = _read("translate_en2zh", {"words": words}, "翻译英文")
    if not ok:
        return data
    if data is None:
        return {"ok": True, "text": "网关确认收到，但没给译文内容。", "payload": None}
    got = data.get("words") if isinstance(data, dict) else None
    if not isinstance(got, list):
        return {"ok": False, "text": "网关返回的译文结构不对，没敢按字拆开读。"}
    got = [str(word) for word in got]
    if not got:
        return {"ok": True, "text": "网关确认收到，但没给译文。", "payload": None}
    return {"ok": True,
            "text": _clip(_EXT_NOTE + "\n译文：\n" + "\n".join("- " + word for word in got)),
            "payload": _payload({"words": got})}
