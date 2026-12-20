"""Rebuildable knowledge vectors; text remains exclusively in knowledge_files.

Safe processing deliberately waits for an explicit knowledge-source authority.
Neither memory IDs nor query grants can authorize knowledge indexing.
"""
from __future__ import annotations

import math
import sqlite3
import threading
from contextlib import closing
from typing import Any, Sequence

from . import embedding
from .paths import get_paths

_LOCK = threading.RLock()
_LAST_ERROR = ""


def _legacy() -> bool:
    global _LAST_ERROR
    with embedding.db.ro() as conn:
        if embedding.permissions.safe(conn):
            _LAST_ERROR = "ProcessingDenied"
            return False
    return True


def _chunks() -> dict[str, dict[str, Any]]:
    from . import knowledge_files
    if not knowledge_files.sync()["complete"]:
        raise OSError("incomplete knowledge sync")
    return {c["id"]: c for c in knowledge_files._chunks()}


def _eligible_chunks() -> dict[str, dict[str, Any]]:
    """先排除私密片段再截批；写回和查询也重读，以便旧缓存随处理范围收紧而失效。"""
    return {key: c for key, c in _chunks().items()
            if not embedding.private_text(c["content"])
            and not embedding.private_text(c.get("heading", ""))}


def _valid(vec, dim=None) -> bool:
    return bool(vec) and (dim is None or len(vec) == dim) and all(math.isfinite(x) for x in vec)


def _cache(current, model):
    """Prune deleted/changed/old-space rows; never store business text."""
    path = get_paths().data_dir / "knowledge-vectors.sqlite3"
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("CREATE TABLE IF NOT EXISTS vectors (id TEXT PRIMARY KEY, content_hash TEXT NOT NULL, model TEXT NOT NULL, dim INTEGER NOT NULL, vector BLOB NOT NULL)")
        rows = {}
        for rid, digest, identity, dim, blob in conn.execute("SELECT * FROM vectors").fetchall():
            chunk = current.get(rid)
            try:
                vec = embedding._unpack(blob)
                valid = len(blob) == dim * 4 and _valid(vec, dim)
            except (ValueError, TypeError, OverflowError):
                valid = False
            if chunk is None or chunk["content_hash"] != digest or identity != model or not valid:
                conn.execute("DELETE FROM vectors WHERE id=?", (rid,))
            else:
                rows[rid] = vec
    return rows


def ensure_indexed(*, batch: int = 0) -> int:
    """Sync files, index one batch, then recheck live hashes before publishing."""
    global _LAST_ERROR
    if type(batch) is not int or batch < 0:
        raise ValueError("knowledge embedding batch must be a non-negative integer")
    try:
        cfg = embedding._config_snapshot()
        model = embedding._cache_identity(cfg)
        with _LOCK:
            current = _eligible_chunks()
            cached = _cache(current, model)
            if not _legacy() or not embedding._enabled(cfg):
                return 0
            want = batch or max(1, int(cfg.get("embedding_batch", 32)))
            picked = [c for rid, c in current.items() if rid not in cached][:want]
        if not picked:
            _LAST_ERROR = ""
            return 0
        vectors = embedding._embed([c["content"] for c in picked], cfg, purpose="index")
        if len(vectors) != len(picked) or any(not _valid(v) for v in vectors):
            raise embedding.EmbeddingError("invalid embedding batch")
        packed = [embedding._pack(v) for v in vectors]
        if any(not _valid(embedding._unpack(blob)) for blob in packed):
            raise embedding.EmbeddingError("invalid packed embedding")
        with _LOCK:
            current = _eligible_chunks()
            if not _legacy() or embedding._cache_identity(embedding._config_snapshot()) != model:
                return 0
            cached = _cache(current, model)
            if len({len(v) for v in [*cached.values(), *vectors]}) > 1:
                raise embedding.EmbeddingError("embedding dimension changed within one identity")
            written = 0
            with closing(sqlite3.connect(get_paths().data_dir / "knowledge-vectors.sqlite3")) as conn, conn:
                for c, vec, blob in zip(picked, vectors, packed):
                    live = current.get(c["id"])
                    if live is None or live["content_hash"] != c["content_hash"]:
                        continue
                    conn.execute("INSERT OR REPLACE INTO vectors VALUES (?,?,?,?,?)",
                                 (c["id"], c["content_hash"], model, len(vec), blob))
                    written += 1
        _LAST_ERROR = ""
        return written
    except Exception as exc:
        _LAST_ERROR = type(exc).__name__
        return 0


def semantic_scores(query: str, candidates: Sequence[dict[str, Any]], *, where_key: str = "") -> dict[str, float]:
    """Only query embedding runs here; changed or stale candidates receive no score."""
    global _LAST_ERROR
    try:
        cfg = embedding._config_snapshot()
        if not query or not candidates or not embedding._enabled(cfg) or not _legacy():
            return {}
        model = embedding._cache_identity(cfg)
        with _LOCK:
            current = _eligible_chunks()
            cached = _cache(current, model)
            eligible = {c["id"]: c["content_hash"] for c in candidates
                        if c["id"] in cached and c["content_hash"] == current[c["id"]]["content_hash"]}
        if not eligible:
            return {}
        qv = embedding._embed([query], cfg, purpose="query", where_key=where_key)[0]
        if not _valid(qv):
            raise embedding.EmbeddingError("invalid query embedding")
        with _LOCK:
            current = _eligible_chunks()
            if not _legacy() or embedding._cache_identity(embedding._config_snapshot()) != model:
                return {}
            cached = _cache(current, model)
            scores = {}
            for rid, digest in eligible.items():
                if rid not in cached or current[rid]["content_hash"] != digest or len(cached[rid]) != len(qv):
                    continue
                sim = embedding._cosine(qv, cached[rid])
                if math.isfinite(sim) and sim >= float(cfg.get("embedding_min_sim", 0.45)):
                    scores[rid] = round(sim, 4)
        _LAST_ERROR = ""
        return scores
    except Exception as exc:
        _LAST_ERROR = type(exc).__name__
        return {}


def status() -> dict[str, Any]:
    """Counts and error type only: no source text, credentials or response bodies."""
    try:
        with _LOCK:
            current = _eligible_chunks()
            cached = _cache(current, embedding._cache_identity(embedding._config_snapshot()))
            legacy = _legacy()
        indexed = len(cached) if legacy else 0
        return {"pending": len(current) - indexed, "indexed": indexed, "error": _LAST_ERROR,
                "state": "legacy" if legacy else "pending_authorization"}
    except Exception as exc:
        return {"pending": 0, "indexed": 0, "error": type(exc).__name__, "state": "error"}
