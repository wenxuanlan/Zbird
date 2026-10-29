"""后台署理：竹鸟的心脏起搏器。

每 tick 一次，按「该干什么」的顺序干活：
1. **主动开口**（proactive）——定时、限量、过 gate；
2. **消化白天的对话**（study）——到点了、有新内容才消化；
3. **日常维护**——坏掉的表情包、每日追番表、账目（会话记忆的清理不在自动维护里，
   只走显式手动 memory.tidy / purge）。

任务推进与后台认图已退役：任务归统一工作 Runtime 执行，认图只由模型自己主动调用视觉。
这里不再有 do_tasks / do_look，也不要再长回来。
日摘要同样不在自动圈里：do_daily_summary 保留给显式调用方，tick 不再自动生成。

设计原则：每件事都用 meta 里的时间戳做幂等闸门，
**重启进程不会重复干**，也不会因为错过一次就永远不干。
"""

from __future__ import annotations

import math
import threading
import time
from typing import Any

from . import faces, memory, memory_backup, tasks
from .config import clean_hours, get_config
from .db import ensure_schema, meta_get, meta_set, rows
from .logx import get_logger
from .outbound_gate import (
    GateClosed, OutboundGate, bind_operation, current_operation, operation_scope, service_gate,
)
from .textutil import now_ms, ts_text

log = get_logger("worker")

KEY_TICK = "last_tick_ms"
KEY_PROACTIVE = "last_proactive_ms"
KEY_PROACTIVE_TRY = "last_proactive_try_ms"
KEY_STUDY = "last_study_ms"
KEY_STUDY_SLOT = "last_study_slot_"
KEY_ANIME = "last_anime_ms"
KEY_CLEAN = "last_clean_ms"
KEY_JOB = "worker_started_ms"

# 未绑定消化的同进程重入闸门；整个未绑定执行期间持锁。
_UNBOUND_LOCK = threading.Lock()


# --------------------------------------------------------------------------
# 闸门
# --------------------------------------------------------------------------


def _since(key: str) -> float:
    raw = meta_get(key, "0")
    try:
        return (now_ms() - int(raw)) / 60_000.0
    except ValueError:
        return 1e9


def _mark(key: str) -> None:
    meta_set(key, str(now_ms()))


def _hour(now: int) -> int:
    return time.localtime(now / 1000).tm_hour


def _local_day(now: int) -> str:
    tm = time.localtime(now / 1000)
    return f"{tm.tm_year:04d}-{tm.tm_mon:02d}-{tm.tm_mday:02d}"


# --------------------------------------------------------------------------
# 每一件事
# --------------------------------------------------------------------------


def do_proactive(*, budget: int = 2) -> dict[str, Any]:
    """主动说话 / 发表情。闸门：proactive_min_gap_min。"""

    from . import proactive

    cfg = get_config()
    gap = int(cfg.get("proactive_min_gap_min", 45))
    if _since(KEY_PROACTIVE) < gap:
        return {"跳过": f"距上次主动 {_since(KEY_PROACTIVE):.0f} 分钟，未到 {gap} 分钟"}

    # 没找到合适的人说话时不能也把「45 分钟」用掉——那样这一轮白跑，下一轮得再等 45 分钟。
    # 空跑只记「试过了」，5 分钟后可以再试；真说出话/发了表情才算用掉一个间隔。
    last_try = meta_get(KEY_PROACTIVE_TRY, "0") or "0"
    try:
        since_try = (now_ms() - int(last_try)) / 60_000.0
    except (TypeError, ValueError):
        since_try = 1e9
    if since_try < 5:
        return {"跳过": "刚才看过一圈，没谁合适（5 分钟内不重复看）"}

    got = proactive.round_(budget=budget)
    if got.get("主动说话") or got.get("表情包"):
        _mark(KEY_PROACTIVE)
        meta_set(KEY_PROACTIVE_TRY, "0")
        log.info("主动了一轮：%s", got)
    else:
        meta_set(KEY_PROACTIVE_TRY, str(now_ms()))
        log.info("主动看过一圈，没谁合适：%s", got)
    return got


def _paged_catchup() -> dict[str, Any] | None:
    """分页追赶视图：paged 未启用/读不出返回 None；轻轮与四时段共用这一处判定。

    有进行中的轮、到点重试或待恢复回执时沿用既有心跳继续，不等四时段。
    """

    from . import study_paged

    try:
        if not study_paged.enabled():
            return None
        info = study_paged.backlog()
    except Exception:
        return None
    if not isinstance(info, dict) or info.get("messages") is None:
        return None
    return info


def _wants_catchup(info: dict[str, Any] | None) -> bool:
    if not info:
        return False
    return (info.get("recovery_pending") is True
            or int(info.get("catchup_messages") or 0) > 0
            or int(info.get("retry_due") or 0) > 0)


def do_study(*, force: bool = False) -> dict[str, Any]:
    """持久绑定直接调度；未绑定按 consolidate_hours 每小时一次（尝试不代表成功）。

    分页模式下若已有追赶中的轮、到点的失败重试或待恢复回执，则绕开四时段和
    最少条数闸门继续跑；恢复/追赶不占用本小时的自动时点。学习/署理开关照旧。
    """

    from .study_runtime import delegate_if_bound

    delegated = delegate_if_bound(force=force)
    if delegated is not None:
        return delegated

    from . import study

    cfg = get_config()

    def run(forced: bool) -> dict[str, Any]:
        from . import study_paged

        try:
            paged_on = study_paged.enabled()
        except Exception:
            # 开关读不出来就不猜模式，也不拿旧短期条数当闸门。
            return {"跳过": "分页开关状态读不出来，先不消化"}
        catchup = False
        if paged_on:
            # 分页模式的积压按各会话游标算；不再拿短期记忆条数冒充。
            info = study_paged.backlog()
            pending = info["messages"]
            if pending is None:
                return {"跳过": "分页积压读不出来，先不消化"}
            # 有回执待恢复时零积压也要进一轮：run 会先恢复，不会调新模型。
            recovery_pending = info.get("recovery_pending") is True
            pending = int(pending)
            # 已有追赶中的轮或到点的重试：继续跑，不看最少条数。
            catchup = (int(info.get("catchup_messages") or 0) > 0
                       or int(info.get("retry_due") or 0) > 0)
        else:
            recovery_pending = False
            pending = int(
                rows("SELECT COUNT(*) AS n FROM memories WHERE kind='短期' AND ts_ms>?", (memory.last_consolidate_ms(),))[0]["n"]
                or 0
            )
        if not forced and not recovery_pending and not catchup and pending < int(cfg.get("consolidate_min_new", 8)):
            return {"跳过": f"只有 {pending} 条新对话，不值得消化"}
        if not forced:
            # 只在实际调用前记录本次尝试；手动 force 不动自动闸门。
            _mark(KEY_STUDY)
        got = study.consolidate(force=forced)
        log.info("消化尝试返回：%s", {k: v for k, v in got.items() if k != "明细"})
        return got

    if not force and not cfg.get("learn_enabled"):
        return {"跳过": "学习开关关着"}

    # force 与自动调度共用同一把非阻塞锁：同一进程不允许两路消化并发。
    if not _UNBOUND_LOCK.acquire(blocking=False):
        return {"跳过": "上一轮消化还没结束"}
    try:
        if force:
            return run(True)

        if _wants_catchup(_paged_catchup()):
            # 分页追赶不算用掉本小时的自动时点：跑完仍等真正的时段开新轮。
            return run(False)

        now = now_ms()
        hour = _hour(now)
        if hour not in (clean_hours(cfg.get("consolidate_hours")) or []):
            return {"跳过": "还没到消化时间"}
        key = f"{KEY_STUDY_SLOT}{hour:02d}"
        day = _local_day(now)
        if meta_get(key, "") == day:
            return {"跳过": "这个小时已经尝试过消化"}
        # 先落盘本时点：新料不足或后面出错也算用过，错过的小时不补跑。
        meta_set(key, day)
        return run(False)
    finally:
        _UNBOUND_LOCK.release()


def do_daily_summary():
    """Unbound is zero I/O; never fall back to legacy study/model/config."""
    from .daily_summary_runtime import delegate_if_bound
    try:
        return delegate_if_bound()
    except Exception as exc:
        log.warning("日摘要出错类别：%s", type(exc).__name__)
        return {"ok": False, "status": "failed"}


def do_maintenance() -> dict[str, Any]:
    """日常维护：坏表情包、追番表、老化提醒、没干完的活、向量索引涓流。

    只做非记忆维护：记忆清理已从自动维护里拿掉（会删短期/合并印象），
    过期短期清理与合并只走显式手动 memory.tidy / purge API。
    向量索引是检索基础设施，不是消化产物，继续保留。
    """

    out: dict[str, Any] = {}

    if _since(KEY_CLEAN) > 60 * 24:
        out["坏掉的表情包"] = faces.cleanup_broken()
        out["表情包去重"] = faces.dedup_existing() if hasattr(faces, "dedup_existing") else 0
        _mark(KEY_CLEAN)

    cfg = get_config()
    if cfg.get("anime_enabled") and _since(KEY_ANIME) > 60 * 20:
        try:
            from .tools.net import anime_schedule

            got = anime_schedule(when="season")
            out["追番表"] = (got.get("text", "") if isinstance(got, dict) else got)[:120]
            if not isinstance(got, dict) or got.get("ok") is True:
                _mark(KEY_ANIME)
        except Exception as exc:
            out["追番表"] = f"没刷成：{exc}"

    out["老化提醒"] = len(tasks.aging(days=int(cfg.get("task_aging_days", 7))))
    out["没干完的活"] = tasks.open_count()

    # 记忆向量涓流建索引（embedding 开了才动；CF 挂了不拖垮维护圈）
    try:
        from . import embedding

        got = embedding.ensure_indexed()
        if got:
            out["向量索引"] = f"嵌了 {got} 条"
    except Exception as exc:
        out["向量索引"] = f"没嵌成：{exc}"
    return out


# --------------------------------------------------------------------------
# 一圈 / 常驻
# --------------------------------------------------------------------------


def tick_builtin(*, heavy: bool = True) -> dict[str, Any]:
    """内置的一圈：主动（heavy 再加消化 / 维护）。

    平时由 org.zhuniao.daily 插件接管调度；插件没装或没接管时走这里兜底。
    （本函数不写 KEY_TICK——那个幂等闸只归 tick() 管。）
    """

    out: dict[str, Any] = {"时间": ts_text(now_ms(), with_seconds=True)}

    for name, fn in (("主动", do_proactive),):
        try:
            out[name] = fn()
        except Exception as exc:  # 一件事崩了不能拖垮这一圈
            log.warning("%s 出错：%s", name, exc)
            out[name] = {"出错": str(exc)[:300]}

    if heavy:
        for name, fn in (("消化", do_study), ("维护", do_maintenance)):
            try:
                out[name] = fn()
            except Exception as exc:
                log.warning("%s 出错：%s", name, exc)
                out[name] = {"出错": str(exc)[:300]}
    else:
        # 轻轮只续跑已有分页追赶（剩余页/到点重试/待恢复回执），不启动新轮；
        # 新轮仍由 heavy 的四个消化时段开。
        if _wants_catchup(_paged_catchup()):
            try:
                out["消化"] = do_study()
            except Exception as exc:
                log.warning("%s 出错：%s", "消化", exc)
                out["消化"] = {"出错": str(exc)[:300]}

    return out


# 与生命周期锁分离：插件可在一圈内调用 start/stop；重入 tick 必须立即 busy。
_tick_lock = threading.Lock()


def tick(*, heavy: bool = True) -> dict[str, Any]:
    """手动/周期共用执行门控；忙或关闭时不执行任何业务工序。

    开关只控制执行、不改变线程存活；在途一圈不取消，下一入口读取新值。
    """
    if not _tick_lock.acquire(blocking=False):
        return {"ok": False, "status": "busy", "跳过": "署理正在执行一圈，本次未执行"}
    try:
        # 保持配置的 bool 真值语义；缺键按真实配置默认值 True 处理。
        if not bool(get_config().get("worker_enabled", True)):
            return {"ok": False, "status": "disabled", "跳过": "署理开关已关闭，本次未执行"}
        return _tick_once(heavy=heavy)
    finally:
        _tick_lock.release()


def _memory_backup(started: int) -> dict[str, Any]:
    """到点备份一次记忆；任何异常只回报类型名，绝不打断心跳。

    两天一次/失败退避都在 memory_backup.run_if_due 内部判定，这里每圈只问一次。
    """
    try:
        got = memory_backup.run_if_due(now_ms=started)
        return got if isinstance(got, dict) else {"ran": False, "ok": False,
                                                  "reason": "bad_result"}
    except Exception as exc:  # 备份再重要也不能拖死这一圈
        # 只记类型名：异常正文可能带路径/内容，不进日志。
        log.warning("记忆备份出错：%s", type(exc).__name__)
        return {"ran": False, "ok": False, "reason": "error",
                "error": type(exc).__name__}


def _tick_once(*, heavy: bool = True) -> dict[str, Any]:
    """仅由持执行锁的 tick 调用；heavy=False 保持原有轻活语义。"""
    started = now_ms()
    meta_set(KEY_TICK, str(started))

    # 先判断一次是否该备份（light/heavy/插件接管都只此一次；内部两日/退避门控）。
    backup = _memory_backup(started)

    # 署理自动圈只管授权的六类记忆；日摘要不在其中，独立 do_daily_summary 由显式调用方触发。

    # 插件先接：日常心跳这类策略归插件（org.zhuniao.daily）。没人接管才走内置兜底。
    from . import plugins

    if plugins.run_on_tick(started, heavy=heavy):
        return {
            "时间": ts_text(started, with_seconds=True),
            "由": "插件接管",
            "记忆备份": backup,
            "耗时秒": round((now_ms() - started) / 1000, 2),
        }

    out = tick_builtin(heavy=heavy)
    out["记忆备份"] = backup
    out["耗时秒"] = round((now_ms() - started) / 1000, 2)
    return out


def status() -> dict[str, Any]:
    cfg = get_config()
    return {
        "署理开着": bool(cfg.get("worker_enabled")) and alive(),
        "线程活着": alive(),
        "扫一圈间隔秒": int(cfg.get("worker_tick_s", 60)),
        "上次扫": ts_text(int(meta_get(KEY_TICK, "0") or 0)) if meta_get(KEY_TICK) else "还没扫过",
        "上次主动": ts_text(int(meta_get(KEY_PROACTIVE, "0") or 0)) if meta_get(KEY_PROACTIVE) else "还没主动过",
        "上次消化": "上次尝试：" + ts_text(int(meta_get(KEY_STUDY, "0") or 0)) if meta_get(KEY_STUDY) else "还没尝试过",
        "开机时间": ts_text(int(meta_get(KEY_JOB, "0") or 0)) if meta_get(KEY_JOB) else "",
        "手头的活": tasks.stats(),
        "主动账": _proactive_note(cfg),
    }


def _proactive_note(cfg: Any) -> str:
    n = int(rows("SELECT COUNT(*) AS n FROM proactive WHERE ts_ms>?", (now_ms() - 86_400_000,))[0]["n"] or 0)
    return f"24小时 {n} 次 / 上限 {int(cfg.get('proactive_daily_cap', 6))} 次"


# --------------------------------------------------------------------------
# 进程内心跳（v2：署理不再是独立进程，就是本进程里的一个线程）
# --------------------------------------------------------------------------

_thread: threading.Thread | None = None
_thread_gate: OutboundGate | None = None
_stop = threading.Event()
_lifecycle_lock = threading.Lock()


def start() -> str:
    """兼容字符串调用方；生命周期操作只执行一次。"""
    return start_result()["text"]


def start_result(*, gate: OutboundGate | None = None) -> dict[str, Any]:
    """起心跳线程；捕获发送代，旧代未退出时不另起一代。"""
    global _thread, _stop, _thread_gate
    with _lifecycle_lock:
        try:
            selected = gate if gate is not None else service_gate()
            existing = current_operation()
            if existing is not None:
                existing.gate.check(existing)
                if selected is not None and existing.gate is not selected:
                    raise GateClosed("cannot replace a bound outbound generation")
                selected = existing.gate
            if selected is None:
                # 首次独立调用只借 bootstrap，不擅自切到 service 模式。
                with operation_scope() as bootstrap:
                    selected = bootstrap.gate
                    selected.revoke(bootstrap)
        except GateClosed:
            return {"ok": False, "status": "gate_closed", "text": "署理未启动：发送代已关闭或请求代不匹配"}
        if _thread is not None and _thread.is_alive():
            if selected is not _thread_gate:
                return {"ok": False, "status": "gate_mismatch", "text": "署理旧发送代线程尚未退出，不能换代"}
            if _stop.is_set():
                return {"ok": False, "status": "stopping", "text": "署理正在停止，线程尚未退出"}
            return {"ok": True, "status": "running", "text": "署理已经在跑"}
        _thread = None
        _thread_gate = None
        try:
            check = selected.new_operation()
            selected.revoke(check)
        except GateClosed:
            return {"ok": False, "status": "gate_closed", "text": "署理未启动：发送代不再接受新工序"}
        gap = int(get_config().get("worker_tick_s", 60))
        ensure_schema()  # 独立 start 也显式准备数据库，不依赖 meta_set 偷建库
        meta_set(KEY_JOB, str(now_ms()))
        _stop = threading.Event()  # 每代独立；永不清除旧代的停止信号
        _thread_gate = selected
        try:
            _thread = threading.Thread(target=_loop, args=(gap, _stop, selected), name="zhuniao-heartbeat", daemon=True)
            _thread.start()
        except BaseException:
            _stop.set()
            if _thread is not None and not _thread.is_alive():
                _thread = None
            if _thread is None:
                _thread_gate = None
            raise
        log.info("署理线程开工，间隔 %s 秒", gap)
        return {"ok": True, "status": "running", "text": f"署理线程开工，间隔 {gap} 秒"}


def stop() -> str:
    """兼容字符串调用方；生命周期操作只执行一次。"""
    return stop_result()["text"]


def stop_result(*, deadline: float | None = None) -> dict[str, Any]:
    """停心跳线程；deadline 为绝对 monotonic 截止，默认兼容五秒。"""
    global _thread, _thread_gate
    default_deadline = deadline is None
    if deadline is None:
        deadline = time.monotonic() + 5
    elif isinstance(deadline, bool) or not isinstance(deadline, (int, float)) or not math.isfinite(deadline):
        raise ValueError("deadline must be a finite monotonic timestamp")
    from .daily_summary_runtime import close_admission
    close_admission()
    if not _lifecycle_lock.acquire(timeout=min(threading.TIMEOUT_MAX, max(0, deadline - time.monotonic()))):
        return {"ok": False, "status": "timeout", "text": "署理停止已到截止时间，生命周期状态忙"}
    try:
        thread = _thread
        if thread is None or not thread.is_alive():
            _thread = None
            _thread_gate = None
            return {"ok": True, "status": "stopped", "text": "署理本来就没在跑"}
        _stop.set()
        if thread is threading.current_thread():
            return {"ok": False, "status": "stopping", "text": "署理正在停止，等待当前一圈退出"}
    finally:
        _lifecycle_lock.release()
    # 不持状态锁等待：当前 tick 也可能调用 start/stop。
    thread.join(timeout=min(threading.TIMEOUT_MAX, max(0, deadline - time.monotonic())))
    if not _lifecycle_lock.acquire(timeout=min(threading.TIMEOUT_MAX, max(0, deadline - time.monotonic()))):
        return {"ok": False, "status": "timeout", "text": "署理停止已到截止时间，生命周期状态忙"}
    try:
        if thread.is_alive():
            text = "署理停止超时（5 秒），线程尚未退出" if default_deadline else "署理停止已到截止时间，线程尚未退出"
            return {"ok": False, "status": "timeout", "text": text}
        if _thread is not thread and _thread is not None and _thread.is_alive():
            # join 期间其他调用已启动新代：旧代退出不等于整个 worker 停止。
            state = "stopping" if _stop.is_set() else "running"
            return {"ok": False, "status": state, "text": "署理旧代已退出，但新代线程尚未退出"}
        _thread = None
        _thread_gate = None
        log.info("署理线程收工")
        return {"ok": True, "status": "stopped", "text": "署理线程收工"}
    finally:
        _lifecycle_lock.release()


def alive() -> bool:
    """心跳线程活着没。"""
    with _lifecycle_lock:
        return bool(_thread is not None and _thread.is_alive())


def _loop(gap: int, stop_event: threading.Event, gate: OutboundGate) -> None:
    tick_no = 0
    while not stop_event.wait(gap):  # 可中断的睡眠：stop() 一喊就醒
        tick_no += 1
        try:
            operation = gate.new_operation()
            try:
                with bind_operation(operation):
                    gate.check(operation)
                    got = tick(heavy=tick_no % 10 == 1)
            finally:
                gate.revoke(operation)
            if got.get("status") == "busy":
                log.info("署理忙，本次周期跳过（未执行）")
            elif got.get("status") == "disabled":
                log.debug("署理开关已关闭，本次周期跳过（未执行）")
        except GateClosed:
            stop_event.set()
            break  # 固定旧代被拒后退出，永不借用新的全局 gate。
        except Exception as exc:  # 一圈崩了不能让线程死
            log.exception("这一圈整个崩了：%s", exc)
    log.info("署理循环退出")
