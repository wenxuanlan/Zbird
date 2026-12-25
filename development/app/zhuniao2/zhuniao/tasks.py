"""竹鸟2.0 任务系统：她手上没干完的活。

对齐 db.py 的 tasks / task_steps 表，字段沿用 1.0 的语义（1.0 是 JSON 数组，2.0 进 SQLite）：
    目标 goal / 下一步 next_step / where / 谁 / 开了 created_ms / 动了 updated_ms
    状态 status（在干｜干完了｜算了）/ 自己接着干 self_continue / 续了几次 resumes / 步数 steps

「卡住」不是状态，是由「搁了多久 + 续了几次」算出来的（1.0 的经验：状态越多越容易自欺）。

镜像到 data/mirror/tasks.jsonl，格式与 1.0 的 tasks.json 元素一致（中文键），
这样老脚本、老面板还能读。
"""

from __future__ import annotations

import json
import re
import uuid
from typing import Any, Sequence

from .config import get_config
from .mirror_projection import projected
from .db import _write_scope
from .db import mirror, one, rows, run, scalar, today_key, tx
from .textutil import now_ms, ts_text, truncate

OPEN = "在干"
DONE = "干完了"
GIVE_UP = "算了"
SKIP = "跳过"

STATUSES = (OPEN, DONE, GIVE_UP, SKIP)

# 库中只存随机关联号。重启后无法核验原主体，不按发言者重新认领。
_PRINCIPAL_PREFIX = "task_principal:"
_DELEGATION_NAMESPACE = uuid.uuid4()


def delegated(context):
    return bool(context and (context.depth or context.parent_id or context.delegation_root_id))


def _label(context, *, register=False):
    from . import execution
    if delegated(context):
        # 只认直接执行编号，不认同一父级或根委派；换进程即失效，无需长留每个子上下文。
        return uuid.uuid5(_DELEGATION_NAMESPACE, context.id).hex
    return execution.principal_label(context, register=register)


def principal_access(task, context, conn):
    """None 仅表示旧记录；新任务只认原主过程或准确绑定的在跑工作。"""
    from . import execution, task_scene
    row = conn.execute("SELECT value FROM meta WHERE key=?", (_PRINCIPAL_PREFIX + task["tid"],)).fetchone()
    if row is None:
        return None
    label = _label(context)
    if label is not None and label == row["value"]:
        return True
    if context is None or execution.job_owner(context) is not None:
        return False
    run_id = context.delegation_root_id or context.parent_id or context.id
    if not run_id:
        return False
    try:
        run = task_scene._brief_run(task, task_scene.load(task["tid"], conn), conn, run_id)
    except ValueError:
        return False
    return (run["origin"] == "chat" and context.actor == run["owner"]
            and context.where_key == run["source_where"])


# 允许迁移（不新增状态）：
# finish: OPEN/GIVE_UP/SKIP -> DONE；DONE -> DONE 可补写结果，不重复计数。
# give_up: OPEN/SKIP -> GIVE_UP；GIVE_UP -> GIVE_UP 可补写原因；DONE 不得降级。
# sweep: 仅仍为 OPEN 且 updated_ms 未变的过期候选 -> GIVE_UP。


def _new_tid() -> str:
    return f"t{uuid.uuid4().hex}"


# --------------------------------------------------------------------------
# 开 / 看
# --------------------------------------------------------------------------


@projected
def create(
    goal: str,
    *,
    next_step: str = "",
    where_key: str = "",
    who: str = "",
    self_continue: bool = False,
    priority: int = 0,
    engine: str = "self",
    allow_over: bool = False,
    _batch=None,
) -> dict[str, Any]:
    """开一个活；任务数量不设业务上限。"""

    from . import execution, task_scene
    label = _label(execution.current(), register=True)
    with _write_scope(_batch) as conn:
        tid = _new_tid()
        ts = now_ms()
        conn.execute(
            "INSERT INTO tasks(tid, goal, next_step, where_key, who, created_ms, updated_ms, status, "
            "self_continue, resumes, steps, priority, engine) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                tid, goal, next_step, where_key, who,
                ts, ts, OPEN, 1 if self_continue else 0, 0, 0, int(priority), engine,
            ),
        )
        if label is not None:
            conn.execute("INSERT INTO meta(key,value,updated_ms) VALUES(?,?,?)",
                         (_PRINCIPAL_PREFIX + tid, label, ts))
            try:
                source, mid = execution.trusted_chat_owner()
            except PermissionError:
                pass  # 自主工作没有原始来信，不据地址补造。
            else:
                if (source.actor, source.where_key) == (who, where_key):
                    task_scene.save(tid, {"source_message_id": mid}, conn)
    _mirror_task(tid, _batch)
    return {"ok": True, "tid": tid, "目标": goal, "状态": OPEN, "下一步": next_step}


@projected
def delegate(goal: str, jid: str, *, tid: str = "", where_key: str = "", who: str = "", _batch=None) -> dict[str, Any]:
    """登记或复用当前委托人的任务；后台分身结束后仍由主代理核验目标。"""
    if tid:
        from . import execution
        task = _batch.execute("SELECT * FROM tasks WHERE tid=?", (tid,)).fetchone()
        access = principal_access(task, execution.current(), _batch) if task else False
        if access is None:
            access = task["where_key"] == where_key and task["who"] == who
        if not access or task["status"] != OPEN:
            return {"ok": False, "为什么": "任务不存在、已结束或不属于当前委托人/会话"}
        if str(task["engine"]).startswith("subagent:"):
            job = _batch.execute("SELECT status FROM jobs WHERE jid=?", (task["engine"].split(":", 1)[1],)).fetchone()
            if job is None or job["status"] == OPEN:
                return {"ok": False, "为什么": "任务已有分身执行或回执未确认，勿重复委派"}
    else:
        created = create(goal, where_key=where_key, who=who, self_continue=False, _batch=_batch)
        if not created.get("ok"):
            return created
        tid = created["tid"]
    ts = now_ms()
    _batch.execute(
        "INSERT INTO jobs (jid, ts_ms, updated_ms, task, where_key, status, engine, rounds) VALUES (?,?,?,?,?,?,?,0)",
        (jid, ts, ts, truncate(goal, 200), where_key, OPEN, "subagent"),
    )
    _batch.execute("UPDATE tasks SET engine=?, self_continue=0 WHERE tid=?", (f"subagent:{jid}", tid))
    advance(tid, next_step=f"等待后台分身 {jid} 的回执，再核验原始目标", _batch=_batch)
    return {"ok": True, "tid": tid}


@projected
def close_delegate(jid: str, status: str, result: str, rounds: int, seconds: float, *, _batch=None) -> None:
    linked = _batch.execute("SELECT tid FROM tasks WHERE engine=? AND status=?", (f"subagent:{jid}", OPEN)).fetchone()
    if linked:
        advance(linked["tid"], next_step="核验分身结论与原始目标；执行类需求等待授权能力" if status == DONE else "分身未完成，核实原因后再决定是否委派",
                note=f"分身 {jid} {status}：{truncate(result, 600)}", _batch=_batch)
    _batch.execute(
        "UPDATE jobs SET status=?, result=?, rounds=?, seconds=?, updated_ms=? WHERE jid=?",
        (status, truncate(result, 2000), rounds, seconds, now_ms(), jid),
    )


def get(tid: str) -> dict[str, Any] | None:
    t = one("SELECT * FROM tasks WHERE tid=?", (tid,))
    if t:
        t["步骤"] = steps_of(tid)
    return t


def require_owned(tid: str, context=None) -> dict[str, Any]:
    from . import db, execution, task_scene, work_runs
    context = context or execution.current()
    task = get(tid)
    if context is None or not task:
        raise PermissionError("任务不存在或不属于当前执行身份")
    with db.ro() as conn:
        access = principal_access(task, context, conn)
    if access is False or (access is None and task["who"] != context.actor):
        raise PermissionError("任务不存在或不属于当前执行身份")
    if access is None and context.where_key != task["where_key"] and task_scene.load(tid).get("delivery"):
        raise PermissionError("请回到约定的原私聊办理")
    run = work_runs.get(context.id)
    if run and run.get("tid") != tid:
        raise PermissionError("当前工作回合不能改动其他任务")
    return task


def open_tasks() -> list[dict[str, Any]]:
    return rows("SELECT * FROM tasks WHERE status=? ORDER BY priority DESC, updated_ms DESC", (OPEN,))


def listing(*, status: str = "", limit: int = 50, context=None) -> list[dict[str, Any]]:
    from . import db, execution, work_runs
    sql = "SELECT t.* FROM tasks t"
    args = []
    if context is not None:
        # 在 LIMIT 前过滤，不能让别人的新任务挤掉本主过程的工作。
        label = _label(context)
        worker_tid = ""
        if execution.job_owner(context) is None:
            run = work_runs.get(context.delegation_root_id or context.parent_id or context.id)
            if run:
                with db.ro() as conn:
                    task = conn.execute("SELECT * FROM tasks WHERE tid=?", (run["tid"],)).fetchone()
                    if task and principal_access(task, context, conn):
                        worker_tid = task["tid"]
        sql += " LEFT JOIN meta p ON p.key=? || t.tid WHERE (p.key IS NULL OR p.value=? OR t.tid=?)"
        args.extend((_PRINCIPAL_PREFIX, label, worker_tid))
    else:
        sql += " WHERE 1"
    if status:
        sql += " AND t.status=?"
        args.append(status)
    out = rows(sql + " ORDER BY t.updated_ms DESC LIMIT ?", (*args, int(limit)))
    for t in out:
        t["步骤数"] = int(scalar("SELECT COUNT(*) FROM task_steps WHERE tid=?", (t["tid"],), default=0) or 0)
    return out


def steps_of(tid: str, *, limit: int = 50) -> list[dict[str, Any]]:
    return rows("SELECT * FROM task_steps WHERE tid=? ORDER BY n ASC LIMIT ?", (tid, int(limit)))


def recent_steps(tid: str, *, limit: int = 50) -> list[dict[str, Any]]:
    """最近 N 步，仍按执行顺序展示；不改变 steps_of 的旧语义。"""
    latest = rows(
        "SELECT * FROM task_steps WHERE tid=? ORDER BY n DESC, id DESC LIMIT ?",
        (tid, max(0, int(limit))),
    )
    return list(reversed(latest))


def all_steps(tid: str) -> list[dict[str, Any]]:
    """分页读完步骤，保留导出所需的列表与字段格式，不设总条数上限。"""
    out: list[dict[str, Any]] = []
    page_size = 500
    while True:
        page = rows(
            "SELECT * FROM task_steps WHERE tid=? ORDER BY n ASC, id ASC LIMIT ? OFFSET ?",
            (tid, page_size, len(out)),
        )
        out.extend(page)
        if len(page) < page_size:
            return out


def open_count() -> int:
    return int(scalar("SELECT COUNT(*) FROM tasks WHERE status=?", (OPEN,), default=0) or 0)


def can_open() -> tuple[bool, str]:
    return True, ""


# --------------------------------------------------------------------------
# 走一步 / 收尾
# --------------------------------------------------------------------------


@projected
def add_step(tid: str, tool: str, args: Any = "", result: str = "", *, ok: bool = True, _batch=None) -> int:
    """框架自动记一步（不是模型自己调的）。"""

    with _write_scope(_batch) as conn:
        if not conn.execute("SELECT id FROM tasks WHERE tid=?", (tid,)).fetchone():
            return 0
        n = int(conn.execute("SELECT COALESCE(MAX(n),0) FROM task_steps WHERE tid=?", (tid,)).fetchone()[0] or 0) + 1
        ts = now_ms()
        if not isinstance(args, str):
            try:
                args = json.dumps(args, ensure_ascii=False)
            except (TypeError, ValueError):
                args = str(args)
        conn.execute(
            "INSERT INTO task_steps(tid, n, tool, args, result, ts, ts_ms, ok) VALUES(?,?,?,?,?,?,?,?)",
            (tid, n, tool, truncate(args, 800, ""), truncate(result, 800, ""), ts_text(ts), ts, 1 if ok else 0),
        )
        conn.execute(
            "UPDATE tasks SET steps=?, updated_ms=? WHERE tid=?",
            (n, ts, tid),
        )
    _mirror_task(tid, _batch)
    return n


@projected
def advance(tid: str, *, next_step: str = "", note: str = "", who: str = "", _batch=None) -> dict[str, Any]:
    """往前走一步：更新「下一步」，刷新「动了」时间。"""

    if not _batch.execute("SELECT id FROM tasks WHERE tid=?", (tid,)).fetchone():
        return {"ok": False, "为什么": "没有这个活"}
    from . import task_scene
    scene = task_scene.load(tid, _batch)
    scene["checkpoint"]["next_step"] = next_step or scene["checkpoint"]["next_step"]
    if note:
        scene["checkpoint"]["note"] = note
    scene["verification"] = dict(status="unknown", evidence="进度已更新，需重新核验", updated_ms=now_ms())
    task_scene.save(tid, scene, _batch)
    ts = now_ms()
    if next_step:
        _batch.execute("UPDATE tasks SET next_step=?, updated_ms=? WHERE tid=?", (next_step, ts, tid))
    else:
        _batch.execute("UPDATE tasks SET updated_ms=? WHERE tid=?", (ts, tid))
    if note:
        add_step(tid, "note", "", note, _batch=_batch)
    _mirror_task(tid, _batch)
    return {"ok": True, "tid": tid, "下一步": next_step}


@projected
def finish(tid: str, result: str = "", *, _verified: bool = False, _batch=None) -> dict[str, Any]:
    with _write_scope(_batch) as conn:
        task = conn.execute("SELECT status FROM tasks WHERE tid=?", (tid,)).fetchone()
        if not task:
            return {"ok": False, "为什么": "没有这个活"}
        if task["status"] not in STATUSES:
            return {"ok": False, "为什么": f"这个活状态是「{task['status']}」，不能完成"}
        from . import task_scene
        scene = task_scene.load(tid, conn)
        if scene.get("delivery"):
            from . import task_delivery
            if task["status"] != OPEN:
                return {"ok": False, "为什么": "该交付任务已结束，保留原结论。"}
            if not task_delivery.fulfilled(tid, scene["delivery"]):
                return {"ok": False, "为什么": "约定文件尚无匹配的提交确认，保留任务待交付或核对。"}
        if _verified:
            from . import work_runs
            active = task_scene.latest_run(tid)
            if task["status"] != OPEN or active and active["status"] not in ("queued", "running"):
                return {"ok": False, "为什么": "任务已停止、等待或结束，不能完成"}
            verification = scene["verification"]
            if not isinstance(result, str) or not result.strip() or verification["status"] != "verified" or not verification["evidence"].strip():
                return {"ok": False, "为什么": "完成须有非空结果和最新 verified 证据，请先调用 verify_task"}
        else:
            scene["verification"] = dict(status="unknown", evidence="人工完成，未核验", updated_ms=now_ms())
            task_scene.save(tid, scene, conn)
        ts = now_ms()
        stored = truncate(result, 800, "")
        changed = conn.execute(
            "UPDATE tasks SET status=?, result=?, updated_ms=?, done_ms=? WHERE tid=? AND status<>?",
            (DONE, stored, ts, ts, tid, DONE),
        ).rowcount
        if changed:
            d = today_key()
            conn.execute("INSERT INTO stats_daily(date) VALUES(?) ON CONFLICT(date) DO NOTHING", (d,))
            conn.execute("UPDATE stats_daily SET tasks_done=tasks_done+1 WHERE date=?", (d,))
        else:
            # 已完成仍允许覆盖结果和时间，但不重复计数。
            conn.execute(
                "UPDATE tasks SET result=?, updated_ms=?, done_ms=? WHERE tid=? AND status=?",
                (stored, ts, ts, tid, DONE),
            )
    _mirror_task(tid, _batch)
    return {"ok": True, "tid": tid, "状态": DONE, "结果": result}


@projected
def give_up(tid: str, reason: str = "", *, _batch=None) -> dict[str, Any]:
    with _write_scope(_batch) as conn:
        task = conn.execute("SELECT status FROM tasks WHERE tid=?", (tid,)).fetchone()
        if not task:
            return {"ok": False, "为什么": "没有这个活"}
        if task["status"] not in (OPEN, GIVE_UP, SKIP):
            return {"ok": False, "为什么": f"这个活状态是「{task['status']}」，不能算了"}
        ts = now_ms()
        conn.execute(
            "UPDATE tasks SET status=?, fail_reason=?, updated_ms=?, done_ms=? WHERE tid=? AND status=?",
            (GIVE_UP, truncate(reason, 500, ""), ts, ts, tid, task["status"]),
        )
    _mirror_task(tid, _batch)
    return {"ok": True, "tid": tid, "状态": GIVE_UP, "为什么算了": reason}


@projected
def set_self_continue(tid: str, flag: bool = True, *, _batch=None) -> None:
    _batch.execute("UPDATE tasks SET self_continue=? WHERE tid=?", (1 if flag else 0, tid))
    _mirror_task(tid, _batch)


@projected
def bump_resume(tid: str, *, _batch=None) -> int:
    """被署理自动推了一轮。"""

    with _write_scope(_batch) as conn:
        row = conn.execute("SELECT resumes FROM tasks WHERE tid=?", (tid,)).fetchone()
        n = int((row[0] if row else 0) or 0) + 1
        conn.execute("UPDATE tasks SET resumes=?, updated_ms=? WHERE tid=?", (n, now_ms(), tid))
    _mirror_task(tid, _batch)
    return n


# --------------------------------------------------------------------------
# 谁该被推一把
# --------------------------------------------------------------------------


def stalled(*, min_idle_min: int = 20, max_resumes: int = 3, limit: int = 5) -> list[dict[str, Any]]:
    """该接着干的活：自己接着干 && 续的次数没满 && 搁得够久。"""

    cutoff = now_ms() - max(1, min_idle_min) * 60_000
    out = rows(
        "SELECT * FROM tasks WHERE status=? AND self_continue=1 AND resumes<? AND updated_ms<=? "
        "ORDER BY priority DESC, updated_ms ASC LIMIT ?",
        (OPEN, int(max_resumes), cutoff, int(limit)),
    )
    for t in out:
        t["搁了分钟"] = int((now_ms() - int(t["updated_ms"])) / 60_000)
    return out


def aging(*, days: int = 7, limit: int = 20) -> list[dict[str, Any]]:
    """挂太久的活（要她给个交代，别一直吊着）。"""

    cutoff = now_ms() - max(1, days) * 86_400_000
    return rows(
        "SELECT * FROM tasks WHERE status=? AND updated_ms<=? ORDER BY updated_ms ASC LIMIT ?",
        (OPEN, cutoff, int(limit)),
    )


@projected
def sweep(days: int = 30, *, _batch=None) -> dict[str, int]:
    """把挂了很久又没动静的活标成「算了」，别让它烂在账上。"""

    stuck = aging(days=days, limit=200)
    closed = 0
    for t in stuck:
        from . import task_scene
        if task_scene.latest_run(t["tid"]):
            continue  # Managed tasks remain until explicit completion/cancellation.
        with _write_scope(_batch) as conn:
            changed = conn.execute(
                "UPDATE tasks SET status=?, fail_reason=?, done_ms=? "
                "WHERE tid=? AND status=? AND updated_ms=?",
                (GIVE_UP, f"挂了 {days} 天没动静，自己收了", now_ms(), t["tid"], OPEN, t["updated_ms"]),
            ).rowcount
        if changed:
            closed += changed
            _mirror_task(str(t["tid"]), _batch)
    return {"收了": closed, "清理": 0}


# --------------------------------------------------------------------------
# 汇报 / 镜像
# --------------------------------------------------------------------------


def _verification(check, delivery, steps):
    status = check["status"]
    source = {"model": "模型提交，非独立机器验证", "manual": "人工提交"}.get(check["source"])
    evidence = check["evidence"]
    digest = check.get("sha256")
    if status == "verified":
        if not source or not evidence.strip():
            return "未核验（缺证据或来源）", "", False
        if delivery and (type(check.get("revision")) is not int or check["revision"] != delivery["revision"]
                         or not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest)
                         or delivery.get("submitted_sha256", digest) != digest):
            return "未核验（缺同版文件证据）", "", False
    label = {"verified": "已核验", "failed": "核验失败"}.get(status, "未核验")
    if status == "verified" and delivery:
        label += f" v{check['revision']} SHA-256 {digest[:12]}"
    if source:
        # 人工核对或补发许可会重置核验；不能借用之前的 verify_task 编号。
        number = f"步骤#{steps[0]['n']}，" if steps and steps[0]["tool"] == "verify_task" else ""
        label += f"（{number}{source}）"
    return label, evidence, status == "verified"


def _submission(tid, delivery, active):
    from . import task_delivery
    status = delivery["status"]
    if status == "pending" and not delivery.get("receipt"):
        return "未提交", status
    if not task_delivery._matches(tid, delivery, active):
        return "提交回执不匹配，待核对；不自动重发", "unknown"
    action = delivery["receipt"]["action_id"]
    if status in task_delivery.ACCEPTED:
        fact = "网关已接受" if status == "confirmed" else "人工确认已提交"
        return f"提交#{action[:12]}：{fact}；未证实对方已读", status
    fact = {"sending": "提交中，待核对", "not_sent": "未提交，待补发许可"}.get(status, "结果未知，待核对")
    return f"提交#{action[:12]}：{fact}；不自动重发", status


def brief(tid: str, *, run_id: str = "", context=None) -> str:
    """当前任务的临时只读简报；工作请求指定运行编号，独立查阅可省略。"""
    from . import db, execution, task_delivery, task_scene
    context = context or execution.current()
    with db.ro() as conn:
        conn.execute("BEGIN")
        task = conn.execute("SELECT * FROM tasks WHERE tid=?", (tid,)).fetchone()
        if not task:
            if run_id:
                raise ValueError("任务不存在")
            return "没有这个活。"
        if context is not None and principal_access(task, context, conn) is False:
            raise ValueError("任务不存在或不属于当前执行身份")
        scene, active, package, steps = task_scene.brief_sources(task, conn, run_id=run_id)

    opened = task["status"] == OPEN
    state = task["status"]
    if opened and active:
        state += " / " + active["status"]
    lines = [f"任务编号：{tid}；来源：{task['who']} / {task['where_key']}",
             f"目标：{task['goal']}", f"状态：{state}"]
    seen = {task["goal"]}

    def excerpt(value):
        short = truncate(str(value).strip(), 120, "…（摘要）")
        if not short or value in seen or short in seen:
            return ""
        seen.add(short)
        return short

    def record(label, value) -> bool:
        """返回本条是否只展示了摘要。"""
        if message := excerpt(value):
            lines.append(f"{label}：{message}")
            return message != str(value).strip()
        return False

    delivery = scene.get("delivery")
    if delivery:
        agreement = f"约定 v{delivery['revision']}：files/{delivery['file']} → {delivery['target']}"
        if required := delivery["contains"]:
            agreement += "；须含：" + ("目标原文" if required == task["goal"] else required)
            seen.add(required)
        lines.append(agreement)
    label, evidence, verified = _verification(scene["verification"], delivery, steps)
    if package:
        same = verified and package["sha256"] == scene["verification"]["sha256"]
        digest = "摘要同下" if same else f"SHA-256 {package['sha256'][:12]}"
        lines.append(f"打包事件#{package['id']}：打包时 ZIP 成员字节一致，{digest}")
    proof = excerpt(evidence)
    lines.append(label + ("：" + proof if proof else ""))
    submission = ""
    if delivery:
        receipt, submission = _submission(tid, delivery, active)
        lines.append(receipt)

    next_step_cut = False
    if not opened:
        record("结果" if state == DONE else "结束原因", task["result"] if state == DONE else task["fail_reason"])
    else:
        checkpoint = scene["checkpoint"]
        if active and active["status"] not in ("running", "queued"):
            record("运行记录", active["last_error"])
        record("阻塞记录", checkpoint["blocked_reason"])
        if wait := scene["wait"]:
            condition = excerpt(wait["value"])
            lines.append(f"等待 {wait['kind']} / {wait['status']}" + ("：" + condition if condition else ""))
            if wait["status"] != "waiting":
                record("条件回执", wait["reason"])
        next_step_cut = record("下一步记录", checkpoint["next_step"] or task["next_step"])
        labels = {"note": "进展自述", "user_supplement": "补充", "manual_reconcile": "人工核对", "delivery_review": "交付核对"}
        for step in steps:
            if step["tool"] in labels:
                record(f"{labels[step['tool']]}#{step['n']}", step["result"])
        record("检查点自述", checkpoint["note"])

        if submission not in task_delivery.HELD and (not active or active["status"] in ("queued", "running")):
            path = "" if verified else "verify_task 核验通过 → "
            if submission == "pending":
                path += "由原任务用 send_file(name=文件名) 回原私聊，确认提交 → "
            lines.append(f"未完成：{path}finish_task 收尾。进展用 checkpoint_task，等待用 wait_task。")
    if task["steps"] or scene["wait"] or next_step_cut:
        lines.append("详情：task_progress(detail=true)")
    if (opened and run_id and active and context is not None and context.id == run_id
            and (context.actor, context.where_key) == (active["owner"], active.get("source_where"))):
        from . import skills

        matches = skills.suggestions(task["goal"], context=context, where_key=active["source_where"])
        if matches:
            lines.append(matches)
    return "\n".join(lines)


def open_block(*, limit: int = 5) -> str:
    """手头没干完的活，拼成一段（塞进提示词）。"""

    ts = open_tasks()[:limit]
    if not ts:
        return ""
    lines = []
    for t in ts:
        idle = int((now_ms() - int(t["updated_ms"])) / 60_000)
        lines.append(f"- [{t['tid']}] {t['goal']}｜下一步：{t['next_step'] or '（没写）'}｜搁了 {idle} 分钟")
    return "\n".join(lines)


def stats() -> dict[str, Any]:
    counts: dict[str, int] = {}
    for r in rows("SELECT status, COUNT(*) AS n FROM tasks GROUP BY status"):
        counts[str(r["status"])] = int(r["n"])
    done = counts.get(DONE, 0)
    total = sum(counts.values())
    return {
        "总数": total,
        "各状态": counts,
        "完成率": f"{done / total:.0%}" if total else "—",
        "手头": open_count(),
        "步数合计": int(scalar("SELECT COUNT(*) FROM task_steps", default=0) or 0),
    }


def _mirror_task(tid: str, conn) -> None:
    """按 1.0 的中文键格式镜像一条（老脚本还能读）。"""

    t = conn.execute("SELECT * FROM tasks WHERE tid=?", (tid,)).fetchone()
    if not t:
        return
    steps = conn.execute("SELECT * FROM task_steps WHERE tid=? ORDER BY n,id", (tid,)).fetchall()
    conn.enqueue("tasks", {
        "id": t["tid"],
        "目标": t["goal"],
        "下一步": t["next_step"],
        "where": t["where_key"],
        "谁": t["who"],
        "开了": ts_text(int(t["created_ms"])),
        "动了": t["updated_ms"],
        "动了时刻": ts_text(int(t["updated_ms"])),
        "状态": t["status"],
        "自己接着干": bool(t["self_continue"]),
        "续了几次": t["resumes"],
        "步数": t["steps"],
        "步骤": [
            {"第几步": s["n"], "工具": s["tool"], "参数": s["args"], "结果": s["result"], "时间": s["ts"]}
            for s in steps
        ],
        "结果": t["result"],
        "为什么算了": t["fail_reason"],
    })


def export_all() -> list[dict[str, Any]]:
    """全量导出（界面/备份用）。"""

    out = []
    for t in rows("SELECT * FROM tasks ORDER BY created_ms DESC"):
        t["步骤"] = all_steps(str(t["tid"]))
        out.append(t)
    return out
