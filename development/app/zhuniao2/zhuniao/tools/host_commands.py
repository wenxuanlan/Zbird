"""宿主命令工具；执行身份与许可由执行上下文提供。"""

from __future__ import annotations

from typing import Any

from .. import execution, host_commands
from . import TOOLS, Param, register

HOST_COMMAND_TOOLS = ("run_command", "command_status", "cancel_command")
"""三个危险工具的名字；textutil 与测试都按这个名字集合脱敏/断言。"""

_DENIED = "execution_capability_denied"


def _gate(name: str) -> str:
    """登记处之外的第二次检查；返回拒绝原因，空串表示放行。"""

    context = execution.current()
    if context is None:
        return "没有执行上下文，拒绝宿主命令操作。"
    actor = getattr(context, "actor", "")
    if not isinstance(actor, str) or not actor.strip():
        return "当前上下文没有有效执行身份，拒绝。"
    where_key = getattr(context, "where_key", "")
    if not isinstance(where_key, str) or (not where_key.strip() and execution.job_owner(context) is None
                                         and not execution.executor_id(context)):
        return "当前上下文没有会话标识，拒绝。"
    spec = TOOLS.get(name)
    if spec is None or not context.permits(spec):
        return "这个上下文没有拿到该工具的执行许可。"
    return ""


def _identity() -> tuple[str, str]:
    context = execution.current()
    return str(getattr(context, "actor", "")), str(getattr(context, "where_key", ""))


def _work_grant_id() -> str:
    """当前上下文若来自 `/工作授权`，返回 grant id；普通人工批准路径返回空串。"""

    context = execution.current()
    source = str(getattr(context, "approval_source", "") or "")
    prefix = execution.WORK_GRANT_PREFIX
    return source[len(prefix):] if source.startswith(prefix) else ""


@register(
    "run_command",
    "直接运行宿主 PowerShell 命令，按当前 Windows 账户执行；返回作业号供查询或取消。",
    [
        Param("command", "string", "完整命令原文，原样执行", True),
        Param("cwd", "string", "任意已存在工作目录，留空用默认目录", False),
        Param("timeout_s", "int", "超时秒数，正整数", False, 300),
    ],
    scope="宿主命令",
    danger=True,
    tags=("host", "danger", "command"),
)
def run_command(command: str, cwd: str = "", timeout_s: int = 300) -> dict[str, Any]:
    bad = _gate("run_command")
    if bad:
        return {"ok": False, "text": bad, "payload": None, "error_code": _DENIED}
    actor, where_key = _identity()
    grant_id = _work_grant_id()
    if grant_id:
        return host_commands.execute_authorized(command, cwd, actor=actor, where_key=where_key,
                                                grant_id=grant_id, timeout_s=timeout_s)
    return host_commands.execute(command, cwd, actor=actor, where_key=where_key, timeout_s=timeout_s)


@register(
    "command_status",
    "查一条宿主命令作业的状态（running/exitcode/timeout/cancelled/failed）和输出尾部（已脱敏）。",
    [Param("jid", "string", "作业号，启动回执里给的", True)],
    scope="宿主命令",
    danger=True,
    tags=("host", "danger", "command"),
)
def command_status(jid: str) -> dict[str, Any]:
    bad = _gate("command_status")
    if bad:
        return {"ok": False, "text": bad, "payload": None, "error_code": _DENIED}
    actor, where_key = _identity()
    return host_commands.status(jid, actor=actor, where_key=where_key)


@register(
    "cancel_command",
    "取消一条还在跑的宿主命令作业：终止整个进程组并等组内进程归零。",
    [Param("jid", "string", "作业号", True)],
    scope="宿主命令",
    danger=True,
    tags=("host", "danger", "command"),
)
def cancel_command(jid: str) -> dict[str, Any]:
    bad = _gate("cancel_command")
    if bad:
        return {"ok": False, "text": bad, "payload": None, "error_code": _DENIED}
    actor, where_key = _identity()
    return host_commands.cancel(jid, actor=actor, where_key=where_key)
