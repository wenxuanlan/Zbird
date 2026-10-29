"""Opt-in corpus-only provenance. No automatic DDL, activation or review.

Trusted Python/SQLite-owner contract, not hostile-writer protection. Independent
from impression activation. Statistics do not change the authorized projection.
"""
import json
from . import message_provenance as messages, memory_privacy as privacy
from .impression_provenance import verified_source
from .textutil import norm_text, truncate

FIELDS = ('id','ts_ms','section','topic','content','source','weight','use_count','last_used_ms','tags','dedup')
BOUND = tuple(k for k in FIELDS if k not in ('use_count','last_used_ms'))
SCHEMA = {
 'corpus_sources': '''CREATE TABLE corpus_sources (corpus_id INTEGER PRIMARY KEY,
 row_hash TEXT NOT NULL, full_json TEXT NOT NULL, evidence_json TEXT NOT NULL,
 source_ref TEXT NOT NULL, where_key TEXT NOT NULL, review_ref TEXT NOT NULL DEFAULT '',
 review_version TEXT NOT NULL DEFAULT '')''',
 'corpus_privacy_state': '''CREATE TABLE corpus_privacy_state (
 singleton INTEGER PRIMARY KEY CHECK(singleton=1), active INTEGER NOT NULL CHECK(active IN (0,1)))''',
}
TRIGGERS = {
 'corpus_sources_update': 'CREATE TRIGGER corpus_sources_update AFTER UPDATE ON corpus WHEN ' +
 ' OR '.join('OLD.'+k+' IS NOT NEW.'+k for k in BOUND) +
 ' BEGIN DELETE FROM corpus_sources WHERE corpus_id=OLD.id; END',
 'corpus_sources_delete': 'CREATE TRIGGER corpus_sources_delete AFTER DELETE ON corpus BEGIN DELETE FROM corpus_sources WHERE corpus_id=OLD.id; END',
}

def transaction(conn):
    if not conn.in_transaction:
        raise RuntimeError('corpus provenance requires caller transaction')


def schema_present(conn):
    found = dict(conn.execute("SELECT name,sql FROM main.sqlite_schema WHERE name IN ('corpus_sources','corpus_privacy_state')"))
    temp = conn.execute("SELECT 1 FROM sqlite_temp_schema WHERE name IN ('corpus','corpus_sources','corpus_privacy_state') OR tbl_name IN ('corpus','corpus_sources','corpus_privacy_state')").fetchone()
    if temp:
        raise RuntimeError('temporary corpus objects unsupported')
    if not found:
        if conn.execute("SELECT 1 FROM main.sqlite_schema WHERE name LIKE 'corpus_sources_%'").fetchone():
            raise RuntimeError('orphan corpus provenance objects')
        return False
    if set(found) != set(SCHEMA) or any(messages._sql(found[k] or '') != messages._sql(v) for k,v in SCHEMA.items()):
        raise RuntimeError('invalid corpus provenance schema')
    if any(r[1] not in ('main','temp') for r in conn.execute('PRAGMA database_list')):
        raise RuntimeError('attached databases unsupported')
    info = list(conn.execute('PRAGMA main.table_xinfo(corpus)'))
    if tuple(r[1] for r in info) != FIELDS or any(r[6] for r in info):
        raise RuntimeError('unsupported corpus columns')
    if info[0][2].upper() != 'INTEGER' or info[0][5] != 1 or info[-1][4] is not None or not info[-1][3]:
        raise RuntimeError('unsupported corpus keys/default')
    unique = [r for r in conn.execute('PRAGMA main.index_list(corpus)') if r[2]]
    if len(unique) != 1 or unique[0][4]:
        raise RuntimeError('unsupported corpus uniqueness')
    index = unique[0][1].replace('"','""')
    if tuple(r[2] for r in conn.execute('PRAGMA main.index_info("'+index+'")')) != ('dedup',) or any(r[4].upper() != 'BINARY' for r in conn.execute('PRAGMA main.index_xinfo("'+index+'")') if r[5]):
        raise RuntimeError('unsupported corpus dedup')
    triggers = dict(conn.execute("SELECT name,sql FROM main.sqlite_schema WHERE type='trigger' AND tbl_name='corpus'"))
    if set(triggers) != set(TRIGGERS) or any(messages._sql(triggers[k]) != messages._sql(v) for k,v in TRIGGERS.items()):
        raise RuntimeError('unsupported corpus triggers')
    if conn.execute("SELECT 1 FROM main.sqlite_schema WHERE type='trigger' AND tbl_name IN ('corpus_sources','corpus_privacy_state')").fetchone():
        raise RuntimeError('unsupported corpus authority triggers')
    return True


def install_schema(conn):
    transaction(conn)
    if schema_present(conn): return
    for sql in (*SCHEMA.values(), *TRIGGERS.values()): conn.execute(sql)
    conn.execute('INSERT INTO corpus_privacy_state VALUES(1,0)')
    schema_present(conn)


def active(conn):
    if not schema_present(conn): return False
    row = conn.execute('SELECT active FROM corpus_privacy_state WHERE singleton=1').fetchone()
    if row is None or row[0] not in (0,1): raise RuntimeError('invalid corpus activation')
    return row[0] == 1


def activate_safe_readers(conn):
    """Explicit opt-in hides unknown corpus history; drain old readers first."""
    transaction(conn)
    if not schema_present(conn): raise RuntimeError('explicit corpus install required')
    conn.execute('UPDATE corpus_privacy_state SET active=1 WHERE singleton=1')
    if not active(conn): raise RuntimeError('missing corpus activation')


def full_payload(content, topic, source, tags, section):
    return json.dumps(dict(content=content,topic=topic,source=source,tags=list(tags),section=section),ensure_ascii=False,sort_keys=True,allow_nan=False)


def projection_matches(row, encoded):
    try:
        value=json.loads(encoded)
        if set(value) != {'content','topic','source','tags','section'}: return False
        if any(type(value[k]) is not str for k in ('content','topic','source','section')) or type(value['tags']) is not list or any(type(t) is not str for t in value['tags']): return False
        return (row['content']==norm_text(value['content']) and row['topic']==truncate(value['topic'],60,'') and
                row['source']==value['source'] and row['tags']==','.join(value['tags']) and row['section']==value['section'])
    except (TypeError,ValueError): return False


def review_text(encoded):
    """Raw characters, never escaped JSON: include all displayable fields."""
    value = json.loads(encoded)
    return '\n'.join([value['section'], value['topic'], value['content'], value['source'], *value['tags']])


def persist(conn, rid, full_json, evidence):
    transaction(conn)
    source=verified_source(conn,evidence)
    if source.kind != 'session': return
    raw=conn.execute('SELECT * FROM corpus WHERE id=?',(rid,)).fetchone()
    row=dict(zip(FIELDS,raw)) if raw else {}
    if not row or not projection_matches(row,full_json): raise ValueError('corpus full payload mismatch')
    conn.execute('INSERT INTO corpus_sources VALUES(?,?,?,?,?,?,?,?)',(rid,messages._hash([row[k] for k in BOUND]),full_json,evidence,source.evidence_ref,source.where_key,'',''))


def validate(conn,row,binding,cache):
    if not binding or binding[0] is None or messages._hash([row[k] for k in BOUND]) != binding[1] or not projection_matches(row,binding[2]): return None
    if binding[3] not in cache: cache[binding[3]]=verified_source(conn,binding[3])
    source=cache[binding[3]]
    return source if source.kind=='session' and (source.evidence_ref,source.where_key)==(binding[4],binding[5]) else None


def review_group(conn, corpus_id, *, approved, review_ref):
    transaction(conn)
    if not schema_present(conn): raise RuntimeError('explicit corpus install required')
    if approved is False:
        conn.execute("UPDATE corpus_sources SET review_ref='',review_version='' WHERE corpus_id=?",(corpus_id,));return False
    raw=conn.execute('SELECT * FROM corpus WHERE id=?',(corpus_id,)).fetchone()
    binding=conn.execute('SELECT * FROM corpus_sources WHERE corpus_id=?',(corpus_id,)).fetchone()
    source=validate(conn,dict(zip(FIELDS,raw)),binding,{}) if raw else None
    review=privacy.trusted_group_review(content=review_text(binding[2]) if source is not None else None,source=source,approved=approved,review_ref=review_ref)
    if review is None:return False
    conn.execute('UPDATE corpus_sources SET review_ref=?,review_version=? WHERE corpus_id=?',(review.review_ref,review.policy_version,corpus_id));return True


def revoke_replace_conflicts(conn,incoming):
    if not schema_present(conn):return
    transaction(conn)
    row={k.lower():v for k,v in incoming.items()}
    conn.execute('DELETE FROM corpus_sources WHERE corpus_id IN (SELECT id FROM corpus WHERE id=? OR dedup COLLATE BINARY=?)',(row.get('id'),row.get('dedup')))


def read_page(conn, *, where_key, query='', section='', before_id=None, scan_limit=100):
    """At most 200 candidates, each <=1000 source messages; caller snapshot.

    Returns visible candidates and continuation id. Ranking/limit happens AFTER
    this filter; does not promise all matches in one bounded search.
    """
    transaction(conn)
    if type(scan_limit) is not int or not 1<=scan_limit<=200:raise ValueError('invalid corpus scan limit')
    if before_id is not None and (type(before_id) is not int or before_id<=0):raise ValueError('invalid corpus cursor')
    if not active(conn):raise RuntimeError('corpus safe readers not active')
    target=privacy.trusted_target(where_key)
    if target is None:return [],None
    from .textutil import extract_keywords
    kws=extract_keywords(query,limit=6) or [truncate(query,12,'')]
    clause=' OR '.join('(c.content LIKE ? OR c.topic LIKE ?)' for _ in kws)
    args=[where_key,section,section,before_id,before_id]
    for kw in kws:args.extend(['%'+kw+'%']*2)
    cur=conn.execute('SELECT '+','.join('c.'+k for k in FIELDS)+',s.* FROM corpus c JOIN corpus_sources s ON s.corpus_id=c.id WHERE s.where_key=? AND (?=\'\' OR c.section=?) AND (? IS NULL OR c.id<?) AND ('+clause+') ORDER BY c.id DESC LIMIT ?',(*args,scan_limit))
    out,cursor,cache=[],None,{}
    for raw in cur.fetchall():
        row=dict(zip(FIELDS,raw[:11]));binding=raw[11:];cursor=row['id']
        source=validate(conn,row,binding,cache)
        if source is None:continue
        full_text=review_text(binding[2])
        review=privacy.GroupReview(full_text,source,binding[6],binding[7]) if binding[6] else None
        if privacy.is_visible(full_text,source=source,target=target,group_review=review):out.append(row)
    return out,cursor
