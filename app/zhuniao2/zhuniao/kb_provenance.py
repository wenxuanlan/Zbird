"""Opt-in kb-only provenance. No automatic DDL, activation or review.

Trusted Python/SQLite-owner contract, not hostile-writer protection. Independent
from impression activation. Statistics do not change the authorized projection.
"""
import json
from . import message_provenance as messages, memory_privacy as privacy
from .impression_provenance import verified_source
from .textutil import norm_text, truncate

FIELDS = ('id','ts_ms','title','body','source','tags','where_key','hits','dedup')
BOUND = tuple(k for k in FIELDS if k != 'hits')
SCHEMA = {
 'kb_sources': '''CREATE TABLE kb_sources (kb_id INTEGER PRIMARY KEY,
 row_hash TEXT NOT NULL, full_json TEXT NOT NULL, evidence_json TEXT NOT NULL,
 source_ref TEXT NOT NULL, where_key TEXT NOT NULL, review_ref TEXT NOT NULL DEFAULT '',
 review_version TEXT NOT NULL DEFAULT '')''',
 'kb_privacy_state': '''CREATE TABLE kb_privacy_state (
 singleton INTEGER PRIMARY KEY CHECK(singleton=1), active INTEGER NOT NULL CHECK(active IN (0,1)))''',
}
TRIGGERS = {
 'kb_sources_update': 'CREATE TRIGGER kb_sources_update AFTER UPDATE ON kb WHEN ' +
 ' OR '.join('OLD.'+k+' IS NOT NEW.'+k for k in BOUND) +
 ' BEGIN DELETE FROM kb_sources WHERE kb_id=OLD.id; END',
 'kb_sources_delete': 'CREATE TRIGGER kb_sources_delete AFTER DELETE ON kb BEGIN DELETE FROM kb_sources WHERE kb_id=OLD.id; END',
}

def transaction(conn):
    if not conn.in_transaction:
        raise RuntimeError('kb provenance requires caller transaction')


def schema_present(conn):
    found = dict(conn.execute("SELECT name,sql FROM main.sqlite_schema WHERE name IN ('kb_sources','kb_privacy_state')"))
    temp = conn.execute("SELECT 1 FROM sqlite_temp_schema WHERE name IN ('kb','kb_sources','kb_privacy_state') OR tbl_name IN ('kb','kb_sources','kb_privacy_state')").fetchone()
    if temp:
        raise RuntimeError('temporary kb objects unsupported')
    if not found:
        if conn.execute("SELECT 1 FROM main.sqlite_schema WHERE name LIKE 'kb_sources_%'").fetchone():
            raise RuntimeError('orphan kb provenance objects')
        return False
    if set(found) != set(SCHEMA) or any(messages._sql(found[k] or '') != messages._sql(v) for k,v in SCHEMA.items()):
        raise RuntimeError('invalid kb provenance schema')
    if any(r[1] not in ('main','temp') for r in conn.execute('PRAGMA database_list')):
        raise RuntimeError('attached databases unsupported')
    info = list(conn.execute('PRAGMA main.table_xinfo(kb)'))
    if tuple(r[1] for r in info) != FIELDS or any(r[6] for r in info):
        raise RuntimeError('unsupported kb columns')
    if info[0][2].upper() != 'INTEGER' or info[0][5] != 1 or info[-1][4] is not None or not info[-1][3]:
        raise RuntimeError('unsupported kb keys/default')
    unique = [r for r in conn.execute('PRAGMA main.index_list(kb)') if r[2]]
    if len(unique) != 1 or unique[0][4]:
        raise RuntimeError('unsupported kb uniqueness')
    index = unique[0][1].replace('"','""')
    if tuple(r[2] for r in conn.execute('PRAGMA main.index_info("'+index+'")')) != ('dedup',) or any(r[4].upper() != 'BINARY' for r in conn.execute('PRAGMA main.index_xinfo("'+index+'")') if r[5]):
        raise RuntimeError('unsupported kb dedup')
    triggers = dict(conn.execute("SELECT name,sql FROM main.sqlite_schema WHERE type='trigger' AND tbl_name='kb'"))
    if set(triggers) != set(TRIGGERS) or any(messages._sql(triggers[k]) != messages._sql(v) for k,v in TRIGGERS.items()):
        raise RuntimeError('unsupported kb triggers')
    if conn.execute("SELECT 1 FROM main.sqlite_schema WHERE type='trigger' AND tbl_name IN ('kb_sources','kb_privacy_state')").fetchone():
        raise RuntimeError('unsupported kb authority triggers')
    return True


def install_schema(conn):
    transaction(conn)
    if schema_present(conn): return
    for sql in (*SCHEMA.values(), *TRIGGERS.values()): conn.execute(sql)
    conn.execute('INSERT INTO kb_privacy_state VALUES(1,0)')
    schema_present(conn)


def active(conn):
    if not schema_present(conn): return False
    row = conn.execute('SELECT active FROM kb_privacy_state WHERE singleton=1').fetchone()
    if row is None or row[0] not in (0,1): raise RuntimeError('invalid kb activation')
    return row[0] == 1


def activate_safe_readers(conn):
    """Explicit opt-in hides unknown kb history; drain old readers first."""
    transaction(conn)
    if not schema_present(conn): raise RuntimeError('explicit kb install required')
    conn.execute('UPDATE kb_privacy_state SET active=1 WHERE singleton=1')
    if not active(conn): raise RuntimeError('missing kb activation')


def full_payload(title,body,source,tags):
    return json.dumps(dict(title=title,body=body,source=source,tags=list(tags)),ensure_ascii=False,sort_keys=True,allow_nan=False)


def projection_matches(row,encoded):
    try:
        v=json.loads(encoded)
        if set(v)!={'title','body','source','tags'}:return False
        if any(type(v[k]) is not str for k in ('title','body','source')) or type(v['tags']) is not list or any(type(t) is not str for t in v['tags']):return False
        body=norm_text(v['body']);title=norm_text(v['title']) or truncate(body,24,'')
        return row['title']==truncate(title,80,'') and row['body']==body and row['source']==v['source'] and row['tags']==','.join(v['tags'])
    except (TypeError,ValueError):return False


def review_text(encoded):
    v=json.loads(encoded)
    return '\n'.join([v['title'],v['body'],v['source'],*v['tags']])


def persist(conn, rid, full_json, evidence):
    transaction(conn)
    source=verified_source(conn,evidence)
    if source.kind != 'session': return
    raw=conn.execute('SELECT * FROM kb WHERE id=?',(rid,)).fetchone()
    row=dict(zip(FIELDS,raw)) if raw else {}
    if not row or row['where_key']!=source.where_key or not projection_matches(row,full_json): raise ValueError('kb full payload mismatch')
    conn.execute('INSERT INTO kb_sources VALUES(?,?,?,?,?,?,?,?)',(rid,messages._hash([row[k] for k in BOUND]),full_json,evidence,source.evidence_ref,source.where_key,'',''))


def validate(conn,row,binding,cache):
    if not binding or binding[0] is None or messages._hash([row[k] for k in BOUND]) != binding[1] or not projection_matches(row,binding[2]): return None
    if binding[3] not in cache: cache[binding[3]]=verified_source(conn,binding[3])
    source=cache[binding[3]]
    return source if source.kind=='session' and row['where_key']==source.where_key and (source.evidence_ref,source.where_key)==(binding[4],binding[5]) else None


def review_group(conn, kb_id, *, approved, review_ref):
    transaction(conn)
    if not schema_present(conn): raise RuntimeError('explicit kb install required')
    if approved is False:
        conn.execute("UPDATE kb_sources SET review_ref='',review_version='' WHERE kb_id=?",(kb_id,));return False
    raw=conn.execute('SELECT * FROM kb WHERE id=?',(kb_id,)).fetchone()
    binding=conn.execute('SELECT * FROM kb_sources WHERE kb_id=?',(kb_id,)).fetchone()
    source=validate(conn,dict(zip(FIELDS,raw)),binding,{}) if raw else None
    review=privacy.trusted_group_review(content=review_text(binding[2]) if source is not None else None,source=source,approved=approved,review_ref=review_ref)
    if review is None:return False
    conn.execute('UPDATE kb_sources SET review_ref=?,review_version=? WHERE kb_id=?',(review.review_ref,review.policy_version,kb_id));return True


def read_page(conn, *, where_key, before_id=None, scan_limit=100):
    """Bounded same-domain page before ranking; not exhaustive search."""
    transaction(conn)
    if type(scan_limit) is not int or not 1<=scan_limit<=200:raise ValueError('invalid kb scan limit')
    if before_id is not None and (type(before_id) is not int or before_id<=0):raise ValueError('invalid kb cursor')
    if not active(conn):raise RuntimeError('kb safe readers not active')
    target=privacy.trusted_target(where_key)
    if target is None:return [],None
    cur=conn.execute('SELECT '+','.join('k.'+k for k in FIELDS)+',s.* FROM kb k JOIN kb_sources s ON s.kb_id=k.id WHERE s.where_key=? AND (? IS NULL OR k.id<?) ORDER BY k.id DESC LIMIT ?', (where_key,before_id,before_id,scan_limit))
    out,cursor,cache=[],None,{}
    for raw in cur.fetchall():
        row=dict(zip(FIELDS,raw[:9]));binding=raw[9:];cursor=row['id']
        source=validate(conn,row,binding,cache)
        if source is None:continue
        text=review_text(binding[2]);review=privacy.GroupReview(text,source,binding[6],binding[7]) if binding[6] else None
        if privacy.is_visible(text,source=source,target=target,group_review=review):out.append(row)
    return out,cursor
