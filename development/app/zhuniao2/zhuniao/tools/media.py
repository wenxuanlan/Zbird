"""看家当的工具：表情包、图库、文件箱。

她说「我发你个表情」之前得先看得见自己有什么——这就是这几个工具的用处。
真正发出去走 qq（LLBot 直连），不再经命令信箱。
"""

from __future__ import annotations

import urllib.parse
import urllib.request
from contextlib import nullcontext
from pathlib import Path
from typing import Any

from .. import execution, faces, file_url, gallery, humanize
from ..config import get_config
from ..db import bump_stat
from ..paths import get_paths, media_file
from ..textutil import now_ms, truncate
from . import Param, register

IMAGE_EXT = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"}
VIDEO_EXT = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v", ".flv", ".wmv"}
AUDIO_EXT = {".mp3", ".wav", ".ogg", ".m4a", ".flac", ".aac", ".opus", ".amr", ".silk"}


def _attachment_kind(path: Path) -> str:
    """Local attachment kind from suffix; unknown stays a generic file."""
    suffix = Path(path).suffix.lower()
    if suffix in VIDEO_EXT:
        return "video"
    if suffix in AUDIO_EXT:
        return "audio"
    return "file"


def _tool_dir(name: str) -> Path:
    """工具自己的落盘目录（workspace_dir/<name>）；沿根拒链接，绝不顺着链接写出工作区。"""

    base = get_paths().workspace_dir / name
    if any(file_url._linked(p) for p in (base, *base.parents)):
        raise ValueError("下载目录沿路径是链接，拒绝写入")
    base.mkdir(parents=True, exist_ok=True)
    return base


def _send_once(send, *args, **kwargs):
    """Keep known admission denial separate from an ambiguous legacy receipt."""
    from .. import outbound_gate, execution

    try:
        with outbound_gate.operation_scope() as token:
            token.gate.check(token)
            try:
                result = send(*args, **kwargs)
            except (outbound_gate.GateClosed, execution.BudgetExceeded):
                raise
            except Exception:
                result = None
            if isinstance(result, dict) and "status" in result and "ok" in result:
                return result, None if result["ok"] is True and result["status"] == "confirmed" else result
            if hasattr(result, "receipt"):
                receipt = result.receipt()
                return receipt, receipt if not receipt["ok"] else None
            # 未带确认契约的旧返回值不能凭真值/文字反推外发成功。
            return result, {"ok": False, "status": "unknown", "error_code": "qq_result_unknown",
                            "text": "未取得发送确认；结果未知，可能已发送。禁止自动重试，请先核实。"}
    except outbound_gate.GateClosed:
        from .. import qq
        where = (qq._send_target(str(args[0]), kwargs) if args and str(args[0]).startswith('upload_')
                 else str(args[0]) if args and qq.split_where(str(args[0]))[0] else None)
        if where:
            qq._sent_event(where, "blocked", action="media_send")
        return None, {"ok": False, "status": "blocked", "text": "发送门禁已关闭，本次未提交。"}


def _record_sent(where_key: str, text: str, *, mark: bool = True) -> str:
    from .. import advisor

    try:
        # The QQ gateway already settled quota, independently of this message ledger.
        advisor.record_outgoing(where_key, text)
    except Exception:
        return "（已取得发送确认，但本地记账异常；勿重发。）"
    return ""


@register(
    "see_faces",
    "翻一眼自己的表情包库（要发之前先看一眼，挑得出才发）。"
    "表情包是你的语气、不是内容——心情到位了就用它，比多打十个字都直接。"
    "返回的 #编号 是本地表情库编号，不是 QQ 编号；要发指定一张就调用 send_sticker(face_id=编号)，"
    "只在正文写 [编号] 不会发图。",
    [Param("keyword", "string", "按标签/说明找"),
     Param("limit", "int", "看几张", default=20)],
    scope="表情",
)
def see_faces(keyword: str = "", limit: int = 20) -> dict[str, Any]:
    n = max(1, min(40, int(limit or 20)))
    items = faces.library(keyword=keyword, limit=n)
    if not items:
        return "我手上还没有表情包。" + (f"（找「{keyword}」没找到）" if keyword else "")
    lines = [f"我手上有 {faces.stats()['总数']} 张，看这 {len(items)} 张"
             f"（发指定的一张：send_sticker(face_id=编号)，本地编号不是 QQ 编号）："]
    for f in items:
        tags = str(f["tags"] or "").replace(",", "/")
        lines.append(f"- #{f['id']} [{tags}] {truncate(str(f['summary']) or Path(str(f['local_file'])).name, 40)}（用过 {f['use_count']} 次）")
    return "\n".join(lines)


@register(
    "remove_sticker",
    "把一张表情包从自己的表情库里删掉——只移除库记录，不删除原图片文件，记录不可恢复。"
    "按 see_faces 返回的 #编号 指定（本地表情库编号，不是 QQ 编号）；一次一张，"
    "不支持按关键词模糊删或批量删。删掉后这个编号不能再检索或发送。",
    [Param("face_id", "integer", "see_faces 返回的本地表情库编号（#编号）；不是 QQ 表情编号。", required=True)],
    scope="表情",
    danger=True,
)
def remove_sticker(face_id: int | None = None) -> dict[str, Any]:
    if type(face_id) is not int or face_id <= 0:
        return {"ok": False, "text": "表情编号无效：必须是正整数（本地表情库编号）。"}
    if not faces.remove(face_id, delete_file=False):
        return {"ok": False, "text": f"未找到编号 {face_id} 的表情。"}
    return {"ok": True,
            "text": f"已从表情库移除 #{face_id}：仅移除了库记录，未删除原图片文件；这条记录不可恢复，编号不能再检索或发送。",
            "payload": {"id": face_id}}


@register(
    "see_gallery",
    "看看自己图库里攒了什么。",
    [Param("keyword", "string", "找什么"),
     Param("limit", "int", "看几张", default=12)],
    scope="图库",
)
def see_gallery(keyword: str = "", limit: int = 12) -> dict[str, Any]:
    items = gallery.listing(keyword=keyword, limit=max(1, min(40, int(limit or 12))))
    if not items:
        return "图库还是空的。"
    lines = [f"图库里有 {gallery.stats()['总数']} 张（本次仅列元数据，不附图片；用 read_image(source='#ID') 主动查看）："]
    for g in items:
        lines.append(f"- #{g['id']} [{g['kind']}] {Path(str(g['file'])).name}｜{truncate(str(g['reason']), 40)}")
    return "\n".join(lines)


@register(
    "save_to_gallery",
    "把一张图存进自己的图库（截的、下的、别人给的都行）。",
    [Param("path", "string", "图片路径", required=True),
     Param("reason", "string", "为什么存它"),
     Param("kind", "string", "类别：图｜梗图｜截图｜照片", default="图")],
    scope="图库",
)
def save_to_gallery(path: str, reason: str = "", kind: str = "图") -> dict[str, Any]:
    p = Path(str(path))
    if not p.exists():
        return {"ok": False, "text": f"找不到这个文件：{path}"}
    gid = gallery.add(p, reason=reason, kind=kind or "图")
    if not gid:
        return {"ok": False, "text": "这张没存进去（格式不支持或者读不了）。"}
    return {"text": f"存进图库了（#{gid}）。", "payload": {"id": gid}}


def _private_original(path, where):
    # The raw desktop store does not become a public export by changing the active input.
    from .. import private_chat
    if private_chat.is_local(where):
        return False
    root = get_paths().workspace_dir / "private-chat"
    return path.absolute().is_relative_to(root.absolute()) or path.resolve().is_relative_to(root.resolve())


def _media_address(where, source):
    """Addressing is independent of the source; preserve the local attachment boundary."""
    from .. import qq

    if not isinstance(where, str) or not where:
        return "", {"ok": False, "error_code": "invalid_where", "text": "必须明确指定收件会话 where，本次未提交。"}
    if qq.is_local(where) != qq.is_local(source) and not execution.explicit_destination(where):
        return "", {"ok": False, "error_code": "desktop_boundary", "text": "桌面附件只能发回桌面。"}
    if qq.is_local(where):
        return where, None
    kind, target = qq.split_where(where)
    try:
        ident = qq._strict_id(target) if kind else None
    except ValueError:
        ident = None
    if ident is None:
        return "", {"ok": False, "error_code": "invalid_where", "text": "请指定 group:群号 或 private:QQ号。"}
    return f"{kind}:{ident}", None


@register(
    "send_sticker",
    "发一张表情包——它是你的语气，不是内容：高兴、无语、累了、得意、委屈都有对应的一张。"
    "心情到位就发，别硬凑；同一轮最多一张；本工具只发表情包。"
    "要发 see_faces 里指定的一张，传 face_id=该本地编号（不是 QQ 编号）。"
    "发指定表情请调用本工具并传 face_id；不指定编号时仍可按 emotion 选择。"
    "正文不要用 [编号] 代替调用。明确指定 QQ 会话或本机私密对话 local:desktop；须已开启表情且库中有可用文件。",
    [Param("where", "string", "明确的收件地址 group:群号、private:QQ号 或 local:desktop", required=True),
     Param("emotion", "string", "想要什么情绪：开心｜无语｜疑惑｜生气｜委屈｜得意｜害羞｜打招呼｜累了｜认真｜吃饭｜爱心"),
     Param("face_id", "integer",
           "see_faces 返回的本地表情库编号（#编号）；不是 QQ 表情编号。传了就优先发这一张。")],
    scope="表情",
)
def send_sticker(emotion: str = "", *, face_id: int | None = None,
                 where: str = "", where_key: str = "") -> dict[str, Any]:
    from .. import qq

    where_key, error = _media_address(where, where_key)
    if error:
        return error
    kind, target_id = qq.split_where(where_key)
    if not (kind and target_id.isdigit()) and not qq.is_local(where_key):
        return {"ok": False, "text": "会话无效，本次未提交。"}
    if not get_config().get("face_enabled", True):
        return {"ok": False, "text": "这会儿不发表情包。"}
    ok_gate, why = humanize.face_gate(where_key)
    if not ok_gate:
        return {"ok": False, "text": f"先不发：{why}"}
    if face_id is not None:
        if type(face_id) is not int or face_id <= 0:
            return {"ok": False, "text": "表情编号无效：必须是正整数（本地表情库编号）。"}
        picked = faces.one("SELECT * FROM faces WHERE id=?", (face_id,))
        if not picked:
            return {"ok": False, "text": f"没有编号 {face_id} 的表情，本次未提交。"}
        if str(picked["status"]) not in (faces.STATUS_STOCK, faces.STATUS_USED):
            return {"ok": False, "text": f"编号 {face_id} 的表情不可发送（可能已弃用），本次未提交。"}
    else:
        picked = faces.pick(emotion, where_key=where_key)
        if not picked:
            return {"ok": False, "text": "翻了一圈没有合适的，那就算了。"}

    path = faces.file_path(str(picked["local_file"]))
    if not Path(path).is_file():
        return {"ok": False, "text": "表情文件不存在，本次未提交。"}
    _, error = _send_once(qq.send_image_sync, where_key, path, detailed=True)
    if error:
        return error
    warning = _record_sent(where_key, "[表情]")
    try:
        faces.mark_used(int(picked["id"]), where_key)
    except Exception:
        warning += "（表情使用记账异常，勿重发。）"
    name = truncate(str(picked["summary"]) or Path(str(picked["local_file"])).name, 30)
    return {"ok": True, "emitted": True, "text": f"发了张「{name}」。{warning}",
            "payload": {"id": picked["id"], "where": where_key}}


@register(
    "send_image",
    "发一张图（从图库或文件箱里挑）。必须显式指定收件会话，即使发给当前会话也要填 where；图片和配话发到同一会话。"
    "QQ 目标为 group:数字 或 private:数字。桌面私密对话 local:desktop 仅限受控目录内的可用图片文件。",
    [Param("path", "string", "图片路径（也可以给图库编号 #3）", required=True),
     Param("where", "string", "图片及配话的目标会话：group:数字、private:数字，或本机私密对话 local:desktop", required=True),
     Param("say", "string", "配一句话")],
    scope="图库",
)
def send_image(path: str, say: str = "", *, where: str = "", where_key: str = "") -> dict[str, Any]:
    from .. import qq

    if not isinstance(where, str) or not where:
        return {"ok": False, "error_code": "invalid_where", "text": "必须明确指定收件会话 where，本次未提交。"}
    local = qq.is_local(where)
    if not local:
        kind, target_id = qq.split_where(where)
        try:
            ident = qq._strict_id(target_id) if kind else None
        except ValueError:  # Oversized decimal input must still fail before touching a file.
            ident = None
        if ident is None:
            return {"ok": False, "error_code": "invalid_where", "text": "收件会话无效，本次未提交。"}
        where = f"{kind}:{ident}"
    if local != qq.is_local(where_key) and not execution.explicit_destination(where):
        return {"ok": False, "error_code": "desktop_boundary", "text": "未绑定有效的桌面发送动作，本次未提交。"}
    target = str(path).strip()
    if target.startswith("#") and target[1:].isdigit():
        g = gallery.get(int(target[1:]))
        if not g:
            return {"ok": False, "text": f"图库里没有 #{target[1:]}。"}
        target = str(media_file(get_paths().gallery_dir, str(g["file"])))
    p = Path(target)
    if not p.is_file() or p.suffix.lower() not in IMAGE_EXT:
        return {"ok": False, "text": f"发不了这个：{target}"}
    from .. import task_delivery
    if _private_original(p, where):
        return {"ok": False, "error_code": "desktop_boundary", "text": "桌面私密附件原件不能直接外发。"}
    if task_delivery.direct_conflict(p):
        return {"ok": False, "text": "这是约定的任务文件，请由原任务用 send_file 提交。"}
    from .. import loop as loop_mod

    _, error = _send_once(qq.send_image_sync, where, p, detailed=True)
    if error:
        return error
    warning = _record_sent(where, f"[图片] {p.name}")
    if str(say or "").strip():
        _, error = _send_once(loop_mod.speak_sync, where, str(say))
        if error:
            error["text"] = "图片已确认；配话：" + error["text"] + warning
            error["emitted"] = True
            error["payload"] = {**(error.get("payload") or {}), "where": where}
            return error
    return {"ok": True, "emitted": True, "payload": {"where": where},
            "text": f"发了：{p.name}" + (f"（配：{truncate(say, 40)}）" if say else "") + warning}


@register(
    "see_files",
    "看看文件箱里有什么（自己下过的、主人丢进来的）。",
    [Param("limit", "int", "看几个", default=15)],
    scope="文件",
)
def see_files(limit: int = 15) -> dict[str, Any]:
    cap = max(1, min(50, int(limit or 15)))
    remaining = cap
    boxes = [(get_paths().workspace_dir / "files", "文件箱"),
             (get_paths().filebox_dir, "旧文件箱（只读，未迁移）")]
    lines: list[str] = []
    for box, title in boxes:
        if remaining <= 0 or not box.exists():
            continue
        # 递归不跟随链接：链接文件/链接祖先一律不列出，也不读穿到根外。
        files = sorted([f for f in box.rglob("*")
                        if f.is_file() and not any(file_url._linked(p) for p in (f, *f.parents))],
                       key=lambda f: f.stat().st_mtime, reverse=True)
        if not files:
            continue
        lines.append(f"{title}（{box}）：")
        chunk = files[:remaining]
        for f in chunk:
            size = f.stat().st_size
            unit = f"{size / 1024:.0f} KB" if size < 1024 * 1024 else f"{size / 1024 / 1024:.1f} MB"
            lines.append(f"- {f.relative_to(box)}（{unit}）")
        remaining -= len(chunk)
    return "\n".join(lines) if lines else "文件箱是空的。"


@register(
    "download_file",
    "下一个文件到文件箱（图片、文档、音频都行）。",
    [Param("url", "string", "下载地址", required=True),
     Param("name", "string", "存成什么名字")],
    scope="文件",
)
def download_file(url: str, name: str = "") -> dict[str, Any]:
    max_mb = int(get_config().get("filebox_max_mb", 2048))
    target = str(url).strip()
    if not target.startswith("http"):
        return {"ok": False, "text": "这个不是下载地址。"}
    given = str(name or "").strip()
    if given and (Path(given).name != given or given in (".", "..")):
        # 只收单个文件名：不允许借 name 覆盖文件箱以外的任何路径。
        return {"ok": False, "text": "文件名只能是一个名字，不能带路径。", "error_code": "invalid_name"}
    fname = given or Path(urllib.parse.urlparse(target).path).name or f"下载_{now_ms()}"
    fname = "".join(ch for ch in fname if ch not in '\\/:*?"<>|').strip() or f"file_{now_ms()}"
    try:
        box = _tool_dir("files")
        dst = box / fname
        if file_url._linked(dst):
            return {"ok": False, "text": "同名目标是链接，拒绝覆盖。", "error_code": "linked_target"}
        with urllib.request.urlopen(urllib.request.Request(target, headers={"User-Agent": "zhuniao/2.0"}), timeout=120) as resp:
            length = int(resp.headers.get("Content-Length") or 0)
            if length and length > max_mb * 1024 * 1024:
                return {"ok": False, "text": f"这个文件太大（{length / 1024 / 1024:.0f} MB，上限 {max_mb} MB）。"}
            data = resp.read(max_mb * 1024 * 1024 + 1)
        if len(data) > max_mb * 1024 * 1024:
            return {"ok": False, "text": f"这个文件太大（超过 {max_mb} MB）。"}
        dst.write_bytes(data)
    except Exception as exc:  # noqa: BLE001 - 下载失败的原因要告诉模型
        return {"ok": False, "text": f"没下下来：{type(exc).__name__}: {exc}"}
    bump_stat("learnings")
    return {"text": f"下好了：{dst.name}（{len(data) / 1024:.0f} KB）", "payload": {"path": str(dst)}}


@register(
    "send_file",
    "发送本地文件或受控下载的HTTP(S)直链文件；name与url二选一，直链必须给display_name。"
    "明确指定 QQ 会话或本机私密对话 local:desktop；本地文件须在受控目录内，音视频也用本工具发送，播放取决于客户端格式支持。",
    [Param("where", "string", "指定 group:群号、private:QQ号 或 local:desktop；已绑定的任务交付按原约定，不另指定"),
     Param("name", "string", "本地文件名或路径（旧语义不变）"),
     Param("say", "string", "兼容参数；文件上传不另发配话"),
     Param("url", "string", "HTTP(S)直链；不可同时给name"),
     Param("display_name", "string", "直链必填的单文件展示名；不可含路径")],
    scope="文件",
)
def send_file(name: str = "", say: str = "", *, url: str = "", display_name: str = "",
              where: str = "", where_key: str = "") -> dict[str, Any]:
    from .. import execution, task_delivery
    if run := task_delivery.bound(execution.current()):
        if where and where != where_key:
            return {"ok": False, "error_code": "invalid_where", "text": "不能改变约定的任务交付目标。"}
        return task_delivery.submit(run, name, where_key, remote=bool(url or display_name))
    source = where_key
    where_key, error = _media_address(where, source)
    if error:
        return error
    if url != "" or display_name != "":
        return _send_url_file(name, say, url, display_name, where_key, source)

    if not isinstance(name, str) or not name or not isinstance(say, str):
        return {"ok": False, "text": "文件名和配话必须是字符串，且文件名不能为空。", "error_code": "invalid_file_arguments"}
    if name.lower().startswith(("http://", "https://")):
        return {"ok": False, "text": "name仅用于本地文件；直链请改用url并提供display_name。", "error_code": "unsupported_file_url"}
    p = Path(name)
    if not p.is_absolute():
        new_file = get_paths().workspace_dir / "files" / str(name)
        if new_file.exists() and not any(file_url._linked(x) for x in (new_file, *new_file.parents)):
            p = new_file
        else:
            p = get_paths().filebox_dir / str(name)
    if not p.is_file():
        return {"ok": False, "text": "不是可发送的本地文件（不存在或不是普通文件）。", "error_code": "invalid_local_file"}
    if _private_original(p, where_key):
        return {"ok": False, "error_code": "desktop_boundary", "text": "桌面私密附件原件不能直接外发。"}
    if task_delivery.direct_conflict(p):
        return {"ok": False, "text": "这份文件已登记交付，请由原任务核验并提交。"}
    from .. import advisor, qq

    kind, target = qq.split_where(where_key)
    if qq.is_local(where_key):
        _, error = _send_once(qq.send_attachment_sync, where_key, p, _attachment_kind(p), p.name, detailed=True)
        if error:
            return error
        warning = _record_sent(where_key, f"[文件] {p.name}", mark=False)
        return {"ok": True, "emitted": True, "text": f"本地私聊已接收文件：{p.name}" + warning}
    if kind not in ("group", "private"):
        return {"ok": False, "text": f"认不得这个会话：{where_key}", "error_code": "invalid_where"}
    try:
        target_id = int(target)
    except (TypeError, ValueError):
        return {"ok": False, "text": f"会话目标必须是数字：{where_key}", "error_code": "invalid_target"}
    params: dict[str, Any] = {"file": str(p)}
    params["group_id" if kind == "group" else "user_id"] = target_id
    _, error = _send_once(qq.call_sync, "upload_group_file" if kind == "group" else "upload_private_file", detailed=True, **params)
    if error:
        return error
    warning = _record_sent(where_key, f"[文件] {p.name}", mark=False)
    return {"ok": True, "emitted": True, "text": f"网关已接受文件提交：{p.name}" + warning}


def _send_url_file(name, say, url, display_name, where_key, source):
    from .. import execution, file_url, outbound_gate, qq
    from . import TOOLS

    if (not all(isinstance(v, str) for v in (name, say, url, display_name, where_key))
            or name or not url or not file_url.valid_name(display_name)):
        return {"ok": False, "error_code": "invalid_file_arguments", "text": "直链需url及单文件display_name，不能同时给本地name。"}
    kind, target = qq.split_where(where_key)
    local = qq.is_local(where_key)
    if not local and (kind not in ("group", "private") or not target.isdigit()):
        return {"ok": False, "error_code": "invalid_where", "text": "会话无效，本次未提交。"}
    context = execution.current()
    path = None
    submitted = False
    try:
        # An unbound direct Python call is not permission to initiate a download.
        if (context is None or context.where_key != source
                or not context.permits(TOOLS["send_file"]) or not qq.can_speak(where_key)):
            return {"ok": False, "status": "blocked", "text": "权限或发送策略阻断，未下载或提交。"}
        with outbound_gate.operation_scope() as token:
            def check():
                token.gate.check(token)
                return context.budget.check()

            check()
            path = file_url.download(url, _tool_dir("send-file"), check)
            check()
            if not context.permits(TOOLS["send_file"]) or not qq.can_speak(where_key):
                return {"ok": False, "status": "blocked", "text": "发送前权限已撤销，本次未提交。"}
            submitted = True  # From here even an exception may mean asynchronous gateway reading.
            if local:
                _, error = _send_once(qq.send_attachment_sync, where_key, path, _attachment_kind(path),
                                      display_name, detailed=True)
                if error:
                    return error
                warning = _record_sent(where_key, f"[文件] {display_name}", mark=False)
                return {"ok": True, "emitted": True, "status": "confirmed",
                        "text": f"本地私聊已接收文件：{display_name}" + warning}
            params = {"file": str(path), "name": display_name,
                      "group_id" if kind == "group" else "user_id": int(target)}
            _, error = _send_once(qq.call_sync, "upload_group_file" if kind == "group" else "upload_private_file",
                                  detailed=True, **params)
            if error:
                return error
            warning = _record_sent(where_key, f"[文件] {display_name}", mark=False)
            return {"ok": True, "emitted": True, "status": "confirmed",
                    "text": f"网关已接受文件提交：{display_name}" + warning}
    except (outbound_gate.GateClosed, execution.BudgetExceeded):
        if submitted:
            return {"ok": False, "status": "unknown", "error_code": "local_result_unknown" if local else "qq_result_unknown",
                    "text": "结果未知，可能已发送；禁止自动重试，请先核实。"}
        return {"ok": False, "status": "blocked", "error_code": "file_cancelled",
                "text": "执行已取消或门禁关闭，本次未提交。"}
    except Exception:
        if submitted:
            return {"ok": False, "status": "unknown", "error_code": "local_result_unknown" if local else "qq_result_unknown",
                    "text": "结果未知，可能已发送；禁止自动重试，请先核实。"}
        return {"ok": False, "error_code": "file_download_failed", "text": "直链文件未能安全获取，本次未提交。"}
    finally:
        if path is not None and not submitted:
            file_url.discard(path)


@register(
    "collect_faces",
    "收取聊天图片及导入目录中的候选，让她按自己的品味挑选；保留后才进入正式表情库。",
    scope="表情",
)
def collect_faces() -> dict[str, Any]:
    from .. import face_pool
    result = face_pool.pick(force=True)
    result['payload'] = dict(result)
    result['text'] = {
        'empty': '没有新候选图片。',
        'waiting': '候选图片还在等待攒够，本次未挑选。',
        'busy': '正在挑选候选图片，请稍后查看。',
        'failed': f"{result.get('failed', 0)} 张候选处理失败，已保留，可手动重试。",
        'completed': f"挑选完成：保留 {result.get('kept', 0)} 张，跳过 {result.get('declined', 0)} 张。",
    }[result['status']]
    return result


@register(
    "face_stats",
    "看看表情包和图库的家底。",
    scope="表情",
)
def face_stats() -> dict[str, Any]:
    fs = faces.stats()
    gs = gallery.stats()
    return (
        f"表情包 {fs['总数']} 张（用过 {fs['用过的']}，弃用 {fs['弃用']}）\n"
        f"图库 {gs['总数']} 张（{gs['占用']}）\n"
        f"情绪分布：{fs['按标签']}"
    )


_OMITTED = object()


@register(
    "recent_chat",
    "查看聊天。指定地址默认只查未读，实际完整阅读才标已读。回看双方历史用 delta=false。"
    "本次决策可补同址来信；未读不等于没答过。附件或原始收件材料用 chat_inbox.read。",
    [Param("where", "string", "会话完整地址，见 chat_inbox.list。空为跨会话预览，不标已读"),
     Param("limit", "int", "最近几条（1–80）", default=20),
     Param("delta", "bool", "指定地址时，true 查未读并补本次查阅后的实际发言与处理变化，false 回看历史。")],
    scope="通用",
)
def recent_chat(where: str = "", limit: int = 20, delta=_OMITTED) -> dict[str, Any]:
    from ..chat_records import recent_page
    from ..chat_sources import is_chat

    if not isinstance(where, str) or (where and not is_chat(where)):
        return {"ok": False, "text": "请用 chat_inbox.list 中已接入的会话地址。"}
    if delta is _OMITTED:
        delta = bool(where)
    if type(delta) is not bool or (delta and not where):
        return {"ok": False, "text": "delta 请用布尔值；取增量时请指定会话地址。"}
    if type(limit) is not int:
        return {"ok": False, "text": "limit 请用整数。"}
    page = recent_page(where, max(1, min(80, limit)), delta=delta)
    return {"text": page.text, "payload": page}


def _message_blocked(code, reason):
    return {"ok": False, "emitted": False, "status": "blocked", "error_code": code,
            "text": reason + " 正文完全未发送。"}


def _message_row(where, row_id):
    """只取已读的窗口行；永远不把本地行号直接交给网关。"""
    import json
    from .. import db, qq

    if type(row_id) is not int or not 0 < row_id < 2**63:
        return ""
    row = db.one("SELECT packet FROM chat_inbox WHERE id=? AND where_key=? AND seen=1",
                 (row_id, where))
    if not row:
        return ""
    try:
        inc = json.loads(row["packet"])["inc"]
        return "" if inc.get("event_type") == "poke" else qq._message_id(inc.get("message_id"))
    except (TypeError, KeyError, ValueError, AttributeError):
        return ""


def _message_receipt(where, result, reference, mentions):
    """模型看到短回执；已确认的实际正文交给原有回合记忆和目标会话。"""
    if result.get("error_code") == "chat_refresh_required" and not result.get("emitted"):
        return result  # 首段未提交，没有交付回执。
    status = result.get("status")
    confirmed = status == "confirmed" and result.get("ok") is True
    if not confirmed and (status not in ("blocked", "not_sent", "rejected", "unknown")
                          or result.get("ok") is not False):
        status = "unknown"
        result = {"ok": False, "status": status, "error_code": "qq_result_unknown"}
    if status == "unknown" and where == "local:desktop":
        result = dict(result, error_code="local_result_unknown")
    data = dict(result.get("payload") or {})
    parts = data.get("已确认段", [])
    ids = data.get("message_ids", [])
    data.update(where=where, status=status, reply_to=reference, mentions=list(mentions))
    count = len(parts)
    if confirmed:
        note = f"已确认 {count} 段" if count else "已确认发送"
    elif result.get("error_code") == "qq_reply_invalid":
        note = result["text"]
    else:
        note = (f"已确认前 {count} 段；" if count else "") + {
            "blocked": "发送被阻止，余段未提交。",
            "not_sent": "连接未建立，本段和余段未提交。",
            "rejected": "本段被拒绝，余段未提交。",
            "unknown": "本段结果未知，余段已停止；请核实，勿重发。",
        }.get(status, "发送未确认。")
    if any(ids):
        note += "；message_id=" + "、".join(mid or "未返回" for mid in ids)
    if data.get("记账异常"):
        note += "；已确认段本地记账异常，勿重发。"
    text = f"{where}：{note}"
    return {**result, "text": text, "为什么": text, "payload": data,
            "emitted": bool(count) or confirmed}


@register(
    "send_message",
    "向一个会话发文字。默认整条发送，保留换行。可连续独立调用，引用和群内点名仅在各次首段生效。"
    "普通正文不外发，发送后可继续做事或用 no_reply 收尾。本机私密对话请显式填 local:desktop。",
    [Param("where", "string", "必须明确指定 group:群号、private:QQ号、local:desktop，不使用 current", required=True),
     Param("text", "string", "正文；真正点名用 mentions", required=True),
     Param("event_id", "string", "只在主动反馈本次约定时填线索的 event_id；where 仍须明确且一致"),
     Param("reply_row", "integer", "引用目标 QQ 会话已读记录的 id，与 reply_to 二选一"),
     Param("reply_to", "string", "同会话的 QQ message_id（可为负）或桌面消息 id，不是 history_id"),
     Param("mentions", "array", "群内要 @ 的成员 QQ 号列表"),
     Param("split", "bool", "默认否。QQ 设为真时按非空行分条，无换行则按句末标点拆分，保留标点。桌面始终整条。", default=False),
     Param("polish", "bool", "启用已配置的回复润色，默认否", default=False)],
    scope="通用",
)
def send_message(where: str, text: str, split: bool = False, reply_to: str = "", *,
                 reply_row=_OMITTED, mentions=_OMITTED, event_id=_OMITTED,
                 polish: bool = False, where_key: str = "", who: str = "", **extra) -> dict[str, Any]:
    from .. import execution, loop as loop_mod, qq
    from ..textutil import public_reply

    if extra:
        return _message_blocked("invalid_arguments", "请核对参数：where、text、event_id、reply_row、reply_to、mentions、split、polish。")
    ctx = execution.current()
    source = ctx.where_key if ctx is not None else loop_mod.current_where()
    if not isinstance(where, str):
        return _message_blocked("invalid_where", "请指定目标会话。")
    local = qq.is_local(where)
    kind, target = qq.split_where(where)
    if local:
        if source != where and not execution.explicit_destination(where):
            return _message_blocked("desktop_boundary", "未绑定有效的桌面发送动作。")
    else:
        ident = qq._strict_id(target)
        if not kind or ident is None:
            return _message_blocked("invalid_where", "请写明 group:群号 或 private:QQ号。")
        where = f"{kind}:{ident}"
    if not isinstance(text, str) or not public_reply(text).strip():
        return _message_blocked("invalid_text", "请提供非空正文。")
    if type(split) is not bool or type(polish) is not bool:
        return _message_blocked("invalid_arguments", "split 和 polish 使用布尔值。")
    if mentions is _OMITTED:
        mentions = []
    if not isinstance(mentions, list):
        return _message_blocked("invalid_mentions", "mentions 应为群成员 QQ 号列表。")
    if mentions and kind != "group":
        return _message_blocked("invalid_mentions", "仅群聊可点名。")
    at = qq.normalize_mentions(mentions)
    if at is None:
        return _message_blocked("invalid_mentions", "请提供有效的群成员 QQ 号。")
    if reply_row is not _OMITTED:
        if local or reply_to != "":
            return _message_blocked("qq_reply_invalid", "QQ 会话行号和消息编号只选一项。")
        reply_to = _message_row(where, reply_row)
        if not reply_to:
            return _message_blocked("qq_reply_invalid", "在目标会话的已读行中找不到可引用的消息。")
    if reply_to != "":
        if local:
            from .. import private_chat
            if not isinstance(reply_to, str) or not private_chat.ID_RE.fullmatch(reply_to):
                return _message_blocked("local_reply_invalid", "桌面引用需要本地消息 id。")
        else:
            reply_to = qq._message_id(reply_to)
            if not reply_to:
                return _message_blocked("qq_reply_invalid", "QQ 引用需要非零平台 message_id。")
    scope = nullcontext()
    if event_id is not _OMITTED:
        from .. import commitments
        if execution.job_owner(ctx) is None:
            return _message_blocked("commitment_mismatch", "本轮没有关联反馈的发送权限。")
        page = commitments.current_page()
        try:
            reason = commitments.reserve(page, event_id, where)
        except Exception:
            reason = "暂不能核对反馈记录。"
        if reason:
            return _message_blocked("commitment_mismatch", reason)
        scope = commitments.sending(page, event_id, where)
    with scope:
        sent, error = _send_once(loop_mod.speak_sync, where, text, split=split, explicit_message=True, reply_to=reply_to,
                                 polish=polish, **({"mentions": at} if at else {}))
    receipt = _message_receipt(where, error or sent, reply_to, at)
    if event_id is not _OMITTED:
        try:
            commitments.finish(event_id, receipt)
        except Exception:
            # 已可能提交：保留原发送回执和在途占位，不能把记账故障当作发送失败。
            receipt = dict(receipt, text=receipt["text"] + " 反馈关联记账未确认，请核对，勿重发。")
    return receipt


def _image_to_local(target: str) -> tuple[str, str]:
    """把地址/路径落成本地文件，返回 (本地路径, 错误)。"""

    target = str(target or "").strip()
    if not target:
        return "", "没给图。"
    if target.startswith("http"):
        suffix = Path(urllib.parse.urlparse(target).path).suffix.lower()
        if suffix not in IMAGE_EXT:
            suffix = ".gif"
        dst_dir = _tool_dir("images")
        dst = dst_dir / f"face_{now_ms()}{suffix}"
        try:
            req = urllib.request.Request(target, headers={"User-Agent": "zhuniao/2.0"})
            with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310 - 只下表情图
                data = resp.read(8 * 1024 * 1024)
            dst.write_bytes(data)
            return str(dst), ""
        except Exception as exc:  # noqa: BLE001
            return "", f"这张没下下来：{type(exc).__name__}: {exc}"
    raw = target
    for prefix in ("file:///", "file://"):
        if raw.startswith(prefix):
            raw = raw[len(prefix):]
            break
    p = Path(urllib.parse.unquote(raw))
    if not p.exists():
        return "", f"这个文件不存在：{target}"
    return str(p), ""


@register(
    "recent_images",
    "看看最近聊天里收到过哪些图（群友发的表情包、别人发的截图都在）。想存表情包时先看这里。",
    [Param("limit", "int", "看最近几张", default=8)],
    scope="表情",
)
def recent_images(limit: int = 8, *, where_key: str = "") -> dict[str, Any]:
    from .. import memory

    items = memory.recent_images(str(where_key or ""), limit=max(1, min(20, int(limit or 8))))
    if not items:
        return "最近没收到过图。"
    lines = ["最近收到的图（本次仅列元数据，不附图片；前面的序号仍给 save_face；read_image 使用稳定 recent:ID）："]
    for i, it in enumerate(items, start=1):
        mins = max(0, int((now_ms() - int(it["ts_ms"])) / 60000))
        flag = "（已存进表情包）" if int(it["saved"] or 0) else ""
        lines.append(f"{i}. {it['who_name'] or '某人'} {mins} 分钟前{flag}　recent:{it['id']}")
    return "\n".join(lines)


@register(
    "save_face",
    "把一张图收进自己的表情包库（以后就能用 send_sticker 发出去）。"
    "src 给 recent_images 里的编号、图片地址、或本机文件路径；不填就存最近一张还没存过的。",
    [Param("src", "string", "编号 / 地址 / 路径（空=最近一张没收过的）"),
     Param("summary", "string", "这张是什么情绪、什么梗（自己写一句，以后挑着用）")],
    scope="表情",
)
def save_face(src: str = "", summary: str = "", *, where_key: str = "") -> dict[str, Any]:
    from .. import memory

    wk = str(where_key or "")
    token = str(src or "").strip()
    row: dict[str, Any] | None = None
    target = ""
    if not token:
        got = memory.recent_images(wk, limit=1, only_unsaved=True)
        row = got[0] if got else None
        target = str(row["url"]) if row else ""
    elif token.isdigit():
        got = memory.recent_images(wk, limit=20)
        idx = int(token)
        if 1 <= idx <= len(got):
            row = got[idx - 1]
            target = str(row["url"])
    else:
        target = token
    if not target:
        return {"ok": False, "text": "没找到要存的那张图（先说清楚是哪张，或者先看看 recent_images）。"}

    path, err = _image_to_local(target)
    if err:
        return {"ok": False, "text": err}
    from_who = str(row["who_name"]) if row is not None else ""
    fid = faces.remember_from_chat(
        path,
        from_who=from_who or "别人发的",
        where_key=wk,
        summary=str(summary or "").strip(),
        reason="她看中了这张",
    )
    if not fid:
        return {"ok": False, "text": "没存进去（不是能用的图片格式，或者读不了）。"}
    if row is not None:
        from ..db import run

        run("UPDATE chat_images SET saved=1 WHERE id=?", (int(row["id"]),))
    return {"text": f"存好了（表情包 #{fid}），以后想发就 send_sticker。", "payload": {"id": fid}}
