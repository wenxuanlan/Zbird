"""Opt-in event projection. SQLite is authoritative; never replay legacy history.

Install and activate explicitly on an idle existing business DB. Activation creates
an exclusive NEW generation directory. Its JSONL files retain Chinese payload keys
and add _event_id. Consumers reopen files (atomic replacement), dedup by that ID;
ordering is acceptance order, not wall clock. Keep old generations read-only.
Operator API (caller owns idle existing SQLite connection; writers quiesced):
  install_schema(conn)                         # approved DDL only
  activate(conn, NEW_directory)                 # future events, refuses old pending
  activate(conn, NEW_directory, include_existing_pending=True)  # explicit pending policy
  drain(conn, limit=100)                        # bounded recovery, errors propagate
  rebuild(conn, ANOTHER_NEW_directory)          # retained accepted events, no switch
Ordinary writes and committed learning Runtime calls drain only after activation.
Installation alone leaves legacy best effort. Never automatically changes defaults.
No deletion/retention policy, hostile-filesystem sandbox or power-loss promise.
"""
from contextlib import contextmanager
from functools import wraps
import json
import logging
import os
from pathlib import Path
import sqlite3
import tempfile
import uuid

from . import study_batch, study_sink

KINDS = study_batch.OUTBOX_KINDS | {'short-term', 'turns', 'knowledge', 'experiences', 'tasks'}
LOG = logging.getLogger(__name__)


def install_schema(conn):
    """DDL only, no activation, migration of history or filesystem access."""
    def work():
        conn.execute('CREATE TABLE IF NOT EXISTS mirror_projection (singleton INTEGER PRIMARY KEY CHECK(singleton=1), identity TEXT NOT NULL, directory TEXT NOT NULL)')
        conn.execute('CREATE TABLE IF NOT EXISTS mirror_outbox (seq INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT NOT NULL UNIQUE, kind TEXT NOT NULL, record_json TEXT NOT NULL, delivered INTEGER NOT NULL DEFAULT 0)')
    study_batch._atomic(conn, work)


def state(conn):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='mirror_projection'").fetchone():
        return None
    return conn.execute('SELECT identity,directory FROM mirror_projection WHERE singleton=1').fetchone()


def activate(conn, directory, *, include_existing_pending=False):
    """Explicit fresh generation; idle/quiesced writers required. No adoption/reset."""
    study_batch._idle(conn)
    if state(conn):
        raise ValueError('projection already activated; use rebuild for a new output')
    if type(include_existing_pending) is not bool:
        raise ValueError('explicit pending policy must be bool')
    if not include_existing_pending:
        if conn.execute('SELECT 1 FROM mirror_outbox WHERE delivered=0 LIMIT 1').fetchone():
            raise ValueError('existing pending events require explicit opt-in')
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='study_mirror_outbox'").fetchone() and conn.execute('SELECT 1 FROM study_mirror_outbox WHERE delivered_ms IS NULL LIMIT 1').fetchone():
            raise ValueError('existing learning pending events require explicit opt-in')
    directory = Path(directory).resolve()
    directory.mkdir()  # exclusive: never adopt an existing legacy mirror directory
    identity = uuid.uuid4().hex
    sink = sqlite3.connect(directory / 'events.sqlite3')
    try:
        study_sink.install_schema(sink)
        study_sink.initialize(sink, identity=identity)
    finally:
        sink.close()
    study_batch._atomic(conn, lambda: conn.execute('INSERT INTO mirror_projection VALUES(1,?,?)', (identity, str(directory))))
    # Failure leaves the new directory for inspection, never recursively deletes it.


class Writer:
    """Ordinary writer, not a learning batch. Existing _batch SQL protocol only."""
    def __init__(self, conn):
        self._conn = conn
        binding = state(conn)
        self.enabled = binding is not None
        if binding is not None:
            identity, directory = binding
            sink = sqlite3.connect((Path(directory) / 'events.sqlite3').as_uri() + '?mode=ro', uri=True)
            try:
                _identity(sink, identity)
            finally:
                sink.close()
        self.legacy = []

    def execute(self, sql, parameters=()):
        if not self._conn.in_transaction:
            raise RuntimeError('projection writer outside transaction')
        return self._conn.execute(sql, parameters)

    def enqueue(self, kind, record, *, also=None):
        for target in dict.fromkeys([kind] + ([also] if also else [])):
            if target not in KINDS:
                raise ValueError('unsupported projection kind')
            encoded = study_sink._canonical(record)
            if '_event_id' in record:
                raise ValueError('reserved projection metadata')
            if self.enabled:
                self.execute('INSERT INTO mirror_outbox(event_id,kind,record_json) VALUES(?,?,?)',
                             ('ordinary:' + uuid.uuid4().hex, target, encoded))
            else:
                self.legacy.append((target, json.loads(encoded)))


@contextmanager
def write_scope():
    from .db import db_path, mirror
    from .message_provenance import existing_writer
    path = db_path()
    with existing_writer(path) as conn:
        conn.row_factory = sqlite3.Row
        writer = Writer(conn)
        yield writer
    # Only delivery errors are suppressed, never a transaction failure.
    if writer.enabled:
        try:
            delivery = sqlite3.connect(path)
            try:
                drain(delivery, limit=100)
            finally:
                delivery.close()
        except Exception:
            LOG.warning('projection pending after delivery failure', exc_info=False)
    else:
        for kind, record in writer.legacy:
            mirror(kind, record)


def projected(fn):
    """Reuse explicit _batch plumbing; supplied learning batches stay untouched."""
    @wraps(fn)
    def call(*args, _batch=None, **kwargs):
        if _batch is not None:
            return fn(*args, _batch=_batch, **kwargs)
        with write_scope() as writer:
            return fn(*args, _batch=writer, **kwargs)
    return call


def _publish(conn, directory, kind):
    """Sink write lock serializes publishers across processes, not just threads."""
    if kind not in KINDS:
        raise ValueError('unsupported projection kind')
    # ponytail: O(n) kind snapshot per delivery; batch publication if throughput matters.
    def work():
        fd, name = tempfile.mkstemp(prefix='.projection-', dir=directory)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as out:
                for event_id, encoded in conn.execute('SELECT event_id,record_json FROM study_sink_events WHERE kind=? ORDER BY rowid', (kind,)):
                    record = json.loads(encoded)
                    if '_event_id' in record:
                        raise ValueError('reserved projection metadata')
                    out.write(json.dumps(dict(record, _event_id=event_id), ensure_ascii=False) + '\n')
                out.flush()
                os.fsync(out.fileno())
            os.replace(name, Path(directory) / (kind + '.jsonl'))
        finally:
            if os.path.exists(name):
                os.unlink(name)
    study_batch._atomic(conn, work)


def _identity(conn, identity):
    row = conn.execute('SELECT identity FROM study_sink_identity WHERE singleton=1').fetchone()
    if row is None or row[0] != identity:
        raise ValueError('projection sink identity mismatch')


def accept_file(conn, event_id, kind, record, *, identity, directory):
    if kind not in KINDS or '_event_id' in record:
        raise ValueError('unsupported projection event')
    study_sink.accept(conn, event_id, kind, record, identity=identity, allowed_kinds=KINDS)
    _publish(conn, directory, kind)


def drain(conn, *, limit=100):
    """Bounded actual runtime delivery; failed publication leaves source pending.

    Also drains existing learning outbox using its original acknowledgment protocol.
    Source is caller-owned and idle; sink is dedicated, no source lock across I/O.
    """
    study_batch._idle(conn)
    if type(limit) is not int or not 1 <= limit <= 1000:
        raise ValueError('limit must be 1..1000')
    binding = state(conn)
    if binding is None:
        return 0
    identity, directory = binding
    uri = (Path(directory) / 'events.sqlite3').as_uri() + '?mode=rw'
    sink = sqlite3.connect(uri, uri=True, timeout=15)
    try:
        send = lambda eid, kind, record: accept_file(sink, eid, kind, record, identity=identity, directory=directory)
        rows = conn.execute('SELECT event_id,kind,record_json FROM mirror_outbox WHERE delivered=0 ORDER BY seq LIMIT ?', (limit,)).fetchall()
        for eid, kind, encoded in rows:
            send(eid, kind, json.loads(encoded))
            study_batch._atomic(conn, lambda: conn.execute('UPDATE mirror_outbox SET delivered=1 WHERE event_id=?', (eid,)))
        count = len(rows)
        if count < limit and conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='study_mirror_outbox'").fetchone():
            import time
            count += study_batch.drain_outbox(conn, sink=send, delivered_ms=int(time.time()*1000), limit=limit-count)
        return count
    finally:
        sink.close()


def rebuild(conn, directory):
    """Explicit new output from retained accepted events, not business/history replay.

    Does not switch activation. Pending source events require drain first. Existing
    generation and all source/sink records remain unchanged. Failure leaves partial
    new output; rerun requires another new directory, never adopts existing files.
    """
    study_batch._idle(conn)
    binding = state(conn)
    if binding is None:
        raise ValueError('projection not activated')
    identity, old = binding
    directory = Path(directory).resolve()
    directory.mkdir()
    source = sqlite3.connect((Path(old) / 'events.sqlite3').as_uri() + '?mode=ro', uri=True)
    target = sqlite3.connect(directory / 'events.sqlite3')
    try:
        _identity(source, identity)
        source.backup(target)
        for (kind,) in target.execute('SELECT DISTINCT kind FROM study_sink_events').fetchall():
            _publish(target, directory, kind)
    finally:
        source.close()
        target.close()
