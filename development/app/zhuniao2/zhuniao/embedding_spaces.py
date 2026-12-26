"""Opt-in vector storage. install_schema(conn) is an explicit, offline migration.

Never called by startup/index/query. Back up the database and stop writers before
installing; retain mem_vec for old-code rollback. No endpoints or keys persisted.
Opt-in also permits querying the prior runtime provider during build/failure;
external-processing authorization is a separate deployment decision. After restart,
unavailable prior credentials mean keyword fallback until an authorized rebuild.
Retained spaces are not automatically pruned; historical cleanup needs authorization.
"""
from __future__ import annotations

import sqlite3


def install_schema(conn: sqlite3.Connection) -> None:
    """Add v1 tables atomically; repeatable, no legacy-vector relabelling/deletion."""
    if conn.in_transaction:
        raise ValueError("embedding schema installation requires an idle connection")
    conn.execute("BEGIN IMMEDIATE")
    try:
        if installed(conn):
            conn.execute("COMMIT")
            return
        conn.execute("""CREATE TABLE IF NOT EXISTS mem_vec_spaces (
            kind TEXT NOT NULL, rid INTEGER NOT NULL, model TEXT NOT NULL,
            text_hash TEXT NOT NULL, dim INTEGER NOT NULL, vector BLOB NOT NULL,
            ts_ms INTEGER NOT NULL, PRIMARY KEY(kind,rid,model))""")
        conn.execute("""CREATE TABLE IF NOT EXISTS mem_vec_active (
            kind TEXT PRIMARY KEY, active TEXT NOT NULL, building TEXT NOT NULL,
            previous TEXT NOT NULL DEFAULT '')""")
        # Preserve only already-versioned identities, never guess a bare model's endpoint.
        conn.execute("""INSERT OR IGNORE INTO mem_vec_spaces
            SELECT kind,rid,model,text_hash,dim,vector,ts_ms FROM mem_vec
            WHERE model LIKE 'embedding-v1:%'""")
        conn.execute("""CREATE TRIGGER IF NOT EXISTS mem_vec_spaces_delete
            AFTER DELETE ON memories BEGIN
            DELETE FROM mem_vec_spaces WHERE kind='memories' AND rid=OLD.id; END""")
        conn.execute("""CREATE TRIGGER IF NOT EXISTS mem_vec_spaces_edit
            AFTER UPDATE OF content ON memories WHEN OLD.content IS NOT NEW.content BEGIN
            DELETE FROM mem_vec_spaces WHERE kind='memories' AND rid=OLD.id; END""")
        # REPLACE does not fire DELETE triggers with recursive_triggers off (restore uses REPLACE).
        conn.execute("""CREATE TRIGGER IF NOT EXISTS mem_vec_spaces_replace
            BEFORE INSERT ON memories BEGIN
            DELETE FROM mem_vec_spaces WHERE kind='memories' AND rid IN
            (SELECT id FROM memories WHERE id=NEW.id OR dedup=NEW.dedup); END""")
        models = conn.execute("SELECT DISTINCT model FROM mem_vec_spaces WHERE kind='memories'").fetchall()
        if len(models) == 1:
            conn.execute("INSERT OR IGNORE INTO mem_vec_active(kind,active,building) VALUES ('memories',?,'')", (models[0][0],))
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def installed(conn: sqlite3.Connection) -> bool:
    count = conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table' "
                         "AND name IN ('mem_vec_spaces','mem_vec_active')").fetchone()[0]
    if not count:
        return False
    columns = {
        'mem_vec_spaces': ['kind','rid','model','text_hash','dim','vector','ts_ms'],
        'mem_vec_active': ['kind','active','building','previous'],
    }
    triggers = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
    if (count != 2 or any([r[1] for r in conn.execute(f'PRAGMA table_info({table})')] != names
                         for table, names in columns.items())
            or not {'mem_vec_spaces_delete','mem_vec_spaces_edit','mem_vec_spaces_replace'} <= triggers
            or [r[5] for r in conn.execute('PRAGMA table_info(mem_vec_spaces)')] != [1,2,3,0,0,0,0]
            or [r[5] for r in conn.execute('PRAGMA table_info(mem_vec_active)')] != [1,0,0,0]):
        raise ValueError('incompatible or partial embedding spaces schema')
    return True


def complete(conn: sqlite3.Connection, model: str, since: int, text_hash, *, eligible) -> bool:
    """Check every eligible memory in the caller's publication transaction."""
    # ponytail: O(n) verification under write lock; a source revision ledger if scale demands it.
    rows = conn.execute(
        "SELECT m.id,m.content,v.text_hash FROM memories m LEFT JOIN mem_vec_spaces v "
        "ON v.kind='memories' AND v.rid=m.id AND v.model=? "
        "AND v.dim>0 AND length(v.vector)=v.dim*4 "
        "WHERE m.kind='长期' OR (m.kind='短期' AND m.ts_ms>=?)", (model, since))
    return all(digest == text_hash(content) or not eligible(rid, content)
               for rid, content, digest in rows)
