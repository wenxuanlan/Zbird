"""Process-wide HTTP counters and task-bound numeric summaries (not billing).

After trusted registration call bind_task(tid) in that chat source. Read once
with for_tasks(tids); task pages use summaries.get(tid, {}) for older tasks.
"""
from contextlib import contextmanager
from contextvars import ContextVar
import json
import re
from threading import Lock
from uuid import uuid4

from . import db, execution, work_events
from .textutil import now_ms


purpose = ContextVar('model_purpose', default='other')
_turn = ContextVar('model_chat_turn', default=None)
_selection = ContextVar('model_notice_selection', default=None)
_request = ContextVar('model_usage_request', default=None)
_lock = Lock()
_usage = {}
_PREFIX = 'task_usage:'
_TASK_KINDS = ('notice', 'chat', 'work', 'other')
_TASK_ACTIONS = ('resume_task', 'revise_delivery', 'advance_task', 'checkpoint_task',
                 'verify_task', 'wait_task', 'finish_task', 'give_up_task')


def empty():
    return dict(attempts=0, returned=0, failed=0, input=0, output=0, cached=0,
                missing_input=0, missing_output=0, missing_cached=0)


def collect(stats, usage):
    usage = usage if isinstance(usage, dict) else {}
    details = usage.get('prompt_tokens_details')
    details = details if isinstance(details, dict) else {}
    prompt = usage.get('prompt_tokens')
    cached = details.get('cached_tokens', usage.get('prompt_cache_hit_tokens'))
    if type(cached) is int and type(prompt) is int and cached > prompt:
        cached = None
    for field, value in [('input', prompt), ('output', usage.get('completion_tokens')), ('cached', cached)]:
        if type(value) is int and value >= 0:
            stats[field] += value
        else:
            stats['missing_' + field] += 1


def _counters():
    return dict(empty(), retries=0, elapsed_ms=0)


def _merge(target, increments):
    for kind, fields in increments.items():
        row = target.setdefault(kind, _counters())
        for field, n in fields.items():
            row[field] += n


def _decode(value):
    """Never project arbitrary DB fields, strings or malformed rows."""
    try:
        data = json.loads(value)
    except (TypeError, ValueError, RecursionError):
        return {}
    if not isinstance(data, dict):
        return {}
    result = {}
    fields = _counters()
    for kind in _TASK_KINDS:
        row = data.get(kind)
        if isinstance(row, dict) and all(type(row.get(k)) is int and row[k] >= 0 for k in fields):
            result[kind] = {k: row[k] for k in fields}
    return result


def for_tasks(tids):
    """One bounded dashboard read. Missing data is not a zero-usage assertion."""
    keys = [_PREFIX + tid for tid in tids]
    if not keys:
        return {}
    rows = db.rows('SELECT key,value FROM meta WHERE key IN (' + ','.join('?' for _ in keys) + ')', keys)
    return {r['key'][len(_PREFIX):]: _decode(r['value']) for r in rows}


def _persist(tid, increments, *, owner, where):
    # A worker and the accepting turn can settle in either order.
    try:
        key = _PREFIX + tid
        with db.tx(retries=1) as conn:
            if not conn.execute('SELECT 1 FROM tasks WHERE tid=? AND where_key=? AND who=?',
                                (tid, where, owner)).fetchone():
                return
            row = conn.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()
            total = _decode(row['value']) if row else {}
            _merge(total, increments)
            conn.execute('INSERT INTO meta(key,value,updated_ms) VALUES(?,?,?) '
                         'ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_ms=excluded.updated_ms',
                         (key, json.dumps(total), now_ms()))
    except Exception:
        # Best effort only. Never turn a received reply into a replay.
        pass


def _source():
    try:
        ctx, mid = execution.trusted_chat_owner()
    except (PermissionError, ValueError, TypeError):
        return None
    return (ctx.id, ctx.where_key, ctx.actor, mid) if not ctx.depth else None


class _ChatTurn:
    """Passed by context copy between the host, model and trusted tools."""
    def __init__(self, notice):
        self.source = _source()
        self.tids = set()
        self.costs = notice or {}

    def bind_receipts(self, calls):
        """Only host-recorded successes. A requested or rejected tid grants nothing."""
        if not self.source or self.source != _source():
            return
        from .tools import TOOLS
        context = execution.current()
        for call in calls:
            name = call.get('name')
            if call.get('ok') is not True or not isinstance(name, str):
                continue
            if not TOOLS.get(name) or context.grants.get(name) is not TOOLS[name]:
                continue
            if name == 'start_task':
                payload = call.get('raw')  # server-generated id, never the model's suggestion
            elif name in _TASK_ACTIONS:
                payload = call.get('args')  # validated by the tool; recheck task owner/window on write
            else:
                continue
            if isinstance(payload, dict):
                bind_task(payload.get('tid'))

    def commit(self):
        # A single shared request cannot be charged to multiple registrations.
        if len(self.tids) == 1 and self.costs and self.source:
            _, where, owner, _ = self.source
            _persist(self.tids.pop(), self.costs, owner=owner, where=where)


@contextmanager
def chat_turn(notice=None):
    turn = _ChatTurn(notice)
    token = _turn.set(turn)
    try:
        yield turn
    finally:
        _turn.reset(token)


def bind_task(tid):
    """Only after successful host registration or validated action."""
    turn = _turn.get()
    if turn and turn.source and turn.source == _source() and isinstance(tid, str) and tid:
        turn.tids.add(tid)


@contextmanager
def notice_selection():
    # Private to one choose() decision including preview rounds.
    costs = {}
    token = _selection.set(costs)
    try:
        yield costs
    finally:
        _selection.reset(token)


def _work_run():
    context = execution.current()
    if context is None or context.depth:
        return None
    from . import work_runs
    try:
        run = work_runs.get(context.id)
    except Exception:
        return None
    if (run and run['id'] == context.id and run['owner'] == context.actor
            and (run.get('source_where') or run['session_id']) == context.where_key
            and run['status'] in ('running', 'pausing', 'stopping')):
        return run


@contextmanager
def request_scope(request_id=""):
    """提交的意向页仅关联当前执行来源的第一次 HTTP；准备失败不产生请求事实。"""
    ctx = execution.current()
    link = None
    if ctx is not None and isinstance(request_id, str) and re.fullmatch('[0-9a-f]{32}', request_id):
        link = (ctx.id, request_id)
    token = _request.set(link)
    try:
        yield
    finally:
        _request.reset(token)


def failure_fields(data):
    """Fixed labels and numbers only, including when projecting older event rows."""
    if not isinstance(data, dict):
        return {}
    code = data.get('failure')
    if code not in ('http', 'invalid_response', 'invalid_json', 'read_timeout', 'connect_timeout',
                    'pool_timeout', 'write_timeout', 'connect_error', 'read_error', 'write_error',
                    'remote_protocol', 'proxy', 'transport'):
        return {}
    result = dict(failure=code)
    status, limit = data.get('http_status'), data.get('limit_ms')
    if code == 'http' and type(status) is int and 400 <= status <= 599:
        result['http_status'] = status
    if type(limit) is int and 0 < limit < 10**12:
        result['limit_ms'] = limit
    return result


def finish(session_key, usage, success, milliseconds, *, retry=False, failure=None):
    kind = session_key if session_key in ('health', 'impression') else purpose.get()
    if kind not in (*_TASK_KINDS, 'health', 'impression'):
        kind = 'other'
    turn = _turn.get()
    run = _work_run() if kind == 'other' and not turn else None
    if run:
        kind = 'work'
    row = _counters()
    row.update(attempts=1, retries=int(retry), elapsed_ms=max(0, int(milliseconds)))
    row['returned' if success else 'failed'] = 1
    collect(row, usage)
    change = {kind: row}
    with _lock:
        _merge(_usage, change)
    if run and run['tid']:
        _persist(run['tid'], change, owner=run['owner'], where=run.get('source_where') or run['session_id'])
    elif kind == 'notice' and _selection.get() is not None:
        _merge(_selection.get(), change)
    elif turn and turn.source and kind in ('chat', 'other') and turn.source == _source():
        _merge(turn.costs, change)
    # 只记 HTTP 边界已有的结算数值；一条请求不按关联的任务或意向数量复制。
    ctx = execution.current()
    if ctx is not None:
        link = _request.get()
        if link and link[0] == ctx.id:
            _request.set(None)
        request_id = link[1] if link and link[0] == ctx.id and not retry else uuid4().hex
        values = {k: None if row['missing_' + k] else row[k] for k in ('input', 'output', 'cached')}
        if not success:
            values.update(failure_fields(failure))
        work_events.emit('model_request', context=ctx, status='returned' if success else 'failed',
                         ms=row['elapsed_ms'], details=dict(request_id=request_id, kind=kind,
                                                            retry=bool(retry), **values))


def snapshot():
    with _lock:
        return {kind: dict(row) for kind, row in _usage.items()}
