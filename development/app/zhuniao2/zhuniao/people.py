"""人物身份与迁移完成前的旧档案。新认识及修订见 person_book。

旧档案有四类信息（迁移完成后均停用）：
- traits 特点：性格、说话习惯、身份标签
- facts  事实：确定发生过/确定成立的事
- topics 话题：他常聊什么、聊到过什么
- pending 待办：答应过他但还没做完的事

"""

from __future__ import annotations

import json
import re
from typing import Any, Sequence

from .db import _cursor_one, _write_scope, bump_stat, mirror, one, ro, rows, tx
from .mirror_projection import projected
from .study_batch import BatchWrite
from .textutil import as_list, jdumps, now_ms, sim_key, truncate, ts_text

MASTER = "主人"
PLACEHOLDER = "某人"
IDENTITY_COLUMNS = "uid,name,nickname,call_name,aliases,interactions,first_seen_ms,last_seen_ms,is_master,relation,note"
LEDGERS = ("traits", "facts", "topics", "pending")


class LegacyProfileRetired(ValueError):
    """旧账入口已停用，包括迁移前打开但收尾后才提交的编辑。"""


def legacy_retired(conn=None) -> bool:
    """仅识别已有库的旧账停用标记；绝不在启动或读取时补写、清理数据。"""
    if conn is None:
        with ro() as reader:
            return legacy_retired(reader)
    return conn.execute(
        "SELECT 1 FROM meta WHERE key='person_migration_done_v1' AND value='1'"
    ).fetchone() is not None


def require_legacy(conn=None) -> None:
    """写入时一定传实际写事务，不能用页面或上次读取的状态作准。"""
    if legacy_retired(conn):
        raise LegacyProfileRetired("旧画像、四账和印象已退役，请在人物档案中修订。")


# 会话标识、长句及纯数字不是人名。
_JUNK_UID_RE = re.compile(r"^[0-9a-f]{16,}$", re.I)
_SENTENCE_RE = re.compile(r"[，。？！…；：、~～]")


def _looks_like_id(text: Any) -> bool:
    """这串东西看起来是「号」吗（QQ 号 / 会话 id）？"""

    t = str(text or "").strip()
    return bool(_JUNK_UID_RE.match(t) or (t.isdigit() and len(t) >= 5))


def junk_name(name: Any, uid: str = "") -> str:
    """这个名字是不是垃圾？返回原因（空串＝是正经名字）。"""

    text = str(name or "").strip()
    # 注意：只有 uid 本身像「号」时，名字等于 uid 才算没名字。
    # 1.0 老账里有 uid 直接存名字的行（示例用户 / Jack …），那些名字是真名，清掉就丢了。
    if not text or text == PLACEHOLDER or (uid and text == str(uid) and _looks_like_id(uid)):
        return "空/占位/等于号"
    if _JUNK_UID_RE.match(text) or (text.isdigit() and len(text) >= 6):
        return "像号不像名"
    if len(text) >= 18 or (len(text) >= 10 and _SENTENCE_RE.search(text)):
        return "一整句话"
    return ""


def good_name(name: Any, uid: str = "") -> str:
    """挑一个「值得写进档案」的名字。

    空字符串、`某人` 这种占位、以及「名字就是 QQ 号」都不算名字——
    写进去就把真名盖掉了，而且再也找不回来（真机上吃过：第一次见的人
    名字被写成「某人」，以后平台再报真名也盖不回来，因为库里已经有值）。
    """

    text = str(name or "").strip()
    return "" if junk_name(text, uid) else text


def _is_fake_person(uid: str) -> bool:
    """这个 uid 根本不像是「一个人」——群里所有人的号都是数字。"""

    text = str(uid or "").strip()
    return bool(text) and not text.isdigit() and bool(_JUNK_UID_RE.match(text))


def touch(
    uid: str,
    name: str = "",
    *,
    nickname: str = "",
    is_master: bool = False,
    relation: str = "",
    ts_ms: int | None = None,
    _batch: BatchWrite | None = None,
) -> dict[str, Any]:
    """见到一个人就更新档案（不存在则建档）。返回最新档案。"""

    uid = str(uid).strip()
    if not uid:
        raise ValueError("touch 需要 uid")
    name = good_name(name, uid)
    nickname = nickname.strip() if isinstance(nickname, str) else nickname
    now = ts_ms or now_ms()
    with (tx() if _batch is None else _write_scope(_batch)) as conn:
        row = _cursor_one(conn.execute("SELECT name,nickname,is_master FROM people WHERE uid=?", (uid,)))
        if row is None:
            conn.execute(
                "INSERT INTO people(uid, name, nickname, first_seen_ms, last_seen_ms, interactions, is_master, relation) "
                "VALUES(?,?,?,?,?,1,?,?)",
                (uid, name or "", nickname or "", now, now, 1 if is_master else 0, relation or ("主人" if is_master else "群友")),
            )
        else:
            sets = ["last_seen_ms=?", "interactions=interactions+1"]
            params: list[Any] = [now]
            if name and name != (row["name"] or ""):
                sets.append("name=?")
                params.append(name)
            if nickname and nickname != (row["nickname"] or ""):
                sets.append("nickname=?")
                params.append(nickname)
            if is_master and not row["is_master"]:
                sets.append("is_master=1")
                sets.append("relation=?")
                params.append(MASTER)
            if relation:
                sets.append("relation=?")
                params.append(relation)
            params.append(uid)
            conn.execute(f"UPDATE people SET {', '.join(sets)} WHERE uid=?", params)
    got = get(uid, **({"_batch": _batch} if _batch is not None else {}))
    assert got is not None
    return got


def _read_people(clause: str, params: tuple, *, _batch: BatchWrite | None = None) -> list[dict[str, Any]]:
    """读取身份时在同一快照判断是否仍允许返回四账。"""
    with (ro() if _batch is None else _write_scope(_batch)) as conn:
        if _batch is None:
            conn.execute("BEGIN")
        columns = IDENTITY_COLUMNS if legacy_retired(conn) else "*"
        cur = conn.execute(f"SELECT {columns} FROM people {clause}", params)
        keys = [col[0] for col in cur.description]
        return [dict(zip(keys, row)) for row in cur]


def get(uid: str, *, _batch: BatchWrite | None = None) -> dict[str, Any] | None:
    hits = _read_people("WHERE uid=?", (str(uid),), _batch=_batch)
    return hits[0] if hits else None


def find(keyword: str, *, _batch: BatchWrite | None = None) -> dict[str, Any] | None:
    """按 QQ 号 / 昵称 / 别名找人（先精确后模糊）。"""

    kw = (keyword or "").strip()
    if not kw:
        return None
    hit = get(kw, _batch=_batch)
    if hit:
        return hit
    hits = _read_people("WHERE name=? OR nickname=? OR call_name=? LIMIT 1", (kw, kw, kw), _batch=_batch)
    if not hits:
        hits = _read_people("WHERE name LIKE ? OR nickname LIKE ? ORDER BY interactions DESC LIMIT 1",
                            (f"%{kw}%", f"%{kw}%"), _batch=_batch)
    return hits[0] if hits else None


def chat_ids(where_key: str, limit: int = 20) -> list[str]:
    """Only receipt-backed same-session identities; no global alias/roster data."""
    from . import message_provenance, memory_privacy, message_cold
    if memory_privacy.trusted_target(where_key) is None: return []
    out = []
    with ro() as conn:
        conn.execute('BEGIN')
        for rid, uid in conn.execute('SELECT id,who_id FROM ' + message_cold.source_sql(conn) + ' WHERE where_key=? AND is_bot=0 ORDER BY id DESC', (where_key,)):
            uid = str(uid)
            if uid not in out and message_provenance.verified_receipt(conn, rid, where_key):
                out.append(uid)
                if len(out) >= max(0, int(limit)): break
    return out


def chat_name(person, uid: str = '') -> str:
    from .memory import safe_impressions_active
    return str(uid or (person or {}).get('uid') or '') if safe_impressions_active() else display_name(person, uid)


def chat_roster(where_key: str, limit: int = 20):
    from .memory import safe_impressions_active
    return '、'.join(chat_ids(where_key, limit)) if safe_impressions_active() else roster(limit)


def chat_find(keyword: str, where_key: str):
    from .memory import safe_impressions_active
    if not safe_impressions_active(): return find(keyword) or get(keyword)
    return {'uid': keyword} if keyword in chat_ids(where_key, 1000000) else None


def master() -> dict[str, Any] | None:
    hits = _read_people("WHERE is_master=1 ORDER BY last_seen_ms DESC LIMIT 1", ())
    return hits[0] if hits else None


def top(limit: int = 20) -> list[dict[str, Any]]:
    """按互动次数排的常联系人。"""

    return _read_people("ORDER BY interactions DESC, last_seen_ms DESC LIMIT ?", (limit,))


def recent(limit: int = 20) -> list[dict[str, Any]]:
    return _read_people("ORDER BY last_seen_ms DESC LIMIT ?", (limit,))


def set_master(uid: str, name: str = "", *, call_name: str = "") -> dict[str, Any]:
    """把某人设为唯一主人（其他人自动降级）。"""

    uid = str(uid)
    with tx() as conn:
        conn.execute("UPDATE people SET is_master=0, relation=CASE WHEN relation='主人' THEN '群友' ELSE relation END")
        row = conn.execute("SELECT uid FROM people WHERE uid=?", (uid,)).fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO people(uid, name, call_name, is_master, relation, first_seen_ms, last_seen_ms) VALUES(?,?,?,1,?,?,?)",
                (uid, name, call_name, MASTER, now_ms(), now_ms()),
            )
        else:
            conn.execute("UPDATE people SET is_master=1, relation=?, name=COALESCE(NULLIF(?,''), name) WHERE uid=?", (MASTER, name, uid))
    got = get(uid)
    assert got is not None
    return got


def _append_list(uid: str, column: str, item: str, *, section=None, limit: int = 60, _batch: BatchWrite | None = None) -> bool:
    """往某个列表字段追加一个元素（已存在则跳过）。"""

    from . import profile_entries
    if column not in ("aliases", *LEDGERS):
        raise ValueError(f"非法字段: {column}")
    if section is not None:
        section = profile_entries.validate_section(section)
    item = (item or "").strip()
    if not item:
        return False
    for attempt in range(2):
        with (tx() if _batch is None else _write_scope(_batch)) as conn:
            if column in LEDGERS:
                require_legacy(conn)
            row = _cursor_one(conn.execute(f"SELECT {column} FROM people WHERE uid=?", (str(uid),)))
            if row is None and attempt:
                raise LookupError("touch 后人物仍不存在")
            if row is not None:
                from . import profile_entries
                if column in profile_entries.COLUMNS and profile_entries.installed(conn):
                    blocked = [r for r in profile_entries.history(conn, uid) if r['column_name'] == column and r['status'] in ('corrected', 'revoked', 'completed')]
                    if any(sim_key(r['content']) == sim_key(item) for r in blocked):
                        raise ValueError('superseded profile value requires explicit correction')
                current = [str(x) for x in as_list(row[column])]
                duplicate = next((x for x in current if x == item or
                                  (len(x) > 6 and sim_key(x) == sim_key(item))), None)
                stored = duplicate if duplicate is not None else item
                if column in profile_entries.COLUMNS:
                    previous = profile_entries.classification_sections(conn, uid).get((column, stored, -1))
                    chosen = section if section is not None else previous
                    if chosen is None:
                        chosen = {'traits': 2, 'facts': 4, 'topics': 5, 'pending': 6}[column]
                    profile_entries.set_classification(conn if _batch is None else _batch._conn,
                                                       uid, column, stored, chosen, projection_id=-1)
                if duplicate is not None:
                    return False
                current.append(item)
                current = current[-limit:]
                conn.execute(f"UPDATE people SET {column}=? WHERE uid=?", (jdumps(current), str(uid)))
                if column in profile_entries.COLUMNS:
                    recorded_ms = now_ms()
                    conn.execute("INSERT INTO meta(key,value,updated_ms) VALUES(?,?,?) ON CONFLICT(key) DO NOTHING",
                                 (profile_entries.recorded_date_key(uid, column, item), ts_text(recorded_ms)[:10], recorded_ms))
                return True
        # Default touch owns its transaction; batch touch reuses the writer.
        # Re-read in either mode; never reuse a pre-lock snapshot.
        touch(uid, **({"_batch": _batch} if _batch is not None else {}))


class ListEditConflict(ValueError):
    """The opened ledger no longer matches, or the replacement duplicates another item."""


def replace_list_item(uid: str, column: str, index: int, expected_old: str, value: str, *, expected_snapshot: str, entry_id: str | None = None, expected_version: int | None = None) -> bool:
    """Replace one string in one ledger, checking the raw snapshot under the write lock."""
    if column not in LEDGERS:
        raise ValueError("非法四账字段")
    if type(index) is not int or index < 0:
        raise ValueError("index 必须是非负整数")
    if not all(isinstance(x, str) for x in (expected_old, value, expected_snapshot)):
        raise ValueError("旧值、快照和新值必须是字符串")
    value = value.strip()
    if not value:
        raise ValueError("新内容不能为空")
    try:
        snapshot_items = json.loads(expected_snapshot)
    except (ValueError, TypeError) as exc:
        raise ValueError("快照必须是原始 JSON 字符串数组") from exc
    if not isinstance(snapshot_items, list) or not all(isinstance(x, str) for x in snapshot_items):
        raise ValueError("快照必须是原始 JSON 字符串数组")
    with tx() as conn:
        require_legacy(conn)
        row = conn.execute(f"SELECT {column} FROM people WHERE uid=?", (str(uid),)).fetchone()
        if row is None:
            raise LookupError("库里没有这个人")
        raw = row[column]
        if raw != expected_snapshot:
            raise ListEditConflict("账目已变化，请关闭编辑、刷新后重新选择条目")
        # Equality with the validated raw snapshot also validates historical shape.
        current = snapshot_items
        if index >= len(current) or current[index] != expected_old:
            raise ListEditConflict("索引或旧值已变化，请关闭编辑、刷新后重新选择条目")
        if entry_id is not None or expected_version is not None:
            from . import profile_entries
            matches = [r for r in profile_entries.current_entries(conn, uid)
                       if r['id'] == entry_id and r['version'] == expected_version
                       and r['column_name'] == column and r['content'] == expected_old]
            if type(entry_id) is not str or type(expected_version) is not int or not matches:
                raise ListEditConflict('profile entry version conflict')
        if value == current[index]:
            return False
        others = [x for i, x in enumerate(current) if i != index]
        if value in others or any(sim_key(x) == sim_key(value) for x in others if len(x) > 6):
            raise ListEditConflict("与其它条目重复，请修改草稿；必要时关闭编辑、刷新后重新选择条目")
        from . import profile_entries
        if profile_entries.installed(conn):
            try:
                profile_entries.change(conn, uid, column, expected_old, value, actor='management',
                                       entry_id=entry_id, expected_version=expected_version)
            except ValueError as exc:
                raise ListEditConflict(str(exc)) from exc
        elif entry_id is not None or expected_version is not None:
            raise ListEditConflict('profile schema is not installed')
        section = profile_entries.classification_sections(conn, uid).get((column, expected_old, -1))
        if section is not None:
            profile_entries.set_classification(conn, uid, column, value, section, projection_id=-1)
        current[index] = value
        result = conn.execute(
            f"UPDATE people SET {column}=? WHERE uid=? AND {column}=?",
            (jdumps(current), str(uid), expected_snapshot),
        )
        if result.rowcount != 1:
            raise ListEditConflict("账目已变化，请关闭编辑、刷新后重新选择条目")
    return True


def add_profile_memory(uid: str, content: str, section, *, _batch: BatchWrite | None = None) -> bool:
    """Write a seven-section memory and its classification in the same transaction."""
    from . import profile_entries
    section = profile_entries.validate_section(section)
    column = ('facts', 'facts', 'traits', 'facts', 'facts', 'topics', 'pending')[section]
    return _append_list(uid, column, content, section=section, _batch=_batch)


def add_trait(uid: str, trait: str, *, section=None, _batch: BatchWrite | None = None) -> bool:
    return _append_list(uid, "traits", trait, section=section, _batch=_batch)


def add_fact(uid: str, fact: str, *, section=None, _batch: BatchWrite | None = None) -> bool:
    return _append_list(uid, "facts", fact, section=section, _batch=_batch)


def add_topic(uid: str, topic: str, *, section=None, _batch: BatchWrite | None = None) -> bool:
    return _append_list(uid, "topics", topic, section=section, _batch=_batch)


def add_pending(uid: str, item: str, *, section=None, _batch: BatchWrite | None = None) -> bool:
    return _append_list(uid, "pending", item, section=section, _batch=_batch)


def resolve_pending(uid: str, item: str, *, actor: str = '') -> bool:
    """把一件待办标记为完成（从 pending 移入 facts）。"""

    with tx() as conn:
        require_legacy(conn)
        row = conn.execute("SELECT pending, facts FROM people WHERE uid=?", (str(uid),)).fetchone()
        if row is None:
            return False
        pend = [str(x) for x in as_list(row["pending"])]
        if item not in pend:
            return False
        from . import profile_entries
        if profile_entries.installed(conn):
            if actor != 'management':
                raise ValueError('tracked completion requires explicit management action')
            profile_entries.change(conn, uid, 'pending', item, actor=actor, action='completed')
        pend.remove(item)
        fact = f"已完成：{item}".strip()
        facts = [str(x) for x in as_list(row["facts"])]
        duplicate = fact in facts or any(sim_key(x) == sim_key(fact) for x in facts if len(x) > 6)
        conn.execute("UPDATE people SET pending=? WHERE uid=?", (jdumps(pend), str(uid)))
        if not duplicate:
            facts.append(fact)
            conn.execute("UPDATE people SET facts=? WHERE uid=?", (jdumps(facts[-60:]), str(uid)))
            profile_entries.set_classification(conn, uid, 'facts', fact, 4, projection_id=-1)
            recorded_ms = now_ms()
            conn.execute("INSERT INTO meta(key,value,updated_ms) VALUES(?,?,?) ON CONFLICT(key) DO NOTHING",
                         (profile_entries.recorded_date_key(uid, 'facts', fact), ts_text(recorded_ms)[:10], recorded_ms))
    return True


def drop_pending(uid: str, keyword: str = "", *, actor: str = '') -> int:
    """把某人的待办里含关键词的条目直接删掉（取消，不是完成）。

    keyword 为空 = 这个人的待办全清。返回删了几条。
    主人说「不用管了」时用这个，别再下次又把旧事翻出来问。
    """

    with tx() as conn:
        require_legacy(conn)
        row = conn.execute("SELECT pending FROM people WHERE uid=?", (str(uid),)).fetchone()
        if row is None:
            return 0
        pend = [str(x) for x in as_list(row["pending"])]
        kw = str(keyword or "").strip()
        keep = [x for x in pend if kw and kw not in x] if kw else []
        gone = len(pend) - len(keep)
        if gone:
            from . import profile_entries
            if profile_entries.installed(conn):
                if actor != 'management':
                    raise ValueError('tracked cancellation requires explicit management action')
                for item in pend:
                    if item not in keep:
                        profile_entries.change(conn, uid, 'pending', item, actor=actor, action='revoked')
            conn.execute("UPDATE people SET pending=? WHERE uid=?", (jdumps(keep), str(uid)))
    return gone


def set_call_name(uid: str, call_name: str) -> None:
    """设置竹鸟对他的称呼（1.0 的「称呼」）。"""

    with tx() as conn:
        conn.execute("UPDATE people SET call_name=? WHERE uid=?", (call_name.strip(), str(uid)))


def set_relation(uid: str, relation: str) -> None:
    with tx() as conn:
        conn.execute("UPDATE people SET relation=? WHERE uid=?", (relation.strip(), str(uid)))


def set_note(uid: str, note: str) -> None:
    with tx() as conn:
        conn.execute("UPDATE people SET note=? WHERE uid=?", (truncate(note, 500, ""), str(uid)))


def display_name(person: dict[str, Any] | None, uid: str = "") -> str:
    """给人一个说得出嘴的称呼。"""

    if not person:
        return uid or "某人"
    return person.get("call_name") or person.get("nickname") or person.get("name") or person.get("uid") or uid


def describe(uid: str, *, max_chars: int = 600, query: str = "") -> str:
    """把一个人的档案拼成一段中文，供提示词使用。

    query 是她这会儿正在回的话：账本条目跟话题沾边的排前面（按关键词命中），
    沾不上边的退居其后、按新旧取——别让「最近一条」永远霸屏。
    """

    p = get(uid)
    if not p:
        return ""

    def _pick(items: list[str], k: int) -> list[str]:
        items = [str(x) for x in items]
        if len(items) <= k:
            return items
        if query:
            try:
                from .corpus import extract_keywords  # 函数内导入，避免模块环

                kws = [w for w in extract_keywords(query, limit=5) if len(str(w)) >= 2]
            except Exception:  # noqa: BLE001
                kws = []
            if kws:
                scored = [(1 if any(w in it for w in kws) else 0, i, it) for i, it in enumerate(items)]
                scored.sort(key=lambda t: (-t[0], t[1]))
                hit = [it for s, _i, it in scored if s > 0][:k]
                if hit:
                    return hit
        return items[-k:]

    parts: list[str] = [f"{display_name(p, uid)}（QQ {p['uid']}，{p['relation']}）"]
    if "facts" not in p:
        if p["note"]:
            parts.append("备注：" + p["note"])
        return truncate("\n".join(parts), max_chars, "")
    from . import profile_entries
    with ro() as conn:
        p = dict(p)
        for column in LEDGERS:
            p[column] = jdumps(profile_entries.visible_values(conn, str(p['uid']), column, as_list(p[column])))
    traits = [str(x) for x in as_list(p["traits"])]
    facts = [str(x) for x in as_list(p["facts"])]
    topics = [str(x) for x in as_list(p["topics"])]
    pend = [str(x) for x in as_list(p["pending"])]
    if traits:
        parts.append("特点：" + "；".join(_pick(traits, 6)))
    if facts:
        parts.append("我知道的事：" + "；".join(_pick(facts, 6)))
    if topics:
        parts.append("常聊：" + "、".join(_pick(topics, 6)))
    if pend:
        parts.append("还欠他：" + "；".join(pend[-4:]))
    if p["note"]:
        parts.append("备注：" + p["note"])
    return truncate("\n".join(parts), max_chars, "")


def roster(limit: int = 30, *, compact: bool = True) -> str:
    """常联系人名单（一行一个），用于提示词里「我认识谁」。"""

    lines: list[str] = []
    for p in top(limit):
        name = display_name(p)
        tag = "（主人）" if p["is_master"] else ""
        extra = ""
        if not compact and "facts" in p:
            from . import profile_entries
            with ro() as conn:
                facts = profile_entries.visible_values(conn, str(p['uid']), 'facts', [str(x) for x in as_list(p['facts'])])
            extra = "：" + "；".join(facts[-2:]) if facts else ""
        lines.append(f"- {name}{tag}{extra}")
    return "\n".join(lines)


@projected
def observe(uid: str, trait: str = "", fact: str = "", topic: str = "", *, _batch: BatchWrite | None = None) -> None:
    """一次观察落档（供自动提炼调用），并镜像 JSONL。"""

    p = get(uid, **({"_batch": _batch} if _batch is not None else {}))
    name = display_name(p, uid) if p else uid
    changed = []
    if trait and add_trait(uid, trait, **({"_batch": _batch} if _batch is not None else {})):
        changed.append(("特点", trait))
    if fact and add_fact(uid, fact, **({"_batch": _batch} if _batch is not None else {})):
        changed.append(("事实", fact))
    if topic and add_topic(uid, topic, **({"_batch": _batch} if _batch is not None else {})):
        changed.append(("话题", topic))
    for kind, text in changed:
        (mirror if _batch is None else _batch.enqueue)("people", {"时间": ts_text(now_ms()), "QQ": str(uid), "昵称": name, "类型": kind, "内容": text})


def profile_overview(uid: str) -> dict[str, Any] | None:
    """Management-only seven-section view; does not expand chat visibility."""
    from . import profile_entries
    with ro() as conn:
        conn.execute('BEGIN')
        if legacy_retired(conn):
            return None
        return profile_entries.management_profile(conn, uid)


def profile_history(uid: str) -> list[dict[str, Any]]:
    from . import profile_entries
    with ro() as conn:
        conn.execute('BEGIN')
        if legacy_retired(conn):
            return []
        valid = {(r['id'], r['version']) for r in profile_entries.current_entries(conn, uid)}
        result = []
        for r in profile_entries.history(conn, uid):
            verified = profile_entries._evidence_current(conn, r['evidence'])
            result.append(dict(r, valid=(r['id'], r['version']) in valid, source_verified=verified,
                               evidence_status='verified' if verified else 'unknown' if r['evidence'] == '[]' else 'invalid'))
        return result


def delete_person(uid: str) -> int:
    from . import person_book, profile_entries
    with tx() as conn:
        if not legacy_retired(conn):
            profile_entries.revoke_uid(conn, uid, actor='management')
        person_book.revoke_uid(conn, uid)
        return conn.execute('DELETE FROM people WHERE uid=?', (uid,)).rowcount


def remove_list_item(uid: str, column: str, item: str) -> int:
    from . import profile_entries
    if column not in LEDGERS:
        raise ValueError('非法四账字段')
    with tx() as conn:
        require_legacy(conn)
        row = conn.execute('SELECT '+column+' FROM people WHERE uid=?', (uid,)).fetchone()
        values = as_list(row[0]) if row else []
        if item not in values:
            return 0
        if profile_entries.installed(conn):
            profile_entries.change(conn, uid, column, item, actor='management', action='revoked')
        conn.execute('UPDATE people SET '+column+'=? WHERE uid=?', (jdumps([v for v in values if v != item]), uid))
        return 1


def people_stats() -> dict[str, Any]:
    return {
        "总数": int(one("SELECT COUNT(*) AS n FROM people")["n"]),
        "有名字": int(one("SELECT COUNT(*) AS n FROM people WHERE name<>''")["n"]),
        "主人": int(one("SELECT COUNT(*) AS n FROM people WHERE is_master=1")["n"]),
        "今天见过": int(
            one("SELECT COUNT(*) AS n FROM people WHERE last_seen_ms >= ?", (now_ms() - 86400_000,))["n"]
        ),
    }


def junk_rows() -> list[dict[str, Any]]:
    """档案里那些「假人」和「脏名字」。"""

    out: list[dict[str, Any]] = []
    for p in rows("SELECT uid, name, nickname, call_name, interactions FROM people"):
        uid = str(p["uid"])
        if _is_fake_person(uid):
            out.append({"uid": uid, "干嘛": "删掉假人", "细节": f"uid 不像号：{uid[:16]}…"})
            continue
        for col in ("name", "nickname", "call_name"):
            值 = str(p[col] or "").strip()
            if not 值:  # 空列不是「脏」，别当成要清的东西（自查时踩过：空 call_name 被数成脏名字）
                continue
            why = junk_name(值, uid)
            if why:
                out.append({"uid": uid, "干嘛": "清名字", "列": col, "值": 值, "细节": why})
    return out


def _move_links(old: str, new: str, *, dry_run: bool) -> dict[str, int]:
    """把某个 uid 名下的印象/轮次/记忆/消息搬到另一个 uid 上。"""

    require_legacy()
    counts = {
        "印象": int(one("SELECT COUNT(*) AS n FROM impressions WHERE who=?", (old,))["n"]),
        "轮次": int(one("SELECT COUNT(*) AS n FROM turns WHERE who=?", (old,))["n"]),
        "记忆": int(one("SELECT COUNT(*) AS n FROM memories WHERE subject=?", (old,))["n"]),
        "消息": int(one("SELECT COUNT(*) AS n FROM messages WHERE who_id=?", (old,))["n"]),
    }
    from . import message_cold
    with tx() as conn:
        if message_cold.installed(conn):
            counts['消息'] += conn.execute('SELECT COUNT(*) FROM message_cold WHERE who_id=?', (old,)).fetchone()[0]
    if dry_run:
        return counts
    src = get(old) or {}
    with tx() as conn:
        from . import person_book, profile_entries
        require_legacy(conn)
        person_book.check_merge(conn, old, new)
        if profile_entries.history(conn, old) or profile_entries.history(conn, new):
            raise ValueError('tracked profile merge requires explicit lineage mapping')
        if profile_entries.classifications_installed(conn):
            mappings = list(conn.execute(
                "SELECT content,projection_id,section FROM profile_classifications WHERE uid=? AND source='impression' "
                "AND projection_id IN (SELECT id FROM impressions WHERE who=?)", (old, old)))
            for content, projection_id, section in mappings:
                profile_entries.set_classification(conn, new, 'impression', content, section, projection_id=projection_id)
                conn.execute("DELETE FROM profile_classifications WHERE uid=? AND source='impression' "
                             "AND content=? AND projection_id=?", (old, content, projection_id))
        conn.execute("UPDATE impressions SET who=? WHERE who=?", (new, old))
        conn.execute("UPDATE turns SET who=? WHERE who=?", (new, old))
        conn.execute("UPDATE memories SET subject=? WHERE subject=?", (new, old))
        conn.execute("UPDATE messages SET who_id=? WHERE who_id=?", (new, old))
        if message_cold.installed(conn):
            conn.execute('UPDATE message_cold SET who_id=? WHERE who_id=?', (new, old))
        conn.execute(
            "UPDATE people SET interactions=interactions+?, last_seen_ms=MAX(last_seen_ms,?),"
            " name=COALESCE(NULLIF(name,''), NULLIF(?,'')) WHERE uid=?",
            (int(src.get("interactions") or 0), int(src.get("last_seen_ms") or 0),
             str(src.get("name") or src.get("nickname") or ""), new),
        )
        conn.execute("DELETE FROM people WHERE uid=?", (old,))
    return counts


def merge_names(*, dry_run: bool = True) -> dict[str, Any]:
    """1.0 老账里「uid 存的是名字」的行，按名字并到有号码的那一行上。

    同一人的旧名字与数字编号需要合并。
    """

    if legacy_retired():
        return {"并了几个人": 0, "细节": []}
    out: list[dict[str, Any]] = []
    for p in rows("SELECT * FROM people WHERE uid NOT GLOB '[0-9]*'"):
        uid = str(p["uid"])
        名字 = (str(p["name"] or "").strip() or str(p["nickname"] or "").strip() or uid).strip()
        if not 名字:
            continue
        目标 = one(
            "SELECT * FROM people WHERE uid GLOB '[0-9]*' AND (name=? OR nickname=? OR call_name=?) LIMIT 1",
            (名字, 名字, 名字),
        ) or one("SELECT * FROM people WHERE uid GLOB '[0-9]*' AND aliases LIKE ? LIMIT 1", (f"%{名字}%",))
        if not 目标 or str(目标["uid"]) == uid:
            continue
        件数 = _move_links(uid, str(目标["uid"]), dry_run=dry_run)
        out.append({"从": uid, "并到": str(目标["uid"]), "名字": 名字, **件数})
    return {"并了几个人": len(out), "细节": out}


def tidy_chats(*, dry_run: bool = True) -> dict[str, Any]:
    """会话名上的脏东西（`某人`、纯号码、一整句话）——清掉，界面就只显示号。"""

    bad: list[dict[str, Any]] = []
    for c in rows("SELECT where_key, name FROM chats WHERE COALESCE(name,'')<>''"):
        值 = str(c["name"] or "").strip()
        if junk_name(值, c["where_key"] if _looks_like_id(c["where_key"]) else ""):
            bad.append({"场合": str(c["where_key"]), "名字": 值})
    if not dry_run:
        for b in bad:
            with tx() as conn:
                conn.execute("UPDATE chats SET name='' WHERE where_key=?", (b["场合"],))
    return {"清掉会话名": len(bad), "细节": bad[:20]}


def tidy(*, dry_run: bool = True) -> dict[str, Any]:
    """收拾档案：删掉假人、清掉脏名字、把老账里的同一个人并回来（默认只看不动）。"""

    found = junk_rows()
    清名 = [x for x in found if x["干嘛"] == "清名字"]
    删人 = [x for x in found if x["干嘛"] == "删掉假人"]
    并 = merge_names(dry_run=dry_run)
    场 = tidy_chats(dry_run=dry_run)
    if not dry_run:
        for x in 清名:
            with tx() as conn:
                conn.execute(f"UPDATE people SET {x['列']}='' WHERE uid=?", (x["uid"],))
        for x in 删人:
            delete_person(x['uid'])
    return {
        "看完没": bool(dry_run),
        "清掉名字": len(清名),
        "删掉假人": len(删人),
        "并到本人": 并["并了几个人"],
        "并的细节": 并["细节"],
        "清掉会话名": 场["清掉会话名"],
        "会话细节": 场["细节"],
        "细节": found[:40],
    }


def merge(a_uid: str, b_uid: str) -> dict[str, Any]:
    """把 b 合并进 a（同一个人两个号的情况）。"""

    from . import person_book
    with tx() as conn:
        person_book.check_merge(conn, a_uid, b_uid)
        migrated = legacy_retired(conn)
        columns = IDENTITY_COLUMNS if migrated else "*"
        a = conn.execute(f"SELECT {columns} FROM people WHERE uid=?", (str(a_uid),)).fetchone()
        b = conn.execute(f"SELECT {columns} FROM people WHERE uid=?", (str(b_uid),)).fetchone()
        if a is None or b is None:
            raise ValueError("merge 需要两个都存在的人")
        for col in (("aliases",) if migrated else ("aliases", *LEDGERS)):
            merged = list(dict.fromkeys([str(x) for x in as_list(a[col])] + [str(x) for x in as_list(b[col])]))
            conn.execute(f"UPDATE people SET {col}=? WHERE uid=?", (jdumps(merged), str(a_uid)))
        conn.execute(
            "UPDATE people SET interactions=interactions+?, last_seen_ms=MAX(last_seen_ms,?) WHERE uid=?",
            (int(b["interactions"]), int(b["last_seen_ms"]), str(a_uid)),
        )
        got = conn.execute(f"SELECT {columns} FROM people WHERE uid=?", (str(a_uid),)).fetchone()
        return dict(got) if got is not None else {}


def bump_interaction_seen(uid: str) -> None:
    bump_stat("msgs_in", 0)
    with tx() as conn:
        conn.execute("UPDATE people SET last_seen_ms=? WHERE uid=?", (now_ms(), str(uid)))


def pending_all(limit: int = 50) -> list[tuple[str, str]]:
    """所有未完成的承诺：(uid, 待办)。"""

    from . import profile_entries
    with ro() as conn:
        conn.execute("BEGIN")
        if legacy_retired(conn):
            return []
        found = conn.execute("SELECT uid,pending FROM people WHERE pending<>'[]' ORDER BY last_seen_ms DESC LIMIT ?", (limit,))
        return [(str(uid), str(item)) for uid, pending in found for item in as_list(pending)
                if profile_entries.visible_values(conn, str(uid), "pending", [str(item)])]


def mark_names(uid: str, names: Sequence[str]) -> None:
    """给某人补别名。"""

    for n in names:
        _append_list(uid, "aliases", n)
