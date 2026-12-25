"""长期约定与观察的只读概览。状态来自现行绑定，回执只认对应事件。"""
from __future__ import annotations

from . import autonomy_evidence, autonomy_state, db, work_events


_ERROR_CODES = frozenset({
    "timeout", "network", "http_status", "http_403", "http_429", "source_denied",
    "stale_source", "file_unavailable", "skill_unavailable", "capability_unavailable",
    "unsupported_encoding", "input_too_large", "invalid_data", "invalid_result",
    "empty", "structure", "unavailable", "failed",
})


def _usage(conn):
    """最近一次交模所在的整次执行。批次、意向和请求不是一一对应。"""
    cutoff = work_events.now_ms() - work_events.RETENTION_MS
    batch = conn.execute("""
        SELECT run_id,ts_ms FROM work_events
        WHERE kind='intention_batch' AND run_id!='' AND ts_ms>=?
          AND status IN ('seen','unknown','settlement_failed','pending')
        ORDER BY ts_ms DESC,id DESC LIMIT 1""", (cutoff,)).fetchone()
    if not batch:
        return None

    totals = dict(requests=0, failed=0, retries=0, input=0, output=0, cached=0, model_ms=0)
    seen = set()
    for row in conn.execute("""
            SELECT status,ms,details FROM work_events
            WHERE run_id=? AND kind='model_request' AND ts_ms>=? ORDER BY id DESC""",
                            (batch["run_id"], cutoff)):
        data = autonomy_evidence._details(row)
        request = data.get("request_id")
        if not isinstance(request, str) or not request or request in seen:
            continue
        seen.add(request)
        # 与运行现场共用分量缺报、非法缓存数和失败计数口径。
        autonomy_evidence._count_model(totals, data, row["status"], row["ms"])
    return dict(scope="shared_run", ts_ms=batch["ts_ms"], **{k: v if seen else None for k, v in totals.items()})


def _failure(conn, key):
    # 改字、调频和暂停不抹掉失败；换源、换方法或重绑则另起 series。
    return conn.execute("""
        SELECT r.finished_ms, o.last_error,
               (r.revision!=o.revision OR r.rule_revision!=o.rule_revision) AS previous
        FROM observations o JOIN intentions USING(id,revision)
        LEFT JOIN observation_runs r ON r.rowid=(
            SELECT rowid FROM observation_runs
            WHERE observation_id=o.observation_id AND series=o.series AND id=o.id
              AND status='failed' ORDER BY finished_ms DESC,rowid DESC LIMIT 1)
        WHERE o.id=? AND o.failure_count>0
        ORDER BY r.finished_ms DESC,o.observation_id LIMIT 1""", (key,)).fetchone()


def _item(conn, row):
    failure = _failure(conn, row["id"]) if row["failed"] else None
    code = failure["last_error"] if failure else ""
    event = None
    if row["event_id"]:
        event = dict(event_id=row["event_id"], revision=row["event_revision"], due_ms=row["due_ms"],
                     status=row["event_status"], disposition=row["disposition"],
                     receipt=row["receipt"], receipt_ms=row["receipt_ms"])
    return dict(
        id=row["id"], revision=row["revision"], title=row["title"], state=row["state"],
        report=row["report"], has_destination=bool(row["has_destination"]),
        has_conditions=bool(row["has_conditions"]), next_due_ms=row["next_due_ms"],
        unbound=bool(row["unbound"]), observation_paused=bool(row["observation_paused"]),
        running=bool(row["running"]), last_success_ms=row["last_success_ms"],
        awaiting_first=bool(row["awaiting_first"]), failed=bool(row["failed"]),
        previous_failure=bool(failure and failure["previous"]),
        failure_ms=failure["finished_ms"] if failure else None,
        error_code=code if code in _ERROR_CODES else None,
        last_event=event)


def read(limit: int = 6) -> dict:
    """先在所有现行意向中排故障和断联，再截取；不从普通正文推断约定。"""
    wake_enabled = autonomy_state.intention_enabled()
    with db.ro() as conn:
        conn.execute("BEGIN")
        rows = conn.execute("""
            WITH health AS (
                SELECT i.id,i.revision,i.state,i.updated_ms,substr(i.title,1,48) AS title,
                       json_extract(v.snapshot,'$.commitment.report') AS report,
                       json_extract(v.snapshot,'$.commitment.to')!='' AS has_destination,
                       count(c.condition_id)>0 AS has_conditions,
                       max(c.kind='event' AND o.observation_id IS NULL) AS unbound,
                       max(o.state='paused') AS observation_paused,
                       max(o.failure_count>0) AS failed,
                       max(o.last_success_ms) AS last_success_ms,
                       max(r.run_id IS NOT NULL) AS running,
                       max(o.state='active' AND o.failure_count=0 AND o.last_success_ms IS NULL
                           AND r.run_id IS NULL) AS awaiting_first,
                       min(CASE WHEN i.state='active' THEN
                           CASE WHEN o.state='active' THEN o.next_due_ms ELSE c.next_due_ms END
                       END) AS next_due_ms
                FROM intentions i JOIN intention_versions v USING(id,revision)
                LEFT JOIN intention_conditions c USING(id,revision)
                LEFT JOIN observations o USING(id,revision,condition_id)
                LEFT JOIN observation_runs r ON r.observation_id=o.observation_id AND r.series=o.series
                    AND r.rule_revision=o.rule_revision AND r.revision=o.revision AND r.status='running'
                WHERE i.state!='closed'
                GROUP BY i.id
                HAVING report IN ('changes','each') OR max(c.kind='event')
            )
            SELECT h.*, card.event_id,e.revision AS event_revision,e.due_ms,e.status AS event_status,
                   e.disposition, CASE WHEN p.status='sending' THEN 'unknown' ELSE p.status END AS receipt,
                   p.updated_ms AS receipt_ms, count(*) OVER () AS total
            FROM health h
            LEFT JOIN intention_events e ON e.rowid=(
                SELECT rowid FROM intention_events x WHERE x.id=h.id AND x.status!='invalid'
                  AND (x.occurrence_key NOT LIKE 'observation:%' OR EXISTS (
                      SELECT 1 FROM observation_runs r JOIN observations o USING(observation_id,series)
                      WHERE r.event_id=x.event_id AND r.event_id!='' AND o.id=h.id AND o.revision=h.revision))
                ORDER BY x.due_ms DESC,x.rowid DESC LIMIT 1)
            -- 最近事实按到点时间、入账顺序选；同一张卡的回执只挂在最小编号上。
            LEFT JOIN intention_events card ON card.event_id=CASE
                WHEN e.batch_id!='' AND e.status='seen' THEN (
                    SELECT min(s.event_id) FROM intention_events s
                    WHERE s.batch_id=e.batch_id AND s.id=e.id AND s.revision=e.revision
                      AND s.occurrence_key=e.occurrence_key AND s.status='seen')
                ELSE e.event_id END
            LEFT JOIN commitment_reports p ON p.event_id=card.event_id
            ORDER BY CASE WHEN h.failed THEN 0
                          WHEN p.status IN ('sending','unknown','partial','not_sent') OR e.status='unknown' THEN 1
                          WHEN h.unbound THEN 2
                          WHEN h.state='paused' OR h.observation_paused THEN 3
                          WHEN h.awaiting_first THEN 4 ELSE 5 END,
                     h.report IS NULL,h.next_due_ms IS NULL,h.next_due_ms,h.updated_ms DESC,h.id
            LIMIT ?""", (limit,)).fetchall()
        return dict(wake_enabled=wake_enabled, total=rows[0]["total"] if rows else 0,
                    items=[_item(conn, row) for row in rows], usage=_usage(conn))
