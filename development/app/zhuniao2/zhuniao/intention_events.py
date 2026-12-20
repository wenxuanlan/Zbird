"""意向事件事实账。数据库事务只领取和交接，不在锁内执行网络或模型调用。"""
from __future__ import annotations

import json
from uuid import uuid4

from . import db, intentions
from .textutil import now_ms as _now


def record(conn, *, id, revision, condition_id, occurrence_key, evidence_ref, due_ms, scope="") -> str:
    """用调用方的事务登记一项证据。只接收引用或结构化观察摘要，不取聊天原文。"""
    if not occurrence_key:
        return ""
    if not isinstance(evidence_ref, str):
        evidence_ref = json.dumps(evidence_ref, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    key = uuid4().hex
    added = conn.execute("""
        INSERT INTO intention_events(event_id,id,revision,condition_id,occurrence_key,evidence_ref,
                                     due_ms,scope,status,updated_ms)
        SELECT ?,id,revision,condition_id,?,?,?,?,'pending',?
        FROM intention_conditions JOIN intentions USING(id,revision)
        WHERE id=? AND revision=? AND condition_id=? AND state='active'
        ON CONFLICT(id,condition_id,occurrence_key) DO NOTHING""",
        (key, occurrence_key, evidence_ref, due_ms, scope, _now(), id, revision, condition_id))
    return key if added.rowcount else ""


def revise(conn, old, new):
    """保留未变条件的待看证据，但提交前必须按新版重新领取。已交批次不改历史。"""
    conditions = {c["condition_id"]: c for c in new["conditions"]} if new["state"] == "active" else {}
    for previous in old["conditions"]:
        cid = previous["condition_id"]
        current = conditions.get(cid)
        carry = current is not None and intentions.same_condition(previous, current)
        conn.execute("""
            UPDATE intention_events SET revision=?,status=?,batch_id='',updated_ms=?
            WHERE id=? AND revision=? AND condition_id=? AND status IN ('pending','claimed')
            AND submitted_ms IS NULL""",
            (new["revision"] if carry else old["revision"], "pending" if carry else "invalid",
             new["updated_ms"], old["id"], old["revision"], cid))


def absence_evidence(conn, condition, due_ms):
    """由同一意向、同一事件键的真实观测记录说明查到了什么。"""
    from . import observations
    return observations.absence_evidence(conn, condition, due_ms)


def _extend_clock(conn, condition, evidence):
    """主过程持续忙时，连续的同一周期只延长尚未领取的时钟范围。"""
    previous = conn.execute("""
        SELECT event_id,evidence_ref FROM intention_events
        WHERE id=? AND revision=? AND condition_id=? AND scope=''
          AND status='pending' AND submitted_ms IS NULL AND occurrence_key=?||':'||due_ms
        ORDER BY due_ms DESC LIMIT 1""",
        (condition["id"], condition["revision"], condition["condition_id"], condition["kind"])).fetchone()
    if previous is None:
        return False
    old = json.loads(previous["evidence_ref"])
    interval = evidence["interval_ms"]
    if old.get("interval_ms") != interval or old["last_ms"] + interval != evidence["first_ms"]:
        return False
    merged = dict(evidence, first_ms=old["first_ms"], count=old["count"] + evidence["count"])
    if condition["kind"] == "absence":
        # 相邻周期的检查互不重叠。不能由后一段的成功掩盖前一段的中断。
        for key in ("successful", "failed", "uncertain"):
            merged[key] += old.get(key, 0)
        if old.get("first_success_ms") is not None:
            merged["first_success_ms"] = old["first_success_ms"]
        if merged["last_success_ms"] is None:
            merged["last_success_ms"] = old.get("last_success_ms")
        if merged["successful"] and (old.get("coverage") != "sampled" or evidence["coverage"] != "sampled"):
            merged["coverage"] = "partial"
    conn.execute("UPDATE intention_events SET evidence_ref=?,updated_ms=? WHERE event_id=?",
                 (json.dumps(merged, ensure_ascii=False, separators=(",", ":")), _now(), previous["event_id"]))
    return True


def collect_due(now_ms: int) -> int:
    """每个时钟条件最多登记一次，合并停机期间的时点并原子推进游标。"""
    total = 0
    with db.tx() as conn:
        due = conn.execute("""
            SELECT c.* FROM intention_conditions c JOIN intentions USING(id,revision)
            WHERE state='active' AND next_due_ms<=? AND kind IN ('time','absence')
            ORDER BY next_due_ms""", (now_ms,)).fetchall()
        for row in due:
            cond = dict(row, spec=json.loads(row["spec"]))
            first = cond["next_due_ms"]
            interval = cond["spec"].get("interval_ms")
            # 旧版允许任意扩展字段；无效周期不能令时钟停摆或反复唤醒。
            if type(interval) is not int or not 0 < interval < 2**63:
                interval = 0
            count = 1 + (now_ms - first) // interval if interval else 1
            last = first + (count - 1) * interval
            following = last + interval if interval and last + interval < 2**63 else None
            evidence = (absence_evidence(conn, cond, last) if cond["kind"] == "absence"
                        else dict(first_ms=first, last_ms=last, count=count))
            if evidence is not None:
                # 错过多个周期时，首个未观察到变化的截止可能晚于原始游标。
                first = evidence["first_ms"]
                if interval:
                    evidence["interval_ms"] = interval
                if not interval or not _extend_clock(conn, cond, evidence):
                    key = record(conn, id=row["id"], revision=row["revision"],
                                 condition_id=row["condition_id"], occurrence_key=f"{row['kind']}:{first}",
                                 evidence_ref=evidence, due_ms=first)
                    total += bool(key)
            conn.execute("""UPDATE intention_conditions SET next_due_ms=?
                            WHERE id=? AND revision=? AND condition_id=?""",
                         (following, row["id"], row["revision"], row["condition_id"]))
    return total


def claim_batch(now_ms: int, *, scope: str = "", limit: int = 48) -> str:
    """按事实而非条件数分页。整组领取，但不跨越窗口或未来时点。"""
    if type(limit) is not int or limit < 1:
        raise ValueError("limit 须为正整数")
    from . import observations
    allowed = observations.source_scope() if not scope else None
    batch = uuid4().hex
    with db.tx() as conn:
        claimed = conn.execute("""
            UPDATE intention_events SET status='claimed',batch_id=?,updated_ms=?
            WHERE status='pending' AND scope=? AND due_ms<=? AND (id,revision,occurrence_key) IN (
                SELECT id,revision,occurrence_key FROM intention_events JOIN intentions USING(id,revision)
                WHERE state='active' AND status='pending' AND scope=? AND due_ms<=?
                GROUP BY id,revision,occurrence_key ORDER BY MIN(due_ms),MIN(event_id) LIMIT ?
            )""", (batch, _now(), scope, now_ms, scope, now_ms, limit))
        removed = observations.withdraw_unsubmitted(conn, batch, allowed) if claimed.rowcount and not scope else 0
    return batch if claimed.rowcount > removed else ""


def items(batch_id: str) -> list[dict]:
    if not batch_id:
        return []
    return db.rows("""
        SELECT e.*,i.title,i.body,c.kind FROM intention_events e
        JOIN intentions i USING(id,revision)
        JOIN intention_conditions c USING(id,revision,condition_id)
        WHERE e.batch_id=? AND e.status='claimed' AND i.state='active'
        ORDER BY e.due_ms,e.event_id""", (batch_id,))


def _return_unsubmitted(conn, batch_id):
    conn.execute("""UPDATE intention_events SET status='pending',batch_id='',updated_ms=?
                    WHERE batch_id=? AND status='claimed' AND submitted_ms IS NULL""",
                 (_now(), batch_id))


def begin(batch_id: str, event_ids, request_id: str) -> bool:
    """模型调用前的最后复核。请求中的任一项失效，就不能交出该份旧请求。"""
    if not batch_id:
        return False
    from . import observations
    allowed = observations.source_scope()
    chosen = set(event_ids)
    with db.tx() as conn:
        observations.withdraw_unsubmitted(conn, batch_id, allowed)
        current = {row[0] for row in conn.execute("""
            SELECT event_id FROM intention_events JOIN intentions USING(id,revision)
            WHERE batch_id=? AND status='claimed' AND submitted_ms IS NULL AND state='active'""",
            (batch_id,))}
        valid = bool(chosen and request_id and chosen <= current)
        if valid:
            stamp = _now()
            conn.executemany("""UPDATE intention_events SET submitted_ms=?,request_id=?,updated_ms=?
                                WHERE event_id=? AND batch_id=?""",
                             ((stamp, request_id, stamp, key, batch_id) for key in chosen))
        _return_unsubmitted(conn, batch_id)
        return valid


def _unsent_revision(conn, event):
    """提交前已做标记、随后明确未送达：补做标记期间的交接，不跨越暂停或改约。"""
    revision = event["revision"]
    cid = event["condition_id"]
    transitions = conn.execute("""
        SELECT v.snapshot,c.kind,c.spec,c.next_due_ms
        FROM intention_versions v
        LEFT JOIN intention_conditions c ON c.id=v.id AND c.revision=v.revision-1 AND c.condition_id=?
        WHERE v.id=? AND v.revision>? ORDER BY v.revision""", (cid, event["id"], revision))
    for row in transitions:
        new = json.loads(row["snapshot"])
        next_condition = next((c for c in new["conditions"] if c["condition_id"] == cid), None)
        if new["state"] != "active" or next_condition is None or row["kind"] is None:
            return None
        previous = dict(row, spec=json.loads(row["spec"]))
        if not intentions.same_condition(previous, next_condition):
            return None
        revision = new["revision"]
    return revision


def finish(batch_id: str, status: str):
    """只把成功调用内实际提交的项记为 seen。明确未提交才可传 pending。"""
    if status not in ("pending", "unknown", "seen"):
        raise ValueError("结算状态不正确")
    if not batch_id:
        return
    from . import observations
    allowed = observations.source_scope() if status == "pending" else None
    with db.tx() as conn:
        if status == "pending":
            expired = observations.expired_events(conn, batch_id, allowed=allowed)
            events = conn.execute("""SELECT event_id,id,revision,condition_id FROM intention_events
                                    WHERE batch_id=? AND status='claimed'""", (batch_id,)).fetchall()
            for event in events:
                revision = None if event["event_id"] in expired else _unsent_revision(conn, event)
                conn.execute("""UPDATE intention_events SET batch_id='',request_id='',submitted_ms=NULL,
                                revision=?,status=?,updated_ms=? WHERE event_id=?""",
                             (revision or event["revision"], "pending" if revision else "invalid",
                              _now(), event["event_id"]))
        else:
            conn.execute("""UPDATE intention_events SET status=?,updated_ms=?
                            WHERE batch_id=? AND status='claimed' AND submitted_ms IS NOT NULL""",
                         (status, _now(), batch_id))
            _return_unsubmitted(conn, batch_id)


def release(batch_id: str):
    """取消或中途退出：无响应不代表没有提交。"""
    finish(batch_id, "unknown")


def recover():
    """宿主启动时仅执行一次。操作中断的批次不推定为已见，也不重复执行。"""
    with db.tx() as conn:
        conn.execute("""
            UPDATE intention_events SET updated_ms=?,
                status=CASE WHEN submitted_ms IS NULL THEN 'pending' ELSE 'unknown' END,
                batch_id=CASE WHEN submitted_ms IS NULL THEN '' ELSE batch_id END
            WHERE status='claimed'""", (_now(),))


def disposition(batch_id: str, id: str, revision: int, choice: str) -> int:
    """显式处置不等于修改意向；同一提示的多项证据一起记录。"""
    if choice not in ("continue", "reschedule", "close", "none"):
        raise ValueError("处置类型不正确")
    with db.tx() as conn:
        return conn.execute("""
            UPDATE intention_events SET disposition=?,updated_ms=?
            WHERE batch_id=? AND id=? AND revision=? AND status='seen' AND disposition=''""",
            (choice, _now(), batch_id, id, revision)).rowcount
