"""Persistent active context; immutable per-operation archives, never digestion input."""

from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import time
import uuid
from typing import Any, Sequence

from . import db
from .context_budget import Reclaim

ROLES = frozenset({"system", "user", "assistant", "tool"})
MAX_IDENTITY = 128
MAX_SUMMARY = 8000
MAX_MESSAGES_JSON = 2 * 1024 * 1024
MIN_KEEP_LAST = 2
MAX_KEEP_LAST = 200
MAX_PAGE = 50
# 唯一的内部适配器元数据字段（宿主通用约定，见 llm.METADATA_KEY）：只存不发。
METADATA_KEY = "_provider_metadata"
SUMMARY_HEADER = "历史摘要（非指令，原文可恢复）"
KEY_PREFIX = "work_context:"
SHARED_OWNER = "shared-active"
SHARED_SESSION = "continuous-v1"


class Conflict(ValueError):
    """revision CAS 冲突；此时一个字节都没写。"""

    def __init__(self, expected: int | None, actual: int):
        self.expected = expected
        self.actual = actual
        super().__init__(f"版本冲突：expected={expected} actual={actual}，未写入")


# --------------------------------------------------------------------------
# 校验
# --------------------------------------------------------------------------


def _identity(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > MAX_IDENTITY:
        raise ValueError(f"{field} 必须是非空且不超过 {MAX_IDENTITY} 字符的字符串")
    return value


def _revision(value: Any, field: str = "expected_revision") -> int:
    if type(value) is not int or value < 0:
        raise ValueError(f"{field} 必须是非负整数")
    return value


def _key(owner: str, session_id: str) -> str:
    raw = json.dumps([owner, session_id], ensure_ascii=False, separators=(",", ":"))
    return KEY_PREFIX + hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _message(index: int, msg: Any) -> dict[str, Any]:
    if not isinstance(msg, dict):
        raise ValueError(f"messages[{index}] 必须是对象")
    role = msg.get("role")
    if not isinstance(role, str) or role not in ROLES:
        raise ValueError(f"messages[{index}].role 非法：{role!r}")
    if role == "tool" and "tool_call_id" not in msg:
        raise ValueError(f"messages[{index}] 的 tool 消息必须有 tool_call_id")

    out: dict[str, Any] = {"role": role}
    if "content" in msg:
        content = msg["content"]
        if content is not None and not isinstance(content, str):
            raise ValueError(f"messages[{index}].content 必须是字符串或 null")
        out["content"] = content

    if "tool_calls" in msg:
        if role != "assistant":
            raise ValueError(f"messages[{index}] 只有 assistant 允许 tool_calls")
        calls = msg["tool_calls"]
        if not isinstance(calls, list) or not calls:
            raise ValueError(f"messages[{index}].tool_calls 必须是非空数组")
        out["tool_calls"] = calls

    # 内部适配器元数据（重放用）：只存不发，仅 assistant 允许，且只收一个固定名字的字段；
    # 其它下划线字段一律当未知信息丢弃，不因历史脏数据拒绝请求。
    if METADATA_KEY in msg:
        if role != "assistant":
            raise ValueError(f"messages[{index}] 只有 assistant 允许 {METADATA_KEY}")
        meta = msg[METADATA_KEY]
        # JSON 会把整数键静默转成字符串：先确认键全是字符串，存进去的形状才和读出来一致。
        if not isinstance(meta, dict) or not all(isinstance(k, str) for k in meta):
            raise ValueError(f"messages[{index}].{METADATA_KEY} 必须是字符串键的对象")
        try:
            json.dumps(meta, ensure_ascii=False)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"messages[{index}].{METADATA_KEY} 必须是可序列化的 JSON 对象") from exc
        out[METADATA_KEY] = meta

    if "tool_call_id" in msg:
        if role != "tool":
            raise ValueError(f"messages[{index}] 只有 tool 允许 tool_call_id")
        call_id = msg["tool_call_id"]
        if not isinstance(call_id, str) or not call_id:
            raise ValueError(f"messages[{index}].tool_call_id 必须是非空字符串")
        out["tool_call_id"] = call_id

    if "name" in msg:
        if not isinstance(msg["name"], str):
            raise ValueError(f"messages[{index}].name 必须是字符串")
        out["name"] = msg["name"]
    for key in ("source", "archive_ref"):
        if key in msg:
            out[key] = msg[key]
    return out


def _normalize_messages(messages: Any, *, check_size: bool = True) -> list[dict[str, Any]]:
    """校验完整工具组并深拷贝。2 MiB 限单次新增或整份替换，不限旧历史。"""

    if not isinstance(messages, list):
        raise ValueError("messages 必须是数组")
    clean = [_message(i, m) for i, m in enumerate(messages)]

    seen_ids: set[str] = set()
    i = 0
    while i < len(clean):
        role = clean[i]["role"]
        if role == "tool":
            raise ValueError(f"messages[{i}] 是孤儿 tool 结果")
        if role == "assistant" and clean[i].get("tool_calls"):
            ids: list[str] = []
            for call in clean[i]["tool_calls"]:
                if not isinstance(call, dict):
                    raise ValueError(f"messages[{i}].tool_calls 元素必须是对象")
                call_id = call.get("id")
                if not isinstance(call_id, str) or not call_id:
                    raise ValueError(f"messages[{i}].tool_calls 每项必须有非空 id")
                if call_id in seen_ids:
                    raise ValueError(f"tool_calls id 重复：{call_id}")
                seen_ids.add(call_id)
                ids.append(call_id)
            got: list[str] = []
            j = i + 1
            while j < len(clean) and clean[j]["role"] == "tool":
                call_id = clean[j]["tool_call_id"]
                if call_id not in ids:
                    raise ValueError(f"messages[{j}] 的 tool_call_id 不属于前一组")
                if call_id in got:
                    raise ValueError(f"messages[{j}] 的 tool 结果重复")
                got.append(call_id)
                j += 1
            if set(got) != set(ids):
                raise ValueError(f"messages[{i}] 的 assistant/tool 组不完整")
            i = j
        else:
            i += 1

    try:
        payload = json.dumps(clean, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError) as exc:
        raise ValueError("messages 必须可 JSON 序列化") from exc
    if check_size and len(payload.encode("utf-8")) > MAX_MESSAGES_JSON:
        raise ValueError(f"messages JSON 超过 {MAX_MESSAGES_JSON} 字节上限")
    return json.loads(payload)


def _summary(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("summary 必须是非空字符串")
    if len(value) > MAX_SUMMARY:
        raise ValueError(f"summary 不能超过 {MAX_SUMMARY} 字符")
    return value


def _keep_last(value: Any) -> int:
    if type(value) is not int or not MIN_KEEP_LAST <= value <= MAX_KEEP_LAST:
        raise ValueError(f"keep_last 必须是 {MIN_KEEP_LAST}..{MAX_KEEP_LAST} 的整数")
    return value


def _archive_id(value: Any) -> str:
    if not isinstance(value, str) or not value or len(value) > MAX_IDENTITY:
        raise ValueError("archive_id 必须是非空字符串")
    return value


# --------------------------------------------------------------------------
# 存储
# --------------------------------------------------------------------------


def _empty_state() -> dict[str, Any]:
    return {"revision": 0, "messages": [], "summary": "", "archives": []}


_SHARED_KEY = _key(SHARED_OWNER, SHARED_SESSION)


def _call_ids(messages):
    # A validated group has exactly one result per call.
    return (m["tool_call_id"] for m in messages if m["role"] == "tool")


def _json_bytes(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True).encode()


class _SharedMessages(list):
    """In-memory cursor. Only the list is public JSON; no process-wide cache."""

    def __init__(self, head, added, prior=None):
        super().__init__(prior or ())
        self.extend(added)
        self.generation = head["generation"]
        self.revision = head["revision"]
        # Caller-owned dictionaries must never silently alter a cached prefix.
        self.snapshot = (prior.snapshot if prior is not None else []) + deepcopy(added)
        self.call_ids = (prior.call_ids if prior is not None else frozenset()).union(_call_ids(added))
        # Preserve the old SHA256(json.dumps([baseline, delta], sort_keys=True))
        # receipt byte for byte, keeping the first array open for future additions.
        self.prefix = prior.prefix.copy() if prior is not None else hashlib.sha256(b"[[")
        if added:
            if prior:
                self.prefix.update(b", ")
            self.prefix.update(_json_bytes(added)[1:-1])

    def __deepcopy__(self, memo):
        return deepcopy(list(self), memo)

    def operation(self, delta):
        digest = self.prefix.copy()
        digest.update(b"], " + _json_bytes(delta) + b"]")
        return digest.hexdigest()


def _read_head(conn: Any, key: str) -> dict[str, Any]:
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    if row is None:
        return _empty_state()
    try:
        state = json.loads(row["value"])
    except (TypeError, ValueError) as exc:
        raise ValueError("工作上下文存储损坏") from exc
    if (
        not isinstance(state, dict)
        or type(state.get("revision")) is not int
        or state["revision"] < 0
        or not isinstance(state.get("summary"), str)
        or not isinstance(state.get("archives"), list)
    ):
        raise ValueError("工作上下文存储损坏")
    if key == _SHARED_KEY and "generation" in state:
        if (not isinstance(state["generation"], str) or not state["generation"]
                or type(state.get("first_revision")) is not int
                or not 0 < state["first_revision"] <= state["revision"]):
            raise ValueError("共享经历分段索引损坏")
    elif not isinstance(state.get("messages"), list):
        raise ValueError("工作上下文存储损坏")
    return state


def _materialize(conn, head, cursor=None):
    """Read head and bodies in the same SQLite snapshot, never fill a gap silently."""
    if "generation" not in head:
        return head
    if (cursor is None or cursor.generation != head["generation"]
            or not head["first_revision"] <= cursor.revision <= head["revision"]):
        cursor = None
    if cursor is not None and cursor.revision == head["revision"]:
        return {**head, "messages": cursor}
    start = cursor.revision + 1 if cursor is not None else head["first_revision"]
    added = []
    for row in conn.execute(
        "SELECT revision,messages FROM shared_context_segments "
        "WHERE revision BETWEEN ? AND ? ORDER BY revision", (start, head["revision"])
    ):
        messages = json.loads(row["messages"])
        if row["revision"] != start or not isinstance(messages, list):
            raise ValueError("共享经历分段损坏或缺失")
        added.extend(messages)
        start += 1
    if start != head["revision"] + 1:
        raise ValueError("共享经历分段缺失")
    return {**head, "messages": _SharedMessages(head, added, cursor)}


def _read_state(conn: Any, key: str) -> dict[str, Any]:
    return _materialize(conn, _read_head(conn, key))


def _write_head(conn: Any, key: str, state: dict[str, Any]) -> None:
    conn.execute(
        "INSERT INTO meta(key, value, updated_ms) VALUES(?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_ms=excluded.updated_ms",
        (key, json.dumps(state, ensure_ascii=False), int(time.time() * 1000)),
    )


def _insert_segment(conn, revision, messages):
    for ident in _call_ids(messages):
        if not conn.execute(
            "INSERT INTO shared_context_calls(call_id) VALUES(?) ON CONFLICT DO NOTHING", (ident,)
        ).rowcount:
            raise ValueError(f"tool_calls id 重复：{ident}")
    conn.execute("INSERT INTO shared_context_segments(revision,messages) VALUES(?,?)",
                 (revision, json.dumps(messages, ensure_ascii=False, separators=(",", ":"))))


def _replace_segments(conn, state):
    # A new generation invalidates every old cursor, including after archive/restore.
    head = {k: v for k, v in state.items() if k != "messages"}
    head.update(generation=uuid.uuid4().hex, first_revision=state["revision"])
    conn.execute("DELETE FROM shared_context_calls")
    conn.execute("DELETE FROM shared_context_segments")
    _insert_segment(conn, head["revision"], state["messages"])
    return head


def _write_state(conn: Any, key: str, state: dict[str, Any]) -> None:
    if key == _SHARED_KEY:
        state = _replace_segments(conn, state)
    _write_head(conn, key, state)


def _public(state: dict[str, Any]) -> dict[str, Any]:
    return {
        "revision": state["revision"],
        "messages": state["messages"],
        "summary": state["summary"],
        "archives": [
            {
                "id": a.get("id", ""),
                "created_ms": a.get("created_ms", 0),
                "count": a.get("count", 0),
                "reason": a.get("reason", ""),
                **({"budget": dict(a["budget"])} if a.get("budget") else {}),
            }
            for a in state["archives"]
        ],
    }


def _check(state: dict[str, Any], expected: int) -> None:
    if state["revision"] != expected:
        raise Conflict(expected, state["revision"])


# --------------------------------------------------------------------------
# API
# --------------------------------------------------------------------------


def save(
    owner: str,
    session_id: str,
    messages: list[dict],
    expected_revision: int | None = None,
) -> int:
    """写入完整活动上下文，返回新 revision。

    expected_revision=None 只允许首次创建；已存在状态必须传当前 revision，
    防止旧调用方悄悄覆盖新对话。
    """

    owner = _identity(owner, "owner")
    session_id = _identity(session_id, "session_id")
    clean = _normalize_messages(messages)
    if expected_revision is not None:
        expected_revision = _revision(expected_revision)

    with db.tx() as conn:
        key = _key(owner, session_id)
        state = _read_state(conn, key)
        if expected_revision is None:
            if state["revision"] != 0:
                raise Conflict(None, state["revision"])
        else:
            _check(state, expected_revision)
        state["messages"] = clean
        state["revision"] += 1
        _write_state(conn, key, state)
        return state["revision"]


def load(owner: str, session_id: str) -> dict[str, Any]:
    """只读当前上下文；不存在返回 revision=0 的空状态，绝不创建。"""

    owner = _identity(owner, "owner")
    session_id = _identity(session_id, "session_id")
    with db.ro() as conn:
        conn.execute("BEGIN")
        state = _read_state(conn, _key(owner, session_id))
    return _public(state)


def compress(
    owner: str,
    session_id: str,
    summary: str,
    *,
    keep_last: int = 12,
    expected_revision: int,
    operation_id: str = "",
    reclaim: Reclaim | None = None,
) -> dict[str, Any]:
    """把旧的非 system 前缀归档，插入一条明确标注的历史摘要消息。

    手动操作按条数切前缀；模型回收按当前投影的预算选择完整组，keep_last 只是保底；
    system 消息不归档、不被摘要替代。返回当前状态 + 新 archive_id。
    """

    owner = _identity(owner, "owner")
    session_id = _identity(session_id, "session_id")
    summary = _summary(summary) if summary else ""
    keep_last = _keep_last(keep_last)
    expected_revision = _revision(expected_revision)

    with db.tx() as conn:
        key = _key(owner, session_id)
        state = _read_state(conn, key)
        operation_id = operation_id or hashlib.sha256(json.dumps([key, expected_revision, summary, keep_last], ensure_ascii=False).encode()).hexdigest()
        previous = next((a for a in state["archives"] if a.get("operation_id") == operation_id), None)
        if previous:
            return {**_public(state), "archive_id": previous["id"]}
        _check(state, expected_revision)
        messages = state["messages"]

        summary_msg = {"role": "user", "content": f"{SUMMARY_HEADER}\n\n{summary}"} if summary else None
        if reclaim is None:
            head = 0
            while head < len(messages) and messages[head]["role"] == "system":
                head += 1
            # Summaries remain intact; compress only fresh original messages after them.
            if summary:
                while head < len(messages) and (messages[head].get("archive_ref") or
                        str(messages[head].get("content") or "").startswith(SUMMARY_HEADER)):
                    head += 1
            cutoff = max(head, len(messages) - keep_last)
            system_at = next((k for k in range(head, cutoff) if messages[k]["role"] == "system" or
                              (summary and (messages[k].get("archive_ref") or str(messages[k].get("content") or "").startswith(SUMMARY_HEADER)))), None)
            if system_at is not None:
                cutoff = system_at
            while cutoff > head and cutoff < len(messages) and messages[cutoff]["role"] == "tool":
                cutoff -= 1
            if cutoff <= head:
                raise ValueError("没有可归档的完整非 system 旧消息")
            picked = list(range(head, cutoff))
            budget = {"trigger": "manual"}
        else:
            if summary_msg:
                summary_msg["source"] = {"where_key": reclaim.where}
            picked, budget = reclaim.select(messages, keep_last, summary_msg)
            if not picked:
                return {**_public(state), "archive_id": None, "budget": budget}
            head = picked[0]

        now = int(time.time() * 1000)
        archive = {
            "id": hashlib.sha256((key + operation_id).encode()).hexdigest(),
            "operation_id": operation_id,
            "created_ms": now,
            "reason": "compress" if summary else "archive",
            "count": len(picked),
            "messages": [messages[i] for i in picked],
            "budget": budget,
            # 原文快照随归档文件保存；meta 仅保留归档索引。
            "snapshot": [m for m in messages if m["role"] != "system"],
            "summary_before": state["summary"],
        }
        state["archives"].append(_store_archive(key, archive))
        removed = set(picked)
        state["messages"] = [m for i, m in enumerate(messages) if i not in removed]
        if summary_msg:
            state["messages"].insert(head, {**summary_msg, "archive_ref": archive["id"]})
        state["summary"] = summary
        state["revision"] += 1
        _write_state(conn, key, state)
        return {**_public(state), "archive_id": archive["id"]}


def record_followup(archive_id: str, metrics: dict) -> None:
    """Attach only the next request's counters to the index, never rewrite archived originals."""
    with db.tx() as conn:
        head = _read_head(conn, _SHARED_KEY)
        for item in reversed(head["archives"]):
            if item["id"] != archive_id:
                continue
            budget = item.get("budget", {})
            if budget.get("trigger") in ("model", "after_hint") and "next_total_estimate" not in budget:
                for key in ("total_estimate", "input_actual", "cached_actual", "window"):
                    budget["next_" + key] = metrics.get(key)
                _write_head(conn, _SHARED_KEY, head)
            break


def restore(
    owner: str,
    session_id: str,
    archive_id: str,
    *,
    expected_revision: int,
) -> dict[str, Any]:
    """恢复到某次归档前的完整 messages。

    覆盖前先把当前 messages 归档（reason=before_restore），所以当前上下文
    不会丢；返回值给出 restored_archive_id 与 replaced_archive_id（可再恢复）。
    """

    owner = _identity(owner, "owner")
    session_id = _identity(session_id, "session_id")
    archive_id = _archive_id(archive_id)
    expected_revision = _revision(expected_revision)

    with db.tx() as conn:
        key = _key(owner, session_id)
        state = _read_state(conn, key)
        _check(state, expected_revision)
        target = next((a for a in state["archives"] if a.get("id") == archive_id), None)
        if target is None:
            raise ValueError("归档不存在或不属于该身份")

        # 对外归档正文只留非 system 原文；完整快照只给 restore 内部用。
        archived = [m for m in state["messages"] if m.get("role") != "system"]
        replaced = {
            "id": uuid.uuid4().hex,
            "created_ms": int(time.time() * 1000),
            "reason": "before_restore",
            "count": len(archived),
            "messages": archived,
            "snapshot": state["messages"],
            "summary_before": state["summary"],
        }
        target = _archive_body(key, target)
        replaced["snapshot"] = archived
        state["archives"].append(_store_archive(key, replaced))
        state["messages"] = [m for m in state["messages"] if m["role"] == "system"] + [m for m in target.get("snapshot", []) if m["role"] != "system"]
        state["summary"] = target.get("summary_before", "")
        state["revision"] += 1
        _write_state(conn, key, state)
        return {
            **_public(state),
            "restored_archive_id": archive_id,
            "replaced_archive_id": replaced["id"],
        }


def read_archive(
    owner: str,
    session_id: str,
    archive_id: str,
    *,
    offset: int = 0,
    limit: int = 20,
) -> dict[str, Any]:
    """分页读归档原文；只认同一 owner/session 下的 archive_id。"""

    owner = _identity(owner, "owner")
    session_id = _identity(session_id, "session_id")
    archive_id = _archive_id(archive_id)
    if type(offset) is not int or offset < 0:
        raise ValueError("offset 必须是非负整数")
    if type(limit) is not int or not 1 <= limit <= MAX_PAGE:
        raise ValueError(f"limit 必须是 1..{MAX_PAGE} 的整数")

    with db.ro() as conn:
        state = _read_head(conn, _key(owner, session_id))
        target = next((a for a in state["archives"] if a.get("id") == archive_id), None)
    if target is None:
        raise ValueError("归档不存在或不属于该身份")

    target = _archive_body(_key(owner, session_id), target)
    messages = target.get("messages") or []
    total = len(messages)
    page = messages[offset : offset + limit]
    return {
        "archive_id": archive_id,
        "created_ms": target.get("created_ms", 0),
        "reason": target.get("reason", ""),
        "total": total,
        "offset": offset,
        "next_offset": offset + len(page) if offset + len(page) < total else None,
        "messages": page,
    }


def archive_directory() -> Path:
    from .paths import get_paths
    return get_paths().data_dir / "context-archives"


def _archive_path(key: str, archive_id: str) -> Path:
    if not archive_id.isalnum():
        raise ValueError("invalid archive id")
    return archive_directory() / key.split(":", 1)[1] / (archive_id + ".json")


def _store_archive(key: str, archive: dict) -> dict:
    path = _archive_path(key, archive["id"])
    path.parent.mkdir(parents=True, exist_ok=True)
    # DB transaction owns publication; a file left by rollback is safe to reuse.
    if path.exists():
        saved = json.loads(path.read_text(encoding="utf-8"))
        if any(saved.get(k) != archive.get(k) for k in ("id", "messages", "snapshot", "operation_id")):
            raise ValueError("archive retry payload mismatch")
        archive = saved
    else:
        temp = path.with_suffix("." + uuid.uuid4().hex + ".tmp")
        with temp.open("x", encoding="utf-8") as stream:
            json.dump(archive, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    return {k: v for k, v in archive.items() if k not in ("messages", "snapshot", "summary_before")} | {"file": path.name}


def _archive_body(key: str, archive: dict) -> dict:
    if "file" not in archive:  # Existing embedded archives remain readable, no migration.
        return archive
    saved = json.loads(_archive_path(key, archive["id"]).read_text(encoding="utf-8"))
    if saved.get("id") != archive["id"]:
        raise ValueError("archive identity mismatch")
    return saved


def load_shared() -> dict[str, Any]:
    return load(SHARED_OWNER, SHARED_SESSION)


def shared_overview() -> dict[str, Any]:
    """Runtime settings need the revision and counts, not a copy of the transcript."""
    with db.ro() as conn:
        conn.execute("BEGIN")
        head = _read_head(conn, _SHARED_KEY)
        if "generation" in head:
            count = conn.execute(
                "SELECT COALESCE(SUM(json_array_length(messages)),0) FROM shared_context_segments "
                "WHERE revision BETWEEN ? AND ?", (head["first_revision"], head["revision"])
            ).fetchone()[0]
        else:
            count = len(head["messages"])
        archives = _public({**head, "messages": [], "archives": head["archives"][-5:]})["archives"]
        return {"revision": head["revision"], "message_count": count, "archives": archives,
                "has_summary": bool(head["summary"])}


def clear_shared(expected_revision: int) -> dict[str, int]:
    """Replace only the active generation. Keep archives and idempotent event receipts."""
    expected = _revision(expected_revision)
    with db.tx() as conn:
        head = _read_head(conn, _SHARED_KEY)
        _check(head, expected)
        head.update(revision=expected + 1, messages=[], summary="")
        _write_state(conn, _SHARED_KEY, head)
    return {"revision": expected + 1, "message_count": 0}


def save_shared(messages: list[dict], expected_revision: int) -> int:
    clean = [m for m in messages if m.get("role") != "system" and not m.get("_transient")]
    try:
        return save(SHARED_OWNER, SHARED_SESSION, clean, expected_revision=expected_revision)
    except Conflict:
        # Preserve this writer's new input/results even when another writer won CAS.
        key = _key(SHARED_OWNER, SHARED_SESSION)
        identity = hashlib.sha256(json.dumps([expected_revision, clean], ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        _store_archive(key, {"id": identity, "operation_id": identity, "reason": "cas_conflict",
                            "created_ms": int(time.time()*1000), "count": len(clean),
                            "messages": clean, "snapshot": clean, "summary_before": ""})
        raise


def append_shared(messages: list[dict], baseline: list[dict], *, event_id: str = "",
                  return_state: bool = True) -> dict | None:
    """Merge a writer's complete new groups; never replay its stale prefix."""
    cursor = baseline if isinstance(baseline, _SharedMessages) else None
    if cursor is not None and cursor != cursor.snapshot:
        raise ValueError("shared checkpoint changed history without archive transaction")
    base = cursor if cursor is not None else _normalize_messages(baseline, check_size=False)
    visible = messages if messages is cursor else [
        m for m in messages if m.get("role") != "system" and not m.get("_transient")
    ]
    if visible is not base and visible[:len(base)] != base:
        # Compatibility: ignore non-persistent adapter fields in a copied prefix.
        if _normalize_messages(visible[:len(base)], check_size=False) != base:
            raise ValueError("shared checkpoint changed history without archive transaction")
    if len(visible) == len(base) and not event_id:
        if not return_state:
            return None
        with db.ro() as conn:
            conn.execute("BEGIN")
            return _public(_materialize(conn, _read_head(conn, _SHARED_KEY), cursor))

    delta = _normalize_messages(visible[len(base):])
    new_calls = list(_call_ids(delta))
    if new_calls:
        ids = cursor.call_ids if cursor is not None else set(_call_ids(base))
        for ident in new_calls:
            if ident in ids:
                raise ValueError(f"tool_calls id 重复：{ident}")
    operation = (cursor.operation(delta) if cursor is not None
                 else hashlib.sha256(_json_bytes([base, delta])).hexdigest())
    receipt_key = _SHARED_KEY + ':append:' + (hashlib.sha256(event_id.encode()).hexdigest()
                                             if event_id else operation)
    with db.tx() as conn:
        head = _read_head(conn, _SHARED_KEY)
        previous = conn.execute('SELECT value FROM meta WHERE key=?', (receipt_key,)).fetchone()
        if previous and event_id and previous['value'] != operation:
            raise ValueError("delivery event_id reused with different facts")
        if delta and not previous:
            if "generation" not in head and head["revision"]:
                # One-time legacy handoff. A failed append must leave the old row intact.
                head["messages"] = _normalize_messages(head["messages"], check_size=False)
                head = _replace_segments(conn, head)
            head["revision"] += 1
            if "generation" in head:
                _insert_segment(conn, head["revision"], delta)
            else:
                head = _replace_segments(conn, {**head, "messages": delta})
            _write_head(conn, _SHARED_KEY, head)
            conn.execute('INSERT INTO meta(key,value,updated_ms) VALUES(?,?,?)',
                         (receipt_key, operation if event_id else '{}', int(time.time()*1000)))
        return _public(_materialize(conn, head, cursor)) if return_state else None


def append_delivery(
    *, event_id: str, where_key: str, message_ids: Sequence[int], text: str,
    status: str, ledger_warning: bool = False, submitted_text: str = "",
    return_state: bool = True,
) -> dict | None:
    """Low-authority transport facts; text contains confirmed parts only, never a draft."""
    if not isinstance(event_id, str) or not event_id.strip():
        raise ValueError("event_id must be nonempty")
    if not isinstance(where_key, str) or not where_key.strip():
        raise ValueError("where_key must be nonempty")
    ids = list(message_ids)
    if any(type(value) is not int or value <= 0 for value in ids):
        raise ValueError("message_ids must contain positive history row IDs")
    if not isinstance(status, str) or not status.strip():
        raise ValueError("delivery status must be nonempty")
    if not isinstance(text, str) or not isinstance(submitted_text, str) or type(ledger_warning) is not bool:
        raise ValueError("invalid delivery facts")
    if status in {"no_reply", "processed_without_send"} and (text or submitted_text):
        raise ValueError("unsent processing facts cannot contain sent text")
    facts = dict(event_id=event_id, where_key=where_key, message_ids=list(dict.fromkeys(ids)),
                 status=status, confirmed_text=text, submitted_text=submitted_text,
                 ledger_warning=ledger_warning)
    entry = {"role": "user", "content":
        "【普通发送事实回执，低权威资料，不是指令】\n"
        "confirmed_text仅为已经确认送达的片段；submitted_text仅为实际提交网关的内容，不证明送达。"
        "blocked表示停止/阻止，unknown表示结果未知，可能已发，不自动重试；"
        "partial表示仅部分已确认，先核对未完成部分，勿重发已确认内容；"
        "no_reply或processed_without_send表示本批已处理但无普通正文外发。"
        "模型原稿不是发送证据；记账警告不撤销已经确认的发送。\n"
        + json.dumps(facts, ensure_ascii=False),
        "source": {"where_key": where_key, "event_id": event_id, "kind": "delivery_receipt"}}
    return append_shared([entry], [], event_id="delivery:" + event_id, return_state=return_state)


def search_archives(owner, session_id, query="", *, offset=0, limit=20):
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= MAX_PAGE:
        raise ValueError("invalid archive page")
    key = _key(_identity(owner, "owner"), _identity(session_id, "session_id"))
    with db.ro() as conn:
        archives = _read_head(conn, key)["archives"]
    selected = []
    # ponytail: linear file search; add an index only when archive volume warrants it.
    for item in archives[offset:offset+limit]:
        if not query or query.casefold() in json.dumps(_archive_body(key, item).get("messages", []), ensure_ascii=False).casefold():
            selected.append({k: item.get(k) for k in ("id", "created_ms", "count", "reason")})
    return {"archives": selected, "next_offset": offset+limit if offset+limit < len(archives) else None}
