"""竹鸟2.0 表情包层。

表情包是「像人」的关键道具：文字是骨架，表情是语气。
这一层管四件事：收（导入/扫目录/从群里捡）、挑（按情绪与语境选）、记账（用了/不用了）、
以及「别烦人」的节奏（交给 humanize.face_gate）。

列名严格对齐 db.py 的 faces 表：
    ts_ms, from_who, where_key, summary, emoji_key, emoji_id, package_id,
    local_file, brand, reason, fingerprint, status, score, tags,
    use_count, last_used_ms, dedup

真正的「发出去」由插件层调用消息段完成——这里只负责选和记账，不碰平台接口。
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any, Iterable

from .config import get_config
from .db import bump_stat, one, rows, run, scalar, tx, upsert_dedup
from .media_store import store_media
from .paths import get_paths, media_file
from .textutil import now_ms, truncate

IMAGE_EXT = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"}


def _abs(name: str) -> Path:
    """库里记的光名字 → 素材目录下的真实文件（绝对路径原样）。"""

    return media_file(get_paths().faces_dir, name)


def file_path(local_file: str) -> Path:
    """给外面用的：把账本里的 local_file 还原成真实路径。"""

    return _abs(local_file)


# 状态机：库存 → 用了 / 弃用；「想用」是列表页标记的候选
STATUS_STOCK = "库存"
STATUS_USED = "用了"
STATUS_DROP = "弃用"

# 情绪 → 关键词（给没有人工标签的表情包兜底打标）
EMOTION_HINTS: dict[str, tuple[str, ...]] = {
    "开心": ("笑", "哈哈", "乐", "开", "happy", "xd", "haha", "耶", "好耶", "妙", "鼓掌"),
    "无语": ("无语", "无奈", "emmm", "emm", "汗", "沉默", "草", "麻了"),
    "疑惑": ("问号", "懵", "what", "啊这", "疑惑", "不解"),
    "生气": ("怒", "气", "凶", "打", "刀", "骂", "哼", "鄙视"),
    "委屈": ("哭", "委屈", "难受", "呜呜", "泪", "崩", "可怜"),
    "得意": ("得意", "嚣张", "牛", "强", "6", "酷", "装", "斜眼"),
    "害羞": ("害羞", "脸红", "羞", "捂脸", "啊啊啊"),
    "打招呼": ("hi", "hello", "你好", "招手", "早", "晚安", "再见", "拜拜"),
    "累了": ("困", "睡", "累", "摆烂", "躺", "摸鱼", "发呆"),
    "认真": ("认真", "点头", "yes", "ok", "行", "收到", "记下了"),
    "吃饭": ("吃", "饭", "饿", "奶茶", "干饭"),
    "爱心": ("爱心", "比心", "喜欢", "爱你", "猫猫", "抱"),
}

# 语境 → 情绪（从对方这句话判断该配什么表情）
CONTEXT_RULES: tuple[tuple[str, str], ...] = (
    ("哈哈", "开心"), ("笑死", "开心"), ("好耶", "开心"), ("厉害", "得意"), ("牛逼", "得意"),
    ("?", "疑惑"), ("？", "疑惑"), ("为什么", "疑惑"), ("什么鬼", "疑惑"),
    ("无语", "无语"), ("离谱", "无语"), ("服了", "无语"),
    ("气死", "生气"), ("滚", "生气"), ("烦", "生气"),
    ("累", "累了"), ("困", "累了"), ("睡", "累了"), ("摆烂", "累了"),
    ("哭", "委屈"), ("难过", "委屈"), ("呜", "委屈"),
    ("你好", "打招呼"), ("在吗", "打招呼"), ("早", "打招呼"), ("晚安", "打招呼"),
    ("收到", "认真"), ("好的", "认真"), ("知道了", "认真"),
    ("吃", "吃饭"), ("饿", "吃饭"), ("奶茶", "吃饭"),
    ("爱你", "爱心"), ("喜欢", "爱心"), ("抱抱", "爱心"),
)


# --------------------------------------------------------------------------
# 收
# --------------------------------------------------------------------------


def _hash_file(path: Path) -> str:
    h = hashlib.sha256()
    try:
        with path.open("rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
    except OSError:
        return ""
    return h.hexdigest()[:32]


def _guess_emotion(stem: str, tags: str = "") -> str:
    blob = f"{stem} {tags}".lower()
    for emotion, keys in EMOTION_HINTS.items():
        if any(k.lower() in blob for k in keys):
            return emotion
    return "其他"


def _store(src: Path) -> Path:
    """把外部图片复制进竹鸟自己的素材目录（统一管理，原文件删了也不影响）。"""

    return store_media(src, get_paths().faces_dir)


def add(
    src: str | Path,
    *,
    from_who: str = "",
    where_key: str = "",
    summary: str = "",
    tags: str = "",
    brand: str = "",
    reason: str = "",
    emotion: str = "",
    emoji_key: str = "",
    emoji_id: str = "",
    package_id: str = "",
    status: str = STATUS_STOCK,
    fingerprint: str = "",
    score: float = 0.0,
    copy: bool = True,
) -> int:
    """收一张表情包。返回 id（已存在则返回已有 id，重复不会入库）。"""

    p = Path(src)
    if not p.exists() or not p.is_file() or p.suffix.lower() not in IMAGE_EXT:
        return 0
    stored = _store(p) if copy else p
    fp = fingerprint or _hash_file(stored)
    if not fp:
        return 0
    exist = one("SELECT id FROM faces WHERE dedup=?", (fp,))
    if exist:
        return int(exist["id"])
    emo = emotion or _guess_emotion(p.stem, tags)
    all_tags = ",".join(sorted({t.strip() for t in (f"{emo},{tags},{p.stem}").split(",") if t.strip()}))
    with tx() as conn:
        cur = conn.execute(
            "INSERT INTO faces(ts_ms, from_who, where_key, summary, tags, brand, reason, "
            "emoji_key, emoji_id, package_id, local_file, fingerprint, status, score, dedup) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                now_ms(), from_who, where_key, truncate(summary, 120, ""), all_tags, brand,
                truncate(reason, 200, ""), emoji_key, emoji_id, package_id, str(stored), fp,
                status, float(score), fp,
            ),
        )
        fid = int(cur.lastrowid or 0)
    if fid:
        bump_stat("faces")
    return fid


def scan_dir(folder: str | Path | None = None, *, limit: int = 5000, tags: str = "") -> dict[str, int]:
    """扫一个目录，把里面的图片全收进来（递归）。默认扫 data/inbox/faces。"""

    root = Path(folder) if folder else get_paths().faces_import_dir
    stat = {"目录": 0, "新增": 0, "重复": 0, "跳过": 0}
    if not root.exists():
        return stat
    stat["目录"] = 1
    n = 0
    for f in sorted(root.rglob("*")):
        if n >= limit:
            break
        if not f.is_file() or f.suffix.lower() not in IMAGE_EXT:
            continue
        n += 1
        if add(f, tags=tags):
            stat["新增"] += 1
        else:
            stat["跳过"] += 1
    return stat


def remember_from_chat(
    src: str | Path,
    *,
    from_who: str,
    where_key: str,
    summary: str = "",
    reason: str = "",
    emoji_key: str = "",
    brand: str = "",
    score: float = 0.0,
) -> int:
    """从群里捡一张表情包（1.0 的 collectStickers 行为）。"""

    return add(
        src,
        from_who=from_who,
        where_key=where_key,
        summary=summary,
        reason=reason,
        emoji_key=emoji_key,
        brand=brand or "群友给的",
        score=score,
        status=STATUS_STOCK,
    )


# --------------------------------------------------------------------------
# 挑
# --------------------------------------------------------------------------


def emotion_of_context(context: str, *, default: str = "") -> str:
    """从对方这句话判断当前气氛。"""

    text = context or ""
    for key, emotion in CONTEXT_RULES:
        if key in text:
            return emotion
    return default


def pick(
    emotion: str = "",
    *,
    tags: Iterable[str] = (),
    where_key: str = "",
    avoid_recent: int = 3,
    strict: bool = False,
) -> dict[str, Any] | None:
    """挑一张表情包。优先情绪命中 > 标签命中 > 用得最少的库存。"""

    recent = {
        str(r["local_file"])
        for r in rows(
            "SELECT local_file FROM faces WHERE where_key=? AND status=? ORDER BY last_used_ms DESC LIMIT ?",
            (where_key, STATUS_USED, max(0, avoid_recent)),
        )
    }
    cands = rows(
        "SELECT * FROM faces WHERE status IN (?,?) ORDER BY use_count ASC, ts_ms DESC LIMIT 200",
        (STATUS_STOCK, STATUS_USED),
    )
    if not cands:
        return None
    tagset = {t.lower() for t in tags if t}
    scored: list[tuple[float, dict[str, Any]]] = []
    for c in cands:
        s = float(c["score"] or 0) * 0.5
        ctags = {t.lower() for t in str(c["tags"] or "").split(",") if t}
        if emotion and emotion in ctags:
            s += 10
        s += 3 * len(tagset & ctags)
        if str(c["local_file"]) in recent:
            s -= 8
        if str(c["status"]) == STATUS_USED:
            s -= 0.5
        if not _abs(c["local_file"]).exists():
            s -= 50  # 文件没了，别再挑它
        scored.append((s, c))
    scored.sort(key=lambda x: (-x[0], int(x[1]["use_count"] or 0)))
    best_score, best = scored[0]
    if best_score < -10:
        return None
    if strict and best_score <= 0:
        return None  # 没有合适的就别硬发
    return best


def face_for_reply(context: str, *, where_key: str = "") -> dict[str, Any] | None:
    """给一段语境选表情包（含情绪判定）。"""

    emotion = emotion_of_context(context)
    picked = pick(emotion, where_key=where_key)
    if picked:
        return {**picked, "match": emotion or "随机"}
    return None


def mark_used(face_id: int, where_key: str = "") -> None:
    with tx() as conn:
        if where_key:
            conn.execute(
                "UPDATE faces SET status=?, where_key=?, use_count=use_count+1, last_used_ms=? WHERE id=?",
                (STATUS_USED, where_key, now_ms(), int(face_id)),
            )
        else:
            conn.execute(
                "UPDATE faces SET status=?, use_count=use_count+1, last_used_ms=? WHERE id=?",
                (STATUS_USED, now_ms(), int(face_id)),
            )
    bump_stat("faces")


def mark_rejected(face_id: int, reason: str = "") -> None:
    with tx() as conn:
        conn.execute(
            "UPDATE faces SET status=?, reason=? WHERE id=?",
            (STATUS_DROP, truncate(reason, 200, ""), int(face_id)),
        )


def set_score(face_id: int, score: float, *, note: str = "") -> None:
    """她给这张图打分（挑过之后的反馈，也是「品味」的来源）。"""

    note = truncate(str(note or ""), 200, "")
    with tx() as conn:
        if note:
            conn.execute(
                "UPDATE faces SET score=?, reason=CASE WHEN reason='' THEN ? ELSE reason || ' / ' || ? END "
                "WHERE id=?",
                (float(score), note, note, int(face_id)),
            )
        else:
            conn.execute("UPDATE faces SET score=? WHERE id=?", (float(score), int(face_id)))


def remove(face_id: int, *, delete_file: bool = True) -> bool:
    """彻底扔一张（主人说「这个不好」时用）。"""

    row = one("SELECT local_file FROM faces WHERE id=?", (int(face_id),))
    if not row:
        return False
    if delete_file:
        try:
            f = _abs(row["local_file"])
            if f.exists() and f.is_file():
                f.unlink()
        except OSError:
            pass
    with tx() as conn:
        conn.execute("DELETE FROM faces WHERE id=?", (int(face_id),))
    return True


# --------------------------------------------------------------------------
# 看
# --------------------------------------------------------------------------


def library(
    *,
    emotion: str = "",
    status: str = "",
    keyword: str = "",
    limit: int = 200,
    offset: int = 0,
) -> list[dict[str, Any]]:
    """列表页数据（界面用）。"""

    where: list[str] = []
    args: list[Any] = []
    if emotion:
        where.append("tags LIKE ?")
        args.append(f"%{emotion}%")
    if status:
        where.append("status=?")
        args.append(status)
    if keyword:
        where.append("(summary LIKE ? OR tags LIKE ? OR reason LIKE ? OR brand LIKE ?)")
        args.extend([f"%{keyword}%"] * 4)
    sql = "SELECT * FROM faces"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY use_count DESC, ts_ms DESC LIMIT ? OFFSET ?"
    args.extend([int(limit), int(offset)])
    out = rows(sql, tuple(args))
    for r in out:
        r["exists"] = _abs(r["local_file"]).exists()
    return out


def stats() -> dict[str, Any]:
    total = int(scalar("SELECT COUNT(*) FROM faces", default=0) or 0)
    used = int(scalar("SELECT COUNT(*) FROM faces WHERE use_count>0", default=0) or 0)
    dropped = int(scalar("SELECT COUNT(*) FROM faces WHERE status=?", (STATUS_DROP,), default=0) or 0)
    by_tag = rows("SELECT tags, COUNT(*) AS n FROM faces GROUP BY tags ORDER BY n DESC LIMIT 20")
    top = rows("SELECT local_file, use_count, tags FROM faces WHERE use_count>0 ORDER BY use_count DESC LIMIT 10")
    return {
        "总数": total,
        "用过的": used,
        "弃用": dropped,
        "库存率": f"{(total - used) / total:.0%}" if total else "—",
        "按标签": {str(r["tags"] or "未分类").split(",")[0]: r["n"] for r in by_tag},
        "最常用": [(Path(str(t["local_file"])).name, t["use_count"]) for t in top],
        "素材目录": str(get_paths().faces_dir),
        "导入目录": str(get_paths().faces_import_dir),
    }


def empty() -> bool:
    return int(scalar("SELECT COUNT(*) FROM faces", default=0) or 0) == 0


def cleanup_broken() -> int:
    """清理文件已经不在了的记录（换电脑/删文件后）。

    两道保险，防止「找不到文件」被误判成「文件没了」把整库删空
    （2026-10-18 真丢过 100 张）：素材目录不存在、或目录里一张图都没有时，
    一律不动手，只报 0。
    """

    folder = get_paths().faces_dir
    if not folder.exists():
        return 0
    if not any(f.is_file() and f.suffix.lower() in IMAGE_EXT for f in folder.iterdir()):
        return 0
    n = 0
    for r in rows("SELECT id, local_file FROM faces"):
        if not _abs(r["local_file"]).exists():
            with tx() as conn:
                conn.execute("DELETE FROM faces WHERE id=?", (int(r["id"]),))
            n += 1
    return n


def dedup_existing() -> int:
    """按指纹合并历史重复（老数据导入后跑一次）。"""

    dups = rows(
        "SELECT fingerprint, COUNT(*) AS n FROM faces WHERE fingerprint<>'' "
        "GROUP BY fingerprint HAVING n>1"
    )
    removed = 0
    for d in dups:
        ids = [int(r["id"]) for r in rows("SELECT id FROM faces WHERE fingerprint=? ORDER BY id", (d["fingerprint"],))]
        for fid in ids[1:]:
            with tx() as conn:
                conn.execute("DELETE FROM faces WHERE id=?", (fid,))
            removed += 1
    return removed
