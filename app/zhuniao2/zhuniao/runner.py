"""干活的人：兼容入口，只排队，不再自己跑模型。

2.0 的「活」以前由这里一步步推（每次一次带工具的完整推理）。现在统一工作 Runtime 是
唯一执行体：跑模型、串行锁、真实线程跟踪、授权检查、会话落盘都在那边。这里只剩兼容壳：
- `run(tid)` 只把活交回统一工作队列并唤醒同一个 Runtime，不同步跑 brain。
- 没有主人预授权的活返回 ok=False 说明原因，绝不隐式授权、不给旧任务自由拿工具。
- `auto_pick()` 返回空：schedule / 主动会话的自动发动旧任务退役（历史不自动迁移）。
"""

from __future__ import annotations

from typing import Any

from . import execution, free_activity_runtime, tasks, work_runs
from .db import rows


def run(
    tid: str,
    *,
    max_steps: int | None = None,   # 兼容旧签名，已不生效
    budget_s: int | None = None,   # 兼容旧签名，已不生效
    source: str = "署理",
    automatic: bool = False,
) -> dict[str, Any]:
    """兼容排队入口：找到已授权的 work_run 就唤醒 Runtime 排队；不自己执行模型。"""

    tid = str(tid)
    task = tasks.require_owned(tid) if execution.current() is not None else tasks.get(tid)
    if not task:
        return {"ok": False, "为什么": f"没有这个活：{tid}"}
    run_row = work_runs.by_tid(tid)
    if run_row is None:
        return {"ok": False, "为什么": (
            f"这个活（{tid}）没有主人的预授权入口：需要主人在统一工作队列里给它建一条带授权的活，"
            "本入口不隐式授权，也不给旧任务自由拿工具")}
    status = str(run_row.get("status") or "")
    if status in work_runs.TERMINAL:
        return {"ok": False, "为什么": f"这件活的统一运行已经结束（{status}），不再执行",
                "排队": str(run_row.get("id") or "")}
    if status not in work_runs.PENDING:
        return {"ok": False, "为什么": f"这件活的统一运行先停下了（{status}）：需要人工核对，本入口不自动重试",
                "排队": str(run_row.get("id") or "")}
    free_activity_runtime.wake()   # 只叫醒同一个 Runtime，由它按队列推
    return {"ok": True, "排队": str(run_row.get("id") or ""), "状态": status,
            "为什么": "已交给统一工作 Runtime 排队；本入口不再自己跑模型"}


def auto_pick(*, limit: int = 2) -> list[dict[str, Any]]:
    """自动发动旧任务退役：历史和查询还在，自动挑选不再发生。"""

    return []


def stats() -> dict[str, Any]:
    row = rows(
        "SELECT COUNT(*) AS n, SUM(CASE WHEN status='在干' THEN 1 ELSE 0 END) AS open FROM tasks"
    )
    return {
        "活总数": int((row[0]["n"] if row else 0) or 0),
        "没干完": int((row[0]["open"] if row else 0) or 0),
        "最近跑的": [
            {"活": r["task"], "状态": r["status"], "结果": r["result"], "轮数": r["rounds"]}
            for r in rows("SELECT * FROM jobs ORDER BY ts_ms DESC LIMIT 8")
        ],
    }
