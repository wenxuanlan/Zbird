"""统一工作队列：把「主人已经预授权的一件活」排成一条记录，交给现有的自由活动 Runtime 统一驱动。

这里只管排队、记账、停下——不授予任何授权，也不另造时钟/引擎：
真跑起来是 free_activity_runtime._work_tick 调 execution.preauthorized_context(grant_id) 拿上下文。
记录只存身份、主人原话目标、授权 id 和状态；不存私密原文，不存 trace。
"""

from __future__ import annotations

import json
import uuid
from threading import RLock
from typing import Any

from . import db, work_authorization
from .textutil import now_ms

KEY_PREFIX = "work_run:"
# queued 是「还没开始」，重启后安全接着干；running 是重启前的现场，进程崩过就由 recover()
# 标 unknown 等人工核对（不能靠会话归档完整证明上个动作没执行）；
# stopping 是「喊了停、真实线程还没退干净」，只有线程退出后才算 stopped；
# error/unknown 明确不自动重试。
STATUSES = ("queued", "running", "stopping", "pausing", "waiting", "paused", "completed", "stopped", "error", "unknown")
PENDING = ("queued", "running")
TERMINAL = ("completed", "stopped", "error", "unknown")
FIELDS = ("id", "owner", "session_id", "goal", "grant_id", "tid", "status",
          "created_ms", "updated_ms", "last_error")
WRITABLE = frozenset({"status", "goal", "last_error"})
MAX_GOAL = 2000
MAX_ERROR = 300
MAX_TID = 64
MAX_ID = 128
# Process-local capabilities: persisted names never restore ToolSpec identity.
_CHAT_CONTEXTS: dict[str, Any] = {}
CHAT_LOCK = RLock()
UNKNOWN_AFTER_CRASH = "上次执行结果未确认，需人工核对"


def _text(value: Any, field: str, limit: int, *, required: bool = False) -> str:
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise ValueError(f"{field} 必须是字符串")
    value = value.strip()
    if required and not value:
        raise ValueError(f"{field} 不能为空")
    if len(value) > limit:
        raise ValueError(f"{field} 超过 {limit} 字")
    return value


def _run_id(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("run_id 不能为空")
    return _text(value, "run_id", MAX_ID, required=True)


def _clean(run: Any) -> dict[str, Any] | None:
    """解一条记录；缺字段/坏 JSON 一律当不存在，不抛异常打断时钟。"""

    if not isinstance(run, dict):
        return None
    try:
        record = {
            "id": _text(run.get("id"), "id", MAX_ID, required=True),
            "owner": _text(run.get("owner"), "owner", MAX_ID),
            "session_id": _text(run.get("session_id"), "session_id", MAX_ID),
            "goal": _text(run.get("goal"), "goal", MAX_GOAL),
            "grant_id": _text(run.get("grant_id"), "grant_id", MAX_ID),
            "tid": _text(run.get("tid"), "tid", MAX_TID),
            "status": str(run.get("status") or ""),
            "created_ms": int(run.get("created_ms") or 0),
            "updated_ms": int(run.get("updated_ms") or 0),
            "last_error": _text(run.get("last_error"), "last_error", MAX_ERROR),
        }
    except (TypeError, ValueError):
        return None
    if run.get("origin") in ("chat", "management"):
        source = run.get("source_where")
        names = run.get("tool_names")
        if not isinstance(source, str) or not source or not isinstance(names, list) or any(not isinstance(n, str) for n in names):
            return None
        record.update(origin=run["origin"], source_where=source, message_id=str(run.get("message_id") or ""), tool_names=names, request_goal=str(run.get("request_goal") or ""), request_step=str(run.get("request_step") or ""))
    if record["status"] not in STATUSES:
        return None
    return record


def _decode(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for row in rows:
        try:
            raw = json.loads(row.get("value") or "")
        except (TypeError, ValueError):
            continue
        clean = _clean(raw)
        if clean is not None:
            out.append(clean)
    return out


def get(run_id: str) -> dict[str, Any] | None:
    """按 id 读一条；不存在或损坏返回 None。"""

    key = KEY_PREFIX + _run_id(run_id)
    try:
        raw = json.loads(db.meta_get(key))
    except (TypeError, ValueError):
        return None
    return _clean(raw)


def list_runs(limit: int = 50) -> list[dict[str, Any]]:
    """按创建时间倒序（新的在前）。"""

    if type(limit) is not int or not 1 <= limit <= 200:
        raise ValueError("limit 必须是 1..200 的整数")
    got = _decode(db.rows("SELECT value FROM meta WHERE key GLOB ?", (KEY_PREFIX + "*",)))
    got.sort(key=lambda r: (r["created_ms"], r["id"]), reverse=True)
    return got[:limit]


def next_pending() -> dict[str, Any] | None:
    """最早的一条 queued/running；没有就 None。纯读，不写、不调模型。

    本进程单实例：running 只可能是当前这一拍正在跑的那件；上个进程留下的 running
    由 recover() 在启动时先标 unknown，不会走到这里。
    """

    got = [r for r in _decode(db.rows("SELECT value FROM meta WHERE key GLOB ?", (KEY_PREFIX + "*",)))
           if r["status"] in PENDING]
    if not got:
        return None
    got.sort(key=lambda r: (r["created_ms"], r["id"]))
    return got[0]


def by_tid(tid: str) -> dict[str, Any] | None:
    """同一个活还没结束的那条记录（有就复用，不重建）。"""

    tid = _text(tid, "tid", MAX_TID)
    if not tid:
        return None
    for run in _decode(db.rows("SELECT value FROM meta WHERE key GLOB ?", (KEY_PREFIX + "*",))):
        if run["tid"] == tid and run["status"] not in TERMINAL:
            return run
    return None


def enqueue(*, owner: str, session_id: str, goal: str, grant_id: str, tid: str = "") -> dict[str, Any]:
    """排一件主人已经预授权的活。

    - 授权必须真实存在、归属一致，且至少有一个当前有效的工具（不在这里授权）；
    - 同一个 tid 还有没结束的记录时直接返回既有那条（不是同一身份/会话则拒绝）；
    - 一件活一个会话：同 (owner, session_id) 已有记录（含已结束）一律拒绝，新件活要用新的独立工作会话；
    - db.tx 里原子写入；重启只续 queued，遗留 running 由 recover() 标 unknown。
    """

    owner = _text(owner, "owner", MAX_ID, required=True)
    session_id = _text(session_id, "session_id", MAX_ID, required=True)
    grant_id = _text(grant_id, "grant_id", MAX_ID, required=True)
    tid = _text(tid, "tid", MAX_TID)
    goal = _text(goal, "goal", MAX_GOAL, required=True)

    record = work_authorization.get(grant_id)
    if record is None or record.get("owner") != owner or record.get("session_id") != session_id:
        raise PermissionError("授权不存在，或不属于这个主人/会话")
    allowed = 0
    for name in record.get("tools") or ():
        try:
            work_authorization.require(grant_id, owner=owner, session_id=session_id, tool=str(name))
        except PermissionError:
            continue
        allowed += 1
    if not allowed:
        raise PermissionError("授权里没有一个当前有效的工具")

    now = now_ms()
    with db.tx() as conn:
        runs: list[dict[str, Any]] = []
        rows = conn.execute("SELECT value FROM meta WHERE key GLOB ?", (KEY_PREFIX + "*",)).fetchall()
        for row in rows:
            try:
                raw = json.loads(row["value"])
            except (TypeError, ValueError):
                continue
            existing = _clean(raw)
            if existing:
                runs.append(existing)
        if tid:
            for existing in runs:
                if existing["tid"] != tid or existing["status"] in TERMINAL:
                    continue
                if existing["owner"] != owner or existing["session_id"] != session_id:
                    raise PermissionError("这个活已经排在别的身份/会话名下，不能复用")
                return existing   # 同一件活重复入队：不重建
        for existing in runs:
            if existing["owner"] != owner or existing["session_id"] != session_id:
                continue
            # 一件活一把钥匙：会话就是这件活的身份，排过的（含已结束）不并行、不复用。
            raise PermissionError(
                f"这个工作会话已经有一件活（{existing['id']}，{existing['status']}）："
                "一件活一个会话，新件活请用新的独立工作会话")
        run_id = uuid.uuid4().hex
        run = {"id": run_id, "owner": owner, "session_id": session_id, "goal": goal,
               "grant_id": grant_id, "tid": tid, "status": "queued",
               "created_ms": now, "updated_ms": now, "last_error": ""}
        conn.execute("INSERT INTO meta(key, value, updated_ms) VALUES(?,?,?)",
                     (KEY_PREFIX + run_id, json.dumps(run, ensure_ascii=False), now))
    return dict(run)


def enqueue_chat(tid: str, context: Any, message_id: str, *, request_goal: str = "", request_step: str = "", origin: str = "chat") -> dict[str, Any]:
    """Trusted tool entry only; identity and permissions come from the bound context."""
    from . import tasks
    stamp = now_ms()
    run_id = uuid.uuid4().hex
    with CHAT_LOCK:
        try:
            with db.tx() as conn:
                task = conn.execute("SELECT * FROM tasks WHERE tid=?", (tid,)).fetchone()
                if not task or task["who"] != context.actor or task["status"] != tasks.OPEN:
                    raise PermissionError("任务不存在或不属于当前主人")
                for row in conn.execute("SELECT value FROM meta WHERE key GLOB ?", (KEY_PREFIX + "*",)):
                    existing = _clean(json.loads(row["value"]))
                    if existing and existing["tid"] == tid:
                        if existing["owner"] != context.actor or existing.get("origin") != origin or existing["session_id"] != "task:" + tid:
                            raise PermissionError("已有任务运行归属不符")
                        return existing
                run = dict(id=run_id, owner=context.actor, session_id="task:" + tid,
                           goal=task["goal"], grant_id="", tid=tid, status="queued",
                           created_ms=stamp, updated_ms=stamp, last_error="", origin=origin,
                           source_where=context.where_key if origin == "management" else task["where_key"], message_id=message_id,
                           request_goal=request_goal, request_step=request_step,
                           tool_names=[n for n, spec in context.grants.items() if context.permits(spec)])
                conn.execute("UPDATE tasks SET self_continue=1 WHERE tid=?", (tid,))
                conn.execute("INSERT INTO meta(key,value,updated_ms) VALUES(?,?,?)",
                             (KEY_PREFIX + run_id, json.dumps(run, ensure_ascii=False), stamp))
                # Context is reconstructed from current trusted policy on every run.
        except BaseException:
            _CHAT_CONTEXTS.pop(run_id, None)
            raise
    return run


def matching_chat_request(context: Any, message_id: str, goal: str, step: str) -> dict[str, Any] | None:
    for run in _decode(db.rows("SELECT value FROM meta WHERE key GLOB ?", (KEY_PREFIX + "*",))):
        if (run.get("origin") == "chat" and run["owner"] == context.actor
                and run.get("source_where") == context.where_key and run.get("message_id") == message_id
                and run.get("request_goal") == goal and run.get("request_step") == step):
            return run
    return None


def chat_context(run_id: str) -> Any:
    # Published before commit; consumers first read the committed run. No DB/lock inversion.
    return _CHAT_CONTEXTS.get(run_id)


def resume_chat(run: dict[str, Any], context: Any) -> dict[str, Any]:
    from . import task_scene, tasks
    current = get(run["id"])
    if not current or current.get("origin") != "chat" or current["owner"] != context.actor or current["status"] not in ("queued", "paused"):
        raise PermissionError("任务不可恢复；未知结果必须先人工核对")
    tasks.require_owned(current["tid"], context)
    task_scene.control(current["tid"], "resume")
    return get(run["id"])


def update(run_id: str, **fields: Any) -> dict[str, Any]:
    """只改白名单字段；终态记录不会被改回 queued/running（已结束的不复活）。"""

    run_id = _run_id(run_id)
    unknown = set(fields) - WRITABLE
    if unknown:
        raise ValueError(f"不能改这些字段：{sorted(unknown)}")
    clean: dict[str, Any] = {}
    if "status" in fields:
        status = str(fields["status"] or "")
        if status not in STATUSES:
            raise ValueError(f"不认识的状态：{status}")
        clean["status"] = status
    if "goal" in fields:
        clean["goal"] = _text(fields["goal"], "goal", MAX_GOAL, required=True)
    if "last_error" in fields:
        clean["last_error"] = _text(fields["last_error"], "last_error", MAX_ERROR)

    now = now_ms()
    key = KEY_PREFIX + run_id
    with db.tx() as conn:
        row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        current = _clean(json.loads(row["value"])) if row is not None else None
        if current is None:
            raise KeyError(f"没有这条工作：{run_id}")
        if current["status"] in TERMINAL and clean.get("status") not in (None, current["status"]):
            clean.pop("status", None)  # 已结束就不复活，只允许补记原因
            if not clean:
                return current
        if current["status"] in ("waiting", "pausing", "paused", "stopping") and clean.get("status") in ("queued", "running", "completed"):
            # Only explicit resume/wakeup may leave these states.

            # 已经在停：真实线程还没退干净，不能被后续 done 覆盖成完成/在跑，只有专用 stopped 收口。
            clean.pop("status")
            if not clean:
                return current
        current.update(clean)
        current["updated_ms"] = now
        conn.execute("UPDATE meta SET value = ?, updated_ms = ? WHERE key = ?",
                     (json.dumps(current, ensure_ascii=False), now, key))
    return current


def stop(run_id: str) -> dict[str, Any]:
    """喊停这一件活。

    - queued/paused/error/unknown：本来没在跑，直接 stopped；
    - running：只标 stopping —— 真实线程还在跑，等它退出后由 runtime 收口成 stopped；
    - 已经在停/已结束：原样返回。
    返回体额外带 `stopped: bool`（True 才是真停了），不写进存储。
    """

    now = now_ms()
    key = KEY_PREFIX + _run_id(run_id)
    with db.tx() as conn:
        row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        current = _clean(json.loads(row["value"])) if row is not None else None
        if current is None:
            raise KeyError(f"没有这条工作：{run_id}")
        status = current["status"]
        if status in TERMINAL or status == "stopping":
            return {**current, "stopped": status == "stopped"}
        # 一个事务里读原状态再写，避免 stop 和 tick 把 running 直接压成 stopped。
        current["status"] = "stopping" if status in ("running", "pausing") else "stopped"
        current["updated_ms"] = now
        conn.execute("UPDATE meta SET value = ?, updated_ms = ? WHERE key = ?",
                     (json.dumps(current, ensure_ascii=False), now, key))
    return {**current, "stopped": current["status"] == "stopped"}


def recover() -> int:
    """启动一次性收口：上个进程留下的 running/stopping 标成 unknown，等人工核对，绝不自动接着跑。

    进程崩在工具执行和 checkpoint 之间时，副作用可能已经发生；会话归档完整也不能
    证明上个动作没执行过，所以只有 queued（还没开始）才算能安全续。
    """

    now = now_ms()
    changed = 0
    with CHAT_LOCK, db.tx() as conn:
        rows = conn.execute("SELECT key, value FROM meta WHERE key GLOB ?",
                            (KEY_PREFIX + "*",)).fetchall()
        for row in rows:
            try:
                current = _clean(json.loads(row["value"]))
            except (TypeError, ValueError):
                continue
            if not current:
                continue
            if current["status"] in ("running", "stopping", "pausing"):
                current["status"] = "unknown"
                current["last_error"] = UNKNOWN_AFTER_CRASH
            else:
                continue
            current["updated_ms"] = now
            conn.execute("UPDATE meta SET value = ?, updated_ms = ? WHERE key = ?",
                         (json.dumps(current, ensure_ascii=False), now, row["key"]))
            changed += 1
    return changed
