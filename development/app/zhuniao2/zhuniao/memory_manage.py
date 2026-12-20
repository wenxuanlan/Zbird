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

from . import db, people

#: inspect 返回的完整 revision：64 位小写十六进制，精确匹配，不做前缀放行。
_REVISION = re.compile(r'[0-9a-f]{64}')

PRIVATE_NOTICE = '私有记忆：只给她自己维护用，记录原文不得转发给任何人。'
KB_FILE_NOTICE = ('知识库以当前知识库目录内的 MD 为准，旧数据库仅保留历史；不在此用 edit_memory 改旧表。'
                  '先 read_file 查看文件，edit_file 精确替换或 write_file 覆盖时传 expected_sha256 文件版本；'
                  'revision/content_hash 就是该文件的 sha256，不是旧数据库 revision。'
                  '归档用 move_file 移到知识库目录外、工作区内，或 trash_file 回收。'
                  '知识库递归收录所有子目录 MD（现有目录.md 和 .zb-trash 除外）；'
                  '仅命名为 _已合并备份 的子目录仍会被检索。')

#: 主人定的规矩属于主人授权面，不是她自有记忆：明确排除，改不了。
EXCLUDED = {
    'master_rules': '主人定的规矩/约束，属于主人的授权面，不是模型自有记忆，这里明确不改',
    'messages': '原始聊天是证据，不是可改写的记忆；要改就改由它派生出来的记忆条目',
}

LEDGERS = people.LEDGERS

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
    return [key for key in KINDS if key != 'impressions' or not people.legacy_retired()]


def catalog() -> list[dict[str, Any]]:
    """她能维护的每一个类型 + 表里现在有多少条；表还没建就跳过。"""

    out: list[dict[str, Any]] = []
    for kind in kinds():
        spec = KINDS[kind]
        if _file_kb(kind):
            from . import corpus
            out.append({'kind': kind, 'label': spec['label'], 'count': len(corpus._kb_documents()),
                        'fields': [], 'file_backed': True, 'note': KB_FILE_NOTICE})
            continue
        if not _table(db.scalar("SELECT COUNT(1) FROM sqlite_master WHERE type='table' AND name=?",
                                (spec['table'],), default=0), 1):
            continue
        count = db.scalar(f'SELECT COUNT(1) FROM {spec["table"]}', default=0)
        item = {'kind': kind, 'label': spec['label'], 'count': int(count or 0),
                'fields': sorted(spec['fields'])}
        if spec.get('ledger') and not people.legacy_retired():
            item['ledger_fields'] = list(LEDGERS)
            item['ledger_edit'] = '{"ledger":"traits","index":0,"old":"旧","new":"新"}'
            item['ledger_delete'] = '{"ledger":"traits","index":0,"old":"原文","delete":true}'
        if kind == 'impressions':
            item['delete'] = '{"delete":true}'
        out.append(item)
    return out


def page(kind: str, *, query: str = '', offset: Any = 0, limit: Any = 20) -> dict[str, Any]:
    spec = _need(kind)
    off = _bounded(offset, 'offset', 0, 1000000)
    lim = _bounded(limit, 'limit', 1, 50)
    q = str(query or '').strip()
    if _file_kb(kind):
        from . import corpus
        docs = corpus._kb_documents()
        if q:
            # Match SQLite LIKE's existing ASCII-only case insensitivity, with literal %/_ still literal.
            folded = q.translate(str.maketrans('ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'))
            docs = [doc for doc in docs if any(folded in str(doc.get(column) or '').translate(
                str.maketrans('ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz')) for column in spec['search'])]
        docs.sort(key=lambda doc: (int(doc.get('legacy_id') or 0), doc['doc_id']), reverse=True)
        return {'kind': kind, 'label': spec['label'], 'query': q, 'total': len(docs), 'offset': off,
                'limit': lim, 'items': [_kb_public(doc) for doc in docs[off:off + lim]], 'file_backed': True}
    where, params = _where(spec, q)
    total = int(db.scalar(f'SELECT COUNT(1) FROM {spec["table"]} {where}', tuple(params), default=0) or 0)
    got = db.rows(
        f'SELECT {spec.get("columns", "*")} FROM {spec["table"]} {where} ORDER BY {spec["order"]} LIMIT ? OFFSET ?',
        (*params, lim, off),
    )
    return {'kind': kind, 'label': spec['label'], 'query': q, 'total': total, 'offset': off,
            'limit': lim, 'items': [_public(row, spec) for row in got]}


def read(kind: str, record_id: Any) -> dict[str, Any]:
    spec = _need(kind)
    if _file_kb(kind):
        return _kb_read(record_id)
    rid = _rid(spec, record_id)
    with db.ro() as conn:
        row = _row(conn, spec, rid)
    if row is None:
        raise LookupError(f'{spec["label"]}里没有这条记录：{record_id}')
    return _public(row, spec)


REVIEWABLE = {'memories': 'content', 'knowledge': 'answer', 'experiences': 'body', 'kb': 'body'}


def revisions(kind: str, record_id: Any, *, offset=0, limit=10):
    """仅供已有维护入口显式回查；历史从不参与正文检索。"""
    key = kind.strip()
    if key not in REVIEWABLE or _file_kb(key):
        return []
    rid = _rid(KINDS[key], record_id)
    with db.ro() as conn:
        if not _exists(conn, 'memory_revisions'):
            return []
        return [dict(r) for r in conn.execute(
            'SELECT * FROM memory_revisions WHERE kind=? AND rid=? ORDER BY rowid DESC LIMIT ? OFFSET ?',
            (key, rid, _bounded(limit, 'limit', 1, 50), _bounded(offset, 'offset', 0, 1000000)))]


def record_revision(conn, kind, before, after, *, actor, action, reason):
    from .textutil import now_ms
    spec = KINDS[kind]
    changed = [k for k in spec['fields'] if before[k] != after[k]]
    if not changed:
        return
    conn.execute('INSERT INTO memory_revisions(kind,rid,revision,next_revision,before_fields,after_fields,'
                 'actor,action,reason,ts_ms) VALUES(?,?,?,?,?,?,?,?,?,?)',
                 (kind, before['id'], _revision(before, spec), _revision(after, spec),
                  json.dumps({k: before[k] for k in changed}, ensure_ascii=False),
                  json.dumps({k: after[k] for k in changed}, ensure_ascii=False),
                  actor, action, reason, now_ms()))


def previously_revised(conn, kind, rid, content):
    """同题重写旧结论须显式查看并修订，不能通过重复学习把修改覆盖掉。"""
    if not _exists(conn, 'memory_revisions'):
        return False
    return any(json.loads(row[0]).get(REVIEWABLE[kind]) == content for row in conn.execute(
        'SELECT before_fields FROM memory_revisions WHERE kind=? AND rid=?', (kind, rid)))


def was_replaced(conn, subject, where_key, content):
    if not _exists(conn, 'memory_revisions'):
        return False
    return bool(conn.execute(
        "SELECT 1 FROM memory_revisions r JOIN memories m ON r.rid=m.id "
        "WHERE r.kind='memories' AND m.kind='长期' AND m.subject=? AND m.where_key=? "
        "AND json_extract(r.before_fields,'$.content')=? LIMIT 1", (subject, where_key, content)).fetchone())


def reviewed(kind, candidates, *, conn=None):
    if not candidates:
        return []
    if conn is None:
        with db.ro() as reader:
            return reviewed(kind, candidates, conn=reader)
    if not _exists(conn, 'memory_revisions'):
        return candidates
    states = {row[0]: (row[1], row[2]) for row in conn.execute(
        'SELECT rid,next_revision,action FROM memory_revisions WHERE kind=? ORDER BY rowid', (kind,))}
    if not states:
        return candidates
    result = []
    for row in candidates:
        state = states.get(row['id'])
        if state and state[0] == _revision(row, KINDS[kind]):
            if state[1] == '推翻':
                continue
            if state[1] == '存疑':
                key = REVIEWABLE[kind]
                row = {**row, key: '【存疑，尚未确认】' + row[key], '_uncertain': True}
        result.append(row)
    return result


def edit(kind: str, record_id: Any, changes: Any, *, expected_revision: Any, actor: str,
         action: str = '修正', reason: str = '') -> dict[str, Any]:
    """按 revision 精确改一条；整段在 BEGIN IMMEDIATE 里，过期不覆盖。"""

    spec = _need(kind)
    kind = kind.strip()
    if action not in ('修正', '变化', '存疑', '推翻', '补充') or type(reason) is not str or len(reason) > 1000:
        raise ValueError('请注明修订动作及不超过 1000 字的理由。')
    if kind not in REVIEWABLE and (action != '修正' or reason):
        raise ValueError('这个类型没有独立修订状态。')
    if _file_kb(kind):
        item = _kb_read(record_id)
        return {'kind': kind, 'label': spec['label'], 'id': item['id'], 'changed': [],
                'revision': item['revision'], 'item': item, 'file_backed': True,
                'path': item['path'], 'workspace_path': item['workspace_path'],
                'expected_sha256': item['content_hash'], 'note': KB_FILE_NOTICE}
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
        if kind == 'impressions' or (kind == 'people' and 'ledger' in changes):
            people.require_legacy(conn)
        elif kind == 'people' and people.legacy_retired(conn):
            spec = dict(spec, columns=people.IDENTITY_COLUMNS)
        row = _row(conn, spec, rid)
        if row is None:
            raise LookupError(f'{spec["label"]}里没有这条记录：{record_id}')
        full = _revision(row, spec)
        if full != expected:
            raise RevisionConflict('这条记录已经变过了（revision 过期），重新 inspect 再改，别覆盖别人的改动')
        if 'delete' in changes and changes['delete'] is not True:
            raise ValueError('delete 必须是布尔 true')
        if kind == 'impressions' and 'delete' in changes:
            if set(changes) != {'delete'}:
                raise ValueError('删除印象要正好给 {"delete":true}，不能混合修改')
            from . import profile_entries
            uid, content = str(row['who']), str(row['content'])
            if profile_entries.installed(conn):
                profile_entries.change(conn, uid, 'impression', content, actor=who,
                                       action='revoked', projection_id=rid)
            _invalidate(conn, spec, rid, changes)
            if profile_entries.classifications_installed(conn):
                conn.execute('DELETE FROM profile_classifications WHERE uid=? AND source=? AND projection_id=?',
                             (uid, 'impression', rid))
            conn.execute('DELETE FROM impressions WHERE id=?', (rid,))
            return {'kind': kind, 'label': spec['label'], 'id': rid, 'changed': ['delete'],
                    'deleted': True, 'revision': None, 'item': None,
                    'note': '这条印象已删除，来源绑定已失效；撤销历史保留，原始聊天未改。'}
        if spec.get('ledger') and 'ledger' in changes:
            changed = _edit_ledger(conn, spec, rid, row, changes, who)
        elif spec.get('manual'):
            changed = _edit_manual(conn, spec, rid, changes)
        else:
            changed = _edit_fields(conn, spec, rid, row, changes, who)
        after = _row(conn, spec, rid)
        assert after is not None, 'row vanished inside its own write transaction'
        if kind in REVIEWABLE:
            if action in ('推翻', '存疑') and row[REVIEWABLE[kind]] == after[REVIEWABLE[kind]]:
                raise ValueError('请把新判断和不确定之处写进正文。')
            record_revision(conn, kind, row, after, actor=who, action=action, reason=reason)
        fresh = _public(after, spec)
    return {'kind': kind, 'label': spec['label'], 'id': rid, 'changed': changed,
            'deleted': changes.get('delete') is True,
            'revision': fresh['revision'], 'item': fresh,
            'note': ('这一账目已删除，剩余同文条目仍保留；最后一条移除时已记撤销历史并清除分类。'
                     if changes.get('delete') is True else
                     '旧来源绑定/旧向量已在同一事务里失效；改后的正文按未验证对待，别拿旧证据说它已经核实过。')}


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
    if not column or not old or old == new:
        return
    uid = str(row.get('who') or '').strip()
    if not uid:
        raise ValueError('这条印象没写是谁的，改正文前先别动档案')
    section = profile_entries.classification_sections(conn, uid).get((column, old, rid))
    if section is not None:
        profile_entries.set_classification(conn, uid, column, new, section, projection_id=rid)
    if not profile_entries.installed(conn):
        return
    hit = conn.execute(
        'SELECT 1 FROM profile_entries WHERE uid=? AND column_name=? AND projection_id=? '
        "AND status='current' AND content=? LIMIT 1",
        (uid, column, rid, old),
    ).fetchone()
    if hit is None:
        return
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
    deleting = changes.get('delete') is True
    if set(changes) != {'ledger', 'index', 'old', 'delete' if deleting else 'new'}:
        raise ValueError('改四账要正好给 ledger/index/old/new；删单项要正好给 ledger/index/old/delete:true')
    ledger = changes['ledger']
    if not isinstance(ledger, str) or ledger not in LEDGERS:
        raise ValueError('ledger 只能是 traits/facts/topics/pending')
    index = changes['index']
    if type(index) is not int or index < 0:
        raise ValueError('index 必须是非负整数')
    old = _value('old', changes['old'], 1, 600, 'text')
    new = None if deleting else _value('new', changes['new'], 1, 600, 'text')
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
    if deleting:
        del items[index]
    else:
        items[index] = new
    from . import profile_entries
    if profile_entries.installed(conn):
        if old not in items:
            entry_id = profile_entries.change(conn, uid, ledger, old, new, actor=actor,
                                             action='revoked' if deleting else 'corrected')
            if not deleting:
                _clear_new_evidence(conn, entry_id)
        elif not deleting and not any(r['column_name'] == ledger and r['content'] == new
                                      and r['status'] == 'current' for r in profile_entries.latest(conn, uid)):
            # 剩余同文旧项仍有效；只记录新项，不替它伪造一次旧值纠正。
            conn.execute('INSERT INTO profile_entries VALUES (?,?,?,?,?,?,?,?,?,?)',
                         (profile_entries.uuid.uuid4().hex, 1, uid, ledger, new, 'current',
                          '[]', actor, None, None))
    if deleting:
        if old not in items and profile_entries.classifications_installed(conn):
            conn.execute('DELETE FROM profile_classifications WHERE uid=? AND source=? AND content=? AND projection_id=-1',
                         (uid, ledger, old))
    else:
        section = profile_entries.classification_sections(conn, uid).get((ledger, old, -1))
        if section is None:
            section = {'traits': 2, 'facts': 4, 'topics': 5, 'pending': 6}[ledger]
        profile_entries.set_classification(conn, uid, ledger, new, section, projection_id=-1)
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


def _file_kb(kind: str) -> bool:
    if kind.strip() != 'kb':
        return False
    from . import corpus
    return not corpus._kb_safe_mode()


def _kb_public(doc: dict[str, Any]) -> dict[str, Any]:
    from pathlib import Path
    from .paths import get_paths
    return dict(doc, table='kb', revision=doc['content_hash'], file_backed=True,
                expected_sha256=doc['content_hash'], when_ms=int(doc.get('ts_ms') or 0),
                workspace_path=Path(doc['path']).relative_to(get_paths().workspace_dir).as_posix())


def _kb_read(record_id: Any) -> dict[str, Any]:
    from . import corpus
    if isinstance(record_id, bool) or record_id is None or not str(record_id).strip():
        raise ValueError('record_id 必填：旧数字 id 或完整 doc_id')
    raw = str(record_id).strip()
    if not _REVISION.fullmatch(raw):
        raw = str(_rid(KINDS['kb'], record_id))
    for doc in corpus._kb_documents():
        if raw in (str(doc['id']), doc['doc_id']):
            return _kb_public(doc)
    raise LookupError(f'当前在用知识 MD 里没有这条记录：{record_id}；'
                      '已移走或删除的条目不在用，旧数据库仅保留历史，不会重新导出。')


def _public(row: dict[str, Any], spec: dict[str, Any]) -> dict[str, Any]:
    item = {k: v for k, v in row.items() if k != 'dedup'}
    item['id'] = row[spec['pk']]
    item['table'] = spec['table']  # 表名放 table；kind 留给记录自己的语义列（长期/印象…）
    item['revision'] = _revision(row, spec)
    item['when_ms'] = int(row.get('ts_ms') or row.get('created_ms') or 0)
    return item


def _revision(row: dict[str, Any], spec: dict[str, Any]) -> str:
    skip = set(spec.get('volatile', ())) | {'dedup'}
    stable = {k: row[k] for k in row.keys() if k not in skip}
    blob = json.dumps(stable, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(blob.encode('utf-8')).hexdigest()


def _need(kind: Any) -> dict[str, Any]:
    key = kind.strip() if isinstance(kind, str) else ''
    spec = KINDS.get(key)
    if spec is None:
        hint = '；'.join(f'{k}={v}' for k, v in EXCLUDED.items())
        raise ValueError('没有这个记忆类型：' + (key or '（空）') + '；可改的有：' + '、'.join(kinds()) + '。不在这里：' + hint)
    if key == 'impressions':
        people.require_legacy()
    if key == 'people' and people.legacy_retired():
        spec = dict(spec, columns=people.IDENTITY_COLUMNS)
    if _file_kb(key):
        return spec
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
    cur = conn.execute(f'SELECT {spec.get("columns", "*")} FROM {spec["table"]} WHERE {spec["pk"]}=?', (rid,))
    got = cur.fetchone()
    return dict(got) if got else None
