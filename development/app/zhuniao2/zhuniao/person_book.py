"""每个 UID 一份人物认识。按稳定条目 ID 追加版本，原会话只记录该版来源。"""

from __future__ import annotations

import hashlib
import json
import uuid
from functools import cache

from . import (db, impression_provenance, memories_provenance, memory_privacy,
               message_cold, message_provenance, profile_entries)
from .textutil import now_ms

FIELDS = (
    "我眼中的他", "我对他的感受", "还没拿准的事", "平台展示名", "姓名", "曾用名", "彼此的称呼",
    "身份", "性别", "年龄", "生日", "联系方式", "家乡", "常住地", "住址", "教育", "学历", "专业", "学校",
    "职业", "工作经历", "家庭及社会关系", "能力", "作息", "生活习惯", "近期状态", "兴趣", "喜好",
    "性格与习惯", "观念", "目标", "谈话偏好", "相识过程", "共同经历", "关系与相处", "关系变化", "约定与牵挂",
)
_ACTIONS = ("补充", "修正", "变化", "存疑", "推翻", "维持")
_BASES = ("本人陈述", "他人转述", "共同经历", "我的判断")
_CHANGE_KEYS = {"id", "version", "title", "content", "action", "basis", "reason",
                "period", "task_id", "memory_ids"}


def installed(conn) -> bool:
    return bool(conn.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='person_book'").fetchone())


def scopes(conn) -> list[str]:
    """仅列出历史来源，不作为可读范围或索引分区。"""
    if not installed(conn):
        return []
    return [r[0] for r in conn.execute("SELECT DISTINCT where_key FROM person_book")]


def _read(conn, *, uid, history):
    if not installed(conn):
        return []
    # 先找真正的最新版本，撤下后不能回退至旧版。
    # 跨窗口修订不移动已关联的任务；任务仍按首次关联该编号的版本核对来源。
    sql = """
        SELECT b.*, (b.version=h.version AND h.action<>'推翻') AS current,
               (SELECT where_key FROM person_book WHERE id=b.id AND version=1) AS first_where_key,
               COALESCE(t.status,'') AS task_status
        FROM person_book b
        JOIN person_book h ON h.id=b.id AND h.version=(
            SELECT MAX(version) FROM person_book WHERE id=b.id)
        LEFT JOIN tasks t ON t.tid=b.task_id AND t.who=b.uid AND t.where_key=(
            SELECT link.where_key FROM person_book link
            WHERE link.id=b.id AND link.task_id=b.task_id AND link.version<=b.version
            ORDER BY link.version LIMIT 1)
        WHERE h.action<>'删除'
    """
    params = []
    if uid:
        sql += " AND b.uid=?"
        params.append(uid)
    if not history:
        sql += " AND b.version=h.version AND h.action<>'推翻'"
    cur = conn.execute(sql + " ORDER BY h.ts_ms DESC,h.rowid DESC,b.version DESC", params)
    columns = [d[0] for d in cur.description]
    result = []
    for raw in cur:
        item = dict(zip(columns, raw))
        item["current"] = bool(item["current"])
        # 旧库保留列以兼容原数据，不再作为档案属性。
        item.pop("local_only", None)
        item.pop("consent", None)
        item["evidence"] = json.loads(item["evidence"])
        item["memory_ids"] = [ref["id"] for ref in json.loads(item.pop("memory_refs"))]
        result.append(item)
    return result


def _require_receipts(conn):
    return (impression_provenance.active(conn) or memories_provenance.active(conn)
            or message_provenance.schema_present(conn) or profile_entries.installed(conn))


def _source_hash(conn, require_receipt):
    """同一次读取内多栏目可共用同一原消息，缓存不跨越本次快照。"""
    table = None if require_receipt else message_cold.source_sql(conn)

    @cache
    def lookup(mid, where_key):
        if require_receipt:
            receipt = message_provenance.verified_receipt(conn, mid, where_key)
            return receipt["full_hash"] if receipt else None
        raw = conn.execute("SELECT * FROM " + table + " WHERE id=? AND where_key=?", (mid, where_key)).fetchone()
        return message_provenance.full_hash(dict(zip(message_provenance.FIELDS, raw))) if raw else None

    return lookup


def rows(conn, *, where_key, uid="", history=False) -> list[dict]:
    """验证调用来源，不按窗口划分档案。"""
    if memory_privacy.trusted_target(where_key) is None:
        return []
    return shared_rows(conn, uid=uid, history=history)


def shared_rows(conn, *, uid="", history=False) -> list[dict]:
    """核验每版自己的出处，不借用查询窗口或另一版的消息凭证。"""
    items = _read(conn, uid=uid, history=history)
    if not items:
        return []
    receipts = _require_receipts(conn)
    lookup = _source_hash(conn, receipts)

    def verified(row):
        where = row["where_key"]
        if memory_privacy.trusted_target(where) is None and not (where == "" and row["actor"] == "management"):
            return False
        if row["evidence"]:
            return all(lookup(p["id"], where) == p["hash"] for p in row["evidence"])
        return not receipts or (row["basis"] == "我的判断" and row["actor"] in ("chat", "migration", "management"))

    return [r for r in items if verified(r)]


def retired(conn, uid, where_key) -> set[str]:
    """同一人已撤下的结论不因换窗口而重学；确实回到原状时不拦截当前值。"""
    if not uid or type(where_key) is not str:
        return set()
    history = _read(conn, uid=uid, history=True)
    return {r["content"] for r in history} - {r["content"] for r in history if r["current"]}


def excluded(conn) -> set[int]:
    """仅接管明确指定且仍为同一人、同一场合、同一原文的长期记忆。"""
    if not installed(conn):
        return set()
    refs = conn.execute("""
        SELECT m.id, m.content, json_extract(r.value,'$.hash')
        FROM person_book b, json_each(b.memory_refs) r
        JOIN memories m ON m.id=json_extract(r.value,'$.id')
        WHERE b.memory_refs<>'[]' AND m.kind='长期' AND m.subject=b.uid AND m.where_key=b.where_key
    """)
    return {mid for mid, content, digest in refs if hashlib.sha256(content.encode()).hexdigest() == digest}


def view(uid) -> dict:
    """管理专用快照。未知人物也不创建条目、表或来源。"""
    uid = str(uid)
    with db.ro() as conn:
        conn.execute("BEGIN")
        history = _read(conn, uid=uid, history=True) if uid else []
        return dict(uid=uid, fields=list(FIELDS), current=[r for r in history if r["current"]], history=history)


def _proof(conn, where_key, evidence):
    """调用方已验展示范围；这里只接受同场合、未变的真人原消息。不复制聊天正文。"""
    if not evidence:
        return []
    lookup = _source_hash(conn, _require_receipts(conn))
    result = []
    seen = set()
    for row in evidence:
        if not isinstance(row, dict) or not set(message_provenance.FIELDS) <= row.keys():
            raise ValueError("消息凭证不完整")
        mid = row["id"]
        if (type(mid) is not int or not 0 < mid < 2**63 or mid in seen or row["is_bot"]
                or row["where_key"] != where_key or not row["who_id"]):
            raise ValueError("消息凭证无效或跨会话")
        seen.add(mid)
        digest = message_provenance.full_hash(row)
        if lookup(mid, where_key) != digest:
            raise ValueError("原消息已变化")
        result.append(dict(id=mid, ts_ms=row["ts_ms"], hash=digest))
    return result


def _links(conn, uid, where_key, ids):
    if type(ids) is not list or any(type(i) is not int or not 0 < i < 2**63 for i in ids):
        raise ValueError("长期记忆编号需要正整数数组")
    result = []
    for mid in sorted(set(ids)):
        row = conn.execute("SELECT content FROM memories WHERE id=? AND kind='长期' AND subject=? AND where_key=?",
                           (mid, uid, where_key)).fetchone()
        if row is None:
            raise ValueError("长期记忆不存在或人物、会话不符")
        result.append(dict(id=mid, hash=hashlib.sha256(row[0].encode()).hexdigest()))
    return result


def _text(value, limit, *, required=False):
    if type(value) is not str or (required and not value.strip()) or len(value) > limit:
        raise ValueError("档案文字缺失、过长或格式不正确")
    return value.strip()


def _prepare(conn, uid, where_key, actor, change, old, proof, evidence):
    action = change.get("action", "修正" if old else "补充")
    basis = change.get("basis", "我的判断")
    if action not in _ACTIONS or basis not in _BASES:
        raise ValueError("无效的修订动作或依据类型")
    if actor == "management" and (basis != "我的判断" or "memory_ids" in change):
        raise ValueError("管理修订只能写自己的判断，不能接管长期记忆")
    if not old and (action in ("推翻", "维持") or (actor == "management" and where_key)):
        raise ValueError("请引用当前记录及版本")
    if action == "维持":
        return None
    title = _text(change.get("title", old.get("title")), 120, required=True)
    content = _text(change.get("content", old.get("content") if action == "推翻" else None), 20000, required=True)
    reason = _text(change.get("reason", ""), 2000)
    period = _text(change.get("period", "" if action == "变化" else old.get("period", "")), 300)
    task_id = _text(change.get("task_id", old.get("task_id", "")), 200)
    if task_id and task_id != old.get("task_id") and not conn.execute(
            "SELECT 1 FROM tasks WHERE tid=? AND who=? AND where_key=?", (task_id, uid, where_key)).fetchone():
        raise ValueError("任务不存在或人物、会话不符")
    if basis == "本人陈述" and (not proof or any(m["who_id"] != uid for m in evidence)):
        raise ValueError("本人陈述须引用本人原消息")
    links = _links(conn, uid, where_key, change.get("memory_ids", []))
    return dict(id=old.get("id") or uuid.uuid4().hex, version=old.get("version", 0) + 1, uid=uid,
                where_key=where_key, title=title, content=content, action=action, basis=basis,
                reason=reason, period=period, task_id=task_id,
                actor=actor, ts_ms=now_ms(), evidence=json.dumps(proof), memory_refs=json.dumps(links))


def _stale(item, old, history, proof):
    """过期依据要否决整组修订；与重复项或维持现状的单项跳过不同。"""
    if proof and old:
        newest = max((p["ts_ms"], p["id"]) for p in proof)
        for row in history:
            if row["id"] != item["id"]:
                continue
            # 有原消息就比较材料发生时间；无凭证的聊天修订以修订时刻为界，初建不挡整理。
            unquoted_edit = (row["actor"] in ("chat", "migration") and row["version"] > 1
                             and not row["evidence"])
            if (row["actor"] == "management" or unquoted_edit) and row["ts_ms"] >= newest[0]:
                return True
            if any((p["ts_ms"], p["id"]) >= newest for p in row["evidence"]):
                return True
        return False
    if old and item["content"] == old["content"] and old["action"] != "推翻":
        return False
    return any(r["content"] == item["content"] and not r["current"] for r in history)


def _noop(conn, item, old, heads):
    if item["action"] == "推翻":
        return False
    existing = old.get("action") != "推翻" and old.get("title") == item["title"]
    for row in heads.values():
        if row["id"] == item["id"] or row["action"] == "推翻":
            continue
        if row["title"] != item["title"]:
            continue
        # 旧库可能有多个独立概述，即使同文也可逐一存疑或撤下，不能再新建第二条。
        if row["content"] == item["content"] and not (existing and old["content"] == item["content"]):
            return True
        if item["title"] == "我眼中的他" and not existing:
            raise ValueError("整体认识须引用已有记录及版本")
    if not old or item["content"] != old["content"] or old["action"] == "推翻":
        return False
    if (item["action"] == "存疑") != (old["action"] == "存疑"):
        return False
    if any(item[k] != old[k] for k in ("title", "period", "task_id", "basis", "reason")):
        return False
    return item["memory_refs"] == "[]" or bool(conn.execute(
        "SELECT 1 FROM person_book WHERE id=? AND memory_refs=? LIMIT 1",
        (item["id"], item["memory_refs"])).fetchone())


def write(conn, uid, changes, *, where_key, actor, evidence=()) -> list[dict]:
    """先校验同一快照上的整组修订，再一起追加；不提交或重开调用方事务。"""
    if not conn.in_transaction:
        raise RuntimeError("人物修订需要调用方写事务")
    if type(uid) is not str or not uid or not conn.execute("SELECT 1 FROM people WHERE uid=?", (uid,)).fetchone():
        raise ValueError("人物不存在")
    if type(changes) is not list or not changes or type(actor) is not str or not actor.strip():
        raise ValueError("修订应为非空数组并注明修订者")
    if memory_privacy.trusted_target(where_key) is None and not (actor == "management" and where_key == ""):
        raise ValueError("缺少有效原会话")
    if actor == "migration":
        raise ValueError("历史修订来源不能用于新增记录")
    if (actor == "management" and evidence) or (actor == "daily" and not evidence):
        raise ValueError("修订来源与消息凭证不符")
    history = _read(conn, uid=uid, history=True)
    heads = {}
    for row in history:
        if row["id"] not in heads or heads[row["id"]]["version"] < row["version"]:
            heads[row["id"]] = row
    proof = _proof(conn, where_key, evidence)
    # 删除人后重建也不再消费已用过的材料。
    used = {p["id"] for (value,) in conn.execute(
        "SELECT evidence FROM person_book WHERE uid=? AND evidence<>'[]'",
        (uid,)) for p in json.loads(value)} if proof else set()
    new_proof = [p for p in proof if p["id"] not in used]
    pending = []
    touched = set()
    stale = False
    for change in changes:
        if type(change) is not dict or change.keys() - _CHANGE_KEYS:
            raise ValueError("不支持的修订字段")
        old = {}
        if "id" in change or "version" in change:
            item_id = change.get("id")
            old = heads.get(item_id) if type(item_id) is str else None
            if (not old or item_id in touched or type(change.get("version")) is not int
                    or change["version"] != old["version"]
                    or (actor == "management" and where_key != old["where_key"])):
                raise ValueError("人物记录或版本冲突，请重新读取")
            touched.add(item_id)
        if proof and not new_proof:
            continue
        item = _prepare(conn, uid, where_key, actor, change, old, new_proof, evidence)
        if item and not _noop(conn, item, old, heads):
            if _stale(item, old, history, new_proof):
                stale = True
                continue
            heads[item["id"]] = item
            pending.append(item)
    if stale or not pending:
        return []
    conn.executemany("""
        INSERT INTO person_book (id,version,uid,where_key,title,content,action,basis,reason,period,
                                 task_id,actor,ts_ms,evidence,memory_refs)
        VALUES (:id,:version,:uid,:where_key,:title,:content,:action,:basis,:reason,:period,
                :task_id,:actor,:ts_ms,:evidence,:memory_refs)
    """, pending)
    written = {(r["id"], r["version"]): r for r in _read(conn, uid=uid, history=True)}
    return [written[(r["id"], r["version"])] for r in pending]


def revoke_uid(conn, uid):
    """删除人时追加终止版本；之后以相同 UID 建档，旧版本也不会重新可见。"""
    if installed(conn):
        conn.execute("""
            INSERT INTO person_book(id,version,uid,where_key,title,content,action,basis,actor,ts_ms)
            SELECT id,version+1,uid,where_key,'','','删除','','management',?
            FROM person_book b WHERE b.uid=? AND b.action<>'删除'
            AND NOT EXISTS (SELECT 1 FROM person_book x WHERE x.id=b.id AND x.version>b.version)
        """, (now_ms(), uid))


def check_merge(conn, a_uid, b_uid):
    if installed(conn) and conn.execute(
            "SELECT 1 FROM person_book WHERE uid IN (?,?) LIMIT 1", (a_uid, b_uid)).fetchone():
        raise ValueError("有关联人物修订史，无法按名字或账号自动合并")
