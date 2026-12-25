"""自主性诊断。历史按意向版本，近五天成本按执行上下文；共享请求不拆账。"""
from __future__ import annotations

from hashlib import sha256
import json
import re

from . import db, intentions, model_usage, work_events


_LIMIT = 100
_MODEL_KINDS = ("notice", "chat", "work", "other", "health", "impression")
_JOB_STATES = ("running", "baseline", "initial", "unchanged", "changed", "failed", "stale", "cancelled")
_STATUS = {
    "model_request": ("returned", "failed"),
    "vector_request": ("returned", "failed"),
    "observation_script": ("ok", "failed"),
    "tool_result": ("ok", "failed"),
    "message_sent": ("confirmed", "blocked", "not_sent", "rejected"),
}


def _id(value):
    return value if isinstance(value, str) and re.fullmatch("[0-9a-f]{32}", value) else ""


def _condition_id(value):
    # 只有条件编号允许自定义文本；保留关联，不回显原文。
    if not isinstance(value, str) or not value.strip():
        return ""
    return _id(value) or "ref-" + sha256(value.encode("utf-8")).hexdigest()[:16]


def _number(value):
    return value if type(value) is int and 0 <= value < 2**63 else None


def _known(value, choices):
    return value if value in choices else "unknown"


def _details(row):
    try:
        data = json.loads(row["details"])
    except (TypeError, ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def _history(conn, key):
    conditions = [dict(condition_id=_condition_id(r[0]), kind=_known(r[1], intentions.CONDITION_KINDS))
                  for r in conn.execute("""SELECT condition_id,kind FROM intention_conditions
                      WHERE id=? AND revision=? ORDER BY position LIMIT ?""", (*key, _LIMIT + 1))]
    jobs = [dict(observation_id=_id(r["observation_id"]), rule_revision=_number(r["rule_revision"]),
                 run_id=_id(r["run_id"]), status=_known(r["status"], _JOB_STATES),
                 elapsed_ms=_number(r["elapsed_ms"]), event_id=_id(r["event_id"]),
                 condition_id=_condition_id(r["condition_id"]))
            for r in conn.execute("""SELECT observation_id,rule_revision,run_id,status,elapsed_ms,event_id,condition_id
                FROM observation_runs WHERE id=? AND revision=? ORDER BY started_ms DESC,rowid DESC LIMIT ?""",
                                  (*key, _LIMIT + 1))]
    events = []
    for r in conn.execute("""
            SELECT e.event_id,e.condition_id,e.status,e.disposition,e.batch_id,e.request_id,e.submitted_ms,
                   e.scope NOT IN ('','routine:daily') AS chat,p.status AS report_status,p.updated_ms AS report_ms,
                   CASE WHEN submitted_ms IS NOT NULL AND batch_id!='' AND request_id!='' THEN (
                       SELECT count(*) FROM intention_events s WHERE s.batch_id=e.batch_id AND s.request_id=e.request_id
                       AND s.status IN ('claimed','unknown','seen') AND typeof(s.submitted_ms)='integer'
                       AND s.submitted_ms>=0) ELSE 0 END AS shared
            FROM intention_events e LEFT JOIN commitment_reports p ON p.event_id=e.event_id
            WHERE e.id=? AND e.revision=? ORDER BY e.due_ms DESC,e.rowid DESC LIMIT ?""",
                          (*key, _LIMIT + 1)):
        status = _known(r["status"], ("pending", "claimed", "invalid", "seen"))
        batch, request = _id(r["batch_id"]), _id(r["request_id"])
        submitted = _number(r["submitted_ms"]) if status not in ("pending", "invalid") else None
        if status == "seen" and submitted is None:
            status = "unknown"
        choice = _known(r["disposition"], ("", "none", "continue", "reschedule", "close")) if status == "seen" else ""
        event = dict(event_id=_id(r["event_id"]), condition_id=_condition_id(r["condition_id"]), status=status,
                     disposition=choice, batch_id=batch, request_id=request if submitted is not None else "",
                     submitted_ms=submitted, chat=bool(r["chat"]),
                     shared_count=r["shared"] if submitted is not None and batch and request else 0)
        if r["report_status"] is not None:
            # sending 只说明已占位，不能据此判定已发送或未发送。
            event.update(report_status=_known(r["report_status"], ("confirmed", "unknown", "partial", "not_sent")),
                         report_ms=_number(r["report_ms"]))
        events.append(event)
    return dict(conditions=conditions, jobs=jobs, events=events)


def _sources(conn, key, cutoff):
    # 不限于展示的前 100 条。直接交模、同批回执和同执行后续请求是三种不同的证据。
    submitted = {}
    for r in conn.execute("""SELECT request_id,batch_id,event_id FROM intention_events
            WHERE id=? AND revision=? AND status IN ('claimed','seen','unknown')
            AND typeof(submitted_ms)='integer' AND submitted_ms>=0""", key):
        if all(_id(v) for v in r):
            submitted.setdefault(r["request_id"], set()).add((r["batch_id"], r["event_id"]))

    # 改字可自动推进 observations.revision，不能用当前绑定倒推登记时的版本。
    runs = {r[0] for r in conn.execute("""
        SELECT context_id FROM observation_versions WHERE context_id!=''
        AND EXISTS (SELECT 1 FROM work_events w WHERE w.run_id=context_id AND w.ts_ms>=?)
        AND CASE WHEN json_valid(snapshot) THEN
            json_extract(snapshot,'$.id')=? AND json_type(snapshot,'$.revision')='integer'
            AND json_extract(snapshot,'$.revision')=? AND json_extract(snapshot,'$.context_id')=context_id END""",
                                      (cutoff, *key)) if _id(r[0])}
    scripts = set()
    for r in conn.execute("""
            SELECT id,kind,run_id,status,details,
                CASE WHEN kind='observation_script' AND json_valid(details) THEN EXISTS(
                    SELECT 1 FROM observation_runs j WHERE j.run_id=json_extract(w.details,'$.run_id')
                    AND j.id=? AND j.revision=?) END AS job
            FROM work_events w WHERE ts_ms>=? AND run_id!='' AND (
                (? AND (kind='model_request' OR
                        (kind='intention_batch' AND status IN ('seen','unknown','settlement_failed'))))
                OR kind='observation_script' OR (kind='tool_result' AND tool='observations'))""",
                          (*key, cutoff, bool(submitted))):
        run = _id(r["run_id"])
        if not run:
            continue
        data = _details(r)
        kind = r["kind"]
        if kind in ("model_request", "intention_batch"):
            entries = submitted.get(_id(data.get("request_id")))
            if not entries:
                continue
            if kind == "intention_batch":
                ids = data.get("event_ids")
                batch = _id(data.get("batch_id"))
                if not isinstance(ids, list) or not any((batch, _id(v)) in entries for v in ids):
                    continue
        elif (data.get("id"), _number(data.get("revision"))) != key:
            continue
        elif kind == "observation_script":
            if not ((data.get("mode") == "scheduled" and r["job"])
                    or (data.get("mode") == "trial" and data.get("run_id") == "")):
                continue
            scripts.add(r["id"])
        elif not (data.get("action") == "test" or
                  (r["status"] == "ok" and data.get("action") in ("save", "get", "runs", "result"))):
            continue
        runs.add(run)
    return runs, submitted, scripts


def _add(totals, field, amount):
    if amount is None:
        totals[field] = None
    elif totals[field] is not None:
        totals[field] += amount


def _count_model(totals, data, status, ms):
    totals["requests"] += 1
    totals["failed"] += status == "failed"
    totals["retries"] += data.get("retry") is True
    _add(totals, "model_ms", ms)
    # 每个分量单独判缺报，不能用其他请求的已报部分充当完整合计。
    usage = {field: _number(data.get(field)) for field in ("input", "cached", "output")}
    if usage["input"] is not None and (usage["cached"] or 0) > usage["input"]:
        usage["cached"] = None
    for field, amount in usage.items():
        _add(totals, field, amount)
    return usage


def _measure(conn, cutoff, detail, key):
    totals = dict(requests=0, failed=0, retries=0, input=0, cached=0, output=0, model_ms=0,
                  vectors=0, vector_ms=0, scripts=0, script_ms=0)
    sql = """SELECT id,kind,run_id,status,tool,ms,CASE WHEN kind!='message_sent' THEN details ELSE '{}' END AS details
             FROM work_events WHERE ts_ms>=? AND run_id!='' """
    args = [cutoff]
    if key:
        runs, submitted, scripts = _sources(conn, key, cutoff)
        detail.update(requests=[], actions=[])
        sql += """AND kind IN ('model_request','vector_request','observation_script','tool_result','message_sent')
                  AND run_id IN (SELECT value FROM json_each(?))"""
        args.append(json.dumps(list(runs)))
    else:
        sql += "AND kind IN ('model_request','vector_request','observation_script')"
    seen = set()
    for r in conn.execute(sql + " ORDER BY id DESC", args):
        run = _id(r["run_id"])
        if not run:
            continue
        kind, ms = r["kind"], _number(r["ms"])
        status = _known(r["status"], _STATUS[kind])
        data = _details(r)
        if kind in ("model_request", "vector_request"):
            request = _id(data.get("request_id"))
            if not request or request in seen:
                continue
            seen.add(request)
        if kind == "model_request":
            usage = _count_model(totals, data, status, ms)
            if key and len(detail["requests"]) <= _LIMIT:
                retry = data.get("retry")
                detail["requests"].append(dict(
                    request_id=request, run_id=run, kind=_known(data.get("kind"), _MODEL_KINDS),
                    status=status, ms=ms, retry=retry if type(retry) is bool else None,
                    direct=request in submitted, **usage,
                    **(model_usage.failure_fields(data) if status == "failed" else {})))
            continue

        tool = ""
        if kind == "vector_request":
            totals["vectors"] += 1
            _add(totals, "vector_ms", ms)
            tool = _known(data.get("purpose"), ("query", "index", "other"))
        elif kind == "observation_script":
            if key and r["id"] not in scripts:
                continue
            totals["scripts"] += 1
            _add(totals, "script_ms", ms)
            tool = _known(data.get("mode"), ("scheduled", "trial", "preview"))
        elif kind == "tool_result":
            from .tools import TOOLS
            tool = r["tool"] if r["tool"] in TOOLS else "unknown"
        if key and len(detail["actions"]) <= _LIMIT:
            # 可能部分已发而整次失败；报告外发和调用状态互不覆盖。
            emitted = kind == "tool_result" and data.get("emitted") is True
            detail["actions"].append(dict(event_id=r["id"], run_id=run, kind=kind, tool=tool,
                                          status=status, emitted=emitted, ms=ms))
    if not totals["requests"]:
        totals.update(input=None, cached=None, output=None)
    return totals


def read(intention_id: str | None, revision: int | None) -> dict | None:
    with db.ro() as conn:
        conn.execute("BEGIN")
        cutoff = work_events.now_ms() - work_events.RETENTION_MS
        key = None
        if intention_id is None:
            rows = conn.execute("""SELECT id,revision,state FROM intentions
                                  ORDER BY updated_ms DESC,id DESC LIMIT 21""").fetchall()
            recent = [dict(id=r["id"], revision=_number(r["revision"]), state=_known(r["state"], intentions.STATES))
                      for r in rows[:20] if _id(r["id"])]
            result = dict(recent=recent, truncated=len(rows) > 20)
        else:
            row = conn.execute("""SELECT i.revision,v.revision FROM intentions i JOIN intention_versions v USING(id)
                WHERE i.id=? AND v.revision=coalesce(?,i.revision)""", (intention_id, revision)).fetchone()
            if row is None or not all(_number(v) for v in row):
                return None
            key = intention_id, row[1]
            result = dict(id=intention_id, revision=row[1], current_revision=row[0], **_history(conn, key))
        totals = _measure(conn, cutoff, result, key)
        if key:
            result["truncated"] = any(len(v) > _LIMIT for v in result.values() if isinstance(v, list))
            for name in ("conditions", "events", "jobs", "requests", "actions"):
                del result[name][_LIMIT:]
        return dict(result, totals=totals, cutoff_ms=cutoff)
