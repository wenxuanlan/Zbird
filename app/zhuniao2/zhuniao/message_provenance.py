"""Opt-in QQ receipts. Trusted Python callers, NOT a hostile-plugin sandbox.

No IO at import and no automatic DDL. Hashes detect changed projections; they
are not cryptographic proof against a writer controlling this SQLite database.
Only install_schema explicitly installs the schema. Unknown messages triggers
are rejected: trusted mode requires exclusive knowledge of message mutations.
"""
from __future__ import annotations

import contextvars
import hashlib
import json
from contextlib import contextmanager
from dataclasses import dataclass

FIELDS = ('id', 'ts_ms', 'where_key', 'who_id', 'who_name', 'text', 'is_bot',
          'is_master', 'mentions_bot', 'raw', 'dedup')
VERSION = 1
TABLE = 'message_receipts'
TABLE_SQL = '''CREATE TABLE message_receipts (
 message_id INTEGER PRIMARY KEY, where_key TEXT NOT NULL,
 full_hash TEXT NOT NULL, version INTEGER NOT NULL,
 platform_message_id TEXT NOT NULL, payload_hash TEXT NOT NULL)'''
TRIGGERS = {
 'message_receipts_update': '''CREATE TRIGGER message_receipts_update AFTER UPDATE ON messages
 BEGIN DELETE FROM message_receipts WHERE message_id=OLD.id; END''',
 'message_receipts_delete': '''CREATE TRIGGER message_receipts_delete AFTER DELETE ON messages
 BEGIN DELETE FROM message_receipts WHERE message_id=OLD.id; END''',
}


def _hash(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, separators=(',', ':'),
                                     allow_nan=False).encode('utf-8')).hexdigest()


def projection(p):
    """Exact normalized platform projection, including metadata plugins receive."""
    return (str(p.get('where') or ''), str(p.get('uid') or ''),
            str(p.get('text') or '').strip(), str(p.get('名字') or ''),
            bool(p.get('是群')), bool(p.get('at_me')), p.get('ts_ms'),
            p.get('message_id'))


@dataclass(frozen=True)
class Credential:
    payload: tuple


LOCAL_WHERE = 'local:desktop'


def issue_local(*, text, ts_ms, message_id):
    """Only trusted server code may call this: the desktop chat's own transport.

    The where is fixed and the uid/name are read from the configured master, so a
    client can never promote itself. Returns None when no master is configured or
    the fields are unusable; issue_qq still refuses 'local:desktop'.
    """
    if type(text) is not str or not text.strip():
        return None
    if type(ts_ms) is not int or ts_ms <= 0:
        return None
    if type(message_id) is not str or not message_id.strip() or len(message_id) > 200:
        return None
    from . import persona
    uid = str(persona.master_uid() or '').strip()
    if not uid:
        return None
    try:
        name = str(persona.master_name() or '').strip() or uid
    except Exception:  # noqa: BLE001 - 名字读不到就用 uid，绝不因此否定主人消息
        name = uid
    value = projection({'where': LOCAL_WHERE, 'uid': uid, 'text': text, '名字': name,
                        '是群': False, 'at_me': True, 'ts_ms': ts_ms,
                        'message_id': message_id})
    if not value[2]:
        return None
    return Credential(value)


def issue_qq(p):
    import re
    if any(type(p.get(k)) is not str for k in ('where', 'uid', 'text', '名字')) or any(type(p.get(k)) is not bool for k in ('是群', 'at_me')):
        return None
    value = projection(p)
    if (not re.fullmatch(r'(?:group|private):[1-9][0-9]*', value[0])
            or not re.fullmatch(r'[1-9][0-9]*', value[1])
            or (not value[4] and value[0] != 'private:' + value[1])
            or value[4] != value[0].startswith('group:')
            or not value[0] or not value[1] or not value[2] or not value[3]
            or type(value[6]) is not int or value[6] <= 0
            or type(value[7]) not in (int, str) or not str(value[7])):
        return None
    return Credential(value)


current = contextvars.ContextVar('qq_message_credential', default=None)


@contextmanager
def bind(credential):
    token = current.set(credential)
    try:
        yield
    finally:
        current.reset(token)


def retain_unmodified(payload):
    credential = current.get()
    if credential is not None and credential.payload != projection(payload):
        current.set(None)


def matches(where, uid, name, text, is_group, mentions_bot):
    c = current.get()
    if type(c) is not Credential:
        return None
    p = c.payload
    return c if (where, str(uid), text, name, bool(is_group), bool(mentions_bot)) == (
        p[0], p[1], p[2], p[3], p[4], p[5] or not p[4]) else None


def _sql(s):
    return ' '.join(s.split()).lower()


def _messages_contract(conn):
    info = list(conn.execute('PRAGMA main.table_xinfo(messages)'))
    if tuple(r[1] for r in info) != FIELDS or any(r[6] for r in info):
        raise RuntimeError('unsupported messages columns')
    if info[0][2].upper() != 'INTEGER' or info[0][5] != 1 or info[-1][4] != "''" or not info[-1][3]:
        raise RuntimeError('unsupported messages keys/default')
    unique = [r for r in conn.execute('PRAGMA main.index_list(messages)') if r[2]]
    if not any(tuple(x[2] for x in conn.execute('PRAGMA main.index_info("' + r[1].replace('"', '""') + '")')) == ('dedup',) for r in unique):
        raise RuntimeError('missing unique dedup')
    if len(unique) != 1 or unique[0][4]:
        raise RuntimeError('unsupported messages unique constraints')
    index_name = unique[0][1].replace('"', '""')
    if any(r[4].upper() != 'BINARY' for r in conn.execute('PRAGMA main.index_xinfo("' + index_name + '")') if r[5]):
        raise RuntimeError('unsupported dedup collation')
    if any(r[1] not in ('main', 'temp') for r in conn.execute('PRAGMA database_list')):
        raise RuntimeError('attached databases unsupported for receipts')
    if conn.execute("SELECT 1 FROM sqlite_temp_schema WHERE name IN ('messages','message_receipts') OR (type='trigger' AND tbl_name IN ('messages','message_receipts'))").fetchone():
        raise RuntimeError('temporary message objects unsupported')


def schema_present(conn):
    row = conn.execute('SELECT type, sql FROM sqlite_schema WHERE name=?', (TABLE,)).fetchone()
    if row is None:
        return False
    _messages_contract(conn)
    if row[0] != 'table' or _sql(row[1] or '') != _sql(TABLE_SQL):
        raise RuntimeError('invalid message receipt schema')
    triggers = dict(conn.execute("SELECT name, sql FROM sqlite_schema WHERE type='trigger' AND tbl_name='messages'"))
    from . import message_cold
    expected = message_cold.HOT_TRIGGERS if message_cold.installed(conn) else TRIGGERS
    if set(triggers) != set(expected) or any(_sql(triggers[k]) != _sql(v) for k, v in expected.items()):
        raise RuntimeError('untrusted messages triggers')
    if conn.execute("SELECT 1 FROM sqlite_schema WHERE type='trigger' AND tbl_name=?", (TABLE,)).fetchone():
        raise RuntimeError('untrusted receipt triggers')
    return True


def install_schema(conn):
    """Explicit opt-in, caller-owned transaction; never called by startup."""
    if not conn.in_transaction:
        raise RuntimeError('install_schema requires an explicit caller transaction')
    _messages_contract(conn)
    if schema_present(conn):
        return
    if conn.execute("SELECT 1 FROM sqlite_schema WHERE type='trigger' AND tbl_name='messages'").fetchone():
        raise RuntimeError('untrusted messages triggers')
    conn.execute(TABLE_SQL)
    for sql in TRIGGERS.values():
        conn.execute(sql)
    schema_present(conn)


def full_hash(row):
    return _hash([row[k] for k in FIELDS])


@contextmanager
def existing_writer(path):
    """Existing SQLite only: no mkdir, ensure_schema, migrations or PRAGMA writes."""
    import sqlite3
    from pathlib import Path
    conn = sqlite3.connect(Path(path).resolve().as_uri() + '?mode=rw', uri=True)
    try:
        conn.execute('BEGIN IMMEDIATE')
        yield conn
        conn.commit()
    except BaseException as exc:
        try:
            conn.rollback()
        except BaseException as secondary:
            exc.add_note('rollback also failed: ' + repr(secondary))
        raise
    finally:
        conn.close()


def insert_message(conn, columns, credential=None):
    """Caller owns transaction. Only a real new row can acquire a receipt."""
    if not conn.in_transaction:
        raise RuntimeError('insert_message requires a caller transaction')
    present = schema_present(conn)
    if credential is not None:
        if type(credential) is not Credential:
            raise ValueError('invalid credential')
        from .textutil import truncate
        q = credential.payload
        expected = dict(ts_ms=q[6], where_key=q[0], who_id=q[1], who_name=q[3],
                        text=truncate(q[2], 4000, ''), is_bot=0, mentions_bot=int(q[5] or not q[4]), raw='')
        if any(columns.get(k) != v for k, v in expected.items()):
            raise ValueError('credential does not match stored projection')
    from . import message_cold
    if message_cold.installed(conn) and conn.execute('SELECT 1 FROM message_cold WHERE dedup=?', (columns['dedup'],)).fetchone():
        return False
    names = FIELDS[1:]
    cur = conn.execute('INSERT INTO messages (' + ','.join(names) + ') VALUES (' +
                       ','.join('?' for _ in names) + ') ON CONFLICT(dedup) DO NOTHING',
                       tuple(columns[k] for k in names))
    if cur.rowcount != 1:
        return False
    if present and credential is not None:
        cur = conn.execute('SELECT ' + ','.join(FIELDS) + ' FROM messages WHERE dedup COLLATE BINARY=?', (columns['dedup'],))
        row = dict(zip(FIELDS, cur.fetchone()))
        conn.execute('INSERT INTO message_receipts VALUES (?,?,?,?,?,?)',
                     (row['id'], row['where_key'], full_hash(row), VERSION,
                      str(credential.payload[7]), _hash(credential.payload)))
    return True


def revoke_replace_conflicts(conn, incoming):
    """Run immediately before each REPLACE in the same transaction.

    Omitted dedup means the messages DEFAULT '', explicit NULL matches nothing.
    Both id and dedup may collide with DIFFERENT rows; revoke both, never all.
    """
    if not schema_present(conn):
        return
    if not conn.in_transaction:
        raise RuntimeError('receipt revocation requires a caller transaction')
    row = {k.lower(): v for k, v in incoming.items()}
    conn.execute('DELETE FROM message_receipts WHERE message_id IN '
                 '(SELECT id FROM messages WHERE id=? OR dedup COLLATE BINARY=?)',
                 (row.get('id'), row.get('dedup', '')))


def delete_message(conn, message_id):
    """Explicit user deletion: remove both copies and revoke, never preserve evidence."""
    if not conn.in_transaction:
        raise RuntimeError('message deletion requires a caller transaction')
    from . import message_cold
    if schema_present(conn):
        conn.execute('DELETE FROM message_receipts WHERE message_id=?', (message_id,))
    count = conn.execute('DELETE FROM messages WHERE id=?', (message_id,)).rowcount
    if message_cold.installed(conn):
        count += conn.execute('DELETE FROM message_cold WHERE id=?', (message_id,)).rowcount
    return count


def verified_receipt(conn, message_id, where_key):
    """Verify one known id/where, not a general privacy/history reader."""
    import re
    if (type(message_id) is not int or message_id <= 0 or type(where_key) is not str
            or not (where_key == LOCAL_WHERE
                    or re.fullmatch(r'(?:group|private):[1-9][0-9]*', where_key))):
        return None
    if not schema_present(conn):
        return None
    from . import message_cold
    # A duplicated id is ambiguous even if hashes match or cold is deactivated.
    if message_cold.installed(conn) and conn.execute('SELECT 1 FROM messages h JOIN message_cold c ON c.id=h.id WHERE h.id=?', (message_id,)).fetchone():
        return None
    table = message_cold.source_sql(conn)
    cur = conn.execute('SELECT ' + ','.join('m.' + f for f in FIELDS) +
                       ',r.full_hash,r.version,r.platform_message_id FROM ' + table + ' m '
                       'JOIN message_receipts r ON r.message_id=m.id '
                       'WHERE m.id=? AND m.where_key=? AND r.where_key=?',
                       (message_id, where_key, where_key))
    got = cur.fetchone()
    if got is None or got[12] != VERSION:
        return None
    row = dict(zip(FIELDS, got[:11]))
    if full_hash(row) != got[11]:
        return None
    return dict(message_id=message_id, where_key=where_key, version=VERSION,
                full_hash=got[11], platform_message_id=got[13])
