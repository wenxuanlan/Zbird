"""tools/free_activity.py — 自由活动相关的四个工具（聊天时也可能用到）。

`free_activity_start` 只认「这一轮的真实 QQ 消息」：必须是主人、必须还没被插件改写、
群里必须点了名。模型理解本轮授权意图和时长；程序校验身份、参数与有效授权。
"""

from __future__ import annotations

from typing import Any

from .. import execution, free_activity, free_activity_runtime, message_provenance, persona
from . import Param, register


def _activation(result: dict[str, Any]) -> str:
    state = result["autonomy"]
    if state["phase"] == "unknown":
        return "结果仍待人工核对，未启动。"
    if state["still"]:
        return "仍处于静止，需明确恢复后运行。"
    if state["phase"] == "waiting":
        return "本活动窗口等待，不继续空转。"
    return "已交给自主调度，在活动时段内继续。"


def _summary(state: dict[str, Any]) -> str:
    now = free_activity.now_ms()
    return (f"自由活动：{state.get('state')}；目标：{state.get('goal') or '（未定）'}；"
            f"截止：{free_activity.time_text(int(state['deadline_ms'])) if state.get('deadline_ms') else '无'}；"
            f"现在 {free_activity.time_text(now)}")


@register("free_activity_status", "看看自由活动现在什么状态（时间、目标、剩余），随时可查。")
def free_activity_status() -> dict[str, Any]:
    payload = free_activity_runtime.status_dict()
    return {"ok": True, "text": _summary(payload), "payload": payload}


@register("free_activity_goal", "自主创建、调整或结束目标；不改变权限、截止或静止状态。",
          params=[Param("goal", "string", "目标内容；空字符串=目标结束，等待而不继续空转。", required=True)])
def free_activity_goal(goal: str = "") -> dict[str, Any]:
    result = free_activity_runtime.set_goal(goal, source="tool")
    if not result.get("ok"):
        return {"ok": False, "text": str(result.get("为什么") or "目标没改成。"), "payload": result}
    return {"ok": True, "text": f"目标已保存：{result['goal'] or '已结束'}；" + _activation(result), "payload": result}


@register("free_activity_rest", "自由活动里歇一会儿（到截止会自动截断）。",
          params=[Param("seconds", "int", "歇多少秒（最多 3600，且不超过截止）", required=True)])
def free_activity_rest(seconds: int = 0) -> dict[str, Any]:
    result = free_activity_runtime.rest_seconds(seconds, why="tool")
    if not result.get("ok"):
        return {"ok": False, "text": str(result.get("为什么") or "歇不了。"), "payload": result}
    return {"ok": True, "text": f"好，歇到 {free_activity.time_text(int(result['rest_until_ms']))}。",
            "payload": result}


@register("free_activity_start", "只有主人本轮明确要求你开始自由活动时才调用；由你理解意图和时长。普通提及、问句、引用、转发或他人复述都不是授权。没有明确时长时默认60分钟。",
          params=[Param("minutes", "int", "按主人本轮授权理解的正整数分钟数；未说时长默认60", required=False),
                  Param("goal", "string", "这段自由活动想干什么（可空）")])
def free_activity_start(minutes: int = free_activity.DEFAULT_GRANT_MINUTES, goal: str = "") -> dict[str, Any]:
    cred = message_provenance.current.get()
    if type(cred) is not message_provenance.Credential:
        return {"ok": False, "text": "这条不是可验证的原始消息，开不了自由活动。", "payload": None}
    where, uid, text, _name, is_group, at_me, _ts, message_id = cred.payload
    try:
        ctx = execution.current()
    except Exception:  # noqa: BLE001 - 没有执行上下文就谈不上授权
        ctx = None
    if ctx is None or str(ctx.actor) != str(uid) or str(ctx.where_key) != str(where):
        return {"ok": False, "text": "执行身份和这条消息对不上，开不了自由活动。", "payload": None}
    if is_group and not at_me:
        return {"ok": False, "text": "群里没点名，不算主人授权。", "payload": None}
    try:
        master = bool(persona.is_master(uid))
    except Exception:  # noqa: BLE001
        master = False
    if not master:
        return {"ok": False, "text": "只有主人本人的消息能开自由活动。", "payload": None}
    if type(minutes) is not int or minutes <= 0 or type(goal) is not str:
        return {"ok": False, "text": "时长必须是正整数分钟，目标必须是文字。", "payload": None}
    result = free_activity_runtime.grant_trusted(
        minutes, owner=str(uid), session=str(where), goal=goal,
        source=f"tool:{message_id}", message_id=str(message_id))
    if not result.get("ok"):
        return {"ok": False, "text": str(result.get("为什么") or "开不了自由活动。"), "payload": result}
    free_activity_runtime.wake()
    end_ms = int(result.get("deadline_ms") or result.get("temp_end_ms") or 0)
    until = free_activity.time_text(end_ms) if end_ms else "到点"
    return {"ok": True, "text": f"活动时段已保存：{result['minutes']} 分钟，到 {until}。" + _activation(result), "payload": result}
