"""自由活动的实时目标属于当前来源；往期工具只证明当时做过什么。"""
from __future__ import annotations

from dataclasses import dataclass

GOAL = 'free_activity_goal'
STATUS = 'free_activity_status'
START = 'free_activity_start'
TOOLS = frozenset({GOAL, STATUS, START})


def fact(name, text):
    """兼容旧工具的成功文案，不把失败、静止或未知改写成已执行。"""
    if not isinstance(text, str):
        return text
    if name == STATUS and text.startswith(('自由活动：', '自由活动状态：')):
        return '当时已查询自由活动状态。'
    if name == GOAL and text.startswith(('目标已保存：', '本次已登记目标。', '本次目标已结束。')):
        ended = text.startswith(('目标已保存：已结束；', '本次目标已结束。'))
        action = '当时目标已结束。' if ended else '当时已登记目标。'
    elif name == START and text.startswith('活动时段已保存：'):
        action = '当时已保存活动时段。'
    else:
        return text
    if text.endswith(('结果仍待人工核对，未启动。', '核对时会清空目标，需要时再登记。')):
        return action + '当时结果待核对，未启动。'
    if text.endswith('仍处于静止，需明确恢复后运行。'):
        return action + '当时仍处于静止。'
    if text.endswith('本活动窗口等待，不继续空转。'):
        return action + '当时转入等待。'
    return action


def _old_entry(item, event_id):
    src = item.get('source') or {}
    if (src.get('input_event_id') == event_id or src.get('inbox_ids') or item.get('archive_ref')
            or item.get('_transient') or item.get('_unsubmitted')):
        return False
    if src.get('kind') == 'activity_entry':
        return True
    actor, where = src.get('uid'), src.get('where_key')
    body = item.get('content')
    if (src.get('kind') or not isinstance(actor, str) or not actor.startswith('free-activity:')
            or where not in ('', actor, actor.partition(':')[2]) or not isinstance(body, str)):
        return False
    return (body.startswith(('【自由活动·继续】本段目标', '【自由活动·选目标】', '【自由活动收尾】时间到了。只做收尾'))
            or (body.startswith('【自由活动·继续】现在 ') and '这次活动到 ' in body)
            or (body.startswith('【自由活动·时段】') and body.endswith('本段安排见实时提示。')))


def project(messages, event_id, *, track_history=False):
    """在窗口投影之后处理已有历史。保持归档、工具组顺序和调用 ID 不变。"""
    names = {}
    for item in messages:
        original = item
        role = item.get('role')
        if role == 'user' and _old_entry(item, event_id):
            # 仅旧宿主的入口；不按关键字清理聊天原话、模型自述或手写摘要。
            continue
        elif role == 'assistant' and item.get('tool_calls'):
            names = {c.get('id'): fn.get('name') for c in item['tool_calls']
                     if (fn := c.get('function') or {}).get('name') in TOOLS}
            if names:
                item = {**item, 'tool_calls': [
                    {**c, 'function': {**c['function'], 'arguments': '{}'}}
                    if c.get('id') in names else c for c in item['tool_calls']]}
        elif role == 'tool':
            name = names.get(item.get('tool_call_id'), item.get('name'))
            if name in TOOLS:
                item = {**item, 'content': fact(name, item.get('content'))}
        if track_history and item is not original:
            item.setdefault('_history_key', id(original))
        yield item


@dataclass
class StatusPage:
    """查询详情只给查阅来源；工具之外的截止、核对和改目标也会导致失效。"""
    call_id: str
    spec: object
    text: str
    version: tuple

    @staticmethod
    def signature(payload):
        return tuple(payload.get(k) for k in ('state', 'goal', 'started_ms', 'deadline_ms'))

    def current(self, context):
        from .free_activity_runtime import status_dict
        return (context.grants.get(STATUS) is self.spec and context.permits(self.spec)
                and self.signature(status_dict()) == self.version)
