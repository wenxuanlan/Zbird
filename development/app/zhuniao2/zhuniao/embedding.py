"""记忆向量通道 —— 把 MaiBot/A_memorix 的「语义召回」抄进竹鸟，embedding 走 Cloudflare Workers AI。

设计对应《竹鸟2.0-融合方案》§5 第 5 条（A_memorix 长期记忆：等 embedding 就绪再开，
把表格正本投影进去）与施工手册 v1 §4 的「无 embedding 降级」：

- 向量正本存 ``mem_vec`` 表（kind+rid 指回 memories 行；内容哈希变了自动重嵌）；
- 召回时 :func:`zhuniao.memory.recall` 拿 :func:`semantic_scores` 给候选加分；
  CF 挂了 / 没配 → 返回空 dict，纯关键词照跑，绝不炸聊天；
- 建索引走「涓流」：维护圈（schedule.do_maintenance）每次嵌一小批，不在聊天热路径烧时间；
  界面要快可以用 /api/zb/embedding/reindex 一次性灌完。

选型实测（2026-10-19，两模型同题对决）：qwen3-embedding-0.6b 相关/无关分辨差 0.23，
bge-m3 仅 0.14 且基线挤在 0.4~0.72 难定阈值 → 定 @cf/qwen/qwen3-embedding-0.6b（1024 维）。
"""

from __future__ import annotations

import hashlib
import math
import struct
import threading
import time
from typing import Any, Sequence
from uuid import uuid4

import httpx

from . import db, embedding_spaces, embedding_permissions as permissions, person_search
from . import execution, work_events
from .config import get_config
from .logx import get_logger

# Active/previous/building transport snapshots only; never persist credentials.
_SPACE_CONFIGS: dict[str, dict[str, Any]] = {}

log = get_logger(__name__)


_INDEX_LOCK = threading.Lock()
_MEMO_MAX_ENTRIES = 1024  # 跨身份共享条数上限；dict 顺序为最旧到最近使用
_MEMO: dict[str, list[float]] = {}  # namespace:text_hash -> 向量（进程内热缓存）
_MEMO_LOCK = threading.Lock()
_LAST_ERROR = ""  # 最近一次通道报错（状态页看）
_KIND = "memories"  # 普通记忆；人物、知识分开维护


class EmbeddingError(RuntimeError):
    pass


class ProcessingDenied(EmbeddingError):
    pass


def _config_snapshot() -> dict[str, Any]:
    """Copy operation inputs once; never retain the mutable global configuration."""
    cfg = get_config()
    keys = (
        "embedding_enabled", "embedding_key", "embedding_provider",
        "embedding_account", "embedding_base_url", "embedding_model",
        "embedding_min_sim", "person_embedding_enabled",
    )
    snapshot = {key: cfg.get(key) for key in keys}
    snapshot["embedding_batch"] = cfg.get("embedding_batch", 32)
    snapshot["embedding_min_sim"] = cfg.get("embedding_min_sim", 0.45)
    return snapshot


def enabled() -> bool:
    return _enabled(_config_snapshot())


def _enabled(cfg: dict[str, Any]) -> bool:
    if not bool(cfg.get("embedding_enabled")) or not bool(cfg.get("embedding_key")):
        return False
    if _provider(cfg) == "cloudflare":
        return bool(cfg.get("embedding_account"))
    return bool(cfg.get("embedding_base_url"))


def _provider(cfg: dict[str, Any] | None = None) -> str:
    if cfg is None:
        cfg = _config_snapshot()
    return str(cfg.get("embedding_provider") or "cloudflare").strip().lower()


def model_name() -> str:
    return str(get_config().get("embedding_model"))


def _trim(text: str, *, max_chars: int = 900) -> str:
    return " ".join(str(text or "").split())[:max_chars]


def text_hash(text: str) -> str:
    return hashlib.sha1(_trim(text).encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------
# Cloudflare Workers AI 通道
# --------------------------------------------------------------------------


def _endpoint(cfg):
    return (f"https://api.cloudflare.com/client/v4/{cfg.get('embedding_account')}/ai/run/{str(cfg.get('embedding_model'))}"
            if _provider(cfg) == 'cloudflare' else f"{str(cfg.get('embedding_base_url')).rstrip('/')}/embeddings")


def _granted(conn, cfg, purpose, domain):
    return permissions.allowed(conn, provider=_provider(cfg), endpoint=_endpoint(cfg),
                               model=str(cfg.get('embedding_model')), purpose=purpose, where_key=domain)


def _authorized(cfg):
    """Re-read live grants even for cached vectors and previous-space credentials."""
    try:
        with db.ro() as conn:
            conn.execute('BEGIN')
            safe = permissions.safe(conn)
            live = _config_snapshot()
            if not _enabled(live):
                return False
            purpose = cfg.get('_processing_purpose')
            if purpose == 'index' and _cache_identity(live) != _cache_identity(cfg):
                return False
            if cfg.get('_person'):
                if (safe or live.get('person_embedding_enabled') is not True
                        or _cache_identity(live) != _cache_identity(cfg)):
                    return False
                if cfg.get('_processing_purpose') == 'index':
                    return person_search.sources_current(conn, cfg['_processing_rows'])
            elif purpose == 'index' and cfg.get('_processing_rows'):
                eligible = _memory_policy(conn, cfg)
                since = _memory_since()
                return all(_current_source(conn, row, since) and eligible(row["id"], row["content"])
                           for row in cfg['_processing_rows'])
            if not safe:
                return True
            # 独立处理授权不能凭空替没有原始来源的索引作业签字。
            return purpose == "query" and _granted(conn, cfg, purpose, cfg.get("_processing_where", ""))
    except Exception:
        return False  # Installed-but-invalid authority never falls back to legacy.


def _require_processing(cfg):
    if not _authorized(cfg):
        raise ProcessingDenied('embedding processing not authorized')


def _request_vectors(texts, cfg, url, payload, *, cloudflare=False) -> list[list[float]]:
    """Only transport errors, 429 and 5xx retry; never expose response bodies or credentials."""
    global _LAST_ERROR
    headers = {"Authorization": f"Bearer {cfg.get('embedding_key')}"}
    for attempt in (1, 2, 3):
        try:
            _require_processing(cfg)
        except ProcessingDenied:
            _LAST_ERROR = "embedding processing not authorized"
            raise
        started = time.perf_counter()
        status = "failed"
        try:
            r = httpx.post(url, headers=headers, json=payload, timeout=httpx.Timeout(30.0, connect=5.0))
        except httpx.TransportError as exc:
            _LAST_ERROR = f"embedding transport error: {type(exc).__name__}"
        else:
            _LAST_ERROR = f"HTTP {r.status_code}"
            if r.status_code == 200:
                try:
                    data = r.json()
                    if not isinstance(data, dict) or (cloudflare and not data.get("success")):
                        raise ValueError("unsuccessful response")
                    vecs = data["result"]["data"] if cloudflare else [d["embedding"] for d in data["data"]]
                    if not isinstance(vecs, list) or any(not isinstance(v, list) for v in vecs):
                        raise ValueError("invalid vectors")
                except (ValueError, KeyError, TypeError, AttributeError):
                    _LAST_ERROR = "HTTP 200: invalid embedding response"
                    raise EmbeddingError(_LAST_ERROR) from None
                if len(vecs) != len(texts):
                    _LAST_ERROR = f"HTTP 200: 条数对不上：要 {len(texts)} 得 {len(vecs)}"
                    raise EmbeddingError(_LAST_ERROR)
                _LAST_ERROR = ""
                status = "returned"
                return vecs
            if r.status_code != 429 and not 500 <= r.status_code < 600:
                raise EmbeddingError(_LAST_ERROR)
        finally:
            try:
                ctx = execution.current()
                if ctx and ctx.id:
                    purpose = cfg.get("_processing_purpose")
                    work_events.append("vector_request", context=ctx, status=status,
                                       ms=int((time.perf_counter() - started) * 1000),
                                       details=dict(request_id=uuid4().hex, count=len(texts), retry=attempt > 1,
                                                    purpose=purpose if purpose in ("query", "index") else "other"))
            except Exception:
                pass  # 旁路失败不触发重试，也不拦截原有重试。
        if attempt < 3:
            time.sleep(0.6 * attempt)
    raise EmbeddingError(_LAST_ERROR) from None


def _run_cf(texts: list[str], cfg: dict[str, Any] | None = None) -> list[list[float]]:
    """CF 通道；429/5xx/网络传输错误最多尝试三次。"""
    if cfg is None:
        cfg = _config_snapshot()
    url = f"https://api.cloudflare.com/client/v4/{cfg.get('embedding_account')}/ai/run/{str(cfg.get('embedding_model'))}"
    return _request_vectors(texts, cfg, url, {"text": texts}, cloudflare=True)


def _run_openai(texts: list[str], cfg: dict[str, Any] | None = None) -> list[list[float]]:
    """OpenAI 兼容通道；不带 bge-m3 等模型不支持的 dimensions 参数。"""
    if cfg is None:
        cfg = _config_snapshot()
    url = f"{str(cfg.get('embedding_base_url')).rstrip('/')}/embeddings"
    return _request_vectors(texts, cfg, url, {"model": str(cfg.get("embedding_model")), "input": texts})


def _run_texts(texts: list[str], cfg: dict[str, Any] | None = None) -> list[list[float]]:
    """按 provider 派发：cloudflare 走 CF Workers AI，openai 走 OpenAI 兼容口。"""

    if cfg is None:
        cfg = _config_snapshot()
    return _run_cf(texts, cfg) if _provider(cfg) == "cloudflare" else _run_openai(texts, cfg)


def _cache_identity(cfg: dict[str, Any] | None = None) -> str:
    """内存及磁盘共用的向量空间身份；预处理改变时同步升级版本。

    mem_vec.model 存带版本的身份键，不再存裸模型名；旧行自动失效，
    无需改表或迁移。界面展示仍使用 model_name()。
    """
    # 端点只保留摘要，不把 URL 或凭据留在缓存键里。
    if cfg is None:
        cfg = _config_snapshot()
    provider = str(cfg.get("embedding_provider") or "cloudflare").strip().lower()
    endpoint = (
        f"https://api.cloudflare.com/client/v4/{cfg.get('embedding_account')}/ai/run"
        if provider == "cloudflare" else str(cfg.get("embedding_base_url")).rstrip("/")
    )
    return "embedding-v1:" + hashlib.sha256(
        repr((provider, endpoint, str(cfg.get("embedding_model")), "trim-whitespace-900-v1")).encode("utf-8")
    ).hexdigest()


def embed(texts: Sequence[str], *, purpose: str = "query", where_key: str = "") -> list[list[float]]:
    """嵌入一批文本（自动分批 + 进程内缓存 + 落库由 ensure_indexed 负责）。"""

    return _embed(texts, _config_snapshot(), purpose=purpose, where_key=where_key)


def _embed(texts: Sequence[str], cfg: dict[str, Any], *, purpose="query", where_key="", source_rows=()) -> list[list[float]]:
    """Use the caller's operation snapshot for identity, batching and transport."""
    # 在截断、命中缓存和重试前核验本次处理范围。
    cfg = dict(cfg, _processing_purpose=purpose, _processing_where=where_key,
               _processing_rows=source_rows)
    _require_processing(cfg)
    namespace = _cache_identity(cfg)
    items = [_trim(t) for t in texts]
    out: list[list[float] | None] = [None] * len(items)
    missing: dict[str, list[int]] = {}
    with _MEMO_LOCK:
        for i, t in enumerate(items):
            h = namespace + ':' + text_hash(t)
            v = _MEMO.pop(h, None)
            if v is not None:
                _MEMO[h] = v  # 命中刷新最近使用顺序
                out[i] = v
            else:
                missing.setdefault(h, []).append(i)
    batch = max(1, int(cfg.get("embedding_batch", 32)))
    hashes = list(missing)
    for start in range(0, len(hashes), batch):
        chunk = hashes[start : start + batch]
        vecs = _run_texts([items[missing[h][0]] for h in chunk], cfg)
        if len(vecs) != len(chunk) or any(not v or not all(math.isfinite(x) for x in v) for v in vecs):
            raise EmbeddingError("invalid embedding batch")
        with _MEMO_LOCK:
            for h, v in zip(chunk, vecs):
                _MEMO.pop(h, None)
                _MEMO[h] = v
                while len(_MEMO) > _MEMO_MAX_ENTRIES:
                    _MEMO.pop(next(iter(_MEMO)))
                for i in missing[h]:
                    out[i] = v
    if any(v is None for v in out):  # 防御：分批逻辑写坏时宁可炸在本地
        raise EmbeddingError("分批嵌入有遗漏，内部错误")
    return out  # type: ignore[return-value]


# --------------------------------------------------------------------------
# 向量存取（mem_vec 表）
# --------------------------------------------------------------------------


def _pack(vec: Sequence[float]) -> bytes:
    return struct.pack(f"<{len(vec)}f", *vec)


def _unpack(blob: bytes) -> list[float]:
    n = len(blob) // 4
    return list(struct.unpack(f"<{n}f", blob[: n * 4]))


def _cosine(a: Sequence[float], b: Sequence[float]) -> float:
    if not a or len(a) != len(b):
        return 0.0
    dot = 0.0
    for x, y in zip(a, b):
        dot += x * y
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(x * x for x in b))
    if na <= 0.0 or nb <= 0.0:
        return 0.0
    return dot / (na * nb)


def _unavailable(conn) -> set[int]:
    """和召回一样，不再把被人物档案接管或已推翻的旧内容当作普通记忆。"""
    from . import memory_manage, person_book
    excluded = person_book.excluded(conn)
    if memory_manage._exists(conn, "memory_revisions"):
        revisions = [dict(r) for r in conn.execute(
            "SELECT * FROM memories WHERE id IN (SELECT rid FROM memory_revisions WHERE kind='memories')")]
        visible = memory_manage.reviewed(_KIND, revisions, conn=conn)
        excluded.update({r["id"] for r in revisions} - {r["id"] for r in visible})
    return excluded


def _memory_policy(conn, cfg, *, query=None, where_key="", excluded=None):
    """索引与检索只核验有效记录和既有处理授权，不按正文猜测权限。"""
    safe = permissions.safe(conn)
    if query is not None and safe and not _granted(conn, cfg, 'query', where_key):
        raise ProcessingDenied("embedding processing not authorized")
    if excluded is None:
        excluded = _unavailable(conn)

    def eligible(rid, content):
        return rid not in excluded and (
            not safe or _granted(conn, cfg, 'index', permissions.index_source(conn, rid, content)))

    return eligible


def _memory_since():
    from .memory import short_recall_since
    return short_recall_since(int(time.time() * 1000))


def _current_source(conn, row, since):
    current = conn.execute(
        "SELECT content FROM memories WHERE id=? AND (kind='长期' OR (kind='短期' AND ts_ms>=?))",
        (row["id"], since)).fetchone()
    return current is not None and current[0] == row["content"]


def _index_rows(conn, cfg, dual, since):
    """维护和状态页共用同一只读快照。逐行扫描元数据，不把向量正文载入内存。"""
    model = _cache_identity(cfg)
    table = 'mem_vec_spaces' if dual else 'mem_vec'
    protect_old = not dual and permissions.safe(conn)
    excluded = _unavailable(conn)
    eligible = _memory_policy(conn, cfg, excluded=excluded)
    # 单空间下另一个模型占用同一槽：独立授权模式不覆盖，等待明确切换到双空间。
    join = "AND v.model=:model" if dual else ""
    rows = conn.execute(f"""
        SELECT m.id, m.content, v.text_hash, v.model, v.dim, length(v.vector) AS size
        FROM memories m LEFT JOIN {table} v ON v.kind=:kind AND v.rid=m.id {join}
        WHERE m.kind='长期' OR (m.kind='短期' AND m.ts_ms>=:since)
        ORDER BY m.ts_ms DESC,m.id DESC""", dict(kind=_KIND, model=model, since=since))
    for row in rows:
        if row["id"] in excluded:
            continue
        if ((protect_old and row["model"] not in (None, model))
                or not eligible(row["id"], row["content"])):
            yield row, "blocked"
        elif (row["model"] == model and row["text_hash"] == text_hash(row["content"])
              and type(row["dim"]) is int and row["dim"] > 0 and row["size"] == 4 * row["dim"]):
            yield row, "indexed"
        else:
            yield row, "pending"


def ensure_indexed(*, batch: int = 0) -> int:
    """把没嵌过 / 内容变了的记忆嵌一批（默认一个请求的量）。返回这次嵌了几条。

    legacy保留原清理；安全模式拒绝未许可来源，不删除既有向量。
    """

    return _ensure_indexed(_config_snapshot(), batch=batch)


def _ensure_indexed(cfg: dict[str, Any], *, batch: int = 0) -> int:
    """手动补建和心跳不重复领取同一批；已有工作时交给后续心跳。"""
    if type(batch) is not int or batch < 0:
        raise ValueError("embedding batch must be a non-negative integer")
    if not _INDEX_LOCK.acquire(blocking=False):
        return 0
    try:
        return _index_batch(cfg, batch)
    finally:
        _INDEX_LOCK.release()


def _index_current(cfg):
    live = _config_snapshot()
    return _enabled(live) and _cache_identity(live) == _cache_identity(cfg)


def _index_batch(cfg, batch):
    if not _enabled(cfg) or not _index_current(cfg):
        return 0
    model = _cache_identity(cfg)
    try:
        with db.ro() as conn:
            safe = permissions.safe(conn)
    except Exception:
        return 0
    with db.ro() as conn:
        dual = embedding_spaces.installed(conn)
    table = 'mem_vec_spaces' if dual else 'mem_vec'
    if dual:
        if _cache_identity(_config_snapshot()) != model:
            return 0  # Superseded operation; do not restart a stale build forever.
        with db.tx() as conn:
            conn.execute("INSERT OR IGNORE INTO mem_vec_active(kind,active,building) VALUES (?,'','')", (_KIND,))
            conn.execute("UPDATE mem_vec_active SET building=? WHERE kind=?", (model, _KIND))
            state = conn.execute("SELECT active,previous FROM mem_vec_active WHERE kind=?", (_KIND,)).fetchone()
        with _MEMO_LOCK:
            _SPACE_CONFIGS[model] = dict(cfg)
            for key in list(_SPACE_CONFIGS):
                if key not in (model, *state):
                    del _SPACE_CONFIGS[key]
    elif not safe:
        db.run("DELETE FROM mem_vec WHERE rid NOT IN (SELECT id FROM memories) AND kind=?", (_KIND,))
        db.run("DELETE FROM mem_vec WHERE model<>? AND kind=?", (model, _KIND))

    want = batch or max(1, int(cfg.get("embedding_batch", 32)))
    since = _memory_since()
    picked = []
    with db.ro() as conn:
        conn.execute("BEGIN")
        for row, category in _index_rows(conn, cfg, dual, since):
            if category == "pending":
                picked.append({"id": row["id"], "content": row["content"]})
                if len(picked) == want:
                    break
    try:
        vecs = _embed([str(r["content"] or "") for r in picked], cfg, purpose='index', source_rows=picked) if picked else []
    except ProcessingDenied:
        return 0
    if len(vecs) != len(picked) or any(not v or not all(math.isfinite(x) for x in v) for v in vecs):
        raise EmbeddingError("invalid embedding batch")
    now = int(time.time() * 1000)
    written = 0
    with db.tx() as conn:
        if not _index_current(cfg):
            return 0
        since = _memory_since()
        if dual:
            building = conn.execute("SELECT building FROM mem_vec_active WHERE kind=?", (_KIND,)).fetchone()[0]
            if building != model:
                return 0  # A newer build owns publication; discard this stale response.
        if vecs:
            dims = {row[0] for row in conn.execute(
                f"SELECT DISTINCT dim FROM {table} WHERE kind=? AND model=? AND dim>0 AND length(vector)=4*dim",
                (_KIND, model))}
            if len(dims | {len(v) for v in vecs}) > 1:
                raise EmbeddingError("embedding dimension changed within one identity")
        eligible = _memory_policy(conn, cfg)
        for r, v in zip(picked, vecs):
            # Do not resurrect deleted/edited input after a slow request.
            if not _current_source(conn, r, since) or not eligible(r["id"], r["content"]):
                continue
            conflict = 'kind, rid, model' if dual else 'kind, rid'
            conn.execute(
                f"INSERT INTO {table} (kind, rid, model, text_hash, dim, vector, ts_ms) VALUES (?,?,?,?,?,?,?) "
                f"ON CONFLICT({conflict}) DO UPDATE SET model=excluded.model, text_hash=excluded.text_hash, "
                "dim=excluded.dim, vector=excluded.vector, ts_ms=excluded.ts_ms",
                (_KIND, int(r["id"]), model, text_hash(str(r["content"] or "")), len(v), _pack(v), now),
            )
            written += 1
        if (dual and _cache_identity(_config_snapshot()) == model
                and embedding_spaces.complete(conn, model, since, text_hash, eligible=eligible)):
            conn.execute("UPDATE mem_vec_active SET previous=CASE WHEN active<>? THEN active ELSE previous END, "
                         "active=?, building='' WHERE kind=? AND building=?", (model, model, _KIND, model))
    return written


def reindex_all(*, limit: int = 0) -> int:
    """把所有没嵌的记忆全嵌完（界面按钮用）。limit>0 时最多嵌这么多条。"""

    if type(limit) is not int or limit < 0:
        raise ValueError("embedding reindex limit must be a non-negative integer")
    cfg = _config_snapshot()
    n = 0
    while True:
        batch = min(max(1, int(cfg.get("embedding_batch", 32))), limit - n) if limit else 0
        got = _ensure_indexed(cfg, batch=batch)
        n += got
        if got == 0 or (limit and n >= limit):
            return n


def semantic_scores(query: str, candidates: Sequence[dict[str, Any]], *, where_key: str = "") -> dict[int, float]:
    """给候选记忆打语义相似度（0~1）。没开/没向量/通道炸了 → 空 dict（调用方退回关键词）。

    只读 mem_vec，绝不在这里现嵌记忆——索引归涓流/手动按钮管，聊天热路径零 CF 等待
    （查询句本身要嵌一次，~1 秒，与一轮 LLM 思考比可忽略）。
    """

    global _LAST_ERROR
    cfg = _config_snapshot()
    if not _enabled(cfg) or not query or not candidates:
        return {}
    with db.ro() as conn:
        dual = embedding_spaces.installed(conn)
        state = conn.execute("SELECT active,previous FROM mem_vec_active WHERE kind=?", (_KIND,)).fetchone() if dual else None
    if not dual:
        return _semantic_scores(query, candidates, cfg, 'mem_vec', where_key)
    if not state:
        return {}
    current = _cache_identity(cfg)
    with _MEMO_LOCK:
        if current in state:
            _SPACE_CONFIGS[current] = dict(cfg)
        choices = [dict(_SPACE_CONFIGS[m]) for m in state if m in _SPACE_CONFIGS]
    for snapshot in choices:
        scores = _semantic_scores(query, candidates, snapshot, 'mem_vec_spaces', where_key)
        if scores:
            return scores
    return {}


def _memory_vectors(query, candidates, cfg, table, where_key, *, probe=False):
    """只认仍然匹配完整正文且有处理资格的向量；不删除保留的旧空间。"""
    expected = {int(c["id"]): c.get("content") for c in candidates}
    marks = ",".join("?" * len(expected))
    vectors = {}
    with db.ro() as conn:
        conn.execute("BEGIN")
        eligible = _memory_policy(conn, cfg, query=query, where_key=where_key)
        for rid, content, digest, vector in conn.execute(
            f"SELECT v.rid,m.content,v.text_hash,v.vector FROM {table} v JOIN memories m ON m.id=v.rid "
            f"WHERE v.kind=? AND v.model=? AND v.rid IN ({marks}) "
            "AND v.dim>0 AND length(v.vector)=v.dim*4 "
            "AND (m.kind='长期' OR (m.kind='短期' AND m.ts_ms>=?))",
            (_KIND, _cache_identity(cfg), *expected, _memory_since()),
        ):
            if expected[rid] != content or digest != text_hash(content) or not eligible(rid, content):
                continue
            vectors[rid] = vector
            if probe:
                break
    return vectors


def _semantic_scores(query, candidates, cfg, table, where_key=""):
    global _LAST_ERROR
    try:
        if not _memory_vectors(query, candidates, cfg, table, where_key, probe=True):
            return {}
        qv = _embed([query], cfg, purpose="query", where_key=where_key)[0]
        if not enabled():
            return {}
        vectors = _memory_vectors(query, candidates, cfg, table, where_key)
    except ProcessingDenied:
        return {}
    except Exception as exc:
        _LAST_ERROR = type(exc).__name__
        log.warning("嵌入查询失败，本轮退回关键词召回：%s", _LAST_ERROR)
        return {}
    min_sim = float(cfg.get("embedding_min_sim", 0.45))
    out: dict[int, float] = {}
    for rid, vector in vectors.items():
        sim = _cosine(qv, _unpack(vector))
        if sim >= min_sim:
            out[rid] = round(sim, 4)
    return out


# --------------------------------------------------------------------------
# 状态 / 自检（界面用）
# --------------------------------------------------------------------------


def _memory_status(cfg):
    model = _cache_identity(cfg)
    with db.ro() as conn:
        conn.execute("BEGIN")
        dual = embedding_spaces.installed(conn)
        state = conn.execute("SELECT active,building,previous FROM mem_vec_active WHERE kind=?",
                             (_KIND,)).fetchone() if dual else None
        total = conn.execute("SELECT count(*) FROM memories").fetchone()[0]
        counts = dict(indexed=0, pending=0, blocked=0)
        for _, category in _index_rows(conn, cfg, dual, _memory_since()):
            counts[category] += 1
    scoped = sum(counts.values())
    mode = "restricted" if counts["blocked"] else "enabled"
    block = dict(state=mode if _enabled(cfg) else "disabled", total=scoped, excluded=total-scoped, **counts)
    return block, total, dual, state


def status() -> dict[str, Any]:
    """按当前配置模型核对有效覆盖。只读，不调用模型、建库或触发维护。"""
    from . import knowledge_vectors, memory
    cfg = _config_snapshot()
    coverage = {}
    result = {"开了": _enabled(cfg), "通道": _provider(cfg), "模型": str(cfg.get("embedding_model")),
              "最近报错": _LAST_ERROR, "short_days": memory.SHORT_RECALL_DAYS, "coverage": coverage}
    try:
        block, total, dual, state = _memory_status(cfg)
        coverage["memory"] = block
        result.update(记忆总数=total, 已嵌=block["indexed"], 待嵌=block["pending"], 双空间=dual,
                      活动空间=state[0] if state else '', 构建空间=state[1] if state else '',
                      回退空间=state[2] if state else '')
    except Exception as exc:
        coverage["memory"] = dict(state="error", error=type(exc).__name__)
        result["错了"] = type(exc).__name__
    for key, module in (("person", person_search), ("knowledge", knowledge_vectors)):
        try:
            coverage[key] = module.coverage(cfg)
        except Exception as exc:
            coverage[key] = dict(state="error", error=type(exc).__name__)
    return result


def selftest() -> dict[str, Any]:
    """界面「测一测」：嵌三句真话，回报维度/延迟/相似度分辨力。"""

    t0 = time.perf_counter()
    a = "主人答应周末陪我看电影"
    b = "主人说改天带我去吃火锅"
    c = "今天天气不错啊哈哈"
    try:
        cfg = _config_snapshot()
        v = _embed([a, b, c], cfg)
    except Exception as exc:
        return {"通了": False, "错误": f"{type(exc).__name__}: {exc}"[:300]}
    ms = int((time.perf_counter() - t0) * 1000)
    return {
        "通了": True,
        "模型": str(cfg.get("embedding_model")),
        "维度": len(v[0]),
        "延迟毫秒": ms,
        "相关句相似度": round(_cosine(v[0], v[1]), 3),  # 承诺 vs 承诺
        "无关句相似度": round(_cosine(v[0], v[2]), 3),  # 承诺 vs 天气
        "分辨力": round(_cosine(v[0], v[1]) - _cosine(v[0], v[2]), 3),
    }
