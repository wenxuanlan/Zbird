"""Opt-in single-row SQLite scheduler store. Import performs no I/O.

Use a dedicated new database, explicit install/initialize, caller-owned idle
connections, and trusted callers. No runner, lease, GC, default policy or model
calls. Retention is explicitly retain_all; capacity/privacy policy is external.
An ExecutionGrant is an in-memory, single-use-by-contract capability, NOT a
Python security boundary or a fence against an already running P1 writer.
Commit exceptions never deliver grants. Receipt misses never unlock work.
"""
from dataclasses import dataclass, replace
import json
import math
import sqlite3

from . import study_batch as batch
from .study_page import PreparedPage
from . import study_plan as plan


class StoreError(ValueError):
    pass


class Conflict(StoreError):
    pass


@dataclass(frozen=True)
class Attempt:
    token: plan.Token
    owner_id: str
    phase: str
    prior_phase: str | None = None
    prepared: PreparedPage | None = None
    terminal_outcome: str | None = None
    recovery_evidence: dict | None = None


@dataclass(frozen=True)
class Envelope:
    source_policy: str
    state: plan.PlannerState
    attempts: tuple[Attempt, ...]


@dataclass(frozen=True)
class Stored:
    store_rev: int
    envelope: Envelope


@dataclass(frozen=True)
class ExecutionGrant:
    token: plan.Token
    owner_id: str
    prepared: PreparedPage
    store_rev: int


# Fixed, closed schemas, not dynamic class-name import or __dict__ loading.
_SCHEMAS = {
    plan.Policy: ('policy_id', 'max_wait_ms', 'budget', 'page_limit'),
    plan.Token: ('epoch', 'floor_ms', 'policy', 'round_id', 'sequence', 'where_key', 'expected_cursor'),
    plan.Pending: ('token', 'unknown'),
    plan.PlannerState: ('epoch', 'floor_ms', 'policy', 'revision', 'round_id', 'last_now_ms', 'sequence', 'queue', 'waits', 'cursors', 'served', 'pending'),
    batch.Cursor: ('ts_ms', 'message_id'),
    batch.BatchInput: ('batch_id', 'epoch', 'where_key', 'expected', 'end', 'input_hash', 'message_ids', 'snapshot_json'),
    PreparedPage: ('batch', 'legacy_floor_ms', 'bot_name', 'master_uid', 'impression_per_person', 'room'),
    Attempt: ('token', 'owner_id', 'phase', 'prior_phase', 'prepared', 'terminal_outcome', 'recovery_evidence'),
}
_TAGS = {cls.__name__: cls for cls in _SCHEMAS}
_PHASES = ('reserved', 'prepared', 'inflight', 'unknown', 'settled')
_TERMINAL = ('committed', 'receipt_replayed', 'model_failed', 'precondition_failed', 'invalid_input', 'no_input')


def _int(v, minimum=0):
    if type(v) is not int or not minimum <= v <= 9223372036854775807:
        raise StoreError('invalid bounded integer')


def _text(v):
    if type(v) is not str or not v.strip():
        raise StoreError('nonempty text required')


def _keys(v, keys):
    if type(v) is not dict or set(v) != set(keys):
        raise StoreError('unknown or missing fields')


def _pairs(pairs):
    result = {}
    for k, v in pairs:
        if k in result:
            raise StoreError('duplicate JSON key')
        result[k] = v
    return result


def _bad_constant(_):
    raise StoreError('nonfinite JSON number')


def _loads(text):
    if type(text) is not str:
        raise StoreError('JSON text required')
    value = json.loads(text, object_pairs_hook=_pairs, parse_constant=_bad_constant)
    def finite(v):
        if type(v) is float and not math.isfinite(v):
            raise StoreError('nonfinite JSON number')
        if type(v) is dict:
            for x in v.values():
                finite(x)
        elif type(v) is list:
            for x in v:
                finite(x)
    finite(value)
    return value


def _encode(v):
    cls = type(v)
    if cls in _SCHEMAS:
        return dict(type=cls.__name__, version=1,
                    **{k: _encode(getattr(v, k)) for k in _SCHEMAS[cls]})
    if cls is tuple:
        return [_encode(x) for x in v]
    if cls is dict:
        return {k: _encode(x) for k, x in v.items()}
    if cls is int:
        _int(v, -9223372036854775808)
    elif v is not None and cls not in (str, bool):
        raise StoreError('unsupported value type')
    return v


def _decode(v):
    if type(v) is list:
        return tuple(_decode(x) for x in v)
    if type(v) is dict:
        tag = v.get('type')
        if type(tag) is not str or tag not in _TAGS:
            raise StoreError('unknown type tag')
        cls = _TAGS[tag]
        _keys(v, ('type', 'version', *_SCHEMAS[cls]))
        if type(v['version']) is not int or v['version'] != 1:
            raise StoreError('unknown value version')
        # Evidence is a deliberately closed record, not a dataclass tag.
        args = {k: (v[k] if k == 'recovery_evidence' else _decode(v[k])) for k in _SCHEMAS[cls]}
        return cls(**args)
    if type(v) is int:
        _int(v, -9223372036854775808)
    elif v is not None and type(v) not in (str, bool):
        raise StoreError('unsupported JSON scalar')
    return v


def _validate_value(v):
    cls = type(v)
    if cls in (plan.Policy, plan.Token, plan.Pending, plan.PlannerState):
        v.__post_init__()
    if cls in _SCHEMAS:
        for key in _SCHEMAS[cls]:
            _validate_value(getattr(v, key))
    elif cls is tuple:
        for x in v:
            _validate_value(x)
    elif cls is int:
        _int(v, -9223372036854775808)
    elif cls is dict:
        for x in v.values():
            _validate_value(x)
    elif v is not None and cls not in (str, bool):
        raise StoreError('unsupported value')


def _page(p, t):
    if type(p) is not PreparedPage or type(p.batch) is not batch.BatchInput:
        raise StoreError('original PreparedPage required')
    if type(p.bot_name) is not str or type(p.master_uid) is not str:
        raise StoreError('page text parameters required')
    _int(p.impression_per_person, -9223372036854775808)
    _int(p.room, -9223372036854775808)
    _int(p.legacy_floor_ms, 1)
    b = p.batch
    for c in (b.expected, b.end):
        if type(c) is not batch.Cursor:
            raise StoreError('Cursor required')
        _int(c.ts_ms)
        _int(c.message_id)
    for s in (b.batch_id, b.epoch, b.where_key, b.input_hash):
        _text(s)
    if type(b.message_ids) is not tuple:
        raise StoreError('message_ids tuple required')
    for i in b.message_ids:
        _int(i, 1)
    records = _loads(b.snapshot_json)
    if type(records) is not list or not 1 <= len(records) <= t.policy.page_limit:
        raise StoreError('invalid snapshot page size')
    for r in records:
        _keys(r, batch.FIELDS)
        for k in ('id', 'ts_ms'):
            _int(r[k], 1)
        for k in ('is_bot', 'is_master', 'mentions_bot'):
            _int(r[k])
        for k in ('where_key', 'who_id', 'who_name', 'text', 'raw', 'dedup'):
            if type(r[k]) is not str:
                raise StoreError('snapshot text field required')
        if r['ts_ms'] <= t.floor_ms:
            raise StoreError('snapshot before strict floor')
    if batch.make_batch(b.where_key, b.expected, records, epoch=b.epoch) != b:
        raise StoreError('batch identity/snapshot mismatch')
    if (p.legacy_floor_ms, b.epoch, b.where_key, (b.expected.ts_ms, b.expected.message_id)) != (t.floor_ms, t.epoch, t.where_key, t.expected_cursor):
        raise StoreError('page/token mismatch')


def _validate(e):
    if type(e) is not Envelope or e.source_policy != 'strict-after-legacy-floor':
        raise StoreError('unsupported envelope/source_policy')
    if type(e.state) is not plan.PlannerState or type(e.attempts) is not tuple:
        raise StoreError('invalid envelope values')
    _validate_value(e.state)
    pending = {(p.token.epoch, p.token.sequence): p for p in e.state.pending}
    seen = set()
    for a in e.attempts:
        if type(a) is not Attempt or type(a.token) is not plan.Token:
            raise StoreError('Attempt/Token required')
        _validate_value(a)
        t = a.token
        _text(a.owner_id)
        if type(a.phase) is not str or a.phase not in _PHASES:
            raise StoreError('invalid phase')
        key = (t.epoch, t.sequence)
        if key in seen:
            raise StoreError('duplicate attempt')
        seen.add(key)
        if (t.epoch, t.floor_ms, t.policy) != (e.state.epoch, e.state.floor_ms, e.state.policy) or t.sequence > e.state.sequence or t.round_id > e.state.round_id:
            raise StoreError('attempt/state mismatch')
        if a.prepared is not None:
            _page(a.prepared, t)
        if a.phase == 'reserved' and a.prepared is not None:
            raise StoreError('reserved has page')
        if a.phase in ('prepared', 'inflight') and a.prepared is None:
            raise StoreError('missing prepared page')
        if a.phase == 'unknown':
            if a.prior_phase not in ('reserved', 'prepared', 'inflight'):
                raise StoreError('invalid prior phase')
            if (a.prepared is None) != (a.prior_phase == 'reserved'):
                raise StoreError('unknown page/prior mismatch')
        elif a.prior_phase is not None:
            raise StoreError('unexpected prior phase')
        if a.phase == 'settled':
            if a.terminal_outcome not in _TERMINAL or key in pending:
                raise StoreError('invalid terminal attempt')
            if a.terminal_outcome in ('committed', 'receipt_replayed', 'model_failed') and a.prepared is None:
                raise StoreError('terminal requires page')
        else:
            p = pending.pop(key, None)
            if p is None or p.token != t or p.unknown != (a.phase == 'unknown') or a.terminal_outcome is not None:
                raise StoreError('pending/attempt mismatch')
        if a.recovery_evidence is not None:
            r = a.recovery_evidence
            _keys(r, ('resolution', 'original_owner', 'original_phase', 'batch_id', 'checked_ms'))
            if a.phase != 'settled' or a.terminal_outcome != 'receipt_replayed' or r['resolution'] != 'original_receipt' or r['original_owner'] != a.owner_id or r['original_phase'] not in ('reserved', 'prepared', 'inflight') or r['batch_id'] != a.prepared.batch.batch_id:
                raise StoreError('invalid recovery evidence')
            _int(r['checked_ms'])
    if pending:
        raise StoreError('orphan pending')


def _dump(e):
    _validate(e)
    return json.dumps(dict(format_version=1, source_policy=e.source_policy,
                           state=_encode(e.state), attempts=_encode(e.attempts)),
                      ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def _parse(text):
    v = _loads(text)
    _keys(v, ('format_version', 'source_policy', 'state', 'attempts'))
    if type(v['format_version']) is not int or v['format_version'] != 1:
        raise StoreError('unknown envelope version')
    e = Envelope(v['source_policy'], _decode(v['state']), _decode(v['attempts']))
    _validate(e)
    return e


def _idle(conn):
    if not isinstance(conn, sqlite3.Connection):
        raise StoreError('explicit SQLite connection required')
    if conn.in_transaction:
        raise StoreError('caller transaction is active')
    if conn.row_factory is not None and conn.row_factory is not sqlite3.Row:
        raise StoreError('unsupported row factory')
    if conn.text_factory is not str:
        raise StoreError('unsupported text factory')


def _atomic(conn, work):
    _idle(conn)
    owned = False
    committing = False
    try:
        conn.execute('BEGIN IMMEDIATE')
        owned = True
        result = work()
        if not conn.in_transaction:
            raise StoreError('owned transaction ended unexpectedly')
        committing = True
        conn.execute('COMMIT')
        return result
    except BaseException as original:
        if committing and hasattr(original, 'add_note'):
            original.add_note('store_write_unknown: no execution grant; reopen/reload original token, never replay model')
        if owned and conn.in_transaction:
            try:
                conn.execute('ROLLBACK')
            except BaseException as cleanup:
                if hasattr(original, 'add_note'):
                    original.add_note('ROLLBACK failed; recover/discard connection; cleanup is __cause__')
                raise original from cleanup
        raise


def install_store(conn):
    """Explicit DDL, ONLY in an empty dedicated database; no migration/idempotent install."""
    def work():
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'").fetchone():
            raise StoreError('install requires empty dedicated database')
        conn.execute('''CREATE TABLE study_store (singleton INTEGER PRIMARY KEY CHECK(singleton=1),
            format_version INTEGER NOT NULL, store_rev INTEGER NOT NULL,
            payload_json TEXT NOT NULL)''')
    _atomic(conn, work)


def _read(conn):
    rows = conn.execute('SELECT singleton,format_version,store_rev,payload_json FROM study_store').fetchall()
    if len(rows) != 1 or rows[0][0] != 1 or type(rows[0][1]) is not int or rows[0][1] != 1:
        raise StoreError('missing singleton or unknown table version')
    _int(rows[0][2])
    return Stored(rows[0][2], _parse(rows[0][3]))


def initialize(conn, *, state, source_policy, retention_policy):
    """Only fresh state; explicitly retain_all, no deletion or invented time limits."""
    if retention_policy != 'retain_all':
        raise StoreError('only explicit retain_all supported')
    if type(state) is not plan.PlannerState or state != plan.PlannerState(state.epoch, state.floor_ms, state.policy):
        raise StoreError('fresh PlannerState required')
    e = Envelope(source_policy, state, ())
    payload = _dump(e)
    def work():
        if conn.execute('SELECT 1 FROM study_store').fetchone():
            old = _read(conn)
            if old != Stored(0, e):
                raise StoreError('initialization is frozen')
            return old
        conn.execute('INSERT INTO study_store VALUES (1,1,0,?)', (payload,))
        return Stored(0, e)
    return _atomic(conn, work)


def load(conn):
    """Read only; never infer execution authorization from persisted phase."""
    _idle(conn)
    return _read(conn)


def _change(conn, expected_store_rev, transform):
    _int(expected_store_rev)
    def work():
        old = _read(conn)
        if old.store_rev != expected_store_rev:
            raise Conflict('store_rev mismatch')
        e, result = transform(old.envelope)
        rev = old.store_rev + 1
        _int(rev)
        payload = _dump(e)
        changed = conn.execute('UPDATE study_store SET store_rev=?,payload_json=? WHERE singleton=1 AND store_rev=?',
                               (rev, payload, old.store_rev))
        if changed.rowcount != 1:
            raise Conflict('store CAS lost')
        return Stored(rev, e), result
    return _atomic(conn, work)


def _attempt(e, token, owner_id):
    _text(owner_id)
    if type(token) is not plan.Token:
        raise StoreError('Token required')
    a = next((a for a in e.attempts if a.token == token), None)
    if a is None or a.owner_id != owner_id:
        raise Conflict('token/owner mismatch')
    return a


def _swap(e, old, new, state=None):
    return replace(e, state=e.state if state is None else state,
                   attempts=tuple(new if a == old else a for a in e.attempts))


def reserve(conn, *, candidates, complete_snapshot, round_id, now_ms, owner_id, expected_store_rev):
    _text(owner_id)
    def transform(e):
        s = e.state
        decision = plan.plan_round(candidates, s, complete_snapshot=complete_snapshot,
                                   epoch=s.epoch, floor_ms=s.floor_ms, policy=s.policy,
                                   round_id=round_id, now_ms=now_ms, expected_revision=s.revision)
        return replace(e, state=decision.next_state, attempts=e.attempts + tuple(
            Attempt(t, owner_id, 'reserved') for t in decision.selected)), decision
    return _change(conn, expected_store_rev, transform)


def bind_prepared(conn, *, token, owner_id, prepared, expected_store_rev):
    def transform(e):
        a = _attempt(e, token, owner_id)
        if a.phase != 'reserved':
            raise Conflict('bind requires reserved')
        _page(prepared, token)
        return _swap(e, a, replace(a, phase='prepared', prepared=prepared)), None
    return _change(conn, expected_store_rev, transform)[0]


def _start(conn, token, old_owner, new_owner, expected_store_rev):
    _text(new_owner)
    def transform(e):
        a = _attempt(e, token, old_owner)
        if a.phase != 'prepared':
            raise Conflict('start/claim requires prepared; no TTL takeover')
        return _swap(e, a, replace(a, phase='inflight', owner_id=new_owner)), a.prepared
    stored, page = _change(conn, expected_store_rev, transform)
    return stored, ExecutionGrant(token, new_owner, page, stored.store_rev)


def start(conn, *, token, owner_id, expected_store_rev):
    return _start(conn, token, owner_id, owner_id, expected_store_rev)


def claim_start(conn, *, token, old_owner_id, new_owner_id, expected_store_rev):
    if old_owner_id == new_owner_id:
        raise StoreError('claim requires a new owner')
    return _start(conn, token, old_owner_id, new_owner_id, expected_store_rev)


def finish(conn, *, token, owner_id, outcome, now_ms, expected_store_rev):
    """Trusted owner reports known outcomes only; unknown resolved via receipt API."""
    def transform(e):
        a = _attempt(e, token, owner_id)
        allowed = ('no_input', 'invalid_input', 'precondition_failed') if a.phase == 'reserved' else _TERMINAL + ('commit_unknown',) if a.phase == 'inflight' else ()
        if type(outcome) is not str or outcome not in allowed:
            raise Conflict('outcome not allowed for phase')
        state = plan.settle(e.state, token, outcome=outcome, now_ms=now_ms, expected_revision=e.state.revision)
        unknown = outcome == 'commit_unknown'
        new = replace(a, phase='unknown' if unknown else 'settled', prior_phase=a.phase if unknown else None,
                      terminal_outcome=None if unknown else outcome)
        return _swap(e, a, new, state), None
    return _change(conn, expected_store_rev, transform)[0]


def recover_pending(conn, *, token, owner_id, now_ms, expected_store_rev):
    """Explicitly mark a leftover attempt unknown, never grant execution."""
    def transform(e):
        a = _attempt(e, token, owner_id)
        if a.phase not in ('reserved', 'prepared', 'inflight'):
            raise Conflict('not a recoverable pending phase')
        state = plan.settle(e.state, token, outcome='commit_unknown', now_ms=now_ms, expected_revision=e.state.revision)
        return _swap(e, a, replace(a, phase='unknown', prior_phase=a.phase), state), None
    return _change(conn, expected_store_rev, transform)[0]


def recover_receipt(conn, business_conn, *, token, owner_id, now_ms, expected_store_rev):
    """Return (Stored, original receipt value or None). Miss leaves unknown intact.

    No negative authentication/cancellation API: termination and absence of late
    writers cannot be certified here. Never call run_prepared on recovery.
    None means no receipt resolution BY THIS CALL, not necessarily still unknown:
    inspect returned Stored, since another owner may have settled concurrently.
    Multiple conservative reads can defer a newly arriving receipt until next call.
    """
    _idle(business_conn)
    old = load(conn)
    if old.store_rev != expected_store_rev:
        raise Conflict('store_rev mismatch')
    a = _attempt(old.envelope, token, owner_id)
    if a.phase != 'unknown':
        raise Conflict('recovery requires unknown')
    if a.prepared is None:
        return old, None
    # One read snapshot verifies frozen state and strict receipt JSON, including
    # duplicate keys that P1's ordinary JSON decoder intentionally does not catch.
    receipt = batch.lookup_receipt(business_conn, a.prepared.batch)
    business_conn.execute('BEGIN')
    try:
        row = business_conn.execute('SELECT epoch,legacy_floor_ms,policy FROM study_state WHERE singleton=1').fetchone()
        if row is None or tuple(row) != (token.epoch, token.floor_ms, old.envelope.source_policy):
            raise StoreError('business frozen state mismatch')
        original = a.prepared.batch
        raw = business_conn.execute('''SELECT epoch,where_key,expected_ts,expected_id,
            end_ts,end_id,input_hash,identity_json,result_json FROM study_batches WHERE batch_id=?''',
            (original.batch_id,)).fetchone()
        identity = (original.epoch, original.where_key, original.expected.ts_ms,
                    original.expected.message_id, original.end.ts_ms, original.end.message_id,
                    original.input_hash, json.dumps(list(original.message_ids), separators=(',', ':')))
        if raw is not None and tuple(raw[:8]) != identity:
            raise StoreError('receipt snapshot identity mismatch')
        value = None if raw is None else _loads(raw[8])
        if raw is not None and type(value) is not dict:
            raise StoreError('receipt result must be object')
    except BaseException as original:
        try:
            business_conn.execute('ROLLBACK')
        except BaseException as cleanup:
            raise original from cleanup
        raise
    business_conn.execute('ROLLBACK')
    batch.validate_state(business_conn, epoch=token.epoch, legacy_floor_ms=token.floor_ms)
    if receipt is None or raw is None:
        return load(conn), None
    if type(receipt) is not batch.CommitResult or receipt.batch_id != a.prepared.batch.batch_id or receipt.replayed is not True or receipt.db_committed is not True or type(receipt.value) is not dict or receipt.value != value:
        raise StoreError('invalid original receipt')
    def transform(e):
        current = _attempt(e, token, owner_id)
        if current != a:
            raise Conflict('recovery attempt changed')
        state = plan.settle(e.state, token, outcome='receipt_replayed', now_ms=now_ms, expected_revision=e.state.revision)
        evidence = dict(resolution='original_receipt', original_owner=owner_id,
                        original_phase=a.prior_phase, batch_id=a.prepared.batch.batch_id, checked_ms=now_ms)
        return _swap(e, a, replace(a, phase='settled', prior_phase=None,
                                  terminal_outcome='receipt_replayed', recovery_evidence=evidence), state), None
    stored, _ = _change(conn, expected_store_rev, transform)
    return stored, receipt.value
