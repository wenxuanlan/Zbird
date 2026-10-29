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

import httpx

from . import db, embedding_spaces, embedding_permissions as permissions

# Active/previous/building transport snapshots only; never persist credentials.
_SPACE_CONFIGS: dict[str, dict[str, Any]] = {}
from .config import get_config
from .logx import get_logger

log = get_logger(__name__)

_MEMO_MAX_ENTRIES = 1024  # 跨身份共享条数上限；dict 顺序为最旧到最近使用
_MEMO: dict[str, list[float]] = {}  # namespace:text_hash -> 向量（进程内热缓存）
_MEMO_LOCK = threading.Lock()
_LAST_ERROR = ""  # 最近一次通道报错（状态页看）
_KIND = "memories"  # 现在只投影 memories 表；要扩 impressions 再说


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
        "embedding_min_sim",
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


def _authorized(cfg):
    """Re-read live grants even for cached vectors and previous-space credentials."""
    try:
        with db.ro() as conn:
            conn.execute('BEGIN')
            if not permissions.safe(conn):
                return True
            purpose = cfg.get('_processing_purpose')
            domains = [cfg.get('_processing_where', '')]
            if purpose == 'index':
                sources = cfg.get('_processing_rows') or []
                if not sources:
                    return False
                domains = [permissions.index_source(conn, row['id'], row['content']) for row in sources]
            return all(permissions.allowed(conn, provider=_provider(cfg), endpoint=_endpoint(cfg),
                       model=str(cfg.get('embedding_model')), purpose=purpose, where_key=domain)
                       for domain in domains)
    except Exception:
        return False  # Installed-but-invalid authority never falls back to legacy.


def _require_processing(cfg):
    if not _authorized(cfg):
        raise ProcessingDenied('embedding processing not authorized')


def _run_cf(texts: list[str], cfg: dict[str, Any] | None = None) -> list[list[float]]:
    """打一次 CF。网络错/5xx 重试三次；4xx（密钥错、参数错）当场抛不浪费。"""

    if cfg is None:
        cfg = _config_snapshot()
    url = f"https://api.cloudflare.com/client/v4/{cfg.get('embedding_account')}/ai/run/{str(cfg.get('embedding_model'))}"
    headers = {"Authorization": f"Bearer {cfg.get('embedding_key')}"}
    global _LAST_ERROR
    last_exc: Exception | None = None
    for attempt in (1, 2, 3):
        try:
            _require_processing(cfg)
            r = httpx.post(url, headers=headers, json={"text": texts}, timeout=httpx.Timeout(30.0, connect=5.0))
            if 400 <= r.status_code < 500 and r.status_code != 429:
                data = r.json()
                raise EmbeddingError(f"HTTP {r.status_code}：{str(data.get('errors') or r.text)[:300]}")
            data = r.json()
            if r.status_code != 200 or not data.get("success"):
                raise EmbeddingError(f"HTTP {r.status_code}：{str(data.get('errors') or r.text)[:300]}")
            vecs = data["result"]["data"]
            if len(vecs) != len(texts):
                raise EmbeddingError(f"条数对不上：要 {len(texts)} 得 {len(vecs)}")
            _LAST_ERROR = ""
            return vecs
        except EmbeddingError:
            raise
        except Exception as exc:  # 网络错 / 5xx：退避重试
            last_exc = exc
            _LAST_ERROR = f"{type(exc).__name__}: {exc}"[:300]
            if attempt < 3:
                time.sleep(0.6 * attempt)
    raise EmbeddingError(str(last_exc))


def _run_openai(texts: list[str], cfg: dict[str, Any] | None = None) -> list[list[float]]:
    """OpenAI 兼容通道（硅基流动/阿里百炼/本地 ollama 都走这条）：POST {base}/embeddings。

    注意不带 dimensions 参数——bge-m3 等非 Qwen 模型会拒（AstrBot issue #8586 同款坑）。
    """

    if cfg is None:
        cfg = _config_snapshot()
    base = str(cfg.get("embedding_base_url")).rstrip("/")
    url = f"{base}/embeddings"
    headers = {"Authorization": f"Bearer {cfg.get('embedding_key')}"}
    global _LAST_ERROR
    last_exc: Exception | None = None
    for attempt in (1, 2, 3):
        try:
            _require_processing(cfg)
            r = httpx.post(url, headers=headers, json={"model": str(cfg.get("embedding_model")), "input": texts}, timeout=httpx.Timeout(30.0, connect=5.0))
            if 400 <= r.status_code < 500 and r.status_code != 429:
                raise EmbeddingError(f"HTTP {r.status_code}：{r.text[:300]}")
            data = r.json()
            if r.status_code != 200:
                raise EmbeddingError(f"HTTP {r.status_code}：{r.text[:300]}")
            vecs = [d["embedding"] for d in data.get("data") or []]
            if len(vecs) != len(texts):
                raise EmbeddingError(f"条数对不上：要 {len(texts)} 得 {len(vecs)}")
            _LAST_ERROR = ""
            return vecs
        except EmbeddingError:
            raise
        except Exception as exc:  # 网络错 / 5xx：退避重试
            last_exc = exc
            _LAST_ERROR = f"{type(exc).__name__}: {exc}"[:300]
            if attempt < 3:
                time.sleep(0.6 * attempt)
    raise EmbeddingError(str(last_exc))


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
    cfg = dict(cfg, _processing_purpose=purpose, _processing_where=where_key,
               _processing_rows=source_rows)
    _require_processing(cfg)
    namespace = _cache_identity(cfg)
    items = [_trim(t) for t in texts]
    out: list[list[float] | None] = [None] * len(items)
    missing: dict[int, str] = {}
    with _MEMO_LOCK:
        for i, t in enumerate(items):
            h = namespace + ':' + text_hash(t)
            v = _MEMO.pop(h, None)
            if v is not None:
                _MEMO[h] = v  # 命中刷新最近使用顺序
                out[i] = v
            else:
                missing[i] = h
    batch = max(1, int(cfg.get("embedding_batch", 32)))
    idxs = sorted(missing)
    for start in range(0, len(idxs), batch):
        chunk = idxs[start : start + batch]
        vecs = _run_texts([items[i] for i in chunk], cfg)
        with _MEMO_LOCK:
            for i, v in zip(chunk, vecs):
                _MEMO.pop(missing[i], None)
                _MEMO[missing[i]] = v
                while len(_MEMO) > _MEMO_MAX_ENTRIES:
                    _MEMO.pop(next(iter(_MEMO)))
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


def ensure_indexed(*, batch: int = 0) -> int:
    """把没嵌过 / 内容变了的记忆嵌一批（默认一个请求的量）。返回这次嵌了几条。

    legacy保留原清理；安全模式拒绝未许可来源，不删除既有向量。
    """

    return _ensure_indexed(_config_snapshot(), batch=batch)


def _ensure_indexed(cfg: dict[str, Any], *, batch: int = 0) -> int:
    """Index one batch using the enclosing operation's configuration snapshot."""
    if not _enabled(cfg):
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
    # 长期记忆全量入索引；短期只取最近 30 天（短期本来就会被 purge）。
    # 按稳定游标分页，已索引的新记忆不能挡住更早的长期记忆；只加载本页的 hash。
    since = int(time.time() * 1000) - 30 * 86400_000
    picked: list[dict[str, Any]] = []
    cursor: tuple[int, int] | None = None
    while len(picked) < want:
        cursor_sql = " AND (m.ts_ms, m.id) < (?, ?)" if cursor is not None else ""
        page = db.rows(
            "SELECT m.id, m.ts_ms, m.content, v.text_hash FROM memories AS m "
            f"LEFT JOIN {table} AS v ON v.kind=? AND v.rid=m.id AND v.model=? "
            "WHERE (m.kind='长期' OR (m.kind='短期' AND m.ts_ms>=?))" + cursor_sql +
            " ORDER BY m.ts_ms DESC, m.id DESC LIMIT 512",
            (_KIND, model, since, *cursor) if cursor is not None else (_KIND, model, since),
        )
        if not page:
            break
        for r in page:
            if r["text_hash"] != text_hash(str(r["content"] or "")):
                if safe and not dual and db.scalar('SELECT 1 FROM mem_vec WHERE kind=? AND rid=? AND model<>?', (_KIND, r['id'], model)):
                    continue  # Preserve old vectors; explicit dual-space installation enables rebuilding.
                if safe and not _authorized(dict(cfg, _processing_purpose='index', _processing_rows=[r])):
                    continue
                picked.append(r)
                if len(picked) >= want:
                    break
        cursor = (int(page[-1]["ts_ms"]), int(page[-1]["id"]))
    try:
        vecs = _embed([str(r["content"] or "") for r in picked], cfg, purpose='index', source_rows=picked) if picked else []
    except ProcessingDenied:
        return 0
    if len(vecs) != len(picked) or any(not v or not all(math.isfinite(x) for x in v) for v in vecs):
        raise EmbeddingError("invalid embedding batch")
    now = int(time.time() * 1000)
    written = 0
    with db.tx() as conn:
        if dual:
            building = conn.execute("SELECT building FROM mem_vec_active WHERE kind=?", (_KIND,)).fetchone()[0]
            if building != model:
                return 0  # A newer build owns publication; discard this stale response.
            dims = {row[0] for row in conn.execute("SELECT DISTINCT dim FROM mem_vec_spaces WHERE model=?", (model,))}
            if len(dims | {len(v) for v in vecs}) > 1:
                raise EmbeddingError("embedding dimension changed within one identity")
        for r, v in zip(picked, vecs):
            # Do not resurrect deleted/edited input after a slow request.
            current = conn.execute("SELECT content FROM memories WHERE id=?", (r['id'],)).fetchone()
            if permissions.safe(conn):
                domain = permissions.index_source(conn, r['id'], r['content'])
                if not permissions.allowed(conn, provider=_provider(cfg), endpoint=_endpoint(cfg),
                                           model=str(cfg.get('embedding_model')), purpose='index', where_key=domain):
                    continue
            if current is None or text_hash(str(current[0] or '')) != text_hash(str(r['content'] or '')):
                continue
            conflict = 'kind, rid, model' if dual else 'kind, rid'
            conn.execute(
                f"INSERT INTO {table} (kind, rid, model, text_hash, dim, vector, ts_ms) VALUES (?,?,?,?,?,?,?) "
                f"ON CONFLICT({conflict}) DO UPDATE SET model=excluded.model, text_hash=excluded.text_hash, "
                "dim=excluded.dim, vector=excluded.vector, ts_ms=excluded.ts_ms",
                (_KIND, int(r["id"]), model, text_hash(str(r["content"] or "")), len(v), _pack(v), now),
            )
            written += 1
        if dual and (not picked or written == len(picked)) and _cache_identity(_config_snapshot()) == model and embedding_spaces.complete(conn, model, since, text_hash):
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


def _semantic_scores(query, candidates, cfg, table, where_key=""):
    global _LAST_ERROR
    try:
        qv = _embed([query], cfg, purpose="query", where_key=where_key)[0]
    except Exception as exc:
        _LAST_ERROR = f"{type(exc).__name__}: {exc}"[:300]
        log.warning("嵌入查询失败，本轮退回关键词召回：%s", exc)
        return {}
    ids = [int(c["id"]) for c in candidates]
    marks = ",".join("?" * len(ids))
    vrows = db.rows(
        f"SELECT v.rid, v.text_hash, v.vector FROM {table} v JOIN memories m ON m.id=v.rid "
        f"WHERE v.kind=? AND v.model=? AND v.rid IN ({marks})",
        (_KIND, _cache_identity(cfg), *ids),
    )
    vec_by_rid = {int(r["rid"]): (str(r["text_hash"]), _unpack(r["vector"])) for r in vrows}
    min_sim = float(cfg.get("embedding_min_sim", 0.45))
    out: dict[int, float] = {}
    for c in candidates:
        rid = int(c["id"])
        entry = vec_by_rid.get(rid)
        if not entry:
            continue
        h, vec = entry
        if h != text_hash(str(c.get("content") or "")):
            continue  # 内容改过了，等涓流重嵌
        sim = _cosine(qv, vec)
        if sim >= min_sim:
            out[rid] = round(sim, 4)
    return out


# --------------------------------------------------------------------------
# 状态 / 自检（界面用）
# --------------------------------------------------------------------------


def status() -> dict[str, Any]:
    cfg = _config_snapshot()
    try:
        total = int(db.scalar("SELECT COUNT(*) FROM memories", default=0) or 0)
        with db.ro() as conn:
            dual = embedding_spaces.installed(conn)
            state = conn.execute("SELECT active,building,previous FROM mem_vec_active WHERE kind=?", (_KIND,)).fetchone() if dual else None
        table = 'mem_vec_spaces' if dual else 'mem_vec'
        indexed = int(db.scalar(f"SELECT COUNT(*) FROM {table} WHERE kind=? AND model=?",
                               (_KIND, state[0] if state else _cache_identity(cfg)), default=0) or 0)
    except Exception as exc:
        return {"开了": _enabled(cfg), "模型": str(cfg.get("embedding_model")), "错了": str(exc)[:200]}
    return {
        "开了": _enabled(cfg),
        "通道": _provider(cfg),
        "模型": str(cfg.get("embedding_model")),
        "记忆总数": total,
        "已嵌": indexed,
        "待嵌": max(0, total - indexed),
        "最近报错": _LAST_ERROR,
        "双空间": dual,
        "活动空间": state[0] if state else '',
        "构建空间": state[1] if state else '',
        "回退空间": state[2] if state else '',
    }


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
