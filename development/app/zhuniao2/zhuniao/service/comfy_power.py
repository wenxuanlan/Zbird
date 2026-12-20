"""ComfyUI 手动部件：不随全开，跟随全停；完整命令/exe 才是归属，端口不是。"""
from __future__ import annotations

import json
import os
import re
import socket
import time
from threading import RLock
from typing import Any
from urllib.parse import urlsplit

from ..paths import get_paths
from . import power, voice_power

PLUGIN_ID = "org.zhuniao.image-generation"
NAME = "生图后端（ComfyUI）"
DEFAULT_URL = "http://127.0.0.1:8188"
PENDING_S = 30.0
SETTLE_S = 2.0
_LOCK = RLock()
_SPAWNED_AT: float | None = None
DESC = "ComfyUI：不随一键启动，跟随一键关闭；停止会中断生图；进程在跑不代表模型或生图已就绪。"


def _paths():
    install = get_paths().tools_dir / "ComfyUI"
    # 静态核验的 pyvenv.cfg home；绝不从可写配置扩展解释器白名单。
    return (install, install / ".venv" / "Scripts" / "python.exe", install / "main.py",
            get_paths().tools_dir / "python" / "cpython-3.12-windows-x86_64-none" / "python.exe")


def parse(value: Any) -> tuple[str, int]:
    host, port = voice_power.parse(value)
    if urlsplit(value).hostname not in ("127.0.0.1", "localhost", "::1") or host not in ("127.0.0.1", "::1"):
        raise ValueError("comfy_url 只允许 127.0.0.1/localhost/::1")
    return host, port


def bind() -> tuple[str, int]:
    from .. import plugins
    try:
        cfg = plugins.plugin_settings(PLUGIN_ID)
    except Exception:
        try:
            cfg = json.loads((get_paths().config_dir / "image-generation.json").read_text(encoding="utf-8"))
        except FileNotFoundError:
            return parse(DEFAULT_URL)
    if not isinstance(cfg, dict):
        raise ValueError("生图设置必须是对象")
    # 兼容插件合并默认值的旧配置；显式错误字段、类型错误/坏 JSON 仍拒绝。
    return parse(cfg.get("comfy_url", DEFAULT_URL))


def _loaded() -> bool:
    from .. import plugins
    return PLUGIN_ID in plugins.loaded_ids()


def _argv(host: str, port: int) -> list[str]:
    _, python, entry, _ = _paths()
    return [str(python), str(entry), "--listen", host, "--port", str(port),
            "--reserve-vram", "1", "--disable-all-custom-nodes", "--offline", "--disable-auto-launch",
            "--whitelist-custom-nodes", "anima-role-ref-kv", "comfyui-dynamicprompts"]


def _same(a: str, b: str) -> bool:
    return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def _identity(host: str, port: int) -> re.Pattern[str]:
    args = _argv(host, port)
    _, python, _, base = _paths()
    quoted = lambda s: '(?:"' + re.escape(str(s)) + '"|' + re.escape(str(s)) + ')'
    return re.compile(r"^\s*(?:" + quoted(python) + "|" + quoted(base) + r")\s+"
                      + r"\s+".join(quoted(s) for s in args[1:-2])
                      + r"(?:\s+" + r"\s+".join(quoted(s) for s in args[-2:]) + r")?\s*$", re.I)


def pids(host: str, port: int) -> list[int] | None:
    """None = 身份未知。固定 venv/base exe 与整条 argv 必须同时成立。"""
    _, python, entry, base = _paths()
    try:
        import psutil
        procs = list(psutil.process_iter(["pid", "exe", "cmdline"]))
    except Exception:
        return None
    found = []
    rx = _identity(host, port)
    for proc in procs:
        try:
            exe = str(proc.info.get("exe") or "")
            args = proc.info.get("cmdline") or []
            cmd = " ".join(args)
            allowed = bool(exe) and any(_same(exe, str(p)) for p in (python, base))
            if (allowed and not cmd.strip()) or (not exe and str(entry).lower() in cmd.lower()):
                return None
            expected = _argv(host, port)
            # psutil gives real argv: never let joined text turn one injected argument into a valid tail.
            exact = (len(args) in (len(expected), len(expected) - 2)
                     and any(_same(args[0], str(p)) for p in (python, base))
                     and _same(args[1], str(entry)) and args[2:] in (expected[2:], expected[2:-2]))
            if allowed and exact and rx.fullmatch(cmd):
                found.append(int(proc.info["pid"]))
        except Exception:
            return None
    return found


def _port_up(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), 0.35):
            return True
    except OSError:
        return False


def _result(ok: bool, status: str, text: str, **extra) -> dict[str, Any]:
    return dict(ok=ok, status=status, 部件="comfy", text=text, **extra)


def _unknown():
    return _result(False, "unknown", "进程表或关键身份不可用，未做任何操作。")


def _guard():
    if not _loaded():
        return _result(False, "blocked", "生图插件未启用，未做任何操作。")
    try:
        return bind()
    except Exception:
        return _result(False, "blocked", "ComfyUI 地址设置不可用或无效，未做任何操作。")


def _pending():
    return _SPAWNED_AT is not None and time.monotonic() - _SPAWNED_AT < PENDING_S


def _start(host: str, port: int):
    global _SPAWNED_AT
    found = pids(host, port)
    if found is None:
        return _unknown()
    if found:
        return _result(True, "running", "ComfyUI 进程在跑，不代表生图已就绪；没有重复启动。", 进程数=len(found))
    if _pending():
        return _result(True, "pending", "刚提交过 ComfyUI 启动，尚未确认实例；没有重复启动。")
    if _port_up(host, port):
        return _result(False, "blocked", "端口被占用且无法证明归属；不认领、不启动。")
    install, _, _, _ = _paths()
    msg = power._spawn(_argv(host, port), cwd=str(install), log_name="comfy")
    if msg.startswith("起不来"):
        return _result(False, "failed", msg)
    _SPAWNED_AT = time.monotonic()
    return _result(True, "pending", "已提交 ComfyUI 启动；尚未确认端口、模型或生图就绪；日志见 logs\\comfy.out.log 与 comfy.err.log。")


def _stop(host: str, port: int):
    global _SPAWNED_AT
    found = pids(host, port)
    if found is None:
        return _unknown()
    if not found and _pending():
        return _result(False, "pending", "启动刚提交、实例还不可见；没有停止任何进程，稍后再关。")
    if not found and _port_up(host, port):
        return _result(False, "blocked", "端口在听但归属无法证明，未停止任何进程。")
    if not found:
        _SPAWNED_AT = None
        return _result(True, "stopped", "没有发现完整匹配实例，未停止任何进程。")
    got = power._stop_component("comfy", extra=["-ComfyHost", host, "-ComfyPort", str(port)])
    if got.get("ok"):
        _SPAWNED_AT = None
    return got


def start():
    with _LOCK:
        got = _guard()
        return got if isinstance(got, dict) else _start(*got)


def stop():
    with _LOCK:
        got = _guard()
        return got if isinstance(got, dict) else _stop(*got)


def stop_external():
    with _LOCK:
        try:
            got = bind()
        except Exception:
            return _result(False, "unknown", "取不到有效 ComfyUI 地址，保留未停。")
        return _stop(*got)


def restart():
    with _LOCK:
        got = _guard()
        if isinstance(got, dict):
            return got
        stopped = _stop(*got)
        if not stopped.get("ok"):
            return _result(False, stopped.get("status", "unknown"), "停止未完成，未启动。", 停=stopped, 起=None)
        time.sleep(SETTLE_S)
        started = _start(*got)
        return {**started, "停": stopped, "起": started}


def row():
    with _LOCK:
        try:
            host, port = bind()
            found = pids(host, port)
            up = _port_up(host, port)
        except Exception:
            return dict(部件="comfy", 名字=NAME, 手动=True, 说明=DESC + "；设置不可用", 在跑=False, 端口={}, 进程数=0)
        note = "；进程身份未知，保留" if found is None else ("；端口在听但未认领" if up and not found else "")
        return dict(部件="comfy", 名字=NAME, 手动=True, 说明=DESC + note, 在跑=bool(found),
                    端口={str(port): up}, 进程数=len(found or []))
