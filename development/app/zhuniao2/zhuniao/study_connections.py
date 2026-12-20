"""Explicit existing-file connections for Runtime; no installation or binding.

Construction performs no IO. Entry checks are instantaneous, not a cross-database
snapshot, lease, or defence against hostile OS path replacement. PRAGMA checks
cover these new connections only (synchronous is connection-local), not historical
durability or a power-loss guarantee. Closing does not revoke model execution.
"""
from contextlib import ExitStack, contextmanager
from pathlib import Path
import sqlite3
import sys

from . import study_batch as batch
from . import study_store as store


class ConnectionError(ValueError):
    """Explicit connection contract was not satisfied."""


def _close(conn):
    primary = sys.exception()
    try:
        conn.close()
    except BaseException as exc:
        if primary is None:
            raise
        primary.add_note(f'connection close also failed: {type(exc).__name__}: {exc}')


def _main(conn, expected):
    databases = conn.execute('PRAGMA database_list').fetchall()
    if any(row[1] not in ('main', 'temp') for row in databases):
        raise ConnectionError('attached databases forbidden')
    mains = [row[2] for row in databases if row[1] == 'main']
    if len(mains) != 1 or not mains[0] or not Path(mains[0]).samefile(expected):
        raise ConnectionError('actual main file mismatch')
    return Path(mains[0])


def _pragmas(conn, journal, synchronous):
    if (str(conn.execute('PRAGMA journal_mode').fetchone()[0]).lower() != journal
            or conn.execute('PRAGMA synchronous').fetchone()[0] != synchronous):
        raise ConnectionError('connection durability settings mismatch')


def connection_scope(*, store_path, business_path, expected_epoch,
                     expected_floor_ms, expected_source_policy,
                     store_journal_mode, store_synchronous,
                     business_journal_mode, business_synchronous):
    """Return a zero-IO factory yielding (store_conn, business_conn).

    All policy/PRAGMA expectations are required. Modes including OFF are accepted
    only as explicit expectations, not endorsed as durable. Never sets PRAGMAs.
    Connections belong exclusively to each entered scope, not to the caller.
    """
    batch._text(expected_epoch, 'expected_epoch')
    batch._int(expected_floor_ms, 'expected_floor_ms', 1)
    if type(expected_source_policy) is not str or expected_source_policy != 'strict-after-legacy-floor':
        raise ConnectionError('unsupported source policy')
    for journal, synchronous in ((store_journal_mode, store_synchronous),
                                  (business_journal_mode, business_synchronous)):
        if type(journal) is not str or journal not in ('delete', 'truncate', 'persist', 'memory', 'wal', 'off'):
            raise ConnectionError('explicit lowercase journal_mode required')
        if type(synchronous) is not int or synchronous not in (0, 1, 2, 3):
            raise ConnectionError('explicit integer synchronous required')
    paths = (Path(store_path), Path(business_path))
    if not all(path.is_absolute() for path in paths):
        raise ConnectionError('explicit absolute database paths required')

    @contextmanager
    def scope():
        resolved = tuple(path.resolve(strict=True) for path in paths)
        if not all(path.is_file() for path in resolved):
            raise ConnectionError('existing regular database files required')
        if resolved[0].samefile(resolved[1]):
            raise ConnectionError('distinct store and business files required')
        with ExitStack() as cleanup:
            connections = []
            for path in resolved:
                conn = sqlite3.connect(path.as_uri() + '?mode=rw', uri=True)
                cleanup.callback(_close, conn)
                connections.append(conn)
            store_conn, business_conn = connections
            mains = [_main(conn, path) for conn, path in zip(connections, resolved)]
            if mains[0].samefile(mains[1]):
                raise ConnectionError('distinct actual main files required')
            for schema in ('main', 'temp'):
                objects = store_conn.execute(
                    f"SELECT type,name,tbl_name FROM {schema}.sqlite_master WHERE substr(name,1,7) != 'sqlite_'").fetchall()
                expected = [('table', 'study_store', 'study_store')] if schema == 'main' else []
                if objects != expected:
                    raise ConnectionError('dedicated store object set required')
            _pragmas(store_conn, store_journal_mode, store_synchronous)
            _pragmas(business_conn, business_journal_mode, business_synchronous)
            current = store.load(store_conn)
            state = current.envelope.state
            if (state.epoch, state.floor_ms, current.envelope.source_policy) != (
                    expected_epoch, expected_floor_ms, expected_source_policy):
                raise ConnectionError('store identity mismatch')
            batch.validate_state(business_conn, epoch=expected_epoch, legacy_floor_ms=expected_floor_ms)
            rows = business_conn.execute('SELECT singleton,policy FROM study_state').fetchall()
            if (len(rows) != 1 or type(rows[0][0]) is not int or rows[0][0] != 1
                    or rows[0][1] != expected_source_policy):
                raise ConnectionError('business source policy mismatch')
            yield store_conn, business_conn

    return scope
