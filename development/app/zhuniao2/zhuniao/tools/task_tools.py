"""任务工具：她手上那些没干完的活。

1.0 的教训写在 tasks.py 的注释里——「状态越多越容易自欺」。
这里只暴露五个动作：开、看、走一步、收、算了。
"""

from __future__ import annotations

from typing import Any

from .. import db, execution, free_activity_runtime, tasks, task_scene, task_delivery, work_runs
from ..mirror_projection import write_scope
from ..textutil import truncate
from . import Param, TOOLS, register
from .observations import _page


@register(
    "start_task",
    "登记多步工作，self_continue=false 或主过程没有真实来信时仅登记。约好回传私聊文件时填 delivery_file，由原任务核验并发送。",
    [Param("goal", "string", "要干什么（一句话）", required=True),
     Param("next_step", "string", "下一步具体做什么", required=True),
     Param("self_continue", "bool", "没人催的时候要不要自己接着干", default=True),
     Param("delivery_file", "string", "回传原QQ私聊的工作区 files/ 下文件名，≤2MiB；不外发留空"),
     Param("delivery_contains", "string", "约定文件须包含的原文，可留空")],
    scope="任务",
)
def start_task(goal: str, next_step: str, self_continue: bool = True, *, where_key: str = "", who: str = "",
               delivery_file: str | None = None, delivery_contains: str = "") -> dict[str, Any]:
    with work_runs.CHAT_LOCK:
        return _start_task(goal, next_step, self_continue, delivery_file, delivery_contains)


def _start_task(goal, next_step, self_continue, delivery_file, delivery_contains):
    if type(goal) is not str or not goal.strip() or type(next_step) is not str or not next_step.strip() or type(self_continue) is not bool:
        return {"ok": False, "text": "目标和下一步须为非空文字，自续须为布尔值。"}
    ctx = execution.current()
    owned_run = work_runs.get(ctx.id) if ctx else None
    if self_continue and owned_run and owned_run["owner"] == ctx.actor:
        tasks.require_owned(owned_run["tid"], ctx)
        return {"ok": True, "text": "当前已归属任务，继续原任务即可。", "payload": owned_run}
    if ctx is None:
        return {"ok": False, "text": "缺少可信执行身份。"}
    message_id = ""
    if self_continue or delivery_file:
        try:
            ctx, message_id = execution.trusted_chat_owner()
        except PermissionError:
            if delivery_file or execution.job_owner(ctx) is None:
                raise
            # 队列只接受有出处的聊天或管理工作；本地任务可直接推进，不伪造来源。
            self_continue = False
    goal = task_scene.text(goal, "goal", required=True, limit=2000)
    next_step = task_scene.text(next_step, "next_step", required=True, limit=2000)
    if (delivery_file is None and task_delivery.needs_clarification(ctx, goal)) or (delivery_contains and not delivery_file):
        return {"ok": False, "text": "如约定文件回传，请填 delivery_file 文件名；无需交付则明确填空字符串。"}
    try:
        delivery = task_delivery.contract(ctx, message_id, delivery_file, delivery_contains) if delivery_file else None
    except ValueError as exc:
        return {"ok": False, "text": str(exc)}
    if delivery:
        old = task_delivery.registered(ctx, message_id, delivery_file)
    else:
        old = work_runs.matching_chat_request(ctx, message_id, goal, next_step) if self_continue else None
    if old:
        tasks.require_owned(old["tid"], ctx)
        return {"ok": True, "text": f"本条消息已登记任务 #{old['tid']}（{old['status']}），未重复排队。", "payload": old}
    if tasks.delegated(ctx) and (self_continue or delivery):
        return dict(ok=False, text="委派内仅可本地登记；不能另开完整权限的后台执行或交付。")
    with write_scope() as conn:
        res = tasks.create(goal, next_step=next_step, where_key=ctx.where_key, who=ctx.actor, self_continue=False, _batch=conn)
        if res.get("ok") and delivery:
            scene = task_scene.load(res["tid"], conn)
            scene["delivery"] = delivery
            task_scene.save(res["tid"], scene, conn)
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
    hint = f"；由原任务核验并回传 files/{delivery_file}" if delivery else ""
    return {"text": f"开了个活 #{res['tid']}：{truncate(str(goal), 40)}\n下一步：{next_step}；{'已排队自续' if res.get('queued') else '仅登记'}{hint}", "payload": res}


@register("revise_delivery", "原私聊委托人来信改要求：更新整份文件回传约定。",
          [Param("tid", "string", "任务编号", required=True), Param("goal", "string", "新目标", required=True),
           Param("delivery_file", "string", "文件名", required=True),
           Param("delivery_contains", "string", "文件须含原文，可留空")], scope="任务")
def revise_delivery(tid: str, goal: str, delivery_file: str, delivery_contains: str = ""):
    try:
        return task_delivery.revise(tid, delivery_file, delivery_contains, goal)
    except ValueError as exc:
        return dict(ok=False, text=str(exc))


@register(
    "my_tasks",
    "查看承接的任务和当前进度。",
    [Param("status", "string", "在干｜干完了｜算了（空=最近全部）"),
     Param("limit", "int", "看几个", default=10)],
    scope="任务",
)
def my_tasks(status: str = "", limit: int = 10) -> dict[str, Any]:
    ctx = execution.current()
    if ctx is None:
        raise PermissionError("缺少任务查阅身份。")
    out = tasks.listing(status=status, limit=int(limit or 10), context=ctx)
    if not out:
        return "手头没有活。"
    lines = []
    for t in out:
        lines.append(f"[{t['tid']}] {t['status']}｜{truncate(str(t['goal']), 40)}｜来源：{t['who']} / {t['where_key']}｜下一步：{truncate(str(t['next_step']), 30)}（{t['步骤数']} 步）")
    return "\n".join(lines)


def _source_run(conn, run_id, actor, where):
    """只认执行来源绑定的工作，普通查阅没有工作记录。"""
    row = conn.execute("SELECT value FROM meta WHERE key=?", (work_runs.KEY_PREFIX + run_id,)).fetchone()
    if row is None:
        return None
    run = next(iter(work_runs._decode([dict(row)])), None)
    if (not run or run["id"] != run_id or run["owner"] != actor
            or run.get("source_where", run["session_id"]) != where
            or (run.get("origin") and run["session_id"] != "task:" + run["tid"])):
        raise ValueError("工作与当前执行来源不符。")
    return run


def _basic_progress(task, conn):
    """显式跨来源查阅仍可看到原任务摘要；不附加新的现场记录、文件或原始工具材料。"""
    lines = [f"活：{task['goal']}", f"状态：{task['status']}；委托人：{task['who'] or '自己'}",
             f"下一步：{task['next_step'] or '（没写）'}"]
    steps = conn.execute("SELECT n,tool,ok,result FROM task_steps WHERE tid=? ORDER BY n DESC,id DESC LIMIT 8",
                         (task["tid"],)).fetchall()
    for step in reversed(steps):
        text = truncate(step["result"], 80) if step["tool"] in ("note", "user_supplement") else ""
        lines.append(f"{step['n']}. {step['tool']}{'' if step['ok'] else '（失败）'} {text}".rstrip())
    if task["status"] == tasks.DONE:
        lines.append(f"结果：{task['result']}")
    elif task["status"] == tasks.GIVE_UP:
        lines.append(f"结束原因：{task['fail_reason']}")
    return "\n".join(lines)


def _progress_detail(task, conn):
    scene, run, package, _ = task_scene.brief_sources(task, conn, run_id="")
    tid = task["tid"]
    checkpoint = {**scene["checkpoint"], "next_step": scene["checkpoint"]["next_step"] or task["next_step"]}
    detail = dict(tid=tid, status=task["status"], checkpoint=checkpoint,
                  verification=scene["verification"], wait=scene["wait"], steps=[])
    if delivery := scene.get("delivery"):
        detail["revision"] = delivery["revision"]
        if package:
            detail["打包时ZIP成员字节一致"] = dict(package)
        if task_delivery._matches(tid, delivery, run):
            receipt = delivery["receipt"]
            detail["receipt"] = {k: receipt[k] for k in ("action_id", "status", "sha256", "run_id")}
    # 旧工具结果可能是文件或观察原文。只有任务自身的进展、补充和提交记录可展开。
    for row in conn.execute("SELECT n,tool,ts_ms,ok,result FROM task_steps WHERE tid=? ORDER BY n,id", (tid,)):
        step = {k: row[k] for k in ("n", "tool", "ts_ms", "ok")}
        if row["tool"] in ("note", "verify_task", "manual_reconcile", "delivery_review", "user_supplement"):
            # tasks.add_step 最多保留 800 字；当前检查点和核验全文另见现场字段。
            key = "存档摘要" if len(row["result"]) >= 799 else "result"
            step[key] = row["result"]
        detail["steps"].append(step)
    return detail


@register(
    "task_progress",
    "查任务简报；detail=true 分页看步骤、检查点和核验证据。",
    [Param("tid", "string", "任务编号", required=True),
     Param("detail", "bool", "展开经过", default=False),
     Param("offset", "int", "续读位置"),
     Param("page_version", "string", "续读时填上页返回的版本")],
    scope="任务",
)
def task_progress(tid: str, detail: bool = False, offset: int = 0, page_version: str = "") -> dict[str, Any] | str:
    ctx = execution.current()
    if not ctx or not ctx.permits(PROGRESS_SPEC):
        return dict(ok=False, text="缺少任务查阅权限。")
    if (type(detail) is not bool or type(offset) is not int or offset < 0
            or not isinstance(page_version, str) or (not detail and (offset or page_version))):
        return dict(ok=False, text="展开经过请填 detail=true，offset 用非负整数，page_version 用上页版本。")
    try:
        with db.ro() as conn:
            conn.execute("BEGIN")
            task = conn.execute("SELECT * FROM tasks WHERE tid=?", (tid,)).fetchone()
            if not task:
                raise ValueError("没有这个活。")
            access = tasks.principal_access(task, ctx, conn)
            if access is False:
                raise ValueError("没有这个活。")
            where = ctx.where_key
            if not where and ctx.approval_source == "management:explicit-tool-action":
                where = "management:tasks"
            can_read = access is True or (task["who"] == ctx.actor and task["where_key"] == where)
            run = None
            if can_read or (task["who"] == ctx.actor and where == "management:tasks"):
                try:
                    run = _source_run(conn, ctx.id, ctx.actor, where)
                    root_id = ctx.delegation_root_id or ctx.parent_id
                    if not run and root_id:
                        run = _source_run(conn, root_id, ctx.actor, where)
                except ValueError:
                    if not can_read and not detail:
                        return _basic_progress(task, conn)
                    raise
            # 管理明确续办的历史任务沿用原记录；原私聊文件约定不随之接管。
            if not can_read and not (run and run.get("origin") == "management" and run["tid"] == tid
                                     and not task_scene.load(tid, conn).get("delivery")):
                if not detail:
                    return _basic_progress(task, conn)
                raise ValueError("请从原任务来源查阅。")
            if run and run["tid"] != tid:
                if not detail:
                    return _basic_progress(task, conn)
                raise ValueError("当前工作对应另一任务。")
            if detail:
                return _page("detail=true", _progress_detail(task, conn), {"tid": tid}, offset, page_version)
            if (run and run["id"] == ctx.id and run["status"] == "running"
                    and run.get("origin") in ("chat", "management")):
                return "本轮已附当前任务简报。查步骤和证据请用 detail=true。"
        return tasks.brief(tid)
    except ValueError as exc:
        return dict(ok=False, text=str(exc))


PROGRESS_SPEC = TOOLS["task_progress"]


@register(
    "advance_task",
    "记录任务进展和下一步；不代替实际执行。",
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
    "按原委托核验完成后，写明结果并结单。",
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


def _desktop_owner_can_cancel() -> bool:
    from .. import persona, private_chat
    from . import TOOLS

    try:
        ctx, _ = execution.trusted_chat_owner()
    except PermissionError:
        return False
    return (ctx.where_key == private_chat.WHERE and ctx.actor == persona.master_uid()
            and ctx.depth == 0 and not ctx.parent_id and ctx.memory_scope == "session"
            and ctx.permits(TOOLS["give_up_task"]) and work_runs.get(ctx.id) is None
            and private_chat.local_turn_active(ctx.where_key))


@register(
    "give_up_task",
    "取消任务并说明原因。主人在桌面私密对话中也可取消他人发起的任务。",
    [Param("tid", "string", "活编号", required=True),
     Param("reason", "string", "为什么不干了", required=True)],
    scope="任务",
)
def give_up_task(tid: str, reason: str) -> dict[str, Any] | str:
    tid = str(tid)
    if not _desktop_owner_can_cancel():
        tasks.require_owned(tid)
    try:
        res = task_scene.control(tid, "cancel", note=str(reason))
    except ValueError as exc:
        return {"ok": False, "text": str(exc)}
    stopping = (res["run"] or {}).get("status") == "stopping"
    return f"#{tid} {'已取消，执行正在停止' if stopping else '算了'}：{truncate(str(reason), 60)}"


@register(
    "resume_task",
    "明确续办时排回工作队列；等补充时用原私聊的新来信作为补充。",
    [Param("tid", "string", "活编号", required=True)],
    scope="任务",
)
def resume_task(tid: str) -> dict[str, Any]:
    task = tasks.require_owned(str(tid))
    ctx = execution.current()
    run = task_scene.latest_run(str(tid))
    scene = task_scene.load(tid)
    owned_run = work_runs.get(ctx.id)
    if run and run["status"] == "running" and owned_run and owned_run["id"] == run["id"]:
        tasks.set_self_continue(tid, True)
        return {"ok": True, "text": "当前任务继续执行"}
    wait = scene.get("wait") or {}
    delivery = scene.get("delivery")
    supplement = delivery and wait.get("kind") == "message" and wait.get("status") == "waiting"
    if tasks.delegated(ctx):
        return dict(ok=False, text="委派不能另开或恢复后台执行。")
    with db.ro() as conn:
        own_main = execution.job_owner(ctx) is not None and tasks.principal_access(task, ctx, conn)
    if not run or supplement or not own_main:
        ctx, message_id = execution.trusted_chat_owner()
        if (task["who"], task["where_key"]) != (ctx.actor, ctx.where_key):
            return dict(ok=False, text="新建执行或补充材料须有原来源的真实来信。")
        if delivery:
            task_delivery.check_source(task, delivery, ctx)
    if run is None:
        if task["status"] != tasks.OPEN:
            return {"ok": False, "text": "任务已结束"}
        run = work_runs.enqueue_chat(tid, ctx, scene.get("source_message_id") or message_id)
    if supplement:
        from .. import message_provenance
        if not message_id or message_id in (run["message_id"], delivery["message_id"], delivery.get("original_message_id")):
            return dict(ok=False, text="等待原私聊的新补充。")
        return task_scene.control(tid, "resume", note=message_provenance.current.get().payload[2],
                                  expected_run_id=run["id"], expected_delivery_revision=delivery["revision"])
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
