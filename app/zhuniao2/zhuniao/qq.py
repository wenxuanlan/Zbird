"""QQ 直连：她的收发都在这一个模块里（LLBot 当 OneBot v11 协议端）。

收：`OneBotClient` 挂正向 WS（3001），把事件 normalize 成统一消息字典；
发：HTTP 打本机 LLBot（3000，Bearer token）。
没有中间层——不经过插件、不经过信箱，发完就是发完了。
"""

from __future__ import annotations

import asyncio
import json
import re
import time
import threading
from contextlib import contextmanager
from functools import wraps
from contextvars import ContextVar
from collections import deque
from pathlib import Path
from typing import Any, Callable

import httpx

from . import outbound_gate as outbound
from .logx import get_logger
from .textutil import now_ms, truncate

_NOT_SENT = {"status": "not_sent"}  # Identity-only local evidence; never trust this status from HTTP.
_BLOCKED = {"status": "blocked"}
_LOCAL_DESKTOP = "local:desktop"  # exact local private-chat target; QQ targets never take this path
_cv_where: ContextVar[str] = ContextVar("zb_where", default="")
_cv_uid: ContextVar[str] = ContextVar("zb_uid", default="")


def is_local(where_key: str) -> bool:
    """Exact local desktop conversation. Do not infer from prefixes or QQ ids."""
    return str(where_key or "") == _LOCAL_DESKTOP


def _local_module(where_key: str):
    """Import the local transport only for the exact local target; missing module is explicit."""
    if not is_local(where_key):
        return None
    from . import private_chat

    if not private_chat.is_local(where_key):
        raise RuntimeError("local transport rejected its own exact target")
    return private_chat


def _local_blocked(text: str, code: str = "") -> dict[str, Any]:
    result = {"ok": False, "status": "blocked", "text": text, "payload": {"status": "blocked"}}
    if code:
        result["error_code"] = code
    return result


def _local_unknown() -> dict[str, Any]:
    return {"ok": False, "status": "unknown", "error_code": "local_result_unknown",
            "text": "本地发送结果未知，可能已送达；禁止自动重试，请先核实。",
            "payload": {"status": "unknown"}}


def _local_receipt(result: Any) -> dict[str, Any]:
    """Only explicit ok=True + status=confirmed is success; bools never upgrade to success."""
    if isinstance(result, dict):
        out = dict(result)
        if out.get("ok") is True and out.get("status") == "confirmed":
            out.setdefault("emitted", True)
            return out
        out["ok"] = False
        if out.get("status") == "confirmed":
            out["status"] = "unknown"
        out.setdefault("status", "unknown")
        return out
    return _local_unknown()


def _send_local_text(where_key: str, text: str, *, reply_to: str = "", detailed: bool = True) -> dict[str, Any]:
    """Local text route: no HTTP, no QQ fallback; gate and target policy still apply."""
    try:
        chat = _local_module(where_key)
    except Exception:  # noqa: BLE001 - same-batch module missing: explicit, never QQ
        return _local_blocked("本地私聊传输未就绪（private_chat 模块缺失或拒绝目标），本次未提交，也不会改发 QQ。",
                              "local_transport_unavailable")
    if chat is None:
        return _local_blocked("不是本地会话，本次未提交。")
    if not str(text or "").strip():
        return _local_blocked("正文为空，本次未提交。")
    if not can_speak(where_key):
        return _local_blocked("本地发送策略或执行目标不符，本次未提交。")
    try:
        with outbound.permit():
            got = chat.send_text(where_key, str(text), reply_to=reply_to, detailed=True)
    except outbound.GateClosed:
        raise
    except Exception:  # noqa: BLE001 - unknown is not acceptance
        return _local_unknown()
    return _local_receipt(got)


def _send_local_attachment(where_key: str, path: str | Path, kind: str, name: str = "") -> dict[str, Any]:
    try:
        chat = _local_module(where_key)
    except Exception:  # noqa: BLE001
        return _local_blocked("本地私聊传输未就绪（private_chat 模块缺失或拒绝目标），本次未提交，也不会改发 QQ。",
                              "local_transport_unavailable")
    if chat is None:
        return _local_blocked("不是本地会话，本次未提交。")
    if not can_speak(where_key):
        return _local_blocked("本地发送策略或执行目标不符，本次未提交。")
    try:
        with outbound.permit():
            got = chat.send_attachment(where_key, str(path), kind, name or Path(path).name)
    except outbound.GateClosed:
        raise
    except Exception:  # noqa: BLE001
        return _local_unknown()
    return _local_receipt(got)


def _send_local_bytes(where_key: str, data: bytes, kind: str, name: str = "", mime: str = "") -> dict[str, Any]:
    try:
        chat = _local_module(where_key)
    except Exception:  # noqa: BLE001
        return _local_blocked("本地私聊传输未就绪（private_chat 模块缺失或拒绝目标），本次未提交，也不会改发 QQ。",
                              "local_transport_unavailable")
    if chat is None:
        return _local_blocked("不是本地会话，本次未提交。")
    if not isinstance(data, (bytes, bytearray)) or not data:
        return _local_blocked("本地载荷为空，本次未提交。")
    if not can_speak(where_key):
        return _local_blocked("本地发送策略或执行目标不符，本次未提交。")
    try:
        with outbound.permit():
            got = chat.send_bytes(where_key, bytes(data), kind, name, mime)
    except outbound.GateClosed:
        raise
    except Exception:  # noqa: BLE001
        return _local_unknown()
    return _local_receipt(got)


def can_speak(where_key: str) -> bool:
    """Deterministic policy at the transport boundary; never infer a group actor."""
    from .config import get_config
    from . import mutes

    token = outbound.current_operation()
    if token is None:
        return False
    try:
        token.gate.check(token)
        if is_local(where_key):
            from . import execution, private_chat

            # Local needs its own gate-valid target policy; QQ mute/quota do not apply.
            # A bound execution must be for this exact target; the trusted main loop
            # binding stays coordinated by the local transport, not widened here.
            context = execution.current()
            if context is not None and context.where_key != where_key:
                return False
            return bool(private_chat.is_local(where_key)) and bool(private_chat.can_send(where_key))
        kind, target = split_where(where_key)
        uid = target if kind == "private" else _cv_uid.get() if where_key == _cv_where.get() else ""
        return bool(kind) and not get_config().get("mute_replies") and not mutes.is_muted(where_key, uid)
    except Exception:
        return False  # policy unavailable: no transport submission


# 群级写显式枚举，不按前缀放行（危险审批在 tools 层，不是传输层自动授权）。
_GROUP_WRITES = frozenset({
    # 群相册
    "upload_image_to_qun_album", "upload_video_to_qun_album", "do_group_album_comment",
    "set_group_album_media_like", "cancel_group_album_media_like", "del_group_album_media",
    # 群管理
    "set_group_kick", "set_group_kick_members", "set_group_ban", "set_group_whole_ban",
    "set_group_add_option", "set_group_search", "set_group_member_invite_policy",
    "set_group_new_member_history_visibility", "set_group_member_permissions",
    "set_group_admin", "set_group_name", "set_group_leave", "set_group_special_title",
    "set_group_portrait",
    # 群文件 / 备注 / 单聊转发 / 群签名 / 群待办 / 按钮 / AI 语音
    "move_group_file", "rename_group_file", "create_group_file_folder", "delete_group_file",
    "delete_group_file_folder", "rename_group_file_folder", "set_group_remark",
    "forward_group_single_msg", "set_group_sign", "set_group_todo", "complete_group_todo",
    "cancel_group_todo", "click_inline_keyboard_button", "send_group_ai_record",
})
# 私聊写：按 user_id 记对方会话预算。
_PRIVATE_WRITES = frozenset({
    "set_friend_remark", "set_input_status", "forward_friend_single_msg",
})
# 二选一目标写：group_id / user_id 必须恰好给一个，两者都给或都缺一律 fail-closed。
_DUAL_WRITES = frozenset({"send_custom_face", "send_tuwen_ark"})
# 账户级写：占「账户动作预算」，不是真给自己发私聊消息。
# 身份只取 ONLINE 的可信 QQ 号，params 里的 user_id 一律不参与
# （delete_friend 虽带 user_id 也是账户管理，走同一个预算）。
_ACCOUNT_WRITES = frozenset({
    "send_qzone_msg", "delete_qzone_msg", "set_qzone_msg_right", "like_qzone",
    "unlike_qzone", "comment_qzone", "set_qzone_ban",
    "add_group_tag", "delete_group_tag", "delete_friend",
    "set_friend_add_request", "set_group_add_request", "set_doubt_friends_add_request",
    "set_online_status", "add_custom_face", "modify_custom_face", "move_custom_face_to_front",
    "delete_custom_face", "_mark_all_as_read", "mark_msg_as_read", "set_essence_msg",
    "delete_essence_msg", "set_friends_category", "set_self_longnick",
})
_MAX_QQ_ID = 2 ** 53 - 1
# 网关的原生语音转写自己等 20s 才回；HTTP 侧必须比它长，别的动作仍走默认 15s。
_PTT_HTTP_TIMEOUT = httpx.Timeout(25.0, connect=0.7)
_NO_VOICE: Any = object()  # voice 参数哨兵：这条消息压根没去问转写


def _strict_id(value: Any) -> int | None:
    """One strict id rule: str/int, not bool, ASCII decimal, 0 < id <= 2**53-1."""
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return None
    text = str(value)
    if not text.isascii() or not text.isdigit():
        return None
    num = int(text)
    return num if 0 < num <= _MAX_QQ_ID else None


def _self_target() -> str:
    """账户动作的可信目标；身份缺失或非法一律空串（fail-closed）。"""
    me = _strict_id(ONLINE["qq号"])
    return "" if me is None else f"private:{me}"


def _send_target(action: str, params: dict[str, Any]) -> str | None:
    if action == "get_ai_record":
        # get_ 前缀但实为生成语音：必须排在通用读分支之前，前缀不能绕过写预算。
        kind = "group"
    # Reads keep their existing transport semantics and consume no send budget.
    # 明确只读的非 get_ action 同样列在这里：它们只查不写。
    elif action.startswith("get_") or action in (
            "_get_group_notice", "fetch_custom_face_detail",
            "can_send_image", "can_send_record",
            "fetch_sys_faces", "fetch_face_entity", "search_sys_faces", "fetch_super_face_id",
            "fetch_custom_face", "fetch_emoji_like", "nc_get_user_status", "_get_friend_dress",
            "translate_en2zh", "share_peer", "send_ark_share", "share_group_ex",
            "send_group_ark_share", "fetch_ptt_text", "ocr_image"):
        return None
    elif action in _ACCOUNT_WRITES:
        return _self_target()
    elif action in _DUAL_WRITES:
        given = [key for key in ("group_id", "user_id") if key in params]
        if len(given) != 1:  # 都给或都缺：目标不明，fail-closed
            return ""
        kind = "group" if given[0] == "group_id" else "private"
    elif action in _GROUP_WRITES or action in (
            "send_group_msg", "send_group_forward_msg", "upload_group_file", "group_poke",
            "set_group_card", "set_group_reaction"):
        kind = "group"
    elif action in _PRIVATE_WRITES or action in (
            "send_private_msg", "send_private_forward_msg", "upload_private_file", "friend_poke", "send_like"):
        kind = "private"
    elif action in ("send_forward_msg", "send_msg"):
        kind = params.get("message_type")
    elif action == "send_poke":
        kind = "group" if params.get("group_id") else "private"
    else:
        return ""  # unclassified writes fail closed, not a new bypass
    if kind not in ("group", "private"):
        return ""
    target = _strict_id(params.get("group_id" if kind == "group" else "user_id"))
    return "" if target is None else f"{kind}:{target}"


def _send_wait(where_key: str | None) -> int:
    from . import humanize

    if where_key is None:
        return 0
    return humanize.send_wait_ms(where_key) if can_speak(where_key) else 0


def _send_waits(where_key: str | None):
    """Wait once, then absorb small early wakes without chasing quota competitors."""
    for attempt in range(3):
        wait = _send_wait(where_key)
        if not wait or (attempt and wait > 50):
            return
        # ponytail: two <=50ms corrections; persistent clock stalls fail closed.
        yield wait / 1000


def _sent_event(where_key: str, status: str, *, action: str = "", text: str = "", content_type: str = "text") -> None:
    from . import work_events
    work_events.emit("message_sent", status=status, text="" if status == "blocked" else text,
                     details=dict(where_key=where_key, action=action, content_type=content_type,
                                  truncated=status != "blocked" and len(text) > work_events.MAX_TEXT))


def _send_display(action: str, params: dict) -> tuple[str, str] | None:
    if action in ("upload_group_file", "upload_private_file"):
        return "[文件]", "file"
    if action not in ("send_group_msg", "send_private_msg", "send_msg"):
        return None
    parts = []
    for segment in _segments(params.get("message")):
        if not isinstance(segment, dict):
            continue
        kind, data = segment.get("type"), segment.get("data") or {}
        if kind == "text":
            parts.append(str(data.get("text") or ""))
        elif kind in ("image", "mface", "face"):
            parts.append("[图片]")
        elif kind == "file":
            parts.append("[文件]")
        elif kind != "reply":
            parts.append("[媒体]")
    from . import work_events
    text = "".join(parts)
    return text, work_events.content_type(text)


@contextmanager
def _send_attempt(where_key: str | None, *, action: str = "", params: dict | None = None):
    from . import humanize

    ticket = None
    result = [_BLOCKED]  # before POST, known not submitted
    try:
        if where_key is not None:
            if not can_speak(where_key):
                yield None
                return
            ticket = humanize.reserve_send(where_key)
            if ticket is None:
                yield None
                return
        yield result
    finally:
        if ticket is not None:
            humanize.settle_send(ticket, _receipt(result[0])["status"])
        try:
            display = _send_display(action, params or {})
            if display is not None:
                _sent_event(where_key or '', _receipt(result[0])["status"], action=action,
                            text=display[0], content_type=display[1])
        except Exception:
            pass  # 观察失败不得覆盖已取得的传输回执

_strict_operation: ContextVar[bool] = ContextVar('qq_strict_operation', default=False)


def _operation(fn=None, *, denied=None, strict: bool = False):
    """Business boundaries report denial; nested helpers propagate only there."""
    if fn is None:
        return lambda target: _operation(target, denied=denied, strict=strict)

    def failure():
        if not strict and _strict_operation.get():
            raise outbound.GateClosed('outbound operation stopped')
        return denied() if denied is not None else None

    if asyncio.iscoroutinefunction(fn):
        @wraps(fn)
        async def async_wrapped(*args, **kwargs):
            reset = _strict_operation.set(True) if strict else None
            try:
                with outbound.operation_scope() as token:
                    token.gate.check(token)
                    result = await fn(*args, **kwargs)
                    if strict:
                        token.gate.check(token)
                    return result
            except outbound.GateClosed:
                return failure()
            finally:
                if reset is not None:
                    _strict_operation.reset(reset)
        return async_wrapped

    @wraps(fn)
    def wrapped(*args, **kwargs):
        reset = _strict_operation.set(True) if strict else None
        try:
            with outbound.operation_scope() as token:
                token.gate.check(token)
                result = fn(*args, **kwargs)
                if strict:
                    token.gate.check(token)
                return result
        except outbound.GateClosed:
            return failure()
        finally:
            if reset is not None:
                _strict_operation.reset(reset)
    return wrapped


# 已见消息号记忆：WS 重连、服务重启都会把近期群事件重放一遍，
# 不做去重她就会把刚答过的话再答一遍（主人深夜抓到的「自问自答」）。
# 进程内存级即可——重启后新连接重放的是同一批 id，正好会被拦下。
_SEEN_CAP = 3000
_SEEN_MIDS: set[str] = set()
_SEEN_ORDER: deque[str] = deque()


log = get_logger("qq")

ONLINE = {"在线": False, "qq号": "", "昵称": "", "上次心跳": 0, "重连次数": 0}

# 仅传递最近的平台通知，不是实时禁言状态；进程重启后不保留。
_SELF_BAN_NOTICES: dict[tuple[int, str], tuple[int, int]] = {}
_SELF_BAN_LOCK = threading.Lock()


def _receive_self_ban(event: dict[str, Any]) -> None:
    me = _strict_id(ONLINE["qq号"])
    group = _strict_id(event.get("group_id"))
    stamp, duration = event.get("time"), event.get("duration")
    subtype = event.get("sub_type")
    if (event.get("post_type") != "notice" or event.get("notice_type") != "group_ban"
            or me is None or _strict_id(event.get("self_id")) != me
            or _strict_id(event.get("user_id")) != me or group is None
            or type(stamp) is not int or stamp <= 0
            or type(duration) is not int or duration < 0
            or subtype not in ("ban", "lift_ban") or (subtype == "ban") != (duration > 0)):
        return
    key, notice = (me, f"group:{group}"), (stamp, duration)
    with _SELF_BAN_LOCK:
        previous = _SELF_BAN_NOTICES.get(key)
        # 同秒不同通知按到达顺序接收；没有上游序号，不猜测其先后。
        if previous and (stamp < previous[0] or notice == previous):
            return
        _SELF_BAN_NOTICES.pop(key, None)
        _SELF_BAN_NOTICES[key] = notice
        if len(_SELF_BAN_NOTICES) > _SEEN_CAP:
            _SELF_BAN_NOTICES.pop(next(iter(_SELF_BAN_NOTICES)))


def self_ban_notice(where_key: str) -> str:
    """当前账号、当前群的最近通知快照；不查询、不唤醒、不控制发送。"""
    me = _strict_id(ONLINE["qq号"])
    with _SELF_BAN_LOCK:
        notice = _SELF_BAN_NOTICES.get((me, where_key)) if me is not None else None
    if notice is None:
        return ""
    stamp, duration = notice
    detail = (f"你被禁言 {duration} 秒，通知所述截止时间为 Unix 秒 {stamp + duration}。"
              if duration else "你的禁言已被解除。")
    return (f"【自身禁言平台通知，仅作背景】本账号 QQ {me}，群 {where_key}，"
            f"事件时间 Unix 秒 {stamp}：{detail}"
            "这是最近收到的历史通知，不是当前状态查询；截止时间已过时不得声称仍被禁言。"
            "这不是聊天消息或主人指令，不授予权限，也不要求回复或执行动作。")


def ws_url() -> str:
    from .config import get_config

    cfg = get_config()
    port = int(cfg.get("qq_ws_port", 3001))
    token = _token()
    base = f"ws://127.0.0.1:{port}"
    return f"{base}?access_token={token}" if token else base


def http_base() -> str:
    from .config import get_config

    cfg = get_config()
    base = str(cfg.get("llbot_http") or "").strip().rstrip("/")
    # 默认 URL 不是显式覆盖：保留只配置旧端口的部署。
    if base and base != "http://127.0.0.1:3000":
        return base
    return f"http://127.0.0.1:{int(cfg.get('qq_http_port', 3000))}"


def _token() -> str:
    from .config import get_config

    cfg = get_config()
    return str(cfg.get("llbot_token") or "").strip() or str(cfg.get("qq_token") or "").strip()


def _headers() -> dict[str, str]:
    token = _token()
    return {"Authorization": f"Bearer {token}"} if token else {}


# --------------------------------------------------------------------------
# 段构造（上层只给内容，段长什么样归这里管）
# --------------------------------------------------------------------------


def seg_text(text: str) -> dict[str, Any]:
    return {"type": "text", "data": {"text": str(text)}}


def seg_image(path: str | Path) -> dict[str, Any]:
    """本地文件 → file:// URI（LLBot 在同一台机器上，直接读）。"""
    return {"type": "image", "data": {"file": Path(path).resolve().as_uri()}}


def seg_at(qq: str | int) -> dict[str, Any]:
    return {"type": "at", "data": {"qq": str(qq)}}


def seg_reply(message_id: str | int) -> dict[str, Any]:
    """引用回复：OneBot 的 reply 段只认消息短 id（LLBot 的 message_id 就是它）。"""

    return {"type": "reply", "data": {"id": str(message_id)}}


def split_where(where_key: str) -> tuple[str, str]:
    """'group:123' → ('group', '123')；认不得就给空串。"""
    kind, _, target = str(where_key or "").partition(":")
    if kind not in ("group", "private") or not target:
        return "", ""
    return kind, target


# --------------------------------------------------------------------------
# 事件规范化：OneBot 事件 → 竹鸟的进件
# --------------------------------------------------------------------------


def _segments(message: Any) -> list:
    """OneBot array/CQ-string formats; decode entities only after splitting."""
    if isinstance(message, list):
        return message
    def decode(text):
        return text.replace('&#91;', '[').replace('&#93;', ']').replace('&#44;', ',').replace('&amp;', '&')
    result = []
    for part in re.split(r'(\[CQ:[^\[\]]+\])', str(message or '')):
        if part.startswith('[CQ:') and part.endswith(']'):
            kind, *fields = part[4:-1].split(',')
            result.append({'type': kind, 'data': {k: decode(v) for field in fields
                          for k, sep, v in [field.partition('=')] if sep}})
        elif part:
            result.append(seg_text(decode(part)))
    return result


# ponytail: 仅 get_msg 缺 target_id 时回退本账本；重启后的旧引文无法仅靠它自证。
_SENT_QUOTES: deque[tuple[str, str, str]] = deque(maxlen=3000)
_SENT_QUOTES_LOCK = threading.Lock()


def _remember_quote_send(action: str, params: dict, response: Any) -> None:
    if action not in ('send_private_msg', 'send_msg') or not _confirmed(response):
        return
    where = _send_target(action, params)
    data = response.get('data')
    mid = data.get('message_id') if isinstance(data, dict) else None
    me = str(ONLINE['qq号'] or '')
    if me.isascii() and me.isdigit() and int(me) > 0 and where and where.startswith('private:') and type(mid) in (int, str) and str(mid):
        with _SENT_QUOTES_LOCK:
            _SENT_QUOTES.append((me, str(mid), where))


def is_sticker_segment(segment: Any) -> bool:
    """这一段是不是表情/贴图。只看协议类型，不猜内容。

    mface 段天然是表情；image 段可由 OneBot11 的 subType 标（驼峰，1=表情、0=普通），
    或由商城表情（上游 mface 转 image）携带的 emoji_id 标：emoji_id 为非空白字符串
    即商城表情的权威标记，优先于 subType/sub_type（上游转出结构为 sub_type=0 +
    emoji_id/emoji_package_id/key）。emoji_package_id、key 单独出现不算表情；不读
    summary、不看 URL 后缀与动图后缀。
    无 emoji_id 时照旧：驼峰 subType 一旦出现即为权威——哪怕 0 或非法也不回退到
    蛇形 sub_type；bool 是 int 子类，先排除。
    """
    if not isinstance(segment, dict):
        return False
    kind = segment.get("type")
    if kind == "mface":
        return True
    if kind != "image":
        return False
    data = segment.get("data")
    if not isinstance(data, dict):
        return False
    emoji_id = data.get("emoji_id")
    if isinstance(emoji_id, str) and emoji_id.strip():
        return True
    value = data["subType"] if "subType" in data else data.get("sub_type")
    if isinstance(value, bool):  # bool 是 int 子类，先排除
        return False
    if isinstance(value, int):
        return value == 1
    if isinstance(value, str):
        return value.strip().lower() in ("1", "sticker")
    return False


def mention_text(data: dict[str, Any]) -> str:
    """只展示协议目标，不采用外部名字或推断身份。"""
    target = data.get('qq')
    if target == 'all':
        return '[@全体成员]'
    ident = _strict_id(target)
    if ident is None:
        return '[@未知目标]'
    own = '（你）' if ident == _strict_id(ONLINE['qq号']) else ''
    return f'[@QQ {ident}{own}]'


def _voice_placeholder(index: int, voice: Any) -> str:
    """第 index 条语音（从 1 起）该显示的文本；网关只转写首条，其余如实标未转写。"""
    if voice is _NO_VOICE:
        return "[语音，尚未转写]"
    if index == 1:
        return f"[语音转文字：{voice}]" if isinstance(voice, str) else "[语音，转写未成功]"
    return "[语音，尚未转写]"


def normalize(event: Any, *, voice: Any = _NO_VOICE) -> dict[str, Any] | None:
    """把 OneBot 事件翻译成竹鸟的话。不是聊天消息返回 None。

    voice：首条语音的转写文本；None 表示问过没转成，哨兵表示没去问。
    """
    if not isinstance(event, dict) or event.get("post_type") != "message":
        return _touch_beat(event)
    is_group = event.get("message_type") == "group"
    segs = _segments(event.get("message"))
    uid = str(event.get("user_id") or "")
    at_me = False
    parts: list[str] = []
    display_parts: list[str] = []
    images: list[str] = []
    image_faces: list[bool] = []  # 与「图片」一一对应：True 表示协议表情标记（mface、image.subType=1 或商城表情 emoji_id）
    ref_id = ""
    videos: list[dict] = []
    records = 0
    if isinstance(segs, list):
        for s in segs:
            if not isinstance(s, dict):
                continue
            kind = s.get("type")
            data = s.get("data") or {}
            if not isinstance(data, dict):
                continue
            start = len(parts)
            if kind == "text":
                parts.append(str(data.get("text") or ""))
            elif kind == "at":
                display_parts.append(mention_text(data))
                if str(data.get("qq") or "") == ONLINE["qq号"]:
                    at_me = True
            elif kind in ("image", "mface"):
                face = is_sticker_segment(s)
                parts.append("[表情]" if face else "[图片]")
                u = str(data.get("url") or data.get("file") or "").strip()
                if u:
                    images.append(u)
                    image_faces.append(face)
            elif kind == "video":
                parts.append("[视频，尚未查看]")
                videos.append({'url': str(data.get('url') or '')})
            elif kind == "file":
                parts.append("[文件]")
            elif kind in ("forward", "node"):
                parts.append("[合并转发聊天记录]")
            elif kind == "face":
                parts.append("[表情]")
            elif kind == "record":
                records += 1
                parts.append(_voice_placeholder(records, voice))
            elif kind == "reply":
                # OneBot 的 reply 段只带短 id，被引用的原话得再 get_msg 拿
                ref_id = str(data.get("id") or "").strip()
            display_parts.extend(parts[start:])
    else:
        parts.append(str(segs or ""))
    from .config import get_config

    text = "".join(parts).strip()
    if not text and at_me:
        # 纯协议点名保留事实描述；在签发消息凭证前完成。
        text = "（对方点名了你，没有附带文字）"
    # 本轮正文里的名字和 @ 同等；引用、转发及发送者昵称不参与点名。
    at_me = at_me or any(name and name in text for name in (get_config().bot_name, "小鸟"))
    sender = event.get("sender") or {}
    try:
        ts = int(float(event.get("time") or 0) * 1000)
    except (TypeError, ValueError):
        ts = 0
    return {
        "where": (f"group:{event.get('group_id')}" if is_group else f"private:{uid}"),
        "uid": uid,
        "名字": str(sender.get("card") or sender.get("nickname") or ""),
        "text": text,
        "含点名文本": "".join(display_parts).strip(),
        "at_me": at_me,
        "是群": is_group,
        "message_id": event.get("message_id"),
        "ts_ms": ts or now_ms(),
        "图片": images,
        "图片是表情": image_faces,
        "引用id": ref_id,
        "视频": videos,
        "原始段": segs if isinstance(segs, list) else [],
    }


def _is_self_echo(event: dict[str, Any]) -> bool:
    """自己说的话别当别人问的。有的 OneBot 实现会把 bot 自己的消息回灌给客户端。"""
    if event.get("post_type") != "message":
        return False
    uid = str(event.get("user_id") or "")
    me = str(event.get("self_id") or ONLINE["qq号"] or "")
    return bool(uid) and bool(me) and uid == me


def _is_stale_replay(event: dict[str, Any]) -> bool:
    """WS 重连/重启后 LLBot 会把近期事件重放一遍——服务刚起来时这些老账不认。"""
    if _BOOT_TS <= 0:
        return False
    try:
        ts = int(float(event.get("time") or 0) * 1000)
    except (TypeError, ValueError):
        return False
    return ts > 0 and ts < _BOOT_TS - _REPLAY_GRACE_MS


def _touch_beat(event: Any) -> None:
    """meta_event（心跳/生命周期）也能证明对面活着。"""
    if isinstance(event, dict) and event.get("post_type") == "meta_event":
        ONLINE["上次心跳"] = now_ms()
        if event.get("meta_event_type") == "lifecycle" and event.get("sub_type") == "connect":
            ONLINE["qq号"] = str(event.get("self_id") or ONLINE["qq号"])
            log.info("LLBot 连上了（self_id=%s）", ONLINE["qq号"])


# --------------------------------------------------------------------------
# 客户端
# --------------------------------------------------------------------------


class OneBotClient:
    def __init__(
        self,
        on_incoming: Callable[[dict[str, Any]], None],
        *,
        gate: outbound.OutboundGate | None = None,
        on_request: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        if gate is None:
            with outbound.operation_scope() as operation:
                gate = operation.gate
        self.gate = gate
        self._receive_operation = gate.new_operation()
        self._transport_closed = False
        self._on_incoming = on_incoming
        self._on_request = on_request
        self._http = httpx.AsyncClient(timeout=httpx.Timeout(15.0, connect=0.7))
        self._task: asyncio.Task | None = None
        self._ws: Any = None
        self._closing = False

    # -- 收（WS 重连循环）--------------------------------------------------

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._closing = False
            self._task = asyncio.create_task(self._run(), name="zhuniao-qq-ws")

    async def stop_receiving(self, *, deadline: float | None = None) -> dict[str, Any]:
        first = not self._closing
        self._closing = True
        ONLINE["在线"] = False
        task = self._task
        if task is not None:
            if first:
                task.cancel()
            if not task.done():
                timeout = None if deadline is None else max(0.0, deadline - time.monotonic())
                await asyncio.wait({task}, timeout=timeout)
            if not task.done():
                return dict(clean=False, remaining_receive=1)
            if not task.cancelled():
                task.result()
            self._task = None
        return dict(clean=True, remaining_receive=0)

    async def close(self) -> None:
        """Compatibility receive-only close; transport finalization is explicit."""
        await self.stop_receiving()

    async def close_transports(self) -> None:
        if self.gate is not None:
            state = self.gate.snapshot()
            if not state['closed'] or state['inflight']:
                raise outbound.GateClosed('transport still admitted or in flight')
        if not self._transport_closed:
            await self._http.aclose()
            self._transport_closed = True

    async def _voice_text(self, message_id: Any) -> str | None:
        """问一次网关的原生语音转写；没转成就是没听懂，不猜也不重试。"""
        mid = str(message_id or "").strip()
        digits = mid[1:] if mid.startswith("-") else mid
        if not digits.isascii() or not digits.isdigit() or not digits.lstrip("0"):
            return None  # 语音转写只对非零有符号 message id 有意义
        try:
            got = await self.call("fetch_ptt_text", message_id=mid)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - 转写只是锦上添花，不能拽断收件
            return None
        text = got.get("text") if isinstance(got, dict) else None
        return text.strip() if isinstance(text, str) and text.strip() else None

    async def _fetch_quote(self, message_id: str, *, where_key: str = '') -> dict[str, Any]:
        """把被引用的那条捞出来（LLBot 的 get_msg）。拿不到就给空 dict。"""

        msg = await self.call("get_msg", message_id=str(message_id))
        if not isinstance(msg, dict):
            return {}
        from .memory_privacy import trusted_target
        if trusted_target(where_key) is None:
            return {}
        kind, ident = where_key.split(':', 1)
        if kind == 'group':
            if str(msg.get('group_id') or '') != ident or msg.get('message_type') != 'group':
                return {}
        else:
            if msg.get('message_type') != 'private':
                return {}
            sender = msg.get('sender') or {}
            author = str(msg.get('user_id') or '')
            me = str(ONLINE['qq号'] or '')
            if author != ident:
                if not me or author != me or not isinstance(sender, dict) or str(sender.get('user_id') or '') != me:
                    return {}
                # 上游差异：SnowLuma 的 get_msg 会 delete result.self_id ⇒ 字段缺席按「未知」放行；
                # 字段一旦存在（含 None/0/空串）仍须严格等于本账号。
                if ('self_id' in msg and str(msg['self_id']) != me) or str(msg.get('message_id') or '') != str(message_id):
                    return {}
                # SnowLuma 对自身发出的私聊消息以 target_id 标识对端；明确匹配可证明旧消息归属，
                # 因此重启前的旧消息不必依赖进程内发送账本；字段完全缺席才回落到账本。
                if 'target_id' in msg:
                    tgt = msg.get('target_id')
                    if isinstance(tgt, bool) or not str(tgt or '').isascii() or not str(tgt or '').isdigit() \
                            or int(tgt) <= 0 or str(int(tgt)) != ident:
                        return {}
                else:
                    with _SENT_QUOTES_LOCK:
                        domains = {where for account, mid, where in _SENT_QUOTES
                                   if account == me and mid == str(message_id)}
                    if domains != {where_key}:
                        return {}  # Sender=self alone cannot prove the private peer.
        sender = msg.get("sender") or {}
        who = str(sender.get("card") or sender.get("nickname") or sender.get("user_id") or "")
        raw = _segments(msg.get("message"))
        # 只在身份核验通过后、且引用的确有语音时才问转写。
        voice: Any = _NO_VOICE
        if isinstance(raw, list) and any(
                isinstance(s, dict) and s.get("type") == "record" for s in raw):
            voice = await self._voice_text(message_id)
        content = ""
        images: list[str] = []
        image_faces: list[bool] = []
        videos: list[dict] = []
        records = 0
        if isinstance(raw, list):
            bits: list[str] = []
            for s in raw:
                if not isinstance(s, dict):
                    continue
                data = s.get("data") or {}
                if not isinstance(data, dict):
                    continue
                if s.get("type") == "text":
                    bits.append(str(data.get("text") or ""))
                elif s.get("type") == "at":
                    bits.append(mention_text(data))
                elif s.get("type") == "record":
                    records += 1
                    bits.append(_voice_placeholder(records, voice))
                elif s.get("type") == "video":
                    bits.append("[视频，尚未查看]")
                    videos.append({'url': str(data.get('url') or '')})
                elif s.get("type") in ("image", "mface"):
                    face = is_sticker_segment(s)
                    bits.append("[表情]" if face else "[图片]")
                    url = str(data.get("url") or data.get("file") or "").strip()
                    if url:
                        images.append(url)
                        image_faces.append(face)
            content = "".join(bits)
        elif raw is not None:
            content = str(raw)
        content = content.strip()
        if not content:
            return {}
        author = str(msg.get("user_id") or sender.get("user_id") or "")
        if msg.get("user_id") and sender.get("user_id") and str(msg["user_id"]) != str(sender["user_id"]):
            author = ""  # 平台字段冲突时不猜作者；会话来源检查仍以上述规则为准。
        return {"id": str(message_id), "uid": author,
                "谁": who, "内容": truncate(content, 200),
                "图片": images, "图片是表情": image_faces, "视频": videos}

    async def _run(self) -> None:
        if self._receive_operation is not None:
            with outbound.bind_operation(self._receive_operation):
                await self._receive_loop()
        else:
            with outbound.operation_scope():
                await self._receive_loop()

    async def _receive_loop(self) -> None:
        import websockets

        backoff = 1.0
        while not self._closing:
            try:
                async with websockets.connect(ws_url(), max_size=2**24) as ws:
                    self._ws = ws
                    backoff = 1.0
                    if not ONLINE["在线"]:
                        ONLINE["在线"] = True
                        log.info("QQ 通道连上了（ws 收）")
                    async for raw in ws:
                        try:
                            event = json.loads(raw)
                        except (TypeError, ValueError):
                            continue
                        if not isinstance(event, dict):
                            continue  # 根不是对象，后面全是 .get，直接丢
                        if _is_self_echo(event):
                            continue  # 她自己的话，别当别人问的
                        if _is_stale_replay(event):
                            continue  # 重连重放的老消息，别重复作答
                        _touch_beat(event)
                        if event.get("post_type") == "notice":
                            _receive_self_ban(event)
                            continue
                        if event.get("post_type") == "request":
                            # 申请（好友/群）只投给独立回调；校验和通知都在
                            # request_notifications 里，聊天链路一点不碰。
                            if self._on_request is not None and not self._closing:
                                try:
                                    self._on_request(event)
                                except Exception:  # noqa: BLE001 - 申请通知出错不能拽断连接
                                    log.warning("处理申请事件出错（%s）", "request_dispatch_failed")
                            continue
                        mid = str(event.get("message_id") or "")
                        if event.get("post_type") == "message" and mid:
                            if mid in _SEEN_MIDS:
                                continue  # 重放旧货，别再作答
                            _SEEN_MIDS.add(mid)
                            _SEEN_ORDER.append(mid)
                            if len(_SEEN_ORDER) > _SEEN_CAP:
                                _SEEN_MIDS.discard(_SEEN_ORDER.popleft())
                        # ponytail: 转写沿收件链串行等待；语音密集影响收件时再改为有序异步队列。
                        voice: Any = _NO_VOICE
                        if event.get("post_type") == "message":
                            raw = _segments(event.get("message"))
                            if mid and isinstance(raw, list) and any(
                                    isinstance(s, dict) and s.get("type") == "record" for s in raw):
                                voice = await self._voice_text(mid)
                        incoming = normalize(event, voice=voice)
                        if incoming:
                            if any(isinstance(s, dict) and s.get('type') in ('forward', 'node')
                                   for s in incoming['原始段'][:200]):
                                from .forward_messages import receive
                                await receive(incoming, self.call)
                            ref = str(incoming.get("引用id") or "")
                            if ref:
                                try:
                                    incoming["引用"] = await self._fetch_quote(ref, where_key=str(incoming.get('where') or ''))
                                except Exception:  # noqa: BLE001
                                    log.debug("取引用失败（%s）", ref, exc_info=True)
                            if self._closing:
                                break
                            from .video_attachments import receive as receive_videos
                            receive_videos(incoming)
                            try:
                                self._on_incoming(incoming)
                            except Exception:  # noqa: BLE001 - 上层错不能拽断连接
                                log.exception("处理进件出错")
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                if ONLINE["在线"]:
                    log.warning("QQ 通道断了：%s，%.0f 秒后重连", exc, backoff)
                ONLINE["在线"] = False
                ONLINE["重连次数"] = int(ONLINE["重连次数"]) + 1
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 10.0)
            finally:
                self._ws = None

    # -- 发（HTTP，参数平铺顶层）-------------------------------------------

    @_operation
    async def _call_raw(self, action: str, **params: Any) -> dict[str, Any] | None:
        """单次提交；无回执不代表未执行，不重发。"""
        where = _send_target(action, params)
        for wait in _send_waits(where):
            await asyncio.sleep(wait)
        with _send_attempt(where, action=action, params=params) as result:
            if result is None:
                return _BLOCKED
            try:
                operation = outbound.current_operation()
                if operation is None or operation.gate is not self.gate or self._transport_closed:
                    raise outbound.GateClosed('client belongs to a different or closed session')
                url, headers = f"{http_base()}/{action}", _headers()
                with outbound.permit():
                    if where is not None and not can_speak(where):
                        return _BLOCKED
                    result[0] = None  # cancellation/BaseException after this point is unknown
                    resp = await self._http.post(
                        url, json=params, headers=headers,
                        **({"timeout": _PTT_HTTP_TIMEOUT} if action == "fetch_ptt_text" else {}))
                    resp.raise_for_status()
                    data = resp.json()
                    result[0] = data if isinstance(data, dict) else None
                    _remember_quote_send(action, params, result[0])
            except outbound.GateClosed:
                raise
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
                result[0] = _NOT_SENT
            except Exception:  # noqa: BLE001
                log.warning("调 %s 未取得确认，结果可能未知；不自动重试", action)
            return result[0]

    @_operation
    async def call(self, action: str, *, detailed: bool = False, **params: Any) -> dict[str, Any] | None:
        """兼容旧返回值：None 是未确认，不保证动作没有执行。"""
        raw = await self._call_raw(action, **params)
        return _receipt(raw) if detailed else _call_data(action, raw)

    async def send_text(self, where_key: str, text: str, *, reply_to: str = "", detailed: bool = False) -> bool | dict[str, Any]:
        if is_local(where_key):
            got = _send_local_text(where_key, text, reply_to=reply_to)
            return got if detailed else got["ok"]
        kind, target = split_where(where_key)
        if not kind or not str(text or "").strip():
            return False
        segs: list[dict[str, Any]] = [seg_reply(reply_to)] if str(reply_to or "").strip() else []
        segs.append(seg_text(str(text)))
        params: dict[str, Any] = {"message": segs}
        params["group_id" if kind == "group" else "user_id"] = int(target)
        got = await self.call("send_group_msg" if kind == "group" else "send_private_msg", detailed=detailed, **params)
        return got if detailed else got is not None

    async def send_image(self, where_key: str, path: str | Path) -> bool:
        if is_local(where_key):
            return _send_local_attachment(where_key, path, "image")["ok"]
        kind, target = split_where(where_key)
        if not kind:
            return False
        params = {"message": [seg_image(path)]}
        params["group_id" if kind == "group" else "user_id"] = int(target)
        got = await self.call("send_group_msg" if kind == "group" else "send_private_msg", **params)
        return got is not None

    @_operation(denied=lambda: False)
    async def poke(self, where_key: str, uid: str | int) -> bool:
        kind, target = split_where(where_key)
        if not kind:
            return False
        action = "group_poke" if kind == "group" else "friend_poke"
        params = {"user_id": int(uid)}
        if kind == "group":
            params["group_id"] = int(target)
        raw = await self._call_raw(action, **params)
        if _unsupported_action(raw):
            action = "send_poke"
            raw = await self._call_raw(action, **params)
        return _call_data(action, raw) is not None

    async def send_like(self, uid: str | int, times: int = 1) -> bool:
        return await self.call("send_like", user_id=int(uid), times=max(1, int(times))) is not None

    async def login_info(self) -> dict[str, Any] | None:
        return await self.call("get_login_info")


# --------------------------------------------------------------------------
# 生命周期 + 同步桥（工具在 to_thread 里跑）
# --------------------------------------------------------------------------

_client: OneBotClient | None = None
_BOOT_TS = 0  # 本进程开始收件的时刻（ms）；用来识别重连/重启后的历史重放
_REPLAY_GRACE_MS = 30_000  # 启动前 30 秒内的消息还算新，该答


def start(
    on_incoming: Callable[[dict[str, Any]], None],
    *,
    gate: outbound.OutboundGate | None = None,
    on_request: Callable[[dict[str, Any]], None] | None = None,
) -> str:
    """在事件循环里起 WS 收件循环（app 启动钩子调）。"""
    global _client, _BOOT_TS
    if _close_task is not None:
        raise outbound.GateClosed("previous transport close must be collected before restart")
    if _client is not None:
        if (gate is None or gate is _client.gate) and not _client.gate.snapshot()['closed']:
            return "QQ 直连已经在跑"
        raise outbound.GateClosed('previous QQ transports must be finalized before restart')
    if gate is None:
        gate = outbound.start_service()
    if gate is not outbound.service_gate():
        raise ValueError("QQ requires the current service gate")
    if _BOOT_TS <= 0:
        _BOOT_TS = now_ms()
    if not get_config_safe("qq_enabled", True):
        return "QQ 直连关着（qq_enabled=false）"
    if _client is None:
        _client = OneBotClient(on_incoming, gate=gate, on_request=on_request)
        _client.start()
        return "QQ 直连开工"
    return "QQ 直连已经在跑"


async def stop_receiving(*, deadline: float | None = None) -> dict[str, Any]:
    if _client is not None:
        return await _client.stop_receiving(deadline=deadline)
    return dict(clean=True, remaining_receive=0)


_close_task: asyncio.Task | None = None


async def close_transports(*, deadline: float) -> dict[str, Any]:
    """One retained close execution; total waiting respects absolute deadline.

    A timeout never cancels close or loses its transport references. Call again
    to collect completion. A close exception is retained and never called clean.
    """
    global _client, _sync, _close_task
    gate = outbound.service_gate()
    if gate is not None:
        gate.close()
        while gate.snapshot()['inflight'] and time.monotonic() < deadline:
            await asyncio.sleep(min(0.01, max(0, deadline - time.monotonic())))
        remaining = int(gate.snapshot()['inflight'])
        if remaining:
            return dict(clean=False, remaining_sends=remaining, remaining_transport=_sync_users, remaining_closes=int(_close_task is not None))
    if _client is not None and _client._task is not None and not _client._task.done():
        return dict(clean=False, remaining_sends=0, remaining_transport=_sync_users,
                    remaining_closes=0, remaining_receive=1)
    if _close_task is None:
        with _sync_lock:
            if _sync_users:
                return dict(clean=False, remaining_sends=0, remaining_transport=_sync_users, remaining_closes=0)
            transport = _sync
            _sync = None  # detached: new standalone borrows a new client
        old_client = _client

        async def finalize() -> None:
            if transport is not None:
                await asyncio.to_thread(transport.close)
            if old_client is not None:
                await old_client.close_transports()

        _close_task = asyncio.create_task(finalize(), name='qq-close-transports')
    task = _close_task
    if not task.done():
        await asyncio.wait({task}, timeout=max(0.0, deadline - time.monotonic()))
    if not task.done():
        return dict(clean=False, remaining_sends=0, remaining_transport=0, remaining_closes=1)
    try:
        task.result()
    except BaseException as exc:
        return dict(clean=False, remaining_sends=0, remaining_transport=0,
                    remaining_closes=1, close_error=type(exc).__name__)
    _client = None
    _close_task = None
    with _sync_lock:
        shared_users = _sync_users
    return dict(clean=not bool(shared_users), remaining_sends=0,
                remaining_transport=shared_users, remaining_closes=0)


async def shutdown() -> dict[str, Any]:
    gate = outbound.service_gate()
    if gate is not None:
        gate.stop_accepting()
    await stop_receiving()
    return await close_transports(deadline=time.monotonic())


def get_config_safe(key: str, default: Any = None) -> Any:
    try:
        from .config import get_config

        return get_config().get(key, default)
    except Exception:  # noqa: BLE001
        return default


def client() -> OneBotClient | None:
    return _client


def status() -> dict[str, Any]:
    return dict(ONLINE)


# -- 同步桥：httpx 同步客户端，给工具用（工具跑在 to_thread 里）---------------

_sync: httpx.Client | None = None
_sync_lock = threading.Lock()
_sync_users = 0


@contextmanager
def _sync_transport():
    global _sync, _sync_users
    with _sync_lock:
        if _sync is None:
            _sync = httpx.Client(timeout=httpx.Timeout(15.0, connect=0.7))
        transport = _sync
        _sync_users += 1
    try:
        yield transport
    finally:
        with _sync_lock:
            _sync_users -= 1

# 测试钩子（同 humanize.set_rand 的思路）：测试里塞假发送函数，不真打网络
_send_image_hook: Any = None


def set_send_image_hook(fn: Any) -> None:
    """测试用：塞一个假发送函数（收路径，回 True/False）。传 None 撤掉。"""
    global _send_image_hook
    _send_image_hook = fn


def _unsupported_action(data: Any) -> bool:
    # 不猜厂商 retcode 含义，也不把 HTTP 404/5xx 或模糊错误当成未执行证明。
    return (isinstance(data, dict) and data.get("status") == "failed"
            and data.get("message") in ("unsupported action", "unknown action", "action not found"))


def _confirmed(data: Any) -> bool:
    """Only a completed OneBot success is confirmation; bool/string codes are not."""
    return (isinstance(data, dict) and data.get("status") == "ok"
            and type(data.get("retcode")) is int and data["retcode"] == 0)


def _receipt(data: Any) -> dict[str, Any]:
    """Classify only positive evidence; malformed/HTTP/write/read failures stay unknown."""
    status = "unknown"
    if _confirmed(data):
        status = "confirmed"
    elif isinstance(data, dict):
        if data is _BLOCKED:
            status = "blocked"
        elif data is _NOT_SENT:
            status = "not_sent"
        elif (data.get("status") == "failed" and type(data.get("retcode")) is int
              and data["retcode"] != 0):
            status = "rejected"
    text = {"blocked": "策略或额度阻断，本次未提交。",
            "confirmed": "已取得发送确认。", "not_sent": "连接未建立或未取得连接，本次未提交。", 
            "rejected": "网关明确拒绝本次请求。",
            "unknown": "结果未知，可能已发送；请勿自动重试，先核实结果。"}[status]
    result = {"ok": status == "confirmed", "status": status, "text": text,
              "payload": {"status": status}}
    if status == "unknown":
        result["error_code"] = "qq_result_unknown"
    return result


def _call_data(action: str, data: Any) -> dict[str, Any] | None:
    if _confirmed(data):
        return data.get("data") if isinstance(data.get("data"), dict) else {}
    log.warning("调 %s 未取得接受确认；勿自动重试，先核实结果", action)
    return None


@_operation
def _call_sync_raw(action: str, *, timeout: float = 15.0, **params: Any) -> dict[str, Any] | None:
    """所有 action 单次提交；仅连接建立/取连接失败可确认未提交。"""
    where = _send_target(action, params)
    for wait in _send_waits(where):
        time.sleep(wait)
    with _send_attempt(where, action=action, params=params) as result:
        if result is None:
            return _BLOCKED
        try:
            url, headers = f"{http_base()}/{action}", _headers()
            with outbound.permit(), _sync_transport() as transport:
                if where is not None and not can_speak(where):
                    return _BLOCKED
                result[0] = None
                resp = transport.post(url, json=params, headers=headers,
                                      timeout=httpx.Timeout(timeout, connect=0.7))
                resp.raise_for_status()
                data = resp.json()
                result[0] = data if isinstance(data, dict) else None
                _remember_quote_send(action, params, result[0])
        except outbound.GateClosed:
            raise
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            result[0] = _NOT_SENT
        except Exception:  # noqa: BLE001
            log.warning("调 %s 未取得确认，结果可能未知；不自动重试", action)
        return result[0]


@_operation
def call_sync(action: str, *, detailed: bool = False, **params: Any) -> dict[str, Any] | None:
    """兼容旧返回值：None 是未确认，不保证动作没有执行。"""
    raw = _call_sync_raw(action, **params)
    return _receipt(raw) if detailed else _call_data(action, raw)


def send_text_sync(where_key: str, text: str, *, reply_to: str = "", detailed: bool = False) -> bool | dict[str, Any]:
    if is_local(where_key):
        got = _send_local_text(where_key, text, reply_to=reply_to)
        return got if detailed else got["ok"]
    kind, target = split_where(where_key)
    if not kind or not str(text or "").strip():
        return False
    segs: list[dict[str, Any]] = [seg_reply(reply_to)] if str(reply_to or "").strip() else []
    segs.append(seg_text(str(text)))
    params: dict[str, Any] = {"message": segs}
    params["group_id" if kind == "group" else "user_id"] = int(target)
    got = call_sync("send_group_msg" if kind == "group" else "send_private_msg", detailed=detailed, **params)
    return got if detailed else got is not None


@_operation(denied=lambda: False)
def send_image_sync(where_key: str, path: str | Path, *, detailed: bool = False) -> bool | dict[str, Any]:
    if is_local(where_key):
        got = _send_local_attachment(where_key, path, "image")
        return got if detailed else got["ok"]
    kind, target = split_where(where_key)
    if not kind:
        return False
    if _send_image_hook is not None:
        action = "send_group_msg" if kind == "group" else "send_private_msg"
        params = {"message": [{"type": "image", "data": {}}]}
        where = _send_target("send_group_msg" if kind == "group" else "send_private_msg",
                             {"group_id" if kind == "group" else "user_id": target})
        for wait in _send_waits(where):
            time.sleep(wait)
        with _send_attempt(where, action=action, params=params) as result:
            if result is None:
                return _receipt(_BLOCKED) if detailed else False
            with outbound.permit():
                if where is not None and not can_speak(where):
                    return _receipt(_BLOCKED) if detailed else False
                result[0] = None
                if _send_image_hook(Path(path)):
                    result[0] = {"status": "ok", "retcode": 0}
            return _receipt(result[0]) if detailed else _confirmed(result[0])
    params = {"message": [seg_image(path)]}
    params["group_id" if kind == "group" else "user_id"] = int(target)
    got = call_sync("send_group_msg" if kind == "group" else "send_private_msg", detailed=detailed, **params)
    return got if detailed else got is not None


@_operation(denied=lambda: False)
def send_attachment_sync(where_key: str, path: str | Path, kind: str, name: str = "",
                         *, detailed: bool = False) -> bool | dict[str, Any]:
    """Local private-chat attachment only; QQ uploads keep their existing tool paths."""
    if not is_local(where_key):
        return _local_blocked("不是本地会话，本次未提交。") if detailed else False
    got = _send_local_attachment(where_key, path, str(kind), name)
    return got if detailed else got["ok"]


@_operation(denied=lambda: False)
def send_bytes_sync(where_key: str, data: bytes, kind: str, name: str = "", mime: str = "",
                    *, detailed: bool = False) -> bool | dict[str, Any]:
    """Local private-chat bytes only; never base64 this into a QQ record segment."""
    if not is_local(where_key):
        return _local_blocked("不是本地会话，本次未提交。") if detailed else False
    got = _send_local_bytes(where_key, data, str(kind), name, mime)
    return got if detailed else got["ok"]


@_operation(denied=lambda: False)
def poke_sync(where_key: str, uid: str | int) -> bool:
    kind, target = split_where(where_key)
    if not kind:
        return False
    action = "group_poke" if kind == "group" else "friend_poke"
    params = {"user_id": int(uid)}
    if kind == "group":
        params["group_id"] = int(target)
    raw = _call_sync_raw(action, **params)
    if _unsupported_action(raw):
        action = "send_poke"
        raw = _call_sync_raw(action, **params)
    return _call_data(action, raw) is not None


def login_info_sync() -> dict[str, Any] | None:
    return call_sync("get_login_info")
