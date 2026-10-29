"""Explicit opt-in knowledge/experience provenance; trusted SQLite/Python owner.

No startup installation, historical backfill, or owner-as-public permission.
"""
import json
from . import message_provenance as messages, memory_privacy as privacy
from .impression_provenance import verified_source

TABLES = {'knowledge': ('hits',), 'experiences': ()}
FIELDS = {'knowledge': ('id','ts_ms','question','answer','where_key','taught_by','hits','dedup'),
          'experiences': ('id','ts_ms','kind','title','body','evidence','status','tags','dedup')}
SCHEMA = {
 'learning_sources': '''CREATE TABLE learning_sources (kind TEXT NOT NULL, row_id INTEGER NOT NULL,
 row_hash TEXT NOT NULL, evidence TEXT NOT NULL, where_key TEXT NOT NULL,
 review_ref TEXT NOT NULL DEFAULT '', review_version TEXT NOT NULL DEFAULT '', PRIMARY KEY(kind,row_id))''',
 'learning_privacy_state': '''CREATE TABLE learning_privacy_state (singleton INTEGER PRIMARY KEY CHECK(singleton=1), active INTEGER NOT NULL CHECK(active IN (0,1)))''',
}
TRIGGERS = {}
for table, ignored in TABLES.items():
    name = table + '_learning_update'
    TRIGGERS[name] = f"CREATE TRIGGER {name} AFTER UPDATE ON {table} WHEN " + ' OR '.join('OLD.'+k+' IS NOT NEW.'+k for k in FIELDS[table] if k not in ignored) + f" BEGIN DELETE FROM learning_sources WHERE kind='{table}' AND row_id=OLD.id; END"
    name = table + '_learning_delete'
    TRIGGERS[name] = f"CREATE TRIGGER {name} AFTER DELETE ON {table} BEGIN DELETE FROM learning_sources WHERE kind='{table}' AND row_id=OLD.id; END"


def installed(conn):
    expected = {**SCHEMA, **TRIGGERS}
    names = (*SCHEMA, *TABLES)
    if conn.execute('SELECT 1 FROM sqlite_temp_schema WHERE name IN ('+','.join('?' for _ in names)+') OR tbl_name IN ('+','.join('?' for _ in names)+')', names+names).fetchone():
        raise RuntimeError('temporary learning objects unsupported')
    if any(r[1] not in ('main','temp') for r in conn.execute('PRAGMA database_list')):
        raise RuntimeError('attached databases unsupported')
    actual = dict(conn.execute('SELECT name,sql FROM sqlite_master WHERE name IN ('+','.join('?' for _ in expected)+')', tuple(expected)))
    if not actual: return False
    if set(actual) != set(expected) or any(messages._sql(actual[k]) != messages._sql(v) for k,v in expected.items()):
        raise RuntimeError('invalid learning provenance schema')
    return True


def install_schema(conn):
    if not conn.in_transaction: raise RuntimeError('explicit transaction required')
    if installed(conn): return
    for sql in (*SCHEMA.values(), *TRIGGERS.values()): conn.execute(sql)
    conn.execute('INSERT INTO learning_privacy_state VALUES(1,0)')


def active(conn):
    if not installed(conn): return False
    row = conn.execute('SELECT active FROM learning_privacy_state WHERE singleton=1').fetchone()
    if row is None or row[0] not in (0,1): raise RuntimeError('invalid learning privacy state')
    return row[0] == 1


def activate_safe_readers(conn):
    if not conn.in_transaction or not installed(conn): raise RuntimeError('explicit install/transaction required')
    conn.execute('UPDATE learning_privacy_state SET active=1 WHERE singleton=1')


def row(conn, kind, rid):
    if kind not in TABLES: raise ValueError('unsupported learning kind')
    cur = conn.execute('SELECT * FROM '+kind+' WHERE id=?', (rid,))
    found = cur.fetchone()
    return dict(zip((d[0] for d in cur.description), found)) if found else None


def fingerprint(kind, value):
    return messages._hash({k:v for k,v in value.items() if k not in TABLES[kind]})


def text(kind, value):
    keys = ('question','answer','taught_by') if kind == 'knowledge' else ('title','body','evidence','kind','status','tags')
    return '\n'.join(str(value[k]) for k in keys)


def revoke(conn, kind, rid):
    if installed(conn): conn.execute('DELETE FROM learning_sources WHERE kind=? AND row_id=?', (kind,rid))


def revoke_replace_conflicts(conn, kind, incoming):
    if not installed(conn): return
    if kind not in TABLES: raise ValueError('unsupported learning kind')
    lower = {k.lower():v for k,v in incoming.items()}
    for (rid,) in conn.execute('SELECT id FROM '+kind+' WHERE id=? OR dedup=?', (lower.get('id'),lower.get('dedup'))).fetchall():
        revoke(conn,kind,rid)


def persist(conn, kind, rid, evidence):
    """Caller supplies frozen real receipt evidence, never a model's where claim."""
    if not conn.in_transaction or not installed(conn): raise RuntimeError('explicit install/transaction required')
    revoke(conn,kind,rid)
    source = verified_source(conn,evidence)
    value = row(conn,kind,rid)
    if source.kind != 'session': return False
    if value is None or kind == 'knowledge' and value['where_key'] != source.where_key: raise ValueError('source domain mismatch')
    conn.execute('INSERT INTO learning_sources VALUES(?,?,?,?,?,?,?)', (kind,rid,fingerprint(kind,value),evidence,source.where_key,'',''))
    return True


def validate(conn, kind, value, binding):
    if not value or not binding or fingerprint(kind,value) != binding[2]: return None
    source = verified_source(conn,binding[3])
    return source if source.kind == 'session' and source.where_key == binding[4] else None


def review_group(conn, kind, rid, *, approved, review_ref):
    if not conn.in_transaction or not installed(conn): raise RuntimeError('explicit install/transaction required')
    value = row(conn,kind,rid)
    binding = conn.execute('SELECT * FROM learning_sources WHERE kind=? AND row_id=?',(kind,rid)).fetchone()
    source = validate(conn,kind,value,binding)
    review = privacy.trusted_group_review(content=text(kind,value) if value else None,source=source,approved=approved,review_ref=review_ref)
    conn.execute('UPDATE learning_sources SET review_ref=?,review_version=? WHERE kind=? AND row_id=?', (review.review_ref if review else '',review.policy_version if review else '',kind,rid))
    return review is not None


def visible(conn, kind, where_key):
    if kind not in TABLES: raise ValueError('unsupported learning kind')
    target = privacy.trusted_target(where_key)
    if target is None: return []
    out = []
    # ponytail: scan same-domain bindings before ranking; paginate if this grows large.
    for binding in conn.execute('SELECT * FROM learning_sources WHERE kind=? AND where_key=?',(kind,where_key)).fetchall():
        value = row(conn,kind,binding[1]); source = validate(conn,kind,value,binding)
        if source is None: continue
        full = text(kind,value)
        review = privacy.GroupReview(full,source,binding[5],binding[6]) if binding[5] else None
        if privacy.is_visible(full,source=source,target=target,group_review=review): out.append(value)
    return out
