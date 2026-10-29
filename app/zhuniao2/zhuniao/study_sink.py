"""Explicit SQLite event sink, not a JSONL mirror or production consumer.

The caller owns an exclusive idle connection to a dedicated sink database FILE,
separate from business/store databases (different connection objects alone do not
prove this). Never attach those databases or reuse this connection during drain.
Known study tables are rejected as a guard, not exhaustive file-identity proof.
The caller explicitly selects SQLite durability/locking settings; this module
changes none. Durable acceptance depends on those settings and the filesystem
honouring commits (e.g. synchronous=FULL, not journal_mode=OFF/MEMORY). No blanket
power-loss guarantee is made. There is no retry, export, deletion or replay policy.
"""
import json
import math
import sqlite3
from typing import Any

from . import study_batch as batch


class SinkError(batch.BatchError):
    """Invalid sink identity, event or dedicated-database contract."""


def _dedicated(conn: sqlite3.Connection) -> None:
    batch._idle(conn)
    if any(row[1] not in ('main', 'temp') for row in conn.execute('PRAGMA database_list')):
        raise SinkError('attached databases are forbidden for the dedicated sink')
    for schema in ('main', 'temp'):
        names = {row[0] for row in conn.execute(
            f"SELECT name FROM {schema}.sqlite_master WHERE type='table'")}
        if names.intersection({'study_state', 'study_cursors', 'study_batches',
                               'study_mirror_outbox', 'study_store'}):
            raise SinkError('dedicated sink database required, not a study business/store database')


def install_schema(conn: sqlite3.Connection) -> None:
    """Explicit DDL only; does not initialize an identity or open a connection."""
    _dedicated(conn)
    def work():
        conn.execute('''CREATE TABLE IF NOT EXISTS study_sink_identity (
            singleton INTEGER PRIMARY KEY CHECK(singleton=1), identity TEXT NOT NULL)''')
        conn.execute('''CREATE TABLE IF NOT EXISTS study_sink_events (
            event_id TEXT PRIMARY KEY, kind TEXT NOT NULL, record_json TEXT NOT NULL)''')
    batch._atomic(conn, work)


def initialize(conn: sqlite3.Connection, *, identity: str) -> None:
    """Freeze the caller-assigned source/sink identity; no reset or adoption API."""
    _dedicated(conn)
    batch._text(identity, 'sink identity')
    def work():
        row = conn.execute('SELECT identity FROM study_sink_identity WHERE singleton=1').fetchone()
        if row is not None:
            if row[0] != identity:
                raise SinkError('sink identity mismatch')
            return
        if conn.execute('SELECT 1 FROM study_sink_events LIMIT 1').fetchone() is not None:
            raise SinkError('cannot initialize an unowned nonempty sink')
        conn.execute('INSERT INTO study_sink_identity VALUES(1,?)', (identity,))
    batch._atomic(conn, work)


def _canonical(record: dict[str, Any]) -> str:
    # json.dumps otherwise silently coerces integer keys and tuples; reject these
    # to avoid acknowledging a different record from the one the caller supplied.
    def validate(value):
        if value is None or type(value) in (str, bool, int):
            return
        if type(value) is float and math.isfinite(value):
            return
        if type(value) is list:
            for item in value:
                validate(item)
            return
        if type(value) is dict and all(type(key) is str for key in value):
            for item in value.values():
                validate(item)
            return
        raise SinkError('record must contain only JSON values and string keys')
    if type(record) is not dict:
        raise SinkError('record must be a JSON object')
    try:
        validate(record)
        return json.dumps(record, ensure_ascii=False, sort_keys=True,
                          separators=(',', ':'), allow_nan=False)
    except (RecursionError, ValueError, TypeError) as exc:
        raise SinkError('invalid JSON record') from exc


def accept(conn: sqlite3.Connection, event_id: str, kind: str,
           record: dict[str, Any], *, identity: str, allowed_kinds=None) -> None:
    """Durably accept once per event ID, or confirm an identical existing event.

    Bind conn and identity in a trusted closure passed to batch.drain_outbox.
    Identity must identify this explicit source/sink pairing, not be inferred from
    whichever database happens to be connected. Same ID with different kind or
    canonical JSON is a conflict, never a silent successful INSERT OR IGNORE.
    Canonicalization normalizes object key order/spacing, not numeric forms or
    Unicode. A normal return confirms SQLite commit, NOT a JSONL write. Failure
    after COMMIT can mean accepted; propagate it and let an explicit later delivery
    confirm the same ID. BaseException rolls back only an active owned transaction.
    """
    _dedicated(conn)
    batch._text(identity, 'sink identity')
    batch._text(event_id, 'event_id')
    if not isinstance(kind, str) or kind not in (batch.OUTBOX_KINDS if allowed_kinds is None else allowed_kinds):
        raise SinkError('unsupported outbox kind')
    encoded = _canonical(record)
    def work():
        row = conn.execute('SELECT identity FROM study_sink_identity WHERE singleton=1').fetchone()
        if row is None or row[0] != identity:
            raise SinkError('explicit matching sink identity required')
        existing = conn.execute('SELECT kind,record_json FROM study_sink_events WHERE event_id=?',
                                (event_id,)).fetchone()
        if existing is not None:
            if tuple(existing) != (kind, encoded):
                raise SinkError('event_id payload conflict')
            return
        conn.execute('INSERT INTO study_sink_events VALUES(?,?,?)', (event_id, kind, encoded))
    batch._atomic(conn, work)
