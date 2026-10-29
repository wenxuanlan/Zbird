"""独立的工作授权底座：谁、在哪个会话、按什么目标约束、能用哪些工具、到何时为止。

记录落在现有 SQLite 的 meta 表（固定命名空间 + uuid id），每次使用都重新读库校验；
重启后仍有效，撤销幂等。

只有可信管理入口（后续管理页 / QQ 主人入口）才能调用 issue / revoke。本模块不是 LLM
工具，不得注册进 tools；模型或插件传来的位置参数/工具名不能改变 owner / session_id
身份，身份只能由入口自己填。

scope_note 是给授权人看的目标约束，不是 OS 沙箱：一般 PowerShell 无法靠 cwd 或命令
字符串过滤限制宿主进程实际能碰到什么。命令按当前 Windows 账户执行；
host_full_account_ack 仅保留旧记录兼容，不再是额外门槛。真实归属与有效授权仍须校验。

记录和 scope_note 不写日志、不写 mirror，避免敏感范围外泄。
"""

from __future__ import annotations

import json
import uuid
from typing import Any

from . import db
from .textutil import HOST_COMMAND_TOOLS, WORKSPACE_TOOLS, now_ms as _now_ms

#: meta 键固定命名空间，后接 uuid4 hex；list 用同一前缀扫描。
KEY_PREFIX = "work_authorization:"

#: 授权上限 24 小时；到期由 require 现场判断，不在写路径自动续期。
MAX_TTL_MS = 24 * 60 * 60 * 1000

#: 明确允许的额外工具。除此之外一律拒绝，不因工具注册表出现新 danger 而自动放行。
#: 续聊三件套与可恢复上下文的实际注册名（2026-10-24 负责人确认）；任务工具取
#: tools/task_tools.py 实际注册名。restore/回滚类上下文工具只留给管理入口，不在此处，
#: 避免模型自己回滚丢进度；resume_task 会把引擎递归再跑一轮，也不放行；start_task 未获授权。
EXTRA_TOOLS = frozenset({
    "current_time", "web_search", "web_read", "spawn_subagent",
    "message_subagent", "read_subagent", "stop_subagent",
    "compress_context", "read_context_archive",
    "my_tasks", "task_progress", "advance_task", "finish_task", "give_up_task",
})
ALLOWED_TOOLS = frozenset(WORKSPACE_TOOLS) | frozenset(HOST_COMMAND_TOOLS) | EXTRA_TOOLS

_FIELDS = ("id", "owner", "session_id", "scope_note", "tools", "issued_ms",
           "expires_ms", "revoked_ms", "host_full_account_ack")


def _identity(field: str, value: Any) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 128:
        raise ValueError(f"{field} 必须是非空且不超过 128 字符的字符串")
    return value


def _scope_note(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("scope_note 必须是字符串")
    note = value.strip()
    if not note or len(note) > 2000:
        raise ValueError("scope_note 必须非空且不超过 2000 字符")
    return note


def _tools(value: Any) -> list[str]:
    if not isinstance(value, list) or not value:
        raise ValueError("tools 必须是非空 list[str]")
    if any(not isinstance(name, str) for name in value):
        raise ValueError("tools 必须全部是字符串")
    if len(set(value)) != len(value):
        raise ValueError("tools 不允许重复")
    unknown = sorted(set(value) - ALLOWED_TOOLS)
    if unknown:
        raise ValueError("tools 含未白名单工具: " + ", ".join(unknown))
    return list(value)


def _expires(value: Any, now: int) -> int:
    # type(...) is int 同时拒绝 bool（True/False 是 int 子类）。
    if type(value) is not int:
        raise ValueError("expires_ms 必须是整数毫秒，不接受布尔值")
    if value <= now:
        raise ValueError("expires_ms 必须晚于当前时间")
    if value > now + MAX_TTL_MS:
        raise ValueError("expires_ms 不得超过当前时间 + 24 小时")
    return value


def _ack(value: Any, tools: list[str]) -> bool:
    if not isinstance(value, bool):
        raise ValueError("host_full_account_ack 必须是布尔值")
    return value


def _key(grant_id: Any) -> str:
    if not isinstance(grant_id, str) or not grant_id or len(grant_id) > 128:
        raise ValueError("grant_id 非法")
    return KEY_PREFIX + grant_id


def _decode(raw: Any) -> dict[str, Any] | None:
    try:
        record = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return record if isinstance(record, dict) else None


def _copy(record: dict[str, Any]) -> dict[str, Any]:
    out = {field: record.get(field) for field in _FIELDS}
    out["tools"] = list(out.get("tools") or [])
    return out


def issue(
    *,
    owner: str,
    session_id: str,
    scope_note: str,
    tools: list[str],
    expires_ms: int,
    host_full_account_ack: bool = False,
) -> dict[str, Any]:
    """新建一条授权并原子写入 meta；不会延长任何旧授权。"""

    owner = _identity("owner", owner)
    session_id = _identity("session_id", session_id)
    scope_note = _scope_note(scope_note)
    tool_list = _tools(tools)
    now = _now_ms()
    expires_ms = _expires(expires_ms, now)
    ack = _ack(host_full_account_ack, tool_list)

    grant_id = uuid.uuid4().hex
    record = {
        "id": grant_id,
        "owner": owner,
        "session_id": session_id,
        "scope_note": scope_note,
        "tools": tool_list,
        "issued_ms": now,
        "expires_ms": expires_ms,
        "revoked_ms": None,
        "host_full_account_ack": ack,
    }
    with db.tx() as conn:
        conn.execute(
            "INSERT INTO meta(key, value, updated_ms) VALUES(?,?,?)",
            (KEY_PREFIX + grant_id, json.dumps(record, ensure_ascii=False), now),
        )
    return _copy(record)


def get(grant_id: str) -> dict[str, Any] | None:
    """按 id 读一条授权；不存在或记录损坏返回 None。身份校验走 require。"""

    try:
        key = _key(grant_id)
    except ValueError:
        return None
    record = _decode(db.meta_get(key))
    return _copy(record) if record else None


def list_grants(owner: str, session_id: str) -> list[dict[str, Any]]:
    """只列同一 owner + session 的授权；没有则空列表。"""

    owner = _identity("owner", owner)
    session_id = _identity("session_id", session_id)
    out: list[dict[str, Any]] = []
    # GLOB 只用 * 通配，前缀里的 `_` 不会被当成通配符。
    for row in db.rows("SELECT value FROM meta WHERE key GLOB ?", (KEY_PREFIX + "*",)):
        record = _decode(row.get("value"))
        if record and record.get("owner") == owner and record.get("session_id") == session_id:
            out.append(_copy(record))
    out.sort(key=lambda item: (int(item.get("issued_ms") or 0), str(item.get("id") or "")))
    return out


def revoke(grant_id: str, *, owner: str, session_id: str) -> dict[str, Any]:
    """撤销一条授权；已撤销再撤返回原记录。错 owner/session 不改记录也不透露存在性。"""

    if not isinstance(owner, str) or not isinstance(session_id, str):
        raise PermissionError("授权不存在或无权撤销")
    try:
        key = _key(grant_id)
    except ValueError as exc:
        raise PermissionError("授权不存在或无权撤销") from exc
    now = _now_ms()
    with db.tx() as conn:
        row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        record = _decode(row["value"]) if row else None
        if not record or record.get("owner") != owner or record.get("session_id") != session_id:
            raise PermissionError("授权不存在或无权撤销")
        if record.get("revoked_ms") is None:
            record["revoked_ms"] = now
            conn.execute(
                "UPDATE meta SET value=?, updated_ms=? WHERE key=?",
                (json.dumps(record, ensure_ascii=False), now, key),
            )
    return _copy(record)


def require(
    grant_id: str,
    *,
    owner: str,
    session_id: str,
    tool: str,
    now_ms: int | None = None,
) -> dict[str, Any]:
    """每次读库重检：未撤销、当前时间严格早于过期、归属一致、工具允许；否则 PermissionError。"""

    if not isinstance(owner, str) or not isinstance(session_id, str) or not isinstance(tool, str):
        raise PermissionError("授权校验不通过")
    moment = _now_ms() if now_ms is None else now_ms
    if type(moment) is not int:
        raise ValueError("now_ms 必须是整数毫秒")
    try:
        key = _key(grant_id)
    except ValueError as exc:
        raise PermissionError("授权校验不通过") from exc
    record = _decode(db.meta_get(key))
    if not record or record.get("owner") != owner or record.get("session_id") != session_id:
        raise PermissionError("授权校验不通过")
    if record.get("revoked_ms") is not None:
        raise PermissionError("授权已撤销")
    expires_ms = record.get("expires_ms")
    if type(expires_ms) is not int or moment >= expires_ms:
        raise PermissionError("授权已过期")
    if tool not in ALLOWED_TOOLS or tool not in (record.get("tools") or []):
        raise PermissionError("工具不在授权范围内")
    return _copy(record)
