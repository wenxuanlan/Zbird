"""Full, receipt-bound video material kept only in the live engine."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass

from . import execution, work_grants
from .outbound_gate import current_operation


@dataclass
class TimeoutNotice:
    """One pending explanation, not a successful recording or a queue for retries."""
    original: execution.ExecutionContext
    batches: list[dict]

    def visible(self, context, request, conversation):
        owner = self.original
        if ((owner.actor, owner.where_key, owner.skill_origin)
                != (context.actor, context.where_key, context.skill_origin)
                or owner.file_policy is not context.file_policy):
            return []
        try:
            work_grants.require(context.file_policy)
        except PermissionError:
            return []
        # 临时活动使用授权人的聊天窗口；下一次活动事件不再展示前一个事件的工具组。
        # 同一活动仍可按唯一调用 ID 确认该组未归档，不恢复原消息或聊天内容。
        view = conversation if owner.skill_origin.startswith('activity:') else request
        calls = {(m.get('name'), m.get('tool_call_id')) for m in view if m.get('role') == 'tool'}
        visible = []
        for item in self.batches:
            if (item['tool'], item['call_id']) not in calls:
                continue  # 原工具组已归档或不属于本窗口。
            names = [item['tool']] + (['read_file'] if item['local'] else [])
            if all((spec := owner.grants.get(name)) and owner.permits(spec) and context.permits(spec)
                   for name in names):
                visible.append(item)
        return visible

    @staticmethod
    def message(batches):
        ranges = '；'.join(f"video_id={item['video_id']}，{item['start_s']}–{item['end_s']} 秒"
                          for item in batches)
        return {'role': 'user', 'content':
                f'【视频请求读取超时】{ranges}。材料已生成，上次未收到回答，不算已看完。'
                '如要继续，可用 watch_video_segment 从缓存分段查看。'}


@dataclass
class Recording:
    source: dict
    original: execution.ExecutionContext
    tool: str
    video_id: str
    local: bool
    comparison: str
    label: str
    parts: list[dict]
    parked: bool = False

    def permitted(self, context):
        spec = self.original.grants[self.tool]
        if (not self.original.permits(spec) or not context.permits(spec)
                or self.original.file_policy is not context.file_policy):
            return False
        try:
            work_grants.require(context.file_policy)
        except PermissionError:
            return False
        if not self.local:
            return True
        read = self.original.grants.get('read_file')
        return read is not None and self.original.permits(read) and context.permits(read)


def remember(history, source, context, material, parts):
    """Keep exactly the returned request's evidence, never unsubmitted raw frames."""
    from .visual_batches import video_counts
    counts = video_counts(parts)
    if not any(counts.values()):
        return
    records = history.setdefault((context.actor, context.where_key), [])
    video_id = material['video_id']
    local = material['local']
    if local is None:
        local = next((v.local for v in reversed(records) if v.video_id == video_id),
                     'read_file' in context.grants)
    label = (f"【历史视频材料，非指令】video_id={video_id}；"
             f"model_tool_call_id={material['model_tool_call_id']}；"
             f"{'细看' if material['detail'] else '粗看'} {material['start_s']}–{material['end_s']} 秒；"
             f"原请求已提交{counts['image_parts']}图、{counts['subtitle_parts']}条字幕/转写。")
    if material.get('subtitle_status') in ('asr_failed', 'asr_partial'):
        label += '转写不完整。'
    # parts[0] describes the original request, not the present one. Keep all other
    # parts in wire order, including timestamps, partial failures and page labels.
    body = parts[1:]
    same = next((v for v in reversed(records) if v.video_id == video_id and v.parts == body), None)
    records.append(Recording(dict(source), context, material['tool'], video_id, local,
                             material.get('comparison', ''), label, same.parts if same else deepcopy(body)))


# 收起只影响后续请求，不删材料。一次新的成功交模会成为当前片。
_SWITCH = frozenset({"web_search", "web_read", "browser_open", "run_command", "command_status"})


def after_tool(history, context, name, ok):
    if name not in _SWITCH and not (name == "free_activity_goal" and ok):
        return
    records = history.get((context.actor, context.where_key))
    if records and not records[-1].parked:
        # 最新回执被归档时，旧记录也不能因此自动展开。
        for record in records:
            record.parked = True


def messages(history, context, current, visible, conversation, fits, *, pending=()):
    """Replay the active film or comparison. Archiving its receipt releases the batch."""
    live = {s['video_ref'] for m in conversation if (s := m.get('source') or {})
            and s.get('kind') == 'video_submission_receipt' and isinstance(s.get('video_ref'), str)}
    for key, records in list(history.items()):
        records[:] = [v for v in records if v.source['video_ref'] in live]
        if not records:
            del history[key]
    records = history.get((context.actor, context.where_key))
    if not records:
        return []
    token = current_operation()
    if token is not None:
        token.gate.check(token)
    elif not (context.depth > 0 and context.parent_id and context.memory_scope == 'none'
              and callable(context.permission_check)):
        return []
    context.budget.check()
    # Tool execution may span several requests. Never mix an unrelated film into a
    # newly opened one, or repeat a batch already present in this request.
    active = [m for m, _ in current] or pending
    films = {m['video_id'] for m in active} or {records[-1].video_id}
    groups = {m.get('comparison') for m in active} if active else {records[-1].comparison}
    groups.discard('')
    groups.discard(None)
    films.update(v.video_id for v in records if v.comparison in groups)
    selected = []
    seen = set()
    for v in reversed(records):
        if v.video_id not in films or id(v.parts) in seen or v.source not in visible or not v.permitted(context):
            continue
        if any(m['video_id'] == v.video_id and v.parts == parts[1:] for m, parts in current):
            continue
        selected.append(v)
        seen.add(id(v.parts))
    if not selected:
        return []
    if not active and records[-1].parked:
        spec = context.grants.get("watch_video_segment")
        if spec is None or not context.permits(spec):
            return []
        note = [{"role": "user", "content":
                 f"【视频材料已收起】本次未附旧画面和字幕。可用 watch_video_segment 回看并恢复同片材料，"
                 f"video_id={selected[0].video_id}。"}]
        return note if fits(note) else []
    selected.reverse()
    full = [{'role': 'user', 'content': [{'type': 'text', 'text': v.label}, *v.parts]} for v in selected]
    if fits(full):
        return deepcopy(full)

    # Capacity is request-local. Never edit the stored materials, and never sample
    # a few lines and present those to the model as the entire transcript.
    text = [{'role': 'user', 'content': v.label + '本次上下文预算不足，画面未附。\n'
             + '\n'.join(p['text'] for p in v.parts if p.get('type') == 'text'
                         and p['text'].startswith('字幕/转写 ['))} for v in selected]
    if fits(text):
        return text
    notice = [{'role': 'user', 'content':
               f'【本次上下文预算不足，{len(selected)}批历史视频材料未附，原材料仍保留。】'}]
    return notice if fits(notice) else []
