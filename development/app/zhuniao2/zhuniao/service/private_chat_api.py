"""本地私聊接口（仅本机桌面会话；QQ 那条路完全不经过这里）。

口令：
  * 没有配置 webapi_token → 读写一律拒绝（403），绝不让私密历史匿名外露；
  * 写接口必须带 x-zb-token 头，不接受 query 参数里的 token；
  * 读接口（GET 列表 / GET 附件）仍可用既有 query token，但同样要真的校验。

下载：图片/音频/视频才 inline；其余（HTML/SVG/未知文件）一律 attachment + nosniff，
不让上传的文件以同源页面身份执行。
"""
from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Body, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse

from .. import persona, private_chat
from ..config import get_config
from .manual import ManualRoute

router = APIRouter(prefix="/api/zb", tags=["竹鸟本地私聊"], route_class=ManualRoute)

_INLINE_KINDS = frozenset({"image", "audio", "video"})
# 只有这些具体类型才允许 inline：SVG/HTML 等能同源执行的东西一律 attachment。
# kind 由文件名和调用方决定，不能单独作为“安全”依据（image/svg+xml 的 kind 也是 image）。
_INLINE_MIME = frozenset({
    "image/png", "image/jpeg", "image/gif", "image/webp", "image/avif", "image/bmp",
    "audio/mpeg", "audio/mp3", "audio/wav", "audio/x-wav", "audio/ogg", "audio/webm",
    "audio/aac", "audio/mp4", "audio/flac", "audio/x-flac", "audio/opus",
    "video/mp4", "video/webm", "video/ogg", "video/quicktime", "video/x-matroska",
})


def _inline_allowed(kind: str, mime: str) -> bool:
    return kind in _INLINE_KINDS and mime.split(";")[0].strip().lower() in _INLINE_MIME


# 录音浏览器给的 MIME 只有这几种，且必须和后缀对上；一般 webm 视频不带这个字段，仍是 video。
_RECORDER_MIME = {
    "audio/webm": (".webm",),
    "audio/ogg": (".ogg", ".oga"),
    "audio/mp4": (".m4a", ".mp4"),
}


def _recorder_mime(name: str, content_type: str) -> tuple[bool, str]:
    """(是否合法, 要落库的 mime)。content_type 为空 = 不覆盖，仍按文件名判类型。"""
    text = str(content_type or "").strip().lower()
    if not text:
        return True, ""
    suffixes = _RECORDER_MIME.get(text)
    if suffixes is None:
        return False, ""
    suffix = Path(str(name or "")).suffix.lower()
    return (suffix in suffixes), (text if suffix in suffixes else "")


def _deny(status: int, why: str) -> JSONResponse:
    return JSONResponse({"ok": False, "为什么": why}, status_code=status)


def _damaged() -> JSONResponse:
    return _deny(500, "本地私聊记录损坏，已停止读写以免覆盖历史；请检查数据目录。")


def _auth(request: Request, *, write: bool) -> JSONResponse | None:
    """读写共用的口令门槛；write=True 时 query token 不放行。"""
    token = str(get_config().get("webapi_token") or "")
    if not token:
        what = "匿名写入" if write else "匿名读取"
        return _deny(403, f"没有配置访问口令，拒绝{what}本地私聊")
    given = str(request.headers.get("x-zb-token") or "").strip()
    if not given and not write:
        given = str(request.query_params.get("token") or "").strip()
    if not given:
        return _deny(401, "写本地私聊需要 x-zb-token 口令头" if write
                     else "读本地私聊需要口令（x-zb-token 头或 token 参数）")
    if given != token:
        return _deny(401, "口令不对")
    return None


def _fixed_value(body: dict, key: str, expected: str) -> JSONResponse | None:
    """客户端显式传了 uid/where 就必须与服务端固定值一致，不许静默冒用。"""
    if key not in body:
        return None
    given = body.get(key)
    if not isinstance(given, str) or given.strip() != expected:
        return _deny(400, f"{key} 由服务端固定为 {expected}，不接受客户端指定")
    return None


@router.get("/private-chat")
async def history(request: Request):
    denied = _auth(request, write=False)
    if denied is not None:
        return denied
    try:
        return await run_in_threadpool(private_chat.snapshot)
    except private_chat.StateError:
        return _damaged()


@router.post("/private-chat/messages")
async def send_message(request: Request, payload: dict = Body(default={})) -> JSONResponse:
    denied = _auth(request, write=True)
    if denied is not None:
        return denied
    text = payload.get("text")
    if not isinstance(text, str):
        return _deny(400, "文本必须是字符串")
    attachment_ids = payload.get("attachment_ids")
    if attachment_ids is not None and not isinstance(attachment_ids, list):
        return _deny(400, "attachment_ids 必须是数组")
    request_id = payload.get("request_id")
    if not isinstance(request_id, str):
        return _deny(400, "request_id 必须是字符串")
    uid = str(persona.master_uid() or "").strip()
    denied = (_fixed_value(payload, "where", private_chat.WHERE)
              or _fixed_value(payload, "uid", uid))
    if denied is not None:
        return denied
    try:
        result = await run_in_threadpool(
            private_chat.create_user_message, text, attachment_ids or [],
            request_id=request_id)
    except private_chat.StateError:
        return _damaged()
    if not result.get("ok"):
        return JSONResponse(
            {"ok": False, "为什么": result.get("为什么") or "这条消息没有发出去",
             "message": result.get("message")},
            status_code=int(result.get("code") or 400))
    if result.get("duplicate"):
        return JSONResponse({"ok": True, "message": result["message"], "duplicate": True})

    loop = getattr(request.app.state, "turn_loop", None)
    if loop is None:
        private_chat.reject_incoming(result["incoming"], "服务还没准备好，没有接住这条消息，没有自动重发。")
        return _deny(503, "服务还没准备好，没有接住这条消息")
    try:
        submission = loop.submit(result["incoming"], _credential=result["credential"])
    except Exception:  # noqa: BLE001 - 入队失败也要让用户看见，不猜测
        private_chat.reject_incoming(result["incoming"], "服务没有接住这条消息，没有自动重发。")
        return _deny(503, "服务没有接住这条消息")
    if not submission.accepted:
        private_chat.reject_incoming(result["incoming"], "服务正忙，这条消息没有进队列，没有自动重发。")
        return _deny(503, "服务正忙，这条消息没有进队列")
    return JSONResponse({"ok": True, "message": result["message"]})


@router.post("/private-chat/attachments")
async def upload(request: Request, name: str = "", content_type: str = "") -> JSONResponse:
    denied = _auth(request, write=True)
    if denied is not None:
        return denied
    recorder_ok, recorder = _recorder_mime(name, content_type)
    if not recorder_ok:
        return _deny(400, "录音类型只接受 audio/webm、audio/ogg、audio/mp4 且后缀要匹配")
    try:
        entry = private_chat.allocate_attachment(name)
    except ValueError:
        return _deny(400, "文件名不可用")
    if recorder:
        # 显式类型只用来认定“这是录音”，不凭文件名里的“录音”猜。
        entry["kind"], entry["mime"] = "audio", recorder
    limit = int(get_config().get("filebox_max_mb") or 2048) * 1024 * 1024
    written = 0
    registered = False
    try:
        try:
            with open(entry["file"], "wb") as handle:
                async for chunk in request.stream():
                    if not chunk:
                        continue
                    written += len(chunk)
                    if written > limit:
                        raise ValueError("too_large")
                    handle.write(chunk)
            if written <= 0:
                raise ValueError("empty")
        except ValueError:
            return _deny(413 if written > limit else 400,
                         "附件超过 filebox_max_mb 限制" if written > limit else "附件是空的")
        except Exception:  # noqa: BLE001 - 上传中断：删掉半截文件，不登记
            return _deny(400, "附件上传中断")
        try:
            public = await run_in_threadpool(private_chat.register_attachment, entry, written)
        except private_chat.StateError:
            return _damaged()
        registered = True
    finally:
        # 关停/取消留下的半截件必须清掉，不能变成无主附件。
        if not registered:
            private_chat.discard_attachment(entry["id"])
    return JSONResponse({"ok": True, "attachment": public})


@router.get("/private-chat/attachments/{attachment_id}")
async def attachment(request: Request, attachment_id: str):
    denied = _auth(request, write=False)
    if denied is not None:
        return denied
    try:
        path = await run_in_threadpool(private_chat.attachment_file, attachment_id)
        if path is None:
            return _deny(404, "附件不存在")
        media = await run_in_threadpool(private_chat.attachment, attachment_id) or {}
    except private_chat.StateError:
        return _damaged()
    kind = str(media.get("kind") or "file")
    mime = str(media.get("mime") or "application/octet-stream")
    return FileResponse(
        str(path),
        media_type=mime,
        filename=str(media.get("name") or path.name),
        content_disposition_type="inline" if _inline_allowed(kind, mime) else "attachment",
        headers={"X-Content-Type-Options": "nosniff"})
