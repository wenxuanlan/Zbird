"""Explicit-install profile evidence and correction journal; no import/startup IO.

Trusted Python/SQLite boundary, not a hostile plugin sandbox. Legacy values are
never assigned fabricated message evidence. Existing four ledgers are projections.
"""
import hashlib
import json
import uuid

from . import message_provenance as messages

COLUMNS = ('traits', 'facts', 'topics', 'pending', 'impression')
SQL = '''CREATE TABLE profile_entries (
 id TEXT NOT NULL, version INTEGER NOT NULL, uid TEXT NOT NULL,
 column_name TEXT NOT NULL, content TEXT NOT NULL, status TEXT NOT NULL,
 evidence TEXT NOT NULL, actor TEXT NOT NULL, previous_version INTEGER,
 projection_id INTEGER, PRIMARY KEY(id,version))'''


def installed(conn):
    row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='profile_entries'").fetchone()
    if row is None:
        return False
    if ' '.join(row[0].split()).lower() != ' '.join(SQL.split()).lower():
        raise RuntimeError('unsupported profile entry schema')
    return True


def install_schema(conn):
    if not conn.in_transaction:
        raise RuntimeError('explicit transaction required')
    if not installed(conn):
        conn.execute(SQL)


def correction_snapshot(conn, uids):
    return {str(uid): history(conn, uid) for uid in sorted(set(str(u) for u in uids))}


def _transaction(conn):
    if not conn.in_transaction or not installed(conn):
        raise RuntimeError('profile entries require installed schema and transaction')


def history(conn, uid):
    if not installed(conn):
        return []
    cur = conn.execute('SELECT * FROM profile_entries WHERE uid=? ORDER BY rowid', (str(uid),))
    names = [d[0] for d in cur.description]
    return [dict(zip(names, row)) for row in cur]


def latest(conn, uid):
    values = {}
    for row in history(conn, uid):
        values[row['id']] = row
    return list(values.values())


def _projected(conn, row):
    if row['column_name'] == 'impression':
        got = conn.execute('SELECT who,content FROM impressions WHERE id=?', (row['projection_id'],)).fetchone()
        return bool(got and got[0] == row['uid'] and got[1] == row['content'])
    got = conn.execute('SELECT '+row['column_name']+' FROM people WHERE uid=?', (row['uid'],)).fetchone()
    try:
        return bool(got and row['content'] in json.loads(got[0]))
    except (ValueError, TypeError):
        return False


def verified_quotes(conn, uid, quotes, encoded):
    """Subset of frozen exact messages, rechecked against actual QQ receipts."""
    if type(quotes) is not list or not 1 <= len(quotes) <= 20:
        raise ValueError('each profile entry requires 1..20 quotes')
    snapshot = json.loads(encoded)['messages']
    records = {m['id']: m for m in snapshot}
    result = []
    for q in quotes:
        if type(q) is not dict or set(q) != {'message_id', 'quote'}:
            raise ValueError('invalid quote shape')
        rid, text = q['message_id'], q['quote']
        if type(rid) is not int or type(text) is not str or not text.strip():
            raise ValueError('invalid quote')
        row = records.get(rid)
        if row is None or row['is_bot'] or str(row['who_id']) != str(uid) or text not in row['text']:
            raise ValueError('quote not from the named human in frozen input')
        receipt = messages.verified_receipt(conn, rid, row['where_key'])
        if receipt is None or receipt['full_hash'] != messages.full_hash(row):
            raise ValueError('quote receipt changed or missing')
        result.append({'message_id': rid, 'quote': text, 'where_key': row['where_key'],
                       'full_hash': receipt['full_hash']})
    return json.dumps(result, ensure_ascii=False, sort_keys=True)


def _evidence_current(conn, encoded):
    try:
        quotes = json.loads(encoded)
        if not quotes:
            return False
        for q in quotes:
            receipt = messages.verified_receipt(conn, q['message_id'], q['where_key'])
            if receipt is None or receipt['full_hash'] != q['full_hash']:
                return False
        return True
    except (ValueError, TypeError, KeyError):
        return False


def current_entries(conn, uid):
    return [r for r in latest(conn, uid) if r['status'] == 'current' and _projected(conn, r)
            and (r['evidence'] == '[]' and r['actor'] != 'learning' or _evidence_current(conn, r['evidence']))]


def add(conn, uid, column, content, *, quotes, encoded, projection_id=None):
    _transaction(conn)
    if column not in COLUMNS or not content.strip():
        raise ValueError('invalid profile entry')
    evidence = verified_quotes(conn, uid, quotes, encoded)
    past = history(conn, uid)
    from .textutil import sim_key
    denied = [r for r in past if r['status'] in ('corrected', 'revoked', 'completed')]
    if any(sim_key(r['content']) == sim_key(content) or
           {q['message_id'] for q in json.loads(r['evidence'])} &
           {q['message_id'] for q in json.loads(evidence)} for r in denied):
        raise ValueError('corrected value or superseded evidence cannot be relearned')
    for row in current_entries(conn, uid):
        if row['column_name'] == column and row['content'] == content:
            return row['id']
    eid = uuid.uuid4().hex
    conn.execute('INSERT INTO profile_entries VALUES (?,?,?,?,?,?,?,?,?,?)',
                 (eid, 1, str(uid), column, content, 'current', evidence, 'learning', None, projection_id))
    return eid


def change(conn, uid, column, old, new=None, *, actor, action='corrected', entry_id=None, expected_version=None, projection_id=None):
    """Called under the same lock as existing CAS/projection update; never model-owned."""
    _transaction(conn)
    if column not in COLUMNS or action not in ('corrected', 'revoked', 'completed') or not actor or actor == 'learning':
        raise ValueError('explicit trusted correction required')
    candidates = [r for r in latest(conn, uid) if r['column_name'] == column and r['content'] == old
                  and r['status'] == 'current'
                  and (projection_id is None or r['projection_id'] == projection_id)]
    row = next((r for r in candidates if entry_id is None or r['id'] == entry_id), None)
    if entry_id is not None and (row is None or type(expected_version) is not int or row['version'] != expected_version):
        raise ValueError('profile entry version conflict')
    if row is None:
        eid, version, evidence = uuid.uuid4().hex, 0, '[]'
        conn.execute('INSERT INTO profile_entries VALUES (?,?,?,?,?,?,?,?,?,?)',
                     (eid, 0, str(uid), column, old, 'legacy_unknown', evidence, actor, None, projection_id))
    else:
        eid, version, evidence = row['id'], row['version'], row['evidence']
        projection_id = row['projection_id']
    conn.execute('INSERT INTO profile_entries VALUES (?,?,?,?,?,?,?,?,?,?)',
                 (eid, version+1, str(uid), column, old, action, evidence, actor, version, projection_id))
    if new is not None:
        conn.execute('INSERT INTO profile_entries VALUES (?,?,?,?,?,?,?,?,?,?)',
                     (eid, version+2, str(uid), column, new, 'current', evidence, actor, version+1, projection_id))
    return eid


def visible_values(conn, uid, column, values, *, projection_id=None):
    """Legacy unknown retained; tracked invalid/superseded values never fall back."""
    if not installed(conn):
        return values
    all_rows = [r for r in history(conn, uid) if r['column_name'] == column
                and (projection_id is None or r['projection_id'] == projection_id)]
    known = {r['content'] for r in all_rows}
    current = {r['content'] for r in current_entries(conn, uid) if r['column_name'] == column
               and (projection_id is None or r['projection_id'] == projection_id)}
    return [v for v in values if v not in known or v in current]


PROFILE_SECTIONS = ('身份与称呼', '关系与相处', '性格与习惯', '喜好与交流偏好',
                    '重要事实与经历', '近期话题与互动', '待回应与约定')

# Canonical seven-section mapping. Normal schema initialization and explicit writers
# may create this table; management_profile remains strictly read-only.
CLASSIFICATION_SQL = '''CREATE TABLE profile_classifications (
 uid TEXT NOT NULL, source TEXT NOT NULL, content TEXT NOT NULL,
 projection_id INTEGER NOT NULL DEFAULT -1,
 section INTEGER NOT NULL CHECK (section BETWEEN 0 AND 6),
 PRIMARY KEY (uid, source, content, projection_id))'''


def validate_section(value) -> int:
    """Accept only a canonical index or exact title; never infer from content."""
    if type(value) is int and 0 <= value < len(PROFILE_SECTIONS):
        return value
    if type(value) is str and value in PROFILE_SECTIONS:
        return PROFILE_SECTIONS.index(value)
    raise ValueError('section must be an integer 0..6 or an exact PROFILE_SECTIONS title')


def set_classification(conn, uid, source, content, section, *, projection_id=-1) -> None:
    """Insert in the caller transaction; conflicting classifications abort the write."""
    section = validate_section(section)
    if not conn.in_transaction:
        raise RuntimeError('classification requires caller transaction')
    conn.execute(CLASSIFICATION_SQL.replace('CREATE TABLE ', 'CREATE TABLE IF NOT EXISTS ', 1))
    key = (str(uid), source, content, projection_id)
    conn.execute('INSERT INTO profile_classifications(uid,source,content,projection_id,section) '
                 'VALUES(?,?,?,?,?) ON CONFLICT(uid,source,content,projection_id) DO NOTHING',
                 (*key, section))
    row = conn.execute('SELECT section FROM profile_classifications '
                       'WHERE uid=? AND source=? AND content=? AND projection_id=?', key).fetchone()
    if row is None or row[0] != section:
        raise ValueError('profile classification section conflict')


def classifications_installed(conn):
    row = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='profile_classifications'").fetchone()
    return row is not None


def projection_key(item):
    """Stable identity of an unresolved item; no evidence field participates."""
    source = item.get('source') or item.get('column_name')
    pid = item.get('projection_id')
    return (str(source), item.get('content') or '', -1 if pid is None else int(pid))


def classification_sections(conn, uid):
    """uid -> {(source, content, projection_id): section}; empty when not installed."""
    if not classifications_installed(conn):
        return {}
    rows = conn.execute('SELECT source, content, projection_id, section FROM profile_classifications'
                        ' WHERE uid=?', (str(uid),))
    return {(str(r[0]), r[1], int(r[2])): int(r[3]) for r in rows}


def recorded_date_key(uid, column, content):
    """First recording date identity; content/evidence and dedup remain untouched."""
    value = json.dumps([str(uid), column, content], ensure_ascii=False)
    return 'profile_recorded_date:' + hashlib.sha256(value.encode('utf-8')).hexdigest()


def management_profile(conn, uid):
    """Live management projection, never a model disclosure authorization.

    Original ledgers remain authoritative; classifications only refine management display.
    Explicit section labels refine ledger defaults without semantic guessing.
    Explicit management classifications override title prefixes and ledger defaults;
    evidence fields are never rewritten and impressions without a section stay unresolved.
    """
    cur = conn.execute('SELECT * FROM people WHERE uid=?', (str(uid),))
    row = cur.fetchone()
    if row is None:
        return None
    person = dict(zip([d[0] for d in cur.description], row))
    sections = [{'title': title, 'items': []} for title in PROFILE_SECTIONS]
    unresolved = []
    for field, slot in (('call_name', 0), ('name', 0), ('nickname', 0), ('relation', 1)):
        if person.get(field):
            sections[slot]['items'].append({'content': person[field], 'source': field,
                'evidence_status': 'management', 'id': None, 'version': None, 'evidence': '[]'})
    entries = current_entries(conn, uid)
    all_entries = history(conn, uid)
    defaults = {'traits': 2, 'facts': 4, 'topics': 5, 'pending': 6}
    ledger_values = {}
    for column in defaults:
        try:
            values = json.loads(person.get(column) or '[]')
        except (ValueError, TypeError):
            values = []
        ledger_values[column] = [v for v in values if isinstance(v, str)] if isinstance(values, list) else []
    keys = [recorded_date_key(uid, column, value) for column, values in ledger_values.items() for value in values]
    dates = {}
    if keys and conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='meta'").fetchone():
        dates = dict(conn.execute('SELECT key,value FROM meta WHERE key IN (' + ','.join('?' for _ in keys) + ')', keys))
    from .textutil import ts_text
    impressions = list(conn.execute('SELECT id,content,ts_ms FROM impressions WHERE who=? ORDER BY id', (str(uid),)))
    impression_dates = {imp[0]: ts_text(int(imp[2]))[:10] if imp[2] is not None else None for imp in impressions}
    sections_by_key = classification_sections(conn, uid)

    def place(item):
        slot = sections_by_key.get(projection_key(item))
        if slot is None:
            slot = next((i for i, title in enumerate(PROFILE_SECTIONS)
                         if item['content'].startswith((title + '：', title + ':'))),
                        defaults.get(item.get('column_name') or item.get('source')))
        (unresolved if slot is None else sections[slot]['items']).append(item)

    for entry in entries:
        recorded_date = (impression_dates.get(entry['projection_id']) if entry['column_name'] == 'impression'
                         else dates.get(recorded_date_key(uid, entry['column_name'], entry['content'])))
        item = dict(entry, recorded_date=recorded_date,
                    evidence_status='verified' if _evidence_current(conn, entry['evidence']) else 'unknown')
        place(item)
    # Legacy unknown survives; tracked invalid/retired content never falls back.
    for column, values in ledger_values.items():
        known = {e['content'] for e in all_entries if e['column_name'] == column}
        for value in values:
            if value not in known:
                place({'content': value, 'source': column, 'id': None,
                    'recorded_date': dates.get(recorded_date_key(uid, column, value)),
                    'version': None, 'evidence': '[]', 'evidence_status': 'unknown'})
    for imp in impressions:
        if not any(e['column_name'] == 'impression' and e['projection_id'] == imp[0] for e in all_entries):
            place({'content': imp[1], 'source': 'impression', 'projection_id': imp[0],
                'recorded_date': impression_dates[imp[0]],
                'id': None, 'version': None, 'evidence': '[]', 'evidence_status': 'unknown'})
    return {'uid': str(uid), 'scope': 'management', 'sections': sections, 'unresolved': unresolved}


def revoke_uid(conn, uid, *, actor='restore'):
    if not installed(conn):
        return
    for row in latest(conn, uid):
        if row['status'] == 'current':
            change(conn, uid, row['column_name'], row['content'], actor=actor,
                   action='revoked', entry_id=row['id'], expected_version=row['version'])
