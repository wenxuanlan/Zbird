"""单库分页消化：按会话游标推进，每轮每个会话最多一页。

启用后 `study.consolidate` 走这里；未启用时本模块不建表、不迁移，legacy 不变。
启用标记是主库 meta 的 `study_paged_enabled='1'`，由人工执行的
`python -m zhuniao.study_paged --db ... --floor-ms ... --confirm` 最后写入。

原子性完全复用 study_batch / study_page：
- `prepare_page` 固定 expected 游标和这一页的快照；
- `run_prepared` 先查回执，再在事务外调模型，最后在同一个事务里写业务数据、
  游标和回执；
- `commit_unknown` 时关闭当前连接，用新连接查原 batch 的回执；查不到就把该会话
  持久标记 unknown，后续自动轮次跳过它，只留人工核验。

追赶（catchup）语义：
- 一轮开始时把每个有积压会话的 (ts,id) 上界冻结进 meta `study_paged_round`，
  并持久轮换队列；本轮的页只取游标之后、上界以内的消息，晚到的新消息留给下一轮。
- 每次 run 每个会话最多一页；队列里剩下的会话/页就是 pending，由既有心跳继续跑，
  不必等四个消化时段。进程重启后照旧按持久上界继续，不会越过上界吞新消息。
- 只有新轮开始才应用 `study_min_turns_*` 门槛；轮内的尾页（哪怕只剩 1 条）照常消化。
  于是历史尾页不会被门槛永久卡住。

失败与重试：
- 每页失败都按固定码记录 stage/reason、尝试次数、同页 expected/end 身份与
  next_retry_ms（临时失败退避 60 秒、300 秒）。连续 3 次失败挂起，不再自动重试，
  等人工 `force`；一个会话失败不影响其它会话。
- commit_unknown 仍按原 batch 身份查回执：确认则记成功，查不到锁 unknown，
  后续（含 force）绝不自动重放。
- `force=True` 是显式人工重试：忽略退避/挂起、重置尝试次数，也绕过分页最小条数；
  但绝不越过 unknown，learn_enabled 对非 force 自动轮次仍然生效。

失败码是固定字符串：status = busy / not_enabled / learn_disabled /
state_invalid / invalid_input / no_input / ran；
last_failure_stage ∈ prepare / parameters / model / render / lookup / post_model /
commit / commit_unknown / state_invalid（以及 run_prepared 后续细分的 request /
invalid_output / review_rejected / expression_prepare）。
"""

from __future__ import annotations

import argparse
import inspect
import json
import sqlite3
import threading
import uuid
from pathlib import Path
from typing import Any, Mapping

from . import study_batch as batch_api
from . import study_page
from .config import get_config
from .db import db_path, meta_get, ro
from .message_cold import source_sql
from .study_review import REASON_CODES
from .textutil import now_ms, ts_text

ENABLED_KEY = "study_paged_enabled"
OWNER_KEY = "study_paged_owner"
ATTEMPT_KEY = "study_paged_last_attempt_ms"
SUCCESS_KEY = "study_paged_last_success_ms"
FAILURE_KEY = "study_paged_last_failure_stage"
FAILED_KEY = "study_paged_failed_chats"
UNKNOWN_KEY = "study_paged_unknown_chats"
INFLIGHT_KEY = "study_paged_inflight"
ROUND_KEY = "study_paged_round"

OWNER_TAG = "study-paged-v1"
COORDINATOR_TABLE = "study_store"
MAX_MS = 86_400_000_000_000
MAX_ATTEMPTS = 3
RETRY_BACKOFF_MS = (60_000, 300_000)

_ROUND_LOCK = threading.Lock()


# ------------------------------------------------------------------ 小工具


def _reply(status: str, *, reports: list[dict[str, Any]] | None = None,
           ok: bool = False, success_ms: int | None = None) -> dict[str, Any]:
    out = list(reports or ())
    return {
        "ok": ok,
        "mode": "paged",
        "status": status,
        "会话数": len(out),
        "明细": out,
        "到现在": ts_text(success_ms) if success_ms else "",
    }


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM main.sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return row is not None


def _read(conn: sqlite3.Connection, key: str, default: str = "") -> str:
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return default if row is None else str(row[0])


def _dump(value: Mapping[str, Any]) -> str:
    return json.dumps(dict(value), ensure_ascii=False, sort_keys=True)


def _json_map(raw: str) -> dict[str, Any]:
    """空值才是空；非空的坏 JSON 或非对象一律拒绝，不能当成“没有锁”。

    静默返回 {} 会让 unknown/inflight 记录消失——那等于允许重放。
    """

    if not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except ValueError as error:
        raise batch_api.BatchError("paged state is corrupt") from error
    if not isinstance(data, dict):
        raise batch_api.BatchError("paged state is corrupt")
    if any(not isinstance(key, str) or not key for key in data):
        raise batch_api.BatchError("paged state is corrupt")
    return data


def _ms(raw: Any) -> int | None:
    """只接受正整数毫秒时间戳；坏值/布尔/越界返回 None。"""

    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if 0 < raw < MAX_MS else None
    if isinstance(raw, str) and raw.isdigit() and len(raw) <= 16:
        value = int(raw)
        return value if 0 < value < MAX_MS else None
    return None


def _ident(raw: Any) -> int | None:
    """非负整数身份（消息 id / 毫秒时间戳）；布尔不算。"""

    if isinstance(raw, bool) or not isinstance(raw, int):
        return None
    return raw if 0 <= raw < MAX_MS else None


def _accepts(func: Any, name: str) -> bool:
    """page 接口的 until/retry_reason 可能还没落地：有就传，没有就只靠 limit 截断。"""

    try:
        return name in inspect.signature(func).parameters
    except (TypeError, ValueError):
        return False


def _write(conn: sqlite3.Connection, values: Mapping[str, Any], *, stamp: int | None = None) -> None:
    """写 meta 若干键：一个事务，要么都写要么都不写。"""

    ms = now_ms() if stamp is None else int(stamp)
    conn.execute("BEGIN IMMEDIATE")
    try:
        for key, value in values.items():
            conn.execute(
                "INSERT INTO meta(key,value,updated_ms) VALUES(?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_ms=excluded.updated_ms",
                (key, str(value), ms),
            )
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def _state(conn: sqlite3.Connection) -> tuple[str, int]:
    row = conn.execute("SELECT epoch, legacy_floor_ms FROM study_state WHERE singleton=1").fetchone()
    if row is None:
        raise batch_api.BatchError("explicit initialize required")
    epoch, floor = str(row[0]), int(row[1])
    if not epoch or floor <= 0:
        raise batch_api.BatchError("study_state is invalid")
    return epoch, floor


def _owner_matches(conn: sqlite3.Connection, epoch: str, floor: int) -> bool:
    owner = _json_map(_read(conn, OWNER_KEY))
    try:
        return (owner.get("tag") == OWNER_TAG and owner.get("epoch") == epoch
                and int(owner.get("floor_ms") or 0) == floor)
    except (TypeError, ValueError):
        return False


def _flag_value(raw: Any) -> bool:
    """只有缺键/空/明确 0 才是未启用；其它值一律拒绝，不猜。"""

    value = str(raw or "").strip()
    if not value or value == "0":
        return False
    if value == "1":
        return True
    raise batch_api.BatchError("study_paged_enabled is invalid")


def _flag(conn: sqlite3.Connection) -> bool:
    return _flag_value(_read(conn, ENABLED_KEY))


def _write_conn() -> sqlite3.Connection:
    """已存在主库的写连接：不走懒初始化，绝不新建库或目录。"""

    path = db_path().resolve()
    if not path.is_file():
        raise sqlite3.OperationalError("database file missing")
    conn = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True,
                           timeout=15.0, isolation_level=None)
    try:
        conn.execute("PRAGMA temp_store=MEMORY")
        conn.execute("PRAGMA cache_size=-8000")
        conn.execute(f"PRAGMA busy_timeout={int(get_config().get('db_busy_timeout_ms'))}")
        conn.row_factory = sqlite3.Row
        return conn
    except BaseException:
        conn.close()
        raise


def enabled() -> bool:
    """正常无标记才是未启用；坏值或读失败向上传播，绝不冒充未启用去走 legacy。"""

    return _flag_value(meta_get(ENABLED_KEY, ""))


def _scan(conn: sqlite3.Connection, floor: int, *, where_key: str = "") -> list[tuple[str, int]]:
    """每个会话在游标之后还有多少条可消化消息（不设上界，展示/调度用）。"""

    where = "m.ts_ms > ?"
    params: list[Any] = [floor]
    if where_key:
        where += " AND m.where_key = ?"
        params.append(where_key)
    sql = (
        "SELECT m.where_key AS where_key, COUNT(*) AS n FROM " + source_sql(conn) + " AS m "
        "LEFT JOIN study_cursors AS c ON c.where_key = m.where_key "
        f"WHERE {where} AND (c.last_ts_ms IS NULL OR m.ts_ms > c.last_ts_ms "
        "OR (m.ts_ms = c.last_ts_ms AND m.id > c.last_id)) "
        "GROUP BY m.where_key ORDER BY m.where_key"
    )
    out: list[tuple[str, int]] = []
    for row in conn.execute(sql, params):
        key = str(row[0])
        if key:
            out.append((key, int(row[1] or 0)))
    return out


# ------------------------------------------------------------------ 轮状态


def _load_round(conn: sqlite3.Connection) -> dict[str, Any] | None:
    """读并校验本轮上界/队列；坏值一律拒绝，不能当成“没有轮”去重开。

    返回 None 表示没有进行中的轮。
    """

    raw = _read(conn, ROUND_KEY)
    if not raw.strip():
        return None
    try:
        data = json.loads(raw)
    except ValueError as error:
        raise batch_api.BatchError("paged round state is corrupt") from error
    if not isinstance(data, dict):
        raise batch_api.BatchError("paged round state is corrupt")
    queue_raw = data.get("queue")
    bound_raw = data.get("bound")
    if not isinstance(queue_raw, list) or not isinstance(bound_raw, dict):
        raise batch_api.BatchError("paged round state is corrupt")
    bound: dict[str, list[int]] = {}
    for key, pair in bound_raw.items():
        if not isinstance(key, str) or not key:
            raise batch_api.BatchError("paged round state is corrupt")
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            raise batch_api.BatchError("paged round state is corrupt")
        ts, mid = _ident(pair[0]), _ident(pair[1])
        if ts is None or mid is None:
            raise batch_api.BatchError("paged round state is corrupt")
        bound[key] = [ts, mid]
    queue: list[str] = []
    for key in queue_raw:
        if not isinstance(key, str) or key not in bound:
            raise batch_api.BatchError("paged round state is corrupt")
        if key not in queue:
            queue.append(key)
    started = data.get("started_ms")
    started_ms = started if _ident(started) is not None else 0
    if not queue:
        return None
    return {"started_ms": started_ms, "queue": queue, "bound": bound}


def _outline(conn: sqlite3.Connection, floor: int, *,
             where_key: str = "") -> list[dict[str, Any]]:
    """每个会话的积压条数与最新消息身份（新轮冻结上界用）。"""

    src = source_sql(conn)
    where = "m.ts_ms > ?"
    params: list[Any] = [floor]
    if where_key:
        where += " AND m.where_key = ?"
        params.append(where_key)
    cursor_ok = ("(c.last_ts_ms IS NULL OR m.ts_ms > c.last_ts_ms "
                 "OR (m.ts_ms = c.last_ts_ms AND m.id > c.last_id))")
    sql = ("SELECT m.where_key AS where_key, COUNT(*) AS n, MAX(m.ts_ms) AS ts "
           f"FROM {src} AS m LEFT JOIN study_cursors AS c ON c.where_key = m.where_key "
           f"WHERE {where} AND {cursor_ok} GROUP BY m.where_key ORDER BY m.where_key")
    out: list[dict[str, Any]] = []
    for row in conn.execute(sql, params):
        key = str(row[0] or "")
        count = int(row[1] or 0)
        ts = _ident(row[2])
        if not key or count <= 0 or ts is None:
            continue
        id_row = conn.execute(
            f"SELECT MAX(m.id) AS mid FROM {src} AS m "
            "LEFT JOIN study_cursors AS c ON c.where_key = m.where_key "
            f"WHERE {where} AND m.ts_ms = ? AND {cursor_ok}",
            [*params, ts],
        ).fetchone()
        mid = _ident(id_row[0]) if id_row is not None else None
        if mid is None:
            continue
        out.append({"where_key": key, "messages": count, "ts": ts, "id": mid})
    return out


def _count_within(conn: sqlite3.Connection, floor: int, where_key: str,
                  bound: list[int]) -> int:
    """游标之后、本轮上界以内的待消化条数。"""

    ts, mid = bound
    sql = (
        "SELECT COUNT(*) AS n FROM " + source_sql(conn) + " AS m "
        "LEFT JOIN study_cursors AS c ON c.where_key = m.where_key "
        "WHERE m.where_key = ? AND m.ts_ms > ? "
        "AND (m.ts_ms < ? OR (m.ts_ms = ? AND m.id <= ?)) "
        "AND (c.last_ts_ms IS NULL OR m.ts_ms > c.last_ts_ms "
        "OR (m.ts_ms = c.last_ts_ms AND m.id > c.last_id))"
    )
    row = conn.execute(sql, (where_key, floor, ts, ts, mid)).fetchone()
    return int(row[0] or 0) if row is not None else 0


def _cursor_pair(conn: sqlite3.Connection, where_key: str) -> tuple[int, int]:
    cursor = batch_api.get_cursor(conn, where_key)
    if cursor is None:
        return (0, 0)
    return (int(cursor.ts_ms), int(cursor.message_id))


def _attempts(entry: Any) -> int:
    """失败记录的尝试次数；旧记录只记过一次失败，坏记录按挂起处理。"""

    if not isinstance(entry, dict):
        return MAX_ATTEMPTS
    raw = entry.get("attempts")
    if raw is None:
        return 1
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        return MAX_ATTEMPTS
    return raw


def _stage(entry: Any) -> str:
    return str(entry.get("stage") or "") if isinstance(entry, dict) else ""


def _hung(entry: Any) -> bool:
    return entry is not None and _attempts(entry) >= MAX_ATTEMPTS


def _retry_due(entry: Any, now: int) -> bool:
    """没有失败＝可跑；退避未到点＝False；挂起＝False（只能 force）。"""

    if entry is None:
        return True
    if _hung(entry):
        return False
    retry = entry.get("next_retry_ms") if isinstance(entry, dict) else None
    if isinstance(retry, bool) or not isinstance(retry, int) or retry <= 0:
        return True
    return retry <= now


def _previous_expected(entry: Any) -> tuple[int, int] | None:
    if not isinstance(entry, dict):
        return None
    ts, mid = _ident(entry.get("expected_ts")), _ident(entry.get("expected_id"))
    if ts is None or mid is None:
        return None
    return (ts, mid)


def _record_failure(failed: dict[str, Any], where_key: str, *, stage: str,
                    reason: str, prev: Any, now: int,
                    expected: tuple[int, int] | None = None,
                    end: tuple[int, int] | None = None,
                    batch_id: str = "") -> None:
    attempts = 1 if prev is None else _attempts(prev) + 1
    exp = expected or (0, 0)
    tail = end or (0, 0)
    failed[where_key] = {
        "stage": str(stage or "unknown"),
        "reason": str(reason or ""),
        "attempts": attempts,
        "ms": int(now),
        "expected_ts": int(exp[0]),
        "expected_id": int(exp[1]),
        "end_ts": int(tail[0]),
        "end_id": int(tail[1]),
        "batch_id": str(batch_id or ""),
        "next_retry_ms": (int(now) + RETRY_BACKOFF_MS[attempts - 1]
                          if attempts < MAX_ATTEMPTS else 0),
    }


def _drop(rnd: dict[str, Any], where_key: str) -> None:
    if where_key in rnd["queue"]:
        rnd["queue"].remove(where_key)


def _rotate(rnd: dict[str, Any], where_key: str) -> None:
    """处理完但仍有余页：排到队尾，重启/中断时不至于总饿着同一批会话。"""

    _drop(rnd, where_key)
    rnd["queue"].append(where_key)


def _settle(conn: sqlite3.Connection, floor: int, rnd: dict[str, Any] | None,
            where_key: str) -> None:
    """确认成功后：上界内还有尾页就轮换保留，否则出队；不留给下一轮被门槛卡住。"""

    if rnd is None:
        return
    bound = rnd["bound"].get(where_key)
    if bound is not None and _count_within(conn, floor, where_key, bound) > 0:
        _rotate(rnd, where_key)
    else:
        _drop(rnd, where_key)


def _persist(conn: sqlite3.Connection, *, rnd: dict[str, Any] | None,
             failed: dict[str, Any], inflight: dict[str, Any],
             unknown: dict[str, Any] | None = None, last_stage: str | None = None,
             success_ms: int | None = None) -> None:
    values: dict[str, Any] = {
        ROUND_KEY: _dump(rnd) if rnd and rnd["queue"] else "",
        FAILED_KEY: _dump(failed),
        INFLIGHT_KEY: _dump(inflight),
    }
    if unknown is not None:
        values[UNKNOWN_KEY] = _dump(unknown)
    if last_stage:
        values[FAILURE_KEY] = last_stage
    if success_ms is not None:
        values[SUCCESS_KEY] = int(success_ms)
    _write(conn, values)


# ------------------------------------------------------------------ 调度视图


def _empty_backlog() -> dict[str, Any]:
    return {"messages": 0, "chats": 0, "recovery_pending": False,
            "catchup_messages": 0, "catchup_chats": 0, "retry_due": 0}


def _unknown_backlog() -> dict[str, Any]:
    return {"messages": None, "chats": None, "recovery_pending": None,
            "catchup_messages": None, "catchup_chats": None, "retry_due": None}


def backlog() -> dict[str, Any]:
    """调度用：可运行的积压 + 赶工中的轮 + 到点的重试 + 待恢复在途批次。

    messages/chats 只算“这一跑真会动”的会话：unknown、挂起、退避未到点的不算；
    有进行中的轮时只算轮内上界以内的页（晚到的新消息归下一轮，不驱动轻轮）。
    catchup_* 是既有轮里还能继续跑的页；retry_due 是退避已到点的失败会话。
    读失败/启用后状态缺失返回 None，不返回 0：调用方必须按故障跳过。
    """

    try:
        with ro() as conn:
            if not _table_exists(conn, "meta"):
                return _empty_backlog()
            try:
                flag = _flag(conn)
            except batch_api.BatchError:
                return _unknown_backlog()
            if not flag:
                return _empty_backlog()
            if not _table_exists(conn, "study_state"):
                return _unknown_backlog()
            try:
                _, floor = _state(conn)
                pending = _scan(conn, floor)
                unknown = _json_map(_read(conn, UNKNOWN_KEY))
                failed = _json_map(_read(conn, FAILED_KEY))
                rnd = _load_round(conn)
                inflight = _json_map(_read(conn, INFLIGHT_KEY))
                now = now_ms()
                msgs = chats = catch_msgs = catch_chats = retry_due = 0
                for where_key, count in pending:
                    if where_key in unknown:
                        continue
                    entry = failed.get(where_key)
                    if _hung(entry) or not _retry_due(entry, now):
                        continue
                    if rnd is None:
                        msgs += count
                        chats += 1
                        continue
                    if where_key not in rnd["queue"]:
                        # 晚到的新会话/新消息归下一轮，不驱动轻轮。
                        continue
                    within = _count_within(conn, floor, where_key, rnd["bound"][where_key])
                    if within <= 0:
                        continue
                    if entry is not None:
                        retry_due += 1
                    msgs += within
                    chats += 1
                    catch_msgs += within
                    catch_chats += 1
            except (batch_api.BatchError, sqlite3.Error):
                return _unknown_backlog()
            return {"messages": msgs, "chats": chats,
                    "recovery_pending": bool(inflight),
                    "catchup_messages": catch_msgs, "catchup_chats": catch_chats,
                    "retry_due": retry_due}
    except sqlite3.Error:
        return _unknown_backlog()


def status_snapshot() -> dict[str, Any]:
    """只读状态快照；不跑模型、不建表、不迁移、不恢复任何东西。

    failed_chats/unknown_chats 是数量；backlog 是展示用总积压（含 unknown 阻塞）。
    读不出来就是 null，不能用 0 冒充“没有积压”。
    """

    snapshot: dict[str, Any] = {
        "scope": "paged",
        "enabled": False,
        "last_attempt_ms": None,
        "last_success_ms": None,
        "backlog_messages": None,
        "backlog_chats": None,
        "failed_chats": None,
        "unknown_chats": None,
        "last_failure_stage": None,
    }
    try:
        with ro() as conn:
            if not _table_exists(conn, "meta"):
                return snapshot
            try:
                flag = _flag(conn)
            except batch_api.BatchError:
                # 开关本身坏了：状态未知，不能报成“未启用”。
                snapshot["enabled"] = None
                snapshot["last_failure_stage"] = "state_invalid"
                return snapshot
            if not flag:
                return snapshot
            snapshot["enabled"] = True
            snapshot["last_attempt_ms"] = _ms(_read(conn, ATTEMPT_KEY))
            snapshot["last_success_ms"] = _ms(_read(conn, SUCCESS_KEY))
            failed = _json_map(_read(conn, FAILED_KEY))
            unknown = _json_map(_read(conn, UNKNOWN_KEY))
            snapshot["failed_chats"] = len(failed)
            snapshot["unknown_chats"] = len(unknown)
            snapshot["last_failure_stage"] = _read(conn, FAILURE_KEY) or None
            _, floor = _state(conn)
            pending = _scan(conn, floor)
            snapshot["backlog_messages"] = sum(n for _, n in pending)
            snapshot["backlog_chats"] = len(pending)
    except Exception:
        snapshot["last_failure_stage"] = "state_invalid"
    return snapshot


# ------------------------------------------------------------------ 一轮


def _room(conn: sqlite3.Connection, cfg) -> int:
    today = int(cfg.get("corpus_daily_cap", 40))
    used = int(conn.execute("SELECT COUNT(*) AS n FROM corpus WHERE ts_ms>=?",
                            (now_ms() - 86_400_000,)).fetchone()[0] or 0)
    return max(0, today - used)


def _drain(conn: sqlite3.Connection) -> bool:
    """尽力投递镜像；失败只算待补，绝不把已提交改写成失败。"""

    try:
        from . import mirror_projection

        mirror_projection.drain(conn, limit=100)
        return True
    except Exception:
        return False


def _recover(conn: sqlite3.Connection, batch: batch_api.BatchInput):
    """关旧连接，开新连接查原 batch 回执。返回 (确认, 回执值, 新连接)。"""

    conn.close()
    fresh = _write_conn()
    try:
        receipt = batch_api.lookup_receipt(fresh, batch)
    except (batch_api.BatchError, sqlite3.Error):
        return False, None, fresh
    if receipt is None:
        return False, None, fresh
    return True, receipt.value, fresh


def _report(products: Any, *, where_key: str, result: str) -> dict[str, Any]:
    out = dict(products) if isinstance(products, Mapping) else {"会话": where_key}
    out["结果"] = result
    return out


def _said_count(products: Any) -> int:
    """产物里“说法”的条数；列表/整数都认，其它当 0。"""

    if not isinstance(products, Mapping):
        return 0
    said = products.get("说法")
    if isinstance(said, (list, tuple)):
        return len(said)
    if isinstance(said, int) and not isinstance(said, bool):
        return max(0, said)
    return 0


def run(where_key: str = "", *, since_ms: int | None = None,
        force: bool = False, max_turns: int | None = None) -> dict[str, Any]:
    """跑一轮：每会话最多一页，一页一个事务；一个会话失败不拖累其它会话。

    `where_key` 只筛选本轮真正执行/上报的会话；新轮上界与队列始终按全库积压冻结。
    `since_ms` 会绕过分页游标，显式拒绝；`max_turns` 作为本轮每页条数上限（合法正整数）。
    `force=True` 是人工重试：忽略退避与挂起、重置尝试次数、绕过分页最小条数，
    但 unknown 会话照旧只等人工核验，不自动重放。
    """

    if since_ms is not None:
        return _reply("invalid_input")
    if max_turns is not None and (type(max_turns) is not int or max_turns <= 0):
        return _reply("invalid_input")
    if not _ROUND_LOCK.acquire(blocking=False):
        return _reply("busy")
    try:
        return _round(where_key=where_key, force=force, max_turns=max_turns)
    finally:
        _ROUND_LOCK.release()


def _inflight_entry(prepared: study_page.PreparedPage, *, floor: int) -> dict[str, Any]:
    batch = prepared.batch
    return {
        "batch_id": batch.batch_id,
        "epoch": batch.epoch,
        "floor_ms": floor,
        "where_key": batch.where_key,
        "expected_ts": batch.expected.ts_ms,
        "expected_id": batch.expected.message_id,
        "end_ts": batch.end.ts_ms,
        "end_id": batch.end.message_id,
        "started_ms": now_ms(),
    }


def _confirm_inflight(conn: sqlite3.Connection, entry: Any, epoch: str,
                      floor: int, marker_key: str) -> bool:
    """按持久身份逐项核对回执行；行不存在或任一项不符都算提交未知。"""

    if not isinstance(entry, dict):
        return False
    if str(entry.get("epoch") or "") != epoch:
        return False
    if entry.get("where_key") != marker_key:
        return False
    try:
        if int(entry.get("floor_ms") or 0) != floor:
            return False
        want = (str(entry["where_key"]),
                int(entry["expected_ts"]), int(entry["expected_id"]),
                int(entry["end_ts"]), int(entry["end_id"]))
    except (KeyError, TypeError, ValueError):
        return False
    batch_id = entry.get("batch_id")
    if not isinstance(batch_id, str) or not batch_id:
        return False
    row = conn.execute(
        "SELECT epoch,where_key,expected_ts,expected_id,end_ts,end_id "
        "FROM study_batches WHERE batch_id=?", (batch_id,)).fetchone()
    if row is None:
        return False
    got = (str(row[0]), str(row[1]), int(row[2]), int(row[3]), int(row[4]), int(row[5]))
    return got == (epoch, *want)


def _start_round(cfg, *, outline: list[dict[str, Any]], failed: dict[str, Any],
                 unknown: dict[str, Any], force: bool, where_key: str,
                 started_ms: int) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """冻结本轮：每个够格的会话记下 (ts,id) 上界，队列按会话名排序。

    门槛只在这里应用；轮内尾页不再检查。force 绕过分页最小条数。
    """

    queue: list[str] = []
    bound: dict[str, list[int]] = {}
    reports: list[dict[str, Any]] = []
    for item in outline:
        key = item["where_key"]
        visible = not where_key or key == where_key
        if key in unknown:
            if visible:
                reports.append({"会话": key, "跳过": "上次提交结果未知，等人工核验"})
            continue
        prev = failed.get(key)
        if _hung(prev) and not force:
            if visible:
                reports.append({"会话": key,
                                "跳过": f"已失败 {MAX_ATTEMPTS} 次挂起，等人工 force 重试"})
            continue
        is_group = key.startswith("group:")
        min_turns = int(cfg.get("study_min_turns_group" if is_group
                                else "study_min_turns_private", 8))
        if item["messages"] < min_turns and not force:
            if visible:
                reports.append({"会话": key,
                                "跳过": f"只有 {item['messages']} 条，不够 {min_turns} 条"})
            continue
        queue.append(key)
        bound[key] = [int(item["ts"]), int(item["id"])]
    if not queue:
        return None, reports
    return {"started_ms": started_ms, "queue": queue, "bound": bound}, reports


def _round(*, where_key: str, force: bool, max_turns: int | None = None) -> dict[str, Any]:
    cfg = get_config()
    if not cfg.get("learn_enabled", True) and not force:
        return _reply("learn_disabled")

    conn = _write_conn()
    try:
        try:
            flag = _flag(conn)
        except batch_api.BatchError:
            return _reply("state_invalid")
        if not flag:
            return _reply("not_enabled")
        if not _table_exists(conn, "study_state"):
            return _reply("state_invalid")
        try:
            epoch, floor = _state(conn)
            if not _owner_matches(conn, epoch, floor):
                return _reply("state_invalid")
            failed = _json_map(_read(conn, FAILED_KEY))
            unknown = _json_map(_read(conn, UNKNOWN_KEY))
            inflight = _json_map(_read(conn, INFLIGHT_KEY))
            rnd = _load_round(conn)
        except (batch_api.BatchError, sqlite3.Error):
            return _reply("state_invalid")

        reports: list[dict[str, Any]] = []
        last_stage: str | None = None
        success_ms: int | None = None

        # 上次中断留下的在途批次：有回执=已提交，无回执=提交未知；绝不重新 prepare。
        if inflight:
            try:
                for wk, entry in list(inflight.items()):
                    if _confirm_inflight(conn, entry, epoch, floor, wk):
                        reports.append({"会话": wk, "结果": "上次中断已确认提交，未重放"})
                        success_ms = now_ms()
                        # 页已提交，但本轮上界内可能还有尾页：按实际游标保留轮内位置，
                        # 丢给下一轮会被 min_turns 卡住。
                        try:
                            _settle(conn, floor, rnd, wk)
                        except sqlite3.Error:
                            return _reply("state_invalid", reports=reports)
                    else:
                        batch_id = entry.get("batch_id") if isinstance(entry, dict) else None
                        unknown[wk] = {"batch_id": str(batch_id or ""),
                                       "detected_ms": now_ms(), "stage": "commit_unknown"}
                        last_stage = "commit_unknown"
                        reports.append({"会话": wk, "跳过": "上次处理中断，提交结果未知，已锁定等人工核验"})
                        if rnd is not None:
                            _drop(rnd, wk)
                    failed.pop(wk, None)
                    del inflight[wk]
            except (batch_api.BatchError, sqlite3.Error):
                return _reply("state_invalid", reports=reports)
            if rnd is not None and not rnd["queue"]:
                rnd = None
            values: dict[str, Any] = {
                INFLIGHT_KEY: _dump(inflight), UNKNOWN_KEY: _dump(unknown),
                FAILED_KEY: _dump(failed),
                ROUND_KEY: _dump(rnd) if rnd else "",
            }
            if success_ms is not None:
                values[SUCCESS_KEY] = success_ms
            try:
                _write(conn, values)
            except sqlite3.Error:
                return _reply("state_invalid", reports=reports)
            if not _drain(conn) and conn.in_transaction:
                conn.close()
                conn = _write_conn()

        started = now_ms()
        try:
            _write(conn, {ATTEMPT_KEY: started})
            outline = _outline(conn, floor)
            scoped = [item for item in outline
                      if not where_key or item["where_key"] == where_key]
        except (batch_api.BatchError, sqlite3.Error):
            return _reply("state_invalid")

        # 没有本轮要干的活（含 only 别的会话有积压）：不开新轮直接返回。
        if not scoped:
            return _reply("no_input", reports=reports)

        if rnd is None:
            rnd, start_reports = _start_round(
                cfg, outline=outline, failed=failed, unknown=unknown,
                force=force, where_key=where_key, started_ms=started)
            reports.extend(start_reports)
            if rnd is None:
                return _reply("ran", reports=reports, ok=True, success_ms=success_ms)
            try:
                _write(conn, {ROUND_KEY: _dump(rnd)})
            except sqlite3.Error:
                return _reply("state_invalid", reports=reports)

        from . import brain, persona, study

        master_uid = persona.master_uid()
        per = int(cfg.get("impression_per_person_master" if master_uid
                          else "impression_per_person", 3))
        room = _room(conn, cfg)

        for wk in list(rnd["queue"]):
            if where_key and wk != where_key:
                continue
            bound = rnd["bound"].get(wk)
            if bound is None:
                _drop(rnd, wk)
                continue
            if wk in unknown:
                reports.append({"会话": wk, "跳过": "上次提交结果未知，等人工核验"})
                last_stage = last_stage or "commit_unknown"
                _drop(rnd, wk)
                continue

            prev = failed.get(wk)
            if not force:
                if _hung(prev):
                    reports.append({"会话": wk,
                                    "跳过": f"已失败 {_attempts(prev)} 次挂起，等人工 force 重试",
                                    "阶段": _stage(prev)})
                    _drop(rnd, wk)
                    continue
                if prev is not None and not _retry_due(prev, started):
                    reports.append({"会话": wk, "跳过": "失败退避中，未到重试时间",
                                    "阶段": _stage(prev),
                                    "重试时间": ts_text(int(prev.get("next_retry_ms") or 0))})
                    continue
            else:
                # 人工重试：重置挂起/退避，按新的一页重新计次。
                prev = None

            try:
                cursor_now = _cursor_pair(conn, wk)
            except sqlite3.Error:
                return _reply("state_invalid", reports=reports)
            recorded = _previous_expected(prev)
            if recorded is not None and recorded != cursor_now:
                # 游标已被外部推进：旧失败不再是同一页，按新页处理。
                prev = None

            within = _count_within(conn, floor, wk, bound)
            if within <= 0:
                _drop(rnd, wk)
                try:
                    _persist(conn, rnd=rnd, failed=failed, inflight=inflight)
                except sqlite3.Error:
                    return _reply("state_invalid", reports=reports)
                continue

            is_group = wk.startswith("group:")
            cap = int(max_turns if max_turns is not None else
                      cfg.get("consolidate_max_turns_group" if is_group
                              else "consolidate_max_turns_private", 120))
            cap = max(1, min(cap, batch_api.MAX_PAGE_SIZE))
            limit = max(1, min(cap, within))
            prepare_extra: dict[str, Any] = {}
            if _accepts(study_page.prepare_page, "until"):
                # 有截止参数时再钉一层；没有时 limit=上界内条数 已经精确截断。
                prepare_extra["until"] = batch_api.Cursor(ts_ms=bound[0],
                                                          message_id=bound[1])
            run_extra: dict[str, Any] = {}
            retry_reason = prev.get("reason") if isinstance(prev, dict) else None
            if (isinstance(retry_reason, str) and retry_reason in REASON_CODES
                    and _accepts(study_page.run_prepared, "retry_reason")):
                run_extra["retry_reason"] = retry_reason

            try:
                prepared = study_page.prepare_page(
                    conn, wk, epoch=epoch, legacy_floor_ms=floor, limit=limit,
                    bot_name=str(cfg.get("bot_name", "竹鸟")), master_uid=master_uid,
                    impression_per_person=per, room=room, **prepare_extra)
            except Exception as exc:
                _record_failure(failed, wk, stage="prepare", reason=type(exc).__name__,
                                prev=prev, now=now_ms(), expected=cursor_now)
                last_stage = "prepare"
                reports.append({"会话": wk, "跳过": "分页前置失败", "阶段": "prepare",
                                "尝试": _attempts(failed[wk])})
                try:
                    _persist(conn, rnd=rnd, failed=failed, inflight=inflight,
                             last_stage=last_stage)
                except sqlite3.Error:
                    return _reply("state_invalid", reports=reports)
                continue

            if isinstance(prepared, study_page.PageOutcome):
                if prepared.status == "no_input":
                    reports.append({"会话": wk, "跳过": "没有新消息"})
                    _drop(rnd, wk)
                    try:
                        _persist(conn, rnd=rnd, failed=failed, inflight=inflight)
                    except sqlite3.Error:
                        return _reply("state_invalid", reports=reports)
                    continue
                stage = prepared.stage or prepared.status or "prepare"
                _record_failure(failed, wk, stage=stage,
                                reason=prepared.error_type or prepared.status,
                                prev=prev, now=now_ms(), expected=cursor_now)
                last_stage = stage
                reports.append({"会话": wk, "跳过": "分页前置失败", "阶段": stage,
                                "尝试": _attempts(failed[wk])})
                try:
                    _persist(conn, rnd=rnd, failed=failed, inflight=inflight,
                             last_stage=last_stage)
                except sqlite3.Error:
                    return _reply("state_invalid", reports=reports)
                continue

            # 调模型前先落原 batch 身份：崩溃后只能按这个身份查回执，不能换一页重来。
            entry = _inflight_entry(prepared, floor=floor)
            inflight[wk] = entry
            try:
                _write(conn, {INFLIGHT_KEY: _dump(inflight)})
            except sqlite3.Error:
                inflight.pop(wk, None)
                _record_failure(failed, wk, stage="state_invalid", reason="sqlite",
                                prev=prev, now=now_ms(), expected=cursor_now)
                last_stage = "state_invalid"
                reports.append({"会话": wk, "跳过": "在途标记写不进去，本轮不动",
                                "阶段": "state_invalid"})
                continue

            outcome = study_page.run_prepared(
                conn, prepared,
                render_page=study.render_page,
                ask_json=brain.ask_json,
                request_products=study.request_products,
                apply_products=study._apply_products,
                committed_ms=now_ms(),
                **run_extra,
            )

            if outcome.status in ("committed", "receipt_replayed"):
                success_ms = now_ms()
                failed.pop(wk, None)
                inflight.pop(wk, None)
                if not _drain(conn) and conn.in_transaction:
                    # 镜像失败留下的半截事务：已提交的数据不受影响，换连接继续。
                    conn.close()
                    conn = _write_conn()
                if outcome.status == "receipt_replayed":
                    # 回执重放＝游标没随该页推进（提交事务外的回退/删除）；再 prepare
                    # 只会重复重放同一页，留在轮内等于把轮卡死。游标回退异常不在本轮
                    # 重放，出队交下一轮按真实游标重算（保留既有下轮行为）。
                    _drop(rnd, wk)
                else:
                    try:
                        _settle(conn, floor, rnd, wk)
                    except sqlite3.Error:
                        return _reply("state_invalid", reports=reports,
                                      success_ms=success_ms)
                try:
                    _persist(conn, rnd=rnd, failed=failed, inflight=inflight,
                             success_ms=success_ms)
                except sqlite3.Error:
                    return _reply("state_invalid", reports=reports,
                                  success_ms=success_ms)
                report = _report(outcome.products, where_key=wk,
                                 result="已提交" if outcome.status == "committed" else "重放")
                reports.append(report)
                room = max(0, room - _said_count(outcome.products))
                continue

            if outcome.status == "commit_unknown":
                confirmed, value, conn = _recover(conn, prepared.batch)
                failed.pop(wk, None)
                inflight.pop(wk, None)
                if confirmed:
                    success_ms = now_ms()
                    if not _drain(conn) and conn.in_transaction:
                        conn.close()
                        conn = _write_conn()
                    try:
                        _settle(conn, floor, rnd, wk)
                        _persist(conn, rnd=rnd, failed=failed, inflight=inflight,
                                 success_ms=success_ms)
                    except sqlite3.Error:
                        return _reply("state_invalid", reports=reports,
                                      success_ms=success_ms)
                    reports.append(_report(value, where_key=wk,
                                           result="回执确认，未重复写入"))
                    room = max(0, room - _said_count(value))
                    continue
                _drop(rnd, wk)
                unknown[wk] = {"batch_id": prepared.batch.batch_id,
                               "detected_ms": now_ms(), "stage": "commit_unknown"}
                last_stage = "commit_unknown"
                try:
                    _persist(conn, rnd=rnd, failed=failed, inflight=inflight,
                             unknown=unknown, last_stage=last_stage)
                except sqlite3.Error:
                    return _reply("state_invalid", reports=reports,
                                  success_ms=success_ms)
                reports.append({"会话": wk, "跳过": "提交结果未知，已锁定等人工核验",
                                "批次": prepared.batch.batch_id})
                continue

            batch = prepared.batch
            stage = outcome.stage or outcome.status
            reason = getattr(outcome, "retry_reason", None)
            if reason not in REASON_CODES:
                # 透传只认 run_prepared 的固定码；error_type 只作诊断。
                reason = outcome.error_type or outcome.status
            _record_failure(
                failed, wk, stage=stage, reason=reason, prev=prev, now=now_ms(),
                expected=(batch.expected.ts_ms, batch.expected.message_id),
                end=(batch.end.ts_ms, batch.end.message_id),
                batch_id=batch.batch_id)
            inflight.pop(wk, None)
            last_stage = stage
            try:
                _persist(conn, rnd=rnd, failed=failed, inflight=inflight,
                         last_stage=last_stage)
            except sqlite3.Error:
                return _reply("state_invalid", reports=reports,
                              success_ms=success_ms)
            reports.append({"会话": wk, "跳过": "本轮未提交", "阶段": stage,
                            "尝试": _attempts(failed[wk])})

        try:
            _persist(conn, rnd=rnd, failed=failed, inflight=inflight,
                     last_stage=last_stage, success_ms=success_ms)
        except sqlite3.Error:
            return _reply("state_invalid", reports=reports, success_ms=success_ms)
        return _reply("ran", reports=reports, ok=True, success_ms=success_ms)
    finally:
        conn.close()


# ------------------------------------------------------------------ 初始化


def _init_reply(code: str, **fields: Any) -> dict[str, Any]:
    return {"ok": False, "code": code, "enabled": False, **fields}


def initialize(db_path: str | Path, floor_ms: int) -> dict[str, Any]:
    """人工批准后的显式启用；不跑消化、不调模型、不创建新库。

    首次：复用 study_batch.install_schema/initialize，最后写归属标记和启用标记。
    同 floor 再入：只确认，不重置游标、不换 epoch。
    不同 floor：拒绝。已有 study_state 但没有本模式归属：拒绝接管。
    """

    if type(floor_ms) is not int or floor_ms <= 0:
        return _init_reply("floor_required")
    try:
        path = Path(db_path).expanduser().resolve()
    except (OSError, ValueError):
        return _init_reply("invalid_path")
    if not path.is_file():
        return _init_reply("database_missing")
    try:
        conn = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, isolation_level=None)
    except sqlite3.Error:
        return _init_reply("database_missing")
    conn.row_factory = sqlite3.Row
    try:
        if not _table_exists(conn, "meta") or not _table_exists(conn, "messages"):
            return _init_reply("database_not_initialized")
        if _table_exists(conn, COORDINATOR_TABLE):
            return _init_reply("coordinator_conflict")

        if not _table_exists(conn, "study_state"):
            try:
                batch_api.install_schema(conn)
            except sqlite3.Error:
                return _init_reply("initialize_failed")
            epoch = uuid.uuid4().hex
            stamp = now_ms()
            try:
                batch_api.initialize(conn, epoch=epoch, legacy_floor_ms=floor_ms,
                                     initialized_ms=stamp)
                _write(conn, {
                    OWNER_KEY: _dump({"tag": OWNER_TAG, "epoch": epoch, "floor_ms": floor_ms}),
                    ENABLED_KEY: "1",
                }, stamp=stamp)
            except Exception:
                return _init_reply("initialize_failed")
            return {"ok": True, "code": "initialized", "enabled": True,
                    "epoch": epoch, "floor_ms": floor_ms, "already": False}

        try:
            stored_epoch, stored_floor = _state(conn)
        except (batch_api.BatchError, sqlite3.Error):
            return _init_reply("takeover_refused")
        try:
            owned = _owner_matches(conn, stored_epoch, stored_floor)
        except batch_api.BatchError:
            owned = False
        if not owned:
            return _init_reply("takeover_refused", epoch=stored_epoch, floor_ms=stored_floor)
        if floor_ms != stored_floor:
            return _init_reply("floor_frozen", epoch=stored_epoch, floor_ms=stored_floor)
        try:
            flag = _flag(conn)
        except batch_api.BatchError:
            return _init_reply("takeover_refused", epoch=stored_epoch, floor_ms=stored_floor)
        if flag:
            return {"ok": True, "code": "already_initialized", "enabled": True,
                    "epoch": stored_epoch, "floor_ms": stored_floor, "already": True}
        try:
            _write(conn, {ENABLED_KEY: "1"})
        except sqlite3.Error:
            return _init_reply("initialize_failed", epoch=stored_epoch, floor_ms=stored_floor)
        return {"ok": True, "code": "enabled", "enabled": True,
                "epoch": stored_epoch, "floor_ms": stored_floor, "already": True}
    except (batch_api.BatchError, sqlite3.Error):
        return _init_reply("initialize_failed")
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m zhuniao.study_paged",
        description="显式启用单库分页消化。只供人工批准后执行；本命令不运行消化、不调模型。",
        epilog=(
            "安全边界：\n"
            "  --db 必须是已存在的竹鸟主库；不用默认库，不新建库。\n"
            "  --floor-ms 是人工给定的历史起点（毫秒，>0）：早于它的消息永不重放；\n"
            "  同一消息仍按既有去重，但不承诺历史去重绝对无重复。\n"
            "  同一 floor 重复执行只确认归属，不重置游标、不换 epoch；不同 floor 拒绝。\n"
            "  已有 study_state 但没有本模式归属标记时拒绝接管（可能属于双库持久协调器）。\n"
            "  存在 study_store 协调器表的库直接拒绝。\n"
            "  启用不可由本命令撤销；如需回退、解除 unknown 会话，人工核验后改库。"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--db", required=True, help="已存在的竹鸟主库文件")
    parser.add_argument("--floor-ms", required=True, dest="floor_ms", type=int,
                        help="显式历史起点（毫秒，>0）")
    parser.add_argument("--confirm", action="store_true",
                        help="确认理解 floor 语义并批准启用")
    args = parser.parse_args(argv)
    if not args.confirm:
        print(json.dumps(_init_reply("confirm_required"), ensure_ascii=False, sort_keys=True))
        return 2
    result = initialize(args.db, args.floor_ms)
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0 if result.get("ok") else 2


if __name__ == "__main__":
    raise SystemExit(main())
