"""竹鸟2.0 图库层：她自己攒的图。

与表情包（faces）的区别：
- faces 是「语气道具」，短小、带情绪，用来配话；
- gallery 是「她收藏的东西」，可以是照片、截图、梗图、她画/找来的图，用来分享和回忆。

列名对齐 db.py 的 gallery 表：ts_ms, file, from_who, reason, kind, size, sha256, tags, dedup
"""

from __future__ import annotations

from pathlib import Path
import stat
from typing import Any

from .db import bump_stat, one, rows, scalar, tx
from .media_store import store_media
from .paths import get_paths, media_file
from .textutil import file_sha256, now_ms, truncate

IMAGE_EXT = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".svg"}


def _abs(name: str) -> Path:
    """库里记的光名字 → 图库目录下的真实文件（绝对路径原样）。"""

    return media_file(get_paths().gallery_dir, name)


def _file_info(name: str) -> dict[str, Any]:
    try:
        info = _abs(name).stat()
    except (FileNotFoundError, NotADirectoryError):
        pass
    except OSError:
        return dict(exists=None, file_state="unavailable", file_version="", size=0)
    else:
        if stat.S_ISREG(info.st_mode):
            return dict(exists=True, file_state="available",
                        file_version=f"{info.st_mtime_ns}-{info.st_size}", size=info.st_size)
    return dict(exists=False, file_state="missing", file_version="", size=0)


def _store(src: Path) -> Path:
    return store_media(src, get_paths().gallery_dir)


def add(
    src: str | Path,
    *,
    from_who: str = "",
    reason: str = "",
    kind: str = "图",
    tags: str = "",
    copy: bool = True,
) -> int:
    """收一张图进图库。重复（同 sha256）返回已有 id。"""

    p = Path(src)
    if not p.exists() or not p.is_file():
        return 0
    stored = _store(p) if copy else p
    try:
        sha = file_sha256(stored)
    except OSError:
        return 0
    exist = one("SELECT id FROM gallery WHERE dedup=?", (sha,))
    if exist:
        return int(exist["id"])
    try:
        size = stored.stat().st_size
    except OSError:
        size = 0
    with tx() as conn:
        cur = conn.execute(
            "INSERT INTO gallery(ts_ms, file, from_who, reason, kind, size, sha256, tags, dedup) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (now_ms(), str(stored), from_who, truncate(reason, 300, ""), kind, size, sha, tags, sha),
        )
        gid = int(cur.lastrowid or 0)
    if gid:
        bump_stat("faces")
    return gid


def scan_dir(folder: str | Path | None = None, *, limit: int = 5000) -> dict[str, int]:
    """扫目录入图库。默认 data/inbox/gallery。"""

    root = Path(folder) if folder else get_paths().gallery_import_dir
    stat = {"目录": 0, "新增": 0, "跳过": 0}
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
        if add(f, kind="导入"):
            stat["新增"] += 1
        else:
            stat["跳过"] += 1
    return stat


def get(gid: int) -> dict[str, Any] | None:
    return one("SELECT * FROM gallery WHERE id=?", (int(gid),))


def listing(*, kind: str = "", keyword: str = "", limit: int = 100, offset: int = 0) -> list[dict[str, Any]]:
    where: list[str] = []
    args: list[Any] = []
    if kind:
        where.append("kind=?")
        args.append(kind)
    if keyword:
        where.append("(reason LIKE ? OR tags LIKE ? OR file LIKE ?)")
        args.extend([f"%{keyword}%"] * 3)
    sql = "SELECT * FROM gallery"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY ts_ms DESC LIMIT ? OFFSET ?"
    args.extend([int(limit), int(offset)])
    out = rows(sql, tuple(args))
    for r in out:
        info = _file_info(r["file"])
        info.pop("size")
        r.update(info)
    return out


def recent(limit: int = 12) -> list[dict[str, Any]]:
    return rows("SELECT * FROM gallery ORDER BY ts_ms DESC LIMIT ?", (limit,))


def remove(gid: int, *, delete_file: bool = False) -> bool:
    row = get(gid)
    if not row:
        return False
    if delete_file:
        try:
            f = _abs(row["file"])
            if f.exists() and f.is_file():
                f.unlink()
        except OSError:
            pass
    with tx() as conn:
        conn.execute("DELETE FROM gallery WHERE id=?", (int(gid),))
    return True


def stats() -> dict[str, Any]:
    total = int(scalar("SELECT COUNT(*) FROM gallery", default=0) or 0)
    counts = dict(available=0, missing=0, unavailable=0)
    size = 0
    for row in rows("SELECT file FROM gallery"):
        info = _file_info(row["file"])
        counts[info["file_state"]] += 1
        size += info["size"]
    by_kind = rows("SELECT kind, COUNT(*) AS n FROM gallery GROUP BY kind ORDER BY n DESC")
    return {
        "总数": total,
        "可用": counts["available"],
        "缺失": counts["missing"],
        "不可访问": counts["unavailable"],
        "占用": f"{size / 1024 / 1024:.1f} MB",
        "分类": {str(r["kind"]): r["n"] for r in by_kind},
        "目录": str(get_paths().gallery_dir),
    }


def cleanup_broken() -> int:
    """清掉文件已经不在了的记录。两道保险同 faces.cleanup_broken。"""

    folder = get_paths().gallery_dir
    if not folder.exists():
        return 0
    if not any(f.is_file() and f.suffix.lower() in IMAGE_EXT for f in folder.iterdir()):
        return 0
    n = 0
    for r in rows("SELECT id, file FROM gallery"):
        if not _abs(r["file"]).exists():
            with tx() as conn:
                conn.execute("DELETE FROM gallery WHERE id=?", (int(r["id"]),))
            n += 1
    return n
