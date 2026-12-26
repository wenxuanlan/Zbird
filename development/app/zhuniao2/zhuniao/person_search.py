"""在共享的人物认识里查找。向量只提供线索，不作身份或事实依据。"""

from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
import threading
from contextlib import closing
from typing import NamedTuple

from . import db
from .paths import get_paths
from .textutil import as_list, extract_keywords, norm_text


_LOCK = threading.RLock()
_NAMES = {"姓名", "称呼", "彼此的称呼", "昵称", "平台展示名", "曾用名", "别名", "网名"}
_EXACT = _NAMES | {"生日", "家乡", "常住地"}


def _path():
    return get_paths().data_dir / "person-vectors.sqlite3"


def _pieces(content, room):
    """按段保持上下文。长段优先在完整句后换片；无断句长串保留重叠，避免剪掉否定词。"""
    for p in content.splitlines():
        p = p.strip()
        while len(p) > room:
            end = max(p.rfind(mark, 0, room) for mark in "。！？!?；;") + 1
            yield p[:end or room]
            p = p[end or room - 40:].strip()
        if p:
            yield p


class _Segment(NamedTuple):
    version: int
    text: str
    where_key: str


def _segments(rows):
    """沿用初版的缓存键，换窗口修订只重算变化片段；当前版本和实际来源另行复核。"""
    segments = {}
    for row in rows:
        if not row["current"] or row["title"] in _EXACT or len(row["title"]) > 200:
            continue
        owner = hashlib.sha256(repr((row["first_where_key"], row["uid"], row["id"])).encode()).hexdigest()
        prefix = row["title"] + "："
        for piece in _pieces(row["content"], 900 - len(prefix)):
            if len(piece) < 4:
                continue
            text = prefix + piece
            digest = hashlib.sha256(text.encode()).hexdigest()
            segments[owner, digest] = _Segment(row["version"], text, row["where_key"])
    return segments


def _indexable(conn):
    from . import person_book
    return _segments(person_book.shared_rows(conn))


def sources_current(conn, picked):
    """初发和每一次重试都按当前来源核对本批片段；失效后不能继续传输。"""
    current = _indexable(conn)
    return bool(picked) and all(current.get(key) == part for key, part in picked.items())


def _enabled(cfg):
    from . import embedding
    return cfg.get("person_embedding_enabled") is True and embedding._enabled(cfg)


def _index_snapshot(model):
    from . import embedding
    cfg = embedding._config_snapshot()
    if not _enabled(cfg) or embedding._cache_identity(cfg) != model:
        return None
    with db.ro() as conn:
        conn.execute("BEGIN")
        # 原有 query/index 授权只管原来源，不构成人物正文处理许可。
        if embedding.permissions.safe(conn):
            return None
        return _indexable(conn)


def _decode(dim, blob):
    from . import embedding
    if type(dim) is not int or dim <= 0 or not isinstance(blob, bytes) or len(blob) != dim * 4:
        return None
    vec = embedding._unpack(blob)
    return vec if all(map(math.isfinite, vec)) else None


def _records(conn, current, model):
    """只保留键、版本与有效维度；同文旧版本只能由维护圈按现行来源更新。"""
    if [col[1] for col in conn.execute("PRAGMA table_info(vectors)") if col[5]] != ["owner", "digest"]:
        raise sqlite3.DatabaseError("人物向量主键缺失")
    for owner, digest, version, identity, dim, blob in conn.execute(
            "SELECT owner,digest,version,model,dim,vector FROM vectors"):
        key = owner, digest
        if key not in current or identity != model or _decode(dim, blob) is None:
            dim = None
        yield key, version, dim


def _indexed_count(current, model):
    path = _path()
    try:
        path.stat()
    except FileNotFoundError:
        return 0
    indexed = 0
    dimension = None
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        for key, version, dim in _records(conn, current, model):
            if dim is None or version != current[key].version:
                continue
            if dimension is not None and dimension != dim:
                raise ValueError("人物向量维度不符")
            dimension = dim
            indexed += 1
    return indexed


def coverage(cfg) -> dict:
    """只读盘点现行可索引片段，不沿用维护时的版本提升或普通记忆授权。"""
    from . import embedding, person_book
    total = -1
    try:
        with db.ro() as conn:
            conn.execute("BEGIN")
            if not person_book.installed(conn):
                raise sqlite3.OperationalError("missing person book")
            current = _indexable(conn)
            total = len(current)
            restricted = embedding.permissions.safe(conn)
        mode = "restricted" if restricted else "enabled"
        blocked = total if restricted else 0
        indexed = 0 if restricted else _indexed_count(current, embedding._cache_identity(cfg))
        return dict(state=mode if _enabled(cfg) else "disabled", total=total,
                    indexed=indexed, pending=total - indexed - blocked, excluded=0, blocked=blocked)
    except Exception as exc:
        # 错误时 -1 表示未知，不能把读不到当作待补为零。
        return dict(state="error", total=total, indexed=0, pending=-1, excluded=0, blocked=0,
                    error=type(exc).__name__)


def _sync(current, model, additions=()):
    """维护圈专用。索引不存标题、正文、显示名或任何可展示文本。"""
    from . import embedding
    path = _path()
    if not current and not path.exists():
        return {}
    cached = {}
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS vectors (
            owner TEXT, digest TEXT, version INTEGER, model TEXT, dim INTEGER, vector BLOB,
            PRIMARY KEY(owner, digest))""")
        for key, version, dim in list(_records(conn, current, model)):
            if dim is None:
                conn.execute("DELETE FROM vectors WHERE owner=? AND digest=?", key)
                continue
            if version != current[key].version:
                conn.execute("UPDATE vectors SET version=? WHERE owner=? AND digest=?", (current[key].version, *key))
            cached[key] = dim
        dims = set(cached.values())
        for key, vector in additions:
            dims.add(len(vector))
            if len(dims) != 1:
                raise ValueError("人物向量维度不符")
            packed = embedding._pack(vector)
            if not vector or not all(map(math.isfinite, embedding._unpack(packed))):
                raise ValueError("人物向量无效")
            conn.execute("INSERT OR REPLACE INTO vectors VALUES(?,?,?,?,?,?)",
                         (*key, current[key].version, model, len(vector), packed))
            cached[key] = len(vector)
    return cached


def ensure_indexed(*, batch: int = 0) -> int:
    """只在明确开启时写旁库。网络调用期间不持锁，发布前重新核对正文和权限。"""
    from . import embedding
    if type(batch) is not int or batch < 0:
        raise ValueError("人物索引批量必须为非负整数")
    try:
        cfg = embedding._config_snapshot()
        model = embedding._cache_identity(cfg)
        with _LOCK:
            current = _index_snapshot(model)
            if current is None:
                return 0
            cached = _sync(current, model)
            want = batch or max(1, int(cfg["embedding_batch"]))
            picked = [key for key in current if key not in cached][:want]
        if not picked:
            return 0
        texts = [current[key].text for key in picked]
        vectors = embedding._embed(texts, dict(cfg, _person=True), purpose="index",
                                   source_rows={key: current[key] for key in picked})
        if len(vectors) != len(picked):
            return 0
        with _LOCK:
            live = _index_snapshot(model)
            if live is None:
                return 0
            additions = [(key, vec) for key, vec in zip(picked, vectors) if live.get(key) == current[key]]
            _sync(live, model, additions)
            return len(additions)
    except Exception:
        return 0  # 可重建索引失效不能阻碍本地查阅，也不输出原文或响应。


def _vectors(rows, model):
    path = _path()
    if not path.is_file():
        return {}
    vectors = {}
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        for key, part in _segments(rows).items():
            rec = conn.execute("SELECT dim,vector FROM vectors WHERE owner=? AND digest=? AND version=? AND model=?",
                               (*key, part.version, model)).fetchone()
            if rec and (vec := _decode(*rec)) is not None:
                vectors[key, part.version] = vec
    return vectors


def _aliases(conn, rows, safe):
    names = {row["uid"]: [] for row in rows}
    if safe:
        return names
    for uid, call, nick, display, aliases in conn.execute(
        "SELECT uid,call_name,nickname,name,aliases FROM people WHERE uid IN (SELECT value FROM json_each(?))",
        (json.dumps(list(names)),)
    ):
        names[uid].extend([call, nick, display, *as_list(aliases)])
    for row in rows:
        if row["current"] and row["title"] in _NAMES:
            names[row["uid"]].append(row["content"])
    return {uid: [s for s in candidates if isinstance(s, str) and s.strip()]
            for uid, candidates in names.items()}


def _mentions(query, names):
    """长名先用掉对应位置，保留同名 UID；英文名不能只命中另一个词的中间。"""
    q = norm_text(query)
    owners = {}
    for uid, aliases in names.items():
        for raw in (uid, *aliases):
            name = norm_text(raw)
            if name == q or (raw != uid and len(name) >= 2 and name in q):
                owners.setdefault(name, set()).add(uid)
    matched, named = set(), set()
    for name in sorted(owners, key=len, reverse=True):
        pattern = re.escape(name)
        if name.isascii():
            pattern = rf"(?<![a-z0-9_]){pattern}(?![a-z0-9_])"
        q, count = re.subn(pattern, " ", q)
        if count:
            matched.update(owners[name])
            named.add(name)
    return matched, named


def _snapshot(query, where_key, uid, history):
    from . import embedding, person_book
    with db.ro() as conn:
        conn.execute("BEGIN")
        rows = person_book.rows(conn, where_key=where_key, uid=uid, history=history)
        if not rows:
            return [], set(), False
        try:
            safe = embedding.permissions.safe(conn)
        except Exception:
            safe = True
        names = _aliases(conn, rows, safe)
    matched, named = _mentions(query, names)
    if named:
        rows = [r for r in rows if r["uid"] in matched]
    for r in rows:
        r["name"] = next(iter(names[r["uid"]]), r["uid"])
    return rows, named, not safe


def _semantic(query, rows, where_key, cfg):
    from . import embedding
    model = embedding._cache_identity(cfg)
    vectors = _vectors(rows, model)
    if not vectors:
        return {}
    qv = embedding._embed([query], dict(cfg, _person=True), purpose="query", where_key=where_key)[0]
    live = embedding._config_snapshot()
    if not _enabled(live) or embedding._cache_identity(live) != model:
        return {}
    return {key: embedding._cosine(qv, vec) for key, vec in vectors.items()}


def _rank(rows, query, named, sims, min_sim, *, where_key, history, automatic, uid, limit):
    from . import execution, person_book
    q = norm_text(query).strip("？?。 ")
    # 身份词不是话题。正文里重复写了“小禾”，不能因此让每一栏都命中。
    for name in sorted(named, key=len, reverse=True):
        q = q.replace(name, " ")
    q = q.strip()
    terms = set(extract_keywords(q, limit=64)) - {"喜欢", "一起", "以前", "是谁", "时候", "最近", "今天"}
    shifts = any(word in q for word in ("哪一班", "哪班", "什么班", "班次", "轮班"))
    identity = bool(named) and q in {"", "是谁", "是哪个", "的档案"}
    ctx = execution.current() if automatic else None
    bare_field = q in person_book.FIELDS
    groups = {}
    for row in rows:
        present = bool(ctx and ctx.where_key == where_key and ctx.actor == row["uid"])
        title, body = norm_text(row["title"]), norm_text(row["content"])
        extra = norm_text(row["reason"]) if history else ""
        exact = len(q) >= 2 and (q in body or q in extra or q in title)
        field = (len(title) >= 2 and title in q) or (shifts and title in {"作息", "职业"})
        hits = [w for w in terms if w in body or w in title or w in extra]
        best, excerpt = 0., ""
        if sims:
            for key, part in _segments([row]).items():
                sim = sims.get((key, part.version), 0.)
                if sim > best and sim >= min_sim:
                    best, excerpt = sim, part.text[len(row["title"]) + 1:]
        relevant = bool(field or exact or hits or best or identity)
        if automatic:
            if (uid or named or where_key == "private:" + row["uid"]
                    or (present and (bare_field or q.startswith("我")))):
                relevant = not identity and bool(field or exact or hits or best >= 0.65)
            elif bare_field:
                continue  # “职业”之类的单个栏目不能让整群角色出场，主动工具仍可按栏反查。
            else:
                # 无身份线索时不能靠一个通用栏目或单靠向量把陌生人认成熟人。
                body_hits = sum(w in body and w not in title for w in hits)
                relevant = (exact and q in body) or body_hits >= 2 or (body_hits >= 1 and best >= 0.82)
        score = (2 * field + 1.5 * exact + min(len(hits), 4) * .55 + 2.2 * best
                 + bool(named) + identity + .4 * present) if relevant else 0.
        if not relevant and not history:
            continue
        row["_score"] = round(score, 3)
        if len(row["content"]) > 400:
            row["excerpt"] = excerpt or max(_pieces(row["content"], 400),
                                             key=lambda s: sum(w in norm_text(s) for w in hits))
        groups.setdefault((row["uid"], row["id"]), []).append(row)
    ranked = sorted(groups.values(), key=lambda g: max(r["_score"] for r in g), reverse=True)
    if identity:
        # 裸姓名匹配时先为每个 UID 保留一条候选，避免一人多栏挤掉同名者。
        first, more = {}, []
        for group in ranked:
            owner = group[0]["uid"]
            if owner in first:
                more.append(group)
            else:
                first[owner] = group
        ranked = [*first.values(), *more]
    out = []
    for group in ranked:
        score = max(r["_score"] for r in group)
        if score:
            # 回看旧词也把同一条的现状、修订原因及当时版本放在一起。
            head = max(row["version"] for row in group)
            for row in sorted(group, key=lambda r: (r["version"] == head, r["_score"], r["version"]), reverse=True):
                row["_score"] = score
                out.append(row)
    return out[:limit]


def search(query: str, *, where_key: str, uid: str = "", history: bool = False,
           limit: int = 8, automatic: bool = False) -> list[dict]:
    """先限定身份，再按栏目、词和片段相似度排序；不在聊天路径现建索引。"""
    from . import embedding
    if not query or not query.strip() or limit <= 0:
        return []
    history = history and not automatic
    args = (query, where_key, str(uid or ""), history)
    rows, named, allowed = _snapshot(*args)
    cfg = embedding._config_snapshot()
    sims = {}
    if rows and allowed and _enabled(cfg):
        try:
            sims = _semantic(query, rows, where_key, cfg)
        except Exception:
            pass
        # 即使请求失败，等待期间的修订、撤销和权限收紧也立即生效。
        rows, named, allowed = _snapshot(*args)
    return _rank(rows, query, named, sims if allowed else {}, float(cfg["embedding_min_sim"]),
                 where_key=where_key, history=history, automatic=automatic, uid=uid, limit=limit)
