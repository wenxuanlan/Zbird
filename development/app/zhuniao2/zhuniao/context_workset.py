"""One request-local projection of the shared ledger. Never edits or archives it."""
from __future__ import annotations

import json

from . import context_budget

BACKGROUND_TARGET = 32_000
# Historical records predating structured unknown outcomes have this exact host suffix.
UNKNOWN_SUFFIX = '\n结果未知：这条请求可能已经发出去了，不要重试。'
ACTION_UNKNOWN_SUFFIX = '\n结果未知：动作可能已生效，先核实，不要重试。'


def task_index():
    """Compact cross-window anchors, not instructions, evidence or a second task ledger."""
    from . import db, tasks, work_runs
    with db.ro() as conn:
        conn.execute('BEGIN')
        active = [dict(row) for row in conn.execute(
            "SELECT tid,where_key,who,substr(goal,1,80) AS goal,substr(next_step,1,80) AS next_step "
            "FROM tasks WHERE status=? ORDER BY priority DESC,updated_ms DESC,id DESC", (tasks.OPEN,))]
        if not active:
            return None
        runs = {}
        for row in conn.execute(
                "SELECT json_extract(value,'$.tid') AS tid,json_extract(value,'$.id') AS id,"
                "json_extract(value,'$.status') AS status FROM meta WHERE key GLOB ? AND json_valid(value) "
                "ORDER BY updated_ms DESC,key", (work_runs.KEY_PREFIX + '*',)):
            runs.setdefault(row['tid'], dict(id=row['id'], status=row['status']))
        for task in active:
            if task['tid'] in runs:
                task['run'] = runs[task['tid']]
    return {'role': 'user', 'content': '【在办任务索引，非新委托或授权；详情用 task_progress 核对】\n'
            + json.dumps(active, ensure_ascii=False, separators=(',', ':'))}


def _groups(messages):
    """Stored groups are already validated. Never split parallel calls from any result."""
    group = []
    for message in messages:
        if message.get('role') != 'tool' and group:
            yield group
            group = []
        group.append(message)
    if group:
        yield group


def _required(group, live, latest, pinned, videos, images, pending):
    head = group[0]
    source = head.get('source') or {}
    kind = source.get('kind')
    if (head.get('role') == 'system' or head.get('_transient') or head.get('archive_ref')
            or source.get('input_event_id') in live or source.get('inbox_ids')
            or (source.get('where_key'), str(source.get('message_id') or source.get('event_id'))) in pending):
        return True
    # Successful ordinary deliveries have already become compact facts in chat_windows.
    # The remaining receipts include uncertain / partial transmissions; never infer success.
    if kind == 'delivery_receipt':
        return True
    # Non-inbox user turns have no independent chat row. Retain the immediately
    # preceding input (e.g. a preflight failure followed by an activity trigger).
    if head.get('role') == 'user' and not kind and source.get('input_event_id') and None not in latest:
        latest.add(None)
        return True
    if kind == 'video_submission_receipt' and source.get('run_id') in videos:
        return True
    if kind == 'image_submission_receipt' and source.get('visual_id') in images:
        return True
    if not head.get('tool_calls'):
        return False
    event = source.get('window_event')
    if event in live and event not in latest:
        latest.add(event)
        return True
    return any(row.get('tool_call_id') in pinned or
               (row.get('source') or {}).get('status') == 'unknown' or
               str(row.get('content') or '').endswith((UNKNOWN_SUFFIX, ACTION_UNKNOWN_SUFFIX)) for row in group[1:])


class WorkingSet:
    """Keep a low-water boundary across appends, never across store replacement."""
    def __init__(self, target=BACKGROUND_TARGET):
        self.target = target
        self.boundary = None

    def select(self, messages, *, live=(), pinned=(), videos=(), images=(), pending=(), generation=None):
        # All pointers and costs here are local to this assembly. Only a real, unique
        # call ID plus storage generation is reused for hysteresis; no object IDs survive.
        groups = list(_groups(messages))
        latest, required, background = set(), [], []
        total = 0
        closed = overflow = False
        for index in reversed(range(len(groups))):
            group = groups[index]
            if _required(group, live, latest, pinned, videos, images, pending):
                required.append(index)
                continue
            if closed:
                continue
            cost = context_budget.wire_size(group)
            if total + cost > self.target:
                overflow = closed = True
                continue
            total += cost
            background.append((index, cost))
            if (self.boundary and generation is not None and len(group) > 1
                    and self.boundary == (generation, group[1].get('tool_call_id'))):
                closed = True
        if overflow:
            while len(background) > 1 and total > self.target * 3 // 4:
                total -= background.pop()[1]
            self.boundary = None
            if background and generation is not None:
                first = groups[background[-1][0]]
                if len(first) > 1:
                    self.boundary = (generation, first[1]['tool_call_id'])
        return Selection(groups, required, [i for i, _ in reversed(background)], self.target)


class Selection:
    """Delay optional history until the real materials have had first use of capacity."""
    def __init__(self, groups, required, background, target):
        self.target = target
        self.shelved = len(groups) - len(required) - len(background)
        self.rows = [m for i in sorted(required + background) for m in groups[i]]
        self.blocks = [[] for _ in background]
        self._optional = {id(row): block for i, block in zip(background, self.blocks) for row in groups[i]}

    def capture(self, raw, rendered):
        block = self._optional.get(id(raw))
        if block is not None:
            block.extend(rendered)

    def defer(self, request):
        self.prefix = request[:]
        optional = {id(m) for block in self.blocks for m in block}
        request[:] = [m for m in request if id(m) not in optional]

    def restore(self, request, fits):
        # A short stored receipt may have expanded into a large, version-checked
        # page. Enforce the target again on actual wire objects, not stored estimates.
        costs = [context_budget.wire_size(block) for block in self.blocks]
        total = sum(costs)
        first = 0
        while total > self.target:
            total -= costs[first]
            first += 1

        def fits_from(pos):
            return fits([m for block in self.blocks[pos:] for m in block])

        if first < len(costs) and not fits_from(first):
            lo, hi = first + 1, len(costs)
            while lo < hi:
                middle = (lo + hi) // 2
                if fits_from(middle):
                    hi = middle
                else:
                    lo = middle + 1
            first = lo
        if first < len(costs):
            # Preserve chronology, including pinned groups between two optional
            # blocks. Historical pixels removed by the hard budget must stay out.
            prefix_ids = {id(m) for m in self.prefix}
            keep = {id(m) for m in request}
            keep.update(id(m) for block in self.blocks[first:] for m in block)
            request[:] = ([m for m in self.prefix if id(m) in keep]
                          + [m for m in request if id(m) not in prefix_ids])
        return dict(background_tokens=sum(costs[first:]), background_groups=len(costs) - first,
                    shelved_groups=self.shelved + first, background_target=self.target)
