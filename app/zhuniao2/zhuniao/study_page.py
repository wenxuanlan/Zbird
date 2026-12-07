"""Opt-in single-page orchestration; no application/config imports or I/O on import.

Caller owns an idle connection exclusively for each call. DI callbacks are trusted:
render/request must not operate on that connection; request must return only
independently reviewed products (the real study.request_products does this).
Arbitrary injected callbacks are not enforced by this adapter. apply must be the real study
_apply_products and use only its supplied BatchWrite. This is not a sandbox.
Retain the original PreparedPage for recovery BEFORE preparing another page.
Unknown commits require caller-led connection recovery and original receipt lookup;
this adapter never retries, migrates, delivers mirrors, or recovers connections.

Long input: one frozen snapshot may be rendered as several budget-sized segments.
Every segment is generated and independently reviewed from the same frozen source
(one message may be split into contiguous ``【片段 i/n】`` pieces of its original
text); products are aggregated and committed once, so a failed segment leaves no
products, no cursor and no receipt. The batch snapshot/hash always stay the
original full messages.
"""
from dataclasses import dataclass
import inspect
import json
from typing import Any

from . import study_batch as batch_api
from .study_review import REASON_CODES, report_failure


@dataclass(frozen=True)
class PreparedPage:
    batch: batch_api.BatchInput
    legacy_floor_ms: int
    bot_name: str
    master_uid: str
    impression_per_person: int
    room: int
    until: batch_api.Cursor | None = None
    input_budget: int | None = None


@dataclass(frozen=True)
class PageOutcome:
    status: str
    batch_id: str | None = None
    expected: batch_api.Cursor | None = None
    end: batch_api.Cursor | None = None
    db_committed: bool | None = False
    replayed: bool = False
    retry_action: str = 'caller_decision'
    products: Any = None
    stage: str | None = None
    error_type: str | None = None
    mirror_state: str = 'not_delivered_by_this_adapter'
    retry_reason: str | None = None


class _BudgetExhausted(ValueError):
    """One message cannot be sliced small enough to fit the segment budget."""


class _AggregateError(ValueError):
    """Segments cannot be merged without losing or contradicting frozen sidecars."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


_KEYS = ('事件', '印象', '档案', '说法', '知识', '记住')


def _parameters(bot_name, master_uid, impression_per_person, room):
    if not isinstance(bot_name, str) or not isinstance(master_uid, str):
        raise TypeError('bot_name and master_uid must be strings')
    if type(impression_per_person) is not int or type(room) is not int:
        raise TypeError('impression_per_person and room must be integers')


def _outcome(status, batch=None, **fields):
    return PageOutcome(status, batch.batch_id if batch else None,
                       batch.expected if batch else None,
                       batch.end if batch else None, **fields)


def _cursor_order(message) -> tuple[int, int]:
    return int(message['ts_ms']), int(message['id'])


def _accepts_keyword(callback, name: str) -> bool:
    """True when a callback can take one optional keyword without breaking."""

    try:
        parameters = inspect.signature(callback).parameters
    except (TypeError, ValueError):
        return False
    if name in parameters:
        return True
    return any(p.kind is inspect.Parameter.VAR_KEYWORD for p in parameters.values())


def _piece(render_page, message, text, part, bot_name) -> str:
    piece = dict(message)
    piece['text'] = text
    piece['_part'] = part
    return render_page([piece], bot_name=bot_name)[0]


def _fragment(message, budget, render_page, bot_name) -> list[str]:
    """Split one message into contiguous full-coverage pieces that each fit."""

    text = str(message['text'])
    count = 1
    while True:
        # Worst-case marker width for this fragment count; shorter indexes are safe.
        prefix = _piece(render_page, message, '', (count, count), bot_name)
        width = budget - len(prefix) - 1  # the joining newline must fit too
        if width < 1:
            raise _BudgetExhausted('rendered header alone exceeds the budget')
        needed = max(1, -(-len(text) // width))
        if needed <= count:
            break
        count = needed
    return [_piece(render_page, message, text[index * width:(index + 1) * width],
                   (index + 1, count), bot_name)
            for index in range(count)]


def _segments(snapshot, budget, render_page, bot_name) -> list[str]:
    """Render the frozen snapshot into ordered segments of at most budget chars."""

    if budget is None:
        return [render_page(snapshot, bot_name=bot_name)[0]]
    lines: list[str] = []
    for message in snapshot:
        whole = render_page([message], bot_name=bot_name)[0]
        if len(whole) + 1 <= budget:
            lines.append(whole)
        else:
            lines.extend(_fragment(message, budget, render_page, bot_name))
    segments: list[str] = []
    current: list[str] = []
    size = 0
    for line in lines:
        if current and size + len(line) + 1 > budget:
            segments.append('\n'.join(current))
            current, size = [], 0
        current.append(line)
        size += len(line) + 1
    if current:
        segments.append('\n'.join(current))
    return segments


def _merge_parts(parts: list[dict]) -> dict:
    """Aggregate six product keys and the reviewed sidecars without losing any."""

    merged: dict[str, Any] = {key: [] for key in _KEYS}
    for part in parts:
        for key in _KEYS:
            items = part.get(key)
            if items is None:
                continue
            if not isinstance(items, list):
                raise _AggregateError('shape_invalid')
            merged[key].extend(items)
    present = ['_profile_history' in part for part in parts]
    if any(present) and not all(present):
        raise _AggregateError('profile_history_drift')
    if all(present):
        frozen = [json.dumps(part['_profile_history'], sort_keys=True,
                             ensure_ascii=False) for part in parts]
        if len(set(frozen)) != 1:
            raise _AggregateError('profile_history_drift')
        merged['_profile_history'] = parts[0]['_profile_history']
    plans_present = ['_expression_plans' in part for part in parts]
    if any(plans_present):
        for part, has in zip(parts, plans_present):
            if not has and part.get('说法'):
                raise _AggregateError('mixed_expression_plans')
        plans: list = []
        seen: dict[str, str] = {}
        for part in parts:
            items = part.get('_expression_plans')
            if items is None:
                continue
            if not isinstance(items, list):
                raise _AggregateError('shape_invalid')
            for item in items:
                if not isinstance(item, dict):
                    raise _AggregateError('shape_invalid')
                key = str(item.get('item_hash'))
                blob = json.dumps(item, sort_keys=True, ensure_ascii=False, default=str)
                if key in seen:
                    if seen[key] != blob:
                        raise _AggregateError('conflicting_expression_plan')
                    continue
                seen[key] = blob
                plans.append(item)
        merged['_expression_plans'] = plans
    return merged


def prepare_page(conn, where_key, *, epoch, legacy_floor_ms, limit,
                 bot_name, master_uid, impression_per_person, room,
                 until=None, input_budget=None):
    """Read one snapshot, with two state assertions even for an empty page.

    ``until`` (optional Cursor) caps the batch at an inclusive cursor: only the
    frozen read_page prefix up to it is batched, so the cursor never jumps past
    it. ``input_budget`` (optional positive char budget) is carried to
    run_prepared; the default is derived there from the model window.
    """
    try:
        _parameters(bot_name, master_uid, impression_per_person, room)
        if until is not None and not isinstance(until, batch_api.Cursor):
            raise TypeError('until must be a Cursor or None')
        if input_budget is not None and (type(input_budget) is not int or input_budget <= 0):
            raise TypeError('input_budget must be a positive integer or None')
    except Exception as exc:
        return _outcome('invalid_input', stage='parameters', error_type=type(exc).__name__)
    try:
        batch_api.validate_state(conn, epoch=epoch, legacy_floor_ms=legacy_floor_ms)
        expected = batch_api.get_cursor(conn, where_key)
        messages = batch_api.read_page(conn, where_key, expected, limit=limit,
                                       legacy_floor_ms=legacy_floor_ms)
        batch_api.validate_state(conn, epoch=epoch, legacy_floor_ms=legacy_floor_ms)
        if until is not None:
            upper = (int(until.ts_ms), int(until.message_id))
            kept = []
            for message in messages:
                if _cursor_order(message) > upper:
                    break
                kept.append(message)
            messages = kept
        if not messages:
            return _outcome('no_input', retry_action='wait_for_input')
        batch = batch_api.make_batch(where_key, expected, messages, epoch=epoch)
        return PreparedPage(batch, legacy_floor_ms, bot_name, master_uid,
                            impression_per_person, room, until, input_budget)
    except Exception as exc:
        return _outcome('precondition_failed', stage='prepare', error_type=type(exc).__name__)


def _page_budget(prepared, input_budget, batch, request_names, history_args):
    """Explicit override, then the prepared budget, then the real model window."""

    budget = input_budget if input_budget is not None else prepared.input_budget
    if budget is not None:
        return budget
    from . import study
    from .config import get_config
    return study.digest_char_budget(
        get_config(), where_key=batch.where_key, names=request_names,
        history=history_args.get('profile_history'),
        master_uid=prepared.master_uid,
        impression_per_person=prepared.impression_per_person,
        room=prepared.room)


def run_prepared(conn, prepared, *, render_page, ask_json, request_products,
                 apply_products, committed_ms, input_budget=None,
                 diagnostics=None, retry_reason=None):
    """Recover original receipt first; otherwise request outside the write tx.

    At the commit stage, db_committed=False requires confirmed rollback before
    apply and COMMIT. Other commit exceptions are conservatively unknown.
    Optional ``input_budget``/``diagnostics``/``retry_reason`` default to the old
    behaviour; diagnostics never receives source text, only fixed codes.
    """
    try:
        if not isinstance(prepared, PreparedPage):
            raise TypeError('expected PreparedPage')
        _parameters(prepared.bot_name, prepared.master_uid,
                    prepared.impression_per_person, prepared.room)
        if type(committed_ms) is not int or committed_ms < 0:
            raise TypeError('committed_ms must be a nonnegative integer')
        if input_budget is not None and (type(input_budget) is not int or input_budget <= 0):
            raise TypeError('input_budget must be a positive integer or None')
        if retry_reason is not None and retry_reason not in REASON_CODES:
            raise TypeError('retry_reason must be a fixed reason code')
        if diagnostics is not None and not (callable(diagnostics) or isinstance(diagnostics, dict)):
            raise TypeError('diagnostics must be callable, a dict, or None')
        for callback in (render_page, ask_json, request_products, apply_products):
            if not callable(callback):
                raise TypeError('explicit callable required')
    except Exception as exc:
        return _outcome('invalid_input', stage='parameters', error_type=type(exc).__name__)
    batch = prepared.batch
    try:
        receipt = batch_api.lookup_receipt(conn, batch)
        batch_api.validate_state(conn, epoch=batch.epoch,
                                 legacy_floor_ms=prepared.legacy_floor_ms)
    except Exception as exc:
        # Do not expose unvalidated/tampered batch fields in the error outcome.
        return _outcome('precondition_failed', stage='lookup', error_type=type(exc).__name__)
    if receipt is not None:
        return _outcome('receipt_replayed', batch, db_committed=True, replayed=True,
                        retry_action='none', products=receipt.value)
    try:
        snapshot = json.loads(batch.snapshot_json)
        _, names = render_page(snapshot, bot_name=prepared.bot_name)
        request_names, apply_names = dict(names), dict(names)
        batch_api.validate_state(conn, epoch=batch.epoch,
                                 legacy_floor_ms=prepared.legacy_floor_ms)
    except Exception as exc:
        return _outcome('precondition_failed', batch, stage='render', error_type=type(exc).__name__)
    from . import profile_entries
    history_args = ({'profile_history': profile_entries.correction_snapshot(conn, request_names)}
                    if profile_entries.installed(conn) else {})
    from . import expression_learning
    from .impression_provenance import evidence
    # Full frozen source is kept: it is verified against exact message hashes, so
    # sliced text can never be substituted for it.
    source_evidence = evidence(snapshot, 'batch:' + batch.batch_id)
    expression_args = ({'source_evidence': source_evidence, 'expression_conn': conn}
                       if expression_learning.installed(conn) else {})
    deferred = _accepts_keyword(request_products, 'prepare_expressions')
    try:
        budget = _page_budget(prepared, input_budget, batch, request_names, history_args)
    except Exception as exc:
        return _outcome('precondition_failed', batch, stage='budget',
                        error_type=type(exc).__name__)
    if budget is None:
        return _outcome('precondition_failed', batch, stage='budget',
                        retry_reason='input_budget_exhausted')
    try:
        segments = _segments(snapshot, budget, render_page, prepared.bot_name)
    except _BudgetExhausted:
        return _outcome('precondition_failed', batch, stage='budget',
                        retry_reason='input_budget_exhausted')
    except Exception as exc:
        return _outcome('precondition_failed', batch, stage='render',
                        error_type=type(exc).__name__)
    notes_supported = _accepts_keyword(request_products, 'diagnostics')
    hint_supported = _accepts_keyword(request_products, 'retry_reason')

    def forward(notes: dict) -> None:
        """把分段回调的固定码失败转发给调用方的诊断通道（原文不出现）。"""

        if not notes:
            return
        report_failure(diagnostics, notes.get('stage') or 'model',
                       notes.get('reason') or 'model_failed',
                       attempt=notes.get('attempt'), error_type=notes.get('error_type'))

    parts: list[dict] = []
    room_left = prepared.room
    for segment in segments:
        notes: dict[str, Any] = {}
        call: dict[str, Any] = dict(
            room=room_left, master_uid=prepared.master_uid,
            impression_per_person=prepared.impression_per_person,
            ask_json=ask_json, **history_args, **expression_args)
        if notes_supported:
            call['diagnostics'] = notes
        if deferred:
            call['prepare_expressions'] = False
        if hint_supported and retry_reason is not None:
            call['retry_reason'] = retry_reason
        try:
            data = request_products(batch.where_key, segment, request_names, **call)
        except Exception as exc:
            stage = notes.get('stage') or 'model'
            error_type = notes.get('error_type') or type(exc).__name__
            if notes:
                forward(notes)
            else:
                report_failure(diagnostics, stage, 'generation_exception',
                               error_type=error_type)
            return _outcome('model_failed', batch, retry_action='retry_same_page',
                            stage=stage, error_type=error_type,
                            retry_reason=notes.get('reason'))
        if not isinstance(data, dict):
            stage = notes.get('stage') or 'model'
            if notes:
                forward(notes)
            else:
                report_failure(diagnostics, stage, 'not_an_object')
            return _outcome('model_failed', batch, retry_action='retry_same_page',
                            stage=stage, error_type=notes.get('error_type'),
                            retry_reason=notes.get('reason'))
        parts.append(data)
        said = data.get('说法')
        if isinstance(said, list):
            room_left = max(0, room_left - len(said))
    try:
        batch_api.validate_state(conn, epoch=batch.epoch,
                                 legacy_floor_ms=prepared.legacy_floor_ms)
    except Exception as exc:
        return _outcome('precondition_failed', batch, stage='post_model', error_type=type(exc).__name__)
    try:
        data = parts[0] if len(parts) == 1 else _merge_parts(parts)
    except _AggregateError as exc:
        report_failure(diagnostics, 'invalid_output', exc.code)
        return _outcome('precondition_failed', batch, stage='aggregate',
                        retry_reason=exc.code)
    if deferred:
        # Plans are prepared once on the aggregated page: one version per key, and
        # the full frozen evidence is sent once instead of once per segment.
        from . import study
        from .config import get_config
        if expression_learning.installed(conn):
            try:
                fits = study.expression_packet_fits(get_config(), data, source_evidence)
            except Exception:
                fits = False
            if not fits:
                report_failure(diagnostics, 'expression_prepare', 'input_budget_exhausted')
                return _outcome('precondition_failed', batch, stage='expression_prepare',
                                retry_reason='input_budget_exhausted')
        try:
            owned = not conn.in_transaction
            if owned:
                conn.execute('BEGIN')
            try:
                data['_expression_plans'] = expression_learning.prepare(
                    conn, data, source_evidence, ask_json=ask_json)
            finally:
                if owned:
                    conn.rollback()
        except Exception as exc:
            report_failure(diagnostics, 'expression_prepare', 'prepare_failed',
                           error_type=type(exc).__name__)
            return _outcome('model_failed', batch, retry_action='retry_same_page',
                            stage='expression_prepare', retry_reason='prepare_failed',
                            error_type=type(exc).__name__)
    def apply(writer):
        # Trusted in-process sidecar: preserve the established callback signature.
        writer._impression_evidence = source_evidence
        return batch_api.ApplyResult(apply_products(data, apply_names, batch.where_key, _batch=writer))

    with batch_api.observe_rollback() as rollback_errors:
        try:
            result = batch_api.commit_batch(
                conn, batch, apply,
                committed_ms=committed_ms)
        except Exception as exc:
            if rollback_errors and rollback_errors[-1] is exc:
                return _outcome('precondition_failed', batch, db_committed=False,
                                stage='commit', error_type=type(exc).__name__)
            return _outcome('commit_unknown', batch, db_committed=None,
                            retry_action='recover_connection_then_lookup_original',
                            stage='commit', error_type=type(exc).__name__)
    return _outcome('receipt_replayed' if result.replayed else 'committed', batch,
                    db_committed=True, replayed=result.replayed,
                    retry_action='none', products=result.value)
