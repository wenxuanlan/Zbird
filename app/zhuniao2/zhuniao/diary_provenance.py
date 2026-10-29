"""Opt-in diary-only provenance. No automatic DDL, activation or review.

Trusted Python/SQLite-owner contract, not hostile-writer protection. Independent
from impression activation. All diary row fields are bound; edits revoke authorization.
"""
import json
from . import message_provenance as messages, memory_privacy as privacy
from .impression_provenance import verified_source
from .textutil import truncate

FIELDS = ('id','ts_ms','mood','content','tags','dedup')
BOUND = FIELDS
SCHEMA = {
 'diary_sources': '''CREATE TABLE diary_sources (diary_id INTEGER PRIMARY KEY,
 row_hash TEXT NOT NULL, full_json TEXT NOT NULL, evidence_json TEXT NOT NULL,
 source_ref TEXT NOT NULL, where_key TEXT NOT NULL, review_ref TEXT NOT NULL DEFAULT '',
 review_version TEXT NOT NULL DEFAULT '')''',
 'diary_privacy_state': '''CREATE TABLE diary_privacy_state (
 singleton INTEGER PRIMARY KEY CHECK(singleton=1), active INTEGER NOT NULL CHECK(active IN (0,1)))''',
}
TRIGGERS = {
 'diary_sources_update': 'CREATE TRIGGER diary_sources_update AFTER UPDATE ON diary WHEN ' +
 ' OR '.join('OLD.'+k+' IS NOT NEW.'+k for k in BOUND) +
 ' BEGIN DELETE FROM diary_sources WHERE diary_id=OLD.id; END',
 'diary_sources_delete': 'CREATE TRIGGER diary_sources_delete AFTER DELETE ON diary BEGIN DELETE FROM diary_sources WHERE diary_id=OLD.id; END',
}

def transaction(conn):
    if not conn.in_transaction:
        raise RuntimeError('diary provenance requires caller transaction')


def schema_present(conn):
    found = dict(conn.execute("SELECT name,sql FROM main.sqlite_schema WHERE name IN ('diary_sources','diary_privacy_state')"))
    temp = conn.execute("SELECT 1 FROM sqlite_temp_schema WHERE name IN ('diary','diary_sources','diary_privacy_state') OR tbl_name IN ('diary','diary_sources','diary_privacy_state')").fetchone()
    if temp:
        raise RuntimeError('temporary diary objects unsupported')
    if not found:
        if conn.execute("SELECT 1 FROM main.sqlite_schema WHERE name LIKE 'diary_sources_%'").fetchone():
            raise RuntimeError('orphan diary provenance objects')
        return False
    if set(found) != set(SCHEMA) or any(messages._sql(found[k] or '') != messages._sql(v) for k,v in SCHEMA.items()):
        raise RuntimeError('invalid diary provenance schema')
    if any(r[1] not in ('main','temp') for r in conn.execute('PRAGMA database_list')):
        raise RuntimeError('attached databases unsupported')
    info = list(conn.execute('PRAGMA main.table_xinfo(diary)'))
    if tuple(r[1] for r in info) != FIELDS or any(r[6] for r in info):
        raise RuntimeError('unsupported diary columns')
    if info[0][2].upper() != 'INTEGER' or info[0][5] != 1 or info[-1][4] is not None or not info[-1][3]:
        raise RuntimeError('unsupported diary keys/default')
    unique = [r for r in conn.execute('PRAGMA main.index_list(diary)') if r[2]]
    if len(unique) != 1 or unique[0][4]:
        raise RuntimeError('unsupported diary uniqueness')
    index = unique[0][1].replace('"','""')
    if tuple(r[2] for r in conn.execute('PRAGMA main.index_info("'+index+'")')) != ('dedup',) or any(r[4].upper() != 'BINARY' for r in conn.execute('PRAGMA main.index_xinfo("'+index+'")') if r[5]):
        raise RuntimeError('unsupported diary dedup')
    triggers = dict(conn.execute("SELECT name,sql FROM main.sqlite_schema WHERE type='trigger' AND tbl_name='diary'"))
    if set(triggers) != set(TRIGGERS) or any(messages._sql(triggers[k]) != messages._sql(v) for k,v in TRIGGERS.items()):
        raise RuntimeError('unsupported diary triggers')
    if conn.execute("SELECT 1 FROM main.sqlite_schema WHERE type='trigger' AND tbl_name IN ('diary_sources','diary_privacy_state')").fetchone():
        raise RuntimeError('unsupported diary authority triggers')
    return True


def install_schema(conn):
    transaction(conn)
    if schema_present(conn): return
    for sql in (*SCHEMA.values(), *TRIGGERS.values()): conn.execute(sql)
    conn.execute('INSERT INTO diary_privacy_state VALUES(1,0)')
    schema_present(conn)


def active(conn):
    if not schema_present(conn): return False
    row = conn.execute('SELECT active FROM diary_privacy_state WHERE singleton=1').fetchone()
    if row is None or row[0] not in (0,1): raise RuntimeError('invalid diary activation')
    return row[0] == 1


def activate_safe_readers(conn):
    """Explicit opt-in hides unknown diary history; drain old readers first."""
    transaction(conn)
    if not schema_present(conn): raise RuntimeError('explicit diary install required')
    conn.execute('UPDATE diary_privacy_state SET active=1 WHERE singleton=1')
    if not active(conn): raise RuntimeError('missing diary activation')


def full_payload(content, mood, tags):
    return json.dumps(dict(content=content,mood=mood,tags=list(tags)),ensure_ascii=False,sort_keys=True,allow_nan=False)


def projection_matches(row, encoded):
    try:
        value=json.loads(encoded)
        if set(value) != {'content','mood','tags'}: return False
        if any(type(value[k]) is not str for k in ('content','mood')) or type(value['tags']) is not list or any(type(t) is not str for t in value['tags']): return False
        return (row['content']==truncate(value['content'].strip(),1500,'') and row['mood']==value['mood'] and
                json.loads(row['tags'])==value['tags'])
    except (TypeError,ValueError): return False


def review_text(encoded):
    value=json.loads(encoded)
    return '\n'.join([value['content'],value['mood'],*value['tags']])


def persist(conn, rid, full_json, evidence):
    transaction(conn)
    source=verified_source(conn,evidence)
    if source.kind != 'session': return
    raw=conn.execute('SELECT * FROM diary WHERE id=?',(rid,)).fetchone()
    row=dict(zip(FIELDS,raw)) if raw else {}
    if not row or not projection_matches(row,full_json): raise ValueError('diary full payload mismatch')
    conn.execute('INSERT INTO diary_sources VALUES(?,?,?,?,?,?,?,?)',(rid,messages._hash([row[k] for k in BOUND]),full_json,evidence,source.evidence_ref,source.where_key,'',''))


def validate(conn,row,binding,cache):
    if not binding or binding[0] is None or messages._hash([row[k] for k in BOUND]) != binding[1] or not projection_matches(row,binding[2]): return None
    if binding[3] not in cache: cache[binding[3]]=verified_source(conn,binding[3])
    source=cache[binding[3]]
    return source if source.kind=='session' and (source.evidence_ref,source.where_key)==(binding[4],binding[5]) else None


def review_group(conn, diary_id, *, approved, review_ref):
    transaction(conn)
    if not schema_present(conn): raise RuntimeError('explicit diary install required')
    if approved is False:
        conn.execute("UPDATE diary_sources SET review_ref='',review_version='' WHERE diary_id=?",(diary_id,));return False
    raw=conn.execute('SELECT * FROM diary WHERE id=?',(diary_id,)).fetchone()
    binding=conn.execute('SELECT * FROM diary_sources WHERE diary_id=?',(diary_id,)).fetchone()
    source=validate(conn,dict(zip(FIELDS,raw)),binding,{}) if raw else None
    review=privacy.trusted_group_review(content=review_text(binding[2]) if source is not None else None,source=source,approved=approved,review_ref=review_ref)
    if review is None:return False
    conn.execute('UPDATE diary_sources SET review_ref=?,review_version=? WHERE diary_id=?',(review.review_ref,review.policy_version,diary_id));return True


def revoke_replace_conflicts(conn,incoming):
    if not schema_present(conn):return
    transaction(conn)
    row={k.lower():v for k,v in incoming.items()}
    conn.execute('DELETE FROM diary_sources WHERE diary_id IN (SELECT id FROM diary WHERE id=? OR dedup COLLATE BINARY=?)',(row.get('id'),row.get('dedup')))


def read_page(conn, *, where_key, since_ms=0, before_id=None, scan_limit=100, limit=20):
    """Bounded same-domain candidates; returns rows and continuation id.

    At most 200 candidates and <=1000 inputs per distinct evidence. Does not
    promise an exhaustive search. Caller owns the read snapshot transaction.
    """
    transaction(conn)
    if type(scan_limit) is not int or not 1<=scan_limit<=200 or type(limit) is not int or not 1<=limit<=100:raise ValueError('invalid diary read bounds')
    if type(since_ms) is not int or since_ms<0:raise ValueError('invalid diary since')
    if before_id is not None and (type(before_id) is not int or before_id<=0):raise ValueError('invalid diary cursor')
    if not active(conn):raise RuntimeError('diary safe readers not active')
    target=privacy.trusted_target(where_key)
    if target is None:return [],None
    cur=conn.execute('SELECT '+','.join('d.'+k for k in FIELDS)+',s.* FROM diary d JOIN diary_sources s ON s.diary_id=d.id WHERE s.where_key=? AND d.ts_ms>=? AND (? IS NULL OR d.id<?) ORDER BY d.id DESC LIMIT ?', (where_key,since_ms,before_id,before_id,scan_limit))
    out,cursor,cache=[],None,{}
    for raw in cur.fetchall():
        row=dict(zip(FIELDS,raw[:6]));binding=raw[6:];cursor=row['id']
        source=validate(conn,row,binding,cache)
        if source is None:continue
        full_text=review_text(binding[2])
        review=privacy.GroupReview(full_text,source,binding[6],binding[7]) if binding[6] else None
        if privacy.is_visible(full_text,source=source,target=target,group_review=review):
            out.append(row)
            if len(out)==limit:break
    return out,cursor
