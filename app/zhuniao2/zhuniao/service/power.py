"""开关：把竹鸟现在还在用的部件，在界面上一键起停。

界面上的按钮就调这里。判定与起停都只做两件事：
  · 判活：端口在听 / 进程命令行匹配（跟 scripts\\zhuniao-start.ps1 里的判据一致）
  · 起停：detached 拉起（不占着界面请求）或用 powershell 按命令行杀

为什么不用 `scripts\\zhuniao-start.ps1` 一把梭：那个脚本是「缺哪个补哪个」的全量启动，
界面需要的是「单独起这一个 / 单独停这一个」，所以这里按部件做细粒度控制。
全量启动/关闭仍然走那两个脚本，保持一条路。

已退役（见 RETIRED）：本地模型代理 8890 与帮手接线员 tools\\dsh-relay.mjs。
它们不再是活动部件、不进「全开」、不再自动启动；旧脚本/旧界面传进它们的名字时
只返回明确的退役回执，不起进程、不杀进程，也不假装成功。

注意：停「竹鸟服务」等于停掉界面自己，所以那一支是**交给一个游离的 powershell** 去杀，
等它把 HTTP 响应先发回来再动手。
"""

from __future__ import annotations

import os
import re
import socket
import subprocess
import time
from dataclasses import dataclass
from typing import Any

from ..logx import get_logger
from ..paths import get_paths

log = get_logger("power", level="INFO")

CREATE_NO_WINDOW = 0x08000000
DETACHED_PROCESS = 0x00000008
NEW_PROCESS_GROUP = 0x00000200

# DETACHED_PROCESS makes cmd exit before its PowerShell batch child runs on this host.
FLAGS = CREATE_NO_WINDOW | NEW_PROCESS_GROUP

# 端口 → 谁在听（判活用）。gateway 的 5099 只是 SnowLuma 管理端，不代表 QQ 已登录。
# 退役部件（模型代理 8890 / 帮手接线员）不在这里：端口在听也不代表该由本程序管理。
PORTS: dict[str, tuple[int, ...]] = {
    "gateway": (3000, 3001, 5099),
    "service": (7712,),
    "worker": (),
}


def _gateway_entry() -> str:
    """本目录 SnowLuma 的入口绝对路径（判活/停止都只认它）。"""
    return str(get_paths().root / "tools" / "snowluma-v2.1.1" / "index.mjs")


def _gateway_pattern() -> str:
    """命令行匹配：只认本 root 下 SnowLuma 的 index.mjs，正反斜杠都算同一路径。"""
    return re.escape(_gateway_entry()).replace("\\\\", "[\\\\/]")


# 进程命令行匹配（停了谁 / 谁在跑）
PATTERNS: dict[str, str] = {
    "gateway": _gateway_pattern(),
    "service": "zhuniao\\.service",
    "worker": "zhuniao\\.worker",
}

DESC: dict[str, str] = {
    "gateway": "QQ 网关：SnowLuma（管理端 5099；3000/3001 只是接口端口，不等于小号已登录/已加载）",
    "service": "竹鸟服务：记忆、人格、工具、任务、这个界面（7712）",
    "worker": "后台署理：消化记忆、主动说话、日常维护（进程内线程）",
}

# 界面上显示的中文名（接口自己带出来，免得界面和脚本各写一份、改名字时漏一个）
NAMES: dict[str, str] = {
    "service": "竹鸟服务",
    "worker": "竹鸟署理",
    "gateway": "QQ 网关",
}

ORDER = ("service", "worker", "gateway")

# 手动部件：不进 ORDER、不随一键启动；语音工具手动启动，但跟随一键关闭。
MANUAL = ("voice",)

# 已退役：名字保留（旧界面/旧脚本/旧存档还会传），但拒绝执行、不起也不杀。
# 本次也没有进程操作授权：这里只说不做，旧实例不归本程序管理。
RETIRED = ("proxy", "relay")

RETIRED_TEXT = {
    "proxy": "模型通道（本地代理 127.0.0.1:8890）已退役：本程序不再拉起或管理它。"
             "要连模型请在设置页把地址改为上游直连地址并重新填写密钥；不会自动迁移旧配置。",
    "relay": "帮手接线员（tools\\dsh-relay.mjs）已退役：DSH 帮手不再经由这个 Node 转接。"
             "本程序不再拉起或管理它。",
}


def _retired(key: str) -> dict[str, Any]:
    """退役部件的统一回执：明确说不，不做任何进程操作。"""
    return {"ok": False, "status": "retired", "部件": key,
            "text": RETIRED_TEXT[key] + "没有启动或停止任何进程。"}


@dataclass
class Comp:
    key: str
    name: str
    desc: str
    running: bool
    ports: dict[int, bool]
    procs: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "部件": self.key,
            "名字": self.name,
            "说明": self.desc,
            "在跑": self.running,
            "端口": {str(p): v for p, v in self.ports.items()},
            "进程数": self.procs,
        }


# --------------------------------------------------------------------- 小工具


def _run(args: list[str], *, timeout: float = 25.0, env: dict[str, str] | None = None) -> tuple[int, str]:
    """跑一个命令，拿回 (退出码, 输出)。永不抛。"""
    try:
        got = subprocess.run(
            args,
            capture_output=True,
            timeout=timeout,
            env=env,
            creationflags=CREATE_NO_WINDOW,
        )
        out = (got.stdout or b"").decode("utf-8", "replace") + (got.stderr or b"").decode("utf-8", "replace")
        return got.returncode, out.strip()
    except Exception as exc:  # noqa: BLE001
        return -1, f"{type(exc).__name__}: {exc}"


def _ps(script: str, *, timeout: float = 30.0) -> tuple[int, str]:
    return _run(
        ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", script],
        timeout=timeout,
    )


def _port_up(port: int) -> bool:
    """端口在不在听——直接连一下（毫秒级）。以前每个端口起一次 powershell，六个部件要 9 秒。"""
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=0.35):
            return True
    except OSError:
        return False


_PORTS_CACHE: dict[str, Any] = {"at": 0.0, "up": {}}


def _probe_one(port: int) -> tuple[int, bool]:
    return int(port), _port_up(int(port))


def ports_up(ports: Any, *, ttl: float = 3.0) -> dict[int, bool]:
    """一批端口一起探：并行 + 短缓存。

    本机**没在听**的端口要等 0.35 秒才认输（TCP 握手超时），八个端口串着探就是
    2.9 秒——总览页每次刷新都白等这么久。改成并发探 + 缓存 3 秒，冷启动约 0.4 秒。
    """
    want = [int(p) for p in ports]
    now = time.time()
    cached = _PORTS_CACHE.get("up") or {}
    if cached and now - float(_PORTS_CACHE.get("at") or 0.0) < ttl and all(p in cached for p in want):
        return {p: bool(cached[p]) for p in want}
    out: dict[int, bool] = {}
    try:
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=min(8, max(1, len(want)))) as ex:
            for p, ok in ex.map(_probe_one, want):
                out[p] = ok
    except Exception:  # noqa: BLE001 - 线程池都起不来就老实串行
        for p in want:
            out[p] = _port_up(p)
    _PORTS_CACHE["at"] = now
    _PORTS_CACHE["up"] = dict(out)
    return out


_PROC_CACHE: dict[str, Any] = {"at": 0.0, "rows": []}


def _proc_rows(*, ttl: float = 4.0) -> list[tuple[int, str]]:
    """全机进程 (pid, 命令行)，短缓存。有 psutil 用它，没有才退回一次 PowerShell。"""
    now = time.time()
    if _PROC_CACHE["rows"] and now - float(_PROC_CACHE["at"]) < ttl:
        return _PROC_CACHE["rows"]  # type: ignore[return-value]
    rows: list[tuple[int, str]] = []
    try:
        import psutil  # type: ignore

        for p in psutil.process_iter(["pid", "cmdline"]):
            try:
                cmd = " ".join(p.info.get("cmdline") or [])
            except Exception:  # noqa: BLE001
                continue
            if cmd:
                rows.append((int(p.info["pid"]), cmd))
    except Exception:  # noqa: BLE001 - 没有 psutil 就退回 PowerShell
        code, out = _ps(
            "Get-CimInstance Win32_Process | ForEach-Object { \"$($_.ProcessId)`t$($_.CommandLine)\" }",
            timeout=25.0,
        )
        if code == 0:
            for line in out.splitlines():
                pid_s, _tab, cmd = line.partition("\t")
                if pid_s.strip().isdigit() and cmd.strip():
                    rows.append((int(pid_s.strip()), cmd.strip()))
    _PROC_CACHE["at"] = now
    _PROC_CACHE["rows"] = rows
    return rows


def _procs(pattern: str) -> list[int]:
    """按命令行匹配拿 pid 列表（python / node / LuckyLillia 都算）。"""
    rx = re.compile(pattern, re.IGNORECASE)
    return [pid for pid, cmd in _proc_rows() if rx.search(cmd)]


def _stop_command(key: str, delay: int = 0, extra: list[str] | None = None) -> list[str]:
    return ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
            "-File", str(get_paths().scripts_dir / "zhuniao-stop.ps1"),
            "-Component", key, "-DelaySeconds", str(delay), *(extra or []), "-ResultJson"]


def _stop_component(key: str, *, extra: list[str] | None = None) -> dict[str, Any]:
    import json
    code, text = _run(_stop_command(key, extra=extra), timeout=30)
    try:
        result = json.loads(text.splitlines()[-1])
        if (code != 0 or not isinstance(result, dict) or type(result.get("ok")) is not bool
                or any(type(result.get(k)) is not int or result[k] < 0 for k in ("stopped", "retained"))
                or (result["ok"] and result["retained"] != 0)):
            raise ValueError("invalid stop receipt")
    except (ValueError, IndexError):
        return dict(ok=False, status="unknown", 部件=key, text="停止未获有效回执；不自动重试")
    text = "部分实例保留或停止未确认"
    if result["ok"]:
        text = "停止检查完成" if result["stopped"] else "未发现可停止的匹配实例"
    return {**result, "部件": key, "text": text}


def _request_service_stop() -> dict[str, Any]:
    msg = _spawn(_stop_command("service", 2), cwd=_paths()["root"])
    return dict(ok=False, status="pending" if msg == "起来了（在后台）" else "failed",
                部件="service", text="已提交延迟停止；尚未确认服务退出" if msg == "起来了（在后台）" else "无法提交停止请求")


def _spawn(args: list[str], *, cwd: str, env: dict[str, str] | None = None, log_name: str = "") -> str:
    """游离拉起一个进程，返回一句人话。"""
    paths = get_paths()
    out = err = None
    # without log_name there is no log prep: the first possible failure is already CreateProcess.
    stage = "CreateProcess"
    try:
        if log_name:
            stage = "建日志目录"
            paths.logs_dir.mkdir(parents=True, exist_ok=True)
            stage = "打开 stdout 日志"
            out = open(paths.logs_dir / f"{log_name}.out.log", "ab")
            stage = "打开 stderr 日志"
            err = open(paths.logs_dir / f"{log_name}.err.log", "ab")
            stage = "CreateProcess"
        subprocess.Popen(
            args,
            cwd=cwd,
            env=env,
            stdout=out,
            stderr=err,
            creationflags=FLAGS,
            close_fds=True,
        )
    except Exception as exc:  # noqa: BLE001
        # 只在失败时读一次完整性 RID 作回执：不拦启动、不改 FLAGS/cwd/args、不重试。
        rid = gateway_integrity_rid()
        rid_text = "unknown" if rid is None else str(rid)
        log.exception(
            "起进程失败：阶段=%s RID=%s log_name=%s",
            stage, rid_text, log_name or "-",
        )
        return f"起不来：{type(exc).__name__}: {exc}（阶段：{stage}；完整性RID={rid_text}）"
    finally:
        for f in (out, err):
            try:
                if f:
                    f.close()
            except Exception:  # noqa: BLE001
                pass
    return "起来了（在后台）"


def _runtime_python(root: str) -> str:
    """Use only this distribution's locally created environment."""
    return os.path.join(root, ".venv", "Scripts", "python.exe")


def _paths():
    paths = get_paths()
    return {
        "python": _runtime_python(str(paths.root)),
        "app": str(paths.pack),
        "root": str(paths.root),
        "scripts": str(paths.scripts_dir),
        "tools": str(paths.tools_dir),
    }


# --------------------------------------------------------------------- 判活


def _pid_alive(pid: int) -> bool:
    try:
        import psutil  # type: ignore

        return bool(psutil.pid_exists(int(pid)))
    except Exception:  # noqa: BLE001
        pass
    try:  # 没有 psutil 就用 tasklist 粗判
        out = subprocess.run(
            ["tasklist", "/FI", f"PID eq {int(pid)}", "/NH"],
            capture_output=True,
            text=True,
            timeout=6,
            creationflags=FLAGS,
        ).stdout
        return str(int(pid)) in out
    except Exception:  # noqa: BLE001
        return False


def status() -> dict[str, Any]:
    """现在活动的部件各自什么状态（退役件不列）。"""
    from .. import schedule  # 署理 = 本进程心跳线程（v2）

    comps: list[Comp] = []
    for key in ORDER:
        ports = ports_up(PORTS[key])
        procs = len(_procs(PATTERNS[key])) if PATTERNS[key] else 0
        running = (any(ports.values()) if ports else False) or procs > 0
        if key == "worker":
            running = schedule.alive()  # 线程判活，进程表看不见它
        comps.append(Comp(key, NAMES.get(key, key), DESC[key], running, ports, procs))
    rows = [c.as_dict() for c in comps]
    from .. import plugins
    if "org.zhuniao.voice" in plugins.loaded_ids():
        from . import voice_power
        rows.append(voice_power.row())  # 手动部件：不进「全开」
    return {
        "部件": rows,
        "全开": all(c.running for c in comps),
        "开着的": [c.key for c in comps if c.running],
        "时间": time.strftime("%Y-%m-%d %H:%M:%S"),
    }


def is_up(key: str) -> bool:
    for c in status()["部件"]:
        if c["部件"] == key:
            return bool(c["在跑"])
    return False


# --------------------------------------------------------------------- 起

START_HINT = {
    "service": "起竹鸟服务（她的大脑 + 这个界面）",
    "worker": "起后台署理",
    "gateway": "起 QQ 网关（SnowLuma 管理端 5099；小号需在管理端手动加载）",
}

# 低/未知令牌下起网关的固定提示：低完整性令牌会沿启动链继承，改 ACL、强制管理员都不根治。
GATEWAY_LOW_INTEGRITY_HINT = (
    "请关闭以受限令牌启动的竹鸟/代理父链，然后在正常桌面用资源管理器双击 scripts\\启动QQ网关.cmd"
    "（不需要管理员）；界面上「起」不接管这种环境。"
)


def gateway_integrity_rid() -> int | None:
    """当前进程令牌的完整性 RID；读不到返回 None（未知，不得当正常）。"""
    try:
        from ..windows_integrity import current_integrity_rid

        return current_integrity_rid()
    except Exception:  # noqa: BLE001 - 读不到就当未知
        return None


def gateway_integrity_blocked() -> dict[str, Any] | None:
    """网关启动前的完整性门：低令牌或未知一律拦，返回拦截回执；正常返回 None。"""
    rid = gateway_integrity_rid()
    if rid is not None and rid >= 8192:
        return None
    shown = "unknown" if rid is None else str(rid)
    return {
        "ok": False,
        "status": "blocked",
        "部件": "gateway",
        "完整性RID": rid,
        "text": (
            f"网关未启动：当前进程令牌完整性过低或未知（RID={shown}）。"
            "低令牌会沿启动链继承，改 ACL 或强制管理员都不根治。" + GATEWAY_LOW_INTEGRITY_HINT
        ),
        "提示": START_HINT["gateway"],
    }


def start(key: str, *, owner: Any = None) -> dict[str, Any]:
    """起一个部件。已经在跑就直说；退役件明确拒绝，不起进程。"""
    if key in RETIRED:
        log.info("起 %s：已退役，未提交任何进程", key)
        return _retired(key)
    if key == "voice":
        from . import voice_power

        return voice_power.start()
    if key == "worker":
        from .. import schedule

        got = owner.start_worker() if owner is not None else schedule.start_result()
        log.info("起 worker：%s", got["text"])
        return {**got, "部件": key, "提示": START_HINT[key]}
    p = _paths()
    # 网关不走泛判活：端口任一在听不等于「本目录的管理端」。统一交给正式脚本核 owner + HTTP。
    if key != "gateway" and is_up(key):
        return {"ok": True, "部件": key, "text": f"{key} 已经在跑，没动它"}

    if key == "service":
        return start_all(with_qq=False)
    elif key == "gateway":
        # 网关起停只在 scripts\start-gateway.ps1（SnowLuma：固定 ROOT\tools\snowluma-v2.1.1 + 内置 node）。
        # 低/未知令牌在这里就拦住，连脚本都不拉起，更不碰已存在的实例。
        blocked = gateway_integrity_blocked()
        if blocked:
            log.info("起 gateway：未提交（RID=%s）", blocked["完整性RID"])
            return blocked
        script = get_paths().scripts_dir / "start-gateway.ps1"
        if not script.exists():
            return {"ok": False, "status": "failed", "部件": key,
                    "text": "找不到 scripts\\start-gateway.ps1，未启动", "提示": START_HINT[key]}
        # 裸 Popen powershell 在本机无控制台时会连第一行都跑不到（此前实测），所以仍走 cmd /c 这层
        # CreateProcess 桥；但只包装独立正式入口，不带全量启动、不打开浏览器、不 pause。
        spawned = _spawn(
            ["cmd", "/d", "/c", "powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)],
            cwd=p["root"],
            log_name="gateway-start",
        )
        # 只报「提交了检查」，不报成功：管理端是否就绪由脚本自己核（5099 + HTTP + owner）。
        msg = spawned if spawned.startswith("起不来") else (
            "已提交独立网关启动检查，尚未确认管理端就绪；结果见 logs\\gateway-start.out.log 与 err.log"
        )
    else:
        return {"ok": False, "部件": key, "text": f"不认识这个部件：{key}"}

    log.info("起 %s：%s", key, msg)
    ok = not msg.startswith("起不来")
    return {"ok": ok, "status": "pending" if ok else "failed", "部件": key,
            "text": msg, "提示": START_HINT.get(key, "")}


def start_all(*, with_qq: bool = True) -> dict[str, Any]:
    """一键启动：交给启动脚本，按「QQ 网关 → 竹鸟服务」的顺序补。

    不直接 Popen powershell：今晚实测 detached 且无父控制台的 powershell 连脚本
    第一行都没跑到就没了（启动流水账零新增）。改走 cmd /c 代理脚本，机制是
    纯 CreateProcess 链，输出兜底进 logs\\启动竹鸟-console.log，每次点击都留底。
    """
    paths = get_paths()
    if with_qq:
        blocked = gateway_integrity_blocked()
        if blocked:
            log.info("一键启动：未提交（RID=%s）", blocked["完整性RID"])
            return {"ok": False, "status": "blocked",
                    "text": "未提交一键启动，QQ 网关要求正常桌面启动；其他部件可单独启动",
                    "提示": GATEWAY_LOW_INTEGRITY_HINT, "完整性RID": blocked["完整性RID"]}
    launcher = paths.scripts_dir / "启动竹鸟-后台.cmd"
    flags = ["-WithQQ"] if with_qq else []
    if launcher.exists():
        msg = _spawn(["cmd", "/d", "/c", str(launcher), *flags], cwd=paths.root, log_name="start-all")
    else:
        msg = _spawn(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(paths.scripts_dir / "zhuniao-start.ps1"), *flags],
            cwd=paths.root,
            log_name="start-all",
        )
    ok = not msg.startswith("起不来")
    return {"ok": ok, "status": "pending" if ok else "failed",
            "text": "已提交启动，尚未确认各部件就绪；QQ 可能需要扫码登录，流水在 logs\\启动竹鸟.log" if ok else "启动脚本创建失败",
            "明细": msg}


# --------------------------------------------------------------------- 停


def stop(key: str, *, owner: Any = None, deadline: float | None = None) -> dict[str, Any]:
    """停一个部件。停「服务」时先回话、再让游离脚本动手。退役件只回退役。"""
    if key in RETIRED:
        log.info("停 %s：已退役，未提交任何进程", key)
        return _retired(key)
    if key == "voice":
        from . import voice_power

        return voice_power.stop()
    if key == "service":
        return _request_service_stop()
    if key == "worker":
        from .. import schedule

        got = schedule.stop_result(deadline=deadline)
        log.info("停 worker：%s", got["text"])
        return {**got, "部件": key}
    if key == "all":
        return stop_all(owner=owner, deadline=deadline)
    if key != "gateway":
        return {"ok": False, "部件": key, "text": "不认识这个部件"}
    return _stop_component(key)


def stop_all(*, owner: Any = None, deadline: float | None = None) -> dict[str, Any]:
    """Keep worker's finite shutdown receipt; never claim asynchronous self-stop succeeded.

    只停现在还由本程序管理的部件：退役的模型代理/接线员不在这里，
    本次也没有进程操作授权；全停不再替旧引擎做任何事。
    """
    from .. import schedule
    results = {key: _stop_component(key) for key in ("gateway",)}
    # 语音跟随一键关闭：插件停用只是隐藏入口，不能漏关已启动的实例；地址取不到就报明。
    from . import voice_power

    results["voice"] = voice_power.stop_external()
    worker = schedule.stop_result(deadline=deadline)
    results["worker"] = worker
    if not worker.get("ok"):
        return dict(ok=False, status=worker.get("status", "stopping"), text="署理未退出；未强停服务", 明细=results)
    results["service"] = _request_service_stop()
    return dict(ok=False, status=results["service"]["status"], text="停止请求已处理，服务退出尚未确认；保留项见明细", 明细=results)


def restart(key: str, *, owner: Any = None, deadline: float | None = None) -> dict[str, Any]:
    """先停再起。停服务要等一会儿端口才放得开。退役件直接拒绝，不先停再起。"""
    if key in RETIRED:
        log.info("重启 %s：已退役，未提交任何进程", key)
        return _retired(key)
    if key == "voice":
        from . import voice_power

        return voice_power.restart()
    if key == "all":
        out = stop_all(owner=owner, deadline=deadline)
        time.sleep(1.0)
        return out
    # 网关：先过完整性门再去停——不允许低令牌先把正常实例关掉、然后报起不了。
    if key == "gateway":
        blocked = gateway_integrity_blocked()
        if blocked:
            return {"ok": False, "status": "blocked", "部件": key, "完整性RID": blocked["完整性RID"],
                    "text": "未重启，也没有先关现有实例：当前令牌完整性过低或未知。" + GATEWAY_LOW_INTEGRITY_HINT,
                    "停": None, "起": None, "明细": {"停": None, "起": None}}
    stopped = stop(key, owner=owner, deadline=deadline)
    if not stopped.get("ok"):
        return {"ok": False, "status": stopped.get("status", "stopping"), "部件": key,
                "text": "停止未完成，未启动：" + stopped.get("text", ""),
                "停": stopped.get("text"), "起": None, "明细": {"停": stopped, "起": None}}
    if key == 'worker' and deadline is not None and time.monotonic() >= deadline:
        return dict(ok=False, status='timeout', 部件=key, text='停止预算已耗尽，未重启署理')
    if key != 'worker':
        time.sleep(3.0 if key in ("gateway", "service") else 1.0)
    started = start(key, owner=owner)
    return {"ok": bool(started.get("ok")), "部件": key, "停": stopped.get("text"), "起": started.get("text"),
            **({"text": "停止回执：" + stopped["text"] + "；启动回执：" + started["text"]} if key == "worker" else {}),
            **({"status": started["status"]} if "status" in started else {}),
            "明细": {"停": stopped, "起": started}}
