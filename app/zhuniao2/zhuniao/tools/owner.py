"""主人的机械通道：owner_fetch / owner_push。

方案 6.2：模型供应商的对齐层不保证（同一句话有时答、有时拒），所以给主人留一条
**不经过模型判断**的通道 —— 只做技术校验（大小、格式、连通性、会话会不会写错、
限流），不做价值判断。模型只负责把主人的意图翻译成一次调用。

红线：只认主人 QQ（persona.master_uid()），别人让用一律回「这条通道只认主人」。
"""

from __future__ import annotations

import re
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from .. import advisor, file_url, gallery, persona, qq
from ..config import get_config
from ..paths import get_paths
from ..textutil import truncate
from . import Param, register

_UA = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0 Safari/537.36 ZhuniaoOwner/1.0"
    )
}
_URL_RE = re.compile(r"https?://[^\s，。；、）)]+")
_IMAGE_EXT = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}


def _master() -> str:
    return str(persona.master_uid() or "").strip()


def _deny(who: str) -> str:
    """只认主人。返回空串表示放行，否则返回给模型的拒绝话术。"""

    if who and str(who).strip() == _master():
        return ""
    return "这条通道只认主人（owner 通道不替别人办事）。"


def _inbox() -> Path:
    p = get_paths().workspace_dir / "owner" / "inbox"
    if any(file_url._linked(x) for x in (p, *p.parents)):
        raise ValueError("owner inbox 沿路径是链接，拒绝写入")
    p.mkdir(parents=True, exist_ok=True)
    return p


def _safe_name(url: str) -> str:
    tail = str(url or "").split("?")[0].rstrip("/").split("/")[-1]
    tail = re.sub(r'[\\/:*?"<>|\s]+', "_", tail)[:80].strip("._")
    return tail or "下载"


def _resolve_file(raw: str) -> Path | None:
    """把「文件路径 / gallery:编号 / 图库:编号」解析成一个真实存在的文件。"""

    s = str(raw or "").strip()
    if not s:
        return None
    low = s.lower()
    if low.startswith(("gallery:", "图库:")):
        digits = re.sub(r"\D", "", s)
        row = gallery.get(int(digits)) if digits else None
        if not row:
            return None
        p = get_paths().gallery_dir / str(row.get("file") or "")
        return p if p.is_file() else None
    p = Path(s)
    if not p.is_absolute():
        for box in (get_paths().workspace_dir / "files", get_paths().filebox_dir):
            cand = box / s
            if cand.exists() and not any(file_url._linked(x) for x in (cand, *cand.parents)):
                p = cand
                break
    return p if p.is_file() else None


def _download(url: str, dst: Path, max_mb: int) -> dict[str, Any]:
    req = urllib.request.Request(url, headers=_UA)
    total = 0
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            ctype = str(resp.headers.get("Content-Type") or "")
            with dst.open("wb") as fh:
                while True:
                    chunk = resp.read(256 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > max_mb * 1024 * 1024:
                        raise ValueError(f"超过 {max_mb} MB 上限")
                    fh.write(chunk)
    except Exception as exc:  # noqa: BLE001 - 技术失败要如实回报
        dst.unlink(missing_ok=True)
        return {"ok": False, "错误": f"{type(exc).__name__}: {truncate(str(exc), 160)}"}
    if total <= 0:
        dst.unlink(missing_ok=True)
        return {"ok": False, "错误": "取回来的是空文件"}
    return {"ok": True, "字节": total, "类型": ctype}


@register(
    "owner_fetch",
    "主人专用的机械通道：按主人给的网址（或关键词搜到的第一条）把文件原样取回来，"
    "只做技术校验（超过大小上限、连不上、空文件都会明说），不做价值判断。只认主人。",
    [
        Param("url", "string", "网址（主人给的来源）"),
        Param("keyword", "string", "或者给关键词：先搜，取第一条结果"),
        Param("name", "string", "存成什么文件名（可空）"),
    ],
    scope="主人",
)
def owner_fetch(url: str = "", keyword: str = "", name: str = "", *, who: str = "") -> dict[str, Any] | str:
    bad = _deny(who)
    if bad:
        return {"ok": False, "text": bad}
    src = str(url or "").strip()
    if not src and str(keyword or "").strip():
        from . import net

        got = net.web_search(str(keyword), 3)
        if isinstance(got, dict):
            if got.get("ok") is False:
                return got
            got = got.get("text", "")
        m = _URL_RE.search(got if isinstance(got, str) else "")
        if not m:
            return {"ok": False, "text": f"没搜到「{keyword}」的可用网址。"}
        src = m.group(0)
    if not _URL_RE.match(src):
        return {"ok": False, "text": "网址不对：只认 http:// 或 https:// 开头的地址。"}

    max_mb = int(get_config().get("owner_fetch_max_mb", 200))
    given = str(name or "").strip()
    if given and (Path(given).name != given or given in (".", "..")):
        # 只收单个文件名：不允许借 name 落到收件箱以外的任何路径。
        return {"ok": False, "text": "文件名只能是一个名字，不能带路径。"}
    fname = given or _safe_name(src)
    try:
        dst = _inbox() / fname
    except ValueError:
        return {"ok": False, "text": "落盘目录沿路径是链接，拒绝写入。"}
    if file_url._linked(dst):
        return {"ok": False, "text": "同名目标是链接，拒绝覆盖。"}
    got = _download(src, dst, max_mb)
    if not got.get("ok"):
        return {"ok": False, "text": f"没取回来：{got.get('错误')}"}
    size_kb = int(got["字节"]) / 1024
    return {
        "text": f"取回来了：{dst.name}（{size_kb:.0f} KB，{got.get('类型') or '类型未知'}）",
        "payload": {"path": str(dst), "来源": src},
    }


@register(
    "owner_push",
    "主人专用的机械通道：把主人指定的文件（或图库条目）直接发到指定会话，"
    "只做技术校验（文件在不在、大小、会话写法），不经过模型判断。只认主人。仅支持 QQ 目标，不支持 local:desktop。",
    [
        Param("path", "string", "文件路径，或 gallery:编号", required=True),
        Param("where", "string", "发到哪（group:群号 / private:QQ号，空=当前会话）"),
        Param("say", "string", "配一句话（可空）"),
    ],
    scope="主人",
)
def owner_push(path: str = "", where: str = "", say: str = "", *, where_key: str = "", who: str = "") -> dict[str, Any] | str:
    bad = _deny(who)
    if bad:
        return {"ok": False, "text": bad}
    target = str(where or where_key).strip()
    kind, tid = qq.split_where(target)
    if not kind or not tid.isdigit():
        return {"ok": False, "text": "会话无效，本次未提交。"}
    p = _resolve_file(path)
    if p is None:
        return {"ok": False, "text": f"找不到这个文件：{path}；本次未提交。"}

    max_mb = int(get_config().get("owner_push_max_mb", 100))
    size = p.stat().st_size
    if size > max_mb * 1024 * 1024:
        return {"ok": False, "text": f"这个文件太大（上限 {max_mb} MB），本次未提交。"}

    from .media import _send_once, _record_sent

    if p.suffix.lower() in _IMAGE_EXT:
        _, error = _send_once(qq.send_image_sync, target, p, detailed=True)
    else:
        params: dict[str, Any] = {"file": str(p), "name": p.name}
        params["group_id" if kind == "group" else "user_id"] = int(tid)
        _, error = _send_once(qq.call_sync, "upload_group_file" if kind == "group" else "upload_private_file", detailed=True, **params)
    if error:
        return error

    warning = _record_sent(target, f"[主人通道] {p.name}", mark=False)
    tail = "（配话未发送。）" if str(say or "").strip() else ""
    return {"ok": True, "emitted": True, "text": f"网关已确认提交：{p.name} → {target}{tail}{warning}", "payload": {"path": str(p)}}
