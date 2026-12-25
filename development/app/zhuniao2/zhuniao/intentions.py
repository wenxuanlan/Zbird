"""意向的唯一读写入口。修订留快照，时钟只推进现行条件，不改历史。"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone

from . import db, recurrence
from .textutil import now_ms, truncate


STATES = ("active", "paused", "closed")
# 稳定的内部编号与随机生成的用户意向分离；显示名、来源文字都不是识别依据。
ROUTINE_IDS = {uuid.uuid5(uuid.NAMESPACE_URL, "urn:zbird:periodic:" + topic).hex: topic
               for topic in ("memory", "associations")}
LINK_KINDS = ("person", "task", "memory", "source", "space")
CONDITION_KINDS = ("time", "person", "context", "event", "absence")
_TEXT_FIELDS = ("title", "body", "reason", "next_thought")
_FIELDS = {"id", "state", "links", "conditions", "commitment", *_TEXT_FIELDS}
_SPEC_KEYS = {"person": "uid", "context": "query", "event": "key", "absence": "key"}
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _text(value, name, *, required=True):
    if not isinstance(value, str) or (required and not value.strip()):
        raise ValueError(f"{name} 须为{'非空' if required else ''}文本")
    return value


def _json(value):
    try:
        return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    except (TypeError, ValueError, RecursionError) as exc:
        raise ValueError("内容须为有效 JSON") from exc


def _objects(items, fields, name):
    if not isinstance(items, list):
        raise ValueError(f"{name} 须为数组")
    for item in items:
        if not isinstance(item, dict) or item.keys() - fields:
            raise ValueError(f"{name} 条目或字段不正确")
        yield item


def _links(items):
    result = []
    seen = set()
    for item in _objects(items, {"kind", "ref"}, "links"):
        kind = item.get("kind")
        ref = _text(item.get("ref"), "ref")
        if kind == "space":
            ref = ref.strip()
        if kind not in LINK_KINDS or (kind, ref) in seen:
            raise ValueError("关联类型不正确或关联重复")
        seen.add((kind, ref))
        result.append({"kind": kind, "ref": ref})
    return result


def _commitment(value):
    if not isinstance(value, dict) or set(value) != {"report", "to"}:
        raise ValueError("commitment 须包含 report 和 to；解除用 null")
    if value["report"] not in ("changes", "each"):
        raise ValueError("report 须为 changes 或 each")
    to = _text(value["to"], "to", required=False)
    if to not in ("", "local:desktop"):
        from . import qq
        kind, target = qq.split_where(to)
        number = qq._strict_id(target)
        if not kind or number is None:
            raise ValueError("to 须留空或明确填写 local:desktop、private:QQ号、group:群号")
        to = f"{kind}:{number}"
    return {"report": value["report"], "to": to}


def _at_ms(value):
    try:
        at = datetime.fromisoformat(_text(value, "spec.at"))
        if at.tzinfo is None:
            raise ValueError
        ms = (at - _EPOCH) // timedelta(milliseconds=1)
    except ValueError as exc:
        raise ValueError("spec.at 须为带时区的 ISO 日期时间") from exc
    if ms < 0:
        raise ValueError("spec.at 须为非负绝对时间")
    return ms


def _rule(condition):
    kind = condition["kind"]
    spec = condition.get("spec", {})
    if kind in ("time", "absence"):
        at = _at_ms(spec["at"]) if "at" in spec else None
        if kind == "time":
            return kind, at, spec.get("interval_ms"), None, spec.get("repeat"), spec.get("zone")
        return kind, at, spec.get("interval_ms"), spec.get("key")
    return kind, spec[_SPEC_KEYS[kind]]


def same_condition(old: dict, new: dict) -> bool:
    """比较两条规范化条件的规则和推进位置，忽略编号、原文及展示时区。"""
    return _rule(old) == _rule(new) and old["next_due_ms"] == new["next_due_ms"]


def _same_progress(due, old, snapshot):
    """未改规则时，版本初值和现值之间的旧表单都不能让进度倒退。"""
    start, live = snapshot["next_due_ms"], old["next_due_ms"]
    return (due in (None, start, live)
            or (type(due) is int and start is not None and live is not None and start < due < live))


def _due(item, rule, old, snapshot):
    due = item.get("next_due_ms")
    if due is not None and (type(due) is not int or not 0 <= due < 2**63):
        raise ValueError("next_due_ms 须为绝对毫秒整数")
    if item["kind"] not in ("time", "absence"):
        if due is not None:
            raise ValueError("只有时间和截至未发生条件可填写 next_due_ms")
        return None
    at = rule[1]
    if old and old["kind"] == item["kind"]:
        # 读表单和提交间时钟也可能推进，甚至单次条件已消费。原值回传不是改约。
        previous_rule = _rule(old)
        if previous_rule == rule and (due == at or _same_progress(due, old, snapshot)):
            return old["next_due_ms"]
        if at is not None and at != previous_rule[1]:
            return at
        if item["kind"] == "time" and rule[4] and previous_rule != rule:
            # 改频率而保留锚点时，表单带回的是旧频率的下一次，不能拿它当新周期首期。
            live = old["next_due_ms"]
            if live == at:
                return at
            last = at
            if old["spec"].get("repeat"):
                last = recurrence.due_range(old["spec"], at, live - 1 if live else 2**63 - 1)["last_ms"]
            elif previous_rule[2] and live is not None:
                last = max(at, live - previous_rule[2])
            return recurrence.due_range(item["spec"], at, last)["next_due_ms"]
    elif at is not None and due not in (None, at):
        raise ValueError("新条件的 next_due_ms 与 spec.at 不一致")
    if due is None and at is None:
        raise ValueError("时间和截至未发生条件须填写 next_due_ms 或 spec.at")
    return due if due is not None else at


def _conditions(items, current, original):
    live = {c["condition_id"]: c for c in current}
    snapshots = {c["condition_id"]: c for c in original}
    result = []
    used = set()
    for item in _objects(items, {"condition_id", "kind", "spec", "next_due_ms"}, "conditions"):
        kind = item.get("kind")
        spec = item.get("spec", {})
        if kind not in CONDITION_KINDS or not isinstance(spec, dict):
            raise ValueError("条件类型或 spec 不正确")
        if key := _SPEC_KEYS.get(kind):
            _text(spec.get(key), "spec." + key)
        if kind in ("time", "absence") and "interval_ms" in spec:
            interval = spec["interval_ms"]
            if type(interval) is not int or not 0 < interval < 2**63:
                raise ValueError("interval_ms 须为正整数毫秒")
        if json.loads(_json(spec)) != spec:
            raise ValueError("spec 须为 JSON 对象")
        recurrence.validate(kind, spec)
        rule = _rule(item)
        if "condition_id" in item:
            cid = _text(item["condition_id"], "condition_id")
        else:
            # 重发未改动的条件数组时，即使未携带编号也不重置原进度。
            cid = next((k for k, prev in snapshots.items()
                        if k not in used and _rule(prev) == rule
                        and (_same_progress(item.get("next_due_ms"), live[k], prev)
                             or (kind in ("time", "absence") and item.get("next_due_ms") == rule[1]))),
                       None) or uuid.uuid4().hex
        if cid in used:
            raise ValueError("condition_id 重复")
        used.add(cid)
        due = _due(item, rule, live.get(cid), snapshots.get(cid))
        result.append({"condition_id": cid, "kind": kind, "spec": spec, "next_due_ms": due})
    return result


def _hydrate(conn, rows):
    """同一读快照内批量装配关联和条件；不联查人物、任务或来源正文。"""
    records = {row["id"]: dict(row, links=[], conditions=[]) for row in rows}
    if not records:
        return []
    for key, item in records.items():
        if key in ROUTINE_IDS:
            item["routine"] = ROUTINE_IDS[key]
    ids = tuple(records)
    marks = ",".join("?" for _ in ids)
    for row in conn.execute(f"""
            SELECT id, json_extract(snapshot, '$.commitment') AS terms
            FROM intention_versions JOIN intentions USING(id,revision)
            WHERE id IN ({marks})""", ids):
        if row["terms"]:
            records[row["id"]]["commitment"] = json.loads(row["terms"])
    for row in conn.execute(f"""
            SELECT id, kind, ref FROM intention_links JOIN intentions USING(id,revision)
            WHERE id IN ({marks}) ORDER BY id,position""", ids):
        records[row["id"]]["links"].append({"kind": row["kind"], "ref": row["ref"]})
    for row in conn.execute(f"""
            SELECT id, condition_id, kind, spec, next_due_ms
            FROM intention_conditions JOIN intentions USING(id,revision)
            WHERE id IN ({marks}) ORDER BY id,position""", ids):
        records[row["id"]]["conditions"].append({
            "condition_id": row["condition_id"], "kind": row["kind"],
            "spec": json.loads(row["spec"]), "next_due_ms": row["next_due_ms"],
        })
    return list(records.values())


def _get(conn, id):
    rows = conn.execute("SELECT * FROM intentions WHERE id=?", (id,))
    items = _hydrate(conn, rows)
    return items[0] if items else None


def get(id: str, *, history: bool = False) -> dict | None:
    """当前版；按需附带从初版到本版的写入时快照（不含后来的时钟推进）。"""
    _text(id, "id")
    if type(history) is not bool:
        raise ValueError("history 须为布尔值")
    with db.ro() as conn:
        conn.execute("BEGIN")
        current = _get(conn, id)
        if current and history:
            current["history"] = [json.loads(r[0]) for r in conn.execute(
                "SELECT snapshot FROM intention_versions WHERE id=? ORDER BY revision", (id,))]
        return current


def listing(*, state: str = "", cursor: str = "", limit: int = 20) -> dict:
    """创建时间与编号组成稳定游标；只改正文不会导致跨页漏项或重复。"""
    if state not in ("", *STATES) or type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("state 不正确或 limit 不在 1—100 之间")
    _text(cursor, "cursor", required=False)
    where = " WHERE state=?" if state else " WHERE 1"
    args = [state] if state else []
    with db.ro() as conn:
        conn.execute("BEGIN")
        total = conn.execute("SELECT count(*) FROM intentions" + where, args).fetchone()[0]
        if cursor:
            timestamp, _, key = cursor.partition(":")
            if not (timestamp.isascii() and timestamp.isdecimal() and len(timestamp) <= 19
                    and int(timestamp) < 2**63 and len(key) == 32
                    and all(c in "0123456789abcdef" for c in key)):
                raise ValueError("分页游标不正确")
            where += " AND (created_ms,id)<(?,?)"
            args.extend((int(timestamp), key))
        rows = conn.execute("SELECT * FROM intentions" + where +
                            " ORDER BY created_ms DESC,id DESC LIMIT ?", (*args, limit + 1)).fetchall()
        items = _hydrate(conn, rows[:limit])
        next_cursor = f"{items[-1]['created_ms']}:{items[-1]['id']}" if len(rows) > limit else None
        return {"items": items, "next_cursor": next_cursor, "total": total}


def unbound_events() -> set[tuple[str, int]]:
    """配置缺口不是待办或触发事件。暂停中的规则仍已登记。"""
    return {(r["id"], r["revision"]) for r in db.rows("""
        SELECT DISTINCT i.id, i.revision FROM intentions i
        JOIN intention_conditions c ON c.id=i.id AND c.revision=i.revision
        WHERE i.state='active' AND c.kind='event' AND NOT EXISTS (
            SELECT 1 FROM observations o WHERE o.id=c.id AND o.revision=c.revision
            AND o.condition_id=c.condition_id)""")}


def activity_choices(turn: int) -> list[dict]:
    """在同一读快照里按活动时段轮换，每条普通意向每圈出现一次。"""
    eligible = """
        FROM intentions i WHERE i.state='active' AND NOT EXISTS (
            SELECT 1 FROM intention_conditions c WHERE c.id=i.id AND c.revision=i.revision
        )"""
    with db.ro() as conn:
        conn.execute("BEGIN")
        total = conn.execute("SELECT count(*) " + eligible).fetchone()[0]
        if not total:
            return []
        offset = 2 * (turn % ((total + 1) // 2))
        rows = conn.execute("""
            SELECT id, revision, substr(title,1,160) AS title, substr(body,1,160) AS body
            """ + eligible + " ORDER BY created_ms,id LIMIT 2 OFFSET ?", (offset,))
        return [dict(id=row["id"], revision=row["revision"],
                     summary=truncate(" ".join((row["title"].strip() or row["body"]).split()), 72))
                for row in rows]


def _write_version(conn, previous, record):
    """当前版、历史、条件与待看证据在同一事务内交接。"""
    conn.execute("""
        INSERT INTO intention_versions(id,revision,snapshot,reason,source,updated_ms)
        VALUES(:id,:revision,:snapshot,:reason,:source,:updated_ms)""",
        dict(record, snapshot=_json(record)))
    key = (record["id"], record["revision"])
    conn.executemany("""
        INSERT INTO intention_links(id,revision,position,kind,ref) VALUES(?,?,?,?,?)""",
        ((*key, i, link["kind"], link["ref"]) for i, link in enumerate(record["links"])))
    conn.executemany("""
        INSERT INTO intention_conditions(id,revision,position,condition_id,kind,spec,next_due_ms)
        VALUES(?,?,?,?,?,?,?)""",
        ((*key, i, c["condition_id"], c["kind"], _json(c["spec"]), c["next_due_ms"])
         for i, c in enumerate(record["conditions"])))
    if previous:
        from . import intention_events, observations
        intention_events.revise(conn, previous, record)
        observations.revise(conn, previous, record)


def save(record: dict, *, expected_revision: int, source: str) -> dict:
    """只覆盖显式提供的字段。新建无 id、版本 0；来源只能由调用方传入。"""
    if not isinstance(record, dict) or record.keys() - _FIELDS:
        raise ValueError("意向记录或字段不正确")
    if type(expected_revision) is not int or expected_revision < 0:
        raise ValueError("expected_revision 须为非负整数")
    _text(source, "source")
    if expected_revision and "id" not in record:
        raise ValueError("修改须携带 id")
    key = _text(record["id"], "id") if "id" in record else uuid.uuid4().hex
    with db.tx() as conn:
        return _save(conn, key, record, expected_revision, source, now_ms())


def _save(conn, key, record, expected_revision, source, ts, *, seed=False):
    """供内置日历初始化和普通保存共用；seed 不对外暴露。"""
    old = _get(conn, key) if "id" in record else None
    if old and old["revision"] != expected_revision:
        return {"conflict": True, "current": old}
    if not old and "id" in record and not seed:
        raise ValueError("意向不存在；新建时无需 id")
    item = {**(old or {}), **record, "id": key, "revision": expected_revision + 1,
            "created_ms": old["created_ms"] if old else ts, "updated_ms": ts, "source": source}
    if item.setdefault("state", "active") not in STATES:
        raise ValueError("state 须为 active、paused 或 closed")
    for name in _TEXT_FIELDS:
        _text(item.setdefault(name, ""), name, required=name == "body")
    if item.get("commitment") is None:
        item.pop("commitment", None)
    else:
        item["commitment"] = _commitment(item["commitment"])
    item["links"] = _links(item.get("links", []))
    if "conditions" in record:
        original = []
        if old:
            snapshot = conn.execute("SELECT snapshot FROM intention_versions WHERE id=? AND revision=?",
                                    (key, expected_revision)).fetchone()[0]
            original = json.loads(snapshot)["conditions"]
        item["conditions"] = _conditions(record["conditions"], old["conditions"] if old else [], original)
    item.setdefault("conditions", [])
    if key in ROUTINE_IDS:
        item["routine"] = ROUTINE_IDS[key]
        rules = item["conditions"]
        if (item.get("commitment") or len(rules) != 1 or rules[0]["kind"] != "time"
                or not rules[0]["spec"].get("repeat")):
            raise ValueError("内置整理只用一条日历重复时间，不绑定反馈约定；可改期、暂停或结束。")
        if old and not seed and not same_condition(old["conditions"][0], rules[0]):
            # 主动改期后不再跟随全局默认整点。标题和开关修订不影响继承关系。
            conn.execute("DELETE FROM meta WHERE key=?", ("routine_default:" + key,))
    if old:
        updated = conn.execute("""
            UPDATE intentions SET revision=:revision,state=:state,title=:title,body=:body,
                reason=:reason,next_thought=:next_thought,updated_ms=:updated_ms,source=:source
            WHERE id=:id AND revision=:expected""", dict(item, expected=expected_revision))
        if updated.rowcount != 1:
            return {"conflict": True, "current": _get(conn, key)}
    else:
        conn.execute("""
            INSERT INTO intentions(id,revision,state,title,body,reason,next_thought,created_ms,updated_ms,source)
            VALUES(:id,:revision,:state,:title,:body,:reason,:next_thought,:created_ms,:updated_ms,:source)""",
            item)
    _write_version(conn, old, item)
    return item
