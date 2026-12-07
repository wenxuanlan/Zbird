"""Opt-in SQLite batch primitives; importing this module performs no I/O.

Call install_schema and initialize explicitly on an idle caller-owned connection.
Batch apply callbacks MUST use only BatchWrite for DB work: no transaction control, network,
files, or new connections. This is a protocol, not a Python security sandbox.
No production wiring, model calls, or filesystem sink lives here.
Outbox delivery is explicit, bounded, and uses a caller-provided trusted sink.
"""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import hashlib
import json
import sqlite3
from typing import Any, Callable, Mapping, Sequence
from .message_cold import source_sql

MAX_PAGE_SIZE = 1000
FIELDS = ('id', 'ts_ms', 'where_key', 'who_id', 'who_name', 'text',
          'is_bot', 'is_master', 'mentions_bot', 'raw', 'dedup')


class BatchError(ValueError):
    """Invalid initialization, input, or callback protocol."""


class StaleBatch(BatchError):
    """Cursor or source snapshot changed; do not apply this batch."""


@dataclass(frozen=True, order=True)
class Cursor:
    ts_ms: int
    message_id: int


@dataclass(frozen=True)
class BatchInput:
    batch_id: str
    epoch: str
    where_key: str
    expected: Cursor
    end: Cursor
    input_hash: str
    message_ids: tuple[int, ...]
    snapshot_json: str


@dataclass(frozen=True)
class ApplyResult:
    value: Mapping[str, Any]


@dataclass(frozen=True)
class CommitResult:
    batch_id: str
    value: dict[str, Any]
    replayed: bool
    db_committed: bool = True


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(',', ':'), allow_nan=False)


def _int(value: Any, name: str, minimum: int = 0) -> None:
    if type(value) is not int or value < minimum:
        raise BatchError(f'{name} must be an integer >= {minimum}')


def _text(value: Any, name: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise BatchError(f'{name} must be nonempty text')


def _cursor(value: Cursor) -> None:
    if not isinstance(value, Cursor):
        raise BatchError('expected Cursor')
    _int(value.ts_ms, 'ts_ms')
    _int(value.message_id, 'message_id')


def _idle(conn: sqlite3.Connection) -> None:
    if not isinstance(conn, sqlite3.Connection):
        raise BatchError('explicit sqlite3.Connection required')
    if conn.in_transaction:
        raise BatchError('caller connection already in_transaction')
    if conn.row_factory not in (None, sqlite3.Row):
        raise BatchError('row_factory must be None or sqlite3.Row')
    if conn.text_factory is not str:
        raise BatchError('text_factory must be str')


_rollback_observer: ContextVar[list[BaseException] | None] = ContextVar(
    'study_batch_rollback_observer', default=None)


@contextmanager
def observe_rollback():
    """Collect the next commit_batch's original error on confirmed pre-apply rollback."""
    errors: list[BaseException] = []
    token = _rollback_observer.set(errors)
    try:
        yield errors
    finally:
        _rollback_observer.reset(token)


def _atomic(conn: sqlite3.Connection, work: Callable[[], Any], *,
            on_rollback: Callable[[BaseException], None] | None = None) -> Any:
    _idle(conn)
    begun = commit_attempted = False
    try:
        conn.execute('BEGIN IMMEDIATE')
        begun = True
        result = work()
        if not conn.in_transaction:
            raise BatchError('callback ended owned transaction')
        commit_attempted = True
        conn.execute('COMMIT')
        return result
    except BaseException as original:
        if conn.in_transaction:
            try:
                conn.execute('ROLLBACK')
            except BaseException as rollback_error:
                # Keep the triggering failure primary. The caller must discard or
                # explicitly recover this connection: rollback is NOT confirmed.
                if hasattr(original, 'add_note'):
                    original.add_note('ROLLBACK failed; caller must recover/discard connection: '
                                      + repr(rollback_error))
                raise original from rollback_error
            if on_rollback is not None and begun and not commit_attempted and not conn.in_transaction:
                on_rollback(original)
        raise


_SCHEMA = (
    '''CREATE TABLE IF NOT EXISTS study_state (
        singleton INTEGER PRIMARY KEY CHECK(singleton=1), epoch TEXT NOT NULL,
        legacy_floor_ms INTEGER NOT NULL CHECK(legacy_floor_ms>0),
        policy TEXT NOT NULL, initialized_ms INTEGER NOT NULL)''',
    '''CREATE TABLE IF NOT EXISTS study_cursors (
        where_key TEXT PRIMARY KEY, last_ts_ms INTEGER NOT NULL, last_id INTEGER NOT NULL)''',
    '''CREATE TABLE IF NOT EXISTS study_batches (
        batch_id TEXT PRIMARY KEY, epoch TEXT NOT NULL, where_key TEXT NOT NULL,
        expected_ts INTEGER NOT NULL, expected_id INTEGER NOT NULL,
        end_ts INTEGER NOT NULL, end_id INTEGER NOT NULL, input_hash TEXT NOT NULL,
        identity_json TEXT NOT NULL, result_json TEXT NOT NULL, committed_ms INTEGER NOT NULL,
        UNIQUE(epoch,where_key,expected_ts,expected_id))''',
    '''CREATE TABLE IF NOT EXISTS study_mirror_outbox (
        event_id TEXT PRIMARY KEY, batch_id TEXT NOT NULL, seq INTEGER NOT NULL,
        kind TEXT NOT NULL, record_json TEXT NOT NULL, delivered_ms INTEGER,
        UNIQUE(batch_id,seq))''',
)


def install_schema(conn: sqlite3.Connection) -> None:
    """Explicit opt-in DDL only; does not create/modify the messages table."""
    def work() -> None:
        for sql in _SCHEMA:
            conn.execute(sql)
    _atomic(conn, work)


def initialize(conn: sqlite3.Connection, *, epoch: str,
               legacy_floor_ms: int, initialized_ms: int) -> None:
    """Freeze once, including timestamp. No implicit fallback or reset API."""
    _text(epoch, 'epoch')
    _int(legacy_floor_ms, 'legacy_floor_ms', 1)
    _int(initialized_ms, 'initialized_ms')
    values = (epoch, legacy_floor_ms, 'strict-after-legacy-floor', initialized_ms)
    def work() -> None:
        row = conn.execute('SELECT epoch,legacy_floor_ms,policy,initialized_ms FROM study_state WHERE singleton=1').fetchone()
        if row is not None:
            if tuple(row) != values:
                raise BatchError('initialization is frozen')
            return
        conn.execute('INSERT INTO study_state VALUES (1,?,?,?,?)', values)
    _atomic(conn, work)


def _state(conn: sqlite3.Connection) -> tuple[str, int]:
    row = conn.execute('SELECT epoch,legacy_floor_ms FROM study_state WHERE singleton=1').fetchone()
    if row is None:
        raise BatchError('explicit initialize required')
    _text(row[0], 'stored epoch')
    _int(row[1], 'stored legacy_floor_ms', 1)
    return row[0], row[1]


def validate_state(conn: sqlite3.Connection, *, epoch: str, legacy_floor_ms: int) -> None:
    """Read-only assertion of the frozen state at this instant, not a lease."""
    _idle(conn)
    _text(epoch, 'epoch')
    _int(legacy_floor_ms, 'legacy_floor_ms', 1)
    stored_epoch, floor = _state(conn)
    if stored_epoch != epoch or floor != legacy_floor_ms:
        raise StaleBatch('epoch/floor mismatch')


def get_cursor(conn: sqlite3.Connection, where_key: str) -> Cursor:
    _idle(conn)
    _text(where_key, 'where_key')
    _, floor = _state(conn)
    row = conn.execute('SELECT last_ts_ms,last_id FROM study_cursors WHERE where_key=?', (where_key,)).fetchone()
    return Cursor(*row) if row else Cursor(floor, 0)


def _page(conn: sqlite3.Connection, where_key: str, after: Cursor,
          limit: int, floor: int) -> list[dict[str, Any]]:
    rows = conn.execute('SELECT ' + ','.join(FIELDS) + ' FROM ' + source_sql(conn) + '''
        WHERE where_key=? AND ts_ms>? AND (ts_ms>? OR (ts_ms=? AND id>?))
        ORDER BY ts_ms ASC,id ASC LIMIT ?''',
        (where_key, floor, after.ts_ms, after.ts_ms, after.message_id, limit)).fetchall()
    return [dict(zip(FIELDS, row)) for row in rows]


def read_page(conn: sqlite3.Connection, where_key: str, after: Cursor, *,
              limit: int, legacy_floor_ms: int) -> list[dict[str, Any]]:
    _idle(conn)
    _text(where_key, 'where_key')
    _cursor(after)
    _int(limit, 'limit', 1)
    if limit > MAX_PAGE_SIZE:
        raise BatchError('limit exceeds MAX_PAGE_SIZE')
    _int(legacy_floor_ms, 'legacy_floor_ms', 1)
    _, floor = _state(conn)
    if floor != legacy_floor_ms or after < Cursor(floor, 0):
        raise BatchError('floor mismatch or cursor before frozen floor')
    return _page(conn, where_key, after, limit, floor)


def make_batch(where_key: str, expected: Cursor,
               messages: Sequence[Mapping[str, Any]], *, epoch: str) -> BatchInput:
    _text(epoch, 'epoch')
    _text(where_key, 'where_key')
    _cursor(expected)
    if not 1 <= len(messages) <= MAX_PAGE_SIZE:
        raise BatchError('batch must contain 1..MAX_PAGE_SIZE messages')
    snapshots = []
    ids = []
    previous = expected
    for message in messages:
        if set(message) != set(FIELDS):
            raise BatchError('snapshot must contain exactly the message fields')
        record = dict(message)
        _int(record['id'], 'id', 1)
        _int(record['ts_ms'], 'ts_ms', 1)
        current = Cursor(record['ts_ms'], record['id'])
        if record['where_key'] != where_key or current <= previous or record['id'] in ids:
            raise BatchError('wrong where_key or unordered/duplicate message IDs')
        for field in ('who_id', 'who_name', 'text', 'raw', 'dedup'):
            if not isinstance(record[field], str):
                raise BatchError(f'{field} must be text')
        for field in ('is_bot', 'is_master', 'mentions_bot'):
            _int(record[field], field)
        ids.append(record['id'])
        snapshots.append(record)
        previous = current
    snapshot = _json(snapshots)
    digest = hashlib.sha256(snapshot.encode('utf-8')).hexdigest()
    identity = _json(['study-batch-v1', epoch, where_key,
                      expected.ts_ms, expected.message_id, digest])
    key = hashlib.sha256(identity.encode('utf-8')).hexdigest()
    return BatchInput(key, epoch, where_key, expected, previous, digest, tuple(ids), snapshot)


def _validate(batch: BatchInput) -> None:
    if not isinstance(batch, BatchInput):
        raise BatchError('expected BatchInput')
    try:
        rebuilt = make_batch(batch.where_key, batch.expected,
                             json.loads(batch.snapshot_json), epoch=batch.epoch)
    except (TypeError, KeyError, json.JSONDecodeError) as exc:
        raise BatchError('invalid snapshot') from exc
    if rebuilt != batch:
        raise BatchError('batch key/hash/IDs/end/snapshot mismatch')


def _identity(batch: BatchInput) -> tuple[Any, ...]:
    return (batch.epoch, batch.where_key, batch.expected.ts_ms, batch.expected.message_id,
            batch.end.ts_ms, batch.end.message_id, batch.input_hash,
            _json(list(batch.message_ids)))


class BatchWrite:
    """Same-connection SQL facade; never exposes commit/rollback/connect methods.

    Trusted callback protocol only. A closure can still reach its own connection.
    SQL transaction-control statements are forbidden by contract, not sandboxed.
    """
    def __init__(self, conn: sqlite3.Connection, batch_id: str):
        self._conn = conn
        self._batch_id = batch_id
        self._seq = 0
        self._active = True

    def execute(self, sql: str, parameters: Sequence[Any] = ()) -> sqlite3.Cursor:
        if not self._active or not self._conn.in_transaction:
            raise BatchError('BatchWrite is outside its owned transaction')
        return self._conn.execute(sql, parameters)

    def enqueue(self, kind: str, record: Mapping[str, Any]) -> str:
        _text(kind, 'kind')
        event_id = f'{self._batch_id}:{self._seq}'
        self.execute('INSERT INTO study_mirror_outbox VALUES (?,?,?,?,?,NULL)',
                     (event_id, self._batch_id, self._seq, kind, _json(dict(record))))
        self._seq += 1
        return event_id


def _receipt(conn: sqlite3.Connection, batch: BatchInput) -> CommitResult | None:
    receipt = conn.execute('''SELECT epoch,where_key,expected_ts,expected_id,
            end_ts,end_id,input_hash,identity_json,result_json FROM study_batches WHERE batch_id=?''',
        (batch.batch_id,)).fetchone()
    if receipt is None:
        return None
    if tuple(receipt[:8]) != _identity(batch):
        raise BatchError('receipt identity mismatch')
    return CommitResult(batch.batch_id, json.loads(receipt[8]), True)


def lookup_receipt(conn: sqlite3.Connection, batch: BatchInput) -> CommitResult | None:
    """Read a validated original batch's receipt on an idle connection.

    Does not check current cursor/source, write, or control transactions.
    This is not a lock or transaction snapshot: a miss requires authoritative
    revalidation by commit_batch and does not guarantee model calls run once.
    """
    _idle(conn)
    _validate(batch)
    epoch, floor = _state(conn)
    if batch.epoch != epoch or batch.expected < Cursor(floor, 0):
        raise StaleBatch('epoch/floor mismatch')
    return _receipt(conn, batch)


def commit_batch(conn: sqlite3.Connection, batch: BatchInput,
                 apply: Callable[[BatchWrite], ApplyResult], *, committed_ms: int) -> CommitResult:
    _idle(conn)
    _validate(batch)
    _int(committed_ms, 'committed_ms')
    apply_started = False

    def work() -> CommitResult:
        nonlocal apply_started
        epoch, floor = _state(conn)
        if batch.epoch != epoch or batch.expected < Cursor(floor, 0):
            raise StaleBatch('epoch/floor mismatch')
        receipt = _receipt(conn, batch)
        if receipt is not None:
            return receipt
        row = conn.execute('SELECT last_ts_ms,last_id FROM study_cursors WHERE where_key=?', (batch.where_key,)).fetchone()
        current = Cursor(*row) if row else Cursor(floor, 0)
        if current != batch.expected:
            raise StaleBatch('cursor CAS conflict')
        actual = _page(conn, batch.where_key, batch.expected, len(batch.message_ids), floor)
        try:
            fresh = make_batch(batch.where_key, batch.expected, actual, epoch=epoch)
        except BatchError as exc:
            raise StaleBatch('source snapshot changed') from exc
        if fresh != batch:
            raise StaleBatch('source snapshot changed')
        writer = BatchWrite(conn, batch.batch_id)
        apply_started = True
        try:
            result = apply(writer)
        finally:
            writer._active = False
        if not conn.in_transaction:
            raise BatchError('callback ended owned transaction; external commit cannot be undone')
        if not isinstance(result, ApplyResult) or not isinstance(result.value, Mapping):
            raise BatchError('callback must return ApplyResult(mapping)')
        result_json = _json(dict(result.value))
        conn.execute('INSERT INTO study_cursors VALUES (?,?,?) ON CONFLICT(where_key) DO NOTHING',
                     (batch.where_key, current.ts_ms, current.message_id))
        changed = conn.execute('''UPDATE study_cursors SET last_ts_ms=?,last_id=?
            WHERE where_key=? AND last_ts_ms=? AND last_id=?''',
            (batch.end.ts_ms, batch.end.message_id, batch.where_key,
             batch.expected.ts_ms, batch.expected.message_id))
        if changed.rowcount != 1:
            raise StaleBatch('cursor CAS conflict')
        conn.execute('INSERT INTO study_batches VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                     (batch.batch_id, *_identity(batch), result_json, committed_ms))
        return CommitResult(batch.batch_id, json.loads(result_json), False)
    rollback_errors = _rollback_observer.get()
    if rollback_errors is None:
        return _atomic(conn, work)
    _rollback_observer.set(None)

    def confirmed(original: BaseException) -> None:
        # A callback could have committed and opened another transaction.
        if not apply_started:
            rollback_errors.append(original)

    return _atomic(conn, work, on_rollback=confirmed)


def pending_outbox(conn: sqlite3.Connection, *, limit: int = 100) -> list[dict[str, Any]]:
    _idle(conn)
    _int(limit, 'limit', 1)
    if limit > MAX_PAGE_SIZE:
        raise BatchError('limit exceeds MAX_PAGE_SIZE')
    rows = conn.execute('''SELECT event_id,batch_id,seq,kind,record_json FROM study_mirror_outbox
        WHERE delivered_ms IS NULL ORDER BY batch_id,seq LIMIT ?''', (limit,)).fetchall()
    return [dict(event_id=r[0], batch_id=r[1], seq=r[2], kind=r[3], record=json.loads(r[4])) for r in rows]


def ack_outbox(conn: sqlite3.Connection, event_id: str, *, delivered_ms: int) -> bool:
    """Ack only after caller delivery; file append and ack are NOT atomic."""
    _text(event_id, 'event_id')
    _int(delivered_ms, 'delivered_ms')
    def work() -> bool:
        return conn.execute('''UPDATE study_mirror_outbox SET delivered_ms=?
            WHERE event_id=? AND delivered_ms IS NULL''', (delivered_ms, event_id)).rowcount == 1
    return _atomic(conn, work)


OUTBOX_KINDS = frozenset({'impressions', 'diary', 'group-events', 'people', 'corpus', 'kb'})


def drain_outbox(conn: sqlite3.Connection, *,
                 sink: Callable[[str, str, dict[str, Any]], Any],
                 delivered_ms: int, limit: int) -> int:
    """Deliver one bounded pending snapshot, returning confirmed acknowledgments.

    The caller lends an exclusive idle connection. The trusted sink must return
    normally ONLY after durable acceptance; its return value is ignored. It must
    not touch this connection, reenter this drain, or suppress delivery failures.
    Every selected row is validated before any sink call. Ordering is batch_id/seq,
    NOT chronological across batches. There is no claim/lease across consumers.

    Sink failure leaves that row unacknowledged; an ack failure after COMMIT may
    already have marked it delivered. All failures propagate immediately, with no
    retries or guesses. Prior rows may have completed. Append and ack are not
    atomic: duplicate delivery is possible, including concurrent drains. event_id
    lets a sink implement its own durable deduplication, not an exactly-once claim.
    No installation, deletion, historical replay policy or filesystem adapter.
    """
    _idle(conn)
    if not callable(sink):
        raise BatchError('explicit trusted sink callable required')
    _int(delivered_ms, 'delivered_ms')
    rows = pending_outbox(conn, limit=limit)
    for row in rows:
        _text(row['event_id'], 'event_id')
        if row['kind'] not in OUTBOX_KINDS:
            raise BatchError('unsupported outbox kind')
        if not isinstance(row['record'], dict):
            raise BatchError('outbox record must be an object')
        _json(row['record'])
    acknowledged = 0
    for row in rows:
        _idle(conn)
        sink(row['event_id'], row['kind'], row['record'])
        if not ack_outbox(conn, row['event_id'], delivered_ms=delivered_ms):
            raise BatchError('outbox acknowledgment not confirmed')
        acknowledged += 1
    return acknowledged

