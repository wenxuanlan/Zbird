"""持久技能执行器：只从明确的判断点续办，不重放任何已登记动作。"""
from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from threading import Lock
from uuid import uuid4

from . import db, execution, skill_flow, work_grants
from .outbound_gate import GateClosed
from .paths import get_paths
from .skill_flow import simulate, validate
from .textutil import now_ms

IMAGE_SOURCE = "org.zhuniao.image-generation"
_SCOPE = "actor=? AND where_key=? AND workspace=? AND origin=?"
_ACTIVE_LOCK = Lock()
_ACTIVE: set[str] = set()
_INTERRUPTED = "执行中断，不能自动重放。"
_UNKNOWN = "已开始调用，尚不能确认结果；请先核实，不要重试。"
_STEP_FAILED = "工具未成功，流程已停止。"
_DISABLED = "技能已停用或指定版本不存在。"


def _builtin_handler(name):
    from .tools import basic, media, workspace

    if name == "current_time":
        return basic.current_time
    if name in skill_flow.SEND_TOOLS:
        return getattr(media, name)
    return getattr(workspace, name)


def is_flow_tool(name, spec) -> bool:
    """静态依赖核验和执行共用身份规则；这本身不是授权。"""
    if name not in skill_flow.TOOLS or spec is None or spec.name != name:
        return False
    if name in skill_flow.IMAGE_TOOLS:
        return spec.owner is not None and spec.source == IMAGE_SOURCE
    handler = _builtin_handler(name)
    return spec.owner is None and spec.handler is handler and spec.source == handler.__module__


def _spec(name, ctx):
    from .tools import TOOLS

    spec = TOOLS.get(name)
    if not is_flow_tool(name, spec) or ctx.grants.get(name) is not spec or not ctx.permits(spec):
        raise PermissionError("流程工具不可用或未获当前执行授权。")
    return spec


def _process_birth(pid: int) -> float:
    try:
        import psutil
    except ImportError:
        return 0
    try:
        return psutil.Process(pid).create_time()
    except psutil.NoSuchProcess:
        return -1
    except (psutil.Error, OSError):
        return 0


_OWNER_BIRTH = _process_birth(os.getpid())


def _owner_live(row) -> bool:
    pid = row["owner_pid"]
    if not pid:
        return False
    if pid == os.getpid():
        with _ACTIVE_LOCK:
            return row["owner_token"] in _ACTIVE
    birth = _process_birth(pid)
    if birth == -1 or (birth > 0 and row["owner_birth"] > 0 and birth != row["owner_birth"]):
        return False
    if birth > 0:
        return True
    # psutil 缺失时仅查询存活性；Windows 的 os.kill(pid, 0) 可能终止进程。
    if os.name == "nt":
        import _winapi

        try:
            handle = _winapi.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        except OSError as exc:
            return getattr(exc, "winerror", None) != 87
        try:
            return _winapi.WaitForSingleObject(handle, 0) != _winapi.WAIT_OBJECT_0
        finally:
            _winapi.CloseHandle(handle)
    try:
        os.kill(pid, 0)  # POSIX：不发信号
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


def _canonical(path) -> str:
    return os.path.normcase(str(Path(path).resolve()))


def _scope(ctx, *, active=False) -> tuple[str, str, str, str]:
    if not isinstance(ctx, execution.ExecutionContext):
        raise ValueError("缺少真实执行上下文。")
    workspace = _canonical(ctx.file_policy.workspace)
    if active:
        work_grants.require(ctx.file_policy)
        if workspace != _canonical(get_paths().workspace_dir):
            raise PermissionError("工作区已变更，不能继续本次技能。")
    label = execution.principal_label(ctx, register=True)
    if label:
        origin = "principal:" + label + ":" + ctx.file_policy.generation
    else:
        origin = "child:" + ctx.id if ctx.memory_scope == "none" or ctx.depth > 0 else ctx.skill_origin
        if origin.startswith("principal:"):
            raise PermissionError("无效的技能归属。")
    return ctx.actor, ctx.where_key, workspace, origin


def _scope_filter(scope):
    # Preserve the actual input on each row. Do not wildcard the address of legacy runs.
    if scope[3].startswith("principal:"):
        return "workspace=? AND origin=?", scope[2:]
    return _SCOPE, scope


def _identifier(value, field, *, optional=False):
    if (not isinstance(value, str) or len(value) > 240 or
            (not optional and not value.strip())):
        raise ValueError(f"{field} 请填有效文本编号。")
    return value


def _get(conn, run_id, scope=None):
    sql = "SELECT * FROM skill_runs WHERE run_id=?"
    params = (run_id,)
    if scope is not None:
        clause, selector = _scope_filter(scope)
        sql += " AND " + clause
        params += selector
    row = conn.execute(sql, params).fetchone()
    return dict(row) if row is not None else None


def _require_run(conn, run_id, scope):
    row = _get(conn, run_id, scope)
    if row is None:
        raise ValueError("当前执行主体没有这个技能运行。")
    return row


def _terminal(row, *, persist=None):
    """只读路径给出保守的中断状态，不需要为查询写库。"""
    if row["status"] != "running" or _owner_live(row):
        return row
    fields = _interrupt_fields(row)
    if persist is not None:
        _settle_interrupted(persist, row, fields)
    return {**row, **fields}


def _interrupt_fields(row):
    pending = bool(row["pending_tool"])
    return {"status": "unknown" if pending else "failed", "error": _UNKNOWN if pending else _INTERRUPTED,
            "error_code": "skill_effect_unknown" if pending else "skill_interrupted"}


def _settle_interrupted(conn, row, fields):
    if row["pending_tool"]:
        conn.execute("""UPDATE skill_run_steps SET status='unknown', finished_ms=?
                        WHERE run_id=? AND step=? AND status='started'""",
                     (now_ms(), row["run_id"], row["step"]))
    _update(conn, row["run_id"], **fields, pending_tool="", owner_pid=0, owner_birth=0, owner_token="")


def _result(row, *, just_emitted=False, replayed=False, current=False):
    data = {key: row[key] for key in ("run_id", "skill_id", "revision", "status", "step", "error")}
    data.update(output=json.loads(row["output"]), emitted=bool(row["emitted"]), just_emitted=just_emitted)
    code = row["error_code"]
    if code:
        if code not in execution.UNKNOWN_CODES or current:
            data["error_code"] = code
        else:
            data["recorded_error_code"] = code
    if replayed:
        data["replayed"] = True
    return data


def _summary(row):
    row = _terminal(row)
    data = {key: row[key] for key in ("run_id", "skill_id", "revision", "status", "step", "updated_ms", "error")}
    data["emitted"] = bool(row["emitted"])
    return data


def _summaries(limit, *, skill_id="", scope=None):
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("运行摘要数量须在 1 到 100 之间。")
    filters, args = [], ()
    if skill_id:
        filters.append("skill_id=?")
        args += (skill_id,)
    if scope is not None:
        clause, selector = _scope_filter(scope)
        filters.append(clause)
        args += selector
    clause = " WHERE " + " AND ".join(filters) if filters else ""
    return [_summary(row) for row in db.rows(
        """SELECT run_id,skill_id,revision,status,step,updated_ms,emitted,error,
           owner_pid,owner_birth,owner_token,pending_tool FROM skill_runs""" + clause +
        " ORDER BY updated_ms DESC,run_id LIMIT ?", (*args, limit),
    )]


def summaries(skill_id, limit=20) -> list[dict]:
    """管理页跨来源只读摘要；不加载输入、判断材料或工具正文。"""
    return _summaries(limit, skill_id=_identifier(skill_id, "skill_id"))


def _update(conn, run_id, **fields):
    # 字段名只来自执行器本身，外部 JSON 作为值绑定。
    fields["updated_ms"] = now_ms()
    return conn.execute("UPDATE skill_runs SET " + ",".join(f"{key}=?" for key in fields) + " WHERE run_id=?",
                        (*fields.values(), run_id))


def _duplicate(conn, scope, request_id, action, *, skill_id, revision, run_id, persist=False):
    clause, selector = _scope_filter(scope)
    request = conn.execute("SELECT run_id,action FROM skill_run_requests WHERE " + clause + " AND request_id=?",
                           (*selector, request_id)).fetchone()
    if request:
        row = _require_run(conn, request["run_id"], scope)
        if (request["action"] != action
                or (action == "run" and (row["skill_id"], row["revision"]) != (skill_id, revision))
                or (action == "resume" and row["run_id"] != run_id)):
            raise ValueError("同一执行主体的 request_id 已用于另一运行操作，请换编号。")
        return _terminal(row, persist=conn if persist else None)
    return None


def _request(conn, scope, request_id, run_id, action):
    conn.execute("""INSERT INTO skill_run_requests
                    (actor,where_key,workspace,origin,request_id,run_id,action) VALUES (?,?,?,?,?,?,?)""",
                 (*scope, request_id, run_id, action))


def _enabled(conn, skill_id, revision):
    return conn.execute("""SELECT 1 FROM personal_skills s JOIN skill_versions v USING(skill_id)
                           WHERE s.skill_id=? AND v.revision=? AND s.state='active'""",
                        (skill_id, revision)).fetchone() is not None


def _checkpoint(ctx, check, scope):
    check()
    ctx.budget.check()
    if _scope(ctx, active=True) != scope:
        raise PermissionError("执行主体或工作区已变更。")


def _fail_code(exc):
    if isinstance(exc, execution.BudgetExceeded):
        return "本次执行已取消或预算已到期。", "execution_budget_exhausted"
    if isinstance(exc, (PermissionError, GateClosed)):
        return "执行权限或工作区已变更，流程已停止。", "execution_capability_denied"
    return "流程检查或材料解析失败，未启动此步骤。", "skill_step_rejected"


def _finish(conn, row, status, *, error="", error_code="", **fields):
    _update(conn, row["run_id"], status=status, error=error, error_code=error_code,
            pending_tool="", owner_pid=0, owner_birth=0, owner_token="", **fields)
    return _get(conn, row["run_id"])


def _record_unavailable(row, *, just_emitted, fields=None, live_unknown=""):
    code = live_unknown or "skill_record_unavailable"
    fallback = {**row, **(fields or {}), "status": "unknown" if fields else "failed",
                "error": "运行记录暂不可写，不能自动重放；请先核实。", "error_code": code}
    return _result(fallback, just_emitted=just_emitted, current=bool(live_unknown))


def _drive(row, flow, ctx, scope, dispatch, check):
    run_id = row["run_id"]
    inputs, values = json.loads(row["inputs"]), json.loads(row["materials"])
    just_emitted = False
    while row["cursor"] < len(flow.nodes):
        index = row["cursor"]
        node = flow.nodes[index]
        step, tool = node["id"], node.get("tool", "")
        try:
            instruction, data = flow.instruction(index, inputs, values)
            if instruction == "tool":
                # Values in the engine are never shared with the actual tool.
                args = json.loads(skill_flow.dumps(data))
                if tool in skill_flow.SEND_TOOLS and execution.job_owner(ctx) is None:
                    local = args["where"] == "local:desktop"
                    from_local = ctx.where_key == "local:desktop"
                    if (local and not from_local) or (tool == "send_image" and local != from_local):
                        raise PermissionError("桌面图片和桌面收件窗口不可越过来源边界。")
            else:
                _checkpoint(ctx, check, scope)
            if instruction == "ask":
                ask_output = skill_flow.dumps(data)
        except Exception as exc:
            error, code = _fail_code(exc)
            try:
                with db.tx() as conn:
                    return _result(_finish(conn, row, "failed", step=step, error=error, error_code=code),
                                   just_emitted=just_emitted)
            except sqlite3.Error:
                return _record_unavailable(row, just_emitted=just_emitted)

        try:
            with db.tx() as conn:
                if not _enabled(conn, row["skill_id"], row["revision"]):
                    return _result(
                        _finish(conn, row, "failed", step=step, error=_DISABLED, error_code="skill_disabled"),
                        just_emitted=just_emitted,
                    )
                if instruction == "ask":
                    return _result(_finish(conn, row, "waiting", step=step, output=ask_output),
                                   just_emitted=just_emitted)
                if instruction == "jump":
                    if data == len(flow.nodes):
                        return _result(_finish(conn, row, "completed", cursor=data, step=step),
                                       just_emitted=just_emitted)
                    _update(conn, run_id, step=step, cursor=data)
                    row = _get(conn, run_id)
                    continue
                _update(conn, run_id, step=step, pending_tool=tool)
                conn.execute("""INSERT INTO skill_run_steps (run_id,step,tool,status,started_ms)
                                VALUES (?,?,?,'started',?)""", (run_id, step, tool, now_ms()))
        except sqlite3.Error:
            return _record_unavailable(row, just_emitted=just_emitted)

        raw = None
        try:
            # 等待登记事务后再做预算、宿主、权限检查，避免等锁期间撤权或到期。
            _checkpoint(ctx, check, scope)
            spec = _spec(tool, ctx)
            with db.ro() as conn:
                if not _enabled(conn, row["skill_id"], row["revision"]):
                    raise PermissionError(_DISABLED)
        except Exception as exc:
            error, code = _fail_code(exc)
            receipt = {"ok": False, "text": error, "payload": None, "emitted": False}
            outcome = "failed"
        else:
            try:
                raw = dispatch(spec, args, context=ctx)
                receipt = skill_flow.tool_receipt(raw)
                outcome, code = skill_flow.receipt_status(tool, receipt, stage=raw.get("stage", ""))
            except Exception:
                receipt = {"ok": False, "text": _UNKNOWN, "payload": None,
                           "emitted": isinstance(raw, dict) and raw.get("emitted") is True}
                outcome = "unknown"
                code = "qq_result_unknown" if tool in skill_flow.SEND_TOOLS else "skill_effect_unknown"
            error = _UNKNOWN if outcome == "unknown" else _STEP_FAILED if outcome == "failed" else ""

        just_emitted |= receipt["emitted"]
        if outcome == "unknown" and tool in skill_flow.SEND_TOOLS and args.get("where") == "local:desktop":
            code = "local_result_unknown"
        live_unknown = code if code in execution.UNKNOWN_CODES else ""
        emitted = bool(row["emitted"]) or receipt["emitted"]
        values[step] = receipt
        output = skill_flow.dumps(receipt)
        try:
            encoded_values = skill_flow.dumps(values, max_bytes=8 * 2**20)
        except ValueError:
            # 当前工具回执仍保留，包括已发事实；聚合材料过大时不继续下一工具。
            encoded_values = row["materials"]
            if outcome == "completed":
                outcome, code, error = "failed", "skill_material_limit", "流程中间材料过大，未继续执行。"

        fields = dict(step=step, output=output, materials=encoded_values, emitted=int(emitted))
        try:
            with db.tx() as conn:
                conn.execute("""UPDATE skill_run_steps SET status=?,emitted=?,finished_ms=?
                                WHERE run_id=? AND step=? AND status='started'""",
                             (outcome, int(receipt["emitted"]), now_ms(), run_id, step))
                if outcome != "completed":
                    return _result(_finish(conn, row, outcome, error=error, error_code=code, **fields),
                                   just_emitted=just_emitted, current=bool(live_unknown))
                if index + 1 == len(flow.nodes):
                    return _result(_finish(conn, row, "completed", cursor=index + 1, **fields),
                                   just_emitted=just_emitted)
                _update(conn, run_id, cursor=index + 1, pending_tool="", **fields)
                row = _get(conn, run_id)
        except sqlite3.Error:
            return _record_unavailable(row, just_emitted=just_emitted, fields=fields, live_unknown=live_unknown)

    with db.tx() as conn:
        return _result(_finish(conn, row, "completed"), just_emitted=just_emitted)


def _read_skill(skill_id, revision, ctx):
    from . import skills

    skill = skills.read_skill(skill_id, revision)
    if not skill or skill["state"] != "active":
        raise ValueError(_DISABLED)
    flow = skill_flow.compile_flow(skill.get("workflow", []))
    if not flow.nodes:
        raise ValueError("这个版本没有可执行流程。")
    if skill["verification"] == "failed":
        raise ValueError("此版的合成试跑失败，先核对步骤与样本再修订。")
    # 先查整条流程，避免明知不能发送仍花费绘画资源。每一步启动前还会重查。
    for name in flow.dependencies:
        _spec(name, ctx)
    if skill["missing"]:
        raise ValueError("技能缺少依赖：" + "、".join(skill["missing"])[:160])
    for name in skill.get("declared_dependencies", ()):
        if name not in ctx.grants or not ctx.permits(ctx.grants[name]):
            raise PermissionError("未获当前依赖授权。")
    return skill, flow


def execute(action, *, ctx, dispatch, check, skill_id="", revision=None, run_id="", request_id="",
            inputs=None, answer=None, step="") -> dict:
    """按当前真实上下文执行；只读和重入不冒充本次实际发出。"""
    if action not in ("run", "resume", "cancel", "status", "runs"):
        raise ValueError("未知技能运行操作。")
    scope = _scope(ctx, active=True)
    if action == "runs":
        return {"items": _summaries(20, skill_id=_identifier(skill_id, "skill_id", optional=True), scope=scope)}
    if action != "run":
        _identifier(run_id, "run_id")
    if action == "status":
        with db.ro() as conn:
            return _result(_terminal(_require_run(conn, run_id, scope)))
    if action == "cancel":
        with db.tx() as conn:
            row = _terminal(_require_run(conn, run_id, scope), persist=conn)
            if row["status"] == "waiting":
                row = _finish(conn, row, "cancelled")
            return _result(row)

    _identifier(request_id, "request_id")
    if action == "run":
        _identifier(skill_id, "skill_id")
        if type(revision) is not int or not 1 <= revision < 2**63:
            raise ValueError("run 请明确指定正整数 revision。")
    duplicate_args = dict(action=action, skill_id=skill_id, revision=revision, run_id=run_id)
    # 优先查重。并发的不同续办键也只针对本调用初次观察到的等待点；不越过下一个判断。
    with db.ro() as conn:
        conn.execute("BEGIN")
        if (old := _duplicate(conn, scope, request_id, **duplicate_args)) is not None:
            return _result(old, replayed=True)
        if action == "resume":
            seen = _require_run(conn, run_id, scope)
    if action == "run":
        if inputs is not None and not isinstance(inputs, dict):
            raise ValueError("运行 inputs 请填 JSON 对象。")
        encoded_inputs = skill_flow.dumps({} if inputs is None else inputs)
        skill, flow = _read_skill(skill_id, revision, ctx)
        revision, run_id = skill["revision"], uuid4().hex
    else:
        _identifier(step, "step", optional=True)
        if answer is None:
            raise ValueError("resume 请提供明确的 JSON answer。")
        encoded_answer = skill_flow.dumps(answer)

    # 只有实际占有此次推进的线程维护活动标记。同进程并发不能互相移除标记。
    owner = uuid4().hex
    owns_run = False
    try:
        with db.tx() as conn:
            if (old := _duplicate(conn, scope, request_id, persist=True, **duplicate_args)) is not None:
                return _result(old, replayed=True)
            if action == "run":
                if not _enabled(conn, skill_id, revision):
                    raise ValueError(_DISABLED)
                conn.execute("""INSERT INTO skill_runs
                    (run_id,skill_id,revision,actor,where_key,workspace,origin,status,owner_pid,owner_birth,
                     owner_token,inputs,updated_ms) VALUES (?,?,?,?,?,?,?,'running',?,?,?,?,?)""",
                    (run_id, skill_id, revision, *scope, os.getpid(), _OWNER_BIRTH, owner, encoded_inputs, now_ms()))
            else:
                row = _terminal(_require_run(conn, run_id, scope), persist=conn)
                if row["status"] != "waiting":
                    _request(conn, scope, request_id, run_id, action)
                    return _result(row, replayed=True)
                if (seen["status"] != "waiting" or seen["cursor"] != row["cursor"]
                        or (step != row["step"] if step else row["answered"] > 0)):
                    raise ValueError("等待的判断点已变更或未明确指定；请用 status 核对后在 resume 中填写 step。")
                if not _enabled(conn, row["skill_id"], row["revision"]):
                    _request(conn, scope, request_id, run_id, action)
                    return _result(_finish(conn, row, "failed", error=_DISABLED, error_code="skill_disabled"))
                values = json.loads(row["materials"])
                values[row["step"]] = json.loads(encoded_answer)
                _update(conn, run_id, status="running", cursor=row["cursor"] + 1, output=encoded_answer,
                        answered=row["answered"] + 1,
                        materials=skill_flow.dumps(values, max_bytes=8 * 2**20),
                        owner_pid=os.getpid(), owner_birth=_OWNER_BIRTH, owner_token=owner)
            _request(conn, scope, request_id, run_id, action)
            row = _get(conn, run_id)
            with _ACTIVE_LOCK:
                _ACTIVE.add(owner)
                owns_run = True
        if action == "resume":
            try:
                _, flow = _read_skill(row["skill_id"], row["revision"], ctx)
                _checkpoint(ctx, check, scope)
            except Exception as exc:
                error, code = _fail_code(exc)
                with db.tx() as conn:
                    return _result(_finish(conn, row, "failed", error=error, error_code=code))
        return _drive(row, flow, ctx, scope, dispatch, check)
    except BaseException:
        if owns_run:
            try:
                with db.tx() as conn:
                    row = _get(conn, run_id)
                    if row and row["status"] == "running" and row["owner_token"] == owner:
                        _settle_interrupted(conn, row, _interrupt_fields(row))
            except Exception:
                pass  # 下一次读取仍能识别孤立运行，不能把控制信号改成重试。
        raise
    finally:
        if owns_run:
            with _ACTIVE_LOCK:
                _ACTIVE.discard(owner)
