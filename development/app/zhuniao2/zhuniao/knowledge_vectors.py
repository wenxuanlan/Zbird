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


def _path():
    return get_paths().data_dir / "knowledge-vectors.sqlite3"


def _legacy() -> bool:
    global _LAST_ERROR
    with embedding.db.ro() as conn:
        if embedding.permissions.safe(conn):
            _LAST_ERROR = "ProcessingDenied"
            return False
    return True


def _can_publish(model) -> bool:
    """开关和凭据不属于模型身份，回包后须按最新配置另行核验。"""
    live = embedding._config_snapshot()
    return embedding._enabled(live) and embedding._cache_identity(live) == model and _legacy()


def _chunks() -> dict[str, dict[str, Any]]:
    from . import knowledge_files
    if not knowledge_files.sync()["complete"]:
        raise OSError("incomplete knowledge sync")
    return {c["id"]: c for c in knowledge_files._chunks()}


def _valid(vec, dim=None) -> bool:
    return bool(vec) and (dim is None or len(vec) == dim) and all(math.isfinite(x) for x in vec)


def _records(conn, hashes, model):
    """盘点与维护共用判定；失效行只在维护缓存时清理。"""
    if [col[1] for col in conn.execute("PRAGMA table_info(vectors)") if col[5]] != ["id"]:
        raise sqlite3.DatabaseError("missing knowledge vector primary key")
    for rid, digest, identity, dim, blob in conn.execute(
            "SELECT id,content_hash,model,dim,vector FROM vectors"):
        vec = None
        if (identity == model and rid in hashes and hashes[rid] == digest
                and type(dim) is int and dim > 0 and isinstance(blob, bytes) and len(blob) == dim * 4):
            decoded = embedding._unpack(blob)
            if _valid(decoded, dim):
                vec = decoded
        yield rid, vec


def _cache(current, model):
    """Prune deleted/changed/old-space rows; never store business text."""
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("CREATE TABLE IF NOT EXISTS vectors (id TEXT PRIMARY KEY, content_hash TEXT NOT NULL, model TEXT NOT NULL, dim INTEGER NOT NULL, vector BLOB NOT NULL)")
        rows = {}
        stale = []
        hashes = {rid: chunk["content_hash"] for rid, chunk in current.items()}
        for rid, vec in _records(conn, hashes, model):
            if vec is None:
                stale.append((rid,))
            else:
                rows[rid] = vec
        if stale:
            conn.executemany("DELETE FROM vectors WHERE id=?", stale)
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
            current = _chunks()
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
            current = _chunks()
            if not _can_publish(model):
                return 0
            cached = _cache(current, model)
            if len({len(v) for v in [*cached.values(), *vectors]}) > 1:
                raise embedding.EmbeddingError("embedding dimension changed within one identity")
            written = 0
            with closing(sqlite3.connect(_path())) as conn, conn:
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
            current = _chunks()
            cached = _cache(current, model)
            eligible = {c["id"]: c["content_hash"] for c in candidates
                        if c["id"] in cached and c["content_hash"] == current[c["id"]]["content_hash"]}
        if not eligible:
            return {}
        qv = embedding._embed([query], cfg, purpose="query", where_key=where_key)[0]
        if not _valid(qv):
            raise embedding.EmbeddingError("invalid query embedding")
        with _LOCK:
            current = _chunks()
            if not _can_publish(model):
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


def _indexed_count(hashes, model):
    path = _path()
    try:
        path.stat()
    except FileNotFoundError:
        return 0
    indexed = 0
    dim = None
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        for _, vec in _records(conn, hashes, model):
            if vec is None:
                continue
            if dim is not None and dim != len(vec):
                raise ValueError("inconsistent knowledge vector dimensions")
            dim = len(vec)
            indexed += 1
    return indexed


def _inventory(cfg) -> dict[str, Any]:
    """只读盘点实际文件和当前模型的向量；授权与通道开关分开判断。"""
    from . import knowledge_files
    total = -1
    try:
        hashes = knowledge_files.chunk_hashes()
        total = len(hashes)
        with embedding.db.ro() as conn:
            conn.execute("BEGIN")
            restricted = embedding.permissions.safe(conn)
        if restricted:
            return dict(state="restricted", total=total, indexed=0, pending=0, excluded=0, blocked=total)
        indexed = _indexed_count(hashes, embedding._cache_identity(cfg))
        return dict(state="enabled", total=total, indexed=indexed, pending=total - indexed, excluded=0, blocked=0)
    except Exception as exc:
        # 错误时 -1 表示未知，不能把读不到当作待补为零。
        return dict(state="error", total=total, indexed=0, pending=-1, excluded=0, blocked=0,
                    error=type(exc).__name__)


def coverage(cfg) -> dict[str, Any]:
    """停用只改变显示状态，不把未授权的片段变为重开后可补的缺口。"""
    result = _inventory(cfg)
    if result["state"] != "error" and not embedding._enabled(cfg):
        result["state"] = "disabled"
    return result


def status() -> dict[str, Any]:
    """兼容原授权状态及计数口径，不同步文件、清理缓存或更新最近错误。"""
    try:
        result = _inventory(embedding._config_snapshot())
    except Exception as exc:
        return dict(state="error", pending=-1, indexed=0, error=type(exc).__name__)
    if result["state"] == "error":
        return dict(state="error", pending=result["pending"], indexed=0, error=result["error"])
    if result["state"] == "restricted":
        return dict(state="pending_authorization", pending=result["total"], indexed=0, error="ProcessingDenied")
    return dict(state="legacy", pending=result["pending"], indexed=result["indexed"], error=_LAST_ERROR)
