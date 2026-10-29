"""Persistent task checkpoints and waits; the existing Runtime owns all execution."""
from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from . import db, execution, tasks, work_runs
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


def latest_run(tid):
    found = [r for r in work_runs._decode(db.rows("SELECT value FROM meta WHERE key GLOB ?", (work_runs.KEY_PREFIX + "*",))) if r["tid"] == tid]
    return max(found, key=lambda r: (r["created_ms"], r["id"]), default=None)


def view(task):
    scene = load(task["tid"])
    run = latest_run(task["tid"])
    return {**{k: v for k, v in task.items() if k != "步骤"}, "run": {k: run[k] for k in ("id", "status", "last_error")} if run else None,
            "checkpoint": {**scene["checkpoint"], "next_step": scene["checkpoint"]["next_step"] or task["next_step"]},
            "verification": scene["verification"], "wait": scene["wait"]}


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
    with work_runs.CHAT_LOCK, write_scope() as conn:
        _open(tid, conn)
        scene = load(tid, conn)
        scene["verification"] = dict(status=status, evidence=evidence, updated_ms=now_ms(), source=source)
        save(tid, scene, conn)
        tasks.add_step(tid, "verify_task", status, ("模型提交证据（非独立机器验证）：" if source == "model" else "人工提交证据：") + evidence, ok=status == "verified", _batch=conn)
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


def control(tid, action, *, confirm_unknown=False, note=""):
    note = text(note, "note")
    from . import free_activity_runtime
    runtime = free_activity_runtime.get_runtime()
    # A waiting tool may have committed before its real worker has returned.
    if action == "resume" and runtime and runtime.lifecycle_status()["threads"]:
        raise ValueError("真实工作线程尚未退出，请等待后再恢复")
    if type(confirm_unknown) is not bool:
        raise ValueError("confirm_unknown 必须为布尔值")
    with work_runs.CHAT_LOCK:
        if action == "resume" and latest_run(tid) is None:
            context = execution.management_context("management:tasks")
            task = tasks.get(tid)
            if not task or task["who"] != context.actor:
                raise PermissionError("历史任务不属于当前管理身份，不自动接管")
            work_runs.enqueue_chat(tid, context, "", origin="management")
    with work_runs.CHAT_LOCK, write_scope() as conn:
        task = _open(tid, conn)
        run = latest_run(tid)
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
            if status == "unknown":
                if not confirm_unknown or not note:
                    raise ValueError("未知动作需 confirm_unknown:true 和非空 note 核对说明；不会自动核验成功")
                tasks.add_step(tid, "manual_reconcile", "", note, _batch=conn)
                scene["verification"] = dict(status="unknown", evidence="未知动作已人工核对；仍需重新核验目标", updated_ms=now_ms(), source="manual")
            elif status not in ("queued", "paused", "waiting"):
                raise ValueError("运行仍在执行/停止或已结束，不能恢复")
            condition = scene["wait"]
            if condition and condition["status"] in ("waiting", "unknown"):
                if condition["kind"] == "message":
                    if not note:
                        raise ValueError("请用 note 提供用户补充")
                    condition.update(status="ready", reason=note)
                    tasks.add_step(tid, "user_supplement", "", note, _batch=conn)
                elif status != "unknown":
                    raise ValueError("等待条件尚未满足，由现有时钟检测")
                else:
                    condition.update(status="acknowledged", reason=note)
            tasks.set_self_continue(tid, True, _batch=conn)
            save(tid, scene, conn)
            _write_run(conn, run, "queued")
        else:
            raise ValueError("不认识的任务动作")
    from . import free_activity_runtime
    free_activity_runtime.wake()
    return {"ok": True, "tid": tid, "run": {k: run[k] for k in ("id", "status", "last_error")}}
