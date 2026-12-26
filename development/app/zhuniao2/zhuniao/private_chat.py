"""本机桌面私聊（唯一一个非 QQ 对话入口）。

边界（和 QQ 那套完全隔离）：
  * where 永远是 "local:desktop"，uid/名字永远由服务端 persona 决定，客户端不能传；
  * 消息元数据单独存在 meta 表的一条 JSON 记录里（messages/turns 仍留给模型记忆）；
  * 只在主人已配置、本进程正在服务时可用，未配置主人一律 409，绝不猜。

给上层/其他代理的接口（稳定契约，改动请先对齐）：
  is_local(where) / can_send(where) / send_text / send_attachment / send_bytes /
  read_image / prepare_incoming / image_urls / list_messages / create_user_message /
  append_assistant / add_system / note_status / attachment 上传与读取辅助函数。
"""
from __future__ import annotations

import contextlib
import contextvars
import hashlib
import json
import mimetypes
import os
import re
import shutil
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from . import db, execution, file_url, memory_privacy, outbound_gate, persona
from . import message_provenance
from .config import get_config
from .outbound_gate import GateClosed
from .paths import get_paths

WHERE = "local:desktop"            # 固定会话地址，唯一合法值
SOURCE_NOTE = "【来源】这是本机桌面的私密对话；地址为 local:desktop，不是 QQ；没有默认收件人。"
ATTACHMENT_URL_SCHEME = "local-attachment:"
ID_RE = re.compile(r"[0-9a-f]{32}", re.ASCII)
REQUEST_RE = re.compile(r"[^\x00-\x1f\x7f]{1,200}")

META_KEY = "private-chat-v1"
KEEP_MESSAGES = 400                # 元数据里保留的最近消息条数
KEEP_REQUESTS = 2000               # request_id 去重索引：不随消息截断而失效
API_MESSAGES = 100                 # GET 返回的最近条数
MAX_TEXT = 8000
MAX_ATTACHMENTS_PER_MESSAGE = 8
MAX_IMAGES_PER_TURN = 2
MAX_IMAGE_BYTES = 32 * 1024 * 1024
MAX_ASR_BYTES = 32 * 1024 * 1024

USER_STATUSES = ("queued", "running", "seen", "replied", "silent", "unknown",
                 "error", "send_failed", "rejected")
PENDING_STATUSES = ("queued", "running")

_LOCK = threading.RLock()
_BOOTED = False
_SHUTDOWN = False

# 受控源目录：只接受这些目录里的既有文件，避免变成任意读盘口子。
# faces_dir 是表情/贴图的实际落盘目录（媒体侧产出表情走这里），少了它表情就发不出去。
_SOURCE_ROOTS = ("workspace_dir", "filebox_dir", "gallery_dir", "faces_dir",
                 "screenshots_dir", "shots_dir", "tmp_dir", "cache_dir")


# --------------------------------------------------------------------------- #
# 基础：路径 / 时间 / 读写
# --------------------------------------------------------------------------- #

def is_local(where: object) -> bool:
    """严格等于固定 where；不做 trim/别名/前缀匹配。"""
    return type(where) is str and where == WHERE


def _now_ms() -> int:
    return int(time.time() * 1000)


def _workspace() -> Path:
    return Path(get_paths().workspace_dir)


def _base() -> Path:
    """workspace/private-chat：创建前先把受控根到它的整条链查干净（含根自身）。"""
    root = _workspace() / "private-chat"
    if not _chain_ok(root, _workspace()):
        raise RuntimeError("private chat directory is behind a link")
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    return root


def _inside(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _chain_ok(path: Path, root: Path) -> bool:
    """root 自身到 path（含）逐级检查；任何一级是链接/重解析点都不接受。"""
    if file_url._linked(root):
        return False
    current = root
    for part in path.relative_to(root).parts:
        current = current / part
        if file_url._linked(current):
            return False
    return True


def _file_under(root: Path, moved: object) -> Path | None:
    """受控读：root 下的普通文件，无链接、无穿越；返回解析后的真实路径。"""
    if type(moved) is not str or not moved:
        return None
    candidate = root / moved
    try:
        resolved = candidate.resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    if not _inside(resolved, root) or not _chain_ok(candidate, root):
        return None
    return resolved if resolved.is_file() else None


class StateError(RuntimeError):
    """私聊元数据损坏/不可读：宁可报错，也绝不把历史覆盖成空。"""


def _load(conn) -> dict:
    row = conn.execute("SELECT value FROM meta WHERE key=?", (META_KEY,)).fetchone()
    if not row or not row[0]:
        return {"version": 1, "messages": [], "attachments": {}, "requests": {}}
    try:
        doc = json.loads(row[0])
    except (TypeError, ValueError) as exc:
        raise StateError("本地私聊记录损坏，拒绝覆盖") from exc
    if type(doc) is not dict:
        raise StateError("本地私聊记录结构不对，拒绝覆盖")
    for key, kind in (("messages", list), ("attachments", dict), ("requests", dict)):
        if key in doc and not isinstance(doc[key], kind):
            raise StateError("本地私聊记录结构不对，拒绝覆盖")
    doc.setdefault("messages", [])
    doc.setdefault("attachments", {})
    doc.setdefault("requests", {})
    doc.setdefault("version", 1)
    return doc


def _save(conn, doc: dict) -> None:
    if len(doc["messages"]) > KEEP_MESSAGES:
        doc["messages"] = doc["messages"][-KEEP_MESSAGES:]
    # 去重索引单独保留：消息被截断后旧 request_id 仍必须被认出来（绝不重放）。
    requests = doc.get("requests") or {}
    while len(requests) > KEEP_REQUESTS:
        requests.pop(next(iter(requests)))
    doc["requests"] = requests
    doc["updated_ms"] = _now_ms()
    conn.execute(
        "INSERT INTO meta(key, value, updated_ms) VALUES(?, ?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_ms=excluded.updated_ms",
        (META_KEY, json.dumps(doc, ensure_ascii=False, separators=(",", ":")), doc["updated_ms"]),
    )


def _boot(doc: dict) -> bool:
    """进程启动后第一次访问：把重启前没走完的消息标成 unknown，绝不重放。"""
    changed = False
    for message in doc["messages"]:
        if type(message) is not dict:
            continue
        if message.get("status") in PENDING_STATUSES:
            message["status"] = "unknown"
            message["error"] = "服务重启前这一条没有走完，结果未知；没有替你重发。"
            changed = True
    return changed


def _prepare(conn, doc: dict) -> dict:
    """懒触发的启动清扫（第一次访问/第一次写入时各跑一次）：不重放任何东西。

    只有清扫真的落盘成功后才算做完：写失败就保持未做，下一次访问会重试恢复。
    """
    global _BOOTED
    if _BOOTED:
        return doc
    if _boot(doc):
        _save(conn, doc)
    _BOOTED = True
    return doc


def _read() -> dict:
    with _LOCK:
        with db.tx() as conn:
            return _prepare(conn, _load(conn))


# --------------------------------------------------------------------------- #
# 对外形状
# --------------------------------------------------------------------------- #

def _attachment_public(attachment: dict) -> dict:
    att_id = str(attachment.get("id") or "")
    return {
        "id": att_id,
        "name": attachment.get("name") or "",
        "kind": attachment.get("kind") or "file",
        "mime": attachment.get("mime") or "",
        "size": int(attachment.get("size") or 0),
        "url": f"/api/zb/private-chat/attachments/{att_id}",
    }


def message_public(doc: dict, message: dict) -> dict:
    attachments = doc.get("attachments") or {}
    return {
        "id": message.get("id") or "",
        "role": message.get("role") or "system",
        "text": message.get("text") or "",
        "created_ms": int(message.get("created_ms") or 0),
        "status": message.get("status") or "unknown",
        "error": message.get("error") or "",
        "attachments": [
            _attachment_public(attachments[att_id])
            for att_id in (message.get("attachments") or [])
            if att_id in attachments
        ],
    }


def _public(doc: dict, message: dict) -> dict:
    return message_public(doc, message)


def list_messages(limit: int = API_MESSAGES) -> list[dict]:
    doc = _read()
    messages = [m for m in doc["messages"] if type(m) is dict]
    keep = max(0, min(int(limit or 0), KEEP_MESSAGES))
    return [_public(doc, m) for m in messages[-keep:]] if keep else []


def snapshot() -> dict:
    doc = _read()
    return {
        "ok": True,
        "where": WHERE,
        "messages": [_public(doc, m) for m in doc["messages"][-API_MESSAGES:] if type(m) is dict],
        "updated_ms": int(doc.get("updated_ms") or 0),
    }


# --------------------------------------------------------------------------- #
# 附件：上传登记 / 读取 / 受控源
# --------------------------------------------------------------------------- #

def _kind_for(name: str, mime: str) -> str:
    if mime.startswith("image/"):
        return "image"
    if mime.startswith("audio/"):
        return "audio"
    if mime.startswith("video/"):
        return "video"
    return "file"


_MIME_DEFAULTS = {"image": "image/png", "audio": "audio/wav",
                  "video": "video/mp4", "file": "application/octet-stream"}


def _mime_for(kind: str, name: str) -> str:
    """kind 已由调用方确定；后缀猜出的类型必须同族，否则用 kind 的可靠默认值。"""
    guess = mimetypes.guess_type(name)[0] or ""
    if guess and (kind == "file" or guess.startswith(kind + "/")):
        return guess
    return _MIME_DEFAULTS.get(kind, "application/octet-stream")


def allocate_attachment(name: object) -> dict:
    """校验文件名，返回 (登记信息, 待写临时文件)。写盘与登记由调用方按顺序完成。"""
    if type(name) is not str or not file_url.valid_name(name):
        raise ValueError("文件名不可用")
    mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
    kind = _kind_for(name, mime)
    att_id = uuid.uuid4().hex
    folder = _base() / "attachments" / att_id
    folder.mkdir(parents=True, mode=0o700)
    if file_url._linked(folder):
        shutil.rmtree(folder, ignore_errors=True)
        raise RuntimeError("attachment directory is a link")
    return {"id": att_id, "name": name, "kind": kind, "mime": mime,
            "folder": folder, "file": folder / "data.bin"}


def discard_attachment(att_id: str) -> None:
    if not ID_RE.fullmatch(str(att_id or "")):
        return
    folder = _base() / "attachments" / str(att_id)
    shutil.rmtree(folder, ignore_errors=True)


def register_attachment(entry: dict, size: int) -> dict:
    """上传写完后登记：只有登记过的 id 才能被消息引用/读取。"""
    att_id = entry["id"]
    rel = f"attachments/{att_id}/data.bin"
    with _LOCK:
        with db.tx() as conn:
            doc = _prepare(conn, _load(conn))
            doc["attachments"][att_id] = {
                "id": att_id, "name": entry["name"], "kind": entry["kind"],
                "mime": entry["mime"], "size": int(size), "storage": rel,
                "created_ms": _now_ms(),
            }
            _save(conn, doc)
    return _attachment_public(doc["attachments"][att_id])


def attachment(att_id: object) -> dict | None:
    if not ID_RE.fullmatch(str(att_id or "")):
        return None
    return (_read().get("attachments") or {}).get(str(att_id))


def attachment_public(att_id: object) -> dict | None:
    att = attachment(att_id)
    return _attachment_public(att) if att else None


def attachment_file(att_id: object) -> Path | None:
    """只按已登记 id 找文件；绝不接受路径入参。"""
    att = attachment(att_id)
    if att is None:
        return None
    storage = str(att.get("storage") or "")
    return _file_under(_base(), storage)


def controlled_source(path: object) -> Path | None:
    """受控既有文件（工具/voice 产出的真实路径），不复制、不改动。"""
    if not isinstance(path, (str, os.PathLike)):
        return None
    text = os.fspath(path)
    if type(text) is not str or not text.strip():
        return None
    candidate = Path(text)
    try:
        resolved = candidate.resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    if not resolved.is_file():
        return None
    paths = get_paths()
    for name in _SOURCE_ROOTS:
        try:
            root = Path(getattr(paths, name)).resolve()
        except (OSError, RuntimeError):
            continue
        if _inside(resolved, root) and _chain_ok(candidate, root):
            return resolved
    return None


# --------------------------------------------------------------------------- #
# 消息写入
# --------------------------------------------------------------------------- #

def _new_message(role: str, text: str, attachments: list[str], status: str) -> dict:
    return {
        "id": uuid.uuid4().hex,
        "role": role,
        "text": text,
        "created_ms": _now_ms(),
        "status": status,
        "attachments": attachments,
    }


def _append_message(role: str, text: str, attachment_ids=(), status="confirmed",
                    error: str = "") -> tuple[dict, dict]:
    with _LOCK:
        with db.tx() as conn:
            doc = _prepare(conn, _load(conn))
            message = _new_message(role, text, list(attachment_ids or ()), status)
            if error:
                message["error"] = error
            doc["messages"].append(message)
            _save(conn, doc)
    return doc, message


def add_system(text: str, *, status: str = "confirmed") -> dict | None:
    """系统回执（打破“装听懂”的假象、发送失败等）：用户看得见，模型不当成用户发言。"""
    body = str(text or "").strip()
    if not body:
        return None
    doc, message = _append_message("system", body[:MAX_TEXT], status=status)
    return _public(doc, message)


def append_assistant(text: str, attachment_ids=(), *, reply_to: str = "") -> dict:
    json_id = str(reply_to or "").strip()
    with _LOCK:
        with db.tx() as conn:
            doc = _prepare(conn, _load(conn))
            # 不截断已生成的正文：界面自己滚动，静默截断会丢掉真实回复。
            message = _new_message("assistant", str(text or ""),
                                   list(attachment_ids or ()), "confirmed")
            if json_id:
                message["reply_to"] = json_id
            doc["messages"].append(message)
            _save(conn, doc)
    return _public(doc, message)


def plain_message_ids(conn) -> set[str]:
    """只据服务端存档确认无附件；旧消息无存档时仍可经完整查阅读取。"""
    return {m["id"] for m in _load(conn)["messages"]
            if isinstance(m, dict) and m.get("role") == "user" and m.get("attachments") == []
            and isinstance(m.get("id"), str) and ID_RE.fullmatch(m["id"])}


def mark_text_seen(conn, message_ids: set[str]) -> None:
    """与收件行同一写事务；不用独立事务或嵌套锁，不改运行中或已有结果。"""
    doc = _load(conn)
    changed = False
    for m in doc["messages"]:
        if (isinstance(m, dict) and m.get("role") == "user" and m.get("status") == "queued"
                and m.get("id") in message_ids and m.get("attachments") == []):
            m["status"] = "seen"
            changed = True
    if changed:
        _save(conn, doc)


def note_status(message_id: object, status: str, error: str = "") -> None:
    """按消息 id 更新用户消息状态；只改 role=user 的记录。"""
    mid = str(message_id or "")
    if not mid or status not in USER_STATUSES:
        return
    with _LOCK:
        with db.tx() as conn:
            doc = _prepare(conn, _load(conn))
            for message in doc["messages"]:
                if type(message) is dict and message.get("id") == mid and message.get("role") == "user":
                    message["status"] = status
                    if error:
                        message["error"] = str(error)[:500]
                    elif status in ("replied", "silent"):
                        message["error"] = ""
                    _save(conn, doc)
                    break


def note_status_for_turn(where: object, message_ids, status: str, error: str = "") -> None:
    """loop 收尾用：只处理本会话的用户消息。"""
    if not is_local(where) or status not in USER_STATUSES:
        return
    for mid in message_ids or ():
        note_status(mid, status, error)


_DELIVERED: contextvars.ContextVar[list[str] | None] = contextvars.ContextVar(
    "private_chat_delivered", default=None)


@contextlib.contextmanager
def delivery_scope(active: bool):
    """一轮对话的范围：本地时放一个共享 list，三个 send 真实落盘后往里记 id。

    tracker 线程继承同一个 Context，工具线程 append 后 loop 能看见；非本地显式置 None，
    免得继承到外层的旧 list。结束无论成功失败都 reset。
    """
    token = _DELIVERED.set([] if active else None)
    try:
        yield
    finally:
        _DELIVERED.reset(token)


def delivery_confirmed() -> bool:
    """本轮（delivery_scope 内）有没有真的往本地私聊落过一条。"""
    return bool(_DELIVERED.get())


def _mark_delivered(message_id: object) -> None:
    box = _DELIVERED.get()
    if box is not None and type(message_id) is str and message_id:
        box.append(message_id)


def _attachment_ids_for(doc: dict, att_ids: object) -> list[str]:
    if att_ids is None:
        return []
    if type(att_ids) not in (list, tuple) or len(att_ids) > MAX_ATTACHMENTS_PER_MESSAGE:
        raise ValueError("附件数量不对")
    out = []
    for att_id in att_ids:
        if type(att_id) is not str or att_id not in doc["attachments"]:
            raise ValueError(f"未知附件：{att_id!r}")
        if att_id not in out:
            out.append(att_id)
    return out


def _incoming_text(text: str, names: list[str]) -> str:
    if text:
        return text
    return "（发来附件：" + "、".join(names) + "）"


def _payload_hash(text: str, raw_attachments: list) -> str:
    blob = json.dumps([text, list(raw_attachments)], ensure_ascii=False,
                      separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def _find_user_message(doc: dict, message_id: str) -> dict | None:
    for message in doc["messages"]:
        if type(message) is dict and message.get("role") == "user" and message.get("id") == message_id:
            return message
    return None


def create_user_message(text: str, attachment_ids=(), *, request_id: str = "") -> dict:
    """落盘 -> 返回待提交的 incoming（由 API 立即交给 loop.submit）。

    返回 {ok, message, incoming, credential, duplicate, status/code/为什么}。
    同一个 request_id 只入队一次：内容相同给既有消息，内容不同 409，绝不重放。
    """
    if type(text) is not str:
        return {"ok": False, "code": 400, "为什么": "文本必须是字符串"}
    text = text.strip()
    if len(text) > MAX_TEXT:
        return {"ok": False, "code": 400, "为什么": "文本太长了"}
    if type(request_id) is not str:
        return {"ok": False, "code": 400, "为什么": "request_id 必须是字符串"}
    request_id = request_id.strip()
    if not request_id:
        return {"ok": False, "code": 400, "为什么": "缺 request_id"}
    if not REQUEST_RE.fullmatch(request_id):
        return {"ok": False, "code": 400, "为什么": "request_id 不可用"}
    raw_attachments = [] if attachment_ids is None else attachment_ids
    if type(raw_attachments) not in (list, tuple) or len(raw_attachments) > MAX_ATTACHMENTS_PER_MESSAGE:
        return {"ok": False, "code": 400, "为什么": "附件数量不对"}
    for att_id in raw_attachments:
        if type(att_id) is not str or not ID_RE.fullmatch(att_id):
            return {"ok": False, "code": 400, "为什么": "附件 id 不可用"}
    if not text and not raw_attachments:
        return {"ok": False, "code": 400, "为什么": "文本和附件至少要有一个"}
    payload_hash = _payload_hash(text, raw_attachments)

    uid = str(persona.master_uid() or "").strip()
    if not uid:
        return {"ok": False, "code": 409, "status": "no_master",
                "为什么": "还没有配置主人，不能开本地私聊"}

    with _LOCK:
        with db.tx() as conn:
            doc = _prepare(conn, _load(conn))
            seen = doc["requests"].get(request_id)
            if seen is not None:
                if not isinstance(seen, dict) or seen.get("h") != payload_hash:
                    return {"ok": False, "code": 409, "status": "reused",
                            "为什么": "这个 request_id 已经用在别的内容上了"}
                old = _find_user_message(doc, str(seen.get("id") or ""))
                if old is not None:
                    return {"ok": True, "duplicate": True, "message": _public(doc, old)}
                return {"ok": True, "duplicate": True, "message": {
                    "id": str(seen.get("id") or ""), "role": "user", "text": text,
                    "created_ms": int(seen.get("created_ms") or 0), "status": "unknown",
                    "error": "这条消息已经不在最近记录里了，但不会重复发送。",
                    "attachments": []}}

            try:
                att_ids = _attachment_ids_for(doc, raw_attachments)
            except ValueError as exc:
                return {"ok": False, "code": 400, "为什么": str(exc)}

            names = [str((doc["attachments"].get(a) or {}).get("name") or "") for a in att_ids]
            body = _incoming_text(text, names)
            ts_ms = _now_ms()
            message_id = uuid.uuid4().hex
            credential = message_provenance.issue_local(
                text=body, ts_ms=ts_ms, message_id=message_id)
            if credential is None:
                return {"ok": False, "code": 409, "status": "no_master",
                        "为什么": "服务端不能确认主人身份，拒绝本地消息"}

            payload = credential.payload
            incoming = {
                "where": payload[0], "uid": payload[1], "text": payload[2],
                "名字": payload[3], "是群": payload[4], "at_me": payload[5],
                "ts_ms": payload[6], "message_id": payload[7],
                "attachment_ids": att_ids,
            }
            message = _new_message("user", text if text else body, att_ids, "queued")
            message["id"] = message_id
            message["request_id"] = request_id
            doc["messages"].append(message)
            doc["requests"][request_id] = {"id": message_id, "h": payload_hash,
                                           "created_ms": message["created_ms"]}
            _save(conn, doc)
            result = {"ok": True, "message": _public(doc, message),
                      "incoming": incoming, "credential": credential}
    return result


def reject_incoming(incoming: dict, why: str = "") -> None:
    """loop 拒收/没接住时用：用户消息保留可见并明确失败，绝不自动重发。"""
    mid = str((incoming or {}).get("message_id") or "")
    note_status(mid, "error", why or "服务没有接住这条消息（排队失败），没有自动重发。")


# --------------------------------------------------------------------------- #
# 与 loop 的接口
# --------------------------------------------------------------------------- #

@contextlib.contextmanager
def _local_execution(context: object = None):
    """ASR 需要 execution + operation；正常在 loop 线程里已经有绑定。"""
    if execution.current() is not None:
        yield
        return
    ctx = None
    if context is not None:
        try:
            uid = str(persona.master_uid() or "").strip()
            if uid:
                ctx = context.permission(uid, WHERE)
        except Exception:  # noqa: BLE001 - 权限构造失败就按无权限处理
            ctx = None
    if ctx is None:
        yield
        return
    with execution.bind(ctx):
        yield


def _transcribe(att: dict, path: Path) -> tuple[str, str]:
    """本机离线转写：复用 video_watch 的同一套 _asr/_run/FFmpeg 和 gate 预算。"""
    size = int(att.get("size") or path.stat().st_size)
    if size > MAX_ASR_BYTES:
        return "", "asr_too_large"
    from . import video_watch
    stage = None
    try:
        stage = _base() / "tmp" / uuid.uuid4().hex
        stage.mkdir(parents=True, mode=0o700)
        shutil.copyfile(path, stage / "media.bin")
        segments, status = video_watch._asr(stage, 0.0, 3600.0)
        heard = "".join(str(s.get("text") or "") for s in segments).strip()
        if heard:
            return heard, status or "asr"
        return "", status or "asr_empty"
    except Exception as exc:  # noqa: BLE001 - 转写失败是正常结果，必须回执给界面
        return "", f"asr_failed:{type(exc).__name__}"
    finally:
        if stage is not None:
            shutil.rmtree(stage, ignore_errors=True)


def prepare_incoming(incoming: object, *, uid: str = "", where: str = "",
                     context: object = None) -> list[str]:
    """loop._prepare_item 调：只给本地附件补提示行；图片另行走 vision。

    附件只认“已验证 message_id 对应的已持久消息”，不信 incoming 里后来的 attachment_ids；
    并且要求当前轮 Credential 就是这个本地会话，避免 QQ 场景被塞进本地附件。
    """
    if not is_local(where) or type(incoming) is not dict:
        return []
    credential = message_provenance.current.get()
    if credential is None or credential.payload[0] != WHERE:
        return []
    if uid and credential.payload[1] != str(uid):
        return []
    mid = str(incoming.get("message_id") or "")
    if not ID_RE.fullmatch(mid):
        return []
    doc = _read()
    message = _find_user_message(doc, mid)
    if message is None:
        return []
    ids = [a for a in (message.get("attachments") or [])
           if type(a) is str and a in doc["attachments"]]
    if not ids:
        return []
    lines = []
    for att_id in ids[:MAX_ATTACHMENTS_PER_MESSAGE]:
        att = attachment(att_id)
        path = attachment_file(att_id)
        if att is None or path is None:
            lines.append("【本地附件】有一个附件读不出来，不要猜测它的内容。")
            continue
        name, kind = str(att.get("name") or ""), str(att.get("kind") or "file")
        if kind == "image":
            lines.append(f"【本地图片】{name}（图片，界面上可预览）；图片内容由图片通道单独提供，不要猜测。")
        elif kind == "video":
            lines.append(f"【本地视频】{name}（视频）：{path}（本地受控文件，可用 open_video(path=...) 看）")
        elif kind == "audio":
            with _local_execution(context):
                heard, status = _transcribe(att, path)
            if heard:
                lines.append(f"【本地语音】{name}（音频，本机离线转写）：{heard}")
            else:
                add_system(f"语音附件 {name} 没能转写（{status}）；这轮没有听懂它，"
                           f"附件仍可在界面上播放。", status="error")
                lines.append(f"【本地语音】{name} 转写失败（{status}）；不要假装听懂了，"
                             f"附件仍可在界面上播放。")
        else:
            lines.append(f"【本地文件】{name}（文件）：{path}（本地受控文件，可用 read_document 打开）")
    return lines


def image_urls(where: object, message_id: object) -> list[str]:
    """本轮用户消息里的图片，给 vision 的本地 scheme；最多两张。"""
    if not is_local(where):
        return []
    mid = str(message_id or "")
    if not mid:
        return []
    doc = _read()
    for message in doc["messages"]:
        if type(message) is dict and message.get("role") == "user" and message.get("id") == mid:
            out = []
            for att_id in message.get("attachments") or []:
                att = (doc.get("attachments") or {}).get(att_id) or {}
                if att.get("kind") == "image":
                    out.append(ATTACHMENT_URL_SCHEME + str(att_id))
            return out[:MAX_IMAGES_PER_TURN]
    return []


def is_local_attachment_url(url: object) -> bool:
    if type(url) is not str or not url.startswith(ATTACHMENT_URL_SCHEME):
        return False
    return ID_RE.fullmatch(url[len(ATTACHMENT_URL_SCHEME):]) is not None


def stage_local_attachment(url: object, check) -> Path:
    """vision 用：把已登记的本地图片复制成“只含 payload 的临时目录”再给它处理。

    只在可信的本地执行上下文里解析 id；原图绝不删，失败时清掉临时副本。
    """
    if not is_local_attachment_url(url):
        raise ValueError("not a local attachment url")
    ctx = execution.current()
    if ctx is None or ctx.where_key != WHERE:
        raise PermissionError("local attachment is only readable in the local private chat")
    credential = message_provenance.current.get()
    if credential is None or credential.payload[0] != WHERE:
        raise PermissionError("local attachment needs the current local message")
    att_id = url[len(ATTACHMENT_URL_SCHEME):]
    att = attachment(att_id)
    if att is None or att.get("kind") != "image":
        raise ValueError("local attachment not found")
    source = attachment_file(att_id)
    if source is None:
        raise ValueError("local attachment not found")
    if source.stat().st_size > MAX_IMAGE_BYTES:
        raise ValueError("image_size_limit")
    check()
    folder = _base() / "tmp" / f"preview-{uuid.uuid4().hex}"
    folder.mkdir(parents=True, mode=0o700)
    staged = folder / "payload"
    try:
        shutil.copyfile(source, staged)
        check()
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    return staged


def read_image(attachment_id: object) -> bytes:
    """仅本地执行上下文、主人本轮可用；返回原图字节（不写、不删）。"""
    ctx = execution.current()
    token = outbound_gate.current_operation()
    if ctx is None or ctx.where_key != WHERE or ctx.memory_scope != "session" or token is None:
        raise PermissionError("only the local private chat owner may read its images")
    token.gate.check(token)
    ctx.budget.check()
    if not ID_RE.fullmatch(str(attachment_id or "")):
        raise ValueError("invalid attachment id")
    att = attachment(attachment_id)
    if att is None or att.get("kind") != "image":
        raise ValueError("image attachment not found")
    path = attachment_file(attachment_id)
    if path is None:
        raise ValueError("image attachment not found")
    if path.stat().st_size > MAX_IMAGE_BYTES:
        raise ValueError("image_size_limit")
    return path.read_bytes()


# --------------------------------------------------------------------------- #
# 发送（唯一入口：loop.speak / 工具 / TTS 都走这里）
# --------------------------------------------------------------------------- #

def _master_uid() -> str:
    try:
        return str(persona.master_uid() or "").strip()
    except Exception:  # noqa: BLE001 - 读不到就按未配置处理
        return ""


def _blocked(why: str) -> dict:
    return {"ok": False, "status": "blocked", "emitted": False, "text": why,
            "为什么": why, "说了": [], "payload": {}}


def _failure(why: str) -> dict:
    return {"ok": False, "status": "rejected", "emitted": False, "text": why,
            "为什么": why, "说了": [], "payload": {}}


def _active_operation(where: object) -> bool:
    """Transport availability is not evidence of an incoming owner instruction."""
    if _SHUTDOWN or not is_local(where):
        return False
    if not _master_uid():
        return False
    token = outbound_gate.current_operation()
    if token is None:
        return False
    try:
        token.gate.check(token)
        return True
    except Exception:  # noqa: BLE001 - 关门/撤销一律当不能发
        return False


def can_send(where: object) -> bool:
    if execution.job_owner(execution.current()) is not None:
        return _active_operation(where) and execution.explicit_destination(WHERE)
    return local_turn_active(where)


def local_turn_active(where: object) -> bool:
    """Legacy local turn; owner actions must additionally check a real local credential."""
    if not _active_operation(where):
        return False
    try:
        from . import qq
        current = qq._cv_where.get()
    except Exception:  # noqa: BLE001
        current = ""
    if current != WHERE:
        return False
    credential = message_provenance.current.get()
    if credential is not None and credential.payload[0] != WHERE:
        return False
    ctx = execution.current()
    if ctx is not None and ctx.where_key != WHERE:
        return False
    return True


def _reply_ref(reply_to: object) -> tuple[bool, str]:
    """reply_to 是本会话里已经登记的消息 id（不是 where，更不是 QQ 目标）。"""
    if reply_to is None or reply_to == "":
        return True, ""
    if type(reply_to) is not str:
        return False, ""
    ref = reply_to.strip()
    if not ID_RE.fullmatch(ref):
        return False, ""
    try:
        doc = _read()
    except StateError:
        return False, ""
    for message in doc["messages"]:
        if type(message) is dict and message.get("id") == ref:
            return True, ref
    return False, ""


def _confirmed(message: dict, text: str, attachment_name: str = "") -> dict:
    _mark_delivered(message.get("id"))
    spoken = [text] if text else (
        [] if not attachment_name else [f"已把 {attachment_name} 写进本地私聊。"])
    return {
        "ok": True,
        "status": "confirmed",
        "emitted": True,
        "text": "已确认写入本地私聊。",
        "为什么": "已确认写入本地私聊。",
        "说了": [text] if text else [],
        "payload": {"message_id": message["id"], "段数": 1, "已确认段": spoken},
    }


def send_text(where: object, text: object, *, reply_to: str = "",
              detailed: bool = False) -> dict | bool:
    """本地私聊的发送：精确 where + 现存 operation + 主人已配置才写。

    detailed=True 返回 receipt dict（loop.speak 用）；False 返回 bool（旧调用者习惯）。
    正文不截断：界面自己滚动，静默截断等于丢回复。
    """
    body = str(text or "").strip()
    if not body:
        return _blocked("没有要发的文本") if detailed else False
    if not can_send(where):
        return _blocked("本地私聊当前不可发送（没有轮到这一轮，或主人未配置）") if detailed else False
    ok, ref = _reply_ref(reply_to)
    if not ok:
        return _failure("reply_to 必须是本会话内已登记的消息 id") if detailed else False
    try:
        # 真实的关停保护：permit 只短暂记 inflight（可嵌套），退出递减；
        # 服务停止会等待这里写完，而不是“查过就放行”的假原子。
        with outbound_gate.permit(), _LOCK:
            from . import commitments
            if not commitments.preflight(where):
                return _blocked("本次反馈的约定或依据已失效，未写入本地私聊。") if detailed else False
            message = append_assistant(body, reply_to=ref)
    except GateClosed:
        return _blocked("本地私聊的操作刚被关停，这条没有发送") if detailed else False
    except Exception as exc:  # noqa: BLE001 - 落盘失败也要给回执，不能假成功
        return (_failure(f"本地私聊没能写入：{type(exc).__name__}")
                if detailed else False)
    return _confirmed(message, body) if detailed else True


def _attachment_kind(kind: object, path: Path) -> str:
    text = str(kind or "").strip().lower()
    if text in ("image", "audio", "video", "file"):
        return text
    guess = mimetypes.guess_type(path.name)[0] or ""
    return _kind_for(path.name, guess)


def send_attachment(where: object, path: object, kind: object, name: str = "",
                    *, reply_to: str = "") -> dict:
    """把受控文件复制进私聊附件区并 append 一条 assistant 消息（统一 dict receipt）。"""
    if not is_local(where):
        return _blocked("不是本地私聊")
    if not can_send(where):
        return _blocked("本地私聊当前不可发送（没有轮到这一轮，或主人未配置）")
    source = controlled_source(path)
    if source is None:
        return _failure("附件必须是受控目录里的既有文件")
    ok, ref = _reply_ref(reply_to)
    if not ok:
        return _failure("reply_to 必须是本会话内的引用")
    display = str(name or "").strip() or source.name
    if not file_url.valid_name(display):
        display = f"附件{source.suffix or ''}"
    storage_kind = _attachment_kind(kind, source)
    entry = None
    try:
        with outbound_gate.permit():
            entry = allocate_attachment(display)
            entry["kind"] = storage_kind
            entry["mime"] = _mime_for(storage_kind, display)
            shutil.copyfile(source, entry["file"])
            public = register_attachment(entry, entry["file"].stat().st_size)
            message = append_assistant("", [public["id"]], reply_to=ref)
    except GateClosed:
        if entry is not None:
            discard_attachment(entry["id"])
        return _blocked("本地私聊的操作刚被关停，这个附件没有发送")
    except (OSError, ValueError, RuntimeError) as exc:
        if entry is not None:
            discard_attachment(entry["id"])
        return _failure(f"附件没能写进私聊：{type(exc).__name__}")
    receipt = _confirmed(message, "", display)
    receipt["attachment"] = public
    return receipt


def send_bytes(where: object, data: bytes, kind: object, name: str = "",
               mime: str = "", *, reply_to: str = "") -> dict:
    """send_attachment 的内存版（本地 TTS WAV 等），同样落盘后 append。"""
    if not is_local(where):
        return _blocked("不是本地私聊")
    if not can_send(where):
        return _blocked("本地私聊当前不可发送（没有轮到这一轮，或主人未配置）")
    if not isinstance(data, (bytes, bytearray, memoryview)) or not data:
        return _failure("附件内容为空")
    display = str(name or "").strip() or "附件"
    if not file_url.valid_name(display):
        return _failure("附件名不可用")
    ok, ref = _reply_ref(reply_to)
    if not ok:
        return _failure("reply_to 必须是本会话内已登记的消息 id")
    storage_kind = _attachment_kind(kind, Path(display))
    entry = None
    try:
        with outbound_gate.permit():
            entry = allocate_attachment(display)
            entry["kind"] = storage_kind
            entry["mime"] = (mime.strip() if type(mime) is str and mime.strip()
                             else _mime_for(storage_kind, display))
            entry["file"].write_bytes(bytes(data))
            public = register_attachment(entry, len(data))
            message = append_assistant("", [public["id"]], reply_to=ref)
    except GateClosed:
        if entry is not None:
            discard_attachment(entry["id"])
        return _blocked("本地私聊的操作刚被关停，这个附件没有发送")
    except (OSError, ValueError, RuntimeError) as exc:
        if entry is not None:
            discard_attachment(entry["id"])
        return _failure(f"附件没能写进私聊：{type(exc).__name__}")
    receipt = _confirmed(message, "", display)
    receipt["attachment"] = public
    return receipt


# --------------------------------------------------------------------------- #
# 生命周期 / 失败收尾
# --------------------------------------------------------------------------- #

def boot() -> None:
    """服务启动时调用一次（也会被第一次访问懒触发）。"""
    _read()


def shutdown() -> None:
    """只改进程内状态：之后所有发送一律 blocked，已入队的东西不重放。"""
    global _SHUTDOWN
    _SHUTDOWN = True
