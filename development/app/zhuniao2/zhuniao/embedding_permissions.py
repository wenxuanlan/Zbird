"""Explicit trusted-admin processing grants; no startup DDL or history approval.

Same trusted Python/SQLite-owner boundary as provenance. Not a hostile-writer
sandbox. A grant is NOT content visibility or group publication permission.
"""
from . import memory_privacy as privacy, message_provenance as messages

SCHEMA = {
    'embedding_processing_state': '''CREATE TABLE embedding_processing_state (singleton INTEGER PRIMARY KEY CHECK(singleton=1), active INTEGER NOT NULL CHECK(active IN (0,1)))''',
    'embedding_processing_grants': '''CREATE TABLE embedding_processing_grants (provider TEXT NOT NULL, endpoint TEXT NOT NULL, model TEXT NOT NULL, purpose TEXT NOT NULL CHECK(purpose IN ('query','index')), where_key TEXT NOT NULL, PRIMARY KEY(provider,endpoint,model,purpose,where_key))''',
}


def installed(conn):
    names = tuple(SCHEMA)
    found = dict(conn.execute('SELECT name,sql FROM main.sqlite_schema WHERE name IN (?,?)', names))
    if conn.execute('SELECT 1 FROM sqlite_temp_schema WHERE name IN (?,?) OR tbl_name IN (?,?)', names + names).fetchone():
        raise RuntimeError('temporary embedding permission objects unsupported')
    if not found:
        return False
    if set(found) != set(SCHEMA) or any(messages._sql(found[k] or '') != messages._sql(v) for k, v in SCHEMA.items()):
        raise RuntimeError('invalid embedding permission schema')
    if conn.execute("SELECT 1 FROM main.sqlite_schema WHERE type='trigger' AND tbl_name IN (?,?)", names).fetchone():
        raise RuntimeError('embedding permission triggers unsupported')
    return True


def install_schema(conn):
    if not conn.in_transaction:
        raise RuntimeError('embedding permissions require caller transaction')
    if installed(conn):
        return
    for sql in SCHEMA.values():
        conn.execute(sql)
    conn.execute('INSERT INTO embedding_processing_state VALUES(1,0)')


def active(conn):
    if not installed(conn):
        return False
    row = conn.execute('SELECT active FROM embedding_processing_state WHERE singleton=1').fetchone()
    if row is None or row[0] not in (0, 1):
        raise RuntimeError('invalid embedding processing activation')
    return row[0] == 1


def activate_safe_processing(conn):
    if not conn.in_transaction or not installed(conn):
        raise RuntimeError('explicit embedding permission install/transaction required')
    conn.execute('UPDATE embedding_processing_state SET active=1 WHERE singleton=1')
    if not active(conn):
        raise RuntimeError('missing embedding processing activation')


def safe(conn):
    from . import impression_provenance, corpus_provenance, diary_provenance, memories_provenance, kb_provenance, learning_provenance
    # Evaluate every chain: a malformed installed schema cannot hide behind another active chain.
    states = [active(conn)] + [module.active(conn) for module in (
        impression_provenance, corpus_provenance, diary_provenance,
        memories_provenance, kb_provenance, learning_provenance)]
    return any(states)


def _binding(provider, endpoint, model, purpose, where_key):
    if (provider not in ('cloudflare', 'openai') or purpose not in ('query', 'index')
            or not privacy._valid_where(where_key)
            or not all(type(v) is str and v.strip() == v and v for v in (endpoint, model))):
        raise ValueError('invalid embedding processing grant')
    return provider, endpoint, model, purpose, where_key


def grant(conn, *, provider, endpoint, model, purpose, where_key):
    binding = _binding(provider, endpoint, model, purpose, where_key)
    if not conn.in_transaction or not installed(conn):
        raise RuntimeError('explicit embedding permission install/transaction required')
    conn.execute('INSERT OR IGNORE INTO embedding_processing_grants VALUES(?,?,?,?,?)', binding)


def revoke(conn, *, provider, endpoint, model, purpose, where_key):
    binding = _binding(provider, endpoint, model, purpose, where_key)
    if not conn.in_transaction or not installed(conn):
        raise RuntimeError('explicit embedding permission install/transaction required')
    conn.execute('DELETE FROM embedding_processing_grants WHERE provider=? AND endpoint=? AND model=? AND purpose=? AND where_key=?', binding)


def allowed(conn, *, provider, endpoint, model, purpose, where_key):
    try:
        binding = _binding(provider, endpoint, model, purpose, where_key)
    except ValueError:
        return False
    return installed(conn) and conn.execute('SELECT 1 FROM embedding_processing_grants WHERE provider=? AND endpoint=? AND model=? AND purpose=? AND where_key=?', binding).fetchone() is not None


def index_source(conn, rid, content):
    from . import memories_provenance as provenance
    if not provenance.schema_present(conn):
        return ''
    raw = conn.execute('SELECT * FROM memories WHERE id=?', (rid,)).fetchone()
    row = dict(zip(provenance.FIELDS, raw)) if raw else {}
    binding = conn.execute('SELECT * FROM memories_sources WHERE memories_id=?', (rid,)).fetchone()
    source = provenance.validate(conn, row, binding, {}) if row and row['content'] == content else None
    return source.where_key if source is not None else ''
