"""Explicit A06 cold storage. No startup DDL, migration, model or scheduler.

Full stored originals are retained, not total-capacity convergence. Trusted DB
owner boundary: hashes detect changes, not a hostile writer forging evidence.
"""
from . import message_provenance as messages

POLICY = 'a06-same-where-2000-cold-v1'
SCHEMA = {
    'message_cold_state': 'CREATE TABLE message_cold_state (singleton INTEGER PRIMARY KEY CHECK(singleton=1), active INTEGER NOT NULL CHECK(active IN (0,1)))',
    'message_cold': '''CREATE TABLE message_cold (id INTEGER PRIMARY KEY, ts_ms INTEGER NOT NULL,
    where_key TEXT NOT NULL, who_id TEXT NOT NULL, who_name TEXT NOT NULL, text TEXT NOT NULL,
    is_bot INTEGER NOT NULL, is_master INTEGER NOT NULL, mentions_bot INTEGER NOT NULL,
    raw TEXT NOT NULL, dedup TEXT NOT NULL UNIQUE)''',
}
MATCH = ' AND '.join('c.' + k + ' IS OLD.' + k for k in messages.FIELDS)
HOT_TRIGGERS = {
    **messages.TRIGGERS,
    'message_receipts_delete': '''CREATE TRIGGER message_receipts_delete AFTER DELETE ON messages
    BEGIN DELETE FROM message_receipts WHERE message_id=OLD.id AND NOT EXISTS
    (SELECT 1 FROM message_cold c WHERE ''' + MATCH + '''); END''',
    'message_cold_insert_guard': '''CREATE TRIGGER message_cold_insert_guard AFTER INSERT ON messages
    WHEN EXISTS(SELECT 1 FROM message_cold WHERE id=NEW.id OR dedup=NEW.dedup)
    BEGIN SELECT RAISE(ABORT, 'cold message conflict'); END''',
    'message_cold_update_guard': '''CREATE TRIGGER message_cold_update_guard AFTER UPDATE ON messages
    WHEN EXISTS(SELECT 1 FROM message_cold WHERE id=NEW.id OR dedup=NEW.dedup)
    BEGIN SELECT RAISE(ABORT, 'cold message conflict'); END''',
}
COLD_TRIGGERS = { 'message_cold_' + action: 'CREATE TRIGGER message_cold_' + action +
    ' AFTER ' + action.upper() + ' ON message_cold BEGIN DELETE FROM message_receipts WHERE message_id=OLD.id; END'
    for action in ('update', 'delete') }


def installed(conn):
    names = tuple(SCHEMA)
    if conn.execute("SELECT 1 FROM sqlite_temp_schema WHERE name IN (?,?) OR tbl_name IN (?,?)", names + names).fetchone():
        raise RuntimeError('temporary cold objects unsupported')
    actual = dict(conn.execute('SELECT name,sql FROM main.sqlite_schema WHERE name IN (?,?)', names))
    if not actual:
        return False
    if set(actual) != set(SCHEMA) or any(messages._sql(actual[k] or '') != messages._sql(v) for k, v in SCHEMA.items()):
        raise RuntimeError('invalid cold schema')
    triggers = dict(conn.execute("SELECT name,sql FROM main.sqlite_schema WHERE type='trigger' AND tbl_name IN ('message_cold','message_cold_state')"))
    if set(triggers) != set(COLD_TRIGGERS) or any(messages._sql(triggers[k]) != messages._sql(v) for k, v in COLD_TRIGGERS.items()):
        raise RuntimeError('invalid cold triggers')
    return True


def active(conn):
    if not installed(conn):
        return False
    row = conn.execute('SELECT active FROM message_cold_state WHERE singleton=1').fetchone()
    if row is None or row[0] not in (0, 1):
        raise RuntimeError('invalid cold activation')
    return row[0] == 1


def install_schema(conn):
    if not conn.in_transaction or not messages.schema_present(conn):
        raise RuntimeError('explicit transaction and receipts required')
    if installed(conn):
        return
    sql = conn.execute("SELECT sql FROM sqlite_schema WHERE name='messages'").fetchone()[0]
    if 'autoincrement' not in messages._sql(sql):
        raise RuntimeError('cold storage requires AUTOINCREMENT messages')
    # Reject incoming FKs: a hot deletion must never cascade into other evidence.
    for (table,) in conn.execute("SELECT name FROM sqlite_schema WHERE type='table'").fetchall():
        if any(r[2] == 'messages' for r in conn.execute('PRAGMA foreign_key_list("' + table.replace('"', '""') + '")')):
            raise RuntimeError('cold storage forbids foreign keys to messages')
    for sql in SCHEMA.values():
        conn.execute(sql)
    conn.execute('INSERT INTO message_cold_state VALUES(1,0)')
    conn.execute('DROP TRIGGER message_receipts_delete')
    for name, sql in HOT_TRIGGERS.items():
        if name != 'message_receipts_update':
            conn.execute(sql)
    for sql in COLD_TRIGGERS.values():
        conn.execute(sql)
    messages.schema_present(conn)


def activate(conn):
    if not conn.in_transaction or not installed(conn) or not messages.schema_present(conn):
        raise RuntimeError('explicit cold installation and transaction required')
    conn.execute('UPDATE message_cold_state SET active=1 WHERE singleton=1')


def source_sql(conn):
    """All stored sources for explicit historical planning, not ordinary prompts."""
    if not active(conn):
        return 'messages'
    if not messages.schema_present(conn):
        raise RuntimeError('cold receipts missing')
    if conn.execute('SELECT 1 FROM messages h JOIN message_cold c ON h.id=c.id OR h.dedup=c.dedup LIMIT 1').fetchone():
        raise RuntimeError('ambiguous hot/cold messages')
    return '(SELECT * FROM messages UNION ALL SELECT * FROM message_cold)'


def source_rows(sql, params=()):
    """Existing DB read for legacy study helpers; explicit {messages} placeholder."""
    from .db import ro
    with ro() as conn:
        conn.execute('BEGIN')
        cur = conn.execute(sql.format(messages=source_sql(conn)), params)
        return [dict(zip((d[0] for d in cur.description), row)) for row in cur.fetchall()]


def plan(conn, where_key):
    from .memory_privacy import trusted_target
    if not conn.in_transaction or not active(conn) or trusted_target(where_key) is None or not messages.schema_present(conn):
        raise ValueError('active transaction and valid domain required')
    # ponytail: scans one domain; add keyset batches if authorized volume needs it.
    rows = list(conn.execute('SELECT * FROM messages WHERE where_key=? AND id NOT IN '
        '(SELECT id FROM ' + source_sql(conn) + ' WHERE where_key=? ORDER BY ts_ms DESC,id DESC LIMIT 2000) '
        'ORDER BY ts_ms DESC,id DESC', (where_key, where_key)))
    receipts = [conn.execute('SELECT * FROM message_receipts WHERE message_id=?', (r[0],)).fetchone() for r in rows]
    return dict(policy=POLICY, where_key=where_key, rows=[list(r) for r in rows],
                receipts=[list(r) if r else None for r in receipts])


def execute(conn, planned):
    """Explicit idle dedicated connection; stale plans rejected, all-or-nothing."""
    if conn.in_transaction:
        raise RuntimeError('idle dedicated connection required')
    conn.execute('BEGIN IMMEDIATE')
    try:
        if planned != plan(conn, planned['where_key']):
            raise ValueError('stale cold plan')
        for row in planned['rows']:
            conn.execute('INSERT INTO message_cold VALUES (' + ','.join('?' for _ in messages.FIELDS) + ')', row)
            conn.execute('DELETE FROM messages WHERE id=?', (row[0],))
        conn.commit()
        return dict(moved=len(planned['rows']), policy=POLICY)
    except BaseException:
        conn.rollback()
        raise
