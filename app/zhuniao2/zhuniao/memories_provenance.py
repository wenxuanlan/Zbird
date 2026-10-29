"""Opt-in memories-only provenance. No automatic DDL, activation or review.

Trusted Python/SQLite-owner contract, not hostile-writer protection. Independent
from impression activation. Only statistics are unbound. LONG learning and exact incoming SHORT receipts.
"""
import json
from . import message_provenance as messages, memory_privacy as privacy
from .impression_provenance import verified_source
from .textutil import truncate

FIELDS = ('id','ts_ms','kind','where_key','subject','content','importance','source','expires_ms','tags','extra','use_count','last_used_ms','dedup')
BOUND = tuple(k for k in FIELDS if k not in ('use_count','last_used_ms'))
SCHEMA = {
 'memories_sources': '''CREATE TABLE memories_sources (memories_id INTEGER PRIMARY KEY,
 row_hash TEXT NOT NULL, full_json TEXT NOT NULL, evidence_json TEXT NOT NULL,
 source_ref TEXT NOT NULL, where_key TEXT NOT NULL, review_ref TEXT NOT NULL DEFAULT '',
 review_version TEXT NOT NULL DEFAULT '')''',
 'memories_privacy_state': '''CREATE TABLE memories_privacy_state (
 singleton INTEGER PRIMARY KEY CHECK(singleton=1), active INTEGER NOT NULL CHECK(active IN (0,1)))''',
}
TRIGGERS = {
 'memories_sources_update': 'CREATE TRIGGER memories_sources_update AFTER UPDATE ON memories WHEN ' +
 ' OR '.join('OLD.'+k+' IS NOT NEW.'+k for k in BOUND) +
 ' BEGIN DELETE FROM memories_sources WHERE memories_id=OLD.id; END',
 'memories_sources_delete': 'CREATE TRIGGER memories_sources_delete AFTER DELETE ON memories BEGIN DELETE FROM memories_sources WHERE memories_id=OLD.id; END',
}

def transaction(conn):
    if not conn.in_transaction:
        raise RuntimeError('memories provenance requires caller transaction')


def schema_present(conn):
    found = dict(conn.execute("SELECT name,sql FROM main.sqlite_schema WHERE name IN ('memories_sources','memories_privacy_state')"))
    temp = conn.execute("SELECT 1 FROM sqlite_temp_schema WHERE name IN ('memories','memories_sources','memories_privacy_state') OR tbl_name IN ('memories','memories_sources','memories_privacy_state')").fetchone()
    if temp:
        raise RuntimeError('temporary memories objects unsupported')
    if not found:
        if conn.execute("SELECT 1 FROM main.sqlite_schema WHERE name LIKE 'memories_sources_%'").fetchone():
            raise RuntimeError('orphan memories provenance objects')
        return False
    if set(found) != set(SCHEMA) or any(messages._sql(found[k] or '') != messages._sql(v) for k,v in SCHEMA.items()):
        raise RuntimeError('invalid memories provenance schema')
    if any(r[1] not in ('main','temp') for r in conn.execute('PRAGMA database_list')):
        raise RuntimeError('attached databases unsupported')
    info = list(conn.execute('PRAGMA main.table_xinfo(memories)'))
    if tuple(r[1] for r in info) != FIELDS or any(r[6] for r in info):
        raise RuntimeError('unsupported memories columns')
    if info[0][2].upper() != 'INTEGER' or info[0][5] != 1 or info[-1][4] is not None or not info[-1][3]:
        raise RuntimeError('unsupported memories keys/default')
    unique = [r for r in conn.execute('PRAGMA main.index_list(memories)') if r[2]]
    if len(unique) != 1 or unique[0][4]:
        raise RuntimeError('unsupported memories uniqueness')
    index = unique[0][1].replace('"','""')
    if tuple(r[2] for r in conn.execute('PRAGMA main.index_info("'+index+'")')) != ('dedup',) or any(r[4].upper() != 'BINARY' for r in conn.execute('PRAGMA main.index_xinfo("'+index+'")') if r[5]):
        raise RuntimeError('unsupported memories dedup')
    triggers = dict(conn.execute("SELECT name,sql FROM main.sqlite_schema WHERE type='trigger' AND tbl_name='memories'"))
    expected = dict(TRIGGERS)
    from . import embedding_spaces
    if embedding_spaces.installed(conn):
        expected.update({
            'mem_vec_spaces_delete': "CREATE TRIGGER mem_vec_spaces_delete AFTER DELETE ON memories BEGIN DELETE FROM mem_vec_spaces WHERE kind='memories' AND rid=OLD.id; END",
            'mem_vec_spaces_edit': "CREATE TRIGGER mem_vec_spaces_edit AFTER UPDATE OF content ON memories WHEN OLD.content IS NOT NEW.content BEGIN DELETE FROM mem_vec_spaces WHERE kind='memories' AND rid=OLD.id; END",
            'mem_vec_spaces_replace': "CREATE TRIGGER mem_vec_spaces_replace BEFORE INSERT ON memories BEGIN DELETE FROM mem_vec_spaces WHERE kind='memories' AND rid IN (SELECT id FROM memories WHERE id=NEW.id OR dedup=NEW.dedup); END",
        })
    if set(triggers) != set(expected) or any(messages._sql(triggers[k]) != messages._sql(v) for k,v in expected.items()):
        raise RuntimeError('unsupported memories triggers')
    if conn.execute("SELECT 1 FROM main.sqlite_schema WHERE type='trigger' AND tbl_name IN ('memories_sources','memories_privacy_state')").fetchone():
        raise RuntimeError('unsupported memories authority triggers')
    return True


def install_schema(conn):
    transaction(conn)
    if schema_present(conn): return
    for sql in (*SCHEMA.values(), *TRIGGERS.values()): conn.execute(sql)
    conn.execute('INSERT INTO memories_privacy_state VALUES(1,0)')
    schema_present(conn)


def active(conn):
    if not schema_present(conn): return False
    row = conn.execute('SELECT active FROM memories_privacy_state WHERE singleton=1').fetchone()
    if row is None or row[0] not in (0,1): raise RuntimeError('invalid memories activation')
    return row[0] == 1


def activate_safe_readers(conn):
    """Explicit opt-in hides unknown history. Drain old readers first; no automatic activation."""
    transaction(conn)
    if not schema_present(conn): raise RuntimeError('explicit memories install required')
    conn.execute('UPDATE memories_privacy_state SET active=1 WHERE singleton=1')
    if not active(conn): raise RuntimeError('missing memories activation')


def full_payload(content, subject, source, tags, extra, study_subject=None, incoming=None):
    value=dict(content=content,subject=subject,source=source,tags=list(tags),extra=extra,study_subject=study_subject)
    if incoming is not None:value['incoming']=list(incoming)
    return json.dumps(value,ensure_ascii=False,sort_keys=True,allow_nan=False)


def projection_matches(row, encoded):
    from .memory import clean_line
    try:
        v=json.loads(encoded)
        if set(v)-{'incoming'}!={'content','subject','source','tags','extra','study_subject'}:return False
        if row['kind']=='短期':
            q=v.get('incoming')
            if not isinstance(q,list) or len(q)!=8 or v['content']!=q[2] or row['where_key']!=q[0] or row['ts_ms']!=q[6]:return False
            if v['subject']!='' or v['source']!='聊过' or v['tags']!=['聊过'] or v['extra']!={} or v['study_subject'] is not None or row['importance']!=2 or row['expires_ms'] is not None:return False
        elif row['kind']!='长期' or 'incoming' in v:return False
        if any(type(v[k]) is not str for k in ('content','subject','source')):return False
        if type(v['tags']) is not list or any(type(t) is not str for t in v['tags']) or type(v['extra']) is not dict:return False
        if v['study_subject'] is not None and (type(v['study_subject']) is not str or v['subject']!=v['study_subject'].strip()[:40]):return False
        return (row['content']==truncate(clean_line(v['content']),1200,'') and
                row['subject']==v['subject'] and row['source']==v['source'] and
                json.loads(row['tags'])==v['tags'] and json.loads(row['extra'])==v['extra'])
    except (TypeError,ValueError,RecursionError):return False


def review_text(encoded):
    # Visit decoded keys AND values, never JSON escape spelling.
    def visit(v):
        if isinstance(v,dict):
            for k,x in v.items():yield str(k);yield from visit(x)
        elif isinstance(v,list):
            for x in v:yield from visit(x)
        elif v is not None:yield str(v)
    value=json.loads(encoded)
    incoming=value.pop('incoming',None)
    # Credential timestamps/transport ids are not rendered memory metadata.
    # Full original text is already content; also review the original display name.
    if incoming is not None:value['incoming_name']=incoming[3]
    return '\n'.join(visit(value))


def incoming_matches(conn,row,full,evidence):
    if row['kind']!='短期':return True
    try:
        q=json.loads(full)['incoming']; inputs=json.loads(evidence)['messages']
        if len(inputs)!=1:return False
        m=inputs[0]
        receipt=messages.verified_receipt(conn,m['id'],row['where_key'])
        saved=conn.execute('SELECT payload_hash FROM message_receipts WHERE message_id=?',(m['id'],)).fetchone()
        return bool(receipt and saved and saved[0]==messages._hash(q) and m['text']==truncate(q[2],4000,'') and not m['is_bot'])
    except (KeyError,TypeError,ValueError):return False


def persist(conn, rid, full_json, evidence):
    transaction(conn)
    source=verified_source(conn,evidence)
    if source.kind != 'session': return
    raw=conn.execute('SELECT * FROM memories WHERE id=?',(rid,)).fetchone()
    row=dict(zip(FIELDS,raw)) if raw else {}
    if not row or source.where_key!=row['where_key'] or not projection_matches(row,full_json): raise ValueError('memories full payload mismatch')
    if not incoming_matches(conn,row,full_json,evidence):return
    conn.execute('INSERT INTO memories_sources VALUES(?,?,?,?,?,?,?,?)',(rid,messages._hash([row[k] for k in BOUND]),full_json,evidence,source.evidence_ref,source.where_key,'',''))


def validate(conn,row,binding,cache):
    if not binding or binding[0] is None or messages._hash([row[k] for k in BOUND]) != binding[1] or not projection_matches(row,binding[2]): return None
    if not incoming_matches(conn,row,binding[2],binding[3]):return None
    if binding[3] not in cache:
        cache.clear() # only the last evidence: bounded retained large strings
        cache[binding[3]]=verified_source(conn,binding[3])
    source=cache[binding[3]]
    return source if source.kind=='session' and row['where_key']==source.where_key and (source.evidence_ref,source.where_key)==(binding[4],binding[5]) else None


def review_group(conn, memories_id, *, approved, review_ref):
    transaction(conn)
    if not schema_present(conn): raise RuntimeError('explicit memories install required')
    if approved is False:
        conn.execute("UPDATE memories_sources SET review_ref='',review_version='' WHERE memories_id=?",(memories_id,));return False
    raw=conn.execute('SELECT * FROM memories WHERE id=?',(memories_id,)).fetchone()
    binding=conn.execute('SELECT * FROM memories_sources WHERE memories_id=?',(memories_id,)).fetchone()
    source=validate(conn,dict(zip(FIELDS,raw)),binding,{}) if raw else None
    review=privacy.trusted_group_review(content=review_text(binding[2]) if source is not None else None,source=source,approved=approved,review_ref=review_ref)
    if review is None:return False
    conn.execute('UPDATE memories_sources SET review_ref=?,review_version=? WHERE memories_id=?',(review.review_ref,review.policy_version,memories_id));return True


def revoke_replace_conflicts(conn,incoming):
    if not schema_present(conn):return
    transaction(conn)
    row={k.lower():v for k,v in incoming.items()}
    conn.execute('DELETE FROM memories_sources WHERE memories_id IN (SELECT id FROM memories WHERE id=? OR dedup COLLATE BINARY=?)',(row.get('id'),row.get('dedup')))


def visible_rows(conn, *, where_key, cache=None):
    """All authorized LONG in one caller snapshot, fixed 100-row SQL pages.

    No total candidate cap: preserves LONG recall contract, total cost grows with
    history. Cache retains only one evidence; no unbounded IN parameter list.
    """
    transaction(conn)
    if not active(conn):raise RuntimeError('memories safe readers not active')
    target=privacy.trusted_target(where_key)
    if target is None:return
    cache={} if cache is None else cache
    before=None
    while True:
        raw_rows=conn.execute('SELECT '+','.join('m.'+k for k in FIELDS)+',s.* FROM memories m JOIN memories_sources s ON s.memories_id=m.id WHERE m.kind=? AND m.where_key=? AND s.where_key=? AND (? IS NULL OR m.id<?) ORDER BY m.id DESC LIMIT 100', ('长期',where_key,where_key,before,before)).fetchall()
        if not raw_rows:return
        for raw in raw_rows:
            row=dict(zip(FIELDS,raw[:14]));binding=raw[14:];before=row['id']
            source=validate(conn,row,binding,cache)
            if source is None:continue
            full=review_text(binding[2])
            review=privacy.GroupReview(full,source,binding[6],binding[7]) if binding[6] else None
            if privacy.is_visible(full,source=source,target=target,group_review=review):yield row


def visible_shorts(conn, *, where_key, since_ms, scan_limit=600):
    """Original short candidate window before authorization; never refill unknowns."""
    transaction(conn)
    if not active(conn):raise RuntimeError('memories safe readers not active')
    target=privacy.trusted_target(where_key)
    if target is None:return []
    limit=max(0,min(600,int(scan_limit)))
    raw_rows=conn.execute('SELECT '+','.join('m.'+k for k in FIELDS)+',s.* FROM memories m LEFT JOIN memories_sources s ON s.memories_id=m.id WHERE m.kind=? AND m.where_key=? AND m.ts_ms>=? ORDER BY m.ts_ms DESC,m.id DESC LIMIT ?',('短期',where_key,since_ms,limit)).fetchall()
    out=[];cache={}
    for raw in raw_rows:
        row=dict(zip(FIELDS,raw[:14]));binding=raw[14:]
        source=validate(conn,row,binding,cache)
        if source is None:continue
        full=review_text(binding[2]);review=privacy.GroupReview(full,source,binding[6],binding[7]) if binding[6] else None
        if privacy.is_visible(full,source=source,target=target,group_review=review):out.append(row)
    return out
