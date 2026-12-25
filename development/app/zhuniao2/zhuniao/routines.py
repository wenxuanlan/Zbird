"""内置周期事务：意向拥有日历和交模事实，整理器只拥有阅读进度。

心跳只负责提供空闲机会。无额外线程、模型循环或从聊天中识别任务的逻辑。
"""
from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
import json
import threading

from . import autonomy_state, db, intention_events as events, intentions, main_runtime, recurrence, schedule
from .config import get_config

_DEFAULTS = {
    "memory": ("每日记忆整理", "有空可以回顾新材料，看看对人物、经历、知识和说法的认识有没有变化。"),
    "associations": ("联想词整理", "看看有没有值得留下的联想、别名或检索线索，也可以修订旧词或不改。"),
}
# 旧记忆整理直接沿用原键；联想词从未承接过它的完成记录。
_SUCCESS = {"memory": schedule.KEY_IMPRESSION_SUCCESS_MS, "associations": "routine_associations_success_ms"}
_START = {"memory": schedule.KEY_IMPRESSION_COVERAGE_START_MS, "associations": "routine_associations_start_ms"}
_COVERAGE = {"memory": db.DAILY_READ_COVERAGE, "associations": "routine_associations_coverage_v1"}
_ATTEMPT = {"memory": schedule.KEY_IMPRESSION_ATTEMPT_DAY, "associations": "routine_associations_attempt_day"}
_LOCK = threading.Lock()
_DAY = 86_400_000


def _get(conn, key):
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row[0] if row else ""


def _put(conn, key, value, ts):
    conn.execute("""INSERT INTO meta(key,value,updated_ms) VALUES(?,?,?)
                    ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_ms=excluded.updated_ms""",
                 (key, str(value), ts))


def _millis(value):
    if value.isascii() and value.isdecimal() and len(value) <= 16 and 0 < int(value) <= 8_640_000_000_000_000:
        return int(value)
    return None


def _blocked():
    state = autonomy_state.load()
    return state["still"] or state["phase"] == "unknown"


def enabled():
    cfg = get_config()
    return bool(cfg.get("worker_enabled", True) and cfg.get("learn_enabled", True) and not _blocked())


def ensure(now: int, hour: int, *, startup=False):
    """事务里一次性登记。升级不重复当日已尝试的整理，也不追补安装前的每日任务。"""
    today = schedule._local_day(now)
    with db.tx() as conn:
        first = _get(conn, schedule.KEY_IMPRESSION_FIRST_DAY)
        if not first:
            first = today
            _put(conn, schedule.KEY_IMPRESSION_FIRST_DAY, first, now)
        for key, topic in intentions.ROUTINE_IDS.items():
            marker = "routine_default:" + key
            default = _get(conn, marker)
            old = conn.execute("SELECT revision FROM intentions WHERE id=?", (key,)).fetchone()
            if old and (not default or default == str(hour)):
                continue
            if old and startup:
                # 单独恢复库时配置可能来自另一环境。已存的日历优先，
                # 只跟踪此后运行中对默认值的显式更改，不撤销旧库的待看机会。
                _put(conn, marker, hour, now)
                continue
            attempt = _get(conn, _ATTEMPT[topic])
            if not old and topic == "associations":
                # 旧主线本日已经整理过则明天再合批。不给新主题伪造历史已读位置。
                attempt = _get(conn, schedule.KEY_IMPRESSION_ATTEMPT_DAY)
                cutoff = _millis(_get(conn, _SUCCESS["memory"]))
                if cutoff:
                    _put(conn, _START[topic], max(cutoff, now - _DAY), now)
            try:
                start_day = date.fromisoformat(first if not old and topic == "memory" else today)
                if attempt:
                    start_day = max(start_day, date.fromisoformat(attempt) + timedelta(days=1))
                wall = datetime.combine(start_day, datetime.min.time()).replace(hour=hour)
                at = datetime.fromtimestamp(recurrence.local_ms(wall) / 1000, UTC).isoformat()
            except (ValueError, OverflowError, OSError):
                schedule.log.warning("周期整理 %s 的旧日期需要核对，未改写", topic)
                continue
            record = dict(id=key, conditions=[dict(kind="time", spec=dict(at=at, repeat="daily", zone="local"))])
            if not old:
                record["title"], record["body"] = _DEFAULTS[topic]
            intentions._save(conn, key, record, old[0] if old else 0, "builtin:calendar", now, seed=True)
            _put(conn, marker, hour, now)


def recover():
    """仅在署理代启动时恢复，不触碰普通意向已领的批次。"""
    events.recover(routines=True)
    with db.tx() as conn:
        conn.execute("UPDATE routine_runs SET status='unknown' WHERE status='running'")


def start(now):
    with _LOCK:
        recover()
        ensure(now, get_config().get("impression_study_hour", 23), startup=True)


def _current(conn, batch):
    row = conn.execute("""SELECT count(*) AS total,
        sum(i.state='active' AND e.status IN ('claimed','seen') AND e.batch_id=r.batch_id) AS active
        FROM routine_runs r JOIN intention_events e USING(event_id)
        LEFT JOIN intentions i USING(id,revision) WHERE r.batch_id=? AND r.status='running'""", (batch,)).fetchone()
    return row["total"] > 0 and row["total"] == row["active"]


def checkpoint(batch, previous):
    """连同批中的后续工具也重新检查，修改约定不是对旧动作的授权。"""
    def check(stage):
        if previous:
            previous(stage)
        from .brain import ThinkStopped
        if not enabled():
            raise ThinkStopped("内置周期事务已停止")
        with db.ro() as conn:
            if not _current(conn, batch):
                raise ThinkStopped("本次周期事务已修订或停止")
    return check


def _group(now):
    """只合并主题不同、资料起点和上次分片相同的机会。另一组在后续心跳处理。"""
    with db.tx() as conn:
        items = conn.execute("""SELECT e.id FROM intention_events e JOIN intentions i USING(id,revision)
            WHERE e.scope=? AND e.status='pending' AND i.state='active' AND e.due_ms<=?
            ORDER BY e.due_ms,e.rowid""", (events.ROUTINE_SCOPE, now))
        groups = {}
        for row in items:
            key = row[0]
            topic = intentions.ROUTINE_IDS[key]
            start = _get(conn, _SUCCESS[topic]) or _get(conn, _START[topic])
            if start and start != "0" and _millis(start) is None:
                schedule.log.warning("周期整理 %s 的旧进度需要核对，未改写", topic)
                continue
            since = int(start) if start else max(0, now - _DAY)
            if not start:
                # 首次出现待看机会就固定下限，不因忙碌或重启每天向后滑。
                _put(conn, _START[topic], since, now)
            progress = _get(conn, _COVERAGE[topic])
            groups.setdefault((since, progress), set()).add(key)
        if groups:
            (since, _), keys = next(iter(groups.items()))
            return since, keys


def _begin(batch, now):
    rows = events.items(batch)
    if not rows:
        return ()
    topics = tuple(dict.fromkeys(intentions.ROUTINE_IDS[r["id"]] for r in rows))
    with db.tx() as conn:
        previous = {_ATTEMPT[t]: _get(conn, _ATTEMPT[t]) for t in topics}
        revisions = {row["event_id"]: row["revision"] for row in rows}
        for row in rows:
            topic = intentions.ROUTINE_IDS[row["id"]]
            stamp = json.loads(row["evidence_ref"])["last_ms"]
            _put(conn, _ATTEMPT[topic], schedule._local_day(stamp), now)
            conn.execute("""INSERT INTO routine_runs(event_id,batch_id,status,ts_ms,shared)
                VALUES(?,?,'running',?,?) ON CONFLICT(event_id) DO UPDATE SET
                batch_id=excluded.batch_id,status='running',ts_ms=excluded.ts_ms,shared=excluded.shared,
                remaining=NULL,changes=NULL""", (row["event_id"], batch, now, len(topics) > 1))
    return topics, previous, revisions


def _settle(batch, begun, since, result, now):
    topics, previous, revisions = begun
    status = result.get("status", "failed")
    cutoff = result.get("until_ms")
    if result.get("ok") is True:
        status = "completed" if type(cutoff) is int and since <= cutoff <= now else "invalid_cutoff"
    elif status not in ("skipped", "partial", "unknown", "busy"):
        status = "failed"
    active = enabled()
    with db.tx() as conn:
        states = conn.execute("""SELECT e.event_id,e.revision,e.status,e.submitted_ms,e.batch_id,i.state FROM routine_runs r
            JOIN intention_events e USING(event_id) LEFT JOIN intentions i USING(id,revision)
            WHERE r.batch_id=?""", (batch,)).fetchall()
        if status == "unknown" or any(s["status"] == "unknown" or (s["status"] == "claimed" and s["submitted_ms"] is not None)
               for s in states):
            status = "unknown"
        elif status == "busy" and all(s["submitted_ms"] is None for s in states):
            # 工作线程预检之后又来了输入：没登记到主过程就不是一次整理尝试。
            for key, value in previous.items():
                if value:
                    _put(conn, key, value, now)
                else:
                    conn.execute("DELETE FROM meta WHERE key=?", (key,))
            conn.execute("DELETE FROM routine_runs WHERE batch_id=?", (batch,))
            return dict(ok=False, status="busy")
        elif not active or any(s["state"] != "active" or s["status"] == "invalid"
                               or revisions.get(s["event_id"]) != s["revision"] for s in states):
            status = "invalidated"
        elif not states or not all(s["status"] == "seen" and s["batch_id"] == batch
                                   and s["submitted_ms"] is not None for s in states):
            # 预检失败、预算不足或没有整批交模。旧主过程可能已释放为 pending。
            status = "failed"
        for topic in topics:
            if status == "completed":
                _put(conn, _SUCCESS[topic], cutoff, now)
                conn.execute("DELETE FROM meta WHERE key=?", (_COVERAGE[topic],))
            key = next(k for k, name in intentions.ROUTINE_IDS.items() if name == topic)
            conn.execute("""UPDATE routine_runs SET status=?,ts_ms=?,remaining=?,changes=?
                WHERE batch_id=? AND event_id IN (SELECT event_id FROM intention_events WHERE id=?)""",
                (status, now, result.get("remaining"), result.get("changes_by_topic", {}).get(topic), batch, key))
        if status == "failed":
            # 明确失败的机会不在每分钟重复叫醒；下一期继续读未完材料。
            conn.execute("""UPDATE intention_events SET status='invalid',updated_ms=?
                WHERE event_id IN (SELECT event_id FROM routine_runs WHERE batch_id=?)
                AND status IN ('claimed','pending') AND submitted_ms IS NULL""", (now, batch))
    if status == "completed":
        return {"ok": True, "status": status, "新增": result.get("新增", 0), "until_ms": cutoff}
    if status == "partial":
        return result
    out = {"ok": False, "status": status}
    if result.get("为什么"):
        out["为什么"] = result["为什么"]
    return out


def tick(now):
    if not enabled():
        return dict(ok=False, status="disabled")
    hour = get_config().get("impression_study_hour", 23)
    if type(hour) is not int or not 0 <= hour <= 23:
        return dict(ok=False, status="invalid_hour")
    if not _LOCK.acquire(blocking=False):
        return dict(ok=False, status="busy")
    try:
        ensure(now, hour)
        events.collect_due(now, routines=True)
        group = _group(now)
        if not group:
            return dict(ok=False, status="already_attempted" if db.meta_get(_ATTEMPT["memory"]) else "not_due")
        try:
            host = main_runtime.current()
        except RuntimeError:
            host = None
        if host and hasattr(host, "activity_available") and not host.activity_available():
            return dict(ok=False, status="busy")
        since, keys = group
        batch = events.claim_batch(now, scope=events.ROUTINE_SCOPE, only_ids=keys)
        if not batch:
            return dict(ok=False, status="not_due")
        try:
            begun = _begin(batch, now)
            if not begun:
                return dict(ok=False, status="invalidated")
            topics = begun[0]
            from . import daily_impressions
            try:
                result = daily_impressions.run(since_ms=since, batch=batch, topics=topics,
                                               coverage_keys=tuple(_COVERAGE[t] for t in topics))
            except Exception as exc:
                schedule.log.warning("周期整理失败：%s", type(exc).__name__)
                result = {}
            return _settle(batch, begun, since, result or {}, schedule.now_ms())
        finally:
            events.release(batch)
    finally:
        _LOCK.release()


def report():
    items = []
    with db.ro() as conn:
        conn.execute("BEGIN")
        for key, topic in intentions.ROUTINE_IDS.items():
            row = intentions._get(conn, key)
            if not row:
                continue
            item = dict(id=key, routine=topic, state=row["state"], title=row["title"],
                        next_due_ms=row["conditions"][0]["next_due_ms"] if row["state"] == "active" else None,
                        last_success_ms=_millis(_get(conn, _SUCCESS[topic])))
            last = conn.execute("""SELECT r.status,r.ts_ms,r.remaining,r.changes,r.shared
                FROM routine_runs r JOIN intention_events e USING(event_id)
                WHERE e.id=? ORDER BY r.ts_ms DESC,r.rowid DESC LIMIT 1""", (key,)).fetchone()
            if last:
                item["last"] = {k: v for k, v in dict(last, shared=bool(last["shared"])).items() if v is not None}
            items.append(item)
    return dict(routines=items, routine_blocked=_blocked()) if items else {}
