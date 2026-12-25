"""按意向登记持续观察。时钟只领取、核对与结算，取数不持有数据库事务。"""
from __future__ import annotations

from collections import Counter
from itertools import groupby
import json
from uuid import uuid4

from . import db, execution, intention_events, intentions, observation_program
from .textutil import now_ms as _now, truncate

_SKILL_FIELDS = {"skill_id", "skill_revision"}
_FIELDS = {"observation_id", "id", "revision", "condition_id", "state", "source_ref", "script_path",
           "mode", "interval_ms", "next_due_ms", "initial"} | _SKILL_FIELDS
_MAX = 2**63 - 1
_SUCCESS = ("baseline", "initial", "unchanged", "changed")


def _json(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))


def _number(value, *, minimum=0):
    if type(value) is not int or not minimum <= value <= _MAX:
        raise ValueError("时间、版本和间隔请填有效整数。")
    return value


def _required(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("请填写完整的观察来源和关联编号。")
    return value


def _decode(row):
    if not row:
        return None
    data = dict(row)
    for key in ("program", "baseline", "value", "diff"):
        if key in data and data[key] is not None:
            data[key] = json.loads(data[key])
    if "initial" in data:
        data["initial"] = bool(data["initial"])
    if "skill_id" in data and data["skill_id"] is None:
        del data["skill_id"], data["skill_revision"]
    return data


def _get(conn, key):
    return _decode(conn.execute("""
        SELECT o.*, s.skill_id, s.skill_revision FROM observations o
        LEFT JOIN observation_skills s USING(observation_id,rule_revision)
        WHERE observation_id=?""", (key,)).fetchone())


def _pin(data):
    if "skill_id" in data:
        return data["skill_id"], data["skill_revision"]


def _present(row, cache=None):
    """依赖是此刻的目录状态，不存入观察列或历史快照。"""
    if not row or "skill_id" not in row:
        return row
    from . import skills
    pin = _pin(row)
    if cache is None:
        cache = {}
    if pin not in cache:
        cache[pin] = skills.binding_available(*pin)
    return dict(row, skill_available=cache[pin])


def get(observation_id: str) -> dict | None:
    with db.ro() as conn:
        row = _get(conn, _required(observation_id))
    return _present(row)


def record_trial(link: dict, *, ok: bool, diagnostic=None):
    """link 取自已读意向，不能从试跑参数指定版本。每一版只留最后一次状态。"""
    if not link:
        return
    data = {"status": "ok" if ok else "failed"}
    if not ok and observation_program.diagnostic_text(diagnostic):
        data["diagnostic"] = diagnostic
    db.meta_set(f"observation_trial:{link['id']}:{link['revision']}", _json(data))


def _latest_trial(conn, key):
    row = conn.execute("""
        SELECT i.id,i.revision,m.updated_ms,m.value FROM intentions i
        JOIN meta m ON m.key='observation_trial:'||i.id||':'||i.revision WHERE i.id=?""", (key,)).fetchone()
    if not row:
        return None
    try:
        data = json.loads(row["value"])
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict) or data.get("status") not in ("ok", "failed"):
        return None
    trial = dict(id=row["id"], revision=row["revision"], updated_ms=row["updated_ms"], status=data["status"])
    if trial["status"] == "failed" and observation_program.diagnostic_text(data.get("diagnostic")):
        trial["diagnostic"] = data["diagnostic"]
    return trial


def summary(*, id: str = "") -> dict:
    """本版运行、同系列历史和最近线索分开查。连续未变化不能抹去尚未看的变化。"""
    if not isinstance(id, str):
        raise ValueError("意向编号须为文本。")
    with db.ro() as conn:
        conn.execute("BEGIN")
        rows = conn.execute("""
            SELECT o.observation_id,o.rule_revision,o.id,o.revision,o.condition_id,o.state,o.source_ref,
                   i.revision AS current_revision,i.state AS intention_state,
                   o.script_path,o.script_version,json_extract(o.program,'$.max_age_ms') AS max_age_ms,
                   o.mode,o.interval_ms,o.next_due_ms,o.initial,o.last_success_ms,
                   o.failure_count,o.last_error,o.created_ms,o.updated_ms,o.workspace_key,o.context_id,o.source,
                   s.skill_id,s.skill_revision,r.status AS last_run_status,
                   coalesce(r.finished_ms,r.started_ms) AS last_run_ms,
                   h.status AS previous_run_status,coalesce(h.finished_ms,h.started_ms) AS previous_run_ms,
                   CASE WHEN f.run_id IS NOT NULL THEN e.status END AS last_event_status,
                   CASE WHEN f.run_id IS NOT NULL AND json_valid(e.evidence_ref)
                             AND json_extract(e.evidence_ref,'$.recovered')=1 THEN 'restored'
                        ELSE f.status END AS last_event_kind,f.finished_ms AS last_event_ms
            FROM observations o JOIN intentions i ON i.id=o.id
            LEFT JOIN observation_skills s USING(observation_id,rule_revision)
            LEFT JOIN observation_runs r ON r.rowid=(
                SELECT rowid FROM observation_runs
                WHERE observation_id=o.observation_id AND rule_revision=o.rule_revision AND revision=o.revision
                ORDER BY scheduled_ms DESC LIMIT 1)
            -- 只在本版尚未运行时补历史。暂停撤回交付资格，但不抹去同系列的取数事实。
            LEFT JOIN observation_runs h ON h.rowid=CASE WHEN r.rowid IS NULL THEN (
                SELECT rowid FROM observation_runs
                WHERE observation_id=o.observation_id AND id=o.id AND series=o.series AND rule_revision>=o.series
                ORDER BY rule_revision DESC,scheduled_ms DESC LIMIT 1) END
            -- 用 _event 的唯一发生键定位最近线索，不倒扫两次变化之间的所有运行。
            LEFT JOIN intention_events e ON e.id=o.id AND e.condition_id=o.condition_id AND e.revision=o.revision
                AND e.occurrence_key='observation:'||o.observation_id||':'||o.transition
            LEFT JOIN observation_runs f ON f.event_id=e.event_id AND f.event_id!=''
                AND f.observation_id=o.observation_id AND f.series=o.series AND f.rule_revision>=o.delivery_from
            WHERE (?='' OR o.id=?) ORDER BY o.created_ms DESC,o.observation_id""", (id, id)).fetchall()
        trial = _latest_trial(conn, id) if id else None
    cache = {}
    result = {"items": [_present(_decode(row), cache) for row in rows]}
    if trial:
        result["trial"] = trial
    return result


def listing(*, id: str = "") -> list[dict]:
    return summary(id=id)["items"]


def runs(observation_id: str, limit: int = 20) -> list[dict]:
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("运行条数请填 1–100。")
    rows = db.rows("""
        SELECT r.run_id,r.observation_id,r.rule_revision,r.id,r.revision,r.condition_id,r.scheduled_ms,
               r.started_ms,r.finished_ms,r.elapsed_ms,r.status,r.error,r.event_id,
               CASE WHEN json_valid(e.evidence_ref) THEN json_extract(e.evidence_ref,'$.recovered') END AS recovered,
               CASE WHEN p.status='sending' THEN 'unknown' ELSE p.status END AS report_status
        FROM observation_runs r
        LEFT JOIN intention_events e ON e.event_id=r.event_id AND r.event_id!=''
        LEFT JOIN commitment_reports p ON p.event_id=e.event_id
        WHERE r.observation_id=? ORDER BY r.rowid DESC LIMIT ?""", (_required(observation_id), limit))
    for row in rows:
        row["recovered"] = row["recovered"] == 1
    return rows


def _run(conn, run_id):
    row = _decode(conn.execute("""
        SELECT r.*, json_extract(v.snapshot,'$.source_ref') AS source_ref,
               json_extract(v.snapshot,'$.script_path') AS script_path,
               json_extract(v.snapshot,'$.script_version') AS script_version,
               json_extract(v.snapshot,'$.workspace_key') AS workspace_key
        FROM observation_runs r JOIN observation_versions v USING(observation_id,rule_revision)
        WHERE run_id=?""", (run_id,)).fetchone())
    # 同版排期唯一且递增，版本修订可重新排期。只回看同一基线序列，不取今天的值冒充旧证据。
    if row and row["status"] == "unchanged" and row["value"] is None:
        previous = conn.execute("""
            SELECT value FROM observation_runs WHERE observation_id=:observation_id AND series=:series
            AND value IS NOT NULL AND (rule_revision,scheduled_ms)<(:rule_revision,:scheduled_ms)
            ORDER BY rule_revision DESC,scheduled_ms DESC LIMIT 1""", row).fetchone()
        if previous:
            row["value"] = json.loads(previous[0])
    return row


def get_run(run_id: str) -> dict | None:
    with db.ro() as conn:
        return _run(conn, _required(run_id))


def revise(conn, old, new):
    """意向修订同事务换版。条件已变就停留在历史版本，必须显式重绑。"""
    previous = {c["condition_id"]: c for c in old["conditions"] if c["kind"] == "event"}
    for cond in new["conditions"]:
        cid = cond["condition_id"]
        if cid in previous and intentions.same_condition(previous[cid], cond):
            conn.execute("""UPDATE observations SET revision=?
                            WHERE id=? AND revision=? AND condition_id=?""",
                         (new["revision"], old["id"], old["revision"], cid))


def _prepare(rule, old, stamp):
    data = dict(state="active", mode="fact", script_path="", next_due_ms=stamp, initial=False)
    data.update(old or {})
    if _SKILL_FIELDS & rule.keys():
        if not _SKILL_FIELDS <= rule.keys() or "script_path" in rule:
            raise ValueError("请一起指定 skill_id 和 skill_revision，或单独填写 script_path。")
        _required(rule["skill_id"])
        _number(rule["skill_revision"], minimum=1)
    elif "script_path" in rule:
        for field in _SKILL_FIELDS:
            data.pop(field, None)
    data.update(rule)
    for key in ("id", "condition_id", "source_ref"):
        _required(data.get(key))
    _number(data.get("revision"), minimum=1)
    _number(data.get("interval_ms"), minimum=1)
    _number(data["next_due_ms"])
    if data["mode"] not in ("fact", "semantic") or data["state"] not in ("active", "paused"):
        raise ValueError("读取方式为 fact 或 semantic，状态为 active 或 paused。")
    if type(data["initial"]) is not bool or not isinstance(data["script_path"], str):
        raise ValueError("请核对首次提示和脚本路径。")
    root = observation_program.workspace_key()
    if old and old["workspace_key"] != root:
        raise ValueError("工作区已切换，请在当前工作区重新登记。")
    if not old or "source_ref" in rule or data["state"] == "active":
        observation_program.validate_source(data["source_ref"])
    if "skill_id" in data:
        # 原绑定即使失去依赖也能暂停，不必重新读取工作区脚本。
        if "skill_id" in rule or data["state"] == "active":
            from . import skills
            skill = skills.binding(*_pin(data))
            data.update(script_path="", program=skill["program"], script_version=skill["script_version"])
    elif not old or "script_path" in rule:
        data["program"], data["script_version"] = observation_program.load_program(data["script_path"])
    observation_program.validate_freshness(data["source_ref"], data["program"])
    if observation_program.workspace_key() != root:
        raise ValueError("工作区已切换，请重新登记。")
    data["workspace_key"] = root
    return data


def save(rule: dict, *, expected_revision: int, source: str, now_ms: int | None = None) -> dict:
    """脚本只在显式登记时读取。在提交前重新核对规则和意向两个版本。"""
    if not isinstance(rule, dict) or rule.keys() - _FIELDS:
        raise ValueError("不是可编辑的观察规则字段。")
    _number(expected_revision)
    _required(source)
    stamp = _number(_now() if now_ms is None else now_ms)
    key = _required(rule["observation_id"]) if "observation_id" in rule else uuid4().hex
    old = None
    if "observation_id" in rule:
        with db.ro() as conn:
            old = _get(conn, key)
    if old and old["rule_revision"] != expected_revision:
        return {"conflict": True, "current": _present(old)}
    if not old and ("observation_id" in rule or expected_revision):
        raise ValueError("没有这项观察；新建请用版本 0。")
    data = _prepare(rule, old, stamp)
    ctx = execution.current()
    data.update(observation_id=key, rule_revision=expected_revision + 1, source=source,
                context_id=ctx.id if ctx else "", created_ms=old["created_ms"] if old else stamp,
                updated_ms=stamp)
    conflict = _commit(data, rule, expected_revision)
    if conflict:
        return {"conflict": True, "current": _present(conflict)}
    return _present(data)


def _commit(data, rule, expected_revision):
    key = data["observation_id"]
    with db.tx() as conn:
        current = _get(conn, key)
        if current and current["rule_revision"] != expected_revision:
            return current
        if "skill_id" in data and ("skill_id" in rule or data["state"] == "active"):
            from . import skills
            if not skills.check_binding(conn, *_pin(data)):
                raise ValueError("选定的技能版本已不可用。")
        condition = conn.execute("""SELECT c.spec FROM intention_conditions c JOIN intentions USING(id,revision)
            WHERE id=:id AND revision=:revision AND condition_id=:condition_id AND kind='event'""", data).fetchone()
        if not condition:
            raise ValueError("请重新读取意向，关联现行版本的 event 条件。")
        if current:
            binding = ("id", "revision", "condition_id")
            rebind = any(current[k] != data[k] for k in binding)
            if rebind and not {"revision", "condition_id"} <= rule.keys():
                raise ValueError("重新绑定请明确提供意向版本和条件编号。")
            # 装载脚本期间已经完成的取数不能被旧表单覆盖。
            for field in ("baseline", "last_success_ms", "failure_count", "last_error", "transition", "series"):
                data[field] = current[field]
            if "next_due_ms" not in rule:
                data["next_due_ms"] = current["next_due_ms"]
            if rebind or _pin(current) != _pin(data) or any(
                    current[k] != data[k] for k in ("source_ref", "script_version", "mode")):
                data.update(baseline=None, last_success_ms=None, failure_count=0, last_error="",
                            series=data["rule_revision"])
            if data["state"] == "paused" or data["series"] != current["series"]:
                _withdraw(conn, data)
        else:
            data.update(baseline=None, last_success_ms=None, failure_count=0, last_error="",
                        series=1, delivery_from=1, transition=0)
        _write_version(conn, data)


def _withdraw(conn, data):
    # 已提交的批次保留回执，但旧一轮的动作资格不会随重新开启复活。
    data["delivery_from"] = data["rule_revision"]
    conn.execute("""UPDATE intention_events SET status='invalid',batch_id='',updated_ms=:updated_ms
        WHERE status IN ('pending','claimed') AND submitted_ms IS NULL
        AND event_id IN (SELECT event_id FROM observation_runs WHERE observation_id=:observation_id AND event_id!='')""",
                 data)


def _write_version(conn, data):
    # 观察列不含技能投影；每一版的引用单独受两个外键保护。
    bound = {k: v for k, v in data.items() if k not in _SKILL_FIELDS}
    bound.update(program=_json(data["program"]),
                 baseline=None if data["baseline"] is None else _json(data["baseline"]))
    if data["rule_revision"] == 1:
        cols, values = ",".join(bound), ",".join(f":{k}" for k in bound)
        conn.execute(f"INSERT INTO observations({cols}) VALUES({values})", bound)
    else:
        cols = ",".join(f"{k}=:{k}" for k in bound if k != "observation_id")
        conn.execute(f"UPDATE observations SET {cols} WHERE observation_id=:observation_id", bound)
    conn.execute("""INSERT INTO observation_versions(observation_id,rule_revision,snapshot,source,context_id,updated_ms)
                    VALUES(:observation_id,:rule_revision,:snapshot,:source,:context_id,:updated_ms)""",
                 dict(bound, snapshot=_json(data)))
    if "skill_id" in data:
        conn.execute("""INSERT INTO observation_skills(observation_id,rule_revision,skill_id,skill_revision)
                        VALUES(:observation_id,:rule_revision,:skill_id,:skill_revision)""", data)


def disable_skill(conn, skill_id, stamp):
    """与技能停用同事务修订当前引用；不跨过旧版，也不依赖工作区仍可访问。"""
    rows = conn.execute("""
        SELECT o.*, s.skill_id, s.skill_revision FROM observations o
        JOIN observation_skills s USING(observation_id,rule_revision)
        WHERE s.skill_id=? AND o.state='active'""", (skill_id,)).fetchall()
    for row in rows:
        data = _decode(row)
        data.update(rule_revision=data["rule_revision"] + 1, state="paused", updated_ms=stamp,
                    source="system:skill_disabled", context_id="")
        _withdraw(conn, data)
        # 失效在此刻就已确定；即使旧作业回执前重启，也不应改判为 unknown。
        conn.execute("""UPDATE observation_runs SET status='stale',finished_ms=:updated_ms
                        WHERE observation_id=:observation_id AND status='running'""", data)
        _write_version(conn, data)


def claim_due(now_ms: int) -> dict | None:
    """同一规则同一时间最多领一次。停机后只取本次可用材料，不补跑过去的每个时刻。"""
    _number(now_ms)
    root = observation_program.workspace_key()
    with db.tx() as conn:
        row = conn.execute("""
            SELECT o.*, s.skill_id, s.skill_revision FROM observations o JOIN intentions i USING(id,revision)
            LEFT JOIN observation_skills s USING(observation_id,rule_revision)
            LEFT JOIN personal_skills p ON p.skill_id=s.skill_id
            WHERE o.state='active' AND i.state='active' AND o.workspace_key=? AND o.next_due_ms<=?
            AND (s.skill_id IS NULL OR p.state='active')
            AND NOT EXISTS (SELECT 1 FROM observation_runs r WHERE r.observation_id=o.observation_id
                            AND r.status='running')
            ORDER BY next_due_ms,observation_id LIMIT 1""", (root, now_ms)).fetchone()
        if not row:
            return None
        job = _decode(row)
        interval = row["interval_ms"]
        scheduled = now_ms - (now_ms - row["next_due_ms"]) % interval
        following = scheduled + interval
        job.update(run_id=uuid4().hex, scheduled_ms=scheduled, started_ms=now_ms)
        conn.execute("""INSERT INTO observation_runs(run_id,observation_id,rule_revision,id,revision,condition_id,
                        series,scheduled_ms,started_ms,interval_ms,status)
                        VALUES(:run_id,:observation_id,:rule_revision,:id,:revision,:condition_id,
                               :series,:scheduled_ms,:started_ms,:interval_ms,'running')""", job)
        conn.execute("UPDATE observations SET next_due_ms=? WHERE observation_id=?",
                     (following if following <= _MAX else None, job["observation_id"]))
        return job


def _current(conn, job, root):
    return conn.execute("""
        SELECT 1 FROM observation_runs r JOIN observations o
            USING(observation_id,rule_revision,id,revision,condition_id)
        JOIN intentions i USING(id,revision)
        WHERE r.run_id=:run_id AND o.observation_id=:observation_id AND o.rule_revision=:rule_revision
          AND o.workspace_key=:root AND r.status='running' AND o.state='active' AND i.state='active'""",
        dict(job, root=root)).fetchone() is not None


def is_current(job: dict) -> bool:
    root = observation_program.workspace_key()
    with db.ro() as conn:
        return _current(conn, job, root)


def source_scope():
    from . import config
    with config.hold_workspace_config():
        return observation_program.workspace_key(), frozenset(config.get_config().get("observation_urls", ()))


def expired_events(conn, batch_id: str, request_id: str | None = None, *, allowed=None) -> set[str]:
    """只核对该批次中与观察关联的证据。调频保留事实，暂停或换取数方式则撤回。"""
    root, urls = allowed or source_scope()
    rows = conn.execute("""
        SELECT e.event_id, o.workspace_key, o.source_ref,
               (o.state!='active' OR r.series!=o.series OR r.rule_revision<o.delivery_from) AS stale
        FROM intention_events e
        JOIN observation_runs r ON r.event_id=e.event_id AND r.event_id!=''
        JOIN observations o ON o.observation_id=r.observation_id
        WHERE e.batch_id=? AND (? IS NULL OR e.request_id=?) AND e.status IN ('claimed','seen')
        """, (batch_id, request_id, request_id))
    return {key for key, workspace, source, stale in rows
            if stale or workspace != root or (source.startswith("https://") and source not in urls)}


def withdraw_unsubmitted(conn, batch_id, allowed):
    ids = expired_events(conn, batch_id, allowed=allowed)
    if not ids:
        return 0
    return conn.executemany("""
        UPDATE intention_events SET status='invalid', batch_id='', updated_ms=?
        WHERE event_id=? AND status='claimed' AND submitted_ms IS NULL
    """, ((_now(), key) for key in ids)).rowcount


def events_current(conn, batch_id: str, request_id: str) -> bool:
    """与调用方的意向版本和已见条数复核使用同一读取快照。"""
    return not expired_events(conn, batch_id, request_id)


def recover(now_ms: int):
    db.run("""UPDATE observation_runs SET status='unknown',error='interrupted',finished_ms=?
              WHERE status='running'""", (_number(now_ms),))


def _shape(value):
    """混合数组的候选形状按字段和嵌套结构索引，不按 Python 外壳类型覆盖。"""
    if isinstance(value, dict):
        return dict, frozenset((key, _shape(v)) for key, v in value.items())
    if isinstance(value, list):
        return list, frozenset(map(_shape, value))
    if isinstance(value, str):
        return str, bool(value.strip())
    return type(value)


def _compatible(old, new):
    """缺了原字段或字段换了类型不能算更新。列表允许条数变化。"""
    if type(new) is not type(old):
        return False
    if isinstance(old, dict):
        return all(k in new and _compatible(v, new[k]) for k, v in old.items())
    if isinstance(old, list) and old:
        if not new:
            return False
        if len(old) == len(new):
            return all(_compatible(a, b) for a, b in zip(old, new))
        examples = set(map(_shape, old))
        return all(_shape(v) in examples for v in new)
    return not (isinstance(old, str) and old.strip() and not new.strip())


def _difference(old, new, mode):
    """事实比较给出有变化的字段前后值；语义材料只带新增行，重复段落按次数抵消。"""
    if isinstance(new, dict):
        return {k: _difference(old[k], v, mode) if k in old else v for k, v in new.items()
                if k not in old or _json(old[k]) != _json(v)}
    if mode == "fact":
        return {"before": old, "after": new}
    if isinstance(new, (str, list)):
        before, after = (old.splitlines(), new.splitlines()) if isinstance(new, str) else (old, new)
        counts = Counter(map(_json, before))
        added = []
        for item in after:
            key = _json(item)
            if counts[key]:
                counts[key] -= 1
            else:
                added.append(item)
        return {"added": added, "removed_count": sum(counts.values())}
    return new


def _result(rule, sample):
    if sample.get("ok") is not True:
        error = sample.get("error")
        if error in ("cancelled", "unknown"):
            return error, None, None, error
        return "failed", None, None, truncate(error, 80) if isinstance(error, str) and error else "failed"
    value, old = sample.get("value"), rule["baseline"]
    if value is None or (isinstance(value, str) and not value.strip()) or (
            isinstance(value, (list, dict)) and not value):
        return "failed", None, None, "empty"
    try:
        raw = _json(value)
        if len(raw.encode()) > observation_program.MAX_OUTPUT or type(json.loads(raw)) is not type(value):
            return "failed", None, None, "invalid_result"
        if old is None:
            return "initial" if rule["initial"] else "baseline", raw, None, ""
        if raw == _json(old):
            return "unchanged", raw, None, ""
        if not _compatible(old, value):
            return "failed", None, None, "structure"
        return "changed", raw, _json(_difference(old, value, rule["mode"])), ""
    except (ValueError, TypeError, RecursionError):
        return "failed", None, None, "invalid_result"


def _event(conn, rule, run, status, summary, finished, *, recovered):
    evidence = dict(observation_id=rule["observation_id"], run_id=run["run_id"], status=status,
                    source_ref=truncate(rule["source_ref"], 64))
    if recovered:
        evidence["recovered"] = True
    if status == "failed" and summary in ("http_403", "http_429"):
        reason = "来源拒绝访问" if summary == "http_403" else "来源限流"
        summary = f"{summary} {reason}，更新情况未知。保持启用会按退避规则再查。"
    elif status == "baseline":
        summary = "首检建立基线，不算上新。"
    elif status == "unchanged":
        summary = "本次检查无变化。"
    # 03 的紧凑入口只带短线索；完整原文和差异按运行编号展开。
    evidence["summary"] = truncate(summary, 100)
    while len(_json(evidence)) > 320 and len(evidence["summary"]) > 1:
        evidence["summary"] = truncate(evidence["summary"], len(evidence["summary"]) // 2)
    return intention_events.record(
        conn, id=rule["id"], revision=rule["revision"], condition_id=rule["condition_id"],
        occurrence_key=f"observation:{rule['observation_id']}:{rule['transition']}",
        evidence_ref=evidence, due_ms=finished)


def apply_sample(observation_id: str, rule_revision: int, run_id: str, sample: dict) -> dict:
    """结果、可靠基线、待看事件一起提交。重复回执和过期回执不能重新生效。"""
    root = observation_program.workspace_key()
    with db.tx() as conn:
        run = _run(conn, _required(run_id))
        if not run or run["observation_id"] != observation_id or run["rule_revision"] != _number(rule_revision):
            raise ValueError("观察运行编号与规则版本不匹配。")
        if run["status"] != "running":
            return run
        finished = _number(sample["finished_ms"])
        elapsed = _number(sample["elapsed_ms"])
        status, value, diff, error, event_id = "stale", None, None, "", ""
        if _current(conn, run, root):
            rule = _get(conn, observation_id)
            status, value, diff, error = _result(rule, sample)
            recovered = False
            if status in _SUCCESS:
                # 已在本事务核对现行版本。约定只影响线索节奏，不读取目的地或代为发送。
                report = conn.execute("""SELECT json_extract(snapshot,'$.commitment.report')
                                         FROM intention_versions WHERE id=? AND revision=?""",
                                      (rule["id"], rule["revision"])).fetchone()[0]
                recovered = report in ("changes", "each") and rule["failure_count"] > 0
                emit = status in ("changed", "initial") or report == "each" or recovered
            else:
                emit = status == "failed" and rule["last_error"] != error
            if emit:
                rule["transition"] += 1
                event_id = _event(conn, rule, run, status, error or diff or value, finished, recovered=recovered)
            if status in _SUCCESS:
                conn.execute("""UPDATE observations SET baseline=?,last_success_ms=?,
                                failure_count=0,last_error='',transition=? WHERE observation_id=?""",
                             (value, finished, rule["transition"], observation_id))
            elif status == "failed":
                count = rule["failure_count"] + 1
                delay = rule["interval_ms"] * (1 << min(count - 1, 5))
                following = run["scheduled_ms"] + delay
                conn.execute("""UPDATE observations SET failure_count=?,last_error=?,next_due_ms=?,
                                transition=? WHERE observation_id=?""",
                             (count, error, following if following <= _MAX else None,
                              rule["transition"], observation_id))
        if status == "unchanged":
            value = None
        conn.execute("""UPDATE observation_runs SET status=?,value=?,diff=?,error=?,event_id=?,
                        finished_ms=?,elapsed_ms=? WHERE run_id=?""",
                     (status, value, diff, error, event_id, finished, elapsed, run_id))
        return _run(conn, run_id)


def absence_evidence(conn, condition, due_ms):
    """按完成时刻归入各截止周期。只遍历实际运行，不展开停机期间的空周期。"""
    spec = condition["spec"]
    interval = spec.get("interval_ms")
    if type(interval) is not int or not 0 < interval <= _MAX:
        interval = 0
    first_due = condition["next_due_ms"]
    start = first_due - interval if interval else -1

    def period(row):
        if not interval:
            return due_ms
        when = row["finished_ms"] if row["finished_ms"] is not None else row["scheduled_ms"]
        return max(condition["next_due_ms"], due_ms - max(0, due_ms - when) // interval * interval)

    rows = conn.execute("""
        SELECT o.observation_id,o.state,o.created_ms,o.interval_ms AS current_interval,
               r.scheduled_ms,r.finished_ms,r.interval_ms,r.status
        FROM observations o JOIN intention_conditions c USING(id,revision,condition_id)
        LEFT JOIN observation_runs r ON r.observation_id=o.observation_id AND r.series=o.series
            AND r.scheduled_ms<=? AND (r.finished_ms IS NULL OR r.finished_ms>?)
        WHERE o.id=? AND o.revision=? AND c.kind='event' AND json_extract(c.spec,'$.key')=?
        ORDER BY o.observation_id,coalesce(r.finished_ms,r.scheduled_ms),r.scheduled_ms""",
        (due_ms, start, condition["id"], condition["revision"], spec["key"])).fetchall()
    changed = {period(r) for r in rows if r["status"] == "changed" and r["finished_ms"] <= due_ms}
    count = (1 + (due_ms - first_due) // interval if interval else 1) - len(changed)
    if not count:
        return None
    last_due = due_ms
    while first_due in changed:
        first_due += interval
    while last_due in changed:
        last_due -= interval

    successful = failed = uncertain = 0
    gap = False
    first = last = None
    checked = 0
    samples = (r for r in rows if r["status"] is not None and period(r) not in changed)
    for (_, cutoff), group in groupby(samples, key=lambda r: (r["observation_id"], period(r))):
        checked += 1
        begin = cutoff - interval if interval else -1
        previous = None
        for row in group:
            if previous is None:
                previous = max(begin, row["created_ms"] - row["interval_ms"])
                gap |= row["state"] != "active" or begin >= 0 and row["created_ms"] > begin
            when = row["finished_ms"]
            if when is None or when > due_ms:
                uncertain += 1
                continue
            if row["status"] == "failed":
                failed += 1
                continue
            if row["status"] not in _SUCCESS:
                uncertain += 1
                continue
            successful += 1
            gap |= row["scheduled_ms"] > previous + row["interval_ms"]
            previous = row["scheduled_ms"]
            first = when if first is None else min(first, when)
            last = when if last is None else max(last, when)
        gap |= cutoff >= previous + row["current_interval"]
    gap |= checked < count * len({r["observation_id"] for r in rows})
    coverage = "unknown" if not successful else "partial" if failed or uncertain or gap else "sampled"
    return dict(first_ms=first_due, last_ms=last_due, count=count, coverage=coverage,
                successful=successful, failed=failed, uncertain=uncertain,
                first_success_ms=first, last_success_ms=last)
