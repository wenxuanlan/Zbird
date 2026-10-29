"""任务工具：她手上那些没干完的活。

1.0 的教训写在 tasks.py 的注释里——「状态越多越容易自欺」。
这里只暴露五个动作：开、看、走一步、收、算了。
"""

from __future__ import annotations

from typing import Any

from .. import execution, free_activity_runtime, tasks, task_scene, work_runs
from ..textutil import truncate
from . import Param, register


@register(
    "start_task",
    "登记多步任务；只有主人本轮真实交办可开启后台自续，false仅登记。",
    [Param("goal", "string", "要干什么（一句话）", required=True),
     Param("next_step", "string", "下一步具体做什么", required=True),
     Param("self_continue", "bool", "没人催的时候要不要自己接着干", default=True)],
    scope="任务",
)
def start_task(goal: str, next_step: str, self_continue: bool = True, *, where_key: str = "", who: str = "") -> dict[str, Any]:
    with work_runs.CHAT_LOCK:
        return _start_task(goal, next_step, self_continue)


def _start_task(goal, next_step, self_continue):
    if type(goal) is not str or not goal.strip() or type(next_step) is not str or not next_step.strip() or type(self_continue) is not bool:
        return {"ok": False, "text": "目标和下一步须为非空文字，自续须为布尔值。"}
    ctx = execution.current()
    owned_run = work_runs.get(ctx.id) if ctx else None
    if self_continue and owned_run and owned_run["owner"] == ctx.actor:
        tasks.require_owned(owned_run["tid"], ctx)
        return {"ok": True, "text": "当前已归属任务，继续原任务即可。", "payload": owned_run}
    ctx, message_id = execution.trusted_chat_owner() if self_continue else (ctx, "")
    if ctx is None:
        return {"ok": False, "text": "缺少可信执行身份。"}
    goal = task_scene.text(goal, "goal", required=True, limit=2000)
    next_step = task_scene.text(next_step, "next_step", required=True, limit=2000)
    if self_continue:
        old = work_runs.matching_chat_request(ctx, message_id, goal, next_step)
        if old:
            return {"ok": True, "text": f"本条消息已登记任务 #{old['tid']}（{old['status']}），未重复排队。", "payload": old}
    res = tasks.create(goal, next_step=next_step, where_key=ctx.where_key, who=ctx.actor, self_continue=self_continue)
    if res.get("ok") and self_continue:
        try:
            run = work_runs.enqueue_chat(res["tid"], ctx, message_id, request_goal=goal, request_step=next_step)
        except execution.BudgetExceeded:
            raise
        except Exception:
            tasks.set_self_continue(res["tid"], False)
            return {"ok": False, "text": f"任务 #{res['tid']} 已登记但未排队，自续已关闭。", "payload": res}
        free_activity_runtime.wake()
        res["run_id"] = run["id"]
        res["queued"] = True
    if not res.get("ok"):
        hand = "；".join(f"{t['目标']}({t['tid']})" for t in res.get("手头", []))
        return {"ok": False, "text": f"手头的活还没完：{hand}。先干完，或者「算了」掉一个再开。", "payload": res}
    return {"text": f"开了个活 #{res['tid']}：{truncate(str(goal), 40)}\n下一步：{next_step}；{'已排队自续' if res.get('queued') else '仅登记'}", "payload": res}


@register(
    "my_tasks",
    "看看自己手上有哪些活、卡在哪一步。",
    [Param("status", "string", "在干｜干完了｜算了（空=最近全部）"),
     Param("limit", "int", "看几个", default=10)],
    scope="任务",
)
def my_tasks(status: str = "", limit: int = 10) -> dict[str, Any]:
    out = tasks.listing(status=status, limit=int(limit or 10))
    if not out:
        return "手头没有活。"
    lines = []
    for t in out:
        lines.append(f"[{t['tid']}] {t['status']}｜{truncate(str(t['goal']), 40)}｜来源：{t['who']} / {t['where_key']}｜下一步：{truncate(str(t['next_step']), 30)}（{t['步骤数']} 步）")
    return "\n".join(lines)


@register(
    "task_progress",
    "看某一个活的详细经过。",
    [Param("tid", "string", "活编号，复制任务列表中的tid", required=True)],
    scope="任务",
)
def task_progress(tid: str) -> dict[str, Any]:
    return tasks.brief(str(tid))


@register(
    "advance_task",
    "往前走一步：更新下一步、记一句进展。",
    [Param("tid", "string", "活编号", required=True),
     Param("next_step", "string", "新的下一步"),
     Param("note", "string", "这一步干了什么"),
     Param("self_continue", "bool", "是否继续；false表示等待主人明确续办")],
    scope="任务",
)
def advance_task(tid: str, next_step: str = "", note: str = "", self_continue: bool | None = None) -> dict[str, Any]:
    tasks.require_owned(str(tid))
    if self_continue is not None:
        if type(self_continue) is not bool:
            return {"ok": False, "text": "self_continue 必须是布尔值。"}
        if self_continue:
            return {"ok": False, "text": "恢复自续请由主人明确调用 resume_task。"}
        tasks.set_self_continue(str(tid), False)
    res = task_scene.checkpoint(str(tid), next_step=next_step, note=note)
    if not res.get("ok"):
        return {"ok": False, "text": res.get("为什么", "没找到这个活。"), "payload": res}
    return f"记下了。#{tid} 下一步：{next_step or '（还是原来那个）'}"


@register(
    "finish_task",
    "活干完了，收尾。要写清楚结果。",
    [Param("tid", "string", "活编号", required=True),
     Param("result", "string", "结果是什么", required=True)],
    scope="任务",
)
def finish_task(tid: str, result: str) -> dict[str, Any]:
    tasks.require_owned(str(tid))
    if not isinstance(result, str) or not result.strip():
        return {"ok": False, "text": "结果不能为空；请先 verify_task 提交最新证据。"}
    res = tasks.finish(str(tid), result, _verified=True)
    if not res.get("ok"):
        return {"ok": False, "text": res.get("为什么", "没找到这个活。"), "payload": res}
    return {"text": f"#{tid} 收了：{truncate(str(result), 60)}", "payload": res}


@register(
    "give_up_task",
    "这个活不干了（说说为什么），别让它一直挂着。",
    [Param("tid", "string", "活编号", required=True),
     Param("reason", "string", "为什么不干了", required=True)],
    scope="任务",
)
def give_up_task(tid: str, reason: str) -> dict[str, Any]:
    tasks.require_owned(str(tid))
    res = tasks.give_up(str(tid), str(reason))
    if not res.get("ok"):
        return {"ok": False, "text": res.get("为什么", "没找到这个活。"), "payload": res}
    run = work_runs.by_tid(str(tid))
    if run:
        work_runs.stop(run["id"])
        free_activity_runtime.wake()
    return f"#{tid} 算了：{truncate(str(reason), 60)}"


@register(
    "resume_task",
    "接着干：主人明确续办后排回现有工作队列；不会同步再跑一个模型。",
    [Param("tid", "string", "活编号", required=True)],
    scope="任务",
)
def resume_task(tid: str) -> dict[str, Any]:
    task = tasks.require_owned(str(tid))
    ctx = execution.current()
    run = task_scene.latest_run(str(tid))
    owned_run = work_runs.get(ctx.id)
    if not owned_run or owned_run["tid"] != tid or owned_run["owner"] != ctx.actor:
        ctx, message_id = execution.trusted_chat_owner()
    else:
        message_id = ""
    if run is None:
        if task["status"] != tasks.OPEN:
            return {"ok": False, "text": "任务已结束"}
        run = work_runs.enqueue_chat(tid, ctx, message_id)
    if run["status"] == "running" and owned_run and owned_run["id"] == run["id"]:
        tasks.set_self_continue(tid, True)
        return {"ok": True, "text": "当前任务继续执行"}
    return task_scene.control(tid, "resume")


@register("checkpoint_task", "持久记录下一步、进展和阻塞原因；更新后须重新核验。", [Param("tid", "string", "任务编号", required=True), Param("next_step", "string", "下一步", required=True), Param("note", "string", "进展", default=""), Param("blocked_reason", "string", "阻塞原因", default="")], scope="任务")
def checkpoint_task(tid: str, next_step: str, note: str = "", blocked_reason: str = ""):
    tasks.require_owned(tid)
    return task_scene.checkpoint(tid, next_step, note, blocked_reason)


@register("verify_task", "提交模型核验证据（非独立机器验证）；verified/failed/unknown。", [Param("tid", "string", "任务编号", required=True), Param("status", "string", "verified/failed/unknown", required=True), Param("evidence", "string", "可核查证据", required=True)], scope="任务")
def verify_task(tid: str, status: str, evidence: str):
    tasks.require_owned(tid)
    return task_scene.verify(tid, status, evidence)


@register("wait_task", "等待现有时钟检查条件，停止模型忙轮询；time为带时区ISO时间，file为受控路径，job为作业号，message为补充提示。", [Param("tid", "string", "任务编号", required=True), Param("kind", "string", "time/file/job/message", required=True), Param("value", "string", "条件值", required=True)], scope="任务")
def wait_task(tid: str, kind: str, value: str):
    tasks.require_owned(tid)
    return task_scene.wait(tid, kind, value)
