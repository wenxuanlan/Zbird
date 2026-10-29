"""语音工具（GPT-SoVITS api_v2）的独立手动开关；跟随一键关闭，不跟随一键启动。

语音是插件 ``org.zhuniao.voice`` 背后的本机服务：界面上单独起停，**不进**
``power.ORDER`` / 一键启动；一键关闭会在停服务前把它一起停掉（插件停用也一样，
因为入口只是隐藏，不能因此漏关一个还在跑的本机进程）。

只认一处固定安装（不是可配项，也不从模型输入/shell 取）::

    <root>\\tools\\GPT-SoVITS-v2pro\\runtime\\python.exe
    <root>\\tools\\GPT-SoVITS-v2pro\\api_v2.py
    <root>\\tools\\GPT-SoVITS-v2pro\\GPT_SoVITS\\configs\\tts_infer.yaml     （cwd = 安装根）

host/port 只来自插件设置 ``base_url``（裸 http 环回 + 显式端口）；插件停用或设置锁
忙时回读 ``config\\voice.json`` 的同一个值。取不到就报明并保留，不猜、不认领。
归属只认「固定解释器 exe + 绝对入口 + 本模块固定的 -a/-p/-c 形状」整条命令行。
「在跑」只表示进程存在，不等于合成已就绪。
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import socket
import time
from pathlib import Path
from threading import RLock
from typing import Any
from urllib.parse import urlsplit

from ..logx import get_logger
from ..paths import get_paths
from . import power

log = get_logger("voice_power", level="INFO")

PLUGIN_ID = "org.zhuniao.voice"
NAME = "语音工具"

INSTALL = get_paths().tools_dir / "GPT-SoVITS-v2pro"
PYTHON = INSTALL / "runtime" / "python.exe"
ENTRY = INSTALL / "api_v2.py"
CONFIG = INSTALL / "GPT_SoVITS" / "configs" / "tts_infer.yaml"

# 插件停用时回读设置的落点（插件 main.py 写的就是这个文件；这里只读）。
SETTINGS_FILE = "voice.json"

SETTLE_S = 2.0   # 停完等端口释放（校准旋钮：服务退出慢就调大）
PENDING_S = 30.0  # 刚 spawn、psutil 可能还看不见新进程的窗口
_PROBE_TTL = 3.0

_LOCK = RLock()
_SPAWNED_AT = 0.0
_PROBE_CACHE: dict[tuple[str, int], tuple[float, bool]] = {}

DESC = "语音工具：不随一键启动，但跟随一键关闭；后台隐藏启动；进程在跑不代表合成已就绪。"


# --------------------------------------------------------------------- 地址


def parse(value: Any) -> tuple[str, int]:
    """把 base_url 变成 (host, port)；不合规一律 ValueError。"""
    if not isinstance(value, str) or not value or len(value) > 512:
        raise ValueError("base_url 无效")
    if any(ord(ch) < 33 for ch in value):
        # urlsplit 会剥掉首尾空白/控制字符，先拒绝，避免被剥成合法地址。
        raise ValueError("base_url 不允许空白或控制字符")
    parts = urlsplit(value)
    if (parts.scheme != "http" or not parts.hostname or parts.username is not None
            or parts.password is not None or parts.query or parts.fragment
            or parts.path not in ("", "/")):
        raise ValueError("base_url 必须是裸 http 环回地址，不允许凭据/路径/查询/片段")
    port = parts.port  # 端口非法时自己抛 ValueError
    if port is None:
        raise ValueError("base_url 必须显式带端口")
    if not 1 <= port <= 65535:
        raise ValueError("端口必须在 1-65535")
    host = parts.hostname
    if host == "localhost":
        return "127.0.0.1", port
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        raise ValueError("base_url 只允许环回 IP 或 localhost") from None
    if not addr.is_loopback:
        raise ValueError("base_url 只允许环回 IP 或 localhost")
    return str(addr), port


def _settings() -> dict[str, Any]:
    """插件启用时问插件；停用/锁忙时回读持久化文件（只读，不改设置）。"""
    try:
        from .. import plugins

        got = plugins.plugin_settings(PLUGIN_ID)
        if isinstance(got, dict):
            return got
    except Exception:  # noqa: BLE001 - 停用/忙/不可用都退回文件
        pass
    try:
        raw = json.loads((get_paths().config_dir / SETTINGS_FILE).read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}
    return raw if isinstance(raw, dict) else {}


def bind() -> tuple[str, int]:
    return parse(_settings().get("base_url"))


def _loaded() -> bool:
    from .. import plugins

    return PLUGIN_ID in plugins.loaded_ids()


# --------------------------------------------------------------------- 认进程


def _same_exe(path: str) -> bool:
    try:
        return os.path.normcase(os.path.abspath(path)) == os.path.normcase(os.path.abspath(str(PYTHON)))
    except OSError:
        return False


def _rows() -> list[tuple[int, str]] | None:
    """固定解释器上的 (pid, 命令行)。

    None = 进程表未知（psutil 缺失，或像本工具但 exe 读不到），调用方不得当成「不存在」。
    """
    try:
        import psutil  # type: ignore
    except Exception:  # noqa: BLE001
        return None
    try:
        procs = list(psutil.process_iter(["pid", "exe", "cmdline"]))
    except Exception:  # noqa: BLE001
        return None
    rows: list[tuple[int, str]] = []
    for proc in procs:
        try:
            pid = int(proc.info["pid"])
            exe = str(proc.info.get("exe") or "")
            cmd = " ".join(proc.info.get("cmdline") or [])
        except Exception:  # noqa: BLE001 - 单进程读不到：能看出像本工具就按未知
            return None
        if exe and _same_exe(exe):
            if not cmd.strip():
                return None  # 固定解释器上读不到命令行：可能是本工具实例，不能当不存在
            rows.append((pid, cmd))
        elif not exe and str(ENTRY).lower() in cmd.lower():
            return None
    return rows


def _quoted(path: Path) -> str:
    raw = re.escape(str(path))
    return rf'(?:{raw}|"{raw}")'


def _identity(host: str, port: int) -> re.Pattern[str]:
    """我们唯一会拉起的形状：固定 python + 绝对入口 + -a/-p/-c，整条匹配。"""
    return re.compile(
        r"^\s*" + _quoted(PYTHON) + r"\s+" + _quoted(ENTRY)
        + rf"\s+-a\s+{re.escape(host)}\s+-p\s+{port}\s+-c\s+" + _quoted(CONFIG) + r"\s*$",
        re.IGNORECASE,
    )


def pids(host: str, port: int) -> list[int] | None:
    rows = _rows()
    if rows is None:
        return None
    rx = _identity(host, port)
    return [pid for pid, cmd in rows if rx.match(cmd)]


def _port_up(host: str, port: int) -> bool:
    """按实际绑定地址探 TCP（host 可能是 ::1 或 127.0.0.2）。"""
    key = (host, port)
    now = time.monotonic()
    hit = _PROBE_CACHE.get(key)
    if hit is not None and now - hit[0] < _PROBE_TTL:
        return hit[1]
    try:
        with socket.create_connection((host, port), 0.35):
            up = True
    except OSError:
        up = False
    _PROBE_CACHE[key] = (now, up)
    return up


def _forget(host: str, port: int) -> None:
    global _SPAWNED_AT
    _SPAWNED_AT = 0.0
    _PROBE_CACHE.pop((host, port), None)


def _unknown() -> dict[str, Any]:
    return {"ok": False, "status": "unknown", "部件": "voice",
            "text": "进程表不可用（缺少 psutil 或关键进程读不到），无法确认是否已有实例；未做任何操作。"}


def _guard() -> tuple[str, int] | dict[str, Any]:
    """插件启用 + 地址合法，否则返回拒绝回执（零操作）。"""
    if not _loaded():
        return {"ok": False, "status": "blocked", "部件": "voice",
                "text": f"语音插件未启用（{PLUGIN_ID}），未做任何操作；请先在插件页启用。"}
    try:
        return bind()
    except Exception as exc:  # noqa: BLE001
        hint = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
        return {"ok": False, "status": "blocked", "部件": "voice",
                "text": f"语音地址设置不可用或无效（{hint}），未做任何操作。"}


# --------------------------------------------------------------------- 起停（调用方持 _LOCK）


def _start(host: str, port: int) -> dict[str, Any]:
    # 不预探测安装文件：现场 stat 抛 WinError 5，不代表 CreateProcess 也会失败。
    # 进程创建错误由 _spawn 返回 failed；子进程加载错误查 voice.err.log，不把 pending 当就绪。
    found = pids(host, port)
    if found is None:
        return _unknown()
    if found:
        where = "已经在跑" if _port_up(host, port) else "进程在跑但端口还没监听（加载中）"
        return {"ok": True, "status": "running", "部件": "voice", "进程数": len(found),
                "text": f"语音工具{where}，没重复启动；进程在跑不代表合成已就绪。"}
    global _SPAWNED_AT
    if time.monotonic() - _SPAWNED_AT < PENDING_S:
        # 刚拉起、进程表还没更新：按「已提交」处理，连点两下不起两个。
        up = _port_up(host, port)
        return {"ok": True, "status": "pending", "部件": "voice", "进程数": 0,
                "text": "刚提交过语音服务启动，尚未确认实例"
                        + ("（端口已在监听，但就绪仍需实际合成验证）" if up else "（端口还没监听）")
                        + "；没有重复启动。"}
    if _port_up(host, port):
        return {"ok": False, "status": "blocked", "部件": "voice",
                "text": f"端口 {port} 已被其它进程占用且无法证明是本工具实例，拒绝启动（不认领他人进程）。"}
    args = [str(PYTHON), str(ENTRY), "-a", host, "-p", str(port), "-c", str(CONFIG)]
    msg = power._spawn(args, cwd=str(INSTALL), log_name="voice")
    if msg.startswith("起不来"):
        log.info("起 voice：%s", msg)
        return {"ok": False, "status": "failed", "部件": "voice", "text": msg}
    _SPAWNED_AT = time.monotonic()
    _PROBE_CACHE.pop((host, port), None)
    log.info("起 voice：%s", msg)
    return {"ok": True, "status": "pending", "部件": "voice",
            "text": "已提交语音服务启动；尚未确认端口监听，也不代表合成已就绪；"
                    "日志见 logs\\voice.out.log 与 voice.err.log"}


def _stop(host: str, port: int) -> dict[str, Any]:
    found = pids(host, port)
    if found is None:
        return _unknown()
    if not found and time.monotonic() - _SPAWNED_AT < PENDING_S:
        # 刚提交启动、进程表还没更新：这时报「已停止」会让一键关闭漏掉这个实例，
        # 也会让 restart 在旧实例还在加载时再起一个。保留 pending，让用户稍后再关。
        return {"ok": False, "status": "pending", "部件": "voice",
                "text": "语音服务刚提交启动、实例还没出现在进程表里；没有停止任何进程，稍后再关。"}
    if not found and _port_up(host, port):
        _forget(host, port)
        return {"ok": False, "status": "blocked", "部件": "voice",
                "text": f"端口 {port} 在听，但无法证明是本工具启动的实例；未停止任何进程，请手动处理。"}
    if not found:
        _forget(host, port)
        return {"ok": True, "status": "stopped", "部件": "voice",
                "text": "没有发现本工具的匹配实例，未停止任何进程。"}
    # 走 scripts\zhuniao-stop.ps1 的 KillBy：exe/入口/tail + 创建时间 + 进程对象复核 + 回执。
    result = power._stop_component("voice", extra=["-VoiceHost", host, "-VoicePort", str(port)])
    if result.get("ok"):
        _forget(host, port)
    log.info("停 voice：%s", result.get("text"))
    return {**result, "部件": "voice"}


# --------------------------------------------------------------------- 对外


def start() -> dict[str, Any]:
    got = _guard()
    if isinstance(got, dict):
        return got
    with _LOCK:
        return _start(*got)


def stop() -> dict[str, Any]:
    got = _guard()
    if isinstance(got, dict):
        return got
    with _LOCK:
        return _stop(*got)


def stop_external() -> dict[str, Any]:
    """一键关闭用：不看插件是否启用，只按固定归属停；地址取不到就报明、不动手。"""
    with _LOCK:
        try:
            host, port = bind()
        except Exception as exc:  # noqa: BLE001
            hint = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
            return {"ok": False, "status": "unknown", "部件": "voice",
                    "text": f"取不到语音绑定地址（{hint}），未停止任何进程"}
        return _stop(host, port)


def restart() -> dict[str, Any]:
    got = _guard()
    if isinstance(got, dict):
        return got
    with _LOCK:
        stopped = _stop(*got)
        if not stopped.get("ok"):
            return {"ok": False, "status": stopped.get("status", "stopping"), "部件": "voice",
                    "text": "停止未完成，未启动：" + str(stopped.get("text") or ""),
                    "停": stopped.get("text"), "起": None, "明细": {"停": stopped, "起": None}}
        time.sleep(SETTLE_S)
        started = _start(*got)
    return {"ok": bool(started.get("ok")), "status": started.get("status", "pending"), "部件": "voice",
            "停": stopped.get("text"), "起": started.get("text"),
            "text": "停止回执：" + str(stopped.get("text") or "") + "；启动回执：" + str(started.get("text") or ""),
            "明细": {"停": stopped, "起": started}}


def row() -> dict[str, Any]:
    """总览里的一行；只表示进程在不在，不代表服务可用。"""
    host, port, note = "", 0, ""
    try:
        host, port = bind()
    except Exception as exc:  # noqa: BLE001
        note = "设置不可用：" + (str(exc) if isinstance(exc, ValueError) else type(exc).__name__)
    found = pids(host, port) if host else []
    if found is None:
        note = note or "进程表不可用（缺少 psutil），无法判定"
        found = []
    up = _port_up(host, port) if port else False
    desc = DESC
    if note:
        desc += "；" + note
    elif found and not up:
        desc += "；进程在跑、端口未听（加载中）"
    elif not found and up:
        desc += "；端口在听但非本工具实例，未认领"
    return {"部件": "voice", "名字": NAME, "手动": True, "说明": desc,
            "在跑": bool(found), "端口": {str(port): up} if port else {}, "进程数": len(found)}
