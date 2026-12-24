"""独立 GPT-SoVITS 语音插件。

只调用管理员已配置、本机已在运行的 api_v2 服务：不启动/停止服务，不切换模型
权重，不下载模型，不降级到 Edge TTS。参考音频路径只由管理员在插件设置里填写，
会原样转交给本机服务读取，插件自身不上传参考文件，也不从模型输入里取路径。

发送复用 zhuniao.tools.media._send_once / _record_sent：真实门禁、预算、QQ 回执
确认、记账都由本体负责；这里只负责合成、解码校验与构造 record 段。
"""
from __future__ import annotations

import base64
import io
import ipaddress
import json
import math
import os
import tempfile
import wave
from pathlib import Path
from threading import RLock
from urllib.parse import urlsplit

import httpx

MAX_TEXT = 2000
MAX_AUDIO = 32 * 1024 * 1024
TIMEOUT = 120.0
DEFAULT_BASE = "http://127.0.0.1:9880"
LANGS = ("zh", "en", "ja", "auto")
DEFAULTS = {
    "base_url": DEFAULT_BASE,
    "ref_audio_path": "",
    "prompt_text": "",
    "prompt_lang": "zh",
    "text_lang": "zh",
    "speed_factor": 1.0,
}


class _TooLarge(Exception):
    """音频流超过 MAX_AUDIO。"""


def _atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def _base(value: str) -> str:
    """只接受裸 http 环回基地址（无凭据/查询/片段/路径），返回去掉尾部斜杠的串。"""
    if not isinstance(value, str) or not value or len(value) > 512:
        raise ValueError("base_url 必须是本机 http 地址")
    if any(ord(ch) < 33 for ch in value):
        # urlsplit 会剥掉首尾空白与 C0 控制字符，先拒绝，避免被剥成合法基址。
        raise ValueError("base_url 不允许空白或控制字符")
    parts = urlsplit(value)
    if (parts.scheme != "http" or not parts.hostname
            or parts.username is not None or parts.password is not None
            or parts.query or parts.fragment or parts.path not in ("", "/")):
        raise ValueError("base_url 必须是裸 http 环回地址，不允许凭据/路径/查询/片段")
    try:
        parts.port
    except ValueError:
        raise ValueError("base_url 端口非法") from None
    host = parts.hostname
    if host != "localhost":
        try:
            loopback = ipaddress.ip_address(host).is_loopback
        except ValueError:
            loopback = False
        if not loopback:
            raise ValueError("base_url 只允许环回 IP 或 localhost")
    return value.rstrip("/")


def _ref(value: str) -> str:
    """参考音频只允许绝对 wav 路径（服务在本机读取）；空串表示未配置。"""
    if not isinstance(value, str) or len(value) > 1024 or any(ord(ch) < 32 for ch in value):
        raise ValueError("ref_audio_path 非法")
    path = Path(value)
    if not path.is_absolute() or path.suffix.lower() != ".wav":
        raise ValueError("ref_audio_path 必须是绝对 .wav 路径")
    return value


def _duration(data: bytes) -> float | None:
    """标准库 wave 校验：必须可解码、PCM、非空帧；返回秒数，否则 None。"""
    try:
        with wave.open(io.BytesIO(data), "rb") as audio:
            channels = audio.getnchannels()
            width = audio.getsampwidth()
            rate = audio.getframerate()
            frames = audio.getnframes()
            if audio.getcomptype() != "NONE" or min(channels, width, rate, frames) < 1:
                return None
            pcm = audio.readframes(frames)
    except (wave.Error, EOFError, ValueError):
        return None
    if len(pcm) != frames * channels * width:
        return None
    return frames / rate


class Voice:
    def __init__(self, ctx) -> None:
        self.ctx = ctx
        self.path = ctx.paths.config_dir / "voice.json"
        self.lock = RLock()

    def _settings(self) -> dict:
        settings = dict(DEFAULTS)
        if self.path.exists():
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("设置文件不是对象")
            for key in DEFAULTS:
                if key in raw:
                    settings[key] = raw[key]
        return settings

    def get_settings(self) -> dict:
        with self.lock:
            return self._settings()

    def save_settings(self, payload: dict) -> dict:
        if not isinstance(payload, dict) or not payload:
            raise ValueError("设置必须是对象")
        unknown = set(payload) - set(DEFAULTS)
        if unknown:
            raise ValueError("未知设置项")
        updates: dict = {}
        for key, value in payload.items():
            if key == "base_url":
                if not isinstance(value, str):
                    raise ValueError("base_url 必须是字符串")
                # 不 strip：空白/控制字符会被 urlsplit 剥掉，必须原样拒绝。
                updates[key] = _base(value) if value else DEFAULT_BASE
            elif key == "ref_audio_path":
                if not isinstance(value, str):
                    raise ValueError("ref_audio_path 必须是字符串")
                value = value.strip()
                updates[key] = _ref(value) if value else ""
            elif key == "prompt_text":
                if not isinstance(value, str) or len(value) > MAX_TEXT:
                    raise ValueError("prompt_text 必须是短字符串")
                updates[key] = value
            elif key in ("prompt_lang", "text_lang"):
                if value not in LANGS:
                    raise ValueError("语言只支持 zh/en/ja/auto")
                updates[key] = value
            elif key == "speed_factor":
                if type(value) not in (int, float) or not math.isfinite(value) or not 0.5 <= value <= 2:
                    raise ValueError("speed_factor 必须是 0.5-2 的数值")
                updates[key] = float(value)
        with self.lock:
            settings = self._settings()
            settings.update(updates)
            text = json.dumps(settings, ensure_ascii=False, indent=2) + "\n"
            _atomic(self.path, text.encode("utf-8"))
            return self._settings()

    def _synthesize(self, base: str, body: dict) -> bytes:
        from zhuniao import execution

        audio = bytearray()
        with httpx.Client(timeout=httpx.Timeout(TIMEOUT), follow_redirects=False,
                          trust_env=False) as client:
            with client.stream("POST", base + "/tts", json=body) as response:
                response.raise_for_status()
                length = response.headers.get("content-length", "")
                if length.isdigit() and int(length) > MAX_AUDIO:
                    raise _TooLarge()
                for chunk in response.iter_bytes(chunk_size=65536):
                    if len(audio) + len(chunk) > MAX_AUDIO:
                        raise _TooLarge()
                    context = execution.current()
                    if context is not None:
                        context.budget.check()
                    audio.extend(chunk)
        return bytes(audio)

    def send_voice(self, text: str, *, group_id: str = "", where: str = "", where_key: str = "") -> dict:
        from zhuniao import execution, qq
        from zhuniao.outbound_gate import GateClosed, current_operation
        from zhuniao.tools import media

        if not isinstance(text, str) or not text.strip() or len(text) > MAX_TEXT:
            return {"ok": False, "text": f"语音文本需为 1-{MAX_TEXT} 字，本次未提交。"}
        if where and group_id != "":
            return {"ok": False, "error_code": "invalid_where", "text": "where 与 group_id 只指定一个。"}
        if group_id != "":
            # 显式指定群时只认严格数字字符串；目标与记账键都用解析后的规范 id。
            gid = qq._strict_id(group_id) if isinstance(group_id, str) else None
            if gid is None:
                return {"ok": False, "error_code": "invalid_where", "text": "群号无效，本次未提交。"}
            kind, target_id, where_key, local = "group", gid, f"group:{gid}", False
        else:
            where_key, error = media._media_address(where, where_key)
            if error:
                return error
            local = qq.is_local(where_key)
            if local:
                # 本地私聊目标：合成后走本地字节通道，不碰 QQ。
                kind, target_id = "local", None
            else:
                kind, target = qq.split_where(where_key)
                target_id = qq._strict_id(target) if kind else None
        if target_id is None and not local:
            return {"ok": False, "error_code": "invalid_where", "text": "会话无效，本次未提交。"}

        def check() -> None:
            token = current_operation()
            if token is not None:
                token.gate.check(token)
            context = execution.current()
            if context is not None:
                context.budget.check()

        try:
            check()
            if self.ctx.state != "ACTIVE":
                return {"ok": False, "text": "语音插件未启用，本次未提交。"}
            with self.lock:
                settings = self._settings()
            try:
                base = _base(settings["base_url"])
            except ValueError:
                return {"ok": False, "error_code": "voice_not_configured",
                        "text": "语音服务地址配置无效（只允许本机 http），本次未提交。"}
            ref = settings["ref_audio_path"]
            prompt_text = settings["prompt_text"]
            if (not isinstance(ref, str) or not ref
                    or not isinstance(prompt_text, str) or not prompt_text.strip()):
                return {"ok": False, "error_code": "voice_not_configured",
                        "text": "语音插件未配置：固定参考方案需要参考音频的绝对 wav 路径和与该音频逐字对应的参考文本，"
                                "请管理员在插件设置里补齐，本次未提交。"}
            try:
                ref = _ref(ref)
            except ValueError:
                return {"ok": False, "error_code": "voice_not_configured",
                        "text": "语音参考音频配置无效（必须是绝对 .wav 路径），本次未提交。"}
            if not Path(ref).is_file():
                return {"ok": False, "error_code": "voice_not_configured",
                        "text": "语音参考音频不存在：请管理员检查插件设置里的绝对 wav 路径，本次未提交。"}
            body = {
                "text": text,
                "text_lang": settings["text_lang"],
                "ref_audio_path": ref,
                "prompt_text": prompt_text,
                "prompt_lang": settings["prompt_lang"],
                "text_split_method": "cut5",
                "batch_size": 1,
                "speed_factor": settings["speed_factor"],
                "media_type": "wav",
                "streaming_mode": False,
            }
            audio = self._synthesize(base, body)
        except (execution.BudgetExceeded, GateClosed):
            raise
        except _TooLarge:
            return {"ok": False, "error_code": "voice_audio_too_large",
                    "text": f"语音超过 {MAX_AUDIO // (1024 * 1024)} MiB 上限，本次未提交。"}
        except Exception as exc:
            self.ctx.log.warning("voice synthesis failed: %s", type(exc).__name__)
            return {"ok": False, "error_code": "voice_synthesis_failed",
                    "text": "语音合成未完成（本地服务不可用或响应无效），本次未提交，可改用文字。未自动重试。"}

        duration = _duration(audio)
        if duration is None:
            return {"ok": False, "error_code": "voice_invalid_audio",
                    "text": "语音服务返回的不是可解码的非空 WAV，本次未提交。"}

        try:
            check()
            if self.ctx.state != "ACTIVE":
                return {"ok": False, "text": "语音插件已停用，合成结果未发送。"}
        except (execution.BudgetExceeded, GateClosed):
            raise

        if local:
            # 原始合成结果直接交本地通道；不 base64 假扮 QQ 语音段，也不写网关回执。
            _, error = media._send_once(qq.send_bytes_sync, where_key, audio, "audio",
                                        "voice.wav", "audio/wav", detailed=True)
            if error:
                return error
            warning = media._record_sent(where_key, "[语音] " + text)
            seconds = round(duration, 1)
            return {"ok": True, "emitted": True, "text": f"发了 {seconds} 秒语音。" + warning,
                    "payload": {"seconds": seconds}}

        segment = {"type": "record",
                   "data": {"file": "base64://" + base64.b64encode(audio).decode("ascii")}}
        params = {"message": [segment], "group_id" if kind == "group" else "user_id": target_id}
        action = "send_group_msg" if kind == "group" else "send_private_msg"
        _, error = media._send_once(qq.call_sync, action, detailed=True, **params)
        if error:
            return error
        warning = media._record_sent(where_key, "[语音] " + text)
        seconds = round(duration, 1)
        return {"ok": True, "emitted": True, "text": f"发了 {seconds} 秒语音。" + warning,
                "payload": {"seconds": seconds}}


def create(ctx):
    plugin = Voice(ctx)
    ctx.register_tool(
        "send_voice",
        "把一段话用本机 GPT-SoVITS 固定声音合成语音。用 where 明确指定收件人；也可单独用 group_id 指定群号。按对话需要选用；"
        "支持当前桌面私密对话 local:desktop，此时 group_id 留空；须语音插件已启用、配置完整且本机服务可用。"
        "成功后不要重复发送同一正文，结果未知不得重试。",
        [{"name": "text", "type": "string", "required": True,
          "description": f"要读出来的话，1-{MAX_TEXT} 字，原样合成，不截断"},
         {"name": "where", "type": "string", "required": False,
          "description": "收件地址 group:群号、private:QQ号 或 local:desktop"},
         {"name": "group_id", "type": "string", "required": False,
          "description": "目标 QQ 群号，纯数字；与 where 二选一"}],
        plugin.send_voice,
        scope="语音",
        # 主人已明确授权把语音发送开放给普通用户：不做危险工具批准，
        # 发送门禁、预算逻辑不变。
        danger=False,
    )
    return plugin
