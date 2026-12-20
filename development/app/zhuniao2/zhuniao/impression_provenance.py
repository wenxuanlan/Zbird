"""Explicit opt-in impression provenance. Trusted Python/SQLite owner contract.
No import IO, automatic installation, activation, backfill or review.
"""
import json
from . import message_provenance as messages
from . import memory_privacy as privacy

FIELDS = ('id', 'ts_ms', 'who', 'nickname', 'kind', 'content', 'dedup')
SCHEMA = {
    'impression_sources': '''CREATE TABLE impression_sources (
 impression_id INTEGER PRIMARY KEY, row_hash TEXT NOT NULL, full_text TEXT NOT NULL,
 evidence_json TEXT NOT NULL, source_ref TEXT NOT NULL, where_key TEXT NOT NULL,
 review_ref TEXT NOT NULL DEFAULT '', review_version TEXT NOT NULL DEFAULT '')''',
    'impression_privacy_state': '''CREATE TABLE impression_privacy_state (
 singleton INTEGER PRIMARY KEY CHECK(singleton=1), active INTEGER NOT NULL CHECK(active IN (0,1)))''',
}
TRIGGERS = {f'impression_sources_{op.lower()}':
    f'''CREATE TRIGGER impression_sources_{op.lower()} AFTER {op} ON impressions
 BEGIN DELETE FROM impression_sources WHERE impression_id=OLD.id; END'''
    for op in ('UPDATE', 'DELETE')}


def _transaction(conn):
    if not conn.in_transaction:
        raise RuntimeError('impression provenance requires caller transaction')


def schema_present(conn):
    found = dict(conn.execute("SELECT name,sql FROM main.sqlite_schema WHERE name IN ('impression_sources','impression_privacy_state')"))
    if not found:
        if conn.execute("SELECT 1 FROM main.sqlite_schema WHERE name LIKE 'impression_sources_%'").fetchone() or conn.execute("SELECT 1 FROM sqlite_temp_schema WHERE name IN ('impressions','impression_sources','impression_privacy_state') OR tbl_name IN ('impression_sources','impression_privacy_state')").fetchone():
            raise RuntimeError('orphan impression provenance objects')
        return False
    if set(found) != set(SCHEMA) or any(messages._sql(found[k] or '') != messages._sql(v) for k, v in SCHEMA.items()):
        raise RuntimeError('invalid impression provenance schema')
    if any(r[1] not in ('main', 'temp') for r in conn.execute('PRAGMA database_list')):
        raise RuntimeError('attached databases unsupported')
    names = ('impressions', *SCHEMA)
    if any(r[0] in names or r[1] in names for r in conn.execute('SELECT name,tbl_name FROM sqlite_temp_schema')):
        raise RuntimeError('temporary impression objects unsupported')
    info = list(conn.execute('PRAGMA main.table_xinfo(impressions)'))
    if tuple(r[1] for r in info) != FIELDS or any(r[6] for r in info):
        raise RuntimeError('unsupported impression columns')
    if info[0][2].upper() != 'INTEGER' or info[0][5] != 1 or info[-1][4] is not None or not info[-1][3]:
        raise RuntimeError('unsupported impression keys/default')
    unique = [r for r in conn.execute('PRAGMA main.index_list(impressions)') if r[2]]
    if len(unique) != 1 or unique[0][4]:
        raise RuntimeError('unsupported impression unique constraints')
    index = unique[0][1].replace('"', '""')
    if tuple(r[2] for r in conn.execute('PRAGMA main.index_info("' + index + '")')) != ('dedup',) or any(r[4].upper() != 'BINARY' for r in conn.execute('PRAGMA main.index_xinfo("' + index + '")') if r[5]):
        raise RuntimeError('unsupported impression dedup index')
    actual = dict(conn.execute("SELECT name,sql FROM main.sqlite_schema WHERE type='trigger' AND tbl_name='impressions'"))
    if set(actual) != set(TRIGGERS) or any(messages._sql(actual[k]) != messages._sql(v) for k, v in TRIGGERS.items()):
        raise RuntimeError('unsupported impression triggers')
    if conn.execute("SELECT 1 FROM main.sqlite_schema WHERE type='trigger' AND tbl_name IN ('impression_sources','impression_privacy_state')").fetchone():
        raise RuntimeError('unsupported provenance triggers')
    return True


def install_schema(conn):
    _transaction(conn)
    if schema_present(conn):
        return
    for sql in (*SCHEMA.values(), *TRIGGERS.values()):
        conn.execute(sql)
    conn.execute('INSERT INTO impression_privacy_state VALUES (1,0)')
    schema_present(conn)


def activate_safe_readers(conn):
    """Explicit policy switch: hides ALL unknown history and people free text."""
    _transaction(conn)
    if not schema_present(conn):
        raise RuntimeError('explicit install required')
    conn.execute('UPDATE impression_privacy_state SET active=1 WHERE singleton=1')
    if not active(conn):
        raise RuntimeError('missing privacy activation state')


def active(conn):
    if not schema_present(conn):
        return False
    row = conn.execute('SELECT active FROM impression_privacy_state WHERE singleton=1').fetchone()
    if row is None or row[0] not in (0, 1):
        raise RuntimeError('invalid privacy activation state')
    return row[0] == 1


def evidence(snapshot, ref):
    """Capture exact render input; not itself authority. Validate again at write/read."""
    return json.dumps({'messages': snapshot, 'ref': ref}, ensure_ascii=False, sort_keys=True, allow_nan=False)


def verified_source(conn, encoded):
    _transaction(conn)
    try:
        value = json.loads(encoded)
        records, ref = value['messages'], value['ref']
        if type(records) is not list or not 1 <= len(records) <= 1000:
            return privacy.UNKNOWN_SOURCE
        keys, ids = [], set()
        for row in records:
            if type(row) is not dict or set(row) != set(messages.FIELDS):
                return privacy.UNKNOWN_SOURCE
            rid, wk = row['id'], row['where_key']
            if type(rid) is not int or rid in ids:
                return privacy.UNKNOWN_SOURCE
            ids.add(rid)
            receipt = messages.verified_receipt(conn, rid, wk)
            if receipt is None or receipt['full_hash'] != messages.full_hash(row):
                return privacy.UNKNOWN_SOURCE
            keys.append(wk)
        return privacy.trusted_session_source(where_key=keys[0], evidence_where_keys=tuple(keys), evidence_ref=ref)
    except (ValueError, TypeError, KeyError):
        return privacy.UNKNOWN_SOURCE


def persist(conn, rid, full_text, encoded):
    _transaction(conn)
    source = verified_source(conn, encoded)
    if source.kind != 'session':
        return
    row = conn.execute('SELECT ' + ','.join(FIELDS) + ' FROM impressions WHERE id=?', (rid,)).fetchone()
    from .textutil import truncate
    if type(full_text) is not str or not row or row[5] != truncate(full_text, 600, ''):
        raise ValueError('full generated text does not match impression projection')
    conn.execute('INSERT INTO impression_sources VALUES (?,?,?,?,?,?,?,?)',
                 (rid, messages._hash(list(row)), full_text, encoded, source.evidence_ref, source.where_key, '', ''))


def revoke_replace_conflicts(conn, incoming):
    from . import profile_entries
    if profile_entries.installed(conn):
        for who, content, rid in conn.execute('SELECT who,content,id FROM impressions WHERE id=? OR dedup=?', (incoming.get('id'), incoming.get('dedup'))).fetchall():
            profile_entries.change(conn, who, 'impression', content, actor='restore', action='revoked', projection_id=rid)
    if not schema_present(conn):
        return
    _transaction(conn)
    row = {k.lower(): v for k, v in incoming.items()}
    conn.execute('DELETE FROM impression_sources WHERE impression_id IN '
                 '(SELECT id FROM impressions WHERE id=? OR dedup COLLATE BINARY=?)',
                 (row.get('id'), row.get('dedup')))


def _validated(conn, row, binding, cache=None):
    from .textutil import truncate
    if not binding or messages._hash([row[k] for k in FIELDS]) != binding[1] or type(binding[2]) is not str or row['content'] != truncate(binding[2], 600, ''):
        return None
    if cache is None:
        cache = {}
    if binding[3] not in cache:
        cache[binding[3]] = verified_source(conn, binding[3])
    source = cache[binding[3]]
    if source.kind != 'session' or (source.evidence_ref, source.where_key) != (binding[4], binding[5]):
        return None
    return source


def review_group(conn, impression_id, *, approved, review_ref):
    """Independent trusted reviewer ONLY, never model checked/source fields."""
    _transaction(conn)
    if not schema_present(conn):
        raise RuntimeError('explicit install required')
    if approved is False:
        conn.execute("UPDATE impression_sources SET review_ref='',review_version='' WHERE impression_id=?", (impression_id,))
        return False
    cur = conn.execute('SELECT * FROM impressions WHERE id=?', (impression_id,))
    raw = cur.fetchone()
    row = dict(zip(FIELDS, raw)) if raw else {}
    binding = conn.execute('SELECT * FROM impression_sources WHERE impression_id=?', (impression_id,)).fetchone()
    source = _validated(conn, row, binding) if raw else None
    review = privacy.trusted_group_review(content=binding[2] if binding else None, source=source,
                                          approved=approved, review_ref=review_ref)
    if review is None:
        return False
    conn.execute('UPDATE impression_sources SET review_ref=?,review_version=? WHERE impression_id=?',
                 (review.review_ref, review.policy_version, impression_id))
    return True


def read_page(conn, *, where_key, who='', limit=20, before_id=None, scan_limit=100):
    """Bounded scan (<=200 rows, <=1000 evidence/row), filter before limit.

    Returns (visible rows, next id cursor). Does not promise to find every visible
    row in one call. Caller owns a read snapshot transaction.
    """
    _transaction(conn)
    if type(limit) is not int or not 1 <= limit <= 100 or type(scan_limit) is not int or not 1 <= scan_limit <= 200:
        raise ValueError('invalid read bounds')
    if not active(conn):
        raise RuntimeError('safe readers not explicitly active')
    target = privacy.trusted_target(where_key)
    if target is None:
        return [], None
    if before_id is not None and (type(before_id) is not int or before_id <= 0):
        raise ValueError('invalid cursor')
    cur = conn.execute('SELECT ' + ','.join('i.' + k for k in FIELDS) + ',s.* FROM impressions i '
                       'LEFT JOIN impression_sources s ON s.impression_id=i.id '
                       'WHERE s.where_key=? AND (?=\'\' OR i.who=?) AND (? IS NULL OR i.id<?) ORDER BY i.id DESC LIMIT ?',
                       (where_key, who, who, before_id, before_id, scan_limit))
    out, cursor, cache = [], None, {}
    for record in cur.fetchall():
        row = dict(zip(FIELDS, record[:7]))
        cursor = row['id']
        binding = record[7:]
        source = _validated(conn, row, binding, cache) if binding[0] is not None else None
        if source is None:
            continue
        review = privacy.GroupReview(binding[2], source, binding[6], binding[7]) if binding[6] else None
        if privacy.is_visible(binding[2], source=source, target=target, group_review=review):
            out.append(row)
            if len(out) == limit:
                break
    return out, cursor
