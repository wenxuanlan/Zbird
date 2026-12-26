"""Markdown-authoritative knowledge, with a disposable local SQLite index.

File metadata is descriptive, never a provenance/processing authorization.
Legacy migration is explicit; its durable ledger is separate from the index.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import tempfile
import time
import uuid
from contextlib import closing

HEADER = "<!-- zhuniao-knowledge: "
CHUNK_LIMIT = 900


def _paths():
    from .paths import get_paths
    return get_paths()


def _safe(path: Path) -> None:
    """Reject links/reparse ancestors, including a linked workspace/root."""
    for part in reversed([path, *path.parents]):
        try:
            info = part.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise ValueError("knowledge path contains a link/reparse point")


def _root() -> Path:
    root = _paths().knowledge_dir.absolute()
    _safe(root)
    return root


def _connect() -> sqlite3.Connection:
    path = _paths().data_dir / "knowledge-index.sqlite3"
    _safe(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS documents (
            id TEXT PRIMARY KEY, path TEXT NOT NULL UNIQUE,
            content_hash TEXT NOT NULL, data TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS chunks (
            id TEXT PRIMARY KEY, doc_id TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
            content_hash TEXT NOT NULL, data TEXT NOT NULL);
    """)
    return conn


def _digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _read(path: Path) -> tuple[bytes, os.stat_result]:
    _safe(path)
    before = path.stat()
    raw = path.read_bytes()
    after = path.stat()
    # Two matching reads also catch same-size edits on coarse timestamp filesystems.
    if (before.st_size, before.st_mtime_ns, before.st_ino) != (after.st_size, after.st_mtime_ns, after.st_ino) or path.read_bytes() != raw:
        raise OSError("knowledge document changed during read")
    return raw, after


def _legacy_id(path: Path, value):
    if type(value) is not int or value < 1:
        return None
    ledger = _paths().data_dir / "knowledge-migrations.sqlite3"
    _safe(ledger)
    try:
        with closing(sqlite3.connect(ledger.as_uri() + "?mode=ro", uri=True)) as conn:
            row = conn.execute("SELECT path,state FROM migrated WHERE legacy_id=?", (value,)).fetchone()
        return value if row == (str(path), "done") else None
    except sqlite3.OperationalError:
        return None


def _document(path: Path, root: Path, *, resolve_legacy: bool = True) -> tuple[dict, list[dict]]:
    raw, info = _read(path)
    text = raw.decode("utf-8-sig")
    metadata = {}
    body = text
    first, separator, rest = text.partition("\n")
    first = first.removesuffix("\r")
    if first.startswith(HEADER) and first.endswith(" -->"):
        metadata = json.loads(first[len(HEADER):-4])
        if not isinstance(metadata, dict):
            raise ValueError("knowledge metadata must be an object")
        body = rest if separator else ""
    relative = path.relative_to(root).as_posix()
    doc_id = _digest(relative.encode("utf-8"))
    headings = re.findall(r"^#\s+(.+?)\s*#*\s*$", body, re.MULTILINE)
    title = headings[0] if headings else str(metadata.get("title") or path.stem)
    tags = metadata.get("tags", [])
    if isinstance(tags, str):
        tags = [tag.strip() for tag in tags.split(",") if tag.strip()]
    elif isinstance(tags, list):
        tags = [tag for tag in tags if isinstance(tag, str)]
    else:
        tags = []
    ts_ms = metadata.get("ts_ms")
    if type(ts_ms) is not int:
        ts_ms = info.st_mtime_ns // 1000000
    doc = {"id": doc_id, "title": title, "body": body,
           "source": str(metadata.get("source") or ""), "tags": tags,
           "where_key": str(metadata.get("where_key") or ""),
           "path": str(path), "ts_ms": ts_ms,
           "legacy_id": _legacy_id(path, metadata.get("legacy_id")) if resolve_legacy else None,
           "raw_legacy_id": metadata.get("legacy_id"), "content_hash": _digest(raw),
           "metadata_trusted": False}
    pieces = []
    heading = ""
    pending = ""
    def emit(content):
        if not content:
            return
        ordinal = len(pieces)
        pieces.append({"id": _digest(f"{doc_id}:{ordinal}".encode()), "ordinal": ordinal,
                       "content": content, "title": title, "heading": heading,
                       "path": str(path), "doc_id": doc_id,
                       "content_hash": _digest(content.encode("utf-8")),
                       "document_hash": doc["content_hash"],
                       "where_key": doc["where_key"], "metadata_trusted": False})
    # Keep every character, including separators, while favoring heading/paragraph boundaries.
    blocks = re.findall(r"[^\n]*(?:\n|$)", body)
    for line in blocks:
        match = re.match(r"^#{1,6}\s+(.+?)\s*#*\s*$", line)
        if match:
            emit(pending)
            pending = ""
            heading = match.group(1)
        while line:
            room = CHUNK_LIMIT - len(pending)
            pending += line[:room]
            line = line[room:]
            if len(pending) == CHUNK_LIMIT:
                emit(pending)
                pending = ""
        if pending.endswith("\n\n"):
            emit(pending)
            pending = ""
    emit(pending)
    return doc, pieces


def _remove(conn, doc_id):
    conn.execute("DELETE FROM chunks WHERE doc_id=?", (doc_id,))
    conn.execute("DELETE FROM documents WHERE id=?", (doc_id,))


def _markdown_paths(root: Path, errors: list[str]):
    """同步和只读盘点使用同一文件范围；扫描不完整时不得据此判定删除或覆盖。"""
    def walk(folder):
        try:
            with os.scandir(folder) as entries:
                entries = sorted(entries, key=lambda entry: entry.name)
            for entry in entries:
                path = Path(entry.path)
                try:
                    info = entry.stat(follow_symlinks=False)
                    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                        continue
                    if stat.S_ISDIR(info.st_mode):
                        if entry.name != ".zb-trash":
                            yield from walk(path)
                    elif stat.S_ISREG(info.st_mode) and path.suffix.lower() == ".md" and path.name != "目录.md":
                        yield path
                except OSError as exc:
                    errors.append(type(exc).__name__)
        except FileNotFoundError:
            # A missing root is an empty authority; a vanished subdir is an incomplete scan.
            if folder != root:
                errors.append("FileNotFoundError")
        except OSError as exc:
            errors.append(type(exc).__name__)
    yield from walk(root)


def chunk_hashes() -> dict[str, str]:
    """直接核对现有文件的分片，不读写可重建的文档索引或迁移账本。"""
    root = _root()
    errors = []
    hashes = {}
    for path in _markdown_paths(root, errors):
        try:
            _, parts = _document(path, root, resolve_legacy=False)
        except (OSError, ValueError):
            raise OSError("incomplete knowledge scan") from None
        hashes.update((part["id"], part["content_hash"]) for part in parts)
    if errors:
        raise OSError("incomplete knowledge scan")
    return hashes


def sync() -> dict:
    root = _root()
    seen = set()
    errors = []
    updated = 0
    removed = 0
    with closing(_connect()) as conn:
        for path in _markdown_paths(root, errors):
            doc_id = _digest(path.relative_to(root).as_posix().encode("utf-8"))
            seen.add(doc_id)
            try:
                doc, parts = _document(path, root)
                old = conn.execute("SELECT data FROM documents WHERE id=?", (doc_id,)).fetchone()
                if old and json.loads(old[0]) == doc:
                    continue
                with conn:
                    _remove(conn, doc_id)
                    conn.execute("INSERT INTO documents VALUES(?,?,?,?)",
                                 (doc_id, str(path), doc["content_hash"], json.dumps(doc, ensure_ascii=False)))
                    conn.executemany("INSERT INTO chunks VALUES(?,?,?,?)", [
                        (part["id"], doc_id, part["content_hash"], json.dumps(part, ensure_ascii=False)) for part in parts])
                updated += 1
            except (OSError, ValueError, sqlite3.Error) as exc:
                errors.append(type(exc).__name__)
        if not errors:
            for row in conn.execute("SELECT id FROM documents").fetchall():
                if row[0] not in seen:
                    with conn:
                        _remove(conn, row[0])
                    removed += 1
    return {"complete": not errors, "updated": updated, "removed": removed, "errors": errors}


def _documents() -> list[dict]:
    with closing(_connect()) as conn:
        return [json.loads(row[0]) for row in conn.execute("SELECT data FROM documents ORDER BY path")]


def documents() -> list[dict]:
    if not sync()["complete"]:
        raise OSError("knowledge scan incomplete; cached documents withheld")
    return _documents()


def _chunks() -> list[dict]:
    with closing(_connect()) as conn:
        result = [json.loads(row[0]) for row in conn.execute("SELECT data FROM chunks")]
    return sorted(result, key=lambda part: (part["doc_id"], part["ordinal"]))


def chunks() -> list[dict]:
    if not sync()["complete"]:
        raise OSError("knowledge scan incomplete; cached chunks withheld")
    return _chunks()


def matches_hash(doc_id: str, expected_hash: str) -> bool:
    """Check both indexed and current full-file hash before publishing a vector."""
    with closing(_connect()) as conn:
        row = conn.execute("SELECT path,content_hash FROM documents WHERE id=?", (doc_id,)).fetchone()
    if row is None or row[1] != expected_hash:
        return False
    try:
        path = Path(row[0])
        path.relative_to(_root())
        return _digest(_read(path)[0]) == expected_hash
    except (OSError, ValueError):
        return False


def _raw(title, body, source, tags, where_key, legacy_id, ts_ms=None):
    if not isinstance(title, str) or not isinstance(body, str) or not isinstance(source, str) or not isinstance(where_key, str):
        raise TypeError("knowledge text fields must be strings")
    if isinstance(tags, str):
        tags = [tag.strip() for tag in tags.split(",") if tag.strip()]
    else:
        tags = list(tags)
    if not all(isinstance(tag, str) for tag in tags):
        raise TypeError("knowledge tags must be strings")
    metadata = dict(title=title, source=source, tags=tags, where_key=where_key,
                    legacy_id=legacy_id, ts_ms=int(time.time()*1000) if ts_ms is None else ts_ms)
    return (HEADER + json.dumps(metadata, ensure_ascii=False, separators=(",", ":")) + " -->\n" + body).encode("utf-8")


def _publish(path: Path, raw: bytes):
    _safe(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".zb-create-", suffix=".tmp", dir=path.parent)
    temp = Path(temporary)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        _safe(path)
        os.link(temp, path)  # Atomic publication with no overwrite, including concurrent writers.
    finally:
        temp.unlink(missing_ok=True)


def create(title, body, source="", tags=(), where_key="", legacy_id=None) -> dict:
    if legacy_id is not None and (type(legacy_id) is not int or legacy_id < 1):
        raise ValueError("legacy_id must be a positive integer")
    root = _root()
    path = root / (f"kb-{legacy_id}.md" if legacy_id is not None else f"note-{uuid.uuid4().hex}.md")
    _publish(path, _raw(title, body, source, tags, where_key, legacy_id))
    doc, _ = _document(path, root)
    if not sync()["complete"]:
        raise OSError("knowledge file created but index scan incomplete")
    return doc


def delete(doc_id: str) -> bool:
    if not isinstance(doc_id, str) or not re.fullmatch(r"[0-9a-f]{64}", doc_id):
        raise ValueError("invalid knowledge document id")
    root = _root()
    with closing(_connect()) as conn:
        row = conn.execute("SELECT path FROM documents WHERE id=?", (doc_id,)).fetchone()
        if row is None:
            return False
        path = Path(row[0])
        relative = path.relative_to(root)
        if _digest(relative.as_posix().encode()) != doc_id or path.suffix.lower() != ".md" or path.name == "目录.md" or ".zb-trash" in relative.parts:
            raise ValueError("invalid knowledge document path")
        _safe(path)
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        with conn:
            _remove(conn, doc_id)
    return True


def migrate_legacy(conn: sqlite3.Connection) -> dict:
    """Explicit caller-owned read connection; never edit/delete legacy kb rows."""
    ledger_path = _paths().data_dir / "knowledge-migrations.sqlite3"
    _safe(ledger_path)
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    result = {"created": 0, "already_migrated": 0, "conflicts": 0}
    root = _root()
    with closing(sqlite3.connect(ledger_path)) as ledger:
        ledger.execute("CREATE TABLE IF NOT EXISTS migrated (legacy_id INTEGER PRIMARY KEY, path TEXT NOT NULL, content_hash TEXT NOT NULL, state TEXT NOT NULL)")
        for row in conn.execute("SELECT id,title,body,source,tags,where_key,ts_ms FROM kb ORDER BY id"):
            legacy_id, title, body, source, tags, where_key, ts_ms = row
            old = ledger.execute("SELECT path,content_hash,state FROM migrated WHERE legacy_id=?", (legacy_id,)).fetchone()
            if old and old[2] == "done":
                result["already_migrated"] += 1
                continue
            raw = _raw(title, body, source, tags, where_key, legacy_id, ts_ms)
            path = root / f"kb-{legacy_id}.md"
            expected = _digest(raw)
            if old and old[:2] != (str(path), expected):
                result["conflicts"] += 1
                continue
            if not old:
                _safe(path)
                exists = path.exists()
                with ledger:
                    ledger.execute("INSERT INTO migrated VALUES(?,?,?,?)", (legacy_id, str(path), expected, "conflict" if exists else "reserved"))
                # Check preexisting paths before durable reservation, so a crash cannot adopt them.
                if exists:
                    result["conflicts"] += 1
                    continue
            if old and old[2] == "conflict":
                result["conflicts"] += 1
                continue
            try:
                _publish(path, raw)
            except FileExistsError:
                if not old or _digest(_read(path)[0]) != expected:
                    result["conflicts"] += 1
                    continue
            with ledger:
                ledger.execute("UPDATE migrated SET state='done' WHERE legacy_id=?", (legacy_id,))
            result["created"] += 1
    result["sync"] = sync()
    return result
