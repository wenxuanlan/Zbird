"""只读任务看板：真实待处理积压 + 既有计划任务 + 异常关注。

不新建任务、不排调度、不把消息变成任务：积压来自 Loop 的队列快照（调用方在
owner 事件循环里取好再传进来），任务/异常一律只读既有表。DB 部分只在
threadpool 里跑一次往返，不在事件循环阻塞，也不逐任务扫 work_runs。
"""
from __future__ import annotations

import json
from typing import Any

from . import db, model_usage, tasks, task_scene, work_runs
from .chat_windows import NOTICE_ERRORS
from .textutil import now_ms, truncate

CHAT_LIMIT = 100
TASK_LIMIT = 100
SUBAGENT_LIMIT = 100
ATTENTION_LIMIT = 50
ATTENTION_DAYS = 5
_ATTENTION_MS = ATTENTION_DAYS * 24 * 60 * 60 * 1000
# 文案是给人看的：历史失败/未知只是发生过的记录，不能断言仍未解决。
ATTENTION_NOTE = "最近5天的既有事件记录：失败/未知不等于仍未解决，需人工核对。"

# 子代理存档：状态只认这七个；旧存档里的中文状态在读时归一，损坏一律 unknown。
_SUBAGENT_PREFIX = 'subagent_conversation:'
_SUBAGENT_STATUS = {
    '在干': 'running', '干完了': 'done', '算了': 'stopped', 'interrupted': 'stopped',
    'queued': 'queued', 'running': 'running', 'stopping': 'stopping',
    'stopped': 'stopped', 'done': 'done', 'error': 'error', 'unknown': 'unknown',
}
_SUBAGENT_RUNNING = ('queued', 'running', 'stopping')
_SUBAGENT_REVIEW = ('done',)
_SUBAGENT_ATTENTION = ('error', 'unknown')

_DEFAULT_CHECKPOINT = dict(next_step="", note="", blocked_reason="")
_DEFAULT_VERIFICATION = dict(status="unknown", evidence="", updated_ms=0)

# 只翻自己写入的稳定枚举码；任何其它文本（异常 body、别人的 progress 文案）都不外带。
_ATTENTION_TEXT = {
    **NOTICE_ERRORS,
    'context_budget_exceeded': '上下文预算不足',
    'llm': '模型调用失败',
    'llm_rate_limit': '模型服务限流（HTTP 429）',
    'unknown': '执行阶段出现异常',
}


def inbound_view(backlog: dict[str, Any] | None) -> dict[str, Any]:
    """队列不可用（没启动/已停）时明确 null 计数，而不是 0 假装没积压。"""
    if backlog is None:
        return dict(available=False, pending=None, running=None, running_batches=None,
                    oldest_wait_ms=None, chats=[], truncated=False)
    chats = list(backlog.get('chats') or [])
    oldest = backlog.get('oldest_wait_ms')
    return dict(available=True,
                pending=int(backlog.get('pending') or 0),
                running=int(backlog.get('running') or 0),
                running_batches=int(backlog.get('running_batches') or 0),
                oldest_wait_ms=None if oldest is None else int(oldest),
                chats=chats[:CHAT_LIMIT],
                truncated=len(chats) > CHAT_LIMIT)


def tables() -> dict[str, Any]:
    """一次读取任务/场景/异常；只在 threadpool 里调用，别在事件循环里跑。"""
    task_rows = db.rows(
        "SELECT * FROM tasks ORDER BY (status=?) DESC, updated_ms DESC, tid DESC LIMIT ?",
        (tasks.OPEN, TASK_LIMIT))
    total = int(db.scalar("SELECT COUNT(1) FROM tasks") or 0)
    tids = [task["tid"] for task in task_rows]
    runs = _runs()
    scenes = _scenes(tids)
    step_counts = _step_counts(tids)
    attention = _attention()
    items = [_view(task, runs.get(task["tid"]), scenes.get(task["tid"]),
                  step_counts.get(task["tid"], 0)) for task in task_rows]
    summaries = model_usage.for_tasks(tids)
    for item in items:
        item["usage"] = summaries.get(item["tid"], {})
    return dict(tasks=items, tasks_total=total, tasks_truncated=total > TASK_LIMIT,
                attention=attention["items"], attention_truncated=attention["truncated"],
                attention_window_days=ATTENTION_DAYS, attention_note=ATTENTION_NOTE,
                subagents=_subagents())


def _subagents() -> dict[str, Any]:
    """子代理有界摘要：两次查询（全库计数+100摘要），不逐条N+1、不暴露会话。"""

    # SQL中只投影摘要；prefix长22，SQLite从1计数，jid起点23、十六进制部分25。
    source = """WITH safe AS (
        SELECT key, updated_ms, CASE WHEN json_valid(value) THEN value ELSE '{}' END AS doc
        FROM meta WHERE key GLOB ?
    ), normalized AS (
        SELECT *, CASE
          WHEN length(substr(key,23)) != 34 OR substr(key,23,2) != 'sa'
            OR substr(key,25) GLOB '*[^0-9a-f]*'
            OR json_extract(doc,'$.jid') IS NOT substr(key,23) THEN 'unknown'
          WHEN json_extract(doc,'$.status') IN ('running','queued','stopping','done','stopped','error','unknown')
            THEN json_extract(doc,'$.status')
          WHEN json_extract(doc,'$.status')='在干' THEN 'running'
          WHEN json_extract(doc,'$.status')='干完了' THEN 'done'
          WHEN json_extract(doc,'$.status') IN ('算了','interrupted') THEN 'stopped'
          ELSE 'unknown' END AS state
        FROM safe
    ) """
    args = (_SUBAGENT_PREFIX + '*',)
    try:
        totals = db.one(source + """SELECT count(*) AS total,
            coalesce(sum(state IN ('running','queued','stopping')),0) AS running,
            coalesce(sum(state='done'),0) AS review,
            coalesce(sum(state IN ('error','unknown')),0) AS attention FROM normalized""", args)
        got = db.rows(source + """SELECT key, updated_ms, json_object(
            'jid',substr(key,23), 'status',state,
            'tid',CASE WHEN json_type(doc,'$.tid')='text' THEN substr(json_extract(doc,'$.tid'),1,64) ELSE '' END,
            'task',CASE WHEN json_type(doc,'$.task')='text' THEN substr(json_extract(doc,'$.task'),1,200) ELSE '' END,
            'result',CASE WHEN json_type(doc,'$.result')='text' THEN substr(json_extract(doc,'$.result'),1,2000) ELSE '' END,
            'reason',CASE WHEN json_type(doc,'$.reason')='text' THEN substr(json_extract(doc,'$.reason'),1,300) ELSE '' END,
            'tool_count',CASE WHEN json_type(doc,'$.tool_count')='integer'
                AND json_extract(doc,'$.tool_count')>=0 THEN json_extract(doc,'$.tool_count') ELSE NULL END
            ) AS value FROM normalized ORDER BY updated_ms DESC, key DESC LIMIT ?""",
                      (*args, SUBAGENT_LIMIT))
    except Exception:  # noqa: BLE001 - 读不到就明确不可用，不伪装成 0
        return dict(available=False, items=[],
                    counts=dict(running=None, review=None, attention=None), truncated=False)
    return dict(available=True, items=[_subagent_item(row) for row in got],
                counts={key: totals[key] for key in ('running', 'review', 'attention')},
                truncated=totals['total'] > SUBAGENT_LIMIT)


def _subagent_item(row: dict[str, Any]) -> dict[str, Any]:
    """单条坏记录只把自己标 unknown，不拖垮整张看板；字段一律安全类型。

    jid 必须和 key 对得上；旧存档没有 tool_count 就是 null（未知），不报 0。
    """

    key = row.get('key') if isinstance(row, dict) else None
    key = key if isinstance(key, str) else ''
    jid = key[len(_SUBAGENT_PREFIX):] if key.startswith(_SUBAGENT_PREFIX) else ''
    meta: dict[str, Any] = {}
    try:
        value = json.loads(row.get('value') or '') if isinstance(row, dict) else ''
    except (TypeError, ValueError):
        value = None
    if isinstance(value, dict):
        meta = value
    broken = not meta or not jid or str(meta.get('jid') or '') != jid
    status = _SUBAGENT_STATUS.get(str(meta.get('status') or '').strip(), 'unknown') if meta else 'unknown'
    if broken:
        status = 'unknown'  # 损坏/对不上的记录不伪装成正常
    raw_updated = row.get('updated_ms') if isinstance(row, dict) else None
    try:
        updated_ms = int(raw_updated if raw_updated not in (None, '') else (meta.get('updated_ms') or 0))
    except (TypeError, ValueError):
        updated_ms = 0
    tool_count = meta.get('tool_count')
    if type(tool_count) is not int or tool_count < 0:
        tool_count = None

    def text(name: str, limit: int) -> str:
        value = meta.get(name)
        return truncate(value if isinstance(value, str) else '', limit)

    return dict(jid=jid,
                tid=text('tid', 64),
                task=text('task', 200),
                status=status,
                updated_ms=updated_ms,
                result=text('result', 2000),
                tool_count=tool_count,
                reason=text('reason', 300))


def _runs() -> dict[str, dict[str, Any]]:
    """一次 meta 扫描取每个任务最新 run；判据与 task_scene.latest_run 一致。"""
    latest: dict[str, dict[str, Any]] = {}
    for run in work_runs._decode(db.rows("SELECT value FROM meta WHERE key GLOB ?",
                                         (work_runs.KEY_PREFIX + "*",))):
        tid = run.get("tid")
        if not isinstance(tid, str) or not tid:
            continue
        current = latest.get(tid)
        if current is None or _run_stamp(run) > _run_stamp(current):
            latest[tid] = run
    return latest


def _run_stamp(run: dict[str, Any]) -> tuple[int, str]:
    return int(run.get("created_ms") or 0), str(run.get("id") or "")


def _scenes(tids: list[str]) -> dict[str, tuple[dict[str, Any], bool]]:
    """返回 (scene, 是否损坏)。损坏不伪装成正常的空检查点，交给前端标未知。"""
    tids = [tid for tid in tids if isinstance(tid, str) and tid]
    if not tids:
        return {}
    marks = ",".join("?" for _ in tids)
    got = db.rows(f"SELECT key,value FROM meta WHERE key IN ({marks})",
                  tuple(task_scene.PREFIX + tid for tid in tids))
    scenes: dict[str, tuple[dict[str, Any], bool]] = {}
    for row in got:
        key = row.get("key")
        if not isinstance(key, str) or not key.startswith(task_scene.PREFIX):
            continue
        tid = key[len(task_scene.PREFIX):]
        try:
            value = json.loads(row.get("value") or "")
        except (TypeError, ValueError):
            value = None
        if not isinstance(value, dict):
            scenes[tid] = (_unavailable_scene(), True)
            continue
        if (("checkpoint" in value and not isinstance(value["checkpoint"], dict))
                or ("verification" in value and not isinstance(value["verification"], dict))
                or ("wait" in value and value["wait"] is not None
                    and not isinstance(value["wait"], dict))):
            scenes[tid] = (_unavailable_scene(), True)
            continue
        scenes[tid] = (_scene(value), False)
    return scenes


def _scene(value: dict[str, Any]) -> dict[str, Any]:
    """与 task_scene.load 的补默认规则一致。"""
    value.setdefault("checkpoint", dict(_DEFAULT_CHECKPOINT))
    value.setdefault("verification", dict(_DEFAULT_VERIFICATION))
    value.setdefault("wait", None)
    value["verification"].setdefault("source", "unknown")
    return value


def _unavailable_scene() -> dict[str, Any]:
    return dict(checkpoint=dict(next_step="", note="", blocked_reason="场景记录损坏，无法显示检查点"),
                verification=dict(status="unknown", evidence="场景记录不可用，需重新核验",
                                  updated_ms=0, source="unknown"),
                wait=None)


def _step_counts(tids: list[str]) -> dict[str, int]:
    if not tids:
        return {}
    marks = ",".join("?" for _ in tids)
    got = db.rows(f"SELECT tid, COUNT(1) AS n FROM task_steps WHERE tid IN ({marks}) GROUP BY tid",
                  tuple(tids))
    return {str(row["tid"]): int(row.get("n") or 0) for row in got}


def _view(task: dict[str, Any], run: dict[str, Any] | None,
          scene_entry: tuple[dict[str, Any], bool] | None, step_count: int) -> dict[str, Any]:
    """与 task_scene.view 同键；run 缺失就是 null，绝不造「正在执行」。"""
    scene, unavailable = scene_entry or (_scene({}), False)
    checkpoint = scene.get("checkpoint") or dict(_DEFAULT_CHECKPOINT)
    return {**{key: value for key, value in task.items() if key != "步骤"},
            "步骤数": step_count,
            "run": (dict(id=run.get("id"), status=run.get("status"),
                         last_error=run.get("last_error") or "") if run else None),
            "scene_unavailable": unavailable,
            "checkpoint": {**checkpoint, "next_step": checkpoint.get("next_step") or task.get("next_step") or ""},
            "verification": scene.get("verification") or dict(_DEFAULT_VERIFICATION),
            "wait": scene.get("wait"), "delivery": scene.get("delivery")}


def _attention() -> dict[str, Any]:
    """最近5天真实异常：工具失败/未知、最终回复失败、回合观测失败；上限 50，正文绝不外带。"""
    got = db.rows(
        "SELECT id, ts_ms, kind, tool, status, text, run_id, details FROM work_events "
        "WHERE ts_ms >= ? AND ((kind='tool_result' AND status IN ('failed','unknown')) "
        "OR (kind='message_sent' AND status IN ('blocked','not_sent','rejected','unknown','failed')) "
        "OR (kind='progress' AND status='failed')) "
        "ORDER BY ts_ms DESC, id DESC LIMIT ?",
        (now_ms() - _ATTENTION_MS, ATTENTION_LIMIT + 1))
    items = [_attention_item(row) for row in got[:ATTENTION_LIMIT]]
    return dict(items=items, truncated=len(got) > ATTENTION_LIMIT)


def _attention_item(row: dict[str, Any]) -> dict[str, Any]:
    details = row.get("details")
    if isinstance(details, str):
        try:
            details = json.loads(details)
        except (TypeError, ValueError):
            details = {}
    if not isinstance(details, dict):
        details = {}
    kind = str(row.get("kind") or "")
    status = str(row.get("status") or "")
    code, text = _attention_copy(kind, status, row.get("text") or "")
    where_key, stage = details.get("where_key"), details.get("stage")
    return dict(id=int(row.get("id") or 0), ts_ms=int(row.get("ts_ms") or 0), kind=kind,
                tool=str(row.get("tool") or ""), status=status,
                error_code=code, text=text, run_id=str(row.get("run_id") or ""),
                # 旧 tool_result 的 details 只有 truncated，没有会话：保持 null，别按时间猜关联。
                details=dict(where_key=where_key if isinstance(where_key, str) else None,
                             stage=stage if isinstance(stage, str) else None))


def _attention_copy(kind: str, status: str, raw: str) -> tuple[str, str]:
    """只认稳定枚举白名单；未知/缺失一律 unknown，原文（可能是异常 body）概不返回。"""
    if kind == "tool_result":
        if status == "unknown":
            return 'tool_unknown', '工具结果未确认'
        return 'tool_failed', '工具执行失败'
    if kind == "message_sent":
        # QQ 最终回复的失败不一定经 tool_result；只回固定中文与状态码，绝不回发送内容/回执原文。
        if status == "unknown":
            return 'send_unconfirmed', '发送结果未知，需核实（勿自动重试）'
        return {'blocked': ('send_blocked', '策略或额度阻断，本次未提交'),
                'not_sent': ('send_not_sent', '连接未建立，本次未提交'),
                'rejected': ('send_rejected', '网关拒绝本次发送'),
                'failed': ('send_failed', '发送失败')}.get(status, ('send_failed', '发送失败'))
    if status == "failed":
        code = raw if isinstance(raw, str) and raw in _ATTENTION_TEXT else 'unknown'
        return code, _ATTENTION_TEXT[code]
    return 'unknown', '执行阶段出现异常'
