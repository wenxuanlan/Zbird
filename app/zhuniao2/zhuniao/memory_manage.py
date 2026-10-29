"""她自己维护自有语义记忆：巡检（分页读 + 版本哈希）+ 精确字段 CAS 改写。

边界写死在这里，不靠调用方自觉：

* kind 白名单就是这张表；没有 SQL、没有任意路径、没有批量删除、没有「自动整理」。
* 每条记录一个 revision 哈希：只覆盖稳定列，改之前必须在 BEGIN IMMEDIATE 里
  比对通过，过期一律拒绝，不做「尽力而为」的覆盖。
* 字段白名单：身份（uid / is_master / where_key / source / 时间 / dedup）和证据
  （来源绑定、receipt、原始聊天）都不在可改面里——原始聊天是证据，不是可改写的记忆。
* 改正文时同事务里让旧证据/旧向量失效：新正文不会因为旧来源而被当成已验证。
* 四账（traits/facts/topics/pending）走 profile_entries 的纠正历史，和既有管理端
  同一套账；actor 记真实维护身份，不冒充 management。
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from . import db

#: inspect 返回的完整 revision：64 位小写十六进制，精确匹配，不做前缀放行。
_REVISION = re.compile(r'[0-9a-f]{64}')

PRIVATE_NOTICE = '私有记忆：只给她自己维护用，记录原文不得转发给任何人。'

#: 主人定的规矩属于主人授权面，不是她自有记忆：明确排除，改不了。
EXCLUDED = {
    'master_rules': '主人定的规矩/约束，属于主人的授权面，不是模型自有记忆，这里明确不改',
    'messages': '原始聊天是证据，不是可改写的记忆；要改就改由它派生出来的记忆条目',
}

LEDGERS = ('traits', 'facts', 'topics', 'pending')

#: kind -> 表、主键、搜索列、可改字段（字段名 -> (最小长度, 最大长度, 类型)）。
KINDS: dict[str, dict[str, Any]] = {
    'memories': {
        'table': 'memories', 'pk': 'id', 'label': '长短记忆',
        'order': 'id DESC', 'search': ('content', 'subject'),
        'fields': {'content': (1, 1200, 'text'), 'importance': (1, 5, 'int')},
        'volatile': ('use_count', 'last_used_ms'),
        'sources': ('memories_sources', 'memories_id'),
        'vector': True,
    },
    'impressions': {
        'table': 'impressions', 'pk': 'id', 'label': '印象',
        'order': 'id DESC', 'search': ('content', 'who', 'nickname', 'kind'),
        'fields': {'content': (1, 600, 'text'), 'kind': (1, 20, 'text'), 'nickname': (0, 40, 'text')},
        'sources': ('impression_sources', 'impression_id'),
        # 印象正文同时是人物档案里 'impression' 的投影：改正文必须走同一套纠正历史。
        'profile': 'impression',
    },
    'people': {
        'table': 'people', 'pk': 'uid', 'label': '人物',
        'order': 'last_seen_ms DESC, uid', 'search': ('uid', 'name', 'nickname', 'call_name', 'relation', 'note'),
        'fields': {'call_name': (0, 40, 'text'), 'relation': (0, 40, 'text'), 'note': (0, 600, 'text')},
        'ledger': True,
        'volatile': ('interactions', 'first_seen_ms', 'last_seen_ms'),
    },
    'diary': {
        'table': 'diary', 'pk': 'id', 'label': '日记',
        'order': 'id DESC', 'search': ('content', 'mood'),
        'fields': {'content': (1, 1500, 'text'), 'mood': (0, 40, 'text')},
        'sources': ('diary_sources', 'diary_id'),
    },
    'group_events': {
        'table': 'group_events', 'pk': 'id', 'label': '群事件',
        'order': 'id DESC', 'search': ('event', 'group_id'),
        'fields': {'event': (1, 800, 'text')},
    },
    'kb': {
        'table': 'kb', 'pk': 'id', 'label': '知识库',
        'order': 'id DESC', 'search': ('title', 'body'),
        'fields': {'title': (0, 200, 'text'), 'body': (1, 8000, 'text')},
        'volatile': ('hits',), 'sources': ('kb_sources', 'kb_id'),
    },
    'knowledge': {
        'table': 'knowledge', 'pk': 'id', 'label': '教过的问答',
        'order': 'id DESC', 'search': ('question', 'answer'),
        'fields': {'question': (1, 500, 'text'), 'answer': (1, 4000, 'text')},
        'volatile': ('hits',),
    },
    'experiences': {
        'table': 'experiences', 'pk': 'id', 'label': '经验',
        'order': 'id DESC', 'search': ('title', 'body', 'kind'),
        # status/evidence 不改：验证状态不能自己写，旧证据也不能给新正文背书。
        'fields': {'kind': (1, 20, 'text'), 'title': (0, 200, 'text'), 'body': (1, 4000, 'text')},
    },
    'corpus': {
        'table': 'corpus', 'pk': 'id', 'label': '语料',
        'order': 'id DESC', 'search': ('topic', 'content', 'section'),
        'fields': {'section': (1, 8, 'text'), 'topic': (0, 120, 'text'), 'content': (1, 2000, 'text')},
        'volatile': ('use_count', 'last_used_ms'),
        'sources': ('corpus_sources', 'corpus_id'),
    },
    'activity_notes': {
        'table': 'activity_notes', 'pk': 'id', 'label': '个人笔记',
        'order': 'id DESC', 'search': ('title', 'content'),
        'fields': {'title': (0, 200, 'text'), 'content': (1, 20000, 'text')},
        'volatile': ('created_ms', 'updated_ms'),
    },
    # 她自己的说法释义：只走 set_manual（manual=1、清 review），不直接 UPDATE，
    # 这样「人工改过」和旧复审判定都按既有语义一起失效。
    'expression_state': {
        'table': 'expression_state', 'pk': 'key', 'label': '说法释义',
        'order': 'last_active DESC, key', 'search': ('content', 'situation', 'meaning', 'where_key'),
        'fields': {'meaning': (1, 200, 'text')},
        'manual': True,
        'volatile': ('last_active', 'injected_count', 'observed_count', 'last_attempt', 'last_inference'),
    },
}

_SPACE = '0123456789abcdef'


class RevisionConflict(ValueError):
    """revision 过期：这条记录在 inspect 之后已经被改过。"""


def kinds() -> list[str]:
    return list(KINDS)


def catalog() -> list[dict[str, Any]]:
    """她能维护的每一个类型 + 表里现在有多少条；表还没建就跳过。"""

    out: list[dict[str, Any]] = []
    for kind, spec in KINDS.items():
        if not _table(db.scalar("SELECT COUNT(1) FROM sqlite_master WHERE type='table' AND name=?",
                                (spec['table'],), default=0), 1):
            continue
        count = db.scalar(f'SELECT COUNT(1) FROM {spec["table"]}', default=0)
        item = {'kind': kind, 'label': spec['label'], 'count': int(count or 0),
                'fields': sorted(spec['fields'])}
        if spec.get('ledger'):
            item['ledger_fields'] = list(LEDGERS)
            item['ledger_edit'] = '{"ledger":"traits","index":0,"old":"旧","new":"新"}'
        out.append(item)
    return out


def page(kind: str, *, query: str = '', offset: Any = 0, limit: Any = 20) -> dict[str, Any]:
    spec = _need(kind)
    off = _bounded(offset, 'offset', 0, 1000000)
    lim = _bounded(limit, 'limit', 1, 50)
    q = str(query or '').strip()
    where, params = _where(spec, q)
    total = int(db.scalar(f'SELECT COUNT(1) FROM {spec["table"]} {where}', tuple(params), default=0) or 0)
    got = db.rows(
        f'SELECT * FROM {spec["table"]} {where} ORDER BY {spec["order"]} LIMIT ? OFFSET ?',
        (*params, lim, off),
    )
    return {'kind': kind, 'label': spec['label'], 'query': q, 'total': total, 'offset': off,
            'limit': lim, 'items': [_public(row, spec) for row in got]}


def read(kind: str, record_id: Any) -> dict[str, Any]:
    spec = _need(kind)
    rid = _rid(spec, record_id)
    row = db.one(f'SELECT * FROM {spec["table"]} WHERE {spec["pk"]}=?', (rid,))
    if row is None:
        raise LookupError(f'{spec["label"]}里没有这条记录：{record_id}')
    return _public(row, spec)


def edit(kind: str, record_id: Any, changes: Any, *, expected_revision: Any, actor: str) -> dict[str, Any]:
    """按 revision 精确改一条；整段在 BEGIN IMMEDIATE 里，过期不覆盖。"""

    spec = _need(kind)
    if not isinstance(changes, dict) or not changes:
        raise ValueError('changes 必须是一个非空对象，写明要改的字段和新值')
    expected = str(expected_revision or '').strip()
    if not _REVISION.fullmatch(expected):
        raise ValueError('expected_revision 必须是 inspect 返回的完整 64 位十六进制 revision')
    rid = _rid(spec, record_id)
    who = str(actor or '').strip()
    if not who or who == 'learning':
        raise ValueError('缺少可信的维护身份，不能改记忆')
    with db.tx() as conn:
        row = _row(conn, spec, rid)
        if row is None:
            raise LookupError(f'{spec["label"]}里没有这条记录：{record_id}')
        full = _revision(row, spec)
        if full != expected:
            raise RevisionConflict('这条记录已经变过了（revision 过期），重新 inspect 再改，别覆盖别人的改动')
        if spec.get('ledger') and 'ledger' in changes:
            changed = _edit_ledger(conn, spec, rid, row, changes, who)
        elif spec.get('manual'):
            changed = _edit_manual(conn, spec, rid, changes)
        else:
            changed = _edit_fields(conn, spec, rid, row, changes, who)
        after = _row(conn, spec, rid)
        assert after is not None, 'row vanished inside its own write transaction'
        fresh = _public(after, spec)
    return {'kind': kind, 'label': spec['label'], 'id': rid, 'changed': changed,
            'revision': fresh['revision'], 'item': fresh,
            'note': '旧来源绑定/旧向量已在同一事务里失效；改后的正文按未验证对待，别拿旧证据说它已经核实过。'}


# ---------------------------------------------------------------- 写入细节


def _edit_fields(conn, spec: dict[str, Any], rid: Any, row: dict[str, Any],
                 changes: dict[str, Any], actor: str) -> list[str]:
    fields = spec['fields']
    unknown = sorted(set(changes) - set(fields))
    if unknown:
        raise ValueError('这些字段不能改：' + '、'.join(unknown) + '；可改：' + '、'.join(sorted(fields)))
    values: dict[str, Any] = {}
    for key, (low, high, kind) in fields.items():
        if key in changes:
            values[key] = _value(key, changes[key], low, high, kind)
    if not values:
        raise ValueError('没有要改的字段')
    if spec.get('profile') and 'content' in values and values['content'] != row.get('content'):
        # 印象正文有档案投影：先按同一套纠正历史记一笔，别只改表让旧档案变幽灵。
        _correct_profile(conn, spec, rid, row, str(values['content']), actor)
    sets = ', '.join(f'{key}=?' for key in values)
    cur = conn.execute(
        f'UPDATE {spec["table"]} SET {sets} WHERE {spec["pk"]}=?',
        (*values.values(), rid),
    )
    if cur.rowcount != 1:
        raise RevisionConflict('记录在写入时不见了，没改')
    _invalidate(conn, spec, rid, values)
    return sorted(values)


def _correct_profile(conn, spec: dict[str, Any], rid: Any, row: dict[str, Any],
                     new: str, actor: str) -> None:
    """只纠正确实投影过的那一条；没有投影就没有幽灵要修，不凭空造历史。"""

    from . import profile_entries
    column = str(spec.get('profile') or '')
    old = str(row.get('content') or '')
    if not column or not old or old == new or not profile_entries.installed(conn):
        return
    hit = conn.execute(
        'SELECT 1 FROM profile_entries WHERE column_name=? AND projection_id=? '
        "AND status='current' AND content=? LIMIT 1",
        (column, rid, old),
    ).fetchone()
    if hit is None:
        return
    uid = str(row.get('who') or '').strip()
    if not uid:
        raise ValueError('这条印象没写是谁的，改正文前先别动档案')
    entry_id = profile_entries.change(conn, uid, column, old, new, actor=actor, projection_id=rid)
    _clear_new_evidence(conn, entry_id)


def _clear_new_evidence(conn, entry_id: str) -> None:
    """只清刚写出的 current 版本的证据：新正文不算被旧引文验证过。"""

    got = conn.execute(
        "SELECT version FROM profile_entries WHERE id=? AND status='current' "
        'ORDER BY version DESC LIMIT 1',
        (entry_id,),
    ).fetchone()
    if got is None:
        raise ValueError('档案纠正没留下新的 current 版本，没改')
    conn.execute("UPDATE profile_entries SET evidence='[]' WHERE id=? AND version=?",
                 (entry_id, int(got[0])))


def _edit_ledger(conn, spec: dict[str, Any], uid: str, row: dict[str, Any],
                 changes: dict[str, Any], actor: str) -> list[str]:
    if set(changes) != {'ledger', 'index', 'old', 'new'}:
        raise ValueError('改四账要正好给 ledger/index/old/new 四项')
    ledger = changes['ledger']
    if not isinstance(ledger, str) or ledger not in LEDGERS:
        raise ValueError('ledger 只能是 traits/facts/topics/pending')
    index = changes['index']
    if type(index) is not int or index < 0:
        raise ValueError('index 必须是非负整数')
    old = _value('old', changes['old'], 1, 600, 'text')
    new = _value('new', changes['new'], 1, 600, 'text')
    if old == new:
        raise ValueError('新旧值一样，没有要改的')
    try:
        items = json.loads(row[ledger])
    except (TypeError, ValueError) as exc:
        raise ValueError('这条账目存储坏了，先别改，等主人看') from exc
    if not isinstance(items, list) or not all(isinstance(x, str) for x in items):
        raise ValueError('这条账目格式不对，先别改')
    if index >= len(items) or items[index] != old:
        raise RevisionConflict('索引或旧值对不上（可能刚被改过），重新 inspect 再改')
    raw = row[ledger]
    # 与既有账本同一套纠正历史：旧值标 corrected、新值进 current；actor 是真实维护身份。
    from . import profile_entries
    if profile_entries.installed(conn):
        entry_id = profile_entries.change(conn, uid, ledger, old, new, actor=actor)
        _clear_new_evidence(conn, entry_id)
    items[index] = new
    cur = conn.execute(
        f'UPDATE people SET {ledger}=? WHERE uid=? AND {ledger}=?',
        (json.dumps(items, ensure_ascii=False), uid, raw),
    )
    if cur.rowcount != 1:
        raise RevisionConflict('账目在写入时被别处改过，没改')
    return [ledger]


def _edit_manual(conn, spec: dict[str, Any], rid: Any, changes: dict[str, Any]) -> list[str]:
    extra = sorted(set(changes) - set(spec['fields']))
    if extra:
        raise ValueError('这些字段不能改：' + '、'.join(extra) + '；这个类型只能改：' + '、'.join(sorted(spec['fields'])))
    if 'meaning' not in changes:
        raise ValueError('没有要改的字段：这个类型只能改 meaning（释义）')
    meaning = _value('meaning', changes['meaning'], 1, 200, 'text')
    from . import expression_learning
    if not expression_learning.set_manual(conn, rid, meaning):
        raise LookupError('没有这条说法记录：' + str(rid))
    return ['meaning']


def _invalidate(conn, spec: dict[str, Any], rid: Any, changed: dict[str, Any]) -> None:
    """正文/字段一改，旧来源绑定立刻失效；记忆正文还清掉旧向量。"""

    source = spec.get('sources')
    if source and _exists(conn, source[0]):
        conn.execute(f'DELETE FROM {source[0]} WHERE {source[1]}=?', (rid,))
    if spec.get('vector') and 'content' in changed:
        for table in ('mem_vec', 'mem_vec_spaces'):
            if _exists(conn, table):
                conn.execute(f"DELETE FROM {table} WHERE kind='memories' AND rid=?", (rid,))


# ---------------------------------------------------------------- 读取细节


def _public(row: dict[str, Any], spec: dict[str, Any]) -> dict[str, Any]:
    item = {k: v for k, v in row.items() if k != 'dedup'}
    item['id'] = row[spec['pk']]
    item['table'] = spec['table']  # 表名放 table；kind 留给记录自己的语义列（长期/印象…）
    item['revision'] = _revision(row, spec)
    item['when_ms'] = int(row.get('ts_ms') or row.get('created_ms') or 0)
    return item


def _revision(row: dict[str, Any], spec: dict[str, Any]) -> str:
    skip = set(spec.get('volatile', ())) | {'dedup'}
    stable = {k: row[k] for k in sorted(row) if k not in skip}
    blob = json.dumps(stable, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(blob.encode('utf-8')).hexdigest()


def _need(kind: Any) -> dict[str, Any]:
    key = kind.strip() if isinstance(kind, str) else ''
    spec = KINDS.get(key)
    if spec is None:
        hint = '；'.join(f'{k}={v}' for k, v in EXCLUDED.items())
        raise ValueError('没有这个记忆类型：' + (key or '（空）') + '；可改的有：' + '、'.join(KINDS) + '。不在这里：' + hint)
    if not _table(db.scalar("SELECT COUNT(1) FROM sqlite_master WHERE type='table' AND name=?",
                           (spec['table'],), default=0), 1):
        raise ValueError(f'{spec["label"]}（{key}）这个类型还没启用：库里还没有它的表')
    return spec


def _rid(spec: dict[str, Any], record_id: Any) -> Any:
    raw = record_id.strip() if isinstance(record_id, str) else record_id
    if raw in (None, '') or isinstance(raw, bool):
        raise ValueError('record_id 必填：数字 #id；人物类型填 uid；说法填 key')
    if spec['pk'] in ('uid', 'key'):
        text = str(raw).strip()
        if not text or len(text) > 128 or any(
                ch.isspace() or ch in (";", "\\", "/", "'", '"') for ch in text):
            raise ValueError(f'{spec["pk"]} 不合法')
        return text
    if isinstance(raw, int):
        value = raw
    elif isinstance(raw, str) and raw.isdigit():
        value = int(raw)
    else:
        raise ValueError('record_id 必须是数字 #id')
    if not 1 <= value <= 2 ** 53:
        raise ValueError('record_id 超出范围')
    return value


def _bounded(value: Any, name: str, low: int, high: int) -> int:
    if isinstance(value, bool) or value is None or value == '':
        raise ValueError(f'{name} 必须是整数')
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f'{name} 必须是整数') from exc
    if not low <= number <= high:
        raise ValueError(f'{name} 要在 {low}~{high} 之间')
    return number


def _value(field: str, value: Any, low: int, high: int, kind: str) -> Any:
    if kind == 'int':
        if type(value) is not int:
            raise ValueError(f'{field} 必须是整数')
        if not low <= value <= high:
            raise ValueError(f'{field} 要在 {low}~{high} 之间')
        return value
    if not isinstance(value, str):
        raise ValueError(f'{field} 必须是字符串')
    text = value.strip()
    if len(text) < low:
        raise ValueError(f'{field} 不能为空')
    if len(text) > high:
        raise ValueError(f'{field} 太长（上限 {high} 字）')
    if field == 'section':
        from . import corpus
        if text not in corpus.SECTIONS:
            raise ValueError('section 只能是：' + '、'.join(corpus.SECTIONS))
    return text


def _where(spec: dict[str, Any], query: str) -> tuple[str, list[Any]]:
    if not query:
        return '', []
    escaped = query.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
    clause = ' OR '.join(f'{column} LIKE ? ESCAPE \'\\\'' for column in spec['search'])
    return f'WHERE ({clause})', [f'%{escaped}%'] * len(spec['search'])


def _table(found: Any, expected: int) -> bool:
    return int(found or 0) == expected


def _exists(conn, table: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone() is not None


def _row(conn, spec: dict[str, Any], rid: Any) -> dict[str, Any] | None:
    cur = conn.execute(f'SELECT * FROM {spec["table"]} WHERE {spec["pk"]}=?', (rid,))
    got = cur.fetchone()
    return dict(got) if got else None
