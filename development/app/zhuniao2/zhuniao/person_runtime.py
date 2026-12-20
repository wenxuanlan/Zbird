"""人物档案的模型视图。管理视图不经过这里，也不作为模型材料。"""
from __future__ import annotations

import json
import sqlite3

from . import db, execution, memory_privacy, person_book
from .textutil import as_list, truncate, ts_text


def _label(row):
    name = row.get('name') or ''
    return f"{name}（UID {row['uid']}）"


def describe(row, *, detail=False, history=False):
    status = ('当前' if row['current'] else '历史') + '·' + row['action']
    body = row.get('excerpt') or row['content']
    period = f"（{row['period']}）" if row.get('period') else ''
    text = f"【{row['title']}｜{status}｜{row['basis']}】{period}{body}"
    if row.get('task_id'):
        text += f"（任务 {row['task_id']}：{row['task_status'] or '未查到状态'}）"
    if detail:
        text = f"[{row['id']} v{row['version']} · {ts_text(row['ts_ms'])}] " + text
    if history and row.get('reason'):
        text += f"；原因：{row['reason']}"
    return text


def highlights(query, where_key, *, uid='', history=False, limit=8, automatic=False):
    if not query.strip() or not memory_privacy.trusted_target(where_key):
        return []
    from . import person_search
    matches = person_search.search(query, where_key=where_key, uid=uid, history=history,
                                   limit=limit, automatic=automatic)
    out = []
    seen = set()
    for row in matches:
        key = (row['uid'], row['id'], row['version'])
        if key in seen:
            continue
        if automatic and row['title'] == '我眼中的他':
            ctx = execution.current()
            if (ctx and ctx.where_key == where_key and ctx.actor == row['uid']) or (
                    where_key == 'private:' + row['uid']):
                # 说话人的第一人称概述由 persona 单独展示。
                continue
        seen.add(key)
        out.append(f"【人物】{_label(row)} " + describe(row, detail=not automatic, history=history))
    return out


def visible(uid, where_key, *, history=False):
    if not memory_privacy.trusted_target(where_key):
        return []
    with db.ro() as conn:
        conn.execute('BEGIN')
        return person_book.rows(conn, where_key=where_key, uid=uid, history=history)


def brief(uid, where_key):
    """None 表示尚无可见档案；撤下最后一条也不能回退到旧印象。"""
    entries = visible(uid, where_key, history=True)
    if not entries:
        return None
    for row in entries:
        if row['current'] and row['title'] == '我眼中的他':
            return truncate(describe(row), 320)
    return ''


def matching_people(who, where_key):
    """只以唯一、精确的名字定位；同名候选交给竹鸟确认，不能让 LIMIT 1 代选。"""
    from . import people, memory
    who = str(who).strip()
    if not who:
        return []
    if memory.safe_impressions_active():
        # 共享的是已核验的 UID 档案，不借机开放旧名册、昵称或其它窗口的消息。
        if visible(who, where_key, history=True):
            return [{'uid': who}]
        person = people.chat_find(who, where_key)
        return [person] if person else []
    person = people.get(who)
    if person:
        return [person]
    matching = [p for p in db.rows('SELECT * FROM people') if who in (
        p['name'], p['nickname'], p['call_name'], *as_list(p['aliases']))]
    return matching


def read(uid, where_key, *, history=False, offset=0):
    data = visible(uid, where_key, history=True)
    if not data:
        return ''
    if not history:
        data = [r for r in data if r['current']]
    if not data:
        return '以前的判断已经撤下，目前没有新的结论。'
    # 用字符而非条目作游标；单条长文也可能超过工具回执的上限。
    text = '\n'.join(describe(row, detail=True, history=history) for row in data)
    end = offset + 2600
    if end >= len(text):
        return text[offset:] or '已到末尾。'
    boundary = text.rfind('\n', offset + 1800, end)
    if boundary != -1:
        end = boundary + 1
    return text[offset:end] + f'\n还有内容，who_is 保持查询条件，用 offset={end} 续读。'


def revise(uid, changes, message_ids=None):
    """从当前上下文记录修订来源；整理工具的已展示消息不能由普通聊天复用。"""
    from . import daily_impressions as daily
    from .tools import TOOLS
    ctx = execution.current()
    if ctx is None or not ctx.permits(TOOLS['revise_person']):
        return {'ok': False, 'text': '本次没有人物修订权限。'}
    try:
        if isinstance(changes, str):
            changes = json.loads(changes)
        if (not isinstance(uid, str) or not uid.strip() or not isinstance(changes, list)
                or not changes or not all(isinstance(value, dict) for value in changes)):
            raise ValueError('请给出人物 UID 和修订对象数组。')
        if ctx.where_key == daily.WHERE:
            return daily.revise_profile(uid, changes, message_ids)
        if message_ids or not memory_privacy.trusted_target(ctx.where_key):
            raise ValueError('只有整理时才能引用本页真实消息 ID。')
        with db.tx() as conn:
            changed = person_book.write(conn, uid, changes, where_key=ctx.where_key, actor='chat')
        refs = '、'.join(f"{r['id']} v{r['version']}" for r in changed)
        return {'ok': True, 'text': f'档案已更新：{refs}' if refs else '没有新的修订。'}
    except (ValueError, LookupError) as exc:
        return {'ok': False, 'text': str(exc)}
    except (OSError, sqlite3.Error, RuntimeError) as exc:
        return {'ok': False, 'text': f'本次未完成档案修订：{type(exc).__name__}。'}


def study_snapshot(conn, shown, offset=0):
    """只随原资料页发出，不把正文写进工具回执、长期记忆或共享历史。"""
    from . import memories_provenance, memory_manage
    pairs = dict.fromkeys((str(row['who_id']), row['where_key']) for row in shown)
    snapshot = []
    included = set()
    taken = person_book.excluded(conn)
    safe = memories_provenance.active(conn)
    for uid, where in pairs:
        if not uid or not memory_privacy.trusted_target(where):
            continue
        # 同一页出现多个窗口时，认识只展示一次；可接管的长期记忆仍逐个原会话核对。
        history = [] if uid in included else person_book.rows(conn, uid=uid, where_key=where, history=True)
        included.add(uid)
        current = sorted((r for r in history if r['current']), key=lambda r: r['title'] != '我眼中的他')
        prior = [r for r in history if not r['current']]
        links = []
        for raw in conn.execute("SELECT * FROM memories WHERE kind='长期' AND subject=? AND where_key=? "
                                "ORDER BY ts_ms DESC,id DESC", (uid, where)):
            if raw['id'] in taken:
                continue
            if safe:
                binding = conn.execute('SELECT * FROM memories_sources WHERE memories_id=?',
                                       (raw['id'],)).fetchone()
                if not memories_provenance.validate(conn, dict(raw), binding, {}):
                    continue
            reviewed = memory_manage.reviewed('memories', [dict(raw)], conn=conn)
            if reviewed:
                links.append({'id': raw['id'], '内容': truncate(reviewed[0]['content'], 100)})
            if len(links) > offset + 6:
                break
        if current or prior or links:
            snapshot.append(dict(uid=uid, where_key=where,
                当前=[dict(id=r['id'], version=r['version'], 栏目=r['title'], 状态=r['action'],
                          依据=r['basis'], 内容=truncate(r['content'], 120)) for r in current[offset:offset+6]],
                后续起点=offset+6 if max(len(current), len(links)) > offset+6 else None,
                旧判断=[truncate(r['content'], 80) for r in prior[:2]], 可核对的长期记忆=links[offset:offset+6]))
    return snapshot
