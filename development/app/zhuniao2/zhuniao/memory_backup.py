"""记忆全量备份：每两天一份独立自包含目录，可校验、可追溯、可恢复。

与用户指令一一对应的设计：

- 库用 ``mode=ro`` 的 ``sqlite3.Connection.backup`` 取一致快照（含已提交的 WAL），
  不 checkpoint、不写源库、不引用离线整包迁移（那个要求停写）。
- 媒体按源路径复制进 bundle，manifest 记「源路径 → bundle 内路径」，不改库里存的路径。
- 缺项、复制中变动的文件一律写进 ``manifest.missing``；该次备份不标 complete，
  也不推进成功时钟（成功只由 ``complete=true`` 的 manifest 权威认定）。
- 采集正常结束并发布即推进 48h 周期（可有缺项）；未完成/发布失败才短退避。
- 每次一个「时间-uuid」目录，先在同根 ``.partial-`` 目录里做，成功后原子 rename；
  失败目录保留，不删任何历史备份。
- import 无 IO、不起线程、不联网；调度由外部心跳调 ``run_if_due()``（进程内锁防重入）。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import threading
import time
import uuid
from contextlib import closing
from pathlib import Path

INTERVAL_MS = 48 * 3600 * 1000      # 每两天一次
RETRY_MS = 5 * 60 * 1000            # 采集未完成/发布失败短退避，心跳不会忙循环
TIMEOUT_S = 600.0                   # 单次备份总时限
# 人设/规矩：persona.py:190-213 在文件缺失时会自动落一份默认值，所以「没有这个文件」
# 不等于丢数据 —— 只记 optional_absent，绝不让它把备份永久钉在 incomplete 上。
CONFIG_FILES = ("persona.md", "master_rules.md")
# 明确不备份：密钥配置、日志、下载/缓存/工作区、运行环境。
EXCLUDED = (
    "config/zhuniao.toml", "config/model-profiles.dpapi", "config/*.bak",
    "logs/", "data/cache/", "data/filebox/", "data/tmp/", "data/stand/",
    "data/exports/", "downloads/", "plugins/", "environment/",
)

_LOCK = threading.Lock()
_LAST_ATTEMPT_MS: int | None = None     # 上一次尝试结束时刻（调用方时钟），失败退避用


# ---------------------------------------------------------------- 路径与杂项

def backup_root() -> Path:
    """备份根：get_paths().root/backups/memory（独立于下载工作区与数据源）。"""
    from .paths import get_paths

    return get_paths().root / "backups" / "memory"


def _now_ms() -> int:
    return int(time.time() * 1000)


def _deadline(seconds: float):
    end = time.monotonic() + seconds

    def check() -> None:
        if time.monotonic() >= end:
            raise TimeoutError("memory backup deadline exceeded")

    return check


def _noop_check() -> None:
    return None


def _hash_file(path: Path, check=_noop_check) -> dict:
    digest = hashlib.sha256()
    size = 0
    with Path(path).open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            check()
            size += len(chunk)
            digest.update(chunk)
    return {"size": size, "sha256": digest.hexdigest()}


def _stable_copy(source: Path, target: Path, check) -> dict:
    """复制 + 双向 hash：源在复制中被改动就报错，不留半边文件。"""
    source, target = Path(source), Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    before = source.stat()
    original = _hash_file(source, check)
    with source.open("rb") as reader, target.open("xb") as writer:
        while chunk := reader.read(1024 * 1024):
            check()
            writer.write(chunk)
    after = source.stat()
    copied = _hash_file(target, check)
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns) or copied != original:
        raise ValueError("source changed during copy")
    return copied


def _copy_file(source: Path, stage: Path, rel: str, manifest: dict, check,
               fail_note: str = "") -> bool:
    target = stage / rel
    try:
        manifest["entries"][rel] = _stable_copy(source, target, check)
        return True
    except TimeoutError:
        raise
    except (OSError, ValueError) as exc:
        try:
            target.unlink()             # 只删自己刚写的半成品
        except OSError:
            pass
        manifest["missing"].append(f"{fail_note or rel} ({type(exc).__name__}: {exc})")
        return False


def _reject_links(path: Path) -> os.stat_result:
    """知识路径逐级 lstat：先拒绝祖先链接，再检查子项，不解析链接目标。"""
    for part in reversed((path, *path.parents)):
        info = part.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise OSError(f"knowledge link/reparse point refused: {part}")
    return info


def _copy_tree(source: Path, stage: Path, prefix: str, manifest: dict, check,
               *, reject_links: bool = False) -> int:
    """整目录带走。遍历出错必须抛出：静默漏掉一个目录会被包装成「完整备份」。"""
    copied = 0
    source = Path(source)
    if reject_links and not stat.S_ISDIR(_reject_links(source).st_mode):
        raise NotADirectoryError(str(source))

    def fail(exc: OSError) -> None:
        raise exc

    for folder, dirs, files in os.walk(source, onerror=fail):
        if reject_links:
            check()
            _reject_links(Path(folder))
            for name in dirs + files:
                info = _reject_links(Path(folder) / name)
                if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
                    raise OSError(f"knowledge special file refused: {Path(folder) / name}")
        dirs.sort()                              # 顺序稳定，便于比对
        for name in sorted(files):
            path = Path(folder) / name
            rel = f"{prefix}/{path.relative_to(source).as_posix()}"
            if _copy_file(path, stage, rel, manifest, check):
                copied += 1
    return copied


def _write_json(path: Path, data: dict) -> None:
    with Path(path).open("w", encoding="utf-8", newline="\n") as stream:
        json.dump(data, stream, ensure_ascii=False, indent=1, sort_keys=True)
        stream.flush()
        os.fsync(stream.fileno())


# ---------------------------------------------------------------- 数据库快照

def _snapshot_db(source: Path, target: Path, check) -> dict:
    target.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(Path(source).as_uri() + "?mode=ro", uri=True)) as src:
        with closing(sqlite3.connect(str(target))) as dst:
            # progress 返回 None 继续；抛异常即中止（副本作废，源库只读不受影响）
            src.backup(dst, pages=256, progress=lambda *_: check(), sleep=0.05)
            # 只对快照副本收口：不留 -wal/-shm 尾巴
            dst.execute("PRAGMA journal_mode=DELETE")
    check()
    return _db_info(target)


def _db_info(path: Path) -> dict:
    path = Path(path)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as conn:
        conn.execute("PRAGMA trusted_schema=OFF")
        verdict = conn.execute("PRAGMA integrity_check").fetchall()
        if verdict != [("ok",)]:
            raise ValueError(f"integrity_check failed: {verdict[:1]}")
        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        tables = [row[0] for row in conn.execute(
            "SELECT name FROM sqlite_schema WHERE type = 'table' ORDER BY name")]
        rows = {}
        for name in tables:
            quoted = '"' + str(name).replace('"', '""') + '"'
            rows[name] = int(conn.execute(f"SELECT COUNT(*) FROM {quoted}").fetchone()[0])
    return {"user_version": version, "tables": tables, "rows": rows, "size": path.stat().st_size}


def _table_columns(conn) -> dict[str, set[str]]:
    """快照里真实存在的表与列。真读不到就抛，不能静默当成「没有」。"""
    columns: dict[str, set[str]] = {}
    for (name,) in conn.execute("SELECT name FROM sqlite_schema WHERE type = 'table'"):
        quoted = '"' + str(name).replace('"', '""') + '"'
        columns[str(name)] = {str(row[1]) for row in conn.execute(f"PRAGMA table_info({quoted})")}
    return columns


def _archive_refs(db: Path) -> tuple[list[str], list[str]]:
    """快照内 work_context 索引点名的归档文件（bundle 相对路径）+ 索引读不懂的缺项。"""
    refs: list[str] = []
    problems: list[str] = []
    with closing(sqlite3.connect(Path(db).as_uri() + "?mode=ro", uri=True)) as conn:
        conn.execute("PRAGMA trusted_schema=OFF")
        if "meta" not in _table_columns(conn):
            return refs, problems           # 老库没有 meta：本来就没有归档索引
        rows = conn.execute(
            "SELECT key, value FROM meta WHERE key LIKE 'work_context:%'").fetchall()
    for key, value in rows:
        if not re.fullmatch(r"work_context:[0-9a-f]{64}", str(key)):
            continue                    # append 回执不是状态 JSON；仍随完整 DB 备份
        where = f"meta[{key}]"
        try:
            state = json.loads(value)
        except (TypeError, ValueError):
            problems.append(f"{where} (work_context index is not valid JSON)")
            continue
        if not isinstance(state, dict):
            problems.append(f"{where} (work_context index is not an object)")
            continue
        part = str(key).split(":", 1)[-1]
        for archive in state.get("archives") or []:
            if not isinstance(archive, dict):
                problems.append(f"{where} (archive index entry is not an object)")
                continue
            name = archive.get("file")
            if name in (None, ""):
                if "messages" not in archive:
                    problems.append(f"{where} (archive index entry has neither file nor messages)")
                continue                    # 只有内嵌消息的老格式，不需要文件
            safe = str(name).replace("\\", "/").rsplit("/", 1)[-1]
            if not isinstance(name, str) or not part or name != safe or ".." in name:
                problems.append(f"{where} (archive file name {name!r} unusable)")
                continue
            refs.append(f"data/context-archives/{part}/{safe}")
    return refs, problems


def _media_refs(db: Path) -> list[tuple[str, int, str, str]]:
    """快照里 faces.local_file / gallery.file 的本地媒体引用。"""
    refs: list[tuple[str, int, str, str]] = []
    with closing(sqlite3.connect(Path(db).as_uri() + "?mode=ro", uri=True)) as conn:
        conn.execute("PRAGMA trusted_schema=OFF")
        columns = _table_columns(conn)
        for table, column in (("faces", "local_file"), ("gallery", "file")):
            if column not in columns.get(table, ()):
                continue                    # 老库没这张表/这列：不算缺项
            rows = conn.execute(f"SELECT id, {column} FROM {table} ORDER BY id").fetchall()
            for rid, stored in rows:
                if isinstance(stored, str) and stored.strip():
                    refs.append((table, int(rid), column, stored.strip()))
    return refs


def _bundle_rel(table: str, source: Path, paths) -> str:
    folder = paths.faces_dir if table == "faces" else paths.gallery_dir
    try:
        inner = Path(source).relative_to(folder).as_posix()
    except ValueError:
        inner = ""
    if inner and ".." not in Path(inner).parts:
        return f"media/{table}/{inner}"
    suffix = Path(source).suffix.lower()
    if not (1 < len(suffix) <= 17 and suffix[1:].isalnum()):
        suffix = ""
    tag = hashlib.sha256(os.path.normcase(str(source)).encode("utf-8")).hexdigest()[:16]
    return f"media/{table}/external/{tag}{suffix}"


def _copy_media(snapshot: Path, stage: Path, manifest: dict, check) -> None:
    from .paths import get_paths, media_file

    paths = get_paths()
    folders = {"faces": paths.faces_dir, "gallery": paths.gallery_dir}
    seen: dict[str, str] = {}
    for table, rid, column, stored in _media_refs(snapshot):
        source = media_file(folders[table], stored)
        entry = {"table": table, "id": rid, "column": column, "stored": stored,
                 "source": str(source), "bundle": "", "size": 0, "sha256": ""}
        key = os.path.normcase(str(source))
        rel = seen.get(key, "")
        if not rel:
            rel = _bundle_rel(table, source, paths)
            note = f"{rel} (local media {table}.{column}={stored} unavailable)"
            if not source.is_file():
                manifest["missing"].append(note)
                rel = ""
            elif _copy_file(source, stage, rel, manifest, check, note):
                seen[key] = rel
            else:
                rel = ""
        if rel:
            meta = manifest["entries"].get(rel) or {}
            entry.update(bundle=rel, size=int(meta.get("size") or 0),
                         sha256=str(meta.get("sha256") or ""))
        manifest["media"].append(entry)


# ---------------------------------------------------------------- 一次完整备份

def _collect(stage: Path, manifest: dict, check) -> None:
    from .db import db_path
    from .paths import get_paths

    paths = get_paths()

    main = Path(db_path())
    snapshot = stage / "data" / "zhuniao.db"
    if main.is_file():
        info = _snapshot_db(main, snapshot, check)
        info["source"] = str(main)          # 现场库位置（db_path() 可能被 bind_db 改过）
        manifest["databases"]["data/zhuniao.db"] = info
        manifest["entries"]["data/zhuniao.db"] = _hash_file(snapshot, check)
    else:
        manifest["missing"].append("data/zhuniao.db (main database missing)")

    study = paths.data_dir / "study.db"
    if study.is_file():
        try:
            same = main.is_file() and os.path.samefile(study, main)
        except OSError:
            same = False
        if same:
            manifest["databases"]["data/study.db"] = {"skipped": "same file as main database"}
        else:
            info = _snapshot_db(study, stage / "data" / "study.db", check)
            info["source"] = str(study)
            manifest["databases"]["data/study.db"] = info
            manifest["entries"]["data/study.db"] = _hash_file(stage / "data" / "study.db", check)

    # 迁移 ledger 是不可重建状态；索引与向量 SQLite 只是缓存，不采集。
    ledger_rel = "data/knowledge-migrations.sqlite3"
    ledger = paths.data_dir / "knowledge-migrations.sqlite3"
    try:
        ledger_info = ledger.stat()
    except FileNotFoundError:
        manifest["optional_absent"].append(ledger_rel)
    else:
        if not stat.S_ISREG(ledger_info.st_mode):
            raise OSError(f"knowledge ledger is not a regular file: {ledger}")
        target = stage / ledger_rel
        info = _snapshot_db(ledger, target, check)
        info["source"] = str(ledger)
        manifest["databases"][ledger_rel] = info
        manifest["entries"][ledger_rel] = _hash_file(target, check)

    # 权威 Markdown（含目录.md）；只允许不存在，不把访问错误当作缺失。
    knowledge = paths.knowledge_dir
    try:
        _reject_links(knowledge)
    except FileNotFoundError:
        manifest["optional_absent"].append("knowledge/")
    else:
        manifest["stats"]["knowledge"] = _copy_tree(
            knowledge, stage, "knowledge", manifest, check, reject_links=True)

    keywords = paths.memory_keywords_file
    keywords_rel = "workspace/记忆库关键词.md"
    try:
        keywords_info = _reject_links(keywords)
    except FileNotFoundError:
        manifest["optional_absent"].append(keywords_rel)
    else:
        if not stat.S_ISREG(keywords_info.st_mode):
            raise OSError(f"memory keywords is not a regular file: {keywords}")
        _copy_file(keywords, stage, keywords_rel, manifest, check)

    from . import method_guides
    for path, relative, version in method_guides.backup_files():
        check()
        if _copy_file(path, stage, relative, manifest, check):
            if version and manifest["entries"][relative]["sha256"] != version:
                manifest["missing"].append(f"{relative} (guide version mismatch)")

    # 外部记忆目录：整目录带走，目录里多出来的文件也一起（不止索引点名的）
    archives = paths.data_dir / "context-archives"
    if archives.is_dir():
        manifest["stats"]["archives"] = _copy_tree(
            archives, stage, "data/context-archives", manifest, check)
    mirror = paths.mirror_dir
    if mirror.is_dir():
        manifest["stats"]["mirror"] = _copy_tree(mirror, stage, "data/mirror", manifest, check)

    for name in CONFIG_FILES:
        rel = f"config/{name}"
        source = paths.config_dir / name
        if source.is_file():
            _copy_file(source, stage, rel, manifest, check)
        else:
            manifest["optional_absent"].append(rel)

    if snapshot.is_file():
        refs, problems = _archive_refs(snapshot)
        manifest["missing"].extend(problems)
        for rel in refs:
            if rel not in manifest["entries"]:
                manifest["missing"].append(f"{rel} (archive referenced by snapshot meta)")
        _copy_media(snapshot, stage, manifest, check)


def _run(now_ms: int) -> dict:
    root = backup_root()
    root.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(now_ms / 1000))
    name = f"{stamp}-{uuid.uuid4().hex[:8]}"
    stage = root / f".partial-{name}"
    stage.mkdir()
    manifest = {
        "format": 1,
        "kind": "memory-full",
        "complete": False,
        "started_ms": now_ms,
        "finished_ms": None,
        "root_name": name,
        "databases": {},
        # 主库与 study.db 各自一致，但不同库之间不构成原子（明确写出来，别让人误读）
        "cross_db_atomic": False,
        "media": [],
        "entries": {},
        "missing": [],
        "optional_absent": [],
        "excluded": list(EXCLUDED),
        "error": "",
        "stats": {},
    }
    check = _deadline(TIMEOUT_S)
    try:
        _collect(stage, manifest, check)
    except TimeoutError:
        manifest["error"] = "timeout"
    except Exception as exc:                     # 单次失败不影响下一轮，也不删半成品
        manifest["error"] = f"{type(exc).__name__}: {exc}"[:300]
    manifest["complete"] = not manifest["missing"] and not manifest["error"]
    # 完成时刻 = 调用方时钟 + 真实耗时（注入时钟的测试也自洽）；失败退避也从这里算
    manifest["finished_ms"] = now_ms + int((time.monotonic() - started) * 1000)
    finished = manifest["finished_ms"]
    stats = dict(manifest["stats"])
    stats.update({
        "files": len(manifest["entries"]),
        "bytes": sum(int(meta.get("size") or 0) for meta in manifest["entries"].values()),
        "tables": sum(len(info.get("rows") or {}) for info in manifest["databases"].values()),
        "rows": sum(sum((info.get("rows") or {}).values())
                    for info in manifest["databases"].values()),
        "media": len(manifest["media"]),
    })
    manifest["stats"] = stats
    try:
        _write_json(stage / "manifest.json", manifest)
        os.rename(stage, root / name)            # 同根 rename：要么整套出现，要么没有
    except OSError as exc:
        # 没发布的目录谁也查不到，留着只是垃圾；失败本身靠返回值与退避时钟记账
        shutil.rmtree(stage, ignore_errors=True)
        return {"ran": True, "ok": False, "reason": "publish_failed",
                "error": type(exc).__name__, "finished_ms": finished}
    return {"ran": True, "ok": manifest["complete"],
            "reason": "" if manifest["complete"] else "incomplete",
            "dir": name, "complete": manifest["complete"], "finished_ms": finished,
            "missing": len(manifest["missing"]), "files": stats["files"],
            "bytes": stats["bytes"]}


# ---------------------------------------------------------------- 状态与调度

def _published(root: Path) -> list[Path]:
    if not Path(root).is_dir():
        return []
    dirs = [p for p in Path(root).iterdir() if p.is_dir() and not p.name.startswith(".")]
    dirs.sort(key=lambda p: p.name, reverse=True)
    return dirs


def _read_manifest(directory: Path) -> dict | None:
    try:
        with Path(directory, "manifest.json").open("r", encoding="utf-8") as stream:
            data = json.load(stream)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _last_success_ms(root: Path) -> int | None:
    """成功时钟：只认完整 manifest，不全就继续找（新的失败目录不推进它）。"""
    for directory in _published(root):
        manifest = _read_manifest(directory)
        if manifest is None or manifest.get("complete") is not True:
            continue
        try:
            return int(manifest.get("finished_ms") or 0)
        except (TypeError, ValueError):
            continue
    return None


def _latest_attempt_ms(root: Path, *, completed_only: bool = False) -> int | None:
    """已发布尝试；采集正常结束（可有 missing）才推进 48h 周期。"""
    for directory in _published(root):
        manifest = _read_manifest(directory)
        if manifest is None or (completed_only and manifest.get("error")):
            continue
        try:
            return int(manifest.get("finished_ms"))
        except (TypeError, ValueError):
            continue
    return None


def run_if_due(now_ms: int | None = None) -> dict:
    """距最近采集完成 48h 跑一次；未完成短退避，重入直接返回 busy。"""
    global _LAST_ATTEMPT_MS

    now = _now_ms() if now_ms is None else int(now_ms)
    if not _LOCK.acquire(blocking=False):
        return {"ran": False, "ok": False, "reason": "busy"}
    try:
        root = backup_root()
        last_completed = _latest_attempt_ms(root, completed_only=True)
        if last_completed is not None and now - last_completed < INTERVAL_MS:
            return {"ran": False, "ok": True, "reason": "not_due",
                    "next_due_ms": last_completed + INTERVAL_MS}
        # 退避看「上一次尝试结束」：磁盘 manifest 与本进程记录取较晚者。
        # 发布失败时磁盘上根本没有目录可查，只靠内存那份也能挡住每心跳全量重抄。
        last_try = _latest_attempt_ms(root)
        if _LAST_ATTEMPT_MS is not None:
            last_try = _LAST_ATTEMPT_MS if last_try is None else max(last_try, _LAST_ATTEMPT_MS)
        if last_try is not None and 0 <= now - last_try < RETRY_MS:
            return {"ran": False, "ok": False, "reason": "retry_wait",
                    "retry_after_ms": last_try + RETRY_MS}
        result = _run(now)
        _LAST_ATTEMPT_MS = int(result.get("finished_ms") or now)
        return result
    except Exception as exc:                     # 心跳不能被备份拖死
        _LAST_ATTEMPT_MS = now                   # 连 _run 都没走完也算一次尝试
        return {"ran": False, "ok": False, "reason": "error",
                "error": type(exc).__name__}
    finally:
        _LOCK.release()


def status() -> dict:
    """安全摘要：只给时间/目录/计数，不吐任何被备份内容。"""
    root = backup_root()
    if not root.is_dir():
        return {"root": str(root), "exists": False, "count": 0,
                "latest": None, "last_success_ms": None, "due_in_ms": None}
    dirs = _published(root)
    latest = None
    if dirs:
        manifest = _read_manifest(dirs[0])
        if manifest is not None:
            entries = manifest.get("entries") or {}
            latest = {
                "dir": dirs[0].name,
                "complete": manifest.get("complete") is True,
                "finished_ms": manifest.get("finished_ms"),
                "files": len(entries),
                "bytes": sum(int(meta.get("size") or 0)
                             for meta in entries.values() if isinstance(meta, dict)),
                "missing": len(manifest.get("missing") or []),
                "error": bool(manifest.get("error")),
            }
    last_ok = _last_success_ms(root)
    last_completed = _latest_attempt_ms(root, completed_only=True)
    last_try = max(_latest_attempt_ms(root) or 0, _LAST_ATTEMPT_MS or 0)
    next_due = max((last_completed + INTERVAL_MS) if last_completed is not None else 0,
                   (last_try + RETRY_MS) if last_try else 0)
    return {
        "root": str(root),
        "exists": True,
        "count": len(dirs),
        "latest": latest,
        "last_success_ms": last_ok,
        "due_in_ms": max(0, next_due - _now_ms()) if next_due else None,
    }
