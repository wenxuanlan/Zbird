"""模型维护的联想词，以及由主人按记录 id 打开的本机来源。"""

from __future__ import annotations

import os
import json
import hashlib
import io
import re
import stat
import threading
import uuid
from pathlib import Path
from typing import Any, BinaryIO

from . import db
from .textutil import now_ms

MAX_TERM = 120
MAX_ALIASES = 20
MAX_EXPLANATION = 1600
MAX_LIST = 500
MAX_MATCHES = 8
MAX_LEGACY_LINES = 5000
KINDS = ("glossary", "memory_index", "source_link")
_REPARSE_POINT = 0x400
_LEGACY_ROWS_CACHE: dict[tuple[str, str], tuple[dict[str, Any], ...]] = {}
_LEGACY_ROWS_LOCK = threading.Lock()


class AssociationError(ValueError):
    """记录或来源参数无效。"""


class Conflict(AssociationError):
    """记录版本已被其他写入修改。"""


class NotFound(AssociationError):
    """稳定 id 不存在。"""


class SourceChanged(AssociationError):
    """源文件不再是建立锚点时的文件版本。"""


class SourceTooLarge(AssociationError):
    """来源超过请求者允许读取的字节数。"""


def _record(raw: dict[str, Any]) -> dict[str, Any]:
    row = dict(raw)
    row["aliases"] = json.loads(row.pop("aliases_json"))
    return row


def _drive_is_local(path: Path) -> bool:
    """Windows mapped/network drives are not local even though they look absolute."""
    if os.name != "nt":
        return True
    try:
        import ctypes

        drive = path.drive + "\\"
        # DRIVE_REMOTE = 4. Local fixed/removable drives are allowed.
        return ctypes.windll.kernel32.GetDriveTypeW(ctypes.c_wchar_p(drive)) != 4
    except Exception:
        # If the platform cannot establish the drive type, don't claim a remote path local.
        return False


def _is_reparse(st: os.stat_result) -> bool:
    return bool(getattr(st, "st_file_attributes", 0) & _REPARSE_POINT)


def _safe_local_file(raw: Any) -> tuple[Path, os.stat_result]:
    if type(raw) is not str or not raw.strip() or len(raw) > 32768 or "\x00" in raw:
        raise AssociationError("source_path 必须是本机文件的绝对路径。")
    text = raw.strip()
    # UNC, extended-length and Win32 device paths all begin with two backslashes.
    if text.startswith(("\\\\", "//")):
        raise AssociationError("不支持 UNC、设备路径或网络共享；请给本机普通文件路径。")
    try:
        path = Path(text)
    except (TypeError, ValueError, OSError) as exc:
        raise AssociationError("source_path 不是有效的本机文件路径。") from exc
    if not path.is_absolute():
        raise AssociationError("source_path 必须是本机绝对路径。")
    if not _drive_is_local(path):
        raise AssociationError("不支持网络映射盘；请给本机磁盘上的普通文件路径。")

    # Inspect each original path component before resolve() so no symlink/junction
    # is silently followed. There is no directory walk: only the supplied path chain.
    current = Path(path.anchor)
    try:
        for part in path.parts[1:]:
            current = current / part
            st = current.lstat()
            if stat.S_ISLNK(st.st_mode) or _is_reparse(st):
                raise AssociationError("来源路径含符号链接或重解析点，不能建立文件锚点。")
        st = path.lstat()
    except AssociationError:
        raise
    except (OSError, ValueError) as exc:
        raise AssociationError("source_path 指向的文件不存在或无法检查。") from exc
    if not stat.S_ISREG(st.st_mode):
        raise AssociationError("来源必须是一个普通文件，不能是目录或设备。")
    if getattr(st, "st_nlink", 1) != 1:
        raise AssociationError("不支持硬链接文件；请为该内容建立独立普通文件。")
    try:
        resolved = path.resolve(strict=True)
    except (OSError, RuntimeError, ValueError) as exc:
        raise AssociationError("source_path 无法解析为本机普通文件。") from exc
    # Windows case-preserving and POSIX canonical path; this value is only a source
    # locator, never a model-readable path capability.
    return resolved, st


def _snapshot(st: os.stat_result) -> dict[str, int]:
    return {
        "file_size": int(st.st_size),
        "file_mtime_ns": int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1_000_000_000))),
        "file_dev": int(getattr(st, "st_dev", 0)),
        "file_ino": int(getattr(st, "st_ino", 0)),
    }


def _same_snapshot(record: dict[str, Any], st: os.stat_result) -> bool:
    current = _snapshot(st)
    return all(int(record.get(key, -1)) == value for key, value in current.items())


def _clean_text(value: Any, field: str, maximum: int, *, required: bool = True) -> str:
    if type(value) is not str:
        raise AssociationError(f"{field} 必须是文字。")
    result = value.strip()
    if required and not result:
        raise AssociationError(f"{field} 不能为空。")
    if len(result) > maximum:
        raise AssociationError(f"{field} 最长 {maximum} 字。")
    return result


def _clean_aliases(value: Any, term: str) -> list[str]:
    if value is None:
        value = []
    if not isinstance(value, (list, tuple)) or len(value) > MAX_ALIASES:
        raise AssociationError(f"aliases 必须是最多 {MAX_ALIASES} 个字符串的数组。")
    result: list[str] = []
    seen = {term.casefold()}
    for item in value:
        alias = _clean_text(item, "alias", MAX_TERM)
        folded = alias.casefold()
        if folded not in seen:
            result.append(alias)
            seen.add(folded)
    return result


def _unique_terms(conn: Any, record_id: str, term: str, aliases: list[str]) -> None:
    wanted = {x.casefold() for x in (term, *aliases)}
    for row in conn.execute("SELECT id, term, aliases_json FROM association_words"):
        if str(row["id"]) == record_id:
            continue
        existing = [row["term"], *json.loads(row["aliases_json"])]
        if wanted.intersection(x.casefold() for x in existing):
            raise AssociationError("这个主词或别名已经由另一条联想词占用。")


def save_record(
    *,
    kind: Any = "glossary",
    term: Any,
    aliases: Any = (),
    explanation: Any,
    source_path: Any = "",
    anchor: Any = "",
    recall_query: Any = "",
    record_id: Any = "",
    expected_revision: Any = 0,
) -> dict[str, Any]:
    """Create or CAS-update one record after validating its source file locator."""
    category = _clean_text(kind, "kind", 32)
    if category not in KINDS:
        raise AssociationError(f"kind 只能是 {', '.join(KINDS)}。")
    name = _clean_text(term, "term", MAX_TERM)
    alts = _clean_aliases(aliases, name)
    meaning = _clean_text(explanation, "explanation", MAX_EXPLANATION)
    location = _clean_text(source_path, "source_path", 32768, required=False)
    note = _clean_text(anchor, "anchor", 300, required=False)
    query = _clean_text(recall_query, "recall_query", MAX_EXPLANATION, required=False)
    if category == "source_link" and not location:
        raise AssociationError("kind=source_link 必须提供 source_path。")
    if category == "memory_index" and not query:
        query = name
    if type(expected_revision) is not int or expected_revision < 0:
        raise AssociationError("expected_revision 必须是非负整数（新建用 0）。")
    ident = _clean_text(record_id, "id", 80) if record_id else uuid.uuid4().hex
    path: Path | None
    if location:
        path, st = _safe_local_file(location)
        snap = _snapshot(st)
    else:
        path = None
        snap = {"file_size": 0, "file_mtime_ns": 0, "file_dev": 0, "file_ino": 0}
    # Establish that the anchor is readable now, without consuming or exposing its
    # contents. Compare the opened handle with both pre/post path snapshots.
    if path is not None:
        try:
            with path.open("rb") as stream:
                opened = os.fstat(stream.fileno())
                _checked_path, after = _safe_local_file(str(path))
                if not all(_snapshot(item) == snap for item in (opened, after)):
                    raise SourceChanged("来源文件在建立锚点时发生变化，请重新保存。")
        except SourceChanged:
            raise
        except OSError as exc:
            raise AssociationError("来源文件当前不可读取，未保存联想词。") from exc
    now = now_ms()
    with db.tx() as conn:
        row = conn.execute("SELECT * FROM association_words WHERE id=?", (ident,)).fetchone()
        if row is None:
            if expected_revision != 0:
                raise Conflict("新记录必须使用 expected_revision=0。")
            revision = 1
            created = now
            _unique_terms(conn, ident, name, alts)
            conn.execute(
                "INSERT INTO association_words (id, revision, kind, term, aliases_json, explanation, recall_query, source_path, anchor, "
                "file_size, file_mtime_ns, file_dev, file_ino, created_ms, updated_ms) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (ident, revision, category, name, json.dumps(alts, ensure_ascii=False), meaning, query, str(path or ""), note,
                 snap["file_size"], snap["file_mtime_ns"], snap["file_dev"], snap["file_ino"], created, now),
            )
        else:
            if int(row["revision"]) != expected_revision:
                raise Conflict(f"联想词已是 v{row['revision']}，请先 get 读取最新内容后再保存。")
            _unique_terms(conn, ident, name, alts)
            revision = expected_revision + 1
            conn.execute(
                "UPDATE association_words SET revision=?, kind=?, term=?, aliases_json=?, explanation=?, recall_query=?, source_path=?, anchor=?, "
                "file_size=?, file_mtime_ns=?, file_dev=?, file_ino=?, updated_ms=? WHERE id=? AND revision=?",
                (revision, category, name, json.dumps(alts, ensure_ascii=False), meaning, query, str(path or ""), note,
                 snap["file_size"], snap["file_mtime_ns"], snap["file_dev"], snap["file_ino"], now,
                 ident, expected_revision),
            )
            if conn.execute("SELECT changes()").fetchone()[0] != 1:
                raise Conflict("联想词版本已变化，请先 get 读取最新内容。")
    saved = db.one("SELECT * FROM association_words WHERE id=?", (ident,))
    assert saved is not None
    return _record(saved)


def get_record(record_id: Any) -> dict[str, Any] | None:
    ident = _clean_text(record_id, "id", 80)
    row = db.one("SELECT * FROM association_words WHERE id=?", (ident,))
    return _record(row) if row else None


def list_records(limit: int = MAX_LIST) -> list[dict[str, Any]]:
    if type(limit) is not int or not 1 <= limit <= MAX_LIST:
        raise AssociationError(f"limit 必须是 1..{MAX_LIST} 的整数。")
    found = db.rows("SELECT * FROM association_words ORDER BY updated_ms DESC, id LIMIT ?", (limit,))
    return [_record(row) for row in found]


def delete_record(record_id: Any, expected_revision: Any) -> bool:
    ident = _clean_text(record_id, "id", 80)
    if type(expected_revision) is not int or expected_revision < 1:
        raise AssociationError("删除记录必须提供正的 expected_revision。")
    with db.tx() as conn:
        cursor = conn.execute("DELETE FROM association_words WHERE id=? AND revision=?", (ident, expected_revision))
        if cursor.rowcount != 1:
            row = conn.execute("SELECT revision FROM association_words WHERE id=?", (ident,)).fetchone()
            if row is None:
                raise NotFound("没有这条联想词。")
            raise Conflict(f"联想词已是 v{row['revision']}，请先 get 读取最新内容后再删除。")
    return True


def _pattern(term: str) -> re.Pattern[str]:
    left = r"(?<![A-Za-z0-9_])" if term[:1].isascii() and term[:1].isalnum() else ""
    right = r"(?![A-Za-z0-9_])" if term[-1:].isascii() and term[-1:].isalnum() else ""
    return re.compile(left + re.escape(term) + right, re.IGNORECASE)


def match_text(text: Any, limit: int = MAX_MATCHES) -> list[dict[str, Any]]:
    """Return at most `limit` records with an exact literal term/alias in text."""
    if type(text) is not str or not text or type(limit) is not int or not 1 <= limit <= MAX_MATCHES:
        return []
    candidates: list[tuple[int, int, str, dict[str, Any], str]] = []
    # Matching reads records only, never resolves or opens their source files.
    rows = db.rows("SELECT * FROM association_words ORDER BY id")
    for raw in rows:
        record = _record(raw)
        found: list[tuple[int, int, str]] = []
        for phrase in (record["term"], *record["aliases"]):
            for match in _pattern(phrase).finditer(text):
                found.append((match.start(), -len(match.group(0)), match.group(0)))
        if found:
            start, neg_len, matched = min(found)
            candidates.append((start, neg_len, record["id"], record, matched))
    candidates.sort(key=lambda item: (item[0], item[1], item[2]))
    return [
        {"id": record["id"], "revision": record["revision"], "kind": record.get("kind", "glossary"),
         "term": record["term"], "matched": matched, "aliases": record["aliases"],
         "explanation": record["explanation"], "recall_query": record.get("recall_query", ""),
         "source_path": record["source_path"], "anchor": record["anchor"]}
        for _, _, _, record, matched in candidates[:limit]
    ]


def _parse_legacy_keyword_rows(markdown: str, source_path: str) -> tuple[dict[str, Any], ...]:
    """Read the old Markdown keyword index as transient memory-index cards.

    This is deliberately conservative: only short bullet/colon entries become
    cards. The original file remains untouched and no body is
    exposed to the model.
    """
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for _index, raw in enumerate(io.StringIO(markdown)):
        if _index >= MAX_LEGACY_LINES:
            break
        line = raw.strip()
        if not line or line.startswith(("```", ">", "|---", "---")):
            continue
        # Headings provide old grouping, not a searchable word. Short, explicit
        # standalone lines remain valid legacy keywords; sentence prose is not.
        line = re.sub(r"^(?:[-*+]\s+|\d+[.)]\s+)", "", line)
        if line.startswith("#"):
            continue
        if not line:
            continue
        parts = re.split(r"\s*[：:]\s*", line, maxsplit=1)
        if len(parts) == 2:
            term, explanation = parts[0].strip(), parts[1].strip()
        elif len(line) <= MAX_TERM and not any(mark in line for mark in ("。", "！", "？", "! ", "? ", "；", "; ")):
            term, explanation = line, "旧版记忆索引"
        else:
            continue
        term = term.strip("` []（）(){} ")
        explanation = re.sub(r"\s+", " ", explanation).strip()[:MAX_EXPLANATION]
        if not 2 <= len(term) <= MAX_TERM or term.casefold() in seen:
            continue
        seen.add(term.casefold())
        ident = "legacy:" + hashlib.sha1((term + "\n" + explanation).encode("utf-8")).hexdigest()[:20]
        rows.append({
            "id": ident, "revision": 0, "kind": "memory_index", "term": term,
            "aliases": [], "explanation": explanation, "recall_query": term,
            "source_path": source_path, "anchor": "旧版记忆库关键词",
        })
        if len(rows) >= MAX_LIST:
            break
    return tuple(rows)


def _legacy_keyword_rows(markdown: Any, *, source_path: str = "") -> list[dict[str, Any]]:
    if not isinstance(markdown, str) or not markdown.strip():
        return []
    key = (hashlib.sha256(markdown.encode("utf-8")).hexdigest(), source_path)
    with _LEGACY_ROWS_LOCK:
        rows = _LEGACY_ROWS_CACHE.get(key)
    if rows is None:
        rows = _parse_legacy_keyword_rows(markdown, source_path)
        with _LEGACY_ROWS_LOCK:
            _LEGACY_ROWS_CACHE[key] = rows
            while len(_LEGACY_ROWS_CACHE) > 4:
                _LEGACY_ROWS_CACHE.pop(next(iter(_LEGACY_ROWS_CACHE)))
    return list(rows)


def match_legacy_text(text: Any, markdown: Any, *, source_path: str = "", limit: int = MAX_MATCHES) -> list[dict[str, Any]]:
    """Match the legacy keyword file without loading it into every prompt."""
    if type(text) is not str or not text or type(limit) is not int or not 1 <= limit <= MAX_MATCHES:
        return []
    candidates: list[tuple[int, int, dict[str, Any], str]] = []
    for record in _legacy_keyword_rows(markdown, source_path=source_path):
        found = list(_pattern(record["term"]).finditer(text))
        if found:
            match = min(found, key=lambda item: (item.start(), -len(item.group(0))))
            candidates.append((match.start(), -len(match.group(0)), record, match.group(0)))
    candidates.sort(key=lambda item: (item[0], item[1], item[2]["id"]))
    return [dict(record, matched=matched) for _, _, record, matched in candidates[:limit]]


def source_snapshot(record_id: Any) -> dict[str, Any]:
    """Check a stored source anchor without reading the source file's contents."""
    record = get_record(record_id)
    if record is None and isinstance(record_id, str) and record_id.startswith("legacy:"):
        # Legacy memory-index cards are computed from the user's existing file.
        # The locator is the configured workspace file, never an API parameter.
        from . import persona
        from .paths import get_paths

        path = get_paths().memory_keywords_file
        record = next((row for row in _legacy_keyword_rows(
            persona.memory_keywords_text(), source_path=str(path)) if row["id"] == record_id), None)
        if record is not None:
            try:
                safe_path, st = _safe_local_file(str(path))
            except AssociationError as exc:
                return {"record": record, "path": None, "status": "unavailable", "detail": str(exc)}
            record = {**record, **_snapshot(st)}
            return {"record": record, "path": safe_path, "status": "current", "current": _snapshot(st)}
    if record is None:
        raise NotFound("没有这条联想词。")
    if not str(record.get("source_path") or "").strip():
        return {"record": record, "path": None, "status": "unavailable", "detail": "这条联想词没有关联本机来源文件。"}
    try:
        path, st = _safe_local_file(record["source_path"])
    except AssociationError as exc:
        return {"record": record, "path": None, "status": "unavailable", "detail": str(exc)}
    current = _snapshot(st)
    same = all(int(record.get(key, -1)) == value for key, value in current.items())
    return {"record": record, "path": path, "status": "current" if same else "changed", "current": current}


def open_source(record_id: Any, *, accept_changed: bool = False) -> tuple[dict[str, Any], BinaryIO]:
    """Open a source only when explicitly called by an owner-facing UI endpoint.

    The path comes exclusively from the stored record id. A fresh lstat + fstat
    comparison rejects a replaced file/link before returning an open descriptor.
    """
    info = source_snapshot(record_id)
    if info["status"] != "current" and not accept_changed:
        raise SourceChanged("来源文件已变化、不可用或已被替换；请由主人核对并更新锚点。")
    if info["status"] == "unavailable":
        raise SourceChanged("来源文件已不可用或不再是本机普通文件。")
    record = {**info["record"], "opened_current_version": info["status"] == "changed"}
    path: Path = info["path"]
    try:
        before = _snapshot(path.lstat())
    except OSError as exc:
        raise SourceChanged("来源文件现在无法安全打开。") from exc
    if not accept_changed and any(int(record.get(key, -1)) != value for key, value in before.items()):
        raise SourceChanged("来源文件已变化；查看改版内容需要主人另行确认。")
    try:
        stream = path.open("rb")
        st = os.fstat(stream.fileno())
        # Recheck the path after open to catch a last-component replacement race.
        _path_again, lst = _safe_local_file(str(path))
        expected = {"file_size": before["file_size"], "file_mtime_ns": before["file_mtime_ns"],
                    "file_dev": before["file_dev"], "file_ino": before["file_ino"]}
        if not _same_snapshot(expected, st) or not _same_snapshot(expected, lst):
            stream.close()
            raise SourceChanged("来源文件在打开时发生变化，请刷新后核对。")
        return record, stream
    except SourceChanged:
        raise
    except (OSError, ValueError) as exc:
        raise SourceChanged("来源文件现在无法安全打开。") from exc


def load_source(record_id: Any, max_bytes: int | None = None) -> tuple[dict[str, Any], bytes]:
    """Explicitly load bytes by record id; intended for the owner UI, not model tools."""
    record, stream = open_source(record_id)
    try:
        if max_bytes is not None:
            if type(max_bytes) is not int or max_bytes < 0:
                raise AssociationError("max_bytes 必须是非负整数或 None。")
            if int(record["file_size"]) > max_bytes:
                raise SourceTooLarge("来源超过本次预览大小限制。")
        data = stream.read() if max_bytes is None else stream.read(max_bytes + 1)
        if max_bytes is not None and len(data) > max_bytes:
            raise SourceTooLarge("来源超过本次预览大小限制。")
        if len(data) != int(record["file_size"]):
            raise SourceChanged("来源文件在读取时发生变化，请刷新后核对。")
        return record, data
    finally:
        stream.close()
