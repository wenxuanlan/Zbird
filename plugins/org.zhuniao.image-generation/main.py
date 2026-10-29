"""Independent, explicitly configured image generation; never sends messages."""
from __future__ import annotations

import base64
import io
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import tempfile
from threading import RLock
from urllib.parse import urlsplit
from uuid import uuid4
import warnings

import httpx
from PIL import Image

MAX_IMAGE = 32 * 1024 * 1024
MAX_JSON = 48 * 1024 * 1024


def _url(value, *, download=False):
    if not isinstance(value, str) or len(value) > 8192 or any(ord(c) < 33 for c in value):
        raise ValueError("invalid URL")
    parts = urlsplit(value)
    if (parts.scheme not in ("http", "https") or not parts.hostname
            or parts.username is not None or parts.password is not None
            or parts.fragment or (parts.query and not download)):
        raise ValueError("invalid URL")
    port = parts.port
    if download:
        # ponytail: DNS is checked before HTTPX resolves again; pin IPs at transport layer if rebinding protection is required.
        addresses = socket.getaddrinfo(parts.hostname, port or (443 if parts.scheme == "https" else 80), type=socket.SOCK_STREAM)
        if not addresses or any(not ipaddress.ip_address(a[4][0]).is_global for a in addresses):
            raise ValueError("non-public image URL")
    return value.rstrip("/") if not download else value


def _read(response, limit):
    response.raise_for_status()
    length = response.headers.get("content-length")
    if length and int(length) > limit:
        raise ValueError("response too large")
    data = bytearray()
    for chunk in response.iter_bytes(chunk_size=65536):
        if len(data) + len(chunk) > limit:
            raise ValueError("response too large")
        data.extend(chunk)
    return bytes(data)


def _atomic(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _image_extension(data):
    if not data or len(data) > MAX_IMAGE:
        raise ValueError("image too large")
    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        with Image.open(io.BytesIO(data)) as image:
            extension = {"PNG": ".png", "JPEG": ".jpg", "WEBP": ".webp"}[image.format]
            image.verify()
        with Image.open(io.BytesIO(data)) as image:
            image.load()
    return extension


class ImageGeneration:
    def __init__(self, ctx):
        self.ctx = ctx
        self.path = ctx.paths.config_dir / "image-generation.json"
        self.lock = RLock()

    def _settings(self):
        if not self.path.exists():
            return {"base_url": "", "model": "gpt-image-2", "api_key": ""}
        return json.loads(self.path.read_text(encoding="utf-8"))

    def get_settings(self):
        with self.lock:
            cfg = self._settings()
            return {"base_url": cfg["base_url"], "model": cfg["model"], "has_api_key": bool(cfg.get("api_key"))}

    def save_settings(self, payload):
        if (not isinstance(payload, dict) or set(payload) - {"base_url", "model", "api_key", "clear_api_key"}
                or not all(isinstance(payload.get(k), str) for k in ("base_url", "model"))
                or ("api_key" in payload and not isinstance(payload["api_key"], str))
                or ("clear_api_key" in payload and type(payload["clear_api_key"]) is not bool)):
            raise ValueError("invalid settings")
        base = payload["base_url"].strip()
        model = payload["model"].strip()
        key = payload.get("api_key", "").strip()
        if not model or len(model) > 256 or len(key) > 8192 or any(ord(c) < 32 for c in model + key):
            raise ValueError("invalid settings")
        if base:
            base = _url(base)
        with self.lock:
            cfg = self._settings()
            cfg.update(base_url=base, model=model)
            if payload.get("clear_api_key"):
                cfg["api_key"] = ""
            elif key:
                cfg["api_key"] = key
            _atomic(self.path, (json.dumps(cfg, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
            return self.get_settings()

    def _reference(self, reference):
        if reference in ("current:1", "current:2"):
            from zhuniao.vision import get_current_image
            data = get_current_image(reference)
        else:
            from zhuniao import gallery
            from zhuniao.paths import media_file
            row = gallery.get(int(reference[1:]))
            if not row:
                raise ValueError("reference missing")
            root = self.ctx.paths.gallery_dir.resolve()
            path = media_file(root, row["file"]).resolve()
            if root not in path.parents:
                raise ValueError("reference outside gallery")
            with path.open("rb") as stream:
                data = stream.read(MAX_IMAGE + 1)
        extension = _image_extension(data)
        mime = {".png": "image/png", ".jpg": "image/jpeg", ".webp": "image/webp"}[extension]
        return ("reference" + extension, data, mime)

    def generate_image(self, prompt, size="auto", reference_image="", *, where_key=""):
        if (not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 32000
                or not isinstance(size, str) or (size != "auto" and not re.fullmatch(r"[1-9][0-9]{0,4}x[1-9][0-9]{0,4}", size))):
            return {"ok": False, "text": "生图参数无效：需要非空 prompt 和 auto 或 宽x高 size。"}
        if (not isinstance(reference_image, str) or (reference_image and
                not re.fullmatch(r"(?:#[1-9][0-9]{0,18}|current:[12])", reference_image))):
            return {"ok": False, "text": "参考图只接受图库 #编号 或本轮 current:1/current:2，不接受路径或 URL。"}
        reference = None
        if reference_image:
            try:
                reference = self._reference(reference_image)
            except Exception as exc:
                from zhuniao.execution import BudgetExceeded
                if isinstance(exc, BudgetExceeded):
                    raise
                return {"ok": False, "text": "参考图不可用，未提交生图请求。请重发/引用图片，或使用有效图库 #编号（PNG/JPEG/WebP）。"}
        saved = None
        try:
            with self.lock:
                cfg = self._settings()
            if not cfg.get("base_url") or not cfg.get("api_key"):
                return {"ok": False, "text": "生图插件未配置，请在插件设置填写 Base URL 和 API key。"}
            base = _url(cfg["base_url"])
            body = {"model": cfg["model"], "prompt": prompt, "n": 1}
            if size != "auto":
                body["size"] = size
            endpoint = "/images/edits" if reference else "/images/generations"
            request = ({"files": {"image": reference}, "data": dict(body, n="1")}
                       if reference else {"json": body})
            with httpx.Client(timeout=180, follow_redirects=False, trust_env=False) as client:
                with client.stream("POST", base + endpoint, **request,
                                   headers={"Authorization": "Bearer " + cfg["api_key"]}) as response:
                    result = json.loads(_read(response, MAX_JSON))
            item = result["data"][0]
            if item.get("b64_json"):
                encoded = item["b64_json"]
                if not isinstance(encoded, str) or len(encoded) > ((MAX_IMAGE + 2) // 3) * 4:
                    raise ValueError("image too large")
                data = base64.b64decode(encoded, validate=True)
            else:
                url = _url(item["url"], download=True)
                # Separate client: no API credentials, cookies, redirects or environment proxy/netrc.
                with httpx.Client(timeout=60, follow_redirects=False, trust_env=False) as client:
                    with client.stream("GET", url) as response:
                        data = _read(response, MAX_IMAGE)
            extension = _image_extension(data)
            destination = self.ctx.paths.workspace_dir / "generated" / (uuid4().hex + extension)
            from zhuniao import file_url, gallery
            if any(file_url._linked(p) for p in (destination.parent, *destination.parent.parents)):
                raise ValueError("generated dir is linked")
            _atomic(destination, data)
            saved = str(destination.resolve())
            gid = gallery.add(saved, copy=False, from_who="image-generation", kind="生成", reason="独立生图插件生成")
            if not gid:
                raise ValueError("gallery insert failed")
            return {"ok": True, "path": saved, "gallery_id": gid,
                    "payload": {"path": saved, "gallery_id": gid},
                    "text": f"图片已保存，尚未发送。路径：{saved}；图库编号：#{gid}。需要发送到当前会话时请调用现有 send_image(path=上述路径或编号)。"}
        except Exception as exc:
            from zhuniao.execution import BudgetExceeded
            if isinstance(exc, BudgetExceeded):
                raise
            if saved:
                return {"ok": True, "gallery_registered": False, "path": saved,
                        "payload": {"path": saved, "gallery_registered": False},
                        "text": f"图片已生成并保存，但图库登记失败。路径：{saved}。请直接用此路径调用 send_image 到当前会话，不要重新付费生图。"}
            status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
            return {"ok": False, **({"http_status": status} if status else {}),
                    "text": (f"HTTP {status}。" if status else "") + "生图未完成：配置、网络或图片响应无效。未自动重试；请求可能已计费，请先核查服务商记录。"}


def create(ctx):
    plugin = ImageGeneration(ctx)
    ctx.register_tool("generate_image", "按描述生成图片并保存本地图库，不发送。需要记忆信息时先用现有记忆工具组织 prompt；发送请另用 send_image。",
                      [{"name": "prompt", "type": "string", "required": True, "description": "完整绘图描述"},
                       {"name": "size", "type": "string", "default": "auto", "description": "auto 或宽x高，例如1024x1024"},
                       {"name": "reference_image", "type": "string", "default": "", "description": "可选参考图：图库 #编号 或本轮 current:1/current:2（预览非原图，只在本轮有效）；禁止路径/URL，后续需重发/引用或图库编号"}],
                      plugin.generate_image, scope="生图", danger=True)
    return plugin
