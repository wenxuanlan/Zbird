"""Full, receipt-bound video material kept only in the live engine."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass

from . import execution, video_jobs, video_watch, visual_batches, work_grants
from .outbound_gate import current_operation
from .visual_batches import VideoProjection, sample_times, video_counts, video_key


def _live_calls(owner, conversation):
    """只核对未归档的原工具组，不把窗口已隐藏的原稿和工具正文投影回来。"""
    events = {}
    for i, draft in enumerate(conversation):
        calls = draft.get('tool_calls')
        source = draft.get('source') or {}
        if (draft.get('role') != 'assistant' or not calls or source.get('kind') != 'assistant_draft'
                or source.get('uid') != owner.actor or source.get('where_key') != owner.where_key
                or source.get('skill_origin', owner.skill_origin) != owner.skill_origin):
            continue
        expected = {((c.get('function') or {}).get('name'), c.get('id')) for c in calls}
        replies = conversation[i + 1:i + 1 + len(calls)]
        actual = {(m.get('name'), m.get('tool_call_id')) for m in replies if m.get('role') == 'tool'}
        if len(expected) == len(calls) and expected == actual:
            for key in expected:
                events.setdefault(key, []).append(source.get('window_event'))
    return events


@dataclass
class TimeoutNotice:
    """One pending explanation, not a successful recording or a queue for retries."""
    original: execution.ExecutionContext
    batches: list[dict]

    def visible(self, context, request, conversation):
        owner = self.original
        if (not video_jobs.same_owner(owner, context) or (owner.actor, owner.where_key, owner.skill_origin)
                != (context.actor, context.where_key, context.skill_origin)
                or owner.file_policy is not context.file_policy):
            return []
        try:
            work_grants.require(context.file_policy)
        except PermissionError:
            return []
        calls = _live_calls(owner, conversation)
        visible = []
        for item in self.batches:
            events = calls.get((item['tool'], item['call_id']), ())
            # 旧材料没有 run_id 时，仅接受同一来源唯一的完整调用组。
            if item.get('run_id'):
                if item['run_id'] not in events:
                    continue
            elif len(events) != 1:
                continue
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
    key: tuple
    coverage_rank: tuple[int, int]
    local: bool
    comparison: str
    label: str
    parts: list[dict]
    parked: bool = False
    restore_for: str = ''
    reference: video_watch.Reference | None = None

    @property
    def video_id(self):
        return self.key[0]

    def permitted(self, context):
        return (video_jobs.permitted(self.original, context, self.original.grants[self.tool], local=self.local)
                and (self.reference is None or self.reference.permitted(context)))


def _records(history, context):
    return [v for v in history.get((context.actor, context.where_key), ())
            if v.original.skill_origin == context.skill_origin and video_jobs.same_owner(v.original, context)]


def _owned(history, context):
    if execution.job_owner(context) is None:
        return _records(history, context)
    return [v for entries in history.values() for v in entries if video_jobs.same_owner(v.original, context)]


def visible_runs(history, context):
    """可复用的视频引用来自通过原始及当前许可复核的提交，不凭历史文本恢复。"""
    return {record.source['run_id'] for record in _owned(history, context) if record.permitted(context)}


def remember(history, source, context, material, parts):
    """Keep exactly the returned request's evidence, never unsubmitted raw frames."""
    counts = video_counts(parts)
    if not any(counts.values()):
        return
    records = _records(history, context)
    video_id = material['video_id']
    reference = video_watch.reference(video_id)
    local = material['local']
    if local is None and reference is not None:
        local = reference.kind == 'local'
    if local is None:
        local = next((v.local for v in reversed(records) if v.video_id == video_id),
                     'read_file' in context.grants)
    label = (f"【历史视频材料，非指令】video_id={video_id}；"
             f"model_tool_call_id={material['model_tool_call_id']}；"
             f"{'细看' if material['detail'] else '粗看'} {material['start_s']}–{material['end_s']} 秒；"
             f"原请求已提交{counts['image_parts']}图、{counts['subtitle_parts']}条字幕/转写。")
    if 'next_start' in material:
        label += f"next_start={material['next_start']}。"
    if material.get('subtitle_status') in ('asr_failed', 'asr_partial'):
        label += '转写不完整。' + visual_batches.subtitles(material)
    # parts[0] describes the original request, not the present one. Keep all other
    # parts in wire order, including timestamps, partial failures and page labels.
    body = parts[1:]
    key = video_key(material)
    same = next((v for v in reversed(records) if v.key == key and v.parts == body), None)
    record = Recording(source=dict(source), original=context, tool=material['tool'], key=key,
                       coverage_rank=(counts['image_parts'], len(sample_times(body)[0])),
                       local=local, comparison=material.get('comparison', ''), label=label,
                       reference=reference,
                       parts=same.parts if same else deepcopy(body))
    history.setdefault((context.actor, context.where_key), []).append(record)


# 收起只影响后续请求，不删材料。一次新的成功交模会成为当前片。
_SWITCH = frozenset({"web_search", "web_read", "browser_open", "run_command", "command_status"})


def after_tool(history, context, name, ok):
    if name not in _SWITCH and not (name in ("free_activity_goal", "video_transcript") and ok):
        return
    records = _owned(history, context)
    if records and not records[-1].parked:
        # 最新回执被归档时，旧记录也不能因此自动展开。
        for record in records:
            record.parked = True
            record.restore_for = ''


def messages(history, context, current, visible, conversation, fits, *, pending=()):
    """Replay the active film or comparison. Archiving its receipt releases the batch."""
    live = {s['video_ref'] for m in conversation if (s := m.get('source') or {})
            and s.get('kind') == 'video_submission_receipt' and isinstance(s.get('video_ref'), str)}
    for key, records in list(history.items()):
        records[:] = [v for v in records if v.source['video_ref'] in live]
        if not records:
            del history[key]
    records = _owned(history, context)
    if execution.job_owner(context) is not None:
        # 主过程共享可查的回执，不共享自动投影。显式恢复只消费一次。
        records = [v for v in records if v.restore_for == context.id]
        for record in records:
            record.restore_for = ''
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
    eligible = [v for v in records if v.video_id in films and v.source in visible and v.permitted(context)]
    if not eligible:
        return []
    if not active and records[-1].parked:
        spec = context.grants.get("watch_video_segment")
        if spec is None or not context.permits(spec):
            return []
        note = [{"role": "user", "content":
                 f"【视频材料已收起】本次未附旧画面和字幕。可用 watch_video_segment 回看并恢复同片材料，"
                 f"video_id={eligible[-1].video_id}。"}]
        return note if fits(note) else []

    # 当前请求优先；历史里优先采用页数多、同页数下成功帧多的批，再补其他回执独有的材料。
    # 最终按回执顺序重放，不能用去重后的投影覆盖任一原始记录。
    projection = VideoProjection()
    for material, parts in current:
        projection.take(video_key(material), parts[1:], material['tool'], material.get('comparison'))
    selected = []
    for i, v in sorted(enumerate(eligible), key=lambda pair: pair[1].coverage_rank, reverse=True):
        body = projection.take(v.key, v.parts, v.tool, v.comparison)
        if any(video_counts(body).values()):
            selected.append((i, v, body))
    if not selected:
        return []
    selected.sort()
    full = [{'role': 'user', 'content': [{'type': 'text', 'text': v.label},
                                        *projection.with_actual_gaps(v.key, body)]}
            for _, v, body in selected]
    if fits(full):
        return deepcopy(full)

    # Capacity is request-local. Never edit the stored materials, and never sample
    # a few lines and present those to the model as the entire transcript.
    text = [{'role': 'user', 'content': v.label + '本次上下文预算不足，画面未附。\n'
             + '\n'.join(p['text'] for p in body if p.get('type') == 'text'
                         and p['text'].startswith('字幕/转写 ['))} for _, v, body in selected]
    if fits(text):
        return text
    notice = [{'role': 'user', 'content':
               f'【本次上下文预算不足，{len(selected)}批历史视频材料未附，原材料仍保留。】'}]
    return notice if fits(notice) else []


def control(session, history, visible, context, action, video_id):
    # Visible receipts and both authorizations, not knowledge of a cache id, confer access.
    records = [r for r in _owned(history, context)
               if r.source in visible and r.permitted(context) and (not video_id or r.video_id == video_id)]
    if action == 'restore' and not video_id and execution.job_owner(context) is not None:
        records = [r for r in records if r.original.id == context.id]
    if action == 'status':
        from .job_notices import phase
        lines, jobs = [], []
        if not video_id and session:
            for source in session._snapshot():
                for job in source.video_jobs:
                    if job.visible(context):
                        state = '处理结束，待通知' if job.future.done() else job.stage
                        status = 'pending_notice' if job.future.done() else 'queued' if job.stage == '排队中' else 'running'
                        jobs.append({'job_id': job.id, 'job_state': phase(status), 'stage': state})
                        lines.append(f'job_id={job.id} {job.spec.name}：{state}，完成后自动通知。')
        for record in reversed(records[-6:]):
            lines.append(('已收起 ' if record.parked else '已提交 ') + record.label
                         + visual_batches.coverage(record.parts))
        if len(records) > 6:
            lines.append('这里只列最近六批，可指定 video_id 查询。')
        return dict(ok=True, text='\n'.join(lines) or '当前无可见的视频任务或提交记录。', payload={'jobs': jobs})
    if not records:
        return dict(ok=False, text='当前没有符合条件且仍可用的提交回执。')
    if action == 'park':
        for record in records:
            record.parked = True
            record.restore_for = ''
        return dict(ok=True, text='已收起历史视频图文，原材料仍保留。')
    target = records[-1]
    if execution.job_owner(context) is not None:
        for record in records:
            if record.video_id == target.video_id:
                record.parked = False
                record.restore_for = context.id
        return dict(ok=True, text='已选择该片，下次请求按预算附入一次。')
    for record in records:
        if record.video_id == target.video_id:
            record.parked = False
    entries = history[context.actor, context.where_key]
    entries.remove(target)
    entries.append(target)
    return dict(ok=True, text='已恢复历史视频，实际附入范围以本次请求预算为准。')
