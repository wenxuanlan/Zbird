"""Persistent task checkpoints and waits; the existing Runtime owns all execution."""
from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from . import db, execution, model_usage, tasks, work_events, work_runs
from .mirror_projection import write_scope
from .textutil import now_ms

PREFIX = "task_scene:"
# 本原生分身插件的 job 终态约定只有两种：成功 "干完了"（main.py:332/441）、未完成 "算了"
# （main.py:276/287/292/308/316/325/334 经 close_delegate 写入）。其它值或缺失一律当回执没到。
_DELEGATE_TERMINAL = (tasks.DONE, tasks.GIVE_UP)


def text(value, name, *, required=False, limit=8000):
    return work_runs._text(value, name, limit, required=required)


def load(tid, conn=None):
    row = conn.execute("SELECT value FROM meta WHERE key=?", (PREFIX + tid,)).fetchone() if conn else db.one("SELECT value FROM meta WHERE key=?", (PREFIX + tid,))
    value = json.loads(row["value"]) if row else {}
    value.setdefault("checkpoint", dict(next_step="", note="", blocked_reason=""))
    value.setdefault("verification", dict(status="unknown", evidence="", updated_ms=0))
    value.setdefault("wait", None)
    value["verification"].setdefault("source", "unknown")
    return value


def save(tid, scene, conn):
    conn.execute("INSERT INTO meta(key,value,updated_ms) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_ms=excluded.updated_ms", (PREFIX + tid, json.dumps(scene, ensure_ascii=False), now_ms()))


def invalidate(tid):
    """Dispatcher calls before a real side-effect tool starts; no fabricated step."""
    with db.tx() as conn:
        scene = load(tid, conn)
        scene["verification"] = dict(status="unknown", evidence="后续执行已开始，需重新核验", updated_ms=now_ms(), source="unknown")
        save(tid, scene, conn)


def latest_run(tid, conn=None):
    sql = "SELECT value FROM meta WHERE key GLOB ?"
    params = (work_runs.KEY_PREFIX + "*",)
    rows = db.rows(sql, params) if conn is None else [dict(row) for row in conn.execute(sql, params)]
    found = [r for r in work_runs._decode(rows) if r["tid"] == tid]
    return max(found, key=lambda r: (r["created_ms"], r["id"]), default=None)


def matches_run(task, scene, run):
    """来源是受托执行的核对依据，不是主过程的身份。"""
    if (not run or run["tid"] != task["tid"] or run["owner"] != task["who"]
            or run["session_id"] != "task:" + task["tid"]):
        return False
    if run.get("origin") == "management":
        return run["source_where"] == "management:tasks" and not scene.get("delivery")
    if run.get("origin") != "chat" or run["source_where"] != task["where_key"]:
        return False
    if scene.get("source_message_id") and run["message_id"] != scene["source_message_id"]:
        return False
    delivery = scene.get("delivery")
    return not delivery or delivery.get("target") == task["where_key"] == "private:" + task["who"]


def _brief_run(task, scene, conn, run_id):
    """主请求只认本次执行；独立查阅按 latest_run 的顺序取本任务最新运行。"""
    if run_id:
        rows = conn.execute("SELECT value FROM meta WHERE key=?", (work_runs.KEY_PREFIX + run_id,))
    else:
        rows = conn.execute(
            "SELECT value FROM meta WHERE key GLOB ? AND json_valid(value) AND json_extract(value,'$.tid')=?",
            (work_runs.KEY_PREFIX + "*", task["tid"]))
    run = max(work_runs._decode([dict(r) for r in rows]), key=lambda r: (r["created_ms"], r["id"]), default=None)
    # 管理页可接手同一主人仅登记的普通任务；文件交付始终绑定原私聊。
    if not matches_run(task, scene, run):
        run = None
    if run_id and (not run or run["id"] != run_id or run["status"] != "running"
                   or task["status"] != tasks.OPEN or not task["self_continue"]):
        raise ValueError("任务已停止或与当前执行来源不符")
    return run


def brief_sources(task, conn, *, run_id):
    """从同一只读快照取简报依据。只读结构化打包凭据，不猜测工具正文的含义。"""
    tid = task["tid"]
    scene = load(tid, conn)
    run = _brief_run(task, scene, conn, run_id)
    delivery = scene.get("delivery")
    package = None
    if run and delivery and delivery["file"].lower().endswith(".zip"):
        package = conn.execute("""
            SELECT id, json_extract(details,'$.package_sha256') AS sha256
            FROM work_events
            WHERE run_id=? AND kind='tool_result' AND tool='package_project' AND status='ok'
              AND ts_ms>=? AND json_valid(details) AND json_extract(details,'$.package_tid')=?
              AND json_type(details,'$.package_revision')='integer'
              AND json_extract(details,'$.package_revision')=?
              AND json_type(details,'$.package_sha256')='text'
              AND length(sha256)=64 AND sha256 NOT GLOB '*[^0-9a-f]*'
            ORDER BY id DESC LIMIT 1""",
            (run["id"], now_ms() - work_events.RETENTION_MS, tid, delivery["revision"])).fetchone()
    # 改约步骤本身也含旧目标。仅取现版的人工/进展记录，核验只引用编号。
    steps = conn.execute("""
        SELECT n, tool, CASE WHEN tool!='verify_task' THEN result END AS result FROM task_steps
        WHERE tid=? AND n > (SELECT coalesce(max(n),0) FROM task_steps WHERE tid=? AND tool='delivery_revision')
          AND tool IN ('note','manual_reconcile','user_supplement','delivery_review','verify_task')
        ORDER BY n DESC, id DESC LIMIT 2""", (tid, tid)).fetchall()
    return scene, run, package, steps


def view(task, summaries=None):
    scene = load(task["tid"])
    run = latest_run(task["tid"])
    if summaries is None:
        summaries = model_usage.for_tasks([task["tid"]])
    return {**{k: v for k, v in task.items() if k != "步骤"}, "run": {k: run[k] for k in ("id", "status", "last_error")} if run else None,
            "usage": summaries.get(task["tid"], {}),
            "checkpoint": {**scene["checkpoint"], "next_step": scene["checkpoint"]["next_step"] or task["next_step"]},
            "verification": scene["verification"], "wait": scene["wait"], "delivery": scene.get("delivery")}


def _open(tid, conn):
    task = conn.execute("SELECT * FROM tasks WHERE tid=?", (tid,)).fetchone()
    if not task or task["status"] != tasks.OPEN:
        raise ValueError("任务不存在或已经结束")
    return task


def checkpoint(tid, next_step="", note="", blocked_reason=""):
    fields = dict(next_step=text(next_step, "next_step", limit=2000), note=text(note, "note"), blocked_reason=text(blocked_reason, "blocked_reason"))
    with work_runs.CHAT_LOCK, write_scope() as conn:
        task = _open(tid, conn)
        scene = load(tid, conn)
        fields["next_step"] = fields["next_step"] or task["next_step"]
        scene["checkpoint"] = fields
        scene["verification"] = dict(status="unknown", evidence="检查点已更新，需重新提交核验证据", updated_ms=now_ms())
        save(tid, scene, conn)
        tasks.advance(tid, next_step=fields["next_step"], note=fields["note"], _batch=conn)
    return {"ok": True, **fields}


def verify(tid, status, evidence, *, source="model"):
    if status not in ("verified", "failed", "unknown"):
        raise ValueError("status 必须是 verified/failed/unknown")
    evidence = text(evidence, "evidence", required=True)
    with work_runs.CHAT_LOCK:
        delivery = load(tid).get("delivery")
        check = {}
        problem = ""
        if delivery and status == "verified":
            from . import task_delivery
            try:
                check = dict(sha256=task_delivery.inspect(tid, delivery), revision=delivery["revision"])
            except (ValueError, PermissionError) as exc:
                problem = str(exc)
                status, evidence = "failed", problem
        with write_scope() as conn:
            _open(tid, conn)
            scene = load(tid, conn)
            scene["verification"] = dict(status=status, evidence=evidence, updated_ms=now_ms(), source=source, **check)
            save(tid, scene, conn)
            tasks.add_step(tid, "verify_task", status, ("模型提交证据（非独立机器验证）：" if source == "model" else "人工提交证据：") + evidence, ok=status == "verified", _batch=conn)
        if problem:
            return dict(ok=False, text=problem)
        if check:
            return dict(ok=True, verification=scene["verification"], text="已核对提交记录，可收尾。" if delivery["status"] in task_delivery.ACCEPTED else "文件已核对，由原任务用 send_file 提交。")
    return {"ok": True, "verification": scene["verification"], "text": "已记录模型提交证据；不代表独立机器验证。" if source == "model" else "已记录人工提交证据；不代表独立机器验证。"}


def _file_ready(value):
    from . import work_grants
    from .tools import workspace
    try:
        with work_grants.operation(work_grants.snapshot(), write=False), workspace._LOCK:
            _, path, _ = workspace._target(value)
            if not workspace._exists(path):
                return False
            workspace._need_file(path)
            return True
    except workspace._Bad as exc:
        if exc.code == "not_found":
            return False
        raise ValueError(exc.text) from exc


def wait(tid, kind, value):
    if kind not in ("time", "file", "job", "message"):
        raise ValueError("kind 必须是 time/file/job/message")
    if kind == "time":
        if type(value) is int:
            if value <= 0:
                raise ValueError("time 必须是正毫秒时间戳")
        else:
            stamp = datetime.fromisoformat(text(value, "value", required=True))
            if stamp.tzinfo is None:
                raise ValueError("time 必须包含时区")
            value = int(stamp.timestamp() * 1000)
    else:
        value = text(value, "value", required=True, limit=4096)
    if kind == "file":
        _file_ready(value)  # validate before persisting
    with work_runs.CHAT_LOCK, db.tx() as conn:
        task = _open(tid, conn)
        run = latest_run(tid)
        if not run or run["owner"] != task["who"] or run["status"] not in ("queued", "running", "waiting"):
            raise ValueError("任务没有可等待的运行")
        scene = load(tid, conn)
        if kind == "job":
            from . import host_commands
            reply = host_commands.status(value, actor=run["owner"], where_key=run.get("source_where") or run["session_id"])
            if not reply.get("ok"):
                raise ValueError(reply.get("text", "作业未知"))
        scene["wait"] = dict(kind=kind, value=value, status="waiting", reason="等待条件满足")
        scene["verification"] = dict(status="unknown", evidence="等待条件尚未确认", updated_ms=now_ms())
        scene["wait_run_id"] = run["id"]
        save(tid, scene, conn)
        _write_run(conn, run, "waiting")
    return {"ok": True, "wait": scene["wait"]}


def _write_run(conn, run, status, reason=""):
    run.update(status=status, last_error=reason, updated_ms=now_ms())
    conn.execute("UPDATE meta SET value=?,updated_ms=? WHERE key=?", (json.dumps(run, ensure_ascii=False), run["updated_ms"], work_runs.KEY_PREFIX + run["id"]))


def poll_waits():
    # Existing clock calls this only after real worker threads have exited.
    with work_runs.CHAT_LOCK, db.tx() as conn:
        for run in work_runs._decode([dict(r) for r in conn.execute("SELECT value FROM meta WHERE key GLOB ?", (work_runs.KEY_PREFIX + "*",))]):
            if run["status"] != "waiting":
                continue
            task = conn.execute("SELECT * FROM tasks WHERE tid=?", (run["tid"],)).fetchone()
            scene = load(run["tid"], conn)
            condition = scene["wait"]
            if not task or task["status"] != tasks.OPEN or not task["self_continue"] or task["who"] != run["owner"] or scene.get("wait_run_id") != run["id"] or not condition:
                continue
            ready = False
            try:
                kind, value = condition["kind"], condition["value"]
                if kind == "time":
                    ready = now_ms() >= value
                elif kind == "file":
                    ready = _file_ready(value)
                elif kind == "job":
                    from . import host_commands
                    reply = host_commands.status(value, actor=run["owner"], where_key=run.get("source_where") or run["session_id"])
                    job = reply.get("payload") or {}
                    if not reply.get("ok"):
                        raise ValueError("作业未知或失效，需要人工核对")
                    ready = job.get("status") in host_commands.TERMINAL and job.get("cleaned") is True
                    if ready:
                        condition["reason"] = f"作业已结束：{job['status']}，退出码 {job.get('exit_code')}；不代表任务核验成功"
            except Exception as exc:
                condition.update(status="unknown", reason=str(exc)[:300])
                save(run["tid"], scene, conn)
                _write_run(conn, run, "unknown", condition["reason"])
                continue
            if ready:
                condition.update(status="ready", reason=condition["reason"] if kind == "job" else "条件已满足")
                save(run["tid"], scene, conn)
                _write_run(conn, run, "queued")


def create_management(goal, next_step):
    goal = text(goal, "goal", required=True, limit=2000)
    next_step = text(next_step, "next_step", required=True, limit=2000)
    ctx = execution.management_context("management:tasks")
    with work_runs.CHAT_LOCK:
        result = tasks.create(goal, next_step=next_step, where_key=ctx.where_key, who=ctx.actor, self_continue=True)
        try:
            work_runs.enqueue_chat(result["tid"], ctx, "", origin="management")
        except Exception:
            tasks.set_self_continue(result["tid"], False)
            raise
    from . import free_activity_runtime
    free_activity_runtime.wake()
    return {"ok": True, "tid": result["tid"]}


_UNSET = object()


def control(tid, action, *, confirm_unknown=False, note="",
            expected_delivery_revision=_UNSET, expected_run_id=_UNSET):
    note = text(note, "note")
    pinned = expected_delivery_revision is not _UNSET or expected_run_id is not _UNSET
    if pinned and (action != "resume" or type(expected_delivery_revision) is not int
                   or expected_delivery_revision < 1 or not isinstance(expected_run_id, str)
                   or not expected_run_id.strip()):
        raise ValueError("续办需同时提供有效的交付版本和执行编号")
    from . import free_activity_runtime
    runtime = free_activity_runtime.get_runtime()
    # A waiting tool may have committed before its real worker has returned.
    if action == "resume" and runtime and runtime.lifecycle_status()["threads"]:
        raise ValueError("真实工作线程尚未退出，请等待后再恢复")
    if type(confirm_unknown) is not bool:
        raise ValueError("confirm_unknown 必须为布尔值")
    with work_runs.CHAT_LOCK:
        if action == "resume" and not pinned and latest_run(tid) is None:
            if load(tid).get("delivery"):
                raise ValueError("仅登记的文件任务请从原私聊明确续办")
            context = execution.management_context("management:tasks")
            task = tasks.get(tid)
            if not task or task["who"] != context.actor:
                raise PermissionError("历史任务不属于当前管理身份，不自动接管")
            with db.ro() as conn:
                if tasks.principal_access(task, context, conn) is not None:
                    raise PermissionError("主过程任务不能按发言者转为管理任务")
            work_runs.enqueue_chat(tid, context, "", origin="management")
    with work_runs.CHAT_LOCK, write_scope() as conn:
        task = _open(tid, conn)
        run = latest_run(tid, conn)
        if run is None:
            # 分身任务结束只结 job、task 留在「在干」；此时取消不造 run，直接收尾。
            if action != "cancel":
                raise ValueError("任务没有归属一致的运行")
            engine = str(task["engine"] or "")
            if engine.startswith("subagent:"):
                job = conn.execute("SELECT status FROM jobs WHERE jid=?", (engine.split(":", 1)[1],)).fetchone()
                state = job["status"] if job else "缺失"
                if state not in _DELEGATE_TERMINAL:
                    raise ValueError(f"分身作业没有终态回执（{state}），先核对再取消；这里不结束别人的执行")
            tasks.give_up(tid, note or "主人取消", _batch=conn)
            tasks.set_self_continue(tid, False, _batch=conn)
            return {"ok": True, "tid": tid, "run": None}
        if run["owner"] != task["who"]:
            raise ValueError("任务没有归属一致的运行")
        status = run["status"]
        scene = load(tid, conn)
        if action == "pause":
            if status not in ("queued", "running", "waiting", "paused", "pausing"):
                raise ValueError("当前运行不能暂停")
            tasks.set_self_continue(tid, False, _batch=conn)
            _write_run(conn, run, "pausing" if status in ("running", "pausing") else "paused", "已请求暂停；真实线程退出后可继续")
        elif action == "cancel":
            tasks.give_up(tid, note or "主人取消", _batch=conn)
            tasks.set_self_continue(tid, False, _batch=conn)
            _write_run(conn, run, "stopping" if status in ("running", "pausing", "stopping") else "stopped")
        elif action == "resume":
            from . import task_delivery
            delivery = scene.get("delivery") or {}
            if scene.get("source_message_id") and not matches_run(task, scene, run):
                raise ValueError("执行与原任务来源不符")
            if delivery:
                task_delivery.check_account(delivery)
            if pinned and (run["id"] != expected_run_id or delivery.get("revision") != expected_delivery_revision):
                raise ValueError("交付版本或执行编号已变，请刷新后重新核对")
            if delivery.get("status") in task_delivery.HELD:
                raise ValueError("需先核对文件提交，确认未发后另行许可补发。")
            if status == "unknown":
                if not confirm_unknown or not note:
                    raise ValueError("未知动作需 confirm_unknown:true 和非空 note 核对说明；不会自动核验成功")
                tasks.add_step(tid, "manual_reconcile", "", note, _batch=conn)
                scene["verification"] = dict(status="unknown", evidence="未知动作已人工核对；仍需重新核验目标", updated_ms=now_ms(), source="manual")
            elif status not in ("queued", "paused", "waiting"):
                raise ValueError("运行仍在执行/停止或已结束，不能恢复")
            scene.pop("idle_turns", None)
            condition = scene["wait"]
            resume_to = "queued"
            if condition and condition["status"] in ("waiting", "unknown"):
                if condition["kind"] == "message":
                    if not note:
                        raise ValueError("请用 note 提供用户补充")
                    condition.update(status="ready", reason=note)
                    tasks.add_step(tid, "user_supplement", "", note, _batch=conn)
                elif status == "paused" and condition["status"] == "waiting":
                    # 恢复被暂停的等待本身，由时钟继续检查，未就绪不调模型。
                    resume_to = "waiting"
                elif status != "unknown":
                    raise ValueError("等待条件尚未满足，由现有时钟检测")
                else:
                    condition.update(status="acknowledged", reason=note)
            tasks.set_self_continue(tid, True, _batch=conn)
            save(tid, scene, conn)
            _write_run(conn, run, resume_to)
        else:
            raise ValueError("不认识的任务动作")
    from . import free_activity_runtime
    free_activity_runtime.wake()
    return {"ok": True, "tid": tid, "run": {k: run[k] for k in ("id", "status", "last_error")}}
