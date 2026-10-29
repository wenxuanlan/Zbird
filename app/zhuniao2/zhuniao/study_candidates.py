"""Opt-in complete candidate observation on one caller-owned SQLite snapshot.

No connection creation, initialization, writes, recovery, or production defaults.
Caller serializes connection and immutable planner state use, and supplies stable
mappings. Revision comparison is input validation, not CAS. A snapshot is not a
lease: dispatch must still check the prepared page against the reserved token.
Only None/sqlite3.Row and str factories are supported. Trusted SQLite connection
subclasses/SQL environments are not a security boundary.
"""
from collections.abc import Mapping
import sqlite3

from .message_cold import source_sql
from .study_plan import Candidate, PlannerState, Policy


def _int(value, name, minimum=0):
    if type(value) is not int or value < minimum:
        raise ValueError(f'{name} must be an integer >= {minimum}')


def _text(value, name):
    if type(value) is not str or not value.strip():
        raise ValueError(f'{name} must be nonempty text')


def read_candidates(conn: sqlite3.Connection, *, state: PlannerState,
                    epoch: str, floor_ms: int, policy: Policy,
                    source_policy: str, now_ms: int,
                    expected_revision: int,
                    min_turns_by_chat: Mapping[str, int],
                    new_wait_since_ms: Mapping[str, int]) -> tuple[Candidate, ...]:
    """Read exact floor/cursor-after counts, including explicit empty queue keys.

    Existing waits survive continuous backlog. Pending keys observe current DB
    cursors/counts but retain old waits; only the planner/recovery owner can
    settle their original tokens. Empty observations never authorize recovery.
    Missing thresholds/first waits fail rather than inventing a waiting policy.
    On cleanup failure no candidates are delivered; recover/discard connection.
    """
    if not isinstance(conn, sqlite3.Connection):
        raise TypeError('explicit sqlite3.Connection required')
    if conn.in_transaction:
        raise ValueError('caller connection already in_transaction')
    if conn.row_factory is not None and conn.row_factory is not sqlite3.Row:
        raise ValueError('row_factory must be None or sqlite3.Row')
    if conn.text_factory is not str:
        raise ValueError('text_factory must be str')
    if type(state) is not PlannerState or type(policy) is not Policy:
        raise ValueError('PlannerState and Policy required')
    state.__post_init__()
    policy.__post_init__()
    _text(epoch, 'epoch')
    _int(floor_ms, 'floor_ms', 1)
    _int(now_ms, 'now_ms')
    _int(expected_revision, 'expected_revision')
    if (epoch, floor_ms, policy) != (state.epoch, state.floor_ms, state.policy):
        raise ValueError('epoch/floor/policy mismatch')
    if expected_revision != state.revision:
        raise ValueError('revision mismatch')
    if now_ms < state.last_now_ms:
        raise ValueError('clock moved backwards')
    _text(source_policy, 'source_policy')
    if source_policy != 'strict-after-legacy-floor':
        raise ValueError('unsupported source_policy')
    if not isinstance(min_turns_by_chat, Mapping) or not isinstance(new_wait_since_ms, Mapping):
        raise TypeError('explicit mappings required')
    # Execute caller mapping protocols only before BEGIN, never in the snapshot.
    thresholds = dict(min_turns_by_chat)
    new_waits = dict(new_wait_since_ms)
    for key, threshold in thresholds.items():
        _text(key, 'threshold key')
        _int(threshold, 'min_turns', 1)
    for key, when in new_waits.items():
        _text(key, 'wait key')
        _int(when, 'wait_since_ms')
        if when > now_ms:
            raise ValueError('future wait')
    waits = dict(state.waits)
    pending = {item.token.where_key for item in state.pending}
    # Mapping implementations must not take ownership of the connection either.
    if conn.in_transaction:
        raise ValueError('caller connection already in_transaction')
    owned = False
    try:
        conn.execute('BEGIN')
        owned = True
        # This first SELECT, not deferred BEGIN, pins the main DB snapshot.
        row = conn.execute('SELECT epoch,legacy_floor_ms,policy FROM study_state WHERE singleton=1').fetchone()
        if row is None:
            raise ValueError('explicit initialized study_state required')
        _text(row[0], 'stored epoch')
        _int(row[1], 'stored floor', 1)
        _text(row[2], 'stored source_policy')
        if tuple(row) != (epoch, floor_ms, source_policy):
            raise ValueError('stored epoch/floor/source_policy mismatch')
        cursors = {}
        for key, ts, message_id in conn.execute('SELECT where_key,last_ts_ms,last_id FROM study_cursors').fetchall():
            _text(key, 'cursor key')
            _int(ts, 'cursor timestamp')
            _int(message_id, 'cursor id')
            if (ts, message_id) < (floor_ms, 0) or key in cursors:
                raise ValueError('invalid or duplicate stored cursor')
            cursors[key] = (ts, message_id)
        keys = set(state.queue) | set(cursors)
        for (key,) in conn.execute('SELECT DISTINCT where_key FROM ' + source_sql(conn) + ' WHERE ts_ms>?', (floor_ms,)).fetchall():
            _text(key, 'message key')
            keys.add(key)
        observations = []
        for key in sorted(keys):
            if key not in thresholds:
                raise ValueError(f'missing min_turns for {key!r}')
            cursor = cursors.get(key, (floor_ms, 0))
            count = conn.execute('SELECT COUNT(*) FROM ' + source_sql(conn) + '''
                WHERE where_key=? AND ts_ms>?
                  AND (ts_ms>? OR (ts_ms=? AND id>?))''',
                (key, floor_ms, cursor[0], cursor[0], cursor[1])).fetchone()[0]
            _int(count, 'pending_count')
            when = None
            if count:
                if key in waits:
                    when = waits[key]
                    if key not in pending and key in new_waits and new_waits[key] != when:
                        raise ValueError('continuous backlog wait changed')
                else:
                    if key not in new_waits:
                        raise ValueError(f'missing first wait for {key!r}')
                    when = new_waits[key]
            observations.append((key, count, when, thresholds[key], cursor))
    except BaseException as original:
        if owned:
            try:
                conn.execute('ROLLBACK')
            except BaseException as cleanup:
                if hasattr(original, 'add_note'):
                    original.add_note('ROLLBACK failed; caller must recover/discard connection; cleanup error is __cause__')
                raise original from cleanup
        raise
    # A failed normal ROLLBACK propagates without delivering any observations.
    conn.execute('ROLLBACK')
    return tuple(Candidate(*values) for values in observations)

